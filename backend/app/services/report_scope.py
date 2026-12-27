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
_TRADE = re.compile("买点|卖点|买入|卖出|入手|入场|进场|上车|建仓|加仓|减仓|出手|止盈|止损|持有|买|卖")
_GENERAL = re.compile("全面|综合|整体|值得|投资价值|买入|买点|卖点|能买|能卖|卖出|入手|入场|二选一|哪个好|如何选择|对比|比较")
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


# Only the deterministic tool shortcut needs a fully recognised question.
# Conversational replies with unknown wording can still use topic hints.
_FRAMING = re.compile(
    r"直接|明确|简单|干脆|到底|究竟|就说|直说|告诉我|回答我|我想知道|我只想知道|"
    r"给我个结论|给我一个结论|能否|麻烦你?|说白了|你建议|你觉得|你认为|能不能|可不可以|"
    r"请问|帮我|请|[，,。？?、！!\s]")
_CONTINUATION = re.compile(
    r"^(?:那|所以|如果|假如|要是|比如|那么|不过|但|可我|我|你|为啥|怎么|还能|还有|接着|"
    r"现在|目前|后面|接下来|具体|再|说|换句话|按|基于|结合|照你|根据|到底|用|能否|能不能|第[一二三四五六七八九十\d])")
_SWITCH = re.compile(r"换成|换一?只|换个标的|改看|改成|另一个标的|不看.+看")
_FOLLOWUP_WORDS = re.compile(
    r"为什么|什么时候|怎么回事|怎么办|怎么看|怎么判断|怎么理解|什么意思|多少钱|"
    r"是不是|有没有|能不能|可不可以|适不适合|值不值得|要不要|该不该|好不好|贵不贵|大不大|高不高|"
    r"你觉得|你认为|请问|请|帮我|继续|再|看看|看下|查一?下|分析|一下|补充|讲讲|说说|重点|详细|解释|具体|"
    r"近期|最近|近|过去|现在|目前|当前|最新|今天|今年|去年|短期|长期|短线|长线|后续|之后|接下来|"
    r"[一二三四五六十两\d]+[日天月年季度]|"
    r"怎么样|如何|多少|还有|哪些|什么|有无|是否|值得|适合|合适|可以|应该|投资价值|机会|时机|时候|价位|"
    r"上涨|下跌|涨到|跌到|回调到|回调|等到|已经|如果|我|等|涨|跌|空间|潜力|理由|原因|给出|风险|业绩|展望|前景|增速|"
    r"它|这只股(?:票)?|这个|这家|该股|那|还|能|会|要|不|是|个|好|大|高|低|贵|便宜|了|的|呢|吧|吗|啊|么|和|与|"
    r"[，,。？?、！!\s]")
_METRICS = re.compile("|".join((*_STOCK.values(), *_FUND.values(), "PE|PB|市盈率|市净率")), re.I)


def implicit_subject(query: str) -> bool:
    """True only when the entire question consists of known follow-up language."""
    if not query.strip() or _INDEX.search(query) or re.search(r"\d{6}", query):
        return False
    rest = _METRICS.sub("", _TRADE.sub("", _FRAMING.sub("", query)))
    return not _FOLLOWUP_WORDS.sub("", rest)


def trade_followup(query: str) -> bool:
    return bool(_TRADE.search(query)) and implicit_subject(query)


def needs_history(query: str) -> bool:
    """Only carry a prior subject into an elliptical follow-up or comparison."""
    if COMPARE.search(query) or re.search(r"相比|比起来|两者|这两只", query):
        if len(set(re.findall(r"(?<!\d)\d{6}(?!\d)", query))) >= 2:
            return False
        if re.search(r"两者|这两只|它|上一个|^(?:请|再|帮我|拿)?(?:和|与|跟)", query):
            return True
        return not re.search(r"和|与|跟|、|vs", query, re.I)
    if re.search(r"(?<!\d)\d{6}(?!\d)", query) or _INDEX.search(query) or _SWITCH.search(query):
        return False
    if implicit_subject(query):
        return True
    # A name before an otherwise complete question is a new target, even
    # when the question starts with a polite request ("告诉我比亚迪能不能买").
    core = _FRAMING.sub("", query)
    if re.match(r"^(?:分析|看看|查下|查一下|研究|评估)", core):
        return bool(re.search(r"它|这只|该股|这家|上次|刚才", core))
    if _CONTINUATION.match(core) or _CONTINUATION.match(query.strip()):
        return True
    if re.search(r"它|这(?:家|个|只|支|款)|该(?:股|公司|基金|ETF)|这股|上述|刚才|上一[个轮只]|前者|后者|第[一二三123]个", query, re.I):
        return True
    return False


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
    overview = (_GENERAL.search(query) or trade_followup(query)
                or re.search("分析|怎么看|怎么样|风险|评估|诊断|看看", query)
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
