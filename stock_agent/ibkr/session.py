"""IB Gateway session: connect, account validation, live gate, reconnect supervisor,
connectivity codes, connection generations, pacing, health, clean shutdown.

Never raises out of connect()/the supervisor: a down gateway leaves the bot running
with ready=False and a reason. Sources:
- handshake / nextValidId: https://ibkrcampus.com/docs/tws-api/doc/connectivity/establishing-an-api-connection
- broken socket: https://ibkrcampus.com/docs/tws-api/doc/connectivity/broken-api-socket-connection
- codes 1100/1101/1102/1300/2110/326/502/10197: https://www.interactivebrokers.com/docs/tws-api/doc/error/codes
- daily restart / weekly sign-in: https://ibkrcampus.com/docs/tws-api/doc/tws-settings/daily-weekly-reauthentication
- pacing (50 msg/s, error 100, 3 violations disconnect): https://www.interactivebrokers.com/docs/tws-api/doc/pacing-limitations
- managed accounts: https://www.interactivebrokers.com/docs/tws-api/doc/accounts/managed-accounts
- paper account ids start with "DU" (IBKR_BRIEF.md checked facts)
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import logging
import os
import random
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from stock_agent.broker import BrokerError
from stock_agent.ibkr.gateway_marker import DEFAULT_MODE_FILE, MarkerState, marker_state
from stock_agent.ibkr.errors import CONNECTIVITY_LOST, CONNECTIVITY_RESTORED
from stock_agent.margin_capacity import ACCOUNT_MAX_AGE


def exc_name(e: BaseException) -> str:
    """Security S-E2: an exception for status / pages / disk: the class name (plus the errno
    name of an OSError), never its text (which can carry account ids, balances, orders)."""
    name = type(e).__name__
    if isinstance(e, BrokerError):               # our own typed tags, not free text
        return " ".join(x for x in (name, str(getattr(e, "kind", "") or ""), str(getattr(e, "path", "") or "")) if x)
    if isinstance(e, OSError) and e.errno is not None:
        name += f" {errno.errorcode.get(e.errno, e.errno)}"
    return name

logger = logging.getLogger(__name__)

LOCALHOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
# An entry needs a fully verified account refresh on this connection no older than the
# account view's own maximum age (margin_capacity.ACCOUNT_MAX_AGE).
ACCOUNT_PROOF_TTL_S = ACCOUNT_MAX_AGE.total_seconds()
# marker states in which risk-reducing writes stay allowed after a latch (lead rulings)
_REDUCING_OK = frozenset({"degraded", "unverified"})
HEALTH_CLIENT_ID = 90  # reserved by gateway ops for the health probe
_TRUE = frozenset({"1", "true", "yes", "on"})


_TRANSPORT_ERRNO = frozenset({errno.ECONNREFUSED, errno.ETIMEDOUT, errno.EHOSTUNREACH, errno.ENETUNREACH})


def transport_kind(e: BaseException) -> str:
    """Risk da1 (3): "transport" only for a known refusal or timeout of the connect itself
    (ConnectionRefusedError, TimeoutError, OSError ECONNREFUSED/ETIMEDOUT/EHOSTUNREACH/
    ENETUNREACH); anything else (an SDK, parse, identity or permission error) is "other"."""
    if isinstance(e, (ConnectionRefusedError, TimeoutError)):
        return "transport"
    if type(e) is OSError and e.errno in _TRANSPORT_ERRNO:
        return "transport"
    return "other"


PAPER_PORT = 4002      # IB Gateway paper API port (the paper profile pins it)
LIVE_PORT = 4001       # IB Gateway live API port (the live profile pins it)


def cross_mode_reason(settings: Any, account: str | None, is_paper: Any = "unchecked") -> str | None:
    """Paper gate G2 + Security 218be1e2 s.2 (symmetric session tuple): one build, two
    modes, never crossed. LIVE = IBKR_ALLOW_LIVE exactly true, a U account, 127.0.0.1:4001,
    regime cash, the live health marker; PAPER = IBKR_ALLOW_LIVE exactly false, a DU account,
    127.0.0.1:4002, regime exactly cash or regt, the paper health marker path (plan r3 G5).
    Anything else (an unknown mode too) refuses every write. Fixed text only."""
    from stock_agent.ibkr import gateway_marker, mode_pin

    allow_live = getattr(settings, "allow_live", None)
    if why := mode_pin.tuple_reason(allow_live=allow_live, account=account, host=getattr(settings, "host", None),
                                    port=getattr(settings, "port", None),
                                    regime=getattr(settings, "expected_regime", None), is_paper=is_paper):
        return why
    return gateway_marker.mode_path_reason(allow_live, getattr(settings, "gateway_mode_file", None))


@dataclass(frozen=True)
class IbkrSettings:
    """Interim shim until security_config_engineer's settings.py lands."""

    host: str = "127.0.0.1"
    port: int = 4001
    client_id: int = 17
    account: str = ""
    allow_live: bool = False
    connect_timeout: float = 8.0
    request_timeout: float = 15.0
    ack_timeout: float = 10.0
    max_backoff: float = 60.0
    pacing_per_s: float = 40.0
    # Gateway health marker (lead ruling): must read write_enabled/verified_by_operator/ready.
    gateway_mode_file: str = str(DEFAULT_MODE_FILE)
    # The account's expected securities regime (cash | regt | portfolio), pinned by the
    # operator: entries need the stream's TradingType-S to equal it. Unset: no entries.
    expected_regime: str = ""
    # Lead ruling F6: IBKR_ENTRY_STAGE 1 | 2 | 3; missing or invalid = 1 (entry_fence).
    entry_stage: int = 1
    # Security dca98859: the Stage 2 envelope HMAC key (live default in mode_pin).
    stage2_envelope_key_file: str = ""
    # Rule 4: updateAccountTime is "HH:MM" in the Gateway process timezone (zoneinfo name;
    # the server's Gateway runs with TZ=America/New_York). Invalid = no heartbeat (entries off).
    gateway_beat_tz: str = "America/New_York"

    @classmethod
    def from_config(cls, config: Any = None, environ: Mapping[str, str] | None = None) -> IbkrSettings:
        env = os.environ if environ is None else environ

        def pick(attr: str, var: str, default: Any) -> Any:
            v = None
            if config is not None:
                v = getattr(config, attr, None)
                if v is None or v == "":
                    v = getattr(config, var, None)
            if v is None or v == "":
                v = env.get(var)
            return default if v is None or v == "" else v

        allow = pick("ibkr_allow_live", "IBKR_ALLOW_LIVE", False)
        return cls(
            host=str(pick("ibkr_host", "IBKR_HOST", cls.host)),
            port=int(pick("ibkr_port", "IBKR_PORT", cls.port)),
            client_id=int(pick("ibkr_client_id", "IBKR_CLIENT_ID", cls.client_id)),
            account=str(pick("ibkr_account", "IBKR_ACCOUNT", "")).strip(),
            allow_live=_strict_bool(allow),
            gateway_mode_file=str(pick("ibkr_gateway_mode_file", "IBKR_GATEWAY_MODE_FILE", cls.gateway_mode_file)),
            expected_regime=str(pick("ibkr_expected_regime", "IBKR_EXPECTED_REGIME", "")).strip().lower(),
            entry_stage=_entry_stage(pick("ibkr_entry_stage", "IBKR_ENTRY_STAGE", "1")),
            stage2_envelope_key_file=str(pick("ibkr_stage2_envelope_key_file", "IBKR_STAGE2_ENVELOPE_KEY_FILE",
                                              "")).strip(),
            gateway_beat_tz=str(pick("ibkr_gateway_beat_tz", "IBKR_GATEWAY_BEAT_TZ", cls.gateway_beat_tz)).strip(),
        )

    def problem(self) -> str | None:
        if self.host not in LOCALHOSTS:
            return "IBKR_HOST must be localhost"
        if self.client_id == 0:
            return "IBKR_CLIENT_ID 0 is the TWS master id and is not allowed"
        if self.client_id == HEALTH_CLIENT_ID:
            return "IBKR_CLIENT_ID 90 is reserved for the gateway health probe"
        return None


