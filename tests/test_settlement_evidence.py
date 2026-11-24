"""Unsettled USD evidence for risk P0 (no SettledCash). Synthetic shapes only."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from stock_agent import broker_epoch
from stock_agent.settlement import settle_date, unsettled_usd_debits
from tests.ledger_helpers import Clock, make_ledger, run
from tests.test_broker_epoch_ledger import AccountBroker

NOW = datetime(2026, 11, 24, 16, 0, tzinfo=timezone.utc)      # Tuesday, 11:00 New York


def _led(tmp_path, br, epoch_start=NOW - timedelta(days=30)):
    led = make_ledger(tmp_path, broker=br, clock=Clock(NOW))
    broker_epoch.stamp_new(led.store, "ibkr", epoch_start, previous=None)
    return led


def test_empty_complete_journal_is_zero(tmp_path):
    led = _led(tmp_path, AccountBroker())
    run(led.refresh("first"))
    ev = unsettled_usd_debits(led.store, NOW)
    assert ev.complete and ev.unsettled_usd_debits == D(0) and ev.unsettled_purchase_usd == D(0)


def test_todays_sale_proceeds_are_unsettled_net_of_known_fee(tmp_path):
    br = AccountBroker()
    old = br.fill("OLD", "sell", 10, 20, ts="2026-11-17T15:00:00Z")      # settled last week
    old["commission"], old["commission_currency"] = "1.00", "USD"
    a = br.fill("BOT", "sell", 10, 50, ts="2026-11-24T15:00:00Z")
    a["currency"] = "USD"
    a["commission"], a["commission_currency"] = "1.00", "USD"
    b = br.fill("BUY", "buy", 2, 100, ts="2026-11-24T15:30:00Z")
    b["currency"] = "USD"
    b["commission"], b["commission_currency"] = None, None
    led = _led(tmp_path, br)
    run(led.refresh("first"))
    ev = unsettled_usd_debits(led.store, NOW)
    assert ev.complete and ev.unsettled_usd_debits == D("499") and ev.unsettled_purchase_usd == D("200")
    assert {k: D(v) for k, v in ev.by_settle_date.items()} == {"2026-11-26": D(499)}                      # no calendar: 2 weekdays (fail-safe)
    nxt = unsettled_usd_debits(led.store, NOW, next_session=lambda d: d + timedelta(days=1))
    assert list(nxt.by_settle_date) == ["2026-11-25"]


def test_fails_closed_when_the_journal_cannot_be_trusted(tmp_path):
    br = AccountBroker()
    led = _led(tmp_path, br, epoch_start=NOW - timedelta(days=2))
    run(led.refresh("first"))
    assert unsettled_usd_debits(led.store, NOW).unsettled_usd_debits is None        # epoch inside window
    led2 = _led(tmp_path / "b", AccountBroker())
    assert "no successful reconcile" in unsettled_usd_debits(led2.store, NOW).reason
    run(led2.refresh("x"))
    assert "too old" in unsettled_usd_debits(led2.store, NOW + timedelta(hours=1)).reason
    br3 = AccountBroker()
    br3.pos("ZZZ", 5, 10)                                                 # position with no fill at all
    led3 = _led(tmp_path / "c", br3)
    run(led3.refresh("x"))
    ev = unsettled_usd_debits(led3.store, NOW)
    assert not ev.complete and "without a fill" in ev.reason
    br4 = AccountBroker()
    a = br4.fill("FX", "sell", 1, 10, ts="2026-11-24T15:00:00Z")
    a["currency"] = "SGD"
    led4 = _led(tmp_path / "d", br4)
    run(led4.refresh("x"))
    assert "not known to be USD" in unsettled_usd_debits(led4.store, NOW).reason


def test_implicit_alpaca_book_is_not_evidence(tmp_path):
    led = make_ledger(tmp_path, broker=AccountBroker(), clock=Clock(NOW))
    run(led.refresh("x"))
    assert not unsettled_usd_debits(led.store, NOW).complete


def test_settle_date_skips_weekend():
    from datetime import date
    assert settle_date(date(2026, 11, 27)) == date(2026, 12, 1)           # Fri -> Tue without calendar


def test_ledger_facade_matches_module(tmp_path):
    br = AccountBroker()
    led = _led(tmp_path, br)
    run(led.refresh("first"))
    assert led.unsettled_evidence() == unsettled_usd_debits(led.store, led.now())


class _Cap:
    """Duck-typed stand-in for MarginCapacity (risk owns the real derivation rules)."""

    def __init__(self, seen=None):
        self.seen = [] if seen is None else seen

    def with_unsettled_usd_debits(self, debits):
        self.seen.append(debits)
        return _Cap(self.seen)


def test_reconcile_applies_evidence_to_the_snapshot_capacity_when_known_complete(tmp_path):
    br = AccountBroker()
    cap = _Cap()
    br.account_extra["margin_capacity"] = cap
    f = br.fill("BOT", "sell", 10, 50, ts="2026-11-24T15:00:00Z")
    f["currency"] = "USD"
    f["commission"], f["commission_currency"] = "1.00", "USD"
    led = _led(tmp_path, br)                       # explicitly known complete: epoch 30 days old
    snap = run(led.refresh("first"))
    assert cap.seen == [D("499")] and snap.margin_capacity is not cap
    assert led.store.kv_get("settlement_evidence")["complete"] is True


def test_reconcile_leaves_capacity_untouched_when_evidence_is_incomplete(tmp_path):
    br = AccountBroker()
    cap = _Cap()
    br.account_extra["margin_capacity"] = cap
    led = _led(tmp_path, br, epoch_start=NOW - timedelta(hours=1))    # same-day epoch: NOT complete
    snap = run(led.refresh("first"))
    assert cap.seen == [] and snap.margin_capacity is cap
    assert led.store.kv_get("settlement_evidence")["complete"] is False


def test_reconcile_without_capacity_or_hook_is_unchanged(tmp_path):
    br = AccountBroker()
    br.account_extra["margin_capacity"] = object()
    snap = run(_led(tmp_path, br).refresh("first"))
    assert type(snap.margin_capacity) is object


def test_bank_holidays_delay_settlement_and_unknown_currency_fails_closed(tmp_path):
    nxt = lambda d: d + timedelta(days=3 if d.weekday() == 4 else 1)   # noqa: E731  a fake NYSE calendar
    from datetime import date
    assert settle_date(date(2026, 11, 10), nxt) == date(2026, 11, 12)    # settles past Veterans Day (Wed)
    assert settle_date(date(2026, 11, 11), nxt) == date(2026, 11, 13)    # traded on it: one more day
    assert settle_date(date(2026, 10, 9), nxt) == date(2026, 10, 13)     # Fri before Columbus Day
    assert settle_date(date(2026, 10, 9)) == date(2026, 10, 13)          # 2-weekday fallback is never earlier
    br = AccountBroker()
    br.fill("BOT", "sell", 10, 50, ts="2026-11-24T15:00:00Z")           # no currency: pre-migration row
    led = _led(tmp_path, br)
    run(led.refresh("first"))
    ev = unsettled_usd_debits(led.store, NOW)
    assert not ev.complete and "not known to be USD" in ev.reason
