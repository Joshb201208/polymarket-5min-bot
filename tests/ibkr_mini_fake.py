"""Minimal synthetic IB Gateway double for the equity adapter's focused tests.

Not the shared FakeIbkr (tests/fakes/ibkr.py, test_harness_engineer); just enough of
the ib_async 2.1.0 surface, with synthetic account ids only (DU0000001 / U0000001).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from stock_agent.ibkr.ib_types import Contract


class Event:
    def __init__(self) -> None:
        self.handlers: list[Any] = []

    def __iadd__(self, h):
        self.handlers.append(h)
        return self

    def __isub__(self, h):
        self.handlers.remove(h)
        return self

    def emit(self, *a):
        for h in list(self.handlers):
            h(*a)


@dataclass
class OrderStatus:
    orderId: int = 0
    status: str = ""
    filled: float = 0.0
    remaining: float = 0.0
    avgFillPrice: float = 0.0
    permId: int = 0
    clientId: int = 0
    whyHeld: str = ""


@dataclass
class LogEntry:
    time: datetime
    status: str = ""
    message: str = ""
    errorCode: int = 0


@dataclass
class Execution:
    execId: str = ""
    time: datetime = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
    acctNumber: str = ""
    side: str = "BOT"
    shares: float = 0.0
    price: float = 0.0
    permId: int = 0
    clientId: int = 0
    orderId: int = 0
    liquidation: int = 0
    cumQty: float = 0.0
    orderRef: str = ""


@dataclass
class CommissionReport:
    execId: str = ""
    commission: float = 0.0
    currency: str = ""


@dataclass
class Fill:
    contract: Any
    execution: Execution
    commissionReport: CommissionReport = field(default_factory=CommissionReport)
    time: datetime = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


@dataclass
class Trade:
    contract: Any
    order: Any
    orderStatus: OrderStatus = field(default_factory=OrderStatus)
    fills: list = field(default_factory=list)
    log: list = field(default_factory=list)


@dataclass
class Position:
    account: str
    contract: Any
    position: float
    avgCost: float


@dataclass
class AccountValue:
    account: str
    tag: str
    value: str
    currency: str
    modelCode: str = ""


@dataclass
class Details:
    liquidHours: str
    timeZoneId: str = "US/Eastern"


NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


class MiniIB:
    def __init__(self, accounts=("U0000001",), *, fail_connect: int = 0, ack: str = "PreSubmitted"):
        self.errorEvent, self.connectedEvent, self.disconnectedEvent = Event(), Event(), Event()
        self.orderStatusEvent, self.execDetailsEvent, self.commissionReportEvent = Event(), Event(), Event()
        self.accountValueEvent, self.accountSummaryEvent = Event(), Event()
        self.account_subscribed = False  # ib_async subscribes inside connectAsync
        self.summary_answers = True      # False: accountSummaryEnd never arrives
        self.summary_values: list[AccountValue] | None = None  # None: same as values
        self._req_id = 9000
        self._futures: dict[int, Any] = {}
        self.active_summaries: set[int] = set()
        self.client = SimpleNamespace(reqAccountUpdates=self._sub, getReqId=self._get_req_id,
                                      reqAccountSummary=self._summary, cancelAccountSummary=self._cancel)
        self.wrapper = SimpleNamespace(startReq=self._start_req)
        self.accounts = list(accounts)
        self.fail_connect = fail_connect
        self.connected = False
        self.connect_calls = 0
        self.client_id = 0
        self._trades: list[Trade] = []
        self.positions: list[Position] = []
        self.values: list[AccountValue] = []
        self.executions: list[Fill] = []
        self.next_id = 1
        self.next_perm = 900001
        self.ack = ack           # status the "server" gives a new order ("" = never answer)
        self.reject_code = 0
        self.modify_error = 0
        self.placed: list[tuple[Any, Any]] = []
        self.cancelled: list[int] = []
        self.now = NOW
        self.gateway_clock_offset = timedelta(0)  # gateway time minus local time (skew tests)
        self.completed_answers = True    # False: reqCompletedOrders never answers (error 321)
        self.account_requests = 0
        self.liquid_hours = ""

    # connection
    async def connectAsync(self, host="127.0.0.1", port=4001, clientId=1, timeout=4, readonly=False, account=""):
        self.connect_calls += 1
        if self.fail_connect > 0:
            self.fail_connect -= 1
            raise ConnectionRefusedError("502 synthetic")
        self.connected = True
        self.client_id = clientId
        self.account_subscribed = bool(account) or len(self.accounts) == 1

    def disconnect(self):
        was = self.connected
        self.connected = False
        if was:
            self.disconnectedEvent.emit()

    def isConnected(self):
        return self.connected

    def managedAccounts(self):
        return list(self.accounts)

    async def reqCurrentTimeAsync(self):
        return self.now + self.gateway_clock_offset

    # account
    def _get_req_id(self):
        self._req_id += 1
        return self._req_id

    def _start_req(self, key, contract=None, container=None):
        fut = asyncio.get_running_loop().create_future()
        self._futures[key] = fut
        return fut

    def _summary(self, req_id, group, tags):
        self.active_summaries.add(req_id)
        if not self.summary_answers:
            return
        for v in (self.values if self.summary_values is None else self.summary_values):
            self.accountSummaryEvent.emit(v)
        fut = self._futures.pop(req_id, None)
        if fut is not None and not fut.done():
            fut.set_result(None)

    def _cancel(self, req_id):
        self.active_summaries.discard(req_id)

    def _sub(self, subscribe, account):
        if not subscribe:
            self.account_subscribed = False

    async def reqAccountUpdatesAsync(self, account):
        self.account_requests += 1
        if self.account_subscribed:  # the real Gateway sends no second accountDownloadEnd
            await asyncio.get_running_loop().create_future()
        self.account_subscribed = True
        for v in self.accountValues(account):
            self.accountValueEvent.emit(v)

    def accountValues(self, account=""):
        return [v for v in self.values if not account or v.account == account]

    def portfolio(self, account=""):
        return []

    async def reqPositionsAsync(self):
        return list(self.positions)

    # orders
    def trades(self):
        return list(self._trades)

    def openTrades(self):
        return [t for t in self._trades if t.orderStatus.status in ("PreSubmitted", "Submitted", "PendingSubmit")]

    async def reqAllOpenOrdersAsync(self):
        return self.openTrades()

    async def reqOpenOrdersAsync(self):
        return [t for t in self.openTrades() if t.order.clientId == self.client_id]

    async def reqCompletedOrdersAsync(self, apiOnly):
        if not self.completed_answers:
            await asyncio.get_running_loop().create_future()
        return [t for t in self._trades if t.orderStatus.status in ("Filled", "Cancelled", "Inactive")]

    async def reqExecutionsAsync(self, execFilter=None):
        return list(self.executions)

    def fills(self):
        return list(self.executions)

    async def qualifyContractsAsync(self, *contracts):
        out = []
        for c in contracts:
            c.conId = 1000 + sum(map(ord, c.symbol))
            c.primaryExchange = "ARCA"
            out.append(c)
        return out

    async def reqContractDetailsAsync(self, contract):
        return [Details(self.liquid_hours)]

    def add_foreign(self, *, symbol, action, qty, order_type="STP", aux=1.0, client_id=0, order_id=0, ref=""):
        from stock_agent.ibkr.ib_types import Order

        o = Order(orderId=order_id, clientId=client_id, permId=self.next_perm, action=action, totalQuantity=qty,
                  orderType=order_type, auxPrice=aux, tif="GTC", orderRef=ref, account=self.accounts[0])
        self.next_perm += 1
        t = Trade(Contract(secType="STK", symbol=symbol, localSymbol=symbol), o,
                  OrderStatus(o.orderId, "PreSubmitted", 0, qty, 0, o.permId, client_id))
        t.log.append(LogEntry(self.now, "PreSubmitted"))
        self._trades.append(t)
        return t

    def placeOrder(self, contract, order):
        self.placed.append((contract, order))
        existing = [t for t in self._trades if t.order is order]
        if existing:
            t = existing[0]
            if self.modify_error:
                t.log.append(LogEntry(self.now, "Cancelled", "synthetic modify refused", self.modify_error))
                t.orderStatus.status = "Cancelled"  # ib_async's local overwrite
            else:
                t.log.append(LogEntry(self.now, t.orderStatus.status))
            return t
        if not order.orderId:
            order.orderId = self.next_id
            self.next_id += 1
        order.clientId = self.client_id
        t = Trade(contract, order, OrderStatus(order.orderId, "PendingSubmit", 0, order.totalQuantity,
                                               clientId=self.client_id))
        t.log.append(LogEntry(self.now, "PendingSubmit"))
        self._trades.append(t)
        if self.reject_code:
            t.log.append(LogEntry(self.now, "Cancelled", "synthetic reject", self.reject_code))
            t.orderStatus.status = "Cancelled"
        elif self.ack:
            order.permId = t.orderStatus.permId = self.next_perm
            self.next_perm += 1
            t.orderStatus.status = self.ack
            t.log.append(LogEntry(self.now, self.ack))
        return t

    def cancelOrder(self, order, manualCancelOrderTime=""):
        self.cancelled.append(order.orderId)
        for t in self._trades:
            if t.order is order:
                t.orderStatus.status = "Cancelled"
                t.log.append(LogEntry(self.now, "Cancelled"))
                return t

    def fill(self, trade, qty, price, exec_id):
        trade.orderStatus.filled += qty
        trade.orderStatus.remaining -= qty
        trade.orderStatus.avgFillPrice = price
        ex = Execution(execId=exec_id, acctNumber=self.accounts[0], side="BOT" if trade.order.action == "BUY" else "SLD",
                       shares=qty, price=price, permId=trade.order.permId, clientId=trade.order.clientId,
                       orderId=trade.order.orderId, cumQty=trade.orderStatus.filled, orderRef=trade.order.orderRef)
        f = Fill(trade.contract, ex, CommissionReport())
        trade.fills.append(f)
        self.executions.append(f)
        if trade.orderStatus.remaining <= 0:
            trade.orderStatus.status = "Filled"
            trade.log.append(LogEntry(self.now, "Filled"))
        self.execDetailsEvent.emit(trade, f)
        return f
