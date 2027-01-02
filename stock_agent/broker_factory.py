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


def make_broker(config: Any = None, *, environ: Any = None, engine: bool = False, **kw: Any) -> Broker:
    """``engine=True`` only from the bot's scheduler: that IBKR client alone may consume a
    reviewed re-arm (Security on b3ed837 (2)); every other caller's client treats it as held."""
    name = broker_name(config, environ)
    if name == "ibkr":
        from stock_agent.ibkr import IbkrClient  # lazy: only for BROKER=ibkr
        from stock_agent.ibkr.options_exec_ibkr import attach_ibkr_options

        client = IbkrClient(config=config, environ=environ, **kw)
        client.rearm_consumer = engine is True
        # lead 29 Dec 2026: a live-pinned client needs the Config its margin and options
        # vetoes read (MARGIN_ENABLED, OPTIONS_*); without one it is never built (fail closed)
        if getattr(client.settings, "allow_live", None) is not False and client.config is None:
            raise ValueError("a live IBKR client needs the configuration (margin and options switches)")
        attach_ibkr_options(client)
        return client
    from stock_agent.broker import AlpacaClient

    return AlpacaClient(config=config, **kw) if config is not None else AlpacaClient(**kw)
