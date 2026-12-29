"""First-night read-only broker and durable-store observations.

The package owns host/lifecycle and human receipts. A point-in-time broker read
is not an attestation of what a writer or Gateway did during an interval.
No orders, login, retries, store initialization, latches or pages here.
"""

from __future__ import annotations

import argparse
import asyncio
from copy import copy
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from stock_agent.ibkr import bracket, entry_fence, mode_pin, pdt_gate, pdt_waiver
from stock_agent.ibkr.first_contact import ReadOnlyIb, Report, Settings, _Runner
from stock_agent.ibkr.session import fingerprint


ROOT = Path(__file__).resolve().parents[2]
EPOCH = ROOT / "data-ibkr-stage2-2027-01-04"
CFG = Path("/etc/ibkr-stage2")
UTC = timezone.utc
FLAT_AFTER_FILL = "first-entry-flat"
TIER1 = frozenset({"gateway", "paused", "pre-release", "first-bracket", FLAT_AFTER_FILL, "no-trade", "night-drained"})
TIER2 = frozenset({"warm-baseline", "warm-return", "night-current", "night-stock-paused",
                   "night-release-ready", "night-release-now"})
LATER = frozenset({"attached-baseline", "attached-return"})
NEED_CASH = frozenset({"pre-release", "night-release-ready", "night-release-now"})
INFO_CODES = frozenset({2104, 2106, 2107, 2108, 2158})
API_CLIENT_ID = 92
STOCK_CLIENT_ID = 17
SELF_CGROUP = Path("/proc/self/cgroup")
GATE_STATUS_ROW = "stage2_gate_status"
GATE_EVENTS_ROW = "stage2_gate_events"
GATE_MAX_AGE_S = 30


class Hold(RuntimeError):
    """Public messages are fixed review reasons, never SDK text or private values."""


@dataclass(frozen=True)
class Scope:
    epoch: Path
    head: str
    caps: str
    account: str
    bot_client: int
    # Security checklist 29 Dec item 10: the pinned live regime. The default "" is no live
    # regime, so a Scope built without it (the Paper observer) never passes a live check.
    regime: str = ""
    # Lead PDT P5 (29 Dec 2026): the owner waiver parsed by the bot's own parser (None = none).
    pdt_waiver: Any = None


@dataclass(frozen=True)
class Position:
    con: int
    quantity: Decimal


@dataclass(frozen=True)
class Order:
    client: int
    id: int
    perm: int
    con: int
    ref: str
    action: str
    kind: str
    parent: int
    group: str
    oca_type: int
    tif: str
    qty: Decimal
    filled: Decimal
    remaining: Decimal
    status: str
    limit: Decimal
    stop: Decimal
    parent_perm: int = 0
    why_held: str | None = ""
    hold_carried: bool = True
    status_identity: tuple[int, int] | None = None
    model: str = ""


@dataclass(frozen=True)
class Execution:
    id: str
    perm: int
    con: int
    side: str
    quantity: Decimal
    model: str = ""
    client: int | None = None
    order_id: int | None = None
    ref: str = ""
    at: datetime | None = None


@dataclass(frozen=True)
class Book:
    at: datetime
    settled_cash: Decimal | None
    positions: tuple[Position, ...]
    open_orders: tuple[Order, ...]
    completed: tuple[Order, ...]
    executions: tuple[Execution, ...]


def _require(ok: object, reason: str) -> None:
    if not ok:
        raise Hold(reason)


def _private(path: Path, limit: int = 32768) -> bytes:
    _require(path.resolve(strict=True) == path, "unsafe pinned-input path")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        _require(stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid()
                 and stat.S_IMODE(st.st_mode) == 0o600 and st.st_nlink == 1, "unsafe pinned-input file")
        raw = f.read(limit + 1)
        end = path.lstat()
        _require(len(raw) <= limit and
                 (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns) ==
                 (end.st_dev, end.st_ino, end.st_size, end.st_mtime_ns, end.st_ctime_ns),
                 "pinned input changed during observation")
        return raw


def _scope(config: Any) -> Scope:
    """Bind the effective config and checked-out code before broker or store use."""
    _require(EPOCH.parent == ROOT and EPOCH.resolve(strict=True) == EPOCH
             and Path(config.DATA_DIR).resolve(strict=True) == EPOCH,
             "effective Config.DATA_DIR is not the pinned Stage 2 epoch")
    st = EPOCH.stat()
    _require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid()
             and stat.S_IMODE(st.st_mode) == 0o700, "epoch directory ownership or mode not proved")
    _require(config.BROKER == "ibkr" and str(config.IBKR_HOST) == "127.0.0.1"
             and int(config.IBKR_PORT) == 4001 and int(config.IBKR_CLIENT_ID) == STOCK_CLIENT_ID
             and entry_fence.entry_stage(config.IBKR_ENTRY_STAGE) == 2
             and config.IBKR_EXPECTED_REGIME in mode_pin.LIVE_REGIMES and config.MARGIN_ENABLED is False
             and not config.OPTIONS_ENABLED and not config.OPTIONS_DESK_ENABLED
             and str(config.OPTIONS_MODE).lower() == "off" and config.MODE == "LIVE"
             and config.IBKR_ALLOW_LIVE and not config.IBKR_READ_ONLY,
             "effective broker, stage, regime, margin or options scope does not match")
    _require(re.fullmatch(r"U[0-9]{6,10}", config.IBKR_ACCOUNT or ""), "pinned live account missing")
    names = ("STAGE2_HEAD", "STAGE2_CAPS_SHA256", "BASE_NFT_SHA256",
             "STOCK_OBSERVER_SHA256", "RELEASE_ADAPTER_SHA256")
    lines = _private(CFG / "release-pins").decode("ascii").splitlines()
    _require(len(lines) == len(names), "release pins incomplete")
    pins = {}
    for i, (name, line) in enumerate(zip(names, lines, strict=True)):
        match = re.fullmatch(rf"{name}=([0-9a-f]{{{40 if i == 0 else 64}}})", line)
        _require(match and int(match[1], 16) != 0, "release pin invalid")
        pins[name] = match[1]
    cap_raw = _private(CFG / "caps.env")
    caps = hashlib.sha256(cap_raw).hexdigest()
    _require(caps == pins["STAGE2_CAPS_SHA256"], "caps digest mismatch")
    seen = set()
    for line in cap_raw.decode("ascii").splitlines():
        match = re.fullmatch(r"([A-Z][A-Z0-9_]*)=([A-Za-z0-9][A-Za-z0-9_.-]*)", line)
        _require(match and match[1] not in seen and os.environ.get(match[1]) == match[2],
                 "caps overlay not proved effective")
        seen.add(match[1])
    _require(seen, "empty caps overlay")
    # Security checklist 29 Dec item 9: the regime, margin and options switches are hash-pinned
    # in caps.env (STAGE2_CAPS_SHA256), not only read from the effective config.
    _require(seen >= {"IBKR_EXPECTED_REGIME", "MARGIN_ENABLED", "OPTIONS_ENABLED", "OPTIONS_DESK_ENABLED",
                      "OPTIONS_MODE"}, "caps overlay does not pin the regime, margin and options switches")
    # Lead PDT P5 (29 Dec 2026): the three owner waiver keys are hash-pinned in caps.env, are the
    # effective config, and the bot's one parser accepts them (the evidence hash is format-checked
    # only; the observer never reads the evidence file).
    _require(seen >= set(pdt_waiver.KEYS)
             and all(str(getattr(config, k, "") or "") == os.environ.get(k) for k in pdt_waiver.KEYS),
             "caps overlay does not pin the PDT waiver keys")
    waiver, _why = pdt_waiver.check({k: os.environ.get(k) for k in pdt_waiver.KEYS}, datetime.now(UTC))
    _require(waiver is not None, "PDT waiver keys are not accepted by the bot's parser")
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}

    def git(*args: str) -> bytes:
        return subprocess.run(["/usr/bin/git", "-C", str(ROOT), *args], env=env,
                              capture_output=True, check=True, timeout=4).stdout

    head = git("rev-parse", "--verify", "HEAD").decode("ascii").strip()
    _require(head == pins["STAGE2_HEAD"], "checkout SHA mismatch")
    git("diff", "--quiet", "--no-ext-diff", "--no-textconv", "HEAD", "--")
    git("diff", "--cached", "--quiet", "--no-ext-diff", "--no-textconv", "HEAD", "--")
    return Scope(EPOCH, head, caps, config.IBKR_ACCOUNT, int(config.IBKR_CLIENT_ID),
                 regime=str(config.IBKR_EXPECTED_REGIME), pdt_waiver=waiver)


