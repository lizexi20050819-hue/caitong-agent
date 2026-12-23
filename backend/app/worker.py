"""Redis-backed agent worker. Run with python -m backend.app.worker."""
import asyncio
import json
import logging
import os
import re
from datetime import datetime
import time
from contextlib import suppress

from redis.asyncio import Redis
from redis.exceptions import RedisError

from backend.app import config
from backend.app.services import agent, evidence, job_store as store, observability
from backend.app.services.fetchers.cache import breaker_stats, cache_stats
from backend.app.services.llm import BudgetExceeded
from backend.app.services.feed_cache import CN
from backend.app.services.fetchers.utils import em_realtime
from backend.app.services.run_context import RunContext, current_run

logger = logging.getLogger(__name__)
QUEUE = "caitong:jobs"
PULSE = "caitong:worker"
_local_tasks = set()


def broker():
    return Redis.from_url(config.REDIS_URL, decode_responses=True, socket_connect_timeout=2,
                          socket_timeout=5)


async def dispatch(rid):
    if not config.REDIS_URL:
        task = asyncio.create_task(execute(rid))
        _local_tasks.add(task)
        task.add_done_callback(_local_tasks.discard)
        return
    try:
        async with broker() as client:
            await client.zadd(QUEUE, {rid: time.time()}, nx=True)
    except RedisError:
        # Already committed. The worker periodically reconciles the durable queue.
        logger.warning("Delayed Redis delivery for %s", rid)


async def _generate(ctx, job):
    cid, owner = ctx.cid, ctx.owner
    if job.kind == "analyze":
        answer = await agent.analyze(job.question)
        return {**answer, "response": answer["conclusion"]}
    if job.kind == "chat":
        return await agent.run_chat(cid, owner)
    if job.kind == "chat_followup":
        return await agent.continue_chat(cid, job.question, owner, saved=True)

    async def notify(payload):
        return await asyncio.to_thread(store.record, ctx.id, {"event": "tool_state", "data": payload})

    ctx.notify = notify
    events = (agent.continue_chat_stream(cid, job.question, owner, saved=True)
              if job.kind == "stream_followup" else agent.run_chat_stream(cid, owner))
    pending, last = [], 0
    async for event in events:
        kind = event["event"]
        if kind == "delta":
            pending.append(event["data"]["text"])
            if time.monotonic() - last < 0.1:
                continue
        if pending:
            batch = {"event": "delta", "data": {"text": "".join(pending)}}
            if not await asyncio.to_thread(store.record, ctx.id, batch):
                return None
            pending.clear()
            last = time.monotonic()
        if kind == "done":
            return event["data"]
        if kind == "error":
            raise ValueError("Agent rejected the run")
        if kind != "delta" and not await asyncio.to_thread(store.record, ctx.id, event):
            return None
    raise RuntimeError("Missing terminal event")


async def execute(rid):
    pair = await asyncio.to_thread(store.claim, rid)
    if not pair:
        return
    run, job = pair
    ctx = RunContext(rid, run.conversation_id, run.owner)
    token = current_run.set(ctx)
    task = asyncio.create_task(_generate(ctx, job))
    try:
        async with asyncio.timeout(max(0, job.deadline - time.time())):
            while not task.done():
                done, _ = await asyncio.wait({task}, timeout=1)
                if not done and not await asyncio.to_thread(store.record, rid):
                    return
            data = task.result()
            if data is None:
                return
            if data.get("error") or not data.get("response"):
                raise ValueError("Missing agent response")
            if ctx.cost_warning:
                data["response"] += "\n\n> 费用提醒：本次估算已达费用预算的 80% 或以上。"
                if ctx.messages:
                    ctx.messages[-1]["content"] = data["response"]
            evidence.attach(ctx, data)
            await asyncio.to_thread(store.record, rid, status="succeeded", data=data,
                                    messages=ctx.messages)
    except BudgetExceeded:
        await asyncio.to_thread(store.record, rid, status="failed", data={"budget": True})
    except TimeoutError:
        await asyncio.to_thread(store.record, rid, status="timeout")
    except asyncio.CancelledError:
        await asyncio.to_thread(store.record, rid, status="failed")
        raise
    except Exception:
        logger.exception("Analysis failed, run %s", rid)
        await asyncio.to_thread(store.record, rid, status="failed")
    finally:
        current_run.reset(token)
        if not task.done():
            task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task


async def _consume(client):
    while True:
        try:
            try:
                item = await client.bzpopmin(QUEUE, timeout=2)
            except RedisError:
                # PostgreSQL claims are fenced even when multiple workers poll.
                queued = await asyncio.to_thread(store.sweep)
                if queued:
                    await execute(next(iter(queued)))
                await asyncio.sleep(2)
                continue
            if item:
                await execute(item[1])
        except Exception:
            logger.exception("Worker loop failed")
            await asyncio.sleep(2)


async def _reconcile(client):
    while True:
        try:
            queued = await asyncio.to_thread(store.sweep)
            if queued:
                await client.zadd(QUEUE, queued, nx=True)
            stats = {"agent": observability.snapshot(), "cache": cache_stats(),
                     "circuit_breakers": breaker_stats()}
            await client.set(PULSE, json.dumps(stats), ex=20)
        except Exception:
            logger.exception("Queue reconciliation failed")
        await asyncio.sleep(4)


async def _warm(client, tickers):
    """Opt in only. One replica refreshes configured public quotes on weekday sessions."""
    while True:
        now = datetime.now(CN)
        from backend.app.services.trading import session_state
        try:
            if (session_state(now) == "交易中"
                    and await client.set("caitong:warm", "1", nx=True, ex=30)):
                for code in tickers:
                    await asyncio.to_thread(em_realtime, code)
        except Exception:
            logger.exception("Quote refresh failed")
        await asyncio.sleep(30)


async def main():
    if not config.REDIS_URL:
        raise RuntimeError("REDIS_URL is required for the independent worker")
    async with broker() as client, asyncio.TaskGroup() as group:
        group.create_task(_reconcile(client))
        tickers = [c.strip() for c in os.getenv("WARM_TICKERS", "").split(",")
                   if re.fullmatch("[0-9]{6}", c.strip())]
        if tickers:
            group.create_task(_warm(client, tickers[:10]))
        for _ in range(config.WORKER_CONCURRENCY):
            group.create_task(_consume(client))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
