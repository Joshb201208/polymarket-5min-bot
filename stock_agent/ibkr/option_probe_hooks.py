"""Adapters from ib_async objects to the option probe predicates (option_probe.py).

The hot files (client.py, options_exec_ibkr.py) call these with what they already read
fresh (positions, trades, the order as built for the socket); every decision lives here
or in option_probe so the hot-file diffs stay a few lines each. Malformed or unknown
input = not exempt / not permitted (fail closed).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal
from typing import Any

from stock_agent.ibkr import option_probe as op


_UNSET_DOUBLE = 1.7976931348623157e308   # ib_async UNSET_DOUBLE (real-SDK Order.lmtPrice default)
_UNSET_INTEGER = 2 ** 31 - 1               # ib_async UNSET_INTEGER


def _num(v: Any) -> Decimal | None:
    """A finite Decimal, or None for bool / None / NaN / inf / the ib_async UNSET sentinels."""
    if isinstance(v, bool) or v is None or v in (_UNSET_DOUBLE, _UNSET_INTEGER):
        return None
    try:
        d = v if isinstance(v, Decimal) else Decimal(str(v))
    except Exception:  # noqa: BLE001
        return None
    return d if d.is_finite() else None


def _str(v: Any) -> str:
    return v if isinstance(v, str) else ""


def _qty(v: Any) -> Decimal | None:
    """A position quantity: strictly int / float / Decimal (never str or bool), finite, not UNSET."""
    if isinstance(v, bool) or not isinstance(v, (int, float, Decimal)):
        return None
    return _num(v)


# The ONE canonical-shape definition (lead ruling on harness F1/F3): every probe BAG we
# send, exempt from M9 or allow to close is diffed against a default-constructed object of
# the same class, and ANY field outside these allowlists that differs from its default
# refuses - including fields a future SDK adds. Values of the allowed fields are then
# checked by option_probe (working_match / is_probe_close_order).
ORDER_ALLOWED = frozenset({"action", "totalQuantity", "orderType", "lmtPrice", "tif", "outsideRth", "orderRef",
                           "account", "transmit", "smartComboRoutingParams"})
ORDER_IGNORED = frozenset({"orderId", "clientId", "permId"})   # identity, set by the client / gateway
CONTRACT_ALLOWED = frozenset({"secType", "symbol", "exchange", "currency", "comboLegs"})
LEG_ALLOWED = frozenset({"conId", "ratio", "action", "exchange", "openClose"})


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    return type(a) is type(b) and a == b


def _non_default(obj: Any, allowed: frozenset[str]) -> set[str] | None:
    """Field names outside ``allowed`` whose value differs from a default ``type(obj)()``;
    None if the object cannot be compared (fail closed)."""
    try:
        mine, base = dict(vars(obj)), dict(vars(type(obj)()))
    except Exception:  # noqa: BLE001
        return None
    missing = object()
    return {k for k in set(mine) | set(base)
            if k not in allowed and not _same(mine.get(k, missing), base.get(k, missing))}


def shape_violations(contract: Any, order: Any) -> list[str]:
    """Empty iff the BAG contract, its legs and the order carry no field outside the
    allowlists, transmit is True, currency is USD and the BAG has no conId."""
    why: list[str] = []
    o = _non_default(order, ORDER_ALLOWED | ORDER_IGNORED)
    c = _non_default(contract, CONTRACT_ALLOWED)
    if o is None or c is None:
        return ["order or contract not comparable"]
    why += [f"order.{k}" for k in sorted(o)] + [f"contract.{k}" for k in sorted(c)]
    if getattr(order, "transmit", None) is not True:
        why.append("order.transmit is not True")
    if getattr(contract, "currency", None) != "USD":
        why.append("contract.currency is not USD")
    legs = getattr(contract, "comboLegs", None)
    if not isinstance(legs, list) or not legs:
        return [*why, "contract.comboLegs"]
    for i, leg in enumerate(legs):
        lv = _non_default(leg, LEG_ALLOWED)
        why += ["leg not comparable"] if lv is None else [f"leg{i}.{k}" for k in sorted(lv)]
    return why


def held_non_stk(positions: Iterable[Any], account: str) -> dict[int, Decimal] | None:
    """Non-zero non-STK positions in ``account`` by conId; None if any row is malformed."""
    out: dict[int, Decimal] = {}
    try:
        for p in positions:
            if _str(getattr(p, "account", account)) not in ("", account):
                continue
            c = p.contract
            if _str(getattr(c, "secType", "")) == "STK":
                continue
            q, con = _qty(getattr(p, "position", None)), getattr(c, "conId", None)
            if q is None or type(con) is not int or con <= 0:
                return None
            if q != 0:
                out[con] = out.get(con, Decimal(0)) + q
    except Exception:  # noqa: BLE001
        return None
    return {k: v for k, v in out.items() if v != 0}


def working_from_trade(t: Any) -> op.WorkingOption | None:
    """The working non-STK order as op.WorkingOption; None if it is not a well-formed BAG in
    the canonical shape (shape_violations) - a single-leg option order is never the probe."""
    try:
        c, o = t.contract, t.order
        if _str(getattr(c, "secType", "")) != "BAG" or shape_violations(c, o):
            return None
        legs = tuple((cl.conId, _str(cl.action), _num(cl.ratio), cl.openClose) for cl in (c.comboLegs or []))
        if any(type(con) is not int or r is None or isinstance(oc, bool) for con, _, r, oc in legs):
            return None
        return op.WorkingOption(
            ref=_str(getattr(o, "orderRef", "")), perm_id=getattr(o, "permId", 0), bag_action=_str(o.action),
            legs=legs, limit=_num(getattr(o, "lmtPrice", None)), qty=_num(getattr(o, "totalQuantity", None)),
            tif=_str(getattr(o, "tif", "")), outside_rth=getattr(o, "outsideRth", None),
            smart_routing=getattr(o, "smartComboRoutingParams", None),
            symbol=_str(getattr(c, "symbol", "")), sec_type="BAG", exchange=_str(getattr(c, "exchange", "")),
            order_type=_str(getattr(o, "orderType", "")),
            leg_exchanges=tuple(_str(cl.exchange) for cl in (c.comboLegs or [])))
    except Exception:  # noqa: BLE001
        return None


def m9_probe_explains(lane: Mapping[str, Any], positions: Iterable[Any], trades: Iterable[Any], *, account: str,
                      in_account: Callable[[Any], bool], terminal: Callable[[Any], bool], days_left: int | None,
                      underlying_unexplained: Decimal | None, close_refs: frozenset[str] = frozenset(),
                      journal_matches: bool) -> str | None:
    """B2 hook for client._no_option_inventory: None if EVERY non-STK position and
    working non-STK order in the account is exactly the probe lane's (the caller then
    skips them); otherwise the freeze reason. The caller still refuses on any
    unresolved option intent (M9a): this never exempts open_intents().
    ``journal_matches``: FillJournal own_net_qty under the probe ref/permId equals the
    broker legs and foreign_net_qty is 0 (computed by the caller from its journal)."""
    why = op.m9_lane_freeze_reason(lane)
    if why:
        return why
    if lane.get("status") not in ("sent", "open"):
        return "no live option probe"
    held = held_non_stk(positions, account)
    if held is None:
        return "option position rows malformed"
    working = []
    for t in trades:
        try:
            if _str(getattr(t.contract, "secType", "")) == "STK" or not in_account(t.order) or terminal(t):
                continue
        except Exception:  # noqa: BLE001
            return "working order rows malformed"
        w = working_from_trade(t)
        if w is None:
            return "a working non-probe option order"
        working.append(w)
    if not journal_matches:
        return "fill journal does not prove the probe legs"
    if not op.positions_match(lane, held, days_left=days_left, underlying_unexplained=underlying_unexplained):
        return "option positions are not exactly the probe spread"
    if not op.working_match(lane, working, held, close_refs=close_refs):
        return "working option orders are not exactly the probe's"
    return None


def close_permitted(lane: Mapping[str, Any], contract: Any, order: Any, positions: Iterable[Any], *,
                    account: str) -> bool:
    """B1 hook for the C3(b) write-gate exception, called INSIDE _write_lock after a fresh
    _refresh_open() + _positions(): True only for the canonical probe close of the order
    exactly as built for the socket."""
    held = held_non_stk(positions, account)
    if held is None or _str(getattr(order, "account", account)) != account:
        return False
    t = type("T", (), {"contract": contract, "order": order})()
    w = working_from_trade(t)
    if w is None:
        return False
    return op.is_probe_close_order(
        lane, bag_action=w.bag_action, legs=w.legs, limit=w.limit, qty=w.qty, tif=w.tif,
        outside_rth=w.outside_rth, smart_routing=w.smart_routing, symbol=w.symbol, sec_type=w.sec_type,
        exchange=w.exchange, order_type=w.order_type, leg_exchanges=w.leg_exchanges, held=held)


def open_permitted(lane: Mapping[str, Any], contract: Any, order: Any, *, account: str) -> bool:
    """G4 send-time check of the open BAG exactly as built for the socket, by the SAME
    definition M9 later exempts (working_from_trade + op.working_match as a not-yet-bound
    sent order with nothing held), plus: lane pending_send, this ref, the recorded limit."""
    if lane.get("status") != "pending_send" or _str(getattr(order, "account", "")) != account:
        return False
    t = type("T", (), {"contract": contract, "order": order})()
    w = working_from_trade(t)
    rec = lane.get("record")
    if w is None or not isinstance(rec, Mapping) or w.ref != rec.get("ref"):
        return False
    try:
        if w.limit != Decimal(rec["limit"]):
            return False
    except Exception:  # noqa: BLE001
        return False
    as_sent = dict(lane, status="sent", perm_id=None)
    return op.working_match(as_sent, [w], {})


__all__ = ["close_permitted", "held_non_stk", "m9_probe_explains", "open_permitted", "shape_violations",
           "working_from_trade"]