def _decimal(value: Any) -> Decimal:
    x = Decimal(str(value))
    _require(x.is_finite(), "non-finite broker field")
    return x


def _int(value: Any, *, allow_zero: bool = False) -> int:
    _require(type(value) is int and value >= (0 if allow_zero else 1), "invalid broker identifier")
    return value


def _account_rows(summary: Any, stream: Any, account: str, *, need_cash: bool,
                  regime: str = "") -> None:
    """Rows of the account summary (read only when need_cash) and the pinned stream. The
    cash is never taken from the summary: the real Gateway's summary has no SettledCash row
    (Security blocker 1); _multi_cash proves it. Summary $LEDGER- rows labelled "All" are
    the Gateway's group rows, which the client's account proof also never credits and
    never refuses (account_proof.py:131, RequestRows: a summary row whose account is not
    the pinned one is discarded; proof_gaps, account_proof.py:533). A summary row for any
    other account refuses; every stream row must be the pinned account."""
    _require(isinstance(summary, (list, tuple)) and isinstance(stream, (list, tuple)),
             "account rows were not positively delivered")
    _require(all(row.account == account for row in stream)
             and all(row.account == account or (row.account == "All" and str(row.tag).startswith("$LEDGER-"))
                     for row in summary), "foreign account row")
    _require(not need_cash or any(row.account == account for row in summary),
             "pinned account summary absent")
    from stock_agent.ibkr.client import _norm_regime

    regimes = {_norm_regime(str(row.value)) for row in stream if row.tag == "TradingType-S"}
    _require(regime in mode_pin.LIVE_REGIMES and regimes == {regime}, "pinned regime not confirmed by broker")
    _require({str(r.value).lower() for r in stream if r.tag == "AccountReady"} == {"true"},
             "broker did not confirm the pinned account is ready")


async def _multi_cash(ib_raw: Any, run: Any, account: str, at: datetime, held: list) -> Decimal:
    """Security blocker 1: the pre-release cash, proven as the bot proves it
    (client._spend_multi + spend_proof): one request-scoped
    reqAccountUpdatesMulti(pinned account, model "", ledgerAndNLV=False) on this
    connection, captured on its own reqId (installed before the send) up to its own End,
    callback family bound, always cancelled, bounded by the observer's step timeout. Then
    settled_usd.spend_proof as of ``at`` (the proven broker clock). Cash =
    min(wallet, settled) only when PROVEN; REFUSED or NEGATIVE refuse (read-only: no latch).
    ``held`` receives the request id while it is live (its 2100 warning is informational,
    as on the client).
    https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates"""
    from stock_agent.ibkr import settled_usd as su
    from stock_agent.ibkr.account_proof import RequestRows

    wrapper, client = ib_raw.wrapper, ib_raw.client
    names = ("accountSummary", "accountSummaryEnd", "accountUpdateMulti", "accountUpdateMultiEnd")
    saved = {n: wrapper.__dict__[n] for n in names if n in vars(wrapper)}
    rows = RequestRows(lambda: account)
    rows.install(wrapper)
    req_id = client.getReqId()
    cap = rows.open(req_id, 0, "multi")
    held.append(req_id)
    try:
        async def ask() -> None:
            client.reqAccountUpdatesMulti(req_id, account, "", False)
            await cap.done
        try:
            await run.call("reqAccountUpdatesMulti", ask)
        except Hold:
            raise
        except Exception:  # noqa: BLE001 - no End within the bound = no cash proof
            raise Hold("request-scoped account read did not end") from None
    finally:
        rows.close(cap)
        try:
            client.cancelAccountUpdatesMulti(req_id)
        finally:
            for n in names:
                if n in saved:
                    setattr(wrapper, n, saved[n])
                else:
                    vars(wrapper).pop(n, None)
    _require(cap.ended and not cap.foreign and not cap.conflict,
             "request-scoped account read incomplete, foreign or conflicting")
    proof = su.spend_proof(list(cap.rows.values()), account=account, at=at, source="multi")
    _require(proof.state != su.NEGATIVE, "proven negative USD cash")
    _require(proof.state == su.PROVEN and proof.wallet is not None and proof.settled is not None,
             "settled USD cash not proven")
    return min(proof.wallet, proof.settled)


def _contract(contract: Any) -> int:
    # Some IBKR payloads omit primaryExchange (including completedOrder). Exact
    # conId ownership is subsequently proved against the durable approved intent.
    _require(contract.secType == "STK" and contract.currency == "USD"
             and (not contract.primaryExchange or contract.primaryExchange in entry_fence.US_PRIMARY_EXCHANGES),
             "non-approved broker instrument")
    return _int(contract.conId)


def _positions(rows: Any, scope: Scope) -> tuple[Position, ...]:
    _require(isinstance(rows, (list, tuple)), "positions request incomplete")
    out = {}
    for r in rows:
        _require(r.account == scope.account, "foreign position")
        con, qty = _contract(r.contract), _decimal(r.position)
        _require(con not in out and qty >= 0 and qty == qty.to_integral_value(), "ambiguous or short position")
        out[con] = qty
    return tuple(Position(con, qty) for con, qty in sorted(out.items()) if qty)


def _orders(rows: Any, scope: Scope, *, current: bool) -> tuple[Order, ...]:
    from ib_async.util import UNSET_DOUBLE

    _require(isinstance(rows, (list, tuple)), "order request incomplete")
    unset = _decimal(UNSET_DOUBLE)
    out = {}
    for r in rows:
        o, s = r.order, r.orderStatus
        _require(o.account == scope.account, "foreign order")
        oid, perm = _int(o.orderId, allow_zero=not current), _int(o.permId)
        qty = _decimal(o.totalQuantity)
        raw_fills = (getattr(s, "filled", None),)
        if not current:
            raw_fills += (getattr(o, "filledQuantity", None),)
        fills = [n for n in (_decimal(v) for v in raw_fills if v is not None) if n != unset]
        remaining_raw = getattr(s, "remaining", None) if current else 0
        _require(remaining_raw is not None, "broker did not echo explicit remaining quantity")
        remaining = _decimal(remaining_raw)
        _require(qty > 0 and fills and all(0 <= n <= qty for n in fills) and 0 <= remaining <= qty,
                 "order quantity or disposition unreadable")
        filled = max(fills)
        key = _int(o.clientId, allow_zero=True), perm
        _require(key not in out, "ambiguous order identity")
        out[key] = Order(key[0], oid, perm, _contract(r.contract), str(o.orderRef or ""), o.action, o.orderType,
                         _int(o.parentId, allow_zero=True), str(o.ocaGroup or ""),
                         _int(o.ocaType, allow_zero=True), o.tif, qty, filled, remaining,
                         s.status, _decimal(o.lmtPrice), _decimal(o.auxPrice),
                         _int(getattr(o, "parentPermId", 0), allow_zero=True),
                         getattr(s, "whyHeld", None) if current else None, current, None,
                         getattr(o, "modelCode", ""))
    return tuple(out[k] for k in sorted(out))


