"""Shared utilities for all A-share fetchers.

All data is sourced directly from 东方财富 (Eastmoney) HTTP APIs —
no akshare / baostock dependency.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import math
import re
import os
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable
from urllib.parse import urlparse

import pandas as pd
import requests

from backend.app.services.fetchers.cache import breaker_for, make_key
from backend.app.services import feed_cache
from backend.app.services.feed_cache import CN

logger = logging.getLogger(__name__)
_io = ThreadPoolExecutor(12, thread_name_prefix="feeds")


def background(fn, *args, **kwargs):
    """Only schedule leaf reads here. Preserve the caller's per-tool trace."""
    return _io.submit(copy_context().run, fn, *args, **kwargs)


_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://quote.eastmoney.com/",
}
_TIMEOUT = 6

# ── Proxy bypass for Chinese financial data sources ─────────────────────────

_FINANCIAL_DOMAINS = (
    "eastmoney.com,"
    "push2.eastmoney.com,"
    "push2his.eastmoney.com,"
    "datacenter.eastmoney.com,"
    "dcfm.eastmoney.com,"
    "fund.eastmoney.com,"
    "dfcfw.com,"
    "10jqka.com.cn,"
    "sina.com.cn,"
    "sinaimg.cn,"
    "cninfo.com.cn,"
    "hexun.com,"
    "gtimg.cn,"
)


def _patch_proxy_for_finance() -> None:
    """Disable system proxy for all Chinese financial data domains."""
    existing = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if _FINANCIAL_DOMAINS.strip() not in existing:
        new_no_proxy = f"{existing},{_FINANCIAL_DOMAINS}" if existing else _FINANCIAL_DOMAINS
        os.environ["NO_PROXY"] = new_no_proxy
        os.environ["no_proxy"] = new_no_proxy


_patch_proxy_for_finance()

# ── Eastmoney API base URLs ──────────────────────────────────────────────────

EM_PUSH2 = "https://push2.eastmoney.com/api/qt"
EM_PUSH2_HIS = "https://push2his.eastmoney.com/api/qt"
EM_DATACENTER = "https://datacenter.eastmoney.com/api/data/v1/get"
EM_FUND = "https://fund.eastmoney.com"
# UT token: anti-scraping checksum used by push2 APIs (stable since 2018)
EM_UT = "fa5fd1943c7b386f172d6893dbfba10b"

# push2 field → description (common subset)
EM_FIELDS_SNAPSHOT = "f2,f3,f12,f14,f20,f21,f43,f44,f45,f57,f58,f116,f162,f167,f170"
# f2=new price, f3=change%, f12=code, f14=name, f20=mkt cap, f21=circ mkt cap,
# f43=latest, f44=high, f45=low, f60=previous close, f57=code, f58=name,
# f116=total mkt cap, f162=dynamic PE, f164=pe_ttm, f167=pb, f170=volume ratio


# ── safe wrappers ────────────────────────────────────────────────────────────

def safe_fetch(fn, default=None):
    """Wrap any fetch call — never raise, return default + error info."""
    try:
        return fn()
    except Exception as exc:
        logger.warning("%s failed: %s", getattr(fn, "__name__", "fetch"), exc)
        if isinstance(default, dict):
            return {"_error": str(exc), "_status": "failed", **default}
        return {"_error": str(exc), "_status": "failed"}


def to_num(value: Any) -> float | None:
    """Convert any value to float, returning None on failure."""
    if value is None:
        return None
    try:
        v = float(str(value).replace(",", "").replace("%", "").strip())
        if not math.isfinite(v):
            return None
        return round(v, 4)
    except (ValueError, TypeError):
        return None


def to_yi(value: Any) -> float | None:
    """Convert raw 元 to 亿 (divide by 1e8)."""
    n = to_num(value)
    return round(n / 1e8, 2) if n is not None else None


def to_pct(value: Any) -> float | None:
    """Parse percentage string like '18.7%' → 18.7."""
    if value is None:
        return None
    s = str(value).replace("%", "").strip()
    return to_num(s)


def safe_div(a: float | None, b: float | None) -> float | None:
    """Safely divide a / b, returning None on zero/None."""
    if a is None or b is None or b == 0:
        return None
    return round(a / b, 4)


