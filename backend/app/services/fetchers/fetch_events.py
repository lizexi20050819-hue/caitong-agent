"""Dimension 15 · A-share 事件催化剂 — 分红 / 限售解禁 / 公告."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from backend.app.services.fetchers.utils import (
    _em_get, EM_DATACENTER, normalize_code, safe_fetch,
)

logger = logging.getLogger(__name__)


def fetch_events(ticker: str) -> dict[str, Any]:
    code = normalize_code(ticker)
    return safe_fetch(lambda: _fetch(code), default={})


def _fetch(code: str) -> dict:
    out: dict[str, Any] = {"upcoming": [], "past_recent": []}

    today = date.today()

    # 1. Dividend history from eastmoney datacenter
    resp_div = _em_get(EM_DATACENTER, params={
        "reportName": "RPT_DIVIDEND_HISTORY",
        "columns": "ALL",
        "filter": f'(SECURITY_CODE="{code}")',
        "pageNumber": "1",
        "pageSize": "5",
        "sortTypes": "-1",
        "sortColumns": "DIVIDEND_YEAR",
        "source": "WEB",
        "client": "WEB",
    })
    if resp_div and resp_div.get("success"):
        for item in (resp_div.get("result") or {}).get("data") or []:
            plan_date = str(item.get("PLAN_DATE", item.get("EX_DIVIDEND_DATE", "")))
            if plan_date and plan_date >= today.strftime("%Y%m%d"):
                out["upcoming"].append({
                    "date": plan_date,
                    "event": f"分红: {item.get('DIVIDEND_PLAN', '—')}",
                    "impact": "medium",
                    "days_away": None,
                })

    # 2. Notices from eastmoney datacenter
    resp_notice = _em_get(EM_DATACENTER, params={
        "reportName": "RPT_NOTICE_INFO",
        "columns": "ALL",
        "filter": f'(SECURITY_CODE="{code}")',
        "pageNumber": "1",
        "pageSize": "10",
        "sortTypes": "-1",
        "sortColumns": "NOTICE_DATE",
        "source": "WEB",
        "client": "WEB",
    })
    if resp_notice and resp_notice.get("success"):
        for item in (resp_notice.get("result") or {}).get("data") or []:
            title = str(item.get("NOTICE_TITLE", ""))
            notice_date = str(item.get("NOTICE_DATE", ""))
            impact = "low"
            if any(kw in title for kw in ["年报", "中报", "季报", "解禁", "增发", "重组", "并购"]):
                impact = "high"
            elif any(kw in title for kw in ["股东大会", "分红", "除权", "业绩预告", "回购"]):
                impact = "medium"
            out["upcoming"].append({
                "date": notice_date,
                "event": title[:100],
                "impact": impact,
                "days_away": None,
            })

    # 3. Restricted shares release from eastmoney datacenter
    resp_rs = _em_get(EM_DATACENTER, params={
        "reportName": "RPT_RESTRICTED_SHARES",
        "columns": "ALL",
        "filter": f'(SECURITY_CODE="{code}")',
        "pageNumber": "1",
        "pageSize": "20",
        "sortTypes": "1",
        "sortColumns": "RELEASE_DATE",
        "source": "WEB",
        "client": "WEB",
    })
    if resp_rs and resp_rs.get("success"):
        for item in (resp_rs.get("result") or {}).get("data") or []:
            rel_date = str(item.get("RELEASE_DATE", ""))
            try:
                rd = date.fromisoformat(rel_date[:10])
                days = (rd - today).days
            except (ValueError, TypeError):
                days = None
            if days is not None and days >= 0:
                out["upcoming"].append({
                    "date": rel_date,
                    "event": f"限售解禁: {item.get('RELEASE_SHARES', '—')} 股",
                    "impact": "high",
                    "days_away": days,
                })

    # Sort by days_away
    out["upcoming"].sort(
        key=lambda e: e.get("days_away") if e.get("days_away") is not None else 999
    )
    out["_status"] = "ok"
    return out
