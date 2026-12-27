"""Normalize public tool output and audit explicit current-value claims per analysis."""
import math
import re
from datetime import date, datetime, timedelta
from .trading import session_state, previous_session
from .report_checks import reconcile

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
    "get_support_resistance": ("均线", "布林带"), "get_lhb_data": ("近30日上榜次数",),
    "get_market_data": ("最新价", "涨跌幅%"), "get_valuation": ("PE(TTM)", "PE_当前分位(%)", "PB_当前分位(%)"),
    "get_financials": ("报告期", "ROE(%)", "营收增速(%)"), "get_capital_flow": ("主力净流入_5日(万)",),
    "get_etf_info": ("最新价", "净值(IOPV)"), "get_etf_holdings": ("前十大持仓",),
    "get_research": ("覆盖券商数",), "get_industry": ("行业", "行业内公司数", "行业内市值排名", "行业PE均值"), "get_etf_performance": ("复权收盘价",),
}


class Snapshot(BaseModel):
    label: str
    code: str
    tool: str
    fields: dict
    as_of: str | None
    collected_at: str
    missing: list[str]
    basis: dict
    kind: str
    cache: list[str]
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
    if isinstance(value, float):
        return float(value) if math.isfinite(value) else None
    return value


def valid_date(value):
    try:
        date.fromisoformat(str(value)[:10])
        return True
    except ValueError:
        return False


def capture(name, code, result, trace):
    """Keep the public tool result including nested data, never prompts or request headers."""
    if name not in LABELS:
        ctx = current_run.get()
        if ctx and name in ("resolve_stock_code", "role_play_investor") and isinstance(result, dict):
            entry = result.get("matched") or {}
            codes = {s["code"] for s in ctx.snapshots if s.get("code")}
            code = entry.get("code", "") if isinstance(entry, dict) else ""
            if name == "role_play_investor":
                code = "、".join(sorted(codes))
            basis = "按证券代码或名称匹配" if name == "resolve_stock_code" else "仅基于本次分析的有效数据，模型观点不参与数字核验"
            label = "证券代码" if name == "resolve_stock_code" else "投资人评审（模型观点）"
            ctx.auxiliary.append({"label": label, "tool": name, "code": code, "fields": clean(result),
                                  "warnings": [str(result["error"])] if result.get("error") else [],
                                  "sources": list(trace), "collected_at": datetime.now(CN).isoformat(),
                                  "cache": sorted({s["state"] for s in trace}), "as_of": None,
                                  "missing": ["结果"] if result.get("error") else [], "basis": {"口径": basis},
                                  "kind": "身份查询" if name == "resolve_stock_code" else "模型观点"})
        return result
    result = clean(result) if isinstance(result, dict) else {}
    notes = []
    now = datetime.now(CN)
    stamp = next((result.get(k) for k in ("行情时间", "日期", "报告期", "行业截面日期", "统计截止日",
                 "持仓截止期", "最近报告日期") if result.get(k)), None)
    if result.get("error") and result["error"] not in ("上游字段格式异常", "数据查询超时", "两源价格冲突", "龙虎榜数据不可用", "证券代码不匹配", "工具调用失败，请检查参数和证券代码"):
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
        current = now.date()
        result["市场时段"] = session_state(now)
        today = current.isoformat()
        if not stamp:
            notes.append("行情时间未知，请勿作为实时数据")
        elif not valid_date(stamp) or str(stamp)[:10] > today:
            result = {"error": "行情日期异常"}
        elif current.weekday() >= 5 and str(stamp)[:10] == (current - timedelta(days=current.weekday()-4)).isoformat():
            result["交易时段"] = "周末休市，显示周五数据"
        elif result["市场时段"] in ("节假日休市", "周末休市", "盘前") and str(previous_session(current)) == str(stamp)[:10]:
            result["交易时段"] = result["市场时段"] + "，显示前一交易日数据"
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
    missing += [k for k,v in result.items() if k not in (*missing, "提示", "error", "数据点数")
                and v in (None, "", [], {}, "无数据")]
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
    for item in trace:
        if item.get("reason"):
            notes.append(item["host"] + " " + item["reason"])
        if item.get("cache_error"):
            notes.append(item["cache_error"])
    if name == "get_market_data" and "复权收盘价" in str(result.get("提示")):
        result["价格口径"] = "复权收盘价"
    if name == "get_support_resistance":
        result["价格口径"] = "复权收盘价"
    if name == "get_capital_flow" and result.get("近5日明细"):
        result["资金截止日"] = result["近5日明细"][-1].get("日期")
        stamp = result["资金截止日"]
    states = sorted({s["state"] for s in trace})
    kind = "历史数据"
    if result.get("error") or not result or (REQUIRED.get(name) and all(k in missing for k in REQUIRED[name])):
        kind = "数据缺失"
    elif name in ("get_market_data", "get_etf_info"):
        kind = "时间未知"
        if stamp and valid_date(stamp):
            kind = "历史行情"
            if (str(stamp)[:10] == now.date().isoformat() and "T" in str(stamp)
                    and "stale" not in states and result.get("市场时段") == "交易中"):
                try:
                    age = (now - datetime.fromisoformat(str(stamp))).total_seconds()
                    if 0 <= age <= 120:
                        kind = "实时行情"
                    else:
                        notes.append("报价延迟或时间异常，不可作实时价")
                except (TypeError, ValueError):
                    notes.append("报价时间格式异常")
    if kind == "数据缺失" and any(s.get("reason") and s["reason"] != "空数据或业务状态异常" for s in trace):
        kind = "接口故障"
    if str(result.get("交易状态")).startswith("停牌（"):
        kind = "停牌"
    notes = list(dict.fromkeys(notes))
    snap = Snapshot(label=LABELS[name], code=code, tool=name, fields=result, sources=list(trace),
                    as_of=str(stamp) if stamp else None, collected_at=now.isoformat(), kind=kind,
                    cache=states, missing=missing, warnings=notes,
                    basis={k: v for k, v in result.items() if "口径" in k or k == "数据说明"})
    ctx = current_run.get()
    if ctx:
        ctx.snapshots.append(snap.model_dump())
    metadata = {"数据类型": kind, "标的": code, "核对提示": notes, "来源域名": sorted({s["host"] for s in trace if s["fetched"]})}
    return {**metadata, **result}


