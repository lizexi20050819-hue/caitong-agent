"""Bound the default report. Leave bespoke requests to the model's tool loop."""
from __future__ import annotations

import re

REVIEW = "role_play_investor"
RESOLVE = "resolve_stock_code"
ETF = {"get_etf_info", "get_etf_holdings", "get_etf_performance"}
PERSONA = re.compile("投资人|巴菲特|段永平|格雷厄姆|彼得林奇|张坤|赵老哥|利弗莫尔|达里奥|多方观点")
DETAIL = re.compile("深度|深入|详细|详尽|长篇|完整|全维度|所有维度|逐项|展开说")
COMPARE = re.compile("对比|比较|哪个|哪家|二选一|各自|vs", re.I)
_STOCK = {
    "get_market_data": r"最新价|现价|价格|股价|多少钱|行情|涨跌|涨了|跌了|市值|走势|动态市盈率|静态市盈率",
    "get_financials": r"财务|基本面|财报|年报|ROE|ROIC|收入|营收|利润|毛利|股息|分红|负债|偿债|速动比|流动比|现金流|盈利能力",
    "get_valuation": r"分位|估值|低估|高估|贵不贵|历史PE|历史PB|历史市盈率|历史市净率|五年PE|五年PB|MRQ|市盈率历史|市净率历史",
    "get_capital_flow": r"资金|主力|北向|大单|股东人数|香港中央结算|限售|解禁",
    "get_industry": r"行业|同业|同行|板块",
    "get_research": r"研报|券商|机构目标|目标价|机构观点|评级|EPS|盈利预测|机构预测",
    "get_lhb_data": r"龙虎榜|上榜",
    "get_support_resistance": r"技术分析|技术面|技术指标|支撑|阻力|压力位|布林带|均线|K线|MA\d",
}
_FUND = {
    "get_etf_info": r"最新价|价格|多少钱|行情|溢价|折价|折溢价|净值|IOPV|成交",
    "get_etf_holdings": r"持有|持仓|重仓|成分|集中度|行业",
    "get_etf_performance": r"走势|表现|收益|波动|涨跌|回撤|涨了|跌了",
}
_GENERAL = re.compile("全面|综合|整体|值得|投资价值|买入|能买吗|卖出|二选一|哪个好|如何选择|对比|比较")
_INDEX = re.compile(r"(?:沪深\s*(?:三百|300)|中证\s*(?:五百|一千|两千|二千|500|1000|2000)|"
                    r"上证\s*(?:五十|50)|科创\s*(?:五十|50))(?!\d)")
_NUMERALS = {"三百": "300", "五百": "500", "一千": "1000", "两千": "2000", "二千": "2000", "五十": "50"}


def normalize_index(text: str) -> str:
    def canonical(match):
        family, number = match[0][:2], match[0][2:].strip()
        return family + _NUMERALS.get(number, number)
    return _INDEX.sub(canonical, text)


def fund_query(query: str) -> bool:
    return bool(_INDEX.search(query) or re.search(r"ETF|基金|LOF|(?<!\d)(?:15|51|56|58)\d{4}(?!\d)", query, re.I))


def fund_only(query: str) -> bool:
    return (fund_query(query) and not COMPARE.search(query)
            and not re.search(r"个股|股票|成分股|重仓股|以及|和|与|、|对应的基金", query))


def index_family(query: str) -> str | None:
    """An index name alone never identifies an individual listed fund."""
    match = _INDEX.search(query)
    if not match:
        return None
    rest = query[:match.start()] + query[match.end():]
    if re.fullmatch(r"(?:请|帮我|再|想|换成|换个|看看|分析|研究|一下|指数|基金|ETF|的|行情|走势|"
                    r"表现|持仓|怎么样|如何|呢|吧|[，,。？?\s])*", rest, re.I):
        return normalize_index(match[0])
    return None


