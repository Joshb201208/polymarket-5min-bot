"""Stage 2 reconnect / restart reconcile gate (Risk blocker 4, lead item 5).

Every new connection generation (socket close, IBKR's daily Gateway restart, error
1100/1101/1102, a reconnect, a new process) FREEZES new entries synchronously. In the
new generation the client reads all-client open orders, completed orders, executions
and positions and hands them to ``evaluate``; the freeze lifts automatically only when
everything agrees with the orders store:

* every nonzero position of the account is long and has exactly one open bracket group
  on its con_id whose protection is PROTECTED or PENDING (``bracket.protection``);
* every open order and every execution of the account is the bot's own and belongs to
  a group the store knows (no untracked own order, no fill outside the store);
* every open group's three legs are echoed by the broker (or the group is CLOSED).

This module NEVER sends, cancels, replays or duplicates anything: a mismatch is a hold
plus a critical page, and recovery leaves every working order (reducing stops and the
profit-taker included) exactly as it is.

Lead ruling C3: a recorded bracket with no broker evidence at all (open orders,
completed orders and executions all fresh, none of its three legs anywhere) is never
re-sent and keeps its reservation; only its SYMBOL is blocked, durably, until the end
of that New York day. A partial echo (some legs, not all) is a global hold.

A global hold found by a completed evaluation is durable (``HOLD_ROW`` in the orders
store's adapter_state) and is cleared only by an operator (``clear_hold``). A transient
read failure or a generation change during the read is not latched: the freeze simply
stays until a later generation reconciles. Pages and logs carry fixed text only (no
account ids, amounts, permIds or orderIds).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
HOLD_ROW = "stage2_reconcile_hold"
SYMBOL_BLOCKS_ROW = "stage2_symbol_blocks"
PAGE_NAME = "stage2-reconcile"
OK_STATES = frozenset({"PENDING", "PROTECTED", "CLOSED"})
_TERMINAL = frozenset({"Filled", "Cancelled", "ApiCancelled", "Inactive"})

FROZEN_BOOT = "new entries frozen: this process has not reconciled with IBKR yet"
FROZEN_BUMP = "new entries frozen: the IBKR connection changed; reconciling in the new generation"
UNKNOWN_READ = "IBKR order state unknown: the reconcile reads did not complete in this generation"
# Security S3 (d940dcef): paged, so fixed text only: no symbol, no quantity, no count
UNTRACKED_HOLDING = "a holding on the account is not owned by a bot bracket group (untracked holding)"


@dataclass
class Snapshot:
    """One generation's fresh reads. ``None`` for a list = that read did not answer."""
    generation: int
    account: str
    open_trades: list[Any] | None
    completed_trades: list[Any] | None
    executions: list[Any] | None
    positions: list[Any] | None


@dataclass
class Verdict:
    ok: bool
    unknown: bool = False                       # order state unknown: exits / stop changes held too
    reasons: list[str] = field(default_factory=list)
    symbol_blocks: dict[str, str] = field(default_factory=dict)   # symbol -> NY date (C3)
    counts: dict[str, int] = field(default_factory=dict)


def _dec(v: Any) -> Decimal | None:
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def _ref(o: Any) -> str:
    return str(getattr(o, "orderRef", "") or "").strip()


