"""Dimension 5 · A-share 估值 — computed from eastmoney K-line data.

PE/PB 5-year percentile derived from eastmoney push2 K-line
(which includes peTTM / pbMRQ fields per bar).
"""

from __future__ import annotations

import logging
from typing import Any

import pandas as pd

from backend.app.services.fetchers.utils import (
    em_kline,
    normalize_code,
    safe_fetch,
    to_num,
)

logger = logging.getLogger(__name__)


def fetch_valuation(
    ticker: str,
    market_cap: float | None = None,
    latest_revenue: float | None = None,
    revenue_growth: float | None = None,
    net_profit_growth: float | None = None,
) -> dict[str, Any]:
    """Compute all valuation metrics locally.

    Args:
        ticker: stock code
        market_cap: 总市值（亿）, from snapshot
        latest_revenue: 最新年度营收（亿）, from financials
        revenue_growth: 营收增速(%), from financials
        net_profit_growth: 净利润增速(%), from financials (optional)
    """
    code = normalize_code(ticker)
    return safe_fetch(
        lambda: _compute(code, market_cap, latest_revenue, revenue_growth, net_profit_growth),
        default={},
    )


def _compute(
    code: str,
    market_cap: float | None,
    latest_revenue: float | None,
    revenue_growth: float | None,
    net_profit_growth: float | None,
) -> dict:
    out: dict[str, Any] = {}

    # ── 1. PE / PB + 5-year percentile from eastmoney K-line ─────────
    _fill_em_pe_pb(out, code)

    # ── 2. PS(TTM) = market_cap / revenue ────────────────────────────────
    pe_ttm = out.get("pe_ttm")
    if market_cap and latest_revenue and latest_revenue > 0:
        out["ps_ttm"] = round(market_cap / latest_revenue, 2)

    # ── 3. PEG = PE / growth_rate ────────────────────────────────────────
    growth = revenue_growth or net_profit_growth
    if pe_ttm and growth and growth > 0:
        out["peg"] = round(pe_ttm / growth, 2)
    elif pe_ttm and growth and growth <= 0:
        out["peg"] = None  # negative growth → PEG meaningless

    # ── 4. PE dynamic/static are same as TTM from eastmoney ────────────────
    if pe_ttm:
        out["pe_dynamic"] = pe_ttm
        out["pe_static"] = pe_ttm

    out["_status"] = "ok"
    return out


def _fill_em_pe_pb(out: dict, code: str) -> None:
    """PE, PB from eastmoney realtime snapshot.

    Historical percentile is computed from daily PE/PB data in K-line when
    available (field availability varies by API version).
    """
    try:
        from backend.app.services.fetchers.utils import em_realtime

        # Get current PE/PB from realtime snapshot (reliable)
        rt = em_realtime(code)
        out.update({key: rt.get(key) for key in ("as_of", "warning", "source")})
        pe_raw = rt.get("pe_ttm")
        pb_raw = rt.get("pb")
        if pe_raw and pe_raw > 0:
            out["pe_ttm"] = pe_raw
        if pb_raw and pb_raw > 0:
            out["pb"] = pb_raw

        # Try K-line for historical PE/PB percentile (best-effort)
        df = em_kline(code, days=365 * 5 + 30, freq="d", fqt=1)
        if df.empty:
            return

        pe_cur = out.get("pe_ttm")
        if pe_cur and "peTTM" in df.columns:
            pe_series = df["peTTM"].apply(to_num).dropna()
            if len(pe_series) > 0:
                rank = (pe_series < pe_cur).sum()
                out["pe_historical_percentile"] = round(rank / len(pe_series) * 100, 1)
                out["pe_5y_min"] = round(float(pe_series.min()), 2)
                out["pe_5y_max"] = round(float(pe_series.max()), 2)
                out["pe_5y_median"] = round(float(pe_series.median()), 2)

        pb_cur = out.get("pb")
        if pb_cur and "pbMRQ" in df.columns:
            pb_series = df["pbMRQ"].apply(to_num).dropna()
            if len(pb_series) > 0:
                rank = (pb_series < pb_cur).sum()
                out["pb_historical_percentile"] = round(rank / len(pb_series) * 100, 1)
                out["pb_5y_min"] = round(float(pb_series.min()), 2)
                out["pb_5y_max"] = round(float(pb_series.max()), 2)
                out["pb_5y_median"] = round(float(pb_series.median()), 2)
    except Exception as exc:
        out["_valuation_error"] = str(exc)[:200]
