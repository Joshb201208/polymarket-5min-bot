"""Adapters from ib_async objects to the option probe predicates (option_probe.py).

The hot files (client.py, options_exec_ibkr.py) call these with what they already read
fresh (positions, trades, the order as built for the socket); every decision lives here
or in option_probe so the hot-file diffs stay a few lines each. Malformed or unknown
input = not exempt / not permitted (fail closed).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import weakref
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from stock_agent.ibkr import option_probe as op


_UNSET_DOUBLE = 1.7976931348623157e308   # ib_async UNSET_DOUBLE (real-SDK Order.lmtPrice default)
_UNSET_INTEGER = 2 ** 31 - 1
_NY = ZoneInfo("America/New_York")               # ib_async UNSET_INTEGER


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


# --- lifecycle identity (lead rulings 3 Dec 21:33 (3), L1-L4, P2/P4 amended 21:47) ---------
# Exits never depend on shape-matching a readback. Our own working open / close BAG is
# recognised by durable identity - positive exact permId (Order.permId, or
# orderStatus.permId when the order's is 0) plus orderRef, or, where the row genuinely
# carries one for OUR clientId, the API orderId - and then cross-checked on semantic
# fields. IBKR orderIds are per clientId: an orderId is never compared across clientIds.
# A semantic mismatch, or our ref without a clean id match, is "mismatch" (hold + critical
# alert). Broker-filled fields (auxPrice, openClose, clearingIntent, filledQuantity, BAG
# conId ...) are ignored.

def _pos_int(v: Any) -> int | None:
    return v if type(v) is int and 0 < v < _UNSET_INTEGER else None


def _client(v: Any) -> int | None:
    return v if type(v) is int and 0 <= v < _UNSET_INTEGER else None


def _legs_semantic(c: Any) -> list[tuple[int, str, Decimal]] | None:
    try:
        out = []
        for cl in c.comboLegs:
            con, r = _pos_int(cl.conId), _num(cl.ratio)
            if con is None or r is None or isinstance(cl.ratio, bool) or not isinstance(cl.action, str):
                return None
            out.append((con, cl.action, r))
        return sorted(out)
    except Exception:  # noqa: BLE001
        return None


def _ids(t: Any) -> tuple[int | None, int | None, int | None]:
    """(permId, orderId, clientId) of a Trade row; permId falls back to orderStatus.permId
    only when the order's is not a positive int (P2b(1))."""
    o = t.order
    perm = _pos_int(getattr(o, "permId", None))
    if perm is None:
        perm = _pos_int(getattr(getattr(t, "orderStatus", None), "permId", None))
    return perm, _pos_int(getattr(o, "orderId", None)), _client(getattr(o, "clientId", None))


def _associated(t: Any, rec_ref: str, *, perm_id: Any, order_id: Any, client_id: Any) -> str:
    """'yes' (our ref and a clean positive id match), 'no' (not ours) or 'conflict' (our
    ref or one of our ids, but not a clean association)."""
    ref = _str(getattr(t.order, "orderRef", ""))
    perm, oid, cid = _ids(t)
    want_perm, want_oid, want_cid = _pos_int(perm_id), _pos_int(order_id), _client(client_id)
    perm_hit = want_perm is not None and perm == want_perm
    perm_clash = want_perm is not None and perm is not None and perm != want_perm
    oid_hit = want_oid is not None and want_cid is not None and oid == want_oid and cid == want_cid
    if not rec_ref or ref != rec_ref:
        return "conflict" if (perm_hit or oid_hit) else "no"
    if perm_clash:
        return "conflict"
    return "yes" if (perm_hit or oid_hit) else "conflict"


def _non_guaranteed(o: Any) -> bool:
    """True if smartComboRoutingParams asks for a non-guaranteed combo (or is unreadable)."""
    params = getattr(o, "smartComboRoutingParams", None)
    if params is None or (isinstance(params, (list, tuple)) and not params):
        return False
    if not isinstance(params, (list, tuple)) or not all(hasattr(p, "tag") and hasattr(p, "value") for p in params):
        return True
    try:
        return any(_str(getattr(p, "tag", "")).lower() == "nonguaranteed"
                   and _str(getattr(p, "value", "")).strip().lower() not in ("0", "false", "") for p in params)
    except Exception:  # noqa: BLE001
        return True


def _semantic_ok(t: Any, legs: list[tuple[int, str, Decimal]], limit: Any, symbol: str) -> bool:
    """Semantic cross-check of an identity-matched row (broker-filled fields ignored)."""
    try:
        c, o = t.contract, t.order
        lim, want = _num(getattr(o, "lmtPrice", None)), _num(limit)
        q = getattr(o, "totalQuantity", None)
        return (_str(getattr(c, "secType", "")) == "BAG" and _legs_semantic(c) == legs
                and _str(getattr(c, "symbol", "")) == symbol and _str(getattr(c, "exchange", "")) == "SMART"
                and all(_str(getattr(cl, "exchange", "")) == "SMART" for cl in c.comboLegs)
                and _str(o.action) == "BUY" and not isinstance(q, bool) and _num(q) == 1
                and _str(o.orderType) == "LMT" and lim is not None and want is not None and lim == want
                and _str(o.tif) == "DAY" and getattr(o, "outsideRth", False) is not True and not _non_guaranteed(o))
    except Exception:  # noqa: BLE001
        return False


def _same_order(a: Any, b: Any) -> bool:
    """P2c: two rows for one order - the same positive permId, or (no permId on one of
    them) the same positive orderId for the same clientId with no permId conflict."""
    pa, oa, ca = _ids(a)
    pb, ob, cb = _ids(b)
    if pa is not None and pb is not None:
        return pa == pb
    return oa is not None and oa == ob and ca is not None and ca == cb


def _dedup(rows: list[Any]) -> list[Any] | None:
    """Merge rows of one order. A row with a positive permId REPLACES a merged row that had
    none (so a later row with a different permId is compared against it, stays separate
    and surfaces as a mismatch); merging is never transitive through a permId-less row."""
    out: list[Any] = []
    for t in rows:
        hit = [i for i, u in enumerate(out) if _same_order(t, u)]
        if not hit:
            out.append(t)
            continue
        if len(hit) > 1:
            out.append(t)               # matches two kept rows: keep it, it is a conflict
            continue
        i = hit[0]
        if _ids(out[i])[0] is None and _ids(t)[0] is not None:
            out[i] = t
    return out


@dataclass(frozen=True)
class OwnOrders:
    open_trade: Any = None       # our working open BAG (semantics verified), if any
    close_trade: Any = None      # our working close BAG (semantics verified), if any
    foreign: int = 0             # other working non-STK orders in the account
    mismatch: str = ""           # non-empty = hold + critical alert


def own_orders(lane: Mapping[str, Any], close: Mapping[str, Any] | None, trades: Iterable[Any], *,
               in_account: Callable[[Any], bool], terminal: Callable[[Any], bool]) -> OwnOrders:
    """Classify the working non-STK orders by durable identity (never by shape). ``close``
    is the durable close record (close_record_problem) of the LAST close, or None. Rows
    for one order seen twice (e.g. _refresh_open() + ib.trades()) are merged; every row
    must pass the semantic check, so two rows of one order that differ = mismatch."""
    rec = lane.get("record") or {}
    pins = op._pins(lane)  # noqa: SLF001 - same module family
    if pins is None:
        return OwnOrders(mismatch="probe lane has no record")
    long_c, short_c = pins
    sym = _str(rec.get("underlying"))
    open_legs = sorted([(long_c, "BUY", Decimal(1)), (short_c, "SELL", Decimal(1))])
    close_legs = sorted([(long_c, "SELL", Decimal(1)), (short_c, "BUY", Decimal(1))])
    found_open, found_close, foreign = [], [], 0
    try:
        for t in trades:
            if _str(getattr(t.contract, "secType", "")) == "STK" or not in_account(t.order) or terminal(t):
                continue
            a_open = _associated(t, _str(rec.get("ref")), perm_id=lane.get("perm_id"),
                                 order_id=lane.get("order_id"), client_id=lane.get("client_id"))
            a_close = ("no" if not close else
                       _associated(t, _str(close.get("ref")), perm_id=close.get("perm_id"),
                                   order_id=close.get("order_id"), client_id=close.get("client_id")))
            if a_open == "conflict" or a_close == "conflict":
                return OwnOrders(mismatch="a working order carries a probe ref or id without a clean match")
            if a_open == "yes":
                if not _semantic_ok(t, open_legs, rec.get("limit"), sym):
                    return OwnOrders(mismatch="the working probe open BAG differs from the record")
                found_open.append(t)
            elif a_close == "yes":
                if not _semantic_ok(t, close_legs, close.get("limit"), sym):
                    return OwnOrders(mismatch="the working probe close BAG differs from the close record")
                found_close.append(t)
            else:
                foreign += 1
    except Exception:  # noqa: BLE001
        return OwnOrders(mismatch="working order rows malformed")
    found_open, found_close = _dedup(found_open), _dedup(found_close)
    if len(found_open) > 1 or len(found_close) > 1 or (found_open and found_close):
        return OwnOrders(mismatch="more than one probe order is working")
    return OwnOrders(found_open[0] if found_open else None, found_close[0] if found_close else None, foreign)


