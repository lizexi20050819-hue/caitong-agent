"""Dimension 21 · A-share 机构持仓 — 基金 / 十大流通股东."""

from __future__ import annotations

import logging
from typing import Any

from backend.app.services.fetchers.utils import (
    _em_get, EM_DATACENTER, normalize_code, safe_fetch, to_num,
)

logger = logging.getLogger(__name__)


def fetch_fund_holders(ticker: str) -> dict[str, Any]:
    code = normalize_code(ticker)
    return safe_fetch(lambda: _fetch(code), default={})


def _fetch(code: str) -> dict:
    out: dict[str, Any] = {}

    # 1. 基金持仓 from eastmoney datacenter
    funds = []
    resp_fund = _em_get(EM_DATACENTER, params={
        "reportName": "RPT_FUND_HOLD_DETAIL",
        "columns": "ALL",
        "filter": f'(SECURITY_CODE="{code}")',
        "pageNumber": "1",
        "pageSize": "50",
        "sortTypes": "-1",
        "sortColumns": "HOLD_VAL",
        "source": "WEB",
        "client": "WEB",
    })
    if resp_fund and resp_fund.get("success"):
        for item in (resp_fund.get("result") or {}).get("data") or []:
            funds.append({
                "fund_name": str(item.get("FUND_NAME", "")),
                "fund_code": str(item.get("FUND_CODE", "")),
                "shares": to_num(item.get("HOLD_NUM")),
                "market_value": to_num(item.get("HOLD_VAL")),
            })
    funds.sort(key=lambda f: f.get("market_value") or 0, reverse=True)
    out["fund_holdings"] = {"total_funds": len(funds), "top_holdings": funds[:20]}

    # 2. 管理层持股 from eastmoney datacenter
    out["top10_holders"] = []
    resp_mgmt = _em_get(EM_DATACENTER, params={
        "reportName": "RPT_MANAGEMENT_HOLD",
        "columns": "ALL",
        "filter": f'(SECURITY_CODE="{code}")',
        "pageNumber": "1",
        "pageSize": "10",
        "sortTypes": "-1",
        "sortColumns": "HOLD_NUM",
        "source": "WEB",
        "client": "WEB",
    })
    if resp_mgmt and resp_mgmt.get("success"):
        for item in (resp_mgmt.get("result") or {}).get("data") or []:
            out["top10_holders"].append({
                "name": str(item.get("HOLDER_NAME", "")),
                "position": str(item.get("POSITION", "")),
                "shares": to_num(item.get("HOLD_NUM")),
            })

    # 3. 十大流通股东
    out["top10_float_holders"] = []

    # 4. 股东户数趋势 from eastmoney datacenter
    sc: dict[str, Any] = {"current": None, "history": [], "trend": "无数据"}
    resp_sh = _em_get(EM_DATACENTER, params={
        "reportName": "RPT_SHAREHOLDER_COUNT",
        "columns": "ALL",
        "filter": f'(SECURITY_CODE="{code}")',
        "pageNumber": "1",
        "pageSize": "10",
        "sortTypes": "-1",
        "sortColumns": "END_DATE",
        "source": "WEB",
        "client": "WEB",
    })
    if resp_sh and resp_sh.get("success"):
        items = (resp_sh.get("result") or {}).get("data") or []
        if items:
            counts = [to_num(it.get("HOLDER_NUM")) for it in items]
            dates = [str(it.get("END_DATE", "")) for it in items]
            sc["current"] = counts[0]
            sc["history"] = [{"date": d, "count": c} for d, c in zip(dates, counts)]
            if len(counts) >= 2 and counts[0] and counts[-1]:
                if counts[0] < counts[-1] * 0.9:
                    sc["trend"] = "筹码集中"
                elif counts[0] > counts[-1] * 1.1:
                    sc["trend"] = "筹码分散"
                else:
                    sc["trend"] = "基本稳定"
    out["shareholder_count"] = sc
    out["_status"] = "ok"
    return out
