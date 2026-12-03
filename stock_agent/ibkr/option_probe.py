"""The IBKR option probe lane (lead, 3 Dec 2026; spec
notes/options_desk/IBKR_OPTION_PROBE_LANE_SPEC_2026-12-03.md).

ONE operator-ticketed structure, sent once: a 1-lot bull call debit spread (BUY a
guaranteed BAG, SMART, 1:1) on an owner-backed underlying, all-in <= OPTION_PROBE_ALL_IN_MAX.
Pure logic only (no I/O): the store (orders_store) runs ``apply`` inside the same BEGIN
IMMEDIATE as the F6 debit, the W3 never-twice check and the send-log rows; the client
hooks call ``is_probe_structure`` for the M9 exemption and the close permission.

Rulings carried over from the stock probe (entry_fence): F6 (the all-in cost is debited
against the SAME day and cumulative counters and never refunded), W3 (one ref, never
twice), P1a (one gateway-checked instant, entry_fence.check_probe_clock), P1b (cost >
notional + fees), W9 (anything not proven to be exactly the pinned structure is held,
never guessed). Stage stays capped at 2 (entry_fence.STAGE_CAP); this lane is usable only
at effective stage 2, i.e. after the stock Stage 1 probe was accepted.

Unknown, malformed or missing anything = no send.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from collections.abc import Iterable, Mapping
from typing import Any

from stock_agent.ibkr import entry_fence
from stock_agent.ibkr.entry_fence import FenceRefused

OPTION_PROBE_ALL_IN_MAX = Decimal("200.00")   # lead: all-in <= $200 (debit x 100 + open fees)
DEBIT_CEILING_MAX = Decimal("1.85")           # O1: per share; also <= half the width
# O1: the all-in cap reserves the 4-leg round trip (open 2 + close 2) at the SMART worst
# case per contract (fees.py option_fee_bound, sell side incl. SEC/TAF reserve)
ROUND_TRIP_FEE_RESERVE = Decimal("14.3852")
MULTIPLIER = 100
UNDERLYINGS = frozenset({"SMH", "NVDA"})      # owner-backed (deck watch list, owner directive)
DTE_MIN, DTE_MAX = 21, 60                     # desk DTE window (options_settings)
# B3 (lead ruling 3 Dec): fees.py's certified schedule ends 2026-12-31. Until a certified
# 2027 row is approved, the expiry is hard-capped here. The 31 Dec 2026 contract is a
# weekly (Thu, 1 Jan holiday), so the one non-monthly expiry allowed is exactly that date.
FEE_ROW_LAST_EXPIRY = date(2026, 12, 31)
OI_MIN = 100
QUOTE_AGE_MAX_S = 30.0                        # X5: admission and pre-socket recheck (idea stage 120 s)
LEG_SPREAD_MAX = Decimal("0.15")              # of the leg mid
SPOT_MOVE_MAX = Decimal("0.01")               # between pricing and the socket
TICK = Decimal("0.01")
WIDTH_MIN, WIDTH_MAX = Decimal("1.00"), Decimal("5.00")   # O1 operator-pinned narrow spread
OPEN_EDGE = timedelta(minutes=15)             # option quotes settle after the open
CLOSE_EDGE = timedelta(minutes=10)            # B8: not_after <= min(15:00 ET, close - 10 min)
LATEST_NOT_AFTER_ET = (15, 0)
REQUIRED_STAGE = 2
PROBE_REF_PREFIX = "sa-oprobe-"
BLOCK_CODES = frozenset({354, 10089, 10090, 10167, 10186, 10197})

TICKET_KEYS = ("account", "underlying", "underlying_con_id", "expiry", "right", "long_strike", "short_strike",
               "long_con_id", "short_con_id", "ratio", "exchange", "side", "qty", "order_type", "debit_ceiling",
               "max_cost", "tif", "outside_rth", "session", "not_after")
RECORD_KEYS = ("ref", "at", "account", "underlying", "expiry", "right", "long_strike", "short_strike",
               "long_con_id", "short_con_id", "session", "debit_ceiling", "max_cost", "limit", "cost")


def is_probe_ref(ref: Any) -> bool:
    s = str(ref or "")
    tail = s[len(PROBE_REF_PREFIX):]
    return s.startswith(PROBE_REF_PREFIX) and len(tail) == 12 and all(c in "0123456789abcdef" for c in tail)


def _dec(v: Any, what: str) -> Decimal:
    if isinstance(v, bool):
        raise ValueError(f"{what} is not a number")
    try:
        d = Decimal(str(v).strip())
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"{what} is not a number") from e
    if not d.is_finite() or d <= 0:
        raise ValueError(f"{what} must be a finite positive number")
    return d


def _con(v: Any, what: str) -> str:
    s = str(v).strip()
    if not s.isdigit() or int(s) <= 0:
        raise ValueError(f"{what} must be a qualified conId")
    return s


def _is_standard_monthly(d: date) -> bool:
    """Third Friday, or the Thursday before it when that Friday is not a session."""
    if d.weekday() == 4 and 15 <= d.day <= 21:
        return True
    if d.weekday() == 3 and 14 <= d.day <= 20:
        return entry_fence.session_hours(d + timedelta(days=1)) is None
    return False


def validate_ticket(t: Mapping[str, Any]) -> dict[str, str]:
    """The operator ticket, normalised to strings; raises ValueError on anything off-spec."""
    if not isinstance(t, Mapping):
        raise ValueError("an option probe ticket is a mapping")
    missing = [k for k in TICKET_KEYS if t.get(k) in (None, "")]
    extra = sorted(set(t) - set(TICKET_KEYS))
    if missing or extra:
        raise ValueError(f"an option probe ticket needs exactly {list(TICKET_KEYS)} (missing {missing}, extra {extra})")
    out = {k: str(t[k]).strip() for k in TICKET_KEYS}
    if out["underlying"] not in UNDERLYINGS:
        raise ValueError(f"the option probe underlying must be one of {sorted(UNDERLYINGS)}")
    for k in ("underlying_con_id", "long_con_id", "short_con_id"):
        out[k] = _con(out[k], k)
    if len({out["underlying_con_id"], out["long_con_id"], out["short_con_id"]}) != 3:
        raise ValueError("the underlying and the two legs must be three different conIds")
    if out["right"] != "C":
        raise ValueError("the option probe is a call spread (right C)")
    lo, hi = _dec(out["long_strike"], "long_strike"), _dec(out["short_strike"], "short_strike")
    if not lo < hi:
        raise ValueError("a bull call spread buys the lower strike (long_strike < short_strike)")
    if not WIDTH_MIN <= hi - lo <= WIDTH_MAX or any((k * 2) != (k * 2).to_integral_value() for k in (lo, hi)):
        raise ValueError(f"the probe width must be {WIDTH_MIN}-{WIDTH_MAX} on 0.50 strikes (O1 narrow spread)")
    ceiling = _dec(out["debit_ceiling"], "debit_ceiling")
    if ceiling > DEBIT_CEILING_MAX or ceiling > (hi - lo) / 2:
        raise ValueError(f"debit_ceiling must be <= {DEBIT_CEILING_MAX} and <= half the width ({(hi - lo) / 2})")
    if ceiling != ceiling.quantize(TICK):
        raise ValueError("debit_ceiling must be in whole cents")
    max_cost = _dec(out["max_cost"], "max_cost")
    if max_cost > OPTION_PROBE_ALL_IN_MAX:
        raise ValueError(f"max_cost must be <= {OPTION_PROBE_ALL_IN_MAX} USD all-in")
    if not ceiling * MULTIPLIER + ROUND_TRIP_FEE_RESERVE <= max_cost:
        raise ValueError(f"max_cost must cover debit_ceiling x 100 + the {ROUND_TRIP_FEE_RESERVE} USD "
                         "round-trip fee reserve")
    fixed = {"ratio": "1:1", "exchange": "SMART", "side": "BUY", "qty": "1", "order_type": "LMT", "tif": "DAY"}
    bad = [k for k, v in fixed.items() if out[k] != v]
    if bad:
        raise ValueError(f"the option probe ticket pins {fixed} (wrong: {bad})")
    if out["outside_rth"].lower() != "false":
        raise ValueError("the option probe ticket is outsideRth false")
    out["outside_rth"] = "false"
    try:
        expiry = datetime.strptime(out["expiry"], "%Y%m%d").date()
        session = date.fromisoformat(out["session"])
    except ValueError as e:
        raise ValueError("expiry is YYYYMMDD and session is YYYY-MM-DD") from e
    hours = entry_fence.session_hours(session)
    if hours is None:
        raise ValueError(f"the session {session} is not a NY trading day")
    if expiry > FEE_ROW_LAST_EXPIRY:
        raise ValueError(f"expiry {expiry} is beyond the certified fee schedule ({FEE_ROW_LAST_EXPIRY})")
    if not (_is_standard_monthly(expiry) or expiry == FEE_ROW_LAST_EXPIRY) or entry_fence.session_hours(expiry) is None:
        raise ValueError(f"expiry {expiry} is not a standard monthly or the 31 Dec 2026 expiry session")
    if not DTE_MIN <= (expiry - session).days <= DTE_MAX:
        raise ValueError(f"expiry must be {DTE_MIN}-{DTE_MAX} calendar days after the session")
    na = datetime.fromisoformat(out["not_after"])
    if na.tzinfo is None or na.utcoffset() != timedelta(0):
        raise ValueError("not_after must be UTC with a time zone (e.g. +00:00)")
    latest = min(hours[1] - CLOSE_EDGE, hours[0].replace(hour=LATEST_NOT_AFTER_ET[0], minute=LATEST_NOT_AFTER_ET[1]))
    if not hours[0] + OPEN_EDGE < na <= latest:
        raise ValueError("not_after must be after open + 15 min and at or before min(15:00 ET, close - 10 min)")
    out["not_after"] = na.isoformat()
    return out


# ------------------------------------------------------------------ quotes and price
def _age_faults(bid_age: float | None, ask_age: float | None) -> list[str]:
    out = []
    for side, age in (("bid", bid_age), ("ask", ask_age)):
        if type(age) not in (int, float) or not math.isfinite(age) or not 0 <= age <= QUOTE_AGE_MAX_S:
            out.append(f"{side} age {age} s (max {QUOTE_AGE_MAX_S:g})")
    return out


@dataclass(frozen=True)
class LegQuote:
    con_id: int
    bid: Decimal | None
    ask: Decimal | None
    bid_size: Decimal | None
    ask_size: Decimal | None
    bid_age_s: float | None         # X5/X6: gateway-observed age of EACH side, independently
    ask_age_s: float | None
    market_data_type: int | None
    initial_cache_cleared: bool     # X6: no pre-epoch cached tick survives
    open_interest: float | int | None   # ib_async reports a float (nan when absent)
    min_tick: Decimal | None        # from the leg's contract details
    epoch: str                      # connection epoch the ticks arrived on
    error_codes: frozenset[int] = frozenset()


def check_leg_quote(q: LegQuote | None, con_id: str, *, epoch: str) -> None:
    """X6: per leg, raises FenceRefused unless the leg has a fresh, live, two-sided, liquid
    quote from THIS connection (``epoch``) with a one-cent tick."""
    if q is None or type(q.con_id) is not int or str(q.con_id) != con_id:
        raise FenceRefused(f"no quote for leg conId {con_id}")
    why = []
    if not epoch or q.epoch != epoch:
        why.append("quote from another connection")
    if q.min_tick != TICK:
        why.append(f"min tick {q.min_tick} (only {TICK} is supported)")
    if q.error_codes & BLOCK_CODES:
        why.append(f"market data error {sorted(q.error_codes & BLOCK_CODES)}")
    if type(q.market_data_type) is not int or q.market_data_type != 1:
        why.append(f"market data type {q.market_data_type} (live 1 required)")
    if q.initial_cache_cleared is not True:
        why.append("initial cache not cleared")
    nums = (q.bid, q.ask, q.bid_size, q.ask_size)
    if any(v is None or not v.is_finite() or v <= 0 for v in nums):
        why.append("not two-sided with sizes")
    elif q.bid > q.ask:  # type: ignore[operator]
        why.append("crossed")
    elif (q.ask - q.bid) > LEG_SPREAD_MAX * (q.ask + q.bid) / 2:  # type: ignore[operator]
        why.append(f"leg spread over {LEG_SPREAD_MAX:%} of mid")
    why.extend(_age_faults(q.bid_age_s, q.ask_age_s))
    oi = q.open_interest     # ib_async defaults callOpenInterest to nan when tick 101 never came
    if type(oi) not in (int, float) or not math.isfinite(oi) or oi < OI_MIN:
        why.append(f"open interest {q.open_interest} (min {OI_MIN})")
    if why:
        raise FenceRefused(f"leg {con_id}: " + "; ".join(why))


def probe_limit(ticket: Mapping[str, str], long_q: LegQuote, short_q: LegQuote, *, epoch: str) -> Decimal:
    """Per-share BAG debit: min(ceiling, natural, mid + 25% of (natural - mid)), rounded
    DOWN to the cent. Both legs must pass check_leg_quote. Raises FenceRefused."""
    check_leg_quote(long_q, ticket["long_con_id"], epoch=epoch)
    check_leg_quote(short_q, ticket["short_con_id"], epoch=epoch)
    natural = long_q.ask - short_q.bid  # type: ignore[operator]
    mid = (long_q.ask + long_q.bid) / 2 - (short_q.ask + short_q.bid) / 2  # type: ignore[operator]
    width = Decimal(ticket["short_strike"]) - Decimal(ticket["long_strike"])
    if not 0 < mid <= natural < width:
        raise FenceRefused(f"implausible spread prices (mid {mid}, natural {natural}, width {width})")
    limit = min(Decimal(ticket["debit_ceiling"]), natural, mid + (natural - mid) / 4).quantize(TICK, ROUND_DOWN)
    if limit <= 0:
        raise FenceRefused("the probe limit rounds to zero")
    return limit


@dataclass(frozen=True)
class SpotQuote:
    """O3/B7: the underlying from the IBKR current connection (type 1), never PriceService."""
    con_id: int
    bid: Decimal | None
    ask: Decimal | None
    bid_size: Decimal | None
    ask_size: Decimal | None
    bid_age_s: float | None
    ask_age_s: float | None
    market_data_type: int | None
    initial_cache_cleared: bool
    epoch: str


def check_spot_quote(q: SpotQuote | None, con_id: str, *, epoch: str) -> Decimal:
    """Raises FenceRefused unless the underlying quote is live, two-sided with sizes, from
    this connection and <= QUOTE_AGE_MAX_S old on EACH side; returns the mid."""
    if q is None or type(q.con_id) is not int or str(q.con_id) != con_id:
        raise FenceRefused(f"no IBKR quote for the underlying conId {con_id}")
    why = []
    if not epoch or q.epoch != epoch:
        why.append("quote from another connection")
    if type(q.market_data_type) is not int or q.market_data_type != 1:
        why.append(f"market data type {q.market_data_type} (live 1 required)")
    if q.initial_cache_cleared is not True:
        why.append("initial cache not cleared")
    nums = (q.bid, q.ask, q.bid_size, q.ask_size)
    if any(v is None or not v.is_finite() or v <= 0 for v in nums):
        why.append("not two-sided with sizes")
    elif q.bid > q.ask:  # type: ignore[operator]
        why.append("crossed")
    why.extend(_age_faults(q.bid_age_s, q.ask_age_s))
    if why:
        raise FenceRefused("underlying: " + "; ".join(why))
    return (q.bid + q.ask) / 2  # type: ignore[operator]


def check_spot_move(priced: Decimal | None, now: Decimal | None) -> None:
    if priced is None or now is None or not priced.is_finite() or not now.is_finite() or priced <= 0 or now <= 0:
        raise FenceRefused("the underlying price (IBKR, live) is unknown")
    if abs(now - priced) / priced > SPOT_MOVE_MAX:
        raise FenceRefused(f"the underlying moved more than {SPOT_MOVE_MAX:%} since pricing")


# ------------------------------------------------------------------ the order and its check
@dataclass(frozen=True)
class OptionProbeOrder:
    """Built by the client's dedicated option-probe path from the BAG as sent."""
    ref: str
    stage: int                      # process config stage (can only lower the durable one)
    account: str
    underlying: str
    underlying_con_id: int | None
    expiry: str
    right: str
    long_strike: Decimal | None
    short_strike: Decimal | None
    long_con_id: int | None
    short_con_id: int | None
    ratio: str
    exchange: str                   # the BAG exchange; every ComboLeg must match (leg_exchanges)
    leg_exchanges: tuple[str, ...]
    side: str
    qty: Decimal | None
    order_type: str
    guaranteed: bool
    limit: Decimal | None           # per-share debit
    cost: Decimal | None            # all-in USD (limit x 100 + open fee bound)
    tif: str
    outside_rth: bool | None
    ny_day: date | None
    at: datetime | None             # the one gateway-checked instant (P1a)


