"""The live Stage 2 PDT gate wired into check_and_reserve and the send-time snapshot
(lead PDT rulings P1-P5, D, E; state ledger L2/L4; Risk U3). Synthetic only."""

from __future__ import annotations

import dataclasses as dc
import inspect
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace as N

import pytest

from stock_agent.ibkr import pdt_gate, pdt_waiver
from stock_agent.ibkr import stage2_risk as r
from stock_agent.ibkr.entry_fence import FenceRefused
from stock_agent.ibkr.orders_store import SqliteOrderStore
from tests import test_ibkr_stage2_risk as t2
from tests.test_ibkr_equity import _gateway_marker, run  # noqa: F401 - autouse fixture (the health marker)

DAY2 = t2.DAY2                     # 2026-12-30; the first entry is settled on DAY1


@pytest.fixture
def store(tmp_path):
    s = SqliteOrderStore(tmp_path / "orders.sqlite3")
    t2.baseline(s)
    t2.reserve(s, t2.order("first", 400))
    t2.settle_first(s)
    t2.baseline(s, DAY2)
    yield s
    s.close()


def _live(o, pdt):
    return dc.replace(t2.snap(at=o.at - timedelta(seconds=10)), live=True, wallet_usd=Decimal(10000),
                      cash_usd=Decimal(10000), holds=Decimal(0), pdt=pdt)


def _try(store, ref, pdt, *, day=DAY2, live=True, at=None):
    o = t2.order(ref, 300, day=day, at=at)
    try:
        t2.reserve(store, o, _live(o, pdt) if live else None)
        return "reserved"
    except FenceRefused as e:
        return str(e)


def test_the_settings_carry_the_three_keys_and_from_config_reads_them():
    from stock_agent.config import Settings

    fields = Settings.model_fields
    for k in pdt_waiver.KEYS:
        assert k in fields and fields[k].default == ""
    cfg = N(**{k: f"v-{i}" for i, k in enumerate(pdt_waiver.KEYS)})
    assert pdt_waiver.from_config(cfg) == {k: f"v-{i}" for i, k in enumerate(pdt_waiver.KEYS)}
    assert pdt_waiver.from_config(None) == dict.fromkeys(pdt_waiver.KEYS)


def test_live_admits_with_passing_inputs_and_paper_is_unchanged(store):
    assert _try(store, "a", t2.pdt_ok(DAY2)) == "reserved"
    assert _try(store, "b", None, live=False) == "reserved"           # paper: no PDT gate at all


@pytest.mark.parametrize("pdt", [None, pdt_gate.PdtInputs(None, 0, t2.pdt_ok(DAY2).waiver),
                                 pdt_gate.PdtInputs(0, None, t2.pdt_ok(DAY2).waiver)])
def test_unknown_inputs_refuse(store, pdt):
    """Lead E / P4: a day-trade count or an exposure that is unknown refuses."""
    assert _try(store, "a", pdt) in ("PDT evidence is unknown for this send",
                                     "the day-trade count or today's open round-trip exposure is unknown")


@pytest.mark.parametrize("trades,exposure,ok", [(0, 0, True), (1, 0, True), (0, 1, True), (2, 0, False),
                                                (1, 1, False), (0, 2, False)])
def test_the_threshold_is_completed_plus_open_exposure_below_two(store, trades, exposure, ok):
    got = _try(store, "a", t2.pdt_ok(DAY2, trades, exposure))
    assert (got == "reserved") is ok, got


def test_one_stage2_reservation_per_new_york_session(store):
    """Lead D: a second Stage 2 entry the same session is refused, whatever the first's outcome."""
    assert _try(store, "a", t2.pdt_ok(DAY2)) == "reserved"
    assert store.s2_release("a", {"status": "Cancelled", "filled_qty": Decimal(0), "filled_all_in": Decimal(0),
                                  "executions_reconciled": True, "perm": 2}, at=t2._t(DAY2, 10, 5))
    assert _try(store, "b", t2.pdt_ok(DAY2), at=t2._t(DAY2, 10, 6)) == \
        "one Stage 2 entry per New York session: this session's is already used"


def test_night_one_of_a_fresh_epoch_admits_only_with_a_valid_waiver(store):
    """State ledger L4: a fresh epoch has no stamps, so the first sessions pass only by the waiver."""
    assert store.exec_coverage(t2.DAY1) == []
    assert _try(store, "a", pdt_gate.PdtInputs(0, 0, None, "IBKR_PDT_WAIVER_ANSWER is absent or blank")) \
        .startswith("PDT: 4 earlier session(s) in the window have no execution coverage")
    assert _try(store, "b", t2.pdt_ok(DAY2)) == "reserved"


def test_a_waiver_reconfirmed_before_a_prior_close_leaves_that_session_uncovered(store):
    early = dc.replace(t2.pdt_ok(DAY2), waiver=pdt_waiver.Waiver(t2._t(t2.DAY1, 8), t2._t(t2.DAY1, 15, 59),
                                                                 "ab" * 32))
    assert _try(store, "a", early).startswith("PDT: 1 earlier session(s)")
    store.stamp_exec_coverage(t2.DAY1, at=t2._t(t2.DAY1, 16, 5), after_close=True, working=0, exposure=0,
                              send_seq=store.send_high_water())
    assert _try(store, "a", early) == "reserved"


