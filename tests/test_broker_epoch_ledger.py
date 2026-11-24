"""IBKR slice D: broker epoch stamp, account binding, fill corrections, watch-only foreign
positions/orders on a live book, MarginCapacity pass-through, rollback lookback.

All data are hand-written synthetic shapes (round numbers, made-up ids); no vendor data."""
from __future__ import annotations

import json
from decimal import Decimal
from datetime import datetime, timedelta, timezone

import pytest

from stock_agent import broker_epoch
from stock_agent.ledger import DiffKind
from stock_agent.reconcile import ReconcileError
from stock_agent.state_boot import build_ledger, prepare_ledger
from tests.ledger_helpers import Clock, StubBroker, make_ledger, run

T0 = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("BROKER", "STATE_DB_PATH", "JOURNAL_DIR", "LEDGER_FOREIGN_WATCH_ONLY"):
        monkeypatch.delenv(k, raising=False)


def boot(tmp_path, broker=None):
    return prepare_ledger(build_ledger(tmp_path, broker=broker, clock=Clock(T0)), tmp_path)


class AccountBroker(StubBroker):
    """StubBroker that reports an account fingerprint and live/paper, and honours ``after``."""

    def __init__(self, fp: str | None = "aaaaaaaaaaaa", is_paper: bool = False):
        super().__init__(cash=10000.0)
        self.account_fingerprint = fp
        self.is_paper = is_paper

    async def get_activities(self, activity_types=None, *, after=None, page_size=100, max_pages=20):
        self._check("get_activities")
        acts = list(reversed(self.activities))
        if after is not None:
            acts = [a for a in acts if (a.get("transaction_time") or a.get("date") or "") >= after.isoformat()[:10]]
        return acts


def live_ledger(tmp_path, broker, alerts=None, clock=None):
    led = make_ledger(tmp_path, broker=broker, alerts=alerts, clock=clock)
    broker_epoch.stamp_new(led.store, "ibkr", T0, previous={"broker": "alpaca", "until": T0.isoformat()})
    return led


# ------------------------------------------------------------------ boot stamp / guard
def test_alpaca_default_boot_writes_no_stamp(tmp_path):
    b = boot(tmp_path)
    assert b.health.trading_block is None
    assert b.ledger.store.get_meta(broker_epoch.META_KEY) is None
    assert broker_epoch.read(b.ledger.store).implicit


def test_ibkr_fresh_book_is_stamped_and_wrong_broker_blocks_for_session_only(tmp_path, monkeypatch):
    monkeypatch.setenv("BROKER", "ibkr")
    b = boot(tmp_path)
    assert b.health.trading_block is None
    ep = broker_epoch.read(b.ledger.store)
    assert ep.broker == "ibkr" and ep.epoch_id and not ep.implicit
    b.ledger.store.close()
    monkeypatch.setenv("BROKER", "alpaca")
    b2 = boot(tmp_path)
    assert "ibkr epoch" in (b2.health.trading_block or "")
    assert b2.ledger.store.get_meta("trading_block") is None       # not persisted
    b2.ledger.store.close()
    monkeypatch.setenv("BROKER", "ibkr")
    assert boot(tmp_path).health.trading_block is None              # fixed setting clears it


def test_ibkr_on_alpaca_history_is_refused(tmp_path, monkeypatch):
    sb = StubBroker()
    sb.pos("AAA", 10, 100)
    sb.fill("AAA", "buy", 10, 100)
    led = make_ledger(tmp_path, broker=sb)
    run(led.refresh("alpaca era"))
    led.store.close()
    monkeypatch.setenv("BROKER", "ibkr")
    b = boot(tmp_path)
    assert "cut-over" in (b.health.trading_block or "")
    assert broker_epoch.read(b.ledger.store).implicit               # nothing stamped onto Alpaca history


def test_legacy_v0_json_is_never_imported_into_an_ibkr_epoch(tmp_path, monkeypatch):
    (tmp_path / "positions.json").write_text(json.dumps({"AAA": {"qty": 10, "entry_price": 100}}))
    monkeypatch.setenv("BROKER", "ibkr")
    b = boot(tmp_path)
    assert b.migration is None and not b.health.migrated_v0
    assert b.health.trading_block is None


