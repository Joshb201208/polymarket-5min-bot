"""The option probe lane in the orders store (B6 / O2 / X3, 3 Dec 2026): one BEGIN
IMMEDIATE consume, the option_probe table, the <db>.hw mirror and its rollback checks,
not_sent_recheck_failed, transitions, boot, operator verbs and the read-only status read.

Synthetic data only: account U0000001, round prices, 0000-padded ids.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import threading
from datetime import date, datetime, timezone
from decimal import Decimal as D

import pytest

from stock_agent.ibkr import entry_fence
from stock_agent.ibkr import option_probe as op
from stock_agent.ibkr.entry_fence import FenceOrder, FenceRefused
from stock_agent.ibkr.orders_store import SendRefused, SqliteOrderStore, read_option_probe

LONG, SHORT, UND = 701, 702, 700
REF = "sa-oprobe-0000000000a1"
REF2 = "sa-oprobe-0000000000b2"
AT = datetime(2026, 12, 8, 16, 0, tzinfo=timezone.utc)
DAY = date(2026, 12, 8)
COST = D("194.3852")


def ticket(**kw):
    t = {"account": "U0000001", "underlying": "SMH", "underlying_con_id": str(UND), "expiry": "20261231",
         "right": "C", "long_strike": "480", "short_strike": "485", "long_con_id": str(LONG),
         "short_con_id": str(SHORT), "ratio": "1:1", "exchange": "SMART", "side": "BUY", "qty": "1",
         "order_type": "LMT", "debit_ceiling": "1.85", "max_cost": "200", "tif": "DAY", "outside_rth": "false",
         "session": DAY.isoformat(), "not_after": "2026-12-08T19:00:00+00:00"}
    t.update(kw)
    return t


def order(ref=REF, **kw):
    o = dict(ref=ref, stage=2, account="U0000001", underlying="SMH", underlying_con_id=UND, expiry="20261231",
             right="C", long_strike=D(480), short_strike=D(485), long_con_id=LONG, short_con_id=SHORT, ratio="1:1",
             exchange="SMART", leg_exchanges=("SMART", "SMART"), side="BUY", qty=D(1), order_type="LMT",
             guaranteed=True, limit=D("1.80"), cost=COST, tif="DAY", outside_rth=False, ny_day=DAY, at=AT)
    o.update(kw)
    return op.OptionProbeOrder(**o)


def store(tmp_path, name="orders.sqlite3", *, armed=True):
    s = SqliteOrderStore(tmp_path / name)
    if s.fence_state()["stage"] != 2:
        s.fence_operator(by="operator", at=AT, set_stage=2)
    if armed:
        s.option_probe_operator(by="operator", at=AT, approve=ticket())
    return s


def consume(s, o=None, **kw):
    o = o or order()
    kw.setdefault("ticket_rev", s.option_probe_state()["ticket_rev"])
    kw.setdefault("at", o.at)
    kw.setdefault("submitted_at", o.at)
    return s.consume_option_probe(o, client_id=7, **kw)


def hw(tmp_path, name="orders.sqlite3"):
    return json.loads((tmp_path / f"{name}.hw").read_text())


def backup(tmp_path, name="orders.sqlite3"):
    a, b = sqlite3.connect(str(tmp_path / name)), sqlite3.connect(str(tmp_path / "backup"))
    a.backup(b)
    a.close()
    b.close()


def restore(tmp_path, s, name="orders.sqlite3"):
    s.close()
    for side in ("", "-wal", "-shm"):
        (tmp_path / f"{name}{side}").unlink(missing_ok=True)
    shutil.copy(tmp_path / "backup", tmp_path / name)
    return SqliteOrderStore(tmp_path / name)


def unconsumed(s):
    st = s.option_probe_state()
    assert st["status"] == "idle" and st["ticket"] is not None and st["record"] is None and st["used"] == 0
    assert s.fence_state()["cum_usd"] == 0 and s.lookup(REF) is None and REF not in s.open_intents()


# ------------------------------------------------------------------ consume
def test_consume_is_one_transaction_with_debit_marker_intent_and_mirror(tmp_path):
    s = store(tmp_path)
    out = consume(s)
    st = s.option_probe_state()
    assert out["ref"] == REF and out["record"]["ref"] == REF and out["record"]["cost"] == str(COST)
    assert st["status"] == "pending_send" and st["ticket"] is None and st["used"] == 1 and st["locked"] == 0
    f = s.fence_state()
    assert f["cum_usd"] == COST and f["day_usd"] == COST and f["day"] == DAY.isoformat()
    rec = s.lookup(REF)
    assert rec.route == "SMART" and rec.fee_cap == pytest.approx(14.3852) and rec.qty == 1.0   # M9a marker
    assert s.open_intents()[REF] == (COST, COST)
    h = hw(tmp_path)
    assert (h["option_probe_used"], h["option_probe_state"], h["option_replaces_used"], h["option_perm_id"]) == \
        (1, "pending_send", 0, 0)
    assert h["seq"] == out["seq"] and h["sends"][-1]["route"] == "SMART" and h["sends"][-1]["option_probe"] is True
    assert s.fence_rollback() is None
    log = s._db.execute("SELECT client_order_id, cost FROM entry_fence_log WHERE client_order_id=?", (REF,)).fetchall()
    assert log == [(REF, str(COST))]
    reopened = SqliteOrderStore(tmp_path / "orders.sqlite3")
    assert reopened.option_probe_state()["status"] == "pending_send" and reopened.fence_rollback() is None


@pytest.mark.parametrize("bad,why", [
    (dict(account="U0000002"), "account"), (dict(long_con_id=799), "long conId"), (dict(short_con_id=799), "short"),
    (dict(expiry="20261218"), "expiry"), (dict(long_strike=D(475)), "long strike"), (dict(right="P"), "right"),
    (dict(ratio="1:2"), "ratio"), (dict(qty=D(2)), "quantity"), (dict(tif="GTC"), "tif"),
    (dict(outside_rth=True), "outsideRth"), (dict(limit=D("1.86")), "limit"), (dict(cost=D("200.01")), "all-in"),
    (dict(cost=D("180.00")), "all-in"),                                           # P1b: <= 100 x limit + reserve
    (dict(at=datetime(2026, 12, 8, 19, 0, tzinfo=timezone.utc)), "not_after"),
    (dict(ny_day=date(2026, 12, 9)), "session day"), (dict(stage=3), "stage")])
def test_a_mismatch_rolls_everything_back(tmp_path, bad, why):
    s = store(tmp_path)
    if bad.get("stage") == 3:
        s.fence_operator(by="operator", at=AT, set_stage=1)          # durable 1: effective stage 1, not 2
        s.option_probe_operator(by="operator", at=AT, approve=ticket())
        bad = {}
        why = "effective stage 2"
    with pytest.raises(FenceRefused, match=why):
        consume(s, order(**bad))
    unconsumed(s)
    assert s.fence_rollback() is None


@pytest.mark.parametrize("field", ["at", "submitted_at"])
def test_p1a_binding_or_send_time_other_than_the_checked_clock_is_refused(tmp_path, field):
    s = store(tmp_path)
    with pytest.raises(FenceRefused, match="one gateway-checked clock"):
        consume(s, **{field: datetime(2026, 12, 8, 19, 0, tzinfo=timezone.utc)})
    unconsumed(s)


def test_a_stale_ticket_revision_is_refused(tmp_path):
    s = store(tmp_path)
    rev = s.option_probe_state()["ticket_rev"]
    s.option_probe_operator(by="operator", at=AT, revoke=True)
    s.option_probe_operator(by="operator", at=AT, approve=ticket())
    with pytest.raises(FenceRefused, match="revision changed"):
        consume(s, ticket_rev=rev)
    assert consume(s)["ref"] == REF


def test_w3_never_twice_and_one_structure(tmp_path):
    s = store(tmp_path)
    consume(s)
    with pytest.raises((SendRefused, FenceRefused)):
        consume(s)
    with pytest.raises(FenceRefused, match="pending_send"):
        consume(s, order(REF2), ticket_rev=s.option_probe_state()["ticket_rev"])
    s.record_intent(REF2, client_id=7, submitted_at=AT)               # a ref already in the id map
    s2 = store(tmp_path, "other.sqlite3")
    s2.record_intent(REF, client_id=7, submitted_at=AT)
    with pytest.raises(SendRefused, match="never sent twice"):
        consume(s2)


def test_two_handles_race_exactly_one_consumes(tmp_path):
    store(tmp_path).close()
    a, b = SqliteOrderStore(tmp_path / "orders.sqlite3"), SqliteOrderStore(tmp_path / "orders.sqlite3")
    rev = a.option_probe_state()["ticket_rev"]
    results, go = [], threading.Barrier(2)

    def run(s, ref):
        go.wait()
        for _ in range(100):
            try:
                results.append(("ok", consume(s, order(ref), ticket_rev=rev)["ref"]))
                return
            except sqlite3.OperationalError:          # busy: the other handle holds the write lock
                continue
            except (FenceRefused, SendRefused) as e:
                results.append(("refused", str(e)))
                return
    ts = [threading.Thread(target=run, args=(a, REF)), threading.Thread(target=run, args=(b, REF2))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(r[0] for r in results) == ["ok", "refused"]
    assert a.fence_state()["cum_usd"] == COST


def test_a_racing_stock_debit_and_the_option_consume_never_lose_an_update(tmp_path):
    """Both debit the SAME entry_fence row; each runs in its own BEGIN IMMEDIATE."""
    store(tmp_path).close()
    a, b = SqliteOrderStore(tmp_path / "orders.sqlite3"), SqliteOrderStore(tmp_path / "orders.sqlite3")
    rev = a.option_probe_state()["ticket_rev"]
    stock = FenceOrder(ref="sa-stk-0001", stage=2, buy=True, sec_type="STK", currency="USD", qty=D(10),
                       cost=D(500), ny_day=DAY, con_id=1340, primary_exchange="ARCA", tif="DAY", outside_rth=False)
    errors, go = [], threading.Barrier(2)

    def retry(fn):
        go.wait()
        for _ in range(100):
            try:
                return fn()
            except sqlite3.OperationalError:
                continue
            except Exception as e:  # noqa: BLE001
                errors.append(e)
                return
    ts = [threading.Thread(target=retry, args=(lambda: consume(a, ticket_rev=rev),)),
          threading.Thread(target=retry, args=(lambda: b.fence_debit(stock, at=AT),))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert errors == []
    f = SqliteOrderStore(tmp_path / "orders.sqlite3").fence_state()
    assert f["cum_usd"] == COST + 500 and f["day_usd"] == COST + 500


# ------------------------------------------------------------------ not sent / transitions / boot
def test_not_sent_recheck_failed_resolves_the_intent_keeps_the_debit_and_allows_one_replacement(tmp_path):
    s = store(tmp_path)
    consume(s)
    with pytest.raises(ValueError, match="reason"):
        s.mark_not_sent_recheck_failed(REF, at=AT, why="")
    s.mark_not_sent_recheck_failed(REF, at=AT, why="leg quote stale")
    st = s.option_probe_state()
    assert st["status"] == "not_sent_recheck_failed" and st["used"] == 1
    assert REF not in s.open_intents() and s.fence_state()["cum_usd"] == COST and s.lookup(REF) is not None
    why = s._db.execute("SELECT resolved_by FROM entry_intents WHERE client_order_id=?", (REF,)).fetchone()[0]
    assert why.startswith("not_sent_recheck_failed")
    assert hw(tmp_path)["option_probe_state"] == "not_sent_recheck_failed" and s.fence_rollback() is None
    rev = st["ticket_rev"]
    s.option_probe_operator(by="operator", at=AT, approve=ticket())                # the one replacement
    st = s.option_probe_state()
    assert st["ticket_rev"] > rev and st["replaces_used"] == 1 and st["status"] == "idle" and st["used"] == 1
    assert hw(tmp_path)["option_replaces_used"] == 1
    consume(s, order(REF2))
    assert s.fence_state()["cum_usd"] == 2 * COST                                   # never refunded
    s.mark_not_sent_recheck_failed(REF2, at=AT, why="spot moved")
    with pytest.raises(ValueError, match="replacement"):
        s.option_probe_operator(by="operator", at=AT, approve=ticket())


def test_not_sent_only_from_pending_send(tmp_path):
    s = store(tmp_path)
    consume(s)
    s.option_probe_transition(REF, "sent", at=AT, perm_id=9001)
    with pytest.raises(ValueError, match="not allowed"):
        s.mark_not_sent_recheck_failed(REF, at=AT, why="late")
    with pytest.raises(ValueError):
        s.option_probe_transition(REF, "not_sent_recheck_failed", at=AT)
    assert REF in s.open_intents()


def test_sent_binds_the_perm_id_once_on_lane_orders_row_and_mirror(tmp_path):
    s = store(tmp_path)
    consume(s)
    s.option_probe_transition(REF, "sent", at=AT, perm_id=9001)
    assert s.option_probe_state()["perm_id"] == 9001 and s.lookup(REF).perm_id == 9001
    assert s.by_perm_id(9001).client_order_id == REF and hw(tmp_path)["option_perm_id"] == 9001
    with pytest.raises(ValueError, match="different"):
        s.option_probe_transition(REF, "open", at=AT, perm_id=9002)
    s.option_probe_transition(REF, "open", at=AT)
    assert s.option_probe_state()["status"] == "open" and s.fence_rollback() is None


def test_hold_keeps_the_intent_and_the_audited_clear_resolves_it_without_rearming(tmp_path):
    s = store(tmp_path)
    consume(s)
    s.option_probe_transition(REF, "hold", at=AT)
    assert REF in s.open_intents()                                                 # M9a keeps stocks blocked
    proof = dict(by="operator", at=AT.isoformat(), open_orders="none", completed_orders="none",
                 executions="none", positions="none")
    with pytest.raises(ValueError):
        s.option_probe_operator(by="operator", at=AT, clear_no_send=dict(proof, executions="1"))
    assert REF in s.open_intents()
    s.option_probe_operator(by="operator", at=AT, clear_no_send=proof)
    st = s.option_probe_state()
    assert st["status"] == "cleared_no_send" and REF not in s.open_intents() and s.fence_state()["cum_usd"] == COST
    label = s._db.execute("SELECT label FROM option_probe_log ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert REF in label and f"{LONG}/{SHORT}" in label and "permId none" in label
    with pytest.raises(ValueError):
        s.option_probe_operator(by="operator", at=AT, approve=ticket())
    with pytest.raises(FenceRefused):
        consume(s, order(REF2))


def test_boot_turns_a_pending_send_into_a_durable_hold(tmp_path):
    s = store(tmp_path)
    consume(s)
    s.close()
    s2 = SqliteOrderStore(tmp_path / "orders.sqlite3")
    assert s2.option_probe_boot(at=AT)["status"] == "hold"
    assert SqliteOrderStore(tmp_path / "orders.sqlite3").option_probe_state()["status"] == "hold"
    assert hw(tmp_path)["option_probe_state"] == "hold" and s2.fence_rollback() is None
    with pytest.raises(ValueError, match="hold"):
        s2.option_probe_operator(by="operator", at=AT, approve=ticket())
    assert s2.option_probe_boot(at=AT)["status"] == "hold"                          # idempotent


def test_an_operator_clear_is_refused_while_pending_send(tmp_path):
    s = store(tmp_path)
    consume(s)
    proof = dict(by="operator", at=AT.isoformat(), open_orders="none", completed_orders="none",
                 executions="none", positions="none")
    with pytest.raises(ValueError, match="only a held"):
        s.option_probe_operator(by="operator", at=AT, clear_no_send=proof)
    assert REF in s.open_intents() and s.option_probe_state()["status"] == "pending_send"


# ------------------------------------------------------------------ stage
def test_no_stage_change_while_live_and_a_stage_change_revokes_an_unused_ticket(tmp_path):
    s = store(tmp_path)
    rev = s.option_probe_state()["ticket_rev"]
    s.fence_operator(by="operator", at=AT, set_stage=1)
    st = s.option_probe_state()
    assert st["ticket"] is None and st["ticket_rev"] == rev + 1 and hw(tmp_path)["option_ticket_rev"] == rev + 1
    s.fence_operator(by="operator", at=AT, set_stage=2)
    s.option_probe_operator(by="operator", at=AT, approve=ticket())
    consume(s)
    with pytest.raises(ValueError, match="no stage change"):
        s.fence_operator(by="operator", at=AT, set_stage=1)
    assert s.fence_state()["stage"] == 2


# ------------------------------------------------------------------ B6: sidecar mirror and rollback
def _tamper(tmp_path, **kw):
    p = tmp_path / "orders.sqlite3.hw"
    h = json.loads(p.read_text())
    h.update(kw)
    p.write_text(json.dumps(h))


@pytest.mark.parametrize("field,value", [("option_probe_state", "idle"), ("option_probe_used", 0),
                                         ("option_replaces_used", 1), ("option_ticket_rev", 99),
                                         ("option_perm_id", 1), ("option_locked", 1)])
def test_any_option_field_disagreeing_with_the_sidecar_reads_as_rolled_back(tmp_path, field, value):
    s = store(tmp_path)
    consume(s)
    _tamper(tmp_path, **{field: value})
    why = s.fence_rollback()
    assert why is not None and field in why
    with pytest.raises(SendRefused):
        s.option_probe_transition(REF, "sent", at=AT)                       # no lane write re-seals it
    with pytest.raises(SendRefused):
        s.mark_not_sent_recheck_failed(REF, at=AT, why="x")
    with pytest.raises(SendRefused):
        s.option_probe_operator(by="operator", at=AT, revoke=True)
    with pytest.raises(SendRefused):
        s.option_probe_boot(at=AT)


def test_a_db_lane_forged_back_to_armed_reads_as_rolled_back(tmp_path):
    s = store(tmp_path)
    armed_text, = s._db.execute("SELECT state FROM option_probe WHERE id=1").fetchone()
    consume(s)
    s._db.execute("UPDATE option_probe SET state=?, used=0 WHERE id=1", (armed_text,))
    assert "option_probe_state" in (s.fence_rollback() or "")
    with pytest.raises(SendRefused):
        consume(s, order(REF2))


def test_a_sidecar_from_before_the_option_lane_reads_as_the_fresh_lane(tmp_path):
    s = store(tmp_path, armed=False)
    p = tmp_path / "orders.sqlite3.hw"
    h = json.loads(p.read_text())
    p.write_text(json.dumps({k: v for k, v in h.items() if not k.startswith("option_")}))
    assert s.fence_rollback() is None


def test_restoring_an_older_db_after_the_consume_is_detected_and_clear_exhausts_the_option_probe(tmp_path):
    s = store(tmp_path)
    backup(tmp_path)                                                # armed, before the consume
    rev = s.option_probe_state()["ticket_rev"]
    consume(s)
    s.option_probe_transition(REF, "sent", at=AT, perm_id=9001)
    r = restore(tmp_path, s)
    assert r.fence_rollback() is not None
    assert r.option_probe_state()["status"] == "idle"                # the DB alone would look armed
    with pytest.raises(SendRefused):
        consume(r, order(REF2))
    r.fence_operator(by="operator", at=AT, clear_rollback=True)
    st = r.option_probe_state()
    assert (st["used"], st["locked"], st["replaces_used"], st["ticket"]) == (1, 1, 1, None)
    assert st["ticket_rev"] > rev and st["rolled_back"] is None
    h = hw(tmp_path)
    assert (h["option_probe_used"], h["option_locked"], h["option_replaces_used"]) == (1, 1, 1)
    # the lost option send is quarantined with its route (M9a: an unresolved option intent)
    assert REF in {q["client_order_id"] for q in r.quarantined()}
    assert r.lookup(REF).route == "SMART" and REF in r.open_intents()
    with pytest.raises(ValueError, match="exhausted"):
        r.option_probe_operator(by="operator", at=AT, approve=ticket())
    with pytest.raises(FenceRefused, match="exhausted"):
        consume(r, order(REF2))
    assert r.fence_state()["cum_usd"] >= COST                        # the higher dollars are kept


@pytest.mark.parametrize("sidecar", ["corrupt", "missing"])
def test_an_unknown_sidecar_exhausts_the_option_probe_at_clear(tmp_path, sidecar):
    s = store(tmp_path)
    p = tmp_path / "orders.sqlite3.hw"
    if sidecar == "corrupt":
        p.write_text("{not json")
    else:
        p.unlink()
    assert s.fence_rollback() is not None
    s.fence_operator(by="operator", at=AT, clear_rollback=True)
    st = s.option_probe_state()
    assert (st["used"], st["locked"], st["replaces_used"], st["ticket"]) == (1, 1, 1, None)
    with pytest.raises(ValueError, match="exhausted"):
        s.option_probe_operator(by="operator", at=AT, approve=ticket())


def test_clear_rollback_turns_a_pending_send_into_hold_and_keeps_the_record(tmp_path):
    s = store(tmp_path)
    consume(s)
    _tamper(tmp_path, option_ticket_rev=50)
    s.fence_operator(by="operator", at=AT, clear_rollback=True)
    st = s.option_probe_state()
    assert st["status"] == "hold" and st["record"]["ref"] == REF and st["ticket_rev"] == 51 and st["locked"] == 1
    assert REF in s.open_intents()


def test_an_unreadable_lane_reads_as_rolled_back_and_clear_replaces_it_locked(tmp_path):
    s = store(tmp_path)
    s._db.execute("UPDATE option_probe SET state='{bad' WHERE id=1")
    assert "option probe state is unreadable" in (s.fence_rollback() or "")
    s.fence_operator(by="operator", at=AT, clear_rollback=True)
    st = s.option_probe_state()
    assert st["locked"] == 1 and st["status"] == "idle" and st["ticket"] is None
    kept = s._db.execute("SELECT state FROM option_probe_log WHERE label LIKE '%unreadable%'").fetchone()[0]
    assert kept == "{bad"


def test_used_and_locked_only_rise(tmp_path):
    s = store(tmp_path)
    consume(s)
    lane, _, _ = s._lane_row(s._db)
    s._db.execute("BEGIN IMMEDIATE")
    s._write_lane(s._db, lane, 0, 0, "test", AT)
    s._db.execute("COMMIT")
    assert s.option_probe_state()["used"] == 1


# ------------------------------------------------------------------ read-only status
def test_read_option_probe_is_read_only(tmp_path):
    s = store(tmp_path)
    consume(s)
    got = read_option_probe(tmp_path / "orders.sqlite3")
    assert got["status"] == "pending_send" and got["used"] == 1 and got["record"]["ref"] == REF
    with pytest.raises(sqlite3.OperationalError):
        read_option_probe(tmp_path / "missing.sqlite3")
    assert not (tmp_path / "missing.sqlite3").exists()
    s.close()
    old = sqlite3.connect(str(tmp_path / "old.sqlite3"))
    old.execute("CREATE TABLE orders (client_order_id TEXT)")
    old.close()
    assert read_option_probe(tmp_path / "old.sqlite3")["status"] == "idle"
