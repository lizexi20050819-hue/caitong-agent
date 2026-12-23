"""Isolate concurrent agent runs and defer history changes until success."""
from collections.abc import Callable, Awaitable
from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass
class RunContext:
    id: str
    cid: str | None
    owner: str
    messages: list[dict] | None = None
    snapshots: list[dict] = field(default_factory=list)
    auxiliary: list[dict] = field(default_factory=list)
    calls: int = 0
    tokens: int = 0
    cost: float = 0.0
    cost_warning: bool = False
    notify: Callable[[dict], Awaitable] | None = None


current_run: ContextVar[RunContext | None] = ContextVar("current_run", default=None)
