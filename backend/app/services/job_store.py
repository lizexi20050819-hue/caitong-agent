"""PostgreSQL is authoritative. Redis delivery may be duplicated or interrupted."""
from datetime import datetime, timedelta
from .feed_cache import CN
import hashlib
import json
import time
from contextlib import contextmanager
from uuid import uuid4

import sqlalchemy as sa
from fastapi import HTTPException

from backend.app import config
from backend.app.api.limits import admit, consume
from backend.app.db import CallBilling, Conversation, Job, Message, ModelCall, Run, RunEvent, session
from backend.app.services.session_store import _store, session_status


@contextmanager
def transaction():
    with session() as db, db.begin():
        if db.bind.dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        yield db


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def submit(owner, cid, question, kind, key, ip):
    from backend.app.services.agent import SYSTEM_PROMPT

    request_key = digest(owner + ":" + key) if key else None
    fingerprint = digest(json.dumps([cid, question, kind]))
    with transaction() as db:
        if db.bind.dialect.name == "postgresql":
            # Serialize the replay check and quota charge for an identity.
            db.execute(sa.select(sa.func.pg_advisory_xact_lock(int(digest(owner)[:15], 16))))
        if request_key:
            old = db.scalar(sa.select(Job).where(Job.request_key == request_key))
            if old:
                if old.fingerprint != fingerprint or db.get(Run, old.id).owner != owner:
                    raise HTTPException(409, "请求编号已用于其他分析")
                return old.id, False
        if not owner.startswith("user:"):
            consume(db, "guest_ip", ip, 86400, config.limit("GUEST_IP_DAILY_RUNS", 30))
        now = time.time()
        if not cid and kind != "analyze":
            cid = uuid4().hex
            messages = [{"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": question}]
            _store(db, cid, messages, owner, now, now)
            question = None
        rid = admit(db, owner, cid, "queued")
        if cid:
            conv = db.get(Conversation, cid)
            if question:
                # Persist a follow-up exactly once, including across worker crashes.
                pos = db.scalar(sa.select(sa.func.max(Message.position)).where(Message.conversation_id == cid))
                db.add(Message(conversation_id=cid, position=0 if pos is None else pos + 1,
                               payload={"role": "user", "content": question}))
                kind += "_followup"
            elif conv.status not in ("pending", "failed", "cancelled", "timeout"):
                raise HTTPException(409, "当前对话没有待回答的问题")
            conv.updated, conv.status = now, "pending"
        db.add(Job(id=rid, conversation_id=cid, request_key=request_key, fingerprint=fingerprint,
                   kind=kind, question=question, deadline=now + config.RUN_TIMEOUT))
        return rid, True


def _pair(db, rid, owner=None, lock=False):
    q = sa.select(Run, Job).join(Job, Job.id == Run.id).where(Run.id == rid)
    if owner is not None:
        q = q.where(Run.owner == owner)
    return db.execute(q.with_for_update() if lock else q).first()


def _add(db, job, kind, payload):
    job.sequence += 1
    db.add(RunEvent(run_id=job.id, sequence=job.sequence, kind=kind, payload=payload))


def _end(db, run, job, status, data=None, messages=None):
    now = time.time()
    if now >= job.deadline:
        status = "timeout"
    if run.conversation_id:
        conv = db.get(Conversation, run.conversation_id, with_for_update=True)
        if status == "succeeded" and messages is not None:
            if session_status(messages) != "ready":
                raise ValueError("Missing final answer")
            _store(db, conv.id, messages, run.owner, conv.created, now, conv)
        else:
            conv.status = "ready" if status == "succeeded" else status
            conv.updated = now
    run.status, run.finished, job.question = status, now, None
    if status == "succeeded":
        _add(db, job, "done", data)
    else:
        error = {"timeout": "分析超时，请重试", "cancelled": "分析已取消",
                 "failed": "分析未完成，请重试"}[status]
        if status == "failed" and data and data.get("budget"):
            error = "本次分析已达到模型预算，请缩小问题范围"
        _add(db, job, "error", {"status": status, "message": error})


def claim(rid):
    with transaction() as db:
        pair = _pair(db, rid, lock=True)
        if not pair or pair.Run.status != "queued":
            return None
        run, job = pair
        if job.deadline <= time.time():
            _end(db, run, job, "timeout")
            return None
        job.heartbeat = time.time()
        run.status = "running"
        _add(db, job, "running", {"run_id": rid})
        return run, job


