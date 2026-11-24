"""Focused offline tests for Ruling I6 IBKR-native options data & live safety invariants."""

from __future__ import annotations

import asyncio
import copy
import math
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from stock_agent.ibkr.contracts import ConIdCache, format_occ, occ_from_local_symbol
from stock_agent.ibkr.ib_types import (
    UNSET_DOUBLE,
    BarData,
    Contract,
    ContractDetails,
    OptionChain,
    OptionComputation,
    Ticker,
)
from stock_agent.ibkr.options_data import (
    IbkrOptionsData,
    _DefaultNyseSessionCalendar,
    compute_iv_percentile_1y,
    compute_rv30_proxy,
)
from stock_agent.options_desk_risk import stress_legs_from
from stock_agent.options_families import Family, View
from stock_agent.options_manager import OptionsManager
from stock_agent.options_native_data import NATIVE_VOL_POLICY_VERSION, make_options_data
from stock_agent.options_provider_runtime import OptionsProviderRuntime
from stock_agent.options_select import ChainView, Selection, SelectionRequest, realtime_leg, select
from stock_agent.options_settings import OptionsSettings
from stock_agent.options_snapshot_service import OptionsSnapshotService

NOW = datetime(2026, 11, 24, 15, 30, tzinfo=timezone.utc)


@dataclass
class _TickData:
    tickType: int
    price: float = 0.0
    size: float = 0.0


class _Event:
    def __init__(self) -> None:
        self._handlers: list = []

    def __iadd__(self, fn):
        self._handlers.append(fn)
        return self

    def emit(self, *args) -> None:
        for fn in list(self._handlers):
            fn(*args)


class _StubIb:
    """Deterministic offline IbApi fake with explicit post-attach tick callbacks."""

    def __init__(self, *, clock_fn) -> None:
        self._clock = clock_fn
        self.mdt = 1
        self.disconnectedEvent = _Event()
        self.errorEvent = _Event()
        self.pendingTickersEvent = _Event()
        self.contracts_by_key: dict[tuple[str, str], Contract] = {}
        self.opt_chains: dict[int, list[OptionChain]] = {}
        self.details_by_query: list[ContractDetails] = []
        self.tickers: dict[int, Ticker] = {}
        self.active_streams: set[int] = set()
        self.peak_active_streams = 0
        self.regulatory_snapshots: list[bool] = []
        self.hist_calls: list[tuple[int, str, str, str, str, bool]] = []
        self.bars_by_key: dict[tuple[int, str], list[BarData]] = {}
        self.on_subscribe = None

    def reqMarketDataType(self, mdt: int) -> None:
        self.mdt = mdt

    async def qualifyContractsAsync(self, *contracts: Contract) -> list[Contract]:
        out: list[Contract] = []
        for want in contracts:
            if want.secType in ("STK", "IND"):
                found = self.contracts_by_key.get((want.secType, want.symbol))
                if found is not None:
                    out.append(copy.copy(found))
            elif want.secType == "OPT":
                occ = f"{want.symbol}{want.lastTradeDateOrContractMonth[2:]}{want.right}{round(want.strike * 1000):08d}"
                for d in self.details_by_query:
                    c = d.contract
                    if c is not None and occ_from_local_symbol(c.localSymbol) == occ:
                        out.append(copy.copy(c))
                        break
        return out

    async def reqSecDefOptParamsAsync(
        self, underlyingSymbol: str, futFopExchange: str, underlyingSecType: str, underlyingConId: int,
    ) -> list[OptionChain]:
        del underlyingSymbol, futFopExchange, underlyingSecType
        return list(self.opt_chains.get(underlyingConId, ()))

    async def reqContractDetailsAsync(self, query: Contract) -> list[ContractDetails]:
        out: list[ContractDetails] = []
        for d in self.details_by_query:
            c = d.contract
            if c is None:
                continue
            if query.symbol and c.symbol != query.symbol:
                continue
            if query.tradingClass and c.tradingClass != query.tradingClass:
                continue
            if query.lastTradeDateOrContractMonth and c.lastTradeDateOrContractMonth != query.lastTradeDateOrContractMonth:
                continue
            if query.right and c.right != query.right:
                continue
            if query.strike and abs(float(c.strike) - float(query.strike)) > 1e-6:
                continue
            out.append(d)
        return out

    def reqMktData(
        self, contract: Contract, genericTickList: str = "", snapshot: bool = False,
        regulatorySnapshot: bool = False, mktDataOptions=None,
    ) -> Ticker:
        del genericTickList, snapshot, mktDataOptions
        self.regulatory_snapshots.append(regulatorySnapshot)
        cid = int(contract.conId)
        self.active_streams.add(cid)
        self.peak_active_streams = max(self.peak_active_streams, len(self.active_streams))
        base = self.tickers.get(cid)
        t = copy.deepcopy(base) if base is not None else Ticker(contract=copy.copy(contract), marketDataType=self.mdt)
        t.contract = copy.copy(contract)
        if self.on_subscribe is not None:
            self.on_subscribe(contract, t)
        return t

    def cancelMktData(self, contract: Contract) -> None:
        self.active_streams.discard(int(contract.conId))

    async def reqHistoricalDataAsync(
        self, contract: Contract, endDateTime: str = "", durationStr: str = "1 Y",
        barSizeSetting: str = "1 day", whatToShow: str = "TRADES", useRTH: bool = True,
        formatDate: int = 1, keepUpToDate: bool = False, chartOptions=None, timeout: float = 60,
    ) -> list[BarData]:
        del formatDate, keepUpToDate, chartOptions, timeout
        if whatToShow == "ADJUSTED_LAST" and (contract.secType == "IND" or endDateTime != ""):
            raise AssertionError(f"illegal ADJUSTED_LAST call: secType={contract.secType} endDateTime={endDateTime!r}")
        self.hist_calls.append((int(contract.conId), str(endDateTime), durationStr, barSizeSetting, whatToShow, useRTH))
        return list(self.bars_by_key.get((int(contract.conId), whatToShow), ()))