_FALSE = frozenset({"0", "false", "no", "off"})


def _strict_bool(raw: Any) -> Any:
    """IBKR_ALLOW_LIVE: True / False, or None for anything unrecognised (unknown mode: the
    mode pin refuses every write; Risk addendum item 2)."""
    if isinstance(raw, bool):
        return raw
    v = str(raw).strip().lower()
    return True if v in _TRUE else False if v in _FALSE else None


def _entry_stage(raw: Any) -> int:
    from stock_agent.ibkr.entry_fence import entry_stage
    return entry_stage(raw)


def fingerprint(account: str) -> str:
    return hashlib.sha256(account.encode()).hexdigest()[:12]


class IbkrSession:
    """Owns the socket lifecycle. The client registers resync callbacks; a generation is
    reconciled only after every callback succeeded on that same generation."""

    def __init__(self, ib: Any, settings: IbkrSettings, *, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                 rng: Callable[[], float] = random.random, monotonic: Callable[[], float] = time.monotonic,
                 marker: Callable[[str], MarkerState] = marker_state):
        self.ib = ib
        self._marker = marker
        self.marker_latched_generation = -1  # generation on which all markers were last seen valid
        self._marker_alerted: set[str] = set()
        # key -> reason: new (non-risk-reducing) writes refused; exits and stops still go.
        self.entry_blocks: dict[str, str] = {}
        # The one entry permit (entry_permit.EntryPermit) of the last fully verified account
        # refresh; every non-reducing write needs it valid and spends from it (None: never /
        # latched off). permit_spent: all-in cost already sent against it.
        self.permit: Any = None
        self.permit_spent = Decimal(0)
        self.permit_excess_spent = Decimal(0)
        # Opening orders charged to a permit and not yet seen at IBKR (client order id ->
        # (cost, margin use)): an unknown transmit outcome, or a send that overlapped the
        # refresh, stays charged against the next permit until IBKR shows the order.
        self.sent_unseen: dict[str, tuple[Decimal, Decimal]] = {}
        # The client's stream readiness incarnation (a permit carries the value it captured).
        self.incarnation: Callable[[], int] = lambda: 0
        # Extra entry evidence checked at every non-reducing write (the client's account
        # stream proof): each returns why entries are not proven, or None.
        self.entry_evidence: list[Callable[[], str | None]] = []
        self.on_connecting: list[Callable[[], None]] = []   # before each connectAsync
        self.on_bump: list[Callable[[], None]] = []   # risk R1 (a): synchronously at every generation change
        self.on_idle: list[Callable[[], None]] = []   # item 5: each idle supervisor pass (<= 5 s), connected + reconciled
        self.alert: Callable[[str, str, str, str], Any] | None = None  # (level, title, body, key)
        # tester on B2: a pacing clock fault (monotonic backwards / not advancing / non-finite,
        # or the wall-clock bound) refuses the request and calls this (the client latches)
        self.on_clock_fault: Callable[[str], None] | None = None
        self.settings = settings
        self._sleep = sleep
        self._rng = rng
        self._mono = monotonic
        self.connection_generation = 0
        self.reconciled_generation = -1
        self.upstream_lost = False
        self.connect_failure: str | None = None   # risk da1 (3): "transport" | "other" | None
        self.account: str | None = None
        self.is_paper_account: bool | None = None
        self.status_reason: str | None = "not connected yet"
        self.last_error_code: int | None = None
        self.pacing_violations = 0
        self._gate_reason: str | None = "not connected yet"
        self._blocks: dict[str, str] = {}
        self._resync_cbs: list[Callable[[], Awaitable[None]]] = []
        # Risk (12-28): extra write vetoes, ``veto(act)`` -> reason | None; act=False is the
        # side-effect-free form (write_mode_reason), act=True may latch (require_write)
        self.write_vetoes: list[Callable[[bool], str | None]] = []
        self.on_tick: list[Callable[[], None]] = []   # every supervisor pass, connected or not; never raises here
        self._reconciled_cbs: list[Callable[[int], Any]] = []
        self._lock = asyncio.Lock()
        # Lead 29 Dec (real Gateway, defect 1): one resync at a time on this session. connect()'s
        # own resync and the supervisor's raced on one generation and the second reqAllOpenOrders
        # replaced ib_async's single "openOrders" future (the first then timed out). A caller
        # that asked while a resync of the same generation ran joins its outcome (no second run).
        self._resync_lock = asyncio.Lock()
        # Risk R1: +1 on every successful connectAsync (ib_async opens a new asyncio transport
        # each time): the physical-socket identity a clock-request fault is bound to. A logical
        # generation bump (1101/1102 on the same socket) never changes it.
        self.transport_seq = 0
        self._resync_runs = 0                 # finished resync runs (any outcome)
        self._resync_gen = -1                 # the generation the last finished run was for
        self._wake: asyncio.Event | None = None
        self._supervisor: asyncio.Task | None = None
        self._closed = False
        self._disconnect_reason: str | None = None   # why a deliberate close happened (close_socket)
        self._failures = 0
        self._tokens = settings.pacing_per_s
        self._token_t = monotonic()
        self._attach()

    # ------------------------------------------------------------ wiring

    def _attach(self) -> None:
        for name, handler in (("errorEvent", self._on_error), ("disconnectedEvent", self._on_disconnected)):
            ev = getattr(self.ib, name, None)
            if ev is not None:
                ev += handler

    def add_resync(self, cb: Callable[[], Awaitable[None]]) -> None:
        self._resync_cbs.append(cb)

    def on_reconciled(self, cb: Callable[[int], Any]) -> None:
        """Called with the generation each time one becomes reconciled (I23 stop re-verify)."""
        self._reconciled_cbs.append(cb)

    def set_write_block(self, key: str, reason: str | None) -> None:
        """Boot-level write blocks (e.g. client id differs from the epoch stamp)."""
        if reason:
            self._blocks[key] = reason
        else:
            self._blocks.pop(key, None)

    # ------------------------------------------------------------ state

    def connected(self) -> bool:
        try:
            return bool(self.ib.isConnected())
        except Exception:  # noqa: BLE001 - a broken client is "not connected"
            return False

    @property
    def ready(self) -> bool:
        return (not self._closed and self.connected() and not self.upstream_lost and self.account is not None
                and self.reconciled_generation == self.connection_generation)

    @property
    def write_reason(self) -> str | None:
        if self._gate_reason:
            return self._gate_reason
        if self._blocks:
            return "; ".join(self._blocks[k] for k in sorted(self._blocks))
        marker = self.marker()
        if not marker.ok:
            return marker.reason or marker.kind
        if not self.ready:
            return f"not ready: {self.status_reason or 'unreconciled'}"
        return None

    @property
    def writable(self) -> bool:
        """Opening / risk-increasing writes allowed."""
        return self.write_reason is None

    @property
    def exit_write_reason(self) -> str | None:
        """Why a risk-reducing write would be refused (None = exits/stops can go)."""
        if self._gate_reason:
            return self._gate_reason
        if self._blocks:
            return "; ".join(self._blocks[k] for k in sorted(self._blocks))
        marker = self.marker()
        if not marker.ok and not (marker.kind in _REDUCING_OK
                                  and self.marker_latched_generation == self.connection_generation):
            return marker.reason or marker.kind
        if not self.ready:
            return f"not ready: {self.status_reason or 'unreconciled'}"
        return None

    @property
    def exits_writable(self) -> bool:
        return self.exit_write_reason is None

    @property
    def account_fingerprint(self) -> str | None:
        return fingerprint(self.account) if self.account else None

    def health(self) -> dict[str, Any]:
        marker = self.marker()
        state = ("closed" if self._closed else "ready" if self.ready else
                 "upstream_lost" if self.upstream_lost else "syncing" if self.connected() else "down")
        return {
            "state": state, "ready": self.ready, "reason": self.status_reason,
            "writable": self.writable, "write_reason": self.write_reason,
            "exits_writable": self.exits_writable, "exit_write_reason": self.exit_write_reason,
            "generation": self.connection_generation, "reconciled_generation": self.reconciled_generation,
            "is_paper": self.is_paper_account, "account_fingerprint": self.account_fingerprint,
            "last_error_code": self.last_error_code, "pacing_violations": self.pacing_violations,
            "marker": marker.kind, "marker_reason": marker.reason,
            "marker_latched": self.marker_latched_generation == self.connection_generation,
        }

    def _bump(self, reason: str) -> None:
        """Synchronous: every later read sees the new, unreconciled generation."""
        self.connection_generation += 1
        self.status_reason = reason
        if self._wake is not None:
            self._wake.set()
        for cb in list(self.on_bump):
            try:
                cb()
            except Exception:  # noqa: BLE001 - a hook never breaks the event handler
                logger.exception("IBKR generation hook failed")

    # ------------------------------------------------------------ guards

    def require_read(self, op: str) -> int:
        if not self.ready:
            raise BrokerError("network", f"IBKR not ready for {op}: {self.status_reason or 'unreconciled'}",
                              path=f"ibkr:{op}")
        return self.connection_generation

    def block_entries(self, key: str, reason: str, title: str, body: str) -> None:
        """Pause new trades only (exits, stops and own cancels still go) and alert once."""
        self.entry_blocks[key] = reason
        self._say("critical", title, body, key)

    @property
    def account_proof(self) -> Any:
        return self.permit

    def account_proven(self, permit: Any, seen: Any = ()) -> None:
        """A refresh proved every permissive input and issued this permit. ``seen``: own
        order refs that refresh's open-order read showed (their cost is in the permit's
        open-order reserve); every other order sent and not yet seen stays charged."""
        if permit.generation != self.connection_generation:
            return
        for key in seen:
            self.sent_unseen.pop(key, None)
        self.permit = permit
        self.permit_spent = sum((c for c, _ in self.sent_unseen.values()), Decimal(0))
        self.permit_excess_spent = sum((m for _, m in self.sent_unseen.values()), Decimal(0))
        self.unblock_entries("account_proof")
        self._marker_alerted.discard("account_evidence")

    def account_unproven(self, reason: str, *, quiet: bool = False) -> None:
        """Void the permit; the entry-only block latches until a fully verified refresh.
        quiet: another block already alerted for the same cause (clock skew)."""
        self.permit = None
        if quiet:
            self.entry_blocks["account_proof"] = reason
            return
        self.block_entries("account_proof", reason, "IBKR account not proven",
                           f"{reason}. New trades paused; exits and stops still attempted.")

    def account_proof_reason(self) -> str | None:
        """Why entries lack a valid permit (None: the permit is valid now)."""
        p = self.permit
        if p is None or p.generation != self.connection_generation:
            return "account not proven on this connection"
        try:
            current = self.incarnation()
        except Exception as e:  # noqa: BLE001 - fail closed
            return f"account readiness check failed ({type(e).__name__})"
        if current != p.incarnation:
            return "account readiness changed since the last verified refresh"
        for check in self.entry_evidence:
            try:
                why = check()
            except Exception as e:  # noqa: BLE001 - fail closed
                why = f"account evidence check failed ({type(e).__name__})"
            if why:
                self._say("critical", "IBKR account updates not proven",
                          f"{why}. New trades paused until the account stream proves the account "
                          "again; exits and stops still attempted.", "account_evidence")
                return why
        if not p.issued <= self._mono() <= p.expires:
            return f"account proof older than {ACCOUNT_PROOF_TTL_S:.0f} s"
        return None

    def spend(self, op: str, cost: Decimal | None, margin: Decimal | None = Decimal(0), key: str = "") -> None:
        """At send time, with nothing awaited before the send: the permit must still be
        valid and cover this order's all-in cost and margin use; then it is charged (and
        kept charged under ``key`` until IBKR shows the order)."""
        if (why := self.account_proof_reason()) is not None:
            raise BrokerError("guard", f"IBKR new trades paused: {why}", path=f"ibkr:{op}")
        if (cost is None or margin is None or not cost.is_finite() or not margin.is_finite()
                or cost < 0 or margin < 0):
            raise BrokerError("guard", "IBKR opening order has no bounded all-in cost; not sent", path=f"ibkr:{op}")
        left = self.permit.funds - self.permit_spent
        if cost > left:
            raise BrokerError("guard", "IBKR opening order: the account refresh permits less than its "
                              "all-in cost; not sent", path=f"ibkr:{op}")
        if margin > self.permit.excess - self.permit_excess_spent:
            raise BrokerError("guard", "IBKR opening order would take margin excess below the entry buffer; "
                              "not sent", path=f"ibkr:{op}")
        self.permit_spent += cost
        self.permit_excess_spent += margin
        if key:
            prior = self.sent_unseen.get(key, (Decimal(0), Decimal(0)))
            self.sent_unseen[key] = (prior[0] + cost, prior[1] + margin)

    def unspend(self, key: str, cost: Decimal, margin: Decimal) -> None:
        """Undo a spend whose order was not sent (its write-ahead record failed)."""
        self.permit_spent -= cost
        self.permit_excess_spent -= margin
        prior = self.sent_unseen.get(key)
        if prior is not None:
            left = (prior[0] - cost, prior[1] - margin)
            if left[0] <= 0 and left[1] <= 0:
                self.sent_unseen.pop(key, None)
            else:
                self.sent_unseen[key] = left

    def seen_at_broker(self, key: str) -> None:
        """IBKR shows the order terminal with its exposure in the execution/cancel holds."""
        self.sent_unseen.pop(key, None)

    def unblock_entries(self, key: str) -> None:
        if self.entry_blocks.pop(key, None) is not None:
            logger.warning("IBKR new trades resumed: %s cleared", key)
        self._marker_alerted.discard(key)

    def marker(self) -> MarkerState:
        """Current gateway health marker state; latches the generation it was valid on."""
        try:
            st = self._marker(self.settings.gateway_mode_file)
        except Exception as e:  # noqa: BLE001 - fail closed
            st = MarkerState("invalid", f"gateway health marker check failed ({type(e).__name__})")
        if st.ok and self.ready:
            self.marker_latched_generation = self.connection_generation
            self._marker_alerted.difference_update({"degraded", "unverified"})
        return st

    def _say(self, level: str, title: str, body: str, key: str) -> None:
        from stock_agent.probe_policy import HOLD_PAGE_KEYS
        # risk on B6 (4): an all-writes-hold page is never suppressed here by key (the alert
        # service dedupes it only after an exactly-True delivery of the same page); each
        # call is one hold transition, so the repeats stay bounded
        if key not in HOLD_PAGE_KEYS:
            if key in self._marker_alerted:
                return
            self._marker_alerted.add(key)
        from stock_agent.logging_setup import redact_text      # security S-E2: scrub before log + alert

        acct = (self.settings.account,) if getattr(self.settings, "account", None) else ()
        title = redact_text(str(title), secrets=acct, include_config_secrets=True)
        body = redact_text(str(body), secrets=acct, include_config_secrets=True)
        logger.critical("%s: %s", title, body)
        if self.alert is not None:
            try:
                self.alert(level, title, body, f"ibkr:{key}")
            except Exception:  # noqa: BLE001 - reporting never blocks trading
                logger.exception("IBKR alert hook failed")

    def write_mode_reason(self, *, risk_reducing: bool, skip: Callable[[bool], str | None] | None = None) -> str | None:
        """Risk (3), the final socket gate's mode part, side-effect free: the gate and
        session blocks, the health/settings marker (a risk-reducing write may use one that
        was valid on this generation, as require_write) and readiness. Entry blocks and the
        account permit are NOT re-read here: the durable save itself spends the permit."""
        for veto in list(self.write_vetoes):
            if veto is skip:             # Risk on c30a336 (R4): the re-arm confirmation's one exemption
                continue
            if why := veto(False):
                gate = f"{self.write_reason}; " if (self._gate_reason or self._blocks) else ""
                return f"IBKR read-only: {gate}{why}"
        if self._gate_reason or self._blocks:
            return f"IBKR read-only: {self.write_reason}"
        m = self.marker()
        if not m.ok and not (risk_reducing and m.kind in _REDUCING_OK
                             and self.marker_latched_generation == self.connection_generation):
            return f"IBKR read-only: {m.reason}"
        if not self.ready:
            return f"IBKR not ready: {self.status_reason or 'unreconciled'}"
        return None

    def require_write(self, op: str, *, risk_reducing: bool = False) -> int:
        """Lead ruling (marker split): opening writes need every marker fresh and good.
        A risk-reducing write (close/reduce a bot-owned position, a protective stop no larger
        than held, cancelling our own order) is still allowed when the markers have gone
        stale or missing, provided they were valid on this same connection generation; a
        fresh explicit read_only/unverified, or an invalid marker, blocks everything."""
        for veto in list(self.write_vetoes):
            if why := veto(True):
                gate = f"{self.write_reason}; " if (self._gate_reason or self._blocks) else ""
                raise BrokerError("guard", f"IBKR read-only: {gate}{why}", path=f"ibkr:{op}")
        if self._gate_reason or self._blocks:
            raise BrokerError("guard", f"IBKR read-only: {self.write_reason}", path=f"ibkr:{op}")
        m = self.marker()
        if not m.ok:
            latched = self.marker_latched_generation == self.connection_generation
            if not (risk_reducing and m.kind in _REDUCING_OK and latched and self.ready):
                if risk_reducing:
                    self._say("critical", "IBKR exits cannot submit",
                              f"A protective/closing order was refused: {m.reason}. Positions are "
                              "not being managed by the bot until this clears.", "exits_blocked")
                raise BrokerError("guard", f"IBKR read-only: {m.reason}", path=f"ibkr:{op}")
            if m.kind == "unverified":
                self._say("critical", "IBKR gateway settings no longer verified",
                          "Gateway settings no longer verified: new trades blocked, exits still attempted.",
                          "unverified")
            else:
                self._say("critical", "IBKR gateway health check is not reporting",
                          f"{m.reason}. New trades blocked; exits and stops still attempted.", "degraded")
        else:
            self._marker_alerted.discard("exits_blocked")
        if not risk_reducing and self.entry_blocks:
            raise BrokerError("guard", "IBKR new trades paused: " + "; ".join(sorted(self.entry_blocks.values())),
                              path=f"ibkr:{op}")
        if not risk_reducing and (why := self.account_proof_reason()) is not None:
            raise BrokerError("guard", f"IBKR new trades paused: {why}", path=f"ibkr:{op}")
        if not self.ready:
            raise BrokerError("network", f"IBKR not ready for {op}: {self.status_reason or 'unreconciled'}",
                              path=f"ibkr:{op}")
        return self.connection_generation

    THROTTLE_MAX_WAIT_S = 5.0     # tester on B2: a pacing wait is bounded on the wall clock too

    def _clock_fault(self, why: str) -> BrokerError:
        cb = self.on_clock_fault
        if cb is not None:
            try:
                cb(why)
            except Exception:  # noqa: BLE001 - the refusal below still stands
                logger.exception("IBKR clock-fault latch failed")
        return BrokerError("guard", f"IBKR pacing: {why}; not sent", path="ibkr:throttle")

    async def throttle(self) -> None:
        """Token bucket under IBKR's 50 messages/second. Tester on B2: never entered under the
        sink flock (all callers are reads that run before the write's final check); the wait
        is bounded on the wall clock (THROTTLE_MAX_WAIT_S) and on the monotonic clock: a
        non-finite or backwards reading, or one that does not advance across a wait, refuses
        the request and latches every write (``on_clock_fault``), never an indefinite hang."""
        rate = self.settings.pacing_per_s
        wall0 = datetime.now(timezone.utc)
        last: float | None = None
        while True:
            now = self._mono()
            if not (isinstance(now, (int, float)) and math.isfinite(now)) or now < self._token_t:
                raise self._clock_fault("the monotonic clock is not finite or went backwards")
            if last is not None and now <= last:
                raise self._clock_fault("the monotonic clock did not advance across a pacing wait")
            waited = (datetime.now(timezone.utc) - wall0).total_seconds()
            if waited < 0 or waited > self.THROTTLE_MAX_WAIT_S:
                raise self._clock_fault(f"a pacing wait left its wall-clock bound ({waited:.1f} s)")
            self._tokens = min(rate, self._tokens + (now - self._token_t) * rate)
            self._token_t = now
            if self._tokens >= 1:
                self._tokens -= 1
                return
            last = now
            await self._sleep((1 - self._tokens) / rate)

    # ------------------------------------------------------------ events

    def _on_error(self, req_id: int, code: int, msg: str, contract: Any = None) -> None:
        try:
            code = int(code)
        except (TypeError, ValueError):
            return
        self.last_error_code = code
        if code in CONNECTIVITY_LOST:
            self.upstream_lost = True
            self._bump(f"gateway lost IBKR servers ({code})")
        elif code in CONNECTIVITY_RESTORED:
            self.upstream_lost = False
            self._bump(f"gateway reconnected to IBKR ({code}); resyncing")
        elif code == 1300:
            self._bump("gateway API port was changed (1300); endpoint needs review")
            self._safe_disconnect()
        elif code == 10197:
            self._bump("competing IBKR session (10197)")
        elif code == 100:
            self.pacing_violations += 1
            logger.warning("IBKR pacing violation (100), count %d", self.pacing_violations)

    def _on_disconnected(self) -> None:
        why, self._disconnect_reason = self._disconnect_reason, None
        if not self._closed:
            self._bump(why or "API socket closed (gateway restart or outage)")

    def close_socket(self, reason: str) -> None:
        """A deliberate close of the current socket whose operator-visible reason is
        ``reason`` (a forced close must not mask why it closed; lead 30 Dec)."""
        self._disconnect_reason = str(reason)
        self._safe_disconnect()

    def _safe_disconnect(self) -> None:
        try:
            self.ib.disconnect()
        except Exception as e:  # noqa: BLE001
            logger.warning("IBKR disconnect failed: %s", e)

    # ------------------------------------------------------------ connect / resync

    async def connect(self) -> bool:
        """One bounded attempt now, and make sure the supervisor runs. Never raises."""
        if self._closed:
            return False
        self._ensure_supervisor()
        asked = self._resync_runs
        if not self.connected():
            await self._attempt()
        if self.connected() and self.reconciled_generation != self.connection_generation:
            await self._resync(since=asked)   # joins a run already going (the supervisor's), else runs
        return self.ready

    @property
    def started(self) -> bool:
        """True once connect() ran on the current event loop (or aclose() was called)."""
        if self._closed:
            return True
        sup = self._supervisor
        if sup is None or sup.done():
            return False
        try:
            return sup.get_loop() is asyncio.get_running_loop()
        except RuntimeError:
            return False

    def _ensure_supervisor(self) -> None:
        if not self.started:
            self._wake = asyncio.Event()
            self._supervisor = asyncio.get_running_loop().create_task(self._supervise(), name="ibkr-supervisor")

    async def _attempt(self) -> None:
        async with self._lock:
            if self._closed or self.connected():
                return
            self._disconnect_reason = None
            problem = self.settings.problem()
            if problem:
                self.status_reason = problem
                self._gate_reason = problem
                return
            s = self.settings
            self.connect_failure = None
            for cb in self.on_connecting:
                cb()
            # A read_only marker (Gateway phase A, Read-Only API on): connect as ib_async's
            # documented read-only client, so connectAsync sends no reqOpenOrders and no
            # reqCompletedOrders (ib_async ib.py connectAsync "if not readonly"). IBKR rejects
            # reqOpenOrders in that mode and never answered reqCompletedOrders live (3 Dec).
            # reqAllOpenOrders IS answered in read-only mode (real Gateway 29 Dec: n=0 in < 5 ms,
            # twice): its earlier "unanswered" was two concurrent resyncs replacing ib_async's one
            # "openOrders" future (see _resync), not the mode. Writes stay refused by the marker
            # itself ("stop" is in no write set).
            # https://www.interactivebrokers.com/docs/tws-api/doc/order-management/open-orders
            ro = self.marker().kind == "stop"
            try:
                await asyncio.wait_for(
                    self.ib.connectAsync(s.host, s.port, clientId=s.client_id, timeout=s.connect_timeout,
                                         readonly=ro, account=s.account),
                    timeout=s.connect_timeout + 5,
                )
            except Exception as e:  # noqa: BLE001 - 502/326/timeouts: retry later, never crash
                self._failures += 1
                self.connect_failure = transport_kind(e)
                self.status_reason = f"connect failed ({exc_name(e)})"[:300]
                self._safe_disconnect()
                return
            if not self.connected():
                self._failures += 1
                self.connect_failure = "other"         # unverified: not transport-only
                self.status_reason = "connect returned without a live socket"
                return
            self.connect_failure = None
            self._failures = 0
            self.upstream_lost = False
            self.transport_seq += 1
            self._bump("connected; validating account")
            self._validate_account()
        if self.account is not None:
            await self._resync()

    def connected_endpoint(self) -> tuple[str, int] | None:
        """The socket's actual (host, port) as the SDK recorded it on connect, or None."""
        try:
            client = getattr(self.ib, "client", None)
            host, port = getattr(client, "host", None), getattr(client, "port", None)
        except Exception:  # noqa: BLE001 - unknown = None
            return None
        return (host, port) if isinstance(host, str) and type(port) is int else None

    def endpoint_reason(self) -> str | None:
        """Risk addendum item 2 (endpoint fallback): writes need the connection to be on
        exactly the pinned host and port; unknown = refused."""
        if self.connected_endpoint() != (self.settings.host, self.settings.port):
            return "the connected endpoint is unknown or not the pinned host and port (no fallback)"
        return None

    def _validate_account(self) -> None:
        try:
            accounts = [a for a in (self.ib.managedAccounts() or []) if a]
        except Exception as e:  # noqa: BLE001
            accounts = []
            logger.warning("managedAccounts failed: %s", e)
        pin = self.settings.account
        prev = self.account
        if pin and pin in accounts:
            self.account = pin
        elif len(accounts) == 1:
            self.account = accounts[0]
        else:
            self.account = None
        if prev is not None and self.account is not None and prev != self.account:
            logger.error("IBKR account changed between connections")
        if self.account is None:
            self.status_reason = ("gateway reported no account" if not accounts
                                  else "several managed accounts and no matching IBKR_ACCOUNT pin")
            self.is_paper_account = None
            self._gate_reason = self.status_reason
            return
        self.is_paper_account = self.account.startswith("DU")
        if not pin:
            self._gate_reason = "IBKR_ACCOUNT is not pinned"
        elif pin != self.account:
            self._gate_reason = "IBKR_ACCOUNT does not match the gateway's account"
        elif not self.is_paper_account and self.settings.allow_live is False:
            self._gate_reason = "live account and IBKR_ALLOW_LIVE is not true"
        else:
            self._gate_reason = (cross_mode_reason(self.settings, self.account, self.is_paper_account)
                                 or self.endpoint_reason())

    async def _resync(self, *, since: int | None = None) -> None:
        """Single-flight per session. ``since``: the finished-run count when the caller first
        asked (default: now). A run on the current generation that finished after that (it
        was in flight, or ran on the caller's behalf) is the caller's outcome: no second
        run. An already reconciled generation is a no-op. Never concurrent with another."""
        asked = self._resync_runs if since is None else since
        async with self._resync_lock:
            if self._resync_gen == self.connection_generation and self._resync_runs != asked:
                return
            if self.reconciled_generation == self.connection_generation:
                return
            gen = self.connection_generation          # the generation this run is for
            try:
                await self._resync_once()
            finally:
                self._resync_gen = gen
                self._resync_runs += 1

    async def _resync_once(self) -> None:
        gen = self.connection_generation
        if not self.connected() or self.upstream_lost or self.account is None:
            return
        try:
            for cb in list(self._resync_cbs):
                await asyncio.wait_for(cb(), timeout=self.settings.request_timeout * 2)
        except Exception as e:  # noqa: BLE001
            self.status_reason = f"resync failed ({exc_name(e)})"[:300]
            return
        if gen == self.connection_generation and self.connected() and not self.upstream_lost:
            self.reconciled_generation = gen
            self.status_reason = None
            self.marker()  # latch the markers for this generation if they are valid now
            for cb in list(self._reconciled_cbs):
                try:
                    res = cb(gen)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception as e:  # noqa: BLE001
                    logger.warning("on_reconciled callback failed: %s", e)

    def backoff(self) -> float:
        base = min(self.settings.max_backoff, 2.0 ** max(self._failures - 1, 0))
        return base * (0.5 + 0.5 * self._rng())

    async def _supervise(self) -> None:
        while not self._closed:
            try:
                for cb in list(self.on_tick):
                    try:
                        cb()
                    except Exception:  # noqa: BLE001
                        logger.warning("IBKR supervisor tick hook failed")
                if not self.connected():
                    if self._failures:
                        await self._sleep(self.backoff())
                    await self._attempt()
                    continue
                if not self.upstream_lost and self.account is not None and \
                        self.reconciled_generation != self.connection_generation:
                    await self._resync()
                    if self.reconciled_generation != self.connection_generation:
                        self._failures += 1
                        await self._sleep(self.backoff())
                    continue
                for cb in list(self.on_idle):          # evidence only (the gate status heartbeat): never raises here
                    try:
                        cb()
                    except Exception:  # noqa: BLE001
                        logger.warning("IBKR supervisor idle hook failed")
                assert self._wake is not None
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=5.0)
                except TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - the supervisor never dies
                logger.exception("IBKR supervisor error: %s", e)
                await self._sleep(1.0)

    async def aclose(self) -> None:
        """Stop retrying and disconnect. Never cancels orders: resting orders stay at IBKR."""
        self._closed = True
        self.status_reason = "closed"
        if self._supervisor is not None:
            self._supervisor.cancel()
            try:
                await self._supervisor
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if self.connected():
            self._safe_disconnect()


__all__ = ["HEALTH_CLIENT_ID", "IbkrSession", "IbkrSettings", "fingerprint"]
