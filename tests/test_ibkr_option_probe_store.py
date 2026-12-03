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
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest

from stock_agent.ibkr import entry_fence
from stock_agent.ibkr import option_probe as op
from stock_agent.ibkr.ib_types import ComboLeg, Contract, Order
from stock_agent.ibkr import option_probe_hooks as hooks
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


T0, T1, T2 = "2026-12-08T16:00:00+00:00", "2026-12-08T16:00:31+00:00", "2026-12-08T16:01:00+00:00"


def xproof(s, *, positions=()):
    """X3a: a ClearProof minted by the hooks adapter from two clean all-client reads >= 30 s apart."""
    lane = s.option_probe_state()
    reads = [hooks.clear_read(lane, at=t, account="U0000001", fresh_connection=True,
                              complete=dict.fromkeys(hooks.CLEAR_READ_SOURCES, True), open_trades=[],
                              completed_trades=[], fills=[], positions=list(positions), underlying_unexplained=D(0))
             for t in (T0, T1)]
    return hooks.clear_no_send_proof(lane, reads, by="operator", at=T2, gateway="gateway up; marker run-1",
                                     runner_lock_free=True, evicted_client_id=lane["client_id"])


def close_row(s, *, status="Cancelled", filled=0.0, perm=None, ref=None, lmt=None):
    """A reqCompletedOrders-style row for the store's recorded close (its permId + orderRef)."""
    c = s.option_probe_state()["close"]
    bag = Contract(secType="BAG", symbol="SMH", exchange="SMART", currency="USD",
                   comboLegs=[ComboLeg(conId=k, ratio=1, action=a, exchange="SMART", openClose=2)
                              for k, a in ((LONG, "SELL"), (SHORT, "BUY"))])
    o = Order(action="BUY", totalQuantity=1.0, orderType="LMT", lmtPrice=float(c["limit"] if lmt is None else lmt),
              tif="DAY", outsideRth=False, orderRef=ref or c["ref"], account="U0000001",
              permId=c["perm_id"] if perm is None else perm)
    o.orderId, o.clientId, o.filledQuantity = 0, 0, filled
    return NS(contract=bag, order=o, orderStatus=NS(permId=0, status=status, filled=0.0))


def cev(s, *, filled=False, **kw):
    """C3-1: minted close evidence (hooks adapter) for the store's recorded close."""
    c = s.option_probe_state()["close"]
    if c is None or c["perm_id"] is None:
        return None
    row = close_row(s, status="Filled" if filled else "Cancelled", filled=1.0 if filled else 0.0, **kw)
    return hooks.close_evidence_from_trade(row, fresh=True, executions_since_record=0)


def opt_pos(con, q):
    return NS(account="U0000001", contract=NS(secType="OPT", conId=con, symbol="SMH"), position=q)


PAIR = (opt_pos(LONG, 1.0), opt_pos(SHORT, -1.0))


_STORED = object()


def ccproof(s, *, positions=PAIR, at=T2, reads_at=(T0, T1), placed_at=_STORED):
    """The audited close clear: a CloseClearProof minted by the hooks from two reads (nothing for
    the close ref / ids / legs; positions EXACTLY the journal's +1/-1), built for the store's
    close_placed_at unless ``placed_at`` is given (None = never placed)."""
    lane = s.option_probe_state()
    close = lane["close"]
    reads = [hooks.close_clear_read(lane, close, at=t, account="U0000001", fresh_connection=True,
                                    complete=dict.fromkeys(hooks.CLEAR_READ_SOURCES, True), open_trades=[],
                                    completed_trades=[], fills=[], positions=list(positions),
                                    underlying_unexplained=D(0)) for t in reads_at]
    return hooks.close_clear_proof(lane, close, reads, by="operator", at=at, gateway="gateway up; marker run-1",
                                   runner_lock_free=True, evicted_client_id=close["client_id"],
                                   placed_at=lane["close_placed_at"] if placed_at is _STORED else placed_at)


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
    kw.setdefault("order_id", 41)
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
    consume(s, order(REF2), order_id=42)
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


def test_hold_keeps_the_intent_and_the_x3a_clear_resolves_it_keeping_the_order_id_without_rearming(tmp_path):
    s = store(tmp_path)
    consume(s)
    s.option_probe_transition(REF, "hold", at=AT)                       # crash after consume, before placeOrder
    assert REF in s.open_intents() and s.option_probe_state()["order_id"] == 41   # M9a; P2a bound in consume
    legacy = dict(by="operator", at=AT.isoformat(), open_orders="none", completed_orders="none",
                  executions="none", positions="none")
    with pytest.raises(ValueError, match="ClearProof"):                 # a dict is not a minted proof
        s.option_probe_operator(by="operator", at=AT, clear_no_send=legacy)
    assert REF in s.open_intents() and s.option_probe_state()["status"] == "hold"
    proof = xproof(s)
    s.option_probe_operator(by="operator", at=AT, clear_no_send=proof)
    st = s.option_probe_state()
    assert (st["status"], st["order_id"], st["client_id"]) == ("cleared_no_send", 41, 7)    # ids stay
    assert REF not in s.open_intents() and s.fence_state()["cum_usd"] == COST          # M9a lifts, no refund
    assert hw(tmp_path)["option_probe_state"] == "cleared_no_send" and hw(tmp_path)["option_order_id"] == 41
    assert s.fence_rollback() is None and st["history"][-1]["outcome"] == "cleared_no_send"
    label = s._db.execute("SELECT label FROM option_probe_log ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert REF in label and f"{LONG}/{SHORT}" in label and "orderId 41 clientId 7" in label
    assert all(f"{k}={v}" in label for k, v in proof.audit().items())
    assert read_option_probe(tmp_path / "orders.sqlite3")["status"] == "cleared_no_send"
    with pytest.raises(ValueError):                                     # terminal: never re-armed
        s.option_probe_operator(by="operator", at=AT, approve=ticket())
    with pytest.raises(ValueError):
        s.option_probe_operator(by="operator", at=AT, clear_no_send=proof)
    with pytest.raises(FenceRefused):
        consume(s, order(REF2), order_id=42)


def test_the_x3a_clear_is_refused_when_the_sidecar_mirror_shows_a_perm_id_or_a_send(tmp_path, monkeypatch):
    s = store(tmp_path)
    consume(s)
    s.option_probe_transition(REF, "hold", at=AT)
    proof = xproof(s)
    real = s._read_hw
    with pytest.raises(SendRefused):           # first line: the rollback gate sees any mirror mismatch
        monkeypatch.setattr(s, "_read_hw", lambda: {**real(), "option_perm_id": 9001})
        s.option_probe_operator(by="operator", at=AT, clear_no_send=proof)
    monkeypatch.setattr(s, "_lane_gate", lambda db: None)  # second line: the X3a precondition itself
    for bad in ({"option_perm_id": 9001}, {"option_sent_ever": True}, {"option_record": None}):
        monkeypatch.setattr(s, "_read_hw", lambda bad=bad: {**real(), **bad})
        with pytest.raises(ValueError, match="high-water mirror shows"):
            s.option_probe_operator(by="operator", at=AT, clear_no_send=proof)
    for fake in (lambda: None, lambda: (_ for _ in ()).throw(ValueError("garbled"))):
        monkeypatch.setattr(s, "_read_hw", fake)
        with pytest.raises(ValueError, match="high-water"):
            s.option_probe_operator(by="operator", at=AT, clear_no_send=proof)
    monkeypatch.setattr(s, "_read_hw", real)
    monkeypatch.undo()
    assert s.option_probe_state()["status"] == "hold" and REF in s.open_intents()
    s.option_probe_operator(by="operator", at=AT, clear_no_send=proof)
    assert s.option_probe_state()["status"] == "cleared_no_send"


def test_an_in_memory_store_never_clears_without_a_sidecar(tmp_path):
    s = SqliteOrderStore(":memory:")
    s.fence_operator(by="operator", at=AT, set_stage=2)
    s.option_probe_operator(by="operator", at=AT, approve=ticket())
    consume(s)
    s.option_probe_transition(REF, "hold", at=AT)
    with pytest.raises(ValueError, match="high-water"):
        s.option_probe_operator(by="operator", at=AT, clear_no_send=xproof(s))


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
                                         ("option_perm_id", 1), ("option_locked", 1), ("option_order_id", 1),
                                         ("option_close", {"ref": "x"})])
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
    st = r.option_probe_state()                                     # S1: the DB alone would look armed
    assert st["status"] == "hold" and st["ticket"] is None and st["rolled_back"]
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
    assert st["locked"] == 1 and st["frozen"] == 1 and st["status"] == "hold" and st["ticket"] is None
    assert op.m9_lane_freeze_reason(st) and not op.stage_change_allowed(st)      # S2: nothing provable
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


# ------------------------------------------------------------------ (A) the open orderId, bound once
CLOSE = "sa-opt-close-1"
CLOSE2 = "sa-opt-close-2"
SESSION = "2026-12-08"           # AT = 16:00 UTC = 11:00 ET


def opened(s):
    consume(s, order_id=55)
    s.option_probe_transition(REF, "sent", at=AT, perm_id=9001)
    s.option_probe_transition(REF, "open", at=AT)


def test_the_order_id_is_bound_in_the_consume_on_lane_orders_row_and_mirror(tmp_path):
    s = store(tmp_path)
    view = consume(s, order_id=55)["lane"]                  # P2a: before placeOrder, same transaction
    assert (view["order_id"], view["client_id"], view["perm_id"], view["status"]) == (55, 7, None, "pending_send")
    view = s.option_probe_transition(REF, "hold", at=AT)    # a raise after placeOrder: the orderId is known
    assert (view["order_id"], view["client_id"], view["sent_ever"]) == (55, 7, False)
    assert s.lookup(REF).order_id == 55 and hw(tmp_path)["option_order_id"] == 55
    assert hw(tmp_path)["option_client_id"] == 7 and s.fence_rollback() is None
    assert read_option_probe(tmp_path / "orders.sqlite3")["order_id"] == 55
    with pytest.raises(TypeError):
        s.option_probe_transition(REF, "open", at=AT, order_id=55)      # never rebound after the consume
    s.option_probe_transition(REF, "open", at=AT, perm_id=9001)
    st = s.option_probe_state()
    assert (st["perm_id"], st["order_id"], st["sent_ever"]) == (9001, 55, True) and hw(tmp_path)["option_sent_ever"]


