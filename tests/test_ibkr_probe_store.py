"""P1-P3 (lead, 3 Dec 2026): the stage 1 probe ticket and its one atomic consume in the
order store. Ticket without an order ref, with conId, primary exchange and a UTC
not_after; ordinary stage 1 openings disabled; one BEGIN IMMEDIATE binds the ticket to
the one actual send ref with the F6 debit, the id-map row and the entry intent.

Synthetic data only: account U0000001, round prices, 0000-padded ids.
"""

from __future__ import annotations

import json
import threading
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from stock_agent.ibkr import entry_fence
from stock_agent.ibkr.entry_fence import PROBE_LANE, FenceOrder, FenceRefused
from stock_agent.ibkr.orders_store import SendRefused, SqliteOrderStore
from stock_agent.ibkr.ports import MemoryOrderStore

D = Decimal
UTC = timezone.utc
DAY = date(2026, 12, 3)                                    # Thursday, full session 14:30-21:00 UTC
OPEN, CLOSE = entry_fence.session_hours(DAY)
AT = datetime(2026, 12, 3, 15, tzinfo=UTC)
NOT_AFTER = "2026-12-03T20:00:00+00:00"
REF = "sa-probe-0000000000a1"
REF2 = "sa-probe-0000000000b2"
ACCOUNT = "U0000001"
CON = 1340


@pytest.fixture(autouse=True)
def _production(monkeypatch):
    """Undo the suite's stage-3 test default: a fresh DB is durable stage 1, cap 2."""
    monkeypatch.setattr(entry_fence, "STAGE_CAP", getattr(entry_fence.fresh_state, "production_cap", 2))
    monkeypatch.setattr(entry_fence, "fresh_state", getattr(entry_fence.fresh_state, "production",
                                                            entry_fence.fresh_state))


def _ticket(**kw):
    t = dict(account=ACCOUNT, symbol="SPYX", con_id=str(CON), primary_exchange="ARCA", side="BUY", qty="1",
             order_type="LMT", limit="30", max_cost="37.50", tif="DAY", outside_rth="false",
             session=DAY.isoformat(), not_after=NOT_AFTER)
    t.update(kw)
    return t


def _order(ref=REF, *, probe=True, at=AT, **kw):
    base = dict(ref=ref, stage=1, buy=True, sec_type="STK", currency="USD", qty=D(1), cost=D("31.00"), ny_day=DAY,
                account=ACCOUNT, symbol="SPYX", order_type="LMT", limit=D(30), at=at, con_id=CON,
                primary_exchange="ARCA", tif="DAY", outside_rth=False, probe=probe)
    base.update(kw)
    return FenceOrder(**base)


def _sqlite(tmp_path, name="orders.sqlite3"):
    s = SqliteOrderStore(tmp_path / name)
    s.fence_operator(by="operator", at=AT, approve_probe=_ticket())
    return s


def _memory():
    s = MemoryOrderStore()
    s.fence_operator(by="operator", at=AT, approve_probe=_ticket())
    return s


def _consume(s, order=None, **kw):
    kw.setdefault("lane", PROBE_LANE)
    return s.consume_probe(order or _order(), client_id=7, submitted_at=AT, qty=1.0, at=AT, **kw)


STORES = [pytest.param(_sqlite, id="sqlite"), pytest.param(lambda tmp: _memory(), id="memory")]


# ------------------------------------------------------------------ ticket schema
def test_ticket_schema_has_no_ref_and_pins_exchange_and_not_after():
    assert "ref" not in entry_fence._TICKET_KEYS and "expires" not in entry_fence._TICKET_KEYS
    st = entry_fence.operator_action(entry_fence.fresh_state(), approve_probe=_ticket())
    assert st["ticket"]["primary_exchange"] == "ARCA" and st["ticket"]["not_after"] == NOT_AFTER
    assert entry_fence.load(entry_fence.dump(st)) == st


