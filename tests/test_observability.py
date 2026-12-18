"""Tests for the in-process metrics layer and the /api/metrics endpoint."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.services import observability
from backend.app.services.observability import Metrics, _percentile


# ── percentile helper ────────────────────────────────────────────────────────


def test_percentile_edge_cases():
    assert _percentile([], 0.95) == 0.0
    assert _percentile([5.0], 0.95) == 5.0
    assert _percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.5) == 3.0
    assert _percentile([1.0] * 10, 0.95) == 1.0


def test_percentile_interpolates_between_samples():
    p95 = _percentile([float(i) for i in range(1, 101)], 0.95)
    assert 94.0 < p95 < 96.0


# ── tool metrics ─────────────────────────────────────────────────────────────


def test_tool_metrics_aggregate():
    m = Metrics()
    for duration in (10, 20, 30, 40):
        m.record_tool_call("get_market_data", duration)
    m.record_tool_call("get_market_data", 50, ok=False)

    tool = m.snapshot()["tools"]["get_market_data"]
    assert tool["calls"] == 5
    assert tool["errors"] == 1
    assert tool["error_rate"] == 0.2
    assert tool["max_ms"] == 50
    assert tool["p50_ms"] <= tool["p95_ms"]
    assert tool["p95_ms"] >= 40


def test_tools_are_sorted_by_p95_desc():
    m = Metrics()
    m.record_tool_call("fast_tool", 5)
    m.record_tool_call("slow_tool", 900)
    assert list(m.snapshot()["tools"])[0] == "slow_tool"


def test_unknown_tool_failure_is_counted():
    m = Metrics()
    m.record_tool_call("no_such_tool", 1, ok=False)
    assert m.snapshot()["tools"]["no_such_tool"]["error_rate"] == 1.0


# ── llm metrics ──────────────────────────────────────────────────────────────


def test_llm_cost_uses_env_pricing(monkeypatch):
    monkeypatch.setenv("LLM_PRICE_INPUT_PER_M", "10")
    monkeypatch.setenv("LLM_PRICE_OUTPUT_PER_M", "20")
    m = Metrics()
    m.record_llm_call(1200, prompt_tokens=1_000_000, completion_tokens=500_000)

    llm = m.snapshot()["llm"]
    # 1M input × 10 + 0.5M output × 20 = 20 CNY
    assert llm["cost_cny"] == pytest.approx(20.0)
    assert llm["prompt_tokens"] == 1_000_000
    assert llm["completion_tokens"] == 500_000
    assert llm["p50_ms"] == 1200


def test_llm_error_rate():
    m = Metrics()
    m.record_llm_call(100, ok=False)
    m.record_llm_call(100, ok=True)

    llm = m.snapshot()["llm"]
    assert llm["calls"] == 2
    assert llm["errors"] == 1
    assert llm["error_rate"] == 0.5


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"usage": {"prompt_tokens": 10, "completion_tokens": 5}}, (10, 5)),
        ({"usage": {"input_tokens": 7, "output_tokens": 3}}, (7, 3)),
        ({}, (0, 0)),
        (None, (0, 0)),
    ],
)
def test_usage_from_response(payload, expected):
    assert observability.usage_from_response(payload) == expected


def test_reset_clears_counters():
    m = Metrics()
    m.record_tool_call("x", 10)
    m.record_llm_call(10, prompt_tokens=100)
    m.reset()

    snap = m.snapshot()
    assert snap["totals"]["tool_calls"] == 0
    assert snap["llm"]["calls"] == 0
    assert snap["llm"]["prompt_tokens"] == 0


# ── HTTP endpoint ────────────────────────────────────────────────────────────


def test_metrics_endpoint_shape(monkeypatch):
    monkeypatch.setattr("backend.app.config.METRICS_TOKEN", "test-token")
    client = TestClient(app)
    observability.METRICS.record_tool_call("get_market_data", 123)

    assert client.get("/api/metrics").status_code == 403
    body = client.get("/api/metrics", headers={"Authorization": "Bearer test-token"}).json()
    assert set(body) == {"agent", "cache", "circuit_breakers"}
    assert "get_market_data" in body["agent"]["tools"]
    assert "hit_rate" in body["cache"]
    assert isinstance(body["circuit_breakers"], dict)
