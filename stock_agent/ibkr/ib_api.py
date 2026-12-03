"""IbApi: the exact subset of ``ib_async.IB`` (2.1.0) the IBKR adapter uses.

Business logic talks only to this Protocol. Production gets a real ``ib_async.IB``
from :func:`make_ib` (imported lazily, only under BROKER=ibkr); tests inject
FakeIbkr (tests/fakes/ibkr.py). Method names, arguments and returned objects follow
ib_async 2.1.0: https://github.com/ib-api-reloaded/ib_async/blob/main/ib_async/ib.py
Objects are read duck-typed by their ib_async attribute names (Trade.order /
.orderStatus / .log, Fill.execution / .commissionReport, AccountValue, Position,
PortfolioItem, ContractDetails), so any field-compatible mirror works.
"""

from __future__ import annotations

from collections.abc import Awaitable
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class IbApi(Protocol):
    # events (ib_async eventkit Events: ``ev += handler`` / ``ev -= handler``)
    errorEvent: Any            # (reqId, errorCode, errorString, contract)
    connectedEvent: Any        # ()
    disconnectedEvent: Any     # ()
    orderStatusEvent: Any      # (trade)
    execDetailsEvent: Any      # (trade, fill)
    commissionReportEvent: Any  # (trade, fill, report)
    accountSummaryEvent: Any   # (accountValue), one per accountSummary row
    # ib_async internals for one cancellable, request-scoped account summary (2.1.0):
    # client.getReqId / reqAccountSummary / cancelAccountSummary and wrapper.startReq.
    client: Any
    wrapper: Any

    # connection
    def connectAsync(self, host: str = ..., port: int = ..., clientId: int = ..., timeout: float | None = ...,
                     readonly: bool = ..., account: str = ...) -> Awaitable[Any]: ...
    def disconnect(self) -> Any: ...
    def isConnected(self) -> bool: ...
    def managedAccounts(self) -> list[str]: ...
    def reqCurrentTimeAsync(self) -> Awaitable[Any]: ...

    # account / positions
    def accountSummaryAsync(self, account: str = ...) -> Awaitable[list[Any]]: ...
    def reqAccountUpdatesAsync(self, account: str) -> Awaitable[None]: ...
    def accountValues(self, account: str = ...) -> list[Any]: ...
    def portfolio(self, account: str = ...) -> list[Any]: ...
    def reqPositionsAsync(self) -> Awaitable[list[Any]]: ...

    # orders
    def placeOrder(self, contract: Any, order: Any) -> Any: ...
    def cancelOrder(self, order: Any, manualCancelOrderTime: str = ...) -> Any: ...
    def openTrades(self) -> list[Any]: ...
    def trades(self) -> list[Any]: ...
    def reqOpenOrdersAsync(self) -> Awaitable[list[Any]]: ...
    def reqAllOpenOrdersAsync(self) -> Awaitable[list[Any]]: ...
    def reqCompletedOrdersAsync(self, apiOnly: bool) -> Awaitable[list[Any]]: ...
    def reqExecutionsAsync(self, execFilter: Any = ...) -> Awaitable[list[Any]]: ...
    def fills(self) -> list[Any]: ...
    def whatIfOrderAsync(self, contract: Any, order: Any) -> Awaitable[Any]: ...
    def exerciseOptions(self, contract: Any, exerciseAction: int, exerciseQuantity: int, account: str,
                        override: int) -> Any: ...

    # contracts / market data (options side: broker_execution / news_data)
    def reqContractDetailsAsync(self, contract: Any) -> Awaitable[list[Any]]: ...
    def qualifyContractsAsync(self, *contracts: Any) -> Awaitable[list[Any]]: ...
    def reqSecDefOptParamsAsync(self, underlyingSymbol: str, futFopExchange: str, underlyingSecType: str,
                                underlyingConId: int) -> Awaitable[list[Any]]: ...
    def reqTickersAsync(self, *contracts: Any, regulatorySnapshot: bool = ...) -> Awaitable[list[Any]]: ...
    def reqMktData(self, contract: Any, genericTickList: str = ..., snapshot: bool = ...,
                   regulatorySnapshot: bool = ..., mktDataOptions: Any = ...) -> Any: ...
    def reqHistoricalDataAsync(self, contract: Any, endDateTime: Any, durationStr: str, barSizeSetting: str,
                               whatToShow: str, useRTH: bool, formatDate: int = ..., keepUpToDate: bool = ...,
                               chartOptions: Any = ..., timeout: float = ...) -> Awaitable[list[Any]]: ...
    def reqMarketDataType(self, marketDataType: int) -> None: ...


def detach_summary_resubscribe(ib: Any) -> Any:
    """Security: ib_async 2.1.0 IB.__init__ attaches IB._onError to errorEvent, and on
    every error 1102 it fires an uncancelled reqAccountSummaryAsync() with a new reqId
    (ib.py:414-418, 2244-2261). IBKR allows two live account summaries (error 322), so two
    1102 blips would leave both slots taken and every later account refresh failing. The
    client reads the summary itself (request-scoped, cancelled) and handles 1100-1102, so
    the handler is detached; if it is still attached afterwards, refuse to build the IB."""
    handler = getattr(ib, "_onError", None)
    event = getattr(ib, "errorEvent", None)
    if handler is None or event is None:
        raise RuntimeError("ib_async IB has no _onError / errorEvent: unknown version, refusing to connect")
    event.disconnect(handler)
    if handler in event:
        raise RuntimeError("ib_async IB._onError is still attached to errorEvent (1102 would leak "
                           "account summary subscriptions); refusing to connect")
    return ib


def make_ib() -> IbApi:
    """A real ib_async.IB (ib_async==2.1.0 is pinned by gateway ops), with its 1102
    account-summary resubscribe detached. Note: connectAsync always sends
    reqPositionsAsync() at connect (ib.py:2056), whatever readonly/fetchFields say."""
    from ib_async import IB  # type: ignore[import-not-found]

    return detach_summary_resubscribe(IB())


__all__ = ["IbApi", "detach_summary_resubscribe", "make_ib"]
