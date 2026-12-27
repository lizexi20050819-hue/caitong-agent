"""LangChain tools — stock lookup + data fetchers + investor role-play.

Agent uses these as its "hands and eyes" to gather data and
role-play investors.  Agent decides WHICH tools to call and
interprets results — tools just return raw facts.
"""

from __future__ import annotations

import json
import re as _re
from typing import Any

from langchain_core.tools import tool

from backend.app.services.fetchers import (
    fetch_capital_flow,
    fetch_financials,
    fetch_industry,
    fetch_lhb,
    fetch_research,
    fetch_valuation,
)
from backend.app.services.fetchers.fetch_capital_flow import compute_support_resistance
from backend.app.services.fetchers.utils import to_num
from backend.app.services.llm import complete_async, load_config
from backend.app.services.market_data import fetch_market_data
from backend.app.services.security_lookup import resolve

@tool
def resolve_stock_code(name: str) -> dict[str, Any]:
    """根据股票/基金名称或简称查找 A 股代码。

    支持：个股（如"茅台"→600519）和场内基金（如"沪深300ETF"→510300）。
    返回结果中 security_type 标记为 "stock" 或 "fund"。

    用于：用户说名称时，先调这个工具找到 6 位代码，再用相应工具拉数据。
    必须先用这个工具找到准确的代码后，才能调用数据工具。

    Args:
        name: 股票/基金名称或简称，如"贵州茅台"、"茅台"、"沪深300ETF"、"510300"
    """
    return resolve(name)


# ═══════════════════════════════════════════════════════════════════════════
#  ETF TOOLS — fund-specific data
# ═══════════════════════════════════════════════════════════════════════════

@tool
def get_etf_info(code: str) -> dict[str, Any]:
    """获取场内 ETF/LOF 实时行情和基本信息。

    返回最新价、成交额、成交量及流通市值。无可信 IOPV 时不提供折溢价。
    用于：判断 ETF 的流动性、定价是否合理。

    Args:
        code: 6位基金代码，如 510300
    """
    from .fetchers.funds import quote
    return quote(code)


@tool
def get_etf_holdings(code: str) -> dict[str, Any]:
    """获取 ETF 最新季度的前十大持仓和行业分布。

    返回：Top10 持仓（股票代码、名称、权重），行业配置比例。
    用于：穿透 ETF 看底层资产质量。

    Args:
        code: 6位基金代码，如 510300
    """
    from .fetchers.funds import holdings
    return holdings(code)


@tool
def get_etf_performance(code: str) -> dict[str, Any]:
    """获取 ETF 近期收益和跟踪表现。

    返回：近1月/3月/6月/1年复权价格涨跌幅、年化跟踪误差（如有）。
    用于：评估 ETF 的收益表现和跟踪效果。

    Args:
        code: 6位基金代码，如 510300
    """
    try:
        import math
        from backend.app.services.fetchers.utils import em_kline, to_num



        # Use only explicitly adjusted price bars.
        df = em_kline(code, days=400, freq="d", fqt=1)
        if df.empty:
            return {"error": f"未获取到 {code} 的历史价格数据"}

        close = df["Close"].dropna()
        if len(close) < 2:
            return {"error": "价格数据不足"}

        def _period_return(days: int) -> float | None:
            if len(close) <= days:
                return None
            recent = close.iloc[-1]
            old = close.iloc[-days - 1]
            if old and old > 0:
                return round(float(recent / old - 1) * 100, 2)
            return None

        # Daily returns for volatility
        rets = close.pct_change().dropna()
        volatility = round(float(rets.std()) * math.sqrt(252) * 100, 2) if len(rets) > 1 else None

        return {
            "代码": code,
            "复权收盘价": round(float(close.iloc[-1]), 4),
            "行情时间": str(close.index[-1].date()) if hasattr(close.index[-1], 'date') else str(close.index[-1])[:10],
            "近1月涨跌幅(%)": _period_return(22),
            "近3月涨跌幅(%)": _period_return(66),
            "近6月涨跌幅(%)": _period_return(132),
            "近1年涨跌幅(%)": _period_return(252),
            "年化波动率(%)": volatility,
            "数据说明": "前复权场内价，按22/66/132/252个交易日近似，波动率按全样本日收益标准差×√252。仅用已收盘日线，不代表净值",
        }
    except Exception as exc:
        return {"error": str(exc)}


