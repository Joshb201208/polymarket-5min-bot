"""IBKR option orders and the live-money pre-send guard (synthetic symbols, round numbers)."""

from __future__ import annotations

import asyncio

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr.combos import build_option_order, check_option_body, exercise_args, expiry_payoff_range
from stock_agent.ibkr.contracts import (ConIdCache, ContractError, format_occ, index_option_spec, occ_from_local_symbol,
                                        option_contract, parse_occ, underlying_contract)

P95, P90 = "AAA261218P00095000", "AAA261218P00090000"
C105, C110 = "AAA261218C00105000", "AAA261218C00110000"
X_P500, X_P495 = "XSP261218P00500000", "XSP261218P00495000"


def mleg(legs, limit, *, typ="limit", qty="1", cid="cid-1"):
    body = {"order_class": "mleg", "qty": qty, "time_in_force": "day", "client_order_id": cid, "type": typ,
            "legs": [{"symbol": s, "side": side, "ratio_qty": "1", "position_intent": intent}
                     for s, side, intent in legs]}
    if limit is not None:
        body["limit_price"] = str(limit)
    return body


PUT_CREDIT = [(P95, "sell", "sell_to_open"), (P90, "buy", "buy_to_open")]
PUT_DEBIT = [(P95, "buy", "buy_to_open"), (P90, "sell", "sell_to_open")]
CLOSE_CREDIT = [(P95, "buy", "buy_to_close"), (P90, "sell", "sell_to_close")]
CONDOR = [(P90, "buy", "buy_to_open"), (P95, "sell", "sell_to_open"),
          (C105, "sell", "sell_to_open"), (C110, "buy", "buy_to_open")]


def refused(body, quotes=None, match=""):
    with pytest.raises(BrokerError) as e:
        check_option_body(body, quotes=quotes)
    assert e.value.kind == "guard" and match in e.value.message
    return e.value


def test_credit_spread_must_be_a_negative_limit():
    assert check_option_body(mleg(PUT_CREDIT, -1.00)) == -1.00
    refused(mleg(PUT_CREDIT, 1.00), match="only be sold for a credit")


def test_debit_spread_must_be_a_positive_limit():
    assert check_option_body(mleg(PUT_DEBIT, 2.00)) == 2.00
    refused(mleg(PUT_DEBIT, -2.00), match="only be bought for a debit")


def test_limit_cannot_exceed_the_width():
    refused(mleg(PUT_DEBIT, 6.00), match="exceeds")
    refused(mleg(PUT_CREDIT, -6.00), match="exceeds")
    # capped urgent close of a short spread: buy back at exactly the width is allowed
    assert check_option_body(mleg(CLOSE_CREDIT, 5.00)) == 5.00


def test_condor_is_a_credit_bounded_by_the_wider_wing():
    assert expiry_payoff_range([*__import__("stock_agent.ibkr.combos", fromlist=["_legs"])._legs(mleg(CONDOR, -1))]) \
        == (-5.0, 0.0)
    assert check_option_body(mleg(CONDOR, -1.00)) == -1.00
    refused(mleg(CONDOR, 1.00))


def test_market_orders_are_never_sent():
    refused(mleg(PUT_CREDIT, None, typ="market"), match="limit orders")
    refused({"symbol": P95, "side": "sell", "qty": "1", "type": "market", "position_intent": "sell_to_close",
             "client_order_id": "c", "time_in_force": "day"}, match="limit orders")


def test_mixed_expiry_needs_quotes_and_follows_the_mid():
    cal = [("AAA261218C00100000", "sell", "sell_to_open"), ("AAA270115C00100000", "buy", "buy_to_open")]
    refused(mleg(cal, 1.00), match="no two-sided quotes")
    q = {"AAA261218C00100000": (2.0, 2.2), "AAA270115C00100000": (3.0, 3.2)}
    assert check_option_body(mleg(cal, 1.00), quotes=q) == 1.00
    refused(mleg(cal, -1.00), quotes=q, match="opposite sign")