def record(rid, event=None, *, status=None, data=None, messages=None):
    """Fence off late outputs from cancelled, expired or superseded workers."""
    with transaction() as db:
        pair = _pair(db, rid, lock=True)
        if not pair or pair.Run.status != "running":
            return False
        run, job = pair
        if status or time.time() >= job.deadline:
            _end(db, run, job, status or "timeout", data, messages)
            return False
        job.heartbeat = time.time()
        if event:
            _add(db, job, event["event"], event["data"])
        return True


def cancel(owner, rid):
    with transaction() as db:
        pair = _pair(db, rid, owner, lock=True)
        if not pair:
            raise HTTPException(404, "任务不存在")
        if pair.Run.status in config.ACTIVE:
            _end(db, *pair, "cancelled")
        return pair.Run.status


def sweep(include_queue=True):
    """Reconcile queued jobs and fail abandoned work without repeating paid requests."""
    with transaction() as db:
        now = time.time()
        # Abandoned phase-one requests had no job or heartbeat.
        db.execute(sa.update(Run).where(
            Run.status == "running", Run.started < now - config.RUN_TIMEOUT,
            ~sa.exists().where(Job.id == Run.id)
        ).values(status="failed", finished=now).execution_options(synchronize_session=False))
        stmt = sa.select(Run, Job).join(Job, Job.id == Run.id).where(
            Run.status.in_(config.ACTIVE),
            sa.or_(sa.and_(include_queue, Run.status == "queued"), Job.deadline <= now, Job.heartbeat < now - config.LEASE_SECONDS)
        ).order_by(Run.started).with_for_update(skip_locked=True)
        queued = {}
        for run, job in db.execute(stmt):
            if job.deadline <= now:
                _end(db, run, job, "timeout")
            elif run.status == "running":
                _end(db, run, job, "failed")
            else:
                queued[run.id] = run.started
        return queued


def _usage(db, *conditions):
    row = db.execute(sa.select(
        sa.func.count(), sa.func.count(ModelCall.estimated_cny),
        sa.func.sum(ModelCall.input_tokens), sa.func.sum(ModelCall.output_tokens),
        sa.func.sum(ModelCall.estimated_cny), sa.func.sum(CallBilling.cache_hit),
        sa.func.sum(CallBilling.cache_miss), sa.func.count(CallBilling.cache_hit)
    ).select_from(ModelCall).join(Run, Run.id == ModelCall.run_id)
        .outerjoin(CallBilling, CallBilling.call_id == ModelCall.id).where(*conditions)).one()
    totals = {"calls": row[0], "unreported": row[0]-row[1], "input_tokens": row[2] or 0,
              "output_tokens": row[3] or 0, "estimated_cny": float(row[4] or 0)}
    if row[7]:
        totals.update(cache_hit_tokens=row[5], cache_miss_tokens=row[6], cache_unknown_calls=row[0]-row[7])
    return totals


def usage(db, rid):
    return _usage(db, ModelCall.run_id == rid)


def daily_usage():
    start = datetime.now(CN).replace(hour=0, minute=0, second=0, microsecond=0)
    with session() as db:
        return {"date": str(start.date()), **_usage(db, ModelCall.created >= start.timestamp(),
                ModelCall.created < (start + timedelta(days=1)).timestamp())}


def owner_usage(owner, day=None):
    start = datetime.combine(day or datetime.now(CN).date(), datetime.min.time(), CN)
    with session() as db:
        return {"date": str(start.date()), "total": _usage(db, Run.owner == owner),
                "daily": _usage(db, Run.owner == owner, ModelCall.created >= start.timestamp(),
                                ModelCall.created < (start + timedelta(days=1)).timestamp())}


def describe(owner, rid):
    with session() as db:
        pair = _pair(db, rid, owner)
        if not pair:
            raise HTTPException(404, "任务不存在")
        run, job = pair
        result = {"run_id": rid, "conversation_id": run.conversation_id, "status": run.status,
                  "elapsed_seconds": max(0, (run.finished or time.time()) - run.started),
                  "submitted": run.started, "finished": run.finished, "usage": usage(db, rid)}
        if run.status not in config.ACTIVE:
            result["result"] = db.get(RunEvent, (rid, job.sequence)).payload
        return result


def events(owner, rid, after):
    with session() as db:
        pair = _pair(db, rid, owner)
        if not pair:
            raise HTTPException(404, "任务不存在")
        if after > pair.Job.sequence:
            raise HTTPException(400, "事件序号无效")
        items = db.scalars(sa.select(RunEvent).where(
            RunEvent.run_id == rid, RunEvent.sequence > after
        ).order_by(RunEvent.sequence).limit(100)).all()
        return items, pair.Run.status not in config.ACTIVE and after >= pair.Job.sequence