def _make_opt_details(
    root: str,
    expiry: date,
    strike: float,
    right: str,
    *,
    con_id: int,
    under_con_id: int,
    under_sec_type: str = "STK",
    trading_class: str | None = None,
    real_exp: str | None = None,
    last_trade_time: str = "16:00:00",
    settlement_method: str = "",
) -> ContractDetails:
    tc = trading_class or root
    ymd = expiry.strftime("%Y%m%d")
    local = f"{tc:<6}{ymd[2:]}{right}{round(strike * 1000):08d}"
    c = Contract(
        secType="OPT",
        conId=con_id,
        symbol=root,
        lastTradeDateOrContractMonth=ymd,
        strike=float(strike),
        right=right,
        multiplier="100",
        exchange="SMART",
        currency="USD",
        localSymbol=local,
        tradingClass=tc,
    )
    d = ContractDetails(
        contract=c,
        marketName=tc,
        minTick=0.01,
        underConId=under_con_id,
        underSymbol=root,
        underSecType=under_sec_type,
        timeZoneId="US/Eastern",
        realExpirationDate=real_exp if real_exp is not None else ymd,
        lastTradeTime=last_trade_time,
    )
    if settlement_method:
        d.settlementMethod = settlement_method  # type: ignore[attr-defined]
    return d


# ---------------------------------------------------------------------- 1. Isolation (I3)
def test_alpaca_default_never_imports_ibkr_or_ib_async() -> None:
    code = (
        "import sys; "
        "from types import SimpleNamespace; "
        "from stock_agent.options_native_data import make_options_data; "
        "alpaca_broker = SimpleNamespace(capabilities=SimpleNamespace(native_vol_history=False)); "
        "assert make_options_data(None, alpaca_broker) is None; "
        "bad = [m for m in sys.modules if m == 'ib_async' or m.startswith('stock_agent.ibkr')]; "
        "assert not bad, bad"
    )
    proc = subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True)
    assert proc.returncode == 0


# ---------------------------------------------------------------------- 2. Chain Discovery & XSP Proof (I13, I20)
def test_xsp_chain_discovery_filters_am_and_unlisted_strikes_and_proves_pm_settlement() -> None:
    now = NOW
    ib = _StubIb(clock_fn=lambda: now)
    xsp = Contract(secType="IND", conId=4200, symbol="XSP", exchange="CBOE", currency="USD", localSymbol="XSP")
    ib.contracts_by_key[("IND", "XSP")] = xsp
    exp = date(2026, 12, 18)
    ymd = exp.strftime("%Y%m%d")
    ib.opt_chains[4200] = [
        # Superset includes unlisted 595 strike + AM-settled XSPAM class + non-SMART exchange row.
        OptionChain("SMART", 4200, "XSP", "100", [ymd], [580.0, 585.0, 595.0]),
        OptionChain("SMART", 4200, "XSPAM", "100", [ymd], [580.0]),
        OptionChain("CBOE", 4200, "XSP", "100", [ymd], [580.0]),
    ]
    pm_put = _make_opt_details(
        "XSP", exp, 580.0, "P", con_id=9001, under_con_id=4200, under_sec_type="IND",
        trading_class="XSP", last_trade_time="16:00:00", settlement_method="Cash",
    )
    am_disguised = _make_opt_details(
        "XSP", exp, 585.0, "P", con_id=9002, under_con_id=4200, under_sec_type="IND",
        trading_class="XSP", last_trade_time="09:30:00",
    )
    am_class = _make_opt_details(
        "XSP", exp, 580.0, "C", con_id=9003, under_con_id=4200, under_sec_type="IND",
        trading_class="XSPAM", last_trade_time="09:30:00",
    )
    ib.details_by_query = [pm_put, am_disguised, am_class]

    broker = SimpleNamespace(connection_generation=3)
    data = IbkrOptionsData(ib, broker=broker, clock=lambda: now, settle_timeout_s=0.0)
    rows = asyncio.run(data.get_option_contracts(
        "XSP", expiration_date_gte="2026-12-01", expiration_date_lte="2026-12-31",
        strike_price_gte=575, strike_price_lte=600,
    ))
    assert len(rows) == 1
    r = rows[0]
    assert r["symbol"] == format_occ("XSP", exp, "P", 580)
    assert r["xsp_settlement_verified"] is True
    assert r["pm_settled"] is True
    assert r["exercise_style"] == "european"
    assert r["settlement"] == "cash"
    assert r["under_sec_type"] == "IND"
    assert r["under_con_id"] == 4200
    assert data.con_ids.get(r["symbol"]) == 9001