def _int(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _legs(g: Any) -> dict[str, tuple[str, int, int]]:
    """leg -> (orderRef, orderId, permId) for a BracketGroup."""
    ref = str(g.ref)
    # the launch bracket is a single stop (lead ruling after Risk's HOLD on d940dcef): no -tp leg
    return {"parent": (ref, _int(getattr(g, "parent_id", 0)), _int(getattr(g, "parent_perm", 0))),
            "sl": (ref + "-sl", _int(getattr(g, "stop_id", 0)), _int(getattr(g, "stop_perm", 0)))}


def _ny_day(at: Any) -> str:
    if isinstance(at, str):
        try:
            at = datetime.fromisoformat(at)
        except ValueError:
            at = None
    if not isinstance(at, datetime):
        at = datetime.now(timezone.utc)
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(NY).date().isoformat()


def evaluate(snap: Snapshot, *, groups: list[Any], own: Callable[[str, int, int], bool],
             protection: Callable[..., tuple[Any, str]], require_oca_echo: Any,
             client_id: int, fence_only: list[tuple[str, str]] = ()) -> Verdict:  # type: ignore[assignment]
    """Pure: does the generation's fresh broker evidence agree with the store?

    ``own(ref, client_id, perm)``: the store knows this ref as this bot's order (the
    client's ``_ours``). ``groups``: ``orders.bracket_groups(open_only=True)``."""
    v = Verdict(ok=False)
    rows = list(groups)          # orders_store.bracket_groups() dicts (or objects with those fields)
    groups = [SimpleNamespace(**g) if isinstance(g, dict) else g for g in rows]
    reads = {"open orders": snap.open_trades, "completed orders": snap.completed_trades,
             "executions": snap.executions, "positions": snap.positions}
    missing = [k for k, x in reads.items() if not isinstance(x, list)]
    if missing:
        v.unknown = True
        v.reasons.append(f"IBKR order state unknown: no fresh {', '.join(missing)} in this generation")
        return v
    if not isinstance(require_oca_echo, bool):
        v.unknown = True
        v.reasons.append("IBKR order state unknown: the Stage 2 envelope is unreadable")
        return v
    acct = snap.account
    opens = [t for t in snap.open_trades if (getattr(t.order, "account", "") or acct) == acct]
    done = [t for t in snap.completed_trades if (getattr(t.order, "account", "") or acct) == acct]
    execs = [f for f in snap.executions
             if (getattr(getattr(f, "execution", None), "acctNumber", "") or acct) == acct]
    trades = opens + done
    v.counts = {"open_orders": len(opens), "completed_orders": len(done), "executions": len(execs),
                "groups": len(groups)}

    group_refs: dict[str, Any] = {}
    for g in groups:
        for _leg, (r, _oid, _perm) in _legs(g).items():
            group_refs[r] = g

    # 1. every open order of the account is ours and in an open group
    for t in opens:
        o, st = t.order, getattr(t, "orderStatus", None)
        perm = _int(getattr(o, "permId", 0)) or _int(getattr(st, "permId", 0))
        r = _ref(o)
        if not own(r, _int(getattr(o, "clientId", 0)), perm):
            v.reasons.append("an open order on the account is not this bot's")
        elif r not in group_refs:
            v.reasons.append("an own open order belongs to no open bracket group")
    # 2. every execution of the account is ours (the store knows its ref)
    for f in execs:
        e = f.execution
        if not own(_ref(e), _int(getattr(e, "clientId", 0)), _int(getattr(e, "permId", 0))):
            v.reasons.append("an execution on the account is not from an order this bot recorded")
    # 3. positions
    pos: dict[int, Decimal] = {}
    for p in snap.positions:
        if (getattr(p, "account", "") or "") != acct:
            continue
        q = _dec(getattr(p, "position", None))
        con = _int(getattr(getattr(p, "contract", None), "conId", 0))
        if q is None or not con:
            v.unknown = True
            v.reasons.append("IBKR order state unknown: a position row is unreadable")
            continue
        if q != 0:
            pos[con] = pos.get(con, Decimal(0)) + q
    by_con: dict[int, list[Any]] = {}
    for g in groups:
        by_con.setdefault(_int(g.con_id), []).append(g)
    for con, q in sorted(pos.items()):
        if q < 0:
            v.reasons.append("a short position is on the account (long only)")
        elif con not in by_con:
            # lead ruling (1): fail closed for launch; an audited operator adopt/acknowledge
            # action is a named follow-up, not built here. Security S3: fixed text, once,
            # whatever the holdings (no symbol, no quantity, no count) - it is paged.
            if UNTRACKED_HOLDING not in v.reasons:
                v.reasons.append(UNTRACKED_HOLDING)
    for con, gs in sorted(by_con.items()):
        if len(gs) > 1:
            v.reasons.append("more than one open bracket group on one contract")
    v.counts["positions"] = len(pos)

    # 4. each open group: echo, then protection
    exec_refs = {_ref(f.execution) for f in execs}

    def seen(r: str, oid: int, perm: int) -> bool:
        for t in trades:
            o = t.order
            if _ref(o) == r:
                return True
            if oid and _int(getattr(o, "orderId", 0)) == oid and _int(getattr(o, "clientId", 0)) == client_id:
                return True
            if perm and (_int(getattr(o, "permId", 0)) or _int(getattr(t.orderStatus, "permId", 0))) == perm:
                return True
        return r in exec_refs

    for row, g in zip(rows, groups):
        legs = _legs(g)
        echoed = {leg: seen(*x) for leg, x in legs.items()}
        if not any(echoed.values()):
            # C3: no broker evidence at all: never re-sent, reservation kept, symbol blocked
            v.symbol_blocks[str(g.symbol)] = _ny_day(getattr(g, "created_at", None))
            if _int(g.con_id) in pos:
                v.reasons.append("a position is held on a contract whose bracket has no broker evidence")
            continue
        if not all(echoed.values()) and not echoed["sl"]:
            # the stop is missing: hold. A missing PARENT with the stop echoed is the next
            # session (the filled parent aged out of IBKR's reads): bracket.protection decides
            v.reasons.append("a bracket is only partly echoed by IBKR (not every leg is known)")
            continue
        try:
            state, why = protection(row, trades, pos.get(_int(g.con_id), Decimal(0)),
                                    require_oca_echo=require_oca_echo)
        except Exception as e:  # noqa: BLE001 - an unreadable check is unknown
            state, why = "UNKNOWN", f"protection check failed ({type(e).__name__})"
        name = str(getattr(state, "name", state))
        if name not in OK_STATES:
            if name == "UNKNOWN":
                v.unknown = True
            v.reasons.append(f"a bracket's protection is {name.lower()}")
    for symbol, at in fence_only:
        # C3 (stricter): a fence with no intent row was never written to the socket, but it
        # is still not "never sent" for replay: never re-sent, reservation kept, symbol blocked
        v.symbol_blocks.setdefault(str(symbol), _ny_day(at))
    v.counts["fence_only"] = len(fence_only)
    v.counts["symbol_blocks"] = len(v.symbol_blocks)
    v.reasons = sorted(set(v.reasons))
    v.ok = not v.reasons
    return v


class ReconcileGate:
    """The in-process freeze plus its durable hold and C3 symbol blocks."""

    def __init__(self, store: Any, *, now: Callable[[], datetime],
                 say: Callable[[str, str, str, str], None]) -> None:
        self._store = store if callable(store) else (lambda: store)
        self.now = now
        self.say = say
        self._ok_gen: int | None = None
        self._freeze = FROZEN_BOOT
        self._unknown: str | None = UNKNOWN_READ
        self._eval_gen: int | None = None
        self.last: Verdict | None = None
        self.state = "boot"        # fixed word for the read-only status: boot|bump|unknown|mismatch_hold|none

    # ---- durable state
    def durable_hold(self) -> str | None:
        try:
            raw = self._store().get_state(HOLD_ROW)
        except Exception as e:  # noqa: BLE001 - unreadable = held
            return f"the reconcile hold is unreadable ({type(e).__name__})"
        if not raw:
            return None
        try:
            rec = json.loads(raw)
        except ValueError:
            return "the reconcile hold is unreadable"
        if not isinstance(rec, dict) or rec.get("cleared_by"):
            return None if isinstance(rec, dict) else "the reconcile hold is unreadable"
        return str(rec.get("why") or "a reconcile mismatch is held")

    def _write_hold(self, why: str, gen: int) -> None:
        try:
            self._store().put_state(HOLD_ROW, json.dumps({"why": why, "generation": gen,
                                                       "at": self.now().isoformat()}), at=self.now())
        except Exception:  # noqa: BLE001 - still held in-process
            logger.exception("IBKR reconcile hold not saved; held in-process")

    def clear_hold(self, *, by: str) -> bool:
        """Operator only, after reconciling at IBKR. The next generation re-evaluates."""
        if self.durable_hold() is None:
            return False
        self._store().put_state(HOLD_ROW, json.dumps({"cleared_by": str(by)[:80], "at": self.now().isoformat()}),
                             at=self.now())
        return True

    def symbol_blocks(self) -> dict[str, str]:
        try:
            raw = self._store().get_state(SYMBOL_BLOCKS_ROW)
            got = json.loads(raw) if raw else {}
        except Exception:  # noqa: BLE001 - unreadable: every symbol blocked
            return {"*": "9999-12-31"}
        return {str(k): str(d) for k, d in got.items()} if isinstance(got, dict) else {"*": "9999-12-31"}

    def _add_symbol_blocks(self, blocks: dict[str, str]) -> None:
        cur = self.symbol_blocks()
        cur.update({s: max(d, cur.get(s, d)) for s, d in blocks.items()})
        self._store().put_state(SYMBOL_BLOCKS_ROW, json.dumps(cur, sort_keys=True), at=self.now())

    # ---- accessors
    def on_bump(self) -> None:
        """Synchronous, in the raw event handler: the new generation is not reconciled."""
        self._ok_gen = self._eval_gen = None
        self._freeze = FROZEN_BUMP
        self._unknown = UNKNOWN_READ
        self.state = "bump"

    def freeze_reason(self, generation: int, reconciled: bool) -> str | None:
        hold = self.durable_hold()
        if hold is not None:
            return f"new entries held: {hold}"
        if self._ok_gen is None or self._ok_gen != generation or not reconciled:
            return self._freeze
        return None

    def unknown_reason(self, generation: int, reconciled: bool) -> str | None:
        """None once this generation was evaluated with complete reads (a known mismatch
        holds entries only: exits and stop changes still go)."""
        if reconciled and self._eval_gen == generation and self._unknown is None:
            return None
        return self._unknown or UNKNOWN_READ

    def symbol_block(self, symbol: str) -> str | None:
        blocks = self.symbol_blocks()
        today = self.now().astimezone(NY).date().isoformat()
        day = blocks.get(str(symbol)) or blocks.get("*")
        if day is not None and today <= day:
            return ("new entries in this symbol held until the New York day ends: a recorded bracket has "
                    "no broker evidence and is never re-sent")
        return None

    # ---- the decision
    def apply(self, verdict: Verdict, generation: int, current_generation: Callable[[], int]) -> bool:
        """Record one evaluation of ``generation``. True when entries resumed."""
        self.last = verdict
        if current_generation() != generation:
            return False                  # moved during the read: stays frozen, next generation retries
        if verdict.symbol_blocks:
            try:
                self._add_symbol_blocks(verdict.symbol_blocks)
            except Exception:  # noqa: BLE001 - not saved: hold globally instead
                logger.exception("IBKR reconcile symbol block not saved")
                verdict.ok = False
                verdict.reasons.append("a symbol block could not be saved")
            self.say("critical", "IBKR new entries held for a symbol",
                     "A recorded bracket has no broker evidence after reconnect; it is never re-sent and its "
                     "reservation stays. New entries in that symbol wait for the next New York day; other "
                     "symbols are unaffected.", PAGE_NAME + "-symbol")
        if verdict.unknown:
            self._unknown = verdict.reasons[0] if verdict.reasons else UNKNOWN_READ
            self._freeze = "new entries frozen: IBKR order state unknown after reconnect"
            self._eval_gen = None
            self.state = "unknown"
            self.say("critical", "IBKR new entries frozen: order state unknown",
                     "After the IBKR connection changed, the fresh order, execution or position reads did not "
                     "give a complete answer. New entries, exits and stop changes wait; working orders at IBKR "
                     "are left as they are. A later reconnect re-checks.", PAGE_NAME)
            return False
        self._unknown = None
        self._eval_gen = generation
        if not verdict.ok:
            why = "; ".join(verdict.reasons)[:300]
            self._write_hold(why, generation)
            self._freeze = f"new entries held: {why}"
            self.state = "mismatch_hold"
            self.say("critical", "IBKR new entries held: reconcile mismatch",
                     f"After the IBKR connection changed, broker orders, executions or positions do not agree "
                     f"with the bot's records ({why}). Nothing is re-sent and no working order or stop is "
                     "cancelled. An operator reconciles at IBKR and clears the reconcile hold.", PAGE_NAME)
            return False
        if self.durable_hold() is not None:
            self._freeze = f"new entries held: {self.durable_hold()}"
            return False
        self._ok_gen = generation
        self.state = "none"
        logger.info("IBKR stage 2 reconcile: everything agrees in generation %d; new entries resumed", generation)
        return True


# ---- read-only status for a separate process (lead: the observer's pre-release checkpoint)

STATUS_ROW = "stage2_gate_status"
EVENTS_ROW = "stage2_gate_events"
EVENTS_KEEP = 50
FREEZE_CLASSES = ("boot", "bump", "unknown", "mismatch_hold", "stream", "none")


def freeze_class(gate: "ReconcileGate", generation: int, reconciled: bool, stream_reason: str | None) -> str:
    """A fixed word for the gate's state (never the free-text reason)."""
    if gate.durable_hold() is not None:
        return "mismatch_hold"
    if gate.freeze_reason(generation, reconciled) is not None:
        return gate.state if gate.state != "none" else "bump"
    return "stream" if stream_reason else "none"


def publish(store: Any, *, event: str, writer: dict[str, Any] | None, nonce: str | None, epoch_id: str | None,
            generation: int, reconciled_generation: int | None, connected: bool, upstream_lost: bool,
            klass: str, at: datetime) -> None:
    """Write the status row and append one event (fixed words and integers only). The event
    sequence is durable across restarts and the 50-event window: ``seq`` continues from the
    stored ``last_seq``. Raises on a store error (the caller logs and carries on)."""
    try:
        old = json.loads(store.get_state(EVENTS_ROW) or "{}")
    except ValueError:
        old = {}
    events = old.get("events") if isinstance(old, dict) and isinstance(old.get("events"), list) else []
    last = old.get("last_seq") if isinstance(old, dict) and isinstance(old.get("last_seq"), int) else 0
    seq = last + 1
    events = (events + [{"seq": seq, "at": at.isoformat(), "generation": int(generation), "event": event,
                         "class": klass}])[-EVENTS_KEEP:]
    status = {"schema": 1, "seq": seq, "updated_at": at.isoformat(), "heartbeat_at": at.isoformat(), "event": event,
              "writer": writer, "nonce": nonce, "epoch_id": epoch_id,
              "generation": int(generation), "reconciled_generation": reconciled_generation,
              "connected": bool(connected), "upstream_lost": bool(upstream_lost), "freeze_class": klass}
    store.put_states({EVENTS_ROW: json.dumps({"last_seq": seq, "events": events}, sort_keys=True),
                      STATUS_ROW: json.dumps(status, sort_keys=True)}, at=at)       # one transaction


_SAME = ("writer", "nonce", "epoch_id", "generation", "reconciled_generation", "connected", "upstream_lost",
         "freeze_class")


def heartbeat(store: Any, *, writer: dict[str, Any] | None, nonce: str | None, epoch_id: str | None,
              generation: int, reconciled_generation: int | None, connected: bool, upstream_lost: bool,
              klass: str, at: datetime) -> str:
    """The bot's idle loop (lead ruling, observer freshness): refresh ``heartbeat_at`` ONLY
    while the state is positive (connected, not upstream_lost, generation == reconciled
    generation, class none) and the stored row already says exactly that for this same
    writer/nonce/epoch: no new seq, the events tail untouched. A positive state the row does
    not show yet (e.g. the stream proof turned stream -> none) publishes a new "reconciled"
    event; a non-positive state the row does not show publishes "frozen"; an unchanged
    non-positive state is never refreshed (it goes stale = HOLD). Returns what it did."""
    cur = {"writer": writer, "nonce": nonce, "epoch_id": epoch_id, "generation": int(generation),
           "reconciled_generation": reconciled_generation, "connected": bool(connected),
           "upstream_lost": bool(upstream_lost), "freeze_class": klass}
    positive = (cur["connected"] and not cur["upstream_lost"] and klass == "none"
                and reconciled_generation == cur["generation"])
    try:
        old = json.loads(store.get_state(STATUS_ROW) or "null")
    except ValueError:
        old = None
    same = isinstance(old, dict) and old.get("schema") == 1 and all(old.get(k) == cur[k] for k in _SAME)
    kw = dict(cur, klass=klass, at=at)
    kw.pop("freeze_class")
    if same and positive:
        old["heartbeat_at"] = at.isoformat()
        store.put_states({STATUS_ROW: json.dumps(old, sort_keys=True)}, at=at)
        return "heartbeat"
    if same:
        return "stale"
    publish(store, event="reconciled" if positive else "frozen", **kw)
    return "reconciled" if positive else "frozen"


def read_status(db_path: Any) -> dict[str, Any]:
    """For a separate read-only process: {"status": dict|None, "events": dict|None} from the
    orders DB opened with sqlite ``mode=ro`` (never creates, never writes). Raises on an
    unreadable DB (the observer fails closed)."""
    import sqlite3
    from pathlib import Path
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        rows = dict(con.execute("SELECT key, value FROM adapter_state WHERE key IN (?, ?)",
                                (STATUS_ROW, EVENTS_ROW)).fetchall())
    finally:
        con.close()
    return {"status": json.loads(rows[STATUS_ROW]) if STATUS_ROW in rows else None,
            "events": json.loads(rows[EVENTS_ROW]) if EVENTS_ROW in rows else None}


def snapshot_counts(v: Verdict) -> str:
    return ", ".join(f"{k}={n}" for k, n in sorted(v.counts.items()))


__all__ = ["EVENTS_ROW", "heartbeat", "HOLD_ROW", "OK_STATES", "PAGE_NAME", "ReconcileGate", "STATUS_ROW", "SYMBOL_BLOCKS_ROW", "UNTRACKED_HOLDING",
           "Snapshot", "Verdict", "evaluate", "publish", "read_status", "snapshot_counts"]

