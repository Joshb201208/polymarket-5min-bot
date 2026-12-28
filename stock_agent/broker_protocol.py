"""The broker seam (notes/ibkr/INTERFACES.md): the protocol every broker adapter
implements and the capability facts callers may read instead of a broker name.

Imports nothing broker-specific. AlpacaClient and stock_agent.ibkr.IbkrClient both
satisfy `Broker`; the shared models stay in stock_agent.broker.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from stock_agent.broker import (Account, AccountConfig, BrokerOrder, BrokerPosition, CalendarDay, MarketClock,
                                    OrderRequest)


@dataclass(frozen=True)
class BrokerCapabilities:
    """What an adapter can do. `name` is for logs and reports only: never branch on it."""

    name: str
    combo_limit_sign: str = "debit_positive"  # + debit paid, - credit received
    native_combo_orders: bool = True
    stock_option_combos: bool = False
    what_if_margin: bool = False
    per_execution_fills: bool = False
    real_commissions: bool = False
    fractional_shares: bool = True
    option_quote_grades: tuple[str, ...] = ("indicative",)
    native_vol_history: bool = False
    account_config_writable: bool = True
    activities_history_days: int | None = None  # None: unbounded re-read of fills
    market_orders_for_options: bool = True
    min_commission_per_option_leg: Decimal | None = None
    # options open permission is proven per structure family through
    # broker.option_open_permission (IBKR); False = the desk keeps the Alpaca level check
    option_permission_probe: bool = False
    session_recovery: bool = False  # adapter reconnects itself and exposes connection_generation
    # broker-side GTC lifetime; protective stops are renewed before it (Alpaca: 90 days)
    gtc_life_days: int = 90
    # a long at/below its own resting stop that has not filled after the open window gets a
    # hard-stop exit (IBKR live safety). False = the stop alone handles it (Alpaca behaviour)
    gap_exit_on_unfilled_stop: bool = False
    # Stage 2 fast path (lead D1): entries are a native three-leg bracket and the exit is a
    # price-only modify of its profit-taker, while the adapter also reports stage2_enabled()
    native_bracket: bool = False


ALPACA_CAPABILITIES = BrokerCapabilities(name="alpaca")


@dataclass(frozen=True)
class WhatIfResult:
    """A broker's margin/commission preview of an unsent order. Shadow and veto only:
    the desk's certified max loss and R3 limits stay authoritative (I5)."""

    init_margin_change: Decimal | None
    maint_margin_change: Decimal | None
    equity_with_loan_change: Decimal | None
    commission: Decimal | None
    min_commission: Decimal | None
    max_commission: Decimal | None
    warning: str | None
    at: datetime
    currency: str = "USD"
    init_margin_after: Decimal | None = None
    maint_margin_after: Decimal | None = None
    equity_with_loan_after: Decimal | None = None


@runtime_checkable
class Broker(Protocol):
    capabilities: BrokerCapabilities

    @property
    def is_paper(self) -> bool: ...
    async def close(self) -> None: ...

    async def get_account(self) -> Account: ...
    async def get_account_config(self) -> AccountConfig: ...
    async def set_account_config(self, **fields: Any) -> AccountConfig: ...

    async def get_positions(self) -> list[BrokerPosition]: ...
    async def get_position(self, symbol: str) -> BrokerPosition | None: ...
    async def free_shares(self, symbol: str) -> int: ...

    async def list_orders(self, status: Any = "open", *, symbols: list[str] | None = None,
                          after: datetime | None = None, nested: bool = True, limit: int = 500,
                          max_pages: int = 20) -> list[BrokerOrder]: ...
    async def get_order(self, order_id: str) -> BrokerOrder: ...
    async def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder | None: ...
    async def submit_order(self, req: OrderRequest, *, skip_guard: bool = False) -> BrokerOrder: ...
    async def submit_raw_order(self, body: dict[str, Any]) -> BrokerOrder: ...
    async def cancel_order(self, order_id: str) -> None: ...
    async def replace_order(self, order_id: str, **fields: Any) -> BrokerOrder: ...
    async def wait_terminal(self, order_id: str, *, timeout_s: float, poll_s: float = 2.0) -> BrokerOrder: ...

    async def get_clock(self) -> MarketClock: ...
    async def get_calendar(self, start: date, end: date) -> list[CalendarDay]: ...

    async def get_activities(self, activity_types: Any = ("FILL",), *, after: datetime | None = None,
                             page_size: int = 100, max_pages: int = 20,
                             order_id: str | None = None) -> list[dict]: ...

    async def get_option_contracts(self, underlying: str, **kw: Any) -> list[dict]: ...
    async def get_option_snapshots(self, symbols: list[str], *, feed: str | None = None) -> dict[str, dict]: ...
    async def exercise(self, symbol: str) -> None: ...
    async def do_not_exercise(self, symbol: str) -> None: ...
