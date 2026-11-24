"""GatewayPort: the narrow async surface IbkrClient needs from IB Gateway
(INTERFACES.md §6). Plain dataclasses mirror the TWS objects so business logic
never touches ib_async; ib_async_port.py adapts ib_async, tests use FakeGateway.

TWS references: Contract/ComboLeg https://www.interactivebrokers.com/docs/tws-api/contracts/combos-spreads ,
Order https://www.interactivebrokers.com/docs/tws-api/ref/order ,
Execution/CommissionReport https://www.interactivebrokers.com/docs/tws-api/doc/order-management/execution-details
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol


@dataclass(frozen=True)
class IbAccountValue:
    """One accountSummary row. `at` is when the port received the end-of-summary marker
    for a fresh request (never a re-read of a cached value); aware UTC."""

    account: str
    tag: str
    value: str
    currency: str
    at: datetime
    model_code: str = ""


@dataclass
class IbComboLeg:
    con_id: int
    ratio: int
    action: str  # BUY | SELL
    exchange: str = "SMART"


@dataclass
class IbContract:
    sec_type: str  # STK | OPT | BAG
    symbol: str
    con_id: int = 0
    exchange: str = "SMART"
    currency: str = "USD"
    last_trade_date: str = ""  # YYYYMMDD (OPT)
    strike: float = 0.0
    right: str = ""  # C | P
    multiplier: str = ""
    local_symbol: str = ""
    trading_class: str = ""
    primary_exchange: str = ""
    combo_legs: list[IbComboLeg] = field(default_factory=list)


@dataclass
class IbOrder:
    action: str  # BUY | SELL
    total_quantity: float
    order_type: str  # LMT | MKT
    lmt_price: float | None = None
    tif: str = "DAY"
    order_ref: str = ""  # our client_order_id
    order_id: int = 0
    perm_id: int = 0
    client_id: int = 0
    outside_rth: bool = False
    what_if: bool = False
    transmit: bool = True
    account: str = ""


@dataclass
class IbOrderStatus:
    status: str  # PendingSubmit | PreSubmitted | Submitted | Filled | Cancelled | ApiCancelled | Inactive | ...
    filled: float = 0.0
    remaining: float = 0.0
    avg_fill_price: float = 0.0
    perm_id: int = 0
    why_held: str = ""


@dataclass
class IbExecution:
    exec_id: str
    perm_id: int
    order_id: int
    order_ref: str
    con_id: int
    symbol: str
    sec_type: str
    local_symbol: str
    side: str  # BOT | SLD
    shares: float
    price: float
    cum_qty: float
    avg_price: float
    time: datetime
    account: str = ""


@dataclass
class IbCommission:
    exec_id: str
    commission: float
    currency: str = "USD"
    realized_pnl: float | None = None


@dataclass
class IbTrade:
    contract: IbContract
    order: IbOrder
    status: IbOrderStatus
    fills: list[tuple[IbExecution, IbCommission | None]] = field(default_factory=list)
    log: list[dict[str, Any]] = field(default_factory=list)  # {time, status, message, error_code}


@dataclass(frozen=True)
class IbPosition:
    account: str
    contract: IbContract
    position: float  # signed
    avg_cost: float  # per share for STK; per contract (x multiplier) for OPT


@dataclass(frozen=True)
class IbContractDetails:
    contract: IbContract
    trading_hours: str = ""
    liquid_hours: str = ""
    time_zone_id: str = ""
    min_tick: float = 0.01
    under_con_id: int = 0


@dataclass
class IbTicker:
    contract: IbContract
    bid: float | None = None
    ask: float | None = None
    last: float | None = None
    bid_size: float | None = None
    ask_size: float | None = None
    market_data_type: int = 0  # 1 live, 2 frozen, 3 delayed, 4 delayed-frozen
    model_greeks: dict[str, float | None] | None = None  # impliedVol, delta, gamma, vega, theta, undPrice
    implied_vol_30: float | None = None  # generic tick 106 (tick 24)
    hist_vol_30: float | None = None  # generic tick 104 (tick 23)
    at: datetime | None = None


class GatewayPort(Protocol):
    async def connect(self, host: str, port: int, client_id: int, *, timeout: float) -> None: ...
    def is_connected(self) -> bool: ...
    async def disconnect(self) -> None: ...
    def managed_accounts(self) -> list[str]: ...
    async def account_values(self, account: str) -> list[IbAccountValue]: ...
    async def positions(self, account: str) -> list[IbPosition]: ...
    async def qualify(self, contracts: list[IbContract]) -> list[IbContract]: ...
    async def contract_details(self, contract: IbContract) -> list[IbContractDetails]: ...
    async def option_params(self, symbol: str, underlying_con_id: int) -> list[dict[str, Any]]: ...
    async def place_order(self, contract: IbContract, order: IbOrder) -> IbTrade: ...
    async def cancel_order(self, order_id: int) -> None: ...
    async def open_trades(self) -> list[IbTrade]: ...
    async def completed_trades(self) -> list[IbTrade]: ...
    async def executions(self, since: datetime | None) -> list[tuple[IbExecution, IbCommission | None]]: ...
    async def what_if(self, contract: IbContract, order: IbOrder) -> dict[str, Any]: ...
    async def exercise(self, contract: IbContract, action: int, qty: int, account: str, override: int) -> None: ...
    async def tickers(self, contracts: list[IbContract], *, generic_ticks: str = "",
                      snapshot: bool = True) -> list[IbTicker]: ...
    async def historical_bars(self, contract: IbContract, *, what: str, duration: str,
                              bar: str) -> list[dict[str, Any]]: ...
    def set_market_data_type(self, t: int) -> None: ...
    def events(self) -> AsyncIterator[dict[str, Any]]: ...
