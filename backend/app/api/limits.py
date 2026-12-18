"""Database-backed fixed windows, shared between API processes."""
import hashlib
import time
from uuid import uuid4

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql, sqlite

from backend.app.config import limit
from backend.app.db import Bucket, Conversation, Run, session


def consume(db, scope, identity, seconds, maximum):
    now = int(time.time())
    end = (now // seconds + 1) * seconds
    key = f"{scope}:{end}:" + hashlib.sha256(identity.encode()).hexdigest()
    insert = sqlite.insert if db.bind.dialect.name == "sqlite" else postgresql.insert
    stmt = insert(Bucket).values(key=key, count=1, expires=end)
    count = db.scalar(stmt.on_conflict_do_update(
        index_elements=[Bucket.key], set_={"count": Bucket.count + 1}
    ).returning(Bucket.count))
    if count > maximum:
        raise HTTPException(429, "请求过多或额度已用完", headers={"Retry-After": str(end-now)})
    if count == 1:
        db.execute(sa.delete(Bucket).where(Bucket.expires <= now))


def throttle(request, auth=False):
    ip = request.client.host if request.client else "unknown"
    with session() as db, db.begin():
        consume(db, "auth" if auth else "api", ip, 60,
                limit("AUTH_PER_MINUTE", 10) if auth else limit("API_PER_MINUTE", 120))


def reserve(owner, cid=None):
    with session() as db, db.begin():
        # Serialize admission for this owner even across processes.
        consume(db, "daily", owner, 86400, limit(
            "USER_DAILY_RUNS", 50) if owner.startswith("user:") else limit("GUEST_DAILY_RUNS", 5))
        now = time.time()
        active = sa.and_(Run.owner == owner, Run.status == "running")
        db.execute(sa.update(Run).where(active, Run.started < now - 960)
                   .values(status="timeout", finished=now))
        if cid is not None:
            conv = db.get(Conversation, cid, with_for_update=True)
            if not conv or conv.owner != owner:
                raise HTTPException(404, "对话不存在")
            if db.scalar(sa.select(Run.id).where(active, Run.conversation_id == cid)):
                raise HTTPException(409, "当前对话正在生成")
        if db.scalar(sa.select(sa.func.count()).select_from(Run).where(active)) >= limit("MAX_ACTIVE_RUNS", 2):
            raise HTTPException(429, "同时运行的任务过多")
        rid = uuid4().hex
        db.add(Run(id=rid, owner=owner, conversation_id=cid, status="running", started=now))
        return rid


def finish(rid, status):
    with session() as db, db.begin():
        if status != "succeeded":
            cid = db.scalar(sa.select(Run.conversation_id).where(Run.id == rid, Run.status == "running"))
            if cid:
                db.execute(sa.update(Conversation).where(
                    Conversation.id == cid, Conversation.status == "pending").values(status="failed"))
        db.execute(sa.update(Run).where(Run.id == rid, Run.status == "running")
                   .values(status=status, finished=time.time()))