def _executions(rows: Any, scope: Scope) -> tuple[Execution, ...]:
    _require(isinstance(rows, (list, tuple)), "executions request incomplete")
    out = {}
    for r in rows:
        e = r.execution
        qty = _decimal(e.shares)
        _require(e.acctNumber == scope.account and e.side in {"BOT", "SLD"} and qty > 0
                 and isinstance(e.execId, str) and e.execId and not getattr(e, "pendingPriceRevision", False),
                 "ambiguous, pending revision or foreign execution")
        parts = e.execId.split(".")
        _require(len(parts) < 4 or parts[-1] == "01", "execution correction requires separate reconciliation")
        row = Execution(e.execId, _int(e.permId), _contract(r.contract), e.side, qty,
                        getattr(e, "modelCode", ""), getattr(e, "clientId", None), getattr(e, "orderId", None),
                        getattr(e, "orderRef", ""), getattr(e, "time", None))
        _require(e.execId not in out or out[e.execId] == row, "duplicate execution has conflicting fields")
        out[e.execId] = row
    return tuple(out[k] for k in sorted(out))


class _OrderCallbacks:
    """Passive SDK callback provenance, private to one read-only connection."""

    def __init__(self, wrapper):
        self.opens = None
        self.statuses = {}
        self.conflicts = set()
        self.completed_positions = {}
        self.seq = 0
        self.wrapper = wrapper
        self.originals = {}
        if wrapper is not None:
            for name in ("openOrder", "orderStatus", "completedOrder"):
                self.originals[name] = getattr(wrapper, name)
            wrapper.openOrder, wrapper.orderStatus, wrapper.completedOrder = self.open, self.status, self.completed

    def open(self, orderId, contract, order, orderState):
        if self.opens is not None and not order.whatIf:
            self.opens.append((orderId, copy(contract), copy(order), orderState.status))
        return self.originals["openOrder"](orderId, contract, order, orderState)

    def status(self, orderId, status, filled, remaining, avgFillPrice, permId, parentId, lastFillPrice,
               clientId, whyHeld, mktCapPrice=0.0):
        self.seq += 1
        key = clientId, orderId, permId
        proof = status, filled, remaining, parentId, whyHeld
        old = self.statuses.get(key)
        if old is not None and old[0][0] in bracket.TERMINAL and old[0] != proof:
            self.conflicts.add(permId)
        self.statuses[key] = proof, self.seq
        return self.originals["orderStatus"](orderId, status, filled, remaining, avgFillPrice, permId, parentId,
                                              lastFillPrice, clientId, whyHeld, mktCapPrice)

    def completed(self, contract, order, orderState):
        self.seq += 1
        self.completed_positions.setdefault(order.permId, self.seq)
        return self.originals["completedOrder"](contract, order, orderState)

    def close(self):
        for name, method in self.originals.items():
            setattr(self.wrapper, name, method)

    def snapshot(self, rows, scope):
        """Return None on missing/mismatched status; never drop an unmatched row."""
        statuses, keys, perms = [], set(), set()
        for oid, contract, order, open_status in rows:
            key = order.clientId, oid, order.permId
            _require(key not in keys and oid == order.orderId and order.account == scope.account
                     and order.permId not in perms and order.permId not in self.conflicts,
                     "all-client order identity or disposition is ambiguous")
            keys.add(key)
            perms.add(order.permId)
            observed = self.statuses.get(key)
            if observed is None:
                continue
            (status, filled, remaining, parent_id, why), _ = observed
            if status != open_status or parent_id != order.parentId:
                continue
            statuses.append(SimpleNamespace(order=order, contract=contract,
                                            orderStatus=SimpleNamespace(status=status, filled=filled,
                                                                        remaining=remaining, whyHeld=why)))
        if len(statuses) != len(keys):
            return None
        return _orders(statuses, scope, current=True)

    def add_terminal_evidence(self, orders):
        out = []
        for order in orders:
            hits = [(key, proof, seq) for key, (proof, seq) in self.statuses.items() if key[2] == order.perm]
            _require(len(hits) <= 1 and order.perm not in self.conflicts, "terminal callback identity is ambiguous")
            if hits:
                (client, oid, _), (status, filled, remaining, parent_id, reason), seq = hits[0]
                if status in bracket.TERMINAL:
                    _require(status == order.status and _decimal(filled) == order.filled
                             and _decimal(remaining) == 0 and order.id in (0, oid) and order.client in (0, client)
                             and (order.parent in (0, parent_id)) and (order.action != "BUY" or parent_id == 0),
                             "terminal orderStatus conflicts with completed order")
                    order = replace(order, why_held=reason, hold_carried=True, status_identity=(client, oid))
                elif seq > self.completed_positions.get(order.perm, self.seq):
                    raise Hold("working callback followed terminal order completion")
            out.append(order)
        return tuple(out)


async def collect(ib_raw: Any, scope: Scope, client_id: int, *, need_cash: bool = True,
                  identity_only: bool = False, now=None) -> Book:
    """One bounded, separate readonly API connection; no retries or cached orders."""
    _require(type(client_id) is int and client_id > 0 and client_id not in {scope.bot_client, 90, 91},
             "observer client id is not distinct")
    now = now or (lambda: datetime.now(UTC))
    ib = ReadOnlyIb(ib_raw)
    rep = Report()
    settings = Settings(account=scope.account, host="127.0.0.1", port=4001, client_id=client_id,
                        step_timeout=8, deadline_s=45)
    run = _Runner(ib, settings, rep, now, time.monotonic)

    multi_req: list[int] = []

    def on_error(_req: Any, code: int, *_: Any) -> None:
        if code == 2100 and _req in multi_req:
            return                       # informational on our own Multi request (client._spend_multi)
        rep.errors.append((code, ""))

    def clean() -> None:
        _require(ib.isConnected() and all(code in INFO_CODES for code, _ in rep.errors),
                 "broker read disconnected or returned an unapproved callback")

    async def read(name: str, *args: Any) -> Any:
        result = await run.call(name, getattr(ib, name), *args)
        clean()
        return result

    ev = ib.errorEvent
    ev += on_error
    callbacks = _OrderCallbacks(getattr(ib_raw, "wrapper", None)) if not identity_only else None
    try:
        from ib_async.ib import StartupFetch

        await run.call("connectAsync", ib.connectAsync, "127.0.0.1", 4001, clientId=client_id,
                       timeout=7, readonly=True, account=scope.account, raiseSyncErrors=True,
                       fetchFields=StartupFetch(0) if identity_only else StartupFetch.ACCOUNT_UPDATES)
        clean()
        _require(list(ib.managedAccounts()) == [scope.account], "managed account does not match pin")
        broker_clock = await read("reqCurrentTimeAsync")
        clock_mono = time.monotonic()
        _require(isinstance(broker_clock, datetime) and broker_clock.tzinfo
                 and abs((now() - broker_clock).total_seconds()) <= 10, "broker clock not proved current")
        if identity_only:
            return Book(broker_clock, None, (), (), (), ())
        _account_rows(await read("accountSummaryAsync") if need_cash else (), ib.accountValues(),
                      scope.account, need_cash=need_cash, regime=scope.regime)
        cash = None
        if need_cash:   # as of the proven broker clock, extrapolated by monotonic elapsed
            at = broker_clock + timedelta(seconds=max(0.0, time.monotonic() - clock_mono))
            cash = await _multi_cash(ib_raw, run, scope.account, at, multi_req)
            clean()
        positions = _positions(await read("reqPositionsAsync"), scope)
        executions = _executions(await read("reqExecutionsAsync"), scope)
        callbacks.opens = []
        try:
            sdk_open = await read("reqAllOpenOrdersAsync")
            raw_open = callbacks.opens
        finally:
            callbacks.opens = None
        _require(len(sdk_open) == len(raw_open), "all-client open-order callback capture is incomplete")
        done = _orders(await read("reqCompletedOrdersAsync", False), scope, current=False)
        # A second reqAllOpenOrders on this socket would reuse cached child fields in
        # ib_async. Compare fresh executions/positions around the single open-order read.
        _require(executions == _executions(await read("reqExecutionsAsync"), scope)
                 and positions == _positions(await read("reqPositionsAsync"), scope),
                 "broker book changed within observation")
        opened = callbacks.snapshot(raw_open, scope)
        _require(opened is not None, "open order status callback is unattributed or incomplete")
        done = callbacks.add_terminal_evidence(done)
        return Book(broker_clock, cash, positions, opened, done, executions)
    finally:
        ev -= on_error
        if callbacks:
            callbacks.close()
        ib.disconnect()


