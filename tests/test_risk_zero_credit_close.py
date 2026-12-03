"""Release 15: a working closing option order priced at 0.00 (the near-expiry close ladder
for a worthless spread, live 27 Nov 2026 GS 920/940 call spread) must not turn every
buy's risk check into invalid_risk_input (MU was blocked that way at 14:35:55 UTC).
An opening option order without a positive limit still fails closed."""

from dataclasses import replace
from decimal import Decimal

import pytest

from stock_agent.config import Config
from stock_agent.ledger import OpenOrder
from stock_agent.risk_manager import RiskManager
from tests.test_risk_projection import NOW, _MarginBook, buy, option, snapshot

D = Decimal
GS_LONG, GS_SHORT = "GS261127C00920000", "GS261127C00940000"


def _leg(symbol, side, intent):
    return OpenOrder(f"leg-{symbol}", None, symbol, side, "limit", D(1), D(0), D(1), None, None,
                     "day", "us_option", NOW, position_intent=intent)


def _mleg(limit, intents=("sell_to_close", "buy_to_close"), *, order_id="gs-close", top=None):
    legs = (_leg(GS_LONG, "sell", intents[0]), _leg(GS_SHORT, "buy", intents[1]))
    return OpenOrder(order_id, order_id, "", "", "limit", D(1), D(0), D(1),
                     None if limit is None else D(limit), None, "day", "", NOW,
                     order_class="mleg", position_intent=top, legs=legs)


def _mleg_no_legs(limit, top):
    return OpenOrder("mleg-bare", "mleg-bare", "", "", "limit", D(1), D(0), D(1), D(limit), None, "day", "",
                     NOW, order_class="mleg", position_intent=top)


def _single(side, limit, intent, symbol="JPM261127C00345000"):
    return OpenOrder("jpm-close", "jpm-close", symbol, side, "limit", D(1), D(0), D(1), D(limit), None,
                     "day", "us_option", NOW, order_class="simple", position_intent=intent)


def _books(*orders):
    plain = snapshot(orders=orders)
    margin = _MarginBook(**(vars(plain) | {"regt_buying_power": D(25000), "maintenance_margin": D(0)}))
    return [(RiskManager(Config(MARGIN_ENABLED=False)), plain), (RiskManager(Config()), margin)]


@pytest.mark.parametrize("limit", ["0.00", "0", "-0.00", "-0.05"])
def test_working_zero_or_credit_close_does_not_poison_a_buy(limit):
    for risk, book in _books(_mleg(limit)):
        verdict = risk.evaluate_trade(book, buy())
        assert verdict.ok, verdict.reasons
        assert verdict.after.free_cash == risk.evaluate_trade(snapshot(), buy()).after.free_cash  # reserves 0
        assert risk.propose_equity_qty(book, buy(qty="1")) > 0
        assert not [b for b in risk.evaluate_portfolio(book) if b.kind == "invalid_risk_input"]


def test_working_zero_close_does_not_block_an_option_open():
    for risk, book in _books(_mleg("0.00")):
        assert risk.evaluate_trade(book, option(loss="500", debit="500")).ok


def test_mu_handoff_shape_sizes_while_the_gs_zero_close_works():
    # 27 Nov 14:35:55: equity 119956.25, cash 74200.59, MU at the analysed 601.25
    risk = RiskManager(Config(MARGIN_ENABLED=False))
    book = replace(snapshot(orders=(_mleg("0.00"),)), equity=D("119956.25"), cash=D("74200.59"))
    mu = buy("MU", qty="1", sector="Information Technology", price=D("601.25"), analysis_price=D("601.25"),
             raw_conviction=7, effective_conviction=7)
    assert risk.propose_equity_qty(book, mu) >= 1
    assert risk.evaluate_trade(book, mu).ok