def check_ticket(o: OptionProbeOrder, t: Mapping[str, str]) -> None:
    if o.at is None or o.at.tzinfo is None:
        raise FenceRefused("the clock is unknown (option probe ticket window)")
    try:
        hours = entry_fence.session_hours(date.fromisoformat(t["session"]))
    except Exception:  # noqa: BLE001
        hours = None

    def eq_dec(a: Decimal | None, b: str) -> bool:
        return a is not None and a.is_finite() and a == Decimal(b)

    checks = (
        ("account", o.account == t["account"]), ("underlying", o.underlying == t["underlying"]),
        ("underlying conId", str(o.underlying_con_id or "") == t["underlying_con_id"]),
        ("expiry", o.expiry == t["expiry"]), ("right", o.right == t["right"]),
        ("long strike", eq_dec(o.long_strike, t["long_strike"])),
        ("short strike", eq_dec(o.short_strike, t["short_strike"])),
        ("long conId", str(o.long_con_id or "") == t["long_con_id"]),
        ("short conId", str(o.short_con_id or "") == t["short_con_id"]),
        ("ratio", o.ratio == t["ratio"]),
        ("exchange", o.exchange == t["exchange"] and len(o.leg_exchanges) == 2
         and all(x == t["exchange"] for x in o.leg_exchanges)),
        ("side", o.side == t["side"] == "BUY"),
        ("quantity", o.qty is not None and o.qty == 1 == Decimal(t["qty"])),
        ("order type", o.order_type == t["order_type"] == "LMT"), ("guaranteed", o.guaranteed is True),
        ("tif", o.tif == "DAY" == t["tif"]), ("outsideRth", o.outside_rth is False and t["outside_rth"] == "false"),
        ("limit", o.limit is not None and o.limit.is_finite() and 0 < o.limit <= Decimal(t["debit_ceiling"])
         and o.limit == o.limit.quantize(TICK)),
        # P1b + O1: the debit is the all-in cost: notional plus the round-trip fee reserve
        ("all-in", o.cost is not None and o.cost.is_finite() and o.limit is not None and o.limit.is_finite()
         and o.limit * MULTIPLIER + ROUND_TRIP_FEE_RESERVE <= o.cost <= Decimal(t["max_cost"])),
        ("session", hours is not None and hours[0] + OPEN_EDGE <= o.at < min(
            hours[1] - CLOSE_EDGE, hours[0].replace(hour=LATEST_NOT_AFTER_ET[0], minute=LATEST_NOT_AFTER_ET[1]))),
        ("session day", hours is not None and o.ny_day is not None
         and o.ny_day.isoformat() == t["session"] == o.at.astimezone(hours[0].tzinfo).date().isoformat()),
        ("not_after", o.at < datetime.fromisoformat(t["not_after"])))
    bad = [name for name, ok in checks if not ok]
    if bad:
        raise FenceRefused(f"the order does not match the option probe ticket ({', '.join(bad)})")


