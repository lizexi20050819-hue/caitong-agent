"""Agent — OpenAI function calling, full conversation memory.

Supports:
  - analyze: one-shot full analysis
  - chat: multi-turn conversation, agent remembers context

All public functions are async — safe for concurrent multi-user deployments.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from .run_context import current_run
import re
import time
import uuid
from pathlib import Path
from typing import Any

from backend.app.services import observability, evidence, feed_cache, report_scope
from backend.app.services.llm import (
    async_stream_llm, complete as _call_llm, complete_async as _call_llm_async,
)
from backend.app.services.session_store import (
    async_delete_session,
    async_list_sessions,
    async_load_session,
    async_save_session,
    history_snapshot,
    session_status,
)
from backend.app.services.tools import TOOL_MAP, TOOL_SCHEMAS

logger = logging.getLogger(__name__)

MAX_TOOL_ROUNDS_KEPT = 5
TOOL_SNIPPET_CHARS = 800
MAX_TOOL_SNIPPETS = 12
SUMMARY_MAX_CHARS = 600

# ═══════════════════════════════════════════════════════════════════════════
#  Prompt loader — reads from data/prompts/*.md, falls back to inline defaults
# ═══════════════════════════════════════════════════════════════════════════

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_PROMPTS_DIR = _PROJECT_ROOT / "data" / "prompts"

_SYSTEM_DEFAULT = '仅回答A股和场内基金问题。历史仅用于识别证券。按问题选择最少工具，数字只能引用本轮工具结果，注明口径和日期，缺失项不得推算。'
_PLAN_DEFAULT = '仅针对最新问题列出最少必要查询，最多三行。历史仅用于识别标的，按需重新取数。明确可并行的工具，除非用户明确要求否则不调用投资人评审。不要调用工具或输出结论。'
_VERIFY_DEFAULT = """你是审查员。请审视上面的分析草稿，逐项检查后输出修正版最终结论：

1. **数据支撑**：每个关键数字是否有工具返回的原始数据作为依据？无依据的数字要删除或标注"暂无数据"
2. **内部一致**：不同数据源之间有无矛盾？（如 PE 很低但 ROE 也很低 → 可能是价值陷阱，要在结论中提醒）
3. **评分合理**：综合评分是否考虑了正反两面？评分依据是否在正文中有体现？
4. **覆盖完整**：用户问的所有点都覆盖了吗？遗漏的要补充
5. **易读性**：首段用日常语言回答原问题，点明最重要的理由和不确定性。简明结论与详细分析必须一致，数据不足时说明判断的局限。

如果发现严重数据缺失（用户问的关键维度没有工具数据覆盖），在结论中诚实说明缺了什么。
如果草稿基本正确但有瑕疵，直接修正后输出完整版。

