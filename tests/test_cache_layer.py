"""Tests for the resilient HTTP layer: TTL cache, retry policy, circuit breaker.

No network involved — all upstream calls are monkeypatched.
"""

from __future__ import annotations

import time

import pytest
import requests

from backend.app.services.fetchers import cache, utils


class _FakeResponse:
    """Minimal stand-in for requests.Response."""

    def __init__(self, payload: object, status: int = 200) -> None:
        self._payload = payload
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self) -> object:
        return self._payload


# ── TTLCache ─────────────────────────────────────────────────────────────────


def test_ttl_cache_hit_and_miss():
    c = cache.TTLCache()
    assert c.get("missing") == (False, None)
    c.set("k", {"v": 1}, ttl=60)
    assert c.get("k") == (True, {"v": 1})
    assert c.stats()["hits"] == 1
    assert c.stats()["misses"] == 1


def test_ttl_cache_expires():
    c = cache.TTLCache()
    c.set("k", "v", ttl=0.1)
    assert c.get("k")[0] is True
    time.sleep(0.2)
    assert c.get("k") == (False, None)


def test_ttl_cache_returns_defensive_copy():
    """Callers must not be able to mutate the cached object in place."""
    c = cache.TTLCache()
    original = {"a": [1]}
    c.set("k", original, ttl=60)
    _, value = c.get("k")
    value["a"].append(2)
    assert c.get("k")[1] == {"a": [1]}


def test_ttl_cache_evicts_when_full():
    c = cache.TTLCache(maxsize=3)
    for i in range(5):
        c.set(f"k{i}", i, ttl=60)
    assert c.stats()["entries"] <= 3
    assert c.stats()["evictions"] > 0


# ── CircuitBreaker ───────────────────────────────────────────────────────────


def test_breaker_opens_after_threshold():
    b = cache.CircuitBreaker("demo", failure_threshold=2, cooldown=60)
    assert b.allow() is True
    b.record_failure()
    assert b.state == "closed"
    b.record_failure()
    assert b.state == "open"
    assert b.allow() is False
    assert b.stats()["rejected"] == 1


def test_breaker_half_opens_after_cooldown():
    b = cache.CircuitBreaker("demo", failure_threshold=1, cooldown=0.1)
    b.record_failure()
    assert b.allow() is False
    time.sleep(0.2)
    assert b.allow() is True
    assert b.state == "half_open"
    # A success in half-open closes the circuit again
    b.record_success()
    assert b.state == "closed"


def test_breaker_half_open_failure_reopens():
    b = cache.CircuitBreaker("demo", failure_threshold=1, cooldown=0.1)
    b.record_failure()
    time.sleep(0.2)
    assert b.allow() is True  # half-open trial
    b.record_failure()
    assert b.state == "open"


def test_breakers_are_isolated_per_host():
    """push2 being blocked must not take down datacenter — they are separate hosts."""
    a = cache.breaker_for("push2.eastmoney.com", failure_threshold=1)
    b = cache.breaker_for("datacenter.eastmoney.com", failure_threshold=1)
    a.record_failure()
    assert a.state == "open"
    assert b.state == "closed"
    assert b.allow() is True


# ── retry_call ───────────────────────────────────────────────────────────────


def test_retry_call_recovers_from_transient_errors():
    attempts = {"n": 0}

    def flaky():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise ValueError("transient")
        return "ok"

    assert cache.retry_call(flaky, attempts=3, base_delay=0.001) == "ok"
    assert attempts["n"] == 3


def test_retry_call_raises_after_exhaustion():
    def always_fail():
        raise ValueError("permanent")

    with pytest.raises(ValueError):
        cache.retry_call(always_fail, attempts=2, base_delay=0.001)


# ── _request_json behaviour ──────────────────────────────────────────────────


def test_identical_requests_are_deduped(monkeypatch):
    calls = {"n": 0}

    def fake_get(url, **kwargs):
        calls["n"] += 1
        return _FakeResponse({"data": {"f43": 100}})

    monkeypatch.setattr(utils.requests, "get", fake_get)
    url = "https://push2.eastmoney.com/api/qt/stock/get"

    first = utils._em_get(url, params={"secid": "1.600519"})
    second = utils._em_get(url, params={"secid": "1.600519"})

    assert first == second == {"data": {"f43": 100}}
    assert calls["n"] == 1, "second call should be served from cache"
    assert cache.CACHE.stats()["hits"] >= 1


