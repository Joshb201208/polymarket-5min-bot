"""Slice D wiring: OptionsLedger behind OPTIONS_DESK_LEDGER in the manager's book store.

Flag off: the plain KvOptionsStore, no ``options`` migration, no opt_* tables, the
same blob 691e98a wrote.  Flag on: every manager path (open, profit-target close,
expiry, early assignment repair, adoption) writes the tables, the events and the
old-shape mirror in one transaction; old-code writes trip the boot gate.
"""

import asyncio
import json
from datetime import date

import pytest

from stock_agent.options_book import KvOptionsStore, StructState, _decode
from stock_agent.options_ledger import MIRROR_KEY, OptionsLedger
from stock_agent.options_ledger_book import FULL_KEY, LedgerBookStore, boot_options_ledger, build_options_store
from stock_agent.state_store import StateStore
from tests.fakes import occ_symbol
from tests.options_support import EXP, StubGate, make_manager, requote, seed_chain
from tests.test_options_manager import C100, C105, set_value
from stock_agent.research_schemas import Direction

ON = {"OPTIONS_DESK_LEDGER": "true"}
OFF: dict[str, str] = {}


def run(coro):
    return asyncio.run(coro)


def _store(tmp_path, world, env):
    st = StateStore(tmp_path / "state.sqlite3", clock=world.clock.now)
    book, ledger = build_options_store(st, None, env, clock=world.clock.now)
    st.open()
    boot_options_ledger(ledger)
    return st, book, ledger


