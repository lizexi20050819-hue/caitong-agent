"""Daily valuation snapshots from Eastmoney, independent of price K-lines."""
from calendar import monthrange
from datetime import date, timedelta
from statistics import median
from typing import Any

from backend.app.services.fetchers.utils import (
    em_datacenter, today, em_realtime,
    normalize_code,
    safe_fetch,
    to_num,
)


def fetch_valuation(
    ticker: str,
    market_cap: float | None = None,
    latest_revenue: float | None = None,
    revenue_growth: float | None = None,
    net_profit_growth: float | None = None,
) -> dict[str, Any]:
    """Compute all valuation metrics locally.

    Args:
        ticker: stock code
        market_cap: 总市值（亿）, from snapshot
        latest_revenue: 最新年度营收（亿）, from financials
        revenue_growth: 营收增速(%), from financials
        net_profit_growth: 净利润增速(%), from financials (optional)
    """
    code = normalize_code(ticker)
    return safe_fetch(
        lambda: _compute(code, market_cap, latest_revenue, revenue_growth, net_profit_growth),
        default={},
    )


def _compute(
    code: str,
    market_cap: float | None,
    latest_revenue: float | None,
    revenue_growth: float | None,
    net_profit_growth: float | None,
) -> dict:
    out: dict[str, Any] = {}

    # ── 1. PE / PB + 5-year percentile from daily snapshots ─────────
    _fill_em_pe_pb(out, code)

    # ── 2. Annual PS uses last full-year revenue ────────────────────────────────
    pe_ttm = out.get("pe_ttm")
    if market_cap and latest_revenue and latest_revenue > 0:
        out["ps_annual"] = round(market_cap / latest_revenue, 2)

    # ── 3. PEG = PE / growth_rate ────────────────────────────────────────
    growth = net_profit_growth
    if pe_ttm and growth and growth > 0:
        out["peg"] = round(pe_ttm / growth, 2)
    elif pe_ttm and growth and growth <= 0:
        out["peg"] = None  # negative growth → PEG meaningless

    out["_status"] = "ok" if out.get("as_of") else "failed"
    return out


def valuation_rows(filter_str, order="TRADE_DATE"):
    resp = em_datacenter("RPT_VALUEANALYSIS_DET", filter_str=filter_str,
                         page_size=1500, sort_columns=order)
    if not resp or not resp.get("success"):
        return [], None
    result = resp.get("result") or {}
    return result.get("data") or [], result.get("count")


def history(code):
    rows, _ = valuation_rows(f'(SECURITY_CODE="{code}")')
    by_day = {}
    end = today()
    for row in rows:
        if row.get("SECURITY_CODE") != code:
            continue
        try:
            day = date.fromisoformat(str(row.get("TRADE_DATE"))[:10])
        except ValueError:
            continue
        if day <= end:
            by_day.setdefault(day, row)
    return by_day


def _fill_em_pe_pb(out, code):
    data = history(code)
    if not data:
        quote = em_realtime(code)
        out.update({k: quote.get(k) for k in ("pe_ttm", "pb", "source", "as_of")})
        out["warning"] = "历史估值接口未返回有效记录，仅尝试展示行情快照，不计算分位"
        return
    end = max(data)
    start = end.replace(year=end.year - 5, day=min(end.day, monthrange(end.year - 5, end.month)[1]))
    days = sorted(day for day in data if day > start)
    out.update(source="东方财富估值分析", as_of=end.isoformat(), period_start=days[0].isoformat(),
               sample_count=len(days), pb_basis="MRQ")
    out["ps_ttm"] = to_num(data[end].get("PS_TTM"))
    out["pe_static"] = to_num(data[end].get("PE_LAR"))
    warnings = []
    for metric, col in (("pe", "PE_TTM"), ("pb", "PB_MRQ")):
        def precise(row):
            raw = row.get(col)
            return float(str(raw).replace(",", "")) if to_num(raw) is not None and "%" not in str(raw) else None

        current = precise(data[end])
        out["pe_ttm" if metric == "pe" else "pb"] = current
        values = [(day, precise(data[day])) for day in days]
        valid = [(day, x) for day, x in values if x is not None and x > 0]
        out[metric + "_count"] = len(valid)
        if len(valid) < 1000 or valid[0][0] > start + timedelta(days=31):
            warnings.append(metric.upper() + " 有效数据不足五年")
            continue
        series = [x for _, x in valid]
        out[metric + "_5y_min"] = round(min(series), 2)
        out[metric + "_5y_max"] = round(max(series), 2)
        out[metric + "_5y_max_date"] = max(valid, key=lambda pair: pair[1])[0].isoformat()
        out[metric + "_5y_min_date"] = min(valid, key=lambda pair: pair[1])[0].isoformat()
        out[metric + "_5y_median"] = round(median(series), 2)
        if current is not None and current > 0:
            rank = sum(x < current for x in series)
            out[metric + "_historical_percentile"] = round(100 * rank / len(series), 1)
        else:
            warnings.append(metric.upper() + " 最新值缺失或非正，未计算分位")
    if warnings:
        out["warning"] = "；".join(warnings)