@pytest.mark.parametrize("damage", ["drop_coverage", "malformed_at", "drop_s2_res"])
def test_any_read_or_parse_error_in_the_gate_refuses(store, damage):
    """State ledger L2: an unreadable table or a malformed row refuses, never admits."""
    early = dc.replace(t2.pdt_ok(DAY2), waiver=None)
    if damage == "malformed_at":
        store._db.execute("INSERT INTO exec_coverage (session, at, after_close, working, exposure, last_send_seq)"
                          " VALUES (?, 'not-a-time', 1, 0, 0, 0)", (t2.DAY1.isoformat(),))
    db = store._db
    if damage == "drop_coverage":
        db.execute("DROP TABLE exec_coverage")
    got = pdt_gate.check(db if damage != "drop_s2_res" else _NoS2Res(db), DAY2, early)
    assert got is not None and ("unknown" in got or "unreadable" in got), got


class _NoS2Res:
    def __init__(self, db):
        self.db = db

    def execute(self, sql, *a):
        if "s2_res" in sql:
            raise OSError("synthetic read failure")
        return self.db.execute(sql, *a)


def test_worst_case_with_one_admission_per_session_and_the_probe_is_three():
    """Lead D: the enumeration lives with the gate (tests/test_ibkr_pdt_gate.py)."""
    from tests import test_ibkr_pdt_gate as g
    g.test_worst_case_bound_no_five_session_window_holds_four_day_trades()


# ------------------------------------------------------------------ the send-time snapshot inputs


def _client(acts, *, persistent=True, account="U0000001", config=None, gaps=()):
    fills = N(persistent=persistent, activities=lambda: list(acts),
              pdt_evidence_gaps=lambda account, since: list(gaps))
    return N(fills=fills, account=account, config=config)


def _act(at, side, order, account="U0000001", sym="AAA"):
    return {"asset_class": "us_equity", "side": side, "symbol": sym, "order_id": order,
            "transaction_time": at.isoformat(), "account": account}


def test_snapshot_inputs_come_from_a_durable_journal_and_this_cut():
    at = t2._t(DAY2, 11)
    acts = [_act(t2._t(DAY2, 10), "buy", "1"), _act(t2._t(DAY2, 10, 30), "sell", "2"),
            _act(t2._t(DAY2, 10, 40), "buy", "3", sym="BBB")]
    got = r._pdt_inputs(_client(acts), at, [("w", "CCC", Decimal(1))], [("i", "?i", Decimal(1))], [])
    assert (got.day_trades, got.exposure) == (1, 3)          # AAA paired; BBB, CCC, the intent open
    assert got.waiver is None and "absent" in got.waiver_why
    assert r._pdt_inputs(_client(acts, persistent=False), at, [], [], []).day_trades is None     # lead E


@pytest.mark.parametrize("account", [None, "", "U0000002"])
def test_a_journalled_fill_without_this_account_in_the_window_is_not_evidence(account):
    """Risk U3: not pinned = unknown = refuse."""
    at = t2._t(DAY2, 11)
    got = r._pdt_inputs(_client([_act(t2._t(DAY2, 10), "buy", "1", account=account)]), at, [], [], [])
    assert (got.day_trades, got.exposure) == (None, None)


def test_the_gate_runs_only_on_live_snapshots_and_after_the_loss_latch():
    src = inspect.getsource(r.check_and_reserve)
    latch, gate = src.index("_latch_reason(db, snap.ny_day)"), src.index("pdt_gate.check(db, snap.ny_day, snap.pdt)")
    assert latch < gate and "if snap.live:" in src[latch:gate]


def test_p3_stage2_cannot_be_reached_without_the_epoch_flat_start_proof():
    """Lead P3: the launch day relies on the epoch's flat/empty start proof. Every order write
    passes client._socket_gate, which requires this process's own RUNNING interlock record
    (_release_held, client.py); RUNNING is written only by _admit after _admission_check, whose
    bootstrap_inventory must be ok (zero positions, open orders and executions today)."""
    from stock_agent.ibkr.client import IbkrClient

    gate = inspect.getsource(IbkrClient._socket_gate)
    assert "self._release_held()" in gate
    held = inspect.getsource(IbkrClient._release_held)
    assert "wil.own_running(path, self._interlock_nonce)" in held
    check = inspect.getsource(IbkrClient._admission_check)
    assert "await self.bootstrap_inventory()" in check and 'if not inv.get("ok")' in check
    admit = inspect.getsource(IbkrClient._admit)
    assert admit.index("self._admission_check(rec)") < admit.index("wil.RUNNING, expect=cur[\"state\"]")


def test_p3_a_stage2_bracket_without_this_process_running_record_is_never_sent(tmp_path, monkeypatch):
    from stock_agent.broker import BrokerError
    from tests.test_ibkr_stage2_bracket import _s2_client, _send

    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await c.get_account()
        c._interlock_armed = False                    # no RUNNING record of this process
        with pytest.raises(BrokerError, match="write interlock held"):
            await _send(c, ref="sa-p3")
        assert ib.placed == [] and c.orders.s2_reservations() == []
        await c.aclose()
    run(go())