不要输出审查过程，只输出修正后的最终结论（Markdown）。"""


def _load_prompt(name: str, default: str) -> str:
    """Read prompt from data/prompts/<name>.md; return *default* if file missing."""
    path = _PROMPTS_DIR / f"{name}.md"
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, FileNotFoundError):
        return default.strip()


SYSTEM_PROMPT = _load_prompt("system", _SYSTEM_DEFAULT)
_PLAN_INSTRUCTION = _load_prompt("plan", _PLAN_DEFAULT)
_REPORT_RULES = (
    "\n面向股票新手。单个数值查询、简短追问、概念解释、澄清标的直接回答，不套报告格式。"
    "分析报告严格按以下两个独立的 Markdown 标题输出，标题上下留空行：\n"
    "## 简明结论\n\n先用一句话点明标的并直接回答原问题，空一行后用三条列表，分别以"
    "「- **为什么** 」「- **主要风险** 」「- **接下来看什么** 」开头。"
    "共约120字，使用日常语言，给出具体可观察的变化。关键数据缺失、过期或有分歧须在此说明。"
    "区分公司赚钱能力、价格贵贱与股价涨跌，不预测涨跌或发买卖指令。"
    "此处不放评分、表格、指标缩写或工具名。除年份和用户明确问的数字外，不列数值、倍数或分位。"
    "例如问贵不贵，用「按同样的利润算，现在比过去五年的中间水平稍便宜」这样的生活化表述，"
    "根据实际数据选择方向和程度，避免照抄示例。\n\n"
    "## 详细分析\n\n这里完整回答用户要求的各项内容，保留论证、数据、表格、口径、日期、来源和风险，"
    "各小节用三级标题。简明结论必须有正文依据，不得因简化首段而省略分析。"
    "仅在明确要求评分、个股深度投研报告或完整、全面、综合分析时，在详细分析内写一次「### 综合评分」，"
    "下一行「**整数/100**」并说明评分不代表上涨概率。评分时"
    "正文必须有一张 Markdown 评分表，表头严格为 |维度|权重|得分|依据|，"
    "权重为整数分，合计100，各项得分为0至该项权重的整数，直接相加即总分，不重复写总分或另行扣分。"
    "年度数据按年份逐项对应营收同比历史(%)、归母净利润同比历史(%)，有值必须使用，"
    "并注明同比按相邻年报原值计算。多个年度的财务表按年度、营收、营收同比、归母净利润、"
    "归母净利润同比、加权ROE列示。同比为空才标为暂无数据，不能将该年计入连续增长年数。"
    "行情源PB与PB(MRQ)分别标明口径。估值工具的当期市净率按原字段写 PB(MRQ)，"
    "历史极值只在注明列名的表格里列数字，不在解读中用 PB 加数字重述。"
)
_VERIFY_INSTRUCTION = _load_prompt("verify", _VERIFY_DEFAULT) + "\n" + _REPORT_RULES

_STOCK_CODE_RE = re.compile(r"\b\d{6}\b")

_INVESTMENT_HINTS = (
    "股", "etf", "基金", "行情", "估值", "财务", "pe", "pb", "roe", "北向", "龙虎榜",
    "研报", "茅台", "宁德", "沪深", "创业板", "科创板", "分析", "买入", "卖出", "持仓",
    "折价", "溢价", "涨停", "跌停", "市值", "营收", "利润", "转债", "债券", "投资者",
    "值得买", "贵不贵", "资金", "行业", "财报", "季报", "年报",
)

_OFF_TOPIC_HINTS = (
    "天气", "写诗", "笑话", "故事", "食谱", "菜谱", "怎么做菜", "python", "java",
    "编程", "代码怎么写", "你是谁", "你叫什么", "聊天", "谈恋爱", "翻译",
    "数学题", "世界杯", "足球", "游戏攻略", "电影推荐", "音乐推荐", "讲个段子",
    "写小说", "作文", "历史朝代", "明星八卦",
)

OFF_TOPIC_REPLY = (
    "我是 **A 股投研助手**，只能回答与 A 股个股、场内 ETF/基金相关的问题"
    "（行情分析、估值、财务、资金、研报、投资人视角等）。\n\n"
    "请换个与股票/ETF 相关的问题，例如：\n"
    "- 分析一下贵州茅台\n"
    "- 沪深300ETF 值得买吗"
)


def off_topic_reply(message: str, *, has_stock_context: bool = False) -> str | None:
    """明显无关则返回固定拒答文案；否则交 LLM 处理。"""
    text = (message or "").strip()
    if not text:
        return OFF_TOPIC_REPLY

    lowered = text.lower()
    if _STOCK_CODE_RE.search(text):
        return None
    if any(hint in lowered for hint in _OFF_TOPIC_HINTS):
        return OFF_TOPIC_REPLY
    if any(hint in lowered for hint in _INVESTMENT_HINTS):
        return None
    if has_stock_context and len(text) <= 24:
        return None
    return None


def _session_has_stock_context(messages: list[dict[str, Any]]) -> bool:
    """会话中是否已执行过工具调用（即有股票数据上下文）。"""
    for msg in messages:
        if msg.get("role") == "tool":
            return True
    return False


def _latest_user_message(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user":
            return (msg.get("content") or "").strip()
    return ""


def schemas_for(messages):
    """Limit clear single-purpose queries. Keep the full choice for open questions."""
    query = _latest_user_message(messages)
    available = report_scope.menu(query)
    if available is None:
        available = {row["function"]["name"] for row in TOOL_SCHEMAS}
        if not report_scope.PERSONA.search(query):
            available.discard("role_play_investor")
    if report_scope.fund_only(query):
        available &= report_scope.ETF | {report_scope.RESOLVE}
    return [row for row in TOOL_SCHEMAS if row["function"]["name"] in available]


def _needs_plan(messages: list[dict[str, Any]]) -> bool:
    """Short follow-ups with prior tool context skip the extra planning LLM call.

    Plan is mainly useful for first-time analysis or complex multi-stock
    comparisons.  For same-stock follow-ups it often causes unnecessary
    tool re-fetches and adds latency.
    """
    user_msg = _latest_user_message(messages)
    if not user_msg or report_scope.index_family(user_msg):
        return False
    # Session has tool data → likely a follow-up; skip plan unless it's a
    # long / complex request that genuinely benefits from planning.
    if len(user_msg) <= 80 and (any("【历史话题" in m.get("content", "") for m in messages if m.get("content"))
                               or _session_has_stock_context(messages)):
        return False
    if len(schemas_for(messages)) <= 4 and len(user_msg) <= 32:
        return False
    return True


def _append_assistant_reply(response: dict, messages: list[dict]) -> None:
    """Persist final assistant text when this turn has no tool_calls."""
    msg = response["choices"][0]["message"]
    if msg.get("tool_calls"):
        return
    messages.append({"role": "assistant", "content": msg.get("content") or ""})


# ═══════════════════════════════════════════════════════════════════════════
#  LLM helpers — sync (for tests / sync helpers) + async (for production)
# ═══════════════════════════════════════════════════════════════════════════


# ═══════════════════════════════════════════════════════════════════════════
#  Context compaction — sync (for tests) + async (for production)
# ═══════════════════════════════════════════════════════════════════════════


def _compact_context(
    messages: list[dict[str, Any]],
    max_tool_rounds: int = MAX_TOOL_ROUNDS_KEPT,
) -> tuple[list[dict[str, Any]], bool]:
    """将早期工具调用结果压缩为 LLM 摘要，保留最近 N 轮完整上下文。

    Returns (messages, compacted).
    """
    tool_round_starts = [
        i for i, m in enumerate(messages)
        if m.get("role") == "assistant" and m.get("tool_calls")
    ]

    if len(tool_round_starts) <= max_tool_rounds:
        return messages, False

    cut_idx = tool_round_starts[-max_tool_rounds]

    system_msg = messages[0] if messages and messages[0].get("role") == "system" else None
    old_section = messages[1:cut_idx] if system_msg else messages[:cut_idx]
    recent_section = messages[cut_idx:]

    summary = _build_compaction_summary(old_section)

    rebuilt: list[dict[str, Any]] = []
    if system_msg:
        rebuilt.append(system_msg)
    rebuilt.append({
        "role": "user",
        "content": f"【上下文摘要 — 此前对话中已获取的数据】\n{summary}",
    })
    rebuilt.append({
        "role": "assistant",
        "content": "好的，我已了解此前获取的所有数据。请继续分析。",
    })
    rebuilt.extend(recent_section)

    return rebuilt, True


def _build_compaction_summary(old_messages: list[dict[str, Any]]) -> str:
    """Extract key data from old messages via lightweight LLM summarization."""
    user_questions: list[str] = []
    tool_snippets: list[str] = []

    for m in old_messages:
        if m.get("role") == "user":
            content = (m.get("content") or "").strip()
            if content and len(content) > 2:
                user_questions.append(content[:120])
        elif m.get("role") == "tool":
            content = (m.get("content") or "").strip()
            if content:
                tool_snippets.append(content[:TOOL_SNIPPET_CHARS])

    if not tool_snippets:
        return "此前无工具数据。"

    q_text = " | ".join(user_questions[-5:])
    t_text = "\n---\n".join(tool_snippets[-MAX_TOOL_SNIPPETS:])

    summary_prompt = (
        f"请用 {SUMMARY_MAX_CHARS} 字以内总结以下数据中的关键信息。"
        "按工具类型分组，保留所有关键数字（PE/PB/ROE/负债率/北向持股比例/评级等），"
        "禁止编造：\n\n"
        f"用户曾问：{q_text}\n\n"
        f"工具返回数据（节选）：\n{t_text}"
    )

    try:
        response = _call_llm(
            [{"role": "user", "content": summary_prompt}],
            tools=None,
        )
        summary = (response["choices"][0]["message"].get("content") or "").strip()
        return summary if summary else "此前已获取相关数据，详见后续分析。"
    except Exception:
        logger.warning("Compaction summary call failed")
        return "此前已获取相关数据（摘要生成失败）。"


async def _compact_context_async(
    messages: list[dict[str, Any]],
    max_tool_rounds: int = MAX_TOOL_ROUNDS_KEPT,
) -> tuple[list[dict[str, Any]], bool]:
    """Async: compress early tool rounds into an LLM summary."""
    tool_round_starts = [
        i for i, m in enumerate(messages)
        if m.get("role") == "assistant" and m.get("tool_calls")
    ]

    if len(tool_round_starts) <= max_tool_rounds:
        return messages, False

    cut_idx = tool_round_starts[-max_tool_rounds]
    system_msg = messages[0] if messages and messages[0].get("role") == "system" else None
    old_section = messages[1:cut_idx] if system_msg else messages[:cut_idx]
    recent_section = messages[cut_idx:]

    summary = await _build_compaction_summary_async(old_section)

    rebuilt: list[dict[str, Any]] = []
    if system_msg:
        rebuilt.append(system_msg)
    rebuilt.append({
        "role": "user",
        "content": f"【上下文摘要 — 此前对话中已获取的数据】\n{summary}",
    })
    rebuilt.append({
        "role": "assistant",
        "content": "好的，我已了解此前获取的所有数据。请继续分析。",
    })
    rebuilt.extend(recent_section)

    return rebuilt, True


async def _build_compaction_summary_async(old_messages: list[dict[str, Any]]) -> str:
    """Async: Extract key data from old messages via lightweight LLM summarization."""
    user_questions: list[str] = []
    tool_snippets: list[str] = []

    for m in old_messages:
        if m.get("role") == "user":
            content = (m.get("content") or "").strip()
            if content and len(content) > 2:
                user_questions.append(content[:120])
        elif m.get("role") == "tool":
            content = (m.get("content") or "").strip()
            if content:
                tool_snippets.append(content[:TOOL_SNIPPET_CHARS])

    if not tool_snippets:
        return "此前无工具数据。"

    q_text = " | ".join(user_questions[-5:])
    t_text = "\n---\n".join(tool_snippets[-MAX_TOOL_SNIPPETS:])

    summary_prompt = (
        f"请用 {SUMMARY_MAX_CHARS} 字以内总结以下数据中的关键信息。"
        "按工具类型分组，保留所有关键数字（PE/PB/ROE/负债率/北向持股比例/评级等），"
        "禁止编造：\n\n"
        f"用户曾问：{q_text}\n\n"
        f"工具返回数据（节选）：\n{t_text}"
    )

    try:
        response = await _call_llm_async(
            [{"role": "user", "content": summary_prompt}],
            tools=None,
        )
        summary = (response["choices"][0]["message"].get("content") or "").strip()
        return summary if summary else "此前已获取相关数据，详见后续分析。"
    except Exception:
        logger.warning("Compaction summary call failed")
        return "此前已获取相关数据（摘要生成失败）。"


# ═══════════════════════════════════════════════════════════════════════════
#  Agent core — plan, verify, execute
# ═══════════════════════════════════════════════════════════════════════════


async def _create_plan(messages: list[dict[str, Any]]) -> tuple[list[str], str]:
    """One-shot planning call; returns UI thinking steps and plan text for the first tool round."""
    query = _latest_user_message(messages)
    if report_scope.menu(query) is not None:
        plan = "确认标的，并行查询问题所需的数据，再核对日期和口径。"
        return ["📋 计划\n" + plan], ""
    plan_messages = messages + [{"role": "user", "content": _PLAN_INSTRUCTION}]
    response = await _call_llm_async(plan_messages, tools=None)
    plan = (response["choices"][0]["message"].get("content") or "").strip()
    if not plan:
        return [], ""
    return [f"📋 计划\n{plan}"], plan


async def _verify_conclusion(messages: list[dict], draft: str) -> str:
    """Self-reflection pass: review data sufficiency, consistency, and scoring."""
    if not draft or not draft.strip():
        return draft
    verify_messages = list(messages) + [
        {"role": "assistant", "content": draft},
        {"role": "user", "content": _VERIFY_INSTRUCTION},
    ]
    try:
        response = await _call_llm_async(verify_messages, tools=None)
        verified = (response["choices"][0]["message"].get("content") or "").strip()
        return verified if verified else draft
    except Exception:
        logger.warning("Verification call failed, returning draft")
        return draft


# ── Output format enforcement ──────────────────────────────────────────────

_SCORE_BLOCK_RE = re.compile(r"###\s*综合评分[^\n]*(?:\n[ \t]*){0,2}[^\n]*?\d{1,3}\s*/\s*100")  # 综合评分 with score

_FORMAT_CORRECTION = """你的上一条回复缺少「综合评分」模块。请在详细分析中补充：

