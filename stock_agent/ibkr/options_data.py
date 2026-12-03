"""IBKR-native options chain, live OPRA quote clock, model Greeks & vol history (Rulings I6, I10, I13, I20, I24).

Talks only to the narrow ``IbApi`` seam (``INTERFACES.md`` §6) and shares
``stock_agent.ibkr.contracts`` so OCC symbol parsing, ``XSP`` ``IND`` routing,
``ConIdCache``, and ``index_settlement_proof`` have a single source of truth.

Official TWS API references:
- Option chains: https://www.interactivebrokers.com/docs/tws-api/doc/contracts/option-chains
- Market data types (1..4): https://interactivebrokers.github.io/tws-api/market_data_type.html
- Streaming ticks (1/2, 23/24, 27/28, 66..76, 80..83): https://interactivebrokers.github.io/tws-api/tick_types.html
- Live ticks unavailable on options: https://www.interactivebrokers.com/docs/tws-api/doc/md/live-ticks
- Option model computations (10..13): https://interactivebrokers.github.io/tws-api/option_computations.html
- Market-data lines (100 default) & pacing (50 msg/s): https://www.interactivebrokers.com/docs/tws-api/doc/md/market-data-limitations
- Historical limitations & ADJUSTED_LAST: https://interactivebrokers.github.io/tws-api/historical_limitations.html
  and https://www.interactivebrokers.com/docs/tws-api/doc/md/historical-bars
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from stock_agent.ibkr.contracts import (
    INDEX_OPTIONS,
    ConIdCache,
    ContractError,
    index_option_spec,
    index_settlement_proof,
    occ_from_local_symbol,
    option_contract,
    parse_occ,
    underlying_contract,
)
from stock_agent.ibkr.ib_types import Contract, ContractDetails, OptionComputation, Ticker, is_unset
from stock_agent.options_native_data import (
    NATIVE_VOL_POLICY_VERSION,
    NativeSpotQuote,
    NativeVolBundle,
)
from stock_agent.options_select import VolInputs
from stock_agent.options_structs import QuoteGrade

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")

# IBKR default market-data allowance is 100 concurrent lines and 50 msg/s.
DEFAULT_MAX_CONCURRENT_LINES = 32
HARD_MAX_CONCURRENT_LINES = 80
DEFAULT_MAX_MESSAGES_PER_SEC = 35.0
DEFAULT_BATCH_SETTLE_TIMEOUT_S = 0.25
DEFAULT_REQUEST_TIMEOUT_S = 15.0
CONFIRMATION_MAX_AGE_S = 120.0
OPEN_QUOTE_TTL_S = 30.0
DELAYED_QUOTE_DELAY_S = 900

# Delayed streaming tick types (must never be promoted to live OPRA).
_DELAYED_TICK_TYPES = frozenset({66, 67, 68, 69, 70, 71, 72, 73, 74, 75, 76, 80, 81, 82, 83})
_ENTITLEMENT_ERROR_CODES = frozenset({354, 10089, 10090, 10167, 10197})
_DISCONNECT_ERROR_CODES = frozenset({1100, 1300, 2110})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _clean_positive(val: Any) -> float | None:
    if is_unset(val):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f <= 0.0:
        return None
    return f


def _clean_vol_decimal(val: Any) -> float | None:
    """Validate IBKR annualized volatility in decimal units (e.g. 0.185 = 18.5%)."""
    if is_unset(val):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or abs(f + 1.0) < 1e-12 or abs(f + 2.0) < 1e-12:
        return None
    if not 0.0 < f <= 5.0:
        return None
    return f


def _clean_greek(val: Any) -> float | None:
    """Filter TWS OptionComputation sentinels (-2, None, NaN, DBL_MAX)."""
    if is_unset(val):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or abs(f + 2.0) < 1e-12:
        return None
    return f


@dataclass(frozen=True)
class _CleanModelGreeks:
    iv: float
    delta: float
    gamma: float
    theta: float
    vega: float
    und_price: float | None


def _clean_model_greeks(comp: OptionComputation | Any | None, *, right: str) -> _CleanModelGreeks | None:
    if comp is None:
        return None
    iv = _clean_vol_decimal(getattr(comp, "impliedVol", None))
    delta = _clean_greek(getattr(comp, "delta", None))
    gamma = _clean_greek(getattr(comp, "gamma", None))
    theta = _clean_greek(getattr(comp, "theta", None))
    vega = _clean_greek(getattr(comp, "vega", None))
    if iv is None or delta is None or gamma is None or theta is None or vega is None:
        return None
    r = right[:1].upper()
    if r == "C":
        if not -1e-6 <= delta <= 1.0 + 1e-6:
            return None
        delta = min(1.0, max(0.0, delta))
    elif r == "P":
        if not -1.0 - 1e-6 <= delta <= 1e-6:
            return None
        delta = max(-1.0, min(0.0, delta))
    else:
        return None
    und = _clean_positive(getattr(comp, "undPrice", None))
    return _CleanModelGreeks(iv=iv, delta=delta, gamma=gamma, theta=theta, vega=vega, und_price=und)


def _bar_ny_date(raw: Any) -> date | None:
    if isinstance(raw, datetime):
        return (raw.astimezone(ET) if raw.tzinfo is not None else raw).date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if len(s) >= 8 and s[:8].isdigit():
            return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
        with contextlib.suppress(ValueError):
            return date.fromisoformat(s[:10])
    return None


def compute_rv30_proxy(closes: Sequence[float]) -> tuple[float, int] | None:
    """Annualized sample std (ddof=1) of 21 log returns from 22 completed closes."""
    if len(closes) < 22:
        return None
    window = [float(x) for x in closes[-22:]]
    if any(not math.isfinite(x) or x <= 0.0 for x in window):
        return None
    returns = [math.log(window[i] / window[i - 1]) for i in range(1, 22)]
    mean = sum(returns) / 21.0
    variance = sum((r - mean) ** 2 for r in returns) / 20.0
    rv30 = math.sqrt(variance) * math.sqrt(252.0)
    if not math.isfinite(rv30) or not 0.0 < rv30 <= 5.0:
        return None
    return rv30, 21


def compute_iv_percentile_1y(history_iv: Sequence[float], current_iv30: float) -> tuple[float, int] | None:
    """Empirical 0..100 rank over >= 200 valid closes in trailing 252 sessions (ties = 0.5)."""
    if not math.isfinite(current_iv30) or not 0.0 < current_iv30 <= 5.0:
        return None
    valid = [float(x) for x in history_iv[-252:] if math.isfinite(x) and 0.0 < float(x) <= 5.0]
    n = len(valid)
    if n < 200:
        return None
    less = sum(1 for x in valid if x < current_iv30)
    equal = sum(1 for x in valid if x == current_iv30)
    pct = 100.0 * (less + 0.5 * equal) / n
    return pct, n


@dataclass
class _SubRecord:
    contract: Contract
    ticker: Ticker
    symbol: str
    sec_type: str  # "OPT" | "STK" | "IND"
    right: str  # "C" | "P" | ""
    connection_epoch: int
    subscription_epoch: int
    subscribed_at: datetime
    market_data_type: int = 0
    initial_cache_cleared: bool = False
    entitlement_error: int | None = None
    lost_subscription: bool = False
    bid: float | None = None
    bid_at: datetime | None = None
    ask: float | None = None
    ask_at: datetime | None = None
    last: float | None = None
    last_at: datetime | None = None
    delayed_at: datetime | None = None
    iv30: float | None = None
    iv30_at: datetime | None = None
    hv30: float | None = None
    open_interest: int | None = None
    volume: int | None = None
    greeks: _CleanModelGreeks | None = None
    greeks_at: datetime | None = None
    und_price: float | None = None
    und_at: datetime | None = None
    ready_event: asyncio.Event | None = None


class _HistoricalPacer:
    """Stay safely below IBKR's 60/10m, 6/2s per contract, and 15s identical-query rules."""

    def __init__(
        self,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self._monotonic = monotonic
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._events: deque[tuple[float, tuple[Any, ...], int]] = deque()

    async def acquire(self, key: tuple[Any, ...], *, weight: int = 1) -> None:
        async with self._lock:
            while True:
                now_ts = self._monotonic()
                while self._events and now_ts - self._events[0][0] >= 600.0:
                    self._events.popleft()
                wait_s = 0.0
                used_10m = sum(w for _, _, w in self._events)
                if used_10m + weight > 45 and self._events:
                    wait_s = max(wait_s, 600.01 - (now_ts - self._events[0][0]))
                same_contract = [t for t, k, _ in self._events if k[:2] == key[:2] and now_ts - t < 2.0]
                if len(same_contract) + weight > 4 and same_contract:
                    wait_s = max(wait_s, 2.01 - (now_ts - same_contract[0]))
                identical = [t for t, k, _ in self._events if k == key and now_ts - t < 16.0]
                if identical:
                    wait_s = max(wait_s, 16.01 - (now_ts - identical[-1]))
                if wait_s <= 0.0:
                    self._events.append((now_ts, key, weight))
                    return
                await self._sleep(min(wait_s, 2.0))


_NYSE_HOLIDAYS_2025 = frozenset(
    date.fromisoformat(d)
    for d in (
        "2025-01-01", "2025-01-09", "2025-01-20", "2025-02-17", "2025-04-18",
        "2025-05-26", "2025-06-19", "2025-07-04", "2025-09-01", "2025-11-27",
        "2025-12-25",
    )
)


@dataclass(frozen=True, slots=True)
class _SessionStub:
    date: date


class _DefaultNyseSessionCalendar:
    """Reviewed 2025-2028 NYSE session lookup for trailing 252-day alignment."""

    @staticmethod
    def is_session(day: date) -> bool:
        if day.weekday() >= 5:
            return False
        if date(2025, 1, 1) <= day <= date(2025, 12, 31):
            return day not in _NYSE_HOLIDAYS_2025
        from stock_agent.ibkr.calendar import FIRST_DATE, LAST_DATE, calendar_days

        if FIRST_DATE <= day <= LAST_DATE:
            return bool(calendar_days(day, day))
        return False

    def session_on(self, day: date) -> _SessionStub | None:
        return _SessionStub(day) if self.is_session(day) else None

    def previous_session(self, day: date) -> _SessionStub | None:
        cand = day - timedelta(days=1)
        for _ in range(14):
            if self.is_session(cand):
                return _SessionStub(cand)
            cand -= timedelta(days=1)
        return None

    def next_session(self, day: date) -> _SessionStub | None:
        cand = day + timedelta(days=1)
        for _ in range(14):
            if self.is_session(cand):
                return _SessionStub(cand)
            cand += timedelta(days=1)
        return None

    def trading_days_between(self, start: date, end: date) -> int | None:
        if end < start:
            return None
        count = 0
        cand = start + timedelta(days=1)
        while cand <= end:
            if self.is_session(cand):
                count += 1
            cand += timedelta(days=1)
        return count


class IbkrOptionsData:
    """IBKR-native options chains, live epoch-bound quotes, model Greeks, and vol bundles."""

    def __init__(
        self,
        ib: Any,
        *,
        broker: Any = None,
        config: Any = None,
        calendar: Any = None,
        con_ids: ConIdCache | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
        max_concurrent_lines: int = DEFAULT_MAX_CONCURRENT_LINES,
        max_messages_per_sec: float = DEFAULT_MAX_MESSAGES_PER_SEC,
        settle_timeout_s: float = DEFAULT_BATCH_SETTLE_TIMEOUT_S,
        request_timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
    ) -> None:
        self._ib = ib
        self._broker = broker
        self._config = config
        self._calendar = calendar
        self.con_ids = con_ids or getattr(broker, "con_ids", None) or ConIdCache()
        self._clock = clock or _utc_now
        self._sleep = sleep
        self.max_concurrent_lines = max(1, min(int(max_concurrent_lines), HARD_MAX_CONCURRENT_LINES))
        self.max_messages_per_sec = max(1.0, min(float(max_messages_per_sec), 45.0))
        self.settle_timeout_s = max(0.0, float(settle_timeout_s))
        self.request_timeout_s = max(0.1, float(request_timeout_s))

        self._local_connection_epoch = 1
        self._active_connection_epoch = self._read_connection_epoch()
        self._next_subscription_epoch = 0
        self._mdt_requested_epoch: int | None = None

        self._subs: dict[int, _SubRecord] = {}
        self._pinned_con_ids: set[int] = set()
        self._underlying_con_ids: dict[tuple[int, str], Contract] = {}
        self._details_cache: dict[tuple[int, str], ContractDetails | None] = {}
        self._settlement_cache: dict[tuple[int, str], tuple[bool, str]] = {}
        self._hist_bar_cache: dict[tuple[int, int, str, date], list[tuple[date, float]]] = {}
        self._last_confirmed_realtime_at: datetime | None = None

        self._rate_lock = asyncio.Lock()
        self._msg_timestamps: deque[float] = deque()
        self._batch_lock = asyncio.Lock()
        self._monotonic = time.monotonic
        self._fallback_calendar = _DefaultNyseSessionCalendar()
        self._hist_pacer = _HistoricalPacer(monotonic=self._monotonic, sleep=self._sleep)
        self._wire_events()

    def bind_runtime(
        self,
        *,
        clock: Callable[[], datetime] | None = None,
        calendar: Any = None,
        con_ids: ConIdCache | None = None,
    ) -> None:
        """Bind scheduler clock/calendar and IbkrOptions' shared ConIdCache when wired post-factory."""
        if clock is not None:
            self._clock = clock
        if calendar is not None:
            self._calendar = calendar
        if con_ids is not None and con_ids is not self.con_ids:
            for occ, cid in list(self.con_ids._by_occ.items()):
                con_ids.put(occ, cid)
            self.con_ids = con_ids

    # ------------------------------------------------------------------ epochs & events
    def _wire_events(self) -> None:
        disc = getattr(self._ib, "disconnectedEvent", None)
        if disc is not None and hasattr(disc, "__iadd__"):
            disc += self._on_disconnected
        err = getattr(self._ib, "errorEvent", None)
        if err is not None and hasattr(err, "__iadd__"):
            err += self._on_error
        pending = getattr(self._ib, "pendingTickersEvent", None)
        if pending is not None and hasattr(pending, "__iadd__"):
            pending += self._on_pending_tickers

    def _read_connection_epoch(self) -> int:
        if self._broker is not None:
            gen = getattr(self._broker, "connection_generation", None)
            if isinstance(gen, int) and gen >= 0:
                return gen
            sess = getattr(self._broker, "session", None)
            sgen = getattr(sess, "connection_generation", None)
            if isinstance(sgen, int) and sgen >= 0:
                return sgen
        return self._local_connection_epoch

    def current_connection_epoch(self) -> int:
        epoch = self._read_connection_epoch()
        if epoch != self._active_connection_epoch:
            self._purge_epoch(epoch)
        return self._active_connection_epoch

    def _purge_epoch(self, new_epoch: int) -> None:
        self._active_connection_epoch = new_epoch
        self._mdt_requested_epoch = None
        self._subs.clear()
        self._pinned_con_ids.clear()
        self._underlying_con_ids.clear()
        self._details_cache.clear()
        self._settlement_cache.clear()
        self._last_confirmed_realtime_at = None

    def _on_disconnected(self, *_args: Any) -> None:
        ext = getattr(self._broker, "connection_generation", None) if self._broker is not None else None
        if not isinstance(ext, int):
            self._local_connection_epoch += 1
        self._purge_epoch(self._read_connection_epoch())

    def _on_error(self, _req_id: Any, code: Any, _msg: Any = "", contract: Any = None) -> None:
        try:
            err_code = int(code)
        except (TypeError, ValueError):
            return
        if err_code in _DISCONNECT_ERROR_CODES:
            ext = getattr(self._broker, "connection_generation", None) if self._broker is not None else None
            if not isinstance(ext, int):
                self._local_connection_epoch += 1
            self._purge_epoch(self._read_connection_epoch())
            return
        if err_code == 1101:
            # Connectivity restored with market-data subscriptions lost: invalidate every stream.
            for sub in self._subs.values():
                sub.lost_subscription = True
                sub.initial_cache_cleared = False
            self._last_confirmed_realtime_at = None
            return
        if err_code in _ENTITLEMENT_ERROR_CODES and contract is not None:
            cid = int(getattr(contract, "conId", 0) or 0)
            if cid and cid in self._subs:
                sub = self._subs[cid]
                sub.entitlement_error = err_code
                sub.initial_cache_cleared = False
                if sub.ready_event is not None:
                    sub.ready_event.set()

    def _on_pending_tickers(self, tickers: Any) -> None:
        for ticker in tickers or ():
            self.on_ticker_update(ticker)

    def _session_on(self, day: date) -> Any:
        if self._calendar is not None:
            fn = getattr(self._calendar, "session_on", None)
            if callable(fn):
                got = fn(day)
                if got is not None:
                    return got
        return self._fallback_calendar.session_on(day)

    def _previous_session(self, day: date) -> Any:
        if self._calendar is not None:
            fn = getattr(self._calendar, "previous_session", None)
            if callable(fn):
                got = fn(day)
                if got is not None:
                    return got
        return self._fallback_calendar.previous_session(day)

    # ------------------------------------------------------------------ pacing
    async def _bounded(self, aw: Any, what: str) -> Any:
        """Every Gateway request ends: the real Gateway has left contract-details, qualify
        and history requests unanswered for 30 s+ (Phase B, 3 Dec 2026). A timeout raises
        TimeoutError and caches nothing, so the caller sees "unavailable", never "none"."""
        try:
            return await asyncio.wait_for(aw, timeout=self.request_timeout_s)
        except TimeoutError:
            logger.warning("IBKR %s unanswered after %.0fs", what, self.request_timeout_s)
            raise

    async def _pace_message(self, count: int = 1) -> None:
        async with self._rate_lock:
            for _ in range(max(1, count)):
                while True:
                    now_ts = self._monotonic()
                    while self._msg_timestamps and now_ts - self._msg_timestamps[0] >= 1.0:
                        self._msg_timestamps.popleft()
                    if len(self._msg_timestamps) < self.max_messages_per_sec:
                        self._msg_timestamps.append(now_ts)
                        break
                    wait_s = max(0.005, 1.005 - (now_ts - self._msg_timestamps[0]))
                    await self._sleep(wait_s)

    async def _ensure_live_market_data_type(self, epoch: int) -> None:
        if self._mdt_requested_epoch != epoch:
            await self._pace_message(1)
            self._ib.reqMarketDataType(1)
            self._mdt_requested_epoch = epoch

    # ------------------------------------------------------------------ streaming state machine
    def _subscribe(self, contract: Contract, *, symbol: str, generic_ticks: str) -> _SubRecord:
        epoch = self.current_connection_epoch()
        cid = int(getattr(contract, "conId", 0) or 0)
        existing = self._subs.get(cid)
        if existing is not None and existing.connection_epoch == epoch and not existing.lost_subscription:
            return existing
        self._next_subscription_epoch += 1
        sub_epoch = self._next_subscription_epoch
        now = _as_utc(self._clock())
        rec = _SubRecord(
            contract=contract,
            ticker=None,
            symbol=symbol,
            sec_type=str(getattr(contract, "secType", "") or ""),
            right=str(getattr(contract, "right", "") or ""),
            connection_epoch=epoch,
            subscription_epoch=sub_epoch,
            subscribed_at=now,
            market_data_type=0,
            initial_cache_cleared=False,
            ready_event=asyncio.Event(),
        )
        # Register BEFORE reqMktData so synchronous callbacks during subscription land on rec!
        self._subs[cid] = rec
        # HARD RULE: never set regulatorySnapshot=True (USD 0.01/0.03 per-snapshot fee).
        ticker = self._ib.reqMktData(
            contract,
            genericTickList=generic_ticks,
            snapshot=False,
            regulatorySnapshot=False,
        )
        rec.ticker = ticker
        if rec.market_data_type == 0:
            rec.market_data_type = int(getattr(ticker, "marketDataType", 0) or 0)
        # Capture non-live delayed/frozen fallback immediately if IBKR already downgraded the stream,
        # while NEVER marking initial_cache_cleared=True from pre-attach cached state!
        if not rec.initial_cache_cleared and rec.market_data_type in (2, 3, 4):
            rec.bid = _clean_positive(getattr(ticker, "bid", None))
            rec.ask = _clean_positive(getattr(ticker, "ask", None))
            rec.last = _clean_positive(getattr(ticker, "last", None))
            t_time = getattr(ticker, "time", None)
            if rec.market_data_type == 3 and isinstance(t_time, datetime) and t_time.tzinfo is not None:
                rec.delayed_at = _as_utc(t_time)
            if rec.ready_event is not None:
                rec.ready_event.set()
        upd = getattr(ticker, "updateEvent", None)
        if upd is not None and hasattr(upd, "__iadd__"):
            upd += self.on_ticker_update
        return rec

    def _cancel_subscription(self, cid: int) -> None:
        if cid in self._pinned_con_ids:
            return
        rec = self._subs.pop(cid, None)
        if rec is None:
            return
        cancel = getattr(self._ib, "cancelMktData", None)
        if callable(cancel):
            with contextlib.suppress(Exception):
                cancel(rec.contract)

    @property
    def active_line_count(self) -> int:
        self.current_connection_epoch()
        return len(self._subs)

    def on_ticker_update(
        self,
        ticker: Ticker,
        *,
        observed_at: datetime | None = None,
        bid_updated: bool | None = None,
        ask_updated: bool | None = None,
        last_updated: bool | None = None,
        iv_updated: bool | None = None,
        greeks_updated: bool | None = None,
        und_updated: bool | None = None,
    ) -> None:
        """Process a post-subscription gateway callback in the active epoch."""
        contract = getattr(ticker, "contract", None)
        cid = int(getattr(contract, "conId", 0) or 0)
        if not cid:
            return
        epoch = self.current_connection_epoch()
        sub = self._subs.get(cid)
        if sub is None or sub.connection_epoch != epoch or sub.lost_subscription:
            return
        obs = _as_utc(observed_at or self._clock())
        sub.ticker = ticker

        raw_ticks = getattr(ticker, "ticks", None)
        tick_types: set[int] | None = None
        if isinstance(raw_ticks, Sequence) and len(raw_ticks) > 0:
            tick_types = {
                int(getattr(tk, "tickType", -1))
                for tk in raw_ticks
                if getattr(tk, "tickType", None) is not None
            }
            if tick_types & _DELAYED_TICK_TYPES:
                sub.market_data_type = 3
                sub.initial_cache_cleared = False
                sub.bid = _clean_positive(getattr(ticker, "bid", None))
                sub.ask = _clean_positive(getattr(ticker, "ask", None))
                t_time = getattr(ticker, "time", None)
                if isinstance(t_time, datetime) and t_time.tzinfo is not None:
                    sub.delayed_at = _as_utc(t_time)
                if sub.ready_event is not None:
                    sub.ready_event.set()
                return

        mdt = int(getattr(ticker, "marketDataType", 0) or 0)
        sub.market_data_type = mdt
        if mdt != 1 or sub.entitlement_error is not None:
            sub.initial_cache_cleared = False
            sub.bid = _clean_positive(getattr(ticker, "bid", None))
            sub.ask = _clean_positive(getattr(ticker, "ask", None))
            sub.last = _clean_positive(getattr(ticker, "last", None))
            t_time = getattr(ticker, "time", None)
            if mdt == 3 and isinstance(t_time, datetime) and t_time.tzinfo is not None:
                sub.delayed_at = _as_utc(t_time)
            if sub.ready_event is not None and mdt in (2, 3, 4):
                sub.ready_event.set()
            return

        # mdt == 1 in a post-attach callback with no entitlement error:
        sub.initial_cache_cleared = True

        def _should_stamp(explicit: bool | None, tick_code: int | tuple[int, ...], prev: Any, new: Any) -> bool:
            if new is None:
                return False
            if explicit is not None:
                return explicit
            if tick_types is not None:
                codes = (tick_code,) if isinstance(tick_code, int) else tick_code
                return any(c in tick_types for c in codes)
            # Without TickData list: confirm once post-attach, thereafter only on actual value change.
            return prev is None or prev != new

        new_bid = _clean_positive(getattr(ticker, "bid", None))
        if _should_stamp(bid_updated, 1, sub.bid, new_bid):
            sub.bid = new_bid
            sub.bid_at = obs

        new_ask = _clean_positive(getattr(ticker, "ask", None))
        if _should_stamp(ask_updated, 2, sub.ask, new_ask):
            sub.ask = new_ask
            sub.ask_at = obs

        new_last = _clean_positive(getattr(ticker, "last", None))
        if _should_stamp(last_updated, 4, sub.last, new_last):
            sub.last = new_last
            sub.last_at = obs

        new_iv = _clean_vol_decimal(getattr(ticker, "impliedVolatility", None))
        if _should_stamp(iv_updated, 24, sub.iv30, new_iv):
            sub.iv30 = new_iv
            sub.iv30_at = obs

        new_hv = _clean_vol_decimal(getattr(ticker, "histVolatility", None))
        if new_hv is not None and (tick_types is None or 23 in tick_types):
            sub.hv30 = new_hv

        vol_raw = _clean_positive(getattr(ticker, "volume", None))
        if vol_raw is not None:
            sub.volume = int(vol_raw)
        if sub.sec_type == "OPT":
            oi_attr = "callOpenInterest" if sub.right[:1].upper() == "C" else "putOpenInterest"
            oi_raw = _clean_positive(getattr(ticker, oi_attr, None))
            if oi_raw is not None:
                sub.open_interest = int(oi_raw)

        if sub.sec_type == "OPT":
            cleaned = _clean_model_greeks(getattr(ticker, "modelGreeks", None), right=sub.right)
            if _should_stamp(greeks_updated, 13, sub.greeks, cleaned):
                sub.greeks = cleaned
                sub.greeks_at = obs
                if cleaned is not None and cleaned.und_price is not None:
                    sub.und_price = cleaned.und_price
                    sub.und_at = obs
            elif und_updated and cleaned is not None and cleaned.und_price is not None:
                sub.und_price = cleaned.und_price
                sub.und_at = obs

        if (
            sub.sec_type == "OPT"
            and sub.bid is not None
            and sub.ask is not None
            and sub.bid_at is not None
            and sub.ask_at is not None
            and sub.greeks is not None
            and sub.greeks_at is not None
        ):
            self._last_confirmed_realtime_at = obs
            if sub.ready_event is not None:
                sub.ready_event.set()
        elif sub.sec_type in ("STK", "IND"):
            spot_ready = (
                (sub.last is not None or (sub.bid is not None and sub.ask is not None))
                if sub.sec_type == "IND"
                else (sub.bid is not None and sub.ask is not None)
            )
            if spot_ready and sub.ready_event is not None:
                sub.ready_event.set()

    def confirmed_option_quote_grade(self, now: datetime | None = None) -> str:
        """Confirmed runtime grade: ``realtime`` only on recent current-epoch live OPRA evidence."""
        self.current_connection_epoch()
        if self._last_confirmed_realtime_at is None:
            return QuoteGrade.UNAVAILABLE.value
        ref = _as_utc(now or self._clock())
        age = (ref - self._last_confirmed_realtime_at).total_seconds()
        if 0.0 <= age <= CONFIRMATION_MAX_AGE_S:
            return QuoteGrade.REALTIME.value
        return QuoteGrade.UNAVAILABLE.value

    # ------------------------------------------------------------------ contract qualification & XSP proof
    async def _qualify_underlying(self, root: str) -> Contract | None:
        sym = root.strip().upper()
        epoch = self.current_connection_epoch()
        cached = self._underlying_con_ids.get((epoch, sym))
        if cached is not None:
            return cached
        want = underlying_contract(sym)
        await self._pace_message(1)
        qualified = await self._bounded(self._ib.qualifyContractsAsync(want), "qualifyContracts")
        for c in qualified or ():
            cid = int(getattr(c, "conId", 0) or 0)
            if cid > 0 and str(getattr(c, "symbol", "")).upper() == sym:
                spec = index_option_spec(sym)
                if spec is not None and str(getattr(c, "secType", "")) != spec.underlying_sec_type:
                    return None
                self._underlying_con_ids[(epoch, sym)] = c
                return c
        return None

    async def _contract_details_for_occ(self, occ: str) -> ContractDetails | None:
        epoch = self.current_connection_epoch()
        if (epoch, occ) in self._details_cache:
            return self._details_cache[(epoch, occ)]
        try:
            want = option_contract(occ)
        except ContractError:
            self._details_cache[(epoch, occ)] = None
            return None
        await self._pace_message(1)
        rows = await self._bounded(self._ib.reqContractDetailsAsync(want), "reqContractDetails")
        matched: ContractDetails | None = None
        for d in rows or ():
            c = getattr(d, "contract", None)
            if c is None:
                continue
            local = occ_from_local_symbol(getattr(c, "localSymbol", ""))
            if local == occ and int(getattr(c, "conId", 0) or 0) > 0:
                self.con_ids.put(occ, int(c.conId))
                matched = d
                break
        self._details_cache[(epoch, occ)] = matched
        return matched

    async def verify_leg_settlement(self, occ: str) -> tuple[bool, str]:
        """Exact per-series ``ContractDetails`` settlement proof for ``XSP`` / index legs."""
        epoch = self.current_connection_epoch()
        cached = self._settlement_cache.get((epoch, occ))
        if cached is not None:
            return cached
        try:
            parts = parse_occ(occ)
        except ContractError as exc:
            return False, str(exc)
        if parts.root not in INDEX_OPTIONS:
            res = (False, f"{parts.root} is not a cash-settled index option")
            self._settlement_cache[(epoch, occ)] = res
            return res
        details = await self._contract_details_for_occ(occ)
        res = index_settlement_proof(occ, details)
        self._settlement_cache[(epoch, occ)] = res
        return res

    @staticmethod
    def _parse_date_filter(val: Any) -> date | None:
        if val is None or val == "":
            return None
        if isinstance(val, datetime):
            return val.date()
        if isinstance(val, date):
            return val
        s = str(val).strip()
        if len(s) == 8 and s.isdigit():
            return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
        return date.fromisoformat(s[:10])

    @staticmethod
    def _pm_settled_flag(details: ContractDetails, occ_ymd: str) -> bool | None:
        real = str(getattr(details, "realExpirationDate", "") or "")
        if not real or real != occ_ymd:
            return False if real else None
        ltt = str(getattr(details, "lastTradeTime", "") or "")
        if not ltt:
            return None
        hhmm = ltt.split(" ")[-1].replace(":", "")[:4]
        if hhmm and hhmm.isdigit():
            return int(hhmm) >= 1200
        return None

    async def get_option_contracts(self, underlying: str, **filters: Any) -> list[dict[str, Any]]:
        """Discover listed standard 100-multiplier contracts and prove ``XSP`` PM cash settlement."""
        sym = str(underlying or "").strip().upper()
        if not sym:
            return []
        und = await self._qualify_underlying(sym)
        if und is None:
            return []
        epoch = self.current_connection_epoch()
        spec = index_option_spec(sym)
        expected_sec_type = spec.underlying_sec_type if spec is not None else "STK"
        expected_tc = spec.trading_class if spec is not None else sym
        und_cid = int(getattr(und, "conId", 0))

        await self._pace_message(1)
        chains = await self._bounded(self._ib.reqSecDefOptParamsAsync(sym, "", expected_sec_type, und_cid),
                                     "reqSecDefOptParams")
        exp_gte = self._parse_date_filter(filters.get("expiration_date_gte"))
        exp_lte = self._parse_date_filter(filters.get("expiration_date_lte"))
        exp_exact = self._parse_date_filter(filters.get("expiration_date"))
        strike_gte = _clean_positive(filters.get("strike_price_gte"))
        strike_lte = _clean_positive(filters.get("strike_price_lte"))
        want_type = str(filters.get("type") or "").strip().lower()
        want_right = "C" if want_type == "call" else ("P" if want_type == "put" else "")

        expirations: set[str] = set()
        valid_strikes: set[Decimal] = set()
        for ch in chains or ():
            if str(getattr(ch, "exchange", "")) != "SMART":
                continue
            if str(getattr(ch, "multiplier", "")) != "100":
                continue
            if str(getattr(ch, "tradingClass", "")) != expected_tc:
                continue
            for raw_exp in getattr(ch, "expirations", ()) or ():
                d = self._parse_date_filter(raw_exp)
                if d is None:
                    continue
                if exp_exact is not None and d != exp_exact:
                    continue
                if exp_gte is not None and d < exp_gte:
                    continue
                if exp_lte is not None and d > exp_lte:
                    continue
                expirations.add(d.strftime("%Y%m%d"))
            for raw_k in getattr(ch, "strikes", ()) or ():
                try:
                    kd = Decimal(str(raw_k))
                except Exception:
                    continue
                kf = float(kd)
                if strike_gte is not None and kf < strike_gte - 1e-9:
                    continue
                if strike_lte is not None and kf > strike_lte + 1e-9:
                    continue
                valid_strikes.add(kd)

        if not expirations:
            return []

        rows_out: list[dict[str, Any]] = []
        seen_occ: set[str] = set()
        for ymd in sorted(expirations):
            query = Contract(
                secType="OPT",
                symbol=sym,
                lastTradeDateOrContractMonth=ymd,
                right=want_right,
                multiplier="100",
                exchange="SMART",
                currency="USD",
                tradingClass=expected_tc,
            )
            await self._pace_message(1)
            details_list = await self._bounded(self._ib.reqContractDetailsAsync(query), "reqContractDetails")
            for d in details_list or ():
                c = getattr(d, "contract", None)
                if c is None or int(getattr(c, "conId", 0) or 0) <= 0:
                    continue
                if str(getattr(c, "multiplier", "")) != "100":
                    continue
                if str(getattr(c, "tradingClass", "")) != expected_tc:
                    continue
                occ = occ_from_local_symbol(getattr(c, "localSymbol", ""))
                try:
                    parts = parse_occ(occ)
                except ContractError:
                    continue
                if parts.root != sym or occ in seen_occ:
                    continue
                kf = float(parts.strike)
                if strike_gte is not None and kf < strike_gte - 1e-9:
                    continue
                if strike_lte is not None and kf > strike_lte + 1e-9:
                    continue
                if valid_strikes and parts.strike not in valid_strikes:
                    continue
                if want_right and parts.right != want_right:
                    continue

                self.con_ids.put(occ, int(c.conId))
                self._details_cache[(epoch, occ)] = d

                if spec is not None:
                    proved, reason = index_settlement_proof(occ, d)
                    self._settlement_cache[(epoch, occ)] = (proved, reason)
                    if not proved:
                        # Ruling I20: never emit unproved/AM-settled XSP contracts as openable.
                        continue
                    style = spec.style
                    settlement = spec.settlement
                    pm_flag: bool | None = True
                else:
                    proved, reason = False, "equity_or_etf_physical"
                    style = "american"
                    settlement = "physical"
                    pm_flag = self._pm_settled_flag(d, parts.ymd)

                seen_occ.add(occ)
                opt_type = "call" if parts.right == "C" else "put"
                d_under_cid = int(getattr(d, "underConId", 0) or 0) or und_cid
                d_under_sec = str(getattr(d, "underSecType", "") or expected_sec_type)
                rows_out.append({
                    "symbol": occ,
                    "underlying_symbol": sym,
                    "type": opt_type,
                    "strike_price": str(parts.strike),
                    "expiration_date": parts.expiry.isoformat(),
                    "size": "100",
                    "open_interest": None,
                    "tradable": True,
                    "status": "active",
                    "style": style,
                    "con_id": int(c.conId),
                    "trading_class": str(getattr(c, "tradingClass", "")),
                    "under_sec_type": d_under_sec,
                    "under_con_id": d_under_cid,
                    "multiplier": str(getattr(c, "multiplier", "100")),
                    "real_expiration_date": str(getattr(d, "realExpirationDate", "") or ""),
                    "last_trade_time": str(getattr(d, "lastTradeTime", "") or ""),
                    "time_zone_id": str(getattr(d, "timeZoneId", "") or ""),
                    "pm_settled": pm_flag,
                    "exercise_style": style,
                    "settlement": settlement,
                    "xsp_settlement_verified": proved,
                    "xsp_settlement_reason": reason,
                })

        rows_out.sort(key=lambda r: (r["expiration_date"], float(r["strike_price"]), r["type"], r["symbol"]))
        return rows_out

    # ------------------------------------------------------------------ underlying spot & IV30
    async def _ensure_underlying_stream(self, symbol: str) -> tuple[Contract, _SubRecord] | None:
        sym = symbol.strip().upper()
        und = await self._qualify_underlying(sym)
        if und is None:
            return None
        epoch = self.current_connection_epoch()
        await self._ensure_live_market_data_type(epoch)
        cid = int(getattr(und, "conId", 0))
        self._pinned_con_ids.add(cid)
        existing = self._subs.get(cid)
        if existing is None or existing.connection_epoch != epoch or existing.lost_subscription:
            await self._pace_message(1)
            sub = self._subscribe(und, symbol=sym, generic_ticks="104,106")
        else:
            sub = existing
        if (
            not sub.initial_cache_cleared
            and sub.market_data_type not in (2, 3, 4)
            and sub.entitlement_error is None
            and self.settle_timeout_s > 0.0
            and sub.ready_event is not None
        ):
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(sub.ready_event.wait(), timeout=self.settle_timeout_s)
        return und, sub

    async def spot_quote(
        self, symbol: str, now: datetime | None = None, *, require_realtime: bool = True,
    ) -> NativeSpotQuote | None:
        """Return epoch-bound IBKR spot quote (``IND`` on ``CBOE`` for ``XSP``, ``STK`` on ``SMART``)."""
        sym = str(symbol or "").strip().upper()
        if not sym:
            return None
        ensured = await self._ensure_underlying_stream(sym)
        if ensured is None:
            return None
        und, sub = ensured
        epoch = self.current_connection_epoch()
        if sub.connection_epoch != epoch:
            return None
        ref = _as_utc(now or self._clock())
        sec_type = str(getattr(und, "secType", "STK") or "STK")
        exchange = str(getattr(und, "exchange", "CBOE" if sec_type == "IND" else "SMART"))
        cid = int(getattr(und, "conId", 0))

        is_live = (
            sub.market_data_type == 1
            and sub.initial_cache_cleared
            and sub.entitlement_error is None
            and not sub.lost_subscription
        )
        obs_at: datetime | None = None
        px: float | None = None
        if is_live:
            if sec_type == "IND":
                if sub.last is not None and sub.last_at is not None:
                    px, obs_at = sub.last, sub.last_at
                elif (
                    sub.bid is not None
                    and sub.ask is not None
                    and sub.ask >= sub.bid
                    and sub.bid_at is not None
                    and sub.ask_at is not None
                ):
                    px = (sub.bid + sub.ask) / 2.0
                    obs_at = min(sub.bid_at, sub.ask_at)
            else:
                if (
                    sub.bid is not None
                    and sub.ask is not None
                    and sub.ask >= sub.bid
                    and sub.bid_at is not None
                    and sub.ask_at is not None
                ):
                    px = (sub.bid + sub.ask) / 2.0
                    obs_at = min(sub.bid_at, sub.ask_at)
                elif sub.last is not None and sub.last_at is not None:
                    px, obs_at = sub.last, sub.last_at

        if is_live and px is not None and obs_at is not None:
            if (ref - obs_at).total_seconds() < -1e-6:
                return None
            return NativeSpotQuote(
                symbol=sym,
                sec_type=sec_type,
                exchange=exchange,
                con_id=cid,
                price=px,
                gateway_observed_at=obs_at,
                grade=QuoteGrade.REALTIME.value,
                market_data_type=1,
                connection_epoch=epoch,
                subscription_epoch=sub.subscription_epoch,
                quote_clock_source="ibkr_gateway",
                initial_cache_cleared=True,
                bid=sub.bid,
                ask=sub.ask,
                last=sub.last,
                bid_gateway_observed_at=sub.bid_at,
                ask_gateway_observed_at=sub.ask_at,
            )

        if require_realtime:
            return None

        fallback_px = (
            (sub.bid + sub.ask) / 2.0
            if sub.bid is not None and sub.ask is not None and sub.ask >= sub.bid
            else sub.last
        )
        if fallback_px is None:
            return None
        grade = (
            QuoteGrade.DELAYED.value
            if sub.market_data_type == 3
            else QuoteGrade.INDICATIVE.value
            if sub.market_data_type in (2, 4)
            else QuoteGrade.UNAVAILABLE.value
        )
        return NativeSpotQuote(
            symbol=sym,
            sec_type=sec_type,
            exchange=exchange,
            con_id=cid,
            price=fallback_px,
            gateway_observed_at=sub.delayed_at or sub.subscribed_at,
            grade=grade,
            market_data_type=sub.market_data_type,
            connection_epoch=epoch,
            subscription_epoch=sub.subscription_epoch,
            quote_clock_source="ibkr_gateway",
            initial_cache_cleared=False,
            bid=sub.bid,
            ask=sub.ask,
            last=sub.last,
        )

    # ------------------------------------------------------------------ option snapshots (100-line batched)
    def _snapshot_from_sub(
        self,
        occ: str,
        sub: _SubRecord,
        *,
        und_spot: NativeSpotQuote | None,
        settlement_verified: bool,
        settlement_reason: str,
    ) -> dict[str, Any]:
        epoch = self.current_connection_epoch()
        live_ready = (
            sub.connection_epoch == epoch
            and sub.market_data_type == 1
            and sub.initial_cache_cleared
            and sub.entitlement_error is None
            and not sub.lost_subscription
            and sub.bid is not None
            and sub.ask is not None
            and sub.ask >= sub.bid
            and sub.bid_at is not None
            and sub.ask_at is not None
        )

        und_at = sub.und_at
        if und_spot is not None and und_spot.connection_epoch == epoch and und_spot.at is not None:
            und_at = und_spot.at if und_at is None else min(und_at, und_spot.at)

        if live_ready:
            grade = QuoteGrade.REALTIME.value
            source = "ibkr_opra"
            quote_t: str | None = min(sub.bid_at, sub.ask_at).isoformat()  # type: ignore[arg-type]
        elif sub.market_data_type == 3 and sub.bid is not None and sub.ask is not None and sub.ask >= sub.bid:
            grade = QuoteGrade.DELAYED.value
            source = "ibkr_delayed"
            quote_t = sub.delayed_at.isoformat() if sub.delayed_at is not None else None
        elif sub.market_data_type in (2, 4) and sub.bid is not None and sub.ask is not None and sub.ask >= sub.bid:
            grade = QuoteGrade.INDICATIVE.value
            source = "ibkr_frozen"
            quote_t = None
        else:
            grade = QuoteGrade.UNAVAILABLE.value
            source = "ibkr_opra_unverified" if sub.market_data_type == 1 else "none"
            quote_t = None

        greeks_live = (
            live_ready
            and sub.greeks is not None
            and sub.greeks_at is not None
        )
        mg = sub.greeks if greeks_live else None
        greeks_dict = (
            {
                "delta": mg.delta,
                "gamma": mg.gamma,
                "theta": mg.theta,
                "vega": mg.vega,
            }
            if mg is not None
            else {}
        )
        return {
            "latestQuote": {
                "bp": sub.bid,
                "ap": sub.ask,
                "t": quote_t,
            },
            "greeks": greeks_dict,
            "impliedVolatility": mg.iv if mg is not None else None,
            "open_interest": sub.open_interest,
            "volume": sub.volume,
            "xsp_settlement_verified": settlement_verified,
            "xsp_settlement_reason": settlement_reason,
            "ibkr_meta": {
                "grade": grade,
                "source": source,
                "greeks_source": "ibkr_model" if mg is not None else None,
                "quote_clock_source": "ibkr_gateway",
                "market_data_type": sub.market_data_type if sub.market_data_type > 0 else None,
                "connection_epoch": sub.connection_epoch,
                "subscription_epoch": sub.subscription_epoch,
                "initial_cache_cleared": bool(live_ready),
                "exchange_observed_at": None,
                "bid_gateway_observed_at": sub.bid_at.isoformat() if live_ready and sub.bid_at else None,
                "ask_gateway_observed_at": sub.ask_at.isoformat() if live_ready and sub.ask_at else None,
                "underlying_gateway_observed_at": und_at.isoformat() if live_ready and und_at else None,
                "greeks_gateway_observed_at": sub.greeks_at.isoformat() if greeks_live and sub.greeks_at else None,
                "gamma": mg.gamma if mg is not None else None,
                "theta": mg.theta if mg is not None else None,
                "vega": mg.vega if mg is not None else None,
                "open_interest": sub.open_interest,
                "volume": sub.volume,
                "xsp_settlement_verified": settlement_verified,
                "xsp_settlement_reason": settlement_reason,
            },
        }

    async def get_option_snapshots(
        self, symbols: list[str], *, feed: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Fetch option quotes + model Greeks inside the 100-line / 50-msg/s budget."""
        del feed  # Alpaca-only parameter; IBKR enforces marketDataType=1 directly.
        unique = [s for s in dict.fromkeys(symbols) if s]
        if not unique:
            return {}

        epoch = self.current_connection_epoch()
        await self._ensure_live_market_data_type(epoch)

        # Ensure underlying live streams & settlement proofs for candidate, held, and pending legs.
        roots = list(dict.fromkeys(parse_occ(s).root for s in unique if self._safe_parse(s) is not None))
        und_spots: dict[str, NativeSpotQuote | None] = {}
        for root in roots:
            und_spots[root] = await self.spot_quote(root, require_realtime=False)

        settlement_by_occ: dict[str, tuple[bool, str]] = {}
        for sym in unique:
            parts = self._safe_parse(sym)
            if parts is None:
                continue
            if parts.root in INDEX_OPTIONS:
                settlement_by_occ[sym] = await self.verify_leg_settlement(sym)
            else:
                settlement_by_occ[sym] = (False, "equity_or_etf_physical")

        # Resolve conIds via shared ConIdCache (skipping invalid/unknown contracts gracefully).
        resolved_contracts: dict[str, Contract] = {}
        unresolved: list[str] = []
        for sym in unique:
            if self._safe_parse(sym) is None:
                continue
            cid = self.con_ids.get(sym)
            if cid is not None:
                c = option_contract(sym)
                c.conId = cid
                resolved_contracts[sym] = c
            else:
                unresolved.append(sym)
        if unresolved:
            wants = [option_contract(s) for s in unresolved]
            await self._pace_message(max(1, len(wants)))
            got = await self._bounded(self._ib.qualifyContractsAsync(*wants), "qualifyContracts")
            for sym, qc in zip(unresolved, got or (), strict=False):
                cid = int(getattr(qc, "conId", 0) or 0)
                if cid <= 0:
                    continue
                local = occ_from_local_symbol(getattr(qc, "localSymbol", ""))
                if local and local != sym:
                    continue
                self.con_ids.put(sym, cid)
                c = option_contract(sym)
                c.conId = cid
                resolved_contracts[sym] = c

        out: dict[str, dict[str, Any]] = {}
        ordered = [s for s in unique if s in resolved_contracts]
        if not ordered:
            return out

        async with self._batch_lock:
            available_lines = max(1, self.max_concurrent_lines - len(self._pinned_con_ids))
            for start in range(0, len(ordered), available_lines):
                chunk = ordered[start:start + available_lines]
                batch_subs: list[tuple[str, int, _SubRecord]] = []
                try:
                    for sym in chunk:
                        c = resolved_contracts[sym]
                        cid = int(c.conId)
                        already = self._subs.get(cid)
                        if already is None or already.connection_epoch != self.current_connection_epoch() or already.lost_subscription:
                            await self._pace_message(1)
                        sub = self._subscribe(c, symbol=sym, generic_ticks="100,101,106")
                        batch_subs.append((sym, cid, sub))

                    pending_events = [
                        sub.ready_event
                        for _, _, sub in batch_subs
                        if sub.ready_event is not None and not sub.ready_event.is_set()
                    ]
                    if pending_events and self.settle_timeout_s > 0.0:
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(
                                asyncio.gather(*(ev.wait() for ev in pending_events)),
                                timeout=self.settle_timeout_s,
                            )

                    for sym, _cid, sub in batch_subs:
                        parts = parse_occ(sym)
                        proved, reason = settlement_by_occ.get(sym, (False, "unverified"))
                        out[sym] = self._snapshot_from_sub(
                            sym,
                            sub,
                            und_spot=und_spots.get(parts.root),
                            settlement_verified=proved,
                            settlement_reason=reason,
                        )
                finally:
                    for _sym, cid, _sub in batch_subs:
                        self._cancel_subscription(cid)
        return out

    @staticmethod
    def _safe_parse(sym: str):
        try:
            return parse_occ(sym)
        except ContractError:
            return None

    # ------------------------------------------------------------------ historical bars & native vol
    async def _daily_completed_series(
        self,
        contract: Contract,
        *,
        what_to_show: str,
        prev_ny_session: date,
    ) -> list[tuple[date, float]]:
        epoch = self.current_connection_epoch()
        cid = int(getattr(contract, "conId", 0))
        cache_key = (epoch, cid, what_to_show, prev_ny_session)
        cached = self._hist_bar_cache.get(cache_key)
        if cached is not None:
            return cached

        weight = 2 if what_to_show == "BID_ASK" else 1
        pace_key = (cid, str(getattr(contract, "exchange", "")), what_to_show, "1 Y", "1 day", True)
        await self._hist_pacer.acquire(pace_key, weight=weight)
        await self._pace_message(1)
        # CRITICAL TWS API RULE: ADJUSTED_LAST requires endDateTime="" (else error 321).
        bars = await self._bounded(self._ib.reqHistoricalDataAsync(
            contract,
            endDateTime="",
            durationStr="1 Y",
            barSizeSetting="1 day",
            whatToShow=what_to_show,
            useRTH=True,
            formatDate=1,
            keepUpToDate=False,
        ), "reqHistoricalData")
        by_day: dict[date, float] = {}
        is_vol = what_to_show in {"OPTION_IMPLIED_VOLATILITY", "HISTORICAL_VOLATILITY"}
        for b in bars or ():
            d = _bar_ny_date(getattr(b, "date", None))
            if d is None or d > prev_ny_session:
                continue
            if self._session_on(d) is None:
                continue
            val = _clean_vol_decimal(getattr(b, "close", None)) if is_vol else _clean_positive(getattr(b, "close", None))
            if val is None:
                continue
            by_day[d] = val
        series = sorted(by_day.items(), key=lambda kv: kv[0])
        if series and series[-1][0] == prev_ny_session:
            self._hist_bar_cache[cache_key] = series
        return series

    def _contiguous_trailing_closes(
        self, series: list[tuple[date, float]], *, end_session: date, count: int,
    ) -> list[float] | None:
        if len(series) < count or series[-1][0] != end_session:
            return None
        tail = series[-count:]
        expected = end_session
        for d, _val in reversed(tail):
            if d != expected:
                return None
            prev = self._previous_session(expected)
            expected = prev.date if prev is not None else (expected - timedelta(days=1))
        return [val for _d, val in tail]

    async def vol_bundle(self, symbol: str, now: datetime | None = None) -> NativeVolBundle | None:
        """Build verified ``NativeVolBundle`` under ``ibkr_iv30_rv30_proxy_v1``."""
        sym = str(symbol or "").strip().upper()
        if not sym:
            return None
        ref_start = _as_utc(now or self._clock())
        spot = await self.spot_quote(sym, ref_start, require_realtime=True)
        if spot is None:
            return None
        epoch = self.current_connection_epoch()
        if spot.connection_epoch != epoch:
            return None
        und = self._underlying_con_ids.get((epoch, sym))
        sub = self._subs.get(spot.con_id)
        if und is None or sub is None or sub.connection_epoch != epoch:
            return None
        if not sub.initial_cache_cleared or sub.market_data_type != 1 or sub.iv30 is None or sub.iv30_at is None:
            return None

        ny_today = ref_start.astimezone(ET).date()
        prev_sess_obj = self._previous_session(ny_today)
        if prev_sess_obj is None:
            return None
        prev_ny_session = prev_sess_obj.date

        # IND (XSP) rejects ADJUSTED_LAST; cash indices have no split/dividend adjustments and use TRADES.
        price_what = "TRADES" if spot.sec_type == "IND" else "ADJUSTED_LAST"
        price_series, iv_series = await asyncio.gather(
            self._daily_completed_series(und, what_to_show=price_what, prev_ny_session=prev_ny_session),
            self._daily_completed_series(und, what_to_show="OPTION_IMPLIED_VOLATILITY", prev_ny_session=prev_ny_session),
        )
        if self.current_connection_epoch() != epoch:
            return None
        if not iv_series or iv_series[-1][0] != prev_ny_session:
            return None

        closes_22 = self._contiguous_trailing_closes(price_series, end_session=prev_ny_session, count=22)
        if closes_22 is None:
            return None
        rv_res = compute_rv30_proxy(closes_22)
        if rv_res is None:
            return None
        rv30_proxy, rv_return_count = rv_res

        pct_res = compute_iv_percentile_1y([v for _d, v in iv_series], sub.iv30)
        if pct_res is None:
            return None
        iv_pct_1y, iv_sample_count = pct_res

        ma20 = sum(closes_22[-20:]) / 20.0
        fetched_at = _as_utc(now or self._clock())
        oldest_live = min(spot.gateway_observed_at, sub.iv30_at)
        expires_at = oldest_live + timedelta(seconds=OPEN_QUOTE_TTL_S)
        if fetched_at >= expires_at or spot.gateway_observed_at > fetched_at or sub.iv30_at > fetched_at:
            return None

        return NativeVolBundle(
            symbol=sym,
            series_source_symbol=sym,
            sec_type=spot.sec_type,
            iv30=sub.iv30,
            rv30_proxy=rv30_proxy,
            iv_pct_1y=iv_pct_1y,
            iv_sample_count=iv_sample_count,
            rv_return_count=rv_return_count,
            iv_window_sessions=252,
            latest_completed_session=prev_ny_session,
            spot=spot,
            fetched_at=fetched_at,
            iv30_gateway_observed_at=sub.iv30_at,
            expires_at=expires_at,
            ma20=ma20,
            ibkr_hv30_crosscheck=sub.hv30,
            policy_version=NATIVE_VOL_POLICY_VERSION,
            source="ibkr_native",
        )

    async def vol_inputs(self, symbol: str, now: datetime | None = None) -> VolInputs | None:
        bundle = await self.vol_bundle(symbol, now)
        return bundle.to_vol_inputs() if bundle is not None else None

    async def desk_vol_hook(
        self, symbol: str, quotes: dict[str, Any], now: datetime | None = None,
    ) -> tuple[dict[str, Any], VolInputs | None]:
        """Compatible with ``DeskHooks.vol(symbol, quotes, now) -> (quotes, VolInputs | None)``."""
        return quotes, await self.vol_inputs(symbol, now)


def build_ibkr_options_data(*, config: Any = None, broker: Any = None, **kwargs: Any) -> IbkrOptionsData | None:
    ib = (
        kwargs.pop("ib", None)
        or getattr(broker, "ib", None)
        or getattr(broker, "_ib", None)
        or getattr(getattr(broker, "session", None), "ib", None)
    )
    if ib is None:
        return None
    calendar = kwargs.pop("calendar", None) or getattr(broker, "calendar", None)
    instance = IbkrOptionsData(ib, broker=broker, config=config, calendar=calendar, **kwargs)
    if broker is not None and getattr(broker, "options_data", None) is None:
        with contextlib.suppress(Exception):
            broker.options_data = instance
    return instance


__all__ = [
    "DEFAULT_MAX_CONCURRENT_LINES",
    "IbkrOptionsData",
    "build_ibkr_options_data",
    "compute_iv_percentile_1y",
    "compute_rv30_proxy",
]
