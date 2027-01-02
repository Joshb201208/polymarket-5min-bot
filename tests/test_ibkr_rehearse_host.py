"""Two rehearse defects first seen on a real host (31 Dec 2026), each tested on the real
path: (1) the rollback-witness item over a real SqliteOrderStore file and a real
provisioned witness file, read through the real ``_read_only_store`` (no fake store, no
stubbed ``s2_rollback_witness_intact``); (2) the spend-proof item fed by a real
``settled_usd.SpendProof`` of each state. Synthetic fixtures only."""

from __future__ import annotations

import io
import json
import re
import shutil
from types import SimpleNamespace

import pytest

from stock_agent.ibkr import settled_usd as su
from stock_agent.ibkr import write_interlock as wil
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture
from tests.test_ibkr_rearm import _held, _readback
from tests.test_ibkr_stage2_bracket import run, s2  # noqa: F401

WITNESS_ITEM = "rollback witness intact on the real orders DB"
SPEND_ITEM = "settled-cash parse (spend proof)"


def _lines(text: str) -> dict[str, str]:
    got = {}
    for ln in text.splitlines():
        if ln.startswith(("PASS  ", "FAIL  ")):
            name = ln[6:].split("  (")[0]
            got[name] = ln
    return got


def _real_orders_db(data):
    """A real orders DB file in ``data``; the autouse witness fixture provisions its real
    witness file (outside ``data``) with the production stage2_witness.provision."""
    from stock_agent import ibkr_operator as op
    from stock_agent.ibkr import stage2_witness
    from stock_agent.ibkr.orders_store import SqliteOrderStore

    store = SqliteOrderStore(data / op.ORDER_DB)
    cfg = store.s2_witness
    assert cfg is not None and cfg.path is not None and cfg.path.exists()     # a real witness file
    assert stage2_witness.read(cfg.path) is not None
    store.close()
    return cfg


@pytest.mark.parametrize("case", ["intact", "witness_missing"])
def test_the_witness_item_reads_the_real_orders_db_and_witness_file(tmp_path, case):
    from stock_agent import ibkr_operator as op

    data = tmp_path / "data"
    data.mkdir()
    cfg = _real_orders_db(data)
    if case == "witness_missing":
        cfg.path.unlink()
    before = {p.name: p.read_bytes() for p in data.iterdir()}
    config = SimpleNamespace(DATA_DIR=str(data))
    args = SimpleNamespace(readback=None, stop_perm=None, oca_digest=None, interlock_sha256=None)
    out = io.StringIO()
    assert op._rehearse_locked(data, args, config, out) == 1     # no held record / readback: stops early
    line = _lines(out.getvalue())[WITNESS_ITEM]
    if case == "intact":
        assert line == f"PASS  {WITNESS_ITEM}"
    else:
        assert line.startswith(f"FAIL  {WITNESS_ITEM}") and re.search("missing|not provisioned", line)
    assert "Error" not in line                                    # never an exception category
    assert not any((data / (op.ORDER_DB + s)).exists() for s in ("-wal", "-shm"))   # the immutable branch
    assert {p.name: p.read_bytes() for p in data.iterdir()} == before          # strict: nothing written


def test_the_read_only_store_carries_the_witness_attribute(tmp_path):
    from stock_agent import ibkr_operator as op
    from stock_agent.ibkr import stage2_witness

    data = tmp_path / "data"
    data.mkdir()
    cfg = _real_orders_db(data)
    ro = op._read_only_store(data / op.ORDER_DB)
    try:
        stage2_witness.attach(ro, SimpleNamespace(DATA_DIR=str(data)))
        assert ro.s2_witness == cfg
        assert ro.s2_rollback_witness_intact() is None
    finally:
        ro._db.close()


