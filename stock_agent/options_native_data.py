"""Broker-neutral options market-data & volatility contracts (Rulings I3, I6, I20, I24).

Importing this module never imports ``stock_agent.ibkr`` or ``ib_async``. When
``broker.capabilities.native_vol_history`` is false (``BROKER=alpaca``, the
default), ``make_options_data`` returns ``None`` without loading any IBKR code.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol, runtime_checkable

from stock_agent.options_select import VolInputs

NATIVE_VOL_POLICY_VERSION = "ibkr_iv30_rv30_proxy_v1"


@dataclass(frozen=True)
class NativeSpotQuote:
    """Epoch-bound underlying spot observation from the broker gateway."""

    symbol: str
    sec_type: str  # "STK" | "IND"
    exchange: str  # "SMART" | "CBOE"
    con_id: int
    price: float
    gateway_observed_at: datetime
    grade: str  # "realtime" | "delayed" | "indicative" | "unavailable"
    market_data_type: int
    connection_epoch: int
    subscription_epoch: int
    quote_clock_source: str = "ibkr_gateway"
    initial_cache_cleared: bool = False
    bid: float | None = None
    ask: float | None = None
    last: float | None = None
    bid_gateway_observed_at: datetime | None = None
    ask_gateway_observed_at: datetime | None = None

    @property
    def at(self) -> datetime | None:
        if self.grade == "realtime" and self.market_data_type == 1 and self.initial_cache_cleared:
            return self.gateway_observed_at
        return None

    @property
    def as_of(self) -> datetime | None:
        return self.at


@dataclass(frozen=True)
class NativeVolBundle:
    """IBKR-native volatility inputs under ``ibkr_iv30_rv30_proxy_v1``.

    ``rv30_proxy`` is annualized realized volatility from 21 completed NY
    regular-session log returns (``ADJUSTED_LAST`` for ``STK``/ETFs, ``TRADES``
    for ``IND`` ``XSP``) — never fabricated as an ORATS forward forecast or an
    ex-earnings surface.
    """

    symbol: str
    series_source_symbol: str
    sec_type: str  # "STK" | "IND"
    iv30: float
    rv30_proxy: float
    iv_pct_1y: float
    iv_sample_count: int
    rv_return_count: int
    iv_window_sessions: int
    latest_completed_session: date
    spot: NativeSpotQuote
    fetched_at: datetime
    iv30_gateway_observed_at: datetime
    expires_at: datetime
    ma20: float | None = None
    ibkr_hv30_crosscheck: float | None = None
    policy_version: str = NATIVE_VOL_POLICY_VERSION
    source: str = "ibkr_native"

    def to_vol_inputs(self) -> VolInputs:
        return VolInputs(
            asof=self.fetched_at,
            iv30=self.iv30,
            iv_pct_1y=self.iv_pct_1y,
            hv20=self.rv30_proxy,
            fcst_atm_iv=None,
            ex_ern_iv20=None,
            ex_ern_iv60=None,
            implied_earn_move=None,
            hist_earn_move=None,
        )


@runtime_checkable
class NativeOptionsData(Protocol):
    async def get_option_contracts(self, underlying: str, **filters: Any) -> list[dict[str, Any]]: ...
    async def get_option_snapshots(
        self, symbols: list[str], *, feed: str | None = None,
    ) -> dict[str, dict[str, Any]]: ...
    async def spot_quote(
        self, symbol: str, now: datetime | None = None, *, require_realtime: bool = True,
    ) -> NativeSpotQuote | None: ...
    async def vol_bundle(self, symbol: str, now: datetime | None = None) -> NativeVolBundle | None: ...
    async def vol_inputs(self, symbol: str, now: datetime | None = None) -> VolInputs | None: ...
    def confirmed_option_quote_grade(self, now: datetime | None = None) -> str: ...


def make_options_data(config: Any, broker: Any, **kwargs: Any) -> NativeOptionsData | None:
    """Lazy factory: returns ``None`` unless the active broker has native vol/options data."""
    caps = getattr(broker, "capabilities", None)
    if not bool(getattr(caps, "native_vol_history", False)):
        return None
    existing = getattr(broker, "options_data", None) or getattr(getattr(broker, "options", None), "data", None)
    if existing is not None:
        binder = getattr(existing, "bind_runtime", None)
        if callable(binder):
            binder(
                clock=kwargs.get("clock"),
                calendar=kwargs.get("calendar"),
                con_ids=getattr(getattr(broker, "options", None), "cache", None),
            )
        return existing
    from stock_agent.ibkr.options_data import build_ibkr_options_data

    return build_ibkr_options_data(config=config, broker=broker, **kwargs)


__all__ = [
    "NATIVE_VOL_POLICY_VERSION",
    "NativeOptionsData",
    "NativeSpotQuote",
    "NativeVolBundle",
    "make_options_data",
]
