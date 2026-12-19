"""Tests for Sina backup sources (no network — all remote calls mocked)."""

from __future__ import annotations

import pytest

from backend.app.services.fetchers import utils
from backend.app.services.fetchers.fetch_capital_flow import (
    _parse_sina_flow_rows,
)


@pytest.fixture(autouse=True)
def _reset_list_caches():
    """Module-level caches would leak between tests."""
    utils._stock_list_cache = None
    utils._fund_list_cache = None
    yield
    utils._stock_list_cache = None
    utils._fund_list_cache = None


# ── Sina market prefix ────────────────────────────────────────────────────────


def test_sina_market_prefix():
    assert utils.sina_market_prefix("600519") == "sh"
    assert utils.sina_market_prefix("000001") == "sz"
    assert utils.sina_market_prefix("300750") == "sz"
    assert utils.sina_market_prefix("920000") == "bj"   # 北交所
    assert utils.sina_market_prefix("430047") == "bj"


# ── MoneyFlow row parsing ─────────────────────────────────────────────────────

SINA_ROWS = [
    {"opendate": "2026-08-10", "netamount": "100000000.0",
     "r0_net": "60000000.0", "r1_net": "-10000000.0", "r2_net": "-20000000.0", "r3_net": "-30000000.0"},
    {"opendate": "2026-08-11", "netamount": "50000000.0",
     "r0_net": "20000000.0", "r1_net": "30000000.0", "r2_net": "-40000000.0", "r3_net": "-10000000.0"},
]


def test_parse_sina_flow_rows_main_is_super_plus_large():
    """主力净流入 = 超大单 + 大单 (eastmoney-compatible definition)."""
    records = _parse_sina_flow_rows(SINA_ROWS)
    # 6000万 + (-1000万) = 5000万 → 5000.0 (万)
    assert records[0]["主力净流入(万)"] == 5000.0
    assert records[0]["超大单净流入(万)"] == 6000.0
    assert records[0]["大单净流入(万)"] == -1000.0
    assert records[0]["中单净流入(万)"] == -2000.0
    assert records[0]["小单净流入(万)"] == -3000.0
    assert records[0]["日期"] == "2026-08-10"


def test_parse_sina_flow_rows_missing_fields_are_unknown():
    records = _parse_sina_flow_rows([{"opendate": "2026-08-12"}])
    assert records[0]["主力净流入(万)"] is None
    assert records[0]["超大单净流入(万)"] is None


def test_parse_sina_flow_rows_preserves_order():
    records = _parse_sina_flow_rows(SINA_ROWS)
    assert [r["日期"] for r in records] == ["2026-08-10", "2026-08-11"]


# ── Stock list fallback chain ─────────────────────────────────────────────────


def test_em_stock_map_uses_sina_and_writes_cache(tmp_path, monkeypatch):
    fake = {f"股票{i}": f"{i:06d}" for i in range(1, 1001)}
    monkeypatch.setattr(utils, "sina_stock_map", lambda: fake)
    monkeypatch.setattr(utils, "_local_cache_path",
                        lambda name: str(tmp_path / name))

    result = utils.em_stock_map()
    assert result == fake
    # Offline cache refreshed on successful live fetch
    import json
    cached = json.loads((tmp_path / "stock_list.json").read_text(encoding="utf-8"))
    assert cached == fake


def test_em_stock_map_falls_back_to_local_cache(tmp_path, monkeypatch):
    local = {"本地缓存股": "000001"}
    monkeypatch.setattr(utils, "sina_stock_map", lambda: {})
    monkeypatch.setattr(utils, "_local_cache_path",
                        lambda name: str(tmp_path / name))
    (tmp_path / "stock_list.json").write_text(
        '{"本地缓存股": "000001"}', encoding="utf-8")

    result = utils.em_stock_map()
    assert result == local


def test_sina_fund_map_classifies_type_from_prefix(monkeypatch):
    """Sina rows have no type field — classify ETF/LOF by code prefix."""
    rows = [
        {"code": "510300", "name": "沪深300ETF华泰柏瑞", "trade": "3.9"},
        {"code": "160127", "name": "某某LOF", "trade": "1.2"},
    ]
    monkeypatch.setattr(utils, "_sina_get_json", lambda url, params: rows)

    items = utils.sina_fund_map()
    by_name = {i["name"]: i for i in items}
    assert by_name["沪深300ETF华泰柏瑞"]["type"] == "ETF"
    assert by_name["某某LOF"]["type"] == "LOF"


def test_em_fund_map_merges_local_cache_when_sina_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(utils, "sina_fund_map", lambda: [])
    monkeypatch.setattr(utils, "_local_cache_path",
                        lambda name: str(tmp_path / name))
    (tmp_path / "fund_list.json").write_text(
        '{"旧基金": [{"code": "501000", "name": "旧基金", "type": "LOF"}]}',
        encoding="utf-8")

    fund_map = utils.em_fund_map()
    assert fund_map["旧基金"][0]["code"] == "501000"