# ═══════════════════════════════════════════════════════════════════════════
#  DATA TOOLS — return raw numbers, no interpretation
# ═══════════════════════════════════════════════════════════════════════════

@tool
def get_market_data(ticker: str) -> dict[str, Any]:
    """获取 A 股实时行情。返回价格、涨跌幅、总市值、PE(TTM)、动态市盈率、静态市盈率、PB、K线数据点数。"""
    from datetime import datetime
    from .feed_cache import CN
    from .trading import day_type, suspension
    now = datetime.now(CN)
    status = suspension(ticker, now) if day_type(now.date()) == "交易日" else day_type(now.date())
    if status.startswith("停牌（"):
        return {"代码": ticker, "交易状态": status, "最新价": None, "涨跌幅%": None,
                "日期": now.date().isoformat(), "提示": "停牌期间无实时成交价"}
    data = fetch_market_data(ticker)
    snap = data.snapshot
    return {
        "报价来源": snap.price_source,
        "行情时间": snap.as_of,
        "提示": snap.warning,
        "名称": snap.name,
        "代码": snap.resolved_ticker,
        "最新价": snap.latest_price,
        "昨收": snap.previous_close,
        "涨跌幅%": snap.daily_change_pct,
        "总市值(元)": snap.market_cap if snap.market_cap and snap.market_cap > 0 else None,
        "PE(TTM)": snap.pe_ttm,
        "PB": snap.pb,
        "PB口径": "行情源市净率，不参与 PB(MRQ) 历史分位计算",
        "交易状态": status, "动态市盈率": snap.pe_dynamic, "静态市盈率": snap.pe_static,
        "市盈率口径": "滚动、动态年化、上年度静态分别列示，行情源原值",
        "数据点数": snap.data_points or None,
    }


@tool
def get_financials(ticker: str) -> dict[str, Any]:
    """获取 A 股财务数据。返回 加权ROE、ROIC、归母净利润增速、净利率、毛利率、营收增速、负债率、流动比、速动比、6年营收/利润历史、股息率、分红记录。"""
    from .fetchers.fetch_financials import annual_indicators
    from .fetchers.utils import background
    indicators = background(annual_indicators, ticker)
    fin = fetch_financials(ticker)
    annual = indicators.result()
    period = fin.get("report_date") or max(annual, default=None)
    row = annual.get(period, {})
    years = fin.get("financial_years") or sorted(d[:4] for d in annual)[-6:]
    weighted = [to_num(annual.get(year + "-12-31", {}).get("ROEJQ")) for year in years]
    fh = fin.get("financial_health", {})

    def ratio(key, field):
        value = fh.get(key)
        return value if value is not None else to_num(row.get(field))

    annual_yield = None
    quote_date = None
    if fin.get("cash_total") is not None:
        from backend.app.services.fetchers.utils import em_realtime
        quote = em_realtime(ticker)
        cap = quote.get("market_cap")
        quote_date = (quote.get("as_of") or "")[:10]
        if cap and cap > 0 and quote_date:
            annual_yield = round(fin["cash_total"] / cap * 100, 2)
    return {
        "报告期": period, "年报公告日": str(row.get("NOTICE_DATE") or "")[:10] or None,
        "ROE(%)": to_num(row.get("ROEJQ")), "ROE历史": weighted,
        "ROE口径": "东方财富年报加权净资产收益率 ROEJQ",
        "净利率(%)": to_num(row.get("XSJLL")), "毛利率(%)": to_num(row.get("XSMLL")),
        "利润率口径": "东方财富销售净利率 XSJLL、销售毛利率 XSMLL，银行未披露项留空",
        "归母净利润增速(%)": fin.get("net_profit_growth"),
        "增速口径": "按相邻年报营业总收入、归母净利润原值（元）计算同比：(本年/上年−1)×100%，缺年或基期非正留空",
        "营收同比历史(%)": fin.get("revenue_growth_history"),
        "归母净利润同比历史(%)": fin.get("net_profit_growth_history"),
        "营收增速(%)": fin.get("revenue_growth"),
        "营收历史(亿)": fin.get("revenue_history"),
        "净利润历史(亿)": fin.get("net_profit_history"),
        "年份": years, "分红年份": fin.get("dividend_years"),
        "资产负债率(%)": ratio("debt_ratio", "ZCFZL"),
        "流动比率": ratio("current_ratio", "LD"),
        "速动比率": ratio("quick_ratio", "SD"),
        "ROIC(%)": to_num(row.get("ROIC")), "ROIC口径": "东方财富年度投入资本回报率 ROIC",
        "股息率(%)": annual_yield,
        "股息率口径": f"{fin['cash_year']}自然年现金分红总额 / {quote_date}总市值" if annual_yield is not None else None,
        "速动比率口径": "（流动资产－存货）/ 流动负债" if fh.get("quick_ratio") is not None else "同报告期 F10 速动比率 SD（如有）",
        "提示": "同年报主要指标缺失，未作推算" if not row else ("银行财报不适用一般工商企业的部分比率" if row.get("ORG_TYPE") == "银行" else None),
        "年度分红(亿元)": fin.get("dividend_amounts"),
    }