### 综合评分
**XX/100** — 一句话理由

保留原有分析内容，检查并补齐评分依据。""" + _REPORT_RULES


def _needs_scoring_block(text: str) -> bool:
    """Return True if a response of this length likely needs a scoring block but lacks one."""
    if len(text) < 500:
        return False  # short follow-up answers legitimately skip scoring
    return not _SCORE_BLOCK_RE.search(text)


async def _enforce_output_format(
    messages: list[dict[str, Any]], verified: str
) -> str:
    """If the verified output looks like a full analysis but lacks a scoring
    block, issue a one-shot correction.  Skips for short / follow-up replies."""
    if not _needs_scoring_block(verified) or not re.search("完整分析|综合分析|全面分析|深度投研报告|评分", _latest_user_message(messages)):
        return verified

    correction_messages = list(messages) + [
        {"role": "assistant", "content": verified},
        {"role": "user", "content": _FORMAT_CORRECTION},
    ]
    try:
        response = await _call_llm_async(correction_messages, tools=None)
        corrected = (response["choices"][0]["message"].get("content") or "").strip()
        if corrected and _needs_scoring_block(corrected):
            return verified + "\n\n### 综合评分\n暂无评分依据"
        return corrected if corrected else verified
    except Exception:
        logger.warning("Format enforcement call failed, returning original")
        return verified


# ═══════════════════════════════════════════════════════════════════════════
#  Tool result truncation — cuts Python objects before JSON, always valid
# ═══════════════════════════════════════════════════════════════════════════

TOOL_RESULT_MAX_CHARS = 2000


def _truncate_value(value: Any, budget: int = 2000) -> Any:
    """Recursively truncate a value to stay within a rough character budget.

    - dicts: keep all keys; lists >5 → head 1 + tail 4; strings >200 → 200 chars
    - Never slices raw JSON — the caller serializes the result, so output is always valid.
    """
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, val in value.items():
            if isinstance(val, list) and len(val) > 5:
                result[key] = val[:1] + val[-4:]
                result[f"_{key}_count"] = f"共{len(val)}条，保留首尾"
            elif isinstance(val, str) and len(val) > 200:
                result[key] = val[:200] + "..."
            elif isinstance(val, dict):
                result[key] = _truncate_value(val, budget // max(len(value), 1))
            else:
                result[key] = val
        return result
    elif isinstance(value, list) and len(value) > 5:
        return value[:1] + value[-4:] + [f"...共{len(value)}条"]
    elif isinstance(value, str) and len(value) > 200:
        return value[:200] + "..."
    return value


def _truncate_tool_result(result: Any, max_chars: int = TOOL_RESULT_MAX_CHARS) -> str:
    """Serialize tool result to JSON. If over max_chars, truncate the Python
    object first (guarantees valid JSON), then fall back to UTF-8-safe slicing."""
    result_str = json.dumps(result, ensure_ascii=False, default=str)
    if len(result_str) <= max_chars:
        return result_str

    # Intelligent truncation on dicts before re-serializing
    if isinstance(result, dict):
        truncated = _truncate_value(result, max_chars)
        result_str = json.dumps(truncated, ensure_ascii=False, default=str)
        if len(result_str) <= max_chars:
            return result_str

    # Keep whole scalar values. Never pass a cut number or broken JSON to the model.
    summary = {"提示": "明细过长，省略部分字段，缺失项不可推算"}
    if isinstance(result, dict):
        for key, value in result.items():
            if isinstance(value, (dict, list)) or key == "提示":
                continue
            if len(json.dumps({**summary, key: value}, ensure_ascii=False, default=str)) <= max_chars:
                summary[key] = value
    return json.dumps(summary, ensure_ascii=False, default=str)


TOOL_TIMEOUTS = {"resolve_stock_code": 6, "get_market_data": 25, "get_valuation": 24,
                 "get_financials": 35, "get_etf_info": 25, "get_industry": 24,
                 "get_research": 14, "get_lhb_data": 20, "get_capital_flow": 28,
                 "get_support_resistance": 22, "get_etf_performance": 22,
                 "get_etf_holdings": 30, "role_play_investor": 32}


_SUBJECT_HINT = "【历史话题，仅用于理解指代，重新取数】"


def _discussion_hint(item):
    """Keep the gist of a verified report, excluding figures, tables and tool output."""
    content = (item.get("content") or "").strip()
    if not content.startswith("## 简明结论"):
        return ""
    brief = re.split(r"(?m)^\s*(?:#|\|)", content[len("## 简明结论"):].strip(), 1)[0]
    brief = re.sub(r"[（(]\d{6}[）)]", "", brief)
    brief = re.sub(r"\d+(?:[.,]\d+)*%?", "…", brief)
    return " ".join(brief.split())[:300]


def _previous_subject(history):
    """Cross text-only follow-ups, never a change of security or unresolved lookup."""
    codes = {}
    unresolved = False
    brief = ""
    for item in reversed(history[:-1]):
        if item.get("role") == "user":
            previous = str(item.get("content") or "")
            if codes:
                if not brief and report_scope.trade_followup(previous):
                    # Short answers have no report headings. Keep the topic, not raw answer text.
                    brief = "上次提问：" + previous[:80]
                break
            explicit_codes = _codes_in(previous)
            if (unresolved or explicit_codes or report_scope.COMPARE.search(previous)
                    or not report_scope.needs_history(previous)):
                # Older sessions may have only the question. Do not replay a prior answer or price.
                fallback = "、".join(sorted(explicit_codes)) or re.sub(r"\d+(?:\.\d+)?%?", "…", previous[:120])
                return fallback, ""
            continue
        if item.get("role") != "assistant":
            continue
        for snap in (item.get("_evidence") or {}).get("snapshots", []):
            code = str(snap.get("code"))
            if re.fullmatch(r"[0-9]{6}", code):
                codes[code] = None
            elif snap.get("tool") == report_scope.RESOLVE:
                unresolved = True
        if codes and not brief:
            brief = _discussion_hint(item)
    return "、".join(codes), brief if len(codes) == 1 else ""


def fresh_context(history):
    """Keep the transcript intact, but never replay old analysis requests as new tasks."""
    if len(history) <= 2:
        return list(history)
    context = [{"role": "system", "content": SYSTEM_PROMPT}]
    if report_scope.needs_history(_latest_user_message(history)):
        subject, brief = _previous_subject(history)
        if subject:
            hint = _SUBJECT_HINT + subject
            if brief:
                hint += "\n【上次讨论摘要，仅供理解追问，不作事实依据】" + brief
            context.append({"role": "assistant", "content": hint})
    context.append(history[-1])
    return context


def _tool_call_key(tc: dict) -> str:
    """Identity of a tool call — same tool + same arguments ⇒ same result.

    The LLM occasionally re-issues an identical call inside one reasoning round
    (observed in evaluation: resolve_stock_code twice, get_etf_holdings three
    times).  Such repeats are pure waste: same upstream request, same tokens,
    same latency.  This key lets us execute once and replay the result.
    """
    fn = tc.get("function") or {}
    raw_args = fn.get("arguments") or "{}"
    try:
        args = json.loads(raw_args)
        if fn.get("name") in evidence.LABELS and isinstance(args, dict):
            args = evidence.security_code(fn["name"], args)
    except (ValueError, TypeError):
        args = raw_args
    return f"{fn.get('name')}|{json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)}"


def _execute_tools(response: dict, messages: list[dict]) -> tuple[list[str], list[str]]:
    """Execute tool calls from LLM response (sync — used by tests).

    Returns (thinking_steps, tool_names).
    """
    thinking: list[str] = []
    tools_used: list[str] = []
    choice = response["choices"][0]
    msg = choice["message"]

    if msg.get("content") and msg.get("tool_calls"):
        thinking.append(f"💭 推理\n{msg['content']}")

    if not msg.get("tool_calls"):
        return thinking, tools_used

    messages.append({
        "role": "assistant",
        "content": msg.get("content") or "",
        "tool_calls": msg["tool_calls"],
    })

    done: dict[str, str] = {}

    for tc in msg["tool_calls"]:
        name = tc["function"]["name"]
        args = json.loads(tc["function"]["arguments"])

        key = _tool_call_key(tc)
        if key in done:
            observability.METRICS.record_tool_dedup(name)
            thinking.append(f"♻️ {name}（本轮重复调用，复用结果）")
            messages.append(
                {"role": "tool", "tool_call_id": tc["id"], "content": done[key]}
            )
            continue

        tools_used.append(name)
        fn = TOOL_MAP.get(name)
        ok = True
        started = time.perf_counter()
        try:
            if fn and hasattr(fn, 'invoke'):
                result = fn.invoke(args)
            elif fn:
                result = fn(**args)
            else:
                ok = False
                result = {"error": f"未知工具: {name}"}
            result_str = _truncate_tool_result(result)
        except Exception as exc:
            ok = False
            result_str = json.dumps({"error": str(exc)}, ensure_ascii=False)
        observability.METRICS.record_tool_call(
            name, (time.perf_counter() - started) * 1000, ok=ok
        )
        done[key] = result_str

        thinking.append(f"🔧 {name}\n{result_str[:200]}...")
        messages.append({"role": "tool", "tool_call_id": tc["id"], "content": result_str})

    return thinking, tools_used


async def _execute_tools_async(
    response: dict,
    messages: list[dict],
    memo: dict[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    """Execute tool calls from LLM response concurrently.

    Tools within the same round have no data dependencies — they all draw from
    the same LLM reasoning step.  We fire them in parallel via asyncio.gather
    so the round completes at the speed of the slowest tool, not the sum.

    ``memo`` is shared across every round of one user turn.  Evaluation showed
    the model re-calling ``resolve_stock_code`` with identical arguments in a
    later round, which burns a whole extra LLM round-trip for data it already
    has.  Passing the same memo through the loop lets us replay the result
    instead of re-executing.  It is intentionally scoped to one turn: a follow-up
    question starts a fresh memo, so quotes are never stale across turns.
    """
    thinking: list[str] = []
    tools_used: list[str] = []
    choice = response["choices"][0]
    msg = choice["message"]

    if msg.get("content") and msg.get("tool_calls"):
        thinking.append(f"💭 推理\n{msg['content']}")

    if not msg.get("tool_calls"):
        return thinking, tools_used

    messages.append({
        "role": "assistant",
        "content": msg.get("content") or "",
        "tool_calls": msg["tool_calls"],
    })

    async def _invoke_one(tc: dict) -> tuple[dict, str, str]:
        """Run a single tool call → (tc, name, result_str)."""
        name = tc["function"]["name"]
        fn = TOOL_MAP.get(name)
        started = time.perf_counter()
        trace = []
        token = feed_cache.sources.set(trace)
        code = ""
        ctx = current_run.get()
        async def notify(status):
            if ctx and ctx.notify:
                await ctx.notify({"id": tc["id"], "name": name, "code": code,
                                  "label": evidence.LABELS.get(name, name), "status": status})
        try:
            args = json.loads(tc["function"]["arguments"])
            if not fn:
                raise ValueError("未知工具")
            if name == "role_play_investor" and ctx:
                facts = [{"代码": snap["code"], "数据日期": snap["as_of"], "字段": snap["fields"]}
                         for snap in ctx.snapshots if snap["kind"] in ("实时行情", "历史行情", "历史数据")
                         and "stale" not in snap["cache"]]
                if not facts:
                    raise ValueError("缺少可复核的评审依据")
                args["stock_data"] = json.dumps(facts, ensure_ascii=False)
            if name in evidence.LABELS:
                code = evidence.security_code(name, args)
                args = {"code" if name.startswith("get_etf") else "ticker": code}
            # Bound each external tool independently so a slow source does not
            # hold up all parallel results. The overall run has its own deadline.
            await notify("执行中")
            timeout = float(os.getenv("TIMEOUT_" + name.upper(), TOOL_TIMEOUTS.get(name, 35)))
            async with asyncio.timeout(timeout):
                if hasattr(fn, "ainvoke"):
                    result = await fn.ainvoke(args)
                elif hasattr(fn, "invoke"):
                    result = await asyncio.to_thread(fn.invoke, args)
                else:
                    result = await asyncio.to_thread(fn, **args)
        except TimeoutError:
            logger.warning("Tool timed out: %s", name)
            result = {"error": "证券查询超时，请提供六位代码" if name == "resolve_stock_code" else "数据查询超时"}
        except Exception:
            logger.warning("Tool failed: %s", name, exc_info=True)
            result = {"error": "工具调用失败，请检查参数和证券代码" if fn else "未知工具"}
        finally:
            feed_cache.sources.reset(token)
        try:
            result = evidence.capture(name, code, result, trace)
        except (ValueError, TypeError, KeyError, AttributeError):
            result = evidence.capture(name, code, {"error": "上游字段格式异常"}, trace)
        ok = not (isinstance(result, dict) and result.get("error"))
        if isinstance(result, dict) and result.get("数据类型") in ("数据缺失", "接口故障"):
            ok = False
        warning = isinstance(result, dict) and result.get("核对提示")
        await notify("失败" if not ok else "有提示" if warning else "完成")
        result_str = _truncate_tool_result(result)
        observability.METRICS.record_tool_call(
            name, (time.perf_counter() - started) * 1000, ok=ok
        )
        return tc, name, result_str

    calls = msg["tool_calls"]
    keys = [_tool_call_key(tc) for tc in calls]
    resolved: dict[str, str] = memo if memo is not None else {}

    # Only execute calls we have never run in this turn — the rest are replayed.
    pending: list[dict] = []
    pending_keys: set[str] = set()
    for tc, key in zip(calls, keys):
        if key in resolved or key in pending_keys:
            continue
        pending_keys.add(key)
        pending.append(tc)

    if len(pending) > 12:
        for extra in pending[12:]:
            resolved[_tool_call_key(extra)] = '{"error":"超出单轮工具上限，停止扩展查询"}'
        pending = pending[:12]
    # Investor review depends on actual evidence. It cannot race the data reads.
    gathered = []
    for review in (False, True):
        batch = [tc for tc in pending if (tc["function"]["name"] == "role_play_investor") == review]
        gathered.extend(await asyncio.gather(*map(_invoke_one, batch), return_exceptions=True))

    for item in gathered:
        if isinstance(item, BaseException):
            logger.warning("Tool invocation crashed: %s", item)
            continue
        tc, _name, result_str = item
        resolved[_tool_call_key(tc)] = result_str

    emitted: set[str] = set()
    for tc, key in zip(calls, keys):
        name = tc["function"]["name"]
        result_str = resolved.get(key)
        if result_str is None:
            result_str = json.dumps({"error": "工具执行异常"}, ensure_ascii=False)
        # ``key not in pending_keys`` means the result came from an earlier round.
        if key not in pending_keys or key in emitted:
            observability.METRICS.record_tool_dedup(name)
            thinking.append(f"♻️ {name}（数据已获取，复用结果，省一次调用）")
        else:
            emitted.add(key)
            tools_used.append(name)
            thinking.append(f"🔧 {name}\n{result_str[:200]}...")
        messages.append({"role": "tool", "tool_call_id": tc["id"], "content": result_str})

    return thinking, tools_used


_WRITE_ONCE = (
    "请直接写给用户。先在内部逐项核对本轮数据、单位、日期和标的，"
    "只输出一次最终答复。无依据的判断删去，缺失项明确说明。"
    "优先回答所问。单个数值查询和简短追问直接作答，约150字以内。"
    "估值贵贱、经营趋势、风险解读等分析类问题按下方报告格式写。综合或比较的详细分析约400字。"
    "追问不要重写报告。"
    "核对年度序列后才能概括趋势，不得杜撰极值日期、除息日、资金身份或机构一致意见。"
    "区分增速转负与金额转负。多期PE(TTM)逐行注明数据日期，PB(MRQ)必须写完整。"
) + _REPORT_RULES


def _codes_in(query: str) -> set[str]:
    return set(re.findall(r"(?<!\d)\d{6}(?!\d)", query))


def _tool_request(tool: str, **args: str) -> dict:
    return {"id": "call_" + uuid.uuid4().hex, "type": "function",
            "function": {"name": tool, "arguments": json.dumps(args, ensure_ascii=False)}}


def _tool_batch(calls: list[dict]) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": calls}}]}


def _after_lookup(query: str, memo: dict[str, str]) -> dict | str | None:
    """Batch predictable reads only for unambiguous, resolved securities."""
    if not memo or report_scope.menu(query) is None:
        return None
    people = report_scope.PERSONA.findall(query)
    if people and (not current_run.get() or len(people) != 1 or people[0] in ("投资人", "多方观点")):
        return None
    targets = {}
    for key, raw in memo.items():
        if not key.startswith("resolve_stock_code|"):
            return None
        result = json.loads(raw)
        match = result.get("matched") if isinstance(result, dict) else None
        if not match:
            if isinstance(result, dict) and result.get("candidates") and len(memo) == 1:
                choices = [e for e in result["candidates"] if isinstance(e, dict) and e.get("name")
                           and re.fullmatch("[0-9]{6}", str(e.get("code")))]
                if len(choices) < 2 or _codes_in(query):
                    return None
                examples = "、".join(f"{e['name']}（{e['code']}）" for e in choices[:3])
                return f"匹配到多个标的，请提供六位证券代码或完整名称。例如 {examples}。"
            return None
        if match.get("security_type") not in ("stock", "fund"):
            return None
        if report_scope.fund_only(query) and match["security_type"] != "fund":
            return "未匹配到对应的场内基金，请提供 ETF 六位代码或完整名称。"
        targets[match["code"]] = match["security_type"]
    if not targets or len(targets) > 3 or not _codes_in(query).issubset(targets):
        return None
    if report_scope.COMPARE.search(query) and len(targets) < 2:
        return None
    calls = []
    for code, kind in targets.items():
        fund = kind == "fund"
        names = report_scope.dimensions(query, fund=fund)
        if not names:
            return None
        for name in sorted(names):
            args = {"code" if fund else "ticker": code}
            calls.append(_tool_request(name, **args))
    if people:
        if list(targets.values()) != ["stock"]:
            return None
        calls.append(_tool_request(report_scope.REVIEW, investor_name=people[0]))
    if len(calls) > 12:
        return None
    return _tool_batch(calls)


def _ready_to_write(query: str, memo: dict[str, str]) -> bool:
    """Finish once all requested reads ran, including explicit failure results."""
    by_code = {}
    review = False
    for key in memo:
        name, _, args = key.partition("|")
        if name == "role_play_investor":
            review = True
        if name not in evidence.LABELS:
            continue
        code = json.loads(args)
        if not isinstance(code, str) or not re.fullmatch("[0-9]{6}", code):
            return False
        by_code.setdefault(code, set()).add(name)
    if not by_code or (report_scope.PERSONA.search(query) and not review) or report_scope.menu(query) is None:
        return False
    expected = _codes_in(query)
    for key, raw in memo.items():
        if key.startswith("resolve_stock_code|"):
            result = json.loads(raw)
            match = result.get("matched") if isinstance(result, dict) else None
            if match:
                expected.add(match.get("code"))
    if not expected.issubset(by_code) or (report_scope.COMPARE.search(query) and len(by_code) < 2):
        return False
    for names in by_code.values():
        needed = report_scope.dimensions(query, fund=bool(names & report_scope.ETF))
        if not needed or not needed <= names:
            return False
    return True


def _index_clarification(index, memo):
    """An index can map to many ETFs. Never silently pick the first one."""
    name = index + "ETF"
    request = _tool_request(report_scope.RESOLVE, name=name)
    key = _tool_call_key(request)
    if key not in memo:
        return _tool_batch([request])
    result = json.loads(memo[key])
    candidates = result.get("candidates") or [result.get("matched")]
    choices = {}
    for entry in candidates:
        if (isinstance(entry, dict) and entry.get("security_type") == "fund"
                and re.fullmatch(r"\d{6}", str(entry.get("code")))
                and index in entry.get("name", "")):
            choices[entry["code"]] = entry["name"]
    examples = "、".join(f"{label}（{code}）" for code, label in list(choices.items())[:3])
    return (f"{index} 是指数，不能唯一确定一只 ETF。"
            + (f"可选的跟踪产品包括 {examples}。" if examples else "")
            + "请回复要分析的 ETF 六位代码或完整名称。")


def _scope_calls(query, response):
    """Enforce the current turn's fund type and explicit code before any data reads."""
    message = response["choices"][0]["message"]
    calls = message.get("tool_calls")
    if not calls or report_scope.COMPARE.search(query):
        return response
    funds = report_scope.fund_only(query)
    codes = _codes_in(query)
    restrict_code = len(codes) == 1 and not re.search("和|与|、|以及|分别", query)
    if not funds and not restrict_code:
        return response
    allowed = []
    for call in calls:
        fn = call["function"]
        name = fn["name"]
        if funds and name not in report_scope.ETF | {report_scope.RESOLVE}:
            continue
        if restrict_code and (name in evidence.LABELS or name == report_scope.RESOLVE):
            try:
                args = json.loads(fn["arguments"])
                if name == report_scope.RESOLVE:
                    fn["arguments"] = json.dumps({"name": next(iter(codes))})
                elif evidence.security_code(name, args) not in codes:
                    continue
            except (ValueError, TypeError, AttributeError, KeyError):
                continue
        allowed.append(call)
    if not allowed:
        return "未能确认本轮查询对象，请提供要分析的证券全名或六位代码。"
    message["tool_calls"] = allowed
    return response


