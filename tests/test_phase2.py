import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from backend.app import worker
from backend.app.db import Job, session
from backend.app.main import app
from backend.app.services import job_store as store, llm
from backend.app.services.run_context import RunContext, current_run


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(worker, "dispatch", AsyncMock())
    return TestClient(app)


def create(client):
    res = client.post("/api/runs", json={"message": "讲个笑话"})
    assert res.status_code == 202
    return res.json()["run_id"], res.json()["conversation_id"]


def test_concurrent_replay(monkeypatch):
    monkeypatch.setenv("GUEST_DAILY_RUNS", "1")
    with ThreadPoolExecutor(6) as pool:
        attempts = list(pool.map(lambda _: store.submit("guest", None, "问题", "stream", "abc", "ip"), range(6)))
    assert len({rid for rid, _ in attempts}) == 1
    assert sum(created for _, created in attempts) == 1


def test_resume_uses_original_start_time(client):
    rid, cid = create(client)
    from backend.app.db import Run
    with session() as db, db.begin():
        db.get(Run, rid).started -= 26
    for path in ("/api/chat/" + cid, "/api/runs/" + rid):
        assert client.get(path).json()["elapsed_seconds"] >= 26
    client.post("/api/runs/" + rid + "/cancel")
    assert client.get("/api/chat/" + cid).json()["elapsed_seconds"] is None


def test_cancel_queued_and_isolation(client):
    rid, cid = create(client)
    path = "/api/runs/" + rid
    other = TestClient(app)
    assert other.post(path + "/cancel").status_code == 404
    assert other.get(path).status_code == other.get(path + "/events").status_code == 404
    assert client.get("/api/chat/" + cid).json()["active_run_id"] == rid
    assert client.post("/api/runs", json={"conversation_id": cid}).status_code == 409
    assert not client.delete("/api/chat/" + cid).json()["deleted"]
    assert client.post(path + "/cancel").json()["status"] == "cancelled"
    assert store.claim(rid) is None
    assert client.delete("/api/chat/" + cid).json()["deleted"]
    assert client.get(path).status_code == 404


def test_late_result_and_resume(client):
    rid, cid = create(client)
    path = "/api/runs/" + rid
    assert store.claim(rid) and not store.claim(rid)
    assert store.record(rid, {"event": "delta", "data": {"text": "partial"}})
    client.post(path + "/cancel")
    assert not store.record(rid, status="succeeded", data={"response": "late"})
    assert client.get(path + "/events?after=4").status_code == 400
    tail = client.get(path + "/events", headers={"Last-Event-ID": "2"}).text
    assert tail.startswith("id: 3\nevent: error") and "cancelled" in tail
    assert not client.get(path + "/events?after=3").text
    assert len(client.get("/api/chat/" + cid).json()["messages"]) == 1


@pytest.mark.parametrize("field,status", [("heartbeat", "failed"), ("deadline", "timeout")])
def test_recovery(client, field, status):
    rid, _ = create(client)
    assert rid in store.sweep()
    if field == "heartbeat":
        store.claim(rid)
    with session() as db, db.begin():
        setattr(db.get(Job, rid), field, 1)
    assert not store.sweep(include_queue=False)
    assert client.get("/api/runs/" + rid).json()["status"] == status


def test_followup_once(client):
    rid, cid = create(client)
    asyncio.run(worker.execute(rid))
    headers = {"Idempotency-Key": "retry"}
    body = {"conversation_id": cid, "message": "再讲个笑话"}
    for _ in range(2):
        r = client.post("/api/runs", json=body, headers=headers)
        assert r.status_code == 202
    assert worker.dispatch.await_count == 2
    body["message"] = "其他问题"
    assert client.post("/api/runs", json=body, headers=headers).status_code == 409
    asyncio.run(worker.execute(r.json()["run_id"]))
    assert len(client.get("/api/chat/" + cid).json()["messages"]) == 4


def test_usage(client, monkeypatch):
    monkeypatch.setenv("LLM_PRICE_INPUT_PER_M", "2")
    monkeypatch.setenv("LLM_PRICE_OUTPUT_PER_M", "8")
    rid, cid = create(client)
    token = current_run.set(RunContext(rid, cid, "guest"))
    try:
        for payload in [{}, {"usage": {"prompt_tokens": 5, "completion_tokens": 2}}]:
            llm._account("test", "stream", time.perf_counter(), payload, True)
    finally:
        current_run.reset(token)
    usage = client.get("/api/runs/" + rid).json()["usage"]
    assert usage == dict(calls=2, unreported=1, input_tokens=5, output_tokens=2, estimated_cny=0.000026)