CLOSE_TRIES_PER_SESSION = 6     # X1: at most 6 close RECORDS (sends) per NY session
CLOSE_RESEND_STATUSES = frozenset({"Cancelled", "ApiCancelled", "Inactive"})
EVIDENCE_SOURCES = frozenset({"live", "completed"})


@dataclass(frozen=True)
class LadderStep:
    action: str                  # "hold" | "wait" | "send" | "cancel" | "exhausted"
    why: str = ""
    order_id: int | None = None  # cancel: the working close's orderId (our clientId)
    critical: bool = False       # hold that must raise a critical alert (e.g. permId bind timeout)


# A placed close (placeOrder returned) whose permId is not yet bound: wait at most this long
# for the bind. IBKR normally reports openOrder/orderStatus with a permId within ~1 s of
# placeOrder (UNVERIFIED as an SLA); 45 s covers Gateway lag plus one ladder tick and sits
# inside the lead's 30-60 s ruling. Past it = HOLD + critical alert; exit only by the
# close-clear proof or a fill proof. Across a restart the store's boot already holds.
CLOSE_BIND_WAIT_S = 45


_MINTED: dict[int, tuple[Any, tuple[Any, ...], Any]] = {}


def _freeze(v: Any) -> Any:
    """A by-value, hashable copy of a held container (R4-1): a Mapping / list / set held by
    a minted object is snapshotted by CONTENT, never by reference, so an in-place change
    after minting no longer matches."""
    if isinstance(v, Mapping):
        return ("<map>", tuple(sorted(((repr(k), _freeze(x)) for k, x in v.items()), key=lambda kv: kv[0])))
    if isinstance(v, (list, tuple)):
        return ("<seq>", type(v).__name__, tuple(_freeze(x) for x in v))
    if isinstance(v, (set, frozenset)):
        return ("<set>", tuple(sorted(repr(_freeze(x)) for x in v)))
    return v


def _snapshot(obj: Any) -> tuple[Any, ...]:
    return tuple(id(v) if f.name == "trade" else _freeze(v) for f in fields(obj) for v in (getattr(obj, f.name),))


def _mint(obj: Any, rebuild: Callable[[], Any] | None = None) -> Any:
    """Register an adapter-built object: id -> (weakref, field snapshot, rebuild from the
    raw rows). A copy (e.g. dataclasses.replace) is a new object and is not registered;
    an in-place field change no longer matches the snapshot; a raw row changed after the
    build no longer rebuilds to the same verdict (lead: G1/G2 binding)."""
    key = id(obj)
    _MINTED[key] = (weakref.ref(obj, lambda _r, k=key: _MINTED.pop(k, None)), _snapshot(obj), rebuild)
    return obj


def _minted(obj: Any) -> bool:
    """True only for the very object the adapter built, unchanged, whose raw rows still
    rebuild to exactly the same fields (recomputed here, at the point of use)."""
    e = _MINTED.get(id(obj))
    if e is None or e[0]() is not obj or e[1] != _snapshot(obj):
        return False
    if e[2] is None:
        return True
    try:
        again = e[2]()
    except Exception:  # noqa: BLE001
        return False
    return again is not None and type(again) is type(obj) and _snapshot(again) == e[1]


@dataclass(frozen=True)
class CloseEvidence:
    """Broker evidence about the RECORDED close; built ONLY by close_evidence_from_trade
    (lead ruling L1 amended): hand-made instances are refused."""
    source: str
    ref: str
    perm_id: int | None
    order_id: int | None
    client_id: int | None
    status: str
    filled: Decimal | None
    fresh: bool
    executions_since_record: Any
    trade: Any = field(repr=False, compare=False, default=None)


def _evidence(trade: Any, executions_since_record: Any) -> CloseEvidence | None:
    o, st = trade.order, trade.orderStatus
    status = getattr(st, "status", None)
    raw_oq = getattr(o, "filledQuantity", None)
    absent = raw_oq is None or (type(raw_oq) is float and raw_oq == _UNSET_DOUBLE)
    oq = _num(raw_oq) if isinstance(raw_oq, (int, float, Decimal)) and not isinstance(raw_oq, bool) else None
    junk = not absent and oq is None          # present but not a finite number (nan, inf, "0", True)
    if _pos_int(getattr(o, "orderId", None)) is None:
        # the reqCompletedOrders row signature (ib_async 2.1.0: no orderId on the wire,
        # synthetic orderStatus): fill = Order.filledQuantity only, no orderId / clientId
        source, perm, oid, cid, filled = "completed", _pos_int(getattr(o, "permId", None)), None, None, oq
        sf = getattr(st, "filled", None)
        sf_num = isinstance(sf, (int, float, Decimal)) and not isinstance(sf, bool)
        if not (sf_num and _num(sf) == 0):           # None / missing included: never proves zero
            filled = _num(sf) if sf_num and _num(sf) is not None else None   # never mask it
    else:
        source = "live"
        perm, oid, cid = _ids(trade)
        raw = getattr(st, "filled", None)
        filled = _num(raw) if isinstance(raw, (int, float, Decimal)) and not isinstance(raw, bool) else None
    if oq is not None and oq != 0:
        filled = oq                     # a present nonzero order fill = filled, whatever the row
    if junk:
        filled = None                   # H1: present but unreadable = not a proven zero
    return CloseEvidence(source=source, ref=_str(getattr(o, "orderRef", "")), perm_id=perm, order_id=oid,
                         client_id=cid, status=status if isinstance(status, str) else "", filled=filled,
                         fresh=True, executions_since_record=executions_since_record, trade=trade)


def close_evidence_from_trade(trade: Any, *, fresh: bool, executions_since_record: int) -> CloseEvidence | None:
    """The one adapter (L1 amended, P4; G3: the caller never names the source). A row with
    a positive Order.orderId is live (openOrder / orderStatus this session: fill =
    orderStatus.filled); a row without one is a reqCompletedOrders row (ib_async 2.1.0
    carries no orderId and a synthetic status there: fill = Order.filledQuantity ONLY,
    UNSET = not zero). In both, a present nonzero Order.filledQuantity is a fill. The
    result is re-derived from the same raw row at the point of use."""
    if fresh is not True:
        return None
    try:
        ev = _evidence(trade, executions_since_record)
    except Exception:  # noqa: BLE001
        return None
    return _mint(ev, lambda: _evidence(trade, executions_since_record))


def _iso_day(v: Any) -> date | None:
    """A strict ISO YYYY-MM-DD weekday string -> date; anything else None."""
    if type(v) is not str or len(v) != 10:
        return None
    try:
        d = date.fromisoformat(v)
    except ValueError:
        return None
    return d if d.isoformat() == v and d.weekday() < 5 else None


CLOSE_RECORD_KEYS = frozenset({"ref", "client_id", "order_id", "perm_id", "limit", "status", "tries", "session"})
CLOSE_STATUSES = frozenset({"pending_send", "working", "terminal", "terminal_unfilled", "cleared"})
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
    """'' if the durable close record is well formed on read (L4: a record that fails
    validation is a hold, never a default); else what is wrong. order_id / client_id are
    bound in the record BEFORE placeOrder (P2a, same COMMIT pattern as the open); perm_id
    is None until the broker reports it."""
    if not isinstance(close, Mapping) or set(close) != CLOSE_RECORD_KEYS:
        return "close record keys malformed"
    if type(close["ref"]) is not str or not close["ref"]:
        return "close record ref malformed"
    if _pos_int(close["order_id"]) is None or _client(close["client_id"]) is None:
        return "close record order_id / client_id malformed"
    if close["perm_id"] is not None and _pos_int(close["perm_id"]) is None:
        return "close record perm_id malformed"
    if (close["status"] in ("pending_send", "cleared")) != (close["perm_id"] is None):
        # R4-2: pending_send / cleared never had a permId; working / terminal /
        # terminal_unfilled only exist once the broker reported one (else = hold)
        return "close record status and permId disagree (permId is None iff pending_send / cleared)"
    if not _penny_credit(close["limit"]):
        return "close record limit malformed"
    if type(close["status"]) is not str or close["status"] not in CLOSE_STATUSES:
        return "close record status malformed"
    t = close["tries"]
    if type(t) is not int or not 1 <= t <= CLOSE_TRIES_PER_SESSION:
        return "close record tries malformed"
    if _iso_day(close["session"]) is None:
        return "close record session is not an ISO trading date"
    return ""


