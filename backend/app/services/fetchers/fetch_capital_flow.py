"""Dimension 12 · A-share 资金流向 + 北向 + 大宗 + 解禁.

资金流向 sourced from Sina MoneyFlow (push2his fflow is network-blocked
in some environments); 北向/解禁 from eastmoney F10 HTTP APIs.
"""

from __future__ import annotations

import logging
from typing import Any

from backend.app.services.fetchers.utils import (
    _em_get, _sina_get_json, sina_market_prefix,
    normalize_code, safe_fetch, to_num,
)

logger = logging.getLogger(__name__)


def fetch_capital_flow(ticker: str) -> dict[str, Any]:
    code = normalize_code(ticker)
    return safe_fetch(lambda: _fetch(code), default={})


def _fetch(code: str) -> dict:
    out: dict[str, Any] = {}

    _fill_daily_flow(out, code)
    _fill_northbound(out, code)
    _fill_block_trades(out, code)
    _fill_restricted_shares(out, code)

    out["_status"] = "ok"
    return out


# ── 每日资金流向（主力/超大单/大单/中单/小单）──────────────────────────────

_SINA_MONEY_FLOW = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssl_qsfx_lscjfb"


def _parse_sina_flow_rows(rows: list[dict]) -> list[dict]:
    """Parse Sina MoneyFlow rows (元, ascending) → 万-unit records.

    Sina fields: opendate, r0_net(超大单) r1_net(大单) r2_net(中单) r3_net(小单),
    netamount. 主力净流入 = 超大单 + 大单 (same definition as eastmoney).
    """
    def _wan(row: dict, key: str) -> float | None:
        n = to_num(row.get(key))
        return round(n / 1e4, 2) if n is not None else None

    records = []
    for row in rows:
        super_net = _wan(row, "r0_net")
        large_net = _wan(row, "r1_net")
        records.append({
            "日期": str(row.get("opendate", "")),
            "主力净流入(万)": round(super_net + large_net, 2) if None not in (super_net, large_net) else None,
            "小单净流入(万)": _wan(row, "r3_net"),
            "中单净流入(万)": _wan(row, "r2_net"),
            "大单净流入(万)": large_net,
            "超大单净流入(万)": super_net,
        })
    return records


def _fill_daily_flow(out: dict, code: str) -> None:
    """Daily capital flow from Sina MoneyFlow API.

    Output: 主力/超大/大/中/小单净流入 5日 & 20日汇总 (万), 近期趋势, 每日明细.
    """
    flow: dict[str, Any] = {
        "主力净流入_5日": None, "主力净流入_20日": None,
        "超大单净流入_5日": None, "大单净流入_5日": None,
        "中单净流入_5日": None, "小单净流入_5日": None,
        "近期趋势": "无数据",
        "每日明细": [],
    }
    try:
        # API pages from oldest; num=5000 returns full history in one request
        data = _sina_get_json(_SINA_MONEY_FLOW, {
            "daima": f"{sina_market_prefix(code)}{code}", "page": "1", "num": "5000",
        })
        if not isinstance(data, list) or not data:
            out["daily_flow"] = flow
            return

        rows = sorted({r["opendate"]: r for r in data if r.get("opendate")}.values(),
                      key=lambda r: r["opendate"])[-25:]
        records = _parse_sina_flow_rows(rows)

        # 5-day and 20-day aggregates
        def aggregate(label, days, keys):
            if len(records) < days or any(to_num(r.get(k)) is None for r in rows[-days:] for k in keys):
                return None
            return round(sum(r[label + "(万)"] for r in records[-days:]), 2)

        for days in (5, 20):
            flow[f"主力净流入_{days}日(万)"] = aggregate("主力净流入", days, ("r0_net", "r1_net"))
        for index, name in enumerate(("超大单", "大单", "中单", "小单")):
            flow[name + "净流入_5日(万)"] = aggregate(name + "净流入", 5, [f"r{index}_net"])

        if flow["主力净流入_5日(万)"] is not None:
            recent_main = [r["主力净流入(万)"] for r in records[-5:]]
            if all(v > 0 for v in recent_main):
                flow["近期趋势"] = "主力持续流入"
            elif all(v < 0 for v in recent_main):
                flow["近期趋势"] = "主力持续流出"
            elif sum(recent_main) > 0:
                flow["近期趋势"] = "主力偏多"
            else:
                flow["近期趋势"] = "主力偏空"

        # Keep last 5 days detail
        flow["每日明细"] = records[-5:]

    except Exception as exc:
        logger.debug("Daily flow fetch failed for %s: %s", code, exc)

    out["daily_flow"] = flow