@pytest.mark.parametrize("bad", [True, 0, -3, 55.0, "55", None])
def test_the_consume_order_id_is_a_strict_positive_int(tmp_path, bad):
    s = store(tmp_path)
    with pytest.raises(ValueError, match="positive int"):
        consume(s, order_id=bad)
    st = s.option_probe_state()
    assert st["status"] == "idle" and st["order_id"] is None and st["used"] == 0 and REF not in s.open_intents()


@pytest.mark.parametrize("bad", [-1, True, "7", None])
def test_the_consume_client_id_is_a_strict_non_negative_int(tmp_path, bad):
    s = store(tmp_path)
    o = order()
    with pytest.raises(ValueError, match="clientId"):
        s.consume_option_probe(o, client_id=bad, ticket_rev=s.option_probe_state()["ticket_rev"], at=o.at,
                               submitted_at=o.at, order_id=55)
    assert s.option_probe_state()["status"] == "idle"


def test_a_fresh_lane_reads_order_id_and_close_as_none(tmp_path):
    s = store(tmp_path, armed=False)
    st = s.option_probe_state()
    assert st["order_id"] is None and st["close"] is None
    assert hw(tmp_path)["option_order_id"] == 0 and hw(tmp_path)["option_close"] is None


# ------------------------------------------------------------------ (B) the durable close record (L1/L2)
CLOSE_OIDS = {CLOSE: 77, CLOSE2: 78}


def rec(**kw):
    c = {"ref": CLOSE, "client_id": 7, "order_id": 77, "perm_id": None, "limit": "-0.40",
         "status": "pending_send", "tries": 1, "session": SESSION}
    c.update(kw)
    return c


def intent(s, ref=CLOSE, limit=D("-0.40"), session=SESSION, at=AT, order_id=None, client_id=7):
    """P2a: the close's orderId (getReqId) and clientId are bound in the record, before placeOrder."""
    if order_id is None:
        tail = ref.rsplit("-", 1)[-1] if isinstance(ref, str) else ""
        order_id = CLOSE_OIDS.get(ref) or (70 + int(tail) if tail.isdigit() else 70)
    return s.option_probe_close_intent(ref, limit=limit, session=session, order_id=order_id, client_id=client_id,
                                       at=at)


def resend(s, old, new, limit, order_id, at=AT, session=SESSION):
    """No modify in this release: a reprice is cancel -> a new record after the old one is terminal."""
    s.option_probe_close_terminal(old, at=at, filled=False, evidence=cev(s, filled=False))
    v = intent(s, new, limit, session=session, at=at, order_id=order_id)
    s.option_probe_close_bind(new, perm_id=order_id + 9000, at=at)
    return v


def test_close_pending_send_working_terminal_then_a_new_record_reprices_and_fills(tmp_path):
    s = store(tmp_path)
    opened(s)
    v = intent(s)
    assert v["close"] == rec() and hw(tmp_path)["option_close"] == rec()     # fsynced before placeOrder
    assert not hasattr(s, "option_probe_close_reprice")                      # no modify in this release
    v = s.option_probe_close_bind(CLOSE, perm_id=9100, at=AT)                # permId-first identity
    assert v["close"] == rec(perm_id=9100, status="working")
    s.option_probe_close_bind(CLOSE, perm_id=9100, at=AT)                    # the same value again is fine
    with pytest.raises(ValueError, match="different"):
        s.option_probe_close_bind(CLOSE, perm_id=9101, at=AT)
    with pytest.raises(ValueError, match="terminal"):
        intent(s, CLOSE2)                                                    # one record at a time
    with pytest.raises(ValueError, match="terminal refused"):           # C3-1: evidence is required
        s.option_probe_close_terminal(CLOSE, at=AT, filled=False, evidence=None)
    with pytest.raises(ValueError, match="terminal refused"):           # an unfilled row is not a fill
        s.option_probe_close_terminal(CLOSE, at=AT, filled=True, evidence=cev(s, filled=False))
    with pytest.raises(ValueError, match="terminal refused"):           # another close's permId
        s.option_probe_close_terminal(CLOSE, at=AT, filled=False, evidence=cev(s, perm=9999))
    v = s.option_probe_close_terminal(CLOSE, at=AT, filled=False, evidence=cev(s, filled=False))
    assert v["close"]["status"] == "terminal_unfilled" and v["status"] == "open"
    assert hw(tmp_path)["option_close"]["status"] == "terminal_unfilled"
    with pytest.raises(ValueError, match="never sent twice"):
        intent(s, CLOSE)
    with pytest.raises(ValueError, match="never reused"):
        intent(s, CLOSE2, "-0.30", order_id=77)                               # the old close's orderId
    with pytest.raises(ValueError, match="never reused"):
        intent(s, CLOSE2, "-0.30", order_id=55)                               # the open's orderId
    v = intent(s, CLOSE2, "-0.30")                                            # the reprice = cancel -> new record
    assert v["close"] == rec(ref=CLOSE2, order_id=78, limit="-0.30", tries=2) and "prev_limit" not in v["close"]
    s.option_probe_close_bind(CLOSE2, perm_id=9102, at=AT)
    assert REF not in s.open_intents()                                        # S3: resolved at open
    v = s.option_probe_close_terminal(CLOSE2, at=AT, filled=True, evidence=cev(s, filled=True))
    assert v["status"] == "closed" and v["close"]["status"] == "terminal" and v["close"]["ref"] == CLOSE2
    h = hw(tmp_path)
    assert h["option_close"] == v["close"] and h["option_probe_state"] == "closed" and s.fence_rollback() is None
    got = read_option_probe(tmp_path / "orders.sqlite3")
    assert got["close"] == v["close"] and got["status"] == "closed" and got["rolled_back"] is None
    with pytest.raises(ValueError, match="open"):
        intent(s, "sa-opt-close-3")


def test_six_close_records_per_session_the_seventh_is_refused_and_a_new_session_resets(tmp_path):
    s = store(tmp_path)
    opened(s)
    intent(s, "sa-opt-close-1")
    s.option_probe_close_bind("sa-opt-close-1", perm_id=9071, at=AT)
    for n in range(2, 7):
        v = resend(s, f"sa-opt-close-{n - 1}", f"sa-opt-close-{n}", D("-0.40"), 70 + n)
        assert v["close"]["tries"] == n
    s.option_probe_close_terminal("sa-opt-close-6", at=AT, filled=False, evidence=cev(s, filled=False))
    with pytest.raises(ValueError, match="never reused"):
        intent(s, "sa-opt-close-9", order_id=72)                             # close-2's orderId, 4 records back
    with pytest.raises(ValueError, match="6 close tries"):
        intent(s, "sa-opt-close-7", order_id=81)
    assert s.option_probe_state()["close"]["tries"] == 6
    nxt = AT + timedelta(days=1)
    v = intent(s, "sa-opt-close-7", session="2026-12-09", at=nxt, order_id=81)
    assert (v["close"]["tries"], v["close"]["session"]) == (1, "2026-12-09")
    s.option_probe_close_bind("sa-opt-close-7", perm_id=9081, at=nxt)
    s.option_probe_close_terminal("sa-opt-close-7", at=nxt, filled=False, evidence=cev(s, filled=False))
    with pytest.raises(ValueError, match="backwards"):
        intent(s, "sa-opt-close-8", order_id=82)


@pytest.mark.parametrize("session,at", [("2026-12-09", AT), ("2026-12-8", AT), (DAY, AT),
                                        ("2026-12-08", datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc)),
                                        ("2026-12-08", datetime(2026, 12, 8, 16, 0))])
def test_the_close_session_is_the_ny_date_of_the_gateway_clock(tmp_path, session, at):
    s = store(tmp_path)
    opened(s)
    with pytest.raises(ValueError):
        intent(s, session=session, at=at)
    assert s.option_probe_state()["close"] is None


def test_a_late_utc_clock_still_in_the_ny_session_is_accepted(tmp_path):
    s = store(tmp_path)
    opened(s)
    late = datetime(2026, 12, 9, 3, 0, tzinfo=timezone.utc)              # 22:00 ET on 8 Dec
    assert intent(s, at=late)["close"]["tries"] == 1


@pytest.mark.parametrize("limit", [D("0.01"), D("-0.405"), D("NaN"), D("-Infinity"), -0.4, 0, True, None, "abc"])
def test_a_close_limit_is_whole_cents_at_or_below_zero_and_strictly_typed(tmp_path, limit):
    s = store(tmp_path)
    opened(s)
    with pytest.raises(ValueError):
        intent(s, limit=limit)
    assert s.option_probe_state()["close"] is None


def test_a_zero_limit_is_stored_canonically(tmp_path):
    s = store(tmp_path)
    opened(s)
    assert intent(s, limit=D("-0"))["close"]["limit"] == "0.00"


@pytest.mark.parametrize("status", ["pending_send", "sent", "hold"])
def test_a_close_intent_needs_the_lane_open(tmp_path, status):
    s = store(tmp_path)
    consume(s)
    if status != "pending_send":
        s.option_probe_transition(REF, status, at=AT)
    with pytest.raises(ValueError, match="open"):
        intent(s)


@pytest.mark.parametrize("ref", [REF, "", " sa-opt-close-1", 7, None])
def test_a_close_ref_is_a_clean_string_and_never_the_open_ref(tmp_path, ref):
    s = store(tmp_path)
    opened(s)
    with pytest.raises(ValueError):
        intent(s, ref)


def test_bind_and_terminal_are_strict_and_need_the_close_in_flight(tmp_path):
    s = store(tmp_path)
    opened(s)
    with pytest.raises(ValueError, match="in flight"):
        s.option_probe_close_bind(CLOSE, at=AT)
    with pytest.raises(ValueError, match="in flight"):
        s.option_probe_close_terminal(CLOSE, at=AT, filled=False, evidence=cev(s, filled=False))
    for bad in ({"order_id": True}, {"order_id": 0}, {"order_id": "77"}, {"client_id": -1}, {"client_id": True}):
        with pytest.raises(ValueError, match="orderId"):
            intent(s, **bad)
    intent(s)
    for kw in ({"perm_id": 0}, {"perm_id": True}, {"perm_id": "9100"}):
        with pytest.raises(ValueError):
            s.option_probe_close_bind(CLOSE, at=AT, **kw)
    with pytest.raises(TypeError):
        s.option_probe_close_bind(CLOSE, order_id=77, at=AT)              # the orderId is bound at the intent
    with pytest.raises(ValueError, match="in flight"):
        s.option_probe_close_bind(CLOSE2, at=AT)
    for filled in (1, "yes", None):
        with pytest.raises(ValueError, match="bool"):
            s.option_probe_close_terminal(CLOSE, at=AT, filled=filled, evidence=None)
    assert s.option_probe_state()["close"] == rec()


