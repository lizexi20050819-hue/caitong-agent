"""Dimension 3 · A-share 财报 — financial metrics from eastmoney datacenter.

Data sources:
  - RPT_DMSK_FN_INCOME  → revenue, profit, margins
  - RPT_DMSK_FN_BALANCE → assets, equity, debt ratio, current ratio
  - F10 → annual cash distributions and detailed balance sheets
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

from backend.app.services.fetchers.utils import (
    _em_get, EM_DATACENTER, normalize_code, safe_fetch, today, to_num, to_yi,
)

logger = logging.getLogger(__name__)


def fetch_financials(ticker: str, current_price: float | None = None) -> dict[str, Any]:
    code = normalize_code(ticker)
    return safe_fetch(lambda: _fetch(code, current_price), default={})


def _fetch(code: str, current_price: float | None) -> dict:
    out: dict[str, Any] = {}

    # ── 1. Annual income statements (last 6 years) ─────────────────────────
    income_rows = _fetch_annual_report("RPT_DMSK_FN_INCOME", code, count=6)

    # ── 2. Annual balance sheets (last 6 years) ────────────────────────────
    balance_rows = _fetch_annual_report("RPT_DMSK_FN_BALANCE", code, count=6)

    # Build balance sheet index by REPORT_DATE
    balance_by_date: dict[str, dict] = {}
    for r in balance_rows:
        d = str(r.get("REPORT_DATE", ""))[:10]
        balance_by_date[d] = r

    if income_rows:
        # Revenue history (亿元)
        rev_history = [to_yi(r.get("TOTAL_OPERATE_INCOME")) for r in income_rows[-6:]]
        out["revenue_history"] = rev_history

        # Net profit history (亿元)
        np_history = [to_yi(r.get("PARENT_NETPROFIT")) for r in income_rows[-6:]]
        out["net_profit_history"] = np_history

        # Years
        out["financial_years"] = [
            str(r.get("REPORT_DATE", ""))[:4] for r in income_rows[-6:]
        ]

        # Revenue growth (latest year vs prior)
        if (len(rev_history) >= 2 and rev_history[-1] is not None and rev_history[-2]
                and rev_history[-2] > 0 and int(out["financial_years"][-1]) - int(out["financial_years"][-2]) == 1):
            out["revenue_growth"] = round((rev_history[-1] / rev_history[-2] - 1) * 100, 2)

        # Latest income row for margins
        latest_inc = income_rows[-1]
        latest_date = str(latest_inc.get("REPORT_DATE", ""))[:10]
        out["report_date"] = latest_date
        latest_bal = balance_by_date.get(latest_date, {})

        # Net profit margin = net profit / revenue * 100
        revenue = to_num(latest_inc.get("TOTAL_OPERATE_INCOME"))
        net_profit = to_num(latest_inc.get("PARENT_NETPROFIT"))
        if net_profit is not None and revenue and revenue > 0:
            out["net_margin"] = round(net_profit / revenue * 100, 2)

        # Gross margin = (revenue - COGS) / revenue * 100
        operate_cost = to_num(latest_inc.get("OPERATE_COST"))
        if operate_cost is not None and revenue and revenue > 0:
            out["gross_margin"] = round((revenue - operate_cost) / revenue * 100, 2)

        # ROE = net profit / shareholders' equity * 100
        equity = to_num(latest_bal.get("TOTAL_EQUITY"))
        if net_profit is not None and equity and equity > 0:
            out["roe"] = round(net_profit / equity * 100, 2)

        # ROE history (using matched balance sheet equity for each year)
        roe_history = []
        for inc in income_rows[-6:]:
            d = str(inc.get("REPORT_DATE", ""))[:10]
            bal = balance_by_date.get(d, {})
            np = to_num(inc.get("PARENT_NETPROFIT"))
            eq = to_num(bal.get("TOTAL_EQUITY"))
            roe_history.append(round(np / eq * 100, 2) if np is not None and eq and eq > 0 else None)
        if roe_history:
            out["roe_history"] = roe_history

        # Financial health from balance sheet
        health: dict[str, Any] = {}
        health["debt_ratio"] = to_num(latest_bal.get("DEBT_ASSET_RATIO"))
        if latest_bal and latest_bal.get("TOTAL_CURRENT_ASSETS") is None and latest_bal.get("CURRENT_RATIO") is not None:
            symbol = ("SH" if code.startswith(("6", "9")) else "SZ") + code
            detail = _em_get("https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/zcfzbAjaxNew",
                             params={"companyType": "4", "reportDateType": "0", "reportType": "1",
                                     "dates": latest_date, "code": symbol}, timeout=6)
            for item in (detail or {}).get("data") or []:
                if item.get("SECURITY_CODE") == code and str(item.get("REPORT_DATE"))[:10] == latest_date:
                    latest_bal = item
                    break
        assets = to_num(latest_bal.get("TOTAL_CURRENT_ASSETS"))
        liabilities = to_num(latest_bal.get("TOTAL_CURRENT_LIAB"))
        health["current_ratio"] = (round(assets / liabilities, 4)
                                   if assets is not None and liabilities and liabilities > 0 else None)
        inventory = to_num(latest_bal.get("INVENTORY"))
        health["quick_ratio"] = (round((assets - inventory) / liabilities, 4)
                                 if assets is not None and inventory is not None and liabilities and liabilities > 0
                                 else None)
        health["roa"] = None  # Could compute if needed
        health["roic"] = None  # ROE and leverage alone cannot establish ROIC.
        out["financial_health"] = health

    # ── 3. Dividend history from F10 BonusFinancing API ───────────────────
    try:
        resp_div = _em_get(
            "https://emweb.securities.eastmoney.com/PC_HSF10/BonusFinancing/PageAjax",
            params={"code": f"{'SH' if code.startswith(('5','6','9')) else 'SZ'}{code}"},
            timeout=15,
        )
        if resp_div:
            # lnfhrz = annual dividend summary, fhyx = dividend intention details
            lnfhrz = resp_div.get("lnfhrz") or []

            # Annual dividend totals (亿元)
            div_yearly = sorted(lnfhrz, key=lambda r: str(r.get("STATISTICS_YEAR", "")))
            out["dividend_years"] = [str(r.get("STATISTICS_YEAR", "")) for r in div_yearly[-6:]]
            out["dividend_amounts"] = [
                to_yi(r.get("TOTAL_DIVIDEND")) for r in div_yearly[-6:]
            ]

            year = str(today().year - 1)
            for item in div_yearly:
                if str(item.get("STATISTICS_YEAR")) == year and item.get("SECURITY_CODE") == code:
                    out["cash_year"] = year
                    out["cash_total"] = to_num(item.get("TOTAL_DIVIDEND"))
                    break
    except Exception:
        logger.debug("Dividend fetch failed, continuing without dividend data")

    # Defaults
    out.setdefault("roe_history", [])
    out.setdefault("revenue_history", [])
    out.setdefault("net_profit_history", [])
    out.setdefault("financial_years", [])
    out.setdefault("revenue_growth", None)
    out.setdefault("roe", None)
    out.setdefault("net_margin", None)
    out.setdefault("gross_margin", None)
    out.setdefault("financial_health", {})
    out.setdefault("dividend_years", [])
    out.setdefault("dividend_amounts", [])
    out.setdefault("dividend_yields", [])
    out["_status"] = "ok"
    return out


def _fetch_annual_report(report_name: str, code: str, count: int = 6) -> list[dict]:
    """Fetch annual (年报) reports from eastmoney datacenter, ordered by date ascending.

    Uses DATE_TYPE_CODE="001" to filter to annual reports only.
    Requests descending by date and reverses to get chronological order.
    """
    resp = _em_get(EM_DATACENTER, params={
        "reportName": report_name,
        "columns": "ALL",
        "filter": f'(SECURITY_CODE="{code}")(DATE_TYPE_CODE="001")',
        "pageNumber": "1",
        "pageSize": str(count + 2),
        "sortTypes": "-1",           # descending to get most recent first
        "sortColumns": "REPORT_DATE",
        "source": "WEB",
        "client": "WEB",
    })
    if resp and resp.get("success"):
        rows = (resp.get("result") or {}).get("data") or []
        annual = {}
        for row in rows:
            try:
                period = date.fromisoformat(str(row.get("REPORT_DATE"))[:10])
            except ValueError:
                continue
            if (period.month, period.day) == (12, 31) and period < today() and str(row.get("SECURITY_CODE", code)) == code:
                annual.setdefault(period, row)
        return [annual[p] for p in sorted(annual)[-count:]]
    return []