def test_uncovered_short_is_refused():
    refused({"symbol": P95, "side": "sell", "qty": "1", "type": "limit", "limit_price": "1.00",
             "position_intent": "sell_to_open", "client_order_id": "c", "time_in_force": "day"},
            match="uncovered")


def test_single_leg_signed_by_side():
    body = {"symbol": P95, "side": "buy", "qty": "1", "type": "limit", "limit_price": "1.50",
            "position_intent": "buy_to_open", "client_order_id": "c", "time_in_force": "day"}
    assert check_option_body(body) == 1.50
    assert check_option_body({**body, "side": "sell", "position_intent": "sell_to_close"}) == -1.50


def test_occ_round_trip_and_index_contracts():
    p = parse_occ(P95)
    assert (p.root, p.right, str(p.strike), p.ymd) == ("AAA", "P", "95", "20261218")
    assert format_occ("AAA", p.expiry, "P", 95) == P95
    assert occ_from_local_symbol("AAA   261218P00095000") == P95
    c = option_contract(X_P500)
    assert (c.secType, c.symbol, c.tradingClass, c.multiplier, c.exchange) == ("OPT", "XSP", "XSP", "100", "SMART")
    u = underlying_contract("XSP")
    assert (u.secType, u.exchange) == ("IND", "CBOE")
    assert underlying_contract("AAA").secType == "STK"
    spec = index_option_spec("XSP")
    assert spec.style == "european" and spec.settlement == "cash" and spec.deliverable_shares == 0


class _QualifyIB:
    def __init__(self, local=None, *, exchanges="SMART,CBOE,NASDAQ", under="STK", fail_details=False):
        self.local = local or {}
        self.n = 0
        self.exchanges, self.under, self.fail_details = exchanges, under, fail_details
        self.details_calls = 0

    async def reqContractDetailsAsync(self, c):
        from types import SimpleNamespace as NS

        self.details_calls += 1
        if self.fail_details:
            raise TimeoutError("synthetic")
        leg = NS(conId=c.conId, secType="OPT", currency="USD", multiplier="100")
        return [NS(contract=leg, validExchanges=self.exchanges, underSecType=self.under)]

    async def qualifyContractsAsync(self, *cs):
        out = []
        for c in cs:
            self.n += 1
            c.conId = 1000 + self.n
            c.localSymbol = self.local.get(c.symbol, f"{c.symbol:<6}{c.lastTradeDateOrContractMonth[2:]}"
                                           f"{c.right}{int(c.strike * 1000):08d}")
            out.append(c)
        return out


def test_build_bag_order_buy_with_signed_limit_ref_and_account():
    ib, cache = _QualifyIB(), ConIdCache()
    contract, order = asyncio.run(build_option_order(ib, cache, mleg(PUT_CREDIT, -1.00, qty="2"), account="ACCT"))
    assert contract.secType == "BAG" and contract.symbol == "AAA" and contract.exchange == "SMART"
    assert [(lg.ratio, lg.action) for lg in contract.comboLegs] == [(1, "SELL"), (1, "BUY")]
    assert all(lg.conId > 0 for lg in contract.comboLegs)
    assert (order.action, order.orderType, order.lmtPrice, order.totalQuantity) == ("BUY", "LMT", -1.00, 2.0)
    assert (order.orderRef, order.account, order.tif) == ("cid-1", "ACCT", "DAY")
    assert not order.smartComboRoutingParams  # guaranteed combo: no NonGuaranteed tag
    # conIds cached: a second build does not qualify again
    asyncio.run(build_option_order(ib, cache, mleg(PUT_CREDIT, -1.00, cid="cid-2"), account="ACCT"))
    assert ib.n == 2


