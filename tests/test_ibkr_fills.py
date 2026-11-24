"""IBKR fill journal: write-ahead, corrections, commission sentinel, foreign, liquidation."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from types import SimpleNamespace as NS

from stock_agent.broker import BrokerOrder
from stock_agent.ibkr.fills import LIQUIDATION_SOURCE, FillJournal, correction_key
from stock_agent.options_exec import is_broker_liquidation

T = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
OPT = NS(secType="OPT", conId=11, symbol="AAA", localSymbol="AAA   261218P00095000")
OPT2 = NS(secType="OPT", conId=12, symbol="AAA", localSymbol="AAA   261218P00090000")
BAG = NS(secType="BAG", conId=0, symbol="AAA", localSymbol="")


def ex(eid, *, perm=500, side="SLD", shares=1, price=1.0, ref="sa-1", liq=0, t=T):
    return NS(execId=eid, permId=perm, orderId=7, clientId=17, orderRef=ref, side=side, shares=shares, price=price,
              cumQty=shares, time=t, liquidation=liq)


def test_legs_kept_bag_parent_dropped_and_shape(tmp_path):
    j = FillJournal(tmp_path / "f.sqlite3")
    assert not j.record_execution(BAG, ex("0001.aa.01.01", side="BOT", price=-1.0))
    assert j.record_execution(OPT, ex("0001.aa.02.01", side="SLD", price=2.0))
    assert j.record_execution(OPT2, ex("0001.aa.03.01", side="BOT", price=1.0))
    acts = j.activities(order_id="500")
    assert [(a["symbol"], a["side"], a["qty"], a["price"]) for a in acts] == [
        ("AAA261218P00095000", "sell", "1", "2"), ("AAA261218P00090000", "buy", "1", "1")]
    a = acts[0]
    assert a["activity_type"] == "FILL" and a["order_id"] == "500" and a["client_order_id"] == "sa-1"
    assert a["commission"] is None and a["foreign"] is False and a["source"] == "ibkr_execution"
    assert datetime.fromisoformat(a["transaction_time"]).utcoffset() is not None
    j.close()
    # durable: a fresh journal on the same file serves the same fills (Gateway forgets after midnight)
    assert len(FillJournal(tmp_path / "f.sqlite3").activities()) == 2


def test_commission_sentinel_is_null_and_real_value_kept():
    j = FillJournal()
    j.record_execution(OPT, ex("0002.aa.01.01"))
    j.record_commission(NS(execId="0002.aa.01.01", commission=sys.float_info.max, currency="USD"))
    assert j.activities()[0]["commission"] is None
    j.record_commission(NS(execId="0002.aa.01.01", commission=1.0, currency="USD"))
    a = j.activities()[0]
    assert a["commission"] == 1.0 and a["commission_currency"] == "USD"


def test_correction_replaces_never_adds():
    j = FillJournal()
    j.record_execution(OPT, ex("0003.aa.01.01", price=2.0))
    j.record_execution(OPT, ex("0003.aa.01.02", price=2.1))
    acts = j.activities()
    assert len(acts) == 1 and acts[0]["id"] == "0003.aa.01.02" and acts[0]["price"] == "2.1"
    assert correction_key("0003.aa.01.02") == "0003.aa.01" == acts[0]["correction_key"]


def test_foreign_and_held_and_after_filter():
    j = FillJournal()
    j.record_execution(OPT, ex("0004.aa.01.01", perm=0, ref=""))       # outside the API: foreign
    j.record_execution(OPT2, ex("0004.aa.02.01", perm=0, ref="sa-9"))  # ours, permId not yet known: held
    j.record_execution(OPT2, ex("0004.aa.03.01", perm=600, ref="manual"))  # a TWS order: foreign
    acts = {a["id"]: a for a in j.activities()}
    assert set(acts) == {"0004.aa.01.01", "0004.aa.03.01"} and all(a["foreign"] for a in acts.values())
    assert j.activities(after=T) == [] and j.activities(order_id="pending:17:7") == []


def test_liquidation_flag_maps_to_a_recognised_broker_liquidation_source():
    j = FillJournal()
    j.record_execution(OPT, ex("0005.aa.01.01", liq=1, perm=700))
    assert j.activities()[0]["liquidation"] is True and j.liquidated_perm_ids() == {700}
    o = BrokerOrder.model_validate({"id": "700", "client_order_id": "x", "symbol": "AAA261218P00095000",
                                    "status": "filled", "source": LIQUIDATION_SOURCE})
    assert is_broker_liquidation(o)


def test_manual_fill_with_a_typed_sa_ref_is_shown_foreign_not_held():
    j = FillJournal()
    e = ex("0005.aa.01.01", perm=0, ref="sa-typed")
    e.clientId = 0  # TWS / mobile
    j.record_execution(OPT2, e)
    (a,) = j.activities()
    assert a["foreign"] is True and a["client_order_id"] == "sa-typed"


def test_fill_carries_contract_currency_and_old_journal_migrates(tmp_path):
    import sqlite3

    from stock_agent.ibkr import fills

    p = tmp_path / "old.sqlite3"
    db = sqlite3.connect(p)                                   # a journal made before the currency column
    db.executescript(fills._SCHEMA.replace(",\n  currency TEXT", ""))
    db.close()
    j = FillJournal(p)
    j.record_execution(NS(**(OPT.__dict__ | {"currency": "usd"})), ex("0009.aa.01.01"))
    j.record_execution(NS(secType="STK", conId=3, symbol="BBB", currency="SGD"), ex("0009.ab.01.01", perm=501))
    j.record_execution(NS(secType="STK", conId=4, symbol="CCC"), ex("0009.ac.01.01", perm=502))
    assert [a["currency"] for a in j.activities()] == ["USD", "SGD", None]
