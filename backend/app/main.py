import logging
import secrets

import sqlalchemy as sa
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from backend.app import config
from backend.app.api import auth, chat
from backend.app.api.auth import get_visitor_id  # backwards-compatible dependency override
from backend.app.db import Conversation, session
from backend.app.services import observability
from backend.app.services.fetchers.cache import breaker_stats, cache_stats

app = FastAPI(title="财通Agent", version="3.0.0")
app.add_middleware(CORSMiddleware, allow_origins=config.ORIGINS,
                   allow_credentials="*" not in config.ORIGINS,
                   allow_methods=["GET", "POST", "DELETE"], allow_headers=["Content-Type", "Authorization"])
app.include_router(auth.router)
app.include_router(chat.router)


@app.middleware("http")
async def protect(request, call_next):
    if request.method in ("POST", "DELETE"):
        origin = request.headers.get("origin")
        if origin and origin not in config.ORIGINS and origin != str(request.base_url).rstrip("/"):
            return JSONResponse({"detail": "请求来源不受信任"}, 403)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(RequestValidationError)
async def invalid(request, exc):
    return JSONResponse({"detail": "请求参数不符合要求"}, 422)


@app.exception_handler(Exception)
async def unexpected(request, exc):
    logging.getLogger(__name__).exception("Request failed")
    return JSONResponse({"detail": "服务暂时不可用，请稍后重试"}, 500)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready():
    try:
        with session() as db:
            db.execute(sa.select(Conversation.id).limit(1))
    except sa.exc.SQLAlchemyError:
        raise HTTPException(503, "数据库未就绪") from None
    return {"status": "ok"}


@app.get("/api/metrics")
def metrics(request: Request):
    if not config.METRICS_TOKEN or not secrets.compare_digest(
            request.headers.get("authorization", "").encode(), f"Bearer {config.METRICS_TOKEN}".encode()):
        raise HTTPException(403, "无访问权限")
    return {"agent": observability.snapshot(), "cache": cache_stats(), "circuit_breakers": breaker_stats()}
