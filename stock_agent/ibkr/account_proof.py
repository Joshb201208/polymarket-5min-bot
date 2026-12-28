"""Request-scoped account reads and the entry proof built from them.

ib_async 2.1.0 drops the reqId before it emits accountSummaryEvent / accountValueEvent
(wrapper.accountSummary, wrapper.accountUpdateMulti), so a late row from an earlier,
timed-out or cancelled request is indistinguishable there from a current one. The
adapter therefore hooks the two wrapper callbacks the decoder dispatches by name
(decoder.wrap -> getattr(wrapper, name) at call time) and keeps rows per reqId:
a refresh accepts only rows for its own reqId that arrive before its own end marker;
everything else is discarded.

Every amount that can permit an entry comes from THIS refresh's reqAccountSummary
(summary tags + $LEDGER:ALL). Two inputs have no summary tag: AccountReady and
TradingType-S. They come from the legacy reqAccountUpdates stream that ib_async opens
inside connectAsync, captured at the raw wrapper.updateAccountValue callback for the
pinned account (never ib.accountValues, which ib_async's connect-time
reqAccountUpdatesMulti also writes: ib.py:2069-2074, wrapper.py:537-549), with:
- this connection's accountDownloadEnd for the pinned account after its initial rows,
- one recognised TradingType-S, locked until reconnect (a change revokes the proof),
- AccountReady explicitly "true" (anything else revokes the proof at once),
- an advancing updateAccountTime heartbeat within HEARTBEAT_S (lead ruling F4: a flat
  account sends no value rows; the heartbeat is the observed liveness signal).
https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any


@dataclass
class Row:
    account: str
    tag: str
    value: str
    currency: str
    modelCode: str = ""


# Tags this adapter requires from THIS refresh before entries are allowed (USD rows
# unless noted). Absent, unparsable or contradictory -> account not proven.
REQUIRED_USD = (
    "NetLiquidation", "TotalCashValue", "GrossPositionValue", "BuyingPower", "EquityWithLoanValue",
    "InitMarginReq", "MaintMarginReq", "AvailableFunds", "ExcessLiquidity",
    "FullInitMarginReq", "FullMaintMarginReq", "FullAvailableFunds", "FullExcessLiquidity",
    "LookAheadInitMarginReq", "LookAheadMaintMarginReq", "LookAheadAvailableFunds",
    "LookAheadExcessLiquidity",
)
REQUIRED_SCALAR = ("Cushion",)
TRADING_TYPES = {"cash": "cash", "regt": "regt", "regtmargin": "regt", "portfoliomargin": "portfolio"}


@dataclass
class Capture:
    req_id: int
    generation: int
    rows: dict[tuple[str, str], Row] = field(default_factory=dict)
    conflict: bool = False
    ended: bool = False
    done: asyncio.Future | None = None

    def add(self, row: Row) -> None:
        key = (row.tag, row.currency)
        old = self.rows.get(key)
        if old is not None and old.value != row.value:
            self.conflict = True
        self.rows[key] = row

    def end(self) -> None:
        self.ended = True
        if self.done is not None and not self.done.done():
            self.done.set_result(None)


class RequestRows:
    """Per-reqId capture of accountSummary / accountUpdateMulti rows for one account."""

    def __init__(self, account: Any):
        self._account = account          # callable -> the pinned account id
        self.active: dict[int, Capture] = {}
        self.discarded = 0               # rows for an unknown, ended or foreign request
        self._hooked: Any = None

    def install(self, wrapper: Any) -> None:
        if self._hooked is wrapper:
            return
        self._hooked = wrapper
        for row_name, end_name, multi in (("accountSummary", "accountSummaryEnd", False),):
            orig_row, orig_end = getattr(wrapper, row_name, None), getattr(wrapper, end_name, None)
            setattr(wrapper, row_name, self._row_hook(orig_row, multi))
            setattr(wrapper, end_name, self._end_hook(orig_end))

    def _row_hook(self, orig: Any, multi: bool):
        def hook(req_id: int, *args: Any) -> None:
            if multi:
                account, model, tag, value, currency = args
            else:
                (account, tag, value, currency), model = args, ""
            cap = self.active.get(req_id)
            if cap is None or cap.ended:
                self.discarded += 1
                if cap is None and orig is not None:
                    orig(req_id, *args)      # not ours: ib_async's own behaviour
                return
            if account != self._account() or model:
                self.discarded += 1
                return
            cap.add(Row(account, tag, value, currency, model))
        return hook

    def _end_hook(self, orig: Any):
        def hook(req_id: int) -> None:
            cap = self.active.get(req_id)
            if cap is not None:
                cap.end()
            if orig is not None:
                orig(req_id)
        return hook

    def open(self, req_id: int, generation: int) -> Capture:
        cap = Capture(req_id, generation, done=asyncio.get_running_loop().create_future())
        self.active[req_id] = cap
        return cap

    def close(self, cap: Capture) -> None:
        self.active.pop(cap.req_id, None)


def _num(raw: str | None) -> Decimal | None:
    try:
        v = Decimal(raw) if raw not in (None, "") else None
    except (InvalidOperation, TypeError, ValueError):
        return None
    return v if v is not None and v.is_finite() else None


SCHEDULE_TAGS = frozenset({"SettledCashByDate", "SettledCashByDate-S"})
STREAM_ONLY = frozenset({"AccountReady", "TradingType-S"})   # no summary tag carries these


HEARTBEAT_S = 240.0          # updateAccountTime cadence observed live: 180 s (C4.1 S16)
LEDGER_PREFIX = "$LEDGER-"
CURRENCY_OK = frozenset({"USD", "BASE"})


class _Acct:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], Row] = {}
        self.download_done = False
        self.download_at: float | None = None   # receipt (monotonic) of this account's download end
        self.regime: str | None = None
        self.regime_conflict = False
        self.ready_initial = False        # AccountReady "true" inside the initial batch
        self.ready_lost = False           # any later non-true AccountReady
        self.ledger: dict[tuple[str, str], str] = {}   # initial batch $LEDGER- rows only
        self.foreign: set[str] = set()     # any currency outside {USD, BASE}, any time
        self.schedule: set[str] = set()    # initial batch bare SettledCashByDate currencies


def _minute(stamp: str) -> int | None:
    """updateAccountTime's "HH:MM" as minutes since midnight (None: malformed)."""
    head, colon, tail = str(stamp).strip().partition(":")
    if not colon or not head.isdigit() or not tail[:2].isdigit():
        return None
    h, m = int(head), int(tail[:2])
    return h * 60 + m if h < 24 and m < 60 else None


