"""Same-day peer multiples from the same board as the target."""
from statistics import median

from .fetch_valuation import history, valuation_rows
from .utils import normalize_code, safe_fetch, to_num


def fetch_peers(ticker, industry="", top_n=10):
    return safe_fetch(lambda: _fetch(normalize_code(ticker), industry, top_n))


def _metrics(row):
    return {"code": row["SECURITY_CODE"], "name": row.get("SECURITY_NAME_ABBR"),
            "price": to_num(row.get("CLOSE_PRICE")), "market_cap": to_num(row.get("TOTAL_MARKET_CAP")),
            "pe_ttm": to_num(row.get("PE_TTM")), "pb": to_num(row.get("PB_MRQ")),
            "daily_change_pct": to_num(row.get("CHANGE_RATE"))}


def _fetch(code, industry, top_n):
    dates = history(code)
    out = {"_status": "failed", "peers": [], "peer_count": None, "pb_basis": "MRQ"}
    if not dates:
        return {**out, "_error": "缺少估值截面"}
    day = max(dates)
    target = dates[day]
    board = str(target.get("BOARD_CODE") or "")
    out.update(target=_metrics(target), as_of=str(day), industry=target.get("BOARD_NAME"))
    if not board.isdigit() or (industry and industry not in (board, out["industry"])):
        return {**out, "_error": "行业代码不匹配"}
    rows, count = valuation_rows(f"""(BOARD_CODE="{board}")(TRADE_DATE='{day}')""", "TOTAL_MARKET_CAP")
    cohort = {r["SECURITY_CODE"]: _metrics(r) for r in rows if r.get("SECURITY_CODE")
              and str(r.get("BOARD_CODE")) == board and str(r.get("TRADE_DATE"))[:10] == str(day)}
    if len(rows) != count or len(cohort) != count or code not in cohort:
        return {**out, "_error": "同日行业成分不完整"}
    cohort.pop(code)
    peers = list(cohort.values())
    for name, key in (("pe", "pe_ttm"), ("pb", "pb")):
        values = [r[key] for r in peers if (r[key] or 0) > 0]
        current = out["target"][key]
        out[name + "_count"] = len(values)
        if values:
            out[name + "_median"] = round(median(values), 2)
        if len(values) >= 10 and current and current > 0:
            out[name + "_percentile"] = round(100 * sum(v < current for v in values) / len(values), 1)
    out.update(peers=peers[:max(0, top_n)], peer_count=len(peers), _status="ok")
    return out
