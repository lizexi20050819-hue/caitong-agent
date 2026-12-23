"""SQLAlchemy persistence. Sync sessions run in FastAPI's worker pool."""
from functools import lru_cache
from threading import RLock

import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Session
from sqlalchemy.pool import NullPool

from backend.app.config import database_url


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id = sa.Column(sa.String(32), primary_key=True)
    username = sa.Column(sa.String(48), unique=True, nullable=False)
    password_hash = sa.Column(sa.Text, nullable=False)
    created = sa.Column(sa.Float, nullable=False)


class Login(Base):
    __tablename__ = "logins"
    digest = sa.Column(sa.String(64), primary_key=True)
    user_id = sa.Column(sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    expires = sa.Column(sa.Float, nullable=False)


class Conversation(Base):
    __tablename__ = "conversations"
    id = sa.Column(sa.String(128), primary_key=True)
    owner = sa.Column(sa.String(128), nullable=False)
    created = sa.Column(sa.Float, nullable=False)
    updated = sa.Column(sa.Float, nullable=False)
    preview = sa.Column(sa.String(50), nullable=False)
    status = sa.Column(sa.String(16), nullable=False)
    __table_args__ = (sa.Index("ix_history", "owner", "updated"),)


class Message(Base):
    __tablename__ = "messages"
    conversation_id = sa.Column(sa.ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True)
    position = sa.Column(sa.Integer, primary_key=True)
    payload = sa.Column(sa.JSON, nullable=False)


class Run(Base):
    __tablename__ = "agent_runs"
    id = sa.Column(sa.String(32), primary_key=True)
    owner = sa.Column(sa.String(128), nullable=False)
    conversation_id = sa.Column(sa.ForeignKey("conversations.id", ondelete="SET NULL"))
    status = sa.Column(sa.String(16), nullable=False)
    started = sa.Column(sa.Float, nullable=False)
    finished = sa.Column(sa.Float)
    __table_args__ = (sa.Index("uq_active_run", "conversation_id", unique=True,
                              sqlite_where=sa.text("status = 'running'"),
                              postgresql_where=sa.text("status = 'running'")),)


class Job(Base):
    """Durable queue entry. Redis only transports the opaque run id."""
    __tablename__ = "jobs"
    id = sa.Column(sa.ForeignKey("agent_runs.id", ondelete="CASCADE"), primary_key=True)
    conversation_id = sa.Column(sa.ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    request_key = sa.Column(sa.String(64), unique=True)
    fingerprint = sa.Column(sa.String(64), nullable=False)
    kind = sa.Column(sa.String(24), nullable=False)
    question = sa.Column(sa.Text)
    deadline = sa.Column(sa.Float, nullable=False, index=True)
    heartbeat = sa.Column(sa.Float)
    sequence = sa.Column(sa.Integer, nullable=False, default=0)


class RunEvent(Base):
    __tablename__ = "run_events"
    run_id = sa.Column(sa.ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    sequence = sa.Column(sa.Integer, primary_key=True)
    kind = sa.Column(sa.String(24), nullable=False)
    payload = sa.Column(sa.JSON, nullable=False)


class ModelCall(Base):
    __tablename__ = "llm_calls"
    id = sa.Column(sa.Integer, primary_key=True)
    run_id = sa.Column(sa.ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True, nullable=False)
    model = sa.Column(sa.String(160), nullable=False)
    operation = sa.Column(sa.String(32), nullable=False)
    created = sa.Column(sa.Float, nullable=False)
    duration_ms = sa.Column(sa.Integer, nullable=False)
    success = sa.Column(sa.Boolean, nullable=False)
    input_tokens = sa.Column(sa.Integer)
    output_tokens = sa.Column(sa.Integer)
    estimated_cny = sa.Column(sa.Numeric(18, 9))


class CallBilling(Base):
    __tablename__ = "llm_billing"
    call_id = sa.Column(sa.ForeignKey("llm_calls.id", ondelete="CASCADE"), primary_key=True)
    cache_hit = sa.Column(sa.Integer)
    cache_miss = sa.Column(sa.Integer)
    period = sa.Column(sa.String(16), nullable=False)


class Bucket(Base):
    __tablename__ = "usage_buckets"
    key = sa.Column(sa.String(160), primary_key=True)
    count = sa.Column(sa.Integer, nullable=False)
    expires = sa.Column(sa.Integer, nullable=False, index=True)


class LegacyImport(Base):
    __tablename__ = "legacy_imports"
    id = sa.Column(sa.String(128), primary_key=True)


@lru_cache(maxsize=16)
def make_engine(url):
    if not url.startswith("sqlite:"):
        return sa.create_engine(url, pool_pre_ping=True, hide_parameters=True)
    engine = sa.create_engine(url, poolclass=NullPool, hide_parameters=True,
                              connect_args={"timeout": 15})

    @sa.event.listens_for(engine, "connect")
    def configure(conn, _):
        conn.execute("PRAGMA foreign_keys=ON")
    return engine


_lock = RLock()


@lru_cache(maxsize=16)
def _prepare(url):
    engine = make_engine(url)
    if engine.dialect.name == "sqlite":
        Base.metadata.create_all(engine)
        if sa.inspect(engine).has_table("chat_sessions"):
            from backend.app.services.session_store import import_legacy
            with Session(engine) as db, db.begin():
                import_legacy(db, db.connection())
    return engine


def engine():
    with _lock:
        return _prepare(database_url())


def session():
    return Session(engine(), expire_on_commit=False)
