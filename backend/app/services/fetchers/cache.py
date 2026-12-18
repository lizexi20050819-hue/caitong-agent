"""In-process TTL cache, exponential-backoff retry, and per-source circuit breaker.

Why this layer exists
---------------------
Before it, every fetcher hit the upstream API on every single call:

  * two visitors asking about 600519 triggered two identical full fetch chains;
  * when ``push2.eastmoney.com`` is domain-blocked (it is on some networks),
    each call burned the full 15s socket timeout before falling back.

After it, identical requests inside the TTL window share one upstream call, and
an upstream that keeps failing is skipped for a cooldown window — so the request
fails in microseconds instead of seconds.

Everything here is process-local and dependency-free on purpose: the app runs as
a single uvicorn process behind Nginx, so a dict guarded by a lock is enough, and
there is nothing extra to deploy.
"""

from __future__ import annotations

import copy
import functools
import logging
import threading
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════════════════
#  Key building — args may contain dicts / lists / DataFrames, so repr them
# ═══════════════════════════════════════════════════════════════════════════════


def make_key(*parts: Any) -> tuple:
    """Build a hashable cache key from arbitrary (possibly unhashable) parts."""
    out: list[Any] = []
    for part in parts:
        if isinstance(part, dict):
            out.append(tuple(sorted((str(k), repr(v)) for k, v in part.items())))
        elif isinstance(part, (list, tuple)):
            out.append(tuple(repr(x) for x in part))
        else:
            out.append(repr(part))
    return tuple(out)


# ═══════════════════════════════════════════════════════════════════════════════
#  TTL cache
# ═══════════════════════════════════════════════════════════════════════════════


class TTLCache:
    """Thread-safe TTL cache with LRU-ish eviction and hit/miss counters."""

    def __init__(self, maxsize: int = 4096) -> None:
        self._data: dict[Any, tuple[float, Any]] = {}
        self._lock = threading.RLock()
        self._maxsize = maxsize
        self.hits = 0
        self.misses = 0
        self.evictions = 0

    def get(self, key: Any) -> tuple[bool, Any]:
        """Return ``(hit, value)``. Values are deep-copied so callers can mutate freely."""
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                self.misses += 1
                return False, None
            expires_at, value = entry
            if expires_at <= time.monotonic():
                del self._data[key]
                self.misses += 1
                return False, None
            self.hits += 1
            return True, copy.deepcopy(value)

    def set(self, key: Any, value: Any, ttl: float) -> None:
        if ttl <= 0:
            return
        with self._lock:
            if len(self._data) >= self._maxsize:
                self._evict_locked()
            self._data[key] = (time.monotonic() + ttl, copy.deepcopy(value))

    def _evict_locked(self) -> None:
        """Drop expired entries first, then the soonest-to-expire ones."""
        now = time.monotonic()
        dead = [k for k, (exp, _) in self._data.items() if exp <= now]
        for k in dead:
            del self._data[k]
        self.evictions += len(dead)
        while len(self._data) >= self._maxsize and self._data:
            oldest = min(self._data, key=lambda k: self._data[k][0])
            del self._data[oldest]
            self.evictions += 1

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self.hits = self.misses = self.evictions = 0

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total = self.hits + self.misses
            return {
                "entries": len(self._data),
                "maxsize": self._maxsize,
                "hits": self.hits,
                "misses": self.misses,
                "evictions": self.evictions,
                "hit_rate": round(self.hits / total, 4) if total else 0.0,
            }


# ═══════════════════════════════════════════════════════════════════════════════
#  Circuit breaker
# ═══════════════════════════════════════════════════════════════════════════════


