"""A-share market data: eastmoney K-line + real-time snapshot.

Quotes from Eastmoney and Tencent, with dated historical closes as a fallback.
No baostock / akshare dependency.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd

from backend.app.models import MarketSnapshot
from backend.app.services.fetchers.utils import (
    em_kline,
    em_realtime,
    em_stock_name,
    normalize_code,
    to_num,
)

# ── public API ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class MarketData:
    snapshot: MarketSnapshot
    history: pd.DataFrame


def fetch_market_data(raw_ticker: str, period: str = "1y") -> MarketData:
    """Fetch A-share market data: eastmoney K-line + real-time snapshot."""
    code = normalize_code(raw_ticker)

    # Fetch hundreds of bars only when needed for a dated fallback.
    history = pd.DataFrame()
    # 2. eastmoney real-time snapshot (best-effort)
    realtime = em_realtime(code)

    # 3. derive snapshot
    latest_price = realtime.get("price")
    source = realtime.get("source")
    as_of = realtime.get("as_of")
    warning = realtime.get("warning")
    if realtime.get("static_source"):
        warning = "同日同价静态市盈率来自" + realtime["static_source"]
    previous_close = realtime.get("previous_close")
    if latest_price is None:
        history = em_kline(code, days=430, freq="d", fqt=1)
    if latest_price is None and "Close" in history and not history.empty:
        latest_price = _last_float(history["Close"])
        previous_close = _second_last_float(history["Close"])
        as_of = str(history.index[-1])[:10]
        source = history.attrs.get("source", "历史行情")
        warning = "；".join(filter(None, [warning, "仅有历史复权收盘价，不可当作实时行情"]))
    if previous_close is not None and previous_close <= 0:
        previous_close = None

    daily_change_pct = None
    if latest_price and previous_close and previous_close != 0:
        daily_change_pct = round((latest_price / previous_close - 1) * 100, 2)

    pe_ttm = realtime.get("pe_ttm")
    pb = realtime.get("pb")

    # name priority: realtime > K-line lookup > code
    name = realtime.get("name") or em_stock_name(code) or code
    if name and name.isdigit():
        name = code

    snapshot = MarketSnapshot(
        input_ticker=raw_ticker,
        resolved_ticker=f"{code}.BJ" if code.startswith(("4", "8", "92")) else f"{code}.{'SS' if code.startswith(('5','6','9')) else 'SZ'}",
        name=name,
        latest_price=latest_price,
        previous_close=previous_close,
        daily_change_pct=daily_change_pct,
        market_cap=realtime.get("market_cap"),
        pe_ttm=pe_ttm, pe_dynamic=realtime.get("pe_dynamic"), pe_static=realtime.get("pe_static"),
        pb=pb,
        roe=None,
        data_points=len(history), price_source=source, as_of=as_of, warning=warning,
    )
    return MarketData(snapshot=snapshot, history=history)


# ── helpers ──────────────────────────────────────────────────────────────────


def _last_float(series: pd.Series) -> float | None:
    if series.empty:
        return None
    return to_num(series.dropna().iloc[-1])


def _second_last_float(series: pd.Series) -> float | None:
    cleaned = series.dropna()
    if len(cleaned) < 2:
        return None
    return to_num(cleaned.iloc[-2])