def pct_change(old: float | None, new: float | None) -> float | None:
    """Percentage change from old to new."""
    if old is None or new is None or old == 0:
        return None
    return round((new / old - 1) * 100, 2)


# ── ticker helpers ───────────────────────────────────────────────────────────

def normalize_code(ticker: str) -> str:
    """Normalize any A-share ticker to 6-digit code."""
    return ticker.strip().upper().replace(".SS", "").replace(".SZ", "")[:6]


def eastmoney_secid(code: str) -> str:
    """Build eastmoney secid: market.code where market is 1=SH, 0=SZ."""
    c = normalize_code(code)
    market = "1" if c.startswith(("5", "6", "9")) and not c.startswith("92") else "0"
    return f"{market}.{c}"


# ── date helpers ─────────────────────────────────────────────────────────────

def today():
    return datetime.now(CN).date()


def recent_years(n: int = 6) -> list[int]:
    """Last n fiscal years."""
    end = today().year - 1
    return list(range(end - n + 1, end + 1))


# ── column finder ────────────────────────────────────────────────────────────

def find_col(df: pd.DataFrame, candidates: list[str]) -> str | None:
    """Find the first matching column name in a dataframe."""
    for c in candidates:
        if c in df.columns:
            return c
    return None


# ═══════════════════════════════════════════════════════════════════════════════
#  Eastmoney HTTP helpers
# ═══════════════════════════════════════════════════════════════════════════════


# ═══════════════════════════════════════════════════════════════════════════════
#  Resilient HTTP layer
#
#  Every upstream call funnels through _request_json(), which gives us three
#  things for free at the single point where it matters:
#    1. TTL cache keyed by (host, path, params) — identical requests dedupe;
#    2. exponential-backoff retry for transient errors (timeouts are NOT retried:
#       retrying a blocked domain just doubles the wait);
#    3. a per-host circuit breaker so a blocked host fails in microseconds
#       instead of costing a full socket timeout on every tool call.
#
#  Breakers are per-host on purpose: push2.eastmoney.com can be blocked while
#  datacenter.eastmoney.com is perfectly reachable, and one shared "eastmoney"
#  breaker would wrongly take down the healthy host.
# ═══════════════════════════════════════════════════════════════════════════════

# TTL policy (seconds) chosen by endpoint semantics rather than per-callsite,
# so all 12 fetchers inherit sensible freshness without being touched.
_TTL_REALTIME = 10        # quote snapshot: stale within seconds
_TTL_KLINE = 300          # daily bars / flow series: 5 min is plenty
_TTL_FINANCIAL = 3600     # quarterly reports: only change 4x a year
_TTL_UNIVERSE = 21600     # stock / fund name universe: 6 h
_TTL_DEFAULT = 60


def ttl_for_url(url: str) -> float:
    """Pick a cache TTL from the endpoint URL."""
    u = url.lower()
    if "kline" in u or "moneyflow" in u or "fflow" in u or "fqkline" in u:
        return _TTL_KLINE
    if "datacenter" in u or "pageajax" in u or "f10" in u:
        return _TTL_FINANCIAL
    if "market_center" in u or "gethqnode" in u:
        return _TTL_UNIVERSE
    if "/stock/get" in u or "minute/query" in u or "quote" in u:
        now = datetime.now(CN)
        minute = now.hour * 60 + now.minute
        if now.weekday() >= 5 or minute < 550 or minute > 930:
            return 60
        return _TTL_REALTIME
    return _TTL_DEFAULT


def _source_of(url: str) -> str:
    """Circuit-breaker key — one breaker per upstream host."""
    return urlparse(url).netloc or "unknown"


def _request_json(
    method: str,
    url: str,
    *,
    params: dict | None = None,
    json_body: dict | None = None,
    headers: dict | None = None,
    timeout: int = _TIMEOUT,
    ttl: float | None = None,
    require_status_200: bool = False,
    parser=None,
) -> Any:
    """Cached + retried + breaker-guarded request. Returns parsed JSON or None.

    Never raises: fetchers treat ``None`` as "this source is unavailable" and fall
    through to the next source.
    """
    source = _source_of(url)
    ttl = ttl_for_url(url) if ttl is None else ttl
    key = ("http", source, method, url, make_key(params or {}, json_body or {}))

    endpoint = (params or {}).get("reportName") or urlparse(url).path
    if endpoint in ("RPT_CUSTOM_SUSPEND_DATA_INTERFACE", "RPT_VALUEANALYSIS_DET", "RPT_DAILYBILLBOARD_DETAILSNEW"):
        ttl = min(ttl, 60 if "SUSPEND" in endpoint else 300)
    details = {"endpoint": endpoint}
    return feed_cache.fetch((key, ttl, require_status_200, make_key(headers or {})), source, ttl,
                            lambda: _network(method, url, params, json_body, headers,
                                             min(timeout, 6), require_status_200, source, details, parser),
                            details)


