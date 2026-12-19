"""In-process metrics for the agent loop.

Answers the three questions you cannot answer by staring at logs:

  * which tool is slow (and how slow at P95, not just on average)?
  * how often does a tool fail?
  * how many tokens — therefore how much money — does one conversation cost?

Deliberately dependency-free: the app runs as a single uvicorn process, so
ring buffers behind a lock are enough, and there is no Prometheus/OTel sidecar
to deploy. If we ever scale out horizontally, keep this module's public API and
swap the sink for an OTLP exporter.
"""

from __future__ import annotations

import math
import os
import threading
import time
from collections import deque
from typing import Any

_MAX_SAMPLES = 500  # per tool: enough for a stable P95, small enough to stay cheap


def _price_per_million(env_name: str, default: float) -> float:
    """Token price in CNY per 1M tokens, overridable via env."""
    raw = os.getenv(env_name, "").strip()
    try:
        value = float(raw) if raw else default
        return value if 0 <= value < float("inf") else default
    except ValueError:
        return default


def _percentile(values: list[float], p: float) -> float:
    """Linear-interpolated percentile (p in 0..1)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    pos = (len(ordered) - 1) * p
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return round(ordered[int(pos)], 2)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo), 2)


class Metrics:
    """Thread-safe counters + latency samples for tools and LLM calls."""

    def __init__(self, max_samples: int = _MAX_SAMPLES) -> None:
        self._lock = threading.Lock()
        self._max_samples = max_samples
        self._started_at = time.time()

        self._tool_latency: dict[str, deque[float]] = {}
        self._tool_calls: dict[str, int] = {}
        self._tool_errors: dict[str, int] = {}
        self._tool_deduped: dict[str, int] = {}

        self._llm_latency: deque[float] = deque(maxlen=max_samples)
        self._llm_calls = 0
        self._llm_errors = 0
        self._prompt_tokens = 0
        self._completion_tokens = 0
        self._cost = 0.0
        self._cached = 0

    # ── recording ────────────────────────────────────────────────────────────

    def record_tool_call(
        self,
        name: str,
        duration_ms: float,
        ok: bool = True,
        error: str | None = None,
    ) -> None:
        with self._lock:
            self._tool_calls[name] = self._tool_calls.get(name, 0) + 1
            if not ok:
                self._tool_errors[name] = self._tool_errors.get(name, 0) + 1
            bucket = self._tool_latency.get(name)
            if bucket is None:
                bucket = deque(maxlen=self._max_samples)
                self._tool_latency[name] = bucket
            bucket.append(float(duration_ms))

    def record_tool_dedup(self, name: str) -> None:
        """Count a tool call that was satisfied from a duplicate in the same round."""
        with self._lock:
            self._tool_deduped[name] = self._tool_deduped.get(name, 0) + 1

    def record_llm_call(
        self,
        duration_ms: float,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        ok: bool = True,
        cost: float | None = None,
        cached: int = 0,
    ) -> None:
        with self._lock:
            self._cached += cached
            if cost is None:
                cost = (prompt_tokens * _price_per_million("LLM_PRICE_INPUT_PER_M", 2.0)
                        + completion_tokens * _price_per_million("LLM_PRICE_OUTPUT_PER_M", 8.0)) / 1e6
            self._cost += cost
            self._llm_calls += 1
            if not ok:
                self._llm_errors += 1
            self._llm_latency.append(float(duration_ms))
            self._prompt_tokens += max(0, int(prompt_tokens or 0))
            self._completion_tokens += max(0, int(completion_tokens or 0))

    # ── reporting ────────────────────────────────────────────────────────────

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            tools: dict[str, dict[str, Any]] = {}
            for name, latencies in self._tool_latency.items():
                samples = list(latencies)
                calls = self._tool_calls.get(name, 0)
                errors = self._tool_errors.get(name, 0)
                tools[name] = {
                    "calls": calls,
                    "errors": errors,
                    "error_rate": round(errors / calls, 4) if calls else 0.0,
                    "deduplicated": self._tool_deduped.get(name, 0),
                    "p50_ms": _percentile(samples, 0.50),
                    "p95_ms": _percentile(samples, 0.95),
                    "max_ms": round(max(samples), 2) if samples else 0.0,
                }

            llm_samples = list(self._llm_latency)
            price_in = _price_per_million("LLM_PRICE_INPUT_PER_M", 2.0)
            price_out = _price_per_million("LLM_PRICE_OUTPUT_PER_M", 8.0)
            return {
                "uptime_s": round(time.time() - self._started_at, 1),
                "llm": {
                    "calls": self._llm_calls,
                    "errors": self._llm_errors,
                    "error_rate": (
                        round(self._llm_errors / self._llm_calls, 4)
                        if self._llm_calls
                        else 0.0
                    ),
                    "p50_ms": _percentile(llm_samples, 0.50),
                    "p95_ms": _percentile(llm_samples, 0.95),
                    "prompt_tokens": self._prompt_tokens,
                    "completion_tokens": self._completion_tokens,
                    "cost_cny": round(self._cost, 9),
                    "cached_input_tokens": self._cached,
                    "pricing_cny_per_m": {"input": price_in, "output": price_out},
                },
                "tools": dict(sorted(tools.items(), key=lambda kv: -kv[1]["p95_ms"])),
                "totals": {
                    "tool_calls": sum(self._tool_calls.values()),
                    "tool_errors": sum(self._tool_errors.values()),
                    "tool_deduped": sum(self._tool_deduped.values()),
                    "llm_calls": self._llm_calls,
                },
            }

    def reset(self) -> None:
        with self._lock:
            self._started_at = time.time()
            self._tool_latency.clear()
            self._tool_calls.clear()
            self._tool_errors.clear()
            self._tool_deduped.clear()
            self._llm_latency.clear()
            self._llm_calls = 0
            self._llm_errors = 0
            self._prompt_tokens = 0
            self._completion_tokens = 0
            self._cost = 0.0
            self._cached = 0


METRICS = Metrics()


def snapshot() -> dict[str, Any]:
    """Public read accessor used by GET /api/metrics."""
    return METRICS.snapshot()


def reset() -> None:
    METRICS.reset()


def usage_from_response(response: dict[str, Any]) -> tuple[int, int]:
    """Pull (prompt_tokens, completion_tokens) out of an OpenAI-style response."""
    usage = (response or {}).get("usage") or {}
    prompt = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
    completion = usage.get("completion_tokens") or usage.get("output_tokens") or 0
    return int(prompt or 0), int(completion or 0)
