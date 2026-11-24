"""Bounded read-only Unusual Whales positioning data; never order authority."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import deque
from collections.abc import Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from threading import Lock
from zoneinfo import ZoneInfo

import httpx

BASE = "https://api.unusualwhales.com"
_NY = ZoneInfo("America/New_York")
_MAX_BYTES = 2 * 1024 * 1024
_DEADLINE_S = 6
_TICKER = re.compile(r"[A-Z][A-Z0-9.-]{0,9}", re.ASCII)
_OCC = re.compile(r"[A-Z0-9.]{1,10}[0-9]{6}[CP][0-9]{8}", re.ASCII)
_SLOT = Lock()


@asynccontextmanager
async def _process_slot():
    # Non-blocking lock acquisition keeps the cap across clients and event loops.
    while not _SLOT.acquire(blocking=False):
        await asyncio.sleep(.01)
    try:
        yield
    finally:
        _SLOT.release()


class QuotaClass(StrEnum):
    UNKNOWN = "unknown"
    STARTER_LIKE = "starter_quota_inferred"
    CAPPED = "capped"
    NO_QUOTA_HEADER = "no_quota_header"


_SESSION_LIMIT = {
    QuotaClass.UNKNOWN: 120,
    QuotaClass.STARTER_LIKE: 160,
    QuotaClass.CAPPED: 200,
    QuotaClass.NO_QUOTA_HEADER: 350,
}


class UWError(RuntimeError):
    """Only client-defined diagnostic categories; no payload, auth or URL."""


@dataclass(frozen=True)
class UWHealth:
    status: str
    quota_class: QuotaClass
    quota_limit: int | None
    quota_used: int | None
    max_requests_per_session: int
    blocked_endpoints: tuple[str, ...]


@dataclass(frozen=True)
class FlowAlert:
    event_id: str
    symbol: str
    observed_at: datetime
    premium: Decimal
    ask_premium: Decimal | None
    bid_premium: Decimal | None
    multi_leg: bool | None
    occ: str | None = None
    opening_proxy: bool | None = None


@dataclass(frozen=True)
class PremiumTick:
    """Ticker ticks are incremental; Market Tide semantics are unconfirmed."""

    symbol: str | None
    observed_at: datetime
    net_call: Decimal
    net_put: Decimal
    incremental: bool | None = None


@dataclass(frozen=True)
class GreekExposure:
    """Vendor's estimated positioning, not contract/trade Greeks or a timed quote."""

    symbol: str
    session: date
    call_gamma: Decimal
    put_gamma: Decimal
    call_delta: Decimal | None
    put_delta: Decimal | None
    call_vanna: Decimal | None
    put_vanna: Decimal | None
    call_charm: Decimal | None
    put_charm: Decimal | None


@dataclass(frozen=True)
class DarkPrint:
    event_id: str
    symbol: str
    executed_at: datetime
    reported_at: datetime | None
    price: Decimal
    premium: Decimal
    size: int


def _symbol(value: object) -> str:
    if not isinstance(value, str) or not _TICKER.fullmatch(value):
        raise ValueError("invalid ticker")
    return value


def _at(value: object) -> datetime:
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("invalid timestamp")
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("missing timezone")
    return stamp.astimezone(UTC)


def _date(value: object) -> date:
    if not isinstance(value, str):
        raise ValueError("missing date")
    return date.fromisoformat(value) if len(value) == 10 else _at(value).date()


def _number(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)) or len(str(value)) > 40:
        raise ValueError("invalid number")
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("invalid number") from None
    if not result.is_finite() or abs(result) > 10**16 or result and result.adjusted() < -16:
        raise ValueError("invalid number")
    return result


def _optional(value: object) -> Decimal | None:
    return None if value is None else _number(value)


def _integer(value: object) -> int:
    result = _number(value)
    if result < 0 or result != result.to_integral_value():
        raise ValueError("invalid count")
    return int(result)


def _identifier(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":"), default=str).encode()).hexdigest()[:32]


