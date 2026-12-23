"""Check actual stock and ETF outputs without invoking an LLM. python -m scripts.audit_feeds 600519"""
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
        raw = getattr(tools, name).invoke({"code" if name.startswith("get_etf") else "ticker": code})
        evidence.capture(name, code, raw, trace)
        return {**ctx.snapshots[0], "seconds": round(time.monotonic() - start, 2)}
    except Exception as exc:
        return {"label": evidence.LABELS[name], "code": code, "sources": trace, "seconds": round(time.monotonic() - start, 2), "error": type(exc).__name__}
    finally:
        current_run.reset(token)
        feed_cache.sources.reset(source_token)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ticker", nargs="+")
    parser.add_argument("--etf", action="store_true", help="Force ETF tools for all codes")
    parser.add_argument("--cold", action="store_true", help="Skip Redis, use a new local cache per security")
    parser.add_argument("--output")
    args = parser.parse_args()
    result = []
    for ticker in args.ticker:
        if args.cold:
            from backend.app.services.fetchers.cache import reset_all, clear_breakers
            feed_cache.config.REDIS_URL = ""
            reset_all()
            clear_breakers()
        code = evidence.security_code("get_market_data", {"ticker": ticker})
        etf = args.etf or code.startswith(("15", "5"))
        names = [n for n in evidence.LABELS if n.startswith("get_etf") == etf]
        with ThreadPoolExecutor(max_workers=4) as pool:
            result.extend(pool.map(lambda name: inspect_tool(name, code), names))
    if args.output:
        from pathlib import Path
        Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    if any(r.get("error") or r.get("kind") in ("数据缺失", "接口故障") for r in result):
        raise SystemExit(2)
