from __future__ import annotations

from datetime import UTC, datetime

from stock_agent.ibkr.fills import FillJournal
from stock_agent.ibkr.orders_store import SqliteOrderStore

T = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


def test_write_ahead_survives_restart_and_fills_ids(tmp_path):
    s = SqliteOrderStore(tmp_path / "o.sqlite3")
    assert s.persistent
    s.record_intent("sa-1", client_id=17, submitted_at=T)
    s.close()  # crash before the ack
    s = SqliteOrderStore(tmp_path / "o.sqlite3")
    rec = s.lookup("sa-1")
    assert rec is not None and rec.client_id == 17 and rec.perm_id == 0 and rec.submitted_at == T
    s.record_ids("sa-1", order_id=7)
    s.record_ids("sa-1", perm_id=500)
    s.record_intent("sa-1", client_id=99, submitted_at=T)  # a repeat intent never overwrites
    rec = s.lookup("sa-1")
    assert (rec.order_id, rec.perm_id, rec.client_id) == (7, 500, 17)
    assert s.by_perm_id(500).client_order_id == "sa-1" and s.by_perm_id(0) is None and s.lookup("x") is None


def test_memory_stores_are_not_persistent():
    assert not SqliteOrderStore().persistent and not FillJournal().persistent