# ── 北向资金 ─────────────────────────────────────────────────────────────────

def _fill_northbound(out: dict, code: str) -> None:
    """Northbound holdings from F10 shareholder research API."""
    nb: dict[str, Any] = {"hold_pct": None, "hold_mcap": None, "trend": "无数据"}
    try:
        prefix = "SH" if code.startswith(("5", "6", "9")) else "SZ"
        resp = _em_get(
            "https://emweb.securities.eastmoney.com/PC_HSF10/ShareHolderResearch/PageAjax",
            params={"code": f"{prefix}{code}"},
            timeout=15,
        )
        if resp:
            # sdltgd = Top 10 circulating shareholders
            sdltgd = resp.get("sdltgd") or []
            # Look for HK / 香港 in holder names
            for holder in sdltgd[:10]:
                name = str(holder.get("HOLDER_NAME", ""))
                if any(kw in name for kw in ["香港", "HK", "香港中央结算", "沪股通", "深股通"]):
                    nb["hold_pct"] = to_num(holder.get("FREE_HOLDNUM_RATIO"))
                    nb["hold_num"] = to_num(holder.get("HOLD_NUM"))
                    break

            # gdrs = shareholder count trend
            gdrs = resp.get("gdrs") or []
            if gdrs:
                latest_gdrs = gdrs[0]
                nb["shareholder_count"] = to_num(latest_gdrs.get("HOLDER_TOTAL_NUM"))
    except Exception as exc:
        logger.debug("Northbound fetch failed for %s: %s", code, exc)

    out["northbound"] = nb


# ── 大宗交易 ─────────────────────────────────────────────────────────────────

def _fill_block_trades(out: dict, code: str) -> None:
    """Block trades — attempted via F10 API, fallback to empty."""
    bt: dict[str, Any] = {"count_60d": None, "recent_trades": [], "avg_premium_pct": None}
    try:
        prefix = "SH" if code.startswith(("5", "6", "9")) else "SZ"
        resp = _em_get(
            "https://emweb.securities.eastmoney.com/PC_HSF10/BonusFinancing/PageAjax",
            params={"code": f"{prefix}{code}"},
            timeout=15,
        )
        if resp:
            # zfmx has rights issue details; block trades may be in another section
            pass
    except Exception as exc:
        logger.debug("Block trades fetch failed for %s: %s", code, exc)

    out["block_trades"] = bt


# ── 限售解禁 ─────────────────────────────────────────────────────────────────

def _fill_restricted_shares(out: dict, code: str) -> None:
    """Restricted shares — attempted via F10 API."""
    rs: dict[str, Any] = {"upcoming_count": None, "upcoming_list": []}
    try:
        prefix = "SH" if code.startswith(("5", "6", "9")) else "SZ"
        resp = _em_get(
            "https://emweb.securities.eastmoney.com/PC_HSF10/ShareHolderResearch/PageAjax",
            params={"code": f"{prefix}{code}"},
            timeout=15,
        )
        if resp:
            # ltgf has restricted shares info
            ltgf = resp.get("ltgf") or []
            if ltgf:
                latest = ltgf[0]
                rs["unlimited_shares"] = to_num(latest.get("UNLIMITED_SHARES_RATIO"))
                rs["limited_shares_pct"] = to_num(latest.get("LIMITED_SHARES_RATIO"))
    except Exception as exc:
        logger.debug("Restricted shares fetch failed for %s: %s", code, exc)

    out["restricted_shares"] = rs


