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
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from stock_agent.ibkr.ports import LatchDeferred, LatchWalFailed  # noqa: F401 - re-exported


def _errno_tag(e: BaseException) -> str:
    """Security S3: the errno name of an OSError, never its text (paths)."""
    import errno as _errno
    n = getattr(e, "errno", None) if isinstance(e, OSError) else None
    return f" {_errno.errorcode.get(n, n)}" if n is not None else ""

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
CREATE TABLE IF NOT EXISTS bracket_groups (
  ref TEXT PRIMARY KEY,
  symbol TEXT NOT NULL,
  con_id INTEGER NOT NULL,
  qty TEXT NOT NULL,
  stop_price TEXT NOT NULL,
  tp_price TEXT NOT NULL,
  created_at TEXT NOT NULL,
  closed_at TEXT,
  closed_why TEXT,
  oca_seen TEXT,
  stop_transmit INTEGER,
  parent_fill TEXT
);
CREATE TABLE IF NOT EXISTS foreign_activity (
  key TEXT PRIMARY KEY,
  detail TEXT NOT NULL,
  at TEXT NOT NULL,
  cleared_by TEXT,
  cleared_at TEXT
);
CREATE TABLE IF NOT EXISTS spend_negative (
  key TEXT PRIMARY KEY,
  detail TEXT NOT NULL,
  at TEXT NOT NULL,
  cleared_by TEXT,
  cleared_at TEXT
);
CREATE TABLE IF NOT EXISTS short_position (
  key TEXT PRIMARY KEY,
  detail TEXT NOT NULL,
  at TEXT NOT NULL,
  cleared_by TEXT,
  cleared_at TEXT
);
CREATE TABLE IF NOT EXISTS exec_coverage (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session TEXT NOT NULL,
  at TEXT NOT NULL,
  after_close INTEGER NOT NULL,
  working INTEGER NOT NULL,
  exposure INTEGER NOT NULL,
  last_send_seq INTEGER NOT NULL
);
"""


_WAL_IDS = itertools.count()


# Security S10 on 25c56c4: adapter_state keys only put_state_once may write (insert-only:
# the stop's provenance anchor and the same-execId revision records); an update refuses
INSERT_ONLY_PREFIXES = ("perm_prov:", "exec_conflict:")


def _no_insert_only(key: str) -> None:
    if str(key).startswith(INSERT_ONLY_PREFIXES):
        raise ValueError("an insert-only state key is never updated (put_state_once only)")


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


class _SpendNegativeLatch:
    """Risk ruling 29 Dec 2026 (spend proof): a proven negative USD wallet or settled cash
    on the live account latches "spend_negative". New entries stay refused until an
    operator clears it (exits, stops and own cancels are never blocked). Durable: a
    restart, a reconnect or a later positive reading keeps it. Same mechanism as the
    foreign-activity latch, its own table and label."""

    def latch_spend_negative(self, key: str, detail: str, *, at: datetime) -> bool:
        with self._lock:  # type: ignore[attr-defined]
            cur = self._db.execute(  # type: ignore[attr-defined]
                "INSERT OR IGNORE INTO spend_negative (key, detail, at) VALUES (?,?,?)",
                (key, detail, at.isoformat()))
            return cur.rowcount == 1

    def spend_negative_open(self) -> list[tuple[str, str, str]]:
        """Uncleared (key, detail, at), oldest first."""
        return [tuple(r) for r in self._db.execute(  # type: ignore[attr-defined]
            "SELECT key, detail, at FROM spend_negative WHERE cleared_at IS NULL ORDER BY at, key")]

    def clear_spend_negative(self, *, by: str, at: datetime) -> int:
        """Operator clear (the operator has reviewed the account): every open latch."""
        if not str(by or "").strip():
            raise ValueError("an operator name is required to clear spend_negative")
        with self._lock:  # type: ignore[attr-defined]
            cur = self._db.execute(  # type: ignore[attr-defined]
                "UPDATE spend_negative SET cleared_by=?, cleared_at=? WHERE cleared_at IS NULL",
                (str(by), at.isoformat()))
            return cur.rowcount


class _ShortPositionLatch:
    """Risk S4 (29 Dec 2026): a negative (short) stock position on the live account
    latches "short_position". New entries (every BUY) stay refused until an operator
    clears it; nothing ever tries to cover. Exits, stops and own cancels on other holdings
    are never blocked. Durable: a restart, a reconnect or a later flat reading keeps it.
    Same mechanism as spend_negative, its own table and label."""

    def latch_short_position(self, key: str, detail: str, *, at: datetime) -> bool:
        with self._lock:  # type: ignore[attr-defined]
            cur = self._db.execute(  # type: ignore[attr-defined]
                "INSERT OR IGNORE INTO short_position (key, detail, at) VALUES (?,?,?)",
                (key, detail, at.isoformat()))
            return cur.rowcount == 1

    def short_position_open(self) -> list[tuple[str, str, str]]:
        """Uncleared (key, detail, at), oldest first."""
        return [tuple(r) for r in self._db.execute(  # type: ignore[attr-defined]
            "SELECT key, detail, at FROM short_position WHERE cleared_at IS NULL ORDER BY at, key")]

    def clear_short_position(self, *, by: str, at: datetime) -> int:
        """Operator clear (the operator has reviewed the account): every open latch."""
        if not str(by or "").strip():
            raise ValueError("an operator name is required to clear short_position")
        with self._lock:  # type: ignore[attr-defined]
            cur = self._db.execute(  # type: ignore[attr-defined]
                "UPDATE short_position SET cleared_by=?, cleared_at=? WHERE cleared_at IS NULL",
                (str(by), at.isoformat()))
            return cur.rowcount


class _ExecCoverage:
    """Lead PDT ruling P1 (29 Dec 2026): the durable execution-coverage stamp of a New York
    session, appended ONLY by a successful execution reconciliation (client
    reconcile_session_close: proven clock with the New York date still ``session``, a strict
    execution read journalled, all-client open orders, completed orders and positions read,
    no foreign execution). Append-only; nothing updates or deletes a row. ``working`` and
    ``exposure`` are the working orders and the open same-day round-trip exposure at the
    stamp; ``last_send_seq`` is the send_log high-water pinned before the reconciliation's
    reads, and the stamp is written only if no send was logged since (Risk U2); a later
    send that session voids coverage (b). Not in the Stage 2 witness.
    Known limitation (state ledger L3, 29 Dec 2026): "append-only" holds for this file as
    written. A restored OLDER database could bring back a stamp whose voiding sends are no
    longer in its send_log; what stops that is the .hw send high-water hold (the sidecar
    mismatch refuses writes; _log_send / the .hw checks below), not this table."""

    def send_high_water(self) -> int:
        """The send_log high-water now (pinned by the reconciliation before its reads)."""
        return int(self._db.execute("SELECT COALESCE(MAX(seq), 0) FROM send_log").fetchone()[0])  # type: ignore[attr-defined]

    def stamp_exec_coverage(self, session: date, *, at: datetime, after_close: bool, working: int,
                            exposure: int, send_seq: int) -> int:
        """Append one stamp, atomically with the check that no send was logged after
        ``send_seq`` (the high-water pinned before the reconciliation's reads; Risk U2).
        Returns the row id, or 0 (nothing written) when a send was logged since."""
        if (at.tzinfo is None or type(working) is not int or type(exposure) is not int or working < 0
                or exposure < 0 or type(send_seq) is not int or send_seq < 0):
            raise ValueError("an execution-coverage stamp needs an aware time and non-negative counts")
        with self._lock:  # type: ignore[attr-defined]
            db = self._db  # type: ignore[attr-defined]
            db.execute("BEGIN IMMEDIATE")
            try:
                if int(db.execute("SELECT COALESCE(MAX(seq), 0) FROM send_log").fetchone()[0]) != send_seq:
                    db.execute("ROLLBACK")
                    return 0
                cur = db.execute(
                    "INSERT INTO exec_coverage (session, at, after_close, working, exposure, last_send_seq)"
                    " VALUES (?,?,?,?,?,?)", (session.isoformat(), at.astimezone(UTC).isoformat(),
                                             1 if after_close else 0, working, exposure, send_seq))
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            return int(cur.lastrowid)

    def exec_coverage(self, session: date) -> list[tuple[str, bool, int, int, int]]:
        """(at, after_close, working, exposure, last_send_seq) of every stamp of ``session``."""
        return exec_coverage_rows(self._db, session)  # type: ignore[attr-defined]


def exec_coverage_rows(db: Any, session: date) -> list[tuple[str, bool, int, int, int]]:
    return [(str(a), bool(c), int(w), int(x), int(q)) for a, c, w, x, q in db.execute(
        "SELECT at, after_close, working, exposure, last_send_seq FROM exec_coverage WHERE session=? ORDER BY id",
        (session.isoformat(),))]


def sends_after(db: Any, seq: int) -> list[str]:
    """The ``at`` of every send_log row after ``seq`` (oldest first)."""
    return [str(r[0]) for r in db.execute("SELECT at FROM send_log WHERE seq > ? ORDER BY seq", (int(seq),))]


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
        """R2 entry intents only; a sell reservation is released by resolve_sell_intent."""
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
            return self.resolve_intent(client_order_id, why=f"operator {by}", at=at)
        with self._lock:  # type: ignore[attr-defined]
            return self._db.execute(  # type: ignore[attr-defined]
                "UPDATE entry_intents SET resolved_by=?, resolved_at=? WHERE resolved_at IS NULL",
                (f"operator {by}", at.isoformat())).rowcount

    def latch_sell_cum(self, *, perm: int, client_id: int, order_id: int, filled: Decimal, terminal: bool,
                       at: datetime, ref: str | None = None, con_id: int = 0, status: str | None = None,
                       remaining: Decimal | None = None, invalid: str | None = None) -> dict[str, Any] | None:
        """W8g: the evidence is first written (fsynced) to a write-ahead file next to the DB
        and removed only once the DB has it, so a failed or deferred write (or a crash) is
        replayed by the next process before any proof; while a file is pending every
        automatic release is held."""
        ev = {"perm": int(perm or 0), "client_id": int(client_id or 0), "order_id": int(order_id or 0),
              "filled": None if filled is None else str(filled), "terminal": bool(terminal), "at": at.isoformat(),
              "ref": ref, "con_id": int(con_id or 0), "status": status,
              "remaining": None if remaining is None else str(remaining), "invalid": invalid}
        try:
            path = self._latch_wal_write(ev)
        except Exception as e:  # noqa: BLE001 - risk (b): typed for the write interlock
            raise LatchWalFailed("sell-evidence write-ahead file not written "
                                 f"({type(e).__name__}{_errno_tag(e)})") from e
        got = self._latch_tx(perm=perm, client_id=client_id, order_id=order_id, filled=filled, terminal=terminal,
                             at=at, ref=ref, con_id=con_id, status=status, remaining=remaining,
                             invalid=invalid)                   # raises: the file stays (replayed later)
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
        self._latch_wal_ensure(d)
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

    @staticmethod
    def _latch_wal_ensure(d: Path) -> None:
        """Create the write-ahead directory durably (the parent's entry fsynced too)."""
        try:
            d.mkdir()
        except FileExistsError:
            if not d.is_dir():
                raise
            return
        fd = os.open(str(d.parent), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _latch_wal_files(self) -> list[Path]:
        """Strict listing: only a missing directory is empty; unreadable / not a directory
        raises (risk: pathlib.glob hides scandir errors)."""
        d = self._latch_wal_dir()
        if d is None:
            return []
        try:
            with os.scandir(d) as it:
                names = [e.name for e in it]
        except FileNotFoundError:
            return []
        bad = [n for n in names if not n.endswith(".json") and not n.endswith(".tmp")]
        if bad:
            raise OSError(f"unexpected entries in the sell evidence folder: {len(bad)}")
        return sorted(d / n for n in names if n.endswith(".json") or (n.endswith(".tmp") and n != ".probe.tmp"))

    def pending_latches(self) -> int:
        """W8g: evidence files not yet in the DB (raises when the folder is unreadable). A
        half-written ``.tmp`` (crash mid-write) counts and is never replayed: held."""
        return len(self._latch_wal_files())

    def replay_latches(self) -> int:
        """W8g: write pending evidence into the DB in arrival order; returns how many are
        still pending (a LatchDeferred rollback or a failure stops the replay)."""
        for path in self._latch_wal_files():
            if path.suffix != ".json":
                break            # an unreadable half-written record: stays pending (held)
            ev = json.loads(path.read_text())
            try:
                self._latch_tx(perm=ev["perm"], client_id=ev["client_id"], order_id=ev["order_id"],
                               filled=None if ev["filled"] is None else Decimal(ev["filled"]),
                               terminal=bool(ev["terminal"]), at=datetime.fromisoformat(ev["at"]), ref=ev.get("ref"),
                               con_id=int(ev.get("con_id") or 0), status=ev.get("status"),
                               remaining=None if ev.get("remaining") is None else Decimal(ev["remaining"]),
                               invalid=ev.get("invalid"))
            except Exception:  # noqa: BLE001 - stays pending (held)
                break
            path.unlink()
        return self.pending_latches()

    def _latch_tx(self, *, perm: int, client_id: int, order_id: int, filled: Decimal | None, terminal: bool,
                  at: datetime, ref: str | None = None, con_id: int = 0, status: str | None = None,
                  remaining: Decimal | None = None, invalid: str | None = None) -> dict[str, Any] | None:
        """W8: the durable cumulative record of an own SELL, updated from broker evidence
        attributed exactly to its orders row (client plus permId or orderId, no disagreeing
        id, the reservation's conId when known). Keeps the highest cumulative ever reported
        and the lowest/highest terminal cumulative (a sticky conflict). W8d: evidence for an
        already released SELL that differs from what it was released on re-opens its
        reservation (that conId is blocked for new SELLs again). Returns {"ref", "reblocked"}
        or None (no own SELL). W8b-2: refused (LatchDeferred) while the DB is rolled back:
        nothing is written and the sidecar header is never rewritten before the audited
        clear. A write failure raises. W9a: evidence whose shape is invalid against the
        reservation's requested quantity (a cumulative outside 0..qty, or Filled for anything
        but exactly qty with nothing remaining) latches the sticky conflict (term_min -1,
        kept by the sidecar merge) in this same transaction: never released automatically."""
        perm, client_id, order_id = int(perm or 0), int(client_id or 0), int(order_id or 0)
        if not (perm or order_id) or filled is None or not filled.is_finite():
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
                want = max(Decimal(str(r[5])) for r in rows)
                unsafe = invalid or (f"cumulative {filled} outside 0..{want}" if not 0 <= filled <= want
                          else f"Filled with {filled} of {want} (remaining {remaining})"
                          if status == "Filled" and (filled != want or (remaining is not None and remaining != 0))
                          else None)
                filled = max(filled, Decimal(0))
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
                if unsafe is not None:
                    vals = (vals[0], "-1", vals[2] if vals[2] is not None else str(filled))
                    same = old is not None and (str(Decimal(old[0])), old[1], old[2]) == vals
                if same and not reblock:
                    db.execute("ROLLBACK")
                    return {"ref": got, "reblocked": False, **({"unsafe": unsafe} if unsafe else {})}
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
                                                "reblocked": reblock, "unsafe": unsafe}})
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return {"ref": got, "reblocked": reblock, **({"unsafe": unsafe} if unsafe else {})}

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
        _no_insert_only(key)
        with self._lock:  # type: ignore[attr-defined]
            self._db.execute(  # type: ignore[attr-defined]
                "INSERT INTO adapter_state (key, value, at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, at=excluded.at", (key, value, at.isoformat()))

    def get_state(self, key: str) -> str | None:
        r = self._db.execute("SELECT value FROM adapter_state WHERE key=?", (key,)).fetchone()  # type: ignore[attr-defined]
        return None if r is None else str(r[0])

    def put_state_once(self, key: str, value: str, *, at: datetime) -> str | None:
        """Risk Q3 on d57e38f: an insert-only adapter_state row (never updated, never
        replaced): the stored value read back afterwards (the earlier one on a conflict)."""
        with self._lock:  # type: ignore[attr-defined]
            self._db.execute(  # type: ignore[attr-defined]
                "INSERT INTO adapter_state (key, value, at) VALUES (?,?,?) ON CONFLICT(key) DO NOTHING",
                (key, value, at.isoformat()))
        return self.get_state(key)

    def put_states(self, items: dict[str, str], *, at: datetime) -> None:
        """Stage 2 item 5: several adapter_state rows in ONE transaction (all or none)."""
        for key in items:
            _no_insert_only(key)
        with self._lock:  # type: ignore[attr-defined]
            db = self._db  # type: ignore[attr-defined]
            db.execute("BEGIN IMMEDIATE")
            try:
                for key, value in items.items():
                    db.execute("INSERT INTO adapter_state (key, value, at) VALUES (?,?,?)"
                               " ON CONFLICT(key) DO UPDATE SET value=excluded.value, at=excluded.at",
                               (key, value, at.isoformat()))
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")