def _tries(close: Mapping[str, Any] | None, session: str) -> int | None:
    """Close records used in ``session``: the record's tries if its session is the same
    day, 0 if strictly earlier; None (hold) if either session is missing or malformed or
    the record's session is LATER than ours."""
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


def _resend_proven(lane: Mapping[str, Any], close: Mapping[str, Any], ev: Any) -> str:
    """'' if the recorded close is broker-confirmed terminal with a present zero fill, no
    executions since the record, and is provably THIS close (permId + orderRef +
    semantics, + orderId only where the source carries one for our clientId)."""
    if not isinstance(ev, CloseEvidence) or not _minted(ev) or ev.fresh is not True:
        return "no fresh adapter-built broker evidence for the recorded close"
    pid = _pos_int(close.get("perm_id"))
    if pid is None or ev.perm_id != pid or ev.ref != close.get("ref"):
        return "broker evidence is not for the recorded close's permId + orderRef"
    if ev.source == "live" and ev.client_id is not None and ev.client_id == close.get("client_id") \
            and ev.order_id is not None and ev.order_id != close.get("order_id"):
        return "broker evidence orderId differs from the recorded close"
    pins = op._pins(lane)  # noqa: SLF001
    if pins is None or not _semantic_ok(ev.trade, sorted([(pins[0], "SELL", Decimal(1)), (pins[1], "BUY", Decimal(1))]),
                                        close.get("limit"), _str((lane.get("record") or {}).get("underlying"))):
        return "broker evidence differs from the recorded close"
    if ev.status not in CLOSE_RESEND_STATUSES:
        return f"recorded close status {ev.status!r} is not Cancelled/ApiCancelled/Inactive"
    if ev.filled is None or ev.filled != 0:
        return "recorded close fill is not a present zero"
    if type(ev.executions_since_record) is not int or ev.executions_since_record != 0:
        return "executions seen since the close record"
    return ""


def close_unfilled_problem(lane: Mapping[str, Any], close: Mapping[str, Any], evidence: Any) -> str:
    """'' if ``evidence`` (minted, re-verified) proves THIS recorded close terminal with a
    present zero fill and no executions; the store persists close status
    "terminal_unfilled" only then (C3-1)."""
    if close_record_problem(close):
        return close_record_problem(close)
    if close.get("perm_id") is None:
        return "the close has no broker permId"
    return _resend_proven(lane, close, evidence)


def close_filled_problem(lane: Mapping[str, Any], close: Mapping[str, Any], evidence: Any) -> str:
    """'' if ``evidence`` proves THIS recorded close Filled for exactly 1 (lane -> closed)."""
    if close_record_problem(close) or close.get("perm_id") is None:
        return "close record malformed or without a permId"
    if not isinstance(evidence, CloseEvidence) or not _minted(evidence):
        return "no fresh adapter-built broker evidence for the recorded close"
    if evidence.perm_id != close["perm_id"] or evidence.ref != close["ref"]:
        return "broker evidence is not for the recorded close's permId + orderRef"
    if evidence.source == "live" and evidence.client_id == close["client_id"] and evidence.order_id is not None \
            and evidence.order_id != close["order_id"]:
        return "broker evidence orderId differs from the recorded close"
    pins = op._pins(lane)  # noqa: SLF001
    if pins is None or not _semantic_ok(evidence.trade, sorted([(pins[0], "SELL", Decimal(1)),
                                                                (pins[1], "BUY", Decimal(1))]),
                                        close["limit"], _str((lane.get("record") or {}).get("underlying"))):
        return "broker evidence differs from the recorded close"
    if evidence.status != "Filled" or evidence.filled != 1:
        return "the recorded close is not Filled for exactly 1"
    return ""


def close_ladder_step(lane: Mapping[str, Any], close: Mapping[str, Any] | None, trades: Iterable[Any],
                      positions: Iterable[Any], *, account: str, session: str,
                      in_account: Callable[[Any], bool], terminal: Callable[[Any], bool],
                      want_close: bool, want_reprice: bool, journal_holds_pair: bool,
                      evidence: CloseEvidence | None = None, placed_at: str | None = None,
                      now: str | None = None) -> LadderStep:
    """X1/B1 close ladder decision (RTH, lmt <= 0). No order modify in this release
    (L2 amended): a reprice is "cancel" of our working close (by its orderId for our
    clientId), then - once the cancel is proven terminal-unfilled - a fresh close with a
    NEW record (6 records per session). A new close after a record is sent ONLY on
    adapter-built evidence (close_evidence_from_trade) that the recorded close is
    Cancelled/ApiCancelled/Inactive with a present zero fill and no executions, with
    the journal and fresh positions exactly +1/-1. Anything else = HOLD, zero orders."""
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
    if close is not None and close.get("status") == "pending_send":
        # store ruling 3 Dec: placeOrder may return before the permId arrives; the record
        # stays pending_send (perm None) with a durable close_placed_at. While the permId is
        # unbound: no resend, no cancel-replace, no terminal - only wait for the bind.
        if placed_at is None:
            if own.close_trade is not None:
                return LadderStep("hold", "a close recorded as not placed is visible at the broker", critical=True)
        else:
            t0, t1 = _utc(placed_at), _utc(now)
            if t0 is None or t1 is None or t1 < t0:
                return LadderStep("hold", "close_placed_at / now unreadable; permId bind unproven", critical=True)
            if (t1 - t0).total_seconds() <= CLOSE_BIND_WAIT_S:
                return LadderStep("wait", "close placed; waiting for the permId bind")
            return LadderStep("hold", f"close placed but no permId bound within {CLOSE_BIND_WAIT_S} s; "
                                      "exit only by the close-clear or a fill proof", critical=True)
    if own.close_trade is not None:
        if close is not None and close.get("status") in ("cleared", "terminal_unfilled"):
            return LadderStep("hold", "a close recorded as never sent / terminal-unfilled is visible at the broker")
        if not want_reprice:
            return LadderStep("wait", "our close is working")
        if tries >= CLOSE_TRIES_PER_SESSION:
            return LadderStep("exhausted", "6 close records this session; no reprice")
        _, oid, cid = _ids(own.close_trade)
        if oid is None or cid is None or cid != close.get("client_id") or oid != close.get("order_id"):
            return LadderStep("hold", "our working close cannot be cancelled by orderId from this client")
        return LadderStep("cancel", order_id=oid)
    if close is not None and close.get("status") not in ("cleared", "terminal_unfilled"):
        # "terminal_unfilled" = the store persisted it ONLY after close_unfilled_problem(...)
        # == '' on adapter-built evidence (C3-1: the proof survives the Gateway's midnight
        # reset of reqCompletedOrders, so T-1 exits are not bricked). Any other prior
        # record ("working", "terminal", "pending_send") needs fresh evidence = hold.
        # "cleared" = the audited operator route (store option_probe_close_clear) proved a
        # pending_send close never reached the broker (no permId; open/completed/executions
        # all 'none'). Every fresh check below (no own/foreign order, journal, exact +1/-1,
        # cap) still runs, so a close that did fill or is working still holds.
        why = _resend_proven(lane, close, evidence)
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
        return LadderStep("exhausted", "6 close records this session")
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


__all__ = ["CLOSE_BIND_WAIT_S", "CLOSE_PLACED_MIN_WAIT_S", "CLOSE_RESEND_STATUSES", "CLOSE_TRIES_PER_SESSION", "CloseEvidence", "LadderStep", "OwnOrders",
           "close_evidence_from_trade", "close_ladder_step", "close_permitted", "close_record_problem",
           "held_non_stk", "m9_probe_explains", "open_permitted", "own_orders", "shape_violations",
           "working_from_trade"]
