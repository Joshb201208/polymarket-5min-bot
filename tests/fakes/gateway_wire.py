"""A wire-level IB Gateway double: a TCP server speaking the TWS API framing, for the
real ib_async 2.1.0 client (no SDK monkeypatching, so ib_async's own future keys,
throttle, handshake and decoder are the ones under test).

Behaviour measured on the real live Gateway (IB Gateway 10.50.1h, Read-Only API, 29 Dec
2026; notes/ibkr/REAL_GATEWAY_DEFECTS_2026-12-29.md), modelled here:

- the listener binds the wildcard address (the Gateway listens on ``*:4001``);
- at API start: managedAccounts, nextValidId, then the farm notices 2104 / 2107 / 2158
  as error messages with reqId -1 (informational, not failures);
- reqOpenOrders and reqCompletedOrders in Read-Only API mode: error 321 with reqId -1 and
  no End (29 Dec probe), so the SDK future is never failed or finished;
- the DEFAULT account profile is the real one (``real_profile``): TradingType-S "STKNOPT",
  no SettledCash / RegT* / SMA / DayTradesRemaining, SettledCashByDate(-S) "YYYYMMDD:amount"
  in USD and BASE, LookAheadNextChange "0" (lead's second probe); profile="cash" keeps the
  legacy proven_rows view;
- updateAccountTime, the America/New_York minute of the double's clock: a connect beat
  that is the previous tick, then a 180 s cadence each exactly +3 min, and a burst of OLD minutes (93 and 252 behind the connect beat) right
  after a summary request; 2100 on unsubscribe;
- the summary sends every row twice with equal values; $LEDGER- rows are labelled "All"
  and their second copies arrive after accountSummaryEnd (inferred); the stream sends the
  "$LEDGER-" rows (USD and BASE) under the pinned account, like every other stream row;
- reqAllOpenOrders answers openOrderEnd within milliseconds (also in Read-Only API mode
  and when two are in flight; ib_async itself keys the future by the constant
  "openOrders", so the second request orphans the first: that is SDK behaviour, real here);
- reqAccountUpdatesMulti (real profile; lead's read-only probe, 29 Dec): the answer is
  request-scoped, see ``multi_rows``; cancelAccountUpdatesMulti stops it, then 2100;
- reqCurrentTime is silently dropped (never answered) when it arrives less than
  ``clock_min_gap`` (1.0 s) after the previous answered one on the same connection;
  separate connections are independent.

Everything else (account rows, summary filtering, positions/executions empty, completed
orders) is an assumption of this double, listed in the fidelity table of the test file.
Synthetic account ids only (U0000001). Loopback clients only; no outbound network.
"""

from __future__ import annotations

import asyncio
import struct
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

SERVER_VERSION = 178            # ib_async 2.1.0 MaxClientVersion: the negotiated version
FARM_NOTICES = (
    (2104, "Market data farm connection is OK:usfarm"),
    (2107, "HMDS data farm connection is inactive but should be available upon demand.ushmds"),
    (2158, "Sec-def data farm connection is OK:secdefil"),
)


READ_ONLY_321 = ("Error validating request.-'bN' : cause - The API interface is currently in "
                 "Read-Only mode.")

# The real IBSG cash account's rows on 29 Dec 2026 (read-only probe, shapes only; values
# here are synthetic round numbers). Stream: 118 updateAccountValue rows; summary: the 21
# non-ledger tags the bot asks for that the Gateway sent, plus 25 $LEDGER- tags x BASE/USD.
REAL_STREAM_USD = (
    "AccruedCash", "AccruedDividend", "AvailableFunds", "Billable", "EquityWithLoanValue", "ExcessLiquidity",
    "FullAvailableFunds", "FullExcessLiquidity", "FullInitMarginReq", "FullMaintMarginReq", "GrossPositionValue",
    "Guarantee", "IncentiveCoupons", "IndianStockHaircut", "InitMarginReq", "LookAheadAvailableFunds",
    "LookAheadExcessLiquidity", "LookAheadInitMarginReq", "LookAheadMaintMarginReq", "MaintMarginReq",
    "NetLiquidation", "PASharesValue", "PhysicalCertificateValue", "PostExpirationExcess", "PostExpirationMargin",
    "TotalCashValue", "TotalDebitCardPendingCharges")          # each also as "<tag>-S"