class Stage2Held(RuntimeError):
    """A Stage 2 change refused while the rollback witness check holds (fixed text)."""


class SendRefused(Exception):
    """N4/N4a: the orders DB refuses to record a send (known not sent): rolled back, or a
    quarantined identity of a lost send blocks it."""


HW_VERSION = 2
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
        from stock_agent.ibkr import stage2_witness
        if hw is None:
            if seq == 0 and stage2_witness.state(db) == stage2_witness.EMPTY:
                return None
            return f"the orders high-water file is missing ({seq} sends in the DB, or Stage 2 history)"
        st = self._fence_row(db)
        mine = (seq, Decimal(st["cum_usd"]), st["day"], Decimal(st["day_usd"]), bool(st["probe_used"]),
                stage2_witness.state(db))
        # Security S1 on d940dcef: the Stage 2 progression is bound here too (an older .hw
        # has none = the empty Stage 2 state)
        theirs = (int(hw["seq"]), Decimal(hw["cum_usd"]), hw.get("day"), Decimal(hw["day_usd"]),
                  bool(hw.get("probe_used")), hw.get("s2") or stage2_witness.EMPTY)
        if mine != theirs:      # security on 3179d2b: field names only, never dollar values
            names = [n for n, a, b in zip(("send count", "cum_usd", "day", "day_usd", "probe_used", "stage 2 state"),
                                          mine, theirs) if a != b]
            return (f"the orders DB does not match its high-water (mismatched: {', '.join(names)}): "
                    "restored or rolled back")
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
        from stock_agent.ibkr import stage2_witness
        self._write_hw_body(json.dumps({"v": HW_VERSION, "seq": seq, "cum_usd": str(st["cum_usd"]), "day": st["day"],
                                        "day_usd": str(st["day_usd"]), "probe_used": bool(st["probe_used"]),
                                        "sends": prev[-HW_KEEP:], "s2": stage2_witness.state(db)}, sort_keys=True))
        return seq

    def _hw_put_s2(self, db: Any) -> None:
        """Inside a Stage 2 transaction, after the witness and before COMMIT: carry the
        Stage 2 state into ``.hw`` (Security S1). A missing ``.hw`` is created only for a
        DB with no sends yet; one that does not match already reads as rolled back."""
        if self._hw is None:
            return
        from stock_agent.ibkr import stage2_witness
        hw = self._read_hw()
        if hw is None:
            if self._seq(db):
                return
            st = self._fence_row(db)
            hw = {"v": HW_VERSION, "seq": 0, "cum_usd": str(st["cum_usd"]), "day": st["day"],
                  "day_usd": str(st["day_usd"]), "probe_used": bool(st["probe_used"]), "sends": []}
        self._write_hw_body(json.dumps({**hw, "s2": stage2_witness.state(db)}, sort_keys=True))

    def _write_hw_body(self, body: str) -> None:
        assert self._hw is not None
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

    def fence_debit(self, order: Any, *, at: datetime, stage2: tuple[Any, Any] | None = None) -> None:
        """F6 debit in one BEGIN IMMEDIATE. ``stage2`` = (snapshot, envelope): the Stage 2
        bracket entry's exposure / symbol / first-entry check and reservation
        (stage2_risk.check_and_reserve, item 4) runs inside the same transaction; any
        refusal or a missing module rolls the debit back (no send)."""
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
                if stage2 is not None:
                    try:
                        from stock_agent.ibkr import stage2_risk
                    except ImportError as e:
                        raise entry_fence.FenceRefused("the Stage 2 risk check is not installed") from e
                    stage2_risk.check_and_reserve(db, order, stage2[0], stage2[1])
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
        new = entry_fence.operator_action(self._fence_row(db), **action)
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
        new = dict(st, stage=1, ticket=None, resubmit_off=None)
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
            db.execute("INSERT OR IGNORE INTO orders (client_order_id, client_id, submitted_at, qty) VALUES (?,?,?,?)",
                       (ref, int(x.get("client_id") or 0), str(x.get("at") or at.isoformat()),
                        float(x["qty"]) if x.get("qty") else None))
            if side == "sell":
                db.execute("INSERT INTO sell_intents (client_order_id, symbol, qty, con_id, at) VALUES (?,?,?,?,?)",
                           (ref, str(x.get("symbol") or ""), str(x.get("qty") or "0"), int(x.get("con_id") or 0),
                            at.isoformat()))
        if whole:
            db.execute("INSERT INTO quarantine (seq, client_order_id, side, at) VALUES (0,?,?,?)",
                       (WHOLE_ACCOUNT, "unknown", at.isoformat()))
        db.execute("INSERT INTO adapter_state (key, value, at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET"
                   " value=excluded.value, at=excluded.at", (BUDGET_RESET_KEY, f"operator {by}", at.isoformat()))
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

    def _clean_boundary(self, db: Any, by: str, decl: dict[str, Any], action: dict[str, Any],
                        at: datetime) -> dict[str, Any]:
        need = ("resubmit_off", "no_queued_orders", "session_reconciled")
        if action or any(decl.get(k) is not True for k in need) or set(decl) - set(need):
            raise ValueError(f"a clean-boundary declaration is exactly {list(need)} all true, on its own")
        refs = [r[0] for r in db.execute("SELECT client_order_id FROM quarantine WHERE resolved_at IS NULL")]
        why = f"operator {by} clean boundary ({', '.join(need)})"
        db.execute("UPDATE quarantine SET resolved_by=?, resolved_at=? WHERE resolved_at IS NULL", (why, at.isoformat()))
        for ref in refs:
            for table in ("sell_intents", "entry_intents"):
                db.execute(f"UPDATE {table} SET resolved_by=?, resolved_at=? WHERE client_order_id=?"
                           " AND resolved_at IS NULL", (why, at.isoformat(), ref))
        new = self._fence_row(db)
        self._write_fence(db, new, f"{why}: {len(refs)} released", at)
        return new