__all__ += ["ManualUnfreezeProof", "manual_unfreeze_problem", "manual_unfreeze_proof", "manual_unfreeze_read", 'ATTESTATION_KEYS', 'ATTESTED_FINDINGS', 'CLEAR_MAX_AGE_S', 'CLEAR_MIN_GAP_S', 'CLEAR_READ_SOURCES', 'CLOSE_RECORD_KEYS', 'CLOSE_STATUSES', 'EVIDENCE_SOURCES', 'HW_VIEW_KEYS', 'ClearProof', 'ClearRead', 'CloseClearProof', 'ManualClearProof', 'UnfreezeProof', 'clear_no_send_proof', 'clear_proof_problem', 'clear_read', 'close_clear_proof', 'close_clear_proof_problem', 'close_clear_read', 'cleared_close_record', 'close_filled_problem', 'close_unfilled_problem', 'manual_clear_problem', 'manual_clear_proof', 'manual_clear_read', 'unfreeze_proof', 'unfreeze_proof_problem', 'unfreeze_read']  # noqa: PLE0605  (the X3a / close-clear / U1 / manual surface, defined below)


# ------------------------------------------------------------------ X3a audited clear of an OPEN-lane hold
CLEAR_READ_SOURCES = ("open_orders", "completed_orders", "executions", "positions")
CLEAR_MIN_GAP_S = 30
CLEAR_MAX_AGE_S = 600       # the first read may be at most 10 min old when the clear is written


def _utc(v: Any) -> datetime | None:
    if type(v) is not str:
        return None
    try:
        t = datetime.fromisoformat(v)
    except ValueError:
        return None
    return t if t.tzinfo is not None and t.utcoffset() == timedelta(0) else None


def _touches(c: Any, legs: tuple[int, int]) -> bool | None:
    """True if a contract is (or has a combo leg on) either probe leg conId; None if unreadable."""
    try:
        cons = [getattr(c, "conId", 0)] + [cl.conId for cl in (getattr(c, "comboLegs", None) or [])]
    except Exception:  # noqa: BLE001
        return None
    if any(type(x) is not int for x in cons):
        return None
    return any(x in legs for x in cons)


@dataclass(frozen=True)
class ClearRead:
    at: str
    digest: str
    problem: str            # '' = clean
    ref: str
    order_id: int | None
    client_id: int | None
    kind: str = "open"      # "open": X3a open-lane clear; "close": audited close-record clear


def clear_read(lane: Mapping[str, Any], *, at: str, account: str, fresh_connection: bool,
               complete: Mapping[str, bool], open_trades: Iterable[Any], completed_trades: Iterable[Any],
               fills: Iterable[Any], positions: Iterable[Any], underlying_unexplained: Any) -> ClearRead:
    """See _clear_read. The verdict is minted against the raw rows and recomputed from
    them at the point of use (clear_proof_problem)."""
    lane_c = json.loads(json.dumps(lane, default=str))
    rows: dict[str, Any] = dict(at=at, account=account, fresh_connection=fresh_connection,
                complete=dict(complete) if isinstance(complete, Mapping) else complete,
                open_trades=tuple(open_trades), completed_trades=tuple(completed_trades), fills=tuple(fills),
                positions=tuple(positions), underlying_unexplained=underlying_unexplained)
    return _mint(_clear_read(lane_c, **rows), lambda: _clear_read(lane_c, **rows))


def close_clear_read(lane: Mapping[str, Any], close: Mapping[str, Any], *, at: str, account: str,
                     fresh_connection: bool, complete: Mapping[str, bool], open_trades: Iterable[Any],
                     completed_trades: Iterable[Any], fills: Iterable[Any], positions: Iterable[Any],
                     underlying_unexplained: Any) -> ClearRead:
    """One read for the audited clear of a pending_send CLOSE record (lead ruling, 3 Dec):
    open / completed / executions show nothing for the close ref, the close's orderId under
    its clientId, or either leg conId (the filled open itself - lane ref + lane permId - is
    the only leg row allowed), and the positions read shows EXACTLY the +1/-1 pair (0/0 or
    anything else = refuse: go to fill proof, or hold + alert)."""
    lane_c = json.loads(json.dumps(lane, default=str))
    close_c = json.loads(json.dumps(close, default=str)) if isinstance(close, Mapping) else None
    rows: dict[str, Any] = dict(at=at, account=account, fresh_connection=fresh_connection,
                                complete=dict(complete) if isinstance(complete, Mapping) else complete,
                                open_trades=tuple(open_trades), completed_trades=tuple(completed_trades),
                                fills=tuple(fills), positions=tuple(positions),
                                underlying_unexplained=underlying_unexplained)
    return _mint(_clear_read(lane_c, close=close_c, **rows), lambda: _clear_read(lane_c, close=close_c, **rows))


def _earlier_close_unfilled(t: Any) -> bool:
    """A completed row that is terminal-unfilled by the strict completed-row rule."""
    ev = _evidence(t, 0)        # the same symmetric fill rule as the ladder (st.filled included)
    return ev is not None and ev.status in CLOSE_RESEND_STATUSES \
        and ev.filled is not None and ev.filled == 0


