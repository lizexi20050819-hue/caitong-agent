import pytest

from backend.app.services import evidence
from backend.app.services.fetchers.fetch_financials import _growth_history
from backend.app.services.report_checks import reconcile
from backend.app.services.run_context import RunContext


SCORES = """### 综合评分
**62/100** — 说明
综合评分：62 / 100｜说明

|维度|权重|得分|依据|
|---|---:|---:|---|
|盈利|25|22|A|
|成长|20|7|B|
|估值|20|13|C|
|稳健|15|14|D|
|资金|10|7|E|
|回报|10|7|F|
|合计|100|62|未核对|
"""


def test_score_is_the_same_in_result_history_and_summary():
    ctx = RunContext("id", "cid", "guest", messages=[{"role": "assistant", "content": SCORES}])
    payload = {"response": SCORES, "conclusion": SCORES}
    evidence.attach(ctx, payload)
    text = payload["response"]
    assert text == payload["conclusion"] == ctx.messages[-1]["content"]
    assert text.count("70/100") == 2 and "62" not in text and "| 100 | 70 |" in text
    assert not payload["evidence"]["flags"]


def test_missing_score_is_repaired_inside_details():
    lead = "## 简明结论\n\n收入增长放慢。\n\n## 详细分析\n\n"
    table = SCORES[SCORES.index("|维度"):]
    text, flags = reconcile(lead + table, [])
    assert not flags and text.startswith(lead)
    assert text.count("70/100") == 1 and "| 100 | 70 |" in text


@pytest.mark.parametrize("invalid", ["回报|9|7", "回报|10|11", "回报|10|待定", "盈利|10|7"])
def test_invalid_scores_are_withheld(invalid):
    text, flags = reconcile(SCORES.replace("回报|10|7", invalid), [])
    assert flags and "62/100" not in text and "62 / 100" not in text


def test_precision_requires_consensus_at_display_precision():
    rows = [{"code": "600519", "fields": {"静态市盈率": v}} for v in (23.2566, 23.26)]
    assert not evidence.audit("静态市盈率 23.26", rows)
    assert evidence.audit("静态市盈率 23.25", rows)
    rows[1]["fields"]["静态市盈率"] = 23.30
    assert evidence.audit("静态市盈率 23.26", rows)


def test_annual_rates_are_aligned_and_skip_invalid_bases():
    rows = [{"REPORT_DATE": f"{y}-12-31", "v": v} for y, v in
            [(2018, 0), (2019, -10), (2020, 110), (2021, 125), (2023, 5), (2024, None), (2025, 7)]]
    assert _growth_history(rows, "v") == [None, None, None, 13.64, None, None, None]


def test_yoy_table_and_double_digit_claim():
    fields = {"年份": ["2020", "2021", "2022"], "营收同比历史(%)": [None, 11.71, 16.53],
              "归母净利润同比历史(%)": [None, 12.34, 19.55]}
    snapshots = [{"tool": "get_financials", "code": "600519", "fields": fields}]
    table = """| 年度 | 营收同比 | 净利润同比 |
|---|---|---|
|2021|暂无数据|暂无数据|
|2022|+99%|+19.55%|
"""
    updated, flags = reconcile(table, snapshots)
    assert not flags and "原值计算" in updated
    assert "11.71%" in updated and "12.34%" in updated and "99%" not in updated
    claim = "2021—2022 年营收与归母净利润连续两年双位数增长"
    assert not evidence.audit(claim, snapshots)
    fields["营收同比历史(%)"][1] = None
    assert evidence.audit(claim, snapshots)
    assert "暂无数据" in reconcile(table, snapshots)[0]