def test_a_failed_close_write_fails_closed(tmp_path, monkeypatch):
    s = store(tmp_path)
    opened(s)
    before = hw(tmp_path)

    def boom(_fd):
        raise OSError("disk full")
    monkeypatch.setattr("stock_agent.ibkr.orders_store.os.fsync", boom)
    with pytest.raises(OSError):
        intent(s)
    monkeypatch.undo()
    assert s.option_probe_state()["close"] is None and hw(tmp_path) == before and s.fence_rollback() is None


# ------------------------------------------------------------------ boot and the audited close clear
def reopen(tmp_path, s):
    s.close()
    return SqliteOrderStore(tmp_path / "orders.sqlite3")


def test_boot_holds_the_lane_on_a_pending_send_close_and_only_the_audited_clear_resolves_it(tmp_path):
    s = store(tmp_path)
    opened(s)
    intent(s)                                                               # crash before the bind
    r = reopen(tmp_path, s)
    v = r.option_probe_boot(at=AT)
    assert v["status"] == "hold" and v["close"] == rec() and v["order_id"] == 55
    assert hw(tmp_path)["option_probe_state"] == "hold"
    with pytest.raises(ValueError, match="open"):
        intent(r, CLOSE2)
    with pytest.raises(ValueError, match="in flight"):
        r.option_probe_close_bind(CLOSE2, at=AT)
    legacy = {"by": "operator", "at": "2026-12-08T15:59:00+00:00", "open_orders": "none",
              "completed_orders": "none", "executions": "none"}
    with pytest.raises(ValueError, match="never a dict"):
        r.option_probe_close_clear(CLOSE, at=AT, proof=legacy)
    for positions in ((), (opt_pos(LONG, 0.0), opt_pos(SHORT, 0.0)), (opt_pos(LONG, 1.0),)):
        with pytest.raises(ValueError):                         # 0/0, nothing, or one leg missing: no proof
            ccproof(r, positions=positions)
    proof = ccproof(r)
    with pytest.raises(ValueError, match="CloseClearProof"):    # an open (X3a) proof is not a close proof
        r.option_probe_close_clear(CLOSE, at=AT, proof=object())
    v = r.option_probe_close_clear(CLOSE, at=AT, proof=proof)
    assert v["close"] == rec(status="cleared") and v["status"] == "hold"     # ids kept, the try stays counted
    assert hooks.close_record_problem(v["close"]) == "" and hw(tmp_path)["option_close"]["status"] == "cleared"
    (label,) = [x for (x,) in r._db.execute("SELECT label FROM option_probe_log WHERE label LIKE 'close clear %'")]
    assert "clear_kind=close_clear_api_proven" in label and proof.audit()["read2_digest"] in label
    with pytest.raises(ValueError, match="in flight"):
        r.option_probe_close_terminal(CLOSE, at=AT, filled=True, evidence=cev(r, filled=True))            # cleared is finished
    with pytest.raises(ValueError, match="pending_send"):
        r.option_probe_close_clear(CLOSE, at=AT, proof=proof)
    r.option_probe_transition(REF, "open", at=AT)                            # its own proven transition
    assert intent(r, CLOSE2)["close"]["tries"] == 2


def test_a_working_close_at_boot_keeps_the_lane_open_and_the_clear_refuses_a_sent_close(tmp_path):
    s = store(tmp_path)
    opened(s)
    intent(s)
    s.option_probe_close_bind(CLOSE, perm_id=9100, at=AT)
    r = reopen(tmp_path, s)
    v = r.option_probe_boot(at=AT)
    assert v["status"] == "open" and v["close"]["status"] == "working" and v["close_placed_at"] == AT.isoformat()
    with pytest.raises(ValueError):                              # the hooks mint no proof for a working close
        ccproof(r)


def test_placed_without_a_perm_id_stays_pending_send_stamped_and_boot_holds_it(tmp_path):
    """Lead ruling (3 Dec): placeOrder returned, no permId yet = an unproven transient, kept
    pending_send (hooks: perm_id None exactly for pending_send / cleared) with a placed-at
    stamp; no terminal; across a restart = hold; exit only by the close-clear or fill proof."""
    s = store(tmp_path)
    opened(s)
    v = intent(s)
    assert v["close_placed_at"] is None                         # never placed
    v = s.option_probe_close_bind(CLOSE, at=AT)
    assert v["close"] == rec() and v["close_placed_at"] == AT.isoformat()
    assert hw(tmp_path)["option_close_placed_at"] == AT.isoformat()
    later = AT + timedelta(seconds=5)
    assert s.option_probe_close_bind(CLOSE, at=later)["close_placed_at"] == AT.isoformat()   # never moves
    for filled in (False, True):
        with pytest.raises(ValueError, match="close_clear"):
            s.option_probe_close_terminal(CLOSE, at=AT, filled=filled, evidence=None)
    with pytest.raises(ValueError, match="terminal"):
        intent(s, CLOSE2)                                        # no resend while unproven
    r = reopen(tmp_path, s)
    v = r.option_probe_boot(at=AT)
    assert v["status"] == "hold" and v["close"]["status"] == "pending_send" and v["close_placed_at"]
    def ts(sec):
        return (AT + timedelta(seconds=sec)).isoformat()
    for r1 in (0, 60, 119):                                     # Q1: read 1 >= 120 s after the placement
        with pytest.raises(ValueError, match="120"):           # the hooks refuse to mint it
            ccproof(r, reads_at=(ts(r1), ts(r1 + 31)), at=ts(r1 + 40))
        with pytest.raises(ValueError, match="different close_placed_at"):   # a proof built for "never placed"
            r.option_probe_close_clear(CLOSE, at=AT, proof=ccproof(r, reads_at=(ts(r1), ts(r1 + 31)),
                                                                   at=ts(r1 + 40), placed_at=None))
    nxt = AT + timedelta(days=1)
    with pytest.raises(ValueError, match="same-NY-session"):    # a later session: no tool clear
        ccproof(r, reads_at=(nxt.isoformat(), (nxt + timedelta(seconds=31)).isoformat()),
                at=(nxt + timedelta(seconds=40)).isoformat())
    v = r.option_probe_close_clear(CLOSE, at=AT, proof=ccproof(r, reads_at=(ts(120), ts(151)), at=ts(160)))
    assert v["close"]["status"] == "cleared" and v["close_placed_at"] == AT.isoformat()   # the audit keeps it
    (label,) = [x for (x,) in r._db.execute("SELECT label FROM option_probe_log WHERE label LIKE 'close clear %'")]
    assert "clear_kind=close_clear_placed_api_proven" in label and f"placed_at={AT.isoformat()}" in label
    assert "clear_kind=close_clear_api_proven" not in label
    r.option_probe_transition(REF, "open", at=AT)
    assert intent(r, CLOSE2)["close_placed_at"] is None          # a new record starts unplaced


def test_the_placed_stamp_survives_a_rollback_clear_and_is_mirrored(tmp_path):
    s = store(tmp_path)
    opened(s)
    intent(s)
    s.option_probe_close_bind(CLOSE, at=AT)
    s._db.execute("UPDATE option_probe SET close_placed_at=NULL WHERE id=1")   # a DB restore loses it
    assert s.fence_rollback() is not None
    s.fence_operator(by="operator", at=AT, clear_rollback=True)
    st = s.option_probe_state()
    assert st["close_placed_at"] == AT.isoformat() and st["close"]["status"] == "pending_send"
    assert st["status"] == "hold"


def test_the_close_clear_is_refused_once_the_close_has_a_perm_id(tmp_path, monkeypatch):
    s = store(tmp_path)
    opened(s)
    intent(s)
    s.option_probe_transition(REF, "hold", at=AT)
    c = dict(s.option_probe_state()["close"], perm_id=9100)     # pending_send + permId: no store verb writes
    s._db.execute("UPDATE option_probe SET close=? WHERE id=1", (json.dumps(c),))   # it (bind -> working)
    s._db.execute("UPDATE option_probe SET close=? WHERE id=1", (json.dumps(dict(c, perm_id=None)),))
    proof = ccproof(s)                                           # minted while the close had no permId
    s._db.execute("UPDATE option_probe SET close=? WHERE id=1", (json.dumps(c),))
    with pytest.raises(SendRefused):                             # first line: the mirror differs
        s.option_probe_close_clear(CLOSE, at=AT, proof=proof)
    monkeypatch.setattr(s, "_lane_gate", lambda db: None)        # second line: the clear's own predicate
    with pytest.raises(ValueError, match="permId"):              # round 4: the record itself is malformed
        s.option_probe_close_clear(CLOSE, at=AT, proof=proof)
    assert json.loads(s._db.execute("SELECT close FROM option_probe WHERE id=1").fetchone()[0]) == c   # unchanged


def test_boot_reads_a_malformed_close_as_failure_and_rolled_back(tmp_path):
    s = store(tmp_path)
    opened(s)
    intent(s)
    bad = json.dumps(rec(tries=True))
    s._db.execute("UPDATE option_probe SET close=? WHERE id=1", (bad,))
    with pytest.raises(ValueError, match="malformed"):
        s.option_probe_boot(at=AT)
    assert "unreadable" in (s.fence_rollback() or "")
    with pytest.raises(SendRefused):
        s.option_probe_close_terminal(CLOSE, at=AT, filled=False, evidence=cev(s, filled=False))


