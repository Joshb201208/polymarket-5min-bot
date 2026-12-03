"""Item (d): the IBKR stage 1 probe is priced from the live Alpaca book on exactly the
configured feed (lead ruling, 3 Dec 2026): bid/ask/as_of from latestQuote only, never
the trade time, no fallback provider, no cache, delayed or unknown feeds refused.

Synthetic data only: round prices, a fake HTTP client, no network.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from stock_agent.config import Config
from stock_agent.price_service import PriceService

NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


def _iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


class _Http:
    def __init__(self, snap=None, fail=False):
        self.calls, self.snap, self.fail = [], snap, fail

    async def get_json(self, url, params=None, headers=None):
        self.calls.append((url, dict(params or {})))
        if self.fail:
            raise TimeoutError
        if "/v2/stocks/snapshots" in url:
            return self.snap
        return {"c": 31.0, "t": NOW.timestamp(), "pc": 30.0}      # any fallback provider


def _snap(*, book_age=1.0, trade_age=0.0, bp=29.9, ap=30.0):
    return {"SPYX": {"latestTrade": {"p": 30.5, "t": _iso(NOW - timedelta(seconds=trade_age))},
                     "latestQuote": {"bp": bp, "ap": ap, "bs": 1, "as": 1,
                                     "t": _iso(NOW - timedelta(seconds=book_age))}}}


def _svc(http, feed="iex"):
    cfg = type("Cfg", (Config,), {"ALPACA_DATA_FEED": feed, "FINNHUB_API_KEY": "k0000", "FMP_API_KEY": "k0000"})
    return PriceService(http, config=cfg, now=lambda: NOW)


def run(c):
    return asyncio.run(c)


@pytest.mark.parametrize("feed", ["iex", "sip"])
def test_the_probe_book_is_one_snapshot_on_the_configured_feed_timed_by_the_book(feed):
    http = _Http(_snap(book_age=40, trade_age=0))
    q = run(_svc(http, feed).probe_book("SPYX"))
    assert q.source == f"alpaca_{feed}_book" and (q.bid, q.ask) == (Decimal("29.9"), Decimal("30.0"))
    assert q.as_of == NOW - timedelta(seconds=40)                  # the book's t, not the trade's
    assert [(u.rsplit("/", 1)[-1], p["feed"]) for u, p in http.calls] == [("snapshots", feed)]


@pytest.mark.parametrize("case", ["stale_book", "fresh_trade_stale_book", "no_book", "crossed", "zero_bid",
                                  "http_error", "no_symbol"])
def test_no_usable_live_book_means_no_probe_quote_and_no_fallback(case):
    snap = {"stale_book": _snap(book_age=61), "fresh_trade_stale_book": _snap(book_age=120, trade_age=0),
            "no_book": {"SPYX": {"latestTrade": {"p": 30.0, "t": _iso(NOW)}}},
            "crossed": _snap(bp=30.1), "zero_bid": _snap(bp=0), "no_symbol": {}}.get(case)
    http = _Http(snap, fail=case == "http_error")
    assert run(_svc(http).probe_book("SPYX")) is None
    assert len(http.calls) == 1 and "snapshots" in http.calls[0][0]  # finnhub/FMP never asked


@pytest.mark.parametrize("feed", ["delayed_sip", "otc", "boats", ""])
def test_a_delayed_or_unapproved_configured_feed_is_never_asked(feed):
    http = _Http(_snap())
    assert run(_svc(http, feed).probe_book("SPYX")) is None and http.calls == []
