"""Two-tier cache for public market feeds only. Capture original retrieval times per tool."""
import hashlib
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
_locks = [threading.Lock() for _ in range(128)]


@lru_cache(maxsize=2)
def client(url):
    return Redis.from_url(url, socket_timeout=1, socket_connect_timeout=1)


def _observe(host, record, state):
    trace = sources.get()
    if trace is not None:
        trace.append({"host": host, "fetched": record["at"] if record else None, "state": state})
    return record["value"] if record else None


def _valid(data):
    if not data or not isinstance(data, (dict, list)):
        return False
    return isinstance(data, list) or (
        data.get("success") is not False and data.get("data", True) not in (None, {}, [])
        and data.get("rc", 0) in (0, "0") and not data.get("error")
    )


def _release(lock):
    try:
        lock.release()
    except RedisError:
        pass


def fetch(key, host, ttl, loader):
    """Coalesce equivalent reads. Never extend freshness on an L2 hit."""
    from backend.app.services.fetchers.cache import CACHE

    digest = hashlib.sha256(repr(key).encode()).hexdigest()
    name = "caitong:feed:v3:" + digest
    if ttl <= 0:
        value = loader()
        return _observe(host, {"value": value, "at": time.time()} if value else None,
                        "live" if value else "missing")
    with _locks[int(digest[:4], 16) % len(_locks)], ExitStack() as stack:
        hit, record = CACHE.get(name)
        if hit:
            return _observe(host, record, "memory")
        stale = lock = redis = None
        if config.REDIS_URL:
            try:
                redis = client(config.REDIS_URL)
                # Read again after acquiring the lease to avoid racing the previous producer.
                for attempt in range(2):
                    raw = redis.get(name)
                    if raw:
                        record = json.loads(raw)
                        remaining = ttl - (time.time() - record["at"])
                        if 0 < remaining <= ttl:
                            CACHE.set(name, record, remaining)
                            return _observe(host, record, "redis")
                        if -min(ttl, 3600) < remaining <= 0:
                            stale = record
                    if attempt:
                        break
                    lease = redis.lock(name + ":lock", timeout=45, blocking_timeout=18)
                    if lease.acquire():
                        lock = lease
                        stack.callback(_release, lock)
                        continue
            except (RedisError, ValueError, TypeError, KeyError):
                redis = None
        data = loader()
        if not _valid(data):
            if stale:
                return _observe(host, stale, "stale")
            _observe(host, None, "missing")
            return data
        record = {"value": data, "at": time.time()}
        CACHE.set(name, record, ttl)
        if redis and lock:
            try:
                redis.set(name, json.dumps(record, allow_nan=False), ex=max(1, int(ttl + min(ttl, 3600))))
            except (RedisError, ValueError, TypeError):
                pass
        return _observe(host, record, "live")
