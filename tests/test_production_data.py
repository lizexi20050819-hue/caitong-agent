"""Deterministic contract regressions. Live availability is checked separately."""
import asyncio
import json
import time
from datetime import date, datetime
from unittest.mock import Mock

import pytest
from redis import RedisError

from backend.app.services import agent, evidence, feed_cache, job_store, llm, trading
from backend.app.services.fetchers import funds, utils
from backend.app.services.run_context import RunContext, current_run


@pytest.mark.parametrize("day,expected", [
    ("2026-02-23", "节假日休市"), ("2026-02-24", "交易日"),
    ("2026-10-01", "节假日休市"), ("2026-10-10", "周末休市"),
    ("2030-10-01", "日历未知")])
def test_calendar(day, expected):
    assert trading.day_type(date.fromisoformat(day)) == expected


def test_suspension_needs_positive_evidence(monkeypatch):
    now = datetime(2026, 12, 21, 10)
    row = dict(SECURITY_CODE="603213", SUSPEND_START_TIME="2026-12-04 09:30:00", SUSPEND_EXPIRE="连续停牌")
    rows = [row]
    monkeypatch.setattr(utils, "em_datacenter", lambda *a, **kw: {"result": {"data": rows, "count": 1}})
    assert trading.suspension("603213", now).startswith("停牌（")
    assert trading.suspension("600519", now) == "未列入停牌名单"
    rows.clear()
    assert trading.suspension("603213", now) == "停牌状态未知"


@pytest.mark.parametrize("bad", [{"success": False, "code": 9501, "result": {"data": [1]}},
                                 {"rc": 102, "data": {"price": 10}},
                                 {"success": True, "result": {"data": []}}, {"ErrCode": -999}])
def test_bad_business_result_is_not_used_or_cached(monkeypatch, bad):
    response = Mock(status_code=200)
    response.json.side_effect = [bad, {"rc": 0, "data": {"price": 30}}]
    monkeypatch.setattr(utils.requests, "get", Mock(return_value=response))
    assert utils._em_get("https://example.com/feed") is None
    assert utils._em_get("https://example.com/feed")["data"]["price"] == 30


def test_l1_stale_redis_failure_and_cutoff(monkeypatch):
    clock = Mock(return_value=100)
    monkeypatch.setattr(feed_cache.time, "time", clock)
    monkeypatch.setattr(feed_cache.config, "REDIS_URL", "redis://offline")
    monkeypatch.setattr(feed_cache, "client", Mock(side_effect=RedisError()))
    trace = []
    token = feed_cache.sources.set(trace)
    try:
        assert feed_cache.fetch(1, "feed", 10, lambda: {"px": 1})["px"] == 1
        assert trace[-1]["cache_error"]
        clock.return_value = 115
        assert feed_cache.fetch(1, "feed", 10, lambda: None)["px"] == 1
        assert trace[-1]["state"] == "stale" and trace[-1]["fetched"] == 100
        clock.return_value = 120
        assert feed_cache.fetch(1, "feed", 10, lambda: None) is None
    finally:
        feed_cache.sources.reset(token)


def test_qfq_does_not_pass_through_raw_day(monkeypatch):
    data = {"day": [["2026-12-18", "1", "1", "1", "1", "1"]]}
    request = Mock(return_value={"data": {"sh510300": data}})
    monkeypatch.setattr(utils, "_request_json", request)
    assert utils.tx_kline("510300", fqt=1).empty
    assert request.call_args.kwargs["params"]["param"].endswith(",qfq")
    data["qfqday"] = [["2026-12-18", "2", "2", "2", "2", "2"]]
    assert utils.tx_kline("510300")["Close"].iloc[0] == 2


def test_reference_price_requires_same_snapshot_consistency(monkeypatch):
    tx = dict(category="ETF", name="ETF", as_of="2025-12-19T10:30:00+08:00",
              price=4.077, amount_wan=1, volume=1, float_cap_yi=2,
              iopv_candidate=4.0748, premium_candidate=.05)
    monkeypatch.setattr(utils, "tx_realtime", lambda code: tx)
    monkeypatch.setattr(utils, "_em_get", lambda *a, **kw: None)
    monkeypatch.setattr(funds, "_api", lambda *a, **kw: {"LSJZList": [{"FSRQ": "2025-12-18", "DWJZ": "4.0694"}]})
    assert funds.quote("510300")["折溢价率(%)"] == .054
    tx["premium_candidate"] = 3
    out = funds.quote("510300")
    assert out["折溢价率(%)"] is None and out["单位净值(元)"] == 4.0694


def test_nested_provenance_and_history_isolation():
    ctx = RunContext("x", None, "a")
    token = current_run.set(ctx)
    try:
        evidence.capture("get_etf_holdings", "510300",
                         {"持仓截止期": "2026-09-30", "前十大持仓": [{"占净值比(%)": 3.56}]},
                         [{"state": "stale", "host": "source", "fetched": 23}])
        data = {"response": "持仓情况"}
        evidence.attach(ctx, data)
        assert "过期缓存" in data["response"]
        snap = data["evidence"]["snapshots"][0]
        assert snap["fields"]["前十大持仓"][0]["占净值比(%)"] == 3.56
        history = [{"role": "system", "content": "旧指令"}, {"role": "user", "content": "ETF"},
                   {"role": "tool", "content": "过时记录"},
                   {"role": "assistant", "content": "最新价123.45", "_evidence": data["evidence"]},
                   {"role": "user", "content": "现在呢"}]
        context = json.dumps(agent.fresh_context(history), ensure_ascii=False)
        assert "510300" in context and "123.45" not in context and "过时记录" not in context
        assert history[3]["content"] == "最新价123.45"
    finally:
        current_run.reset(token)