# ---------------------------------------------------------------------- 3. Quote Clock, Grade, Epochs & Held XSP Proof (I10, I24)
def test_live_quote_requires_post_cache_callbacks_in_current_epoch_and_rejects_delayed_frozen_disconnect() -> None:
    cur = NOW
    ib = _StubIb(clock_fn=lambda: cur)
    xsp = Contract(secType="IND", conId=4200, symbol="XSP", exchange="CBOE", currency="USD", localSymbol="XSP")
    ib.contracts_by_key[("IND", "XSP")] = xsp
    exp = date(2026, 12, 18)
    occ_short = format_occ("XSP", exp, "P", 580)
    occ_wing = format_occ("XSP", exp, "P", 575)
    occ_bad_xsp = format_occ("XSP", exp, "C", 610)

    d_short = _make_opt_details("XSP", exp, 580.0, "P", con_id=9101, under_con_id=4200, under_sec_type="IND", settlement_method="Cash")
    d_wing = _make_opt_details("XSP", exp, 575.0, "P", con_id=9102, under_con_id=4200, under_sec_type="IND", settlement_method="Cash")
    d_bad = _make_opt_details("XSP", exp, 610.0, "C", con_id=9103, under_con_id=4200, under_sec_type="IND", settlement_method="Physical")
    ib.details_by_query = [d_short, d_wing, d_bad]

    # Pre-attach cached ticker values exist BEFORE reqMktData — must NOT count as live without post-attach callbacks!
    ib.tickers[4200] = Ticker(contract=xsp, marketDataType=1, last=592.5, impliedVolatility=0.19)
    ib.tickers[9101] = Ticker(
        contract=d_short.contract, marketDataType=1, bid=2.10, ask=2.20,
        modelGreeks=OptionComputation(0, impliedVol=0.20, delta=-0.24, gamma=0.02, vega=0.14, theta=-0.05, undPrice=592.5),
    )

    broker = SimpleNamespace(connection_generation=5)
    data = IbkrOptionsData(ib, broker=broker, clock=lambda: cur, settle_timeout_s=0.0)
    assert data.confirmed_option_quote_grade(cur) == "unavailable"

    # 1) Initial cached state alone -> NOT initial_cache_cleared, NOT realtime!
    snaps_cached = asyncio.run(data.get_option_snapshots([occ_short]))
    assert snaps_cached[occ_short]["ibkr_meta"]["initial_cache_cleared"] is False
    assert snaps_cached[occ_short]["ibkr_meta"]["grade"] == "unavailable"
    assert snaps_cached[occ_short]["xsp_settlement_verified"] is True
    assert data.confirmed_option_quote_grade(cur) == "unavailable"

    # 2) Post-attach separate gateway callbacks at distinct timestamps -> realtime, quote_at = min(bid_at, ask_at)!
    bid_t = cur - timedelta(seconds=6)
    ask_t = cur - timedelta(seconds=2)
    und_t = cur - timedelta(seconds=3)
    grk_t = cur - timedelta(seconds=1)

    def _stream_live(contract: Contract, t: Ticker) -> None:
        cid = int(contract.conId)
        if cid == 4200:
            t.marketDataType = 1
            t.last = 592.50
            t.impliedVolatility = 0.19
            t.ticks = [_TickData(4), _TickData(24)]  # type: ignore[attr-defined]
            data.on_ticker_update(t, observed_at=und_t)
        elif cid in (9101, 9102):
            t.marketDataType = 1
            t.putOpenInterest = 1200.0
            t.volume = 350.0
            t.bid = 2.18 if cid == 9101 else 1.04
            t.ticks = [_TickData(1)]  # type: ignore[attr-defined]
            data.on_ticker_update(t, observed_at=bid_t)
            t.ask = 2.20 if cid == 9101 else 1.06
            t.ticks = [_TickData(2)]  # type: ignore[attr-defined]
            data.on_ticker_update(t, observed_at=ask_t)
            t.modelGreeks = OptionComputation(
                0,
                impliedVol=0.20 if cid == 9101 else 0.21,
                delta=-0.24 if cid == 9101 else -0.12,
                gamma=0.02,
                vega=0.14,
                theta=-0.05,
                undPrice=592.50,
            )
            t.ticks = [_TickData(13)]  # type: ignore[attr-defined]
            data.on_ticker_update(t, observed_at=grk_t)
        elif cid == 9103:
            t.marketDataType = 3  # Delayed!
            t.bid, t.ask = 1.50, 1.65
            t.time = cur - timedelta(minutes=15)
            data.on_ticker_update(t, observed_at=cur)

    # Push post-attach live tick on already-pinned XSP 4200 stream + subscribe live option legs
    xsp_live_ticker = Ticker(contract=xsp, marketDataType=1, last=592.50, impliedVolatility=0.19)
    xsp_live_ticker.ticks = [_TickData(4), _TickData(24)]  # type: ignore[attr-defined]
    data.on_ticker_update(xsp_live_ticker, observed_at=und_t)
    ib.on_subscribe = _stream_live
    snaps = asyncio.run(data.get_option_snapshots([occ_short, occ_wing, occ_bad_xsp]))
    assert all(flag is False for flag in ib.regulatory_snapshots)
    assert data.confirmed_option_quote_grade(cur) == "realtime"

    mgr = OptionsManager.__new__(OptionsManager)
    mgr.settings = OptionsSettings(desk_enabled=True, engine_v2=True)
    mgr._desk = SimpleNamespace(alpaca_option_feed=None, alpaca_opra_denied=None, option_feed_grade="unavailable")
    mgr.broker = SimpleNamespace(get_option_snapshots=AsyncMock(return_value=snaps))
    cqs = asyncio.run(mgr._quotes([occ_short, occ_wing, occ_bad_xsp]))

    q_short = cqs[occ_short]
    assert q_short.grade == "realtime"
    assert q_short.quote_clock_source == "ibkr_gateway"
    assert q_short.exchange_observed_at is None
    assert q_short.connection_epoch == 5
    assert q_short.quote_at == bid_t  # min(bid_t, ask_t), NEVER cur!
    assert q_short.bid_gateway_observed_at == bid_t
    assert q_short.ask_gateway_observed_at == ask_t
    assert q_short.greeks_source == "ibkr_model"
    assert q_short.delta == pytest.approx(-0.24)
    assert q_short.xsp_settlement_verified is True
    assert realtime_leg(q_short, cur, 60.0) is True

    # Held/pending unproved XSP leg (Physical contradiction + delayed mdt=3) fails closed!
    q_bad = cqs[occ_bad_xsp]
    assert q_bad.grade == "delayed"
    assert q_bad.xsp_settlement_verified is False
    assert realtime_leg(q_bad, cur, 60.0) is False

    # Candidate / held StressLeg receives exact xsp_settlement_verified from ContractQuote!
    sel = select(SelectionRequest(
        family=Family.PUT_CREDIT_SPREAD,
        view=View.BULLISH,
        chain=ChainView("XSP", 592.5, und_t, cur.date(), cqs, None, frozenset({occ_short, occ_wing})),
        now=cur,
        settings=OptionsSettings(desk_enabled=True, engine_v2=True),
        trading_days=lambda a, b: 18,
        greeks_authority="ibkr_model",
        realtime_only=True,
        fee_per_leg=Decimal("1.15"),
        cash_settled_index="XSP",
        max_friction_fraction=Decimal("0.20"),
        connection_epoch=5,
    ))
    assert isinstance(sel, Selection)
    slegs = stress_legs_from(
        sel, ChainView("XSP", 592.5, und_t, cur.date(), cqs), lots=1,
    )
    assert all(lg.xsp_settlement_verified is True for lg in slegs)

    # 3) Disconnect / connection_generation bump purges confirmed realtime & rejects stale epoch!
    broker.connection_generation = 6
    assert data.confirmed_option_quote_grade(cur) == "unavailable"