def _stop_refs(ref: str) -> tuple[str, str]:
    # The durable stop retains its existing suffix; never include the TP ref.
    return ref, bracket.leg_refs(ref)[-1]


def _filled_parent(parent: Order, group: bracket.BracketGroup, *, allow_not_carried=False, require_clear_hold=True) -> None:
    _require(parent.con == group.con_id and parent.action == "BUY" and parent.qty == group.qty
             and parent.kind == "LMT" and parent.tif == "DAY" and parent.status == "Filled"
             and parent.filled == group.qty and (not require_clear_hold
                  or _terminal_reason_clear(parent, allow_not_carried=allow_not_carried)),
             "parent quantity, state, hold reason or contract differs")


def _held_tokens(value: object) -> tuple[str, ...] | None:
    """Normalize known callback tokens; never treat an unclear reason as empty."""
    parser = getattr(bracket, "hold_tokens", None)
    if parser is not None:
        tokens = parser(value)
    else:  # Older local observer base; integrated head supplies the engine parser.
        if not isinstance(value, str):
            return None
        tokens = {word.strip() for word in value.split(",")} if value.strip() else set()
    return tuple(sorted(tokens)) if tokens is not None and tokens <= {"child", "trigger", "locate"} else None


def _terminal_reason_clear(parent: Order, *, allow_not_carried: bool = False) -> bool:
    return parent.why_held == "" if parent.hold_carried else allow_not_carried


def _durable_parent_matches(record, parent: Order, scope: Scope, order_id: int, at: datetime | None) -> bool:
    """Validate the engine's received-Filled record, not the keyed envelope pin."""
    if type(record) is not dict or set(record) != {
            "perm", "order_id", "client_id", "qty", "con_id", "side", "account_fp", "gen", "inc", "at"}:
        return False
    if any(type(record[k]) is not int or record[k] <= 0 for k in ("perm", "order_id", "client_id", "con_id", "gen")):
        return False
    if (record["perm"], record["order_id"], record["client_id"], record["con_id"], record["side"]) != (
            parent.perm, order_id, scope.bot_client, parent.con, "BUY"):
        return False
    if (not isinstance(record["account_fp"], str)
            or not re.fullmatch(r"[a-f0-9]{12}", record["account_fp"])
            or not hmac.compare_digest(record["account_fp"], fingerprint(scope.account))
            or not isinstance(record["inc"], str) or not re.fullmatch(r"[a-f0-9]{16}", record["inc"])
            or not isinstance(record["qty"], str)):
        return False
    try:
        recorded_at = datetime.fromisoformat(record["at"])
        return (at is not None and recorded_at.tzinfo is not None and recorded_at <= at
                and _decimal(record["qty"]) == parent.qty == parent.filled)
    except (TypeError, ValueError, ArithmeticError, Hold):
        return False


def _single_stop_oca(stop: Order, opened: tuple[Order, ...]) -> bool:
    # An echoed group conveys no protection. A nonzero type without group identity,
    # or any other visible member of that group, makes the read inconclusive.
    return (type(stop.oca_type) is int and stop.oca_type in (0, 1, 2, 3)
            and ((stop.group == "" and stop.oca_type == 0)
                 or (bool(stop.group.strip()) and not any(o != stop and o.group == stop.group for o in opened))))


def _oca_receipt(order: Order, key: bytes) -> dict:
    return dict(oca_group_present=bool(order.group), oca_group_len=len(order.group),
                oca_group_hmac16=hmac.digest(key, order.group.encode("utf-8"), "sha256").hex()[:16] if order.group else None,
                oca_type=order.oca_type if order.oca_type in (0, 1, 2, 3) else None)


def _durable_oca_matches(stop: Order, seen: str | None) -> bool:
    digest_fn = getattr(bracket, "oca_digest", None)
    if digest_fn is None:  # Standalone local worktree predates Equity's shared helper.
        digest = ("oca:none" if not stop.group and stop.oca_type == 0 else
                  "oca:" + hashlib.sha256(f"{stop.oca_type}|{stop.group}".encode()).hexdigest()[:16])
    else:
        digest = digest_fn(stop.oca_type, stop.group)
    return seen == digest if seen else not stop.group and stop.oca_type == 0


def prove_stop(book: Book, group: bracket.BracketGroup, scope: Scope, perms: tuple[int, int, int],
               *, quantity: Decimal, full_qty: bool, require_parent_echo: bool = True,
               allow_parent_not_carried: bool = False, oca_seen: str | None = None,
               sent_transmit: bool = False, parent_fill=None) -> Order:
    """Prove a single native stop by its fresh echo and the durable identity map."""
    parent_ref, stop_ref = _stop_refs(group.ref)
    parent_perm, target_perm, stop_perm = perms
    _require(group.tp_id == target_perm == group.tp_price == 0 and group.parent_id > 0 and group.stop_id > 0
             and group.parent_id != group.stop_id and parent_perm > 0 and stop_perm > 0 and parent_perm != stop_perm
             and 0 < quantity <= group.qty, "single-stop durable identity or position not proved")
    parent_hits = [o for o in book.completed if o.perm == parent_perm and o.ref == parent_ref]
    if require_parent_echo or parent_hits:
        # Completed-order callbacks have permId and ref, but lack clientId/orderId.
        _require(len(parent_hits) == 1, "missing or ambiguous terminal parent echo")
        parent = parent_hits[0]
        _require(parent.status_identity in (None, (scope.bot_client, group.parent_id)),
                 "terminal BUY status is not attributable to the parent")
        _filled_parent(parent, group, allow_not_carried=allow_parent_not_carried)
        if not parent.hold_carried:
            _require(parent.id in (0, group.parent_id) and parent.client in (0, scope.bot_client)
                     and parent.parent == parent.parent_perm == 0
                     and _durable_parent_matches(parent_fill, parent, scope, group.parent_id, book.at),
                     "durable received parent fill record does not match")
            buys = [e for e in book.executions if e.perm == parent.perm]
            _require(buys and all((e.client, e.order_id, e.ref, e.con, e.side, e.model) ==
                                  (scope.bot_client, group.parent_id, parent.ref, parent.con, "BOT", "")
                                  for e in buys) and sum(e.quantity for e in buys) == group.qty,
                     "completed parent lacks exactly attributed executions")
    sells = [o for o in book.open_orders if o.con == group.con_id and o.action == "SELL"]
    _require(len(sells) == 1, "position does not have exactly one all-client SELL")
    stop = sells[0]
    _require(stop.client == scope.bot_client and stop.id == group.stop_id and stop.perm == stop_perm
             and stop.ref == stop_ref and stop.parent == group.parent_id
             and stop.parent_perm in (0, parent_perm),
             "protective stop identity or parent linkage differs")
    _require(sent_transmit is True, "durable final-stop transmit provenance is not proved")
    _require(stop.status in bracket.WORKING and stop.kind == "STP" and stop.tif == "GTC"
             and 0 < stop.stop == group.stop_price, "protection is not the working GTC stop")
    _require(stop.hold_carried and _held_tokens(stop.why_held) in ((), ("trigger",)),
             "protective stop activation or hold reason is unresolved")
    _require(scope.account not in stop.group and _single_stop_oca(stop, book.open_orders),
             "protective stop OCA echo or membership is ambiguous")
    _require(_durable_oca_matches(stop, oca_seen), "protective stop OCA echo differs from durable first sighting")
    _require(stop.remaining == quantity and stop.qty == stop.filled + stop.remaining,
             "explicit stop remaining quantity differs from exposure")
    if full_qty:
        _require(quantity == group.qty == stop.qty and stop.filled == 0,
                 "carried parent is partial or the stop is already exiting")
    return stop


