"""I10 + lead fee rulings: on a live book P&L is real (real fills, real commissions).

Synthetic round numbers only (strategy_analyst's two-slice reproduction shape)."""
from datetime import timedelta

import pytest

from stock_agent import broker_epoch
from stock_agent.options_ledger import LIVE_MODEL, LIVE_PROVISIONAL
from tests.test_options_ledger_slices import T0, T1, _close, _fill, _open
from tests.options_ledger_support import make_store


@pytest.fixture
def live(tmp_path):
    store, ledger = make_store(tmp_path / "state.db")
    broker_epoch.stamp_new(store, "ibkr", T0, previous={"broker": "alpaca"})
    broker_epoch.account_check(store, account_fp="aaaaaaaaaaaa", is_paper=False)
    yield ledger
    store.close()


def _trade(led):
    sid, (c,), ocid = _open(led, "long_call", 2)
    led.record_fill(_fill(ocid, c, 1, 4.00, T0, 0))
    led.record_fill(_fill(ocid, c, 1, 6.00, T0 + timedelta(seconds=5), 1))
    led.order_terminal(ocid, "filled", 2, 5.00, [], leg_quotes={})          # no quotes: not needed live
    ccid = _close(led, sid, [(c, -2, 5.00, T1)], {}, -5.00)
    return sid, ocid, ccid


def test_live_pnl_is_real_cash_minus_provisional_fees_until_reports_land(live):
    sid, ocid, ccid = _trade(live)
    s = live.get(sid)
    assert s["live_equiv_reason"] is None
    # cash: -400 -600 +1000 = 0; provisional fees: 1.00 + 1.00 (open slices) + max(1.00, 2 x 0.65)
    assert s["fees_usd"] == pytest.approx(3.30)
    assert s["pnl_live_equiv_usd"] == pytest.approx(-3.30)
    assert s["haircut_model"] == LIVE_MODEL + LIVE_PROVISIONAL
    r = live.record_fees(ocid, [{"commission": 1.00, "commission_currency": "USD"},
                                {"commission": 1.00, "commission_currency": "USD"}])
    assert r["status"] == "final"
    assert live.get(sid)["haircut_model"] == LIVE_MODEL + LIVE_PROVISIONAL       # close still provisional
    live.record_fees(ccid, [{"commission": 1.05, "commission_currency": "USD"}])
    s = live.get(sid)
    assert s["fees_usd"] == pytest.approx(3.05) and s["pnl_live_equiv_usd"] == pytest.approx(-3.05)
    assert s["haircut_model"] == LIVE_MODEL


def test_missing_report_stays_provisional(live):
    sid, ocid, _ = _trade(live)
    r = live.record_fees(ocid, [{"commission": 1.00, "commission_currency": "USD"}, {"commission": None}])
    assert r["status"] == "provisional" and r["missing_reports"] == 1
    assert live.get(sid)["haircut_model"].endswith(LIVE_PROVISIONAL)


def test_non_usd_commission_needs_a_broker_rate(live):
    sid, ocid, ccid = _trade(live)
    r = live.record_fees(ocid, [{"commission": 1.40, "commission_currency": "SGD"}] * 2)
    assert r["status"] == "unknown_currency" and r["unknown_currencies"] == ["SGD"] and r["fees_usd"] is None
    assert live.get(sid)["fees_usd"] == pytest.approx(3.30)                       # never 2.80 "USD"
    r = live.record_fees(ocid, [{"commission": 1.40, "commission_currency": "SGD"}] * 2, fx_to_usd={"SGD": 0.75})
    assert r["status"] == "final" and r["fees_usd"] == pytest.approx(2.10)


def test_non_live_book_keeps_the_haircut_model(tmp_path):
    store, led = make_store(tmp_path / "state.db")
    try:
        sid, _, _ = _trade(led)
        s = led.get(sid)
        assert s["pnl_live_equiv_usd"] is None and "quote" in (s["live_equiv_reason"] or "")
    finally:
        store.close()
