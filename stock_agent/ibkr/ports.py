"""Ports the IbkrClient needs from broker_execution_engineer's persistent stores
(orders_store.py: write-ahead id map; fills.py: execution journal), plus in-memory
versions for tests. Production must inject the persistent ones: with the memory id
map the client stays read-only (an order the bot sent must survive a restart)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Protocol

from stock_agent.ibkr.mapping import correction_key


class LatchWalFailed(OSError):
    """Risk (b): the sell-evidence write-ahead file itself could not be written (the
    evidence may be lost): the durable write interlock holds every new order."""


class LatchDeferred(Exception):
    """W8b-2: the orders DB is rolled back: broker evidence is not written until the audited
    clear_rollback (it stays in the store's write-ahead file; every automatic release is held)."""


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

    # spend_negative latch (Risk 29 Dec 2026; process memory only, SqliteOrderStore keeps it durable)
    def latch_spend_negative(self, key: str, detail: str, *, at: datetime) -> bool:
        latches = self.__dict__.setdefault("spend_negative", {})
        if key in latches:
            return False
        latches[key] = [detail, at.isoformat(), None]
        return True

    def spend_negative_open(self) -> list[tuple[str, str, str]]:
        return sorted(((k, v[0], v[1]) for k, v in self.__dict__.get("spend_negative", {}).items()
                       if v[2] is None), key=lambda r: (r[2], r[0]))

    def clear_spend_negative(self, *, by: str, at: datetime) -> int:
        if not str(by or "").strip():
            raise ValueError("an operator name is required to clear spend_negative")
        n = 0
        for v in self.__dict__.get("spend_negative", {}).values():
            if v[2] is None:
                v[2], n = by, n + 1
        return n

    # short_position latch (Risk S4, 29 Dec 2026; process memory only, SqliteOrderStore keeps it durable)
    def latch_short_position(self, key: str, detail: str, *, at: datetime) -> bool:
        latches = self.__dict__.setdefault("short_position", {})
        if key in latches:
            return False
        latches[key] = [detail, at.isoformat(), None]
        return True

    def short_position_open(self) -> list[tuple[str, str, str]]:
        return sorted(((k, v[0], v[1]) for k, v in self.__dict__.get("short_position", {}).items()
                       if v[2] is None), key=lambda r: (r[2], r[0]))

    def clear_short_position(self, *, by: str, at: datetime) -> int:
        if not str(by or "").strip():
            raise ValueError("an operator name is required to clear short_position")
        n = 0
        for v in self.__dict__.get("short_position", {}).values():
            if v[2] is None:
                v[2], n = by, n + 1
        return n

    # PDT execution-coverage stamps (lead P1, 29 Dec 2026; process memory only, append-only;
    # the memory store's send high-water counts record_send calls)
    def send_high_water(self) -> int:
        return int(self.__dict__.get("_send_seq", 0))

    def stamp_exec_coverage(self, session: Any, *, at: datetime, after_close: bool, working: int,
                            exposure: int, send_seq: int) -> int:
        if (at.tzinfo is None or type(working) is not int or type(exposure) is not int or working < 0
                or exposure < 0 or type(send_seq) is not int or send_seq < 0):
            raise ValueError("an execution-coverage stamp needs an aware time and non-negative counts")
        if send_seq != self.send_high_water():
            return 0
        rows = self.__dict__.setdefault("_exec_coverage_rows", [])
        rows.append((session.isoformat(), at.astimezone(timezone.utc).isoformat(), bool(after_close),
                     working, exposure, send_seq))
        return len(rows)

    def exec_coverage(self, session: Any) -> list[tuple[str, bool, int, int, int]]:
        return [r[1:] for r in self.__dict__.get("_exec_coverage_rows", []) if r[0] == session.isoformat()]

    # R2 write-ahead entry intents and adapter state (process memory only)
    def reserve_intent(self, client_order_id: str, cost: Any, margin: Any, *, at: datetime) -> None:
        if not client_order_id:
            raise ValueError("client_order_id is required")
        self.__dict__.setdefault("intents", []).append([client_order_id, cost, margin, None])

    def open_intents(self) -> dict[str, tuple[Any, Any]]:
        out: dict[str, tuple[Any, Any]] = {}
        for ref, cost, margin, done in self.__dict__.get("intents", []):
            if done is None:
                c0, m0 = out.get(ref, (0, 0))
                out[ref] = (c0 + cost, m0 + margin)
        return out

    def record_send(self, client_order_id: str, *, client_id: int, submitted_at: datetime, qty: float | None = None,
                    sell: tuple[str, Any, int] | None = None, symbol: str = "", con_id: int = 0) -> None:
        if sell is not None and (not sell[0] or not int(sell[2] or 0)):
            raise ValueError("a sell reservation needs a symbol and a qualified conId")
        self.record_intent(client_order_id, client_id=client_id, submitted_at=submitted_at, qty=qty)
        self.__dict__["_send_seq"] = self.send_high_water() + 1
        if sell is not None:
            self.__dict__.setdefault("sell_intents", []).append([client_order_id, sell[0], sell[1], None, sell[2]])

    def open_sell_intents(self) -> dict[str, tuple[str, Any, int]]:
        return {r[0]: (r[1], r[2], r[4]) for r in self.__dict__.get("sell_intents", []) if r[3] is None}

    def resolve_intent(self, client_order_id: str, *, why: str, at: datetime) -> int:
        n = 0
        for row in self.__dict__.get("intents", []):
            if row[0] == client_order_id and row[3] is None:
                row[3], n = why, n + 1
        return n

    def resolve_sell_intent(self, client_order_id: str, *, why: str, at: datetime, proven: bool = True) -> int:
        n = 0
        for row in self.__dict__.get("sell_intents", []):
            if row[0] == client_order_id and row[3] is None:
                row[3], n = why, n + 1
        return n

    def clear_intents(self, *, by: str, at: datetime, client_order_id: str | None = None) -> int:
        if not str(by or "").strip():
            raise ValueError("an operator name is required to clear an intent")
        if client_order_id and any(r[0] == client_order_id and r[3] is None
                                   for r in self.__dict__.get("sell_intents", [])):
            raise ValueError(f"{client_order_id} is a SELL reservation: it clears only through resolve_sell")
        n = 0
        for row in self.__dict__.get("intents", []):     # W2: entry intents only
            if row[3] is None and (client_order_id is None or row[0] == client_order_id):
                row[3], n = f"operator {by}", n + 1
        return n

    def latch_sell_cum(self, *, perm: int, client_id: int, order_id: int, filled: Any, terminal: bool,
                       at: datetime, ref: str | None = None, con_id: int = 0, status: str | None = None,
                       remaining: Any = None, invalid: str | None = None) -> dict[str, Any] | None:
        """W8/W8d/W9a (process memory only; SqliteOrderStore keeps it durable)."""
        perm, client_id, order_id = int(perm or 0), int(client_id or 0), int(order_id or 0)
        if not (perm or order_id) or filled is None:
            return None
        rows = []
        for r in self.__dict__.get("sell_intents", []):
            rec = self.rows.get(r[0])
            if rec is None or rec.client_id != client_id:
                continue
            if not ((perm and rec.perm_id == perm) or (order_id and rec.order_id == order_id)
                    or (ref and r[0] == ref and not rec.perm_id and not rec.order_id)):
                continue
            if (perm and rec.perm_id and rec.perm_id != perm) or (order_id and rec.order_id and rec.order_id != order_id):
                continue
            if (ref is None or r[0] == ref) and not (con_id and int(r[4] or 0) != int(con_id)):
                rows.append(r)
        if len({r[0] for r in rows}) != 1:
            return None
        got, last = rows[0][0], rows[-1]
        released = all(r[3] is not None for r in rows)
        want = max(Decimal(str(r[2])) for r in rows)
        unsafe = invalid or (f"cumulative {filled} outside 0..{want}" if not 0 <= filled <= want
                  else f"Filled with {filled} of {want} (remaining {remaining})"
                  if status == "Filled" and (filled != want or (remaining is not None and remaining != 0))
                  else None)
        filled = max(filled, Decimal(0))
        latch = self.__dict__.setdefault("latch", {})
        old = latch.get(got)
        new = {"max": filled if old is None else max(old["max"], filled),
               "term_min": None if old is None else old["term_min"], "term_max": None if old is None else old["term_max"]}
        if terminal:
            new["term_min"] = filled if new["term_min"] is None else min(new["term_min"], filled)
            new["term_max"] = filled if new["term_max"] is None else max(new["term_max"], filled)
        reblock = released and (filled != (old["max"] if old is not None else 0) or (old is not None and new != old))
        if reblock:
            new["term_min"] = -1
            self.__dict__["sell_intents"].append([got, last[1], last[2], None, last[4]])
        if unsafe is not None:
            new["term_min"], new["term_max"] = Decimal(-1), new["term_max"] if new["term_max"] is not None else filled
        latch[got] = new
        return {"ref": got, "reblocked": reblock, **({"unsafe": unsafe} if unsafe else {})}

    def pending_latches(self) -> int:
        return 0

    def replay_latches(self) -> int:
        return 0

    def sell_cum_latch(self, client_order_id: str) -> dict[str, Any] | None:
        got = self.__dict__.get("latch", {}).get(client_order_id)
        return None if got is None else dict(got)

    def put_state(self, key: str, value: str, *, at: datetime) -> None:
        self.__dict__.setdefault("state", {})[key] = value

    def put_states(self, items: dict[str, str], *, at: datetime) -> None:
        self.__dict__.setdefault("state", {}).update(items)

    def get_state(self, key: str) -> str | None:
        return self.__dict__.get("state", {}).get(key)

    # F6 entry fence (process memory only)
    def fence_debit(self, order: Any, *, at: datetime) -> None:
        from stock_agent.ibkr import entry_fence

        if getattr(order, "probe", False):
            raise entry_fence.FenceRefused("the stage 1 probe is sent only through consume_probe")
        self.__dict__["fence"] = entry_fence.apply(self.fence_state(), order)

    def fence_state(self) -> dict[str, Any]:
        from stock_agent.ibkr import entry_fence

        return dict(self.__dict__.get("fence") or entry_fence.fresh_state())

    def probe_record(self) -> dict[str, str] | None:
        rec = self.fence_state()["probe"]
        return None if rec is None else dict(rec)

    def consume_probe(self, order: Any, *, lane: str, client_id: int, submitted_at: datetime, qty: float,
                      at: datetime, ticket_rev: int) -> dict[str, Any]:
        """P1-P3 in process memory: same checks and effects as SqliteOrderStore.consume_probe,
        all-or-nothing (nothing is written unless every check passes)."""
        from stock_agent.ibkr import entry_fence
        from stock_agent.ibkr.orders_store import SendRefused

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
        if ref in self.rows or ref in self.open_intents():
            raise SendRefused(f"{ref} is already recorded as sent: never sent twice")
        st = self.fence_state()
        entry_fence.check_ticket_rev(st, ticket_rev)
        ticket = st["ticket"]
        new = entry_fence.apply(st, order)
        entry_fence.check_resubmit_off(st)               # the audited preflight, same tx
        consumed = dict(ticket, consumed_ref=ref, consumed_at=at.isoformat(), ticket_rev=str(ticket_rev))
        new["probe"] = record = entry_fence.probe_record(ticket, ref, at)
        self.__dict__["fence"] = new
        self.record_intent(ref, client_id=client_id, submitted_at=submitted_at, qty=qty)
        self.reserve_intent(ref, order.cost, order.cost, at=at)
        seq = self.__dict__["probe_seq"] = int(self.__dict__.get("probe_seq", 0)) + 1
        return {"ref": ref, "ticket": consumed, "probe": record, "seq": seq}

    def fence_operator(self, *, by: str, at: datetime, clear_rollback: bool = False,
                       clean_boundary: dict[str, Any] | None = None, **action: Any) -> dict[str, Any]:
        from stock_agent.ibkr import entry_fence

        if not str(by or "").strip():
            raise ValueError("an operator name is required for a stage action")
        if clear_rollback:   # process memory has no high-water to disagree with
            raise ValueError("the orders DB matches its high-water: nothing to clear")
        if clean_boundary is not None:
            return self.fence_state()      # nothing is ever quarantined in process memory
        new = entry_fence.operator_action(self.fence_state(), **action)
        self.__dict__["fence"] = new
        return self.fence_state()

    def quarantined(self) -> list[dict[str, Any]]:
        return []                          # N4a: nothing is ever restored in process memory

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