REAL_STREAM_USD_ONLY = ("BuyingPower", "NetLiquidationUncertainty")
REAL_LEDGER = (
    "AccountOrGroup", "AccruedCash", "CashBalance", "CorporateBondValue", "Currency", "ExchangeRate", "FundValue",
    "FutureOptionValue", "FuturesPNL", "FxCashBalance", "IssuerOptionValue", "MoneyMarketFundValue",
    "MutualFundValue", "NetDividend", "NetLiquidationByCurrency", "OptionMarketValue", "RealCurrency",
    "RealizedPnL", "StockMarketValue", "TBillValue", "TBondValue", "TotalCashBalance", "UnrealizedPnL",
    "WarrantValue")                                            # summary adds "Cryptocurrency"
REAL_SUMMARY_TAGS = (
    "AccountType", "AvailableFunds", "BuyingPower", "Cushion", "EquityWithLoanValue", "ExcessLiquidity",
    "FullAvailableFunds", "FullExcessLiquidity", "FullInitMarginReq", "FullMaintMarginReq", "GrossPositionValue",
    "InitMarginReq", "LookAheadAvailableFunds", "LookAheadExcessLiquidity", "LookAheadInitMarginReq",
    "LookAheadMaintMarginReq", "LookAheadNextChange", "MaintMarginReq", "NetLiquidation", "TotalCashValue",
    "AccruedCash")
# Not sent by the real Gateway although asked: SettledCash, DayTradesRemaining, SMA, RegTEquity,
# RegTMargin, PreviousDayEquityWithLoanValue, HighestSeverity, Leverage.


def real_profile(account: str, *, regime: str = "STKNOPT", cash: str = "10000",
                 look_ahead_next_change: str = "0") -> tuple[list, list]:
    """(stream rows, summary rows) with the real 29 Dec tag set. ``regime`` is the raw
    TradingType-S text: the real account sent "STKNOPT". LookAheadNextChange's real value
    class (0 / future / past epoch) is not recorded; "0" is the flat IBSG default."""
    from tests.ibkr_mini_fake import AccountValue

    money = {"AvailableFunds", "EquityWithLoanValue", "ExcessLiquidity", "FullAvailableFunds", "FullExcessLiquidity",
             "LookAheadAvailableFunds", "LookAheadExcessLiquidity", "NetLiquidation", "TotalCashValue", "BuyingPower",
             "CashBalance", "TotalCashBalance", "NetLiquidationByCurrency"}
    day = time.strftime("%Y%m%d", time.gmtime())

    def usd(tag: str) -> str:
        return cash if tag.split("-S")[0] in money else "0.00"

    def ledger(tag: str, cur: str, acct_or_group: str) -> str:
        return {"AccountOrGroup": acct_or_group, "Currency": cur, "RealCurrency": cur, "ExchangeRate": "1.00",
                "Cryptocurrency": ""}.get(tag, usd(tag))

    st = [AccountValue(account, t, usd(t), "USD") for t in REAL_STREAM_USD]
    st += [AccountValue(account, f"{t}-S", usd(t), "USD") for t in REAL_STREAM_USD]
    st += [AccountValue(account, t, usd(t), "USD") for t in REAL_STREAM_USD_ONLY]
    st += [AccountValue(account, t, v, "") for t, v in (
        ("AccountCode", account), ("AccountReady", "true"), ("AccountType", "INDIVIDUAL"), ("ColumnPrio-S", "1"),
        ("Cushion", "1"), ("Leverage-S", "0.00"), ("LookAheadNextChange", look_ahead_next_change),
        ("NLVAndMarginInReview", "false"), ("SegmentTitle-S", "Securities"), ("TradingType-S", regime))]
    st += [AccountValue(account, t, f"{day}:{cash}", cur)
           for t in ("SettledCashByDate", "SettledCashByDate-S") for cur in ("BASE", "USD")]
    st += [AccountValue(account, f"$LEDGER-{t}", ledger(t, cur, account), cur)
           for t in REAL_LEDGER for cur in ("BASE", "USD")]
    scalar = {"AccountType": "INDIVIDUAL", "Cushion": "1", "LookAheadNextChange": look_ahead_next_change}
    sm = [AccountValue(account, t, scalar[t], "") if t in scalar else AccountValue(account, t, usd(t), "USD")
          for t in REAL_SUMMARY_TAGS]
    sm += [AccountValue("All", f"$LEDGER-{t}", ledger(t, cur, "All"), cur)      # labelled "All" (dup probe)
           for t in REAL_LEDGER + ("Cryptocurrency",) for cur in ("BASE", "USD")]
    return st, sm


