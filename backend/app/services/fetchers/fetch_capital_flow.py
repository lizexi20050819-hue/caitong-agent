"""Dimension 12 · A-share 资金流向 — 北向 / 融资融券 / 大宗 / 解禁.

Data sourced directly from eastmoney HTTP APIs.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

from backend.app.services.fetchers.utils import (
    _em_get, EM_DATACENTER, EM_PUSH2_HIS, EM_UT,
    eastmoney_secid, normalize_code, safe_fetch, to_num,
)

logger = logging.getLogger(__name__)


def fetch_capital_flow(ticker: str) -> dict[str, Any]:
    code = normalize_code(ticker)
    return safe_fetch(lambda: _fetch(code), default={})


def _fetch(code: str) -> dict:
    out: dict[str, Any] = {}

    _fill_northbound(out, code)
    _fill_margin(out, code)
    _fill_block_trades(out, code)
    _fill_restricted_shares(out, code)

    out["_status"] = "ok"
    return out


# ── 北向资金 ─────────────────────────────────────────────────────────────────

def _fill_northbound(out: dict, code: str) -> None:
    nb: dict[str, Any] = {"hold_shares": None, "hold_pct": None, "hold_mcap": None,
                          "net_buy_5d": None, "net_buy_20d": None, "trend": "无数据"}
    try:
        # Northbound holdings from eastmoney datacenter
        filter_str = (
            f'(SECURITY_CODE="{code}")'
            f'(END_DATE>\'{date.today().replace(day=1).strftime("%Y-%m-%d")}\')'
        )
        resp = _em_get(EM_DATACENTER, params={
            "reportName": "RPT_HK_HOLD_INFO",
            "columns": "ALL",
            "filter": filter_str,
            "pageNumber": "1",
            "pageSize": "30",
            "sortTypes": "-1",
            "sortColumns": "END_DATE",
            "source": "WEB",
            "client": "WEB",
        })
        if resp and resp.get("success"):
            rows = (resp.get("result") or {}).get("data") or []
            if rows:
                latest = rows[0]
                nb["hold_shares"] = to_num(latest.get("HOLD_NUM"))
                nb["hold_pct"] = to_num(latest.get("HOLD_RATIO"))
                nb["hold_mcap"] = to_num(latest.get("HOLD_VAL"))

                # Calculate net buy from recent changes
                changes = [to_num(r.get("NET_BUY") or 0) or 0 for r in rows[:20]]
                nb["net_buy_5d"] = round(sum(changes[:5]), 2)
                nb["net_buy_20d"] = round(sum(changes), 2)

                # Trend from share count changes
                shares = [to_num(r.get("HOLD_NUM") or 0) or 0 for r in rows[:10]]
                if len(shares) >= 2 and shares[0] and shares[-1]:
                    if shares[0] > shares[-1] * 1.05:
                        nb["trend"] = "持续加仓"
                    elif shares[0] < shares[-1] * 0.95:
                        nb["trend"] = "持续减仓"
                    else:
                        nb["trend"] = "窄幅震荡"
    except Exception:
        logger.debug("Northbound fetch failed for %s", code)

    out["northbound"] = nb


# ── 融资融券 ─────────────────────────────────────────────────────────────────

def _fill_margin(out: dict, code: str) -> None:
    margin: dict[str, Any] = {"fin_balance": None, "margin_balance": None, "trend": "无数据"}
    try:
        today_str = date.today().strftime("%Y-%m-%d")
        resp = _em_get(EM_DATACENTER, params={
            "reportName": "RPT_MARGIN_DETAIL",
            "columns": "ALL",
            "filter": f'(SECURITY_CODE="{code}")(TRADE_DATE=\'{today_str}\')',
            "pageNumber": "1",
            "pageSize": "5",
            "sortTypes": "-1",
            "sortColumns": "TRADE_DATE",
            "source": "WEB",
            "client": "WEB",
        })
        if resp and resp.get("success"):
            rows = (resp.get("result") or {}).get("data") or []
            if rows:
                r = rows[0]
                margin["fin_balance"] = to_num(r.get("FIN_BALANCE"))
                margin["margin_balance"] = to_num(r.get("MARGIN_BALANCE"))
    except Exception:
        logger.debug("Margin fetch failed for %s", code)

    out["margin"] = margin


# ── 大宗交易 ─────────────────────────────────────────────────────────────────

def _fill_block_trades(out: dict, code: str) -> None:
    year = date.today().year
    try:
        resp = _em_get(EM_DATACENTER, params={
            "reportName": "RPT_BLOCK_TRADE",
            "columns": "ALL",
            "filter": f'(SECURITY_CODE="{code}")(TRADE_DATE>=\'{year}-01-01\')',
            "pageNumber": "1",
            "pageSize": "20",
            "sortTypes": "-1",
            "sortColumns": "TRADE_DATE",
            "source": "WEB",
            "client": "WEB",
        })
        if resp and resp.get("success"):
            rows = (resp.get("result") or {}).get("data") or []
            trades = []
            for r in rows[:10]:
                trades.append({
                    "date": str(r.get("TRADE_DATE", "")),
                    "price": to_num(r.get("TRADE_PRICE")),
                    "volume": to_num(r.get("TRADE_AMT")),
                    "premium_pct": to_num(r.get("PREMIUM_RATIO")),
                })
            premiums = [t["premium_pct"] for t in trades if t["premium_pct"] is not None]
            out["block_trades"] = {
                "count_60d": len(rows),
                "recent_trades": trades[:5],
                "avg_premium_pct": round(sum(premiums) / len(premiums), 2) if premiums else None,
            }
            return
    except Exception:
        logger.debug("Block trades fetch failed for %s", code)

    out["block_trades"] = {"count_60d": 0, "recent_trades": [], "avg_premium_pct": None}


# ── 限售解禁 ─────────────────────────────────────────────────────────────────

def _fill_restricted_shares(out: dict, code: str) -> None:
    try:
        resp = _em_get(EM_DATACENTER, params={
            "reportName": "RPT_RESTRICTED_SHARES",
            "columns": "ALL",
            "filter": f'(SECURITY_CODE="{code}")',
            "pageNumber": "1",
            "pageSize": "10",
            "sortTypes": "1",
            "sortColumns": "RELEASE_DATE",
            "source": "WEB",
            "client": "WEB",
        })
        if resp and resp.get("success"):
            rows = (resp.get("result") or {}).get("data") or []
            upcoming = []
            for r in rows[:5]:
                upcoming.append({
                    "date": str(r.get("RELEASE_DATE", "")),
                    "shares": to_num(r.get("RELEASE_SHARES")),
                    "pct_of_float": to_num(r.get("RELEASE_RATIO")),
                })
            out["restricted_shares"] = {"upcoming_count": len(rows), "upcoming_list": upcoming}
            return
    except Exception:
        logger.debug("Restricted shares fetch failed for %s", code)

    out["restricted_shares"] = {"upcoming_count": 0, "upcoming_list": []}