BUSY_TIMEOUT_S = 0.2


def _parent_fill(raw: Any) -> dict[str, Any] | None:
    """The stored received-fill record; a malformed one reads as {"malformed": True}."""
    if raw is None:
        return None
    try:
        got = json.loads(raw)
        return got if isinstance(got, dict) else {"malformed": True}
    except (TypeError, ValueError):
        return {"malformed": True}


class _Conn(sqlite3.Connection):
    """A connection that carries the Stage 2 rollback witness config (stage2_witness), so
    stage2_risk's in-transaction checks (check_and_reserve inside fence_debit too) see it."""

    s2_witness: Any = None


class SqliteOrderStore(_PermissionLatch, _RouteLatch, _ForeignLatch, _SpendNegativeLatch, _ShortPositionLatch,
                       _ExecCoverage, _EntryIntents,
                       _EntryFence):
    def __init__(self, path: str | Path = ":memory:") -> None:
        self.persistent = str(path) != ":memory:"
        if self.persistent:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            self._hw = Path(str(path) + ".hw")     # T2(b) high-water sidecar, outside the DB
        # S1: a locked DB refuses within BUSY_TIMEOUT_S instead of sqlite's default 5 s, so
        # entry bookkeeping can never stall the event loop that exits and stops run on
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None,
                                   timeout=BUSY_TIMEOUT_S, factory=_Conn)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(_SCHEMA)
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(orders)")}
        for col, typ in (("qty", "REAL"), ("fee_cap", "REAL"), ("route", "TEXT")):
            if col not in cols:  # forward migration of an existing id map
                self._db.execute(f"ALTER TABLE orders ADD COLUMN {col} {typ}")
        bcols = {r[1] for r in self._db.execute("PRAGMA table_info(bracket_groups)")}
        for col, typ in (("oca_seen", "TEXT"), ("stop_transmit", "INTEGER"), ("parent_fill", "TEXT")):
            if col not in bcols:  # forward migration; an old row's stop_transmit stays NULL (unknown)
                self._db.execute(f"ALTER TABLE bracket_groups ADD COLUMN {col} {typ}")
        self._lock = threading.Lock()

    @property
    def s2_witness(self) -> Any:
        return getattr(self._db, "s2_witness", None)

    @s2_witness.setter
    def s2_witness(self, cfg: Any) -> None:
        self._db.s2_witness = cfg

    def s2_rollback_witness_intact(self) -> str | None:
        """Read only, one consistent snapshot: None when the Stage 2 rollback witness is intact
        (external witness present, bound, equal to the DB, no sticky hold, and the orders
        ``.hw`` agrees), else a fixed category string (no money, no ids). Fail closed: any
        error, or a store with no file (nothing for a witness to protect) is NOT intact.
        Risk's precondition for the engine's mid-session reconnect path. Never writes."""
        from stock_agent.ibkr import stage2_witness
        if self._hw is None:
            return stage2_witness.NOT_PERSISTENT
        with self._lock:
            try:
                self._db.execute("BEGIN")
                try:
                    if stage2_witness._db_identity(self._db) is None:
                        return stage2_witness.NOT_PERSISTENT
                    if why := stage2_witness.reason(self._db, self.s2_witness):
                        return why
                    if self._rollback_reason(self._db):
                        return stage2_witness.HW_MISMATCH
                    return None
                finally:
                    self._db.execute("ROLLBACK")
            except Exception:  # noqa: BLE001 - unknown = not intact (fail closed)
                return stage2_witness.UNREADABLE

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
        d = self._latch_wal_dir()                 # W8g: the actual sell-evidence folder takes a file
        if d is not None:
            self._latch_wal_ensure(d)
            self.pending_latches()
            probe = d / ".probe.tmp"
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

    def record_bracket_send(self, ref: str, *, client_id: int, submitted_at: datetime, qty: Any, symbol: str,
                            con_id: int, stop_price: Any, tp_price: Any, stop_transmit: bool) -> None:
        """Stage 2 fast path (single protective stop): the parent's and the stop's id-map rows,
        their two send_log 'send' rows and the bracket group row (tp_price a 0 placeholder;
        the unused profit-taker ref is never recorded, so tp_id/tp_perm read 0), in ONE
        transaction, before the first socket write (the write marker). Refused (SendRefused) while rolled back / quarantined, if any leg ref
        was ever recorded (never sent twice) or the contract already has an open group. The
        SELL child takes no sell_intents row: the group row is its reservation."""
        from stock_agent.ibkr import bracket

        if stop_transmit is not True:
            raise ValueError("the stop frame must be sent with transmit=True (recorded before the send)")
        if not ref or not symbol or not int(con_id or 0):
            raise ValueError("a bracket needs a ref, a symbol and a qualified conId")
        at = submitted_at if submitted_at.tzinfo else submitted_at.replace(tzinfo=UTC)
        refs = bracket.leg_refs(ref)
        with self._lock:
            db = self._db
            db.execute("BEGIN IMMEDIATE")
            try:
                self._send_gate(db, sell_con=int(con_id))
                for r in refs:
                    if db.execute("SELECT 1 FROM orders WHERE client_order_id=?", (r,)).fetchone():
                        raise SendRefused(f"{r} is already recorded as sent: never sent twice")
                if db.execute("SELECT ref FROM bracket_groups WHERE con_id=? AND closed_at IS NULL",
                              (int(con_id),)).fetchone():
                    raise SendRefused(f"{symbol} already has an open bracket: one per contract")
                if db.execute("SELECT 1 FROM sell_intents WHERE resolved_at IS NULL AND con_id=?",
                              (int(con_id),)).fetchone():
                    raise SendRefused(f"an own SELL of {symbol} is unresolved: no bracket")
                for r, side in ((refs[0], "buy"), (refs[2], "sell")):
                    db.execute("INSERT INTO orders (client_order_id, client_id, submitted_at, qty) VALUES (?,?,?,?)",
                               (r, int(client_id), at.isoformat(), float(qty)))
                    self._log_send(db, "send", r, at=at, client_id=int(client_id), side=side, symbol=symbol,
                                   con_id=int(con_id), qty=qty, extra={"bracket": ref})
                db.execute("INSERT INTO bracket_groups (ref, symbol, con_id, qty, stop_price, tp_price, created_at,"
                           " stop_transmit) VALUES (?,?,?,?,?,?,?,1)", (ref, symbol, int(con_id), str(qty),
                                                                        str(stop_price), str(tp_price), at.isoformat()))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def bracket_set_price(self, ref: str, leg: str, price: Any) -> None:
        """The durable price of a child after an accepted price-only modify."""
        col = {"tp": "tp_price", "stop": "stop_price"}[leg]
        with self._lock:
            self._db.execute(f"UPDATE bracket_groups SET {col}=? WHERE ref=?", (str(price), ref))

    def bracket_set_oca(self, ref: str, digest: str) -> None:
        """Pin the stop's first-seen OCA echo digest (bracket.oca_digest); set once only."""
        if not (isinstance(digest, str) and digest.startswith("oca:") and len(digest) <= 24):
            raise ValueError("not an OCA digest")
        with self._lock:
            self._db.execute("UPDATE bracket_groups SET oca_seen=? WHERE ref=? AND (oca_seen IS NULL OR oca_seen = '')", (digest, ref))

    def bracket_set_parent_fill(self, ref: str, rec: dict[str, Any]) -> bool:
        """Risk (28 Dec): the durable record of a RECEIVED, exactly attributed Filled parent
        orderStatus (explicit empty whyHeld), written once by the client's status handler
        only; never from completed orders, executions or a default. True if written."""
        need = {"perm", "order_id", "client_id", "qty", "con_id", "side", "account_fp", "gen", "inc", "at"}
        if set(rec) != need or rec["side"] != "BUY":
            raise ValueError("not a received parent fill record")
        with self._lock:
            cur = self._db.execute("UPDATE bracket_groups SET parent_fill=? WHERE ref=? AND parent_fill IS NULL"
                                   " AND closed_at IS NULL", (json.dumps(rec, sort_keys=True), ref))
            return cur.rowcount == 1

    def bracket_close(self, ref: str, why: str, *, at: datetime) -> None:
        with self._lock:
            self._db.execute("UPDATE bracket_groups SET closed_at=?, closed_why=? WHERE ref=? AND closed_at IS NULL",
                             (at.isoformat(), str(why)[:200], ref))

    def bracket_groups(self, open_only: bool = True) -> list[dict[str, Any]]:
        """Each group with its legs' ids from the id map (0 until known)."""
        from stock_agent.ibkr import bracket

        q = ("SELECT ref, symbol, con_id, qty, stop_price, tp_price, created_at, closed_at, closed_why, oca_seen,"
             " stop_transmit, parent_fill"
             " FROM bracket_groups")
        with self._lock:
            rows = self._db.execute(q + (" WHERE closed_at IS NULL" if open_only else "") + " ORDER BY created_at, ref"
                                    ).fetchall()
            out = []
            for ref, sym, con, qty, sp, tp, cat, xat, why, oca, stx, pf in rows:
                ids = {}
                for leg, r in zip(("parent", "tp", "stop"), bracket.leg_refs(ref)):
                    got = self._db.execute("SELECT order_id, perm_id FROM orders WHERE client_order_id=?",
                                           (r,)).fetchone()
                    ids[leg] = (int(got[0] or 0), int(got[1] or 0)) if got else (0, 0)
                out.append({"ref": ref, "symbol": sym, "con_id": int(con), "qty": Decimal(qty),
                            "stop_price": Decimal(sp), "tp_price": Decimal(tp), "created_at": cat, "closed_at": xat,
                            "closed_why": why, "parent_id": ids["parent"][0], "tp_id": ids["tp"][0],
                            "stop_id": ids["stop"][0], "parent_perm": ids["parent"][1], "tp_perm": ids["tp"][1],
                            "stop_perm": ids["stop"][1], "oca_seen": oca or "",
                            "stop_transmit": None if stx is None else stx == 1,
                            "parent_fill": _parent_fill(pf)})
        return out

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
                entry_fence.check_resubmit_off(st)               # the audited preflight, same tx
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

    def refs_with_perm(self, perm_id: int) -> list[str]:
        """Every orders row's client order id carrying this permId (read-only; the
        orders_perm index is not unique, so one row is never proof of sole ownership)."""
        return [str(r[0]) for r in self._db.execute(
            "SELECT client_order_id FROM orders WHERE perm_id=? ORDER BY client_order_id", (int(perm_id),))]

    def refs_with_order_id(self, client_id: int, order_id: int) -> list[str]:
        """Every orders row's client order id of this client id carrying this order id
        (read-only; order ids are per client id, so other clients' rows never count)."""
        return [str(r[0]) for r in self._db.execute(
            "SELECT client_order_id FROM orders WHERE client_id=? AND order_id=? ORDER BY client_order_id",
            (int(client_id), int(order_id)))]

    # ---------------------------------------------- Stage 2 item 4 (stage2_risk; own tables s2_*)

    def _s2_tx(self, fn: Any, *, audit: bool = False) -> Any:
        """One BEGIN IMMEDIATE for a Stage 2 read or change. Durability order of a change:
        the external witness (fsync), then ``.hw``, then COMMIT (stage2_witness). While the
        witness check holds, a change is refused (Stage2Held; its writes rolled back, the
        sticky hold kept) except ``audit`` rows (confirm claim / result) under a sticky
        hold: those commit unstamped (the hold is already permanent)."""
        from stock_agent.ibkr import stage2_risk, stage2_witness
        with self._lock:
            db = self._db
            db.execute("BEGIN IMMEDIATE")
            try:
                stage2_risk.ensure(db)
                held = stage2_risk.rollback_guard(db)       # sticky: s2_hold row + witness
                db.execute("SAVEPOINT s2_fn")
                before = db.total_changes
                out = fn(db)
                changed = db.total_changes != before
                if changed and held is not None and not (audit and stage2_witness.is_sticky(held)):
                    db.execute("ROLLBACK TO s2_fn")
                    db.execute("RELEASE s2_fn")
                    db.execute("COMMIT")                    # keeps only the sticky hold row
                    raise Stage2Held(held)
                db.execute("RELEASE s2_fn")
                if changed and held is None:
                    stage2_risk.stamp(db)                   # witness FIRST (raises = rolled back)
                if changed:
                    self._hw_put_s2(db)                     # then .hw (an audit row under a hold too:
                db.execute("COMMIT")                        # .hw then flags DB-only restores only)
            except Stage2Held:
                raise
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return out

    def s2_release(self, ref: str, disposition: dict[str, Any], *, at: datetime | None = None) -> bool:
        """Release a Stage 2 reservation on a definitive, reconciled disposition (else kept)."""
        from stock_agent.ibkr import stage2_risk
        return bool(self._s2_tx(lambda db: stage2_risk.release(db, ref, disposition, at=at or datetime.now(UTC))))

    def s2_convert(self, ref: str, *, broker_qty: Any, avg_cost: Any, protected: bool, nothing_working: bool,
                   at: datetime | None = None) -> bool:
        """Release a reservation whose fill record is gone, against a fresh broker read
        (stage2_risk.convert: never below the reserved amount; anything unproven is kept)."""
        from stock_agent.ibkr import stage2_risk
        return bool(self._s2_tx(lambda db: stage2_risk.convert(
            db, ref, broker_qty=broker_qty, avg_cost=avg_cost, protected=protected,
            nothing_working=nothing_working, at=at or datetime.now(UTC))))

    def s2_reservations(self, *, open_only: bool = True) -> list[dict[str, Any]]:
        cols = ("ref", "symbol", "con_id", "qty", "cost", "ny_day", "at", "first", "status", "filled_qty",
                "filled_all_in", "released_at")
        where = " WHERE released_at IS NULL" if open_only else ""
        return self._s2_tx(lambda db: [dict(zip(cols, r)) for r in db.execute(
            f"SELECT {', '.join(cols)} FROM s2_res{where} ORDER BY at, ref")])

    def s2_reservation(self, ref: str) -> dict[str, Any] | None:
        return next((r for r in self.s2_reservations(open_only=False) if r["ref"] == ref), None)

    def s2_observe(self, **kw: Any) -> dict[str, Any]:
        from stock_agent.ibkr import stage2_risk
        return self._s2_tx(lambda db: stage2_risk.observe_tx(db, **kw))

    def s2_send_trip(self, **kw: Any) -> dict[str, Any]:
        from stock_agent.ibkr import stage2_risk
        return self._s2_tx(lambda db: stage2_risk.send_trip_tx(db, **kw))

    def s2_latch_reason(self, ny_day: Any) -> str | None:
        from stock_agent.ibkr import stage2_risk
        return self._s2_tx(lambda db: stage2_risk._latch_reason(db, ny_day))

    def s2_latch(self, ny_day: Any) -> dict[str, Any] | None:
        cols = ("session", "baseline", "baseline_at", "threshold", "last_nlv", "last_at", "decline", "tripped_at",
                "trip_reason")
        r = self._s2_tx(lambda db: db.execute(f"SELECT {', '.join(cols)} FROM s2_loss WHERE session=?",
                                              (ny_day.isoformat(),)).fetchone())
        return None if r is None else dict(zip(cols, r))

    def s2_record_flow(self, amount: Any, *, by: str, at: datetime, note: str = "") -> None:
        """Audited operator record of an external cash flow (deposit +, withdrawal -) for the
        loss latch's flow adjustment."""
        from stock_agent.ibkr import stage2_risk
        d = stage2_risk._dec(amount)
        if d is None or d == 0 or not str(by or "").strip() or at.tzinfo is None:
            raise ValueError("a flow needs a non-zero finite amount, an operator name and an aware time")

        def tx(db: Any) -> None:
            db.execute("INSERT INTO s2_flows (amount, at, by, note) VALUES (?,?,?,?)",
                       (str(d), stage2_risk._iso(at), str(by), str(note)))
            stage2_risk._log(db, "flow", "", at, amount=d, by=by)
        self._s2_tx(tx)

    def s2_first(self) -> dict[str, Any] | None:
        r = self._s2_tx(lambda db: db.execute("SELECT ref, cost, at, settled_at FROM s2_first WHERE id=1").fetchone())
        return None if r is None else dict(zip(("ref", "cost", "at", "settled_at"), r))

    def s2_first_record(self) -> dict[str, Any] | None:
        """Risk on c30a336 (R2 d), read only: the first-live checkpoint with its durable
        settlement evidence, every ``first_settled`` audit row of its ref and the confirm
        request rows (s2_confirm) of that ref, read in one transaction."""
        def tx(db: Any) -> dict[str, Any] | None:
            r = db.execute("SELECT ref, cost, at, settled_at, evidence FROM s2_first WHERE id=1").fetchone()
            if r is None:
                return None
            logs = [{"detail": json.loads(d), "at": a} for d, a in db.execute(
                "SELECT detail, at FROM s2_log WHERE kind='first_settled' AND ref=? ORDER BY id", (r[0],))]
            confirms = [dict(zip(("nonce", "by", "claimed_at", "outcome"), x)) for x in db.execute(
                "SELECT nonce, by, claimed_at, outcome FROM s2_confirm WHERE ref=?", (r[0],))]
            return {"ref": r[0], "cost": r[1], "at": r[2], "settled_at": r[3],
                    "evidence": json.loads(r[4]) if r[4] else None, "settled_log": logs, "confirms": confirms}
        return self._s2_tx(tx)

    def s2_first_settle(self, ref: str, evidence: dict[str, Any], *, at: datetime,
                        expect: dict[str, Any] | None = None) -> bool:
        """Discharge the first-live checkpoint. False (nothing written) on a hard hold or
        when the reservation no longer matches ``expect`` (status, filled_qty, released_at)."""
        from stock_agent.ibkr import stage2_risk

        def tx(db: Any) -> bool:
            if stage2_risk.rollback_guard(db) is not None:
                return False
            if expect is not None:
                row = db.execute("SELECT status, filled_qty, released_at FROM s2_res WHERE ref=?", (ref,)).fetchone()
                if row is None or dict(zip(("status", "filled_qty", "released_at"), row)) != expect:
                    return False
            n = db.execute("UPDATE s2_first SET settled_at=?, evidence=? WHERE id=1 AND ref=? AND settled_at IS NULL",
                           (stage2_risk._iso(at), json.dumps({k: str(v) for k, v in evidence.items()},
                                                             sort_keys=True), ref)).rowcount
            if n:
                stage2_risk._log(db, "first_settled", ref, at, **evidence)
            return bool(n)
        return bool(self._s2_tx(tx))

    def fence_only_buys(self, since: datetime) -> list[tuple[str, str]]:
        """Stage 2 item 5 (C3): (symbol, fence time) of each BUY fenced at or after ``since``
        whose ref never reached the id map (a crash between the fence and the intent). An
        unparseable time counts as recent. Read only; its reservation is never released here."""
        with self._lock:
            rows = self._db.execute(
                "SELECT symbol, at FROM send_log s WHERE kind='fence' AND side='buy'"
                " AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.client_order_id = s.client_order_id)"
                " ORDER BY seq").fetchall()
        out = []
        for symbol, at in rows:
            try:
                t = datetime.fromisoformat(str(at))
                recent = (t if t.tzinfo else t.replace(tzinfo=UTC)) >= since
            except (TypeError, ValueError):
                recent = True
            if recent:
                out.append((str(symbol), str(at)))
        return out


    def s2_first_void(self, ref: str, evidence: dict[str, Any], *, at: datetime) -> bool:
        """A first entry that ended with nothing filled: the checkpoint carries to the next."""
        from stock_agent.ibkr import stage2_risk

        def tx(db: Any) -> bool:
            n = db.execute("DELETE FROM s2_first WHERE id=1 AND ref=? AND settled_at IS NULL", (ref,)).rowcount
            if n:
                stage2_risk._log(db, "first_void", ref, at, **evidence)
            return bool(n)
        return bool(self._s2_tx(tx))

    def s2_confirm_claim(self, rec: dict[str, Any], *, at: datetime) -> bool:
        """Claim a first-entry confirm request's nonce durably BEFORE it is evaluated (one
        evaluation per nonce, crash or not). False = this nonce was already claimed."""
        from stock_agent.ibkr import stage2_risk
        def tx(db: Any) -> bool:
            n = db.execute("INSERT OR IGNORE INTO s2_confirm (nonce, ref, ny_day, by, requested_at, claimed_at)"
                           " VALUES (?,?,?,?,?,?)", (str(rec["nonce"]), str(rec["ref"]), str(rec["ny_day"]),
                                                     str(rec["by"]), str(rec["at"]), stage2_risk._iso(at))).rowcount
            if n:
                stage2_risk._log(db, "confirm_claim", str(rec["ref"]), at, nonce=rec["nonce"])
            return bool(n)
        return bool(self._s2_tx(tx, audit=True))

    def s2_confirm_finish(self, nonce: str, outcome: str, reason: str, *, at: datetime) -> None:
        from stock_agent.ibkr import stage2_risk

        def tx(db: Any) -> None:
            db.execute("UPDATE s2_confirm SET outcome=?, reason=?, finished_at=? WHERE nonce=? AND outcome IS NULL",
                       (outcome, reason, stage2_risk._iso(at), nonce))
            stage2_risk._log(db, "first_confirm", "", at, nonce=nonce, outcome=outcome, reason=reason)
        self._s2_tx(tx, audit=True)

    def s2_confirms(self) -> list[dict[str, Any]]:
        cols = ("nonce", "ref", "ny_day", "by", "requested_at", "claimed_at", "outcome", "reason", "finished_at")
        rows = self._s2_tx(lambda db: db.execute(f"SELECT {', '.join(cols)} FROM s2_confirm ORDER BY claimed_at")
                           .fetchall())
        return [dict(zip(cols, r)) for r in rows]

def make_order_store(config: object) -> SqliteOrderStore:
    """DATA_DIR/ibkr_orders.sqlite3; in memory (so the client stays read-only) without a DATA_DIR."""
    d = getattr(config, "DATA_DIR", None) if config is not None else None
    store = SqliteOrderStore(Path(d) / "ibkr_orders.sqlite3" if d else ":memory:")
    if config is not None:
        from stock_agent.ibkr import stage2_witness
        stage2_witness.attach(store, config)       # IBKR_STAGE2_WITNESS_FILE (outside DATA_DIR)
    return store


__all__ = ["OrderRecord", "SendRefused", "SqliteOrderStore", "make_order_store"]
