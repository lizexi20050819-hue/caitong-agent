"""Interactive stock resolution must not block on a full-market refresh."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
import requests

from backend.app.services import agent, security_lookup, tools
from backend.app.services.fetchers import utils


@pytest.fixture
def directory(tmp_path, monkeypatch):
    monkeypatch.setattr(utils, "_local_cache_path", lambda file: str(tmp_path / file))
    for fn in ("sina_stock_map", "sina_fund_map", "em_stock_map", "em_fund_map"):
        monkeypatch.setattr(utils, fn, lambda: pytest.fail("unexpected full-market fetch"))
    return tmp_path


def lookup(name):
    return tools.resolve_stock_code.invoke({"name": name})


def test_local_resolution_and_refresh(directory, monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **kw: pytest.fail("local match needs no network"))
    stocks = directory / "stock_list.json"
    stocks.write_text('{"贵州茅台":"600519"}', encoding="utf-8")
    funds = [{"name": "沪深300ETF", "code": code, "type": "ETF"} for code in ["510300", "510310"]]
    (directory / "fund_list.json").write_text(json.dumps({"沪深300ETF": funds}), encoding="utf-8")
    assert lookup("贵州茅台")["matched"]["code"] == "600519"
    assert lookup("600519")["matched"]["name"] == "贵州茅台"
    assert lookup("沪深300etf")["matched"] is None
    assert lookup("510300")["matched"]["security_type"] == "fund"
    stocks.write_text('{"贵州茅台":"600519","平安银行":"000001"}', encoding="utf-8")
    assert lookup("平安银行")["matched"]["code"] == "000001"


@pytest.mark.parametrize("existing", [None, '{"XD贵州茅":"600519"}', "malformed"])
def test_single_targeted_search(directory, monkeypatch, existing):
    if existing:
        (directory / "stock_list.json").write_text(existing, encoding="utf-8")
    results = "hk~600519~贵州茅台~gzmt~GP-A^sh~600519~贵州茅台~gzmt~GP-A^sz~000001~平安银行~payh~GP-A"
    get = Mock(return_value=Mock(content=("v_hint=" + json.dumps(results)).encode()))
    monkeypatch.setattr(requests, "get", get)
    for _ in range(2):
        r = lookup("贵州茅台")
        assert r["matched"]["code"] == "600519" and len(r["candidates"]) == 1
    assert get.call_count == 1
    assert get.call_args.kwargs["params"]["q"] == "贵州茅台"
    assert sum(get.call_args.kwargs["timeout"]) < 6


def test_unavailable_upstream_does_not_guess(directory, monkeypatch):
    get = Mock(side_effect=requests.Timeout())
    monkeypatch.setattr(requests, "get", get)
    assert "六位代码" in lookup("贵州茅台")["error"]
    assert get.call_count == 1
    assert lookup("600519")["matched"]["security_type"] == "unknown"
    assert "error" in lookup(" ")
    assert get.call_count == 2


def test_progress_precedes_lookup_and_timeout_does_not_block(monkeypatch):
    call = {"id": "1", "function": {"name": "resolve_stock_code", "arguments": '{"name":"贵州茅台"}'}}
    result = {"choices": [{"message": {"tool_calls": [call]}}]}
    monkeypatch.setattr(agent, "_needs_plan", lambda _: False)
    monkeypatch.setattr(agent, "_call_llm_async", AsyncMock(return_value=result))
    slow = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setitem(agent.TOOL_MAP, "resolve_stock_code", Mock(ainvoke=slow))

    async def run():
        gen = agent._run_chat_loop_stream("cid", [{"role": "user", "content": "分析一下贵州茅台"}])
        try:
            assert (await anext(gen))["event"] == "progress"
            assert "证券代码" in (await anext(gen))["data"]["message"]
            slow.assert_not_called()
            event = await anext(gen)
            assert event["event"] == "tool_result" and "查询超时" in event["data"]["preview"]
            assert event["data"]["name"] == "resolve_stock_code"
        finally:
            await gen.aclose()
    asyncio.run(run())
