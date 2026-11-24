"""The broker seam (notes/ibkr/INTERFACES.md): protocol, capabilities, factory."""

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import pytest

from stock_agent.broker import AlpacaClient
from stock_agent.broker_factory import broker_name, make_broker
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


def test_factory_builds_ibkr_lazily_and_it_is_not_ready_until_connected():
    import asyncio

    from stock_agent.broker import BrokerError

    b = make_broker(SimpleNamespace(BROKER="ibkr"), environ={})
    assert b.capabilities.name == "ibkr" and not b.ready and not b.is_paper
    with pytest.raises(BrokerError) as e:
        asyncio.run(b.get_positions())
    assert e.value.kind == "network" and "not ready" in e.value.message
