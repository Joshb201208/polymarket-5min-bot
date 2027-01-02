"""The IBKR fill journal: the durable record of every execution and commission report
(INTERFACES §7, §8, §10 g). IB Gateway re-serves executions only since midnight, so the
journal is written as each callback arrives (write-ahead, committed before return),
and `get_activities` is served from it in Alpaca's FILL activity shape.

Sources:
- Execution / permId / orderRef, current day only:
  https://www.interactivebrokers.com/docs/tws-api/doc/order-management/execution-details
- Commission reports; corrections share an execId prefix:
  https://interactivebrokers.github.io/tws-api/executions_commissions.html
- Unset numeric values are the max-double sentinel (never zero).
"""

from __future__ import annotations

import sqlite3
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from stock_agent.ibkr.contracts import occ_from_local_symbol

UNSET_DOUBLE = sys.float_info.max
OUR_PREFIX = "sa-"
LIQUIDATION_SOURCE = "ibkr::auto_liquidate"  # BrokerOrder.source when any execution has liquidation != 0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS write_probe (x INTEGER);
CREATE TABLE IF NOT EXISTS execs (
  exec_id TEXT PRIMARY KEY,
  correction_key TEXT NOT NULL,
  rank INTEGER NOT NULL,
  perm_id INTEGER NOT NULL,
  api_order_id INTEGER NOT NULL,
  client_id INTEGER NOT NULL,
  order_ref TEXT NOT NULL,
  con_id INTEGER NOT NULL,
  sec_type TEXT NOT NULL,
  symbol TEXT NOT NULL,
  side TEXT NOT NULL,
  shares REAL NOT NULL,
  price REAL NOT NULL,
  cum_qty REAL,
  exec_time TEXT NOT NULL,
  liquidation INTEGER NOT NULL DEFAULT 0,
  commission REAL,
  commission_currency TEXT,
  received_at TEXT NOT NULL,
  currency TEXT
);
CREATE INDEX IF NOT EXISTS execs_perm ON execs(perm_id);
CREATE INDEX IF NOT EXISTS execs_ref ON execs(order_ref);
CREATE INDEX IF NOT EXISTS execs_key ON execs(correction_key);
"""


class RevisionConflict(Exception):
    """Risk S2 on 25c56c4: an execDetails row whose execId is already journalled with a
    different identity, quantity, price or liquidation flag. Nothing was written."""

    def __init__(self, exec_id: str, old: dict[str, Any], new: dict[str, Any]) -> None:
        super().__init__("a revised execution with a journalled execId")
        self.exec_id, self.old, self.new = exec_id, old, new


# the fields a same-execId revision may never change (stored column, row index)
_REVISION_FIELDS = (("perm_id", 3), ("api_order_id", 4), ("client_id", 5), ("order_ref", 6), ("con_id", 7),
                    ("side", 10), ("shares", 11), ("price", 12), ("liquidation", 15))


def correction_key(exec_id: str) -> str:
    return exec_id.rsplit(".", 1)[0] if "." in exec_id else exec_id


def _rank(exec_id: str) -> int:
    tail = exec_id.rsplit(".", 1)[-1] if "." in exec_id else ""
    return int(tail) if tail.isdigit() else 0


def _num(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or abs(f) >= UNSET_DOUBLE / 2:
        return None
    return f


def _aware(t: Any) -> datetime:
    if isinstance(t, datetime):
        return t if t.tzinfo else t.replace(tzinfo=UTC)
    d = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _symbol(contract: Any) -> str:
    if getattr(contract, "secType", "") == "OPT":
        return occ_from_local_symbol(getattr(contract, "localSymbol", ""))
    return str(getattr(contract, "symbol", ""))


class FillJournal:
    def __init__(self, path: str | Path = ":memory:", *, clock: Any = None, our_client_id: int = 17) -> None:
        self.our_client_id = int(our_client_id)
        self.persistent = str(path) != ":memory:"
        if self.persistent:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(_SCHEMA)
        if "currency" not in {r[1] for r in self._db.execute("PRAGMA table_info(execs)")}:
            self._db.execute("ALTER TABLE execs ADD COLUMN currency TEXT")  # journals made before currency
        if "account" not in {r[1] for r in self._db.execute("PRAGMA table_info(execs)")}:
            self._db.execute("ALTER TABLE execs ADD COLUMN account TEXT")  # N1: fills validated by account
        self._lock = threading.Lock()
        self._clock = clock or (lambda: datetime.now(UTC))

    def close(self) -> None:
        self._db.close()

    def write_probe(self) -> None:
        """U2: raises unless the journal file takes a real write now (read-only / locked)."""
        if not self.persistent:
            return
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("INSERT INTO write_probe (x) VALUES (1)")
            finally:
                self._db.execute("ROLLBACK")

    # ---------------------------------------------------------------- write side
    def record_execution(self, contract: Any, execution: Any) -> bool:
        """Journal one execDetails callback. BAG parent executions are not fills of a
        contract and are skipped; legs are kept. Returns True when a row was written."""
        if getattr(contract, "secType", "") == "BAG":
            return False
        eid = str(execution.execId)
        sym = _symbol(contract)
        if not eid or not sym:
            raise ValueError("execution without execId or symbol")
        side = {"BOT": "buy", "SLD": "sell"}.get(str(execution.side))
        if side is None:
            raise ValueError(f"unknown execution side {execution.side!r}")
        shares, price = _num(getattr(execution, "shares", None)), _num(getattr(execution, "price", None))
        if (shares is None or price is None      # _num: None for NaN, +-inf, unset, unparsable
                or (price <= 0 and str(getattr(contract, "secType", "")) != "OPT")):
            # lead on 3179d2b: a 0 price only for an option (expiry / assignment); a stock never
            raise ValueError("execution without a finite quantity and price (a 0 price only for an option)")
        row = (eid, correction_key(eid), _rank(eid), int(execution.permId or 0), int(execution.orderId or 0),
               int(getattr(execution, "clientId", 0) or 0), str(getattr(execution, "orderRef", "") or ""),
               int(getattr(contract, "conId", 0) or 0), str(contract.secType), sym, side, shares,
               price, _num(getattr(execution, "cumQty", None)), _aware(execution.time).isoformat(),
               1 if int(getattr(execution, "liquidation", 0) or 0) else 0, self._clock().isoformat(),
               str(getattr(contract, "currency", "") or "").upper() or None,
               str(getattr(execution, "acctNumber", "") or "") or None)
        with self._lock:
            # Risk S2 on 25c56c4: one compare and write under the journal's lock; a stored row
            # is never overwritten by a revision of its identity, quantity, price or flag
            old = self._db.execute("SELECT " + ", ".join(c for c, _ in _REVISION_FIELDS)
                                   + " FROM execs WHERE exec_id=?", (eid,)).fetchone()
            # (a stored permId 0 enriched to its permId is not a revision: Risk V1's recovery path)
            if old is not None and any(old[i] != row[j] for i, (c, j) in enumerate(_REVISION_FIELDS)
                                       if not (c == "perm_id" and not old[i])):
                raise RevisionConflict(eid, {c: old[i] for i, (c, _j) in enumerate(_REVISION_FIELDS)},
                                       {c: row[j] for c, j in _REVISION_FIELDS})
            self._db.execute(
                "INSERT INTO execs (exec_id, correction_key, rank, perm_id, api_order_id, client_id, order_ref,"
                " con_id, sec_type, symbol, side, shares, price, cum_qty, exec_time, liquidation, received_at,"
                " currency, account) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(exec_id) DO UPDATE SET"
                " perm_id=excluded.perm_id, shares=excluded.shares, price=excluded.price,"
                " cum_qty=excluded.cum_qty, exec_time=excluded.exec_time, liquidation=excluded.liquidation,"
                " currency=COALESCE(excluded.currency, currency), account=COALESCE(excluded.account, account)",
                row)
        return True

    def record_commission(self, report: Any) -> None:
        """Journal a commissionReport. The sentinel / missing value stays NULL (never 0)."""
        eid = str(report.execId)
        fee = _num(getattr(report, "commission", None))
        ccy = str(getattr(report, "currency", "") or "") or None
        with self._lock:
            self._db.execute("UPDATE execs SET commission=?, commission_currency=? WHERE exec_id=?", (fee, ccy, eid))

    # ----------------------------------------------------------------- read side
    def fee_cohort_of(self, exec_id: str) -> tuple[str, int] | None:
        """(orderRef, conId) of one journalled execution, for the fee check."""
        one = self._db.execute("SELECT order_ref, con_id FROM execs WHERE exec_id=?", (str(exec_id),)).fetchone()
        return None if one is None else (str(one[0]), int(one[1]))

    def fee_cohorts(self) -> list[tuple[str, int]]:
        """Every (orderRef, conId) of our own option leg executions (bind-time fee sweep)."""
        return [(str(r[0]), int(r[1])) for r in self._db.execute(
            "SELECT DISTINCT order_ref, con_id FROM execs WHERE sec_type='OPT' AND client_id=? AND order_ref LIKE ?",
            (self.our_client_id, OUR_PREFIX + "%"))]

    def fee_rows(self, order_ref: str, con_id: int, *, client_id: int) -> list[dict]:
        """Newest revision of each execution of one of our option legs (one order, one
        contract, our client id): the same correction truth as activities()."""
        rows = self._db.execute(
            "SELECT exec_id, correction_key, rank, perm_id, shares, commission, commission_currency FROM execs"
            " WHERE order_ref=? AND con_id=? AND client_id=? AND sec_type='OPT'",
            (str(order_ref), int(con_id), int(client_id))).fetchall()
        newest: dict[str, tuple] = {}
        for r in rows:
            if r[1] not in newest or r[2] > newest[r[1]][2]:
                newest[r[1]] = r
        return [{"exec_id": r[0], "perm_id": int(r[3] or 0), "shares": float(r[4]), "commission": r[5],
                 "currency": r[6]} for r in sorted(newest.values())]

    def pdt_evidence_gaps(self, account: str, *, since: datetime) -> list[tuple[str, str]]:
        """Risk V1 (29 Dec 2026), for the PDT gate and the coverage cut only (activities()
        is unchanged): an UNFILTERED scan of the effective journal (the newest correction of
        each execution, so a later enrichment or correction recovers). Returns (exec_time
        ISO, why) for every effective row executed at or after ``since`` that is not pinned
        evidence: an unresolved zero order identity (permId 0) or an account that is blank
        or not exactly ``account``."""
        rows = self._db.execute("SELECT correction_key, rank, perm_id, account, exec_time FROM execs").fetchall()
        newest: dict[str, tuple] = {}
        for r in rows:
            if r[0] not in newest or r[1] > newest[r[0]][1]:
                newest[r[0]] = r
        out = []
        for _k, _rank, perm, acct, at in sorted(newest.values(), key=lambda r: (r[4], r[0])):
            if datetime.fromisoformat(at) < _aware(since):
                continue
            if not int(perm or 0):
                out.append((at, "an execution without its order identity (permId 0)"))
            elif not account or (acct or "") != account:
                out.append((at, "an execution without exactly the pinned account"))
        return out

    def activities(self, *, after: datetime | None = None, order_id: str | None = None) -> list[dict]:
        q = "SELECT * FROM execs"
        args: list[Any] = []
        if order_id is not None:
            if not str(order_id).isdigit():
                return []
            q += " WHERE perm_id=?"
            args.append(int(order_id))
        self._db.row_factory = sqlite3.Row
        try:
            rows = list(self._db.execute(q, args))
        finally:
            self._db.row_factory = None
        newest: dict[str, sqlite3.Row] = {}
        for r in rows:
            k = r["correction_key"]
            if k not in newest or r["rank"] > newest[k]["rank"]:
                newest[k] = r
        out = []
        for r in sorted(newest.values(), key=lambda r: (r["exec_time"], r["exec_id"])):
            t = datetime.fromisoformat(r["exec_time"])
            if after is not None and t <= _aware(after):
                continue
            ours = r["order_ref"].startswith(OUR_PREFIX)
            if r["perm_id"] == 0 and ours and r["client_id"] == self.our_client_id:
                continue  # our order without a permId yet: hold, never a pending: id
            # a manual (TWS/mobile, other client id) fill with a typed "sa-" ref is shown, foreign
            out.append({
                "activity_type": "FILL", "id": r["exec_id"], "order_id": str(r["perm_id"]),
                "client_order_id": r["order_ref"], "symbol": r["symbol"], "side": r["side"],
                "qty": f"{r['shares']:g}", "price": f"{r['price']:g}", "cum_qty": None if r["cum_qty"] is None
                else f"{r['cum_qty']:g}", "transaction_time": t.isoformat(), "type": "fill",
                "commission": r["commission"], "commission_currency": r["commission_currency"],
                "correction_key": r["correction_key"], "source": "ibkr_execution",
                "foreign": r["perm_id"] == 0 or not ours, "liquidation": bool(r["liquidation"]),
                "asset_class": "us_option" if r["sec_type"] == "OPT" else "us_equity",
                "currency": r["currency"],   # Contract.currency (None on rows journalled before this column)
                "con_id": int(r["con_id"] or 0),   # N2: the exact contract
                "account": r["account"],           # None: journalled without an account (never proof)
            })
        return out

    def liquidated_perm_ids(self) -> set[int]:
        return {int(r[0]) for r in self._db.execute("SELECT DISTINCT perm_id FROM execs WHERE liquidation=1")}

    def exec_rows(self, perm_id: int) -> list[dict]:
        """Every journalled row of one permId as stored (corrections and busts included)."""
        self._db.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in self._db.execute("SELECT * FROM execs WHERE perm_id=?", (int(perm_id),))]
        finally:
            self._db.row_factory = None

    def exec_ids(self) -> set[str]:
        return {r[0] for r in self._db.execute("SELECT exec_id FROM execs")}


__all__ = ["LIQUIDATION_SOURCE", "OUR_PREFIX", "UNSET_DOUBLE", "FillJournal", "RevisionConflict", "correction_key"]
