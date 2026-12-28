"""Staged entry budget fence (lead rulings F6 and M2/M3, 3 Dec 2026).

A durable write-ahead entry budget in the adapter's order store, checked and debited in
one transaction immediately before every non-reducing send (parallel sends, retries,
partials, replaces and restarts all debit; nothing refunds). A write failure, or an
unknown stage, counter or clock, means no send. Exits are never fenced.

The effective stage and its caps live in the state DB and change only by an operator
stage action (logged with who and when). IBKR_ENTRY_STAGE (1, 2 or 3; missing or anything
else = 1) can only LOWER it: effective = min(config, durable). A missing DB row is stage 1
with no ticket, i.e. no entries.

- Stage 1 (P1-P3): ordinary openings are disabled. Exactly one pinned probe ticket,
  stored by an operator action (account, symbol, conId, primary exchange, BUY, quantity
  1, LMT, limit ceiling, all-in ceiling <= PROBE_ALL_IN_MAX, TIF DAY, outsideRth false,
  one NY regular session, an operator-set UTC ``not_after`` with open + 5 min <
  not_after <= close - 5 min). The ticket carries no order ref: the client's dedicated
  probe path mints its own ``sa-probe-`` ref, and the store binds the ticket to that one
  actual send ref in the same transaction that consumes it (orders_store.consume_probe).
  Sent only from open + 5 min to before not_after, so IBKR's own DAY expiry is the
  execution deadline (M10a). No ticket = no send; one probe per DB (probe_used); any
  stage change revokes an unused ticket (2 -> 1 never re-arms a probe).
- Stages 1-2 (M10): qualified STK, USD, primary exchange in US_PRIMARY_EXCHANGES only.
- Stage 2: US stock opening longs only (no shorts, options or non-USD); each order at
  most the per-order cap all-in; new-entry notional at most the day cap per New York day
  (resets only on a forward NY-day change of the gateway-checked clock); and the
  cumulative entry notional at most the cumulative cap, which never replenishes from
  fills, cancels, broker reads or dates: only an operator stage action resets or raises it.
- Stage 2 fast path (Risk ruling 133b1567, lead 28 Dec 2026): STAGE_CAP = 2; no probe is
  needed. A stage 2 send also needs the durable Stage 2 envelope (stage2_envelope; set
  only by the audited ``set-envelope`` operator action): missing, malformed or looser =
  refused, and so is a move to stage 2 without one. Per order: the lower of
  ``per_order_cap`` and the envelope's max_order_usd; per NY day: the lower of ``day_cap``
  and max_day_usd. Risk replaced the lifetime cap at stage 2 with the daily cap, so the
  cumulative counter is still recorded but not checked at stage 2 (stage 1 keeps it).
- Stage 3 is not reachable in this release (STAGE_CAP = 2, N3). When lifted: the policy
  caps (F1, enforced by the entry permit); every debit is still recorded (day and
  cumulative counters, log row).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

PER_ORDER_USD = Decimal(1500)
DAY_USD = Decimal(3000)
CUMULATIVE_USD = Decimal(6000)
PROBE_ALL_IN_MAX = Decimal("37.50")     # risk-approved all-in ceiling of the stage 1 probe
STAGES = (1, 2, 3)
# N3 (lead, 3 Dec 2026): stage 3 is unreachable in this release. A hard cap in code, not
# config: effective stage = min(DB, config, STAGE_CAP); a stage action above it is refused,
# and stock modify, option orders, exercise and do-not-exercise are refused while it is
# below 3. Lifting it is a code change that is part of the Stage 3 review.
# Lead (28 Dec 2026): the Stage 2 fast path ships stage 2 (stocks only; probe waived by
# Risk ruling 133b1567). Stage 3 stays unreachable.
STAGE_CAP = 2
# M10a/(e): the stage 1 ticket is sent only from this long after the calendar open to this
# long before the calendar close (clear of the open/close and gateway-skew windows)
TICKET_EDGE = timedelta(minutes=5)
# M10: the code-pinned US primary listing venues for stages 1-2 (anything else refused)
US_PRIMARY_EXCHANGES = frozenset({"NYSE", "NASDAQ", "ARCA", "AMEX", "BATS", "IEX"})
_TICKET_KEYS = ("account", "symbol", "con_id", "primary_exchange", "side", "qty", "order_type", "limit", "max_cost",
                "tif", "outside_rth", "session", "not_after")
# P1-P3: the dedicated stage 1 probe lane and the ref shape its client path mints
PROBE_LANE = "stage1-probe"
PROBE_REF_PREFIX = "sa-probe-"


def is_probe_ref(ref: Any) -> bool:
    tail = str(ref or "")[len(PROBE_REF_PREFIX):]
    return (str(ref or "").startswith(PROBE_REF_PREFIX) and len(tail) == 12
            and all(ch in "0123456789abcdef" for ch in tail))


def session_hours(day: date) -> tuple[datetime, datetime] | None:
    """The NY regular session (calendar open, close incl. early closes); None = no session.
    Raises outside the reviewed calendar coverage."""
    from stock_agent.ibkr.calendar import ET, _hours
    hours = _hours(day)
    if hours is None:
        return None
    return (datetime.combine(day, hours[0], tzinfo=ET), datetime.combine(day, hours[1], tzinfo=ET))


def entry_stage(raw: Any) -> int:
    """Default, missing or invalid = 1 (never a wider stage by accident)."""
    try:
        text = str(raw).strip()
    except Exception:  # noqa: BLE001
        return 1
    return int(text) if text in ("1", "2", "3") else 1


class FenceRefused(Exception):
    """The fence refused this send (the message says why)."""


@dataclass(frozen=True)
class FenceOrder:
    ref: str
    stage: int                 # the process config stage (can only lower the durable one)
    buy: bool
    sec_type: str
    currency: str
    qty: Decimal | None
    cost: Decimal | None       # all-in USD (notional + fee reserve) of the order as sent
    ny_day: date | None        # the gateway-checked New York trading day (None: unknown)
    account: str = ""
    symbol: str = ""
    order_type: str = ""
    limit: Decimal | None = None
    at: datetime | None = None  # the gateway-checked clock (ticket session and expiry)
    con_id: int | None = None
    primary_exchange: str = ""
    tif: str = ""
    outside_rth: bool | None = None
    probe: bool = False        # P1: set True only by the client's dedicated probe path


def effective_stage(state: dict[str, Any], config_stage: Any) -> int:
    return min(entry_stage(config_stage), int(state["stage"]), STAGE_CAP)


def _check_shape(o: FenceOrder, stage: int, state: dict[str, Any]) -> None:
    if o.cost is None or not o.cost.is_finite() or o.cost <= 0:
        raise FenceRefused("the order has no bounded all-in cost")
    if o.ny_day is None:
        raise FenceRefused("the New York trading day is unknown")
    if stage == 3:
        return
    if o.sec_type != "STK" or o.currency != "USD":
        raise FenceRefused(f"stage {stage} allows US stock entries only (not {o.sec_type} {o.currency})")
    if o.primary_exchange not in US_PRIMARY_EXCHANGES or not o.con_id:
        raise FenceRefused(f"stage {stage} allows qualified US-listed stocks only (primary exchange "
                           f"{o.primary_exchange or 'unknown'}, conId {o.con_id or 'unknown'})")
    if not o.buy:
        raise FenceRefused(f"stage {stage} allows opening longs only (no shorts)")
    if o.cost > state["per_order_cap"]:
        raise FenceRefused(f"{o.cost} USD all-in is over the stage {stage} per-order cap of "
                           f"{state['per_order_cap']} USD")


def _check_ticket(o: FenceOrder, t: dict[str, Any] | None, used: bool) -> None:
    if t is None:
        raise FenceRefused("the stage 1 one-share probe was already sent" if used
                           else "stage 1 needs an operator-approved probe ticket (none stored)")
    if o.at is None or o.at.tzinfo is None:
        raise FenceRefused("the clock is unknown (probe ticket expiry)")
    try:
        hours = session_hours(date.fromisoformat(t["session"]))
    except Exception:  # noqa: BLE001 - unknown session = no send
        hours = None
    checks = (
        ("account", o.account == t["account"]), ("symbol", o.symbol == t["symbol"]),
        ("conId", o.con_id is not None and str(o.con_id) == t["con_id"]),
        ("tif", o.tif == "DAY" == t["tif"]), ("outsideRth", o.outside_rth is False and t["outside_rth"] == "false"),
        ("session", hours is not None and hours[0] + TICKET_EDGE <= o.at < hours[1] - TICKET_EDGE),
        ("primary exchange", o.primary_exchange == t["primary_exchange"]),
        ("side", o.buy and t["side"] == "BUY"), ("quantity", o.qty == 1 == Decimal(t["qty"])),
        ("order type", o.order_type == t["order_type"]),
        ("limit", o.limit is not None and o.limit.is_finite() and 0 < o.limit <= Decimal(t["limit"])),
        # risk P1 (2): the debit is the all-in cost, so it must exceed the notional (a
        # positive fee reserve; the adapter supplies the authoritative reserve)
        ("all-in", o.cost is not None and o.cost.is_finite() and o.limit is not None and o.qty is not None
         and o.qty * o.limit < o.cost <= Decimal(t["max_cost"])),
        # risk P1 (1): the NY day is derived from the one gateway-checked clock
        ("session day", hours is not None and o.ny_day is not None
         and o.ny_day.isoformat() == t["session"] == o.at.astimezone(hours[0].tzinfo).date().isoformat()),
        ("not_after", o.at < datetime.fromisoformat(t["not_after"])))
    bad = [name for name, ok in checks if not ok]
    if bad:
        raise FenceRefused(f"the order does not match the stage 1 probe ticket ({', '.join(bad)})")


def check_resubmit_off(state: dict[str, Any]) -> None:
    """The audited resubmit-OFF preflight must be for the current ticket revision."""
    if state.get("resubmit_off") is None or state["resubmit_off"] != state["ticket_rev"]:
        raise FenceRefused("the operator has not declared Gateway order resubmission OFF for this probe ticket "
                           "(ibkr_operator declare-resubmit-off)")


def check_ticket_rev(state: dict[str, Any], ticket_rev: Any) -> None:
    """Risk P1 (2): the intent must carry the revision of the ticket it was prepared and
    revalidated against (read from fence_state()["ticket_rev"]); field-match alone is no
    authority version."""
    if type(ticket_rev) is not int or ticket_rev != state["ticket_rev"]:
        raise FenceRefused(f"the probe ticket revision changed (intent {ticket_rev!r}, stored "
                           f"{state['ticket_rev']}): revalidate against the current ticket")


def check_probe_clock(o: FenceOrder, *, at: datetime, submitted_at: datetime) -> None:
    """Risk P1 (1): the probe's window, binding and send times are ONE gateway-checked
    instant: ``at`` and ``submitted_at`` must equal ``o.at`` (tz-aware), so the record
    can never be written at or past not_after for an order checked earlier."""
    for name, t in (("order", o.at), ("binding", at), ("submitted", submitted_at)):
        if t is None or t.tzinfo is None:
            raise FenceRefused(f"the probe {name} time is unknown or has no time zone")
    if not (o.at == at == submitted_at):
        raise FenceRefused("the probe order, binding and send times must be the one gateway-checked clock")


def apply(state: dict[str, Any], o: FenceOrder) -> dict[str, Any]:
    """The new fence state after debiting ``o`` (raises FenceRefused)."""
    if o.stage not in STAGES:
        raise FenceRefused("entry stage unknown")
    stage = effective_stage(state, o.stage)
    _check_shape(o, stage, state)
    assert o.ny_day is not None and o.cost is not None
    day = state["day"]
    if day is not None and o.ny_day.isoformat() < day:
        raise FenceRefused(f"the New York day went backwards ({o.ny_day} after {day})")
    day_usd = state["day_usd"] if day == o.ny_day.isoformat() else Decimal(0)
    new = dict(state)
    if o.probe and stage != 1:
        raise FenceRefused(f"the probe path sends only at stage 1 (effective stage {stage})")
    if stage == 1:
        if not o.probe:
            raise FenceRefused("stage 1: ordinary openings are disabled; only the dedicated probe path sends")
        if not is_probe_ref(o.ref):
            raise FenceRefused(f"stage 1 probe ref must be {PROBE_REF_PREFIX}<12 hex>")
        if state["probe_used"]:
            raise FenceRefused("the stage 1 one-share probe was already sent")
        _check_ticket(o, state["ticket"], state["probe_used"])
        new.update(ticket=None, probe_used=True)
    if stage == 2:
        env = _envelope_or_refuse(state)
        if o.cost > env.max_order_usd:
            raise FenceRefused(f"{o.cost} USD all-in is over the Stage 2 envelope per-order cap of "
                               f"{env.max_order_usd} USD")
        if day_usd + o.cost > min(state["day_cap"], env.max_day_usd):
            raise FenceRefused("today's new-entry notional would exceed the stage 2 day cap")
    if stage == 1:
        if day_usd + o.cost > state["day_cap"]:
            raise FenceRefused(f"today's new-entry notional would exceed the stage {stage} day cap")
        if state["cum_usd"] + o.cost > state["cum_cap"]:
            raise FenceRefused(f"cumulative entry notional would exceed the stage {stage} "
                               "cumulative cap (operator stage action to raise)")
    new.update(day=o.ny_day.isoformat(), day_usd=day_usd + o.cost, cum_usd=state["cum_usd"] + o.cost)
    return new


_LEGACY_TICKET_KEYS = frozenset({"ref", "expires"})


def _envelope_or_refuse(state: dict[str, Any]) -> Any:
    from stock_agent.ibkr import stage2_envelope
    try:
        return stage2_envelope.from_dict(state.get("envelope"))
    except ValueError as e:
        raise FenceRefused(f"the Stage 2 envelope is not usable ({e}): no stage 2 entry") from None


def fresh_state() -> dict[str, Any]:
    return {"stage": 1, "ticket": None, "probe_used": False, "probe": None, "ticket_rev": 0, "resubmit_off": None,
            "day": None, "envelope": None,
            "day_usd": Decimal(0), "cum_usd": Decimal(0), "per_order_cap": PER_ORDER_USD, "day_cap": DAY_USD, "cum_cap": CUMULATIVE_USD}


def _amount(v: Any, what: str) -> Decimal:
    d = Decimal(str(v))
    if not d.is_finite() or d < 0:
        raise ValueError(f"{what} must be a finite non-negative amount")
    return d


def _ticket(t: dict[str, Any]) -> dict[str, Any]:
    missing = [k for k in _TICKET_KEYS if t.get(k) in (None, "")]
    if missing or set(t) - set(_TICKET_KEYS):
        raise ValueError(f"a probe ticket needs exactly {list(_TICKET_KEYS)} (missing {missing})")
    out = {k: str(t[k]).strip() for k in _TICKET_KEYS}
    if out["side"] != "BUY" or Decimal(out["qty"]) != 1:
        raise ValueError("the probe ticket is a one-share BUY")
    if out["order_type"] != "LMT":
        raise ValueError("the probe ticket is a limit order")
    if not 0 < _amount(out["limit"], "limit") or not 0 < _amount(out["max_cost"], "all-in") <= PROBE_ALL_IN_MAX:
        raise ValueError(f"the probe ticket needs a positive limit and an all-in ceiling <= {PROBE_ALL_IN_MAX} USD")
    if not out["con_id"].isdigit() or int(out["con_id"]) <= 0:
        raise ValueError("the probe ticket pins a qualified conId")
    if out["primary_exchange"] not in US_PRIMARY_EXCHANGES:
        raise ValueError(f"the probe ticket primary exchange must be one of {sorted(US_PRIMARY_EXCHANGES)}")
    if out["tif"] != "DAY" or out["outside_rth"].lower() != "false":
        raise ValueError("the probe ticket is DAY with outsideRth false")
    out["outside_rth"] = "false"
    na = datetime.fromisoformat(out["not_after"])
    if na.tzinfo is None or na.utcoffset() != timedelta(0):
        raise ValueError("the probe ticket not_after must be UTC with a time zone (e.g. +00:00)")
    hours = session_hours(date.fromisoformat(out["session"]))
    if hours is None:
        raise ValueError(f"the probe ticket session {out['session']} is not a NY trading day")
    if not hours[0] + TICKET_EDGE < na <= hours[1] - TICKET_EDGE:
        raise ValueError(f"the probe ticket not_after must be after open + 5 min and at or before close - 5 min "
                         f"({(hours[0] + TICKET_EDGE).isoformat()} < not_after <= "
                         f"{(hours[1] - TICKET_EDGE).isoformat()})")
    out["not_after"] = na.isoformat()
    return out


PROBE_RECORD_KEYS = ("ref", "at", "account", "symbol", "con_id", "primary_exchange", "session", "limit", "max_cost")


def probe_record(ticket: dict[str, Any], ref: str, at: datetime) -> dict[str, str]:
    """The durable audit record of the consumed probe: the ticket's pinned fields plus the
    one actual send ref and the consume time (ISO UTC). Kept across stage changes."""
    if not is_probe_ref(ref):
        raise ValueError(f"the probe ref must be {PROBE_REF_PREFIX}<12 hex>")
    when = (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    return _probe_record(dict({k: ticket[k] for k in PROBE_RECORD_KEYS[2:]}, ref=ref, at=when.isoformat()))


def _probe_record(r: Any) -> dict[str, str]:
    if not isinstance(r, dict) or set(r) != set(PROBE_RECORD_KEYS) or \
            not all(isinstance(v, str) and v for v in r.values()) or not is_probe_ref(r["ref"]):
        raise ValueError(f"the probe record needs exactly {list(PROBE_RECORD_KEYS)} (non-empty strings)")
    at = datetime.fromisoformat(r["at"])
    if at.tzinfo is None or at.utcoffset() != timedelta(0):
        raise ValueError("the probe record time must be UTC")
    return {k: r[k] for k in PROBE_RECORD_KEYS}


def operator_action(state: dict[str, Any], *, set_stage: int | None = None, approve_probe: dict[str, Any] | None = None,
                    revoke_probe: bool = False, reset_cumulative: bool = False, cumulative_cap: Any = None,
                    day_cap: Any = None, per_order_cap: Any = None, resubmit_off: bool = False,
                    envelope: dict[str, Any] | None = None) -> dict[str, Any]:
    new = dict(state)
    if resubmit_off:
        # risk / lead (Friday): the operator's audited declaration that the Gateway's order
        # resubmission is OFF, for exactly the current ticket revision. Its own action; any
        # later approve / revoke / stage change bumps the revision and so voids it.
        others = [k for k, v in (("set_stage", set_stage), ("approve_probe", approve_probe),
                                 ("revoke_probe", revoke_probe or None), ("reset_cumulative", reset_cumulative or None),
                                 ("cumulative_cap", cumulative_cap), ("day_cap", day_cap),
                                 ("per_order_cap", per_order_cap), ("envelope", envelope)) if v is not None]
        if others:
            raise ValueError(f"resubmit_off is its own operator action (not combined with {others})")
        if state["ticket"] is None or state["probe_used"]:
            raise ValueError("resubmit_off is declared for an approved, unused probe ticket (approve it first)")
        new["resubmit_off"] = int(state["ticket_rev"])
        return new
    if set_stage is not None:
        if set_stage not in STAGES or isinstance(set_stage, bool):
            raise ValueError("the stage must be 1, 2 or 3")
        if set_stage > STAGE_CAP:
            raise ValueError(f"stage {set_stage} is not available in this release (hard cap: stage {STAGE_CAP})")
        if set_stage != state["stage"]:
            new.update(stage=set_stage, ticket=None)          # a stage change revokes an unused ticket
    if revoke_probe:
        new["ticket"] = None
    if approve_probe is not None:
        if state["probe_used"]:
            raise ValueError("the stage 1 one-share probe was already sent: a new ticket could never be used")
        new["ticket"] = _ticket(approve_probe)
    if approve_probe is not None or new["ticket"] != state["ticket"]:
        # risk P1 (2): the ticket's authority version; every approve / revoke bumps it, so
        # an intent prepared against an earlier ticket cannot consume a re-approved one
        new["ticket_rev"] = int(state["ticket_rev"]) + 1
    if reset_cumulative:
        new["cum_usd"] = Decimal(0)
    for key, v in (("cum_cap", cumulative_cap), ("day_cap", day_cap), ("per_order_cap", per_order_cap)):
        if v is not None:
            new[key] = _amount(v, key)
    if envelope is not None:
        from stock_agent.ibkr import stage2_envelope
        env = stage2_envelope.from_dict(envelope)
        if state.get("envelope") is not None:
            # lead ruling (12-28): the identity (mode, regime, port, account fp, epoch) is
            # written once; a different identity is a new epoch (new orders DB, staffed)
            changed = stage2_envelope.identity_change(stage2_envelope.from_dict(state["envelope"]), env)
            if changed:
                raise ValueError(f"the Stage 2 envelope identity is fixed for this orders DB ({changed} differ): "
                                 "a new identity needs a new epoch")
        new["envelope"] = stage2_envelope.to_dict(env)
    if set_stage == 2:
        from stock_agent.ibkr import stage2_envelope
        try:
            stage2_envelope.from_dict(new.get("envelope"))
        except ValueError as e:
            raise ValueError(f"stage 2 needs a valid Stage 2 envelope first (set-envelope): {e}") from None
    return new


def dump(state: dict[str, Any]) -> str:
    return json.dumps({k: (str(v) if isinstance(v, Decimal) else v) for k, v in state.items()}, sort_keys=True)


def load(text: str | None) -> dict[str, Any]:
    """Raises on anything malformed (the caller refuses the send)."""
    if text is None:
        return fresh_state()
    j = json.loads(text)
    j.setdefault("probe", None)                   # P1: state written before the probe record existed
    j.setdefault("ticket_rev", 0)
    j.setdefault("resubmit_off", None)            # state written before the resubmit-OFF preflight
    j.setdefault("envelope", None)                # state written before the Stage 2 envelope
    if set(j) != set(fresh_state()):
        raise ValueError("entry fence state has unexpected keys")
    st = dict(j)
    for k in ("day_usd", "cum_usd", "per_order_cap", "day_cap", "cum_cap"):
        st[k] = _amount(j[k], k)
    if type(st["ticket_rev"]) is not int or st["ticket_rev"] < 0:
        raise ValueError("entry fence ticket revision is malformed")
    if st["resubmit_off"] is not None and (type(st["resubmit_off"]) is not int or st["resubmit_off"] < 0):
        raise ValueError("entry fence resubmit-off declaration is malformed")
    if type(st["probe_used"]) is not bool or not (st["day"] is None or isinstance(st["day"], str)) \
            or st["stage"] not in STAGES or type(st["stage"]) is not int:
        raise ValueError("entry fence state is malformed")
    if isinstance(st["ticket"], dict) and set(st["ticket"]) & _LEGACY_TICKET_KEYS:
        st["ticket"] = None          # a pre-P1 ticket (order ref / expires) is revoked, never converted
    if st["ticket"] is not None:
        st["ticket"] = _ticket(st["ticket"])
    if st["envelope"] is not None:
        from stock_agent.ibkr import stage2_envelope
        stage2_envelope.from_dict(st["envelope"])   # malformed or looser = the state is unreadable
    if st["probe"] is not None:
        st["probe"] = _probe_record(st["probe"])
        if not st["probe_used"]:            # (a re-approved ticket after it stays unusable)
            raise ValueError("entry fence probe record without a used probe")
    return st


__all__ = ["CUMULATIVE_USD", "DAY_USD", "FenceOrder", "FenceRefused", "PER_ORDER_USD", "PROBE_ALL_IN_MAX",
           "PROBE_LANE", "PROBE_RECORD_KEYS", "check_probe_clock", "check_resubmit_off", "check_ticket_rev", "PROBE_REF_PREFIX", "is_probe_ref", "probe_record",
           "US_PRIMARY_EXCHANGES", "apply", "dump", "effective_stage", "entry_stage", "fresh_state", "load",
           "operator_action", "session_hours"]