# Deliberately narrow. Forecasts, ranges, tables and multiple securities need human review.
CLAIMS = {
    "最新价": r"最新价|当前股价|现价", "涨跌幅%": r"涨跌幅|今日涨幅",
    "PE(TTM)": r"PE\s*[（(]TTM[）)]|市盈率[（(]TTM[）)]",
    "PB": r"PB|市净率", "PB(MRQ)": r"(?:PB|市净率)\s*[（(]MRQ[）)]", "ROE(%)": r"ROE|净资产收益率",
    "动态市盈率": r"动态(?:市盈率|PE)|PE[（(]动态[）)]",
    "静态市盈率": r"静态(?:市盈率|PE)|PE[（(]静态[）)]",
    "ROIC(%)": "ROIC|投入资本回报率", "资产负债率(%)": "资产负债率",
    "流动比率": "流动比率", "速动比率": "速动比率", "股息率(%)": "股息率",
    "营收增速(%)": "营收增速|营收增长率", "归母净利润增速(%)": "归母净利润增速|归母净利润增长率",
    "折溢价率(%)": "折溢价率|溢价率", "净值(IOPV)": "IOPV|参考净值",
    "行业PE样本数": "行业PE样本数", "行业内市值排名": "行业内市值排名",
    "近30日上榜次数": "近30日上榜次数", "覆盖券商数": "覆盖券商数",
    "主力净流入_5日(万)": r"(?:近)?[5五]日主力净流入|主力净流入_5日",
    "主力净流入_20日(万)": r"(?:近)?(?:20|二十)日主力净流入|主力净流入_20日",
    "行业PE均值": "行业PE均值", "行业PE中位数": "行业PE中位数",
    "行业内公司数": "行业内公司数", "前十大集中度(%)": "前十大集中度",
    "PE_当前分位(%)": r"PE(?:\(TTM\))?(?:五年|5年|历史)?分位",
    "PB_当前分位(%)": r"PB(?:\(MRQ\))?(?:五年|5年|历史)?分位",
    "毛利率(%)": "毛利率", "净利率(%)": "净利率",
}