@dataclass(frozen=True)
class GateProof:
    token: str
    seq: int
    event_sha: str


def _gate_proof(status: Any, history: Any, interlock: dict, now: datetime) -> GateProof:
    """Validate item 5's current evidence, not the underlying Gateway session."""
    _require(isinstance(status, dict) and isinstance(history, dict), "bot reconcile evidence is not published")
    writer = status.get("writer")
    _require(interlock.get("state") == "running" and isinstance(writer, dict) and writer == interlock.get("owner")
             and isinstance(writer.get("boot_id"), str)
             and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", writer["boot_id"])
             and all(type(writer.get(k)) is int and writer[k] > 0 for k in ("pid", "start"))
             and isinstance(status.get("nonce"), str) and status["nonce"] == interlock.get("nonce")
             and isinstance(status.get("epoch_id"), str) and status["epoch_id"] == interlock.get("epoch_id"),
             "bot reconcile evidence is not owned by the active epoch interlock")
    gen, reconciled, seq = (status.get(k) for k in ("generation", "reconciled_generation", "seq"))
    _require(type(status.get("schema")) is int and status["schema"] == 1
             and type(gen) is type(reconciled) is int and gen >= 0 and gen == reconciled
             and status.get("connected") is True and status.get("upstream_lost") is False
             and status.get("freeze_class") == "none",
             "bot does not report positive reconciliation on its current generation")
    published = _gate_time(status.get("updated_at"))
    heartbeat = _gate_time(status.get("heartbeat_at"))
    _require(published <= heartbeat and 0 <= (now - heartbeat).total_seconds() <= GATE_MAX_AGE_S,
             "bot reconcile heartbeat is out of order or not fresh")
    rows = history.get("events")
    _require(type(seq) is int and seq > 0 and type(history.get("last_seq")) is int and history["last_seq"] == seq
             and isinstance(rows, list) and 0 < len(rows) <= min(50, seq)
             and all(isinstance(row, dict) for row in rows), "bot reconcile status and event tail differ")
    expected = range(seq - len(rows) + 1, seq + 1)
    _require(all(type(row.get("seq")) is int and row["seq"] == want for row, want in zip(rows, expected, strict=True)),
             "bot-observed event window is not contiguous")
    tail = rows[-1]
    _require(status.get("event") in {"reconciled", "takeover"} and tail.get("event") == status["event"]
             and type(tail.get("generation")) is int and tail["generation"] == gen and tail.get("class") == "none"
             and _gate_time(tail.get("at")) == published, "bot reconcile event does not match the positive result")
    # Bind the bot-local counter to its writer incarnation without exposing PID,
    # nonce or boot ID. Reference only the event bound by this active status row;
    # earlier rows in the rolling window are not attributed to this writer.
    identity = [writer["boot_id"], writer["pid"], writer["start"], status["nonce"], status["epoch_id"], gen]
    return GateProof(_canonical_digest(identity), seq, _canonical_digest(tail))


def _gate_time(value: Any) -> datetime:
    _require(isinstance(value, str) and (value.endswith("+00:00") or value.endswith("Z")),
             "bot reconcile time is not UTC")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise Hold("bot reconcile time is invalid") from None


def _canonical_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
                          .encode("ascii")).hexdigest()


@dataclass(frozen=True)
class Ledger:
    groups: tuple[tuple[bracket.BracketGroup, tuple[int, int, int]], ...]
    ids: tuple[tuple[str, int, int, int], ...]
    sent: tuple[tuple[str, int, int, str], ...]
    handed: tuple[str, ...]
    first: tuple[Any, ...] | None
    reservations: tuple[tuple, ...]
    held: bool
    loss_clear: bool
    first_cap: Decimal
    interlock_state: str = "running"
    gate: GateProof | None = None
    first_confirmed: bool = False
    closed_groups: tuple[tuple[bracket.BracketGroup, tuple[int, int, int]], ...] = ()
    oca_seen: tuple[tuple[str, str], ...] = ()
    transmitted_stops: frozenset[str] = frozenset()
    parent_fills: tuple[tuple[str, dict[str, Any]], ...] = ()
    # Lead PDT P1/P5: today's earlier window sessions not covered (None = not proved).
    pdt_uncovered: tuple[date, ...] | None = None


