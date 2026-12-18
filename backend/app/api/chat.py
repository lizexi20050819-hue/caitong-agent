import asyncio
import json
import logging
from typing import Annotated

import anyio
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from backend.app.api.auth import get_visitor_id
from backend.app.api.limits import finish, reserve
from backend.app.models import (AgentRequest, AgentResponse, BeginChatResponse,
                                ChatHistoryResponse, ChatRequest, ChatResponse)
from backend.app.services import agent

router = APIRouter(prefix="/api", tags=["analysis"])
Owner = Annotated[str, Depends(get_visitor_id)]
logger = logging.getLogger(__name__)


async def execute(owner, cid, operation, *args):
    rid = await asyncio.to_thread(reserve, owner, cid)
    status = "failed"
    try:
        async with asyncio.timeout(900):
            result = await operation(*args)
            if result.get("error"):
                raise HTTPException(400, result["error"])
            status = "succeeded"
            return result
    except TimeoutError:
        status = "timeout"
        raise HTTPException(504, "分析超时") from None
    finally:
        with anyio.CancelScope(shield=True):
            await asyncio.to_thread(finish, rid, status)


@router.post("/analyze", response_model=AgentResponse)
async def analyze(body: AgentRequest, owner: Owner):
    result = await execute(owner, None, agent.analyze, body.message)
    return {**result, "response": result["conclusion"]}


@router.post("/chat/begin", response_model=BeginChatResponse)
async def begin(body: AgentRequest, owner: Owner):
    return await agent.begin_chat(body.message, owner)


@router.post("/chat/{conv_id}/run", response_model=ChatResponse)
async def run(conv_id: str, owner: Owner):
    return await execute(owner, conv_id, agent.run_chat, conv_id, owner)


@router.post("/chat/start", response_model=ChatResponse)
async def start(body: AgentRequest, owner: Owner):
    begun = await begin(body, owner)
    return await run(begun["conversation_id"], owner)


@router.post("/chat/continue", response_model=ChatResponse)
async def followup(body: ChatRequest, owner: Owner):
    cid = body.conversation_id
    return await execute(owner, cid, agent.continue_chat, cid, body.message, owner)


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


def encode(event, data):
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def stream(owner, cid, events):
    rid = await asyncio.to_thread(reserve, owner, cid)

    async def generate():
        status = "failed"
        try:
            async with asyncio.timeout(900):
                async for event in events:
                    kind = event["event"]
                    if kind in ("error", "done"):
                        status = "succeeded" if kind == "done" else "failed"
                        terminal = encode(kind, event["data"])
                        break
                    yield encode(kind, event["data"])
                else:
                    raise ValueError("Missing terminal event")
        except TimeoutError:
            status = "timeout"
            terminal = encode("error", {"message": "分析超时，请重试"})
        except Exception:
            logger.exception("Analysis failed, run %s", rid)
            terminal = encode("error", {"message": "分析未完成，请重试"})
        finally:
            with anyio.CancelScope(shield=True):
                await asyncio.to_thread(finish, rid, status)
        yield terminal

    return StreamingResponse(generate(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no",
                                      "X-Run-ID": rid})


@router.post("/chat/{conv_id}/stream")
async def run_stream(conv_id: str, owner: Owner):
    return await stream(owner, conv_id, agent.run_chat_stream(conv_id, owner))


@router.post("/chat/stream/continue")
async def followup_stream(body: ChatRequest, owner: Owner):
    cid = body.conversation_id
    return await stream(owner, cid, agent.continue_chat_stream(cid, body.message, owner))