def _clear_read(lane: Mapping[str, Any], *, at: str, account: str, fresh_connection: bool,
                complete: Any, open_trades: Iterable[Any], completed_trades: Iterable[Any],
                fills: Iterable[Any], positions: Iterable[Any], underlying_unexplained: Any = None,
                close: Any = "open") -> ClearRead:
    """One X3a proof read (all-client: reqAllOpenOrders, reqCompletedOrders(apiOnly=False),
    reqExecutions with an empty filter, reqPositions) on a fresh connection. Clean only if
    every source completed and NOTHING carries our orderRef, our pre-allocated orderId under
    our clientId, or either leg conId, and both legs are exactly zero in ``account``."""
    r = lane.get("record") or {}
    kind = close if close in ("open", "manual") else "close"
    legs = op._pins(lane)  # noqa: SLF001
    problems: list[str] = []
    open_ref, open_perm = _str(r.get("ref")), _pos_int(lane.get("perm_id"))
    if kind in ("open", "manual"):
        ref, oid, cid = open_ref, _pos_int(lane.get("order_id")), _client(lane.get("client_id"))
    else:
        if close_record_problem(close) or close.get("status") != "pending_send" or close.get("perm_id") is not None:
            problems.append("close record is not a well-formed pending_send close without a permId")
        c = close if isinstance(close, Mapping) else {}
        ref, oid, cid = _str(c.get("ref")), _pos_int(c.get("order_id")), _client(c.get("client_id"))
        if open_perm is None or not open_ref:
            problems.append("the lane has no confirmed open (ref + permId)")

    def the_open(o_ref: str, perm: Any) -> bool:
        """The filled open BAG itself (close kind only): lane ref AND lane permId."""
        return kind == "close" and open_perm is not None and o_ref == open_ref and _pos_int(perm) == open_perm

    counts: dict[str, int] = {}
    if _utc(at) is None:
        problems.append("read 'at' is not a UTC ISO timestamp")
    if fresh_connection is not True:
        problems.append("read not on a fresh connection")
    if not isinstance(complete, Mapping) or set(complete) != set(CLEAR_READ_SOURCES) \
            or any(complete[k] is not True for k in CLEAR_READ_SOURCES):
        problems.append("a proof read failed, was partial or timed out")
    if not ref or legs is None or type(account) is not str or not account:
        problems.append("lane record / account unreadable")
        legs = (-1, -1)

    def orders(name: str, rows: Iterable[Any], *, by_order_id: bool) -> None:
        n = 0
        try:
            for t in rows:
                n += 1
                o = t.order
                if _str(getattr(o, "orderRef", "")) == ref:
                    problems.append(f"{name}: a row carries our orderRef")
                o_ref = _str(getattr(o, "orderRef", ""))
                if name == "completed_orders" and the_open(o_ref, getattr(o, "permId", None)):
                    continue                    # the filled open BAG; nothing else may touch the legs
                if name == "completed_orders" and kind == "close" and o_ref != ref and o_ref != open_ref \
                        and o_ref.startswith(op.PROBE_REF_PREFIX) and _earlier_close_unfilled(t):
                    continue                    # an EARLIER close record, proven cancelled with a zero fill
                if kind == "close" and _str(getattr(o, "orderRef", "")) == open_ref:
                    problems.append(f"{name}: a row with the open's orderRef that is not the filled open")
                if by_order_id and oid is not None and getattr(o, "orderId", None) == oid \
                        and getattr(o, "clientId", None) == cid:
                    problems.append(f"{name}: our pre-allocated orderId under our clientId")
                if kind == "manual" and name == "open_orders" \
                        and _str(getattr(t.contract, "secType", "")) not in ("STK", ""):
                    problems.append("open_orders: an option order is working (all clients)")
                hit = _touches(t.contract, legs)
                if hit is not False:
                    problems.append(f"{name}: a row is on a probe leg conId (or unreadable)")
        except Exception:  # noqa: BLE001
            problems.append(f"{name}: unreadable")
        counts[name] = n

    orders("open_orders", open_trades, by_order_id=True)
    orders("completed_orders", completed_trades, by_order_id=False)   # ib_async: no orderId there
    n = 0
    open_fill = [Decimal(0), Decimal(0)]
    open_bag = 0
    try:
        for f in fills:
            n += 1
            e = f.execution
            if _str(getattr(e, "orderRef", "")) == ref:
                problems.append("executions: a fill carries our orderRef")
            if the_open(_str(getattr(e, "orderRef", "")), getattr(e, "permId", None)):
                # R-EX: exactly the proven open BAG's own leg fills, at most 1 BUY long and
                # 1 SELL short in total; a BAG-level report of it carries no leg quantity
                con = getattr(f.contract, "conId", None)
                side, q = _str(getattr(e, "side", "")), _qty(getattr(e, "shares", None))
                if _str(getattr(f.contract, "secType", "")) == "BAG" and con not in legs:
                    # UNVERIFIED whether IBKR reports a combo-level row: at most ONE, BOT 1
                    open_bag += 1
                    if open_bag > 1 or side != "BOT" or q != 1:
                        problems.append("executions: an open-BAG combo-level row that is not one BOT 1")
                    continue
                if con == legs[0] and side == "BOT" and q is not None and q > 0:
                    open_fill[0] += q
                elif con == legs[1] and side == "SLD" and q is not None and q > 0:
                    open_fill[1] += q
                else:
                    problems.append("executions: an open-BAG fill that is not a +1 long / -1 short leg fill")
                if open_fill[0] > 1 or open_fill[1] > 1:
                    problems.append("executions: open-BAG leg fills exceed 1 BUY long / 1 SELL short")
                continue
            if kind == "close" and _str(getattr(e, "orderRef", "")) == open_ref:
                problems.append("executions: a fill with the open's orderRef that is not the open")
            if oid is not None and getattr(e, "orderId", None) == oid and getattr(e, "clientId", None) == cid:
                problems.append("executions: a fill for our pre-allocated orderId under our clientId")
            if _touches(f.contract, legs) is not False:
                problems.append("executions: a fill on a probe leg conId (or unreadable)")
    except Exception:  # noqa: BLE001
        problems.append("executions: unreadable")
    counts["executions"] = n
    n = 0
    held = {legs[0]: Decimal(0), legs[1]: Decimal(0)}
    und_sym, und_con = _str(r.get("underlying")), r.get("underlying_con_id")
    try:
        for p in positions:
            n += 1
            acct, con = getattr(p, "account", None), getattr(p.contract, "conId", None)
            if type(acct) is not str or not acct or type(con) is not int:
                problems.append("positions: a row is unreadable")
                continue
            if acct != account:
                continue
            sec, sym = getattr(p.contract, "secType", None), getattr(p.contract, "symbol", None)
            q = _qty(getattr(p, "position", None))
            if q is None:
                # R4-3: account-exact; an unreadable (None / NaN) quantity on ANY row refuses
                problems.append("positions: a position quantity is unreadable")
            elif con in legs:
                held[con] += q
            elif type(sec) is not str:
                problems.append("positions: a row has no secType")
            elif sec in _OPTION_SEC and q != 0:
                # R4-3: any other option-type position, any symbol (adjusted roots included)
                problems.append("positions: another option position is held in the account")
    except Exception:  # noqa: BLE001
        problems.append("positions: unreadable")
    uu = underlying_unexplained
    if not isinstance(uu, (int, Decimal)) or isinstance(uu, bool) or uu != 0:
        problems.append("positions: the underlying STK position is not exactly the journal-explained quantity")
    zero = kind in ("open", "manual")
    want = {legs[0]: Decimal(0), legs[1]: Decimal(0)} if zero else {legs[0]: Decimal(1), legs[1]: Decimal(-1)}
    if held != want:
        problems.append("positions: probe legs are not exactly zero" if zero
                        else "positions: probe legs are not exactly the +1/-1 pair")
    counts["positions"] = n
    digest = hashlib.sha256(json.dumps({"kind": kind, "at": at, "account": account, "ref": ref, "order_id": oid,
                                        "client_id": cid, "legs": list(legs), "counts": counts,
                                        "problems": problems}, sort_keys=True).encode()).hexdigest()
    return ClearRead(at=at if isinstance(at, str) else "", digest=digest, problem="; ".join(problems), ref=ref,
                     order_id=oid, client_id=cid, kind=kind)


@dataclass(frozen=True)
class ClearProof:
    by: str
    at: str
    gateway: str
    reads: tuple[ClearRead, ClearRead]
    runner_lock_free: bool = False          # Way 2: no live runner can still flush an order
    evicted_client_id: int | None = None    # Way 2: brief connect on the lane's clientId before read 1

    def audit(self) -> dict[str, str]:
        return {"by": self.by, "at": self.at, "gateway": self.gateway,
                "read1_at": self.reads[0].at, "read1_digest": self.reads[0].digest,
                "read2_at": self.reads[1].at, "read2_digest": self.reads[1].digest,
                "runner_lock_free": str(self.runner_lock_free), "evicted_client_id": str(self.evicted_client_id),
                "clear_kind": "same_session_api_proven"}


_UNSAID: Any = object()      # placed_at not passed (a close clear must say it: None = never placed)
CLOSE_PLACED_MIN_WAIT_S = 120   # lead Q1 (22:33): read 1 of a placed-close clear >= 120 s after placement


def clear_proof_problem(lane: Mapping[str, Any], proof: Any, close: Mapping[str, Any] | None = None, *,
                        placed_at: Any = _UNSAID) -> str:
    """'' if ``proof`` satisfies X3a for this lane (``close`` None) or the audited close
    clear for ``close``; else why the clear is refused. For a close, ``placed_at`` is the
    store's durable close_placed_at (None = placeOrder never returned) and must be passed."""
    if not isinstance(proof, ClearProof) or not _minted(proof):
        return "the clear needs a ClearProof from clear_no_send_proof / close_clear_proof"
    if type(proof) is ManualClearProof:
        return manual_clear_problem(lane, proof) if close is None else "a manual clear is for the open lane only"
    if close is None:
        r = lane.get("record") or {}
        kind, want = "open", (_str(r.get("ref")), _pos_int(lane.get("order_id")), _client(lane.get("client_id")))
    else:
        if close_record_problem(close) or close.get("status") != "pending_send" or close.get("perm_id") is not None:
            return "only a well-formed pending_send close without a permId can be cleared"
        kind, want = "close", (close["ref"], close["order_id"], close["client_id"])
    if type(proof) is not (ClearProof if kind == "open" else CloseClearProof):
        return "the clear needs an open (X3a) proof" if kind == "open" else "the clear needs a close proof"
    bad = _proof_common(proof, kind, want)
    if bad:
        return bad
    if proof.evicted_client_id != want[2] or want[2] is None:
        return "Way 2: the tool must first connect on the lane's clientId (evicting any lingering socket)"
    if kind == "close":
        # lead Q1 (22:33): a PLACED close (placeOrder returned, no permId) needs read 1 at
        # least 120 s after close_placed_at, and is bound to that placement in the proof
        if placed_at is _UNSAID:
            return "a close clear must be given close_placed_at (None = never placed)"
        if placed_at != proof.placed_at:
            return "the close proof was built for a different close_placed_at"
        if placed_at is not None:
            t0, t1 = _utc(placed_at), _utc(proof.reads[0].at)
            if t0 is None or t1 is None:
                return "close_placed_at unreadable"
            if (t1 - t0).total_seconds() < CLOSE_PLACED_MIN_WAIT_S:
                return f"a placed close's first proof read must be >= {CLOSE_PLACED_MIN_WAIT_S} s after placement"
    rec = lane.get("record") or {}
    return _session_problem(rec, proof, session=rec.get("session") if kind == "open"
                            else close.get("session"), same=True)  # type: ignore[union-attr]