def _read_ledger(scope: Scope, at: datetime, *, need_gate: bool = False) -> Ledger:
    from stock_agent import stage2_pause as pause
    from stock_agent.ibkr import stage2_envelope, write_interlock
    from stock_agent.ibkr_operator import _read_only_store

    _require(all(os.statvfs(p).f_flag & os.ST_RDONLY for p in (scope.epoch, ROOT / "data")),
             "observer stores are not mounted read-only")
    path = scope.epoch / "ibkr_orders.sqlite3"
    for candidate in (path, *(Path(str(path) + suffix) for suffix in ("-wal", "-shm", ".hw"))):
        if candidate == path or pause._present(candidate):
            st = candidate.lstat()
            _require(stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and st.st_nlink == 1,
                     "untrusted orders store path")
    store = _read_only_store(path)
    try:
        db = store._db
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        fence = store._fence_row(db)
        _require(fence["stage"] == 2 and not store._rollback_reason(db), "durable stage or high-water proof missing")
        envelope = stage2_envelope.from_dict(fence["envelope"])
        _require(envelope.step == 1, "durable envelope is not Step 1")
        # Security checklist 29 Dec item 10: the durable envelope names this live regime and port.
        _require(envelope.account_mode == "live" and scope.regime in mode_pin.LIVE_REGIMES
                 and envelope.account_regime == scope.regime and envelope.endpoint_port == mode_pin.LIVE_PORT,
                 "durable envelope does not name the pinned live regime")
        _require(not store.pending_latches() and not store.foreign_open()
                 and not store.quarantined() and not store.open_intents() and not store.open_sell_intents(),
                 "unresolved durable intent, latch, quarantine or foreign activity")
        try:   # lead ruling 2 + Risk S4 (29 Dec 2026): the bot's durable entry-only latches
            entry_latched = bool(store.spend_negative_open()) or bool(store.short_position_open())
        except Exception:  # noqa: BLE001 - unreadable latch = latched
            entry_latched = True
        _require(not entry_latched, "spend_negative or short_position is latched or unreadable; "
                                    "an operator must review the account and clear it")
        freeze = write_interlock.freeze_path(store)
        if pause._present(freeze):
            _private(freeze)
            _require(not write_interlock.read_freezes(freeze), "entry freeze is present")
        lease = write_interlock.interlock_path(store)
        _private(lease)
        interlock, why = write_interlock.read_record(lease)
        _require(not why and interlock["init_complete"] is True and interlock["epoch_id"],
                 "valid durable write interlock was not observed")
        _require(store.get_state(write_interlock.EPOCH_KEY) == interlock["epoch_id"]
                 and not interlock.get("proof_started") and not write_interlock.all_writes_held(interlock),
                 "interlock identity or write state differs from the active epoch")
        handed, err = write_interlock.read_handed(lease)
        _require(not err and all(r.get("kind") in {"order", "sink_refused", "lane_refused"} for r in handed),
                 "handoff journal unreadable or ambiguous")
        _require(all(r.get("epoch") == interlock["epoch_id"] for r in handed), "handoff journal epoch mismatch")
        all_groups = store.bracket_groups(open_only=False)
        known_stop_refs = {_stop_refs(g["ref"])[1] for g in all_groups
                           if not g["tp_id"] and not g["tp_perm"] and _decimal(g["tp_price"]) == 0}
        _require(all(r.get("ref") and (r.get("op") == "submit"
                     or (r.get("op") == "replace" and r["ref"] in known_stop_refs))
                     for r in handed if r["kind"] == "order"), "handoff requires separate disposition evidence")
        held = False
        if not pause._present(scope.epoch / pause.GRANT):
            origin = pause._origin(scope.epoch)
            held = all(pause._fingerprint(p, stamp=pause._encode(origin["stamp"])) == origin["markers"][name]
                       for name, p in zip(("global", "epoch"), pause._markers(scope.epoch), strict=True))
        ids = tuple(db.execute("SELECT client_order_id,client_id,order_id,perm_id FROM orders ORDER BY 1"))
        sent = tuple(db.execute("SELECT client_order_id,client_id,con_id,side FROM send_log WHERE kind='send' ORDER BY seq"))
        group_rows = tuple((bracket.BracketGroup.from_row(g), (g["parent_perm"], g["tp_perm"], g["stop_perm"]))
                           for g in all_groups)
        groups = tuple(row for row in group_rows if not row[0].closed)
        closed_groups = tuple(row for row in group_rows if row[0].closed)
        first_row = db.execute("SELECT ref,cost,settled_at,evidence FROM s2_first WHERE id=1").fetchone()
        first = first_row[:2] if first_row else None
        confirmed = False
        if need_gate and first_row and first_row[2] is not None:
            audit = list(db.execute("SELECT detail FROM s2_log WHERE ref=? AND kind='first_settled' AND at=?",
                                    (first_row[0], first_row[2])))
            evidence = json.loads(first_row[3])
            confirmed = (len(audit) == 1 and json.loads(audit[0][0]) == evidence
                         and isinstance(evidence, dict) and isinstance(evidence.get("by"), str)
                         and bool(evidence["by"].strip()) and evidence.get("protection") == "protected")
        reservations = tuple(db.execute("SELECT ref,con_id,qty,cost,first,status,filled_qty,filled_all_in,released_at "
                                       "FROM s2_res ORDER BY ref"))
        ny = at.astimezone(ZoneInfo("America/New_York")).date()
        loss = db.execute("SELECT tripped_at FROM s2_loss WHERE session=?", (ny.isoformat(),)).fetchone()
        # Lead PDT D/P5: at most one Stage 2 reservation per New York session, and P1 read-only in
        # this same mode=ro transaction with the bot's own rule (any error = not proved).
        today_res = db.execute("SELECT COUNT(*) FROM s2_res WHERE ny_day=?", (ny.isoformat(),)).fetchone()[0]
        _require(today_res <= 1, "more than one Stage 2 reservation in this New York session")
        try:
            pdt_uncovered: tuple[date, ...] | None = tuple(pdt_gate.uncovered(db, ny, scope.pdt_waiver))
        except Exception:  # noqa: BLE001 - outside the calendar or unreadable = not proved
            pdt_uncovered = None
        gate = None
        if need_gate:
            # One mode=ro transaction for ledger rows, status, and event tail.
            records = dict(db.execute("SELECT key,value FROM adapter_state WHERE key IN (?,?)",
                                      (GATE_STATUS_ROW, GATE_EVENTS_ROW)))
            gate = _gate_proof(json.loads(records.get(GATE_STATUS_ROW, "null")),
                               json.loads(records.get(GATE_EVENTS_ROW, "null")), interlock, datetime.now(UTC))
        return Ledger(groups, ids, sent, tuple(r["ref"] for r in handed if r["kind"] == "order"), first,
                      reservations, held, loss == (None,), envelope.first_entry_usd, interlock["state"], gate,
                      confirmed, closed_groups, tuple((g["ref"], g.get("oca_seen", "")) for g in all_groups),
                      frozenset(g["ref"] for g in all_groups if g.get("stop_transmit") is True),
                      tuple((g["ref"], g["parent_fill"]) for g in all_groups if g.get("parent_fill") is not None),
                      pdt_uncovered)
    finally:
        store.close()


