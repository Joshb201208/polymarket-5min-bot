"""IbkrOptions: the options half of IbkrClient (attached with client.attach_options).

submit_raw_order (mleg / single-leg option bodies), exercise, do_not_exercise and
what_if. The client's require_write gate runs before any of these; this object adds
the option-specific guard (combos.check_option_body), the write-ahead id map and the
pinned account. It never sends a market order, a NonGuaranteed combo or a global cancel.
"""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation
from typing import Any

from stock_agent.broker import BrokerError
from stock_agent.broker_protocol import WhatIfResult
from stock_agent.ibkr.combos import Quote, build_option_order, exercise_args
from stock_agent.ibkr.contracts import ConIdCache, occ_from_local_symbol
from stock_agent.ibkr.fills import UNSET_DOUBLE, FillJournal
from stock_agent.ibkr.mapping import last_error
from stock_agent.ibkr.orders_store import SqliteOrderStore

QuoteSource = Callable[[list[str]], Awaitable[Mapping[str, Quote]]]

_NY = ZoneInfo("America/New_York")
PERMITTED, DENIED, PENDING = "permitted", "denied", "pending"
ALL_FAMILIES = "*"
# Error 201 "Order rejected - reason:..." with a trading-permission reason (IBKR message codes,
# https://interactivebrokers.github.io/tws-api/message_codes.html). Anything else
# is ambiguous and grants nothing.
PERMISSION_CODES = frozenset({201})
_LADDER_SUFFIX = re.compile(r"-\d+$")


def is_permission_error(code: Any, message: Any) -> bool:
    try:
        c = int(code)
    except (TypeError, ValueError):
        return False
    return c in PERMISSION_CODES and "permission" in str(message or "").lower()