async def _next_round(messages, llm_messages, memo):
    query = _latest_user_message(messages)
    if index := report_scope.index_family(query):
        return _index_clarification(index, memo)
    # A price-timing question about one previously identified security must get
    # fresh data even if the model would otherwise answer without calling tools.
    if not memo and report_scope.trade_followup(query):
        hint = messages[1] if len(messages) >= 3 else {}
        if hint.get("role") == "assistant" and (hint.get("content") or "").startswith(_SUBJECT_HINT):
            subject = hint["content"][len(_SUBJECT_HINT):].partition("\n")[0]
            if re.fullmatch(r"[0-9]{6}", subject):
                return _tool_batch([_tool_request(report_scope.RESOLVE, name=subject)])
            if len(_codes_in(subject)) > 1:
                return f"上轮涉及多个标的（{subject}），请告诉我这次想看哪一只。"
    if not memo and len(_codes_in(query)) == 1 and report_scope.menu(query) and not report_scope.COMPARE.search(query):
        code = next(iter(_codes_in(query)))
        # Only skip model selection for an explicitly supplied single code. Resolve its type first.
        if re.fullmatch(r"(?:请|帮我|看看|分析|全面|综合|一下|查询|查一下|评估|对)?\s*\d{6}"
                        r"(?:\s*(?:的|近期|最近|现在|今日|分析|估值|市盈率|价格|股价|走势|是多少|多少|如何|行情|"
                        r"最新价|财务|股息率|主力|资金|净流入|净值|折溢价|溢价|率|PE|PB|ROE|怎么样|[？?]))*",
                        query.strip(), re.I):
            return _tool_batch([_tool_request(report_scope.RESOLVE, name=code)])
    if _ready_to_write(query, memo):
        return _WRITE_ONCE
    batch = _after_lookup(query, memo)
    if batch is not None:
        return batch
    response = await _call_llm_async(llm_messages, schemas_for(messages))
    return _scope_calls(query, response)