def test_timeout_and_concurrent_success(monkeypatch):
    class Slow:
        async def ainvoke(self, args):
            await asyncio.sleep(1)
    monkeypatch.setenv("TIMEOUT_GET_MARKET_DATA", "0.02")
    monkeypatch.setitem(agent.TOOL_MAP, "get_market_data", Slow())
    monkeypatch.setitem(agent.TOOL_MAP, "get_industry", lambda ticker: {"行业": "银行Ⅱ"})
    calls = [{"id": str(i), "function": {"name": name, "arguments": '{"ticker":"000001"}'}}
             for i, name in enumerate(["get_market_data", "get_industry"])]
    messages = []
    asyncio.run(agent._execute_tools_async({"choices": [{"message": {"tool_calls": calls}}]}, messages))
    assert "数据查询超时" in messages[1]["content"] and "银行Ⅱ" in messages[2]["content"]


def test_owner_usage_and_cache_split(monkeypatch):
    rid, _ = job_store.submit("a", None, "test", "analyze", None, "ip")
    token = current_run.set(RunContext(rid, None, "a"))
    try:
        llm._account("deepseek-flash", "tools", time.perf_counter(), {"usage": {
            "prompt_tokens": 40, "completion_tokens": 20, "prompt_cache_hit_tokens": 12,
            "prompt_cache_miss_tokens": 28}}, True)
    finally:
        current_run.reset(token)
    daily = job_store.owner_usage("a")["daily"]
    assert daily["cache_hit_tokens"] == 12 and daily["cache_miss_tokens"] == 28
    assert job_store.owner_usage("b")["total"]["calls"] == 0
    assert llm.cache_usage({"prompt_cache_hit_tokens": 5, "prompt_cache_miss_tokens": 7}, 9) == (None, None)


def test_multiple_securities_and_distinct_metrics():
    rows = [{"code": "000001", "fields": {"动态市盈率": 4.5, "静态市盈率": 5.5}},
            {"code": "600519", "fields": {"动态市盈率": 22}}]
    assert not evidence.audit("000001 动态市盈率4.5\n600519 动态市盈率22", rows)
    assert evidence.audit("000001 动态市盈率5.5", rows)
    assert evidence.audit("PB 为 3", [{"code": "600519", "fields": {"PB(MRQ)": 3}}])


def test_concurrent_failure_is_shared_but_does_not_poison_cache():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    barrier = Barrier(4)
    loader = Mock(side_effect=lambda: time.sleep(.08))

    def run(_):
        barrier.wait(timeout=3)
        return feed_cache.fetch("same", "host", 5, loader)

    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(run, range(4))) == [None] * 4
    assert loader.call_count == 1
    assert feed_cache.fetch("same", "host", 5, lambda: {"price": 20})["price"] == 20


def test_specific_tool_selection_and_normalization():
    choices = agent.schemas_for([{"role": "user", "content": "茅台的股息率和ROE是多少"}])
    assert {s["function"]["name"] for s in choices} == {"resolve_stock_code", "get_financials"}
    def key(ticker):
        return agent._tool_call_key({"function": {"name": "get_financials",
                                                "arguments": json.dumps({"ticker": ticker})}})
    assert key("600519.SH") == key("600519")


def test_flow_audit_converts_units():
    rows = [{"code": "600519", "fields": {"主力净流入_5日(万)": 15000}}]
    assert not evidence.audit("近5日主力净流入1.50亿元", rows)
    assert evidence.audit("近5日主力净流入1.50万元", rows)
    assert not evidence.audit("近5日主力净流入1.50亿元，近5日主力净流入15000万元", rows)


def test_owner_usage_via_api():
    from fastapi.testclient import TestClient
    from backend.app.main import app
    client = TestClient(app)
    assert client.get("/api/usage?day=2026-12-01").json()["daily"]["calls"] == 0
    assert client.get("/api/usage?day=2026-13-01").status_code == 422


def test_annual_revenue_not_used_for_ttm_ps(monkeypatch):
    from datetime import date
    import importlib
    valuation = importlib.import_module("backend.app.services.fetchers.fetch_valuation")
    day = date(2026, 1, 5)
    rows = {day: {"PS_TTM": 10.96}}
    monkeypatch.setattr(valuation, "history", lambda code: rows)
    result = valuation.fetch_valuation("600519", market_cap=900, latest_revenue=100)
    assert result["ps_ttm"] == 10.96 and result["ps_annual"] == 9
    rows[day].clear()
    assert valuation.fetch_valuation("600519", 900, 100)["ps_ttm"] is None


def test_followup_eval_uses_context_without_old_numbers(monkeypatch):
    from scripts.run_eval import _score_one
    calls = []

    async def model(messages, tools):
        calls.append(messages.copy())
        return {"choices": [{"message": {"content": "暂无可用数据"}}]}

    async def identity(messages, text):
        return text

    monkeypatch.setattr(agent, "_call_llm_async", model)
    monkeypatch.setattr(agent, "_verify_conclusion", identity)
    monkeypatch.setattr(agent, "_enforce_output_format", identity)
    result = asyncio.run(_score_one({"id": "check", "query": "它的估值呢", "expected_tools": [],
                                     "previous_question": "平安银行000001最新价是123.45吗"}))
    assert "error" not in result and len(calls) == 1
    assert "000001" in calls[0][1]["content"] and "123.45" not in calls[0][1]["content"]
    assert calls[0][-1]["content"] == "它的估值呢"


def test_tool_filter_keeps_all_golden_requirements():
    from backend.app.services.eval_harness import load_golden
    for case in load_golden():
        choices = agent.schemas_for([{"role": "user", "content": case["query"]}])
        available = {s["function"]["name"] for s in choices}
        assert set(case["expected_tools"]) <= available, case["id"]
