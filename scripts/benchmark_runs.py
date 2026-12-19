"""Measure queue round trips on an isolated local stack using deterministic off-topic replies."""
import argparse
import math
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx


def measure(port):
    started = time.monotonic()
    with httpx.Client(base_url=f"http://127.0.0.1:{port}/api/", timeout=30, trust_env=False) as client:
        client.get("chat/list").raise_for_status()
        key = uuid4().hex
        kwargs = dict(json={"message": "讲个笑话 " + key}, headers={"Idempotency-Key": key})
        job = client.post("runs", **kwargs).raise_for_status().json()
        submitted = time.monotonic()
        path = "runs/" + job["run_id"]
        history = "chat/" + job["conversation_id"]
        try:
            replay = client.post("runs", **kwargs).raise_for_status().json()
            assert replay["run_id"] == job["run_id"]
            events = client.get(path + "/events").raise_for_status().text
            finished = time.monotonic()
            assert events.count("event: done") == 1
            status = client.get(path).raise_for_status().json()
            assert status["status"] == "succeeded" and not status["usage"]["calls"]
            messages = client.get(history).raise_for_status().json()["messages"]
            assert len(messages) == 2 and messages[0]["content"] == kwargs["json"]["message"]
            return submitted - started, finished - started
        finally:
            assert client.delete(history).raise_for_status().json()["deleted"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--runs", default=24, type=int)
    parser.add_argument("--clients", default=8, type=int)
    args = parser.parse_args()
    with ThreadPoolExecutor(args.clients) as pool:
        results = list(pool.map(measure, [args.port] * args.runs))
    print(f"{len(results)} runs, {args.clients} concurrent clients")
    for label, values in zip(("submission including session", "through final SSE"), zip(*results)):
        p95 = sorted(values)[math.ceil(len(values) * .95) - 1]
        print(f"{label}: p95 {p95 * 1000:.0f} ms")
