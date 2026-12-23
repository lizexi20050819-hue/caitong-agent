"""Agent evaluation harness — turns "it looks right" into a number.

Two layers, deliberately separated because they have different costs:

  contract  static checks: every sample only references tools that really exist
            and fields that tool really returns. No API key, no network, runs in
            CI on every push.
  live      replays each query through the real agent and scores *tool choice*.
            Needs an API key, run before a release or when prompts change.

Why score tool choice instead of prose: LLM wording is non-deterministic, so
"is this answer good" can only be graded by another model or a human. But "did
it call get_financials when asked about ROE" is deterministic, cheap, and it is
the failure mode that actually breaks this product — an agent that answers a
financial question without fetching financials is hallucinating by construction.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

DEFAULT_GOLDEN = Path(__file__).resolve().parents[3] / "eval" / "golden.jsonl"

REQUIRED_FIELDS = ("id", "query", "expected_tools")

# Field inventory per tool, transcribed from the return dicts in tools.py.
# Contract mode uses it to catch typos like "ROE" instead of "ROE(%)".
TOOL_FIELDS: dict[str, set[str]] = {
    "resolve_stock_code": {"matched", "candidates"},
    "get_market_data": {"最新价", "PE(TTM)", "PB", "涨跌幅%", "数据点数", "动态市盈率", "静态市盈率", "交易状态"},
    "get_financials": {
        "ROE(%)", "净利率(%)", "毛利率(%)", "资产负债率(%)", "营收增速(%)",
        "归母净利润增速(%)", "ROIC(%)", "股息率(%)",
    },
    "get_valuation": {"PE(TTM)", "PB(MRQ)", "PB", "PE_当前分位(%)", "PB_当前分位(%)"},
    "get_industry": {"行业", "行业内公司数", "行业PE中位数", "行业PE样本数", "行业内市值排名", "行业PE均值"},
    "get_capital_flow": {
        "主力净流入_5日(万)", "主力净流入_20日(万)", "香港中央结算持流通股比例(%)",
    },
    "get_support_resistance": {"复权收盘价", "支撑位", "阻力位", "均线", "布林带"},
    "get_research": {"覆盖券商数", "共识评级", "盈利预测"},
    "get_lhb_data": {"近30日上榜次数", "最近上榜日期"},
    "get_etf_info": {"最新价", "净值(IOPV)", "折溢价率(%)"},
    "get_etf_holdings": {"前十大持仓", "行业分布", "前十大集中度(%)"},
    "get_etf_performance": {"近1月涨跌幅(%)", "近1年涨跌幅(%)", "年化波动率(%)"},
    "role_play_investor": set(),
}


# ═══════════════════════════════════════════════════════════════════════════════
#  Loading
# ═══════════════════════════════════════════════════════════════════════════════


def load_golden(path: str | Path = DEFAULT_GOLDEN) -> list[dict[str, Any]]:
    """Read a JSONL golden set. Blank lines and ``#`` comments are skipped."""
    text = Path(path).read_text(encoding="utf-8")
    samples: list[dict[str, Any]] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{lineno} 不是合法 JSON：{exc}") from exc
        if not isinstance(item, dict):
            raise ValueError(f"{path}:{lineno} 每行必须是一个 JSON 对象")
        item["_line"] = lineno
        samples.append(item)
    return samples


# ═══════════════════════════════════════════════════════════════════════════════
#  Contract validation (offline)
# ═══════════════════════════════════════════════════════════════════════════════