def permission_alert(family: str) -> tuple[str, str, str]:
    """(key, title, body) of the one plain alert when a family turns dark."""
    fam = "all option opens" if family == ALL_FAMILIES else family
    return (f"ibkr_option_permission:{family}", f"IBKR options permission needed: {fam}",
            f"IBKR refused {fam} for trading permissions. New {fam} opens stay off; exits are not "
            "affected. In Client Portal, check Settings > Account Settings > Trading Permissions "
            "(options, and the options level this structure needs) and request it; then record the "
            "new attested options level.")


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
    def __init__(self, ib: Any, *, account: str | Callable[[], str], client_id: int, store: SqliteOrderStore, journal: FillJournal,
                 cache: ConIdCache | None = None, quotes: QuoteSource | None = None,
                 to_order: Callable[[Any], Any] | None = None, clock: Callable[[], datetime] | None = None,
                 require_write: Callable[..., None] | None = None,
                 await_ack: Callable[[Any, str], Awaitable[Any]] | None = None) -> None:
        self.ib = ib
        self._account = account
        self.client_id = int(client_id)
        self.store = store
        self.journal = journal
        self.cache = cache or ConIdCache()
        self.quotes = quotes
        self.to_order = to_order or (lambda trade: trade)
        self.clock = clock or (lambda: datetime.now(UTC))
        self.data: Any = None
        # options permission seam (lead ruling): attested level + negative-only what-if latch
        self.account_fp: Callable[[], str | None] = lambda: None
        self.epoch_id: Callable[[], str | None] = lambda: None
        self.attested_level: Callable[[str, str], int | None] = lambda epoch, fp: None
        self.on_permission_dark: Callable[[str, str, str], None] | None = None
        self.what_if_timeout_s = 10.0
        self._cid_family: dict[str, str] = {}
        self._order_ctx: dict[int, tuple[str, str, str, str]] = {}  # orderId -> (cid, fp, epoch, family)
        # ambiguous preview: no new preview for that family until the next New York session day
        self._ambiguous: dict[tuple[str, str, str], date] = {}
        # the client's session gate, re-checked right at send (no await in between)
        self.require_write = require_write
        # the client's ack wait: learns the permId into the shared id map (B4)
        self.await_ack = await_ack

    async def get_option_contracts(self, underlying: str, **kw: Any) -> list[dict]:
        if self.data is None:
            raise BrokerError("rejected", "IBKR options data is not installed", path="ibkr:get_option_contracts")
        return await self.data.get_option_contracts(underlying, **kw)

    async def get_option_snapshots(self, symbols: list[str], *, feed: str | None = None) -> dict[str, dict]:
        if self.data is None:
            raise BrokerError("rejected", "IBKR options data is not installed", path="ibkr:get_option_snapshots")
        return await self.data.get_option_snapshots(symbols, feed=feed)

    def option_fee_bound(self, symbol: str, *, now: datetime) -> Decimal:
        """Per-contract fee bound for one leg (seam used by the desk's _broker_fee)."""
        from stock_agent.ibkr.fees import option_fee_bound

        return option_fee_bound(1, side="sell", now=now)

    @property
    def account(self) -> str:
        a = self._account() if callable(self._account) else self._account
        return str(a or "")

    async def _quotes_for(self, body: Mapping[str, Any]) -> Mapping[str, Quote] | None:
        if self.quotes is None:
            return None
        syms = [str(lg.get("symbol")) for lg in body.get("legs") or []] or [str(body.get("symbol"))]
        try:
            return await self.quotes(syms)
        except Exception:  # the guard refuses when it needs quotes it cannot get
            return None

    # ------------------------------------------------------------ permission seam
    def register_option_family(self, client_order_id: str, family: str) -> None:
        """Registration only: ties a client order id (ladder rungs -1, -2 included) to a family."""
        self._cid_family[_LADDER_SUFFIX.sub("", str(client_order_id))] = str(family)

    def family_of(self, client_order_id: str) -> str:
        cid = str(client_order_id)
        return self._cid_family.get(cid) or self._cid_family.get(_LADDER_SUFFIX.sub("", cid)) or ALL_FAMILIES

    def option_permission_state(self, *, epoch_id: str | None = None) -> dict[str, dict]:
        fp, epoch = self.account_fp(), epoch_id or self.epoch_id()
        return self.store.dark_families(fp, epoch) if fp and epoch else {}

    def latch_dark(self, family: str, *, code: int, reason: str, account_fp: str | None = None,
                   epoch_id: str | None = None) -> bool:
        fp, epoch = account_fp or self.account_fp(), epoch_id or self.epoch_id()
        if not fp or not epoch:
            return False
        new = self.store.latch_dark(fp, epoch, family, code=code, reason=str(reason)[:200], at=self.clock())
        if new and self.on_permission_dark is not None:
            _key, title, text = permission_alert(family)
            try:
                self.on_permission_dark(family, title, text)
            except Exception:  # an alert failure never undoes the latch
                pass
        return new

    def _is_dark(self, family: str, fp: str, epoch: str) -> bool:
        dark = self.store.dark_families(fp, epoch)
        return family in dark or ALL_FAMILIES in dark

    async def option_open_permission(self, family: str, *, minimum_level: int, body: dict[str, Any] | None = None,
                                     epoch_id: str | None = None) -> str:
        """permitted | denied | pending for a new open of `family`. The attested level grants;
        the what-if preview (body) can only deny. Exits are never gated here."""
        fp, epoch = self.account_fp(), epoch_id or self.epoch_id()
        if not fp or not epoch:
            return PENDING
        if self._is_dark(family, fp, epoch):
            return DENIED
        level = self.attested_level(epoch, fp)
        if level is None:
            return PENDING
        if int(level) < int(minimum_level):
            return DENIED
        if body is None:
            return PERMITTED
        key, today = (fp, epoch, family), self.clock().astimezone(_NY).date()
        if self._ambiguous.get(key) == today:
            return PENDING
        if body.get("client_order_id"):
            self.register_option_family(str(body["client_order_id"]), family)
        try:
            verdict, code, msg = await self._what_if_permission(body)
        except asyncio.CancelledError:  # the desk's tighter timeout: still one preview per session day
            self._ambiguous[key] = today
            raise
        if verdict == DENIED:
            self.latch_dark(family, code=code, reason=msg, account_fp=fp, epoch_id=epoch)
            return DENIED
        if verdict == PENDING:
            self._ambiguous[key] = today
            return PENDING
        self._ambiguous.pop(key, None)
        return PERMITTED

    async def _what_if_permission(self, body: dict[str, Any]) -> tuple[str, int, str]:
        try:
            contract, order = await build_option_order(self.ib, self.cache, body, account=self.account,
                                                       quotes=await self._quotes_for(body))
        except Exception:
            return PENDING, 0, "preview could not be built"
        order.whatIf = True
        assert order.whatIf is True
        errors: list[tuple[int, str]] = []

        def on_error(req_id: Any, code: Any, msg: Any, err_contract: Any = None, *_: Any) -> None:
            if err_contract is None or err_contract is contract or err_contract == contract:
                errors.append((int(code), str(msg)))

        ev = getattr(self.ib, "errorEvent", None)
        if ev is not None:
            ev += on_error
        try:
            st = await asyncio.wait_for(self.ib.whatIfOrderAsync(contract, order), timeout=self.what_if_timeout_s)
        except TimeoutError:
            return PENDING, 0, "preview timed out"
        except Exception as e:  # RequestError when RaiseRequestErrors is set
            code, msg = getattr(e, "code", 0), getattr(e, "message", str(e))
            if is_permission_error(code, msg):
                return DENIED, int(code), str(msg)
            return PENDING, int(code or 0), "preview error"
        finally:
            if ev is not None:
                ev -= on_error
        for code, msg in errors:
            if is_permission_error(code, msg):
                return DENIED, code, msg
        if not st or errors:
            return PENDING, errors[0][0] if errors else 0, "preview ambiguous"
        return PERMITTED, 0, ""

    def on_ib_error(self, req_id: Any, code: Any, msg: Any, *_: Any) -> None:
        """Late async 201 on one of our option orders: latch the family captured at send."""
        try:
            ctx = self._order_ctx.get(int(req_id))
        except (TypeError, ValueError):
            return
        if ctx is not None and is_permission_error(code, msg):
            _cid, fp, epoch, family = ctx
            self.latch_dark(family, code=int(code), reason=str(msg), account_fp=fp, epoch_id=epoch)

    # ------------------------------------------------------------ writes
    async def submit_raw_order(self, body: dict[str, Any], *, risk_reducing: bool = False) -> Any:
        cid = str(body.get("client_order_id") or "")
        if not cid:
            raise ValueError("client_order_id is required")
        family = self.family_of(cid)
        fp, epoch = self.account_fp() or "", self.epoch_id() or ""
        if not risk_reducing and fp and epoch and self._is_dark(family, fp, epoch):
            raise BrokerError("guard", f"IBKR options permission is dark for {family}; open refused",
                              method="submit_raw_order", path="ibkr")
        if self.store.lookup(cid) is not None:
            raise BrokerError("guard", f"client_order_id {cid} was already sent; look it up instead",
                              method="submit_raw_order", path="ibkr")
        contract, order = await build_option_order(self.ib, self.cache, body, account=self.account,
                                                   quotes=await self._quotes_for(body))
        if self.require_write is not None:  # final gate: nothing awaited between here and the send
            self.require_write("submit_raw_order", risk_reducing=risk_reducing)
        if not risk_reducing:  # a late 201 may have landed during the awaits above
            fp2, epoch2 = self.account_fp() or "", self.epoch_id() or ""
            if (fp2, epoch2) != (fp, epoch) or (fp2 and epoch2 and self._is_dark(family, fp2, epoch2)):
                raise BrokerError("guard", f"IBKR options permission changed for {family}; open refused",
                                  method="submit_raw_order", path="ibkr")
        self.store.record_intent(cid, client_id=self.client_id, submitted_at=self.clock(),  # write-ahead
                                 qty=float(order.totalQuantity))
        try:
            trade = self.ib.placeOrder(contract, order)
        except Exception as e:
            raise BrokerError("network", f"placeOrder failed: {type(e).__name__}", uncertain=True,
                              method="submit_raw_order", path="ibkr") from e
        o = getattr(trade, "order", order)
        self.store.record_ids(cid, order_id=getattr(o, "orderId", 0) or None, perm_id=getattr(o, "permId", 0) or None)
        if getattr(o, "orderId", 0):
            self._order_ctx[int(o.orderId)] = (cid, fp, epoch, family)
        err = last_error(trade)  # a synchronous rejection lands in the trade log
        if err is not None and is_permission_error(*err):
            self.latch_dark(family, code=err[0], reason=err[1], account_fp=fp or None, epoch_id=epoch or None)
        if self.await_ack is None:
            return self.to_order(trade)
        try:
            return await self.await_ack(trade, cid)
        except BrokerError as e:
            if is_permission_error(e.code, e.message):
                self.latch_dark(family, code=int(e.code or 201), reason=e.message, account_fp=fp or None,
                                epoch_id=epoch or None)
            raise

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


