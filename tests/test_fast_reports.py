"""Fast reports must keep provenance, explicit tools and stream integrity."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from backend.app.services import agent, evidence, report_scope
from backend.app.services.eval_harness import DEFAULT_GOLDEN, load_golden
from backend.app.services.run_context import current_run, RunContext


def lookup(name="平安银行", code="000001", kind="stock"):
    return {"resolve_stock_code|" + json.dumps({"name": name}, ensure_ascii=False):
            json.dumps({"matched": {"code": code, "security_type": kind, "name": name}})}


def tools(batch):
    return [c["function"]["name"] for c in batch["choices"][0]["message"]["tool_calls"]]


def test_shortlist_keeps_required_golden_tools():
    for row in load_golden(DEFAULT_GOLDEN):
        menu = report_scope.menu(row["query"])
        if menu is not None:
            assert set(row.get("expected_tools", [])) <= menu, row["id"]


@pytest.mark.parametrize("query,wanted", [
    ("全面分析平安银行", {"get_market_data", "get_valuation", "get_financials"}),
    ("平安银行现在低估了吗", {"get_valuation", "get_financials"}),
    ("平安银行的主力资金怎么样", {"get_capital_flow"}),
    ("分析平安银行的龙虎榜和技术指标", {"get_lhb_data", "get_support_resistance"}),
    ("平安银行的行业估值和券商研报", {"get_industry", "get_valuation", "get_research"}),
    ("平安银行五年估值分位", {"get_valuation"}),
    ("平安银行过去五年的市盈率", {"get_valuation"}),
    ("平安银行只看偿债风险", {"get_financials"}),
])
def test_resolved_dimensions(query, wanted):
    calls = agent._after_lookup(query, lookup())
    assert set(tools(calls)) == wanted
    memo = lookup()
    for call in calls["choices"][0]["message"]["tool_calls"]:
        memo[agent._tool_call_key(call)] = '{"error":"数据查询超时"}'
    assert agent._ready_to_write(query, memo)  # must disclose failure, not loop


def test_keep_advanced_options_and_comparison():
    assert report_scope.menu("对平安银行做深度分析") is None
    assert report_scope.menu("完整分析平安银行") is None
    assert report_scope.menu("分析平安银行，不要估值") is None
    assert agent._after_lookup("招商银行和宁德时代哪个值得投资", lookup("招商银行", "600036")) is None
    names = lookup("招商银行", "600036") | lookup("宁德时代", "300750")
    batch = agent._after_lookup("招商银行和宁德时代哪个更值得投资", names)
    assert len(tools(batch)) == 6
    assert "get_research" not in tools(batch)
    assert not agent._ready_to_write("600036 和 300750 的 ROE", {'get_financials|"600036"': "{}"})
    failed = {'resolve_stock_code|{}': '{"error":"未匹配到标的"}'}
    assert agent._after_lookup("招商银行和另一家公司的ROE", lookup() | failed) is None


def test_check_continuous_decline_by_year():
    fields = {"年份": ["2022", "2023", "2024", "2025"],
              "净利润历史(亿)": [455.16, 464.55, 445.08, 426.33],
              "营收历史(亿)": [1798.95, 1646.99, 1466.95, 1314.42]}
    rows = [{"tool": "get_financials", "code": "000001", "fields": fields}]
    flags = evidence.audit("净利润自 2022 年 455.16 亿元连续三年下滑", rows)
    assert len(flags) == 1 and "2023年为464.55亿元" in flags[0]
    assert not evidence.audit("营收连续三年下滑，净利润连续2年下降", rows)
    assert evidence.audit("2025 年营收与净利首次转负", rows)
    assert not evidence.audit("2025 年营收与净利增速首次转负", rows)
    fields["年份"][2] = "2023"
    assert "缺少完整年报" in evidence.audit("营收连续三年下降", rows)[0]


def test_quote_and_valuation_require_distinct_basis():
    rows = [{"code": "600519", "tool": "get_market_data", "as_of": "2026-12-25T10:21:23+08:00",
             "fields": {"PE(TTM)": 23.33, "PB": 8.01}},
            {"code": "600519", "tool": "get_valuation", "as_of": "2026-12-24",
             "fields": {"PE(TTM)": 23.23, "PB(MRQ)": 7.04}}]
    assert not evidence.audit("2026-12-25 PE(TTM) 23.33，行情源 PB 8.01\n2026-12-24 PE(TTM) 23.23", rows)
    assert evidence.audit("2026-12-25 PE(TTM) 23.23", rows)
    assert evidence.audit("PE(TTM) 23.23", rows)
    assert evidence.audit("行情源 PB 7.04", rows)


def test_etf_ambiguity_and_type():
    memo = {"resolve_stock_code|{}": json.dumps({"matched": None, "candidates": [
        {"code": "510300", "name": "沪深300ETF华泰柏瑞"}, {"code": "510310", "name": "沪深300ETF易方达"}]})}
    answer = agent._after_lookup("沪深300ETF有溢价吗", memo)
    assert "510300" in answer and "510310" in answer and "请提供" in answer
    assert tools(agent._after_lookup("510300折溢价", lookup("ETF", "510300", "fund"))) == ["get_etf_info"]


def test_recognize_two_line_score():
    assert not agent._needs_scoring_block("### 综合评分\n**70/100**\n" + "正文" * 300)
    assert agent._needs_scoring_block("### 综合评分\n未评分\n" + "正文" * 300)


@pytest.mark.parametrize("instruction", [
    agent.SYSTEM_PROMPT, agent._WRITE_ONCE, agent._VERIFY_INSTRUCTION, agent._FORMAT_CORRECTION,
])
def test_report_order_for_new_readers(instruction):
    assert instruction.index("## 简明结论") < instruction.index("## 详细分析")
    assert "风险" in instruction
    assert "先写综合评分" not in instruction


def test_short_stream_runs_once_after_data(monkeypatch):
    async def run():
        question = "000001最新价"
        messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": question}]
        model = AsyncMock(side_effect=AssertionError("no separate plan, draft or formatting request"))
        monkeypatch.setattr(agent, "_call_llm_async", model)
        resolver = Mock(ainvoke=AsyncMock(return_value=json.loads(next(iter(lookup().values())))))
        quote = Mock(ainvoke=AsyncMock(return_value={"代码": "000001", "最新价": 12.06, "涨跌幅%": -.33}))
        monkeypatch.setitem(agent.TOOL_MAP, "resolve_stock_code", resolver)
        monkeypatch.setitem(agent.TOOL_MAP, "get_market_data", quote)
        monkeypatch.setattr(agent, "async_save_session", AsyncMock())
        streams = []

        async def chunks(msgs, **kwargs):
            assert len([m for m in msgs if m["role"] == "tool"]) == 2
            streams.append(msgs)
            yield {"choices": [{"delta": {"content": "最新价为15.50元"}, "finish_reason": "stop"}]}

        monkeypatch.setattr(agent, "async_stream_llm", chunks)
        ctx = RunContext("test", "cid", "guest")
        token = current_run.set(ctx)
        try:
            events = [e async for e in agent._run_chat_loop_stream("cid", messages)]
            assert events[-1]["event"] == "done" and len(streams) == 1
            answer = events[-1]["data"]
            evidence.attach(ctx, answer)
            assert "数字待复核" in answer["response"]
            assert len(answer["evidence"]["snapshots"]) == 2
            assert [e["data"]["name"] for e in events if e["event"] == "tool_result"] == [
                "resolve_stock_code", "get_market_data"]
            model.assert_not_awaited()
        finally:
            current_run.reset(token)

    asyncio.run(run())