@pytest.mark.parametrize("order", [
    _mleg("0.00", ("buy_to_open", "sell_to_open")),          # opening spread with no debit bound
    _mleg("0.00", ("sell_to_close", "sell_to_open")),        # mixed: one leg opens
    _mleg("0.00", (None, None)),                            # intent unknown: not provably closing
    _mleg(None),                                            # no limit at all
    _mleg("0.00", ("sell_to_close", "sell_to_open"), top="buy_to_close"),  # parent never blesses legs
    _mleg("0.00", (None, None), top="sell_to_close"),       # parent never fills in missing leg intents
    _mleg_no_legs("0.00", "buy_to_close"),                  # mleg without leg evidence
    _single("buy", "0", "buy_to_open"),                     # single-leg opening buy at 0
])
def test_opening_or_unproven_option_order_without_positive_limit_still_fails_closed(order):
    for risk, book in _books(order):
        assert risk.evaluate_trade(book, buy()).reasons == ("invalid_risk_input",)
        assert risk.propose_equity_qty(book, buy(qty="1")) == 0


def test_single_leg_sell_to_close_at_a_cent_reserves_nothing():
    for risk, book in _books(_single("sell", "0.01", "sell_to_close")):
        verdict = risk.evaluate_trade(book, buy())
        assert verdict.ok and verdict.after.free_cash == risk.evaluate_trade(snapshot(), buy()).after.free_cash


def test_single_leg_buy_to_close_at_zero_uses_its_own_intent():
    for risk, book in _books(_single("buy", "0", "buy_to_close")):
        verdict = risk.evaluate_trade(book, buy())
        assert verdict.ok and verdict.after.free_cash == risk.evaluate_trade(snapshot(), buy()).after.free_cash


def test_debit_close_still_reserves_its_cash():
    for risk, book in _books(_mleg("1.50")):
        verdict = risk.evaluate_trade(book, buy())
        assert verdict.ok
        assert risk.evaluate_trade(snapshot(), buy()).after.free_cash - verdict.after.free_cash == D(150)


# Exactly what Alpaca returns for the 27 Nov GS close on GET /v2/orders?nested=true (read-only
# check by the lead): the parent has no intent, symbol or asset class; only the legs say "close".
_GS_CLOSE_AS_RETURNED = {
    "id": "gs-close-live", "client_order_id": "os-0a90240b8079", "order_class": "mleg", "symbol": "",
    "asset_class": "", "side": "", "type": "limit", "limit_price": "0", "position_intent": None,
    "qty": "1", "filled_qty": "0", "status": "new", "time_in_force": "day",
    "legs": [
        {"id": "leg-1", "symbol": GS_LONG, "side": "sell", "position_intent": "sell_to_close",
         "ratio_qty": "1", "asset_class": "us_option", "status": "new"},
        {"id": "leg-2", "symbol": GS_SHORT, "side": "buy", "position_intent": "buy_to_close",
         "ratio_qty": "1", "asset_class": "us_option", "status": "new"},
    ],
}
_JPM_CLOSE_AS_RETURNED = {
    "id": "jpm-close-live", "order_class": "simple", "asset_class": "us_option", "symbol": "JPM261127C00345000",
    "side": "sell", "type": "limit", "limit_price": "0.01", "position_intent": "sell_to_close", "qty": "1",
    "filled_qty": "0", "status": "new", "time_in_force": "day",
}


def _as_snapshot_row(payload):
    from stock_agent.broker import BrokerOrder
    from stock_agent.reconcile import _order
    return _order(BrokerOrder.model_validate(payload))


def test_alpaca_nested_zero_close_payload_maps_leg_intents_and_does_not_poison_a_buy():
    row = _as_snapshot_row(_GS_CLOSE_AS_RETURNED)
    assert row.order_class == "mleg" and row.position_intent is None and row.limit_price == 0
    assert [leg.position_intent for leg in row.legs] == ["sell_to_close", "buy_to_close"]
    for risk, book in _books(row, _as_snapshot_row(_JPM_CLOSE_AS_RETURNED)):
        verdict = risk.evaluate_trade(book, buy())
        assert verdict.ok, verdict.reasons
        assert verdict.after.free_cash == risk.evaluate_trade(snapshot(), buy()).after.free_cash
        assert risk.propose_equity_qty(book, buy(qty="1")) > 0


def test_alpaca_payload_without_leg_intents_still_fails_closed():
    bare = _GS_CLOSE_AS_RETURNED | {"legs": [leg | {"position_intent": None}
                                             for leg in _GS_CLOSE_AS_RETURNED["legs"]]}
    for risk, book in _books(_as_snapshot_row(bare)):
        assert risk.evaluate_trade(book, buy()).reasons == ("invalid_risk_input",)
