"""Staged entry budget fence (lead ruling F6, 3 Dec 2026).

A durable write-ahead entry budget in the adapter's order store, checked and debited in
one transaction immediately before every non-reducing send (parallel sends, retries,
partials, replaces and restarts all debit; nothing refunds). A write failure, or an
unknown stage, counter or clock, means no send. Exits are never fenced.

IBKR_ENTRY_STAGE 1, 2 or 3; missing or anything else = 1.

- Stage 1: exactly one one-share US stock buy (the approved probe), once ever: a new
  client order id or a restart cannot repeat it.
- Stage 2: US stock opening longs only (no shorts, options or non-USD); each order at
  most PER_ORDER_USD all-in; new-entry notional at most DAY_USD per New York day (that
  counter resets only on a forward NY-day change of the gateway-checked clock); and the
  cumulative open-entry notional at most the cumulative cap (CUMULATIVE_USD), which never
  replenishes from fills, cancels, broker reads or dates: only an explicit operator stage
  action resets or raises it.
- Stage 3: the policy caps (F1) and options, only after risk approves.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

PER_ORDER_USD = Decimal(1500)
DAY_USD = Decimal(3000)
CUMULATIVE_USD = Decimal(6000)
STAGES = (1, 2, 3)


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
    stage: int
    buy: bool
    sec_type: str
    currency: str
    qty: Decimal | None
    cost: Decimal | None       # all-in USD (notional + fee reserve)
    ny_day: date | None        # the gateway-checked New York trading day (None: unknown)


def check_shape(o: FenceOrder) -> None:
    """Stage rules that need no counter (raises FenceRefused)."""
    if o.stage not in STAGES:
        raise FenceRefused("entry stage unknown")
    if o.stage == 3:
        return
    if o.sec_type != "STK" or o.currency != "USD":
        raise FenceRefused(f"stage {o.stage} allows US stock entries only (not {o.sec_type} {o.currency})")
    if not o.buy:
        raise FenceRefused(f"stage {o.stage} allows opening longs only (no shorts)")
    if o.cost is None or not o.cost.is_finite() or o.cost <= 0:
        raise FenceRefused("the order has no bounded all-in cost")
    if o.ny_day is None:
        raise FenceRefused("the New York trading day is unknown")
    if o.cost > PER_ORDER_USD:
        raise FenceRefused(f"{o.cost} USD all-in is over the stage {o.stage} per-order cap of {PER_ORDER_USD} USD")
    if o.stage == 1 and o.qty != 1:
        raise FenceRefused("stage 1 allows only the one-share probe")


def apply(state: dict[str, Any], o: FenceOrder) -> dict[str, Any]:
    """The new fence state after debiting ``o`` (raises FenceRefused). ``state``: probe_used
    (bool), day (ISO date or None), day_usd, cum_usd, cum_cap (Decimal)."""
    check_shape(o)
    new = dict(state)
    if o.stage == 3:
        return new
    if o.stage == 1:
        if state["probe_used"]:
            raise FenceRefused("the stage 1 one-share probe was already sent")
        new["probe_used"] = True
        new["cum_usd"] = state["cum_usd"] + o.cost
        return new
    day = state["day"]
    assert o.ny_day is not None and o.cost is not None
    if day is not None and o.ny_day.isoformat() < day:
        raise FenceRefused(f"the New York day went backwards ({o.ny_day} after {day})")
    day_usd = state["day_usd"] if day == o.ny_day.isoformat() else Decimal(0)
    if day_usd + o.cost > DAY_USD:
        raise FenceRefused(f"today's new-entry notional would be {day_usd + o.cost} USD; "
                           f"the stage 2 day cap is {DAY_USD} USD")
    if state["cum_usd"] + o.cost > state["cum_cap"]:
        raise FenceRefused(f"cumulative entry notional would be {state['cum_usd'] + o.cost} USD; "
                           f"the stage 2 cap is {state['cum_cap']} USD (operator stage action to raise)")
    new.update(day=o.ny_day.isoformat(), day_usd=day_usd + o.cost, cum_usd=state["cum_usd"] + o.cost)
    return new


def fresh_state() -> dict[str, Any]:
    return {"probe_used": False, "day": None, "day_usd": Decimal(0), "cum_usd": Decimal(0),
            "cum_cap": CUMULATIVE_USD}


def operator_action(state: dict[str, Any], *, reset_cumulative: bool = False,
                    cumulative_cap: Decimal | None = None, reset_probe: bool = False) -> dict[str, Any]:
    new = dict(state)
    if reset_cumulative:
        new["cum_usd"] = Decimal(0)
    if cumulative_cap is not None:
        if not cumulative_cap.is_finite() or cumulative_cap < 0:
            raise ValueError("cumulative cap must be a finite non-negative amount")
        new["cum_cap"] = cumulative_cap
    if reset_probe:
        new["probe_used"] = False
    return new


def dump(state: dict[str, Any]) -> str:
    return json.dumps({k: (str(v) if isinstance(v, Decimal) else v) for k, v in state.items()}, sort_keys=True)


def load(text: str | None) -> dict[str, Any]:
    """Raises on anything malformed (the caller refuses the send)."""
    if text is None:
        return fresh_state()
    j = json.loads(text)
    st = {"probe_used": j["probe_used"], "day": j["day"], "day_usd": Decimal(j["day_usd"]),
          "cum_usd": Decimal(j["cum_usd"]), "cum_cap": Decimal(j["cum_cap"])}
    if type(st["probe_used"]) is not bool or not (st["day"] is None or isinstance(st["day"], str)):
        raise ValueError("entry fence state is malformed")
    if any(not st[k].is_finite() or st[k] < 0 for k in ("day_usd", "cum_usd", "cum_cap")):
        raise ValueError("entry fence counter is not a finite non-negative amount")
    return st


__all__ = ["CUMULATIVE_USD", "DAY_USD", "FenceOrder", "FenceRefused", "PER_ORDER_USD", "apply",
           "check_shape", "dump", "entry_stage", "fresh_state", "load", "operator_action"]