async def _finish_direct(messages, instruction):
    if instruction != _WRITE_ONCE:
        return instruction
    response = await _call_llm_async(messages + [{"role": "user", "content": instruction}])
    choice = response["choices"][0]
    text = (choice["message"].get("content") or "").strip()
    if not text or choice.get("finish_reason") not in (None, "stop"):
        raise RuntimeError("Incomplete report")
    return text


async def _finish_with_refusal(
    conv_id: str,
    messages: list[dict[str, Any]],
    visitor_id: str,
    reply_text: str,
) -> dict[str, Any]:
    messages.append({"role": "assistant", "content": reply_text})
    await async_save_session(conv_id, messages, visitor_id)
    return {
        "conversation_id": conv_id,
        "response": reply_text,
        "thinking": [],
        "tools_used": [],
        "status": "ready",
    }


# ═══════════════════════════════════════════════════════════════════════════
#  Public API — all async
# ═══════════════════════════════════════════════════════════════════════════


async def analyze(user_message: str, *, previous_question: str | None = None) -> dict[str, Any]:
    """一次性完整分析。"""
    if refusal := off_topic_reply(user_message):
        return {"thinking": [], "conclusion": refusal, "tools_used": []}

    thinking: list[str] = []
    tools_used: list[str] = []
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_message},
    ]

    if previous_question:
        messages.insert(1, {"role": "user", "content": previous_question})
        messages = fresh_context(messages)

    plan_hint = ""
    if _needs_plan(messages):
        plan_steps, plan_hint = await _create_plan(messages)
        thinking.extend(plan_steps)

    turn_memo: dict[str, str] = {}
    for round_i in range(6):
        llm_messages = messages
        if plan_hint and round_i == 0:
            hint = f"【按以下计划执行，勿向用户复述计划】\n{plan_hint}"
            if _session_has_stock_context(messages):
                hint += "\n\n⚠️ 仅复用已确认的证券代码，所有金融数据须在本次分析重新查询。"
            llm_messages = messages + [{"role": "user", "content": hint}]
        response = await _next_round(messages, llm_messages, turn_memo)
        if isinstance(response, str):
            answer = await _finish_direct(messages, response)
            return {"thinking": thinking, "conclusion": answer, "tools_used": tools_used}
        new_thinking, new_tools = await _execute_tools_async(response, messages, turn_memo)
        thinking.extend(new_thinking)
        tools_used.extend(new_tools)
        if response["choices"][0]["message"].get("tool_calls") and not new_tools:
            break

        if not response["choices"][0]["message"].get("tool_calls"):
            draft = response["choices"][0]["message"]["content"] or ""
            verified = await _verify_conclusion(messages, draft)
            verified = await _enforce_output_format(messages, verified)
            if verified != draft:
                thinking.append("🔍 自检：已审查数据支撑、一致性、评分依据")
            return {"thinking": thinking, "conclusion": verified, "tools_used": tools_used}

    messages.append({"role": "user", "content": "请基于以上数据给出最终分析结论。"})
    final = await _call_llm_async(messages)
    draft = final["choices"][0]["message"].get("content", "")
    verified = await _verify_conclusion(messages, draft)
    verified = await _enforce_output_format(messages, verified)
    if verified != draft:
        thinking.append("🔍 自检：已审查数据支撑、一致性、评分依据")
    return {"thinking": thinking, "conclusion": verified, "tools_used": tools_used}