@pytest.mark.parametrize("bad", [rec(status="active"), {**rec(), "prev_limit": None}, rec(tries=7), rec(tries=0),
                                 rec(tries=-1), rec(session="2026-12-12"), rec(limit="-0.4"), rec(limit="0.10"),
                                 {**rec(), "active": True}, {k: v for k, v in rec().items() if k != "client_id"},
                                 rec(limit=-0.4), rec(order_id=0), rec(order_id=None), rec(client_id=None),
                                 rec(client_id=-1), rec(status="cleared", perm_id=9100), rec(session="2026-12-8")])
def test_a_close_record_of_any_other_shape_is_refused(tmp_path, bad):
    from stock_agent.ibkr.orders_store import load_close
    with pytest.raises((ValueError, TypeError)):
        load_close(json.dumps(bad))


def test_every_close_record_the_store_writes_passes_the_hooks_read_contract(tmp_path):
    from stock_agent.ibkr.option_probe_hooks import close_record_problem
    s = store(tmp_path)
    opened(s)
    seen = [intent(s, limit=D("-0"))["close"], s.option_probe_close_bind(CLOSE, at=AT)["close"],
            s.option_probe_close_bind(CLOSE, perm_id=9100, at=AT)["close"],
            s.option_probe_close_terminal(CLOSE, at=AT, filled=False, evidence=cev(s, filled=False))["close"], intent(s, CLOSE2, D("-1.25"))["close"]]
    seen.append(hw(tmp_path)["option_close"])
    seen.append(read_option_probe(tmp_path / "orders.sqlite3")["close"])
    for c in seen:
        assert close_record_problem(c) == "" and set(c) == {"ref", "client_id", "order_id", "perm_id", "limit",
                                                            "status", "tries", "session"}
    assert (seen[0]["limit"], seen[4]["limit"], seen[4]["tries"]) == ("0.00", "-1.25", 2)


def test_a_weekend_session_close_is_refused(tmp_path):
    s = store(tmp_path)
    opened(s)
    sat = datetime(2026, 12, 12, 16, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="trading date"):
        intent(s, session="2026-12-12", at=sat)
    assert s.option_probe_state()["close"] is None


# ------------------------------------------------------------------ B6 for the orderId and the close record
def test_a_tampered_close_mirror_reads_as_rolled_back_and_refuses_close_writes(tmp_path):
    s = store(tmp_path)
    opened(s)
    intent(s)
    _tamper(tmp_path, option_close=rec(tries=6))
    assert "option_close" in (s.fence_rollback() or "")
    for fn in (lambda: s.option_probe_close_bind(CLOSE, at=AT),
               lambda: s.option_probe_close_terminal(CLOSE, at=AT, filled=True, evidence=cev(s, filled=True)),
               lambda: intent(s, CLOSE2)):
        with pytest.raises(SendRefused):
            fn()


def test_restoring_an_older_db_keeps_the_sidecar_order_id_and_close_lock_at_clear(tmp_path):
    s = store(tmp_path)
    opened(s)
    backup(tmp_path)                                                # open, no close
    intent(s)
    s.option_probe_close_bind(CLOSE, perm_id=9100, at=AT)
    want = s.option_probe_state()["close"]
    r = restore(tmp_path, s)
    assert r.fence_rollback() is not None and r.option_probe_state()["close"] is None
    with pytest.raises(SendRefused):
        intent(r, CLOSE2)
    r.fence_operator(by="operator", at=AT, clear_rollback=True)
    st = r.option_probe_state()
    assert st["close"] == want and st["order_id"] == 55 and st["status"] == "open" and st["rolled_back"] is None
    h = hw(tmp_path)
    assert h["option_close"] == want and h["option_order_id"] == 55
    with pytest.raises(ValueError, match="terminal"):                       # the lock survived the restore
        intent(r, CLOSE2)


def test_a_pending_send_close_at_clear_puts_the_lane_on_hold(tmp_path):
    s = store(tmp_path)
    opened(s)
    intent(s)
    _tamper(tmp_path, option_ticket_rev=99)
    s.fence_operator(by="operator", at=AT, clear_rollback=True)
    st = s.option_probe_state()
    assert st["status"] == "hold" and st["close"] == rec() and st["rolled_back"] is None


def test_two_order_ids_for_one_order_at_clear_put_the_lane_on_hold(tmp_path):
    s = store(tmp_path)
    opened(s)
    _tamper(tmp_path, option_order_id=99, option_client_id=7)
    assert "option_order_id" in (s.fence_rollback() or "")
    s.fence_operator(by="operator", at=AT, clear_rollback=True)
    st = s.option_probe_state()
    assert st["status"] == "hold" and st["rolled_back"] is None


def test_clear_keeps_the_higher_tries_and_the_unfinished_status_of_the_same_close(tmp_path):
    s = store(tmp_path)
    opened(s)
    intent(s, "sa-opt-close-1")
    s.option_probe_close_bind("sa-opt-close-1", perm_id=9071, at=AT)
    for n in range(2, 5):
        resend(s, f"sa-opt-close-{n - 1}", f"sa-opt-close-{n}", D("-0.40"), 70 + n)
    last = s.option_probe_state()["close"]
    assert (last["tries"], last["status"]) == (4, "working")
    _tamper(tmp_path, option_close=dict(last, status="terminal", tries=2))     # an older sidecar copy
    s.fence_operator(by="operator", at=AT, clear_rollback=True)
    c = s.option_probe_state()["close"]
    assert (c["tries"], c["status"], c["order_id"]) == (4, "working", 74)
    assert s.option_probe_state()["status"] == "open"


def test_an_option_lane_table_from_before_the_close_columns_is_migrated(tmp_path):
    p = tmp_path / "old.sqlite3"
    db = sqlite3.connect(str(p))
    db.execute("CREATE TABLE option_probe (id INTEGER PRIMARY KEY CHECK (id = 1), state TEXT NOT NULL,"
               " used INTEGER NOT NULL DEFAULT 0, locked INTEGER NOT NULL DEFAULT 0, at TEXT NOT NULL)")
    db.execute("INSERT INTO option_probe VALUES (1, ?, 0, 0, ?)", (op.dump(op.fresh_state()), AT.isoformat()))
    db.commit()
    db.close()
    got = read_option_probe(p)
    assert got["order_id"] is None and got["close"] is None and got["status"] == "idle"
    s = SqliteOrderStore(p)
    cols = {r[1] for r in s._db.execute("PRAGMA table_info(option_probe)")}
    assert {"close", "frozen"} <= cols and "order_id" not in cols and s.option_probe_state()["close"] is None


# ------------------------------------------------------------------ options risk review S1-S4 + P1 (3 Dec)
PROOF = {"by": "operator", "at": "2026-12-08T15:59:00+00:00", "open_orders": "none", "completed_orders": "none",
         "executions": "none", "positions": "none"}


def test_s1_a_rolled_back_db_reads_as_hold_with_no_ticket_never_its_stale_open(tmp_path):
    s = store(tmp_path)
    opened(s)
    backup(tmp_path)                                                        # open
    s.option_probe_transition(REF, "hold", at=AT)
    r = restore(tmp_path, s)
    st = r.option_probe_state()
    assert st["rolled_back"] and (st["status"], st["ticket"]) == ("hold", None)
    assert op.m9_lane_freeze_reason(st) and not op.stage_change_allowed(st)


def test_s1_an_unreadable_lane_reads_as_hold_instead_of_raising(tmp_path):
    s = store(tmp_path)
    s._db.execute("UPDATE option_probe SET close='{bad' WHERE id=1")
    st = s.option_probe_state()
    assert st["status"] == "hold" and st["ticket"] is None and "unreadable" in st["rolled_back"]


@pytest.mark.parametrize("after", ["consume", "sent", "open"])
def test_s2_a_rollback_to_pre_consume_idle_restores_the_record_in_hold(tmp_path, after):
    s = store(tmp_path, armed=False)
    backup(tmp_path)                                                        # idle, never armed
    s.option_probe_operator(by="operator", at=AT, approve=ticket())
    consume(s)
    if after != "consume":
        s.option_probe_transition(REF, "sent", at=AT, perm_id=9001)
    if after == "open":
        s.option_probe_transition(REF, "open", at=AT)
    r = restore(tmp_path, s)
    r.fence_operator(by="operator", at=AT, clear_rollback=True)
    st = r.option_probe_state()
    assert st["status"] == "hold" and st["record"]["ref"] == REF and st["frozen"] == 0 and st["locked"] == 1
    assert st["perm_id"] == (None if after == "consume" else 9001)
    assert op.m9_lane_freeze_reason(st) and not op.stage_change_allowed(st)
    r.fence_operator(by="operator", at=AT, reset_cumulative=True)
    with pytest.raises(ValueError, match="live"):
        r.fence_operator(by="operator", at=AT, set_stage=2)


@pytest.mark.parametrize("sidecar", ["corrupt", "missing"])
def test_s2_an_unknown_sidecar_over_an_idle_lane_freezes_until_the_audited_account_wide_clear(tmp_path, sidecar):
    s = store(tmp_path)
    p = tmp_path / "orders.sqlite3.hw"
    if sidecar == "corrupt":
        p.write_text("{not json")
    else:
        p.unlink()
    s.fence_operator(by="operator", at=AT, clear_rollback=True)
    st = s.option_probe_state()
    assert (st["frozen"], st["status"], st["ticket"]) == (1, "hold", None) and hw(tmp_path)["option_frozen"] == 1
    assert op.m9_lane_freeze_reason(st) and not op.stage_change_allowed(st)
    assert read_option_probe(tmp_path / "orders.sqlite3")["status"] == "hold"
    s.fence_operator(by="operator", at=AT, reset_cumulative=True)
    with pytest.raises(ValueError, match="frozen"):
        s.fence_operator(by="operator", at=AT, set_stage=2)
    with pytest.raises(ValueError, match="frozen"):
        s.option_probe_operator(by="operator", at=AT, revoke=True)
    with pytest.raises(ValueError, match="frozen"):
        s.option_probe_operator(by="operator", at=AT, clear_no_send=PROOF)    # only the account-wide unfreeze
    with pytest.raises(ValueError, match="never a dict"):                   # U1: only a minted proof
        s.option_probe_operator(by="operator", at=AT, unfreeze=PROOF)
    st = s.option_probe_state()
    assert (st["frozen"], st["status"]) == (1, "hold") and hw(tmp_path)["option_frozen"] == 1
    assert op.m9_lane_freeze_reason(st) and s.fence_rollback() is None
    uv = s.option_probe_unfreeze_view()                                      # nothing known: no session
    assert uv == {"hw_view": None, "session": None, "after": None, "last_at": None, "evict_client_id": None}
    with pytest.raises(ValueError, match="owner-attested manual unfreeze"):   # S-R4-2: API-only refused
        s.option_probe_operator(by="operator", at=AT, unfreeze=uproof(None, session=None, after=None))
    assert s.option_probe_state()["frozen"] == 1
    v = s.option_probe_operator(by="operator", at=datetime.fromisoformat(LC), unfreeze=muproof(None, session=None, after=None))
    assert (v["frozen"], v["status"], v["locked"], v["ticket"], v["record"]) == (0, "idle", 1, None, None)
    assert hw(tmp_path)["option_frozen"] == 0 and op.stage_change_allowed(v) and s.fence_rollback() is None
    assert hw(tmp_path)["option_frozen_clues"] is None
    assert any("manual unfreeze (U1)" in x and "u1_manual_attested" in x
               for (x,) in s._db.execute("SELECT label FROM option_probe_log"))
    with pytest.raises(ValueError, match="exhausted"):                      # debit spent: no new ticket
        s.option_probe_operator(by="operator", at=AT, approve=ticket())


