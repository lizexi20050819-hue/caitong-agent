"""Offline feed, report provenance and pricing regressions. No live model calls."""
import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal
from importlib import import_module
from unittest.mock import Mock

import pytest

from backend.app import worker
from backend.app.services import agent, evidence, feed_cache, job_store, llm, tools
from backend.app.services.fetchers import utils
from backend.app.services.run_context import RunContext, current_run
from backend.app.services.session_store import history_snapshot

financials = import_module("backend.app.services.fetchers.fetch_financials")
flows = import_module("backend.app.services.fetchers.fetch_capital_flow")


def test_realtime_scale_and_previous_close(monkeypatch):
    raw = {"f57": "000001", "f43": 1050, "f45": 950, "f59": 2, "f60": 1000}
    monkeypatch.setattr(utils, "_em_get", lambda *a, **kw: {"data": raw})
    monkeypatch.setattr(utils, "tx_realtime", lambda c: {})
    quote = utils.em_realtime("000001")
    assert (quote["price"], quote["previous_close"]) == (10.5, 10)
    assert not utils.em_realtime("600519")
    monkeypatch.setattr(utils, "tx_realtime", lambda c: {"price": 99, "source": "腾讯财经"})
    assert "price" not in utils.em_realtime("000001")
    assert utils.em_realtime("600519")["price"] == 99


def test_etf_amount_is_not_iopv(monkeypatch):
    raw = {"f57": "510300", "f43": 3545, "f59": 3, "f48": 600000, "f47": 213}
    monkeypatch.setattr(utils, "_em_get", lambda *a, **kw: {"data": raw})
    result = tools.get_etf_info.invoke({"code": "510300"})
    assert result["最新价"] == 3.545 and result["成交额(万元)"] == 60
    assert result["净值(IOPV)"] is result["折溢价率(%)"] is None


def test_period_and_code_alignment(monkeypatch):
    def fake(url, params, **kwargs):
        if "reportName" not in params:
            return {}
        rows = [{"REPORT_DATE": day, "SECURITY_CODE": code, "PARENT_NETPROFIT": 1,
                 "TOTAL_OPERATE_INCOME": 100000000, "TOTAL_EQUITY": 10}
                for day, code in [("2024-12-31", "600519"), ("2023-12-31", "000001"),
                                  ("2022-12-31", "600519"), ("2025-06-30", "600519")]]
        return {"success": True, "result": {"data": rows[1:] if "BALANCE" in params["reportName"] else rows}}
    monkeypatch.setattr(financials, "_em_get", fake)
    result = financials.fetch_financials("600519")
    assert result["financial_years"] == ["2022", "2024"]
    assert result["roe_history"] == [10, None]
    assert result["revenue_growth"] is result["roe"] is None


def test_incomplete_flow_window(monkeypatch):
    rows = [dict(opendate=f"2025-12-0{i}", r0_net=10000, r1_net=0) for i in range(1, 6)]
    monkeypatch.setattr(flows, "_sina_get_json", lambda *args: rows)
    out = {}
    flows._fill_daily_flow(out, "600519")
    assert out["daily_flow"]["主力净流入_5日(万)"] == 5
    assert out["daily_flow"]["主力净流入_20日(万)"] is None
    assert out["daily_flow"]["小单净流入_5日(万)"] is None


def test_single_flight():
    load = Mock(side_effect=lambda: time.sleep(.03) or {"value": 1})
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: feed_cache.fetch("same", "example", 10, load), range(8)))
    assert load.call_count == 1 and all(r == {"value": 1} for r in results)


def test_stale_expiry_and_lease(monkeypatch):
    import json
    redis = Mock()
    lease = redis.lock.return_value
    redis.get.return_value = json.dumps({"at": time.time() - 12, "value": {"price": 2}})
    monkeypatch.setattr(feed_cache.config, "REDIS_URL", "redis://test")
    monkeypatch.setattr(feed_cache, "client", lambda url: redis)
    trace = []
    token = feed_cache.sources.set(trace)
    try:
        assert feed_cache.fetch("feed", "host", 10, lambda: None) == {"price": 2}
        assert trace[-1]["state"] == "stale"
        redis.get.return_value = json.dumps({"at": time.time() - 30, "value": {"price": 1}})
        assert feed_cache.fetch("feed", "host", 10, lambda: None) is None
        assert trace[-1]["state"] == "missing"
        assert lease.release.call_count == 2
    finally:
        feed_cache.sources.reset(token)


