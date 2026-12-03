"""Adapters from ib_async objects to the option probe predicates (option_probe.py).

The hot files (client.py, options_exec_ibkr.py) call these with what they already read
fresh (positions, trades, the order as built for the socket); every decision lives here
or in option_probe so the hot-file diffs stay a few lines each. Malformed or unknown
input = not exempt / not permitted (fail closed).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date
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
                      underlying_unexplained: Decimal | None, journal_matches: bool) -> str | None:
    """B2 hook for client._no_option_inventory (lead ruling 3 Dec, 21:33): None ONLY for the
    settled held state - lane ``open``, broker non-STK positions exactly {long: +1, short:
    -1} with fill-journal proof, days_left > 1, underlying explained, and NO working
    non-STK order of any kind in the account (ours included: the working-order exemptions
    B2 (i)/(ii) are dropped for this release, so stocks pause while any option order
    works). Otherwise the freeze reason. The caller still refuses on any unresolved
    option intent (M9a): this never exempts open_intents()."""
    why = op.m9_lane_freeze_reason(lane)
    if why:
        return why
    if lane.get("status") != "open":
        return "option probe is not in the settled held state"
    held = held_non_stk(positions, account)
    if held is None:
        return "option position rows malformed"
    try:
        for t in trades:
            if _str(getattr(t.contract, "secType", "")) == "STK" or not in_account(t.order) or terminal(t):
                continue
            return "an option order is working"
    except Exception:  # noqa: BLE001
        return "working order rows malformed"
    if not journal_matches:
        return "fill journal does not prove the probe legs"
    if not op.positions_match(lane, held, days_left=days_left, underlying_unexplained=underlying_unexplained):
        return "option positions are not exactly the probe spread"
    return None


# --- lifecycle identity (lead ruling 3 Dec, 21:33 (3)) -----------------------------------
# Exits never depend on shape-matching a readback. Our own working open / close BAG is
# recognised by durable identity only - the recorded orderId / permId by exact positive
# association plus orderRef - and then cross-checked on semantic fields (leg conIds,
# ratios, actions; BAG action; quantity; limit; tif). A semantic mismatch, or our ref
# without a positive id match, is "mismatch" (hold + critical alert). Broker-filled
# fields (auxPrice, openClose, clearingIntent, filledQuantity, BAG conId ...) are ignored.

def _pos_int(v: Any) -> int | None:
    return v if type(v) is int and 0 < v < _UNSET_INTEGER else None


def _legs_semantic(c: Any) -> list[tuple[int, str, Decimal]] | None:
    try:
        out = []
        for cl in c.comboLegs:
            con, r = _pos_int(cl.conId), _num(cl.ratio)
            if con is None or r is None or not isinstance(cl.action, str):
                return None
            out.append((con, cl.action, r))
        return sorted(out)
    except Exception:  # noqa: BLE001
        return None


def _associated(o: Any, rec_ref: str, order_id: Any, perm_id: Any) -> str:
    """'yes' (our ref and a positive id match, no id conflict), 'no' (not ours) or
    'conflict' (our ref or one of our ids, but not a clean positive association)."""
    ref = _str(getattr(o, "orderRef", ""))
    oid, pid = _pos_int(getattr(o, "orderId", None)), _pos_int(getattr(o, "permId", None))
    want_oid, want_pid = _pos_int(order_id), _pos_int(perm_id)
    id_hit = (want_pid is not None and pid == want_pid) or (want_oid is not None and oid == want_oid)
    id_clash = (want_pid is not None and pid is not None and pid != want_pid)
    if ref != rec_ref:
        return "conflict" if id_hit else "no"
    return "yes" if id_hit and not id_clash else "conflict"


def _non_guaranteed(o: Any) -> bool:
    """True if smartComboRoutingParams asks for a non-guaranteed combo (or is unreadable)."""
    params = getattr(o, "smartComboRoutingParams", None)
    if params in (None, []):
        return False
    try:
        return any(_str(getattr(p, "tag", "")).lower() == "nonguaranteed"
                   and _str(getattr(p, "value", "")).strip().lower() not in ("0", "false", "") for p in params)
    except Exception:  # noqa: BLE001
        return True


def _semantic_ok(t: Any, legs: list[tuple[int, str, Decimal]], limits: Iterable[Any], symbol: str) -> bool:
    """Semantic cross-check of an identity-matched readback. Broker-filled fields are
    ignored; ``limits`` = the recorded limit and, during a reprice, the previous one
    (harness L3: TWS may still report the old limit until the modify is acked)."""
    try:
        c, o = t.contract, t.order
        lim = _num(getattr(o, "lmtPrice", None))
        wants = {w for w in (_num(x) for x in limits) if w is not None}
        return (_str(getattr(c, "secType", "")) == "BAG" and _legs_semantic(c) == legs
                and _str(getattr(c, "symbol", "")) == symbol and _str(getattr(c, "exchange", "")) == "SMART"
                and all(_str(getattr(cl, "exchange", "")) == "SMART" for cl in c.comboLegs)
                and _str(o.action) == "BUY" and _num(o.totalQuantity) == 1 and _str(o.orderType) == "LMT"
                and lim is not None and lim in wants and _str(o.tif) == "DAY"
                and getattr(o, "outsideRth", False) is not True and not _non_guaranteed(o))
    except Exception:  # noqa: BLE001
        return False


@dataclass(frozen=True)
class OwnOrders:
    open_trade: Any = None       # our working open BAG (semantics verified), if any
    close_trade: Any = None      # our working close BAG (semantics verified), if any
    foreign: int = 0             # other working non-STK orders in the account
    mismatch: str = ""           # non-empty = hold + critical alert


def own_orders(lane: Mapping[str, Any], close: Mapping[str, Any] | None, trades: Iterable[Any], *,
               in_account: Callable[[Any], bool], terminal: Callable[[Any], bool]) -> OwnOrders:
    """Classify the working non-STK orders by durable identity (never by shape).
    ``close`` is the durable close record {ref, order_id, perm_id, limit, prev_limit,
    status, tries, session} of the LAST close (None if no close was ever sent)."""
    rec = lane.get("record") or {}
    pins = op._pins(lane)  # noqa: SLF001 - same module family
    if pins is None:
        return OwnOrders(mismatch="probe lane has no record")
    long_c, short_c = pins
    open_legs = sorted([(long_c, "BUY", Decimal(1)), (short_c, "SELL", Decimal(1))])
    close_legs = sorted([(long_c, "SELL", Decimal(1)), (short_c, "BUY", Decimal(1))])
    found_open, found_close, foreign = [], [], 0
    try:
        for t in trades:
            if _str(getattr(t.contract, "secType", "")) == "STK" or not in_account(t.order) or terminal(t):
                continue
            a_open = _associated(t.order, _str(rec.get("ref")), lane.get("order_id"), lane.get("perm_id"))
            a_close = ("no" if not close else
                       _associated(t.order, _str(close.get("ref")), close.get("order_id"), close.get("perm_id")))
            if a_open == "conflict" or a_close == "conflict":
                return OwnOrders(mismatch="a working order carries a probe ref or id without a clean match")
            if a_open == "yes":
                if not _semantic_ok(t, open_legs, [rec.get("limit")], _str(rec.get("underlying"))):
                    return OwnOrders(mismatch="the working probe open BAG differs from the record")
                found_open.append(t)
            elif a_close == "yes":
                if not _semantic_ok(t, close_legs, [close.get("limit"), close.get("prev_limit")],
                                    _str(rec.get("underlying"))):
                    return OwnOrders(mismatch="the working probe close BAG differs from the close record")
                found_close.append(t)
            else:
                foreign += 1
    except Exception:  # noqa: BLE001
        return OwnOrders(mismatch="working order rows malformed")
    if len(found_open) > 1 or len(found_close) > 1 or (found_open and found_close):
        return OwnOrders(mismatch="more than one probe order is working")
    return OwnOrders(found_open[0] if found_open else None, found_close[0] if found_close else None, foreign)


CLOSE_TRIES_PER_SESSION = 6     # X1: at most 6 close RECORDS (first + replacements) per NY session
CLOSE_RESEND_STATUSES = frozenset({"Cancelled", "ApiCancelled", "Inactive"})


@dataclass(frozen=True)
class LadderStep:
    action: str                  # "hold" | "wait" | "send" | "replace" | "exhausted"
    why: str = ""
    order_id: int | None = None  # the working close to modify (replace)


@dataclass(frozen=True)
class CloseEvidence:
    """Fresh broker evidence about the RECORDED close (lead ruling L1): from an open-orders
    or completed-orders response read in this decision, never inferred from absence."""
    order_id: Any
    perm_id: Any
    status: Any                  # orderStatus.status as reported
    filled: Any                  # cumulative filled quantity as reported
    fresh: Any                   # True only if read in this decision's fresh round
    executions_since_record: Any  # executions for the close ids OR either leg conId since the record


def _iso_day(v: Any) -> date | None:
    """A strict ISO YYYY-MM-DD string -> date; anything else None."""
    if type(v) is not str or len(v) != 10:
        return None
    try:
        d = date.fromisoformat(v)
    except ValueError:
        return None
    return d if d.isoformat() == v and d.weekday() < 5 else None   # a trading date is a weekday


CLOSE_RECORD_KEYS = frozenset({"ref", "order_id", "perm_id", "limit", "prev_limit", "status", "tries", "session"})
CLOSE_STATUSES = frozenset({"pending_send", "working", "terminal"})


_PENNY_STR = re.compile(r"-?[0-9]+\.[0-9]{2}")


def _penny_credit(v: Any) -> bool:
    """A canonical whole-cent string <= 0, e.g. "-0.40" / "0.00" (no exponent, no spaces)."""
    if type(v) is not str or not _PENNY_STR.fullmatch(v):
        return False
    d = _num(v)
    try:
        return d is not None and d <= 0 and d == d.quantize(op.TICK)
    except Exception:  # noqa: BLE001
        return False


def close_record_problem(close: Any) -> str:
    """'' if the durable close record is well formed on read (lead ruling L4: a record that
    fails validation is a hold, never a default); else what is wrong."""
    if not isinstance(close, Mapping) or set(close) != CLOSE_RECORD_KEYS:
        return "close record keys malformed"
    if type(close["ref"]) is not str or not close["ref"]:
        return "close record ref malformed"
    for k in ("order_id", "perm_id"):
        if close[k] is not None and _pos_int(close[k]) is None:
            return f"close record {k} malformed"
    if not _penny_credit(close["limit"]) or (close["prev_limit"] is not None and not _penny_credit(close["prev_limit"])):
        return "close record limit malformed"
    if close["status"] not in CLOSE_STATUSES or type(close["status"]) is not str:
        return "close record status malformed"
    t = close["tries"]
    if type(t) is not int or not 0 <= t <= CLOSE_TRIES_PER_SESSION:
        return "close record tries malformed"
    if _iso_day(close["session"]) is None:
        return "close record session is not an ISO trading date"
    return ""


def _tries(close: Mapping[str, Any] | None, session: str) -> int | None:
    """Close records used in ``session``: the record's tries if its session is the same
    day, 0 if strictly earlier; None (hold) if either session is missing or malformed or
    the record's session is LATER than ours (clock / restart skew; harness cap bypass)."""
    today = _iso_day(session)
    if today is None:
        return None
    if close is None:
        return 0
    rec_day = _iso_day(close.get("session"))
    if rec_day is None or rec_day > today:
        return None
    if rec_day < today:
        return 0
    t = close.get("tries")
    return t if type(t) is int and t >= 0 else None