_SAY = object()


def _reads(view, mint, *, positions, open_trades, t, **extra):
    return [mint(view, at=x, account="U0000001", fresh_connection=True,
                 complete=dict.fromkeys(hooks.CLEAR_READ_SOURCES, True), open_trades=list(open_trades),
                 completed_trades=[], fills=[], positions=list(positions), **extra) for x in t]


def uproof(view, *, session, after, positions=(), open_trades=(), at=T2, t=(T0, T1), evict=_SAY):
    """U1: an API-only UnfreezeProof minted by the hooks from two all-client reads >= 30 s apart."""
    reads = _reads(view, hooks.unfreeze_read, positions=positions, open_trades=open_trades, t=t)
    return hooks.unfreeze_proof(view, reads, by="operator", at=at, gateway="gateway up; marker run-1",
                                runner_lock_free=True, session=session, after=after,
                                evicted_client_id=(None if view is None else view["client_id"]) if evict is _SAY
                                else evict)


def muproof(view, *, session, after, finding="no_trade", t=None, at=None):
    """U1 manual (S-R4-2): the owner-attested unfreeze for a later / unknown session (Day-2 reads)."""
    t = t or (LA, LB)
    reads = _reads(view, hooks.manual_unfreeze_read, positions=(), open_trades=(), t=t, underlying_unexplained=0)
    return hooks.manual_unfreeze_proof(view, reads, by="operator", at=at or LC, gateway="gateway up; marker run-1",
                                       runner_lock_free=True, session=session, after=after,
                                       evicted_client_id=None if view is None else view["client_id"],
                                       attestation=dict(ATTEST, finding=finding))


def u1(s, **kw):
    """The proof built from exactly what the store will check (option_probe_unfreeze_view)."""
    uv = s.option_probe_unfreeze_view()
    return uproof(uv["hw_view"], session=uv["session"], after=uv["after"], **kw)


def _frozen(tmp_path):
    """Frozen with NOTHING known (the .hw unlinked): session unknown, manual unfreeze only."""
    s = store(tmp_path)
    for t in ("entry_intents", "quarantine"):                                # an orphan probe M9a trace
        cols = "client_order_id, cost, margin, at" if t == "entry_intents" else "seq, client_order_id, at"
        vals = (REF2, "194.3852", "0", AT.isoformat()) if t == "entry_intents" else (1, REF2, AT.isoformat())
        s._db.execute(f"INSERT INTO {t} ({cols}) VALUES ({', '.join('?' * len(vals))})", vals)
    s._db.execute("INSERT INTO entry_intents (client_order_id, cost, margin, at) VALUES (?, ?, ?, ?)",
                  ("sa-stk-9", "100", "0", AT.isoformat()))                 # a stock intent: never touched
    (tmp_path / "orders.sqlite3.hw").unlink()
    s.fence_operator(by="operator", at=AT, clear_rollback=True)
    assert s.option_probe_state()["frozen"] == 1
    return s


def _frozen_known(tmp_path, *, sent=False, orphan=False, clear_at=AT, late_row=None):
    """S-R4-1 scenario (reviewer 1b): consumed, the DB restored from before the consume and the
    .hw record lost, then clear_rollback -> frozen, but the .hw send row / ids / conId and the
    NY session survive as durable frozen clues (mirrored in the .hw)."""
    s = store(tmp_path)
    backup(tmp_path)
    consume(s)
    if sent:
        s.option_probe_transition(REF, "sent", at=AT, perm_id=9001)
    r = restore(tmp_path, s)
    _tamper(tmp_path, option_record=None)
    r._db.execute("INSERT INTO entry_intents (client_order_id, cost, margin, at) VALUES (?, ?, ?, ?)",
                  ("sa-stk-9", "100", "0", AT.isoformat()))                 # a stock intent: never touched
    if orphan:                                                               # a second probe ref: conflict
        r._db.execute("INSERT INTO quarantine (seq, client_order_id, at) VALUES (?, ?, ?)",
                      (1, REF2, AT.isoformat()))
    if late_row:                                                             # a later same-ref DB trace
        r._db.execute("INSERT INTO quarantine (seq, client_order_id, at) VALUES (?, ?, ?)", (2, REF, late_row))
    r.fence_operator(by="operator", at=clear_at, clear_rollback=True)
    assert r.option_probe_state()["frozen"] == 1
    return r


def test_s_r4_1_the_rollback_clear_keeps_durable_frozen_clues_in_the_db_and_the_hw(tmp_path):
    s = _frozen_known(tmp_path)
    c = s.option_probe_state()["frozen_clues"]
    assert c == hw(tmp_path)["option_frozen_clues"]
    assert (c["had_send"], c["refs"], c["ids"], c["client_ids"], c["session"], c["first_at"], c["last_at"]) == \
        (False, [REF], [[41, 7]], [7], "2026-12-08", AT.isoformat(), AT.isoformat())
    assert LONG in c["con_ids"]
    assert any("froze the option probe: clues" in x for (x,) in s._db.execute("SELECT label FROM option_probe_log"))
    s.fence_operator(by="operator", at=AT, reset_cumulative=True)            # another operator write keeps them
    assert s.option_probe_state()["frozen_clues"] == c == hw(tmp_path)["option_frozen_clues"]
    uv = s.option_probe_unfreeze_view()
    assert uv == {"hw_view": {"ref": REF, "order_id": 41, "client_id": 7, "long_con_id": c["con_ids"][0],
                              "short_con_id": c["con_ids"][1] if len(c["con_ids"]) > 1 else None},
                  "session": "2026-12-08", "after": AT.isoformat(), "last_at": AT.isoformat(), "evict_client_id": 7}
    assert read_option_probe(tmp_path / "orders.sqlite3")["frozen_clues"] == c


EVIDENCE = ("option_probe_state", "option_perm_id", "option_order_id", "option_client_id", "option_sent_ever",
            "option_record", "option_close", "option_close_placed_at")


@pytest.mark.parametrize("sent", [True, False])
def test_s_r4_1_freezing_never_lowers_the_hw_top_level_evidence_until_a_proven_unfreeze(tmp_path, sent):
    """Lead BLOCKER on a6f7324 (fail-before): freezing, a later operator write, a restart and a
    second rollback clear keep every top-level .hw evidence field; only the proven unfreeze
    lowers them, after its audit row has recorded them."""
    s = store(tmp_path)
    backup(tmp_path)
    consume(s)
    if sent:
        s.option_probe_transition(REF, "sent", at=AT, perm_id=9001)
    r = restore(tmp_path, s)
    _tamper(tmp_path, option_record=None)
    before = {k: hw(tmp_path)[k] for k in EVIDENCE}
    assert before["option_order_id"] == 41 and before["option_perm_id"] == (9001 if sent else 0)
    r.fence_operator(by="operator", at=AT, clear_rollback=True)
    assert r.option_probe_state()["frozen"] == 1
    assert {k: hw(tmp_path)[k] for k in EVIDENCE} == before                  # freezing lowers nothing
    r.fence_operator(by="operator", at=AT, reset_cumulative=True)
    assert {k: hw(tmp_path)[k] for k in EVIDENCE} == before
    r.close()
    r = SqliteOrderStore(tmp_path / "orders.sqlite3")                       # restart: no rollback, same story
    assert r.fence_rollback() is None and {k: hw(tmp_path)[k] for k in EVIDENCE} == before
    backup(tmp_path)
    r.fence_operator(by="operator", at=AT, reset_cumulative=True)            # one more .hw sequence
    r = restore(tmp_path, r)                                                 # rolled back again while frozen
    r.fence_operator(by="operator", at=AT, clear_rollback=True)
    assert r.option_probe_state()["frozen"] == 1 and {k: hw(tmp_path)[k] for k in EVIDENCE} == before
    if sent:
        with pytest.raises(ValueError, match="IBKR"):                       # had_send: no tool exit
            r.option_probe_operator(by="operator", at=AT, unfreeze=u1(r))
        assert {k: hw(tmp_path)[k] for k in EVIDENCE} == before
        return
    v = r.option_probe_operator(by="operator", at=AT, unfreeze=u1(r))      # the proven unfreeze
    assert v["frozen"] == 0 and hw(tmp_path)["option_order_id"] == 0
    (label,) = [x for (x,) in r._db.execute("SELECT label FROM option_probe_log WHERE label LIKE '%unfreeze (U1)%'")]
    assert '"option_order_id": 41' in label and '"option_probe_state": "pending_send"' in label