def validate_contract(
    samples: Iterable[dict[str, Any]],
    tool_names: Iterable[str] | None = None,
) -> list[str]:
    """Return a list of contract violations. Empty list means the set is valid."""
    known_tools = set(tool_names) if tool_names is not None else set(TOOL_FIELDS)
    errors: list[str] = []
    seen_ids: set[str] = set()

    for sample in samples:
        sid = str(sample.get("id") or f"line {sample.get('_line')}")

        for field in REQUIRED_FIELDS:
            if field not in sample:
                errors.append(f"{sid}: 缺少字段 {field}")
            elif field == "expected_tools":
                # An empty list is legitimate: "this query should call no tool".
                if not isinstance(sample[field], list):
                    errors.append(f"{sid}: expected_tools 必须是数组")
            elif not sample[field]:
                errors.append(f"{sid}: 字段 {field} 不能为空")

        if sample.get("needs_context") and not str(sample.get("previous_question") or "").strip():
            errors.append(f"{sid}: 追问缺少 previous_question")
        sample_id = sample.get("id")
        if sample_id:
            if sample_id in seen_ids:
                errors.append(f"{sid}: id 重复")
            seen_ids.add(sample_id)

        expected = sample.get("expected_tools") or []
        if not isinstance(expected, list):
            errors.append(f"{sid}: expected_tools 必须是数组")
            continue
        for tool in expected:
            if tool not in known_tools:
                errors.append(f"{sid}: 期望工具不存在于注册表：{tool}")

        must_have = sample.get("must_have_fields") or {}
        if not isinstance(must_have, dict):
            errors.append(f"{sid}: must_have_fields 必须是 {tool: [field]} 形式")
            continue
        for tool, fields in must_have.items():
            if tool not in known_tools:
                errors.append(f"{sid}: must_have_fields 引用了未知工具：{tool}")
                continue
            if tool not in expected:
                errors.append(f"{sid}: must_have_fields 的工具 {tool} 不在 expected_tools 中")
            for field in fields:
                if field not in TOOL_FIELDS.get(tool, set()):
                    errors.append(f"{sid}: 工具 {tool} 不存在字段 {field!r}")

        query = sample.get("query")
        if isinstance(query, str) and len(query.strip()) < 2:
            errors.append(f"{sid}: query 过短")

    return errors


# ═══════════════════════════════════════════════════════════════════════════════
#  Scoring
# ═══════════════════════════════════════════════════════════════════════════════


def score_tool_selection(
    expected: Iterable[str],
    actual: Iterable[str],
) -> dict[str, Any]:
    """Compare the expected tool set with what the agent actually called.

    coverage    期望工具被覆盖的比例（漏调用是最严重的错误）
    missing     该调没调的工具
    extra       多调的工具（浪费 token 与延迟，但不是错误）
    duplicated  同一工具被调了多次（重复拉取，单独计量而不是算顺序错）
    order_ok    按首次出现顺序比较——重复调用属于冗余，不属于顺序错误
    """
    expected_list = list(expected)
    actual_list = list(actual)
    expected_set = set(expected_list)
    actual_set = set(actual_list)

    if not expected_set:
        coverage = 1.0
    else:
        coverage = len(expected_set & actual_set) / len(expected_set)

    first_occurrences: list[str] = []
    for tool in actual_list:
        if tool not in first_occurrences:
            first_occurrences.append(tool)

    filtered_actual = [t for t in first_occurrences if t in expected_set]
    filtered_expected = [t for t in expected_list if t in actual_set]

    return {
        "coverage": round(coverage, 4),
        "missing": sorted(expected_set - actual_set),
        "extra": sorted(actual_set - expected_set),
        "duplicated": len(actual_list) - len(actual_set),
        "order_ok": filtered_actual == filtered_expected,
    }


def aggregate(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Roll per-sample scores into release-gate numbers."""
    total = len(results)
    if total == 0:
        return {
            "samples": 0,
            "avg_coverage": 0.0,
            "full_recall_rate": 0.0,
            "order_ok_rate": 0.0,
            "avg_extra": 0.0,
            "avg_missing": 0.0,
            "avg_duplicated": 0.0,
            "errors": 0,
        }

    full_recall = sum(1 for r in results if r.get("coverage", 0.0) >= 1.0)
    order_ok = sum(1 for r in results if r.get("order_ok"))
    errored = sum(1 for r in results if r.get("error"))

    return {
        "samples": total,
        "avg_coverage": round(sum(r.get("coverage", 0.0) for r in results) / total, 4),
        "full_recall_rate": round(full_recall / total, 4),
        "order_ok_rate": round(order_ok / total, 4),
        "avg_extra": round(sum(len(r.get("extra") or []) for r in results) / total, 2),
        "avg_missing": round(sum(len(r.get("missing") or []) for r in results) / total, 2),
        "avg_duplicated": round(
            sum(int(r.get("duplicated") or 0) for r in results) / total, 2
        ),
        "errors": errored,
    }


def format_table(results: list[dict[str, Any]]) -> str:
    """Human-readable per-sample report for the terminal."""
    lines = [f"{'id':<28}{'cov':>6}{'extra':>7}  missing"]
    lines.append("-" * 72)
    for r in results:
        rid = str(r.get("id", "?"))[:27]
        if r.get("error"):
            lines.append(f"{rid:<28}{'ERR':>6}{'':>7}  {str(r['error'])[:30]}")
            continue
        missing = ",".join(r.get("missing") or []) or "-"
        lines.append(
            f"{rid:<28}{r.get('coverage', 0):>6.2f}{len(r.get('extra') or []):>7}  {missing}"
        )
    return "\n".join(lines)
