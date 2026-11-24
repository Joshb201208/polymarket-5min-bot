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
        whatIf: bool = False
        smartComboRoutingParams: list = field(default_factory=list)
        orderComboLegs: list = field(default_factory=list)


__all__ = ["REAL_IB_ASYNC", "ComboLeg", "Contract", "Order", "TagValue"]