def _raw(account):
    return N(execution=N(acctNumber=account))


@pytest.mark.parametrize("case", ["no_strict_read", "raw_other_account", "raw_blank_account", "journal_gap",
                                  "no_scan"])
def test_v1_v2_an_unpinned_execution_makes_both_counts_unknown(case):
    """Risk V1 (the unfiltered effective journal) and V2 (the RAW strict read's scope)."""
    at = t2._t(DAY2, 11)
    c = _client([], gaps=[("2026-12-29T15:00:00+00:00", "an execution without its order identity (permId 0)")]
                if case == "journal_gap" else ())
    if case == "no_scan":
        del c.fills.pdt_evidence_gaps
    raw = {"no_strict_read": None, "raw_other_account": [_raw("U0000001"), _raw("U0000002")],
           "raw_blank_account": [_raw("")]}.get(case, [_raw("U0000001")])
    got = r._pdt_inputs(c, at, [], [], raw)
    assert (got.day_trades, got.exposure) == (None, None)
    assert r._pdt_inputs(_client([]), at, [], [], [_raw("U0000001")]).day_trades == 0     # the control


def test_v1_the_unfiltered_scan_sees_permid_zero_and_recovers_on_enrichment_or_correction(tmp_path):
    from stock_agent.ibkr.fills import FillJournal

    j = FillJournal(tmp_path / "fills.sqlite3")
    j.our_client_id = 7
    con = N(secType="STK", symbol="AAA", conId=5, currency="USD")
    t = t2._t(DAY2, 10)

    def ex(eid, perm, acct="U0000001", at=t):
        return N(execId=eid, side="BOT", shares=1, price=10.0, permId=perm, orderId=3, clientId=7,
                 orderRef="sa-v1", cumQty=1, time=at, liquidation=0, acctNumber=acct)
    since = t2._t(DAY2, 0)
    j.record_execution(con, ex("00a1.01", 0))
    assert j.activities() == []                                       # activities() still hides it
    assert [w for _, w in j.pdt_evidence_gaps("U0000001", since=since)] == [
        "an execution without its order identity (permId 0)"]
    assert j.pdt_evidence_gaps("U0000001", since=t2._t(DAY2, 10, 1)) == []         # before the scan window
    j.record_execution(con, ex("00a1.01", 41))                        # the same execution, enriched
    assert j.pdt_evidence_gaps("U0000001", since=since) == []
    j.record_execution(con, ex("00a2.01", 0))
    j.record_execution(con, ex("00a2.02", 42))                        # a correction with its identity
    assert j.pdt_evidence_gaps("U0000001", since=since) == []
    j.record_execution(con, ex("00a3.01", 43, acct=""))
    assert [w for _, w in j.pdt_evidence_gaps("U0000001", since=since)] == [
        "an execution without exactly the pinned account"]
    assert j.pdt_evidence_gaps("", since=since)                       # no pinned account at all



@pytest.mark.parametrize("raw_acct", [None, "U0000002", ""])
def test_v2_a_raw_execution_not_of_this_account_in_the_strict_read_refuses_at_the_gate(tmp_path, raw_acct):
    """Risk V2: the journal skips another account's execution silently; the live snapshot
    validates the RAW strict read, so the gate refuses even though the journal never stored it."""
    from stock_agent.ibkr import stage2_risk
    from stock_agent.ibkr.fills import FillJournal
    from stock_agent.ibkr.ib_types import CommissionReport, Execution, Fill
    from tests.test_ibkr_equity import connected, make, stock

    async def go():
        ib, c = make()
        c.fills = FillJournal(tmp_path / "fills.sqlite3")
        await connected(c)
        if raw_acct is not None:
            ib.executions.append(Fill(stock("ZZZX", 9911), Execution(
                execId="0000v2.01", acctNumber=raw_acct, side="BOT", shares=1, price=10.0, permId=77,
                clientId=0, orderId=0, cumQty=1, orderRef="", time=ib.now), CommissionReport(), ib.now))
        snap = await stage2_risk.snapshot(c)
        stored = [a for a in c.fills.activities() if a.get("symbol") == "ZZZX"]
        await c.aclose()
        return snap, stored
    import sqlite3
    c_db = sqlite3.connect(":memory:")
    c_db.execute("CREATE TABLE s2_res (ny_day TEXT)")
    snap, stored = run(go())
    assert snap.live
    if raw_acct == "U0000002":
        assert stored == []                                             # the journal never stored it
    if raw_acct == "":
        assert [a["account"] for a in stored] == [None]                 # stored unpinned (U3 / V1 see it too)
    if raw_acct is None:
        assert (snap.pdt.day_trades, snap.pdt.exposure) == (0, 0)       # the control
    else:
        assert (snap.pdt.day_trades, snap.pdt.exposure) == (None, None)
        assert pdt_gate.check(c_db, snap.at.date(), snap.pdt) == (
            "the day-trade count or today's open round-trip exposure is unknown")
