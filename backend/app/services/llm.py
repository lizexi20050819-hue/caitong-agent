"""LLM config loader + shared HTTP clients — supports DeepSeek and OpenAI-compatible APIs.

Shared httpx clients are reused across the application lifecycle to avoid
per-request TCP+TLS handshake overhead under concurrent multi-user load.
"""

import os
from dotenv import load_dotenv
import httpx

load_dotenv()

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
