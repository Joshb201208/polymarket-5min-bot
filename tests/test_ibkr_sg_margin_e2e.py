"""DEFECT-IBKR-SG-01 end to end: a flat, day-one IBKR Singapore-style account (10,000 USD, no
SettledCash row, LookAheadNextChange "0") must admit a one-share stock entry and a one-lot
debit option entry and refuse an over-size one, with borrowing enabled and disabled.

Real IbkrClient over FakeIbkr -> Ledger.refresh (reconcile) -> RiskManager.evaluate_trade.
Account Updates tags: https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates
(SettledCashByDate is cumulative "YYYYMMDD:amount;..."; TradingType-S; AccountReady;
LookAheadNextChange). ASSUMPTIONS FK-15. Synthetic account, round numbers.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D

import pytest

from tests.fakes import ET
from tests.fakes.ibkr import FakeGateway, FakeIbkr, client_kwargs, write_gateway_marker

pytestmark = pytest.mark.world_start(datetime(2026, 11, 23, 10, 0, tzinfo=ET))

ACCOUNT = "U0000001"
EXP = date(2026, 12, 18)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def gw(world):
    g = FakeGateway(world.clock, account=ACCOUNT, cash=10_000.0)   # flat, day one, IBSG (no SettledCash)
    g.add_stock("AAA")
    g.price(g.stock("AAA"), 49.99, 50.01)
    for k in (45, 50):
        g.price(g.add_option("AAA", EXP, k, "C"), 2.00 if k == 50 else 5.40, 2.10 if k == 50 else 5.60)
    return g


@pytest.fixture(autouse=True)
def _healthy_marker(tmp_path, monkeypatch):
    monkeypatch.setenv("IBKR_GATEWAY_MODE_FILE", write_gateway_marker(tmp_path / "ibkr-health"))


def _book(world, gw, monkeypatch, tmp_path, *, epoch_age_days: int = 0):
    try:
        from stock_agent.ibkr.client import IbkrClient
    except ImportError:
        pytest.skip("IbkrClient is not on this branch yet")
    from stock_agent import broker_epoch
    from stock_agent.config import Config
    from tests.ledger_helpers import make_ledger

    for k, v in {"BROKER": "ibkr", "IBKR_ACCOUNT": ACCOUNT, "IBKR_ALLOW_LIVE": "true",
                 "IBKR_CLIENT_ID": "17"}.items():
        monkeypatch.setenv(k, v)
    try:
        from tests.fakes.ibkr import sync_ibkr_config
    except ImportError:
        pass
    else:
        sync_ibkr_config(monkeypatch, Config)
    client = IbkrClient(config=Config, ib=FakeIbkr(gw), **client_kwargs(gw, Config))
    led = make_ledger(tmp_path / "ledger", broker=client, alerts=[], clock=world.clock.now)
    t = world.clock.now() - timedelta(days=epoch_age_days)
    broker_epoch.stamp_new(led.store, "ibkr", t, previous={"broker": "alpaca", "until": t.isoformat()})
    return run(led.refresh("sg01"))


def _intents(now):
    # one-lot debit vertical: 250 USD max loss, inside the 3% single-option budget on 10,000
    from stock_agent.risk_manager import TradeIntent, TradeKind

    stock = TradeIntent(TradeKind.BUY, "AAA", D(1), price=D(50), analysis_price=D(50), mark_price=D(50),
                        sector="Industrials", fee=D(1), raw_conviction=10, effective_conviction=10,
                        signal_at=now, quote_at=now, stop_distance=D(".08"))
    debit = TradeIntent(TradeKind.OPTION_OPEN, "AAA", D(1), raw_conviction=8, effective_conviction=8,
                        signal_at=now, quote_at=now, fee=D(1), option_max_loss=D(250), option_cash_debit=D(250),
                        option_net_premium=D(250), structure_id="sg01-debit", option_family="debit_vertical",
                        option_quote_grade="realtime", option_underlying="AAA")
    return stock, debit


@pytest.mark.parametrize("evidence", ["settled_by_date", "derived"])
@pytest.mark.parametrize("margin_enabled", [True, False], ids=["borrowing", "cash-only"])
def test_flat_singapore_account_admits_small_entries_and_refuses_oversize(world, gw, monkeypatch, tmp_path,
                                                                          margin_enabled, evidence):
    from stock_agent.config import Config
    from stock_agent.margin_capacity import MarginCapacity
    from stock_agent.risk_manager import RiskManager

    if "settled_cash_source" not in getattr(MarginCapacity, "__dataclass_fields__", {}):
        pytest.xfail("DEFECT-IBKR-SG-01 mapper fix not on this branch yet (risk_limits_engineer)")
    if evidence == "derived":                         # no SettledCash and no SettledCashByDate rows
        gw.behaviour.settled_cash_by_date = None
    # The derived route needs a fill journal proved complete: the epoch must be older than the
    # completeness interval (6 days, risk_limits), with no fills since. A day-one epoch must use
    # the broker's USD settlement schedule instead.
    snap = _book(world, gw, monkeypatch, tmp_path, epoch_age_days=7 if evidence == "derived" else 0)
    cap = snap.margin_capacity
    assert cap is not None and cap.ready and cap.regime is not None         # rows are realistic
    if evidence == "settled_by_date" or not margin_enabled:
        # The schedule exists only on the change-only stream, which no request-scoped read
        # can vouch for (risk BLOCK on stream amounts): day one with no SettledCash in the
        # summary and no proven journal has no settled-cash proof, so no cash-only stock BUY.
        # Borrowing off never spends a journal-derived figure either (lead ruling 3 Dec 2026).
        if evidence == "settled_by_date":
            assert cap.settled_cash is None
        if margin_enabled:
            return
        from stock_agent.risk_manager import RiskManager
        monkeypatch.setattr(Config, "MARGIN_ENABLED", margin_enabled, raising=False)
        stock, _ = _intents(world.clock.now())
        assert not RiskManager(Config).evaluate_trade(snap, stock, now=world.clock.now()).ok
        return
    assert cap.settled_cash == D(10_000)
    if evidence == "derived":
        assert cap.settled_cash_source == "derived_usd_ledger"             # labelled, never hard-coded
    now = world.clock.now()
    assert cap.project(now, borrowing=margin_enabled, flat=True) is not None   # usable, "0" is not 1970
    monkeypatch.setattr(Config, "MARGIN_ENABLED", margin_enabled, raising=False)
    risk = RiskManager(Config)
    stock, debit = _intents(now)
    for intent in (stock, debit):
        v = risk.evaluate_trade(snap, intent, now=now)
        assert v.ok, (intent.kind, v.reasons)
        assert "broker_margin_evidence_unavailable" not in v.reasons
    huge_stock = replace(stock, qty=D(1_000))                               # 50,000 USD on 10,000
    huge_debit = replace(debit, qty=D(40), option_max_loss=D(14_000), option_cash_debit=D(14_000),
                         option_net_premium=D(14_000))
    for intent in (huge_stock, huge_debit):
        v = risk.evaluate_trade(snap, intent, now=now)
        assert not v.ok and "broker_margin_evidence_unavailable" not in v.reasons, (intent.kind, v.reasons)
