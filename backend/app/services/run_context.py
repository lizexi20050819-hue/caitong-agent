"""Isolate concurrent agent runs and defer history changes until success."""
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class RunContext:
    id: str
    cid: str | None
    owner: str
    messages: list[dict] | None = None


current_run: ContextVar[RunContext | None] = ContextVar("current_run", default=None)
