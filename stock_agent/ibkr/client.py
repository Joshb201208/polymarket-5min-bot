"""IbkrClient: the Broker protocol over IB Gateway (stock side + shared core).

Options entry points delegate to an attached options desk (broker_execution's
combos.py / news_data's options_data.py). Design and doc sources:
notes/ibkr/equity_broker.md, INTERFACES.md v1.1 §3/§5/§8. Every behaviour cited
there; the main ones inline below.
"""

from __future__ import annotations

import asyncio
import contextvars
from contextlib import contextmanager, nullcontext as _nullcontext
import re
import secrets
import dataclasses
import inspect
import json
import logging
import math
import os
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Any, Literal

from stock_agent.broker import (
    _OCC_RE,
    AccountConfig,
    BrokerError,
    BrokerOrder,
    BrokerPosition,
    CalendarDay,
    MarketClock,
    OrderRequest,
    round_price,
)
from stock_agent.ibkr import IBKR_CAPABILITIES
from stock_agent.ibkr.fills import LIQUIDATION_SOURCE, RevisionConflict
from stock_agent.ibkr import calendar as cal
from stock_agent.ibkr.gateway_marker import MarkerState, file_witness, marker_paths, marker_state
from stock_agent.ibkr.gateway_marker import boot_health_uid as _boot_health_uid
from stock_agent.ibkr.gateway_marker import boot_paper_health_uid as _boot_paper_health_uid
from stock_agent.config import pause_marker_present
from stock_agent.ibkr.ib_types import Contract, Order
from stock_agent.ibkr.errors import error_kind
from stock_agent.ibkr.reconcile_gate import ReconcileGate, Snapshot, Verdict, evaluate, snapshot_counts
from stock_agent.ibkr.reconcile_gate import freeze_class as rg_freeze_class, heartbeat as rg_heartbeat
from stock_agent.ibkr.reconcile_gate import publish as rg_publish
from stock_agent.ibkr.mapping import (
    OWN,
    UNSET_ABOVE,
    WORKING_AT_IBKR,
    StopExpectation,
    StopProof,
    bot_symbol,
    fill_activity,
    ib_symbol,
    last_error,
    locally_cancelled_after_error,
    num,
    order_id_of,
    order_origin,
    parse_pending,
    server_status,
    stock_order_fields,
    stop_proof,
    to_broker_order,
    to_position,
    unset,
    whole_shares,
)
from stock_agent.ibkr.ports import FillJournal, LatchDeferred, LatchWalFailed, MemoryOrderStore, OrderStore
from stock_agent.probe_policy import (
    LATCH_RECEIPT_LABEL,
    LATCH_UNVERIFIED_TEXT,
    PROBE_STAFFED_TEXT,
    StopNotListed,
    probe_stop_cid,
)
from stock_agent.ibkr.session import ACCOUNT_PROOF_TTL_S, IbkrSession, IbkrSettings, exc_name, fingerprint
from stock_agent.ibkr.session import cross_mode_reason as _cross_mode_reason
from stock_agent.ibkr.account_proof import (HEARTBEAT_S, MARGIN_NO_BORROW, STREAM_ONLY, RequestRows, StreamProof,
                                            proof_gaps, regime_of)
from stock_agent.margin_capacity import ENTRY_BUFFER
from stock_agent.price_service import PROBE_FEEDS
from stock_agent.ibkr import bracket
from stock_agent.ibkr import mode_pin
from stock_agent.ibkr import entry_fence
from stock_agent.ibkr import entry_lock
from stock_agent.ibkr import write_interlock as wil
from stock_agent.ibkr import wire_fence
from stock_agent.stage2_pause import broker_hold_reason


SDK_PIN = ("ib_async", "2.1.0")     # the exact-frame renderer relies on this SDK's serializer


def _beat_zone(settings: Any) -> Any:
    """Rule 4: the Gateway beat timezone (IbkrSettings.gateway_beat_tz, default
    America/New_York). Unknown or invalid = None: no beat is ever plausible (entries off)."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(str(getattr(settings, "gateway_beat_tz", "America/New_York") or ""))
    except Exception:  # noqa: BLE001 - invalid zone = no heartbeat
        return None

def _proof_zone(settings: Any) -> Any:
    """Risk ruling 10 on d57e38f: the beat zone for the aged-out executions proof, validated
    here with no fallback: the setting is explicitly present, a non-empty string, and loads
    as exactly that IANA key. Anything else = None (the aged-out branch is UNKNOWN)."""
    v = getattr(settings, "gateway_beat_tz", None)
    if type(v) is not str or not v or v != v.strip():
        return None
    try:
        from zoneinfo import ZoneInfo
        z = ZoneInfo(v)
    except Exception:  # noqa: BLE001 - invalid zone = unproven
        return None
    return z if getattr(z, "key", None) == v else None


def sdk_pin_why() -> str | None:
    """Risk/lead on bca40e6 (a): the exact ib_async the frame renderer was proven against,
    else why not (every write then holds)."""
    try:
        import importlib.metadata as _md
        ver = _md.version(SDK_PIN[0])
        from ib_async import client as _sdk_client
    except Exception as e:  # noqa: BLE001 - no pinned SDK = no real writes
        return f"the pinned {SDK_PIN[0]} {SDK_PIN[1]} is not importable ({type(e).__name__})"
    if ver != SDK_PIN[1]:
        return f"{SDK_PIN[0]} {ver} is not the pinned {SDK_PIN[1]}"
    cls = getattr(_sdk_client, "Client", None)
    missing = [n for n in ("placeOrder", "cancelOrder", "exerciseOptions", "send", "_prefix", "getReqId")
               if not callable(getattr(cls, n, None))]
    return f"the pinned SDK Client lacks {', '.join(missing)}" if missing else None


class _FrameCapture:
    """The capture shim the SDK's own serializer writes into (no socket)."""

    def __init__(self, server_version: int) -> None:
        self._sv = int(server_version)
        self.out: list[str] = []

    def serverVersion(self) -> int:  # noqa: N802 - the SDK's name
        return self._sv

    def isConnected(self) -> bool:  # noqa: N802
        return True

    def sendMsg(self, msg: str) -> None:  # noqa: N802
        self.out.append(msg)

    def send(self, *fields: Any, makeEmpty: bool = True) -> None:  # noqa: N803
        from ib_async.client import Client as _C
        _C.send(self, *fields, makeEmpty=makeEmpty)


def _sdk_would_queue(cl: Any) -> bool:
    """True when ib_async 2.1.0 ``Client.sendMsg`` (client.py:323-346) would put the next
    frame in ``_msgQ`` instead of writing it now: the same window test on the SDK's own
    ``_timeQ`` with the SDK's own monotonic loop clock (``getLoop().time()``; not a wall
    clock). Unknown = True (refused, not sent)."""
    try:
        from ib_async.util import getLoop

        cap = int(cl.MaxRequests)
        if not cap:
            return False
        t, w = getLoop().time(), float(cl.RequestsInterval)
        return sum(1 for x in cl._timeQ if not t - x > w) >= cap
    except Exception:  # noqa: BLE001 - unknown = busy
        return True


# unit P: the single-use secret of the probe's trusted fill-protection lane, visible only to
# the task (and the awaits) inside ``IbkrClient.probe_stop_lane``
_PROBE_STOP_SECRET: contextvars.ContextVar[str | None] = contextvars.ContextVar("ibkr_probe_stop", default=None)
from stock_agent.ibkr.entry_permit import EntryPermit, ExecBook, stock_fee_reserve

logger = logging.getLogger(__name__)

_ACK_STATES = frozenset({"PreSubmitted", "Submitted", "Filled", "Cancelled", "ApiCancelled", "Inactive",
                         "PendingCancel", "PreCancelled"})

_NY = ZoneInfo("America/New_York")
# Stage 2 item 5 (lead ruling C1-C6): restart takeover of a dead owner's RUNNING record
TAKEOVER_WAIT = "a restarted process takes over the write interlock only after a clean IBKR reconcile"
TAKEOVER_COUNT_ROW = "stage2_takeovers_by_ny_day"
TAKEOVER_LOG_PREFIX = "stage2_takeover:"
TAKEOVER_MAX_PER_DAY = 3
PROBE_QUOTE_MAX_AGE_S = 60


class ProofPending(str):
    """A stop-proof reason that is ONLY the bot's own stop still in its initial PendingSubmit
    (every other check passed): the one result verify_probe_stop re-reads."""

PROBE_ALL_IN_CAP = Decimal("37.50")


def _book_age_ok(now: datetime, as_of: Any) -> bool:
    """Approved Friday amendment: 0 <= age <= 60 s (a future-dated book refuses)."""
    if not isinstance(as_of, datetime) or as_of.tzinfo is None:
        return False
    return timedelta(0) <= now - as_of <= timedelta(seconds=PROBE_QUOTE_MAX_AGE_S)


def probe_price(q: Any, now: datetime, ticket: dict[str, Any], *, feed: Any) -> tuple[Decimal | None, str]:
    """P2 price rule: a fresh (0..60 s, never future-dated), positive, non-crossed quote with
    a displayed offer size for the ticket's symbol; the ask rounded UP to a valid tick (0.01 at or above $1, else
    0.0001); <= the ticket limit; notional + fee reserve <= max_cost and $37.50."""
    if q is None:
        return None, "no quote"
    if feed not in PROBE_FEEDS or getattr(q, "source", None) != f"alpaca_{feed}_book":
        return None, f"the quote is not the live {feed} book (source {getattr(q, 'source', None)!r})"
    if str(getattr(q, "symbol", "") or "").upper() != str(ticket["symbol"]).upper():
        return None, "the quote is for another symbol"
    bid, ask, as_of = _dec(getattr(q, "bid", None)), _dec(getattr(q, "ask", None)), getattr(q, "as_of", None)
    if bid is None or ask is None or not bid.is_finite() or not ask.is_finite() or bid <= 0 or ask <= 0:
        return None, "no positive bid and ask"
    if bid > ask:
        return None, "the quote is crossed"
    if not _book_age_ok(now, as_of):
        why = "has no time" if not isinstance(as_of, datetime) or as_of.tzinfo is None else \
            f"is not fresh (must be 0..{PROBE_QUOTE_MAX_AGE_S}s old: {(now - as_of).total_seconds():.1f}s)"
        return None, f"the quote {why}"
    size = _dec(getattr(q, "ask_size", None))   # risk (d); lead A3 on 3179d2b: a quote object
    if size is None or size <= 0:               # without the field has no offer size (gates, never skips)
        return None, "no displayed offer size"
    tick = Decimal("0.01") if ask >= 1 else Decimal("0.0001")
    price = (ask / tick).to_integral_value(rounding=ROUND_CEILING) * tick
    limit, cap = Decimal(ticket["limit"]), Decimal(ticket["max_cost"])
    if price > limit:
        return None, f"the ask {price} is above the ticket limit {limit}"
    cost = price + stock_fee_reserve(Decimal(1), price, _fee_minimum())
    if cost > cap or cost > PROBE_ALL_IN_CAP:
        return None, f"the all-in cost {cost} is above {min(cap, PROBE_ALL_IN_CAP)}"
    return price, ""


def _usd(summary: Any, tag: str) -> Decimal | None:
    """A summary amount carried explicitly as USD (lead addendum 2); else None."""
    row = summary.rows.get((tag, "USD"))
    v = _dec(getattr(row, "value", None)) if row is not None and getattr(row, "currency", "") == "USD" else None
    return v if v is not None and v.is_finite() and abs(v) < Decimal("1e12") else None


def _min_free_cash(config: Any) -> Decimal:
    """The risk manager's free-cash floor (MIN_FREE_CASH_PCT), kept at the final send too."""
    from stock_agent.config import Config
    return Decimal(str(getattr(config or Config, "MIN_FREE_CASH_PCT", 0.02)))


def _data_feed(config: Any) -> Any:
    """The configured Alpaca data feed (the only source a probe may be priced from)."""
    from stock_agent.config import Config
    return getattr(config or Config, "ALPACA_DATA_FEED", None)


def _min_excess(config: Any) -> Decimal:
    from stock_agent.config import Config
    return Decimal(str(getattr(config or Config, "MARGIN_MIN_EXCESS_PCT", 0) or 0))


def _fee_minimum() -> Decimal:
    from stock_agent.performance import live_min_stock_fee_per_order
    return live_min_stock_fee_per_order()


def _norm_regime(raw: str) -> str | None:
    """A broker TradingType-S value's regime (account_proof.regime_of: STKNOPT is exact)."""
    return regime_of(raw) or (raw if raw in {"cash", "regt", "portfolio"} else None)


PIN_REGIMES = frozenset({"cash", "regt", "portfolio", MARGIN_NO_BORROW})


def _pin_regime(raw: object) -> str | None:
    """The configured IBKR_EXPECTED_REGIME as one exact pin name (None: unset or unknown).
    Never a broker string: STKNOPT names a broker value, not a pin."""
    text = str(raw or "").strip().lower()
    return text if text in PIN_REGIMES else None


# security S-B2-1 / S-B3-1d: one definition of the page filters, shared with the
# broker-agnostic engine (stock_agent.logging_setup.page_safe_text)
from stock_agent.logging_setup import PAGE_LONG_NUMBER_RE as _LONG_NUMBER_RE  # noqa: E402


def _safe_reason(why: str) -> str:
    """Security S3 on 335cbf1: a hold / fault reason for the interlock file, status and
    pages: account ids redacted, and any number of 5+ digits (balances, order / perm ids)
    masked. Short counts, generations and dates stay readable."""
    from stock_agent.logging_setup import redact_text
    return _LONG_NUMBER_RE.sub("[n]", redact_text(str(why)))


_PAGE_REDACTED = "[redacted]"
_HELD_DEFAULT = "the write interlock is held"


def _page_safe(why: str, limit: int = 300, default: str = _PAGE_REDACTED) -> str:
    """Security S-B2-1: defence in depth for the latch text (pages, status, the record):
    _safe_reason plus filesystem paths and permId / orderId / execId tokens removed.
    Security S-B3-1a: applied to the REASON, never the whole multi-sentence template
    (``limit`` bounds the reason only). Risk 3 / S-B6-3 on B6: never blank: a reason the
    filter empties (or an empty one) is the site's controlled ``default``."""
    from stock_agent.logging_setup import PAGE_WITHHELD, page_safe_text
    out = page_safe_text(why, limit)
    return out if out.strip() and out != PAGE_WITHHELD else default


# security S-B3-1a: a composed hold reason (the original hold + the post-probe hold) may
# exceed 300 characters; the page filter keeps it whole up to this bound
_PAGE_REASON_MAX = 1200


def _dec(v: Any) -> Decimal | None:
    """A finite, set number; None for absent, non-finite or ib_async's UNSET_DOUBLE.
    UNSET_INTEGER (2**31 - 1) is a valid number here: no field read through _dec defaults
    to it in ib_async 2.1.0 (ids default 0); prices go through _price, which bounds it."""
    try:
        d = Decimal(str(v))
    except (ArithmeticError, ValueError, TypeError):
        return None
    return d if d.is_finite() and abs(d) < Decimal(str(UNSET_ABOVE)) else None


PRICE_BOUND = Decimal("1e9")
PROBE_SHARES = Decimal(1)       # the stage 1 probe is exactly one share


def _price(v: Any) -> Decimal | None:
    """The one bound every cost/fee/margin computation uses: a positive price below
    PRICE_BOUND, else None (unbounded: the caller refuses or prices nothing)."""
    p = _dec(v)
    return p if p is not None and 0 < p < PRICE_BOUND else None


def _data_path(config: Any, name: str) -> Path | None:
    d = getattr(config, "DATA_DIR", None) if config is not None else None
    return Path(d) / name if d else None


def _default_fill_journal(config: Any) -> Any:
    """broker_execution's durable journal (gateway re-serves executions since midnight only)."""
    from stock_agent.ibkr.fills import FillJournal as DurableJournal

    path = _data_path(config, "ibkr_fills.sqlite3")
    try:
        return DurableJournal(path if path is not None else ":memory:")
    except Exception as e:  # noqa: BLE001 - U1: the client will not start, with an alert at connect
        logger.critical("IBKR fill journal unavailable: %s", type(e).__name__)
        return UnavailableFillJournal(exc_name(e))


def _default_order_store(config: Any) -> Any:
    """broker_execution's write-ahead id map; without it the client stays read-only."""
    try:
        from stock_agent.ibkr.orders_store import make_order_store  # type: ignore[attr-defined]
    except ImportError:
        return MemoryOrderStore()
    try:
        return make_order_store(config)
    except Exception as e:  # noqa: BLE001 - T4: the client will not start, with an alert at connect
        logger.critical("IBKR orders DB unavailable: %s", type(e).__name__)
        return UnavailableOrderStore(exc_name(e))


class UnavailableOrderStore:
    """T4: the orders DB could not be opened (e.g. read-only). Every use raises, and
    connect() alerts and refuses to start, so nothing is ever sent without it."""

    persistent = True

    def __init__(self, reason: str) -> None:
        self.unavailable = reason

    def __getattr__(self, name: str) -> Any:
        raise OSError(f"IBKR orders DB unavailable ({self.unavailable})")


class UnavailableFillJournal:
    """U1: the fill journal could not be opened (e.g. a read-only DATA_DIR). Every use
    raises, and connect() alerts and refuses to start."""

    persistent = True
    our_client_id = 0

    def __init__(self, reason: str) -> None:
        self.unavailable = reason

    def __getattr__(self, name: str) -> Any:
        raise OSError(f"IBKR fill journal unavailable ({self.unavailable})")


# ib_async 2.1.0's reqAccountSummaryAsync tags without DayTradesRemainingT+1..T+4, plus the
# per-currency ledger ($LEDGER:ALL: CashBalance, ExchangeRate, TotalCashValue, ...).
ACCOUNT_SUMMARY_TAGS = (
    "AccountType,NetLiquidation,TotalCashValue,SettledCash,AccruedCash,BuyingPower,"
    "EquityWithLoanValue,PreviousDayEquityWithLoanValue,GrossPositionValue,RegTEquity,RegTMargin,"
    "SMA,InitMarginReq,MaintMarginReq,AvailableFunds,ExcessLiquidity,Cushion,FullInitMarginReq,"
    "FullMaintMarginReq,FullAvailableFunds,FullExcessLiquidity,LookAheadNextChange,"
    "LookAheadInitMarginReq,LookAheadMaintMarginReq,LookAheadAvailableFunds,"
    "LookAheadExcessLiquidity,HighestSeverity,DayTradesRemaining,Leverage,$LEDGER:ALL"
)

# Gateway vs server clock. reqCurrentTime has whole-second resolution, so each sample is
# compared at the local midpoint of its round trip with 1 s of rounding allowance; the
# worst of CLOCK_SAMPLES signed deltas counts. Phase B saw a constant ~1031 s offset appear
# mid-session. https://interactivebrokers.github.io/tws-api/interfaceIBApi_1_1EWrapper.html
MAX_CLOCK_SKEW_S = 5.0
CLOCK_SAMPLES = 3
# Lead 29 Dec (real Gateway 10.50): a reqCurrentTime sent less than about 1 s after the
# previous one on the same connection is silently dropped (never answered). Samples, from
# every caller on this client's connection, are therefore at least this far apart.
CLOCK_SPACING_S = 1.1
# Risk 29 Dec: a check seeds (or, after any failure or a new connection generation, reseeds)
# with CLOCK_SAMPLES fresh spaced samples; after that each check takes ONE fresh sample and
# judges the worst of it and the latest CLOCK_SAMPLES - 1 earlier samples of the same
# generation, none older than this. A desk idea (10 s budget) reads the account twice.
CLOCK_WINDOW_S = 210.0
# Risk R3: wall and monotonic elapsed over one clock round trip may differ by at most this
# (a wall step during the sample makes its midpoint meaningless: the check fails closed).
CLOCK_ELAPSED_TOL_S = 0.25
# Risk R1 / lead ruling 29 Dec: reqCurrentTime carries no request id, so a request that timed
# out, was cancelled in flight or answered malformed leaves THIS physical socket's clock
# ambiguous (a late answer could resolve any later request). Entries are vetoed at once, no
# further clock request is sent on that socket, and the veto clears only after a clean
# 3-sample seed on a NEW connection. The socket may be closed for the supervisor to replace,
# at most once per CLOCK_FAULT_CLOSE_GAP_S and CLOCK_FAULT_CLOSES_MAX times per process; past
# that the veto is sticky until a restart.
CLOCK_FAULT_CLOSE_GAP_S = 300.0
CLOCK_FAULT_CLOSES_MAX = 3
# Lead 30 Dec (Risk's one retry on a new physical connection): a tainted socket is closed for
# the supervisor to replace, once per taint, at most this many times per process
OPEN_TAINT_CLOSES_MAX = 3
# Risk on d57e38f (Q2): the fresh executions proof's HARD age ceiling through its final use
EXEC_PROOF_MAX_AGE_S = 60.0
_READS_OWN = object()        # Risk S1 on 25c56c4: _detached_gate reads the read's own executions result
# Risk Q3 on d57e38f: the insert-only provenance anchor of a bracket stop's permId (adapter_state)
PERM_PROV_KEY = "perm_prov:"
EXEC_CONFLICT_KEY = "exec_conflict:"     # Risk S2 on 25c56c4: insert-only same-execId revision records
# Risk on d57e38f: the D evidence file's exact fields (canonical JSON, nothing else)
D_EVIDENCE_FIELDS = frozenset({"version", "stop_ref", "account_fp", "con_id", "client_id", "parent_order_id",
                               "parent_perm", "stop_order_id", "stop_perm", "prior_linked_parent_id", "cohort",
                               "freeze_sha256"})


def parse_d_evidence(raw: Any) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Risk on d57e38f: the D evidence file's bytes as (fields, sha256 of the bytes, why
    not). The bytes must be exactly json.dumps(sort_keys=True, separators=(",", ":")) of one
    object with exactly D_EVIDENCE_FIELDS: version 1; ids positive ints (never bool);
    stop_ref, account_fp and freeze_sha256 strings; cohort a non-empty list of objects of
    exactly exec_id (string), commission (finite number) and currency (string), no
    repeated exec_id. Anything else: (None, None, why); nothing is ever inferred."""
    import hashlib as _h

    if not isinstance(raw, (bytes, bytearray)) or not raw:
        return None, None, "the evidence file is empty or unreadable"
    raw = bytes(raw)
    try:
        ev = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 - fixed text
        return None, None, "the evidence file is not valid JSON"
    if not isinstance(ev, dict) or set(ev) != D_EVIDENCE_FIELDS:
        return None, None, "the evidence file's fields are missing or unknown"
    if json.dumps(ev, sort_keys=True, separators=(",", ":")).encode("utf-8") != raw:
        return None, None, "the evidence file is not canonical JSON"
    ints = ("con_id", "client_id", "parent_order_id", "parent_perm", "stop_order_id", "stop_perm",
            "prior_linked_parent_id")
    if ev["version"] != 1 or type(ev["version"]) is not int:
        return None, None, "the evidence file's version is not 1"
    if any(type(ev[k]) is not int or ev[k] <= 0 for k in ints):
        return None, None, "an evidence id is not a positive integer"
    if any(type(ev[k]) is not str or not ev[k] for k in ("stop_ref", "account_fp", "freeze_sha256")):
        return None, None, "an evidence text field is empty or not text"
    co = ev["cohort"]
    if not isinstance(co, list) or not co:
        return None, None, "the evidence cohort is empty or not a list"
    for r in co:
        if (not isinstance(r, dict) or set(r) != {"exec_id", "commission", "currency"}
                or type(r["exec_id"]) is not str or not r["exec_id"] or type(r["currency"]) is not str
                or type(r["commission"]) not in (int, float) or not math.isfinite(float(r["commission"]))):
            return None, None, "an evidence cohort row is malformed"
    if len({r["exec_id"] for r in co}) != len(co):
        return None, None, "the evidence cohort repeats an execution"
    return ev, _h.sha256(raw).hexdigest(), None
OPEN_TAINT_CLOSE_GAP_S = 300.0      # Risk 30 Dec: at least this much actual time between forced closes
# every clock fault state; any of them present = no positive clock evidence (Risk R5)
STAMP_AFTER_CLOSE = "after_close"     # PDT coverage hook H4: what reconcile_session_close wrote
STAMP_PRE_CLOSE = "pre_close"
STAMP_NONE = "none"
# Review K2 (30 Dec 2026): an optional dispatch gate, called by _req after its caller's key
# lock and the pacing wait and immediately before the request is dispatched. None (every
# caller but reconcile_session_close) = no check, behaviour unchanged. It raises
# _DispatchAbandoned to abandon the request unsent. Review M1: owner-bound (the task that set
# it); any other task, a child created during the reconcile included, ignores the inherited copy.
_DISPATCH_GATE: contextvars.ContextVar[tuple[Any, Callable[[str], None]] | None] = contextvars.ContextVar(
    "ibkr_dispatch_gate", default=None)


class _DispatchAbandoned(Exception):
    """Review K2: the optional PDT reconcile gave way at the dispatch point (not a BrokerError,
    so no read helper's own error handling treats it as a broker answer)."""
CLOCK_BLOCKS = ("clock_skew", "clock_ambiguous", "clock_measure", "clock_close_limit")
CLOCK_UNPROVEN_GAP = "gateway clock not proven by this refresh"
CLOCK_GAPS = frozenset({"gateway clock out of bounds", CLOCK_UNPROVEN_GAP})
# The connect-time account stream pushes changed values at most every 3 minutes (IBKR); a
# cash total that still disagrees with a fresh summary after 3 min + 30 s alerts. Equal to
# margin_capacity.ACCOUNT_MAX_AGE. The stream never enables entries.
ACCOUNT_STREAM_LAG_S = 210.0
# Lead (28 Dec, availability): an UNKNOWN bracket check is confirmed by up to this many
# further complete fresh reads, this far apart, before the durable freeze and page
BRACKET_CONFIRM_READS = 2
BRACKET_CONFIRM_S = 1.0
# Lead ruling F3: a permit's summary must be sent at least this long after the last
# execution or commission callback (late corrections and reports land first).
SETTLE_S = 5.0
# Risk ruling 29 Dec 2026: the request-scoped spend proof is usable for 240 s from its SEND.
SPEND_PROOF_MAX_AGE_S = 240.0
SPEND_SHAPES_LOGGED_MAX = 16
# Refusals that clear on their own at the next refresh (no operator alert).
_TRANSIENT_GAPS = ("settling:", "a capital event arrived during the refresh",
                   "ledger scope unknown: gateway settings not attested")   # the marker gate alerts
HOLD_BOOK_KEY = "ibkr_hold_book"
BOOTSTRAP_READ_S = 60.0     # risk: first inventory read to the clear / RUNNING write
# commit C (option (i)): the typed outcome of retire_on_shutdown. HELD_WRITE_FAILED: a
# durable HELD this close needed was not written or not read back; the process exits with
# HELD_WRITE_FAILED_EXIT (stock_agent.__main__) so the unit and the operator see it.
SHUTDOWN_CLEAN = "clean"
SHUTDOWN_HELD = "held"
SHUTDOWN_UNCHANGED = "unchanged"                      # no record of this process to retire
SHUTDOWN_CLEAN_WRITE_FAILED = "clean_write_failed"    # nothing owed; never a success outcome
SHUTDOWN_HELD_WRITE_FAILED = "held_write_failed"
HELD_WRITE_FAILED_EXIT = 75


class _CloseDecided(RuntimeError):
    """Risk K2: an owner-thread interlock write attempted after close decided (refused)."""


# Security C8: the ONLY causes the shutdown page may show (typed, closed, static text)
_CAUSE_TIMEOUT, _CAUSE_WRITE, _CAUSE_NO_EVIDENCE, _CAUSE_HOLD_UNSAVED = "timeout", "write", "no_evidence", "hold_unsaved"
_CAUSE_AW_UNSAVED = "all_writes_unsaved"     # lead C9 (final)
_CAUSE_SELL_UNSAVED = "sell_evidence_unsaved"   # Risk R5d: the W8 sell-evidence latch, not all-writes
_RETIRE_CAUSES = {
    _CAUSE_TIMEOUT: "a write-interlock worker, the close request or the publication gate did not finish in time",
    _CAUSE_WRITE: "its retirement write or the exact read-back did not complete",
    _CAUSE_NO_EVIDENCE: "it could not be confirmed as this process's own record",
    _CAUSE_HOLD_UNSAVED: "a hold this process needed was never saved",
    _CAUSE_AW_UNSAVED: "the all-writes hold could not be confirmed as this process's own saved record",
    _CAUSE_SELL_UNSAVED: "a sell-evidence record was never saved",
}
PROOF_TEXT_MIN = 20          # an operator clear names what was reconciled at IBKR
_TERMINAL_STATUSES = frozenset({"Filled", "Cancelled", "ApiCancelled", "Inactive"})
# M8a: statuses that release a sell reservation (Inactive can be reinstated: not proof)
_PROVEN_TERMINAL = frozenset({"Filled", "Cancelled", "ApiCancelled"})


def _modify_shape(order: Any) -> tuple[Any, ...]:
    """Every order field a Stage 2 price-only modify must leave unchanged (all but the prices)."""
    return tuple(getattr(order, k, None) for k in (
        "orderId", "action", "orderType", "totalQuantity", "tif", "orderRef", "account", "parentId",
        "ocaGroup", "ocaType", "outsideRth", "allOrNone", "transmit", "goodTillDate", "goodAfterTime"))
# T1: a sell whose intent could not be saved is retried: 3 attempts, about 2 s in all
# (2 pauses + 3 x orders_store.BUSY_TIMEOUT_S)
SELL_SAVE_ATTEMPTS = 3
SELL_SAVE_PAUSE_S = 0.7
PERMIT_ATTEMPTS = 2       # account refreshes one entry may ask for
# N1a: a sell proof (terminal -> executions -> positions) restarted when the contract's
# fills/orders or the connection change during its awaits; the send itself is never retried
PROOF_ATTEMPTS = 3
PERMIT_BUDGET_S = 20.0


def _last_code(t: Any) -> int:
    log = list(getattr(t, "log", []) or [])
    return int(getattr(log[-1], "errorCode", 0) or 0) if log else 0


class _NotSaved(BrokerError):
    """The id map / sell reservation write failed: known not sent."""


class _ProofStale(BrokerError):
    """N1a: the contract changed between the sell proof and the socket write: prove again."""


def _strict_list(got: Any, what: str) -> list[Any]:
    """N5: an inventory read is only evidence when it is a positive list (an empty list is
    "none"); None / any other answer is unknown, never empty."""
    if isinstance(got, (list, tuple)):
        return list(got)
    raise BrokerError("timeout", f"IBKR {what} gave no list answer: unknown, not empty", uncertain=True,
                      path=f"ibkr:{what}")



def _page_order(t: Any) -> str:
    """Lead P4 on 3179d2b: how a page names an order: the order's ref if it has one, else its
    symbol, side and kind; a broker permId / orderId stays in the server journal and log."""
    ref = str(getattr(t.order, "orderRef", "") or "").strip()
    if ref:
        return ref
    return (f"an unreferenced {bot_symbol(t.contract)} {getattr(t.order, 'action', '')} "
            f"{getattr(t.order, 'orderType', '')} order (identity in the server journal)")


def _positions_unsound(rows: list[Any]) -> str | None:
    """Risk on 3179d2b (class sweep): a positions snapshot is evidence only when every row
    has a readable conId > 0, an account, and a finite set quantity, and no (account, conId)
    appears twice (contradictory rows are never netted). Else why not."""
    seen: set[tuple[str, int]] = set()
    for p in rows:
        try:
            con = int(getattr(getattr(p, "contract", None), "conId", 0) or 0)
        except Exception:  # noqa: BLE001 - unreadable identity
            con = 0
        acct = str(getattr(p, "account", "") or "")
        if con <= 0:
            return "a position row has no contract identity (conId 0)"
        if not acct:
            return "a position row has no account"
        if _dec(getattr(p, "position", None)) is None:
            return "a position row is not a finite quantity"
        if (acct, con) in seen:
            return "a position row appears twice"
        seen.add((acct, con))
    return None


# Every IB event the bootstrap / probe coherence window counts (risk (1), lead R4).
INVENTORY_EVENTS = ("openOrderEvent", "orderStatusEvent", "execDetailsEvent", "commissionReportEvent",
                    "positionEvent", "updatePortfolioEvent")


def _attached(ev: Any, handler: Any) -> bool:
    """True when ``handler`` (None: any handler) is attached to ``ev`` (eventkit's ``in``,
    or a plain ``handlers`` list)."""
    if handler is None:
        try:
            return len(ev) > 0
        except TypeError:
            return bool(getattr(ev, "handlers", None))
    try:
        return handler in ev
    except TypeError:
        return handler in (getattr(ev, "handlers", None) or [])


class _BracketRows(list):
    """One protection read's merged rows, plus the two inputs they came from: this read's
    fresh all-client open snapshot (``fresh_open``) and the SDK's cached trades (``cached``).
    Risk stop-ship (c) on 4b76a4b: only the fresh snapshot proves a stop is working."""

    def __init__(self, rows: Any, *, fresh_open: list[Any], cached: list[Any],
                 wire: tuple[dict[str, Any], ...] | None = None,
                 status_rx: dict[tuple[int, int], dict[str, Any]] | None = None, execs: Any = None) -> None:
        super().__init__(rows)
        self.fresh_open, self.cached, self.wire, self.status_rx = fresh_open, cached, wire, status_rx
        self.execs = execs          # Risk Q2 on d57e38f: this read's own fresh executions proof (or None)


class _OpenRows(list):
    """One reqAllOpenOrders read: the SDK rows, plus the raw wire copies delivered during
    that request (``wire``; None if the connection changed) and its generation."""

    def __init__(self, rows: Any = (), *, wire: tuple[dict[str, Any], ...] | None, gen: int) -> None:
        super().__init__(rows)
        self.wire, self.gen = wire, gen

# Risk ruling D (30 Dec 2026): the audit states of a finished bracket-freeze clear
FREEZE_AUDIT_DONE = wil.FREEZE_AUDIT_DONE


def _rearm_restore(cur: dict[str, Any]) -> dict[str, Any]:
    """Security on b3ed837 (2): the hold flags a re-armed run's close restores: all_writes,
    and post_probe when the re-arm cleared it (rearmed_from)."""
    old = cur.get("rearmed_from") if isinstance(cur.get("rearmed_from"), dict) else {}
    return {"all_writes": True, **({"post_probe": True} if old.get("post_probe") else {})}


REARM_ADMISSION_TEXT = ("re-armed after an all-writes hold: new entries wait for the first-entry checkpoint "
                        "and the attended release-rearm-admission")


class IbkrClient:
    """BROKER=ibkr. Construct with `ib=None` for a lazy real ib_async.IB."""

    capabilities = IBKR_CAPABILITIES

    def __init__(self, config: Any = None, *, ib: Any = None, settings: IbkrSettings | None = None,
                 order_store: OrderStore | None = None, fill_journal: FillJournal | None = None,
                 account_mapper: Callable[..., Any] | None = None,
                 environ: Any = None, poll_s: float = 0.05,
                 clock: Callable[[], datetime] | None = None, **_ignored: Any):
        if ib is None:
            from stock_agent.ibkr.ib_api import make_ib

            ib = make_ib()
        self.ib = ib
        self.config = config
        self.settings = settings or IbkrSettings.from_config(config, environ)
        self.session = IbkrSession(ib, self.settings)
        self.session.add_resync(self._resync)
        self.orders: OrderStore = order_store if order_store is not None else _default_order_store(config)
        self.fills: Any = fill_journal if fill_journal is not None else _default_fill_journal(config)
        if hasattr(self.fills, "our_client_id"):
            self.fills.our_client_id = self.settings.client_id
        if not getattr(self.orders, "persistent", False):
            self.session.set_write_block("id_map", "order id map is not persistent")
        self._account_mapper = account_mapper
        self._poll_s = poll_s
        self._clock = clock
        self._bracket_confirm_s = BRACKET_CONFIRM_S
        self._bracket_confirming: dict[str, int] = {}     # group ref -> checks confirming it now
        self._admission: Callable[[], str | None] | None = None
        self._entry_pause: Callable[[], str | None] | None = None
        # set by the scheduler after broker_preflight binds the book epoch (None = unbound)
        self.book_epoch_id: str | None = None
        # scheduler wires this to a critical alert: (family, title, body)
        self.on_option_permission_dark: Callable[[str, str, str], None] | None = None
        self._seen: dict[str, int] = {}          # order id -> generation of last server re-read
        # Risk (28 Dec) provenance: (clientId, orderId) -> (generation, whyHeld as received,
        # status, filled) of the last orderStatus callback actually received for that order
        self._status_rx: dict[tuple[Any, int], tuple[int, Any, str, Decimal | None]] = {}
        self._incarnation = os.urandom(8).hex()     # this process: binds a fill record's generation
        self._completed: list[Any] = []
        # False until reqCompletedOrders has answered on this connection (read-only API mode
        # never answers it: error 321); while False a missing order is unknown, not gone.
        self._completed_known = False
        self._completed_retry_at: datetime | None = None
        self._account_lock = asyncio.Lock()
        self._account_rows: list[Any] = []    # rows of the last proven account download
        self.clock_skew_s: float | None = None  # worst signed gateway-minus-local, last check
        self._rows = RequestRows(lambda: self.account)   # per-reqId account rows
        # The connect-time legacy stream (readiness, regime, liveness), from raw callbacks.
        self._clock_last_proof: tuple[int, int, int] | None = None   # rule 4: the latest proof
        self._clock_last_judged: tuple[datetime, float] | None = None   # R14: (wall UTC, mono)
        self.stream = StreamProof(lambda: self.account, lambda: self.session._mono(),
                                  ACCOUNT_STREAM_LAG_S, self.session.account_unproven,
                                  proven_now=self._beat_clock, beat_tz=_beat_zone(self.settings))
        if getattr(ib, "wrapper", None) is not None:
            self.stream.install(ib.wrapper)
            self._rows.install(ib.wrapper)
            self._install_raw_status(ib.wrapper)
            self._install_raw_open(ib.wrapper)
            self._install_raw_exec(ib.wrapper)
        self.session.on_connecting.append(self.stream.reset)
        # risk R1 (a): the post-probe hold fires from the raw loss / generation bump itself
        self.session.on_bump.append(self._on_generation_bump)
        # Stage 2 item 5: every new generation freezes new entries until it reconciles
        self._reconcile_gate = ReconcileGate(lambda: self.orders, now=lambda: self.now(), say=self.session._say)
        self.session.on_bump.append(self._reconcile_gate.on_bump)
        self.session.on_bump.append(lambda: self._publish_gate("bump"))
        self.session.on_idle.append(self._gate_heartbeat)
        self._gate_beat_at: datetime | None = None
        self.session.on_clock_fault = lambda why: self._latch_all_writes(f"IBKR pacing clock fault: {why}")
        # risk (b) on e5d4bce: the proof tripwire at the transport -> SDK-evidence boundary;
        # hold-all-writes: the same seam is the wire fence (every order byte, the queue too)
        self._all_writes_latch: str | None = None
        self._regime_window_t0: float | None = None
        self._regime_proven_at: float | None = None   # last fresh heartbeat; a reconnect keeps it
        self._regime_lapse_paged = False              # one critical page per non-ok regime episode
        self.session.write_vetoes.append(self._live_regime_veto)
        # Risk on c30a336 (R3): the re-armed run's wire hold also covers the desk's writes
        self._rearm_veto_fn = lambda act: self._rearm_wire_veto("write", log=act)
        self.session.write_vetoes.append(self._rearm_veto_fn)
        self.session.on_tick.append(self._live_regime_tick)
        # Risk Q1/Q4 (12-28): the unproven clock starts at connect / stream reset itself (not
        # at a later tick or write) and only a genuine proof ends the episode
        self.session.on_connecting.append(self._live_regime_unproven)
        self.stream.on_stamp = self._live_regime_tick   # judge each stamp at its receipt
        self._wire_send: Any = None
        self._wire_inflight: dict[str, Any] | None = None   # the ONE order call in flight (exact frame)
        self._boundary_hooked = self._hook_evidence_boundary(ib)
        self.stream.on_recover = lambda: self._reconnect_for_proof("AccountReady true after a loss")
        if getattr(ib, "errorEvent", None) is not None:
            ib.errorEvent += self._on_upstream
        self.session.entry_evidence.append(self.stream.reason)
        self.session.incarnation = lambda: self.stream.incarnation
        self.holds = ExecBook(fee_minimum=_fee_minimum())    # executed/cancelled holds (entry_permit)
        self._holds_store: Any = None      # the order store the hold book was loaded from
        self._holds_bad: str | None = None
        self._capital_epoch = 0
        self._con_epoch: dict[int, int] = {}   # N1a: per-conId fills / order changes / corrections
        # W6: any changed raw orderStatus (even of an unseen trade) voids every sell proof in
        # flight; W5: any unsolicited status/fill callback voids a rollback read in flight
        self._raw_epoch = 0
        self._inv_epoch = 0
        self._inactive_cancelled: dict[str, int] = {}   # U3: ref -> generation of its cancel
        # N1: raw server orderStatus callbacks (never the mutable SDK status), kept across
        # reconnects: ("p", permId) / ("o", clientId, orderId) -> latest raw status
        self._raw: dict[tuple, dict[str, Any]] = {}
        # Risk stop-ship (c), second part: immutable raw wire copies. Every openOrder call as
        # delivered (multiplicity kept; a read takes the rows delivered during its own
        # request), and the latest raw orderStatus per (clientId, orderId) with its parentId
        # and whyHeld (the N1 records above keep their own shape and epoch logic).
        self._raw_open_log: list[dict[str, Any]] = []
        self._raw_open_seq = 0
        # Risk on d57e38f (Q2): raw execDetails rows / ends at the wrapper boundary (before the
        # SDK's execId dedup and trade gate) and the count of live same-account executions
        self._raw_exec_log: list[dict[str, Any]] = []
        self._raw_exec_n = 0
        self._exec_seq = 0
        self._exec_proof_lock = asyncio.Lock()
        self._raw_stop: dict[tuple[int, int], dict[str, Any]] = {}
        self._completed_rows: dict[int, dict[str, Any]] = {}   # permId -> completed proof row
        # detached parent (31 Dec 2026): orderRefs whose permId THIS process wrote to the
        # orders DB, and by which path (a perm durable before the process started is absent)
        self._perm_written: dict[str, str] = {}
        self._d_legacy: tuple[dict[str, Any], str] | None = None   # D's parsed evidence (D's process only)
        self._link_mode: dict[str, str] = {}                  # ref -> "linked" / "detached" (last logged)
        # this generation's completed reqExecutions: (generation, executions, the monotonic
        # time it completed at; _cohort_gap turns it into a proven beat clock instant)
        self._gen_execs: dict[str, Any] | None = None      # the resync's fresh executions proof
        self._zero_id_learned: set[str] = set()   # Risk S3 on 25c56c4: stop perms learned with zero durable ids
        self._sink_witness: dict[str, Any] | None = None   # the scheduler's pause witness (data only)
        self._marker_uid = _boot_health_uid()                  # resolved once, never under the flock
        self._paper_marker_uid = _boot_paper_health_uid()      # G5: the paper health user, likewise
        self._probe_stop_trade: Any = None
        self._probe_trade: Any = None
        self._fence_rec: dict[str, Any] | None = None     # the record _fence_why last read (under the mutex)
        self._latch_failed = False                              # W8: a latch write failed: hold all
        self._interlock_hold: str | None = None                 # risk (b): durable write interlock
        self._interlock_armed = False                           # this process wrote "running"
        self._interlock_nonce: str | None = None                # ... with this nonce (own_running)
        self._bootstrap_pending: dict[str, Any] | None = None   # a CLEARED/CLEAN record to re-prove
        self._proof_dispatched = False            # T3: the first bootstrap proof request went out
        self._proof_marked = False                # risk da1 (1): the proof-in-progress record is written
        self._armed_gen: int | None = None        # the connection generation the admission proved
        self._epoch_armed = False                 # armed by a full proof of a never-admitted epoch
        self._arm_gen_bound = False               # pre-probe: every write needs the armed generation
        self._armed_from: str | None = None       # the record state the first arm proved (CLEARED/CLEAN)
        self._proof_rec: dict[str, Any] | None = None   # risk da1 (1): the proof-in-progress record
        self._boundary_blocked = False                  # RULING B: the boundary write failed; no API bytes
        self._admission_handshakes = 0                  # security S1: API handshakes sent in this admission
        self._epoch_nonce = secrets.token_hex(16)        # risk on 3179d2b (6): the proof epoch's process identity
        self._pos_epoch: dict[int, int] = {}             # risk on 3179d2b (3): unsolicited position changes per conId
        self._pos_unknown = 0                            # ... of an unknown / unparseable contract (voids every mark)
        self._pos_captures: list[list[Any]] = []         # position events while a positions request is in flight
        self._portfolio_last: dict[tuple[str, int], Any] = {}
        self._probe_sent = False
        # unit P (Stage 1 monitor-only): after the probe, one protective stop, nothing else
        self._probe_con: int | None = None
        self._probe_ref: str | None = None
        self._probe_stop_secret: str | None = None   # the one lane secret; set once, never reissued
        self._probe_lane_opened = False
        # risk on scenario C: positive same-attempt pre-transport refusal evidence of the
        # probe's one stop (lane entry refused, or the stop sink refused with its durable
        # sink_refused line written); never inferred from a missing journal line
        self._probe_stop_no_handoff: dict[str, Any] | None = None
        # risk on B6 (1): the probe BUY's own pre-transport journal line, exactly as this
        # process wrote it (recorded in memory only after the durable append)
        self._probe_buy_row: dict[str, Any] | None = None
        self._post_probe_verified = False       # risk on B7: this process's post-probe HELD read-back
        self._probe_stop_attempt: str | None = None      # risk on 3721d2e (6): per lane opening
        self._probe_stop_entered = False     # unit P: the one initial stop entered the adapter
        self._probe_stop_grant: Decimal | None = None   # risk (6): the engine's exact stop price
        self._probe_symbol: str | None = None
        self._probe_budget = 0               # call-site: order-affecting calls still admitted
        self._probe_wire_left = 0            # wire: order frames still admitted (BUY + stop)
        self._probe_gen: int | None = None                  # risk R1: the probe went out; any later generation holds
        self._post_probe_hold: str | None = None
        self._latch_durable: bool = False        # the all-writes latch read back durably
        self._latch_retry_left = self.LATCH_RETRY_MAX
        self._latch_retry_until: float | None = None     # session._mono() deadline, set at the latch
        self._latch_basis: dict[str, Any] | None = None  # the exact record the retry may replace
        self._closing = False
        self.shutdown_outcome: str | None = None    # commit C: set once by retire_on_shutdown
        self._own_hold_rec: dict[str, Any] | None = None   # commit C: the exact hold this process wrote + read back
        self._hold_unsaved = False                  # commit C: a hold this process needed was never saved
        self._retry_pinned = False
        self._retry_closed = False               # risk on 3721d2e (1): set under the gate by close; the receipt is final
        self._retry_gate = threading.Lock()      # risk R5: one retry attempt at a time; close joins it
        # risk on B4 (close/join): every DISPATCHED retry worker is registered here under
        # _retry_cv BEFORE it starts; close joins each one, even one not yet at the gate
        self._retry_cv = threading.Condition()
        self._retry_workers: list[threading.Thread] = []
        self._retry_bounds: list[float] = []     # risk R5: earlier original safety / close deadlines
        self._latch_retry_task: asyncio.Task[None] | None = None
        self._probe_epoch: str | None = None     # the epoch the probe BUY was admitted in
        self._probe_grant_ev: dict[str, Any] | None = None   # the evidence bound into the stop grant
        self._probe_grant_rejected: str | None = None
        # lead ruling (4 Dec, B2): None = never proved; True = every strict proof so far passed;
        # False (sticky) = any proof failed. Only labels the post-probe close record.
        self._probe_last_proof: bool | None = None
        self._probe_last_proof_at: tuple[str, int] | None = None   # (wall time, generation) of it
        self._hooks_missing: str | None = None    # lead R4: a relied-on IB event missing / not attached
        self._sig = 0                             # coherence: every order/position/execution/portfolio event
        # LR7: (generation, {(account, conId): (qty, avgCost)}) from the last sound positions
        # request's settle; the keys seen while one is in flight (None: idle); the one
        # positionEvent emission _on_signal does not count (unchanged, first of its key).
        self._pos_known: tuple[int, dict[tuple[str, int], tuple[Any, Any]]] = (-1, {})
        self._pos_flight: set[tuple[str, int]] | None = None
        self._pos_skip: Any = None
        self._last_positions: list[Any] | None = None           # W8e: the latest positions read
        self._positions_cut: tuple[int, float, int, bool] | None = None
        self._open_orders_cut: tuple[int, float, int, bool] | None = None
        self._bracket_sent_on: dict[str, int] = {}   # group ref -> session.transport_seq it was sent on
        self._open_taint: int | None = None     # session.transport_seq of a socket whose reqAllOpenOrders timed out
        self._taint_closes = 0                  # tainted sockets closed by this process (bounded)
        self._open_taint_why = ""
        self._rearm_digest: str | None = None    # the re-armed inventory digest this process re-proved
        self._rearm_token: str | None = None                 # the cause of the taint, kept in every refusal
        self._taint_close_at: float | None = None   # session monotonic time of the last forced close
        self._taint_close_task: asyncio.Task[None] | None = None
        self._proof_note: dict[str, str] = {}                   # W9: why a proof was refused
        self._probe_lane: dict[str, Any] | None = None          # P2: the one in-flight probe send
        self._unsafe_sells: dict[str, str] = {}                 # W9a: sticky invalid terminal records
        self._raw_off = False
        self._completed_at: float | None = None                # monotonic: last positive answer
        self._last_capital_cb: float | None = None   # monotonic: last execution/commission callback
        self._fees_seen: set[tuple[str, str, str]] = set()
        self._refusals_logged: set[str] = set()
        self._settle_sleep = asyncio.sleep
        self._order_state: dict[str, tuple[str, str, str, str]] = {}
        self._clock_lock = asyncio.Lock()                # reqCurrentTime uses one fixed key
        self._completed_lock = asyncio.Lock()            # so does reqCompletedOrders
        # lead 29 Dec (real Gateway): and reqAllOpenOrders ("openOrders") and reqPositions
        # ("positions"): a second request while one is in flight replaces ib_async's single
        # future for the key and the first never resolves. One at a time per connection.
        self._open_lock = asyncio.Lock()
        self._positions_lock = asyncio.Lock()
        self._clock_sent: float | None = None            # monotonic: the last reqCurrentTime sent
        self._clock_tx: tuple[datetime, float] | None = None   # (wall, mono) at the actual send
        self._clock_rx: tuple[datetime, float] | None = None   # (wall, mono) at the actual receive
        self._clock_spacing_s = CLOCK_SPACING_S
        # (sent mono, generation, signed delta s, half round trip s), the rolling clock window
        self._clock_win: list[tuple[float, int, float, float]] = []
        self._clock_fault_seq: int | None = None   # session.transport_seq of the ambiguous socket
        self._clock_closes: list[float] = []       # monotonic times of clock-fault closes
        self._clock_close_exhausted = False
        self._clock_close_task: asyncio.Task[None] | None = None
        self._clock_tx_seq: int | None = None      # transport of the clock request in flight (R7)
        self._clock_epoch = 0                      # +1 on every clock fault: voids earlier proofs
        self._clock_measure_bad = False            # an answered but untrustworthy measurement (R6)
        self._clock_sleep = asyncio.sleep
        self._clock_mono: Callable[[], float] = lambda: self.session._mono()   # the spacing's clock
        self._contracts: dict[str, Any] = {}
        # M1: one per-account lock serialises every order write (send, replace) from the
        # reduction check to the socket write; released before the ack wait.
        self._write_lock = asyncio.Lock()
        self.options: Any = None                  # attached by broker_execution (combos / options data)
        for name, handler in (("execDetailsEvent", self._on_exec), ("commissionReportEvent", self._on_commission),
                              ("openOrderEvent", self._on_order), ("orderStatusEvent", self._on_order),
                              ("orderStatusEvent", self._on_status_rx),
                              ("positionEvent", self._on_position), ("updatePortfolioEvent", self._on_portfolio)):
            ev = getattr(ib, name, None)
            if ev is not None:
                ev += handler
        for name in INVENTORY_EVENTS:
            ev = getattr(ib, name, None)
            try:
                ev += self._on_signal
            except Exception:  # noqa: BLE001 - absent or not attachable: _hook_gaps reports it
                pass
        self._hooks_missing = self._hook_gaps()
        self.session.on_reconciled(self._open_taint_reconciled)     # first: the new socket's own read
        self.session.on_reconciled(self._on_reconciled_admission)

    # ------------------------------------------------------------ lifecycle (INTERFACES §5)

    async def _started(self) -> None:
        """Lazy first connect for callers that never call connect() (CLI tools, the broker
        contract suite). Bounded and never raises; later calls are a cheap check. The first
        connect goes through the checked connect() (orders DB / rollback checks)."""
        if not self.session.started:
            await self.connect()
        elif self.session.connected() and not self.session.ready:
            await self.session.connect()  # also runs a pending resync inline (bounded)

    async def connect(self) -> bool:
        if why := self._storage_unavailable():
            self.session._say("critical", "IBKR orders DB unavailable: client not started",
                              f"{why}. No orders, cancels or exits are sent by the bot (resting stops at IBKR "
                              "stay); fix the file (permissions / disk) and restart.", "orders-db")
            return False
        try:
            rolled = getattr(self.orders, "fence_rollback", lambda: None)()
        except Exception as e:  # noqa: BLE001 - unknown = rolled back
            rolled = f"high-water check failed ({type(e).__name__})"
        if rolled:   # T2(b): fence_state reads stage 1 / no ticket and debits refuse until cleared
            # risk on 3179d2b (8): no DB amounts or counts in a page (the operator reads the files)
            self.session._say("critical", "IBKR orders DB rolled back: forced stage 1",
                              "The orders DB does not match its high-water (restored or rolled back, or the check "
                              "failed). New entries are at stage 1 with no ticket; every write is held, own "
                              "cancels too, for the staffed broker route.", "orders-rollback")
        self._arm_interlock()
        if self._bootstrap_pending is not None and not self._proof_marked and not self._boundary_hooked:
            self._proof_tripwire()             # no SDK boundary hook: conservatively before the connect
        try:
            ok = await self.session.connect()  # a reconciled connection runs the admission inline
        except asyncio.CancelledError:         # risk da1 (1): cancelled after the proof began = HELD
            if self._bootstrap_pending is not None and self._proof_begun:
                self._hold_after_dispatch("the start was cancelled after its proof began")
            raise
        if self._bootstrap_pending is not None:
            await self._admission_transport_failure()
        if ok and self.settings.allow_live is True:
            self._live_regime_veto(True, write_refused=False)  # Risk (12-28): a live non-cash pin latches at once
        return ok

    def _arm_interlock(self) -> None:
        """Risk (b)/(c), lead/risk (d) 4 Dec: before this process gets any order write
        permission, read the durable write interlock. A CLEARED (dress clear) or CLEAN
        record is NEVER armed directly: this process re-proves it in full on its own
        connection (``_admit``) and only then CAS-writes its own RUNNING record. A missing or
        corrupt record becomes an explicit HELD record (old bytes kept); every other state
        holds. Held = no new orders, stops or replaces (own exact cancels go), critical page
        on every boot. Then load the durable entry freezes."""
        path = wil.interlock_path(self.orders)
        if path is None or self._interlock_armed:
            return
        if self._after_close("the client closed: a reconnect is not armed"):     # Risk K2
            return
        if self.__dict__.get("_fault_unsaved") or self._hold_unsaved:
            # Risk / Security T4: never armable again in this process: the hold stays, no
            # admission is set up, no record is provisioned or rewritten (the durable entry
            # freezes are still loaded)
            self._interlock_hold = self._interlock_hold or "a write-interlock hold this process owes was not saved"
            self._load_entry_freezes()
            return
        if self._interlock_hold == "the client is closing":     # a reconnect after a clean close
            self._interlock_hold = None
        self._hooks_missing = self._hooks_missing or self._hook_gaps()   # lead R4: at connect, too
        rec, why = wil.read_record(path)
        # Risk K1: a spent bootstrap clear refuses own cancels too (the page says so)
        self.__dict__["_burned_record"] = bool(isinstance(rec, dict) and rec.get("bootstrap_burned"))
        # security S-B3-1a: the record's error / stored hold text is disk-sourced: page-safe
        # before it reaches the in-process hold, a page or a provisioned record
        why = None if why is None else _page_safe(why, default=_HELD_DEFAULT)
        post_probe = self._durable_post_probe(rec)       # risk on 335cbf1 (1): survives a restart
        held_now = False
        if post_probe is not None:
            held_now = True
            if rec is not None:                  # the original hold reason, kept in the page
                why = None if rec["state"] in (wil.CLEAN, wil.CLEARED, wil.RUNNING) else \
                    _page_safe(wil.read_state(path)[1] or _HELD_DEFAULT, default=_HELD_DEFAULT)
            try:
                if rec is None:                  # risk on 3179d2b (7): a provisioned record carries it too
                    self._owner_provision_held(path, why=f"{why}; {post_probe}"[:300], post_probe=True)
                elif rec["state"] in (wil.CLEAN, wil.CLEARED, wil.RUNNING, wil.REARMED):
                    # a stale RUNNING (a dead process) is held durably too
                    self._owner_cas(path, rec["nonce"], wil.HELD, expect=rec["state"], why=post_probe[:300],
                            prior=rec["state"], post_probe=True)
                elif not rec.get("post_probe"):  # (7): HELD / FAULT / BOOTSTRAP: same state, evidence kept
                    keep = {k: v for k, v in rec.items() if k not in ("v", "state", "at", "nonce", "pid")}
                    self._owner_cas(path, rec["nonce"], rec["state"], expect=rec["state"],
                            **{**keep, "post_probe": True, "post_probe_why": wil.clean_text(post_probe),
                               "prior_nonce": rec["nonce"]})
            except Exception as e:  # noqa: BLE001 - still held in-process
                self._hold_unsaved = True
                post_probe = f"{post_probe}; the HELD record could not be written ({type(e).__name__})"
            rec = None                           # page below (why + the post-probe hold)
        if post_probe is not None:
            self._post_probe_hold = post_probe
        if held_now:
            pass
        elif rec is None:
            try:
                self._owner_provision_held(path, why=str(why))
            except Exception as e:  # noqa: BLE001 - still held in-process
                self._hold_unsaved = True
                why = f"{why}; the HELD record could not be written ({type(e).__name__})"
        elif rec["state"] in (wil.CLEAN, wil.CLEARED) and (rec.get("proof_started") is not None
                                                            or self._hooks_missing):
            # S-B6-3 (a): the disk-sourced variable is filtered and bounded BEFORE the fixed
            # template, so a long value can never push the fixed wording out of the cut
            started = _page_safe(str(rec.get("proof_started")), 40, default="an unreadable time")
            why = (_page_safe(self._hooks_missing, default="the write hooks are missing")
                   if rec.get("proof_started") is None else
                   f"an earlier start proof began at {started} and never finished (hard stop): not retryable")
            try:
                self._owner_cas(path, rec["nonce"], wil.HELD, expect=rec["state"], why=why[:300], prior=rec["state"])
            except Exception as e:  # noqa: BLE001 - still held in-process; a changed record is never overwritten
                self._hold_unsaved = True
                why = f"{why}; the HELD record could not be written ({type(e).__name__})"
            rec = None                              # page below
        elif rec["state"] == wil.REARMED and not self.rearm_consumer:
            # Security on b3ed837 (2): only the bot's own engine start consumes a re-arm; an
            # operator verb (or any other client) sees it as held and never writes it
            why = "a reviewed re-arm waits for the bot's own start; this client never consumes or writes it"
        elif rec["state"] == wil.REARMED and rec.get("rearm_proof_started") is not None:
            # Security on b3ed837 (3): a re-arm re-proof began and never finished (a crash):
            # the token is spent, the all-writes hold is back (wil._cas_fields)
            why = "an earlier re-arm re-proof began and never finished: the token is spent; re-arm again"
            try:
                self._owner_cas(path, rec["nonce"], wil.HELD, expect=wil.REARMED, why=why, prior=wil.REARMED)
            except Exception as e:  # noqa: BLE001 - still held in-process
                self._hold_unsaved = True
                why = f"{why}; the HELD record could not be written ({type(e).__name__})"
            rec = None                              # page below
        elif rec["state"] == wil.REARMED:
            # Risk 30 Dec: a reviewed re-arm; this process re-proves the same inventory first
            self._rearm_pending = rec
            self._rearm_seen = (rec.get("rearm") or {}).get("token_id")
            why = "this process re-proves the reviewed re-arm before any write"
        elif rec["state"] in (wil.CLEAN, wil.CLEARED):
            self._bootstrap_pending = rec
            self._proof_dispatched = False
            self._proof_marked = False
            self._proof_rec = None
            why = "this process re-proves the account and the epoch before any write"
        elif (tk := self._takeover_candidate(rec)) is None:     # Stage 2: a dead owner's RUNNING record
            self._takeover_basis = rec
            why = TAKEOVER_WAIT
        else:
            why = _page_safe(wil.read_state(path)[1] or _HELD_DEFAULT, default=_HELD_DEFAULT)
            if tk != "not stage 2":
                why = f"{why}; no automatic takeover ({tk})"
        if self._post_probe_hold is not None:
            why = self._post_probe_hold if why in (None, self._post_probe_hold) else f"{why}; {self._post_probe_hold}"
        if why is not None:
            self._interlock_hold = why
            if rec is None or rec["state"] not in (wil.CLEAN, wil.CLEARED, wil.REARMED):
                self._page_interlock(why)
        if isinstance(rec, dict) and (rec.get("rearm_origin") or rec["state"] == wil.REARMED):
            self._rearm_entry_block()               # RUNNING after a re-arm is never admission
        self._load_entry_freezes()

    # ---- Stage 2 item 5: restart takeover of a dead owner's RUNNING record (lead ruling C1-C6)
    _takeover_basis: dict[str, Any] | None = None
    _rearm_pending: dict[str, Any] | None = None     # a REARMED record this process re-proves
    _rearm_seen: Any = None                          # its token (close before RUNNING spends it)
    rearm_consumer = False
    """Security on b3ed837 (2): True only on the bot's engine client (broker_factory
    make_broker(..., engine=True), set by the scheduler). Only that client consumes a REARMED
    record; every other client (operator verbs, the rehearsal, tools) treats it as held."""

    def _stage2_on(self) -> bool:
        try:
            return getattr(self, "stage2_enabled", None) is not None and self.stage2_enabled() is True
        except Exception:  # noqa: BLE001 - unreadable = Stage 1 behaviour (held)
            return False

    def _takeovers_today(self) -> int | None:
        try:
            raw = self.orders.get_state(TAKEOVER_COUNT_ROW)
            got = json.loads(raw) if raw else {}
            day = self.now().astimezone(_NY).date().isoformat()
            return int(got.get(day, 0)) if isinstance(got, dict) else None
        except Exception:  # noqa: BLE001 - unreadable = no takeover
            return None

    def _takeover_candidate(self, rec: dict[str, Any] | None) -> str | None:
        """None when ``rec`` may be taken over after a clean reconcile; else why not."""
        if not self._stage2_on():
            return "not stage 2"
        if not isinstance(rec, dict) or rec.get("state") != wil.RUNNING:
            return "the record is not RUNNING"
        if any(rec.get(k) for k in wil.TAKEOVER_BLOCKERS):
            return "the record carries a sticky hold"
        try:
            epoch = self.orders.get_state(wil.EPOCH_KEY)
        except Exception:  # noqa: BLE001
            epoch = None
        if epoch is None or rec.get("epoch_id") != epoch:
            return "the record is not of this orders DB's epoch"
        bind = rec.get("binding")
        if not isinstance(bind, dict) or any(bind.get(k) != v for k, v in self.bootstrap_binding().items()):
            return "the record was bound to another data dir, account, endpoint or build"
        if not wil.owner_dead(rec):
            return "its owner process is not provably dead"
        n = self._takeovers_today()
        limit = int(getattr(self.settings, "stage2_max_takeovers_per_day", TAKEOVER_MAX_PER_DAY) or 0)
        if n is None or n >= limit:
            return "the daily automatic takeover limit is reached or unreadable"
        return None

    def _take_over(self, gen: int, verdict: Verdict) -> bool:
        """Synchronous, right after this generation reconciled clean: CAS the dead owner's
        RUNNING record to this process's (count first, audit row, alert). Failure holds."""
        basis, self._takeover_basis = self._takeover_basis, None
        if basis is None or self._interlock_armed or self.session.connection_generation != gen:
            return False
        path = wil.interlock_path(self.orders)
        why = self._takeover_candidate(basis)
        try:
            if why is not None or path is None:
                raise RuntimeError(why or "no interlock path")
            day = self.now().astimezone(_NY).date().isoformat()
            raw = self.orders.get_state(TAKEOVER_COUNT_ROW)
            got = json.loads(raw) if raw else {}
            got = {day: int(got.get(day, 0)) + 1}
            self.orders.put_state(TAKEOVER_COUNT_ROW, json.dumps(got), at=self.now())   # C4: counted first
            audit = {"generation": gen, "at": self.now().isoformat(), "counts": dict(verdict.counts)}
            new = wil.takeover_running(path, basis, epoch_id=basis.get("epoch_id"), audit=audit)
            self.orders.put_state(f"{TAKEOVER_LOG_PREFIX}{new['nonce']}", json.dumps(
                {**audit, "old_nonce": basis["nonce"], "new_nonce": new["nonce"]}, sort_keys=True), at=self.now())
        except Exception as e:  # noqa: BLE001 - C2: a failed takeover holds
            why = _page_safe(str(why or type(e).__name__), default="the takeover failed")
            self._interlock_hold = f"the automatic takeover after a restart did not complete ({why})"
            self._page_interlock(self._interlock_hold)
            return False
        self._interlock_nonce = new["nonce"]
        self._interlock_armed = True
        self._interlock_hold = None
        self._armed_gen = gen
        self._epoch_armed = self._arm_gen_bound = True
        self.session._say("critical", "IBKR bot restarted: write interlock taken over",
                          "A restarted bot reconciled IBKR orders, executions, positions and protection with its "
                          f"records ({snapshot_counts(verdict)}) and took over the write interlock of the previous "
                          "process. Nothing was re-sent.", "stage2-takeover")
        logger.warning("IBKR write interlock: a dead owner's RUNNING record taken over after a clean reconcile")
        self._publish_gate("takeover")
        return True

    def _load_entry_freezes(self) -> None:
        fpath = wil.freeze_path(self.orders)
        try:
            frozen = wil.read_freezes(fpath) if fpath is not None else {}
        except Exception as e:  # noqa: BLE001 - fail closed
            frozen = {"entry_freeze_unreadable": f"the entry freeze file is unreadable ({type(e).__name__})"}
        try:            # Risk ruling D: a clear interrupted after its audit record holds entries
            audit, awhy = wil.read_freeze_audit(fpath)
            if awhy is not None:
                frozen = {**frozen, "entry_freeze_clear_unfinished": awhy}
            elif any(r.get("state") not in FREEZE_AUDIT_DONE for r in audit):
                frozen = {**frozen, "entry_freeze_clear_unfinished": "a bracket freeze clear did not finish"}
        except Exception as e:  # noqa: BLE001 - fail closed
            frozen = {**frozen, "entry_freeze_clear_unfinished": f"the freeze audit is unreadable ({type(e).__name__})"}
        for key, raw in frozen.items():
            if key == "rearm_admission":            # Security on b3ed837 (1): the durable re-arm hold
                self._rearm_entry_block()
                continue
            # security S-B3-1b: the freeze file may hold ids on disk; status and pages may not
            reason = _page_safe(raw, default="the durable entry freeze is set")
            self.session.block_entries(key, reason, "IBKR new trades paused (durable freeze)",
                                       f"{reason}. Kept across restarts; an operator clears it with "
                                       "clear-entry-freeze --proof after reconciling.")

    def _durable_post_probe(self, rec: dict[str, Any] | None) -> str | None:
        """Risk on 335cbf1 (1): the R1 all-writes hold (own cancels too) from durable state
        alone, so a NEW client after a restart keeps it: the record says ``post_probe``, or
        the orders DB shows the stage 1 probe consumed / used (an unreadable fence counts as
        consumed). None = no probe was ever sent on this DB."""
        fence = self._fence_post_probe()
        if isinstance(rec, dict) and rec.get("post_probe"):
            # B2: the record's hold first; the orders-DB evidence (rollback / probe used) is
            # still read and named too, so a post-probe close never hides it
            out = (f"a durable all-writes hold ({_page_safe(str(rec.get('why') or 'post-probe'), 200, default='post-probe')}): every "
                   "write held, own cancels too, for the staffed broker route")
            return out if fence is None else f"{out}; {fence}"
        return fence

    def _fence_post_probe(self) -> str | None:
        try:
            rolled = self.orders.fence_rollback()     # risk addendum: a restored DB can read probe_used=False
            if rolled:     # risk on 3179d2b (8): no DB amounts or counts in the record or the page
                return ("the orders DB is ambiguous: it does not match its high-water (restored or rolled back); a probe may "
                        "have been sent; every write held, own cancels too, for the staffed broker route")
            st = self.orders.fence_state()
            used = st.get("probe") is not None or bool(st.get("probe_used"))
        except Exception as e:  # noqa: BLE001 - unknown = a probe may have gone out
            return (f"the probe state is unreadable ({exc_name(e)}): every write held, own cancels too, "
                    "for the staffed broker route")
        if not used:
            return None
        return ("the stage 1 probe was sent on this orders DB and the bot restarted: every write held, own "
                "cancels too, for the staffed broker route")

    def _probe_consumed(self) -> bool | None:
        """Lead ruling on B4: has the probe been consumed in this account? In memory (sent, a
        post-probe hold, an all-writes latch) OR durably after a restart (the interlock
        record's ``post_probe`` / a ticket ever bound). None = the durable evidence is
        unreadable or missing (callers then use the local-only text); False = proven not."""
        if self._probe_sent or self._post_probe_hold is not None or self._all_writes_latch is not None:
            return True
        try:
            path = wil.interlock_path(self.orders)
            if path is None:
                return None
            rec, err = wil.read_record(path)
        except Exception:  # noqa: BLE001 - unreadable = unknown
            return None
        if err is not None or not isinstance(rec, dict):
            return None
        return True if (wil.ever_bound(rec) or wil.all_writes_held(rec)) else False

    def _hold_receipt(self, why: str, verified: bool) -> str:
        """Lead ruling on 3721d2e (7): the ONE post-probe receipt: the verified-labelled text
        only on this process's own read-back, else Risk's exact local-only text. Never
        "act at IBKR directly" or a resting-stop assertion."""
        if verified:
            return f"{why}; durable HOLD verified by read-back. {LATCH_RECEIPT_LABEL} {self.POST_PROBE_HANDOFF}"
        return f"{why}. {LATCH_UNVERIFIED_TEXT}"

    def _page_interlock(self, why: str) -> None:
        # security S-B3-1a: the reason is page-safe at every caller (paths, ids, amounts);
        # sanitise first, then the post-probe receipt rule
        why = _page_safe(why, _PAGE_REASON_MAX, default=_HELD_DEFAULT)
        consumed = self._probe_consumed()
        unsaved = bool(self.__dict__.get("_fault_unsaved"))
        if consumed is not False:
            # lead ruling on B4: once the probe was (or may have been) consumed, only the
            # read-back-qualified receipt. Security / Test T4: after an unsaved FAULT the
            # receipt form carries the cancel wording too and is never labelled verified
            self.session._say("critical", "IBKR order writes held: write interlock",
                              self._hold_receipt(f"{why}; own cancels are held too" if unsaved else why,
                                                 consumed is True and not unsaved
                                                 and self.durable_hold_verified() is True),
                              "write-interlock")
            return
        cancels = ("own cancels are held too" if getattr(self, "_post_probe_hold", None) is not None
                   or self.__dict__.get("_burned_record") or unsaved else "own cancels still go")
        self.session._say("critical", "IBKR order writes held: write interlock",
                          f"{why}. No new orders, stops or replaces are sent ({cancels}; resting "
                          "stops at IBKR stay). No tool clears this in this release except the bootstrap of a new "
                          "empty epoch (docs/ibkr_operator_actions.md); act at IBKR directly.", "write-interlock")

    def _hook_evidence_boundary(self, ib: Any) -> bool:
        """Risk RULING B on e5d4bce: THE one place that decides where the start-proof
        tripwire fires: at a successful TCP connect, BEFORE the first API handshake bytes.
        It guards the SDK socket's ``sendMsg`` (ib_async ``Client.conn``; the handshake
        ``API\\0v..`` is its first message on a new socket): with a pending admission, the
        proof-in-progress record is CAS-written synchronously before any byte goes out; if
        that write fails, nothing is sent, the socket is dropped and the start holds. True
        when the seam is verified and hooked; False = the caller writes the tripwire before
        the whole connect (then no failure is retryable)."""
        try:
            conn = getattr(getattr(ib, "client", None), "conn", None)
            send = getattr(conn, "sendMsg", None)
            if not callable(send):
                return False

            def guarded_send(msg: Any, _send: Any = send) -> Any:
                hs = isinstance(msg, (bytes, bytearray)) and bytes(msg[:4]) == b"API\0"
                if hs and not self._boundary_blocked and self._bootstrap_pending is not None \
                        and self._admission_handshakes:
                    # security S1 on 335cbf1: a NEW socket's handshake in the same pending
                    # admission (a supervisor retry): the earlier socket already carried API
                    # bytes and dropped mid-proof. Held; this socket sends nothing.
                    self._boundary_blocked = True
                    self._hold_after_dispatch("a reconnect during the start proof: the earlier connection sent API "
                                              "bytes and dropped mid-proof; this process will not connect")
                if not self._boundary_blocked and self._bootstrap_pending is not None and self._proof_rec is None:
                    self._at_evidence_boundary()
                if hs and not self._boundary_blocked and self._bootstrap_pending is not None:
                    self._admission_handshakes += 1     # before the bytes: a raise still counts
                if self._boundary_blocked:
                    self.session._safe_disconnect()     # no API byte without the durable mark
                    return None
                return self._wire_fence(msg, _send)
            conn.sendMsg = guarded_send
            self._wire_send = guarded_send
            return getattr(conn, "sendMsg", None) is guarded_send
        except Exception:  # noqa: BLE001 - unverifiable seam = tripwire before the connect
            return False

    def _at_evidence_boundary(self) -> bool:
        """Synchronous, at the boundary: a pending admission writes its proof-in-progress
        record; from here any failure, cancel or kill is HELD (never transport-only).
        False when the record could not be written (the caller sends nothing)."""
        self._proof_marked = True
        try:
            self._proof_tripwire()
        except Exception:  # noqa: BLE001 - not written: no bytes, durable HELD, no retry
            logger.exception("IBKR write interlock: proof-in-progress record not written; nothing sent")
            self._boundary_blocked = True           # this process sends no API byte again
            self._hold_after_dispatch("the start proof's in-progress record could not be written at the TCP "
                                      "connect; no API byte was sent and this process will not connect")
            return False
        return True

    def _on_generation_bump(self) -> None:
        """Risk R1 (a): every generation change (1100/1101/1102, socket close, reconnect) runs
        the post-probe check synchronously in the raw event handler: durable HELD + page now."""
        if self._wire_inflight is not None:  # hold-all-writes: no reservation survives a generation
            self._wire_inflight["used"] = True
            self._wire_inflight = None
        if self._probe_sent:
            self._post_probe_lost()

    def _on_signal(self, *_a: Any) -> None:
        skip, self._pos_skip = self._pos_skip, None
        if skip is not None and _a and _a[0] is skip:
            return                              # LR7: an in-flight row equal to the known position
        self._sig += 1

    @staticmethod
    def _pos_row(item: Any) -> tuple[tuple[str, int], tuple[Any, Any] | None]:
        """LR7: ((account, conId), (qty, avgCost)); the value is None when unreadable."""
        k = (str(getattr(item, "account", "") or ""), IbkrClient._pos_con(item))
        v = (_dec(getattr(item, "position", None)), _dec(getattr(item, "avgCost", None)))
        return k, (v if k[0] and k[1] > 0 and None not in v else None)

    def _coh_moved(self, coh: Any) -> bool:
        """LR7 V2-A: every coherence-gated commit: moved, or a positions request in flight."""
        return self._pos_flight is not None or list(self.coherence()) != list(coh)

    # ---- risk on 3179d2b (3): coherent position-change tracking for the proofs' mark
    @staticmethod
    def _pos_con(item: Any) -> int:
        try:
            return int(getattr(getattr(item, "contract", None), "conId", 0) or 0)
        except Exception:  # noqa: BLE001 - unparseable = unknown contract
            return 0

    def _pos_bump(self, item: Any) -> None:
        con = self._pos_con(item)
        if con:
            self._pos_epoch[con] = self._pos_epoch.get(con, 0) + 1
        else:
            self._pos_unknown += 1               # unknown identity: every contract's mark moves

    def _on_position(self, item: Any = None, *_a: Any) -> None:
        """A positionEvent. While positions requests are in flight it is captured and, when
        the request returns, kept only if the returned snapshot has exactly that row (the
        SDK emits positionEvent for the request's own rows); anything else, and every event
        outside a request, is an unsolicited change: the contract's mark moves."""
        if (fl := self._pos_flight) is not None:    # LR7: not counted only if unchanged and first
            k, v = self._pos_row(item)
            gen, known = self._pos_known
            if v is not None and k not in fl and gen == self.session.connection_generation and known.get(k) == v:
                self._pos_skip = item
            fl.add(k)
        if self._pos_captures:
            for cap in self._pos_captures:
                cap.append(item)
            return
        self._pos_bump(item)

    def _on_portfolio(self, item: Any = None, *_a: Any) -> None:
        """An updatePortfolioEvent (periodic, value updates too): the mark moves when the
        position of (account, conId) is new, changed, unreadable or of an unknown contract."""
        con = self._pos_con(item)
        q = _dec(getattr(item, "position", None))
        key = (str(getattr(item, "account", "") or ""), con)
        if not con or q is None or self._portfolio_last.get(key) != q:
            self._pos_bump(item)
        if con and q is not None:
            self._portfolio_last[key] = q
        else:
            self._portfolio_last.pop(key, None)

    @staticmethod
    def _pos_key(item: Any) -> tuple[str, int, Decimal | None, str]:
        c = getattr(item, "contract", None)
        return (str(getattr(item, "account", "") or ""), IbkrClient._pos_con(item),
                _dec(getattr(item, "position", None)), str(getattr(c, "symbol", "") or ""))

    def _settle_capture(self, cap: list[Any], got: list[Any] | None) -> bool:
        rows = None if got is None else [self._pos_key(r) for r in got]
        unmatched = False
        for ev in cap:
            k = self._pos_key(ev)
            if rows is None or k[2] is None or not k[1] or k not in rows:
                self._pos_bump(ev)
                unmatched = True
        return unmatched

    def coherence(self) -> tuple[int, int, int, int]:
        """Risk (1): what must not move between the first proof read and the durable write:
        the connection generation, every order / position / execution / portfolio event,
        and the inventory and raw-status epochs."""
        return (self.session.connection_generation, self._sig, int(getattr(self, "_inv_epoch", 0)),
                int(getattr(self, "_raw_epoch", 0)))

    async def bootstrap_inventory(self) -> dict[str, Any]:
        """The bootstrap proof (one process, one connection): authoritative all-client open
        orders, the pinned account's positions and today's executions straight from the
        Gateway, plus empty durable history, all on one unchanged connection generation
        within BOOTSTRAP_READ_S (monotonic). ``ok`` only when every count is zero AND
        nothing moved (``coherence``) from before the first request to the end. Callers
        re-check ``bootstrap_coherent`` synchronously right before their durable write."""
        import time

        gen0, t0 = self.session.connection_generation, datetime.now(timezone.utc)
        out: dict[str, Any] = {"generation": gen0, "first_read_at": t0.isoformat(),
                               "coherence": list(self.coherence()), "t0_mono": time.monotonic()}
        try:
            if not (self.session.connected() and self.session.ready and gen0 > 0):
                raise BrokerError("guard", "not connected and ready")
            self._proof_dispatched = True          # T3: from here a failure is account evidence
            pos = _strict_list(await self._keyed_positions(),
                               "reqPositions")
            if why := _positions_unsound(pos):   # lead A2 on 3179d2b: the one strict intake, zero rows too
                raise BrokerError("uncertain", f"reqPositions: {why}", path="ibkr:reqPositions")
            mine = [p for p in pos if getattr(p, "account", None) == self.account]
            out["positions"] = sum(1 for p in mine if not (math.isfinite(float(p.position))
                                                          and float(p.position) == 0))
            out["positions_other_accounts"] = len(pos) - len(mine)
            out["open_orders"] = len(_strict_list(await self._keyed(self._open_lock, self.ib.reqAllOpenOrdersAsync,
                                                                    "reqAllOpenOrders"), "reqAllOpenOrders"))
            out["executions"] = len(_strict_list(await self._req(self.ib.reqExecutionsAsync, "reqExecutions"),
                                                 "reqExecutions"))
            # Risk repro 1: an order or position that appears while a later request is in
            # flight is not in the earlier counts and may raise no event; re-read both last.
            again = _strict_list(await self._keyed(self._open_lock, self.ib.reqAllOpenOrdersAsync, "reqAllOpenOrders"),
                                 "reqAllOpenOrders")
            pos2 = _strict_list(await self._keyed_positions(),
                                "reqPositions")
            if why := _positions_unsound(pos2):
                raise BrokerError("uncertain", f"reqPositions: {why}", path="ibkr:reqPositions")
            out["open_orders"] = max(out["open_orders"], len(again))
            out["positions"] = max(out["positions"], sum(
                1 for p in pos2 if getattr(p, "account", None) == self.account
                and not (math.isfinite(float(p.position)) and float(p.position) == 0)))
            out["positions_other_accounts"] = max(out["positions_other_accounts"],
                                                  sum(1 for p in pos2 if getattr(p, "account", None) != self.account))
            st = self.orders.fence_state()
            out["history"] = {"open_intents": len(self.orders.open_intents()),
                              "open_sell_intents": len(self.orders.open_sell_intents()),
                              "quarantined": len(list(self.orders.quarantined())),
                              "pending_latches": int(self.orders.pending_latches()),
                              "probe": st.get("probe") is not None or bool(st.get("probe_used")),
                              "fills": len(self.fills.exec_ids()) if self.fills is not None else 0}
        except Exception as e:  # noqa: BLE001 - unknown = not proven
            self._last_positions = None
            self._positions_cut = None
            self._open_orders_cut = None
            out["error"] = exc_name(e)[:200]
            out["ok"] = False
            return out
        out["generation_after"] = self.session.connection_generation
        out["elapsed_s"] = (datetime.now(timezone.utc) - t0).total_seconds()
        incoherent = self.bootstrap_coherent(out)
        if incoherent:
            out["incoherent"] = incoherent
        out["ok"] = (incoherent is None and out["generation_after"] == gen0
                     and out["positions"] == out["positions_other_accounts"] == out["open_orders"]
                     == out["executions"] == 0 and not any(out["history"].values()))
        return out

    BOOTSTRAP_READ_S = BOOTSTRAP_READ_S

    async def refresh_clear_summary(self) -> None:
        """Risk on 533407f: the bootstrap clear's own, request-scoped account summary, read
        inside the final bounded proof (after bootstrap_inventory, before the CAS). Raises
        BrokerError when the read is not answered (the clear then fails)."""
        await self._account_view()

    def clear_account_reason(self, *, generation: int | None = None, since_mono: float | None = None,
                             max_age_s: float | None = None) -> str | None:
        """Lead A1 on 3179d2b: the bootstrap clear (read_only, so no entry permit) needs this
        connection's last account summary to be coherent: no contradictory duplicate row, every
        required USD tag present for the pinned account (the capture keeps only its rows) as
        exactly one finite number, NetLiquidation strictly positive and TotalCashValue not
        negative. None = coherent; else why, with no amount in it."""
        from stock_agent.ibkr.account_proof import REQUIRED_USD

        import time as _time

        sm = getattr(self, "_clear_summary", None)
        if sm is None or getattr(sm, "generation", None) != self.session.connection_generation:
            return "no account summary on this connection"
        if generation is not None and sm.generation != generation:
            return "the account summary is from another connection than the inventory"
        if not getattr(sm, "ended", False):
            return "the account summary did not complete"
        sent = getattr(self, "_clear_summary_mono", None)
        if since_mono is not None and (sent is None or sent < since_mono):
            return "the account summary was read before the inventory"
        if max_age_s is not None and (sent is None or not 0 <= _time.monotonic() - sent <= max_age_s):
            return "the account summary is older than the evidence window"
        if sm.conflict:
            return "the account summary has contradictory duplicate rows"
        for tag in REQUIRED_USD:
            row = sm.rows.get((tag, "USD"))
            if row is None or getattr(row, "account", None) != self.account:
                return f"the account summary has no {tag} row for the pinned account"
            if _dec(row.value) is None:
                return f"the account summary {tag} is not a finite number"
        if (_dec(sm.rows[("NetLiquidation", "USD")].value) or Decimal(0)) <= 0:
            return "the account summary NetLiquidation is not positive"
        if (_dec(sm.rows[("TotalCashValue", "USD")].value) or Decimal(0)) < 0:
            return "the account summary TotalCashValue is negative"
        return None

    def bootstrap_coherent(self, inv: dict[str, Any]) -> str | None:
        """Synchronous: None while nothing moved since ``inv``'s first read (same generation,
        no order/position/execution/portfolio event, same inventory epochs) and at most
        BOOTSTRAP_READ_S (monotonic) have passed; else why not."""
        import time

        try:
            if self._coh_moved(inv["coherence"]):
                return "the inventory or the connection changed during the proof"
            el = time.monotonic() - float(inv["t0_mono"])
            if not 0 <= el <= min(float(BOOTSTRAP_READ_S), float(self.BOOTSTRAP_READ_S)):
                return f"the proof is {el:.1f}s old (0..{min(BOOTSTRAP_READ_S, self.BOOTSTRAP_READ_S):g}s)"
        except Exception as e:  # noqa: BLE001 - unknown = incoherent
            return f"the proof is unreadable ({type(e).__name__})"
        return None

    def bootstrap_binding(self) -> dict[str, Any]:
        """What a bootstrap clear is bound to and what this process re-checks at boot."""
        s = self.settings
        return {"data_dir": os.path.realpath(str(wil.interlock_path(self.orders).parent)),
                "account_fp": fingerprint(s.account) if s.account else None,
                "endpoint": f"{s.host}:{s.port}/{s.client_id}",
                # Security 218be1e2 s.2(3): a clear made in one mode / regime never validates in another
                "allow_live": s.allow_live if isinstance(s.allow_live, bool) else None,
                "expected_regime": _pin_regime(s.expected_regime),
                **wil.build_ids()}

    def _orders_db_path(self) -> Path:
        p = wil.interlock_path(self.orders)
        assert p is not None
        return p.with_name(p.name[: -len(".write-interlock")])

    def _on_reconciled_admission(self, gen: int) -> Any:
        """A reconciled connection: run a pending admission (first start, or a retry after a
        transport-only failure), or, before the probe, re-prove after a generation change
        (lead/risk (4): the earlier arm is void; the original 45 min still bound it)."""
        if self.__dict__.get("_fault_unsaved"):        # Risk T4: no proof start or re-proof
            self._bootstrap_pending = None
            return None
        if self._rearm_pending is not None:
            return self._rearm_admit()
        if self._bootstrap_pending is not None:
            return self._admit()
        if self._probe_sent and self._probe_gen != gen:
            self._post_probe_lost()
            return None
        if self._interlock_armed and self._arm_gen_bound and self._armed_gen != gen:
            path = wil.interlock_path(self.orders)
            if self._stage2_on() and wil.own_running(path, self._interlock_nonce):
                # Stage 2 item 5: no empty-account re-proof; the reconcile gate (run in this
                # generation's resync) freezes entries until broker evidence agrees
                self._armed_gen = gen
                if (why := self._rearm_conn_gap()) is not None:
                    # Risk on 59d1076 (R8) / 706a020 (R12): a re-armed run is void on any
                    # reconnect, before or after its wire opened (confirmation, release, grant
                    # and every later write refuse; logged, no write)
                    self.session._say("critical", "IBKR re-armed run void (reconnect)", why, "rearm-conn-void")
                return None
            rec = wil.read_record(path)[0] if path is not None else None
            if rec is not None and rec["state"] == wil.RUNNING and rec["nonce"] == self._interlock_nonce:
                self._bootstrap_pending = rec
                self._proof_dispatched = False
                self._proof_marked = False
                self._proof_rec = None
                self._admission_handshakes = 0          # this re-proof runs on the CURRENT socket
                self._interlock_hold = "the connection changed; this process re-proves before any write"
                return self._admit()
            self._release_held()
        return None

    async def _admission_check(self, rec: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
        """Lead/risk 4 Dec (b): the full positive proof of a paused start, on this process's
        own reconciled connection. Returns (why not, proof). The caller re-checks the
        coherence, the epoch and the 45-min provenance synchronously and CAS-writes RUNNING
        with no await in between."""
        s, now = self.session, datetime.now(timezone.utc)
        bind = rec.get("binding")
        if not isinstance(bind, dict):
            return "the bootstrap provenance has no binding", {}
        mine = self.bootstrap_binding()
        if any(bind.get(k) != v or v is None for k, v in mine.items()):
            return "the bootstrap clear was made for another data dir, account, endpoint or build", {}
        if why := wil.provenance_expired(rec, now):
            return why, {}
        if gaps := wil.never_admitted(self._orders_db_path(), rec):
            return "the epoch is not never-admitted: " + "; ".join(gaps[:4]), {}
        # Security 218be1e2 s.2 / Risk item 2: the broker's flag must be exactly the mode's
        # (necessary, never sufficient), then the symmetric tuple and the actual endpoint.
        allow = self.settings.allow_live
        mode_ok = isinstance(allow, bool) and s.is_paper_account is (not allow)
        if not (self.settings.account and s.account == self.settings.account and mode_ok):
            return f"the connected account is not the pinned {'live' if allow is True else 'paper'} account", {}
        if why := _cross_mode_reason(self.settings, s.account, s.is_paper_account) or s.endpoint_reason():
            return why, {}
        if why := self._phase_mode_reason(rec):
            return why, {}
        if not self._proof_marked:
            self._proof_tripwire()
        if self._proof_rec is None:
            return "the proof-in-progress record could not be written", {}
        inv = await self.bootstrap_inventory()
        if not inv.get("ok"):
            return f"this process could not re-prove an empty account ({wil.inventory_text(inv)})", inv
        return None, inv

    @property
    def _proof_begun(self) -> bool:
        """Risk da1 (1)/(3): the admission's proof began (its in-progress record was written
        or a proof request went out): a cancel, close or failure from here is durable HELD."""
        return self._proof_marked or self._proof_dispatched

    def _proof_tripwire(self) -> None:
        """Risk da1 (1): a durable proof-in-progress record (same state, new nonce, CAS on
        the pending record) BEFORE the first broker evidence request of an admission. A
        process that dies or is cancelled from here on leaves it, and the next start holds.
        A failed write raises (the connect then holds: nothing was proven)."""
        rec = self._bootstrap_pending
        assert rec is not None
        self._proof_marked = True                     # from here a failure is never transport-only
        self._proof_rec = self._owner_cas(wil.interlock_path(self.orders), rec["nonce"], rec["state"],
                                  expect=rec["state"], proof_started=datetime.now(timezone.utc).isoformat(),
                                  **({"why": rec["why"]} if "why" in rec else {}))
        if rec["state"] == wil.RUNNING:               # a pre-probe re-proof keeps owning its record
            self._interlock_nonce = self._proof_rec["nonce"]

    def _phase_mode_reason(self, rec: dict[str, Any]) -> str | None:
        """Risk da1 (2), synchronous: the exact Gateway mode for this phase, read now. Bot
        start A (from cleared_bootstrap, or its re-proof) needs the health marker exactly
        read_only on a clean, ready session; start B (from clean) needs every write-mode
        guard (write_mode_reason). Anything else holds."""
        s = self.session
        origin = self._armed_from if rec["state"] == wil.RUNNING else rec["state"]
        if origin == wil.CLEARED:
            m = s.marker()
            if m.kind != "stop":
                return f"bot start A needs the Gateway health marker read_only (it is {m.kind}: {m.reason})"
            if s._gate_reason or s._blocks or not s.ready:
                return f"bot start A: the session is not clean and ready ({s.write_reason or s.status_reason})"
            return None
        if origin in (wil.CLEAN, wil.REARMED):     # Security on b3ed837 (3): a re-armed start too
            why = s.write_mode_reason(risk_reducing=False)
            return f"bot start B needs write mode now ({why})" if why else None
        return f"no admission phase for a {origin} record"

    def _hold_after_dispatch(self, why: str) -> dict[str, Any] | None:
        """Risk da1 (1): a cancelled or closed admission after the proof began: durable HELD
        now, synchronously, by CAS on the proof-in-progress record (never a foreign one).
        Commit C: returns the record the CAS wrote (None = not written)."""
        why = _page_safe(why, default="the admission ended after the proof began")  # security S-B4-3
        if self._after_close(why):                                     # Risk K2
            self._bootstrap_pending = None
            self._interlock_armed = False
            return None
        rec = self._proof_rec or self._bootstrap_pending
        self._bootstrap_pending = None
        self._interlock_armed = False
        self._interlock_hold = why
        wrote = None
        if rec is not None:
            try:
                wrote = self._owner_cas(wil.interlock_path(self.orders), rec["nonce"], wil.HELD, expect=rec["state"],
                                        why=why[:300], prior=rec["state"])
                self._note_own_hold(wil.interlock_path(self.orders), wrote)        # S1 (a)
            except Exception:  # noqa: BLE001 - the proof_started record (or a foreign one) stays: held
                self._hold_unsaved = True
                logger.exception("IBKR write interlock: HELD not saved after an interrupted proof")
        self._page_interlock(why)
        return wrote

    async def _admit(self) -> None:
        """Run the admission for the pending record; RUNNING by CAS on success, durable HELD
        (CAS, expected prior state + nonce) and a critical page on any failure once the
        proof began. Never raises, except that a cancellation propagates (after the hold)."""
        rec = self._bootstrap_pending
        if rec is None:
            return
        if self.__dict__.get("_fault_unsaved"):        # Risk T4: no proof after an unsaved FAULT
            self._bootstrap_pending = None
            return
        path = wil.interlock_path(self.orders)
        why: str | None = None
        inv: dict[str, Any] = {}
        try:
            why, inv = await self._admission_check(rec)
        except asyncio.CancelledError:
            if self._bootstrap_pending is rec and self._proof_begun:
                self._hold_after_dispatch("the start proof was cancelled after it began")
            raise
        except Exception as e:  # noqa: BLE001 - unknown = not proven
            why = f"the admission proof failed ({type(e).__name__})"
        if self._bootstrap_pending is not rec:     # closed or replaced meanwhile
            return
        if self._after_close("the client closed during the start proof"):   # Risk K2: never arms
            self._bootstrap_pending = None
            return
        self._bootstrap_pending = None
        if self.__dict__.get("_fault_unsaved"):        # Risk T4: never re-arms, writes nothing
            return
        cur = self._proof_rec if self._proof_begun and self._proof_rec is not None else rec
        try:
            if why is None and inv:                 # no await from here to the CAS
                why = self.bootstrap_coherent(inv)
                why = why or wil.provenance_expired(rec, datetime.now(timezone.utc))
                if why is None and (gaps := wil.never_admitted(self._orders_db_path(), rec)):
                    why = "the epoch changed during the proof: " + "; ".join(gaps[:4])
                why = why or self._phase_mode_reason(rec)       # risk da1 (2): the mode, now
            elif why is None:
                why = "the admission returned no proof"
            if why is None:
                self._interlock_nonce = self._owner_cas(path, cur["nonce"], wil.RUNNING, expect=cur["state"])["nonce"]
                self._interlock_armed = True
                self._interlock_hold = None
                self._armed_gen = int(inv["generation"])
                if rec["state"] != wil.RUNNING:
                    self._armed_from = rec["state"]
                self._epoch_armed = self._arm_gen_bound = True
                logger.warning("IBKR write interlock: %s re-proved by this process; writes armed", rec["state"])
                self._publish_gate("armed")        # the observer's first row names this writer
                self._publish_gate_after_arm()
                return
            self._interlock_armed = False
            why = _page_safe(why, default="admission re-proved")     # security S-B4-3: page-safe
            wrote = self._owner_cas(path, cur["nonce"], wil.HELD, expect=cur["state"], why=why[:300],
                                    prior=rec["state"])
            self._note_own_hold(path, wrote)                                       # S1 (a)
        except Exception as e:  # noqa: BLE001 - stays held
            self._hold_unsaved = True
            why = f"{why or 'admission re-proved'}; the interlock write failed or changed ({type(e).__name__})"
            self._interlock_armed = False          # never overwrites a changed / foreign record
        self._interlock_hold = _page_safe(str(why), default=_HELD_DEFAULT)
        self._page_interlock(str(why))

    async def _admission_transport_failure(self) -> None:
        """Risk T3 (narrow): the connect left a pending admission. Only a positively
        classified transport-only failure BEFORE any proof request was dispatched (no live
        socket, no account identified, valid settings) leaves the record unchanged (its
        original 45 min still run; a retry repeats the full proof) and pages a warning;
        anything else is durable HELD."""
        rec = self._bootstrap_pending
        if rec is None:
            return
        if self.__dict__.get("_fault_unsaved"):        # Risk T4: no transport retry, no write
            self._bootstrap_pending = None
            return
        if self._after_close("the client closed before its start proof"):   # Risk K2
            self._bootstrap_pending = None
            return
        s = self.session
        reason = _page_safe(str(s.status_reason or ""), default="not reconciled")     # security S-B3-1a: record, status and page
        # risk da1 (3): positive, typed and phase-tagged only: the session's connect phase
        # raised a known refusal / timeout (connect_failure == "transport") before any
        # evidence. Any other exception, or "returned without a live socket", is not.
        transport = (not self._proof_begun and not s.connected() and s.account is None
                     and getattr(s, "connect_failure", None) == "transport"
                     and self.settings.problem() is None
                     and wil.provenance_expired(rec, datetime.now(timezone.utc)) is None)
        if transport:
            self._interlock_hold = f"the first start could not reach IBKR ({reason}); retrying, record unchanged"
            s._say("warning", "IBKR write interlock: start proof not begun",
                   f"{self._interlock_hold}. Writes stay held; the bootstrap clear's original 45-minute "
                   "window is not extended.", "write-interlock-transport")
            return
        self._bootstrap_pending = None
        why = (f"the start proof could not complete ({reason or 'not reconciled'}); not a retryable "
               "transport-only failure")
        cur = self._proof_rec if self._proof_begun and self._proof_rec is not None else rec
        self._interlock_armed = False
        try:
            wrote = self._owner_cas(wil.interlock_path(self.orders), cur["nonce"], wil.HELD, expect=cur["state"],
                                    why=why[:300], prior=rec["state"])
            self._note_own_hold(wil.interlock_path(self.orders), wrote)            # S1 (a), uniformity
        except Exception:  # noqa: BLE001 - stays held in-process; a changed record is never overwritten
            self._hold_unsaved = True              # Risk R6: close never ends unchanged / 0 over this
            logger.exception("IBKR write interlock: HELD not saved (the record changed)")
        self._interlock_hold = why
        self._page_interlock(why)

    def clear_entry_freeze(self, *, by: str, proof: str) -> dict[str, Any]:
        """Security S1A: no free-text clear of a durable entry freeze in this release (Stage 2
        item "entry-freeze clear with broker proof"). Always refuses."""
        raise BrokerError("guard", "clear-entry-freeze is not available in this release: a durable entry freeze "
                          "stays until a reviewed Stage 2 clear with broker proof")

    async def clear_bracket_freeze(self, *, by: str, proof: str, freeze_sha256: str, symbol: str,
                                   qty: Any, stop_price: Any, stop_perm: Any = None,
                                   oca_digest: str | None = None, evidence: Any = None) -> dict[str, Any]:
        """Risk ruling D (30 Dec 2026, revised on 259f76c (3)): the one reviewed clear of the
        durable ``bracket_unprotected`` entry freeze, and of nothing else. Sends nothing.

        All of these, on THIS client's start and ONE physical connection generation:
        - the operator's independent broker readback, given as ``symbol``, ``qty`` and
          ``stop_price``, plus the sha256 of the stored freeze text (compare-and-clear);
          when the stop's OCA echo was never pinned (a restart), also the stop's permId
          ``stop_perm`` and ``oca_digest`` (bracket.oca_digest of the readback's ocaType and
          ocaGroup): the raw echo must equal it, and every check below runs against it as a
          provisional pin (never silently; never written before the commit);
        - the write interlock is a complete durable all-writes HELD record (admission stays
          held: clearing never releases entries), unchanged at the commit;
        - this generation's start reconcile agreed with the store, nothing unknown; no
          open-order timeout on this socket;
        - no quarantine, foreign activity, spend-negative or short-position latch; no open
          entry or sell intent; the rollback witness intact;
        - exactly one open bracket group, for ``symbol``, with the durable received parent
          fill record and journalled executions exactly attributed to that parent (order
          id, client, ref, contract, side, permId) summing to its quantity, with no
          correction (whether or not the parent is still in completed orders);
        - a fresh read on this generation: protection PROTECTED by the fixed check (raw wire
          row, received orderStatus, broker OCA echo bound to its first sighting); the
          whole account's inventory exactly this one position of ``qty`` and this one
          working stop (no other position, working order or working raw row); the raw stop
          price equal to ``stop_price`` and the group's;
        - nothing moved from that read to the commit (generation, order / position /
          execution events, interlock record, unknowns, latches, intents, groups).
        A protection read on a detached parent link (lead / Risk 31 Dec 2026) is admitted
        only with the distinct detached proof (_detached_proof); this verb is its only pin.
        An audit record is written first (state "clearing", with the pin it intends), then
        the one set-once OCA pin with an exact read-back (anything else: the audit record
        says "pin_failed", entries stay held and no later clear proceeds over it), then the
        freeze file is rewritten without the key only if its text still hashes to
        ``freeze_sha256``, then the audit record is marked "cleared". Any refusal before the
        audit record leaves the orders DB untouched (Security 2.2). A crash in between leaves
        the audit record "clearing": the next start holds entries on it
        (_load_entry_freezes). The freeze's
        in-process block is replaced by a held one; nothing here admits an entry.

        Risk on d57e38f: ``evidence`` is the package's evidence FILE's bytes (canonical JSON,
        parse_d_evidence), required for a detached stop with no provenance anchor and for an
        aged-out cohort. Malformed, missing or unknown fields, or any field unequal to the
        durable rows (_evidence_gap) or to ``freeze_sha256``: refused, nothing written. Its
        sha256 and cohort are bound into the audit intent; after the pin the stop's insert-only
        provenance anchor is written ("legacy" with that sha256 and cohort on a detached read,
        "linked" on a linked one) and read back (a conflict: STOP / E_REQUIRED). On a detached
        read the read's fresh executions proof must still be usable at the commit.

        Lead LR2: the D-only evidence slot (_d_legacy) never outlives this call (cleared in a
        finally on every exit). Risk RQ1: rehearse_bracket_freeze runs the very same pre-write
        evaluation (_d_evaluate); only this verb commits (_d_commit, no await)."""
        try:
            d = await self._d_evaluate(by=by, proof=proof, freeze_sha256=freeze_sha256, symbol=symbol, qty=qty,
                                       stop_price=stop_price, stop_perm=stop_perm, oca_digest=oca_digest,
                                       evidence=evidence)
            return self._d_commit(d)
        finally:
            self._d_legacy = None

    async def rehearse_bracket_freeze(self, *, freeze_sha256: str, symbol: str, qty: Any, stop_price: Any,
                                      stop_perm: Any = None, oca_digest: Any = None, evidence: Any = None
                                      ) -> str | None:
        """Risk RQ1 (31 Dec 2026): the reviewed freeze clear's EXACT pre-write evaluation
        (_d_evaluate, shared with clear_bracket_freeze, not a copy) against the field-checked
        evidence and this read's fresh broker proof, the provisional pin and anchor held in
        memory only. Nothing is written: no audit, pin, anchor, freeze change, and no commit
        path at all. None: it would pass (provisional: legacy evidence, re-proved in the real
        clear; consumable by nothing); else the refusal's reason. The evidence slot is
        cleared on return (LR2)."""
        try:
            await self._d_evaluate(by="rehearse", proof="rehearse: nothing written", freeze_sha256=freeze_sha256,
                                   symbol=symbol, qty=qty, stop_price=stop_price, stop_perm=stop_perm,
                                   oca_digest=oca_digest, evidence=evidence)
            return None
        except BrokerError as e:
            t = str(e)
            for pre in ("clear-bracket-freeze refused: ", "clear-bracket-freeze "):
                if pre in t:
                    t = t.split(pre, 1)[1]
                    break
            return t.removesuffix("; nothing changed")
        finally:
            self._d_legacy = None

    def d_evidence_slot(self, evidence: Any) -> str | None:
        """Risk RQ1: rehearse only, before its start: the parsed D evidence evaluates the
        legacy stop provisionally in this process (the caller clears it, LR2). None: set."""
        ev, esha, why = parse_d_evidence(evidence)
        if why is not None:
            return why
        self._d_legacy = (ev, esha)
        return None

    async def _d_evaluate(self, *, by: str, proof: str, freeze_sha256: str, symbol: str, qty: Any,
                          stop_price: Any, stop_perm: Any = None, oca_digest: str | None = None,
                          evidence: Any = None) -> dict[str, Any]:
        """Every check of the reviewed freeze clear before its audit record (clear_bracket_freeze's
        docstring), shared by D and its rehearsal (Risk RQ1). Writes nothing D's own reads do
        not already write (the read's journal); raises the refusal. Returns what the commit
        binds. Its last check runs with no await before the caller's commit."""
        import hashlib as _h

        key = "bracket_unprotected"
        if not str(by or "").strip() or not str(proof or "").strip():
            raise BrokerError("guard", "clear-bracket-freeze needs --by and --proof")
        who, why_txt = wil.operator_safe(by, 80).strip(), wil.operator_safe(proof, 200).strip()
        if not who or not why_txt:
            raise BrokerError("guard", "clear-bracket-freeze needs --by and --proof")
        if not (isinstance(freeze_sha256, str) and len(freeze_sha256) == 64
                and all(ch in "0123456789abcdef" for ch in freeze_sha256)):
            raise BrokerError("guard", "clear-bracket-freeze needs the sha256 of the stored freeze text")
        want_qty, want_stop = _dec(qty), _dec(stop_price)
        if want_qty is None or want_qty <= 0 or want_stop is None or want_stop <= 0:
            raise BrokerError("guard", "clear-bracket-freeze needs the readback quantity and stop price")
        if oca_digest is not None and not (isinstance(oca_digest, str) and oca_digest.startswith("oca:")):
            raise BrokerError("guard", "clear-bracket-freeze: --oca-digest is not an OCA digest")
        try:
            want_perm = None if stop_perm is None else int(stop_perm)
        except (TypeError, ValueError):
            want_perm = 0
        if want_perm is not None and want_perm <= 0:
            raise BrokerError("guard", "clear-bracket-freeze: --stop-perm is not a permId")
        ev = esha = None
        if evidence is not None:
            ev, esha, ewhy = parse_d_evidence(evidence)
            if ewhy is not None:
                raise BrokerError("guard", f"clear-bracket-freeze refused: {ewhy}; nothing changed")
            if ev["freeze_sha256"] != freeze_sha256:
                raise BrokerError("guard", "clear-bracket-freeze refused: the evidence's freeze hash is not the "
                                           "given one; nothing changed")
        fpath, ipath = wil.freeze_path(self.orders), wil.interlock_path(self.orders)
        if fpath is None or ipath is None:
            raise BrokerError("guard", "clear-bracket-freeze needs a persistent orders DB")

        def refuse(why: str) -> BrokerError:
            logger.warning("IBKR clear-bracket-freeze by %s refused: %s", who, why)
            return BrokerError("guard", f"clear-bracket-freeze refused: {why}; nothing changed")

        def digest_now() -> str | None:
            frozen = wil.read_freezes(fpath)
            return None if key not in frozen else _h.sha256(frozen[key].encode("utf-8")).hexdigest()

        def held_record() -> dict[str, Any]:
            rec, _rwhy = wil.read_record(ipath)
            if not (isinstance(rec, dict) and rec.get("state") == wil.HELD and wil.all_writes_held(rec)):
                raise refuse("the write interlock is not a verified durable all-writes HELD record")
            return rec

        store_gap = self._store_gap

        apath = wil.freeze_audit_path(fpath)

        def offline_gates(*, online: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
            # Security S8 on 25c56c4: every offline gate runs BEFORE _started() (no socket, no
            # resync journal write on a refusal) and again after it, unchanged
            irec0 = held_record()
            audit, awhy = wil.read_freeze_audit(fpath)
            if awhy is not None:
                raise refuse(awhy)
            pending = [r for r in audit if r.get("state") not in FREEZE_AUDIT_DONE]
            if any(r.get("state") == "pin_failed" for r in pending):
                raise refuse("an earlier clear's OCA pin did not read back (needs review; never retried)")
            # Risk on d57e38f (F5, ruling 6): a clear that stopped after its audit, or carried an
            # OCA pin and did not finish, is never retried (STOP / E: independent review)
            if any(r.get("state") == "stopped" or "pin" in r for r in pending):
                raise refuse("an earlier clear stopped after its audit record or with an OCA pin (STOP: needs "
                             "review; never retried)")
            # Security S6 on 25c56c4: an unfinished legacy-evidence clear, or any unfinished clear
            # when evidence is given, is never retried either (no retry over "clearing")
            if any("evidence_sha256" in r or "cohort" in r for r in pending) or (ev is not None and pending):
                raise refuse("an earlier evidence clear did not finish (STOP: needs review; never retried)")
            if any(r.get("freeze_sha256") != freeze_sha256 for r in pending):
                raise refuse("an unfinished clear of another freeze text is on record")
            # a retry after a crash mid-clear: the freeze may already be gone (its audit says so)
            if digest_now() not in ((freeze_sha256, None) if pending else (freeze_sha256,)):
                raise refuse("the stored freeze is absent or its text changed")
            if ev is not None:
                # Risk RQ1: the evidence's own fields first, so a mismatch names itself (not the
                # start reconcile's UNKNOWN it also causes); offline: all but the account
                gs = self.orders.bracket_groups()
                if len(gs) == 1 and (r := self._evidence_gap(gs[0], ev, offline=not online)) is not None:
                    raise refuse(r)
            return audit, pending, irec0

        offline_gates(online=False)
        if ev is not None:
            # Risk Q3: in this D process only, the start reconcile evaluates the legacy stop on it
            self._d_legacy = (ev, esha)
        await self._started()
        gen = self.session.require_read("clear_bracket_freeze")
        audit, pending, irec = offline_gates(online=True)
        if (r := store_gap()) is not None:
            raise refuse(r)
        groups = self.orders.bracket_groups()
        if len(groups) != 1 or groups[0]["symbol"] != symbol:
            raise refuse("the open bracket groups are not exactly the one for the readback symbol")
        g = groups[0]
        if not g["oca_seen"] and digest_now() != freeze_sha256:
            # Risk F5 / plan item 11: a FIRST pin needs the real hash-bound freeze, whatever the audit says
            raise refuse("a first OCA pin needs the stored freeze itself (absent or changed)")
        ident0 = self._clear_identity(g)
        if g["qty"] != want_qty or g["stop_price"] != want_stop:
            raise refuse("the readback quantity or stop price differs from the orders DB")
        if want_perm is not None and want_perm != g["stop_perm"]:
            raise refuse("the readback stop permId differs from the orders DB")
        if (f := self._fill_reconciled(g)) is not None:
            raise refuse(f)
        coh = self.coherence()                   # Risk on b3ed837 (2): BEFORE the first read
        read = await self._bracket_read()
        cid = int(self.settings.client_id)
        prov = None
        if not g["oca_seen"]:                    # never pinned (a restart): the operator's readback pins it
            if want_perm is None or oca_digest is None:
                raise refuse("the stop's OCA echo was never pinned: give --stop-perm and --oca-digest from "
                             "the independent readback")
            # Risk 9 (31 Dec): verified on this read now, nothing written; every check runs
            # against it as a provisional pin; the one set-once pin is written at the commit
            if (r := self._first_pin(g, bracket.BracketGroup.from_row(g), read[0], sent_here=False,
                                     expect=oca_digest, persist=False)) is not None:
                raise refuse(r)
            prov = oca_digest
        elif oca_digest is not None and oca_digest != g["oca_seen"]:
            raise refuse("the readback OCA digest differs from the pinned first echo")
        det: dict[str, Any] = {}
        p, pwhy = await self._group_protection(g, read=read, oca=prov, detail=det,
                                               legacy=None if ev is None else (ev, esha))
        linked = det.get("mode") is bracket.LinkMode.LINKED
        if ev is not None and (r := self._evidence_gap(g, ev)) is not None:
            raise refuse(r)
        try:
            anchored = self.orders.get_state(PERM_PROV_KEY + g["ref"] + bracket.STOP_SUFFIX) is not None
        except Exception as e:  # noqa: BLE001
            raise refuse(f"the stop's provenance anchor is unreadable ({type(e).__name__})") from None
        if not linked and not anchored and ev is None:
            raise refuse("a detached stop with no provenance anchor needs the package's --evidence file")
        try:
            stop = bracket.find_leg(read[0], g["stop_id"], cid)
        except bracket.Ambiguous:
            stop = None
        wire = getattr(read[0], "wire", None)
        grp = bracket.BracketGroup.from_row(g)
        rows = [] if stop is None or wire is None else bracket._wire_rows(stop, grp, cid, wire)
        aux = {_dec(r.get("aux")) for r in rows}
        pin = None if stop is None else bracket.pin_oca(stop, grp, cid, str(self.account or ""), wire, gen,
                                                        perm=int(g.get("stop_perm") or 0))
        # lead LR5: "linked" provenance only by _first_pin's own strict rule on this read: the
        # SDK record, every raw row and the received orderStatus carry the durable parent
        # (bracket.link_mode LINKED) and the stop is exactly the group's (_stop_learn_gap)
        strict = False
        if stop is not None and wire is not None:
            try:
                srec = self.orders.lookup(g["ref"] + bracket.STOP_SUFFIX)
                known = int(g.get("stop_perm") or 0)
                strict = (bracket.link_mode(stop, grp, cid, wire, getattr(read[0], "status_rx", None),
                                            parent_perm=int(g.get("parent_perm") or 0)) is bracket.LinkMode.LINKED
                          and srec is not None and known > 0 and srec.perm_id == known and int(g["stop_id"]) > 0
                          and self._stop_learn_gap(stop, srec, {**g, "stop_perm": known}) is None
                          and self._linked_perm_gap(stop, read[0], g, known) is None)
            except Exception:  # noqa: BLE001 - unproved = not strictly linked
                strict = False
        if not strict and not anchored and ev is None:
            raise refuse("the stop's link to its parent is not strictly proved on this read and it has no \
provenance anchor (a legacy stop needs the package's --evidence file)")
        if p != bracket.Protection.PROTECTED:
            raise refuse(f"the fresh bracket check is {p.value} ({_safe_reason(pwhy)})")
        if {c: q for c, q in read[1].items() if q != 0} != {g["con_id"]: want_qty}:
            raise refuse("the account's positions are not exactly the readback position")
        acct = str(self.account or "")
        if any(not (t is stop) and bracket._status(t) not in bracket.TERMINAL
               for t in getattr(read[0], "fresh_open", ()) if self._in_account(t.order)):
            raise refuse("another order is working in the account")
        if wire is None or any(not any(r is x for x in rows) and str(r.get("status") or "") not in bracket.TERMINAL
                               for r in wire if not (ra := str(r.get("account") or "")) or ra == acct):
            raise refuse("the raw open-order rows hold another working order (or none were captured)")
        if aux != {want_stop}:
            raise refuse("the raw stop price differs from the readback")
        if pin is None or not (g["oca_seen"] or prov) or pin != (g["oca_seen"] or prov):
            raise refuse("the stop's OCA echo is not bound to its first sighting on this connection")
        # the commit: no await from here to the audit record; re-check what the awaits could move
        if self._coh_moved(coh) or self.session.connection_generation != gen:
            raise refuse("the connection or the broker inventory changed during the clear")
        if held_record() != irec:
            raise refuse("the write interlock record changed during the clear")
        if (r := store_gap()) is not None:
            raise refuse(r)
        # Security on 259f76c (4): compare the freeze BEFORE the "clearing" record too, so a
        # freeze changed during the read leaves no pending record that blocks both texts
        if digest_now() not in ((freeze_sha256, None) if pending else (freeze_sha256,)):
            raise refuse("the stored freeze changed during the clear")
        if wil.read_freeze_audit(fpath) != (audit, None):
            raise refuse("the freeze audit changed during the clear")
        now_groups = self.orders.bracket_groups()
        if [(x["ref"], x["qty"], x["stop_price"], x["oca_seen"]) for x in now_groups] != [
                (g["ref"], g["qty"], g["stop_price"], g["oca_seen"])]:
            raise refuse("the open bracket groups changed during the clear")
        if self._clear_identity(g) != ident0:
            raise refuse("the durable identity of the bracket changed during the clear")
        if not strict and (r := self._exec_proof_gap(getattr(read[0], "execs", None))) is not None:
            raise refuse(r)                                   # Risk Q2: the 60 s ceiling through the commit
        return {"key": key, "who": who, "why_txt": why_txt, "freeze_sha256": freeze_sha256, "gen": gen, "g": g,
                "fpath": fpath, "apath": apath, "audit": audit, "pending": pending, "prov": prov,
                "oca_digest": oca_digest, "want_perm": want_perm, "ev": ev, "esha": esha, "strict": strict,
                "anchored": anchored, "ident0": ident0, "digest_now": digest_now}

    def _d_commit(self, d: dict[str, Any]) -> dict[str, Any]:
        """The reviewed freeze clear's writes, right after _d_evaluate (no await between, none
        here). Lead LR4: every failure after the audit record surfaces as STOP / E_REQUIRED."""
        key, who, why_txt, freeze_sha256, gen, g = d["key"], d["who"], d["why_txt"], d["freeze_sha256"], d["gen"], d["g"]
        fpath, apath, audit, pending, prov = d["fpath"], d["apath"], d["audit"], d["pending"], d["prov"]
        oca_digest, want_perm, ev, esha = d["oca_digest"], d["want_perm"], d["ev"], d["esha"]
        strict, anchored, ident0, digest_now = d["strict"], d["anchored"], d["ident0"], d["digest_now"]
        rec = {"key": key, "by": who, "proof": why_txt, "freeze_sha256": freeze_sha256, "generation": gen,
               "epoch": self.coverage_epoch(), "ref": g["ref"], "at": datetime.now(timezone.utc).isoformat(),
               "operator_pin": bool(oca_digest is not None and want_perm is not None), "state": "clearing"}
        if prov is not None:
            rec["pin"] = prov                                                        # the pin's intent
        if ev is not None:                       # Risk on d57e38f: the evidence bound to the intent
            rec["evidence_sha256"] = esha
            rec["cohort"] = {e["exec_id"]: [e["commission"], e["currency"]] for e in ev["cohort"]}
        try:                                       # Risk S4 on 25c56c4: the old anchor, before any mutation
            pre = self._clear_identity(g)
        except Exception as e:  # noqa: BLE001
            raise BrokerError("guard", f"clear-bracket-freeze refused: the durable identity is unreadable "
                                       f"({type(e).__name__})") from None
        if pre != ident0:
            raise BrokerError("guard", "clear-bracket-freeze refused: the durable identity or the provenance "
                                       "anchor changed before the clear")
        def stop_e(why: str, state: str = "stopped") -> BrokerError:
            # Risk F5 / ruling 6: after the audit record nothing is "unchanged": STOP / E
            try:
                wil._write(apath, [*audit, {**rec, "state": state, "stopped": why}])
            except Exception as e:  # noqa: BLE001 - the pending "clearing" record blocks too
                logger.warning("IBKR clear-bracket-freeze: the stop record was not written (%s)", type(e).__name__)
            logger.warning("IBKR clear-bracket-freeze by %s STOPPED after its audit record: %s", who, why)
            return BrokerError("guard", f"clear-bracket-freeze STOPPED after its audit record: {why}; E_REQUIRED: "
                                        "the audit and any OCA pin are kept, nothing is retried and re-arm and "
                                        "start stay refused until independent review")
        try:                     # Security S7 on 25c56c4: the audit write itself is inside STOP / E
            wil._write(apath, [*audit, rec])                                         # audit first
        except Exception as e:  # noqa: BLE001 - an OSError, even after the replace (directory fsync)
            raise stop_e(f"the audit record could not be written ({type(e).__name__})") from None
        if prov is not None:
            # the one audited, set-once pin, then an exact read-back: anything else stops here
            # with the "clearing" record pending (entries stay held; no retry clears it)
            try:
                self.orders.bracket_set_oca(g["ref"], prov)
                back = [(x["ref"], x["qty"], x["stop_price"], x["oca_seen"]) for x in self.orders.bracket_groups()]
            except Exception as e:  # noqa: BLE001 - unsaved = refused
                back = [type(e).__name__]
            if back != [(g["ref"], g["qty"], g["stop_price"], prov)]:
                # lead LR4: through stop_e (its own write failing is logged; "clearing" still blocks)
                raise stop_e("the stop's OCA pin did not read back exactly (the audit says pin_failed)",
                             state="pin_failed")
        want_oca = prov if prov is not None else g["oca_seen"]
        try:
            after = self._clear_identity(g)
            back_g = self.orders.bracket_groups()
        except Exception as e:  # noqa: BLE001 - unreadable after the audit = STOP
            raise stop_e(f"the durable identity could not be read back ({type(e).__name__})") from None
        if after != ident0 or [x["oca_seen"] for x in back_g] != [want_oca]:
            raise stop_e("the durable identity or the OCA pin differs from the audited intent")
        want_anchor = ident0[-1]
        if not anchored:
            # Risk Q3: the one insert-only provenance anchor, set under HELD, read back exactly;
            # lead LR5: "linked" only on the strict link rule, else "legacy" on the evidence
            if strict and ev is None:
                want_anchor = self._anchor_json(g, "linked", gen=gen)
                r = self._put_anchor(g, "linked", gen=gen)
            elif ev is not None:
                mode = "linked" if strict else "legacy"
                want_anchor = self._anchor_json(g, mode, gen=gen, evidence_sha256=esha, cohort=rec["cohort"])
                r = self._put_anchor(g, mode, gen=gen, evidence_sha256=esha, cohort=rec["cohort"])
            else:
                r = "no provenance for a detached stop"
            if r is not None:
                raise stop_e(r)
        try:                         # Risk S4 on 25c56c4: the exact expected old/new anchor, before the clear
            final, final_g = self._clear_identity(g), self.orders.bracket_groups()
        except Exception as e:  # noqa: BLE001
            raise stop_e(f"the durable identity could not be read back ({type(e).__name__})") from None
        if final != (*ident0[:-1], want_anchor) or [x["oca_seen"] for x in final_g] != [want_oca]:
            raise stop_e("the durable identity, the provenance anchor or the OCA pin differs from the audited intent")
        try:
            now = digest_now()
        except Exception as e:  # noqa: BLE001 - lead LR4
            raise stop_e(f"the stored freeze could not be read ({type(e).__name__})") from None
        if now not in ((freeze_sha256, None) if pending else (freeze_sha256,)):    # compare ...
            raise stop_e("the stored freeze changed during the clear")
        if now is not None:
            try:
                frozen = wil.read_freezes(fpath)
                frozen.pop(key)
                wil.write_freezes(fpath, frozen)                                     # ... and clear
            except Exception as e:  # noqa: BLE001 - lead LR4
                raise stop_e(f"the stored freeze could not be rewritten ({type(e).__name__})") from None
        rec["state"] = "cleared"
        try:
            wil._write(apath, [*({**r, "state": "resolved"} if r in pending else r for r in audit), rec])
        except Exception as e:  # noqa: BLE001 - lead LR4
            rec["state"] = "clearing"
            raise stop_e(f"the cleared audit record could not be written ({type(e).__name__})") from None
        self.session.entry_blocks.pop(key, None)
        self.session.block_entries("bracket_freeze_cleared", "a reviewed bracket freeze clear; admission stays held",
                                   "IBKR bracket freeze cleared (entries still held)",
                                   "The bracket freeze was cleared on broker proof. New entries stay held "
                                   "until the write interlock's own reviewed clear.")
        logger.warning("IBKR clear-bracket-freeze by %s: cleared (%s)", who, g["symbol"])
        return {"cleared": [key], "symbol": g["symbol"], "generation": gen, "admission": "held"}

    def _clear_identity(self, g: dict[str, Any]) -> tuple[Any, ...]:
        """Risk F5 on d57e38f: the full durable identity D binds from its first check to its
        final compare (the OCA pin itself is compared separately): the group row except
        oca_seen, both legs' orders rows, the parent's journalled executions (id, perm,
        con, shares, price, commission; Risk S4 on 25c56c4: client id, api order id,
        orderRef, side, liquidation, execution time and receipt time), the account
        fingerprint, the client id and, last, the stop's provenance anchor record (raw)."""
        row = next((x for x in self.orders.bracket_groups() if x["ref"] == g["ref"]), None)
        legs = tuple(self.orders.lookup(g["ref"] + sfx) for sfx in ("", bracket.STOP_SUFFIX))
        perm = int((g.get("parent_fill") or {}).get("perm") or 0)
        ex = sorted((str(r["exec_id"]), int(r["perm_id"]), int(r["con_id"]), str(r["shares"]), str(r["price"]),
                     str(r.get("commission")), str(r.get("commission_currency")), str(r.get("client_id")),
                     str(r.get("api_order_id")), str(r.get("order_ref")), str(r.get("side")),
                     str(r.get("liquidation")), str(r.get("exec_time")), str(r.get("received_at")))
                    for r in (self.fills.exec_rows(perm) if perm else []))
        return (None if row is None else tuple(sorted((k, repr(v)) for k, v in row.items() if k != "oca_seen")),
                legs, tuple(ex), fingerprint(str(self.account or "")), int(self.settings.client_id),
                self.orders.get_state(PERM_PROV_KEY + g["ref"] + bracket.STOP_SUFFIX))

    def _store_gap(self) -> str | None:
        """Why the durable store and this connection do not allow an operator clear (None:
        they do): reconciled, untainted, no latch, no unresolved intent, the witness intact."""
        if (r := self.order_state_unknown_reason()) is not None or (r := self.reconcile_freeze_reason()) is not None:
            return f"this connection is not reconciled ({_safe_reason(r)})"
        if (r := self._open_tainted()) is not None:
            return r
        latched = [n for n, f in (("quarantine", getattr(self.orders, "quarantined", None)),
                                  ("foreign activity", getattr(self.orders, "foreign_open", None)),
                                  ("spend negative", getattr(self.orders, "spend_negative_open", None)),
                                  ("short position", getattr(self.orders, "short_position_open", None)))
                   if f is None or f()]
        if latched:
            return "a latch is open or unreadable: " + ", ".join(latched)
        if self.orders.open_intents() or self.orders.open_sell_intents():
            return "an entry or sell intent is unresolved"
        if (w := self._witness_gap()) is not None:
            return f"the rollback witness is not intact ({_safe_reason(w)})"
        return None

    # ---- Risk 30 Dec: clear-all-writes-hold, the reviewed re-arm of an all-writes hold ----------

    async def rearm_inventory(self) -> tuple[dict[str, Any] | None, Any, str | None]:
        """(the canonical whole-account inventory of ONE fresh read, that read, why not).
        Positions, every working order in the account from the raw open-order rows (each
        order's permId, OCA digest, tif, outsideRth, parent permId, wire status and the
        fresh remaining quantity), and the account's executions. A row with no account
        (unscoped) is refused, never skipped (Risk on b3ed837 (2)). Reads only."""
        gen = self.session.connection_generation
        read = await self._bracket_read()
        fills = _strict_list(await self._req(self.ib.reqExecutionsAsync, "reqExecutions"), "reqExecutions")
        trades, pos = read
        wire = getattr(trades, "wire", None)
        if wire is None or self.session.connection_generation != gen:
            return None, read, "the read has no raw open-order rows of one connection"
        acct = str(self.account or "")
        remaining: dict[int, Any] = {}
        for t in getattr(trades, "fresh_open", ()):
            perm = int(getattr(t.order, "permId", 0) or getattr(t.orderStatus, "permId", 0) or 0)
            rem = _dec(getattr(t.orderStatus, "remaining", None))
            if perm and (perm in remaining and remaining[perm] != rem):
                return None, read, "a working order has two different remaining quantities"
            if perm:
                remaining[perm] = rem
        orders: dict[int, dict[str, Any]] = {}
        for r in wire:
            ra = str(r.get("account") or "")
            if not ra:
                return None, read, "an open-order row carries no account (unscoped)"
            if ra != acct or str(r.get("status") or "") in bracket.TERMINAL:
                continue
            perm = int(r.get("perm") or 0)
            rem = remaining.get(perm)
            if perm <= 0 or rem is None or not isinstance(r.get("outside_rth"), bool):
                return None, read, "a working order has no permId, fresh remaining quantity or outsideRth"
            row = {"perm": perm, "con_id": int(r.get("con_id") or 0), "action": str(r.get("action") or ""),
                   "type": str(r.get("type") or ""), "qty": str(r.get("qty")), "aux": str(r.get("aux")),
                   "oca_digest": bracket.oca_digest(r.get("oca_type"), r.get("oca_group")),
                   "tif": str(r.get("tif") or ""), "outside_rth": r["outside_rth"],
                   "parent_perm": int(r.get("parent_perm") or 0), "status": str(r.get("status") or ""),
                   "remaining": str(rem)}
            if perm in orders and orders[perm] != row:
                return None, read, "a working order has two different raw rows"
            orders[perm] = row
        execs = []
        for f in fills:
            e = getattr(f, "execution", None)
            ea = str(getattr(e, "acctNumber", "") or "") if e is not None else ""
            if not ea:
                return None, read, "an execution carries no account (unscoped)"
            if ea != acct:
                continue
            execs.append({"exec_id": str(getattr(e, "execId", "") or ""), "perm": int(getattr(e, "permId", 0) or 0),
                          "con_id": int(getattr(getattr(f, "contract", None), "conId", 0) or 0),
                          "side": str(getattr(e, "side", "") or ""), "shares": str(getattr(e, "shares", ""))})
        inv = {"positions": [{"con_id": int(c), "qty": str(q)} for c, q in pos.items()],
               "orders": list(orders.values()), "executions": execs}
        try:
            return wil.rearm_canonical(inv), read, None
        except ValueError as e:
            return None, read, f"the broker inventory is not canonical ({_safe_reason(str(e))})"

    async def _rearm_gaps(self, inv: dict[str, Any], read: Any, *, provisional: bool = False) -> str | None:
        """Why this account is not re-armable (None: it is): every position is an open
        bracket of exactly its quantity, PROTECTED with its OCA echo pinned and its stop the
        only working order on it (permId and OCA digest as the durable group says), the parent
        fill exactly reconciled; no other working order in the account. Risk 9 (31 Dec 2026):
        the re-arm verb and the start re-proof consume a durable pin only and never pin. With
        ``provisional`` (rehearse only) a stop whose OCA echo was never pinned is evaluated
        against the readback's digest of its one matching row, verified on this read and
        never persisted."""
        groups = list(self.orders.bracket_groups(open_only=True))
        by_con = {}
        for g in groups:
            if g["con_id"] in by_con:
                return "two open bracket groups on one contract"
            by_con[g["con_id"]] = g
        stops = {}
        for p in inv["positions"]:
            g = by_con.get(p["con_id"])
            if g is None or Decimal(p["qty"]) != g["qty"]:
                return "a position is not an open bracket of exactly its quantity"
            oca = None
            if not provisional and not g.get("oca_seen"):
                return ("a bracket's stop OCA echo is not durably pinned: clear-bracket-freeze with the "
                        "independent readback (--stop-perm, --oca-digest) pins it first")
            if provisional and not g.get("oca_seen"):
                known = int(g.get("stop_perm") or 0)
                rows = [o for o in inv["orders"] if o["con_id"] == g["con_id"] and o["action"] == "SELL"
                        and Decimal(o["qty"]) == g["qty"] and Decimal(o["aux"]) == Decimal(str(g["stop_price"]))
                        and known > 0 and known == o["perm"]]
                if len(rows) != 1:
                    return "an unpinned stop has no single matching row in the readback"
                if (r := self._first_pin(g, bracket.BracketGroup.from_row(g), read[0], sent_here=False,
                                         expect=rows[0]["oca_digest"], persist=False)) is not None:
                    return r
                oca = rows[0]["oca_digest"]
            state, why = await self._group_protection(g, read=read, oca=oca)
            g = next((x for x in self.orders.bracket_groups(open_only=True) if x["ref"] == g["ref"]), g)
            if oca is not None and not g.get("oca_seen"):
                g = {**g, "oca_seen": oca}                         # provisional: in memory only
            if state != bracket.Protection.PROTECTED or not g.get("oca_seen") or not g.get("stop_perm"):
                return f"a bracket is not PROTECTED with a pinned stop ({_safe_reason(why)})"
            if (r := self._fill_reconciled(g)) is not None:
                return r
            stops[int(g["stop_perm"])] = g
        for o in inv["orders"]:
            g = stops.get(o["perm"])
            if g is None or o["con_id"] != g["con_id"] or o["action"] != "SELL" or o["oca_digest"] != g["oca_seen"] \
                    or Decimal(o["qty"]) != g["qty"] or Decimal(o["aux"]) != Decimal(str(g["stop_price"])):
                return "a working order in the account is not the pinned stop of an open bracket"
            # Risk on b3ed837 (3): the exact protective fields: an STP GTC, regular hours only,
            # linked to this group's parent (or unlinked once the parent filled), working, whole
            par = int((g.get("parent_fill") or {}).get("perm") or g.get("parent_perm") or 0)
            if o["type"] != "STP" or o["tif"] != "GTC" or o["outside_rth"] is not False \
                    or o["parent_perm"] not in (0, par) or o["status"] not in ("PreSubmitted", "Submitted") \
                    or Decimal(o["remaining"]) != g["qty"]:
                return "a protective stop is not an STP GTC, regular hours, linked, working and whole"
        if len(stops) != len({o["perm"] for o in inv["orders"]}):
            return "a protected position's stop is missing from the working orders"
        if (r := self._rearm_exec_gap(inv, stops)) is not None:
            return r
        if len(by_con) != len(inv["positions"]):
            return "an open bracket group has no position (resolve it first)"
        return None

    def _rearm_exec_gap(self, inv: dict[str, Any], stops: dict[int, dict[str, Any]]) -> str | None:
        """Risk on b3ed837 (2): every fresh execution in the account is exactly one
        journalled parent execution of an open protected bracket (execId, permId, conId, BOT,
        shares); no correction; a parent's journalled executions are all fresh or all aged
        out (never part of them). Not only the parent sums."""
        rows_of = getattr(self.fills, "exec_rows", None)
        journal: dict[str, tuple[int, int, Decimal]] = {}
        of_perm: dict[int, set[str]] = {}
        try:
            for g in stops.values():
                perm = int((g.get("parent_fill") or {}).get("perm") or 0)
                for r in (list(rows_of(perm)) if rows_of is not None and perm else []):
                    journal[str(r["exec_id"])] = (perm, int(r["con_id"]), Decimal(str(r["shares"])))
                    of_perm.setdefault(perm, set()).add(str(r["exec_id"]))
        except Exception as e:  # noqa: BLE001 - unreadable = unproven
            return f"the execution journal is not readable ({type(e).__name__})"
        return self._fresh_exec_gap(inv["executions"], journal, of_perm)

    @staticmethod
    def _fresh_exec_gap(fresh: list[dict[str, Any]], journal: dict[str, tuple[int, int, Decimal]],
                        of_perm: dict[int, set[str]]) -> str | None:
        """The one comparison of fresh executions against the journal (re-arm and the
        detached cohort, Risk R1 on d57e38f): no correction or repeated execId among the
        fresh rows; each is exactly its journalled row (permId, conId, shares) and a BOT;
        a parent's journalled executions are all fresh or none (never part)."""
        from stock_agent.ibkr.fills import correction_key

        if len({correction_key(e["exec_id"]) for e in fresh}) != len(fresh):
            return "a fresh execution carries a correction"
        seen: dict[int, set[str]] = {}
        for e in fresh:
            j = journal.get(e["exec_id"])
            if j is None or j != (e["perm"], e["con_id"], Decimal(e["shares"])) or e["side"] != "BOT":
                return "a fresh execution in the account is not a journalled parent fill of an open bracket"
            seen.setdefault(e["perm"], set()).add(e["exec_id"])
        if any(ids != of_perm.get(perm, set()) for perm, ids in seen.items()):
            return "only part of a parent's journalled executions is fresh"
        return None

    def _rearm_binding(self) -> dict[str, Any]:
        return {**self.bootstrap_binding(), "epoch_id": self.orders.get_state(wil.EPOCH_KEY)}

    @staticmethod
    def rearm_binding_gap(bind: dict[str, Any], rec: Any) -> str | None:
        """Why a re-arm binding is not usable for this HELD record (None: it is). The data dir,
        account, endpoint, build hashes and epoch must be known; the mode and regime are bound
        as they are (equality at the re-proof)."""
        need = ("data_dir", "account_fp", "endpoint", "producer_sha256", "client_sha256", "interlock_sha256",
                "epoch_id")
        if any(bind.get(k) is None for k in need):
            return "the build, account, endpoint or epoch is unknown"
        if not isinstance(rec, dict) or bind["epoch_id"] != rec.get("epoch_id"):
            return "the epoch is not the held record's"
        # Security on b3ed837 (3): the record's own binding, the mode and the regime too (the
        # build hashes are the re-arm's own: bound in the token, equal at the re-proof)
        old = rec.get("binding")
        if not isinstance(old, dict):
            return "the held record has no binding"
        for k in ("data_dir", "account_fp", "endpoint", "allow_live", "expected_regime"):
            if bind.get(k) is None or old.get(k) != bind[k]:
                return "the held record was bound to another data dir, account, endpoint, mode or regime"
        return None

    def _rearm_parity(self, rec: dict[str, Any], *, phase: bool) -> str | None:
        """Security on b3ed837 (3): every check a normal start's _admission_check makes that
        is not the empty-account proof: the write hooks, the record's binding (mode and
        regime included), the pinned account in its exact paper / live mode, the cross-mode
        and endpoint checks and (``phase``: the start) write mode now. None = all pass."""
        if self._hooks_missing:
            return _page_safe(self._hooks_missing, default="the write hooks are missing")
        if (r := self.rearm_binding_gap(self._rearm_binding(), rec)) is not None:
            return r
        s = self.session
        allow = self.settings.allow_live
        mode_ok = isinstance(allow, bool) and s.is_paper_account is (not allow)
        if not (self.settings.account and s.account == self.settings.account and mode_ok):
            return f"the connected account is not the pinned {'live' if allow is True else 'paper'} account"
        if why := _cross_mode_reason(self.settings, s.account, s.is_paper_account) or s.endpoint_reason():
            return why
        return self._phase_mode_reason(rec) if phase else None

    async def clear_all_writes_hold(self, *, by: str, proof: str, interlock_sha256: str,
                                    readback: dict[str, Any]) -> dict[str, Any]:
        """Risk 30 Dec: the reviewed re-arm of an all-writes HELD record, with the engine
        stopped (the operator verb holds agent.lock). The operator's independent whole-account
        readback (positions, working orders with stop permId and OCA digest, executions) must
        equal this connection's own fresh read exactly; every open position must be a pinned,
        PROTECTED bracket; nothing unreconciled. Audit first, then ONE compare-and-clear of
        the exact HELD record (its sha256 and nonce) to REARMED with a single-use token bound
        to the old nonce, build, account, endpoint, epoch and the inventory digest (45 min).
        The next start re-proves the same digest before RUNNING; RUNNING is not admission.
        Entry freezes, pauses and the reservation are untouched. Reads only at IBKR."""
        import hashlib as _h
        import secrets as _s

        who, why_txt = wil.operator_safe(by, 80).strip(), wil.operator_safe(proof, 200).strip()
        if not who or not why_txt:
            raise BrokerError("guard", "clear-all-writes-hold needs --by and --proof")
        await self._started()
        gen = self.session.require_read("clear_all_writes_hold")
        ipath = wil.interlock_path(self.orders)
        if ipath is None:
            raise BrokerError("guard", "clear-all-writes-hold needs a persistent orders DB")

        def refuse(why: str) -> BrokerError:
            logger.warning("IBKR clear-all-writes-hold by %s refused: %s", who, why)
            return BrokerError("guard", f"clear-all-writes-hold refused: {why}; nothing changed")

        try:
            want = wil.rearm_digest(readback)
        except ValueError as e:
            raise refuse(f"the readback is malformed ({_safe_reason(str(e))})") from None
        rec, rwhy = wil.read_record(ipath)
        if not (isinstance(rec, dict) and rec.get("state") == wil.HELD and wil.all_writes_held(rec)):
            raise refuse("the write interlock is not a readable all-writes HELD record")
        if wil.file_sha256(ipath) != str(interlock_sha256).strip().lower():
            raise refuse("the write interlock is not the record the operator reviewed (sha256)")
        if blocked := wil.rearm_blockers(rec):        # Security on b3ed837 (2): never dropped
            raise refuse(f"the held record carries a hold this verb never clears ({', '.join(blocked)})")
        if self._fence_post_probe() is not None:     # the DB-level probe hold is never cleared here
            raise refuse("the orders DB shows the stage 1 probe used, rolled back or unreadable (post-probe hold)")
        bind = self._rearm_binding()
        if (r := self._rearm_parity(rec, phase=False)) is not None:        # Security on b3ed837 (3)
            raise refuse(_safe_reason(r))
        audit, awhy = wil.read_rearm_audit(ipath)
        if awhy is not None:
            raise refuse(awhy)
        if any(r.get("state") not in wil.REARM_AUDIT_DONE for r in audit):
            raise refuse("an earlier re-arm did not finish (its audit is open): writes stay held")
        if (r := self._store_gap()) is not None:
            raise refuse(r)
        fsha, fwhy = wil.freeze_state(wil.freeze_path(self.orders))      # Risk on b3ed837 (3): at issue
        if fwhy is not None or fsha is None:
            raise refuse(fwhy or "the entry freezes are unknown")
        coh = self.coherence()
        inv, read, iwhy = await self.rearm_inventory()
        if iwhy is not None or inv is None:
            raise refuse(iwhy or "no inventory")
        got = wil.rearm_digest(inv)
        if got != want:                          # before any pin: the pin uses the agreed digest only
            raise refuse("the broker inventory differs from the operator's readback")
        if (r := await self._rearm_gaps(inv, read)) is not None:
            raise refuse(r)
        # no await from here: everything the reads could move is re-checked
        if self._coh_moved(coh) or self.session.connection_generation != gen:
            raise refuse("the connection or the broker inventory changed during the re-arm")
        if (r := self._store_gap()) is not None:
            raise refuse(r)
        if wil.read_record(ipath)[0] != rec or wil.file_sha256(ipath) != str(interlock_sha256).strip().lower():
            raise refuse("the write interlock changed during the re-arm")
        if wil.read_rearm_audit(ipath) != (audit, None):
            raise refuse("the re-arm audit changed during the re-arm")
        if wil.freeze_state(wil.freeze_path(self.orders)) != (fsha, None):
            raise refuse("the entry freezes or their audit changed during the re-arm")
        now = datetime.now(timezone.utc)
        token = {"token_id": _s.token_hex(8), "from_nonce": rec["nonce"], "binding": bind, "digest": got,
                 "issued_at": now.isoformat(), "expires_at": (now + timedelta(seconds=wil.REARM_TTL_S)).isoformat(),
                 "by": who, "proof": why_txt}
        cleared = sorted(k for k in wil.REARM_CLEARS if k in rec)
        entry = {"token_id": token["token_id"], "from_nonce": rec["nonce"], "digest": got, "by": who,
                 "proof": why_txt, "at": now.isoformat(), "state": "rearming", "clears": cleared,
                 "keeps": "entry freezes, pauses, the reservation; adds the durable rearm_admission freeze"}
        apath = wil.rearm_audit_path(ipath)
        wil._write(apath, [*audit, entry])                                        # audit first
        # Security on b3ed837 (1): the admission hold is durable BEFORE the CAS: the entry-
        # freeze file carries "rearm_admission" (a crash, reboot or restart keeps it); only
        # the attended release removes it. The token binds the freezes as they are now.
        fpath = wil.freeze_path(self.orders)
        before: dict[str, str] | None = None
        try:
            assert fpath is not None
            before = wil.read_freezes(fpath)
            if "rearm_admission" not in before:
                wil.write_freezes(fpath, {**before, "rearm_admission": REARM_ADMISSION_TEXT})
            fsha2, fwhy2 = wil.freeze_state(fpath)
            if fwhy2 is not None or fsha2 is None:
                raise RuntimeError(fwhy2 or "the entry freezes are unknown")
            token["freezes_sha256"] = fsha2
            out = wil.issue_rearm(ipath, basis=rec, basis_sha256=str(interlock_sha256).strip().lower(), token=token)
        except Exception as e:  # noqa: BLE001 - refused, audited; writes stay held
            self._rearm_refused(apath, audit, entry, fpath, before, type(e).__name__)
            logger.warning("IBKR clear-all-writes-hold by %s: the CAS failed (%s); held", who, type(e).__name__)
            raise refuse(f"the interlock compare-and-clear failed ({type(e).__name__}); the audit says refused "
                         "and writes stay held") from None
        entry["state"] = "rearmed"
        wil._write(apath, [*audit, entry])
        logger.warning("IBKR clear-all-writes-hold by %s: re-armed; the next start re-proves before any write", who)
        return {"state": out["state"], "expires_at": token["expires_at"], "digest": got,
                "interlock_sha256": _h.sha256(json.dumps(out, sort_keys=True).encode("utf-8")).hexdigest(),
                "admission": "held"}

    @staticmethod
    def _rearm_refused(apath: Path, audit: list[dict[str, Any]], entry: dict[str, Any], fpath: Path | None,
                       before: dict[str, str] | None, cause: str) -> None:
        """Security on b3ed837 (5): a failed compare-and-clear never leaves the audit open:
        it says "refused". The admission freeze this attempt added is taken back only when
        it was absent before and the file is exactly what this attempt wrote."""
        try:
            if fpath is not None and before is not None and "rearm_admission" not in before:
                if wil.read_freezes(fpath) == {**before, "rearm_admission": REARM_ADMISSION_TEXT}:
                    wil.write_freezes(fpath, before)
        except Exception:  # noqa: BLE001 - the freeze stays (entries held); logged
            logger.exception("IBKR clear-all-writes-hold: the admission freeze could not be taken back")
        try:
            wil._write(apath, [*audit, {**entry, "state": "refused", "cause": cause}])
        except Exception:  # noqa: BLE001 - an open audit holds the next re-arm (fail closed)
            logger.exception("IBKR clear-all-writes-hold: the refused audit could not be written")

    async def _rearm_admit(self) -> None:
        """The start's re-proof of a REARMED record (Risk 30 Dec): on this process's own
        reconciled connection, the same canonical inventory digest, binding and epoch, the
        token unexpired and unspent, every bracket PROTECTED and pinned. RUNNING by CAS (the
        token spent), with new entries still blocked (RUNNING is not admission); anything
        else HELD (all writes) and paged. Reads only at IBKR; never raises (a cancel does)."""
        rec = self._rearm_pending
        if rec is None:
            return
        path = wil.interlock_path(self.orders)
        why: str | None = None
        tok = rec.get("rearm") if isinstance(rec.get("rearm"), dict) else {}
        try:
            coh, gen = self.coherence(), self.session.connection_generation
            exp = wil._parse_at(tok.get("expires_at"))
            if exp is None or datetime.now(timezone.utc) >= exp:
                why = "the re-arm token expired (45 min, not renewable)"
            elif tok.get("binding") != self._rearm_binding():
                why = "the re-arm was made for another build, account, endpoint or epoch"
            elif tok.get("token_id") in (rec.get("rearm_spent") or []):
                why = "the re-arm token is already spent"
            elif (r := self._store_gap()) is not None:
                why = r
            elif (r := self._rearm_parity(rec, phase=True)) is not None:     # Security on b3ed837 (3)
                why = r
            elif self.__dict__.get("_fault_unsaved") or self._hold_unsaved or self._post_probe_hold is not None:
                why = self._post_probe_hold or "a hold this process owes was not saved"
            else:
                # Security on b3ed837 (3): the durable re-proof mark before the first read
                marked = self._owner_cas(path, rec["nonce"], wil.REARMED, expect=wil.REARMED,
                                         rearm_proof_started=datetime.now(timezone.utc).isoformat())
                self._rearm_pending = rec = marked
                inv, read, why = await self.rearm_inventory()
                if why is None and inv is not None:
                    why = await self._rearm_gaps(inv, read)
                    if why is None and wil.rearm_digest(inv) != tok.get("digest"):
                        why = "the broker inventory changed since the re-arm"
                if why is None and (self._coh_moved(coh) or self.session.connection_generation != gen):
                    why = "the connection or the broker inventory changed during the re-proof"
                if why is None:
                    why = self._store_gap()
                if why is None:
                    a, awhy = wil.read_rearm_audit(path)
                    if awhy is not None or any(r.get("state") not in wil.REARM_AUDIT_DONE for r in a):
                        why = awhy or "the re-arm audit is open"
                if why is None:                  # Risk on b3ed837 (3): the freezes, at consumption
                    fs = wil.freeze_state(wil.freeze_path(self.orders))
                    if fs[1] is not None or fs[0] != tok.get("freezes_sha256"):
                        why = fs[1] or "the entry freezes changed since the re-arm"
                if why is None and "rearm_admission" not in wil.read_freezes(wil.freeze_path(self.orders)):
                    why = "the durable rearm_admission freeze is missing"      # Security on b3ed837 (1)
                if why is None:                  # the same checks as a normal start, now
                    why = self._rearm_parity(rec, phase=True)
                if why is None and datetime.now(timezone.utc) >= exp:
                    # Risk on c30a336 (R6): the window bounds the re-proof's completion from
                    # issue (checked again inside the RUNNING CAS), not the process start
                    why = "the re-arm token expired before the re-proof completed (45 min from issue)"
        except asyncio.CancelledError:
            self._rearm_pending = None
            self._rearm_fail(path, rec, "the re-arm re-proof was cancelled")
            raise
        except Exception as e:  # noqa: BLE001 - unproven = held
            why = f"the re-arm re-proof failed ({type(e).__name__})"
        if self._rearm_pending is not rec or self._after_close("the client closed during the re-arm re-proof"):
            self._rearm_pending = None
            return
        self._rearm_pending = None
        if why is not None:
            self._rearm_fail(path, rec, why)
            return
        try:
            cur = self._owner_cas(path, rec["nonce"], wil.RUNNING, expect=wil.REARMED, rearm_proof=tok["token_id"],
                                  rearm_origin=tok["token_id"])
        except Exception as e:  # noqa: BLE001 - changed / expired in the CAS / unwritable: held
            # R6: an expiry inside the CAS is a failed re-proof (HELD, token spent); a lost CAS
            # leaves the HELD write to fail as well, which is the unsaved hold
            self._rearm_fail(path, rec, f"the re-arm RUNNING record could not be written ({type(e).__name__})")
            return
        self._interlock_nonce = cur["nonce"]
        self._interlock_armed = True
        self._interlock_hold = None
        self._armed_gen = self.session.connection_generation
        self._armed_from = wil.REARMED
        self._epoch_armed = self._arm_gen_bound = True
        self._rearm_digest, self._rearm_token = tok.get("digest"), tok["token_id"]   # what the release re-proves
        self._rearm_issued_at = tok.get("issued_at")       # R2 (d): the original reservation predates it
        # Risk on 59d1076 (R8): the re-proof's own connection, bound once and never rewritten
        # (a reconciled reconnect rewrites _armed_gen, never this)
        self._rearm_conn0 = (self.session.connection_generation, self.session.transport_seq)
        self._rearm_refusals = 0           # R12 hook: refused write attempts of this re-armed run
        self._rearm_entry_block()
        logger.warning("IBKR write interlock: the reviewed re-arm re-proved by this process; writes armed, "
                       "new entries held")
        self._publish_gate("armed")
        self._publish_gate_after_arm()

    def _rearm_fail(self, path: Any, rec: dict[str, Any], why: str) -> None:
        why = _page_safe(why, default="the re-arm re-proof failed")
        try:
            self._owner_cas(path, rec["nonce"], wil.HELD, expect=wil.REARMED, why=f"re-arm re-proof: {why}"[:300])
        except Exception as e:  # noqa: BLE001 - still held in-process
            self._hold_unsaved = True
            why = f"{why}; the HELD record could not be written ({type(e).__name__})"
        self._interlock_armed = False
        self._interlock_hold = why
        self._page_interlock(why)

    def _rearm_entry_block(self) -> None:
        """RUNNING after a re-arm is not admission (Risk 30 Dec): new entries stay blocked
        until the audited first-entry checkpoint and a separately authorised attended release
        (rearm_release / release_rearm_admission). Risk on c30a336 (R3) / lead on 706a020 (R12):
        this run sends no broker write at all, ever (exits, stops and cancels included;
        _rearm_wire_veto); the broker-resident native stop is left untouched."""
        self.session.block_entries(
            "rearm_admission", "re-armed after an all-writes hold: new entries wait for the first-entry "
            "checkpoint and an attended release",
            "IBKR writes re-armed (entries held)",
            "The reviewed re-arm re-proved the account. This re-armed run sends no bot broker write "
            "(exits, stops and cancels included), before or after the first-entry checkpoint and the "
            "attended release; the native stop stays at the broker. Writes wait for a later ordinary run.")

    async def release_rearm_admission(self, req: dict[str, Any], *, deadline: datetime) -> dict[str, Any]:
        """Risk on b3ed837 (5): the attended release of "rearm_admission" ONLY, for one
        request (rearm_release, already claimed single-use). Refuses (BrokerError guard)
        unless: the block is set by THIS process's re-proof; the durable RUNNING record is
        exactly the one the request bound (nonce, epoch, owner process, re-arm token) and
        this process's own; the first-entry checkpoint is discharged; a fresh whole-account
        inventory equals the re-armed digest (unmodified) with every position a pinned
        PROTECTED bracket; a fresh proven account view issues an entry permit; a fresh
        Stage 2 snapshot has no gap, no loss latch and (live) the PDT gate admits; and
        nothing moved during the reads. No await between the final re-check and the unblock.
        Reads only at IBKR; every other block, freeze, pause and hold is untouched."""
        from stock_agent.ibkr import stage2_risk

        def refuse(why: str) -> BrokerError:
            return BrokerError("guard", f"re-arm release refused: {why}; rearm_admission stays")

        ipath = wil.interlock_path(self.orders)
        auth = str(req.get("owner_authorization") or "").strip()
        if not auth:
            raise refuse("no explicit owner authorization")
        if ipath is None or "rearm_admission" not in self.session.entry_blocks:
            raise refuse("there is no rearm_admission block to release")
        if not getattr(self, "_rearm_digest", None) or getattr(self, "_rearm_token", None) != req.get("rearm_origin"):
            raise refuse("this process did not re-prove the re-arm the request names")

        def bound() -> str | None:
            rec, why = wil.read_record(ipath)
            if not isinstance(rec, dict) or rec.get("state") != wil.RUNNING:
                return f"the write interlock is not RUNNING ({why or 'another state'})"
            if (rec.get("nonce") != req.get("interlock_nonce") or rec.get("nonce") != self._interlock_nonce
                    or rec.get("epoch_id") != req.get("epoch_id")
                    or rec.get("epoch_id") != self.orders.get_state(wil.EPOCH_KEY)
                    or rec.get("rearm_origin") != req.get("rearm_origin")):
                return "the request is bound to another RUNNING record, epoch or re-arm"
            own = wil.owner_id()
            if own is None or rec.get("owner") != own or req.get("owner") != own:
                return "the request is bound to another process"
            if not self._interlock_armed or self._interlock_hold is not None:
                return "writes are not armed in this process"
            return None

        from stock_agent.ibkr import rearm_release

        def scoped() -> str | None:          # Risk on c30a336 (R2 a): the recorded session and scope
            first = self.orders.s2_first()
            return rearm_release.session_scope_gap(req, self.now(), rearm_origin=getattr(self, "_rearm_token", None),
                                                   first_ref=(first or {}).get("ref"))

        def armed_gen() -> str | None:       # R2 (b): the re-arm's own armed generation, throughout
            if (not self._arm_gen_bound or self.session.connection_generation != self._armed_gen
                    or self._armed_from != wil.REARMED):
                return "the connection is not the one the re-arm re-proof armed (a fresh re-arm is needed)"
            return self._rearm_conn_gap()          # R8: the immutable original binding

        if (r := bound()) is not None or (r := scoped()) is not None or (r := armed_gen()) is not None:
            raise refuse(r)
        if (r := stage2_risk.first_entry_block(self)) is not None or self.orders.s2_first() is None:
            raise refuse(r or "the first-entry checkpoint was never discharged")
        await self._started()
        gen = self.session.require_read("release_rearm_admission")
        if gen != self._armed_gen:
            raise refuse("the connection is not the one the re-arm re-proof armed (a fresh re-arm is needed)")
        coh = self.coherence()
        inv, read, iwhy = await self.rearm_inventory()
        if iwhy is not None or inv is None:
            raise refuse(iwhy or "no inventory")
        if wil.rearm_digest(inv) != self._rearm_digest:
            raise refuse("the whole-account inventory changed since the re-arm")
        if (r := await self._rearm_gaps(inv, read)) is not None:
            raise refuse(r)
        if (r := self._rearm_first_gap(inv)) is not None:      # R2 (d)
            raise refuse(r)
        await self.get_account()
        if self.session.permit is None:
            raise refuse("the fresh account view issued no entry permit (Multi or stream proof)")
        snap = await stage2_risk.snapshot(self)
        if snap.gaps:
            raise refuse("the Stage 2 snapshot has gaps: " + "; ".join(snap.gaps)[:200])
        if (r := stage2_risk.loss_latch_reason(self)) is not None:
            raise refuse(r)
        from stock_agent.ibkr import pdt_gate

        def session_proof() -> str | None:   # R2 (c): the exact PDT / session proof
            if not snap.live:
                return None
            if snap.ny_day is None or (r := pdt_gate.check(self.orders._db, snap.ny_day, snap.pdt)) is not None:
                return r or "the PDT day is unknown"
            if stage2_risk._ny_day_now(self) != snap.ny_day:
                return "the New York session day changed since the Stage 2 snapshot"
            return None
        if (r := session_proof()) is not None:
            raise refuse(r)
        # ---- no await from here to the unblock
        if self.now() >= deadline:
            raise refuse("the request expired during the reads")
        if self._coh_moved(coh) or self.session.connection_generation != gen:
            raise refuse("the connection or the broker inventory changed during the reads")
        if (r := bound()) is not None or (r := stage2_risk.loss_latch_reason(self)) is not None:
            raise refuse(r)
        if (r := stage2_risk.first_entry_block(self)) is not None:
            raise refuse(r)
        # Risk on c30a336 (R2 b, c, a, d): at commit, after the awaited snapshot: the armed
        # generation, the live permit (expiry included), the PDT / session proof, the
        # authorized session and scope, the original reservation and its settlement
        if (r := armed_gen()) is not None or (r := scoped()) is not None:
            raise refuse(r)
        if (r := self.session.account_proof_reason()) is not None:
            raise refuse(f"the entry permit is no longer valid ({r})")
        if (r := session_proof()) is not None or (r := self._rearm_first_gap(inv)) is not None:
            raise refuse(r)
        # Security on b3ed837 (1): the durable hold goes first (the one place it is removed),
        # every other durable freeze kept exactly; then this process's in-memory block
        fpath = wil.freeze_path(self.orders)
        try:
            frozen = wil.read_freezes(fpath) if fpath is not None else None
        except Exception as e:  # noqa: BLE001 - unreadable: refused
            raise refuse(f"the entry freezes are unreadable ({type(e).__name__})") from None
        if frozen is None or "rearm_admission" not in frozen:
            raise refuse("the durable rearm_admission freeze is missing")
        frozen.pop("rearm_admission")
        try:
            wil.write_freezes(fpath, frozen)
        except Exception as e:  # noqa: BLE001 - not written: the hold stays
            raise refuse(f"the entry freezes could not be written ({type(e).__name__})") from None
        self.session.unblock_entries("rearm_admission")
        self._rearm_released = True          # R12: the wire stays closed (no grant opens it)
        logger.warning("IBKR re-arm release: rearm_admission released by %s (owner authorization recorded)",
                       wil.operator_safe(req.get("by"), 80))
        return {"released": "rearm_admission"}

    def _fill_reconciled(self, g: dict[str, Any]) -> str | None:
        """Why the group's parent fill is not durably reconciled (None: it is): the received
        Filled record exactly matching the group, account and parent, and journalled
        executions of that permId each attributed to the parent (api order id, client id,
        orderRef, conId, symbol, a buy, not a liquidation), no correction, summing exactly to
        the group quantity. Durable evidence only: the parent may have aged out of the
        broker's completed orders (Risk on 259f76c (3))."""
        rec = g.get("parent_fill")
        cid = int(self.settings.client_id)
        if not isinstance(rec, dict) or rec.get("malformed") or not rec.get("perm"):
            return "the parent's durable received-fill record is missing"
        try:
            perm = int(rec["perm"])
            if (rec["order_id"] != g["parent_id"] or rec["client_id"] != cid or Decimal(rec["qty"]) != g["qty"]
                    or rec["con_id"] != g["con_id"] or rec["side"] != "BUY" or g["parent_perm"] not in (0, perm)
                    or not self.account or rec["account_fp"] != fingerprint(self.account)):
                return "the parent's durable fill record does not match the group, parent or account"
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return "the parent's durable fill record is malformed"
        rows_of = getattr(self.fills, "exec_rows", None)
        try:
            ex = list(rows_of(perm)) if rows_of is not None else []
        except Exception as e:  # noqa: BLE001 - unreadable = unproven
            return f"the execution journal is not readable ({type(e).__name__})"
        keys = [r.get("correction_key") for r in ex]
        if not ex or len(set(keys)) != len(keys):
            return "the parent's executions are missing or carry a correction"
        try:
            if any(int(r["api_order_id"]) != g["parent_id"] or int(r["client_id"]) != cid
                   or r["order_ref"] != g["ref"] or int(r["con_id"]) != g["con_id"] or r["side"] != "buy"
                   or r["symbol"] != g["symbol"] or int(r.get("liquidation") or 0) != 0
                   or not Decimal(str(r["shares"])) > 0 for r in ex):
                return "an execution of the parent's permId is not attributed to the parent"
            if sum(Decimal(str(r["shares"])) for r in ex) != g["qty"]:
                return "the parent's executions do not sum to the group quantity"
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return "the parent's executions are malformed"
        return None

    def _detached_proof(self, g: dict[str, Any], wire: Any, execs: Any = None, legacy: Any = None) -> str | None:
        """Lead and Risk (31 Dec 2026): why a stop whose parent link reads 0 is not durably
        proven to protect the filled position (None: it is); bracket.protection's
        ``detached_proof``, one helper for every gating reader (_group_protection, the
        reconcile gate). The SDK coerces an empty wire parent field to int 0, so the zero
        is never load-bearing: each of these is required on its own, and removing any one
        reads UNKNOWN. (1) The stop's permId as the orders DB holds it (this group's stop
        ref, order id and client, no other row with the permId) is the one the read shows
        (bracket checks the read side). (2) It was durable before this process started:
        a perm this process wrote (the submit acknowledgement or a later read) is
        refused. (3) The durable received parent fill and its reconciled journal cohort
        (_fill_reconciled). (4) Whole-account coverage: this read's raw open-order rows of
        one connection, no open-order timeout on the socket, and this connection's
        completed executions request holding all of the cohort, or none of it with every
        row received before the last Gateway midnight (_cohort_gap). (5) The parent absent
        from the read or fully, terminally Filled (bracket.protection)."""
        sref = g["ref"] + bracket.STOP_SUFFIX
        perm, cid = g.get("stop_perm"), int(self.settings.client_id)
        if type(perm) is not int or perm <= 0:
            return "the stop's permanent id is not durably recorded"
        try:
            rec, owners = self.orders.lookup(sref), list(self.orders.refs_with_perm(perm))   # Risk R3
        except Exception as e:  # noqa: BLE001 - unreadable = unproven
            return f"the durable stop record is not readable ({type(e).__name__})"
        pf = g.get("parent_fill") if isinstance(g.get("parent_fill"), dict) else {}
        if (rec is None or rec.perm_id != perm or rec.client_id != cid or rec.order_id != g["stop_id"]
                or not g["stop_id"] or g["stop_id"] == g["parent_id"] or perm == pf.get("perm")
                or owners != [sref]):
            return "the durable stop record does not match the group's stop"
        if g.get("stop_transmit") is not True:
            return "the stop's transmit is not proved by the send record"
        if sref in self._perm_written:
            return f"the stop's permanent id was recorded by this process ({self._perm_written[sref]}), not before it"
        aged, r = self._anchor_gap(g, legacy)          # Risk Q3: committed provenance (or D's evidence)
        if r is not None:
            return r
        if (r := self._fill_reconciled(g)) is not None:
            return r
        if (r := self.orders.fence_rollback() or self._witness_gap()) is not None:
            return f"the Stage 2 rollback witness is not intact ({_safe_reason(r)})"
        if wire is None:
            return "the read has no raw open-order rows of one connection (no whole-account coverage)"
        if (r := self._open_tainted()) is not None:
            return r
        return self._cohort_gap(g, execs, aged=aged)

    def _cohort_gap(self, g: dict[str, Any], proof: Any = None, *, aged: Any = None) -> str | None:
        """Why the parent's journalled executions are not accounted for by a fresh executions
        proof (None: they are). ``proof`` is the caller's own result (the read's _exec_proof,
        or for resync's own reconciliation its own), never another's; it must be usable now (_exec_proof_gap: this generation, no live execution since, at
        most 60 s old). Its raw request rows (before the SDK's dedup) are read, not the SDK
        list. Risk Q5 on d57e38f: no execution of the pinned account is dropped: each one
        must be exactly a journalled execution of this parent (any other contract, ref or
        perm reads UNKNOWN); a row with no account refuses; another account's row is
        excluded only when it shares no permId or execId with this parent or its stop.
        Risk Q4: each journalled cohort row has exactly one fee, finite, USD, not unset,
        and no correction. Then all of them fresh and exactly the journal, or none of them
        with every row received before the last midnight in the Gateway beat timezone at or
        before the instant that request completed. IB Gateway serves executions since
        midnight only: https://interactivebrokers.github.io/tws-api/executions_commissions.html
        No partial credit; a missing request, account or clock is never read as none."""
        perm = int(g["parent_fill"]["perm"])
        got = proof                  # Risk S1 on 25c56c4: the caller's own result, never a fallback
        if (r := self._exec_proof_gap(got)) is not None:
            return r
        acct = str(self.account or "")
        if not acct:
            return "the pinned account is unknown (no execution can be scoped)"
        try:
            ex = list(self.fills.exec_rows(perm))
            jids = {str(r["exec_id"]) for r in ex}
            mine = {perm, int(g.get("stop_perm") or 0)} - {0}
            fresh: list[dict[str, Any]] = []          # Risk R1: a list, never keyed (no silent overwrite)
            for e in got["rows"]:
                if not e["account"]:
                    return "an execution carries no account (unscoped)"
                if e["account"] != acct:
                    if e["perm"] in mine or e["exec_id"] in jids:
                        return "another account's execution collides with this bracket's ids"
                    continue
                if e["perm"] != perm or e["liquidation"]:   # its contract, ref and ids: _fresh_exec_gap / ident
                    return "an execution in the account is not this parent's (no execution is dropped)"
                fresh.append({**e, "ident": (e["client_id"], e["order_id"], e["ref"])})
            journal = {str(r["exec_id"]): (int(r["perm_id"]), int(r["con_id"]), Decimal(str(r["shares"]))) for r in ex}
            ident = {str(r["exec_id"]): (int(r["client_id"] or 0), int(r["api_order_id"] or 0), str(r["order_ref"] or ""))
                     for r in ex}
            price = {str(r["exec_id"]): float(r["price"]) for r in ex}
        except Exception as e:  # noqa: BLE001 - unreadable = unproven
            return f"the executions are not readable ({type(e).__name__})"
        jid = set(journal)
        if not ex:
            return "the parent has no journalled executions"
        if (r := self._exec_conflict_gap(jid | {str(e["exec_id"]) for e in fresh}, mine)) is not None:
            return r
        if len(jid) != len(ex):
            return "the parent's journalled executions are duplicated"
        if (r := self._cohort_fee_gap(ex)) is not None:
            return r
        try:
            if (r := self._fresh_exec_gap(fresh, journal, {perm: jid})) is not None:
                return r
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return "a fresh execution is malformed"
        for e in fresh:          # where the journal row carries them: client id, api order id, orderRef
            if any(j and j != v for j, v in zip(ident[e["exec_id"]], e["ident"], strict=True)):
                return "a fresh execution's client id, order id or orderRef differs from its journalled row"
            try:
                if float(e["price"]) != price[e["exec_id"]]:
                    return "a fresh execution's price differs from its journalled row"
            except (TypeError, ValueError):
                return "a fresh execution is malformed"
        if fresh:                # _fresh_exec_gap: all of this parent's journalled executions
            return None
        # Risk on d57e38f: an aged-out cohort only with the reviewed clear's completed proof
        # (or, during that clear, its evidence): exactly these executions with these fees
        if aged is None:
            return "an aged-out cohort needs the reviewed freeze clear's completed evidence"
        try:
            mine = {str(r["exec_id"]): (float(r["commission"]), str(r["commission_currency"])) for r in ex}
            proved = {str(k): (float(v[0]), str(v[1])) for k, v in dict(aged).items()}
        except (TypeError, ValueError, KeyError, IndexError):
            return "the reviewed freeze clear's cohort is unreadable"
        if mine != proved:
            return "the parent's executions or fees differ from the reviewed freeze clear's cohort"
        done, tz = self._execs_done_at(got["mono"]), _proof_zone(self.settings)
        if done is None or tz is None:
            return "the clock to judge the executions' age is not proven"
        day = done.astimezone(tz).date()
        midnight = datetime(day.year, day.month, day.day, tzinfo=tz)
        try:
            at = [datetime.fromisoformat(str(r["received_at"])) for r in ex]
            at.append(datetime.fromisoformat(str(g["parent_fill"]["at"])))
        except (KeyError, TypeError, ValueError):
            return "a journalled execution's or the fill record's receipt time is malformed"
        if any(t.utcoffset() is None or t >= midnight for t in at):
            return "the parent's executions are absent from this connection's read but not older than the last midnight"
        return None

    def _anchor_identity(self, g: dict[str, Any]) -> dict[str, Any]:
        """The exact identity a stop's provenance anchor binds (Risk Q3 on d57e38f)."""
        pf = g.get("parent_fill") if isinstance(g.get("parent_fill"), dict) else {}
        return {"stop_ref": g["ref"] + bracket.STOP_SUFFIX, "stop_perm": int(g.get("stop_perm") or 0),
                "stop_order_id": int(g["stop_id"]), "client_id": int(self.settings.client_id),
                "con_id": int(g["con_id"]), "account_fp": fingerprint(str(self.account or "")),
                "parent_order_id": int(g["parent_id"]),
                "parent_perm": int(g.get("parent_perm") or pf.get("perm") or 0)}

    def _anchor_json(self, g: dict[str, Any], mode: str, **extra: Any) -> str:
        """The exact stored bytes of a provenance anchor (Risk S4 on 25c56c4: D's expected new anchor)."""
        return json.dumps({**self._anchor_identity(g), "mode": mode, **extra}, sort_keys=True, separators=(",", ":"))

    def _put_anchor(self, g: dict[str, Any], mode: str, **extra: Any) -> str | None:
        """Risk Q3 on d57e38f: write the stop's insert-only provenance anchor and read it
        back (None: the stored anchor is exactly this one, by identity, mode and extras;
        an earlier equal anchor counts). Any conflict or unreadable result: the reason."""
        ident = self._anchor_identity(g)
        if not (ident["stop_perm"] > 0 and ident["parent_perm"] > 0 and str(self.account or "")):
            return "the stop's provenance identity is incomplete"
        val = {**ident, "mode": mode, **extra}
        try:
            back = self.orders.put_state_once(PERM_PROV_KEY + ident["stop_ref"], self._anchor_json(g, mode, **extra),
                                              at=datetime.now(timezone.utc))
            got = json.loads(back) if back is not None else None
        except Exception as e:  # noqa: BLE001 - unsaved = no provenance
            return f"the stop's provenance anchor could not be saved ({type(e).__name__})"
        if not isinstance(got, dict) or {k: v for k, v in got.items() if k != "gen"} != {
                k: v for k, v in val.items() if k != "gen"}:
            return "the stop's provenance anchor conflicts with the one on record"
        return None

    def _anchor_gap(self, g: dict[str, Any], legacy: Any = None) -> tuple[Any, str | None]:
        """Risk Q3 on d57e38f: (the reviewed aged-out cohort or None, why not) for a detached
        stop's provenance. A committed anchor must match the exact identity: "linked"
        (written on a linked read) carries no cohort; "legacy" (written by the reviewed
        freeze clear) counts only with that clear's completed audit record carrying the
        same evidence sha256 and cohort. With no anchor, only D's parsed evidence
        (``legacy``: (fields, sha256)), checked field by field against the durable rows,
        evaluates provisionally. An operator permId alone is never provenance."""
        ident = self._anchor_identity(g)
        try:
            raw = self.orders.get_state(PERM_PROV_KEY + ident["stop_ref"])
            got = None if raw is None else json.loads(raw)
        except Exception as e:  # noqa: BLE001
            return None, f"the stop's provenance anchor is unreadable ({type(e).__name__})"
        if got is None:
            if legacy is None:
                return None, ("the stop's permanent id has no provenance anchor (a legacy stop needs the reviewed "
                              "freeze clear's evidence)")
            ev, _sha = legacy
            if (r := self._evidence_gap(g, ev)) is not None:
                return None, r
            return {e["exec_id"]: [e["commission"], e["currency"]] for e in ev["cohort"]}, None
        if not isinstance(got, dict) or any(got.get(k) != v for k, v in ident.items()):
            return None, "the stop's provenance anchor does not match the stop's durable identity"
        mode = got.get("mode")
        if mode not in ("linked", "legacy") or (mode == "legacy" and not isinstance(got.get("cohort"), dict)):
            return None, "the stop's provenance anchor is malformed"
        if mode == "legacy" and legacy is not None and legacy[1] != got.get("evidence_sha256"):
            return None, "the evidence differs from the reviewed freeze clear's on record"
        # the aged-out cohort: a completed reviewed clear of this ref carrying its evidence
        # sha256 and cohort (for a legacy anchor: the anchor's own), else D's evidence now
        fpath = wil.freeze_path(self.orders)
        audit, awhy = ([], "no freeze audit") if fpath is None else wil.read_freeze_audit(fpath)
        done = [r for r in (audit or []) if r.get("state") == "cleared" and r.get("ref") == g["ref"]
                and isinstance(r.get("evidence_sha256"), str) and isinstance(r.get("cohort"), dict)
                and (mode == "linked" or (r["evidence_sha256"] == got.get("evidence_sha256")
                                          and r["cohort"] == got["cohort"]))]
        if mode == "legacy" and (awhy is not None or not done):
            return None, "the stop's legacy provenance has no completed reviewed freeze clear on record"
        if done and awhy is None:
            return done[-1]["cohort"], None
        if legacy is not None:
            if (r := self._evidence_gap(g, legacy[0])) is not None:
                return None, r
            return {e["exec_id"]: [e["commission"], e["currency"]] for e in legacy[0]["cohort"]}, None
        # lead LR1 / Risk Q4: a linked anchor proves provenance only; an aged-out cohort on it
        # needs a completed reviewed clear's cohort (a populated fee column never qualifies)
        return None, None

    def _evidence_gap(self, g: dict[str, Any], ev: Any, *, offline: bool = False) -> str | None:
        """Risk on d57e38f: each D evidence field against the durable rows (None: all
        equal): the stop ref, account fingerprint, contract, client, parent order id and
        permId, stop order id and permId, the prior linked capture's parent link (nonzero,
        the durable parent order id), and every journalled execution of the parent with its
        fee amount and currency (exactly the cohort). The freeze hash is D's own compare."""
        if not isinstance(ev, dict):
            return "the evidence is missing"
        ident = self._anchor_identity(g)
        if any(ev.get(k) != v for k, v in ident.items() if not (offline and k == "account_fp")):
            return "the evidence does not match the stop's durable identity"   # offline: no account yet
        if ev.get("prior_linked_parent_id") != ident["parent_order_id"]:
            return "the evidence's prior linked parent is not the durable parent order"
        try:
            rec = self.orders.lookup(ident["stop_ref"])
            ex = list(self.fills.exec_rows(ident["parent_perm"]))
            mine = {str(r["exec_id"]): (float(r["commission"]), str(r["commission_currency"])) for r in ex}
        except Exception as e:  # noqa: BLE001
            return f"the durable rows for the evidence are unreadable ({type(e).__name__})"
        if rec is None or rec.perm_id != ident["stop_perm"] or rec.order_id != ident["stop_order_id"]:
            return "the evidence does not match the durable stop record"
        if len(mine) != len(ex) or mine != {r["exec_id"]: (float(r["commission"]), r["currency"])
                                            for r in ev["cohort"]}:
            return "the evidence cohort is not exactly the parent's journalled executions and fees"
        return None

    def _cohort_fee_gap(self, ex: list[dict[str, Any]]) -> str | None:
        """Risk Q4 on d57e38f (presence and shape only): each journalled execution of the
        cohort has its one commission, finite, USD and not the unset sentinel; no row is a
        correction of another and no fee report is pending in this process. An unreturned
        report is never zero. (Pre-existence is the D evidence's, not the journal's.)"""
        from stock_agent.ibkr.fills import UNSET_DOUBLE, correction_key

        if len({correction_key(str(r["exec_id"])) for r in ex}) != len(ex):
            return "a journalled execution of the parent carries a correction"
        pend = getattr(getattr(self, "holds", None), "execs", None) or {}
        for r in ex:
            fee, cur = r.get("commission"), r.get("commission_currency")
            try:
                bad = fee is None or not math.isfinite(float(fee)) or float(fee) >= UNSET_DOUBLE
            except (TypeError, ValueError):
                bad = True
            if bad or cur != "USD":
                return "a journalled execution's fee is missing, unset, not finite or not USD"
            base = correction_key(str(r["exec_id"]))
            held = pend.get(base)
            if held is not None and getattr(held, "commission", 0) is None:
                return "a journalled execution's fee report is pending"
            if any(str(k).startswith(f"{base}#fix") for k in list(pend)):
                return "a journalled execution's fee was corrected"
        return None

    def _execs_done_at(self, mono: Any) -> datetime | None:
        """Lead L2: the proven beat clock instant of a monotonic time on this generation (the
        clock proof comes after the executions request in the resync, on the same transport
        and generation): the proven clock now less the monotonic time elapsed since. None
        when the clock is not proven or the time is not a past monotonic reading."""
        now = self._beat_clock()
        try:
            back = float(self.session._mono()) - float(mono)
        except (TypeError, ValueError):
            return None
        return None if now is None or back < 0 else now - timedelta(seconds=back)

    def _interlock_fault(self, why: str) -> None:
        why = _page_safe(why, default="the write interlock faulted")  # security S3 / S-B3-1a: no ids / paths / amounts
        self._interlock_hold = self._interlock_hold or why
        path = wil.interlock_path(self.orders)
        if path is None:
            # Risk R3 / SEC-R3 (path None): no durable FAULT can exist, so before the close
            # decision it is a FAULT not saved: sticky unsaved (typed 75 at close). After the
            # decision: unchanged (in-process only)
            if not self._close_decided:
                self._fault_not_saved("IBKR write interlock: a fault with no interlock record was not saved "
                                      "(held in-process, typed at close)")
            return
        if self._after_close(why):                                     # Risk K2
            return
        # Risk R3 / SEC-R3: before the close decision a fault is saved ONLY by this process's
        # own FAULT CAS from its own RUNNING record, read back exactly (S1 a). The sole
        # exception: the current record read back exactly equal to this process's verified
        # cached FAULT (a second fault does not clobber it; it never clears a prior failure).
        # Anything else (unreadable, missing, foreign, own non-FAULT state including the own
        # cached HELD, a failed write or read-back) = sticky unsaved: no ordinary retirement
        # (75) and no own-cancel exemption. Fixed-text logs only
        try:
            rec, _rwhy = wil.read_record(path)
            mine = self._own_hold_rec
            if (rec is not None and rec["state"] == wil.RUNNING and self._interlock_nonce is not None
                    and rec["nonce"] == self._interlock_nonce):
                wrote = self._owner_cas(path, str(self._interlock_nonce), wil.FAULT, expect=wil.RUNNING,
                                        why=why[:300])
                self._interlock_armed = False
                self._note_own_hold(path, wrote)                                   # S1 (a)
                if not (isinstance(wrote, dict) and self._own_hold_rec == wrote):
                    self._fault_not_saved("IBKR write interlock: a fault was written but not confirmed by its "
                                          "read-back (held in-process, typed at close)")
            elif not (rec is not None and isinstance(mine, dict) and rec == mine and rec["state"] == wil.FAULT):
                self._fault_not_saved("IBKR write interlock: a fault could not be saved on this process's own "
                                      "running record (held in-process, typed at close)")
        except Exception:  # noqa: BLE001 - never retired as an ordinary HELD later (commit C)
            self._fault_not_saved("IBKR write interlock: a fault was not saved (held in-process, typed at close)")

    def _fault_not_saved(self, text: str) -> None:
        """Risk R3: a fault this process owed is not durably saved. Sticky: close writes
        nothing and exits 75 (``_hold_unsaved``); own cancels lose their exemption
        (``_fault_unsaved``). ``text`` is fixed (no exception text, path, nonce or epoch)."""
        self._interlock_armed = False
        self._hold_unsaved = True
        self.__dict__["_fault_unsaved"] = True
        self._bootstrap_pending = None      # Risk T4: the pending proof is void, synchronously
        logger.error(text)

    def _storage_unavailable(self) -> str | None:
        """U1/U2: every DATA_DIR file the client writes (orders DB + its high-water sidecar,
        fill journal) must open AND take a real write now; else nothing starts."""
        for name, obj in (("orders DB", self.orders), ("fill journal", self.fills)):
            if why := getattr(obj, "__dict__", {}).get("unavailable"):
                return f"{name}: {why}"
            probe = getattr(type(obj), "storage_probe", None) or getattr(type(obj), "write_probe", None)
            if probe is None or not getattr(obj, "persistent", False):
                continue
            try:
                probe(obj)
            except Exception as e:  # noqa: BLE001
                if type(e).__name__ == "SendRefused":   # a rollback is alerted (and gated) separately
                    continue
                return f"{name} not writable ({exc_name(e)})"
        return None

    async def aclose(self) -> None:
        self._raw_off = True           # a closed client records no more broker evidence
        self._cancel_pacing_waiters()  # Risk R1: no pacing waiter acquires once close began
        if self._clock_close_task is not None:
            self._clock_close_task.cancel()   # no clock-fault close after shutdown began
        if self._taint_close_task is not None:
            self._taint_close_task.cancel()   # nor a taint close
        # risk R5: close begins: no background retry may write or upgrade from here on.
        # Cancelling the task does not stop a worker thread already inside an attempt, so
        # close joins it through the retry gate (its final checks see _closing first).
        # Commit C: this whole block is synchronous (no await before the session close), so
        # every page it raises is raised while the incident delivery is still open.
        deadline = time.monotonic() + self.CLOSE_RETRY_BOUND_S
        if self._request_close(deadline) and self._close_publication_gate(deadline):
            self.retire_on_shutdown()
        else:
            self._close_join_timed_out()
        await self.session.aclose()

    # commit C / risk on B4 (1): the bound on close's waits for the close-request lock, the
    # join of every retry worker (its fsyncs included) and the publication gate. It does NOT
    # bound close's own retirement write (retire_on_shutdown). Real seconds (time.monotonic),
    # never the loop's clock; a class attribute so a test can shorten it.
    CLOSE_RETRY_BOUND_S = 10.0

    @property
    def _interlock_armed(self) -> bool:
        """This process holds its own RUNNING record armed. Commit C: once ever True, the
        process armed (``_armed_once``, sticky): its close owes a retirement."""
        return self.__dict__.get("_interlock_armed_v", False)

    @_interlock_armed.setter
    def _interlock_armed(self, v: bool) -> None:
        if v:
            self.__dict__["_armed_once"] = True
        self.__dict__["_interlock_armed_v"] = v

    @property
    def _latch_durable(self) -> bool:
        """The all-writes latch read back durably. Commit C / risk on B4 (1): sticky False
        once close could not join a retry worker (a straggler's later assignment is void)."""
        return False if self.__dict__.get("_close_join_failed") else self.__dict__.get("_latch_durable_v", False)

    @_latch_durable.setter
    def _latch_durable(self, v: bool) -> None:
        self.__dict__["_latch_durable_v"] = v

    def _close_join_timed_out(self) -> None:
        """Risk on B4 (1): a retry worker, the close request or the publication gate did not
        finish within CLOSE_RETRY_BOUND_S (e.g. a worker stuck in an fsync). Fail closed: the
        receipt is pinned UNVERIFIED and can never be upgraded (the sticky ``_latch_durable``;
        the owner loop never publishes "verified" once close began), close attempts no
        retirement write, and the outcome is the typed failure (exit 75). What the record
        holds afterwards is not known to this process."""
        self.__dict__["_close_join_failed"] = True          # first: no receipt from here on
        self._closing = self._retry_closed = self._retry_pinned = True
        # Risk K2: synchronously invalidate the pending admission: a cancelled _admit /
        # connect / start path finds no record to hold or arm (and _close_decided refuses)
        self._bootstrap_pending = None
        self._latch_durable = False
        self._interlock_hold = self._interlock_hold or "close could not join a write-interlock worker"
        logger.error("IBKR write interlock: close did not join a retry worker within %.1f s; "
                     "durable HOLD unverified", self.CLOSE_RETRY_BOUND_S)
        if self.shutdown_outcome is None:
            self.shutdown_outcome = SHUTDOWN_HELD_WRITE_FAILED
            self._say_held_not_saved(_CAUSE_TIMEOUT)

    async def close(self) -> None:
        await self.aclose()

    def retire_on_shutdown(self) -> str:
        """Commit C (option (i), Risk rulings 4-5 Dec): the ONE durable end state of this
        process's interlock at a graceful close, decided once (idempotent) and typed in
        ``shutdown_outcome``; the table is ``_retire``'s. Residual (lead ruling D, Risk C3):
        this method's own CAS (flock wait bounded by MUTEX_BOT_S, then a temp fsync, the
        atomic replace and the directory fsync) runs on the loop thread and is NOT under
        CLOSE_RETRY_BOUND_S. A write whose fsync did not complete is never a success
        outcome; a write that hangs is ended by the service stop timeout, and what the
        record then holds is not known to this process."""
        if self.shutdown_outcome is not None:
            return self.shutdown_outcome
        try:
            out, cause = self._retire()
        except Exception:  # noqa: BLE001 - unknown = the durable HOLD is unverified
            logger.exception("IBKR write interlock: retire on shutdown failed")
            out, cause = SHUTDOWN_HELD_WRITE_FAILED, _CAUSE_WRITE
        self.shutdown_outcome = out
        self._bootstrap_pending = None      # Risk K2: decided; no admission survives the decision
        if out == SHUTDOWN_HELD_WRITE_FAILED:
            self._say_held_not_saved(cause or _CAUSE_WRITE)
        return out

    def _say_held_not_saved(self, cause: str) -> None:
        """Security C8: the body is fixed text plus ONE closed cause (``_RETIRE_CAUSES``),
        chosen from the typed outcome, never free text. Requirement (C8), not enforced here:
        callers (``retire_on_shutdown`` / ``aclose``) must run before the incident delivery
        stops; the scheduler's close-before-cleanup order is pinned by a test."""
        text = _RETIRE_CAUSES.get(cause, _RETIRE_CAUSES[_CAUSE_WRITE])
        try:
            self.session._say("critical", "IBKR: durable HOLD not saved at shutdown",
                              f"The bot stopped but could not confirm its durable HOLD record ({text}). "
                              f"{LATCH_UNVERIFIED_TEXT} Do not restart the bot until the record is checked.",
                              "retire-held-write-failed")
        except Exception:  # noqa: BLE001 - the typed exit code still reports it
            logger.exception("IBKR write interlock: shutdown page failed")

    @property
    def _close_decided(self) -> bool:
        """Risk K2: close has decided this process's interlock end state (any outcome, the
        outer-timeout path included). From here on NO owner-thread path writes the record;
        the only residual is a retry-worker replace already admitted before close."""
        return self.shutdown_outcome is not None

    def _owner_cas(self, path: Any, *a: Any, **k: Any) -> dict[str, Any]:
        """Risk K2, the ONE gate of every owner-thread interlock-record CAS in this module."""
        if self._close_decided:
            raise _CloseDecided("close has decided: no interlock write")
        return wil.cas(path, *a, **k)

    def _owner_provision_held(self, path: Any, **k: Any) -> dict[str, Any]:
        """Risk K2, the ONE gate of every owner-thread provisioned HELD record."""
        if self._close_decided:
            raise _CloseDecided("close has decided: no interlock write")
        return wil.provision_held(path, **k)

    def _after_close(self, why: str) -> bool:
        """Risk K2: True once close has decided; the caller keeps its in-memory hold (fail
        closed) and writes / pages nothing. Fixed-text log only."""
        if not self._close_decided:
            return False
        self._interlock_hold = self._interlock_hold or _page_safe(why, default=_HELD_DEFAULT)
        logger.warning("IBKR write interlock: a hold after close was kept in-process only (no write, no page)")
        return True

    def _note_own_hold(self, path: Any, wrote: Any) -> None:
        """Risk/Security S1 (a): right after an in-session owner hold CAS, the read-back.
        ``_own_hold_rec`` is cached ONLY for this process's own dict CAS result read back
        exactly; anything else (no dict, unreadable, a different record) is the sticky
        ``_hold_unsaved`` (close then writes nothing, 75). Raises nothing."""
        try:
            back = wil.read_record(path)[0] if path is not None else None
        except Exception:  # noqa: BLE001 - unreadable = not confirmed
            back = None
        if isinstance(wrote, dict) and isinstance(back, dict) and back == wrote:
            self._own_hold_rec = back
        else:
            self._hold_unsaved = True
            logger.error("IBKR write interlock: a hold write was not confirmed by its read-back")

    def _retire_held(self, path: Path, cur: dict[str, Any], why: str, *, keep_state: bool = False,
                     keep_prior: bool = False, **extra: Any) -> tuple[str, str | None]:
        """CAS from exactly ``cur`` (its nonce and state) to HELD (``keep_state``: a FAULT stays
        FAULT, Risk C9 precision 2), then the exact read-back. Sticky fields only via _cas_fields.
        ``keep_prior`` (Risk K8, a verified own cached hold): ``prior`` stays the originating
        record's exactly (absent when it had none); otherwise ``prior`` is ``cur``'s state."""
        to = wil.FAULT if keep_state and cur.get("state") == wil.FAULT else wil.HELD
        try:
            if not keep_prior:
                extra.setdefault("prior", cur["state"])
            elif "prior" in cur:
                extra["prior"] = cur["prior"]          # Risk K8: the originating prior, exactly
            wrote = self._owner_cas(path, cur["nonce"], to, expect=cur["state"], why=why[:300], retired=True, **extra)
            back, _ = wil.read_record(path)
        except Exception:  # noqa: BLE001 - not written, or its fsync did not complete = unverified
            logger.exception("IBKR write interlock: HELD not saved at shutdown")
            return SHUTDOWN_HELD_WRITE_FAILED, _CAUSE_WRITE
        if isinstance(wrote, dict) and back == wrote:
            return SHUTDOWN_HELD, None
        return SHUTDOWN_HELD_WRITE_FAILED, _CAUSE_WRITE

    def _retire(self) -> tuple[str, str | None]:
        """Commit C, the outcome table (Risk C6, lead/Risk C9 final, Risk R1-R8). Rows are
        checked top to bottom; the first match wins. "Armed" = this process ever armed its own
        RUNNING record (``_armed_once``, sticky). "A-w latch" = the all-writes latch is set
        (``_all_writes_latch``), armed or not. "W8" = the sell-evidence latch write failed
        (``_latch_failed``). "Own hold" = the exact record this process's own CAS returned and
        read back equal (``_own_hold_rec``), NEVER how the file looks now. "Owed" = a probe BUY
        frame was handed, or armed and an in-process hold. Close NEVER calls
        wil.hold_all_writes and never adds all_writes / operator_hold / held_from (R5); a CAS
        carries them only when already on disk (wil._cas_fields). A success outcome needs THIS
        close's own CAS returning a record and its exact read-back.

        | state at close                                      | disk action                       | outcome            | exit |
        | outer bound expired (``_close_join_timed_out``)     | none                              | held_write_failed  | 75   |
        | a-w latch, file != own all-writes hold (missing,    | none: RUNNING / CLEARED / any     | held_write_failed  | 75   |
        |   corrupt, unreadable, foreign, saved by another    |   file left exactly as it is; no  |   (cause: a-w hold |      |
        |   writer, changed, looks HELD after an unconfirmed  |   proof-record hold, no burn, no  |   not confirmed as |      |
        |   write; post-probe, proof in flight, a CLEARED     |   upgrade                         |   own saved)       |      |
        |   candidate and never armed included)               |                                   |                    |      |
        | a-w latch, file == own HELD a-w hold                | ONE CAS -> HELD retired=True      | held               | 0    |
        | a-w latch, file == own FAULT a-w hold               | ONE CAS -> FAULT retired=True,    | held               | 0    |
        |   (sell-evidence fault kept)                        |   its why kept, fields carried    |                    |      |
        | W8, no a-w latch, any process (armed or not, proof  | none: a stamped proof record /    | held_write_failed  | 75   |
        |   in flight or a CLEARED candidate included)        |   CLEARED candidate left as it is |   (cause: sell     |      |
        |                                                     |                                   |   evidence unsaved)|      |
        | a hold this process needed was never saved (a       | none (a stamped proof record left | held_write_failed  | 75   |
        |   failed admission / transport-failure HELD / boot  |   as it is)                       |                    |      |
        |   / FAULT / dispatch write; K3: a post-probe loss   |                                   |                    |      |
        |   not written or not read back exact; S1: any own  |                                   |                    |      |
        |   in-session hold CAS whose read-back is inexact;   |                                   |                    |      |
        |   R3: an owed FAULT whose own record was unreadable,|                                   |                    |      |
        |   changed or not written)                           |                                   |                    |      |
        | start proof in flight                               | CAS proof record -> HELD          | held / h_w_failed  | 0/75 |
        |   (R2: ONE authoritative read-back; a failed first  |                                   |                    |      |
        |   read-back is never upgraded by a later read)      |                                   |                    |      |
        | owed, no path / missing / corrupt / unreadable /    | none (foreign files untouched)    | held_write_failed  | 75   |
        |   foreign / changed record                          |                                   |                    |      |
        | owed, probe handed, own RUNNING or own hold record  | ONE CAS -> HELD retired=True,     | held               | 0    |
        |                                                     |   post_probe                      |                    |      |
        | owed, probe handed, own FAULT (S1 c/d)              | ONE CAS -> FAULT retired=True,    | held               | 0    |
        |                                                     |   its why kept, post_probe stamps |                    |      |
        |                                                     |   (cached: originating prior kept)|                    |      |
        | owed, ordinary in-process hold only, own RUNNING    | ONE CAS -> plain HELD retired     | held               | 0    |
        |                                                     |   (the generic ordinary-hold why) |                    |      |
        | owed, ordinary in-process hold only, own cached     | ONE CAS -> HELD retired: its      | held               | 0    |
        |   HELD (S1: re-proof failure / its cancellation /   |   exact original why and its      |                    |      |
        |   transport failure, exact read-back) (K8)          |   originating prior kept;         |                    |      |
        |                                                     |   proof_started / a-w carried     |                    |      |
        | owed, ordinary in-process hold only, own FAULT (S1) | ONE CAS -> FAULT retired, its why | held               | 0    |
        |                                                     |   and carried provenance kept;    |                    |      |
        |                                                     |   cached: originating prior kept  |                    |      |
        |   ... any CAS above: CAS / fsync / read-back fails  | (as far as it got)                | held_write_failed  | 75   |
        | armed, nothing owed, not own RUNNING                | none                              | held_write_failed  | 75   |
        | armed, nothing owed, own RUNNING                    | CAS -> CLEAN                      | clean              | 0    |
        |   ... CAS / fsync / read-back fails (logged)        | (as far as it got)                | clean_write_failed | 0    |
        | never armed, exact CLEARED pre-proof candidate      | CAS -> HELD bootstrap_burned      | held / h_w_failed  | 0/75 |
        | never armed, candidate changed / unreadable         | none                              | unchanged          | 0    |
        | never armed, nothing owed or unsaved                | none                              | unchanged          | 0    |

        "Own" for an in-session hold is ONLY ``_own_hold_rec``, set by ``_note_own_hold`` after
        an own CAS and an exact read-back (S1 a); the file at close must equal it exactly (S1 b).
        A cache never creates "owed": owed needs a handed probe or ``_armed_once`` (S1 g).
        Risk K8: retiring a cached own hold keeps its ``prior`` exactly (absent if it had none);
        a cached HELD keeps its exact why outside the post-probe branch, whose HELD gets the
        approved post-probe close text. Risk K7: once close began nothing new is admitted
        (``_refuse_after_close_began``); after the decision ``_latch_all_writes`` pages nothing.

        A held outcome classifies the disk retirement only: an unverified all-writes receipt
        stays unverified (no "verified" page, no staffed text, no readiness)."""
        path = wil.interlock_path(self.orders)
        if self._all_writes_latch is not None:
            # Risk R5a/b: the all-writes receipt row, FIRST, armed or not. Evidence of "saved" is
            # ONLY this process's own exact written-and-read-back record (``_own_hold_rec``),
            # never how the file looks now. Otherwise no write at all (R5, R5c): no proof-record
            # hold, no burn, the record left exactly as it is; never wil.hold_all_writes
            self._bootstrap_pending = None                                 # never completes now
            try:
                cur = wil.read_record(path)[0] if path is not None else None
            except Exception:  # noqa: BLE001
                cur = None
            mine = self._own_hold_rec
            if not (isinstance(cur, dict) and isinstance(mine, dict) and cur == mine and cur.get("all_writes")
                    and cur.get("state") in (wil.HELD, wil.FAULT)):
                return SHUTDOWN_HELD_WRITE_FAILED, _CAUSE_AW_UNSAVED
            if self._hold_unsaved or self.__dict__.get("_fault_unsaved"):
                # Risk T3 / Security T3: a verified all-writes record never turns an unsaved
                # FAULT or hold (either order) into a retirement: no write (the all-writes
                # record stays intact, unretired), 75; the W8 latch keeps its own cause
                return SHUTDOWN_HELD_WRITE_FAILED, (_CAUSE_SELL_UNSAVED if self._latch_failed
                                                    else _CAUSE_HOLD_UNSAVED)
            self._interlock_hold = self._interlock_hold or "the client is closing while held"
            # Risk R2: a FAULT keeps its state AND its fault provenance (why; held_from and
            # operator_hold are carried by wil._cas_fields)
            why = (str(cur.get("why") or "") if cur.get("state") == wil.FAULT else "") or \
                "closed with the all-writes hold saved and read back by this process"
            out = self._retire_held(path, cur, why, keep_state=True)
            self._interlock_armed = False
            return out
        if self._latch_failed:
            # Risk R5d / R8: the W8 sell-evidence latch failed (no all-writes latch), in ANY
            # process: conservative, no write (a stamped proof record or CLEARED candidate is
            # left exactly as it is), its own closed cause
            self._bootstrap_pending = None                                 # never completes now
            return SHUTDOWN_HELD_WRITE_FAILED, _CAUSE_SELL_UNSAVED
        if self._hold_unsaved:
            # Risk R8: ahead of proof in flight; the stamped proof record is not touched
            self._bootstrap_pending = None                                 # never completes now
            return SHUTDOWN_HELD_WRITE_FAILED, _CAUSE_HOLD_UNSAVED
        if self._bootstrap_pending is not None and self._proof_begun:     # risk da1 (1)
            wrote = self._hold_after_dispatch("the client closed while its start proof was in flight")
            # Risk R2: ONE authoritative read-back, _note_own_hold's inside _hold_after_dispatch;
            # failed first evidence (the sticky _hold_unsaved) is never upgraded by a later read
            ok = not self._hold_unsaved and isinstance(wrote, dict) and self._own_hold_rec == wrote
            return (SHUTDOWN_HELD, None) if ok else (SHUTDOWN_HELD_WRITE_FAILED, _CAUSE_WRITE)
        if self._rearm_seen is not None and path is not None and not self._interlock_armed:
            # Security on b3ed837 (3): the bot closed before its re-arm reached RUNNING: the
            # token it loaded is spent now (HELD, all writes: wil._cas_fields), never left usable
            self._rearm_pending = None
            try:
                cur = wil.read_record(path)[0]
            except Exception:  # noqa: BLE001 - unreadable: never touched
                cur = None
            if isinstance(cur, dict) and cur.get("state") == wil.REARMED \
                    and (cur.get("rearm") or {}).get("token_id") == self._rearm_seen:
                return self._retire_held(path, cur, "the bot closed before its re-arm re-proof finished: the "
                                         "token is spent; re-arm again")
        pending, self._bootstrap_pending = self._bootstrap_pending, None   # never completes now
        owed = self._probe_sent or (self.__dict__.get("_armed_once", False) and self._interlock_hold is not None)
        if owed or self._interlock_armed:
            try:
                cur = wil.read_record(path)[0] if path is not None else None
            except Exception:  # noqa: BLE001 - unreadable = no evidence; never touched
                cur = None
            own = isinstance(cur, dict) and (
                (cur.get("state") == wil.RUNNING and self._interlock_nonce is not None
                 and cur.get("nonce") == self._interlock_nonce)
                or (self._own_hold_rec is not None and cur == self._own_hold_rec))
            if not own:
                return SHUTDOWN_HELD_WRITE_FAILED, _CAUSE_NO_EVIDENCE
            if not owed and cur.get("rearm_origin"):
                # Security on b3ed837 (2): a re-armed run never retires to CLEAN (a CLEAN
                # start with positions would fail into a plain HELD): the all-writes hold the
                # re-arm cleared for this one run is restored (the next run re-arms again)
                self._interlock_hold = "the client is closing"
                out = self._retire_held(path, cur, "a re-armed run closed: the all-writes hold is back; re-arm "
                                        "again (clear-all-writes-hold) for the next run", **_rearm_restore(cur))
                self._interlock_armed = False
                return out
            if not owed:
                self._interlock_hold = "the client is closing"
                try:
                    wrote = self._owner_cas(path, cur["nonce"], wil.CLEAN, expect=wil.RUNNING)
                    back, _ = wil.read_record(path)
                except Exception:  # noqa: BLE001 - never a success outcome
                    logger.exception("IBKR write interlock not set clean on close")
                    return SHUTDOWN_CLEAN_WRITE_FAILED, None
                self._interlock_armed = False
                if not (isinstance(wrote, dict) and back == wrote):
                    logger.error("IBKR write interlock: clean on close not confirmed by its read-back")
                    return SHUTDOWN_CLEAN_WRITE_FAILED, None
                return SHUTDOWN_CLEAN, None
            extra: dict[str, Any] = {}
            if self._probe_sent:
                # lead RULING (4 Dec, B2): an epoch in which a probe BUY frame was ever handed
                # closes HELD (post-probe), NEVER clean, proven or not. risk on df08ece (5):
                # nothing is re-read at close, so an earlier good proof is only HISTORICAL
                hist = (self._probe_last_proof is True and self._all_writes_latch is None
                        and self._post_probe_hold is None and self._probe_last_proof_at is not None)
                note = (f"last stop proof at {self._probe_last_proof_at[0]} on generation "
                        f"{self._probe_last_proof_at[1]}: historical, not currently proved" if hist
                        else "no current or historical stop proof")
                why = f"post-probe close: every bot write held ({note})"
                extra.update(post_probe=True, post_probe_proof="historical" if hist else "unproved",
                             post_probe_proof_current=False)
                self._post_probe_hold = self._post_probe_hold or "the client closed after the probe"
            else:
                why = "closed while bot writes were held in this process (an ordinary in-process hold)"
            self._interlock_hold = self._interlock_hold or "the client is closing while held"
            # S1 (c): a FAULT is never downgraded: state FAULT and its original why kept on
            # disk (its carried provenance via wil._cas_fields); post-probe stamps added (d).
            # Risk K8: a verified own cached HELD keeps its exact original why outside the
            # post-probe branch, and any own cached hold keeps its originating ``prior``
            cached = self._own_hold_rec is not None and cur == self._own_hold_rec \
                and cur.get("state") in (wil.HELD, wil.FAULT)
            if cur.get("state") == wil.FAULT or (cached and not self._probe_sent):
                why = str(cur.get("why") or "") or why
            if cur.get("rearm_origin"):         # Security on b3ed837 (2): as above, all writes
                extra.update(_rearm_restore(cur))
            out = self._retire_held(path, cur, why, keep_state=True, keep_prior=cached, **extra)
            self._interlock_armed = False
            return out
        if pending is not None and pending.get("state") == wil.CLEARED and pending.get("proof_started") is None \
                and path is not None:
            # Risk 4 Dec / C2: bootstrap burn on an intentional pre-proof shutdown, strictly the
            # exact candidate this process read (nonce + state + epoch + provenance unchanged)
            cur, _ = wil.read_record(path)
            if (cur is None or cur.get("nonce") != pending.get("nonce") or cur.get("state") != wil.CLEARED
                    or any(cur.get(k) != pending.get(k) for k in wil.IMMUTABLE)):
                return SHUTDOWN_UNCHANGED, None
            return self._retire_held(path, cur, "retired before its start proof (intentional shutdown): the "
                                     "bootstrap clear is spent; a new dress clear is needed", bootstrap_burned=True)
        return SHUTDOWN_UNCHANGED, None

    @property
    def ready(self) -> bool:
        return self.session.ready

    @property
    def status_reason(self) -> str | None:
        return self.session.status_reason

    @property
    def writable(self) -> bool:
        return self.session.writable

    @property
    def exits_writable(self) -> bool:
        """Risk-reducing writes (own exits, protective stops, own cancels) allowed: true
        also while the gateway health markers are stale/missing after being valid on this
        connection (lead ruling)."""
        return self.session.exits_writable

    @property
    def write_reason(self) -> str | None:
        return self.session.write_reason

    @property
    def connection_generation(self) -> int:
        return self.session.connection_generation

    @property
    def reconciled_generation(self) -> int:
        return self.session.reconciled_generation

    # ---- Stage 2 item 5: the reconnect / restart reconcile gate (stock_agent/ibkr/reconcile_gate.py)
    def _gate_args(self) -> tuple[int, bool]:
        s = self.session
        return s.connection_generation, s.reconciled_generation == s.connection_generation and s.connected()

    def reconcile_freeze_reason(self) -> str | None:
        """None only when the current generation's fresh broker reads agreed with the store
        AND the account stream the entry path depends on is live on this connection (risk on
        1101: after a data-lost restore the client reconnects; until the new connection's
        initial batch, AccountReady, TradingType-S and an advancing heartbeat are proven,
        new entries stay frozen). Exits are not gated here."""
        why = self._reconcile_gate.freeze_reason(*self._gate_args())
        if why is None:
            try:
                live = self.stream.reason()
            except Exception as e:  # noqa: BLE001 - unproven = frozen
                live = f"the account stream check failed ({type(e).__name__})"
            if live:
                why = f"new entries frozen: the account subscription is not live on this connection ({live})"
        return why

    def order_state_unknown_reason(self) -> str | None:
        """None once the current generation was evaluated on complete reads (exits and stop
        changes may go even while a known mismatch holds new entries)."""
        return self._reconcile_gate.unknown_reason(*self._gate_args())

    def reconcile_symbol_block(self, symbol: str, con_id: int = 0) -> str | None:
        """Lead ruling C3: a symbol whose recorded bracket has no broker evidence waits for
        the next New York day (never re-sent, reservation kept)."""
        return self._reconcile_gate.symbol_block(symbol)

    def _reconcile(self, gen: int, opens: list[Any] | None, completed: list[Any] | None,
                   execs: list[Any] | None, positions: list[Any] | None) -> bool:
        """Evaluate this generation's fresh reads against the store. Never sends anything."""
        snap = Snapshot(gen, str(self.account or ""), opens, completed, execs, positions)
        gen_execs = self._gen_execs          # Risk S1 on 25c56c4: resync's own result, for its own reconcile only

        def protection(row: Any, *a: Any, **k: Any) -> Any:
            # the same call as the equity engineer's _group_protection (open_intent included),
            # so the gate and the entry path cannot disagree; a bad row is UNKNOWN
            try:
                proof = self._parent_proof(row, bracket.find_leg(list(a[0]), row["parent_id"],
                                                                 int(self.settings.client_id)))
            except bracket.Ambiguous:
                proof = None
            except Exception as e:  # noqa: BLE001 - unproven = UNKNOWN
                proof = f"the parent's provenance could not be checked ({type(e).__name__})"
            # Risk stop-ship (c): the reconnect read proves a working stop the same way
            # (its fresh open rows, their raw wire copies, this connection's raw statuses)
            wire = getattr(opens, "wire", None) if getattr(opens, "gen", None) == gen else None
            return bracket.protection(bracket.BracketGroup.from_row(row), *a, **k,
                                      open_intent=self._bracket_open_intent(row),
                                      account=str(self.account or ""), client_id=int(self.settings.client_id),
                                      parent_proof=proof, fresh_open=list(opens or ()),
                                      wire=wire, status_rx=self._status_rx_now(),
                                      detached_proof=self._detached_gate(row, a[0], wire, execs=gen_execs))
        try:
            groups = list(self.orders.bracket_groups(open_only=True))
            day0 = datetime.combine(self.now().astimezone(_NY).date(), datetime.min.time(), tzinfo=_NY)
            fence_only = list(self.orders.fence_only_buys(day0.astimezone(timezone.utc)))
            oca = self.stage2_envelope().require_oca_echo
        except Exception as e:  # noqa: BLE001 - no store groups / envelope / check = unknown
            logger.warning("IBKR stage 2 reconcile inputs unavailable (%s): order state unknown", type(e).__name__)
            verdict = Verdict(ok=False, unknown=True,
                              reasons=["IBKR order state unknown: the bracket records or envelope are unreadable"])
        else:
            try:
                verdict = evaluate(snap, groups=groups, own=self._ours, protection=protection, require_oca_echo=oca,
                                   client_id=int(self.settings.client_id), fence_only=fence_only)
            except Exception as e:  # noqa: BLE001 - a failed check is unknown, never a pass
                logger.warning("IBKR stage 2 reconcile check failed (%s): order state unknown", type(e).__name__)
                verdict = Verdict(ok=False, unknown=True, reasons=["IBKR order state unknown: the reconcile check failed"])
        ok = self._reconcile_gate.apply(verdict, gen, lambda: self.session.connection_generation)
        if ok and self._takeover_basis is not None:
            self._take_over(gen, verdict)
        self._publish_gate("reconciled" if ok else "frozen")
        return ok

    GATE_HEARTBEAT_S = 10.0

    def _gate_fields(self) -> dict[str, Any]:
        s = self.session
        gen = s.connection_generation
        try:
            live = self.stream.reason()
        except Exception:  # noqa: BLE001
            live = "unreadable"
        return dict(writer=wil.owner_id(), nonce=self._interlock_nonce, epoch_id=self.orders.get_state(wil.EPOCH_KEY),
                    generation=gen, reconciled_generation=self._reconcile_gate._ok_gen,
                    connected=bool(s.connected()), upstream_lost=bool(s.upstream_lost),
                    klass=rg_freeze_class(self._reconcile_gate, gen, bool(s.connected()), live))

    def _gate_heartbeat(self) -> None:
        """The supervisor's idle pass (connected and reconciled, <= 5 s): at most every
        GATE_HEARTBEAT_S refresh the status row's heartbeat_at, only while positive and
        unchanged (reconcile_gate.heartbeat). No broker call; never gates; never raises."""
        try:
            if not self._stage2_on() or not self._interlock_armed or self._closing:
                return
            now = self.now()
            if self._gate_beat_at is not None and (now - self._gate_beat_at).total_seconds() < self.GATE_HEARTBEAT_S:
                return
            self._gate_beat_at = now
            rg_heartbeat(self.orders, at=now, **self._gate_fields())
        except Exception as e:  # noqa: BLE001 - evidence only
            logger.warning("IBKR stage 2 gate heartbeat not written (%s)", type(e).__name__)

    def _publish_gate_after_arm(self) -> None:
        """Lead 28 Dec (launch blocker): a process that arms on a generation whose reconcile
        already succeeded (the first resync runs before arming, when nothing is published)
        publishes that REAL positive result right after its "armed" row: only when a
        ReconcileGate.apply succeeded on exactly the armed generation and the state is
        positive now (the session reconciled this same generation, connected, no upstream
        loss, freeze class none), by this armed writer. Otherwise nothing: a later genuine
        positive state publishes (a reconcile, or the heartbeat's existing "positive state the
        row does not show yet" path)."""
        try:
            if not self._stage2_on() or not self._interlock_armed:
                return
            s = self.session
            f = self._gate_fields()
            if (f["generation"] == self._armed_gen == f["reconciled_generation"]
                    == s.connection_generation == s.reconciled_generation     # the session's own reconcile too
                    and f["connected"] and s.connected() and not f["upstream_lost"] and not s.upstream_lost
                    and f["klass"] == "none"):
                self._publish_gate("reconciled")
        except Exception as e:  # noqa: BLE001 - evidence only; the heartbeat path stays
            logger.warning("IBKR stage 2 gate status after arming not published (%s)", type(e).__name__)

    def _publish_gate(self, event: str) -> None:
        """Stage 2 only: the read-only status row + bounded event log a separate observer
        reads (reconcile_gate.read_status). Fixed words and integers; never blocks or raises."""
        try:
            if not self._stage2_on() or not self._interlock_armed:
                return            # never before this process owns the armed record (bootstrap adapter_state stays pristine)
            rg_publish(self.orders, event=event, at=self.now(), **self._gate_fields())
        except Exception as e:  # noqa: BLE001 - the status row is evidence only, never a gate
            logger.warning("IBKR stage 2 gate status not published (%s)", type(e).__name__)

    @property
    def is_paper(self) -> bool:
        """Truth from the gateway: False for a live account and before connect."""
        return bool(self.session.is_paper_account)

    @property
    def account_fingerprint(self) -> str | None:
        return self.session.account_fingerprint

    def health(self) -> dict[str, Any]:
        return self.session.health()

    def set_entry_pause(self, fn: Callable[[], str | None] | None) -> None:
        """Risk (final gate): fn() is the scheduler's CURRENT entry safety state (manual and
        configured pause, shutdown, ledger block, drawdown, ...), read synchronously after a
        probe's durable consume and immediately before its socket write; non-None refuses
        that opening write only (never an exit)."""
        self._entry_pause = fn

    def set_write_admission(self, fn: Callable[[], str | None] | None) -> None:
        """fn() is called synchronously right before any order message is sent; a
        non-None string refuses the write (scheduler admission recheck)."""
        self._admission = fn

    def set_write_block(self, key: str, reason: str | None) -> None:
        self.session.set_write_block(key, reason)

    def attach_options(self, options: Any) -> None:
        self.options = options

    @property
    def account(self) -> str:
        return self.session.account or ""

    # ------------------------------------------------------------ internals

    def _origin(self, order: Any) -> str:
        ref = getattr(order, "orderRef", "") or ""
        rec = self.orders.lookup(ref) if ref else None
        known = rec is not None and (not rec.perm_id or not order.permId or rec.perm_id == order.permId)
        return order_origin(order, our_client_id=self.settings.client_id, known_ref=known)

    def _in_account(self, order: Any) -> bool:
        acct = getattr(order, "account", "") or ""
        return not acct or acct == self.account

    def _refuse_after_close_began(self, what: str) -> None:
        """Risk K7: once aclose began (``_raw_off``, set first and synchronously), no new
        pacing admission and no new broker request or write: refused before the throttle and
        before any SDK call. No latch, no page (log only after the terminal decision)."""
        if self.__dict__.get("_raw_off"):
            raise BrokerError("guard", f"IBKR {what}: the client is closing; not sent", path=f"ibkr:{what}")

    async def _paced(self, what: str) -> None:
        """Risk R1 / SEC-R1 (K7): the client owns every pacing wait it starts. The frozen
        session throttle runs in an inner task, registered BEFORE the outer await and
        deregistered in ``finally``; aclose cancels every unfinished one synchronously
        (``_cancel_pacing_waiters``) before any yield, so a waiter never resumes into the
        bucket: no token, no token-clock advance and no clock-fault callback once close
        began (a task's cancellation is delivered at its next step, before any code after
        its await; a wake already queued included). Only a cancellation close itself issued
        to the inner task becomes the after-close refusal; a caller's own cancellation (one
        colliding with close included) or any other inner cancellation propagates. A token
        taken before close is never refunded; the outer caller is still refused after it.
        The inner task starts eagerly, so a read with a token available is unchanged."""
        self._refuse_after_close_began(what)
        waiters = self.__dict__.setdefault("_pacing_waiters", set())
        closed = self.__dict__.setdefault("_pacing_cancelled", set())
        # eager start: a token already available is taken synchronously (no extra loop hop,
        # the pre-R1 interleaving); a wait suspends inside and is registered before any yield
        t = asyncio.Task(self.session.throttle(), loop=asyncio.get_running_loop(), eager_start=True)
        waiters.add(t)
        try:
            await t
        except asyncio.CancelledError:
            me = asyncio.current_task()
            # Risk T1: only close's OWN cancel (tagged when it was the inner task's first and
            # only cancel request) is normalised; any other request, before or after close's,
            # leaves cancelling() > 1 or the task untagged and propagates as CancelledError
            if t in closed and t.cancelling() == 1 and not (me is not None and me.cancelling()):
                try:
                    self._refuse_after_close_began(what)
                except BrokerError as refused:
                    raise refused from None
            raise
        finally:
            waiters.discard(t)
            closed.discard(t)
        self._refuse_after_close_began(what)        # close began after the token was taken

    def _cancel_pacing_waiters(self) -> None:
        """Risk R1: run first in aclose, synchronously (no await): every unfinished pacing
        wait this client started is cancelled before it can acquire. Risk T1: a wait that
        already has a cancel request (independent, or close's own from an earlier aclose) is
        neither tagged nor cancelled again, so a repeated close relabels nothing."""
        closed = self.__dict__.setdefault("_pacing_cancelled", set())
        for t in list(self.__dict__.get("_pacing_waiters", ())):
            if not t.done() and not t.cancelling() and t.cancel():
                closed.add(t)

    async def _keyed_positions(self) -> Any:
        async with self._positions_lock:
            return await self._pos_request("reqPositions")

    async def _pos_request(self, what: str) -> Any:
        """LR7: every positions request (caller holds _positions_lock). The settle counts
        unless the request completed, sound and on one generation, with exactly the known
        positions, one event per row; only then is the snapshot the known positions."""
        self._last_positions = None
        self._positions_cut = None
        gen, got = self.session.connection_generation, None
        self._pos_flight = fl = set()
        try:
            got = await self._req(self.ib.reqPositionsAsync, what)
            return got
        finally:
            self._pos_flight = self._pos_skip = None
            snap = None
            try:                                 # lead: a settle that cannot read the answer counts
                if (isinstance(got, list) and gen == self.session.connection_generation
                        and _positions_unsound(got) is None):
                    snap = {k: v for k, v in map(self._pos_row, got)}
            except Exception:  # noqa: BLE001 - unreadable = not a sound snapshot
                snap = None
            if snap is None or None in snap.values():    # Risk Q3: an unreadable row clears too
                self._sig += 1
                self._pos_known = (-1, {})
            else:
                if snap != self._pos_known[1] or self._pos_known[0] != gen or set(snap) - fl:
                    self._sig += 1
                self._pos_known = (gen, snap)

    async def _keyed(self, lock: asyncio.Lock, aw_fn: Callable[[], Any], what: str) -> Any:
        """A request ib_async keys by a constant (one future per key per connection): one at
        a time on this client, so a second request never replaces the first one's future."""
        async with lock:
            return await self._req(aw_fn, what)

    async def _req(self, aw_fn: Callable[[], Any], what: str, *, refused_321: bool = False,
                   at_dispatch: Callable[[], None] | None = None) -> Any:
        await self._paced(what)
        if (gate := _DISPATCH_GATE.get()) is not None and gate[0] is asyncio.current_task():
            gate[1](what)    # review K2/M1: owner task only; after the key lock and pacing, before dispatch
        if at_dispatch is not None:
            at_dispatch()    # Risk on c30a336 (R1): synchronous, no await before the SDK call; may refuse
        try:
            aw = self._unless_321(aw_fn, what) if refused_321 else aw_fn()
            return await asyncio.wait_for(aw, timeout=self.settings.request_timeout)
        except BrokerError:
            raise
        except TimeoutError as e:
            raise BrokerError("timeout", f"IBKR {what} timed out", path=f"ibkr:{what}") from e
        except Exception as e:  # noqa: BLE001
            raise BrokerError("network", f"IBKR {what} failed: {exc_name(e)}", path=f"ibkr:{what}") from e

    async def _unless_321(self, aw_fn: Callable[[], Any], what: str) -> Any:
        """An order-information read the read-only Gateway refuses: it sends error 321 with
        reqId -1 and never ends the request (the SDK future is keyed by a constant, so it is
        never failed). A 321 while this read is in flight fails it at once, exactly as its
        timeout would (no answer, never "no orders"), instead of waiting request_timeout.
        R15: the listener is attached BEFORE the request is dispatched (ib_async sends it
        synchronously), and an observed 321 wins even when the SDK future is also ready."""
        loop = asyncio.get_running_loop()
        refused = loop.create_future()

        def on_error(req_id: Any, code: Any, *_rest: Any) -> None:
            if code == 321 and req_id == -1 and not refused.done():
                refused.set_result(None)
        ev = getattr(self.ib, "errorEvent", None)
        if ev is None:                 # no error stream to watch: the timeout alone bounds it
            return await aw_fn()
        ev += on_error
        main = None
        try:
            main = asyncio.ensure_future(aw_fn())          # dispatched with the listener on
            if not refused.done():
                await asyncio.wait({main, refused}, return_when=asyncio.FIRST_COMPLETED)
            if not refused.done() and main.done():
                return main.result()
            raise BrokerError("timeout", f"IBKR {what} refused (error 321, read-only API): no answer",
                              path=f"ibkr:{what}")
        finally:
            ev -= on_error
            refused.cancel()
            if main is not None and not main.done():
                main.cancel()

    def _install_raw_status(self, wrapper: Any) -> None:
        """N1: record each raw orderStatus callback before ib_async applies it."""
        orig = getattr(wrapper, "orderStatus", None)
        if orig is None or getattr(orig, "_sa_raw_owner", None) is self:
            return                 # another (closed) client's hook is chained, never trusted

        def hook(orderId, status, filled, remaining, avgFillPrice, permId, *rest, **kw):  # noqa: N803
            try:
                if getattr(self, "_raw_off", False):
                    return orig(orderId, status, filled, remaining, avgFillPrice, permId, *rest, **kw)
                cid = rest[2] if len(rest) > 2 else kw.get("clientId", 0)
                rec = {"status": str(status), "filled": filled, "remaining": remaining, "perm": int(permId or 0),
                       "client_id": int(cid or 0), "order_id": int(orderId or 0),
                       "gen": self.session.connection_generation}
                prev = (self._raw.get(("p", rec["perm"])) if rec["perm"] else None) \
                    or self._raw.get(("o", rec["client_id"], rec["order_id"]))
                if prev is None or {k: prev.get(k) for k in rec} != rec:   # identity/gen/status/cum
                    self._raw_epoch += 1          # W6: before the SDK applies it
                    self._inv_epoch += 1
                # W8: durable before the SDK sees it (an own unresolved SELL only)
                # W9a: the shape is validated against the reservation in the same durable write
                self._latch(perm=rec["perm"], client_id=rec["client_id"], order_id=rec["order_id"],
                            filled=_dec(filled), terminal=rec["status"] in _PROVEN_TERMINAL, status=rec["status"],
                            remaining=_dec(remaining))
                if rec["perm"]:
                    self._raw[("p", rec["perm"])] = rec
                if rec["order_id"]:
                    self._raw[("o", rec["client_id"], rec["order_id"])] = rec
                    pid = rest[0] if rest else kw.get("parentId")      # absent / not an int = None, never 0
                    self._raw_stop[(rec["client_id"], rec["order_id"])] = {
                        **rec, "parent_id": pid if type(pid) is int else None,
                        "why_held": str((rest[3] if len(rest) > 3 else kw.get("whyHeld", "")) or "")}
            except Exception:  # noqa: BLE001 - never break the SDK callback
                logger.exception("raw orderStatus record failed")
            return orig(orderId, status, filled, remaining, avgFillPrice, permId, *rest, **kw)

        hook._sa_raw = True  # type: ignore[attr-defined]
        hook._sa_raw_owner = self  # type: ignore[attr-defined]
        wrapper.orderStatus = hook

    def _install_raw_open(self, wrapper: Any) -> None:
        """Risk stop-ship (c): an immutable copy of each raw openOrder callback, taken before
        ib_async folds it onto a cached Trade (wrapper.openOrder keeps the cached status and
        ignores the wire OrderState.status for a known order)."""
        orig = getattr(wrapper, "openOrder", None)
        if orig is None or getattr(orig, "_sa_raw_owner", None) is self:
            return

        def hook(orderId, contract, order, orderState, *rest, **kw):  # noqa: N803
            try:
                self._raw_open_seq += 1
                self._raw_open_log.append(bracket.raw_open_row(orderId, contract, order, orderState,
                                                               seq=self._raw_open_seq,
                                                               gen=self.session.connection_generation))
                if len(self._raw_open_log) > 4000:        # bounded; a read keeps its own copy
                    del self._raw_open_log[:1000]
            except Exception:  # noqa: BLE001 - never break the SDK callback (a missing row = UNKNOWN)
                logger.exception("raw openOrder record failed")
            return orig(orderId, contract, order, orderState, *rest, **kw)

        hook._sa_raw_owner = self  # type: ignore[attr-defined]
        wrapper.openOrder = hook

    def _install_raw_exec(self, wrapper: Any) -> None:
        """Risk on d57e38f (Q2): an immutable copy of every raw execDetails row and end marker
        at the wrapper boundary, before ib_async drops a repeated execId or a row with no
        Trade (wrapper.execDetails: the event fires only for a live, new, trade-matched row).
        A live row (no pending request of that id) for the pinned account, or one with no
        account, moves ``_exec_seq``: it invalidates every executions proof taken before."""
        orig, end = getattr(wrapper, "execDetails", None), getattr(wrapper, "execDetailsEnd", None)
        if orig is None or end is None or getattr(orig, "_sa_raw_owner", None) is self:
            return

        def hook(reqId, contract, execution, *rest, **kw):  # noqa: N803
            try:
                live = reqId not in (getattr(wrapper, "_futures", None) or {})
                self._raw_exec_n += 1
                row = bracket.raw_exec_row(reqId, contract, execution, n=self._raw_exec_n, live=live,
                                           gen=self.session.connection_generation)
                self._raw_exec_log.append(row)
                if len(self._raw_exec_log) > 4000:
                    del self._raw_exec_log[:1000]
                if live and (not row["account"] or row["account"] == str(self.account or "")):
                    self._exec_seq += 1
            except Exception:  # noqa: BLE001 - never break the SDK callback; an unread row invalidates
                self._exec_seq += 1
                logger.exception("raw execDetails record failed")
            return orig(reqId, contract, execution, *rest, **kw)

        def hook_end(reqId, *rest, **kw):  # noqa: N803
            try:
                self._raw_exec_n += 1
                self._raw_exec_log.append({"end": True, "req": reqId, "n": self._raw_exec_n,
                                           "gen": self.session.connection_generation})
            except Exception:  # noqa: BLE001
                self._exec_seq += 1
                logger.exception("raw execDetailsEnd record failed")
            return end(reqId, *rest, **kw)

        hook._sa_raw_owner = self  # type: ignore[attr-defined]
        hook_end._sa_raw_owner = self  # type: ignore[attr-defined]
        wrapper.execDetails = hook
        wrapper.execDetailsEnd = hook_end
        self._exec_hooked = True

    async def _exec_proof(self, *, strict: bool = False) -> tuple[list[Any], dict[str, Any] | None, str | None]:
        """Risk on d57e38f (Q2): one completed reqExecutions taken as a proof (serialized):
        (the SDK fills, the proof or None, why not). The proof holds the request's own raw
        rows (exactly one end marker after the request started, every row of that request
        id, one generation throughout), the SDK result equal to them by execId, the
        monotonic completion time and the live-execution count at the start. The fills are
        journalled as before (strict: a journal failure raises)."""
        async with self._exec_proof_lock:
            gen, seq0, n0 = self.session.connection_generation, self._exec_seq, self._raw_exec_n
            start = float(self.session._mono())          # lead LR3: the 60 s run from the request's start
            fills = _strict_list(await self._req(self.ib.reqExecutionsAsync, "reqExecutions"), "reqExecutions")
            mono = float(self.session._mono())
            for fill in fills:
                self._journal(fill, strict=strict)
            if not getattr(self, "_exec_hooked", False):
                return list(fills), None, "the raw executions are not captured on this client"
            new = [r for r in self._raw_exec_log if r["n"] > n0]
            # Risk S1 on 25c56c4: every raw row from n0+1 through the CURRENT counter is held
            # (none evicted from the bounded log, none lost to a failed copy)
            if [r["n"] for r in new] != list(range(n0 + 1, self._raw_exec_n + 1)):
                return list(fills), None, "the executions request's raw rows are not contiguous (a row was evicted or lost)"
            ends = [r["req"] for r in new if r.get("end")]
            if len(ends) != 1:
                return list(fills), None, "the executions request's end is missing or ambiguous"
            rows = [r for r in new if not r.get("end") and not r["live"]]
            end_n = next(r["n"] for r in new if r.get("end"))
            if any(r["n"] > end_n for r in rows):
                return list(fills), None, "the executions request's end is not after all of its rows"
            try:
                sdk = sorted(str(f.execution.execId) for f in fills)
            except Exception:  # noqa: BLE001
                sdk = None
            if (any(r["req"] != ends[0] for r in rows) or any(r["gen"] != gen for r in new)
                    or self.session.connection_generation != gen or sdk != sorted(r["exec_id"] for r in rows)):
                return list(fills), None, "the executions request's raw rows do not match its answer"
            if not start <= mono:
                return list(fills), None, "the executions request's start and completion are unordered"
            return list(fills), {"state": "proved", "gen": gen, "start": start, "mono": mono, "seq": seq0,
                                 "rows": [dict(r) for r in rows]}, None

    def _exec_proof_gap(self, proof: Any) -> str | None:
        """Why an executions proof is not usable now (None: it is): this generation, no live
        execution since it started, at most EXEC_PROOF_MAX_AGE_S old (monotonic). Risk S1 on
        25c56c4: an explicit tri-state: None (not attempted), {"failed": why} (attempted and
        not proved) or the proof; only a proof is ever usable."""
        if not isinstance(proof, dict):
            return "no completed executions request on this connection"
        if "failed" in proof:
            return f"this read's executions request did not prove its rows ({_safe_reason(str(proof['failed']))})"
        if proof.get("gen") != self.session.connection_generation:
            return "no completed executions request on this connection"
        if proof.get("seq") != self._exec_seq:
            return "an execution arrived after this connection's executions request"
        try:
            start, done, now = float(proof["start"]), float(proof["mono"]), float(self.session._mono())
        except (KeyError, TypeError, ValueError):
            return "the executions request's start or completion time is unreadable"
        if not start <= done <= now:
            return "the executions request's start and completion are unordered"
        age = now - start                    # lead LR3: measured from before the request was sent
        if not 0 <= age <= EXEC_PROOF_MAX_AGE_S:
            return "the executions request is older than its 60 s limit"
        return None

    def _status_rx_now(self) -> dict[tuple[int, int], dict[str, Any]]:
        """The raw orderStatus records received on the current connection (copies)."""
        gen = self.session.connection_generation
        return {k: dict(v) for k, v in self._raw_stop.items() if v.get("gen") == gen}

    def _latch(self, **kw: Any) -> dict[str, Any] | None:
        """W8: record exact broker cumulative evidence durably. W8b-2: while rolled back it
        stays in the store's write-ahead file (held). W8g: a failure holds every automatic
        SELL release (critical alert); the write-ahead file is replayed before any proof.
        W8d: a re-opened (re-blocked) released SELL raises a critical alert."""
        try:
            got = self.orders.latch_sell_cum(at=datetime.now(timezone.utc), **kw)
        except LatchDeferred:
            return None
        except Exception as e:  # noqa: BLE001 - never break a callback; fail closed
            if not self._latch_failed:
                logger.exception("IBKR sell cumulative latch write failed: %s", e)
                self.session._say("critical", "IBKR: sell evidence not saved",
                                  f"The durable sell fill-count record could not be written ({type(e).__name__}). "
                                  "No own SELL reservation is released automatically. Do not assume a restart "
                                  "fixes it: check the orders DB and the order at IBKR and escalate.",
                                  "sell-latch-failed")
            self._latch_failed = True
            if isinstance(e, LatchWalFailed):     # the evidence itself may be lost (risk (b))
                self._interlock_fault(f"sell evidence write failed ({exc_name(e.__cause__ or e)})")
            return None
        if got and got.get("unsafe"):
            why = (f"IBKR reported {got['ref']} {got['unsafe']}: an invalid terminal record (sticky; never "
                   "released automatically)")
            self._unsafe_sells[got["ref"]] = why
            self._proof_note[got["ref"]] = why
        if got and got.get("reblocked"):
            self.session._say("critical", f"IBKR: released SELL {got['ref']} reported different fills",
                              f"IBKR reported a different cumulative for {got['ref']} after it was released. New "
                              "SELLs of that contract are blocked again; check the order and the position at IBKR "
                              "and escalate to the owner.", f"sell-reblocked:{got['ref']}")
        return got

    @property
    def post_probe_held(self) -> str | None:
        """Risk R1: why every write is held after a post-probe connection loss (else None)."""
        self._post_probe_lost()
        return self._post_probe_hold

    def post_probe_hold_page(self) -> str | None:
        """Risk on B7 (scheduler monitor page): the post-probe hold with the strict tri-state
        receipt: the verified text only on an exactly-True read-back by this process (the
        post-probe HELD or the all-writes latch), else the UNVERIFIED text. None when no hold."""
        why = self._post_probe_hold
        if not why:
            return None
        try:
            verified = self._post_probe_verified is True or self.durable_hold_verified() is True
        except Exception:  # noqa: BLE001 - unknown = unverified
            verified = False
        return self._hold_receipt(_page_safe(why, _PAGE_REASON_MAX, default=_HELD_DEFAULT), verified)

    @property
    def post_probe_hold_reason(self) -> str | None:
        """The post-probe hold, read without side effects (the scheduler's monitor)."""
        return self._post_probe_hold

    def probe_event_mark(self) -> int:
        """Risk (c) / tester q4 on 3179d2b: moves on every CHANGE the stop proof depends on: the
        connection generation, an order whose state changed, a raw status change, an
        execution, a contract's fill or correction, and an unsolicited or unexplained position
        or portfolio change. A request's own echoes of unchanged rows do not move it (the real
        SDK emits openOrder / position events for every row it returns), so the engine can
        compare it across a proof. Every component only grows, so the sum moves whenever any
        one does."""
        return int(self.session.connection_generation + int(getattr(self, "_inv_epoch", 0))
                   + int(getattr(self, "_raw_epoch", 0)) + sum(self._con_epoch.values())
                   + sum(self._pos_epoch.values()) + self._pos_unknown)

    def coverage_epoch(self) -> str | None:
        """Risk R1: the connection a strict stop proof is valid on (a random 128-bit nonce of
        this client object, never reused across processes, + the generation).
        A proof stored on another epoch is no proof (a reconnect re-verifies, read-only)."""
        return f"{self._epoch_nonce}:{self.session.connection_generation}"   # risk on 3179d2b (6)

    def _hook_gaps(self) -> str | None:
        """Lead R4: every IB event the proofs rely on, present on the CURRENT IB object with
        this client's (or, for errorEvent / disconnectedEvent, the session's) handler
        attached. Anything missing = no arm, held, critical page."""
        missing = []
        hooks = [(n, self._on_signal) for n in INVENTORY_EVENTS] + [
            ("errorEvent", getattr(self.session, "_on_error", None)),
            ("disconnectedEvent", getattr(self.session, "_on_disconnected", None))]
        for name, handler in hooks:
            try:
                ev = getattr(self.ib, name, None)
                if ev is None or handler is None or not _attached(ev, handler):
                    missing.append(name)
            except Exception:  # noqa: BLE001 - unknown = missing
                missing.append(name)
        if self._wire_required():
            try:
                conn = getattr(getattr(self.ib, "client", None), "conn", None)
                if self._wire_send is None or getattr(conn, "sendMsg", None) is not self._wire_send:
                    missing.append("client.conn.sendMsg (the wire fence)")
                if pin := sdk_pin_why():                      # the exact-frame renderer's SDK
                    missing.append(pin)
            except Exception:  # noqa: BLE001 - unknown = missing
                missing.append("client.conn.sendMsg (the wire fence)")
        return ("the IB API object lacks or did not attach the events the proofs rely on: " + ", ".join(missing)
                if missing else None)

    def _wire_required(self) -> bool:
        """A real ib_async IB must carry the wire fence (pinned ib_async 2.1.0); a missing or
        replaced byte sink is a hook gap (held). Test doubles carry the call-site fence only."""
        mod = type(self.ib).__module__ or ""
        if mod == "ib_async" or mod.startswith("ib_async."):
            return True
        try:                       # lead (d): a subclass or wrapper of the real SDK is real too
            from ib_async import IB as _IB
            from ib_async.client import Client as _Cl
        except Exception:  # noqa: BLE001 - no SDK installed: only test doubles exist
            return False
        return isinstance(self.ib, _IB) or isinstance(getattr(self.ib, "client", None), _Cl)

    # ------------------------------------------------------------ hold-all-writes fence
    def _fence_why(self, *, own_cancel: bool = False) -> tuple[str | None, bool]:
        """Risk pre-ruling on the hold design: the one admission of an order-affecting
        handoff, called under the write mutex, no await. (why, latch): in-memory latch and
        holds first, then the durable record re-read now: this process's own RUNNING record
        without the all-writes subtype, or refused. No own-cancel exemption."""
        if self._all_writes_latch is not None:
            return self._all_writes_latch, False
        if self._post_probe_hold is not None:
            return self._post_probe_hold, False
        path = wil.interlock_path(self.orders)
        # Risk R3 / T2 / T4: a FAULT this process owed and did not save is sticky and runs
        # ahead of EVERY allow below (the no-path one included): no own-cancel exemption and
        # no new write, with or without an interlock path. Refusals ahead of it (the all-writes
        # record with its latch=True first) keep their precedence
        unsaved = bool(self.__dict__.get("_fault_unsaved"))
        unsaved_why = "a write-interlock fault this process owes was not saved"
        if own_cancel:
            # lead scope ruling on bca40e6: outside the explicit all-writes latch and the
            # post-probe states, the bot's own exact cancel keeps its earlier exemption from
            # an ordinary HELD (its own gates, _final_admission, still apply)
            # risk on 39a8d78 (iv): only a record that POSITIVELY proves an ordinary state
            # passes: readable and complete, no all-writes / post-probe / start-proof subtype,
            # and either an ordinary HELD or this process's own RUNNING record. Missing,
            # corrupt, unreadable (an unreadable former all-writes hold too), FAULT, BOOTSTRAP,
            # CLEAN, CLEARED or a foreign RUNNING record = refused.
            if path is None:
                return (f"own cancel refused: {unsaved_why}", False) if unsaved else (None, False)
            rec, rwhy = wil.read_record(path)
            self._fence_rec = rec
            if rec is None:
                return f"own cancel refused: {rwhy or 'the write interlock record is unreadable'}", False
            if wil.all_writes_held(rec):
                return wil.read_state(path)[1] or "the write interlock holds every write", True
            if rec.get("post_probe"):
                return wil.read_state(path)[1] or "the write interlock holds every write after the probe", False
            if rec.get("proof_started") is not None:
                return "own cancel refused: an interrupted start proof is not an ordinary hold", False
            if unsaved:
                return f"own cancel refused: {unsaved_why}", False
            if rec.get("bootstrap_burned"):
                # Risk K1: a burned bootstrap clear was CLEARED (own cancel refused) before close
                # burned it; the burn never opens a cancel that was refused before
                return "own cancel refused: a spent bootstrap clear is not an ordinary hold", False
            if rec["state"] == wil.HELD or (rec["state"] == wil.RUNNING and self._interlock_nonce is not None
                                            and rec["nonce"] == self._interlock_nonce):
                return None, False
            return f"own cancel refused: the write interlock is {rec['state']}, not an ordinary hold", False
        if self._interlock_hold:
            return self._interlock_hold, False
        if path is None:
            return (unsaved_why, False) if unsaved else (None, False)
        rec, why = wil.read_record(path)
        self._fence_rec = rec
        if rec is None:
            return why or "the write interlock record is unreadable", False
        if wil.all_writes_held(rec):
            return wil.read_state(path)[1] or "the write interlock holds every write", True
        if unsaved:
            return unsaved_why, False
        if not (self._interlock_armed and rec["state"] == wil.RUNNING and rec["nonce"] == self._interlock_nonce):
            return "the write interlock record is not this process's own running record", False
        return None, False

    def _rearm_wire_veto(self, op: str, *, log: bool = True) -> str | None:
        """Risk on c30a336 (R3) / lead ruling on 706a020 (R12, Option X): a re-armed run NEVER
        sends a broker write, for the life of the process: no SELL, no stop cancel, resize or
        modify, no reducing replace or raw order, no cancel of working entries, no option
        close, before or after the attended release of rearm_admission, with or without any
        Stage 2 grant. The recovery night is the read-only first-entry confirmation and the
        attended release only; the first write-capable session is a later ordinary run.
        Checked on the common fenced path under the write mutex, at the socket gate, in the
        desk's write vetoes and at the final socket sink. The native GTC stop stays at the
        broker untouched and executes there if triggered. Nothing is stored that could open
        it; a ``log=False`` call is a pure probe. A refused attempt (``log=True``) is logged
        and counted in memory (``_rearm_refusals``, the hook for the run's end record), not
        latched or paged."""
        rec = self.__dict__.get("_fence_rec")
        rearmed = self.__dict__.get("_armed_from") == wil.REARMED or (
            isinstance(rec, dict) and rec.get("rearm_origin") is not None)
        if not rearmed:
            return None
        if (g := self._rearm_conn_gap()) is not None:
            why = f"a re-armed run sends no broker write: {g}"          # Risk on 59d1076 (R8)
        elif not self.__dict__.get("_rearm_released") or "rearm_admission" in self.session.entry_blocks:
            why = "a re-armed run sends no broker write (exits, stops and cancels included) before the attended release"
        else:
            why = ("a re-armed run sends no broker write, after the attended release too and with any grant "
                   "(the recovery run is confirmation and release only; writes wait for a later ordinary run)")
        if log:
            self._rearm_refusals = int(self.__dict__.get("_rearm_refusals") or 0) + 1
            logger.warning("IBKR %s refused: %s; the native stop stays at the broker", op, why)
        return why

    def _rearm_conn_gap(self) -> str | None:
        """Risk on 59d1076 (R8): a re-armed run is bound to the connection (generation and
        transport) its re-proof ran on, recorded once and never rewritten. Any reconnect
        voids it: the read-only confirmation and the release refuse (the run's writes are
        refused regardless, R12); a fresh attended re-arm is the only way on."""
        if self.__dict__.get("_armed_from") != wil.REARMED:
            return None
        conn0 = self.__dict__.get("_rearm_conn0")
        if conn0 is None or (self.session.connection_generation, self.session.transport_seq) != conn0:
            return "the connection changed since the re-arm re-proof (this re-armed run is void; a fresh re-arm)"
        return None

    def _rearm_first_gap(self, inv: dict[str, Any]) -> str | None:
        """Risk on c30a336 (R2 d), read only: the release matches the ORIGINAL first entry,
        not merely "a checkpoint exists and is settled". The checkpoint's ref is the
        first-flagged reservation made before this re-arm was issued, filled its exact
        quantity and settled; its durable settlement evidence is attributed (operator,
        confirm-request nonce claimed in s2_confirm for this ref, PROTECTED) and agrees with
        the reservation (status, size, symbol, contract) and with exactly one first_settled
        audit row; the re-armed inventory holds exactly that contract at that size."""
        try:
            first = self.orders.s2_first_record()
        except Exception as e:  # noqa: BLE001 - unreadable = unproven
            return f"the first-entry checkpoint is unreadable ({type(e).__name__})"
        if not first or first.get("settled_at") is None or not isinstance(first.get("evidence"), dict):
            return "the original first entry is not durably settled"
        ref, ev = first["ref"], first["evidence"]
        res = self.orders.s2_reservation(ref)
        issued = wil._parse_at(self.__dict__.get("_rearm_issued_at"))
        if res is None or not res.get("first") or issued is None:
            return "the first entry's original reservation is missing"
        try:
            at = datetime.fromisoformat(str(res["at"]))
            filled, qty = Decimal(str(res["filled_qty"])), Decimal(str(res["qty"]))
            if at.tzinfo is None or at >= issued:
                return "the first entry's reservation is not the original one (made after the re-arm)"
            if (res["released_at"] is None or res["status"] not in ("Filled", "FilledUnseen")
                    or filled <= 0 or filled != qty):
                return "the original reservation did not settle its exact filled quantity"
            if (ev.get("status") != str(res["status"]) or Decimal(ev.get("filled_qty", "x")) != filled
                    or ev.get("symbol") != str(res["symbol"]) or ev.get("protection") != bracket.Protection.PROTECTED.value
                    or Decimal(ev.get("stop_remaining", "x")) != filled or Decimal(ev.get("position", "x")) != filled
                    or (int(res["con_id"] or 0) and int(ev.get("con_id") or 0) != int(res["con_id"]))):
                return "the settlement evidence does not match the original reservation"
            if not str(ev.get("by") or "").strip() or not any(
                    c["nonce"] == ev.get("nonce") and c["by"] == ev.get("by") for c in first["confirms"]):
                return "the settlement evidence is not attributed to an audited confirm request"
            if [r["detail"] for r in first["settled_log"]] != [ev]:
                return "the first_settled audit does not match the settlement evidence exactly once"
            con = int(res["con_id"] or 0) or int(ev.get("con_id") or 0)
            held = [p for p in inv.get("positions") or [] if int(p.get("con_id") or 0) == con]
            if len(held) != 1 or Decimal(str(held[0].get("qty"))) != filled:
                return "the re-armed inventory does not hold the original first entry at its size"
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return "the original first entry's records are malformed"
        return None

    def rearm_confirm_scope(self) -> bool:
        """Risk on c30a336 (R4): True only for this process's own re-armed RUNNING run whose
        rearm_admission is still held (in memory and durably) and not yet released. Only
        then may the read-only first-entry confirmation tolerate the deliberate admission
        holds (both Stage 2 pause markers / no grant, the re-arm wire hold, rearm_admission);
        it lifts none of them. Read only; any doubt is False (every hold then counts)."""
        try:
            if (self.__dict__.get("_armed_from") != wil.REARMED or not self.__dict__.get("_rearm_token")
                    or self.__dict__.get("_rearm_released")
                    or "rearm_admission" not in self.session.entry_blocks or not self._interlock_armed
                    or self._rearm_conn_gap() is not None):          # R8: a reconnect voids it
                return False
            path = wil.interlock_path(self.orders)
            rec = wil.read_record(path)[0] if path is not None else None
            if (not isinstance(rec, dict) or rec.get("state") != wil.RUNNING
                    or rec.get("nonce") != self._interlock_nonce or rec.get("rearm_origin") != self._rearm_token):
                return False
            return "rearm_admission" in wil.read_freezes(wil.freeze_path(self.orders))
        except Exception:  # noqa: BLE001 - unknown = not in scope
            return False

    def _send_fenced(self, op: str, fn: Callable[..., Any], *args: Any, token: dict[str, Any] | None = None,
                     probe_lane: bool = False, probe_stop: bool = False,
                     on_admit: Callable[[], None] | None = None,
                     sink: Callable[[], str | None] | None = None) -> Any:
        """The call-site fence for every order-affecting SDK call. Under the write mutex: the
        in-memory latch, the holds and the durable record re-read now; unit P's budget; then,
        on the real SDK, the order id is allocated and the EXACT framed bytes the SDK must
        emit are rendered by the pinned SDK's own serializer (risk on bca40e6 (1)). The mutex
        is released BEFORE the SDK call, which runs the socket sink synchronously
        (ib.py:790-812); the sink admits exactly that frame, once, only while this very call
        is in flight (risk (2): synchronous-only, nothing queued is ever sent later).

        Outcomes: refused before the call = BrokerError guard, not sent. Raised before the
        frame reached the sink = the SDK's exception, not sent. The frame entered the
        transport and the call then raised, or the call returned without the frame having
        been consumed at the sink = every write latched and BrokerError(uncertain=True):
        possibly sent, never resent (risk (4)). The token dies on every exit path.

        Unit P: once the probe went out, only the bound fill-protection lane's one-share GTC
        SELL STOP of the probe contract is admitted, once (spent here, even if the call then
        raises); any other call is refused and latches every write."""
        self._refuse_after_close_began(op)          # Risk K7: nothing new once close began
        path = wil.interlock_path(self.orders)
        latch = False
        tok: dict[str, Any] | None = None
        real = self._wire_required()
        try:
            with wil.mutex(path) if path is not None else _nullcontext():
                own_cancel = op == "cancel" and (token or {}).get("msg") == 4
                why, latch = self._fence_why(own_cancel=own_cancel)
                if why is None and (r := self._rearm_wire_veto(op)) is not None:
                    why, latch = r, False            # Risk on c30a336 (R3): refused, not sent, no latch
                if why is None and self._probe_sent and not probe_lane:
                    if probe_stop and self._probe_budget > 0:
                        self._probe_budget -= 1
                    else:
                        why, latch = (("Stage 1 is monitor-only after the probe: the bot sends no order, "
                                       "stop, replace, cancel or exit beyond the one initial protective stop"), True)
                frame: bytes | None = None
                if why is None and real and token is not None and token.get("msg") is not None:
                    frame, why = self._render_frame(token)
                if why is None:
                    spec = (token or {}).get("spec") or ()
                    ref = next((str(getattr(x, "orderRef", "") or "") for x in spec[1:]
                                if hasattr(x, "orderRef")), "")
                    tok = {"msg": (token or {}).get("msg"), "frame": frame, "real": real, "op": op, "ref": ref,
                           "sink": sink,
                           "gen": self.session.connection_generation, "probe": probe_lane or probe_stop,
                           "used": False, "handed": False}
        except wil.MutexTimeout as e:
            # Risk ruling (4 Dec, B2): a safety-mutex timeout on the Stage 1 authorised BUY
            # (ticket consumed) or its dedicated initial stop is provably unsent and latches
            # at once (sticky), then the durable HELD is attempted and verified; never
            # retried, the ticket / slot never restored. Ordinary calls: not sent, no latch.
            why = str(e)
            if probe_lane or probe_stop:
                self._latch_all_writes(f"IBKR {op}: the Stage 1 probe write timed out on the safety mutex ({why})")
                why = f"{why}; {self._latch_durable_text()}"
        if tok is None:
            if latch:
                self._latch_all_writes(f"IBKR {op} refused by the write fence ({why})")
            raise BrokerError("guard", f"IBKR {op}: write fence: {why}; not sent", path=f"ibkr:{op}")
        if sink is not None and not tok["real"]:
            # no exact-frame sink on this SDK object (a test double): the same sink-time
            # admission, under the flock, as the last step before the call
            try:
                with wil.mutex(path) if path is not None else _nullcontext():
                    fin = getattr(sink, "final", None)
                    swhy = sink() or (fin() if fin is not None else None)
            except Exception as e:  # noqa: BLE001 - unknown = not sent
                swhy = f"the sink-time admission failed ({type(e).__name__})"
            if swhy is not None:
                self._latch_all_writes(f"IBKR {op} refused at the sink ({swhy})")
                if probe_stop and self._probe_ref is not None:     # fn never called
                    self._witness_no_handoff(self._probe_ref, "sink_before_call", op=op)
                raise BrokerError("guard", f"IBKR {op}: refused at the socket ({swhy}); not sent", path=f"ibkr:{op}")
        if on_admit is not None:
            on_admit()                       # admitted: synchronously right before the SDK call
        self._wire_inflight = tok
        try:
            out = fn(*args)
        except BaseException as e:
            if tok["handed"]:
                self._latch_all_writes(f"the IBKR {op} frame entered the transport and the call raised "
                                       f"({type(e).__name__}): possibly sent")
                raise BrokerError("unknown", f"IBKR {op}: the frame entered the transport and the call raised "
                                  f"({type(e).__name__}); outcome unknown, possibly sent; never resent",
                                  uncertain=True, path=f"ibkr:{op}") from e
            raise
        finally:
            self._wire_inflight = None
            tok["used"] = True               # single use on every exit path
        if tok.get("sink_refused") is not None and not tok["handed"]:
            # witnessed at the sink BEFORE the transport write and recorded durably there:
            # known not sent (every write is already latched; the ticket stays spent)
            late = (" after its pre-transport 'possibly handed' journal line, which stays as audit"
                    if tok.get("late_refused") else "")
            held = "" if tok.get("rearm_refused") else "; every write held"
            raise BrokerError("guard", f"IBKR {op}: refused at the socket ({tok['sink_refused']}); not sent "
                              f"(recorded at the sink{late}{held})", path=f"ibkr:{op}")
        if tok["real"] and tok["msg"] is not None and not tok["handed"]:
            self._latch_all_writes(f"the IBKR {op} frame was not consumed at the socket during its own call "
                                   "(queued or not emitted): delivery not provable")
            raise BrokerError("unknown", f"IBKR {op}: the frame did not reach the socket during its own call; "
                              "delivery not provable, never resent", uncertain=True, path=f"ibkr:{op}")
        return out

    # --------------------------------------------------- exact frames (risk on bca40e6 (1))
    @staticmethod
    def _order_token(contract: Any, order: Any, **_: Any) -> dict[str, Any]:
        """placeOrder: the exact frame is rendered at the fence, with the allocated order id."""
        return {"msg": 3, "spec": ("placeOrder", contract, order)}

    @staticmethod
    def _cancel_token(order: Any) -> dict[str, Any]:
        return {"msg": 4, "spec": ("cancelOrder", order)}

    @staticmethod
    def _exercise_token(contract: Any, action: Any, qty: Any, account: Any, override: Any) -> dict[str, Any]:
        return {"msg": 21, "spec": ("exerciseOptions", contract, action, qty, account, override)}

    def _render_frame(self, token: dict[str, Any]) -> tuple[bytes | None, str | None]:
        """Under the write mutex, no await: the framed bytes the pinned SDK will emit for this
        call, rendered by the SDK's own serializer (Client.placeOrder / cancelOrder /
        exerciseOptions use only ``serverVersion()``, ``isConnected()`` and ``send``) on a
        capture shim. placeOrder: an unset order id is allocated here with the SDK's own
        ``getReqId`` (the counter ib.placeOrder would use; gaps are allowed, the counter is
        reseeded from nextValidId on a reconnect, and a generation bump voids the token).
        exerciseOptions: ib.exerciseOptions allocates the next request id itself; the frame is
        rendered with that exact next id (a mismatch is dropped and latches). Any problem =
        refused before the call (None, why)."""
        try:
            if why := sdk_pin_why():
                return None, why
            cl = self.ib.client
            if not cl.isConnected() or not cl.isReady():
                return None, "the IB API is not connected"
            if getattr(cl, "_msgQ", None) or getattr(cl, "_isThrottling", False) or _sdk_would_queue(cl):
                return None, "the SDK request queue is busy; an order is never queued behind it"
            kind, *rest = token["spec"]
            cls = type(cl)
            if kind == "placeOrder":
                contract, order = rest
                if not order.orderId:
                    order.orderId = cl.getReqId()
                args: tuple[Any, ...] = (order.orderId, contract, order)
            elif kind == "cancelOrder":
                (order,) = rest
                if not order.orderId:
                    return None, "a cancel without an order id"
                args = (order.orderId, "")
            elif kind == "exerciseOptions":
                args = (cl._reqIdSeq, *rest)
            else:
                return None, f"no renderer for {kind}"
            cap = _FrameCapture(cl.serverVersion())
            getattr(cls, kind)(cap, *args)
            if len(cap.out) != 1:
                return None, "the SDK serializer did not produce exactly one frame"
            frame = cls._prefix(cl, cap.out[0].encode())
            if wire_fence.classify(frame) != ("order", token["msg"]):
                return None, "the rendered frame is not the expected order message"
            return frame, None
        except Exception as e:  # noqa: BLE001 - unknown = not sent
            return None, f"the exact frame could not be rendered ({type(e).__name__})"

    def _wire_fence(self, msg: Any, send: Callable[[Any], Any]) -> Any:
        """The last SDK byte sink, every message including a throttled ``_msgQ`` drain:
        handshake / reads pass. An order frame passes only under the write mutex while
        ``_fence_why`` admits it AND it is byte-for-byte the frame rendered for the ONE call
        in flight right now, in the same connection generation (unit P: two at most after
        the probe). A frame drained later from the SDK queue finds no call in flight and is
        dropped. Forbidden, unknown, malformed, unmatched or refused frames are dropped
        (provably not sent) and latch every write; nothing is raised into the SDK for them.
        Once the bytes are handed to the transport, any exception is "possibly handed off":
        every write latches and the exception propagates to the in-flight call."""
        kind, mid = wire_fence.classify(msg)
        if kind in ("handshake", "read"):
            return send(msg)
        why: str | None
        tok: dict[str, Any] | None = None
        out: Any = None
        sent_exc: BaseException | None = None
        if kind == "order":
            path = wil.interlock_path(self.orders)
            try:
                with wil.mutex(path) if path is not None else _nullcontext():
                    cur = self._wire_inflight
                    why, _latch = self._fence_why(own_cancel=cur is not None and cur["op"] == "cancel"
                                                  and cur["msg"] == 4 and int(mid or 0) == 4)
                    if why is None:
                        if cur is None or cur["used"] or cur["handed"]:
                            why = "an order frame with no write-fence call in flight (queued, replayed or foreign)"
                        elif cur["gen"] != self.session.connection_generation:
                            why = "an order frame reserved in another connection generation"
                        elif cur["frame"] is None or bytes(msg) != cur["frame"]:
                            why = "an order frame that is not exactly the rendered frame of the call in flight"
                    if why is None and self._probe_sent:
                        if self._probe_wire_left > 0 and cur["probe"]:
                            self._probe_wire_left -= 1
                        else:
                            why = "an order frame after the probe other than the probe BUY and its one stop"
                    if why is None and (rw := self._rearm_wire_veto(cur["op"])) is not None:
                        # Risk / lead on 706a020 (R12): a re-armed run never writes, re-checked
                        # at the final handoff under the flock the transport write runs in.
                        # Provably not sent: recorded and logged, not latched (no page per attempt)
                        try:
                            if path is not None:
                                wil.record_handed(path, {
                                    "kind": "sink_refused", "msg": int(mid or 0), "op": cur["op"],
                                    "ref": cur.get("ref") or "", "epoch": (self._fence_rec or {}).get("epoch_id"),
                                    "gen": cur["gen"], "pid": os.getpid(),
                                    "handoff": "none: refused at the sink before the transport",
                                    "at": datetime.now(timezone.utc).isoformat()})
                        except Exception:  # noqa: BLE001 - not recorded: dropped and latched below
                            why = rw
                        else:
                            cur["sink_refused"], cur["rearm_refused"] = rw, True
                            return None
                    if why is None and cur.get("sink") is not None:
                        # risk on 39a8d78 (2): the call's own admission, re-checked at the sink
                        # from in-memory values only (no SQLite, no file, no callback I/O)
                        try:
                            why = cur["sink"]()
                        except Exception as e:  # noqa: BLE001 - unknown = not sent
                            why = f"the sink-time admission failed ({type(e).__name__})"
                        if why is not None:
                            try:            # durable, under the flock, before anything else
                                if (path is not None and cur["probe"] and self._probe_ref is not None
                                        and cur.get("ref") == probe_stop_cid(self._probe_ref)):
                                    # risk on scenario C / 3721d2e (6): positive evidence only
                                    # once the attempt-bound witness line is durable
                                    self._witness_no_handoff(self._probe_ref, "sink", op=cur["op"], msg=int(mid or 0),
                                                             gen=cur["gen"], locked=True)
                                elif path is not None:
                                    wil.record_handed(path, {
                                        "kind": "sink_refused", "msg": int(mid or 0), "op": cur["op"],
                                        "ref": cur.get("ref") or "", "epoch": (self._fence_rec or {}).get("epoch_id"),
                                        "gen": cur["gen"], "pid": os.getpid(),
                                        "handoff": "none: refused at the sink before the transport",
                                        "at": datetime.now(timezone.utc).isoformat()})
                                cur["sink_refused"] = why
                            except Exception:  # noqa: BLE001 - not recorded: the outcome stays unknown
                                pass
                    if why is None and cur["real"]:
                        # security on 39a8d78: ib_async's Connection.sendMsg is a silent no-op
                        # without a transport; the leaf write needs a connected one
                        conn = getattr(getattr(self.ib, "client", None), "conn", None)
                        try:
                            up = bool(conn.isConnected()) and getattr(conn, "transport", None) is not None
                        except Exception:  # noqa: BLE001 - unknown = not sent
                            up = False
                        if not up:
                            why = "the IBKR transport is not connected at the sink"
                    if why is None and path is not None:
                        # lead on 39a8d78 (A): durable, before the bytes can leave, so an
                        # operator hold can report every frame that may be at IBKR
                        row = {"kind": "order", "status": "possibly handed (pre-transport; not confirmed)",
                               "msg": int(mid or 0), "op": cur["op"], "ref": cur.get("ref") or "",
                               "epoch": (self._fence_rec or {}).get("epoch_id"), "gen": cur["gen"],
                               "pid": os.getpid(), "at": datetime.now(timezone.utc).isoformat()}
                        try:
                            wil.record_handed(path, row)
                        except Exception as e:  # noqa: BLE001 - not recorded = not sent
                            why = f"the handed-frame journal could not be written ({type(e).__name__})"
                        else:
                            self._note_probe_buy_row(cur, row)
                    fin = getattr(cur.get("sink"), "final", None) if why is None else None
                    if fin is not None:
                        # risk on df08ece (1): the pure final clock / generation / mark / age
                        # checks run AFTER the last blocking I/O above (the fsync'd journal
                        # line, the transport check) and immediately before the transport write
                        try:
                            why = fin()
                        except Exception as e:  # noqa: BLE001 - unknown = not sent
                            why = f"the final pure sink check failed ({type(e).__name__})"
                        if why is not None:
                            cur["sink_refused"], cur["late_refused"] = why, True
                            try:            # supplemental; the earlier line stays "possibly handed"
                                if path is not None:
                                    wil.record_handed(path, {
                                        "kind": "late_refused", "msg": int(mid or 0), "op": cur["op"],
                                        "ref": cur.get("ref") or "", "epoch": (self._fence_rec or {}).get("epoch_id"),
                                        "gen": cur["gen"], "pid": os.getpid(),
                                        "at": datetime.now(timezone.utc).isoformat()})
                            except Exception:  # noqa: BLE001 - the possible handoff stands
                                pass
                    if why is None:
                        cur["handed"] = True
                        tok = cur
                        # risk on 39a8d78 (1): the leaf transport write runs INSIDE the same
                        # flock hold that admitted it; an operator hold that took the flock and
                        # read back HELD therefore means no later frame. Nothing else runs here:
                        # the exception is classified, logged and latched after the unlock.
                        try:
                            out = send(msg)
                        except BaseException as e:  # noqa: BLE001 - re-raised below
                            sent_exc = e
            except wil.MutexTimeout as e:
                why = str(e)
            except Exception as e:  # noqa: BLE001 - unknown = not sent (nothing reached the transport)
                why = f"the wire fence failed ({type(e).__name__})"
        else:
            why = f"a {kind} API message (id {mid}) reached the socket"
        if tok is not None:            # handed to the transport (even if the unlock then raised)
            if sent_exc is not None:
                logger.critical("IBKR wire fence: order frame id %s possibly handed off: %s", mid,
                                type(sent_exc).__name__)
                self._latch_all_writes(f"an order frame entered the IBKR transport and it raised "
                                       f"({type(sent_exc).__name__}): possibly sent")
                raise sent_exc
            return out
        logger.critical("IBKR wire fence: %s frame id %s dropped (not sent): %s", kind, mid, why)
        self._latch_all_writes(f"order-affecting bytes were dropped at the IBKR socket ({why})")
        return None

    def _latch_durable_text(self) -> str:
        """Risk ruling (4 Dec): never imply a durable hold that was not read back."""
        return ("durable HOLD verified" if getattr(self, "_latch_durable", False) is True
                else LATCH_UNVERIFIED_TEXT)

    LATCH_RETRY_S = 0.25          # lead/risk (4 Dec): the bounded durable-HELD re-attempt
    LATCH_RETRY_MAX = 240         # ... at most this many attempts
    LATCH_RETRY_WINDOW_S = 30.0   # risk on df08ece (5): one original monotonic deadline from the latch

    def _own_durable_hold(self, back: Any, wrote: Any) -> bool:
        """Risk on df08ece (5): success is never read from the record subtype alone. If this
        process wrote the hold, the read-back must be exactly the record its CAS wrote (a CAS
        rotates the nonce). If it found a hold already there, that hold must be in this
        process's own epoch (a known, non-empty epoch id), never a foreign one."""
        if not (isinstance(back, dict) and wil.all_writes_held(back)):
            return False
        if isinstance(wrote, dict):
            return back == wrote
        own = (self._latch_basis or {}).get("epoch_id") if isinstance(self._latch_basis, dict) else None
        return own is not None and back.get("epoch_id") == own

    def _request_close(self, deadline: float | None = None) -> bool:
        """Risk on 3721d2e (1a): the close REQUEST, immediate: no new retry is admitted and
        no later read-back upgrades the receipt. It does not by itself order against a
        replace already admitted (a check-then-syscall cannot); ``_close_publication_gate``
        is that transition. Commit C: a worker holds ``_retry_cv`` across its replace (B5), so
        this wait is bounded by ``deadline`` (time.monotonic). None = the default close bound.
        False = not acquired (``_closing`` is still set, and the caller fails closed)."""
        if deadline is None:
            deadline = time.monotonic() + self.CLOSE_RETRY_BOUND_S
        got = self._retry_cv.acquire(timeout=max(0.0, deadline - time.monotonic()))
        try:
            self._closing = True                 # no worker registers after this
        finally:
            if got:
                self._retry_cv.release()
        if self._latch_retry_task is not None:
            self._latch_retry_task.cancel()
        return got

    def _join_dispatched_retries(self, deadline: float) -> bool:
        """Risk on B4: join EVERY retry worker dispatched before the close request, even one
        that has not reached the publication gate yet (it then sees the close and exits
        without publishing). Registration and the close request share ``_retry_cv``, so no
        worker is dispatched after the snapshot. A worker's gate and flock waits are each
        bounded by min(MUTEX_BOT_S, time left); its fsyncs are not, so this join is not
        time-bounded (risk on B4 (1)): commit C's outer timeout fails closed. ``deadline``
        (time.monotonic) bounds the whole join; False = a worker is still alive."""
        if not self._retry_cv.acquire(timeout=max(0.0, deadline - time.monotonic())):
            self._closing = True
            return False
        try:
            self._closing = True
            workers = list(self._retry_workers)
        finally:
            self._retry_cv.release()
        for th in workers:
            if th is not threading.current_thread():
                th.join(max(0.0, deadline - time.monotonic()))
        if not self._retry_cv.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return False
        try:
            self._retry_workers = [t for t in self._retry_workers if t.is_alive()]
            return not any(t is not threading.current_thread() for t in self._retry_workers)
        finally:
            self._retry_cv.release()

    def _close_publication_gate(self, deadline: float) -> bool:
        """Risk on 3721d2e (1b): the close / publication linearisation transition, under the
        SAME publication gate a retry replaces under, BLOCKING (no timeout): once it wins no
        replace is admitted; an attempt already admitted is joined first, and its read-back
        never upgrades the receipt (the close request precedes this). Every dispatched worker
        is joined first (``_join_dispatched_retries``). The gate and flock WAITS are bounded
        (min(MUTEX_BOT_S, time left)), but the join is NOT time-bounded: a worker may sit in
        its temp or directory fsync (risk on B4 (1)). It is not claimed that this cannot
        hang; the outer shutdown timeout (commit C) fails closed with no receipt if a join
        does not finish. Close makes no attempt of its own. ``deadline`` (commit C, the same
        one as the close request's) bounds the join and the gate wait; False = not
        linearised (the caller fails closed)."""
        if not self._join_dispatched_retries(deadline):
            return False
        if not self._retry_gate.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return False
        try:
            self._closing = True
            self._retry_closed = True
            self._retry_pinned = True
        finally:
            self._retry_gate.release()
        return True

    def bound_latch_retry(self, deadline_mono: float) -> None:
        """Risk on df08ece (R5): 30 s is only a ceiling. Any earlier original safety or close
        deadline (``session._mono()`` clock) lowers the retry bound; nothing ever raises it."""
        try:
            d = float(deadline_mono)
        except (TypeError, ValueError):
            d = float("-inf")                     # unreadable = closed at once
        if not math.isfinite(d):
            d = float("-inf")
        self._retry_bounds.append(d)

    def _latch_retry_bound(self) -> float | None:
        if self._latch_retry_until is None:
            return None
        return min([self._latch_retry_until, *self._retry_bounds])

    def _latch_retry_open(self) -> bool:
        """Open only before the bound = min(first latch + 30 s, every earlier original
        deadline), never once close has begun or the receipt is pinned (risk on 3721d2e (1):
        no admission after close, not even for close itself)."""
        bound = self._latch_retry_bound()
        if self._retry_pinned or self._closing or getattr(self, "_retry_closed", False) or bound is None:
            return False
        try:
            return float(self.session._mono()) < bound
        except Exception:  # noqa: BLE001 - an unreadable clock closes the window
            return False

    def _retry_durable_hold(self) -> bool:
        """Risk on 3721d2e (1), lead design: one bounded attempt. The replacement record is
        prepared and fsynced FIRST, outside the gate. Then, under the publication gate close
        uses (``_close_publication_gate``) AND under the interlock flock: the basis, nonce,
        epoch, close state and the absolute monotonic bound are re-validated immediately
        before the atomic replace (the linearisation point). The directory fsync, the
        read-back and the "verified" decision all happen under the same gate, so nothing
        published or read back after close began can upgrade the receipt. True = verified."""
        if self._all_writes_latch is None or self._latch_durable:
            return bool(self._latch_durable)
        if self._latch_retry_left <= 0:
            return False
        self._latch_retry_left -= 1                  # every call spends one attempt
        if not self._latch_retry_open():
            return False
        path, basis = wil.interlock_path(self.orders), self._latch_basis
        if (path is None or not isinstance(basis, dict) or basis.get("all_writes") or self._interlock_nonce is None
                or basis.get("nonce") != self._interlock_nonce
                or basis.get("state") not in (wil.RUNNING, wil.HELD, wil.FAULT)):
            return False
        target = basis["state"] if basis["state"] in (wil.HELD, wil.FAULT) else wil.HELD
        pp = self._probe_sent or wil.ever_bound(basis)
        prep = None
        try:
            prep = wil.prepare_cas(path, basis, target, all_writes=True, **({"post_probe": True} if pp else {}),
                                   prior=basis["state"],
                                   operator_hold={"writer": "bot", "at": datetime.now(timezone.utc).isoformat(),
                                                  "reason": wil.clean_text(self._all_writes_latch, 200),
                                                  "writer_pid": os.getpid(), "retry": True},
                                   why=wil.clean_text(self._all_writes_latch, 300))
            left = float(self._latch_retry_bound()) - float(self.session._mono())
            if not (left > 0) or not self._retry_gate.acquire(timeout=min(wil.MUTEX_BOT_S, left)):
                return False
            try:
                if not self._latch_retry_open():
                    return False
                left = float(self._latch_retry_bound()) - float(self.session._mono())
                if not (left > 0):
                    return False
                with wil.mutex(path, timeout_s=min(wil.MUTEX_BOT_S, left)):
                    wrote = wil.publish_prepared_locked(path, prep, self._latch_retry_open, admit=self._retry_cv)
                    if wrote is None:
                        return False
                    back, _ = wil.read_record(path)
                    ok = self._own_durable_hold(back, wrote)
                    # no late upgrade (risk on B4 (1)): the close flag / bound re-check and the
                    # verified assignment are ONE step under the close-request lock
                    # (``_request_close`` sets ``_closing`` under it): a close request is
                    # ordered strictly before (no upgrade) or after this assignment
                    with self._retry_cv:
                        self._latch_durable = ok and self._latch_retry_open()
                        if self._latch_durable and isinstance(wrote, dict) and back == wrote:
                            self._own_hold_rec = back  # Risk R7: only this process's own exact write
            finally:
                self._retry_gate.release()
        except Exception:  # noqa: BLE001 - still unverified; the next attempt may succeed
            return False
        finally:
            wil.discard_prepared(prep)
        # Risk C5: the worker commits ONLY its result; the owning loop publishes the receipt
        # (``_publish_latch_verified``)
        return bool(self._latch_durable)

    def _publish_latch_verified(self) -> None:
        """Risk C5: on the OWNING loop thread, after a retry worker finished: the "now
        verified" log and page, only while the client is still live. Close runs on the same
        loop thread and sets its flags synchronously, and the check and the publication
        here are one synchronous step under ``_retry_cv`` (never waited for: if a worker
        holds it, nothing is published), so no "verified" claim follows a close or its
        timeout. A page already handed to the alert service before close began may still
        be delivered after it."""
        if self.__dict__.get("_latch_verified_said") or not self._retry_cv.acquire(blocking=False):
            return
        try:
            if (not self._latch_durable or self._closing or self._retry_closed or self._retry_pinned
                    or self.__dict__.get("_close_join_failed")):
                return
            self.__dict__["_latch_verified_said"] = True
            logger.critical("IBKR all-writes latch: the durable HOLD is now verified by read-back")
            try:
                self.session._say("critical", "IBKR: durable hold verified",
                                  f"{self._all_writes_latch}; durable HOLD verified (re-attempt). "
                                  f"{LATCH_RECEIPT_LABEL} {self.POST_PROBE_HANDOFF}", "all-writes-durable")
            except Exception:  # noqa: BLE001
                logger.exception("IBKR all-writes latch: page failed")
        finally:
            self._retry_cv.release()

    def _schedule_durable_hold_retry(self) -> None:
        """Re-attempt the durable HELD as soon as the mutex is free (bounded), off the loop
        thread so a contended flock never stalls the event loop."""
        if self._latch_retry_task is not None and not self._latch_retry_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return                    # no loop: aclose re-attempts once

        async def go() -> None:
            while not self._latch_durable and self._latch_retry_left > 0 and self._latch_retry_open():
                await asyncio.sleep(self.LATCH_RETRY_S)
                if not self._latch_retry_open():
                    break
                done = loop.create_future()
                th = self._dispatch_retry_worker(lambda: done.done() or done.set_result(None))
                if th is None:
                    break
                # Risk C7: the worker notifies this loop (no executor thread waits on it, so a
                # worker blocked at the OS boundary never holds up the loop's teardown);
                # cancelling this wait never orphans the worker
                await done
                self._publish_latch_verified()
        self._latch_retry_task = loop.create_task(go())

    def _dispatch_retry_worker(self, on_done: Callable[[], Any] | None = None) -> threading.Thread | None:
        """Risk on B4: register, then start, one retry worker under ``_retry_cv``; None once
        close was requested (nothing is dispatched after it). ``on_done`` (Risk C7) runs on
        the dispatching loop once the worker finished (dropped if that loop is closed)."""
        try:
            loop = asyncio.get_running_loop() if on_done is not None else None
        except RuntimeError:
            loop = None

        def work() -> None:
            try:
                self._retry_durable_hold()
            finally:
                with self._retry_cv:
                    self._retry_cv.notify_all()
                if loop is not None and on_done is not None:
                    try:
                        loop.call_soon_threadsafe(on_done)
                    except RuntimeError:            # the loop already closed: nothing to publish
                        pass
        with self._retry_cv:
            if self._closing or self._retry_closed:
                return None
            th = threading.Thread(target=work, name="ibkr-latch-retry", daemon=True)
            self._retry_workers.append(th)
            th.start()
        return th

    def _latch_all_writes(self, why: str) -> None:
        """Sticky, synchronous: in-memory first (the fence reads it), then the durable
        all-writes HELD (post_probe when a ticket was ever bound or a probe went out), then
        the page. A failed durable write or a failed page never un-latches."""
        first = self._all_writes_latch is None
        why = _page_safe(why, default="every write latched")   # security S-B2-1: before it is stored or paged
        if first:
            self._all_writes_latch = f"{why}: every write held, own cancels too, for the staffed broker route"
            self._latch_durable = False
        self._post_probe_hold = self._post_probe_hold or self._all_writes_latch
        self._interlock_hold = self._interlock_hold or self._all_writes_latch
        if not first:
            return
        try:
            self._latch_retry_until = float(self.session._mono()) + self.LATCH_RETRY_WINDOW_S
        except Exception:  # noqa: BLE001 - no clock: no retry window (stays unverified)
            self._latch_retry_until = None
        # the record this process last read under the flock: the only one a retry may replace
        self._latch_basis = dict(self._fence_rec) if isinstance(self._fence_rec, dict) else None
        path = wil.interlock_path(self.orders)
        closed = self._after_close(self._all_writes_latch)            # Risk K2: in-memory only
        if path is not None and not closed:
            try:
                with wil.mutex(path):
                    rec, _ = wil.read_record(path)
                    wrote = None
                    if rec is not None and not rec.get("all_writes"):
                        target = rec["state"] if rec["state"] in (wil.HELD, wil.FAULT) else wil.HELD
                        pp = self._probe_sent or wil.ever_bound(rec)
                        wrote = self._owner_cas(path, rec["nonce"], target, expect=rec["state"], all_writes=True,
                                        **({"post_probe": True} if pp else {}), prior=rec["state"],
                                        held_from={k: rec.get(k) for k in ("state", "nonce", "pid", "at", "why")},
                                        operator_hold={"writer": "bot", "at": datetime.now(timezone.utc).isoformat(),
                                                       "reason": wil.clean_text(why, 200), "writer_pid": os.getpid()},
                                        why=wil.clean_text(why, 300))
                    elif rec is None:
                        logger.critical("IBKR all-writes latch: the record is unreadable; held in-process only")
                    back, _ = wil.read_record(path)      # verified: read back under the same flock
                    self._latch_durable = self._own_durable_hold(back, wrote)
                    if self._latch_durable and isinstance(wrote, dict) and back == wrote:
                        self._own_hold_rec = back      # Risk R7: only this process's own exact write
            except Exception:  # noqa: BLE001 - held in-process regardless; the next boot holds too
                logger.exception("IBKR all-writes latch: durable HELD not saved")
        self._interlock_armed = False
        if closed:
            return                  # Risk K7: after the terminal decision, log only: no page at all
        if not self._latch_durable:
            self._schedule_durable_hold_retry()
        try:
            # Risk (4 Dec): the contended / unverified page carries ONLY Risk's exact text after
            # the reason: no staffed checklist that could read as a login invitation, and never
            # an inferred process / transport stop.
            # risk on df08ece (Q1): a mechanical latch receipt (latch / read-back only), never an
            # incident classification and no exposure; sent at once, never waiting for the engine
            body = (f"{self._all_writes_latch}; {self._latch_durable_text()}. {LATCH_RECEIPT_LABEL} "
                    f"{self.POST_PROBE_HANDOFF}"
                    if self._latch_durable else f"{self._all_writes_latch}. {LATCH_UNVERIFIED_TEXT}")
            self.session._say("critical", "IBKR: every write held", body, "all-writes-held")
        except Exception:  # noqa: BLE001 - a notifier failure never un-latches
            logger.exception("IBKR all-writes latch: page failed")

    def _probe_entry_gate(self, op: str, cid: str | None = None, req: OrderRequest | None = None) -> None:
        """Unit P, first thing in every order-affecting entry point: after the probe, only
        the trusted lane's one initial stop proceeds to the ordinary gates (its slot is spent
        at the fence). Anything else is refused BEFORE any other check and latches every
        write: the attempt itself means the bot believes protection is wrong."""
        if not self._probe_sent:
            return
        secret = _PROBE_STOP_SECRET.get()
        if (op == "submit" and self._probe_ref is not None and cid == probe_stop_cid(self._probe_ref)
                and secret is not None and secret == self._probe_stop_secret and self._probe_budget > 0
                and not self._probe_stop_entered):
            # the slot is spent HERE, whatever happens next (an ordinary guard refusing it
            # included): the one initial stop is attempted once (tester on bca40e6 (1))
            self._probe_stop_entered = True
            g = self._probe_stop_grant
            if (req is not None and g is not None and req.side == "sell" and req.type == "stop"
                    and req.time_in_force == "gtc" and float(req.qty) == 1.0 and not req.extended_hours
                    and req.order_class == "simple" and req.position_intent == "sell_to_close"
                    and req.symbol.upper() == str(self._probe_symbol or "").upper()
                    and _dec(req.stop_price) == g):
                return
            why0 = ("the request inside the probe's stop lane is not the engine's granted stop "
                    "(one-share SELL STP GTC of the probe symbol at the granted price)")
            self._latch_all_writes(f"IBKR {op}: {why0}")
            raise BrokerError("guard", f"IBKR {op}: {why0}; not sent", path=f"ibkr:{op}")
        why = ("Stage 1 is monitor-only after the probe: the bot sends no order, stop, replace, cancel or "
               "exit beyond the one initial protective stop")
        self._latch_all_writes(f"IBKR {op} attempted after the probe ({why})")
        raise BrokerError("guard", f"IBKR {op}: {why}; not sent", path=f"ibkr:{op}")

    @contextmanager
    def probe_stop_lane(self, ref: str, *, stop_price: Any = None, fill_price: Any = None,
                        binding: dict[str, Any] | None = None) -> Any:
        """Unit P: the probe's trusted fill-protection lane, opened once per process for the
        probe that went out, by the engine's ``_finish`` only. Inside it (and only there) the
        one initial protective stop ``probe_stop_cid(ref)`` can spend the stop slot; the cid
        alone never can. A second opening, or one for another ref, latches every write.

        Risk on bca40e6 (6): the lane carries the engine's GRANT, the exact stop price the
        engine decided (already rounded to the tick by ``round_price``) BEFORE opening it.
        Only a one-share SELL STP GTC of the probe contract at exactly that price spends the
        slot; there is no tolerance and no re-rounding here. No (or a non-positive, non-finite)
        grant = nothing can spend it: any stop attempt is refused and latches."""
        if not self._probe_lane_opened:
            # risk on 3721d2e (6): this lane opening's attempt identity (witness rows carry it)
            self._probe_stop_attempt = secrets.token_hex(8)
        if (not self._probe_sent or self._probe_ref is None or ref != self._probe_ref
                or self._probe_lane_opened):
            self._latch_all_writes("the probe's stop lane was requested out of order (second, early or another ref)")
            if not self._probe_lane_opened and ref == self._probe_ref:
                self._witness_no_handoff(ref, "lane")
            raise BrokerError("guard", "IBKR probe stop lane: refused; not sent", path="ibkr:submit")
        self._probe_lane_opened = True
        g = _dec(stop_price)
        g = g if g is not None and g.is_finite() and g > 0 else None
        # risk on 39a8d78 (ii) / lead on the B2 draft: the grant is bound to this process's own
        # fill evidence NOW, each field against an independent source; the engine commits its
        # grant record only after this lane opened
        gap, ev = self._probe_binding_gap(ref, fill_price, binding)
        if gap is not None:
            g = None
        if g is None:
            self._latch_all_writes(f"the probe's stop grant is not bound to this process's own exact fill evidence "
                                   f"({gap or 'no finite positive stop price'})")
            self._witness_no_handoff(ref, "lane")      # refused before any stop could enter
            raise BrokerError("guard", "IBKR probe stop lane: the grant is not bound to the probe's own fill; not sent",
                              path="ibkr:submit")
        self._probe_stop_grant = g
        self._probe_grant_ev = ev
        self._probe_stop_secret = secrets.token_hex(16)
        tok = _PROBE_STOP_SECRET.set(self._probe_stop_secret)
        try:
            yield
        finally:
            _PROBE_STOP_SECRET.reset(tok)
            self._probe_stop_secret = None        # closed: never valid again in this process
            self._probe_stop_grant = None

    _HANDED_KINDS = frozenset({"order", "sink_refused", "late_refused", "lane_refused"})
    _HANDED_TYPES = (("msg", int), ("op", str), ("ref", str), ("gen", int), ("pid", int), ("at", str))
    # risk on B4 (3): the whole journal per schema: the exact key set of each kind, the
    # supported (message id, op) pairs of the write fence, fixed status / handoff texts
    _HANDED_BASE = frozenset({"kind", "msg", "op", "ref", "epoch", "gen", "pid", "at"})
    _HANDED_KEYS = {"order": _HANDED_BASE | {"status"}, "late_refused": _HANDED_BASE,
                    "sink_refused": _HANDED_BASE | {"handoff"}}
    _WITNESS_KEYS = _HANDED_BASE | {"stage", "attempt", "handoff"}
    _HANDED_OPS = frozenset({(3, "submit"), (3, "replace"), (4, "cancel")})
    _HANDED_STATUS = "possibly handed (pre-transport; not confirmed)"
    _SINK_HANDOFF = "none: refused at the sink before the transport"
    _WITNESS_HANDOFF = "none: refused before the transport"
    # the refusal witness per stage: its kind and the exact (msg, op) the stage records
    _WITNESS_STAGES = {"lane": ("lane_refused", (0, "submit")), "sink_before_call": ("sink_refused", (0, "submit")),
                       "sink": ("sink_refused", (3, "submit"))}

    # risk on B5 (1) / B6 (1): a journal timestamp must be a tz-aware ISO time on or after
    # this fixed floor. A REJECTION check only, and it reads no clock: evaluating the proof
    # never depends on when it runs (no wall-clock step can flip it either way). Freshness
    # and chronology come from the exact rows bound in memory (``_probe_stop_not_handed``).
    _HANDED_AT_FLOOR = datetime(2026, 1, 1, tzinfo=timezone.utc)

    @classmethod
    def _handed_at_ok(cls, v: Any) -> bool:
        if type(v) is not str:
            return False
        try:
            t = datetime.fromisoformat(v)
            return t.tzinfo is not None and t.utcoffset() is not None and t >= cls._HANDED_AT_FLOOR
        except (ValueError, OverflowError, TypeError):
            return False

    def _note_probe_buy_row(self, cur: dict[str, Any], row: dict[str, Any]) -> None:
        """Risk on B6 (1): keep the probe BUY's own durable line (exact copy) once, after its
        append succeeded: the placeOrder submit of this process's admitted probe ref."""
        if (self._probe_buy_row is None and self._probe_sent and cur.get("probe")
                and self._probe_ref is not None and row.get("ref") == self._probe_ref
                and (row.get("msg"), row.get("op")) == (3, "submit")):
            self._probe_buy_row = dict(row)

    @classmethod
    def _handed_row_kind(cls, e: Any) -> str | None:
        """The schema kind of one journal line ("order", "late_refused", "sink_refused",
        "witness"), or None (unknown / malformed: the whole journal is unknown)."""
        try:
            return cls._handed_row_kind_typed(e)
        except Exception:  # noqa: BLE001 - risk on B5 (1): total; anything odd = unknown
            return None

    @classmethod
    def _handed_row_kind_typed(cls, e: Any) -> str | None:
        # risk on B5 (1): type-check before any lookup (kind=[] / stage=[] are unknown)
        if not isinstance(e, dict) or any(type(k) is not str for k in e):
            return None
        if type(e.get("kind")) is not str or e["kind"] not in cls._HANDED_KINDS:
            return None
        if "stage" in e and type(e["stage"]) is not str:
            return None
        if any(type(e.get(k)) is not t for k, t in cls._HANDED_TYPES):
            return None
        if not (e["gen"] >= 0 and e["pid"] > 0 and cls._handed_at_ok(e["at"])):
            return None
        if not (e.get("epoch") is None or (type(e["epoch"]) is str and e["epoch"])):
            return None
        keys = frozenset(e)
        if "stage" in e:                                   # a refusal witness of the probe stop
            st = cls._WITNESS_STAGES.get(e.get("stage"))
            if (st is None or keys != cls._WITNESS_KEYS or e["kind"] != st[0] or (e["msg"], e["op"]) != st[1]
                    or e.get("handoff") != cls._WITNESS_HANDOFF or type(e.get("attempt")) is not str
                    or not re.fullmatch(r"[0-9a-f]{16}", e["attempt"])):
                return None
            return "witness"
        if keys != cls._HANDED_KEYS.get(e["kind"]) or (e["msg"], e["op"]) not in cls._HANDED_OPS:
            return None
        if e["kind"] == "order" and e.get("status") != cls._HANDED_STATUS:
            return None
        if e["kind"] == "sink_refused" and e.get("handoff") != cls._SINK_HANDOFF:
            return None
        return e["kind"]

    def _witness_no_handoff(self, ref: str, stage: str, *, op: str = "submit", msg: int = 0,
                            gen: int | None = None, locked: bool = False) -> None:
        """Risk on 3721d2e (6): the durable refusal witness for the probe's one stop, bound to
        this epoch / connection generation / pid / lane attempt, written (fsync'd, under the
        flock) BEFORE the in-memory evidence is set. A failed write = no evidence (generic)."""
        path = wil.interlock_path(self.orders)
        if path is None:
            return
        row = {"kind": "lane_refused" if stage == "lane" else "sink_refused", "stage": stage,
               "msg": int(msg), "op": str(op), "ref": probe_stop_cid(ref),
               "epoch": (self._fence_rec or {}).get("epoch_id"),
               "gen": int(self.session.connection_generation if gen is None else gen), "pid": os.getpid(),
               "attempt": self._probe_stop_attempt,
               "handoff": "none: refused before the transport", "at": datetime.now(timezone.utc).isoformat()}
        try:
            with _nullcontext() if locked else wil.mutex(path):
                wil.record_handed(path, row)
        except Exception:  # noqa: BLE001 - not durable: no positive evidence
            return
        self._note_stop_no_handoff(ref, stage, row)

    def _note_stop_no_handoff(self, ref: str, stage: str, row: dict[str, Any] | None = None) -> None:
        if self._probe_stop_no_handoff is None and isinstance(row, dict):
            self._probe_stop_no_handoff = {"ref": ref, "stage": stage, "gen": row.get("gen"),
                                           "epoch": row.get("epoch"), "pid": row.get("pid"),
                                           "attempt": row.get("attempt"), "kind": row.get("kind"),
                                           # risk on B6 (1): the exact durable row (its written 'at')
                                           "row": dict(row)}

    def probe_stop_not_handed(self, ref: str) -> bool:
        """Risk on scenario C / 3721d2e (6), B4 (3), B5 (1): True ONLY with a known probe
        epoch (the one the probe BUY was independently bound to), generation, pid and lane
        attempt; a complete, schema-valid handed-frame journal (no duplicate keys, possible
        timestamps); exactly ONE coherent refusal witness row for the stop matching all of
        them; and, among this epoch's (and epoch-less) order lines, exactly ONE line: the
        exact own probe BUY. Anything else = False (generic / unknown). Never raises."""
        try:
            return self._probe_stop_not_handed(ref)
        except Exception:  # noqa: BLE001 - the adapter contract is total: unknown
            logger.exception("probe stop no-handoff check failed (unknown)")
            return False

    def _probe_stop_not_handed(self, ref: str) -> bool:
        ev = self._probe_stop_no_handoff
        if type(ref) is not str or not isinstance(ev, dict) or ev.get("ref") != ref or ref != self._probe_ref:
            return False
        epoch, gen, pid, att = ev.get("epoch"), ev.get("gen"), ev.get("pid"), ev.get("attempt")
        if (type(epoch) is not str or not epoch or epoch != self._probe_epoch or type(gen) is not int
                or type(pid) is not int or pid != os.getpid() or type(att) is not str or not att
                or att != self._probe_stop_attempt or type(self._probe_gen) is not int):
            return False
        path = wil.interlock_path(self.orders)
        if path is None:
            return False
        try:
            if not wil.handed_path(path).exists():
                return False                      # the BUY's own line must be there
            entries, err = wil.read_handed(path)
        except Exception:  # noqa: BLE001 - unreadable = no proof
            return False
        if err is not None:
            return False
        kinds = [self._handed_row_kind(e) for e in entries]
        if None in kinds:
            return False                          # risk on B4 (3): any line off-schema = unknown
        stop = probe_stop_cid(ref)
        stage = ev.get("stage")
        st = self._WITNESS_STAGES.get(stage) if type(stage) is str else None
        if st is None or ev.get("kind") != st[0]:
            return False                          # the in-memory evidence's own stage / kind disagree
        mine = [i for i, (k, e) in enumerate(zip(kinds, entries))
                if k == "witness" and e["ref"] == stop and e.get("epoch") == epoch]
        if len(mine) != 1:
            return False                          # risk on B5 (1): exactly one, unambiguous
        w = entries[mine[0]]
        if not (w["kind"] == st[0] and w["stage"] == stage and w["gen"] == gen and w["pid"] == pid
                and w["attempt"] == att):
            return False
        # risk on B6 (1): the witness is EXACTLY the row this process appended (its written
        # timestamp included), not a row that merely fits a window
        if not isinstance(ev.get("row"), dict) or w != ev["row"]:
            return False
        orders = [i for i, (k, e) in enumerate(zip(kinds, entries))
                  if k == "order" and (e.get("epoch") is None or e.get("epoch") == epoch)]
        # risk on B4 (3) / B5 (1): the ONLY relevant order line is the ONE exact own probe
        # BUY: this ref, a place-order submit, this epoch, the probe's generation, this pid
        if len(orders) != 1:
            return False
        b = entries[orders[0]]
        if not (b["ref"] == ref and (b["msg"], b["op"]) == (3, "submit") and b.get("epoch") == epoch
                and b["gen"] == self._probe_gen and b["pid"] == os.getpid()):
            return False
        # risk on B6 (1): the BUY line is EXACTLY the one this process's fence appended before
        # the transport, and it precedes the witness in the append-only journal (append
        # order, never a clock comparison)
        if not (isinstance(self._probe_buy_row, dict) and b == self._probe_buy_row
                and orders[0] < mine[0]):
            return False
        # lead B7 A: the BUY chronology from the two exact written timestamps (buy_at <=
        # witness_at); a backward clock between them only DOWNGRADES (never a live clock read)
        try:
            return datetime.fromisoformat(b["at"]) <= datetime.fromisoformat(w["at"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return False

    def probe_stop_incident(self, ref: str) -> dict[str, Any] | None:
        """Risk on 3721d2e (5): the same-cause identity (ref, lane attempt, generation) of a
        PROVEN non-handoff (``probe_stop_not_handed``), else None. Ids only; no money."""
        if not self.probe_stop_not_handed(ref):
            return None
        ev = self._probe_stop_no_handoff or {}
        return {"ref": ref, "attempt": ev.get("attempt"), "gen": ev.get("gen")}

    def probe_page_identity(self, ref: str) -> dict[str, Any] | None:
        """Risk item 5 (3:41 PM): the outward-incident identity of a probe-path page: the
        ref, this process's lane attempt, the connection generation and the coverage epoch.
        Ids only (no money, no account). None = not this process's probe = no dedupe."""
        if self._probe_ref is None or ref != self._probe_ref:
            return None
        return {"ref": ref, "attempt": self._probe_stop_attempt, "gen": self.session.connection_generation,
                "epoch": self.coverage_epoch()}

    def probe_fill_evidence(self, ref: str) -> dict[str, Any]:
        """Risk on 39a8d78 (ii) / lead: the ONLY fill evidence a probe stop grant may rest on:
        the Trade object THIS process's probe call returned (not a lookup), for exactly the
        current probe ref, this account / clientId / conId, its orderId the send record's,
        on the generation it was sent on; terminal Filled with filled exactly 1 and
        remaining 0 and no contradicting later status; its executions each with a distinct
        non-empty execId, side BOT, this account, orderId and clientId, the probe conId, and
        shares summing to exactly one at one finite positive price. Raises
        BrokerError(guard) with the first gap. The evidence ids are for server-only records
        (never pages). Reads the send record (SQLite) and the interlock epoch: NEVER call
        this under the sink flock; the sink uses ``_probe_fill_memory`` against the bound
        identity (risk on df08ece (2))."""
        t = self._probe_trade
        if t is None or self._probe_ref is None or ref != self._probe_ref or not self._probe_sent:
            raise self._probe_ev_gap("no probe call of this process for that ref")
        rec = self.orders.lookup(ref)
        oid = int(t.order.orderId or 0)
        if rec is None or not oid or int(rec.order_id or 0) != oid:
            raise self._probe_ev_gap("the probe order id is not the send record's")
        ev = self._probe_fill_memory(ref, oid)
        ip = wil.interlock_path(self.orders)
        ev["epoch"] = (wil.read_record(ip)[0] or {}).get("epoch_id") if ip is not None else None
        return ev

    @staticmethod
    def _probe_ev_gap(why: str) -> BrokerError:
        return BrokerError("guard", f"IBKR probe fill evidence: {why}", path="ibkr:submit")

    def _probe_fill_memory(self, ref: str, bound_oid: int) -> dict[str, Any]:
        """In memory only (no SQLite, no file): the probe Trade's identity, terminal state and
        executions against an already-bound orderId. Raises BrokerError(guard)."""
        gap = self._probe_ev_gap
        t = self._probe_trade
        if t is None or self._probe_ref is None or ref != self._probe_ref or not self._probe_sent:
            raise gap("no probe call of this process for that ref")
        o, con = t.order, int(self._probe_con or 0)
        if (str(o.orderRef or "") != ref or o.action != "BUY" or (getattr(o, "account", "") or "") != self.account
                or o.clientId != self.settings.client_id or int(getattr(t.contract, "conId", 0) or 0) != con
                or not con):
            raise gap("the probe order's identity does not match")
        oid = int(o.orderId or 0)
        if not oid or oid != int(bound_oid or 0):
            raise gap("the probe order id is not the bound one")
        if self.session.connection_generation != self._probe_gen:
            raise gap("the connection changed since the probe was sent")
        st = t.orderStatus
        if (str(st.status or "") != "Filled" or _dec(st.remaining) != Decimal(0)
                or _dec(getattr(st, "filled", None)) != Decimal(1)):
            raise gap(f"the probe is not terminal Filled with exactly one filled and nothing remaining ({st.status})")
        seen_filled = False
        for entry in list(getattr(t, "log", []) or []):       # raw status events, in order
            es = str(getattr(entry, "status", "") or "")
            if es == "Filled":
                seen_filled = True
            elif seen_filled and es and es != "Filled":
                raise gap(f"a status event after Filled contradicts it ({es})")
        ids, qty, prices = set(), Decimal(0), set()
        for f in list(getattr(t, "fills", []) or []):
            e = f.execution
            eid = str(getattr(e, "execId", "") or "")
            sh, px = _dec(getattr(e, "shares", None)), _dec(getattr(e, "price", None))
            if (not eid or eid in ids or str(getattr(e, "side", "")) != "BOT"
                    or str(getattr(e, "acctNumber", "") or "") != self.account
                    or int(getattr(e, "orderId", 0) or 0) != oid or getattr(e, "clientId", None) != o.clientId
                    or int(getattr(f.contract, "conId", 0) or 0) != con
                    or sh is None or not sh.is_finite() or sh <= 0 or px is None or not px.is_finite() or px <= 0):
                raise gap("an execution of the probe is incomplete or not the probe's own")
            ids.add(eid)
            qty += sh
            prices.add(px)
        if qty != Decimal(1) or len(prices) != 1:
            raise gap(f"the probe's executions total {qty} share(s) at {len(prices)} price(s), not one share")
        return {"ref": ref, "order_id": oid, "client_id": o.clientId, "con_id": con, "gen": self._probe_gen,
                "exec_ids": sorted(ids), "qty": qty, "price": prices.pop()}

    def probe_grant_rejected(self) -> str | None:
        """Why the probe's stop grant was rejected at the stop's sink (evidence changed), or None."""
        return self._probe_grant_rejected

    def probe_handed(self) -> bool:
        """Unit P: the probe BUY passed every gate and was (or may have been) handed to the SDK."""
        return bool(self._probe_sent)

    def durable_hold_verified(self) -> bool:
        """Risk on df08ece (6): True only when every write is latched AND this process read
        back its own durable all-writes HOLD (pages pick the verified or the local-only text)."""
        return self._all_writes_latch is not None and self._latch_durable is True

    LIVE_REGIME_CONFIG_TEXT = "live mode needs IBKR_EXPECTED_REGIME margin_no_borrow"
    LIVE_MARGIN_CONFIG_TEXT = "live margin_no_borrow needs MARGIN_ENABLED false (no borrowing)"
    LIVE_OPTIONS_CONFIG_TEXT = ("live margin_no_borrow needs OPTIONS_ENABLED false, OPTIONS_DESK_ENABLED false "
                                "and OPTIONS_MODE off (no options)")
    LIVE_REGIME_BROKER_TEXT = ("the live account's TradingType-S readback is not the pinned regime "
                               "(drifted, conflicting or missing)")
    LIVE_REGIME_UNPROVEN_TEXT = "the live account's TradingType-S is not yet proven on this connection"
    LIVE_REGIME_TIMEOUT_TEXT = ("the live account's TradingType-S was not proven within the account heartbeat bound "
                                "after connect")
    LIVE_REGIME_STALE_TEXT = "the live account's TradingType-S proof went stale (no account heartbeat in its bound)"
    LIVE_REGIME_LAPSED_TEXT = "the live account's TradingType-S proof is older than the account heartbeat bound"
    LIVE_REGIME_LAPSE_KEY = "regime-lapse"
    LIVE_REGIME_LAPSE_TITLE = "IBKR: live regime proof lapsed, writes paused"
    LIVE_REGIME_LAPSE_BODY = (
        "Every bot write (entries, exits, stop raises and cancels) is temporarily refused without a latch while "
        "exposure exists or inventory or protection is unknown; a fresh regime proof clears this veto, or the "
        "stale-proof deadline latches every write durably. Resting GTC stops at IBKR stay active; verify "
        "positions and working stops directly at IBKR per docs/ibkr_operator_actions.md."
    )
    # Risk (12-28): the ONE bounded observation window and the freshness bound once proven
    # both reuse the reviewed account-time heartbeat bound (account_proof.HEARTBEAT_S); no
    # new number. The window starts at the first unproven observation while connected and is
    # cleared only by a full proof: a retry or reconnect never restarts it.
    LIVE_REGIME_WINDOW_S = HEARTBEAT_S
    # Risk ruling 28 Dec (Q2 option B), for PREVIOUSLY VALID proof only: older than
    # HEARTBEAT_S refuses every write WITHOUT a latch (only a fresh, complete, matching cash
    # proof on the current connection lifts it); at LIVE_REGIME_STALE_LATCH_S since the last
    # fresh heartbeat (two 180 s cadences + 60 s) every write latches durably and pages
    # critical. Measured from the last fresh heartbeat this process saw: a reconnect never
    # restarts it. With the unproven window also running, the earlier deadline wins.
    LIVE_REGIME_STALE_LATCH_S = 420.0

    def _live_regime_unproven(self) -> None:
        """Entry into the unproven state (each connect attempt, an upstream reset): stamp the
        episode start once. A reconnect inside a continuous unproven episode keeps the
        original stamp (Risk Q4); only a genuine proof clears it (in _live_regime_state)."""
        if self._regime_window_t0 is None:
            self._regime_window_t0 = float(self.session._mono())

    def _regime_expired_before(self, at: float | None) -> str | None:
        """The fixed reason when the open episode's EARLIER deadline (unproven window from
        t0, or the stale latch from the last fresh stamp) had passed by ``at`` (None: not
        expired, or no episode open)."""
        due: list[tuple[float, str]] = []
        if self._regime_window_t0 is not None:
            due.append((self._regime_window_t0 + self.LIVE_REGIME_WINDOW_S, self.LIVE_REGIME_TIMEOUT_TEXT))
        if self._regime_proven_at is not None:
            due.append((self._regime_proven_at + self.LIVE_REGIME_STALE_LATCH_S, self.LIVE_REGIME_STALE_TEXT))
        if not due:
            return None
        deadline, text = min(due)                                 # the earlier deadline wins
        if at is None or at > deadline:
            return text
        return None

    def _live_regime_state(self) -> tuple[str, str | None]:
        """("ok" | "window" | "latch", reason). Independent of the identity/tuple gate (Risk
        Q3): that gate may deny writes but never freezes or suppresses this clock."""
        pin = _pin_regime(self.settings.expected_regime)
        if pin not in mode_pin.LIVE_REGIMES:                      # lead 29 Dec: exactly margin_no_borrow
            return "latch", self.LIVE_REGIME_CONFIG_TEXT          # an invalid pin: at once
        if self.config is not None and getattr(self.config, "MARGIN_ENABLED", None) is not False:
            return "latch", self.LIVE_MARGIN_CONFIG_TEXT          # the pin never borrows: at once
        if self.config is not None and not (getattr(self.config, "OPTIONS_ENABLED", None) is False
                                            and getattr(self.config, "OPTIONS_DESK_ENABLED", None) is False
                                            and getattr(self.config, "OPTIONS_MODE", None) == "off"):
            return "latch", self.LIVE_OPTIONS_CONFIG_TEXT         # lead 29 Dec (A): no options: at once
        s = self.session
        try:
            a = self.stream._pinned()
            done, regime, conflict = bool(a.download_done), a.regime, bool(a.regime_conflict)
            # Risk (28 Dec, regime window only): the pinned account's download-end receipt is
            # the regime clock's first freshness stamp; later stamps are the advancing
            # updateAccountTime beats. The entries liveness rule (account_proof) is unchanged.
            dl_at = a.download_at
            stamps = [t for t in (dl_at, self.stream._beat_at) if t is not None]
        except Exception:  # noqa: BLE001 - unreadable proof = drifted
            done, regime, conflict, stamps, dl_at = True, None, True, [], None
        if done and (conflict or regime != pin):
            return "latch", self.LIVE_REGIME_BROKER_TEXT          # observed drift: at once
        now = float(s._mono())
        age = (now - max(stamps)) if stamps else None
        if done and age is not None and 0 <= age <= HEARTBEAT_S:
            # fresh, complete (download end), matching (pinned account) cash proof on the
            # CURRENT connection (the stream resets per connection): the episode ends, unless
            # its deadline had already passed before that proof arrived (latch, never clear)
            # the proof's arrival: this connection's download end for an unproven episode, the
            # newest stamp (an advancing beat) for a once-valid proof renewing on its connection
            if (expired := self._regime_expired_before(dl_at if self._regime_window_t0 is not None
                                                       else max(stamps))) is not None:
                return "latch", expired
            self._regime_window_t0 = None
            self._regime_proven_at = now - age
            self._regime_lapse_paged = False
            return "ok", None
        if self._regime_window_t0 is None and self._regime_proven_at is None:
            self._regime_window_t0 = now                          # defensive: never unstamped
        if (expired := self._regime_expired_before(now)) is not None:
            return "latch", expired
        if self._regime_window_t0 is not None:
            return "window", self.LIVE_REGIME_UNPROVEN_TEXT
        return "window", self.LIVE_REGIME_LAPSED_TEXT

    def _regime_lapse_exposure_or_unknown(self) -> bool:
        """True unless a recent (<= HEARTBEAT_S), same-generation, coherent, successful flat
        positions cut AND all-client open-order cut hold with clean local state (no broker I/O)."""
        try:
            s = self.session
            acct = str(self.account or "")
            if not acct or not s.ready or self._hooks_missing or s.sent_unseen:
                return True
            if self._stage2_on():
                unk = getattr(self, "order_state_unknown_reason", None)
                if not callable(unk) or unk() is not None:
                    return True
                if self._reconcile_gate.durable_hold() is not None:
                    return True
            if self._bracket_confirming or any(
                k.startswith("bracket_") or k in ("foreign_activity", "short_position", "entry_freeze_unsaved")
                for k in s.entry_blocks
            ):
                return True
            if self._last_positions is None or self._pos_unknown > 0:
                return True
            now = float(s._mono())
            for cut in (self._positions_cut, self._open_orders_cut):
                if cut is None:
                    return True
                c_gen, c_at, c_sig, c_flat = cut
                if (
                    not c_flat
                    or c_gen != s.connection_generation
                    or c_sig != self._sig
                    or not (0.0 <= now - c_at <= HEARTBEAT_S)
                ):
                    return True
            for p in self._last_positions:
                pa = str(getattr(p, "account", "") or "")
                if pa and pa != acct:
                    continue
                q = _dec(getattr(p, "position", None))
                if q is None or q != 0:
                    return True
            for (pa, _con), q0 in self._portfolio_last.items():
                if pa and pa != acct:
                    continue
                q = _dec(q0)
                if q is None or q != 0:
                    return True
            orders = self.orders
            if (
                orders is None
                or getattr(orders, "__dict__", {}).get("unavailable")
                or not getattr(orders, "persistent", False)
            ):
                return True
            if getattr(orders, "fence_rollback", lambda: None)() is not None:
                return True
            if (
                orders.bracket_groups(open_only=True)
                or orders.open_intents()
                or orders.open_sell_intents()
                or orders.quarantined()
                or int(orders.pending_latches()) != 0
                or orders.foreign_open()
                or orders.short_position_open()
            ):
                return True
            if self._probe_sent or self._probe_lane is not None:
                return True
            fst = orders.fence_state()
            if fst.get("probe") is not None or bool(fst.get("probe_used")):
                return True
            db = getattr(orders, "_db", None)
            lock = getattr(orders, "_lock", None)
            if db is not None and lock is not None:
                with lock:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='s2_res'").fetchone():
                        if db.execute("SELECT 1 FROM s2_res WHERE released_at IS NULL LIMIT 1").fetchone():
                            return True
            return False
        except Exception:  # noqa: BLE001 - unreadable local state counts as unknown
            return True

    def _maybe_page_regime_lapse(self, why: str | None, *, write_refused: bool) -> None:
        if self._regime_lapse_paged or self._closing or self.session._closed:
            return
        try:
            lapsed = why == self.LIVE_REGIME_LAPSED_TEXT or (
                self._regime_proven_at is not None
                and float(self.session._mono()) - self._regime_proven_at > HEARTBEAT_S
            )
            if not (lapsed or write_refused):
                return
            if not self._regime_lapse_exposure_or_unknown():
                return
            self._regime_lapse_paged = True
            reason = self.LIVE_REGIME_LAPSED_TEXT if lapsed else self.LIVE_REGIME_UNPROVEN_TEXT
            body = f"{reason}. {self.LIVE_REGIME_LAPSE_BODY}"
            self.session._say("critical", self.LIVE_REGIME_LAPSE_TITLE, body, "regime-lapse")
        except Exception:  # noqa: BLE001 - alert failure never raises into or blocks the veto path
            logger.exception("IBKR live regime lapse page failed")

    def _live_regime_veto(self, act: bool, *, write_refused: bool = True) -> str | None:
        """Risk (12-28) on Security 218be1e2 s.1: in LIVE mode every automated write (entries,
        exits, own cancels, stop raises) needs the pin cash AND a fresh broker TradingType-S
        readback of cash. An invalid pin, an observed drift / conflict / missing value, no
        proof within LIVE_REGIME_WINDOW_S of entering the unproven state, or a once-valid
        proof with no fresh heartbeat for LIVE_REGIME_STALE_LATCH_S latches every write: the
        durable all-writes HOLD (survives a restart; only the reviewed operator clear
        releases it; a late proof never does) and a critical page with a fixed reason.
        Before a deadline writes are refused, not latched (unproven, or a proof older than
        HEARTBEAT_S). Driven
        by require_write, the account refresh, connect and every supervisor tick. Paper mode
        is not touched (its tuple gate pins cash|regt; entries check the readback)."""
        if self.settings.allow_live is not True:
            return None
        if self._all_writes_latch is not None:
            return self._all_writes_latch
        state, why = self._live_regime_state()
        if state == "latch" and act:
            self._latch_all_writes(why or self.LIVE_REGIME_BROKER_TEXT)
            return self._all_writes_latch
        if state == "window" and act:
            self._maybe_page_regime_lapse(why, write_refused=write_refused)
        return why

    def _live_regime_tick(self) -> None:
        """Each supervisor pass (connected or not): the timeout / staleness latch needs no write."""
        try:
            self._live_regime_veto(True, write_refused=False)
        except Exception:  # noqa: BLE001 - the supervisor never dies; the write path re-checks
            logger.exception("IBKR live regime check failed")

    def hold_all_writes(self, why: str) -> None:
        """Risk pre-ruling (strict B): the engine's first completed failed proof of a filled
        probe latches every write here (same generation, no grace, no retry)."""
        self._latch_all_writes(why)

    def _coverage_lost(self) -> str | None:
        """Risk R1: strict stop coverage is void at once while the connection is down, the
        upstream is lost or the current generation is not yet reconciled (no proof is read
        on such a connection; a reconnect re-verifies read-only)."""
        s = self.session
        if not s.connected() or s.upstream_lost or s.reconciled_generation != s.connection_generation:
            return ("stop coverage unverifiable: the IBKR connection is lost or not yet reconciled "
                    f"(generation {s.connection_generation})")
        return None

    POST_PROBE_HANDOFF = PROBE_STAFFED_TEXT     # risk RULING on 3179d2b: the exact staffed text

    def _post_probe_lost(self, force: str | None = None) -> str | None:
        """Risk R1, synchronous: once the probe went out, ANY change of the connection
        generation it was sent on (socket loss, 1100/1101/1102, a reconnect) holds every new
        write, including replaces and own cancels, for the staffed direct-broker route: a
        durable HELD (CAS from this process's own RUNNING only) and a critical page. Never
        cleared in-process; a restart is held too (no post-probe admission in this release)."""
        if self._post_probe_hold is not None:
            return self._post_probe_hold
        s = self.session
        if force is None and (not self._probe_sent or (s.connection_generation == self._probe_gen
                                                       and s.connected() and not s.upstream_lost)):
            return None
        why = force or (f"the connection changed after the probe (generation {self._probe_gen} -> "
                        f"{self.session.connection_generation})")
        # fixed controlled text (generation numbers, an exception type name), then the same
        # page-safety filter as the latch (security S-B2-1; lead on B3)
        # S-B6-3 (b): the variable first, then the fixed suffix (never cut off by a long why)
        why = _page_safe(why, 200, default="the connection changed after the probe")
        why = f"{why}: every write held for the staffed broker route"
        self._post_probe_hold = self._interlock_hold = why
        if self._after_close(why):                                     # Risk K2: no write, no page
            self._interlock_armed = False
            return why
        path = wil.interlock_path(self.orders)
        verified = False
        if path is not None and self._interlock_armed:
            try:
                wrote = self._owner_cas(path, str(self._interlock_nonce), wil.HELD, expect=wil.RUNNING, why=why[:300],
                                prior=wil.RUNNING, post_probe=True)
                back, _ = wil.read_record(path)
                # lead ruling on B3: verified only by a read-back equal to the record this CAS wrote
                verified = isinstance(wrote, dict) and isinstance(back, dict) and back == wrote and bool(
                    back.get("post_probe")) and back.get("state") == wil.HELD
                if verified:
                    self._own_hold_rec = back
                else:
                    self._hold_unsaved = True      # Risk K3: a read-back that is not exact
            except Exception:  # noqa: BLE001 - a changed record is never overwritten; held in-process
                self._hold_unsaved = True          # Risk K3: the HELD write failed
                logger.exception("IBKR write interlock: post-probe HELD not saved")
        # an all-writes latch whose durable HOLD this process already read back also counts
        verified = verified or self.durable_hold_verified() is True
        self._post_probe_verified = self._post_probe_verified or verified is True
        self._interlock_armed = False
        # lead ruling on B3: the staffed checklist only on a read-back-verified HELD; else the
        # reason and Risk's exact local-only text (no checklist, no stopped / flat / login)
        # risk on 3721d2e (7): exactly one receipt on this path (no second generic page)
        self.session._say("critical", "IBKR probe: connection changed, all writes held",
                          self._hold_receipt(why, verified), "post-probe-held")
        return why

    def _release_held(self) -> str | None:
        """Risk (9): no automatic or resolve SELL release (and no new write) unless this
        process holds its own RUNNING interlock record, re-read now. Any change holds."""
        path = wil.interlock_path(self.orders)
        if path is None:
            return None
        if self._interlock_hold:
            return self._interlock_hold
        if not self._interlock_armed or not wil.own_running(path, self._interlock_nonce):
            why = "the write interlock record changed or is not this process's own"
            if self._interlock_armed:
                self._interlock_hold = why
                self._interlock_armed = False
                self._page_interlock(why)
            return why
        return None

    def _latch_held(self) -> bool:
        """W8b-2/W8g: evidence not (yet) in the DB, or a failed write: no automatic release."""
        if self._latch_failed or self._release_held():
            return True
        try:
            return bool(self.orders.pending_latches()) and bool(self.orders.replay_latches())
        except Exception:  # noqa: BLE001 - unknown = held
            return True

    def _raw_of(self, perm: int, client_id: int, order_id: int) -> dict[str, Any] | None:
        r = self._raw.get(("p", int(perm))) if perm else None
        if r is not None and order_id and (r["order_id"], r["client_id"]) != (int(order_id), int(client_id)):
            return None        # W6: the same permId under another (or no) client/order: no proof
        if r is None and order_id:
            r = self._raw.get(("o", int(client_id), int(order_id)))
            if r is not None and perm and r["perm"] and r["perm"] != int(perm):
                return None
        if r is not None and r["gen"] != self.session.connection_generation:
            return None        # W6: this connection's callbacks only (else the completed-orders row)
        return r

    def _raw_terminal(self, t: Any) -> bool:
        perm = int(t.order.permId or t.orderStatus.permId or 0)
        r = self._raw_of(perm, t.order.clientId, t.order.orderId)
        return r is not None and r["status"] in _PROVEN_TERMINAL

    def _completed_terminal(self, t: Any) -> bool:
        """A positive completed-orders row (with its cumulative) says this order is done."""
        perm = int(t.order.permId or t.orderStatus.permId or 0)
        row = self._completed_rows.get(perm) if perm else None
        return (row is not None and row.get("gen") == self.session.connection_generation   # W7b
                and row["status"] in _PROVEN_TERMINAL and row["account"] == self.account
                and row["con"] == int(getattr(t.contract, "conId", 0) or 0))

    def _bump_con(self, contract: Any) -> None:
        con = int(getattr(contract, "conId", 0) or 0)
        self._con_epoch[con] = self._con_epoch.get(con, 0) + 1

    def _mark(self, con: int) -> tuple[int, int, int, int, int]:
        """What a proof of ``con`` must not see move: the connection generation, the
        contract's order/fill epoch, the raw-status epoch, and (risk on 3179d2b (3)) every
        unsolicited position change of the contract or of an unknown contract."""
        return (self.session.connection_generation, self._con_epoch.get(int(con), 0), self._raw_epoch,
                self._pos_epoch.get(int(con), 0), self._pos_unknown)

    async def _positions(self, what: str = "reqPositions") -> list[Any]:
        """N5: a newly requested positions snapshot; unknown raises. Position events during
        the request that the returned snapshot does not contain exactly move the mark."""
        try:
            async with self._positions_lock:      # Risk: the capture boundary is inside the key lock
                self._last_positions = None
                self._positions_cut = None
                gen = self.session.connection_generation
                pos_mark0 = (dict(self._pos_epoch), self._pos_unknown)
                cap: list[Any] = []
                self._pos_captures.append(cap)
                got: list[Any] | None = None
                unmatched = False
                try:
                    got = _strict_list(await self._pos_request(what), what)
                finally:
                    self._pos_captures.remove(cap)
                    unmatched = self._settle_capture(cap, got)
                if why := _positions_unsound(got):       # risk on 3179d2b (class sweep): one strict intake
                    raise BrokerError("timeout", f"IBKR {what}: {why}: unknown, not evidence", uncertain=True,
                                      path=f"ibkr:{what}")
                self._last_positions = got
                acct = str(self.account or "")
                if (
                    acct
                    and gen == self.session.connection_generation
                    and not unmatched
                    and (self._pos_epoch, self._pos_unknown) == pos_mark0
                    and self._pos_unknown == 0
                ):
                    flat = all(
                        (q := _dec(getattr(p, "position", None))) is not None and q == 0
                        for p in got
                        if not (pa := str(getattr(p, "account", "") or "")) or pa == acct
                    )
                    self._positions_cut = (gen, float(self.session._mono()), self._sig, flat)
        except BaseException:
            self._last_positions = None
            self._positions_cut = None
            raise
        self._short_seen(got)                   # Risk S4: sync, never raises, entry-only
        return got

    async def _refresh_open(self) -> list[Any]:
        """Server re-read of every open order in the account (all clients; does not bind):
        https://interactivebrokers.github.io/tws-api/open_orders.html. N5: no list = raise."""
        try:
            async with self._open_lock:           # Risk: the raw boundary (seq0) is inside the key lock
                self._open_orders_cut = None
                if (why := self._open_tainted()) is not None:
                    raise BrokerError("uncertain", f"IBKR reqAllOpenOrders: {why}", path="ibkr:reqAllOpenOrders")
                gen = self.session.connection_generation
                seq0 = self._raw_open_seq
                seq_d = self.session.transport_seq
                cut: dict[str, int] = {}

                def at_dispatch() -> None:
                    # Risk on c30a336 (R1): the generation, the physical socket and the raw-row
                    # boundary at the actual SDK dispatch (after pacing). A change since the
                    # read began refuses before anything is sent.
                    if (self.session.connection_generation != gen or self.session.transport_seq != seq_d
                            or self._open_tainted() is not None):
                        raise BrokerError("uncertain", "IBKR reqAllOpenOrders: the connection changed before "
                                          "dispatch; not sent", path="ibkr:reqAllOpenOrders")
                    cut.update(seq0=self._raw_open_seq, seq_d=self.session.transport_seq)
                try:
                    trades = _strict_list(await self._req(self.ib.reqAllOpenOrdersAsync, "reqAllOpenOrders",
                                                          at_dispatch=at_dispatch), "reqAllOpenOrders")
                except BrokerError as e:
                    if e.kind == "timeout" and "seq_d" in cut:
                        self._open_timed_out(cut["seq_d"], _safe_reason(str(e)))
                    raise
                seq0 = cut["seq0"]
                # the raw rows delivered from this request's dispatch to its end (copied, immutable);
                # None when the connection changed meanwhile (no wire proof from this read)
                wire = [dict(r) for r in self._raw_open_log if r["seq"] > seq0]
                if (why := self._open_tainted()) is not None:      # timed out meanwhile (another caller)
                    raise BrokerError("uncertain", f"IBKR reqAllOpenOrders: {why}", path="ibkr:reqAllOpenOrders")
            same = gen == self.session.connection_generation and all(r["gen"] == gen for r in wire)
            out = _OpenRows(wire=tuple(wire) if same else None, gen=gen)
            for t in trades:
                if not self._in_account(t.order):
                    continue
                self._seen[order_id_of(t.order, t.orderStatus)] = gen
                self._learn_perm(t)
                if not self._ours(getattr(t.order, "orderRef", ""), t.order.clientId,
                                  t.order.permId or t.orderStatus.permId):
                    self._foreign_seen(f"order:{t.order.permId or t.orderStatus.permId or t.order.orderId}",
                                       f"open order not from this bot: {_page_order(t)}")
                out.append(t)
            acct = str(self.account or "")
            if same and acct and gen == self.session.connection_generation:
                flat = all(
                    server_status(t) in _PROVEN_TERMINAL
                    and str(getattr(getattr(t, "orderStatus", None), "status", "") or "") in _PROVEN_TERMINAL
                    for t in out
                ) and all(
                    str(r.get("status") or "") in _PROVEN_TERMINAL
                    for r in wire
                    if not (ra := str(r.get("account") or "")) or ra == acct
                )
                self._open_orders_cut = (gen, float(self.session._mono()), self._sig, flat)
            return out
        except BaseException:
            self._open_orders_cut = None
            raise

    def _open_timed_out(self, seq: int, cause: str = "") -> None:
        """30 Dec 2026 (Gateway: openOrderEnd never came, 4 times in 6 h). The read failed
        closed. ib_async keys every reqAllOpenOrders on the one "openOrders" key and leaves the
        timed-out future and results behind (wrapper.startReq / _endReq): drop them, and taint
        this PHYSICAL socket (session.transport_seq; a 1100/1102 generation bump is the same
        socket). A late End can end a later read early and callbacks carry no request id, so
        no later open-order read on this socket is complete inventory (Risk on 259f76c (1)):
        every one is refused, which refuses admission, repair, modify and the freeze clear
        alike, until a new socket reconciles. No retry here (Risk rejected a same-socket
        retry). Lead 30 Dec: the tainted socket is closed once (bounded, _taint_close) so the
        supervisor's new socket can reconcile; without it no order read, exits included, works
        until a restart. Risk on b3ed837 (1): ``seq`` is the socket the request was
        DISPATCHED on; a timeout that lands after that socket was replaced taints nothing
        current (the old socket is gone) and closes nothing."""
        if seq != self.session.transport_seq:     # the SDK reset its request futures on that close
            logger.warning("IBKR reqAllOpenOrders timed out on a connection that was already replaced; "
                           "the current connection is not tainted")
            return
        w = getattr(self.ib, "wrapper", None)
        for name in ("_futures", "_results"):
            box = getattr(w, name, None)
            if isinstance(box, dict):
                box.pop("openOrders", None)
        if self._open_taint != seq:
            self._open_taint = seq
            self._open_taint_why = (cause or "no answer")[:200]
            self.session.block_entries(
                "open_orders_timeout", "an open-order read timed out on this connection",
                "IBKR open-order read timed out",
                "An open-order read went unanswered. No open-order read on this connection counts as "
                "complete until a new gateway connection reconciles; new trades paused.")
            self.session.account_unproven("an open-order read timed out on this connection", quiet=True)
            self._taint_close(seq)
        logger.warning("IBKR reqAllOpenOrders timed out: open-order reads on this connection are refused "
                       "until a new connection reconciles")

    def _taint_close(self, seq: int) -> None:
        """Close the tainted socket ``seq`` for the supervisor to replace: once per taint, at
        most OPEN_TAINT_CLOSES_MAX per process and OPEN_TAINT_CLOSE_GAP_S apart (Risk 30 Dec). The close waits for the
        order-write lock, so it never lands between a write's checks and its socket write. The
        new socket proves nothing until its resync reconciles (session.ready, the reconcile
        gate); only that clears the taint (_open_taint_reconciled). Past the limit: no close,
        the socket stays tainted (every open-order read refused) and the operator is paged."""
        if self._taint_close_task is not None and not self._taint_close_task.done():
            return

        async def close() -> None:
            async with self._write_lock:
                if not (self._open_taint == seq == self.session.transport_seq and self.session.connected()):
                    return                           # already replaced (or closed): nothing to do
                if self._taint_closes >= OPEN_TAINT_CLOSES_MAX:
                    self.session.block_entries(
                        "open_orders_close_limit", "open-order reads timed out past the reconnect limit",
                        "IBKR open-order reads: reconnect limit reached",
                        "Open-order reads kept timing out; no further reconnects for this. No open-order "
                        "read on this connection is trusted, so exits that need one are refused too. "
                        "Check the gateway; a service restart is needed.")
                    return
                now = float(self.session._mono())
                if self._taint_close_at is not None and not (now - self._taint_close_at >= OPEN_TAINT_CLOSE_GAP_S):
                    # Risk 30 Dec: closes closer than the gap (or a clock that does not advance)
                    # are not retried: the socket stays tainted and the operator is paged
                    self.session.block_entries(
                        "open_orders_close_spacing", "open-order reads timed out again within 300 s of a reconnect",
                        "IBKR open-order reads: timed out again soon after a reconnect",
                        "An open-order read timed out again less than 300 s after the last forced reconnect. "
                        "No further reconnect for this; no open-order read on this connection is trusted, so "
                        "exits that need one are refused too. Check the gateway; a service restart is needed.")
                    return
                self._taint_close_at = now
                self._taint_closes += 1
                logger.warning("IBKR closing the connection: an open-order read timed out (%d/%d)",
                               self._taint_closes, OPEN_TAINT_CLOSES_MAX)
                # lead 30 Dec: the close keeps the reason naming the open-order read
                cur = str(self.session.status_reason or "")
                self.session.close_socket(cur if "reqAllOpenOrders" in cur else
                                          "open-order read timed out (ibkr:reqAllOpenOrders); the tainted "
                                          "socket was closed once to reconnect")
        try:
            self._taint_close_task = asyncio.get_running_loop().create_task(close())
        except RuntimeError:
            pass

    def _open_tainted(self) -> str | None:
        """Why no open-order read on this socket is complete inventory (None: it can be)."""
        if self._open_taint is not None and self._open_taint == self.session.transport_seq:
            return (f"an earlier read timed out on this connection (reqAllOpenOrders: {self._open_taint_why}); "
                    "it never proves complete inventory")
        return None

    def _open_taint_reconciled(self, gen: int) -> None:
        """A reconciled generation on a NEW socket ends the taint (its resync read every open
        order afresh on that socket)."""
        if self._open_taint is not None and self._open_taint != self.session.transport_seq:
            self._open_taint = None
            self.session.unblock_entries("open_orders_timeout")

    def _learn_perm(self, trade: Any) -> None:
        ref = getattr(trade.order, "orderRef", "") or ""
        perm = int(trade.order.permId or trade.orderStatus.permId or 0)
        if ref and perm and trade.order.clientId == self.settings.client_id:
            rec = self.orders.lookup(ref)
            if rec is not None and not rec.perm_id and ref.endswith(bracket.STOP_SUFFIX):
                # Security 1a (31 Dec 2026): a bracket stop's permId is learned only from an
                # echo linked to its durable parent (never from a detached or look-alike row)
                g = next((x for x in self.orders.bracket_groups(open_only=False)
                          if x["ref"] + bracket.STOP_SUFFIX == ref), None)
                pid = getattr(trade.order, "parentId", None)
                if g is None or not (type(pid) is int and g["parent_id"] > 0 and pid == g["parent_id"]):
                    return                     # no durable parent to compare (no group): never written
                if (why := self._stop_learn_gap(trade, rec, g)) is not None:
                    logger.warning("IBKR bracket %s: the stop's permanent id is not learned (%s)", g["symbol"], why)
                    return
                if not rec.order_id or not g["stop_id"]:
                    self._zero_id_learned.add(ref)     # Risk S3 on 25c56c4: bookkeeping, never anchor authority
            if rec is not None and not rec.perm_id:
                self._perm_written[ref] = "a later broker read or event"
                self.orders.record_ids(ref, order_id=trade.order.orderId, perm_id=perm)

    def _stop_learn_gap(self, trade: Any, rec: Any, g: dict[str, Any]) -> str | None:
        """Risk R4 on d57e38f: why a linked-looking bracket stop callback is not this group's
        exact stop (None: it is), before any order id or permId is written. Fixed texts."""
        o, st = trade.order, trade.orderStatus
        try:
            oid = int(getattr(o, "orderId", 0) or 0)
            if rec.order_id and rec.order_id != oid:
                return "its order id differs from the durable record"
            if g["stop_id"] and oid != g["stop_id"]:
                return "its order id is not the group's stop"
            # lead on 204a952: a crash after the stop frame went out but before its order id
            # was saved leaves both durable ids 0; the stop's send record (its ref, client and
            # the group row, written before the first frame) and the parentId equal to the
            # durable parent's order id (checked by the caller) tie the callback to the group.
            # A known non-zero id is never contradicted (above); the parent's id never passes.
            if oid <= 0 or oid == int(g.get("parent_id") or 0):
                return "its order id is not the group's stop"
            # lead on 204a952: an order id already held by another order of this client
            # (any ref but the stop's own) is never this stop's
            if any(r != rec.client_order_id for r in self.orders.refs_with_order_id(int(rec.client_id), oid)):
                return "its order id belongs to another order of this client"
            if not (rec.order_id or g["stop_id"]) and g.get("stop_transmit") is not True:
                return "its send record does not prove the stop was transmitted"   # Security S9 on 25c56c4
            acct = str(self.account or "")
            if not acct or str(getattr(o, "account", "") or "") != acct:
                return "its account is not the pinned account"
            if int(getattr(trade.contract, "conId", 0) or 0) != g["con_id"]:
                return "its contract is not the group's"
            if (getattr(o, "action", "") != "SELL" or getattr(o, "orderType", "") != "STP"
                    or Decimal(str(getattr(o, "totalQuantity", ""))) != Decimal(str(g["qty"]))
                    or Decimal(str(getattr(o, "auxPrice", ""))) != Decimal(str(g["stop_price"]))):
                return "it is not the group's SELL STP at the group's quantity and stop price"
            # Security S9 on 25c56c4: both SDK perms positive and equal (a zero is never dropped)
            po, ps = int(getattr(o, "permId", 0) or 0), int(getattr(st, "permId", 0) or 0)
            if po <= 0 or ps <= 0 or po != ps:
                return "its permanent ids conflict"
            pf = g.get("parent_fill") if isinstance(g.get("parent_fill"), dict) else {}
            if po in {int(g.get("parent_perm") or 0), int(pf.get("perm") or 0)}:
                return "its permanent id is the parent's"
            if any(r != rec.client_order_id for r in self.orders.refs_with_perm(po)):
                return "its permanent id belongs to another order"
            ppm, par = int(getattr(o, "parentPermId", 0) or 0), int(g.get("parent_perm") or 0)
            if ppm and par and ppm != par:
                return "its parent permanent id conflicts with the durable parent's"   # Risk ruling 5
        except (TypeError, ValueError, ArithmeticError, KeyError):
            return "its fields are unreadable"
        return None

    def _linked_perm_gap(self, stop: Any, trades: Any, g: dict[str, Any], known: Any) -> str | None:
        """Risk S3 on 25c56c4: why a linked read does not prove the stop's exact permanent
        identity for a linked anchor or automatic pin (None: it does): the durable stop perm
        is positive and owned by the stop's row alone, and both SDK perms (order and status),
        the received raw orderStatus perm and every raw open-order row's perm equal it. A perm
        learned at the zero-id crash boundary is recovery bookkeeping only (no anchor)."""
        sref, cid = g["ref"] + bracket.STOP_SUFFIX, int(self.settings.client_id)
        if type(known) is not int or known <= 0:
            return "the stop's permanent id is not durably recorded"
        if sref in self._zero_id_learned:
            return "the stop's permanent id was learned at the no-echo crash boundary (no anchor)"
        try:
            if list(self.orders.refs_with_perm(known)) != [sref]:
                return "the stop's permanent id is not owned by its durable record alone"
            wire = getattr(trades, "wire", None)
            rows = [] if wire is None else bracket._wire_rows(stop, bracket.BracketGroup.from_row(g), cid, wire)
            rx = (getattr(trades, "status_rx", None) or {}).get((cid, int(g["stop_id"])))
            seen = [getattr(stop.order, "permId", None), getattr(stop.orderStatus, "permId", None),
                    None if rx is None else rx.get("perm"), *(r.get("perm") for r in rows)]
        except Exception as e:  # noqa: BLE001 - unproved
            return f"the stop's permanent ids could not be read ({type(e).__name__})"
        if not rows or any(type(v) is not int or v != known for v in seen):
            return "the stop's permanent ids on this read are not all its durable permanent id"
        return None

    async def _resync(self) -> None:
        """After every (re)connect / restore: open orders, completed orders, executions,
        positions, account/portfolio subscription (IBKR restart procedure)."""
        if self._bootstrap_pending is not None and not self._proof_marked:
            self._proof_tripwire()      # risk da1 (1): before the first broker evidence request
        try:
            await self._resync_reads()
        except asyncio.CancelledError:
            if self._bootstrap_pending is not None and self._proof_begun:
                self._hold_after_dispatch("the start proof was cancelled after it began")
            raise

    async def _resync_reads(self) -> None:
        gen = self.session.connection_generation
        opens = await self._refresh_open()
        self._completed_known, self._completed_retry_at = False, None
        if self.session.marker().kind != "stop":
            await self._load_completed()
        else:   # read-only API mode: never answered (3 and 9 Dec), so not asked; unknown = refuse
            logger.warning("IBKR completed orders not requested (read_only marker); missing orders stay unknown")
        completed = list(self._completed) if self._completed_known else None
        execs, proof, _why = await self._exec_proof(strict=True)   # W8e: a journal write failure fails the resync
        self._gen_execs = proof if proof is not None and proof["gen"] == gen else {
            "failed": _why or "the executions request's connection changed"}
        try:
            self.orders.replay_latches()                  # W8g: evidence a previous process did not get into the DB
        except Exception as e:  # noqa: BLE001 - stays pending = every automatic release held
            logger.warning("IBKR pending sell evidence not replayed: %s", type(e).__name__)
        positions = await self._positions()
        await self._check_clock()
        await self._settle_all()
        if self._stage2_on():                 # Stage 2 item 5: freeze until it agrees (Stage 1 unchanged)
            self._reconcile(gen, opens, completed, execs, positions)
        # No account request here: ib_async subscribed during connectAsync, and a second
        # subscribe never completes on the real Gateway. get_account proves freshness.

    async def _settle_all(self) -> None:
        """After a (re)connect: try the N1 proof for every unreleased own SELL (completed
        orders included), so a sell that ended while we were away is released without an
        operator. Never sends; skipped while an order write holds the lock; unknown = kept."""
        if self._write_lock.locked():
            return
        try:
            intents = self.orders.open_sell_intents()
        except Exception:  # noqa: BLE001 - stays reserved
            return
        cons = {int(c or 0): sym for sym, _q, c in intents.values() if int(c or 0)}
        if not cons:
            return
        async with self._write_lock:
            for con, sym in sorted(cons.items()):
                try:
                    await self._settle_sells(sym, con)
                except Exception as e:  # noqa: BLE001 - stays reserved (fail closed)
                    logger.info("IBKR sell proof after reconnect not available for %s: %s", sym, e)

    async def _load_completed(self) -> bool:
        """Today's completed orders, bounded by request_timeout. The real Gateway never
        answers in read-only API mode (error 321) and write mode is unproven, so a timeout or
        error is not "no completed orders": it leaves ``_completed_known`` False, a resync
        still finishes, and every lookup that would read a miss as "gone" refuses instead."""
        gen = self.session.connection_generation   # W7b: proof rows of this connection only
        try:
            async with self._completed_lock:  # ib_async keys it "completedOrders": one at a time
                got = await self._req(lambda: self.ib.reqCompletedOrdersAsync(False), "reqCompletedOrders",
                                      refused_321=True)
        except BrokerError as e:
            logger.warning("IBKR completed orders unavailable (%s); missing orders stay unknown", e)
            got = None
        if not isinstance(got, (list, tuple)) or self.session.connection_generation != gen:
            # N5: no answer is not "no completed orders"; W9c: and no earlier row is proof now;
            # R15: nor is an earlier list known now (a miss must not read as "not today")
            self._completed_rows, self._completed_at = {}, None
            self._completed_known, self._completed = False, []
            logger.warning("IBKR completed orders gave no list; missing orders stay unknown")
            return False
        self._completed = list(got)
        rows: dict[int, dict[str, Any]] = {}
        for t in self._completed:      # N1: snapshot proof rows as served (terminal is final)
            row = self._completed_row(t)
            if row is not None:
                row["gen"] = gen
                if row["status"] in _PROVEN_TERMINAL and row["account"] == self.account and row["action"] == "SELL":
                    self._latch(perm=row["perm"], client_id=row["client_id"], order_id=row["order_id"],
                                filled=row["filled"], terminal=True, ref=row["ref"], con_id=row["con"],
                                status=row["status"])
                rows[row["perm"]] = row
        # W9c: proof candidates come only from this full response (conflict history lives in
        # the durable latch); a row from an earlier response never authorises a release
        self._completed_rows = rows
        self._completed_known = True
        self._completed_at = self.session._mono()
        return True

    @staticmethod
    def _completed_row(t: Any) -> dict[str, Any] | None:
        """A completed-orders row is proof only with its authoritative cumulative
        (Order.filledQuantity; ib_async's completed OrderStatus.filled is always 0)."""
        o = t.order
        perm = int(getattr(o, "permId", 0) or getattr(t.orderStatus, "permId", 0) or 0)
        fq, total = _dec(getattr(o, "filledQuantity", None)), _dec(o.totalQuantity)
        if not perm or fq is None or total is None:        # W9a: a bad cumulative is latched, not skipped
            return None
        return {"perm": perm, "status": str(t.orderStatus.status or ""), "filled": fq,
                "con": int(getattr(t.contract, "conId", 0) or 0), "account": getattr(o, "account", "") or "",
                "ref": getattr(o, "orderRef", "") or "", "client_id": int(o.clientId or 0),
                "order_id": int(getattr(o, "orderId", 0) or 0),
                "action": str(o.action or "")}

    async def _journal_executions(self, *, strict: bool = False) -> list[Any]:
        """N5: today's executions into the journal; no list answer raises (strict: so does
        a journal write failure)."""
        fills = _strict_list(await self._req(self.ib.reqExecutionsAsync, "reqExecutions"), "reqExecutions")
        for fill in fills:
            self._journal(fill, strict=strict)
        return list(fills)

    def session_close_stamped(self, day: date) -> bool | None:
        """Scheduler hook H5 (30 Dec 2026): whether the durable store already holds a
        qualifying AFTER-CLOSE coverage stamp of ``day`` (pdt_gate rule (a): after_close and
        at or after the calendar close, on that New York date). None = unreadable."""
        from stock_agent.ibkr import pdt_gate

        try:
            close = pdt_gate.close_utc(day)
            for at, after_close, _w, _x, _q in self.orders.exec_coverage(day):
                t = datetime.fromisoformat(at)
                if after_close and t.tzinfo is not None and t >= close and t.astimezone(cal.ET).date() == day:
                    return True
            return False
        except Exception:  # noqa: BLE001 - unreadable = not known (the hook then runs it)
            return None

    def _reused_clock(self) -> tuple[datetime, tuple[int, int, int]] | None:
        """Scheduler hook H1: the client's existing positive clock proof, reused instead of a
        new reqCurrentTime when it still holds on this transport/generation/epoch with no
        clock block (_clock_proof_ok) and was judged at most CLOCK_WINDOW_S ago (the same
        freshness the rolling-window rule uses); the time is _beat_clock's extrapolation
        (judged instant plus monotonic elapsed; None on a wall-clock step). Read only."""
        judged, proof = self._clock_last_judged, self._clock_last_proof
        if judged is None or proof is None or not self._clock_proof_ok(proof):
            return None
        try:
            age = float(self.session._mono()) - judged[1]
        except Exception:  # noqa: BLE001
            return None
        if not 0 <= age <= CLOCK_WINDOW_S:
            return None
        at = self._beat_clock()
        return None if at is None else (at, proof)

    async def reconcile_session_close(self, *, stop: Callable[[], bool] | None = None) -> str:
        """Lead PDT ruling P1 (29 Dec 2026): the read-only post-close execution
        reconciliation that writes the durable execution-coverage stamp of today's New York
        session. Sends nothing; no order path. Live only (paper: False, no stamp).

        One coherent cut (Risk U1/U2, 29 Dec 2026): a positively proven gateway clock (Risk
        R5) whose New York date is a session ``s`` is read FIRST; ``after_close`` is that
        clock at or after the calendar close of ``s`` (so the execution request is sent
        after the close). Then the send high-water and, after the execution read, the event
        mark (fills, order changes, corrections, position changes, the connection) are
        pinned; the reads are a strict execution read with a strict journal write
        (https://www.interactivebrokers.com/docs/tws-api/doc/order-management/execution-details),
        all-client open orders, completed orders known and positions. After the last read:
        the same connection, the same event mark, a still-proven clock on the same New York
        date; the stamp is written only if no send was logged since the pin (atomically,
        orders_store). Exposure comes from this cut: the journal (just reconciled), the open
        BUY orders of this read, unresolved intents and any position of this read bought
        today. Refused (False, nothing written): an execution or a journalled fill today
        whose account is not this account (Risk U3: an empty acctNumber is not pinned
        evidence), a foreign execution, a short position, or a non-durable store.
        Raises only what the reads raise (the scheduler hook contains it).

        Result (scheduler hook H4, 30 Dec 2026): STAMP_AFTER_CLOSE only when a stamp with
        after_close True was written (rule (a)); STAMP_PRE_CLOSE when a stamp was written
        from a clock still before the close (it may serve rule (b); the hook keeps retrying);
        STAMP_NONE when nothing was written. ``stop`` (the scheduler's: shutdown began, or
        protective work is pending or running; review J3) is checked before EVERY request:
        true abandons with STAMP_NONE, no stamp, before any further request.

        Requests and locks (review H1/H2, J2/J3, 30 Dec 2026): it issues NO clock request:
        both clock reads reuse the client's existing positive proof (_reused_clock: proof
        still holding and judged at most CLOCK_WINDOW_S ago); none fresh = STAMP_NONE, retried
        later (normal clock-fault handling elsewhere is unchanged). Its requests are the
        strict executions read, all-client open orders, completed orders and positions, each
        the client's standard one bounded by settings.request_timeout through _req. No lock is
        held across requests: each takes only its own key lock (_open_lock, _completed_lock,
        _positions_lock; executions none) for that one request. So it can contend with
        protective work, bounded by one standard request per lock (at most request_timeout),
        and the stop check keeps it from starting another request while protective work is
        pending; a change by protective work in between refuses the stamp (event mark,
        generation).

        Session and dispatch (review K1/K2, 30 Dec 2026): it runs only on an ALREADY-ready
        session (_session_ready_now: started, connected, reconciled for the current
        generation, no resync running), else STAMP_NONE; it never calls _started, so it never
        connects, resyncs or (through a resync) asks the clock. ``stop``, the generation and
        readiness are re-checked again at each request's actual dispatch point, inside _req
        after the key lock and the pacing wait (the completed-orders wrapper included), via
        the _DISPATCH_GATE context variable set for this call only and bound to the task
        running it (review M1): abandoned there, the request is not sent, the result is
        STAMP_NONE and nothing is stamped. Every other caller of those read helpers, and
        every other task (a child or callback created during the reconcile, which inherits
        the variable, included), is not gated (unchanged)."""
        none = STAMP_NONE
        halt = stop if stop is not None else (lambda: False)
        if getattr(self.settings, "allow_live", None) is not True:
            return none
        if (getattr(self.fills, "persistent", False) is not True
                or getattr(self.orders, "persistent", False) is not True):
            return none
        if not self._session_ready_now():        # K1: never connects, resyncs or asks the clock
            return none
        gen = self.session.connection_generation

        def gate(_what: str) -> None:            # K2: re-checked at the dispatch point itself
            if halt() or gen != self.session.connection_generation or not self._session_ready_now():
                raise _DispatchAbandoned(_what)
        token = _DISPATCH_GATE.set((asyncio.current_task(), gate))   # M1: bound to this task
        try:
            return await self._reconcile_session_close(halt, gen)
        except _DispatchAbandoned:
            return none
        finally:
            _DISPATCH_GATE.reset(token)

    def _session_ready_now(self) -> bool:
        """Review K1: an ALREADY-ready session: started, connected, reconciled for the
        current generation (no resync pending) and no resync running. Read only."""
        s = self.session
        try:
            lock = getattr(s, "_resync_lock", None)
            return bool(s.started and s.connected() and s.ready
                        and not (lock is not None and lock.locked()))
        except Exception:  # noqa: BLE001 - unknown = not ready
            return False

    async def _reconcile_session_close(self, halt: Callable[[], bool], gen: int) -> str:
        from stock_agent.ibkr import pdt_gate
        from stock_agent.ibkr.mapping import bot_symbol, server_status

        none = STAMP_NONE
        reused = self._reused_clock()                        # J2: never a clock request of its own
        if reused is None:
            return none
        clock, proof = reused
        day = clock.astimezone(cal.ET).date()
        if cal._hours(day) is None:
            return none
        after = clock >= pdt_gate.close_utc(day)            # U1: proven BEFORE the execution request
        seq = self.orders.send_high_water()                 # U2: pinned before the reads
        if halt():
            return none
        fills = await self._journal_executions(strict=True)
        mark = self.probe_event_mark()                      # U2: after the read's own journal writes
        if halt():
            return none
        opens = await self._refresh_open()
        if halt() or not await self._load_completed():
            return none
        if halt():
            return none
        positions = await self._positions()
        if (reused := self._reused_clock()) is None:
            return none
        clock2, proof2 = reused
        if (proof2 is None or not self._clock_proof_ok(proof2) or gen != self.session.connection_generation
                or self.probe_event_mark() != mark or clock2.astimezone(cal.ET).date() != day):
            return none
        for fill in fills:
            ex = fill.execution
            if (ex.acctNumber or "") != self.account:
                return none                      # U3: not positively this account
            if not self._ours(getattr(ex, "orderRef", "") or "", ex.clientId, ex.permId):
                return none                      # foreign activity: no coverage from this read
        activities = [a for a in self.fills.activities()
                      if datetime.fromisoformat(str(a["transaction_time"])).astimezone(cal.ET).date() == day]
        if any(a.get("account") != self.account or a.get("foreign") for a in activities):
            return none
        if pdt_gate.evidence_gap(self.fills, self.account, day) is not None:
            return none                          # Risk V1: an unfiltered effective row is not pinned
        held: set[str] = set()
        for p in positions:
            if p.account != self.account:
                continue
            qty = _dec(p.position)
            if qty is None or qty < 0:
                return none
            if qty > 0:
                held.add(bot_symbol(p.contract).upper())
        working = [t for t in opens if self._in_account(t.order) and server_status(t) not in _PROVEN_TERMINAL]
        buys = [(getattr(t.order, "orderRef", "") or str(getattr(t.order, "orderId", "")), bot_symbol(t.contract))
                for t in working if str(getattr(t.order, "action", "")).upper() == "BUY"]
        shown = {getattr(t.order, "orderRef", "") or "" for t in opens}
        buys += [(ref, f"?{ref}") for ref in self.orders.open_intents() if ref not in shown]
        loose, per = pdt_gate.exposure_by_symbol(activities, day, buys)
        exposure = loose + sum(per.values()) + len((held & pdt_gate.bought_today(activities, day)) - set(per))
        if not self.orders.stamp_exec_coverage(day, at=clock2, after_close=after, working=len(working),
                                               exposure=exposure, send_seq=seq):
            return none
        return STAMP_AFTER_CLOSE if after else STAMP_PRE_CLOSE

    async def _require_completed(self, what: str) -> None:
        """A lookup miss only means "not today" once completed orders are known. An
        unanswered request is retried at most once a minute so reads stay bounded."""
        if self._completed_known:
            return
        now = self.now()
        if self._completed_retry_at is not None and now < self._completed_retry_at:
            loaded = False
        else:
            self._completed_retry_at = now + timedelta(seconds=60)
            loaded = await self._load_completed()
        if not loaded:
            raise BrokerError("timeout", f"IBKR completed orders unknown; cannot resolve {what}",
                              uncertain=True, path="ibkr:reqCompletedOrders")

    async def _check_clock(self) -> datetime:
        """Read time for the account view, with a defined behaviour for a drifting gateway
        clock: reqCurrentTime round trips spaced CLOCK_SPACING_S, each compared with the local
        (NTP) clock at its midpoint. Rolling window (Risk 29 Dec): CLOCK_SAMPLES fresh samples
        seed it (first check, a new generation, history older than CLOCK_WINDOW_S, or after any
        failed sample, which also fails this check); otherwise one fresh sample plus the latest
        CLOCK_SAMPLES - 1 of the same generation. The worst signed delta of those is kept in
        ``clock_skew_s``, so an out-of-bounds fresh sample counts at once. Beyond
        MAX_CLOCK_SKEW_S (+1 s rounding, + half the round trip) new trades pause with a
        critical alert and the local clock is used; exits still go. Back within bounds the
        pause clears. The gateway time is never silently trusted. Serialized: ib_async keys
        every reqCurrentTime future "currentTime", so overlapping samples would orphan one."""
        return (await self._check_clock_proven())[0]

    async def _check_clock_proven(self) -> tuple[datetime, tuple[int, int, int] | None]:
        """(time, proof): proof is POSITIVE clock evidence from this very check (Risk R5),
        (transport, generation, clock epoch) of a judged in-bounds window with no clock fault
        state left, else None (ambiguous socket, skew, a bad measurement, the close limit,
        no verdict across a reconnect). Callers re-check it with _clock_proof_ok after their
        last await before relying on it."""
        async with self._clock_lock:
            got = await self._check_clock_locked()
        if got[1] is not None:
            self._clock_last_proof = got[1]
            # R14: the judged instant (local wall, just validated against the gateway) and
            # its monotonic time; the beat clock extrapolates from here, never reads wall alone
            self._clock_last_judged = (self.now().astimezone(timezone.utc), float(self.session._mono()))
            self.stream.clock_proven()            # rule 4: a provisional first beat is judged
        return got

    def _beat_clock(self) -> datetime | None:
        """Rule 4: the proven clock for heartbeat plausibility, only while the latest clock
        proof still holds on this transport/generation/epoch with no clock block (a judged
        in-bounds window), else None (no beat counts). R14: the last judged instant plus the
        monotonic time elapsed since; if the wall clock has stepped away from that by more
        than MAX_CLOCK_SKEW_S, None (the proof token alone carries no time)."""
        judged = self._clock_last_judged
        if judged is None or not self._clock_proof_ok(self._clock_last_proof):
            return None
        try:
            elapsed = float(self.session._mono()) - judged[1]
            if elapsed < 0:
                return None
            proven = judged[0] + timedelta(seconds=elapsed)
            if abs((self.now().astimezone(timezone.utc) - proven).total_seconds()) > MAX_CLOCK_SKEW_S:
                return None                                  # a wall-clock step: no time, no credit
            return proven
        except Exception:  # noqa: BLE001 - unknown clock = no credit
            return None

    def _clock_proof_ok(self, proof: tuple[int, int, int] | None) -> bool:
        return (proof is not None
                and proof == (self.session.transport_seq, self.session.connection_generation, self._clock_epoch)
                and not any(k in self.session.entry_blocks for k in CLOCK_BLOCKS))

    async def _check_clock_locked(self) -> tuple[datetime, tuple[int, int, int] | None]:
        gen = self.session.connection_generation
        if self._clock_ambiguous():
            # No request on this socket and no verdict: local (trusted) time, entries stay
            # vetoed; a rate-limited close may now be due. Readers (resync, exits) go on.
            self._clock_close()
            return self.now().astimezone(timezone.utc), None
        priors = self._clock_priors(gen)
        self._clock_win = list(priors)
        fresh: list[tuple[float, int, float, float]] = []
        while True:
            sample, gw, mid = await self._clock_sample(gen)
            fresh.append(sample)
            if self.session.connection_generation != gen:
                # No verdict across a reconnect: nothing kept, the pause state left as it is,
                # local time returned. The new generation is unreconciled until its own
                # resync, whose check reseeds; callers' generation guards see the change too.
                self._clock_win = []
                self._clock_epoch += 1
                return mid.astimezone(timezone.utc), None
            if abs(sample[2]) > MAX_CLOCK_SKEW_S + 1.0 + sample[3]:
                self._clock_win = []                  # only a fresh 3-sample seed clears it
                self.clock_skew_s = sample[2]
                self._clock_skew_block(sample[2])
                return mid.astimezone(timezone.utc), None
            priors = self._clock_priors(gen, priors)
            self._clock_win = list(priors) + fresh
            if len(self._clock_win) >= CLOCK_SAMPLES:
                break
        judged = self._clock_win[-CLOCK_SAMPLES:]
        worst = max((w[2] for w in judged), key=abs)
        allowance = max(w[3] for w in judged)
        gw_last, mid_last = gw, mid
        self.clock_skew_s = worst
        if abs(worst) > MAX_CLOCK_SKEW_S + 1.0 + allowance:    # (each was within its own bound)
            self._clock_win = []
            self._clock_skew_block(worst)
            return mid_last.astimezone(timezone.utc), None
        self.session.unblock_entries("clock_skew")
        if self._clock_measure_bad and len(fresh) >= CLOCK_SAMPLES:
            self._clock_measure_bad = False     # R6: a pure 3-good reseed, no reconnect needed
            self.session.unblock_entries("clock_measure")
        if self._clock_fault_seq is not None and not self._clock_close_exhausted:
            self._clock_fault_seq = None          # a clean 3-sample seed on a NEW connection
            self.session.unblock_entries("clock_ambiguous")
        if any(k in self.session.entry_blocks for k in CLOCK_BLOCKS):
            return gw_last.astimezone(timezone.utc), None
        return gw_last.astimezone(timezone.utc), (self.session.transport_seq, gen, self._clock_epoch)

    def _clock_priors(self, gen: int, priors: Any = None) -> list[tuple[float, int, float, float]]:
        """THE rolling-window rule (Risk 29 Dec), one place: the CLOCK_SAMPLES - 1 latest earlier
        samples count only if every one is from this generation (so this socket) and at most
        CLOCK_WINDOW_S old now (monotonic); otherwise none count and the check seeds fresh."""
        want = CLOCK_SAMPLES - 1
        got = list(self._clock_win[-want:] if priors is None else priors)
        now_m = self._clock_mono()
        if len(got) == want and all(w[1] == gen and 0 <= now_m - w[0] <= CLOCK_WINDOW_S for w in got):
            return got
        return []

    async def _clock_sample(self, gen: int) -> tuple[tuple[float, int, float, float], datetime, datetime]:
        """One spaced reqCurrentTime: ((sent mono, gen, signed delta, half RTT), gw, mid). A
        timeout or malformed reply empties the window and marks a late answer possible."""
        gw, tx, rx, rtt = await self._clock_request()
        mid = tx[0] + (rx[0] - tx[0]) / 2
        return (tx[1], gen, (gw - mid).total_seconds(), rtt / 2), gw, mid

    async def _clock_request(self) -> tuple[datetime, Any, Any, float]:
        """THE one reqCurrentTime round trip, for every clock path (check samples and
        get_clock): spaced, sent, then validated. (gw, tx, rx, monotonic rtt). Sent and then
        unanswered, cancelled or malformed: _clock_fault on the transport it was SENT on.
        Answered with wall and monotonic elapsed disagreeing: _clock_measure_fault."""
        await self._clock_space()
        self._clock_tx = self._clock_rx = None
        self._clock_tx_seq = None
        try:
            gw = await self._req(self._send_clock, "reqCurrentTime")
            if not isinstance(gw, datetime) or gw.utcoffset() is None:
                raise BrokerError("bad_response", "gateway time was not timezone-aware", path="ibkr:reqCurrentTime")
            tx, rx = self._clock_tx, self._clock_rx
            if tx is None or rx is None:
                raise BrokerError("bad_response", "gateway time round trip not measured", path="ibkr:reqCurrentTime")
        except BaseException as e:
            self._clock_win = []
            if self._clock_tx_seq is not None:    # sent: unanswered, cancelled or malformed
                self._clock_fault(f"{type(e).__name__}", self._clock_tx_seq)
            raise
        rtt = rx[1] - tx[1]                          # monotonic transport round trip
        wall = (rx[0] - tx[0]).total_seconds()
        if rtt < 0 or abs(wall - rtt) > CLOCK_ELAPSED_TOL_S:
            self._clock_measure_fault()              # answered: vetoed, but not ambiguous
            raise BrokerError("bad_response", "local wall and monotonic clocks disagree over a round trip",
                              path="ibkr:reqCurrentTime")
        return gw, tx, rx, rtt

    def _clock_ambiguous(self) -> bool:
        return self._clock_fault_seq is not None and self._clock_fault_seq == self.session.transport_seq

    def _clock_measure_fault(self) -> None:
        """Risk R6: an answered reply whose round trip cannot be trusted (local wall and
        monotonic elapsed disagree). Entries vetoed (sticky, paged once) and the permit
        revoked through the same path as every clock fault; the socket is not ambiguous, so
        no close: a pure 3-good reseed clears it."""
        self._clock_win = []
        self._clock_epoch += 1
        self._clock_measure_bad = True
        self.session.block_entries(
            "clock_measure", "local clocks disagreed over a gateway clock round trip",
            "IBKR clock measurement failed",
            "Local wall and monotonic clocks disagreed over a gateway clock round trip. New trades "
            "paused until three good samples; exits and stops still attempted.")
        self.session.account_unproven("a gateway clock measurement failed", quiet=True)
        logger.warning("IBKR clock measurement failed: local clocks disagreed")

    def _clock_fault(self, kind: str, seq: int) -> None:
        """THE clock-fault entry point (Risk R1/R2), for every reqCurrentTime path: the
        request was sent (on transport ``seq``) and timed out, was cancelled in flight, or
        answered malformed. That physical socket's clock is ambiguous: entries vetoed
        (sticky, paged once), the permit revoked, the window emptied, then a rate-limited
        close. Exits, own cancels and stop upkeep are untouched. R7: a request sent on a
        socket since replaced poisons nothing: the new socket never carried it."""
        self._clock_win = []
        self._clock_epoch += 1
        if seq != self.session.transport_seq:
            logger.warning("IBKR clock request failed (%s) on a connection already replaced", kind)
            return
        self._clock_fault_seq = seq
        self.session.block_entries(
            "clock_ambiguous", "a gateway clock request failed on this connection",
            "IBKR gateway clock request failed",
            "A gateway clock request went unanswered or was malformed. New trades paused until a "
            "new gateway connection proves the clock again; exits and stops still attempted.")
        self.session.account_unproven("a gateway clock request failed on this connection", quiet=True)
        logger.warning("IBKR clock request failed (%s); this connection's clock is ambiguous", kind)
        self._clock_close()

    def _clock_close(self) -> None:
        """Close the ambiguous socket for the supervisor to replace (rate-limited). The close
        waits for the order-write lock, so it never lands between a write's checks and its
        socket write; acks in flight are then resolved by the new connection's resync,
        exactly as after any other reconnect."""
        if not self._clock_ambiguous() or self._clock_close_exhausted:
            return
        if self._clock_close_task is not None and not self._clock_close_task.done():
            return
        if (len(self._clock_closes) < CLOCK_FAULT_CLOSES_MAX and self._clock_closes
                and float(self.session._mono()) - self._clock_closes[-1] < CLOCK_FAULT_CLOSE_GAP_S):
            return                                   # cheap pre-filter; decided under the lock
        seq = self.session.transport_seq

        async def close() -> None:
            async with self._write_lock:
                # R7: the limits are checked and the close counted HERE, at the actual close
                # (the lock wait may have been long), synchronously with the disconnect
                if not (self._clock_fault_seq == seq == self.session.transport_seq and self.session.connected()):
                    return
                if self._clock_close_exhausted:
                    return
                if len(self._clock_closes) >= CLOCK_FAULT_CLOSES_MAX:
                    self._clock_close_exhausted = True
                    self._clock_epoch += 1               # uniform with every clock fault (R9 audit)
                    self.session.account_unproven("gateway clock faults exceeded the reconnect limit",
                                                  quiet=True)
                    self.session.block_entries(
                        "clock_close_limit", "gateway clock faults exceeded the reconnect limit",
                        "IBKR gateway clock faults: reconnect limit reached",
                        "Gateway clock requests kept failing; no further reconnects for this. New trades "
                        "stay paused until the service restarts; exits and stops still attempted.")
                    return
                now = float(self.session._mono())
                if self._clock_closes and now - self._clock_closes[-1] < CLOCK_FAULT_CLOSE_GAP_S:
                    return
                self._clock_closes.append(now)
                logger.warning("IBKR closing the connection: gateway clock request failed")
                self.session._safe_disconnect()
        try:
            self._clock_close_task = asyncio.get_running_loop().create_task(close())
        except RuntimeError:
            pass

    def _clock_skew_block(self, worst: float) -> None:
        """Risk R9: skew is a clock fault like the others: the window emptied (by callers),
        the epoch bumped (every earlier proof token void) and the permit revoked."""
        self._clock_epoch += 1
        self._clock_win = []
        self.session.account_unproven("gateway clock out of bounds", quiet=True)
        self.session.block_entries(
            "clock_skew", f"gateway clock off by {worst:+.0f} s",
            "IBKR gateway clock disagrees with the server clock",
            f"Gateway time is {worst:+.0f} s from the server's clock (limit {MAX_CLOCK_SKEW_S:.0f} s). "
            "New trades paused; exits and stops still attempted. Check the gateway host's time sync.")

    async def _clock_space(self) -> None:
        """Hold (under _clock_lock) until CLOCK_SPACING_S has passed since the last
        reqCurrentTime on this client, whatever the generation (an upstream bump keeps the
        socket). Monotonic; a clock that runs backwards waits the full interval."""
        if self._clock_sent is None or self._clock_spacing_s <= 0:
            return
        gap = self._clock_mono() - self._clock_sent
        wait = self._clock_spacing_s if gap < 0 else self._clock_spacing_s - gap
        if wait > 0:
            await self._clock_sleep(min(wait, self._clock_spacing_s))

    def _send_clock(self) -> Any:
        """Send one reqCurrentTime, stamping the send time first (a dropped or timed-out
        sample still spaces the next one). Risk R3: wall and monotonic time are stamped at
        the actual send (after any pacing wait) and at the actual receive (the future's
        completion), so the round trip is the transport's, not the queue's."""
        self._clock_rx = None
        self._clock_tx_seq = self.session.transport_seq     # R7: the transport it went out on
        self._clock_tx = (self.now(), self._clock_mono())
        self._clock_sent = self._clock_tx[1]
        fut = asyncio.ensure_future(self.ib.reqCurrentTimeAsync())
        fut.add_done_callback(lambda _f: setattr(self, "_clock_rx", (self.now(), self._clock_mono())))
        return fut

    async def _capture(self, what: str, gen: int, send: Callable[[int], None],
                       cancel: Callable[[int], None]) -> Any:
        """One request-scoped read: rows for this reqId only, until its own end marker."""
        self._refuse_after_close_began(what)
        self._rows.install(self.ib.wrapper)
        await self._paced(what)
        req_id = self.ib.client.getReqId()
        cap = self._rows.open(req_id, gen, "multi" if what == "reqAccountUpdatesMulti" else "summary")
        try:
            send(req_id)
            await self._req(lambda: cap.done, what)
        finally:
            self._rows.close(cap)        # later rows for this id are discarded
            try:
                cancel(req_id)
            except Exception as e:  # noqa: BLE001 - a failed cancel never hides the read result
                logger.warning("IBKR cancel %s failed: %s", what, e)
        return cap

    async def _account_view(self) -> tuple[list[Any], Any, datetime]:
        """_account_bundle without the spend read (callers that never size a BUY)."""
        rows, summary, sent_at, _read = await self._account_bundle()
        return rows, summary, sent_at

    async def _account_bundle(self) -> tuple[list[Any], Any, datetime, Any]:
        """This refresh's account bundle: one reqAccountSummary (summary tags + $LEDGER:ALL)
        captured by its own reqId up to its own end (see account_proof), plus only the
        stream's readiness/regime/-S rows (StreamProof.mapper_rows), which have no summary
        tag. No second reqAccountUpdatesMulti: connectAsync already holds one whose rows
        share ib.accountValues keys with the stream. No answer means unknown: BrokerError,
        never a cache. Returns rows, the capture, the send time of the request and, live,
        this refresh's own request-scoped Multi read (_spend_multi; None otherwise). Risk S2
        (29 Dec 2026): the read travels only in this return value, so a concurrent refresh
        can never swap it; callers pass it to spend_proof explicitly and re-check it after
        their last await. self._spend_read is a record for diagnostics and tests only and
        is never read by a decision."""
        async with self._account_lock:
            self._account_rows = []           # unknown until this read is proven
            gen = self.session.connection_generation
            sent_at = self.now()
            import time as _time
            sent_mono = _time.monotonic()
            c = self.ib.client
            summary = await self._capture(
                "reqAccountSummary", gen, lambda r: c.reqAccountSummary(r, "All", ACCOUNT_SUMMARY_TAGS),
                c.cancelAccountSummary)
            if self.session.connection_generation != gen:
                raise BrokerError("network", "connection changed during the account read", path="ibkr:account")
            if not summary.rows:
                raise BrokerError("bad_response", "account view incomplete: no summary values",
                                  path="ibkr:accountSummary")
            # Amounts only from this summary; readiness and regime only from the stream.
            merged = {k: r for k, r in summary.rows.items() if k[0] not in STREAM_ONLY}
            for r in self.stream.mapper_rows():
                if r.tag in STREAM_ONLY or (r.tag, r.currency) not in merged:
                    merged[(r.tag, r.currency)] = r
            self._account_rows = list(merged.values())
            # lead A1 on 3179d2b: what clear_account_reason judges, with its own send time
            self._clear_summary, self._clear_summary_mono = summary, sent_mono
            read = None
            if self.settings.allow_live is True:     # Risk 29 Dec 2026: the live spend proof
                read = await self._spend_multi(gen)
            self._spend_read = read                  # record only (diagnostics, tests)
            return self._account_rows, summary, sent_at, read

    async def _spend_multi(self, gen: int) -> SimpleNamespace:
        """Risk ruling 29 Dec 2026 (spend proof): one request-scoped
        reqAccountUpdatesMulti(pinned account, model "", ledgerAndNLV=False) per refresh,
        caller holds _account_lock. The capture is installed before the send (_capture),
        keeps only rows on its own request id up to its own End, and is always cancelled.
        Pinned from send through use: transport, connection generation and stream
        incarnation. Never raises a read failure: the reason is kept and only BUYs are
        refused (exits, stops and cancels never read this). Warning 2100 on our own
        request id is informational; any other error code on it refuses the read.
        https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates"""
        token = (self.session.transport_seq, gen, self.stream.incarnation)
        read = SimpleNamespace(rows=[], token=token, sent=float(self.session._mono()), ended=None, why=None,
                               req_id=None)
        seen: list[tuple[Any, Any]] = []

        def on_error(req_id: Any, code: Any, *_rest: Any) -> None:
            seen.append((req_id, code))
        ev = getattr(self.ib, "errorEvent", None)
        if ev is not None:
            ev += on_error
        c = self.ib.client
        try:
            cap = await self._capture(
                "reqAccountUpdatesMulti", gen,
                lambda r: c.reqAccountUpdatesMulti(r, self.settings.account, "", False),
                c.cancelAccountUpdatesMulti)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - no answer = no spend proof (BUY only)
            read.why = f"the request-scoped account read failed ({type(e).__name__})"
            return read
        finally:
            if ev is not None:
                ev -= on_error
        read.ended, read.req_id = float(self.session._mono()), cap.req_id
        if any(r == cap.req_id and str(code).strip() != "2100" for r, code in seen):
            read.why = "the request-scoped account read returned an error"
        elif cap.foreign:
            read.why = "the request-scoped account read carried another account or a model"
        elif cap.conflict:
            read.why = "the request-scoped account read carried conflicting rows"
        elif cap.generation != self.session.connection_generation or not cap.ended:
            read.why = "the request-scoped account read did not end on this connection"
        read.rows = list(cap.rows.values())
        return read

    SPEND_NEGATIVE_TITLE = "IBKR proven negative USD"

    def _spend_negative(self, reason: str | None) -> None:
        """A proven negative USD wallet or settled cash (lead + Risk 29 Dec 2026): the
        durable "spend_negative" latch is written first, then the page. Entry-only: BUY
        admission is refused (no permit); exits, stops and own cancels are untouched. Not
        cleared by a later positive reading, a reconnect or a restart: only by an operator
        (clear_spend_negative). A latch write failure still holds entries in-process."""
        detail = f"spend proof: {reason or 'proven negative USD'}"
        body = ("The live account shows negative USD cash. New trades held; exits still attempted. "
                "An operator must review the account and clear spend_negative.")
        try:
            new = not self.orders.spend_negative_open() and self.orders.latch_spend_negative(
                f"spend_negative:{datetime.now(timezone.utc).isoformat()}", detail, at=datetime.now(timezone.utc))
        except Exception as e:  # noqa: BLE001 - fail closed
            logger.exception("IBKR spend_negative latch write failed: %s", e)
            self.session.block_entries("spend_negative", f"{detail}; latch not saved", self.SPEND_NEGATIVE_TITLE, body)
            return
        if new:
            logger.warning("IBKR spend_negative latched: %s", detail)
        self.session.block_entries("spend_negative", detail, self.SPEND_NEGATIVE_TITLE, body)

    SHORT_POSITION_TITLE = "IBKR short stock position"

    def _short_seen(self, positions: list[Any]) -> None:
        """Risk S4 (29 Dec 2026): a negative (short) stock quantity on the live account in
        any fresh positions read. The durable "short_position" latch is written first, then
        one page. Entry-only: every BUY is refused, so nothing ever tries to cover it;
        exits, stops and own cancels on other holdings are untouched. Not cleared by a
        later flat reading, a reconnect or a restart: only by an operator
        (clear_short_position). A latch write failure still holds entries in-process.
        Never raises (it runs inside reads that exits use). The position callback:
        https://www.interactivebrokers.com/docs/tws-api/doc/accounts/positions (that page
        does not say a negative pos is a short; any negative stock quantity latches)."""
        if self.settings.allow_live is not True:
            return
        try:
            shorts = sorted({bot_symbol(p.contract) for p in positions
                             if p.account == self.account and getattr(p.contract, "secType", "") == "STK"
                             and (_dec(p.position) or Decimal(0)) < 0})
        except Exception as e:  # noqa: BLE001 - unknown = held in-process
            logger.exception("IBKR short position check failed: %s", e)
            shorts = ["unknown"]
        if not shorts:
            return
        detail = "short stock position: " + ", ".join(shorts)
        body = ("The live account shows a short stock position. New trades held; nothing will try to cover it; "
                "exits on other holdings still attempted. An operator must review the account and clear "
                "short_position.")
        try:
            now = datetime.now(timezone.utc)
            new = not self.orders.short_position_open() and self.orders.latch_short_position(
                f"short_position:{now.isoformat()}", detail, at=now)
        except Exception as e:  # noqa: BLE001 - fail closed
            logger.exception("IBKR short_position latch write failed: %s", e)
            self.session.block_entries("short_position", f"{detail}; latch not saved", self.SHORT_POSITION_TITLE,
                                       body)
            return
        if new:
            logger.warning("IBKR short_position latched: %s", detail)
        self.session.block_entries("short_position", detail, self.SHORT_POSITION_TITLE, body)

    def clear_short_position(self, *, by: str) -> int:
        """Operator clear of the short_position latch (after reviewing the account); entries
        resume only after the next fully verified refresh, which re-reads positions."""
        n = self.orders.clear_short_position(by=by, at=datetime.now(timezone.utc))
        self.session.unblock_entries("short_position")
        logger.warning("IBKR short_position cleared by %s (%d entries)", by, n)
        return n

    def clear_spend_negative(self, *, by: str) -> int:
        """Operator clear of the spend_negative latch (after reviewing the account); entries
        resume only after the next fully verified refresh, which re-reads the spend proof."""
        n = self.orders.clear_spend_negative(by=by, at=datetime.now(timezone.utc))
        self.session.unblock_entries("spend_negative")
        logger.warning("IBKR spend_negative cleared by %s (%d entries)", by, n)
        return n

    def spend_proof(self, at: datetime, read: Any) -> Any:
        """The live USD spend proof for a BUY (settled_usd.SpendProof), from the caller's
        own request-scoped Multi read (_account_bundle; passed explicitly, never looked up
        on self: Risk S2). Usable only on the same
        transport, connection generation and stream incarnation it was sent on, within
        SPEND_PROOF_MAX_AGE_S of its SEND (older than its End), with the stream's rule-4
        liveness valid, judged now: callers call it again after their last await, right
        before use. Callers bound BUY room by it with min() only."""
        from stock_agent.ibkr import settled_usd as su

        if read is None:
            return su.SpendProof(su.REFUSED, source="multi", reason="no request-scoped account read in this refresh")
        if read.why is not None:
            return su.SpendProof(su.REFUSED, source="multi", reason=read.why)
        if read.token != (self.session.transport_seq, self.session.connection_generation, self.stream.incarnation):
            return su.SpendProof(su.REFUSED, source="multi",
                                 reason="the connection or the account stream changed since the account read")
        age = float(self.session._mono()) - read.sent        # the send is older than the End: it governs
        if not 0 <= age <= SPEND_PROOF_MAX_AGE_S:
            return su.SpendProof(su.REFUSED, source="multi", reason="the request-scoped account read is too old")
        if self.stream.reason() is not None:
            return su.SpendProof(su.REFUSED, source="multi", reason="the account stream liveness is not proven")
        proof = su.spend_proof(read.rows, account=self.settings.account, at=at, source="multi")
        if proof.shape is not None:      # an unobserved shape: logged once, digits masked, bounded
            seen = self.__dict__.setdefault("_spend_shapes_logged", set())
            key = (proof.reason, proof.shape)
            if key not in seen and len(seen) < SPEND_SHAPES_LOGGED_MAX:
                seen.add(key)
                logger.warning("IBKR spend proof refused (no BUY): %s; value shape %s", proof.reason, proof.shape)
        return proof

    def _hold_book(self) -> ExecBook:
        """The execution hold book, restored once from the durable order store before
        anything is recorded (R2, runtime review): a restart neither frees a fill nor holds
        a reflected one twice. Unreadable = entries refused (exits unaffected)."""
        if self._holds_store is not self.orders:
            self._holds_store = self.orders
            try:
                text = self.orders.get_state(HOLD_BOOK_KEY)
                if text is not None:
                    book = ExecBook(fee_minimum=_fee_minimum())
                    book.load(text, self.session._mono())
                    self.holds = book
                self._holds_bad = None
            except Exception as e:  # noqa: BLE001 - fail closed
                logger.exception("IBKR hold book unreadable: %s", e)
                self._holds_bad = f"hold book unreadable ({type(e).__name__})"
        return self.holds

    def _save_hold_book(self) -> str | None:
        try:
            self.orders.put_state(HOLD_BOOK_KEY, self.holds.dump(self.session._mono()),
                                  at=datetime.now(timezone.utc))
        except Exception as e:  # noqa: BLE001 - fail closed
            logger.exception("IBKR hold book not saved: %s", e)
            return f"hold book not saved ({type(e).__name__})"
        return None

    def _resolve_intent(self, ref: str, why: str) -> None:
        """R2: IBKR positively shows our order; its reservation now lives in the open-order
        read or the execution/cancel holds."""
        if not ref:
            return
        try:
            self.orders.resolve_intent(ref, why=why, at=datetime.now(timezone.utc))
        except Exception as e:  # noqa: BLE001 - unresolved stays reserved (fail closed)
            logger.exception("IBKR intent resolve failed: %s", e)

    def _journal(self, fill: Any, *, strict: bool = False) -> None:
        self._hold_book()
        try:
            ex = fill.execution
            if ex.acctNumber and ex.acctNumber != self.account:
                return
            if not self._ours(getattr(ex, "orderRef", ""), ex.clientId, ex.permId):
                self._foreign_seen(f"exec:{ex.execId}", f"execution not from this bot: {bot_symbol(fill.contract)} "
                                   f"{ex.side} {getattr(fill.contract, 'secType', '')} (identity in the server journal)")
            else:
                self._resolve_intent(getattr(ex, "orderRef", ""), f"execution perm {ex.permId}")
            if getattr(fill.contract, "secType", "") == "BAG":
                return  # combo parent executions are dropped; legs are kept (INTERFACES §7)
            self.fills.record_execution(fill.contract, ex)
            self._bump_con(fill.contract)    # N1a/N6: a fill or correction voids sell proofs in flight
        except RevisionConflict as rc:
            self._bump_con(fill.contract)
            self._exec_conflict(rc, strict=strict)   # Risk S2 on 25c56c4: kept, recorded, disqualifying
        except Exception as e:  # noqa: BLE001 - never let an event crash the loop
            self._bump_con(fill.contract)
            logger.exception("IBKR fill journal failed: %s", exc_name(e))
            # risk on 3179d2b (class sweep): an execution the journal does not hold (a non-finite /
            # non-positive quantity or price, or a write failure) is missing evidence: writes held
            why = f"an IBKR execution could not be journaled ({exc_name(e)})"
            self._interlock_fault(why)
            self.session._say("critical", "IBKR execution not journaled: writes held",
                              f"{why}. New orders, stops and replaces are held; reconcile at IBKR directly.",
                              "fill-journal")
            if strict:           # W5/N5: an operator reconcile needs every execution journaled
                raise BrokerError("guard", f"IBKR fill journal write failed ({type(e).__name__}): reconcile "
                                  "refused", path="ibkr:reqExecutions") from e
        try:
            mult = _dec(getattr(fill.contract, "multiplier", "") or 1) or Decimal(1)
            price = _dec(ex.price)
            if price is None:
                raise ValueError("execution without a price")
            changed = self.holds.record(ex.execId, ex.side, ex.shares, price * mult, self.session._mono(),
                                        self._order_key(ex.permId, ex.orderId, ex.clientId),
                                        con=int(getattr(fill.contract, "conId", 0) or 0))
            if changed:
                self._capital_event("execution", callback=True)
            rep = getattr(fill, "commissionReport", None)
            if rep is not None and getattr(rep, "execId", ""):
                self._on_commission(None, fill, rep)
        except Exception as e:  # noqa: BLE001 - fail closed: entries wait for the next refresh
            logger.exception("IBKR execution hold failed: %s", e)
            self._capital_event("execution not recorded")

    def _exec_conflict(self, rc: Any, *, strict: bool) -> None:
        """Risk S2 on 25c56c4: a same-execId revision is never journalled over the stored row.
        One insert-only orders-store record per index (the execId, the old and the new
        permId) keeps it; _cohort_gap refuses while any exists. Unsaved: STOP (writes held)."""
        val = json.dumps({"exec_id": rc.exec_id, "old": rc.old, "new": rc.new}, sort_keys=True, default=str)
        keys = [EXEC_CONFLICT_KEY + "id:" + rc.exec_id] + [
            EXEC_CONFLICT_KEY + f"perm:{int(p)}" for p in {rc.old.get("perm_id"), rc.new.get("perm_id")} if p]
        try:
            at = datetime.now(timezone.utc)
            saved = all(self.orders.put_state_once(k, val, at=at) is not None for k in keys)
        except Exception as e:  # noqa: BLE001 - unsaved = STOP
            saved, why = False, exc_name(e)
        else:
            why = "not read back"
        if not saved:
            msg = f"a revised IBKR execution could not be recorded ({why})"
            self._interlock_fault(msg)
            self.session._say("critical", "IBKR revised execution not recorded: writes held",
                              f"{msg}. New orders, stops and replaces are held; reconcile at IBKR directly.",
                              "exec-conflict")
            if strict:
                raise BrokerError("guard", f"{msg}: reconcile refused", path="ibkr:reqExecutions")
            return
        logger.warning("IBKR execution revised under the same execId: the journalled row is kept and the "
                       "revision recorded (the affected bracket proof is refused)")
        self.session._say("critical", "IBKR execution revised under the same execId",
                          "IBKR reported an execution again with different details. The journal keeps the "
                          "first record and the revision is recorded; the affected bracket stays unproven. "
                          "Reconcile at IBKR directly.", f"exec-conflict:{rc.exec_id}")

    def _exec_conflict_gap(self, exec_ids: Any, perms: Any) -> str | None:
        """Risk S2 on 25c56c4: why a cohort is disqualified by a recorded same-execId revision
        (None: no record of any of these execIds or permIds); unreadable refuses."""
        try:
            keys = [EXEC_CONFLICT_KEY + "id:" + str(e) for e in exec_ids] + [
                EXEC_CONFLICT_KEY + f"perm:{int(p)}" for p in perms if p]
            hit = any(self.orders.get_state(k) is not None for k in keys)
        except Exception as e:  # noqa: BLE001
            return f"the revised-execution records are unreadable ({type(e).__name__})"
        return "a revised execution with the same execId is on record (the journal keeps the first)" if hit else None

    @staticmethod
    def _order_key(perm_id: Any, order_id: Any, client_id: Any) -> str:
        return f"p{perm_id}" if perm_id else f"o{client_id}:{order_id}"

    def now(self) -> datetime:
        """Injected clock for id-map timestamps (tests), else wall clock in UTC."""
        return self._clock() if self._clock is not None else datetime.now(timezone.utc)

    def _on_order(self, trade: Any) -> None:
        """openOrder/orderStatus update the Trade in place and carry the permId once TWS
        assigns it (ib_async wrapper.openOrder/orderStatus:
        https://github.com/ib-api-reloaded/ib_async/blob/main/ib_async/wrapper.py); record it
        in the id map so a pending:<cid>:<oid> order (stock or combo) resolves to its permId."""
        try:
            self._learn_perm(trade)
        except Exception as e:  # noqa: BLE001 - never let an event crash the loop
            logger.exception("IBKR permId learn failed: %s", e)
        try:
            o, st = trade.order, trade.orderStatus
            ref = getattr(o, "orderRef", "") or ""
            status = str(getattr(st, "status", ""))
            key = self._order_key(getattr(o, "permId", 0) or getattr(st, "permId", 0), o.orderId, o.clientId)
            state = (o.action, str(o.totalQuantity), str(o.lmtPrice), str(getattr(o, "auxPrice", "")),
                     status, str(st.filled))
            if self._order_state.get(key) != state:   # re-reads of an unchanged order are no event
                self._order_state[key] = state
                self._bump_con(trade.contract)
                self._inv_epoch += 1
                self._capital_event(f"order {status or 'update'}")
            if status in _TERMINAL_STATUSES and self._ours(ref, o.clientId, getattr(o, "permId", 0)
                                                          or getattr(st, "permId", 0)):
                self._resolve_intent(ref, f"order {status}")
            self._hold_book()
            bound = self._open_debit(trade)
            debit = o.action == "BUY" or getattr(trade.contract, "secType", "") == "BAG"
            if debit and status in {"Cancelled", "ApiCancelled", "Inactive"} and bound is not None:
                # remaining is no longer working, but a last fill can race the cancel
                left = _dec(st.remaining) or Decimal(0)
                lmt = _price(abs(_dec(o.lmtPrice) or Decimal(0))) or Decimal(0)
                if left > 0 and lmt > 0:
                    mult = (Decimal(100) if getattr(trade.contract, "secType", "") == "BAG"
                            else _dec(getattr(trade.contract, "multiplier", "") or 1) or Decimal(1))
                    self.holds.hold_cancel(key, left * lmt * mult + stock_fee_reserve(left, lmt * mult,
                                                                                       _fee_minimum()),
                                           st.filled)
                self.session.seen_at_broker(ref)          # the race is in the cancel hold now
            elif debit and status == "Filled" and self.holds.order_filled(key) >= (_dec(st.filled) or Decimal(0)) > 0:
                self.session.seen_at_broker(ref)          # every share is an execution hold
        except Exception as e:  # noqa: BLE001 - fail closed
            logger.exception("IBKR order hold failed: %s", e)
            self._capital_event("order not recorded")

    def _on_exec(self, trade: Any, fill: Any) -> None:
        self._inv_epoch += 1                     # W5: an unsolicited fill (not request replay)
        self._journal(fill)

    def _on_commission(self, trade: Any, fill: Any, report: Any) -> None:
        self._hold_book()
        try:
            ident = (str(getattr(report, "execId", "")), str(getattr(report, "currency", "")),
                     str(getattr(report, "commission", "")))
            if ident not in self._fees_seen:          # a re-read of the same report is no event
                self._fees_seen.add(ident)
                if ident[1].upper() == "USD":
                    self.holds.commission(ident[0], getattr(report, "commission", None), self.session._mono())
                self._capital_event("commission", callback=True)   # non-USD: the fee reserve stays
        except Exception as e:  # noqa: BLE001 - fail closed
            logger.debug("IBKR commission hold: %s", e)
            self._capital_event("commission not recorded", callback=True)
        try:
            self.fills.record_commission(report)
        except Exception as e:  # noqa: BLE001
            logger.exception("IBKR commission journal failed: %s", e)
            return
        check = getattr(getattr(self, "options", None), "on_commission", None)
        if check is not None:
            try:
                check(report)
            except Exception as e:  # noqa: BLE001 - a fee check never breaks the event loop
                logger.exception("IBKR option fee check failed: %s", e)

    def _all_trades(self) -> list[Any]:
        seen: set[int] = set()
        out = []
        for t in list(self.ib.trades()) + list(self._completed):
            if id(t) in seen or not self._in_account(t.order):
                continue
            seen.add(id(t))
            out.append(t)
        return out

    def _find(self, order_id: str) -> Any | None:
        """Live (ib.trades()) beats completed; among equals the latest wins. A pending id
        keeps resolving by (clientId, orderId) after the permId arrives, and a perm id also
        matches the trade that was submitted under its pending id."""
        pend = parse_pending(order_id)
        live_ids = {id(t) for t in self.ib.trades()}
        best = None
        for t in self._all_trades():
            if pend is not None:
                hit = (t.order.clientId, t.order.orderId) == pend
            else:
                hit = order_id_of(t.order, t.orderStatus) == order_id
            if hit:
                self._learn_perm(t)
                if best is None or id(t) in live_ids or id(best) not in live_ids:
                    best = t
        return best

    def _view(self, trade: Any, *, open_ids: set[str] | None = None) -> BrokerOrder:
        oid = order_id_of(trade.order, trade.orderStatus)
        override = None
        if locally_cancelled_after_error(trade):
            if oid.startswith("pending:"):
                override = "rejected"
            elif open_ids is not None:
                override = None if oid in open_ids else "canceled"
        view = to_broker_order(trade, origin=self._origin(trade.order), status=override)
        perm = int(trade.order.permId or trade.orderStatus.permId or 0)
        if perm and perm in self._liquidated():
            view.source = LIQUIDATION_SOURCE
        return view

    def _liquidated(self) -> set[int]:
        fn = getattr(self.fills, "liquidated_perm_ids", None)
        return fn() if fn is not None else set()

    # ------------------------------------------------------------ account

    async def get_account(self):
        """One proven account view (see _account_view). Entries need this refresh to prove
        every permissive input (account_proof.proof_gaps), the mapper to accept it with a
        ready capacity and a regime, and the gateway clock in bounds; then the session's
        entry proof is renewed for this connection generation. Any failure, timeout or
        cancellation latches the entry-only block (exits still go). ``at`` is the oldest
        permissive input: the send time of this refresh's first request.
        https://www.interactivebrokers.com/docs/tws-api/doc/accounts/summary"""
        await self._started()
        self.session.require_read("account")
        gen = self.session.connection_generation
        token = self.stream.incarnation          # captured BEFORE the summary is sent
        epoch = self._capital_epoch              # any capital event after this voids issuance
        sent_mono = self.session._mono()
        quiet = False
        cap = None
        try:
            self._hold_book()
            rows, summary, sent_at, read = await self._account_bundle()
            for fill in await self._req(self.ib.reqExecutionsAsync, "reqExecutions") or []:
                self._journal(fill)              # request-scoped: foreign and missed fills too
            clock_at, clock_proof = await self._check_clock_proven()
            at = min(clock_at, sent_at).astimezone(timezone.utc)
            account = self._map(rows, at)
            gaps = proof_gaps(summary)
            if (why := self.stream.reason()) is not None:
                gaps.append(why)
            cap = getattr(account, "margin_capacity", None)
            if cap is None or not cap.ready or cap.regime is None:
                gaps.append("mapper: capacity not ready")
            if (state := self.stream.currency_state()) != "none":
                gaps.append(f"foreign-currency state {state}")
            if "clock_skew" in self.session.entry_blocks:
                gaps.append("gateway clock out of bounds")
            elif clock_proof is None:             # Risk R5: positive evidence, not absence of a block
                gaps.append(CLOCK_UNPROVEN_GAP)
            regime = self.stream.regime()
            pin = _pin_regime(self.settings.expected_regime)
            if pin is None:
                gaps.append("IBKR_EXPECTED_REGIME not set (margin_no_borrow | cash | regt | portfolio)")
            elif regime != pin:
                gaps.append(f"TradingType-S {regime or 'unknown'} is not the pinned {pin}")
            if self.settings.allow_live is True and (why := self._live_regime_veto(True, write_refused=False)) is not None:
                gaps.append(why)          # Risk (12-28): a live non-cash / drifted regime latches every write
            if self._last_capital_cb is not None and sent_mono - self._last_capital_cb < SETTLE_S:
                gaps.append(f"settling: an execution or commission arrived under {SETTLE_S:.0f} s "
                            "before the summary was sent")
            gaps += self._ledger_scope_gaps()
            spend = None
            if self.settings.allow_live is True:  # Risk 29 Dec 2026: BUYs only; exits never read it
                spend = self.spend_proof(at, read)
                if spend.state == "negative":
                    self._spend_negative(spend.reason)
                if spend.state != "proven":
                    gaps.append(f"spend proof: {spend.reason}")
            budget = None if gaps else await self._permit_budget(at)
            if self.stream.incarnation != token:
                gaps.append("account readiness changed during the refresh")
            if self.session.connection_generation != gen:
                gaps.append("connection changed during the account read")
            if self._capital_epoch != epoch:
                gaps.append("a capital event arrived during the refresh")
            if not gaps and budget is None:
                gaps.append("an open order has no executable bound")
            if not gaps:                 # R3: this refresh's open-order read may have latched
                gaps += [g for g in self._ledger_scope_gaps()       # Risk S4: and its positions read
                         if g.startswith(("foreign activity", "short_position"))]
            if not gaps and not self._clock_proof_ok(clock_proof):
                gaps.append(CLOCK_UNPROVEN_GAP)   # R5: re-checked after the last await
            if not gaps and spend is not None:   # Risk S2: age, token and liveness after the last await
                spend = self.spend_proof(at, read)
                if spend.state != "proven":
                    gaps.append(f"spend proof: {spend.reason}")
            if not gaps:
                commit_cost, commit_margin, seen, positions = budget
                live = spend is not None          # Risk S1: live releases need the Multi to show the debit
                self.holds.cover(cash=_usd(summary, "TotalCashValue"), positions=positions,
                                 sent=sent_mono, settle=SETTLE_S, gpv=_usd(summary, "GrossPositionValue"),
                                 settled=spend.settled if live else _usd(summary, "SettledCash"),
                                 wallet=spend.wallet if live else None, live=live)    # fully verified only
                if (why := self._holds_bad or self._save_hold_book()) is not None:
                    gaps.append(why)
                funds, excess = self._spend_limit(summary, commit_cost, commit_margin, self.holds.held(), spend)
                if funds is None:
                    gaps.append("a summary amount is not explicitly USD")
                elif funds <= 0 or excess <= 0:
                    gaps.append("no funds for entries in this refresh")
                    quiet = True
        except BaseException as e:
            self.session.account_unproven(f"account read failed: {type(e).__name__}")
            raise
        if not gaps and not self._clock_proof_ok(clock_proof):
            gaps.append(CLOCK_UNPROVEN_GAP)       # R5: and once more, right before issuing
        if gaps:
            self.session.account_unproven("account not proven: " + ", ".join(gaps),
                                          quiet=quiet or all(g in CLOCK_GAPS for g in gaps)
                                          or all(g.startswith(_TRANSIENT_GAPS) for g in gaps))
            if cap is not None and cap.ready:   # reporting and exits only; never sizes an entry
                account = account.model_copy(update={"margin_capacity": dataclasses.replace(cap, ready=False)})
        else:
            self.session.account_proven(EntryPermit(
                gen, token, regime, funds, sent_mono, sent_mono + ACCOUNT_PROOF_TTL_S, excess,
                capacity=cap, committed=commit_cost + self.holds.held(),
                options_today=self._options_today(at)), seen)
            if self._clock_proof_ok(clock_proof):         # R5: no baseline stamp without clock proof
                await self._s2_observe(summary, at)       # item 4: daily loss latch (never raises)
            else:
                self.session.account_unproven("account not proven: " + CLOCK_UNPROVEN_GAP, quiet=True)
        return account

    def _ledger_scope_gaps(self) -> list[str]:
        """Lead ruling R3: the ledger covers the whole account only in the owner-declared
        exclusive mode: a fresh trusted health marker whose settings file says exactly
        verified_by_operator (operator-attested, not a live read of the Gateway's master
        client id), the configured IBKR_CLIENT_ID pinned at 17, this socket's client id 17,
        and no unreviewed foreign activity. Otherwise the scope is unknown: no entries."""
        from stock_agent.ibkr.settings import EXCLUSIVE_CLIENT_ID

        gaps = []
        try:
            st = self.session._marker(self.settings.gateway_mode_file)
        except Exception as e:  # noqa: BLE001 - fail closed
            st = None
            gaps.append(f"ledger scope unknown: health marker check failed ({type(e).__name__})")
        if st is not None and not st.ok:
            gaps.append(f"ledger scope unknown: gateway settings not attested ({st.reason or st.kind})")
        if self.settings.client_id != EXCLUSIVE_CLIENT_ID:
            gaps.append(f"ledger scope unknown: IBKR_CLIENT_ID is not the pinned {EXCLUSIVE_CLIENT_ID}")
        live_id = getattr(getattr(self.ib, "client", None), "clientId", None)
        if live_id != EXCLUSIVE_CLIENT_ID:
            gaps.append(f"ledger scope unknown: this connection's client id is {live_id!r}, "
                        f"not {EXCLUSIVE_CLIENT_ID}")
        try:
            latched = self.orders.foreign_open()
        except Exception as e:  # noqa: BLE001 - unreadable latch = latched
            latched = [("unreadable", type(e).__name__, "")]
        if latched:
            gaps.append(f"foreign activity latched ({len(latched)}: {latched[0][1]}); "
                        "an operator must review and clear it")
        try:
            negative = self.orders.spend_negative_open()
        except Exception as e:  # noqa: BLE001 - unreadable latch = latched
            negative = [("unreadable", type(e).__name__, "")]
        if negative:
            gaps.append(f"spend_negative latched ({negative[0][1]}); an operator must review and clear it")
        if self.settings.allow_live is True:      # Risk S4: the durable short_position latch
            try:
                short = self.orders.short_position_open()
            except Exception as e:  # noqa: BLE001 - unreadable latch = latched
                short = [("unreadable", type(e).__name__, "")]
            if short:
                gaps.append(f"short_position latched ({short[0][1]}); an operator must review and clear it")
        return gaps

    def _foreign_seen(self, key: str, detail: str) -> None:
        """R3: an order or execution we did not originate. Durable latch first; the permit
        is voided either way (a latch write failure still stops entries now). Lead P4 on
        3179d2b: ``key`` (broker ids) goes only to the root-only latch and log; ``detail``
        (the page text) names symbol, side and kind, never a broker id."""
        try:
            new = self.orders.latch_foreign(key, detail, at=datetime.now(timezone.utc))
        except Exception as e:  # noqa: BLE001 - fail closed
            logger.exception("IBKR foreign-activity latch write failed (%s: %s): %s", key, detail, e)
            self.session.block_entries("foreign_activity", f"foreign activity ({detail}); latch not saved",
                                       "IBKR foreign activity", f"{detail}. New trades paused; exits still attempted.")
            self.session.account_unproven(f"foreign activity: {detail}", quiet=True)
            return
        if new:
            self.session.account_unproven(f"foreign activity: {detail}")
            logger.warning("IBKR foreign activity latched (%s): %s", key, detail)

    def _ours(self, ref: Any, client_id: Any, perm_id: Any) -> bool:
        """Originated by this bot: the id map holds the ref, from our client id, and the
        permId (when both known) matches. An orderRef alone proves nothing."""
        ref = str(ref or "")
        try:
            rec = self.orders.lookup(ref) if ref else None
        except Exception:  # noqa: BLE001
            return False
        try:
            perm, cid = int(perm_id or 0), int(client_id)
        except (TypeError, ValueError):
            return False
        return (rec is not None and cid == self.settings.client_id == rec.client_id
                and (not rec.perm_id or not perm or rec.perm_id == perm))

    def clear_intents(self, *, by: str, client_order_id: str | None = None) -> int:
        """Operator clear of unresolved write-ahead intents (R2), after checking IBKR."""
        n = self.orders.clear_intents(by=by, at=datetime.now(timezone.utc), client_order_id=client_order_id)
        logger.warning("IBKR write-ahead intents cleared by %s (%d)", by, n)
        return n

    async def entry_stage_action(self, *, by: str, **action: Any) -> dict[str, Any]:
        """F6/M3 operator stage action, the only way to change the durable stage, its caps
        or the stage 1 probe ticket (entry_fence.operator_action); logged with who and when.
        M9/M9a: a move to stage 1 or 2 needs, at the time of the action, a fresh reconciled
        read with no option position, no working or unresolved option order and no working
        stock BUY (all clients), and no unresolved write-ahead entry intent, so no stage 3
        option send or stock modify crosses the downgrade unaccounted."""
        stage = action.get("set_stage")
        if stage is not None and (not isinstance(stage, int) or stage > entry_fence.STAGE_CAP):
            raise ValueError(f"stage {stage} is not available in this release (hard cap: stage "
                             f"{entry_fence.STAGE_CAP})")
        if action.get("clear_rollback") or action.get("clean_boundary") is not None:
            extra = sorted(k for k in action if k not in ("clear_rollback", "clean_boundary"))
            if (action.get("clear_rollback") and action.get("clean_boundary") is not None) or extra:
                raise ValueError("clear_rollback and clean_boundary are each their own operator action "
                                 f"(not combined{' with ' + str(extra) if extra else ''}); nothing was changed")
            return await self._rollback_action(by, action)
        try:
            current = self.orders.fence_state()["stage"]
        except Exception:  # noqa: BLE001 - unknown: treat as a transition (gated)
            current = None
        if stage in (1, 2) and stage != current:
            await self._started()
            self.session.require_read("stage_action")
            async with self._write_lock:
                await self._no_option_inventory("stage_action", always=True)
                bad = []
                for t in await self._refresh_open() + list(self.ib.trades()):
                    if (getattr(t.contract, "secType", "") == "STK" and t.order.action == "BUY"
                            and self._in_account(t.order) and not self._broker_terminal(t)):
                        bad.append(t.order.orderRef or str(t.order.orderId))
                try:
                    unresolved = list(self.orders.open_intents())
                except Exception as e:  # noqa: BLE001 - unknown = refused
                    raise BrokerError("guard", f"IBKR entry intents unreadable ({type(e).__name__}); stage "
                                      "action refused", path="ibkr:stage_action") from e
                if bad or unresolved:
                    raise BrokerError("guard", f"IBKR stage {stage} action refused: working stock BUY {sorted(set(bad))}"
                                      f", unresolved entry intents {sorted(unresolved)} (cancel/confirm or "
                                      "clear after checking IBKR)", path="ibkr:stage_action")
                return self._fence_action(by, action)
        return self._fence_action(by, action)

    async def _rollback_action(self, by: str, action: dict[str, Any]) -> dict[str, Any]:
        """N4: clear_rollback needs, under the write lock, a fresh positive all-client open
        orders read with zero working orders on the account, a completed-orders answer,
        today's executions journaled and a positions read (unknown = refused). N4a: the
        clean-boundary declaration is passed to the store, which audits it."""
        if not str(by or "").strip():
            raise ValueError("an operator name is required for a stage action")
        await self._started()
        self.session.require_read("stage_action")
        async with self._write_lock:
            start = (self.session.connection_generation, self._inv_epoch)
            # V3: Inactive can be reinstated by IBKR: it is working/unresolved here, not terminal
            listed = await self._refresh_open()
            working = [t for t in listed if self._in_account(t.order) and server_status(t) not in _PROVEN_TERMINAL]
            if not await self._load_completed():
                raise BrokerError("guard", "IBKR completed orders unavailable: rollback action refused",
                                  path="ibkr:stage_action")
            await self._journal_executions(strict=True)
            await self._positions()
            # W5: own orders this process knows that the broker list may omit (e.g. Inactive)
            # count as working unless raw-terminal or a positive completed-orders row
            seen = {id(t) for t in working}
            working += [t for t in list(self.ib.trades()) if id(t) not in seen and self._in_account(t.order)
                        and self._origin(t.order) == OWN
                        and not (self._raw_terminal(t) or self._completed_terminal(t))]
            if working:
                raise BrokerError("guard", f"IBKR {sorted(action)} refused: {len(working)} working order(s) (or unresolved own "
                                  "orders) on the account (all clients); cancel them at IBKR first",
                                  path="ibkr:stage_action")
            if (self.session.connection_generation, self._inv_epoch) != start:
                raise BrokerError("guard", f"IBKR {sorted(action)} refused: orders or fills changed during the "
                                  "reconcile reads (torn); run it again", path="ibkr:stage_action")
            return self._fence_action(by, action)

    async def resolve_sell(self, client_order_id: str, *, by: str) -> bool:
        """U3 audited operator resolve of a blocked own SELL (e.g. Inactive, cancelled by the
        operator at IBKR): succeeds only if N1 proof now exists; never on say-so alone."""
        if not str(by or "").strip():
            raise ValueError("an operator name is required to resolve a sell")
        await self._started()
        self.session.require_read("resolve_sell")
        intents = self.orders.open_sell_intents()
        if client_order_id not in intents:
            raise ValueError(f"{client_order_id} has no open sell reservation")
        sym, _q, con = intents[client_order_id]
        async with self._write_lock:
            self._completed_at = None                # a fresh completed-orders read
            await self._settle_sells(sym, int(con or 0))
        ok = client_order_id not in self.orders.open_sell_intents()
        logger.warning("IBKR resolve_sell by %s: %s %s", by, client_order_id, "proven" if ok else "NOT proven")
        if not ok:
            self.session._say("critical", f"IBKR {sym}: resolve_sell refused",
                              f"{client_order_id}: no broker terminal proof yet (raw status or completed-orders "
                              "row with reconciled fills); the contract stays blocked.", f"sell-proof:{client_order_id}")
        return ok

    def _fence_action(self, by: str, action: dict[str, Any]) -> dict[str, Any]:
        st = self.orders.fence_operator(by=by, at=datetime.now(timezone.utc), **action)
        logger.warning("IBKR entry fence operator action by %s: %s", by, sorted(action))
        return st

    async def _s2_observe(self, summary: Any, at: datetime) -> None:
        """Item 4: feed the daily loss latch from this proven summary. A missing or failing
        observer faults the latch (stage2_risk.loss_latch_reason refuses entries)."""
        try:
            from stock_agent.ibkr import stage2_risk

            obs = getattr(stage2_risk, "observe", None)
            if obs is None:
                self._s2_latch_fault = "observe missing"
                return
            await obs(self, summary, at)
        except Exception as e:  # noqa: BLE001 - never breaks the refresh; entries refuse instead
            self._s2_latch_fault = type(e).__name__

    def stage2_envelope(self) -> Any:
        """The durable Stage 2 envelope (stage2_envelope.Envelope), or None when it is
        missing, malformed or looser than its step (no stage 2 entry then)."""
        from stock_agent.ibkr import stage2_envelope

        try:
            return stage2_envelope.from_dict(self.orders.fence_state().get("envelope"))
        except Exception:  # noqa: BLE001 - unreadable = no envelope = no entry
            return None

    def stage2_enabled(self) -> bool:
        """The one "Stage 2 is on" predicate: the effective stage (min of durable and
        config) is exactly 2 and the durable envelope is valid. Unreadable = False."""
        return self._stage() == 2 and self.stage2_envelope() is not None

    def clear_foreign_activity(self, *, by: str) -> int:
        """Operator clear of the R3 latch (after reviewing the account); entries resume
        only after the next fully verified refresh."""
        n = self.orders.clear_foreign(by=by, at=datetime.now(timezone.utc))
        self.session.unblock_entries("foreign_activity")
        logger.warning("IBKR foreign activity cleared by %s (%d entries)", by, n)
        return n

    def _spend_limit(self, summary: Any, commits: Decimal, commit_margin: Decimal,
                     holds: Decimal, spend: Any = None) -> tuple[Decimal | None, Decimal]:
        """Lead ruling F1 (3 Dec 2026), every amount from this refresh's pinned, reqId-keyed
        summary and explicitly USD (None: one is not):
        (a) G x NetLiquidation - GrossPositionValue - commitments - holds, G = 0.98 with
            borrowing off, MAX_GROSS_EXPOSURE_PCT with it on;
        (b) min(AvailableFunds, LookAheadAvailableFunds) - commitments - holds - 2% NetLiq;
        (c) borrowing off: TotalCashValue - commitments - holds - 2% NetLiq (trade-date
            cash: no intended loan);
        (d) when SettledCash is delivered: SettledCash - commitments - holds - 2% NetLiq;
        (e) live (Risk 29 Dec 2026): the spend proof's USD wallet and settled cash, each
            - commitments - holds - 2% NetLiq (a bound that only ever lowers funds).
        Funds = the minimum. The margin-excess budget is min(ExcessLiquidity,
        LookAheadExcessLiquidity) above max(ENTRY_BUFFER, MARGIN_MIN_EXCESS_PCT) x NetLiq,
        less the commitments' margin use and the holds."""
        nlv, gpv, tcv = (_usd(summary, t) for t in ("NetLiquidation", "GrossPositionValue", "TotalCashValue"))
        af, la_af = _usd(summary, "AvailableFunds"), _usd(summary, "LookAheadAvailableFunds")
        el, la_el = _usd(summary, "ExcessLiquidity"), _usd(summary, "LookAheadExcessLiquidity")
        if None in (nlv, gpv, tcv, af, la_af, el, la_el):
            return None, Decimal(0)
        borrowing = bool(getattr(self.config, "MARGIN_ENABLED", False)) if self.config is not None else False
        gross = (Decimal(str(getattr(self.config, "MAX_GROSS_EXPOSURE_PCT", 1))) if borrowing
                 else Decimal("0.98"))
        floor = nlv * _min_free_cash(self.config)
        used = commits + holds
        limits = [gross * nlv - gpv - used, min(af, la_af) - used - floor]
        if not borrowing:
            limits.append(tcv - used - floor)
        if ("SettledCash", "USD") in summary.rows:
            settled = _usd(summary, "SettledCash")
            if settled is None:
                return None, Decimal(0)
            limits.append(settled - used - floor)
        if spend is not None:          # (e) live: the request-scoped spend proof, min() only
            if spend.state != "proven":
                return None, Decimal(0)
            limits += [spend.wallet - used - floor, spend.settled - used - floor]
        excess = min(el, la_el) - nlv * max(ENTRY_BUFFER, _min_excess(self.config)) - commit_margin - holds
        return min(limits), excess

    async def _permit_budget(self, at: datetime) -> tuple[Decimal, Decimal, list[str], dict[int, Decimal]] | None:
        """(open-order cost, open-order margin use, own refs seen open, positions by conId)
        from fresh all-clients open-order and positions reads. None: an open debit has no
        executable bound."""
        opens = [t for t in await self._refresh_open() if self._in_account(t.order)]
        positions: dict[int, Decimal] = {}
        for p in await self._positions():          # class sweep: strict intake (finite, identified, no twins)
            if p.account == self.account:
                con = int(getattr(p.contract, "conId", 0) or 0)
                positions[con] = positions.get(con, Decimal(0)) + _dec(p.position)
        cost = margin = Decimal(0)
        for t in opens:
            bound = self._open_debit(t)
            if bound is None:
                return None                       # unbounded hold: no permit
            cost += bound[0]
            margin += bound[1]
        seen = [r for t in opens if (r := getattr(t.order, "orderRef", "") or "")
                and self._ours(r, t.order.clientId, t.order.permId or t.orderStatus.permId)]
        for ref in seen:
            self._resolve_intent(ref, "open at IBKR")
        # R2: unresolved write-ahead intents (an earlier process, a lost ack) stay committed;
        # this process's own unseen sends are already charged through the permit.
        for ref, (c, m) in self.orders.open_intents().items():
            if ref not in seen and ref not in self.session.sent_unseen:
                cost += Decimal(str(c))
                margin += Decimal(str(m))
        return cost, margin, seen, positions

    def _open_debit(self, t: Any) -> tuple[Decimal, Decimal] | None:
        """(cash, margin use) a working order can still take. Combos (BAG) carry no
        multiplier: 100 per unit, |limit| (a credit is a negative limit), never funding."""
        left = _dec(t.orderStatus.remaining)
        left = _dec(t.order.totalQuantity) if left is None else left
        if left is None or left <= 0:
            return Decimal(0), Decimal(0)
        lmt = _dec(t.order.lmtPrice)
        if getattr(t.contract, "secType", "") == "BAG":
            lmt = Decimal(0) if lmt == 0 else _price(abs(lmt)) if lmt is not None else None
            if lmt is None:
                return None
            debit = left * lmt * 100
            return debit + stock_fee_reserve(left, lmt * 100, _fee_minimum()), debit
        if t.order.action != "BUY":
            return Decimal(0), Decimal(0)
        lmt = _price(lmt)
        if lmt is None:
            return None
        mult = _dec(getattr(t.contract, "multiplier", "") or 1) or Decimal(1)
        notional = left * lmt * mult
        return notional + stock_fee_reserve(left, lmt * mult, _fee_minimum()), notional

    # ------------------------------------------------------------ capital events

    def _on_upstream(self, req_id: Any, code: Any, *args: Any) -> None:
        """1100 lost / 1101, 1102 restored: nothing from the earlier stream counts (no
        stale readiness, regime, ledger or heartbeat). On restore the socket is closed and
        the supervisor reconnects (lead ruling R5): a same-socket resubscribe cannot tell
        old in-flight rows from a new batch, so only a new connection's initial batch,
        advancing heartbeat and a new summary can prove the account again."""
        try:
            code = int(code)
        except (TypeError, ValueError):
            return
        if code not in (1100, 1101, 1102):
            return
        self.stream.reset(new_socket=False)   # rule 4: no second arrival-only beat credit
        self._live_regime_unproven()
        self._capital_event(f"IBKR upstream {code}")
        if code != 1100:
            self._reconnect_for_proof(f"IBKR upstream restored ({code})")

    def _reconnect_for_proof(self, why: str) -> None:
        """Close the socket (soon, outside the callback); the supervisor reconnects."""
        logger.warning("IBKR reconnecting for a fresh account proof: %s", why)
        try:
            asyncio.get_running_loop().call_soon(self.session._safe_disconnect)
        except RuntimeError:
            self.session._safe_disconnect()

    def _capital_event(self, why: str, *, callback: bool = False) -> None:
        """Lead ruling F3: any capital event voids the current permit and any refresh in
        flight. ``callback``: an execution or commission (the next summary must be sent at
        least SETTLE_S later)."""
        self._capital_epoch += 1
        if callback:
            self._last_capital_cb = self.session._mono()
        if self.session.permit is not None:
            self.session.account_unproven(f"capital event since the account refresh ({why})", quiet=True)

    def _map(self, rows: list[Any], at: datetime):
        mapper = self._account_mapper
        if mapper is None:
            from stock_agent.ibkr.account_map import map_account as mapper
        kw: dict[str, Any] = {"at": at}
        params = inspect.signature(mapper).parameters
        if "usd_ledger_cash" in params:
            usd = [v for v in rows if v.tag == "TotalCashValue" and v.currency == "USD"]
            kw["usd_ledger_cash"] = Decimal(usd[0].value) if usd and not unset(usd[0].value) else None
        # I17 unsettled sale proceeds are NOT derived here: risk's mapper reads the broker's
        # SettledCashByDate, and the ledger's guarded journal evidence is applied once at the
        # snapshot build (cap.with_unsettled_usd_debits), so it is never subtracted twice.
        account = mapper(rows, **kw)
        cap = getattr(account, "margin_capacity", None)
        if cap is not None and getattr(cap, "currency_state", "unknown") != "some":
            # F2: the stream's initial $LEDGER- batch is the only "none" proof
            account = account.model_copy(update={"margin_capacity": dataclasses.replace(
                cap, currency_state=self.stream.currency_state())})
        if (cap := getattr(account, "margin_capacity", None)) is not None:
            account = account.model_copy(update={"margin_capacity": self._with_day_trades(cap, at)})
        return account

    def _with_day_trades(self, cap: Any, at: datetime) -> Any:
        """F5: our own day-trade count (durable journal only; else unknown) and today's sold
        symbols (today's executions are journalled from reqExecutions on every refresh)."""
        from stock_agent.ibkr import day_trades

        try:
            trades, sold = day_trades.count(self.fills.activities(), at)
        except Exception:  # noqa: BLE001 - an unreadable journal is unknown, never zero
            logger.warning("IBKR day-trade count unavailable: fill journal unreadable")
            return dataclasses.replace(cap, own_day_trades=None, sold_today=None)
        durable = getattr(self.fills, "persistent", False) is True
        return dataclasses.replace(cap, own_day_trades=trades if durable else None, sold_today=sold)

    def _options_today(self, at: datetime) -> frozenset[str] | None:
        from stock_agent.ibkr import day_trades
        try:
            return day_trades.option_underlyings_today(self.fills.activities(), at)
        except Exception:  # noqa: BLE001 - unreadable = unknown: option openings refused
            return None

    def _day_trade_gate(self, op: str, *, buy: bool, symbol: str, cost: Decimal | None) -> None:
        """R4/F5 at the final send, from the permit's refresh (nothing awaited since): the
        DayTradesRemaining / own-count brake, the re-entry check when our own count is
        unknown, and a delivered SMA (Reg T) covering this order's all-in cost after the
        refresh's commitments and what this permit already spent."""
        from stock_agent.margin_capacity import PDT_EQUITY, MarginProjection, MarginRegime

        p = self.session.permit
        cap = getattr(p, "capacity", None)
        if p is None or cap is None:
            raise BrokerError("guard", f"IBKR new trades paused: no day-trade evidence for this {op}",
                              path=f"ibkr:{op}")
        brake = MarginProjection(cap.regime, Decimal(0), Decimal(0), Decimal(0), cap.sma,
                                 cap.day_trades_remaining, False, cap.equity, cap.own_day_trades)
        if cap.regime is None or brake.day_trade_brake():   # the risk manager's brake, re-checked
            raise BrokerError("guard", "IBKR day-trade reserve: the last round trip is kept for an exit; "
                              "not sent", path=f"ibkr:{op}")
        sym = str(symbol or "").upper()
        if (buy and cap.regime is not MarginRegime.CASH and cap.own_day_trades is None
                and (cap.equity is None or cap.equity < PDT_EQUITY)
                and (cap.sold_today is None or sym in cap.sold_today)):
            raise BrokerError("guard", f"IBKR day-trade count unreconciled: buying back {sym} could be a "
                              "new round trip; not sent", path=f"ibkr:{op}")
        if cap.regime is MarginRegime.REG_T and cap.sma is not None:
            room = cap.sma - p.committed - self.session.permit_spent
            if cost is None or cost > room:
                raise BrokerError("guard", f"IBKR SMA is insufficient for this {op}; "
                                  "not sent", path=f"ibkr:{op}")

    def _option_entry_gate(self, op: str, symbols: Iterable[str]) -> None:
        """R4: options are not in our day-trade count, so an option opening on an underlying
        with an option execution today (or when today's are unreadable) is hard-refused."""
        from stock_agent.ibkr import day_trades

        self._option_write_gate(op)
        p = self.session.permit
        today = getattr(p, "options_today", None)
        if today is None:
            raise BrokerError("guard", f"IBKR option executions today unknown; option {op} refused",
                              path=f"ibkr:{op}")
        roots = {day_trades.option_underlying(s) or str(s).upper() for s in symbols}
        if roots & today:
            raise BrokerError("guard", f"IBKR option round trip refused (options are not day-trade counted): "
                              f"{sorted(roots & today)} traded today", path=f"ibkr:{op}")

    def accrued_usd(self) -> dict[str, Decimal | None]:
        """AccruedCash (month-to-date interest) and AccruedDividend (declared, unpaid), USD
        rows from the last account download. Interest/dividend postings move these into
        TotalCashValue with no API activity row (I27), so a cash-jump check should treat
        cash + accrued as conserved across a posting:
        https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates"""
        self.session.require_read("accrued")
        out: dict[str, Decimal | None] = {"AccruedCash": None, "AccruedDividend": None}
        for v in self._account_rows:
            if v.account == self.account and v.tag in out and v.currency == "USD" and not unset(v.value):
                try:
                    out[v.tag] = Decimal(str(v.value))
                except ArithmeticError:
                    out[v.tag] = None
        return out

    def cash_by_currency(self) -> dict[str, Decimal]:
        """Per-currency cash (I16/I21). Refused: IBKR returns the summary's $LEDGER rows as
        Account=All and the stream's prefixed rows are not complete proof, so no source
        proves the pinned account's complete currency set. Unknown is never an empty or
        zero answer (risk ruling 3 Dec 2026)."""
        self.session.require_read("cash")
        raise BrokerError("server", "IBKR per-currency cash for the pinned account is not proven complete",
                          path="ibkr:cash_by_currency")

    async def get_account_config(self) -> AccountConfig:
        """Synthesised: IBKR has no account-config API. Long-only is enforced by the
        adapter's sell guard; fractional trading is unavailable through the API."""
        return AccountConfig(no_shorting=True, fractional_trading=False, suspend_trade=not self.writable)

    async def set_account_config(self, **fields: Any) -> AccountConfig:
        raise BrokerError("rejected", "IBKR has no account-config API (capabilities.account_config_writable=False)",
                          path="ibkr:account_config")

    # ------------------------------------------------------------ positions

    async def get_positions(self) -> list[BrokerPosition]:
        await self._started()
        self.session.require_read("positions")
        positions = await self._positions()      # N5 + class sweep: strict intake, unknown is never empty
        open_trades = await self._refresh_open()
        portfolio = {getattr(p.contract, "conId", 0): p for p in self.ib.portfolio(self.account)}
        out = []
        for p in positions:
            if p.account != self.account or not float(p.position):
                continue
            sym = bot_symbol(p.contract)
            closing = "SELL" if float(p.position) > 0 else "BUY"
            reserved = 0.0
            for t in open_trades:
                if t.contract.secType != "BAG" and bot_symbol(t.contract) == sym and t.order.action == closing \
                        and server_status(t) not in ("Cancelled", "ApiCancelled", "Inactive", "Filled"):
                    total, done = _dec(t.order.totalQuantity), _dec(t.orderStatus.filled or 0)
                    if total is None or done is None:    # class sweep: unknown size reserves everything
                        reserved = abs(float(p.position))
                        break
                    reserved += max(float(total - done), 0.0)
            out.append(to_position(p, portfolio_item=portfolio.get(getattr(p.contract, "conId", 0)),
                                   reserved=reserved))
        return out

    async def get_position(self, symbol: str) -> BrokerPosition | None:
        for p in await self.get_positions():
            if p.symbol == symbol:
                return p
        return None

    async def free_shares(self, symbol: str) -> int:
        pos = await self.get_position(symbol)
        return pos.free_whole_qty if pos is not None and pos.is_long else 0

    # ------------------------------------------------------------ orders: read

    async def list_orders(self, status: Literal["open", "closed", "all"] = "open", *,
                          symbols: list[str] | None = None, after: datetime | None = None, nested: bool = True,
                          limit: int = 500, max_pages: int = 20) -> list[BrokerOrder]:
        """Open = server re-read now. Closed = today's completed orders plus this
        session's done trades (IBKR keeps completed orders for the current day only:
        https://www.interactivebrokers.com/docs/tws-api/doc/order-management/completed-orders)."""
        await self._started()
        self.session.require_read("orders")
        open_trades = await self._refresh_open()
        open_ids = {order_id_of(t.order, t.orderStatus) for t in open_trades}
        views: dict[str, BrokerOrder] = {}
        if status in ("open", "all"):
            for t in open_trades:
                views[order_id_of(t.order, t.orderStatus)] = self._view(t, open_ids=open_ids)
        if status in ("closed", "all"):
            await self._require_completed("closed orders")
            for t in self._all_trades():
                oid = order_id_of(t.order, t.orderStatus)
                if oid in open_ids or oid in views:
                    continue
                v = self._view(t, open_ids=open_ids)
                if v.is_terminal:
                    views[oid] = v
        out = [v for v in views.values() if (not symbols or v.symbol in symbols)
               and (after is None or (v.submitted_at or v.created_at or after) >= after)]
        out = [v for v in out if (v.is_open if status == "open" else True)]
        return out[:limit]

    async def get_order(self, order_id: str) -> BrokerOrder:
        await self._started()
        self.session.require_read("order")
        trade = self._find(order_id)
        # Decide on the trade's permId, not on the id form: a pending:<cid>:<oid> order that has
        # since been given a permId is re-read like any other (ib_async writes a local
        # 'Cancelled' for error 202 too; only the server re-read can say cancelled vs live).
        if trade is not None and locally_cancelled_after_error(trade) \
                and int(trade.order.permId or trade.orderStatus.permId or 0):
            open_ids = {order_id_of(t.order, t.orderStatus) for t in await self._refresh_open()}
            return self._view(trade, open_ids=open_ids)
        if trade is None:
            # security P4 on 533407f: a page never carries the broker id; it is in the log only
            logger.info("IBKR get_order: %s not in this session; resolving from completed orders", order_id)
            await self._require_completed("the order (identity in the server journal)")
            trade = self._find(order_id)
        if trade is None:
            logger.warning("IBKR get_order: %s not found today", order_id)
            raise BrokerError("not_found", "IBKR order not found today (identity in the server journal)", path="ibkr:order")
        return self._view(trade)

    async def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder | None:
        """Id map -> open/session trades -> completed orders -> executions by orderRef.
        None only when none of them knows the id (INTERFACES §8)."""
        await self._started()
        self.session.require_read("order_by_client_id")
        rec = self.orders.lookup(client_order_id)
        cands = [t for t in self._all_trades()
                 if (t.order.orderRef or "") == client_order_id and t.order.clientId == self.settings.client_id]
        if rec is not None and rec.perm_id:
            cands += [t for t in self._all_trades() if order_id_of(t.order, t.orderStatus) == str(rec.perm_id)]
        if cands:
            live = [t for t in cands if t in self.ib.trades()]
            trade = (live or cands)[-1]
            if locally_cancelled_after_error(trade) and trade.order.permId:
                open_ids = {order_id_of(t.order, t.orderStatus) for t in await self._refresh_open()}
                return self._view(trade, open_ids=open_ids)
            return self._view(trade)
        acts = [a for a in self.fills.activities() if a.get("client_order_id") == client_order_id]
        if acts:
            qty = sum(float(a["qty"]) for a in acts)
            px = sum(float(a["qty"]) * float(a["price"]) for a in acts) / qty if qty else None
            ordered = getattr(rec, "qty", None) if rec is not None else None
            done = ordered is None or qty + 1e-9 >= float(ordered)
            # Partially filled and past midnight: IBKR no longer serves the order, so the rest
            # is reported as still working (never as cancelled) until a server read says so.
            return BrokerOrder(id=acts[0]["order_id"], client_order_id=client_order_id, symbol=acts[0]["symbol"],
                               side=acts[0]["side"], status="filled" if done else "partially_filled",
                               qty=float(ordered) if ordered is not None else qty, filled_qty=qty, filled_avg_price=px)
        if rec is not None:
            raise BrokerError("server", f"order {client_order_id} is in the id map but not visible at IBKR today",
                              uncertain=True, path="ibkr:order_by_client_id")
        return None

    # ------------------------------------------------------------ orders: write

    def _final_admission(self, gen: int, op: str, *, risk_reducing: bool = False,
                         cost: Decimal | None = None, order: Any = None, symbol: str = "",
                         contract: Any = None, probe: dict[str, Any] | None = None,
                         stage2: tuple[Any, Any] | None = None) -> None:
        """No await between this check and the send. An opening write spends its all-in
        cost from the entry permit (refused when it does not fit). ``stage2`` = (snapshot,
        envelope) of a Stage 2 bracket entry: its risk reservation joins the F6 debit."""
        if why := self._post_probe_lost():          # risk R1: cancels too (no unattended churn)
            raise BrokerError("guard", f"IBKR {op}: {why}; not sent", path=f"ibkr:{op}")
        if self.session.connection_generation != gen:
            raise BrokerError("guard", f"IBKR connection changed before {op}; not sent", path=f"ibkr:{op}")
        self.session.require_write(op, risk_reducing=risk_reducing)
        if self._admission is not None:
            reason = self._admission()
            if reason:
                raise BrokerError("guard", f"write admission refused: {reason}", path=f"ibkr:{op}")
        if not risk_reducing:
            # Stage 2 item 8: the durable operator entry lock (read only here, never cleared)
            if why := entry_lock.reason(entry_lock.lock_path(self.orders)):
                raise BrokerError("guard", f"IBKR opening {op}: {why}; not sent", path=f"ibkr:{op}")
            self._day_trade_gate(op, buy=getattr(order, "action", "") == "BUY", symbol=symbol, cost=cost)
            ref = getattr(order, "orderRef", "") or "" if order is not None else ""
            if not ref:
                raise BrokerError("guard", f"IBKR opening {op} has no client order id; not sent", path=f"ibkr:{op}")
            margin = self._margin_use(order, symbol) if order is not None else None
            fence = self._fence_order(ref, order, contract, cost)
            self.session.spend(op, cost, margin, key=ref)
            if probe is not None:
                self._consume_probe(fence, ref, cost, margin, probe, op)
                return
            try:      # F6: the staged entry budget, debited atomically and never refunded
                if stage2 is not None:
                    self.orders.fence_debit(fence, at=datetime.now(timezone.utc), stage2=stage2)
                else:
                    self.orders.fence_debit(fence, at=datetime.now(timezone.utc))
            except Exception as e:  # noqa: BLE001 - refusal or write failure = no send
                self.session.unspend(ref, cost, margin)
                why = str(e) if isinstance(e, entry_fence.FenceRefused) else f"budget not saved ({type(e).__name__})"
                raise BrokerError("guard", f"IBKR entry stage {self._stage()}: {why}; not sent",
                                  path=f"ibkr:{op}") from e
            try:      # R2: fsync'd (synchronous=FULL) write-ahead reservation, or no send
                self.orders.reserve_intent(ref, cost, margin, at=datetime.now(timezone.utc))
            except Exception as e:  # noqa: BLE001 - write failure = no send
                self.session.unspend(ref, cost, margin)
                raise BrokerError("guard", f"IBKR write-ahead reservation not saved ({type(e).__name__}); "
                                  "not sent", path=f"ibkr:{op}") from e
            self._capital_event(f"own {op} sent")     # F3: one entry per permit; the order is
                                                      # charged until a refresh sees it

    def _consume_probe(self, fence: Any, ref: str, cost: Any, margin: Any, lane: dict[str, Any], op: str) -> None:
        """P1-P3: the probe lane consumes the ticket in ONE store transaction (compare +
        consume, the actual ref, F6 debit, id-map row, entry intent; sidecar -> DB), all at
        the order's one gateway-checked instant."""
        fence = dataclasses.replace(fence, probe=True)
        try:
            if fence.at is None:
                raise entry_fence.FenceRefused("the clock is unknown or not verified")
            got = self.orders.consume_probe(fence, lane=entry_fence.PROBE_LANE, client_id=self.settings.client_id,
                                            submitted_at=fence.at, qty=1.0, at=fence.at,
                                            ticket_rev=lane["ticket_rev"])
        except Exception as e:  # noqa: BLE001 - refusal or write failure = no send, ticket unchanged
            self.session.unspend(ref, cost, margin)
            why = str(e) if isinstance(e, entry_fence.FenceRefused) else f"probe not saved ({type(e).__name__})"
            raise BrokerError("guard", f"IBKR stage 1 probe: {why}; not sent", path=f"ibkr:{op}") from e
        lane["consumed"], lane["consumed_at"] = got, fence.at     # the one-use spent authorisation
        self._capital_event(f"own {op} sent")
        # the entry-only block this consume itself just latched (the spent permit); any other
        # block, or a later account event overwriting it, refuses at the socket check
        lane["spent_block"] = dict(self.session.entry_blocks)

    def _probe_bind_check(self, lane: dict[str, Any], req: Any, order: Any, contract: Any) -> None:
        """Risk (7), before the durable consume: what reaches the socket is exactly what
        prepare_probe bound (ref, ticket revision, contract, one share, a DAY limit BUY at
        the bound marketable price) and the bound book is still 0..60 s old. Any
        difference = not sent, ticket unchanged."""
        why = None
        try:
            now = self.now()
            st = self.orders.fence_state()
            tk = st.get("ticket") or {}
            if (order.orderRef or "") != lane["ref"] or req.client_order_id != lane["ref"]:
                why = "the order ref is not the prepared one"
            elif st.get("ticket_rev") != lane["ticket_rev"] or str(tk.get("symbol", "")).upper() != lane["symbol"]:
                why = "the ticket changed since the probe was prepared"
            elif (bot_symbol(contract) != lane["symbol"] or int(getattr(contract, "conId", 0) or 0) != lane["con_id"]
                  or getattr(contract, "secType", "") != "STK"):
                why = "the contract is not the ticket's"
            elif (order.action != "BUY" or order.orderType != "LMT" or order.tif != "DAY"
                  or _dec(order.totalQuantity) != Decimal(1) or _dec(req.qty) != Decimal(1)):
                why = "the order is not one share, DAY limit BUY"
            elif _dec(order.lmtPrice) != lane["price"] or _dec(req.limit_price) != lane["price"]:
                why = f"the limit {order.lmtPrice} is not the bound price {lane['price']}"
            elif not _book_age_ok(now, lane["quote_at"]):
                why = f"the bound quote is not 0..{PROBE_QUOTE_MAX_AGE_S}s old"
            elif not self._clock_proof_ok(lane.get("clock_proof")):
                why = "the gateway clock proof changed since the probe was prepared"   # R11: bound at consume
        except Exception as e:  # noqa: BLE001 - unknown = no send
            why = f"the bound probe could not be checked ({type(e).__name__})"
        if why:
            raise BrokerError("guard", f"IBKR stage 1 probe {lane['ref']}: {why}; not sent (ticket unchanged)",
                              path="ibkr:submit")

    def _probe_socket_check(self, lane: dict[str, Any], ref: str, gen: int) -> None:
        """P1a tail / risk (2)/(3)/(5): after the durable consume and immediately before the
        socket, synchronously (no await): the one-use spent authorisation (the consumed
        record; the spent permit is intentionally void), the same connection, a fresh good
        marker and no session block, the order gate, the write admission, the scheduler's
        current entry safety state (manual/config pause), the clock (readable, not before
        the consume, the ticket session, before not_after) and the book age 0..60 s. Crossed
        = not sent, the ticket stays spent and the entry intent unresolved (an operator
        checks and clears it). Opening probe only: exits never come here."""
        why = None
        # lead/risk on 39a8d78 (2c): stamped BEFORE the earliest SQLite-backed observation
        # below (the entry pause: ledger block, drawdown, risk state); the sink refuses once
        # PROBE_SINK_MAX_S has passed since this stamp
        lane["sink_t0"], lane["sink_wall0"] = self.session._mono(), None
        try:
            s = self.session
            try:
                self._socket_gate(gen, "submit", risk_reducing=False)
                gate = None
            except BrokerError as e:
                gate = str(e).split("final socket gate: ", 1)[-1].removesuffix("; not sent (reservation kept)")
            w0 = self._sink_files_witness()      # before the marker read below
            m = s.marker()
            if gate is not None:
                why = gate
            elif not lane.get("consumed") or lane.get("ref") != ref:
                why = "the probe was not durably consumed"
            elif s.connection_generation != gen:
                why = "the IBKR connection changed"
            elif s._gate_reason or s._blocks or not m.ok or not s.ready:
                why = f"IBKR is not writable ({s.write_reason or m.reason or m.kind})"
            elif s.entry_blocks != lane.get("spent_block") or set(s.entry_blocks) - {"account_proof"}:
                why = "new trades are paused: " + "; ".join(sorted(s.entry_blocks.values()))
            elif self._admission is not None and (r := self._admission()):
                why = f"write admission refused: {r}"
            elif self._entry_pause is not None and (r := self._entry_pause()):
                why = f"entries are paused: {r}"
            elif r := self._probe_current_check(lane, ref, gen):
                why = r
            else:
                self._order_gate("submit")
                now = self.now()
                at = lane.get("consumed_at")
                if not isinstance(at, datetime) or now < at or now.astimezone(_NY).date().isoformat() != lane["session"]:
                    why = "the clock moved backwards or left the ticket session"
                elif now >= lane["not_after"]:
                    why = "the ticket's not_after passed"
                elif not _book_age_ok(now, lane["quote_at"]):
                    why = f"the quote is not 0..{PROBE_QUOTE_MAX_AGE_S}s old"
                else:
                    # lead on the B2 draft: the file witnesses' identity at the final check;
                    # the sink refuses ANY difference, even to equally valid content
                    if self._sink_files_witness() != w0:
                        why = "a gateway or pause marker file changed during the final check"
                    else:
                        lane["file_witness"] = w0
                        lane["sink_wall0"] = now
        except Exception as e:  # noqa: BLE001 - unknown = not sent
            why = f"the final check failed ({exc_name(e)})"
        if why:
            self.session._say("critical", "IBKR stage 1 probe not sent",
                              f"The probe {ref} was recorded (ticket spent) but not sent: {why} just before the "
                              "socket write. Nothing is at IBKR. A new probe needs a new operator approval; check "
                              "IBKR, then clear the entry intent with clear_intents.", f"probe-late:{ref}")
            raise BrokerError("guard", f"IBKR stage 1 probe {ref}: {why}; not sent (ticket spent)",
                              path="ibkr:submit")

    PROBE_SINK_MAX_S = 0.5      # lead scope ruling 4 Dec (2c): Stage 1 probe BUY only

    def _probe_stop_sink(self, cid: str) -> Callable[[], str | None]:
        """Lead on the B2 draft (2): the one initial stop's sink-time check, under the flock:
        the fill evidence bound into the grant is unchanged NOW (re-derived from this
        process's own Trade). A change rejects the grant (non-spendable, never re-granted);
        the caller latches before anything else. ``sink.final`` (risk on 3721d2e (3)) re-runs
        the same pure exact grant match plus the connection generation as the LAST leaf step,
        after the durable journal line and the transport check; a refusal there rejects the
        grant (non-spendable) and the fence latches and pages at once."""
        gen0 = self.session.connection_generation

        def sink() -> str | None:
            bound, ref = self._probe_grant_ev, self._probe_ref
            why = None
            if bound is None or ref is None or self._probe_stop_grant is None or self._probe_grant_rejected:
                why = "the probe stop has no live grant"
            else:
                # risk on df08ece (2): NO SQLite / file under the sink flock. The bound
                # durable identity (orderId, epoch) is compared in memory; the epoch against
                # the record this flock hold itself read (_fence_why's snapshot).
                try:
                    now_ev = self._probe_fill_memory(ref, int(bound.get("order_id") or 0))
                    now_ev["epoch"] = (self._fence_rec or {}).get("epoch_id")
                except Exception as e:  # noqa: BLE001 - no evidence = no stop
                    now_ev, why = None, f"the probe's fill evidence is no longer complete ({exc_name(e)})"
                if why is None and now_ev != bound:
                    why = "the probe's fill evidence changed after the stop grant"
            if why is not None:
                self._probe_grant_rejected = why
                self._probe_stop_grant = None
            return why

        def final() -> str | None:
            if self.session.connection_generation != gen0:
                why = "the IBKR connection changed before the probe stop's sink"
                self._probe_grant_rejected = why
                self._probe_stop_grant = None
                return why
            return sink()

        sink.final = final  # type: ignore[attr-defined]
        return sink

    def _probe_binding_gap(self, ref: str, fill_price: Any, binding: Any) -> tuple[str | None, dict[str, Any] | None]:
        """Lead on the B2 draft (1): each binding field against an INDEPENDENT source of this
        process (not only against the evidence it was derived from): the probe ref, the epoch
        the probe was admitted in, the generation it was sent on (and still current), the
        send record's orderId, the probe conId, the Trade's own execIds, and the exact
        execution price. (why, evidence); why None = bound."""
        try:
            ev = self.probe_fill_evidence(ref)
        except Exception as e:  # noqa: BLE001 - no evidence = no grant
            return f"no complete own fill evidence ({exc_name(e)})", None
        b = binding if isinstance(binding, dict) else {}
        t = self._probe_trade
        own_ids = sorted(str(getattr(f.execution, "execId", "") or "") for f in list(getattr(t, "fills", []) or []))
        checks = (("ref", b.get("ref") == ref == self._probe_ref == ev["ref"]),
                  # the epoch the probe BUY's own fence read (a production probe needs a complete
                  # epoch: never_admitted at the final check), the binding's and the evidence's
                  ("epoch", b.get("epoch") == self._probe_epoch == ev["epoch"]),
                  ("generation", b.get("gen") == self._probe_gen == ev["gen"] == self.session.connection_generation),
                  ("orderId", b.get("order_id") == ev["order_id"] == int(getattr(t.order, "orderId", 0) or 0)),
                  ("conId", b.get("con_id") == ev["con_id"] == int(self._probe_con or 0)),
                  ("execution ids", list(b.get("exec_ids") or ()) == ev["exec_ids"] == own_ids),
                  ("price", _dec(fill_price) == ev["price"]))
        bad = [k for k, ok in checks if not ok]
        return (f"the grant binding does not match ({', '.join(bad)})" if bad else None), ev

    def _probe_sink_gate(self, lane: dict[str, Any], ref: str, gen: int) -> Callable[[], str | None]:
        """Lead scope ruling / risk on 39a8d78 (2) and on df08ece (1): the Stage 1 probe
        BUY's admission at the leaf sink UNDER the write flock. ``pure`` is in memory and
        clocks only (no file, no SQLite, no callback I/O): the latch and holds, the same
        connection generation, ready, no gate or session block, the scheduler's shutdown
        flag, the admission inventory (same generation, unchanged mark, within its age
        limit), the wall clock (not backwards from the final check, consumed_at <= now, the
        ticket session, now < not_after, the book 0..60 s) and the monotonic clock (0 <
        elapsed <= PROBE_SINK_MAX_S since the final check's stamp, which precedes every
        SQLite read). ``sink`` = pure, before the journal (a cheap refusal). ``sink.final``
        runs AFTER the durable "possibly handed" journal fsync (risk on df08ece (1)): fresh
        file witnesses (gateway markers, pause markers, STOCK_TRADING_PAUSED /
        RISK_PAUSE_NEW_BUYS; any error refuses), then pure as the LAST operation before
        the transport write. None = admitted."""
        def pure() -> str | None:
            s = self.session
            if self._all_writes_latch is not None or self._post_probe_hold is not None:
                return self._all_writes_latch or self._post_probe_hold
            if self._interlock_hold:
                return self._interlock_hold
            if s.connection_generation != gen:
                return "the IBKR connection changed before the sink"
            if s._gate_reason or s._blocks or not s.ready:
                return f"IBKR is not writable at the sink ({s.write_reason or 'not ready'})"
            if s.entry_blocks != lane.get("spent_block") or set(s.entry_blocks) - {"account_proof"}:
                return "new trades were paused before the sink"
            w = self._sink_witness
            if self._entry_pause is not None:
                if w is None:
                    return "no sink-time pause witness is registered"
                if getattr(w.get("owner"), "_shutdown", True) is not False:
                    return "the service is shutting down (or its state is unknown)"
            if why := self._probe_inventory_now(lane, gen):
                return why
            now, wall0 = self.now(), lane.get("sink_wall0")
            at = lane.get("consumed_at")
            if not isinstance(now, datetime) or not isinstance(wall0, datetime) or now < wall0:
                return "the wall clock moved backwards (or is unreadable) before the sink"
            if not isinstance(at, datetime) or now < at or now.astimezone(_NY).date().isoformat() != lane["session"]:
                return "the clock left the ticket session before the sink"
            if now >= lane["not_after"]:
                return "the ticket's not_after passed before the sink"
            if not _book_age_ok(now, lane["quote_at"]):
                return f"the quote is not 0..{PROBE_QUOTE_MAX_AGE_S}s old at the sink"
            t0, t1 = lane.get("sink_t0"), self.session._mono()
            try:
                el = float(t1) - float(t0)
            except Exception:  # noqa: BLE001 - unknown = refused
                return "the monotonic clock is unreadable at the sink"
            if not (math.isfinite(el) and 0 < el <= self.PROBE_SINK_MAX_S):
                return (f"{el!r} s since the final check (0 < elapsed <= {self.PROBE_SINK_MAX_S:g} s): the "
                        "ledger/drawdown/risk state may have changed")
            return None

        def files() -> str | None:
            w = self._sink_witness
            try:
                fw0 = self._sink_files_witness()     # before the marker and pause reads
            except Exception as e:  # noqa: BLE001 - unreadable witness = refused
                return f"a gateway or pause marker witness is unreadable at the sink ({type(e).__name__})"
            if lane.get("file_witness") is None or fw0 != lane["file_witness"]:
                return "a gateway or pause marker file changed between the final check and the sink"
            m = self._sink_marker()
            if not (isinstance(m, MarkerState) and m.ok):
                return f"the gateway health markers are not good at the sink ({getattr(m, 'reason', None) or m!r})"
            if w is not None:
                cfg = w.get("config")
                for flag in w.get("flags") or ():
                    if getattr(cfg, flag, False):
                        return f"{flag} is set (or unreadable) at the sink"
                for pth in w.get("paths") or ():
                    if pause_marker_present(Path(pth)):
                        return "an entry pause marker is present at the sink"
            try:
                fw = self._sink_files_witness()
            except Exception as e:  # noqa: BLE001 - unreadable witness = refused
                return f"a gateway or pause marker witness is unreadable at the sink ({type(e).__name__})"
            if lane.get("file_witness") is None or fw != lane["file_witness"]:
                return "a gateway or pause marker file changed between the final check and the sink"
            return None

        def sink() -> str | None:            # early, before the journal: a cheap refusal
            return pure()

        def final() -> str | None:           # after the journal fsync: files, then pure LAST
            return files() or pure()

        sink.final = final  # type: ignore[attr-defined]
        return sink

    def _probe_inventory_now(self, lane: dict[str, Any], gen: int) -> str | None:
        """In memory only: the probe's bound current flat proof is from this generation, its
        mark has not moved and it is within its age limit (``bootstrap_coherent``)."""
        cur = lane.get("current")
        inv = cur.get("inv") if isinstance(cur, dict) else None
        if not isinstance(inv, dict) or inv.get("generation") != gen or self._armed_gen != gen:
            return "the admission inventory is not from this connection generation"
        if why := self.bootstrap_coherent(inv):
            return f"the admission inventory is void at the sink ({why})"
        return None

    def _sink_files_witness(self) -> tuple[tuple[Any, ...], ...]:
        """The gateway marker files and the scheduler's pause-marker paths (identity + digest)."""
        w = self._sink_witness or {}
        paths = list(marker_paths(self.session.settings.gateway_mode_file)) + list(w.get("paths") or ())
        return file_witness(paths)

    def _sink_marker(self) -> Any:
        """The gateway markers re-read at the sink with the health uid resolved at boot (no
        user-database lookup under the flock)."""
        fn = self.session._marker
        if fn is marker_state:
            from stock_agent.ibkr import gateway_marker as _gm

            path = Path(self.session.settings.gateway_mode_file)
            if self._marker_uid is None and path == _gm.DEFAULT_MODE_FILE:
                return MarkerState("invalid", "the gateway health user was not resolved at boot")
            if self._paper_marker_uid is None and path == _gm.PAPER_MODE_FILE:
                return MarkerState("invalid", "the paper gateway health user was not resolved at boot")
            return marker_state(path, uid=self._marker_uid, paper_uid=self._paper_marker_uid)
        return fn(self.session.settings.gateway_mode_file)

    def set_sink_witness(self, *, owner: Any, config: Any, paths: Any,
                         flags: Any = ("STOCK_TRADING_PAUSED",)) -> None:
        """The scheduler's sink-time pause witness (lead scope ruling (2b)): its object for
        the in-memory shutdown flag, its config for the env pauses and the pause-marker
        paths. Data only: nothing is called under the flock."""
        self._sink_witness = {"owner": owner, "config": config, "paths": tuple(str(p) for p in paths),
                              "flags": tuple(str(f) for f in flags)}

    async def _probe_current_proof(self) -> tuple[dict[str, Any] | None, str | None]:
        """Lead/risk 4 Dec (2): an independent CURRENT proof for the probe (never the cached
        startup inventory): this process armed by a full admission proof of a never-admitted
        epoch on THIS connection generation, nonce still owned, the bound ticket intact, and
        a fresh coherent flat / all-client open orders / executions read. The socket check
        re-verifies it synchronously (``_probe_current_check``)."""
        path = wil.interlock_path(self.orders)
        if path is None:
            return None, "the probe needs a persistent orders DB with a write interlock"
        rec = wil.read_record(path)[0]
        if not (self._epoch_armed and rec is not None and rec["state"] == wil.RUNNING
                and rec["nonce"] == self._interlock_nonce):
            return None, "this process was not armed by a full proof of the bootstrap epoch"
        if self._armed_gen != self.session.connection_generation:
            return None, "the connection changed since the admission proof (re-proving)"
        if gaps := wil.never_admitted(self._orders_db_path(), rec):
            return None, "the epoch is not never-admitted: " + "; ".join(gaps[:4])
        inv = await self.bootstrap_inventory()
        if not inv.get("ok"):
            return None, f"the account is not provably flat now ({wil.inventory_text(inv)})"
        return {"inv": inv, "rec_nonce": rec["nonce"]}, None

    def _probe_current_check(self, lane: dict[str, Any], ref: str, gen: int) -> str | None:
        """Synchronous, after the durable consume, immediately before the socket: the current
        proof still holds (no inventory event since its first read, <= 60 s monotonic), the
        same admitted generation and nonce, and the epoch's artefacts are exactly the
        never-admitted ones plus this probe's own consume (bound ticket, now spent once)."""
        cur = lane.get("current")
        if not isinstance(cur, dict):
            return "no current flat proof was bound to the probe"
        path = wil.interlock_path(self.orders)
        rec = wil.read_record(path)[0] if path is not None else None
        if rec is None or rec["state"] != wil.RUNNING or rec["nonce"] != cur.get("rec_nonce") \
                or rec["nonce"] != self._interlock_nonce:
            return "the write interlock is not this process's own admitted record"
        if self._armed_gen != gen or cur["inv"].get("generation") != gen:
            return "the probe is not on the admitted connection generation"
        if why := self.bootstrap_coherent(cur["inv"]):
            return f"the current flat proof is void ({why})"
        if wil.PROBE_TTL_S is not None:       # parameterised, off (None) in this release
            cleared = wil._parse_at(rec.get("cleared_at"))
            if cleared is None or (datetime.now(timezone.utc) - cleared).total_seconds() > wil.PROBE_TTL_S:
                return "the probe-time bootstrap TTL has run out"
        if gaps := wil.never_admitted(self._orders_db_path(), rec, allow_ref=ref):
            return "the epoch's durable state is not exactly the approved probe: " + "; ".join(gaps[:4])
        return None

    async def prepare_probe(self, *, quote: Callable[[str], Any]) -> dict[str, Any]:
        """P2: the stage 1 one-share probe from the operator's ticket, prepared for the
        ExecutionEngine (the ONLY sender: it owns the ledger intent, the fill, the immediate
        stop and the alerts). Price: ``quote(symbol)`` must be the live Alpaca book on exactly
        the configured feed (``PriceService.probe_book``; lead ruling, any other source =
        veto), fresh, positive, non-crossed; the ask rounded UP to a valid tick; <= the ticket
        limit and the all-in cost <= max_cost and $37.50. Returns {"req": OrderRequest,
        "ref": ...} with a single-use lane armed for exactly that ref, or {"req": None,
        "reason": ...} (nothing armed, ticket unchanged). Every submit check, the durable
        consume_probe and the socket recheck still run inside submit_order."""
        def out(why: str) -> dict[str, Any]:
            logger.info("IBKR stage 1 probe not sent: %s", why)
            return {"req": None, "reason": why, "ref": None}
        self._probe_lane = None
        if wil.interlock_path(self.orders) is None:
            # Risk refinement (4 Dec, 3): the production client must be able to latch durably
            return out("this client has no write interlock: it cannot latch every write")
        try:
            st = self.orders.fence_state()
            rolled = self.orders.fence_rollback()
        except Exception as e:  # noqa: BLE001 - unknown = no send
            return out(f"durable state unreadable ({type(e).__name__})")
        tk = st.get("ticket")
        if rolled or st.get("stage") != 1 or tk is None or self._stage() != 1:
            return out("no active stage 1 probe ticket")
        try:
            entry_fence.check_resubmit_off(st)       # the audited preflight (also checked at consume)
        except entry_fence.FenceRefused as e:
            return out(str(e))
        await self._started()
        self.session.require_read("probe")
        if held := self._release_held():
            return out(f"write interlock held ({held})")
        if self.session.entry_blocks:
            return out("new trades are paused: " + "; ".join(sorted(self.session.entry_blocks)))
        _at, proof = await self._check_clock_proven()
        if not self._clock_proof_ok(proof):           # R5: positive clock evidence only
            return out("the gateway clock is not verified")
        now = self.now()
        try:
            hours = entry_fence.session_hours(date.fromisoformat(tk["session"]))
            not_after = datetime.fromisoformat(tk["not_after"])
        except Exception:  # noqa: BLE001 - unknown window = no send
            return out("the ticket window is unreadable")
        if hours is None or not (hours[0] + entry_fence.TICKET_EDGE <= now < not_after):
            return out("outside the probe window")
        if tk["account"] != self.account:
            return out("the ticket is for another account")
        try:
            q = await quote(tk["symbol"])
        except Exception as e:  # noqa: BLE001 - no quote = no send
            return out(f"no quote ({type(e).__name__})")
        price, why = probe_price(q, now, tk, feed=_data_feed(self.config))
        if price is None:
            return out(why)
        cur, why = await self._probe_current_proof()
        if why:
            return out(why)
        if not self._clock_proof_ok(proof) or self.session.entry_blocks:   # R11: after the last await
            return out("the gateway clock is not verified")
        ref = entry_fence.PROBE_REF_PREFIX + uuid.uuid4().hex[:12]
        req = OrderRequest(symbol=tk["symbol"], side="buy", qty=1, type="limit", time_in_force="day",
                           limit_price=float(price), client_order_id=ref, position_intent="buy_to_open")
        self._probe_lane = {"ref": ref, "ticket_rev": st["ticket_rev"], "not_after": not_after,
                            "quote_at": q.as_of, "price": price, "symbol": str(tk["symbol"]).upper(),
                            "con_id": int(tk["con_id"]), "session": str(tk["session"]), "current": cur,
                            "clock_proof": proof}
        return {"req": req, "ref": ref, "reason": f"1 {tk['symbol']} at {price}", "not_after": not_after}

    PROBE_STOP_WAIT_S = 10.0     # risk (6): a stop not proven working within this = not protected
    PROBE_STOP_POLL_S = 1.0

    async def verify_probe_stop(self, symbol: str, stop_price: Any = None) -> str | None:
        """Risk (1)/(6): the ONLY proof that a filled probe is protected. None = proven:
        a fresh all-client open-orders read shows exactly one working SELL of the conId and
        it passes W9b ``_working_stop`` (the durable reservation's ref, symbol, conId and
        qty; the send record's permId/orderId/clientId; this connection's raw working
        status with present filled/remaining; GTC STP; a bounded stop price), its raw
        remaining equals the bot's own journaled long, and a NEWLY requested positions read
        agrees exactly (broker = own + foreign), all on one unchanged connection/contract
        mark; its auxPrice is a finite positive price EQUAL to ``stop_price`` (the stop the
        bot recorded; missing = not proven). PendingSubmit / unknown is "not yet protected": re-read for at most
        PROBE_STOP_WAIT_S, then the reason (the caller freezes entries and pages)."""
        want = _price(stop_price)
        if want is None:
            self._probe_last_proof = False
            return "the bot has no recorded stop price for the probe position"
        if why := self._coverage_lost():
            self._probe_last_proof = False
            return why
        loop = asyncio.get_running_loop()
        end = loop.time() + self.PROBE_STOP_WAIT_S        # one original absolute deadline
        last: str | None = None
        while True:
            # risk on df08ece (3): the deadline is checked BEFORE each read, every read is
            # bounded by the time remaining, and a result completing at or after the
            # deadline is never accepted (a late positive stays not proven: HELD)
            left = end - loop.time()
            if not (left > 0):
                self._probe_last_proof = False
                return last or "the stop could not be verified before its original deadline"
            try:
                why = await asyncio.wait_for(self._probe_stop_proof(symbol, want), timeout=left)
            except asyncio.TimeoutError:
                self._probe_last_proof = False
                return last or "the stop proof did not complete before its original deadline (not proven)"
            except Exception as e:  # noqa: BLE001 - unknown = not protected, never retried
                self._probe_last_proof = False
                return f"the stop could not be verified ({exc_name(e)})"
            if not (loop.time() < end):
                self._probe_last_proof = False
                # risk on B4 (2): a late "not listed" is an expired read, never a typed cause
                return ("the stop proof completed after its original deadline; a late result is not "
                        "accepted (not proven)" if why is None else
                        f"{str(why)} (a late read after the original deadline; not proven)"
                        if isinstance(why, StopNotListed) else str(why))
            # risk on 39a8d78 (i): only a positively identified initial PendingSubmit of the
            # bot's own stop, with every other check of the proof passing, is re-read
            if why is None or not isinstance(why, ProofPending):
                self._probe_last_proof = why is None if self._probe_last_proof is not False else False
                if self._probe_last_proof is True:      # risk on df08ece (5): when and on what
                    self._probe_last_proof_at = (datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                                 self.session.connection_generation)
                return None if why is None else why if isinstance(why, StopNotListed) else str(why)
            last = str(why)
            await asyncio.sleep(max(0.0, min(self.PROBE_STOP_POLL_S, end - loop.time())))

    def _exact_probe_stop(self, t: Any) -> bool:
        """Risk on 3721d2e (4): the working proof's bound identity: the probe ref is known,
        the listed order's ref is exactly ``probe_stop_cid(ref)``, one share, and its orderId
        equals the stop Trade this process placed (when it placed one). Risk ruling on B4
        (a): with no independently bound exact probe ref (e.g. after a restart) the stop is
        NEVER proven at Stage 1 (held): a "-ps" ref with a one-share base reservation does
        not identify this probe's original stop."""
        ref = self._probe_ref
        o = getattr(t, "order", None)
        if ref is None:
            return False
        try:
            if str(getattr(o, "orderRef", "") or "") != probe_stop_cid(ref):
                return False
            if _dec(getattr(o, "totalQuantity", None)) != 1:
                return False
            mine = self._probe_stop_trade
            if mine is not None and int(getattr(mine.order, "orderId", 0) or 0) != int(getattr(o, "orderId", 0) or 0):
                return False
        except Exception:  # noqa: BLE001 - unknown identity = not proven
            return False
        return True

    async def _probe_stop_proof(self, symbol: str, want: Decimal) -> str | None:
        await self._started()
        self.session.require_read("probe stop")
        contract = await self._stock_contract(symbol)
        con = int(getattr(contract, "conId", 0) or 0)
        if not con:
            return "the contract is not qualified"
        async with self._write_lock:
            own = dict(self.orders.open_sell_intents())
            mark = self._mark(con)
            # risk on B4 (2): the typed cause's identity is sampled BEFORE the read and must
            # be unchanged after it (generation, event mark, coverage epoch)
            gen0, emark0, epoch0 = self.session.connection_generation, self.probe_event_mark(), self.coverage_epoch()
            snap = await self._refresh_open()       # fresh, every client of the account
            # risk on 3179d2b (class sweep): every listed order that is or may be the contract
            # counts (a conId-0 / unknown-identity row is never filtered away), and exactly one
            # own SELL stop may be listed: any other order, BUY or SELL, is unproven
            sells = self._orders_of(snap, symbol, con)
            n_sell = sum(1 for t in sells if str(getattr(t.order, "action", "")) == "SELL")
            if not sells:
                text = (f"0 working SELL order(s) and 0 other listed order(s) of {symbol} (conId {con}), "
                        "not exactly one own stop")
                if (self.session.connection_generation, self.probe_event_mark(), self.coverage_epoch()) != \
                        (gen0, emark0, epoch0):
                    # risk on B4 (2): the read is not coherent: a failed read, never a typed cause
                    return f"{text} (the connection or broker events changed during the read)"
                # risk on 3721d2e (5): typed, so the engine can tell this one cause apart
                ev = self._probe_stop_no_handoff if isinstance(self._probe_stop_no_handoff, dict) else {}
                return StopNotListed(text, ref=self._probe_ref,
                                     attempt=ev.get("attempt") if ev.get("ref") == self._probe_ref else None,
                                     gen=gen0, mark=emark0, epoch=epoch0)
            if len(sells) != 1 or n_sell != 1:
                return (f"{n_sell} working SELL order(s) and {len(sells) - n_sell} other listed order(s) of "
                        f"{symbol} (conId {con}), not exactly one own stop")
            rem = self._working_stop(sells[0], con, own)
            if rem is not None and not self._exact_probe_stop(sells[0]):
                rem = None                  # risk on 3721d2e (4): working, but not THE probe stop
            pending = False
            if rem is None and self._initial_pending_stop(sells[0], con, own, want):
                pending, rem = True, Decimal(1)      # the remaining checks still run in full
            if rem is None:
                raw = self._raw_of(int(sells[0].order.permId or sells[0].orderStatus.permId or 0),
                                   sells[0].order.clientId, sells[0].order.orderId)
                return (f"the stop {_page_order(sells[0])} is not proven working as the probe's own stop "
                        f"(raw {raw['status'] if raw else 'none'}, listed {sells[0].orderStatus.status})")
            if _price(sells[0].order.auxPrice) != want:
                return f"the stop price {sells[0].order.auxPrice!r} is not the recorded {want}"
            self._last_positions = None
            self._positions_cut = None
            await self.own_held_qty(symbol, con)            # newly requested positions
            rows = self._last_positions
            if rows is None:
                return "no fresh positions read"
            broker, why = self._probe_position(symbol, con, list(rows))
            if why:
                return why
            if broker is None:
                return f"no position row of conId {con} (the probe share is not shown)"
            mine = self._journal_net_dec(symbol, foreign=False, con=con)
            foreign = self._journal_net_dec(symbol, foreign=True, con=con)
            if mine is None or foreign is None:
                return "an execution of the contract in the bot's journal has no finite, positive quantity"
            if self._mark(con) != mark:
                return "the contract's orders, fills or positions changed during the proof"
            n_unid = self._probe_unidentified_execs(symbol)
            if n_unid:
                return (f"the bot's journal holds {n_unid} execution(s) without a usable conId that may be "
                        f"{symbol} on this account; Stage 1 cannot attribute the probe share exactly")
            if mine != PROBE_SHARES:
                return f"the bot's journal explains {mine} own shares, not exactly the one probe share"
            # risk on d46d2b6: Stage 1's reduced contract is exact. Broker +1, own journal +1,
            # foreign remainder zero, the stop covers +1. A foreign fill, however netted, is not
            # protection: unproven (pages, entries stay frozen, nothing is cancelled).
            n_foreign = sum(1 for a in self.fills.activities()
                            if int(self._classify(a).get("con_id") or 0) == int(con) and self._classify(a)["foreign"])
            if foreign != 0 or n_foreign:
                return (f"the bot's journal holds {n_foreign} foreign execution(s) of {symbol} (net {foreign}); "
                        "Stage 1 proves only the probe share with no foreign execution")
            if broker != PROBE_SHARES or broker != mine:
                return f"IBKR holds {broker} but the bot's journal explains {mine} own and no foreign"
            if rem != mine:
                return f"the stop covers {rem} but the bot holds {mine}"
            if self._mark(con) != mark:      # pre-publication: no await since, re-checked anyway
                return "the contract's orders, fills or positions changed during the proof"
            if pending:
                return ProofPending("the probe's own stop is still in its initial PendingSubmit (not yet working)")
        return None

    def _initial_pending_stop(self, t: Any, con: int, own: dict[str, Any], want: Decimal) -> bool:
        """Risk on 39a8d78 (i) / lead: True only for the Trade object THIS process's probe-stop
        call returned (identity, not a lookup), for the exact reserved ref of the current
        probe, still in its SDK-local initial PendingSubmit: one log entry, no server status
        callback of any kind (raw), nothing filled, SELL STP GTC of one share at exactly the
        recorded price, this account / clientId / conId, its orderId the send record's. Any
        other state (ApiPending, PreSubmitted, an absent trade, a raw status) is not pending."""
        try:
            o = t.order
            ref = str(o.orderRef or "")
            if (self._probe_stop_trade is None or t is not self._probe_stop_trade or self._probe_ref is None
                    or ref != probe_stop_cid(self._probe_ref) or ref not in own):
                return False
            res = own[ref]
            if (o.action != "SELL" or o.orderType != "STP" or o.tif != "GTC" or _dec(o.totalQuantity) != Decimal(1)
                    or _dec(res[1]) != Decimal(1) or int(res[2] or 0) != int(con)
                    or (getattr(o, "account", "") or "") != self.account or o.clientId != self.settings.client_id
                    or int(getattr(t.contract, "conId", 0) or 0) != int(con) or _price(o.auxPrice) != want):
                return False
            rec = self.orders.lookup(ref)
            if rec is None or not int(o.orderId or 0) or int(rec.order_id or 0) != int(o.orderId):
                return False
            st = t.orderStatus
            if str(st.status or "") != "PendingSubmit" or len(list(getattr(t, "log", []) or [])) != 1:
                return False
            # risk on df08ece (3): an EXPLICIT zero filled (absent / unknown is not initial)
            if _dec(st.filled) != Decimal(0) or list(getattr(t, "fills", []) or []):
                return False
            if (("o", int(o.clientId), int(o.orderId)) in self._raw
                    or (int(o.permId or 0) and ("p", int(o.permId)) in self._raw)):
                return False             # any server status callback at all: not initial
            return True
        except Exception:  # noqa: BLE001 - unknown = not pending
            return False

    def _probe_unidentified_execs(self, symbol: str) -> int:
        """Lead/risk on 77b7db0, Stage 1 stop proof only: the exact-conId journal sums skip a
        row journalled without a usable conId, so a manual SELL + BUY replacement journalled
        that way would leave broker +1 and an exact stop. Every such row, own or foreign, that
        is not positively excluded (another identified account, or another non-blank symbol)
        counts; any count is unproven. The journal row is durable, so this holds on restart."""
        want, n = str(symbol).strip().upper(), 0
        for a in self.fills.activities():
            try:
                cid = int(a.get("con_id") or 0)
            except Exception:  # noqa: BLE001 - unreadable conId = may be it
                cid = 0
            if cid > 0:
                continue
            acct = str(a.get("account") or "").strip()
            if acct and self.account and acct != str(self.account):
                continue      # positively another account
            sym = str(a.get("symbol") or "").strip().upper()
            if sym and sym != want:
                continue      # positively another contract
            n += 1
        return n

    @staticmethod
    def _orders_of(snap: list[Any], symbol: str, con: int) -> list[Any]:
        """Every listed trade that is, or may be, the exact contract: its conId, or no /
        an unreadable conId with the symbol (or no symbol at all)."""
        want, out = str(symbol).upper(), []
        for t in snap:
            c = getattr(t, "contract", None)
            try:
                tc = int(getattr(c, "conId", 0) or 0)
            except Exception:  # noqa: BLE001 - unreadable = may be it
                tc = 0
            names = {str(getattr(c, a, "") or "").upper() for a in ("symbol", "localSymbol")} - {""}
            if tc == int(con) or (tc == 0 and (not names or want in names)):
                out.append(t)
        return out

    def _journal_net_dec(self, symbol: str, *, foreign: bool, con: int) -> Decimal | None:
        """The exact-contract journal net in Decimal (risk on 3179d2b (1)): None when any
        execution of the contract has a non-finite, non-positive or unset quantity, or an
        unknown side, own or foreign."""
        net = Decimal(0)
        for a in self.fills.activities():
            a = self._classify(a)
            if int(a.get("con_id") or 0) != int(con):
                continue
            q = _dec(a.get("qty"))
            if q is None or q <= 0 or a.get("side") not in ("buy", "sell"):
                return None
            if not foreign and not a.get("foreign") and (not self.account or a.get("account") != self.account):
                continue      # W4: own = this exact account only
            if bool(a.get("foreign")) == foreign and a.get("symbol") == symbol:
                net += q if a.get("side") == "buy" else -q
        return net

    def _probe_position(self, symbol: str, con: int, rows: list[Any]) -> tuple[Decimal | None, str | None]:
        """Risk on 3179d2b (1)/(2): THE strict position parser of the probe proofs, tied to
        the known exact stock contract and account. Returns (shares, None) for exactly one
        exact row (this account, STK, finite, not negative), (None, None) when no row of the
        contract exists and nothing ambiguous does, else (None, why). Ambiguous = unproven:
        a row of the contract twice, a row of unknown identity (conId 0 / unreadable) that
        is or may be the symbol, a stock row of the symbol under another conId, or the
        contract's row with another / blank account, another type or a non-finite /
        negative / unset quantity."""
        want = str(symbol).upper()
        hit: list[Any] = []
        for p in rows:
            c = getattr(p, "contract", None)
            try:
                pc = int(getattr(c, "conId", 0) or 0)
            except Exception:  # noqa: BLE001 - unreadable identity = ambiguous
                return None, "a position row has an unreadable contract identity"
            names = {str(getattr(c, a, "") or "").upper() for a in ("symbol", "localSymbol")} - {""}
            if pc == int(con):
                hit.append(p)
            elif pc == 0:
                if not names or want in names:
                    return None, f"a position row of unknown identity (conId 0) may be {want}"
            elif want in names and str(getattr(c, "secType", "") or "STK") == "STK":
                return None, f"a stock position row of {want} under another conId"
        if len(hit) > 1:
            return None, f"{len(hit)} position rows of conId {con} (exactly one coherent row at most)"
        if not hit:
            return None, None
        p = hit[0]
        if str(getattr(p, "account", "") or "") != str(self.account or "") or not self.account:
            return None, "the position row of the contract is not this account"
        if str(getattr(p.contract, "secType", "") or "") != "STK":
            return None, "the position row of the contract is not a stock"
        v = _dec(getattr(p, "position", None))
        if v is None or v < 0:
            return None, "the position row of the contract is not a finite, non-negative quantity"
        return v, None

    def freeze_entries(self, key: str, reason: str) -> None:
        """The engine's freeze (e.g. a filled probe without a verified stop): new trades
        only; exits, stops and own cancels still go."""
        safe = _page_safe(reason, default="new trades paused by the engine")   # security S-B3-1b: the page and status are page-safe
        self.session.block_entries(key, safe, "IBKR new trades paused", safe)
        path = wil.freeze_path(self.orders)          # risk (c): survives a restart
        try:
            if path is not None:
                frozen = wil.read_freezes(path)
                frozen[key] = safe                   # security S-B3-1: stored page-safe too
                wil.write_freezes(path, frozen)
        except Exception as e:  # noqa: BLE001 - in-process hold + page; the interlock holds a restart
            self.session.block_entries("entry_freeze_unsaved", f"entry freeze not saved ({type(e).__name__})",
                                       "IBKR entry freeze not saved", "The freeze holds this process only; "
                                       "order writes are held across a restart by the write interlock.")
            self._interlock_fault(f"entry freeze not saved ({type(e).__name__})")

    def drop_probe_lane(self, ref: str) -> None:
        """The engine's finally: an armed lane never outlives its one attempt."""
        if self._probe_lane is not None and self._probe_lane.get("ref") == ref:
            self._probe_lane = None

    def _stage(self) -> int:
        """M3: min(durable stage, process config); unreadable state = 1."""
        try:
            return entry_fence.effective_stage(self.orders.fence_state(), getattr(self.settings, "entry_stage", 1))
        except Exception:  # noqa: BLE001 - fail closed
            return 1

    def _option_write_gate(self, op: str, *, risk_reducing: bool | None = None) -> None:
        """M5/N3: every option write (open, close, combo, replace, exercise, lapse) is refused
        below stage 3 and while this release caps the stage below 3, synchronously before the
        socket write; N4: no order of any kind while rolled back / quarantined."""
        self._probe_entry_gate(op)
        if entry_fence.STAGE_CAP < 3 or self._stage() < 3:
            raise BrokerError("guard", f"IBKR entry stage {self._stage()} (release cap {entry_fence.STAGE_CAP}): "
                              "options are off below stage 3; not sent", path=f"ibkr:{op}")
        self._order_gate(op)
        if risk_reducing is not None:      # risk (3): the final call, after the durable save
            self._socket_gate(None, op, risk_reducing=risk_reducing)

    def _fence_order(self, ref: str, order: Any, contract: Any, cost: Decimal | None) -> Any:
        """F6 inputs from the order as built for the socket (never the caller's intent)."""
        day = at = None
        if not any(k in self.session.entry_blocks for k in CLOCK_BLOCKS):   # any clock fault: unknown day
            try:
                at = self.now()
                day = at.astimezone(_NY).date()
            except Exception:  # noqa: BLE001 - unknown clock = no send
                day = at = None
        return entry_fence.FenceOrder(
            ref=ref, stage=self._stage(), buy=getattr(order, "action", "") == "BUY",
            sec_type=str(getattr(contract, "secType", "") or ""), currency=str(getattr(contract, "currency", "") or ""),
            qty=_dec(getattr(order, "totalQuantity", None)), cost=cost, ny_day=day, account=self.account,
            symbol=bot_symbol(contract) if contract is not None else "",
            order_type=str(getattr(order, "orderType", "") or ""), limit=_dec(getattr(order, "lmtPrice", None)),
            at=at, con_id=int(getattr(contract, "conId", 0) or 0) or None,
            primary_exchange=str(getattr(contract, "primaryExchange", "") or ""),
            tif=str(getattr(order, "tif", "") or ""),
            outside_rth=getattr(order, "outsideRth", None) if isinstance(getattr(order, "outsideRth", None), bool)
            else None)

    @staticmethod
    def _margin_use(order: Any, symbol: str) -> Decimal | None:
        """Maintenance an opening stock order adds (risk_manager's rate table), plus its fee."""
        if order.action != "BUY":
            return Decimal(0)
        q, lmt = _dec(order.totalQuantity), _price(order.lmtPrice)
        if q is None or lmt is None or q <= 0:
            return None
        from stock_agent.risk_manager import _maintenance_rate
        return q * lmt * _maintenance_rate(symbol, lmt) + stock_fee_reserve(q, lmt, _fee_minimum())

    @classmethod
    def _order_cost(cls, order: Any, qty: Any = None, limit: Any = None) -> Decimal | None:
        """All-in cash an opening stock order can consume: a buy's bounded notional plus
        the fee reserve (None when unbounded); a sell (its proceeds never fund) only the
        fee reserve, priced at its limit or stop when it has one."""
        qty = order.totalQuantity if qty is None else qty
        if order.action == "BUY":
            return cls._buy_cost(qty, order.lmtPrice if limit is None else limit)
        q = _dec(qty)
        if q is None or q <= 0:
            return None
        px = next((p for p in (_price(limit), _price(getattr(order, "lmtPrice", None)),
                               _price(getattr(order, "auxPrice", None))) if p is not None), Decimal(0))
        return stock_fee_reserve(q, px, _fee_minimum())

    @staticmethod
    def _buy_cost(qty: Any, limit: Any) -> Decimal | None:
        q, lmt = _dec(qty), _price(limit)
        if q is None or lmt is None or q <= 0:
            return None
        return q * lmt + stock_fee_reserve(q, lmt, _fee_minimum())

    async def _stock_contract(self, symbol: str) -> Any:
        """Stocks are SMART-routed with a primary exchange for disambiguation:
        https://www.interactivebrokers.com/docs/tws-api/contracts/stocks"""
        if symbol in self._contracts:
            return self._contracts[symbol]
        c = Contract(secType="STK", symbol=ib_symbol(symbol), exchange="SMART", currency="USD")
        got = await self._req(lambda: self.ib.qualifyContractsAsync(c), "qualifyContracts")
        got = [g for g in (got or []) if g is not None and getattr(g, "conId", 0)]
        if len(got) != 1:
            raise BrokerError("rejected", f"IBKR could not qualify one stock contract for {symbol}",
                              path="ibkr:qualifyContracts")
        self._contracts[symbol] = got[0]
        return got[0]

    async def submit_order(self, req: OrderRequest, *, skip_guard: bool = False) -> BrokerOrder:
        """Raises BrokerError; uncertain=True means the order may exist under
        req.client_order_id. Never resubmits by itself (the gateway may still deliver)."""
        self._probe_entry_gate("submit", req.client_order_id, req)
        if _OCC_RE.match(req.symbol):
            if self.options is None or not hasattr(self.options, "submit_order"):
                raise BrokerError("guard", "IBKR options orders go through the options desk (not attached)",
                                  path="ibkr:placeOrder")
            self._option_write_gate("submit")
            self.session.require_write("submit")
            return await self.options.submit_order(req)
        await self._started()
        self.session.require_read("submit")
        sell = req.side == "sell"      # M1: a sell is only ever a reduction (no shorts in scope)
        if not sell:
            await self._renew_permit()  # outside the write lock (it may wait for a settle)
        stale = 0
        attempt = 0
        while True:
            attempt += 1
            try:
                async with self._write_lock:
                    sent = await self._submit_stock_locked(req, sell=sell, skip_guard=skip_guard)
                break
            except _ProofStale as e:
                # N1a: the contract changed between the proof and the socket: prove again
                # (bounded); the send itself was never made
                stale += 1
                attempt -= 1
                if stale >= PROOF_ATTEMPTS:
                    self.session._say("critical", f"IBKR {req.symbol} exit not sent: sell proof not stable",
                                      f"{req.client_order_id}: {e.message}; nothing sent, any resting stop stays",
                                      f"sell-proof:{req.client_order_id}")
                    raise BrokerError("guard", e.message, path="ibkr:submit") from e
            except _NotSaved as e:
                # T1: a protective exit refused because its sell intent could not be saved
                # (e.g. a locked orders DB) is retried, bounded (about 2 s in all), with every
                # check re-run; never sent without the intent; then an alert
                if not sell or attempt >= SELL_SAVE_ATTEMPTS:
                    if sell:
                        self.session._say("critical", f"IBKR {req.symbol} exit not sent: orders DB not writable",
                                          f"{req.client_order_id}: {e.message} after {attempt} attempts; nothing "
                                          "sent, any resting stop stays; check the orders DB",
                                          f"sell-save:{req.client_order_id}")
                    raise
                await asyncio.sleep(SELL_SAVE_PAUSE_S)
        if not isinstance(sent, tuple):
            return sent
        return await self._await_ack(*sent)

    # ------------------------------------------------ Stage 2 fast path: native brackets
    async def submit_bracket(self, *, symbol: str, qty: int, limit: float, stop_price: float,
                             client_order_id: str) -> BrokerOrder:
        """Stage 2 (lead ruling after Risk's HOLD on d940dcef): the single-stop bracket, the
        only Stage 2 entry. The parent BUY LMT DAY (allOrNone from the envelope, transmit
        False) and ONE SELL STP GTC child for the same quantity (transmit True), each its own
        exact fenced frame, with no await between the durable write and the last frame:
        https://interactivebrokers.github.io/tws-api/bracket_order.html. No profit-taker and
        no OCA group. Raises BrokerError (uncertain=True: possibly sent)."""
        self._probe_entry_gate("submit", client_order_id)
        await self._started()
        self.session.require_read("submit")
        await self._renew_permit()
        async with self._write_lock:
            sent = await self._submit_bracket_locked(symbol=symbol, qty=qty, limit=limit,
                                                     stop_price=stop_price, cid=client_order_id)
        if not isinstance(sent, tuple):
            return sent
        trade, cid = sent
        out = await self._await_ack(trade, cid)
        await self._bracket_echo_check(cid)
        return out

    def mode_pin_reason(self, env: Any) -> str | None:
        """Risk addendum 78a2c069 items 1-2 / Security 218be1e2 + dca98859: the durable
        envelope's mode, regime, endpoint, keyed account binding and epoch against the config,
        this orders DB's epoch, the broker's account flag, the stream's TradingType-S, this
        connection's current permit and the actual connected endpoint. None = one identity."""
        from stock_agent.ibkr import mode_pin

        try:
            live = self.stream.regime()
        except Exception:  # noqa: BLE001 - unknown = refused
            live = None
        try:
            epoch = self.orders.get_state(wil.EPOCH_KEY)
            lock = wil.interlock_path(self.orders)
            data_dir = os.path.realpath(str(lock.parent)) if lock is not None else None
        except Exception:  # noqa: BLE001 - unknown = refused
            return "the orders DB's epoch is unreadable"
        s = self.session
        try:
            return mode_pin.identity_reason(env, settings=self.settings, data_dir=data_dir, epoch=epoch,
                                            is_paper=s.is_paper_account, stream_regime=live,
                                            permit_regime=getattr(s.permit, "regime", None),
                                            endpoint=s.connected_endpoint())
        except Exception as e:  # noqa: BLE001 - unknown = refused
            return f"the mode pin could not be checked ({type(e).__name__})"

    def _bracket_admission(self, symbol: str, qty: Any, env: Any) -> str | None:
        """Risk blocker 1 and the quantity addendum, synchronous (also re-run right before the
        first frame): exactly ``max_parent_qty`` (1) whole shares; this connection's permit is
        current and ``mode_pin_reason`` passes (the envelope, IBKR_EXPECTED_REGIME, the stream's
        TradingType-S and the permit all name the one pinned regime: live cash, paper cash or
        regt; unknown or stale = refused); inside the NY regular session
        (a queued pre-session order is refused here, not left to outsideRth); one bracket per
        symbol. None = admitted."""
        cap = getattr(env, "max_parent_qty", None)
        if type(cap) is not int or cap != 1 or type(qty) is not int or qty != cap:
            return f"the launch bracket is exactly {cap!r} share(s), not {qty!r}"
        if (why := self.session.account_proof_reason()) is not None:
            return f"the account permit is not current ({why})"
        if why := self.mode_pin_reason(env):
            return why
        try:
            now = self.now().astimezone(timezone.utc)
            hours = entry_fence.session_hours(now.astimezone(_NY).date())
        except Exception:  # noqa: BLE001 - outside the calendar = refused
            hours = None
        if hours is None or not hours[0] <= now < hours[1]:
            return "outside the NY regular session"
        if any(g["symbol"] == symbol for g in self.orders.bracket_groups()):
            return f"{symbol} already has an open bracket (one per symbol)"
        return None

    async def _stage2_entry_gate(self, symbol: str, con: int, qty: Any = None) -> Any:
        """Every Stage 2 entry condition (fail closed), before any write: the envelope, the
        reconcile freeze, unknown order state, the per-symbol block (item 5), the loss latch
        and the first-entry checkpoint (item 4), and no open group that is not PROTECTED or
        PENDING. Returns the envelope."""
        env = self.stage2_envelope()
        if env is None or not self.stage2_enabled():
            raise BrokerError("guard", "IBKR stage 2 entry refused: Stage 2 is not on (stage 2 with a valid "
                              "envelope); not sent", path="ibkr:submit")
        why: str | None = None
        for name, args in (("reconcile_freeze_reason", ()), ("order_state_unknown_reason", ()),
                           ("reconcile_symbol_block", (symbol, con))):
            fn = getattr(self, name, None)
            if fn is None:
                why = f"{name} is not installed (item 5)"
                break
            try:
                why = fn(*args)
            except Exception as e:  # noqa: BLE001 - unknown = refused
                why = f"{name} failed ({type(e).__name__})"
            if why:
                break
        if not why:
            why = self._bracket_admission(symbol, qty, env)
        if not why:
            try:
                from stock_agent.ibkr import stage2_risk
            except ImportError:
                why = "the Stage 2 risk checks are not installed (item 4)"
            else:
                try:
                    settle = getattr(stage2_risk, "settle_first_entry", None)
                    if settle is not None:
                        await settle(self)
                    why = stage2_risk.loss_latch_reason(self) or stage2_risk.first_entry_block(self)
                except Exception as e:  # noqa: BLE001 - unknown = refused
                    why = f"the Stage 2 risk check failed ({type(e).__name__})"
        if not why:
            try:
                for g in self.orders.bracket_groups():
                    p, pwhy = await self._group_protection(g)
                    if p not in (bracket.Protection.PROTECTED, bracket.Protection.PENDING):
                        why = f"the {g['symbol']} bracket is {p.value} ({pwhy})"
                        break
            except BrokerError:
                raise
            except Exception as e:  # noqa: BLE001 - unknown = refused
                why = f"the open brackets could not be checked ({type(e).__name__})"
        if why:
            raise BrokerError("guard", f"IBKR stage 2 entry refused: {why}; not sent", path="ibkr:submit")
        return env

    async def _submit_bracket_locked(self, *, symbol: str, qty: int, limit: float,
                                     stop_price: float, cid: str) -> Any:
        self._order_gate("submit")
        if self._probe_lane is not None or self._probe_sent:
            raise BrokerError("guard", "IBKR bracket: the stage 1 probe lane is armed or sent; not sent",
                              path="ibkr:submit")
        contract = await self._stock_contract(symbol)
        con = int(getattr(contract, "conId", 0) or 0)
        env = await self._stage2_entry_gate(symbol, con, qty)
        gen = self.session.require_write("submit", risk_reducing=False)
        try:
            fields = bracket.legs(ref=cid, qty=qty, limit=Decimal(str(round_price(limit))),
                                  stop_price=Decimal(str(round_price(stop_price))), account=self.account,
                                  aon=env.parent_aon)
        except ValueError as e:
            raise BrokerError("guard", f"IBKR bracket {symbol}: {e}; not sent", path="ibkr:submit") from e
        existing = await self.get_order_by_client_id(cid)
        if existing is not None:
            return existing
        await self._no_option_inventory("submit")
        from stock_agent.ibkr import stage2_risk
        snap = stage2_risk.snapshot(self)
        if inspect.isawaitable(snap):
            snap = await snap
        parent, stop = (Order(**f) for f in fields)
        cost = self._order_cost(parent)
        # no await from here to the last frame
        if (why := self._bracket_admission(symbol, qty, env)) is not None:
            raise BrokerError("guard", f"IBKR stage 2 entry refused: {why}; not sent", path="ibkr:submit")
        self._order_gate("submit", sell_con=con)
        self._final_admission(gen, "submit", cost=cost, order=parent, symbol=symbol, contract=contract,
                              stage2=(snap, env))
        self._bracket_sent_on[cid] = self.session.transport_seq     # the socket its first OCA pin binds to
        try:
            self.orders.record_bracket_send(cid, client_id=self.settings.client_id, submitted_at=self.now(),
                                            qty=qty, symbol=symbol, con_id=con, stop_price=stop.auxPrice,
                                            tp_price=0,       # no profit-taker: a placeholder only
                                            stop_transmit=stop.transmit)    # the exact frame about to be sent
        except Exception as e:  # noqa: BLE001 - not saved = not sent (the debit and reservation stay)
            raise BrokerError("guard", f"IBKR bracket {symbol}: the send record was not saved "
                              f"({type(e).__name__}: {_safe_reason(str(e))}); not sent", path="ibkr:submit") from e
        trades: list[Any] = []
        final = {"issued": False}
        try:
            for leg in (parent, stop):
                last = leg is stop
                if trades:
                    leg.parentId = trades[0].order.orderId
                self._socket_gate(gen, "submit", risk_reducing=False)
                t = self._send_fenced("submit", self.ib.placeOrder, contract, leg,
                                      token=self._order_token(contract, leg),
                                      on_admit=(lambda: final.__setitem__("issued", True)) if last else None)
                trades.append(t)
                self._note_ids(leg.orderRef, order_id=t.order.orderId)
        except BaseException as e:
            if trades and not final["issued"]:
                # Risk blocker 4 / E4: PROVEN not transmitted (the failure came strictly before
                # the transmit=True call was issued): the parent is held untransmitted at the
                # API side; discard it (own exact cancel) and stop new entries
                self.freeze_entries("bracket_incomplete", f"the {symbol} bracket was not completed (the stop "
                                    "was never issued); new entries paused until reconciled")
                try:
                    self._send_fenced("cancel", self.ib.cancelOrder, trades[0].order,
                                      token=self._cancel_token(trades[0].order))
                except Exception as ce:  # noqa: BLE001 - the freeze holds; reconcile decides
                    logger.critical("IBKR bracket %s: parent cancel after an incomplete chain failed: %s",
                                    symbol, type(ce).__name__)
                self.session._say("critical", f"IBKR {symbol} bracket incomplete",
                                  f"{cid}: the stop was never issued ({type(e).__name__}); parent cancel "
                                  "requested; new entries paused", f"bracket-incomplete:{cid}")
            elif final["issued"]:
                # the transmit=True frame was issued and the outcome is unknown: NO automatic
                # cancel, the reservation is kept, entries latched, the broker read decides
                self.freeze_entries("bracket_handoff_unknown", f"the {symbol} bracket's final transmit raised "
                                    f"({type(e).__name__}); outcome unknown, nothing cancelled, reconcile first")
                self.session._say("critical", f"IBKR {symbol} bracket outcome unknown",
                                  f"{cid}: the final transmit raised ({type(e).__name__}); nothing was cancelled "
                                  "and nothing is resent; new entries paused", f"bracket-handoff:{cid}")
            raise
        return trades[0], cid

    async def _bracket_echo_check(self, ref: str) -> None:
        """After the ack: the broker's echo of the two legs (the stop's parentId link, SELL
        STP GTC, AON on the parent, TIF, quantities). Any mismatch latches new entries and
        alerts; nothing is cancelled (Risk blocker 4: no inferred safe cancel)."""
        env = self.stage2_envelope()
        try:
            g = next(x for x in self.orders.bracket_groups() if x["ref"] == ref)
            by = {int(t.order.orderId): t for t in list(self.ib.trades())}
            p, s = by.get(g["parent_id"]), by.get(g["stop_id"])
            bad: list[str] = []
            if p is None or s is None:
                bad.append("a leg is missing from the broker's trades")
            else:
                if int(getattr(s.order, "parentId", 0) or 0) != g["parent_id"]:
                    bad.append("stop parentId")
                if str(getattr(s.order, "tif", "")) != "GTC":
                    bad.append("stop tif")
                if getattr(s.order, "action", "") != "SELL" or getattr(s.order, "orderType", "") != "STP":
                    bad.append("stop is not a SELL STP")
                if _dec(s.order.totalQuantity) != g["qty"]:
                    bad.append("stop quantity")
                if str(getattr(p.order, "tif", "")) != "DAY" or _dec(p.order.totalQuantity) != g["qty"]:
                    bad.append("parent tif/quantity")
                if env is not None and env.parent_aon and getattr(p.order, "allOrNone", None) is not True:
                    bad.append("parent allOrNone not echoed")
        except Exception as e:  # noqa: BLE001 - unknown = latched
            bad = [f"the echo could not be checked ({type(e).__name__})"]
        if not bad:
            await self._pin_at_ack(ref)
        if bad:
            self.freeze_entries("bracket_echo", f"bracket {ref} echo mismatch: {', '.join(bad)}")
            self.session._say("critical", "IBKR bracket echo mismatch", f"{ref}: {', '.join(bad)}; new entries "
                              "paused, the legs at IBKR are left working", f"bracket-echo:{ref}")

    async def _pin_at_ack(self, ref: str) -> None:
        """Risk ruling A / on 259f76c (2): pin the stop's first OCA echo right after the ack,
        from one fresh read on the very socket the bracket went out on (the first
        authoritative raw echo of the exact child), so a later reconnect never leaves it
        unpinned. Any gap pins nothing (the next exact read on this socket tries again; off
        it, only the operator's readback pins). Never raises."""
        try:
            if self._bracket_sent_on.get(ref) != self.session.transport_seq:
                return
            g = next(x for x in self.orders.bracket_groups() if x["ref"] == ref)
            if g["oca_seen"]:
                return
            read = await self._bracket_read()
            g = next(x for x in self.orders.bracket_groups() if x["ref"] == ref)
            if not g["oca_seen"] and (why := self._first_pin(g, bracket.BracketGroup.from_row(g), read[0],
                                                             sent_here=True)) is not None:
                logger.warning("IBKR bracket %s OCA echo not pinned at the ack: %s", ref, why)
        except Exception as e:  # noqa: BLE001 - unpinned: the next exact read on this socket decides
            logger.warning("IBKR bracket %s OCA echo not pinned at the ack: %s", ref, type(e).__name__)

    async def _bracket_read(self) -> tuple[list[Any], dict[int, Decimal]]:  # rows: _BracketRows
        """A fresh broker read for protection: all-client open orders plus this session's
        trades (completed included), and the positions by conId (unknown raises)."""
        gen0 = self.session.connection_generation
        listed = await self._refresh_open()
        positions = await self._positions()
        same = gen0 == self.session.connection_generation == getattr(listed, "gen", None)
        wire = getattr(listed, "wire", None) if same else None      # one connection throughout
        # Risk 78a2c069 (5): every record is kept (order id 0, manual, other clients); only
        # the SAME order re-served (same client, id and no conflicting permId) is folded,
        # the fresher server copy winning. Two distinct records stay two: find_leg refuses them.
        out: list[Any] = []
        at: dict[tuple[Any, int], int] = {}
        cached = list(self.ib.trades())
        for t in cached + list(listed):
            if any(t is x for x in out):
                continue
            oid = int(getattr(t.order, "orderId", 0) or 0)
            key = (getattr(t.order, "clientId", None), oid)
            perm = int(getattr(t.order, "permId", 0) or getattr(t.orderStatus, "permId", 0) or 0)
            if oid and key in at:
                prev = out[at[key]]
                pp = int(getattr(prev.order, "permId", 0) or getattr(prev.orderStatus, "permId", 0) or 0)
                if not (pp and perm and pp != perm):
                    out[at[key]] = t
                    continue
            if oid:
                at.setdefault(key, len(out))
            out.append(t)
        pos: dict[int, Decimal] = {}
        avg: dict[int, Decimal | None] = {}
        if why := _positions_unsound(list(positions)):   # Risk on b3ed837 (2): never summed as zero
            raise BrokerError("uncertain", f"IBKR bracket read: {why}", path="ibkr:reqPositions")
        for p in positions:
            if getattr(p, "account", "") == self.account:
                c = int(getattr(p.contract, "conId", 0) or 0)
                q = _dec(p.position)
                if q is None:
                    raise BrokerError("uncertain", "IBKR bracket read: a position is not a finite quantity",
                                      path="ibkr:reqPositions")
                pos[c] = pos.get(c, Decimal(0)) + q
                avg[c] = _dec(getattr(p, "avgCost", None)) if c not in avg else None   # two rows: unknown
        self._bracket_avg = avg            # reqPositions avgCost per conId, for s2_convert
        # Risk stop-ship (c) on 4b76a4b: a working stop counts only if THIS read's fresh
        # all-client open snapshot lists that exact order (bracket.protection, fresh_open)
        # Risk Q2 on d57e38f: a read listing a stop whose parent link reads 0 takes its own
        # fresh executions proof on the same connection (the detached proof's coverage)
        # Risk S1 on 25c56c4: None (not attempted), the proof, or {"failed": why}; a failed
        # or connection-changed request is never replaced by another (resync's) proof
        execs: dict[str, Any] | None = None
        if any(str(getattr(t.order, "orderRef", "") or "").endswith(bracket.STOP_SUFFIX)
               and not int(getattr(t.order, "parentId", 0) or 0) for t in listed):
            _f, proof, why = await self._exec_proof()
            if proof is None:
                execs = {"failed": why or "the executions request is not proved"}
            elif proof["gen"] != gen0:
                execs = {"failed": "the executions request's connection is not the read's"}
            else:
                execs = proof
        return _BracketRows(out, fresh_open=list(listed), cached=cached, wire=wire,
                            status_rx=self._status_rx_now(), execs=execs), pos

    async def _group_protection(self, g: dict[str, Any], *, require_oca_echo: bool = True,
                                read: tuple[list[Any], dict[int, Decimal]] | None = None,
                                oca: str | None = None, detail: dict[str, Any] | None = None,
                                legacy: Any = None) -> tuple[Any, str]:
        """``oca``: a provisional OCA pin (the operator's readback digest) evaluated as if
        pinned and never persisted (rehearse, and D before its one audited pin). ``detail``
        (Risk R7 on d57e38f), when given, receives the result as data: ``mode`` (a
        bracket.LinkMode or None) and ``pin`` ("durable": the group's stored pin, or
        "provisional": evaluated on ``oca``; None when neither). Only a durable pin
        qualifies start or release; a provisional result is never logged as final."""
        trades, pos = read if read is not None else await self._bracket_read()
        grp = bracket.BracketGroup.from_row(g)
        if oca is not None and not grp.oca_seen:
            from dataclasses import replace as _replace
            grp = _replace(grp, oca_seen=oca)
        cid = int(self.settings.client_id)
        try:
            proof = self._parent_proof(g, bracket.find_leg(trades, g["parent_id"], cid))
        except bracket.Ambiguous:
            proof = None                             # protection reads the same ambiguity as UNKNOWN
        pin = "durable" if g["oca_seen"] else ("provisional" if oca is not None else None)
        p, why, mode = bracket.protection_mode(grp, trades, pos.get(g["con_id"], Decimal(0)),
                                               require_oca_echo=require_oca_echo,
                                 open_intent=self._bracket_open_intent(g), account=str(self.account or ""),
                                 client_id=cid, parent_proof=proof,
                                 # a read without its fresh snapshot proves no working stop
                                 fresh_open=getattr(trades, "fresh_open", ()), cached=getattr(trades, "cached", ()),
                                 wire=getattr(trades, "wire", None), status_rx=getattr(trades, "status_rx", None),
                                 detached_proof=self._detached_gate(g, trades, getattr(trades, "wire", None),
                                                                    legacy))
        got = (p, why)
        if detail is not None:
            detail.update(mode=mode, pin=pin)
        if pin == "durable":
            self._log_link(g, got, mode)               # a provisional result is never logged as final
        if not grp.oca_seen and got[0] in (bracket.Protection.PENDING, bracket.Protection.PROTECTED):
            if mode is not bracket.LinkMode.LINKED:
                # Risk 9 (31 Dec): never a silent first pin on a detached read (only D pins it)
                return bracket.Protection.UNKNOWN, ("the detached stop's OCA echo is not durably pinned "
                                                    "(only the reviewed freeze clear pins it)")
            # the first exact read pins the stop's OCA echo (an opaque digest). Risk ruling A
            # (30 Dec) and on 259f76c (2): from the raw row of the exact child, on the physical
            # connection it was sent on, bound to its durable permId and stop price; a pin that
            # cannot be verified or saved is UNKNOWN (a later read tries again)
            if (why := self._first_pin(g, grp, trades, sent_here=True)) is not None:
                return bracket.Protection.UNKNOWN, why
            if detail is not None:
                detail.update(pin="durable")
            self._log_link(g, got, mode)
        return got

    def _detached_gate(self, g: dict[str, Any], trades: Any, wire: Any, legacy: Any = None, *,
                       execs: Any = _READS_OWN) -> str | None:
        """The detached-parent proof for bracket.protection, computed only when the read's
        stop does not carry the durable parent (a linked stop never needs it). ``execs``:
        the read's own executions result (default), or resync's own for its reconciliation."""
        try:
            stop = bracket.find_leg(list(trades), g["stop_id"], int(self.settings.client_id))
        except bracket.Ambiguous:
            return "the read holds two records for the stop"
        try:
            if stop is None or int(getattr(stop.order, "parentId", 0) or 0) == g["parent_id"]:
                return "the stop is linked (no detached proof needed)"
            pf = int((g.get("parent_fill") or {}).get("perm") or 0)
            rows = [] if wire is None else bracket._wire_rows(stop, bracket.BracketGroup.from_row(g),
                                                              int(self.settings.client_id), wire)
            seen = [getattr(stop.order, "parentPermId", None), *(r.get("parent_perm") for r in rows)]
            if not pf or any(type(v) is not int or v not in (0, pf) for v in seen):
                return "the stop's parent permanent id is neither 0 nor the filled parent's"
            own = getattr(trades, "execs", None) if execs is _READS_OWN else execs
            return self._detached_proof(g, wire, own, legacy if legacy is not None else self._d_legacy)
        except Exception as e:  # noqa: BLE001 - unproven = UNKNOWN
            return f"the detached proof could not be checked ({type(e).__name__})"

    def _log_link(self, g: dict[str, Any], got: tuple[Any, str], link: Any) -> None:
        """Risk 7 (31 Dec): log whether a durably pinned PROTECTED stop is linked or detached,
        on change (no raw ids); the mode is the structured result, never the reason text."""
        if got[0] != bracket.Protection.PROTECTED or link is None:
            return
        mode = "detached" if link is bracket.LinkMode.DETACHED else "linked"
        if self._link_mode.get(g["ref"]) != mode:
            self._link_mode[g["ref"]] = mode
            logger.warning("IBKR bracket %s: PROTECTED, the stop is %s", g["symbol"],
                           "detached from its filled parent (bound by its durable permanent id)"
                           if mode == "detached" else "linked to its parent")

    def _first_pin(self, g: dict[str, Any], grp: Any, trades: Any, *, sent_here: bool,
                   expect: str | None = None, persist: bool = True) -> str | None:
        """Pin the stop's first OCA echo from this read (None: pinned and read back). With
        ``sent_here`` the read must be on the socket the bracket was sent on, by this
        process (no silent pin after a restart or reconnect). Else ``expect`` is the digest
        of the operator's independent readback, which the raw echo must equal."""
        cid = int(self.settings.client_id)
        sent = self._bracket_sent_on.get(g["ref"])
        if sent_here and sent != self.session.transport_seq:
            return ("the stop's OCA echo was never pinned on the connection it was sent on "
                    "(needs the operator's independent readback)")
        if not sent_here and not expect:
            return "the stop's OCA echo needs the operator's independent readback to pin"
        try:
            stop = bracket.find_leg(trades, g["stop_id"], cid)
            # the durable permId as the orders DB holds it now (this read may have learned it)
            cur = next((x for x in self.orders.bracket_groups() if x["ref"] == g["ref"]), None)
        except bracket.Ambiguous:
            stop = cur = None
        known = int((cur or {}).get("stop_perm") or 0)
        if sent_here and (stop is None or bracket.link_mode(stop, grp, cid, getattr(trades, "wire", None),
                                                            getattr(trades, "status_rx", None),
                                                            parent_perm=int(g.get("parent_perm") or 0))
                          is not bracket.LinkMode.LINKED):
            # Risk R6 on d57e38f: an automatic pin only from a read whose SDK record, every raw
            # row and the received orderStatus all carry the durable parent (never detached/mixed)
            return "the stop is not linked to its durable parent on this very read (nothing pinned)"
        dig = None if stop is None or cur is None or cur.get("stop_id") != g["stop_id"] else bracket.pin_oca(
            stop, grp, cid, str(self.account or ""), getattr(trades, "wire", None),
            self.session.connection_generation, perm=known)
        if dig is None:
            return "the stop's first OCA echo could not be verified against its send record"
        if expect is not None and dig != expect:
            return "the stop's OCA echo differs from the operator's independent readback"
        if not persist:
            return None                              # verified on this read, nothing written
        if sent_here:
            # Risk Q3 on d57e38f: the linked provenance anchor, on this very linked read, from
            # the exact stop (R4), before the pin (an unsaved or conflicting anchor pins nothing)
            try:
                rec = self.orders.lookup(g["ref"] + bracket.STOP_SUFFIX)
                lw = None if rec is None else self._stop_learn_gap(stop, rec, {**g, "stop_perm": known})
            except Exception as e:  # noqa: BLE001
                lw = type(e).__name__
            if lw is not None or rec is None or rec.perm_id != known:
                return "the stop is not exactly the group's stop on this read (nothing pinned)"
            if (r := self._linked_perm_gap(stop, trades, g, known)) is not None:
                return f"{r} (nothing pinned)"
            if (r := self._put_anchor({**g, "stop_perm": known}, "linked",
                                      gen=self.session.connection_generation)) is not None:
                return f"{r} (nothing pinned)"
        try:
            self.orders.bracket_set_oca(g["ref"], dig)
            back = next((x for x in self.orders.bracket_groups() if x["ref"] == g["ref"]), None)
        except Exception as e:  # noqa: BLE001 - unsaved = unpinned = UNKNOWN
            logger.warning("IBKR bracket %s OCA echo not saved: %s", g["ref"], type(e).__name__)
            back = None
        if back is None or back.get("oca_seen") != dig:
            return "the stop's first OCA echo was not saved"
        return None

    async def bracket_evidence(self, ref: str) -> dict[str, Any] | None:
        """Item 4's first-entry confirm (read-only): the group's protection and the exact
        evidence behind it, all from ONE fresh broker read. None = no open group for ref."""
        g = next((x for x in self.orders.bracket_groups() if x["ref"] == ref), None)
        if g is None:
            return None
        gen = self.session.connection_generation
        read = await self._bracket_read()
        state, why = await self._group_protection(g, read=read)
        try:
            stop = self._leg(read[0], g["stop_id"])
        except bracket.Ambiguous:
            stop = None
        rem = _dec(getattr(stop.orderStatus, "remaining", None)) if stop is not None else None
        return {"state": state, "why": why, "ref": ref, "symbol": g["symbol"], "con_id": g["con_id"],
                "parent_id": g["parent_id"], "parent_perm": g["parent_perm"], "stop_id": g["stop_id"],
                "stop_perm": g["stop_perm"], "stop_remaining": rem,
                "position": read[1].get(g["con_id"], Decimal(0)), "generation": gen,
                "generation_after": self.session.connection_generation}

    def _on_status_rx(self, trade: Any) -> None:
        """An orderStatus callback actually received on this connection (provenance, not
        field content); a received Filled bracket parent writes its durable fill record."""
        try:
            o, st = trade.order, trade.orderStatus
            gen = self.session.connection_generation
            status = str(getattr(st, "status", "") or "")
            self._status_rx[(getattr(o, "clientId", None), int(getattr(o, "orderId", 0) or 0))] = (
                gen, getattr(st, "whyHeld", None), status, _dec(getattr(st, "filled", None)))
            if status == "Filled":
                self._record_parent_fill(trade, gen)
        except Exception as e:  # noqa: BLE001 - never let an event crash the loop; unrecorded = unproven
            logger.warning("IBKR status provenance not kept: %s", type(e).__name__)

    def _record_parent_fill(self, trade: Any, gen: int) -> None:
        o, st = trade.order, trade.orderStatus
        cid = int(self.settings.client_id)
        if getattr(o, "clientId", None) != cid or getattr(o, "action", "") != "BUY":
            return
        g = next((x for x in self.orders.bracket_groups() if x["ref"] == (getattr(o, "orderRef", "") or "")), None)
        why = getattr(st, "whyHeld", None)
        perm = int(getattr(o, "permId", 0) or getattr(st, "permId", 0) or 0)
        if (g is None or not (isinstance(why, str) and why == "") or perm <= 0
                or int(getattr(o, "orderId", 0) or 0) != g["parent_id"] or g["parent_perm"] not in (0, perm)
                or (getattr(o, "account", "") or "") != self.account or not self.account
                or int(getattr(trade.contract, "conId", 0) or 0) != g["con_id"]
                or _dec(getattr(st, "filled", None)) != g["qty"] or str(getattr(o, "modelCode", "") or "")):
            return
        if self.orders.fence_rollback() is not None or self._witness_gap() is not None:
            return                                   # a rolled-back store never gains a record
        self.orders.bracket_set_parent_fill(g["ref"], {
            "perm": perm, "order_id": g["parent_id"], "client_id": cid, "qty": str(g["qty"]),
            "con_id": g["con_id"], "side": "BUY", "account_fp": fingerprint(self.account), "gen": gen,
            "inc": self._incarnation, "at": datetime.now(timezone.utc).isoformat()})

    def _witness_gap(self) -> str | None:
        """D's read-only external rollback witness check (None = intact); fail closed."""
        check = getattr(self.orders, "s2_rollback_witness_intact", None)
        if check is None:
            return "no rollback witness"
        try:
            return check()
        except Exception as e:  # noqa: BLE001 - unreadable = not intact
            return f"witness unreadable ({type(e).__name__})"

    def _parent_proof(self, g: dict[str, Any], parent: Any | None) -> str | None:
        """Why the parent in this read is not proven fully, terminally Filled (None: it is).
        (a) A Filled orderStatus received on THIS connection, exactly attributed, with an
        explicit empty whyHeld and filled == qty. (b) Else the reconnect equivalent (Risk,
        28 Dec), whyHeld NOT_CARRIED: the durable received-fill record, an intact rollback
        witness, this connection's completed-order Filled row, and journalled executions of
        that permId with no correction/bust that sum exactly to qty; no contradictory
        callback. Any gap = a reason (UNKNOWN). Never writes a record or clears a latch."""
        if parent is None:
            return None                              # rule (e) decides an aged-out parent
        cid, gen = int(self.settings.client_id), self.session.connection_generation
        rx = self._status_rx.get((cid, g["parent_id"]))
        if rx is not None and rx[0] == gen:
            if rx[2] != "Filled":
                return f"the parent's last received status is {rx[2] or 'empty'}"
            if not (isinstance(rx[1], str) and rx[1] == ""):
                return "the parent's received Filled status does not carry an explicit empty whyHeld"
            if rx[3] != g["qty"]:
                return "the parent's received Filled quantity is not the group's"
            return None
        rec = g.get("parent_fill")
        if not isinstance(rec, dict) or rec.get("malformed"):
            return "no durable record of a received Filled parent status (whyHeld not carried)"
        try:
            perm = int(rec["perm"])
            if (rec["order_id"] != g["parent_id"] or rec["client_id"] != cid or Decimal(rec["qty"]) != g["qty"]
                    or rec["con_id"] != g["con_id"] or rec["side"] != "BUY" or g["parent_perm"] not in (0, perm)
                    or rec["account_fp"] != fingerprint(self.account)
                    or (rec["inc"] == self._incarnation and int(rec["gen"]) >= gen)):
                return "the durable fill record does not match the group, account or an earlier connection"
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return "the durable fill record is malformed"
        gap = self.orders.fence_rollback() or self._witness_gap()
        if gap is not None:
            return f"the Stage 2 rollback witness is not intact ({gap})"
        row = (getattr(self, "_completed_rows", {}) or {}).get(perm)
        if (row is None or row.get("gen") != gen or row["status"] != "Filled" or row["filled"] != g["qty"]
                or row["account"] != self.account or row["action"] != "BUY" or row["con"] != g["con_id"]
                or row["client_id"] != cid or row["ref"] != g["ref"]):
            return "no fresh completed-order Filled row on this connection matches the parent"
        if sum(1 for t in (getattr(self, "_completed", None) or [])
               if int(getattr(t.order, "permId", 0) or 0) == perm) != 1:
            return "the completed orders carry the parent's permId more than once"
        rows_of = getattr(self.fills, "exec_rows", None)
        if rows_of is None:
            return "the execution journal is not readable"
        try:
            ex = list(rows_of(perm))
        except Exception as e:  # noqa: BLE001 - unreadable = unproven
            return f"the execution journal is not readable ({type(e).__name__})"
        keys = [r["correction_key"] for r in ex]
        if not ex or len(set(keys)) != len(keys):
            return "the parent's executions are missing or carry a correction"
        if any(r["client_id"] != cid or r["order_ref"] != g["ref"] or int(r["con_id"] or 0) != g["con_id"]
               or str(r["side"]).upper() not in ("BOT", "BUY") or (r.get("account") not in (None, self.account))
               or not (r["shares"] and r["shares"] > 0) for r in ex):
            return "an execution of the parent is not exactly attributed"
        if any(r.get("account") is None for r in ex):
            return "an execution of the parent has no account"
        if sum(Decimal(str(r["shares"])) for r in ex) != g["qty"]:
            return "the parent's executions do not sum to the group quantity"
        return None

    def _leg(self, trades: list[Any], order_id: int) -> Any | None:
        """This client's record of a bracket leg in a read (bracket.find_leg)."""
        return bracket.find_leg(trades, order_id, int(self.settings.client_id))

    def _bracket_open_intent(self, g: dict[str, Any]) -> bool:
        """Any unresolved entry or sell intent of the group's three refs (unknown = open)."""
        refs = {g["ref"], g["ref"] + "-tp", g["ref"] + "-sl"}
        try:
            return bool(refs & (set(self.orders.open_intents()) | set(self.orders.open_sell_intents())))
        except Exception:  # noqa: BLE001 - unreadable = open (never CLOSED on doubt)
            return True

    async def bracket_protection(self, symbol: str) -> Any:
        """The protection of the symbol's open bracket from a fresh read (None: no open group)."""
        env = self.stage2_envelope()
        for g in self.orders.bracket_groups():
            if g["symbol"] == symbol:
                p, _why = await self._group_protection(g)
                return p
        return None

    def bracket_group(self, symbol: str) -> dict[str, Any] | None:
        return next((g for g in self.orders.bracket_groups() if g["symbol"] == symbol), None)

    def bracket_symbols(self) -> list[str]:
        """The symbols with an open bracket group (the engine's protection sweep)."""
        return sorted({g["symbol"] for g in self.orders.bracket_groups()})

    def _bracket_fills(self, g: dict[str, Any]) -> list[tuple[int, str, Any]]:
        """(order id, side, shares) of this client's executions on the group's children,
        one per execId (this session's fills)."""
        out: dict[str, tuple[int, str, Any]] = {}
        for f in list(self.ib.fills()):
            ex = getattr(f, "execution", f)
            oid = int(getattr(ex, "orderId", 0) or 0)
            if oid in (g["tp_id"], g["stop_id"]) and int(getattr(ex, "clientId", -1)) == self.settings.client_id:
                out[str(getattr(ex, "execId", "") or id(ex))] = (oid, str(getattr(ex, "side", "")),
                                                               getattr(ex, "shares", 0))
        return list(out.values())

    def _bracket_release(self, g: dict[str, Any], trades: list[Any], p: Any = None,
                         broker_qty: Decimal | None = None) -> None:
        """Item 4 hand-off. A parent terminal in the read: its disposition, with the fills
        from the durable fill journal (every revision-newest BOT execution of the ref, our
        client id, the contract), source "journal". A parent not in the read (an earlier
        session, lead ruling 28 Dec): the journal when it holds the whole qty with every
        commission, else s2_convert against the broker read (it keeps anything unproven)."""
        rel = getattr(self.orders, "s2_release", None)
        if rel is None:
            return
        try:
            t = self._leg(trades, g["parent_id"])
        except bracket.Ambiguous:
            return                                   # two records: nothing released
        st = server_status(t) if t is not None else ""
        if t is not None and st not in ("Filled", "Cancelled", "ApiCancelled"):
            return
        shares, all_in, fee_known, perm = Decimal(0), Decimal(0), True, 0
        rows = [r for r in self.fills.activities() if r.get("client_order_id") == g["ref"]
                and int(r.get("con_id") or 0) == g["con_id"] and str(r.get("side")).upper() in ("BOT", "BUY")
                and not r.get("foreign")]
        for r in rows:
            q, px, fee = _dec(r["qty"]) or Decimal(0), _dec(r["price"]) or Decimal(0), _dec(r.get("commission"))
            if fee is None or fee < 0 or fee >= Decimal("1e300"):
                fee_known, fee = False, Decimal(0)
            shares, all_in, perm = shares + q, all_in + q * px + fee, int(r.get("order_id") or 0) or perm
        try:
            if t is not None:
                filled = _dec(t.orderStatus.filled) or Decimal(0)
                rel(g["ref"], {"status": st, "filled_qty": filled,
                               "filled_all_in": (all_in if fee_known else None) if filled > 0 else Decimal(0),
                               "executions_reconciled": shares == filled, "source": "journal",
                               "perm": int(getattr(t.order, "permId", 0) or 0)})
            elif rows and shares == g["qty"] and fee_known:
                rel(g["ref"], {"status": "Filled", "filled_qty": shares, "filled_all_in": all_in,
                               "executions_reconciled": True, "source": "journal", "perm": perm})
            elif p in (bracket.Protection.PROTECTED, bracket.Protection.CLOSED):
                conv = getattr(self.orders, "s2_convert", None)
                if conv is not None:
                    conv(g["ref"], broker_qty=broker_qty,
                         avg_cost=getattr(self, "_bracket_avg", {}).get(g["con_id"]),
                         protected=p == bracket.Protection.PROTECTED,
                         nothing_working=p == bracket.Protection.CLOSED)
        except Exception as e:  # noqa: BLE001 - kept reservation = fail closed; logged
            logger.warning("IBKR stage 2 release of %s not done: %s", g["ref"], type(e).__name__)

    async def bracket_check(self, symbol: str) -> tuple[Any, str, bool] | None:
        """Item 3: one fresh read of the symbol's open bracket (None: no open group).
        A partial parent fill (lead D2; an incident, see _bracket_partial_incident), an
        oversell by the stop, or a filled position that is not PROTECTED latches new entries
        and pages; a finished group is closed. Sends nothing except the partial-fill incident
        handler's own exact cancel and stop resize. Returns (protection, why, latched)."""
        g = self.bracket_group(symbol)
        if g is None:
            return None
        env = self.stage2_envelope()
        gen0 = self.session.connection_generation
        read = await self._bracket_read()
        grp = bracket.BracketGroup.from_row(g)
        p, why = await self._group_protection(g, read=read)
        read0 = read
        latch: list[tuple[str, str]] = []
        if bracket.partial_parent(grp, read0[0], int(self.settings.client_id)):    # first read only
            latch.append(("bracket_partial_parent", f"the {symbol} bracket parent filled in part (AON did not hold): "
                          + await self._bracket_partial_incident(g, read0)))
        if p == bracket.Protection.UNKNOWN:
            p, why, read = await self._bracket_confirm(g, symbol, gen0, why, read)
        if not latch and read is not read0 and bracket.partial_parent(grp, read[0], int(self.settings.client_id)):
            # seen only on a confirmation read: latched and paged, never acted on from there
            latch.append(("bracket_partial_parent", f"the {symbol} bracket parent filled in part (AON did not hold): "
                          "seen on a confirmation read, nothing sent: check at IBKR"))
        over = bracket.sell_overfill(grp, self._bracket_fills(g))
        if over:
            latch.append(("bracket_second_sell", f"{symbol}: {over}"))
        if p in (bracket.Protection.UNPROTECTED, bracket.Protection.UNKNOWN):
            latch.append(("bracket_unprotected", f"the {symbol} bracket is {p.value}: {why}"))
        for key, text in latch:
            self.freeze_entries(key, text)
            self.session._say("critical", "IBKR bracket check", f"{text}; new entries paused, nothing sent",
                              f"{key}:{g['ref']}")
        self._bracket_release(g, read[0], p, read[1].get(g["con_id"], Decimal(0)))
        if p == bracket.Protection.CLOSED and not latch:
            self.orders.bracket_close(g["ref"], why, at=datetime.now(timezone.utc))
        return p, "; ".join(t for _k, t in latch) or why, bool(latch)

    async def _bracket_confirm(self, g: dict[str, Any], symbol: str, gen0: int, why: str,
                               read: Any) -> tuple[Any, str, Any]:
        """Lead (28 Dec, availability; Risk's shape): an UNKNOWN from one read is confirmed by
        up to BRACKET_CONFIRM_READS further complete fresh reads (open orders + positions +
        the full unchanged protection check), BRACKET_CONFIRM_S apart, before the caller's
        durable freeze and page. New entries are refused in-process for the whole window
        (set before the first await; counted per group so concurrent checks never lift it
        early). It clears only when a re-read on the SAME generation independently returns
        PROTECTED, or PENDING when the first read saw nothing owned (an owned group never
        recovers to PENDING; CLOSED never clears here, the next check proves it). An
        UNPROTECTED re-read ends it at once; a generation change, an error, cancellation or
        the exhausted budget keep UNKNOWN. Nothing is sent. Returns (protection, why, read)."""
        U, ref = bracket.Protection.UNKNOWN, str(g["ref"])
        key = f"bracket_confirm:{ref}"
        self._bracket_confirming[ref] = self._bracket_confirming.get(ref, 0) + 1
        self.session.entry_blocks[key] = "a bracket check is being confirmed"     # in-process, no page
        grp = bracket.BracketGroup.from_row(g)
        filled_seen = self._bracket_fill_seen(g, read)       # sticky across the window
        try:
            for _ in range(BRACKET_CONFIRM_READS):
                await asyncio.sleep(self._bracket_confirm_s)
                if self.session.connection_generation != gen0:
                    return U, why, read
                try:
                    again = await self._bracket_read()
                    if self.session.connection_generation != gen0:
                        return U, why, read
                    p2, why2 = await self._group_protection(g, read=again)
                    partial = bracket.partial_parent(grp, again[0], int(self.settings.client_id))
                except Exception as e:  # noqa: BLE001 - an unreadable re-read never clears
                    logger.warning("IBKR bracket check confirmation read failed: %s", type(e).__name__)
                    return U, why, read
                if p2 == bracket.Protection.UNPROTECTED:
                    return p2, why2, again
                if partial:        # Risk: a partial seen on a re-read ends the window (never cleared later)
                    return U, why2, again
                filled_seen = filled_seen or self._bracket_fill_seen(g, again)
                owned = again[1].get(g["con_id"], Decimal(0)) != 0
                if not partial and (p2 == bracket.Protection.PROTECTED and owned
                                    or p2 == bracket.Protection.PENDING and not filled_seen):
                    logger.warning("IBKR bracket check: a transient unknown cleared on a fresh re-read: %s",
                                   _safe_reason(why))
                    return p2, why2, again
            return U, why, read
        except BaseException:      # cancelled mid-window: never a clear; freeze and page here
            text = f"the {symbol} bracket is unknown: {why}"
            self.freeze_entries("bracket_unprotected", text)
            self.session._say("critical", "IBKR bracket check", f"{text}; new entries paused, nothing sent",
                              f"bracket_unprotected:{ref}")
            raise
        finally:
            n = self._bracket_confirming.get(ref, 1) - 1
            if n > 0:
                self._bracket_confirming[ref] = n
            else:
                self._bracket_confirming.pop(ref, None)
                self.session.entry_blocks.pop(key, None)

    def _bracket_fill_seen(self, g: dict[str, Any], read: Any) -> bool:
        """Positive fill evidence in one read (Risk: never regressed to PENDING): shares owned
        on the contract, or the parent leg with any fill or a Filled status. Unreadable = seen."""
        try:
            if read[1].get(g["con_id"], Decimal(0)) != 0:
                return True
            parent = self._leg(read[0], g["parent_id"])
            return parent is not None and (bracket._filled(parent) > 0 or server_status(parent) == "Filled")
        except Exception:  # noqa: BLE001 - fail closed: treated as filled
            return True

    async def _bracket_partial_incident(self, g: dict[str, Any], read: Any) -> str:
        """Lead E5 (an incident, not a sizing path): IBKR's sources differ on whether a
        partial parent fill activates part of the child, so nothing is assumed. Cancel the
        parent's remainder (own exact cancel), then if the stop's remaining quantity is not the
        position, change the SAME stop order's quantity to the position (IBKR's documented
        correction: https://www.interactivebrokers.com/campus/ibkr-quant-news/bracket-orders-through-the-tws-api-keeping-the-stop-and-the-target-in-step-with-the-position/).
        Never a second SELL, never a stop cancel. The latch stays until an operator clears it.
        Returns what was done, for the page."""
        done: list[str] = []
        parent = self._leg(read[0], g["parent_id"])
        if parent is not None and server_status(parent) in bracket.WORKING | {"PendingSubmit"}:
            try:
                await self.cancel_order(order_id_of(parent.order, parent.orderStatus))
                done.append("parent remainder cancel requested")
            except BrokerError as e:
                done.append(f"parent remainder cancel failed ({e.kind})")
        try:
            read = await self._bracket_read()
            stop, own = self._leg(read[0], g["stop_id"]), read[1].get(g["con_id"], Decimal(0))
            rem = _dec(getattr(stop.orderStatus, "remaining", None)) if stop is not None else None
            if stop is None or server_status(stop) not in bracket.WORKING:
                done.append("the stop is not working: check at IBKR")
            elif rem != own and own > 0 and own == int(own):
                await self._bracket_child_modify(g, stop, qty=int(own))
                done.append(f"stop quantity change {rem} -> {own} sent")
            else:
                done.append(f"stop remaining {rem} for {own} owned")
        except BrokerError as e:
            done.append(f"stop quantity change not sent ({e.kind}: {_safe_reason(str(e))})")
        except Exception as e:  # noqa: BLE001 - the latch holds
            done.append(f"the incident read failed ({type(e).__name__})")
        return "; ".join(done)

    async def cancel_working_entries(self, reason: str) -> list[str]:
        """Own exact cancels of every open bracket parent that is still working with nothing
        filled (IBKR cancels its held children with it). Filled positions keep their stop."""
        out: list[str] = []
        trades, _pos = await self._bracket_read()
        for g in self.orders.bracket_groups():
            try:
                t = self._leg(trades, g["parent_id"])
            except bracket.Ambiguous:
                out.append(f"{g['symbol']}: the parent's record is ambiguous; not cancelled")
                continue
            if t is None or server_status(t) not in bracket.WORKING | {"PendingSubmit"}:
                continue
            if (_dec(t.orderStatus.filled) or Decimal(0)) > 0:
                continue
            try:
                await self.cancel_order(order_id_of(t.order, t.orderStatus))
                out.append(g["ref"])
            except BrokerError as e:
                logger.critical("IBKR cancel of working entry %s failed: %s", g["ref"], e)
        if out:
            self.session._say("warning", "IBKR working entries cancelled", f"{reason}: {', '.join(out)}",
                              f"cancel-entries:{reason[:40]}")
        return out

    async def bracket_modify(self, symbol: str, *, leg: str, price: float, last_price: float | None = None) -> Any:
        """Stage 2: the only bot-initiated exit, a PRICE-ONLY upward raise of the own native
        stop, same order id and quantity (placeOrder with the same id;
        https://www.interactivebrokers.com/campus/ibkr-quant-news/bracket-orders-through-the-tws-api-keeping-the-stop-and-the-target-in-step-with-the-position/),
        only while the bracket is PROTECTED and the new trigger stays below ``last_price``
        (the bid) by the envelope's exit margin. Every other field is unchanged and checked."""
        if leg != "stop":
            raise BrokerError("guard", f"IBKR bracket modify: only the stop can be changed (not {leg!r})",
                              path="ibkr:replace")
        env = self.stage2_envelope()
        if env is None or not self.stage2_enabled():
            raise BrokerError("guard", "IBKR bracket modify: Stage 2 is not on; not sent", path="ibkr:replace")
        g = self.bracket_group(symbol)
        if g is None:
            raise BrokerError("guard", f"IBKR {symbol}: no open bracket", path="ibkr:replace")
        return await self._bracket_child_modify(g, None, price=price, bid=last_price, margin=env.exit_margin_pct)

    async def _bracket_child_modify(self, g: dict[str, Any], stop_t: Any, *, price: float | None = None,
                                    bid: float | None = None, margin: Any = None, qty: int | None = None) -> Any:
        """One own exact modify of the group's stop: a price raise (bracket_modify, PROTECTED
        only) or, for the partial-fill incident, its quantity set to the position."""
        symbol = g["symbol"]
        fn = getattr(self, "order_state_unknown_reason", None)
        if fn is None or (why := fn()):
            raise BrokerError("guard", f"IBKR bracket modify: {why if fn else 'order state check not installed'}; "
                              "not sent", path="ibkr:replace")
        self._probe_entry_gate("replace")
        await self._started()
        async with self._write_lock:
            read = await self._bracket_read()
            try:
                trade = self._leg(read[0], g["stop_id"])
            except bracket.Ambiguous as e:
                raise BrokerError("guard", f"IBKR {symbol}: the stop's record is ambiguous ({e}): no modify",
                                  path="ibkr:replace") from None
            own = read[1].get(g["con_id"], Decimal(0))
            if qty is None:
                p, pwhy = await self._group_protection(g, read=read)
                if p != bracket.Protection.PROTECTED:
                    raise BrokerError("guard", f"IBKR {symbol} bracket is {p.value} ({pwhy}): no modify",
                                      path="ibkr:replace")
            elif (trade is None or server_status(trade) not in bracket.WORKING or Decimal(qty) != own
                  or own <= 0 or Decimal(qty) >= _dec(trade.order.totalQuantity)):
                raise BrokerError("guard", f"IBKR {symbol}: the stop resize is not a reduction to the position",
                                  path="ibkr:replace")
            if trade is None or self._origin(trade.order) != OWN:
                raise BrokerError("guard", f"IBKR {symbol}: the bracket stop is not ours", path="ibkr:replace")
            # Risk on 259f76c (2): placeOrder re-sends the cached order, and ib_async never folds
            # the broker-assigned OCA onto it: no modify (resize too) while the cached OCA
            # differs from this read's raw echo, until a broker-safe encoding is verified
            wire = getattr(read[0], "wire", None)
            rows = [] if wire is None else bracket._wire_rows(trade, bracket.BracketGroup.from_row(g),
                                                               int(self.settings.client_id), wire)
            raw_oca = {(int(r.get("oca_type") or 0), str(r.get("oca_group") or "")) for r in rows}
            cached_oca = (int(getattr(trade.order, "ocaType", 0) or 0), str(getattr(trade.order, "ocaGroup", "") or ""))
            if raw_oca != {cached_oca}:
                raise BrokerError("guard", f"IBKR {symbol}: the stop's cached OCA fields differ from the broker's "
                                  "echo (or no raw row): no modify until a broker-safe encoding is verified",
                                  path="ibkr:replace")
            order = trade.order
            trigger = _dec(order.auxPrice)
            new = Decimal(str(round_price(float(price)))) if price is not None else trigger
            if qty is None and not bracket.stop_raise_ok(new, trigger, bid, margin):
                raise BrokerError("guard", f"IBKR {symbol}: a stop change must be upward and at most the bid less "
                                  f"the exit margin ({trigger} -> {new}, bid {bid}, margin {margin})",
                                  path="ibkr:replace")
            def shape(o: Any) -> tuple[Any, ...]:
                t = _modify_shape(o)
                return t if qty is None else t[:3] + t[4:]       # a resize may change only the quantity
            keep = shape(order)
            gen = self.session.require_write("replace", risk_reducing=True)
            self._order_gate("replace", sell_con=g["con_id"])
            after = SimpleNamespace(action="SELL", orderRef=order.orderRef, orderType=order.orderType,
                                    totalQuantity=qty if qty is not None else order.totalQuantity,
                                    lmtPrice=getattr(order, "lmtPrice", None), auxPrice=float(new))
            # no await from here to the socket write
            self._final_admission(gen, "replace", risk_reducing=True, cost=self._order_cost(after), order=after,
                                  symbol=symbol, contract=trade.contract)
            old = (getattr(order, "auxPrice", None), order.totalQuantity)
            order.auxPrice = float(new)
            if qty is not None:
                order.totalQuantity = qty
            if shape(order) != keep:      # price-only (or quantity-only): nothing else may differ
                order.auxPrice, order.totalQuantity = old
                raise BrokerError("guard", f"IBKR {symbol}: the stop modify changes more than allowed; not sent",
                                  path="ibkr:replace")
            n_log = len(trade.log)
            try:
                self._socket_gate(gen, "replace", risk_reducing=True)
                self._send_fenced("replace", self.ib.placeOrder, trade.contract, order,
                                  token=self._order_token(trade.contract, order))
            except BrokerError as e:
                if not e.uncertain:
                    order.auxPrice, order.totalQuantity = old
                raise
        waited = 0.0
        while waited < self.settings.ack_timeout:
            err = [e for e in trade.log[n_log:] if getattr(e, "errorCode", 0)]
            if err:
                code = int(err[-1].errorCode)
                raise BrokerError(error_kind(code), f"IBKR modify of {_page_order(trade)} refused: {code} "
                                  f"{_safe_reason(str(err[-1].message))}", code=code, path="ibkr:replace")
            if len(trade.log) > n_log:
                break
            await asyncio.sleep(self._poll_s)
            waited += self._poll_s
        if qty is None:
            try:
                self.orders.bracket_set_price(g["ref"], "stop", new)
            except Exception as e:  # noqa: BLE001 - the broker read is the truth; logged
                logger.warning("IBKR bracket %s price not saved: %s", g["ref"], type(e).__name__)
            try:        # Risk 78a2c069 (5): verify the resulting echo (identity, linkage, OCA)
                await self.bracket_check(symbol)
            except Exception as e:  # noqa: BLE001 - unverified = latched
                self.freeze_entries("bracket_unprotected", f"the {symbol} stop echo after a modify was not verified "
                                    f"({type(e).__name__})")
        return self._view(trade)

    def _order_gate(self, op: str, *, sell_con: int | None = None) -> None:
        """N4/N4a, synchronous: no order of any kind while the orders DB is rolled back or the
        whole account is quarantined; no SELL of a contract whose lost sell is quarantined.
        The store re-checks atomically with the id-map write."""
        try:
            rolled = getattr(self.orders, "fence_rollback", lambda: None)()
            rows = list(getattr(self.orders, "quarantined", lambda: [])())
        except Exception as e:  # noqa: BLE001 - unknown = refused
            rolled, rows = f"rollback check failed ({type(e).__name__})", []
        why = None
        # risk (3): the durable record is re-read at every write boundary; its RESULT decides
        held = self._post_probe_lost()       # risk R1: post-probe, cancels are held too
        held = held or (self._release_held() if op != "cancel" else None)
        if held is None and op != "cancel" and self._interlock_hold:
            held = self._interlock_hold
        if held:
            why = f"write interlock held ({held}): no new orders, stops or replaces in this process"
        elif rolled:
            why = f"{rolled}: no orders until an operator clear_rollback"
        elif any(r.get("client_order_id") == "*" for r in rows):    # orders_store.WHOLE_ACCOUNT
            why = "orders sent before a rollback are unknown (quarantined): no orders until a clean-boundary declaration"
        elif sell_con is not None and any(r.get("side") == "sell" and int(r.get("con_id") or 0) == int(sell_con)
                                          for r in rows):
            why = "a lost SELL of this contract is quarantined (outcome unknown): no SELL of it until resolved"
        if why:
            self.session._say("critical", "IBKR orders refused: rollback / quarantine", why, "orders-rollback")
            raise BrokerError("guard", f"IBKR {op}: {why}; not sent", path=f"ibkr:{op}")

    def _socket_gate(self, gen: int | None, op: str, *, risk_reducing: bool) -> None:
        """Risk (3), on every order write path (submit, probe, replace, option open/close,
        exercise), synchronously, immediately after the durable save and immediately before
        the socket call (no await in between): this process still owns its RUNNING record
        (re-read now), the connection generation the write was admitted on is the current
        one (and, before the probe, the one the admission proved), and the write mode still
        admits it. A refusal keeps the durable reservation (outcome stays recoverable, never
        silently released). Own exact cancels are exempt (risk-reducing, never new
        exposure)."""
        why = self._post_probe_lost() or self._release_held() or self._rearm_wire_veto(op)
        s = self.session
        cur = s.connection_generation
        if why is None and gen is not None and gen != cur:
            why = f"the connection changed after the write was admitted (generation {gen} -> {cur})"
        if why is None and self._arm_gen_bound and self._armed_gen != cur:
            why = "the connection changed since this process proved its admission (re-proving)"
        if why is None:
            why = s.write_mode_reason(risk_reducing=risk_reducing)
        if why is None and not risk_reducing:
            why = broker_hold_reason(self.orders, self.settings)
        if why:
            try:        # the lapse page never changes this refusal (Risk, 30 Dec 2026)
                if getattr(self.settings, "allow_live", None) is True:
                    self._live_regime_veto(True, write_refused=True)
            except Exception:  # noqa: BLE001 - the refusal below is raised either way
                logger.exception("IBKR live regime lapse check at the socket gate failed")
            raise BrokerError("guard", f"IBKR {op}: final socket gate: {why}; not sent (reservation kept)",
                              path=f"ibkr:{op}")

    async def _submit_stock_locked(self, req: OrderRequest, *, sell: bool, skip_guard: bool) -> Any:
        self._order_gate("submit")
        if not sell and (req.type != "limit" or _price(req.limit_price) is None):
            # explicit and first, before any cost arithmetic: a market BUY, or a missing /
            # non-finite / UNSET_DOUBLE / non-positive / unbounded limit, has no bounded cost
            self.drop_probe_lane(req.client_order_id or "")      # an armed probe lane is spent too
            raise BrokerError("guard", f"IBKR opening {req.type} order with limit {req.limit_price!r} has no bounded "
                              "all-in cost (market or unpriced BUY); not sent", path="ibkr:submit")
        if not sell and self._stage() == 2 and entry_fence.STAGE_CAP == 2:
            # Stage 2 fast path (blocker 2): every entry is a native bracket; a plain BUY
            # would leave its fills to a bot-only stop
            raise BrokerError("guard", "IBKR stage 2: a plain BUY is refused; entries go through the native "
                              "bracket (submit_bracket); not sent", path="ibkr:submit")
        # N2: qualify first; holdings, blockers, sizing and ownership are keyed to conId + account
        contract = await self._stock_contract(req.symbol)
        con = int(getattr(contract, "conId", 0) or 0)
        proof = None
        if sell:
            self._order_gate("submit", sell_con=con)
            proof = await self._reduction_snapshot(req.symbol, con, float(req.qty), req.client_order_id)
        gen = self.session.require_write("submit", risk_reducing=sell)
        fields = stock_order_fields(req, account=self.account)
        if not skip_guard:
            await self._guard(req)
        await self._started()
        self.session.require_read("submit")
        existing = await self.get_order_by_client_id(req.client_order_id)
        if existing is not None:
            return existing
        if not sell:
            await self._no_option_inventory("submit")
        order = Order(**fields)
        cid = req.client_order_id
        cost = self._order_cost(order)
        if sell:      # no await from here to the socket write
            held, snap, mark = proof
            if self._mark(con) != mark:      # N1a: fills/orders of the contract changed since the proof
                raise _ProofStale("guard", f"IBKR {req.symbol}: the contract changed after the sell proof; "
                                  "not sent (proving again)", path="ibkr:submit")
            self._one_live_sell(req.symbol, con, "submit", snap)
            self._within_own(req.symbol, con, float(order.totalQuantity), held, "submit")
        self._order_gate("submit", sell_con=con if sell else None)
        lane = self._probe_lane if (not sell and self._probe_lane is not None
                                    and self._probe_lane.get("ref") == cid) else None
        if lane is not None:
            self._probe_lane = None          # single use: a refusal below never re-arms it
            self._probe_bind_check(lane, req, order, contract)
        self._final_admission(gen, "submit", risk_reducing=sell, cost=cost, order=order, symbol=req.symbol,
                              contract=contract, probe=lane)
        if lane is not None:      # P2: consume_probe wrote the id-map row and the entry intent
            # B2: the generic socket gate runs INSIDE the probe's final check (first), so
            # nothing but the sink-time admission sits between that check and the SDK call
            self._probe_socket_check(lane, cid, gen)
        else:
            # S3/S5: the id-map row and a sell's durable reservation, in one transaction, only
            # once every check has passed: a refusal leaves no "outcome unknown" id, and a failed
            # write (known not sent) leaves no phantom sell reservation; never a raw error (S2)
            sell_res = (req.symbol, _dec(order.totalQuantity), con) if sell else None
            self._record_intent(cid, float(order.totalQuantity), op="submit", sell=sell_res, symbol=req.symbol,
                                con_id=con)
        if lane is None:
            self._socket_gate(gen, "submit", risk_reducing=sell)
        def probe_admitted() -> None:
            """Risk R1 (d) / security on bca40e6 (S-a): run by the fence only once this call
            is admitted, synchronously right before the SDK call (no await): from here the
            probe may be out. A refusal before it leaves the probe provably unsent."""
            assert lane is not None
            self._arm_gen_bound = False      # the probe may be out: no later write is pre-probe
            self._probe_sent = True          # from here any generation loss holds everything
            self._probe_gen = gen            # the generation the gates passed on, not a later one
            self._probe_con = int(lane["con_id"])
            self._probe_epoch = (self._fence_rec or {}).get("epoch_id")     # read under this call's flock
            self._probe_ref = str(lane["ref"])
            self._probe_symbol = str(lane["symbol"])
            self._probe_budget, self._probe_wire_left = 1, 2   # unit P: + the one protective stop
        secret = _PROBE_STOP_SECRET.get()
        probe_stop = (sell and self._probe_con is not None and con == self._probe_con
                      and self._probe_ref is not None and cid == probe_stop_cid(self._probe_ref)
                      and secret is not None and secret == self._probe_stop_secret
                      and order.action == "SELL" and order.orderType == "STP" and order.tif == "GTC"
                      and _dec(order.totalQuantity) == Decimal(1) and self._probe_stop_grant is not None
                      and _dec(order.auxPrice) == self._probe_stop_grant)
        try:
            trade = self._send_fenced("submit", self.ib.placeOrder, contract, order,
                                      token=self._order_token(contract, order),
                                      probe_lane=lane is not None, probe_stop=probe_stop,
                                      on_admit=probe_admitted if lane is not None else None,
                                      sink=(self._probe_sink_gate(lane, cid, gen) if lane is not None
                                            else self._probe_stop_sink(cid) if probe_stop else None))
        except BaseException as e:
            if lane is not None and self._probe_sent:   # an uncertain probe send: staffed route now
                self._post_probe_lost(force=f"the probe send raised {type(e).__name__}; its outcome is unknown")
            raise
        if lane is not None:
            self._probe_trade = trade           # the fill evidence for the stop grant (identity)
        if probe_stop:
            self._probe_stop_trade = trade      # identity for the initial-PendingSubmit re-read only
        self._note_ids(cid, order_id=trade.order.orderId)
        return trade, cid

    async def _reduction_snapshot(self, symbol: str, con: int, qty: float, cid: str
                                  ) -> tuple[float, list[Any], tuple[int, int]]:
        """M8/M8a/N1a, under the write lock: release sells with one coherent broker proof,
        then a NEWLY requested positions snapshot; the new sell must be the only live SELL of
        the contract (fresh all-client open orders, never the cache) and fit in
        min(fresh broker long, reconciled own long) of that conId in this account."""
        held, snap, mark = await self._settle_sells(symbol, con)
        self._one_live_sell(symbol, con, "submit", snap)
        try:
            self._within_own(symbol, con, qty, held, "submit")
        except BrokerError:
            await self._latch_unexplained_long(symbol, con)
            raise
        return held, snap, mark

    def _broker_terminal(self, t: Any) -> bool:
        """Terminal on broker evidence only: the server's own last status, never ib_async's
        local Cancelled after any error (202 included), and never absence from an open-order
        list (N1)."""
        st = server_status(t)
        status = str(getattr(t.orderStatus, "status", ""))
        return st in _PROVEN_TERMINAL and not locally_cancelled_after_error(t) and status == st

    def _terminal_proof(self, ref: str, con_id: int, listed: set[str], want: Any = None) -> str | None:
        """N1: the proof that releases an own SELL reservation, tied to the exact broker order
        (permId, else orderId + clientId), conId and account: a RAW server orderStatus
        Cancelled/ApiCancelled/Filled (or a positive completed-orders row with its
        authoritative cumulative), and every executed share journaled (same perm, conId and
        account) to exactly that cumulative. None = not proven (stays reserved)."""
        rec = self.orders.lookup(ref)
        if rec is None or not con_id or self._sell_unsafe(ref):
            return None
        if want is None:
            try:
                want = self.orders.open_sell_intents()[ref][1]
            except Exception:  # noqa: BLE001 - no durable requested quantity = held
                return None
        want = _dec(want)
        if want is None or not want.is_finite() or want <= 0:
            return None
        perm, oid = int(rec.perm_id or 0), int(rec.order_id or 0)
        cands = [t for t in list(self.ib.trades()) + list(self._completed)
                 if (t.order.orderRef or "") == ref and t.order.clientId == rec.client_id]
        if not perm or not oid:       # step-back: no identity inference; both ids known or held
            return None
        hits = [t for t in cands if int(t.order.permId or t.orderStatus.permId or 0) == perm
                and int(t.order.orderId or 0) == oid]     # W9: a row missing either id is held
        for t in cands:       # W8f: any order sharing either id must agree on every present id
            po, ps = int(t.order.permId or 0), int(t.orderStatus.permId or 0)
            p, o = po or ps, int(t.order.orderId or 0)
            if po and ps and po != ps:
                return None
            if ((perm and p == perm) or (oid and o == oid)) and ((perm and p and p != perm) or (oid and o and o != oid)):
                return None
        if not hits or any(t.order.action != "SELL" or int(getattr(t.contract, "conId", 0) or 0) != con_id
                           or (getattr(t.order, "account", "") or "") != self.account for t in hits):
            return None
        if any(order_id_of(t.order, t.orderStatus) in listed for t in hits):
            return None                         # still listed as working by the fresh read
        raw = self._raw_of(perm, rec.client_id, oid)
        if raw is not None and raw["status"] in _PROVEN_TERMINAL:
            cum, src = _dec(raw["filled"]), f"raw {raw['status']}"
            status, remaining = raw["status"], raw.get("remaining")
            perm = perm or raw["perm"]
            ev = (raw["perm"], raw["client_id"], raw["order_id"])     # the evidence's own identity
        elif raw is not None:
            return None          # W6: this connection's raw says still working: a completed row contradicts it
        else:
            row = self._completed_rows.get(perm) if perm else None
            if (row is None or row.get("gen") != self.session.connection_generation   # W7b
                    or row["status"] not in _PROVEN_TERMINAL or row["con"] != con_id
                    or row["account"] != self.account or row["ref"] != ref or row["client_id"] != rec.client_id
                    or row["action"] != "SELL" or (oid and row["order_id"] and row["order_id"] != oid)):
                return None      # W8f: a present orderId must be this order's
            cum, src = row["filled"], f"completed {row['status']}"
            status, remaining = row["status"], None
            ev = (row["perm"], row["client_id"], row["order_id"])
        if (bad := self._terminal_shape(status, cum, remaining, want, hits)) is not None:
            self._mark_unsafe(ref, bad, ev, cum, con_id)
            return None
        # W8: every exact cumulative this order ever reported is in the durable latch (this
        # evidence too, before deciding): all terminal ones agree and none was ever higher
        got = self._latch(perm=ev[0], client_id=ev[1], order_id=ev[2], filled=cum, terminal=True, ref=ref,
                          con_id=con_id)
        if got is None or got.get("ref") != ref or self._latch_held():
            return None          # not attributed exactly to this order, or evidence not durable yet
        try:
            latch = self.orders.sell_cum_latch(ref)
        except Exception:  # noqa: BLE001 - unknown = held
            return None
        if latch is None or latch["term_min"] is None or not (latch["max"] == latch["term_min"]
                                                              == latch["term_max"] == cum):
            if latch is not None and (latch["term_min"] != latch["term_max"] or latch["max"] != cum):
                self._proof_note[ref] = (f"IBKR reported {ref} with conflicting cumulative fills (highest "
                                         f"{latch['max']:g}, terminal {latch['term_min']}..{latch['term_max']}, "
                                         f"now {cum:g})")
            return None
        journaled = Decimal(0)
        for a in self.fills.activities():
            a = self._classify(a)
            if a.get("client_order_id") == ref and not a.get("foreign"):
                if (a.get("side") != "sell" or not perm or str(a.get("order_id")) != str(perm)
                        or int(a.get("con_id") or 0) != con_id or a.get("account") != self.account):
                    return None
                journaled += _dec(a["qty"]) or Decimal(0)
        if journaled != cum:
            return None
        return f"broker {src}, {cum:g} filled and journaled (perm {perm or 'n/a'})"

    @staticmethod
    def _terminal_shape(status: str, cum: Any, remaining: Any, want: Any, hits: list[Any]) -> str | None:
        """W9a: a terminal record is valid only against the exact durable requested
        quantity: the order's own quantity equals it, the cumulative is within 0..qty, and
        Filled means exactly qty filled (remaining 0 when IBKR sends it). None = valid."""
        qty = want
        if any(_dec(t.order.totalQuantity) != qty for t in hits):
            return f"with an order quantity other than the requested {qty:g}"
        if cum is None or not cum.is_finite() or not 0 <= cum <= qty:
            return f"{status} with cumulative {cum} outside 0..{qty:g}"
        if status == "Filled":
            rem = _dec(remaining) if remaining is not None else Decimal(0)
            if cum != qty or rem is None or rem != 0:
                return f"Filled with {cum:g} of {qty:g} (remaining {remaining})"
        return None

    def _sell_unsafe(self, ref: str) -> bool:
        """W9a: a sticky unsafe observation: in this process, or the durable latch's sticky
        conflict (term_min -1, also restored from the sidecar); unreadable = unsafe. Cleared
        only by owner escalation."""
        if ref in self._unsafe_sells:
            self._proof_note.setdefault(ref, self._unsafe_sells[ref])
            return True
        try:
            latch = self.orders.sell_cum_latch(ref)
        except Exception:  # noqa: BLE001 - unknown = unsafe
            latch = {"term_min": Decimal(-1)}
        if latch is not None and latch.get("term_min") is not None and Decimal(latch["term_min"]) < 0:
            self._proof_note.setdefault(ref, f"IBKR evidence for {ref} is a sticky conflict or an invalid "
                                             "terminal record (never released automatically)")
            return True
        return False

    def _mark_unsafe(self, ref: str, bad: str, ev: tuple[int, int, int], cum: Any, con_id: int) -> None:
        """W9a: durable through the fsynced sell evidence (write-ahead file, DB, sidecar);
        a failed write holds every automatic SELL release (W8g) and is replayed at start."""
        why = f"IBKR reported {ref} {bad}: an invalid terminal record (sticky; never released automatically)"
        self._unsafe_sells[ref] = why
        self._proof_note[ref] = why
        got = self._latch(perm=ev[0], client_id=ev[1], order_id=ev[2], filled=cum if cum is not None else Decimal(0),
                          terminal=True, ref=ref, con_id=con_id, invalid=bad)
        if got is None:
            self._proof_note[ref] = why + "; the evidence record was NOT saved (all automatic releases held)"

    def _working_stop(self, t: Any, con: int, own: dict[str, Any]) -> Decimal | None:
        """W9b: positive, fresh, exact-account proof that ``t`` is the bot's own working GTC
        stop for ``con``. ``own`` is the durable reservation table (ref -> (symbol, qty,
        conId)): the order's ref is reserved for this symbol, conId and quantity; its
        permId, orderId and clientId equal the durable send record's; this connection's raw
        server callback carries exactly those ids, a working status and present, finite
        filled and remaining (never defaulted); the order's own status is working too; the
        stop price is a bounded price. Returns the remaining quantity it covers, else None."""
        o = t.order
        ref = o.orderRef or ""
        res = own.get(ref) if ref else None
        if (res is None or o.action != "SELL" or o.orderType != "STP" or o.tif != "GTC"
                or (getattr(o, "account", "") or "") != self.account
                or int(getattr(t.contract, "conId", 0) or 0) != int(con) or int(res[2] or 0) != int(con)
                or bot_symbol(t.contract) != res[0] or o.clientId != self.settings.client_id):
            return None
        try:
            rec = self.orders.lookup(ref)
        except Exception:  # noqa: BLE001 - unknown = no proof
            return None
        perm, oid = int(o.permId or 0), int(o.orderId or 0)
        if (rec is None or not perm or not oid or int(rec.perm_id or 0) != perm or int(rec.order_id or 0) != oid
                or rec.client_id != o.clientId or int(t.orderStatus.permId or perm) != perm):
            return None
        raw = self._raw_of(perm, o.clientId, oid)
        if (raw is None or (raw["perm"], raw["client_id"], raw["order_id"]) != (perm, o.clientId, oid)
                or raw["status"] not in WORKING_AT_IBKR or server_status(t) not in WORKING_AT_IBKR
                or str(t.orderStatus.status or "") not in WORKING_AT_IBKR):
            return None
        total, aux = _dec(o.totalQuantity), _price(o.auxPrice)
        filled, left = _dec(raw.get("filled")), _dec(raw.get("remaining"))
        if (any(v is None for v in (total, aux, filled, left)) or total <= 0 or total != _dec(res[1])
                or not 0 <= filled < total or left != total - filled):
            return None
        return left

    async def _settle_sells(self, symbol: str, con: int) -> tuple[float, list[Any], tuple[int, int]]:
        """N1a: one coherent proof under the account write lock - fresh open orders, raw
        terminal / completed attribution, matching execution cumulative, then NEWLY requested
        positions. A change of connection or of the contract's fills/orders during the
        awaits restarts the proof (bounded); nothing is released from a torn read."""
        for _ in range(PROOF_ATTEMPTS):
            try:
                intents = self.orders.open_sell_intents()
            except Exception as e:  # noqa: BLE001 - unknown = no send
                raise BrokerError("guard", f"IBKR sell reservations unreadable ({type(e).__name__}); not sent",
                                  path="ibkr:submit") from e
            mine = {ref: c for ref, (sym, _q, c) in intents.items() if int(c or 0) == con or (not c and sym == symbol)}
            refused: list[str] = []
            if mine:              # W8e: release only on a NEW strict execution read, never the cached journal
                try:
                    await self._journal_executions(strict=True)
                except Exception as e:  # noqa: BLE001 - refuse settlement: held + alert
                    refused.append(f"the execution read or journal write failed ({type(e).__name__})")
            mark = self._mark(con)
            snap = await self._refresh_open()    # N2/N5: fresh, all clients, consumed below
            listed = {order_id_of(t.order, t.orderStatus) for t in snap}
            self._cancel_inactive(symbol, con, mine)
            if mine and any(not self._raw_proven(ref) for ref in mine):
                await self._fresh_completed()     # N1: the search includes the completed collection
            self._proof_note = {}
            proven = {ref: why for ref, c in mine.items()
                      if not refused and (why := self._terminal_proof(ref, con, listed, intents[ref][1]))}
            self._last_positions = None
            self._positions_cut = None
            held = await self.own_held_qty(symbol, con)     # newly requested, after the proof
            broker = 0.0     # W8e: that same positions read
            for p in self._last_positions if self._last_positions is not None else []:
                if p.account == self.account and getattr(p.contract, "secType", "") in ("STK", "OPT") \
                        and int(getattr(p.contract, "conId", 0) or 0) == con:
                    broker += float(p.position)
            if self._last_positions is None:
                refused.append("no fresh positions read")
            if self._mark(con) != mark:
                continue
            own, foreign = self._journal_net(symbol, foreign=False, con=con), self.foreign_net_qty(symbol, con)
            if abs(own - (broker - foreign)) > 1e-9:     # W8e/W8i: two-sided, never a size clamp
                refused.append(f"IBKR holds {broker:g} but the bot's journal explains {own:g} own + {foreign:g} "
                               "foreign")
            if getattr(self.orders, "fence_rollback", lambda: None)():
                refused.append("the orders DB is rolled back")     # W8b-2
            if refused:
                proven = {}
            released = set()
            if proven and (held_why := self._release_held()):
                refused.append(f"write interlock held ({held_why})")
                proven = {}
            for ref, why in proven.items():
                if self._release_held():          # re-checked synchronously before each release write
                    break
                try:
                    self.orders.resolve_sell_intent(ref, why=why, at=datetime.now(timezone.utc))
                    released.add(ref)
                except Exception as e:  # noqa: BLE001 - stays reserved (fail closed)
                    logger.exception("IBKR sell reservation release failed: %s", e)
                    refused.append(f"the release write failed ({type(e).__name__})")
            stuck = [ref for ref in mine if ref not in released and self._terminal_evidence(ref)]
            if stuck:
                self._hold_sell(symbol, con, stuck, refused + [self._proof_note[r] for r in stuck
                                                               if r in self._proof_note], snap, broker)
            elif not set(mine) - released:
                self.session.unblock_entries(f"sell-held:{con}")
            return held, snap, mark
        raise _ProofStale("guard", f"IBKR {symbol}: fills or orders of the contract kept changing during the "
                          "sell proof; not sent", path="ibkr:submit")

    def _cancel_inactive(self, symbol: str, con: int, mine: dict[str, Any]) -> None:
        """U3: Inactive is not terminal (IBKR can reinstate it). An own reserved SELL seen
        Inactive gets one cancel per connection (cancels stay allowed); its reservation is
        released only by N1 proof (raw Cancelled/ApiCancelled or a completed-orders row)."""
        gen = self.session.connection_generation
        for t in list(self.ib.trades()):
            ref = t.order.orderRef or ""
            if ref not in mine or t.order.clientId != self.settings.client_id or t.order.action != "SELL" \
                    or int(getattr(t.contract, "conId", 0) or 0) != con or self._raw_terminal(t):
                continue
            perm = int(t.order.permId or t.orderStatus.permId or 0)
            raw = self._raw_of(perm, t.order.clientId, t.order.orderId)
            status = raw["status"] if raw is not None else str(t.orderStatus.status or "")
            if status != "Inactive" or self._inactive_cancelled.get(ref) == gen:
                continue
            self._inactive_cancelled[ref] = gen
            try:
                self._final_admission(gen, "cancel", risk_reducing=True)
                self._send_fenced("cancel", self.ib.cancelOrder, t.order,
                                  token=self._cancel_token(t.order))
                did = "A cancel was sent"
            except Exception as e:  # noqa: BLE001 - stays blocked (fail closed)
                logger.warning("IBKR cancel of Inactive SELL %s failed: %s", ref, e)
                did = f"The cancel was NOT sent ({type(e).__name__})"
            self.session._say("critical", f"IBKR {symbol}: own SELL {ref} is Inactive",
                              f"{ref} is Inactive at IBKR (not terminal: it can be reinstated). {did}; "
                              "the contract stays blocked for new SELLs until IBKR confirms the cancel. If it "
                              "does not: cancel it at IBKR, then run the audited resolve_sell action.",
                              f"sell-inactive:{ref}")

    def _raw_proven(self, ref: str) -> bool:
        rec = self.orders.lookup(ref)
        if rec is None:
            return False
        r = self._raw_of(int(rec.perm_id or 0), rec.client_id, int(rec.order_id or 0))
        return r is not None and r["status"] in _PROVEN_TERMINAL

    async def _fresh_completed(self) -> None:
        """A completed-orders read for a sell proof: reused for 2 s, an unanswered one is not
        re-asked for 60 s (reads stay bounded); unknown just means no completed proof."""
        mono = self.session._mono()
        if self._completed_at is not None and mono - self._completed_at < 2.0:
            return
        if self._completed_retry_at is not None and self.now() < self._completed_retry_at \
                and not self._completed_known:
            return
        if not await self._load_completed():
            self._completed_retry_at = self.now() + timedelta(seconds=60)

    def _one_live_sell(self, symbol: str, con: int, op: str, snap: list[Any], *, exclude_ref: str = "") -> None:
        """M8/N1/N2: one live SELL per contract (conId). Any other unreleased own sell
        reservation, any SELL the fresh all-client read lists, any own SELL without a raw
        terminal, or any foreign SELL without a server terminal refuses this one. W8h: so
        does a failed or not-yet-durable sell evidence write (replayed first, so a re-block
        it inserts is read below)."""
        if self._latch_held():
            raise BrokerError("guard", f"IBKR {symbol}: sell fill evidence is not saved in the orders DB (failed "
                              "or pending write); no SELL is sent until it is", path=f"ibkr:{op}")
        try:
            live = [ref for ref, (sym, _q, c) in self.orders.open_sell_intents().items()
                    if (int(c or 0) == con or (not c and sym == symbol)) and ref != exclude_ref]
        except Exception as e:  # noqa: BLE001 - unknown = no send
            raise BrokerError("guard", f"IBKR sell reservations unreadable ({type(e).__name__}); not sent",
                              path=f"ibkr:{op}") from e
        listed = {order_id_of(t.order, t.orderStatus) for t in snap}
        seen: dict[int, Any] = {}
        for t in list(snap) + list(self.ib.trades()) + list(self.ib.openTrades()):
            seen[id(t)] = t
        foreign = []
        for t in seen.values():
            c = int(getattr(t.contract, "conId", 0) or 0)
            if (getattr(t.contract, "secType", "") != "STK" or t.order.action != "SELL"
                    or not self._in_account(t.order) or (exclude_ref and (t.order.orderRef or "") == exclude_ref)
                    or not (c == con or (not c and bot_symbol(t.contract) == symbol))):
                continue
            ours = self._ours(getattr(t.order, "orderRef", ""), t.order.clientId, t.order.permId or t.orderStatus.permId)
            if order_id_of(t.order, t.orderStatus) in listed:
                blocked = True
            elif ours:
                blocked = not (self._raw_terminal(t) or self._completed_terminal(t))
            else:
                blocked = not self._broker_terminal(t)
            if blocked:
                name = _page_order(t)             # lead P4: no broker ids in pages
                logger.warning("IBKR %s: SELL %s live or unresolved (perm %s, order %s)", symbol, name,
                               t.order.permId or t.orderStatus.permId, t.order.orderId)
                live.append(name)
                if not ours:
                    foreign.append(name)
        if foreign:
            self.session._say("critical", f"IBKR {symbol}: a foreign SELL blocks the bot's exit",
                              f"{sorted(set(foreign))} (not from this bot) is working on the same contract; the "
                              "bot sends no second SELL. Resolve it at IBKR.", f"foreign-sell:{con}")
        if live:
            raise BrokerError("guard", f"IBKR {symbol}: another SELL is live or unresolved ({sorted(set(live))}); "
                              "one live SELL per contract: cancel it, wait for a confirmed terminal, then "
                              "resend; not sent", path=f"ibkr:{op}")

    def _within_own(self, symbol: str, con: int, qty: float, held: float | None, op: str) -> None:
        """Synchronous, immediately before the socket write: at most min(the fresh broker
        long snapshot, the reconciled own journal now) of this conId. Beyond = an opening short."""
        own = min(held or 0.0, max(0.0, self._journal_net(symbol, foreign=False, con=con)))
        if not 0 < qty <= own + 1e-9:
            raise BrokerError("guard", f"IBKR sell of {qty:g} {symbol} is beyond the shares the bot owns "
                              f"({own:g}) of contract {con}: an opening short; not sent", path=f"ibkr:{op}")

    async def _no_option_inventory(self, op: str, *, always: bool = False) -> None:
        """M9/M9a: below stage 3 (or for a stage action) a stock opening needs a fresh read
        showing no option position, no working option order (all clients, and none
        unresolved in this session) and no unresolved option write-ahead intent. Unknown =
        refused. Cancelling our own option orders stays allowed (not gated here)."""
        if not always and self._stage() >= 3:
            return
        why = []
        try:
            for p in await self._positions():
                if (getattr(p, "account", self.account) in ("", self.account)
                        and getattr(p.contract, "secType", "") != "STK" and float(p.position or 0) != 0):
                    why.append(f"position {bot_symbol(p.contract)}")
            for t in await self._refresh_open() + list(self.ib.trades()):
                if (getattr(t.contract, "secType", "") != "STK" and self._in_account(t.order)
                        and not self._broker_terminal(t)):
                    why.append(f"order {_page_order(t)}")
                    logger.warning("IBKR option inventory: order perm %s / %s", t.order.permId, t.order.orderId)
            for ref in self.orders.open_intents():
                rec = self.orders.lookup(ref)
                if rec is None:          # V4: a fence-only debit (e.g. a lost stock BUY after a restore)
                    why.append(f"unresolved stock BUY intent {ref}")
                elif getattr(rec, "route", None):
                    why.append(f"unresolved option intent {ref}")
        except BrokerError:
            raise
        except Exception as e:  # noqa: BLE001 - unknown inventory = refused
            raise BrokerError("guard", f"IBKR option inventory unknown ({type(e).__name__}); no entries; not sent",
                              path=f"ibkr:{op}") from e
        if why:
            self.session._say("critical", "IBKR option position below stage 3",
                              f"{len(why)} unresolved item(s): {', '.join(sorted(set(why)))}; new trades refused.",
                              "option_positions")
            raise BrokerError("guard", f"IBKR stage {self._stage()}: the account holds an option position or order, "
                              f"or an unresolved intent ({', '.join(sorted(set(why)))}); no entries; not sent", path=f"ibkr:{op}")

    async def _renew_permit(self) -> None:
        """Lead ruling (one entry per permit): an entry finding no valid permit asks for a
        new account refresh, waiting out the post-fill settle delay, within
        PERMIT_ATTEMPTS refreshes and PERMIT_BUDGET_S. Other entry blocks are not retried.
        Each refusal reason is logged once; the send path still re-checks everything."""
        start = self.session._mono()
        for _ in range(PERMIT_ATTEMPTS):
            why = self.session.account_proof_reason()
            if (why is None or set(self.session.entry_blocks) - {"account_proof"}
                    or self.session.write_reason is not None):
                return
            if self._last_capital_cb is not None:
                wait = self._last_capital_cb + SETTLE_S + 0.1 - self.session._mono()
                if wait > 0:
                    if self.session._mono() + wait - start > PERMIT_BUDGET_S:
                        return
                    await self._settle_sleep(wait)
            try:
                await self.get_account()
            except BrokerError as e:
                self._log_refusal(f"account refresh failed: {e}")
                return
            if self.session.permit is None:
                self._log_refusal(self.session.entry_blocks.get("account_proof", "no permit"))
            if self.session._mono() - start > PERMIT_BUDGET_S:
                return

    def _log_refusal(self, why: str) -> None:
        if why not in self._refusals_logged:
            if len(self._refusals_logged) > 100:
                self._refusals_logged.clear()
            self._refusals_logged.add(why)
            logger.warning("IBKR entry permit not issued: %s", why)

    async def _await_ack(self, trade: Any, cid: str) -> BrokerOrder:
        waited = 0.0
        while waited < self.settings.ack_timeout:
            perm = int(trade.order.permId or trade.orderStatus.permId or 0)
            if locally_cancelled_after_error(trade) and not perm:
                code, msg = last_error(trade) or (0, "rejected")
                raise BrokerError(error_kind(code), f"IBKR rejected {cid}: {code} {msg}", code=code,
                                  path="ibkr:placeOrder")
            if perm and (server_status(trade) in _ACK_STATES or trade.fills):
                self._note_ids(cid, perm_id=perm)
                return self._view(trade)
            await asyncio.sleep(self._poll_s)
            waited += self._poll_s
        found = None
        try:
            found = await self.get_order_by_client_id(cid)
        except BrokerError as e:
            logger.warning("lookup of %s after ack timeout failed: %s", cid, e)
        if found is not None and not found.id.startswith("pending:"):
            return found
        raise BrokerError("timeout", f"IBKR did not acknowledge {cid} in {self.settings.ack_timeout:g}s",
                          uncertain=True, path="ibkr:placeOrder")

    async def _guard(self, req: OrderRequest) -> None:
        """Same rules as AlpacaClient._guard: never open or enlarge a short, never sell
        more than is free. IBKR itself would open a short, so this is the protection."""
        if req.position_intent == "sell_to_open":
            raise BrokerError("guard", f"refused: {req.symbol} sell_to_open would open a short", path="ibkr:placeOrder")
        if req.side == "sell":
            if req.position_intent != "sell_to_close":
                raise BrokerError("guard", f"refused: equity sell must be sell_to_close ({req.symbol})",
                                  path="ibkr:placeOrder")
            pos = await self.get_position(req.symbol)
            if pos is None or not pos.is_long:
                raise BrokerError("guard", f"refused: no long position in {req.symbol}; selling would open a short",
                                  path="ibkr:placeOrder")
            if _dec(req.qty) > _dec(pos.qty_available):
                raise BrokerError("guard", f"refused: sell {req.qty:g} {req.symbol} exceeds available "
                                  f"{pos.qty_available:g} (held {pos.qty:g})", path="ibkr:placeOrder")
            return
        if req.position_intent not in ("buy_to_open", "buy_to_close"):
            raise BrokerError("guard", f"refused: bad buy intent {req.position_intent}", path="ibkr:placeOrder")
        if req.position_intent == "buy_to_close":
            pos = await self.get_position(req.symbol)
            if pos is None or not pos.is_short:
                raise BrokerError("guard", f"refused: buy_to_close but no short in {req.symbol}",
                                  path="ibkr:placeOrder")
            if _dec(req.qty) > abs(_dec(pos.qty)):
                raise BrokerError("guard", f"refused: cover {req.qty:g} exceeds short {abs(pos.qty):g}",
                                  path="ibkr:placeOrder")

    def _journal_net(self, symbol: str, *, foreign: bool, con: int | None = None) -> float:
        """Signed journal net of a symbol; with ``con`` (N2) only that exact contract."""
        net = 0.0
        for a in self.fills.activities():
            a = self._classify(a)
            if con is not None and int(a.get("con_id") or 0) != int(con):
                continue
            if not foreign and not a.get("foreign") and (not self.account or a.get("account") != self.account):
                continue      # W4: own = this exact account only (blank or another account is not own)
            if bool(a.get("foreign")) == foreign and a.get("symbol") == symbol:
                q = _dec(a.get("qty"))
                if q is None or q <= 0 or a.get("side") not in ("buy", "sell"):   # class sweep: never NaN
                    raise BrokerError("guard", "an execution in the bot's journal has no finite, positive "
                                      "quantity or side: unknown", uncertain=True, path="ibkr:journal")
                net += float(q) if a.get("side") == "buy" else -float(q)
        return net

    def foreign_net_qty(self, symbol: str, con: int | None = None) -> float:
        """Signed net from executions the id map does not own (TWS/mobile/other API)."""
        return self._journal_net(symbol, foreign=True, con=con)

    def _terminal_evidence(self, ref: str) -> bool:
        """W9: IBKR has reported this own SELL done (raw terminal, a terminal completed row
        under its ref, or a terminal cumulative in the latch). Unknown = True (held)."""
        try:
            rec = self.orders.lookup(ref)
            latch = self.orders.sell_cum_latch(ref)
        except Exception:  # noqa: BLE001 - unknown = held
            return True
        if latch is not None and latch.get("term_min") is not None:
            return True
        if rec is not None:
            raw = self._raw_of(int(rec.perm_id or 0), rec.client_id, int(rec.order_id or 0))
            if raw is not None and raw["status"] in _PROVEN_TERMINAL:
                return True
        return any(r.get("ref") == ref and r.get("status") in _PROVEN_TERMINAL for r in self._completed_rows.values())

    def _hold_sell(self, symbol: str, con: int, refs: list[str], why: list[str], snap: list[Any],
                   broker: float) -> None:
        """W9: an own SELL IBKR reports done but that is not proven cleanly stays reserved;
        new trades pause; one critical alert that says whether a broker-confirmed GTC stop
        covers the exact remaining long."""
        try:
            own = dict(self.orders.open_sell_intents())
        except Exception:  # noqa: BLE001 - unknown = no stop proven
            own = {}
        cover, seen = Decimal(0), set()
        for t in snap:        # W9b: only positive, fresh, exact proof counts as coverage
            key = int(t.order.permId or t.orderStatus.permId or 0)
            rem = self._working_stop(t, con, own) if key not in seen else None
            if rem is not None:
                seen.add(key)
                cover += rem
        if broker > 0 and cover == _dec(broker):
            stop = f"A broker-confirmed working GTC stop of the bot covers the {broker:g} shares held."
        else:
            stop = (f"UNCOVERED OR UNVERIFIED EXPOSURE: IBKR holds {broker:g} and broker-confirmed own working "
                    f"GTC stops cover {cover:g}. Staffed manual path: inspect, cancel or flatten at IBKR "
                    "directly.")
        self.session.block_entries(
            f"sell-held:{con}", f"own SELL {', '.join(refs)} of {symbol} held", f"IBKR {symbol}: own SELL held",
            f"Own SELL {', '.join(refs)} of {symbol} (conId {con}) is reported done by IBKR but could not be "
            f"proven cleanly: {'; '.join(why) or 'no exact, consistent terminal record'}. It stays held: no new "
            f"SELL of this contract and no new trades. {stop} The bot will not release it on its own. A "
            "lost-send (quarantined) SELL is released only by the audited clean_boundary action; any other held "
            "SELL needs owner escalation. Do not assume a restart clears it.")

    def _own_net_from(self, held: float, symbol: str, con: int | None) -> float:
        own = self._journal_net(symbol, foreign=False, con=con)
        rest = held - self.foreign_net_qty(symbol, con)
        if held > 0:
            return max(0.0, min(own, rest, held))
        if held < 0:
            return min(0.0, max(own, rest, held))
        return 0.0

    async def own_net_qty(self, symbol: str, con: int | None = None) -> float:
        """The bot's own signed quantity in a stock or OCC option, from its journal (I22):
        bounded by the broker position and by (position - foreign net); 0 when the signs
        disagree. Never larger in size than what the broker holds. With ``con`` (N2): that
        exact contract in this exact account. N5: no positions list = raise."""
        held = 0.0
        for p in await self._positions():
            if p.account != self.account or getattr(p.contract, "secType", "") not in ("STK", "OPT"):
                continue
            c = int(getattr(p.contract, "conId", 0) or 0)
            if (c == int(con) if con is not None else bot_symbol(p.contract) == symbol):
                held += float(p.position)
        return self._own_net_from(held, symbol, con)

    async def _latch_unexplained_long(self, symbol: str, con: int | None = None) -> None:
        """Lead (F6/R3): a close of shares IBKR holds but the bot did not buy cannot happen
        under exclusive mode; it is foreign activity (durable latch, no entries)."""
        held = 0.0
        for p in await self._positions():
            c = int(getattr(p.contract, "conId", 0) or 0)
            if p.account == self.account and getattr(p.contract, "secType", "") == "STK" \
                    and (c == int(con) if con is not None else bot_symbol(p.contract) == symbol):
                held += float(p.position)
        own = await self.own_held_qty(symbol, con)
        if held > own + 1e-9:
            self._foreign_seen(f"position:{symbol}",
                               f"IBKR holds {held:g} {symbol} but the bot's own record is {own:g}")

    async def own_held_qty(self, symbol: str, con: int | None = None) -> float:
        """The bot's own long shares (0 when it is not long)."""
        return max(0.0, await self.own_net_qty(symbol, con))

    async def raw_is_risk_reducing(self, body: dict[str, Any]) -> bool:
        """An options body is risk-reducing when every leg is *_to_close and no larger than
        the bot's own position in that contract on the closing side, and no other own
        working order touches those contracts (lead ruling: classification from the
        bot's own journal quantities)."""
        try:
            units = float(body.get("qty") or 0)
            if body.get("order_class") == "mleg":
                legs = [(str(lg["symbol"]), str(lg.get("side")), str(lg.get("position_intent") or ""),
                         units * float(str(lg.get("ratio_qty", "1")))) for lg in body.get("legs") or []]
            else:
                legs = [(str(body["symbol"]), str(body.get("side")), str(body.get("position_intent") or ""), units)]
        except (KeyError, TypeError, ValueError):
            return False
        if not legs or units <= 0:
            return False
        cid = str(body.get("client_order_id") or "")
        symbols = {sym for sym, *_ in legs}
        for t in self.ib.openTrades():
            if self._origin(t.order) != OWN or (t.order.orderRef or "") == cid:
                continue
            touched = {bot_symbol(t.contract)} | {bot_symbol(f.contract) for f in getattr(t, "fills", []) or []}
            if t.contract.secType == "BAG" or touched & symbols:
                return False  # another own order may already be closing these contracts
        for sym, side, intent, qty in legs:
            if not intent.endswith("_to_close") or qty <= 0:
                return False
            own = await self.own_net_qty(sym)
            if (side == "sell" and own + 1e-9 < qty) or (side == "buy" and -own + 1e-9 < qty) \
                    or side not in ("buy", "sell"):
                return False
        return True

    def _note_ids(self, cid: str, **ids: Any) -> None:
        """After the send: the order is at IBKR, so a failed id write (e.g. a locked DB) must
        not surface as an error; the orderRef still finds it. Alert and carry on."""
        if ids.get("perm_id"):
            self._perm_written[cid] = "the submit acknowledgement"
        try:
            self.orders.record_ids(cid, **ids)
        except Exception as e:  # noqa: BLE001
            self.session._say("warning", "IBKR order id write failed",
                              f"{cid}: {type(e).__name__}; the order was sent", f"ids:{cid}")

    def _record_intent(self, cid: str, qty: float, *, op: str = "submit",
                       sell: tuple[str, Any, int] | None = None, symbol: str = "", con_id: int = 0) -> None:
        kw: dict[str, Any] = {"client_id": self.settings.client_id, "submitted_at": self.now()}
        send = getattr(self.orders, "record_send", None)
        try:
            if send is not None:
                if "con_id" in inspect.signature(send).parameters:
                    kw.update(symbol=symbol, con_id=con_id)
                send(cid, qty=qty, sell=sell, **kw)
                return
            if sell is not None:
                raise TypeError("the order store cannot reserve a sell")
            if "qty" in inspect.signature(self.orders.record_intent).parameters:
                kw["qty"] = qty
            self.orders.record_intent(cid, **kw)
        except Exception as e:  # noqa: BLE001 - write failure (e.g. a locked DB) = no send
            if type(e).__name__ == "SendRefused":     # N4: rolled back / quarantined: never retried
                self.session._say("critical", "IBKR orders refused: rollback / quarantine", str(e), "orders-rollback")
                raise BrokerError("guard", f"IBKR {op}: {e}; not sent", path=f"ibkr:{op}") from e
            raise _NotSaved("guard", f"IBKR order id map / sell reservation not saved ({type(e).__name__}); "
                              "not sent",
                              path=f"ibkr:{op}") from e

    def _own_trade(self, order_id: str, op: str) -> Any:
        trade = self._find(order_id)
        if trade is None:
            logger.warning("IBKR %s: %s not found", op, order_id)      # security P4: id in the log only
            raise BrokerError("not_found", "IBKR order not found (identity in the server journal)", path=f"ibkr:{op}")
        origin = self._origin(trade.order)
        if origin != OWN:
            raise BrokerError("guard", f"refused: {_page_order(trade)} is not the bot's ({origin}); watch-only",
                              path=f"ibkr:{op}")
        return trade

    async def cancel_order(self, order_id: str) -> None:
        """Returns once sent; wait_terminal confirms. Only the placing clientId can
        cancel: https://www.interactivebrokers.com/docs/tws-api/doc/orders/cancel-order"""
        self._probe_entry_gate("cancel")
        await self._started()
        gen = self.session.require_write("cancel", risk_reducing=True)  # own orders only (lead ruling)
        trade = self._own_trade(order_id, "cancel")
        if self._view(trade).is_terminal and not locally_cancelled_after_error(trade):
            return
        if getattr(trade.contract, "secType", "") == "STK" and trade.order.action == "SELL":
            # N4: no cancel of a resting SELL while no new SELL could follow it
            self._order_gate("cancel", sell_con=int(getattr(trade.contract, "conId", 0) or 0))
            await self._sell_write_ready(trade.order.orderRef or order_id)
        self._final_admission(gen, "cancel", risk_reducing=True)
        self._send_fenced("cancel", self.ib.cancelOrder, trade.order,
                          token=self._cancel_token(trade.order))

    async def replace_order(self, order_id: str, **fields: Any) -> BrokerOrder:
        """Modify in place: placeOrder with the same orderId; only qty/limit/stop change.
        The order keeps its id (IBKR has no replacement child):
        https://www.interactivebrokers.com/docs/tws-api/doc/orders/modify-order"""
        self._probe_entry_gate("replace")
        await self._started()
        self.session.require_read("replace")
        trade = self._own_trade(order_id, "replace")
        stock = trade.contract.secType == "STK"
        if not stock:
            self._option_write_gate("replace")
        elif (stage := self._stage()) < 3:
            # M7: no order modification below stage 3 (cancel, confirm terminal, resend)
            raise BrokerError("guard", f"IBKR entry stage {stage}: order modification is off below stage 3 "
                              "(cancel, wait for a confirmed terminal, then send a new order); not sent",
                              path="ibkr:replace")
        sell = trade.order.action == "SELL"
        if not (stock and sell):
            await self._renew_permit()                 # outside the write lock
        async with self._write_lock:
            n_log = await self._replace_locked(trade, order_id, stock=stock, sell=sell, fields=fields)
        waited = 0.0
        while waited < self.settings.ack_timeout:
            err = [e for e in trade.log[n_log:] if getattr(e, "errorCode", 0)]
            if err:
                code = int(err[-1].errorCode)
                raise BrokerError(error_kind(code), f"IBKR modify of {_page_order(trade)} refused: {code} "
                                  f"{_safe_reason(str(err[-1].message))}", code=code, path="ibkr:replace")
            if len(trade.log) > n_log:
                break
            await asyncio.sleep(self._poll_s)
            waited += self._poll_s
        return self._view(trade)

    async def _replace_locked(self, trade: Any, order_id: str, *, stock: bool, sell: bool,
                              fields: dict[str, Any]) -> int:
        allowed = {"qty", "limit_price", "stop_price"}
        bad = set(k for k, v in fields.items() if v is not None) - allowed
        if bad:
            raise BrokerError("guard", f"refused: IBKR modify supports only {sorted(allowed)} (got {sorted(bad)})",
                              path="ibkr:replace")
        symbol = bot_symbol(trade.contract)
        new_qty = whole_shares(float(fields["qty"])) if fields.get("qty") is not None else None
        qty_after = float(new_qty if new_qty is not None else trade.order.totalQuantity)
        ref = getattr(trade.order, "orderRef", "") or ""
        con = int(getattr(trade.contract, "conId", 0) or 0)
        self._modify_gate(stock, "replace")
        snap: list[Any] = []
        mark = None
        if stock and sell:   # stage 3 only (M7); replace re-enable is a stage 3 must-fix
            self._order_gate("replace", sell_con=con)
            held, snap, mark = await self._settle_sells(symbol, con)
            self._one_live_sell(symbol, con, "replace", snap, exclude_ref=ref)
            self._within_own(symbol, con, qty_after, held, "replace")
            reducing = True
        else:
            held = None
            reducing = (not stock and sell and (new_qty is None or new_qty <= float(trade.order.totalQuantity))
                        and qty_after <= await self.own_held_qty(symbol))
        if not stock:
            self._option_write_gate("replace")
        gen = self.session.require_write("replace", risk_reducing=reducing)
        if self._view(trade).is_terminal:
            raise BrokerError("conflict", f"{_page_order(trade)} is already terminal", path="ibkr:replace")
        order = trade.order
        lmt = round_price(float(fields["limit_price"])) if fields.get("limit_price") is not None else order.lmtPrice
        aux = round_price(float(fields["stop_price"])) if fields.get("stop_price") is not None else None
        after = SimpleNamespace(action=order.action, orderRef=getattr(order, "orderRef", ""), orderType=order.orderType,
                                totalQuantity=new_qty if new_qty is not None else order.totalQuantity,
                                lmtPrice=lmt, auxPrice=aux if aux is not None else getattr(order, "auxPrice", None))
        # M4: the whole new order, priced from the fields actually sent (conservative)
        cost = self._order_cost(after)
        if stock and sell:      # no await from here to the socket write
            if self._mark(con) != mark:
                raise BrokerError("guard", f"IBKR {symbol}: the contract changed after the sell proof; not "
                                  "modified", path="ibkr:replace")
            self._one_live_sell(symbol, con, "replace", snap, exclude_ref=ref)
            self._within_own(symbol, con, qty_after, held, "replace")
        self._order_gate("replace", sell_con=con if stock and sell else None)
        self._final_admission(gen, "replace", risk_reducing=reducing, cost=cost, order=after,
                              symbol=symbol, contract=trade.contract)  # before mutating anything
        self._modify_gate(stock, "replace")      # N3: again immediately before the socket (no await after)
        if new_qty is not None:
            order.totalQuantity = new_qty
        if fields.get("limit_price") is not None:
            order.lmtPrice = lmt
        if aux is not None:
            order.auxPrice = aux
        n_log = len(trade.log)
        self._socket_gate(gen, "replace", risk_reducing=reducing)
        self._send_fenced("replace", self.ib.placeOrder, trade.contract, order,
                          token=self._order_token(trade.contract, order))
        return n_log

    def _modify_gate(self, stock: bool, op: str) -> None:
        """N3: no stock modify (and no option write) while this release caps the stage below 3."""
        if not stock:
            self._option_write_gate(op)
        elif entry_fence.STAGE_CAP < 3 or self._stage() < 3:
            raise BrokerError("guard", f"IBKR entry stage {self._stage()} (release cap {entry_fence.STAGE_CAP}): "
                              "order modification is off below stage 3 (cancel, wait for a confirmed terminal, "
                              "then send a new order); not sent", path=f"ibkr:{op}")

    async def wait_terminal(self, order_id: str, *, timeout_s: float, poll_s: float = 2.0) -> BrokerOrder:
        """T3: an own stock SELL is terminal here only with M8a proof (broker terminal for
        that order, every share reconciled, a fresh positions read: its sell reservation
        released); until then it reads "pending_proof", so the caller sends no next SELL."""
        waited = 0.0
        order = await self._proven(order_id, await self.get_order(order_id))
        while not order.is_terminal and waited < timeout_s:
            await asyncio.sleep(poll_s)
            waited += poll_s
            order = await self._proven(order_id, await self.get_order(order_id))
        if order.status == "pending_proof":
            # N1: no proof = stays pending, critical alert, nothing new sent for that conId
            self.session._say("critical", f"IBKR {order.symbol} SELL not proven terminal",
                              f"{order.client_order_id}: no raw broker terminal / completed-orders proof with "
                              "reconciled fills yet; no new SELL of the contract is sent until it is proven.",
                              f"sell-proof:{order.client_order_id}")
        return order

    async def _proven(self, order_id: str, order: BrokerOrder) -> BrokerOrder:
        if not order.is_terminal or order.side != "sell" or _OCC_RE.match(order.symbol or ""):
            return order
        trade = self._find(order_id)
        ref = (trade.order.orderRef or "") if trade is not None else order.client_order_id
        pending = order.model_copy(update={"status": "pending_proof"})
        try:
            intents = self.orders.open_sell_intents()
            if ref not in intents:
                return order
            async with self._write_lock:
                await self._settle_sells(order.symbol, int(intents[ref][2] or 0))
            return pending if ref in self.orders.open_sell_intents() else order
        except Exception as e:  # noqa: BLE001 - unknown = not proven
            logger.info("IBKR %s sell proof not available yet: %s", ref, e)
            return pending

    async def _sell_write_ready(self, ref: str) -> None:
        """T1: an own SELL (a resting stop, a working exit) is cancelled only when the orders
        DB can take the next sell intent now (bounded retry); otherwise it stays resting."""
        probe = getattr(self.orders, "write_probe", None)
        if probe is None:
            return
        for attempt in range(1, SELL_SAVE_ATTEMPTS + 1):
            try:
                probe()
                return
            except Exception as e:  # noqa: BLE001
                if type(e).__name__ == "SendRefused":   # N4: rolled back: no retry, stays resting
                    self.session._say("critical", "IBKR sell not cancelled: orders DB rolled back", f"{ref}: {e}",
                                      "orders-rollback")
                    raise BrokerError("guard", f"IBKR {e}; {ref} stays resting (not cancelled)",
                                      path="ibkr:cancel") from e
                if attempt == SELL_SAVE_ATTEMPTS:
                    self.session._say("critical", "IBKR sell not cancelled: orders DB not writable",
                                      f"{ref}: {type(e).__name__} after {attempt} attempts; the resting SELL "
                                      "stays in place; check the orders DB", f"sell-save:cancel:{ref}")
                    raise BrokerError("guard", f"IBKR orders DB not writable ({type(e).__name__}); {ref} stays "
                                      "resting (not cancelled)", path="ibkr:cancel") from e
                await asyncio.sleep(SELL_SAVE_PAUSE_S)

    # ------------------------------------------------------------ protective stops (I23)

    async def verify_stops(self, expected: list[StopExpectation]) -> list[StopProof]:
        """One proof per expectation, after a fresh server re-read in this generation."""
        await self._started()
        self.session.require_read("verify_stops")
        open_trades = await self._refresh_open()
        gen = self.session.connection_generation
        by_ref: dict[str, Any] = {}
        for t in open_trades:
            ref = t.order.orderRef or ""
            if ref and server_status(t) not in ("Cancelled", "ApiCancelled", "Inactive", "Filled"):
                by_ref[ref] = t
        out = []
        for exp in expected:
            t = by_ref.get(exp.client_order_id)
            if t is None:
                out.append(stop_proof(None, exp, account=self.account, origin=OWN, seen_in_generation=False))
                continue
            seen = self._seen.get(order_id_of(t.order, t.orderStatus)) == gen == self.session.reconciled_generation
            out.append(stop_proof(t, exp, account=self.account, origin=self._origin(t.order),
                                  seen_in_generation=seen))
        return out

    # ------------------------------------------------------------ calendar

    async def get_clock(self) -> MarketClock:
        """Gateway time + the NYSE table (no Alpaca call under BROKER=ibkr)."""
        if not self.session.connected():
            raise BrokerError("network", "IBKR gateway not connected for the clock", path="ibkr:clock")
        async with self._clock_lock:     # one "currentTime" future, spaced like every sample
            if self._clock_ambiguous():
                # Risk R2: nothing is sent on an ambiguous socket. The market clock comes from
                # the local (trusted) clock the gateway's was last proven against, so exits and
                # cancels keep their session gate; entries are vetoed separately.
                self._clock_close()
                return cal.market_clock(self.now())
            gen = self.session.connection_generation
            now, tx, rx, rtt = await self._clock_request()     # the shared send, fault and elapsed path
            if self.session.connection_generation != gen:
                raise BrokerError("network", "IBKR connection changed during the clock read", path="ibkr:clock")
            mid = tx[0] + (rx[0] - tx[0]) / 2
            delta = (now - mid).total_seconds()
            if abs(delta) > MAX_CLOCK_SKEW_S + 1.0 + rtt / 2:    # R10: the same per-sample bound
                self.clock_skew_s = delta
                self._clock_skew_block(delta)
                return cal.market_clock(self.now())               # local fallback under the veto
        return cal.market_clock(now)

    async def get_calendar(self, start: date, end: date) -> list[CalendarDay]:
        return cal.calendar_days(start, end)

    async def check_liquid_hours(self, symbol: str = "SPY") -> list[str]:
        """Cross-check today/next day against SPY liquidHours (health warning on mismatch)."""
        if not self.session.connected():
            raise BrokerError("network", "IBKR gateway not connected", path="ibkr:contractDetails")
        c = Contract(secType="STK", symbol=symbol, exchange="SMART", currency="USD")
        details = await self._req(lambda: self.ib.reqContractDetailsAsync(c), "reqContractDetails")
        if not details:
            raise BrokerError("bad_response", f"no contract details for {symbol}", path="ibkr:contractDetails")
        d = details[0]
        return cal.check_liquid_hours(d.liquidHours, d.timeZoneId)

    # ------------------------------------------------------------ activities

    async def get_activities(self, activity_types: tuple[str, ...] | list[str] | None = ("FILL",), *,
                             after: datetime | None = None, page_size: int = 100, max_pages: int = 20,
                             order_id: str | None = None) -> list[dict]:
        """FILL rows from the execution journal, newest first. The TWS API reports no
        other activity types (deposits, interest, NTA): IBKR_BRIEF I27."""
        await self._started()
        self.session.require_read("activities")
        if activity_types is not None and "FILL" not in activity_types:
            return []
        # Re-read today's executions (all clients, incl. TWS/mobile) so a missed event never
        # hides a fill; the journal dedupes by execId. Earlier days come from the journal only.
        # https://interactivebrokers.github.io/tws-api/executions_commissions.html
        for fill in _strict_list(await self._req(self.ib.reqExecutionsAsync, "reqExecutions"), "reqExecutions"):
            self._journal(fill)                                 # N5: unknown is never empty
        return [self._classify(a) for a in self.fills.activities(after=after, order_id=order_id)]

    def _classify(self, act: dict) -> dict:
        """The persisted id map, not an orderRef prefix, decides what is ours (lead ruling 6;
        anyone can type any orderRef in TWS)."""
        ref = act.get("client_order_id") or ""
        rec = self.orders.lookup(ref) if ref else None
        try:
            perm = int(act.get("order_id") or 0)
        except ValueError:
            perm = 0
        own = rec is not None and perm > 0 and (not rec.perm_id or rec.perm_id == perm)
        out = dict(act, foreign=not own)
        if not own and ref.startswith("sa-"):
            out["client_order_id"] = f"foreign:{ref}"
        return out

    # ------------------------------------------------------------ options (delegated)

    def _need_options(self, name: str) -> Any:
        fn = getattr(self.options, name, None) if self.options is not None else None
        if fn is None:
            raise BrokerError("rejected", f"IBKR options desk not attached ({name})", path=f"ibkr:{name}")
        return fn

    async def submit_raw_order(self, body: dict[str, Any]) -> BrokerOrder:
        fn = self._need_options("submit_raw_order")
        self._option_write_gate("submit_raw_order")
        await self._started()
        self.session.require_read("submit_raw_order")
        reducing = await self.raw_is_risk_reducing(body)
        self.session.require_write("submit_raw_order", risk_reducing=reducing)
        try:
            takes_flag = "risk_reducing" in inspect.signature(fn).parameters
        except (TypeError, ValueError):
            takes_flag = False
        if takes_flag:  # the desk re-checks at send: session.require_write(op, risk_reducing=...)
            return await fn(body, risk_reducing=reducing)
        if reducing:
            # a desk that cannot carry the flag would re-check as an opening write
            self.session.require_write("submit_raw_order")
        return await fn(body)

    async def exercise(self, symbol: str) -> None:
        fn = self._need_options("exercise")
        self._option_write_gate("exercise")
        await self._started()
        self.session.require_write("exercise")
        await fn(symbol)

    async def do_not_exercise(self, symbol: str) -> None:
        fn = self._need_options("do_not_exercise")
        self._option_write_gate("do_not_exercise")
        await self._started()
        self.session.require_write("do_not_exercise")
        await fn(symbol)

    # options permission seam (lead ruling): exits are never gated by it
    async def option_open_permission(self, family: str, *, minimum_level: int, body: dict[str, Any] | None = None,
                                     epoch_id: str | None = None) -> str:
        if self.options is None or getattr(self.options, "option_open_permission", None) is None:
            return "pending"
        return await self.options.option_open_permission(family, minimum_level=minimum_level, body=body,
                                                         epoch_id=epoch_id)

    def option_permission_state(self, *, epoch_id: str | None = None) -> dict[str, dict]:
        fn = getattr(self.options, "option_permission_state", None)
        return fn(epoch_id=epoch_id) if fn is not None else {}

    def register_option_family(self, client_order_id: str, family: str) -> None:
        self._need_options("register_option_family")(client_order_id, family)

    async def option_fee_bound(self, symbol: str, *, now: datetime) -> Any:
        out = self._need_options("option_fee_bound")(symbol, now=now)
        return await out if inspect.isawaitable(out) else out

    async def what_if(self, body: dict[str, Any]):
        from stock_agent.ibkr.options_exec_ibkr import option_preview_off

        if why := option_preview_off():           # lead R2: Stage 1 makes no option preview call
            raise BrokerError("guard", f"{why}; not sent", method="what_if", path="ibkr")
        return await self._need_options("what_if")(body)

    async def get_option_contracts(self, underlying: str, **kw: Any) -> list[dict]:
        return await self._need_options("get_option_contracts")(underlying, **kw)

    async def get_option_snapshots(self, symbols: list[str], *, feed: str | None = None) -> dict[str, dict]:
        return await self._need_options("get_option_snapshots")(symbols, feed=feed)


__all__ = ["IbkrClient", "num"]
