"""IBKR first-contact read-only handshake (lead ruling D; live fixes 2026-12-03).

    python -m stock_agent.ibkr.first_contact [--client-id 17] [--tick-wait 3]
        [--step-timeout 15] [--deadline 160] [--probe-resubscribe]

Runs the ordered read-only checks of notes/ibkr/FIRST_CONTACT.md against the local IB
Gateway and prints one line per ASSUMPTIONS row as soon as it is decided (flushed), so a
killed run still leaves its evidence. Never imported at boot. Every call goes through
ReadOnlyIb, an allowlist that raises on placeOrder, cancelOrder, whatIf, exercise and
anything else not listed; the session is also opened with readonly=True. The account id
and its fingerprint are never printed (the unsalted fingerprint is brute-forceable; the
lead's transcript is not private), nor are Gateway error messages (codes only). Every
line passes a scrub for account-shaped ids. Balances are never printed: only tag names, and whether a
cash figure is zero.

Outcomes:
  PASS         checked and as expected
  FAIL         checked and wrong, or the request errored
  TIMEOUT      the request got no answer within its bound (never a pass)
  STOP         a safety condition; the run ends
  NOT_CHECKED  could not be checked here, for the stated reason (read-only API mode,
               unfunded account, single-currency ledger); not a failure, not a pass
  NOTE         evidence only
  MANUAL/SKIP  operator rows / step not applicable

Exit codes: 0 every automatic row passed; 1 a FAIL or TIMEOUT; 2 a STOP; 3 nothing
failed but some rows are NOT_CHECKED or SKIP (RESULT INCOMPLETE).

Bounds: every awaited broker request runs under --step-timeout seconds and inside the
whole-run --deadline; a request past either becomes a TIMEOUT row and the run moves on.
History requests also pass ib_async's own timeout, which cancels the request at the
Gateway (ib_async ib.py reqHistoricalDataAsync -> cancelHistoricalData).

Live findings this design answers (notes/ibkr/PHASE_B_RESULTS_2026-12-03.md):
- A second reqAccountUpdates after connect never completes: ib_async connectAsync already
  subscribes the single account (ib_async ib.py connectAsync, StartupFetch.ACCOUNT_UPDATES).
  S4 reads the values that subscription loaded and proves them populated and consistent
  with a fresh accountSummary; it never re-subscribes.
- reqCompletedOrders is refused in Read-Only API mode (error 321, "Error validating
  request"): S8 reports it NOT_CHECKED with that reason, separately from executions.
- A broad SPY option reqContractDetails ran past 30 s and starved the requests behind it.
  The SPY option query is now fully specified (one expiry, one strike, one right, SMART,
  trading class, multiplier) from reqSecDefOptParams, and S13 history runs BEFORE any
  option query so a slow option request cannot delay it.

Ledger tags (CashBalance / ExchangeRate per currency) come from the account-updates
ledger and from accountSummary's $LEDGER:ALL (ib_async requests it). When both views lack
them, the row says which case holds: TotalCashValue and NetLiquidation all zero = an
unfunded account with no ledger yet (NOT_CHECKED, re-run after funding); any non-zero cash
or value = a real gap (FAIL). ExchangeRate absent while every cash currency is the base
currency = a single-currency ledger (NOT_CHECKED: the FX path cannot be exercised);
foreign cash without a rate = a real gap (FAIL).

API references:
  connect / readonly  https://ib-api-reloaded.github.io/ib_async/api.html
  managed accounts    https://www.interactivebrokers.com/docs/tws-api/doc/accounts/managed-accounts
  account updates     https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates
  account summary     https://www.interactivebrokers.com/docs/tws-api/ref/account-summary-tags
  contract details    https://www.interactivebrokers.com/docs/tws-api/ref/contract-details
  option chains       https://interactivebrokers.github.io/tws-api/options.html
  market data type    https://interactivebrokers.github.io/tws-api/market_data_type.html
  generic tick 106    https://interactivebrokers.github.io/tws-api/tick_types.html
  historical data     https://interactivebrokers.github.io/tws-api/historical_bar_data.html
  message codes       https://interactivebrokers.github.io/tws-api/message_codes.html
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from stock_agent.ibkr.account_proof import LEDGER_PREFIX

PASS, FAIL, STOP, MANUAL, SKIP = "PASS", "FAIL", "STOP", "MANUAL", "SKIP"
TIMEOUT, NOT_CHECKED, NOTE = "TIMEOUT", "NOT_CHECKED", "NOTE"
FAILING = frozenset({FAIL, TIMEOUT})
INCOMPLETE = frozenset({NOT_CHECKED, SKIP})
DEFAULT_CLIENT_ID = 17
RESERVED_CLIENT_IDS = frozenset({0, 90})  # 0 = TWS manual orders; 90 = gateway health probe
READ_ONLY_REFUSED = 321                    # "Error validating request" (Read-Only API mode)
_ACCOUNT_RE = re.compile(r"\b(DU|DF|FA|U)\d{6,10}\b")

# Read-only IbApi surface. Anything else raises before it reaches the gateway.
ALLOWED = frozenset({
    "connectAsync", "disconnect", "isConnected", "managedAccounts", "reqCurrentTimeAsync",
    "accountSummaryAsync", "reqAccountUpdatesAsync", "accountValues", "portfolio", "reqPositionsAsync",
    "positions", "reqAllOpenOrdersAsync", "openTrades", "trades", "reqCompletedOrdersAsync",
    "reqExecutionsAsync", "fills", "reqContractDetailsAsync", "qualifyContractsAsync",
    "reqSecDefOptParamsAsync", "reqMarketDataType", "reqTickersAsync", "reqMktData", "cancelMktData",
    "reqHistoricalDataAsync", "errorEvent",
})


class WriteRefused(RuntimeError):
    """A first-contact run tried to use a call outside the read-only allowlist."""


class StepTimeout(Exception):
    """A bounded request got no answer in time (or the run deadline had passed)."""


class Refused(Exception):
    """The Gateway answered the request with an error code that means 'not served'."""

    def __init__(self, code: int, msg: str) -> None:
        super().__init__(f"error {code}")
        self.code, self.msg = code, msg


class ReadOnlyIb:
    """Allowlist wrapper: only ALLOWED attributes are reachable on the wrapped IB.

    The one exception (lead ruling B, opt-in --probe-resubscribe only): when built with
    `unsubscribe_account` set, `account_updates_unsubscribe(account)` sends exactly
    `ib.client.reqAccountUpdates(False, account)` for that pinned account, and
    `account_value_event` exposes the passive accountValueEvent to count the resent rows.
    Without it both raise WriteRefused; nothing else on `ib.client` is reachable."""

    def __init__(self, ib: Any, *, unsubscribe_account: str | None = None) -> None:
        object.__setattr__(self, "_ib", ib)
        object.__setattr__(self, "_unsub", unsubscribe_account or None)

    def account_updates_unsubscribe(self, account: str) -> None:
        pinned = object.__getattribute__(self, "_unsub")
        if pinned is None:
            raise WriteRefused("first_contact is read-only: account-updates unsubscribe needs --probe-resubscribe")
        if account != pinned:
            raise WriteRefused("first_contact is read-only: unsubscribe is only for the pinned account")
        object.__getattribute__(self, "_ib").client.reqAccountUpdates(False, account)

    @property
    def account_value_event(self) -> Any:
        if object.__getattribute__(self, "_unsub") is None:
            raise WriteRefused("first_contact is read-only: accountValueEvent needs --probe-resubscribe")
        return object.__getattribute__(self, "_ib").accountValueEvent

    def __getattr__(self, name: str) -> Any:
        if name not in ALLOWED:
            raise WriteRefused(f"first_contact is read-only: {name} is not allowed")
        return getattr(object.__getattribute__(self, "_ib"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        raise WriteRefused(f"first_contact is read-only: cannot set {name}")


def scrub(text: str) -> str:
    return _ACCOUNT_RE.sub("<acct>", str(text))


def fingerprint(account: str) -> str:
    from stock_agent.config import ibkr_account_fingerprint

    return ibkr_account_fingerprint(account)


@dataclass
class Row:
    step: str
    refs: str
    status: str
    detail: str = ""

    def line(self) -> str:
        return scrub(f"{self.status:<11} {self.step:<4} [{self.refs}] {self.detail}")


@dataclass
class Report:
    rows: list[Row] = field(default_factory=list)
    errors: list[tuple[int, str]] = field(default_factory=list)
    sink: Callable[[str], None] | None = None   # gets each scrubbed line as the row is added
    emitted: int = 0

    def add(self, step: str, refs: str, status: str, detail: str = "") -> Row:
        row = Row(step, refs, status, scrub(detail))
        self.rows.append(row)
        if self.sink is not None:
            try:
                self.sink(row.line())
                self.emitted = len(self.rows)
            except Exception:  # noqa: BLE001 - a broken sink must not end the probe; main prints the rest
                pass
        return row

    @property
    def stopped(self) -> bool:
        return any(r.status == STOP for r in self.rows)

    def exit_code(self) -> int:
        if self.stopped:
            return 2
        if any(r.status in FAILING for r in self.rows):
            return 1
        return 3 if any(r.status in INCOMPLETE for r in self.rows) else 0

    def lines(self) -> list[str]:
        return [r.line() for r in self.rows]


RESULT_WORD = {0: "PASS", 1: "FAIL", 2: "STOP", 3: "INCOMPLETE"}


@dataclass
class Settings:
    account: str
    host: str = "127.0.0.1"
    port: int = 4001
    client_id: int = DEFAULT_CLIENT_ID
    mode_file: str | None = None
    tick_wait: float = 3.0
    max_skew_s: float = 5.0
    stop_skew_s: float = 30.0
    min_bars: int = 200
    step_timeout: float = 15.0       # bound on every awaited broker request
    completed_timeout: float = 8.0   # reqCompletedOrders: no answer in read-only mode
    deadline_s: float = 160.0        # whole run, under the runner's RuntimeMaxSec=180
    probe_resubscribe: bool = False  # opt-in S5R (lead ruling B); off = 9ad3b2b behaviour
    resubscribe_timeout: float = 10.0
    clock_samples: int = 3           # S3 reqCurrentTime samples
    clock_gap_s: float = 1.1         # pause between S3 samples (the real Gateway drops a reqCurrentTime < ~1 s after the last)

    @classmethod
    def from_env(cls, *, client_id: int, tick_wait: float, step_timeout: float = 15.0,
                 deadline_s: float = 160.0, probe_resubscribe: bool = False) -> Settings:
        env = os.environ
        return cls(account=env.get("IBKR_ACCOUNT", "").strip(), host=env.get("IBKR_HOST", "127.0.0.1"),
                   port=int(env.get("IBKR_PORT", "4001") or 4001), client_id=client_id,
                   mode_file=env.get("IBKR_GATEWAY_MODE_FILE") or None, tick_wait=tick_wait,
                   step_timeout=step_timeout, deadline_s=deadline_s, probe_resubscribe=probe_resubscribe)


def _finite(v: Any) -> bool:
    try:
        return v is not None and math.isfinite(float(v)) and float(v) > 0
    except (TypeError, ValueError):
        return False


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and abs(f) < 1e300 else None


MANUAL_ROWS = (
    ("PERM-1", "options trading level in Client Portal matches the attested IBKR_OPTIONS_LEVEL"),
    ("ND-6", "OPRA / Cboe index market data subscriptions listed in Client Portal"),
    ("GW-3", "IBC/Gateway auto-restart time and 2FA weekly re-login noted"),
    ("GW-6/E-14/S-2", "Gateway API settings: Read-Only API ticked, trusted IP loopback only, port 4001"),
    ("D-8", "account is IBSG (Singapore entity) on the statement header"),
    ("GW-2", "only one Gateway session for this login (no TWS/mobile session competing)"),
    ("Boot-2/3/E-2", "bot service still BROKER=alpaca; no IBKR writes are enabled"),
    ("H-1", "health marker owner and mode written by the gateway health user"),
    ("PERM-2/3", "permission what-if probes: NOT RUN in first contact (needs a separate approval)"),
)


class _Runner:
    """Bounded calls: each awaited request gets min(step timeout, time left in the run)."""

    def __init__(self, ib: Any, s: Settings, rep: Report, clock: Callable[[], datetime],
                 mono: Callable[[], float]) -> None:
        self.ib, self.s, self.rep, self.clock, self.mono = ib, s, rep, clock, mono
        self.t0 = mono()

    def left(self) -> float:
        return self.s.deadline_s - (self.mono() - self.t0)

    async def call(self, label: str, fn: Callable[..., Any], *args: Any, bound: float | None = None,
                   refuse: frozenset[int] = frozenset(), own_bound: bool = False, **kw: Any) -> Any:
        """Await fn(*args, **kw) for at most the bound. Raises StepTimeout, or Refused when
        an error code in `refuse` arrives while the request is pending. `own_bound` (an
        already-sent request that must be awaited) ignores the run deadline."""
        t = bound if bound is not None else self.s.step_timeout
        t = t if own_bound else min(t, self.left())
        if t <= 0:
            raise StepTimeout(f"{label}: not attempted, run deadline of {self.s.deadline_s:g} s reached")
        mark = len(self.rep.errors)
        task = asyncio.ensure_future(fn(*args, **kw))
        end = self.mono() + t
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=min(0.05, max(0.0, end - self.mono())))
                if done:
                    return task.result()
                for code, msg in self.rep.errors[mark:]:
                    if code in refuse:
                        raise Refused(code, msg)
                if self.mono() >= end:
                    raise StepTimeout(f"{label} unanswered after {t:g} s")
        finally:
            if not task.done():
                task.cancel()

    def outcome(self, step: str, refs: str, label: str, e: BaseException) -> Row:
        if isinstance(e, StepTimeout):
            return self.rep.add(step, refs, TIMEOUT, str(e))
        if isinstance(e, WriteRefused):
            raise e
        return self.rep.add(step, refs, FAIL, f"{label} failed: {type(e).__name__}")


async def run_checks(ib_raw: Any, s: Settings, *, now: Callable[[], datetime] | None = None,
                     sink: Callable[[str], None] | None = None,
                     mono: Callable[[], float] = time.monotonic) -> Report:
    """The ordered read-only handshake. Returns the report; never sends a write."""
    from stock_agent.ibkr.ib_types import Contract

    clock = now or (lambda: datetime.now(UTC))
    rep = Report(sink=sink)
    ib = ReadOnlyIb(ib_raw, unsubscribe_account=s.account if s.probe_resubscribe else None)

    # S0 local preflight ------------------------------------------------------------
    if not s.account:
        rep.add("S0", "Boot-1", STOP, "IBKR_ACCOUNT pin is not set")
        return rep
    if s.client_id in RESERVED_CLIENT_IDS:
        rep.add("S0", "GW-4", STOP, f"client id {s.client_id} is reserved")
        return rep
    if s.host not in ("127.0.0.1", "localhost", "::1"):
        rep.add("S0", "GW-6", STOP, "gateway host is not loopback")
        return rep
    try:
        from stock_agent.ibkr.gateway_marker import marker_state

        m = marker_state(s.mode_file)
        rep.add("S0", "H-1", PASS if m.kind in ("ok", "stop") else FAIL,
                f"health marker {m.kind}: {getattr(m, 'reason', '')}")
    except Exception as e:  # noqa: BLE001 - the marker is informative here, not a gate
        rep.add("S0", "H-1", FAIL, f"health marker unreadable: {type(e).__name__}")
    if not _ACCOUNT_RE.fullmatch(s.account):
        rep.add("S0", "Boot-1", STOP, "IBKR_ACCOUNT pin is not in IBKR account-id format")
        return rep
    rep.add("S0", "Boot-1", PASS, f"pin format valid, client id {s.client_id}, loopback")

    def on_error(req_id: Any, code: Any, msg: Any, *_: Any) -> None:
        try:
            rep.errors.append((int(code), ""))  # codes only: message text can echo account data
        except (TypeError, ValueError):
            pass

    ev = ib.errorEvent
    ev += on_error
    run = _Runner(ib, s, rep, clock, mono)

    # S1 connect -------------------------------------------------------------------
    t1 = mono()
    try:
        await run.call("connectAsync", ib.connectAsync, s.host, s.port, clientId=s.client_id,
                       timeout=max(1.0, min(10.0, s.step_timeout)), readonly=True)
    except StepTimeout as e:
        rep.add("S1", "GW-1", STOP, f"connect: {e}")
        _disconnect(ib)
        _error_codes(rep)
        return rep
    except Exception as e:  # noqa: BLE001
        rep.add("S1", "GW-1", STOP, f"connect failed: {type(e).__name__}")
        _disconnect(ib)
        _error_codes(rep)
        return rep
    rep.add("S1", "GW-1", PASS, f"connected read-only ({mono() - t1:.1f} s)")
    try:
        await _after_connect(run, Contract)
    finally:
        _disconnect(ib)
        _error_codes(rep)   # also when a STOP or the deadline ended the run early
    return rep


def _disconnect(ib: Any) -> None:
    try:
        ib.disconnect()
    except Exception:  # noqa: BLE001
        pass


async def _after_connect(run: _Runner, Contract: Any) -> None:
    ib, s, rep, clock = run.ib, run.s, run.rep, run.clock

    # S2 identity ------------------------------------------------------------------
    accts = [a for a in (ib.managedAccounts() or []) if a]
    if len(accts) != 1:
        rep.add("S2", "E-1/Boot-1/S-1", STOP, f"{len(accts)} managed accounts (need exactly 1)")
        return
    acct = accts[0]
    if not (acct == s.account and fingerprint(acct) == fingerprint(s.account)):
        rep.add("S2", "E-1/Boot-1/S-1", STOP, "account does not match the pin")
        return
    if acct.startswith("DU"):
        rep.add("S2", "E-1/Boot-1/S-1", STOP, "paper account (DU) is logged in")
        return
    rep.add("S2", "E-1/Boot-1/S-1", PASS, "one live account, exact pin and fingerprint match")

    # S3 clock: several bounded samples, signed, one verdict ------------------------
    if not await _clock(run):
        return

    # S4 account values (connect-time subscription; never a second reqAccountUpdates) --
    values = await _loaded_values(run, acct)
    if values:
        await _account_values(run, acct, values)
    # S5 account summary + freshness + ledger determination --------------------------
    summ: list[Any] | None = None
    try:
        summ = list(await run.call("accountSummaryAsync", ib.accountSummaryAsync, acct) or [])
        rep.add("S5", "E-3", PASS if summ else FAIL, f"{len({v.tag for v in summ})} summary tags")
    except Exception as e:  # noqa: BLE001
        run.outcome("S5", "E-3", "accountSummary", e)
    if values:
        _freshness(rep, values, summ, acct)
        _ledger(rep, values, summ, acct)
    if s.probe_resubscribe:
        await _probe_resubscribe(run, acct)

    # S6 positions -----------------------------------------------------------------
    try:
        pos = list(await run.call("reqPositionsAsync", ib.reqPositionsAsync) or [])
        mine = [p for p in pos if getattr(p, "account", acct) == acct]
        by: dict[str, int] = {}
        frac = 0
        for p in mine:
            st = getattr(p.contract, "secType", "?")
            by[st] = by.get(st, 0) + 1
            if not float(p.position).is_integer():
                frac += 1
        rep.add("S6", "D-9/E-5", PASS, f"positions by type {dict(sorted(by.items())) or '{}'}; fractional {frac}")
    except Exception as e:  # noqa: BLE001
        run.outcome("S6", "D-9/E-5", "positions", e)

    # S7 open orders ---------------------------------------------------------------
    try:
        trades = list(await run.call("reqAllOpenOrdersAsync", ib.reqAllOpenOrdersAsync) or [])
        ours = [t for t in trades if str(getattr(t.order, "orderRef", "") or "").startswith("sa-")]
        if ours:
            rep.add("S7", "E-11", STOP, f"{len(ours)} open order(s) already carry the bot's sa- prefix")
            return
        rep.add("S7", "E-11", PASS, f"{len(trades)} open order(s), all manual / foreign")
    except Exception as e:  # noqa: BLE001
        run.outcome("S7", "E-11", "open orders", e)

    # S8 executions, then completed orders (separate rows) ---------------------------
    try:
        ex = await run.call("reqExecutionsAsync", ib.reqExecutionsAsync)
        rep.add("S8", "D-7", PASS, f"{len(ex or [])} execution(s) today")
    except Exception as e:  # noqa: BLE001
        run.outcome("S8", "D-7", "executions", e)
    await _completed_orders(run)

    # S9 SPY liquid hours ----------------------------------------------------------
    spy = None
    try:
        from stock_agent.ibkr.calendar import check_liquid_hours

        d = await run.call("reqContractDetailsAsync (SPY STK)", ib.reqContractDetailsAsync,
                           Contract(secType="STK", symbol="SPY", exchange="SMART", currency="USD"))
        spy = d[0] if d else None
        if spy is None:
            rep.add("S9", "E-13", FAIL, "no SPY contract details")
        else:
            problems = check_liquid_hours(spy.liquidHours, spy.timeZoneId)
            rep.add("S9", "E-13", PASS if not problems else FAIL,
                    "SPY liquidHours agree with the calendar" if not problems else "; ".join(problems[:3]))
    except Exception as e:  # noqa: BLE001
        run.outcome("S9", "E-13", "SPY details", e)

    # XSP index, then S13 history BEFORE any option query (a slow chain cannot starve it)
    xsp = None
    try:
        q = await run.call("qualifyContractsAsync (XSP IND)", ib.qualifyContractsAsync,
                           Contract(secType="IND", symbol="XSP", exchange="CBOE", currency="USD"))
        xsp = q[0] if q and getattr(q[0], "conId", 0) else None
        if xsp is None:
            rep.add("S13", "ND-1/ND-3/FK-11", FAIL, "XSP index did not qualify")
    except Exception as e:  # noqa: BLE001
        run.outcome("S13", "ND-1/ND-3/FK-11", "XSP index qualify", e)
    closes = await _history(run, xsp, getattr(spy, "contract", None))

    # S10 option chains and details (narrow queries) -------------------------------
    opt_samples = await _xsp_options(run, Contract, xsp, closes.get("XSP"))
    opt_samples.update(await _spy_option(run, Contract, getattr(spy, "contract", None), closes.get("SPY")))

    # S11 / S12 snapshots ----------------------------------------------------------
    await _snapshots(run, opt_samples, spy)

    # S14 error codes --------------------------------------------------------------
    _error_codes(rep)

    # S15 manual rows --------------------------------------------------------------
    for refs, what in MANUAL_ROWS:
        rep.add("S15", refs, MANUAL, what)


def _error_codes(rep: Report) -> None:
    """S14, once per run: numeric codes only (message text can echo account data)."""
    if any(r.step == "S14" for r in rep.rows):
        return
    codes = sorted({c for c, _ in rep.errors})
    bad = sorted({c for c in codes if c in (100, 326, 1100)})
    rep.add("S14", "FK-10", PASS if not bad else FAIL, f"error codes seen: {codes or 'none'}")


async def _clock(run: _Runner) -> bool:
    """S3. reqCurrentTime `clock_samples` times, about `clock_gap_s` apart, each bounded.
    Per sample: monotonic round trip and the SIGNED delta (gateway minus host at the
    midpoint of the round trip). The verdict uses the worst |delta| with the unchanged
    thresholds, and only when every planned sample landed. The first missing reply ends
    sampling and the run (no PASS/FAIL from a subset; a landed sample over the stop
    threshold is still a STOP). Returns False when the run must stop. currentTime is "TWS's current time.
    TWS is synchronized with the server (not local computer) using NTP"
    (https://interactivebrokers.github.io/tws-api/interfaceIBApi_1_1EWrapper.html); ib_async
    builds it from whole epoch seconds (Wrapper.currentTime), hence 1 s resolution."""
    ib, s, rep, clock, mono = run.ib, run.s, run.rep, run.clock, run.mono
    deltas: list[float] = []
    n = max(1, s.clock_samples)
    for i in range(1, n + 1):
        if i > 1 and s.clock_gap_s > 0:
            await asyncio.sleep(max(0.0, min(s.clock_gap_s, run.left())))
        try:
            m0, h0 = mono(), clock()
            t = await run.call("reqCurrentTimeAsync", ib.reqCurrentTimeAsync)
            m1, h1 = mono(), clock()
            t = t if t.tzinfo else t.replace(tzinfo=UTC)
            d = (t - (h0 + (h1 - h0) / 2)).total_seconds()
            deltas.append(d)
            rep.add("S3", "Boot-4", NOTE, f"clock sample {i}/{n}: gateway minus host {d:+.1f} s, round trip "
                                          f"{m1 - m0:.3f} s (currentTime has whole-second resolution)")
        except WriteRefused:
            raise
        except StepTimeout as e:  # a missing sample is never a PASS; and stop sampling (below)
            rep.add("S3", "Boot-4", TIMEOUT, f"clock sample {i}/{n}: {e}")
            break
        except Exception as e:  # noqa: BLE001
            rep.add("S3", "Boot-4", FAIL, f"clock sample {i}/{n}: reqCurrentTime failed: {type(e).__name__}")
            break
    _account_time_note(run)
    if len(deltas) < n:
        # ib_async keys every reqCurrentTime future as "currentTime" (no request id), so a
        # late reply could be credited to the next sample: sampling ended at the first
        # missing reply, nothing more is sent on this socket, and a subset proves nothing.
        over = [d for d in deltas if abs(d) > s.stop_skew_s]
        if over:
            worst = max(over, key=abs)
            rep.add("S3", "Boot-4", STOP, f"gateway clock skew {abs(worst):.1f} s ({len(deltas)}/{n} samples, "
                                          f"gateway minus host {worst:+.1f} s, 1 s resolution)")
        else:
            rep.add("S3", "Boot-4", NOTE, f"clock not established ({len(deltas)}/{n} samples); "
                                          "sampling stopped at the first missing reply; run ended")
        return False
    worst = max(deltas, key=abs)
    skew = abs(worst)
    status = PASS if skew <= s.max_skew_s else STOP if skew > s.stop_skew_s else FAIL
    rep.add("S3", "Boot-4", status, f"gateway clock skew {skew:.1f} s (worst of {n}/{n} samples, "
                                    f"gateway minus host {worst:+.1f} s, 1 s resolution)")
    return status != STOP


def _account_time_note(run: _Runner) -> None:
    """Second, independent clock reading from the connect-time account subscription.
    ib_async's Wrapper.updateAccountTime discards the AccountTime message (body is `pass`),
    so no broker timestamp is kept without a new request; say so rather than send one. The
    message is the account's "last update system time"
    (https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates), not a clock."""
    run.rep.add("S3", "Boot-4", NOTE, "second clock reading: not available (ib_async discards the account "
                                      "update time; no new request sent)")


async def _loaded_values(run: _Runner, acct: str) -> list[Any]:
    """Values the connect-time subscription loaded. Waits (bounded) until AccountReady and
    NetLiquidation are present; never issues a second reqAccountUpdates."""
    rep, s = run.rep, run.s
    end = run.mono() + max(0.0, min(s.step_timeout, run.left()))
    while True:
        values = list(run.ib.accountValues(acct) or [])
        tags = {v.tag for v in values}
        if {"AccountReady", "NetLiquidation"} <= tags:
            rep.add("S4", "E-3", PASS, f"{len(values)} account values loaded by the connect-time subscription "
                                       "(no second reqAccountUpdates)")
            return values
        if run.mono() >= end:
            break
        await asyncio.sleep(0.1)
    if values:
        rep.add("S4", "E-3", TIMEOUT, f"connect-time subscription incomplete after {s.step_timeout:g} s: "
                                      f"{len(values)} values, AccountReady/NetLiquidation missing")
        return values
    rep.add("S4", "E-3", TIMEOUT, f"no account values from the connect-time subscription after "
                                  f"{s.step_timeout:g} s; account rows not checked")
    return []


async def _account_values(run: _Runner, acct: str, values: list[Any]) -> None:
    rep, clock = run.rep, run.clock
    tags = {(v.tag, v.currency) for v in values}
    ready = {str(v.value).lower() for v in values if v.tag == "AccountReady"}
    if "false" in ready:
        rep.add("S4", "E-3", STOP, "AccountReady is false")
        return
    rep.add("S4", "E-3", PASS if ready == {"true"} else FAIL, f"AccountReady {sorted(ready) or 'absent'}")
    want = {
        "FK-15/L-2": ("NetLiquidation", "ExcessLiquidity", "FullInitMarginReq", "FullMaintMarginReq"),
        "SG-01B": ("SettledCashByDate",),
        "SG-01C": ("LookAheadNextChange",),
        "L-3/H-3": ("AvailableFunds", "BuyingPower"),
        "D-12": ("TotalCashValue",),
    }
    names = {t for t, _ in tags}
    for refs, need in want.items():
        missing = [n for n in need if not any(t == n or t.startswith(n + "-") for t in names)]
        rep.add("S4", refs, PASS if not missing else FAIL,
                "tags present" if not missing else f"missing tags: {', '.join(missing)}")
    ccys = sorted({c for _, c in tags if c})
    rep.add("S4", "I17 FX", PASS if "USD" in ccys else FAIL, f"currencies seen: {', '.join(ccys) or 'none'}")
    base_tags = sorted({t for t, c in tags if c == "BASE"})
    rep.add("S4", "I17 FX", NOTE, f"tags carrying currency BASE: {', '.join(base_tags) or 'none'}")
    try:
        from stock_agent.ibkr.account_map import map_account

        map_account(values, at=clock())
        rep.add("S4", "FK-15", PASS, "map_account accepted the account view")
    except Exception as e:  # noqa: BLE001
        rep.add("S4", "FK-15", FAIL, f"map_account refused: {type(e).__name__}")  # never the message


def _pinned(values: list[Any], acct: str) -> list[Any]:
    """Only rows labelled with the pinned account. accountSummary labels its $LEDGER rows
    "All" (29 Dec probe: 50 keys, each twice): never the pinned account's evidence."""
    return [v for v in values if str(getattr(v, "account", "")) == acct]


def _first(values: list[Any], tag: str) -> float | None:
    for v in values:
        if v.tag == tag and v.currency != "BASE":
            n = _num(v.value)
            if n is not None:
                return n
    return None


def _freshness(rep: Report, values: list[Any], summ: list[Any] | None, acct: str) -> None:
    """The subscription's values are this connection's (the IB object is new per run);
    prove they are current by matching a fresh accountSummary request."""
    values, summ = _pinned(values, acct), (None if summ is None else _pinned(summ, acct))
    if not summ:
        rep.add("S4", "E-3", NOT_CHECKED, "freshness: no accountSummary to compare the subscription with")
        return
    a, b = _first(values, "NetLiquidation"), _first(summ, "NetLiquidation")
    if a is None or b is None:
        rep.add("S4", "E-3", FAIL, "freshness: NetLiquidation missing from the subscription or the summary")
        return
    ok = abs(a - b) <= max(1.0, 0.005 * max(abs(a), abs(b)))
    rep.add("S4", "E-3", PASS if ok else FAIL,
            f"freshness: subscription NetLiquidation matches a fresh accountSummary: {ok}")


def _ledger(rep: Report, values: list[Any], summ: list[Any] | None, acct: str) -> None:
    """SG-01A CashBalance and I17 ExchangeRate, with the absent case classified. The real
    pinned stream key is "$LEDGER-CashBalance" (per-currency prefix setting on; 29 Dec probe:
    USD and BASE rows, no bare names); summary rows count only when labelled with the pinned
    account (its $LEDGER rows come as "All")."""
    values = _pinned(values, acct)
    summ = None if summ is None else _pinned(summ, acct)
    views = [("subscription", values)] + ([("summary $LEDGER", summ)] if summ else [])
    cb = {name: sorted({v.currency for v in vs if v.tag == LEDGER_PREFIX + "CashBalance"}) for name, vs in views}
    fx = {name: sorted({v.currency for v in vs if v.tag == LEDGER_PREFIX + "ExchangeRate"}) for name, vs in views}
    where = "; ".join(f"{n}: {', '.join(c) or 'none'}" for n, c in cb.items())
    money = [_num(v.value) for _, vs in views for v in vs if v.tag in ("TotalCashValue", "NetLiquidation")]
    known = [m for m in money if m is not None]
    zero = bool(known) and len(known) == len(money) and all(m == 0 for m in known)
    if any(cb.values()):
        rep.add("S4", "SG-01A", PASS, f"CashBalance rows by currency ({where})")
    elif summ is None:
        rep.add("S4", "SG-01A", FAIL, "CashBalance absent from the subscription and the summary could not be "
                                      "read: unfunded or real gap is undetermined")
    elif zero:
        rep.add("S4", "SG-01A", NOT_CHECKED, "CashBalance absent from the subscription and the $LEDGER summary; "
                                             "TotalCashValue and NetLiquidation are 0: unfunded account, no ledger "
                                             "yet. Re-run after funding")
    else:
        rep.add("S4", "SG-01A", FAIL, "CashBalance absent from the subscription and the $LEDGER summary while the "
                                      "account holds cash or value: real gap")
    cash_ccys = {c for cs in cb.values() for c in cs if c and c != "BASE"}
    base = next((v.currency for v in values if v.tag == "NetLiquidation" and v.currency not in ("", "BASE")), "")
    if any(fx.values()):
        rep.add("S4", "I17 FX", PASS, "ExchangeRate rows by currency (" +
                "; ".join(f"{n}: {', '.join(c) or 'none'}" for n, c in fx.items()) + ")")
    elif not cash_ccys:
        status = rep.rows[-1].status if rep.rows[-1].refs == "SG-01A" else FAIL
        rep.add("S4", "I17 FX", status, "ExchangeRate absent: no per-currency ledger at all (same cause as SG-01A)")
    elif base and cash_ccys <= {base}:
        rep.add("S4", "I17 FX", NOT_CHECKED, f"ExchangeRate absent; single-currency ledger ({base} = base): the FX "
                                             "conversion path cannot be exercised, not a gap")
    else:
        rep.add("S4", "I17 FX", FAIL, f"ExchangeRate absent while cash is held in "
                                      f"{', '.join(sorted(cash_ccys))} (base {base or 'unknown'}): real gap")


async def _probe_resubscribe(run: _Runner, acct: str) -> None:
    """S5R (opt-in): after reqAccountUpdates(False, acct), does reqAccountUpdates(True, acct)
    resend the values and accountDownloadEnd? (ib_async's reqAccountUpdatesAsync future
    resolves on accountDownloadEnd: ib_async wrapper.py accountDownloadEnd -> _endReq.)
    The unsubscribe has no reply in the API, so its side is the send; the resubscribe is
    bounded by resubscribe_timeout. The finally block always leaves a subscribe sent."""
    ib, rep, s = run.ib, run.rep, run.s
    refs = "E-3 resubscribe"
    count = [0]

    def on_value(v: Any) -> None:
        if getattr(v, "account", acct) == acct:
            count[0] += 1

    ev = None
    unsubscribed = resubscribe_sent = False
    try:
        ev = ib.account_value_event
        ev += on_value
        ib.account_updates_unsubscribe(acct)
        unsubscribed = True
        rep.add("S5R", refs, NOTE, "account-updates unsubscribe sent (the API sends no reply)")
        await asyncio.sleep(min(0.5, max(0.0, run.left())))
        count[0] = 0
        fut = ib.reqAccountUpdatesAsync(acct)   # sends reqAccountUpdates(True, acct) now
        resubscribe_sent = True
        try:
            await run.call("reqAccountUpdatesAsync (resubscribe)", lambda: fut, bound=s.resubscribe_timeout,
                           own_bound=True)
            rep.add("S5R", refs, PASS, f"resubscribe: accountDownloadEnd arrived True, {count[0]} rows resent")
        except StepTimeout as e:
            rep.add("S5R", refs, TIMEOUT, f"resubscribe: accountDownloadEnd arrived False ({e}), "
                                          f"{count[0]} rows resent")
    except Exception as e:  # noqa: BLE001
        rep.add("S5R", refs, FAIL, f"resubscribe probe failed: {type(e).__name__}")
    finally:
        if unsubscribed and not resubscribe_sent:
            try:
                fut = ib.reqAccountUpdatesAsync(acct)
                resubscribe_sent = True
                await run.call("reqAccountUpdatesAsync (restore)", lambda: fut, bound=s.resubscribe_timeout,
                           own_bound=True)
            except Exception:  # noqa: BLE001 - the subscribe was sent even if no download end came
                pass
        subscribed = resubscribe_sent or not unsubscribed
        if ev is not None:
            try:
                ev -= on_value
            except Exception:  # noqa: BLE001
                pass
        rep.add("S5R", refs, NOTE, f"account-updates subscription left subscribed: {subscribed}")


async def _completed_orders(run: _Runner) -> None:
    rep = run.rep
    try:
        done = await run.call("reqCompletedOrdersAsync", run.ib.reqCompletedOrdersAsync, False,
                              bound=min(run.s.completed_timeout, run.s.step_timeout),
                              refuse=frozenset({READ_ONLY_REFUSED}))
        rep.add("S8", "FK-5", PASS, f"{len(done or [])} completed order(s)")
    except Refused as e:
        rep.add("S8", "FK-5", NOT_CHECKED, f"completed orders not checked in read-only API mode: the Gateway "
                                           f"refused reqCompletedOrders (error {e.code})")
    except StepTimeout as e:
        if any(c == READ_ONLY_REFUSED for c, _ in rep.errors):
            rep.add("S8", "FK-5", NOT_CHECKED, f"completed orders not checked in read-only API mode: {e}; "
                                               f"error {READ_ONLY_REFUSED} seen this session")
        else:
            rep.add("S8", "FK-5", TIMEOUT, str(e))
    except Exception as e:  # noqa: BLE001
        run.outcome("S8", "FK-5", "completed orders", e)


async def _history(run: _Runner, xsp: Any, spy: Any) -> dict[str, float]:
    """S13, each request bounded on its own. Returns the last closes (strike choice only;
    never printed)."""
    rep, s = run.rep, run.s
    closes: dict[str, float] = {}
    asks = [(xsp, "TRADES", "XSP TRADES", "XSP"), (xsp, "OPTION_IMPLIED_VOLATILITY", "XSP IV", None),
            (spy, "ADJUSTED_LAST", "SPY ADJUSTED_LAST", "SPY")]
    for c, what, label, key in asks:
        if c is None:
            rep.add("S13", "ND-1/ND-3/FK-11", FAIL, f"{label}: no contract")
            continue
        try:  # ADJUSTED_LAST needs endDateTime="" (TWS API historical limitations)
            inner = max(0.5, min(s.step_timeout, run.left()) - 0.5)
            bars = await run.call(f"reqHistoricalDataAsync ({label})", run.ib.reqHistoricalDataAsync, c,
                                  endDateTime="", durationStr="1 Y", barSizeSetting="1 day", whatToShow=what,
                                  useRTH=True, formatDate=1, timeout=inner)
            n = len(bars or [])
            rep.add("S13", "ND-1/ND-3/FK-11", PASS if n >= s.min_bars else FAIL, f"{label}: {n} daily bars")
            last = _num(getattr(bars[-1], "close", None)) if n else None
            if key and last and last > 0:
                closes[key] = last
        except Exception as e:  # noqa: BLE001
            run.outcome("S13", "ND-1/ND-3/FK-11", label, e)
    return closes


def _nearest(strikes: list[float], ref: float | None, n: int = 1) -> list[float]:
    ks = sorted({float(k) for k in strikes if _num(k) is not None and float(k) > 0})
    if not ks:
        return []
    ref = ref if ref and ref > 0 else ks[len(ks) // 2]
    return sorted(ks, key=lambda k: (abs(k - ref), k))[:n]


def _expiry(exps: list[str], today: date, min_days: int) -> str | None:
    ok = []
    for e in exps:
        try:
            d = date(int(e[:4]), int(e[4:6]), int(e[6:8]))
        except (ValueError, TypeError):
            continue
        if d >= today:
            ok.append((d, e))
    ok.sort()
    later = [e for d, e in ok if d >= today + timedelta(days=min_days)]
    return later[0] if later else (ok[-1][1] if ok else None)


async def _xsp_options(run: _Runner, Contract: Any, xsp: Any, ref: float | None) -> dict[str, Any]:
    from stock_agent.ibkr.contracts import format_occ, index_settlement_proof, occ_from_local_symbol

    ib, rep = run.ib, run.rep
    out: dict[str, Any] = {}
    if xsp is None:
        rep.add("S10", "D-5/ND-4", FAIL, "XSP chain not read: the XSP index did not qualify")
        return out
    try:
        chains = await run.call("reqSecDefOptParamsAsync (XSP)", ib.reqSecDefOptParamsAsync, "XSP", "", "IND",
                                xsp.conId)
    except Exception as e:  # noqa: BLE001
        run.outcome("S10", "D-5/ND-4", "XSP chain", e)
        return out
    chain = next((c for c in chains or [] if c.tradingClass == "XSP"), None)
    if chain is None:
        rep.add("S10", "D-5/ND-4", FAIL, "no XSP trading class in the option chain")
        return out
    exp = _expiry(list(chain.expirations), run.clock().date(), 0)
    ks = _nearest(list(chain.strikes), ref)
    if exp is None or not ks:
        rep.add("S10", "D-5/ND-4", FAIL, "XSP chain has no future expiry or no strikes")
        return out
    k = ks[0]
    for right in ("C", "P"):
        occ = format_occ("XSP", date(int(exp[:4]), int(exp[4:6]), int(exp[6:8])), right, k)
        try:
            d = await run.call(f"reqContractDetailsAsync (XSP {exp} {right} {k:g})", ib.reqContractDetailsAsync,
                               Contract(secType="OPT", symbol="XSP", lastTradeDateOrContractMonth=exp,
                                        strike=float(k), right=right, exchange="SMART", currency="USD",
                                        tradingClass="XSP", multiplier="100"))
        except Exception as e:  # noqa: BLE001
            run.outcome("S10", "D-5/ND-4", f"XSP {right} details", e)
            continue
        det = next((x for x in d or [] if occ_from_local_symbol(x.contract.localSymbol) == occ), None)
        ok, why = index_settlement_proof(occ, det) if det is not None else (False, "no details")
        rep.add("S10", "D-5/ND-4", PASS if ok else FAIL, f"XSP {right} settlement proof: {why or 'proved'}")
        if det is not None:
            venues = {x.strip() for x in str(det.validExchanges).split(",")}
            rep.add("S10", "row 50 (route pin)", PASS if "CBOE" in venues else FAIL,
                    f"XSP {right} validExchanges include CBOE: {'CBOE' in venues}")
            out[f"XSP{right}"] = det.contract
    return out


async def _spy_option(run: _Runner, Contract: Any, spy: Any, ref: float | None) -> dict[str, Any]:
    """One fully specified SPY put: expiry >= 7 days out, strike nearest the last close,
    right P, SMART, trading class SPY, multiplier 100. At most three strikes are tried."""
    ib, rep = run.ib, run.rep
    refs = "row 50 (route pin)"
    if spy is None or not getattr(spy, "conId", 0):
        rep.add("S10", refs, FAIL, "SPY option not read: no SPY contract")
        return {}
    try:
        chains = await run.call("reqSecDefOptParamsAsync (SPY)", ib.reqSecDefOptParamsAsync, "SPY", "", "STK",
                                spy.conId)
    except Exception as e:  # noqa: BLE001
        run.outcome("S10", refs, "SPY chain", e)
        return {}
    cands = [c for c in chains or [] if c.tradingClass == "SPY"]
    chain = next((c for c in cands if c.exchange == "SMART"), cands[0] if cands else None)
    if chain is None:
        rep.add("S10", refs, FAIL, "no SPY trading class in the option chain")
        return {}
    exp = _expiry(list(chain.expirations), run.clock().date(), 7)
    ks = _nearest(list(chain.strikes), ref, 3)
    if exp is None or not ks:
        rep.add("S10", refs, FAIL, "SPY chain has no future expiry or no strikes")
        return {}
    for k in ks:
        try:
            d = await run.call(f"reqContractDetailsAsync (SPY {exp} P {k:g})", ib.reqContractDetailsAsync,
                               Contract(secType="OPT", symbol="SPY", lastTradeDateOrContractMonth=exp,
                                        strike=float(k), right="P", exchange="SMART", currency="USD",
                                        tradingClass="SPY", multiplier="100"))
        except Exception as e:  # noqa: BLE001
            run.outcome("S10", refs, f"SPY {exp} P {k:g} details", e)
            return {}
        det = d[0] if d else None
        if det is None:
            continue  # strike not listed for this expiry: try the next nearest
        venues = {x.strip() for x in str(det.validExchanges).split(",")}
        ok = "CBOE" in venues and det.underSecType == "STK"
        rep.add("S10", refs, PASS if ok else FAIL,
                f"SPY {exp} P {k:g}: CBOE listed {'CBOE' in venues}, underlying {det.underSecType}")
        return {"SPYP": det.contract}
    rep.add("S10", refs, FAIL, f"SPY {exp} P: none of strikes {', '.join(f'{k:g}' for k in ks)} listed")
    return {}


async def _snapshots(run: _Runner, opts: dict[str, Any], spy: Any) -> None:
    ib, s, rep = run.ib, run.s, run.rep
    ib.reqMarketDataType(1)
    contracts = list(opts.values())
    if not contracts:
        rep.add("S11", "FK-8/H-2/ND-2", FAIL, "no option contracts to snapshot")
    else:
        try:
            tickers = await run.call("reqTickersAsync", ib.reqTickersAsync, *contracts)
            for key, t in zip(opts, tickers or [], strict=False):
                two = _finite(t.bid) and _finite(t.ask)
                g = getattr(t, "modelGreeks", None)
                delta = getattr(g, "delta", None) if g is not None else None
                ok = t.marketDataType == 1 and two and g is not None
                if key.endswith("P") and ok:
                    ok = delta is not None and float(delta) < 0
                rep.add("S11", "FK-8/H-2/ND-2", PASS if ok else FAIL,
                        f"{key}: type {t.marketDataType}, two-sided {two}, greeks {g is not None}, delta<0 "
                        f"{None if delta is None else float(delta) < 0}")
        except Exception as e:  # noqa: BLE001
            run.outcome("S11", "FK-8/H-2/ND-2", "option snapshots", e)
    if spy is None:
        rep.add("S12", "ND-1", SKIP, "no SPY contract")
        return
    wait = min(s.tick_wait, max(0.0, run.left()))
    if s.tick_wait > 0 and wait <= 0:
        rep.add("S12", "ND-1", TIMEOUT, "tick 106: not attempted, run deadline reached")
        return
    t = ib.reqMktData(spy.contract, "106", False, False)
    try:
        if wait > 0:
            await asyncio.sleep(wait)
        iv = getattr(t, "impliedVolatility", None)
        rep.add("S12", "ND-1", PASS if _finite(iv) else FAIL, f"tick 106 IV30 present {_finite(iv)}")
    finally:
        try:
            ib.cancelMktData(spy.contract)
        except Exception:  # noqa: BLE001
            pass


def _emit(line: str) -> None:
    print(line, flush=True)


def main(argv: list[str] | None = None, *, ib_factory: Callable[[], Any] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m stock_agent.ibkr.first_contact",
                                 description="IBKR read-only first-contact handshake (no orders, ever).")
    ap.add_argument("--client-id", type=int, default=DEFAULT_CLIENT_ID)
    ap.add_argument("--tick-wait", type=float, default=3.0, help="seconds to wait for generic tick 106")
    ap.add_argument("--step-timeout", type=float, default=15.0, help="bound on every broker request (s)")
    ap.add_argument("--deadline", type=float, default=160.0, help="bound on the whole run (s)")
    ap.add_argument("--probe-resubscribe", action="store_true",
                    help="opt-in S5R: unsubscribe/resubscribe account updates once (lead ruling B)")
    args = ap.parse_args(argv)
    s = Settings.from_env(client_id=args.client_id, tick_wait=args.tick_wait, step_timeout=args.step_timeout,
                          deadline_s=args.deadline, probe_resubscribe=args.probe_resubscribe)
    if ib_factory is None:
        from stock_agent.ibkr.ib_api import make_ib

        ib_factory = make_ib
    rep = asyncio.run(run_checks(ib_factory(), s, sink=_emit))
    for line in rep.lines()[rep.emitted:]:
        _emit(line)
    code = rep.exit_code()
    _emit(scrub(f"RESULT {RESULT_WORD[code]} (exit {code})"))
    return code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