@pytest.mark.parametrize("bad", [
    dict(ref="sa-probe-0000000000a1"), dict(expires=NOT_AFTER), dict(primary_exchange="LSE"),
    dict(primary_exchange=""), dict(not_after="2026-12-03T20:00:00"),                 # no time zone
    dict(not_after="2026-12-03T15:00:00-05:00"),                                       # not UTC
    dict(not_after=(OPEN + timedelta(minutes=5)).isoformat()),                         # == open + 5: not after it
    dict(not_after=(CLOSE - timedelta(minutes=4)).isoformat()),                        # past close - 5
    dict(not_after="2026-12-04T15:00:00+00:00"),                                       # another day
    dict(max_cost="37.51"), dict(qty="2"), dict(side="SELL"), dict(order_type="MKT"), dict(con_id="0"),
    dict(tif="GTC"), dict(outside_rth="true"), dict(session="2026-12-05")])
def test_an_invalid_ticket_cannot_be_stored(bad):
    with pytest.raises(ValueError):
        entry_fence.operator_action(entry_fence.fresh_state(), approve_probe=_ticket(**bad))


def test_not_after_at_close_minus_5_is_the_latest_accepted():
    t = _ticket(not_after=(CLOSE - timedelta(minutes=5)).astimezone(UTC).isoformat())
    assert entry_fence.operator_action(entry_fence.fresh_state(), approve_probe=t)["ticket"]


# ------------------------------------------------------------------ fence: stage 1 ordinary openings off
@pytest.mark.parametrize("mk", STORES)
def test_stage_1_ordinary_opening_with_identical_fields_is_refused(tmp_path, mk):
    s = mk(tmp_path)
    with pytest.raises(FenceRefused, match="ordinary openings are disabled"):
        s.fence_debit(_order(probe=False), at=AT)
    with pytest.raises(FenceRefused, match="only through consume_probe"):
        s.fence_debit(_order(), at=AT)                            # a probe order on the ordinary path
    assert s.fence_state()["ticket"] is not None and not s.fence_state()["probe_used"]


def test_probe_flag_is_refused_at_stage_2():
    st = entry_fence.operator_action(entry_fence.fresh_state(), set_stage=2)
    with pytest.raises(FenceRefused, match="only at stage 1"):
        entry_fence.apply(st, _order(stage=2))


# ------------------------------------------------------------------ consume_probe
@pytest.mark.parametrize("mk", STORES)
def test_consume_binds_the_ticket_to_the_one_send_ref_with_debit_and_intent(tmp_path, mk):
    s = mk(tmp_path)
    out = _consume(s)
    assert out["ref"] == REF and out["ticket"]["consumed_ref"] == REF and out["ticket"]["consumed_at"] == AT.isoformat()
    assert out["ticket"]["con_id"] == str(CON) and out["seq"] >= 1
    st = s.fence_state()
    assert st["ticket"] is None and st["probe_used"] is True and st["probe"]["ref"] == REF and s.probe_record() == st["probe"]
    assert st["cum_usd"] == D("31.00") and st["day"] == DAY.isoformat()
    assert s.lookup(REF) is not None and REF in s.open_intents()


def test_sqlite_consume_writes_log_rows_and_sidecar_in_one_transaction(tmp_path):
    s = _sqlite(tmp_path)
    out = _consume(s)
    db = s._db
    assert db.execute("SELECT client_order_id, stage, cost FROM entry_fence_log WHERE client_order_id=?",
                      (REF,)).fetchall() == [(REF, 1, "31.00")]
    kinds = [r[0] for r in db.execute("SELECT kind FROM send_log WHERE client_order_id=? ORDER BY seq", (REF,))]
    assert kinds == ["fence", "send"]
    hw = json.loads(s._hw.read_text())
    assert hw["seq"] == out["seq"] and hw["probe_used"] is True and s.fence_rollback() is None
    reopened = SqliteOrderStore(tmp_path / "orders.sqlite3")                    # restart: durable
    assert reopened.probe_record()["ref"] == REF and reopened.fence_rollback() is None