def attach_ibkr_options(client: Any) -> IbkrOptions:
    """Build IbkrOptions over an IbkrClient's connection and stores and attach it.
    Option data (contracts/snapshots) comes from news_data's IbkrOptionsData when
    installed; until then those two calls refuse plainly."""
    opts = IbkrOptions(client.ib, account=lambda: client.account, client_id=client.settings.client_id,
                       store=client.orders, journal=client.fills, to_order=client._view,
                       require_write=getattr(getattr(client, "session", None), "require_write", None), await_ack=getattr(client, "_await_ack", None),
                       clock=(lambda: client.now()) if hasattr(client, "now") else None)
    try:  # news_data's neutral factory (notes/ibkr/options_data.md)
        from stock_agent.options_native_data import make_options_data  # type: ignore[import-not-found]
    except ImportError:
        data = None
    else:
        data = make_options_data(client.config, client)
    if data is not None:
        opts.data = data

        async def _quotes(symbols: list[str]) -> Mapping[str, Quote]:
            snaps = await data.get_option_snapshots(symbols)
            out: dict[str, Quote] = {}
            for sym, snap in (snaps or {}).items():
                q = (snap or {}).get("latestQuote") or {}
                out[sym] = (q.get("bp"), q.get("ap"))
            return out

        opts.quotes = _quotes
    _wire_permission(client, opts)
    client.attach_options(opts)
    return opts


def _wire_permission(client: Any, opts: IbkrOptions) -> None:
    opts.account_fp = lambda: getattr(client, "account_fingerprint", None)
    opts.epoch_id = lambda: getattr(client, "book_epoch_id", None)

    def attested(epoch: str, fp: str) -> int | None:
        try:
            from stock_agent.ibkr.settings import resolve_ibkr_options_level  # security_config
        except ImportError:
            return None
        try:
            att = resolve_ibkr_options_level(client.config, epoch_id=epoch, broker_account_fp=fp)
        except Exception:
            return None
        return att.effective_level if getattr(att, "valid", False) else None

    opts.attested_level = attested

    def dark(family: str, title: str, text: str) -> None:
        cb = getattr(client, "on_option_permission_dark", None)
        if cb is not None:
            cb(family, title, text)

    opts.on_permission_dark = dark
    ev = getattr(client.ib, "errorEvent", None)
    if ev is not None:
        ev += opts.on_ib_error


__all__ = ["IbkrOptions", "attach_ibkr_options"]
