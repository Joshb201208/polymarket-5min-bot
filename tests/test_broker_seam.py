"""The broker seam (notes/ibkr/INTERFACES.md): protocol, capabilities, factory."""

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import pytest

from stock_agent.broker import AlpacaClient
from stock_agent.broker_factory import broker_name
from stock_agent.broker_protocol import ALPACA_CAPABILITIES, Broker


def test_alpaca_client_satisfies_the_protocol():
    c = AlpacaClient(base_url="https://paper-api.alpaca.markets", key_id="k", secret="s")
    assert isinstance(c, Broker)
    assert c.capabilities is ALPACA_CAPABILITIES and c.capabilities.name == "alpaca"


def test_default_is_alpaca_and_unknown_is_refused():
    assert broker_name(SimpleNamespace(), environ={}) == "alpaca"
    assert broker_name(SimpleNamespace(BROKER="IBKR"), environ={}) == "ibkr"
    with pytest.raises(ValueError):
        broker_name(SimpleNamespace(BROKER="other"), environ={})


def test_factory_builds_alpaca_without_importing_ibkr():
    code = ("import sys; from types import SimpleNamespace; from stock_agent.broker_factory import make_broker;"
            "b = make_broker(SimpleNamespace(BROKER='alpaca', ALPACA_API_KEY='k', ALPACA_SECRET_KEY='s',"
            " ALPACA_BASE_URL='https://paper-api.alpaca.markets'), environ={});"
            "assert type(b).__name__ == 'AlpacaClient', type(b);"
            "bad = [m for m in sys.modules if m.startswith('stock_agent.ibkr') or m.startswith('ib_async')];"
            "assert not bad, bad")
    subprocess.run([sys.executable, "-c", code], check=True)


def test_ibkr_capabilities_import_without_ib_async():
    from stock_agent.ibkr import IBKR_CAPABILITIES
    from stock_agent.ibkr.ib_types import ComboLeg, Contract, Order

    assert IBKR_CAPABILITIES.name == "ibkr" and not IBKR_CAPABILITIES.fractional_shares
    assert not IBKR_CAPABILITIES.market_orders_for_options
    bag = Contract(secType="BAG", symbol="SPY", currency="USD", exchange="SMART",
                   comboLegs=[ComboLeg(conId=1, ratio=1, action="BUY", exchange="SMART")])
    assert bag.comboLegs[0].action == "BUY" and Order(orderRef="x").orderRef == "x"