@tool
def get_valuation(ticker: str) -> dict[str, Any]:
    """获取估值分位。返回 PE/PB 当前值和 5 年历史分位（最低/最高/中位/当前处于多少%分位）。用于判断估值贵不贵。"""
    val = fetch_valuation(ticker)
    return {
        "提示": val.get("warning"), "报价来源": val.get("source"), "行情时间": val.get("as_of"),
        "PE(TTM)": round(val["pe_ttm"], 2) if val.get("pe_ttm") is not None else None,
        ("PB(MRQ)" if val.get("pb_basis") else "PB"): round(val["pb"], 2) if val.get("pb") is not None else None,
        "静态市盈率": val.get("pe_static"),
        "样本起日": val.get("period_start"), "样本交易日": val.get("sample_count"),
        "PE有效数": val.get("pe_count"), "PB有效数": val.get("pb_count"),
        "分位口径": "近五年正值样本中低于当日值的比例，市净率按 MRQ 计算" if val.get("pb_basis") else None,
        "PE_5年最低": val.get("pe_5y_min"),
        "PE_5年最低日": val.get("pe_5y_min_date"),
        "PE_5年最高": val.get("pe_5y_max"),
        "PE_5年最高日": val.get("pe_5y_max_date"),
        "PE_5年中位": val.get("pe_5y_median"),
        "PE_当前分位(%)": val.get("pe_historical_percentile"),
        "PB_5年最低": val.get("pb_5y_min"),
        "PB_5年最低日": val.get("pb_5y_min_date"),
        "PB_5年中位": val.get("pb_5y_median"),
        "PB_5年最高": val.get("pb_5y_max"),
        "PB_5年最高日": val.get("pb_5y_max_date"),
        "PB_当前分位(%)": val.get("pb_historical_percentile"),
    }


@tool
def get_industry(ticker: str) -> dict[str, Any]:
    """获取行业分类和景气度。返回行业名称、同行样本数、市值排名和滚动PE。"""
    ind = fetch_industry(ticker)
    return {
        "行业": ind.get("industry_name"),
        "提示": ind.get("warning"),
        "行业截面日期": ind.get("as_of"),
        "统计口径": "东方财富同日行业样本，按总市值排名，PE仅统计正值TTM",
        "行业PE样本数": ind.get("pe_sample_count"),
        "行业PE中位数": ind.get("industry_pe_median"),
        "行业内市值排名": ind.get("industry_rank_by_mcap"),
        "行业内公司数": ind.get("industry_company_count"),
        "行业PE均值": ind.get("industry_pe_avg"),
    }


@tool
def get_capital_flow(ticker: str) -> dict[str, Any]:
    """获取资金面数据。返回每日资金流向（主力/超大单/大单/中单/小单）、定期披露股东数据。"""
    cf = fetch_capital_flow(ticker)
    nb = cf.get("northbound", {})

    rs = cf.get("restricted_shares", {})
    df = cf.get("daily_flow", {})
    return {
        "主力净流入_5日(万)": df.get("主力净流入_5日(万)"),
        "主力净流入_20日(万)": df.get("主力净流入_20日(万)"),
        "超大单净流入_5日(万)": df.get("超大单净流入_5日(万)"),
        "大单净流入_5日(万)": df.get("大单净流入_5日(万)"),
        "中单净流入_5日(万)": df.get("中单净流入_5日(万)"),
        "小单净流入_5日(万)": df.get("小单净流入_5日(万)"),
        "资金趋势": df.get("近期趋势"),
        "近5日明细": df.get("每日明细"),
        "资金口径": "新浪最近有效交易记录，超大单与大单净额之和，元汇总后转万元",
        "香港中央结算持流通股比例(%)": nb.get("hold_pct"),
        "香港中央结算持股数(股)": nb.get("hold_num"), "持股截止日": nb.get("date"),
        "股东人数截止日": nb.get("count_date"), "限售截止日": rs.get("date"),
        "提示": cf.get("warning") or "香港中央结算持股为定期披露，不能代替北向实时资金流或持仓",
        "股东人数": nb.get("shareholder_count"),
        "限售股占比(%)": rs.get("limited_shares_pct"),
    }