# ---------------------------------------------------------------------- 4. Model Greeks Sentinels & Put Sign
def test_model_greeks_reject_sentinels_and_positive_put_delta() -> None:
    cur = NOW
    ib = _StubIb(clock_fn=lambda: cur)
    aapl = Contract(secType="STK", conId=101, symbol="AAPL", exchange="SMART", currency="USD")
    ib.contracts_by_key[("STK", "AAPL")] = aapl
    exp = date(2026, 12, 18)
    occ_put = format_occ("AAPL", exp, "P", 220)
    d_put = _make_opt_details("AAPL", exp, 220.0, "P", con_id=501, under_con_id=101)
    ib.details_by_query = [d_put]

    for bad_comp in (
        OptionComputation(0, impliedVol=-1.0, delta=-0.3, gamma=0.02, vega=0.1, theta=-0.05, undPrice=225.0),
        OptionComputation(0, impliedVol=0.25, delta=-2.0, gamma=0.02, vega=0.1, theta=-0.05, undPrice=225.0),
        OptionComputation(0, impliedVol=0.25, delta=UNSET_DOUBLE, gamma=0.02, vega=0.1, theta=-0.05, undPrice=225.0),
        OptionComputation(0, impliedVol=0.25, delta=0.30, gamma=0.02, vega=0.1, theta=-0.05, undPrice=225.0),  # positive put!
    ):
        def _sub(contract: Contract, t: Ticker, comp=bad_comp) -> None:
            t.marketDataType = 1
            t.bid, t.ask = 3.0, 3.1
            t.modelGreeks = comp
            data.on_ticker_update(t, observed_at=cur)

        ib.on_subscribe = _sub
        data = IbkrOptionsData(ib, broker=SimpleNamespace(connection_generation=1), clock=lambda: cur, settle_timeout_s=0.0)
        snap = asyncio.run(data.get_option_snapshots([occ_put]))[occ_put]
        assert snap["ibkr_meta"]["greeks_source"] is None
        assert snap["greeks"] == {}


