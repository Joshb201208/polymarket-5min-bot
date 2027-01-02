"""Stage 2 fast path: the native single-stop bracket for stock entries (pure, no I/O).

Lead ruling (28 Dec 2026, after Risk's HOLD on d940dcef), replacing the three-leg D1:
BUY LMT DAY parent (RTH, AON, transmit False) plus EXACTLY ONE child, a SELL STP GTC stop
for the parent's quantity (parentId = parent, transmit True). No profit-taker and no OCA
group: one SELL per symbol, so a two-SELL race cannot exist. The only bot-initiated exit is
a price-only RAISE of that same stop (same order id and quantity, still below the market by
the envelope's exit margin). Launch quantity is one share per parent (Risk addendum).
IBKR sources:
- transmit chain and parentId: https://interactivebrokers.github.io/tws-api/bracket_order.html
- a modify is placeOrder with the same order id (price, or the child's quantity):
  https://www.interactivebrokers.com/campus/ibkr-quant-news/bracket-orders-through-the-tws-api-keeping-the-stop-and-the-target-in-step-with-the-position/
- partial fills of a bracket parent (handling is a TWS preset, so nothing is assumed):
  https://www.interactivebrokers.com/support/faq/content/partial-fill-bracket-order-handled-75318290
"""

from __future__ import annotations

import enum
import hashlib
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterable, Mapping

D = Decimal
WORKING = frozenset({"PreSubmitted", "Submitted"})
TERMINAL = frozenset({"Filled", "Cancelled", "ApiCancelled"})
TP_SUFFIX, STOP_SUFFIX = "-tp", "-sl"


class Protection(str, enum.Enum):
    PENDING = "pending"            # parent working, nothing filled, the stop child held at IBKR
    PROTECTED = "protected"        # every owned share is covered by the one working native stop child
    UNPROTECTED = "unprotected"    # owned shares without a provably working native stop child
    UNKNOWN = "unknown"            # a leg is missing, unreadable or does not match
    CLOSED = "closed"              # nothing owned and nothing working


@dataclass(frozen=True)
class BracketGroup:
    ref: str
    symbol: str
    con_id: int
    qty: Decimal
    parent_id: int
    tp_id: int
    stop_id: int
    stop_price: Decimal
    tp_price: Decimal
    closed: bool = False
    oca_seen: str = ""          # the stop's first-seen OCA echo digest (oca_digest), "" = not yet seen
    stop_transmit: bool | None = None   # the durable send record of the stop frame's transmit flag
    stop_perm: int = 0          # the stop's permId as the orders DB holds it (0 = not recorded)
    parent_perm: int = 0        # the parent's durable permId (the group row, else its received fill; 0 = none)

    @classmethod
    def from_row(cls, g: dict[str, Any]) -> "BracketGroup":
        """From an orders_store.bracket_groups() row."""
        return cls(ref=g["ref"], symbol=g["symbol"], con_id=int(g["con_id"]), qty=D(str(g["qty"])),
                   parent_id=int(g["parent_id"]), tp_id=int(g["tp_id"]), stop_id=int(g["stop_id"]),
                   stop_price=D(str(g["stop_price"])), tp_price=D(str(g["tp_price"])),
                   closed=g.get("closed_at") is not None, oca_seen=str(g.get("oca_seen") or ""),
                   stop_transmit=g.get("stop_transmit"), stop_perm=_int0(g.get("stop_perm")),
                   parent_perm=_int0(g.get("parent_perm")) or _int0(
                       (g.get("parent_fill") if isinstance(g.get("parent_fill"), dict) else {}).get("perm")))


def _int0(v: Any) -> int:
    return v if type(v) is int and v > 0 else 0


def leg_refs(ref: str) -> tuple[str, str, str]:
    """(parent, profit-taker, stop) refs. The launch bracket has no profit-taker: its ref is
    never sent, so the store's tp_id stays 0."""
    return ref, ref + TP_SUFFIX, ref + STOP_SUFFIX