def _resend_proven(close: Mapping[str, Any], ev: CloseEvidence | None) -> str:
    """'' if the recorded close is broker-confirmed terminal with a present zero fill and no
    executions since the record; else why not."""
    if not isinstance(ev, CloseEvidence) or ev.fresh is not True:
        return "no fresh broker status for the recorded close"
    oid, pid = _pos_int(close.get("order_id")), _pos_int(close.get("perm_id"))
    if oid is None or pid is None or _pos_int(ev.order_id) != oid or _pos_int(ev.perm_id) != pid:
        return "broker status is not for the recorded close's orderId + permId"
    if not isinstance(ev.status, str) or ev.status not in CLOSE_RESEND_STATUSES:
        return f"recorded close status {ev.status!r} is not Cancelled/ApiCancelled/Inactive"
    f = ev.filled if isinstance(ev.filled, (int, float, Decimal)) else None
    if f is None or _num(f) != 0:
        return "recorded close fill is not a present zero"
    if type(ev.executions_since_record) is not int or ev.executions_since_record != 0:
        return "executions seen since the close record"
    return ""


def close_ladder_step(lane: Mapping[str, Any], close: Mapping[str, Any] | None, trades: Iterable[Any],
                      positions: Iterable[Any], *, account: str, session: str,
                      in_account: Callable[[Any], bool], terminal: Callable[[Any], bool],
                      want_close: bool, want_reprice: bool, journal_holds_pair: bool,
                      evidence: CloseEvidence | None = None) -> LadderStep:
    """X1/B1 close ladder decision (RTH, lmt <= 0); lead rulings L1-L3 (3 Dec).
    - Our working close is recognised by identity (own_orders), so a readback with
      broker-filled fields is OURS: no second close; a reprice modifies that orderId and
      the caller records it ({limit, prev_limit, tries+1}, fsynced) BEFORE the modify.
    - Once a close record exists and it is not working, a new close is sent ONLY if fresh
      broker evidence shows that exact orderId + permId Cancelled/ApiCancelled/Inactive
      with a present zero fill and no executions since the record, the journal shows the
      +1/-1 pair and fresh positions are exactly +1/-1. Anything else (not visible,
      Filled while the lane is still open, unknown status, nonzero/missing fill,
      positions or journal disagreeing) = HOLD + critical alert, zero orders.
    - The six-try cap counts close RECORDS in this session (close["tries"])."""
    if lane.get("status") != "open":
        return LadderStep("wait", f"lane is {lane.get('status')}")
    if close is not None:
        bad = close_record_problem(close)
        if bad:
            return LadderStep("hold", bad)
    own = own_orders(lane, close, trades, in_account=in_account, terminal=terminal)
    if own.mismatch:
        return LadderStep("hold", own.mismatch)
    if own.foreign or own.open_trade is not None:
        return LadderStep("hold", "a non-probe or open option order is working while closing")
    tries = _tries(close, session)
    if tries is None:
        return LadderStep("hold", "close record try counter or session malformed")
    if own.close_trade is not None:
        if not want_reprice:
            return LadderStep("wait", "our close is working")
        if tries >= CLOSE_TRIES_PER_SESSION:
            return LadderStep("exhausted", "6 close tries recorded this session")
        oid = _pos_int(getattr(own.close_trade.order, "orderId", None))
        if oid is None:
            return LadderStep("hold", "our working close has no orderId to modify")
        return LadderStep("replace", order_id=oid)
    if close is not None:
        why = _resend_proven(close, evidence)
        if why:
            return LadderStep("hold", f"{why}; no second close")
    if not want_close:
        return LadderStep("wait")
    if journal_holds_pair is not True:
        return LadderStep("hold", "fill journal does not show the +1/-1 pair; no close sent")
    held, pins = held_non_stk(positions, account), op._pins(lane)  # noqa: SLF001
    if held is None or pins is None or held != {pins[0]: Decimal(1), pins[1]: Decimal(-1)}:
        return LadderStep("hold", "fresh positions are not exactly the +1/-1 pair; no close sent")
    if tries >= CLOSE_TRIES_PER_SESSION:
        return LadderStep("exhausted", "6 close tries recorded this session")
    return LadderStep("send")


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


__all__ = ["CLOSE_RESEND_STATUSES", "CLOSE_TRIES_PER_SESSION", "CloseEvidence", "LadderStep", "OwnOrders",
           "close_ladder_step", "close_permitted", "close_record_problem", "held_non_stk", "m9_probe_explains", "open_permitted",
           "own_orders", "shape_violations", "working_from_trade"]
