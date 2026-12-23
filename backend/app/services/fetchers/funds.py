"""ETF quotes and dated allocations, keeping NAV and IOPV separate."""
import re
from datetime import date, datetime
from html import unescape

from . import utils as u

HEADERS = {**u._HEADERS, "Referer": "https://fundf10.eastmoney.com/"}


def _api(path, code, **params):
    data = u._request_json("GET", "https://api.fund.eastmoney.com/f10/" + path,
                           params={"fundCode": code, **params}, headers=HEADERS, ttl=1800)
    return data["Data"] if data and isinstance(data.get("Data"), dict) else {}


def quote(code):
    raw = u._em_get(u.EM_PUSH2 + "/stock/get", params={
        "secid": u.eastmoney_secid(code), "fields": "f43,f47,f48,f57,f58,f59,f86,f117", "ut": u.EM_UT})
    data = (raw or {}).get("data") or {}
    if data and data.get("f57") != code:
        return {"error": "证券代码不匹配"}
    price = u.to_num(data.get("f43"))
    amount = u.to_num(data.get("f48"))
    stamp = u.quote_time(data.get("f86"))
    result = {
        "代码": code, "名称": data.get("f58"), "报价来源": "东方财富" if data else None,
        "最新价": price / u.price_scale(data, code) if price and price > 0 else None,
        "净值(IOPV)": None, "折溢价率(%)": None, "日期": stamp,
        "成交额(万元)": round(amount / 10000, 2) if amount is not None else None,
        "成交量(手)": u.to_num(data.get("f47")), "流通市值(亿)": u.to_yi(data.get("f117")),
        "提示": "无同一快照可核对的参考净值，折溢价留空",
    }
    if data and not stamp:
        return result
    nav_request = u.background(_api, "lsjz", code, pageIndex=1, pageSize=2)
    tx = u.tx_realtime(code)
    now = datetime.now(u.CN)
    when = tx.get("as_of")
    if (tx.get("category") in ("ETF", "LOF") and when and when <= now.isoformat()
            and (tx.get("price") or 0) > 0):
        px = tx["price"]
        if stamp and result["最新价"] and abs(px / result["最新价"] - 1) > .01:
            return {"代码": code, "error": "两源价格冲突"}
        ref, check = tx["iopv_candidate"], tx["premium_candidate"]
        matched = (tx["category"] == "ETF" and ref and ref > 0 and check is not None
                   and abs((px / ref - 1) * 100 - check) <= .01)
        if not stamp or when >= stamp or (matched and stamp[:10] == when[:10]
                                          and result["最新价"] == px):
            result.update({"报价来源": "腾讯财经", "名称": tx["name"], "最新价": px, "日期": when,
                           "成交额(万元)": tx["amount_wan"], "成交量(手)": tx["volume"],
                           "流通市值(亿)": tx["float_cap_yi"]})
            if matched:
                result.update({"净值(IOPV)": ref, "折溢价率(%)": round((px / ref - 1) * 100, 4),
                               "折溢价口径": "腾讯同一快照(场内价/参考净值-1)×100，与返回溢价率相差≤0.01个百分点",
                               "提示": "参考净值为行情源估计，非基金公司公布的单位净值，未单独提供净值时间戳"})
    nav = nav_request.result().get("LSJZList") or []
    if nav:
        try:
            day = date.fromisoformat(nav[0]["FSRQ"])
            value = u.to_num(nav[0]["DWJZ"])
            if day <= now.date() and value and value > 0:
                result.update({"单位净值日期": str(day), "单位净值(元)": value})
        except (KeyError, TypeError, ValueError):
            pass
    return result


def _parse(text, code):
    # Extract visible table text only. Never execute script from the fund site.
    head, sep, table = text.partition("<tbody>")
    if not sep or f"/{code}.html" not in head or "股票投资明细" not in head:
        return None
    if not all(k in head for k in ("占净值", "持仓市值", "（万元）")):
        return None
    match = re.search(r"截止至：[^>]*>(\d{4}-\d\d-\d\d)<", head)
    if not match:
        return None
    day = date.fromisoformat(match[1])
    if day > u.today() or day.strftime("%m%d") not in ("0331", "0630", "0930", "1231"):
        return None
    items, seen = [], set()
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table.partition("</tbody>")[0], re.S)[:10]:
        cols = [unescape(re.sub("<[^>]+>", "", c)).strip()
                for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        if (len(cols) != 9 or cols[0] != str(len(items)+1) or cols[1] in seen
                or not re.fullmatch(r"\d{5,6}", cols[1]) or not cols[6].endswith("%")):
            return None
        weight = u.to_num(cols[6])
        if weight is None or not 0 <= weight <= 100:
            return None
        seen.add(cols[1])
        items.append({"排名": len(items)+1, "股票代码": cols[1], "股票名称": cols[2],
                      "占净值比(%)": weight, "持仓市值(万元)": u.to_num(cols[8])})
    return {"period": str(day), "items": items} if items else None


def holdings(code):
    data = None
    for url in ("https://fundf10.eastmoney.com/FundArchivesDatas.aspx",
                f"https://fundf10.eastmoney.com/ccmx_{code}.html"):
        params = {"type": "jjcc", "code": code, "topline": 10, "year": "", "month": ""} if url.endswith("aspx") else {}
        data = u._request_json("GET", url, params=params, headers=HEADERS, ttl=3600,
                               parser=lambda r: _parse(r.content.decode("utf-8"), code))
        if data:
            break
    if not data:
        return {"代码": code, "提示": "未取得可核对的季度持仓表", "前十大持仓": []}
    day, items = data["period"], data["items"]
    total = round(sum(r["占净值比(%)"] for r in items), 2)
    sectors = []
    info = _api("HYPZ/", code, year=day[:4])
    if info.get("FundCode") == code:
        for quarter in info.get("QuarterInfos") or []:
            if quarter.get("JZRQ") == day:
                sectors = [{"行业": r["HYMC"], "占净值比(%)": u.to_num(r.get("ZJZBL"))}
                           for r in quarter.get("HYPZInfo") or []
                           if r.get("BZDM") == code and r.get("FSRQ") == day and r.get("HYMC")]
    return {"代码": code, "持仓截止期": day, "前十大持仓": items, "行业分布": sectors,
            "前十大集中度(%)": total if len(items) == 10 and total <= 100 else None,
            "持仓口径": "天天基金季度股票明细，前十项占净值比例之和，行业按同季披露"}
