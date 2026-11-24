"""Test helper: make an IbkrOptions ready for NEW option opens over FakeGateway, the way the
desk does before a send (synthetic, round numbers):

- a fee schedule in force on the test date (a copy of the dated row with a wider window),
- quotes for the legs from the fake's latest bid/ask,
- an account fingerprint, and
- a scan-time fee certification for each root (IbkrOptions.option_fee_bound)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date

from stock_agent.ibkr import fees
from stock_agent.ibkr.contracts import occ_from_local_symbol


def gateway_quotes(gw):
    async def quotes(symbols):
        out = {}
        for ins in gw.instruments.values():
            c = ins.contract
            if c.secType != "OPT":
                continue
            occ = occ_from_local_symbol(getattr(c, "localSymbol", "") or "")
            q = gw.quotes.get(c.conId) if hasattr(gw.quotes, "get") else None
            if occ in symbols and q:
                out[occ] = (q[-1].bid, q[-1].ask)
        return out

    return quotes


def gateway_open_asks(gw):
    """Stands in for the production fresh_open_ask filter: the fake's latest ask is treated
    as a realtime quote from the current connection (the filter has its own tests)."""
    quotes = gateway_quotes(gw)

    async def asks(symbols):
        return {s: q[1] for s, q in (await quotes(symbols)).items()}

    return asks


def widen_schedule(monkeypatch, start: date = date(2026, 1, 1)) -> None:
    monkeypatch.setattr(fees, "SCHEDULES", (replace(fees.SCHEDULES[0], effective=start),))


def ready_for_opens(monkeypatch, opts, gw, roots=("AAA",), *, fp: str = "fp0000") -> None:
    widen_schedule(monkeypatch)
    opts.quotes = gateway_quotes(gw)
    opts.open_asks = gateway_open_asks(gw)
    if not opts.account_fp():
        opts.account_fp = lambda: fp
    for root in roots:
        asyncio.run(opts.option_fee_bound(root, now=opts.clock()))


async def ready_for_opens_async(monkeypatch, opts, gw, roots=("AAA",), *, fp: str = "fp0000") -> None:
    """Same as ready_for_opens, from inside a running event loop."""
    widen_schedule(monkeypatch)
    opts.quotes = gateway_quotes(gw)
    opts.open_asks = gateway_open_asks(gw)
    if not opts.account_fp():
        opts.account_fp = lambda: fp
    for root in roots:
        await opts.option_fee_bound(root, now=opts.clock())
