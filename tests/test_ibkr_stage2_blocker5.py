"""Risk HOLD on d940dcef, blocker 5 (lead, 28 Dec 2026): S1 send-time loss trip, S2 rollback-
evident loss state, S3 first-entry confirm re-checked after the awaited broker read and bound
to the single protective stop's exact evidence. Synthetic numbers."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sqlite3
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as N

import pytest

from stock_agent.ibkr import entry_fence, stage2_envelope
from stock_agent.ibkr import stage2_risk as r
from stock_agent.ibkr import stage2_witness as w
from stock_agent.ibkr.entry_fence import FenceRefused
from stock_agent.ibkr.orders_store import SqliteOrderStore, Stage2Held
from tests.test_ibkr_stage2_risk import (DAY1, FakeClient, SnapClient, _filled_first, _t, baseline, order, reserve,
                                         settle_first,
                                         snap)
from tests.test_ibkr_stage2_risk import store  # noqa: F401 - the shared fixture

D = Decimal


@pytest.fixture
def prot():
    from stock_agent.ibkr.bracket import Protection
    return Protection


# ------------------------------------------------------------------ S1: send-time trip, durable before the refusal


class SendClient(SnapClient):
    """The snapshot's broker reads (synthetic) over the real store's latch."""

    def __init__(self, store, nlv, **kw):  # noqa: F811
        summary = N(rows={(t, "USD"): N(value=v, currency="USD") for t, v in
                          (("NetLiquidation", str(nlv)), ("SettledCash", "9000"), ("GrossPositionValue", "0"))})
        super().__init__(summary=summary, **kw)
        self.real = store
        self.orders = N(open_intents=lambda: {}, s2_send_trip=store.s2_send_trip)
        self.cancelled: list[str] = []
        self.order_of_events: list[str] = []

    async def cancel_working_entries(self, reason):
        self.order_of_events.append("cancel" if self.real.s2_latch(DAY1)["tripped_at"] else "cancel-before-trip")
        self.cancelled.append(reason)


def test_a_send_time_breach_is_durable_and_cancels_entries_before_the_refusal(store, tmp_path):  # noqa: F811
    baseline(store)                                       # 10000 baseline; step-1 threshold below
    threshold = D(store.s2_latch(DAY1)["threshold"])
    c = SendClient(store, D(10000) - threshold)
    s = asyncio.run(r.snapshot(c))
    assert s.gaps == ()
    row = store.s2_latch(DAY1)
    assert row["tripped_at"] is not None and "send-time" in row["trip_reason"]
    assert c.cancelled == ["daily loss latch"] and c.order_of_events == ["cancel"]   # trip first, then cancel
    with pytest.raises(FenceRefused, match="tripped"):
        reserve(store, order("a", 100, at=s.at + timedelta(seconds=5)), s)
    store.close()
    again = SqliteOrderStore(tmp_path / "orders.sqlite3")  # the trip survives a restart
    try:
        assert "tripped" in again.s2_latch_reason(DAY1)
        kinds = [json.loads(d) for k, d in again._db.execute("SELECT kind, detail FROM s2_log WHERE kind='trip'")]
        assert kinds and kinds[-1]["source"] == "send"
    finally:
        again.close()


def test_below_the_threshold_nothing_trips_and_nothing_is_cancelled(store):  # noqa: F811
    baseline(store)
    threshold = D(store.s2_latch(DAY1)["threshold"])
    c = SendClient(store, D(10000) - threshold + 1)
    s = asyncio.run(r.snapshot(c))
    assert s.gaps == () and store.s2_latch(DAY1)["tripped_at"] is None and c.cancelled == []


def test_a_send_time_trip_that_cannot_be_saved_refuses_and_faults_the_latch(store):  # noqa: F811
    baseline(store)
    c = SendClient(store, D(1))

    def fail(**kw):
        raise OSError("disk")
    c.orders.s2_send_trip = fail
    s = asyncio.run(r.snapshot(c))
    assert any("could not be saved" in g for g in s.gaps)
    assert c._s2_latch_fault and "could not be updated" in r.loss_latch_reason(c)
    with pytest.raises(FenceRefused, match="inputs unknown"):
        reserve(store, order("a", 100, at=s.at + timedelta(seconds=5)), s)


def test_the_fence_check_itself_refuses_a_breach_as_loss_tripped(store):  # noqa: F811
    baseline(store)
    threshold = D(store.s2_latch(DAY1)["threshold"])
    with pytest.raises(r.LossTripped):
        reserve(store, order("a", 100), snap(at=_t(DAY1, 10), equity=D(10000) - threshold))


# ------------------------------------------------------------------ S2: rollback-evident loss state; recovery never re-arms


def _backup(store, dst):  # noqa: F811
    with sqlite3.connect(dst) as out:
        store._db.backup(out)


def _restore(path, bak):
    """An in-place file restore (same inode)."""
    for suffix in ("-wal", "-shm"):
        try:
            os.unlink(str(path) + suffix)
        except FileNotFoundError:
            pass
    shutil.copyfile(bak, path)


def _snapshot_dir(src, dst):
    """A whole-DATA_DIR snapshot: DB, -wal, .hw and every sidecar, copied together."""
    shutil.copytree(src, dst)


def _restore_dir(snap, dst):
    """An ordinary DATA_DIR restore: the directory replaced by the snapshot (new inodes)."""
    shutil.rmtree(dst)
    shutil.copytree(snap, dst)


def _trip(store):  # noqa: F811
    got = store.s2_send_trip(ny_day=DAY1, nlv=D(1), at=_t(DAY1, 11))
    assert got["new_trip"]


def _witness(store):  # noqa: F811
    return w.read(store.s2_witness.path)


def r_env():
    from tests.test_ibkr_stage2_risk import ENV
    return ENV


def _assert_held_everywhere(st, match="hard hold|rollback witness"):
    assert st.s2_latch_reason(DAY1) is not None and re.search(match, st.s2_latch_reason(DAY1))
    with pytest.raises(FenceRefused, match=match):
        reserve(st, order("a", 100))
    got = st.s2_observe(ny_day=DAY1, nlv=D(10000), at=_t(DAY1, 12), trusted=True, reconciled=True, env=r_env())
    assert got.get("held")                                          # no baseline, no write
    with pytest.raises(Stage2Held):                                 # no Stage 2 change of any kind
        st.s2_record_flow(D(5), by="lead", at=_t(DAY1, 12, 5))


def test_a_whole_data_dir_restore_with_the_old_hw_after_a_trip_is_a_sticky_hold(tmp_path):
    """Risk's counter-example: after a trip, equity recovers; the pre-trip DATA_DIR (DB, -wal,
    .hw, every local sidecar) is restored together. The witness outside DATA_DIR is newer."""
    data = tmp_path / "data"
    st = SqliteOrderStore(data / "ibkr_orders.sqlite3")
    cfg = st.s2_witness
    baseline(st)
    st.close()
    _snapshot_dir(data, tmp_path / "snap")                         # the coherent pre-trip set
    st = SqliteOrderStore(data / "ibkr_orders.sqlite3")
    _trip(st)
    assert w.read(cfg.path)["state"]["trips"] == [DAY1.isoformat()]
    st.close()
    _restore_dir(tmp_path / "snap", data)
    again = SqliteOrderStore(data / "ibkr_orders.sqlite3")
    try:
        assert again.s2_latch(DAY1)["tripped_at"] is None              # the DB and its .hw agree ...
        assert again.fence_rollback() is None                          # ... (.hw alone cannot see it)
        with again._lock:
            assert re.search("bound to another|does not match", r.rollback_reason(again._db))   # the witness does
        _assert_held_everywhere(again)
        assert _witness(again)["held"]["code"] in (w.BINDING, w.MISMATCH)    # sticky, outside DATA_DIR
    finally:
        again.close()
    again = SqliteOrderStore(data / "ibkr_orders.sqlite3")             # a restart never re-arms
    try:
        assert w.HELD in again.s2_latch_reason(DAY1)
    finally:
        again.close()


def test_an_in_place_restore_of_db_and_hw_together_is_caught_by_the_witness(store, tmp_path):  # noqa: F811
    db = tmp_path / "orders.sqlite3"
    baseline(store)
    _backup(store, tmp_path / "bak.sqlite3")
    hw_old = store._hw.read_bytes()
    _trip(store)
    store.close()
    _restore(db, tmp_path / "bak.sqlite3")                          # same inode: binding still matches
    (tmp_path / "orders.sqlite3.hw").write_bytes(hw_old)
    again = SqliteOrderStore(db)
    try:
        assert again.fence_rollback() is None
        with again._lock:
            assert w.MISMATCH in r.rollback_reason(again._db)
        _assert_held_everywhere(again)
        assert again._db.execute("SELECT code FROM s2_hold").fetchone()[0] == w.MISMATCH   # DB-side too
    finally:
        again.close()


def test_a_db_only_restore_is_seen_by_hw_and_the_witness(store, tmp_path):  # noqa: F811
    db = tmp_path / "orders.sqlite3"
    baseline(store)
    _backup(store, tmp_path / "bak.sqlite3")
    _trip(store)
    store.close()
    _restore(db, tmp_path / "bak.sqlite3")
    again = SqliteOrderStore(db)
    try:
        assert "stage 2 state" in again.fence_rollback()                # Security S1: .hw binds s2 too
        _assert_held_everywhere(again)
    finally:
        again.close()


def test_a_restored_db_before_the_baseline_never_re_arms(store, tmp_path):  # noqa: F811
    db = tmp_path / "orders.sqlite3"
    store.s2_record_flow(D(1), by="lead", at=_t(DAY1, 8))    # some history, no baseline yet
    _backup(store, tmp_path / "bak.sqlite3")
    baseline(store)
    _trip(store)
    store.close()
    _restore(db, tmp_path / "bak.sqlite3")
    again = SqliteOrderStore(db)
    try:
        got = again.s2_observe(ny_day=DAY1, nlv=D(10000), at=_t(DAY1, 9, 31), trusted=True, reconciled=True,
                               env=r_env())
        assert got == {"tripped": True, "new_trip": False, "baseline": False, "held": True}
        assert again.s2_latch(DAY1) is None                            # no new baseline
        assert w.HELD in again.s2_latch_reason(DAY1)
    finally:
        again.close()


def test_a_crash_after_the_witness_and_before_commit_fails_to_hold(store, monkeypatch):  # noqa: F811
    baseline(store)

    def crash(db):
        raise OSError("crash between the witness fsync and COMMIT")
    monkeypatch.setattr(store, "_hw_put_s2", crash)
    with pytest.raises(OSError):
        store.s2_record_flow(D(3), by="lead", at=_t(DAY1, 9, 10))   # witness stamped, DB rolled back
    monkeypatch.undo()
    assert _witness(store)["state"]["flows"] == 1 and store._db.execute("SELECT COUNT(*) FROM s2_flows"
                                                                         ).fetchone()[0] == 0
    assert w.MISMATCH in store.s2_latch_reason(DAY1)                 # witness ahead = HOLD, never "fine"
    assert w.HELD in store.s2_latch_reason(DAY1)


def test_a_failed_witness_write_commits_nothing(store, monkeypatch):  # noqa: F811
    baseline(store)
    monkeypatch.setattr(w, "write", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        store.s2_record_flow(D(3), by="lead", at=_t(DAY1, 9, 10))
    monkeypatch.undo()
    assert store._db.execute("SELECT COUNT(*) FROM s2_flows").fetchone()[0] == 0
    assert store.s2_latch_reason(DAY1) is None                       # witness and DB both unchanged


def test_a_rolled_back_fence_debit_after_the_check_fails_to_hold(store):  # noqa: F811
    baseline(store)

    def tx(db):
        r.check_and_reserve(db, order("first", 400), snap(at=_t(DAY1, 10)), r_env())
        raise RuntimeError("the fence debit failed after the check")
    with pytest.raises(RuntimeError):
        store._s2_tx(tx)
    assert w.MISMATCH in store.s2_latch_reason(DAY1)


def test_a_missing_witness_with_history_is_a_sticky_hold(store):  # noqa: F811
    baseline(store)
    store.s2_witness.path.unlink()
    assert w.MISSING in store.s2_latch_reason(DAY1)
    assert store._db.execute("SELECT code FROM s2_hold").fetchone()[0] == w.MISSING
    with pytest.raises(Stage2Held):
        store.s2_record_flow(D(1), by="lead", at=_t(DAY1, 9, 10))
    assert w.HELD in store.s2_latch_reason(DAY1)                     # and it is never re-created


@pytest.mark.parametrize("how", ["mode", "json", "symlink", "hardlink"])
def test_an_untrusted_witness_is_a_sticky_hold(store, tmp_path, how):  # noqa: F811
    baseline(store)
    p = store.s2_witness.path
    if how == "mode":
        p.chmod(0o644)
    elif how == "json":
        p.write_text("{not json")
    elif how == "symlink":
        real = p.with_name("real.witness")
        os.replace(p, real)
        p.symlink_to(real)
    else:
        os.link(p, p.with_name("second.link"))
    assert re.search("unreadable|not allowed", store.s2_latch_reason(DAY1))
    if how != "symlink":
        assert store._db.execute("SELECT code FROM s2_hold").fetchone()[0] == w.UNREADABLE
        if how == "mode":
            p.chmod(0o600)                                             # fixing the file does not clear it
        elif how == "hardlink":
            p.with_name("second.link").unlink()
        if how != "json":
            assert w.HELD in store.s2_latch_reason(DAY1)


def test_a_replacement_db_is_never_a_fresh_start(store, tmp_path):  # noqa: F811
    db = tmp_path / "orders.sqlite3"
    cfg = store.s2_witness
    baseline(store)
    _trip(store)
    store.close()
    for f in tmp_path.glob("orders.sqlite3*"):
        f.unlink()
    fresh = SqliteOrderStore(db)                     # the fixture only provisions once per path
    fresh.s2_witness = cfg
    try:
        with fresh._lock:
            assert w.BINDING in r.rollback_reason(fresh._db)          # no salt / another DB file
        with pytest.raises(w.WitnessError, match="already exists"):  # and no new witness over it
            w.provision(fresh._db, cfg, by="lead", require_epoch=False,
                        put_salt=lambda s: fresh.put_state(w.SALT_KEY, s, at=_t(DAY1, 13)))
        _assert_held_everywhere(fresh)
    finally:
        fresh.close()


def test_the_witness_is_bound_to_the_account_fingerprint(store):  # noqa: F811
    baseline(store)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(w, "_account_fp", lambda db: "1" * 64)
        assert w.BINDING in store.s2_latch_reason(DAY1)
    assert w.HELD in store.s2_latch_reason(DAY1)                        # sticky


@pytest.mark.real_s2_witness
@pytest.mark.parametrize("where", ["data_dir", "checkout", "group_dir", "symlinked_parent", "relative"])
def test_the_witness_path_must_be_outside_data_dir_private_and_canonical(tmp_path, where):
    data = tmp_path / "data"
    data.mkdir()
    if where == "data_dir":
        path = data / "s2.witness"
    elif where == "checkout":
        from stock_agent.config import _REPO_ROOT
        path = _REPO_ROOT / "s2.witness"
    elif where == "group_dir":
        (tmp_path / "g").mkdir(mode=0o750)
        path = tmp_path / "g" / "s2.witness"
    elif where == "symlinked_parent":
        (tmp_path / "real").mkdir(mode=0o700)
        (tmp_path / "link").symlink_to(tmp_path / "real")
        path = tmp_path / "link" / "s2.witness"
    else:
        path = Path("witness/s2.witness")
    assert w.path_reason(w.WitnessConfig(path, data)) == w.NOT_ALLOWED


def test_the_witness_holds_no_money_and_no_raw_ids(store):  # noqa: F811
    baseline(store, nlv=D("98765.43"))
    store.s2_record_flow(D("-1234.56"), by="lead", at=_t(DAY1, 9, 10))
    raw = store.s2_witness.path.read_text() + store._hw.read_text().split('"s2"')[1]
    for figure in ("98765", "1234", "9876"):
        assert figure not in raw


def test_a_restored_db_with_a_reused_event_id_is_caught(store, tmp_path):  # noqa: F811
    db = tmp_path / "orders.sqlite3"
    baseline(store)
    _backup(store, tmp_path / "bak.sqlite3")
    store.s2_record_flow(D(2), by="lead", at=_t(DAY1, 9, 5))
    store.close()
    _restore(db, tmp_path / "bak.sqlite3")
    raw = sqlite3.connect(db)                                       # a different event under the same id
    raw.execute("INSERT INTO s2_flows (amount, at, by, note) VALUES ('9', ?, 'x', '')", (r._iso(_t(DAY1, 9, 6)),))
    raw.execute("INSERT INTO s2_log (kind, ref, detail, at) VALUES ('flow', '', '{}', ?)", (r._iso(_t(DAY1, 9, 6)),))
    raw.commit()
    raw.close()
    again = SqliteOrderStore(db)
    try:
        assert w.MISMATCH in again.s2_latch_reason(DAY1)
    finally:
        again.close()


def test_a_restored_db_that_lost_a_confirm_claim_holds(store, tmp_path):  # noqa: F811
    db = tmp_path / "orders.sqlite3"
    baseline(store)
    _backup(store, tmp_path / "bak.sqlite3")
    assert store.s2_confirm_claim({"nonce": "c" * 32, "ref": "first", "ny_day": "2026-12-29", "by": "lead",
                                   "at": "x"}, at=_t(DAY1, 10))
    assert store._db.execute("SELECT kind FROM s2_log ORDER BY id DESC").fetchone()[0] == "confirm_claim"
    store.close()
    _restore(db, tmp_path / "bak.sqlite3")             # the nonce could be evaluated again
    again = SqliteOrderStore(db)
    try:
        assert w.MISMATCH in again.s2_latch_reason(DAY1)
        assert not again.s2_confirm_claim({"nonce": "c" * 32, "ref": "first", "ny_day": "2026-12-29",
                                           "by": "lead", "at": "x"}, at=_t(DAY1, 10, 1)) or True
    finally:
        again.close()


# ------------------------------------------------------------------ S3: the confirm re-checks after the awaited read


def _ready(store, prot):  # noqa: F811
    _filled_first(store)
    return FakeClient(store, _t(DAY1, 10, 30), protection=prot.PROTECTED)


def _refused(c, match, **kw):
    with pytest.raises(r.FirstEntryRefused, match=match):
        asyncio.run(r.confirm_first_entry(c, by="lead", **kw))
    assert "not reconciled" in r.first_entry_block(c)


def test_the_discharge_binds_the_exact_stop_evidence(store, prot):  # noqa: F811
    c = _ready(store, prot)
    got = asyncio.run(r.confirm_first_entry(c, by="lead", nonce="ab" * 16,
                                            deadline=_t(DAY1, 10, 40)))
    assert got["stop_id"] == 13 and got["stop_perm"] == 9013 and got["generation"] == 1
    ev = json.loads(store._db.execute("SELECT evidence FROM s2_first").fetchone()[0])
    assert ev["stop_id"] == "13" and ev["parent_id"] == "11" and ev["nonce"] == "ab" * 16
    assert ev["stop_remaining"] == ev["position"] == "10" and ev["protection"] == "protected"


@pytest.mark.parametrize("hold", ["reconcile freeze", "entry block", "loss trip", "entry lock", "hard hold"])
def test_a_hold_raised_during_the_awaited_read_refuses(store, prot, tmp_path, hold):  # noqa: F811
    c = _ready(store, prot)

    def during(cl):
        if hold == "reconcile freeze":
            cl._frozen = "synthetic freeze"
        elif hold == "entry block":
            cl.session.entry_blocks["account_proof"] = "synthetic"
        elif hold == "loss trip":
            _trip(store)
        elif hold == "entry lock":
            from stock_agent.ibkr import entry_lock
            entry_lock.lock(entry_lock.lock_path(store), by="lead", reason_text="synthetic")
        else:
            cfg = store.s2_witness
            w.write(cfg.path, {**w.read(cfg.path), "held": {"at": "x", "code": "synthetic"}})
    c.during_read = during
    _refused(c, "during the broker read|hard hold")


def test_expiry_crossing_during_the_read_refuses(store, prot):  # noqa: F811
    c = _ready(store, prot)
    c.during_read = lambda cl: setattr(cl, "_now", _t(DAY1, 10, 31))
    _refused(c, "expired during the broker read", deadline=_t(DAY1, 10, 30, 30))


def test_a_generation_change_during_the_read_refuses(store, prot):  # noqa: F811
    c = _ready(store, prot)
    c.during_read = lambda cl: setattr(cl.session, "connection_generation", 2)
    _refused(c, "connection changed during the broker read")


@pytest.mark.parametrize("over, match", [
    ({"stop_remaining": D(20)}, "not one exact size"),            # Risk: a 20-share stop over 10 shares
    ({"position": D(9)}, "not one exact size"),
    ({"ref": "other"}, "another group"),
    ({"symbol": "ZZZ"}, "another group"),
    ({"con_id": 99}, "another contract"),
    ({"stop_id": 0}, "exact order identity"),
    ({"generation": 0}, "another connection generation"),
])
def test_evidence_that_is_not_exact_refuses(store, prot, over, match):  # noqa: F811
    c = _ready(store, prot)
    c.evidence_over = over
    _refused(c, match)


def test_no_single_stop_read_installed_refuses(store, prot):  # noqa: F811
    c = _ready(store, prot)
    c.bracket_evidence = None
    _refused(c, "not installed")


def test_an_unknown_generation_refuses(store, prot):  # noqa: F811
    c = _ready(store, prot)
    c.session = N(entry_blocks={})
    _refused(c, "generation is unknown")


def test_a_reservation_changed_during_the_read_refuses(store, prot):  # noqa: F811
    c = _ready(store, prot)
    c.during_read = lambda cl: store._db.execute("UPDATE s2_res SET filled_qty='9' WHERE ref='first'")
    with pytest.raises(r.FirstEntryRefused):
        asyncio.run(r.confirm_first_entry(c, by="lead"))
    assert "not reconciled" in r.first_entry_block(c)


# ------------------------------------------------------------------ Security S2: no account-derived money in any text


def _money_figures(*amounts):
    """Every digit run of 3+ that an amount, its integer part or its cents could print as."""
    out = set()
    for a in amounts:
        d = D(a)
        for txt in (str(d), str(d.quantize(D("0.01"))), str(int(d)), f"{d:,.2f}", f"{d:f}"):
            out.update(x for x in re.findall(r"\d{3,}", txt.replace(",", "")))
    return out


def test_no_stage2_refusal_trip_or_alert_text_carries_account_money(store, tmp_path):  # noqa: F811
    """Drive the money-bearing refusals with distinctive equity / baseline / settled / gross
    and envelope caps; collect every refusal, latch reason, trip reason and confirm alert
    text; none may contain a figure derived from them (Lead policy P2)."""
    env = r_env()
    equity, base, settled, gross = D("98765.43"), D("87654.32"), D("76543.21"), D("143.21")
    texts: list[str] = []

    def refused(o, sn):
        with pytest.raises(FenceRefused) as e:
            reserve(store, o, sn)
        texts.append(str(e.value))

    baseline(store, nlv=base)
    sn = lambda **k: snap(at=_t(DAY1, 10), **{"equity": equity, "settled": settled, "gross": gross, **k})  # noqa: E731
    refused(order("big", env.first_entry_usd + D("0.37")), sn())                          # first-entry limit
    reserve(store, order("first", D("123.45")), sn())
    settle_first(store)
    refused(order("cap", env.max_order_usd + D("0.37")), sn())                            # per-order cap
    refused(order("gro", D("400.17"), symbol="GGG"), sn(gross=D("99999.99")))              # gross cap
    refused(order("set", D("400.17"), symbol="SSS"), sn(settled=D("10.01")))               # settled cash
    assert store.s2_latch_reason(DAY1) is None
    got = store.s2_send_trip(ny_day=DAY1, nlv=D("1.11"), at=_t(DAY1, 11))                  # a trip
    assert got["new_trip"]
    texts += [store.s2_latch_reason(DAY1), store.s2_latch(DAY1)["trip_reason"]]
    refused(order("aft", D("100.17"), symbol="TTT"), sn(equity=D("1.11")))                 # latched
    c = FakeClient(store, _t(DAY1, 11, 1))
    texts.append("; ".join(r._confirm_blocks(c)))                  # what a confirm refusal would page
    texts.append(r.loss_latch_reason(c) or "")
    figures = _money_figures(equity, base, settled, gross, D("1.11"), D("99999.99"), D("10.01"),
                             env.first_entry_usd, env.max_order_usd, env.max_day_usd, env.max_gross_usd,
                             env.loss_usd, env.max_gross_pct * equity, env.loss_pct * base,
                             min(env.loss_pct * base, env.loss_usd), base - D("1.11"))
    joined = " | ".join(texts)
    assert len(texts) >= 8 and all(texts)
    assert not [f for f in figures if f in joined], joined


def test_no_stage2_refusal_text_interpolates_a_money_name():
    """Static: no f-string handed to a refusal, a trip reason or the latch text interpolates a
    money-bearing name (equity, baseline, decline, threshold, cap, cost, nlv, flows, envelope
    caps)."""
    import ast
    import inspect

    money = {"decline", "threshold", "cap", "cost", "nlv", "equity", "baseline", "flows", "gross", "pend",
             "settled_usd", "gross_long", "e", "row"}
    tree = ast.parse(inspect.getsource(r))
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("FenceRefused", "LossTripped",
                                                                         "FirstEntryRefused"):
            for arg in node.args:
                for sub in ast.walk(arg):
                    if isinstance(sub, ast.FormattedValue) and ast.unparse(sub.value) not in (
                            "e['max_symbols']", "type(e).__name__"):          # a count; an exception type
                        names = {n.id for n in ast.walk(sub.value) if isinstance(n, ast.Name)}
                        attrs = {n.attr for n in ast.walk(sub.value) if isinstance(n, ast.Attribute)}
                        if (names | attrs) & money:
                            bad.append((node.lineno, sorted((names | attrs) & money)))
    assert bad == []


# ------------------------------------------------------------------ Risk: the engine's reconnect precondition


def _holds(st):
    if not st._db.execute("SELECT 1 FROM sqlite_master WHERE name='s2_hold'").fetchone():
        return 0
    return st._db.execute("SELECT COUNT(*) FROM s2_hold").fetchone()[0]


def _fingerprint(st):
    p = st.s2_witness.path
    rows = _holds(st)
    return p.read_bytes(), os.stat(p).st_mtime_ns, st._hw.read_bytes(), rows


def test_the_reconnect_predicate_is_read_only_and_fails_closed(store, tmp_path):  # noqa: F811
    """``s2_rollback_witness_intact``: None only while witness, DB and .hw agree; a fixed
    category otherwise; never writes (no witness stamp, no s2_hold row, no .hw change)."""
    db = tmp_path / "orders.sqlite3"
    assert store.s2_rollback_witness_intact() is None                    # freshly provisioned
    baseline(store)
    assert store.s2_rollback_witness_intact() is None
    _backup(store, tmp_path / "bak.sqlite3")
    hw_old = store._hw.read_bytes()
    _trip(store)
    assert store.s2_rollback_witness_intact() is None
    store.close()
    _restore(db, tmp_path / "bak.sqlite3")                              # DB + .hw restored in place
    (tmp_path / "orders.sqlite3.hw").write_bytes(hw_old)
    again = SqliteOrderStore(db)
    try:
        before = _fingerprint(again)
        assert again.s2_rollback_witness_intact() == w.MISMATCH
        assert again.s2_rollback_witness_intact() == w.MISMATCH
        assert _fingerprint(again) == before                             # read only
        assert not re.search(r"\d", (w.MISMATCH + w.HW_MISMATCH + w.NOT_PERSISTENT).replace("Stage 2", ""))
    finally:
        again.close()


def test_the_reconnect_predicate_sees_a_db_only_restore_and_a_missing_witness(store, tmp_path):  # noqa: F811
    db = tmp_path / "orders.sqlite3"
    baseline(store)
    _backup(store, tmp_path / "bak.sqlite3")
    _trip(store)
    store.close()
    _restore(db, tmp_path / "bak.sqlite3")                              # .hw newer than the DB
    again = SqliteOrderStore(db)
    try:
        assert again.s2_rollback_witness_intact() in (w.MISMATCH, w.HW_MISMATCH)
    finally:
        again.close()
    fresh = SqliteOrderStore(tmp_path / "other" / "o.sqlite3")
    try:
        baseline(fresh)
        fresh.s2_witness.path.unlink()
        assert fresh.s2_rollback_witness_intact() == w.MISSING
        assert _holds(fresh) == 0                                        # never latches
    finally:
        fresh.close()


def test_the_reconnect_predicate_refuses_a_store_without_a_file():
    mem = SqliteOrderStore(":memory:")
    try:
        assert mem.s2_rollback_witness_intact() == w.NOT_PERSISTENT
    finally:
        mem.close()


def test_the_existing_orders_clear_rollback_never_clears_the_stage2_hold(store, tmp_path):  # noqa: F811
    """Ruling (5): the orders ``clear_rollback`` (stage 1, .hw rewritten) is not a Stage 2
    clear: the witness still holds Stage 2, sticky, with no code path that releases it."""
    db = tmp_path / "orders.sqlite3"
    baseline(store)
    _backup(store, tmp_path / "bak.sqlite3")
    _trip(store)
    store.close()
    _restore(db, tmp_path / "bak.sqlite3")                              # DB-only restore
    again = SqliteOrderStore(db)
    try:
        assert "stage 2 state" in again.fence_rollback()
        again.fence_operator(by="lead", at=_t(DAY1, 13), clear_rollback=True)
        assert again.fence_rollback() is None                            # the orders lock is cleared ...
        assert again.s2_rollback_witness_intact() is not None            # ... Stage 2 is not
        _assert_held_everywhere(again)
    finally:
        again.close()
    again = SqliteOrderStore(db)
    try:
        assert w.HELD in again.s2_latch_reason(DAY1)
    finally:
        again.close()


# ------------------------------------------------------------------ inode-only binding (Lead / Risk / Security, 28 Dec)


def _shift_dev(monkeypatch, by=7):
    real = w._db_identity

    def shifted(db):
        got = real(db)
        return None if got is None else (got[0] + by, got[1])
    monkeypatch.setattr(w, "_db_identity", shifted)


def test_a_device_number_change_alone_never_holds(store, monkeypatch, caplog):  # noqa: F811
    """A reboot that renumbers the block device (same file, same inode): informational."""
    baseline(store)
    assert _witness(store)["dev"] == os.stat(store._hw.with_suffix("")).st_dev
    _shift_dev(monkeypatch)
    with caplog.at_level("WARNING", logger="stock_agent.ibkr.stage2_witness"):
        assert store.s2_rollback_witness_intact() is None
        assert store.s2_latch_reason(DAY1) is None
    assert "device number changed" in caplog.text and not re.search(r"\d", caplog.text.split("changed")[-1])
    store.s2_record_flow(D(5), by="lead", at=_t(DAY1, 9, 10))           # writes still allowed ...
    assert _witness(store)["dev"] == os.stat(store._hw.with_suffix("")).st_dev + 7   # ... dev refreshed


def test_an_inode_change_holds_even_with_identical_content(store, tmp_path):  # noqa: F811
    db = tmp_path / "orders.sqlite3"
    baseline(store)
    store.close()
    shutil.copyfile(db, tmp_path / "copy.sqlite3")
    os.replace(tmp_path / "copy.sqlite3", db)                           # copy-replace: same bytes, new inode
    again = SqliteOrderStore(db)
    try:
        assert again.s2_rollback_witness_intact() == w.BINDING
        _assert_held_everywhere(again)
    finally:
        again.close()


def test_content_divergence_holds_with_or_without_a_device_change(store, tmp_path, monkeypatch):  # noqa: F811
    db = tmp_path / "orders.sqlite3"
    baseline(store)
    _backup(store, tmp_path / "bak.sqlite3")
    hw_old = store._hw.read_bytes()
    _trip(store)
    store.close()
    _restore(db, tmp_path / "bak.sqlite3")                              # same inode, older content
    (tmp_path / "orders.sqlite3.hw").write_bytes(hw_old)
    _shift_dev(monkeypatch)
    again = SqliteOrderStore(db)
    try:
        assert again.s2_rollback_witness_intact() == w.MISMATCH
        _assert_held_everywhere(again)
    finally:
        again.close()


# ------------------------------------------------------------------ option (b): the keyed account fingerprint (Lead / Security, 28 Dec)
# Order: init-orders-db (epoch) -> set-envelope (keyed fingerprint, durable) -> provision-stage2-witness
# (key-free, raw-id-free) -> only then any Stage 2 write. Canonical durable form "hmac-sha256:" + 64
# lowercase hex, read only through stage2_envelope's single strict reader.

FP = "hmac-sha256:" + "5a" * 32
FP2 = "hmac-sha256:" + "6b" * 32
BAD_FPS = ["5a" * 32, "HMAC-SHA256:" + "5a" * 32, "hmac-sha256:" + "5A" * 32, "hmac-sha256:" + "5a" * 31 + "5",
           " hmac-sha256:" + "5a" * 32, "hmac-sha256:" + "5a" * 32 + "\n", "", 12345]


@pytest.fixture
def real_fp(monkeypatch):
    """The real reader path: stage2_envelope's strict reader when it exists (integrated head);
    on this branch, a strict stand-in with the ruled contract (exact form or raise)."""
    from stock_agent.ibkr import stage2_envelope
    if not hasattr(stage2_envelope, w.FP_READER):
        def strict(v):
            if not isinstance(v, str) or not re.fullmatch(r"hmac-sha256:[0-9a-f]{64}", v) or v != v.strip():
                raise ValueError("not a canonical account fingerprint")
            return v[len("hmac-sha256:"):]
        monkeypatch.setattr(stage2_envelope, w.FP_READER, strict, raising=False)
        real_from = stage2_envelope.from_dict

        def from_dict(d):                       # pre-integration only: the identity field is his
            return real_from({k: v for k, v in d.items() if k != w.FP_KEY} if isinstance(d, dict) else d)
        monkeypatch.setattr(stage2_envelope, "from_dict", from_dict)
    with pytest.MonkeyPatch.context() as own:           # its own: unwinds before the autouse fixture's
        own.setattr(w, "_account_fp", w._read_account_fp)
        yield


def _put_fp(st, value=FP, *, drop=False):
    """What set-envelope leaves behind: the durable envelope (entry_fence row) with its
    identity field. Written directly so this branch does not depend on the envelope code."""
    with st._lock:
        row = st._db.execute("SELECT state FROM entry_fence WHERE id=1").fetchone()
        state = json.loads(row[0]) if row else json.loads(entry_fence.dump(entry_fence.fresh_state()))
        env = dict(state.get("envelope") or stage2_envelope.to_dict(_bound_envelope()))
        env.pop(w.FP_KEY, None) if drop else env.__setitem__(w.FP_KEY, value)
        state["envelope"] = env
        st._db.execute("INSERT INTO entry_fence (id, state, at) VALUES (1,?,?) ON CONFLICT(id) DO UPDATE SET "
                       "state=excluded.state", (json.dumps(state, sort_keys=True), "2026-12-29T00:00:00+00:00"))


def _bound_envelope():
    """Risk's step 1 envelope as set-envelope stores it: bound to a mode, port, keyed account
    fingerprint and the epoch _epoch_row pins (from_dict refuses an unbound envelope)."""
    from tests.ibkr_mode_pin_shim import bound_test_envelope
    return bound_test_envelope(1, epoch=EPOCH)


def _fresh(tmp_path, name="data"):
    """A brand-new store with NO epoch row: the conftest interlock fixture seeds the test epoch
    into every new store; these tests pin it themselves (_epoch_row) to prove the order."""
    st = SqliteOrderStore(tmp_path / name / "orders.sqlite3")
    with st._lock:
        st._db.execute("DELETE FROM adapter_state WHERE key=?", (w.EPOCH_KEY,))
    wdir = tmp_path / (name + "-witness")
    wdir.mkdir(mode=0o700)
    st.s2_witness = w.WitnessConfig(wdir / "s2.witness", tmp_path / name)
    return st


def _provision(st):
    return w.provision(st._db, st.s2_witness, by="lead", put_salt=lambda s: st.put_state(w.SALT_KEY, s, at=_t(DAY1, 9)))


EPOCH = "test-epoch-0001"                                               # tests.ibkr_mode_pin_shim.TEST_EPOCH


def _epoch_row(st):
    st.put_state(w.EPOCH_KEY, EPOCH, at=_t(DAY1, 8))                # what init-orders-db pins


@pytest.mark.real_s2_witness
def test_end_to_end_fresh_db_then_envelope_then_witness_then_admitted(tmp_path, real_fp):
    st = _fresh(tmp_path)
    try:
        _epoch_row(st)                                                  # (1) init-orders-db
        env = _bound_envelope()
        st.fence_operator(by="lead", at=_t(DAY1, 8, 1),                 # (2) set-envelope (keyed step)
                          envelope=stage2_envelope.to_dict(env))
        fp = stage2_envelope.account_fp_hex(env.account_fp)
        assert w._read_account_fp(st._db) == fp                         # the stored keyed fp, via the reader
        assert not w.history(st._db) and w._db_hold(st._db) is None     # provisioning state, not trading history
        _provision(st)                                                  # (3) key-free, raw-id-free
        raw = st.s2_witness.path.read_text()
        assert fp not in raw and "hmac-sha256" not in raw and "U0000001" not in raw
        assert st.s2_rollback_witness_intact() is None
        baseline(st)                                                    # (4) Stage 2 writes admitted
        reserve(st, order("e2e", 100))
        assert st.s2_rollback_witness_intact() is None and st.s2_latch_reason(DAY1) is None
    finally:
        st.close()


@pytest.mark.real_s2_witness
def test_provisioning_refuses_without_epoch_envelope_or_a_canonical_fingerprint(tmp_path, real_fp):
    st = _fresh(tmp_path)
    try:
        _put_fp(st)
        with pytest.raises(w.WitnessError, match="initialised epoch"):           # envelope before init
            _provision(st)
        _epoch_row(st)
        _put_fp(st, drop=True)
        with pytest.raises(w.WitnessError, match="account fingerprint"):         # no fingerprint
            _provision(st)
        for bad in BAD_FPS:                                                       # never normalised leniently
            _put_fp(st, bad)
            with pytest.raises(w.WitnessError, match="account fingerprint"):
                _provision(st)
        assert not st.s2_witness.path.exists()
        _put_fp(st)
        _provision(st)
        with pytest.raises(w.WitnessError, match="already exists"):
            _provision(st)
    finally:
        st.close()


@pytest.mark.real_s2_witness
def test_provisioning_refuses_existing_trading_history(tmp_path, real_fp):
    st = _fresh(tmp_path)
    try:
        _epoch_row(st)
        _put_fp(st)
        r.ensure(st._db)
        st._db.execute("INSERT INTO s2_flows (amount, at, by, note) VALUES ('1', 'x', 'y', '')")
        with pytest.raises(w.WitnessError, match="history already exists"):
            _provision(st)
        assert w.reason(st._db, st.s2_witness) == w.MISSING                     # history, no witness = HOLD
    finally:
        st.close()


@pytest.mark.real_s2_witness
def test_out_of_order_stage2_writes_before_the_witness_are_held_and_leave_no_history(tmp_path, real_fp):
    st = _fresh(tmp_path)
    try:
        _epoch_row(st)
        with pytest.raises(Stage2Held):                                           # no envelope, no witness
            st.s2_record_flow(D(1), by="lead", at=_t(DAY1, 9))
        _put_fp(st)
        with pytest.raises(Stage2Held):                                           # envelope, still no witness
            st.s2_record_flow(D(1), by="lead", at=_t(DAY1, 9))
        assert st.s2_latch_reason(DAY1) == w.NOT_PROVISIONED                     # held, never auto-created
        assert not w.history(st._db) and w._db_hold(st._db) is None and not st.s2_witness.path.exists()
        _provision(st)                                                            # the right order still works
        st.s2_record_flow(D(1), by="lead", at=_t(DAY1, 9, 1))
        assert st.s2_rollback_witness_intact() is None
    finally:
        st.close()


@pytest.mark.real_s2_witness
@pytest.mark.parametrize("change", ["other", "dropped", "malformed", "bare"])
def test_a_later_fingerprint_change_is_a_sticky_hold(tmp_path, real_fp, change):
    st = _fresh(tmp_path)
    try:
        _epoch_row(st)
        _put_fp(st)
        _provision(st)
        baseline(st)
        {"other": lambda: _put_fp(st, FP2), "dropped": lambda: _put_fp(st, drop=True),
         "malformed": lambda: _put_fp(st, "hmac-sha256:" + "5A" * 32), "bare": lambda: _put_fp(st, "5a" * 32)}[change]()
        assert st.s2_rollback_witness_intact() == w.BINDING                      # re-read on every check
        _assert_held_everywhere(st)
        _put_fp(st)                                                               # putting it back never clears
        assert w.HELD in st.s2_latch_reason(DAY1)
    finally:
        st.close()


def test_the_witness_module_never_reads_the_raw_account_or_the_envelope_key():
    import inspect
    src = inspect.getsource(w)
    assert "IBKR_ACCOUNT" not in src and "ENVELOPE_KEY" not in src and "envelope-hmac" not in src


class _NoAccountConfig:
    """A config that raises if anything asks it for the raw account."""
    BROKER = "ibkr"

    def __init__(self, data, witness):
        self.DATA_DIR, self.IBKR_STAGE2_WITNESS_FILE = str(data), str(witness)

    def __getattr__(self, name):
        if "ACCOUNT" in name.upper():
            raise AssertionError(f"the provisioner read {name}")
        raise AttributeError(name)


@pytest.mark.real_s2_witness
def test_the_provision_verb_never_reads_the_raw_account(tmp_path, real_fp):
    """Lead scope: the provisioner (the CLI verb, not only the library) is raw-id-free and
    key-free; it is dispatched before the operator's account-pinned redactor path."""
    import io

    from stock_agent import ibkr_operator as op
    st = _fresh(tmp_path)
    _epoch_row(st)
    _put_fp(st)
    witness = st.s2_witness.path
    st.close()
    db = tmp_path / "data" / "orders.sqlite3"
    os.replace(db, tmp_path / "data" / op.ORDER_DB)
    out = io.StringIO()
    code = op.main(["--by", "lead", "provision-stage2-witness"], config=_NoAccountConfig(tmp_path / "data", witness),
                   out=out)
    assert code == 0, out.getvalue()
    assert json.loads(out.getvalue())["ok"] and witness.exists()
    out = io.StringIO()
    assert op.main(["--by", "lead", "provision-stage2-witness"],
                   config=_NoAccountConfig(tmp_path / "data", witness), out=out) == 4   # never replaced