# ── 支撑位 / 阻力位（从K线计算）──────────────────────────────────────────────

def compute_support_resistance(code: str) -> dict[str, Any]:
    """Compute support & resistance levels from K-line data.

    Uses multiple methods:
      - Recent N-day high/low (20/60/120 days)
      - Key moving averages (MA5, MA10, MA20, MA60, MA120, MA250)
      - Bollinger Bands (20-day, 2σ)
      - Pivot points (from recent high/low/close)

    Returns levels sorted from highest (resistance) to lowest (support).
    """
    out: dict[str, Any] = {
        "最新价": None,
        "支撑位": [],
        "阻力位": [],
        "均线": {},
        "布林带": {},
    }
    try:
        from backend.app.services.fetchers.utils import em_kline

        df = em_kline(code, days=300, freq="d", fqt=1)
        if df.empty or "Close" not in df.columns:
            return out

        close = df["Close"].dropna()
        high = df["High"].dropna() if "High" in df.columns else close
        low = df["Low"].dropna() if "Low" in df.columns else close

        if len(close) < 20:
            return out

        latest = float(close.iloc[-1])
        out["最新价"] = latest
        out["行情时间"] = str(close.index[-1])[:10]

        # ── Moving Averages ──────────────────────────────────────────────
        mas = {}
        for period in [5, 10, 20, 60, 120, 250]:
            if len(close) >= period:
                ma_val = round(float(close.iloc[-period:].mean()), 2)
                mas[f"MA{period}"] = ma_val
        out["均线"] = mas

        # ── Bollinger Bands (20-day, 2σ) ──────────────────────────────────
        if len(close) >= 20:
            ma20 = close.iloc[-20:].mean()
            std20 = close.iloc[-20:].std()
            out["布林带"] = {
                "上轨": round(float(ma20 + 2 * std20), 2),
                "中轨": round(float(ma20), 2),
                "下轨": round(float(ma20 - 2 * std20), 2),
            }

        # ── Recent highs/lows as resistance/support ──────────────────────
        supports = []
        resistances = []

        for period, label in [(20, "20日"), (60, "60日"), (120, "120日")]:
            if len(high) >= period:
                h = round(float(high.iloc[-period:].max()), 2)
                l = round(float(low.iloc[-period:].min()), 2)
                if h > latest:
                    resistances.append({"类型": f"{label}高点", "价格": h})
                if l < latest:
                    supports.append({"类型": f"{label}低点", "价格": l})

        # ── Pivot Point ──────────────────────────────────────────────────
        if len(high) >= 20 and len(low) >= 20 and len(close) >= 20:
            # Use last 20 bars for pivot calculation
            ph = float(high.iloc[-20:-1].max())   # period high
            pl = float(low.iloc[-20:-1].min())     # period low
            pc = float(close.iloc[-2])              # previous close
            pivot = round((ph + pl + pc) / 3, 2)
            r1 = round(2 * pivot - pl, 2)
            s1 = round(2 * pivot - ph, 2)
            r2 = round(pivot + (ph - pl), 2)
            s2 = round(pivot - (ph - pl), 2)

            if r1 > latest:
                resistances.append({"类型": "枢轴R1", "价格": r1})
            if r2 > latest:
                resistances.append({"类型": "枢轴R2", "价格": r2})
            if s1 < latest:
                supports.append({"类型": "枢轴S1", "价格": s1})
            if s2 < latest:
                supports.append({"类型": "枢轴S2", "价格": s2})

        # ── Add MA levels as potential support/resistance ────────────────
        for name, val in mas.items():
            if val > latest:
                resistances.append({"类型": name, "价格": val})
            elif val < latest:
                supports.append({"类型": name, "价格": val})

        # Sort: resistance descending (closest first), support descending (closest first)
        resistances.sort(key=lambda x: x["价格"])
        supports.sort(key=lambda x: x["价格"], reverse=True)

        out["阻力位"] = resistances[:8]
        out["支撑位"] = supports[:8]

    except Exception as exc:
        logger.debug("Support/resistance compute failed for %s: %s", code, exc)

    return out
