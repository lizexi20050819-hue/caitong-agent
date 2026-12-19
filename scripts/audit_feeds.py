"""Check actual stock tool outputs without invoking an LLM. python -m scripts.audit_feeds 600519"""
import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor

from backend.app.services import evidence, feed_cache, tools
from backend.app.services.run_context import RunContext, current_run


def inspect_tool(name, code):
    ctx = RunContext("audit", None, "audit")
    token = current_run.set(ctx)
    trace = []
    source_token = feed_cache.sources.set(trace)
    start = time.monotonic()
    try:
        raw = getattr(tools, name).invoke({"ticker": code})
        evidence.capture(name, code, raw, trace)
        return {**ctx.snapshots[0], "seconds": round(time.monotonic() - start, 2)}
    except Exception as exc:
        return {"label": evidence.LABELS[name], "code": code, "error": type(exc).__name__}
    finally:
        current_run.reset(token)
        feed_cache.sources.reset(source_token)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ticker")
    args = parser.parse_args()
    code = evidence.security_code("get_market_data", {"ticker": args.ticker})
    names = [name for name in evidence.LABELS if not name.startswith("get_etf")]
    with ThreadPoolExecutor(max_workers=4) as pool:
        result = list(pool.map(lambda name: inspect_tool(name, code), names))
    print(json.dumps(result, ensure_ascii=False, indent=2))
