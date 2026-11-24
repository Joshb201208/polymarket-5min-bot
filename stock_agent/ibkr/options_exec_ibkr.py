"""IbkrOptions: the options half of IbkrClient (attached with client.attach_options).

submit_raw_order (mleg / single-leg option bodies), exercise, do_not_exercise and
what_if. The client's require_write gate runs before any of these; this object adds
the option-specific guard (combos.check_option_body), the write-ahead id map and the
pinned account. It never sends a market order, a NonGuaranteed combo or a global cancel.
"""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from stock_agent.broker import BrokerError
from stock_agent.broker_protocol import WhatIfResult
from stock_agent.ibkr.combos import Quote, build_option_order, exercise_args
from stock_agent.ibkr.contracts import ConIdCache, occ_from_local_symbol
from stock_agent.ibkr.fills import UNSET_DOUBLE, FillJournal
from stock_agent.ibkr.orders_store import SqliteOrderStore

QuoteSource = Callable[[list[str]], Awaitable[Mapping[str, Quote]]]


def _dec(v: Any) -> Decimal | None:
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or abs(f) >= UNSET_DOUBLE / 2:
        return None
    try:
        return Decimal(str(v))
    except InvalidOperation:
        return None


class IbkrOptions:
    def __init__(self, ib: Any, *, account: str, client_id: int, store: SqliteOrderStore, journal: FillJournal,
                 cache: ConIdCache | None = None, quotes: QuoteSource | None = None,
                 to_order: Callable[[Any], Any] | None = None, clock: Callable[[], datetime] | None = None) -> None:
        self.ib = ib
        self.account = account
        self.client_id = int(client_id)
        self.store = store
        self.journal = journal
        self.cache = cache or ConIdCache()
        self.quotes = quotes
        self.to_order = to_order or (lambda trade: trade)
        self.clock = clock or (lambda: datetime.now(UTC))

    async def _quotes_for(self, body: Mapping[str, Any]) -> Mapping[str, Quote] | None:
        if self.quotes is None:
            return None
        syms = [str(lg.get("symbol")) for lg in body.get("legs") or []] or [str(body.get("symbol"))]
        try:
            return await self.quotes(syms)
        except Exception:  # the guard refuses when it needs quotes it cannot get
            return None

    async def submit_raw_order(self, body: dict[str, Any]) -> Any:
        cid = str(body.get("client_order_id") or "")
        if not cid:
            raise ValueError("client_order_id is required")
        if self.store.lookup(cid) is not None:
            raise BrokerError("guard", f"client_order_id {cid} was already sent; look it up instead",
                              method="submit_raw_order", path="ibkr")
        contract, order = await build_option_order(self.ib, self.cache, body, account=self.account,
                                                   quotes=await self._quotes_for(body))
        self.store.record_intent(cid, client_id=self.client_id, submitted_at=self.clock())  # write-ahead
        try:
            trade = self.ib.placeOrder(contract, order)
        except Exception as e:
            raise BrokerError("network", f"placeOrder failed: {type(e).__name__}", uncertain=True,
                              method="submit_raw_order", path="ibkr") from e
        o = getattr(trade, "order", order)
        self.store.record_ids(cid, order_id=getattr(o, "orderId", 0) or None, perm_id=getattr(o, "permId", 0) or None)
        return self.to_order(trade)

    async def _long_qty(self, symbol: str) -> int:
        for p in self.ib.positions(self.account) if callable(getattr(self.ib, "positions", None)) else []:
            c = getattr(p, "contract", None)
            if getattr(c, "secType", "") == "OPT" and occ_from_local_symbol(getattr(c, "localSymbol", "")) == symbol:
                return max(int(float(p.position)), 0)
        return 0

    async def _exercise(self, symbol: str, *, exercise: bool) -> None:
        qty = await self._long_qty(symbol)
        if qty <= 0:
            raise BrokerError("not_found", f"no long position in {symbol} to instruct", method="exercise",
                              path="ibkr")
        contract, action, n, account, override = exercise_args(symbol, qty, account=self.account, exercise=exercise)
        con = await self.cache.resolve(self.ib, [symbol])
        contract.conId = con[symbol]
        self.ib.exerciseOptions(contract, action, n, account, override)

    async def exercise(self, symbol: str) -> None:
        await self._exercise(symbol, exercise=True)

    async def do_not_exercise(self, symbol: str) -> None:
        await self._exercise(symbol, exercise=False)

    async def what_if(self, body: dict[str, Any]) -> WhatIfResult:
        """Margin/commission preview. Never transmits: whatIf is asserted on the order."""
        contract, order = await build_option_order(self.ib, self.cache, body, account=self.account,
                                                   quotes=await self._quotes_for(body))
        order.whatIf = True
        assert order.whatIf is True
        st = await self.ib.whatIfOrderAsync(contract, order)
        if st is None:
            raise BrokerError("bad_response", "no what-if answer", method="what_if", path="ibkr")
        return WhatIfResult(
            init_margin_change=_dec(getattr(st, "initMarginChange", None)),
            maint_margin_change=_dec(getattr(st, "maintMarginChange", None)),
            equity_with_loan_change=_dec(getattr(st, "equityWithLoanChange", None)),
            commission=_dec(getattr(st, "commission", None)),
            min_commission=_dec(getattr(st, "minCommission", None)),
            max_commission=_dec(getattr(st, "maxCommission", None)),
            warning=(getattr(st, "warningText", "") or None), at=self.clock(),
            currency=str(getattr(st, "commissionCurrency", "") or "USD"),
            init_margin_after=_dec(getattr(st, "initMarginAfter", None)),
            maint_margin_after=_dec(getattr(st, "maintMarginAfter", None)),
            equity_with_loan_after=_dec(getattr(st, "equityWithLoanAfter", None)))


__all__ = ["IbkrOptions"]
