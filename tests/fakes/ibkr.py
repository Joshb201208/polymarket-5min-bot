"""FakeIbkr: an in-memory Interactive Brokers gateway at the ib_async object level.

Two objects:

* ``FakeGateway`` is the server side (IB Gateway + IB's servers): account, contracts,
  quotes, positions, orders, executions, commission reports. It survives client
  restarts, so "bot restarts, reconnects, reconciles" is a real test.
* ``FakeIbkr`` is one API connection: the ``IbApi`` subset of ``ib_async.IB``
  (notes/ibkr/INTERFACES.md section 6) with the same method names, argument names,
  return objects and events. ``IbkrClient(config=..., ib=FakeIbkr(gateway))``.

Objects are ``stock_agent.ibkr.ib_types`` (real ib_async classes when installed,
field-compatible mirrors otherwise). Every behaviour is taken from the official docs
listed in notes/ibkr/fake_ibkr.md; switches for what the docs leave open live on
``IbkrBehaviour`` and each one has a row in notes/ibkr/ASSUMPTIONS.md. All ids, prices
and fees are synthetic.

Doc sources (short):
  message codes      https://interactivebrokers.github.io/tws-api/message_codes.html
  order states       https://interactivebrokers.github.io/tws-api/order_submission.html
  executions         https://interactivebrokers.github.io/tws-api/executions_commissions.html
  market data type   https://interactivebrokers.github.io/tws-api/market_data_type.html
  historical pacing  https://interactivebrokers.github.io/tws-api/historical_limitations.html
  what-if            https://interactivebrokers.github.io/tws-api/margin.html
  options/exercise   https://interactivebrokers.github.io/tws-api/options.html
  combos (BAG)       https://interactivebrokers.github.io/tws-api/spread_contracts.html
  combo price sign   https://www.ibkrguides.com/traderworkstation/notes-on-combination-orders.htm
  ib_async API       https://ib-api-reloaded.github.io/ib_async/api.html
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import itertools
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from stock_agent.ibkr.ib_types import (
    DONE_STATES,
    UNSET_DOUBLE,
    AccountValue,
    BarData,
    ComboLeg,
    CommissionReport,
    Contract,
    ContractDetails,
    Execution,
    ExecutionFilter,
    Fill,
    OptionChain,
    OptionComputation,
    Order,
    OrderState,
    OrderStatus,
    PortfolioItem,
    Position,
    Ticker,
    Trade,
    TradeLogEntry,
    is_unset,
)
from tests.fakes.clock import ET, SimClock

NAN = float("nan")

# Farm notices sent on every connect; "not a true error condition" (message codes page).
CONNECT_NOTICES = (
    (2104, "Market data farm connection is OK:usfarm"),
    (2106, "HMDS data farm connection is OK:ushmds"),
    (2158, "Sec-def data farm connection is OK:secdefnj"),
)
INFO_CODES = frozenset({2103, 2104, 2105, 2106, 2107, 2108, 2119, 2158})


class Event:
    """Minimal eventkit.Event: ``ev += handler``, ``ev -= handler``, ``ev.emit(*args)``.
    Coroutine handlers are scheduled on the running loop, as eventkit does."""

    def __init__(self, name: str):
        self.name = name
        self._handlers: list = []

    def connect(self, fn):
        self._handlers.append(fn)
        return self

    def disconnect(self, fn):
        if fn in self._handlers:
            self._handlers.remove(fn)
        return self

    __iadd__ = connect
    __isub__ = disconnect

    def __contains__(self, fn) -> bool:       # eventkit: ``handler in event``
        return fn in self._handlers

    def __len__(self) -> int:                 # eventkit: number of attached handlers
        return len(self._handlers)

    def __bool__(self) -> bool:               # an Event object is always present (unlike len)
        return True

    def emit(self, *args) -> None:
        for fn in list(self._handlers):
            out = fn(*args)
            if inspect.isawaitable(out):
                try:
                    asyncio.get_running_loop().create_task(out)
                except RuntimeError:  # no loop: run it to completion
                    asyncio.run(out)

    def __len__(self) -> int:
        return len(self._handlers)


@dataclass
class IbkrBehaviour:
    """Switches for what the docs leave open. Change per test."""

    # Order acknowledgement (PendingSubmit -> Submitted, permId) arrives after
    # placeOrder returns, on the next pump (any await on the fake or clock move).
    # Docs: placeOrder is asynchronous; status comes back via orderStatus.
    deferred_ack: bool = True
    # "Duplicate orderStatus messages are typical" (order submission page).
    duplicate_status: bool = True
    # "...not guaranteed that a status callback will be triggered for every change"
    # (same page). True = an immediately marketable order fills with no orderStatus.
    skip_status_on_immediate_fill: bool = False
    # A BAG fill also reports one combo-level execution at the net price (ASSUMPTIONS).
    bag_level_execution: bool = True
    # The combo-level execution's commission report carries the unset sentinel.
    bag_level_commission_unset: bool = True
    # TWS limit is 50 msgs/s (code 100); ib_async throttles client side, so the
    # check is off unless a test turns it on.
    message_rate_limit: int | None = None
    # Real Gateway 10.50 (Phase B, 3 Dec 2026): read-only API mode never answers
    # reqCompletedOrders (error 321). True reproduces that no-answer.
    completed_orders_unanswered: bool = False
    # The connect-time account subscription stops updating after its initial download
    # (no further updateAccountValue; ib.accountValues stays as at connect).
    account_stream_frozen: bool = False
    # Real Gateway (Phase B): a second reqAccountUpdates for the account ib_async already
    # subscribed at connect never sends accountDownloadEnd.
    account_resubscribe_unanswered: bool = True
    # The account summary request never ends (no accountSummaryEnd).
    account_summary_unanswered: bool = False
    # Contract-details requests for these symbols never answer (a too-broad query).
    contract_details_unanswered: frozenset = frozenset()
    disconnect_on_rate_violation: bool = True
    # Synthetic fee schedule (round numbers; not IBKR's published table).
    stock_commission_per_share: float = 0.005
    stock_min_per_order: float = 1.00
    stock_max_pct_of_value: float = 0.01
    option_commission_per_contract: float = 0.65
    option_min_per_leg: float = 1.00  # minimum applied per combo leg (brief UPDATE 2)
    # Delayed data age (docs: 15-20 minutes).
    delayed_minutes: int = 15
    # Market data entitlements.
    stock_realtime: bool = True
    index_realtime: bool = True  # Cboe streaming indexes (XSP underlying), brief UPDATE 4
    opra_realtime: bool = True
    delayed_enabled: bool = True
    # Value served for an absent bid/ask ("-1 values are common"; ib_async default nan).
    empty_quote_value: float = NAN
    # Carrying entity (brief I17). "IBSG" (IBKR Singapore, the owner's likely entity): no
    # SettledCash tag (documented as US/Canada only), DayTradesRemaining -1 (not subject
    # to the PDT rule), GST added to commissions. "IBLLC": SettledCash present, legacy
    # day-trade rule (3 per rolling 5 business days below 25,000).
    # https://www.interactivebrokers.com/docs/tws-api/ref/account-summary-tags
    # https://www.interactivebrokers.com/support/faq/content/non-u-s-residents-subject-28216926
    entity: str = "IBSG"
    # SettledCash in the summary: None follows the entity (IBLLC only); True/False forces it
    # (a test whose account should be able to buy without borrowing supplies it).
    settled_cash_reported: bool | None = None
    gst_rate: float = 0.09  # applied when entity == "IBSG" (synthetic rate per brief I17)
    # None = unlimited (-1). "auto": 3 for IBLLC, None for IBSG.
    day_trade_limit: int | None | str = "auto"
    pdt_equity_threshold: float = 25_000.0
    # Executions re-served by reqExecutions only since this local midnight (ET).
    executions_since_midnight: bool = True
    # A rejected order (201) ends as this status on the client Trade (ib_async marks
    # an active trade Cancelled on an order error).
    rejected_status: str = "Cancelled"
    # Options trading permission level of the account (1-4, None = no option permission).
    # Strategy -> minimum level per IBKR's options-level FAQ:
    # https://www.interactivebrokers.com/lib/cstools/faq/content/1421263358
    # Default 3 (limited risk) so the desk's credit verticals trade unless a test lowers it.
    options_level: int | None = 3
    # Error 201 is "Order rejected - Reason:" + text (message_codes). The permission text
    # is IBKR's FAQ wording; the exact live text is a first-contact check (ASSUMPTIONS FK-14).
    # https://www.interactivebrokers.com/support/faq/articles/94311224
    permission_reject_text: str = "Order rejected - reason:Account does not have trading permissions for this product"
    # what-if faults per strategy family (option_strategy()[0]): "timeout" = no answer
    # ever; "error" = a non-permission request error (322) so the preview is ambiguous.
    what_if_fault: dict = field(default_factory=dict)
    # Account-update rows TWS sends besides the balances (Account Updates tag list:
    # https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates). AccountReady is
    # "false" while IB's servers reset. TradingType-S is the securities-segment account type;
    # the exact value IBSG sends is a first-contact check (ASSUMPTIONS FK-15).
    account_ready: str = "true"
    # "auto" follows the real profiles (lead 29 Dec 2026): the live (U) account sends the
    # exact STKNOPT, a paper account CASH. Any other str is sent verbatim.
    trading_type: str = "auto"
    # LookAheadNextChange: "auto" = "0" while nothing is margined (a flat account has no
    # pending change; TWS sends 0) else the epoch second of the next 20:00 ET; any other str is
    # sent verbatim; None omits the row.
    lookahead_next_change: str | None = "auto"
    # SettledCashByDate (cumulative "YYYYMMDD:amount;..." per currency plus BASE). "auto" =
    # one entry today equal to the currency's cash when nothing is pending, else today's
    # settled value then one cumulative entry per pending settlement date; None omits it.
    settled_cash_by_date: str | None = "auto"
    # currency -> [(settle date, signed change to settled cash on that date)] for the auto row:
    # -500 = a purchase that settles then (trade-date cash is already down), +500 = sale proceeds.
    pending_settlements: dict = field(default_factory=dict)
    # Gateway "per-currency account value prefix" setting (C4.2.1, 3 Dec 2026: ON, so the
    # stream sends $LEDGER-CashBalance / -TotalCashBalance / -ExchangeRate per currency and
    # BASE, and no bare names). False sends the bare names (setting off).
    # https://www.interactivebrokers.com/docs/tws-api/doc/tws-settings/per-currency-account-value-prefix
    ledger_prefix: bool = True
    # updateAccountTime ("HH:MM") is sent at connect and whenever the minute changes while
    # the stream is live (C4.1 S16: a flat account's only stream traffic). False: none.
    account_time_heartbeat: bool = True
    # Real Gateway account summary (lead probe, 29 Dec 2026; Security blocker 1): True makes
    # accountSummaryAsync answer as the real Gateway does: the pinned summary-tag rows (no
    # SettledCash for IBSG) plus the $LEDGER- rows labelled account "All". False keeps the
    # legacy answer (every pinned account row).
    summary_ledger_all: bool = False
    # The request-scoped reqAccountUpdatesMulti: False never sends its End; a str adds one
    # row for that (other) account on the request id.
    multi_end: bool = True
    multi_foreign_account: str | None = None


try:  # ib_async's request error when IB.RaiseRequestErrors is set
    from ib_async import RequestError
except ImportError:  # pragma: no cover - mirror with the same constructor
    class RequestError(Exception):  # type: ignore[no-redef]
        def __init__(self, reqId: int, code: int, message: str):
            super().__init__(f"API error: {code}: {message}")
            self.reqId, self.code, self.message = reqId, code, message


def _f(x: float) -> str:
    return f"{x:.2f}"


def occ_local_symbol(root: str, expiry: str, right: str, strike: float) -> str:
    return f"{root:<6}{expiry[2:]}{right}{round(strike * 1000):08d}"


@dataclass
class _Instrument:
    contract: Contract
    min_tick: float = 0.01
    underlying_con_id: int = 0
    cash_settled: bool = False
    european: bool = False
    long_name: str = ""


@dataclass
class _Quote:
    at: datetime
    bid: float
    ask: float
    last: float


@dataclass
class _OrderRec:
    client_id: int
    contract: Contract
    order: Order
    status: str = "PendingSubmit"
    filled: float = 0.0
    avg_price: float = 0.0
    last_price: float = 0.0
    perm_id: int = 0
    acked: bool = False
    triggered: bool = False
    placed_at: datetime | None = None
    done_at: datetime | None = None
    fills: list = field(default_factory=list)
    log: list = field(default_factory=list)
    why_held: str = ""
    fees_charged: dict = field(default_factory=lambda: defaultdict(float))
    leg_qty: dict = field(default_factory=lambda: defaultdict(float))
    leg_value: dict = field(default_factory=lambda: defaultdict(float))

    @property
    def remaining(self) -> float:
        return float(self.order.totalQuantity) - self.filled

    @property
    def done(self) -> bool:
        return self.status in DONE_STATES


class FakeGateway:
    """Server-side state shared by every FakeIbkr connection."""

    def __init__(
        self,
        clock: SimClock,
        *,
        account: str = "U0000001",
        base_currency: str = "USD",
        cash: float = 10_000.0,
        behaviour: IbkrBehaviour | None = None,
    ):
        self.clock = clock
        self.account = account
        self.managed = [account]
        self.base_currency = base_currency
        self.cash: dict[str, float] = defaultdict(float, {base_currency: float(cash)})
        self.fx: dict[str, float] = {base_currency: 1.0}  # value of 1 unit in base
        self.behaviour = behaviour or IbkrBehaviour()
        if self.behaviour.day_trade_limit == "auto":
            self.behaviour.day_trade_limit = 3 if self.behaviour.entity == "IBLLC" else None
        self.accrued_cash = 0.0
        self.instruments: dict[int, _Instrument] = {}
        self._con_ids = itertools.count(100_001)
        self._perm_ids = itertools.count(900_000_001)
        self._exec_seq = itertools.count(1)
        self.quotes: dict[int, list[_Quote]] = defaultdict(list)
        self.greeks: dict[int, OptionComputation] = {}
        self.bars: dict[tuple[int, str], list[BarData]] = {}
        self.positions: dict[int, list[float]] = {}  # conId -> [qty, avgCost]
        self.realized: dict[int, float] = defaultdict(float)
        self.orders: dict[tuple[int, int], _OrderRec] = {}
        self.max_order_id: dict[int, int] = defaultdict(int)
        self.executions: list[tuple[Fill, tuple[int, int] | None]] = []
        self.exercise_requests: list[dict] = []
        self.what_if_requests: list[dict] = []  # previews asked; never transmitted orders
        self.clients: list[FakeIbkr] = []
        self.upstream_ok = True
        self.accepting_connections = True
        self.partial_scripts: dict[str, list[float]] = {}
        self.day_trades: list[date] = []
        self._opened_on: dict[int, date] = {}
        self.margin_model = default_margin
        self.events: list[tuple[str, tuple]] = []  # everything emitted, for assertions
        clock.on_advance(self._on_advance)

    # ---------------------------------------------------------------- setup
    def add_stock(self, symbol: str, *, primary: str = "NASDAQ", currency: str = "USD",
                  min_tick: float = 0.01) -> Contract:
        c = Contract(secType="STK", conId=next(self._con_ids), symbol=symbol, exchange="SMART",
                     primaryExchange=primary, currency=currency, localSymbol=symbol, tradingClass="NMS")
        self.instruments[c.conId] = _Instrument(c, min_tick=min_tick, long_name=f"{symbol} SYNTHETIC")
        return copy.copy(c)

    def add_index(self, symbol: str, *, exchange: str = "CBOE") -> Contract:
        c = Contract(secType="IND", conId=next(self._con_ids), symbol=symbol, exchange=exchange,
                     currency="USD", localSymbol=symbol)
        self.instruments[c.conId] = _Instrument(c, min_tick=0.01)
        return copy.copy(c)

    def add_option(self, symbol: str, expiry: date | str, strike: float, right: str, *,
                   trading_class: str | None = None, min_tick: float = 0.01,
                   cash_settled: bool | None = None, european: bool | None = None) -> Contract:
        exp = expiry.strftime("%Y%m%d") if isinstance(expiry, date) else expiry
        und = self._find_underlying(symbol)
        index = self.instruments[und].contract.secType == "IND"
        tc = trading_class or symbol
        c = Contract(secType="OPT", conId=next(self._con_ids), symbol=symbol,
                     lastTradeDateOrContractMonth=exp, strike=float(strike), right=right[0].upper(),
                     multiplier="100", exchange="SMART", currency="USD",
                     localSymbol=occ_local_symbol(tc, exp, right[0].upper(), strike), tradingClass=tc)
        self.instruments[c.conId] = _Instrument(
            c, min_tick=min_tick, underlying_con_id=und,
            cash_settled=index if cash_settled is None else cash_settled,
            european=index if european is None else european)
        return copy.copy(c)

    def _find_underlying(self, symbol: str) -> int:
        for cid, ins in self.instruments.items():
            if ins.contract.symbol == symbol and ins.contract.secType in ("STK", "IND"):
                return cid
        raise KeyError(f"add the underlying {symbol} first")

    def contract(self, con_id: int) -> Contract:
        return copy.copy(self.instruments[con_id].contract)

    def option(self, symbol: str, expiry: date | str, strike: float, right: str) -> Contract:
        exp = expiry.strftime("%Y%m%d") if isinstance(expiry, date) else expiry
        for ins in self.instruments.values():
            c = ins.contract
            if (c.secType == "OPT" and c.symbol == symbol and c.lastTradeDateOrContractMonth == exp
                    and c.strike == float(strike) and c.right == right[0].upper()):
                return copy.copy(c)
        raise KeyError((symbol, exp, strike, right))

    def stock(self, symbol: str) -> Contract:
        return self.contract(self._find_underlying(symbol))

    def price(self, contract: Contract | int, bid: float, ask: float, last: float | None = None) -> None:
        cid = contract if isinstance(contract, int) else contract.conId
        self.quotes[cid].append(_Quote(self.clock.now(), float(bid), float(ask),
                                       float(last if last is not None else (bid + ask) / 2)))
        self.pump()

    def set_greeks(self, contract: Contract, **fields) -> None:
        self.greeks[contract.conId] = OptionComputation(fields.pop("tickAttrib", 0), **fields)

    def set_bars(self, contract: Contract, what: str, bars: list[BarData]) -> None:
        self.bars[(contract.conId, what)] = list(bars)

    def seed_position(self, contract: Contract, qty: float, avg_price: float) -> None:
        mult = self._mult(contract.conId)
        self.positions[contract.conId] = [float(qty), float(avg_price) * mult]

    def set_fx(self, currency: str, value_in_base: float, cash: float | None = None) -> None:
        self.fx[currency] = value_in_base
        if cash is not None:
            self.cash[currency] = float(cash)

    def script_partial_fills(self, order_ref: str, quantities: list[float]) -> None:
        """The order with this orderRef fills in these slices, one per fill opportunity."""
        self.partial_scripts[order_ref] = list(quantities)

    # ------------------------------------------------------------- reading
    def position(self, contract: Contract | int) -> float:
        cid = contract if isinstance(contract, int) else contract.conId
        return self.positions.get(cid, [0.0, 0.0])[0]

    def open_orders(self) -> list[_OrderRec]:
        return [r for r in self.orders.values() if not r.done]

    def order_by_ref(self, order_ref: str) -> _OrderRec | None:
        hits = [r for r in self.orders.values() if r.order.orderRef == order_ref]
        return hits[-1] if hits else None

    def _mult(self, con_id: int) -> float:
        c = self.instruments[con_id].contract
        return float(c.multiplier) if c.multiplier else 1.0

    def _last_quote(self, con_id: int, *, delayed: bool = False) -> _Quote | None:
        hist = self.quotes.get(con_id) or []
        if not delayed:
            return hist[-1] if hist else None
        cutoff = self.clock.now() - timedelta(minutes=self.behaviour.delayed_minutes)
        old = [q for q in hist if q.at <= cutoff]
        return old[-1] if old else None

    def mark(self, con_id: int) -> float:
        q = self._last_quote(con_id)
        if q is None:
            return self.positions.get(con_id, [0.0, 0.0])[1] / self._mult(con_id)
        return (q.bid + q.ask) / 2 if q.bid > 0 and q.ask > 0 else q.last

    # ---------------------------------------------------- account values
    def net_liquidation(self) -> float:
        cash = sum(v * self.fx.get(cur, 1.0) for cur, v in self.cash.items())
        return cash + sum(q * self.mark(cid) * self._mult(cid) for cid, (q, _) in self.positions.items() if q)

    def day_trades_remaining(self) -> int:
        lim = self.behaviour.day_trade_limit
        if lim is None:
            return -1
        today = self.clock.now_et().date()
        days = self.clock.calendar.sessions(today - timedelta(days=10), today)[-5:]
        window = {s.day for s in days}
        used = sum(1 for d in self.day_trades if d in window)
        return max(0, lim - used)

    def account_rows(self) -> list[AccountValue]:
        init, maint = self.margin_model(self, self.positions)
        nl = self.net_liquidation()
        ewl = nl
        base = self.base_currency
        avail, excess = ewl - init, ewl - maint
        rows = {
            "AccountType": ("INDIVIDUAL", ""),
            "NetLiquidation": (_f(nl), base),
            "TotalCashValue": (_f(sum(v * self.fx.get(c, 1.0) for c, v in self.cash.items())), base),
            "SettledCash": (_f(sum(v * self.fx.get(c, 1.0) for c, v in self.cash.items())), base),
            "AccruedCash": (_f(self.accrued_cash), base),
            "EquityWithLoanValue": (_f(ewl), base),
            "GrossPositionValue": (_f(sum(abs(q) * self.mark(c) * self._mult(c)
                                          for c, (q, _) in self.positions.items())), base),
            "InitMarginReq": (_f(init), base),
            "MaintMarginReq": (_f(maint), base),
            "FullInitMarginReq": (_f(init), base),
            "FullMaintMarginReq": (_f(maint), base),
            "LookAheadInitMarginReq": (_f(init), base),
            "LookAheadMaintMarginReq": (_f(maint), base),
            "AvailableFunds": (_f(avail), base),
            "ExcessLiquidity": (_f(excess), base),
            "FullAvailableFunds": (_f(avail), base),
            "FullExcessLiquidity": (_f(excess), base),
            "LookAheadAvailableFunds": (_f(avail), base),
            "LookAheadExcessLiquidity": (_f(excess), base),
            "BuyingPower": (_f(max(0.0, avail) * 2), base),
            "SMA": (_f(max(0.0, avail)), base),
            "Cushion": (f"{(excess / nl) if nl else 0.0:.4f}", ""),
            "DayTradesRemaining": (str(self.day_trades_remaining()), ""),
        }
        reported = self.behaviour.settled_cash_reported
        if not (self.behaviour.entity == "IBLLC" if reported is None else reported):
            rows.pop("SettledCash")
        b = self.behaviour
        rows["AccountReady"] = (b.account_ready, "")
        rows["TradingType-S"] = ((("STKNOPT" if self.account.startswith("U") else "CASH")
                                  if b.trading_type == "auto" else b.trading_type), "")
        if b.lookahead_next_change == "auto":
            rows["LookAheadNextChange"] = (self._lookahead_next_change(init, maint), "")
        elif b.lookahead_next_change is not None:
            rows["LookAheadNextChange"] = (b.lookahead_next_change, "")
        out = [AccountValue(self.account, t, v, c, "") for t, (v, c) in rows.items()]
        if b.settled_cash_by_date is not None:
            for cur in [*sorted(self.cash), "BASE"]:
                raw = b.settled_cash_by_date if b.settled_cash_by_date != "auto" else self._settled_by_date(cur)
                out.append(AccountValue(self.account, "SettledCashByDate", raw, cur, ""))
        pre = "$LEDGER-" if b.ledger_prefix else ""
        total = _f(sum(v * self.fx.get(c, 1.0) for c, v in self.cash.items()))
        for cur, v in sorted(self.cash.items()):
            out.append(AccountValue(self.account, f"{pre}CashBalance", _f(v), cur, ""))
            out.append(AccountValue(self.account, f"{pre}TotalCashBalance", _f(v), cur, ""))
            out.append(AccountValue(self.account, f"{pre}ExchangeRate", f"{self.fx.get(cur, 1.0):.4f}", cur, ""))
        out.append(AccountValue(self.account, f"{pre}CashBalance", total, "BASE", ""))
        if b.ledger_prefix:
            out.append(AccountValue(self.account, f"{pre}TotalCashBalance", total, "BASE", ""))
        return out

    def summary_rows(self) -> list[AccountValue]:
        """reqAccountSummary("All", ib_async's tags incl. $LEDGER:ALL): the summary tags
        and the per-currency ledger, never the -S segments, schedules or AccountReady."""
        from stock_agent.ibkr.client import ACCOUNT_SUMMARY_TAGS

        tags = set(ACCOUNT_SUMMARY_TAGS.split(",")) | {"CashBalance", "TotalCashBalance", "ExchangeRate"}
        return [r for r in self.account_rows() if r.tag in tags]

    def _lookahead_next_change(self, init: float, maint: float) -> str:
        if not init and not maint:
            return "0"
        now = self.clock.now_et()
        nxt = now.replace(hour=20, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        return str(int(nxt.timestamp()))

    def _settled_by_date(self, cur: str) -> str:
        """Cumulative settled cash by date (docs: future dates are cumulative values)."""
        if cur == "BASE":
            cash = sum(v * self.fx.get(c, 1.0) for c, v in self.cash.items())
            changes = [(d, a * self.fx.get(c, 1.0)) for c, lst in self.behaviour.pending_settlements.items()
                       for d, a in lst]
        else:
            cash, changes = self.cash[cur], list(self.behaviour.pending_settlements.get(cur, []))
        today = self.clock.now_et().date()
        running = cash - sum(a for _d, a in changes)
        parts = [(today, running)]
        for d, a in sorted(changes):
            running += a
            parts.append((d, running))
        return ";".join(f"{d:%Y%m%d}:{v:.2f}" for d, v in parts)

    # ------------------------------------------------------- connectivity
    def _emit(self, client_ids: set[int] | None, event: str, *args) -> None:
        self.events.append((event, args))
        for cl in list(self.clients):
            if client_ids is None or cl.client_id in client_ids:
                cl._deliver(event, *args)

    def error(self, req_id: int, code: int, msg: str, contract=None, *, client_ids=None) -> None:
        self._emit(client_ids, "error", req_id, code, msg, contract)

    def lose_upstream(self, reason: str = "") -> None:
        """1100: the gateway lost IB's servers (internet, nightly reset, competing session)."""
        self.upstream_ok = False
        self.error(-1, 1100, "Connectivity between IB and Trader Workstation has been lost." + reason)

    def competing_session(self) -> None:
        """Same username logged in elsewhere (TWS / mobile): the gateway is cut off."""
        self.lose_upstream(" (competing session)")
        self.error(-1, 10197, "No market data during competing session")

    def restore_upstream(self, *, data_lost: bool) -> None:
        self.upstream_ok = True
        if data_lost:
            self.error(-1, 1101, "Connectivity between IB and TWS has been restored- data lost.")
            for cl in self.clients:
                cl._subscriptions.clear()
        else:
            self.error(-1, 1102, "Connectivity between IB and TWS has been restored- data maintained.")
        self.pump()

    def restart(self) -> None:
        """IB Gateway restart (daily auto-restart / IBC). Server-side orders persist."""
        for cl in list(self.clients):
            cl._drop()

    # ------------------------------------------------------------- orders
    def _order_error(self, rec: _OrderRec, code: int, msg: str) -> None:
        rec.log.append(TradeLogEntry(self.clock.now(), rec.status, msg, code))
        self.error(rec.order.orderId, code, msg, rec.contract, client_ids={rec.client_id})

    def _reject(self, rec: _OrderRec, code: int, msg: str) -> None:
        rec.status = self.behaviour.rejected_status
        rec.done_at = self.clock.now()
        self._order_error(rec, code, msg)
        self._status(rec)

    def place(self, client: FakeIbkr, contract: Contract, order: Order) -> _OrderRec:
        key = (client.client_id, order.orderId)
        now = self.clock.now()
        existing = self.orders.get(key)
        if existing is not None:
            return self._modify(existing, contract, order)
        rec = _OrderRec(client.client_id, copy.deepcopy(contract), copy.copy(order), placed_at=now)
        rec.order.clientId = client.client_id
        if not rec.order.account:
            rec.order.account = self.account
        self.orders[key] = rec
        if order.orderId <= self.max_order_id[client.client_id]:
            self._reject(rec, 103, "Duplicate order id")
            return rec
        self.max_order_id[client.client_id] = order.orderId
        problem = self._validate(client, rec)
        if problem:
            self._reject(rec, *problem)
            return rec
        if not self.behaviour.deferred_ack:
            self._ack(rec)
        return rec

    def _validate(self, client: FakeIbkr, rec: _OrderRec) -> tuple[int, str] | None:
        c, o = rec.contract, rec.order
        if client.readonly:
            return 321, "Error validating request:-'bE' : cause - The API interface is currently in Read-Only mode."
        if rec.order.account not in self.managed:
            return 321, "Error validating request: account not managed by this login"
        qty = float(o.totalQuantity or 0)
        if qty == 0:
            return 434, "The order size cannot be zero."
        if qty != int(qty):
            return 10243, "Fractional-sized order cannot be placed via API."
        if c.secType != "BAG" and c.conId not in self.instruments:
            return 200, "No security definition has been found for the request"
        if o.orderType not in ("MKT", "LMT", "STP", "STP LMT"):
            return 387, f"Unsupported order type for this exchange and security type: {o.orderType}"
        for px in (o.lmtPrice, o.auxPrice):
            if not is_unset(px) and c.secType != "BAG":
                tick = self.instruments[c.conId].min_tick
                if abs(round(px / tick) * tick - px) > 1e-9:
                    return 110, "The price does not conform to the minimum price variation for this contract."
        if o.orderType in ("LMT", "STP LMT") and is_unset(o.lmtPrice):
            return 201, "Order rejected - reason:Missing limit price"
        if c.secType == "BAG":
            legs = c.comboLegs or []
            if not legs or any(lg.conId not in self.instruments for lg in legs):
                return 200, "No security definition has been found for the request"
            if o.orderType == "LMT":
                nat_bid, nat_ask = self._combo_natural(rec)
                lmt = float(o.lmtPrice)
                riskless = (o.action == "BUY" and lmt < 0 and nat_bid is not None and nat_bid > 0) or (
                    o.action == "SELL" and lmt > 0 and nat_ask is not None and nat_ask < 0)
                if riskless:
                    return 201, "Order rejected - reason:Riskless combination orders are not allowed."
        perm = self._permission_problem(rec)
        if perm:
            return perm
        if self._opens(rec) and self._pdt_blocked():
            return 201, ("Order rejected - reason:This order would result in a potential pattern day trader "
                         "violation; day trades remaining 0")
        return None

    # ------------------------------------------------- options permissions
    def option_strategy(self, contract: Contract, order: Order) -> tuple[str, int]:
        """(family, minimum IBKR options level) of an order, from the options-level FAQ
        (https://www.interactivebrokers.com/lib/cstools/faq/content/1421263358). Closing
        orders and non-option orders need no options level (0)."""
        rec = _OrderRec(0, contract, order)
        legs = [(cid, act) for cid, _r, act in self._leg_actions(rec)]
        opts = [(cid, act) for cid, act in legs if self.instruments.get(cid) is not None
                and self.instruments[cid].contract.secType == "OPT"]
        if not opts:
            return "stock", 0
        if not self._opens(rec):
            return "closing", 0
        con = {cid: self.instruments[cid].contract for cid, _a in opts}
        if len(opts) == 1:
            cid, act = opts[0]
            c = con[cid]
            if act == "BUY":
                return "long_option", 2
            if c.right == "C":
                und = self.instruments[cid].underlying_con_id
                shares = self.position(und) if und else 0.0
                need = float(order.totalQuantity) * self._mult(cid)
                return ("covered_call", 1) if shares >= need else ("naked_call", 4)
            return "short_put", 3
        rights = {con[cid].right for cid, _a in opts}
        acts = [a for _c, a in opts]
        if len(opts) == 2 and len(rights) == 1:
            (c1, a1), (c2, a2) = opts
            if a1 == a2:
                return "other", 4
            buy, sell = (c1, c2) if a1 == "BUY" else (c2, c1)
            kb, ks = con[buy].strike, con[sell].strike
            debit = kb < ks if con[buy].right == "C" else kb > ks
            return ("debit_vertical", 2) if debit else ("credit_vertical", 3)
        if len(opts) == 2 and rights == {"C", "P"}:
            if acts == ["BUY", "BUY"]:
                return "long_straddle_strangle", 2
            if acts == ["SELL", "SELL"]:
                return "short_straddle_strangle", 4
            return "other", 4
        if len(opts) == 4 and rights == {"C", "P"}:
            # iron condor: the inner (closer to the money) strikes decide long vs short
            by_right: dict[str, list] = {"C": [], "P": []}
            for cid, act in opts:
                by_right[con[cid].right].append((con[cid].strike, act))
            calls, puts = sorted(by_right["C"]), sorted(by_right["P"])
            if len(calls) == 2 and len(puts) == 2:
                inner = (calls[0][1], puts[1][1])
                if inner == ("SELL", "SELL"):
                    return "short_iron_condor", 3
                if inner == ("BUY", "BUY"):
                    return "long_iron_condor", 2
        return "other", 4

    def _permission_problem(self, rec: _OrderRec) -> tuple[int, str] | None:
        _family, need = self.option_strategy(rec.contract, rec.order)
        have = self.behaviour.options_level
        if need and (have is None or have < need):
            return 201, self.behaviour.permission_reject_text
        return None

    def _pdt_blocked(self) -> bool:
        return (self.behaviour.day_trade_limit is not None and self.day_trades_remaining() == 0
                and self.net_liquidation() < self.behaviour.pdt_equity_threshold)

    def _leg_actions(self, rec: _OrderRec) -> list[tuple[int, float, str]]:
        """(conId, ratio, BUY|SELL) per leg as executed for this order's action."""
        c, o = rec.contract, rec.order
        if c.secType != "BAG":
            return [(c.conId, 1.0, o.action)]
        flip = {"BUY": "SELL", "SELL": "BUY"}
        return [(lg.conId, float(lg.ratio), lg.action if o.action == "BUY" else flip[lg.action])
                for lg in c.comboLegs]

    def _opens(self, rec: _OrderRec) -> bool:
        for cid, _ratio, action in self._leg_actions(rec):
            q = self.position(cid)
            if (action == "BUY" and q >= 0) or (action == "SELL" and q <= 0):
                return True
        return False

    def _ack(self, rec: _OrderRec) -> None:
        if rec.acked or rec.done:
            return
        rec.acked = True
        rec.perm_id = next(self._perm_ids)
        rec.order.permId = rec.perm_id
        held = rec.order.orderType in ("STP", "STP LMT")
        closed = not self.clock.is_market_open()
        rec.status = "PreSubmitted" if held or closed else "Submitted"
        if closed and not held:
            rec.why_held = ""
        immediate = self._try_fill(rec, quiet=self.behaviour.skip_status_on_immediate_fill)
        if not immediate:
            self._status(rec)

    def _modify(self, rec: _OrderRec, contract: Contract, order: Order) -> _OrderRec:
        if rec.status == "Filled":
            self._order_error(rec, 104, "Can't modify a filled order.")
            return rec
        if rec.done:
            self._order_error(rec, 105, "Order being modified does not match original order.")
            return rec
        o = rec.order
        if (order.action != o.action or order.orderType != o.orderType
                or (contract.conId or 0) != (rec.contract.conId or 0)):
            self._order_error(rec, 105, "Order being modified does not match original order.")
            return rec
        if float(order.totalQuantity) < rec.filled:
            self._order_error(rec, 201, "Order rejected - reason:quantity below filled")
            return rec
        o.lmtPrice, o.auxPrice, o.totalQuantity = order.lmtPrice, order.auxPrice, order.totalQuantity
        o.tif = order.tif or o.tif
        rec.log.append(TradeLogEntry(self.clock.now(), rec.status, "Modify", 0))
        self._status(rec)
        self._try_fill(rec)
        return rec

    def cancel(self, client: FakeIbkr, order_id: int) -> None:
        rec = self.orders.get((client.client_id, order_id))
        if rec is None:
            self.error(order_id, 135, f"Can't find order with id ={order_id}", client_ids={client.client_id})
            return
        if rec.status == "Filled":
            self._order_error(rec, 10148, f"OrderId {order_id} that needs to be cancelled can not be "
                                          "cancelled, state: Filled.")
            return
        if rec.done or rec.status == "PendingCancel":
            self._order_error(rec, 161, f"Cancel attempted when order is not in a cancellable state. "
                                        f"Order permId ={rec.perm_id}")
            return
        rec.status = "PendingCancel"
        self._status(rec)
        self._finish_cancel(rec, "")

    def _finish_cancel(self, rec: _OrderRec, reason: str) -> None:
        rec.status = "Cancelled"
        rec.done_at = self.clock.now()
        self._order_error(rec, 202, f"Order Canceled - reason:{reason}")
        self._status(rec)

    def reject_late(self, order_ref: str | None = None, code: int = 201, msg: str | None = None) -> None:
        """An asynchronous rejection of an already-acknowledged working order (an error on
        errorEvent after placeOrder returned), e.g. a permission refusal applied at the exchange
        route. Defaults to the permission text (ASSUMPTIONS FK-14). Without an orderRef it
        rejects the most recently placed working order."""
        working = self.open_orders()
        recs = [r for r in working if r.order.orderRef == order_ref] if order_ref else working[-1:]
        assert recs, f"no working order with orderRef {order_ref!r}"
        for rec in recs:
            self._reject(rec, code, msg or self.behaviour.permission_reject_text)

    def cancel_gtc_for(self, symbol: str, reason: str = "corporate action") -> None:
        """IBKR may cancel resting GTC orders on a corporate action (ASSUMPTIONS)."""
        for rec in self.open_orders():
            if rec.contract.symbol == symbol and rec.order.tif == "GTC":
                self._finish_cancel(rec, reason)

    def _status(self, rec: _OrderRec, *, times: int | None = None) -> None:
        n = times if times is not None else (2 if self.behaviour.duplicate_status else 1)
        for _ in range(n):
            self._emit({rec.client_id}, "status", rec)

    # ---------------------------------------------------------- fill engine
    def pump(self) -> None:
        if not self.upstream_ok:
            return
        for rec in list(self.orders.values()):
            if rec.done:
                continue
            if not rec.acked:
                self._ack(rec)
            else:
                self._try_fill(rec)

    def _on_advance(self, old: datetime, new: datetime) -> None:
        cal = self.clock.calendar
        # session closes crossed: DAY orders end, expirations settle
        probe = old
        while True:
            nxt_close = cal.next_close(probe)
            if nxt_close > new:
                break
            for rec in self.open_orders():
                if (rec.order.tif or "DAY") == "DAY" and rec.placed_at and rec.placed_at < nxt_close:
                    self._finish_cancel(rec, "")
            self._settle_expiring(nxt_close.astimezone(ET).date())
            probe = nxt_close + timedelta(seconds=1)
        # opens crossed: overnight exercise instructions take effect
        if self.exercise_requests and cal.next_open(old) <= new:
            self._apply_exercises()
        self.pump()

    def _quote_for_fill(self, con_id: int) -> _Quote | None:
        q = self._last_quote(con_id)
        if q is None or not (q.bid > 0 and q.ask > 0):
            return None
        return q

    def _combo_natural(self, rec: _OrderRec) -> tuple[float | None, float | None]:
        """Net per combo unit as the order's legs are written (BUY of the combo):
        (bid, ask) = (what selling the combo gets, what buying it costs)."""
        bid = ask = 0.0
        for lg in rec.contract.comboLegs:
            q = self._quote_for_fill(lg.conId)
            if q is None:
                return None, None
            r = float(lg.ratio)
            if lg.action == "BUY":
                bid += r * q.bid
                ask += r * q.ask
            else:
                bid -= r * q.ask
                ask -= r * q.bid
        return round(bid, 6), round(ask, 6)

    def _try_fill(self, rec: _OrderRec, *, quiet: bool = False) -> bool:
        if rec.done or not rec.acked or not self.upstream_ok or not self.clock.is_market_open():
            return False
        o, c = rec.order, rec.contract
        if c.secType == "BAG":
            return self._try_fill_bag(rec, quiet=quiet)
        q = self._quote_for_fill(c.conId)
        if q is None:
            return False
        otype = o.orderType
        if otype in ("STP", "STP LMT") and not rec.triggered:
            trig = (q.bid <= o.auxPrice) if o.action == "SELL" else (q.ask >= o.auxPrice)
            if not trig:
                return False
            rec.triggered = True
            rec.status = "Submitted"
            self._status(rec, times=1)
        is_limit = otype in ("LMT", "STP LMT")
        px = q.ask if o.action == "BUY" else q.bid
        if is_limit and ((o.action == "BUY" and px > o.lmtPrice + 1e-9) or (o.action == "SELL" and px < o.lmtPrice - 1e-9)):
            return False
        qty = self._next_slice(rec)
        self._execute(rec, qty, px, [(c.conId, 1.0, o.action, px)], quiet=quiet)
        return True

    def _try_fill_bag(self, rec: _OrderRec, *, quiet: bool) -> bool:
        o = rec.order
        nat_bid, nat_ask = self._combo_natural(rec)
        if nat_bid is None:
            return False
        net = nat_ask if o.action == "BUY" else nat_bid
        if o.orderType == "LMT":
            lmt = float(o.lmtPrice)
            if (o.action == "BUY" and net > lmt + 1e-9) or (o.action == "SELL" and net < lmt - 1e-9):
                return False
        legs = []
        for lg in rec.contract.comboLegs:
            qd = self._quote_for_fill(lg.conId)
            buy_leg = (lg.action == "BUY") == (o.action == "BUY")
            legs.append((lg.conId, float(lg.ratio), "BUY" if buy_leg else "SELL", qd.ask if buy_leg else qd.bid))
        qty = self._next_slice(rec)
        self._execute(rec, qty, net, legs, quiet=quiet)
        return True

    def _next_slice(self, rec: _OrderRec) -> float:
        script = self.partial_scripts.get(rec.order.orderRef)
        if script:
            return min(script.pop(0), rec.remaining)
        return rec.remaining

    def _exec_id(self) -> str:
        day = int(self.clock.now_et().strftime("%Y%m%d"))
        return f"{next(self._exec_seq):08x}.{day:08x}.01.01"

    def _commission(self, rec: _OrderRec, con_id: int, qty: float, price: float) -> float:
        b = self.behaviour
        rec.leg_qty[con_id] += qty
        rec.leg_value[con_id] += qty * price * self._mult(con_id)
        if self.instruments[con_id].contract.secType == "OPT":
            due = max(b.option_min_per_leg, b.option_commission_per_contract * rec.leg_qty[con_id])
        else:
            due = max(b.stock_min_per_order, b.stock_commission_per_share * rec.leg_qty[con_id])
            due = min(due, max(b.stock_min_per_order, b.stock_max_pct_of_value * rec.leg_value[con_id]))
        if b.entity == "IBSG":
            due *= 1 + b.gst_rate
        charge = round(due - rec.fees_charged[con_id], 4)
        rec.fees_charged[con_id] = due
        return max(0.0, charge)

    def _book(self, con_id: int, side: str, qty: float, price: float, fee: float, currency: str) -> float:
        """Update position and cash; returns realized P&L (UNSET when opening)."""
        mult = self._mult(con_id)
        signed = qty if side == "BUY" else -qty
        pos, avg = self.positions.get(con_id, [0.0, 0.0])
        self.cash[currency] -= signed * price * mult + fee
        realized = UNSET_DOUBLE
        if pos == 0 or (pos > 0) == (signed > 0):
            new = pos + signed
            avg = (abs(pos) * avg + qty * price * mult) / abs(new)
            if pos == 0:
                self._opened_on[con_id] = self.clock.now_et().date()
        else:
            closed = min(abs(pos), qty)
            per_unit = price * mult - avg
            realized = (per_unit if pos > 0 else -per_unit) * closed - fee
            self.realized[con_id] += realized
            new = pos + signed
            if abs(signed) > abs(pos):
                avg = price * mult
            if self._opened_on.get(con_id) == self.clock.now_et().date():
                self.day_trades.append(self.clock.now_et().date())
        if abs(new) < 1e-9:
            self.positions.pop(con_id, None)
        else:
            self.positions[con_id] = [new, avg]
        return realized

    def _execute(self, rec: _OrderRec, qty: float, net_price: float, legs: list, *, quiet: bool) -> None:
        now = self.clock.now()
        o = rec.order
        prev = rec.filled
        rec.filled += qty
        rec.avg_price = (prev * rec.avg_price + qty * net_price) / rec.filled
        rec.last_price = net_price
        rec.status = "Filled" if rec.remaining <= 1e-9 else rec.status
        if rec.status == "Filled":
            rec.done_at = now
        new_fills = []
        for con_id, ratio, action, px in legs:
            shares = qty * ratio
            fee = self._commission(rec, con_id, shares, px)
            cur = self.instruments[con_id].contract.currency or "USD"
            realized = self._book(con_id, action, shares, px, fee, cur)
            ex = Execution(execId=self._exec_id(), time=now, acctNumber=o.account, exchange="SMART",
                           side="BOT" if action == "BUY" else "SLD", shares=shares, price=px,
                           permId=rec.perm_id, clientId=rec.client_id, orderId=o.orderId,
                           cumQty=rec.leg_qty[con_id], avgPrice=rec.leg_value[con_id] / rec.leg_qty[con_id]
                           / self._mult(con_id), orderRef=o.orderRef)
            cr = CommissionReport(execId=ex.execId, commission=fee, currency=cur, realizedPNL=realized)
            new_fills.append(Fill(self.contract(con_id), ex, cr, now))
        if rec.contract.secType == "BAG" and self.behaviour.bag_level_execution:
            ex = Execution(execId=self._exec_id(), time=now, acctNumber=o.account, exchange="SMART",
                           side="BOT" if o.action == "BUY" else "SLD", shares=qty, price=net_price,
                           permId=rec.perm_id, clientId=rec.client_id, orderId=o.orderId,
                           cumQty=rec.filled, avgPrice=rec.avg_price, orderRef=o.orderRef)
            cr = CommissionReport(execId=ex.execId,
                                  commission=UNSET_DOUBLE if self.behaviour.bag_level_commission_unset else 0.0,
                                  currency="USD", realizedPNL=UNSET_DOUBLE)
            new_fills.append(Fill(copy.deepcopy(rec.contract), ex, cr, now))
        for fl in new_fills:
            rec.fills.append(fl)
            self.executions.append((fl, (rec.client_id, o.orderId)))
            self._emit({rec.client_id}, "exec", rec, fl)
        if not quiet:
            self._status(rec)
        for fl in new_fills:
            self._emit({rec.client_id}, "commission", rec, fl)

    def correct_execution(self, exec_id: str, *, price: float) -> Fill:
        """A correction: a new execDetails whose execId differs only after the final period."""
        fl, key = next((f, k) for f, k in self.executions if f.execution.execId == exec_id)
        head, tail = exec_id.rsplit(".", 1)
        ex = copy.copy(fl.execution)
        ex.execId = f"{head}.{int(tail) + 1:02d}"
        cid = fl.contract.conId
        if fl.contract.secType != "BAG":
            signed = ex.shares if ex.side == "BOT" else -ex.shares
            self.cash[fl.contract.currency or "USD"] -= signed * (price - ex.price) * self._mult(cid)
        ex.price = price
        cr = CommissionReport(execId=ex.execId, commission=0.0, currency=fl.commissionReport.currency,
                              realizedPNL=UNSET_DOUBLE)
        new = Fill(fl.contract, ex, cr, self.clock.now())
        self.executions.append((new, key))
        rec = self.orders.get(key) if key else None
        if rec is not None:
            rec.fills.append(new)
            self._emit({rec.client_id}, "exec", rec, new)
            self._emit({rec.client_id}, "commission", rec, new)
        return new

    def manual_trade(self, contract: Contract, action: str, qty: float, price: float) -> Fill:
        """The owner trading in TWS/mobile: clientId 0, orderId 0, no orderRef, permId 0 on the
        API execution feed (foreign to the bot)."""
        cid = contract.conId
        fee = max(self.behaviour.option_min_per_leg, self.behaviour.option_commission_per_contract * qty) \
            if self.instruments[cid].contract.secType == "OPT" else self.behaviour.stock_min_per_order
        realized = self._book(cid, action, qty, price, fee, "USD")
        ex = Execution(execId=self._exec_id(), time=self.clock.now(), acctNumber=self.account,
                       exchange="SMART", side="BOT" if action == "BUY" else "SLD", shares=qty, price=price,
                       permId=0, clientId=0, orderId=0, cumQty=qty, avgPrice=price, orderRef="")
        fl = Fill(self.contract(cid), ex, CommissionReport(ex.execId, fee, "USD", realized), self.clock.now())
        self.executions.append((fl, None))
        return fl

    def manual_order(self, contract: Contract, order: Order) -> _OrderRec:
        """A resting order placed in TWS (clientId 0). Visible through reqAllOpenOrders."""
        order = copy.copy(order)
        order.orderId = 0
        rec = _OrderRec(0, copy.deepcopy(contract), order, placed_at=self.clock.now())
        rec.order.clientId = 0
        rec.order.account = self.account
        self.orders[(0, -len(self.orders) - 1)] = rec
        self._ack(rec)
        return rec

    def cash_flow(self, amount: float, currency: str = "USD") -> None:
        """Deposit (+) or withdrawal (-): changes cash with no execution or API event
        (brief I27: the trading API does not report cash flows)."""
        self.cash[currency] += float(amount)

    def liquidate(self, contract: Contract, qty: float, price: float) -> Fill:
        """IBKR's own forced liquidation: an execution with liquidation=1, clientId 0."""
        q = self.position(contract)
        fl = self.manual_trade(contract, "SELL" if q > 0 else "BUY", qty, price)
        fl.execution.liquidation = 1
        return fl

    # ------------------------------------------------- exercise and expiry
    def request_exercise(self, contract: Contract, action: int, qty: int, account: str, override: int) -> None:
        self.exercise_requests.append(dict(con_id=contract.conId, action=action, qty=int(qty),
                                           account=account, override=override, at=self.clock.now()))

    def _intrinsic(self, con_id: int) -> tuple[float, float]:
        ins = self.instruments[con_id]
        und = self.mark(ins.underlying_con_id)
        c = ins.contract
        return (max(0.0, und - c.strike) if c.right == "C" else max(0.0, c.strike - und)), und

    def _deliver(self, con_id: int, qty: float) -> None:
        """Exercise (+qty long) or assignment (-qty short) of qty contracts."""
        ins = self.instruments[con_id]
        c = ins.contract
        mult = self._mult(con_id)
        intrinsic, _ = self._intrinsic(con_id)
        pos, avg = self.positions.get(con_id, [0.0, 0.0])
        left = pos - qty if pos > 0 else pos + qty
        if abs(left) < 1e-9:
            self.positions.pop(con_id, None)
        else:
            self.positions[con_id] = [left, avg]
        sign = 1 if pos > 0 else -1
        if ins.cash_settled:
            self.cash["USD"] += sign * qty * intrinsic * mult
            return
        shares = qty * mult * (1 if c.right == "C" else -1) * sign
        und = ins.underlying_con_id
        self.cash["USD"] -= shares * c.strike
        spos, savg = self.positions.get(und, [0.0, 0.0])
        new = spos + shares
        if abs(new) < 1e-9:
            self.positions.pop(und, None)
        else:
            self.positions[und] = [new, c.strike if spos == 0 else savg]

    def assign(self, contract: Contract, qty: int) -> None:
        """Early assignment of a short American option (never for European/cash-settled)."""
        ins = self.instruments[contract.conId]
        if ins.european:
            raise ValueError("European-style options are not assigned early")
        self._deliver(contract.conId, qty)

    def _apply_exercises(self) -> None:
        for req in self.exercise_requests:
            if req["action"] == 1 and self.position(req["con_id"]) > 0:
                self._deliver(req["con_id"], min(req["qty"], self.position(req["con_id"])))
        self.exercise_requests = [r for r in self.exercise_requests if r["action"] == 2]

    def _settle_expiring(self, day: date) -> None:
        tag = day.strftime("%Y%m%d")
        lapse = {r["con_id"] for r in self.exercise_requests if r["action"] == 2}
        for cid in [c for c in list(self.positions) if self.instruments[c].contract.secType == "OPT"]:
            c = self.instruments[cid].contract
            if c.lastTradeDateOrContractMonth != tag:
                continue
            intrinsic, _ = self._intrinsic(cid)
            qty = self.position(cid)
            if intrinsic >= 0.01 and not (qty > 0 and cid in lapse):  # OCC exercise by exception
                self._deliver(cid, abs(qty))
            else:
                self.positions.pop(cid, None)
        self.exercise_requests = [r for r in self.exercise_requests
                                  if self.instruments[r["con_id"]].contract.lastTradeDateOrContractMonth != tag]

    # ------------------------------------------------------------ what-if
    def what_if(self, contract: Contract, order: Order) -> OrderState:
        before = self.margin_model(self, self.positions)
        nl = self.net_liquidation()
        sim = {k: list(v) for k, v in self.positions.items()}
        rec = _OrderRec(0, contract, order)
        commission = 0.0
        for cid, ratio, action in self._leg_actions(rec):
            q = self._quote_for_fill(cid)
            px = (q.ask if action == "BUY" else q.bid) if q else self.mark(cid)
            n = float(order.totalQuantity) * ratio
            pos = sim.setdefault(cid, [0.0, px * self._mult(cid)])
            pos[0] += n if action == "BUY" else -n
            commission += self._commission(rec, cid, n, px)
        after = self.margin_model(self, sim)
        return OrderState(
            status="PreSubmitted",
            initMarginBefore=_f(before[0]), maintMarginBefore=_f(before[1]), equityWithLoanBefore=_f(nl),
            initMarginChange=_f(after[0] - before[0]), maintMarginChange=_f(after[1] - before[1]),
            equityWithLoanChange=_f(-commission),
            initMarginAfter=_f(after[0]), maintMarginAfter=_f(after[1]), equityWithLoanAfter=_f(nl - commission),
            commission=round(commission, 2), minCommission=UNSET_DOUBLE, maxCommission=UNSET_DOUBLE,
            commissionCurrency="USD", warningText="")


def default_margin(gw: FakeGateway, positions: dict[int, list[float]]) -> tuple[float, float]:
    """Synthetic margin (not IBKR's model): per underlying, the worst loss of every
    position in it when the underlying moves within +/-50% (initial) or +/-25%
    (maintenance), evaluated at expiry intrinsic for options. Long stock alone gives
    50% / 25%, like Reg T; a defined-risk spread gives its width minus net premium."""
    groups: dict[int, list[tuple[int, float]]] = defaultdict(list)
    for cid, (qty, _avg) in positions.items():
        if not qty:
            continue
        ins = gw.instruments[cid]
        groups[ins.underlying_con_id or cid].append((cid, qty))
    init = maint = 0.0
    for und, items in groups.items():
        s0 = gw.mark(und)
        strikes = [gw.instruments[c].contract.strike for c, _ in items if gw.instruments[c].contract.secType == "OPT"]

        def loss(span: float, *, _items=items, _s0=s0, _strikes=strikes) -> float:
            grid = [_s0 * (1 + span * k / 10) for k in range(-10, 11)] + [k for k in _strikes
                                                                         if abs(k - _s0) <= span * _s0]
            worst = 0.0
            for s in grid:
                pnl = 0.0
                for cid, qty in _items:
                    c = gw.instruments[cid].contract
                    if c.secType == "OPT":
                        iv = max(0.0, s - c.strike) if c.right == "C" else max(0.0, c.strike - s)
                        pnl += qty * gw._mult(cid) * (iv - gw.mark(cid))
                    else:
                        pnl += qty * (s - _s0)
                worst = min(worst, pnl)
            return -worst

        init += loss(0.5)
        maint += loss(0.25)
    return round(init, 2), round(maint, 2)


class _FakeClient:
    """The ib_async.Client subset the adapter touches: reqIds, one account summary."""

    def __init__(self, ib: FakeIbkr):
        self._ib = ib
        self._next_req = 9000
        self.active_summaries: set[int] = set()
        self.multi_requests: list[tuple] = []    # reqAccountUpdatesMulti calls, in order
        self.multi_cancels: list[int] = []       # cancelAccountUpdatesMulti request ids
        from tests.ibkr_mini_fake import Conn

        self.conn = Conn()                   # ib_async Client.conn: every API byte goes through sendMsg

    @property
    def clientId(self) -> int:              # ib_async: Client.clientId of this socket
        return self._ib.client_id

    def getReqId(self) -> int:
        self._next_req += 1
        return self._next_req

    def reqAccountUpdates(self, subscribe: bool, acctCode: str) -> None:
        self._ib._require()
        if not subscribe:
            self._ib.account_subscribed = False

    def reqAccountSummary(self, reqId: int, groupName: str, tags: str) -> None:
        """Rows arrive as the real decoder dispatches them: wrapper.accountSummary(reqId, ...)
        then wrapper.accountSummaryEnd(reqId), looked up by name at call time."""
        ib = self._ib
        ib._require()
        ib.summary_requests += 1
        if len(self.active_summaries) >= 2:  # IBKR: at most two live summary subscriptions
            ib._deliver("error", reqId, 322, "Maximum number of account summary requests exceeded", None)
            ib.wrapper._endReq(reqId)        # ib_async's error() ends that request's future
            return
        self.active_summaries.add(reqId)
        if ib.gateway.behaviour.account_summary_unanswered:
            return
        for row in ib.gateway.summary_rows():
            ib.wrapper.accountSummary(reqId, row.account, row.tag, row.value, row.currency)
        ib.wrapper.accountSummaryEnd(reqId)

    def cancelAccountSummary(self, reqId: int) -> None:
        self.active_summaries.discard(reqId)

    def reqAccountUpdatesMulti(self, reqId: int, account: str, modelCode: str, ledgerAndNLV: bool) -> None:
        """Risk 29 Dec 2026 spend proof: the request-scoped Multi answers on its own reqId
        with the pinned account's rows (model "") then accountUpdateMultiEnd(reqId). The
        real gateway also sends SettledCashByDate-S, sent here as a twin of each
        SettledCashByDate row. https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates"""
        ib = self._ib
        ib._require()
        self.multi_requests.append((reqId, account, modelCode, ledgerAndNLV))
        b = ib.gateway.behaviour
        for row in ib.gateway.account_rows():
            for tag in ((row.tag, f"{row.tag}-S") if row.tag == "SettledCashByDate" else (row.tag,)):
                ib.wrapper.accountUpdateMulti(reqId, row.account, "", tag, row.value, row.currency)
        if b.multi_foreign_account is not None:
            ib.wrapper.accountUpdateMulti(reqId, b.multi_foreign_account, "", "$LEDGER-CashBalance", "1.00", "USD")
        if b.multi_end:
            ib.wrapper.accountUpdateMultiEnd(reqId)

    def cancelAccountUpdatesMulti(self, reqId: int) -> None:
        self.multi_cancels.append(reqId)


class _FakeWrapper:
    """ib_async.Wrapper subset: startReq/_endReq futures per reqId, the summary callbacks
    as in ib_async 2.1.0 (which drop the reqId before emitting the event), and the legacy
    stream callbacks updateAccountValue / accountDownloadEnd / updateAccountTime."""

    def __init__(self, ib: "FakeIbkr | None" = None) -> None:
        self.futures: dict[object, asyncio.Future] = {}
        self.ib = ib
        self.acctSummary: dict[tuple, AccountValue] = {}

    def startReq(self, key: object, contract: object = None, container: object = None) -> asyncio.Future:
        fut = asyncio.get_running_loop().create_future()
        self.futures[key] = fut
        return fut

    def _endReq(self, key: object) -> None:
        fut = self.futures.pop(key, None)
        if fut is not None and not fut.done():
            fut.set_result(None)

    end = _endReq

    def accountSummary(self, _reqId: int, account: str, tag: str, value: str, currency: str) -> None:
        v = AccountValue(account, tag, value, currency, "")
        self.acctSummary[(account, tag, currency)] = v
        if self.ib is not None:
            self.ib.accountSummaryEvent.emit(v)

    def accountSummaryEnd(self, reqId: int) -> None:
        self._endReq(reqId)

    def updateAccountValue(self, tag: str, val: str, currency: str, account: str) -> None:
        if self.ib is not None:
            self.ib.accountValueEvent.emit(AccountValue(account, tag, val, currency, ""))

    def accountDownloadEnd(self, _account: str) -> None:
        pass

    def orderStatus(self, orderId, status, filled, remaining, avgFillPrice, permId, parentId=0,  # noqa: N803
                    lastFillPrice=0.0, clientId=0, whyHeld="", mktCapPrice=0.0) -> None:
        pass   # the Trade is synced from the gateway record by _deliver

    def updateAccountTime(self, _timestamp: str) -> None:
        pass


async def _never() -> None:
    """A request the Gateway never answers (the caller's timeout must end it)."""
    await asyncio.get_running_loop().create_future()


class FakeIbkr:
    """One API connection. Same surface as the IbApi subset of ib_async.IB."""

    def __init__(self, gateway: FakeGateway):
        self.gateway = gateway
        self.client_id = -1
        self.readonly = False
        self._connected = False
        self._next_id = 1
        self._trades: dict[tuple[int, int], Trade] = {}
        self._fills: dict[str, Fill] = {}
        self._mdt = 1
        self._subscriptions: dict[int, Ticker] = {}
        self._msg_times: list[float] = []
        self._hist_log: list[tuple[datetime, tuple, int]] = []
        self.errorEvent = Event("errorEvent")
        self.connectedEvent = Event("connectedEvent")
        self.disconnectedEvent = Event("disconnectedEvent")
        self.orderStatusEvent = Event("orderStatusEvent")
        self.openOrderEvent = Event("openOrderEvent")
        self.positionEvent = Event("positionEvent")
        self.updatePortfolioEvent = Event("updatePortfolioEvent")
        self.newOrderEvent = Event("newOrderEvent")
        self.execDetailsEvent = Event("execDetailsEvent")
        self.commissionReportEvent = Event("commissionReportEvent")
        self.accountValueEvent = Event("accountValueEvent")
        self.accountSummaryEvent = Event("accountSummaryEvent")
        self.summary_requests = 0
        self.wrapper = _FakeWrapper(self)
        self.errors: list[tuple[int, int, str]] = []  # every error delivered, for assertions
        # Account-updates subscription, as on the real Gateway: ib_async subscribes inside
        # connectAsync, and a second subscribe gets no accountDownloadEnd (Phase B finding).
        self.account_subscribed = False
        self.account_requests = 0
        self._frozen_rows: list[AccountValue] = []
        self._streamed: dict[tuple[str, str, str], str] = {}   # last value sent per row
        self.client = _FakeClient(self)

    # ---------------------------------------------------------- plumbing
    def _require(self) -> None:
        if not self._connected:
            raise ConnectionError("Not connected")
        lim = self.gateway.behaviour.message_rate_limit
        if lim is not None:
            now = self.gateway.clock.now().timestamp()
            self._msg_times = [t for t in self._msg_times if now - t < 1.0] + [now]
            if len(self._msg_times) > lim:
                self._deliver("error", -1, 100, "Max rate of messages per second has been exceeded:max=50", None)
                if self.gateway.behaviour.disconnect_on_rate_violation:
                    self._drop()
                raise ConnectionError("disconnected: message rate exceeded")

    async def _io(self) -> None:
        self._require()
        await asyncio.sleep(0)
        self.gateway.pump()
        if self.account_subscribed and not self.gateway.behaviour.account_stream_frozen:
            self._stream()
            self._heartbeat()

    def _heartbeat(self) -> None:
        if not self.gateway.behaviour.account_time_heartbeat:
            return
        stamp = self.gateway.clock.now_et().strftime("%H:%M")
        if getattr(self, "_last_beat", None) != stamp or not self._streamed_beat:
            self._last_beat, self._streamed_beat = stamp, True
            self.wrapper.updateAccountTime(stamp)

    def _stream(self) -> None:
        """The legacy account stream: changed values only, through the raw wrapper callback."""
        for row in self.gateway.account_rows():
            key = (row.account, row.tag, row.currency)
            if self._streamed.get(key) != row.value:
                self._streamed[key] = row.value
                self.wrapper.updateAccountValue(row.tag, row.value, row.currency, row.account)

    def _trade_for(self, rec: _OrderRec) -> Trade:
        key = (rec.client_id, rec.order.orderId) if rec.client_id else (0, id(rec))
        tr = self._trades.get(key)
        if tr is None:
            tr = Trade(contract=copy.deepcopy(rec.contract), order=copy.copy(rec.order),
                       orderStatus=OrderStatus(orderId=rec.order.orderId), fills=[], log=[])
            self._trades[key] = tr
        self._sync_trade(tr, rec)
        return tr

    def _sync_trade(self, tr: Trade, rec: _OrderRec) -> None:
        st = tr.orderStatus
        st.orderId, st.status, st.filled, st.remaining = rec.order.orderId, rec.status, rec.filled, rec.remaining
        st.avgFillPrice, st.lastFillPrice, st.permId = rec.avg_price, rec.last_price, rec.perm_id
        st.clientId, st.whyHeld = rec.client_id, rec.why_held
        tr.order.permId, tr.order.clientId = rec.perm_id, rec.client_id
        tr.order.lmtPrice, tr.order.auxPrice = rec.order.lmtPrice, rec.order.auxPrice
        tr.order.totalQuantity, tr.order.account = rec.order.totalQuantity, rec.order.account
        for entry in rec.log:
            if entry not in tr.log:
                tr.log.append(entry)

    def _deliver(self, event: str, *args) -> None:
        if not self._connected:
            return
        if event == "error":
            req_id, code, msg, contract = args
            self.errors.append((req_id, code, msg))
            self.errorEvent.emit(req_id, code, msg, contract)
        elif event == "status":
            rec = args[0]
            # the raw server message first (ib_async: decoder -> wrapper.orderStatus)
            self.wrapper.orderStatus(rec.order.orderId, rec.status, rec.filled, rec.remaining, rec.avg_price,
                                     rec.perm_id, 0, rec.last_price, rec.client_id, rec.why_held, 0.0)
            tr = self._trade_for(rec)
            self.orderStatusEvent.emit(tr)
        elif event == "exec":
            rec, fl = args
            tr = self._trade_for(rec)
            if fl not in tr.fills:
                tr.fills.append(fl)
            self._fills[fl.execution.execId] = fl
            self.execDetailsEvent.emit(tr, fl)
        elif event == "commission":
            rec, fl = args
            tr = self._trade_for(rec)
            self.commissionReportEvent.emit(tr, fl, fl.commissionReport)

    def _drop(self) -> None:
        if self._connected:
            self._connected = False
            if self in self.gateway.clients:
                self.gateway.clients.remove(self)
            self.disconnectedEvent.emit()

    # -------------------------------------------------------- connection
    async def connectAsync(self, host: str = "127.0.0.1", port: int = 7497, clientId: int = 1,
                           timeout: float = 4, readonly: bool = False, account: str = "", **_kw) -> FakeIbkr:
        gw = self.gateway
        if not gw.accepting_connections:
            self.errors.append((-1, 502, "Couldn't connect to TWS."))
            self.errorEvent.emit(-1, 502, "Couldn't connect to TWS. Confirm that API is enabled.", None)
            raise ConnectionRefusedError(f"Connect call failed ('{host}', {port})")
        conn = self.client.conn              # TCP up; ib_async sends the API handshake first
        conn.open = True
        conn.sendMsg(b"API\0\0\0\0\tv100..176")   # ib_async framing: API\0 + len + versions
        if not conn.open:
            raise TimeoutError("apiStart not received (synthetic)")
        if any(c.client_id == clientId for c in gw.clients):
            self.errors.append((-1, 326, "client id in use"))
            self.errorEvent.emit(-1, 326, "Unable to connect as the client id is already in use. "
                                          "Retry with a unique client id.", None)
            raise ConnectionError("API connection failed: clientId already in use")
        self.client_id, self.readonly, self._connected = clientId, readonly, True
        gw.clients.append(self)
        self.client.host, self.client.port = host, int(port)   # ib_async Client.connectAsync records both
        self._next_id = max(gw.max_order_id[clientId] + 1, 1)  # nextValidId
        for code, msg in CONNECT_NOTICES:
            self._deliver("error", -1, code, msg, None)
        # Startup fetch (ib_async default fetchFields): positions, open + completed orders,
        # account updates, executions.
        for rec in gw.orders.values():
            if rec.client_id == clientId and (not rec.done or self._is_today(rec.done_at)):
                self._trade_for(rec)
        for fl in self._executions_today():
            self._fills[fl.execution.execId] = fl
        for row in self._positions():   # LR7: connectAsync always runs reqPositionsAsync (ib.py 2056)
            self.positionEvent.emit(row)
        # ib_async connectAsync: reqAccountUpdatesAsync(account) when one account is known.
        if account or len(gw.managed) == 1:
            self.account_subscribed = True
        self._frozen_rows = list(gw.account_rows()) if self.account_subscribed else []
        self._streamed = {}
        self._streamed_beat = False
        if self.account_subscribed:
            self._stream()
            self._heartbeat()
            self.wrapper.accountDownloadEnd(account or gw.managed[0])
        self.connectedEvent.emit()
        await asyncio.sleep(0)
        gw.pump()
        return self

    def connect(self, *args, **kw):  # sync convenience
        return asyncio.run(self.connectAsync(*args, **kw))

    def disconnect(self) -> None:
        self.client.conn.open = False
        self._drop()

    def isConnected(self) -> bool:
        return self._connected

    def managedAccounts(self) -> list[str]:
        self._require()
        return list(self.gateway.managed)

    async def reqCurrentTimeAsync(self) -> datetime:
        await self._io()
        return self.gateway.clock.now()

    # ------------------------------------------------------------ account
    async def accountSummaryAsync(self, account: str = "") -> list[AccountValue]:
        await self._io()
        rows = self.gateway.account_rows()
        if self.gateway.behaviour.summary_ledger_all:
            from stock_agent.ibkr.client import ACCOUNT_SUMMARY_TAGS

            tags = set(ACCOUNT_SUMMARY_TAGS.split(","))
            rows = [r for r in rows if r.tag in tags] + [
                AccountValue("All", r.tag, r.value, r.currency, "") for r in rows if r.tag.startswith("$LEDGER-")]
        return [r for r in rows if not account or r.account == account]

    async def reqAccountUpdatesAsync(self, account: str = "") -> None:
        await self._io()
        self.account_requests += 1
        if self.account_subscribed and self.gateway.behaviour.account_resubscribe_unanswered:
            await _never()  # already subscribed: no second accountDownloadEnd
        self.account_subscribed = True
        for row in self.gateway.account_rows():
            if not account or row.account == account:
                self.accountValueEvent.emit(row)

    def accountValues(self, account: str = "") -> list[AccountValue]:
        self._require()
        rows = self._frozen_rows if self.gateway.behaviour.account_stream_frozen else self.gateway.account_rows()
        return [r for r in rows if not account or r.account == account]

    def accountSummary(self, account: str = "") -> list[AccountValue]:
        return self.accountValues(account)

    def _positions(self, account: str = "") -> list[Position]:
        gw = self.gateway
        return [Position(gw.account, gw.contract(cid), q, avg) for cid, (q, avg) in gw.positions.items()
                if q and (not account or account == gw.account)]

    async def reqPositionsAsync(self) -> list[Position]:
        await self._io()
        rows = self._positions()
        for row in rows:        # LR7: ib_async 2.1.0 wrapper.position emits each request row
            self.positionEvent.emit(row)
        return rows

    def positions(self, account: str = "") -> list[Position]:
        self._require()
        return self._positions(account)

    def portfolio(self, account: str = "") -> list[PortfolioItem]:
        self._require()
        gw = self.gateway
        out = []
        for p in self._positions(account):
            cid, mult = p.contract.conId, gw._mult(p.contract.conId)
            mp = gw.mark(cid)
            mv = p.position * mp * mult
            out.append(PortfolioItem(p.contract, p.position, mp, mv, p.avgCost,
                                     mv - p.position * p.avgCost, gw.realized.get(cid, 0.0), gw.account))
        return out

    # ------------------------------------------------------------ orders
    def placeOrder(self, contract: Contract, order: Order) -> Trade:
        self._require()
        if not order.orderId:
            order.orderId = self._next_id
            self._next_id += 1
        else:
            self._next_id = max(self._next_id, order.orderId + 1)
        new = (self.client_id, order.orderId) not in self.gateway.orders
        rec = self.gateway.place(self, contract, order)
        tr = self._trade_for(rec)
        if new:
            tr.log.insert(0, TradeLogEntry(self.gateway.clock.now(), "PendingSubmit", "", 0))
            self.newOrderEvent.emit(tr)
        return tr

    def cancelOrder(self, order: Order, manualCancelOrderTime: str = "") -> None:
        self._require()
        self.gateway.cancel(self, order.orderId)

    RaiseRequestErrors: bool = False  # ib_async default: a failed request resolves empty

    async def whatIfOrderAsync(self, contract: Contract, order: Order) -> OrderState | list:
        """ib_async 2.1.0: copies the order, sets whatIf=True and sends it under a fresh
        reqId; the answer is the OrderState from openOrder. On an error for that reqId the
        request ends empty ([]) unless RaiseRequestErrors, and the error is on errorEvent.
        Nothing is ever transmitted (no order record on the gateway)."""
        await self._io()
        gw = self.gateway
        wi = copy.copy(order)
        wi.whatIf = True
        self._req_seq = getattr(self, "_req_seq", 10_000) + 1
        req_id = self._req_seq
        family, _need = gw.option_strategy(contract, wi)
        gw.what_if_requests.append({"req_id": req_id, "family": family, "whatIf": wi.whatIf,
                                    "account": wi.account, "contract": copy.deepcopy(contract)})
        fault = gw.behaviour.what_if_fault.get(family)
        if fault == "timeout":
            await asyncio.Event().wait()   # never answered; the caller's timeout decides
        problem = (322, "Error processing request: what-if preview unavailable") if fault == "error" else None
        if problem is None:
            problem = gw._permission_problem(_OrderRec(self.client_id, contract, wi))
        if problem is not None:
            code, msg = problem
            gw.error(req_id, code, msg, contract, client_ids={self.client_id})
            if self.RaiseRequestErrors:
                raise RequestError(req_id, code, msg)
            return []
        return gw.what_if(contract, wi)

    def trades(self) -> list[Trade]:
        self._require()
        self._refresh_trades()
        return list(self._trades.values())

    def openTrades(self) -> list[Trade]:
        return [t for t in self.trades() if not t.isDone()]

    def _refresh_trades(self) -> None:
        for rec in self.gateway.orders.values():
            key = (rec.client_id, rec.order.orderId) if rec.client_id else (0, id(rec))
            if key in self._trades:
                self._sync_trade(self._trades[key], rec)

    async def reqOpenOrdersAsync(self) -> list[Trade]:
        # ib_async 2.1.0 returns Trades (wrapper.openOrder appends the trade to the results)
        await self._io()
        return [self._trade_for(r) for r in self.gateway.open_orders() if r.client_id == self.client_id]

    async def reqAllOpenOrdersAsync(self) -> list[Trade]:
        await self._io()
        return [self._trade_for(r) for r in self.gateway.open_orders()]

    async def reqCompletedOrdersAsync(self, apiOnly: bool = True) -> list[Trade]:
        await self._io()
        if self.gateway.behaviour.completed_orders_unanswered:
            self._deliver("error", -1, 321, "Error validating request: read-only API", None)
            await _never()
        recs = [r for r in self.gateway.orders.values() if r.done and self._is_today(r.done_at)
                and (r.client_id or not apiOnly)]
        return [self._trade_for(r) for r in recs]

    def _is_today(self, when: datetime | None) -> bool:
        if when is None:
            return False
        midnight = datetime.combine(self.gateway.clock.now_et().date(), time(0), tzinfo=ET)
        return when >= midnight

    def _executions_today(self) -> list[Fill]:
        gw = self.gateway
        fills = [f for f, _ in gw.executions]
        if gw.behaviour.executions_since_midnight:
            fills = [f for f in fills if self._is_today(f.time)]
        return fills

    async def reqExecutionsAsync(self, execFilter: ExecutionFilter | None = None) -> list[Fill]:
        await self._io()
        flt = execFilter or ExecutionFilter()
        out = []
        for fl in self._executions_today():
            ex = fl.execution
            if flt.clientId and ex.clientId != flt.clientId:
                continue
            if flt.acctCode and ex.acctNumber != flt.acctCode:
                continue
            if flt.symbol and fl.contract.symbol != flt.symbol:
                continue
            if flt.secType and fl.contract.secType != flt.secType:
                continue
            if flt.side and ex.side != flt.side:
                continue
            if flt.time:
                since = datetime.strptime(flt.time[:17], "%Y%m%d-%H:%M:%S").replace(tzinfo=UTC)
                if ex.time < since:
                    continue
            self._fills[ex.execId] = fl
            out.append(fl)
        return out

    def fills(self) -> list[Fill]:
        self._require()
        return list(self._fills.values())

    def executions(self) -> list[Execution]:
        return [f.execution for f in self.fills()]

    def exerciseOptions(self, contract: Contract, exerciseAction: int, exerciseQuantity: int,
                        account: str, override: int) -> None:
        self._require()
        if self.readonly:
            self._deliver("error", -1, 321, "The API interface is currently in Read-Only mode.", contract)
            return
        self.gateway.request_exercise(contract, exerciseAction, exerciseQuantity, account, override)

    # --------------------------------------------------------- contracts
    def _matches(self, want: Contract) -> list[_Instrument]:
        gw = self.gateway
        if want.conId:
            ins = gw.instruments.get(want.conId)
            return [ins] if ins else []
        out = []
        for ins in gw.instruments.values():
            c = ins.contract
            if want.secType and c.secType != want.secType:
                continue
            if want.symbol and c.symbol != want.symbol:
                continue
            if want.currency and c.currency != want.currency:
                continue
            if want.primaryExchange and c.primaryExchange != want.primaryExchange:
                continue
            if want.localSymbol and c.localSymbol.replace(" ", "") != want.localSymbol.replace(" ", ""):
                continue
            if c.secType == "OPT":
                if want.lastTradeDateOrContractMonth and not c.lastTradeDateOrContractMonth.startswith(
                        want.lastTradeDateOrContractMonth):
                    continue
                if want.strike and c.strike != float(want.strike):
                    continue
                if want.right and c.right != want.right[0].upper():
                    continue
                if want.tradingClass and c.tradingClass != want.tradingClass:
                    continue
            out.append(ins)
        return out

    async def qualifyContractsAsync(self, *contracts: Contract, returnAll: bool = False) -> list:
        await self._io()
        out: list = []
        for want in contracts:
            if want.secType == "BAG":
                out.append(want)
                continue
            hits = self._matches(want)
            if len(hits) == 1:
                src = hits[0].contract
                for name in ("secType", "conId", "symbol", "lastTradeDateOrContractMonth", "strike", "right",
                             "multiplier", "primaryExchange", "currency", "localSymbol", "tradingClass"):
                    setattr(want, name, getattr(src, name))
                if not want.exchange:
                    want.exchange = src.exchange
                out.append(want)
            elif not hits:
                self._deliver("error", -1, 200, "No security definition has been found for the request", want)
                out.append(None)
            else:
                self._deliver("error", -1, 200, f"The contract description specified for {want.symbol} is "
                                                "ambiguous", want)
                out.append([copy.copy(h.contract) for h in hits] if returnAll else None)
        return out

    def _hours(self, *, liquid: bool) -> str:
        cal = self.gateway.clock.calendar
        today = self.gateway.clock.now_et().date()
        parts = []
        for k in range(7):
            d = today + timedelta(days=k)
            s = cal.session(d)
            tag = d.strftime("%Y%m%d")
            if s is None:
                parts.append(f"{tag}:CLOSED")
                continue
            o = s.open.astimezone(ET) if liquid else datetime.combine(d, time(4), tzinfo=ET)
            c = s.close.astimezone(ET) if liquid else datetime.combine(d, time(20), tzinfo=ET)
            parts.append(f"{tag}:{o:%H%M}-{tag}:{c:%H%M}")
        return ";".join(parts)

    async def reqContractDetailsAsync(self, contract: Contract) -> list[ContractDetails]:
        await self._io()
        if getattr(contract, "symbol", "") in self.gateway.behaviour.contract_details_unanswered:
            await _never()
        hits = self._matches(contract)
        if not hits:
            self._deliver("error", -1, 200, "No security definition has been found for the request", contract)
        out = []
        for ins in hits:
            c = ins.contract
            out.append(ContractDetails(
                contract=copy.copy(c), marketName=c.tradingClass, minTick=ins.min_tick,
                orderTypes="LMT,MKT,STP,STP LMT", validExchanges="SMART,CBOE,NASDAQ",
                underConId=ins.underlying_con_id, longName=ins.long_name, timeZoneId="US/Eastern",
                tradingHours=self._hours(liquid=False), liquidHours=self._hours(liquid=True),
                underSymbol=c.symbol, underSecType="IND" if ins.cash_settled else "STK",
                realExpirationDate=c.lastTradeDateOrContractMonth))
        return out

    async def reqSecDefOptParamsAsync(self, underlyingSymbol: str, futFopExchange: str,
                                      underlyingSecType: str, underlyingConId: int) -> list[OptionChain]:
        await self._io()
        by_class: dict[str, tuple[set, set]] = defaultdict(lambda: (set(), set()))
        for ins in self.gateway.instruments.values():
            c = ins.contract
            if c.secType == "OPT" and ins.underlying_con_id == underlyingConId:
                exps, strikes = by_class[c.tradingClass]
                exps.add(c.lastTradeDateOrContractMonth)
                strikes.add(c.strike)
        out = []
        for exchange in ("SMART", "CBOE"):  # docs: one entry per exchange
            for tc, (exps, strikes) in sorted(by_class.items()):
                out.append(OptionChain(exchange, underlyingConId, tc, "100", sorted(exps), sorted(strikes)))
        return out

    # -------------------------------------------------------- market data
    def reqMarketDataType(self, marketDataType: int) -> None:
        self._require()
        if marketDataType not in (1, 2, 3, 4):
            raise ValueError(marketDataType)
        self._mdt = marketDataType

    def _snapshot(self, contract: Contract) -> Ticker:
        gw, b = self.gateway, self.gateway.behaviour
        ins = gw.instruments.get(contract.conId)
        t = Ticker(contract=contract, time=gw.clock.now())
        if ins is None:
            self._deliver("error", -1, 200, "No security definition has been found for the request", contract)
            return t
        is_opt = ins.contract.secType == "OPT"
        sec = ins.contract.secType
        live_ok = b.opra_realtime if is_opt else (b.index_realtime if sec == "IND" else b.stock_realtime)
        wants_delayed = self._mdt in (3, 4)
        if live_ok:
            served, q = (2 if (self._mdt in (2, 4) and not gw.clock.is_market_open()) else 1), gw._last_quote(ins.contract.conId)
        elif wants_delayed and b.delayed_enabled:
            served, q = (4 if self._mdt == 4 and not gw.clock.is_market_open() else 3), gw._last_quote(
                ins.contract.conId, delayed=True)
        else:
            self._deliver("error", -1, 354, "Requested market data is not subscribed.", contract)
            return t
        t.marketDataType = served
        t.minTick = ins.min_tick
        if q is not None:
            t.bid = q.bid if q.bid > 0 else b.empty_quote_value
            t.ask = q.ask if q.ask > 0 else b.empty_quote_value
            t.last, t.time = q.last, q.at if served in (3, 4) else gw.clock.now()
        else:
            t.bid = t.ask = b.empty_quote_value
        if is_opt and contract.conId in gw.greeks:
            und_live = b.stock_realtime or wants_delayed
            if und_live:
                t.modelGreeks = copy.copy(gw.greeks[contract.conId])
            else:
                self._deliver("error", -1, 10090, "Part of requested market data is not subscribed.", contract)
        return t

    async def reqTickersAsync(self, *contracts: Contract, regulatorySnapshot: bool = False) -> list[Ticker]:
        await self._io()
        return [self._snapshot(c) for c in contracts]

    def reqMktData(self, contract: Contract, genericTickList: str = "", snapshot: bool = False,
                   regulatorySnapshot: bool = False, mktDataOptions=None) -> Ticker:
        self._require()
        t = self._snapshot(contract)
        if not snapshot:
            self._subscriptions[contract.conId] = t
        return t

    def cancelMktData(self, contract: Contract) -> None:
        self._subscriptions.pop(contract.conId, None)

    async def reqHistoricalDataAsync(self, contract: Contract, endDateTime="", durationStr: str = "1 Y",
                                     barSizeSetting: str = "1 day", whatToShow: str = "TRADES",
                                     useRTH: bool = True, formatDate: int = 1, keepUpToDate: bool = False,
                                     chartOptions=None, timeout: float = 60) -> list[BarData]:
        await self._io()
        now = self.gateway.clock.now()
        key = (contract.conId, str(endDateTime), durationStr, barSizeSetting, whatToShow, useRTH)
        weight = 2 if whatToShow == "BID_ASK" else 1
        log = [e for e in self._hist_log if now - e[0] < timedelta(minutes=10)]
        same_contract = [e for e in log if e[1][0] == contract.conId and e[1][4] == whatToShow
                         and now - e[0] < timedelta(seconds=2)]
        violation = (
            any(e[1] == key and now - e[0] < timedelta(seconds=15) for e in log)
            or sum(e[2] for e in same_contract) + weight > 5
            or sum(e[2] for e in log) + weight > 60
        )
        self._hist_log = log + [(now, key, weight)]
        if violation:
            self._deliver("error", -1, 162, "Historical Market Data Service error message:pacing violation", contract)
            return []
        return list(self.gateway.bars.get((contract.conId, whatToShow), []))


# ---------------------------------------------------------------- builders
def bag(symbol: str, legs: list[tuple[Contract, int, str]]) -> Contract:
    """A BAG contract from (option contract, ratio, BUY|SELL) legs."""
    return Contract(secType="BAG", symbol=symbol, exchange="SMART", currency="USD",
                    comboLegs=[ComboLeg(conId=c.conId, ratio=r, action=a, exchange="SMART") for c, r, a in legs])


def limit_order(action: str, qty: float, price: float, *, ref: str = "", tif: str = "DAY") -> Order:
    return Order(action=action, totalQuantity=qty, orderType="LMT", lmtPrice=price, tif=tif, orderRef=ref)


def stop_order(action: str, qty: float, stop: float, *, ref: str = "", tif: str = "GTC") -> Order:
    return Order(action=action, totalQuantity=qty, orderType="STP", auxPrice=stop, tif=tif, orderRef=ref)


def is_info(code: int) -> bool:
    return code in INFO_CODES


__all__ = [
    "CONNECT_NOTICES", "Event", "FakeGateway", "FakeIbkr", "IbkrBehaviour", "bag", "default_margin",
    "is_info", "limit_order", "occ_local_symbol", "stop_order",
]



def client_kwargs(gw: FakeGateway, config: object) -> dict[str, object]:
    """Store kwargs for IbkrClient over this gateway: broker_execution's persistent id map when
    present, else a memory map flagged persistent and kept on the gateway so it survives the
    client "restart" (a process restart keeps the sqlite file). Without a persistent map the
    client refuses writes by design."""
    store = getattr(gw, "_client_order_store", None)
    if store is None:
        try:
            from stock_agent.ibkr.orders_store import make_order_store  # type: ignore[attr-defined]
            store = make_order_store(config)
        except ImportError:
            from stock_agent.ibkr.ports import MemoryOrderStore

            class _DiskLikeStore(MemoryOrderStore):
                persistent = True

            store = _DiskLikeStore()
        gw._client_order_store = store
    # the client's local (NTP) clock is the simulated clock: the gateway reports the same time
    # unless a test skews it, whatever import order the world fixture's datetime patch saw
    return {"order_store": store, "clock": gw.clock.now}


def skip_settle(client: object) -> None:
    """The adapter waits SETTLE_S after an execution/commission callback before it sends a
    permit summary; here the wait advances the session's monotonic clock instead of
    sleeping (same as the mini fake's skip_clock)."""
    sess = getattr(client, "session", None)
    if sess is None or not hasattr(client, "_settle_sleep") or getattr(client, "_skip_settle", False):
        return
    real = sess._mono
    client._skip_settle, client._skip = True, 0.0  # type: ignore[attr-defined]
    sess._mono = lambda: real() + client._skip  # type: ignore[attr-defined]

    async def settle(seconds: float) -> None:
        client._skip += seconds  # type: ignore[attr-defined]
    client._settle_sleep = settle  # type: ignore[attr-defined]
    # the reqCurrentTime spacing (CLOCK_SPACING_S) waits on its own skipped clock, not the
    # session's, so no account or heartbeat age moves (as test_ibkr_equity.clock_spacing)
    client._clock_skip = 0.0  # type: ignore[attr-defined]
    pin_clock_round_trip(client, real, lambda: client._clock_skip)  # type: ignore[attr-defined]

    async def clock_wait(seconds: float) -> None:
        client._clock_skip += seconds  # type: ignore[attr-defined]
    client._clock_sleep = clock_wait  # type: ignore[attr-defined]


def pin_clock_round_trip(client: object, real: object, skip: object) -> None:
    """The reqCurrentTime spacing clock ``real() + skip()``, with real time PINNED for the
    duration of each round trip. The client compares local wall and monotonic elapsed over
    a round trip (CLOCK_ELAPSED_TOL_S); here the wall is the fake's simulated clock, so real
    monotonic time running on alone (an event-loop stall under load) would trip that check
    by accident. Pinned, a round trip's monotonic elapsed is only what the test simulates
    (skip), as its wall elapsed is. The product tolerance is unchanged."""
    pin: list[float | None] = [None]
    client._clock_mono = lambda: (real() if pin[0] is None else pin[0]) + skip()
    inner = client._send_clock

    def send() -> object:
        pin[0] = real()
        try:
            fut = inner()            # stamps tx; the client's own callback stamps rx first
        except BaseException:
            pin[0] = None
            raise

        def unpin(_f: object) -> None:
            pin[0] = None
        fut.add_done_callback(unpin)
        return fut
    client._send_clock = send


def reads_account_before_writes(client: object) -> object:
    """Test-driver stand-in for the bot's pre-trade ledger refresh: before a write, if the
    session has no current account proof, read the account once (as reconcile does). The
    adapter still decides; a failed read leaves entries refused."""
    import functools

    from stock_agent.broker import BrokerError

    skip_settle(client)
    for name in ("submit_order", "replace_order", "submit_raw_order", "exercise"):
        fn = getattr(client, name, None)
        if fn is None:
            continue

        @functools.wraps(fn)
        async def wrapped(*a, __fn=fn, **kw):
            sess = client.session  # type: ignore[attr-defined]
            why = getattr(sess, "account_proof_reason", lambda: None)()
            if why is not None:
                try:
                    await client.get_account()  # type: ignore[attr-defined]
                except BrokerError:
                    pass
            return await __fn(*a, **kw)

        setattr(client, name, wrapped)
    return client


def write_gateway_marker(d, *, status: str | None = "ready\n", mode: str | None = "write_enabled\n",
                         settings: str | None = "verified_by_operator\n", age_s: float = 0.0) -> str:
    """The gateway health marker the IbkrClient checks before any write (ibkr_equity
    gateway_marker.py): three 0644 files next to each other; returns the `mode` path for
    IBKR_GATEWAY_MODE_FILE. None leaves a file out; age_s back-dates the mtimes (wall clock,
    as the client reads them)."""
    import os
    import time
    from pathlib import Path

    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    t = time.time() - age_s
    for name, text in (("status", status), ("mode", mode), ("settings", settings)):
        p = d / name
        if text is None:
            p.unlink(missing_ok=True)
            continue
        p.write_text(text)
        p.chmod(0o644)
        os.utime(p, (t, t))
    return str(d / "mode")


_IBKR_KEYS = {"IBKR_HOST": str, "IBKR_PORT": int, "IBKR_CLIENT_ID": int, "IBKR_ACCOUNT": str,
              "IBKR_ALLOW_LIVE": bool, "IBKR_READ_ONLY": bool, "IBKR_MARKET_DATA_TYPE": str,
              "IBKR_GATEWAY_MODE_FILE": str, "IBKR_OPTIONS_LEVEL": str, "IBKR_EXPECTED_REGIME": str, "IBKR_ENTRY_STAGE": str,
              "IBKR_OPTIONS_LEVEL_ACCOUNT_FP": str, "IBKR_OPTIONS_LEVEL_EPOCH_ID": str}


def sync_ibkr_config(monkeypatch: object, config_cls: object) -> None:
    """Mirror the test's IBKR_* environment onto the Config class. Config is loaded once at
    boot and wins over the environment (security_config), so a test that sets env vars after
    import must set the same values on Config too."""
    import os

    from stock_agent.config import (
        Settings,
        _parse_ibkr_options_attestation_spec,
        _parse_ibkr_options_level,
    )

    for key, typ in _IBKR_KEYS.items():
        raw = os.environ.get(key)
        if raw is None or raw == "":
            val = Settings.model_fields[key].default
        elif key == "IBKR_OPTIONS_LEVEL":
            val = _parse_ibkr_options_level(raw)
        elif typ is bool:
            val = raw.strip().lower() in {"1", "true", "yes", "on"}
        else:
            val = typ(raw)
        monkeypatch.setattr(config_cls, key, val, raising=False)

    compact_raw = os.environ.get("IBKR_OPTIONS_LEVEL_ATTESTATION", "").strip()
    if compact_raw and not os.environ.get("IBKR_OPTIONS_LEVEL", "").strip():
        lvl, fp, ep = _parse_ibkr_options_attestation_spec(compact_raw)
        monkeypatch.setattr(config_cls, "IBKR_OPTIONS_LEVEL", lvl, raising=False)
        monkeypatch.setattr(config_cls, "IBKR_OPTIONS_LEVEL_ACCOUNT_FP", fp, raising=False)
        monkeypatch.setattr(config_cls, "IBKR_OPTIONS_LEVEL_EPOCH_ID", ep, raising=False)

    # lead 29 Dec 2026: live runs margin_no_borrow, which needs MARGIN_ENABLED false (no
    # borrowing) and every options switch off; a live test that does not set one gets the
    # real live value
    if getattr(config_cls, "IBKR_ALLOW_LIVE", False) is True:
        for key, live in (("MARGIN_ENABLED", False), ("OPTIONS_ENABLED", False),
                          ("OPTIONS_DESK_ENABLED", False), ("OPTIONS_MODE", "off")):
            if os.environ.get(key) is None:
                monkeypatch.setattr(config_cls, key, live, raising=False)