def _network(method, url, params, json_body, headers, timeout, require_status_200, source, details, parser):
    breaker = breaker_for(source)
    if not breaker.allow():
        details["reason"] = "接口熔断中"
        logger.debug("circuit open for %s — skipped %s", source, url[:100])
        return None

    def _once() -> Any:
        if method == "POST":
            resp = requests.post(
                url,
                json=json_body or {},
                headers=headers or _HEADERS,
                timeout=timeout,
                proxies={"http": None, "https": None},
            )
        else:
            resp = requests.get(
                url,
                params=params or {},
                headers=headers or _HEADERS,
                timeout=timeout,
                proxies={"http": None, "https": None},
            )
        details["http"] = resp.status_code
        if resp.status_code != 200:
            raise requests.HTTPError(f"HTTP {resp.status_code}")
        payload = parser(resp) if parser else resp.json()
        if isinstance(payload, dict):
            status = payload.get("rc", payload.get("ErrCode", payload.get("code")))
            if isinstance(status, (int, str)):
                details["business"] = str(status)[:16]
            if (payload.get("success") in (False, "false", "0") or payload.get("rc", 0) not in (0, "0")
                    or payload.get("ErrCode", 0) not in (0, "0")
                    or source.endswith("gtimg.cn") and status not in (0, "0", None)):
                details["reason"] = "业务状态异常 " + str(status)[:16]
                return None
            data = payload.get("data")
            args = params or {}
            if "/stock/get" in url and "fields" in args:
                code = args["secid"].split(".")[-1]
                if (not isinstance(data, dict) or ("f57" in args["fields"] and data.get("f57") != code)
                        or "f43" in args["fields"] and (not to_num(data.get("f43"))
                            or not quote_time(data.get("f86")) or data.get("f59") not in (2, 3, 4))):
                    details["reason"] = "行情为空或代码不匹配"
                    return None
            if "/kline/get" in url and (not isinstance(data, dict) or not data.get("klines")
                    or data.get("code") != args["secid"].split(".")[-1]
                    or any(len(str(line).split(",")) != 11 for line in data["klines"])):
                details["reason"] = "K线缺失或格式异常"
                return None
            if "reportName" in args:
                rows = (payload.get("result") or {}).get("data") or []
                match = re.search(r'\(SECURITY_CODE="([0-9]{6})"\)', args.get("filter", ""))
                if match and (not rows or not all(row.get("SECURITY_CODE") == match[1] for row in rows)):
                    details["reason"] = "报表无匹配证券数据"
                    return None
            if source.endswith("gtimg.cn") and isinstance(data, dict):
                symbol = args.get("code") or args.get("param", "").split(",")[0]
                target = data.get(symbol) or {}
                if "minute/query" in url:
                    fields = (target.get("qt") or {}).get(symbol) or []
                    if len(fields) < 40 or fields[2] != symbol[2:] or not quote_time(fields[30]) or not to_num(fields[3]):
                        details["reason"] = "腾讯快照代码、时间或价格缺失"
                        return None
                if "fqkline/get" in url:
                    parts = args["param"].split(",")
                    if not target.get(parts[-1] + parts[1]):
                        details["reason"] = "腾讯缺少指定复权序列"
                        return None
            if source.endswith("gtimg.cn") and not isinstance(data, dict):
                details["reason"] = "腾讯数据格式异常"
                return None
        return payload

    data: Any = None
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            details["attempts"] = attempt + 1
            details.pop("http", None)
            data = _once()
            last_exc = None
            break
        except Exception as exc:  # noqa: BLE001 - upstream error shapes vary
            last_exc = exc
            # A timeout means the host is unreachable: retrying only doubles the
            # wait. Retry once for everything else (5xx, malformed body, reset).
            if isinstance(exc, (requests.Timeout, requests.ConnectionError)) or attempt == 1:
                break
            time.sleep(0.3)

    if last_exc is not None:
        details["reason"] = ("请求超时" if isinstance(last_exc, requests.Timeout) else
                             "HTTP " + str(details["http"]) if isinstance(last_exc, requests.HTTPError)
                             else type(last_exc).__name__)
        breaker.record_failure()
        logger.debug("%s failed (%s): %s", source, type(last_exc).__name__, url[:100])
        return None

    breaker.record_success()
    return data