def test_3254713_1_the_retained_hw_view_never_lowers_state_close_perm_or_placed_at():
    from stock_agent.ibkr.orders_store import _stronger_hw

    c0 = {"ref": "c", "client_id": 7, "order_id": 50, "perm_id": None, "limit": "0.90", "status": "pending_send",
          "tries": 1, "session": "2026-12-08"}
    c1 = dict(c0, perm_id=999999, status="working")
    kept = {"option_probe_state": "pending_send", "option_close": c0, "option_close_placed_at": AT.isoformat()}
    side = {"option_probe_state": "open", "option_close": c1,
            "option_close_placed_at": (AT + timedelta(seconds=5)).isoformat(), "option_perm_id": 9001}
    for out in (_stronger_hw(kept, side), _stronger_hw(side, kept)):
        assert out["option_probe_state"] == "open" and out["option_close"] == c1 and out["option_perm_id"] == 9001
        assert out["option_close_placed_at"] == AT.isoformat()                 # the earlier stamp
    assert _stronger_hw({"option_probe_state": "manual_reconcile"}, {"option_probe_state": "closed"})[
        "option_probe_state"] == "manual_reconcile"
    assert _stronger_hw({"option_close": dict(c1, status="terminal")}, {"option_close": c1})["option_close"][
        "status"] == "terminal"
    w2, ps2 = dict(c1, tries=2), dict(c0, tries=3)                         # same close: tries max, perm OR
    assert _stronger_hw({"option_close": w2}, {"option_close": ps2})["option_close"] == dict(c1, tries=3)
    assert _stronger_hw({"option_probe_state": "hold"}, {"option_probe_state": "sent"})["option_probe_state"] == \
        "hold"                                                               # hold = sent on input (tie: a)


def test_conflicting_perm_ids_are_recorded_and_the_freeze_stays(tmp_path):
    s = _frozen_known(tmp_path, sent=True)                                   # retained permId 9001
    backup(tmp_path)
    s.fence_operator(by="operator", at=AT, reset_cumulative=True)
    r = restore(tmp_path, s)
    _tamper(tmp_path, option_perm_id=9002)                                   # a different permId appears
    r.fence_operator(by="operator", at=AT, clear_rollback=True)
    st = r.option_probe_state()
    assert st["frozen"] == 1 and any("conflicting permIds [9001, 9002]" in w for w in st["frozen_clues"]["why"])
    assert hw(tmp_path)["option_perm_id"] in (9001, 9002) and st["frozen_clues"]["had_send"] is True


def test_u1_unfreeze_resolves_every_probe_trace_keeps_the_lock_and_logs_the_proof(tmp_path):
    s = _frozen_known(tmp_path)
    assert REF in s.open_intents()
    proof = u1(s, positions=[NS(account="U0000001", contract=NS(secType="STK", conId=999, symbol="XYZ"),
                                position=100.0)])                           # a stock position is fine
    v = s.option_probe_operator(by="operator", at=AT, unfreeze=proof)
    assert (v["frozen"], v["status"], v["locked"], v["ticket"]) == (0, "idle", 1, None)
    assert REF not in s.open_intents() and "sa-stk-9" in s.open_intents()   # M9a lifts; stock intents stay
    assert not any(q["client_order_id"] == REF for q in s.quarantined())
    (label,) = [x for (x,) in s._db.execute("SELECT resolved_by FROM entry_intents WHERE client_order_id=?", (REF,))]
    assert "unfreeze (U1)" in label and proof.audit()["read2_digest"] in label and "session 2026-12-08" in label
    assert '"refs": ["%s"]' % REF in label and "-> cleared_no_send" in label   # the clues are audited
    assert hw(tmp_path)["option_frozen_clues"] is None and v["frozen_clues"] is None
    with pytest.raises(ValueError, match="not frozen"):
        s.option_probe_operator(by="operator", at=AT, unfreeze=proof)


def test_u1_unfreeze_refuses_a_wrong_view_session_eviction_or_sidecar_trace(tmp_path, monkeypatch):
    s = _frozen_known(tmp_path)
    uv = s.option_probe_unfreeze_view()
    view, kw = uv["hw_view"], {"session": uv["session"], "after": uv["after"]}
    with pytest.raises(ValueError):                                          # any option position: no proof
        uproof(view, positions=[opt_pos(888, 1.0)], **kw)
    with pytest.raises(ValueError):                                          # S-R4-1: the clue view is required
        s.option_probe_operator(by="operator", at=AT, unfreeze=uproof(None, **kw))
    with pytest.raises(ValueError, match="owner-attested manual unfreeze"):   # S-R4-2: a later session
        s.option_probe_operator(by="operator", at=datetime.fromisoformat(LC), unfreeze=uproof(view, t=(LA, LB), at=LC, **kw))
    with pytest.raises(ValueError, match="owner-attested manual unfreeze"):   # minted for a session it lacks
        s.option_probe_operator(by="operator", at=datetime.fromisoformat(LC), unfreeze=uproof(view, t=(LA, LB), at=LC,
                                                                      session="2026-12-09", after=None))
    early = ("2026-12-08T15:58:00+00:00", "2026-12-08T15:58:31+00:00")
    with pytest.raises(ValueError):                                          # read 1 before the probe's timestamp
        s.option_probe_operator(by="operator", at=AT, unfreeze=uproof(view, t=early, at=T0, **kw))
    with pytest.raises(ValueError):                                          # Way 2: clientId 7 not evicted
        s.option_probe_operator(by="operator", at=AT, unfreeze=uproof(view, evict=8, **kw))
    with pytest.raises(ValueError, match="UnfreezeProof"):
        s.option_probe_operator(by="operator", at=AT, unfreeze=xproof_like())
    monkeypatch.setattr(s, "_lane_gate", lambda db: None)                    # past the mirror check: the
    for k in ({"option_perm_id": 5}, {"option_sent_ever": True}):           # unfreeze's own sidecar predicate
        good = hw(tmp_path)
        _tamper(tmp_path, **k)
        with pytest.raises(ValueError, match="permId or a send"):
            s.option_probe_operator(by="operator", at=AT, unfreeze=u1(s))
        (tmp_path / "orders.sqlite3.hw").write_text(json.dumps(good))
    (tmp_path / "orders.sqlite3.hw").write_text("{not json")
    with pytest.raises(ValueError, match="unreadable"):
        s.option_probe_operator(by="operator", at=AT, unfreeze=uproof(view, **kw))
    st = s.option_probe_state()
    assert st["frozen"] == 1 and REF in s.open_intents() and st["frozen_clues"]["refs"] == [REF]


def test_u1_conflicting_clues_refuse_the_api_unfreeze(tmp_path):
    s = _frozen_known(tmp_path, orphan=True)
    assert s.option_probe_state()["frozen_clues"]["refs"] == sorted([REF, REF2])
    with pytest.raises(ValueError, match="conflict"):
        s.option_probe_unfreeze_view()
    view = {"ref": REF, "order_id": 41, "client_id": 7, "long_con_id": LONG, "short_con_id": None}
    with pytest.raises(ValueError, match="conflict"):
        s.option_probe_operator(by="operator", at=AT,
                                unfreeze=uproof(view, session="2026-12-08", after=AT.isoformat()))
    assert s.option_probe_state()["frozen"] == 1


def test_u1_had_send_clues_refuse_every_unfreeze_and_the_hw_keeps_them(tmp_path):
    s = _frozen_known(tmp_path, sent=True)
    c = s.option_probe_state()["frozen_clues"]
    assert c["had_send"] is True and c["why"] and hw(tmp_path)["option_frozen_clues"] == c
    view = {"ref": REF, "order_id": 41, "client_id": 7, "long_con_id": LONG, "short_con_id": None}
    for proof in (uproof(view, session="2026-12-08", after=AT.isoformat()),
                  muproof(view, session="2026-12-08", after=AT.isoformat())):
        with pytest.raises(ValueError, match="IBKR"):
            s.option_probe_operator(by="operator", at=datetime.fromisoformat(LC), unfreeze=proof)
    assert s.option_probe_state()["frozen"] == 1 and hw(tmp_path)["option_frozen_clues"] == c


def test_u1_manual_attested_trade_without_a_record_is_committed_frozen_and_blocks_a_later_no_trade(tmp_path):
    s = _frozen_known(tmp_path)
    uv = s.option_probe_unfreeze_view()
    kw = {"session": uv["session"], "after": uv["after"]}
    lc = datetime.fromisoformat(LC)
    v = s.option_probe_operator(by="operator", at=lc, unfreeze=muproof(uv["hw_view"], finding="trade", **kw))
    assert v["frozen"] == 1 and REF in s.open_intents() and op.m9_lane_freeze_reason(v)
    assert (v["status"], v["ticket"]) == ("hold", None)                     # S1 clamp on the return (3254713-2)
    assert v == {k: x for k, x in s.option_probe_state().items() if k != "rolled_back"}
    c = v["frozen_clues"]
    assert c["had_send"] is True and "owner attested trade" in c["why"] and hw(tmp_path)["option_frozen_clues"] == c
    assert any("manual unfreeze (U1)" in x and "attest_finding=trade" in x and "stays FROZEN" in x
               for (x,) in s._db.execute("SELECT label FROM option_probe_log"))   # the audit row is durable
    with pytest.raises(ValueError, match="IBKR"):                           # no later no_trade can lift it
        s.option_probe_operator(by="operator", at=lc, unfreeze=muproof(uv["hw_view"], **kw))
    assert s.option_probe_state()["frozen"] == 1


def test_u1_manual_unfreeze_later_session_no_trade_lifts(tmp_path):
    s = _frozen_known(tmp_path)
    uv = s.option_probe_unfreeze_view()
    kw = {"session": uv["session"], "after": uv["after"]}
    v = s.option_probe_operator(by="operator", at=datetime.fromisoformat(LC), unfreeze=muproof(uv["hw_view"], **kw))
    assert (v["frozen"], v["status"], v["locked"]) == (0, "idle", 1) and REF not in s.open_intents()
    assert hw(tmp_path)["option_frozen_clues"] is None


def test_u1_after_is_the_earliest_probe_stamp_a_later_day_clear_never_moves_it(tmp_path):
    s = _frozen_known(tmp_path, clear_at=datetime.fromisoformat(LA))         # cleared on Day 2
    uv = s.option_probe_unfreeze_view()
    assert (uv["session"], uv["after"]) == ("2026-12-08", AT.isoformat())


