"""Minimal synthetic IB Gateway double for the equity adapter's focused tests.

Not the shared FakeIbkr (tests/fakes/ibkr.py, test_harness_engineer); just enough of
the ib_async 2.1.0 surface, with synthetic account ids only (DU0000001 / U0000001).
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from stock_agent.ibkr.ib_types import Contract


class Conn:
    """The ib_async Client.conn seam: the socket protocol whose sendMsg carries every API
    byte; the first message on a new socket is the API handshake."""

    def __init__(self) -> None:
        self.open = False
        self.sent: list[bytes] = []

    def sendMsg(self, msg):
        if self.open:
            self.sent.append(msg)


class Event:
    def __init__(self) -> None:
        self.handlers: list[Any] = []

    def __iadd__(self, h):
        self.handlers.append(h)
        return self

    def __isub__(self, h):
        self.handlers.remove(h)
        return self

    def __contains__(self, h) -> bool:
        return h in self.handlers

    def __len__(self) -> int:
        return len(self.handlers)

    def __bool__(self) -> bool:
        return True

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


def proven_rows(account: str, *, nlv: str = "10000", cash: str | None = None) -> list[AccountValue]:
    """A complete USD cash-account view every proof check accepts (round numbers). Its
    LookAheadNextChange is a fixed future time (1 Jan 2030), so the projection also
    holds when a test gives the account a position (a "0" only projects when flat)."""
    cash = nlv if cash is None else cash
    usd = {"NetLiquidation": nlv, "TotalCashValue": cash, "SettledCash": cash, "BuyingPower": cash,
           "EquityWithLoanValue": nlv, "InitMarginReq": "0", "MaintMarginReq": "0", "AvailableFunds": cash,
           "ExcessLiquidity": cash, "FullInitMarginReq": "0", "FullMaintMarginReq": "0",
           "FullAvailableFunds": cash, "FullExcessLiquidity": cash, "LookAheadInitMarginReq": "0",
           "LookAheadMaintMarginReq": "0", "LookAheadAvailableFunds": cash, "LookAheadExcessLiquidity": cash,
           "SMA": cash, "CashBalance": cash, "GrossPositionValue": "0"}
    rows = [AccountValue(account, t, v, "USD") for t, v in usd.items()]
    # the per-currency stream ledger (Gateway "$LEDGER-" prefix setting on): USD + BASE only
    rows += [AccountValue(account, f"$LEDGER-{t}", cash, cur)
             for t in ("CashBalance", "TotalCashBalance") for cur in ("USD", "BASE")]
    # bare settlement schedule, USD + BASE (C4.2.1 key forms)
    rows += [AccountValue(account, "SettledCashByDate", f"20261124:{cash}", cur) for cur in ("USD", "BASE")]
    rows += [AccountValue(account, t, v, "") for t, v in (
        ("Cushion", "1"), ("LookAheadNextChange", "1893456000"), ("AccountReady", "true"),
        # lead 29 Dec 2026: the live (U) account's real TradingType-S is STKNOPT; paper is cash
        ("TradingType-S", "STKNOPT" if account.startswith("U") else "cash"),
        ("DayTradesRemaining", "-1"))]
    return rows


class _MiniWrapper:
    """ib_async 2.1.0 Wrapper subset: startReq/_endReq, the summary callbacks that drop the
    reqId before emitting the event (wrapper.accountSummary), and the legacy stream
    callbacks (wrapper.updateAccountValue / accountDownloadEnd / updateAccountTime)."""

    def __init__(self, ib):
        self._ib = ib

    def startReq(self, key, contract=None, container=None):
        return self._ib._start_req(key, contract, container)

    def _endReq(self, key):
        fut = self._ib._futures.pop(key, None)
        if fut is not None and not fut.done():
            fut.set_result(None)

    def accountSummary(self, _reqId, account, tag, value, currency):
        self._ib.accountSummaryEvent.emit(AccountValue(account, tag, value, currency))

    def accountSummaryEnd(self, reqId):
        self._endReq(reqId)

    def orderStatus(self, orderId, status, filled, remaining, avgFillPrice, permId, parentId=0,  # noqa: N803
                    lastFillPrice=0.0, clientId=0, whyHeld="", mktCapPrice=0.0):
        """The raw server orderStatus message, applied to the Trade as ib_async does."""
        for t in self._ib._trades:
            perm = t.order.permId or t.orderStatus.permId
            if (permId and perm == permId) or (t.order.orderId == orderId and t.order.clientId == clientId):
                t.orderStatus.status, t.orderStatus.filled, t.orderStatus.remaining = status, filled, remaining
                t.orderStatus.whyHeld = whyHeld
                if permId:
                    t.orderStatus.permId = permId
                t.log.append(LogEntry(self._ib.now, status))
                return

    # ib_async 2.1.0 wrapper.openOrder, for a Trade it already knows: ONLY these fields of
    # the raw order are copied onto the cached order; everything else on the raw row (the
    # broker-assigned ocaGroup / ocaType included: first real fill, 30 Dec 2026) and the
    # wire OrderState.status never reach the cached Trade.
    OPEN_ORDER_COPIES = ("permId", "totalQuantity", "lmtPrice", "auxPrice", "orderType", "orderRef")

    def openOrder(self, orderId, contract, order, orderState):  # noqa: N803
        """The raw openOrder message: ``order`` is a fresh object (the decoder's), never the
        cached one; for a known Trade only OPEN_ORDER_COPIES are copied onto it."""
        for t in self._ib._trades:
            if t.order.orderId == orderId and t.order.clientId == order.clientId and orderId > 0 or \
                    orderId <= 0 and order.permId and t.order.permId == order.permId:
                for name in self.OPEN_ORDER_COPIES:
                    if hasattr(order, name):
                        setattr(t.order, name, getattr(order, name))
                return

    def updateAccountValue(self, tag, val, currency, account):
        self._ib.accountValueEvent.emit(AccountValue(account, tag, val, currency))

    def accountDownloadEnd(self, _account):
        pass

    def updateAccountTime(self, _timestamp):
        pass


NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


class MiniIB:
    def __init__(self, accounts=("U0000001",), *, fail_connect: int = 0, ack: str = "PreSubmitted"):
        self.errorEvent, self.connectedEvent, self.disconnectedEvent = Event(), Event(), Event()
        self.orderStatusEvent, self.execDetailsEvent, self.commissionReportEvent = Event(), Event(), Event()
        self.accountValueEvent, self.accountSummaryEvent = Event(), Event()
        # as ib_async.IB: the inventory events the bootstrap/probe coherence window counts
        self.openOrderEvent, self.positionEvent, self.updatePortfolioEvent = Event(), Event(), Event()
        self.account_subscribed = False  # ib_async subscribes inside connectAsync
        self.summary_answers = True      # False: accountSummaryEnd never arrives
        self.summary_values: list[AccountValue] | None = None  # None: same as values
        # Risk 29 Dec 2026 spend proof: the request-scoped reqAccountUpdatesMulti answers
        # with these rows (None: values in the measured real shapes, see _multi), then its End.
        self.multi_values: list[AccountValue] | None = None
        self.multi_answers = True        # False: accountUpdateMultiEnd never arrives
        self.summary_stale_beats: tuple[str, ...] = ()   # updateAccountTime stamps sent before a summary's End
        self._req_id = 9000
        self._futures: dict[int, Any] = {}
        self.active_summaries: set[int] = set()
        # The legacy stream ib_async opens inside connectAsync: initial rows (None: values)
        # for the subscribed account, then accountDownloadEnd unless download_ends is False.
        self.stream_values: list[AccountValue] | None = None
        self.download_ends = True
        self.heartbeat_ts = "15:00"      # sent once in the initial batch ("" = none)
        # before/after/after_end(kind, req_id): run inside a request before its rows, after
        # its rows (before the end marker), and after its end marker (interleaving tests)
        self.before: Any = None
        self.after: Any = None
        self.after_end: Any = None
        self.summary_ids: list[int] = []
        self.client = SimpleNamespace(reqAccountUpdates=self._sub, getReqId=self._get_req_id,
                                      reqAccountSummary=self._summary, cancelAccountSummary=self._cancel,
                                      reqAccountUpdatesMulti=self._multi,
                                      cancelAccountUpdatesMulti=lambda req_id: None, conn=Conn())
        self.wrapper = _MiniWrapper(self)
        self.wire_status: dict[int, str] = {}   # orderId -> the wire OrderState.status of its open row
        self.status_on_listing = False           # True: each open row is followed by its orderStatus (the Gateway)
        self.accounts = list(accounts)
        self.fail_connect = fail_connect
        self.actual_port: int | None = None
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
        # Real Gateway with Read-Only API on (A1, 9 Dec 2026, and first contact, 3 Dec 2026):
        # reqOpenOrders (IBKR: rejected in that mode) and reqCompletedOrders never answer, and
        # ib_async's connectAsync sends both unless readonly=True. reqAllOpenOrders answered on
        # 3 Dec when neither had been sent, and did not on 9 Dec after both were: modelled as
        # "stalled" (the cause inside the Gateway is not known). all_open_answers=False is the
        # stricter model: reqAllOpenOrders never answers in read-only mode at all.
        self.read_only_api = False
        self.all_open_answers = True
        self.order_info_stalled = False
        self.order_requests: list[str] = []
        self.readonly = None
        self.account_requests = 0
        self.liquid_hours = ""
        # brackets (stage 2 item 5): a transmit=False leg is held by the "server" (no permId,
        # never listed) until a transmit=True leg of the same parent arrives; then every leg
        # is sent, the children PreSubmitted until a parent fill activates them. The children
        # echo ocaGroup/ocaType once the stop is sent ("" = the Gateway echoes none). A full
        # fill of one child cancels its OCA sibling unless oca_cancels is False (the
        # second-SELL test). Partial-fill OCA reduction is NOT modelled.
        self.bracket_oca_group: str | None = None     # None = "oca-<parent permId>"
        self.bracket_oca_type = 3
        self.oca_cancels = True
        self._held: set[int] = set()                  # id() of trades held untransmitted
        # The broker's own copy of each transmitted order (id(trade) -> a separate Order):
        # what openOrder rows carry. The bot's cached order is never the same object (real
        # SDK). Broker-assigned fields (the bracket OCA echo) live here only.
        self._wire: dict[int, Any] = {}
        # reqAllOpenOrders whose openOrderEnd never comes (the rows still arrive, ib_async
        # leaves the "openOrders" future and results behind): the next N requests. Real
        # Gateway, 30 Dec 2026: 4 times in 6 h. all_open_late_end: the withheld End arrives
        # right after the NEXT reqAllOpenOrders is sent, before that request's rows, so
        # ib_async resolves the next read with whatever its new container holds (nothing):
        # INFERRED arrival point (the late End itself is Risk's case, its timing not measured).
        self.all_open_drop_ends = 0
        self.all_open_late_end = False
        self._late_end_owed = False
        # Real-Gateway fidelity (lead measurements, 29 Dec 2026, IB Gateway 10.50.1h):
        # ib_async keys reqAllOpenOrders/reqOpenOrders ("openOrders"), reqPositions
        # ("positions"), reqCompletedOrders ("completedOrders") and reqCurrentTime
        # ("currentTime") by a constant: a second request in flight overwrites the first
        # future, which is then never resolved (orphaned). Answers arrive a loop turn later.
        self.sdk_keys = True
        self._keyed_futs: dict[str, Any] = {}
        self.orphaned: list[str] = []
        # reqCurrentTime sent < clock_min_gap after the last answered one on this connection
        # is dropped by the Gateway (never answered). Measured on ``mono`` (make() wires the
        # client session's monotonic clock); None = no drop rule. A subclass that defines
        # ``mono`` as a float property (the IBSG fake) keeps it, and the rule stays off there
        # until its factory wires the client's clock spacing (only a callable mono enforces it).
        if not isinstance(getattr(type(self), "mono", None), property):
            self.mono = None
        self.clock_min_gap = 1.0
        self._clock_last: float | None = None
        self.clock_dropped = 0
        # the Gateway's farm notices at API start (error events, reqId -1, informational)
        self.notices = True

    # connection
    async def connectAsync(self, host="127.0.0.1", port=4001, clientId=1, timeout=4, readonly=False, account=""):
        self.connect_calls += 1
        if self.fail_connect > 0:
            self.fail_connect -= 1
            raise ConnectionRefusedError("502 synthetic")
        conn = self.client.conn                  # TCP up; ib_async sends the API handshake first
        conn.open = True
        conn.sendMsg(b"API\0\0\0\0\tv100..176")   # ib_async framing: API\0 + len + versions
        if not conn.open:                        # the handshake was not sent: apiStart never comes
            raise TimeoutError("apiStart not received (synthetic)")
        # ib_async Client.connectAsync records both; ``actual_port`` simulates an endpoint
        # fallback (the socket on another port than the configured one)
        self.client.host, self.client.port = host, int(self.actual_port if self.actual_port is not None else port)
        self.readonly = readonly
        if not readonly:                         # ib_async connectAsync startup fetch (ib.py 2057-2063)
            self._order_info("reqOpenOrders")
            self._order_info("reqCompletedOrders")
        for row in list(self.positions):         # LR7: connectAsync always runs reqPositionsAsync (ib.py 2056)
            self.positionEvent.emit(row)
        self.connected = True
        self.client_id = clientId
        self.client.clientId = clientId          # ib_async: Client.clientId of this socket
        self.account_subscribed = bool(account) or len(self.accounts) == 1
        if self.account_subscribed:
            acct = account or self.accounts[0]
            for v in (self.values if self.stream_values is None else self.stream_values):
                if v.account == acct:
                    self.wrapper.updateAccountValue(v.tag, v.value, v.currency, v.account)
            if self.heartbeat_ts:
                self.wrapper.updateAccountTime(self.heartbeat_ts)
            if self.download_ends:
                self.wrapper.accountDownloadEnd(acct)
        self._clock_last = None                   # the drop rule is per connection
        if self.notices:
            from tests.fakes.gateway_wire import FARM_NOTICES
            for code, text in FARM_NOTICES:
                self.errorEvent.emit(-1, code, text, None)

    def use_real_profile(self, *, regime: str = "STKNOPT", stale_beats: bool = True) -> "MiniIB":
        """Opt in to the real 29 Dec account (tests/fakes/gateway_wire.real_profile): the
        stream and summary tag sets, TradingType-S ``regime`` (real: "STKNOPT"), and the
        old-minute updateAccountTime burst the Gateway sent right after a summary
        (6x 03:19, 4x 00:40 after a 04:34 connect beat). The default stays the cash view."""
        from tests.fakes.gateway_wire import real_profile

        self.values, self.summary_values = real_profile(self.accounts[0], regime=regime)
        self.summary_stale_beats = ("03:19",) * 6 + ("00:40",) * 4 if stale_beats else ()
        return self

    def heartbeat(self, ts):
        """One updateAccountTime ("HH:MM"); IBKR sends it about every 180 s (C4.1 S16)."""
        self.heartbeat_ts = ts
        self.wrapper.updateAccountTime(ts)

    def push(self, tag, value, currency="", account=None):
        """One streamed account update (IBKR resends changed values, at most every 3 min)."""
        self.wrapper.updateAccountValue(tag, value, currency, account or self.accounts[0])

    def disconnect(self):
        was = self.connected
        self.connected = False
        self.client.conn.open = False
        # ib_async IB.disconnect (local): Client.reset() runs before connection_lost, so
        # isReady() is False there and Wrapper.connectionClosed is NOT called: requests in
        # flight stay pending (the caller's own timeout ends them). peer_close() is the
        # Gateway closing a ready socket, which fails them with ConnectionError.
        if was:
            self.disconnectedEvent.emit()

    def peer_close(self):
        """The Gateway closes a ready API socket (ib_async connectionClosed)."""
        if self.connected:
            for fut in self._keyed_futs.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("Socket disconnect"))
            self._keyed_futs.clear()
        self.disconnect()

    def isConnected(self):
        return self.connected

    def managedAccounts(self):
        return list(self.accounts)

    async def _keyed(self, key, produce, *, answer=True):
        """ib_async startReq(key)/_endReq(key) for a constant key (see sdk_keys)."""
        if not self.sdk_keys:
            if not answer:
                await asyncio.get_running_loop().create_future()
            return produce()
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        old = self._keyed_futs.get(key)
        if old is not None and not old.done():
            self.orphaned.append(key)
        self._keyed_futs[key] = fut

        def end():
            cur = self._keyed_futs.pop(key, None)
            if cur is not None and not cur.done():
                try:
                    cur.set_result(produce())
                except Exception as e:  # noqa: BLE001
                    cur.set_exception(e)
        if answer:
            loop.call_soon(end)
        return await fut

    async def reqCurrentTimeAsync(self):
        answer = True
        mono = self.mono
        if callable(mono):
            t = mono()
            if self._clock_last is not None and t - self._clock_last < self.clock_min_gap:
                answer = False
                self.clock_dropped += 1
            else:
                self._clock_last = t
        return await self._keyed("currentTime", lambda: self.now + self.gateway_clock_offset, answer=answer)

    # account
    def _get_req_id(self):
        self._req_id += 1
        return self._req_id

    def _start_req(self, key, contract=None, container=None):
        fut = asyncio.get_running_loop().create_future()
        self._futures[key] = fut
        return fut

    def _summary(self, req_id, group, tags):
        """Rows go through wrapper.accountSummary(reqId, ...) as the real decoder sends them."""
        self.active_summaries.add(req_id)
        self.summary_ids.append(req_id)
        if self.before is not None:
            self.before("summary", req_id)
        if not self.summary_answers:
            return
        for v in (self.values if self.summary_values is None else self.summary_values):
            self.wrapper.accountSummary(req_id, v.account, v.tag, v.value, v.currency)
        for ts in self.summary_stale_beats:
            self.wrapper.updateAccountTime(ts)
        if self.after is not None:
            self.after("summary", req_id)
        self.wrapper.accountSummaryEnd(req_id)
        if self.after_end is not None:
            self.after_end("summary", req_id)

    def _cancel(self, req_id):
        self.active_summaries.discard(req_id)

    def _multi(self, req_id, account, model, ledger_and_nlv):
        """reqAccountUpdatesMulti on its own reqId, model "": rows then End. Default rows are
        the stream's (stream_values, else values) in the shapes measured on the real gateway
        29 Dec 2026: $LEDGER-CashBalance with 4 decimals, SettledCashByDate(-S) one
        date:amount with 7 decimals dated by this fake's clock (a -S twin when the stream
        has none).
        https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates"""
        rows = self.multi_values
        if rows is None:
            src = self.values if self.stream_values is None else self.stream_values
            has_s = any(v.tag == "SettledCashByDate-S" for v in src)
            rows = []
            for v in src:
                if v.tag == "$LEDGER-CashBalance" and re.fullmatch(r"-?\d+(\.\d+)?", v.value):
                    rows.append(dataclasses.replace(v, value=f"{Decimal(v.value):.4f}"))
                elif v.tag.startswith("SettledCashByDate") and re.fullmatch(r"\d{8}:-?\d+(\.\d+)?", v.value):
                    amount = v.value.split(":")[1]          # dated by this fake's clock (UTC day)
                    rows.append(dataclasses.replace(v, value=f"{self.now.astimezone(timezone.utc):%Y%m%d}:"
                                                              f"{Decimal(amount):.7f}"))
                    if not has_s and v.tag == "SettledCashByDate":
                        rows.append(dataclasses.replace(rows[-1], tag="SettledCashByDate-S"))
                else:
                    rows.append(v)
        for v in rows:
            self.wrapper.accountUpdateMulti(req_id, v.account, "", v.tag, v.value, v.currency)
        if self.multi_answers:
            self.wrapper.accountUpdateMultiEnd(req_id)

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
        def rows():
            got = list(self.positions)
            for row in got:     # LR7: ib_async 2.1.0 wrapper.position emits each request row
                self.positionEvent.emit(row)
            return got
        return await self._keyed("positions", rows)

    # orders
    def trades(self):
        return list(self._trades)

    def openTrades(self):
        # ib_async v2.1.0: open = not in OrderStatus.DoneStates, which includes Inactive
        return [t for t in self._trades if t.orderStatus.status in ("PreSubmitted", "Submitted", "PendingSubmit")]

    def _listed(self):
        # the openOrder reply is collected unfiltered by ib_async; whether IBKR sends an
        # Inactive order in it is UNVERIFIED on a real Gateway (the fake lists it; the W5
        # tests also cover its omission)
        return [t for t in self._trades if id(t) not in self._held
                and t.orderStatus.status in ("PreSubmitted", "Submitted", "PendingSubmit", "Inactive")]

    def _order_info(self, what: str) -> bool:
        """Record an order-information request; True = the read-only Gateway never answers it."""
        self.order_requests.append(what)
        if not self.read_only_api:
            return False
        if what in ("reqOpenOrders", "reqCompletedOrders"):
            self.order_info_stalled = True
            # real 29 Dec probe: error 321 with reqId -1 and no End; the SDK future (keyed
            # by a constant, not the reqId) is never failed, so the caller waits it out
            self.errorEvent.emit(-1, 321, "Error validating request.-'bN' : cause - The API interface is "
                                 "currently in Read-Only mode.", None)
            return True
        return self.order_info_stalled or not self.all_open_answers

    async def reqAllOpenOrdersAsync(self):
        """As the Gateway answers: an openOrder per listed order (its wire OrderState; a test
        may make it differ via ``wire_status``), each followed by its orderStatus unless
        ``status_on_listing`` is off (a repeat open row without a new status callback)."""
        if self._order_info("reqAllOpenOrders"):
            await asyncio.get_running_loop().create_future()
        loop = asyncio.get_running_loop()
        if self._late_end_owed:              # the previous request's End, before this one's rows
            self._late_end_owed = False
            loop.call_soon(self._all_open_rows)            # this request's rows: after its future ended
            self._keyed_futs.pop("openOrders", None)
            return []
        if self.all_open_drop_ends > 0:
            self.all_open_drop_ends -= 1
            self._late_end_owed = self.all_open_late_end
            fut = loop.create_future()
            self._keyed_futs["openOrders"] = fut           # left behind, as ib_async leaves it
            loop.call_soon(self._all_open_rows)            # the rows arrive; the End does not
            return await fut
        return await self._keyed("openOrders", self._all_open_rows)

    def _all_open_rows(self):
        listed = self._listed()
        for t in listed:
            wire = self.wire_status.get(t.order.orderId, t.orderStatus.status)
            raw = self.wire_order(t)                       # a fresh object per row, as the decoder's
            raw = copy.copy(raw)
            self.wrapper.openOrder(t.order.orderId, t.contract, raw, SimpleNamespace(status=wire))
            if self.status_on_listing:
                self.status(t, t.orderStatus.status)
        return listed

    async def reqOpenOrdersAsync(self):
        if self._order_info("reqOpenOrders"):
            await asyncio.get_running_loop().create_future()
        return await self._keyed("openOrders",
                                 lambda: [t for t in self._listed() if t.order.clientId == self.client_id])

    async def reqCompletedOrdersAsync(self, apiOnly):
        """ib_async's completed-orders shape: fresh objects, the cumulative only in
        Order.filledQuantity, a synthesized OrderStatus(orderId, status) with filled 0."""
        import dataclasses

        if self._order_info("reqCompletedOrders") or not self.completed_answers:
            await asyncio.get_running_loop().create_future()
        return await self._keyed("completedOrders", self._completed_rows)

    def _completed_rows(self):
        import dataclasses

        out = []
        for t in self._trades:
            if t.orderStatus.status in ("Filled", "Cancelled", "ApiCancelled", "Inactive") \
                    and (t.order.permId or t.orderStatus.permId):
                fq = getattr(t.order, "filledQuantity", None)
                if fq is None or fq > 1e300:       # a live Trade: the fake's server state
                    fq = float(t.orderStatus.filled)
                o = dataclasses.replace(t.order, filledQuantity=fq)
                out.append(Trade(t.contract, o, OrderStatus(o.orderId, t.orderStatus.status, permId=o.permId)))
        return out

    def status(self, trade, status, filled=None):
        """Deliver a raw server orderStatus for ``trade`` (through the wrapper)."""
        st = trade.orderStatus
        f = st.filled if filled is None else filled
        self.wrapper.orderStatus(trade.order.orderId, status, f, max(float(trade.order.totalQuantity) - f, 0.0),
                                 st.avgFillPrice, trade.order.permId or st.permId, int(trade.order.parentId or 0),
                                 0.0, trade.order.clientId, getattr(st, "whyHeld", ""), 0.0)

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
            if id(t) in self._held:                   # the same order re-sent: transmit it now
                if getattr(order, "transmit", True):
                    self._release(t)
                return t
            if self.modify_error:
                t.log.append(LogEntry(self.now, "Cancelled", "synthetic modify refused", self.modify_error))
                t.orderStatus.status = "Cancelled"  # ib_async's local overwrite
            else:
                t.log.append(LogEntry(self.now, t.orderStatus.status))
                old = self._wire.pop(id(t), None)
                w = self.wire_order(t)          # the modify as sent; the broker's OCA kept (INFERRED)
                if old is not None and not getattr(order, "ocaGroup", ""):
                    w.ocaGroup, w.ocaType = getattr(old, "ocaGroup", ""), getattr(old, "ocaType", 0)
            return t
        if not order.orderId:
            order.orderId = self.next_id
            self.next_id += 1
        order.clientId = self.client_id
        t = Trade(contract, order, OrderStatus(order.orderId, "PendingSubmit", 0, order.totalQuantity,
                                               clientId=self.client_id))
        t.log.append(LogEntry(self.now, "PendingSubmit"))
        self._trades.append(t)
        if not getattr(order, "transmit", True):
            self._held.add(id(t))                     # held until the transmitting leg
            return t
        self._release(t)
        return t

    def _release(self, t):
        legs = self._bracket_legs(t)
        for leg in legs:
            self._held.discard(id(leg))
        for leg in legs:
            if not leg.order.permId:
                self._ack(leg)
        if len(legs) > 1:
            self._echo_oca(legs)

    def _bracket_legs(self, t):
        """The parent and children of t's bracket (t alone when it is no bracket leg)."""
        root = int(getattr(t.order, "parentId", 0) or 0) or t.order.orderId
        legs = [x for x in self._trades if x.order.orderId == root and x.order.clientId == t.order.clientId]
        legs += [x for x in self._trades if int(getattr(x.order, "parentId", 0) or 0) == root
                 and x.order.clientId == t.order.clientId]
        return legs if any(x is t for x in legs) else [t]

    def wire_order(self, t):
        """The broker's copy of ``t``'s order (made on first use from the cached order)."""
        w = self._wire.get(id(t))
        if w is None:
            w = self._wire[id(t)] = copy.copy(t.order)
        return w

    def _echo_oca(self, legs):
        """The broker assigns the children's OCA group/type: on its own copy only, so it is
        seen on raw openOrder rows and never on the bot's cached orders (real SDK)."""
        parent = legs[0]
        group = self.bracket_oca_group
        if group is None:
            group = f"oca-{parent.order.permId}"
        for leg in legs[1:]:
            if group:
                w = self.wire_order(leg)
                w.ocaGroup = group
                w.ocaType = self.bracket_oca_type

    def _children(self, t):
        return [x for x in self._trades if int(getattr(x.order, "parentId", 0) or 0) == t.order.orderId
                and t.order.orderId and x.order.clientId == t.order.clientId]

    def _ack(self, t):
        order = t.order
        child = bool(int(getattr(order, "parentId", 0) or 0))
        if self.reject_code:
            t.log.append(LogEntry(self.now, "Cancelled", "synthetic reject", self.reject_code))
            t.orderStatus.status = "Cancelled"
        elif self.ack:
            order.permId = t.orderStatus.permId = self.next_perm
            self.next_perm += 1
            self.wire_order(t)
            self.status(t, "PreSubmitted" if child else self.ack)

    def cancelOrder(self, order, manualCancelOrderTime=""):
        self.cancelled.append(order.orderId)
        for t in self._trades:
            if t.order is order:
                self.status(t, "Cancelled")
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
            self.status(trade, "Filled")
        for child in self._children(trade):            # a parent fill activates the children
            if child.orderStatus.status == "PreSubmitted":
                self.status(child, "Submitted")
        parent_id = int(getattr(trade.order, "parentId", 0) or 0)
        if parent_id and self.oca_cancels and trade.orderStatus.remaining <= 0:
            for sib in self._trades:
                if (sib is not trade and int(getattr(sib.order, "parentId", 0) or 0) == parent_id
                        and sib.order.clientId == trade.order.clientId
                        and sib.orderStatus.status in ("PreSubmitted", "Submitted")):
                    self.status(sib, "Cancelled")
        self.execDetailsEvent.emit(trade, f)
        return f
