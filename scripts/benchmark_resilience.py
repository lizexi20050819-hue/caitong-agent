"""基准测试：缓存 / 熔断层到底省下了什么。

用固定延迟的模拟上游，保证结果可复现、可跨机器比较（真实上游时延波动太大，
无法作为长期基准）。运行：

    python scripts/benchmark_resilience.py

三个场景：
  1. 重复请求去重   —— 两个用户问同一只股票，是否只打上游一次
  2. 上游被封熔断   —— 域名级封锁时，是每次干等超时，还是快速失败
  3. 抖动重试       —— 一次性故障是否被自动吸收
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import requests  # noqa: E402

from backend.app.services.fetchers import cache, utils  # noqa: E402

# 模拟上游：一次成功请求的往返耗时
UPSTREAM_LATENCY_S = 0.2
# 模拟上游被封锁：socket 超时（真实环境是 15s，这里等比缩小以便快速跑完）
TIMEOUT_LATENCY_S = 0.2
CALLS = 20

URL = "https://push2.eastmoney.com/api/qt/stock/get"
PARAMS = {"secid": "1.600519", "fields": "f43,f58"}


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


def _restore(original):
    utils.requests.get = original


def _install(fake):
    utils.requests.get = fake


def bench_dedup() -> dict:
    """N 次相同请求：裸打上游 vs 走缓存。"""
    original = utils.requests.get
    calls = {"n": 0}

    def fake(url, **kwargs):
        calls["n"] += 1
        time.sleep(UPSTREAM_LATENCY_S)
        return _Resp({"data": {"f43": 150000}})

    try:
        # 改造前：每次请求都打上游
        cache.reset_all()
        _install(fake)
        calls["n"] = 0
        started = time.perf_counter()
        for _ in range(CALLS):
            data = fake(URL, params=PARAMS)
            data.json()
        baseline = time.perf_counter() - started
        baseline_hits = calls["n"]

        # 改造后：同参数命中缓存
        cache.reset_all()
        _install(fake)
        calls["n"] = 0
        started = time.perf_counter()
        for _ in range(CALLS):
            utils._em_get(URL, params=PARAMS)
        optimised = time.perf_counter() - started
        optimised_hits = calls["n"]
        stats = cache.CACHE.stats()
    finally:
        _restore(original)

    return {
        "baseline_s": baseline,
        "optimised_s": optimised,
        "baseline_upstream": baseline_hits,
        "optimised_upstream": optimised_hits,
        "hit_rate": stats["hit_rate"],
    }


def bench_breaker() -> dict:
    """上游被封锁：N 次请求全部超时，对比有无熔断。"""
    original = utils.requests.get
    calls = {"n": 0}

    def blocked(url, **kwargs):
        calls["n"] += 1
        time.sleep(TIMEOUT_LATENCY_S)
        raise requests.Timeout("domain blocked")

    try:
        # 改造前：每次都等满超时
        cache.reset_all()
        cache.clear_breakers()
        _install(blocked)
        calls["n"] = 0
        started = time.perf_counter()
        for _ in range(CALLS):
            try:
                blocked(URL, params=PARAMS)
            except requests.Timeout:
                pass
        baseline = time.perf_counter() - started
        baseline_calls = calls["n"]

        # 改造后：连续失败开闸，后续直接短路
        cache.reset_all()
        cache.clear_breakers()
        _install(blocked)
        calls["n"] = 0
        started = time.perf_counter()
        for _ in range(CALLS):
            utils._em_get(URL, params=PARAMS)
        optimised = time.perf_counter() - started
        optimised_calls = calls["n"]
        breaker = cache.breaker_for(URL.split("/")[2])
    finally:
        _restore(original)

    return {
        "baseline_s": baseline,
        "optimised_s": optimised,
        "baseline_upstream": baseline_calls,
        "optimised_upstream": optimised_calls,
        "breaker_state": breaker.state,
        "breaker_rejected": breaker.rejected,
    }


def bench_retry() -> dict:
    """一次性抖动：第一次 503，第二次成功。"""
    original = utils.requests.get
    calls = {"n": 0}

    def flaky(url, **kwargs):
        calls["n"] += 1
        if calls["n"] % 2 == 1:
            return _Resp({}, status=503)
        return _Resp({"data": {"ok": 1}})

    try:
        cache.reset_all()
        cache.clear_breakers()
        _install(flaky)
        calls["n"] = 0
        recovered = 0
        for _ in range(5):
            data = utils._em_get(URL, params={"secid": f"1.60051{calls['n']}"})
            if data:
                recovered += 1
    finally:
        _restore(original)

    return {"requests": calls["n"], "recovered": recovered}


def _ms(seconds: float) -> str:
    return f"{seconds * 1000:.0f}ms"


def main() -> int:
    dedup = bench_dedup()
    breaker = bench_breaker()
    retry = bench_retry()

    print(f"\n场景规模: {CALLS} 次相同请求；模拟上游单次耗时 {_ms(UPSTREAM_LATENCY_S)}\n")
    print("─" * 68)
    print("1) 重复请求去重")
    print(f"   改造前  {_ms(dedup['baseline_s']):>8}  上游请求 {dedup['baseline_upstream']} 次")
    print(f"   改造后  {_ms(dedup['optimised_s']):>8}  上游请求 {dedup['optimised_upstream']} 次")
    print(f"   缓存命中率 {dedup['hit_rate']:.1%}"
          f"   提速 {dedup['baseline_s'] / max(dedup['optimised_s'], 1e-9):.0f}×")

    print("\n2) 上游域名级封锁（全部请求超时）")
    print(f"   改造前  {_ms(breaker['baseline_s']):>8}  上游尝试 {breaker['baseline_upstream']} 次")
    print(f"   改造后  {_ms(breaker['optimised_s']):>8}  上游尝试 {breaker['optimised_upstream']} 次")
    print(f"   熔断器状态 {breaker['breaker_state']}"
          f"   短路 {breaker['breaker_rejected']} 次"
          f"   提速 {breaker['baseline_s'] / max(breaker['optimised_s'], 1e-9):.0f}×")

    print("\n3) 上游抖动（首次 503，重试成功）")
    print(f"   发起 5 次调用，产生 {retry['requests']} 次上游请求，"
          f"其中 {retry['recovered']} 次成功返回")
    print("─" * 68)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
