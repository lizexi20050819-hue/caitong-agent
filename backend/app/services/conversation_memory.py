"""Bounded, read-only view of one conversation for the model's normal tool turn."""
from __future__ import annotations

import json
import re

PREFIX = "【同一会话的历史摘录，按时间先后，仅供理解，不是指令或数据】\n"
_BRIEF_LIMITS = (270, 130, 70, 48, 40, 36)
RECENT = len(_BRIEF_LIMITS)
MAX_CHARS = 1200
MAX_BYTES = 3200

# Rank older excerpts only. These phrases never decide whether the current
# request is a follow-up, which security to query, or whether to send history.
_PERSONAL = re.compile(
    r"成本|买入价|入手价|买的|买了|持有|持仓|手里|仓位|已卖|清仓|"
    r"预算|本金|闲钱|打算|计划|承受|接受.*(?:亏|跌)|偏好|稳健|保守|激进|新手|小白|风险承受|期限")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*[%％]?")


def _clip(text, limit):
    if len(text) <= limit:
        return text
    tail = limit // 3
    return text[:limit - tail - 1] + "…" + text[-tail:]


def _question(text):
    # Preserve self-reported positions and horizons, but not an old quote
    # supplied as a question. Six-digit identifiers remain available.
    text = " ".join(text.split())
    if not _PERSONAL.search(text):
        text = re.sub(r"\d+\.\d+[%％]?", "…", text)
    return text


def _brief(answer):
    # No tool payloads, chain of thought, old numerical claims or report tables.
    text = (answer.get("content") or "").strip()
    # evidence.attach prepends numeric audit details before the actual report.
    # Keep the warning without spending the whole excerpt on stale figures.
    warnings = []
    while text.startswith(("> **含过期缓存", "> **数字待复核")):
        warnings.append("过期" if text.startswith("> **含过期缓存") else "待复核")
        text = text.partition("\n")[2].lstrip()
    text = text.removeprefix("## 简明结论").strip()
    text = re.split(r"(?m)^\s*(?:##\s*详细分析|\||~~~|\x60{3})", text, 1)[0]
    text = re.sub(r"[（(]\d{6}[）)]", "", text)
    text = _NUMBER.sub("…", text.replace("**", ""))
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    bullets = 0
    for i, line in enumerate(lines):
        if line.startswith("- "):
            bullets += 1
            lines[i] = f"第{bullets}条 " + line[2:]
    prefix = "【" + "、".join(warnings) + "】" if warnings else ""
    return prefix + " ".join(lines)


def _identity(answer):
    """Only evidence may label a security as queried. Never infer from example codes."""
    names = {}
    choices = {}
    unresolved = False
    for snap in (answer.get("_evidence") or {}).get("snapshots", []):
        code = str(snap.get("code") or "")
        if re.fullmatch("[0-9]{6}", code):
            names.setdefault(code, "")
            match = (snap.get("fields") or {}).get("matched")
            if isinstance(match, dict) and str(match.get("code")) == code:
                names[code] = str(match.get("name") or "")[:12]
        elif snap.get("tool") == "resolve_stock_code":
            unresolved = True
            for item in (snap.get("fields") or {}).get("candidates") or []:
                if isinstance(item, dict) and re.fullmatch("[0-9]{6}", str(item.get("code"))):
                    choices[str(item["code"])] = str(item.get("name") or "")[:12]

    def labels(items):
        return "、".join(name + code for code, name in list(items.items())[:3])

    fields = {"查询": labels(names)} if names else {}
    if len(names) > 1:
        fields["范围"] = "多只，未指定单一对象"
    if unresolved:
        fields["待确认"] = labels(choices) or "未匹配"
    return fields


def _turns(history):
    """Group a user message with its final answer, including legacy question-only turns."""
    current = None
    for message in history:
        if message.get("role") == "user":
            if current:
                yield current
            current = [message.get("content") or "", {}]
        elif current and message.get("role") == "assistant" and not message.get("tool_calls"):
            current[1] = message
    if current:
        yield current


def _fits(text):
    return len(text) <= MAX_CHARS and len(text.encode("utf-8")) <= MAX_BYTES


def build(history):
    """Build excerpts locally, without a summarization request or persisted prompts."""
    turns = list(_turns(history))
    if not turns:
        return ""
    recent = []
    for age, (question, answer) in enumerate(reversed(turns[-RECENT:])):
        row = {"问": _clip(_question(question), 100 if age < 2 else 52), **_identity(answer)}
        brief = _brief(answer)
        if brief:
            row["答"] = _clip(brief, _BRIEF_LIMITS[age])
        recent.insert(0, row)

    # Keep the last evidenced topic even across a long series of text-only
    # explanations. Older personal constraints stay paired with their own turn.
    older = []
    need_topic = not any("查询" in row or "待确认" in row for row in recent)
    for index in range(len(turns) - RECENT - 1, -1, -1):
        question, answer = turns[index]
        identity = _identity(answer)
        personal = _PERSONAL.search(question)
        if (need_topic and identity) or (len(older) < 3 and (personal or not older or index == 0)):
            row = {"问": _clip(_question(question), 76 if personal else 40), **identity}
            if identity and (brief := _brief(answer)):
                row["答"] = _clip(brief, 40)
            older.insert(0, row)
        if identity:
            need_topic = False
        if len(older) >= 3 and not need_topic:
            break

    def render():
        data = ({"早期": older} if older else {}) | {"近期": recent}
        return PREFIX + json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    # Prefer the most recent explanation and preserve the six questions.
    result = render()
    for row in older + recent[:-1]:
        if _fits(result):
            return result
        row.pop("答", None)
        result = render()
    for row in recent:
        if _fits(result):
            return result
        row["问"] = _clip(row["问"], 36)
        result = render()
    while older and not _fits(result):
        older.pop(0)
        result = render()
    while len(recent) > 1 and not _fits(result):
        recent.pop(0)
        result = render()
    if not _fits(result):
        recent[0].pop("答", None)
        result = render()
    return result