def _em_get(url: str, params: dict | None = None, timeout: int = _TIMEOUT) -> dict | None:
    """GET an eastmoney API → parsed JSON, or None when the source is down."""
    result = _request_json("GET", url, params=params, timeout=timeout)
    if url == EM_DATACENTER and params and "filter" in params and not (result or {}).get("success"):
        return _request_json("GET", url.replace("datacenter.", "datacenter-web."),
                             params=params, timeout=timeout)
    return result


def _em_post(url: str, json_data: dict | None = None, timeout: int = _TIMEOUT) -> dict | None:
    """POST to an eastmoney API → parsed JSON, or None when the source is down."""
    return _request_json("POST", url, json_body=json_data, timeout=timeout)



# ═══════════════════════════════════════════════════════════════════════════════
#  Eastmoney K-line (replaces baostock)
# ═══════════════════════════════════════════════════════════════════════════════

# push2 K-line fields: date, open, close, high, low, volume, amount,
# amplitude, change%, change, turnover%
# NOTE: f116 (MarketCap), f164 (peTTM), f167 (pb) were removed by eastmoney;
# use em_realtime() for those instead.
EM_KLINE_FIELDS2 = "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"


def em_kline(
    code: str,
    days: int = 400,
    freq: str = "d",
    fqt: int = 1,
) -> pd.DataFrame:
    """Fetch daily K-line from eastmoney push2 (replaces baostock).

    Returns DataFrame with columns:
    Date, Open, Close, High, Low, Volume, Amount, Amplitude,
    ChangePct, Change, Turnover
    """
    secid = eastmoney_secid(code)
    klt_map = {"d": "101", "w": "102", "m": "103"}
    klt = klt_map.get(freq, "101")

    end = today()
    start = end - timedelta(days=days + 30)

    params = {
        "secid": secid,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": EM_KLINE_FIELDS2,
        "klt": klt,
        "fqt": str(fqt),
        "beg": start.strftime("%Y%m%d"),
        "end": end.strftime("%Y%m%d"),
        "lmt": str(days + 30),
        "ut": EM_UT,
    }

    resp = _em_get(f"{EM_PUSH2_HIS}/stock/kline/get", params=params)

    df = _empty_history()
    if resp is not None:
        data = resp.get("data")
        if data is not None and str(data.get("code", code)) == code:
            klines = data.get("klines") or []
            if klines:
                rows = [line.split(",") for line in klines]
                df = pd.DataFrame(rows, columns=[
                    "Date", "Open", "Close", "High", "Low", "Volume",
                    "Amount", "Amplitude", "ChangePct", "Change", "Turnover",
                ])
                df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
                df = df.dropna(subset=["Date"]).set_index("Date")
                for col in ["Open", "Close", "High", "Low", "Volume", "Amount",
                             "Amplitude", "ChangePct", "Change", "Turnover"]:
                    if col in df:
                        df[col] = pd.to_numeric(df[col], errors="coerce")
                df = df.dropna(subset=["Close"]) if "Close" in df else df

    # Fallback to Tencent if eastmoney returned empty
    if df.empty:
        df = tx_kline(code, days=days, freq=freq, fqt=fqt)
        df.attrs["source"] = "腾讯财经"
    else:
        df.attrs["source"] = "东方财富"
    if not df.empty:
        df = df[~df.index.duplicated(keep="last")].sort_index()
        now = datetime.now(CN)
        # Today's partial bar may use lower precision than the quote.
        end = now.date() if now.hour >= 15 else now.date() - timedelta(days=1)
        df = df[(df.index.date <= end) & (df["Close"] > 0) & (df["Close"] < 1e6)]
    return df