# reqAccountUpdatesMulti, lead's read-only probe 29 Dec (flat account), ledgerAndNLV=False:
# 120 rows on the reqId, 93 distinct keys (tags), every row under the pinned account with an
# empty model, then accountUpdateMultiEnd ~100 ms after the request; ledgerAndNLV=True: the
# 50 $LEDGER- rows only (25 keys). Modelled as the stream's 118 rows / 92 keys plus
# $LEDGER-Cryptocurrency in BASE and USD (INFERRED: the 25th ledger key is the one the
# summary sends and the stream does not; that reaches exactly 120 / 93 and 50 / 25).
MULTI_REQUIRED = (
    "$LEDGER-CashBalance", "$LEDGER-TotalCashBalance", "SettledCashByDate", "SettledCashByDate-S", "TotalCashValue",
    "TotalCashValue-S", "NetLiquidation", "GrossPositionValue", "GrossPositionValue-S")
# ^ the $LEDGER- and SettledCashByDate tags in USD and BASE, the rest USD only as in the
#   stream (a BASE copy of those would break the measured 120 / 93)
MULTI_END_S = 0.1


def _bump(value: str) -> str:
    """``value`` + 1 at its own precision ("D:amount" keeps the date): a conflicting copy."""
    head, sep, num = value.rpartition(":")
    try:
        d = Decimal(num)
    except ArithmeticError:
        return value + "9"                  # not a number: still a different string
    if not d.is_finite():
        return value + "9"
    return f"{head}{sep}{d + 1:.{max(0, -d.as_tuple().exponent)}f}"


def multi_rows(values, account: str, *, ledger_and_nlv: bool, day: str, real: bool = True,
               settled: str | None = None, omit: str | None = None, conflict: str | None = None) -> list:
    """The rows one reqAccountUpdatesMulti answers with (before End). ``real``: the measured
    shapes on the USD copies, on top of ``values`` (the stream rows): SettledCashByDate(-S)
    one entry ``YYYYMMDD:amount`` with seven decimals dated ``day``; $LEDGER-CashBalance four
    decimals; TotalCashValue(-S) and NetLiquidation within 1 USD of them but not
    string-equal (the offsets are synthetic). ``settled`` replaces both settled USD values
    verbatim; ``omit`` drops one USD row (a tag); ``conflict`` repeats one USD row with
    ``_bump``ed value right after it. Model code is empty on every row."""
    from tests.ibkr_mini_fake import AccountValue

    rows = [v for v in values if v.account == account]
    if real and not any(v.tag == "$LEDGER-Cryptocurrency" for v in rows):
        rows += [AccountValue(account, "$LEDGER-Cryptocurrency", "", cur) for cur in ("BASE", "USD")]
    if ledger_and_nlv:
        rows = [v for v in rows if v.tag.startswith("$LEDGER-")]
    out = []
    for v in rows:
        value = v.value
        if real and v.currency == "USD":
            cash = {r.tag: r.value for r in rows if r.currency == "USD"}.get("TotalCashValue", "0")
            if v.tag in ("SettledCashByDate", "SettledCashByDate-S"):
                value = settled if settled is not None else f"{day}:{Decimal(cash):.7f}"
            elif v.tag == "$LEDGER-CashBalance":
                value = f"{Decimal(value):.4f}"
            elif v.tag in ("TotalCashValue", "TotalCashValue-S"):
                value = f"{Decimal(value):.2f}"
            elif v.tag == "NetLiquidation":
                value = f"{Decimal(value) + Decimal('0.31'):.2f}"
        if omit is not None and v.tag == omit and v.currency == "USD":
            continue
        out.append((v.tag, value, v.currency))
        if conflict is not None and v.tag == conflict and v.currency == "USD":
            out.append((v.tag, _bump(value), v.currency))
    return out


GATEWAY_TZ = ZoneInfo("America/New_York")      # updateAccountTime is the Gateway's local time


