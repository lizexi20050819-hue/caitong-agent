"""Conversation metadata and ordered messages, shared by SQLite and PostgreSQL."""
import asyncio
import json
import time
from typing import Any

import sqlalchemy as sa

from backend.app.config import ACTIVE
from backend.app.db import Conversation, LegacyImport, Message, Run, engine, session


def init_db():
    engine()


def _store(db, cid, messages, owner, created, updated, row=None):
    preview = next((str(m["content"])[:50] for m in messages
                    if m.get("role") == "user" and m.get("content")), "")
    if row is None:
        row = Conversation(id=cid, owner=owner, created=created, preview=preview)
        db.add(row)
    elif row.owner != owner:
        raise PermissionError("Conversation owner mismatch")
    row.updated = updated
    row.status = session_status(messages)
    db.flush()
    # Context compaction can replace a suffix. Leave the common prefix untouched.
    pos = 0
    for old in db.scalars(sa.select(Message.payload).where(
            Message.conversation_id == cid).order_by(Message.position)):
        if pos >= len(messages) or old != messages[pos]:
            db.execute(sa.delete(Message).where(Message.conversation_id == cid, Message.position >= pos))
            break
        pos += 1
    db.add_all(Message(conversation_id=cid, position=i, payload=m)
               for i, m in enumerate(messages[pos:], pos))


def import_legacy(db, source):
    """Atomic, repeatable import. Never restore previously deleted conversations."""
    count = 0
    for r in source.exec_driver_sql("SELECT * FROM chat_sessions").mappings():
        cid = r["conversation_id"]
        if db.get(LegacyImport, cid):
            continue
        if db.get(Conversation, cid):
            raise ValueError(f"Conflicting conversation {cid}")
        messages = json.loads(r["messages_json"])
        if not isinstance(messages, list) or not all(isinstance(m, dict) and "role" in m for m in messages):
            raise ValueError(f"Invalid messages in {cid}")
        # Legacy visitors never share the account namespace.
        owner = r.get("visitor_id") or ""
        if owner.startswith("user:"):
            raise ValueError("Reserved legacy visitor prefix")
        _store(db, cid, messages, owner, r["created_at"], r["updated_at"])
        db.add(LegacyImport(id=cid))
        count += 1
    return count


def save_session(conversation_id, messages, visitor_id=""):
    with session() as db, db.begin():
        row = db.get(Conversation, conversation_id, with_for_update=True)
        now = time.time()
        _store(db, conversation_id, messages, visitor_id, now, now, row)


def load_session(conversation_id, visitor_id=""):
    with session() as db:
        row = db.get(Conversation, conversation_id)
        if row is None or row.owner != visitor_id:
            return None
        return list(db.scalars(sa.select(Message.payload).where(
            Message.conversation_id == conversation_id).order_by(Message.position)))


def stored_status(cid, owner):
    with session() as db:
        return db.scalar(sa.select(Conversation.status).where(
            Conversation.id == cid, Conversation.owner == owner))


def delete_session(conversation_id, visitor_id=""):
    with session() as db, db.begin():
        return bool(db.execute(sa.delete(Conversation).where(
            Conversation.id == conversation_id, Conversation.owner == visitor_id,
            ~sa.exists().where(Run.conversation_id == conversation_id, Run.status.in_(ACTIVE))
        )).rowcount)


def session_status(messages: list[dict[str, Any]]) -> str:
    """pending = 已有用户提问，尚无对应 assistant 正文回复。"""
    last_user_idx = -1
    last_assistant_idx = -1
    for i, m in enumerate(messages):
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if role == "user" and content:
            last_user_idx = i
        elif role == "assistant" and content and not m.get("tool_calls"):
            last_assistant_idx = i
    if last_user_idx < 0:
        return "ready"
    if last_assistant_idx > last_user_idx:
        return "ready"
    return "pending"


def ui_messages(
    conversation_id: str, visitor_id: str = ""
) -> list[dict[str, str]] | None:
    """Extract user/assistant bubbles for the UI (no system/tool).

    带 tool_calls 的 assistant 消息是调工具前的过程说明，仅用于 LLM 上下文，
    不应作为聊天气泡展示（否则会与最终报告重复出现）。
    """
    raw = load_session(conversation_id, visitor_id)
    if raw is None:
        return None
    return _visible(raw)


def history_snapshot(cid, owner):
    # A single statement sees the same commit for messages, status and active ID.
    with session() as db:
        rows = db.execute(sa.select(Conversation.status, Conversation.preview, Run.id, Run.started, Message.payload)
            .select_from(Conversation)
            .outerjoin(Run, sa.and_(Run.conversation_id == Conversation.id,
                                    Run.owner == owner, Run.status.in_(ACTIVE)))
            .outerjoin(Message, Message.conversation_id == Conversation.id)
            .where(Conversation.id == cid, Conversation.owner == owner)
            .order_by(Message.position)).all()
        if not rows:
            return None
        status, preview, rid, started, _ = rows[0]
        return {"conversation_id": cid, "status": status, "preview": preview,
                "elapsed_seconds": max(0, time.time() - started) if started is not None else None,
                "active_run_id": rid, "messages": _visible(r.payload for r in rows if r.payload)}


def _visible(raw):
    ui: list[dict[str, str]] = []
    for m in raw:
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if role == "user" and content:
            ui.append({"role": "user", "content": content})
        elif role == "assistant" and content and not m.get("tool_calls"):
            entry = {"role": "assistant", "content": content}
            if m.get("_evidence"):
                entry["evidence"] = m["_evidence"]
            ui.append(entry)
    return ui


def list_sessions(visitor_id=""):
    with session() as db:
        rows = db.scalars(sa.select(Conversation).where(
            Conversation.owner == visitor_id).order_by(Conversation.updated.desc()))
        return [{"conversation_id": row.id, "status": row.status,
                 "preview": row.preview + ("（生成中…）" if row.status == "pending" else "（未完成）" if row.status in ("failed", "cancelled", "timeout") else "")}
                for row in rows]


async def async_init_db() -> None:
    await asyncio.to_thread(init_db)


async def async_save_session(
    conversation_id: str, messages: list[dict[str, Any]], visitor_id: str = ""
) -> None:
    from backend.app.services.run_context import current_run
    ctx = current_run.get()
    if ctx is not None:
        # Commit the final answer together with the terminal event, under the run lock.
        if (conversation_id, visitor_id) != (ctx.cid, ctx.owner):
            raise RuntimeError("Run does not own conversation")
        ctx.messages = messages
        return
    await asyncio.to_thread(save_session, conversation_id, messages, visitor_id)


async def async_load_session(
    conversation_id: str, visitor_id: str = ""
) -> list[dict[str, Any]] | None:
    return await asyncio.to_thread(load_session, conversation_id, visitor_id)


async def async_delete_session(conversation_id: str, visitor_id: str = "") -> bool:
    return await asyncio.to_thread(delete_session, conversation_id, visitor_id)


async def async_list_sessions(visitor_id: str = "") -> list[dict[str, str]]:
    return await asyncio.to_thread(list_sessions, visitor_id)


async def async_ui_messages(
    conversation_id: str, visitor_id: str = ""
) -> list[dict[str, str]] | None:
    return await asyncio.to_thread(ui_messages, conversation_id, visitor_id)