# ------------------------------------------------------------------ durable lane state
# Lane status (O2/X3, lead + options risk reviewer, 3 Dec 2026):
#   idle                     no consumed ticket (a ticket may be stored)
#   pending_send             COMMITted, socket not proven: ambiguous on crash -> HOLD on load
#   not_sent_recheck_failed  a synchronous check failed BEFORE placeOrder (durable, explicit);
#                            the operator may approve ONE replacement ticket from here only
#   hold                     W9: placeOrder raised / crashed / unresolved; no replacement ever
#   sent                     placeOrder returned; awaiting fills or a proven terminal
#   open                     both legs proven held (+1 / -1)
#   closed                   proven flat after a fill, or proven terminal unfilled
#   cleared_no_send          X3a audited clear of a never-sent hold: API-proven same session, or
#                            owner-attested (statement reviewed: no trade) in a later session
#   manual_reconcile         owner attested a trade DID happen: stocks stay paused, no tool exit
# The F6 debit is never refunded in any transition.
STATUSES = ("idle", "pending_send", "not_sent_recheck_failed", "hold", "sent", "open", "closed",
            "cleared_no_send", "manual_reconcile")
LIVE = frozenset({"pending_send", "hold", "sent", "open", "manual_reconcile"})     # M9 / stage-change relevant
MAX_REPLACEMENTS = 1
_TRANSITIONS = {
    "sent": {"pending_send"},
    "not_sent_recheck_failed": {"pending_send"},
    "hold": {"pending_send", "sent", "open"},
    "open": {"sent", "hold"},
    "closed": {"sent", "open", "hold"},
}


