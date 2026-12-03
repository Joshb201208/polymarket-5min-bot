"""Request-scoped account reads and the entry proof built from them.

ib_async 2.1.0 drops the reqId before it emits accountSummaryEvent / accountValueEvent
(wrapper.accountSummary, wrapper.accountUpdateMulti), so a late row from an earlier,
timed-out or cancelled request is indistinguishable there from a current one. The
adapter therefore hooks the two wrapper callbacks the decoder dispatches by name
(decoder.wrap -> getattr(wrapper, name) at call time) and keeps rows per reqId:
a refresh accepts only rows for its own reqId that arrive before its own end marker;
everything else is discarded.

Every input that can permit an entry comes from the two requests of THIS refresh:
- reqAccountSummary (summary tags + $LEDGER:ALL), and
- reqAccountUpdatesMulti(account, modelCode="") - the account-updates values
  (AccountReady, TradingType-S, -S segments, SettledCashByDate) under their own reqId,
  ended by accountUpdateMultiEnd. The connect-time stream is never used for entries.
https://www.interactivebrokers.com/docs/tws-api/doc/accounts/summary
https://interactivebrokers.github.io/tws-api/interfaceIBApi_1_1EClient.html (reqAccountUpdatesMulti)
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
        for row_name, end_name, multi in (("accountSummary", "accountSummaryEnd", False),
                                          ("accountUpdateMulti", "accountUpdateMultiEnd", True)):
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


def proof_gaps(summary: Capture, snapshot: Capture, *, config_regime: str | None) -> list[str]:
    """Why this refresh does not prove the account for entries ([] = proven)."""
    gaps: list[str] = []
    if summary.conflict or snapshot.conflict:
        gaps.append("contradictory duplicate rows")
    s, m = summary.rows, snapshot.rows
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
    ready = {r.value.strip().casefold() for (t, _), r in m.items() if t == "AccountReady"}
    if ready != {"true"}:
        gaps.append(f"AccountReady {sorted(ready) or 'absent'}")
    trading = {"".join(ch for ch in r.value.lower() if ch.isalnum())
               for (t, _), r in m.items() if t == "TradingType-S"}
    regime = TRADING_TYPES.get(next(iter(trading))) if len(trading) == 1 else None
    if regime is None:
        gaps.append(f"TradingType-S {sorted(trading) or 'absent'}")
    elif config_regime is not None and regime != config_regime:
        gaps.append(f"TradingType-S changed {config_regime}->{regime} on this connection")
    if regime == "regt" and _num(getattr(s.get(("SMA", "USD")), "value", None)) is None:
        gaps.append("SMA USD (Reg T)")
    return gaps


def regime_of(snapshot: Capture) -> str | None:
    trading = {"".join(ch for ch in r.value.lower() if ch.isalnum())
               for (t, _), r in snapshot.rows.items() if t == "TradingType-S"}
    return TRADING_TYPES.get(next(iter(trading))) if len(trading) == 1 else None