def _session_problem(rec: Mapping[str, Any], proof: Any, *, session: Any, same: bool) -> str:
    """Both reads after the record's 'at'; ``same``: both in the record's NY session (the
    Gateway still holds that day's completed orders + executions); else both on one LATER
    NY day (manual-attested path only)."""
    rec_at = _utc(rec.get("at"))
    t1, t2 = _utc(proof.reads[0].at), _utc(proof.reads[1].at)
    if rec_at is None or t1 is None or t2 is None or t1 < rec_at:
        return "both proof reads must be taken after the record's 'at'"
    day = _iso_day(session)
    if day is None:
        return "record session unreadable"
    d1, d2 = t1.astimezone(_NY).date(), t2.astimezone(_NY).date()
    if same:
        if d1 == d2 == day:
            return ""
        return ("the API-proven clear is same-NY-session only; a later session needs the owner-attested "
                "manual clear")
    if d1 == d2 and d1 > day:
        return ""
    return "the manual clear's reads must both be on one NY day after the record's session"


def _proof_common(proof: Any, kind: str, want: tuple[Any, ...]) -> str:
    if len(proof.reads) != 2 or not all(isinstance(x, ClearRead) and _minted(x) for x in proof.reads):
        return "the clear needs exactly two adapter-built proof reads"
    for x in proof.reads:
        if x.problem:
            return f"proof read at {x.at!r} not clean: {x.problem}"
        if x.kind != kind:
            return f"a proof read is a {x.kind} read, not a {kind} read"
        if (x.ref, x.order_id, x.client_id) != want:
            return "a proof read is for a different ref / orderId / clientId"
    t1, t2, now = _utc(proof.reads[0].at), _utc(proof.reads[1].at), _utc(proof.at)
    if None in (t1, t2, now):
        return "proof timestamps must be UTC ISO"
    if (t2 - t1).total_seconds() < CLEAR_MIN_GAP_S:
        return f"the two proof reads must be at least {CLEAR_MIN_GAP_S} s apart, in order"
    if now < t2 or (now - t1).total_seconds() > CLEAR_MAX_AGE_S:
        return "the clear must follow the reads within 10 minutes"
    if not proof.by.strip() or not proof.gateway.strip():
        return "the clear needs the operator and the Gateway / marker state"
    if proof.runner_lock_free is not True:
        return "Way 2: the runner lock must be free (no live runner can still flush an order)"
    return ""


def _yyyymmdd(v: Any) -> date | None:
    if type(v) is not str or len(v) != 8 or not v.isdigit():
        return None
    try:
        return date(int(v[:4]), int(v[4:6]), int(v[6:]))
    except ValueError:
        return None


def clear_no_send_proof(lane: Mapping[str, Any], reads: Iterable[ClearRead], *, by: str, at: str,
                        gateway: str, runner_lock_free: bool, evicted_client_id: int | None) -> ClearProof:
    rs = tuple(reads)
    p = _mint(ClearProof(by=by if type(by) is str else "", at=at if type(at) is str else "",
                         gateway=gateway if type(gateway) is str else "",
                         reads=rs if len(rs) == 2 else (),  # type: ignore[arg-type]
                         runner_lock_free=runner_lock_free, evicted_client_id=evicted_client_id))
    bad = clear_proof_problem(lane, p)
    if bad:
        raise ValueError(bad)
    return p


@dataclass(frozen=True)
class CloseClearProof(ClearProof):
    """Minted proof for the audited clear of a pending_send close record. ``placed_at`` is
    the store's close_placed_at it was built for (None = never placed)."""
    placed_at: str | None = None

    def audit(self) -> dict[str, str]:
        if self.placed_at is None:
            return dict(super().audit(), clear_kind="close_clear_api_proven")
        return dict(super().audit(), clear_kind="close_clear_placed_api_proven", close_placed_at=self.placed_at)


class UnfreezeProof(ClearProof):
    """Minted proof for the U1 unfreeze of a frozen lane (no record)."""

    def audit(self) -> dict[str, str]:
        return dict(super().audit(), clear_kind="u1_unfreeze")


def close_clear_proof_problem(lane: Mapping[str, Any], close: Mapping[str, Any], proof: Any, *,
                              placed_at: str | None) -> str:
    if not isinstance(close, Mapping):
        return "no close record"
    return clear_proof_problem(lane, proof, close, placed_at=placed_at)


def close_clear_proof(lane: Mapping[str, Any], close: Mapping[str, Any], reads: Iterable[ClearRead], *, by: str,
                      at: str, gateway: str, runner_lock_free: bool, evicted_client_id: int | None,
                      placed_at: str | None) -> CloseClearProof:
    rs = tuple(reads)
    p = _mint(CloseClearProof(by=by if type(by) is str else "", at=at if type(at) is str else "",
                              gateway=gateway if type(gateway) is str else "",
                              reads=rs if len(rs) == 2 else (),  # type: ignore[arg-type]
                              runner_lock_free=runner_lock_free, evicted_client_id=evicted_client_id,
                              placed_at=placed_at))
    bad = clear_proof_problem(lane, p, close, placed_at=placed_at)
    if bad:
        raise ValueError(bad)
    return p


def cleared_close_record(lane: Mapping[str, Any], close: Mapping[str, Any], proof: Any, *,
                         placed_at: str | None) -> dict[str, Any]:
    """The audited close clear: re-verifies the proof (mint + raw-row rebuild) against the
    store's close_placed_at and returns the record as "cleared" (ids kept, perm_id None)."""
    bad = clear_proof_problem(lane, proof, close, placed_at=placed_at)
    if bad:
        raise ValueError(bad)
    return dict(close, status="cleared")


# ------------------------------------------------------------------ U1 unfreeze of a frozen lane (no record)
_OPTION_SEC = frozenset({"OPT", "FOP", "BAG"})
HW_VIEW_KEYS = frozenset({"ref", "order_id", "client_id", "long_con_id", "short_con_id"})


def _u1_session(session: Any, after: Any) -> tuple[date | None, datetime | None] | str:
    """S-R4-2: the store's PROVEN probe session (ISO weekday str, or None = unknown) and
    ``after`` = the EARLIEST timestamp recorded in the frozen evidence for the hold (UTC
    ISO, None = none). Returns (day | None, after | None) or an error string; ``after`` is
    enforced whenever known, with or without a session (review H1)."""
    if session is _UNSAID or after is _UNSAID:
        return "the unfreeze must be given session= and after= (None = unknown)"
    if after is not None and _utc(after) is None:
        return "unfreeze 'after' is not a UTC ISO timestamp"
    if session is None:
        return None, _utc(after)
    d = _iso_day(session)
    if d is None:
        return "unfreeze session is not an ISO weekday"
    return d, _utc(after)


def _hw_view(hw_view: Any) -> tuple[str, int | None, int | None, tuple[int, ...]] | None:
    """(ref, order_id, client_id, leg conIds) from the store's .hw view; None if malformed.
    Every key must be present; any value may be None (a partial view from frozen clues)."""
    if hw_view is None:
        return "", None, None, ()
    if not isinstance(hw_view, Mapping) or set(hw_view) != HW_VIEW_KEYS:
        return None
    ref, oid, cid = hw_view["ref"], hw_view["order_id"], hw_view["client_id"]
    legs = tuple(hw_view[k] for k in ("long_con_id", "short_con_id"))
    if not (ref is None or (type(ref) is str and op.is_probe_ref(ref))) \
            or not (oid is None or _pos_int(oid) is not None) or not (cid is None or _client(cid) is not None) \
            or (oid is None) != (cid is None) or not all(x is None or _pos_int(x) is not None for x in legs):
        return None
    return ref or "", oid, cid, tuple(x for x in legs if x is not None)


def unfreeze_read(hw_view: Mapping[str, Any] | None, *, at: str, account: str, fresh_connection: bool,
                  complete: Mapping[str, bool], open_trades: Iterable[Any], completed_trades: Iterable[Any],
                  fills: Iterable[Any], positions: Iterable[Any], underlying_unexplained: Any = _UNSAID) -> ClearRead:
    """One U1 read (all-client, strict, fresh connection): nothing open / completed /
    executed with ANY option-probe orderRef; zero option positions of any kind in
    ``account``; and nothing anywhere for the .hw ref, its orderId under its clientId, or
    its leg conIds. Minted against the raw rows (re-verified at the point of use)."""
    hw_c = json.loads(json.dumps(hw_view)) if isinstance(hw_view, Mapping) else hw_view
    rows: dict[str, Any] = dict(at=at, account=account, fresh_connection=fresh_connection,
                                complete=dict(complete) if isinstance(complete, Mapping) else complete,
                                open_trades=tuple(open_trades), completed_trades=tuple(completed_trades),
                                fills=tuple(fills), positions=tuple(positions),
                                underlying_unexplained=underlying_unexplained)
    return _mint(_unfreeze_read(hw_c, **rows), lambda: _unfreeze_read(hw_c, **rows))


