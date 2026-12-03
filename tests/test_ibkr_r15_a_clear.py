"""Lead A1/A2/A3 on 3179d2b (tester q5): A's bootstrap clear and the probe quote.

A1  the read_only clear judges this connection's last account summary
    (IbkrClient.clear_account_reason): one finite row per required USD tag for the pinned
    account, no contradictory duplicate, NetLiquidation > 0, TotalCashValue >= 0.
A2  bootstrap_inventory uses the one strict position intake: two rows for one
    (account, conId), even both exactly zero, refuse.
A3  probe_price: a quote object with no ask_size has no displayed offer size (refused).
Synthetic fixtures only.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from stock_agent.ibkr.account_proof import REQUIRED_USD, Capture, Row
from stock_agent.ibkr.client import IbkrClient, probe_price
from tests.test_ibkr_equity import LIVE, _MARKER, _gateway_marker, run  # noqa: F401

NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------------ A1

def _summary(gen, **over):
    cap = Capture(req_id=1, generation=gen)
    vals = {t: "10000" for t in REQUIRED_USD}
    vals.update(over)
    for tag, v in vals.items():
        if v is not None:
            cap.add(Row(LIVE, tag, v, "USD"))
    return cap


def _fake(summary, gen=3, account=LIVE):
    return SimpleNamespace(_clear_summary=summary, account=account,
                           session=SimpleNamespace(connection_generation=gen))


def _why(**over):
    return IbkrClient.clear_account_reason(_fake(_summary(3, **over)))


def test_a1_control_a_funded_cash_account_is_coherent():
    assert _why() is None
    assert _why(TotalCashValue="0", GrossPositionValue="0") is None   # no positions, zero cash allowed


@pytest.mark.parametrize("over", [
    {"NetLiquidation": "-10000"}, {"NetLiquidation": "0"}, {"NetLiquidation": "nan"},
    {"NetLiquidation": "inf"}, {"NetLiquidation": None}, {"TotalCashValue": "-10000"},
    {"TotalCashValue": "nan"}, {"BuyingPower": "inf"}, {"ExcessLiquidity": None},
])
def test_a1_a_bad_required_number_refuses(over):
    why = _why(**over)
    assert why is not None
    assert "10000" not in why                                   # P2: no amount in the reason


def test_a1_contradictory_duplicate_refuses():
    cap = _summary(3)
    cap.add(Row(LIVE, "NetLiquidation", "20000", "USD"))
    assert "contradictory" in IbkrClient.clear_account_reason(_fake(cap))


def test_a1_a_non_usd_line_is_not_required_and_does_not_refuse():
    cap = _summary(3)
    cap.add(Row(LIVE, "TotalCashValue", "-3", "EUR"))           # a small foreign-currency line
    cap.add(Row(LIVE, "AccruedCash", "1", "USD"))
    assert IbkrClient.clear_account_reason(_fake(cap)) is None


def test_a1_another_generation_or_no_summary_refuses():
    assert IbkrClient.clear_account_reason(_fake(_summary(2), gen=3)) is not None
    assert IbkrClient.clear_account_reason(_fake(None)) is not None


def test_a1_a_row_for_another_account_refuses():
    cap = Capture(req_id=1, generation=3)
    for t in REQUIRED_USD:
        cap.add(Row("U0000009", t, "10000", "USD"))
    assert IbkrClient.clear_account_reason(_fake(cap)) is not None


# ------------------------------------------------------------------ A2

def test_a2_two_zero_rows_for_one_contract_refuse_the_bootstrap(tmp_path):
    from tests.ibkr_mini_fake import Position
    from tests.test_ibkr_entry_fence import _client
    from tests.test_ibkr_equity import stock

    async def go():
        ib, c = await _client(tmp_path, stage=1, lot=0)
        try:
            assert (await c.bootstrap_inventory())["ok"] is True          # control: flat clears
            ib.positions[:] = [Position(LIVE, stock("SPYX", 1000001), 0.0, 40.0)]
            assert (await c.bootstrap_inventory())["ok"] is True          # one zero row is flat
            ib.positions.append(Position(LIVE, stock("SPYX", 1000001), 0.0, 40.0))
            bad = await c.bootstrap_inventory()
            assert bad["ok"] is False, bad
        finally:
            await c.aclose()
    run(go())


# ------------------------------------------------------------------ A3

def _tk():
    return dict(symbol="SPYX", limit="30", max_cost="37.50")


def test_a3_a_quote_without_an_ask_size_attribute_is_refused():
    q = SimpleNamespace(symbol="SPYX", bid=29.9, ask=30.0, as_of=NOW, source="alpaca_iex_book")
    price, why = probe_price(q, NOW, _tk(), feed="iex")
    assert price is None and "offer size" in why


def test_a3_control_with_an_ask_size_it_prices():
    q = SimpleNamespace(symbol="SPYX", bid=29.9, ask=30.0, as_of=NOW, source="alpaca_iex_book", ask_size=100)
    assert probe_price(q, NOW, _tk(), feed="iex")[0] is not None
