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
- a raw pinned updateAccountValue within ACCOUNT_PROOF_TTL_S. updateAccountTime is
  recorded but never renews liveness (it carries no account). Silence fails closed.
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
    "NetLiquidation", "TotalCashValue", "BuyingPower", "EquityWithLoanValue",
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


class _Acct:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], Row] = {}
        self.download_done = False
        self.regime: str | None = None
        self.regime_conflict = False
        self.last_row: float | None = None


class StreamProof:
    """The legacy account stream of one socket connection, from raw wrapper callbacks.
    Rows are kept per account (the pin is learned after connectAsync's download) and
    judged for the pinned account only."""

    def __init__(self, account: Any, mono: Any, ttl_s: float, revoke: Any):
        self._account, self._mono, self.ttl_s, self._revoke = account, mono, ttl_s, revoke
        self._hooked: Any = None
        # Readiness incarnation: bumped on every reset and every change of readiness or
        # regime state. A permit carries the value captured before its summary was sent.
        self.incarnation = 0
        self.reset()

    def reset(self) -> None:
        """A new socket connection: nothing from the previous one counts."""
        self.incarnation += 1
        self._accts: dict[str, _Acct] = {}
        self.account_times: list[str] = []   # updateAccountTime payloads (instrumented only)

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
            self._accts.setdefault(account, _Acct()).download_done = True
            if orig_end is not None:
                orig_end(account)

        def stamp(timestamp: str) -> None:
            self.account_times = (self.account_times + [str(timestamp)])[-10:]
            if orig_time is not None:
                orig_time(timestamp)

        wrapper.updateAccountValue, wrapper.accountDownloadEnd, wrapper.updateAccountTime = value, end, stamp

    def on_value(self, tag: str, val: str, currency: str, account: str) -> None:
        if not account:
            return
        a = self._accts.setdefault(account, _Acct())
        a.last_row = self._mono()
        prior = a.rows.get((tag, currency))
        a.rows[(tag, currency)] = Row(account, tag, val, currency)
        pinned = account == self._account()
        if tag == "AccountReady":
            ready = str(val).strip().casefold() == "true"
            if (pinned or not self._account()) and (
                    prior is None or (prior.value.strip().casefold() == "true") != ready):
                self.incarnation += 1                  # false->true needs a refresh sent after it
            if not ready and pinned:
                self._revoke(f"AccountReady {str(val).strip() or 'empty'}")
        elif tag == "TradingType-S":
            regime = TRADING_TYPES.get("".join(ch for ch in str(val).lower() if ch.isalnum()))
            if regime is None or (a.regime is not None and regime != a.regime):
                a.regime_conflict = True
                if pinned or not self._account():
                    self.incarnation += 1
                if pinned:
                    self._revoke(f"TradingType-S {val!r} on this connection")
            else:
                a.regime = regime

    def regime(self) -> str | None:
        a = self._pinned()
        return None if a.regime_conflict else a.regime

    def reason(self) -> str | None:
        """Why the stream does not (or no longer) prove readiness and regime (None: it does)."""
        a = self._pinned()
        if not a.download_done:
            return "account download not complete on this connection"
        if a.regime is None or a.regime_conflict:
            return "TradingType-S not proven on this connection"
        ready = a.rows.get(("AccountReady", ""))
        if ready is None or ready.value.strip().casefold() != "true":
            return "AccountReady not true"
        if a.last_row is None or not 0 <= self._mono() - a.last_row <= self.ttl_s:
            return f"no account-stream update for the pinned account in {self.ttl_s:.0f} s"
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
    # Actual USD funding: the ledger's USD wallet from this summary ($LEDGER:ALL).
    if _num(getattr(s.get(("CashBalance", "USD")), "value", None)) is None:
        gaps.append("CashBalance USD (ledger)")
    return gaps