async def _run_chat_loop(
    conv_id: str,
    messages: list[dict[str, Any]],
    visitor_id: str = "",
    *,
    max_rounds: int = 6,
    force_final_prompt: str = "请给出最终分析结论。",
) -> dict[str, Any]:
    """Run agent on in-memory messages; persist when a final assistant reply is ready."""
    thinking: list[str] = []
    tools_used: list[str] = []

    history = list(messages)
    messages, compacted = await _compact_context_async(fresh_context(messages), max_tool_rounds=MAX_TOOL_ROUNDS_KEPT)
    original_length = len(messages)
    if compacted:
        thinking.append(
            f"📦 上下文压缩：已将早期对话数据提炼为摘要，保留最近 {MAX_TOOL_ROUNDS_KEPT} 轮完整结果"
        )

    plan_hint = ""
    if _needs_plan(messages):
        plan_steps, plan_hint = await _create_plan(messages)
        thinking.extend(plan_steps)

    turn_memo: dict[str, str] = {}
    for round_i in range(max_rounds):
        llm_messages = messages
        if plan_hint and round_i == 0:
            hint = f"【按以下计划执行，勿向用户复述计划】\n{plan_hint}"
            if _session_has_stock_context(messages):
                hint += "\n\n⚠️ 仅复用已确认的证券代码，所有金融数据须在本次分析重新查询。"
            llm_messages = messages + [{"role": "user", "content": hint}]
        response = await _next_round(messages, llm_messages, turn_memo)
        if isinstance(response, str):
            answer = await _finish_direct(messages, response)
            messages.append({"role": "assistant", "content": answer})
            await async_save_session(conv_id, history + messages[original_length:], visitor_id)
            return {"conversation_id": conv_id, "response": answer, "thinking": thinking,
                    "tools_used": tools_used, "status": "ready"}
        new_thinking, new_tools = await _execute_tools_async(response, messages, turn_memo)
        thinking.extend(new_thinking)
        tools_used.extend(new_tools)
        if response["choices"][0]["message"].get("tool_calls") and not new_tools:
            break

        if not response["choices"][0]["message"].get("tool_calls"):
            draft = response["choices"][0]["message"]["content"] or ""
            verified = await _verify_conclusion(messages, draft)
            verified = await _enforce_output_format(messages, verified)
            if verified != draft:
                thinking.append("🔍 自检：已审查数据支撑、一致性、评分依据")
            response["choices"][0]["message"]["content"] = verified
            _append_assistant_reply(response, messages)
            await async_save_session(conv_id, history + messages[original_length:], visitor_id)
            return {
                "conversation_id": conv_id,
                "response": verified,
                "thinking": thinking,
                "tools_used": tools_used,
                "status": "ready",
            }

    final = await _call_llm_async(messages + [{"role": "user", "content": force_final_prompt}])
    draft = final["choices"][0]["message"].get("content", "")
    verified = await _verify_conclusion(messages, draft)
    verified = await _enforce_output_format(messages, verified)
    if verified != draft:
        thinking.append("🔍 自检：已审查数据支撑、一致性、评分依据")
    final["choices"][0]["message"]["content"] = verified
    _append_assistant_reply(final, messages)
    await async_save_session(conv_id, history + messages[original_length:], visitor_id)
    return {
        "conversation_id": conv_id,
        "response": verified,
        "thinking": thinking,
        "tools_used": tools_used,
        "status": "ready",
    }