def test_u1_read_one_must_follow_the_latest_probe_stamp_while_after_is_the_earliest(tmp_path):
    late = "2026-12-08T16:30:00+00:00"
    s = _frozen_known(tmp_path, late_row=late)
    uv = s.option_probe_unfreeze_view()
    assert (uv["session"], uv["after"], uv["last_at"]) == ("2026-12-08", AT.isoformat(), late)
    with pytest.raises(ValueError, match="latest recorded timestamp"):
        s.option_probe_operator(by="operator", at=AT, unfreeze=u1(s))       # reads 16:00 / 16:00:31
    t = ("2026-12-08T16:31:00+00:00", "2026-12-08T16:31:31+00:00")
    v = s.option_probe_operator(by="operator", at=AT, unfreeze=u1(s, t=t, at="2026-12-08T16:32:00+00:00"))
    assert v["frozen"] == 0


def xproof_like():
    return object()


def test_s2_an_idle_replacement_ticket_in_the_sidecar_is_not_frozen(tmp_path):
    s = store(tmp_path)
    consume(s)
    s.mark_not_sent_recheck_failed(REF, at=AT, why="quote moved")
    s.option_probe_operator(by="operator", at=AT, approve=ticket())        # idle again, used = 1
    _tamper(tmp_path, option_ticket_rev=99)
    s.fence_operator(by="operator", at=AT, clear_rollback=True)
    st = s.option_probe_state()
    assert (st["frozen"], st["status"], st["locked"]) == (0, "idle", 1)


def test_s3_a_generic_resolve_never_clears_the_probe_marker_and_open_resolves_it_atomically(tmp_path):
    s = store(tmp_path)
    consume(s)
    s.option_probe_transition(REF, "sent", at=AT, perm_id=9001)
    assert s.resolve_intent(REF, why="open at IBKR", at=AT) == 0 and REF in s.open_intents()
    with pytest.raises(ValueError, match="option probe"):
        s.clear_intents(by="operator", at=AT, client_order_id=REF)
    s.reserve_intent("sa-stk-1", D(100), D(100), at=AT)
    assert s.clear_intents(by="operator", at=AT) == 1 and REF in s.open_intents()
    s.option_probe_transition(REF, "open", at=AT)
    assert REF not in s.open_intents()


@pytest.mark.parametrize("path", ["sent_closed", "hold_closed", "close_fill"])
def test_s3_closed_resolves_the_marker_in_the_same_transaction(tmp_path, path):
    s = store(tmp_path)
    consume(s)
    s.option_probe_transition(REF, "sent", at=AT, perm_id=9001)
    if path == "hold_closed":
        s.option_probe_transition(REF, "hold", at=AT)
    if path == "close_fill":
        s.option_probe_transition(REF, "open", at=AT)
        s.reserve_intent(REF, COST, COST, at=AT)                            # a re-reserved marker (clear path)
        intent(s)
        s.option_probe_close_bind(CLOSE, perm_id=9100, at=AT)
        assert REF in s.open_intents()
        s.option_probe_close_terminal(CLOSE, at=AT, filled=True, evidence=cev(s, filled=True))
    else:
        assert REF in s.open_intents()
        s.option_probe_transition(REF, "closed", at=AT)
    assert REF not in s.open_intents() and s.option_probe_state()["status"] == "closed"


def test_s3_a_clean_boundary_does_not_release_the_probe_identity(tmp_path):
    s = store(tmp_path, armed=False)
    backup(tmp_path)
    s.option_probe_operator(by="operator", at=AT, approve=ticket())
    consume(s)
    r = restore(tmp_path, s)
    r.fence_operator(by="operator", at=AT, clear_rollback=True)
    assert REF in {q["client_order_id"] for q in r.quarantined()} and REF in r.open_intents()
    r.fence_operator(by="operator", at=AT, clean_boundary={"resubmit_off": True, "no_queued_orders": True,
                                                           "session_reconciled": True})
    assert REF in {q["client_order_id"] for q in r.quarantined()} and REF in r.open_intents()


def test_s4_the_read_only_status_honours_the_sidecar(tmp_path):
    s = store(tmp_path, armed=False)
    backup(tmp_path)
    s.option_probe_operator(by="operator", at=AT, approve=ticket())
    consume(s)
    assert read_option_probe(tmp_path / "orders.sqlite3")["rolled_back"] is None
    r = restore(tmp_path, s)
    r.close()
    before = (tmp_path / "orders.sqlite3.hw").read_bytes()
    got = read_option_probe(tmp_path / "orders.sqlite3")
    assert got["rolled_back"] and (got["status"], got["ticket"]) == ("hold", None)
    assert (tmp_path / "orders.sqlite3.hw").read_bytes() == before         # read, never written


def test_s4_an_unreadable_sidecar_reads_as_hold(tmp_path):
    s = store(tmp_path)
    s.close()
    (tmp_path / "orders.sqlite3.hw").write_text("{not json")
    got = read_option_probe(tmp_path / "orders.sqlite3")
    assert got["rolled_back"] and got["status"] == "hold"


def test_p1_clear_no_send_is_refused_once_a_perm_id_or_a_send_was_recorded(tmp_path):
    s = store(tmp_path)
    consume(s)
    s.option_probe_transition(REF, "hold", at=AT)
    proof = xproof(s)                                      # minted while never sent, no permId
    t3 = tmp_path / "c"
    t3.mkdir()
    s3 = store(t3)
    consume(s3)
    s3.option_probe_transition(REF, "hold", at=AT, perm_id=9001)   # a lookup on hold found a permId
    with pytest.raises(ValueError, match="permId or was sent"):
        s3.option_probe_operator(by="operator", at=AT, clear_no_send=proof)
    t = tmp_path / "b"
    t.mkdir()
    s2 = store(t)
    consume(s2)
    s2.option_probe_transition(REF, "sent", at=AT)
    s2.option_probe_transition(REF, "hold", at=AT)
    with pytest.raises(ValueError, match="permId or was sent"):
        s2.option_probe_operator(by="operator", at=AT, clear_no_send=proof)
    for x in (s2, s3):
        assert x.option_probe_state()["status"] == "hold" and REF in x.open_intents()


def test_p1_a_pre_allocated_order_id_is_durable_in_the_consume(tmp_path):
    s = store(tmp_path)
    with pytest.raises(ValueError, match="positive int"):
        consume(s, order_id=True)
    unconsumed(s)
    consume(s, order_id=55)
    assert s.option_probe_state()["order_id"] == 55 and s.lookup(REF).order_id == 55
    assert hw(tmp_path)["option_order_id"] == 55 and hw(tmp_path)["option_client_id"] == 7
    s.option_probe_transition(REF, "sent", at=AT, perm_id=9001)
    assert s.option_probe_state()["sent_ever"] is True


def test_p1_a_replacement_ticket_starts_without_the_old_order_id(tmp_path):
    s = store(tmp_path)
    consume(s, order_id=55)
    s.mark_not_sent_recheck_failed(REF, at=AT, why="quote moved")
    s.option_probe_operator(by="operator", at=AT, approve=ticket())
    assert s.option_probe_state()["order_id"] is None
    consume(s, order(REF2), order_id=56)
    assert s.option_probe_state()["order_id"] == 56


# ------------------------------------------------------------------ deck review S5 / S7 (3 Dec)
def test_s5_a_terminal_needs_a_working_close_with_its_perm_id_bound(tmp_path):
    s = store(tmp_path)
    opened(s)
    intent(s)
    for filled in (False, True):                       # pending_send: may be live but unseen
        with pytest.raises(ValueError, match="close_clear"):
            s.option_probe_close_terminal(CLOSE, at=AT, filled=filled, evidence=cev(s, filled=filled))
    s.option_probe_close_bind(CLOSE, at=AT)            # placeOrder returned, no permId yet
    with pytest.raises(ValueError, match="permId none"):
        s.option_probe_close_terminal(CLOSE, at=AT, filled=False, evidence=cev(s, filled=False))
    with pytest.raises(ValueError, match="terminal"):
        intent(s, CLOSE2)                              # the next close stays locked out
    s.option_probe_close_bind(CLOSE, perm_id=9100, at=AT)
    v = s.option_probe_close_terminal(CLOSE, at=AT, filled=False, evidence=cev(s, filled=False))
    assert v["close"]["status"] == "terminal_unfilled"


def test_s7_a_close_perm_id_is_never_the_opens_a_stock_orders_or_an_earlier_closes(tmp_path):
    s = store(tmp_path)
    opened(s)                                          # the open's permId is 9001
    s.record_send("sa-stk-1", client_id=7, submitted_at=AT, qty=1.0)
    s.record_ids("sa-stk-1", order_id=12, perm_id=9050)
    intent(s)
    for perm in (9001, 9050):
        with pytest.raises(ValueError, match="never a close's"):
            s.option_probe_close_bind(CLOSE, perm_id=perm, at=AT)
    assert s.option_probe_state()["close"]["perm_id"] is None
    s.option_probe_close_bind(CLOSE, perm_id=9100, at=AT)
    s.option_probe_close_terminal(CLOSE, at=AT, filled=False, evidence=cev(s, filled=False))
    intent(s, CLOSE2)
    with pytest.raises(ValueError, match="never a close's"):
        s.option_probe_close_bind(CLOSE2, perm_id=9100, at=AT)
    s.option_probe_close_bind(CLOSE2, perm_id=910, at=AT)           # "permId 910" never LIKE-matches 9100
    assert s.option_probe_state()["close"]["perm_id"] == 910


def test_u1_a_record_the_sidecar_names_ends_terminal_cleared_no_send_with_its_ids(tmp_path):
    other = store(tmp_path / "other")
    consume(other)                                                           # a real record (orderId 41 / client 7)
    rec_ = hw(tmp_path / "other")["option_record"]
    s = _frozen(tmp_path)
    _tamper(tmp_path, option_record=rec_, option_probe_state="pending_send", option_order_id=41, option_client_id=7)
    s.fence_operator(by="operator", at=AT, clear_rollback=True)              # restored from the sidecar, still frozen
    st = s.option_probe_state()
    assert (st["frozen"], st["record"]["ref"], st["order_id"], st["client_id"]) == (1, REF, 41, 7)
    uv = s.option_probe_unfreeze_view()                                      # the record names the session
    kw = {"session": uv["session"], "after": uv["after"]}
    assert kw == {"session": "2026-12-08", "after": AT.isoformat()}
    with pytest.raises(ValueError, match="different ref"):                  # a no-record proof does not cover it
        s.option_probe_operator(by="operator", at=AT, unfreeze=uproof(None, **kw))
    view = {"ref": REF, "order_id": 41, "client_id": 7, "long_con_id": LONG, "short_con_id": SHORT}
    assert uv["hw_view"] == view
    with pytest.raises(ValueError):                                          # the .hw ref seen at the broker
        trade = NS(contract=NS(secType="BAG", conId=0, comboLegs=[]), order=NS(orderRef=REF, orderId=1, clientId=0))
        uproof(view, open_trades=[trade], **kw)
    v = s.option_probe_operator(by="operator", at=AT, unfreeze=uproof(view, **kw))
    assert (v["frozen"], v["status"], v["order_id"], v["client_id"], v["perm_id"], v["sent_ever"], v["locked"]) == \
        (0, "cleared_no_send", 41, 7, None, False, 1)
    assert v["history"][-1]["outcome"] == "cleared_no_send" and v["history"][-1]["clear_kind"]
    assert hw(tmp_path)["option_probe_state"] == "cleared_no_send" and REF2 not in s.open_intents()
    assert op.stage_change_allowed(v) and s.fence_rollback() is None


