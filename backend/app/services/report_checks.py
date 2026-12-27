"""Reconcile structured Markdown report tables before publishing and saving."""
import math
import re


_TABLE = re.compile(r"(?m)(?:^[ \t]*\|[^\n]+\|[ \t]*(?:\n|$)){3,}")
_TOTAL_ROWS = {"合计", "总计", "总分", "综合评分", "总得分"}
_TOTAL = re.compile(
    r"(?P<label>(?:综合评分|综合得分|总评分|总分|总得分)[ \t*：:为]*(?:\n[ \t*]*)?)"
    r"\d{1,3}(?:\.\d+)?\s*(?:[/／]\s*100(?:\s*分)?|分)")


def _cells(line):
    return [v.strip().replace("**", "") for v in line.strip().strip("|").split("|")]


def _points(value):
    match = re.fullmatch(r"(\d{1,3})(?:\.0+)?\s*[分%％]?", value)
    return int(match[1]) if match else None


def _score(lines, weights, points):
    """Scores are awarded points, not ratings to multiply by the weight."""
    weight = score = 0
    seen = set()
    for line in lines[2:]:
        cells = _cells(line)
        if len(cells) <= max(weights, points):
            return None
        if cells[0] in _TOTAL_ROWS:
            continue
        w, p = _points(cells[weights]), _points(cells[points])
        if not cells[0] or cells[0] in seen or not w or p is None or p > w:
            return None
        seen.add(cells[0])
        weight += w
        score += p
    return score if weight == 100 and len(seen) >= 2 else None


def _annual(lines, header, fields):
    """Use the same unrounded-yuan calculations as the evidence panel."""
    years = fields.get("年份") or []
    if not years or header[0] not in {"年份", "年度", "年报年度", "报告期", "财年"}:
        return False
    columns = {}
    for col, label in enumerate(header):
        if not re.search("同比|增速|增长率", label) or re.search("利润率|净利率|扣非|预测", label):
            continue
        if re.search("营收|营业总?收入", label):
            key = "营收同比历史(%)"
        elif re.search("净利|归母", label):
            key = "归母净利润同比历史(%)"
        else:
            continue
        history = fields.get(key)
        if isinstance(history, list) and len(history) == len(years):
            columns[col] = dict(zip(map(str, years), history))
    if not columns:
        return False
    changed = False
    for i, line in enumerate(lines[2:], 2):
        cells = _cells(line)
        year = cells[0].removesuffix("年")
        if len(cells) != len(header) or year not in years:
            continue
        for col, rates in columns.items():
            value = rates[year]
            cells[col] = (f"{value:+.2f}%" if isinstance(value, (float, int)) and math.isfinite(value)
                          else "暂无数据")
        lines[i] = "| " + " | ".join(cells) + " |"
        changed = True
    return changed


def reconcile(text, snapshots):
    financials = [s["fields"] for s in snapshots if s.get("tool") == "get_financials"]
    single = len({s.get("code") for s in snapshots}) <= 1
    scores = []

    def table(match):
        raw = match[0]
        lines = raw.splitlines()
        header = [re.sub(r"[（(](?:分|%)[）)]$", "", c).strip() for c in _cells(lines[0])]
        if single and "权重" in header and "得分" in header:
            weights, points = header.index("权重"), header.index("得分")
            score = _score(lines, weights, points)
            for i, line in enumerate(lines[2:], 2):
                cells = _cells(line)
                if len(cells) > points and cells[0] in _TOTAL_ROWS:
                    if score is not None:
                        cells[weights] = "100"
                    cells[points] = str(score) if score is not None else "暂不展示"
                    lines[i] = "| " + " | ".join(cells) + " |"
            scores.append(score)
        elif single and len(financials) == 1 and _annual(lines, header, financials[0]):
            lines += ["", "同比按相邻年报原值计算，公式为（本年金额 ÷ 上年金额 − 1）× 100%。缺年或基期非正时不列示。"]
        else:
            return raw
        return "\n".join(lines) + ("\n" if raw.endswith("\n") else "")

    text = _TABLE.sub(table, text)
    if not single or (not scores and not _TOTAL.search(text)):
        return text, []
    if len(scores) != 1 or scores[0] is None:
        return _TOTAL.sub(r"\g<label>暂不展示", text), ["评分分项或权重无法核对，未采用模型总分"]
    total = f"{scores[0]}/100"
    text, count = _TOTAL.subn(lambda m: m["label"] + total, text)
    if not count:
        text = text.rstrip() + f"\n\n### 综合评分\n**{total}**"
    return text, []