@tool
def get_support_resistance(ticker: str) -> dict[str, Any]:
    """获取支撑位和阻力位。基于K线数据计算均线、布林带、枢轴点、近期高低点。

    用于判断买卖时机：价格接近支撑位考虑买入，接近阻力位考虑卖出。

    Args:
        ticker: 6位A股代码
    """
    sr = compute_support_resistance(ticker)
    return {
        "复权收盘价": sr.get("最新价"), "报价来源": sr.get("source"),
        "技术口径": "前复权日线，仅用已收盘日线，布林带20日样本标准差×2，枢轴用前20日",
        "行情时间": sr.get("行情时间"),
        "支撑位": sr.get("支撑位"),
        "阻力位": sr.get("阻力位"),
        "均线": sr.get("均线"),
        "布林带": sr.get("布林带"),
    }


@tool
def get_research(ticker: str) -> dict[str, Any]:
    """获取券商研报共识。返回覆盖券商数、共识评级、评级分布、盈利预测EPS。"""
    res = fetch_research(ticker)
    rs = res.get("rating_summary", {})
    ef = res.get("earnings_forecast", {})
    return {
        "覆盖券商数": len({r["institution"] for r in res["reports"] if r["institution"]}) if res.get("reports_available") else None,
        "提示": res.get("warning"),
        "研报口径": "近一年最新20篇内的最常见评级，每家机构仅取最新有效年度EPS预测",
        "报告数": rs.get("total"),
        "最近报告日期": res["reports"][0]["date"] if res.get("reports") else None,
        "共识评级": rs.get("consensus"),
        "评级分布": rs.get("distribution"),
        "盈利预测": ef or None,
        "预测年度": ef.get("预测年度"),
        "预测机构数": ef.get("预测机构数"),
        "EPS均值(元)": ef.get("EPS预测均值(元)"),
    }


@tool
def get_lhb_data(ticker: str) -> dict[str, Any]:
    """获取龙虎榜数据。返回近30个自然日上榜天数及最近一次上榜日期。"""
    lhb = fetch_lhb(ticker)
    if not lhb or lhb.get("_status") == "failed":
        return {"error": "龙虎榜数据不可用"}
    return {
        "近30日上榜次数": len(lhb.get("appearances", [])),
        "最近上榜日期": lhb.get("last"),
        "统计截止日": lhb.get("end"),
        "统计口径": "近30个自然日按上榜日期去重，不推断机构或游资比例",
    }


# ═══════════════════════════════════════════════════════════════════════════
#  INVESTOR TOOLS — each investor is a tool the Agent can call
#  The Agent passes the stock data and the investor evaluates it
# ═══════════════════════════════════════════════════════════════════════════