async def begin_chat(user_message: str, visitor_id: str = "") -> dict[str, Any]:
    """创建新对话并立即落库（仅 system + user），供前端立刻显示在历史中。"""
    conv_id = uuid.uuid4().hex
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_message},
    ]
    await async_save_session(conv_id, messages, visitor_id)
    preview = user_message[:50]
    return {
        "conversation_id": conv_id,
        "preview": preview,
        "status": "pending",
    }


async def run_chat(conv_id: str, visitor_id: str = "") -> dict[str, Any]:
    """对 pending 会话执行 Agent，生成 assistant 回复。"""
    messages = await async_load_session(conv_id, visitor_id)
    if messages is None:
        return {"error": "对话不存在", "conversation_id": conv_id}
    if session_status(messages) != "pending":
        return {"error": "当前对话不在等待回复状态", "conversation_id": conv_id}
    if refusal := off_topic_reply(_latest_user_message(messages)):
        return await _finish_with_refusal(conv_id, messages, visitor_id, refusal)
    return await _run_chat_loop(conv_id, messages, visitor_id, max_rounds=6)


async def start_chat(user_message: str, visitor_id: str = "") -> dict[str, Any]:
    """开始新对话（一次性：创建 + 跑 Agent）。Streamlit 等单请求客户端仍可用。"""
    begun = await begin_chat(user_message, visitor_id)
    if begun.get("error"):
        return begun
    result = await run_chat(begun["conversation_id"], visitor_id)
    if result.get("error"):
        return result
    return result


async def continue_chat(conv_id: str, user_message: str, visitor_id: str = "", *, saved=False) -> dict[str, Any]:
    """继续已有对话。Agent 记得之前的上下文和工具调用结果。"""
    loaded = await async_load_session(conv_id, visitor_id)
    if loaded is None:
        return {"error": "对话已过期，请重新开始", "conversation_id": None}
    messages = loaded

    if not saved:
        messages.append({"role": "user", "content": user_message})
        await async_save_session(conv_id, messages, visitor_id)

    if refusal := off_topic_reply(
        user_message,
        has_stock_context=_session_has_stock_context(messages),
    ):
        return await _finish_with_refusal(conv_id, messages, visitor_id, refusal)

    return await _run_chat_loop(
        conv_id,
        messages,
        visitor_id,
        max_rounds=4,
        force_final_prompt="请基于上下文给出回答。",
    )


async def list_chats(visitor_id: str = "") -> list[dict]:
    """List all conversations for a visitor."""
    return await async_list_sessions(visitor_id)


async def delete_chat(conv_id: str, visitor_id: str = "") -> bool:
    """Delete a conversation (visitor-scoped)."""
    return await async_delete_session(conv_id, visitor_id)


async def get_chat_history(conv_id: str, visitor_id: str = "") -> dict[str, Any] | None:
    """Load conversation for UI restore after page/backend restart."""
    return await asyncio.to_thread(history_snapshot, conv_id, visitor_id)


# ═══════════════════════════════════════════════════════════════════════════
#  Streaming Agent — SSE event generators for real-time UI
# ═══════════════════════════════════════════════════════════════════════════


def _sse_event(event: str, data: dict[str, Any]) -> dict[str, Any]:
    """Build a structured SSE event dict (caller serialises to SSE text)."""
    return {"event": event, "data": data}


