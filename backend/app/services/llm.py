"""LLM config loader + shared HTTP clients — supports DeepSeek and OpenAI-compatible APIs.

Shared httpx clients are reused across the application lifecycle to avoid
per-request TCP+TLS handshake overhead under concurrent multi-user load.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
import json
import logging
import os
import time
from backend.app.services import observability
from backend.app.services.run_context import current_run
from backend.app.db import ModelCall, session
from typing import Any, AsyncGenerator

from dotenv import load_dotenv
import httpx

load_dotenv()

logger = logging.getLogger(__name__)

_async_client: httpx.AsyncClient | None = None
_sync_client: httpx.Client | None = None


def load_config() -> dict[str, str] | None:
    """Load LLM API config from environment."""
    provider = os.getenv("LLM_PROVIDER", "deepseek").lower()

    if provider == "deepseek":
        key = os.getenv("DEEPSEEK_API_KEY")
        if not key:
            return None
        return {
            "provider": "deepseek",
            "api_key": key,
            "model": os.getenv("DEEPSEEK_MODEL") or "deepseek-flash",
            "base_url": os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
        }

    key = os.getenv("OPENAI_API_KEY")
    if not key:
        return None
    return {
        "api_key": key,
        "model": os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
        "base_url": os.getenv("OPENAI_BASE_URL"),
    }


def model_options(config: dict[str, str]) -> dict[str, Any]:
    """Keep tool history compatible with the agent's non-thinking message format."""
    options: dict[str, Any] = {"model": config["model"]}
    if config["model"] == "deepseek-flash" and config.get("provider") == "deepseek":
        options["thinking"] = {"type": "disabled"}
    return options


def get_async_http() -> httpx.AsyncClient:
    """Reusable async HTTP client (lazy-init, connection-pooled)."""
    global _async_client
    if _async_client is None:
        _async_client = httpx.AsyncClient(proxy=None, trust_env=False, timeout=120)
    return _async_client


def get_sync_http() -> httpx.Client:
    """Reusable sync HTTP client (lazy-init, connection-pooled)."""
    global _sync_client
    if _sync_client is None:
        _sync_client = httpx.Client(proxy=None, trust_env=False, timeout=120)
    return _sync_client


def _request(messages, tools, temperature=0.3, max_tokens=4096):
    config = load_config()
    if config is None:
        raise RuntimeError("Missing LLM credentials")
    url = (config.get("base_url") or "https://api.openai.com/v1").rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {config['api_key']}", "Content-Type": "application/json"}
    body = {**model_options(config), "messages": messages, "temperature": temperature,
            "max_tokens": max_tokens}
    if tools:
        body.update(tools=tools, tool_choice="auto")
    return url, headers, body


def _account(model, operation, started, payload, ok):
    duration = (time.perf_counter() - started) * 1000
    tokens = observability.usage_from_response(payload)
    observability.METRICS.record_llm_call(duration, *tokens, ok=ok)
    ctx = current_run.get()
    if ctx is None:
        return
    reported = payload.get("usage") or {}
    known = (any(k in reported for k in ("prompt_tokens", "input_tokens")) and
             any(k in reported for k in ("completion_tokens", "output_tokens")))
    cost = None
    if known:
        rate_in = observability._price_per_million("LLM_PRICE_INPUT_PER_M", 2.0)
        rate_out = observability._price_per_million("LLM_PRICE_OUTPUT_PER_M", 8.0)
        cost = (tokens[0]*Decimal(str(rate_in)) + tokens[1]*Decimal(str(rate_out))) / 1000000
    with session() as db, db.begin():
        db.add(ModelCall(run_id=ctx.id, model=model, operation=operation, created=time.time(),
                         duration_ms=round(duration), success=ok,
                         input_tokens=tokens[0] if known else None,
                         output_tokens=tokens[1] if known else None, estimated_cny=cost))


def complete(messages, tools=None):
    url, headers, body = _request(messages, tools)
    started, response = time.perf_counter(), None
    try:
        resp = get_sync_http().post(url, headers=headers, json=body)
        resp.raise_for_status()
        response = resp.json()
        return response
    finally:
        _account(body["model"], "sync", started, response or {}, response is not None)


async def complete_async(messages, tools=None, *, temperature=0.3, max_tokens=4096,
                         timeout=120, operation="chat"):
    url, headers, body = _request(messages, tools, temperature, max_tokens)
    started, response = time.perf_counter(), None
    try:
        resp = await get_async_http().post(url, headers=headers, json=body, timeout=timeout)
        resp.raise_for_status()
        response = resp.json()
        return response
    finally:
        await asyncio.to_thread(_account, body["model"], "tools" if tools else operation,
                                started, response or {}, response is not None)


async def async_stream_llm(messages, tools=None) -> AsyncGenerator[dict[str, Any], None]:
    url, headers, payload = _request(messages, tools)
    payload.update(stream=True, stream_options={"include_usage": True})
    started, usage, complete = time.perf_counter(), {}, False
    try:
        async with get_async_http().stream("POST", url, headers=headers, json=payload) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data: "):
                    continue
                data_str = line[6:]
                if data_str.strip() == "[DONE]":
                    complete = True
                    return
                chunk = json.loads(data_str)
                if chunk.get("usage"):
                    usage = chunk
                yield chunk
            raise RuntimeError("Model stream ended before DONE")
    finally:
        await asyncio.to_thread(_account, payload["model"], "stream", started, usage, complete)