INVESTOR_PROMPTS = {
    "巴菲特": (
        "你是沃伦·巴菲特。你的投资原则：ROE>15%、负债率<50%、PE<25、连续分红、行业看得懂。"
        "请基于以下数据给出：1)评分(0-100) 2)看多/中性/看空 3)30字内的评语（用巴菲特的说话风格）。"
        "数据：{data}"
    ),
    "格雷厄姆": (
        "你是本杰明·格雷厄姆。你的原则：PE<15、PB<1.5、流动比率>2、极度分散、安全边际第一。"
        "请基于以下数据给出：1)评分 2)看多/中性/看空 3)30字评语（格雷厄姆风格）。"
        "数据：{data}"
    ),
    "段永平": (
        "你是段永平。你的原则：买股票就是买公司，ROE>15%、PE<30、只投看得懂的行业（消费/电子/互联网）、净利率>15%=有定价权。"
        "请基于以下数据给出：1)评分 2)看多/中性/看空 3)30字评语（段永平风格：简洁、直接、说人话）。"
        "数据：{data}"
    ),
    "彼得林奇": (
        "你是彼得·林奇。你的原则：PE应低于营收增速（即PE/增速<1.5），营收增速>10%，从生活中发现牛股。"
        "请基于以下数据给出：1)评分 2)看多/中性/看空 3)30字评语（林奇风格：幽默、接地气）。"
        "数据：{data}"
    ),
    "张坤": (
        "你是张坤。你的原则：高ROE(>15%)、强品牌消费龙头、低换手长期持有、PE<40不追高。"
        "请基于以下数据给出：1)评分 2)看多/中性/看空 3)30字评语（张坤风格：沉稳、重品质）。"
        "数据：{data}"
    ),
    "赵老哥": (
        "你是赵老哥，A股知名游资。你的原则：只做市值<200亿的小票、龙虎榜必须活跃、波动率要大、做短线打板。"
        "请基于以下数据给出：1)评分 2)看多/中性/看空 3)30字评语（游资风格：直接、江湖气）。"
        "数据：{data}"
    ),
    "利弗莫尔": (
        "你是杰西·利弗莫尔。你的原则：只做上升趋势、MA20>MA60、RSI在40-70、严格止损。"
        "请基于以下数据给出：1)评分 2)看多/中性/看空 3)30字评语（利弗莫尔风格：果断、趋势为王）。"
        "数据：{data}"
    ),
    "达里奥": (
        "你是瑞·达里奥。你的原则：债务周期决定一切、偏好低负债(<60%)、高股息(>1.5%)、防御性行业。"
        "请基于以下数据给出：1)评分 2)看多/中性/看空 3)30字评语（达里奥风格：宏观视角）。"
        "数据：{data}"
    ),
}


@tool
async def role_play_investor(investor_name: str, stock_data: str) -> dict[str, Any]:
    """让一位知名投资人基于真实数据做出评价。

    可用的投资人：巴菲特、格雷厄姆、段永平、彼得林奇、张坤、赵老哥、利弗莫尔、达里奥。

    此工具会调用 LLM 以该投资人的独立视角进行评估，每位投资人使用独立的 system prompt，
    确保评估结果不互相干扰。

    Args:
        investor_name: 投资人名字（必须是上面列出的名字之一）
        stock_data: 股票的关键数据摘要（PE、ROE、负债率、行业、营收增速等）
    """
    prompt_template = INVESTOR_PROMPTS.get(investor_name)
    if prompt_template is None:
        return {"error": f"未知投资人: {investor_name}，可选: {list(INVESTOR_PROMPTS.keys())}"}

    config = load_config()
    if config is None:
        return {"error": "LLM API Key 未配置，无法调用投资人评审"}

    system_prompt = (
        "你是一位独立的投资评审专家。请严格按照以下投资人的原则和数据做出评判。"
        "输出格式严格为 JSON："
        '{"score": <0-100的整数>, "verdict": "<看多|中性|看空>", "comment": "<30字以内评语>"}'
        "只输出 JSON，不要有其他内容。"
    )
    user_prompt = prompt_template.format(data=stock_data)

    try:
        response = await complete_async([
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ], temperature=0.5, max_tokens=256, timeout=30, operation="investor")
        content = (response["choices"][0]["message"].get("content") or "").strip()

        # Parse JSON from LLM response (may have markdown code fences)
        json_match = _re.search(r'\{[^{}]*"score"[^{}]*\}', content, _re.DOTALL)
        if json_match:
            parsed = json.loads(json_match.group(0))
            if (type(parsed.get("score")) is not int or not 0 <= parsed["score"] <= 100
                    or parsed.get("verdict") not in ("看多", "中性", "看空")):
                return {"error": "投资人评分或方向格式无效"}
            return {
                "investor": investor_name,
                "score": parsed["score"],
                "verdict": parsed["verdict"],
                "comment": str(parsed.get("comment", "")),
            }
        # Fallback: return raw content
        return {
            "investor": investor_name,
            "score": None,
            "verdict": None,
            "comment": content[:100],
            "note": "LLM 未返回标准 JSON，以上为原始输出",
        }
    except Exception:
        return {"error": "投资人评审请求或格式校验失败"}


ALL_TOOLS = [
    resolve_stock_code,
    get_etf_info,
    get_etf_holdings,
    get_etf_performance,
    get_market_data,
    get_financials,
    get_valuation,
    get_industry,
    get_capital_flow,
    get_support_resistance,
    get_research,
    get_lhb_data,
    role_play_investor,
]

