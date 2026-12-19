"""Dimension 4 · A-share 同业对标 — 同行业公司 PE/PB 分位对比.

Data: eastmoney push2 API.
"""

from __future__ import annotations

import logging
from typing import Any

import numpy as np
import requests

from backend.app.services.fetchers.utils import (
    _em_get, EM_PUSH2, EM_UT, eastmoney_secid,
    normalize_code, safe_fetch, to_num, _HEADERS,
)

logger = logging.getLogger(__name__)


def fetch_peers(ticker: str, industry: str = "", top_n: int = 10) -> dict[str, Any]:
    code = normalize_code(ticker)
    return safe_fetch(lambda: _fetch(code, industry, top_n), default={})


def _fetch(code: str, industry: str, top_n: int) -> dict:
    out: dict[str, Any] = {}

    # 1. Target metrics from eastmoney push2
    target = _em_stock_metrics(code)
    out["target"] = target

    # 2. Find industry from eastmoney if not provided
    if not industry:
        industry = _em_get_industry(code)

    if not industry:
        out["peers"] = []
        out["peer_count"] = 0
        out["_status"] = "ok"
        return out

    # 3. Get peer list from eastmoney clist filtered by industry
    peer_codes = _em_industry_peers(industry, exclude=code)
    if not peer_codes:
        out["peers"] = []
        out["peer_count"] = 0
        out["_status"] = "ok"
        return out

    # 4. Get metrics for each peer (limit to 20)
    peer_metrics = []
    for pc in peer_codes[:20]:
        m = _em_stock_metrics(pc)
        if m.get("name"):
            peer_metrics.append({"code": pc, **m})

    # 5. PE/PB percentiles
    if target.get("pe_ttm"):
        pe_vals = sorted([p["pe_ttm"] for p in peer_metrics if p.get("pe_ttm") and p["pe_ttm"] > 0])
        if pe_vals and target["pe_ttm"] > 0:
            rank = sum(1 for v in pe_vals if v < target["pe_ttm"])
            out["pe_percentile"] = round(rank / len(pe_vals) * 100, 1)
            out["pe_median"] = round(float(np.median(pe_vals)), 2)

    if target.get("pb"):
        pb_vals = sorted([p["pb"] for p in peer_metrics if p.get("pb") and p["pb"] > 0])
        if pb_vals and target["pb"] > 0:
            rank = sum(1 for v in pb_vals if v < target["pb"])
            out["pb_percentile"] = round(rank / len(pb_vals) * 100, 1)
            out["pb_median"] = round(float(np.median(pb_vals)), 2)

    peer_metrics.sort(key=lambda p: p.get("market_cap") or 0, reverse=True)
    out["peers"] = peer_metrics[:top_n]
    out["peer_count"] = len(peer_metrics)
    out["_status"] = "ok"
    return out


def _em_get_industry(code: str) -> str | None:
    """Get industry name from eastmoney push2 stock info."""
    try:
        secid = eastmoney_secid(code)
        resp = _em_get(f"{EM_PUSH2}/stock/get", params={
            "secid": secid, "fields": "f127", "ut": EM_UT,
        })
        data = (resp or {}).get("data") or {}
        ind = data.get("f127", "")
        return str(ind).strip() if ind else None
    except Exception:
        return None


def _em_industry_peers(industry: str, exclude: str = "", limit: int = 50) -> list[str]:
    """Get peer stock codes in the same industry from eastmoney clist."""
    codes = []
    try:
        params = {
            "pn": "1", "pz": str(limit),
            "po": "1", "np": "1",
            "ut": EM_UT,
            "fltt": "2", "invt": "2",
            "fid": "f20",
            "fs": f"b:{industry}",
            "fields": "f12",
        }
        resp = _em_get(f"{EM_PUSH2}/clist/get", params=params)
        if resp:
            items = (resp.get("data") or {}).get("diff") or []
            for item in items:
                c = str(item.get("f12", "")).strip()
                if c and c != exclude:
                    codes.append(c)
    except Exception:
        pass
    return codes


def _em_stock_metrics(code: str) -> dict[str, Any]:
    """Get brief metrics via eastmoney push2."""
    try:
        secid = eastmoney_secid(code)
        url = f"https://push2.eastmoney.com/api/qt/stock/get?secid={secid}&fields=f57,f58,f43,f164,f167,f116,f170&ut={EM_UT}"
        r = requests.get(url, timeout=8, proxies={"http": None, "https": None}, headers=_HEADERS)
        data = (r.json().get("data") or {})

        def _pe(v):
            n = to_num(v)
            return round(n / 100, 2) if n is not None else None

        name = data.get("f58", code)
        return {
            "name": name if name and not name.isdigit() else code,
            "price": _pe(data.get("f43")),
            "pe_ttm": _pe(data.get("f164")),
            "pb": _pe(data.get("f167")),
            "market_cap": to_num(data.get("f116")),
            "daily_change_pct": to_num(data.get("f170")),
        }
    except Exception:
        return {"name": code, "price": None, "pe_ttm": None, "pb": None, "market_cap": None}
