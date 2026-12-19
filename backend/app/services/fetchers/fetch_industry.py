"""Compare a dated Eastmoney industry cohort, without hardcoded estimates."""
from statistics import median

from backend.app.services.fetchers.fetch_valuation import history, valuation_rows
from backend.app.services.fetchers.utils import normalize_code, to_num


def fetch_industry(ticker):
    code = normalize_code(ticker)
    daily = history(code)
    if not daily:
        return {"warning": "缺少证券估值记录，无法确定行业及交易日期"}
    day = max(daily)
    row = daily[day]
    board = str(row.get("BOARD_CODE") or "")
    out = {"industry_name": row.get("BOARD_NAME"), "as_of": day.isoformat()}
    if not board.isdigit() or not out["industry_name"]:
        return {**out, "warning": "行业代码或名称缺失"}
    rows, count = valuation_rows(
        f"""(BOARD_CODE="{board}")(TRADE_DATE='{day.isoformat()}')""", "TOTAL_MARKET_CAP")
    peers = {r["SECURITY_CODE"]: r for r in rows
             if r.get("SECURITY_CODE") and str(r.get("BOARD_CODE")) == board
             and str(r.get("TRADE_DATE"))[:10] == day.isoformat()}
    if code not in peers or len(peers) != count or len(rows) != count:
        return {**out, "warning": "同日行业成分不完整，暂不计算排名和均值"}
    out["industry_company_count"] = len(peers)
    caps = {c: to_num(r.get("TOTAL_MARKET_CAP")) for c, r in peers.items()}
    if all(v and v > 0 for v in caps.values()):
        out["industry_rank_by_mcap"] = 1 + sum(v > caps[code] for v in caps.values())
    else:
        out["warning"] = "个别公司总市值缺失，暂不计算排名"
    valid = [pe for r in peers.values() if (pe := to_num(r.get("PE_TTM"))) is not None and pe > 0]
    out["pe_sample_count"] = len(valid)
    if valid:
        out["industry_pe_avg"] = round(sum(valid) / len(valid), 2)
        out["industry_pe_median"] = round(median(valid), 2)
    return out
