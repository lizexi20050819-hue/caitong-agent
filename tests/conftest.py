"""Shared pytest fixtures."""

from __future__ import annotations

import pytest

from backend.app.services import observability, session_store
from backend.app.services.fetchers import cache


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    """Isolated SQLite DB for each test."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr("backend.app.config.REDIS_URL", "")
    db = tmp_path / "test_sessions.db"
    monkeypatch.setenv("SESSION_DB_PATH", str(db))
    session_store.init_db()
    yield db


@pytest.fixture(autouse=True)
def _reset_resilience_layer():
    """The TTL cache and circuit breakers are process-global — leaking them
    between tests would make results order-dependent."""
    cache.reset_all()
    cache.clear_breakers()
    observability.reset()
    yield
    cache.reset_all()
    cache.clear_breakers()
    observability.reset()