def _ny_minute(epoch_s: float) -> int:
    """Minutes since New York midnight at ``epoch_s``."""
    t = datetime.fromtimestamp(epoch_s, GATEWAY_TZ)
    return t.hour * 60 + t.minute


def _hhmm(minute: int) -> str:
    minute %= 1440
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _frame(*fields: Any) -> bytes:
    body = b"".join(str(f).encode() + b"\0" for f in fields)
    return struct.pack(">I", len(body)) + body


@dataclass
class ConnLog:
    """What one API connection sent and what the double did with it."""

    client_id: int | None = None
    requests: list[tuple[float, str]] = field(default_factory=list)   # (monotonic, name)
    clock_answered: list[float] = field(default_factory=list)
    clock_dropped: list[float] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    order_calls: list[str] = field(default_factory=list)
    beats: int = 0                  # cadence beats sent
    beat_first_at: float | None = None   # the double's clock (epoch s) of the first cadence tick
    beat_send: Any = None                # this connection's send(), for WireGateway.tick()
    stale_beats: int = 0            # summary-triggered old-minute beats sent
    multi: dict = field(default_factory=dict)   # reqAccountUpdatesMulti reqId -> (account, ledgerAndNLV)
    multi_cancelled: list = field(default_factory=list)


class WireGateway:
    """Run with ``await gw.start()`` on the caller's loop, or use ``ThreadedWireGateway``."""

    NAMES = {16: "reqAllOpenOrders", 5: "reqOpenOrders", 15: "reqAutoOpenOrders", 61: "reqPositions",
             64: "cancelPositions", 6: "reqAccountUpdates", 7: "reqExecutions", 49: "reqCurrentTime",
             62: "reqAccountSummary", 63: "cancelAccountSummary", 99: "reqCompletedOrders",
             76: "reqAccountUpdatesMulti", 77: "cancelAccountUpdatesMulti", 8: "reqIds", 17: "reqManagedAccts",
             71: "startApi", 59: "reqMarketDataType", 9: "reqContractDetails", 3: "placeOrder",
             4: "cancelOrder", 58: "reqGlobalCancel", 1: "reqMktData", 2: "cancelMktData"}
    ORDER_CALLS = {3, 4, 58}

    def __init__(self, accounts=("U0000001",), *, values=None, host: str = "0.0.0.0",
                 clock_min_gap: float = 1.0, read_only_api: bool = True, completed_answers: bool = False,
                 notices: bool = True, reply_delay: float = 0.002, clock_offset_s: float = 0.0, port: int = 0,
                 summary_values=None, summary_repeat: int | None = None, profile: str = "real", regime: str = "STKNOPT",
                 beat_first_s: float = 16.0, beat_every_s: float = 180.0, beat_auto: bool = True,
                 summary_stale_burst=None, multi_drop_end: bool = False, multi_end_delay_s: float = MULTI_END_S,
                 multi_foreign_rows: bool = False, multi_bad_row: str | None = None, multi_late_rows: bool = False,
                 multi_settled: str | None = None, multi_omit: str | None = None, multi_conflict: str | None = None):
        from tests.ibkr_mini_fake import proven_rows
        self.accounts = list(accounts)
        if profile not in ("real", "cash"):
            raise ValueError(profile)
        # profile "real" (default): the 29 Dec probe account (real_profile; TradingType-S
        # ``regime``, default the real "STKNOPT"). "cash": the legacy proven_rows view.
        self.profile = profile
        real = real_profile(self.accounts[0], regime=regime) if profile == "real" else None
        if values is None:
            values = real[0] if real else proven_rows(self.accounts[0])
        if summary_values is None and real and values is real[0]:
            summary_values = real[1]
        self.values = list(values)
        # updateAccountTime is the America/New_York minute ("HH:MM") of the double's clock
        # (time.time() + clock_offset_s, the clock reqCurrentTime answers with). Lead's
        # probes, 29 Dec, flat account: genuine ticks every 180 s (first 16 s and 27.7 s after
        # connect in two runs; ~30 s into their own minute), and the connect-time beat is the
        # PREVIOUS tick (182 s old once). Modelled deterministically: the first tick is due
        # ``beat_first_s`` after connect, tick k at first + 180 (k - 1) on the double's clock,
        # and the connect beat is the minute of (first tick - 180 s), so every tick is exactly
        # +3 min from the one before, the first after connect included. ``beat_auto`` False:
        # ticks only via tick() (tests that move the clocks). Right after a summary
        # request the Gateway sent OLD minutes, 6x and 4x, 75 / 234 minutes behind the first
        # beat in one run and 93 / 252 in the dup probe (~250 ms after the request); the
        # default is the latter, hours old (implausible against the clock).
        self.beat_first_s, self.beat_every_s, self.beat_auto = beat_first_s, beat_every_s, beat_auto
        self.summary_stale_burst = tuple(summary_stale_burst) if summary_stale_burst is not None else (
            ((93, 6), (252, 4)) if profile == "real" else ())
        # summary_values: a separate summary row set (see real_profile); None = filter ``values``.
        # The real summary (lead's dup probe, client 79): every key exactly twice with equal
        # values, 142 raw frames: pinned 21 keys / 42 rows, "All" ($LEDGER-) 50 keys / 100 rows,
        # 50 rows AFTER accountSummaryEnd. Modelled: the pinned rows twice and the "All" rows
        # once before End, the "All" rows' second copies after it (INFERRED, not observed
        # row by row). summary_repeat is the copies per row (real profile 2, cash 1).
        self.summary_values = list(summary_values) if summary_values is not None else None
        self.summary_repeat = summary_repeat if summary_repeat is not None else (2 if profile == "real" else 1)
        # reqAccountUpdatesMulti knobs (tests; all off = the measured answer, real profile only):
        # drop the End / delay it; the same rows (bumped values, no End) also on reqId + 1000;
        # one bumped NetLiquidation row on our reqId with another "account" or a non-empty
        # "model"; bumped copies of the MULTI_REQUIRED USD rows after the End; and the
        # settled / omit / conflict shapes of multi_rows.
        if multi_bad_row not in (None, "account", "model"):
            raise ValueError(multi_bad_row)
        for tag in (multi_omit, multi_conflict):
            if tag is not None and tag not in MULTI_REQUIRED:
                raise ValueError(tag)
        self.multi_drop_end, self.multi_end_delay_s = multi_drop_end, multi_end_delay_s
        self.multi_foreign_rows, self.multi_bad_row, self.multi_late_rows = multi_foreign_rows, multi_bad_row, multi_late_rows
        self.multi_settled, self.multi_omit, self.multi_conflict = multi_settled, multi_omit, multi_conflict
        self.host = host
        self.clock_min_gap = clock_min_gap
        self.read_only_api = read_only_api
        # Read-Only API: reqCompletedOrders never answered on 3 Dec (the bot does not send it
        # with readonly=True); with False the double also never answers it.
        self.completed_answers = completed_answers
        self.notices = notices
        self.reply_delay = reply_delay
        self.clock_offset_s = clock_offset_s
        self.conns: list[ConnLog] = []
        self.port: int | None = None
        self._want_port = port            # 4001: the live API port (the bot pins it); 0 = ephemeral
        self.bound: tuple | None = None
        self._server: asyncio.base_events.Server | None = None
        self._next_id = 1

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._serve, self.host, self._want_port)
        self.bound = self._server.sockets[0].getsockname()
        self.port = self.bound[1]
        return self.port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    # ------------------------------------------------------------------ protocol
    async def _serve(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        log = ConnLog()
        self.conns.append(log)
        last_clock: list[float | None] = [None]
        base: list[int | None] = [None]               # the connect-time beat's minute
        beats: list[asyncio.Task | None] = [None]
        pending: dict[int, list[asyncio.TimerHandle]] = {}   # Multi reqId -> its scheduled sends
        loop = asyncio.get_running_loop()

        def send(*f: Any) -> None:
            if not w.is_closing():
                w.write(_frame(*f))

        def later(*f: Any) -> None:
            loop.call_later(self.reply_delay, send, *f)

        try:
            head = await r.readexactly(4)
            if head != b"API\0":
                return
            n = struct.unpack(">I", await r.readexactly(4))[0]
            await r.readexactly(n)                              # "v157..178"
            send(SERVER_VERSION, time.strftime("%Y%m%d %H:%M:%S UTC", time.gmtime()))
            while True:
                n = struct.unpack(">I", await r.readexactly(4))[0]
                fields = (await r.readexactly(n)).decode().split("\0")[:-1]
                mid = int(fields[0])
                now = time.monotonic()
                name = self.NAMES.get(mid, f"msg{mid}")
                log.requests.append((now, name))
                if mid in self.ORDER_CALLS:
                    log.order_calls.append(name)
                    if self.read_only_api:
                        send(4, 2, fields[2] if len(fields) > 2 else -1, 321,
                             "Error validating request.-'bN' : cause - The API interface is currently in "
                             "Read-Only mode.", "")
                    continue
                if mid == 71:                                   # startApi
                    log.client_id = int(fields[2])
                    send(15, 1, ",".join(self.accounts))
                    send(9, 1, self._next_id)
                    if self.notices:
                        for code, text in FARM_NOTICES:
                            send(4, 2, -1, code, text, "")
                elif mid == 49:                                 # reqCurrentTime
                    prev = last_clock[0]
                    if prev is not None and now - prev < self.clock_min_gap:
                        log.clock_dropped.append(now)           # real Gateway: never answered
                        continue
                    last_clock[0] = now
                    log.clock_answered.append(now)
                    later(49, 1, int(self._clock()))
                elif mid == 5 and self.read_only_api:           # real 29 Dec: 321, reqId -1, no End
                    send(4, 2, -1, 321, READ_ONLY_321, "")
                elif mid in (16, 5):                            # reqAllOpenOrders / reqOpenOrders
                    later(53, 1)
                elif mid == 61:
                    later(62, 1)                                # flat: positionEnd only
                elif mid == 7:
                    later(55, 1, int(fields[2]))                # no executions
                elif mid == 6:                                  # reqAccountUpdates(subscribe, acct)
                    if fields[2] in ("1", "True"):
                        acct = fields[3] or self.accounts[0]
                        for v in self.values:
                            if v.account == acct:
                                send(6, 2, v.tag, v.value, v.currency, v.account)
                        log.beat_first_at = self._clock() + self.beat_first_s
                        log.beat_send = send
                        base[0] = _ny_minute(log.beat_first_at - 180.0)      # the previous tick
                        send(8, 1, _hhmm(base[0]))
                        later(54, 1, acct)
                        if beats[0] is None and self.beat_auto and self.beat_every_s > 0:
                            beats[0] = loop.create_task(self._beats(log))
                    else:
                        if beats[0] is not None:
                            beats[0].cancel()
                            beats[0] = None
                        send(4, 2, -1, 2100, "API client has been unsubscribed from account data.", "")
                elif mid == 76:                                 # reqAccountUpdatesMulti
                    req, acct = int(fields[2]), fields[3]
                    if self.profile != "real":                  # legacy: the stream rows, then End
                        for v in self.values:
                            if v.account == acct:
                                send(73, 1, req, v.account, "", v.tag, v.value, v.currency)
                        later(74, 1, req)
                        continue
                    lnv = fields[5] == "1"
                    log.multi[req] = (acct, lnv)
                    rows = multi_rows(self.values, acct, ledger_and_nlv=lnv,
                                      day=datetime.fromtimestamp(self._clock(), timezone.utc).strftime("%Y%m%d"),
                                      settled=self.multi_settled, omit=self.multi_omit, conflict=self.multi_conflict)
                    if self.multi_foreign_rows:
                        for t, v, c in rows:
                            send(73, 1, req + 1000, acct, "", t, _bump(v), c)
                    for t, v, c in rows:
                        send(73, 1, req, acct, "", t, v, c)
                    if self.multi_bad_row and rows:
                        other = (self.accounts[1] if len(self.accounts) > 1 else "U0000002", "") \
                            if self.multi_bad_row == "account" else (acct, "MODEL1")
                        nlv = next((v for t, v, c in rows if t == "NetLiquidation" and c == "USD"), "1.00")
                        send(73, 1, req, other[0], other[1], "NetLiquidation", _bump(nlv), "USD")
                    hs = pending.setdefault(req, [])
                    if not self.multi_drop_end:
                        hs.append(loop.call_later(self.multi_end_delay_s, send, 74, 1, req))
                    if self.multi_late_rows:
                        for t, v, c in rows:
                            if t in MULTI_REQUIRED and c == "USD":
                                hs.append(loop.call_later(self.multi_end_delay_s + 0.05, send, 73, 1, req, acct, "",
                                                          t, _bump(v), c))
                elif mid == 77:                                 # cancelAccountUpdatesMulti(req)
                    req = int(fields[2])
                    for h in pending.pop(req, []):
                        h.cancel()
                    log.multi_cancelled.append(req)
                    if self.profile == "real":                  # measured: 2100 after the cancel
                        send(4, 2, -1, 2100, "API client has been unsubscribed from account data.", "")
                elif mid == 62:                                 # reqAccountSummary(req, group, tags)
                    req, tags = int(fields[2]), set(fields[4].split(","))
                    if self.summary_values is None:
                        for v in self.values:
                            if v.tag in tags and not v.tag.startswith("$"):
                                send(63, 1, req, v.account, v.tag, v.value, v.currency)
                    else:                                       # the real profile (29 Dec probes)
                        if base[0] is not None:                 # old minutes, right after the request
                            for behind, n in self.summary_stale_burst:
                                for _ in range(n):
                                    send(8, 1, _hhmm(base[0] - behind))
                                    log.stale_beats += 1
                        ledger = any(t.startswith("$LEDGER") for t in tags)
                        rows = [v for v in self.summary_values
                                if (v.tag.startswith("$LEDGER-") and ledger) or v.tag in tags]
                        pinned = [v for v in rows if v.account != "All"]
                        group = [v for v in rows if v.account == "All"]
                        for v in [v for v in pinned for _ in range(self.summary_repeat)] + group:
                            send(63, 1, req, v.account, v.tag, v.value, v.currency)
                        # INFERRED: the 50 rows after End are the "All" rows' second copies
                        for v in group * (self.summary_repeat - 1):
                            loop.call_later(2 * self.reply_delay, send, 63, 1, req, v.account, v.tag, v.value,
                                            v.currency)
                    later(64, 1, req)
                elif mid == 99:
                    if self.read_only_api:                      # real 29 Dec: 321, reqId -1, no End
                        send(4, 2, -1, 321, READ_ONLY_321, "")
                    elif self.completed_answers:
                        later(102)
                elif mid == 8:
                    self._next_id += 1
                    send(9, 1, self._next_id)
                elif mid == 17:
                    send(15, 1, ",".join(self.accounts))
                elif mid in (15, 63, 64, 59, 2):
                    pass                                        # no reply on the wire
                else:
                    log.unknown.append(name)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            if beats[0] is not None:
                beats[0].cancel()
            for hs in pending.values():
                for h in hs:
                    h.cancel()
            w.close()

    def _clock(self) -> float:
        """The double's clock (epoch s): the one reqCurrentTime answers with."""
        return time.time() + self.clock_offset_s

    def tick(self, conn: int = -1) -> tuple[str, float]:
        """Send connection ``conn``'s next genuine tick now: the New York minute of tick k's
        due time (first + 180 (k - 1)). Returns (stamp, due epoch s)."""
        log = self.conns[conn]
        if log.beat_send is None or log.beat_first_at is None:
            raise RuntimeError("no account subscription on this connection")
        due = log.beat_first_at + 180.0 * log.beats
        stamp = _hhmm(_ny_minute(due))
        log.beat_send(8, 1, stamp)
        log.beats += 1
        return stamp, due

    async def _beats(self, log: "ConnLog") -> None:
        """The cadence: the first tick ``beat_first_s`` after connect, then every
        ``beat_every_s`` (180 s real)."""
        await asyncio.sleep(self.beat_first_s)
        while True:
            self.tick(self.conns.index(log))
            await asyncio.sleep(self.beat_every_s)


class ThreadedWireGateway:
    """The double on its own loop in a daemon thread (for subprocess tests and for tests
    whose code under test owns the event loop)."""

    def __init__(self, **kw: Any):
        self.gw = WireGateway(**kw)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True, name="wire-gateway")

    def __enter__(self) -> WireGateway:
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self.gw.start(), self._loop).result(5)
        return self.gw

    def __exit__(self, *exc: Any) -> None:
        asyncio.run_coroutine_threadsafe(self.gw.stop(), self._loop).result(5)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
        self._loop.close()


__all__ = ["FARM_NOTICES", "READ_ONLY_321", "SERVER_VERSION", "ThreadedWireGateway", "WireGateway", "real_profile"]
