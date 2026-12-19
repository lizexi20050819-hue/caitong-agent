"""Normalize public tool output and audit explicit current-value claims per analysis."""
import math
import re
from datetime import datetime, timedelta

from pydantic import BaseModel, Field

from backend.app.services.feed_cache import CN
from backend.app.services.run_context import current_run

LABELS = {
    "get_market_data": "股票行情", "get_valuation": "估值", "get_financials": "年度财报",
    "get_capital_flow": "资金流向", "get_industry": "行业", "get_support_resistance": "技术指标",
    "get_research": "机构研报", "get_lhb_data": "龙虎榜", "get_etf_info": "ETF 行情",
    "get_etf_performance": "ETF 价格表现", "get_etf_holdings": "ETF 持仓",
}
REQUIRED = {
    "get_market_data": ("最新价", "涨跌幅%"), "get_valuation": ("PE(TTM)", "PE_当前分位(%)", "PB_当前分位(%)"),
    "get_financials": ("报告期", "ROE(%)", "营收增速(%)"), "get_capital_flow": ("主力净流入_5日(万)",),
    "get_etf_info": ("最新价", "净值(IOPV)"), "get_etf_holdings": ("前十大持仓",),
    "get_research": ("覆盖券商数",), "get_industry": ("行业", "行业内公司数", "行业内市值排名", "行业PE均值"), "get_etf_performance": ("复权收盘价",),
}


class Snapshot(BaseModel):
    label: str
    code: str
    fields: dict[str, str | float | int | None]
    sources: list[dict]
    warnings: list[str] = Field(default_factory=list)


def security_code(name, args):
    raw = args.get("code" if name.startswith("get_etf") else "ticker", "")
    match = re.fullmatch(r"([0-9]{6})(?:\.(SH|SS|SZ|BJ))?", str(raw).strip().upper())
    if not match:
        raise ValueError("证券代码须为六位数字")
    code, market = match.groups()
    expected = "BJ" if code.startswith(("4", "8", "92")) else "SH" if code.startswith(("5", "6", "9")) else "SZ"
    if market and market.replace("SS", "SH") != expected:
        raise ValueError("证券代码与市场不符")
    return code


def clean(value):
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def capture(name, code, result, trace):
    """Keep only bounded, public scalar fields in the report. No prompts or HTTP parameters."""
    if name not in LABELS:
        return result
    result = clean(result) if isinstance(result, dict) else {}
    notes = []
    if result.get("error") and result["error"] != "数据查询超时":
        result = {"error": "该维度暂不可用" if code else "证券代码或市场无效，请重新确认"}
    if result.get("提示"):
        notes.append(str(result["提示"])[:160])
    if result.get("代码") and str(result["代码"]).split(".")[0] != code:
        result = {"error": "返回的证券代码不匹配"}
    if "最新价" in result:
        price = result["最新价"]
        if not isinstance(price, (float, int)) or not 0 < price < 1_000_000:
            result["最新价"] = None
            if "涨跌幅%" in result:
                result["涨跌幅%"] = None
    if name in ("get_market_data", "get_etf_info", "get_valuation", "get_etf_performance"):
        stamp = result.get("行情时间") or result.get("日期")
        current = datetime.now(CN).date()
        today = current.isoformat()
        if not stamp:
            notes.append("行情时间未知，请勿作为实时数据")
        elif str(stamp)[:10] > today:
            result = {"error": "行情日期异常"}
        elif current.weekday() >= 5 and str(stamp)[:10] == (current - timedelta(days=current.weekday()-4)).isoformat():
            result["交易时段"] = "周末休市，显示周五数据"
        elif str(stamp)[:10] < today:
            notes.append("非当日行情，请核对交易日期")
    for key in ("PE_当前分位(%)", "PB_当前分位(%)", "前十大集中度(%)"):
        value = result.get(key)
        if value is not None and (not isinstance(value, (int, float)) or not 0 <= value <= 100):
            result[key] = None
            notes.append(key + "超出范围")
    if result.get("error") or not result:
        notes.append(result.get("error") or "未取得数据")
    missing = [key for key in REQUIRED.get(name, ()) if result.get(key) in (None, "", [], {}, "无数据")]
    if missing:
        notes.append("缺少 " + "、".join(missing))
    if any(s["state"] == "stale" for s in trace):
        notes.append("上游异常，含过期缓存，不可作为实时数据")
    if any(s["state"] == "missing" for s in trace):
        notes.append("部分上游请求未返回数据")
    if not any(s["fetched"] for s in trace):
        notes.append("未取得可追溯的上游记录")
    if name == "get_valuation" and "PB(MRQ)" in result and result["PB(MRQ)"] is None:
        notes.append("缺少 PB(MRQ)")
    if name == "get_financials" and result.get("ROE(%)") is not None:
        result["ROE口径"] = "归母净利润 / 期末总权益，非加权平均"
    if name == "get_support_resistance":
        result["价格口径"] = "复权收盘价"
    if name == "get_capital_flow" and result.get("近5日明细"):
        result["资金截止日"] = result["近5日明细"][-1].get("日期")
    fields = {k: v for k, v in result.items() if k not in ("提示", "error")
              and (v is None or isinstance(v, (float, int, str))) and len(str(v)) <= 120}
    grouped = {}
    for item in trace:
        key = (item["host"], item["state"])
        if key not in grouped or (item["fetched"] or 0) < (grouped[key]["fetched"] or 0):
            grouped[key] = item
    snap = Snapshot(label=LABELS[name], code=code, fields=fields, sources=list(grouped.values()), warnings=notes)
    ctx = current_run.get()
    if ctx:
        ctx.snapshots.append(snap.model_dump())
    metadata = {"标的": code, "核对提示": notes, "来源域名": sorted({s["host"] for s in trace if s["fetched"]})}
    return {**metadata, **result}