def _flow(row: dict) -> FlowAlert:
    symbol = _symbol(row.get("ticker"))
    observed = _at(row.get("created_at"))
    premium = _number(row.get("total_premium"))
    ask = _optional(row.get("total_ask_side_prem"))
    bid = _optional(row.get("total_bid_side_prem"))
    if premium <= 0 or any(n < 0 or n > premium for n in (ask, bid) if n is not None):
        raise ValueError("invalid premium")
    if ask is not None and bid is not None and ask + bid > premium + Decimal(".01"):
        raise ValueError("invalid premium sum")
    chain = row.get("option_chain")
    occ = (chain if isinstance(chain, str) and _OCC.fullmatch(chain)
           and chain[:-15].replace(".", "") == symbol.replace(".", "").replace("-", "") else None)
    multi = row.get("has_multileg")
    if type(multi) is not bool:
        multi = None
    # Provider alert names and optional IDs do not define independent economic events.
    opening = row.get("all_opening_trades")
    key = _identifier(symbol, observed, occ, premium.normalize(),
                      ask.normalize() if ask is not None else None, bid.normalize() if bid is not None else None)
    return FlowAlert(key, symbol, observed, premium, ask, bid, multi, occ,
                     opening if type(opening) is bool else None)


def _premium(row: dict, *, symbol: str | None, clock_field: str) -> PremiumTick:
    return PremiumTick(symbol, _at(row.get(clock_field)), _number(row.get("net_call_premium")),
                       _number(row.get("net_put_premium")), True if symbol is not None else None)


def _exposure(row: dict, symbol: str) -> GreekExposure:
    return GreekExposure(
        symbol, _date(row.get("date")), _number(row.get("call_gamma")), _number(row.get("put_gamma")),
        *(_optional(row.get(k)) for k in ("call_delta", "put_delta", "call_vanna", "put_vanna",
                                         "call_charm", "put_charm")),
    )


def _dark(row: dict, symbol: str) -> DarkPrint | None:
    if row.get("canceled") is True:
        return None
    if _symbol(row.get("ticker")) != symbol:
        raise ValueError("ticker mismatch")
    executed = _at(row.get("executed_at"))
    reported = _at(row["trf_executed_at"]) if row.get("trf_executed_at") is not None else None
    price, premium, size = _number(row.get("price")), _number(row.get("premium")), _integer(row.get("size"))
    if min(price, premium, size) <= 0 or (reported is not None and reported < executed):
        raise ValueError("invalid print")
    tracking = _integer(row["tracking_id"]) if row.get("tracking_id") is not None else None
    key = _identifier(symbol, tracking, executed, price.normalize(), premium.normalize(), size)
    return DarkPrint(key, symbol, executed, reported, price, premium, size)


