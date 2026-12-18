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
import re
import time
import uuid
from pathlib import Path
from typing import Any

from backend.app.services import observability
from backend.app.services.llm import async_stream_llm, get_async_http, get_sync_http, load_config, model_options
from backend.app.services.session_store import (
    async_delete_session,
    async_list_sessions,
    async_load_session,
    async_save_session,
    async_ui_messages,
    stored_status,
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

_SYSTEM_DEFAULT = """你是 A 股投研 Agent。目标：理解用户意图，用**最少必要**的工具获取数据，给出有观点的结论。

## 工作方式（Agent 思维）

每轮回答前先在心里明确：
1. **用户真正要什么**（完整分析 / 单点追问 / 对比 / 是否值得买）
2. **最少需要哪些数据**——只调与问题直接相关的工具，禁止无脑全量拉取
3. **是否需要投资人视角**——仅当用户要完整首诊、或明确问「投资人怎么看/多方观点」时，才调用 `role_play_investor`（1-3 位即可，按问题选维度）
4. **何时可以不调工具**——追问且上下文已有数据时，直接基于历史 tool 结果回答

## 确定标的

用户可能说名称（如「茅台」「沪深300ETF」）或代码。你必须按场景处理：

- **首次分析新标的**：先调用 `resolve_stock_code` 查找代码
- **追问同一标的**（上下文已有的 tool 结果对该标的已有代码和数据）：**禁止重复调用 resolve_stock_code**，直接复用已有代码和数据
- **切换新标的**（用户提到新的股票名称或代码）：重新调用 `resolve_stock_code`
- 无论如何，禁止自己凭空编造代码

判断标准：翻看历史 tool 结果，如果已有该标的的 resolve 结果和数据，就是「追问同一标的」；如果用户提到的名称/代码与历史不同，才是「切换标的」。

## 工具选用原则（示例，非固定流程）

| 用户意图 | 优先工具（按需，不必全调） |
|---------|---------------------------|
| 估值贵不贵 | resolve → 估值/行情相关（追问时跳过 resolve） |
| 北向/资金 | resolve → 资金类（追问时跳过 resolve） |
| 财务质量 | resolve → 财务相关（追问时跳过 resolve） |
| 完整分析某股 | resolve → 2-4 个关键维度 + 可选投资人 |
| ETF 值得买吗 | resolve → etf_info/holdings/performance + 按需穿透 |
| 追问同一标的 | **禁止调用工具**，直接用历史 tool 结果回答；除非用户明确要之前没拉过的数据 |

调工具前用一两句话说明**为什么调这个工具**（会展示在用户界面的推理步骤中）。

## 对话模式

- **首轮完整分析**：给出综合评分 + 分章节结论；章节随问题展开，不必套固定模板
- **追问**：只答所问，不重复整份报告；无新评分时可省略综合评分段
- **换标的或缺数据**：重新 resolve，再按需调工具

## 输出格式（完整分析时遵守）

- 第一块先写综合评分：`### 综合评分\n**XX/100** — 看多/中性/看空（一句话理由）`
- 然后 `---` 和正文（核心数据、估值、资金、投资人观点等——**有什么写什么**）
- 追问轮若无新评分，可省略综合评分段

## 无关问题（必须遵守）

- 仅回答 **A 股个股、场内 ETF/基金** 投研问题
- 天气、编程、闲聊、写诗等：**礼貌拒答**，说明职责边界
- 无关问题 **禁止调用任何工具**，禁止编造数据

## 关键规则

- 数字必须来自工具结果，没有就说「暂无该数据」
- 投资人评审必须基于真实数据
- 敢于表态，综合评分 0-100

> 不构成投资建议
"""

_PLAN_DEFAULT = """请仅针对用户最新问题，输出简洁分析计划（3-5 条，每条一行）：

**第一步：检查上下文已有数据**。翻看历史 tool 结果，列出已有该标的的哪些数据（如 PE/PB/ROE/北向/财务等）。如果该标的的数据已经齐全，直接写「数据已充足，无需新工具调用」。

然后：
1. 用户意图是什么
2. 已有数据 vs 缺失数据（如已有则标注"复用"）
3. 最小必要工具（仅列出确实缺少、必须新调的工具；已有数据的维度写"无需"）
4. 是否需要 role_play_investor（仅完整首诊或用户明确问投资人/多方观点时）
5. 预期输出要点

重要：追问同一标的时，如果历史 tool 结果已覆盖用户问题的数据维度，必须标注"数据已充足"并跳过所有工具。

不要调用工具，不要写最终结论。"""

_VERIFY_DEFAULT = """你是审查员。请审视上面的分析草稿，逐项检查后输出修正版最终结论：

1. **数据支撑**：每个关键数字是否有工具返回的原始数据作为依据？无依据的数字要删除或标注"暂无数据"
2. **内部一致**：不同数据源之间有无矛盾？（如 PE 很低但 ROE 也很低 → 可能是价值陷阱，要在结论中提醒）
3. **评分合理**：综合评分是否考虑了正反两面？评分依据是否在正文中有体现？
4. **覆盖完整**：用户问的所有点都覆盖了吗？遗漏的要补充
5. **敢表态**：不要和稀泥。评分 0-100，看多/中性/看空要给出明确立场和理由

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
_VERIFY_INSTRUCTION = _load_prompt("verify", _VERIFY_DEFAULT)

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


def _needs_plan(messages: list[dict[str, Any]]) -> bool:
    """Short follow-ups with prior tool context skip the extra planning LLM call.

    Plan is mainly useful for first-time analysis or complex multi-stock
    comparisons.  For same-stock follow-ups it often causes unnecessary
    tool re-fetches and adds latency.
    """
    user_msg = _latest_user_message(messages)
    if not user_msg:
        return False
    # Session has tool data → likely a follow-up; skip plan unless it's a
    # long / complex request that genuinely benefits from planning.
    if _session_has_stock_context(messages) and len(user_msg) <= 80:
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


def _call_llm(messages: list[dict], tools: list[dict] | None = None) -> dict:
    """Call DeepSeek/OpenAI API (sync — used by sync helpers and tests)."""
    config = load_config()
    if config is None:
        raise RuntimeError("未配置 LLM API Key")

    url = (config.get("base_url") or "https://api.deepseek.com").rstrip("/") + "/chat/completions"
    body: dict[str, Any] = {
        **model_options(config), "messages": messages,
        "temperature": 0.3, "max_tokens": 4096,
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"

    started = time.perf_counter()
    try:
        resp = get_sync_http().post(
            url,
            headers={"Authorization": f"Bearer {config['api_key']}", "Content-Type": "application/json"},
            json=body,
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception:
        observability.METRICS.record_llm_call(
            (time.perf_counter() - started) * 1000, ok=False
        )
        raise
    prompt_tokens, completion_tokens = observability.usage_from_response(payload)
    observability.METRICS.record_llm_call(
        (time.perf_counter() - started) * 1000,
        prompt_tokens,
        completion_tokens,
        ok=True,
    )
    return payload


async def _call_llm_async(messages: list[dict], tools: list[dict] | None = None) -> dict:
    """Call DeepSeek/OpenAI API (async — used by production code)."""
    config = load_config()
    if config is None:
        raise RuntimeError("未配置 LLM API Key")

    url = (config.get("base_url") or "https://api.deepseek.com").rstrip("/") + "/chat/completions"
    body: dict[str, Any] = {
        **model_options(config), "messages": messages,
        "temperature": 0.3, "max_tokens": 4096,
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"

    started = time.perf_counter()
    try:
        resp = await get_async_http().post(
            url,
            headers={"Authorization": f"Bearer {config['api_key']}", "Content-Type": "application/json"},
            json=body,
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception:
        observability.METRICS.record_llm_call(
            (time.perf_counter() - started) * 1000, ok=False
        )
        raise
    prompt_tokens, completion_tokens = observability.usage_from_response(payload)
    observability.METRICS.record_llm_call(
        (time.perf_counter() - started) * 1000,
        prompt_tokens,
        completion_tokens,
        ok=True,
    )
    return payload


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

_SCORE_BLOCK_RE = re.compile(r"###\s*综合评分.*?\*{0,2}\d{1,3}\s*/\s*100")  # 综合评分 with score

_FORMAT_CORRECTION = """你的上一条回复缺少「综合评分」模块。请在回复**最前面**补充：

### 综合评分
**XX/100** — 看多/中性/看空（一句话理由）

然后保留你原有的分析内容。不要删除任何已有内容，只把评分模块加在最前面。"""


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
    if not _needs_scoring_block(verified):
        return verified

    correction_messages = list(messages) + [
        {"role": "assistant", "content": verified},
        {"role": "user", "content": _FORMAT_CORRECTION},
    ]
    try:
        response = await _call_llm_async(correction_messages, tools=None)
        corrected = (response["choices"][0]["message"].get("content") or "").strip()
        # If the LLM ignored us, at least prepend a bare-minimum header
        if corrected and _needs_scoring_block(corrected):
            return f"### 综合评分\n**--/100** — 暂无评分依据\n\n---\n\n{verified}"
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

    # Fallback: byte-level truncation at a safe UTF-8 boundary
    raw = result_str.encode("utf-8")
    if len(raw) <= max_chars - 20:
        return result_str
    # Slice at byte boundary, then decode dropping any incomplete trailing char
    safe = raw[: max_chars - 20].decode("utf-8", errors="ignore")
    return safe + "…(截断)"


# ═══════════════════════════════════════════════════════════════════════════
#  Tool execution — sync (tests) + async (production)
# ═══════════════════════════════════════════════════════════════════════════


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
    except (json.JSONDecodeError, TypeError):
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
        args = json.loads(tc["function"]["arguments"])
        fn = TOOL_MAP.get(name)
        ok = True
        started = time.perf_counter()
        try:
            if fn and hasattr(fn, 'ainvoke'):
                result = await fn.ainvoke(args)
            elif fn and hasattr(fn, 'invoke'):
                result = await asyncio.to_thread(fn.invoke, args)
            elif fn:
                result = await asyncio.to_thread(fn, **args)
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

    gathered = await asyncio.gather(
        *[_invoke_one(tc) for tc in pending],
        return_exceptions=True,
    )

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


async def analyze(user_message: str) -> dict[str, Any]:
    """一次性完整分析。"""
    if refusal := off_topic_reply(user_message):
        return {"thinking": [], "conclusion": refusal, "tools_used": []}

    thinking: list[str] = []
    tools_used: list[str] = []
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_message},
    ]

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
                hint += "\n\n⚠️ 上下文已有该标的的代码和工具数据。优先复用，只调确实缺失的数据。"
            llm_messages = messages + [{"role": "user", "content": hint}]
        response = await _call_llm_async(llm_messages, TOOL_SCHEMAS)
        new_thinking, new_tools = await _execute_tools_async(response, messages, turn_memo)
        thinking.extend(new_thinking)
        tools_used.extend(new_tools)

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
    messages, compacted = await _compact_context_async(messages, max_tool_rounds=MAX_TOOL_ROUNDS_KEPT)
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
                hint += "\n\n⚠️ 上下文已有该标的的代码和工具数据。优先复用，只调确实缺失的数据。"
            llm_messages = messages + [{"role": "user", "content": hint}]
        response = await _call_llm_async(llm_messages, TOOL_SCHEMAS)
        new_thinking, new_tools = await _execute_tools_async(response, messages, turn_memo)
        thinking.extend(new_thinking)
        tools_used.extend(new_tools)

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


async def continue_chat(conv_id: str, user_message: str, visitor_id: str = "") -> dict[str, Any]:
    """继续已有对话。Agent 记得之前的上下文和工具调用结果。"""
    loaded = await async_load_session(conv_id, visitor_id)
    if loaded is None:
        return {"error": "对话已过期，请重新开始", "conversation_id": None}
    messages = loaded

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
    raw = await async_load_session(conv_id, visitor_id)
    if raw is None:
        return None
    ui = await async_ui_messages(conv_id, visitor_id)
    if ui is None:
        return None
    preview = ""
    for m in ui:
        if m["role"] == "user":
            preview = m["content"][:50]
            break
    return {
        "conversation_id": conv_id,
        "preview": preview,
        "status": await asyncio.to_thread(stored_status, conv_id, visitor_id) or session_status(raw),
        "messages": ui,
    }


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

    Reuse the draft for streaming verification:
    * yields ``plan`` / ``reasoning`` / ``tool_result`` / ``delta`` / ``done`` events
    * streams the **final** LLM conclusion token-by-token
    * done contains the authoritative formatted answer
    """
    thinking: list[str] = []
    tools_used: list[str] = []

    # ── Compaction ──
    history = list(messages)
    messages, compacted = await _compact_context_async(messages, max_tool_rounds=MAX_TOOL_ROUNDS_KEPT)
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
        plan_steps, plan_hint = await _create_plan(messages)
        thinking.extend(plan_steps)
        for step in plan_steps:
            yield _sse_event("plan", {"step": step})

    # ── Tool execution loop (non-streaming LLM for reliable tool_call JSON) ──
    turn_memo: dict[str, str] = {}
    for round_i in range(max_rounds):
        llm_messages = messages
        if plan_hint and round_i == 0:
            hint = f"【按以下计划执行，勿向用户复述计划】\n{plan_hint}"
            if _session_has_stock_context(messages):
                hint += "\n\n⚠️ 上下文已有该标的的代码和工具数据。优先复用，只调确实缺失的数据。"
            llm_messages = messages + [{"role": "user", "content": hint}]

        response = await _call_llm_async(llm_messages, TOOL_SCHEMAS)
        new_thinking, new_tools = await _execute_tools_async(response, messages, turn_memo)
        thinking.extend(new_thinking)
        tools_used.extend(new_tools)

        # Emit reasoning / tool events
        for step in new_thinking:
            if step.startswith("💭 推理\n"):
                yield _sse_event("reasoning", {"text": step[5:]})
            elif step.startswith("🔧 "):
                newline = step.index("\n") if "\n" in step else len(step)
                tool_name = step[3:newline]
                yield _sse_event("tool_result", {
                    "name": tool_name,
                    "preview": step[newline + 1:][:300] if newline < len(step) else "",
                })

        reply = response["choices"][0]
        if not reply["message"].get("tool_calls"):
            if reply.get("finish_reason") not in (None, "stop"):
                raise RuntimeError("Incomplete draft")
            draft = (reply["message"].get("content") or "").strip()
            break
    else:
        final = await _call_llm_async(messages + [{"role": "user", "content": force_final_prompt}])
        draft = (final["choices"][0]["message"].get("content") or "").strip()

    if not draft:
        raise RuntimeError("Empty draft")
    verification = messages + [
        {"role": "assistant", "content": draft},
        {"role": "user", "content": _VERIFY_INSTRUCTION},
    ]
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
    answer = await _enforce_output_format(messages, text)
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


async def continue_chat_stream(conv_id: str, user_message: str, visitor_id: str = ""):
    """Streaming version of ``continue_chat`` — yields SSE events."""
    loaded = await async_load_session(conv_id, visitor_id)
    if loaded is None:
        yield _sse_event("error", {"message": "对话已过期，请重新开始", "conversation_id": None})
        return
    messages = loaded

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