# OpenAI function-calling format schemas
TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "resolve_stock_code",
            "description": "根据股票/基金名称或代码查找 A 股 6 位代码。支持个股和场内基金。用户说名称时必须先调这个工具查代码。返回 security_type 标记是 stock 还是 fund。",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string", "description": "股票/基金名称或6位代码，如'贵州茅台'、'沪深300ETF'、'510300'"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_etf_info",
            "description": "获取场内 ETF/LOF 最新价、成交额、成交量和流通市值。同快照可校验时返回参考净值和折溢价，单位净值分开列示。",
            "parameters": {
                "type": "object",
                "properties": {"code": {"type": "string", "description": "6位基金代码"}},
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_etf_holdings",
            "description": "获取 ETF 前十大持仓股票和行业分布。用于穿透 ETF 看底层资产质量。",
            "parameters": {
                "type": "object",
                "properties": {"code": {"type": "string", "description": "6位基金代码"}},
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_etf_performance",
            "description": "获取 ETF 近1月/3月/6月/1年复权价格涨跌幅和年化波动率。用于评估 ETF 收益表现。",
            "parameters": {
                "type": "object",
                "properties": {"code": {"type": "string", "description": "6位基金代码"}},
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_market_data",
            "description": "获取 A 股实时行情：最新价、涨跌幅、PE(TTM)、动态市盈率、静态市盈率、PB",
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string", "description": "6位A股代码"}},
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_financials",
            "description": "获取 A 股财务数据：加权ROE、ROIC、归母净利润增速、净利率、毛利率、营收增速、负债率、流动比、速动比、6年营收/利润历史、股息率",
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string", "description": "6位A股代码"}},
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_valuation",
            "description": "获取 PE/PB 当前值和 5 年历史分位（最低/最高/中位/当前处于多少%分位），用于判断估值贵不贵",
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string", "description": "6位A股代码"}},
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_industry",
            "description": "获取行业分类、同行公司数、市值排名及滚动PE均值和中位数，不提供行业增速或市场规模",
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string", "description": "6位A股代码"}},
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_capital_flow",
            "description": "获取每日资金流向（主力/超大单/大单/中单/小单净流入）、香港中央结算定期持股、限售占比，不代表北向实时持仓。用于判断资金面和主力动向。",
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string", "description": "6位A股代码"}},
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_support_resistance",
            "description": "获取支撑位和阻力位。基于K线计算均线(MA5/10/20/60/120/250)、布林带、枢轴点、近期高低点。用于判断买卖时机：价格接近支撑位考虑买入，接近阻力位考虑卖出。",
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string", "description": "6位A股代码"}},
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_research",
            "description": "获取券商研报共识：覆盖券商数、共识评级、评级分布、盈利预测EPS",
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string", "description": "6位A股代码"}},
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_lhb_data",
            "description": "获取龙虎榜数据：近30个自然日上榜天数及最近一次上榜日期。",
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string", "description": "6位A股代码"}},
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "role_play_investor",
            "description": "让一位知名投资人基于真实数据独立做出评分和评价。每次调用会发起独立的 LLM 请求，以该投资人的专属视角评估，不受主 Agent 观点影响。可用：巴菲特、格雷厄姆、段永平、彼得林奇、张坤、赵老哥、利弗莫尔、达里奥。仅用户明确要求时使用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "investor_name": {
                        "type": "string",
                        "description": "投资人名字：巴菲特/格雷厄姆/段永平/彼得林奇/张坤/赵老哥/利弗莫尔/达里奥",
                    },
                    "stock_data": {
                        "type": "string",
                        "description": "股票关键数据摘要（PE、ROE、负债率、营收增速、行业等）",
                    },
                },
                "required": ["investor_name", "stock_data"],
            },
        },
    },
]

# Tool name → callable mapping
TOOL_MAP: dict[str, Any] = {
    "resolve_stock_code": resolve_stock_code,
    "get_etf_info": get_etf_info,
    "get_etf_holdings": get_etf_holdings,
    "get_etf_performance": get_etf_performance,
    "get_market_data": get_market_data,
    "get_financials": get_financials,
    "get_valuation": get_valuation,
    "get_industry": get_industry,
    "get_capital_flow": get_capital_flow,
    "get_support_resistance": get_support_resistance,
    "get_research": get_research,
    "get_lhb_data": get_lhb_data,
    "role_play_investor": role_play_investor,
}