# ---------------------------------------------------------------------- 5. 100-Line Batching Governor
def test_snapshot_batching_respects_concurrent_line_cap_and_releases_lines() -> None:
    cur = NOW
    ib = _StubIb(clock_fn=lambda: cur)
    msft = Contract(secType="STK", conId=201, symbol="MSFT", exchange="SMART", currency="USD")
    ib.contracts_by_key[("STK", "MSFT")] = msft
    exp = date(2026, 12, 18)
    occs: list[str] = []
    for idx in range(25):
        strike = 400.0 + idx * 5.0
        occ = format_occ("MSFT", exp, "C", strike)
        occs.append(occ)
        ib.details_by_query.append(_make_opt_details("MSFT", exp, strike, "C", con_id=7000 + idx, under_con_id=201))

    def _on_sub(contract: Contract, t: Ticker) -> None:
        t.marketDataType = 1
        t.bid, t.ask = 4.0, 4.2
        if contract.secType == "OPT":
            t.modelGreeks = OptionComputation(0, impliedVol=0.22, delta=0.35, gamma=0.01, vega=0.12, theta=-0.04, undPrice=420.0)
        data.on_ticker_update(t, observed_at=cur)

    ib.on_subscribe = _on_sub
    data = IbkrOptionsData(
        ib,
        broker=SimpleNamespace(connection_generation=1),
        clock=lambda: cur,
        max_concurrent_lines=10,  # 1 pinned underlying + at most 9 option legs simultaneously = 10 lines max!
        settle_timeout_s=0.0,
    )
    snaps = asyncio.run(data.get_option_snapshots(occs))
    assert len(snaps) == 25
    assert ib.peak_active_streams <= 10
    # After batch completion, only the 1 pinned underlying stream remains active; all 25 option lines cancelled!
    assert ib.active_streams == {201}
    assert all(flag is False for flag in ib.regulatory_snapshots)


