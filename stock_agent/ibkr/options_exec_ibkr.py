"""IbkrOptions: the options half of IbkrClient (attached with client.attach_options).

submit_raw_order (mleg / single-leg option bodies), exercise, do_not_exercise and
what_if. The client's require_write gate runs before any of these; this object adds
the option-specific guard (combos.check_option_body), the write-ahead id map and the
pinned account. It never sends a market order, a NonGuaranteed combo or a global cancel.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation
from typing import Any

from stock_agent.broker import BrokerError
from stock_agent.broker_protocol import WhatIfResult
from stock_agent.ibkr import entry_fence
from stock_agent.ibkr.combos import Quote, build_option_order, exercise_args, option_route
from stock_agent.ibkr.contracts import ConIdCache, ContractError, occ_from_local_symbol, parse_occ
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
_OPTION_MULTIPLIER = Decimal(100)
OPEN_ASK_MAX_AGE_S = 30.0  # same standard as every other live-open quote (lead ruling)


def fresh_open_ask(snap: Mapping[str, Any] | None, *, now: datetime, connection_epoch: Any,
                   max_age_s: float = OPEN_ASK_MAX_AGE_S) -> Decimal | None:
    """The current ask of one option snapshot (options_data shape), or None unless it is a
    realtime OPRA quote (market data type 1, gateway clock, initial cache cleared) from the
    current connection and a live subscription, observed by the gateway within max_age_s.
    Delayed, frozen, unverified, aged or previous-connection quotes give None."""
    if not isinstance(snap, Mapping):
        return None
    meta = snap.get("ibkr_meta") or {}
    q = snap.get("latestQuote") or {}
    if (meta.get("grade") != "realtime" or meta.get("market_data_type") != 1
            or meta.get("quote_clock_source") != "ibkr_gateway" or meta.get("initial_cache_cleared") is not True
            or meta.get("exchange_observed_at") is not None):
        return None
    conn, sub = meta.get("connection_epoch"), meta.get("subscription_epoch")
    if type(conn) is not int or type(connection_epoch) is not int or conn != connection_epoch:
        return None
    if type(sub) is not int or sub < 0:
        return None
    try:
        at = datetime.fromisoformat(str(meta.get("ask_gateway_observed_at")))
        ask = Decimal(str(q.get("ap")))
    except (TypeError, ValueError, InvalidOperation):
        return None
    if at.tzinfo is None:
        return None
    age = (now - at).total_seconds()
    if not (-1.0 <= age <= max_age_s) or not ask.is_finite() or ask <= 0:
        return None
    return ask


def _ny_day(now: datetime) -> date:
    return (now if now.tzinfo else now.replace(tzinfo=UTC)).astimezone(_NY).date()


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



def option_preview_off() -> str | None:
    """Lead R2 (Friday ships Stage 1 only): ZERO order-shaped option socket calls. While the
    release cap is below stage 2, the what-if preview and the permission preview are hard
    off (no whatIfOrderAsync, no contract build); the permission stays pending.

    Risk on bca40e6 (3), lead: the hold-all-writes head has no exact-frame lifecycle for a
    what-if frame, so previews are OFF in this release at every stage."""
    if entry_fence.STAGE_CAP < 2:
        return f"option previews are off at release cap stage {entry_fence.STAGE_CAP}"
    return "option previews are not available in this release (hold-all-writes head)"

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
        # fee certification from the scan: root -> (per-contract bound, route, New York day)
        self._certified: dict[str, tuple[Decimal, str, date]] = {}
        # NEW opens only: symbol -> current ask meeting fresh_open_ask, or None. Unset = no
        # open passes the send-time fee check (exits use self.quotes, never this).
        self.open_asks: Callable[[list[str]], Awaitable[Mapping[str, Decimal | None]]] | None = None
        self._swept_fp: str | None = None
        self._cid_family: dict[str, str] = {}
        self._order_ctx: dict[int, tuple[str, str, str, str]] = {}  # orderId -> (cid, fp, epoch, family)
        # ambiguous preview: no new preview for that family until the next New York session day
        self._ambiguous: dict[tuple[str, str, str], date] = {}
        # the client's session gate, re-checked right at send (no await in between)
        self.require_write = require_write
        self.entry_gate: Callable[..., None] | None = None   # the client's final option-entry gate
        self.write_gate: Callable[[str], None] | None = None  # M5: every option write (stage < 3: none)
        # hold-all-writes: the client's write fence (durable re-read + SDK call under the mutex)
        self.send_fenced: Callable[..., Any] | None = None
        self._client: Any = None
        self.write_lock: Any = None                            # M1: the client's per-account write lock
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

    async def option_fee_bound(self, symbol: str, *, now: datetime) -> Decimal:
        """Per-contract fee bound for one leg (seam used by the desk's _broker_fee), and the
        certification send relies on.

        The route is the one the order will use (combos.option_route); the builder proves it
        per leg at preview and send or refuses the open. A SMART root additionally needs
        positive US stock/ETF evidence here, and a darkened route gives no bound at all, so
        the desk sees the fee as unknown and opens nothing there. The returned number is
        remembered per root and New York day; send stores exactly that number."""
        from stock_agent.ibkr.fees import option_fee_bound

        route = option_route(symbol)
        self._refuse_dark_route(route, "option_fee_bound")
        us_equity = False
        if route == "SMART":
            try:
                us_equity = await self.cache.us_equity_underlying(self.ib, symbol)
            except Exception:  # noqa: BLE001 - no evidence is not positive evidence
                us_equity = False
        bound = option_fee_bound(1, side="sell", now=now, symbol=symbol, route=route, us_equity_underlying=us_equity)
        self._certified[symbol] = (bound, route, _ny_day(now))
        return bound

    # ------------------------------------------------------------ fee-overrun route latch
    def option_route_state(self) -> dict[str, dict]:
        fp = self.account_fp()
        return self.store.dark_routes(fp) if fp else {}

    def _refuse_dark_route(self, route: str, method: str) -> None:
        """Opens only. Before the first open after a (re)start, journalled commissions are
        swept (a replay during the initial resync may predate the alert wiring), and a
        latched route whose alert was not yet delivered is alerted now."""
        fp = self.account_fp()
        if not fp:
            raise BrokerError("guard", "IBKR account is not known yet; option open refused", method=method, path="ibkr")
        if self._swept_fp != fp:
            self.sweep_option_fees()
            self._swept_fp = fp
        dark = self.store.dark_routes(fp)
        self._deliver_route_alerts(fp, dark)
        if route in dark:
            raise BrokerError("guard", f"IBKR {route} option route is dark after a fee overrun; open refused",
                              method=method, path="ibkr")

    def _open_refused(self, why: str) -> BrokerError:
        return BrokerError("guard", f"{why}; open refused (the next scan re-certifies)",
                           method="submit_raw_order", path="ibkr")

    async def _admitted_cap(self, contract: Any, body: Mapping[str, Any], *, guard: bool = True) -> float | None:
        """The per-contract fee ceiling stored with the intent and later compared with real
        commissions. A new open fails closed: it needs the scan's certification for this
        root, route and New York day, the same bound still in force now, a live schedule, and
        a current realtime ask on every sell leg (fresh_open_ask: current connection and
        subscription, gateway-observed within 30 s) whose proceeds stay inside the flat SEC
        reserve horizon. Exits (guard=False) are never refused here."""
        from stock_agent.ibkr.fees import option_fee_bound, sell_proceeds_cap

        legs = body.get("legs") or [{"symbol": body.get("symbol"), "side": body.get("side")}]
        sells = [str(lg.get("symbol")) for lg in legs if lg.get("side") == "sell"] if guard else []
        asks: Mapping[str, Any] = {}
        if sells:  # the only await: every date / schedule / cap check below runs after it
            if self.open_asks is None:
                raise self._open_refused("a sell leg has no current ask")
            try:
                asks = await self.open_asks(sells) or {}
            except Exception:  # noqa: BLE001 - no proof of a current ask
                asks = {}
        now = self.clock()
        try:
            root = parse_occ(str(legs[0].get("symbol"))).root
        except (ContractError, ValueError):
            if guard:
                raise self._open_refused("option root could not be priced") from None
            return None
        route = str(contract.exchange)
        cert = self._certified.get(root)
        if not guard:  # exits: best-effort cap for the post-fill check, never a refusal
            if cert is not None and cert[1] == route:
                return float(cert[0])
            try:
                return float(option_fee_bound(1, side="sell", now=now, symbol=root, route=route,
                                              us_equity_underlying=route == "SMART"))
            except (BrokerError, ValueError):
                return None
        if cert is None:
            raise self._open_refused(f"no fee certification for {root}")
        cap, cert_route, day = cert
        if cert_route != route or day != _ny_day(now):
            raise self._open_refused(f"fee certification for {root} is for another route or day")
        try:
            in_force = option_fee_bound(1, side="sell", now=now, symbol=root, route=route,
                                        us_equity_underlying=route == "SMART")
            horizon = sell_proceeds_cap(now)
        except (BrokerError, ValueError):
            raise self._open_refused("no IBKR option fee schedule in force") from None
        if in_force != cap:  # never grow (or quietly change) the certified number at send
            raise self._open_refused(f"fee bound for {root} changed since certification")
        for sym in sells:
            try:
                a = Decimal(str(asks.get(sym)))
            except (InvalidOperation, ValueError):
                a = Decimal("NaN")
            if not a.is_finite() or a <= 0:
                raise self._open_refused("a sell leg has no current ask")
            # standard 100 multiplier: proved per leg for SMART (combos._us_equity_option);
            # XSP and SPY carry 100 (contracts.INDEX_OPTIONS / listed SPY options)
            if a * _OPTION_MULTIPLIER > horizon:
                raise self._open_refused("sell-leg proceeds exceed the fee reserve horizon")
        return float(cap)

    def on_commission(self, report: Any) -> None:
        """After a commission report is journalled, check that execution's order leg."""
        cohort = self.journal.fee_cohort_of(str(getattr(report, "execId", "") or ""))
        if cohort is not None:
            self._check_fee_cohort(*cohort)

    def sweep_option_fees(self) -> int:
        """Re-check every journalled option leg of ours (replays seen before the account,
        epoch or alert wiring were ready). Returns the number of routes newly latched."""
        n = 0
        for ref, con_id in self.journal.fee_cohorts():
            n += int(self._check_fee_cohort(ref, con_id))
        return n

    def _check_fee_cohort(self, order_ref: str, con_id: int) -> bool:
        """Compare our option leg's real USD fees with the ceiling stored at send, per
        execution (fee > cap x shares) and summed per order and contract (sum > cap x qty).
        Exact decimal comparison, no tolerance: commissions are reported to the cent or
        finer and the cap already includes GST. Unset, zero or non-USD fees never trigger.
        Above it: darken that route for new opens (durable per account) and alert once."""
        rec = self.store.lookup(order_ref)
        if rec is None or rec.fee_cap is None or not rec.route or rec.client_id != self.client_id:
            return False
        rows = self.journal.fee_rows(order_ref, con_id, client_id=self.client_id)
        if rec.perm_id:
            rows = [r for r in rows if r["perm_id"] in (0, rec.perm_id)]
        cap = Decimal(str(rec.fee_cap))
        known = []
        for r in rows:
            try:
                fee = Decimal(str(r["commission"]))
            except (InvalidOperation, ValueError):
                continue
            if fee.is_finite() and fee > 0 and (r["currency"] or "").upper() == "USD" and r["shares"] > 0:
                known.append((fee, Decimal(str(r["shares"]))))
        worst = max((f / q for f, q in known if f > cap * q), default=None)
        total = sum((f for f, _ in known), Decimal(0))
        qty = sum((q for _, q in known), Decimal(0))
        avg_over = qty > 0 and total > cap * qty
        if worst is None and not avg_over:
            return False
        fp = self.account_fp()
        if not fp:
            self._swept_fp = None  # deferred: the next open-side call sweeps the journal again
            return False
        rate = (worst if worst is not None else total / qty).quantize(Decimal("0.0001"))
        what = "a fill" if worst is not None else "the order's fills on average"
        reason = f"{order_ref}: {what} at {rate} per contract above the certified {cap}"
        new = self.store.latch_route_dark(fp, rec.route, reason=reason[:200], at=self.clock(),
                                          epoch_id=self.epoch_id())
        self._deliver_route_alerts(fp, self.store.dark_routes(fp))
        return new

    def _deliver_route_alerts(self, fp: str, dark: Mapping[str, dict]) -> None:
        for route, row in dark.items():
            if row.get("alerted") or self.on_permission_dark is None:
                continue
            try:
                delivered = self.on_permission_dark(
                    f"route_{route}", f"IBKR {route} option fees above the ceiling",
                    f"A real option commission came in above the ceiling the order was certified under "
                    f"(USD; {row.get('reason')}). New option opens routed {route} are paused until the fee "
                    "ceiling is reviewed. Exits and stops are not affected.")
            except Exception:  # an alert failure never undoes the latch; retried next time
                continue
            if delivered is not False:
                self.store.mark_route_alerted(fp, route)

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
        if why := option_preview_off():           # lead R2: no order-shaped socket call at Stage 1
            return PENDING, 0, why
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
    def _lock(self) -> Any:
        return self.write_lock if self.write_lock is not None else contextlib.nullcontext()

    async def submit_raw_order(self, body: dict[str, Any], *, risk_reducing: bool = False) -> Any:
        async with self._lock():
            trade, order, cid, fp, epoch, family = await self._send_raw(body, risk_reducing=risk_reducing)
        return await self._after_send(trade, order, cid, fp, epoch, family)

    async def _send_raw(self, body: dict[str, Any], *, risk_reducing: bool) -> Any:
        if self.write_gate is not None:
            self.write_gate("submit_raw_order")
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
        quotes = await self._quotes_for(body)
        contract, order = await build_option_order(self.ib, self.cache, body, account=self.account,
                                                   quotes=quotes, risk_reducing=risk_reducing)
        cap = await self._admitted_cap(contract, body, guard=not risk_reducing)
        if self.require_write is not None:  # final gate: nothing awaited between here and the send
            self.require_write("submit_raw_order", risk_reducing=risk_reducing)
        if not risk_reducing:  # a late 201 may have landed during the awaits above
            if self.entry_gate is not None:   # R4 option round trips / F6 stage, no await
                legs = body.get("legs") or [body]
                self.entry_gate("submit_raw_order", [str(lg.get("symbol") or "") for lg in legs])
            fp2, epoch2 = self.account_fp() or "", self.epoch_id() or ""
            if (fp2, epoch2) != (fp, epoch) or (fp2 and epoch2 and self._is_dark(family, fp2, epoch2)):
                raise BrokerError("guard", f"IBKR options permission changed for {family}; open refused",
                                  method="submit_raw_order", path="ibkr")
            self._refuse_dark_route(str(contract.exchange), "submit_raw_order")
        if self.write_gate is not None:  # M5, no await before the send
            self.write_gate("submit_raw_order")
        self.store.record_intent(cid, client_id=self.client_id, submitted_at=self.clock(),  # write-ahead
                                 qty=float(order.totalQuantity), fee_cap=cap, route=str(contract.exchange))
        reserve = getattr(self.store, "reserve_intent", None)
        if reserve is not None:  # M9a: a durable zero-cost marker, so a downgrade to stage 1-2
            try:                 # cannot happen while this option send is unresolved
                reserve(cid, Decimal(0), Decimal(0), at=self.clock())
            except Exception as e:  # noqa: BLE001 - write failure = no send
                raise BrokerError("guard", f"IBKR option intent not saved ({type(e).__name__}); not sent",
                                  method="submit_raw_order", path="ibkr") from e
        if self.write_gate is not None:  # risk (3): the final socket gate after the durable save
            self.write_gate("submit_raw_order", risk_reducing=risk_reducing)
        try:
            trade = self._fenced("submit_raw_order", self.ib.placeOrder, contract, order,
                                 token=self._order_token(contract, order))
        except BrokerError:
            raise
        except Exception as e:
            raise BrokerError("network", f"placeOrder failed: {type(e).__name__}", uncertain=True,
                              method="submit_raw_order", path="ibkr") from e
        return trade, order, cid, fp, epoch, family

    async def _after_send(self, trade: Any, order: Any, cid: str, fp: str, epoch: str, family: str) -> Any:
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
        """Class sweep on 3179d2b: exactly one finite row of this option, or no row; a
        non-finite quantity or a duplicate row is unknown (raised), never the first row."""
        found: list[float] = []
        for p in self.ib.positions(self.account) if callable(getattr(self.ib, "positions", None)) else []:
            c = getattr(p, "contract", None)
            if getattr(c, "secType", "") == "OPT" and occ_from_local_symbol(getattr(c, "localSymbol", "")) == symbol:
                try:
                    q = float(p.position)
                except (TypeError, ValueError):
                    q = math.nan
                found.append(q)
        if len(found) > 1 or (found and (not math.isfinite(found[0]) or abs(found[0]) >= UNSET_DOUBLE)):
            raise BrokerError("uncertain", f"IBKR position of {symbol} is not one finite row; not sent",
                              path="ibkr:positions")
        return max(int(found[0]), 0) if found else 0

    async def _exercise(self, symbol: str, *, exercise: bool) -> None:
        async with self._lock():
            await self._exercise_locked(symbol, exercise=exercise)

    async def _exercise_locked(self, symbol: str, *, exercise: bool) -> None:
        if self.write_gate is not None:
            self.write_gate("exercise")
        qty = await self._long_qty(symbol)
        if qty <= 0:
            raise BrokerError("not_found", f"no long position in {symbol} to instruct", method="exercise",
                              path="ibkr")
        contract, action, n, account, override = exercise_args(symbol, qty, account=self.account, exercise=exercise)
        con = await self.cache.resolve(self.ib, [symbol])
        contract.conId = con[symbol]
        if self.write_gate is not None:  # M5 / risk (3): the final gate, no await before the instruction
            self.write_gate("exercise", risk_reducing=False)
        self._fenced("exercise", self.ib.exerciseOptions, contract, action, n, account, override,
                     token=self._exercise_token(contract, action, n, account, override))

    def _order_token(self, contract: Any, order: Any) -> dict[str, Any]:
        return {"msg": 3, "spec": ("placeOrder", contract, order)}      # rendered exactly at the fence

    @staticmethod
    def _exercise_token(contract: Any, action: Any, qty: Any, account: Any, override: Any) -> dict[str, Any]:
        return {"msg": 21, "spec": ("exerciseOptions", contract, action, qty, account, override)}

    def _fenced(self, op: str, fn: Callable[..., Any], *args: Any, token: dict[str, Any] | None = None) -> Any:
        """Through the client's write fence (wired by ``make_options_execution`` for every
        production client; a test-built standalone executor has no client and only the
        wire fence of a real SDK)."""
        if self.send_fenced is None:
            return fn(*args)
        return self.send_fenced(op, fn, *args, token=token)

    async def exercise(self, symbol: str) -> None:
        await self._exercise(symbol, exercise=True)

    async def do_not_exercise(self, symbol: str) -> None:
        await self._exercise(symbol, exercise=False)

    async def what_if(self, body: dict[str, Any]) -> WhatIfResult:
        """Margin/commission preview. Never transmits: whatIf is asserted on the order."""
        if why := option_preview_off():           # lead R2: refused before any build or socket call
            raise BrokerError("guard", f"{why}; not sent", method="what_if", path="ibkr")
        contract, order = await build_option_order(self.ib, self.cache, body, account=self.account,
                                                   quotes=await self._quotes_for(body))
        self._refuse_dark_route(str(contract.exchange), "what_if")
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
    opts.entry_gate = getattr(client, "_option_entry_gate", None)
    opts.write_gate = getattr(client, "_option_write_gate", None)
    opts.send_fenced = getattr(client, "_send_fenced", None)
    opts._client = client
    opts.write_lock = getattr(client, "_write_lock", None)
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

        async def _open_asks(symbols: list[str]) -> Mapping[str, Decimal | None]:
            snaps = await data.get_option_snapshots(symbols)
            now = opts.clock()
            gen = getattr(client, "connection_generation", None)
            return {sym: fresh_open_ask(snap, now=now, connection_epoch=gen) for sym, snap in (snaps or {}).items()}

        opts.open_asks = _open_asks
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

    def dark(family: str, title: str, text: str) -> bool:
        cb = getattr(client, "on_option_permission_dark", None)
        if cb is None:
            return False  # not wired yet (before the scheduler binds): kept pending
        cb(family, title, text)
        return True

    opts.on_permission_dark = dark
    ev = getattr(client.ib, "errorEvent", None)
    if ev is not None:
        ev += opts.on_ib_error


__all__ = ["IbkrOptions", "attach_ibkr_options", "fresh_open_ask"]
