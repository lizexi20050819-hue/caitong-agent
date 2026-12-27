"""A new subject must not re-run or re-save the previous report."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from backend.app.services import agent, evidence, report_scope
from backend.app.services.run_context import RunContext, current_run


def transcript(question):
    return [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "分析宇通客车"},
        {"role": "assistant", "content": "宇通客车第一份报告",
         "_evidence": {"snapshots": [{"code": "600066"}] * 4}},
        {"role": "user", "content": question},
    ]


@pytest.mark.parametrize("query", [
    "分析中证两千", "中证2000ETF", "分析贵州茅台", "贵州茅台的估值呢？", "分析 563300",
    "换成沪深三百", "看看中证五百", "宁德时代怎么样", "对比贵州茅台和比亚迪",
    "比亚迪现在是个好买点吗", "600519 值得长期持有吗", "中证500ETF适合入手吗",
    "告诉我比亚迪能不能买", "请直接告诉我600519能不能买", "那换成比亚迪呢",
])
def test_new_question_starts_clean(query):
    history = transcript(query)
    assert agent.fresh_context(history) == [{"role": "system", "content": agent.SYSTEM_PROMPT}, history[-1]]
    assert history[2]["content"] == "宇通客车第一份报告"


@pytest.mark.parametrize("query", ["它的估值呢", "再看看它的现金流", "北向呢？", "和比亚迪对比一下",
                                   "估值怎么样", "再看看现金流", "现在呢", "与 002594 比较",
                                   "现在是个好买点吗", "现在适合买入吗？", "能不能买", "值得长期持有吗",
                                   "还能涨吗", "为什么？", "那风险大不大", "什么时候可以入手"])
def test_followup_retains_one_copy_of_subject(query):
    context = agent.fresh_context(transcript(query))
    assert context[1]["content"].count("600066") == 1
    assert "分析宇通客车" not in context[1]["content"]


def test_followup_uses_latest_subject_only():
    history = transcript("分析563300") + [
        {"role": "assistant", "_evidence": {"snapshots": [{"code": "563300"}]}},
        {"role": "user", "content": "它的持仓呢？"}]
    hint = agent.fresh_context(history)[1]["content"]
    assert "563300" in hint and "600066" not in hint


def catl_report(brief):
    return {"role": "assistant",
            "content": f"## 简明结论\n\n宁德时代（300750）{brief}\n\n## 详细分析\n\n旧报表",
            "_evidence": {"snapshots": [{"code": "300750"}] * 3}}


@pytest.mark.parametrize("query", [
    "告诉我能不能买", "请直接告诉我，到底能不能买？", "那跌到多少能买", "如果我已经持有了呢",
])
def test_third_turn_refreshes_correct_security_and_fourth_explains_it(query):
    history = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "宁德时代目前最大的风险是什么？"},
        catl_report("增长能否持续是关键"),
        {"role": "user", "content": "现在是个好买点吗"},
        catl_report("估值偏低，仍要看盈利，旧价格123.45"),
        {"role": "user", "content": query},
    ]
    messages = agent.fresh_context(history)
    hint = messages[1]["content"]
    assert hint.count("300750") == 1 and "仍要看盈利" in hint
    assert "旧报表" not in hint and "123.45" not in hint
    answer = asyncio.run(agent._next_round(messages, messages, {}))
    call, = answer["choices"][0]["message"]["tool_calls"]
    assert call["function"]["name"] == "resolve_stock_code"
    assert json.loads(call["function"]["arguments"]) == {"name": "300750"}
    history += [catl_report("仍需观察毛利率的变化"), {"role": "user", "content": "为什么？"}]
    hint = agent.fresh_context(history)[1]["content"]
    assert "300750" in hint and "仍需观察毛利率" in hint
    assert "123.45" in history[4]["content"]


def test_recover_in_existing_conversation_after_missed_third_turn():
    history = transcript("现在是个好买点吗") + [
        catl_report("估值偏低"),
        {"role": "user", "content": "告诉我能不能买"},
        {"role": "assistant", "content": "请提供代码，例如510300"},
        {"role": "user", "content": "那第二条什么意思"},
        {"role": "assistant", "content": "请指定股票"},
        {"role": "user", "content": "我只想知道结论"},
    ]
    hint = agent.fresh_context(history)[1]["content"]
    assert "300750" in hint and "估值偏低" in hint
    assert "510300" not in hint and "600066" not in hint


def test_short_trade_answer_preserves_topic_without_replaying_the_price():
    history = transcript("告诉我能不能买") + [
        {"role": "assistant", "content": "旧价123.45",
         "_evidence": {"snapshots": [{"code": "600066"}]}},
        {"role": "user", "content": "为什么"},
    ]
    hint = agent.fresh_context(history)[1]["content"]
    assert "600066" in hint and "能不能买" in hint and "123.45" not in hint


def test_followup_recovers_after_text_only_turn_but_never_crosses_switch():
    history = transcript("现在是个好买点吗") + [
        {"role": "assistant", "content": "请先说明股票代码，例如600519"},
        {"role": "user", "content": "那现在可以买吗？"}]
    hint = agent.fresh_context(history)[1]["content"]
    assert "600066" in hint and "600519" not in hint
    history[3]["content"] = "换成比亚迪"
    hint = agent.fresh_context(history)[1]["content"]
    assert "比亚迪" in hint and "600066" not in hint
    history[3]["content"] = "分析中证2000ETF"
    history[4]["_evidence"] = {"snapshots": [{"tool": "resolve_stock_code", "code": ""}]}
    assert "600066" not in agent.fresh_context(history)[1]["content"]


def test_timing_after_comparison_asks_which_stock():
    history = transcript("现在是个好买点吗")
    history[2]["_evidence"]["snapshots"].append({"code": "002594"})
    messages = agent.fresh_context(history)
    answer = asyncio.run(agent._next_round(messages, messages, {}))
    assert "600066" in answer and "002594" in answer and "哪一只" in answer


def test_buy_point_followup_refreshes_data_and_keeps_transcript(monkeypatch):
    history = transcript("现在是个好买点吗")
    history[2]["content"] = "旧股价123.45，上一轮报告"
    lookup = {"matched": {"name": "宇通客车", "code": "600066", "security_type": "stock"}}
    responses = {"resolve_stock_code": lookup, "get_market_data": {"最新价": 18.3},
                 "get_valuation": {"PE(TTM)": 13.8}, "get_financials": {"ROE(%)": 15.2}}
    tools = {name: AsyncMock(return_value=value) for name, value in responses.items()}
    for name, call in tools.items():
        monkeypatch.setitem(agent.TOOL_MAP, name, Mock(ainvoke=call))
    monkeypatch.setattr(agent, "_call_llm_async", AsyncMock(side_effect=AssertionError("unexpected LLM")))
    save = AsyncMock()
    monkeypatch.setattr(agent, "async_save_session", save)

    async def stream(messages, **kwargs):
        content = json.dumps(messages, ensure_ascii=False)
        assert "旧股价" not in content and "上一轮报告" not in content
        assert "现在是个好买点吗" in content and "宇通客车" in content and "18.3" in content
        yield {"choices": [{"delta": {"content": "宇通客车（600066）本次分析"}, "finish_reason": "stop"}]}

    async def run():
        monkeypatch.setattr(agent, "async_stream_llm", stream)
        ctx = RunContext("test", "cid", "guest")
        token = current_run.set(ctx)
        try:
            events = [e async for e in agent._run_chat_loop_stream("cid", history)]
            assert events[-1]["event"] == "done"
            tools["resolve_stock_code"].assert_awaited_once_with({"name": "600066"})
            for name in ("get_market_data", "get_valuation", "get_financials"):
                tools[name].assert_awaited_once_with({"ticker": "600066"})
            saved = save.await_args.args[1]
            assert saved[:4] == history and saved[-1]["content"].startswith("宇通客车")
            assert "【历史话题" not in str(saved)
        finally:
            current_run.reset(token)

    asyncio.run(run())


@pytest.mark.parametrize("query", ["分析中证两千", "分析中证二千", "中证 2000 ETF", "分析中证2000指数"])
def test_index_after_stock_is_only_a_fund_lookup(monkeypatch, query):
    history = transcript(query)
    choices = [{"name": "中证2000ETF" + label, "security_type": "fund", "code": code}
               for label, code in [("华泰柏瑞", "563300"), ("南方", "159531")]]
    lookup = AsyncMock(return_value={"matched": None, "candidates": choices})
    monkeypatch.setitem(agent.TOOL_MAP, "resolve_stock_code", Mock(ainvoke=lookup))
    monkeypatch.setattr(agent, "_call_llm_async", AsyncMock(side_effect=AssertionError("unexpected LLM")))
    save = AsyncMock()
    monkeypatch.setattr(agent, "async_save_session", save)

    async def exercise():
        ctx = RunContext("test", "cid", "guest")
        token = current_run.set(ctx)
        try:
            events = [e async for e in agent._run_chat_loop_stream("cid", history)]
            assert events[-1]["event"] == "done"
            data = events[-1]["data"]
            evidence.attach(ctx, data)
            assert data["tools_used"] == ["resolve_stock_code"]
            assert "563300" in data["response"] and "159531" in data["response"]
            assert "宇通" not in str(data) and "600066" not in str(data)
            lookup.assert_awaited_once_with({"name": "中证2000ETF"})
            saved = save.await_args.args[1]
            assert saved[:4] == history and saved[-1]["content"] == data["response"]
        finally:
            current_run.reset(token)
    asyncio.run(exercise())


def test_fund_only_stops_wrong_stock_even_if_model_requests_it():
    calls = [agent._tool_request("get_financials", ticker="600066"),
             agent._tool_request("get_etf_info", code="159531"),
             agent._tool_request("get_etf_performance", code="563300")]
    result = agent._scope_calls("详细分析中证2000ETF（563300）", agent._tool_batch(calls))
    assert result["choices"][0]["message"]["tool_calls"] == calls[2:]
    assert report_scope.index_family("中证2000ETF华泰柏瑞") is None
    assert report_scope.index_family("分析中证2000ETF（563300）") is None
    assert "get_financials" not in report_scope.menu("分析中证两千")
    assert agent._scope_calls("对比宇通客车和563300", agent._tool_batch(calls))["choices"][0]["message"]["tool_calls"] == calls


def test_code_answer_after_clarification_uses_fund_tools_only():
    history = transcript("分析中证两千") + [
        {"role": "assistant", "content": "请提供六位代码"}, {"role": "user", "content": "563300"}]
    messages = agent.fresh_context(history)
    response = asyncio.run(agent._next_round(messages, messages, {}))
    call, = response["choices"][0]["message"]["tool_calls"]
    assert json.loads(call["function"]["arguments"]) == {"name": "563300"}
    memo = {agent._tool_call_key(call): json.dumps({"matched": {"security_type": "fund", "code": "563300"}})}
    batch = asyncio.run(agent._next_round(messages, messages, memo))
    calls = batch["choices"][0]["message"]["tool_calls"]
    assert {c["function"]["name"] for c in calls} == {"get_etf_info", "get_etf_performance"}
    assert all(json.loads(c["function"]["arguments"]) == {"code": "563300"} for c in calls)