def fresh_state() -> dict[str, Any]:
    return {"ticket": None, "ticket_rev": 0, "status": "idle", "record": None, "perm_id": None,
            "order_id": None, "client_id": None, "sent_ever": False, "replaces_used": 0, "history": []}


def bind_order_id(lane: dict[str, Any], *, ref: str, order_id: int, client_id: int) -> dict[str, Any]:
    """P2a: the API orderId (per clientId) is bound durably inside consume, in
    pending_send, BEFORE placeOrder; once, never rebound."""
    r = lane["record"]
    if r is None or r["ref"] != ref or lane["status"] != "pending_send":
        raise ValueError("an orderId is bound only to the pending_send probe record")
    if type(order_id) is not int or order_id <= 0 or type(client_id) is not int or client_id < 0:
        raise ValueError("orderId must be a positive int and clientId a non-negative int")
    if lane.get("order_id") is not None or lane.get("client_id") is not None:
        raise ValueError("the option probe orderId is already bound")
    return dict(lane, order_id=order_id, client_id=client_id)


def record(ticket: Mapping[str, str], o: OptionProbeOrder, at: datetime) -> dict[str, str]:
    if not is_probe_ref(o.ref):
        raise ValueError(f"the option probe ref must be {PROBE_REF_PREFIX}<12 hex>")
    when = at.astimezone(timezone.utc).isoformat()
    r = {k: ticket[k] for k in RECORD_KEYS if k in ticket}
    r.update(ref=o.ref, at=when, limit=str(o.limit), cost=str(o.cost))
    return _record(r)