def test_u1_manual_attested_trade_over_a_record_ends_manual_reconcile_and_keeps_m9a(tmp_path):
    other = store(tmp_path / "other")
    consume(other)
    rec_ = hw(tmp_path / "other")["option_record"]
    s = _frozen(tmp_path)
    _tamper(tmp_path, option_record=rec_, option_probe_state="pending_send", option_order_id=41, option_client_id=7)
    s.fence_operator(by="operator", at=AT, clear_rollback=True)
    uv = s.option_probe_unfreeze_view()
    v = s.option_probe_operator(by="operator", at=datetime.fromisoformat(LC), unfreeze=muproof(uv["hw_view"], finding="trade",
                                                                       session=uv["session"], after=uv["after"]))
    assert (v["frozen"], v["status"], v["perm_id"], v["locked"]) == (0, "manual_reconcile", None, 1)
    assert v["history"][-1]["clear_kind"] == "u1_manual_attested" and v["history"][-1]["attest_finding"] == "trade"
    assert REF2 in s.open_intents() and op.m9_lane_freeze_reason(v) and not op.stage_change_allowed(v)


LA, LB, LC = "2026-12-09T15:00:00+00:00", "2026-12-09T15:00:40+00:00", "2026-12-09T15:01:00+00:00"
ATTEST = {"owner": "owner", "attested_at": "2026-12-09T14:50:00+00:00", "statement_date": "2026-12-08",
          "finding": "no_trade"}


def mproof(s, *, finding="no_trade"):
    """X3a amended: the owner-attested later-session clear (two necessary reads + the attestation)."""
    lane = s.option_probe_state()
    reads = [hooks.manual_clear_read(lane, at=t, account="U0000001", fresh_connection=True,
                                     complete=dict.fromkeys(hooks.CLEAR_READ_SOURCES, True), open_trades=[],
                                     completed_trades=[], fills=[], positions=[], underlying_unexplained=D(0))
             for t in (LA, LB)]
    return hooks.manual_clear_proof(lane, reads, by="operator", at=LC, gateway="gateway up; marker run-2",
                                    runner_lock_free=True, evicted_client_id=lane["client_id"],
                                    attestation=dict(ATTEST, finding=finding))


def _held(tmp_path):
    s = store(tmp_path)
    consume(s)
    s.option_probe_transition(REF, "hold", at=AT)
    return s


def test_x3a_same_session_clear_persists_its_clear_kind(tmp_path):
    s = _held(tmp_path)
    v = s.option_probe_operator(by="operator", at=AT, clear_no_send=xproof(s))
    assert v["status"] == "cleared_no_send" and REF not in s.open_intents()
    (label,) = [x for (x,) in s._db.execute("SELECT label FROM option_probe_log WHERE label LIKE '%cleared_no_send%'")]
    assert "clear_kind=same_session_api_proven" in label


def test_x3a_manual_no_trade_clears_with_the_attestation_in_the_audit_row(tmp_path):
    s = _held(tmp_path)
    with pytest.raises(ValueError, match="same-NY-session only"):           # a later session: API proof is not enough
        lane = s.option_probe_state()
        reads = [hooks.clear_read(lane, at=t, account="U0000001", fresh_connection=True,
                                  complete=dict.fromkeys(hooks.CLEAR_READ_SOURCES, True), open_trades=[],
                                  completed_trades=[], fills=[], positions=[], underlying_unexplained=D(0))
                 for t in (LA, LB)]
        hooks.clear_no_send_proof(lane, reads, by="operator", at=LC, gateway="up", runner_lock_free=True,
                                  evicted_client_id=7)
    v = s.option_probe_operator(by="operator", at=AT, clear_no_send=mproof(s))
    assert v["status"] == "cleared_no_send" and REF not in s.open_intents() and op.stage_change_allowed(v)
    assert v["history"][-1]["clear_kind"] == "manual_attested" and v["history"][-1]["attest_owner"] == "owner"
    (label,) = [x for (x,) in s._db.execute("SELECT label FROM option_probe_log WHERE label LIKE '%cleared_no_send%'")]
    assert "clear_kind=manual_attested" in label and "attest_statement_date=2026-12-08" in label
    assert "attest_finding=no_trade" in label and hw(tmp_path)["option_probe_state"] == "cleared_no_send"


def test_x3a_manual_trade_finding_is_manual_reconcile_and_keeps_m9a(tmp_path):
    s = _held(tmp_path)
    v = s.option_probe_operator(by="operator", at=AT, clear_no_send=mproof(s, finding="trade"))
    assert v["status"] == "manual_reconcile" and v["status"] in op.LIVE
    assert REF in s.open_intents()                                           # M9a kept: stocks stay paused
    assert not op.stage_change_allowed(v)
    with pytest.raises(ValueError, match="live"):
        s.fence_operator(by="operator", at=AT, set_stage=1)
    (label,) = [x for (x,) in s._db.execute("SELECT label FROM option_probe_log WHERE label LIKE '%manual_reconcile%'")]
    assert "clear_kind=manual_attested" in label and "attest_finding=trade" in label
    r = reopen(tmp_path, s)
    assert r.option_probe_boot(at=AT)["status"] == "manual_reconcile" and REF in r.open_intents()
    with pytest.raises(ValueError):                                          # terminal for the tool: no clear again
        r.option_probe_operator(by="operator", at=AT, clear_no_send=xproof(r))


def test_c3_5_the_close_clear_checks_the_sidecar_close_inside_the_transaction(tmp_path, monkeypatch):
    s = store(tmp_path)
    opened(s)
    intent(s)
    s.option_probe_transition(REF, "hold", at=AT)
    proof = ccproof(s)
    good = hw(tmp_path)
    with pytest.raises(SendRefused):                                         # first line: the lane gate
        _tamper(tmp_path, option_close=dict(good["option_close"], perm_id=9100))
        s.option_probe_close_clear(CLOSE, at=AT, proof=proof)
    monkeypatch.setattr(s, "_lane_gate", lambda db: None)                     # second line: the clear's own check
    for close in (dict(good["option_close"], perm_id=9100), dict(good["option_close"], status="working"),
                  dict(good["option_close"], ref=CLOSE2), None, {"ref": CLOSE}):
        _tamper(tmp_path, option_close=close)
        with pytest.raises(ValueError, match="high-water close"):
            s.option_probe_close_clear(CLOSE, at=AT, proof=proof)
    for text in ("{not json", None):
        p = tmp_path / "orders.sqlite3.hw"
        p.write_text(text) if text else p.unlink()
        with pytest.raises(ValueError, match="high-water mirror"):
            s.option_probe_close_clear(CLOSE, at=AT, proof=proof)
    (tmp_path / "orders.sqlite3.hw").write_text(json.dumps(good))
    assert s.option_probe_state()["close"]["status"] == "pending_send"
    assert s.option_probe_close_clear(CLOSE, at=AT, proof=proof)["close"]["status"] == "cleared"


def test_store_close_statuses_match_the_hooks_contract():
    from stock_agent.ibkr import orders_store
    assert set(orders_store.CLOSE_STATUSES) == hooks.CLOSE_STATUSES
    assert set(orders_store.CLOSE_DONE) == {"terminal", "terminal_unfilled", "cleared"}


def test_c3_1_a_new_session_may_send_after_terminal_unfilled(tmp_path):
    s = store(tmp_path)
    opened(s)
    intent(s)
    s.option_probe_close_bind(CLOSE, perm_id=9100, at=AT)
    s.option_probe_close_terminal(CLOSE, at=AT, filled=False, evidence=cev(s))
    nxt = AT + timedelta(days=1)
    v = intent(s, CLOSE2, session="2026-12-09", at=nxt)
    assert v["close"]["ref"] == CLOSE2 and v["close"]["tries"] == 1 and v["close"]["status"] == "pending_send"


@pytest.mark.parametrize("status,perm", [("terminal_unfilled", None), ("terminal", None), ("pending_send", 9100), ("cleared", 9100)])
def test_r4_a_close_record_status_and_perm_id_agree(status, perm):
    from stock_agent.ibkr.orders_store import load_close
    with pytest.raises(ValueError, match="malformed"):
        load_close(json.dumps(rec(status=status, perm_id=perm)))
    ok = 9100 if perm is None else None
    assert load_close(json.dumps(rec(status=status, perm_id=ok)))["status"] == status


def test_the_store_view_feeds_the_ladder_bind_window(tmp_path):
    """ecf1586: the ladder takes the store's close_placed_at; <= 45 s = wait, past it = critical hold."""
    s = store(tmp_path)
    opened(s)
    intent(s)
    s.option_probe_close_bind(CLOSE, at=AT)
    v = s.option_probe_state()

    def step(now):
        return hooks.close_ladder_step(v, v["close"], [], list(PAIR), account="U0000001", session=SESSION,
                                       in_account=lambda o: True, terminal=lambda t: False, want_close=True,
                                       want_reprice=True, journal_holds_pair=True, placed_at=v["close_placed_at"],
                                       now=now)
    w = step((AT + timedelta(seconds=hooks.CLOSE_BIND_WAIT_S)).isoformat())
    assert w.action == "wait" and not w.critical
    late = step((AT + timedelta(seconds=hooks.CLOSE_BIND_WAIT_S + 1)).isoformat())
    assert late.action == "hold" and late.critical
