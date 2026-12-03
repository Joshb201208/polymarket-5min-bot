"""Staged entry budget fence (lead rulings F6 and M2/M3, 3 Dec 2026).

A durable write-ahead entry budget in the adapter's order store, checked and debited in
one transaction immediately before every non-reducing send (parallel sends, retries,
partials, replaces and restarts all debit; nothing refunds). A write failure, or an
unknown stage, counter or clock, means no send. Exits are never fenced.

The effective stage and its caps live in the state DB and change only by an operator
stage action (logged with who and when). IBKR_ENTRY_STAGE (1, 2 or 3; missing or anything
else = 1) can only LOWER it: effective = min(config, durable). A missing DB row is stage 1
with no ticket, i.e. no entries.

- Stage 1: exactly one pinned probe ticket, stored by an operator action (account,
  symbol, conId, BUY, quantity 1, order type, limit ceiling, all-in ceiling <=
  PROBE_ALL_IN_MAX, order ref, TIF DAY, outsideRth false, one NY regular session, expiry
  at or after that session's calendar close). It is sent only from 5 minutes after that
  session's calendar open to 5 minutes before its close, so IBKR's own DAY expiry is the
  execution deadline (M10a). No ticket = no send; the ticket is consumed by its one send; any stage change revokes an unused
  ticket (2 -> 1 never re-arms a probe).
- Stages 1-2 (M10): qualified STK, USD, primary exchange in US_PRIMARY_EXCHANGES only.
- Stage 2: US stock opening longs only (no shorts, options or non-USD); each order at
  most the per-order cap all-in; new-entry notional at most the day cap per New York day
  (resets only on a forward NY-day change of the gateway-checked clock); and the
  cumulative entry notional at most the cumulative cap, which never replenishes from
  fills, cancels, broker reads or dates: only an operator stage action resets or raises it.
- Stage 3 is not reachable in this release (STAGE_CAP = 2, N3). When lifted: the policy
  caps (F1, enforced by the entry permit); every debit is still recorded (day and
  cumulative counters, log row).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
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
STAGE_CAP = 2
# M10a/(e): the stage 1 ticket is sent only from this long after the calendar open to this
# long before the calendar close (clear of the open/close and gateway-skew windows)
TICKET_EDGE = timedelta(minutes=5)
# M10: the code-pinned US primary listing venues for stages 1-2 (anything else refused)
US_PRIMARY_EXCHANGES = frozenset({"NYSE", "NASDAQ", "ARCA", "AMEX", "BATS", "IEX"})
_TICKET_KEYS = ("account", "symbol", "con_id", "side", "qty", "order_type", "limit", "max_cost", "ref", "tif",
                "outside_rth", "session", "expires")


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
        ("side", o.buy and t["side"] == "BUY"), ("quantity", o.qty == 1 == Decimal(t["qty"])),
        ("order type", o.order_type == t["order_type"]),
        ("limit", o.limit is not None and o.limit.is_finite() and 0 < o.limit <= Decimal(t["limit"])),
        ("all-in", o.cost is not None and o.cost <= Decimal(t["max_cost"])),
        ("order ref", o.ref == t["ref"]), ("expiry", o.at < datetime.fromisoformat(t["expires"])))
    bad = [name for name, ok in checks if not ok]
    if bad:
        raise FenceRefused(f"the order does not match the stage 1 probe ticket ({', '.join(bad)})")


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
    if stage == 1:
        _check_ticket(o, state["ticket"], state["probe_used"])
        new.update(ticket=None, probe_used=True)
    if stage in (1, 2):
        if day_usd + o.cost > state["day_cap"]:
            raise FenceRefused(f"today's new-entry notional would be {day_usd + o.cost} USD; "
                               f"the stage {stage} day cap is {state['day_cap']} USD")
        if state["cum_usd"] + o.cost > state["cum_cap"]:
            raise FenceRefused(f"cumulative entry notional would be {state['cum_usd'] + o.cost} USD; the "
                               f"stage {stage} cap is {state['cum_cap']} USD (operator stage action to raise)")
    new.update(day=o.ny_day.isoformat(), day_usd=day_usd + o.cost, cum_usd=state["cum_usd"] + o.cost)
    return new


def fresh_state() -> dict[str, Any]:
    return {"stage": 1, "ticket": None, "probe_used": False, "day": None, "day_usd": Decimal(0),
            "cum_usd": Decimal(0), "per_order_cap": PER_ORDER_USD, "day_cap": DAY_USD, "cum_cap": CUMULATIVE_USD}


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
    if out["tif"] != "DAY" or out["outside_rth"].lower() != "false":
        raise ValueError("the probe ticket is DAY with outsideRth false")
    out["outside_rth"] = "false"
    exp = datetime.fromisoformat(out["expires"])
    if exp.tzinfo is None:
        raise ValueError("the probe ticket expiry needs a time zone")
    hours = session_hours(date.fromisoformat(out["session"]))
    if hours is None:
        raise ValueError(f"the probe ticket session {out['session']} is not a NY trading day")
    if exp < hours[1]:
        raise ValueError(f"the probe ticket expires before its session's close ({hours[1].isoformat()}): "
                         "a DAY order could fill after the ticket lapsed")
    out["expires"] = exp.isoformat()
    return out


def operator_action(state: dict[str, Any], *, set_stage: int | None = None, approve_probe: dict[str, Any] | None = None,
                    revoke_probe: bool = False, reset_cumulative: bool = False, cumulative_cap: Any = None,
                    day_cap: Any = None, per_order_cap: Any = None) -> dict[str, Any]:
    new = dict(state)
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
        new["ticket"] = _ticket(approve_probe)
    if reset_cumulative:
        new["cum_usd"] = Decimal(0)
    for key, v in (("cum_cap", cumulative_cap), ("day_cap", day_cap), ("per_order_cap", per_order_cap)):
        if v is not None:
            new[key] = _amount(v, key)
    return new


def dump(state: dict[str, Any]) -> str:
    return json.dumps({k: (str(v) if isinstance(v, Decimal) else v) for k, v in state.items()}, sort_keys=True)


def load(text: str | None) -> dict[str, Any]:
    """Raises on anything malformed (the caller refuses the send)."""
    if text is None:
        return fresh_state()
    j = json.loads(text)
    if set(j) != set(fresh_state()):
        raise ValueError("entry fence state has unexpected keys")
    st = dict(j)
    for k in ("day_usd", "cum_usd", "per_order_cap", "day_cap", "cum_cap"):
        st[k] = _amount(j[k], k)
    if type(st["probe_used"]) is not bool or not (st["day"] is None or isinstance(st["day"], str)) \
            or st["stage"] not in STAGES or type(st["stage"]) is not int:
        raise ValueError("entry fence state is malformed")
    if st["ticket"] is not None:
        st["ticket"] = _ticket(st["ticket"])
    return st


__all__ = ["CUMULATIVE_USD", "DAY_USD", "FenceOrder", "FenceRefused", "PER_ORDER_USD", "PROBE_ALL_IN_MAX",
           "US_PRIMARY_EXCHANGES", "apply", "dump", "effective_stage", "entry_stage", "fresh_state", "load",
           "operator_action", "session_hours"]