# Deliberately narrow. Forecasts, ranges, tables and multiple securities need human review.
CLAIMS = {
    "最新价": r"最新价|当前股价|现价", "涨跌幅%": r"涨跌幅|今日涨幅",
    "PE(TTM)": r"PE\s*[（(]TTM[）)]|市盈率[（(]TTM[）)]",
    "PB": r"PB|市净率", "PB(MRQ)": r"(?:PB|市净率)\s*[（(]MRQ[）)]", "ROE(%)": r"ROE|净资产收益率",
    "毛利率(%)": "毛利率", "净利率(%)": "净利率",
}


def audit(text, snapshots):
    if len({s["code"] for s in snapshots}) > 1:
        return ["涉及多个标的，未自动核对数字"]
    flags = []
    for key, aliases in CLAIMS.items():
        values = {s["fields"].get(key) for s in snapshots if s["fields"].get("价格口径") != "复权收盘价"}
        if key == "PB":
            values.update(s["fields"].get("PB(MRQ)") for s in snapshots)
        values = {v for v in values if isinstance(v, (int, float))}
        pattern = rf"(?:{aliases})\s*(?:为|是|约为|约|[:：])?\s*([-+]?\d+(?:\.\d+)?)(?![\d.,~至\-])"
        for match in re.finditer(pattern, text.replace("**", ""), re.I):
            raw = match.group(1)
            tolerance = 0.5 * 10 ** -len(raw.partition(".")[2])
            if not values:
                flags.append(f"{key} {raw} 缺少本次数据支持")
            elif key == "PB" and len(values) > 1:
                flags.append("市净率存在行情与 MRQ 两种口径，请对照数据依据")
            elif len(values) > 1 or not math.isclose(float(raw), next(iter(values)), abs_tol=tolerance + 1e-8):
                flags.append(f"{key} 报告写作 {raw}，采集值为 " + " / ".join(map(str, sorted(values))))
    return list(dict.fromkeys(flags))[:8]


def attach(ctx, data):
    flags = audit(data["response"], ctx.snapshots)
    if not flags and not ctx.snapshots:
        return
    evidence = {"version": 2, "snapshots": ctx.snapshots, "flags": flags}
    data["evidence"] = evidence
    if flags:
        data["response"] = "> **数字待复核**  " + "；".join(flags) + "\n\n" + data["response"]
    if ctx.messages and ctx.messages[-1].get("role") == "assistant":
        ctx.messages[-1].update(content=data["response"], _evidence=evidence)