class StreamProof:
    """The legacy account stream of one socket connection, from raw wrapper callbacks.
    Rows are kept per account (the pin is learned after connectAsync's download) and
    judged for the pinned account only.

    Lead rulings F2/F4 (3 Dec 2026):
    - readiness: AccountReady explicitly true in this connection's initial batch (before
      accountDownloadEnd), never anything else afterwards;
    - regime: TradingType-S from the initial batch, locked until reconnect;
    - liveness: an updateAccountTime heartbeat whose minute value advanced, received
      within HEARTBEAT_S (a flat account sends no value rows, so value silence is fine;
      duplicate arrivals of the same minute do not renew it);
    - foreign currency: "none" only when the initial batch's $LEDGER- rows have exactly the
      currencies {USD, BASE} with numeric USD $LEDGER-CashBalance and $LEDGER-TotalCashBalance,
      and no pinned row (ledger, SettledCashByDate or other) has ever carried another
      currency; any other currency = "some" until a new connection; otherwise "unknown".
      These rows prove coverage only, never an amount.
    reset(): a new socket connection or an upstream loss/restore (1100/1101/1102).
    """

    def __init__(self, account: Any, mono: Any, ttl_s: float, revoke: Any):
        self._account, self._mono, self.ttl_s, self._revoke = account, mono, ttl_s, revoke
        self.on_recover: Any = None     # AccountReady true after a loss on this connection
        self.on_stamp: Any = None       # each counted download end / advancing beat, at receipt
        self._hooked: Any = None
        # Readiness incarnation: bumped on every reset and every change of readiness or
        # regime state. A permit carries the value captured before its summary was sent.
        self.incarnation = 0
        self.reset()

    def reset(self) -> None:
        """Nothing from before counts (new socket, or IBKR upstream lost/restored)."""
        self.incarnation += 1
        self._accts: dict[str, _Acct] = {}
        self.account_times: list[str] = []   # updateAccountTime payloads (instrumented)
        self._beat_minute: int | None = None
        self._beat_at: float | None = None

    def _pinned(self) -> _Acct:
        return self._accts.get(self._account() or "") or _Acct()

    def install(self, wrapper: Any) -> None:
        if self._hooked is wrapper:
            return
        self._hooked = wrapper
        orig_value = getattr(wrapper, "updateAccountValue", None)
        orig_end = getattr(wrapper, "accountDownloadEnd", None)
        orig_time = getattr(wrapper, "updateAccountTime", None)

        def value(tag: str, val: str, currency: str, account: str) -> None:
            try:
                self.on_value(tag, val, currency, account)
            finally:
                if orig_value is not None:
                    orig_value(tag, val, currency, account)

        def end(account: str) -> None:
            acct = self._accts.setdefault(account, _Acct())
            first = not acct.download_done
            if first:
                acct.download_at = self._mono()
            acct.download_done = True
            if first:
                self._stamped()
            if orig_end is not None:
                orig_end(account)

        def stamp(timestamp: str) -> None:
            try:
                self.on_time(timestamp)
            finally:
                if orig_time is not None:
                    orig_time(timestamp)

        wrapper.updateAccountValue, wrapper.accountDownloadEnd, wrapper.updateAccountTime = value, end, stamp

    def on_time(self, timestamp: str) -> None:
        """The raw heartbeat (ib_async's own handler only stores it). Counts only when its
        minute moved forward (by at most an hour, across midnight too)."""
        self.account_times = (self.account_times + [str(timestamp)])[-10:]
        m = _minute(timestamp)
        if m is None:
            return
        if self._beat_minute is None or 0 < (m - self._beat_minute) % 1440 <= 60:
            self._beat_minute, self._beat_at = m, self._mono()
            self._stamped()

    def _stamped(self) -> None:
        """A freshness stamp arrived: the owner judges it at receipt (a deadline that passed
        before it arrived must latch, whatever later evaluation sees). Never raises."""
        if self.on_stamp is not None:
            try:
                self.on_stamp()
            except Exception:  # noqa: BLE001 - a callback fault never breaks the stream
                pass

    def on_value(self, tag: str, val: str, currency: str, account: str) -> None:
        if not account:
            return
        a = self._accts.setdefault(account, _Acct())
        prior = a.rows.get((tag, currency))
        a.rows[(tag, currency)] = Row(account, tag, val, currency)
        pinned = account == self._account()
        cur = str(currency or "").strip()
        if cur and cur not in CURRENCY_OK:
            if cur not in a.foreign and (pinned or not self._account()):
                self.incarnation += 1
            a.foreign.add(cur)
        if tag.startswith(LEDGER_PREFIX) and not a.download_done:
            a.ledger[(tag, cur)] = str(val)
        if tag == "SettledCashByDate" and not a.download_done:
            a.schedule.add(cur)
        if tag == "AccountReady":
            ready = str(val).strip().casefold() == "true"
            if (pinned or not self._account()) and (
                    prior is None or (prior.value.strip().casefold() == "true") != ready):
                self.incarnation += 1                  # false->true needs a refresh sent after it
            if ready and not a.download_done:
                a.ready_initial = True
            elif ready and pinned and (a.ready_lost or not a.ready_initial) and self.on_recover is not None:
                self.on_recover()                       # R5: only a new connection re-proves it
            elif not ready:
                a.ready_lost = True
                if pinned:
                    self._revoke(f"AccountReady {str(val).strip() or 'empty'}")
        elif tag == "TradingType-S":
            regime = TRADING_TYPES.get("".join(ch for ch in str(val).lower() if ch.isalnum()))
            if regime is None or (a.regime is not None and regime != a.regime):
                a.regime_conflict = True
                if pinned or not self._account():
                    self.incarnation += 1
                if pinned:
                    self._revoke(f"TradingType-S {val!r} on this connection")
            elif a.regime is None and not a.download_done:
                a.regime = regime                       # only the initial batch sets it

    def regime(self) -> str | None:
        a = self._pinned()
        return None if a.regime_conflict else a.regime

    def currency_state(self) -> str:
        """"none" | "some" | "unknown" for the pinned account (see the class docstring)."""
        a = self._pinned()
        if a.foreign:
            return "some"
        if not a.download_done or not a.ledger:
            return "unknown"
        if {c for _, c in a.ledger} != CURRENCY_OK or a.schedule != CURRENCY_OK:
            return "unknown"                   # R6: the bare schedule family must cover too
        for tag in ("CashBalance", "TotalCashBalance"):
            if _num(a.ledger.get((LEDGER_PREFIX + tag, "USD"))) is None:
                return "unknown"
        return "none"

    def heartbeat_age(self) -> float | None:
        return None if self._beat_at is None else self._mono() - self._beat_at

    def reason(self) -> str | None:
        """Why the stream does not (or no longer) prove readiness and regime (None: it does)."""
        a = self._pinned()
        if not a.download_done:
            return "account download not complete on this connection"
        if a.regime is None or a.regime_conflict:
            return "TradingType-S not proven on this connection"
        if not a.ready_initial or a.ready_lost:
            return "AccountReady not true"
        age = self.heartbeat_age()
        if age is None or not 0 <= age <= HEARTBEAT_S:
            return f"no account-time heartbeat in {HEARTBEAT_S:.0f} s"
        return None

    def mapper_rows(self) -> list[Row]:
        """Stream rows the mapper may see: readiness, regime, base currency, and the -S
        segment rows (which only ever tighten funds/margins). Never stream amounts: not
        even the settlement schedule, which a live but unrelated update cannot vouch for."""
        return [r for (t, _), r in self._pinned().rows.items()
                if t in STREAM_ONLY or t == "BaseCurrency"
                or (t.endswith("-S") and t not in SCHEDULE_TAGS)]


def proof_gaps(summary: Capture) -> list[str]:
    """Why this refresh's summary does not prove the amounts for entries ([] = proven)."""
    gaps: list[str] = []
    if summary.conflict:
        gaps.append("contradictory duplicate rows")
    s = summary.rows
    for tag in REQUIRED_USD:
        if _num(getattr(s.get((tag, "USD")), "value", None)) is None:
            gaps.append(f"{tag} USD")
    for tag in REQUIRED_SCALAR:
        row = s.get((tag, "")) or s.get((tag, "USD"))
        if _num(getattr(row, "value", None)) is None:
            gaps.append(tag)
    # CashBalance is not spend proof (risk ruling 3 Dec 2026): IBKR returns $LEDGER rows as
    # Account=All, which are never the pinned account. Spend = pinned SettledCash; foreign
    # currency state is judged separately (client.currency_state) and fails closed.
    return gaps
