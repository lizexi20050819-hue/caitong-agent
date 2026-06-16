"""LLM config loader + shared HTTP clients — supports DeepSeek and OpenAI-compatible APIs.

Shared httpx clients are reused across the application lifecycle to avoid
per-request TCP+TLS handshake overhead under concurrent multi-user load.
"""

from __future__ import annotations

import json
import logging
import os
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
            "api_key": key,
            "model": os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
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


async def async_stream_llm(
    messages: list[dict[str, Any]],
    tools: list[dict] | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """Stream tokens from DeepSeek/OpenAI-compatible API via SSE.

    Yields raw delta chunks from the API.  Callers should extract
    ``chunk["choices"][0]["delta"].get("content", "")`` for text, or
    ``chunk["choices"][0]["delta"].get("tool_calls")`` for function calls.

    The generator finishes when the API sends ``[DONE]`` or the stream ends.
    """
    config = load_config()
    if config is None:
        raise RuntimeError("未配置 LLM API Key")

    url = (config.get("base_url") or "https://api.deepseek.com").rstrip("/") + "/chat/completions"
    payload: dict[str, Any] = {
        "model": config["model"],
        "messages": messages,
        "temperature": 0.3,
        "max_tokens": 4096,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    client = get_async_http()
    try:
        async with client.stream(
            "POST",
            url,
            headers={
                "Authorization": f"Bearer {config['api_key']}",
                "Content-Type": "application/json",
            },
            json=payload,
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data: "):
                    continue
                data_str = line[6:]
                if data_str.strip() == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                    yield chunk
                except json.JSONDecodeError:
                    logger.debug("Skipping non-JSON SSE line: %s", data_str[:80])
                    continue
    except httpx.HTTPStatusError:
        raise
    except Exception:
        logger.exception("Streaming LLM call failed")
        raise