def em_realtime(code: str) -> dict:
    """Eastmoney push2 real-time snapshot + Tencent fallback.

    Returns dict with keys: name, price, previous_close, market_cap, pe_ttm, pb.
    """
    result = {}
    tx_request = background(tx_realtime, code)
    try:
        secid = eastmoney_secid(code)
        fields = "f57,f58,f43,f59,f60,f86,f116,f162,f163,f164,f167"
        params = {"secid": secid, "fields": fields, "ut": EM_UT}
        resp = _em_get(f"{EM_PUSH2}/stock/get", params=params)
        data = (resp or {}).get("data") or {}
        if data.get("f57") and str(data["f57"]) != code:
            raise ValueError("证券代码不匹配")
        scale = price_scale(data, code)
        result = {
            "source": "东方财富", "as_of": quote_time(data.get("f86")),
            "name": data.get("f58", code),
            "price": _em_parse_num(data.get("f43"), divisor=scale),
            "previous_close": _em_parse_num(data.get("f60"), divisor=scale),
            "market_cap": to_num(data.get("f116")),
            "pe_dynamic": _em_parse_num(data.get("f162"), 100),
            "pe_static": _em_parse_num(data.get("f163"), 100),
            "pe_ttm": (lambda v: round(v / 100, 2) if v else None)(to_num(data.get("f164"))),
            "pb": (lambda v: round(v / 100, 2) if v else None)(to_num(data.get("f167"))),
        }
    except (ValueError, TypeError, AttributeError, OverflowError):
        result = {}

    tx = tx_request.result()
    quotes = [q for q in (result, tx) if q and 0 < (q.get("price") or 0) < 1e6
              and (not q.get("as_of") or q["as_of"] <= datetime.now(CN).isoformat())]
    if not quotes:
        return {}
    quotes.sort(key=lambda q: q.get("as_of") or "", reverse=True)
    best = quotes[0]
    if len(quotes) == 2:
        other = quotes[1]
        if (best.get("as_of") and other.get("as_of") and best["as_of"][:10] == other["as_of"][:10]
                and best["price"] == other["price"] and not best.get("pe_static") and other.get("pe_static")):
            best["pe_static"] = other["pe_static"]
            best["static_source"] = other["source"]
        if abs(other["price"] / best["price"] - 1) > .01:
            best["warning"] = f'两源价格差异超过 1%，{other["source"]}报价 {other["price"]} 元，需复核'
            if not best.get("as_of") or best.get("as_of") == other.get("as_of"):
                return {"warning": best["warning"]}
    return best


def price_scale(data, code):
    digits = int(data.get("f59", 3 if code.startswith(("15", "51", "56", "58")) else 2))
    if digits not in (2, 3, 4):
        raise ValueError("异常价格精度")
    return 10 ** digits


def quote_time(raw):
    if not raw:
        return None
    try:
        if re.fullmatch(r"[0-9]{14}", str(raw)):
            return datetime.strptime(str(raw), "%Y%m%d%H%M%S").replace(tzinfo=CN).isoformat()
        return datetime.fromtimestamp(int(raw), CN).isoformat()
    except (ValueError, OSError, OverflowError, TypeError):
        return None


def _em_parse_num(raw, divisor: float = 1.0) -> float | None:
    """Parse eastmoney scaled number."""
    try:
        v = float(raw)
        if not math.isfinite(v):
            return None
        if divisor != 1.0:
            v = v / divisor
        return round(v, 4)
    except (TypeError, ValueError):
        return None


def em_stock_name(code: str) -> str | None:
    """Quick stock name lookup: eastmoney push2 → Tencent fallback."""
    # Try eastmoney push2 first
    try:
        secid = eastmoney_secid(code)
        resp = _em_get(f"{EM_PUSH2}/stock/get", params={
            "secid": secid, "fields": "f58", "ut": EM_UT,
        })
        name = ((resp or {}).get("data") or {}).get("f58")
        if name and name != code:
            return name
    except Exception:
        pass

    # Fallback to Tencent
    prefix = _tx_market_prefix(code)
    try:
        data = _request_json(
            "GET",
            "https://web.ifzq.gtimg.cn/appstock/app/minute/query",
            params={"code": f"{prefix}{code}"},
            headers=_TX_HEADERS,
            timeout=10,
        )
        if data is None:
            return None
        fields = (data.get("data", {}).get(f"{prefix}{code}", {}) or {}).get("qt", {}).get(f"{prefix}{code}", [])
        if fields and len(fields) > 1:
            name = str(fields[1])
            if name and name != code:
                return name
    except Exception:
        pass

    return None