# ---------------------------------------------------------------------- 6. Vol Bundle Math & Consumer Proof (ibkr_iv30_rv30_proxy_v1)
def test_native_vol_bundle_stk_adjusted_last_vs_xsp_ind_trades_and_consumer_integration() -> None:
    cal = _DefaultNyseSessionCalendar()
    cur = datetime(2026, 11, 24, 16, 0, tzinfo=timezone.utc)
    ny_today = cur.astimezone(IbkrOptionsData.__init__.__globals__["ET"]).date()
    prev_session = cal.previous_session(ny_today).date

    # Build 230 contiguous NY trading sessions ending on prev_session (+ 1 incomplete today bar that must be ignored!)
    sessions: list[date] = []
    d = prev_session
    for _ in range(230):
        sessions.append(d)
        d = cal.previous_session(d).date
    sessions.reverse()

    ib = _StubIb(clock_fn=lambda: cur)
    xsp = Contract(secType="IND", conId=4200, symbol="XSP", exchange="CBOE", currency="USD")
    aapl = Contract(secType="STK", conId=101, symbol="AAPL", exchange="SMART", currency="USD")
    ib.contracts_by_key[("IND", "XSP")] = xsp
    ib.contracts_by_key[("STK", "AAPL")] = aapl

    # Alternating mild daily moves (~0.8%/day -> RV30 ~ 0.13) and historical IV around 0.16..0.24; live IV30 = 0.28!
    def _build_bars(base_px: float) -> tuple[list[BarData], list[BarData]]:
        px_bars: list[BarData] = []
        iv_bars: list[BarData] = []
        px = base_px
        for i, sess_d in enumerate(sessions):
            px = px * (1.008 if i % 2 == 0 else 0.993)
            px_bars.append(BarData(date=sess_d.strftime("%Y%m%d"), close=round(px, 4)))
            iv_val = 0.15 + (i % 20) * 0.005  # 0.15 .. 0.245
            iv_bars.append(BarData(date=sess_d.strftime("%Y%m%d"), close=round(iv_val, 4)))
        # Incomplete today bar (must be dropped!)
        px_bars.append(BarData(date=ny_today.strftime("%Y%m%d"), close=99999.0))
        iv_bars.append(BarData(date=ny_today.strftime("%Y%m%d"), close=4.5))
        return px_bars, iv_bars

    xsp_px, xsp_iv = _build_bars(580.0)
    ib.bars_by_key[(4200, "TRADES")] = xsp_px
    ib.bars_by_key[(4200, "OPTION_IMPLIED_VOLATILITY")] = xsp_iv

    stk_px, stk_iv = _build_bars(220.0)
    ib.bars_by_key[(101, "ADJUSTED_LAST")] = stk_px
    ib.bars_by_key[(101, "OPTION_IMPLIED_VOLATILITY")] = stk_iv

    def _on_sub(contract: Contract, t: Ticker) -> None:
        t.marketDataType = 1
        if contract.secType == "IND":
            t.last = 590.25
        else:
            t.bid, t.ask = 224.90, 225.10
        t.impliedVolatility = 0.28
        data.on_ticker_update(t, observed_at=cur - timedelta(seconds=2))

    ib.on_subscribe = _on_sub
    broker = SimpleNamespace(
        connection_generation=4,
        capabilities=SimpleNamespace(native_vol_history=True, real_commissions=True),
    )
    data = IbkrOptionsData(ib, broker=broker, calendar=cal, clock=lambda: cur, settle_timeout_s=0.0)

    b_xsp = asyncio.run(data.vol_bundle("XSP", cur))
    assert b_xsp is not None
    assert b_xsp.policy_version == NATIVE_VOL_POLICY_VERSION
    assert b_xsp.sec_type == "IND"
    assert b_xsp.spot.exchange == "CBOE"
    assert b_xsp.spot.con_id == 4200
    assert b_xsp.rv_return_count == 21
    assert b_xsp.iv_sample_count == 230
    assert b_xsp.latest_completed_session == prev_session
    assert b_xsp.iv_pct_1y == pytest.approx(100.0)
    assert (4200, "", "1 Y", "1 day", "TRADES", True) in ib.hist_calls

    b_stk = asyncio.run(data.vol_bundle("AAPL", cur))
    assert b_stk is not None
    assert b_stk.sec_type == "STK"
    assert (101, "", "1 Y", "1 day", "ADJUSTED_LAST", True) in ib.hist_calls
    vi = b_stk.to_vol_inputs()
    assert vi.fcst_atm_iv is None and vi.ex_ern_iv20 is None and vi.implied_earn_move is None

    # End-to-end check with OptionsSnapshotService._native_probes (research_pipeline_engineer consumer)!
    opts = SimpleNamespace(calendar=cal, broker=broker)
    svc = OptionsSnapshotService(
        config=None, orats=None, uw=None, options=opts, ledger=None, prices=None,
        research_store=None, clock=lambda: cur, http=None, native=data,
    )
    svc._official_macro_hazard = lambda now, through: False
    probed = asyncio.run(svc._native_probes("XSP", cur, cur + timedelta(seconds=20), credit=True, cheap=False))
    assert probed is not None
    proof, _ref, _cal_ref, ma20 = probed
    assert proof.allows(Family.IRON_CONDOR, cur) is True
    assert proof.underlier_id == 4200 and proof.connection_epoch == 4 and ma20 == pytest.approx(b_xsp.ma20)

    # Pure math tie & <200-sample fail-closed checks
    assert compute_iv_percentile_1y([0.20] * 199, 0.20) is None
    pct_tie, n_tie = compute_iv_percentile_1y([0.10] * 100 + [0.20] * 50 + [0.30] * 50, 0.20)  # type: ignore[misc]
    assert n_tie == 200 and pct_tie == pytest.approx(100.0 * (100 + 25) / 200)
    assert compute_rv30_proxy([100.0] * 21) is None  # fewer than 22 closes fails closed
    assert compute_rv30_proxy([100.0] * 22) is None  # degenerate zero-vol series fails closed
    rv_val, rv_n = compute_rv30_proxy([100.0 * (1.01 if i % 2 else 0.99) for i in range(22)])  # type: ignore[misc]
    assert rv_n == 21 and 0.0 < rv_val < 1.0 and math.isfinite(rv_val)