_ANNUAL_SERIES = {
    "营收": "营收历史(亿)", "营业收入": "营收历史(亿)",
    "净利润": "净利润历史(亿)", "归母净利润": "净利润历史(亿)", "ROE": "ROE历史",
}
_TREND = re.compile(
    r"(归母净利润|净利润|营收|营业收入|ROE)(?:自|从)?\s*(?:(\d{4})\s*年)?"
    r"(?:\s*[-+\d.]+\s*(?:亿元?|%))?\s*连续\s*([一二三四五六两]|\d{1,2})\s*年"
    r"(下滑|下跌|下降|降低|增长|上升|上涨)", re.I)


def _annual_flags(text, snapshots):
    """Only verify explicit streaks against consecutive, aligned annual reports."""
    financials = next((s["fields"] for s in snapshots if s.get("tool") == "get_financials"), {})
    years = financials.get("年份") or []
    # A range of YoY claims needs a prior-year baseline even for its first year.
    for start, end, subject in re.findall(
            r"(\d{4})\s*年?\s*[—–\-至]\s*(\d{4})\s*年\s*"
            r"(营收(?:与|和|、|及)(?:归母)?净利润)(?:均|双双)?(?:连续[一二两三四五六\d]+年)?"
            r"(?:双位数|两位数)增长", text.replace("**", "")):
        for key in ("营收同比历史(%)", "归母净利润同比历史(%)"):
            by_year = dict(zip(years, financials.get(key) or []))
            if int(end) - int(start) not in range(len(years)) or not all(
                    isinstance(by_year.get(str(y)), (int, float)) and by_year[str(y)] >= 10
                    for y in range(int(start), int(end) + 1)):
                yield f"{start}至{end}年{subject}双位数增长缺少完整同比依据"
                break
    for year, subject in re.findall(
            r"(\d{4})\s*年\s*(营收(?:、|与|和|及)(?:归母)?(?:净利润|净利|利润))(?:首次|同步|同时|均|双双)*转负", text):
        if year not in years:
            continue
        idx = years.index(year)
        series = [financials.get(k) or [] for k in ("营收历史(亿)", "净利润历史(亿)")]
        if all(len(v) == len(years) and isinstance(v[idx], (float, int)) and v[idx] > 0 for v in series):
            yield f"{year}年{subject}金额均为正，请区分金额与同比增速"
    for label, start, count, direction in _TREND.findall(text.replace("**", "")):
        n = int(count) if count.isdigit() else "一二三四五六".index(count.replace("两", "二")) + 1
        values = financials.get(_ANNUAL_SERIES[label.upper()]) or []
        if (not n or len(values) != len(years) or len(years) <= n
                or not all(re.fullmatch(r"[0-9]{4}", str(y)) for y in years)):
            yield f"{label}连续{count}年{direction}缺少完整年报依据"
            continue
        first = int(start) if start else int(years[-1]) - n
        window = list(range(first, first + n + 1))
        aligned = dict(zip(map(int, years), values))
        series = [aligned.get(y) for y in window]
        if len(aligned) != len(years) or not all(isinstance(v, (float, int)) and math.isfinite(v) for v in series):
            yield f"{label}连续{count}年{direction}缺少完整年报依据"
            continue
        rising = direction in ("增长", "上升", "上涨")
        for year, a, b in zip(window, series, series[1:]):
            if (rising and b <= a) or (not rising and b >= a):
                unit = "%" if label.upper() == "ROE" else "亿元"
                yield f"{label}未连续{count}年{direction}，{year}年为{a}{unit}，{year + 1}年为{b}{unit}"
                break