# ── Sina backup source (push2/push2his are network-blocked in some networks) ──

_SINA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://finance.sina.com.cn/",
}
_SINA_BASE = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php"


def _sina_get_json(url: str, params: dict) -> Any:
    """GET a Sina json_v2 endpoint, return parsed JSON or None. Never raises.

    Sina signals failure with a non-200 status rather than an exception, so we
    ask the resilient layer to treat any non-200 as a miss (and thus a retry).
    """
    return _request_json(
        "GET", url, params=params, headers=_SINA_HEADERS, require_status_200=True
    )



def sina_market_prefix(code: str) -> str:
    """Sina market prefix: sh / sz / bj."""
    c = normalize_code(code)
    if c.startswith(("92", "43", "83", "87", "88")):
        return "bj"
    if c.startswith(("5", "6", "9")):
        return "sh"
    return "sz"


# ═══════════════════════════════════════════════════════════════════════════════
#  Eastmoney stock / fund list (replaces akshare stock_info_a_code_name etc.)
#  Primary source is now Sina Market_Center — push2 clist is network-blocked.
# ═══════════════════════════════════════════════════════════════════════════════

_stock_list_cache: dict[str, str] | None = None
_fund_list_cache: list[dict] | None = None


def sina_stock_map() -> dict[str, str]:
    """5000+ A-share name → code from Sina Market_Center (capped at 100/page)."""
    result: dict[str, str] = {}
    for page in range(1, 70):
        data = _sina_get_json(f"{_SINA_BASE}/Market_Center.getHQNodeData", {
            "page": str(page), "num": "100",
            "sort": "symbol", "asc": "1", "node": "hs_a",
        })
        if not isinstance(data, list) or not data:
            logger.debug("Stock list page %d empty, stopping", page)
            break
        for item in data:
            name = str(item.get("name", "")).strip()
            code = str(item.get("code", "")).strip()
            if name and code:
                result[name] = code
        if len(data) < 100:
            break
        if page > 1:
            time.sleep(0.1)
    return result


def _local_cache_path(filename: str) -> str:
    """Path to data/<filename> (project root, sibling of backend/)."""
    import os as _os
    return _os.path.join(
        _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(__file__))))),
        "data", filename,
    )


def _local_stock_map() -> dict[str, str]:
    """Load stock name→code from local cache file (generated offline)."""
    import json as _json
    import os as _os
    try:
        path = _local_cache_path("stock_list.json")
        if _os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return _json.load(f)
    except Exception:
        pass
    return {}


def _write_local_stock_map(mapping: dict[str, str]) -> None:
    """Write fetched stock map to data/stock_list.json (best-effort)."""
    import json as _json
    try:
        with open(_local_cache_path("stock_list.json"), "w", encoding="utf-8") as f:
            _json.dump(mapping, f, ensure_ascii=False)
        logger.info("Wrote %d stocks to data/stock_list.json", len(mapping))
    except Exception as exc:
        logger.debug("Failed to write stock cache: %s", exc)


def em_stock_map() -> dict[str, str]:
    """5000+ A-share name → code mapping (cached in memory).

    Source: Sina Market_Center (push2.eastmoney.com clist is network-blocked
    in some environments). Falls back to data/stock_list.json; a successful
    live fetch refreshes that offline cache.
    """
    global _stock_list_cache
    if _stock_list_cache is not None:
        return _stock_list_cache

    result = sina_stock_map()
    if len(result) < 1000:
        # Sina unavailable (or heavily truncated) — merge local cache under it
        result = {**_local_stock_map(), **result}
        logger.warning("Stock list from sina incomplete (%d), merged local cache", len(result))
    else:
        _write_local_stock_map(result)

    _stock_list_cache = result
    return result


def _fund_map_from_items(items: list[dict]) -> dict[str, list[dict]]:
    """name → [{code, name, type}] grouped from flat item list."""
    fund_map: dict[str, list[dict]] = {}
    for item in items:
        fund_map.setdefault(item["name"], []).append(item)
    return fund_map


