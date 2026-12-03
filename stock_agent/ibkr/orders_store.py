"""Write-ahead id map: client_order_id -> (clientId, orderId, permId, submitted_at)
(INTERFACES §8). `record_intent` is committed before the order is sent, so an order
the bot sent is never unknown after a crash or restart; permId is filled on ack.

permId is unique per account and survives sessions; orderRef carries our id
(https://www.interactivebrokers.com/docs/tws-api/ref/order). Only the placing
clientId may cancel/modify (https://www.interactivebrokers.com/docs/tws-api/doc/orders/cancel-order),
so the stored clientId is checked against the configured one before any cancel.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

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
CREATE TABLE IF NOT EXISTS foreign_activity (
  key TEXT PRIMARY KEY,
  detail TEXT NOT NULL,
  at TEXT NOT NULL,
  cleared_by TEXT,
  cleared_at TEXT
);
"""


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
        """R2 entry intents only; a sell reservation is released by resolve_sell_intent."""
        with self._lock:  # type: ignore[attr-defined]
            return self._db.execute(  # type: ignore[attr-defined]
                "UPDATE entry_intents SET resolved_by=?, resolved_at=? WHERE client_order_id=? AND resolved_at IS NULL",
                (why, at.isoformat(), client_order_id)).rowcount

    def resolve_sell_intent(self, client_order_id: str, *, why: str, at: datetime) -> int:
        """M8a: only after broker terminal proof, reconciled fills and a fresh positions read."""
        with self._lock:  # type: ignore[attr-defined]
            return self._db.execute(  # type: ignore[attr-defined]
                "UPDATE sell_intents SET resolved_by=?, resolved_at=? WHERE client_order_id=? AND resolved_at IS NULL",
                (why, at.isoformat(), client_order_id)).rowcount

    def clear_intents(self, *, by: str, at: datetime, client_order_id: str | None = None) -> int:
        """Operator clear (the operator has checked the orders at IBKR)."""
        if not str(by or "").strip():
            raise ValueError("an operator name is required to clear an intent")
        if client_order_id:
            return (self.resolve_intent(client_order_id, why=f"operator {by}", at=at)
                    + self.resolve_sell_intent(client_order_id, why=f"operator {by}", at=at))
        with self._lock:  # type: ignore[attr-defined]
            return sum(self._db.execute(  # type: ignore[attr-defined]
                f"UPDATE {t} SET resolved_by=?, resolved_at=? WHERE resolved_at IS NULL",
                (f"operator {by}", at.isoformat())).rowcount for t in ("entry_intents", "sell_intents"))

    def put_state(self, key: str, value: str, *, at: datetime) -> None:
        with self._lock:  # type: ignore[attr-defined]
            self._db.execute(  # type: ignore[attr-defined]
                "INSERT INTO adapter_state (key, value, at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, at=excluded.at", (key, value, at.isoformat()))

    def get_state(self, key: str) -> str | None:
        r = self._db.execute("SELECT value FROM adapter_state WHERE key=?", (key,)).fetchone()  # type: ignore[attr-defined]
        return None if r is None else str(r[0])


