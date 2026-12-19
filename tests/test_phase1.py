import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.app.api.limits import finish, reserve
from backend.app.db import Login, Run, User, session
from backend.app.main import app
from backend.app.services import agent, session_store as store
from scripts.migrate_sessions import migrate

credentials = {"username": "Test_user", "password": "test-secret-42"}


def begin(client):
    return client.post("/api/chat/begin", json={"message": "分析茅台"}).json()["conversation_id"]


def test_transfer_logout_and_isolation():
    c, other = TestClient(app), TestClient(app)
    cid = begin(c)
    path = "/api/chat/" + cid
    guest = c.cookies["visitor_id"]
    assert c.post("/api/auth/register", json=credentials).status_code == 201
    assert c.get("/api/auth/me").json() == {"username": "test_user"}
    assert "visitor_id" not in c.cookies
    token = c.cookies["session"]
    with session() as db:
        assert db.scalar(sa.select(Login.digest)) != token
        assert db.scalar(sa.select(User.password_hash)).startswith("$argon2id")
    other.cookies.set("visitor_id", guest)
    assert other.get(path).status_code == 404
    assert other.post(path + "/stream").status_code == 404
    assert other.delete(path).json()["deleted"] is False
    assert c.get(path).status_code == 200
    c.post("/api/auth/logout")
    other.cookies.set("session", token)
    assert other.get(path).status_code == 404
    assert c.get(path).status_code == 404
    assert c.post("/api/auth/login", json=dict(credentials, password="incorrect!!")).status_code == 401
    new_id = begin(c)
    assert c.post("/api/auth/login", json=credentials).status_code == 200
    assert {cid, new_id} == {x["conversation_id"] for x in c.get("/api/chat/list").json()["conversations"]}


def test_validation_and_origin():
    c = TestClient(app)
    for text in (" ", "a"*4001):
        assert c.post("/api/chat/begin", json={"message": text}).status_code == 422
    r = c.post("/api/auth/register", json=dict(credentials, password="bad-secret"[:9]))
    assert r.status_code == 422 and "bad-secre" not in r.text
    assert c.post("/api/auth/logout", headers={"Origin": "https://other.example"}).status_code == 403
    assert c.get("/ready").status_code == 200


def test_limits(monkeypatch):
    c = TestClient(app)
    monkeypatch.setenv("GUEST_DAILY_RUNS", "1")
    assert c.post("/api/chat/start", json={"message": "讲个笑话"}).status_code == 200
    assert c.post("/api/analyze", json={"message": "讲个笑话"}).status_code == 429
    monkeypatch.setenv("API_PER_MINUTE", "2")
    assert c.post("/api/chat/begin", json={"message": "test"}).status_code == 429
    monkeypatch.setenv("AUTH_PER_MINUTE", "1")
    assert c.post("/api/auth/login", json=credentials).status_code == 401
    assert c.post("/api/auth/login", json=credentials).status_code == 429


def test_concurrent_admission():
    store.save_session("abc", [], "visitor")
    def attempt(_):
        try:
            return reserve("visitor", "abc")
        except HTTPException as exc:
            return exc.status_code
    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(attempt, range(4)))
    assert outcomes.count(409) == 3
    assert not store.delete_session("abc", "visitor")
    finish(next(x for x in outcomes if x != 409), "failed")
    assert store.delete_session("abc", "visitor")