def needs_history(query: str) -> bool:
    """Only carry a prior subject into an elliptical follow-up or comparison."""
    if COMPARE.search(query) or re.search(r"相比|比起来|两者|这两只", query):
        if len(set(re.findall(r"(?<!\d)\d{6}(?!\d)", query))) >= 2:
            return False
        if re.search(r"两者|这两只|它|上一个|^(?:请|再|帮我|拿)?(?:和|与|跟)", query):
            return True
        return not re.search(r"和|与|跟|、|vs", query, re.I)
    if re.search(r"(?<!\d)\d{6}(?!\d)", query) or _INDEX.search(query):
        return False
    if re.search(r"它|这(?:家|个|只|支|款)|该(?:股|公司|基金|ETF)|这股|上述|刚才|上一[个轮只]|前者|后者|第[一二三123]个", query, re.I):
        return True
    # Unqualified metrics ("再看看现金流", "估值呢") refer to the last target.
    # A standalone company/fund name or a new analysis request must start clean.
    rest = re.sub(r"请|帮我|继续|再|看看|看下|查一?下|分析|一下|补充|讲讲|说说|重点|详细|"
                  r"近期|最近|近|过去|现在|当前|最新|今天|今年|去年|[一二三四五六十两\d]+[日天月年季度]|"
                  r"怎么样|如何|多少|还有|哪些|什么|有无|是否|值得|可以|买入|买|卖出|持有|"
                  r"的|呢|吧|吗|和|与|[，,。？?、\s]", "", query)
    for pattern in (*_STOCK.values(), *_FUND.values(), r"PE|PB|市盈率|市净率|风险|分红|业绩|北向|展望|前景|增速|理由|原因|给出|为什么"):
        rest = re.sub(pattern, "", rest, flags=re.I)
    return not rest


def dimensions(query: str, *, fund: bool) -> set[str] | None:
    """None means that the question needs flexible planning, not a fixed bundle."""
    if len(query) > 80 or DETAIL.search(query) or re.search("不看|不要|不用|不需要|排除|除了|无需", query):
        return None
    rules = _FUND if fund else _STOCK
    selected = {name for name, pattern in rules.items() if re.search(pattern, query, re.I)}
    if not fund and re.search("PE|PB|市盈率|市净率", query, re.I):
        if re.search("历史|[五5]年", query):
            selected.add("get_valuation")
        if not selected.intersection({"get_valuation", "get_industry"}) or re.search("动态|静态|行情", query):
            selected.add("get_market_data")
    limited = re.search("仅看|只看|只要|只分析|仅分析|只比较|只对比", query)
    if limited and not selected:
        return None
    if not limited and not fund and (PERSONA.search(query) or re.search("低估|高估|价值陷阱|最大.*风险", query)):
        selected.update(("get_financials", "get_valuation"))
    overview = (_GENERAL.search(query) or re.search("分析|怎么看|怎么样|风险|评估|诊断|看看", query)
                or re.fullmatch(r"\s*\d{6}\s*", query))
    if not limited and ((not selected and overview) or re.search("全面|综合|整体", query)):
        selected.update(("get_etf_info", "get_etf_performance") if fund else
                        ("get_market_data", "get_valuation", "get_financials"))
    return selected or None


def menu(query: str) -> set[str] | None:
    fund = fund_query(query)
    selected = dimensions(query, fund=fund)
    if not selected:
        return None
    if fund and re.search("个股|股票和|基金和|对比|比较|以及", query):
        return None
    if not fund:
        # Preserve the fund tools if a name alone has not yet identified the type.
        if re.search("溢价|折价|净值|IOPV|持仓|重仓|成分|集中度", query, re.I):
            selected.update(dimensions(query, fund=True) or ETF)
        elif "get_market_data" in selected and not PERSONA.search(query):
            selected.add("get_etf_info")
    if PERSONA.search(query):
        selected.add(REVIEW)
    return selected | {RESOLVE}