def test_build_refuses_without_pin_and_on_a_wrong_qualification():
    with pytest.raises(BrokerError):
        asyncio.run(build_option_order(_QualifyIB(), ConIdCache(), mleg(PUT_CREDIT, -1.00), account=""))
    ib = _QualifyIB(local={"AAA": "BBB   261218P00095000"})
    with pytest.raises(BrokerError) as e:
        asyncio.run(build_option_order(ib, ConIdCache(), mleg(PUT_CREDIT, -1.00), account="ACCT"))
    assert "qualified" in e.value.message


def test_single_leg_order_is_unsigned_with_side_action():
    body = {"symbol": P95, "side": "sell", "qty": "1", "type": "limit", "limit_price": "1.50",
            "position_intent": "sell_to_close", "client_order_id": "c", "time_in_force": "day"}
    contract, order = asyncio.run(build_option_order(_QualifyIB(), ConIdCache(), body, account="ACCT"))
    assert contract.secType == "OPT" and contract.conId > 0
    assert (order.action, order.lmtPrice) == ("SELL", 1.50)


def test_exercise_and_lapse_args_and_never_for_cash_settled():
    c, action, qty, acct, override = exercise_args(P95, 1, account="ACCT", exercise=True)
    assert (action, qty, acct, override) == (1, 1, "ACCT", 0) and c.secType == "OPT"
    assert exercise_args(P95, 1, account="ACCT", exercise=False)[1:] == (2, 1, "ACCT", 1)
    with pytest.raises(BrokerError):
        exercise_args(X_P500, 1, account="ACCT", exercise=False)


def test_bad_symbol():
    with pytest.raises(ContractError):
        parse_occ("AAA")


def test_index_settlement_proof():
    from types import SimpleNamespace as NS

    from stock_agent.ibkr.contracts import index_settlement_proof

    def det(**kw):
        c = NS(localSymbol="XSP   261218P00500000", tradingClass="XSP", multiplier="100")
        for k in ("localSymbol", "tradingClass", "multiplier"):
            if k in kw:
                setattr(c, k, kw.pop(k))
        return NS(contract=c, **{"underSecType": "IND", "realExpirationDate": "20261218",
                                 "lastTradeTime": "16:15:00", **kw})

    assert index_settlement_proof(X_P500, det())[0]
    assert not index_settlement_proof(X_P500, det(tradingClass="XSPAM"))[0]
    assert not index_settlement_proof(X_P500, det(realExpirationDate="20261217"))[0]
    assert not index_settlement_proof(X_P500, det(lastTradeTime="09:30:00"))[0]
    assert not index_settlement_proof(X_P500, det(localSymbol="XSP   261218P00495000"))[0]
    assert not index_settlement_proof(P95, det())[0]
    assert not index_settlement_proof(X_P500, det(settlementMethod="Physical"))[0]
    assert index_settlement_proof(X_P500, det(settlementMethod="Cash"))[0]


# ----------------------------------------------------------------- route (CBOE pin / SMART)
X_C510, X_C515 = "XSP261218C00510000", "XSP261218C00515000"
S_P95, S_P90 = "SPY261218P00095000", "SPY261218P00090000"


def _bag(legs, ib, *, risk_reducing=False):
    return asyncio.run(build_option_order(ib, ConIdCache(), mleg(legs, -1.00), account="ACCT",
                                          risk_reducing=risk_reducing))


@pytest.mark.parametrize("legs", [[(X_P500, "sell", "sell_to_open"), (X_P495, "buy", "buy_to_open")],
                                  [(S_P95, "sell", "sell_to_open"), (S_P90, "buy", "buy_to_open")]])
def test_cboe_roots_pin_bag_and_every_leg(legs):
    contract, _ = _bag(legs, _QualifyIB(under="IND" if legs[0][0].startswith("XSP") else "STK"))
    assert contract.exchange == "CBOE" and {lg.exchange for lg in contract.comboLegs} == {"CBOE"}