class UnusualWhalesClient:
    """An explicit desk adapter: no requests on construction or while disabled."""

    def __init__(
        self, *, api_key: str = "", enabled: bool = False, http: httpx.AsyncClient | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        self._key = api_key.strip()
        self._enabled = enabled is True
        self._http = http
        self._owns_http = http is None
        self._clock = clock or (lambda: datetime.now(UTC))
        self._cap = QuotaClass.UNKNOWN
        self._limit: int | None = None
        self._used: int | None = None
        self._status = "unknown" if self._enabled and self._key else ("missing_key" if self._enabled else "disabled")
        self._probe_done = False
        self._probe_lock = asyncio.Lock()
        self._blocked: set[str] = set()
        self._budget_day: date | None = None
        self._sent_today = 0
        self._recent: deque[datetime] = deque()
        self._pause: tuple[str, datetime] | None = None
        self._failures = 0

    @classmethod
    def from_config(cls, config, **kwargs) -> UnusualWhalesClient:
        enabled = (getattr(config, "OPTIONS_DESK_ENABLED", False) is True
                   and getattr(config, "UNUSUAL_WHALES_ENABLED", False) is True)
        return cls(api_key=getattr(config, "UNUSUAL_WHALES_API_KEY", ""),
                   enabled=enabled, **kwargs)

    async def close(self) -> None:
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    def health(self) -> UWHealth:
        status = self._status
        if self._pause and self._clock() < self._pause[1]:
            status = self._pause[0]
        return UWHealth(status, self._cap, self._limit, self._used, _SESSION_LIMIT[self._cap],
                        tuple(sorted(self._blocked)))

    async def probe(self) -> UWHealth:
        """Latch quota class via one read-only flow probe, not an account lookup."""
        async with self._probe_lock:
            if not self._probe_done:
                try:
                    await self._rows("flow", "/api/option-trades/flow-alerts", {"limit": 1})
                except UWError as error:
                    self._probe_done = str(error) in {"disabled", "missing_key", "unauthorized", "plan_blocked"}
                else:
                    self._probe_done = True
            return self.health()

    async def flow_alerts(self, symbols: Iterable[str], *, since: datetime, limit: int = 100) -> tuple[FlowAlert, ...]:
        symbols = tuple(dict.fromkeys(_symbol(s) for s in symbols))
        if not 1 <= len(symbols) <= 96 or not 1 <= limit <= 200 or since.utcoffset() is None:
            raise ValueError("invalid flow request")
        rows = await self._rows("flow", "/api/option-trades/flow-alerts",
                                {"limit": limit, "ticker_symbol": ",".join(symbols),
                                 "newer_than": since.astimezone(UTC).isoformat()})
        records = self._parsed(rows, _flow)
        now = self._clock()
        return self._dedupe((r for r in records if r.symbol in symbols and since <= r.observed_at <= now),
                            lambda r: r.event_id, lambda r: r.observed_at)

    async def net_premium(self, symbol: str, session: date) -> tuple[PremiumTick, ...]:
        symbol = _symbol(symbol)
        rows = await self._rows("net_premium", f"/api/stock/{symbol}/net-prem-ticks", {"date": session.isoformat()})
        return self._ticks(rows, symbol, "tape_time", session)

    async def market_tide(self, session: date) -> tuple[PremiumTick, ...]:
        rows = await self._rows("market_tide", "/api/market/market-tide",
                                {"date": session.isoformat(), "interval_5m": "true"})
        return self._ticks(rows, None, "timestamp", session)

    async def greek_exposure(self, symbol: str, session: date) -> tuple[GreekExposure, ...]:
        symbol = _symbol(symbol)
        rows = await self._rows("greek_exposure", f"/api/stock/{symbol}/greek-exposure",
                                {"date": session.isoformat(), "timeframe": "1W"})
        return self._dedupe((r for r in self._parsed(rows, lambda row: _exposure(row, symbol))
                             if r.session <= session), lambda r: r.session, lambda r: r.session)

    async def dark_pool(self, symbol: str, session: date) -> tuple[DarkPrint, ...]:
        symbol = _symbol(symbol)
        rows = await self._rows("dark_pool", f"/api/darkpool/{symbol}",
                                {"date": session.isoformat(), "limit": 100, "cancellation_status": "hide_cancelled"})
        now = self._clock()
        return self._dedupe((r for r in self._parsed(rows, lambda row: _dark(row, symbol))
                             if r.executed_at.astimezone(_NY).date() == session
                             and (r.reported_at or r.executed_at) <= now),
                            lambda r: r.event_id, lambda r: r.reported_at or r.executed_at)

    def _ticks(self, rows, symbol, field, session):
        now = self._clock()
        return self._dedupe((r for r in self._parsed(rows, lambda row: _premium(row, symbol=symbol, clock_field=field))
                             if r.observed_at.astimezone(_NY).date() == session and r.observed_at <= now),
                            lambda r: r.observed_at, lambda r: r.observed_at)

    @staticmethod
    def _dedupe(rows, id_key, time_key):
        return tuple(sorted({id_key(row): row for row in rows}.values(), key=time_key))

    def _parsed[T](self, rows: list[dict], convert: Callable[[dict], T | None]) -> tuple[T, ...]:
        result = []
        valid = 0
        for row in rows:
            try:
                record = convert(row)
            except (ValueError, OverflowError, InvalidOperation):
                continue
            valid += 1
            if record is not None:
                result.append(record)
        if rows and not valid:
            self._status = "malformed"
            raise UWError("malformed")
        return tuple(result)

    def _check(self, endpoint: str) -> None:
        if not self._enabled:
            raise UWError("disabled")
        if not self._key:
            raise UWError("missing_key")
        if self._status == "unauthorized":
            raise UWError("unauthorized")
        if endpoint in self._blocked:
            raise UWError("plan_blocked")
        if self._pause:
            if self._clock() < self._pause[1]:
                raise UWError(self._pause[0])
            self._pause = None

    def _charge_local(self, now: datetime) -> None:
        today = now.astimezone(_NY).date()
        if today != self._budget_day:
            self._budget_day, self._sent_today = today, 0
        while self._recent and now - self._recent[0] >= timedelta(minutes=1):
            self._recent.popleft()
        if len(self._recent) >= 6 or self._sent_today >= _SESSION_LIMIT[self._cap]:
            raise UWError("local_budget")
        self._sent_today += 1
        self._recent.append(now)

    def _quota_headers(self, headers: httpx.Headers, now: datetime) -> None:
        a = headers.get("x-uw-token-req-limit")
        b = headers.get("x-uw-daily-req-count")
        if a is None and b is None:
            if self._cap is QuotaClass.UNKNOWN:
                self._cap = QuotaClass.NO_QUOTA_HEADER
            return
        try:
            limit, used = _integer(a), _integer(b)
        except ValueError:
            return
        if not limit:
            return
        self._cap = QuotaClass.STARTER_LIKE if limit in (25_000, 50_000) else QuotaClass.CAPPED
        self._limit, self._used = limit, used
        if used * 100 >= limit * 85:
            self._pause = ("provider_quota", self._quota_recheck(now))

    def _quota_recheck(self, now: datetime) -> datetime:
        if self._cap is QuotaClass.STARTER_LIKE:
            # Billing-day anchor is not published for a token. Re-probe at most daily.
            return now + timedelta(days=1)
        eastern = now.astimezone(_NY)
        reset = datetime.combine(eastern.date(), time(20, 5), _NY)
        if reset <= eastern:
            reset = datetime.combine(eastern.date() + timedelta(days=1), time(20, 5), _NY)
        return reset

    async def _rows(self, endpoint: str, path: str, params: dict) -> list[dict]:
        self._check(endpoint)
        try:
            async with asyncio.timeout(_DEADLINE_S), _process_slot():
                self._check(endpoint)
                now = self._clock()
                self._charge_local(now)
                if self._http is None:
                    self._http = httpx.AsyncClient(trust_env=False)
                async with self._http.stream(
                    "GET", BASE + path, params=params, follow_redirects=False, auth=None,
                    headers={"Authorization": f"Bearer {self._key}", "Accept": "application/json",
                             "Accept-Encoding": "identity", "User-Agent": "stock-agent/1.0"},
                    timeout=_DEADLINE_S,
                ) as response:
                    payload = await self._decode(endpoint, response, self._clock())
        except (httpx.HTTPError, TimeoutError, UnicodeError):
            self._transient("transport", self._clock())
            raise UWError("transport") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list) or len(payload["data"]) > 1500:
            self._status = "malformed"
            raise UWError("malformed")
        if not all(isinstance(row, dict) for row in payload["data"]):
            self._status = "malformed"
            raise UWError("malformed")
        self._status, self._failures = "ready", 0
        return payload["data"]

    def _transient(self, code: str, now: datetime) -> None:
        self._status = code
        self._failures += 1
        if self._failures >= 3:
            self._pause = (code, now + timedelta(minutes=1))

    async def _decode(self, endpoint: str, response: httpx.Response, now: datetime) -> object:
        status = response.status_code
        if status in (401, 402):
            self._status = "unauthorized"
            raise UWError("unauthorized")
        if status == 403:
            self._blocked.add(endpoint)
            raise UWError("plan_blocked")
        if 300 <= status < 400:
            self._pause = ("redirect_denied", now + timedelta(minutes=1))
            raise UWError("redirect_denied")
        if status == 429:
            self._quota_headers(response.headers, now)
            payload = await self._json(response)
            reason = payload.get("code") if isinstance(payload, dict) else None
            if reason == "daily_request_limit_hit":
                self._pause = ("provider_quota", self._quota_recheck(now))
            elif not self._pause or self._pause[0] != "provider_quota":
                value = response.headers.get("Retry-After", "")
                delay = min(300, max(5, int(value))) if value.isascii() and value.isdecimal() and len(value) <= 5 else 15
                self._pause = ("provider_busy", now + timedelta(seconds=delay))
            raise UWError(self._pause[0])
        if status >= 500:
            self._transient("upstream", now)
            raise UWError("upstream")
        if status != 200:
            raise UWError("request_rejected")
        self._quota_headers(response.headers, now)
        return await self._json(response)

    async def _json(self, response: httpx.Response) -> object:
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            self._status = "malformed"
            raise UWError("malformed")
        raw = bytearray()
        if response.is_stream_consumed:
            if len(response.content) > _MAX_BYTES:
                raise UWError("oversized")
            raw.extend(response.content)
        else:
            async for chunk in response.aiter_raw(chunk_size=16384):
                if len(raw) + len(chunk) > _MAX_BYTES:
                    raise UWError("oversized")
                raw.extend(chunk)
        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            self._status = "malformed"
            raise UWError("malformed") from None
