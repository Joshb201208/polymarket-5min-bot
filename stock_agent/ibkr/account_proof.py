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
from datetime import datetime, timedelta, timezone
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
# Lead ruling 29 Dec 2026 (Risk rule 1, Security item 2): the live account's measured
# TradingType-S "STKNOPT" pins the live regime "margin_no_borrow". Exact stripped,
# case-sensitive wire string only: no folded or punctuation-stripped alias. IBKR documents
# TradingType only as an internal trading-permission identifier, so it is pinned, not read.
MARGIN_NO_BORROW = "margin_no_borrow"
EXACT_TRADING_TYPES = {"STKNOPT": MARGIN_NO_BORROW}


def regime_of(raw: object) -> str | None:
    """The regime a broker TradingType-S value names (None: unknown)."""
    text = str(raw).strip()
    if text in EXACT_TRADING_TYPES:
        return EXACT_TRADING_TYPES[text]
    return TRADING_TYPES.get("".join(ch for ch in text.lower() if ch.isalnum()))


@dataclass
class Capture:
    req_id: int
    generation: int
    rows: dict[tuple[str, str], Row] = field(default_factory=dict)
    conflict: bool = False
    ended: bool = False
    done: asyncio.Future | None = None
    # Risk 29 Dec 2026 (spend proof): a row on THIS request id for another account or a
    # non-empty model. Discarded either way; a request-scoped Multi read is then refused.
    foreign: bool = False
    # Risk S3a (29 Dec 2026): the callback family bound at open ("summary" or "multi"). A
    # row or End of the other family on this request id is not this capture's.
    family: str = "summary"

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
        for row_name, end_name, multi in (("accountSummary", "accountSummaryEnd", False),
                                          ("accountUpdateMulti", "accountUpdateMultiEnd", True)):
            orig_row, orig_end = getattr(wrapper, row_name, None), getattr(wrapper, end_name, None)
            setattr(wrapper, row_name, self._row_hook(orig_row, multi))
            setattr(wrapper, end_name, self._end_hook(orig_end, multi))

    def _row_hook(self, orig: Any, multi: bool):
        def hook(req_id: int, *args: Any) -> None:
            if multi:
                account, model, tag, value, currency = args
            else:
                (account, tag, value, currency), model = args, ""
            cap = self.active.get(req_id)
            if cap is not None and cap.family != ("multi" if multi else "summary"):
                cap = None                   # another callback family on this id: not ours
            if cap is None or cap.ended:
                self.discarded += 1
                if cap is None and orig is not None:
                    orig(req_id, *args)      # not ours: ib_async's own behaviour
                return
            if account != self._account() or model:
                self.discarded += 1
                if multi:
                    cap.foreign = True
                return
            cap.add(Row(account, tag, value, currency, model))
        return hook

    def _end_hook(self, orig: Any, multi: bool = False):
        def hook(req_id: int) -> None:
            cap = self.active.get(req_id)
            if cap is not None and cap.family == ("multi" if multi else "summary"):
                cap.end()                    # only this capture's own family ends it
            if orig is not None:
                orig(req_id)
        return hook

    def open(self, req_id: int, generation: int, family: str = "summary") -> Capture:
        if family not in ("summary", "multi"):
            raise ValueError(f"unknown capture family {family!r}")
        cap = Capture(req_id, generation, done=asyncio.get_running_loop().create_future(), family=family)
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
# Rule 4 (lead ruling, amended 29 Dec 2026). updateAccountTime is "HH:MM" in the Gateway
# process timezone (the server's Gateway runs with TZ=America/New_York; hb_probe: 04:34 at
# ~09:34 UTC). The real gateway answers connect with a minute up to a cadence old, and a
# reqAccountSummary triggers a burst of OLDER minutes (04:34, then 03:19 x6 and 00:40 x4
# within 0.5 s, then 04:37 at 16 s and +3 min every 180 s).
BEAT_OLD_S = 240.0           # a beat's minute START at most this old against the proven clock
BEAT_AHEAD_S = 60.0          # and at most this far ahead of it (exact seconds, no minute floor)
BEAT_SLACK_MIN = 4           # relative guard: max(1, e - 4) <= d <= e + 4 (e: elapsed minutes)
BEAT_GAP_S = 30.0            # monotonic seconds since the anchor / last accepted beat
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