def sina_fund_map() -> list[dict]:
    """ETF/LOF list [{code, name, type}] from Sina etf_hq_fund node."""
    items: list[dict] = []
    for page in range(1, 30):
        data = _sina_get_json(f"{_SINA_BASE}/Market_Center.getHQNodeData", {
            "page": str(page), "num": "100",
            "sort": "symbol", "asc": "1", "node": "etf_hq_fund",
        })
        if not isinstance(data, list) or not data:
            break
        for item in data:
            code = str(item.get("code", "")).strip()
            name = str(item.get("name", "")).strip()
            if code and name:
                # Sina has no type field; classify by exchange prefix
                ftype = "ETF" if code.startswith(("15", "51", "56", "58")) else "LOF"
                items.append({"code": code, "name": name, "type": ftype})
        if len(data) < 100:
            break
        if page > 1:
            time.sleep(0.1)
    return items


def _write_local_fund_items(items: list[dict]) -> None:
    """Write fund name→list map to data/fund_list.json (best-effort)."""
    import json as _json
    try:
        with open(_local_cache_path("fund_list.json"), "w", encoding="utf-8") as f:
            _json.dump(_fund_map_from_items(items), f, ensure_ascii=False)
        logger.info("Wrote %d funds to data/fund_list.json", len(items))
    except Exception as exc:
        logger.debug("Failed to write fund cache: %s", exc)


def em_fund_map() -> dict[str, list[dict]]:
    """Fund name → [{code, name, type}] mapping (cached).

    Source: Sina etf_hq_fund (push2 clist is network-blocked in some
    environments). Falls back to data/fund_list.json; a successful live
    fetch refreshes that offline cache.
    """
    global _fund_list_cache
    if _fund_list_cache is not None:
        return _fund_map_from_items(_fund_list_cache)

    items = sina_fund_map()
    if len(items) < 100:
        # Sina unavailable (or heavily truncated) — merge local cache under it
        fund_map = _local_fund_map()
        for item in items:
            fund_map.setdefault(item["name"], []).append(item)
        logger.warning("Fund list from sina incomplete (%d), merged local cache", len(items))
        return fund_map

    _write_local_fund_items(items)
    _fund_list_cache = items
    return _fund_map_from_items(items)


def _local_fund_map() -> dict[str, list[dict]]:
    """Load fund name→[{code, name, type}] from local cache file."""
    import json as _json
    import os as _os
    try:
        path = _local_cache_path("fund_list.json")
        if _os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return _json.load(f)
    except Exception:
        pass
    return {}


# ═══════════════════════════════════════════════════════════════════════════════
#  Eastmoney datacenter (financial reports, research, etc.)
# ═══════════════════════════════════════════════════════════════════════════════


def em_datacenter(
    report_name: str,
    columns: str = "ALL",
    *,
    filter_str: str = "",
    page_size: int = 50,
    page_number: int = 1,
    sort_columns: str = "",
    sort_types: str = "-1",
) -> dict | None:
    """Generic eastmoney datacenter API call.

    Args:
        report_name: e.g. "RPT_DMSK_FN_MAININDICATOR"
        columns: comma-separated field codes or "ALL"
        filter_str: filter expression, e.g. '(SECURITY_CODE="600519")'
        page_size: items per page
        page_number: page number
        sort_columns: column to sort by
        sort_types: -1 desc, 1 asc
    """
    params = {
        "reportName": report_name,
        "columns": columns,
        "filter": filter_str,
        "pageNumber": str(page_number),
        "pageSize": str(page_size),
        "sortTypes": sort_types,
        "sortColumns": sort_columns,
        "source": "WEB",
        "client": "WEB",
    }
    return _em_get(EM_DATACENTER, params=params, timeout=20)


# ═══════════════════════════════════════════════════════════════════════════════
#  Legacy helpers (kept for minimal compat, will phase out)
# ═══════════════════════════════════════════════════════════════════════════════


def _empty_history() -> pd.DataFrame:
    return pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume",
                                  "Amount", "Amplitude", "ChangePct", "Change", "Turnover"])


# ═══════════════════════════════════════════════════════════════════════════════
#  Tencent finance fallback (when eastmoney push2 is unreachable)
# ═══════════════════════════════════════════════════════════════════════════════

_TX_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://gu.qq.com/",
}


def _tx_market_prefix(code: str) -> str:
    """Return Tencent market prefix: sh for Shanghai, sz for Shenzhen."""
    c = normalize_code(code)
    if c.startswith(("4", "8", "92")):
        return "bj"
    return "sh" if c.startswith(("5", "6", "9")) else "sz"