# ---------------------------------------------------------------------- 7. OptionsProviderRuntime Native Wiring
def test_provider_runtime_wires_native_spot_ibkr_policy_and_suppresses_alpaca_opra_probe(tmp_path) -> None:
    from stock_agent.config import Config

    conf = Config(DATA_DIR=tmp_path)
    conf.OPENAI_API_KEY = ""
    native_stub = SimpleNamespace(
        spot_quote=AsyncMock(return_value=SimpleNamespace(symbol="XSP", price=591.0, at=NOW)),
        confirmed_option_quote_grade=Mock(side_effect=["unavailable", "realtime"]),
    )
    broker = SimpleNamespace(
        data_url="https://data.alpaca.markets",
        capabilities=SimpleNamespace(native_vol_history=True, real_commissions=True),
        options_data=native_stub,
    )
    policy_fn = Mock(return_value="tier_small")
    ctx = SimpleNamespace(context=Mock(), prepare=AsyncMock(), current_ibkr_policy=policy_fn, quote_grade="indicative")
    snap = SimpleNamespace(load=AsyncMock(), options_vol=AsyncMock(), earnings=AsyncMock(), poll=AsyncMock())
    hooks = SimpleNamespace(alpaca_option_feed=None, alpaca_opra_denied=None)
    sched = SimpleNamespace(
        config=conf,
        broker=broker,
        health=SimpleNamespace(record_options_health=Mock(), latch_missing_key=Mock()),
        ledger=SimpleNamespace(),
        options_ledger=SimpleNamespace(),
        calendar=_DefaultNyseSessionCalendar(),
        prices=SimpleNamespace(),
        research_store=SimpleNamespace(),
        store=SimpleNamespace(get_json=lambda *a, **k: None, set_json=lambda *a, **k: None, risk_state_get=lambda k, d=None: d, risk_state_set=lambda *a: None),
        http=SimpleNamespace(),
        options=SimpleNamespace(settings=OptionsSettings(desk_enabled=True, engine_v2=True), _spot=Mock()),
        _alert=AsyncMock(),
        _option_spot=AsyncMock(side_effect=AssertionError("must not call Alpaca/PriceService spot on IBKR")),
        _option_family_stage=Mock(),
    )
    services = SimpleNamespace(
        options_snapshot_factory=Mock(return_value=snap),
        options_context_factory=Mock(return_value=ctx),
        options_uw_http=Mock(),
    )
    runtime = OptionsProviderRuntime(sched, services, hooks, clock=lambda: NOW)
    assert runtime.native is native_stub
    assert services.options_snapshot_factory.call_args.kwargs["native"] is native_stub
    assert hooks.ibkr_policy is policy_fn
    assert hooks.alpaca_option_feed is None
    assert runtime.option_quote_grade(NOW) == "unavailable"
    assert runtime.option_quote_grade(NOW) == "realtime"
    assert ctx.quote_grade == "realtime"

    got_spot = asyncio.run(sched.options._spot("XSP"))
    assert got_spot.price == 591.0
    native_stub.spot_quote.assert_awaited_once_with("XSP", NOW, require_realtime=True)

    # refresh_alpaca_feed is a strict no-op when native_vol_history is active!
    asyncio.run(runtime.refresh_alpaca_feed())
    assert runtime.alpaca_feed() == "indicative"
    for native_reason in (
        "native_index_evidence_required",
        "native_vol_adapter_unavailable",
        "native_vol_evidence_unavailable",
    ):
        snap.reason = lambda _n, r=native_reason: r
        assert runtime.scan_reason(object()) == native_reason