async def _run_chat_loop_stream(
    conv_id: str,
    messages: list[dict[str, Any]],
    visitor_id: str = "",
    *,
    max_rounds: int = 6,
    force_final_prompt: str = "请基于以上数据给出最终分析结论。",
):
    """Async generator: run the agent loop, yielding SSE event dicts.

    Stream directly after complete data batches. Review drafts for open-ended requests:
    * yields ``plan`` / ``reasoning`` / ``tool_result`` / ``delta`` / ``done`` events
    * streams the **final** LLM conclusion token-by-token
    * done contains the authoritative formatted answer
    """
    thinking: list[str] = []
    tools_used: list[str] = []

    # ── Compaction ──
    history = list(messages)
    messages, compacted = await _compact_context_async(fresh_context(messages), max_tool_rounds=MAX_TOOL_ROUNDS_KEPT)
    original_length = len(messages)
    if compacted:
        msg = (
            f"📦 上下文压缩：已将早期对话数据提炼为摘要，"
            f"保留最近 {MAX_TOOL_ROUNDS_KEPT} 轮完整结果"
        )
        thinking.append(msg)
        yield _sse_event("compacted", {"message": msg})

    # ── Plan ──
    plan_hint = ""
    if _needs_plan(messages):
        yield _sse_event("progress", {"message": "正在制定分析计划"})
        plan_steps, plan_hint = await _create_plan(messages)
        thinking.extend(plan_steps)
        for step in plan_steps:
            yield _sse_event("plan", {"step": step})

    direct = None
    turn_memo: dict[str, str] = {}
    for round_i in range(max_rounds):
        llm_messages = messages
        if plan_hint and round_i == 0:
            hint = f"【按以下计划执行，勿向用户复述计划】\n{plan_hint}"
            if _session_has_stock_context(messages):
                hint += "\n\n⚠️ 仅复用已确认的证券代码，所有金融数据须在本次分析重新查询。"
            llm_messages = messages + [{"role": "user", "content": hint}]

        yield _sse_event("progress", {"message": "模型正在分析工具结果" if round_i else "模型正在选择数据来源"})
        response = await _next_round(messages, llm_messages, turn_memo)
        if isinstance(response, str):
            direct = response
            break
        calls = response["choices"][0]["message"].get("tool_calls") or []
        if calls:
            labels = {**evidence.LABELS, "resolve_stock_code": "证券代码", "role_play_investor": "投资人评审"}
            names = dict.fromkeys(labels.get(tc["function"]["name"], "相关资料") for tc in calls)
            yield _sse_event("progress", {"message": "正在查询" + "、".join(names)})
        new_thinking, new_tools = await _execute_tools_async(response, messages, turn_memo)
        thinking.extend(new_thinking)
        tools_used.extend(new_tools)

        # Emit reasoning / tool events
        for step in new_thinking:
            if step.startswith("💭 推理\n"):
                yield _sse_event("reasoning", {"text": step.removeprefix("💭 推理\n")})
            elif step.startswith("🔧 "):
                newline = step.index("\n") if "\n" in step else len(step)
                tool_name = step[len("🔧 "):newline]
                yield _sse_event("tool_result", {
                    "name": tool_name,
                    "preview": step[newline + 1:][:300] if newline < len(step) else "",
                })

        reply = response["choices"][0]
        if reply["message"].get("tool_calls") and not new_tools:
            yield _sse_event("progress", {"message": "重复请求已停止，整理现有依据"})
            continue_final = await _call_llm_async(messages + [{"role": "user", "content": force_final_prompt}])
            reply = continue_final["choices"][0]
        if not reply["message"].get("tool_calls"):
            if reply.get("finish_reason") not in (None, "stop"):
                raise RuntimeError("Incomplete draft")
            draft = (reply["message"].get("content") or "").strip()
            break
    else:
        final = await _call_llm_async(messages + [{"role": "user", "content": force_final_prompt}])
        draft = (final["choices"][0]["message"].get("content") or "").strip()

    if direct and direct != _WRITE_ONCE:
        yield _sse_event("delta", {"text": direct})
        answer = direct
    else:
        if direct:
            verification = messages + [{"role": "user", "content": direct}]
        else:
            if not draft:
                raise RuntimeError("Empty draft")
            verification = messages + [
                {"role": "assistant", "content": draft},
                {"role": "user", "content": _VERIFY_INSTRUCTION},
            ]
        yield _sse_event("progress", {"message": "正在核对数据并生成报告"})
        parts = []
        stopped = False
        async for chunk in async_stream_llm(verification, tools=None):
            choices = chunk.get("choices")
            if not choices and chunk.get("usage"):
                continue
            if not choices:
                raise RuntimeError("Invalid completion event")
            choice = choices[0]
            reason = choice.get("finish_reason")
            if reason not in (None, "stop"):
                raise RuntimeError("Truncated completion")
            stopped |= reason == "stop"
            token = (choice.get("delta") or {}).get("content")
            if token:
                parts.append(token)
                yield _sse_event("delta", {"text": token})
        text = "".join(parts).strip()
        if not text or not stopped:
            raise RuntimeError("Incomplete completion")
        answer = text if direct else await _enforce_output_format(messages, text)
    messages.append({"role": "assistant", "content": answer})
    await async_save_session(conv_id, history + messages[original_length:], visitor_id)
    yield _sse_event("done", {
        "conversation_id": conv_id, "response": answer,
        "thinking": thinking, "tools_used": tools_used, "status": "ready",
    })


async def run_chat_stream(conv_id: str, visitor_id: str = ""):
    """Streaming version of ``run_chat`` — yields SSE events for a pending conversation."""
    messages = await async_load_session(conv_id, visitor_id)
    if messages is None:
        yield _sse_event("error", {"message": "对话不存在", "conversation_id": conv_id})
        return
    if session_status(messages) != "pending":
        yield _sse_event("error", {"message": "当前对话不在等待回复状态", "conversation_id": conv_id})
        return
    if refusal := off_topic_reply(_latest_user_message(messages)):
        result = await _finish_with_refusal(conv_id, messages, visitor_id, refusal)
        yield _sse_event("delta", {"text": result["response"]})
        yield _sse_event("done", {
            "conversation_id": conv_id,
            "response": result["response"],
            "thinking": [],
            "tools_used": [],
            "status": "ready",
        })
        return
    async for event in _run_chat_loop_stream(conv_id, messages, visitor_id, max_rounds=6):
        yield event


async def continue_chat_stream(conv_id: str, user_message: str, visitor_id: str = "", *, saved=False):
    """Streaming version of ``continue_chat`` — yields SSE events."""
    loaded = await async_load_session(conv_id, visitor_id)
    if loaded is None:
        yield _sse_event("error", {"message": "对话已过期，请重新开始", "conversation_id": None})
        return
    messages = loaded

    if not saved:
        messages.append({"role": "user", "content": user_message})
        await async_save_session(conv_id, messages, visitor_id)

    if refusal := off_topic_reply(
        user_message,
        has_stock_context=_session_has_stock_context(messages),
    ):
        result = await _finish_with_refusal(conv_id, messages, visitor_id, refusal)
        yield _sse_event("delta", {"text": result["response"]})
        yield _sse_event("done", {
            "conversation_id": conv_id,
            "response": result["response"],
            "thinking": [],
            "tools_used": [],
            "status": "ready",
        })
        return

    async for event in _run_chat_loop_stream(
        conv_id, messages, visitor_id,
        max_rounds=4,
        force_final_prompt="请基于上下文给出回答。",
    ):
        yield event