def manual_unfreeze_read(hw_view: Mapping[str, Any] | None, *, at: str, account: str, fresh_connection: bool,
                         complete: Mapping[str, bool], open_trades: Iterable[Any], completed_trades: Iterable[Any],
                         fills: Iterable[Any], positions: Iterable[Any], underlying_unexplained: Any) -> ClearRead:
    """A NECESSARY (never sufficient) read for the owner-attested U1 unfreeze: the U1 read
    plus the underlying STK journal-explained (== 0). When the .hw view does not name the
    underlying, the store passes 0 only if EVERY op.UNDERLYINGS symbol is explained."""
    return unfreeze_read(hw_view, at=at, account=account, fresh_connection=fresh_connection, complete=complete,
                         open_trades=open_trades, completed_trades=completed_trades, fills=fills,
                         positions=positions, underlying_unexplained=underlying_unexplained)


def _unfreeze_read(hw_view: Any, *, at: str, account: str, fresh_connection: bool, complete: Any,
                   open_trades: Iterable[Any], completed_trades: Iterable[Any], fills: Iterable[Any],
                   positions: Iterable[Any], underlying_unexplained: Any = _UNSAID) -> ClearRead:
    problems: list[str] = []
    counts: dict[str, int] = {}
    kind = "unfreeze" if underlying_unexplained is _UNSAID else "unfreeze_manual"
    if kind == "unfreeze_manual":
        uu = underlying_unexplained
        if not isinstance(uu, (int, Decimal)) or isinstance(uu, bool) or uu != 0:
            problems.append("positions: the underlying STK position is not exactly the journal-explained quantity")
    v = _hw_view(hw_view)
    if v is None:
        problems.append(".hw view malformed")
        v = ("", None, None, ())
    ref, oid, cid, legs = v
    if _utc(at) is None:
        problems.append("read 'at' is not a UTC ISO timestamp")
    if fresh_connection is not True:
        problems.append("read not on a fresh connection")
    if not isinstance(complete, Mapping) or set(complete) != set(CLEAR_READ_SOURCES) \
            or any(complete[k] is not True for k in CLEAR_READ_SOURCES):
        problems.append("a proof read failed, was partial or timed out")
    if type(account) is not str or not account:
        problems.append("account unreadable")

    def check(name: str, o_ref: Any, o_oid: Any, o_cid: Any, contract: Any) -> None:
        r = _str(o_ref)
        if r.startswith(op.PROBE_REF_PREFIX):
            problems.append(f"{name}: a row carries an option-probe orderRef")
        if ref and r == ref:
            problems.append(f"{name}: a row carries the .hw ref")
        if oid is not None and o_oid == oid and o_cid == cid:
            problems.append(f"{name}: the .hw orderId under its clientId")
        if legs and _touches(contract, legs) is not False:
            problems.append(f"{name}: a row is on a .hw leg conId (or unreadable)")

    for name, rows in (("open_orders", open_trades), ("completed_orders", completed_trades)):
        n = 0
        try:
            for t in rows:
                n += 1
                o = t.order
                check(name, getattr(o, "orderRef", ""), getattr(o, "orderId", None) if name == "open_orders" else None,
                      getattr(o, "clientId", None), t.contract)
                if name == "open_orders" and _str(getattr(t.contract, "secType", "")) != "STK":
                    # review H2: any working non-STK (or unreadable) order, all clients, any ref
                    problems.append("open_orders: a non-STK order is working (all clients)")
        except Exception:  # noqa: BLE001
            problems.append(f"{name}: unreadable")
        counts[name] = n
    n = 0
    try:
        for f in fills:
            n += 1
            e = f.execution
            check("executions", getattr(e, "orderRef", ""), getattr(e, "orderId", None), getattr(e, "clientId", None),
                  f.contract)
    except Exception:  # noqa: BLE001
        problems.append("executions: unreadable")
    counts["executions"] = n
    n = 0
    try:
        for p in positions:
            n += 1
            acct, c = getattr(p, "account", None), p.contract
            sec, con = getattr(c, "secType", None), getattr(c, "conId", None)
            if type(acct) is not str or not acct or type(sec) is not str or type(con) is not int:
                problems.append("positions: a row is unreadable")
                continue
            if acct != account:
                continue
            q = _qty(getattr(p, "position", None))
            if q is None:
                problems.append("positions: a position quantity is unreadable")
            elif (sec in _OPTION_SEC or con in legs) and q != 0:
                problems.append("positions: an option (or .hw leg) position is not exactly zero")
    except Exception:  # noqa: BLE001
        problems.append("positions: unreadable")
    counts["positions"] = n
    digest = hashlib.sha256(json.dumps({"kind": kind, "at": at, "account": account, "ref": ref,
                                        "order_id": oid, "client_id": cid, "legs": list(legs), "counts": counts,
                                        "problems": problems}, sort_keys=True).encode()).hexdigest()
    return ClearRead(at=at if isinstance(at, str) else "", digest=digest, problem="; ".join(problems), ref=ref,
                     order_id=oid, client_id=cid, kind=kind)


def unfreeze_proof_problem(hw_view: Mapping[str, Any] | None, proof: Any, *, session: Any = _UNSAID,
                           after: Any = _UNSAID) -> str:
    """API-only U1 (S-R4-2): needs the store's PROVEN probe session; both reads on that NY
    day and read 1 >= ``after``. Unknown or later session: only manual_unfreeze_proof."""
    if type(proof) is ManualUnfreezeProof:
        return manual_unfreeze_problem(hw_view, proof, session=session, after=after)
    if type(proof) is not UnfreezeProof or not _minted(proof):
        return "the unfreeze needs an UnfreezeProof from unfreeze_proof"
    v = _hw_view(hw_view)
    if v is None:
        return ".hw view malformed"
    bad = _proof_common(proof, "unfreeze", v[:3])
    if bad:
        return bad
    if v[2] is not None and proof.evicted_client_id != v[2]:
        return "Way 2: the tool must first connect on the .hw clientId (evicting any lingering socket)"
    sess = _u1_session(session, after)
    if isinstance(sess, str):
        return sess
    later = "a later or unknown session needs the owner-attested manual unfreeze"
    if sess[0] is None:
        return later
    t1, t2 = _utc(proof.reads[0].at), _utc(proof.reads[1].at)
    if not (t1.astimezone(_NY).date() == t2.astimezone(_NY).date() == sess[0]):  # type: ignore[union-attr]
        return later
    if sess[1] is not None and t1 < sess[1]:                                    # type: ignore[operator]
        return "both proof reads must be taken after the recorded timestamp"
    return ""


def unfreeze_proof(hw_view: Mapping[str, Any] | None, reads: Iterable[ClearRead], *, by: str, at: str,
                   gateway: str, runner_lock_free: bool, evicted_client_id: int | None,
                   session: str | None, after: str | None) -> UnfreezeProof:
    rs = tuple(reads)
    p = _mint(UnfreezeProof(by=by if type(by) is str else "", at=at if type(at) is str else "",
                            gateway=gateway if type(gateway) is str else "",
                            reads=rs if len(rs) == 2 else (),  # type: ignore[arg-type]
                            runner_lock_free=runner_lock_free, evicted_client_id=evicted_client_id))
    bad = unfreeze_proof_problem(hw_view, p, session=session, after=after)
    if bad:
        raise ValueError(bad)
    return p


# ------------------------------------------------------------------ S-R4-2: owner-attested manual U1 unfreeze
@dataclass(frozen=True)
class ManualUnfreezeProof(UnfreezeProof):
    """The owner checked the broker statement / confirmations for the probe session
    himself (unknown or later session). finding 'trade' -> manual_reconcile (M9a kept);
    'no_trade' -> M9a lifts, locked = 1 (store)."""
    attestation: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    session: str | None = None      # the store's proven session it was built for (None = unknown)
    after: str | None = None        # the earliest frozen-evidence timestamp it was built for

    def audit(self) -> dict[str, str]:
        bound = "session" if self.session is not None else (
            "after_lower_bound" if self.after is not None else "session_unknown_no_lower_bound")
        out = dict(super().audit(), clear_kind="u1_manual_attested", u1_bound=bound,
                   u1_session=str(self.session), u1_after=str(self.after))
        out.update({f"attest_{k}": str(v) for k, v in self.attestation.items()})
        return out

    @property
    def finding(self) -> str:
        return str(self.attestation.get("finding", ""))