class CircuitBreaker:
    """Consecutive-failure breaker: closed → open → half-open → closed.

    While open, ``allow()`` returns False and the caller short-circuits — that is
    how a domain-blocked upstream costs microseconds instead of a 15s timeout.
    """

    def __init__(
        self,
        name: str,
        failure_threshold: int = 3,
        cooldown: float = 60.0,
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.cooldown = cooldown
        self._failures = 0
        self._opened_at = 0.0
        self._state = "closed"
        self.rejected = 0
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def allow(self) -> bool:
        with self._lock:
            if self._state == "open":
                if time.monotonic() - self._opened_at >= self.cooldown:
                    self._state = "half_open"
                    return True
                self.rejected += 1
                return False
            return True

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._state = "closed"

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._state == "half_open" or self._failures >= self.failure_threshold:
                if self._state != "open":
                    logger.warning(
                        "circuit opened for source %r after %d consecutive failures",
                        self.name,
                        self._failures,
                    )
                self._state = "open"
                self._opened_at = time.monotonic()

    def reset(self) -> None:
        with self._lock:
            self._failures = 0
            self._state = "closed"
            self._opened_at = 0.0
            self.rejected = 0

    def stats(self) -> dict[str, Any]:
        with self._lock:
            remaining = 0.0
            if self._state == "open":
                remaining = max(0.0, self.cooldown - (time.monotonic() - self._opened_at))
            return {
                "name": self.name,
                "state": self._state,
                "consecutive_failures": self._failures,
                "rejected": self.rejected,
                "retry_in_s": round(remaining, 1),
            }


# ═══════════════════════════════════════════════════════════════════════════════
#  Registries (module-level singletons)
# ═══════════════════════════════════════════════════════════════════════════════

CACHE = TTLCache()

_BREAKERS: dict[str, CircuitBreaker] = {}
_BREAKERS_LOCK = threading.Lock()


def breaker_for(name: str, **kwargs: Any) -> CircuitBreaker:
    """Get (or lazily create) the breaker for an upstream source."""
    with _BREAKERS_LOCK:
        breaker = _BREAKERS.get(name)
        if breaker is None:
            breaker = CircuitBreaker(name, **kwargs)
            _BREAKERS[name] = breaker
        return breaker


def cache_stats() -> dict[str, Any]:
    return CACHE.stats()


def breaker_stats() -> dict[str, Any]:
    with _BREAKERS_LOCK:
        items = list(_BREAKERS.values())
    return {b.name: b.stats() for b in items}


def reset_all() -> None:
    """Clear the cache and close every breaker — used by tests."""
    CACHE.clear()
    with _BREAKERS_LOCK:
        for breaker in _BREAKERS.values():
            breaker.reset()


def clear_breakers() -> None:
    """Forget every registered breaker (drops custom thresholds too) — tests only."""
    with _BREAKERS_LOCK:
        _BREAKERS.clear()


# ═══════════════════════════════════════════════════════════════════════════════
#  Decorators / helpers
# ═══════════════════════════════════════════════════════════════════════════════


def ttl_cache(ttl: float, name: str = "") -> Callable[[Callable], Callable]:
    """Memoize a call for ``ttl`` seconds. ``None`` results are not cached."""

    def decorator(fn: Callable) -> Callable:
        prefix = name or fn.__qualname__

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            key = (prefix,) + make_key(*args, kwargs)
            hit, value = CACHE.get(key)
            if hit:
                return value
            value = fn(*args, **kwargs)
            if value is not None:
                CACHE.set(key, value, ttl)
            return value

        wrapper.cache_clear = lambda: CACHE.clear()  # type: ignore[attr-defined]
        return wrapper

    return decorator


def retry_call(
    fn: Callable[[], Any],
    *,
    attempts: int = 3,
    base_delay: float = 0.3,
    max_delay: float = 3.0,
) -> Any:
    """Run ``fn()`` with exponential backoff; re-raise the last error."""
    last_exc: BaseException | None = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - upstream errors are heterogeneous
            last_exc = exc
            if i < attempts - 1:
                delay = min(base_delay * (2**i), max_delay)
                logger.debug(
                    "retry %d/%d in %.2fs after: %s", i + 1, attempts - 1, delay, exc
                )
                time.sleep(delay)
    assert last_exc is not None
    raise last_exc
