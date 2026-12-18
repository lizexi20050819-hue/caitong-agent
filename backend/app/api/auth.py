import hashlib
import re
import secrets
import time
from uuid import uuid4

import sqlalchemy as sa
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, SecretStr

from backend.app import config
from backend.app.api.limits import consume, throttle
from backend.app.db import Conversation, Login, Run, User, session

router = APIRouter(prefix="/api/auth", tags=["accounts"])
hasher = PasswordHasher()
dummy_hash = hasher.hash(secrets.token_hex(24))


class Credentials(BaseModel):
    username: str = Field(pattern=r"^[a-zA-Z0-9_]{3,32}$")
    password: SecretStr = Field(min_length=10, max_length=128)


def digest(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def visitor(request):
    value = request.cookies.get("visitor_id", "")
    return value if re.fullmatch("[0-9a-f]{32}", value) else None


def current(db, request):
    token = request.cookies.get("session")
    if token:
        return db.scalar(sa.select(User).join(Login).where(
            Login.digest == digest(token), Login.expires > time.time()))
    return None


def get_visitor_id(request: Request, response: Response):
    if request.method != "GET":
        throttle(request)
    if request.cookies.get("session"):
        with session() as db:
            user = current(db, request)
            if user:
                return "user:" + user.id
    if request.method == "POST" and request.url.path != "/api/chat/begin":
        ip = request.client.host if request.client else "unknown"
        with session() as db, db.begin():
            consume(db, "guest_ip", ip, 86400, config.limit("GUEST_IP_DAILY_RUNS", 30))
    guest = visitor(request)
    if not guest:
        guest = uuid4().hex
        response.set_cookie("visitor_id", guest, max_age=365*86400, httponly=True,
                            secure=config.SECURE, samesite="lax")
    return guest


def sign_in(credentials, request, response, create):
    throttle(request, auth=True)
    name = credentials.username.lower()
    password = credentials.password.get_secret_value()
    token = secrets.token_urlsafe(32)
    with session() as db, db.begin():
        if create:
            user = User(id=uuid4().hex, username=name, password_hash=hasher.hash(password),
                        created=time.time())
            db.add(user)
            try:
                db.flush()
            except sa.exc.IntegrityError:
                raise HTTPException(409, "用户名已被使用") from None
        else:
            user = db.scalar(sa.select(User).where(User.username == name))
            try:
                hasher.verify(user.password_hash if user else dummy_hash, password)
            except VerifyMismatchError:
                raise HTTPException(401, "用户名或密码错误") from None
            if not user:
                raise HTTPException(401, "用户名或密码错误")
        guest = visitor(request)
        if guest:
            owner = "user:" + user.id
            if db.scalar(sa.select(Run.id).where(Run.owner == guest, Run.status == "running",
                                                 Run.started > time.time()-960)):
                raise HTTPException(409, "请等待当前分析结束后再登录")
            db.execute(sa.update(Conversation).where(Conversation.owner == guest).values(owner=owner))
            db.execute(sa.update(Run).where(Run.owner == guest).values(owner=owner))
        old = digest(request.cookies.get("session", ""))
        db.execute(sa.delete(Login).where(sa.or_(Login.digest == old, Login.expires <= time.time())))
        db.add(Login(digest=digest(token), user_id=user.id, expires=time.time()+config.SESSION_SECONDS))
    response.delete_cookie("visitor_id")
    response.set_cookie("session", token, max_age=config.SESSION_SECONDS,
                        httponly=True, secure=config.SECURE, samesite="lax")
    return {"username": name}


@router.post("/register", status_code=201)
def register(credentials: Credentials, request: Request, response: Response):
    return sign_in(credentials, request, response, True)


@router.post("/login")
def login(credentials: Credentials, request: Request, response: Response):
    return sign_in(credentials, request, response, False)


@router.get("/me")
def me(request: Request):
    with session() as db:
        user = current(db, request)
        return {"username": user.username if user else None}


@router.post("/logout")
def logout(request: Request, response: Response):
    with session() as db, db.begin():
        db.execute(sa.delete(Login).where(Login.digest == digest(request.cookies.get("session", ""))))
    response.delete_cookie("session")
    return {"username": None}
