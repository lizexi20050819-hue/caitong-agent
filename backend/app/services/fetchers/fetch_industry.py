"""Dimension 7 · A-share 行业分类与景气度.

Data sourced from eastmoney push2 APIs (industry info embedded in stock data).
"""

from __future__ import annotations

import logging
from typing import Any

from backend.app.services.fetchers.utils import (
    _em_get, EM_PUSH2, EM_PUSH2_HIS, EM_UT, EM_DATACENTER,
    eastmoney_secid, normalize_code, safe_fetch, to_num,
)

logger = logging.getLogger(__name__)

INDUSTRY_ESTIMATES: dict[str, dict] = {
    "白酒": {"growth": "+6%/年", "tam": "¥7500 亿", "lifecycle": "成熟期"},
    "光学光电子": {"growth": "+30%/年", "tam": "¥420 亿", "lifecycle": "成长期"},
    "半导体": {"growth": "+18%/年", "tam": "¥7800 亿", "lifecycle": "成长期"},
    "医药生物": {"growth": "+10%/年", "tam": "¥3.2 万亿", "lifecycle": "成熟期"},
    "电池": {"growth": "+22%/年", "tam": "¥1.8 万亿", "lifecycle": "成长期"},
    "银行": {"growth": "+4%/年", "tam": "—", "lifecycle": "成熟期"},
    "钢铁": {"growth": "-2%/年", "tam": "—", "lifecycle": "成熟期/衰退期"},
    "汽车": {"growth": "+8%/年", "tam": "¥5.6 万亿", "lifecycle": "成熟期"},
    "房地产开发": {"growth": "-5%/年", "tam": "—", "lifecycle": "衰退期"},
    "证券": {"growth": "+10%/年", "tam": "—", "lifecycle": "成熟期"},
    "保险": {"growth": "+8%/年", "tam": "¥5.4 万亿", "lifecycle": "成熟期"},
    "电力": {"growth": "+5%/年", "tam": "—", "lifecycle": "成熟期"},
    "煤炭开采": {"growth": "+2%/年", "tam": "—", "lifecycle": "成熟期"},
    "计算机应用": {"growth": "+15%/年", "tam": "¥2.1 万亿", "lifecycle": "成长期"},
    "通信设备": {"growth": "+12%/年", "tam": "¥1.5 万亿", "lifecycle": "成长期"},
    "消费电子": {"growth": "+8%/年", "tam": "¥3.2 万亿", "lifecycle": "成熟期"},
    "食品加工": {"growth": "+7%/年", "tam": "¥2.8 万亿", "lifecycle": "成熟期"},
    "医疗器械": {"growth": "+15%/年", "tam": "¥8500 亿", "lifecycle": "成长期"},
    "军工": {"growth": "+12%/年", "tam": "¥1.1 万亿", "lifecycle": "成长期"},
    "新能源": {"growth": "+20%/年", "tam": "¥2.5 万亿", "lifecycle": "成长期"},
    "有色金属": {"growth": "+3%/年", "tam": "—", "lifecycle": "成熟期"},
    "基础化工": {"growth": "+5%/年", "tam": "—", "lifecycle": "成熟期"},
}

_PREFIX_MAP: dict[str, str] = {
    "600519": "白酒", "000858": "白酒", "000568": "白酒", "600809": "白酒",
    "601398": "银行", "600036": "银行", "000001": "银行", "601939": "银行",
    "600030": "证券", "601688": "证券", "601318": "保险",
    "600276": "医药生物", "000538": "医药生物", "300760": "医疗器械",
    "300750": "电池", "002594": "汽车", "600104": "汽车",
    "601857": "石油石化", "600028": "石油石化",
    "601088": "煤炭开采", "600585": "建筑材料",
    "000002": "房地产开发", "600048": "房地产开发",
    "002415": "计算机应用", "300124": "计算机应用", "002230": "计算机应用",
    "000063": "通信设备", "600703": "光学光电子",
    "002475": "消费电子", "601012": "新能源",
    "600900": "电力", "601899": "有色金属",
    "600887": "食品加工", "000333": "消费电子",
}


def fetch_industry(ticker: str) -> dict[str, Any]:
    code = normalize_code(ticker)
    return safe_fetch(lambda: _fetch(code), default={})


def _fetch(code: str) -> dict:
    out: dict[str, Any] = {}

    # Layer 1: built-in prefix map (instant, covers 43 common stocks)
    industry_name = _PREFIX_MAP.get(code)

    # Layer 2: eastmoney push2 stock info
    if not industry_name:
        industry_name = _em_stock_industry(code)

    out["industry_name"] = industry_name or "未知"

    # Fill industry estimates from knowledge base
    if industry_name:
        for key, est in INDUSTRY_ESTIMATES.items():
            if key in industry_name:
                out.update({f"industry_{k}": v for k, v in est.items()})
                break

    # Industry PE & peer ranking from eastmoney
    if industry_name and industry_name != "未知":
        _fill_industry_peers(out, code, industry_name)

    out.setdefault("industry_pe_avg", None)
    out.setdefault("industry_pe_median", None)
    out.setdefault("industry_rank_by_mcap", None)
    out.setdefault("industry_company_count", None)
    out["_status"] = "ok"
    return out


def _em_stock_industry(code: str) -> str | None:
    """Get industry name from eastmoney stock info."""
    try:
        secid = eastmoney_secid(code)
        resp = _em_get(f"{EM_PUSH2}/stock/get", params={
            "secid": secid,
            "fields": "f100,f127",  # industry code, industry name
            "ut": EM_UT,
        })
        data = (resp or {}).get("data") or {}
        ind = data.get("f127") or data.get("f100")
        if ind and str(ind).strip():
            return str(ind).strip()
    except Exception:
        pass
    return None


def _fill_industry_peers(out: dict, code: str, industry_name: str) -> None:
    """Fetch industry peers from eastmoney clist to compute PE avg and rank."""
    try:
        # Use clist API filtered by industry
        params = {
            "pn": "1", "pz": "200",
            "po": "1", "np": "1",
            "ut": EM_UT,
            "fltt": "2", "invt": "2",
            "fid": "f20",  # sort by market cap
            "fs": f"b:{industry_name}",  # filter by industry plate
            "fields": "f2,f3,f12,f14,f20,f21",
        }
        resp = _em_get(f"{EM_PUSH2}/clist/get", params=params)
        if resp is None:
            return

        items = (resp.get("data") or {}).get("diff") or []
        if not items:
            return

        out["industry_company_count"] = len(items)

        # Compute average PE from available data
        pe_vals = []
        mcap_rank = None
        for idx, item in enumerate(items):
            item_code = str(item.get("f12", ""))
            pe = to_num(item.get("f9"))  # PE field in clist
            if pe and pe > 0:
                pe_vals.append(pe)
            if item_code == code:
                mcap_rank = idx + 1

        if pe_vals:
            out["industry_pe_avg"] = round(sum(pe_vals) / len(pe_vals), 2)
            out["industry_pe_median"] = round(sorted(pe_vals)[len(pe_vals) // 2], 2)
        if mcap_rank:
            out["industry_rank_by_mcap"] = mcap_rank
            out["industry_rank_pct"] = round(mcap_rank / len(items) * 100, 1)
    except Exception:
        pass
