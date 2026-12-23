"""Two-tier cache for public market feeds only. Capture original retrieval times per tool."""
import hashlib
from concurrent.futures import Future
from copy import deepcopy
import json
import threading
import time
from contextlib import ExitStack
from contextvars import ContextVar
from datetime import timedelta, timezone
from functools import lru_cache

from redis import Redis, RedisError

from backend.app import config

CN = timezone(timedelta(hours=8))
sources = ContextVar("sources", default=None)
_guard = threading.Lock()
_pending = {}


@lru_cache(maxsize=2)
def client(url):
    return Redis.from_url(url, socket_timeout=1, socket_connect_timeout=1)


def _observe(host, record, state, details):
    trace = sources.get()
    if trace is not None:
        trace.append({**(record or {}).get("meta", {}), **details, "host": host, "fetched": record["at"] if record else None, "state": state})
    return record["value"] if record else None


def _valid(data):
    if not data or not isinstance(data, (dict, list)):
        return False
    return isinstance(data, list) or (
        data.get("success") is not False and data.get("Success") is not False
        and data.get("ErrCode", 0) in (0, "0")
        and ("result" not in data or isinstance(data["result"], dict) and data["result"].get("data"))
        and ("msg" not in data or data.get("code", 0) in (0, "0")) and data.get("data", True) not in (None, {}, [])
        and data.get("rc", 0) in (0, "0") and not data.get("error")
    )


def _release(lock):
    try:
        lock.release()
    except RedisError:
        pass


def fetch(key, host, ttl, loader, details=None):
    """Coalesce equivalent reads. Never extend freshness on an L2 hit."""
    from backend.app.services.fetchers.cache import CACHE

    details = details if details is not None else {}
    digest = hashlib.sha256(repr(key).encode()).hexdigest()
    name = "caitong:feed:v4:" + digest

    if ttl <= 0:
        value = loader()
        return _observe(host, {"value": value, "at": time.time()} if _valid(value) else None,
                        "live" if _valid(value) else "missing", details)
    # Share the outcome of this attempt, including failures, only with overlapping callers.
    with _guard:
        future = _pending.get(name)
        leader = future is None
        if leader:
            future = _pending[name] = Future()
    if not leader:
        record, state, metadata = future.result(timeout=45)
        return _observe(host, deepcopy(record), state, {**metadata, "coalesced": True})
    try:
        record, state = _read(name, ttl, loader, details, CACHE)
        future.set_result((deepcopy(record), state, details.copy()))
        return _observe(host, record, state, details)
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with _guard:
            del _pending[name]


def _read(name, ttl, loader, details, cache):
    grace = min(ttl, 3600)
    with ExitStack() as stack:
        hit, record = cache.get(name)
        stale = lock = redis = None
        if hit:
            age = time.time() - record["at"]
            if 0 <= age < ttl:
                return record, "memory"
            if ttl <= age < ttl + grace:
                stale = record
        if config.REDIS_URL:
            try:
                redis = client(config.REDIS_URL)
                # Read again after acquiring the lease to avoid racing the previous producer.
                for attempt in range(2):
                    raw = redis.get(name)
                    if raw:
                        record = json.loads(raw)
                        if not _valid(record["value"]):
                            raise ValueError("invalid cached payload")
                        remaining = ttl - (time.time() - record["at"])
                        if 0 < remaining <= ttl:
                            cache.set(name, record, remaining + grace)
                            return record, "redis"
                        if -min(ttl, 3600) < remaining <= 0:
                            stale = record
                    if attempt:
                        break
                    lease = redis.lock(name + ":lock", timeout=45, blocking_timeout=min(8, ttl))
                    if lease.acquire():
                        lock = lease
                        stack.callback(_release, lock)
                        continue
                    details["reason"] = "共享缓存刷新等待超时"
                    return None, "missing"
            except (RedisError, ValueError, TypeError, KeyError):
                details["cache_error"] = "Redis 不可用，直连上游"
                redis = None
        data = loader()
        if not _valid(data):
            if stale and time.time() - stale["at"] < ttl + grace:
                return stale, "stale"
            details.setdefault("reason", "空数据或业务状态异常")
            return None, "missing"
        record = {"value": data, "at": time.time(),
                  "meta": {k: v for k, v in details.items() if k != "cache_error"}}
        cache.set(name, record, ttl + grace)
        if redis and lock:
            try:
                redis.set(name, json.dumps(record, allow_nan=False), ex=max(1, int(ttl + min(ttl, 3600))))
            except (RedisError, ValueError, TypeError):
                details["cache_error"] = "共享缓存写入失败"
        return record, "live"