# ------------------------------------------------------------------ account binding
def test_first_account_binds_and_another_account_is_read_only(tmp_path):
    br = AccountBroker(fp="aaaaaaaaaaaa", is_paper=False)
    br.pos("AAA", 10, 100)
    led = live_ledger(tmp_path, br)
    run(led.refresh("first"))
    ep = broker_epoch.read(led.store)
    assert ep.account_fp == "aaaaaaaaaaaa" and ep.account_kind == "live"
    br.account_fingerprint = "bbbbbbbbbbbb"
    br.positions = {}
    with pytest.raises(ReconcileError):
        run(led.refresh("other account"))
    assert led.open_position_meta("AAA") is not None                # nothing closed against the wrong account
    assert "differs" in (led.store.trading_block() or "")


def test_fingerprint_never_stores_the_account_id():
    fp = broker_epoch.account_fingerprint("ZZ0000000")
    assert fp and len(fp) == 12 and "0000000" not in fp


def test_history_line_names_previous_broker(tmp_path):
    led = live_ledger(tmp_path, AccountBroker())
    assert broker_epoch.history_line(led.store) == "History before 2026-12-01 was on alpaca."


# ------------------------------------------------------------------ fill corrections
def _exec_fill(br, exec_id, qty, price, ts="2026-12-01T15:00:00Z"):
    a = br.act("FILL", "AAA", ts, side="buy", qty=str(qty), price=str(price), order_id="1001",
               client_order_id="sa-000000000000000000000001")
    a["id"] = exec_id
    a["correction_key"] = exec_id.rsplit(".", 1)[0]
    return a


def test_correction_replaces_the_fill_and_is_not_a_new_event(tmp_path):
    br = AccountBroker()
    br.pos("AAA", 10, 100)
    led = live_ledger(tmp_path, br)
    _exec_fill(br, "0000e0a1.00000001.01.01", 10, 100)
    run(led.refresh("first"))
    br.activities = []
    _exec_fill(br, "0000e0a1.00000001.01.02", 10, 99.5)
    run(led.refresh("corrected"))
    rows = led.store.query("SELECT activity_id, price FROM broker_activities WHERE activity_type='FILL'")
    assert [(r[0], r[1]) for r in rows] == [("0000e0a1.00000001.01.02", 99.5)]
    # a late re-delivery of the original does not come back
    br.activities = []
    _exec_fill(br, "0000e0a1.00000001.01.01", 10, 100)
    run(led.refresh("stale"))
    rows = led.store.query("SELECT activity_id FROM broker_activities WHERE activity_type='FILL'")
    assert [r[0] for r in rows] == ["0000e0a1.00000001.01.02"]


def test_alpaca_fills_without_correction_key_are_unchanged(tmp_path):
    sb = StubBroker()
    sb.pos("AAA", 20, 100)
    sb.fill("AAA", "buy", 10, 100)
    sb.fill("AAA", "buy", 10, 100)
    led = make_ledger(tmp_path, broker=sb)
    run(led.refresh("x"))
    assert len(led.store.query("SELECT 1 FROM broker_activities WHERE activity_type='FILL'")) == 2


# ------------------------------------------------------------------ watch-only (live)
def test_live_foreign_position_is_watch_only_counted_and_alerted_once(tmp_path):
    br = AccountBroker()
    br.pos("MMM", 5, 100)                       # opened by hand in TWS: no sa- order
    br.pos("BOT", 10, 50)
    a = br.fill("BOT", "buy", 10, 50)
    a["client_order_id"] = "sa-000000000000000000000002"
    alerts: list = []
    led = live_ledger(tmp_path, br, alerts=alerts)
    snap = run(led.refresh("first"))
    assert snap.holding("MMM").watch_only and not snap.holding("BOT").watch_only
    assert snap.watch_only_symbols == frozenset({"MMM"})
    assert "MMM" in snap.blocked_symbols
    assert snap.equity == 10000 + 500 + 500    # still counted in account money
    assert any(d.kind == DiffKind.IMPORTED and d.action == "watch-only: left alone" for d in snap.diffs)
    foreign = [x for x in alerts if "did not open" in x[2]]
    assert len(foreign) == 1 and "leaving it alone" in foreign[0][2]
    snap2 = run(led.refresh("again"))
    assert snap2.holding("MMM").watch_only
    assert len([x for x in alerts if "did not open" in x[2]]) == 1


def test_live_foreign_option_leg_is_watch_only(tmp_path):
    br = AccountBroker()
    br.pos("AAA261224P00095000", -1, 1.0)
    led = live_ledger(tmp_path, br)
    snap = run(led.refresh("first"))
    assert snap.legs[0].watch_only and "AAA261224P00095000" in snap.watch_only_symbols