@pytest.mark.parametrize("state", [su.PROVEN, su.REFUSED, su.NEGATIVE])
def test_the_spend_proof_item_passes_only_a_proven_proof(tmp_path, monkeypatch, s2, state):  # noqa: F811
    from stock_agent import ibkr_operator as op

    async def setup():
        return await _held(tmp_path, monkeypatch)
    ib, c, path = run(setup())
    data = tmp_path / "rh"
    data.mkdir()
    src = path.parent / path.name.replace(".write-interlock", "")
    shutil.copy2(src, data / op.ORDER_DB)
    shutil.copy2(path, data / (op.ORDER_DB + ".write-interlock"))
    rb = tmp_path / "rb.json"
    rb.write_text(json.dumps(run(_readback(c))))
    rb.chmod(0o600)
    proof = su.SpendProof(state, source="multi", reason=None if state == su.PROVEN else "synthetic")

    async def bundle():
        return [], None, c.now(), None
    monkeypatch.setattr(c, "_account_bundle", bundle)
    monkeypatch.setattr(c, "spend_proof", lambda at, read: proof)
    args = SimpleNamespace(readback=str(rb), stop_perm=None, oca_digest=None, interlock_sha256=wil.file_sha256(path))
    out = io.StringIO()
    op._rehearse_locked(data, args, None, out, lambda config, store, fills: c)
    line = _lines(out.getvalue())[SPEND_ITEM]
    if state == su.PROVEN:
        assert line == f"PASS  {SPEND_ITEM}"
    else:
        assert line.startswith(f"FAIL  {SPEND_ITEM}") and state in line


def _witness_run(data):
    from stock_agent import ibkr_operator as op

    args = SimpleNamespace(readback=None, stop_perm=None, oca_digest=None, interlock_sha256=None)
    out = io.StringIO()
    op._rehearse_locked(data, args, SimpleNamespace(DATA_DIR=str(data)), out)
    return _lines(out.getvalue())[WITNESS_ITEM]


def test_both_sidecars_present_the_read_sees_the_wal_and_creates_nothing(tmp_path):
    """Both -wal and -shm exist: the plain mode=ro open (never immutable), which reads
    un-checkpointed WAL content. Here the WAL alone removes the witness salt row, so the
    witness answer changes; the main file alone (immutable) would still read intact."""
    import sqlite3

    from stock_agent import ibkr_operator as op
    from stock_agent.ibkr import stage2_witness
    from stock_agent.ibkr.orders_store import SqliteOrderStore

    data = tmp_path / "data"
    data.mkdir()
    db = data / op.ORDER_DB
    store = SqliteOrderStore(db)                       # stays open: the WAL is never checkpointed
    try:
        store._db.execute("PRAGMA wal_autocheckpoint=0")
        store._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")          # the main file has everything
        assert _witness_run(data) == f"PASS  {WITNESS_ITEM}"         # the control: intact
        store._db.execute("DELETE FROM adapter_state WHERE key=?", (stage2_witness.SALT_KEY,))
        assert (data / (op.ORDER_DB + "-wal")).stat().st_size > 0      # the change is in the WAL only
        imm = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
        try:                                                        # the main file alone still has it
            assert imm.execute("SELECT 1 FROM adapter_state WHERE key=?", (stage2_witness.SALT_KEY,)).fetchone()
        finally:
            imm.close()
        before = {p.name: p.read_bytes() for p in data.iterdir() if not p.name.endswith(("-wal", "-shm"))}
        names = {p.name for p in data.iterdir()}
        line = _witness_run(data)
        assert line.startswith(f"FAIL  {WITNESS_ITEM}") and "Error" not in line       # the WAL was read
        assert {p.name for p in data.iterdir()} == names                               # no new file
        assert {p.name: p.read_bytes() for p in data.iterdir() if p.name in before} == before
    finally:
        store.close()


@pytest.mark.parametrize("present", ["-wal", "-shm"])
def test_exactly_one_sidecar_uses_the_plain_read_only_open(tmp_path, present):
    """Exactly one sidecar: the plain mode=ro open (not immutable). sqlite MAY create the
    missing partner in this case (asserted as it really happens; reviewers rule on it).
    Every non-sidecar file stays byte-identical."""
    from stock_agent import ibkr_operator as op

    data = tmp_path / "data"
    data.mkdir()
    _real_orders_db(data)                               # closed cleanly: neither sidecar left
    assert not any((data / (op.ORDER_DB + s)).exists() for s in ("-wal", "-shm"))
    (data / (op.ORDER_DB + present)).write_bytes(b"")  # as the host's 0-byte -wal
    before = {p.name: p.read_bytes() for p in data.iterdir() if not p.name.endswith(("-wal", "-shm"))}
    line = _witness_run(data)
    created = {p.name for p in data.iterdir()} - set(before) - {op.ORDER_DB + present}
    assert line == f"PASS  {WITNESS_ITEM}"
    partner = {"-wal": "-shm", "-shm": "-wal"}[present]
    assert created == {op.ORDER_DB + partner}           # sqlite created the missing partner
    assert {p.name: p.read_bytes() for p in data.iterdir() if p.name in before} == before