@pytest.mark.parametrize("mk", STORES)
def test_second_consume_is_refused_whatever_the_ref(tmp_path, mk):
    s = mk(tmp_path)
    _consume(s)
    with pytest.raises((FenceRefused, SendRefused)):
        _consume(s)                                               # same ref
    s.fence_operator(by="operator", at=AT, approve_probe=_ticket())          # even a re-approved ticket
    with pytest.raises(FenceRefused, match="already sent"):
        _consume(s, _order(REF2))
    assert s.lookup(REF2) is None and REF2 not in s.open_intents()


def test_second_sender_on_another_handle_is_refused(tmp_path):
    a = _sqlite(tmp_path)
    b = SqliteOrderStore(tmp_path / "orders.sqlite3")
    errs: list[BaseException] = []
    oks: list[dict] = []

    def go(store, ref):
        try:
            oks.append(_consume(store, _order(ref)))
        except (FenceRefused, SendRefused) as e:
            errs.append(e)

    ts = [threading.Thread(target=go, args=(a, REF)), threading.Thread(target=go, args=(b, REF2))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(oks) == 1 and len(errs) == 1
    assert a.probe_record()["ref"] == oks[0]["ref"]
    assert sorted(r for r in (REF, REF2) if a.lookup(r) is not None) == [oks[0]["ref"]]


@pytest.mark.parametrize("mk", STORES)
@pytest.mark.parametrize("change,why", [
    (dict(at=datetime(2026, 12, 3, 20, 0, tzinfo=UTC)), "not_after"),              # at == not_after
    (dict(at=datetime(2026, 12, 3, 20, 30, tzinfo=UTC)), "not_after"),             # past not_after
    (dict(at=OPEN + timedelta(minutes=4)), "session"),                             # before open + 5
    (dict(primary_exchange="NASDAQ"), "primary exchange"), (dict(con_id=999), "conId"),
    (dict(account="U0000002"), "account"), (dict(symbol="OTHER"), "symbol"), (dict(limit=D(31)), "limit"),
    (dict(cost=D("37.51")), "all-in"), (dict(tif="GTC"), "tif"), (dict(outside_rth=True), "outsideRth"),
    (dict(qty=D(2)), "quantity")])
def test_mismatch_or_expiry_refuses_and_leaves_the_ticket_unconsumed(tmp_path, mk, change, why):
    s = mk(tmp_path)
    with pytest.raises(FenceRefused, match=why):
        _consume(s, _order(**change))
    st = s.fence_state()
    assert st["ticket"] is not None and st["probe_used"] is False and st["probe"] is None and s.probe_record() is None
    assert st["cum_usd"] == 0 and s.lookup(REF) is None and REF not in s.open_intents()
    assert _consume(s)["ref"] == REF                              # the ticket is still good


@pytest.mark.parametrize("mk", STORES)
@pytest.mark.parametrize("kw,order", [
    (dict(lane="ordinary"), None), (dict(), "not_probe"), (dict(), "bad_ref"), (dict(), "bad_ref2")])
def test_consume_requires_the_probe_lane_flag_and_ref_shape(tmp_path, mk, kw, order):
    s = mk(tmp_path)
    o = {None: _order(), "not_probe": _order(probe=False), "bad_ref": _order("sa-0000000000a1"),
         "bad_ref2": _order("sa-probe-XYZ")}[order]
    with pytest.raises(FenceRefused):
        _consume(s, o, **kw)
    assert s.fence_state()["ticket"] is not None and s.lookup(o.ref) is None


@pytest.mark.parametrize("kind", ["sqlite", "memory"])
def test_no_ticket_refuses(tmp_path, kind):
    s = SqliteOrderStore(tmp_path / "x.sqlite3") if kind == "sqlite" else MemoryOrderStore()
    with pytest.raises(FenceRefused, match="needs an operator-approved probe ticket"):
        _consume(s)
    assert s.lookup(REF) is None


def test_a_ref_already_in_the_id_map_is_refused_and_ticket_kept(tmp_path):
    s = _sqlite(tmp_path)
    s.record_send(REF, client_id=7, submitted_at=AT, qty=1.0)
    with pytest.raises(SendRefused, match="never sent twice"):
        _consume(s)
    assert s.fence_state()["ticket"] is not None and not s.fence_state()["probe_used"]


def test_rolled_back_db_refuses_through_the_send_gate(tmp_path):
    s = _sqlite(tmp_path)
    s._hw.write_text("{not json")
    with pytest.raises(SendRefused, match="unreadable"):
        _consume(s)
    assert s._db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_a_failure_after_the_debit_rolls_the_db_back_and_fails_closed(tmp_path, monkeypatch):
    """N6: the fence sidecar entry is already fsynced, so a failure before COMMIT leaves
    the sidecar ahead: the DB holds nothing, and the store reads rolled back (no sends)."""
    s = _sqlite(tmp_path)
    real = s._log_send

    def boom(db, kind, ref, **kw):
        if kind == "send":
            raise OSError("disk full")
        return real(db, kind, ref, **kw)

    monkeypatch.setattr(s, "_log_send", boom)
    with pytest.raises(OSError):
        _consume(s)
    monkeypatch.setattr(s, "_log_send", real)
    raw = s._fence_row(s._db)                                     # the DB row itself is unchanged
    assert raw["ticket"] is not None and not raw["probe_used"] and raw["probe"] is None
    assert s.lookup(REF) is None and REF not in s.open_intents()
    assert s.fence_rollback() is not None and s.fence_state()["ticket"] is None     # fail closed
    with pytest.raises(SendRefused):
        _consume(s, _order(REF2))


def test_old_state_without_consumed_record_still_loads():
    st = entry_fence.fresh_state()
    text = json.dumps({k: (str(v) if isinstance(v, Decimal) else v) for k, v in st.items() if k != "probe"})
    assert entry_fence.load(text)["probe"] is None


@pytest.mark.parametrize("mk", STORES)
def test_the_probe_record_is_exactly_the_pinned_fields_plus_ref_and_utc_time(tmp_path, mk):
    s = mk(tmp_path)
    assert s.probe_record() is None and s.fence_state()["probe"] is None
    sgt = timezone(timedelta(hours=8))
    out = s.consume_probe(_order(), lane=PROBE_LANE, client_id=7, submitted_at=AT, qty=1.0, at=AT.astimezone(sgt))
    want = dict(ref=REF, at="2026-12-03T15:00:00+00:00", account=ACCOUNT, symbol="SPYX", con_id=str(CON),
                primary_exchange="ARCA", session=DAY.isoformat(), limit="30", max_cost="37.50")
    assert s.probe_record() == want == out["probe"]
    assert tuple(want) == entry_fence.PROBE_RECORD_KEYS
    st = s.fence_state()
    assert st["ticket"] is None and st["probe_used"] is True
    s.fence_operator(by="operator", at=AT, set_stage=2)       # a stage change keeps the audit record
    s.fence_operator(by="operator", at=AT, set_stage=1)
    assert s.probe_record() == want and s.fence_state()["probe_used"] is True


@pytest.mark.parametrize("bad", [dict(ref="sa-probe-1"), dict(at="2026-12-03T23:00:00+08:00"), dict(at=""),
                                 dict(extra="x"), dict(limit=30)])
def test_a_malformed_probe_record_makes_the_state_unreadable(bad):
    good = entry_fence.probe_record(_ticket(), REF, AT)
    st = dict(entry_fence.fresh_state(), probe_used=True, probe=dict(good, **bad))
    with pytest.raises(ValueError):
        entry_fence.load(entry_fence.dump(st))
    assert entry_fence.load(entry_fence.dump(dict(st, probe=good)))["probe"] == good
    with pytest.raises(ValueError):                            # a record needs a used probe
        entry_fence.load(entry_fence.dump(dict(st, probe=good, probe_used=False)))