def test_live_foreign_open_order_alerts_once(tmp_path):
    br = AccountBroker()
    br.orders = [{"id": "2001", "client_order_id": "", "symbol": "MMM", "side": "sell", "qty": "5", "type": "limit"},
                 {"id": "2002", "client_order_id": "sa-000000000000000000000003", "symbol": "BOT", "side": "sell",
                  "qty": "10", "type": "stop"}]
    alerts: list = []
    led = live_ledger(tmp_path, br, alerts=alerts)
    snap = run(led.refresh("first"))
    assert snap.foreign_order_ids == frozenset({"2001"})
    run(led.refresh("again"))
    assert len([x for x in alerts if "did not place" in x[2]]) == 1


def test_pending_own_intent_is_not_mistaken_for_foreign(tmp_path):
    br = AccountBroker()
    br.pos("BOT", 10, 50)
    led = live_ledger(tmp_path, br)
    with led.store.transaction() as c:
        c.execute("INSERT INTO order_intents(intent_id, client_order_id, dedupe_key, symbol, side, status,"
                  " created_at, updated_at, kind) VALUES ('i1','sa-000000000000000000000004','k1','BOT','buy',"
                  "'submitted', ?, ?, 'entry')", (T0.isoformat(), T0.isoformat()))
    snap = run(led.refresh("first"))
    assert not snap.holding("BOT").watch_only


def test_alpaca_book_never_marks_watch_only(tmp_path):
    sb = StubBroker()
    sb.pos("MMM", 5, 100)
    sb.orders = [{"id": "2001", "client_order_id": "", "symbol": "MMM", "side": "sell", "qty": "5"}]
    led = make_ledger(tmp_path, broker=sb)
    snap = run(led.refresh("x"))
    assert not snap.holding("MMM").watch_only
    assert snap.watch_only_symbols == frozenset() and snap.foreign_order_ids == frozenset()


# ------------------------------------------------------------------ I7 pass-through
def test_margin_capacity_passes_through_unchanged(tmp_path):
    sentinel = object()
    sb = StubBroker()
    sb.account_extra = {"margin_capacity": sentinel}
    led = make_ledger(tmp_path, broker=sb)
    assert run(led.refresh("x")).margin_capacity is sentinel
    sb.account_extra = {}
    assert run(led.refresh("y")).margin_capacity is None


def test_snapshot_with_margin_capacity_dates_from_the_completed_read(tmp_path):
    clock = Clock(T0)

    class Late(StubBroker):
        async def get_activities(self, *a, **k):
            clock.t = T0 + timedelta(seconds=3)       # the read completes 3 s after reconcile starts
            return []

    cap = object()
    sb = Late()
    sb.account_extra = {"margin_capacity": cap}
    led = make_ledger(tmp_path, broker=sb, clock=clock)
    snap = run(led.refresh("x"))
    assert snap.as_of == T0 + timedelta(seconds=3) and snap.margin_capacity is cap
    sb.account_extra = {}
    clock.t = T0
    assert run(led.refresh("alpaca")).as_of == T0                  # unchanged without a capacity


# ------------------------------------------------------------------ rollback window
def test_restore_after_seven_days_reads_fills_since_the_archive(tmp_path):
    clock = Clock(T0)
    sb = AccountBroker(fp=None)
    sb.pos("AAA", 10, 100)
    sb.fill("AAA", "buy", 10, 100, ts="2026-11-20T15:00:00Z")
    led = make_ledger(tmp_path, broker=sb, clock=clock)
    run(led.refresh("before archive"))
    # seven days on IBKR; meanwhile the resting Alpaca stop filled on day five
    clock.t = T0 + timedelta(days=7)
    sb.fill("AAA", "sell", 10, 95, ts="2026-12-06T15:00:00Z")
    del sb.positions["AAA"]
    snap = run(led.refresh("restored"))
    closed = [d for d in snap.diffs if d.kind == DiffKind.CLOSED and d.symbol == "AAA"]
    assert closed and closed[0].explanation != "no activity explains it"


# ------------------------------------------------------------------ boot seam (G review)
def test_prepare_ledger_uses_explicit_broker_name_not_os_environ(tmp_path):
    # BROKER=ibkr lives only in the loaded settings (.env), not os.environ
    b = prepare_ledger(build_ledger(tmp_path, clock=Clock(T0)), tmp_path, broker_name="ibkr")
    assert broker_epoch.read(b.ledger.store).broker == "ibkr" and b.epoch_block is None
    b.ledger.store.close()
    b2 = prepare_ledger(build_ledger(tmp_path, clock=Clock(T0)), tmp_path, broker_name="alpaca")
    assert b2.epoch_block and "ibkr epoch" in b2.epoch_block


