"""Build the configured broker (BROKER=alpaca|ibkr, default alpaca).

`alpaca` never imports anything IBKR (I3); `ibkr` imports stock_agent.ibkr lazily."""

from __future__ import annotations

import os
from typing import Any

from stock_agent.broker_protocol import Broker

BROKERS = ("alpaca", "ibkr")


def broker_name(config: Any = None, environ: Any = None) -> str:
    raw = getattr(config, "BROKER", None) if config is not None else None
    if not isinstance(raw, str) or not raw.strip():
        raw = (environ if environ is not None else os.environ).get("BROKER", "alpaca")
    name = str(raw).strip().lower()
    if name not in BROKERS:
        raise ValueError(f"BROKER must be one of {', '.join(BROKERS)} (got {name!r})")
    return name


def make_broker(config: Any = None, *, environ: Any = None, **kw: Any) -> Broker:
    name = broker_name(config, environ)
    if name == "ibkr":
        from stock_agent.ibkr import IbkrClient  # lazy: only for BROKER=ibkr
        from stock_agent.ibkr.options_exec_ibkr import attach_ibkr_options

        client = IbkrClient(config=config, environ=environ, **kw)
        attach_ibkr_options(client)
        return client
    from stock_agent.broker import AlpacaClient

    return AlpacaClient(config=config, **kw) if config is not None else AlpacaClient(**kw)
