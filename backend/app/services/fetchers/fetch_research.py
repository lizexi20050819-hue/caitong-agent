"""Recent research reports, with per-institution EPS samples for one explicit year."""
from collections import Counter
from datetime import timedelta
from statistics import mean

from backend.app.services.fetchers.utils import _em_get, normalize_code, today, to_num


def fetch_research(ticker):
    code = normalize_code(ticker)
    end = today()
    begin = end - timedelta(days=365)
    response = _em_get("https://reportapi.eastmoney.com/report/list", params={
        "code": code, "industryCode": "*", "industry": "*", "rating": "*",
        "ratingChange": "*", "beginTime": begin.isoformat(), "endTime": end.isoformat(),
        "pageNo": 1, "pageSize": 20, "qType": 0, "orgCode": "", "rcode": "",
        "sortColumns": "publishDate", "sortTypes": "-1",
    })
    if not response or not isinstance(response.get("data"), list):
        return {"warning": "研报列表不可用"}
    rows = [r for r in response["data"] if r.get("stockCode") == code
            and begin.isoformat() <= str(r.get("publishDate"))[:10] <= end.isoformat()]
    if not rows:
        return {"warning": "近一年没有可核对的研报记录"}
    rows.sort(key=lambda r: r["publishDate"], reverse=True)
    reports, eps = [], {}
    year = str(response.get("currentYear") or "")
    for row in rows:
        org = row.get("orgSName") or row.get("orgName")
        reports.append({"institution": org, "date": row["publishDate"][:10],
                        "rating": row.get("emRatingName") or row.get("sRatingName")})
        value = to_num(row.get("predictThisYearEps"))
        if org and value is not None and year == str(end.year):
            eps.setdefault(org, value)
    counts = Counter(r["rating"] for r in reports if r["rating"])
    top = [k for k in counts if counts[k] == max(counts.values())]
    out = {"reports_available": True, "reports": reports,
           "rating_summary": {"total": len(reports), "consensus": "、".join(top) or None,
                              "distribution": "、".join(f"{r} {n} 篇" for r, n in counts.most_common())}}
    if eps:
        out["earnings_forecast"] = {"预测年度": year, "预测机构数": len(eps),
                                    "EPS预测均值(元)": round(mean(eps.values()), 2),
                                    "EPS预测最小值": min(eps.values()), "EPS预测最大值": max(eps.values())}
    return out
