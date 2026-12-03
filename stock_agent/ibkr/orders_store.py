"""Write-ahead id map: client_order_id -> (clientId, orderId, permId, submitted_at)
(INTERFACES §8). `record_intent` is committed before the order is sent, so an order
the bot sent is never unknown after a crash or restart; permId is filled on ack.

permId is unique per account and survives sessions; orderRef carries our id
(https://www.interactivebrokers.com/docs/tws-api/ref/order). Only the placing
clientId may cancel/modify (https://www.interactivebrokers.com/docs/tws-api/doc/orders/cancel-order),
so the stored clientId is checked against the configured one before any cancel.
"""

from __future__ import annotations

import itertools
import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from stock_agent.ibkr.ports import LatchDeferred  # noqa: F401 - re-exported

_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
  client_order_id TEXT PRIMARY KEY,
  client_id INTEGER NOT NULL,
  submitted_at TEXT NOT NULL,
  order_id INTEGER NOT NULL DEFAULT 0,
  perm_id INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS orders_perm ON orders(perm_id);
CREATE TABLE IF NOT EXISTS option_permission (
  account_fp TEXT NOT NULL,
  epoch_id TEXT NOT NULL,
  family TEXT NOT NULL,
  code INTEGER NOT NULL,
  reason TEXT NOT NULL,
  at TEXT NOT NULL,
  PRIMARY KEY (account_fp, epoch_id, family)
);
CREATE TABLE IF NOT EXISTS option_route_dark (
  account_fp TEXT NOT NULL,
  route TEXT NOT NULL,
  epoch_id TEXT,
  reason TEXT NOT NULL,
  at TEXT NOT NULL,
  alerted INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (account_fp, route)
);
CREATE TABLE IF NOT EXISTS entry_intents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  client_order_id TEXT NOT NULL,
  cost TEXT NOT NULL,
  margin TEXT NOT NULL,
  at TEXT NOT NULL,
  resolved_by TEXT,
  resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS entry_intents_ref ON entry_intents(client_order_id);
