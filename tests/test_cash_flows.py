"""I27 cash-flow hook: operator CLI and the unexplained-cash-jump detector. Synthetic shapes only."""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal

from stock_agent import cash_flows
from tests.ledger_helpers import StubBroker, make_ledger, run
from tests.test_broker_epoch_ledger import AccountBroker, live_ledger


def _hold(led):
    return led.store.kv_get(cash_flows.HOLD_KEY, None)


def test_cli_records_idempotently_and_refuses_bad_input(tmp_path, capsys):
    led = make_ledger(tmp_path)
    led.store.close()
    args = ["record-cash-flow", "--data-dir", str(tmp_path), "--amount", "1000", "--date", "2026-11-24",
            "--kind", "deposit"]
    assert cash_flows.main(args) == 0 and '"recorded": true' in capsys.readouterr().out
    assert cash_flows.main(args) == 0 and '"recorded": false' in capsys.readouterr().out
    assert cash_flows.main(["record", "--data-dir", str(tmp_path), "--amount", "250", "--date", "2026-11-25",
                            "--kind", "withdrawal"]) == 0
    rows = sqlite3.connect(tmp_path / "state.db").execute(
        "SELECT amount, kind FROM cash_flows WHERE activity_id LIKE 'op-%' ORDER BY date").fetchall()
    assert rows == [(1000.0, "CSD"), (-250.0, "CSW")]
    assert cash_flows.main(["record", "--data-dir", str(tmp_path), "--amount", "-5", "--kind", "deposit"]) == 2
    assert cash_flows.main(["record", "--data-dir", str(tmp_path / "nope"), "--amount", "5", "--kind",
                            "deposit"]) == 2


def test_unexplained_jump_holds_attribution_alerts_once_and_clears_when_recorded(tmp_path):
    br = AccountBroker()
    alerts: list = []
    led = live_ledger(tmp_path, br, alerts=alerts)
    run(led.refresh("first"))
    br.cash += 1000                                                  # deposit nobody recorded
    run(led.refresh("one"))
    assert _hold(led) is None                                        # one strike: could be a late fill
    snap = run(led.refresh("two"))
    assert _hold(led) and Decimal(_hold(led)["residual"]) == 1000
    assert led.trading_block() is None and not snap.blocked_symbols      # trading untouched
    run(led.refresh("three"))
    assert len([a for a in alerts if a[3] == cash_flows.ALERT_KEY]) == 1
    with led.store.transaction() as c:
        cash_flows.record(c, Decimal(1000), date(2026, 11, 24), "deposit")
    run(led.refresh("recorded"))
    assert _hold(led) is None


def test_fill_cash_is_explained_and_late_fill_pulls_the_residual_back(tmp_path):
    br = AccountBroker()
    led = live_ledger(tmp_path, br)
    run(led.refresh("first"))
    br.cash -= 500
    br.pos("BOT", 10, 50)
    a = br.fill("BOT", "buy", 10, 50, ts="2026-11-03T15:00:00Z")
    a["client_order_id"] = "sa-000000000000000000000031"
    run(led.refresh("fill"))
    assert Decimal(led.store.kv_get(cash_flows.WATCH_KEY)["residual"]) == 0
    br.cash -= 300                                                   # cash moves before the fill shows
    br.pos("BOT", 16, 50)
    run(led.refresh("cash first"))
    a = br.fill("BOT", "buy", 6, 50, ts="2026-11-03T16:00:00Z")
    a["client_order_id"] = "sa-000000000000000000000032"
    run(led.refresh("fill arrives"))
    w = led.store.kv_get(cash_flows.WATCH_KEY)
    assert Decimal(w["residual"]) == 0 and w["strikes"] == 0 and _hold(led) is None


def test_alpaca_book_has_no_detector(tmp_path):
    sb = StubBroker(cash=10000.0)
    led = make_ledger(tmp_path, broker=sb)
    run(led.refresh("first"))
    sb.cash += 5000
    run(led.refresh("a"))
    run(led.refresh("b"))
    assert led.store.kv_get(cash_flows.WATCH_KEY, None) is None and _hold(led) is None   # real-money only


def test_interest_posting_moves_accrual_into_cash_without_a_jump(tmp_path):
    br = AccountBroker()
    br.acc = {"AccruedCash": "-150", "AccruedDividend": "120"}
    br.accrued_usd = lambda: br.acc
    led = live_ledger(tmp_path, br)
    run(led.refresh("first"))
    br.cash += 120 - 150                                           # postings: dividend paid, interest charged
    br.acc = {"AccruedCash": "0", "AccruedDividend": "0"}
    run(led.refresh("posted"))
    run(led.refresh("again"))
    assert Decimal(led.store.kv_get(cash_flows.WATCH_KEY)["residual"]) == 0 and _hold(led) is None
    br.acc = {"AccruedCash": None, "AccruedDividend": "0"}         # unknown accrual explains nothing
    br.cash += 400
    run(led.refresh("unknown 1"))
    run(led.refresh("unknown 2"))
    assert _hold(led) is not None
