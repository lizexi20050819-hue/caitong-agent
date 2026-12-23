import asyncio
from datetime import date
import json
import time
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.app import worker
from backend.app.api.auth import get_visitor_id
from backend.app.models import (AgentRequest, AgentResponse, BeginChatResponse,
                                ChatHistoryResponse, ChatRequest, ChatResponse)
from backend.app.services import agent, job_store as store

router = APIRouter(prefix="/api", tags=["analysis"])
Owner = Annotated[str, Depends(get_visitor_id)]


class RunRequest(BaseModel):
    conversation_id: str | None = Field(None, min_length=1, max_length=128)
    message: str | None = Field(None, min_length=1, max_length=4000, pattern=r"\S")


async def submit(request, owner, cid, message, kind):
    key = request.headers.get("Idempotency-Key")
    if key is not None and (not key.strip() or len(key) > 128):
        raise HTTPException(400, "请求编号无效")
    ip = request.client.host if request.client else "unknown"
    rid, created = await asyncio.to_thread(store.submit, owner, cid, message, kind, key, ip)
    if created:
        await worker.dispatch(rid)
    return rid


async def wait_result(owner, rid):
    cursor = 0
    while True:
        rows, _ = await asyncio.to_thread(store.events, owner, rid, cursor)
        for row in rows:
            cursor = row.sequence
            if row.kind == "done":
                return row.payload
            if row.kind == "error":
                code = {"timeout": 504, "cancelled": 409}.get(row.payload["status"], 502)
                raise HTTPException(code, row.payload["message"])
        await asyncio.sleep(0.15)


@router.post("/runs", status_code=202)
async def create_run(request: Request, body: RunRequest, owner: Owner):
    if not body.message and not body.conversation_id:
        raise HTTPException(422, "请提供提问或待回复的对话")
    rid = await submit(request, owner, body.conversation_id, body.message, "stream")
    return await asyncio.to_thread(store.describe, owner, rid)


@router.get("/usage")
def usage(owner: Owner, day: date | None = None):
    return store.owner_usage(owner, day)


@router.get("/runs/{rid}")
def get_run(rid: str, owner: Owner):
    return store.describe(owner, rid)


@router.post("/runs/{rid}/cancel")
def cancel_run(rid: str, owner: Owner):
    return {"run_id": rid, "status": store.cancel(owner, rid)}


async def stream(owner, rid, after=0):
    first = await asyncio.to_thread(store.events, owner, rid, after)

    async def generate():
        items, ended = first
        cursor = after
        last = time.monotonic()
        while True:
            for item in items:
                cursor = item.sequence
                payload = json.dumps(item.payload, ensure_ascii=False)
                yield f"id: {cursor}\nevent: {item.kind}\ndata: {payload}\n\n"
                if item.kind in ("done", "error"):
                    return
            if ended:
                return
            if time.monotonic() - last > 12:
                yield ": keepalive\n\n"
                last = time.monotonic()
            if len(items) < 100:
                await asyncio.sleep(0.2)
            try:
                items, ended = await asyncio.to_thread(store.events, owner, rid, cursor)
            except HTTPException:
                return

    return StreamingResponse(generate(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no",
                                      "X-Run-ID": rid})


@router.get("/runs/{rid}/events")
async def resume(rid: str, owner: Owner, after: int = Query(0, ge=0),
                 last_event_id: int = Header(0, ge=0)):
    return await stream(owner, rid, max(after, last_event_id))


@router.post("/analyze", response_model=AgentResponse)
async def analyze(request: Request, body: AgentRequest, owner: Owner):
    rid = await submit(request, owner, None, body.message, "analyze")
    return await wait_result(owner, rid)


@router.post("/chat/begin", response_model=BeginChatResponse)
async def begin(body: AgentRequest, owner: Owner):
    return await agent.begin_chat(body.message, owner)


@router.post("/chat/{conv_id}/run", response_model=ChatResponse)
async def run(request: Request, conv_id: str, owner: Owner):
    rid = await submit(request, owner, conv_id, None, "chat")
    return await wait_result(owner, rid)


@router.post("/chat/start", response_model=ChatResponse)
async def start(request: Request, body: AgentRequest, owner: Owner):
    rid = await submit(request, owner, None, body.message, "chat")
    return await wait_result(owner, rid)


@router.post("/chat/continue", response_model=ChatResponse)
async def followup(request: Request, body: ChatRequest, owner: Owner):
    rid = await submit(request, owner, body.conversation_id, body.message, "chat")
    return await wait_result(owner, rid)


@router.get("/chat/list")
async def history(owner: Owner):
    return {"conversations": await agent.list_chats(owner)}


@router.get("/chat/{conv_id}", response_model=ChatHistoryResponse)
async def get_chat(conv_id: str, owner: Owner):
    data = await agent.get_chat_history(conv_id, owner)
    if not data:
        raise HTTPException(404, "对话不存在")
    return data


@router.delete("/chat/{conv_id}")
async def delete(conv_id: str, owner: Owner):
    return {"deleted": await agent.delete_chat(conv_id, owner), "conversation_id": conv_id}


@router.post("/chat/{conv_id}/stream")
async def run_stream(request: Request, conv_id: str, owner: Owner):
    rid = await submit(request, owner, conv_id, None, "stream")
    return await stream(owner, rid)


@router.post("/chat/stream/continue")
async def followup_stream(request: Request, body: ChatRequest, owner: Owner):
    rid = await submit(request, owner, body.conversation_id, body.message, "stream")
    return await stream(owner, rid)