def _evaluate(checkpoint: str, scope: Scope, book: Book, ledger: Ledger) -> tuple[set[str], tuple[Order, ...]]:
    if checkpoint in TIER2:
        return _evaluate_night2(checkpoint, scope, book, ledger)
    if checkpoint in {"paused", "pre-release", "first-bracket", FLAT_AFTER_FILL}:
        _require(ledger.interlock_state == "running", "running durable interlock was not observed")
    elif checkpoint in {"night-drained", "no-trade"}:
        _require(ledger.interlock_state in {"clean", "running"}, "coherent durable interlock was not observed")
    if checkpoint in {"paused", "pre-release", "night-drained", "no-trade"}:
        _require(ledger.held, "stamped durable HOLD and absence of release grant not proved")
    if checkpoint in {"paused", "pre-release", "no-trade"}:
        _require(not (book.open_orders or book.positions or book.executions or book.completed or ledger.sent
                      or ledger.handed or ledger.first or ledger.reservations or ledger.groups
                      or ledger.closed_groups or ledger.ids),
                 "fresh-epoch zero exposure and unused first-entry credit not proved")
        _require(0 < ledger.first_cap <= 500, "first-entry cap not proved")
        if checkpoint == "no-trade":
            return {"no_entry_in_scope", "no_unresolved_handoff", "broker_reconciled",
                    "credit_reservations_consistent"}, ()
        facts = {"account_match", "broker_reconciled", "protection_correct", "caps_match", "durable_hold",
                 "credit_reservations_consistent"}
        if checkpoint == "pre-release":
            return facts | _release_facts(book, ledger), ()
        return facts, ()

    _require(checkpoint in {"first-bracket", "night-drained", FLAT_AFTER_FILL}, "checkpoint has no reviewed evaluation")
    if checkpoint in {"first-bracket", FLAT_AFTER_FILL} and ledger.first and not book.positions:
        first_ref = ledger.first[0]
        if any(o.ref == first_ref and o.client == scope.bot_client and o.action == "BUY"
               and o.status in bracket.WORKING and o.filled == 0 for o in book.open_orders):
            raise Hold("first parent has not filled yet")
    _require(len({p for _, _, _, p in ledger.ids}) == len(ledger.ids)
             and all(c == scope.bot_client and i > 0 and p > 0 for _, c, i, p in ledger.ids),
             "order identity map incomplete or ambiguous")
    bound = {ref: (oid, perm) for ref, _, oid, perm in ledger.ids}
    ids = {ref: perm for ref, (_, perm) in bound.items()}
    sends = {ref: (con, side) for ref, c, con, side in ledger.sent if c == scope.bot_client}
    _require(set(ids) == set(sends) and len(ledger.sent) == len(sends) and set(ledger.handed) <= set(sends),
             "possibly handed frame lacks a unique durable send")
    broker = {o.ref: o for o in (*book.completed, *book.open_orders)}
    _require(len(broker) == len(book.completed) + len(book.open_orders) and set(broker) == set(sends),
             "a durable send lacks a unique broker disposition or broker shows an unknown order")
    for ref, o in broker.items():
        _require(o.perm == ids[ref] and (o.con, o.action.lower()) == sends[ref],
                 "order echo disagrees with durable send identity")
        _require(o in book.open_orders or o.status in {"Filled", "Cancelled", "ApiCancelled"},
                 "a completed order lacks a definitive disposition")
        if o in book.completed and o.action == "SELL":
            _require(o.kind == "STP" and o.tif == "GTC" and _single_stop_oca(o, book.open_orders),
                     "completed SELL is outside the single-stop launch structure")
    fill = {p: Decimal(0) for p in ids.values()}
    for e in book.executions:
        known = [o for o in broker.values() if o.perm == e.perm]
        _require(len(known) == 1 and known[0].con == e.con and known[0].model == e.model == ""
                 and e.client in (None, scope.bot_client) and e.order_id in (None, bound[known[0].ref][0])
                 and e.ref in ("", known[0].ref)
                 and e.side == {"BUY": "BOT", "SELL": "SLD"}.get(known[0].action), "unmatched broker execution")
        fill[e.perm] += e.quantity
    inventory: dict[int, Decimal] = {}
    for o in broker.values():
        _require(fill[o.perm] == o.filled, "executions do not reconcile to order disposition")
        inventory[o.con] = inventory.get(o.con, Decimal(0)) + o.filled * (1 if o.action == "BUY" else -1)
    _require({con: qty for con, qty in inventory.items() if qty} == {p.con: p.quantity for p in book.positions},
             "execution inventory and current positions disagree")
    reservations = {r[0]: r for r in ledger.reservations}
    buys = {ref for ref, o in broker.items() if o.action == "BUY"}
    _require(set(reservations) == buys, "reservation set does not match opening sends")
    for ref, con, qty, cost, _, status, filled, amount, released in reservations.values():
        o = broker[ref]
        _require(released and status == o.status and (con, _decimal(qty), _decimal(filled)) == (o.con, o.qty, o.filled)
                 and _decimal(cost) > 0 and 0 <= _decimal(amount) <= _decimal(cost),
                 "opening reservation is not positively settled")
    first = checkpoint == "first-bracket"
    terminal = checkpoint == FLAT_AFTER_FILL
    if first or terminal:
        first_groups = ledger.closed_groups if terminal else ledger.groups
        _require(ledger.loss_clear and ledger.first and len(first_groups) == 1 and len(buys) == 1,
                 "single first entry and clear loss baseline not proved")
        group, perms = first_groups[0]
        _require(group.qty == 1 and inventory.get(group.con_id) == (0 if terminal else 1),
                 "first parent is not exactly one share or the required reconciled position differs")
        first_ref, cost = ledger.first
        _require(first_ref == group.ref and reservations[first_ref][4] == 1
                 and _decimal(reservations[first_ref][3]) == _decimal(cost)
                 and 0 < _decimal(cost) <= ledger.first_cap <= 500, "first-entry reservation or cap differs")
        if terminal:
            return _first_flat(book, ledger, group, perms, broker, fill), ()
    echoes = []
    oca_seen = dict(ledger.oca_seen)
    parent_fills = dict(ledger.parent_fills)
    _require(len({g.con_id for g, _ in ledger.groups}) == len(ledger.groups), "ambiguous protection ownership")
    for g, perms in ledger.groups:
        parent_ref, stop_ref = _stop_refs(g.ref)
        _require(bound.get(parent_ref) == (g.parent_id, perms[0]) and bound.get(stop_ref) == (g.stop_id, perms[2]),
                 "single-stop durable identity map disagrees with group")
        echoes.append(prove_stop(book, g, scope, perms, quantity=inventory.get(g.con_id, Decimal(0)), full_qty=first,
                                 allow_parent_not_carried=first, oca_seen=oca_seen.get(g.ref),
                                 sent_transmit=g.ref in ledger.transmitted_stops, parent_fill=parent_fills.get(g.ref)))
    _require({o.perm for o in echoes} == {o.perm for o in book.open_orders}
             and {o.con for o in echoes} == {p.con for p in book.positions},
             "additional exposure or executable order")
    if first:
        facts = {"first_entry_reconciled", "child_echoes_read", "protection_correct", "credit_reservations_consistent"}
        first_parent, = (o for o in book.completed if o.ref == group.ref)
        if not first_parent.hold_carried:
            facts.add("parent_why_held_not_carried")
        return facts, tuple(echoes)
    return {"durable_hold", "no_unresolved_handoff", "no_opening_order", "broker_reconciled",
            "protection_overnight", "credit_reservations_consistent"}, tuple(echoes)


def _first_flat(book: Book, ledger: Ledger, group: bracket.BracketGroup, perms: tuple[int, int, int],
                broker: dict[str, Order], fill: dict[int, Decimal]) -> set[str]:
    parent_ref, stop_ref = _stop_refs(group.ref)
    _require(not (book.open_orders or book.positions or ledger.groups)
             and set(broker) == {parent_ref, stop_ref} and group.closed and group.tp_id == perms[1] == group.tp_price == 0,
             "flat-after-fill has a working order, exposure or non-single-stop history")
    parent, stop = broker[parent_ref], broker[stop_ref]
    bound = {ref: (oid, perm) for ref, _, oid, perm in ledger.ids}
    # This branch attests terminal executions only; it is not protection or discharge.
    _filled_parent(parent, group, require_clear_hold=False)
    _require((parent.perm, stop.perm) == (perms[0], perms[2])
             and bound[parent_ref] == (group.parent_id, parent.perm)
             and bound[stop_ref] == (group.stop_id, stop.perm)
             and (stop.parent != 0 or stop.parent_perm != 0)
             and stop.parent in (0, group.parent_id) and stop.parent_perm in (0, parent.perm)
             and stop.con == group.con_id and stop.action == "SELL" and stop.status == "Filled"
             and stop.qty == stop.filled == fill[stop.perm] == fill[parent.perm] == 1,
             "first linked stop lacks affirmative one-share terminal execution")
    return {"first_entry_filled", "linked_stop_executed", "flat_after_fill", "no_working_orders",
            "no_unresolved_handoff", "credit_reservations_consistent"}


def _carried_children(scope: Scope, book: Book, ledger: Ledger) -> tuple[Order, ...]:
    """Dated reservation disposition plus fresh positions and child echoes.

    IBKR's current execution window need not contain yesterday's parent.
    Never fabricate a terminal callback or discard fresh executions. Closed
    groups or overnight dispositions lacking sufficient durable evidence HOLD.
    """
    _require(ledger.held and ledger.interlock_state in {"clean", "running"},
             "coherent stamped overnight HOLD was not observed")
    if not ledger.groups or book.executions:
        # Flat/no-trade and full in-window evidence use the strict close1 path.
        return _evaluate("night-drained", scope, book, ledger)[1]
    ny = ZoneInfo("America/New_York")
    positions = {p.con: p.quantity for p in book.positions}
    _require(len(positions) == len(book.positions) == len(ledger.groups),
             "carried groups and live positions are not one-to-one")
    ids = {ref: (c, oid, p) for ref, c, oid, p in ledger.ids}
    sends = {ref: (c, con, side) for ref, c, con, side in ledger.sent}
    reservations = {r[0]: r for r in ledger.reservations}
    _require(len(ids) == len(ledger.ids) and len({r[2] for r in ids.values()}) == len(ids)
             and len(sends) == len(ledger.sent) and set(ledger.handed) <= set(sends)
             and len(reservations) == len(ledger.reservations) == len(ledger.groups),
             "ambiguous carry identities, reservations or handoffs")
    seen = set()
    parents = set()
    echoes = []
    oca_seen = dict(ledger.oca_seen)
    for group, perms in ledger.groups:
        refs = _stop_refs(group.ref)
        _require(not (seen & set(refs)) and all(ref in ids and ref in sends for ref in refs)
                 and group.ref in reservations and group.con_id in positions, "carried bracket ownership not proved")
        seen.update(refs)
        parents.add((group.ref, perms[0]))
        for i, (ref, oid, perm) in enumerate(zip(refs, (group.parent_id, group.stop_id), (perms[0], perms[2]), strict=True)):
            _require(ids[ref] == (scope.bot_client, oid, perm) and oid > 0 and perm > 0
                     and sends[ref] == (scope.bot_client, group.con_id, "buy" if i == 0 else "sell"),
                     "carried leg lacks durable broker identity")
        _, con, qty, cost, _, status, filled, amount, released = reservations[group.ref]
        resolved = datetime.fromisoformat(released) if isinstance(released, str) else None
        _require(resolved is not None and resolved.tzinfo is not None
                 and resolved.astimezone(ny).date() < book.at.astimezone(ny).date()
                 and status == "Filled" and con == group.con_id
                 and _decimal(qty) == _decimal(filled) == group.qty == positions[group.con_id]
                 and 0 < _decimal(amount) <= _decimal(cost), "prior-session durable full fill not proved")
        echoes.append(prove_stop(book, group, scope, perms, quantity=positions[group.con_id],
                                 full_qty=True, require_parent_echo=False, oca_seen=oca_seen.get(group.ref),
                                 sent_transmit=group.ref in ledger.transmitted_stops))
    _require(set(ids) == set(sends) == seen and all((o.ref, o.perm) in parents for o in book.completed)
             and len({o.perm for o in book.completed}) == len(book.completed)
             and set(echoes) == set(book.open_orders)
             and {o.con for o in echoes} == set(positions),
             "carry has additional order, exposure or unreconciled history")
    return tuple(echoes)


