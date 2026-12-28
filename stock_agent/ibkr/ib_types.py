"""TWS object types used by the IBKR adapter: the real ib_async classes when installed,
otherwise field-compatible mirrors (ib_async 2.x attribute names) so the adapter and
FakeIbkr run without the dependency. Imported only under BROKER=ibkr.

Field names follow the TWS API: https://www.interactivebrokers.com/docs/tws-api/ref/order ,
https://www.interactivebrokers.com/docs/tws-api/contracts/combos-spreads ,
https://www.interactivebrokers.com/docs/tws-api/protobuf/combo-leg
"""

from __future__ import annotations

from dataclasses import dataclass, field

try:  # pragma: no cover - exercised only where ib_async is installed
    from ib_async import ComboLeg, Contract, Order, TagValue  # type: ignore[import-not-found]

    REAL_IB_ASYNC = True
except ImportError:
    REAL_IB_ASYNC = False

    @dataclass
    class TagValue:  # type: ignore[no-redef]
        tag: str = ""
        value: str = ""

    @dataclass
    class ComboLeg:  # type: ignore[no-redef]
        conId: int = 0
        ratio: int = 0
        action: str = ""  # BUY | SELL
        exchange: str = ""
        openClose: int = 0
        shortSaleSlot: int = 0
        designatedLocation: str = ""
        exemptCode: int = -1

    @dataclass
    class Contract:  # type: ignore[no-redef]
        secType: str = ""
        conId: int = 0
        symbol: str = ""
        lastTradeDateOrContractMonth: str = ""
        strike: float = 0.0
        right: str = ""
        multiplier: str = ""
        exchange: str = ""
        primaryExchange: str = ""
        currency: str = ""
        localSymbol: str = ""
        tradingClass: str = ""
        comboLegsDescrip: str = ""
        comboLegs: list = field(default_factory=list)

    @dataclass
    class Order:  # type: ignore[no-redef]
        orderId: int = 0
        clientId: int = 0
        permId: int = 0
        action: str = ""
        totalQuantity: float = 0.0
        orderType: str = ""
        lmtPrice: float | None = None
        auxPrice: float | None = None
        tif: str = ""
        outsideRth: bool = False
        orderRef: str = ""
        account: str = ""
        transmit: bool = True
        parentId: int = 0
        allOrNone: bool = False
        ocaGroup: str = ""
        ocaType: int = 0
        whatIf: bool = False
        smartComboRoutingParams: list = field(default_factory=list)
        orderComboLegs: list = field(default_factory=list)
        filledQuantity: float = 1.7976931348623157e308   # completedOrder's cumulative (UNSET = none)


# Result objects (orders, executions, account, market data). Field names follow
# ib_async 2.1.0: https://ib-api-reloaded.github.io/ib_async/api.html
UNSET_DOUBLE = 1.7976931348623157e308  # TWS "unset" double (e.g. CommissionReport.commission)
UNSET_INTEGER = 2**31 - 1

try:  # pragma: no cover - exercised only where ib_async is installed
    from ib_async import (  # type: ignore[import-not-found]
        AccountValue,
        BarData,
        CommissionReport,
        ContractDetails,
        Execution,
        ExecutionFilter,
        Fill,
        OptionChain,
        OptionComputation,
        OrderState,
        OrderStatus,
        PortfolioItem,
        Position,
        Ticker,
        Trade,
        TradeLogEntry,
    )