# ---------------------------------------------------------------------- 8. Stale One-Sided Side, Error 354/1101 & Shared ConIdCache
def test_non_refreshing_side_error_354_1101_and_attach_ibkr_options_shared_cache(tmp_path) -> None:
    from stock_agent.config import Config
    from stock_agent.ibkr.options_exec_ibkr import attach_ibkr_options

    cur = NOW
    ib = _StubIb(clock_fn=lambda: cur)
    aapl = Contract(secType="STK", conId=101, symbol="AAPL", exchange="SMART", currency="USD")
    ib.contracts_by_key[("STK", "AAPL")] = aapl
    exp = date(2026, 12, 18)
    occ = format_occ("AAPL", exp, "C", 230)
    ib.details_by_query = [_make_opt_details("AAPL", exp, 230.0, "C", con_id=601, under_con_id=101)]

    stale_bid_t = cur - timedelta(seconds=45)
    fresh_ask_t = cur - timedelta(seconds=2)

    def _sub(contract: Contract, t: Ticker) -> None:
        t.marketDataType = 1
        if contract.secType == "STK":
            t.bid, t.ask = 229.90, 230.10
            data.on_ticker_update(t, observed_at=fresh_ask_t)
        else:
            t.bid = 4.10
            t.ticks = [_TickData(1)]  # type: ignore[attr-defined]
            data.on_ticker_update(t, observed_at=stale_bid_t)
            t.ask = 4.20
            t.ticks = [_TickData(2)]  # type: ignore[attr-defined]
            data.on_ticker_update(t, observed_at=fresh_ask_t)
            t.modelGreeks = OptionComputation(0, impliedVol=0.25, delta=0.50, gamma=0.02, vega=0.15, theta=-0.06, undPrice=230.0)
            t.ticks = [_TickData(13)]  # type: ignore[attr-defined]
            data.on_ticker_update(t, observed_at=fresh_ask_t)

    ib.on_subscribe = _sub
    data = IbkrOptionsData(ib, broker=SimpleNamespace(connection_generation=1), clock=lambda: cur, settle_timeout_s=0.0)
    snaps = asyncio.run(data.get_option_snapshots([occ]))
    mgr = OptionsManager.__new__(OptionsManager)
    mgr.settings = OptionsSettings(desk_enabled=True, engine_v2=True)
    mgr._desk = SimpleNamespace(alpaca_option_feed=None, alpaca_opra_denied=None, option_feed_grade="unavailable")
    mgr.broker = SimpleNamespace(get_option_snapshots=AsyncMock(return_value=snaps))
    cq = asyncio.run(mgr._quotes([occ]))[occ]
    assert cq.quote_at == stale_bid_t
    # Even though ask refreshed 2s ago, stale 45s bid causes realtime_leg(..., max_age=30s) to fail closed!
    assert realtime_leg(cq, cur, 30.0) is False

    # Error 1101 (connectivity restored, subscriptions lost) purges confirmed live OPRA grade immediately!
    assert data.confirmed_option_quote_grade(cur) == "realtime"
    ib.errorEvent.emit(0, 1101, "Connectivity restored - data lost", None)
    assert data.confirmed_option_quote_grade(cur) == "unavailable"

    # Error 354 on subscribed stream downgrades stream and blocks live grade!
    _ = asyncio.run(data.spot_quote("AAPL", cur))
    ib.errorEvent.emit(1, 354, "Requested market data is not subscribed", aapl)
    assert asyncio.run(data.spot_quote("AAPL", cur, require_realtime=True)) is None

    # attach_ibkr_options + make_options_data share exact IbkrOptionsData & ConIdCache!
    conf = Config(DATA_DIR=tmp_path)
    fake_client = SimpleNamespace(
        config=conf,
        ib=ib,
        account="U_TEST_SYNTH",
        settings=SimpleNamespace(client_id=7),
        orders=Mock(),
        fills=Mock(),
        _view=Mock(),
        session=SimpleNamespace(connected=lambda: True),
        connection_generation=2,
        capabilities=SimpleNamespace(native_vol_history=True, real_commissions=True),
        options=None,
        _req=lambda fn, _name: fn(),
        _ensure_writable=lambda _op: None,
        _next_order_id=lambda: 1,
    )
    fake_client.attach_options = lambda o: setattr(fake_client, "options", o)
    opts = attach_ibkr_options(fake_client)
    rebound = make_options_data(conf, fake_client, clock=lambda: cur, calendar=_DefaultNyseSessionCalendar())
    assert rebound is opts.data
    opts.cache.put(occ, 601)
    assert rebound.con_ids.get(occ) == 601


def test_vol_bundle_fails_closed_on_missing_session_gap_in_trailing_22_closes() -> None:
    cal = _DefaultNyseSessionCalendar()
    cur = datetime(2026, 11, 24, 16, 0, tzinfo=timezone.utc)
    ny_today = cur.astimezone(IbkrOptionsData.__init__.__globals__["ET"]).date()
    prev_session = cal.previous_session(ny_today).date
    sessions: list[date] = []
    d = prev_session
    for _ in range(230):
        sessions.append(d)
        d = cal.previous_session(d).date
    sessions.reverse()

    ib = _StubIb(clock_fn=lambda: cur)
    aapl = Contract(secType="STK", conId=101, symbol="AAPL", exchange="SMART", currency="USD")
    ib.contracts_by_key[("STK", "AAPL")] = aapl
    # Drop session[-5] from price bars -> contiguity gap inside 22 closes must fail closed!
    px_bars = [
        BarData(date=s.strftime("%Y%m%d"), close=200.0 + (i % 5))
        for i, s in enumerate(sessions)
        if i != len(sessions) - 5
    ]
    iv_bars = [BarData(date=s.strftime("%Y%m%d"), close=0.22) for s in sessions]
    ib.bars_by_key[(101, "ADJUSTED_LAST")] = px_bars
    ib.bars_by_key[(101, "OPTION_IMPLIED_VOLATILITY")] = iv_bars

    def _sub(contract: Contract, t: Ticker) -> None:
        t.marketDataType = 1
        t.bid, t.ask = 201.9, 202.1
        t.impliedVolatility = 0.25
        data.on_ticker_update(t, observed_at=cur - timedelta(seconds=1))

    ib.on_subscribe = _sub
    data = IbkrOptionsData(ib, broker=SimpleNamespace(connection_generation=1), calendar=cal, clock=lambda: cur, settle_timeout_s=0.0)
    assert asyncio.run(data.vol_bundle("AAPL", cur)) is None

