"""Order execution: the only module that turns intents into broker orders.

Rules this module enforces (DECISIONS A1, A3, A6, A8, B2, B3):

* Long only. A sell is always ``sell_to_close`` for at most the whole free
  shares the broker reports right now (``qty_available`` after our own stop
  has been cancelled and the cancel confirmed). A short found at the broker
  is bought back (``cover_short``), never added to.
* One protective order per long: a broker GTC stop for the whole coverable
  quantity, placed after a confirmed fill. There is no software duplicate
  sell. Stops are renewed before Alpaca's 90-day GTC expiry and re-placed if
  the broker cancels them (corporate actions).
* Entries are marketable limit DAY orders, not before open+5 min and not in
  the last 10 min (``MarketCalendar.market_gate``). Fills are confirmed by
  polling; an unfilled remainder is cancelled and the cancel confirmed.
* Every order carries a client_order_id written to the ledger before the HTTP
  call; after any ambiguous failure the order is looked up by that id.
* Any failure is loud (alert) and leaves the intent in a state that blocks a
  duplicate submission.
"""

from __future__ import annotations

import hashlib
import inspect
import asyncio
import time as _time
import contextlib
import contextvars
import logging
import math
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Iterable
from zoneinfo import ZoneInfo

from stock_agent.broker import AlpacaClient, BrokerError, BrokerOrder, BrokerPosition, OrderRequest, round_price
from stock_agent.broker_protocol import ALPACA_CAPABILITIES
from stock_agent.config import Config, conviction_setting, is_starter, sizing_grade
from stock_agent.trial_metrics import primary_evidence_flags
from stock_agent.probe_policy import (
    PROBE_STOP_NOT_EXECUTED,
    PROBE_STOP_UNVERIFIED,
    StopNotListed,
    probe_q7b_page,
    probe_stop_cid,
)
from stock_agent.ledger import (
    IntentStatus, LedgerError, NewIntent, NewStockEntryRefused, OrderIntent, ThesisRecord, ThesisRole, TopUpAlreadyToday,
)

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
# unit P: the probe ref while (and only while) its own fill-protection lane runs
_PROBE_STOP_LANE: contextvars.ContextVar[str | None] = contextvars.ContextVar("probe_stop_lane", default=None)
# risk on bca40e6 (6): the exact stop price the engine granted the lane (rounded once, here)
_PROBE_STOP_GRANT: contextvars.ContextVar[float | None] = contextvars.ContextVar("probe_stop_grant", default=None)
_OCC_LEN = 15  # option symbols are longer than any equity ticker plus date/strike




@dataclass(frozen=True)
class ExecSettings:
    """Execution defaults. These are what run; nothing needs an env var."""

    buy_limit_offset_pct: float = 0.005     # marketable limit: ask * (1 + offset)
    sell_limit_offset_pct: float = 0.005    # marketable limit: bid * (1 - offset)
    max_price_drift_pct: float = 0.03       # skip a buy if price ran this far above the analysed price
    fill_wait_seconds: float = 120.0
    fill_poll_seconds: float = 2.0
    cancel_confirm_seconds: float = 30.0
    stop_renew_days: int = 7                # renew GTC stops this close to their expiry
    # Capped by the broker's capabilities.gtc_life_days (Alpaca 90; IBKR 80 per I23),
    # stops renewed stop_renew_days before the effective expiry.
    gtc_life_days: int = 90                 # Alpaca cancels GTC orders after 90 days
    gap_exit_after_minutes: float = 5.0     # a long at/below its stop this long in session -> hard-stop exit
    max_model_exits_per_session: int = 4    # A8; hard stops / covers / normalise are uncapped
    uncapped_exit_rules: frozenset[str] = frozenset({"hard_stop", "cover_short", "normalise", "assignment",
                                                     "risk_limit", "margin_buffer"})


@dataclass
class ExecResult:
    intent_id: str | None
    symbol: str
    status: IntentStatus
    filled_qty: float = 0.0
    avg_price: float | None = None
    reason: str = ""
    order_id: str | None = None
    code: str = ""  # machine-readable skip/hold reason for the entry funnel (A14d)


@dataclass
class ProtectionReport:
    placed: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    renewed: list[str] = field(default_factory=list)
    cancelled_extra: list[str] = field(default_factory=list)
    uncoverable: list[str] = field(default_factory=list)
    breached: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    watch_only: list[str] = field(default_factory=list)       # I22: not the bot's; never touched
    needs_write: list[str] = field(default_factory=list)      # I19: a stop change is due but writes are off
    gap_exits: list[str] = field(default_factory=list)        # stop not filled after a gap at the open


@dataclass
class NormaliseStatus:
    state: str          # planned | waiting | running | done | failed
    detail: str = ""
    steps: list[str] = field(default_factory=list)


@dataclass
class MonitorReport:
    normalise: NormaliseStatus | None = None
    covered: list[str] = field(default_factory=list)
    protection: ProtectionReport | None = None
    executed: list[ExecResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class ExecutionError(Exception):
    pass


def _reason_of(e: BaseException) -> str:
    """Security S-B2-1 (df08ece): the only exception text that may reach a hold reason or a
    page. Controlled reason text only for ExecutionError, or a BrokerError of kind "guard"
    with no OSError cause; anything else is its type name only (the raw detail goes to the
    server-only log)."""
    if isinstance(e, ExecutionError) or (
            isinstance(e, BrokerError) and getattr(e, "kind", None) == "guard"
            and not isinstance(e.__cause__, OSError) and not isinstance(e.__context__, OSError)):
        return str(e)
    logger.error("probe failure detail (server-only): %s: %s", type(e).__name__, e)
    return type(e).__name__


# risk on B6 (4): the full incident identity of the probe page being sent, handed to an
# alert sink that accepts ``incident=`` (the production Scheduler path); unset = none
_PAGE_INCIDENT: contextvars.ContextVar[Any] = contextvars.ContextVar("probe_page_incident", default=None)


def _accepts_incident(fn: Any) -> bool:
    try:
        ps = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "incident" and p.kind in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD) for p in ps)


def _page_reason(e: BaseException) -> str:
    """Security S-B3-1d: the only exception text an alert page interpolates: _reason_of
    (controlled text or the type name; raw detail to the server-only log), then the page
    filter (paths, orderId / permId / execId tokens, 5+ digit numbers, account ids)."""
    from stock_agent.logging_setup import PAGE_WITHHELD, page_safe_text
    out = page_safe_text(_reason_of(e))
    if out.strip() and out != PAGE_WITHHELD:
        return out
    # risk on B6 (3): never an empty (or withheld-only) body: the exception class name
    name = page_safe_text(type(e).__name__, 80)
    return name if name.strip() and name != PAGE_WITHHELD else PAGE_WITHHELD


class _ProbeFillContradiction(ExecutionError):
    """The probe's fill quantity / status / own evidence is contradictory or incomplete."""


class _ProbeFillPriceMismatch(ExecutionError):
    """A trusted one-share fill whose broker price is not exactly its own execution's."""

    def __init__(self, msg: str, *, raw: dict[str, Any]) -> None:
        super().__init__(msg)
        self.raw = raw          # private incident record only (never alerts)


def _f(x: Any) -> float:
    return float(x) if x is not None else 0.0


def _is_option(symbol: str) -> bool:
    return len(symbol) >= _OCC_LEN and any(c.isdigit() for c in symbol)


def _D(x: Any) -> Decimal:
    return Decimal(repr(float(x or 0)))


def _is_own(o: Any) -> bool:
    """Orders this bot placed carry its `sa-` client order id prefix."""
    return str(getattr(o, "client_order_id", "") or "").startswith("sa-")


def _floor(x: Any) -> int:
    from decimal import ROUND_FLOOR

    return int(_D(x).to_integral_value(rounding=ROUND_FLOOR))


def _hash8(*parts: Any) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:8]


