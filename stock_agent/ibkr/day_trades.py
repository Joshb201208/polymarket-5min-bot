"""Our own day-trade count from the executions journal (lead ruling F5, 3 Dec 2026).

IBSG does not send DayTradesRemaining (or sends -1, broker-unlimited); below 25,000 USD the
bot still holds itself to 3 day trades per rolling 5 business days. A day trade is a buy and
a sell of the same security on the same New York trading day (either order). Per symbol and
day we count min(distinct buy orders, distinct sell orders). The window is exactly 5 NYSE
business days (lead ruling R4) from the reviewed exchange calendar (stock_agent.ibkr.calendar);
outside its coverage it raises, and the caller treats the count as unknown (never zero).
Options are not counted: option round trips are refused at the final send instead (R4).
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from stock_agent.ibkr.calendar import _hours

NY = ZoneInfo("America/New_York")
WINDOW_BUSINESS_DAYS = 5
_OCC_ROOT = re.compile(r"^([A-Z][A-Z.]*?)\s*\d{6}[CP]\d{8}$")


def _window_start(today: date) -> date:
    """The earliest of the last 5 NYSE business days ending today (or before, on a closed day)."""
    d, days = today, []
    while len(days) < WINDOW_BUSINESS_DAYS:
        if _hours(d) is not None:
            days.append(d)
        d -= timedelta(days=1)
    return days[-1]


def option_underlying(symbol: str) -> str | None:
    m = _OCC_ROOT.match(str(symbol or "").upper())
    return m.group(1) if m else None


def option_underlyings_today(activities: Iterable[dict[str, Any]], now: datetime) -> frozenset[str]:
    """Underlyings with any option execution today (New York): an option opening on one of
    these could complete an uncounted round trip (R4 hard refusal)."""
    today = now.astimezone(NY).date()
    out: set[str] = set()
    for a in activities:
        if a.get("asset_class") != "us_option":
            continue
        if datetime.fromisoformat(str(a["transaction_time"])).astimezone(NY).date() != today:
            continue
        out.add(option_underlying(str(a.get("symbol") or "")) or str(a.get("symbol") or "").upper())
    return frozenset(out)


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
