"""Native volatility consumer tests using handwritten observations, never provider data."""

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from stock_agent.options_families import Family
from stock_agent.options_native_vol import NATIVE_VOL_MODEL
from stock_agent.options_snapshot_service import OptionsSnapshotService, _Earnings

NOW = datetime(2030, 1, 8, 16, tzinfo=UTC)
PREVIOUS = date(2030, 1, 7)
EXPIRES = NOW + timedelta(seconds=20)


def _bundle(symbol):
    sec, exchange = ("IND", "CBOE") if symbol == "XSP" else ("STK", "SMART")
    spot = SimpleNamespace(symbol=symbol, sec_type=sec, exchange=exchange, con_id=10, grade="realtime",
                           market_data_type=1, quote_clock_source="ibkr_gateway", connection_epoch=2,
                           gateway_observed_at=NOW - timedelta(seconds=3))
    return dict(symbol=symbol, series_source_symbol=symbol, policy_version=NATIVE_VOL_MODEL, sec_type=sec,
                iv30=.33, rv30_proxy=.23, iv_pct_1y=73, iv_sample_count=212, rv_return_count=21,
                iv_window_sessions=252, latest_completed_session=PREVIOUS, spot=spot, fetched_at=NOW,
                iv30_gateway_observed_at=NOW - timedelta(seconds=3), expires_at=EXPIRES, ma20=101)


def _service(symbol, *, overrides=None):
    native = SimpleNamespace(vol_bundle=AsyncMock(return_value=SimpleNamespace(**(_bundle(symbol) | (overrides or {})))))
    calendar = SimpleNamespace(previous_session=lambda d: SimpleNamespace(date=PREVIOUS),
                               session_on=lambda d: object(),
                               trading_days_between=lambda a, b: (b - a).days)
    opts = SimpleNamespace(calendar=calendar, broker=SimpleNamespace(connection_generation=2))
    service = OptionsSnapshotService(config=None, orats=None, uw=None, options=opts, ledger=None, prices=None,
                                     research_store=None, clock=lambda: NOW, http=None, native=native)
    service._official_macro_hazard = lambda now, through: False
    service._sessions_forward = lambda day, count: day + timedelta(days=count)
    service._update_calendar = AsyncMock(return_value=True)
    service._calendar_at = NOW - timedelta(minutes=1)
    return service


def test_native_index_requires_official_macro_and_same_series_same_epoch():
    asyncio.run(_native_index())


async def _native_index():
    service = _service("XSP")
    n, ref, cal, ma = await service._native_probes("XSP", NOW, EXPIRES, credit=True, cheap=False)
    assert n.connection_epoch == 2 and n.underlier_id == 10 and n.calendar_id == cal.key
    assert n.allows(Family.IRON_CONDOR, NOW) and n.expiry_before is None
    assert n.expires_at == ref.expires_at == EXPIRES and ma == 101
    service._update_calendar.assert_not_called()
    service.options.broker.connection_generation += 1
    assert await service._native_probes("XSP", NOW, EXPIRES, credit=True, cheap=False) is None
    mismatch = _service("XSP", overrides={"series_source_symbol": "SPX"})
    assert await mismatch._native_probes("XSP", NOW, EXPIRES, credit=True, cheap=False) is None
    service = _service("XSP")
    service._official_macro_hazard = lambda now, through: None
    assert await service._native_probes("XSP", NOW, EXPIRES, credit=True, cheap=False) is None
    service.native.vol_bundle.assert_not_called()


def test_native_stock_calendar_requires_unambiguous_bmo_or_amc_after_nine_sessions():
    asyncio.run(_native_stock())


async def _native_stock():
    service = _service("ZZZ")
    release = _Earnings(NOW.date() + timedelta(days=10), "bmo")
    service._calendar = {"ZZZ": release}
    n, _, cal, _ = await service._native_probes("ZZZ", NOW, EXPIRES, credit=True, cheap=False)
    assert n.expiry_before == release.day and cal.key.startswith("finnhub:ZZZ:")
    for bad in (replace(release, day=release.day - timedelta(days=1)), replace(release, timing="dmh"),
                replace(release, conflicting_date=True)):
        service._calendar["ZZZ"] = bad
        assert await service._native_probes("ZZZ", NOW, EXPIRES, credit=True, cheap=False) is None
