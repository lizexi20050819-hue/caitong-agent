"""Source contracts and regression cases for the December 2026 data audit."""
from datetime import date, datetime, timedelta
from importlib import import_module
from unittest.mock import Mock

from backend.app.services import evidence, tools
from backend.app.services.fetchers import utils

valuation = import_module("backend.app.services.fetchers.fetch_valuation")
industry = import_module("backend.app.services.fetchers.fetch_industry")
research = import_module("backend.app.services.fetchers.fetch_research")
lhb = import_module("backend.app.services.fetchers.fetch_lhb")
financials = import_module("backend.app.services.fetchers.fetch_financials")
END = date(2026, 12, 18)


def test_valuation_date_window_and_positive_samples(monkeypatch):
    monkeypatch.setattr(valuation, "today", lambda: END)
    rows = [{"SECURITY_CODE": "600519", "TRADE_DATE": str(END - timedelta(days=i)),
             "PE_TTM": 10 if i == 0 else 20, "PB_MRQ": 2} for i in range(1830)]
    rows[2]["PE_TTM"] = -3
    rows[-1]["PE_TTM"] = 1000
    rows.extend([rows[0], {**rows[0], "SECURITY_CODE": "000001", "PE_TTM": 1}])
    monkeypatch.setattr(valuation, "valuation_rows", lambda *_: (rows, len(rows)))
    data = tools.get_valuation.invoke({"ticker": "600519"})
    assert data["PE_5年最低"] == 10 and data["PE_5年最高"] == 20
    assert data["PE有效数"] == 1825 and data["PB有效数"] == 1826
    assert data["PE_当前分位(%)"] == 0 and data["PB_5年中位"] == 2
    del rows[100:]
    partial = tools.get_valuation.invoke({"ticker": "600519"})
    assert partial["PE_当前分位(%)"] is None and "不足" in partial["提示"]


def test_industry_requires_valid_cohort(monkeypatch):
    target = {"SECURITY_CODE": "600519", "BOARD_CODE": "016165", "BOARD_NAME": "白酒Ⅱ",
              "TRADE_DATE": str(END), "PE_TTM": 20, "TOTAL_MARKET_CAP": 100}
    monkeypatch.setattr(industry, "history", lambda _: {END: target})
    rows = [{**target, "SECURITY_CODE": "000858", "TOTAL_MARKET_CAP": 10, "PE_TTM": -1},
            target, {**target, "SECURITY_CODE": "000568", "TOTAL_MARKET_CAP": 30, "PE_TTM": 10}]
    query = Mock(return_value=(rows, 3))
    monkeypatch.setattr(industry, "valuation_rows", query)
    result = tools.get_industry.invoke({"ticker": "600519"})
    assert "016165" in query.call_args.args[0] and str(END) in query.call_args.args[0]
    assert result["行业内公司数"] == 3 and result["行业内市值排名"] == 1
    assert result["行业PE样本数"] == 2 and result["行业PE均值"] == result["行业PE中位数"] == 15
    assert "TAM" not in result and "行业增速" not in result
    rows[0]["TRADE_DATE"] = "2026-12-17"
    assert tools.get_industry.invoke({"ticker": "600519"})["行业内公司数"] is None
    monkeypatch.setattr(industry, "history", lambda _: {})
    assert tools.get_industry.invoke({"ticker": "600519"})["行业"] is None


def test_quote_multiple_mapping(monkeypatch):
    monkeypatch.setattr(utils, "_em_get", lambda *a, **k: {"data": {"f43": 5000, "f162": 1000, "f164": 2000}})
    monkeypatch.setattr(utils, "_request_json", lambda *a, **k: {})
    assert utils.em_realtime("600519")["pe_ttm"] == 20
    fields = [""] * 54
    fields[2], fields[39], fields[52] = "600519", "20", "10"
    monkeypatch.setattr(utils, "_request_json", lambda *a, **k: {"data": {"sh600519": {"qt": {"sh600519": fields}}}})
    assert utils.tx_realtime("600519")["pe_ttm"] == 20


def test_weekend_vs_stale(monkeypatch):
    clock = Mock()
    clock.now.return_value = datetime(2026, 12, 19, 12)
    monkeypatch.setattr(evidence, "datetime", clock)
    for day, weekend in [("2026-12-18", True), ("2026-12-17", False)]:
        raw = {"行情时间": day, "最新价": 1, "涨跌幅%": 0}
        result = evidence.capture("get_market_data", "600519", raw, [])
        assert ("交易时段" in result) == weekend
        assert ("非当日行情，请核对交易日期" in result["核对提示"]) != weekend


def test_research_matching_and_eps_dedup(monkeypatch):
    monkeypatch.setattr(research, "today", lambda: END)
    row = {"publishDate": str(END), "stockCode": "600519", "orgSName": "机构A",
           "emRatingName": "买入", "predictThisYearEps": "30"}
    rows = [{**row, "publishDate": "2026-01-02", "predictThisYearEps": "15"},
            row, {**row, "stockCode": "000001"}]
    monkeypatch.setattr(research, "_em_get", lambda *a, **kw: {"data": rows, "currentYear": 2026})
    result = tools.get_research.invoke({"ticker": "600519"})
    assert result["覆盖券商数"] == 1 and result["报告数"] == 2 and result["EPS均值(元)"] == 30


def test_lhb_failure_is_not_zero(monkeypatch):
    monkeypatch.setattr(lhb, "today", lambda: END)
    data = {"success": False, "code": 9501}
    monkeypatch.setattr(lhb, "em_datacenter", lambda *a, **kw: data)
    assert "error" in tools.get_lhb_data.invoke({"ticker": "600519"})
    rows = [{"SECURITY_CODE": "600519", "TRADE_DATE": "2025-01-01"}]
    data.update(success=True, result={"data": rows})
    assert tools.get_lhb_data.invoke({"ticker": "600519"})["近30日上榜次数"] == 0
    rows.extend([dict(rows[0], TRADE_DATE=str(END))] * 2)
    assert tools.get_lhb_data.invoke({"ticker": "600519"})["近30日上榜次数"] == 1


def test_matched_balance_sheet(monkeypatch):
    row = {"REPORT_DATE": "2025-12-31", "CURRENT_RATIO": 500}
    monkeypatch.setattr(financials, "_fetch_annual_report", lambda *a, **k: [row])
    detail = dict(row, SECURITY_CODE="600519", TOTAL_CURRENT_ASSETS=100, TOTAL_CURRENT_LIAB=20, INVENTORY=30)
    monkeypatch.setattr(financials, "_em_get", lambda *a, **k: {"data": [detail]})
    result = financials.fetch_financials("600519")["financial_health"]
    assert result["current_ratio"] == 5 and result["quick_ratio"] == 3.5
    detail["SECURITY_CODE"] = "000001"
    assert financials.fetch_financials("600519")["financial_health"]["quick_ratio"] is None


def test_pb_bases_are_distinct():
    snapshots = [{"code": "600519", "fields": {k: v}} for k, v in [("PB", 7.92), ("PB(MRQ)", 6.99)]]
    assert evidence.audit("PB(MRQ) 为 6.99", snapshots) == []
    assert evidence.audit("PB(MRQ) 为 7.92", snapshots)
    assert "两种口径" in evidence.audit("市净率为 7.92", snapshots)[0]