class _B:
    def __init__(self, fp, paper=False, writable=True):
        self.account_fingerprint, self.is_paper, self.writable = fp, paper, writable


def test_preflight_binds_only_a_writable_verified_broker(tmp_path):
    led = live_ledger(tmp_path, None)
    pf = broker_epoch.broker_preflight(led.store, _B(None))
    assert not pf.ok and "not verified" in pf.reason
    pf = broker_epoch.broker_preflight(led.store, _B("aaaaaaaaaaaa", writable=False))
    assert not pf.ok and not pf.bound and broker_epoch.read(led.store).account_fp is None
    assert broker_epoch.broker_preflight(led.store, _B("aaaaaaaaaaaa")).ok
    assert broker_epoch.read(led.store).account_fp == "aaaaaaaaaaaa"
    pf = broker_epoch.broker_preflight(led.store, _B("bbbbbbbbbbbb"))
    assert not pf.ok and "differs" in pf.reason
    assert broker_epoch.broker_preflight(led.store, _B("aaaaaaaaaaaa", paper=True)).ok is False


def test_preflight_passes_implicit_alpaca_book(tmp_path):
    led = make_ledger(tmp_path)
    assert broker_epoch.broker_preflight(led.store, _B(None)).ok


def test_unbound_stamped_epoch_still_treats_foreign_as_watch_only(tmp_path):
    br = AccountBroker(fp="aaaaaaaaaaaa")
    br.writable = False                           # read-only: never binds
    br.pos("MMM", 5, 100)
    led = live_ledger(tmp_path, br)
    snap = run(led.refresh("read-only"))
    assert broker_epoch.read(led.store).account_fp is None
    assert snap.holding("MMM").watch_only


def test_ibkr_epoch_refuses_state_paths_outside_data_dir(tmp_path, monkeypatch):
    other = tmp_path / "elsewhere"
    monkeypatch.setenv("STATE_DB_PATH", str(other / "state.db"))
    d = tmp_path / "ibkr"
    b = prepare_ledger(build_ledger(d, clock=Clock(T0)), d, broker_name="ibkr")
    assert b.epoch_block and "STATE_DB_PATH" in b.epoch_block and b.health.trading_block
    assert not (other / "state.db").exists()                       # nothing created/stamped outside
    b.ledger.store.close()
    monkeypatch.delenv("STATE_DB_PATH")
    monkeypatch.setenv("JOURNAL_DIR", str(d / "journal"))         # inside DATA_DIR is fine
    b = prepare_ledger(build_ledger(d, clock=Clock(T0)), d, broker_name="ibkr")
    assert b.epoch_block is None


# ------------------------------------------------------------------ managed qty (lead ruling 3)
def _own(br, sym, side, qty, px, n, ts="2026-11-02T15:00:00Z"):
    a = br.fill(sym, side, qty, px, ts=ts)
    a["client_order_id"] = f"sa-{n:024d}"
    return a


def test_manual_add_to_bot_symbol_is_a_watch_only_excess(tmp_path):
    br = AccountBroker()
    br.pos("BOT", 10, 50)
    _own(br, "BOT", "buy", 10, 50, 11)
    led = live_ledger(tmp_path, br)
    h = run(led.refresh("first")).holding("BOT")
    assert h.managed_qty == 10 and h.manageable_qty == 10 and h.foreign_qty == 0
    br.fill("BOT", "buy", 5, 52, ts="2026-11-03T15:00:00Z")        # Josh adds 5 by hand
    br.pos("BOT", 15, 50.67)
    h = run(led.refresh("after add")).holding("BOT")
    assert not h.watch_only and h.qty == 15
    assert h.managed_qty == 10 and h.manageable_qty == 10 and h.foreign_qty == 5


def test_manual_sell_below_journal_is_an_operator_close_alerted_once(tmp_path):
    br = AccountBroker()
    br.pos("BOT", 10, 50)
    _own(br, "BOT", "buy", 10, 50, 12)
    alerts: list = []
    led = live_ledger(tmp_path, br, alerts=alerts)
    run(led.refresh("first"))
    br.fill("BOT", "sell", 4, 55, ts="2026-11-03T15:00:00Z")       # Josh sells 4 bot shares
    br.pos("BOT", 6, 50)
    snap = run(led.refresh("after sell"))
    h = snap.holding("BOT")
    assert h.managed_qty == 6 and h.manageable_qty == 6 and h.foreign_qty == 0
    d = [x for x in snap.diffs if x.kind == DiffKind.MANAGED_QTY_REDUCED]
    assert len(d) == 1 and "at 55" in d[0].explanation
    closes = h.meta.notes["manual_closes"]
    assert len(closes) == 1 and Decimal(closes[0]["qty"]) == 4 and Decimal(closes[0]["price"]) == 55
    assert len([x for x in alerts if "sold outside the bot" in x[2]]) == 1
    snap = run(led.refresh("again"))                                # no double booking
    assert snap.holding("BOT").managed_qty == 6
    assert not [x for x in snap.diffs if x.kind == DiffKind.MANAGED_QTY_REDUCED]
    assert len([x for x in alerts if "sold outside the bot" in x[2]]) == 1
    _own(br, "BOT", "sell", 6, 56, 13, ts="2026-11-04T15:00:00Z")   # the bot exits the rest
    br.positions.pop("BOT")
    snap = run(led.refresh("flat"))
    assert snap.holding("BOT") is None


