"""Tests for same-round tool-call deduplication.

Motivation: the live evaluation showed the LLM occasionally re-issuing an
identical call inside one reasoning round (resolve_stock_code twice,
get_etf_holdings three times). Repeats cost a real upstream round-trip and
produce duplicate thinking lines, so we execute once and replay the result.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from backend.app.services import agent, observability


class _FakeTool:
    """Counts invocations; usable by both the sync and async executors."""

    def __init__(self) -> None:
        self.calls = 0

    def invoke(self, args: dict) -> dict:
        self.calls += 1
        return {"ok": self.calls, "args": args}


def _response(calls: list[tuple[str, dict]]) -> dict:
    return {
        "choices": [
            {
                "message": {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": f"call_{i}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                        for i, (name, args) in enumerate(calls)
                    ],
                }
            }
        ]
    }


def _tool_messages(messages: list[dict]) -> list[dict]:
    return [m for m in messages if m.get("role") == "tool"]


# ── key building ────────────────────────────────────────────────────────────


def test_key_ignores_argument_order():
    a = {"function": {"name": "f", "arguments": '{"a": 1, "b": 2}'}}
    b = {"function": {"name": "f", "arguments": '{"b": 2, "a": 1}'}}
    assert agent._tool_call_key(a) == agent._tool_call_key(b)


def test_key_distinguishes_arguments():
    a = {"function": {"name": "f", "arguments": '{"ticker": "600519"}'}}
    b = {"function": {"name": "f", "arguments": '{"ticker": "000001"}'}}
    assert agent._tool_call_key(a) != agent._tool_call_key(b)


def test_key_survives_malformed_arguments():
    tc = {"function": {"name": "f", "arguments": "{not json"}}
    assert agent._tool_call_key(tc).startswith("f|")


# ── sync executor ───────────────────────────────────────────────────────────


def test_sync_duplicates_execute_once(monkeypatch):
    fake = _FakeTool()
    monkeypatch.setattr(agent, "TOOL_MAP", {"get_market_data": fake})
    messages: list[dict] = []

    response = _response([("get_market_data", {"ticker": "600519"})] * 2)
    thinking, tools_used = agent._execute_tools(response, messages)

    assert fake.calls == 1, "duplicate call must not hit the tool twice"
    assert tools_used == ["get_market_data"], "重复调用不计入实际执行列表"
    assert len(_tool_messages(messages)) == 2
    assert any("♻️" in step for step in thinking)


def test_sync_distinct_args_both_execute(monkeypatch):
    fake = _FakeTool()
    monkeypatch.setattr(agent, "TOOL_MAP", {"get_market_data": fake})
    messages: list[dict] = []

    response = _response(
        [("get_market_data", {"ticker": "600519"}), ("get_market_data", {"ticker": "000001"})]
    )
    agent._execute_tools(response, messages)

    assert fake.calls == 2


# ── async executor ──────────────────────────────────────────────────────────


def test_async_duplicates_execute_once(monkeypatch):
    fake = _FakeTool()
    monkeypatch.setattr(agent, "TOOL_MAP", {"get_etf_holdings": fake})
    messages: list[dict] = []

    response = _response([("get_etf_holdings", {"code": "510300"})] * 3)
    _thinking, tools_used = asyncio.run(agent._execute_tools_async(response, messages))

    assert fake.calls == 1
    assert tools_used == ["get_etf_holdings"], "重复调用不计入实际执行列表"
    tool_msgs = _tool_messages(messages)
    assert len(tool_msgs) == 3
    # Every tool_call_id still gets its own tool message, in order
    assert [m["tool_call_id"] for m in tool_msgs] == ["call_0", "call_1", "call_2"]
    # Duplicates replay the first result byte-for-byte
    assert tool_msgs[0]["content"] == tool_msgs[2]["content"]


def test_async_distinct_args_both_execute(monkeypatch):
    fake = _FakeTool()
    monkeypatch.setattr(agent, "TOOL_MAP", {"get_etf_holdings": fake})
    messages: list[dict] = []

    response = _response(
        [("get_etf_holdings", {"code": "510300"}), ("get_etf_holdings", {"code": "159915"})]
    )
    asyncio.run(agent._execute_tools_async(response, messages))

    assert fake.calls == 2
    assert _tool_messages(messages)[0]["content"] != _tool_messages(messages)[1]["content"]


def test_async_unknown_tool_reports_error(monkeypatch):
    monkeypatch.setattr(agent, "TOOL_MAP", {})
    messages: list[dict] = []

    response = _response([("no_such_tool", {})])
    _thinking, tools_used = asyncio.run(agent._execute_tools_async(response, messages))

    assert tools_used == ["no_such_tool"]
    assert "未知工具" in _tool_messages(messages)[0]["content"]


# ── cross-round memo (one user turn) ────────────────────────────────────────


def test_cross_round_repeat_replays_without_reexecuting(monkeypatch):
    """The LLM often re-calls resolve_stock_code in a later round — replay it."""
    fake = _FakeTool()
    monkeypatch.setattr(agent, "TOOL_MAP", {"resolve_stock_code": fake})
    memo: dict[str, str] = {}
    messages: list[dict] = []

    round1 = _response([("resolve_stock_code", {"name": "茅台"})])
    _t1, used1 = asyncio.run(agent._execute_tools_async(round1, messages, memo))

    round2 = _response([("resolve_stock_code", {"name": "茅台"})])
    _t2, used2 = asyncio.run(agent._execute_tools_async(round2, messages, memo))

    assert fake.calls == 1, "第二轮应复用第一轮结果，不再执行工具"
    assert used1 == ["resolve_stock_code"]
    assert used2 == [], "复用不算作一次真实工具调用"
    assert observability.METRICS.snapshot()["totals"]["tool_deduped"] == 1


def test_new_turn_uses_fresh_memo(monkeypatch):
    """A follow-up question starts a new memo — data must be refetched."""
    fake = _FakeTool()
    monkeypatch.setattr(agent, "TOOL_MAP", {"get_market_data": fake})

    for _ in range(2):
        memo: dict[str, str] = {}
        response = _response([("get_market_data", {"ticker": "600519"})])
        asyncio.run(agent._execute_tools_async(response, [], memo))

    assert fake.calls == 2, "新的一轮提问不应复用上一轮的行情"


def test_memo_replay_keeps_tool_message_contract(monkeypatch):
    """Every tool_call_id must still get its own tool message when replayed."""
    fake = _FakeTool()
    monkeypatch.setattr(agent, "TOOL_MAP", {"resolve_stock_code": fake})
    memo: dict[str, str] = {}
    messages: list[dict] = []

    asyncio.run(
        agent._execute_tools_async(
            _response([("resolve_stock_code", {"name": "茅台"})]), messages, memo
        )
    )
    asyncio.run(
        agent._execute_tools_async(
            _response([("resolve_stock_code", {"name": "茅台"})]), messages, memo
        )
    )

    tool_msgs = _tool_messages(messages)
    assert len(tool_msgs) == 2
    assert tool_msgs[0]["content"] == tool_msgs[1]["content"]


# ── metrics ─────────────────────────────────────────────────────────────────


def test_dedup_is_counted_in_metrics(monkeypatch):
    fake = _FakeTool()
    monkeypatch.setattr(agent, "TOOL_MAP", {"resolve_stock_code": fake})
    messages: list[dict] = []

    response = _response([("resolve_stock_code", {"name": "茅台"})] * 3)
    agent._execute_tools(response, messages)

    snap = observability.METRICS.snapshot()
    assert snap["totals"]["tool_deduped"] == 2
    assert snap["tools"]["resolve_stock_code"]["calls"] == 1
    assert snap["tools"]["resolve_stock_code"]["deduplicated"] == 2
