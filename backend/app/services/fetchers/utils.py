"""Shared utilities for all A-share fetchers.

All data is sourced directly from 东方财富 (Eastmoney) HTTP APIs —
no akshare / baostock dependency.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import date, timedelta
from typing import Any

import pandas as pd
import requests

logger = logging.getLogger(__name__)

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://quote.eastmoney.com/",
}
_TIMEOUT = 15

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
)


def _patch_proxy_for_finance() -> None:
    """Disable system proxy for all Chinese financial data domains."""
    existing = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if _FINANCIAL_DOMAINS.strip() not in existing:
        new_no_proxy = f"{existing},{_FINANCIAL_DOMAINS}" if existing else _FINANCIAL_DOMAINS
        os.environ["NO_PROXY"] = new_no_proxy
        os.environ["no_proxy"] = new_no_proxy
        for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            val = os.environ.get(var, "")
            if "socks" in val.lower():
                os.environ.pop(var, None)
                logger.info("Removed SOCKS proxy env var: %s=%s", var, val)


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
# f43=latest, f44=high, f45=low(pre close?), f57=code, f58=name,
# f116=total mkt cap, f162=pe_ttm, f167=pb, f170=volume ratio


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
        if pd.isna(v):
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
    market = "1" if c.startswith(("5", "6", "9")) else "0"
    return f"{market}.{c}"


# ── date helpers ─────────────────────────────────────────────────────────────

_TODAY = date.today()
_YEAR = _TODAY.year


def recent_years(n: int = 6) -> list[int]:
    """Last n fiscal years."""
    end = _YEAR - 1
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


def _em_get(url: str, params: dict | None = None, timeout: int = _TIMEOUT) -> dict | None:
    """GET an eastmoney API, return parsed JSON data or None on failure."""
    try:
        r = requests.get(
            url,
            params=params or {},
            headers=_HEADERS,
            timeout=timeout,
            proxies={"http": None, "https": None},
        )
        r.raise_for_status()
        return r.json()
    except Exception:
        logger.debug("eastmoney request failed: %s", url[:120])
        return None


def _em_post(url: str, json_data: dict | None = None, timeout: int = _TIMEOUT) -> dict | None:
    """POST to an eastmoney API, return parsed JSON data or None on failure."""
    try:
        r = requests.post(
            url,
            json=json_data or {},
            headers=_HEADERS,
            timeout=timeout,
            proxies={"http": None, "https": None},
        )
        r.raise_for_status()
        return r.json()
    except Exception:
        logger.debug("eastmoney POST failed: %s", url[:120])
        return None


# ═══════════════════════════════════════════════════════════════════════════════
#  Eastmoney K-line (replaces baostock)
# ═══════════════════════════════════════════════════════════════════════════════

# push2 K-line fields: date, open, close, high, low, volume, amount,
# amplitude, change%, change, turnover%
# NOTE: f116 (MarketCap), f162 (peTTM), f167 (pb) were removed by eastmoney;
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

    end = _TODAY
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
        if data is not None:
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
    return df


def em_realtime(code: str) -> dict:
    """Eastmoney push2 real-time snapshot + Tencent fallback.

    Returns dict with keys: name, price, previous_close, market_cap, pe_ttm, pb.
    """
    result = {}
    # Try eastmoney first
    try:
        secid = eastmoney_secid(code)
        fields = "f57,f58,f43,f44,f45,f116,f162,f167"
        params = {"secid": secid, "fields": fields, "ut": EM_UT}
        resp = _em_get(f"{EM_PUSH2}/stock/get", params=params)
        data = (resp or {}).get("data") or {}
        result = {
            "name": data.get("f58", code),
            "price": _em_parse_num(data.get("f43"), divisor=100.0),
            "previous_close": _em_parse_num(data.get("f45"), divisor=100.0),
            "market_cap": to_num(data.get("f116")),
            "pe_ttm": (lambda v: round(v / 100, 2) if v else None)(to_num(data.get("f162"))),
            "pb": (lambda v: round(v / 100, 2) if v else None)(to_num(data.get("f167"))),
        }
        # If we got a price, eastmoney worked — return it
        if result.get("price"):
            return result
    except Exception:
        pass

    # Fallback to Tencent
    tx = tx_realtime(code)
    if tx and tx.get("price"):
        return tx
    return result or tx or {}


def _em_parse_num(raw, divisor: float = 1.0) -> float | None:
    """Parse eastmoney scaled number."""
    try:
        v = float(raw)
        if divisor != 1.0 and v > 10000:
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
        resp = requests.get(
            "https://web.ifzq.gtimg.cn/appstock/app/minute/query",
            params={"code": f"{prefix}{code}"},
            headers=_TX_HEADERS,
            timeout=10,
            proxies={"http": None, "https": None},
        )
        data = resp.json()
        fields = (data.get("data", {}).get(f"{prefix}{code}", {}) or {}).get("qt", {}).get(f"{prefix}{code}", [])
        if fields and len(fields) > 1:
            name = str(fields[1])
            if name and name != code:
                return name
    except Exception:
        pass

    return None


# ═══════════════════════════════════════════════════════════════════════════════
#  Eastmoney stock / fund list (replaces akshare stock_info_a_code_name etc.)
# ═══════════════════════════════════════════════════════════════════════════════

_stock_list_cache: dict[str, str] | None = None
_fund_list_cache: list[dict] | None = None


def em_stock_map() -> dict[str, str]:
    """5000+ A-share name → code mapping (cached in memory)."""
    global _stock_list_cache
    if _stock_list_cache is not None:
        return _stock_list_cache

    result: dict[str, str] = {}
    try:
        # API caps pz at 100 regardless of requested size — we need ~56 pages
        # for 5533 stocks. Fetch 60 to be safe, with a short delay to avoid
        # triggering eastmoney anti-scraping rate limits.
        total_count = None
        for page in range(1, 61):
            params = {
                "pn": str(page), "pz": "100",
                "po": "1", "np": "1",
                "ut": "bd1d9ddb04089700cf9c27f6f7426281",
                "fltt": "2", "invt": "2",
                "fid": "f3",
                "fs": "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23",
                "fields": "f12,f14",
            }
            # Retry up to 2 times on failure (rate limiting, transient errors)
            resp = None
            for attempt in range(2):
                resp = _em_get(f"{EM_PUSH2}/clist/get", params=params)
                if resp is not None:
                    break
                time.sleep(0.5)
            if resp is None:
                logger.debug("Stock list page %d failed after retries, stopping", page)
                break
            data = resp.get("data") or {}
            if total_count is None:
                total_count = data.get("total", 0)
            items = data.get("diff") or []
            if not items:
                break
            for item in items:
                name = str(item.get("f14", "")).strip()
                code = str(item.get("f12", "")).strip()
                if name and code:
                    result[name] = code
            # Stop if we've fetched all known stocks
            if total_count and len(result) >= total_count:
                break
            # Small delay between pages to avoid rate limiting
            if page > 1:
                time.sleep(0.1)
    except Exception:
        logger.warning("Failed to load stock list from eastmoney")
        _stock_list_cache = {}
        return _stock_list_cache

    # If eastmoney push2 returned too few entries, try local file cache
    if len(result) < 1000:
        local = _local_stock_map()
        if local:
            # Merge: local as base, API results take precedence
            result = {**local, **result}

    _stock_list_cache = result
    return result


def _local_stock_map() -> dict[str, str]:
    """Load stock name→code from local cache file (generated offline)."""
    import json as _json
    import os as _os
    try:
        path = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(__file__))))), "data", "stock_list.json")
        if _os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return _json.load(f)
    except Exception:
        pass
    return {}


def em_fund_map() -> dict[str, list[dict]]:
    """Fund name → [{code, name, type}] mapping from eastmoney (cached)."""
    global _fund_list_cache
    if _fund_list_cache is not None:
        fund_map: dict[str, list[dict]] = {}
        for item in _fund_list_cache:
            name = item["name"]
            fund_map.setdefault(name, []).append(item)
        return fund_map

    items: list[dict] = []
    try:
        # Eastmoney fund list API — pz capped at 100, need ~16 pages for ~1500 funds
        total_count = None
        for page in range(1, 21):
            params = {
                "pn": str(page), "pz": "100",
                "po": "1", "np": "1",
                "ut": "bd1d9ddb04089700cf9c27f6f7426281",
                "fltt": "2", "invt": "2",
                "fid": "f3",
                "fs": "b:MK0021,b:MK0022,b:MK0023,b:MK0024",  # ETF, LOF, etc.
                "fields": "f12,f14,f3",  # code, name, type
            }
            resp = _em_get(f"{EM_PUSH2}/clist/get", params=params)
            if resp is None:
                break
            data = resp.get("data") or {}
            if total_count is None:
                total_count = data.get("total", 0)
            data_items = data.get("diff") or []
            if not data_items:
                break
            for item in data_items:
                code = str(item.get("f12", "")).strip()
                name = str(item.get("f14", "")).strip()
                ftype = str(item.get("f3", "")).strip()
                if code and name:
                    items.append({"code": code, "name": name, "type": ftype})
            if total_count and len(items) >= total_count:
                break
    except Exception:
        logger.warning("Failed to load fund list from eastmoney")

    _fund_list_cache = items
    fund_map: dict[str, list[dict]] = {}
    for item in items:
        name = item["name"]
        fund_map.setdefault(name, []).append(item)

    # Fallback to local file if push2 returned too few results
    if len(fund_map) < 100:
        local = _local_fund_map()
        if local:
            fund_map = {**local, **fund_map}

    return fund_map


def _local_fund_map() -> dict[str, list[dict]]:
    """Load fund name→[{code, name, type}] from local cache file."""
    import json as _json
    import os as _os
    try:
        path = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(__file__))))), "data", "fund_list.json")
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
    fq_map = {0: freq_str, 1: f"qfq{freq_str}", 2: f"hfq{freq_str}"}
    fq_str = fq_map.get(fqt, f"qfq{freq_str}")

    try:
        resp = requests.get(
            "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
            params={"param": f"{prefix}{code},{freq_str},,,{days + 30},{fq_str}"},
            headers=_TX_HEADERS,
            timeout=15,
            proxies={"http": None, "https": None},
        )
        resp.raise_for_status()
        data = resp.json()
        stock_key = f"{prefix}{code}"
        # Tencent always returns bars under freq_str key (day/week/month),
        # regardless of the fq_type param used in the request
        bars = (data.get("data", {}).get(stock_key, {}) or {}).get(freq_str, []) or []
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
      [39]=PE(dynamic), [43]=market_cap(亿), [45]=PB, [51]=PE(TTM)
    """
    prefix = _tx_market_prefix(code)
    try:
        resp = requests.get(
            "https://web.ifzq.gtimg.cn/appstock/app/minute/query",
            params={"code": f"{prefix}{code}"},
            headers=_TX_HEADERS,
            timeout=10,
            proxies={"http": None, "https": None},
        )
        resp.raise_for_status()
        data = resp.json()
        stock_data = data.get("data", {}).get(f"{prefix}{code}", {})
        qt = stock_data.get("qt", {}) or stock_data
        fields = qt.get(f"{prefix}{code}", []) if isinstance(qt, dict) else []

        if not fields or len(fields) < 40:
            return {}

        def _f(i, div=1.0):
            try:
                v = float(fields[i])
                return round(v / div, 4) if div != 1.0 else v
            except (IndexError, ValueError, TypeError):
                return None

        return {
            "name": str(fields[1]) if len(fields) > 1 else code,
            "price": _f(3),
            "previous_close": _f(4),
            # field[44] = 总市值(亿), field[46] = PB, field[52] = PE(TTM)
            "market_cap": _f(44) * 1e8 if _f(44) else None,
            "pe_ttm": _f(52),
            "pb": _f(46),
        }
    except Exception:
        logger.debug("Tencent realtime fetch failed for %s", code)
        return {}
