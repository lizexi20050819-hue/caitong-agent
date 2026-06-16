"""UZI Agent — A-share Analysis Agent.

支持两种模式：
  /api/analyze — 一次性完整分析
  /api/chat    — 多轮对话（有记忆）
"""

import os
import json
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from typing import Annotated

from fastapi import Depends

from backend.app.models import (
    AgentRequest,
    AgentResponse,
    BeginChatResponse,
    ChatHistoryResponse,
    ChatMessage,
    ChatRequest,
    ChatResponse,
)
from backend.app.services.agent import (
    analyze,
    begin_chat,
    continue_chat,
    continue_chat_stream,
    delete_chat,
    get_chat_history,
    list_chats,
    run_chat,
    run_chat_stream,
    start_chat,
)

app = FastAPI(
    title="财通Agent",
    description="A-share analysis agent with multi-turn conversation",
    version="2.3.0",
)

# CORS: 当 CORS_ORIGINS="*" 时，allow_credentials 必须为 False（W3C 规范）；
# 仅当配置了具体域名时才允许携带 Cookie（visitor_id）。
# 当前部署模式下前端通过 Nginx/Vite proxy 同源访问，CORS 实际不触发；
# 此配置为未来跨域部署预留。
_cors_origins_raw = os.getenv("CORS_ORIGINS", "*").strip()
if _cors_origins_raw == "*":
    _cors_origins = ["*"]
    _cors_credentials = False
else:
    _cors_origins = [o.strip() for o in _cors_origins_raw.split(",") if o.strip()]
    _cors_credentials = True

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_cors_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_visitor_id(request: Request, response: Response) -> str:
    """Cookie-based anonymous visitor identifier.

    Extracts `visitor_id` from the request cookie.  If missing, generates a
    new UUID4 and sets it as a persistent cookie so the same browser always
    sees its own conversation list.
    """
    visitor_id = request.cookies.get("visitor_id")
    if not visitor_id:
        visitor_id = str(uuid4())
        visitor_id = visitor_id.replace("-", "")
        response.set_cookie(
            key="visitor_id",
            value=visitor_id,
            max_age=365 * 24 * 60 * 60,   # 1 year
            httponly=True,
            samesite="lax",
        )
    return visitor_id


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/api/analyze", response_model=AgentResponse)
async def agent_analyze(request: AgentRequest) -> AgentResponse:
    """一次性分析 — 输入一句话，Agent 自己找代码、调工具、出报告。"""
    try:
        result = await analyze(request.message)
        return AgentResponse(
            response=result["conclusion"],
            tools_used=result["tools_used"],
            thinking=result["thinking"],
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/chat/begin", response_model=BeginChatResponse)
async def chat_begin(
    request: AgentRequest,
    visitor_id: Annotated[str, Depends(get_visitor_id)],
) -> BeginChatResponse:
    """创建新对话并立即落库，前端可立刻显示在历史侧栏。"""
    try:
        result = await begin_chat(request.message, visitor_id)
        if result.get("error"):
            raise HTTPException(status_code=400, detail=result["error"])
        return BeginChatResponse(**result)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/chat/{conv_id}/run", response_model=ChatResponse)
async def chat_run(
    conv_id: str,
    visitor_id: Annotated[str, Depends(get_visitor_id)],
) -> ChatResponse:
    """对 pending 会话执行 Agent 并返回最终回复。"""
    try:
        result = await run_chat(conv_id, visitor_id)
        if result.get("error"):
            raise HTTPException(status_code=400, detail=result["error"])
        return ChatResponse(
            response=result["response"],
            conversation_id=result["conversation_id"],
            tools_used=result.get("tools_used", []),
            thinking=result.get("thinking", []),
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/chat/start", response_model=ChatResponse)
async def chat_start(
    request: AgentRequest,
    visitor_id: Annotated[str, Depends(get_visitor_id)],
) -> ChatResponse:
    """开始新对话（单请求：创建 + 跑 Agent）。兼容 Streamlit。"""
    try:
        result = await start_chat(request.message, visitor_id)
        if result.get("error"):
            raise HTTPException(status_code=400, detail=result["error"])
        return ChatResponse(
            response=result["response"],
            conversation_id=result["conversation_id"],
            tools_used=result.get("tools_used", []),
            thinking=result.get("thinking", []),
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/chat/continue", response_model=ChatResponse)
async def chat_continue(
    request: ChatRequest,
    visitor_id: Annotated[str, Depends(get_visitor_id)],
) -> ChatResponse:
    """继续对话 — 传入 conversation_id 和追问内容，Agent 记得之前的所有上下文。"""
    try:
        result = await continue_chat(request.conversation_id, request.message, visitor_id)
        return ChatResponse(
            response=result["response"],
            conversation_id=request.conversation_id,
            tools_used=result.get("tools_used", []),
            thinking=result.get("thinking", []),
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/chat/list")
async def chat_list(
    visitor_id: Annotated[str, Depends(get_visitor_id)],
):
    """列出当前访客的所有活跃对话。"""
    return {"conversations": await list_chats(visitor_id)}


@app.get("/api/chat/{conv_id}", response_model=ChatHistoryResponse)
async def chat_get(
    conv_id: str,
    visitor_id: Annotated[str, Depends(get_visitor_id)],
) -> ChatHistoryResponse:
    """获取对话历史（供前端刷新/重启后恢复界面）。"""
    data = await get_chat_history(conv_id, visitor_id)
    if data is None:
        raise HTTPException(status_code=404, detail="对话不存在")
    return ChatHistoryResponse(
        conversation_id=data["conversation_id"],
        preview=data.get("preview", ""),
        status=data.get("status", "ready"),
        messages=[ChatMessage(**m) for m in data["messages"]],
    )


@app.post("/api/chat/{conv_id}/stream")
async def chat_stream(
    conv_id: str,
    visitor_id: Annotated[str, Depends(get_visitor_id)],
):
    """对 pending 会话执行 Agent，通过 SSE 流式返回进度和最终结论。"""
    async def event_generator():
        try:
            async for event in run_chat_stream(conv_id, visitor_id):
                evt = event.get("event", "message")
                data = event.get("data", {})
                yield f"event: {evt}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        except Exception as exc:
            yield f"event: error\ndata: {json.dumps({'message': str(exc)}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # disable nginx buffering
        },
    )


@app.post("/api/chat/stream/continue")
async def chat_stream_continue(
    request: ChatRequest,
    visitor_id: Annotated[str, Depends(get_visitor_id)],
):
    """继续对话（流式）— 传入 conversation_id 和追问内容，SSE 实时返回。"""
    async def event_generator():
        try:
            async for event in continue_chat_stream(
                request.conversation_id, request.message, visitor_id
            ):
                evt = event.get("event", "message")
                data = event.get("data", {})
                yield f"event: {evt}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        except Exception as exc:
            yield f"event: error\ndata: {json.dumps({'message': str(exc)}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.delete("/api/chat/{conv_id}")
async def chat_delete(
    conv_id: str,
    visitor_id: Annotated[str, Depends(get_visitor_id)],
):
    """删除指定对话（仅限当前访客拥有的对话）。"""
    ok = await delete_chat(conv_id, visitor_id)
    return {"deleted": ok, "conversation_id": conv_id}