def _evaluate_night2(checkpoint: str, scope: Scope, book: Book, ledger: Ledger) -> tuple[set[str], tuple[Order, ...]]:
    if checkpoint in {"night-stock-paused", *NEED_CASH}:
        _require(ledger.interlock_state == "running", "running durable interlock was not observed")
    echoes = _carried_children(scope, book, ledger)
    if checkpoint == "warm-baseline":
        return {"api_authenticated", "durable_hold", "broker_reconciled", "protection_overnight"}, echoes
    if checkpoint == "warm-return":
        return {"api_authenticated", "account_match", "broker_reconciled", "protection_overnight",
                "credit_reservations_consistent"}, echoes
    if checkpoint in NEED_CASH:
        _require(ledger.first_confirmed or (ledger.first is None and not ledger.reservations and not ledger.sent),
                 "carried first entry has no audited discharge or unused credit")
    _require(0 < ledger.first_cap <= 500, "first-entry cap not proved")
    facts = {"account_match", "broker_reconciled", "protection_correct", "caps_match", "durable_hold",
             "credit_reservations_consistent"}
    return (facts | _release_facts(book, ledger) if checkpoint in NEED_CASH else facts), echoes


def _release_facts(book: Book, ledger: Ledger) -> set[str]:
    _require(ledger.loss_clear, "current daily loss baseline absent or latched")
    _require(book.settled_cash is not None and book.settled_cash > 0, "positive USD SettledCash not proved")
    _require(ledger.gate, "current bot-observed generation and reconciliation evidence is not published")
    _require(ledger.pdt_uncovered == (), "PDT session coverage of today's window is not proved")
    return {"settled_cash_present", "loss_latch_clear", "credit_available"}


def _approved_client(checkpoint: str, scope: Scope) -> int:
    # The pinned Ops dispatcher separately checks systemd's InvocationID and exact
    # ordered EnvironmentFiles. Prove the calling process is in the actual unit,
    # not merely in a shell with plausible environment strings.
    _require(checkpoint in TIER1 | TIER2 and scope.bot_client == STOCK_CLIENT_ID
             and os.geteuid() == os.getegid() == 0, "observer user, checkpoint or stock client differs")
    invocation = os.environ.get("INVOCATION_ID", "")
    _require(re.fullmatch(r"[a-f0-9]{32}", invocation) and int(invocation, 16) != 0,
             "observer unit invocation is not set")
    cgroups = SELF_CGROUP.read_text(encoding="ascii").splitlines()
    pattern = rf"0::/system\.slice/ibkr-stage2-ops-[1-9][0-9]*-observer-{re.escape(checkpoint)}\.service"
    _require(len(cgroups) == 1 and re.fullmatch(pattern, cgroups[0]), "process is not in the exact observer unit")
    _require(all(os.statvfs(p).f_flag & os.ST_RDONLY for p in (scope.epoch, ROOT / "data")),
             "observer stores are not mounted read-only")
    return API_CLIENT_ID


def _receipt(checkpoint: str, scope: Scope, run_id: str, book: Book,
             facts: set[str], echoes: tuple[Order, ...], gate: GateProof | None = None) -> str:
    # Random per receipt rather than hashing low-entropy broker identifiers.
    tokens: dict[tuple[str, int | str], str] = {}
    group_key = secrets.token_bytes(32)

    def token(kind: str, value: int | str) -> str:
        return tokens.setdefault((kind, value), secrets.token_hex(16))

    children = [{"role": "stop", "remaining_quantity": str(o.remaining),
                 "order_id_token": token("order", o.id),
                 "parent_id_token": token("parent", o.parent),
                 "tif": o.tif, "order_type": o.kind,
                 **(_oca_receipt(o, group_key) if o.group else {})}
                for o in echoes]
    return "OBS3 " + json.dumps(dict(schema="obs3", run_id=run_id, checkpoint=checkpoint,
                                     utc=book.at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), head=scope.head,
                                     caps_sha256=scope.caps, epoch=str(scope.epoch), api_region=None,
                                     gate_generation=gate.token if gate else None,
                                     audit_ref={"source_id": GATE_EVENTS_ROW, "first_seq": gate.seq,
                                                "last_seq": gate.seq, "sha256": gate.event_sha} if gate else None,
                                     facts={k: True for k in sorted(facts)}, child_echoes=children),
                                 separators=(",", ":"), sort_keys=True)


def _run_checkpoint(checkpoint: str, scope: Scope) -> list[str]:
    from stock_agent.ibkr.ib_api import make_ib

    run_id = os.environ.get("IBKR_STAGE2_OBSERVER_RUN_ID", "")
    _require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", run_id), "observer run context missing or invalid")
    client = _approved_client(checkpoint, scope)
    identity_only = checkpoint == "gateway"
    releasing = checkpoint in NEED_CASH
    need_gate = releasing or checkpoint == "first-bracket"
    before = None if identity_only else _read_ledger(scope, datetime.now(UTC), need_gate=need_gate)
    book = asyncio.run(collect(make_ib(), scope, client, need_cash=releasing,
                               identity_only=identity_only))
    gate = None
    if identity_only:
        facts, echoes = {"api_authenticated", "account_match"}, ()
    else:
        ledger = _read_ledger(scope, book.at, need_gate=need_gate)
        _require(ledger == before, "durable facts changed during broker read")
        facts, echoes = _evaluate(checkpoint, scope, book, ledger)
        gate = ledger.gate
    return [_receipt(checkpoint, scope, run_id, book, facts, echoes, gate)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", choices=sorted(TIER1 | TIER2 | LATER))
    args = parser.parse_args(argv)
    previous_disable = logging.root.manager.disable
    logging.disable(max(previous_disable, logging.CRITICAL))
    try:
        if args.checkpoint in LATER:
            raise Hold("checkpoint requires reviewed lifecycle evidence")
        from stock_agent.ibkr_operator import _load_config

        scope = _scope(_load_config())
        proof = _run_checkpoint(args.checkpoint, scope)
    except Hold as exc:
        print(f"STAGE2 OBSERVER {args.checkpoint} HOLD: {exc}", file=sys.stderr)
        return 1
    except Exception:
        print(f"STAGE2 OBSERVER {args.checkpoint} HOLD: required observation not verified", file=sys.stderr)
        return 1
    else:
        for line in proof:
            print(line)
        result = "FLAT-AFTER-FILL" if args.checkpoint == FLAT_AFTER_FILL else "PASS"
        print(f"STAGE2 OBSERVER {args.checkpoint} {result}")
        return 0
    finally:
        logging.disable(previous_disable)


if __name__ == "__main__":
    raise SystemExit(main())
