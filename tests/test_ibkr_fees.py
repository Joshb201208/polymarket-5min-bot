"""IBKR option fee bound: dated schedule, refuses unconfirmed inputs (synthetic)."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr.fees import SCHEDULES, option_fee_bound

DAY = date(2026, 12, 1)


def test_unconfirmed_inputs_refuse_rather_than_guess():
    with pytest.raises(BrokerError):
        option_fee_bound(1, now=DAY)


def test_bound_applies_minimum_fees_and_gst():
    s = replace(SCHEDULES[-1], exchange_max_per_contract=Decimal("0.50"), orf_per_contract=Decimal("0.01"))
    one = option_fee_bound(1, side="buy", now=DAY, schedule=s)
    assert one == ((Decimal("1.00") + Decimal("0.50") + Decimal("0.01") + Decimal("0.025") + Decimal("0.0003"))
                   * Decimal("1.09")).quantize(Decimal("0.0001"))
    ten = option_fee_bound(10, side="buy", now=DAY, schedule=s)
    assert ten < one  # the minimum is per order, not per contract
    assert option_fee_bound(1, side="sell", premium=1, now=DAY, schedule=s) > one