except ImportError:
    from datetime import datetime

    _NAN = float("nan")

    @dataclass
    class OrderStatus:  # type: ignore[no-redef]
        orderId: int = 0
        status: str = ""
        filled: float = 0.0
        remaining: float = 0.0
        avgFillPrice: float = 0.0
        permId: int = 0
        parentId: int = 0
        lastFillPrice: float = 0.0
        clientId: int = 0
        whyHeld: str = ""
        mktCapPrice: float = 0.0

    @dataclass
    class Execution:  # type: ignore[no-redef]
        execId: str = ""
        time: datetime | None = None
        acctNumber: str = ""
        exchange: str = ""
        side: str = ""  # BOT | SLD
        shares: float = 0.0
        price: float = 0.0
        permId: int = 0
        clientId: int = 0
        orderId: int = 0
        liquidation: int = 0
        cumQty: float = 0.0
        avgPrice: float = 0.0
        orderRef: str = ""
        evRule: str = ""
        evMultiplier: float = 0.0
        modelCode: str = ""
        lastLiquidity: int = 0
        pendingPriceRevision: bool = False

    @dataclass
    class CommissionReport:  # type: ignore[no-redef]
        execId: str = ""
        commission: float = 0.0
        currency: str = ""
        realizedPNL: float = 0.0
        yield_: float = 0.0
        yieldRedemptionDate: int = 0

    @dataclass
    class Fill:  # type: ignore[no-redef]
        contract: Contract
        execution: Execution
        commissionReport: CommissionReport
        time: datetime

    @dataclass
    class TradeLogEntry:  # type: ignore[no-redef]
        time: datetime
        status: str = ""
        message: str = ""
        errorCode: int = 0

    @dataclass
    class Trade:  # type: ignore[no-redef]
        contract: Contract = field(default_factory=Contract)
        order: Order = field(default_factory=Order)
        orderStatus: OrderStatus = field(default_factory=OrderStatus)
        fills: list = field(default_factory=list)
        log: list = field(default_factory=list)
        advancedError: str = ""

        def isActive(self) -> bool:
            return self.orderStatus.status in ACTIVE_STATES

        def isDone(self) -> bool:
            return self.orderStatus.status in DONE_STATES

        def filled(self) -> float:
            return self.orderStatus.filled

        def remaining(self) -> float:
            return self.orderStatus.remaining

    @dataclass
    class OrderState:  # type: ignore[no-redef]
        status: str = ""
        initMarginBefore: str = ""
        maintMarginBefore: str = ""
        equityWithLoanBefore: str = ""
        initMarginChange: str = ""
        maintMarginChange: str = ""
        equityWithLoanChange: str = ""
        initMarginAfter: str = ""
        maintMarginAfter: str = ""
        equityWithLoanAfter: str = ""
        commission: float = UNSET_DOUBLE
        minCommission: float = UNSET_DOUBLE
        maxCommission: float = UNSET_DOUBLE
        commissionCurrency: str = ""
        warningText: str = ""

    @dataclass
    class AccountValue:  # type: ignore[no-redef]
        account: str
        tag: str
        value: str
        currency: str
        modelCode: str

    @dataclass
    class Position:  # type: ignore[no-redef]
        account: str
        contract: Contract
        position: float
        avgCost: float

    @dataclass
    class PortfolioItem:  # type: ignore[no-redef]
        contract: Contract
        position: float
        marketPrice: float
        marketValue: float
        averageCost: float
        unrealizedPNL: float
        realizedPNL: float
        account: str

    @dataclass
    class ContractDetails:  # type: ignore[no-redef]
        contract: Contract | None = None
        marketName: str = ""
        minTick: float = 0.0
        orderTypes: str = ""
        validExchanges: str = ""
        priceMagnifier: int = 1
        underConId: int = 0
        longName: str = ""
        contractMonth: str = ""
        timeZoneId: str = ""
        tradingHours: str = ""
        liquidHours: str = ""
        underSymbol: str = ""
        underSecType: str = ""
        stockType: str = ""
        realExpirationDate: str = ""
        lastTradeTime: str = ""

    @dataclass
    class OptionChain:  # type: ignore[no-redef]
        exchange: str
        underlyingConId: int
        tradingClass: str
        multiplier: str
        expirations: list = field(default_factory=list)
        strikes: list = field(default_factory=list)

    @dataclass
    class OptionComputation:  # type: ignore[no-redef]
        tickAttrib: int
        impliedVol: float | None = None
        delta: float | None = None
        optPrice: float | None = None
        pvDividend: float | None = None
        gamma: float | None = None
        vega: float | None = None
        theta: float | None = None
        undPrice: float | None = None

    @dataclass
    class Ticker:  # type: ignore[no-redef]
        contract: Contract | None = None
        time: datetime | None = None
        marketDataType: int = 1
        minTick: float = _NAN
        bid: float = _NAN
        bidSize: float = _NAN
        ask: float = _NAN
        askSize: float = _NAN
        last: float = _NAN
        lastSize: float = _NAN
        close: float = _NAN
        volume: float = _NAN
        impliedVolatility: float = _NAN
        histVolatility: float = _NAN
        bidGreeks: OptionComputation | None = None
        askGreeks: OptionComputation | None = None
        lastGreeks: OptionComputation | None = None
        modelGreeks: OptionComputation | None = None

    @dataclass
    class ExecutionFilter:  # type: ignore[no-redef]
        clientId: int = 0
        acctCode: str = ""
        time: str = ""
        symbol: str = ""
        secType: str = ""
        exchange: str = ""
        side: str = ""

    @dataclass
    class BarData:  # type: ignore[no-redef]
        date: object = None
        open: float = 0.0
        high: float = 0.0
        low: float = 0.0
        close: float = 0.0
        volume: float = 0.0
        average: float = 0.0
        barCount: int = 0


# OrderStatus.DoneStates / ActiveStates in ib_async 2.1.0.
DONE_STATES = frozenset({"Filled", "Cancelled", "ApiCancelled", "Inactive"})
ACTIVE_STATES = frozenset({"PendingSubmit", "ApiPending", "PreSubmitted", "Submitted", "ValidationError", "ApiUpdate"})


def is_unset(value) -> bool:
    """None, NaN and the TWS max-double sentinel all mean 'no value'."""
    if value is None:
        return True
    try:
        f = float(value)
    except (TypeError, ValueError):
        return False
    return f != f or abs(f) >= 1e300


__all__ = [
    "ACTIVE_STATES", "DONE_STATES", "REAL_IB_ASYNC", "UNSET_DOUBLE", "UNSET_INTEGER",
    "AccountValue", "BarData", "ComboLeg", "CommissionReport", "Contract", "ContractDetails",
    "Execution", "ExecutionFilter", "Fill", "OptionChain", "OptionComputation", "Order",
    "OrderState", "OrderStatus", "PortfolioItem", "Position", "TagValue", "Ticker", "Trade",
    "TradeLogEntry", "is_unset",
]