@pytest.mark.parametrize("mode", ["ok", "broken", "eof", "length"])
def test_stream(monkeypatch, mode):
    async def draft(*args, **kwargs):
        return {"choices": [{"message": {"content": "草稿"}}]}

    async def chunks(messages, **kwargs):
        assert messages[-2]["content"] == "草稿"
        yield {"choices": [{"delta": {"content": "结论"}}]}
        if mode == "broken":
            raise ValueError("secret-key")
        if mode != "eof":
            yield {"choices": [{"finish_reason": "length" if mode == "length" else "stop"}]}
        yield {"choices": [], "usage": {"completion_tokens": 1}}

    monkeypatch.setattr(agent, "_needs_plan", lambda _: False)
    monkeypatch.setattr(agent, "_call_llm_async", draft)
    monkeypatch.setattr(agent, "async_stream_llm", chunks)
    c = TestClient(app)
    path = "/api/chat/" + begin(c)
    r = c.post(path + "/stream")
    success = mode == "ok"
    assert ("event: done" in r.text) == success
    assert ("event: error" in r.text) != success
    assert "secret-key" not in r.text
    with session() as db:
        assert db.get(Run, r.headers["x-run-id"]).status == ("succeeded" if success else "failed")
    assert c.get(path).json()["status"] == ("ready" if success else "failed")
    assert len(c.get(path).json()["messages"]) == (2 if success else 1)


def test_repeatable_legacy_import_and_atomic_failure(tmp_path):
    path = tmp_path / "old.db"
    messages = [{"role": "user", "content": "hello"}, {"role": "tool", "content": "{}"}]
    with sqlite3.connect(path) as conn:
        conn.execute("create table chat_sessions(conversation_id, messages_json, visitor_id, created_at, updated_at)")
        conn.execute("insert into chat_sessions values('old', ?, 'visitor', 1, 2)", (json.dumps(messages),))
        conn.execute("insert into chat_sessions values('bad', 'invalid', 'visitor', 1, 2)")
    with pytest.raises(ValueError):
        migrate(path)
    assert store.load_session("old", "visitor") is None
    with sqlite3.connect(path) as conn:
        conn.execute("delete from chat_sessions where conversation_id='bad'")
    assert migrate(path) == 1
    assert store.load_session("old", "visitor") == messages
    assert store.load_session("old", "other") is None
    store.delete_session("old", "visitor")
    assert migrate(path) == 0
    assert store.load_session("old", "visitor") is None


def test_guest_ip_limit_survives_new_cookies(monkeypatch):
    monkeypatch.setenv("GUEST_IP_DAILY_RUNS", "1")
    assert TestClient(app).post("/api/chat/start", json={"message": "讲个笑话"}).status_code == 200
    assert TestClient(app).post("/api/chat/start", json={"message": "讲个笑话"}).status_code == 429


def test_compaction_preserves_original_history(monkeypatch):
    async def compact(*args, **kwargs):
        return [{"role": "user", "content": "temporary summary"}], True

    async def respond(*args, **kwargs):
        return {"choices": [{"message": {"role": "assistant", "content": "回答"}}]}

    monkeypatch.setattr(agent, "_compact_context_async", compact)
    monkeypatch.setattr(agent, "_needs_plan", lambda _: False)
    monkeypatch.setattr(agent, "_call_llm_async", respond)
    c = TestClient(app)
    path = "/api/chat/" + begin(c)
    assert c.post(path + "/run").status_code == 200
    assert [m["content"] for m in c.get(path).json()["messages"]] == ["分析茅台", "回答"]


def test_stream_usage_and_missing_done(monkeypatch):
    import asyncio
    import httpx
    from backend.app.services import llm

    recorded = []
    monkeypatch.setattr(llm, "load_config", lambda: {"model": "test", "api_key": "dummy"})
    monkeypatch.setattr(llm.observability.METRICS, "record_llm_call",
                        lambda elapsed, p, c, ok, cost, cached: recorded.append((p, c, ok, cached)))

    async def call(end):
        payload = 'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":3}}\n' + end
        transport = httpx.MockTransport(lambda req: httpx.Response(200, text=payload))
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(llm, "get_async_http", lambda: client)
            return [chunk async for chunk in llm.async_stream_llm([])]

    asyncio.run(call("data: [DONE]\n"))
    with pytest.raises(RuntimeError):
        asyncio.run(call(""))
    assert recorded == [(5, 3, True, 0), (5, 3, False, 0)]
