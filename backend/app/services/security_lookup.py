"""Interactive lookups never page through the entire stock or fund universe."""
import json
import os
import re
import time
from .feed_cache import sources
from .report_scope import normalize_index
from functools import lru_cache

import requests

from backend.app.services.fetchers import utils
from backend.app.services.fetchers.cache import CACHE


def _version(file):
    path = utils._local_cache_path(file)
    try:
        stat = os.stat(path)
        return path, stat.st_mtime_ns, stat.st_size, stat.st_ino
    except OSError:
        return path, None


@lru_cache(maxsize=2)
def _directory(stock_version, fund_version):
    """A refresh on disk invalidates this process's immutable index."""
    stocks = utils._local_stock_map()
    funds = utils._local_fund_map()
    records = {}
    if isinstance(stocks, dict):
        for name, code in stocks.items():
            if name and isinstance(code, str) and re.fullmatch("[0-9]{6}", code):
                records[code] = {"code": code, "name": name, "security_type": "stock"}
    if isinstance(funds, dict):
        for entries in funds.values():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                    continue
                code = entry.get("code")
                if isinstance(code, str) and re.fullmatch("[0-9]{6}", code):
                    records.setdefault(code, {**entry, "security_type": "fund"})
    return records


def _observe(host, state, at=None, status=None):
    trace = sources.get()
    if trace is not None:
        trace.append({"host": host, "state": state, "fetched": at,
                      "http": status if isinstance(status, int) else None})


def _suggest(query):
    """One targeted public-symbol search, no paging, redirects, or retry loop."""
    if not re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9 *（）().-]{1,32}", query):
        return []
    key = ("symbol-suggestion", query)
    hit, matches = CACHE.get(key)
    if hit:
        _observe("smartbox.gtimg.cn", "memory", matches[0])
        return matches[1]
    try:
        response = requests.get("https://smartbox.gtimg.cn/s3/", params={"q": query, "t": "all"},
                                timeout=(1.5, 2.5), allow_redirects=False)
        response.raise_for_status()
        _observe("smartbox.gtimg.cn", "live", time.time(), response.status_code)
        # The response is a quoted string assignment, not a script to execute.
        body = response.content.decode("gb18030").strip().rstrip(";")
        if not body.startswith("v_hint="):
            return []
        hint = json.loads(body.split("=", 1)[1])
        if not isinstance(hint, str):
            return []
    except (requests.RequestException, ValueError):
        _observe("smartbox.gtimg.cn", "missing")
        return []
    matches = []
    for row in hint.split("^")[:30]:
        parts = row.split("~")
        if len(parts) < 5:
            continue
        exchange, code, name, _, category = parts[:5]
        if exchange not in ("sh", "sz", "bj") or not re.fullmatch("[0-9]{6}", code):
            continue
        if not name or category not in ("GP-A", "ETF", "LOF"):
            continue
        if query != code and (query.isdigit() or query.casefold() not in name.casefold()):
            continue
        entry = {"code": code, "name": name, "security_type": "stock" if category == "GP-A" else "fund"}
        if category != "GP-A":
            entry["type"] = category
        matches.append(entry)
    if matches:
        CACHE.set(key, (time.time(), matches), 21600)
    return matches


def resolve(name):
    query = normalize_index(name.strip())
    if not query:
        return {"error": "请输入证券名称或六位代码"}
    records = _directory(_version("stock_list.json"), _version("fund_list.json"))
    if re.fullmatch("[0-9]{6}", query):
        entry = records.get(query)
        if entry:
            _observe("本地证券名单", "memory")
        else:
            entry = next(iter(_suggest(query)), None)
        if entry:
            return {"matched": entry}
        return {"matched": {"code": query, "name": query, "security_type": "unknown"},
                "note": "暂时无法确认证券类型，请核对代码"}

    needle = query.casefold()
    matches = [r for r in records.values() if needle in r["name"].casefold()]
    # Exchange prefixes like XD can truncate a name. Do not guess the missing characters.
    if matches:
        _observe("本地证券名单", "memory")
    else:
        matches = _suggest(query)
    if not matches:
        return {"error": "暂时无法匹配证券名称，请提供六位代码"}
    matches.sort(key=lambda r: (r["name"].casefold() != needle, r["security_type"] != "stock",
                                r.get("type") != "ETF"))
    exact = [r for r in matches if r["name"].casefold() == needle]
    if len(exact) == 1 or len(matches) == 1:
        return {"matched": matches[0], "candidates": matches[:10]}
    return {"matched": None, "candidates": matches[:15], "hint": "有多个匹配，请确认名称或代码"}
