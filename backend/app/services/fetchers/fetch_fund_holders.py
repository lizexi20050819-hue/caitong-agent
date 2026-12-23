"""Dated shareholder and fund disclosures from F10."""
from .utils import _em_get, normalize_code, safe_fetch, today, to_num, sina_market_prefix


def fetch_fund_holders(ticker):
    return safe_fetch(lambda: _fetch(normalize_code(ticker)))


def _fetch(code):
    data = _em_get("https://emweb.securities.eastmoney.com/PC_HSF10/ShareHolderResearch/PageAjax",
                   params={"code": sina_market_prefix(code).upper() + code}) or {}

    def dated(key, field="END_DATE"):
        rows = [r for r in data.get(key) or [] if r.get("SECURITY_CODE") == code
                and "1900-01-01" < str(r.get(field) or "")[:10] <= today().isoformat()]
        rows.sort(key=lambda r: r[field], reverse=True)
        return [r for r in rows if key == "gdrs" or r[field] == rows[0][field]]

    def holders(key):
        return [{"date": r["END_DATE"][:10], "name": r.get("HOLDER_NAME"),
                 "shares": to_num(r.get("HOLD_NUM"))} for r in dated(key)[:10]]

    funds = dated("jjcg", "REPORT_DATE")
    period = funds[0]["REPORT_DATE"] if funds else None
    total = next((r.get("TOTAL_ORG_NUM") for r in dated("jgcc", "REPORT_DATE")
                  if r["REPORT_DATE"] == period and r.get("ORG_TYPE") == "01"), None)
    positions = [{"fund_name": r.get("HOLDER_NAME"), "fund_code": r.get("FUND_CODE"),
                  "shares": to_num(r.get("TOTAL_SHARES")), "market_value": to_num(r.get("HOLD_VALUE"))}
                 for r in funds[:20]]
    history = [{"date": r["END_DATE"][:10], "count": to_num(r.get("HOLDER_TOTAL_NUM"))}
               for r in dated("gdrs")]
    result = {"fund_holdings": {"total_funds": total, "report_date": period, "top_holdings": positions},
              "top10_holders": holders("sdgd"), "top10_float_holders": holders("sdltgd"),
              "shareholder_count": {"history": history, "current": history[0]["count"] if history else None}}
    parts = [positions, history, result["top10_holders"], result["top10_float_holders"]]
    result["_status"] = "ok" if all(parts) else "partial" if any(parts) else "failed"
    return result
