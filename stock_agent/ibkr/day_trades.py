"""Our own day-trade count from the executions journal (lead ruling F5, 3 Dec 2026).

IBSG does not send DayTradesRemaining (or sends -1, broker-unlimited); below 25,000 USD the
bot still holds itself to 3 day trades per rolling 5 business days. A day trade is a buy and
a sell of the same security on the same New York trading day (either order). Per symbol and
day we count min(distinct buy orders, distinct sell orders). The window is 7 weekdays (5 business days plus room for two exchange holidays): an
overcount only pauses entries, an undercount risks the broker's PDT flag.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Iterable
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
WINDOW_WEEKDAYS = 7


def _window_start(today: date) -> date:
    d, left = today, WINDOW_WEEKDAYS - 1
    while left:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            left -= 1
    return d


def count(activities: Iterable[dict[str, Any]], now: datetime) -> tuple[int, frozenset[str]]:
    """(day trades in the window, symbols sold today) from journal activities()."""
    today = now.astimezone(NY).date()
    start = _window_start(today)
    sides: dict[tuple[date, str], dict[str, set[str]]] = defaultdict(lambda: {"buy": set(), "sell": set()})
    sold_today: set[str] = set()
    for a in activities:
        if a.get("asset_class") != "us_equity" or a.get("side") not in {"buy", "sell"}:
            continue
        day = datetime.fromisoformat(str(a["transaction_time"])).astimezone(NY).date()
        if not start <= day <= today:
            continue
        sym = str(a.get("symbol") or "").upper()
        sides[(day, sym)][a["side"]].add(str(a.get("order_id") or a.get("id")))
        if day == today and a["side"] == "sell":
            sold_today.add(sym)
    trades = sum(min(len(s["buy"]), len(s["sell"])) for s in sides.values())
    return trades, frozenset(sold_today)
