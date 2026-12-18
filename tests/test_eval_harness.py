"""Tests for the evaluation harness and the shipped golden set."""

from __future__ import annotations

import json

import pytest

from backend.app.services.eval_harness import (
    DEFAULT_GOLDEN,
    aggregate,
    format_table,
    load_golden,
    score_tool_selection,
    validate_contract,
)
from backend.app.services.tools import TOOL_MAP


# ── loading ──────────────────────────────────────────────────────────────────


def test_load_golden_skips_comments_and_blanks(tmp_path):
    path = tmp_path / "g.jsonl"
    path.write_text(
        "# 注释\n\n"
        '{"id": "a", "query": "xx", "expected_tools": []}\n',
        encoding="utf-8",
    )
    samples = load_golden(path)
    assert len(samples) == 1
    assert samples[0]["id"] == "a"
    assert samples[0]["_line"] == 3


def test_load_golden_rejects_invalid_json(tmp_path):
    path = tmp_path / "bad.jsonl"
    path.write_text('{"id": "a", \n', encoding="utf-8")
    with pytest.raises(ValueError, match="不是合法 JSON"):
        load_golden(path)


# ── contract validation ─────────────────────────────────────────────────────


def _sample(**overrides):
    base = {"id": "x-001", "query": "分析一下贵州茅台", "expected_tools": ["get_market_data"]}
    base.update(overrides)
    return base


def test_valid_sample_passes():
    assert validate_contract([_sample()], tool_names=["get_market_data"]) == []


def test_empty_expected_tools_is_legal():
    """A question that must trigger no tool (e.g. off-topic) is a valid sample."""
    assert validate_contract([_sample(expected_tools=[])], tool_names=["get_market_data"]) == []


def test_unknown_tool_is_rejected():
    errors = validate_contract(
        [_sample(expected_tools=["no_such_tool"])], tool_names=["get_market_data"]
    )
    assert any("不存在于注册表" in e for e in errors)


def test_unknown_field_is_rejected():
    errors = validate_contract(
        [
            _sample(
                expected_tools=["get_financials"],
                must_have_fields={"get_financials": ["ROE"]},  # 真实字段是 ROE(%)
            )
        ],
        tool_names=["get_financials"],
    )
    assert any("不存在字段" in e for e in errors)


def test_must_have_tool_must_be_expected():
    errors = validate_contract(
        [_sample(expected_tools=["get_market_data"], must_have_fields={"get_financials": ["ROE(%)"]})],
        tool_names=["get_market_data", "get_financials"],
    )
    assert any("不在 expected_tools 中" in e for e in errors)


def test_duplicate_id_is_rejected():
    errors = validate_contract(
        [_sample(), _sample()], tool_names=["get_market_data"]
    )
    assert any("id 重复" in e for e in errors)


def test_missing_required_field_is_rejected():
    errors = validate_contract([{"id": "a", "expected_tools": []}], tool_names=[])
    assert any("缺少字段 query" in e for e in errors)


def test_shipped_golden_set_is_valid():
    """The real eval/golden.jsonl must stay consistent with the tool registry."""
    samples = load_golden(DEFAULT_GOLDEN)
    assert len(samples) >= 30, "评测集不应少于 30 条"
    errors = validate_contract(samples, tool_names=list(TOOL_MAP))
    assert errors == [], f"评测集存在契约问题: {errors}"


# ── scoring ─────────────────────────────────────────────────────────────────


def test_score_perfect_match():
    score = score_tool_selection(["a", "b"], ["a", "b"])
    assert score["coverage"] == 1.0
    assert score["missing"] == []
    assert score["extra"] == []
    assert score["order_ok"] is True


def test_score_detects_missing_and_extra():
    score = score_tool_selection(["a", "b"], ["a", "c"])
    assert score["coverage"] == 0.5
    assert score["missing"] == ["b"]
    assert score["extra"] == ["c"]


def test_score_extra_call_does_not_break_coverage():
    score = score_tool_selection(["a"], ["a", "b"])
    assert score["coverage"] == 1.0
    assert score["extra"] == ["b"]


def test_score_empty_expectation():
    score = score_tool_selection([], ["a"])
    assert score["coverage"] == 1.0
    assert score["extra"] == ["a"]


def test_order_ok_ignores_unrelated_calls():
    score = score_tool_selection(["a", "b"], ["x", "a", "y", "b"])
    assert score["order_ok"] is True


def test_order_ok_false_when_sequence_flipped():
    score = score_tool_selection(["a", "b"], ["b", "a"])
    assert score["order_ok"] is False
    assert score["coverage"] == 1.0


def test_duplicates_do_not_count_as_order_errors():
    """重复拉取是冗余，不是顺序错误——两者分开计量。"""
    score = score_tool_selection(["a", "b"], ["a", "a", "b"])
    assert score["order_ok"] is True
    assert score["duplicated"] == 1
    assert score["extra"] == []


def test_duplicated_counts_every_extra_repeat():
    score = score_tool_selection(["a"], ["a", "a", "a"])
    assert score["duplicated"] == 2
    assert score["coverage"] == 1.0


# ── aggregation ─────────────────────────────────────────────────────────────


def test_aggregate_summary():
    results = [
        {"coverage": 1.0, "missing": [], "extra": [], "order_ok": True},
        {"coverage": 0.5, "missing": ["b"], "extra": ["c"], "order_ok": False},
    ]
    summary = aggregate(results)
    assert summary["samples"] == 2
    assert summary["avg_coverage"] == 0.75
    assert summary["full_recall_rate"] == 0.5
    assert summary["order_ok_rate"] == 0.5
    assert summary["avg_extra"] == 0.5
    assert summary["avg_missing"] == 0.5


def test_aggregate_handles_errors_and_empty():
    assert aggregate([])["samples"] == 0
    summary = aggregate([{"coverage": 0.0, "error": "boom", "missing": ["a"], "extra": []}])
    assert summary["errors"] == 1


def test_format_table_renders_errors():
    table = format_table([{"id": "a", "error": "boom", "coverage": 0.0}])
    assert "ERR" in table