def _tables(st):
    return sorted(r[0] for r in st.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'opt_%'"))


def _open(world, tmp_path, book, **kw):
    world.clock.set_et(2026, 11, 23, 10, 0)
    seed_chain(world)
    gate = StubGate()
    gate.set("AAA", Direction.BUY, 8)
    m = make_manager(world, tmp_path, gate=gate, store=book, **kw)
    out = run(m.scan())
    assert out[0].opened, out
    return m, m.get(out[0].opened)


def _kinds(ledger, sid):
    return [e["kind"] for e in ledger.events(sid)]


def _check_in_step(st, ledger, m):
    """Tables, v2 and mirror agree with the manager's book; the mirror is the desk's."""
    assert not ledger.foreign_mirror()
    full = _decode(st.kv_get(FULL_KEY))[0]
    assert {s.id: s.st for s in full} == {s.id: s.st for s in m.structures}
    mirror = {d["id"]: d for d in st.kv_get(MIRROR_KEY)["structures"]}
    for s in m.structures:
        row = ledger.get(s.id)
        assert row is not None and row["state"] == s.st.value, (s.id, row)
        assert mirror[s.id]["state"] == s.st.value and mirror[s.id]["qty"] == s.qty
        assert mirror[s.id]["open_client_id"] == s.open_client_id
    _decode(st.kv_get(MIRROR_KEY))  # the old shape still decodes


# ------------------------------------------------------------------ flag off
def test_flag_off_registers_nothing_and_writes_the_old_blob(world, tmp_path):
    st, book, ledger = _store(tmp_path, world, OFF)
    assert type(book) is KvOptionsStore and ledger is None
    assert not any(owner == "options" for owner, _ in st._migrations)
    assert _tables(st) == []
    m, s = _open(world, tmp_path, book)
    assert _tables(st) == [] and st.kv_get(FULL_KEY) is None
    blob = st.kv_get(MIRROR_KEY)
    assert blob == json.loads(json.dumps(KvOptionsStore(st).load() and blob))
    ref = StateStore(tmp_path / "ref.sqlite3", clock=world.clock.now)
    ref.open()
    KvOptionsStore(ref).save(m.structures, m.cooldowns, m.meta)
    assert ref.kv_get(MIRROR_KEY) == blob  # identical to what 691e98a's store writes


def test_flag_off_reads_env_and_config_like_other_flags(world, tmp_path):
    st = StateStore(tmp_path / "s.sqlite3", clock=world.clock.now)
    assert build_options_store(st, None, {"OPTIONS_DESK_LEDGER": "0"})[1] is None

    class Cfg:
        OPTIONS_DESK_LEDGER = True
    assert isinstance(build_options_store(st, Cfg(), {})[0], LedgerBookStore)


# ------------------------------------------------------------------ flag on
def test_open_and_profit_target_close_write_through(world, tmp_path):
    st, book, ledger = _store(tmp_path, world, ON)
    assert isinstance(book, LedgerBookStore) and "opt_structures" in _tables(st)
    m, s = _open(world, tmp_path, book)
    _check_in_step(st, ledger, m)
    kinds = _kinds(ledger, s.id)
    assert kinds.count("open") == 1 and kinds[-1] == "state" and ledger.orders(s.id)
    assert ledger.get(s.id)["closed_at"] is None  # unfilled ladder rungs (void -> pending) leave no close
    world.clock.advance(minutes=30)
    world.price("AAA", 104, spread=0.02)
    set_value(world, s.entry_debit + 0.6 * (5 - s.entry_debit), short_mid=2.0)
    res = run(m.monitor())
    assert res.exits[0][1] == "profit_target" and s.st is StructState.CLOSED
    _check_in_step(st, ledger, m)
    row = ledger.get(s.id)
    assert row["realised_usd"] == pytest.approx(s.realized_pnl)
    assert "close" in _kinds(ledger, s.id)
    assert any(o["client_order_id"] == s.close_client_id for o in ledger.orders(s.id))
    assert [r["structure_id"] for r in ledger.closed()] == [s.id]


def test_expiry_writes_through(world, tmp_path):
    st, book, ledger = _store(tmp_path, world, ON)
    m, s = _open(world, tmp_path, book)
    world.price("AAA", 90, spread=0.02)
    world.alpaca.settle_option_expiry(C100)
    world.alpaca.settle_option_expiry(C105)
    rep = run(m.reconcile())
    assert s.id in rep.closed and s.exit_reason == "expired"
    _check_in_step(st, ledger, m)
    assert "expiry" in _kinds(ledger, s.id)
    assert ledger.get(s.id)["realised_usd"] == pytest.approx(s.realized_pnl)


def test_early_assignment_repair_writes_through(world, tmp_path):
    covers = []
    st, book, ledger = _store(tmp_path, world, ON)
    m, s = _open(world, tmp_path, book, covers=covers)
    world.clock.advance(minutes=20)
    world.price("AAA", 112, spread=0.02)
    requote(world, C100, 12.3)
    requote(world, C105, 7.3)
    world.alpaca.assign_early(C105)
    res = run(m.monitor())
    assert res.repairs and s.st is StructState.CLOSED
    _check_in_step(st, ledger, m)
    kinds = _kinds(ledger, s.id)
    assert kinds.index("open") < len(kinds) - 1 and ledger.get(s.id)["state"] == "closed"
    assert ledger.get(s.id)["closed_at"] is not None


def test_adoption_writes_through(world, tmp_path):
    st, book, ledger = _store(tmp_path, world, ON)
    world.clock.set_et(2026, 11, 23, 10, 0)
    a = world.alpaca
    exp = date(2026, 11, 27)
    world.price("GGG", 930, spread=0.1)
    for k in (920, 940):
        a.add_option_contract("GGG", exp, "call", k)
    lng, sht = occ_symbol("GGG", exp, "call", 920), occ_symbol("GGG", exp, "call", 940)
    a.set_option_quote(lng, 14.0, 14.4)
    a.set_option_quote(sht, 5.0, 5.4)
    a.seed_position(lng, 1, 12.0)
    a.seed_position(sht, -1, 6.0)
    m = make_manager(world, tmp_path, store=book, universe=("GGG",))
    run(m.reconcile())
    adopted = [s for s in m.structures if s.source == "adopted"]
    assert adopted
    _check_in_step(st, ledger, m)
    for s in adopted:
        assert _kinds(ledger, s.id)[0] == "adopt"
        assert st.kv_get(MIRROR_KEY)["structures"][0]["source"] == "adopted"


def test_save_is_one_transaction(world, tmp_path, monkeypatch):
    st, book, ledger = _store(tmp_path, world, ON)
    m, s = _open(world, tmp_path, book)
    before = (st.kv_get(FULL_KEY), st.kv_get(MIRROR_KEY), ledger.get(s.id), len(ledger.events(s.id)))

    def boom(*a, **k):
        raise RuntimeError("mirror write failed")
    monkeypatch.setattr(OptionsLedger, "_write_mirror", boom)
    s.notes.append("x")
    s.state = StructState.UNKNOWN.value
    with pytest.raises(RuntimeError):
        book.save(m.structures, m.cooldowns, m.meta)
    assert (st.kv_get(FULL_KEY), st.kv_get(MIRROR_KEY), ledger.get(s.id), len(ledger.events(s.id))) == before


# ------------------------------------------------------------------ boot gate
def test_old_code_write_trips_the_gate_until_reconcile(world, tmp_path):
    st, book, ledger = _store(tmp_path, world, ON)
    m, s = _open(world, tmp_path, book)
    # a rollback: 691e98a rewrites the mirror (here: it bumped close_attempts and cleared nothing else)
    blob = st.kv_get(MIRROR_KEY)
    blob["structures"][0]["close_attempts"] = 3
    blob["structures"][0]["state"] = "closing"
    st.kv_set(MIRROR_KEY, blob)
    assert ledger.foreign_mirror()
    m2 = make_manager(world, tmp_path, store=book)
    s2 = m2.get(s.id)
    assert s2.st is StructState.CLOSING and s2.close_attempts == 3  # old code's view of state wins
    assert s2.family == s.family  # desk-only fields come from v2
    assert m2.meta.get("rebuild") and "rebuilt" in (m2.open_blocker() or "")
    assert s.id in m2.meta["ledger_foreign_mirror"]["changed"]
    run(m2.reconcile())
    assert "rebuilt" not in (m2.open_blocker() or "") and not m2.meta.get("rebuild")
    assert not ledger.foreign_mirror()  # the reconcile's save rewrote the mirror


def test_first_switch_on_imports_the_old_book(world, tmp_path):
    st, book, _ = _store(tmp_path, world, OFF)
    m, s = _open(world, tmp_path, book)
    st.close()
    st2, book2, ledger2 = _store(tmp_path, world, ON)
    assert ledger2.get(s.id) is not None  # import_book ran at boot
    m2 = make_manager(world, tmp_path, store=book2)
    assert m2.get(s.id).st is s.st and m2.meta.get("rebuild")
    run(m2.reconcile())
    _check_in_step(st2, ledger2, m2)
    st2.close()
    st3, book3, ledger3 = _store(tmp_path, world, ON)
    assert boot_options_ledger(ledger3) == []  # v2 present: no second import
    assert not make_manager(world, tmp_path, store=book3).meta.get("rebuild")
