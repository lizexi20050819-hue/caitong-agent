"""Refresh data/stock_list.json & data/fund_list.json from Sina.

Run periodically (e.g. weekly via scheduled task) so name→code resolution
stays current even when the live API is unreachable at runtime. Runtime
fetchers also refresh these caches on successful live fetches — this script
exists for offline/定时 refresh.

Usage:
    python scripts/refresh_stock_lists.py
"""

from __future__ import annotations

import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from backend.app.services.fetchers.utils import (  # noqa: E402
    sina_fund_map,
    sina_stock_map,
)


def main() -> None:
    data_dir = os.path.join(_ROOT, "data")
    os.makedirs(data_dir, exist_ok=True)

    stocks = sina_stock_map()
    print(f"stocks fetched: {len(stocks)}")
    if len(stocks) >= 1000:
        with open(os.path.join(data_dir, "stock_list.json"), "w", encoding="utf-8") as f:
            json.dump(stocks, f, ensure_ascii=False)
        print("data/stock_list.json updated")
    else:
        print("WARNING: stock list too small, cache NOT updated")

    funds = sina_fund_map()
    print(f"funds fetched: {len(funds)}")
    if len(funds) >= 100:
        fund_map: dict[str, list[dict]] = {}
        for item in funds:
            fund_map.setdefault(item["name"], []).append(item)
        with open(os.path.join(data_dir, "fund_list.json"), "w", encoding="utf-8") as f:
            json.dump(fund_map, f, ensure_ascii=False)
        print("data/fund_list.json updated")
    else:
        print("WARNING: fund list too small, cache NOT updated")


if __name__ == "__main__":
    main()