def test_quote_report_roundtrip(monkeypatch):
    def quote(ticker):
        feed_cache.fetch(ticker, "test.feed", 10, lambda: {"value": 10})
        return {"最新价": 10, "涨跌幅%": 1}

    async def generate(ctx, job):
        call = {"function": {"name": "get_market_data", "arguments": '{"ticker":"600519"}'}, "id": "c"}
        response = {"choices": [{"message": {"tool_calls": [call]}}]}
        messages = await agent.async_load_session(ctx.cid, ctx.owner)
        await agent._execute_tools_async(response, messages)
        messages.append({"role": "assistant", "content": "最新价为20元"})
        await agent.async_save_session(ctx.cid, messages, ctx.owner)
        return {"response": "最新价为20元"}

    monkeypatch.setitem(agent.TOOL_MAP, "get_market_data", quote)
    monkeypatch.setattr(worker, "_generate", generate)
    rid, _ = job_store.submit("visitor", None, "行情", "stream", None, "ip")
    asyncio.run(worker.execute(rid))
    job = job_store.describe("visitor", rid)
    ev = job["result"]["evidence"]
    assert ev["flags"] and ev["snapshots"][0]["sources"][0]["host"] == "test.feed"
    assert history_snapshot(job["conversation_id"], "visitor")["messages"][-1]["evidence"] == ev
    assert history_snapshot(job["conversation_id"], "other") is None
    monkeypatch.setattr(llm, "load_config", lambda: {"api_key": "fake", "model": "test"})
    _, _, body = llm._request([{"role": "assistant", "_evidence": ev}], None)
    assert "_evidence" not in body["messages"][0]


def test_pricing_and_limits(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("RUN_LLM_CALLS", "1")
    for key in ("LLM_PRICE_CACHED_PER_M", "LLM_PRICE_INPUT_PER_M", "LLM_PRICE_OUTPUT_PER_M", "LLM_HOLIDAYS"):
        monkeypatch.delenv(key, raising=False)
    args = ("deepseek-flash", (100, 10), {"prompt_cache_hit_tokens": 50})
    assert llm.estimate(*args, datetime(2026, 12, 18, 10)) == (Decimal("0.000182"), 50)
    assert llm.estimate(*args, datetime(2026, 12, 19, 10))[0] == Decimal("0.000091")
    monkeypatch.setenv("LLM_HOLIDAYS", "2026-12-18")
    assert llm.estimate(*args, datetime(2026, 12, 18, 10))[0] == Decimal("0.000091")
    monkeypatch.setattr(llm, "load_config", lambda: {"api_key": "fake", "model": "test"})
    token = current_run.set(RunContext("rid", None, "guest"))
    try:
        llm._request([], None)
        with pytest.raises(llm.BudgetExceeded):
            llm._request([], None)
    finally:
        current_run.reset(token)


@pytest.mark.parametrize("key,label", [
    ("最新价", "最新价"), ("PE(TTM)", "PE(TTM)"), ("PB", "市净率"),
    ("涨跌幅%", "涨跌幅"), ("毛利率(%)", "毛利率"), ("ROE(%)", "ROE"), ("净利率(%)", "净利率"),
])
@pytest.mark.parametrize("form", ["{}为", "**{}**：", "{}约为", "{} "])
@pytest.mark.parametrize("reported,actual,flag", [
    ("12.34", 12.34, False), ("12.3", 12.34, False), ("12.34", None, True),
    ("12.34", -12.34, True), ("12.34", 1234, True), ("0.00", 0, False),
])
def test_audit_matrix(key, label, form, reported, actual, flag):
    snapshots = [{"code": "600519", "fields": {key: actual}}]
    assert bool(evidence.audit(form.format(label) + reported, snapshots)) is flag


def test_unverified_or_ambiguous():
    assert evidence.audit("最新价为16.35元", [])
    assert "多个标的" in evidence.audit("最新价12元", [{"code": "600519"}, {"code": "000001"}])[0]
    with pytest.raises(ValueError):
        evidence.security_code("get_market_data", {"ticker": "600519.SZ"})
    assert evidence.security_code("get_market_data", {"ticker": "600519.SH"}) == "600519"


def test_weekend_ttl(monkeypatch):
    clock = Mock()
    clock.now.return_value = datetime(2026, 12, 19, 10)
    monkeypatch.setattr(utils, "datetime", clock)
    assert utils.ttl_for_url("https://push2.eastmoney.com/api/qt/stock/get") == 60