CREATE TABLE IF NOT EXISTS sell_intents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  client_order_id TEXT NOT NULL,
  symbol TEXT NOT NULL,
  qty TEXT NOT NULL,
  con_id INTEGER NOT NULL DEFAULT 0,
  at TEXT NOT NULL,
  resolved_by TEXT,
  resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS sell_cum_latch (
  client_order_id TEXT PRIMARY KEY,
  perm_id INTEGER NOT NULL DEFAULT 0,
  client_id INTEGER NOT NULL DEFAULT 0,
  order_id INTEGER NOT NULL DEFAULT 0,
  con_id INTEGER NOT NULL DEFAULT 0,
  max_cum TEXT NOT NULL,
  term_min TEXT,
  term_max TEXT,
  at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS adapter_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entry_fence (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  state TEXT NOT NULL,
  at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entry_fence_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  client_order_id TEXT NOT NULL,
  stage INTEGER NOT NULL,
  cost TEXT NOT NULL,
  state TEXT NOT NULL,
  at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS send_log (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  client_order_id TEXT NOT NULL,
  client_id INTEGER NOT NULL DEFAULT 0,
  side TEXT NOT NULL DEFAULT '',
  symbol TEXT NOT NULL DEFAULT '',
  con_id INTEGER NOT NULL DEFAULT 0,
  qty TEXT NOT NULL DEFAULT '',
  cost TEXT NOT NULL DEFAULT '',
  at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quarantine (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  seq INTEGER NOT NULL,
  client_order_id TEXT NOT NULL,
  client_id INTEGER NOT NULL DEFAULT 0,
  side TEXT NOT NULL DEFAULT '',
  symbol TEXT NOT NULL DEFAULT '',
  con_id INTEGER NOT NULL DEFAULT 0,
  qty TEXT NOT NULL DEFAULT '',
  at TEXT NOT NULL,
  resolved_by TEXT,
  resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS option_probe (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  state TEXT NOT NULL,
  used INTEGER NOT NULL DEFAULT 0,
  locked INTEGER NOT NULL DEFAULT 0,
  at TEXT NOT NULL,
  close TEXT,
  frozen INTEGER NOT NULL DEFAULT 0,
  close_placed_at TEXT,
  frozen_clues TEXT
);
CREATE TABLE IF NOT EXISTS option_probe_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  label TEXT NOT NULL,
  state TEXT NOT NULL,
  at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS foreign_activity (
  key TEXT PRIMARY KEY,
  detail TEXT NOT NULL,
  at TEXT NOT NULL,
  cleared_by TEXT,
  cleared_at TEXT
);
"""


_WAL_IDS = itertools.count()


@dataclass
class OrderRecord:
    client_order_id: str
    client_id: int
    submitted_at: datetime
    order_id: int = 0
    perm_id: int = 0
    qty: float | None = None   # ordered quantity (restart: a partial is not mistaken for the whole)
    fee_cap: float | None = None  # option orders: admitted per-contract fee ceiling (USD, GST incl.)
    route: str | None = None      # option orders: exchange the order was sent to


class _PermissionLatch:
    """Negative-only options permission latch per (account fingerprint, epoch, family)."""

    def latch_dark(self, account_fp: str, epoch_id: str, family: str, *, code: int, reason: str,
                   at: datetime) -> bool:
        """True when this call turned the family dark (first time: alert once)."""
        with self._lock:  # type: ignore[attr-defined]
            cur = self._db.execute(  # type: ignore[attr-defined]
                "INSERT OR IGNORE INTO option_permission (account_fp, epoch_id, family, code, reason, at)"
                " VALUES (?,?,?,?,?,?)", (account_fp, epoch_id, family, int(code), reason, at.isoformat()))
            return cur.rowcount == 1

    def dark_families(self, account_fp: str, epoch_id: str) -> dict[str, dict]:
        rows = self._db.execute(  # type: ignore[attr-defined]
            "SELECT family, code, reason, at FROM option_permission WHERE account_fp=? AND epoch_id=?",
            (account_fp, epoch_id)).fetchall()
        return {r[0]: {"state": "dark", "code": int(r[1]), "reason": r[2], "at": r[3]} for r in rows}


class _RouteLatch:
    """Fee-overrun latch per (stable account fingerprint, route): a real commission above
    the certified ceiling darkens new opens on that route until an operator reviews it.
    Not scoped to the book epoch, so a restart or a new epoch never forgets it."""

    def latch_route_dark(self, account_fp: str, route: str, *, reason: str, at: datetime,
                         epoch_id: str | None = None) -> bool:
        with self._lock:  # type: ignore[attr-defined]
            cur = self._db.execute(  # type: ignore[attr-defined]
                "INSERT OR IGNORE INTO option_route_dark (account_fp, route, epoch_id, reason, at) VALUES (?,?,?,?,?)",
                (account_fp, route, epoch_id, reason, at.isoformat()))
            return cur.rowcount == 1

    def dark_routes(self, account_fp: str) -> dict[str, dict]:
        rows = self._db.execute(  # type: ignore[attr-defined]
            "SELECT route, reason, at, alerted FROM option_route_dark WHERE account_fp=?", (account_fp,)).fetchall()
        return {r[0]: {"state": "dark", "reason": r[1], "at": r[2], "alerted": bool(r[3])} for r in rows}

    def mark_route_alerted(self, account_fp: str, route: str) -> None:
        with self._lock:  # type: ignore[attr-defined]
            self._db.execute("UPDATE option_route_dark SET alerted=1 WHERE account_fp=? AND route=?",  # type: ignore[attr-defined]
                             (account_fp, route))


class _ForeignLatch:
    """Lead ruling R3 (owner-declared exclusive trading): an order or execution in the
    account that this id map did not originate latches "foreign activity". New entries stay
    refused until an operator clears it (exits are never blocked). Durable: a restart keeps
    it; a key cleared once stays cleared when the same day's history is re-served."""

    def latch_foreign(self, key: str, detail: str, *, at: datetime) -> bool:
        with self._lock:  # type: ignore[attr-defined]
            cur = self._db.execute(  # type: ignore[attr-defined]
                "INSERT OR IGNORE INTO foreign_activity (key, detail, at) VALUES (?,?,?)",
                (key, detail, at.isoformat()))
            return cur.rowcount == 1

    def foreign_open(self) -> list[tuple[str, str, str]]:
        """Uncleared (key, detail, at), oldest first."""
        return [tuple(r) for r in self._db.execute(  # type: ignore[attr-defined]
            "SELECT key, detail, at FROM foreign_activity WHERE cleared_at IS NULL ORDER BY at, key")]

    def clear_foreign(self, *, by: str, at: datetime) -> int:
        """Operator clear (the operator has reviewed the account): every open latch."""
        if not str(by or "").strip():
            raise ValueError("an operator name is required to clear foreign activity")
        with self._lock:  # type: ignore[attr-defined]
            cur = self._db.execute(  # type: ignore[attr-defined]
                "UPDATE foreign_activity SET cleared_by=?, cleared_at=? WHERE cleared_at IS NULL",
                (str(by), at.isoformat()))
            return cur.rowcount


class _EntryIntents:
    """Lead ruling R2: the all-in reservation of every non-reducing order, committed
    (synchronous=FULL) before the socket send. An intent stays a commitment across
    restarts and days until IBKR positively shows the order (by our order id / permId:
    open, executed or terminal) or an operator clears it. Also the adapter's small
    durable state blobs (the execution hold book)."""

    def reserve_intent(self, client_order_id: str, cost: Decimal, margin: Decimal, *, at: datetime) -> None:
        if not client_order_id:
            raise ValueError("client_order_id is required")
        with self._lock:  # type: ignore[attr-defined]
            self._db.execute(  # type: ignore[attr-defined]
                "INSERT INTO entry_intents (client_order_id, cost, margin, at) VALUES (?,?,?,?)",
                (client_order_id, str(cost), str(margin), at.isoformat()))

    def open_intents(self) -> dict[str, tuple[Decimal, Decimal]]:
        out: dict[str, tuple[Decimal, Decimal]] = {}
        for ref, cost, margin in self._db.execute(  # type: ignore[attr-defined]
                "SELECT client_order_id, cost, margin FROM entry_intents WHERE resolved_at IS NULL ORDER BY id"):
            c0, m0 = out.get(ref, (Decimal(0), Decimal(0)))
            out[ref] = (c0 + Decimal(cost), m0 + Decimal(margin))
        return out

    def open_sell_intents(self) -> dict[str, tuple[str, Decimal, int]]:
        """M8: ref -> (symbol, full original quantity, conId) of every unreleased sell."""
        out: dict[str, tuple[str, Decimal, int]] = {}
        for ref, sym, qty, con in self._db.execute(  # type: ignore[attr-defined]
                "SELECT client_order_id, symbol, qty, con_id FROM sell_intents WHERE resolved_at IS NULL ORDER BY id"):
            prev = out.get(ref)
            out[ref] = (sym, max(prev[1] if prev else Decimal(0), Decimal(qty)), int(con or 0))
        return out

    def resolve_intent(self, client_order_id: str, *, why: str, at: datetime) -> int:
        """R2 entry intents only; a sell reservation is released by resolve_sell_intent.
        S3: an option probe ref is never resolved here (its M9a marker resolves only inside
        the option probe's own transitions: open, closed, not_sent_recheck_failed, clear)."""
        from stock_agent.ibkr.option_probe import is_probe_ref

        if is_probe_ref(client_order_id):
            return 0
        with self._lock:  # type: ignore[attr-defined]
            return self._db.execute(  # type: ignore[attr-defined]
                "UPDATE entry_intents SET resolved_by=?, resolved_at=? WHERE client_order_id=? AND resolved_at IS NULL",
                (why, at.isoformat(), client_order_id)).rowcount

    def resolve_sell_intent(self, client_order_id: str, *, why: str, at: datetime, proven: bool = True) -> int:
        """M8a: only after broker terminal proof, reconciled fills and a fresh positions read.
        N4a: a quarantined (lost) identity is released only by that proof (proven=True)."""
        with self._lock:  # type: ignore[attr-defined]
            if proven:
                self._unquarantine(client_order_id, "sell", why, at)
            return self._db.execute(  # type: ignore[attr-defined]
                "UPDATE sell_intents SET resolved_by=?, resolved_at=? WHERE client_order_id=? AND resolved_at IS NULL",
                (why, at.isoformat(), client_order_id)).rowcount

    def _unquarantine(self, ref: str, side: str, why: str, at: datetime) -> None:
        """N4a: a lost identity is released only with the positive proof of its own order."""
        self._db.execute(  # type: ignore[attr-defined]
            "UPDATE quarantine SET resolved_by=?, resolved_at=? WHERE client_order_id=? AND side=?"
            " AND resolved_at IS NULL", (why, at.isoformat(), ref, side))

    def clear_intents(self, *, by: str, at: datetime, client_order_id: str | None = None) -> int:
        """Operator clear of ENTRY (buy) intents only, after checking IBKR (W2). A SELL
        reservation is never cleared on say-so: only resolve_sell with broker proof."""
        if not str(by or "").strip():
            raise ValueError("an operator name is required to clear an intent")
        if client_order_id:
            if client_order_id in self.open_sell_intents():
                raise ValueError(f"{client_order_id} is a SELL reservation: it clears only through resolve_sell "
                                 "with broker proof, never by an operator clear")
            from stock_agent.ibkr.option_probe import is_probe_ref

            if is_probe_ref(client_order_id):
                raise ValueError(f"{client_order_id} is the option probe: it clears only through the option probe's "
                                 "audited clear or its proven transitions")
            return self.resolve_intent(client_order_id, why=f"operator {by}", at=at)
        from stock_agent.ibkr.option_probe import PROBE_REF_PREFIX

        with self._lock:  # type: ignore[attr-defined]
            return self._db.execute(  # type: ignore[attr-defined]
                "UPDATE entry_intents SET resolved_by=?, resolved_at=? WHERE resolved_at IS NULL"
                " AND substr(client_order_id, 1, ?) != ?",
                (f"operator {by}", at.isoformat(), len(PROBE_REF_PREFIX), PROBE_REF_PREFIX)).rowcount

    def latch_sell_cum(self, *, perm: int, client_id: int, order_id: int, filled: Decimal, terminal: bool,
                       at: datetime, ref: str | None = None, con_id: int = 0) -> dict[str, Any] | None:
        """W8g: the evidence is first written (fsynced) to a write-ahead file next to the DB
        and removed only once the DB has it, so a failed or deferred write (or a crash) is
        replayed by the next process before any proof; while a file is pending every
        automatic release is held."""
        ev = {"perm": int(perm or 0), "client_id": int(client_id or 0), "order_id": int(order_id or 0),
              "filled": None if filled is None else str(filled), "terminal": bool(terminal), "at": at.isoformat(),
              "ref": ref, "con_id": int(con_id or 0)}
        path = self._latch_wal_write(ev)
        got = self._latch_tx(perm=perm, client_id=client_id, order_id=order_id, filled=filled, terminal=terminal,
                             at=at, ref=ref, con_id=con_id)      # raises: the file stays (replayed later)
        if path is not None:
            path.unlink()
        return got

    def _latch_wal_dir(self) -> Path | None:
        hw = getattr(self, "_hw", None)
        return None if hw is None else hw.with_name(hw.name.removesuffix(".hw") + ".latch-wal")

    def _latch_wal_write(self, ev: dict[str, Any]) -> Path | None:
        d = self._latch_wal_dir()
        if d is None:
            return None
        d.mkdir(exist_ok=True)
        path = d / f"{time.time_ns():020d}-{os.getpid()}-{next(_WAL_IDS):06d}.json"
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(ev, sort_keys=True))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        fd = os.open(str(d), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return path

    def pending_latches(self) -> int:
        """W8g: evidence files not yet in the DB (unreadable directory = pending)."""
        d = self._latch_wal_dir()
        if d is None or not d.exists():
            return 0
        return len(list(d.glob("*.json")))

    def replay_latches(self) -> int:
        """W8g: write pending evidence into the DB in arrival order; returns how many are
        still pending (a LatchDeferred rollback or a failure stops the replay)."""
        d = self._latch_wal_dir()
        if d is None or not d.exists():
            return 0
        for path in sorted(d.glob("*.json")):
            ev = json.loads(path.read_text())
            try:
                self._latch_tx(perm=ev["perm"], client_id=ev["client_id"], order_id=ev["order_id"],
                               filled=None if ev["filled"] is None else Decimal(ev["filled"]),
                               terminal=bool(ev["terminal"]), at=datetime.fromisoformat(ev["at"]), ref=ev.get("ref"),
                               con_id=int(ev.get("con_id") or 0))
            except Exception:  # noqa: BLE001 - stays pending (held)
                break
            path.unlink()
        return self.pending_latches()

    def _latch_tx(self, *, perm: int, client_id: int, order_id: int, filled: Decimal | None, terminal: bool,
                  at: datetime, ref: str | None = None, con_id: int = 0) -> dict[str, Any] | None:
        """W8: the durable cumulative record of an own SELL, updated from broker evidence
        attributed exactly to its orders row (client plus permId or orderId, no disagreeing
        id, the reservation's conId when known). Keeps the highest cumulative ever reported
        and the lowest/highest terminal cumulative (a sticky conflict). W8d: evidence for an
        already released SELL that differs from what it was released on re-opens its
        reservation (that conId is blocked for new SELLs again). Returns {"ref", "reblocked"}
        or None (no own SELL). W8b-2: refused (LatchDeferred) while the DB is rolled back:
        nothing is written and the sidecar header is never rewritten before the audited
        clear. A write failure raises."""
        perm, client_id, order_id = int(perm or 0), int(client_id or 0), int(order_id or 0)
        if not (perm or order_id) or filled is None or not filled.is_finite() or filled < 0:
            return None
        with self._lock:  # type: ignore[attr-defined]
            db = self._db  # type: ignore[attr-defined]
            db.execute("BEGIN IMMEDIATE")
            try:
                why = self._rollback_reason(db)  # type: ignore[attr-defined]
                if why:
                    raise LatchDeferred(why)
                rows = db.execute(
                    "SELECT o.client_order_id, o.perm_id, o.order_id, s.con_id, s.symbol, s.qty, s.resolved_at"
                    " FROM orders o JOIN sell_intents s ON s.client_order_id = o.client_order_id WHERE o.client_id = ?"
                    " AND ((? > 0 AND o.perm_id = ?) OR (? > 0 AND o.order_id = ?)"
                    " OR (o.client_order_id = ? AND o.perm_id = 0 AND o.order_id = 0))"   # a quarantined identity
                    " ORDER BY s.id", (client_id, perm, perm, order_id, order_id, ref or "")).fetchall()
                rows = [r for r in rows
                        if not (perm and r[1] and int(r[1]) != perm) and not (order_id and r[2] and int(r[2]) != order_id)
                        and (ref is None or r[0] == ref) and not (con_id and int(r[3] or 0) != int(con_id))]
                if len({r[0] for r in rows}) != 1:
                    db.execute("ROLLBACK")
                    return None
                got, last = rows[0][0], rows[-1]
                released = all(r[6] is not None for r in rows)
                old = db.execute("SELECT max_cum, term_min, term_max FROM sell_cum_latch WHERE client_order_id=?",
                                 (got,)).fetchone()
                mx = filled if old is None else max(Decimal(old[0]), filled)
                lo = None if old is None or old[1] is None else Decimal(old[1])
                hi = None if old is None or old[2] is None else Decimal(old[2])
                if terminal:
                    lo = filled if lo is None else min(lo, filled)
                    hi = filled if hi is None else max(hi, filled)
                vals = (str(mx), None if lo is None else str(lo), None if hi is None else str(hi))
                same = old is not None and (str(Decimal(old[0])), old[1], old[2]) == vals
                # a released SELL proven at cumulative c: any exact report other than c re-blocks
                reblock = released and (filled != (Decimal(old[0]) if old is not None else Decimal(0))
                                        or (old is not None and not same))
                if same and not reblock:
                    db.execute("ROLLBACK")
                    return {"ref": got, "reblocked": False}
                db.execute("INSERT INTO sell_cum_latch (client_order_id, perm_id, client_id, order_id, con_id, max_cum,"
                           " term_min, term_max, at) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(client_order_id) DO UPDATE"
                           " SET perm_id=MAX(perm_id, excluded.perm_id), order_id=MAX(order_id, excluded.order_id),"
                           " max_cum=excluded.max_cum, term_min=excluded.term_min, term_max=excluded.term_max,"
                           " at=excluded.at",
                           (got, perm, client_id, order_id, int(con_id or last[3] or 0), *vals, at.isoformat()))
                if reblock:
                    # W8d: a lower or higher report after the release: this conflict holds for good
                    db.execute("UPDATE sell_cum_latch SET term_min='-1' WHERE client_order_id=?", (got,))
                    db.execute("INSERT INTO sell_intents (client_order_id, symbol, qty, con_id, at) VALUES (?,?,?,?,?)",
                               (got, last[4], last[5], int(last[3] or 0), at.isoformat()))
                    vals = (vals[0], "-1", vals[2])
                # W8b: the evidence is in the sidecar too, so an orders-only restore cannot erase it
                self._log_send(db, "latch", got, at=at, client_id=client_id, side="sell",  # type: ignore[attr-defined]
                               symbol=str(last[4] or ""), con_id=int(last[3] or 0), qty=str(last[5] or ""),
                               extra={"latch": {"max": vals[0], "term_min": vals[1], "term_max": vals[2],
                                                "reblocked": reblock}})
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return {"ref": got, "reblocked": reblock}

    @staticmethod
    def _restore_latch(db: Any, ref: str, got: dict[str, Any], at: datetime) -> None:
        """W8b: a latch the sidecar saw after the restored DB: merged back, never lowered."""
        old = db.execute("SELECT max_cum, term_min, term_max FROM sell_cum_latch WHERE client_order_id=?",
                         (ref,)).fetchone()
        vals = [got.get("max"), got.get("term_min"), got.get("term_max")]
        if old is not None:
            pick = (max, min, max)
            vals = [str(pick[i](Decimal(a), Decimal(b))) if a is not None and b is not None else (a or b)
                    for i, (a, b) in enumerate(zip(vals, old))]
        db.execute("INSERT INTO sell_cum_latch (client_order_id, max_cum, term_min, term_max, at) VALUES (?,?,?,?,?)"
                   " ON CONFLICT(client_order_id) DO UPDATE SET max_cum=excluded.max_cum, term_min=excluded.term_min,"
                   " term_max=excluded.term_max, at=excluded.at", (ref, vals[0] or "0", vals[1], vals[2], at.isoformat()))

    def sell_cum_latch(self, client_order_id: str) -> dict[str, Any] | None:
        r = self._db.execute(  # type: ignore[attr-defined]
            "SELECT max_cum, term_min, term_max FROM sell_cum_latch WHERE client_order_id=?",
            (client_order_id,)).fetchone()
        if r is None:
            return None
        return {"max": Decimal(r[0]), "term_min": None if r[1] is None else Decimal(r[1]),
                "term_max": None if r[2] is None else Decimal(r[2])}

    def put_state(self, key: str, value: str, *, at: datetime) -> None:
        with self._lock:  # type: ignore[attr-defined]
            self._db.execute(  # type: ignore[attr-defined]
                "INSERT INTO adapter_state (key, value, at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, at=excluded.at", (key, value, at.isoformat()))

    def get_state(self, key: str) -> str | None:
        r = self._db.execute("SELECT value FROM adapter_state WHERE key=?", (key,)).fetchone()  # type: ignore[attr-defined]
        return None if r is None else str(r[0])


class SendRefused(Exception):
    """N4/N4a: the orders DB refuses to record a send (known not sent): rolled back, or a
    quarantined identity of a lost send blocks it."""


HW_VERSION = 2
# B6: option probe fields in the sidecar; a sidecar written before they existed reads as
# the fresh lane (so an existing deployment does not read as rolled back)
_LANE_HW_DEFAULTS: dict[str, Any] = {"option_probe_used": 0, "option_probe_state": "idle", "option_replaces_used": 0,
                                     "option_ticket_rev": 0, "option_perm_id": 0, "option_locked": 0,
                                     "option_order_id": 0, "option_client_id": None, "option_sent_ever": False,
                                     "option_close": None, "option_record": None, "option_frozen": 0,
                                     "option_close_placed_at": None, "option_frozen_clues": None}
FROZEN_CLUE_KEYS = ("had_send", "why", "refs", "ids", "client_ids", "con_ids", "first_at", "last_at", "session",
                    "hw")
# lead ruling (3 Dec, BLOCKER on a6f7324): the .hw top-level evidence a freezing clear would
# lower is retained (kept in the clues' "hw" and mirrored back at top level) until a proven
# unfreeze has written it to its audit row; freezing, rollback and restart never lower it
HW_EVIDENCE_KEYS = ("option_probe_state", "option_perm_id", "option_order_id", "option_client_id",
                    "option_sent_ever", "option_record", "option_close", "option_close_placed_at")


_STATE_RANK = {None: 0, "idle": 0, "cleared_no_send": 1, "not_sent_recheck_failed": 2, "pending_send": 3,
               "hold": 5, "sent": 5, "open": 6, "closed": 7, "manual_reconcile": 8}
_CLOSE_RANK = {"pending_send": 0, "terminal_unfilled": 1, "cleared": 2, "working": 3, "terminal": 4}


def _close_rank(c: Any) -> tuple[int, int, int]:
    if not isinstance(c, dict):
        return (-1, -1, -1)
    tries = c.get("tries")
    return (1 if _pos_id(c.get("perm_id")) else 0, _CLOSE_RANK.get(c.get("status"), 0),
            tries if type(tries) is int else 0)


def _stronger_hw(a: dict[str, Any] | None, b: dict[str, Any] | None) -> dict[str, Any]:
    """Field by field the stronger of two .hw evidence views (a wins ties; 3254713-1 review):
    a permId / orderId / clientId / record beats none; sent_ever is an OR; the state by
    progress rank; the close by (bound permId, status progress, tries); the placed-at
    stamp the earlier of two parseable ones."""
    a, b = a or {}, b or {}
    out: dict[str, Any] = {}
    for k in ("option_perm_id", "option_order_id"):
        out[k] = int(a.get(k) if _pos_id(a.get(k)) else b.get(k) if _pos_id(b.get(k)) else 0)
    for k in ("option_client_id", "option_record"):
        out[k] = a.get(k) if a.get(k) is not None else b.get(k)
    out["option_sent_ever"] = a.get("option_sent_ever") is True or b.get("option_sent_ever") is True
    sa, sb = a.get("option_probe_state"), b.get("option_probe_state")
    out["option_probe_state"] = sb if _STATE_RANK.get(sb, 0) > _STATE_RANK.get(sa, 0) else (sa or sb or "idle")
    ca, cb = a.get("option_close"), b.get("option_close")
    out["option_close"] = cb if _close_rank(cb) > _close_rank(ca) else ca
    if isinstance(ca, dict) and isinstance(cb, dict) and (ca.get("ref"), ca.get("session")) == \
            (cb.get("ref"), cb.get("session")):                # same close: tries = max, permId an OR
        tr = [x for x in (ca.get("tries"), cb.get("tries")) if type(x) is int]
        perm = ca.get("perm_id") if _pos_id(ca.get("perm_id")) else cb.get("perm_id")
        out["option_close"] = dict(out["option_close"], tries=max(tr) if tr else out["option_close"].get("tries"),
                                   perm_id=out["option_close"].get("perm_id") if _pos_id(
                                       out["option_close"].get("perm_id")) else perm)
    pa, pb = a.get("option_close_placed_at"), b.get("option_close_placed_at")
    ta, tb = _utc_or_none(pa), _utc_or_none(pb)
    out["option_close_placed_at"] = (pb if tb < ta else pa) if ta and tb else (pa if pa is not None else pb)
    return out


CLOSE_KEYS = ("ref", "client_id", "order_id", "perm_id", "limit", "status", "tries", "session")
CLOSE_STATUSES = ("pending_send", "working", "terminal", "terminal_unfilled", "cleared")
CLOSE_DONE = ("terminal", "terminal_unfilled", "cleared")      # finished: a new close record may follow
_TICK = Decimal("0.01")


def _utc_or_none(v: Any) -> datetime | None:
    try:
        d = datetime.fromisoformat(v)
    except (TypeError, ValueError):
        return None
    return d if d.utcoffset() == timedelta(0) else None


def _pos_id(v: Any) -> bool:
    return type(v) is int and v > 0


def _close_limit(v: Any) -> str:
    """A close limit: a penny Decimal (or its str) at or below zero (credit or zero)."""
    if type(v) is not Decimal and type(v) is not str:
        raise ValueError("the close limit is a Decimal or a decimal string")
    try:
        d = Decimal(v)
    except Exception as e:  # noqa: BLE001
        raise ValueError("the close limit is not a decimal") from e
    if not d.is_finite() or d != d.quantize(_TICK) or d > 0:
        raise ValueError("the close limit is whole cents at or below zero")
    return format(d.quantize(_TICK) + 0, "f")


def _ny_session(at: datetime) -> str:
    from stock_agent.ibkr.calendar import ET

    if at.tzinfo is None:
        raise ValueError("the close clock must be timezone-aware")
    return at.astimezone(ET).date().isoformat()


def load_close(text: Any) -> dict[str, Any] | None:
    """The durable close record (None = never); raises when malformed (fail closed)."""
    if text is None:
        return None
    c = json.loads(text) if isinstance(text, str) else text
    if not isinstance(c, dict) or set(c) != set(CLOSE_KEYS):
        raise ValueError("the close record has unexpected keys")
    from stock_agent.ibkr.option_probe_hooks import CLOSE_TRIES_PER_SESSION, close_record_problem

    if why := close_record_problem(c):             # L4: the hooks' read contract, exactly
        raise ValueError(f"the close record is malformed ({why})")
    if type(c["ref"]) is not str or not c["ref"].strip() or c["ref"] != c["ref"].strip() \
            or not _pos_id(c["order_id"]) or type(c["client_id"]) is not int or c["client_id"] < 0 \
            or not (c["perm_id"] is None or _pos_id(c["perm_id"])) \
            or type(c["tries"]) is not int or not 1 <= c["tries"] <= CLOSE_TRIES_PER_SESSION \
            or c["status"] not in CLOSE_STATUSES or type(c["session"]) is not str \
            or date.fromisoformat(c["session"]).isoformat() != c["session"] \
            or type(c["limit"]) is not str or _close_limit(c["limit"]) != c["limit"]:
        raise ValueError("the close record is malformed")
    if (c["status"] in ("pending_send", "cleared") and c["perm_id"] is not None) \
            or (c["status"] in ("terminal", "terminal_unfilled") and c["perm_id"] is None):
        # round 4: a never-confirmed close has no permId; a terminal one is reached only with
        # the broker permId bound (S5). "working" may still await its permId (bind before
        # the openOrder callback) - pending the lead's ruling on the literal rule
        raise ValueError(f"the close record is malformed (status {c['status']} with permId {c['perm_id']})")
    return dict(c)


HW_KEEP = 2000              # identities kept in the sidecar (older gaps: account-wide quarantine)
BUDGET_RESET_KEY = "budget_reset_required"
WHOLE_ACCOUNT = "*"         # quarantine row: identities unknown (no order of any kind)


class _EntryFence:
    """Lead ruling F6: the staged entry budget, checked and debited in one IMMEDIATE
    transaction (other processes on the same file wait), committed before the send.

    T2(b)/N4/N6: a fsynced high-water sidecar (``<db>.hw``, outside the DB) carries the
    durable sequence of every send, fence debit and stage action (``send_log``), the
    identity of each (ref, side, symbol, conId, qty, cost) and the fence dollars
    (cum_usd, NY day and its usage, probe_used). It is written inside the same IMMEDIATE
    transaction, before COMMIT, so the order of durability is sidecar fsync -> DB commit
    -> socket write. Any mismatch of state (sequence or dollars, either direction), a
    missing sidecar with history, or an unreadable one = rolled back: stage 1, no ticket,
    and no order of any kind (buy or sell; a SELL cancel neither) until an operator
    ``clear_rollback``. That clear keeps the higher dollars of DB and sidecar (never
    forgets them), requires a separate budget reset before stage 2, and quarantines every
    sidecar identity the DB lacks (N4a): a lost SELL keeps a sell reservation on its
    conId, a lost BUY its entry reservation, until positively resolved per order or an
    operator clean-boundary declaration. A matching older DB + sidecar pair restored
    together is undetectable (runbook: never restore them together)."""

    _hw: Path | None = None

    @staticmethod
    def _seq(db: Any) -> int:
        return int(db.execute("SELECT COALESCE(MAX(seq), 0) FROM send_log").fetchone()[0])

    @staticmethod
    def _fence_row(db: Any) -> dict[str, Any]:
        from stock_agent.ibkr import entry_fence

        r = db.execute("SELECT state FROM entry_fence WHERE id=1").fetchone()
        return entry_fence.load(None if r is None else r[0])

    @staticmethod
    def _lane_row(db: Any) -> tuple[dict[str, Any], int, int]:
        """B6: (option probe lane, used 0/1, locked 0/1); raises when malformed."""
        from stock_agent.ibkr import option_probe

        r = db.execute("SELECT state, used, locked FROM option_probe WHERE id=1").fetchone()
        if r is None:
            return option_probe.fresh_state(), 0, 0
        used, locked = int(r[1]), int(r[2])
        if used not in (0, 1) or locked not in (0, 1):
            raise ValueError("option probe flags are malformed")
        return option_probe.load(r[0]), used, locked

    @staticmethod
    def _lane_close(db: Any) -> dict[str, Any] | None:
        """The durable close record or None; raises when malformed. (The open's orderId /
        clientId live in the lane JSON itself: option_probe.bind_order_id.)"""
        r = db.execute("SELECT close FROM option_probe WHERE id=1").fetchone()
        return None if r is None else load_close(r[0])

    @staticmethod
    def _lane_frozen(db: Any) -> int:
        """S2: 1 = a rollback clear could not prove the lane (no record survived while the
        sidecar showed a live probe, or the sidecar / lane was unknown): stock entries and
        stage changes stay frozen until the audited account-wide operator clear."""
        r = db.execute("SELECT frozen FROM option_probe WHERE id=1").fetchone()
        if r is None:
            return 0
        if r[0] not in (0, 1) or type(r[0]) is not int:
            raise ValueError("the option probe frozen flag is malformed")
        return r[0]

    @classmethod
    def _lane_view(cls, db: Any) -> dict[str, Any]:
        """The lane as the hooks read it (order_id / client_id / sent_ever from the lane JSON)
        plus "close"."""
        lane, used, locked = cls._lane_row(db)
        return dict(lane, close=cls._lane_close(db), used=used, locked=locked, frozen=cls._lane_frozen(db),
                    close_placed_at=cls._close_placed_at(db), frozen_clues=cls._frozen_clues(db))

    @staticmethod
    def _frozen_clues(db: Any) -> dict[str, Any] | None:
        """S-R4-1: what a rollback clear could still prove about a lane it FROZE (the .hw is
        rewritten by that clear, so its evidence is kept here, mirrored in the .hw): had_send
        (+ why), the probe refs / (orderId, clientId) pairs / clientIds / leg conIds seen,
        the latest probe timestamp and its NY session (None = unknown). None = not frozen."""
        r = db.execute("SELECT frozen_clues FROM option_probe WHERE id=1").fetchone()
        if r is None or r[0] is None:
            return None
        c = json.loads(r[0])
        if not isinstance(c, dict) or set(c) != set(FROZEN_CLUE_KEYS):
            raise ValueError("the option probe frozen clues are malformed")
        return c

    @staticmethod
    def _close_placed_at(db: Any) -> str | None:
        """Lead ruling (3 Dec): placeOrder returned for the recorded close but no broker permId
        is bound yet. The record stays pending_send (perm_id None, the hooks' read contract:
        an unproven state - no resend, no cancel-replace, no terminal; boot = hold; exits
        only by the close-clear proof or fill proof); this stamp (UTC ISO, None = placeOrder
        not known to have returned) is the close's sent marker and the start of the bind
        window the ladder bounds. Reset by a new close intent; never goes backwards."""
        r = db.execute("SELECT close_placed_at FROM option_probe WHERE id=1").fetchone()
        v = None if r is None else r[0]
        if v is not None and (type(v) is not str or _utc_or_none(v) is None):
            raise ValueError("the close placed-at stamp is malformed")
        return v

    @classmethod
    def _lane_hw(cls, db: Any) -> dict[str, Any]:
        """B6: the option probe fields mirrored into the sidecar (compared for equality, like
        the fence dollars: any restore of an older DB or sidecar reads as rolled back)."""
        lane, used, locked = cls._lane_row(db)
        close = cls._lane_close(db)
        frozen, clues = cls._lane_frozen(db), cls._frozen_clues(db)
        out = {"option_probe_used": used, "option_probe_state": lane["status"],
               "option_replaces_used": int(lane["replaces_used"]), "option_ticket_rev": int(lane["ticket_rev"]),
               "option_perm_id": int(lane["perm_id"] or 0), "option_locked": locked,
               "option_order_id": int(lane["order_id"] or 0), "option_client_id": lane["client_id"],
               "option_sent_ever": lane["sent_ever"], "option_close": close, "option_record": lane["record"],
               "option_frozen": frozen, "option_close_placed_at": cls._close_placed_at(db),
               "option_frozen_clues": clues}
        if frozen and clues is not None and clues["hw"]:   # retained top-level evidence (never lowered)
            out.update(_stronger_hw(out, clues["hw"]))
        return out

    def _read_hw(self) -> dict[str, Any] | None:
        """None = no sidecar file; raises when unreadable or of another version."""
        assert self._hw is not None
        try:
            hw = json.loads(self._hw.read_text())
        except FileNotFoundError:
            return None
        if not isinstance(hw, dict) or hw.get("v") != HW_VERSION:
            raise ValueError("unknown high-water format")
        int(hw["seq"])
        Decimal(hw["cum_usd"])
        Decimal(hw["day_usd"])
        if not isinstance(hw["sends"], list):
            raise ValueError("high-water identities malformed")
        return hw

    def _rollback_reason(self, db: Any) -> str | None:
        if self._hw is None:
            return None
        seq = self._seq(db)
        try:
            hw = self._read_hw()
        except Exception as e:  # noqa: BLE001 - unknown = rolled back (fail closed)
            return f"the orders high-water file is unreadable ({type(e).__name__})"
        if hw is None:
            return None if seq == 0 else f"the orders high-water file is missing ({seq} sends in the DB)"
        st = self._fence_row(db)
        mine = (seq, Decimal(st["cum_usd"]), st["day"], Decimal(st["day_usd"]), bool(st["probe_used"]))
        theirs = (int(hw["seq"]), Decimal(hw["cum_usd"]), hw.get("day"), Decimal(hw["day_usd"]),
                  bool(hw.get("probe_used")))
        if mine != theirs:
            return (f"the orders DB does not match its high-water (DB send {seq}, cum_usd {st['cum_usd']}, "
                    f"probe_used {st['probe_used']}; high-water send {hw['seq']}, cum_usd {hw['cum_usd']}, "
                    f"probe_used {hw.get('probe_used')}): restored or rolled back")
        try:
            lane = self._lane_hw(db)
        except Exception as e:  # noqa: BLE001 - unknown = rolled back (fail closed)
            return f"the option probe state is unreadable ({type(e).__name__})"
        theirs_lane = {k: hw.get(k, _LANE_HW_DEFAULTS[k]) for k in _LANE_HW_DEFAULTS}
        if lane != theirs_lane:
            diff = sorted(k for k in lane if lane[k] != theirs_lane[k])
            return (f"the orders DB option probe does not match its high-water ({', '.join(diff)}: DB "
                    f"{[lane[k] for k in diff]}, high-water {[theirs_lane[k] for k in diff]}): restored or rolled back")
        return None

    def fence_rollback(self) -> str | None:
        """None, or why the orders DB does not match its high-water (restored / rolled
        back). A mismatch seen outside a transaction is re-checked under the write lock
        (another handle may be between its sidecar write and its commit)."""
        if self._hw is None:
            return None
        why = self._rollback_reason(self._db)  # type: ignore[attr-defined]
        if why is None:
            return None
        with self._lock:  # type: ignore[attr-defined]
            db = self._db  # type: ignore[attr-defined]
            try:
                db.execute("BEGIN IMMEDIATE")
            except Exception:  # noqa: BLE001 - cannot settle it now: rolled back (fail closed)
                return why
            try:
                return self._rollback_reason(db)
            finally:
                db.execute("ROLLBACK")

    def _log_send(self, db: Any, kind: str, ref: str, *, at: datetime, client_id: int = 0, side: str = "",
                  symbol: str = "", con_id: int = 0, qty: Any = "", cost: Any = "",
                  reset_window: bool = False, extra: dict[str, Any] | None = None) -> int:
        """Inside an IMMEDIATE transaction, before COMMIT: one durable sequence number and
        the sidecar written (fsynced) with it. A failed commit leaves the sidecar ahead:
        that identity then reads as outcome unknown (fail closed)."""
        db.execute("INSERT INTO send_log (kind, client_order_id, client_id, side, symbol, con_id, qty, cost, at)"
                   " VALUES (?,?,?,?,?,?,?,?,?)", (kind, ref, int(client_id), side, symbol, int(con_id or 0),
                                                   "" if qty is None else str(qty),
                                                   "" if cost is None else str(cost), at.isoformat()))
        seq = self._seq(db)
        if self._hw is None:
            return seq
        prev = [] if reset_window else list((self._read_hw() or {}).get("sends", []))
        prev.append({"seq": seq, "kind": kind, "ref": ref, "client_id": int(client_id), "side": side,
                     "symbol": symbol, "con_id": int(con_id or 0), "qty": "" if qty is None else str(qty),
                     "cost": "" if cost is None else str(cost), "at": at.isoformat(), **(extra or {})})
        st = self._fence_row(db)
        body = json.dumps({"v": HW_VERSION, "seq": seq, "cum_usd": str(st["cum_usd"]), "day": st["day"],
                           "day_usd": str(st["day_usd"]), "probe_used": bool(st["probe_used"]),
                           **self._lane_hw(db), "sends": prev[-HW_KEEP:]}, sort_keys=True)
        tmp = self._hw.with_name(f"{self._hw.name}.{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self._hw)
        fd = os.open(str(self._hw.parent), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return seq

    def _send_gate(self, db: Any, *, sell_con: int | None = None) -> None:
        """Raises SendRefused while rolled back, while the whole account is quarantined,
        or (a sell) while a lost send of the same conId is quarantined."""
        if why := self._rollback_reason(db):
            raise SendRefused(f"{why}; no orders until an operator clear_rollback")
        for ref, side, con in db.execute("SELECT client_order_id, side, con_id FROM quarantine"
                                         " WHERE resolved_at IS NULL"):
            if ref == WHOLE_ACCOUNT:
                raise SendRefused("orders sent before a rollback are unknown (quarantined): no orders until "
                                  "an operator clean-boundary declaration")
            if sell_con is not None and side == "sell" and int(con or 0) == int(sell_con):
                raise SendRefused(f"a {side} of this contract ({ref}) was lost from the orders DB and is "
                                  "quarantined (outcome unknown): no SELL of it until it is resolved")

    def quarantined(self) -> list[dict[str, Any]]:
        cols = ("seq", "client_order_id", "client_id", "side", "symbol", "con_id", "qty", "at")
        return [dict(zip(cols, r)) for r in self._db.execute(  # type: ignore[attr-defined]
            f"SELECT {', '.join(cols)} FROM quarantine WHERE resolved_at IS NULL ORDER BY id")]

    def fence_debit(self, order: Any, *, at: datetime) -> None:
        from stock_agent.ibkr import entry_fence

        with self._lock:  # type: ignore[attr-defined]
            db = self._db  # type: ignore[attr-defined]
            db.execute("BEGIN IMMEDIATE")
            try:
                try:
                    self._send_gate(db)
                except SendRefused as e:
                    raise entry_fence.FenceRefused(f"{e}; forced stage 1, ticket revoked") from e
                if getattr(order, "probe", False):
                    raise entry_fence.FenceRefused("the stage 1 probe is sent only through consume_probe")
                new = entry_fence.apply(self._fence_row(db), order)
                text = entry_fence.dump(new)
                db.execute("INSERT INTO entry_fence (id, state, at) VALUES (1,?,?)"
                           " ON CONFLICT(id) DO UPDATE SET state=excluded.state, at=excluded.at", (text, at.isoformat()))
                db.execute("INSERT INTO entry_fence_log (client_order_id, stage, cost, state, at) VALUES (?,?,?,?,?)",
                           (order.ref, order.stage, str(order.cost), text, at.isoformat()))
                self._log_send(db, "fence", order.ref, at=at, side="buy" if order.buy else "sell",
                               symbol=order.symbol, con_id=order.con_id or 0, qty=order.qty, cost=order.cost)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def fence_state(self) -> dict[str, Any]:
        st = self._fence_row(self._db)  # type: ignore[attr-defined]
        if self.fence_rollback():
            st.update(stage=1, ticket=None)      # T2(b): a rolled-back DB is stage 1, no ticket
        return st

    def probe_record(self) -> dict[str, str] | None:
        """The consumed probe's audit record (entry_fence.PROBE_RECORD_KEYS) or None."""
        if self.fence_rollback():
            return None      # a restored / rolled-back DB proves no probe (never inferred from probe_used)
        rec = self.fence_state()["probe"]
        return None if rec is None else dict(rec)

    def fence_operator(self, *, by: str, at: datetime, clear_rollback: bool = False,
                       clean_boundary: dict[str, Any] | None = None, **action: Any) -> dict[str, Any]:
        """Operator stage action (set_stage / approve_probe / revoke_probe / reset_cumulative /
        caps), logged with who. While the DB does not match its high-water only
        ``clear_rollback`` is accepted (see the class doc); ``clean_boundary`` releases every
        quarantined identity on an audited operator declaration."""
        from stock_agent.ibkr import entry_fence

        if not str(by or "").strip():
            raise ValueError("an operator name is required for a stage action")
        if clear_rollback and clean_boundary is not None:   # W1: never mixed, refused before any effect
            raise ValueError("clear_rollback and clean_boundary are separate operator actions: run clear_rollback "
                             "first, then the clean-boundary declaration on its own")
        if clear_rollback and action:   # W1 (test_harness): nothing is silently dropped
            raise ValueError(f"clear_rollback is its own operator action (not combined with {sorted(action)})")
        with self._lock:  # type: ignore[attr-defined]
            db = self._db  # type: ignore[attr-defined]
            db.execute("BEGIN IMMEDIATE")
            try:
                why = self._rollback_reason(db)
                if why and not clear_rollback:
                    raise ValueError(f"{why}: only an operator clear_rollback is accepted (forces stage 1)")
                if clear_rollback and not why:
                    raise ValueError("the orders DB matches its high-water: nothing to clear")
                if clean_boundary is not None:
                    new = self._clean_boundary(db, by, clean_boundary, action, at)
                elif clear_rollback:
                    new = self._clear_rollback(db, by, at)
                else:
                    new = self._operator(db, by, action, at)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return new

    def _write_fence(self, db: Any, new: dict[str, Any], label: str, at: datetime, **log: Any) -> None:
        from stock_agent.ibkr import entry_fence

        text = entry_fence.dump(new)
        db.execute("INSERT INTO entry_fence (id, state, at) VALUES (1,?,?)"
                   " ON CONFLICT(id) DO UPDATE SET state=excluded.state, at=excluded.at", (text, at.isoformat()))
        db.execute("INSERT INTO entry_fence_log (client_order_id, stage, cost, state, at) VALUES (?,?,?,?,?)",
                   (label, 0, "0", text, at.isoformat()))
        self._log_send(db, "operator", label, at=at, **log)

    def _operator(self, db: Any, by: str, action: dict[str, Any], at: datetime) -> dict[str, Any]:
        from stock_agent.ibkr import entry_fence

        reset_due = db.execute("SELECT 1 FROM adapter_state WHERE key=?", (BUDGET_RESET_KEY,)).fetchone()
        if action.get("reset_cumulative") and action.get("set_stage") is not None:
            raise ValueError("a budget reset is its own operator action (not combined with a stage change)")
        if reset_due and action.get("set_stage") == 2 and not action.get("reset_cumulative"):
            raise ValueError("after a rollback clear, stage 2 needs a separate operator budget reset "
                             "(reset_cumulative) first")
        cur = self._fence_row(db)
        new = entry_fence.operator_action(cur, **action)
        if new["stage"] != cur["stage"]:
            from stock_agent.ibkr import option_probe

            lane, used, locked = self._lane_row(db)
            if self._lane_frozen(db):
                raise ValueError("the option probe lane is frozen after a rollback clear: no stage change until "
                                 "the audited account-wide option clear")
            if not option_probe.stage_change_allowed(lane):
                raise ValueError(f"the option probe is {lane['status']}: no stage change while it is live "
                                 "or unresolved")
            moved = option_probe.on_stage_change(lane)
            if moved != lane:
                self._write_lane(db, moved, used, locked, f"operator {by} stage change revokes the option ticket",
                                 at, log=False)
        if action.get("reset_cumulative"):
            db.execute("DELETE FROM adapter_state WHERE key=?", (BUDGET_RESET_KEY,))
        self._write_fence(db, new, f"operator {by}", at)
        return new

    def _clear_rollback(self, db: Any, by: str, at: datetime) -> dict[str, Any]:
        """N4/N4a/N4b: keep the higher dollars, quarantine every lost identity, stage 1."""
        st = self._fence_row(db)
        seq = self._seq(db)
        try:
            hw = self._read_hw()
        except Exception:  # noqa: BLE001 - unreadable: dollars and identities unknown
            hw = {"unknown": True}
        new = dict(st, stage=1, ticket=None)
        lost: list[dict[str, Any]] = []
        whole = False
        if hw is None or hw.get("unknown"):
            whole = seq > 0 or hw is not None
            # V1: a missing or unreadable sidecar means the dollars after the backup are unknown,
            # and unknown is exhausted: cumulative and today's day cap used, the probe spent.
            from zoneinfo import ZoneInfo

            today = at.astimezone(ZoneInfo("America/New_York")).date().isoformat()
            new["cum_usd"] = max(Decimal(st["cum_usd"]), Decimal(st["cum_cap"]))
            new["day"] = max(st["day"] or today, today)
            new["day_usd"] = max(Decimal(st["day_usd"]) if new["day"] == st["day"] else Decimal(0),
                                 Decimal(st["day_cap"]))
            new["probe_used"] = True
        else:
            new["cum_usd"] = max(Decimal(st["cum_usd"]), Decimal(hw["cum_usd"]))
            new["probe_used"] = bool(st["probe_used"]) or bool(hw.get("probe_used"))
            if hw.get("day") and (st["day"] is None or hw["day"] > st["day"]):
                new["day"], new["day_usd"] = hw["day"], Decimal(hw["day_usd"])
            elif hw.get("day") == st["day"]:
                new["day_usd"] = max(Decimal(st["day_usd"]), Decimal(hw["day_usd"]))
            want = set(range(seq + 1, int(hw["seq"]) + 1))
            lost = [x for x in hw["sends"] if int(x.get("seq", 0)) > seq]
            whole = not want <= {int(x.get("seq", 0)) for x in lost}
        for x in lost:
            ref, side = str(x.get("ref") or ""), str(x.get("side") or "")
            if x.get("kind") == "latch" and ref and isinstance(x.get("latch"), dict):
                self._restore_latch(db, ref, x["latch"], at)
                if x["latch"].get("reblocked"):
                    db.execute("INSERT INTO sell_intents (client_order_id, symbol, qty, con_id, at) VALUES (?,?,?,?,?)",
                               (ref, str(x.get("symbol") or ""), str(x.get("qty") or "0"), int(x.get("con_id") or 0),
                                at.isoformat()))
            if x.get("kind") == "fence" and ref:
                cost = str(x.get("cost") or "0")
                db.execute("INSERT INTO entry_intents (client_order_id, cost, margin, at) VALUES (?,?,?,?)",
                           (ref, cost, cost, at.isoformat()))
            if x.get("kind") != "send" or not ref:
                continue
            db.execute("INSERT INTO quarantine (seq, client_order_id, client_id, side, symbol, con_id, qty, at)"
                       " VALUES (?,?,?,?,?,?,?,?)", (int(x["seq"]), ref, int(x.get("client_id") or 0), side,
                                                     str(x.get("symbol") or ""), int(x.get("con_id") or 0),
                                                     str(x.get("qty") or ""), at.isoformat()))
            db.execute("INSERT OR IGNORE INTO orders (client_order_id, client_id, submitted_at, qty, route)"
                       " VALUES (?,?,?,?,?)",
                       (ref, int(x.get("client_id") or 0), str(x.get("at") or at.isoformat()),
                        float(x["qty"]) if x.get("qty") else None, x.get("route") or None))
            if side == "sell":
                db.execute("INSERT INTO sell_intents (client_order_id, symbol, qty, con_id, at) VALUES (?,?,?,?,?)",
                           (ref, str(x.get("symbol") or ""), str(x.get("qty") or "0"), int(x.get("con_id") or 0),
                            at.isoformat()))
        if whole:
            db.execute("INSERT INTO quarantine (seq, client_order_id, side, at) VALUES (0,?,?,?)",
                       (WHOLE_ACCOUNT, "unknown", at.isoformat()))
        db.execute("INSERT INTO adapter_state (key, value, at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET"
                   " value=excluded.value, at=excluded.at", (BUDGET_RESET_KEY, f"operator {by}", at.isoformat()))
        self._exhaust_option_probe(db, hw, by, at)
        from stock_agent.ibkr import entry_fence

        text = entry_fence.dump(new)
        db.execute("INSERT INTO entry_fence (id, state, at) VALUES (1,?,?)"
                   " ON CONFLICT(id) DO UPDATE SET state=excluded.state, at=excluded.at", (text, at.isoformat()))
        db.execute("INSERT INTO entry_fence_log (client_order_id, stage, cost, state, at) VALUES (?,?,?,?,?)",
                   (f"operator {by} clear_rollback ({len(lost)} lost, whole account {whole})", 0, "0", text,
                    at.isoformat()))
        # past the sequence the sidecar had reached, so a later compare stays monotonic
        if hw and not hw.get("unknown") and int(hw["seq"]) > seq:
            if db.execute("UPDATE sqlite_sequence SET seq=? WHERE name='send_log'", (int(hw["seq"]),)).rowcount == 0:
                db.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('send_log', ?)", (int(hw["seq"]),))
        self._log_send(db, "operator", f"operator {by} clear_rollback", at=at, reset_window=True)
        return new

    # ------------------------------------------------------------------ option probe lane (B6/O2/X3)
    @staticmethod
    def _resolve_probe_intent(db: Any, ref: str, why: str, at: datetime) -> None:
        """S3: the probe's M9a marker (entry intent) and its quarantine, inside the caller's
        IMMEDIATE transaction (the same one as the lane transition)."""
        for table in ("entry_intents", "quarantine"):
            db.execute(f"UPDATE {table} SET resolved_by=?, resolved_at=? WHERE client_order_id=? AND resolved_at IS NULL",
                       (why, at.isoformat(), ref))

    def _write_lane(self, db: Any, lane: dict[str, Any], used: int, locked: int, label: str, at: datetime, *,
                    log: bool = True) -> None:
        """The lane row, its audit row and (log=True) one send_log sequence with the sidecar
        mirror, inside the caller's IMMEDIATE transaction. used / locked only ever rise."""
        from stock_agent.ibkr import option_probe

        old_used, old_locked = 0, 0
        r = db.execute("SELECT used, locked FROM option_probe WHERE id=1").fetchone()
        if r is not None:
            old_used, old_locked = int(r[0]), int(r[1])
        used, locked = max(int(used), old_used), max(int(locked), old_locked)
        text = option_probe.dump(option_probe.load(option_probe.dump(lane)))     # validated
        db.execute("INSERT INTO option_probe (id, state, used, locked, at) VALUES (1,?,?,?,?) ON CONFLICT(id) DO"
                   " UPDATE SET state=excluded.state, used=excluded.used, locked=excluded.locked, at=excluded.at",
                   (text, used, locked, at.isoformat()))
        db.execute("INSERT INTO option_probe_log (label, state, at) VALUES (?,?,?)", (label, text, at.isoformat()))
        if log:
            self._log_send(db, "option", label, at=at)

    def _lane_gate(self, db: Any) -> None:
        """No lane write while the DB does not match its sidecar (a write would re-seal it)."""
        if why := self._rollback_reason(db):
            raise SendRefused(f"{why}; no option probe change until an operator clear_rollback")

    def _exhaust_option_probe(self, db: Any, hw: dict[str, Any] | None, by: str, at: datetime) -> None:
        """B6 at clear_rollback: the option probe is exhausted (used, one replacement spent,
        locked against any re-arm); a pending send becomes hold; the ticket revision moves
        past both DB and sidecar. An unreadable lane is replaced by a locked fresh one (its
        text kept in the audit log). S2: a DB lane with no record while the sidecar showed a
        live or finished probe gets the sidecar's record back, in hold; when no record can be
        proven (unknown sidecar, unreadable lane, or no mirrored record) the lane is FROZEN
        (reads as hold: stock entries and stage changes stay frozen) until the audited
        account-wide operator clear."""
        from stock_agent.ibkr import option_probe

        unreadable = False
        try:
            lane, _, _ = self._lane_row(db)
        except Exception:  # noqa: BLE001 - unknown lane = exhausted
            unreadable = True
            r = db.execute("SELECT state FROM option_probe WHERE id=1").fetchone()
            db.execute("INSERT INTO option_probe_log (label, state, at) VALUES (?,?,?)",
                       (f"operator {by} clear_rollback: unreadable lane replaced", str(r[0] if r else ""),
                        at.isoformat()))
            lane = option_probe.fresh_state()
        try:
            was_frozen = self._lane_frozen(db)
        except Exception:  # noqa: BLE001
            was_frozen = 1
        side = hw if hw and not hw.get("unknown") else {}
        lane = option_probe.on_load(lane)
        rev = max(int(lane["ticket_rev"]), int(side.get("option_ticket_rev") or 0)) + 1
        lane = dict(lane, ticket=None, ticket_rev=rev, replaces_used=option_probe.MAX_REPLACEMENTS)
        frozen, note = was_frozen, ""
        if lane["record"] is None:
            hw_state = side.get("option_probe_state", "idle")
            if side and hw_state != "idle":
                try:
                    pid, oid = side.get("option_perm_id"), side.get("option_order_id")
                    lane = option_probe.load(option_probe.dump(dict(
                        lane, record=side.get("option_record"), status="hold", perm_id=pid if _pos_id(pid) else None,
                        order_id=oid if _pos_id(oid) else None,
                        client_id=side.get("option_client_id") if _pos_id(oid) else None,
                        sent_ever=side.get("option_sent_ever") is True)))
                    note = f" (record restored from the high-water, {hw_state} -> hold)"
                except Exception:  # noqa: BLE001 - no provable record = frozen
                    frozen = 1
            elif not side or unreadable or side.get("option_frozen"):
                frozen = 1
        clues = None
        if frozen:
            note += " (no provable option record: FROZEN until the audited account-wide clear)"
            clues = self._collect_frozen_clues(db, hw, lane, at)
        lane, conflict = self._merge_lane_ids(lane, side)
        close, c2 = self._merge_close(db, side, by, at)
        conflict |= c2
        if conflict and lane["status"] in ("sent", "open"):
            lane = option_probe.transition(lane, "hold", ref=lane["record"]["ref"])
            note += " (orderId / close identity conflict -> hold)"
        self._write_lane(db, lane, 1, 1, f"operator {by} clear_rollback exhausts the option probe{note}", at,
                         log=False)
        db.execute("UPDATE option_probe SET close=?, frozen=?, close_placed_at=?, frozen_clues=? WHERE id=1",
                   (None if close is None else json.dumps(close, sort_keys=True), frozen,
                    self._merge_placed(db, side, close), None if clues is None else json.dumps(clues, sort_keys=True)))
        if clues is not None:
            db.execute("INSERT INTO option_probe_log (label, state, at) VALUES (?,?,?)",
                       (f"operator {by} clear_rollback froze the option probe: clues", json.dumps(clues, sort_keys=True),
                        at.isoformat()))

    def _collect_frozen_clues(self, db: Any, hw: dict[str, Any] | None, lane: dict[str, Any],
                              clear_at: datetime) -> dict[str, Any]:
        """S-R4-1 (lead ruling, 3 Dec), read BEFORE the clear rewrites the .hw: the facts the
        old .hw and the DB still hold, unioned with any earlier clues (only ever gained).
        had_send = .hw permId > 0 / sent_ever / state sent-open-closed (lane or close), an
        orders row with a permId for a probe ref, or a log row '-> sent' / '-> open'. A
        consume-time "send" identity (hw sends, quarantine) is a CLUE: its ref / clientId /
        conId must be searched and its timestamp fixes the probe's NY session. An unknown
        .hw makes the session unknown (owner-attested unfreeze only). Timestamps: the .hw
        record / probe sends, the DB's probe intents / quarantine / orders.submitted_at and
        probe log rows, never the rows this clear itself stamps with ``clear_at``. first_at
        (the hooks' ``after``) = the earliest, last_at = the latest; the session = the
        record's, else the one NY day all stamps share (two days = unknown).
        """
        from stock_agent.ibkr.option_probe import is_probe_ref

        why: set[str] = set()
        refs: set[str] = set()
        ids: set[tuple[int, int]] = set()
        cids: set[int] = set()
        cons: set[int] = set()
        stamps: list[datetime] = []
        session: str | None = None
        known = bool(hw) and not hw.get("unknown")  # type: ignore[union-attr]
        side = hw if known else {}
        priors: list[Any] = [side.get("option_frozen_clues")]
        try:
            priors.append(self._frozen_clues(db))
        except Exception:  # noqa: BLE001 - malformed earlier clues = unknown session
            known = False
        kept: dict[str, Any] | None = None
        for prior in priors:
            if not isinstance(prior, dict):
                continue
            if isinstance(prior.get("hw"), dict):
                pa, pb = (kept or {}).get("option_perm_id"), prior["hw"].get("option_perm_id")
                if _pos_id(pa) and _pos_id(pb) and pa != pb:
                    why.add(f"conflicting permIds {sorted([pa, pb])}")
                kept = _stronger_hw(kept, prior["hw"])
            if prior.get("had_send"):
                why.add("earlier clues: had_send")
            why |= {str(x) for x in prior.get("why") or []}
            refs |= {x for x in prior.get("refs") or [] if is_probe_ref(x)}
            ids |= {(x[0], x[1]) for x in prior.get("ids") or [] if isinstance(x, list) and len(x) == 2}
            cids |= {x for x in prior.get("client_ids") or [] if type(x) is int}
            cons |= {x for x in prior.get("con_ids") or [] if _pos_id(x)}
            for k in ("first_at", "last_at"):
                t = _utc_or_none(prior.get(k))
                if t is not None:
                    stamps.append(t)
            if type(prior.get("session")) is str:
                session = prior["session"]
            elif prior.get("refs"):
                known = False            # an earlier unknown session stays unknown
        if _pos_id(side.get("option_perm_id")):
            why.add(f".hw permId {side['option_perm_id']}")
            kp = (kept or {}).get("option_perm_id")
            if _pos_id(kp) and kp != side["option_perm_id"]:
                why.add(f"conflicting permIds {sorted([kp, side['option_perm_id']])}: the freeze stays")
        if side.get("option_sent_ever") is True:
            why.add(".hw sent_ever")
        if side.get("option_probe_state") in ("sent", "open", "closed"):
            why.add(f".hw state {side['option_probe_state']}")
        if _pos_id(lane.get("perm_id")) or lane.get("sent_ever") is True:
            why.add("the lane shows a permId or a send")
        hc = side.get("option_close")
        if isinstance(hc, dict) and _pos_id(hc.get("perm_id")):
            why.add(f".hw close permId {hc['perm_id']}")
        if _pos_id(side.get("option_order_id")) and type(side.get("option_client_id")) is int:
            ids.add((side["option_order_id"], side["option_client_id"]))
        if type(side.get("option_client_id")) is int:
            cids.add(side["option_client_id"])
        rec = side.get("option_record")
        if isinstance(rec, dict):
            if is_probe_ref(rec.get("ref")):
                refs.add(rec["ref"])
            for k in ("long_con_id", "short_con_id"):
                try:
                    if int(rec.get(k)) > 0:
                        cons.add(int(rec.get(k)))
                except (TypeError, ValueError):
                    pass
            if type(rec.get("session")) is str:
                session = rec["session"]
            if _utc_or_none(rec.get("at")):
                stamps.append(_utc_or_none(rec["at"]))  # type: ignore[arg-type]
        for x in side.get("sends") or []:
            if not isinstance(x, dict) or not is_probe_ref(x.get("ref")):
                continue
            refs.add(x["ref"])
            if type(x.get("client_id")) is int and x.get("kind") == "send":
                cids.add(x["client_id"])
            if _pos_id(x.get("con_id")):
                cons.add(x["con_id"])
            t = _utc_or_none(x.get("at"))
            if t is None:
                known = False            # an unparseable send timestamp = unknown session
            else:
                stamps.append(t)
        def stamp(v: Any) -> None:
            t = _utc_or_none(v)
            if t is not None and t != clear_at:          # never this clear's own synthetic rows
                stamps.append(t)

        for t in ("quarantine", "entry_intents"):
            q = "client_order_id, client_id, con_id, at" if t == "quarantine" else "client_order_id, 0, 0, at"
            for ref, cid, con, when in db.execute(f"SELECT {q} FROM {t} WHERE resolved_at IS NULL"):
                if is_probe_ref(ref):
                    refs.add(ref)
                    if t == "quarantine" and cid:
                        cids.add(int(cid))
                    if _pos_id(con):
                        cons.add(int(con))
                    stamp(when)
        for ref, cid, oid, perm, when in db.execute(
                "SELECT client_order_id, client_id, order_id, perm_id, submitted_at FROM orders"):
            if is_probe_ref(ref):
                refs.add(ref)
                if type(cid) is int and cid > 0:
                    cids.add(cid)
                    if _pos_id(oid):
                        ids.add((oid, cid))
                if _pos_id(perm):
                    why.add(f"orders permId for {ref}")
                stamp(when)
        for label, when in db.execute("SELECT label, at FROM option_probe_log"):
            head = str(label).split(" ", 1)[0]
            if is_probe_ref(head):
                if head in refs:                         # a log row names no new ref (old tickets)
                    stamp(when)
                if " -> sent" in str(label) or " -> open" in str(label):
                    why.add(f"log: {head} sent / open")
        first = min(stamps) if stamps else None
        last = max(stamps) if stamps else None
        if first is not None and session is None and _ny_session(first) == _ny_session(last):  # type: ignore[arg-type]
            session = _ny_session(first)
        if not known or first is None:
            session = None
        return {"had_send": bool(why), "why": sorted(why), "refs": sorted(refs),
                "ids": sorted([list(x) for x in ids]), "client_ids": sorted(cids), "con_ids": sorted(cons),
                "hw": _stronger_hw(kept, {k: side[k] for k in HW_EVIDENCE_KEYS if k in side}) if side or kept
                else None,
                "first_at": None if first is None else first.isoformat(),
                "last_at": None if last is None else last.isoformat(), "session": session}

    @staticmethod
    def _merge_lane_ids(lane: dict[str, Any], side: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """B6 at clear_rollback: the open's orderId / clientId / permId / sent_ever never go
        backwards. For the same recorded ref an id bound on either side is kept (the lane is
        re-validated by option_probe.load); two different values for one id = conflict."""
        from stock_agent.ibkr import option_probe

        rec = side.get("option_record")
        if lane["record"] is None or not isinstance(rec, dict) or rec.get("ref") != lane["record"]["ref"]:
            return lane, False
        conflict, new = False, dict(lane)
        hw_oid, hw_pid = side.get("option_order_id"), side.get("option_perm_id")
        hw_cid = side.get("option_client_id")
        if _pos_id(hw_oid) and type(hw_cid) is int and hw_cid >= 0:
            if lane["order_id"] is None:
                new.update(order_id=hw_oid, client_id=hw_cid)
            elif (lane["order_id"], lane["client_id"]) != (hw_oid, hw_cid):
                conflict = True
        if _pos_id(hw_pid):
            if lane["perm_id"] is None:
                new["perm_id"] = hw_pid
            elif lane["perm_id"] != hw_pid:
                conflict = True
        new["sent_ever"] = bool(lane["sent_ever"] or side.get("option_sent_ever") is True)
        try:
            return option_probe.load(option_probe.dump(new)), conflict
        except ValueError:            # the merged ids do not fit the lane status: keep it, hold
            return lane, True

    def _merge_placed(self, db: Any, side: dict[str, Any], close: dict[str, Any] | None) -> str | None:
        """The placed-at stamp never goes backwards: for the merged close, the earliest stamp
        either side holds for that same ref."""
        if close is None:
            return None
        got = []
        try:
            db_close, db_at = self._lane_close(db), self._close_placed_at(db)
        except Exception:  # noqa: BLE001
            db_close, db_at = None, None
        try:
            hw_close = load_close(side.get("option_close"))
        except Exception:  # noqa: BLE001
            hw_close = None
        hw_at = side.get("option_close_placed_at")
        for c, v in ((db_close, db_at), (hw_close, hw_at)):
            if c is not None and c["ref"] == close["ref"] and _utc_or_none(v) is not None:
                got.append(v)
        return min(got, key=lambda v: _utc_or_none(v)) if got else None  # type: ignore[arg-type,return-value]

    def _merge_close(self, db: Any, side: dict[str, Any], by: str,
                     at: datetime) -> tuple[dict[str, Any] | None, bool]:
        """B6 at clear_rollback: the close record never goes backwards. The sidecar is never
        behind the DB, so its close record wins; for the same ref an unfinished status on
        either side wins over terminal (the lock stays), tries keep the higher count of the
        same session and an id bound on either side is kept. Two different ids for one
        order, or an unfinished close, = conflict (lane hold)."""
        try:
            db_close = self._lane_close(db)
        except Exception:  # noqa: BLE001 - unreadable = only the sidecar's copy counts
            r = db.execute("SELECT close FROM option_probe WHERE id=1").fetchone()
            db.execute("INSERT INTO option_probe_log (label, state, at) VALUES (?,?,?)",
                       (f"operator {by} clear_rollback: unreadable close replaced", repr(r), at.isoformat()))
            db_close = None
        try:
            hw_close = load_close(side.get("option_close"))
        except Exception:  # noqa: BLE001
            hw_close = None
        conflict = False
        close = hw_close or db_close
        if hw_close and db_close and hw_close["ref"] == db_close["ref"]:
            close = dict(hw_close)
            if hw_close["status"] in CLOSE_DONE and db_close["status"] not in CLOSE_DONE:
                close["status"] = db_close["status"]
            if hw_close["session"] == db_close["session"]:
                close["tries"] = max(hw_close["tries"], db_close["tries"])
            conflict |= (hw_close["order_id"], hw_close["client_id"]) != (db_close["order_id"], db_close["client_id"])
            a, b = hw_close["perm_id"], db_close["perm_id"]
            conflict |= bool(a and b and a != b)
            close["perm_id"] = a or b
            if close["perm_id"] is not None and close["status"] in ("pending_send", "cleared"):
                close["status"] = "working"             # a bound permId = it reached IBKR (round 4 rule)
                conflict = True
        conflict |= close is not None and close["status"] == "pending_send"
        return close, conflict

    def option_probe_state(self) -> dict[str, Any]:
        """Read-only: the lane plus used / locked, the bound permId and the rollback reason."""
        return _clamped(self._db, self.fence_rollback())  # type: ignore[attr-defined]

    def option_probe_boot(self, *, at: datetime) -> dict[str, Any]:
        """Call once at process start, before any option order is considered: the orderId
        and the close record are read back (raises if malformed); a pending_send open left
        by a previous process is ambiguous (W9/O2b) and becomes hold, and so does an open
        lane whose close is pending_send (L2: placeOrder may have run); durably (DB +
        sidecar). Returns the lane view."""
        from stock_agent.ibkr import option_probe

        with self._lock:  # type: ignore[attr-defined]
            db = self._db  # type: ignore[attr-defined]
            db.execute("BEGIN IMMEDIATE")
            try:
                lane, used, locked = self._lane_row(db)
                close = self._lane_close(db)
                held = option_probe.on_load(lane)
                why = "pending_send -> hold (ambiguous)"
                if held["status"] == "open" and close is not None and close["status"] == "pending_send":
                    held = option_probe.transition(held, "hold", ref=held["record"]["ref"])
                    why = f"open -> hold: close {close['ref']} is pending_send (ambiguous)"
                if held != lane:
                    self._lane_gate(db)
                    self._write_lane(db, held, used, locked, f"boot: {lane['record']['ref']} {why}", at)
                view = self._lane_view(db)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return view

    def consume_option_probe(self, o: Any, *, client_id: int, submitted_at: datetime, at: datetime,
                             ticket_rev: int, order_id: int) -> dict[str, Any]:
        """O2/X3 + B6: the option probe in ONE BEGIN IMMEDIATE (every handle and process
        waits, so a racing stock fence debit can never lose an update of the shared fence
        row): send gate (N4), lock check, W3 never-twice, option_probe.apply (ticket_rev, all
        19 keys, P1a clock, P1b all-in, stage 2, F6 day + cumulative debit on the SAME
        entry_fence row), the lane -> pending_send with its record, the orders id-map row
        (route = the BAG exchange: the M9a option marker) and the entry intent at the full
        all-in cost; P2a: the API ``order_id`` (ib.client.getReqId(), scoped to ``client_id``)
        is bound into the lane (option_probe.bind_order_id) in the SAME transaction, before
        placeOrder; the sidecar (fence, lane mirror and send identity) is fsynced before
        COMMIT. Any refusal rolls everything back (the ticket stays unconsumed)."""
        from stock_agent.ibkr import entry_fence, option_probe

        ref = getattr(o, "ref", "")
        if not option_probe.is_probe_ref(ref):
            raise entry_fence.FenceRefused(f"the option probe ref must be {option_probe.PROBE_REF_PREFIX}<12 hex>")
        entry_fence.check_probe_clock(o, at=at, submitted_at=submitted_at)
        if not _pos_id(order_id) or type(client_id) is not int or client_id < 0:
            raise ValueError("the pre-allocated orderId is a positive int and the clientId a non-negative int")
        with self._lock:  # type: ignore[attr-defined]
            db = self._db  # type: ignore[attr-defined]
            db.execute("BEGIN IMMEDIATE")
            try:
                self._send_gate(db)
                lane, used, locked = self._lane_row(db)
                if locked:
                    raise entry_fence.FenceRefused("the option probe is exhausted (locked after a rollback clear)")
                if db.execute("SELECT 1 FROM orders WHERE client_order_id=?", (ref,)).fetchone() or \
                        db.execute("SELECT 1 FROM entry_intents WHERE client_order_id=?", (ref,)).fetchone():
                    raise SendRefused(f"{ref} is already recorded as sent: never sent twice")
                fence, new_lane = option_probe.apply(self._fence_row(db), lane, o, ticket_rev=ticket_rev)
                new_lane = option_probe.bind_order_id(new_lane, ref=ref, order_id=order_id, client_id=client_id)
                text = entry_fence.dump(fence)
                db.execute("INSERT INTO entry_fence (id, state, at) VALUES (1,?,?)"
                           " ON CONFLICT(id) DO UPDATE SET state=excluded.state, at=excluded.at", (text, at.isoformat()))
                db.execute("INSERT INTO entry_fence_log (client_order_id, stage, cost, state, at) VALUES (?,?,?,?,?)",
                           (ref, o.stage, str(o.cost), text, at.isoformat()))
                self._write_lane(db, new_lane, 1, locked, f"consume {ref}", at, log=False)
                self._log_send(db, "fence", ref, at=at, side="buy", symbol=o.underlying,
                               con_id=int(o.long_con_id or 0), qty=1, cost=o.cost)
                fee = o.cost - o.limit * option_probe.MULTIPLIER
                db.execute("INSERT INTO orders (client_order_id, client_id, submitted_at, qty, fee_cap, route, order_id)"
                           " VALUES (?,?,?,?,?,?,?)", (ref, int(client_id), submitted_at.isoformat(), 1.0, float(fee),
                                                       o.exchange, order_id))
                db.execute("INSERT INTO entry_intents (client_order_id, cost, margin, at) VALUES (?,?,?,?)",
                           (ref, str(o.cost), str(o.cost), at.isoformat()))
                seq = self._log_send(db, "send", ref, at=submitted_at, client_id=int(client_id), side="buy",
                                     symbol=o.underlying, con_id=int(o.long_con_id or 0), qty=1,
                                     extra={"route": o.exchange, "option_probe": True})
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return {"ref": ref, "record": dict(new_lane["record"]), "lane": new_lane, "seq": seq}

    def mark_not_sent_recheck_failed(self, ref: str, *, at: datetime, why: str) -> dict[str, Any]:
        """O2c: ONLY for a synchronous recheck that failed BEFORE placeOrder was called. The
        lane (DB + sidecar) moves pending_send -> not_sent_recheck_failed and the entry intent
        is resolved (reason not_sent_recheck_failed) in one transaction; the F6 debit stays
        spent and the orders row stays (never sent twice)."""
        from stock_agent.ibkr import option_probe

        if not str(why or "").strip():
            raise ValueError("a recheck failure needs its reason")
        with self._lock:  # type: ignore[attr-defined]
            db = self._db  # type: ignore[attr-defined]
            db.execute("BEGIN IMMEDIATE")
            try:
                self._lane_gate(db)
                lane, used, locked = self._lane_row(db)
                new = option_probe.transition(lane, "not_sent_recheck_failed", ref=ref)
                db.execute("UPDATE entry_intents SET resolved_by=?, resolved_at=? WHERE client_order_id=?"
                           " AND resolved_at IS NULL", (f"not_sent_recheck_failed: {why}", at.isoformat(), ref))
                self._write_lane(db, new, used, locked, f"{ref} not_sent_recheck_failed: {why}", at)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return new

    def option_probe_transition(self, ref: str, to: str, *, at: datetime, perm_id: int | None = None) -> dict[str, Any]:
        """A proven lane transition (sent / open / closed / hold) for the recorded ref, DB +
        sidecar in one transaction; the permId is bound once (also on the orders row). The
        orderId was bound at consume (sent refuses an unbound lane). Hold keeps the entry intent unresolved (M9a) until broker proof or the audited clear.
        Returns the lane view (with close)."""
        from stock_agent.ibkr import option_probe

        if to not in ("sent", "open", "closed", "hold"):
            raise ValueError("option_probe_transition is for sent / open / closed / hold "
                             "(a pre-socket failure uses mark_not_sent_recheck_failed)")
        with self._lock:  # type: ignore[attr-defined]
            db = self._db  # type: ignore[attr-defined]
            db.execute("BEGIN IMMEDIATE")
            try:
                self._lane_gate(db)
                lane, used, locked = self._lane_row(db)
                new = option_probe.transition(lane, to, ref=ref, perm_id=perm_id)
                if perm_id is not None:
                    db.execute("UPDATE orders SET perm_id=? WHERE client_order_id=?", (int(perm_id), ref))
                if to in ("open", "closed"):
                    self._resolve_probe_intent(db, ref, f"option probe {to}", at)
                self._write_lane(db, new, used, locked, f"{ref} {lane['status']} -> {to}", at)
                view = self._lane_view(db)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return view

    # ------------------------------------------------------------------ durable close record (X1/B1, L1/L2)
    # One record at a time: {ref, client_id, order_id, perm_id, limit, status, tries, session}
    # with status pending_send -> working -> terminal (or pending_send -> cleared by the
    # audited route). order_id / client_id are bound at the intent, before placeOrder.
    # ``tries`` (1..CLOSE_TRIES_PER_SESSION) is the record's number in its NY session: the
    # first send and every reprice (cancel proven unfilled -> a new record) each count.
    def _write_close(self, db: Any, close: dict[str, Any], label: str, at: datetime, *, log: bool = True) -> None:
        text = json.dumps(load_close(dict(close)), sort_keys=True)          # validated
        if db.execute("UPDATE option_probe SET close=? WHERE id=1", (text,)).rowcount != 1:
            raise ValueError("no option probe lane to close")
        db.execute("INSERT INTO option_probe_log (label, state, at) VALUES (?,?,?)", (label, text, at.isoformat()))
        if log:
            self._log_send(db, "option", label, at=at)

    def _close_tx(self, fn: Any) -> dict[str, Any]:
        with self._lock:  # type: ignore[attr-defined]
            db = self._db  # type: ignore[attr-defined]
            db.execute("BEGIN IMMEDIATE")
            try:
                self._lane_gate(db)
                fn(db)
                view = self._lane_view(db)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return view

    @staticmethod
    def _next_try(c: dict[str, Any] | None, session: str) -> int:
        from stock_agent.ibkr.option_probe_hooks import CLOSE_TRIES_PER_SESSION

        if c is not None and c["session"] > session:
            raise ValueError("the close session moved backwards")
        n = (c["tries"] if c is not None and c["session"] == session else 0) + 1     # 1 on a new session
        if n > CLOSE_TRIES_PER_SESSION:
            raise ValueError(f"{CLOSE_TRIES_PER_SESSION} close tries recorded this session")
        return n

    @staticmethod
    def _close_args(ref: Any, limit: Any, session: Any, at: datetime) -> str:
        if type(ref) is not str or not ref.strip() or ref != ref.strip():
            raise ValueError("a close ref is a non-empty string")
        lim = _close_limit(limit)
        if type(session) is not str or session != _ny_session(at):
            raise ValueError("the close session is the NY date (YYYY-MM-DD) of the gateway clock")
        return lim

    def option_probe_close_intent(self, ref: str, *, limit: Any, session: str, order_id: int, client_id: int,
                                  at: datetime) -> dict[str, Any]:
        """A NEW close record, status pending_send, fsynced (sidecar) and COMMITted BEFORE
        placeOrder (the open consume's pattern): only while the lane is open, only when no
        close record exists or the current one is terminal / cleared (the caller proved it
        terminal-unfilled first: close_ladder_step), a ref never used before, and within
        the session's six records. P2a: the close's API ``order_id`` (getReqId) and its
        ``client_id`` are bound in the record here, before placeOrder. No order modify in
        this release: a reprice IS cancel -> a new record. ``session`` is the NY date of
        the gateway clock ``at``."""
        lim = self._close_args(ref, limit, session, at)
        if not _pos_id(order_id) or type(client_id) is not int or client_id < 0:
            raise ValueError("the close orderId is a positive int and its clientId a non-negative int")

        def fn(db: Any) -> None:
            lane, _, _ = self._lane_row(db)
            if lane["status"] != "open":
                raise ValueError(f"a close needs the option probe open (it is {lane['status']})")
            if ref == lane["record"]["ref"]:
                raise ValueError("a close ref is never the open ref")
            c = self._lane_close(db)
            if c is not None and c["status"] not in CLOSE_DONE:
                raise ValueError(f"close {c['ref']} is {c['status']}: a new close only after it is terminal")
            if c is not None and c["ref"] == ref or db.execute(
                    "SELECT 1 FROM option_probe_log WHERE substr(label, 1, ?) = ?",
                    (len(f"close intent {ref} "), f"close intent {ref} ")).fetchone():
                raise ValueError(f"close {ref} was already used: never sent twice")
            lane_ids = {(lane["order_id"], lane["client_id"])}
            used_ids = {(c["order_id"], c["client_id"])} if c is not None else set()
            if (order_id, client_id) in lane_ids | used_ids or db.execute(
                    "SELECT 1 FROM option_probe_log WHERE substr(label, 1, 13) = 'close intent ' AND label LIKE ?",
                    (f"% orderId {order_id} clientId {client_id}",)).fetchone():
                raise ValueError("that orderId is already bound to another probe order: never reused")
            n = self._next_try(c, session)
            new = {"ref": ref, "client_id": client_id, "order_id": order_id, "perm_id": None, "limit": lim,
                   "status": "pending_send", "tries": n, "session": session}
            db.execute("UPDATE option_probe SET close_placed_at=NULL WHERE id=1")   # before the mirror write
            self._write_close(db, new, f"close intent {ref} limit {lim} try {n} session {session} "
                              f"orderId {order_id} clientId {client_id}", at)
        return self._close_tx(fn)

    def option_probe_close_bind(self, ref: str, *, perm_id: int | None = None, at: datetime) -> dict[str, Any]:
        """placeOrder returned for the recorded close (or the broker reported it). With no
        permId the record STAYS pending_send (the hooks require perm_id None exactly for
        pending_send / cleared) and close_placed_at is stamped (lead ruling: the unproven
        placed-awaiting-permId transient, distinguishable from never-placed). With a
        positive permId it becomes working, bound once (a different value is refused) and
        the stamp is set if missing. The orderId was bound at the intent."""
        if perm_id is not None and not _pos_id(perm_id):
            raise ValueError("a permId is a positive int")

        def fn(db: Any) -> None:
            c = self._lane_close(db)
            if c is None or c["status"] in CLOSE_DONE or c["ref"] != ref:
                raise ValueError(f"no close in flight for {ref}")
            if perm_id is not None and c["perm_id"] not in (None, perm_id):
                raise ValueError("the close permId is already bound to a different value")
            if perm_id is not None and c["perm_id"] is None:
                lane, _, _ = self._lane_row(db)
                # S7: a broker permId belongs to one order: never the open's, a stock order's
                # or an earlier close's
                if perm_id == lane["perm_id"] or db.execute(
                        "SELECT 1 FROM orders WHERE perm_id=?", (perm_id,)).fetchone() or db.execute(
                        "SELECT 1 FROM option_probe_log WHERE substr(label, 1, 11) = 'close bind ' AND label LIKE ?",
                        (f"% permId {perm_id}",)).fetchone():
                    raise ValueError(f"permId {perm_id} is already bound to another order: never a close's")
            if self._close_placed_at(db) is None:
                db.execute("UPDATE option_probe SET close_placed_at=? WHERE id=1",
                           (at.astimezone(UTC).isoformat(),))
            if perm_id is None:
                self._write_close(db, c, f"close placed {ref} orderId {c['order_id']} permId "
                                  f"{c['perm_id'] or 'none'} (awaiting the broker permId)", at)
                return
            new = dict(c, status="working", perm_id=perm_id)
            self._write_close(db, new, f"close bind {ref} orderId {new['order_id']} permId {new['perm_id']}", at)
        return self._close_tx(fn)

    def option_probe_close_terminal(self, ref: str, *, at: datetime, filled: bool, evidence: Any) -> dict[str, Any]:
        """The recorded close is broker-terminal, proven by minted ``evidence``
        (option_probe_hooks.close_evidence_from_trade, passed through, never built here):
        filled=False needs hooks.close_unfilled_problem == '' and persists
        "terminal_unfilled" (C3-1: durable on day 1, so a later session may send a fresh
        close after the Gateway's midnight reset); filled=True needs
        hooks.close_filled_problem == '' and persists "terminal" with the lane -> closed in
        the same transaction. The record stays, so its identity is still recognised."""
        from stock_agent.ibkr import option_probe
        from stock_agent.ibkr import option_probe_hooks as hooks

        if type(filled) is not bool:
            raise ValueError("filled is a bool")

        def fn(db: Any) -> None:
            lane, used, locked = self._lane_row(db)
            c = self._lane_close(db)
            if c is None or c["status"] in CLOSE_DONE or c["ref"] != ref:
                raise ValueError(f"no close in flight for {ref}")
            if c["status"] != "working" or c["perm_id"] is None:
                # S5: a pending_send close (or one the broker never confirmed) may be live but
                # unseen; only the audited close_clear resolves it, never a terminal
                raise ValueError(f"close {ref} is {c['status']} with permId {c['perm_id'] or 'none'}: terminal "
                                 "needs a working close with its broker permId bound (else close_clear)")
            bad = (hooks.close_filled_problem if filled else hooks.close_unfilled_problem)(lane, c, evidence)
            if bad:
                raise ValueError(f"close {ref} terminal refused: {bad}")
            label = f"close terminal {ref} permId {c['perm_id']} " + ("filled" if filled else "unfilled")
            if filled:
                new_lane = option_probe.transition(lane, "closed", ref=lane["record"]["ref"])
                self._resolve_probe_intent(db, lane["record"]["ref"], f"option probe closed by {ref}", at)
                self._write_close(db, dict(c, status="terminal"), label, at, log=False)
                self._write_lane(db, new_lane, used, locked, f"{label}: {lane['status']} -> closed", at)
            else:
                self._write_close(db, dict(c, status="terminal_unfilled"), label, at)
        return self._close_tx(fn)

    def option_probe_close_clear(self, ref: str, *, proof: Any, at: datetime) -> dict[str, Any]:
        """The audited route for an ambiguous close (pending_send at boot, lane in hold, no
        permId): ``proof`` is a minted hooks.CloseClearProof (two same-NY-session reads >= 30
        s apart: nothing open / completed / executed for the close ref, ids or legs, and the
        positions EXACTLY the journal's +1/-1; passed through, never built here). The store
        also requires the sidecar mirror's close to be the same pending_send record with no
        permId (C3-5: a DB rollback cannot hide a bound permId). The record goes "cleared"
        (hooks.cleared_close_record re-verifies; ids kept, the try stays counted); the lane
        stays hold until its own proven transition. Audit row = proof.audit()."""
        from stock_agent.ibkr import option_probe_hooks as hooks

        if type(proof) is not hooks.CloseClearProof:
            raise ValueError("the close clear needs a minted CloseClearProof (close_clear_proof), never a dict")

        def fn(db: Any) -> None:
            lane, _, _ = self._lane_row(db)
            c = self._lane_close(db)
            if c is None or c["ref"] != ref or c["status"] != "pending_send" or lane["status"] != "hold":
                raise ValueError("only a pending_send close with the lane on hold is cleared this way")
            if c["perm_id"] is not None:
                raise ValueError("the close has a permId: it was sent (use its broker status)")
            side = self._hw_for_clear("the close clear")
            try:
                hw_close = load_close(side.get("option_close"))
            except Exception as e:  # noqa: BLE001
                raise ValueError("the high-water close record is unreadable: close clear refused") from e
            if hw_close != c:
                raise ValueError("the high-water close record differs from the DB (a bound permId, another "
                                 "status or another ref): close clear refused")
            if side.get("option_close_placed_at") != self._close_placed_at(db):
                raise ValueError("the high-water close placed-at stamp differs from the DB: close clear refused")
            # Q1: the STORED stamp (never the proof's own); a placed close needs read 1 >= 120 s
            # after it and is audited close_clear_placed_api_proven (hooks.cleared_close_record)
            new = hooks.cleared_close_record(lane, c, proof, placed_at=self._close_placed_at(db))
            audit = " ".join(f"{k}={v}" for k, v in proof.audit().items())
            self._write_close(db, new, f"close clear {ref} orderId {c['order_id']} clientId {c['client_id']}: "
                              f"{audit}", at)
        return self._close_tx(fn)

    def _hw_for_clear(self, what: str) -> dict[str, Any]:
        """The sidecar as read inside the caller's IMMEDIATE transaction; missing, unknown or
        unreadable = the clear is refused."""
        try:
            side = self._read_hw()
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"the high-water mirror is unreadable ({type(e).__name__}): {what} refused") from e
        if side is None or side.get("unknown"):
            raise ValueError(f"no readable high-water mirror: {what} refused")
        return side

    def option_probe_operator(self, *, by: str, at: datetime, approve: dict[str, Any] | None = None,
                              revoke: bool = False, clear_no_send: Any = None, unfreeze: Any = None) -> dict[str, Any]:
        """approve-option-probe / revoke-option-probe / the X3a audited clear / the U1
        unfreeze, one BEGIN IMMEDIATE each under the same lock as the stock fence, logged with
        who. Refused while rolled back; approve refused once the lane is locked.

        clear_no_send = a minted hooks.ClearProof (same-NY-session, API-proven) or
        hooks.ManualClearProof (later session, owner-attested), passed to
        option_probe.operator_action (the pure layer checks it and that the lane is hold).
        Before that the store requires perm_id None and sent_ever False in BOTH the DB lane
        and the sidecar mirror (missing / unreadable / mismatched = refused). The outcome:
        cleared_no_send (terminal: the probe's entry intent and quarantine resolve, M9a
        lifts, the debit stays spent, never re-armed) or, for an attested trade,
        manual_reconcile (LIVE: M9a kept, stage change refused, no tool exit). The audit row
        carries proof.audit() including clear_kind.

        unfreeze = a minted hooks.UnfreezeProof (U1), the only action a frozen lane accepts:
        see _unfreeze."""
        from stock_agent.ibkr import option_probe

        if not str(by or "").strip():
            raise ValueError("an operator name is required for an option probe action")
        with self._lock:  # type: ignore[attr-defined]
            db = self._db  # type: ignore[attr-defined]
            db.execute("BEGIN IMMEDIATE")
            try:
                self._lane_gate(db)
                lane, used, locked = self._lane_row(db)
                if approve is not None and locked:
                    raise ValueError("the option probe is exhausted (locked after a rollback clear): no new ticket")
                if self._lane_frozen(db):
                    if unfreeze is None or revoke or approve is not None or clear_no_send is not None:
                        raise ValueError("the option probe lane is frozen after a rollback clear: only the audited "
                                         "account-wide unfreeze is accepted")
                    view = self._unfreeze(db, lane, used, by, unfreeze, at)
                    db.execute("COMMIT")
                    return view
                if unfreeze is not None:
                    raise ValueError("the option probe lane is not frozen")
                if clear_no_send is not None:
                    self._never_sent(db, lane)          # X3a: DB lane AND sidecar mirror, before the pure check
                new = option_probe.operator_action(lane, approve=approve, revoke=revoke, clear_no_send=clear_no_send)
                label = f"operator {by} option probe " + ("approve" if approve is not None else
                                                          "revoke" if revoke else new["status"])
                if clear_no_send is not None:
                    r = lane["record"]
                    audit = " ".join(f"{k}={v}" for k, v in clear_no_send.audit().items())
                    label += (f" {r['ref']} orderId {lane['order_id']} clientId {lane['client_id']} legs "
                              f"{r['long_con_id']}/{r['short_con_id']}: {audit}")
                    if new["status"] == "cleared_no_send":       # manual_reconcile keeps M9a
                        for table in ("entry_intents", "quarantine"):
                            db.execute(f"UPDATE {table} SET resolved_by=?, resolved_at=? WHERE client_order_id=?"
                                       " AND resolved_at IS NULL", (label, at.isoformat(), r["ref"]))
                self._write_lane(db, new, used, locked, label, at)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return new

    @classmethod
    def _unfreeze_view(cls, db: Any, lane: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None,
                                                                    str | None, int | None]:
        """S-R4-1: (hooks hw_view, NY session, earliest timestamp = the hooks' ``after``, latest
        timestamp, clientId to evict) for the U1
        unfreeze from the lane record or, without one, the durable frozen clues. Raises on
        had_send or conflicting clues (two refs, two clientIds / id pairs, > 2 conIds)."""
        clues = cls._frozen_clues(db)
        if clues is not None and clues["had_send"]:
            raise ValueError(f"the frozen clues show the probe reached IBKR ({'; '.join(clues['why'])}): the "
                             "unfreeze is refused (resolve it by its lifecycle or the manual route)")
        rec = lane["record"]
        if rec is not None:
            def con(k: str) -> int | None:
                try:
                    v = int(rec[k])
                except (KeyError, TypeError, ValueError):
                    raise ValueError("the option record legs are malformed: the unfreeze is refused") from None
                return v if v > 0 else None
            oid = lane["order_id"] if _pos_id(lane["order_id"]) else None
            cid = lane["client_id"] if oid is not None and type(lane["client_id"]) is int else None
            view = {"ref": rec.get("ref"), "order_id": oid, "client_id": cid,
                    "long_con_id": con("long_con_id"), "short_con_id": con("short_con_id")}
            ts = [t for t in (_utc_or_none(rec.get("at")),
                              *(_utc_or_none((clues or {}).get(k)) for k in ("first_at", "last_at"))) if t]
            return view, rec.get("session") if type(rec.get("session")) is str else None, \
                min(ts).isoformat() if ts else None, max(ts).isoformat() if ts else None, cid
        if clues is None:
            return None, None, None, None, None      # frozen before clues existed = unknown session
        refs, ids, cids, cons = clues["refs"], clues["ids"], clues["client_ids"], clues["con_ids"]
        cids_all = set(cids) | {x[1] for x in ids}
        if len(refs) > 1 or len(ids) > 1 or len(cids_all) > 1 or len(cons) > 2:
            raise ValueError(f"the frozen clues conflict (refs {refs}, ids {ids}, clientIds {sorted(cids_all)}, "
                             f"conIds {cons}): the API unfreeze is refused")
        oid, cid = (ids[0][0], ids[0][1]) if ids else (None, None)
        legs = list(cons) + [None] * (2 - len(cons))
        view = {"ref": refs[0] if refs else None, "order_id": oid, "client_id": cid,
                "long_con_id": legs[0], "short_con_id": legs[1]}
        if all(v is None for v in view.values()):
            view = None
        return view, clues["session"], clues["first_at"], clues["last_at"], next(iter(cids_all)) if cids_all else None

    def option_probe_unfreeze_view(self) -> dict[str, Any]:
        """For the operator tool, before minting the U1 reads: {"hw_view", "session",
        "after", "last_at", "evict_client_id"} exactly as _unfreeze will check them (read 1
        must also be >= last_at) (raises on had_send
        or conflicting clues)."""
        with self._lock:  # type: ignore[attr-defined]
            db = self._db  # type: ignore[attr-defined]
            lane, _, _ = self._lane_row(db)
            view, session, after, last, cid = self._unfreeze_view(db, lane)
        return {"hw_view": view, "session": session, "after": after, "last_at": last, "evict_client_id": cid}

    def _unfreeze(self, db: Any, lane: dict[str, Any], used: int, by: str, proof: Any, at: datetime) -> dict[str, Any]:
        """U1 (lead, 3 Dec): ``proof`` is a minted hooks.UnfreezeProof (two all-client reads
        >= 30 s apart on a fresh connection: no option-probe orderRef open / completed /
        executed, zero option positions account-wide, nothing for what the sidecar names).
        The sidecar is read inside this transaction (missing / unreadable = refused) and
        must not show a permId or a send. The proof's view is the lane record or, without
        one, the durable frozen clues kept by the rollback clear (S-R4-1: had_send or
        conflicting clues refuse; a known clientId must be the evicted one). S-R4-2: both
        reads in the probe's proven NY session after its latest timestamp, else refused
        (the owner-attested manual unfreeze is the later / unknown-session route). Outcome, one transaction: every unresolved
        option-probe ref in entry_intents and quarantine resolved (M9a lifts); a record the
        sidecar (or the lane) names becomes terminal cleared_no_send, else the lane stays
        idle; locked = 1, no ticket (debit spent, no replacement); frozen = 0."""
        from stock_agent.ibkr import option_probe
        from stock_agent.ibkr import option_probe_hooks as hooks
        from stock_agent.ibkr.option_probe import is_probe_ref

        if type(proof) not in (hooks.UnfreezeProof, hooks.ManualUnfreezeProof):
            raise ValueError("the unfreeze needs a minted UnfreezeProof (unfreeze_proof) or ManualUnfreezeProof "
                             "(manual_unfreeze_proof), never a dict")
        manual = type(proof) is hooks.ManualUnfreezeProof
        side = self._hw_for_clear("the unfreeze")
        if side.get("option_perm_id", 0) not in (0, None) or side.get("option_sent_ever", False) is not False \
                or lane["perm_id"] is not None or lane["sent_ever"]:
            raise ValueError("the high-water mirror or the lane shows a broker permId or a send: the probe reached "
                             "IBKR; the unfreeze is refused (resolve it by its lifecycle)")
        view, session, first_at, last_at, cid_known = self._unfreeze_view(db, lane)
        rec = lane["record"]
        oid = None if view is None else view["order_id"]
        cid = None if view is None else view["client_id"]
        # S-R4-2 (hooks bb99af5): API-only = both reads in the probe's proven NY session,
        # read 1 >= its latest recorded timestamp; unknown / later session = manual only
        bad = hooks.unfreeze_proof_problem(view, proof, session=session, after=first_at)
        if bad:
            raise ValueError(f"the unfreeze is refused: {bad}")
        r1 = _utc_or_none(proof.reads[0].at) if proof.reads else None
        if last_at is not None and (r1 is None or r1 < _utc_or_none(last_at)):  # type: ignore[operator]
            raise ValueError(f"the unfreeze read 1 must be at or after the probe's latest recorded timestamp {last_at}")
        if cid_known is not None and proof.evicted_client_id != cid_known:
            raise ValueError(f"Way 2: the tool must first connect on clientId {cid_known} (evicting any lingering "
                             "socket) before read 1")
        trade = manual and proof.finding == "trade"
        outcome = ("frozen_attested_trade" if rec is None else "manual_reconcile") if trade else "cleared_no_send"
        audit = " ".join(f"{k}={v}" for k, v in proof.audit().items())
        label = (f"operator {by} option probe {'manual ' if manual else ''}unfreeze (U1) "
                 f"{view['ref'] if view else 'no record'} session {session} -> {outcome}"
                 f": {audit}; clues {json.dumps(self._frozen_clues(db), sort_keys=True)}")
        if trade and rec is None:
            # the owner attests a trade but no option record is provable: committed durably
            # (audit row, had_send in the clues, frozen = 1, M9a kept) so no later no_trade
            # unfreeze can lift it; reconciled by hand, no tool exit
            c = self._frozen_clues(db) or {"had_send": False, "why": [], "refs": [], "ids": [], "client_ids": [],
                                           "con_ids": [], "first_at": None, "last_at": None, "session": None,
                                           "hw": None}
            c = dict(c, had_send=True, why=sorted({*c["why"], "owner attested trade"}))
            db.execute("UPDATE option_probe SET frozen_clues=? WHERE id=1", (json.dumps(c, sort_keys=True),))
            self._write_lane(db, dict(lane), used, 1, f"{label}; stays FROZEN, M9a kept", at)
            view = _clamped(db, None)                      # S1: frozen = hold, no ticket
            view.pop("rolled_back")                        # == option_probe_state() minus its state-only key
            return view
        new = dict(lane, ticket=None)
        if rec is not None:
            new = option_probe.load(option_probe.dump(dict(
                new, record=rec, status=outcome, order_id=oid, client_id=cid, perm_id=None,
                sent_ever=False, history=[*lane["history"], dict(rec, outcome=outcome, **proof.audit())])))
        refs = set() if trade else {      # an attested trade keeps M9a (manual_reconcile)
            r[0] for t in ("entry_intents", "quarantine")
            for r in db.execute(f"SELECT client_order_id FROM {t} WHERE resolved_at IS NULL") if is_probe_ref(r[0])}
        for ref in sorted(refs):
            for table in ("entry_intents", "quarantine"):
                db.execute(f"UPDATE {table} SET resolved_by=?, resolved_at=? WHERE client_order_id=?"
                           " AND resolved_at IS NULL", (label, at.isoformat(), ref))
        db.execute("UPDATE option_probe SET frozen=0, frozen_clues=NULL WHERE id=1")
        self._write_lane(db, new, used, 1, f"{label}; released {sorted(refs)}", at)
        return self._lane_view(db)

    def _never_sent(self, db: Any, lane: dict[str, Any]) -> None:
        """X3a store precondition: perm_id None and sent_ever False in BOTH the DB lane and
        the sidecar mirror (missing / unreadable / mismatched sidecar = refused), and the
        audit log never recorded the ref sent / open. A pre-allocated orderId is allowed."""
        if lane["record"] is None:
            raise ValueError("only a held option probe can be cleared")
        ref = lane["record"]["ref"]
        if lane["perm_id"] is not None or lane["sent_ever"] is not False:
            raise ValueError(f"{ref} has a broker-confirmed permId or was sent: it resolves through its broker "
                             "lifecycle, not clear_no_send")
        try:
            side = self._read_hw()
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"the high-water mirror is unreadable ({type(e).__name__}): clear_no_send refused") from e
        if side is None or side.get("unknown"):
            raise ValueError("no readable high-water mirror: clear_no_send refused")
        rec = side.get("option_record")
        if side.get("option_perm_id", 0) != 0 or side.get("option_sent_ever", False) is not False \
                or not isinstance(rec, dict) or rec.get("ref") != ref:
            raise ValueError(f"the high-water mirror shows {ref} with a permId or sent (or another record): "
                             "clear_no_send refused")
        if db.execute("SELECT 1 FROM option_probe_log WHERE substr(label, 1, ?) = ? AND (label LIKE '% -> sent%'"
                      " OR label LIKE '% -> open%')", (len(ref) + 1, f"{ref} ")).fetchone():
            raise ValueError(f"{ref} was recorded sent / open: it resolves through its broker lifecycle, "
                             "not clear_no_send")

    def _clean_boundary(self, db: Any, by: str, decl: dict[str, Any], action: dict[str, Any],
                        at: datetime) -> dict[str, Any]:
        need = ("resubmit_off", "no_queued_orders", "session_reconciled")
        if action or any(decl.get(k) is not True for k in need) or set(decl) - set(need):
            raise ValueError(f"a clean-boundary declaration is exactly {list(need)} all true, on its own")
        from stock_agent.ibkr.option_probe import is_probe_ref

        # S3: the option probe's identity is not released by a clean boundary (only by its
        # own proven transitions or its audited clear)
        refs = [r[0] for r in db.execute("SELECT client_order_id FROM quarantine WHERE resolved_at IS NULL")
                if not is_probe_ref(r[0])]
        why = f"operator {by} clean boundary ({', '.join(need)})"
        for ref in refs:
            db.execute("UPDATE quarantine SET resolved_by=?, resolved_at=? WHERE client_order_id=? AND resolved_at IS"
                       " NULL", (why, at.isoformat(), ref))
        for ref in refs:
            for table in ("sell_intents", "entry_intents"):
                db.execute(f"UPDATE {table} SET resolved_by=?, resolved_at=? WHERE client_order_id=?"
                           " AND resolved_at IS NULL", (why, at.isoformat(), ref))
        new = self._fence_row(db)
        self._write_fence(db, new, f"{why}: {len(refs)} released", at)
        return new


BUSY_TIMEOUT_S = 0.2


class SqliteOrderStore(_PermissionLatch, _RouteLatch, _ForeignLatch, _EntryIntents, _EntryFence):
    def __init__(self, path: str | Path = ":memory:") -> None:
        self.persistent = str(path) != ":memory:"
        if self.persistent:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            self._hw = Path(str(path) + ".hw")     # T2(b) high-water sidecar, outside the DB
        # S1: a locked DB refuses within BUSY_TIMEOUT_S instead of sqlite's default 5 s, so
        # entry bookkeeping can never stall the event loop that exits and stops run on
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None,
                                   timeout=BUSY_TIMEOUT_S)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(_SCHEMA)
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(orders)")}
        for col, typ in (("qty", "REAL"), ("fee_cap", "REAL"), ("route", "TEXT")):
            if col not in cols:  # forward migration of an existing id map
                self._db.execute(f"ALTER TABLE orders ADD COLUMN {col} {typ}")
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(option_probe)")}
        for col, typ in (("close", "TEXT"), ("frozen", "INTEGER NOT NULL DEFAULT 0"), ("close_placed_at", "TEXT"),
                         ("frozen_clues", "TEXT")):
            if col not in cols:
                self._db.execute(f"ALTER TABLE option_probe ADD COLUMN {col} {typ}")
        self._lock = threading.Lock()

    def close(self) -> None:
        self._db.close()

    def storage_probe(self) -> None:
        """U2: raises unless the DB takes a real write now and the sidecar directory takes an
        fsynced file (read-only file / directory, locked DB, full disk)."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("INSERT OR REPLACE INTO adapter_state (key, value, at) VALUES (?,?,?)",
                                 ("__write_probe__", "1", datetime.now(UTC).isoformat()))
            finally:
                self._db.execute("ROLLBACK")
        probe = Path(str(self._hw) + ".probe")
        fd = os.open(str(probe), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, b"1")
            os.fsync(fd)
        finally:
            os.close(fd)
            probe.unlink(missing_ok=True)

    def write_probe(self) -> None:
        """T1: raises when the file cannot take a write now (locked / read-only); N4:
        SendRefused while rolled back or the whole account is quarantined."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("INSERT OR REPLACE INTO adapter_state (key, value, at) VALUES (?,?,?)",
                                 ("__write_probe__", "1", datetime.now(UTC).isoformat()))
                if why := self._rollback_reason(self._db):
                    raise SendRefused(f"{why}; no orders until an operator clear_rollback")
                if self._db.execute("SELECT 1 FROM quarantine WHERE client_order_id=? AND resolved_at IS NULL",
                                    (WHOLE_ACCOUNT,)).fetchone():
                    raise SendRefused("orders sent before a rollback are unknown (quarantined): no orders "
                                      "until an operator clean-boundary declaration")
            finally:
                self._db.execute("ROLLBACK")

    def record_intent(self, client_order_id: str, *, client_id: int, submitted_at: datetime,
                      qty: float | None = None, fee_cap: float | None = None, route: str | None = None) -> None:
        if not client_order_id:
            raise ValueError("client_order_id is required")
        at = submitted_at if submitted_at.tzinfo else submitted_at.replace(tzinfo=UTC)
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO orders (client_order_id, client_id, submitted_at, qty, fee_cap,"
                             " route) VALUES (?,?,?,?,?,?)",
                             (client_order_id, int(client_id), at.isoformat(), None if qty is None else float(qty),
                              None if fee_cap is None else float(fee_cap), route))

    def record_send(self, client_order_id: str, *, client_id: int, submitted_at: datetime, qty: float | None = None,
                    sell: tuple[str, Any, int] | None = None, symbol: str = "", con_id: int = 0) -> None:
        """S5: the id-map row and (for a sell) its durable reservation in ONE transaction,
        immediately before the socket write: either both are saved or neither (and then
        nothing is sent, so there is nothing to release). N4/N6: refused (SendRefused) while
        rolled back or quarantined; its sequence and identity reach the fsynced sidecar
        before COMMIT."""
        if not client_order_id:
            raise ValueError("client_order_id is required")
        if sell is not None and (not sell[0] or not int(sell[2] or 0)):
            raise ValueError("a sell reservation needs a symbol and a qualified conId")
        at = submitted_at if submitted_at.tzinfo else submitted_at.replace(tzinfo=UTC)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._send_gate(self._db, sell_con=int(sell[2]) if sell is not None else None)
                # W3: atomic in this BEGIN IMMEDIATE (every handle/process sharing the DB): a ref is
                # sent at most once, and at most one unresolved SELL reservation per conId
                if self._db.execute("SELECT 1 FROM orders WHERE client_order_id=?", (client_order_id,)).fetchone():
                    raise SendRefused(f"{client_order_id} is already recorded as sent: never sent twice")
                if sell is not None:
                    other = self._db.execute("SELECT client_order_id FROM sell_intents WHERE resolved_at IS NULL"
                                             " AND con_id=?", (int(sell[2]),)).fetchone()
                    if other:
                        raise SendRefused(f"another SELL of this contract ({other[0]}) is unresolved: one live "
                                          "SELL per contract")
                self._db.execute("INSERT INTO orders (client_order_id, client_id, submitted_at, qty)"
                                 " VALUES (?,?,?,?)", (client_order_id, int(client_id), at.isoformat(),
                                                       None if qty is None else float(qty)))
                if sell is not None:
                    self._db.execute("INSERT INTO sell_intents (client_order_id, symbol, qty, con_id, at)"
                                     " VALUES (?,?,?,?,?)",
                                     (client_order_id, sell[0], str(sell[1]), int(sell[2]), at.isoformat()))
                self._log_send(self._db, "send", client_order_id, at=at, client_id=int(client_id),
                               side="sell" if sell is not None else "buy",
                               symbol=sell[0] if sell is not None else symbol,
                               con_id=int(sell[2]) if sell is not None else int(con_id or 0), qty=qty)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def consume_probe(self, order: Any, *, lane: str, client_id: int, submitted_at: datetime, qty: float,
                      at: datetime, ticket_rev: int) -> dict[str, Any]:
        """P1-P3: the stage 1 probe, in ONE BEGIN IMMEDIATE (every handle and process on this
        DB waits): the send gate (N4), the W3 never-twice check of the ref, the ticket
        compare and consume (entry_fence.apply with probe=True), its binding to this one
        actual send ref (consumed_ref / consumed_at), the F6 debit and its log row, the
        orders id-map row and the R2 entry intent; the sidecar sequence of the fence debit
        and of the send is fsynced before COMMIT (N6), so sidecar -> DB -> socket.
        Any refusal (FenceRefused / SendRefused / ValueError) rolls back everything: the
        ticket stays unconsumed (an expired or past-not_after ticket included)."""
        from stock_agent.ibkr import entry_fence

        if lane != entry_fence.PROBE_LANE:
            raise entry_fence.FenceRefused(f"the probe is consumed only on the {entry_fence.PROBE_LANE} lane")
        if getattr(order, "probe", False) is not True:
            raise entry_fence.FenceRefused("consume_probe takes only a probe-path order (probe=True)")
        ref = getattr(order, "ref", "")
        if not entry_fence.is_probe_ref(ref):
            raise entry_fence.FenceRefused(f"the probe ref must be {entry_fence.PROBE_REF_PREFIX}<12 hex>")
        if float(qty) != 1.0:
            raise entry_fence.FenceRefused("the probe is one share")
        entry_fence.check_probe_clock(order, at=at, submitted_at=submitted_at)
        when = submitted_at if submitted_at.tzinfo else submitted_at.replace(tzinfo=UTC)
        with self._lock:
            db = self._db
            db.execute("BEGIN IMMEDIATE")
            try:
                self._send_gate(db)
                if db.execute("SELECT 1 FROM orders WHERE client_order_id=?", (ref,)).fetchone() or \
                        db.execute("SELECT 1 FROM entry_intents WHERE client_order_id=?", (ref,)).fetchone():
                    raise SendRefused(f"{ref} is already recorded as sent: never sent twice")
                st = self._fence_row(db)
                entry_fence.check_ticket_rev(st, ticket_rev)
                ticket = st["ticket"]
                new = entry_fence.apply(st, order)           # compares; refuses a used / absent ticket
                assert ticket is not None
                consumed = dict(ticket, consumed_ref=ref, consumed_at=at.isoformat(), ticket_rev=str(ticket_rev))
                new["probe"] = record = entry_fence.probe_record(ticket, ref, at)
                text = entry_fence.dump(new)
                db.execute("INSERT INTO entry_fence (id, state, at) VALUES (1,?,?)"
                           " ON CONFLICT(id) DO UPDATE SET state=excluded.state, at=excluded.at", (text, at.isoformat()))
                db.execute("INSERT INTO entry_fence_log (client_order_id, stage, cost, state, at) VALUES (?,?,?,?,?)",
                           (ref, order.stage, str(order.cost), text, at.isoformat()))
                self._log_send(db, "fence", ref, at=at, side="buy", symbol=order.symbol, con_id=order.con_id or 0,
                               qty=qty, cost=order.cost)
                db.execute("INSERT INTO orders (client_order_id, client_id, submitted_at, qty) VALUES (?,?,?,?)",
                           (ref, int(client_id), when.isoformat(), float(qty)))
                db.execute("INSERT INTO entry_intents (client_order_id, cost, margin, at) VALUES (?,?,?,?)",
                           (ref, str(order.cost), str(order.cost), at.isoformat()))
                seq = self._log_send(db, "send", ref, at=when, client_id=int(client_id), side="buy",
                                     symbol=order.symbol, con_id=order.con_id or 0, qty=qty)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return {"ref": ref, "ticket": consumed, "probe": record, "seq": seq}

    def record_ids(self, client_order_id: str, *, order_id: int | None = None, perm_id: int | None = None) -> None:
        with self._lock:
            if order_id:
                self._db.execute("UPDATE orders SET order_id=? WHERE client_order_id=?", (int(order_id), client_order_id))
            if perm_id:
                self._db.execute("UPDATE orders SET perm_id=? WHERE client_order_id=?", (int(perm_id), client_order_id))

    def _row(self, where: str, arg: object) -> OrderRecord | None:
        r = self._db.execute(f"SELECT client_order_id, client_id, submitted_at, order_id, perm_id, qty, fee_cap,"
                             f" route FROM orders"
                             f" WHERE {where}=?", (arg,)).fetchone()
        if r is None:
            return None
        return OrderRecord(r[0], int(r[1]), datetime.fromisoformat(r[2]), int(r[3]), int(r[4]),
                           None if r[5] is None else float(r[5]), None if r[6] is None else float(r[6]), r[7])

    def lookup(self, client_order_id: str) -> OrderRecord | None:
        return self._row("client_order_id", client_order_id)

    def by_perm_id(self, perm_id: int) -> OrderRecord | None:
        return self._row("perm_id", int(perm_id)) if perm_id else None


def make_order_store(config: object) -> SqliteOrderStore:
    """DATA_DIR/ibkr_orders.sqlite3; in memory (so the client stays read-only) without a DATA_DIR."""
    d = getattr(config, "DATA_DIR", None) if config is not None else None
    return SqliteOrderStore(Path(d) / "ibkr_orders.sqlite3" if d else ":memory:")


__all__ = ["OrderRecord", "SendRefused", "SqliteOrderStore", "make_order_store"]


def _clamped(db: Any, rolled_back: str | None) -> dict[str, Any]:
    """S1: the lane view for callers (M9, close permission, operator status). Rolled back,
    unreadable or frozen = status hold with no ticket (fail closed, like fence_state's stage
    1 clamp); the stored values are never exposed as a clean idle / open."""
    from stock_agent.ibkr import option_probe

    try:
        view = _EntryFence._lane_view(db)
    except Exception as e:  # noqa: BLE001 - unreadable = hold
        view = dict(option_probe.fresh_state(), close=None, used=1, locked=1, frozen=1, close_placed_at=None,
                    frozen_clues=None)
        rolled_back = rolled_back or f"the option probe state is unreadable ({type(e).__name__})"
    if rolled_back or view["frozen"]:
        view = dict(view, status="hold", ticket=None)
    return dict(view, rolled_back=rolled_back)


class _ReadOnlyFence(_EntryFence):
    def __init__(self, hw: Path) -> None:
        self._hw = hw


def read_option_probe(path: str | Path) -> dict[str, Any]:
    """Operator status read, opened read-only (sqlite mode=ro; the sidecar only read, never
    created or written): the lane view (order_id, close, used, locked, frozen) and
    ``rolled_back`` from the <path>.hw comparison (S4); clamped to hold with no ticket
    when rolled back, unreadable or frozen (S1)."""
    from stock_agent.ibkr import option_probe

    hw = Path(str(path) + ".hw")
    db = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_S)
    try:
        cols = {r[1] for r in db.execute("PRAGMA table_info(option_probe)")}
        if not cols:                     # no table = a DB from before the option lane
            if not hw.exists():
                return dict(option_probe.fresh_state(), close=None, used=0, locked=0, frozen=0,
                            close_placed_at=None, frozen_clues=None, rolled_back=None)
            return _clamped(_NoLaneDb(), "the orders DB has no option probe lane but has a high-water file")
        if not {"close", "frozen", "close_placed_at", "frozen_clues"} <= cols:
            return _clamped(_NoLaneDb(), "the orders DB option probe lane predates its close columns "
                            "(open it once read-write to migrate)") if hw.exists() else \
                dict(option_probe.load((db.execute("SELECT state FROM option_probe WHERE id=1").fetchone()
                                        or (None,))[0]),
                     close=None, used=0, locked=0, frozen=0, close_placed_at=None, frozen_clues=None,
                     rolled_back=None)
        try:
            why = _ReadOnlyFence(hw)._rollback_reason(db)
        except Exception as e:  # noqa: BLE001 - unknown = rolled back (fail closed)
            why = f"the orders DB cannot be compared with its high-water ({type(e).__name__})"
        return _clamped(db, why)
    finally:
        db.close()


class _NoLaneDb:
    def execute(self, *_a: Any) -> Any:
        raise sqlite3.OperationalError("no option probe lane")