def beat_instant(stamp: str, proven: datetime, tz: Any) -> datetime | None:
    """Rule 4 absolute plausibility: the UTC instant of the start of an "HH:MM" beat read in
    the Gateway beat timezone ``tz`` (zoneinfo: real dates, DST and midnight) whose age
    against ``proven`` (the proven clock, exact seconds) is within -BEAT_AHEAD_S ..
    BEAT_OLD_S; None when no reading fits (or no timezone / clock). Both readings of a
    fall-back hour are candidates; a wall time the spring-forward gap skips is none."""
    m = _minute(stamp)
    if m is None or tz is None or proven is None or proven.utcoffset() is None:
        return None
    try:
        now = proven.astimezone(timezone.utc)
        local = now.astimezone(tz)
        best = None
        for day in (local.date() - timedelta(days=1), local.date(), local.date() + timedelta(days=1)):
            for fold in (0, 1):
                cand = datetime(day.year, day.month, day.day, m // 60, m % 60, tzinfo=tz, fold=fold)
                utc = cand.astimezone(timezone.utc)
                back = utc.astimezone(tz)                      # a real round trip through UTC
                if (back.date(), back.hour, back.minute) != (day, m // 60, m % 60):
                    continue                                   # a time the DST gap skips
                age = (now - utc).total_seconds()
                if -BEAT_AHEAD_S <= age <= BEAT_OLD_S and (best is None or abs(age) < abs(best[0])):
                    best = (age, utc)
        return None if best is None else best[1]
    except Exception:  # noqa: BLE001 - unreadable = implausible
        return None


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

    def __init__(self, account: Any, mono: Any, ttl_s: float, revoke: Any, *,
                 proven_now: Any = None, beat_tz: Any = None):
        self._account, self._mono, self.ttl_s, self._revoke = account, mono, ttl_s, revoke
        # rule 4: the proven clock (an aware datetime only while this transport's clock proof
        # holds with no clock block, else None) and the Gateway beat timezone; either
        # missing = no beat ever counts (entries off)
        self._proven_now = proven_now if proven_now is not None else (lambda: None)
        self._beat_tz = beat_tz
        # rule 4 R13: strict high-water mark, the UTC minute start of the newest beat ever
        # credited or anchored, for the life of this object (survives reset and new sockets);
        # a beat at or below it never credits or anchors. Not categorical replay immunity: a
        # plausibly NEWER cached value is indistinguishable from a tick on HH:MM alone.
        self._beat_hwm: datetime | None = None
        self.on_recover: Any = None     # AccountReady true after a loss on this connection
        self.on_stamp: Any = None       # each counted download end / advancing beat, at receipt
        self._hooked: Any = None
        # Readiness incarnation: bumped on every reset and every change of readiness or
        # regime state. A permit carries the value captured before its summary was sent.
        self.incarnation = 0
        self.reset()

    def reset(self, new_socket: bool = True) -> None:
        """Nothing from before counts (new socket, or IBKR upstream lost/restored). Rule 4:
        only a new socket (session.on_connecting, before each connectAsync) grants the one
        arrival-only beat credit; an upstream reset on the same socket does not."""
        self.incarnation += 1
        if new_socket or not hasattr(self, "_beat_credit"):
            self._beat_credit = bool(new_socket)
        if new_socket or not hasattr(self, "_beat_held_at"):
            # R16: monotonic arrival of this socket's first beat whose arrival credit waits (a
            # plausible one the high-water mark rejected, or an implausible one); kept across
            # same-socket resets
            self._beat_held_at: float | None = None
        self._beat_pending: tuple[str, float] | None = None   # first beat awaiting the clock proof
        self._accts: dict[str, _Acct] = {}
        self.account_times: list[str] = []   # updateAccountTime payloads (instrumented)
        self._beat_ref: datetime | None = None    # anchor / last accepted beat instant
        self._beat_ref_at: float | None = None    # its receipt (monotonic)
        self._beat_at: float | None = None        # last COUNTED beat receipt (liveness)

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
        """The raw heartbeat (ib_async's own handler only stores it). Rule 4 (lead ruling,
        amended 29 Dec 2026):
        1. every credit and every anchor needs absolute plausibility (beat_instant) against
           the proven clock; no proof, a clock block, or no timezone = nothing counts;
        2. the first beat after a new socket is PROVISIONAL: kept with its arrival time and
           judged once this transport's clock proof exists, as of its arrival (proven time
           minus monotonic elapsed). Plausible: the socket's one arrival credit (liveness
           from its arrival) and the anchor. Not plausible: no credit, no anchor, and the
           credit waits for the socket's next plausible beat (r6, 30 Dec 2026: a stale first
           stamp must not cost the socket its credit; R16's floor starts at its receipt).
           Never proven: no credit, no anchor;
        3. a later beat counts only when plausible, BEAT_GAP_S or more after the reference
           (one burst can never promote twice), and its advance d (minutes between the two
           beat instants) fits max(1, e - 4) <= d <= e + 4 (e: monotonic minutes since);
        4. a plausible beat re-anchors (never a credit) only when liveness is already lost
           (no counted beat within HEARTBEAT_S) or when d exceeds that window; implausible
           beats are ignored outright and never become the anchor;
        5. (R13) a beat whose UTC minute is not newer than the high-water mark (the newest
           beat ever credited or anchored, kept across resets and sockets) never credits and
           never anchors;
        6. (R16) after the socket's first plausible, high-water-rejected beat, or its first
           implausible judged candidate (whichever comes first), a candidate for
           the waiting arrival credit arriving less than BEAT_GAP_S after that receipt is
           ignored: it neither consumes the credit nor moves that receipt."""
        self.account_times = (self.account_times + [str(timestamp)])[-10:]
        if _minute(timestamp) is None:
            return
        now = self._mono()
        if self._beat_ref is None and self._beat_credit:
            if self._held(now):
                return                                       # R16: inside the gap, credit kept
            if self._beat_pending is None:
                self._beat_pending = (str(timestamp), now)
                self.clock_proven()
            return                                           # later beats wait for the anchor
        proven = self._proven_now()
        at = beat_instant(timestamp, proven, self._beat_tz) if proven is not None else None
        if at is None or (self._beat_hwm is not None and at <= self._beat_hwm):
            return                                           # implausible / unproven / not newer
        live = self._beat_at is not None and 0 <= now - self._beat_at <= HEARTBEAT_S
        if self._beat_ref is None or self._beat_ref_at is None:
            if not live:
                self._beat_ref, self._beat_ref_at = at, now  # anchor only (no credit left)
                self._beat_hwm = at
            return
        gap = now - self._beat_ref_at
        if gap < BEAT_GAP_S:
            return
        e, d = gap / 60.0, (at - self._beat_ref).total_seconds() / 60.0
        if max(1.0, e - BEAT_SLACK_MIN) <= d <= e + BEAT_SLACK_MIN:
            self._beat_ref, self._beat_ref_at, self._beat_at = at, now, now
            self._beat_hwm = at
            self._stamped()
        elif d > e + BEAT_SLACK_MIN or not live:
            self._beat_ref, self._beat_ref_at = at, now      # re-anchor, never a credit
            self._beat_hwm = at

    def clock_proven(self) -> None:
        """Judge the provisional first beat once the proven clock exists (called on arrival
        and by the owner after each clock proof). Its credit is consumed, except when the beat
        is implausible, or plausible but not newer than the high-water mark (R13): then the
        credit waits."""
        if self._beat_pending is None or not self._beat_credit:
            return
        stamp, arrived = self._beat_pending
        if self._held(arrived):
            self._beat_pending = None                        # R16: ignored, credit kept
            return
        proven = self._proven_now()
        if proven is None:
            return                                           # still provisional
        self._beat_pending, self._beat_credit = None, False
        try:
            at_arrival = proven - timedelta(seconds=max(0.0, self._mono() - arrived))
        except Exception:  # noqa: BLE001 - unreadable = no credit
            return
        at = beat_instant(stamp, at_arrival, self._beat_tz)
        if at is None:
            # stale first beat (Risk, 30 Dec 2026, real Gateway A r6): no credit, no anchor, no
            # high-water mark; the slot is freed and the one credit waits for the next candidate,
            # judged at its own receipt. R16's floor starts at this receipt (set once, never
            # moved), so a stale stamp cannot open a burst for a cached newer minute either.
            self._beat_credit = True
            if self._beat_held_at is None:
                self._beat_held_at = arrived
            return
        if self._beat_hwm is not None and at <= self._beat_hwm:
            # R13: a cached minute already credited/anchored (e.g. the connect batch after a
            # reconnect): no credit, no anchor; the socket's one arrival credit waits for the
            # next beat that is plausible AND newer (the next genuine tick, <= one cadence)
            # arriving BEAT_GAP_S or more after this receipt (R16: a burst never jumps the gap)
            self._beat_credit = True
            if self._beat_held_at is None:
                self._beat_held_at = arrived
            return
        self._beat_ref, self._beat_ref_at, self._beat_at = at, arrived, arrived
        self._beat_hwm = at
        self._stamped()

    def _held(self, arrived: float) -> bool:
        """R16: a waiting arrival credit is not claimable by a receipt less than BEAT_GAP_S
        after the socket's first plausible, high-water-rejected or implausible judged
        candidate (or before it)."""
        held = self._beat_held_at
        return held is not None and arrived - held < BEAT_GAP_S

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
            regime = regime_of(val)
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