def manual_unfreeze_problem(hw_view: Mapping[str, Any] | None, proof: Any, *, session: Any = _UNSAID,
                            after: Any = _UNSAID) -> str:
    if type(proof) is not ManualUnfreezeProof or not _minted(proof):
        return "the manual unfreeze needs a ManualUnfreezeProof from manual_unfreeze_proof"
    v = _hw_view(hw_view)
    if v is None:
        return ".hw view malformed"
    bad = _proof_common(proof, "unfreeze_manual", v[:3])
    if bad:
        return bad
    if v[2] is not None and proof.evicted_client_id != v[2]:
        return "Way 2: the tool must first connect on the .hw clientId (evicting any lingering socket)"
    a = proof.attestation
    if not isinstance(a, Mapping) or set(a) != ATTESTATION_KEYS or not all(type(x) is str for x in a.values()):
        return f"the attestation needs exactly {sorted(ATTESTATION_KEYS)}"
    if not a["owner"].strip() or a["finding"] not in ATTESTED_FINDINGS:
        return "the attestation needs the owner and a finding of 'no_trade' or 'trade'"
    stmt = _iso_day(a["statement_date"])
    att = _utc(a["attested_at"])
    if stmt is None:
        return "the attested statement date must be an ISO weekday"
    if att is None or att > (_utc(proof.at) or att):
        return "the attestation time must be UTC ISO and not after the unfreeze"
    sess = _u1_session(session, after)
    if isinstance(sess, str):
        return sess
    if proof.session != session or proof.after != after:
        return "the manual unfreeze proof was built for a different session / after"
    t1, t2 = _utc(proof.reads[0].at), _utc(proof.reads[1].at)
    d1, d2 = t1.astimezone(_NY).date(), t2.astimezone(_NY).date()  # type: ignore[union-attr]
    if d1 != d2:
        return "the manual unfreeze's reads must both be on one NY day"
    if not d1 > stmt:
        # review H1: a daily statement is complete only on a LATER NY day (same day = API U1)
        return "the reads must be on a NY day strictly after the attested statement date"
    day, low = sess
    if low is not None and t1 < low:                                         # type: ignore[operator]
        return "both proof reads must be taken after the recorded timestamp"
    if day is not None:
        if stmt != day:
            return "the attested statement date must be the proven probe session"
    elif low is not None and stmt < low.astimezone(_NY).date():
        # lead 14:50 UTC: a statement dated before the hold existed cannot show the trade
        return "the attested statement date is earlier than the frozen evidence's first timestamp"
    return ""


def manual_unfreeze_proof(hw_view: Mapping[str, Any] | None, reads: Iterable[ClearRead], *, by: str, at: str,
                          gateway: str, runner_lock_free: bool, evicted_client_id: int | None,
                          attestation: Mapping[str, str], session: str | None,
                          after: str | None) -> ManualUnfreezeProof:
    rs = tuple(reads)
    raw = dict(attestation) if isinstance(attestation, Mapping) else {}
    kw: dict[str, Any] = dict(by=by if type(by) is str else "", at=at if type(at) is str else "",
                              gateway=gateway if type(gateway) is str else "",
                              reads=rs if len(rs) == 2 else (),
                              runner_lock_free=runner_lock_free, evicted_client_id=evicted_client_id)

    kw.update(session=session, after=after)

    def rebuild() -> ManualUnfreezeProof:
        return ManualUnfreezeProof(**kw, attestation=MappingProxyType(dict(raw)))
    p = _mint(ManualUnfreezeProof(**kw, attestation=MappingProxyType(dict(raw))), rebuild)
    bad = manual_unfreeze_problem(hw_view, p, session=session, after=after)
    if bad:
        raise ValueError(bad)
    return p


# ------------------------------------------------------------------ X3a amended: owner-attested manual clear
ATTESTATION_KEYS = frozenset({"owner", "attested_at", "statement_date", "finding"})
ATTESTED_FINDINGS = frozenset({"no_trade", "trade"})


def manual_clear_read(lane: Mapping[str, Any], *, at: str, account: str, fresh_connection: bool,
                      complete: Mapping[str, bool], open_trades: Iterable[Any], completed_trades: Iterable[Any],
                      fills: Iterable[Any], positions: Iterable[Any], underlying_unexplained: Any) -> ClearRead:
    """A NECESSARY (never sufficient) read for the owner-attested later-session clear:
    zero option positions account-wide, the underlying STK journal-explained, no option
    order working all-client, and nothing for our ref / ids / leg conIds."""
    lane_c = json.loads(json.dumps(lane, default=str))
    rows: dict[str, Any] = dict(at=at, account=account, fresh_connection=fresh_connection,
                                complete=dict(complete) if isinstance(complete, Mapping) else complete,
                                open_trades=tuple(open_trades), completed_trades=tuple(completed_trades),
                                fills=tuple(fills), positions=tuple(positions),
                                underlying_unexplained=underlying_unexplained)
    return _mint(_clear_read(lane_c, close="manual", **rows), lambda: _clear_read(lane_c, close="manual", **rows))


@dataclass(frozen=True)
class ManualClearProof(ClearProof):
    """The owner checked the broker activity statement / trade confirmations for the
    record's session himself; the tool records it and the two necessary reads."""
    attestation: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def audit(self) -> dict[str, str]:
        out = super().audit()
        out.update(clear_kind="manual_attested", **{f"attest_{k}": str(v) for k, v in self.attestation.items()})
        return out

    @property
    def finding(self) -> str:
        return str(self.attestation.get("finding", ""))


def manual_clear_problem(lane: Mapping[str, Any], proof: Any) -> str:
    if type(proof) is not ManualClearProof or not _minted(proof):
        return "the manual clear needs a ManualClearProof from manual_clear_proof"
    r = lane.get("record") or {}
    want = (_str(r.get("ref")), _pos_int(lane.get("order_id")), _client(lane.get("client_id")))
    bad = _proof_common(proof, "manual", want)
    if bad:
        return bad
    if want[2] is None or proof.evicted_client_id != want[2]:
        return "Way 2: the tool must first connect on the lane's clientId (evicting any lingering socket)"
    a = proof.attestation
    if not isinstance(a, Mapping) or set(a) != ATTESTATION_KEYS or not all(type(v) is str for v in a.values()):
        return f"the attestation needs exactly {sorted(ATTESTATION_KEYS)}"
    if not a["owner"].strip() or a["finding"] not in ATTESTED_FINDINGS:
        return "the attestation needs the owner and a finding of 'no_trade' or 'trade'"
    if a["statement_date"] != r.get("session"):
        return "the attested statement date must be the record's session"
    att = _utc(a["attested_at"])
    if att is None or att > (_utc(proof.at) or att):
        return "the attestation time must be UTC ISO and not after the clear"
    return _session_problem(r, proof, session=r.get("session"), same=False)


def manual_clear_proof(lane: Mapping[str, Any], reads: Iterable[ClearRead], *, by: str, at: str, gateway: str,
                       runner_lock_free: bool, evicted_client_id: int | None,
                       attestation: Mapping[str, str]) -> ManualClearProof:
    rs = tuple(reads)
    # R4-1: an immutable private copy; the snapshot is by content and a rebuild from the
    # attestation as given at mint time must match (an in-place flip refuses)
    raw = dict(attestation) if isinstance(attestation, Mapping) else {}
    att: Mapping[str, str] = MappingProxyType(dict(raw))
    kw: dict[str, Any] = dict(by=by if type(by) is str else "", at=at if type(at) is str else "",
                              gateway=gateway if type(gateway) is str else "",
                              reads=rs if len(rs) == 2 else (),
                              runner_lock_free=runner_lock_free, evicted_client_id=evicted_client_id)

    def rebuild() -> ManualClearProof:
        return ManualClearProof(**kw, attestation=MappingProxyType(dict(raw)))
    p = _mint(ManualClearProof(by=by if type(by) is str else "", at=at if type(at) is str else "",
                               gateway=gateway if type(gateway) is str else "",
                               reads=rs if len(rs) == 2 else (),  # type: ignore[arg-type]
                               runner_lock_free=runner_lock_free, evicted_client_id=evicted_client_id,
                               attestation=att), rebuild)
    bad = manual_clear_problem(lane, p)
    if bad:
        raise ValueError(bad)
    return p
