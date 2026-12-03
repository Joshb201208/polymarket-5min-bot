"""Ports the IbkrClient needs from broker_execution_engineer's persistent stores
(orders_store.py: write-ahead id map; fills.py: execution journal), plus in-memory
versions for tests. Production must inject the persistent ones: with the memory id
map the client stays read-only (an order the bot sent must survive a restart)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

from stock_agent.ibkr.mapping import correction_key


@dataclass
class OrderRecord:
    client_order_id: str
    client_id: int
    submitted_at: datetime
    order_id: int = 0
    perm_id: int = 0
    qty: float | None = None  # ordered quantity (lets a post-midnight lookup say "filled")


class OrderStore(Protocol):
    persistent: bool

    def record_intent(self, client_order_id: str, *, client_id: int, submitted_at: datetime,
                      qty: float | None = None) -> None: ...
    def record_ids(self, client_order_id: str, *, order_id: int | None = None, perm_id: int | None = None) -> None: ...
    def lookup(self, client_order_id: str) -> OrderRecord | None: ...


class FillJournal(Protocol):
    persistent: bool

    def record_execution(self, fill: Any, activity: dict[str, Any]) -> None: ...
    def record_commission(self, exec_id: str, commission: float | None, currency: str | None) -> None: ...
    def activities(self, *, after: datetime | None = None, order_id: str | None = None) -> list[dict[str, Any]]: ...


class MemoryOrderStore:
    persistent = False

    def __init__(self) -> None:
        self.rows: dict[str, OrderRecord] = {}

    def record_intent(self, client_order_id: str, *, client_id: int, submitted_at: datetime,
                      qty: float | None = None) -> None:
        self.rows.setdefault(client_order_id, OrderRecord(client_order_id, client_id, submitted_at, qty=qty))

    def record_ids(self, client_order_id: str, *, order_id: int | None = None, perm_id: int | None = None) -> None:
        rec = self.rows.get(client_order_id)
        if rec is None:
            return
        if order_id:
            rec.order_id = int(order_id)
        if perm_id:
            rec.perm_id = int(perm_id)

    def lookup(self, client_order_id: str) -> OrderRecord | None:
        return self.rows.get(client_order_id)

    # R3 foreign-activity latch (process memory only; SqliteOrderStore keeps it durable)
    def latch_foreign(self, key: str, detail: str, *, at: datetime) -> bool:
        latches = self.__dict__.setdefault("foreign", {})
        if key in latches:
            return False
        latches[key] = [detail, at.isoformat(), None]
        return True

    def foreign_open(self) -> list[tuple[str, str, str]]:
        return sorted(((k, v[0], v[1]) for k, v in self.__dict__.get("foreign", {}).items() if v[2] is None),
                      key=lambda r: (r[2], r[0]))

    def clear_foreign(self, *, by: str, at: datetime) -> int:
        if not str(by or "").strip():
            raise ValueError("an operator name is required to clear foreign activity")
        n = 0
        for v in self.__dict__.get("foreign", {}).values():
            if v[2] is None:
                v[2], n = by, n + 1
        return n


class MemoryFillJournal:
    """Keeps only the newest execId per correction key (corrections replace)."""

    persistent = False

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self._commissions: dict[str, tuple[float | None, str | None]] = {}

    def record_execution(self, fill: Any, activity: dict[str, Any]) -> None:
        key = activity["correction_key"]
        prev = self.rows.get(key)
        if prev is not None and prev["exec_id"] >= activity["exec_id"] and prev["exec_id"] != activity["exec_id"]:
            return
        row = dict(activity)
        if row.get("commission") is None and row["exec_id"] in self._commissions:
            row["commission"], row["commission_currency"] = self._commissions[row["exec_id"]]
        elif prev is not None and prev["exec_id"] == row["exec_id"] and row.get("commission") is None:
            row["commission"], row["commission_currency"] = prev.get("commission"), prev.get("commission_currency")
        self.rows[key] = row

    def record_commission(self, exec_id: str, commission: float | None, currency: str | None) -> None:
        self._commissions[exec_id] = (commission, currency)
        row = self.rows.get(correction_key(exec_id))
        if row is not None and row["exec_id"] == exec_id:
            row["commission"], row["commission_currency"] = commission, currency

    def activities(self, *, after: datetime | None = None, order_id: str | None = None) -> list[dict[str, Any]]:
        out = [r for r in self.rows.values() if r.get("order_id")]  # never emit a pending: id
        if order_id is not None:
            out = [r for r in out if r["order_id"] == order_id]
        if after is not None:
            cut = after.astimezone(timezone.utc).isoformat()
            out = [r for r in out if (r.get("transaction_time") or "") > cut]
        return sorted(out, key=lambda r: r.get("transaction_time") or "", reverse=True)


__all__ = ["FillJournal", "MemoryFillJournal", "MemoryOrderStore", "OrderRecord", "OrderStore"]