def tx_kline(code: str, days: int = 400, freq: str = "d", fqt: int = 1) -> pd.DataFrame:
    """Fetch K-line from Tencent finance (fallback when eastmoney is blocked).

    Tencent provides qfqday (前复权日线), day (不复权), hfqday (后复权).
    Each bar: [date, open, close, high, low, volume]
    """
    prefix = _tx_market_prefix(code)
    freq_map = {"d": "day", "w": "week", "m": "month"}
    freq_str = freq_map.get(freq, "day")
    # Use qfq (前复权) by default, equivalent to eastmoney fqt=1
    fq_map = {0: "", 1: "qfq", 2: "hfq"}
    fq_str = fq_map[fqt]

    try:
        data = _request_json(
            "GET",
            "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
            params={"param": f"{prefix}{code},{freq_str},,,{days + 30},{fq_str}"},
            headers=_TX_HEADERS,
            timeout=15,
        )
        if data is None:
            return _empty_history()
        stock_key = f"{prefix}{code}"
        bars = (data.get("data", {}).get(stock_key, {}) or {}).get(fq_str + freq_str, [])
        if not bars:
            return _empty_history()

        rows = []
        for bar in bars:
            if len(bar) < 6:
                continue
            rows.append({
                "Date": bar[0],
                "Open": float(bar[1]),
                "Close": float(bar[2]),
                "High": float(bar[3]),
                "Low": float(bar[4]),
                "Volume": float(bar[5]),
            })
        if not rows:
            return _empty_history()

        df = pd.DataFrame(rows)
        df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
        df = df.dropna(subset=["Date"]).set_index("Date")
        # Add derived columns for compatibility
        df["Amount"] = None
        df["Amplitude"] = (df["High"] - df["Low"]) / df["Close"].shift(1) * 100
        df["ChangePct"] = df["Close"].pct_change() * 100
        df["Change"] = df["Close"].diff()
        df["Turnover"] = None
        return df.dropna(subset=["Close"])
    except Exception:
        logger.debug("Tencent K-line fetch failed for %s", code)
        return _empty_history()


def tx_realtime(code: str) -> dict:
    """Fetch realtime quote from Tencent finance.

    Returns dict compatible with em_realtime().
    Tencent quote fields for A-shares (approximate mapping):
      [0]=market, [1]=name, [2]=code, [3]=price, [4]=prev_close,
      [5]=open, [6]=volume, [31]=change%, [33]=high, [34]=low,
      [39]=PE(TTM), [45]=market_cap(亿), [46]=PB, [52]=PE(dynamic)
    """
    prefix = _tx_market_prefix(code)
    try:
        data = _request_json(
            "GET",
            "https://web.ifzq.gtimg.cn/appstock/app/minute/query",
            params={"code": f"{prefix}{code}"},
            headers=_TX_HEADERS,
            timeout=10,
        )
        if data is None:
            return {}
        stock_data = data.get("data", {}).get(f"{prefix}{code}", {})
        qt = stock_data.get("qt", {}) or stock_data
        fields = qt.get(f"{prefix}{code}", []) if isinstance(qt, dict) else []

        if not fields or len(fields) < 40 or str(fields[2]) != code:
            return {}

        def _f(i, div=1.0):
            try:
                v = float(fields[i])
                if not math.isfinite(v):
                    return None
                return round(v / div, 4) if div != 1.0 else v
            except (IndexError, ValueError, TypeError):
                return None

        return {
            "source": "腾讯财经", "as_of": quote_time(fields[30]),
            "name": str(fields[1]) if len(fields) > 1 else code,
            "price": _f(3),
            "previous_close": _f(4),
            # field[45] = 总市值(亿), field[46] = PB, field[39] = PE(TTM)
            "market_cap": _f(45) * 1e8 if _f(45) else None,
            "pe_ttm": _f(39), "pe_dynamic": _f(52), "pe_static": _f(53),
            "volume": _f(36), "amount_wan": _f(57), "float_cap_yi": _f(44),
            "category": fields[61] if len(fields) > 61 else None,
            "iopv_candidate": _f(78), "premium_candidate": _f(77),
            "pb": _f(46),
        }
    except Exception:
        logger.debug("Tencent realtime fetch failed for %s", code)
        return {}
