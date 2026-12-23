"""LLM config loader + shared HTTP clients — supports DeepSeek and OpenAI-compatible APIs.

Shared httpx clients are reused across the application lifecycle to avoid
per-request TCP+TLS handshake overhead under concurrent multi-user load.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from datetime import datetime
import json
import logging
import os
import time
from backend.app.services import observability
from backend.app.services.feed_cache import CN
from backend.app.services.run_context import current_run
from backend.app.db import CallBilling, ModelCall, session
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
    ctx = current_run.get()
    if ctx:
        if (ctx.calls >= int(os.getenv("RUN_LLM_CALLS", "24"))
                or ctx.tokens >= int(os.getenv("RUN_TOKEN_LIMIT", "200000"))
                or ctx.cost >= float(os.getenv("RUN_COST_CNY", "2"))):
            raise BudgetExceeded("本次分析已达到模型预算")
        ctx.calls += 1
    legacy = any(m.get("_evidence") and not m["_evidence"].get("version") for m in messages)
    messages = [{k: v for k, v in m.items() if k != "_evidence"} for m in messages]
    if legacy and messages and messages[0].get("role") == "system":
        messages[0]["content"] += "\n旧版历史可能包含错误的滚动PE和预设行业数据。如涉及估值、行业、研报或龙虎榜，请重新调用工具，不可沿用历史数字。"
    body = {**model_options(config), "messages": messages, "temperature": temperature,
            "max_tokens": max_tokens}
    if tools:
        body.update(tools=tools, tool_choice="auto")
    return url, headers, body


class BudgetExceeded(RuntimeError):
    pass


def billing_period(model, now):
    if os.getenv("LLM_PROVIDER", "deepseek").lower() != "deepseek" or model not in (
            "deepseek-flash", "deepseek-v4-flash", "deepseek-pro", "deepseek-v4-pro"):
        return "flat"
    from .trading import CLOSED
    day = now.date()
    holiday = day.isoformat() in os.getenv("LLM_HOLIDAYS", "").split(",") or any(
        a <= day.month * 100 + day.day <= b for a, b in CLOSED.get(day.year, ()))
    peak = not holiday and now.weekday() < 5 and (9 <= now.hour < 12 or 14 <= now.hour < 18)
    return "peak" if peak else "off_peak"


def cache_usage(usage, count):
    details = usage.get("prompt_tokens_details")
    hit = usage.get("prompt_cache_hit_tokens", details.get("cached_tokens") if isinstance(details, dict) else None)
    miss = usage.get("prompt_cache_miss_tokens")
    if hit is None and type(miss) is int:
        hit = count - miss
    if type(hit) is not int or not 0 <= hit <= count or (miss is not None and miss != count - hit):
        return None, None
    return hit, count - hit


def estimate(model, tokens, usage, now):
    """Use the published Flash schedule, or flat configured rates for other models."""
    price = observability._price_per_million
    period = billing_period(model, now)
    pro = period != "flat" and model.endswith("-pro")
    prefix = "LLM_PRO_PRICE_" if pro else "LLM_PRICE_"
    rate_in = Decimal(str(price(prefix + "INPUT_PER_M", 9 if pro else 2)))
    rate_out = Decimal(str(price(prefix + "OUTPUT_PER_M", 27 if pro else 8)))
    rate_hit = Decimal(str(price(prefix + "CACHED_PER_M", .30 if pro else .04))) if period != "flat" else rate_in
    cached = cache_usage(usage, tokens[0])[0] or 0
    total = (tokens[0] - cached) * rate_in + cached * rate_hit + tokens[1] * rate_out
    return total / (2000000 if period == "off_peak" else 1000000), cached


def _account(model, operation, started, payload, ok):
    duration = (time.perf_counter() - started) * 1000
    reported = payload.get("usage") if isinstance(payload, dict) else None
    reported = reported if isinstance(reported, dict) else {}
    now = datetime.now(CN)
    supplied = [reported.get(a, reported.get(b)) for a, b in
                (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens"))]
    known = all(type(n) is int and 0 <= n < 2**31 for n in supplied)
    tokens = tuple(supplied) if known else (0, 0)
    cost, hit = estimate(model, tokens, reported, now) if known else (None, 0)
    observability.METRICS.record_llm_call(duration, *tokens, ok=ok, cost=float(cost or 0), cached=hit)
    ctx = current_run.get()
    if ctx is None:
        return
    ctx.tokens += sum(tokens)
    ctx.cost += float(cost or 0)
    if ctx.cost >= float(os.getenv("RUN_COST_CNY", "2")) * .8:
        logger.warning("Run %s reached 80%% of estimated cost budget", ctx.id)
        ctx.cost_warning = True
    with session() as db, db.begin():
        call = ModelCall(run_id=ctx.id, model=model, operation=operation, created=now.timestamp(),
                         duration_ms=round(duration), success=ok,
                         input_tokens=tokens[0] if known else None,
                         output_tokens=tokens[1] if known else None, estimated_cny=cost)
        db.add(call)
        db.flush()
        cached, missed = cache_usage(reported, tokens[0]) if known else (None, None)
        db.add(CallBilling(call_id=call.id, cache_hit=cached, cache_miss=missed,
                           period=billing_period(model, now)))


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
        timeout = min(timeout, float(os.getenv("LLM_TIMEOUT_SECONDS", "120")))
        async with asyncio.timeout(timeout):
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
        async with (asyncio.timeout(float(os.getenv("LLM_TIMEOUT_SECONDS", "120"))),
                    get_async_http().stream("POST", url, headers=headers, json=payload) as resp):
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
