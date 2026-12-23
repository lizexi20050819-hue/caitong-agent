"""Exchange calendar. Unknown years are never assumed open."""
import os
from datetime import timedelta

# SSE 2025 notice 45. Closed ranges include weekends.
CLOSED = {2026: ((101, 103), (215, 223), (404, 406), (501, 505),
                 (619, 621), (925, 927), (1001, 1007))}


def holiday(day):
    return day.isoformat() in os.getenv("MARKET_CLOSED_DATES", "").split(",") or any(
        a <= day.month * 100 + day.day <= b for a, b in CLOSED.get(day.year, ()))


def day_type(day):
    if day.weekday() >= 5:
        return "周末休市"
    if holiday(day):
        return "节假日休市"
    if day.year in CLOSED or str(day.year) in os.getenv("MARKET_CALENDAR_YEARS", "").split(","):
        return "交易日"
    return "日历未知"


def session_state(now):
    state = day_type(now.date())
    if state != "交易日":
        return state
    minute = now.hour * 60 + now.minute
    if minute < 570:
        return "盘前"
    if minute <= 690 or 780 <= minute <= 900:
        return "交易中"
    return "午间休市" if minute < 780 else "已收盘"


def previous_session(day):
    for _ in range(30):
        day -= timedelta(days=1)
        state = day_type(day)
        if state == "交易日":
            return day
        if state == "日历未知":
            return None


def suspension(code, now):
    from .fetchers.utils import em_datacenter
    day = now.date().isoformat()
    payload = em_datacenter("RPT_CUSTOM_SUSPEND_DATA_INTERFACE", page_size=500,
        filter_str=f"""(SUSPEND_START_TIME<='{day}')(MARKET="全部")(DATETIME='{day}')""")
    result = (payload or {}).get("result") or {}
    rows = result.get("data") or []
    for row in rows:
        if row.get("SECURITY_CODE") != code:
            continue
        start, end = row.get("SUSPEND_START_TIME"), row.get("SUSPEND_END_TIME")
        stamp = now.strftime("%Y-%m-%d %H:%M:%S")
        if start and start <= stamp and ((end and stamp < end) or
                (not end and row.get("SUSPEND_EXPIRE") in ("连续停牌", "停牌一天", "全天停牌"))):
            return "停牌（" + start + " 起）"
    return "未列入停牌名单" if rows and len(rows) == result.get("count") else "停牌状态未知"
