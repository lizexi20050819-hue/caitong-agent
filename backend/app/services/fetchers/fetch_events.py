"""Dated corporate disclosures. Missing interfaces never imply no events."""
from datetime import date

from .utils import _em_get, em_datacenter, normalize_code, safe_fetch, today


def notices(code):
    data = _em_get("https://np-anotice-stock.eastmoney.com/api/security/ann",
                   params=dict(stock_list=code, page_size=10, page_index=1, ann_type="A", sr=-1))
    if not data or data.get("success") != 1:
        return []
    return [{"title": r["title"], "date": r["notice_date"][:10], "id": r.get("art_code")}
            for r in (data.get("data") or {}).get("list") or []
            if r.get("title") and r.get("notice_date") and
            any(c.get("stock_code") == code for c in r.get("codes") or [])]


def fetch_events(ticker):
    return safe_fetch(lambda: _fetch(normalize_code(ticker)))


def _fetch(code):
    out = {"upcoming": [], "past_recent": [], "missing": []}
    current = today()

    def add(stamp, title):
        try:
            day = date.fromisoformat(str(stamp)[:10])
        except ValueError:
            return
        days = (day - current).days
        if days >= -90 and title:
            out["upcoming" if days >= 0 else "past_recent"].append(
                {"date": str(day), "event": title, "days_away": days})

    alerts = notices(code)
    if not alerts:
        out["missing"].append("公告")
    for row in alerts:
        add(row["date"], row["title"])
    for report, field in (("RPT_SHAREBONUS_DET", "EX_DIVIDEND_DATE"), ("RPT_LIFT_STAGE", "FREE_DATE")):
        response = em_datacenter(report, filter_str=f'(SECURITY_CODE="{code}")', sort_columns=field)
        rows = ((response or {}).get("result") or {}).get("data") or []
        if not rows:
            out["missing"].append(report)
        for row in rows:
            if row.get("SECURITY_CODE") != code:
                continue
            if field == "FREE_DATE":
                add(row.get(field), "限售解禁 " + (row.get("FREE_SHARES_TYPE") or ""))
            elif row.get("ASSIGN_PROGRESS") == "实施分配":
                add(row.get(field), "除权除息 " + (row.get("IMPL_PLAN_PROFILE") or ""))
    out["upcoming"].sort(key=lambda r: r["date"])
    out["past_recent"].sort(key=lambda r: r["date"], reverse=True)
    out["_status"] = "failed" if len(out["missing"]) == 3 else "partial" if out["missing"] else "ok"
    return out