def test_manual_sell_without_visible_execution_books_no_price(tmp_path):
    br = AccountBroker()
    br.pos("BOT", 10, 50)
    _own(br, "BOT", "buy", 10, 50, 14)
    led = live_ledger(tmp_path, br)
    run(led.refresh("first"))
    br.pos("BOT", 3, 50)                                            # execution not visible yet
    h = run(led.refresh("short")).holding("BOT")
    assert h.manageable_qty == 3 and h.meta.notes["manual_closes"][0]["price"] is None


def test_mixed_manual_add_and_sell_caps_managed_at_broker_qty(tmp_path):
    br = AccountBroker()
    br.pos("BOT", 10, 50)
    _own(br, "BOT", "buy", 10, 50, 15)
    led = live_ledger(tmp_path, br)
    run(led.refresh("first"))
    br.fill("BOT", "buy", 5, 50, ts="2026-11-03T15:00:00Z")         # manual add 5
    br.fill("BOT", "sell", 12, 51, ts="2026-11-03T16:00:00Z")       # manual sell 12
    br.pos("BOT", 3, 50)
    h = run(led.refresh("after")).holding("BOT")
    # ruling 3: below the journal quantity -> managed drops to the broker position (never short)
    assert h.managed_qty == 3 and not h.watch_only and h.manageable_qty == 3 and h.foreign_qty == 0
    closes = h.meta.notes["manual_closes"]
    assert Decimal(closes[0]["qty"]) == 7 and Decimal(closes[0]["price"]) == 51


def test_implicit_alpaca_book_does_not_track_managed_qty(tmp_path):
    sb = StubBroker(cash=10000.0)
    sb.pos("AAA", 10, 100)
    sb.fill("AAA", "buy", 10, 100)
    led = make_ledger(tmp_path, broker=sb)
    h = run(led.refresh("first")).holding("AAA")
    assert h.managed_qty is None and h.manageable_qty == 10


def test_option_contracts_closed_outside_the_bot_cap_manageable_qty(tmp_path):
    from stock_agent.options_ledger import OptionsLedger
    from tests.options_ledger_support import T0 as OT0
    from tests.options_ledger_support import WAVE1, open_filled
    br = AccountBroker()
    led = live_ledger(tmp_path, br, clock=Clock(OT0))
    book = OptionsLedger(led.store, lambda: OT0)
    led.store.open()
    open_filled(book, "call_debit_spread", qty=3)
    long_k, short_k = (x.contract for x in WAVE1["call_debit_spread"][2])
    br.pos(long_k, 3, 3.0)
    br.pos(short_k, -1, 1.0)                    # Josh bought back 2 of the 3 short calls
    snap = run(led.refresh("first"))
    by = {x.occ_symbol: x for x in snap.legs}
    assert by[long_k].managed_qty == 3 and by[long_k].manageable_qty == 3
    assert by[short_k].managed_qty == -3 and by[short_k].manageable_qty == -1
    assert [d for d in snap.diffs if d.kind == DiffKind.MANAGED_QTY_REDUCED and d.symbol == short_k]


def test_late_commission_report_updates_the_stored_fill(tmp_path):
    br = AccountBroker()
    br.pos("BOT", 10, 50)
    a = _own(br, "BOT", "buy", 10, 50, 21)
    a["commission"], a["commission_currency"] = None, None
    led = live_ledger(tmp_path, br)
    run(led.refresh("first"))
    a["commission"], a["commission_currency"] = "1.05", "USD"           # report lands later, same exec id
    run(led.refresh("report"))
    raw = json.loads(led.store.query("SELECT raw_json FROM broker_activities WHERE activity_id=?",
                                     (a["id"],))[0][0])
    assert raw["commission"] == "1.05" and raw["commission_currency"] == "USD"