def audit(text, snapshots):
    codes = {s["code"] for s in snapshots}
    if len(codes) > 1:
        flags = []
        for line in text.splitlines():
            matches = [code for code in codes if code and code in line]
            if len(matches) == 1:
                flags += [matches[0] + " " + flag for flag in audit(line, [s for s in snapshots if s["code"] == matches[0]])]
            elif re.search(r"\d", line):
                flags.append("涉及多个标的，未自动核对数字")
        return list(dict.fromkeys(flags))[:8]
    flags = list(_annual_flags(text, snapshots))
    for key, aliases in CLAIMS.items():
        values = {s["fields"].get(key) for s in snapshots if s["fields"].get("价格口径") != "复权收盘价"}
        if key == "PB" and any(s["fields"].get("PB(MRQ)") is not None for s in snapshots) and any(v is not None for v in values):
            values.update(s["fields"].get("PB(MRQ)") for s in snapshots)
        original_values = {v for v in values if isinstance(v, (int, float))}
        pattern = rf"(?:{aliases})\s*(?:为|是|约为|约|[:：|])?\s*([-+]?\d+(?:\.\d+)?)(?![\d.,~至\-])"
        for match in re.finditer(pattern, text.replace("**", ""), re.I):
            values = original_values
            raw = match.group(1)
            tolerance = 0.5 * 10 ** -len(raw.partition(".")[2])
            prefix = match.string[match.string.rfind("\n", 0, match.start()) + 1:match.start()]
            if key == "PB" and re.search(r"行情(?:源|口径)?\s*$", prefix):
                values = {s["fields"]["PB"] for s in snapshots if s.get("tool") == "get_market_data"
                          and isinstance(s["fields"].get("PB"), (float, int))}
            if key == "PE(TTM)" and len(values) > 1:
                dates = set(re.findall(r"\d{4}-\d{2}-\d{2}", prefix))
                if len(dates) == 1:
                    values = {s["fields"][key] for s in snapshots if str(s.get("as_of"))[:10] in dates
                              and isinstance(s["fields"].get(key), (float, int))}
                elif len({str(s.get("as_of"))[:10] for s in snapshots if key in s["fields"]}) > 1:
                    flags.append("PE(TTM) 有多个采集值，请核对行情与估值日期")
                    continue
            if "主力净流入" in key:
                unit = re.match(r"\s*(亿元?|万元?|元)", match.string[match.end():])
                if not unit:
                    flags.append(f"{key} 缺少金额单位")
                    continue
                factor = {"亿": 1e-4, "万": 1, "元": 1e4}[unit[1][0]]
                values = {v * factor for v in values}
            if not values:
                flags.append(f"{key} {raw} 缺少本次数据支持")
            elif key == "PB" and len(values) > 1:
                flags.append("市净率存在行情与 MRQ 两种口径，请对照数据依据")
            elif not all(math.isclose(float(raw), v, rel_tol=0, abs_tol=tolerance + 1e-8) for v in values):
                flags.append(f"{key} 报告写作 {raw}，采集值为 " + " / ".join(map(str, sorted(values))))
    return list(dict.fromkeys(flags))[:8]


def attach(ctx, data):
    original = data["response"]
    data["response"], flags = reconcile(original, ctx.snapshots)
    flags.extend(audit(data["response"], ctx.snapshots))
    if not flags and not ctx.snapshots and not ctx.auxiliary and original == data["response"]:
        return
    evidence = {"version": 3, "snapshots": ctx.snapshots + ctx.auxiliary, "flags": flags}
    data["evidence"] = evidence
    if flags:
        data["response"] = "> **数字待复核**  " + "；".join(flags) + "\n\n" + data["response"]
    if any("stale" in s.get("cache", []) for s in ctx.snapshots):
        data["response"] = "> **含过期缓存，请核对数据日期，不能作为实时行情。**\n\n" + data["response"]
    if ctx.messages and ctx.messages[-1].get("role") == "assistant":
        ctx.messages[-1].update(content=data["response"], _evidence=evidence)
    if data.get("conclusion") == original:
        data["conclusion"] = data["response"]
