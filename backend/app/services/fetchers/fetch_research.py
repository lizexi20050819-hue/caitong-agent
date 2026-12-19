"""Dimension 16 · A-share 研报汇总 — 券商评级 + 盈利预测."""

from __future__ import annotations

import logging
from typing import Any

from backend.app.services.fetchers.utils import (
    _em_get, EM_DATACENTER, normalize_code, safe_fetch, to_num,
)

logger = logging.getLogger(__name__)

RATINGS_CN = {"买入": "buy", "增持": "overweight", "中性": "hold", "减持": "underweight", "卖出": "sell"}


def fetch_research(ticker: str) -> dict[str, Any]:
    code = normalize_code(ticker)
    return safe_fetch(lambda: _fetch(code), default={})


def _fetch(code: str) -> dict:
    out: dict[str, Any] = {}

    # ── 研报列表 from eastmoney datacenter ─────────────────────────────────
    reports = []
    resp = _em_get(EM_DATACENTER, params={
        "reportName": "RPT_STOCK_RESEARCH",
        "columns": "ALL",
        "filter": f'(SECURITY_CODE="{code}")',
        "pageNumber": "1",
        "pageSize": "20",
        "sortTypes": "-1",
        "sortColumns": "PUB_DATE",
        "source": "WEB",
        "client": "WEB",
    })
    if resp and resp.get("success"):
        for item in (resp.get("result") or {}).get("data") or []:
            raw_rating = str(item.get("RATING", ""))
            reports.append({
                "date": str(item.get("PUB_DATE", ""))[:10],
                "institution": str(item.get("ORG_NAME", "")),
                "analyst": str(item.get("ANALYST_NAME", "")),
                "rating": RATINGS_CN.get(raw_rating, raw_rating),
                "rating_raw": raw_rating,
                "title": str(item.get("REPORT_TITLE", ""))[:100],
                "eps_2026": to_num(item.get("EPS_2026") or item.get("FORECAST_EPS1")),
                "eps_2027": to_num(item.get("EPS_2027") or item.get("FORECAST_EPS2")),
                "eps_2028": to_num(item.get("EPS_2028") or item.get("FORECAST_EPS3")),
            })
    out["reports"] = reports
    out["reports_available"] = bool(resp and resp.get("success"))

    # ── 评级统计 ──────────────────────────────────────────────────────────
    summary = {"buy": 0, "overweight": 0, "hold": 0, "underweight": 0, "sell": 0, "total": len(reports)}
    for r in reports:
        if r["rating"] in summary:
            summary[r["rating"]] += 1

    if reports and summary["total"] > 0:
        buy_pct = summary["buy"] / summary["total"]
        summary["consensus"] = (
            "强烈看多" if buy_pct >= 0.7
            else "看多" if buy_pct >= 0.5
            else "中性" if summary["hold"] >= summary["buy"]
            else "分歧较大"
        )
    else:
        summary["consensus"] = "无数据"

    out["rating_summary"] = summary

    # ── 盈利预测 from eastmoney datacenter ────────────────────────────────
    resp_eps = _em_get(EM_DATACENTER, params={
        "reportName": "RPT_STOCK_FORECAST",
        "columns": "ALL",
        "filter": f'(SECURITY_CODE="{code}")',
        "pageNumber": "1",
        "pageSize": "1",
        "sortTypes": "-1",
        "sortColumns": "FORECAST_YEAR",
        "source": "WEB",
        "client": "WEB",
    })
    if resp_eps and resp_eps.get("success"):
        items = (resp_eps.get("result") or {}).get("data") or []
        if items:
            item = items[0]
            out["earnings_forecast"] = {
                "预测年度": str(item.get("FORECAST_YEAR", "")),
                "分析师数量": int(item.get("ANALYST_COUNT", 0)),
                "EPS预测均值(元)": to_num(item.get("EPS_AVG")),
                "EPS预测最小值": to_num(item.get("EPS_MIN")),
                "EPS预测最大值": to_num(item.get("EPS_MAX")),
            }
        else:
            out["earnings_forecast"] = {"分析师数量": 0}
    else:
        out["earnings_forecast"] = {"分析师数量": 0}

    out["_status"] = "ok"
    return out
