"""A new subject must not re-run or re-save the previous report."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from backend.app.services import agent, conversation_memory, evidence, report_scope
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
def test_new_question_is_the_only_active_task(query):
    history = transcript(query)
    messages = agent.fresh_context(history)
    assert [m for m in messages if m["role"] == "user"] == [history[-1]]
    assert messages[1] == agent.fresh_context(transcript("为什么"))[1]
    assert history[2]["content"] == "宇通客车第一份报告"


def excerpt(messages):
    return json.loads(messages[1]["content"].removeprefix(conversation_memory.PREFIX))


@pytest.mark.parametrize("query", ["它的估值呢", "再看看它的现金流", "北向呢？", "和比亚迪对比一下",
                                   "估值怎么样", "再看看现金流", "现在呢", "与 002594 比较",
                                   "现在是个好买点吗", "现在适合买入吗？", "能不能买", "值得长期持有吗",
                                   "还能涨吗", "为什么？", "那风险大不大", "什么时候可以入手",
                                   "别绕弯子了，能不能买", "上面第二条我没看懂", "直接给个准话",
                                   "跌到多少才划算", "手里有一百股，成本太高了咋办", "风险里最要命的是哪一个"])
def test_followup_retains_one_copy_of_subject(query):
    context = agent.fresh_context(transcript(query))
    assert context[1]["content"].count("600066") == 1
    assert excerpt(context)["近期"][0]["问"] == "分析宇通客车"


def test_followup_can_distinguish_latest_subject_from_previous_one():
    history = transcript("分析563300") + [
        {"role": "assistant", "_evidence": {"snapshots": [{"code": "563300"}]}},
        {"role": "user", "content": "它的持仓呢？"}]
    rows = excerpt(agent.fresh_context(history))["近期"]
    assert [row["查询"] for row in rows] == ["600066", "563300"]


def catl_report(brief):
    return {"role": "assistant",
            "content": f"## 简明结论\n\n宁德时代（300750）{brief}\n\n## 详细分析\n\n旧报表",
            "_evidence": {"snapshots": [{"code": "300750"}] * 3}}


def test_audit_notices_do_not_displace_the_previous_explanation():
    answer = catl_report("公司利润下滑\n- 为什么 竞争激烈\n- 主要风险 负债偏高")
    original = ("> **含过期缓存，请核对数据日期，不能作为实时行情。**\n\n"
                "> **数字待复核**  " + "报告写作123.45，采集值为123.40；" * 25 + "\n\n" + answer["content"])
    answer["content"] = original
    history = transcript("分析宁德时代") + [answer, {"role": "user", "content": "上面第二条我没看懂"}]
    last = excerpt(agent.fresh_context(history))["近期"][-1]["答"]
    assert "过期" in last and "待复核" in last and "第2条 主要风险 负债偏高" in last
    assert "报告写作" not in last and answer["content"] == original


@pytest.mark.parametrize("query", [
    "告诉我能不能买", "请直接告诉我，到底能不能买？", "那跌到多少能买", "如果我已经持有了呢",
])
def test_third_turn_refreshes_correct_security_and_fourth_explains_it(monkeypatch, query):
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
    assert excerpt(messages)["近期"][-1]["查询"] == "300750" and "仍要看盈利" in hint
    assert "旧报表" not in hint and "123.45" not in hint
    model = AsyncMock(return_value=agent._tool_batch([agent._tool_request("resolve_stock_code", name="300750")]))
    monkeypatch.setattr(agent, "_call_llm_async", model)
    answer = asyncio.run(agent._next_round(messages, messages, {}))
    model.assert_awaited_once()
    assert model.await_args.args[0][1:] == messages[1:]
    assert model.await_args.args[0][0]["content"] == agent._LOOKUP_PROMPT
    assert messages[0]["content"] == agent.SYSTEM_PROMPT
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
    assert "510300" not in hint and hint.index("600066") < hint.index("300750")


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
    last = excerpt(agent.fresh_context(history))["近期"][-1]
    assert "比亚迪" in last["问"] and "查询" not in last
    history[3]["content"] = "分析中证2000ETF"
    history[4]["_evidence"] = {"snapshots": [{"tool": "resolve_stock_code", "code": ""}]}
    assert excerpt(agent.fresh_context(history))["近期"][-1]["待确认"] == "未匹配"


def test_timing_after_comparison_asks_which_stock(monkeypatch):
    history = transcript("现在是个好买点吗")
    history[2]["_evidence"]["snapshots"].append({"code": "002594"})
    messages = agent.fresh_context(history)
    assert set(excerpt(messages)["近期"][-1]["查询"].split("、")) == {"600066", "002594"}
    clarification = {"choices": [{"message": {"content": "请问是哪一只？"}}]}
    model = AsyncMock(return_value=clarification)
    monkeypatch.setattr(agent, "_call_llm_async", model)
    assert asyncio.run(agent._next_round(messages, messages, {})) == clarification
    model.assert_awaited_once()


def test_model_can_switch_by_name_and_only_new_code_is_queried(monkeypatch):
    messages = agent.fresh_context(transcript("别绕弯子了，告诉我比亚迪能不能买"))
    selected = agent._tool_batch([agent._tool_request("resolve_stock_code", name="比亚迪")])
    model = AsyncMock(return_value=selected)
    monkeypatch.setattr(agent, "_call_llm_async", model)
    assert asyncio.run(agent._next_round(messages, messages, {})) == selected
    call, = selected["choices"][0]["message"]["tool_calls"]
    memo = {agent._tool_call_key(call): json.dumps({"matched": {"code": "002594", "security_type": "stock"}})}
    result = asyncio.run(agent._next_round(messages, messages, memo))
    calls = result["choices"][0]["message"]["tool_calls"]
    assert {c["function"]["name"] for c in calls} == {"get_financials", "get_market_data", "get_valuation"}
    assert all(json.loads(c["function"]["arguments"]) == {"ticker": "002594"} for c in calls)
    model.assert_awaited_once()


def test_long_conversation_keeps_user_constraints_and_recent_explanations():
    history = transcript("我成本是17.25元，计划拿两年，最多承受5%的回撤")
    history.append({"role": "assistant", "content": "知道了。"})
    for i in range(100):
        history.extend([
            {"role": "user", "content": f"问题{i}"},
            {"role": "assistant", "tool_calls": [{"id": str(i)}], "content": "隐藏推理"},
            {"role": "tool", "content": "历史原始行情" * 100},
            {"role": "assistant", "content": "答复\n- 为什么 解释\n- 主要风险 毛利下滑\n## 详细分析\n历史表格"},
        ])
    history.append({"role": "user", "content": "结合我刚才提到的成本，" + "详细" * 100})
    messages = agent.fresh_context(history)
    assert not agent._needs_plan(messages)
    assert messages[-1] == history[-1]
    memory = messages[1]["content"]
    assert all(t in memory for t in ("600066", "17.25元", "两年", "5%", "第2条 主要风险 毛利下滑"))
    assert all(t not in memory for t in ("隐藏推理", "历史原始行情", "历史表格"))
    assert [row["问"] for row in excerpt(messages)["近期"]] == [f"问题{i}" for i in range(94, 100)]
    assert "17.25" not in str(agent.fresh_context(transcript("为什么")))


@pytest.mark.parametrize("fragment", ["很长的提问", "😀", '\\\\"', "\0"])
def test_memory_budget_is_bounded_even_for_escaped_input(fragment):
    history = []
    for _ in range(20):
        history.extend([{"role": "user", "content": fragment * 500}, catl_report(fragment * 500)])
    memory = conversation_memory.build(history)
    assert len(memory) <= conversation_memory.MAX_CHARS
    assert len(memory.encode()) <= conversation_memory.MAX_BYTES
    assert json.loads(memory.removeprefix(conversation_memory.PREFIX))["近期"][-1]["查询"] == "300750"


def test_unresolved_etf_candidates_are_not_treated_as_confirmed():
    history = transcript("换成中证2000ETF") + [
        {"role": "assistant", "content": "请选一只", "_evidence": {"snapshots": [
            {"tool": "resolve_stock_code", "code": "", "fields": {"candidates": [
                {"code": "563300", "name": "中证2000ETF华泰柏瑞"},
                {"code": "159531", "name": "中证2000ETF南方"}]}}]}},
        {"role": "user", "content": "第二只吧"}]
    row = excerpt(agent.fresh_context(history))["近期"][-1]
    assert "查询" not in row
    assert row["待确认"].endswith("南方159531")


def test_buy_point_followup_refreshes_data_and_keeps_transcript(monkeypatch):
    history = transcript("现在是个好买点吗")
    history[2]["content"] = "旧股价123.45，上一轮报告"
    lookup = {"matched": {"name": "宇通客车", "code": "600066", "security_type": "stock"}}
    responses = {"resolve_stock_code": lookup, "get_market_data": {"最新价": 18.3},
                 "get_valuation": {"PE(TTM)": 13.8}, "get_financials": {"ROE(%)": 15.2}}
    tools = {name: AsyncMock(return_value=value) for name, value in responses.items()}
    for name, call in tools.items():
        monkeypatch.setitem(agent.TOOL_MAP, name, Mock(ainvoke=call))
    model = AsyncMock(return_value=agent._tool_batch([agent._tool_request("resolve_stock_code", name="600066")]))
    monkeypatch.setattr(agent, "_call_llm_async", model)
    save = AsyncMock()
    monkeypatch.setattr(agent, "async_save_session", save)

    async def stream(messages, **kwargs):
        content = json.dumps(messages, ensure_ascii=False)
        assert "123.45" not in content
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
            assert conversation_memory.PREFIX.strip() not in str(saved)
            model.assert_awaited_once()
            assert [t["function"]["name"] for t in model.await_args.args[1]] == ["resolve_stock_code"]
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