def legs(*, ref: str, qty: int, limit: Decimal, stop_price: Decimal, account: str,
         aon: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    """Order fields of the two legs (parentId is set by the caller once the parent's id is
    allocated). Regular hours only (outsideRth False): stocks STP rests in RTH only. No
    ocaGroup / ocaType is set."""
    if not (isinstance(qty, int) and not isinstance(qty, bool) and qty > 0):
        raise ValueError("a bracket needs a positive whole share quantity")
    limit, stop_price = D(str(limit)), D(str(stop_price))
    if not (D(0) < stop_price < limit):
        raise ValueError(f"bracket prices must satisfy 0 < stop {stop_price} < limit {limit}")
    p, _t, s = leg_refs(ref)
    base = {"totalQuantity": qty, "account": account, "outsideRth": False}
    parent = {**base, "action": "BUY", "orderType": "LMT", "lmtPrice": float(limit), "tif": "DAY",
              "orderRef": p, "transmit": False, "allOrNone": bool(aon)}
    stop = {**base, "action": "SELL", "orderType": "STP", "auxPrice": float(stop_price), "tif": "GTC",
            "orderRef": s, "transmit": True}
    return parent, stop


def _status(t: Any) -> str:
    return str(getattr(getattr(t, "orderStatus", None), "status", "") or "")


def _num(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        d = D(str(v))
    except Exception:  # noqa: BLE001
        return None
    return d if d.is_finite() else None


class Ambiguous(Exception):
    """Two records in one read claim the same leg id for this client: never merged."""


def find_leg(trades: Iterable[Any], order_id: int, client_id: int | None) -> Any | None:
    """The read's record of our leg ``order_id`` (None: absent). Order ids are per client
    (a manual order may carry 0), so this client's record is preferred; another client's
    record with the same id is returned only when ours is absent (identity then fails).
    Two of ours with the id raise Ambiguous."""
    if not order_id:
        return None
    hits: list[Any] = []
    for t in trades:
        if int(getattr(getattr(t, "order", None), "orderId", 0) or 0) == order_id and not any(t is x for x in hits):
            hits.append(t)
    ours = [t for t in hits if getattr(t.order, "clientId", None) == client_id]
    if len(ours) > 1:
        raise Ambiguous(f"order id {order_id}")
    return ours[0] if ours else (hits[0] if hits else None)


def oca_digest(oca_type: Any, oca_group: Any) -> str:
    """An opaque digest of the stop's OCA echo (never the raw, possibly account-bearing
    group string): "oca:none" for no group and type 0, else "oca:" + 16 hex."""
    g = str(oca_group or "")
    try:
        t = int(oca_type or 0)
    except (TypeError, ValueError):
        t = -1
    if not g and t == 0:
        return "oca:none"
    return "oca:" + hashlib.sha256(f"{t}|{g}".encode()).hexdigest()[:16]


def _con(t: Any) -> int:
    try:
        return int(getattr(getattr(t, "contract", None), "conId", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _identity(name: str, t: Any, ref: str, group: "BracketGroup", account: str, client_id: int) -> str | None:
    """Why the leg is not exactly ours (None: it is): account, client id, conId, orderRef."""
    o = t.order
    if str(getattr(o, "account", "") or "") != account:
        return f"the {name} is on another account"
    cid = getattr(o, "clientId", None)
    if type(cid) is not int or cid != client_id:
        return f"the {name} is from another client id"
    if _con(t) != group.con_id:
        return f"the {name} is on another contract"
    if str(getattr(o, "orderRef", "") or "") != ref:
        return f"the {name}'s orderRef does not match"
    return None


def protection(group: BracketGroup, trades: Iterable[Any], own_qty: Any, *, account: str | None = None,
               client_id: int | None = None, require_oca_echo: bool = True,
               open_intent: bool = False,
               parent_proof: str | None = "the parent's fill provenance was not checked",
               fresh_open: Iterable[Any] | None = None, cached: Iterable[Any] = (),
               wire: Iterable[Mapping[str, Any]] | None = None,
               status_rx: Mapping[tuple[int, int], Mapping[str, Any]] | None = None,
               detached_proof: str | None = "the detached-parent proof was not checked"
               ) -> tuple[Protection, str]:
    """protection_mode without the link mode (the unchanged contract of every caller)."""
    got = protection_mode(group, trades, own_qty, account=account, client_id=client_id,
                          require_oca_echo=require_oca_echo, open_intent=open_intent, parent_proof=parent_proof,
                          fresh_open=fresh_open, cached=cached, wire=wire, status_rx=status_rx,
                          detached_proof=detached_proof)
    return got[0], got[1]


def protection_mode(group: BracketGroup, trades: Iterable[Any], own_qty: Any, *, account: str | None = None,
                    client_id: int | None = None, require_oca_echo: bool = True,
                    open_intent: bool = False,
                    parent_proof: str | None = "the parent's fill provenance was not checked",
                    fresh_open: Iterable[Any] | None = None, cached: Iterable[Any] = (),
                    wire: Iterable[Mapping[str, Any]] | None = None,
                    status_rx: Mapping[tuple[int, int], Mapping[str, Any]] | None = None,
                    detached_proof: str | None = "the detached-parent proof was not checked"
                    ) -> tuple[Protection, str, LinkMode | None]:
    """(Protection, reason, link mode): Risk R7 on d57e38f, the mode as data (LINKED or
    DETACHED on PROTECTED / PENDING with a stop in the read, else None); never parsed
    from the reason text."""
    out: dict[str, Any] = {}
    p, why = _protection(group, trades, own_qty, account=account, client_id=client_id,
                         require_oca_echo=require_oca_echo, open_intent=open_intent, parent_proof=parent_proof,
                         fresh_open=fresh_open, cached=cached, wire=wire, status_rx=status_rx,
                         detached_proof=detached_proof, _out=out)
    return p, why, (out.get("mode") if p in (Protection.PROTECTED, Protection.PENDING) else None)


def _protection(group: BracketGroup, trades: Iterable[Any], own_qty: Any, *, account: str | None = None,
                client_id: int | None = None, require_oca_echo: bool = True,
                open_intent: bool = False,
                parent_proof: str | None = "the parent's fill provenance was not checked",
                fresh_open: Iterable[Any] | None = None, cached: Iterable[Any] = (),
                wire: Iterable[Mapping[str, Any]] | None = None,
                status_rx: Mapping[tuple[int, int], Mapping[str, Any]] | None = None,
                detached_proof: str | None = "the detached-parent proof was not checked",
                _out: dict[str, Any] | None = None) -> tuple[Protection, str]:
    """The group's protection from one fresh broker read (all-client open + completed
    trades) and the broker position of the contract. Unknown is never safe.

    PROTECTED (Risk, 28 Dec 2026) only when ALL hold: both legs exactly ours (account,
    client id, conId, orderRef, order id; the stop's parentId is the parent); the stop is a
    SELL STP GTC in a working state; its EXPLICIT remaining quantity (no total-size fallback)
    equals the broker position exactly (greater and smaller both fail); and no other SELL on
    the contract is working, from any client. A DAY stop fails on every read. Anything else
    with shares owned is UNPROTECTED or UNKNOWN (latch and alert; the stop is never
    cancelled). CLOSED only when flat, no leg of any kind is working and no intent of the
    group is unresolved (``open_intent``). A parent missing from the read (an earlier
    session) is read as filled only when the position is exactly the group qty and the stop
    is present and working for exactly that qty. ``require_oca_echo`` is kept for the
    callers' signature; the launch bracket has no OCA group.

    ``fresh_open`` (Risk stop-ship (c) on 4b76a4b): this read's fresh all-client open-order
    snapshot. When given, a stop in a non-terminal state counts (for PROTECTED and PENDING)
    only if that exact order (this client id and order id, no conflicting permId) is in
    the snapshot, is the very record read, and no cached copy of it reports another
    status; else UNKNOWN (hold + page, never a replacement). Terminal rows from the cache
    stay usable. None = no such check (direct callers without a broker read).

    ``wire`` / ``status_rx`` (Risk stop-ship (c), second part): with ``fresh_open`` given,
    the stop must ALSO be proven by the raw openOrder rows delivered during this read's
    own request (immutable copies taken before ib_async folds them onto a cached Trade;
    every row for the order kept, any conflict = UNKNOWN), whose identity and protective
    fields equal the record read and whose wire status is working, AND by the latest raw
    orderStatus actually received for that order on this connection (same permId and
    parent, same status, the record's remaining and whyHeld). A repeat open row without a
    new orderStatus is fine when an earlier one of this connection agrees. Missing (None)
    or disagreeing = UNKNOWN; never a replacement.

    Detached parent (lead and Risk, 31 Dec 2026): IBKR may set a working child's parent
    link to 0 once its parent has filled (observed on an overnight roll). The stop then
    counts only as a distinct, positive proof: with ``fresh_open`` and ``wire`` given, the
    SDK record, EVERY raw open-order row and the latest received orderStatus (each actually
    delivered on this generation) all carry an SDK-normalized zero parent: type exactly int
    and 0 (a missing key, bool or other type is not zero). ib_async 2.1.0 decodes an empty
    wire field as 0 too, so the zero proves nothing alone (Risk, 31 Dec). The stop is
    working, the parent is absent from the read or fully, terminally Filled, the durable
    stop permId (``group.stop_perm``) is the record's, every row's and the status's, and
    ``detached_proof`` (the caller's durable proof: the reconciled parent fill cohort, the
    perm's provenance, whole-account coverage) is None. Any mix of zero and non-zero, or a
    gap, is UNKNOWN: never a fallback to the linked rule. Every other check is unchanged."""
    del require_oca_echo
    if group.closed:
        return Protection.CLOSED, "closed"
    if not account or client_id is None:
        return Protection.UNKNOWN, "the account or client id to check against is not given"
    own = _num(own_qty)
    if own is None or own < 0:
        return Protection.UNKNOWN, "the position is unknown or short"
    if own > group.qty:
        return Protection.UNKNOWN, f"the position {own} is above the bracket's {group.qty} (not ours alone)"
    trades = list(trades)
    try:
        parent = find_leg(trades, group.parent_id, client_id)
        stop = find_leg(trades, group.stop_id, client_id)
    except Ambiguous as e:
        return Protection.UNKNOWN, f"the read holds two records for one leg ({e}): never merged"
    pref, _t, sref = leg_refs(group.ref)
    for name, t, ref in (("parent", parent, pref), ("stop", stop, sref)):
        if t is not None and (why := _identity(name, t, ref, group, account, client_id)):
            return Protection.UNKNOWN, why
    if parent is not None and (getattr(parent.order, "action", "") != "BUY"):
        return Protection.UNKNOWN, "the parent is not a BUY"
    # a stop whose SDK parent link is 0 is checked against a 0 orderStatus link here, and
    # then as a detached stop (below); any other mismatch stays the linked rule's UNKNOWN
    unlinked = stop is not None and int(getattr(stop.order, "parentId", 0) or 0) != group.parent_id
    zero = stop is not None and type(getattr(stop.order, "parentId", None)) is int and stop.order.parentId == 0
    if fresh_open is not None and stop is not None and _status(stop) not in TERMINAL:
        if why := _fresh_stop(stop, group.stop_id, client_id, list(fresh_open), list(cached)):
            return Protection.UNKNOWN, why
        # only a stop read as working needs the wire proof: every PROTECTED / PENDING path
        # requires a working stop; a non-working one already ends UNPROTECTED or UNKNOWN
        if _status(stop) in WORKING and (why := _wire_stop(stop, group, client_id, wire, status_rx,
                                                            parent=0 if unlinked and zero else group.parent_id)):
            return Protection.UNKNOWN, why
    if stop is not None and not unlinked and group.parent_perm:
        # Risk ruling 5 on d57e38f: on a linked read a nonzero parent permId that is not the
        # durable parent's is a contradiction, not missing evidence
        pps = [getattr(stop.order, "parentPermId", 0),
               *(r.get("parent_perm") for r in (_wire_rows(stop, group, client_id, wire) if wire is not None else ()))]
        if any(type(v) is int and v and v != group.parent_perm for v in pps):
            return Protection.UNKNOWN, "the stop's parent permanent id conflicts with the durable parent's"
    detached = False
    if unlinked:
        if (why := _detached(stop, group, client_id, fresh_open, wire, status_rx, detached_proof, own)) is not None:
            return Protection.UNKNOWN, why
        detached = True
    if stop is not None and _out is not None:
        _out["mode"] = LinkMode.DETACHED if detached else LinkMode.LINKED
    if stop is not None:
        o = stop.order
        if getattr(o, "action", "") != "SELL" or getattr(o, "orderType", "") != "STP":
            return Protection.UNKNOWN, "the stop child is not a SELL STP"
    legs_ = [t for t in (parent, stop) if t is not None]
    others = [t for t in trades if not any(t is x for x in legs_)
              and getattr(t.order, "action", "") == "SELL" and _status(t) not in TERMINAL
              and _con(t) in (group.con_id, 0)]          # an unattributed SELL counts as competing
    raw_stop = (_wire_rows(stop, group, client_id, wire)
                if stop is not None and fresh_open is not None and wire is not None else [])
    # a terminal stop the open read no longer serves has no raw echo: the SDK copy is not
    # one (it never carries the broker's OCA), and an ended order shares no live OCA group
    if stop is not None and not (_status(stop) in TERMINAL and not raw_stop):
        # Risk 78a2c069 (5): a broker-assigned OCA echo is inert only while it is unchanged
        # and no other unresolved order of any client shares the group
        # 30 Dec: the echo is read from this read's raw wire row when there is one; ib_async
        # never folds ocaGroup / ocaType onto a Trade it already holds (wrapper.openOrder)
        oca_type, name = stop_oca(stop, group, client_id, wire if fresh_open is not None else None)
        dig = oca_digest(oca_type, name)
        if group.oca_seen and dig != group.oca_seen:
            return Protection.UNKNOWN, "the stop's OCA echo changed since it was first seen"
        if name and account and account in name:          # Security dca98859 (c): never an account-bearing echo
            return Protection.UNKNOWN, "the stop's OCA echo carries the account"
        if name and any(not any(t is x for x in legs_) and str(getattr(t.order, "ocaGroup", "") or "") == name
                        and _status(t) not in TERMINAL for t in trades):
            return Protection.UNKNOWN, "another unresolved order shares the stop's OCA group"
        # Risk on 259f76c (2): the SDK omits a peer's broker OCA just as it omits the stop's,
        # so peers are also tested on this read's raw rows
        if name and fresh_open is not None and _raw_oca_peer(wire, name, legs_, group, client_id):
            return Protection.UNKNOWN, "another unresolved order shares the stop's OCA group (raw open-order row)"
    if others:
        return (Protection.UNPROTECTED if own > 0 else Protection.UNKNOWN,
                f"another SELL order is working on {group.symbol} ({len(others)})")
    working = [n for n, t in (("parent", parent), ("stop", stop)) if t is not None and _status(t) not in TERMINAL]
    if detached and (own == 0 or (parent is not None and (_status(parent) != "Filled"
                                                          or _filled(parent) != group.qty))):
        return Protection.UNKNOWN, "the stop is detached (parent link 0) but the parent is not absent or fully Filled"
    if own == 0:
        if not working and not open_intent:
            return Protection.CLOSED, "nothing owned, no leg working, no open intent"
        if (parent is not None and stop is not None and _status(parent) in WORKING
                and not _filled(parent)
                and _status(stop) in WORKING and _num(getattr(stop.orderStatus, "remaining", None)) == group.qty):
            return Protection.PENDING, "parent working, nothing filled"
        return Protection.UNKNOWN, (f"nothing owned but {', '.join(working)} still working" if working
                                    else "nothing owned but an intent of the group is unresolved")
    if parent is None:
        if not (stop is not None and own == group.qty and _status(stop) in WORKING
                and _num(getattr(stop.order, "totalQuantity", None)) == group.qty):
            return Protection.UNKNOWN, "the parent is not in the read and the stop does not prove it filled"
    elif own > _filled(parent):
        return Protection.UNKNOWN, "more is owned than the parent filled"
    elif _status(parent) != "Filled" or _filled(parent) != group.qty:
        # Risk addendum 78a2c069 (3): the exact full terminal parent fill, in this read
        return Protection.UNKNOWN, "the parent's full terminal fill is not in this read"
    if open_intent:
        return Protection.UNKNOWN, "an intent of the group is unresolved (activation not settled)"
    if parent is not None and parent_proof is not None:
        # Risk (28 Dec): a parent in the read is terminal only by a Filled orderStatus actually
        # received on this connection with an explicit empty whyHeld, or the reconnect
        # equivalent (durable received-fill record + fresh completed row + executions); the
        # caller proves it (client._parent_proof). The SDK's default fields prove nothing.
        return Protection.UNKNOWN, parent_proof
    if stop is None:
        return Protection.UNPROTECTED, "no stop child in the broker read"
    if _status(stop) not in WORKING:
        return Protection.UNPROTECTED, f"the stop child is {_status(stop) or 'unknown'}"
    if (why := _stop_hold(stop)) is not None:
        return Protection.UNKNOWN, why
    perm = _num(getattr(stop.order, "permId", 0) or getattr(stop.orderStatus, "permId", 0))
    if perm is None or perm <= 0:
        return Protection.UNKNOWN, "the stop has no permId yet"
    if group.stop_transmit is not True or getattr(stop.order, "transmit", None) is not True:
        # the SDK's default echo is not evidence: the durable send record must say so too
        return Protection.UNKNOWN, "the stop's transmit is not proved by the send record"
    if any(not any(t is x for x in legs_) and getattr(t.order, "action", "") == "BUY" and _status(t) not in TERMINAL
           and _con(t) in (group.con_id, 0) for t in trades):
        return Protection.UNKNOWN, "another BUY is open on the contract"
    if str(getattr(stop.order, "tif", "") or "") != "GTC":
        return Protection.UNPROTECTED, "the stop child is not GTC"
    rem = _num(getattr(stop.orderStatus, "remaining", None))
    if rem is None or not rem.is_finite() or rem >= D("1e300"):
        return Protection.UNPROTECTED, "the stop's remaining quantity is unknown"
    if rem != own:
        return Protection.UNPROTECTED, f"the stop has {rem} remaining for {own} owned"
    if detached:
        return Protection.PROTECTED, ("one working GTC stop for exactly the position (detached parent: bound by "
                                      "the stop's permanent id), no other SELL")
    return Protection.PROTECTED, "one working GTC stop for exactly the position, no other SELL"


class LinkMode(str, enum.Enum):
    """How a protecting stop is bound to the group (structural, never read from text)."""
    LINKED = "linked"
    DETACHED = "detached"


def link_mode(stop: Any, group: BracketGroup, client_id: int, wire: Iterable[Mapping[str, Any]] | None,
              status_rx: Mapping[tuple[int, int], Mapping[str, Any]] | None, *, parent_perm: int = 0
              ) -> LinkMode | None:
    """The stop's link on ONE read: LINKED only when the SDK record, every raw open-order
    row of the read and the received orderStatus all carry the durable parent id (type
    int) and no conflicting nonzero parent permId (Risk ruling 5); DETACHED only when all
    of them carry an SDK-normalized int zero; anything else (missing, mixed, wrong type) None."""
    if wire is None or not group.parent_id:
        return None
    rows = _wire_rows(stop, group, client_id, wire)
    rx = (status_rx or {}).get((client_id, group.stop_id))
    seen = [getattr(stop.order, "parentId", None), *(r.get("parent_id") for r in rows),
            None if rx is None else rx.get("parent_id")]
    if not rows or rx is None or any(type(v) is not int for v in seen):
        return None
    pp = [getattr(stop.order, "parentPermId", 0), *(r.get("parent_perm") for r in rows)]
    if all(v == group.parent_id for v in seen):
        if parent_perm and any(type(v) is int and v and v != parent_perm for v in pp):
            return None
        return LinkMode.LINKED
    if all(v == 0 for v in seen):
        return LinkMode.DETACHED
    return None


def _detached(stop: Any, group: BracketGroup, client_id: int, fresh_open: Iterable[Any] | None,
              wire: Iterable[Mapping[str, Any]] | None, status_rx: Mapping[tuple[int, int], Mapping[str, Any]] | None,
              proof: str | None, own: Any = None) -> str | None:
    """Why a stop whose parent link is not the durable parent is not a proven detached stop
    (None: it is). Fixed texts only. Risk R5 on d57e38f: exactly the group's full stop
    (total and remaining quantity == group qty == the owned position, the durable stop
    price) on the SDK record, every raw row and the received status; never a smaller
    position or a resized stop. Plan item 7: the SDK order and status permIds are each
    the durable one (no fallback from one to the other)."""
    if fresh_open is None or wire is None or not group.parent_id or _status(stop) not in WORKING:
        return "the stop is not linked to the parent (parentId)"
    rows = _wire_rows(stop, group, client_id, wire)
    rx = (status_rx or {}).get((client_id, group.stop_id))
    seen = [getattr(stop.order, "parentId", None), *(r.get("parent_id") for r in rows),
            None if rx is None else rx.get("parent_id")]
    if not rows or rx is None or any(type(v) is not int for v in seen):
        return "the stop's parent link is not an SDK-normalized zero on every observation (detached parent unproven)"
    if any(v != 0 for v in seen):
        return "the stop's parent link observations conflict (detached parent unproven)"
    p = group.stop_perm
    sdk = (getattr(stop.order, "permId", None), getattr(stop.orderStatus, "permId", None))
    if (not p or any(type(v) is not int or v != p for v in sdk) or any(r.get("perm") != p for r in rows)
            or type(rx.get("perm")) is not int or rx.get("perm") != p):
        return "the stop's permanent id is not the durable stop record's (detached parent)"
    q, px = group.qty, _num(group.stop_price)
    if (_num(own) != q or _num(getattr(stop.order, "totalQuantity", None)) != q
            or _num(getattr(stop.orderStatus, "remaining", None)) != q or _num(rx.get("remaining")) != q
            or _num(getattr(stop.order, "auxPrice", None)) != px or px is None
            or any(_num(r.get("qty")) != q or _num(r.get("aux")) != px for r in rows)):
        return "the stop is not exactly the group's full stop at its durable price (detached parent)"
    if proof is not None:
        return f"detached parent unproven: {proof}"
    return None


def _perm(t: Any) -> int:
    try:
        return int(getattr(t.order, "permId", 0) or getattr(t.orderStatus, "permId", 0) or 0)
    except Exception:  # noqa: BLE001 - unreadable = no permId
        return 0


def _fresh_stop(stop: Any, stop_id: int, client_id: int, fresh: list[Any], cached: list[Any]) -> str | None:
    """Why a non-terminal stop is not proven working by this read's fresh open snapshot
    (None: it is). Fixed texts only."""
    def same(t: Any) -> bool:
        o = getattr(t, "order", None)
        return int(getattr(o, "orderId", 0) or 0) == stop_id and getattr(o, "clientId", None) == client_id
    hits = [t for t in fresh if same(t)]
    if not hits:
        return "the stop is not in the fresh open-order read"
    if len(hits) > 1 or hits[0] is not stop:
        return "the stop's fresh open-order row is not the record read"
    p = _perm(stop)
    for t in cached:
        if t is stop or not same(t):
            continue
        q = _perm(t)
        if (p and q and p != q) or _status(t) != _status(stop):
            return "the stop's cached record disagrees with the fresh open-order read"
    return None


def raw_open_row(order_id: Any, contract: Any, order: Any, state: Any, *, seq: int, gen: int) -> dict[str, Any]:
    """An immutable copy of one raw openOrder callback as delivered (before the SDK folds
    it onto a cached Trade). Plain values only; nothing here is logged or paged."""
    def g(obj: Any, name: str, default: Any = None) -> Any:
        v = getattr(obj, name, default)
        return v if isinstance(v, (str, int, float, Decimal)) or v is None else str(v)
    return {"seq": seq, "gen": gen, "wire_order_id": int(order_id or 0),
            "order_id": int(getattr(order, "orderId", 0) or 0), "client_id": getattr(order, "clientId", None),
            "perm": int(getattr(order, "permId", 0) or 0), "status": str(getattr(state, "status", "") or ""),
            "account": str(getattr(order, "account", "") or ""), "con_id": int(getattr(contract, "conId", 0) or 0),
            "ref": str(getattr(order, "orderRef", "") or ""), "action": str(getattr(order, "action", "") or ""),
            "type": str(getattr(order, "orderType", "") or ""), "tif": str(getattr(order, "tif", "") or ""),
            "qty": g(order, "totalQuantity"), "aux": g(order, "auxPrice"),
            "parent_id": _sdk_int(order, "parentId"),         # missing / not an int = None, never 0
            "parent_perm": int(getattr(order, "parentPermId", 0) or 0),
            "oca_group": str(getattr(order, "ocaGroup", "") or ""), "oca_type": int(getattr(order, "ocaType", 0) or 0),
            "outside_rth": getattr(order, "outsideRth", None) if isinstance(getattr(order, "outsideRth", None), bool)
            else None}


def _sdk_int(obj: Any, name: str) -> int | None:
    v = getattr(obj, name, None)
    return v if type(v) is int else None


_SHAPE = ("order_id", "client_id", "perm", "status", "account", "con_id", "ref", "action", "type", "tif",
          "qty", "aux", "parent_id", "oca_group", "oca_type", "outside_rth")


def _shape(r: Mapping[str, Any]) -> tuple:
    return tuple(_num(r.get(k)) if k in ("qty", "aux") else r.get(k) for k in _SHAPE)


def _wire_rows(stop: Any, group: BracketGroup, client_id: int,
               wire: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    p = _perm(stop)
    return [r for r in wire if (r.get("order_id") == group.stop_id and r.get("client_id") == client_id)
            or (p and r.get("perm") == p)]          # a zero-id or other-client peer with its permId counts


def _raw_oca_peer(wire: Iterable[Mapping[str, Any]] | None, name: str, legs_: list[Any], group: BracketGroup,
                  client_id: int) -> bool:
    """A raw row of this read, not of the group's own legs, in the stop's OCA group and not
    proven terminal. No raw rows (None) = no peer evidence either way (the stop's own wire
    proof already fails without them)."""
    if wire is None:
        return False
    ids = {(client_id, group.parent_id), (client_id, group.stop_id)}
    perms = {p for p in (_perm(t) for t in legs_) if p}
    for r in wire:
        if (r.get("client_id"), r.get("order_id")) in ids or (r.get("perm") and r.get("perm") in perms):
            continue
        if str(r.get("oca_group") or "") == name and str(r.get("status") or "") not in TERMINAL:
            return True
    return False


def stop_oca(stop: Any, group: BracketGroup, client_id: int | None,
             wire: Iterable[Mapping[str, Any]] | None) -> tuple[int, str]:
    """(ocaType, ocaGroup) of the stop: from this read's raw open-order row when the read
    captured one (the broker's echo as delivered), else the SDK record's fields. Raw
    values: callers keep only oca_digest of them, never log them."""
    rows = _wire_rows(stop, group, client_id, wire) if (wire is not None and client_id is not None) else []
    if rows and len({_shape(r) for r in rows}) == 1:
        r = rows[0]
        return int(r.get("oca_type") or 0), str(r.get("oca_group") or "")
    o = stop.order
    try:
        t = int(getattr(o, "ocaType", 0) or 0)
    except (TypeError, ValueError):
        t = -1
    return t, str(getattr(o, "ocaGroup", "") or "")


def raw_exec_row(req_id: Any, contract: Any, execution: Any, *, n: int, live: bool, gen: Any) -> dict[str, Any]:
    """An immutable copy of one raw execDetails callback (Risk on d57e38f, Q2): identity,
    quantity, price, account and liquidation as delivered, before the SDK touches it."""
    e = execution
    return {"req": req_id, "n": n, "live": bool(live), "gen": gen,
            "exec_id": str(getattr(e, "execId", "") or ""), "perm": int(getattr(e, "permId", 0) or 0),
            "order_id": int(getattr(e, "orderId", 0) or 0), "client_id": int(getattr(e, "clientId", 0) or 0),
            "ref": str(getattr(e, "orderRef", "") or ""), "account": str(getattr(e, "acctNumber", "") or ""),
            "side": str(getattr(e, "side", "") or ""), "shares": str(getattr(e, "shares", "")),
            "price": str(getattr(e, "price", "")), "liquidation": int(getattr(e, "liquidation", 0) or 0),
            "con_id": int(getattr(contract, "conId", 0) or 0), "sec_type": str(getattr(contract, "secType", "") or "")}


def pin_oca(stop: Any, group: BracketGroup, client_id: int, account: str,
            wire: Iterable[Mapping[str, Any]] | None, gen: Any, *, perm: Any) -> str | None:
    """Risk ruling A (30 Dec 2026): the digest to pin as the stop's first-seen OCA echo, or
    None (pin nothing). Only from this read's raw rows for the exact submitted child (this
    client and order id, the pinned account) delivered on connection ``gen``; never from
    the SDK record (no blind re-anchor). Risk on 259f76c (2): bound to the durable child
    identity too: ``perm`` is the permId the orders DB holds for the stop (nonzero, equal
    to the record's and every row's) and every row's stop price is the group's."""
    if wire is None or not account or gen is None:
        return None
    p = _perm(stop)
    rows = _wire_rows(stop, group, client_id, wire)
    if (not p or type(perm) is not int or perm != p or not rows
            or len({(r.get("oca_type"), r.get("oca_group")) for r in rows}) != 1):
        return None
    if any(r.get("gen") != gen or r.get("order_id") != group.stop_id or r.get("client_id") != client_id
           or r.get("perm") != p or r.get("account") != account or _num(r.get("aux")) != group.stop_price
           for r in rows):
        return None
    return oca_digest(rows[0].get("oca_type"), rows[0].get("oca_group"))


def _wire_stop(stop: Any, group: BracketGroup, client_id: int, wire: Iterable[Mapping[str, Any]] | None,
               status_rx: Mapping[tuple[int, int], Mapping[str, Any]] | None, *, parent: int | None = None
               ) -> str | None:
    """Why the non-terminal stop is not proven working by the raw wire rows of this read
    and this connection's received orderStatus (None: it is). Fixed texts only. ``parent``:
    the parent link the received orderStatus must carry (the group's; 0 when detached)."""
    parent = group.parent_id if parent is None else parent
    if wire is None:
        return "the stop has no raw open-order proof from this read (connection changed or not captured)"
    p = _perm(stop)
    rows = _wire_rows(stop, group, client_id, wire)
    if not rows:
        return "the stop has no raw open-order row in this read"
    if len({_shape(r) for r in rows}) != 1:
        return "the stop's raw open-order rows conflict within this read"
    r, o = rows[0], stop.order
    want = {"order_id": group.stop_id, "client_id": client_id, "perm": p,
            "account": str(getattr(o, "account", "") or ""), "con_id": _con(stop),
            "ref": str(getattr(o, "orderRef", "") or ""), "action": str(getattr(o, "action", "") or ""),
            "type": str(getattr(o, "orderType", "") or ""), "tif": str(getattr(o, "tif", "") or ""),
            "qty": _num(getattr(o, "totalQuantity", None)), "aux": _num(getattr(o, "auxPrice", None)),
            "parent_id": int(getattr(o, "parentId", 0) or 0)}
    if not p or any((_num(r.get(k)) if k in ("qty", "aux") else r.get(k)) != v for k, v in want.items()):
        return "the stop's raw open-order row does not match the record read"
    # 30 Dec: the OCA echo is the broker's (bracket children get one we never sent) and the
    # SDK never folds it onto a Trade it already holds, so the cached copy is either the
    # unset default or that very echo; any other cached value is a conflict
    cached = (int(getattr(o, "ocaType", 0) or 0), str(getattr(o, "ocaGroup", "") or ""))
    if cached not in ((0, ""), (int(r.get("oca_type") or 0), str(r.get("oca_group") or ""))):
        return "the stop's cached OCA fields disagree with its raw open-order row"
    if r.get("outside_rth") is not False:
        return "the stop's raw open-order row is not regular-hours only"
    if r.get("status") not in WORKING:
        return "the stop's raw open-order status is not working"
    rx = (status_rx or {}).get((client_id, group.stop_id))
    if rx is None:
        return "no orderStatus for the stop was received on this connection"
    st = stop.orderStatus
    if (int(rx.get("perm") or 0) != p or type(rx.get("parent_id")) is not int or rx.get("parent_id") != parent
            or rx.get("status") != r.get("status") or rx.get("status") != _status(stop)
            or _num(rx.get("remaining")) != _num(getattr(st, "remaining", None))
            or str(rx.get("why_held") or "") != str(getattr(st, "whyHeld", "") or "")):
        return "the stop's received orderStatus disagrees with the open-order read"
    return None


def _stop_hold(stop: Any) -> str | None:
    """Why the filled-parent stop's whyHeld is not a working stop's (None: it is). Accepted:
    empty, or exactly {trigger} (a resting simulated stop; observed, not in IBKR's docs:
    compatible with working, never sufficient). Absent, malformed, "child" (activation
    unresolved), "locate" or anything else = UNKNOWN. Never echoed in full."""
    tokens = hold_tokens(getattr(stop.orderStatus, "whyHeld", None))
    if tokens is None:
        return "the stop's hold reason is absent or malformed"
    if tokens <= {"trigger"}:
        return None
    if "child" in tokens:
        return "the stop is still held as a child (activation not settled)"
    return "the stop carries a hold reason that is not a resting trigger"


def hold_tokens(raw: Any) -> frozenset[str] | None:
    """whyHeld as a token set (Risk, 28 Dec): comma-delimited, each token trimmed, no case
    folding. An actual empty string = the empty set. Absent / not a string, or a non-empty
    list with an empty segment (malformed) = None (unknown, never "no hold")."""
    if not isinstance(raw, str):
        return None
    if raw.strip() == "":
        return frozenset()
    parts = [x.strip() for x in raw.split(",")]
    return None if any(not x for x in parts) else frozenset(parts)


def parent_held(raw: Any) -> bool:
    """Positive paper parent-held evidence on the child: exactly {child} or {child,trigger}."""
    return hold_tokens(raw) in (frozenset({"child"}), frozenset({"child", "trigger"}))


def _filled(t: Any) -> D:
    """The order's cumulative fill: the live orderStatus.filled, or a completed-orders row's
    Order.filledQuantity (ib_async's completed OrderStatus.filled is always 0; UNSET is
    ignored), whichever is larger."""
    f = _num(getattr(t.orderStatus, "filled", 0)) or D(0)
    fq = _num(getattr(t.order, "filledQuantity", None))
    if fq is not None and D(0) <= fq < D("1e300"):
        f = max(f, fq)
    return f


def partial_parent(group: BracketGroup, trades: Iterable[Any], client_id: int | None = None) -> bool:
    """Lead D2: any parent execution short of the full quantity (AON should prevent it)."""
    try:
        p = find_leg(list(trades), group.parent_id, client_id)
    except Ambiguous:
        return False                      # protection reads UNKNOWN for the same read
    if p is None:
        return False
    f = _filled(p)
    return D(0) < f < group.qty


def sell_overfill(group: BracketGroup, fills: Iterable[tuple[int, str, Any]]) -> str | None:
    """More sold by the stop than the bracket bought: the reason, else None. ``fills`` are
    (order id, side, shares)."""
    sold = sum(((_num(q) or D(0)) for oid, side, q in fills
                if int(oid) == group.stop_id and str(side).upper() in ("SLD", "SELL")), D(0))
    if sold > group.qty:
        return f"the stop sold {sold} of a {group.qty} share bracket"
    return None


def exit_stop(bid: Any, stop_trigger: Any, margin_pct: Any) -> Decimal | None:
    """Lead (28 Dec): the discretionary exit raises the stop to just under the bid, below it
    by the envelope's exit margin, rounded down to the cent. None (leave the stop as it is)
    when that is not above the current stop or an input is unknown."""
    px, st, m = _num(bid), _num(stop_trigger), _num(margin_pct)
    if px is None or st is None or m is None or px <= 0 or st <= 0 or not D(0) < m < 1:
        return None
    new = (px * (1 - m)).quantize(D("0.01"), rounding="ROUND_FLOOR")
    return new if new > st else None


def stop_raise_ok(new_stop: Any, old_stop: Any, bid: Any, margin_pct: Any) -> bool:
    """An upward, price-only stop change that stays below the bid by the exit margin."""
    n, o, px, m = _num(new_stop), _num(old_stop), _num(bid), _num(margin_pct)
    return (n is not None and o is not None and px is not None and m is not None and D(0) < m < 1
            and o < n <= px * (1 - m))


__all__ = ["STOP_SUFFIX", "TP_SUFFIX", "BracketGroup", "Protection", "exit_stop", "leg_refs", "legs",
           "partial_parent", "protection", "sell_overfill", "stop_raise_ok"]