def _record(r: Any) -> dict[str, str]:
    if not isinstance(r, dict) or set(r) != set(RECORD_KEYS) or \
            not all(isinstance(v, str) and v for v in r.values()) or not is_probe_ref(r["ref"]):
        raise ValueError(f"the option probe record needs exactly {list(RECORD_KEYS)}")
    return {k: r[k] for k in RECORD_KEYS}


def apply(fence: dict[str, Any], lane: dict[str, Any], o: OptionProbeOrder, *,
          ticket_rev: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """The new (entry fence, option lane) states after consuming the ticket for ``o``.
    Runs inside the store's BEGIN IMMEDIATE together with the W3 check and the send rows;
    COMMIT leaves the lane in pending_send (O2b). Raises FenceRefused (the caller rolls
    back; the ticket stays unconsumed)."""
    if o.stage not in entry_fence.STAGES:
        raise FenceRefused("entry stage unknown")
    stage = entry_fence.effective_stage(fence, o.stage)
    if stage != REQUIRED_STAGE:
        raise FenceRefused(f"the option probe sends only at effective stage {REQUIRED_STAGE} (now {stage})")
    if not is_probe_ref(o.ref):
        raise FenceRefused(f"the option probe ref must be {PROBE_REF_PREFIX}<12 hex>")
    if lane["status"] != "idle" or lane["record"] is not None:
        raise FenceRefused(f"the option probe lane is {lane['status']}: no send (one structure, never re-armed)")
    t = lane["ticket"]
    if t is None:
        raise FenceRefused("the option probe needs an operator-approved ticket (none stored)")
    if type(ticket_rev) is not int or ticket_rev != lane["ticket_rev"]:
        raise FenceRefused(f"the option probe ticket revision changed (intent {ticket_rev!r}, "
                           f"stored {lane['ticket_rev']}): revalidate")
    check_ticket(o, t)
    assert o.ny_day is not None and o.cost is not None and o.at is not None
    day = fence["day"]
    if day is not None and o.ny_day.isoformat() < day:
        raise FenceRefused(f"the New York day went backwards ({o.ny_day} after {day})")
    day_usd = fence["day_usd"] if day == o.ny_day.isoformat() else Decimal(0)
    # F6: the same staged counters as stock entries, debited here, never refunded
    if day_usd + o.cost > fence["day_cap"]:
        raise FenceRefused(f"today's new-entry notional would be {day_usd + o.cost} USD; day cap {fence['day_cap']} USD")
    if fence["cum_usd"] + o.cost > fence["cum_cap"]:
        raise FenceRefused(f"cumulative entry notional would be {fence['cum_usd'] + o.cost} USD; "
                           f"cap {fence['cum_cap']} USD")
    new_fence = dict(fence, day=o.ny_day.isoformat(), day_usd=day_usd + o.cost, cum_usd=fence["cum_usd"] + o.cost)
    new_lane = dict(lane, ticket=None, status="pending_send", record=record(t, o, o.at))
    return new_fence, new_lane


def transition(lane: dict[str, Any], to: str, *, ref: str, perm_id: int | None = None) -> dict[str, Any]:
    """A proven lane transition for the recorded ref (raises ValueError otherwise).
    not_sent_recheck_failed is only for a failure BEFORE placeOrder (O2c); a crash or an
    exception inside or after placeOrder goes to hold. The broker permId is bound once,
    when first known (sent, or later on a hold/open lookup) and can never change."""
    r = lane["record"]
    if r is None or r["ref"] != ref:
        raise ValueError("no option probe record for that ref")
    if lane["status"] not in _TRANSITIONS.get(to, ()):
        raise ValueError(f"option probe {lane['status']} -> {to} is not allowed")
    if to == "sent" and lane.get("order_id") is None:
        raise ValueError("bind the orderId (bind_order_id, inside consume) before the probe is sent")
    new = dict(lane, status=to)
    if perm_id is not None:
        if type(perm_id) is not int or perm_id <= 0 or to == "not_sent_recheck_failed":
            raise ValueError("a permId is a positive int and only exists once placeOrder ran")
        if lane.get("perm_id") not in (None, perm_id):
            raise ValueError("the option probe permId is already bound to a different value")
        new["perm_id"] = perm_id
    if to in ("sent", "open"):
        new["sent_ever"] = True
    if to == "not_sent_recheck_failed":
        new["history"] = [*lane["history"], dict(r, outcome="not_sent_recheck_failed")]
    return new


def operator_action(lane: dict[str, Any], *, approve: Mapping[str, Any] | None = None, revoke: bool = False,
                    clear_no_send: Any = None) -> dict[str, Any]:
    """approve-option-probe / revoke-option-probe / audited clear. Every approve or revoke
    bumps ticket_rev. A replacement ticket only from not_sent_recheck_failed, at most once
    (O2); the clear (X3) never re-arms."""
    new = dict(lane)
    if sum(x is not None and x is not False for x in (approve, revoke or None, clear_no_send)) > 1:
        raise ValueError("one option probe operator action at a time")
    if approve is not None:
        st = lane["status"]
        if st == "not_sent_recheck_failed":
            if lane["replaces_used"] >= MAX_REPLACEMENTS:
                raise ValueError("the one replacement option probe ticket was already used")
            new.update(status="idle", record=None, perm_id=None, order_id=None, client_id=None, sent_ever=False,
                       replaces_used=lane["replaces_used"] + 1)
        elif st != "idle" or lane["record"] is not None:
            raise ValueError(f"the option probe lane is {st}: a new ticket could never be used")
        new["ticket"] = validate_ticket(approve)
    if revoke:
        new["ticket"] = None
    if approve is not None or revoke:
        new["ticket_rev"] = int(lane["ticket_rev"]) + 1
    if clear_no_send is not None:
        # Only from hold: a pending_send may still be in flight in the live runner; on_load
        # turns it into hold at restart (operator process never clears a live send).
        if lane["status"] != "hold" or lane["record"] is None:
            raise ValueError("only a held option probe can be cleared")
        if lane.get("perm_id") is not None or lane.get("sent_ever") is not False:
            # P1: once the broker confirmed an id or the lane ever reached sent/open, "no
            # send" cannot be proven by empty reads; resolve by the lifecycle instead. A
            # locally pre-allocated order_id (P2a, never proven on the wire) is X3a-clearable.
            raise ValueError("the option probe has a broker-confirmed id or was sent; clear_no_send is refused")
        from stock_agent.ibkr import option_probe_hooks as hooks  # local: hooks imports this module
        bad = hooks.clear_proof_problem(lane, clear_no_send)
        if bad:
            raise ValueError(bad)
        trade = getattr(clear_no_send, "finding", "") == "trade"
        outcome = "manual_reconcile" if trade else "cleared_no_send"
        new.update(status=outcome,
                   history=[*lane["history"], dict(lane["record"], outcome=outcome,
                                                   order_id=str(lane.get("order_id")),
                                                   client_id=str(lane.get("client_id")), **clear_no_send.audit())])
    return new


def on_load(lane: dict[str, Any]) -> dict[str, Any]:
    """Restart: a COMMITted send that was never proven is ambiguous (W9/O2b) -> hold."""
    return dict(lane, status="hold") if lane["status"] == "pending_send" else dict(lane)


def on_stage_change(lane: dict[str, Any]) -> dict[str, Any]:
    """Any stage change revokes an unused ticket (the client refuses the change itself
    while the probe is live: see stage_change_allowed)."""
    if lane["ticket"] is None:
        return dict(lane)
    return dict(lane, ticket=None, ticket_rev=int(lane["ticket_rev"]) + 1)


def stage_change_allowed(lane: dict[str, Any]) -> bool:
    return lane["status"] not in LIVE


def dump(lane: dict[str, Any]) -> str:
    return json.dumps(lane, sort_keys=True)


def load(text: str | None) -> dict[str, Any]:
    """Raises on anything malformed (the caller refuses the send)."""
    if text is None:
        return fresh_state()
    j = json.loads(text)
    if not isinstance(j, dict) or set(j) != set(fresh_state()):
        raise ValueError("option probe state has unexpected keys")
    if type(j["ticket_rev"]) is not int or j["ticket_rev"] < 0 or j["status"] not in STATUSES \
            or type(j["replaces_used"]) is not int or not 0 <= j["replaces_used"] <= MAX_REPLACEMENTS \
            or not isinstance(j["history"], list) \
            or not (j["perm_id"] is None or (type(j["perm_id"]) is int and j["perm_id"] > 0)) \
            or not (j["order_id"] is None or (type(j["order_id"]) is int and j["order_id"] > 0)) \
            or not (j["client_id"] is None or (type(j["client_id"]) is int and j["client_id"] >= 0)) \
            or (j["order_id"] is None) != (j["client_id"] is None) or type(j["sent_ever"]) is not bool:
        raise ValueError("option probe state is malformed")
    st = dict(j)
    st["ticket"] = None if j["ticket"] is None else validate_ticket(j["ticket"])
    st["record"] = None if j["record"] is None else _record(j["record"])
    idle = st["status"] == "idle"
    if idle != (st["record"] is None) or (st["ticket"] is not None and not idle) \
            or (st["perm_id"] is not None and st["status"] in ("idle", "pending_send", "not_sent_recheck_failed",
                                                               "cleared_no_send", "manual_reconcile")) \
            or (st["sent_ever"] and st["status"] in ("idle", "pending_send", "not_sent_recheck_failed",
                                                     "cleared_no_send", "manual_reconcile")) \
            or (st["order_id"] is not None and st["status"] == "idle") \
            or (st["status"] in ("sent", "open") and not st["sent_ever"]) \
            or (st["sent_ever"] and st["order_id"] is None):
        raise ValueError("option probe state is inconsistent")
    return st


# ------------------------------------------------------------------ M9 / close permission / exits
@dataclass(frozen=True)
class WorkingOption:
    """One working non-STK order at the broker (BAG or single leg), as read fresh."""
    ref: str
    perm_id: int
    bag_action: str                                   # the order action (BAG orders are always BUY)
    legs: tuple[tuple[int, str, Decimal, int], ...]   # (conId, leg action, ratio, openClose)
    limit: Decimal | None
    qty: Decimal | None
    tif: str
    outside_rth: bool | None
    smart_routing: Any
    symbol: str
    sec_type: str
    exchange: str
    order_type: str
    leg_exchanges: tuple[str, ...]


def _pins(lane: Mapping[str, Any]) -> tuple[int, int] | None:
    r = lane.get("record")
    try:
        return (int(r["long_con_id"]), int(r["short_con_id"])) if r else None
    except Exception:  # noqa: BLE001 - malformed = no exemption
        return None


def _open_legs(long_c: int, short_c: int) -> list[tuple[int, str, Decimal]]:
    return sorted([(long_c, "BUY", Decimal(1)), (short_c, "SELL", Decimal(1))])


def _close_legs(long_c: int, short_c: int) -> list[tuple[int, str, Decimal, int]]:
    return sorted([(long_c, "SELL", Decimal(1), 2), (short_c, "BUY", Decimal(1), 2)])


def _held(positions: Mapping[Any, Any]) -> dict[int, Decimal] | None:
    """Non-zero positions by conId; None if anything is malformed (bool, NaN, junk)."""
    try:
        out = {}
        for c, q in positions.items():
            if isinstance(c, bool) or isinstance(q, bool):
                return None
            d = Decimal(q) if isinstance(q, Decimal) else Decimal(str(q))
            if not d.is_finite():
                return None
            if d != 0:
                out[int(c)] = d
        return out
    except Exception:  # noqa: BLE001 - malformed = no exemption
        return None


def m9_lane_freeze_reason(lane: Mapping[str, Any]) -> str | None:
    """D1: pending_send, hold and manual_reconcile ALWAYS freeze M9 (send unproven /
    unresolved / owner-attested trade not reconciled); so does a frozen lane (R4-4: any
    frozen value other than absent / 0 / False, malformed included)."""
    st = lane.get("status")
    if st in ("pending_send", "hold", "manual_reconcile"):
        return f"option probe {st}: M9 frozen"
    fz = lane.get("frozen")
    if not (fz is None or (type(fz) in (int, bool) and fz in (0, False))):
        return "option probe frozen: M9 frozen"
    return None


def positions_match(lane: Mapping[str, Any], positions: Mapping[int, Decimal], *, days_left: int | None,
                    underlying_unexplained: Decimal | None) -> bool:
    """B2/D1: broker positions carry no ref. Exempt only:
    - status sent: non-STK positions empty (the BAG is working, nothing filled);
    - status open: EXACTLY {long: +1, short: -1} with days_left > 1 (X1 freeze at <= 1).
    The caller must ALSO prove +1/-1 from the fill journal (own_net_qty) under the probe
    ref/permId with zero foreign quantity. +1/0 and 0/-1 are never exempt; open with {} is
    a book/broker mismatch. ``underlying_unexplained`` = broker STK qty of the underlying
    minus the bot's journaled own STK qty; anything but exactly 0 (e.g. -100 after an
    assignment) freezes. pending_send and hold never exempt (m9_lane_freeze_reason)."""
    pins = _pins(lane)
    st = lane.get("status")
    if pins is None or st not in ("sent", "open"):
        return False
    if type(underlying_unexplained) is not Decimal or not underlying_unexplained.is_finite() \
            or underlying_unexplained != 0:
        return False
    held = _held(positions)
    if held is None:
        return False
    if st == "sent":
        return not held
    return held == {pins[0]: Decimal(1), pins[1]: Decimal(-1)} and type(days_left) is int and days_left > 1


def working_match(lane: Mapping[str, Any], orders: Iterable[WorkingOption], positions: Mapping[int, Decimal], *,
                  close_refs: frozenset[str] = frozenset()) -> bool:
    """B2/D1/D2: working non-STK orders are exempt only as (i) in status sent, the one open
    BAG under the probe ref (and the lane's bound permId once known: a reused ref with
    another permId is refused) with option positions empty and
    every field as recorded (BUY, qty 1, LMT <= the recorded limit in whole cents, DAY,
    outsideRth False, SMART BAG and legs, no smartComboRoutingParams, openClose 0/1); or
    (ii) in status open, at most one recorded bot-owned close BAG (close_refs) shaped as
    is_probe_close_order while positions are exactly +1/-1. Anything else keeps M9 closed."""
    pins = _pins(lane)
    st = lane.get("status")
    if pins is None or st not in ("sent", "open"):
        return False
    rows = list(orders)
    if not rows:
        return True
    if len(rows) != 1:
        return False
    o = rows[0]
    held = _held(positions)
    if held is None:
        return False
    r = lane["record"]
    bound = lane.get("perm_id")          # the lane's own binding; never a caller-supplied value
    if o.ref == r["ref"]:
        if bound is not None and (type(o.perm_id) is not int or o.perm_id != bound):
            return False
        try:
            legs = sorted((int(c), str(a), Decimal(q)) for c, a, q, _ in o.legs)
            oc_ok = all(type(oc) is int and oc in (0, 1) for *_, oc in o.legs)
            lim_ok = (isinstance(o.limit, Decimal) and o.limit.is_finite() and 0 < o.limit <= Decimal(r["limit"])
                      and o.limit == o.limit.quantize(TICK))
        except Exception:  # noqa: BLE001
            return False
        return (st == "sent" and not held and o.bag_action == "BUY" and legs == _open_legs(*pins) and oc_ok
                and o.qty == 1 and lim_ok and o.tif == "DAY" and o.outside_rth is False
                and isinstance(o.smart_routing, (list, tuple)) and len(o.smart_routing) == 0
                and o.sec_type == "BAG" and o.symbol == r["underlying"] and o.exchange == "SMART"
                and o.order_type == "LMT" and tuple(o.leg_exchanges) == ("SMART", "SMART"))
    if o.ref in close_refs:
        return (st == "open" and held == {pins[0]: Decimal(1), pins[1]: Decimal(-1)}
                and is_probe_close_order(lane, bag_action=o.bag_action, legs=o.legs, limit=o.limit, qty=o.qty,
                                         tif=o.tif, outside_rth=o.outside_rth, smart_routing=o.smart_routing,
                                         symbol=o.symbol, sec_type=o.sec_type, exchange=o.exchange,
                                         order_type=o.order_type, leg_exchanges=o.leg_exchanges, held=positions))
    return False


def is_probe_close_order(lane: Mapping[str, Any], *, bag_action: str,
                         legs: Iterable[tuple[int, str, Decimal, int]], limit: Decimal | None, qty: Decimal | None,
                         tif: str, outside_rth: bool | None, smart_routing: Any, symbol: str, sec_type: str,
                         exchange: str, order_type: str, leg_exchanges: Iterable[str],
                         held: Mapping[int, Decimal]) -> bool:
    """B1 close permission. A BAG is always BUY (combos.build_option_order); the close of
    the bull call spread is BUY with ComboLegs (long SELL, short BUY, both openClose=2) at a
    credit or zero limit (lmtPrice <= 0), qty 1, DAY, outsideRth False, no
    smartComboRoutingParams; a SELL BAG is refused (one sign convention only); while the
    broker holds exactly
    +1 / -1. The caller re-verifies this inside its write lock against FRESH open orders
    and positions and a durable close-intent lock (one close in flight)."""
    pins = _pins(lane)
    if pins is None or lane.get("status") != "open":
        return False
    try:
        raw = list(legs)
        if not all(type(c) is int and type(a) is str and type(oc) is int
                   and isinstance(q, (int, Decimal)) and not isinstance(q, bool) for c, a, q, oc in raw):
            return False      # P3: no bool / float conIds, ratios or openClose
        got = sorted((c, a, Decimal(q), oc) for c, a, q, oc in raw)
    except Exception:  # noqa: BLE001
        return False
    if isinstance(qty, bool) or not isinstance(qty, (int, Decimal)):
        return False
    h = _held(held)
    if h is None or not isinstance(limit, Decimal) or not limit.is_finite():
        return False
    try:
        penny = limit == limit.quantize(TICK)     # harness F2: whole cents only (IBKR error 110)
    except Exception:  # noqa: BLE001
        return False
    return (penny and bag_action == "BUY" and got == _close_legs(*pins) and limit is not None and limit.is_finite()
            and limit <= 0 and qty == 1 and tif == "DAY" and outside_rth is False
            and isinstance(smart_routing, (list, tuple)) and len(smart_routing) == 0
            and sec_type == "BAG" and symbol == lane["record"]["underlying"] and exchange == "SMART"
            and order_type == "LMT" and tuple(leg_exchanges) == ("SMART", "SMART")
            and h == {pins[0]: Decimal(1), pins[1]: Decimal(-1)})


@dataclass(frozen=True)
class ProbeExits:
    target_value: Decimal       # close when the spread's bid value >= this (50% of max profit)
    stop_value: Decimal         # close when the spread's mark <= this (50% of the debit)
    time_exit_sessions: int     # close at T-2 sessions; T-1 still open = critical alert


def probe_exits(entry_debit: Decimal, width: Decimal) -> ProbeExits:
    """B4: target = entry + 50% of (width - entry) (options_policy convention), stop = 50%
    of the true net fill debit. Never exercise, never DNE (X1)."""
    if not (entry_debit.is_finite() and width.is_finite() and 0 < entry_debit < width):
        raise ValueError("entry debit must be positive and below the width")
    return ProbeExits(entry_debit + (width - entry_debit) / 2, entry_debit / 2, 2)


__all__ = ["BLOCK_CODES", "DEBIT_CEILING_MAX", "LegQuote", "OPTION_PROBE_ALL_IN_MAX", "FEE_ROW_LAST_EXPIRY",
           "OptionProbeOrder", "PROBE_REF_PREFIX", "ProbeExits", "SpotQuote", "WorkingOption", "RECORD_KEYS", "ROUND_TRIP_FEE_RESERVE", "STATUSES",
           "TICKET_KEYS", "UNDERLYINGS", "apply", "check_leg_quote", "check_spot_move", "check_spot_quote", "check_ticket", "dump",
           "fresh_state", "is_probe_close_order", "is_probe_ref", "load", "m9_lane_freeze_reason", "on_load",
           "on_stage_change", "operator_action", "positions_match", "probe_exits", "probe_limit", "record", "stage_change_allowed", "transition",
           "validate_ticket", "working_match"]