def test_single_leg_cboe_root_pins_the_leg():
    body = {"symbol": S_P95, "side": "buy", "qty": "1", "type": "limit", "limit_price": "1.50",
            "client_order_id": "c", "time_in_force": "day"}
    contract, _ = asyncio.run(build_option_order(_QualifyIB(), ConIdCache(), body, account="ACCT"))
    assert contract.exchange == "CBOE"


def test_open_refused_when_cboe_not_valid_but_exit_falls_back_to_smart():
    legs = [(X_P500, "sell", "sell_to_open"), (X_P495, "buy", "buy_to_open")]
    with pytest.raises(BrokerError) as e:
        _bag(legs, _QualifyIB(exchanges="SMART,C2", under="IND"))
    assert "CBOE" in e.value.message
    contract, _ = _bag(legs, _QualifyIB(exchanges="SMART,C2", under="IND"), risk_reducing=True)
    assert contract.exchange == "SMART" and {lg.exchange for lg in contract.comboLegs} == {"SMART"}


def test_smart_open_needs_a_us_stock_option_and_smart_in_valid_exchanges():
    contract, _ = _bag(PUT_CREDIT, _QualifyIB())
    assert contract.exchange == "SMART" and {lg.exchange for lg in contract.comboLegs} == {"SMART"}
    for ib in (_QualifyIB(under="IND"), _QualifyIB(exchanges="CBOE"), _QualifyIB(fail_details=True)):
        with pytest.raises(BrokerError):
            _bag(PUT_CREDIT, ib)
        assert _bag(PUT_CREDIT, ib, risk_reducing=True)[0].exchange == "SMART"


def test_details_cached_per_con_id():
    ib, cache = _QualifyIB(), ConIdCache()
    asyncio.run(build_option_order(ib, cache, mleg(PUT_CREDIT, -1.00), account="ACCT"))
    asyncio.run(build_option_order(ib, cache, mleg(PUT_CREDIT, -1.00, cid="cid-2"), account="ACCT"))
    assert ib.details_calls == 2


def test_option_route_rule():
    from stock_agent.ibkr.combos import option_route

    assert (option_route("XSP"), option_route("SPY"), option_route("AAA")) == ("CBOE", "CBOE", "SMART")


def test_zero_price_close_of_every_leg_is_allowed_with_explicit_close_flags():
    # a worthless spread closes at 0.00: no sign, so only when every leg closes
    assert check_option_body(mleg(CLOSE_CREDIT, 0.00)) == 0.0
    contract, order = asyncio.run(build_option_order(_QualifyIB(), ConIdCache(), mleg(CLOSE_CREDIT, 0.00),
                                                     account="ACCT", risk_reducing=True))
    assert order.lmtPrice == 0.0 and order.action == "BUY"
    assert [lg.openClose for lg in contract.comboLegs] == [2, 2]


def test_zero_price_open_or_single_leg_is_refused():
    refused(mleg(PUT_DEBIT, 0.00), match="zero-price combo must close every leg")
    refused(mleg([(P95, "buy", "buy_to_open"), (P90, "sell", "sell_to_close")], 0.00), match="close every leg")
    body = {"symbol": P95, "side": "sell", "qty": "1", "type": "limit", "limit_price": "0.00",
            "position_intent": "sell_to_close", "client_order_id": "c", "time_in_force": "day"}
    refused(body, match="non-zero")


def test_every_combo_leg_carries_its_open_close_flag():
    contract, _ = asyncio.run(build_option_order(_QualifyIB(), ConIdCache(), mleg(PUT_CREDIT, -1.00),
                                                 account="ACCT"))
    assert [lg.openClose for lg in contract.comboLegs] == [1, 1]
    contract, _ = asyncio.run(build_option_order(_QualifyIB(), ConIdCache(), mleg(CLOSE_CREDIT, 1.00),
                                                 account="ACCT", risk_reducing=True))
    assert [lg.openClose for lg in contract.comboLegs] == [2, 2]
