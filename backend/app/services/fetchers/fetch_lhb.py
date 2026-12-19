"""Count distinct listing dates without inferring trading desks from aggregate data."""
from datetime import date, timedelta

from backend.app.services.fetchers.utils import em_datacenter, normalize_code, today


def fetch_lhb(ticker):
    code = normalize_code(ticker)
    end = today()
    start = end - timedelta(days=29)
    # Request the latest records even outside the window. A verified older record
    # distinguishes an empty month from a broken report or an unrecognized code.
    resp = em_datacenter("RPT_DAILYBILLBOARD_DETAILSNEW", filter_str=f'(SECURITY_CODE="{code}")',
                         page_size=200, sort_columns="TRADE_DATE")
    result = (resp or {}).get("result") or {}
    rows = result.get("data") or []
    if not rows or not resp.get("success"):
        return {"_status": "failed"}
    dates = set()
    for row in rows:
        if row.get("SECURITY_CODE") != code:
            return {"_status": "failed"}
        try:
            day = date.fromisoformat(str(row.get("TRADE_DATE"))[:10])
        except ValueError:
            return {"_status": "failed"}
        if day > end:
            return {"_status": "failed"}
        dates.add(day)
    if min(dates) >= start and result.get("count", len(rows)) > len(rows):
        return {"_status": "failed"}
    return {"_status": "ok", "last": max(dates).isoformat(), "end": end.isoformat(),
            "appearances": sorted(day.isoformat() for day in dates if day >= start)}