def test_different_params_are_not_deduped(monkeypatch):
    calls = {"n": 0}

    def fake_get(url, **kwargs):
        calls["n"] += 1
        return _FakeResponse({"n": calls["n"]})

    monkeypatch.setattr(utils.requests, "get", fake_get)
    url = "https://push2.eastmoney.com/api/qt/stock/get"

    utils._em_get(url, params={"secid": "1.600519"})
    utils._em_get(url, params={"secid": "0.000001"})
    assert calls["n"] == 2


def test_failed_response_is_not_cached(monkeypatch):
    calls = {"n": 0}

    def fake_get(url, **kwargs):
        calls["n"] += 1
        return _FakeResponse({}, status=502)

    monkeypatch.setattr(utils.requests, "get", fake_get)
    url = "https://datacenter.eastmoney.com/api/data/v1/get"

    assert utils._em_get(url, params={"reportName": "X"}) is None
    assert utils._em_get(url, params={"reportName": "X"}) is None
    assert calls["n"] >= 3, "each call should hit the network (2 attempts each)"


def test_server_errors_are_retried_once(monkeypatch):
    calls = {"n": 0}

    def flaky(url, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return _FakeResponse({}, status=503)
        return _FakeResponse({"ok": True})

    monkeypatch.setattr(utils.requests, "get", flaky)
    out = utils._em_get(
        "https://datacenter.eastmoney.com/api/data/v1/get", params={"reportName": "X"}
    )
    assert out == {"ok": True}
    assert calls["n"] == 2


def test_timeouts_are_not_retried(monkeypatch):
    """Retrying a blocked host just doubles the wait — break out immediately."""
    calls = {"n": 0}

    def slow(url, **kwargs):
        calls["n"] += 1
        raise requests.Timeout("socket timeout")

    monkeypatch.setattr(utils.requests, "get", slow)
    out = utils._em_get(
        "https://web.ifzq.gtimg.cn/appstock/app/minute/query",
        params={"code": "sh600519"},
    )
    assert out is None
    assert calls["n"] == 1


def test_open_circuit_skips_network_entirely(monkeypatch):
    calls = {"n": 0}

    def blocked(url, **kwargs):
        calls["n"] += 1
        raise requests.ConnectionError("domain blocked")

    monkeypatch.setattr(utils.requests, "get", blocked)
    host = "push2his.eastmoney.com"
    breaker = cache.breaker_for(host)
    breaker.reset()

    for i in range(breaker.failure_threshold):
        assert utils._em_get(
            f"https://{host}/api/qt/stock/kline/get", params={"secid": "1.600519", "klt": str(i)}
        ) is None
    assert breaker.state == "open"

    before = calls["n"]
    assert utils._em_get(
        f"https://{host}/api/qt/stock/kline/get", params={"secid": "1.600519", "klt": "999"}
    ) is None
    assert calls["n"] == before, "open circuit must not touch the network"


# ── TTL policy ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://push2.eastmoney.com/api/qt/stock/get", utils._TTL_REALTIME),
        ("https://push2his.eastmoney.com/api/qt/stock/kline/get", utils._TTL_KLINE),
        ("https://datacenter.eastmoney.com/api/data/v1/get", utils._TTL_FINANCIAL),
        (
            "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php"
            "/Market_Center.getHQNodeData",
            utils._TTL_UNIVERSE,
        ),
        ("https://example.com/whatever", utils._TTL_DEFAULT),
    ],
)
def test_ttl_policy_matches_endpoint_semantics(url, expected, monkeypatch):
    from datetime import datetime
    from unittest.mock import Mock
    clock = Mock()
    clock.now.return_value = datetime(2026, 12, 18, 10)
    monkeypatch.setattr(utils, "datetime", clock)
    assert utils.ttl_for_url(url) == expected