class ExecutionEngine:
    NORMALISE_KEY = "exec.normalise"

    def __init__(
        self,
        broker: AlpacaClient,
        ledger: Any,
        risk: Any,
        calendar: Any,
        prices: Any = None,
        *,
        alert: Callable[..., Any] | None = None,
        options: Any = None,
        bars: Callable[[str], Awaitable[Any]] | None = None,
        controls: Callable[[], Any] | None = None,
        market_gate: Callable[..., Awaitable[Any]] | None = None,
        capital_lock: Any = None,
        research_gate: Any = None,
        research_refresh: Callable[[str, datetime], Any] | None = None,
        notifier: Any = None,
        margin_controls: Callable[[Any], Any] | None = None,
        config: Any = Config,
        settings: ExecSettings | None = None,
        now: Callable[[], datetime] | None = None,
    ):
        self.broker = broker
        self.ledger = ledger
        self.risk = risk
        self.calendar = calendar
        self.prices = prices
        self.options = options
        self.bars = bars
        self.controls = controls
        self._market_gate = market_gate
        self._capital_lock = capital_lock
        self._research_gate = research_gate
        self.on_stock_fill: Callable[[], None] | None = None
        self._research_refresh = research_refresh  # ResearchSources.refresh_entry_inputs(symbol, now)
        self._margin_controls = margin_controls  # scheduler: snapshot -> RiskControls (held convictions)
        self._notifier = notifier  # AlertService-like: send_normalise_plan / send_normalise_result
        self.config = config
        self.s = settings or ExecSettings()
        self._alert_fn = alert
        self._once: set[str] = set()
        self._now = now
        self._draining = False
        self._in_flight: set[str] = set()
        # R-H (B12) / risk on B12 (6): probe ref -> the broker order id its submit returned (local proof)
        self._probe_submitted: dict[str, str] = {}
        self._busy = 0  # whole order workflows (submit -> fill -> stop) still running; drain waits on these
        self._last_atr: dict[str, tuple[Any, Any]] = {}

    # ------------------------------------------------------------------ utils
    def now(self) -> datetime:
        if self._now is not None:
            return self._now()
        return datetime.now(timezone.utc)

    def session_date(self) -> date:
        return self.now().astimezone(ET).date()

    async def alert(self, severity: str, title: str, body: str, key: str | None = None) -> bool:
        """True ONLY when the alert sink acknowledged delivery by returning (or resolving to)
        exactly True (risk on 3721d2e (5)); None, False, a raise or no sink = not acknowledged."""
        logger.log(logging.ERROR if severity == "critical" else logging.WARNING if severity == "warning"
                   else logging.INFO, "%s: %s", title, body)
        if self._alert_fn is None:
            return False
        try:
            inc = _PAGE_INCIDENT.get()
            if inc is not None and _accepts_incident(self._alert_fn):
                r = self._alert_fn(severity, title, body, key=key, incident=inc)
            else:
                r = self._alert_fn(severity, title, body, key=key)
            if inspect.isawaitable(r):
                r = await r
        except Exception:  # an alert failure must not stop order handling
            logger.exception("alert delivery failed")
            return False
        return r is True

    def _incident_episode_reset(self, key: str) -> None:
        """Lead M4c / M4e (B10): the producer positively observed its condition clear: end that
        key's in-process reminder episode now (synchronous, in call order with raises). Never
        raises; a failed reset force-breaks the episode (the next raise pages in full) and sets
        a fixed degraded cause. A no-op unless the alert sink belongs to an AlertService."""
        from stock_agent.alerts import AlertService
        try:
            svc = getattr(getattr(self._alert_fn, "__self__", None), "alerts", None)
        except Exception:  # noqa: BLE001
            return
        if not isinstance(svc, AlertService):
            return
        try:
            svc.incidents.reset_episode(key)
        except Exception as exc:  # noqa: BLE001 - never silent: fail toward sending
            logger.error("Incident episode reset for %s failed: %s", key, type(exc).__name__)
            try:
                svc.incidents.reset_failed(key)
            except Exception:  # noqa: BLE001
                logger.exception("Incident episode reset fallback failed")

    def _kv_get(self, key: str, default: Any = None) -> Any:
        return self.ledger.store.kv_get(key, default)

    def _kv_set(self, key: str, value: Any) -> None:
        self.ledger.store.kv_set(key, value)

    def _risk_controls(self) -> Any:
        """RiskControls for entries. Raises ExecutionError when the shared
        state is unreadable: new risk is refused, exits are unaffected."""
        if self.controls is not None:
            try:
                return self.controls()
            except Exception as e:
                raise ExecutionError(f"risk controls unavailable: {e}") from e
        from stock_agent import risk_manager as rm

        key = getattr(rm, "DRAWDOWN_STATE_KEY", None)
        from_record = getattr(rm.DrawdownState, "from_record", None)
        if key is None or from_record is None:
            return rm.RiskControls()
        try:
            dd = from_record(self.ledger.risk_state_get(key), config=self.config)
        except ValueError as e:
            raise ExecutionError(f"drawdown state unreadable: {e}") from e
        return rm.RiskControls(drawdown=dd)

    # -------------------------------------------- broker capabilities / write state (I19, I22)
    def _caps(self):
        return getattr(self.broker, "capabilities", None) or ALPACA_CAPABILITIES

    def _bracket_mode(self) -> bool:
        """Stage 2 fast path (item 3): a broker with the native_bracket capability AND Stage 2
        on. Entries are one-share native single-stop brackets, the bot sends no stop of its
        own, and the exit is a price-only raise of that stop. Alpaca (no capability) is unchanged."""
        if not getattr(self._caps(), "native_bracket", False):
            return False
        on = getattr(self.broker, "stage2_enabled", None)
        try:
            return bool(on()) if callable(on) else False
        except Exception:  # noqa: BLE001 - unknown = the plain path, which the adapter refuses at stage 2
            return False

    def _bracket_group(self, symbol: str) -> dict | None:
        fn = getattr(self.broker, "bracket_group", None)
        return fn(symbol) if self._bracket_mode() and callable(fn) else None

    def _gtc_life_days(self) -> int:
        """Settings cap the broker's GTC lifetime (Alpaca 90, IBKR 80)."""
        return min(int(self.s.gtc_life_days), int(getattr(self._caps(), "gtc_life_days", 90)))

    def _writable(self) -> bool:
        """Opening writes allowed. Brokers without the notion (Alpaca) are always writable."""
        return bool(getattr(self.broker, "writable", True))

    def _exits_writable(self) -> bool:
        """Risk-reducing writes (own exits, protective stops, own cancels) allowed."""
        return bool(getattr(self.broker, "exits_writable", self._writable()))

    def _read_only_reason(self) -> str:
        return str(getattr(self.broker, "write_reason", None) or "the broker connection is read-only")

    def _watch_only(self, symbol: str) -> bool:
        """I22: a position the bot did not open is watched, never traded or protected."""
        try:
            meta = self.ledger.open_position_meta(symbol)
        except Exception:  # noqa: BLE001 - a ledger read problem must not hide protection
            return False
        return bool(meta is not None and (getattr(meta, "notes", None) or {}).get("watch_only"))

    async def _own_qty(self, pos: BrokerPosition) -> float:
        """The bot's own shares of a long (IBKR: journal-based, foreign shares excluded)."""
        fn = getattr(self.broker, "own_held_qty", None)
        if fn is None:
            return float(pos.qty)
        return max(0.0, min(float(pos.qty), float(await fn(pos.symbol))))

    async def _alert_once(self, key: str, severity: str, title: str, body: str) -> None:
        """One alert per episode; `_clear_once(key)` ends the episode."""
        if key in self._once:
            return
        self._once.add(key)
        await self.alert(severity, title, body, key=key)

    def _clear_once(self, key: str) -> None:
        self._once.discard(key)

    async def _gate(self, purpose: str, rule: str | None = None):
        if self._market_gate is not None:
            return await self._market_gate(purpose, rule=rule)
        return await self.calendar.market_gate(purpose, rule=rule)

    async def _snapshot(self, reason: str):
        return await self.ledger.refresh(reason)

    async def _quote(self, symbol: str, purpose: str = "order_sizing"):
        if self.prices is None:
            raise ExecutionError("no price service")
        res = await self.prices.get_quotes([symbol], purpose=purpose)
        q = res.quotes.get(symbol)
        if q is None:
            raise ExecutionError(f"no fresh quote for {symbol}: {res.missing.get(symbol, 'missing')}")
        actual = str(getattr(q, "symbol", "") or symbol).upper()
        if actual != symbol.upper():
            # renamed ticker: never size an order for the old symbol from the new one's quote
            raise ExecutionError(f"symbol changed: {symbol} now trades as {actual}; fresh thesis required")
        return q

    async def _stop_distance(self, symbol: str, price: float):
        from stock_agent.risk_manager import atr14, stop_fraction

        atr = None
        self._last_atr.pop(symbol, None)
        if self.bars is not None:
            try:
                bars = await self.bars(symbol)
                atr = atr14(bars) if bars else None
            except Exception as e:
                logger.warning("bars for %s unavailable (%s); using the minimum stop distance", symbol, e)
        dist = stop_fraction(Decimal(str(price)), atr)
        self._last_atr[symbol] = (atr, dist)
        return dist

    async def _probe_stop_grant(self, it: OrderIntent, order: BrokerOrder,
                                fill_price: float | None) -> tuple[float, float, dict[str, Any]]:
        """Risk on bca40e6 (6) / on 39a8d78 (ii): the probe's one stop price, decided by the
        engine before the lane opens, ONLY on the first path (buy_probe, never recovery):
        the broker order is terminal ``filled`` for exactly one share at a finite positive
        price, the adapter's own fill evidence (``probe_fill_evidence``: this process's probe
        Trade, its own executions, same generation and epoch) shows exactly one share at
        EXACTLY that price, then the ordinary stop policy (``_stop_price_for``) rounded to the
        tick ONCE (``round_price``). The record is first-writer-wins at the storage layer
        (``kv_insert_once``): an existing grant for the ref refuses, it is never rewritten.
        Returns (stop, fill, binding); raises ExecutionError (the caller holds every write
        first)."""
        ref = str(it.client_order_id)
        evidence = getattr(self.broker, "probe_fill_evidence", None)
        insert_once = getattr(self.ledger.store, "kv_insert_once", None)
        if evidence is None or insert_once is None:
            raise ExecutionError("this broker or store cannot bind a probe stop grant: no grant")
        if not (order.is_terminal and order.status == "filled" and _f(order.filled_qty) == 1.0):
            raise _ProbeFillContradiction("the probe BUY is not terminal filled for exactly one share")
        fp = None if fill_price is None else float(fill_price)
        if fp is None or not math.isfinite(fp) or not fp > 0:
            raise ExecutionError("no finite, positive broker fill price for the probe: no stop grant")
        try:
            ev = evidence(ref)
        except Exception as e:  # noqa: BLE001 - no own evidence = no grant
            raise _ProbeFillContradiction(f"the probe's own fill evidence is not complete ({_reason_of(e)})") from e
        if ev.get("qty") != Decimal(1):
            raise _ProbeFillContradiction("the probe's own executions are not exactly one share")
        if Decimal(str(fp)) != ev.get("price"):
            raise _ProbeFillPriceMismatch("the broker fill price is not exactly the probe's own execution price",
                                          raw={"order_avg": str(fp), "execution": str(ev.get("price")),
                                               "exec_ids": list(ev.get("exec_ids") or ())})
        grant = round_price(await self._stop_price_for(it.symbol, fp))
        if not (math.isfinite(grant) and grant > 0):
            raise ExecutionError("the probe stop grant is not positive")
        binding = {k: ev.get(k) for k in ("ref", "order_id", "con_id", "gen", "epoch")}
        binding["exec_ids"] = list(ev.get("exec_ids") or ())
        if self.ledger.store.kv_get(self.PROBE_GRANT_KEY + ref) is not None:
            raise ExecutionError("a stop grant for this probe already exists: never re-granted")
        # lead on the B2 draft (2): nothing is committed here; the caller writes the
        # insert-once record only AFTER the broker's lane accepted every binding field
        return grant, fp, binding

    def _commit_probe_grant(self, it: OrderIntent, grant: float, fill: float, binding: dict[str, Any]) -> None:
        """The insert-once grant record, written only after the lane's binding checks passed.
        An existing record refuses (never rewritten, never re-granted)."""
        rec = {"at": self.now().isoformat(), "symbol": it.symbol, "fill": str(fill), "stop": str(grant),
               "binding": binding, "state": "granted"}
        if not self.ledger.store.kv_insert_once(self.PROBE_GRANT_KEY + str(it.client_order_id), rec):
            raise ExecutionError("a stop grant for this probe already exists: never re-granted")

    def _reject_probe_grant(self, it: OrderIntent, why: str) -> None:
        """Risk refinement (4 Dec, 2): a race detected after the grant record was committed
        leaves it as a permanent audit record; this marks it rejected (a separate insert-once
        key: the grant is never rewritten, retried or recovered and spends nothing). Called
        only AFTER the all-writes latch."""
        try:
            self.ledger.store.kv_insert_once(self.PROBE_GRANT_KEY + str(it.client_order_id) + ".rejected",
                                             {"at": self.now().isoformat(), "state": "rejected",
                                              "why": str(why)[:300],
                                              "stop_handoff": self._stop_handoff_fact(str(it.client_order_id))})
        except Exception:  # noqa: BLE001 - the latch already holds every write
            logger.exception("probe grant rejection record not written")

    PROBE_GRANT_KEY = "exec.probe_stop_grant."

    def _stop_not_handed(self, ref: str) -> bool:
        """Risk on scenario C: the adapter's positive no-handoff evidence (strictly True)."""
        f = getattr(self.broker, "probe_stop_not_handed", None)
        try:
            return callable(f) and f(ref) is True
        except Exception:  # noqa: BLE001 - unknown = possibly handed
            return False

    def _stop_handoff_fact(self, ref: str) -> str:
        return ("not handed: refused before the broker transport (positive same-attempt evidence)"
                if self._stop_not_handed(ref) else "unknown: possibly handed or not proved unsent")

    def _audit_stop_handoff(self, ref: str, cause: str) -> None:
        """Risk on scenario C: the socket-refused / no-handoff fact in the audit record
        (insert-once; server-side only)."""
        try:
            self.ledger.store.kv_insert_once(self.PROBE_GRANT_KEY + ref + ".handoff",
                                             {"at": self.now().isoformat(), "cause": str(cause)[:120],
                                              "stop_handoff": self._stop_handoff_fact(ref)})
        except Exception:  # noqa: BLE001 - the latch already holds every write
            logger.exception("probe stop handoff audit not written")

    def _paged_incidents(self) -> dict[str, dict[str, Any]]:
        """ref -> the ACKNOWLEDGED stop-refusal incident (in memory): cause, durable status,
        lane attempt and connection generation (risk on 3721d2e (5))."""
        return self.__dict__.setdefault("_probe_incident_paged", {})

    def _probe_stop_observed(self, ref: str) -> str:
        return "stop_not_handed" if self._stop_not_handed(ref) else "stop_proof_failed"

    async def _stop_price_for(self, symbol: str, price: float) -> float:
        from stock_agent.risk_manager import stop_price

        dist = await self._stop_distance(symbol, price)
        return float(stop_price(Decimal(str(price)), dist))

    # --------------------------------------------------------------- orders
    async def _open_orders(self, symbol: str) -> list[BrokerOrder]:
        orders = await self.broker.list_orders("open", symbols=[symbol])
        return [o for o in orders if o.symbol == symbol]

    async def _cancel_confirm(self, order: BrokerOrder) -> BrokerOrder:
        """Cancel and wait until the broker reports a terminal state."""
        if order.is_terminal:
            return order
        if self._probe_epoch_locked():      # q7b oracle: no bot cancel after the probe, ever
            await self._probe_write_refused(order.symbol, "cancel", PROBE_STOP_UNVERIFIED)
            raise BrokerError("guard", "Stage 1 after the probe: the bot cancels nothing (every write held); "
                              "not cancelled")
        try:
            await self.broker.cancel_order(order.id)
        except BrokerError as e:
            if e.kind != "not_found":
                raise
        final = await self.broker.wait_terminal(order.id, timeout_s=self.s.cancel_confirm_seconds,
                                                poll_s=self.s.fill_poll_seconds)
        if not final.is_terminal:
            # T3: no next SELL without terminal proof of this one; keep whatever is resting
            await self.alert("critical", f"{order.symbol}: cancel not confirmed",
                             f"Cancel of {order.side} order {order.client_order_id or order.symbol} is not confirmed "
                             f"terminal (status "
                             f"{final.status}); nothing new is sent and resting orders stay.",
                             key=f"cancel-unproven-{order.id}")   # a dedupe key, not page text
            err = BrokerError("conflict", f"cancel of {order.symbol} order not confirmed (status {final.status})",
                              uncertain=True)
            err.cancel_unproven = True  # type: ignore[attr-defined]
            raise err
        return final

    async def _place_and_wait(self, req: OrderRequest, *, wait_s: float | None = None,
                              probe_ref: str | None = None) -> BrokerOrder:
        """Submit, poll for a fill, cancel-confirm any remainder. Returns the terminal order.
        Unit P (risk on Addendum 1 (a)): the probe BUY's remainder is never cancelled; a
        non-terminal probe latches every write and stays outcome-unknown."""
        if (probe_ref is None or probe_ref != req.client_order_id) and self._probe_epoch_locked():
            await self._probe_write_refused(req.symbol, "order", PROBE_STOP_UNVERIFIED)
            raise BrokerError("guard", "Stage 1 after the probe: the bot sends no further order (every write "
                              "held); not sent")
        self._in_flight.add(req.client_order_id)
        try:
            order = await self.broker.submit_order(req)
            if probe_ref is not None:
                self._probe_submitted[probe_ref] = str(order.id)   # R-H (B12): before any ledger write
            self._mark_accepted(req.client_order_id, order.id)
            final = await self.broker.wait_terminal(order.id, timeout_s=wait_s or self.s.fill_wait_seconds,
                                                    poll_s=self.s.fill_poll_seconds)
            if not final.is_terminal and probe_ref is not None:
                self._hold_all_writes(probe_ref, f"the probe BUY is not terminal (status {final.status})")
                raise BrokerError("conflict", f"the probe BUY is not terminal (status {final.status}); "
                                  "not cancelled", uncertain=True)
            if not final.is_terminal:
                final = await self._cancel_confirm(final)
            return final
        finally:
            self._in_flight.discard(req.client_order_id)

    async def _place_bracket_and_wait(self, req: OrderRequest, *, stop: float) -> BrokerOrder:
        """Stage 2: the native single-stop bracket (parent + one SELL STP GTC child). Poll the
        parent; an unfilled parent is cancel-confirmed (IBKR cancels its held child with it).
        The bot never sends a stop of its own on this path."""
        self._in_flight.add(req.client_order_id)
        try:
            order = await self.broker.submit_bracket(symbol=req.symbol, qty=int(req.qty), limit=req.limit_price,
                                                     stop_price=stop,
                                                     client_order_id=req.client_order_id)
            self._mark_accepted(req.client_order_id, order.id)
            final = await self.broker.wait_terminal(order.id, timeout_s=self.s.fill_wait_seconds,
                                                    poll_s=self.s.fill_poll_seconds)
            if not final.is_terminal:
                final = await self._cancel_confirm(final)
            return final
        finally:
            self._in_flight.discard(req.client_order_id)

    def _mark_accepted(self, cid: str, order_id: str) -> None:
        """Persist SUBMITTED as soon as the broker accepts, so a later poll or
        cancel failure can never be recorded as 'nothing happened'."""
        base = cid[:-2] if cid.endswith(("-m", "-f")) else cid
        try:
            it = self.ledger.intent_by_client_order_id(base) or self.ledger.intent_by_client_order_id(cid)
            if it is not None and it.status == IntentStatus.SUBMITTING:
                self.ledger.ack_intent(it.intent_id, IntentStatus.SUBMITTED, broker_order_id=order_id)
                self._funnel(it, "ordered", order_id=order_id)
        except Exception:
            logger.exception("could not mark intent for %s submitted", cid)

    async def resolve_pending(self) -> list[str]:
        """Resolve submitted/ambiguous intents that are not in flight in this process."""
        done: list[str] = []
        for it in self.ledger.list_intents([IntentStatus.AMBIGUOUS, IntentStatus.SUBMITTED,
                                            IntentStatus.PARTIALLY_FILLED]):
            if any(c in self._in_flight for c in self._order_ids_for(it)):
                continue
            try:
                await self._resolve(it)
                done.append(it.intent_id)
            except BrokerError as e:
                if await self._notify_owner_stock_uncertainty(it):
                    continue
                await self.alert("critical", f"{it.symbol}: order still unresolved",
                                 f"Order {it.client_order_id} could not be resolved ({_page_reason(e)}); retrying next tick.",
                                 key=f"pending-{it.intent_id}")
        return done

    # --------------------------------------------------------------- resume
    async def resume(self) -> None:
        """Start-up: resolve intents whose outcome is unknown (crash mid-request)."""
        try:
            self.ledger.mark_submitting_ambiguous()
        except Exception as e:
            await self.alert("critical", "Order recovery failed", f"Could not read the intent queue: {_page_reason(e)}")
            return
        await self._bind_recovery_order_ids()
        for it in self.ledger.list_intents([IntentStatus.AMBIGUOUS, IntentStatus.SUBMITTED,
                                            IntentStatus.PARTIALLY_FILLED]):
            try:
                await self._resolve(it)
            except BrokerError as e:
                if await self._notify_owner_stock_uncertainty(it):
                    continue
                await self.alert("critical", f"{it.symbol}: order state unknown",
                                 f"Could not look up order {it.client_order_id} at the broker ({_page_reason(e)}). "
                                 "No new order for this intent until it is resolved.",
                                 key=f"resume-{it.intent_id}")

    async def _bind_recovery_order_ids(self) -> int:
        """Pass 1 of start-up recovery: bind every AMBIGUOUS intent to the broker order
        id(s) found under its client ids, without waiting or refreshing, so the first
        reconcile links all of the bot's own fills (R-03). A failed read leaves the
        intent AMBIGUOUS (fail closed); pass 2 alerts on it."""
        bound = 0
        for it in self.ledger.list_intents([IntentStatus.AMBIGUOUS]):
            try:
                for cid in self._order_ids_for(it):
                    o = await self.broker.get_order_by_client_id(cid)
                    if o is not None:
                        self.ledger.ack_intent(it.intent_id, IntentStatus.SUBMITTED, broker_order_id=o.id)
                        bound += 1
                        break
            except BrokerError as e:
                logger.warning("recovery bind for %s failed: %s", it.intent_id, e)
        return bound

    @staticmethod
    def _order_ids_for(it: OrderIntent) -> list[str]:
        """Every client_order_id one intent can use: base, market fallback, fraction."""
        base = it.client_order_id
        return [base, f"{base}-m"[:128], f"{base}-f"[:128]]

    async def _resolve(self, it: OrderIntent) -> None:
        async with self._workflow():
            await self._resolve_inner(it)

    @contextlib.asynccontextmanager
    async def _workflow(self):
        """Marks an order workflow as running until its fill is booked and protected,
        so drain() never reports idle between a fill and its stop placement."""
        self._busy += 1
        try:
            yield
        finally:
            self._busy -= 1

    async def _resolve_probe(self, it: OrderIntent) -> None:
        """Risk on 39a8d78 (ii): restart / late recovery of a probe is READ-ONLY. The exact
        ref only (no -m / -f aggregation); a non-terminal probe is waited on (reads) and then
        held, never cancelled; a terminal one is booked without any lane, grant, stop or
        submit, and re-proved read-only (strict B). The reservation and the entry intent stay
        until an operator resolves them."""
        ref = it.client_order_id
        o = await self.broker.get_order_by_client_id(ref)
        if o is None:
            # risk: an unknown probe send stays unresolved (never re-queued) until seen
            # lead M10 (B10): absence is not proof: an unresolved possible handoff (family page),
            # the exact unverified sentence and no instruction to clear on absence alone
            await self.alert("critical", "IBKR stage 1 probe outcome unknown",
                             f"Probe {ref} is not visible at IBKR; it is not resent and it stays unresolved. "
                             f"Not being visible is not proof it was never sent. {PROBE_STOP_UNVERIFIED}",
                             key=f"probe-missing:{it.intent_id}")
            return
        if not o.is_terminal:
            o = await self.broker.wait_terminal(o.id, timeout_s=self.s.fill_wait_seconds,
                                                poll_s=self.s.fill_poll_seconds)
        if not o.is_terminal:
            self._hold_all_writes(ref, "the probe BUY is not terminal on recovery (never cancelled by the bot)")
            try:
                self._freeze_probe(ref, f"probe {ref}: not terminal on recovery")
            except Exception:  # noqa: BLE001 - every write is already held
                logger.exception("probe entry freeze not saved")
            await self.alert("critical", f"{it.symbol}: IBKR probe not terminal",
                             self._q7b_page(buy_verified=False, stop=PROBE_STOP_UNVERIFIED,
                                            observed="buy_not_terminal"),
                             key=f"probe-open:{it.intent_id}")
            return
        if it.status == IntentStatus.AMBIGUOUS:
            it = self.ledger.ack_intent(it.intent_id, IntentStatus.SUBMITTED, broker_order_id=o.id)
        await self._finish(it, o)                     # probe_initial=False: no lane, grant or stop
        if _f(o.filled_qty) > 0:
            await self._verify_probe_stop(it.symbol, ref)    # restart/recovered fill (read-only)

    async def _resolve_inner(self, it: OrderIntent) -> None:
        if it.origin == self.PROBE_ORIGIN:
            await self._resolve_probe(it)
            return
        found: list[BrokerOrder] = []
        for cid in self._order_ids_for(it):
            o = await self.broker.get_order_by_client_id(cid)
            if o is not None:
                if not o.is_terminal:
                    o = await self.broker.wait_terminal(o.id, timeout_s=self.s.fill_wait_seconds,
                                                        poll_s=self.s.fill_poll_seconds)
                    if not o.is_terminal:
                        o = await self._cancel_confirm(o)
                found.append(o)
        if not found:
            if await self._notify_owner_stock_uncertainty(it):
                # A missing lookup is not a confirmed zero-fill terminal order.
                # Keep the owner generation reserved until a broker order is reconciled.
                return
            if it.status == IntentStatus.AMBIGUOUS:
                # The broker confirms no order exists under any of its ids: safe to retry later.
                self.ledger.ack_intent(it.intent_id, IntentStatus.QUEUED, error="not found at broker after restart")
            else:
                await self.alert("critical", f"{it.symbol}: submitted order missing",
                                 f"Intent {it.intent_id} was submitted but the broker has no order "
                                 f"{it.client_order_id}.", key=f"missing-{it.intent_id}")
            return
        if it.status == IntentStatus.AMBIGUOUS:
            it = self.ledger.ack_intent(it.intent_id, IntentStatus.SUBMITTED, broker_order_id=found[0].id)
        filled = sum(_f(o.filled_qty) for o in found)
        notional = sum(_f(o.filled_qty) * _f(o.filled_avg_price) for o in found)
        last = found[-1]
        if it.side == "sell":
            confirmed = next((o for o in reversed(found) if o.filled_qty > 0 and o.filled_at is not None), None)
            await self._finish_sell(it, last, filled, notional / filled if filled else None, confirmed=confirmed)
            await self._protect_symbol(it.symbol)
        else:
            await self._finish(it, last, extra_filled=filled - _f(last.filled_qty),
                               avg=notional / filled if filled else None)
            if it.origin == self.PROBE_ORIGIN and filled > 0:
                await self._verify_probe_stop(it.symbol, it.client_order_id)    # restart/recovered fill

    async def _finish(self, it: OrderIntent, order: BrokerOrder, extra_filled: float = 0.0,
                      avg: float | None = None, *, probe_initial: bool = False) -> ExecResult:
        filled = _f(order.filled_qty) + extra_filled
        price = avg if avg is not None else (_f(order.filled_avg_price) or None)
        if filled > 0:
            status = IntentStatus.FILLED
        elif order.status in ("rejected",):
            status = IntentStatus.REJECTED
        elif order.status == "expired":
            status = IntentStatus.EXPIRED
        else:
            status = IntentStatus.CANCELLED
        cur = self.ledger.get_intent(it.intent_id)
        if cur is not None and cur.status == IntentStatus.SUBMITTING:
            self.ledger.ack_intent(it.intent_id, IntentStatus.SUBMITTED, broker_order_id=order.id)
        meta = {"filled_qty": filled, "avg_price": price, "order_status": order.status}
        if filled > 0 and it.side == "buy" and it.kind == "equity" and not it.position_id:
            fill_at = order.filled_at
            fill_day = fill_at.astimezone(ET).date() if fill_at is not None and fill_at.tzinfo else self.session_date()
            meta["new_stock_fill_session"] = fill_day.isoformat()
        code = ""
        if status == IntentStatus.REJECTED:
            code = "broker_rejected"
        elif status != IntentStatus.FILLED and it.side == "buy":
            code = "unfilled_cancelled"
        if code:
            meta.update(self._code_meta(code, f"order ended {order.status} with nothing filled"))
        if cur is not None and cur.status == IntentStatus.SUBMITTING:
            self._funnel(it, "ordered", order_id=order.id)
        self.ledger.ack_intent(it.intent_id, status, broker_order_id=order.id, meta=meta)
        if status == IntentStatus.FILLED:
            self._signal_stock_fill(it.symbol)
            provenance = {
                key: it.meta[key] for key in ("top_up_baseline_provenance", "top_up_baseline_grade") if key in it.meta
            }
            self._funnel(it, "filled", qty=filled, avg_price=price, order_id=order.id, **provenance)
        elif code:
            self._funnel(it, "skipped", code, f"order ended {order.status}")
        if status == IntentStatus.REJECTED:
            # Accepted (HTTP 200) but rejected afterwards by the broker: as loud as a refused submit.
            await self.alert("warning" if it.side == "buy" and it.kind != "cover" else "critical",
                             f"{it.symbol}: {it.side} rejected by the broker",
                             f"Order {it.client_order_id} for {it.symbol} was accepted, then rejected (status "
                             f"{order.status}); nothing filled.", key=f"rejected-{it.intent_id}")
        if it.side == "buy" and filled > 0 and it.kind != "cover":
            try:  # books match the broker before the stop is recorded against the position
                await self.ledger.refresh(f"entry fill {it.symbol}")
            except Exception as e:
                logger.warning("ledger refresh after %s fill failed: %s", it.symbol, e)
            # unit P: only this bound fill-protection lane may spend the probe's one stop slot
            probe = it.origin == self.PROBE_ORIGIN
            lane_cm = getattr(self.broker, "probe_stop_lane", None) if probe else None
            tok = _PROBE_STOP_LANE.set(it.client_order_id if probe else None)
            gtok = _PROBE_STOP_GRANT.set(None)
            try:
                if probe and not probe_initial:
                    # risk on 39a8d78 (ii): recovery / a second booking is read-only: no lane,
                    # no grant, no stop; the caller re-proves read-only (strict B)
                    pass
                elif probe and lane_cm is None:
                    self._probe_protection_failed(it, "this broker has no probe stop lane")
                    await self._probe_protection_page(it, "no probe stop lane", order)
                elif probe:
                    try:
                        # risk on bca40e6 (6): the engine's grant, decided BEFORE the lane opens
                        grant, fill, binding = await self._probe_stop_grant(it, order, price)
                        _PROBE_STOP_GRANT.set(grant)
                        cm = lane_cm(it.client_order_id, stop_price=grant, fill_price=fill, binding=binding)
                        cm.__enter__()
                        try:              # the lane accepted every binding field: commit now
                            self._commit_probe_grant(it, grant, fill, binding)
                        except BaseException:
                            cm.__exit__(None, None, None)
                            raise
                    except Exception as e:  # noqa: BLE001 - risk (iii): sticky hold FIRST, then the page
                        self._probe_protection_failed(it, f"the probe stop grant or lane was refused ({_reason_of(e)})",
                                                      e)
                        await self._probe_protection_page(it, _reason_of(e), order, e)
                        cm = None
                    if cm is not None:
                        try:
                            await self._protect_symbol(it.symbol, fill_price=price)
                        except BaseException as e:
                            self._probe_protection_failed(it, f"the probe's protective stop failed ({_reason_of(e)})", e)
                            self._reject_probe_grant(it, f"the protective stop failed after the grant ({_reason_of(e)})")
                            raise
                        finally:
                            cm.__exit__(None, None, None)
                            rj = getattr(self.broker, "probe_grant_rejected", None)
                            if rj is not None and (rwhy := rj()):
                                # the broker latched at its sink first; only then the audit mark
                                self._hold_all_writes(it.client_order_id, rwhy)
                                self._reject_probe_grant(it, rwhy)
                                # risk on scenario C (3): page NOW, never only via a later re-proof
                                try:
                                    await self._probe_protection_page(it, rwhy, order, cause="sink")
                                except Exception:  # noqa: BLE001 - the adapter's own latch page stands
                                    logger.exception("probe stop sink-refusal page failed")
                else:
                    await self._protect_symbol(it.symbol, fill_price=price)
            finally:
                _PROBE_STOP_GRANT.reset(gtok)
                _PROBE_STOP_LANE.reset(tok)
            self._journal_entry_fill(it, filled, price, order.id)
        return ExecResult(it.intent_id, it.symbol, status, filled, price, order.status, order.id, code=code)

    def _signal_stock_fill(self, symbol: str) -> None:
        """Signal the desk without making stress work part of stock execution."""
        callback = getattr(self, "on_stock_fill", None)
        if callback is not None and not _is_option(symbol):
            try:
                callback()
            except Exception:
                logger.warning("Post-stock-fill desk signal unavailable")

    def _journal_entry_fill(self, it: OrderIntent, filled: float, price: float | None,
                           fill_id: str | None = None) -> None:
        """A3 shadow-stop anchor. Never raises."""
        try:
            meta = self.ledger.open_position_meta(it.symbol)
            atr, dist = self._last_atr.get(it.symbol, (None, None))
            self.ledger.journal.append(
                "entry.filled", position_id=getattr(meta, "position_id", None), symbol=it.symbol,
                session_date=self.session_date().isoformat(),
                intent_id=it.intent_id, fill_id=fill_id, fill_price=price, qty=filled,
                atr=None if atr is None else str(atr),
                stop_fraction=None if dist is None else str(dist.fraction),
                stop_fallback=None if dist is None else dist.fallback,
                stop_price=None if meta is None or meta.stop_price is None else str(meta.stop_price),
                source=it.origin, sleeve=it.sleeve, thesis_ids=list(it.thesis_ids))
        except Exception:
            logger.exception("entry.filled journal failed")

    # --------------------------------------------------------------- dispatch
    async def execute_due(self) -> list[ExecResult]:
        out: list[ExecResult] = []
        if self._draining:
            return out
        due = self.ledger.due_intents(self.now())
        def urgency(i: OrderIntent) -> int:
            if i.kind == "cover":
                return 0  # an accidental short first
            if i.side == "sell" and (i.origin == "margin_buffer" or (i.meta or {}).get("rule") in (
                    "hard_stop", "margin_buffer")):
                return 1  # A13e: margin trims are not delayed by older ordinary exits
            return 2 if i.side == "sell" else 3

        due.sort(key=lambda i: (urgency(i), i.created_at))
        for it in due:
            if it.kind == "option_structure":
                continue  # the options module executes its own structures
            async with self._workflow():
                try:
                    out.append(await self.execute_intent(it))
                except Exception as e:  # one lane's bug must not stop the other intents or protection
                    logger.exception("intent %s crashed", it.intent_id)
                    await self.alert("critical", f"{it.symbol}: order step crashed",
                                     f"{it.side} {it.symbol}: {_page_reason(e)}",
                                     key=f"crash-{it.intent_id}")
                    try:
                        await self._protect_symbol(it.symbol)
                    except Exception:
                        logger.exception("protect after crash failed")
        return out

    async def execute_intent(self, intent: OrderIntent) -> ExecResult:
        if self._draining:
            return ExecResult(intent.intent_id, intent.symbol, intent.status, reason="draining")
        async with self._workflow():
            return await self._execute_intent(intent)

    async def _execute_intent(self, intent: OrderIntent) -> ExecResult:
        try:
            if intent.kind == "cover":
                return await self._execute_cover_intent(intent)
            if intent.side == "buy":
                return await self.buy(intent)
            if intent.side == "sell":
                return await self.exit(intent)
            return self._skip(intent, f"unknown side {intent.side}")
        except BrokerError as e:
            return await self._broker_failure(intent, e)
        except ExecutionError as e:
            return await self._defer_or_skip(intent, str(e))

    # A14d entry-funnel codes (agreed with alerts_reporting). Persisted as intent
    # meta {"skip_code", "skip_reason"} on every skipped/held/refused intent.
    SKIP_CODES = frozenset({
        "cleanup_pending", "books_untrusted", "market_closed", "price_ran_away", "quote_unavailable",
        "symbol_blocked", "short_open", "research_stale", "position_changed", "risk_size_zero",
        "risk_refused", "risk_controls_unavailable", "insufficient_buying_power", "broker_rejected",
        "intent_expired", "duplicate", "top_up_already_today", "top_up_thesis_direction",
        "new_stock_session_cap", "new_stock_issuer_already_admitted",
        "starter_session_cap", "starter_exposure_cap", "starter_exposure_unknown", "starter_no_primary_evidence",
        "starter_prior_commitment_unresolved",
        "owner_directive_invalid", "owner_directive_vetoed", "owner_directive_used", "owner_directive_session_hold",
        "owner_directive_exited",
        "nothing_to_sell", "exit_cap", "research_inputs_pending", "capital_lock_busy", "broker_read_only",
        "other"})

    def _funnel(self, it: OrderIntent, stage: str, code: str = "", reason: str = "", **extra: Any) -> None:
        """Journal event `execution.buy_funnel` for the daily entry funnel (A14d). Never raises."""
        if it.side != "buy" or it.kind == "cover":
            return
        if self._owner_marked(it):
            meta = it.meta or {}
            extra.update(adjustment_reason="owner_directive", owner_directive_added=meta.get("owner_directive_added"),
                         raw_conviction=meta.get("raw_conviction"), owner_conviction=meta.get("owner_conviction"))
        try:
            self.ledger.journal.append("execution.buy_funnel", intent_id=it.intent_id, symbol=it.symbol,
                                       origin=it.origin, stage=stage, code=code or None,
                                       reason=reason[:500] or None,
                                       session_date=self.session_date().isoformat(), **extra)
        except Exception:
            logger.exception("buy funnel journal failed")
        if stage == "skipped":
            self._alert_blocked_buy(it, code, reason, extra.get("risk_reasons") or ())

    _LIVE_BUY = frozenset({IntentStatus.QUEUED, IntentStatus.SUBMITTING, IntentStatus.SUBMITTED,
                           IntentStatus.AMBIGUOUS, IntentStatus.PARTIALLY_FILLED, IntentStatus.FILLED})

    def _superseded_by_live_buy(self, it: OrderIntent) -> bool:
        cur = self.ledger.current_thesis(it.symbol)
        if cur is None or cur.thesis_id in set(it.thesis_ids or ()):
            return False
        return any(
            o.intent_id != it.intent_id and o.side == "buy" and o.kind != "cover" and o.status in self._LIVE_BUY
            and cur.thesis_id in set(o.thesis_ids or ())
            for o in self.ledger.list_intents(symbol=it.symbol)
        )

    def _alert_blocked_buy(self, it: OrderIntent, code: str, reason: str, risk_reasons: Any = ()) -> None:
        if code == "owner_directive_session_hold":
            return  # the first pipeline hold writes and alerts once for both lanes
        """Part 5: one #risk line per blocked buy (AlertService filters/dedupes). Never raises."""
        fn = getattr(self._notifier, "alert_blocked_buy", None) if self._notifier is not None else None
        if fn is None:
            return
        try:
            if code == "research_stale" and self._superseded_by_live_buy(it):
                return  # a newer thesis's buy for this symbol is live: not a blocked buy
            if self._owner_marked(it):
                meta = it.meta or {}
                reason = (f"Owner directive (owner grade {meta.get('owner_conviction')}; "
                          f"model grade {meta.get('raw_conviction')}): {reason}")
            fn(it.symbol, code, reason, session_date=self.session_date(), risk_reasons=tuple(risk_reasons))
        except Exception:
            logger.exception("blocked-buy alert failed")

    @staticmethod
    def _code_meta(code: str, reason: str, **extra: Any) -> dict:
        return {"skip_code": code, "skip_reason": reason[:500], **extra}

    @staticmethod
    def _error_code(reason: str) -> str:
        r = reason.lower()
        if "quote" in r or "price service" in r or "symbol changed" in r:
            return "quote_unavailable"
        if "risk controls" in r or "drawdown state" in r:
            return "risk_controls_unavailable"
        return "other"

    def _skip(self, intent: OrderIntent, reason: str, code: str = "other", **extra: Any) -> ExecResult:
        cur = self.ledger.get_intent(intent.intent_id)
        meta = self._code_meta(code, reason, **extra)
        if cur is not None and cur.status == IntentStatus.QUEUED:
            self.ledger.ack_intent(intent.intent_id, IntentStatus.SKIPPED, error=reason, meta=meta)
        elif cur is not None and cur.status == IntentStatus.SUBMITTING:
            self.ledger.ack_intent(intent.intent_id, IntentStatus.REJECTED, error=reason, meta=meta)
        logger.info("intent %s %s %s skipped [%s]: %s", intent.intent_id, intent.side, intent.symbol, code, reason)
        risk = {"risk_reasons": list(extra["risk_reasons"])} if extra.get("risk_reasons") else {}
        self._funnel(intent, "skipped", code, reason, **risk)
        return ExecResult(intent.intent_id, intent.symbol, IntentStatus.SKIPPED, reason=reason, code=code)

    async def _defer_or_skip(self, intent: OrderIntent, reason: str) -> ExecResult:
        code = self._error_code(reason)
        cur = self.ledger.get_intent(intent.intent_id)
        if cur is not None and cur.status == IntentStatus.SUBMITTING:
            # nothing was sent: back to the queue for one more try in 5 minutes
            self.ledger.ack_intent(intent.intent_id, IntentStatus.QUEUED, error=reason,
                                   next_attempt_at=self.now() + timedelta(minutes=5),
                                   meta=self._code_meta(code, reason))
            self._funnel(intent, "held", code, reason)
            return ExecResult(intent.intent_id, intent.symbol, IntentStatus.QUEUED, reason=reason, code=code)
        return self._skip(intent, reason, code)

    async def _broker_failure(self, intent: OrderIntent, e: BrokerError) -> ExecResult:
        cur = self.ledger.get_intent(intent.intent_id)
        if cur is not None and cur.status in (IntentStatus.SUBMITTED, IntentStatus.PARTIALLY_FILLED):
            # The broker accepted the order; a later poll/cancel failed. Shares may be
            # held. Protect what is confirmed now and resolve the remainder each tick.
            # A stop cannot rest beside our own working buy (Alpaca's wash-trade
            # check), so first retry cancelling the remainder, then resolve and protect.
            try:
                await self._resolve(cur)
                cur2 = self.ledger.get_intent(intent.intent_id)
                if cur2 is not None and cur2.status not in (IntentStatus.SUBMITTED, IntentStatus.PARTIALLY_FILLED):
                    meta = cur2.meta or {}
                    if intent.origin == self.PROBE_ORIGIN:     # risk: _resolve ran the strict proof;
                        return ExecResult(                        # never "protected" here
                                          intent.intent_id, intent.symbol, cur2.status,
                                          _f(meta.get("filled_qty")), meta.get("avg_price"), reason=str(e))
                    await self.alert("warning", f"{intent.symbol}: order recovered after a broker error",
                                     f"{_page_reason(e)}; the remainder was cancelled on retry and the filled shares "
                                     "are protected.", key=f"accepted-{intent.intent_id}")
                    return ExecResult(intent.intent_id, intent.symbol, cur2.status,
                                      _f(meta.get("filled_qty")), meta.get("avg_price"), reason=str(e))
            except BrokerError as re:
                logger.warning("retry resolve for %s failed: %s", intent.symbol, re)
            try:
                await self._protect_symbol(intent.symbol)
            except Exception as pe:
                logger.warning("protect after failure for %s: %s", intent.symbol, pe)
            if intent.origin == self.PROBE_ORIGIN:
                self._freeze_probe(intent.client_order_id, f"probe {intent.client_order_id} accepted, outcome "
                                                           f"unresolved: {_page_reason(e)}")
            await self.alert("critical", f"{intent.symbol}: filled shares may be unprotected",
                             f"{intent.side} {intent.symbol}: {_page_reason(e)}. The broker would not cancel the rest of order "
                             f"{intent.client_order_id}, and a stop cannot rest beside it. Retrying the cancel "
                             "and the stop on every monitoring tick.", key=f"accepted-{intent.intent_id}")
            return ExecResult(intent.intent_id, intent.symbol, cur.status, reason=str(e))
        if e.uncertain:
            if cur is not None and cur.status == IntentStatus.SUBMITTING:
                self.ledger.ack_intent(intent.intent_id, IntentStatus.AMBIGUOUS, error=str(e))
            if cur is None or not await self._notify_owner_stock_uncertainty(cur):
                await self.alert("critical", f"{intent.symbol}: order outcome unknown",
                                 f"{intent.side} {intent.symbol}: {_page_reason(e)}. Not resubmitting until the broker "
                                 f"confirms order {intent.client_order_id}.", key=f"ambiguous-{intent.intent_id}")
            return ExecResult(intent.intent_id, intent.symbol, IntentStatus.AMBIGUOUS, reason=str(e))
        if (intent.side == "buy" and intent.kind != "cover" and e.insufficient_buying_power
                and cur is not None and cur.status == IntentStatus.SUBMITTING):
            # The broker says the overnight funds are not there: a clean, final skip for
            # this intent (no retry loop). The next research/risk cycle sizes afresh.
            why = f"broker: insufficient buying power ({e.message})"
            self.ledger.ack_intent(intent.intent_id, IntentStatus.REJECTED, error=why,
                                   meta=self._code_meta("insufficient_buying_power", why))
            self._funnel(intent, "skipped", "insufficient_buying_power", why)
            await self.alert("info", f"{intent.symbol}: buy skipped, not enough buying power",
                             f"The broker refused the buy for lack of buying power; not retrying this intent.",
                             key=f"nobp-{self.session_date().isoformat()}")
            return ExecResult(intent.intent_id, intent.symbol, IntentStatus.SKIPPED, reason=why,
                              code="insufficient_buying_power")
        if cur is not None and cur.status == IntentStatus.SUBMITTING:
            if e.retryable:
                self.ledger.ack_intent(intent.intent_id, IntentStatus.QUEUED, error=str(e),
                                       next_attempt_at=self.now() + timedelta(minutes=5))
            else:
                self.ledger.ack_intent(intent.intent_id, IntentStatus.REJECTED, error=str(e),
                                       meta=self._code_meta("broker_rejected", str(e)))
                self._funnel(intent, "skipped", "broker_rejected", str(e))
        await self.alert("warning" if intent.side == "buy" else "critical",
                         f"{intent.symbol}: {intent.side} failed", f"Broker refused or failed: {_page_reason(e)}",
                         key=f"fail-{intent.intent_id}")
        return ExecResult(intent.intent_id, intent.symbol, IntentStatus.REJECTED, reason=str(e),
                          code="broker_rejected")

    # -------------------------------------------------------------------- buy
    @property
    def normalised(self) -> bool:
        return (self._kv_get(self.NORMALISE_KEY, {}) or {}).get("state") == "done"

    PROBE_ORIGIN = "ibkr_probe"

    async def run_ibkr_probe(self, quote: Callable[[str], Awaitable[Any]]) -> ExecResult | None:
        """P2 (lead, Friday item c): the IBKR stage 1 one-share probe through the ordinary
        lifecycle, the only path that sends it. The broker prepares it (ticket, window,
        clock, markers, live book price) and arms a single-use lane for exactly that ref;
        here a ledger intent owns it (client_order_id = the probe ref, expiring at the
        ticket's not_after), then submit -> fill wait -> cancel-confirm -> _finish (ledger
        refresh, the immediate GTC stop, the entry journal). A known refusal is REJECTED,
        an unknown outcome AMBIGUOUS (resolve_pending, never re-queued); both page. A fill
        whose exact own GTC stop is not verified pages and freezes entries. None = not sent."""
        prepare = getattr(self.broker, "prepare_probe", None)
        if prepare is not None and not callable(getattr(self.broker, "hold_all_writes", None)):
            # Risk refinement (4 Dec, 3): Stage 1 never arms on a broker that cannot latch
            logger.error("IBKR stage 1 probe not armed: the broker has no all-writes hold")
            return None
        if (prepare is None or self._draining or not self.normalised or not self._writable()
                or self.ledger.trading_block() or self.unproven_probes() or not (await self._gate("entry")).allowed):
            return None
        async with self._workflow():
            # as buy(): the capital lock covers prepare through submit/confirm only; the
            # fill booking and the stop run after it, so protection never waits on options
            async with self._buy_capital(self._capital_lock) as acquired:
                if not acquired:
                    return None
                prep = await prepare(quote=quote)
                req = prep.get("req")
                if req is None:
                    return None
                try:
                    got = await self._send_probe(req, prep)
                finally:
                    self.broker.drop_probe_lane(req.client_order_id)
            if not isinstance(got, tuple):
                return got
            intent, order = got
            try:
                res = await self._finish(intent, order, probe_initial=True)
            except Exception as e:  # noqa: BLE001 - risk (4): the order may be at IBKR; never "not sent"
                # risk on 39a8d78 (iii): the sticky hold FIRST, before the freeze and the page
                self._hold_all_writes(intent.client_order_id, f"the probe was sent and booking it failed "
                                      f"({type(e).__name__})")
                self._freeze_probe(intent.client_order_id, f"probe {intent.client_order_id} sent; booking failed")
                await self.alert("critical", f"{intent.symbol}: IBKR probe sent, booking failed",
                                 self._q7b_page(buy_verified=False, stop=PROBE_STOP_UNVERIFIED,
                                                observed="booking_failed"),
                                 key=f"probe-finish:{intent.client_order_id}")
                _reason_of(e)                   # the raw detail: server-only log
                return ExecResult(intent.intent_id, intent.symbol, IntentStatus.SUBMITTED, reason=str(e))
            if res.filled_qty > 0:
                await self._verify_probe_stop(intent.symbol, intent.client_order_id)
            return res

    PROBE_PROOF_KEY = "ibkr_probe_stop_proven:"
    PROBE_PROOF_MARK_TRIES = 3       # tester q4 on 3179d2b: a mark that moved during the proof re-proves

    def _probe_mark(self) -> Any:
        """The broker's change mark (``probe_event_mark``); None = unknown = no proof."""
        fn = getattr(self.broker, "probe_event_mark", None)
        try:
            return fn() if callable(fn) else None
        except Exception:  # noqa: BLE001 - unknown mark = no proof
            return None
    PROBE_PROOF_MAX_AGE_S = 60.0     # risk on 335cbf1 (4): an older strict stop proof is no proof
    def unproven_probes(self) -> list[OrderIntent]:
        """Risk (c), durable: every probe intent that may hold a share (in flight, unknown,
        or with any fill) and has no recorded strict stop proof. Derived from the ledger,
        so a crash between the fill booking and the stop check still counts after a
        restart. Unreadable = one synthetic entry (entries stay frozen)."""
        try:
            out = []
            for it in self.ledger.list_intents(origin=self.PROBE_ORIGIN):
                if it.status == IntentStatus.QUEUED:
                    continue                    # never claimed = never sent
                # risk RULING on 3179d2b: no local closed / terminal / no-fill metadata and no
                # legacy ``settled`` record ever takes a sent probe out of the monitor (Stage 1)
                proof = self._kv_get(self.PROBE_PROOF_KEY + str(it.client_order_id))
                if not proof or not self._probe_proof_current(proof):
                    out.append(it)
            return out
        except Exception:  # noqa: BLE001 - unknown = frozen
            return [None]  # type: ignore[list-item]

    def _coverage_epoch(self) -> str | None:
        """Risk R1 / 3179d2b (6): the broker connection a strict stop proof is valid on: the
        IBKR client's ``coverage_epoch()`` (a random per-client nonce + the generation).
        None (no such method, an error, an empty answer) = no proof can be current."""
        fn = getattr(self.broker, "coverage_epoch", None)
        try:
            if callable(fn):
                v = fn()
                return v if isinstance(v, str) and v else None
        except Exception:  # noqa: BLE001 - unknown = no epoch = no proof
            return None
        return None            # risk on 3179d2b (6): a generation alone is not a process identity

    def _probe_proof_current(self, proof: Any) -> bool:
        """Risk R1: the durable proof KV never short-circuits verification after the
        connection changed: a proof recorded on another epoch (or without one, when the
        broker has epochs) is no proof; the next cycle re-verifies strictly, read-only."""
        if isinstance(proof, dict) and proof.get("failed"):
            return False                        # risk (c): invalidated by a loss / adverse re-check
        epoch = self._coverage_epoch()
        if epoch is None:
            return False                        # risk on 3179d2b (6): missing / unknown epoch = no proof
        if not (isinstance(proof, dict) and proof.get("epoch") == epoch):
            return False
        # risk on 335cbf1 (4): proof age is a hard validity limit, on this process's monotonic
        # clock (the epoch already ties a proof to this process and connection generation)
        # risk on 533407f: the proof is bound to the broker change mark it was taken at; any
        # order / fill / position event since (or an unknown mark) makes it no proof on read
        mark = self._probe_mark()
        if mark is None or "mark" not in proof or proof.get("mark") != mark:
            return False
        mono = proof.get("mono")
        if type(mono) not in (int, float):
            return False
        age = _time.monotonic() - float(mono)
        return 0 <= age <= self.PROBE_PROOF_MAX_AGE_S

    def filled_probes(self) -> list[OrderIntent]:
        """Risk (c): every probe intent that may still hold a share (any fill, not proven
        settled), proven or not. Unreadable = one synthetic None entry."""
        try:
            out = []
            for it in self.ledger.list_intents(origin=self.PROBE_ORIGIN):
                if it.status == IntentStatus.QUEUED:
                    continue                    # never claimed = never sent
                out.append(it)                  # Stage 1: never settled, never quiet (risk RULING)
            return out
        except Exception:  # noqa: BLE001 - unknown = frozen
            return [None]  # type: ignore[list-item]

    def invalidate_probe_proofs(self, why: str) -> int:
        """Risk (c): a connection loss or adverse event makes every stored stop proof stale
        IMMEDIATELY (entries freeze until a fresh strict re-verify). Returns how many
        probes may hold an unverified share."""
        n = 0
        for it in self.filled_probes():
            n += 1
            ref = "state" if it is None else str(it.client_order_id)
            if it is not None:
                try:
                    self._kv_set(self.PROBE_PROOF_KEY + ref, {"at": self.now().isoformat(), "symbol": it.symbol,
                                                              "epoch": None, "failed": why})
                except Exception:  # noqa: BLE001 - the freeze below still holds entries
                    logger.exception("probe proof invalidation not saved")
            self._freeze_probe(ref, f"probe {ref} stop unverified: {why}")
        return n

    async def recheck_probe_stops(self, refresh: bool = False) -> None:
        """Every cycle (and so on every boot): an unproven probe with a fill is re-verified
        strictly; until proven, entries stay frozen and the page repeats. ``refresh``
        (risk (c): the monitor, at most every 60 s, on order/fill/position events and on each
        new ready generation) re-verifies PROVEN probes too: a stop that went bad on the
        same connection invalidates the proof, freezes entries and pages. Read-only."""
        pending = self.filled_probes() if refresh else self.unproven_probes()
        if None not in pending:
            # lead M4e: ONLY a positively readable ledger result (a readable empty one too) ends
            # the "probe-stop:state" episode, before the early return
            self._incident_episode_reset("probe-stop:state")
        if not pending:
            return
        for it in pending:
            if it is None:
                self._freeze_probe("state", "the probe ledger state is unreadable")
                await self.alert("critical", "IBKR probe state unreadable",
                                 "The ledger could not be read to prove the probe's stop. New entries are paused.",
                                 key="probe-stop:state")
            elif (_f((it.meta or {}).get("filled_qty")) <= 0
                  and it.status in (IntentStatus.SUBMITTING, IntentStatus.SUBMITTED)):
                self._freeze_probe(it.client_order_id, f"probe {it.client_order_id} outcome unresolved")
            else:      # risk RULING on 3179d2b: filled, terminal or unknown = the strict stop proof or a page
                filled = _f((it.meta or {}).get("filled_qty")) > 0 or it.status in (
                    IntentStatus.FILLED, IntentStatus.PARTIALLY_FILLED)
                await self._verify_probe_stop(it.symbol, it.client_order_id, filled=filled)

    async def _send_probe(self, req: OrderRequest, prep: dict[str, Any]
                          ) -> tuple[OrderIntent, BrokerOrder] | ExecResult | None:
        ref = req.client_order_id
        try:
            [iid] = self.ledger.enqueue_intents([NewIntent(
                symbol=req.symbol, side="buy", dedupe_key=f"ibkr-probe:{ref}", client_order_id=ref,
                origin=self.PROBE_ORIGIN, reference_price=Decimal(str(req.limit_price)),
                session_date=self.session_date(), expires_at=prep.get("not_after"), meta={"ibkr_probe": True})])
            intent = self.ledger.claim_intent(iid, check_thesis=False)
            if intent.client_order_id != ref:
                raise LedgerError("the probe intent does not carry the probe ref")
        except Exception as e:  # noqa: BLE001 - not booked = not sent
            await self.alert("critical", "IBKR stage 1 probe not sent",
                             f"The ledger could not record probe {ref} ({_page_reason(e)}); nothing was "
                             "sent and the ticket is unchanged.", key=f"probe-ledger:{ref}")
            return None
        try:
            return intent, await self._place_and_wait(req, probe_ref=req.client_order_id)
        except Exception as e:  # noqa: BLE001 - every failure pages; an unknown one stays unresolved
            return await self._probe_failed(intent, e)

    async def _probe_failed(self, intent: OrderIntent, e: Exception) -> ExecResult:
        ref = intent.client_order_id
        # lead M10 / Risk 7 (B11): the hook LOOKUP and the call are both inside the guard; a
        # raising accessor or callable, None, a non-bool or no hook are all unknown
        try:
            handed = getattr(self.broker, "probe_handed", None)
            h = handed() if callable(handed) else None
        except Exception:  # noqa: BLE001 - unknown = it may be at IBKR
            h = None
        # R-H (B12): the LOCAL positive submit result is acceptance proof that needs no ledger read
        submitted = self._probe_submitted.get(ref)
        if submitted is not None or h is not False:
            # R-H (B12): the conservative latch FIRST, before any fallible ledger / page work;
            # worded by the evidence in hand (never "nothing is at IBKR")
            if submitted is not None:
                observed, why = "buy_failed_after_acceptance", "the probe BUY failed after it was accepted"
            elif h is True:
                observed, why = "buy_failed_after_handoff", "the probe BUY failed after its handoff"
            else:
                observed, why = "buy_failed_after_possible_handoff", "the probe BUY failed after a possible handoff"
            self._hold_all_writes(ref, f"{why} ({type(e).__name__})")
            try:
                cur = self.ledger.get_intent(intent.intent_id)
                if cur is not None and cur.status == IntentStatus.SUBMITTING:
                    # risk on B12 (6): a positively accepted order is SUBMITTED with its broker id
                    # (never downgraded to AMBIGUOUS); only an unproven handoff is AMBIGUOUS
                    if submitted is not None:
                        self.ledger.ack_intent(intent.intent_id, IntentStatus.SUBMITTED, broker_order_id=submitted)
                    else:
                        self.ledger.ack_intent(intent.intent_id, IntentStatus.AMBIGUOUS, error=str(e))
            except Exception:  # noqa: BLE001 - the latch above holds; the resolver re-reads IBKR
                logger.exception("probe %s: ledger update after a possible handoff failed", ref)
            _reason_of(e)                       # the raw detail: server-only log
            try:
                await self.alert("critical", "IBKR stage 1 probe outcome unknown",
                                 self._q7b_page(buy_verified=False, stop=PROBE_STOP_UNVERIFIED, observed=observed),
                                 key=f"probe-unknown:{ref}")    # risk on B8 (4): family
            except Exception:  # noqa: BLE001 - the latch above holds
                logger.exception("probe %s: outcome-unknown page failed", ref)
            return ExecResult(intent.intent_id, intent.symbol, IntentStatus.AMBIGUOUS, reason=str(e))
        cur = self.ledger.get_intent(intent.intent_id)
        if cur is not None and cur.status in (IntentStatus.SUBMITTED, IntentStatus.PARTIALLY_FILLED):
            # Risk 7 (B11): an accepted ledger is proof of the handoff even when the hook says False
            self._hold_all_writes(ref, f"the probe BUY failed after it was accepted ({type(e).__name__})")
            _reason_of(e)
            await self.alert("critical", "IBKR stage 1 probe outcome unknown",
                             self._q7b_page(buy_verified=False, stop=PROBE_STOP_UNVERIFIED,
                                            observed="buy_failed_after_acceptance"),
                             key=f"probe-unknown:{ref}")
            return ExecResult(intent.intent_id, intent.symbol, IntentStatus.AMBIGUOUS, reason=str(e))
        # lead M10 (B10): "nothing is at IBKR" needs probe_handed() exactly False AND the
        # positive known-rejection proof; None / a non-bool / no hook = unknown (family page)
        known = h is False and isinstance(e, BrokerError) and not e.uncertain
        status = IntentStatus.REJECTED if known else IntentStatus.AMBIGUOUS
        if cur is not None and cur.status == IntentStatus.SUBMITTING:
            self.ledger.ack_intent(intent.intent_id, status, error=str(e),
                                   meta=self._code_meta("broker_rejected", str(e)) if known else None)
        await self.alert("critical", "IBKR stage 1 probe not sent" if known else "IBKR stage 1 probe outcome unknown",
                         f"Probe {intent.client_order_id}: {_page_reason(e)}. " + (
                             "Nothing is at IBKR; a new probe needs a new operator approval." if known else
                             f"Not resent; it is resolved against IBKR every tick. {PROBE_STOP_UNVERIFIED}"),
                         # risk on B8 (4): only a known not-sent outcome stays outside the family
                         key=(f"probe-failed:{intent.client_order_id}" if known
                              else f"probe-unknown:{intent.client_order_id}"))
        return ExecResult(intent.intent_id, intent.symbol, status, reason=str(e),
                          code="broker_rejected" if known else "")

    def _freeze_probe(self, ref: str, why: str) -> None:
        freeze = getattr(self.broker, "freeze_entries", None)
        if freeze is not None:
            try:
                freeze("probe_stop", why)
            except Exception as e:  # noqa: BLE001 - the durable ledger state still blocks entries
                logger.warning("probe freeze failed: %s", e)

    def _probe_protection_failed(self, it: OrderIntent, why: str, exc: BaseException | None = None) -> None:
        """Risk on 39a8d78 (iii): any probe grant / lane / protection / booking failure after
        the BUY holds every write FIRST (in memory, then durable), synchronously, before any
        page or other I/O; then the entry freeze and the private incident record. A failure of
        either never un-holds."""
        ref = str(it.client_order_id)
        self._hold_all_writes(ref, why)
        logger.error("IBKR probe %s protection failed: %s", ref, why)
        try:
            self._freeze_probe(ref, f"probe {ref}: {why}")
        except Exception:  # noqa: BLE001 - every write is already held
            logger.exception("probe entry freeze not saved")
        raw = getattr(exc, "raw", None)
        if raw is not None:
            try:              # private, server-side only: both raw prices and the evidence ids
                # security ruling (a) on B4: raw detail stays, but every string is secret-redacted
                from stock_agent.logging_setup import redact_text

                def _red(v: Any) -> Any:
                    if isinstance(v, str):
                        return redact_text(v, [], include_config_secrets=True)
                    if isinstance(v, dict):
                        return {k: _red(x) for k, x in v.items()}
                    if isinstance(v, (list, tuple)):
                        return [_red(x) for x in v]
                    return v
                self._kv_set("exec.probe_incident." + ref,
                             {"at": self.now().isoformat(), "why": _red(why), **_red(dict(raw))})
            except Exception:  # noqa: BLE001
                logger.exception("probe incident record not saved")

    async def _probe_protection_page(self, it: OrderIntent, why: str, order: BrokerOrder,
                                     exc: BaseException | None = None, *, cause: str = "lane") -> None:
        # Risk q7b addendum (exact, supersedes the 39a8d78 (C) wording): +1 only when proved
        ref = str(it.client_order_id)
        verified = (not isinstance(exc, _ProbeFillContradiction) and self._probe_buy_verified(ref))
        self._audit_stop_handoff(ref, cause)
        # risk on scenario C / 3721d2e (5): the incident is remembered ONLY when it is the
        # attributable lane/sink non-handoff (positive evidence, a known attempt and
        # generation) AND the page's delivery was acknowledged; anything else pages again
        self._paged_incidents().pop(ref, None)
        observed = self._probe_stop_observed(ref)
        dur = self._durable_observation()      # risk on B5 (2): ONE snapshot keys and renders
        inc = self._stop_incident(ref, cause, (verified, PROBE_STOP_UNVERIFIED, observed), durable=dur)
        tok = _PAGE_INCIDENT.set(inc)          # risk on B6 (4): the identity end to end
        try:
            ok = await self.alert("critical", f"{it.symbol}: IBKR probe stop refused",
                                  self._q7b_page(buy_verified=verified, stop=PROBE_STOP_UNVERIFIED, observed=observed,
                                                 durable=dur),
                                  key=f"probe-lane:{ref}")
        finally:
            _PAGE_INCIDENT.reset(tok)
        if ok and inc is not None:
            self._paged_incidents()[ref] = inc

    def _stop_incident(self, ref: str, cause: str, facts: tuple[Any, ...], *,
                       durable: bool | None) -> dict[str, Any] | None:
        """The same-cause identity of a lane/sink non-handoff, or None (not attributable).
        Risk on B4 (2): the FULL outward identity: ref, typed cause, lane attempt, generation,
        coverage epoch, broker event mark, durable status and the page's facts (buy
        verified, stop text, observed); an unknown epoch or mark = not attributable. Risk on
        B5 (2): ``durable`` is the caller's ONE typed durability observation (exact True /
        exact False / None = unknown); unknown = not attributable (never deduped)."""
        if durable is None or cause not in ("lane", "sink") or not self._stop_not_handed(ref):
            return None
        try:
            fn = getattr(self.broker, "probe_stop_incident", None)
            ev = fn(ref) if fn is not None else None
            if not isinstance(ev, dict) or ev.get("ref") != ref or not ev.get("attempt") or ev.get("gen") is None:
                return None
            epoch, mark = self._coverage_epoch(), self._probe_mark()
            if epoch is None or mark is None:
                return None
            return {"cause": cause, "durable": durable, "ref": ref,
                    "attempt": ev["attempt"], "gen": ev["gen"], "epoch": epoch, "mark": mark,
                    "facts": tuple(facts)}
        except Exception:  # noqa: BLE001 - unknown = not attributable
            return None

    def _same_incident(self, ref: str, why: Any, prior: dict[str, Any] | None, facts: tuple[Any, ...], *,
                       durable: bool | None) -> bool:
        """Risk on 3721d2e (5) / B4 (2): suppress a re-proof page only for the same ref AND
        attempt, an unchanged generation, coverage epoch, event mark, durable status and page
        facts, a typed "stop not listed" result read coherently on exactly that generation /
        epoch / mark, and an acknowledged first page."""
        if not isinstance(prior, dict) or not isinstance(why, StopNotListed):
            return False
        now = self._stop_incident(ref, prior.get("cause", ""), facts, durable=durable)
        return (now is not None and now == prior and why.ref == ref
                and why.attempt == prior["attempt"] and why.gen == prior["gen"]
                and why.epoch is not None and why.epoch == prior["epoch"]
                and why.mark is not None and why.mark == prior["mark"])

    def _reproof_identity(self, ref: str, why: Any, prior: dict[str, Any] | None, facts: tuple[Any, ...], *,
                          durable: bool | None) -> dict[str, Any] | None:
        """Risk on B6 (4): the full identity of a re-proof page (the attributable incident plus
        the typed result's own ref / attempt / generation / epoch / mark), or None (unknown:
        never suppressed downstream)."""
        if not isinstance(why, StopNotListed):
            return None
        cause = prior.get("cause", "") if isinstance(prior, dict) else ""
        inc = self._stop_incident(ref, cause, facts, durable=durable)
        if inc is None or why.ref != ref or why.epoch is None or why.mark is None:
            return None
        return {**inc, "result": {"ref": why.ref, "attempt": why.attempt, "gen": why.gen,
                                  "epoch": why.epoch, "mark": why.mark, "text": str(why)}}

    def _probe_epoch_locked(self) -> bool:
        """Risk q7b oracle (B2): from the moment a probe BUY frame may have been handed (the
        broker says so, or the ledger holds any claimed probe intent, which survives a restart)
        the bot makes ZERO further order writes for the life of the epoch: no cancel, replace,
        re-place, retry, exit or new order. Only the probe's own BUY and the trusted lane's one
        initial stop pass (their call sites exempt them). Unknown = locked."""
        try:
            handed = getattr(self.broker, "probe_handed", None)    # Risk 7 (B11): lookup guarded too
            h = handed() if callable(handed) else None
            if h is not False and h is not None and bool(h):
                return True
            # R-H (B12): on a probe-capable broker a missing / None / non-bool hook is unknown = locked
            if h is not False and callable(getattr(self.broker, "prepare_probe", None)):
                return True
        except Exception:  # noqa: BLE001 - unknown = it may be at IBKR
            return True
        return bool(self.filled_probes())

    def hold_for_unknown_probe(self, why: str) -> None:
        """R-H (B12): the scheduler's escaped probe-failure path requests the SAME all-writes
        latch (hold only: it grants nothing and sends nothing)."""
        self._hold_all_writes("send", why)

    def _probe_ref_for(self, symbol: str) -> str:
        try:
            for it in self.filled_probes():
                if it is not None and it.symbol == symbol:
                    return str(it.client_order_id)
        except Exception:  # noqa: BLE001
            pass
        return "state"

    def _probe_buy_verified(self, ref: str) -> bool:
        """Only the adapter's own authoritative evidence of exactly one filled share counts."""
        ev = getattr(self.broker, "probe_fill_evidence", None)
        try:
            return callable(ev) and ev(ref).get("qty") == Decimal(1)
        except Exception:  # noqa: BLE001 - not proved = the weaker form
            return False

    async def _probe_write_refused(self, symbol: str, what: str, stop_text: str) -> None:
        """Latch FIRST (sticky all-writes hold), then the entry freeze, then the exact page."""
        ref = self._probe_ref_for(symbol)
        why = f"Stage 1 after the probe: a bot {what} for {symbol} was refused"
        self._hold_all_writes(ref, why)
        try:
            self._freeze_probe(ref, f"probe {ref}: {why}")
        except Exception:  # noqa: BLE001 - every write is already held
            logger.exception("probe entry freeze not saved")
        await self._probe_hold_page(ref, symbol, what, stop_text, "write_refused")

    async def _probe_stop_unverified(self, symbol: str, what: str, detail: BaseException | None = None,
                                     observed: str | None = None) -> None:
        """Risk rulings on the 3721d2e replay (F-q2, item 7): on the Stage 1 path (the epoch
        is probe-locked) a protective-stop problem never pages the generic "stop not in
        place / could not be placed" (an absence claim: the stop may still exist, e.g.
        PendingSubmit) nor "will be re-placed" (no automatic repair in Stage 1). Latch FIRST,
        then the entry freeze, then the strict incident body with "Status or coverage
        unverified." (or the exact local-only warning). Raw detail: server-only log."""
        if detail is not None:
            _reason_of(detail)                    # the raw detail: server-only log
        ref = self._probe_ref_for(symbol)
        why = f"Stage 1 after the probe: the protective stop of {symbol} is unverified ({what})"
        self._hold_all_writes(ref, why)
        try:
            self._freeze_probe(ref, f"probe {ref}: {why}")
        except Exception:  # noqa: BLE001 - every write is already held
            logger.exception("probe entry freeze not saved")
        await self._probe_hold_page(ref, symbol, f"stop {what}", PROBE_STOP_UNVERIFIED, observed)

    async def _probe_hold_page(self, ref: str, symbol: str, cause: str, stop: str, observed: str | None) -> None:
        """Risk item 5 (3:41 PM, lead): a probe-path incident page is suppressed ONLY for the
        same outward incident: the same ref and typed cause, the same lane attempt and
        connection generation / epoch (``probe_page_identity``, all known), unchanged durable
        status, buy evidence and broker event mark, the same body, AND an acknowledged
        (exactly True) earlier page. Anything unknown, changed or unacknowledged pages again."""
        buy = self._probe_buy_verified(ref)
        dur = self._durable_observation()      # risk on B5 (2): ONE snapshot keys and renders
        body = self._q7b_page(buy_verified=buy, stop=stop, observed=observed, durable=dur)
        key = f"probe-hold:{ref}:{cause}"
        ident: dict[str, Any] | None = None
        try:
            fn = getattr(self.broker, "probe_page_identity", None)
            ev = fn(ref) if callable(fn) else None
            if (isinstance(ev, dict) and ev.get("ref") == ref and ev.get("attempt")
                    and ev.get("gen") is not None and ev.get("epoch")):
                mark = self._probe_mark()
                if mark is not None and dur is not None:
                    ident = {"ref": ref, "cause": cause, "attempt": ev["attempt"], "gen": ev["gen"],
                             "epoch": ev["epoch"], "durable": dur, "buy": buy,
                             "mark": mark, "body": body}
        except Exception:  # noqa: BLE001 - unknown identity = not the same incident
            ident = None
        paged = self.__dict__.setdefault("_probe_hold_paged", {})
        prior = paged.pop(key, None)
        if ident is not None and prior == ident:
            paged[key] = prior
            logger.critical("IBKR probe %s: %s; the same acknowledged incident was already paged", ref, cause)
            return
        tok = _PAGE_INCIDENT.set(ident)        # risk on B6 (4): the identity end to end
        try:
            ok = await self.alert("critical", f"{symbol}: IBKR probe incident", body, key=key)
        finally:
            _PAGE_INCIDENT.reset(tok)
        if ok and ident is not None:
            paged[key] = ident

    _NO_SNAPSHOT: Any = object()

    def _q7b_page(self, *, buy_verified: bool, stop: str, observed: str | None = None,
                  durable: Any = _NO_SNAPSHOT) -> str:
        """Risk on df08ece (6): every q7b alert consults the broker's durable status at page
        time (unknown / absent = unverified, the local-only text). Risk on B5 (2): a caller
        that keys a dedupe passes the SAME observation it keyed (``durable``)."""
        if durable is self._NO_SNAPSHOT:
            durable = self._durable_observation()
        return probe_q7b_page(durable_verified=durable is True, buy_verified=buy_verified, stop=stop,
                              observed=observed)

    def _durable_observation(self) -> bool | None:
        """Risk on B5 (2): the typed durability observation: exact True, exact False, or None
        (unknown: no such method, it raised, or it returned anything but a bool). Risk on B6
        (2): the attribute lookup itself (an adapter property may raise) is inside the guard."""
        try:
            dv = getattr(self.broker, "durable_hold_verified", None)
            if not callable(dv):
                return None
            v = dv()
        except Exception:  # noqa: BLE001 - unknown
            return None
        return v if type(v) is bool else None

    def _hold_all_writes(self, ref: str, why: str) -> None:
        """Risk pre-ruling (strict B): the first completed failed proof of a filled (or
        possibly filled) probe latches every write at the broker, own cancels and protective
        re-placement too; no grace, no retry. A failure here never un-latches (the broker
        latches in memory first)."""
        hold = getattr(self.broker, "hold_all_writes", None)
        if hold is None:
            return
        try:
            hold(f"probe {ref}: the stop proof failed ({why})")
        except Exception:  # noqa: BLE001 - the broker's in-memory latch is set before any I/O
            logger.exception("all-writes hold request failed")

    async def _verify_probe_stop(self, symbol: str, ref: str, *, filled: bool = True) -> bool:
        """Risk (1)/(6)/(c): the filled probe is protected only on the broker's strict proof
        (``verify_probe_stop``: fresh all-client read, exact reserved identity, raw working
        GTC stop covering exactly the bot's own shares, agreeing fresh positions). Proof is
        recorded durably; anything else freezes entries and pages (repeated every cycle and
        every boot until proven). A broker without the strict proof never proves it."""
        verify = getattr(self.broker, "verify_probe_stop", None)
        epoch = self._coverage_epoch()          # taken BEFORE the read: a change during it re-verifies
        why: str | None = "the stop proof did not run"
        for _attempt in range(self.PROBE_PROOF_MARK_TRIES):
            mark = self._probe_mark()           # tester q4 on 3179d2b: BEFORE each attempt
            try:
                meta = self.ledger.open_position_meta(symbol)
                stop = None if meta is None else meta.stop_price
                why = (await verify(symbol, stop) if verify is not None else "this broker cannot prove a probe stop")
            except Exception as e:  # noqa: BLE001 - unknown coverage = not protected
                why = f"the stop could not be verified ({type(e).__name__})"
            if why is not None:
                break
            if mark is None:
                why = "the broker event mark is unknown"
                break
            if self._probe_mark() == mark:      # nothing the proof depends on moved during it
                break
            why = "a broker order, fill or position event arrived during the stop proof"
            if getattr(self.broker, "hold_all_writes", None) is not None:
                break       # risk pre-ruling (strict B): an incoherent proof is a failed proof, no retry
        if why is None and epoch is None:
            why = "the broker connection epoch is unknown"
        if why is None and self._coverage_epoch() != epoch:   # risk on 335cbf1 (4): stale = discarded
            why = "the connection changed during the stop proof"
        if why is None:
            try:
                self._kv_set(self.PROBE_PROOF_KEY + ref, {"at": self.now().isoformat(), "symbol": symbol,
                                                          "epoch": epoch, "mono": _time.monotonic(),
                                                          "mark": mark})
            except Exception as e:  # noqa: BLE001 - proof not durable = not proven
                why = f"the stop is proven but the proof was not saved ({type(e).__name__})"
            else:
                # lead M4e: ONLY after the strict proof persisted does this ref's episode end
                self._incident_episode_reset(f"probe-stop:{ref}")
                return True
        # risk on bca40e6 (5): the sticky all-writes latch FIRST (in memory, then durable),
        # then the best-effort invalidation, freeze and page: none of them can delay it
        self._hold_all_writes(ref, why)
        try:                                   # risk (c): an adverse re-check kills a stored proof
            self._kv_set(self.PROBE_PROOF_KEY + ref, {"at": self.now().isoformat(), "symbol": symbol,
                                                      "epoch": None, "failed": why})
        except Exception:  # noqa: BLE001 - the freeze below holds entries
            logger.exception("probe proof invalidation not saved")
        try:
            self._freeze_probe(ref, f"probe {ref} filled without a verified stop: {why}")
        except Exception:  # noqa: BLE001 - every write is already latched; the page still goes
            logger.exception("probe entry freeze not saved")
        prior = self._paged_incidents().pop(ref, None)
        buy = filled and self._probe_buy_verified(ref)
        observed = self._probe_stop_observed(ref)
        dur = self._durable_observation()      # risk on B5 (2): ONE snapshot keys and renders
        if self._same_incident(ref, why, prior, (buy, PROBE_STOP_UNVERIFIED, observed), durable=dur):
            # risk on scenario C / 3721d2e (5): the same acknowledged incident (ref, attempt,
            # generation, cause, durable status) already paged: not a second outward page
            logger.critical("IBKR probe %s: re-proof failed (%s); same incident already paged", ref, why)
            return False
        tok = _PAGE_INCIDENT.set(self._reproof_identity(ref, why, prior, (buy, PROBE_STOP_UNVERIFIED, observed),
                                                        durable=dur))
        try:
            await self.alert("critical", f"{symbol}: IBKR probe filled, stop not verified" if filled else
                             f"{symbol}: IBKR probe outcome not verified",
                             self._q7b_page(buy_verified=buy, stop=PROBE_STOP_UNVERIFIED, observed=observed,
                                            durable=dur),
                             key=f"probe-stop:{ref}")
        finally:
            _PAGE_INCIDENT.reset(tok)
        return False

    async def buy(self, intent: OrderIntent) -> ExecResult:
        if intent.origin == self.PROBE_ORIGIN:
            return self._skip(intent, "an IBKR probe is sent only by its own lane", "probe_lane_only")
        if self.unproven_probes():
            return await self._hold(intent, "an IBKR probe may hold a share without a proven stop; entries are "
                                    "frozen", code="books_untrusted")
        if not self.normalised:
            return await self._hold(intent, "account clean-up has not finished; entries are held",
                                    code="cleanup_pending")
        if not self._writable():
            return await self._hold(intent, f"broker is read-only: {self._read_only_reason()}",
                                    code="broker_read_only")
        block = self.ledger.trading_block()
        if block:
            return await self._hold(intent, f"trading blocked: {block}", code="books_untrusted")
        gate = await self._gate("entry")
        if not gate.allowed:
            return await self._hold(intent, f"market gate: {gate.reason}", gate.next_open, code="market_closed")
        q = await self._quote(intent.symbol)
        ask = _f(q.ask) or _f(q.price)
        ref = _f(intent.reference_price)
        if ref > 0 and ask > ref * (1 + self.s.max_price_drift_pct):
            return self._skip(intent, f"price {ask:.2f} ran more than {self.s.max_price_drift_pct:.0%} above "
                                      f"the analysed {ref:.2f}", "price_ran_away")
        limit = round_price(ask * (1 + self.s.buy_limit_offset_pct))
        # Network refresh of an old quote/news proof happens here, outside the capital lock;
        # the binding recheck inside the lock is network-free.
        await self._refresh_research_proof(intent)
        try:
            async with self._buy_capital(self._capital_lock) as acquired:
                if not acquired:
                    return await self._hold(
                        intent, "capital reserved by another order; retrying next tick",
                        until=self.now() + timedelta(seconds=30), code="capital_lock_busy",
                    )
                # Held only from the fresh risk snapshot through submit/confirm, so the
                # options engine cannot authorise against the same free cash meanwhile.
                got = await self._authorise_and_submit_buy(intent, q, limit, ask)
        except BaseException as e:
            sym = getattr(e, "_exec_reprotect", None)
            if sym:
                await self._protect_symbol(sym)
            raise
        if isinstance(got, ExecResult):
            return got
        claimed, order, released = got
        res = await self._finish(claimed, order)
        if released and res.filled_qty <= 0:
            await self._protect_symbol(intent.symbol)
        if res.filled_qty > 0:
            grades = (f"; owner grade {claimed.meta.get('owner_conviction')}, "
                      f"model grade {claimed.meta.get('raw_conviction')}" if self._owner_marked(claimed) else "")
            if (claimed.meta or {}).get("starter") is True:
                grades += f"; starter (conviction {claimed.meta.get('starter_grade')})"
            await self.alert("info", f"Bought {intent.symbol}",
                             f"{res.filled_qty:g} shares at {res.avg_price or 0:.2f}{grades}", key=None)
        return res

    @contextlib.asynccontextmanager
    async def _buy_capital(self, lock):
        if lock is None:
            yield True
            return
        if not hasattr(lock, "generation"):
            async with lock:
                yield True
            return
        try:
            async with asyncio.timeout(0.25):
                await lock.acquire()
        except TimeoutError:
            yield False
            return
        try:
            yield True
        finally:
            lock.release()

    STARTER_RISK_CODES = ("starter_exposure_cap", "starter_exposure_unknown", "starter_prior_commitment_unresolved")

    @classmethod
    def _starter_code(cls, reasons: Any) -> str | None:
        """A starter-cap refusal keeps its own funnel code so the daily report names it."""
        return next((c for c in cls.STARTER_RISK_CODES if c in tuple(reasons or ())), None)

    def _starter_book(self, intent: OrderIntent) -> Any:
        """Open, in-flight and staged starter buys. Unreadable -> None (the risk gate refuses)."""
        from stock_agent.risk_manager import StarterBook

        try:
            return StarterBook(
                commitments=self.ledger.starter_commitments(now=self.now(), exclude_intent_id=intent.intent_id),
                staged=self.ledger.staged_starters(
                    conviction_setting(self.config, "MIN_CONVICTION"),
                    conviction_setting(self.config, "CONVICTION_FULL_SIZE_MIN"),
                    now=self.now(), exclude_intent_id=intent.intent_id),
            )
        except Exception as e:  # noqa: BLE001 - fail closed, never guess the starter book
            logger.warning("starter book unreadable for %s: %s", intent.symbol, e)
            return None

    async def _authorise_and_submit_buy(self, intent: OrderIntent, q: Any, limit: float, ask: float):
        from dataclasses import replace

        owner_marked = self._owner_marked(intent)
        if owner_marked:
            # Do network reads before the final in-lock directive proof. An opening
            # owner trade never cancels protection or any other issuer order.
            dist = await self._stop_distance(intent.symbol, ask)
        snap = await self._snapshot("pre-buy")
        if intent.symbol in getattr(snap, "blocked_symbols", frozenset()):
            return self._skip(intent, "symbol blocked by reconcile", "symbol_blocked")
        h = snap.holding(intent.symbol)
        if h is not None and h.qty < 0:
            return self._skip(intent, "account is short this symbol; cover first", "short_open")
        add = h is not None and h.qty > 0
        if add and self._bracket_mode():
            return self._skip(intent, "a top-up is not on the Stage 2 bracket path (one bracket per symbol)",
                              "top_up_not_on_bracket")
        if (add or intent.position_id) and (
            not add or h.meta is None or h.meta.position_id != intent.position_id
        ):
            return self._skip(intent, "top-up no longer matches the live position", "position_changed")
        owner_entry = None
        if owner_marked:
            el = await self._opening_owner_eligibility(intent, h)
            if el is None or el.owner_entry is None:
                reasons = tuple(getattr(el, "reasons", ())) or ("owner_directive_invalid",)
                if set(reasons) <= self.OWNER_RESEARCH_TRANSIENT:
                    return await self._hold(intent, ", ".join(reasons), code="research_inputs_pending")
                code = self._owner_skip_code(reasons)
                return self._skip(intent, ", ".join(reasons), code)
            owner_entry = el.owner_entry
        else:
            why, code = await self._research_verdict(intent, h)
            if why:
                if code == "research_inputs_pending":
                    return await self._hold(intent, why, code=code)
                return self._skip(intent, why, code)
        thesis = None
        last_filled_conviction = None
        initial_reaffirmation = False
        if add:
            thesis = self.ledger.get_thesis(intent.thesis_ids[0]) if len(intent.thesis_ids) == 1 else None
            draft = thesis.payload.get("draft") if thesis is not None else None
            if thesis is None or not thesis.actionable or thesis.symbol != intent.symbol or not isinstance(draft, dict) or (
                draft.get("direction") != "BUY"
            ):
                return self._skip(intent, "top-up requires a linked BUY thesis", "top_up_thesis_direction")
            last_filled_conviction, may_initialize = self.ledger.top_up_baseline(intent.position_id)
            initial_reaffirmation = (
                may_initialize and thesis.role == ThesisRole.HELD_REVIEW
                and "/" in thesis.source and thesis.payload.get("legacy_v0") is not True
            )
        entry_thesis = None
        if not add and not owner_marked:
            # Bind the final gate to the ledger's thesis grades, not the staged meta copy. An
            # ordinary opening buy with no (or an unreadable) linked thesis is refused.
            entry_thesis = self.ledger.linked_entry_thesis(intent.symbol, intent.thesis_ids)
            if entry_thesis is None:
                return self._skip(intent, "opening buy requires its linked thesis", "research_stale")
        if not owner_marked:
            dist = await self._stop_distance(intent.symbol, ask)
        ti = self._trade_intent(intent, limit, q, dist, add_thesis=thesis, entry_thesis=entry_thesis,
                                last_filled_conviction=last_filled_conviction,
                                initial_reaffirmation=initial_reaffirmation)
        controls = self._risk_controls()
        if owner_entry is not None:
            controls = replace(controls, owner_entry=owner_entry, owner_option_scope=self._owner_option_scope(owner_entry))
        grade = ti.effective_conviction if add or owner_entry is not None else sizing_grade(
            ti.raw_conviction, ti.effective_conviction, self.config)
        starter = not add and owner_entry is None and is_starter(grade, self.config)
        if starter:
            if entry_thesis is None or not primary_evidence_flags(
                    entry_thesis.payload, fallback_as_of=entry_thesis.generated_at)[1]:
                return self._skip(intent, f"starter (conviction {grade}) needs at least one cited, dated "
                                  "primary evidence item: starter_no_primary_evidence",
                                  "starter_no_primary_evidence")
            # The exposure check reads the book before the ledger claim (it needs the live
            # book, so it cannot run inside the claim transaction). The scheduler's capital
            # lock around snapshot -> risk -> claim -> submit keeps starters sequential.
            controls = replace(controls, starter_book=self._starter_book(intent))
        qty = int(self.risk.propose_equity_qty(snap, ti, now=self.now(), controls=controls))

        if qty < 1:
            why = self.risk.evaluate_trade(snap, replace(ti, qty=Decimal(1)), now=self.now(), controls=controls)
            starter_code = self._starter_code(why.reasons)
            text = "risk sizing gave less than one share" + (": " + "; ".join(why.reasons) if why.reasons else "")
            if starter_code == "starter_exposure_cap":
                text = (f"starter (conviction {grade}) exposure cap "
                        f"({float(self.config.STARTER_MAX_EXPOSURE_PCT):.0%} of equity, open + pending starters) "
                        f"reached: starter_exposure_cap")
            return self._skip(intent, text, starter_code or "risk_size_zero",
                              risk_reasons=list(why.reasons or ()))

        if self._bracket_mode():
            # Risk quantity addendum (28 Dec 2026): exactly max_parent_qty (1) whole share per
            # bracket; no envelope, or one share above the per-order cap = skip, no order
            env = self.broker.stage2_envelope()
            cap = getattr(env, "max_parent_qty", None)
            if type(cap) is not int or cap != 1:
                return self._skip(intent, "the Stage 2 envelope has no max_parent_qty of 1", "bracket_qty_unpinned")
            if Decimal(str(limit)) * cap > env.max_order_usd:
                return self._skip(intent, f"one share at {limit} is above the per-order cap {env.max_order_usd}",
                                  "bracket_share_over_cap")
            qty = cap
        ti = replace(ti, qty=Decimal(qty))
        verdict = self.risk.evaluate_trade(snap, ti, now=self.now(), controls=controls)
        if not verdict.ok:
            return self._skip(intent, "risk: " + "; ".join(verdict.reasons),
                              self._starter_code(verdict.reasons) or "risk_refused",
                              risk_reasons=list(verdict.reasons or ()))
        try:  # A14d: record that risk passed before anything can fail at the broker
            self.ledger.ack_intent(intent.intent_id, IntentStatus.QUEUED, meta={"passed_risk": True})
        except LedgerError:
            pass  # not QUEUED any more: claim below reports it
        self._funnel(intent, "passed_risk", qty=qty)
        try:
            claimed = self.ledger.claim_intent(
                intent.intent_id, top_up_session=self.session_date() if add else None,
                top_up_baseline_grade=ti.effective_conviction if initial_reaffirmation else None,
                new_stock_session=self.session_date() if not add else None,
                new_stock_limit=self.config.MAX_NEW_STOCK_POSITIONS_PER_SESSION if not add else None,
                **({"owner_entry": owner_entry} if owner_entry is not None else {}),
                **({"starter_limit": conviction_setting(self.config, "STARTER_MAX_PER_SESSION"),
                    "starter_grade": grade} if starter else {}),
            )
        except TopUpAlreadyToday as e:
            return self._skip(intent, str(e), "top_up_already_today")
        except NewStockEntryRefused as e:
            return self._skip(intent, str(e), e.code)
        except LedgerError as e:
            return ExecResult(intent.intent_id, intent.symbol, IntentStatus.SKIPPED, reason=str(e), code="duplicate")
        # Sizing takes bar/quote/book round trips; the entry window can close meanwhile
        # (e.g. a 12:50 half-day cutoff). Re-check right before the order goes out.
        gate = await self._gate("entry")
        if not gate.allowed:
            nxt = gate.next_open or (self.now() + timedelta(minutes=5))
            why = f"market gate at submit: {gate.reason}"
            self.ledger.ack_intent(claimed.intent_id, IntentStatus.QUEUED, error=why, next_attempt_at=nxt,
                                   meta=self._code_meta("market_closed", why))
            return ExecResult(intent.intent_id, intent.symbol, IntentStatus.QUEUED, reason=why, code="market_closed")
        if owner_entry is not None:
            # A veto, file edit, or expired quote can arrive while reading the
            # market clock. Re-read proof for this exact reservation at the wire.
            el = await self._opening_owner_eligibility(claimed, h)
            if el is None or el.owner_entry != owner_entry:
                reasons = tuple(getattr(el, "reasons", ())) or ("owner_directive_invalid",)
                if set(reasons) <= self.OWNER_RESEARCH_TRANSIENT:
                    return await self._hold(claimed, ", ".join(reasons), code="research_inputs_pending")
                code = self._owner_skip_code(reasons)
                return self._skip(claimed, ", ".join(reasons), code)
            controls = replace(self._risk_controls(), owner_entry=el.owner_entry,
                               owner_option_scope=self._owner_option_scope(el.owner_entry))
            verdict = self.risk.evaluate_trade(snap, ti, now=self.now(), controls=controls)
            if not verdict.ok:
                return self._skip(claimed, "risk: " + "; ".join(verdict.reasons), "risk_refused",
                                  risk_reasons=list(verdict.reasons))
        if verdict.allowed_existing_breaches if hasattr(verdict, "allowed_existing_breaches") else ():
            self.ledger.journal.append("risk.allowed_existing_breaches", intent_id=claimed.intent_id,
                                       symbol=intent.symbol, breaches=[
                                           {"kind": b.kind, "key": b.key, "value": str(b.value), "cap": str(b.cap)}
                                           for b in verdict.allowed_existing_breaches])
        req = OrderRequest(symbol=intent.symbol, side="buy", qty=qty, type="limit", time_in_force="day",
                           limit_price=limit, client_order_id=claimed.client_order_id,
                           position_intent="buy_to_open")
        if self._bracket_mode():
            from stock_agent.risk_manager import stop_price
            stop = round_price(float(stop_price(Decimal(str(limit)), dist)))
            return claimed, await self._place_bracket_and_wait(req, stop=stop), False
        if owner_marked:
            return claimed, await self._place_and_wait(req), False
        # A top-up cannot rest next to our own sell stop (Alpaca rejects a
        # potential wash trade), so the stop is cancelled and confirmed first
        # and re-placed for the whole position straight after.
        released = False
        try:
            for o in await self._open_orders(intent.symbol):
                if o.side == "sell":
                    await self._cancel_confirm(o)
                    released = True
            order = await self._place_and_wait(req)
        except BaseException as e:
            if released:
                e._exec_reprotect = intent.symbol  # re-protected by buy(), outside the capital lock
            raise
        return claimed, order, released

    RESEARCH_ORIGINS = frozenset({"weekly", "midweek", "prescan", "earnings", "news", "market_move"})

    # Gate reasons (research_gate.py / research_health.py) that only say a proof is old or a
    # provider blipped. They are refreshed before submit and, if still present, the buy is held
    # and retried (it expires at the session close) instead of being skipped.
    RESEARCH_REFRESHABLE = frozenset({"quote_stale_or_unavailable", "news_stale_or_unavailable"})
    RESEARCH_TRANSIENT = RESEARCH_REFRESHABLE | frozenset({
        "broker_book_unavailable", "research_health_unavailable", "llm_unavailable"})
    OWNER_RESEARCH_TRANSIENT = RESEARCH_TRANSIENT | frozenset({"owner_proof_unavailable"})
    RESEARCH_REFRESH_TIMEOUT_S = 10.0
    # Aggregate cap so N due buys can't stall monitor_tick by N x 10s: at most this many seconds
    # of proof refresh per rolling minute; past it, stale proofs take the transient hold path.
    RESEARCH_REFRESH_BUDGET_S = 15.0

    @staticmethod
    def _owner_marked(intent: OrderIntent) -> bool:
        meta = intent.meta or {}
        return (meta.get("adjustment_reason") == "owner_directive" or "owner_directive_added" in meta
                or "owner_stock_claim" in meta)

    def _owner_option_scope(self, proof):
        """Link broker exposure to the exact same-generation owned options structure."""
        from stock_agent.options_book import StructState, Structure
        from stock_agent.risk_manager import OwnerOptionScope

        get = getattr(self.options, "get", None)
        if get is None:
            return None
        structure_id = self.ledger.owner_option_claim_id(proof.symbol, proof.added)
        structure = get(structure_id) if structure_id is not None else None
        if (not isinstance(structure, Structure) or structure.id != structure_id
                or structure.source != "owner" or structure.underlying != proof.symbol
                or structure.owner_directive_added != proof.added.isoformat()
                or structure.state not in (StructState.PENDING, StructState.OPEN, StructState.CLOSING)
                or structure.qty <= 0 or len(structure.legs) != 2
                or any(leg.symbol[:-_OCC_LEN] != proof.symbol for leg in structure.legs)):
            return None
        positions = tuple(structure.expected_positions().items())
        if len(positions) != 2:
            return None
        order_ids = frozenset(cid for cid in (structure.open_order_id, structure.open_client_id,
                                             structure.close_order_id, structure.close_client_id) if cid)
        return OwnerOptionScope(proof.symbol, proof.added, positions, order_ids)

    @staticmethod
    def _owner_skip_code(reasons: tuple[str, ...]) -> str:
        return next((code for code in ("owner_directive_session_hold", "owner_directive_exited")
                     if code in reasons), "owner_directive_invalid")

    async def _notify_owner_stock_uncertainty(self, intent: OrderIntent) -> bool:
        meta = intent.meta or {}
        added = meta.get("owner_stock_claim")
        if added is None:
            return False
        if self.ledger.mark_owner_stock_uncertainty_notified(intent.symbol, date.fromisoformat(added)):
            await self.alert(
                "critical", f"{intent.symbol}: owner stock order outcome unknown",
                f"Owner grade {meta.get('owner_conviction')}; model grade {meta.get('raw_conviction')}. "
                f"The {added} stock entry remains reserved until order {intent.client_order_id} is reconciled. "
                "Reconcile the order with the broker before changing 'added' in the focus file to start a new generation.",
                key=f"owner-stock-uncertain-{intent.symbol}-{added}",
            )
        return True

    async def _eligibility(self, symbol: str, **kwargs: Any) -> Any:
        g = self._research_gate.is_entry_eligible(symbol, self.now(), **kwargs)
        if hasattr(g, "__await__"):
            g = await g
        return g

    async def _opening_owner_eligibility(self, intent: OrderIntent, holding: Any) -> Any:
        from stock_agent.research_gate import Eligibility, OwnerEntryProof

        if (self._research_gate is None or intent.origin != "prescan" or intent.position_id
                or (holding is not None and holding.qty != 0)):
            return None
        try:
            el = await self._eligibility(intent.symbol, allow_owner=True, reservation_id=intent.intent_id)
        except Exception as exc:
            logger.warning("Owner entry proof unavailable for %s (%s)", intent.symbol, type(exc).__name__)
            return Eligibility(False, ("owner_proof_unavailable",))
        if getattr(el, "ok", None) is not True:
            return el
        proof = getattr(el, "owner_entry", None)
        meta = intent.meta or {}
        if not isinstance(proof, OwnerEntryProof) or proof.lane != "stock":
            return Eligibility(False, ("owner_directive_wrong_proof_lane",))
        if proof.thesis_id not in intent.thesis_ids:
            return Eligibility(False, ("owner_directive_thesis_mismatch",))
        expected = {
            "adjustment_reason": "owner_directive", "owner_directive_added": proof.added.isoformat(),
            "owner_conviction": proof.effective_conviction, "raw_conviction": proof.raw_conviction,
            "effective_conviction": proof.effective_conviction,
        }
        mismatched = [field for field, value in expected.items() if meta.get(field) != value]
        if mismatched:
            return Eligibility(False, ("owner_directive_mismatch: " + ", ".join(mismatched),))
        return el

    def _blocking_reasons(self, g: Any) -> tuple[str, ...]:
        if getattr(g, "ok", None) is True:
            return ()
        return tuple(getattr(g, "reasons", ()) or ()) or ("research_gate_refused",)

    async def _refresh_research_proof(self, intent: OrderIntent) -> None:
        """Refresh an old quote/news proof before the binding recheck. Never raises."""
        if (self._research_gate is None or self._research_refresh is None
                or intent.origin not in self.RESEARCH_ORIGINS):
            return
        try:
            g = (await self._eligibility(intent.symbol, allow_owner=True, reservation_id=intent.intent_id)
                 if self._owner_marked(intent) else await self._eligibility(intent.symbol))
            if not set(self._blocking_reasons(g)) & self.RESEARCH_REFRESHABLE:
                return
            loop = asyncio.get_running_loop()  # same clock as asyncio.timeout
            clock = loop.time()
            start, spent = getattr(self, "_refresh_window", (clock, 0.0))
            if clock - start >= 60.0:
                start, spent = clock, 0.0
            budget = min(self.RESEARCH_REFRESH_TIMEOUT_S, self.RESEARCH_REFRESH_BUDGET_S - spent)
            if budget <= 0:
                logger.info("research proof refresh budget used up; %s waits for the next try", intent.symbol)
                return
            try:
                async with asyncio.timeout(budget):
                    r = self._research_refresh(intent.symbol, self.now())
                    if hasattr(r, "__await__"):
                        await r
            finally:
                self._refresh_window = (start, spent + loop.time() - clock)
        except (Exception, TimeoutError) as e:  # the recheck below decides; a refresh failure only means "still old"
            logger.warning("research proof refresh for %s failed: %s", intent.symbol, e)

    async def _research_recheck(self, intent: OrderIntent, holding: Any) -> str | None:
        return (await self._research_verdict(intent, holding))[0]

    async def _research_verdict(self, intent: OrderIntent, holding: Any) -> tuple[str | None, str]:
        """At submission, not just at proposal: the research gate must still pass (``ok``)
        with a BUY for this intent's thesis, and the intent must still match the position
        it was proven for. Returns (reason, code); reason None means go."""
        held = holding is not None and holding.qty > 0
        if intent.position_id:
            meta = self.ledger.open_position_meta(intent.symbol) if held else None
            if meta is None or meta.position_id != intent.position_id:
                return ("top-up was approved for a position that has since closed or reopened",
                        "position_changed")
        if self._research_gate is None or intent.origin not in self.RESEARCH_ORIGINS:
            return None, ""
        try:
            g = await self._eligibility(intent.symbol)
        except Exception as e:
            if intent.origin == "market_move" or intent.meta.get("scheduled_handoff") is True:
                logger.warning("research gate unavailable at submit for %s (%s)", intent.symbol, type(e).__name__)
                return "research gate unavailable at submit (retrying)", "research_inputs_pending"
            # A14a: a broken recheck must not block every buy. Degrade to the ledger's
            # current thesis: the intent still has to come from the newest thesis.
            logger.warning("research gate unavailable at submit (%s); using the ledger thesis", e)
            try:
                cur = self.ledger.current_thesis(intent.symbol)
            except Exception as le:
                return f"research gate and ledger thesis both unavailable: {e}; {le}", "research_stale"
            if cur is None or cur.thesis_id not in set(intent.thesis_ids or ()):
                return "research gate unavailable and the ledger has a newer thesis", "research_stale"
            draft = (getattr(cur, "payload", None) or {}).get("draft") or {}
            if not getattr(cur, "actionable", False) or str(draft.get("direction", "")).upper() != "BUY":
                return "research gate unavailable and the ledger thesis is not an actionable BUY", "research_stale"
            if any(i.side == "sell" and not i.terminal for i in self.ledger.list_intents(symbol=intent.symbol)):
                return "research gate unavailable and an exit is pending for this symbol", "research_stale"
            return None, ""
        if g is None or getattr(g, "direction", None) != "BUY":
            return "research gate no longer has a BUY for this symbol", "research_stale"
        if getattr(g, "thesis_id", None) not in set(intent.thesis_ids or ()):
            return "research gate's current thesis is not the one this intent was made from", "research_stale"
        blocking = self._blocking_reasons(g)
        if not blocking:
            return None, ""
        text = "research gate refused at submit: " + ", ".join(blocking)
        if set(blocking) <= self.RESEARCH_TRANSIENT:
            return text + " (retrying)", "research_inputs_pending"
        return text, "research_stale"

    async def _hold(self, intent: OrderIntent, reason: str, until: datetime | None = None,
                    code: str = "other") -> ExecResult:
        nxt = until or (self.now() + timedelta(minutes=5))
        if intent.expires_at is not None and nxt >= intent.expires_at:
            # Holds never alert; this one skip is the single blocked-buy message, so it names
            # what kept the buy waiting earlier (e.g. a research outage) as well as the last hold.
            cur = self.ledger.get_intent(intent.intent_id)
            prior = getattr(cur, "last_error", None) or ""
            why = reason + " (intent would expire)"
            if prior and prior != reason:
                why += f"; earlier held: {prior}"
            return self._skip(intent, why, "intent_expired", held_by=code)
        self.ledger.ack_intent(intent.intent_id, IntentStatus.QUEUED, error=reason, next_attempt_at=nxt,
                               meta=self._code_meta(code, reason))
        self._funnel(intent, "held", code, reason)
        return ExecResult(intent.intent_id, intent.symbol, IntentStatus.QUEUED, reason=reason, code=code)

    @staticmethod
    def _signal_at(intent: OrderIntent) -> datetime:
        """When the thesis behind the intent was generated (not when it was queued)."""
        raw = (intent.meta or {}).get("signal_at") or (intent.meta or {}).get("generated_at")
        if isinstance(raw, datetime):
            return raw
        if isinstance(raw, str):
            try:
                return datetime.fromisoformat(raw)
            except ValueError:
                pass
        return intent.created_at

    def _trade_intent(self, intent: OrderIntent, limit: float, q: Any, dist: Any, *,
                      add_thesis: ThesisRecord | None = None, last_filled_conviction: int | None = None,
                      initial_reaffirmation: bool = False, entry_thesis: ThesisRecord | None = None):
        from stock_agent.risk_manager import TradeIntent, TradeKind

        m = dict(intent.meta or {})
        add = add_thesis is not None
        if add:
            # The thesis/grade used for approval comes from the ledger, not
            # a stale or optimistic copy in a queued order's metadata.
            m.update(raw_conviction=add_thesis.payload.get("raw_conviction"),
                     effective_conviction=add_thesis.payload.get("effective_conviction"),
                     thesis_change=add_thesis.payload["draft"].get("thesis_change"))
        elif entry_thesis is not None:
            m.update(raw_conviction=entry_thesis.payload.get("raw_conviction"),
                     effective_conviction=entry_thesis.payload.get("effective_conviction"))
        kw: dict[str, Any] = dict(
            kind=TradeKind.ADD if add else TradeKind.BUY,
            symbol=intent.symbol,
            qty=Decimal(0),
            price=Decimal(str(limit)),
            sector=m.get("sector"),
            raw_conviction=m.get("raw_conviction"),
            effective_conviction=m.get("effective_conviction", m.get("conviction")),
            last_filled_conviction=last_filled_conviction,
            thesis_change=m.get("thesis_change") if add else None,
            initial_reaffirmation=initial_reaffirmation,
            stop_distance=dist.fraction,
            analysis_price=intent.reference_price,
            signal_at=add_thesis.generated_at if add else self._signal_at(intent),
            quote_at=getattr(q, "as_of", None),
        )
        if m.get("minimum_conviction") is not None:
            kw["minimum_conviction"] = int(m["minimum_conviction"])
        try:
            return TradeIntent(**kw, mark_price=Decimal(str(_f(q.price))))
        except TypeError:
            return TradeIntent(**kw)

    # ------------------------------------------------------------------- exit
    def _model_exit_key(self) -> str:
        return f"exec.model_exits.{self.session_date().isoformat()}"

    def _count_model_exit(self) -> None:
        self._kv_set(self._model_exit_key(), int(self._kv_get(self._model_exit_key(), 0) or 0) + 1)

    async def _replan_trim(self, intent: OrderIntent) -> float | str:
        """A queued risk trim is re-planned from a fresh, trusted book right before it
        sells: still the recommended symbol, and never more than the fresh quantity."""
        from stock_agent.risk_manager import TradeKind

        m = intent.meta or {}
        counters: dict[tuple[str, str], int] = {}
        for row in m.get("consecutive_closes") or []:
            try:
                kind, key, n = row
                counters[(str(kind), str(key))] = int(n)
            except (TypeError, ValueError):
                continue
        snap = await self._snapshot(f"trim replan {intent.symbol}")
        if not counters and intent.origin == "limit_drift":
            # Drift was confirmed at the close that queued this trim; re-check only that
            # the breach is still beyond its band on today's fresh book.
            need = int(getattr(self.risk.config, "RISK_DRIFT_CONFIRM_SESSIONS", 2))
            counters = {(b.kind, b.key): need
                        for b in self.risk.evaluate_portfolio(snap, controls=self._risk_controls())}
        delivery = intent.origin == "option_delivery"
        plan = self.risk.plan_remediation(snap, consecutive_closes=counters, broker_action=delivery,
                                          broker_symbol=m.get("delivery_symbol") if delivery else None,
                                          controls=self._risk_controls())
        if not plan:
            return "risk trim no longer needed on the fresh book"
        rec = plan[0]
        if rec.kind != TradeKind.SELL or str(rec.symbol).upper() != intent.symbol.upper():
            return f"fresh risk plan now recommends {rec.kind} {rec.symbol}, not this trim"
        qty = float(rec.qty)
        if qty <= 0:
            return "fresh risk plan sells nothing"
        return qty

    MARGIN_EPISODE_KEY = "a13.margin_trim_episode"  # ledger risk_state, written by the scheduler

    async def _replan_margin_trim(self, intent: OrderIntent) -> float | str:
        """A13e: a queued margin-buffer trim is re-planned on a fresh book right before it
        sells (risk.plan_margin_trim, force=True): same symbol, never more than the fresh
        or the queued quantity, never shares backing a short call."""
        from stock_agent.risk_manager import TradeKind

        planner = getattr(self.risk, "plan_margin_trim", None)
        if planner is None:
            return "risk has no margin trim planner"
        want_ep = (intent.meta or {}).get("margin_episode")
        if want_ep is not None:
            try:  # the scheduler persists the episode in the ledger's risk_state table
                cur_ep = (self.ledger.risk_state_get(self.MARGIN_EPISODE_KEY, {}) or {}).get("opened_at")
            except Exception as e:
                return f"margin episode unreadable: {e}"
            if cur_ep != want_ep:
                return "margin trim belongs to an earlier margin episode"
        snap = await self._snapshot(f"margin trim replan {intent.symbol}")
        try:
            controls = self._margin_controls(snap) if self._margin_controls else self._risk_controls()
        except Exception as e:
            logger.warning("margin controls unavailable, using entry controls: %s", e)
            controls = self._risk_controls()
        plan = tuple(planner(snap, controls=controls, force=True) or ())
        if not plan:
            return "margin trim no longer needed on the fresh book"
        rec = plan[0]  # weakest first: only the fresh plan's FIRST leg may sell now
        if rec.kind != TradeKind.SELL or str(rec.symbol).upper() != intent.symbol.upper():
            return f"fresh margin plan now trims {rec.symbol} first, not this leg"
        qty = float(rec.qty)
        return qty if qty > 0 else "fresh margin plan sells nothing of this symbol"

    async def exit(self, intent: OrderIntent) -> ExecResult:
        """Sell (part of) a long. Cancel our stop, confirm, sell, re-protect any rest."""
        rule = str((intent.meta or {}).get("rule") or "model")
        if self._probe_epoch_locked():      # q7b: no bot exit after the probe, held and paged
            await self._probe_write_refused(intent.symbol, "exit", PROBE_STOP_UNVERIFIED)
            return await self._hold(intent, "Stage 1 after the probe: every bot write is held",
                                    code="broker_read_only")
        if not self._exits_writable():
            return await self._hold(intent, f"broker is read-only: {self._read_only_reason()}",
                                    code="broker_read_only")
        if self._watch_only(intent.symbol):
            return self._skip(intent, "position was not opened by the bot (watch-only)", "symbol_blocked")
        gate = await self._gate("exit", rule=rule)
        if not gate.allowed:
            return await self._hold(intent, f"market gate: {gate.reason}", gate.next_open)
        if rule not in self.s.uncapped_exit_rules:
            n = int(self._kv_get(self._model_exit_key(), 0) or 0)
            if n >= self.s.max_model_exits_per_session:
                return await self._hold(intent, f"model exit cap ({self.s.max_model_exits_per_session}) reached "
                                                "this session")
        pos = await self.broker.get_position(intent.symbol)
        if pos is None or not pos.is_long:
            return self._skip(intent, "no long position at the broker")
        meta = self.ledger.open_position_meta(intent.symbol)
        if intent.position_id and meta is not None and meta.position_id != intent.position_id:
            return self._skip(intent, "position changed since the decision (position_id mismatch)")
        if rule == "model" and intent.origin in self.RESEARCH_ORIGINS:
            # Research exits are re-checked at submission (not protective or risk exits).
            if intent.position_id and meta is None:
                return self._skip(intent, "position metadata missing; the research exit is stale")
            if intent.thesis_ids:
                cur = self.ledger.current_thesis(intent.symbol)
                if cur is None or cur.thesis_id != intent.thesis_ids[0]:
                    return self._skip(intent, "a newer thesis replaced the one this exit was made from")
        want = (intent.meta or {}).get("qty")
        want_qty = float(want) if want is not None else pos.qty
        want_qty = min(want_qty, pos.qty)
        if intent.kind == "trim" and intent.origin in ("limit_drift", "option_delivery", "margin_buffer"):
            block = self.ledger.trading_block()
            if block:
                return await self._hold(intent, f"risk trim waits for trusted books: {block}", code="books_untrusted")
            fresh = await (self._replan_margin_trim(intent) if intent.origin == "margin_buffer"
                           else self._replan_trim(intent))
            if isinstance(fresh, str):
                return self._skip(intent, fresh)
            want_qty = min(want_qty, fresh)
        margin_trim = intent.origin == "margin_buffer"
        if margin_trim:
            # A13e: sized on the broker position read AFTER the fresh replan; never the
            # shares backing a short call, never shares reserved by someone else's order.
            pos = await self.broker.get_position(intent.symbol)
            if pos is None or not pos.is_long:
                return self._skip(intent, "no long position at the broker", "nothing_to_sell")
            want_qty = min(want_qty, pos.qty, float(await self._free_shares(intent.symbol, pos, own_only=True)))
        cap = self._manageable_cap(intent.symbol)
        if cap is not None:  # lead ruling 3: never sell the watch-only / operator lot
            want_qty = min(want_qty, cap)
        if want_qty <= 0:
            return self._skip(intent, "nothing to sell", "nothing_to_sell")
        group = self._bracket_group(intent.symbol)
        if group is not None:
            return await self._bracket_exit(intent, group, want_qty, rule)
        if not margin_trim:  # a margin trim never closes a short call to free shares
            await self._release_short_calls(intent.symbol, pos, want_qty)
        try:
            claimed = self.ledger.claim_intent(intent.intent_id, check_thesis=False)
        except LedgerError as e:
            return ExecResult(intent.intent_id, intent.symbol, IntentStatus.SKIPPED, reason=str(e))
        capped = rule not in self.s.uncapped_exit_rules
        try:
            filled, avg, last, confirmed = await self._sell_qty(
                intent.symbol, want_qty, claimed.client_order_id, reason=rule, own_only=margin_trim,
            )
        except BaseException as e:
            if capped:  # an order may have reached the broker: count it, never under-count
                self._count_model_exit()
            # the stop was cancelled for this exit: put it back before reporting the failure,
            # unless, on IBKR, a cancel is unproven (T3: send nothing new, keep what rests)
            if not (getattr(e, "cancel_unproven", False) and getattr(self._caps(), "name", "") == "ibkr"):
                await self._protect_symbol(intent.symbol)
            raise
        if last is None:
            # No sell order was placed, so no model-exit slot is used.
            await self._protect_symbol(intent.symbol)
            after = await self.broker.get_position(intent.symbol)
            if after is None or not after.is_long:
                # The resting stop filled while we were cancelling it: the exit is moot.
                why = "position closed by its stop while the exit was cancelling it"
                self.ledger.ack_intent(claimed.intent_id, IntentStatus.REJECTED, error=why)
                return ExecResult(claimed.intent_id, intent.symbol, IntentStatus.SKIPPED, reason=why)
            self.ledger.ack_intent(claimed.intent_id, IntentStatus.REJECTED, error="nothing sellable after cancel")
            await self.alert("warning" if capped else "critical", f"{intent.symbol}: exit not placed",
                             f"Exit ({rule}) placed no order (no usable quote or no free shares); "
                             "the stop has been re-placed.", key=f"exit-noorder-{intent.intent_id}")
            return ExecResult(claimed.intent_id, intent.symbol, IntentStatus.REJECTED, reason="nothing sellable")
        if capped:
            self._count_model_exit()
        res = await self._finish_sell(claimed, last, filled, avg, confirmed=confirmed)
        await self._protect_symbol(intent.symbol)
        if filled > 0:
            await self.alert("info", f"Sold {intent.symbol}", f"{filled:g} shares at {avg or 0:.2f} ({rule})")
        else:
            await self.alert("critical", f"{intent.symbol}: exit did not fill",
                             f"Exit ({rule}) did not fill; the stop has been re-placed.",
                             key=f"exit-nofill-{intent.intent_id}")
        return res

    async def _bracket_exit(self, intent: OrderIntent, g: dict, want_qty: float, rule: str) -> ExecResult:
        """Stage 2 (lead ruling after Risk's HOLD on d940dcef): the only bot exit is a
        price-only RAISE of the bracket's own native stop to just under the bid (below it by
        the envelope's exit margin), same order id and quantity. No SELL is ever sent. The
        intent is held and retried; each retry may only raise the stop again. Whole bracket
        only; with no trusted bid, or when the raise would not be upward, the stop is left."""
        from stock_agent.ibkr import bracket

        if _D(want_qty) != _D(g["qty"]):
            return self._skip(intent, f"a partial exit is not on the Stage 2 bracket path "
                              f"({want_qty:g} of {g['qty']})", "bracket_partial_exit")
        env = self.broker.stage2_envelope()
        try:
            q = await self._quote(intent.symbol, purpose="order_sizing")
        except ExecutionError:
            q = None
        bid = _f(q.bid) if q is not None else 0.0
        new = bracket.exit_stop(bid or None, g["stop_price"], env.exit_margin_pct) if env is not None else None
        if new is None:
            return await self._hold(intent, "the stop cannot be raised (no trusted bid, or the bid is within the exit "
                                    "margin of the stop); the native stop is left to work", code="bracket_leave_stop")
        try:
            await self.broker.bracket_modify(intent.symbol, leg="stop", price=float(new), last_price=bid)
        except BrokerError as e:
            why = f"the stop raise was {'not answered' if e.uncertain else 'refused'}: {_page_reason(e)}"
            await self.alert("critical" if e.uncertain else "warning", f"{intent.symbol}: exit not placed",
                             f"Exit ({rule}): {why}. Nothing else is sent; the native stop keeps working.",
                             key=f"exit-bracket-{intent.intent_id}")
            return await self._hold(intent, why, code="bracket_stop_raise_refused")
        await self.alert("info", f"{intent.symbol}: stop raised for exit",
                         f"Exit ({rule}): the native stop was raised to {new}; it sells when the price trades there.",
                         key=f"exit-stop-raise-{intent.intent_id}")
        return await self._hold(intent, f"the native stop was raised to {new} for the exit", code="bracket_stop_raised")

    async def _finish_sell(self, it: OrderIntent, last: BrokerOrder, filled: float, avg: float | None, *,
                           confirmed: BrokerOrder | None = None) -> ExecResult:
        status = IntentStatus.FILLED if filled > 0 else IntentStatus.CANCELLED
        cur = self.ledger.get_intent(it.intent_id)
        if cur is not None and cur.status == IntentStatus.SUBMITTING:
            self.ledger.ack_intent(it.intent_id, IntentStatus.SUBMITTED, broker_order_id=last.id)
        if confirmed is not None:
            await self._latch_confirmed_owner_exit(it.symbol, confirmed)
        self.ledger.ack_intent(it.intent_id, status, broker_order_id=last.id,
                               meta={"filled_qty": filled, "avg_price": avg})
        if filled > 0:
            self._signal_stock_fill(it.symbol)
        return ExecResult(it.intent_id, it.symbol, status, filled, avg, last.status, last.id)

    def _manageable_cap(self, symbol: str) -> float | None:
        """Holding.manageable_qty when the ledger tracks a managed quantity (live IBKR);
        None (no cap) for the implicit whole-position book. Only ever lowers a sell."""
        snap = self.ledger.last_snapshot() if hasattr(self.ledger, "last_snapshot") else None
        h = snap.holding(symbol) if snap is not None else None
        if h is None or (getattr(h, "managed_qty", None) is None and not getattr(h, "watch_only", False)):
            return None
        return float(h.manageable_qty)

    async def _latch_confirmed_owner_exit(self, symbol: str, order: BrokerOrder) -> None:
        """Keep the sell pending while checking flat, so neither owner lane can race it."""
        from stock_agent import research_focus

        at = order.filled_at
        if (order.symbol != symbol or order.side != "sell" or order.asset_class != "us_equity"
                or order.filled_qty <= 0 or at is None or at.utcoffset() is None
                or symbol not in research_focus.owner_backed(now=at.astimezone(ET))):
            return
        pos = await self.broker.get_position(symbol)  # on failure, leave SUBMITTED for recovery
        if pos is None or pos.qty == 0:
            self.ledger.record_confirmed_stock_flatten(symbol, filled_at=at, order_id=order.id)

    async def _free_shares(self, symbol: str, pos: BrokerPosition, *, own_only: bool = False) -> Decimal:
        """Shares we could sell after cancelling sell orders (only the bot's own when
        own_only); excludes shares the broker holds as cover for short calls."""
        free = pos.qty_available + sum(_f(o.remaining_qty) for o in await self._open_orders(symbol)
                                       if o.side == "sell" and not _is_option(o.symbol)
                                       and (not own_only or _is_own(o)))
        return _D(min(free, pos.qty))

    async def _release_short_calls(self, symbol: str, pos: BrokerPosition, want_qty: float) -> None:
        """A6: shares backing a short call are never sold; close the call first if needed."""
        free = await self._free_shares(symbol, pos)
        if _D(want_qty) <= free:
            return
        if self.options is None:
            raise ExecutionError("shares are locked by a short call and no options manager is available")
        for leg in await self._short_calls(symbol):
            result = await self.options.close_short_call(leg.symbol)
            if not getattr(result, "filled", False):
                raise ExecutionError(f"short call {leg.symbol} did not close: {getattr(result, 'reason', '')}")

    async def _short_calls(self, symbol: str) -> list[BrokerPosition]:
        out = []
        for p in await self.broker.get_positions():
            if p.is_option and p.qty < 0 and p.symbol.startswith(symbol) and "C" in p.symbol[len(symbol):]:
                rest = p.symbol[len(symbol):]
                if len(rest) == 15 and rest[6] == "C":
                    out.append(p)
        return out

    async def _sell_qty(self, symbol: str, qty: float, cid: str, *, reason: str, own_only: bool = False
                        ) -> tuple[float, float | None, BrokerOrder | None, BrokerOrder | None]:
        """Cancel our sell orders, confirm, then sell up to `qty` (capped at free shares)."""
        for o in await self._open_orders(symbol):
            # Foreign sells (TWS / phone) are watch-only on every broker (I22).
            if o.side == "sell" and _is_own(o):
                await self._cancel_confirm(o)
        pos = await self.broker.get_position(symbol)
        if pos is None or not pos.is_long:
            return 0.0, None, None, None
        whole = min(_floor(qty), pos.free_whole_qty, _floor(_D(str(await self._own_qty(pos)))))
        frac = 0.0
        if self._caps().fractional_shares and _D(qty) >= _D(pos.qty):  # selling everything: include any fraction
            frac = float(_D(pos.qty) - pos.whole_qty)
            if _D(frac) > _D(pos.qty_available) - whole:
                frac = 0.0
        filled, notional, last, confirmed = 0.0, 0.0, None, None
        if whole >= 1:
            q = None
            try:
                q = await self._quote(symbol, purpose="order_sizing")
            except ExecutionError:
                q = None
            if q is not None:
                bid = _f(q.bid) or _f(q.price)
                req = OrderRequest(symbol=symbol, side="sell", qty=whole, type="limit", time_in_force="day",
                                   limit_price=round_price(bid * (1 - self.s.sell_limit_offset_pct)),
                                   client_order_id=cid, position_intent="sell_to_close")
                last = await self._place_and_wait(req)
                if last.filled_qty > 0 and last.filled_at is not None:
                    confirmed = last
                filled += _f(last.filled_qty)
                notional += _f(last.filled_qty) * _f(last.filled_avg_price)
            else:
                # Deliberate exception for protective exits: with no quote the sell goes straight
                # to a market order (an exit is never blocked by a missing quote). Always alerted.
                try:   # the alert never stands between the position and its exit
                    await self._alert_once(f"sell-no-quote:{symbol}:{cid}", "critical",
                                           f"{symbol}: protective sell sent as MARKET (no quote)",
                                           f"No order-sizing quote for {symbol}; {whole} share(s) go as a "
                                           f"market order ({reason}). Check the fill price.")
                except Exception:  # noqa: BLE001
                    logger.exception("no-quote sell alert failed")
            remaining = whole - (_f(last.filled_qty) if last else 0)
            if remaining >= 1:
                pos = await self.broker.get_position(symbol)
                rem = min(int(remaining), pos.free_whole_qty if pos and pos.is_long else 0)
                if rem >= 1:
                    req = OrderRequest(symbol=symbol, side="sell", qty=rem, type="market", time_in_force="day",
                                       client_order_id=f"{cid}-m"[:128], position_intent="sell_to_close")
                    last = await self._place_and_wait(req)
                    if last.filled_qty > 0 and last.filled_at is not None:
                        confirmed = last
                    filled += _f(last.filled_qty)
                    notional += _f(last.filled_qty) * _f(last.filled_avg_price)
        if frac > 0:
            req = OrderRequest(symbol=symbol, side="sell", qty=frac, type="market", time_in_force="day",
                               client_order_id=f"{cid}-f"[:128], position_intent="sell_to_close")
            o = await self._place_and_wait(req)
            last = last or o
            if o.filled_qty > 0 and o.filled_at is not None:
                confirmed = o
            filled += _f(o.filled_qty)
            notional += _f(o.filled_qty) * _f(o.filled_avg_price)
        avg = notional / filled if filled > 0 else None
        return filled, avg, last, confirmed

    # ------------------------------------------------------------------ cover
    def _cover_cid(self, symbol: str) -> str:
        return f"sa-{self.session_date():%Y%m%d}-{symbol}-cover-{_hash8(symbol, self.session_date())}"

    async def cover_short(self, symbol: str, reason: str = "short found") -> BrokerOrder | None:
        """Buy back exactly the short quantity. The only code path that buys to close stock."""
        pos = await self.broker.get_position(symbol)
        if pos is None or not pos.is_short:
            return None
        if self._watch_only(symbol) or not self._writable():
            return None  # I22 a foreign short is watch-only; I19 a buy needs full write access
        gate = await self._gate("exit", rule="cover_short")
        if not gate.allowed:
            return None
        open_buys = [o for o in await self._open_orders(symbol) if o.side == "buy"]
        if open_buys:
            o = open_buys[0]
            return await self.broker.wait_terminal(o.id, timeout_s=self.s.fill_wait_seconds,
                                                   poll_s=self.s.fill_poll_seconds)
        base = self._cover_cid(symbol)
        attempt = int(self._kv_get(f"exec.cover_attempt.{base}", 0) or 0)
        cid = base if attempt == 0 else f"{base}-{attempt}"
        prior = await self.broker.get_order_by_client_id(cid)
        if prior is not None:
            if prior.is_open:
                return await self.broker.wait_terminal(prior.id, timeout_s=self.s.fill_wait_seconds,
                                                       poll_s=self.s.fill_poll_seconds)
            attempt += 1
            cid = f"{base}-{attempt}"
        self._kv_set(f"exec.cover_attempt.{base}", attempt)
        qty = abs(pos.qty)
        # A13i: covering an accidental short always reduces risk; it no longer has to be
        # paid from cash (margin may fund it). Only the broker can refuse it.
        req = OrderRequest(symbol=symbol, side="buy", qty=qty, type="market", time_in_force="day",
                           client_order_id=cid, position_intent="buy_to_close")
        try:
            final = await self._place_and_wait(req)
        except BrokerError as e:
            await self.alert("critical", f"{symbol}: could not buy back short",
                             f"Buy-to-cover of {qty:g} ({reason}) failed: {_page_reason(e)}", key=f"cover-{symbol}")
            raise
        if _f(final.filled_qty) + 1e-9 >= qty:
            await self.alert("warning", f"{symbol}: short covered", f"Bought back {qty:g} shares ({reason}).")
        else:
            await self.alert("critical", f"{symbol}: short not fully covered",
                             f"Filled {_f(final.filled_qty):g} of {qty:g} ({final.status}).", key=f"cover-{symbol}")
        return final

    async def _execute_cover_intent(self, intent: OrderIntent) -> ExecResult:
        try:
            claimed = self.ledger.claim_intent(intent.intent_id, check_thesis=False)
        except LedgerError as e:
            return ExecResult(intent.intent_id, intent.symbol, IntentStatus.SKIPPED, reason=str(e))
        order = await self.cover_short(intent.symbol, reason=str((intent.meta or {}).get("rule") or "intent"))
        if order is None:
            self.ledger.ack_intent(claimed.intent_id, IntentStatus.QUEUED, error="no short or gate closed",
                                   next_attempt_at=self.now() + timedelta(minutes=5))
            return ExecResult(intent.intent_id, intent.symbol, IntentStatus.QUEUED, reason="not now")
        return await self._finish(claimed, order)

    # ------------------------------------------------------------- protection
    async def ensure_protection(self, symbols: Iterable[str] | None = None) -> ProtectionReport:
        """One broker GTC stop per long for its whole coverable quantity."""
        rep = ProtectionReport()
        positions = await self.broker.get_positions()
        orders = await self.broker.list_orders("open")
        only = set(symbols) if symbols is not None else None
        for pos in positions:
            if pos.is_option or not pos.is_long or (only is not None and pos.symbol not in only):
                continue
            if self._watch_only(pos.symbol):
                rep.watch_only.append(pos.symbol)
                continue
            try:
                await self._protect_position(pos, [o for o in orders if o.symbol == pos.symbol], rep)
                await self._gap_check(pos, [o for o in orders if o.symbol == pos.symbol], rep)
            except (BrokerError, ExecutionError) as e:
                rep.errors.append(f"{pos.symbol}: {_page_reason(e)}")
                if self._probe_epoch_locked():    # F-q2: no absence claim on the Stage 1 path
                    await self._probe_stop_unverified(pos.symbol, "protection check failed", e)
                    continue
                await self.alert("critical", f"{pos.symbol}: stop not in place", f"Could not place or check the "
                                 f"protective stop: {_page_reason(e)}", key=f"protect-{pos.symbol}")
        if self._bracket_mode():      # Stage 2: groups with no long position (working, closing)
            longs = {p.symbol for p in positions if not p.is_option and p.is_long}
            for sym in self.broker.bracket_symbols():
                if sym in longs or (only is not None and sym not in only):
                    continue
                try:
                    await self._bracket_protection(sym, rep)
                except (BrokerError, ExecutionError) as e:
                    rep.errors.append(f"{sym}: {_page_reason(e)}")
        await self._read_only_protection_notice(rep)
        return rep

    async def _read_only_protection_notice(self, rep: ProtectionReport) -> None:
        """I19: while writes are off, protection is verify-only and says so once. Stage 1
        (probe-locked): never "changes are made once writes are allowed again" (no repair
        promise); each due symbol is the strict unverified incident instead."""
        if rep.needs_write and self._probe_epoch_locked():
            for sym in sorted(set(rep.needs_write)):
                await self._probe_stop_unverified(sym, "stop change due while held")
            return
        if rep.needs_write:
            from stock_agent.logging_setup import page_safe_text
            ro = page_safe_text(self._read_only_reason())     # security S-B4-1: the page filter
            from stock_agent.logging_setup import PAGE_WITHHELD
            ro = ro if ro.strip() and ro != PAGE_WITHHELD else "Order writes are held"
            await self._alert_once(
                "protect-read-only", "warning", "Stops cannot be changed right now",
                f"{ro}. Stop changes are due for: {', '.join(sorted(set(rep.needs_write)))}. "
                "Existing broker stops stay in place; changes are made once writes are allowed again.")
        else:
            self._clear_once("protect-read-only")

    async def _gap_check(self, pos: BrokerPosition, orders: list[BrokerOrder], rep: ProtectionReport) -> None:
        """Gap at the open (lead ruling 4): a long trading at/below its own resting stop
        that has not filled within gap_exit_after_minutes of the regular session gets
        one critical alert and a hard-stop exit (the manager sells it)."""
        if not getattr(self._caps(), "gap_exit_on_unfilled_stop", False):
            return  # Alpaca path (691e98a behaviour): the resting stop alone handles a gap
        sym = pos.symbol
        key = f"exec.gap_seen.{sym}"
        stops = [o for o in orders if o.is_sell_stop and _is_own(o) and _f(o.stop_price) > 0]
        price = _f(pos.current_price)
        if not stops or price <= 0 or price > min(_f(o.stop_price) for o in stops):
            if self._kv_get(key, None) is not None:
                self._kv_set(key, None)
            self._clear_once(f"gap-{sym}")
            return
        gate = await self._gate("exit", rule="hard_stop")
        if not gate.allowed:
            return  # the stop is RTH-only; the window starts with the session
        first = self._kv_get(key, None)
        now = self.now()
        if first is None:
            self._kv_set(key, now.isoformat())
            return
        if now - datetime.fromisoformat(first) < timedelta(minutes=self.s.gap_exit_after_minutes):
            return
        if self._probe_epoch_locked():
            # q7b oracle (f_gap_resting_not_filling): leave the original stop alone, no cancel,
            # no SELL; a sustained breach with no fill is a staffed incident and holds every write
            await self._probe_write_refused(sym, "gap exit", PROBE_STOP_NOT_EXECUTED)
            return
        rep.gap_exits.append(sym)
        stop = min(_f(o.stop_price) for o in stops)
        await self._alert_once(f"gap-{sym}", "critical", f"{sym}: gapped through its stop",
                               f"Price {price:.2f} is at or below the stop {stop:.2f} and the stop has not filled "
                               f"after {self.s.gap_exit_after_minutes:g} minutes; selling through the exit manager.")
        self._enqueue_hard_stop(sym, self.ledger.open_position_meta(sym))

    _TRANSIENT_PROOF = ("not re-read from IBKR", "no permId yet")

    async def verify_protection(self) -> ProtectionReport:
        """Session start and after every reconnect (the scheduler wakes this): prove each of
        the bot's longs has its broker-held stop; re-place a missing or unproven one (one
        alert per episode). Brokers without stop proofs (Alpaca) run ensure_protection."""
        verify = getattr(self.broker, "verify_stops", None)
        if verify is None:
            return await self.ensure_protection()
        from stock_agent.ibkr.mapping import StopExpectation

        rep = ProtectionReport()
        positions = await self.broker.get_positions()
        orders = await self.broker.list_orders("open")
        exps, unproven = [], {}
        for pos in positions:
            if pos.is_option or not pos.is_long:
                continue
            if self._watch_only(pos.symbol):
                rep.watch_only.append(pos.symbol)
                continue
            if self._bracket_group(pos.symbol) is not None:
                # Stage 2: the bracket predicate is the one authority (PreSubmitted or
                # Submitted, explicit remaining == position, no whyHeld); never the W9 proof
                await self._bracket_protection(pos.symbol, rep)
                continue
            mine = [o for o in orders if o.symbol == pos.symbol and o.is_sell_stop and _is_own(o)]
            if await self._coverable(pos, mine) < 1:
                continue
            if len(mine) != 1:
                unproven[pos.symbol] = "no stop at the broker" if not mine else f"{len(mine)} stops at the broker"
                continue
            o = mine[0]
            exps.append(StopExpectation(pos.symbol, _f(o.remaining_qty), _f(o.stop_price), o.client_order_id))
        proofs = list(await verify(exps)) if exps else []
        for exp, proof in zip(exps, proofs):
            if proof.protecting:
                rep.kept.append(exp.symbol)
                self._clear_once(f"stop-proof-{exp.symbol}")
            else:
                unproven[exp.symbol] = proof.reason
        for sym, why in unproven.items():
            before = len(rep.placed) + len(rep.renewed)
            if self._probe_epoch_locked():
                # F-q2 / ruling 2: no automatic repair in Stage 1 and no text promising one.
                # Risk on B4 (4): checked BEFORE the transient branch: in Stage 1 a "no permId
                # yet" / "not re-read" proof on this generic verifier latches the strict
                # incident; only the dedicated initial PendingSubmit proof polls (bounded)
                await self._probe_stop_unverified(sym, "stop not proven", observed="stop_proof_failed")
                continue
            if why.startswith(self._TRANSIENT_PROOF):
                # the stop is there but this connection has not re-read it yet: never churn it
                await self._alert_once(f"stop-proof-{sym}", "warning", f"{sym}: stop not yet re-confirmed",
                                       f"{why}; it is checked again on the next pass.")
                continue
            try:
                pos = await self.broker.get_position(sym)
                if pos is not None and pos.is_long:
                    await self._protect_position(pos, await self._open_orders(sym), rep, force=True)
            except (BrokerError, ExecutionError) as e:
                rep.errors.append(f"{sym}: {e}")
            acted = len(rep.placed) + len(rep.renewed) > before
            what = ("re-placed" if acted else
                    "will be re-placed once writes are allowed" if sym in rep.needs_write else "could not be re-placed")
            await self._alert_once(f"stop-proof-{sym}", "critical" if not acted else "warning",
                                   f"{sym}: stop was not proven at the broker",
                                   f"{why}; the stop {what}.")
        await self._read_only_protection_notice(rep)
        return rep

    async def _protect_symbol(self, symbol: str, *, fill_price: float | None = None) -> None:
        if self._bracket_group(symbol) is not None:      # Stage 2: verify the native stop only
            rep = ProtectionReport()
            try:
                await self._bracket_protection(symbol, rep)
            except (BrokerError, ExecutionError) as e:
                await self.alert("critical", f"{symbol}: bracket not checked",
                                 f"The {symbol} bracket could not be checked: {_page_reason(e)}; no stop is sent "
                                 "by the bot.", key=f"protect-{symbol}")
            return
        pos = await self.broker.get_position(symbol)
        if pos is None or not pos.is_long:
            return
        rep = ProtectionReport()
        try:
            await self._protect_position(pos, await self._open_orders(symbol), rep, fill_price=fill_price)
        except (BrokerError, ExecutionError) as e:
            if self._probe_epoch_locked():        # F-q2: the stop may still exist (e.g. PendingSubmit)
                await self._probe_stop_unverified(symbol, "protective stop not confirmed", e)
                return
            await self.alert("critical", f"{symbol}: stop not in place",
                             f"Filled, but the protective stop could not be placed: {_page_reason(e)}", key=f"protect-{symbol}")

    async def _bracket_protection(self, sym: str, rep: ProtectionReport) -> None:
        """Stage 2: the native stop child is the protection. Verify only: a partial parent,
        a second SELL fill or a missing/unlinked stop latches entries at the adapter and pages
        here; the bot never sends its own stop next to a bracket."""
        got = await self.broker.bracket_check(sym)
        if got is None:
            return
        p, why, latched = got
        state = getattr(p, "value", str(p))
        if state in ("protected", "pending", "closed") and not latched:
            rep.kept.append(sym)
            return
        rep.errors.append(f"{sym}: bracket {state}: {why}")
        await self.alert("critical", f"{sym}: bracket not protected",
                         f"The {sym} bracket is {state} ({why}); new entries are paused and no stop is sent by "
                         "the bot.", key=f"bracket-{sym}")

    async def _coverable(self, pos: BrokerPosition, own_stops: list[BrokerOrder]) -> int:
        """Whole shares one own stop should cover: free shares plus what our stops hold,
        never more than the bot's own (I22) or the ledger's manageable quantity."""
        stop_held = sum(_f(o.remaining_qty) for o in own_stops)
        coverable = min(_floor(_D(pos.qty_available) + _D(stop_held)), pos.whole_qty,
                        _floor(_D(str(await self._own_qty(pos)))))
        cap = self._manageable_cap(pos.symbol)
        if cap is not None:
            coverable = min(coverable, int(cap))
        return int(coverable)

    async def _protect_position(self, pos: BrokerPosition, orders: list[BrokerOrder], rep: ProtectionReport,
                                *, fill_price: float | None = None, fresh_price: bool = False,
                                force: bool = False) -> None:
        sym = pos.symbol
        if self._watch_only(sym):
            rep.watch_only.append(sym)
            return
        if self._bracket_group(sym) is not None:
            await self._bracket_protection(sym, rep)
            return
        writable = self._exits_writable()
        # Only OUR stops: a stop placed in TWS / on the phone is watch-only (I22) and is
        # never cancelled, resized or counted as this position's protection.
        stops = [o for o in orders if o.is_sell_stop and _is_own(o)]
        # Only OUR working exit defers protection (it re-protects when it finishes).
        # Someone else's resting sell holds its own shares (excluded from qty_available);
        # the free rest is still protected beside it.
        other_sells = [o for o in orders if o.side == "sell" and not o.is_sell_stop and _is_own(o)]
        if other_sells:
            rep.kept.append(sym)
            return
        coverable = await self._coverable(pos, stops)
        if coverable < 1:
            if pos.whole_qty >= 1:
                rep.uncoverable.append(sym)
            if stops and not writable:
                rep.needs_write.append(sym)
                return
            for o in stops:
                await self._cancel_confirm(o)
            return
        meta = self.ledger.open_position_meta(sym)
        now = self.now()
        renew_by = now + timedelta(days=self.s.stop_renew_days)
        if len(stops) == 1 and not fresh_price and not force:
            s = stops[0]
            exp = s.expires_at
            if exp is None and s.created_at is not None:
                exp = s.created_at + timedelta(days=self._gtc_life_days())
            if abs(_f(s.remaining_qty) - coverable) < 1e-9 and s.time_in_force == "gtc" and (
                    exp is None or exp > renew_by):
                if meta is not None and meta.stop_order_id != s.id:
                    self.ledger.set_stop(meta.position_id, s.stop_price, s.id, exp)
                rep.kept.append(sym)
                return
        # decide the stop price: keep the recorded/active one unless asked for a fresh one
        price = None
        if not fresh_price:
            if stops and stops[0].stop_price:
                price = _f(stops[0].stop_price)
            elif meta is not None and meta.stop_price is not None and fill_price is None:
                price = await self._split_adjusted(sym, pos, float(meta.stop_price))
        if _PROBE_STOP_LANE.get():           # risk (6): inside the lane only the engine's grant
            price = _PROBE_STOP_GRANT.get()
            if price is None:
                raise ExecutionError("the probe stop lane has no grant")
        if price is None:
            ref = fill_price or _f(pos.current_price)
            if ref <= 0:
                raise ExecutionError("no valid price to set a stop from")
            price = await self._stop_price_for(sym, ref)
        if _f(pos.current_price) > 0 and price >= _f(pos.current_price) and self._probe_epoch_locked():
            rep.breached.append(sym)       # q7b: never a bot SELL after the probe; staffed incident
            await self._probe_write_refused(sym, "exit", PROBE_STOP_NOT_EXECUTED)
            return
        if _f(pos.current_price) > 0 and price >= _f(pos.current_price):
            rep.breached.append(sym)
            await self.alert("critical", f"{sym}: price is below its stop",
                             f"Stop {price:.2f} is at or above the price {_f(pos.current_price):.2f}; selling.",
                             key=f"breach-{sym}")
            self._enqueue_hard_stop(sym, meta)
            return
        if not writable:
            rep.needs_write.append(sym)  # verify-only: existing broker stops stay untouched
            return
        for o in stops:
            await self._cancel_confirm(o)
        if stops:
            rep.cancelled_extra.extend(o.id for o in stops[1:])
            rep.renewed.append(sym)
        else:
            rep.placed.append(sym)
        pos2 = await self.broker.get_position(sym)
        if pos2 is None or not pos2.is_long:
            return
        qty = min(coverable, pos2.free_whole_qty)
        cap = self._manageable_cap(sym)
        if cap is not None:  # lead ruling 3: stops cover Holding.manageable_qty only
            qty = min(qty, float(int(cap)))
        if qty < 1:
            rep.uncoverable.append(sym)
            return
        lane = _PROBE_STOP_LANE.get()
        cid = (probe_stop_cid(lane) if lane else
               f"sa-stop-{sym}-{now.astimezone(ET):%Y%m%d}-{uuid.uuid4().hex[:12]}")
        req = OrderRequest(symbol=sym, side="sell", qty=qty, type="stop", time_in_force="gtc",
                           stop_price=price if lane else round_price(price), client_order_id=cid,
                           position_intent="sell_to_close")    # risk (v): the grant is never re-rounded
        if not lane and self._probe_epoch_locked():   # q7b: only the lane's one initial stop
            await self._probe_write_refused(sym, "stop", PROBE_STOP_UNVERIFIED)
            raise ExecutionError("Stage 1 after the probe: no stop re-place (every write held); not sent")
        order = await self.broker.submit_order(req)
        self._kv_set(f"exec.stop_basis.{sym}", {"qty": str(pos2.qty), "avg": str(pos2.avg_entry_price)})
        exp = order.expires_at or (now + timedelta(days=self._gtc_life_days()))
        if meta is not None:
            self.ledger.set_stop(meta.position_id, order.stop_price or price, order.id, exp)

    async def _split_adjusted(self, sym: str, pos: BrokerPosition, recorded: float) -> float:
        """The broker cancels resting stops on a split; our recorded stop is then
        in pre-split dollars. Detect a split (qty up by k, average cost down by k)
        and scale the stop, rather than reading the old price as a breach."""
        basis = self._kv_get(f"exec.stop_basis.{sym}", None) or {}
        try:
            q0, a0 = float(basis["qty"]), float(basis["avg"])
        except (KeyError, TypeError, ValueError):
            return recorded
        q1, a1 = _f(pos.qty), _f(pos.avg_entry_price)
        if q0 <= 0 or a0 <= 0 or q1 <= 0 or a1 <= 0:
            return recorded
        k_qty, k_px = q1 / q0, a0 / a1
        if abs(k_qty - 1) < 0.01 or abs(k_qty / k_px - 1) > 0.01:
            return recorded  # no split (or a partial sale / top-up, which leaves avg cost alone)
        adj = recorded / k_qty
        await self.alert("warning", f"{sym}: corporate action detected",
                         f"Shares changed by a factor of {k_qty:g} and cost basis by 1/{k_px:g}; "
                         f"re-placing the stop at {adj:.2f} (was {recorded:.2f}).", key=f"split-{sym}")
        self.ledger.journal.append("stop.split_adjusted", symbol=sym, factor=round(k_qty, 6),
                                   old_stop=round(recorded, 4), new_stop=round(adj, 4))
        return adj

    def _enqueue_hard_stop(self, symbol: str, meta: Any) -> None:
        if self._probe_epoch_locked():      # q7b: no exit intent after the probe (callers page)
            self._hold_all_writes(self._probe_ref_for(symbol), "a hard-stop exit was requested after the probe")
            return
        self.ledger.enqueue_intents([NewIntent(
            symbol=symbol, side="sell", dedupe_key=f"hard_stop:{symbol}:{self.session_date().isoformat()}",
            position_id=getattr(meta, "position_id", None), origin="repair",
            meta={"rule": "hard_stop"}, session_date=self.session_date())])

    # ------------------------------------------------------------- monitoring
    async def monitor_tick(self) -> MonitorReport:
        rep = MonitorReport()
        try:
            rep.normalise = await self.normalise_step()
        except Exception as e:  # normalise failures are loud but must not stop protection
            rep.errors.append(f"normalise: {e}")
            await self.alert("critical", "Account clean-up failed", _page_reason(e), key="normalise-failed")
        if self.normalised:
            key = f"exec.no_shorting_checked.{self.session_date().isoformat()}"
            last = self._kv_get(key, None)
            due = last is None or (last != "ok" and self.now() - datetime.fromisoformat(last) >= timedelta(hours=1))
            if due:
                # daily check (hourly retry after a failure) that shorting is off at the broker
                ok = await self._ensure_no_shorting([])
                self._kv_set(key, "ok" if ok else self.now().isoformat())
        try:
            await self.resolve_pending()
            # Until clean-up is done, normalise owns short covering (it sets
            # no_shorting and reads it back first); afterwards any short is repaired here.
            positions = await self.broker.get_positions() if self.normalised else []
            for p in positions:
                if not p.is_option and p.is_short and not self._watch_only(p.symbol):
                    o = await self.cover_short(p.symbol, reason="short found at broker")
                    if o is not None:
                        rep.covered.append(p.symbol)
            rep.protection = await self.ensure_protection()
            rep.executed = await self.execute_due()
        except BrokerError as e:
            rep.errors.append(str(e))
            await self.alert("critical", "Broker unavailable during monitoring", _page_reason(e), key="monitor-broker")
        return rep

    async def drain(self, timeout_s: float = 60.0) -> bool:
        """Stop new submissions; return True once nothing is in flight."""
        import asyncio

        self._draining = True
        waited = 0.0
        while (self._in_flight or self._busy) and waited < timeout_s:
            await asyncio.sleep(1.0)
            waited += 1.0
        return not (self._in_flight or self._busy)

    # -------------------------------------------------------------- normalise
    def _norm_state(self) -> dict:
        return dict(self._kv_get(self.NORMALISE_KEY, {}) or {})

    async def plan_normalise(self) -> list[str]:
        """Describe, from fresh broker state, what normalise would do."""
        steps: list[str] = []
        # Same order as _run_normalise (B3): buy back shorts FIRST, then turn shorting off.
        positions = [p for p in await self.broker.get_positions() if not self._watch_only(p.symbol)]
        for p in positions:
            if not p.is_option and p.is_short:
                steps.append(f"buy back the short in {p.symbol} ({abs(p.qty):g} shares)")
        if self._caps().account_config_writable:
            cfg = await self.broker.get_account_config()
            if not cfg.no_shorting:
                steps.append("turn shorting off at the broker (no_shorting) and read it back")
        acct = await self.broker.get_account()
        equity = _f(acct.equity)
        cap = float(getattr(self.config, "MAX_POSITION_PCT", 0.15))
        for p in positions:
            if p.is_option or not p.is_long:
                continue
            needs_trim = equity > 0 and _f(p.market_value) > cap * equity
            if needs_trim and await self._short_calls(p.symbol):
                steps.append(f"close the short call on {p.symbol}")
            if p.fractional_qty > 0 and self._caps().fractional_shares:
                steps.append(f"sell the fractional {p.fractional_qty:g} share of {p.symbol}")
            elif p.fractional_qty > 0:
                await self._alert_once(f"fraction-dust-{p.symbol}", "warning", f"{p.symbol}: fractional share left alone",
                                       f"{p.fractional_qty:g} share of {p.symbol} cannot be sold through this broker "
                                       "(whole shares only); it is watched, not traded.")
            if needs_trim:
                steps.append(f"trim {p.symbol} to {cap:.0%} of equity")
        for p in positions:
            if p.is_option and p.qty != 0:
                steps.append(f"hand option position {p.symbol} to the options exit manager")
        steps.append("place one broker stop on every long from the current price")
        steps.append("rebuild the ledger and confirm one clean reconcile, then allow new entries")
        return steps

    async def normalise_step(self) -> NormaliseStatus:
        st = self._norm_state()
        state = st.get("state")
        if state == "done":
            return NormaliseStatus("done")
        if state is None:
            steps = await self.plan_normalise()
            corrective = [x for x in steps if not x.startswith(("place one broker stop", "rebuild the ledger",
                                                                 "hand option position"))]
            if not corrective:
                # Already clean (new account, or state rebuilt after a clean run): protect and go.
                self._kv_set(self.NORMALISE_KEY, {"state": "planned", "planned_at": self.now().isoformat(),
                                                  "steps": steps})
                return await self.run_normalise()
            if not await self._notify("send_normalise_plan", steps):
                await self.alert("warning", "Account clean-up plan",
                                 "Before new trades, at the next regular session open + 5 min the bot will:\n- "
                                 + "\n- ".join(steps), key="normalise-plan")
            self._kv_set(self.NORMALISE_KEY, {"state": "planned", "planned_at": self.now().isoformat(),
                                              "steps": steps})
            return NormaliseStatus("planned", steps=steps)
        planned_at = datetime.fromisoformat(st["planned_at"])
        gate = await self._gate("exit")
        if not gate.allowed:
            return NormaliseStatus("waiting", gate.reason)
        session = self.calendar.session_on(self.now().astimezone(ET).date()) if hasattr(
            self.calendar, "session_on") else None
        if session is not None and planned_at > session.opens_at:
            return NormaliseStatus("waiting", "plan was posted during this session; runs next session")
        return await self.run_normalise()

    async def run_normalise(self) -> NormaliseStatus:
        """Run every clean-up step; any failure re-protects and leaves entries held."""
        if not self._writable():
            # I19: clean-up places orders; while read-only it waits (entries stay held), no alert
            return NormaliseStatus("waiting", f"broker is read-only: {self._read_only_reason()}")
        done: list[str] = []
        try:
            return await self._run_normalise(done)
        except (BrokerError, ExecutionError) as e:
            try:
                await self.ensure_protection()
            except BrokerError:
                pass
            await self.alert("critical", "Account clean-up stopped", f"{_page_reason(e)}. Entries stay held; it will retry.",
                             key="normalise-failed")
            return await self._norm_fail(str(e), done)

    async def _ensure_no_shorting(self, done: list[str]) -> bool:
        """Set no_shorting=true and read it back. A failure alerts and continues:
        the submit-time sell guard still refuses any sell that could open a short."""
        if not self._caps().account_config_writable:
            return True  # no account-config API (IBKR): the submit-time sell guard is the protection
        try:
            cfg = await self.broker.get_account_config()
            if cfg.no_shorting:
                return True
            await self.broker.set_account_config(no_shorting=True)
            back = await self.broker.get_account_config()
            if back.no_shorting:
                done.append("shorting off (read back)")
                return True
            why = "read-back still shows shorting allowed"
        except BrokerError as e:
            why = _page_reason(e)
        await self.alert("critical", "Could not turn shorting off at the broker",
                         f"{why}. Continuing: every sell is still checked against shares held, "
                         "so no order can open a short. Will retry on the next clean-up.",
                         key="no-shorting-config")
        done.append("shorting off FAILED (sell guard still active)")
        return False

    async def _run_normalise(self, done: list[str]) -> NormaliseStatus:
        st = self._norm_state()
        st["state"] = "running"
        self._kv_set(self.NORMALISE_KEY, st)
        # B3 order: buy back existing shorts FIRST, then turn shorting off.
        for p in await self.broker.get_positions():
            if not p.is_option and p.is_short and not self._watch_only(p.symbol):
                o = await self.cover_short(p.symbol, reason="clean-up")
                if o is None or _f(o.filled_qty) + 1e-9 < abs(p.qty):
                    return await self._norm_fail(f"short {p.symbol} not covered", done)
                done.append(f"covered {p.symbol}")
                await self.ledger.refresh("normalise: cover")
        await self._ensure_no_shorting(done)
        acct = await self.broker.get_account()
        equity = _f(acct.equity)
        cap = float(getattr(self.config, "MAX_POSITION_PCT", 0.15))
        for p0 in await self.broker.get_positions():
            if p0.is_option or not p0.is_long or self._watch_only(p0.symbol):
                continue
            sym = p0.symbol
            needs_frac = p0.fractional_qty > 0 and self._caps().fractional_shares
            needs_trim = equity > 0 and _f(p0.market_value) > cap * equity
            if not (needs_frac or needs_trim):
                continue
            # Every step is derived from fresh broker state, so a rerun after a
            # crash or a cancelled child order simply does what is still left.
            for o in await self._open_orders(sym):
                if o.side == "sell" and _is_own(o):  # foreign sells are watch-only (I22)
                    await self._cancel_confirm(o)
            if needs_trim:
                for leg in await self._short_calls(sym):
                    if self.options is None:
                        return await self._norm_fail(f"{sym}: short call open and no options manager", done)
                    r = await self.options.close_short_call(leg.symbol)
                    if not getattr(r, "filled", False):
                        return await self._norm_fail(f"short call {leg.symbol} not closed", done)
                    done.append(f"closed short call on {sym}")
            p = await self.broker.get_position(sym)
            if p is None or not p.is_long:
                continue
            if p.fractional_qty > 0 and self._caps().fractional_shares:
                cid = f"sa-{self.session_date():%Y%m%d}-{sym}-frac-{uuid.uuid4().hex[:10]}"
                req = OrderRequest(symbol=sym, side="sell", qty=p.fractional_qty, type="market",
                                   time_in_force="day", client_order_id=cid, position_intent="sell_to_close")
                o = await self._place_and_wait(req)
                if _D(o.filled_qty) < _D(p.fractional_qty):
                    await self._protect_symbol(sym)
                    return await self._norm_fail(f"fraction of {sym} not sold ({o.status})", done)
                done.append(f"sold fractional {sym}")
                await self.ledger.refresh("normalise: fraction")
                p = await self.broker.get_position(sym)
                if p is None or not p.is_long:
                    continue
            if equity > 0 and _f(p.market_value) > cap * equity and _f(p.current_price) > 0:
                trim = math.ceil((_f(p.market_value) - cap * equity) / _f(p.current_price))
                cid = f"sa-{self.session_date():%Y%m%d}-{sym}-trim-{uuid.uuid4().hex[:10]}"
                try:
                    filled, _, _, _ = await self._sell_qty(sym, float(trim), cid, reason="normalise")
                finally:
                    await self._protect_symbol(sym)
                if filled < trim:
                    return await self._norm_fail(f"trim of {sym} filled {filled:g} of {trim}", done)
                done.append(f"trimmed {sym} by {trim}")
                await self.ledger.refresh("normalise: trim")
            else:
                await self._protect_symbol(sym)
        # stops from CURRENT price on every long
        orders = await self.broker.list_orders("open")
        rep = ProtectionReport()
        for p in await self.broker.get_positions():
            if p.is_option or not p.is_long:
                continue
            await self._protect_position(p, [o for o in orders if o.symbol == p.symbol], rep, fresh_price=True)
        done.append(f"stops placed on {len(rep.placed) + len(rep.renewed)} longs")
        if rep.uncoverable:
            done.append("not coverable (shares locked): " + ", ".join(rep.uncoverable))
        acct = await self.broker.get_account()
        equity = _f(acct.equity)
        for p in await self.broker.get_positions():
            if p.is_option or self._watch_only(p.symbol):
                continue
            if p.is_short:
                return await self._norm_fail(f"{p.symbol} is still short", done)
            if p.fractional_qty > 0 and self._caps().fractional_shares:
                return await self._norm_fail(f"{p.symbol} still has a fractional share", done)
            if equity > 0 and _f(p.market_value) - _f(p.current_price) > cap * equity:
                return await self._norm_fail(f"{p.symbol} is still above {cap:.0%} of equity", done)
        snap = await self.ledger.refresh("normalise", rebuild=True)
        bad = [d for d in getattr(snap, "diffs", ()) if str(getattr(d, "severity", "")) in ("error", "critical")]
        if bad or any(h.qty < 0 for h in snap.holdings):
            return await self._norm_fail("reconcile after clean-up was not clean: " + "; ".join(
                f"{d.kind} {d.symbol} {d.explanation}" for d in bad), done)
        st = self._norm_state()
        st.update(state="done", done_at=self.now().isoformat(), done=done)
        self._kv_set(self.NORMALISE_KEY, st)
        await self._notify("send_normalise_result", list(done), all_clean=True)
        return NormaliseStatus("done", steps=done)

    async def _notify(self, method: str, *args: Any, **kw: Any) -> bool:
        """Call the optional notifier; never lets a reporting failure touch trading."""
        fn = getattr(self._notifier, method, None) if self._notifier is not None else None
        if fn is None:
            return False
        try:
            r = fn(*args, **kw)
            if hasattr(r, "__await__"):
                r = await r
            return r is not False
        except Exception:
            logger.exception("notifier %s failed", method)
            return False

    async def _norm_fail(self, why: str, done: list[str]) -> NormaliseStatus:
        st = self._norm_state()
        st.update(state="planned", last_error=why, partial=done)
        self._kv_set(self.NORMALISE_KEY, st)
        logger.error("normalise: %s", why)
        await self._notify("send_normalise_result", [*done, f"stopped: {why}"], all_clean=False)
        return NormaliseStatus("failed", why, done)