class _EntryFence:
    """Lead ruling F6: the staged entry budget, checked and debited in one IMMEDIATE
    transaction (other processes on the same file wait), committed before the send.

    T2(b): a fsynced high-water sidecar (``<db>.hw``, outside the DB) holds the fence
    log sequence, cum_usd and probe_used, written inside every debit / stage action's
    transaction (before the send). A DB behind it (a restore or rollback of the orders
    file) reads as stage 1 with no ticket and refuses every debit and stage action until
    an operator ``clear_rollback`` (which forces stage 1 and re-syncs the sidecar)."""

    _hw: Path | None = None

    def _fence_seq(self, db: Any) -> int:
        return int(db.execute("SELECT COUNT(*) FROM entry_fence_log").fetchone()[0])

    def fence_rollback(self) -> str | None:
        """None, or why the orders DB is behind its high-water (restored / rolled back)."""
        if self._hw is None:
            return None
        seq = self._fence_seq(self._db)  # type: ignore[attr-defined]
        try:
            hw = json.loads(self._hw.read_text())
            want = int(hw["seq"])
        except FileNotFoundError:
            return None if seq == 0 else f"the entry high-water file is missing ({seq} fence entries in the DB)"
        except Exception as e:  # noqa: BLE001 - unknown = rolled back (fail closed)
            return f"the entry high-water file is unreadable ({type(e).__name__})"
        if want > seq:
            return (f"the orders DB is behind its high-water (fence entry {seq} < {want}, cum_usd "
                    f"{hw.get('cum_usd')}, probe_used {hw.get('probe_used')}): restored or rolled back")
        return None

    def _write_hw(self, db: Any, state: dict[str, Any]) -> None:
        if self._hw is None:
            return
        body = json.dumps({"seq": self._fence_seq(db), "cum_usd": str(state["cum_usd"]),
                           "probe_used": bool(state["probe_used"])}, sort_keys=True)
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

    def fence_debit(self, order: Any, *, at: datetime) -> None:
        from stock_agent.ibkr import entry_fence

        with self._lock:  # type: ignore[attr-defined]
            db = self._db  # type: ignore[attr-defined]
            db.execute("BEGIN IMMEDIATE")
            try:
                if why := self.fence_rollback():
                    raise entry_fence.FenceRefused(f"{why}; forced stage 1, ticket revoked, operator "
                                                   "clear_rollback needed")
                r = db.execute("SELECT state FROM entry_fence WHERE id=1").fetchone()
                new = entry_fence.apply(entry_fence.load(None if r is None else r[0]), order)
                text = entry_fence.dump(new)
                db.execute("INSERT INTO entry_fence (id, state, at) VALUES (1,?,?)"
                           " ON CONFLICT(id) DO UPDATE SET state=excluded.state, at=excluded.at", (text, at.isoformat()))
                db.execute("INSERT INTO entry_fence_log (client_order_id, stage, cost, state, at) VALUES (?,?,?,?,?)",
                           (order.ref, order.stage, str(order.cost), text, at.isoformat()))
                self._write_hw(db, new)   # before COMMIT: a failed commit leaves it ahead (fail closed)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def fence_state(self) -> dict[str, Any]:
        from stock_agent.ibkr import entry_fence

        r = self._db.execute("SELECT state FROM entry_fence WHERE id=1").fetchone()  # type: ignore[attr-defined]
        st = entry_fence.load(None if r is None else r[0])
        if self.fence_rollback():
            st.update(stage=1, ticket=None)      # T2(b): a rolled-back DB is stage 1, no ticket
        return st

    def fence_operator(self, *, by: str, at: datetime, clear_rollback: bool = False, **action: Any) -> dict[str, Any]:
        """Operator stage action (reset_cumulative / cumulative_cap / reset_probe), logged.
        While the DB is behind its high-water only ``clear_rollback`` is accepted: it forces
        stage 1, revokes the ticket and re-syncs the high-water to this DB."""
        from stock_agent.ibkr import entry_fence

        if not str(by or "").strip():
            raise ValueError("an operator name is required for a stage action")
        with self._lock:  # type: ignore[attr-defined]
            db = self._db  # type: ignore[attr-defined]
            db.execute("BEGIN IMMEDIATE")
            try:
                why = self.fence_rollback()
                if why and not clear_rollback:
                    raise ValueError(f"{why}: only an operator clear_rollback is accepted (forces stage 1)")
                r = db.execute("SELECT state FROM entry_fence WHERE id=1").fetchone()
                new = entry_fence.operator_action(entry_fence.load(None if r is None else r[0]), **action)
                if clear_rollback:
                    new.update(stage=1, ticket=None)
                text = entry_fence.dump(new)
                db.execute("INSERT INTO entry_fence (id, state, at) VALUES (1,?,?)"
                           " ON CONFLICT(id) DO UPDATE SET state=excluded.state, at=excluded.at", (text, at.isoformat()))
                db.execute("INSERT INTO entry_fence_log (client_order_id, stage, cost, state, at) VALUES (?,?,?,?,?)",
                           (f"operator {by}" + (" clear_rollback" if clear_rollback else ""), 0, "0", text,
                            at.isoformat()))
                self._write_hw(db, new)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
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
        self._lock = threading.Lock()

    def close(self) -> None:
        self._db.close()

    def write_probe(self) -> None:
        """T1: raises when the file cannot take a write lock now (locked / read-only)."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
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
                    sell: tuple[str, Any, int] | None = None) -> None:
        """S5: the id-map row and (for a sell) its durable reservation in ONE transaction,
        immediately before the socket write: either both are saved or neither (and then
        nothing is sent, so there is nothing to release)."""
        if not client_order_id:
            raise ValueError("client_order_id is required")
        if sell is not None and (not sell[0] or not int(sell[2] or 0)):
            raise ValueError("a sell reservation needs a symbol and a qualified conId")
        at = submitted_at if submitted_at.tzinfo else submitted_at.replace(tzinfo=UTC)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("INSERT OR IGNORE INTO orders (client_order_id, client_id, submitted_at, qty)"
                                 " VALUES (?,?,?,?)", (client_order_id, int(client_id), at.isoformat(),
                                                       None if qty is None else float(qty)))
                if sell is not None:
                    self._db.execute("INSERT INTO sell_intents (client_order_id, symbol, qty, con_id, at)"
                                     " VALUES (?,?,?,?,?)",
                                     (client_order_id, sell[0], str(sell[1]), int(sell[2]), at.isoformat()))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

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


__all__ = ["OrderRecord", "SqliteOrderStore", "make_order_store"]
