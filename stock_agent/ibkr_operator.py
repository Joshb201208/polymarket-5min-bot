"""Operator runner for the audited IBKR adapter actions (docs/ibkr_operator_actions.md).

    python -m stock_agent.ibkr_operator --by NAME <action> [...]

Every action calls an existing IbkrClient method or a read of its order store. The
runner adds no SQL, no new behaviour and no bypass:

- status: a read-only open (sqlite mode=ro) of the orders DB and its high-water sidecar.
  No client, no fill journal, no Gateway connection and no alert service, so nothing
  queued by the bot is flushed and nothing is written.
- init-orders-db: offline, on a new empty IBKR data dir only (refused if the orders DB,
  its sidecar, write-ahead folder, write interlock or the fill journal exists): creates
  writes the write interlock HELD ("bootstrap_unproven": an empty directory is not broker
  evidence) and only then creates the empty orders DB (stage 1, no ticket). The bootstrap
  is cleared only by the dress rehearsal's single-connection --clear-bootstrap mode, and
  re-proved by the bot's first start (docs/ibkr_operator_actions.md). There is no offline
  clear of the write interlock or of an entry freeze in this release (clear-entry-freeze
  refuses); approve-probe refuses unless the interlock is clean.
- approve-probe, declare-resubmit-off, revoke-probe, reset-cumulative: offline. They never connect, so no
  reconnect resync runs.
- set-stage, resolve-sell, clear-rollback: these connect, because the client method
  needs a fresh reconciled read. The runner refuses every order write on that connection
  (placeOrder, cancelOrder, global cancel, exercise, what-if, at both the IB and the
  socket-client level). If the resync wants to cancel an Inactive own SELL, the cancel is
  refused and logged, and the sell stays blocked (fail closed). Cancel it at IBKR first,
  as the operator actions doc says.

Exclusivity: the runner takes the bot's own DATA_DIR/agent.lock (see
stock_agent/__main__.py) without blocking, and holds it for the whole run. If the bot
holds that lock, the runner refuses, so it never shares the bot's client id or store
handles. It refuses if the orders DB does not exist yet, because an empty data directory
looks like a fresh install.

The account id is never printed: ticket and output fields carry its fingerprint
instead. Every output string, alert and log record during the run (root handlers and
logging.lastResort, including exception text) also passes through
logging_setup.redact_text, which removes any IBKR account id pattern and configured
secret. The probe ticket's account comes from
the pinned IBKR_ACCOUNT setting and is never typed on the command line.

Alerts: every state-changing action that succeeds queues one audited alert through the
existing AlertService. The account is scrubbed, and the alert goes to the persistent
DATA_DIR outbox the bot uses. The runner prints the same line and flushes the outbox
before it exits. An alert the runner could not deliver stays in the outbox, and the bot
sends it on its next start. A refused or no-op action never flushes: its alerts, and any
the bot left queued, stay in the outbox for the bot. The adapter's own session alerts
(for example a refused resolve_sell) are queued in the same outbox. The probe order itself is never sent from
here: the running bot sends it, with its normal fill alert and stop placement.

Stage 2 fast path (lead + Risk ruling 133b1567, 28 Dec 2026; probe waived): `set-envelope
--step N --regime R` (offline) stores Risk's Stage 2 caps for ramp step N, optionally lower,
never looser, bound to this config's mode (IBKR_ALLOW_LIVE), the explicit regime R (must be
IBKR_EXPECTED_REGIME; live margin_no_borrow only, paper cash or regt), the mode's port, the keyed account
fingerprint (IBKR_STAGE2_ENVELOPE_KEY_FILE) and the orders DB's epoch, and prints the before
and after sha256 digests and the read-back envelope. Steps are never applied automatically. `set-stage 2` then needs a CLEAN write interlock and a valid
stored envelope; it is the same audited adapter stage action as `set-stage 1` (one
transaction under the write lock, after its fresh broker reads: no working own BUY, no
unresolved intent, no options).

hold-all-writes (risk pre-ruling on the 4 Dec design): the ONE verb that runs while the bot
holds agent.lock. Offline (no client, no connect, no SQLite): under the shared write mutex
(write_interlock.mutex, bounded) it CAS-writes the write interlock to a sticky all-writes
HELD (FAULT / HELD keep their state; post_probe whenever a ticket was ever bound), with its
own identity beside the original record's evidence, fsync, then a byte readback. The bot
latches it at its next order-byte handoff (every write class, own cancels too) and on every
restart. No verb clears it in this release. Exit 0 only after the readback matches; exit 4
= UNSAFE (do not log in at IBKR until the bot and Gateway are stopped and the state is
reconciled): a missing / corrupt record (never rewritten), a mutex timeout, a write / fsync
failure or a readback mismatch.

Exit codes: 0 done, 1 refused by the adapter (nothing changed), 2 usage,
3 precondition (lock held, wrong broker, no orders DB, no pinned account), 4 hold-all-writes
not verified (unsafe), or lock-entries / release-entries not verified (treat entries as locked).

lock-entries / release-entries (Stage 2 item 8) set and release the durable operator entry
lock (stock_agent/ibkr/entry_lock.py). Both run while the bot runs, without agent.lock. The
lock stops new entries only; exits, stop changes and monitoring keep working. Only
release-entries removes it, after an audit line is fsynced to <orders db>.entry-lock.log.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import inspect
import json
import logging
import os
import stat
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from stock_agent.ibkr import entry_fence

from stock_agent.ibkr import write_interlock as _wil  # noqa: E402 - scrubbing of operator text

logger = logging.getLogger(__name__)

ORDER_DB = "ibkr_orders.sqlite3"
LOCK_FILE = "agent.lock"
# Every order write on ib_async.IB, and the socket-client calls below them.
WRITE_CALLS = ("placeOrder", "cancelOrder", "reqGlobalCancel", "exerciseOptions",
               "whatIfOrder", "whatIfOrderAsync")
INIT_REFUSES = (ORDER_DB, ORDER_DB + ".hw", ORDER_DB + ".latch-wal", ORDER_DB + ".write-interlock",
                ORDER_DB + ".entry-freeze", ORDER_DB + ".entry-freeze-audit", ORDER_DB + ".entry-lock",
                ORDER_DB + ".entry-lock.log", ORDER_DB + ".write-interlock-rearm-audit",
                ORDER_DB + ".rearm-release.log", "ibkr_fills.sqlite3")
OFFLINE = ("approve-probe", "declare-resubmit-off", "revoke-probe", "reset-cumulative", "clear-entry-freeze",
           "set-envelope")
# lead R-G3 / risk T1 (B11): the verbs that connect under agent.lock; ONLY these own the incident
# page store, install the session alert hook and run the scoped incident drain + seal
CONNECTING = ("set-stage", "resolve-sell", "clear-rollback", "clear-bracket-freeze", "clear-all-writes-hold")
READBACK_MAX = 256 * 1024          # the operator's whole-account readback file (JSON), bytes
# risk T4 (B11): a family page this command could not deliver or keep (NOT_OWNER / STOPPED /
# a failed final incident save) makes the exit non-zero; the state-change receipt is separate
EXIT_NOTIFY_FAILED = 5


class WriteRefused(RuntimeError):
    """An order write was attempted through the operator runner's connection."""


class Precondition(Exception):
    pass


def _refuse(name: str) -> Callable[..., Any]:
    def refused(*_a: Any, **_k: Any) -> Any:
        raise WriteRefused(f"ibkr_operator refuses {name}: the operator runner never sends, "
                           "cancels or previews an order (cancel at IBKR first)")
    return refused


def guard(ib: Any) -> Any:
    """Shadow every order write on the IB object and on its socket client."""
    for target in (ib, getattr(ib, "client", None)):
        if target is None:
            continue
        for name in WRITE_CALLS:
            try:
                setattr(target, name, _refuse(name))
            except (AttributeError, TypeError):  # pragma: no cover - slots/frozen
                raise Precondition(f"cannot guard {type(target).__name__}.{name}") from None
    return ib


class Redactor(logging.Filter):
    """The pinned account becomes its fingerprint; then logging_setup.redact_text drops any
    other IBKR account id pattern and every configured secret. Also a logging filter."""

    def __init__(self, account: str = "", fp: str = "fp:none", config: Any = None) -> None:
        super().__init__()
        self.account, self.fp, self.config = account, fp, config

    def text(self, v: str) -> str:
        from stock_agent.logging_setup import redact_text

        if self.account:
            v = v.replace(self.account, self.fp)
        try:
            return redact_text(v, (self.account,) if self.account else (), include_config_secrets=True,
                               config=self.config)
        except Exception:  # noqa: BLE001 - never leak on a scrubber failure
            return "[redaction failed]"

    def value(self, v: Any) -> Any:
        if isinstance(v, dict):
            return {k: (self._account(x) if k == "account" else self.value(x)) for k, x in v.items()}
        if isinstance(v, list):
            return [self.value(x) for x in v]
        return self.text(v) if isinstance(v, str) else v

    def _account(self, x: Any) -> Any:
        """A stored account field shows its own fingerprint, never the pin's: a record from
        another (old or restored) account reads as a mismatch, without the raw id."""
        from stock_agent.ibkr.settings import fingerprint

        if x is None or x == "":
            return x
        if str(x) == self.account or x == self.fp:
            return self.fp
        return f"fp:{fingerprint(str(x))} (account mismatch)"

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg, record.args = self.text(record.getMessage()), None
        except Exception:  # noqa: BLE001
            record.msg, record.args = "[unformattable log record]", None
        if record.exc_info:
            record.exc_text = self.text(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = self.text(record.exc_text)
        if record.stack_info:
            record.stack_info = self.text(record.stack_info)
        return True


class _Scrubbing:
    """Install a Redactor on every root handler and on logging.lastResort for the run."""

    def __init__(self, red: Redactor) -> None:
        self.red = red
        self.handlers: list[logging.Handler] = []

    def __enter__(self) -> Redactor:
        self.handlers = [*logging.getLogger().handlers, *([logging.lastResort] if logging.lastResort else [])]
        for h in self.handlers:
            h.addFilter(self.red)
        return self.red

    def __exit__(self, *_exc: Any) -> None:
        for h in self.handlers:
            h.removeFilter(self.red)


def _jsonable(v: Any) -> Any:
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set, frozenset)):
        return [_jsonable(x) for x in (sorted(v) if isinstance(v, (set, frozenset)) else v)]
    return v if v is None or isinstance(v, (str, int, float, bool)) else str(v)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m stock_agent.ibkr_operator",
                                description="Audited IBKR operator actions (bot must be stopped).")
    p.add_argument("--by", required=True, help="operator name, written to the audit log")
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("init-orders-db", help="write a HELD (bootstrap_unproven) write interlock, then create the empty orders DB, on a new "
                   "empty IBKR data dir (offline; refused if any IBKR state file exists)")
    sub.add_parser("status", help="read the durable stage, ticket, budget and blockers (offline)")
    sub.add_parser("provision-stage2-witness", help="create the Stage 2 rollback witness (IBKR_STAGE2_WITNESS_FILE, "
                   "outside DATA_DIR) for a fresh epoch: bot stopped, no Stage 2 rows, no witness yet (offline; "
                   "never replaces one; there is no clear)")
    h = sub.add_parser("hold-all-writes", help="hold every bot write now, while the bot runs (offline; no clear "
                       "in this release; exit 0 = held and verified, 4 = UNSAFE)")
    h.add_argument("--reason", required=True, help="why (kept in the record and the alert)")
    for name, what in (("lock-entries", "lock NEW ENTRIES now, durably, while the bot runs; exits, stop changes "
                                        "and monitoring keep working (offline; released only by release-entries)"),
                       ("release-entries", "the audited release of the entry lock (offline; runs while the bot runs)")):
        e = sub.add_parser(name, help=what)
        e.add_argument("--reason", required=True, help="why (kept in the audit log)")
    c = sub.add_parser("confirm-first-entry", help="REQUEST the audited discharge of the Stage 2 first-entry "
                       "checkpoint, while the bot runs (offline, no broker; exit 0 = REQUEST recorded, NOT "
                       "discharged; read the outcome with first-entry-status)")
    c.add_argument("--ref", required=True, help="the first entry's client order id (exact)")
    c.add_argument("--ny-day", required=True, help="today's New York day, YYYY-MM-DD (the request is valid "
                   "30 minutes or until today's close, whichever is first)")
    sub.add_parser("first-entry-status", help="read-only: the pending first-entry confirm request and the bot's "
                   "latest result (runs while the bot runs; exit 0 = read)")
    r = sub.add_parser("release-rearm-admission", help="REQUEST the attended release of rearm_admission only, "
                       "while the bot runs (offline, no broker; bound to the epoch, the RUNNING record and its "
                       "process; single use; 30 minutes or the close; exit 0 = REQUEST recorded, NOT released; "
                       "read the outcome with rearm-release-status)")
    r.add_argument("--owner-authorization", required=True, help="the owner's explicit authorization (audited)")
    r.add_argument("--ny-day", required=True, help="today's New York day, YYYY-MM-DD")
    r.add_argument("--session-until", required=True, help="the end of the owner's authorized, staffed window "
                   "today, New York time HH:MM (within 8 hours; recorded and checked by the bot)")
    r.add_argument("--first-ref", required=True, help="the original first entry's exact client order id "
                   "(its reservation and settlement are matched by the bot)")
    r.add_argument("--scope", required=True, help="the authorized scope; only rearm_admission is accepted")
    sub.add_parser("rearm-release-status", help="read-only: the pending re-arm release request and the bot's "
                   "latest result (runs while the bot runs)")
    a = sub.add_parser("approve-probe", help="store the stage 1 one-share probe ticket (offline)")
    a.add_argument("--symbol", required=True)
    a.add_argument("--con-id", required=True, help="the qualified IBKR conId the ticket pins")
    a.add_argument("--limit", required=True, help="limit price, USD")
    a.add_argument("--max-cost", default="37.50", help="all-in ceiling, USD (<= 37.50)")
    a.add_argument("--primary-exchange", required=True, type=str.upper,
                   choices=sorted(entry_fence.US_PRIMARY_EXCHANGES), help="the conId's primary exchange")
    a.add_argument("--session", required=True, help="NY trading day, YYYY-MM-DD")
    a.add_argument("--not-after", required=True,
                   help="ISO UTC time with zone: no probe send after it (open+5min < it <= close-5min)")
    sub.add_parser("declare-resubmit-off", help="declare, for the current probe ticket, that the Gateway's order "
                   "resubmission is OFF (checked by the operator in the Gateway; offline; required before the probe)")
    sub.add_parser("revoke-probe", help="revoke an unused probe ticket (offline)")
    sub.add_parser("reset-cumulative", help="reset the cumulative budget, after clear-rollback (offline)")
    s = sub.add_parser("set-stage", help="set the durable entry stage to 1 or 2 (connects; reads only; 2 needs a "
                       "CLEAN write interlock and a stored Stage 2 envelope)")
    s.add_argument("stage", type=int, choices=(1, 2))
    v = sub.add_parser("set-envelope", help="store Risk's Stage 2 caps for a ramp step, optionally lower (offline)")
    v.add_argument("--step", required=True, type=int, choices=(1, 2, 3))
    v.add_argument("--regime", required=True, choices=("margin_no_borrow", "cash", "regt"),
                   help="the account regime this envelope pins: must equal IBKR_EXPECTED_REGIME (live: "
                        "margin_no_borrow only; paper: cash or regt). Never adopted from the broker")
    for flag in ("max-order-usd", "max-day-usd", "max-gross-pct", "max-gross-usd", "max-symbols", "loss-pct",
                 "loss-usd", "first-entry-usd", "exit-margin-pct"):
        v.add_argument(f"--{flag}", default=None, help="lower than the step's value (never looser)")
    r = sub.add_parser("resolve-sell", help="release a blocked own SELL on broker proof (connects; reads only)")
    r.add_argument("client_order_id")
    sub.add_parser("clear-rollback", help="clear the orders DB rollback lock (connects; reads only)")
    f = sub.add_parser("clear-entry-freeze", help="refused in this release (Stage 2: an entry-freeze clear with "
                       "broker proof)")
    f.add_argument("--proof", required=True, help="what was reconciled (kept in the alert)")
    b = sub.add_parser("clear-bracket-freeze", help="Risk ruling D: clear the durable bracket_unprotected freeze "
                       "alone on a fresh PASS of the fixed bracket check on this start (connects; reads only; "
                       "admission stays held)")
    b.add_argument("--proof", required=True, help="the independent broker readback done (kept in the audit)")
    b.add_argument("--freeze-sha256", required=True, help="sha256 of the stored freeze text (shown by status)")
    b.add_argument("--symbol", required=True, help="the readback symbol of the one open bracket")
    b.add_argument("--qty", required=True, help="the readback position and stop quantity")
    b.add_argument("--stop-price", required=True, help="the readback stop (aux) price")
    b.add_argument("--stop-perm", default=None, help="the readback stop permId (needed when its OCA echo was "
                   "never pinned, e.g. after a restart)")
    b.add_argument("--oca-digest", default=None, help="oca_digest of the readback stop's ocaType and ocaGroup "
                   "(needed with --stop-perm; the raw group string is never passed)")
    b.add_argument("--evidence", default=None, help="Risk on d57e38f: the package's canonical JSON evidence file "
                   "for a legacy detached stop (its sha256 is bound into the audit and the provenance anchor)")
    w = sub.add_parser("clear-all-writes-hold", help="Risk 30 Dec: the reviewed re-arm of an all-writes HELD "
                       "record (bot stopped; connects; reads only). Needs an independent whole-account readback "
                       "equal to this connection's read (file mode 0600); the next bot start re-proves it within 45 "
                       "minutes; new entries stay held by the durable rearm_admission freeze until "
                       "release-rearm-admission. Refuses a record with proof_started, bootstrap_burned or a "
                       "used probe; clears all_writes (and the ever-bound post_probe stamp), audited")
    w.add_argument("--proof", required=True, help="the independent broker readback done (kept in the audit)")
    w.add_argument("--interlock-sha256", required=True, help="sha256 of the write interlock file (shown by status)")
    w.add_argument("--readback", required=True, help="JSON file: positions {con_id, qty}, working orders {perm, "
                   "con_id, action, type, qty, aux, oca_digest, tif, outside_rth, parent_perm, status, remaining} "
                   "and executions {exec_id, perm, con_id, side, shares}, in write_interlock.rearm_canonical form")
    q = sub.add_parser("rehearse", help="read-only rehearsal against the real Gateway: the fixed bracket check, "
                       "the settled-cash parse and the re-arm preconditions, on a temporary copy of the orders "
                       "and fills DBs (no DB write, no broker write); PASS/FAIL per item, no ids or balances")
    q.add_argument("--readback", required=True, help="the same JSON file clear-all-writes-hold will get (the "
                   "independent client-89 readback; the rehearsal's own connection never counts as it)")
    q.add_argument("--interlock-sha256", required=True, help="sha256 of the write interlock file (shown by status)")
    q.add_argument("--stop-perm", default=None, help="as clear-bracket-freeze (an unpinned OCA echo)")
    q.add_argument("--oca-digest", default=None, help="as clear-bracket-freeze")
    q.add_argument("--evidence", default=None, help="Risk RQ1: the package's D evidence file; runs "
                   "clear-bracket-freeze's exact pre-write evaluation with nothing written (a PASS is provisional: "
                   "legacy evidence, re-proved in the real clear)")
    return p


EVIDENCE_MAX = 64 * 1024            # Risk on d57e38f: the D evidence file (canonical JSON), bytes


def _evidence_bytes(path: str | None) -> bytes | None:
    """Risk on d57e38f: the D evidence file's exact bytes (the client parses and hashes
    them): no symlink, a regular 0600 file, at most EVIDENCE_MAX bytes. Refusal = ValueError
    (fixed text, no content). None when not given."""
    import os
    import stat

    if path is None:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as e:
        raise ValueError(f"the evidence file cannot be opened ({type(e).__name__})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_size > EVIDENCE_MAX:
            raise ValueError("the evidence file is not a regular 0600 file within its size cap")
        chunks, n = [], 0
        while n <= EVIDENCE_MAX:
            b = os.read(fd, EVIDENCE_MAX + 1 - n)
            if not b:
                break
            chunks.append(b)
            n += len(b)
    except BlockingIOError:
        raise ValueError("the evidence file is unreadable (BlockingIOError)") from None
    finally:
        os.close(fd)
    raw = b"".join(chunks)
    if len(raw) > EVIDENCE_MAX:
        raise ValueError("the evidence file is not a regular 0600 file within its size cap")
    return raw


def read_readback(path: str) -> dict[str, Any]:
    """The operator's readback file: no symlink, a regular file, at most READBACK_MAX bytes,
    one JSON object. Refusal = ValueError (fixed text, no content)."""
    from stock_agent.ibkr import write_interlock as wil

    try:     # Security on b3ed837 (5): O_NONBLOCK, 0600 only, a read loop, no repeated key
        got = wil.read_private_json(path, READBACK_MAX, "the readback file")
    except FileNotFoundError:
        raise ValueError("the readback file cannot be opened (FileNotFoundError)") from None
    if not isinstance(got, dict):
        raise ValueError("the readback is not a JSON object")
    return got


def _bound_envelope(client: Any, env: Any, regime: str) -> Any:
    """Risk addendum 78a2c069 items 1-2 / Security dca98859: bind the envelope to this
    config's mode, the operator's explicit regime (equal to IBKR_EXPECTED_REGIME; no broker
    adoption), the mode's endpoint port, the keyed account fingerprint and this orders DB's
    epoch. Raises ValueError (fixed text)."""
    import os

    from stock_agent.ibkr import mode_pin
    from stock_agent.ibkr import stage2_envelope as s2e
    from stock_agent.ibkr import write_interlock as wil

    s = client.settings
    mode = mode_pin.mode_of(getattr(s, "allow_live", None))
    if mode is None:
        raise ValueError("IBKR_ALLOW_LIVE is not a strict true/false (unknown mode)")
    if regime != getattr(s, "expected_regime", None):
        raise ValueError("--regime is not the pinned IBKR_EXPECTED_REGIME")
    epoch = client.orders.get_state(wil.EPOCH_KEY)
    if not epoch:
        raise ValueError("the orders DB has no bootstrap epoch")
    lock = wil.interlock_path(client.orders)
    data_dir = os.path.realpath(str(lock.parent)) if lock is not None else None
    fp = mode_pin.expected_fp(s, data_dir)
    return s2e.bind(env, account_mode=mode, account_regime=regime, endpoint_port=s.port, account_fp=fp,
                    epoch_id=epoch)


def _ticket(args: argparse.Namespace, account: str) -> dict[str, Any]:
    """The P1 probe ticket: no order ref (the bot mints and binds it when it consumes the
    ticket). Strings only; the store's approve_probe validates every field and the window."""
    from datetime import date

    if entry_fence.session_hours(date.fromisoformat(args.session)) is None:
        raise ValueError(f"the probe ticket session {args.session} is not a NY trading day")
    return dict(account=account, symbol=args.symbol.strip().upper(), con_id=str(args.con_id).strip(),
                primary_exchange=args.primary_exchange, side="BUY", qty="1", order_type="LMT",
                limit=str(args.limit).strip(), max_cost=str(args.max_cost).strip(), tif="DAY", outside_rth="false",
                session=args.session, not_after=str(args.not_after).strip())


def _read_only_store(path: Path, *, immutable_without_sidecars: bool = False) -> Any:
    """The bot's SqliteOrderStore class over a read-only connection: its read methods
    only (fence row, high-water check, intents); any write raises at sqlite. The
    connection is the store's own _Conn class, so the witness config can be attached.

    ``immutable_without_sidecars`` (the rehearsal's witness read only; lead ruling 31 Dec):
    when NEITHER ``-wal`` nor ``-shm`` exists (lstat), sqlite's ``immutable=1`` is added, so
    the read creates no file (there is no WAL content to miss, and agent.lock keeps the
    writer stopped). When either exists, the plain ``mode=ro`` open is used, which reads
    the WAL. Invariant: no existing non-sidecar file changes; no new file appears when
    neither or both sidecars exist. With exactly one, sqlite may create the missing partner
    (an existing ``-shm`` may also be updated in place)."""
    import os
    import sqlite3
    import threading

    from stock_agent.ibkr.orders_store import BUSY_TIMEOUT_S, SqliteOrderStore, _Conn

    uri = f"{path.resolve().as_uri()}?mode=ro"
    if immutable_without_sidecars and not any(os.path.lexists(str(path) + s) for s in ("-wal", "-shm")):
        uri += "&immutable=1"
    store = SqliteOrderStore.__new__(SqliteOrderStore)
    store.persistent = True
    store._hw = Path(str(path) + ".hw")
    store._db = sqlite3.connect(uri, uri=True, check_same_thread=False,
                                isolation_level=None, timeout=BUSY_TIMEOUT_S, factory=_Conn)
    store._lock = threading.Lock()
    return store


REHEARSE_COPY = (ORDER_DB, "ibkr_fills.sqlite3")        # each with its sidecars (name prefix)


def _no_ids(text: Any) -> str:
    """Rehearsal output: fixed text with every digit run masked (no id, no balance)."""
    import re

    return re.sub(r"[0-9]+", "#", _wil.operator_safe(str(text or ""), 160)).strip()


def _build_rehearse_client(config: Any, store: Any, fills: Any) -> Any:  # pragma: no cover - production wiring
    from stock_agent.broker_factory import make_broker
    from stock_agent.ibkr.ib_api import make_ib

    return make_broker(config, ib=guard(make_ib()), order_store=store, fill_journal=fills)


def _rehearse_locked(data: Path, args: argparse.Namespace, config: Any, out: Any,
                     factory: Callable[[Any, Any, Any], Any] | None = None) -> int:
    """Security on b3ed837 (4): the whole rehearsal runs with the log redactor installed."""
    with _Scrubbing(Redactor(config=config)):
        return _rehearse_scrubbed(data, args, config, out, factory)


def _rehearse_scrubbed(data: Path, args: argparse.Namespace, config: Any, out: Any,
                       factory: Callable[[Any, Any, Any], Any] | None = None) -> int:
    """Under agent.lock (the bot is stopped): the read-only rehearsal (Risk 30 Dec). The real
    orders DB is opened read-only (sqlite mode=ro; immutable=1 when neither -wal nor -shm
    exists) for the rollback-witness check only: no existing non-sidecar file changes, and no
    new file appears when neither or both sidecars exist (with exactly one, sqlite may create
    the missing partner; an existing -shm may be updated in place; see _read_only_store).
    The connecting checks run on a private temporary copy of the orders and fills DBs with
    their sidecars, deleted at the end, so none of their writes reach DATA_DIR. Every broker write is
    refused at the IB and socket level (guard). Prints PASS / FAIL per item, digits masked.
    Exit 0 = every item PASS; 1 = a FAIL; 3 = a precondition."""
    import shutil
    import tempfile

    from stock_agent.ibkr import stage2_witness
    from stock_agent.ibkr import write_interlock as wil

    items: list[dict[str, str]] = []

    def item(name: str, why: str | None) -> None:
        row = {"item": name, "result": "PASS" if why is None else "FAIL"}
        if why is not None:
            row["why"] = _no_ids(why)
        items.append(row)

    ipath = data / (ORDER_DB + ".write-interlock")
    rec, rwhy = wil.read_record(ipath)
    item("write interlock is a readable all-writes HELD record",
         None if isinstance(rec, dict) and rec.get("state") == wil.HELD and wil.all_writes_held(rec)
         else (rwhy or f"state {rec.get('state') if isinstance(rec, dict) else 'unreadable'}"))
    # Risk on b3ed837 (4): the production checks of clear-all-writes-hold, exactly
    want_sha = str(getattr(args, "interlock_sha256", None) or "").strip().lower()
    try:
        have_sha = wil.file_sha256(ipath)
    except OSError as e:
        have_sha = f"unreadable ({type(e).__name__})"
    item("write interlock is the record the operator reviewed (sha256)",
         None if want_sha and have_sha == want_sha else "no --interlock-sha256, or the file differs")
    audit, awhy = wil.read_rearm_audit(ipath)
    item("no unfinished re-arm audit", awhy if awhy is not None else (
        "an earlier re-arm did not finish" if any(r.get("state") not in wil.REARM_AUDIT_DONE for r in audit) else None))
    try:
        ro = _read_only_store(data / ORDER_DB, immutable_without_sidecars=True)
        try:
            stage2_witness.attach(ro, config)
            witness = ro.s2_rollback_witness_intact()
        finally:
            ro._db.close()
    except Exception as e:  # noqa: BLE001 - unreadable = FAIL
        witness = f"the real orders DB could not be read ({type(e).__name__})"
    item("rollback witness intact on the real orders DB", witness)
    readback = canon = evidence = None
    if getattr(args, "readback", None) is None:
        item("readback file", "no independent readback file (--readback is required)")
    else:
        try:
            raw_rb = read_readback(args.readback)
            readback, canon = wil.rearm_digest(raw_rb), wil.rearm_canonical(raw_rb)
        except ValueError as e:
            readback = None
            item("readback file", str(e))
    if getattr(args, "evidence", None) is not None:
        try:
            evidence = _evidence_bytes(args.evidence)
        except ValueError as e:
            item("D evidence file", str(e))
    # Security on b3ed837 (4): no connection at all (not even read-only, with the engine's
    # client id) unless the record is the reviewed all-writes HELD one and a readback is given
    gate = ("write interlock is a readable all-writes HELD record",
            "write interlock is the record the operator reviewed (sha256)", "no unfinished re-arm audit", "readback file",
            "D evidence file")
    if any(r["item"] in gate and r["result"] == "FAIL" for r in items) or readback is None:
        item("rehearsal connected", "not run: a precondition above failed (nothing connected)")
        return _rehearse_print(items, out, False)
    tmp = Path(tempfile.mkdtemp(prefix="ibkr-rehearse-"))
    try:
        for src in sorted(data.iterdir()):
            if not any(src.name.startswith(n) for n in REHEARSE_COPY) or src.is_symlink():
                continue
            if src.is_dir():
                shutil.copytree(src, tmp / src.name, symlinks=True)
            elif src.is_file():
                shutil.copy2(src, tmp / src.name)
        code = asyncio.run(_rehearse_connected(tmp, args, config, factory or _build_rehearse_client, witness,
                                               readback, item, data=data, canon=canon, evidence=evidence))
    except Exception as e:  # noqa: BLE001 - a FAIL, never a write
        item("rehearsal ran to the end", f"{type(e).__name__}")
        code = 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    # PASS needs the independent readback compared and equal (never this connection's own read)
    ok = code == 0 and all(r["result"] == "PASS" for r in items) and any(
        r["item"] == "re-arm: inventory equals the readback file" and r["result"] == "PASS" for r in items)
    return _rehearse_print(items, out, ok, provisional=evidence is not None)


REHEARSE_PROVISIONAL = "PASS provisional: legacy evidence, re-proved in the real clear"


def _rehearse_print(items: list[dict[str, str]], out: Any, ok: bool, *, provisional: bool = False) -> int:
    """Risk RQ1: with --evidence every PASS is provisional (in memory only, consumable by
    nothing: re-arm, start and release read only the durable anchor and audit)."""
    for r in items:
        res = REHEARSE_PROVISIONAL if provisional and r["result"] == "PASS" else r["result"]
        print(f"{res}  {r['item']}" + (f"  ({r['why']})" if "why" in r else ""), file=out)
    body = {"ok": ok, "action": "rehearse", "items": items, "writes": "none (temporary copy deleted)"}
    if provisional:
        body["provisional"] = REHEARSE_PROVISIONAL
    print(json.dumps(body, sort_keys=True), file=out)
    return 0 if ok else 1


async def _rehearse_connected(tmp: Path, args: argparse.Namespace, config: Any, factory: Callable[..., Any],
                              witness: str | None, readback: str | None, item: Callable[[str, str | None], None],
                              *, data: Path, canon: Any = None, evidence: bytes | None = None) -> int:
    from stock_agent.ibkr import settled_usd as su
    from stock_agent.ibkr import write_interlock as wil
    from stock_agent.ibkr.fills import FillJournal
    from stock_agent.ibkr.orders_store import SqliteOrderStore

    store = SqliteOrderStore(tmp / ORDER_DB)
    # never the real witness file on the copy (a binding mismatch would stamp it sticky): no
    # witness configuration at all; the intact check carries the real DB's read-only result
    store.s2_witness = None
    store.s2_rollback_witness_intact = lambda: witness          # type: ignore[method-assign]
    fills = FillJournal(tmp / "ibkr_fills.sqlite3")
    client = factory(config, store, fills)
    client.session.alert = lambda *a, **k: None                  # a rehearsal pages nobody
    try:
        if evidence is not None and (why := client.d_evidence_slot(evidence)) is not None:
            item("D evidence file", why)                            # parsed before the start (D's own order)
            return 1
        try:
            await client._started()
            client.session.require_read("rehearse")
            item("connected and reconciled (read only)", None)
        except Exception as e:  # noqa: BLE001
            item("connected and reconciled (read only)", f"{type(e).__name__}: {e}")
            return 1
        groups = list(store.bracket_groups(open_only=True))
        try:
            read = await client._bracket_read()
            if not groups:
                item("fixed bracket check", "no open bracket group in the orders DB")
            for n, g in enumerate(groups, 1):
                if not g.get("oca_seen") and args.stop_perm is not None and args.oca_digest is not None:
                    if int(args.stop_perm) != int(g.get("stop_perm") or 0):
                        item(f"fixed bracket check, group {n}: readback stop permId", "differs from the orders DB")
                        continue
                    # Risk 9 (31 Dec): a provisional pin, verified on this read, never persisted
                    if (r := client._first_pin(g, _bracket_group(g), read[0], sent_here=False,
                                               expect=args.oca_digest, persist=False)) is not None:
                        item(f"fixed bracket check, group {n}: OCA pin from the readback", r)
                        continue
                p, why = await client._group_protection(
                    g, read=read, oca=args.oca_digest if not g.get("oca_seen") and args.stop_perm is not None else None)
                item(f"fixed bracket check, group {n} ({g.get('symbol')})",
                     None if p.value == "protected" else f"{p.value}: {why}")
        except Exception as e:  # noqa: BLE001
            item("fixed bracket check", f"{type(e).__name__}")
        try:
            _rows, _summary_, sent_at, read2 = await client._account_bundle()
            sp = client.spend_proof(sent_at, read2)
            state = getattr(sp, "state", None)
            item("settled-cash parse (spend proof)", None if state == su.PROVEN else f"{state}: {getattr(sp, 'reason', '')}")
        except Exception as e:  # noqa: BLE001
            item("settled-cash parse (spend proof)", f"{type(e).__name__}")
        try:
            item("re-arm: orders store and witness", client._store_gap())
            fsha, fwhy = wil.freeze_state(wil.freeze_path(store))
            item("re-arm: entry freezes readable, no unfinished freeze-clear audit", fwhy if fsha is None or fwhy
                 else None)
            inv, read3, iwhy = await client.rearm_inventory()
            item("re-arm: one canonical whole-account inventory", iwhy)
            if inv is not None:
                item("re-arm: inventory equals the readback file",
                     "no independent readback file" if readback is None
                     else None if wil.rearm_digest(inv) == readback else "the digests differ")
                item("re-arm: every position a pinned PROTECTED bracket, no other working order",
                     await client._rearm_gaps(inv, read3, provisional=True))
            # Security / lead on c30a336 (R7): the store is the temporary copy, so the data dir
            # compared with the held record's binding is the REAL one (every other key as is)
            bind = {**client._rearm_binding(), "data_dir": os.path.realpath(str(data))}
            item("re-arm: build, account, endpoint and epoch known and the held record's",
                 client.rearm_binding_gap(bind, wil.read_record(tmp / (ORDER_DB + ".write-interlock"))[0]))
        except Exception as e:  # noqa: BLE001
            item("re-arm preconditions", f"{type(e).__name__}")
        if evidence is not None:     # Risk RQ1: last (it clears the evidence slot), nothing written
            try:
                item("clear-bracket-freeze pre-write evaluation (provisional, nothing written)",
                     await _rehearse_d(client, store, args, canon, evidence))
            except Exception as e:  # noqa: BLE001
                item("clear-bracket-freeze pre-write evaluation (provisional, nothing written)", type(e).__name__)
        return 0
    finally:
        client._d_legacy = None                                      # lead LR2: never beyond this call
        try:
            await client.close()
        except Exception:  # noqa: BLE001 - shutdown only
            pass
        for h in (store, fills):
            try:
                h.close()
            except Exception:  # noqa: BLE001
                pass


async def _rehearse_d(client: Any, store: Any, args: argparse.Namespace, canon: Any, evidence: bytes) -> str | None:
    """Risk RQ1: D's exact pre-write evaluation. The quantity and stop price come from the
    independent readback file (the one position on the group's contract, the one working
    order with the stop's permId), the freeze hash from the evidence (D compares it with the
    stored text); --stop-perm / --oca-digest as for clear-bracket-freeze."""
    groups = list(store.bracket_groups(open_only=True))
    if len(groups) != 1:
        return "not exactly one open bracket group"
    g = groups[0]
    perm = int(args.stop_perm) if args.stop_perm is not None else int(g.get("stop_perm") or 0)
    pos = [p for p in (canon or {}).get("positions", []) if p.get("con_id") == g["con_id"]]
    stops = [o for o in (canon or {}).get("orders", []) if o.get("perm") == perm]
    if len(pos) != 1 or len(stops) != 1:
        return "the readback file has no single position and stop for the group"
    try:
        fsha = json.loads(evidence)["freeze_sha256"]
    except Exception:  # noqa: BLE001 - the evaluator names the malformed file
        fsha = ""
    return await client.rehearse_bracket_freeze(freeze_sha256=fsha, symbol=g["symbol"], qty=pos[0]["qty"],
                                                stop_price=stops[0]["aux"], stop_perm=args.stop_perm,
                                                oca_digest=args.oca_digest, evidence=evidence)


def _bracket_group(g: dict[str, Any]) -> Any:
    from stock_agent.ibkr import bracket

    return bracket.BracketGroup.from_row(g)


def _status(path: Path, settings: Any) -> dict[str, Any]:
    from stock_agent.ibkr import entry_fence

    orders = _read_only_store(path)
    try:
        try:
            # the first (unlocked) check of fence_rollback; its locked re-check needs a write
            rolled = orders._rollback_reason(orders._db)
        except Exception as e:  # noqa: BLE001 - reported, not raised
            rolled = f"high-water check failed ({type(e).__name__})"
        st = orders._fence_row(orders._db)
        if rolled:
            st.update(stage=1, ticket=None)      # as fence_state: a rolled-back DB is stage 1, no ticket
        return {"durable": st, "config_stage": settings.entry_stage, "stage_cap": entry_fence.STAGE_CAP,
                "effective_stage": entry_fence.effective_stage(st, settings.entry_stage),
                "rollback": rolled, "ticket_rev": st.get("ticket_rev"),
                # as store.probe_record(): a rolled-back DB proves no probe (durable.probe stays for audit)
                "probe_record": None if rolled else st.get("probe"),
                "open_entry_intents": sorted(orders.open_intents()),
                "write_interlock": _interlock_status(orders),
                "open_sell_intents": {ref: {"symbol": sym, "qty": q, "con_id": con}
                                      for ref, (sym, q, con) in orders.open_sell_intents().items()}}
    finally:
        orders.close()


def _interlock_status(store: Any) -> dict[str, Any]:
    from stock_agent.ibkr import write_interlock as wil

    state, why = wil.read_state(wil.interlock_path(store))
    try:
        import hashlib

        # Risk ruling D: each key with the sha256 of its stored text (clear-bracket-freeze compares it)
        raw = wil.read_freezes(wil.freeze_path(store))
        frozen: Any = sorted(raw)
        digests: Any = {k: hashlib.sha256(v.encode("utf-8")).hexdigest() for k, v in sorted(raw.items())}
    except Exception as e:  # noqa: BLE001 - reported
        frozen = digests = f"unreadable ({type(e).__name__})"
    audit, awhy = wil.read_freeze_audit(wil.freeze_path(store))
    pending: Any = (f"unreadable ({awhy})" if awhy is not None else
                    [{"key": r.get("key"), "state": r.get("state"), "freeze_sha256": r.get("freeze_sha256")}
                     for r in audit if r.get("state") not in wil.FREEZE_AUDIT_DONE])
    ipath = wil.interlock_path(store)
    try:
        isha: Any = wil.file_sha256(ipath) if ipath is not None else None
    except Exception as e:  # noqa: BLE001 - reported
        isha = f"unreadable ({type(e).__name__})"
    ra, rwhy = wil.read_rearm_audit(ipath) if ipath is not None else ([], None)
    rearm: Any = (f"unreadable ({rwhy})" if rwhy is not None else
                  [{"state": r.get("state"), "at": r.get("at")} for r in ra if r.get("state") not in wil.REARM_AUDIT_DONE])
    return {"state": state, "held": why, "entry_freezes": frozen, "entry_freeze_sha256": digests,
            "entry_freeze_clears_unfinished": pending, "interlock_sha256": isha, "rearm_unfinished": rearm}


def _offline_refusal(client: Any, action: str) -> None:
    """Security S-E1 (lead: every offline verb): refuse while the write interlock reports a
    hold reason or carries an interrupted start proof (proof_started)."""
    from stock_agent.ibkr import write_interlock as wil

    path = wil.interlock_path(client.orders)
    if path is None:
        raise Precondition(f"{action} refused: no persistent orders DB")
    rec = wil.read_record(path)[0]
    if rec is not None and rec.get("proof_started") is not None:
        raise Precondition(f"{action} refused: proof_started: an earlier start proof began at "
                           f"{rec.get('proof_started')} and never finished (unfinished, hard stop); nothing changed")
    state, why = wil.read_state(path)
    if why is not None or rec is None:
        raise Precondition(f"{action} refused: the write interlock is {state or 'held'} ({why}); nothing changed")


async def _act(client: Any, args: argparse.Namespace, by: str, account: str,
               say: Callable[..., None] = lambda *a, **k: None) -> tuple[int, Any]:
    if args.action in OFFLINE:
        try:
            _offline_refusal(client, args.action)
        except Precondition as e:
            if args.action == "clear-entry-freeze":       # it always refuses; the interlock reason leads
                raise Precondition(f"{e}; clear-entry-freeze is not available in this release") from None
            raise
    if args.action == "approve-probe":
        from stock_agent.ibkr import write_interlock as wil

        path = wil.interlock_path(client.orders)
        state, why = wil.read_state(path) if path is not None else (None, "no persistent orders DB")
        rec = wil.read_record(path)[0] if path is not None else None
        if state != wil.CLEAN or why is not None or rec is None or rec.get("proof_started") is not None:
            raise Precondition(f"approve-probe refused: the write interlock is {state or 'held'} ({why}); the "
                               "bootstrap must be cleared and re-proved by a first start first")
        from datetime import datetime, timezone

        # lead/risk (d): the ticket is bound to this bootstrap epoch; a CLEAN record without
        # an intact, unexpired clear provenance of a complete init epoch takes no ticket
        bad = wil.provenance_expired(rec, datetime.now(timezone.utc))
        if not (isinstance(rec.get("epoch_id"), str) and rec.get("init_complete") is True):
            bad = "the record carries no complete init-orders-db epoch"
        if bad:
            raise Precondition(f"approve-probe refused: {bad}; the probe ticket binds to an unexpired bootstrap epoch")
        got = await client.entry_stage_action(by=by, approve_probe=_ticket(args, account))
        st = client.orders.fence_state()
        # bound only by CAS on the same CLEAN record; if this fails the ticket is unbound and
        # every later start HOLDs (never-admitted check), nothing is sent
        wil.cas(path, rec["nonce"], wil.CLEAN, expect=wil.CLEAN,
                bound_ticket={"rev": st.get("ticket_rev"), "sha256": wil.ticket_sha256(st.get("ticket")),
                              "epoch_id": rec["epoch_id"]})
        return 0, got
    if args.action == "declare-resubmit-off":
        return 0, await client.entry_stage_action(by=by, resubmit_off=True)
    if args.action == "revoke-probe":
        return 0, await client.entry_stage_action(by=by, revoke_probe=True)
    if args.action == "reset-cumulative":
        return 0, await client.entry_stage_action(by=by, reset_cumulative=True)
    if args.action == "set-envelope":
        from stock_agent.ibkr import stage2_envelope as s2e

        lower = {k: getattr(args, k) for k in ("max_order_usd", "max_day_usd", "max_gross_pct", "max_gross_usd",
                                              "max_symbols", "loss_pct", "loss_usd", "first_entry_usd",
                                              "exit_margin_pct")}
        try:
            env = s2e.to_dict(_bound_envelope(client, s2e.for_step(args.step, **lower), args.regime))
        except ValueError as e:
            raise Precondition(f"set-envelope refused: {e}; nothing changed") from None
        before = s2e.digest(client.orders.fence_state().get("envelope"))
        await client.entry_stage_action(by=by, envelope=env)
        back = client.orders.fence_state().get("envelope")      # read-back from the durable row
        if back != env:
            raise Precondition("set-envelope: the read-back envelope differs from the one written")
        return 0, {"envelope": back, "before_sha256": before, "after_sha256": s2e.digest(back)}
    if args.action == "set-stage":
        if args.stage == 2:
            from stock_agent.ibkr import write_interlock as wil

            path = wil.interlock_path(client.orders)
            state, why = wil.read_state(path) if path is not None else (None, "no persistent orders DB")
            rec = wil.read_record(path)[0] if path is not None else None
            if state != wil.CLEAN or why is not None or rec is None or rec.get("proof_started") is not None:
                raise Precondition(f"set-stage 2 refused: the write interlock is {state or 'held'} ({why}); "
                                   "nothing changed")
        return 0, await client.entry_stage_action(by=by, set_stage=args.stage)
    if args.action == "resolve-sell":
        ok = await client.resolve_sell(args.client_order_id, by=by)
        return (0 if ok else 1), {"client_order_id": args.client_order_id, "proven": ok}
    if args.action == "clear-rollback":
        return 0, await client.entry_stage_action(by=by, clear_rollback=True)
    if args.action == "clear-entry-freeze":
        return 0, client.clear_entry_freeze(by=by, proof=args.proof)
    if args.action == "clear-bracket-freeze":
        return 0, await client.clear_bracket_freeze(by=by, proof=args.proof, freeze_sha256=args.freeze_sha256,
                                                    symbol=args.symbol, qty=args.qty, stop_price=args.stop_price,
                                                    stop_perm=args.stop_perm, oca_digest=args.oca_digest,
                                                    evidence=_evidence_bytes(args.evidence))
    if args.action == "clear-all-writes-hold":
        return 0, await client.clear_all_writes_hold(by=by, proof=args.proof, interlock_sha256=args.interlock_sha256,
                                                     readback=read_readback(args.readback))
    raise ValueError(f"unknown action {args.action}")  # pragma: no cover - argparse choices


def _summary(action: str, args: argparse.Namespace, result: Any) -> str | None:
    """The one alert/print line of a successful state-changing action (None: read only)."""
    st = result if isinstance(result, dict) else {}
    if action == "approve-probe":
        t = st.get("ticket") or {}
        return (f"stage 1 probe ticket stored: BUY 1 {t.get('symbol')} (conId {t.get('con_id')}, "
                f"{t.get('primary_exchange')}) LMT <= {t.get('limit')}, all-in <= {t.get('max_cost')} USD, DAY, "
                f"RTH only, session {t.get('session')}, not after {t.get('not_after')}; the running bot sends it")
    if action == "declare-resubmit-off":
        return (f"Gateway order resubmission declared OFF for probe ticket revision {st.get('resubmit_off')} "
                "(a new or revoked ticket needs a new declaration)")
    if action == "revoke-probe":
        return "stage 1 probe ticket revoked"
    if action == "reset-cumulative":
        return f"cumulative entry budget reset (cumulative now {st.get('cum_usd')} USD)"
    if action == "set-stage":
        return f"durable entry stage set to {st.get('stage')} (an unused probe ticket is revoked)"
    if action == "set-envelope":
        e = st.get("envelope") or {}
        return (f"Stage 2 envelope set to step {e.get('step')}: {e.get('max_order_usd')} USD per order, "
                f"{e.get('max_day_usd')} USD per day, gross <= {e.get('max_gross_pct')} x equity and "
                f"{e.get('max_gross_usd')} USD, {e.get('max_symbols')} symbols, loss latch {e.get('loss_pct')} / "
                f"{e.get('loss_usd')} USD, first entry {e.get('first_entry_usd')} USD "
                f"(sha256 {st.get('before_sha256')} -> {st.get('after_sha256')})")
    if action == "resolve-sell":
        return f"own SELL {args.client_order_id} released on broker proof"
    if action == "clear-rollback":
        return f"orders DB rollback lock cleared (stage now {st.get('stage')}; budget reset is a separate step)"
    if action == "clear-bracket-freeze":
        # Security on 259f76c (2): only the scrubbed proof is paged (as the audit keeps it)
        return (f"bracket freeze cleared on broker proof ({st.get('symbol')}); new entries stay held; "
                f"proof: {_wil.operator_safe(str(args.proof), 200).strip()}")
    if action == "clear-all-writes-hold":
        return ("all-writes hold re-armed on broker proof (single-use, 45 minutes): the next start must re-prove "
                "the same inventory; new entries stay held; "
                f"proof: {_wil.operator_safe(str(args.proof), 200).strip()}")
    if action == "clear-entry-freeze":
        return (f"entry freezes cleared ({', '.join(st.get('cleared') or []) or 'none'}); "
                f"proof: {_wil.operator_safe(str(args.proof), 200).strip()}")
    return None  # pragma: no cover


def _load_config() -> Any:  # pragma: no cover - production wiring
    from stock_agent.config import Config, load_settings

    return Config.from_settings(load_settings(load_dotenv_file=True))


def _build_client(config: Any) -> Any:  # pragma: no cover - production wiring (needs ib_async)
    from stock_agent.broker_factory import make_broker
    from stock_agent.ibkr.ib_api import make_ib

    return make_broker(config, ib=guard(make_ib()))


def _build_settings(config: Any) -> Any:  # pragma: no cover - production wiring
    from stock_agent.ibkr.session import IbkrSettings      # security S-E3: the class _status reads

    return IbkrSettings.from_config(config)


def _build_alerts(config: Any) -> Any:  # pragma: no cover - production wiring
    from stock_agent.alerts import AlertService

    return AlertService(config)


def main(argv: list[str] | None = None, *, config: Any = None,
         client_factory: Callable[[Any], Any] | None = None,
         alert_factory: Callable[[Any], Any] | None = None,
         settings_factory: Callable[[Any], Any] | None = None, out: Any = None,
         rehearse_factory: Callable[[Any, Any, Any], Any] | None = None) -> int:
    out = out or sys.stdout
    try:
        args = _parser().parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    by = str(args.by or "").strip()
    if not by:
        print(json.dumps({"ok": False, "error": "--by needs an operator name"}), file=out)
        return 2
    try:
        config = config if config is not None else _load_config()
        from stock_agent.broker_factory import broker_name

        if broker_name(config) != "ibkr":
            raise Precondition("BROKER is not ibkr")
        data = Path(config.DATA_DIR)
        if args.action == "hold-all-writes":       # never agent.lock: it holds a RUNNING bot
            return _hold_all_writes(data, by, str(args.reason or ""), config, alert_factory or _build_alerts, out)
        if args.action in ("lock-entries", "release-entries"):    # Stage 2 item 8: never agent.lock
            return _entry_lock_verb(args.action, data, by, str(args.reason or ""), config, out)
        if args.action in ("confirm-first-entry", "first-entry-status"):     # item 4 d: never agent.lock
            return _first_confirm_verb(args, data, by, config, out)
        if args.action in ("release-rearm-admission", "rearm-release-status"):   # never agent.lock
            return _rearm_release_verb(args, data, by, config, out)
        if args.action == "init-orders-db":
            if found := [n for n in INIT_REFUSES if (data / n).exists()]:
                raise Precondition(f"init-orders-db is for a new empty data dir only; found {', '.join(found)}")
        elif not (data / ORDER_DB).is_file():
            raise Precondition(f"no {ORDER_DB} in DATA_DIR: refusing (an empty data directory looks like a "
                               "fresh install; see the restore rules)")
        lock = (data / LOCK_FILE).open("a")
    except (Precondition, ValueError) as e:      # SettingsError is a ValueError
        return _fail(config, e, out)
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"ok": False, "error": "the stock-agent lock is held: stop the bot first"}), file=out)
            return 3
        if args.action == "init-orders-db":
            return _init_locked(data, by, config, alert_factory or _build_alerts, out)
        if args.action == "rehearse":
            return _rehearse_locked(data, args, config, out, rehearse_factory)
        if args.action == "provision-stage2-witness":
            return _provision_witness_locked(data, by, config, out)
        if args.action == "status":
            try:
                settings = (settings_factory or _build_settings)(config)
            except Exception as e:  # noqa: BLE001 - precondition, redacted
                return _fail(config, e, out)
            return _status_locked(data / ORDER_DB, settings, config, out)
        return _locked(args, by, config, client_factory or _build_client, alert_factory or _build_alerts, out)


def _init_locked(data: Path, by: str, config: Any, alert_factory: Callable[[Any], Any], out: Any) -> int:
    """Under agent.lock: re-check (nothing appeared), write the interlock BOOTSTRAP (held),
    then create the orders DB with the bot's own store class; one audited alert, flushed."""
    from datetime import datetime, timezone

    from stock_agent.ibkr import write_interlock as wil
    from stock_agent.ibkr.orders_store import SqliteOrderStore

    with _Scrubbing(Redactor(config=config)) as red:
        if found := [n for n in INIT_REFUSES if (data / n).exists()]:
            return _fail(config, Precondition(f"init-orders-db is for a new empty data dir only; found "
                                              f"{', '.join(found)}"), out, red)
        try:
            alerts = alert_factory(config)
            # held FIRST: a crash before the DB exists leaves BOOTSTRAP; after it, BOOTSTRAP too.
            # Risk (2): the epoch identity goes into the record and the new DB, and init is
            # complete only when the last CAS lands; an incomplete init is never clearable.
            import secrets as _secrets

            ipath = data / (ORDER_DB + ".write-interlock")
            epoch = _secrets.token_hex(8)
            rec0 = wil.write_state(ipath, wil.BOOTSTRAP, by=by, epoch_id=epoch, init_complete=False)
            store = SqliteOrderStore(data / ORDER_DB)
            try:
                store.put_state(wil.EPOCH_KEY, epoch, at=datetime.now(timezone.utc))
                state = store.fence_state()
            finally:
                store.close()
            wil.cas(ipath, rec0["nonce"], wil.BOOTSTRAP, expect=wil.BOOTSTRAP, by=by, init_complete=True)
        except Exception as e:  # noqa: BLE001 - reported, exit 1
            print(json.dumps({"ok": False, "action": "init-orders-db", "error": red.text(f"{type(e).__name__}: {e}")}),
                  file=out)
            return 1
        line = f"IBKR operator ({by}): new empty IBKR orders DB created (stage {state.get('stage')}, no ticket); " \
               "write interlock held (bootstrap_unproven) until the dress rehearsal --clear-bootstrap and a first start"
        alerts.alert("warning", "IBKR operator action", red.text(line),
                     key=f"ibkr-operator:init-orders-db:{datetime.now(timezone.utc).isoformat()}", mirror_telegram=True)

        async def flush() -> None:
            try:
                await alerts.flush()
            except Exception as e:  # noqa: BLE001 - stays in the outbox for the bot
                logger.warning("IBKR operator alert flush failed (%s); queued in the outbox", type(e).__name__)
            for name in ("discord", "telegram"):         # flush opened their HTTP clients
                closer = getattr(getattr(alerts, name, None), "close", None)
                if closer is not None:
                    try:
                        await closer()
                    except Exception:  # noqa: BLE001 - shutdown only
                        pass
        asyncio.run(flush())
        print(json.dumps(red.value({"ok": True, "action": "init-orders-db", "alert": line,
                                    "result": {"stage": state.get("stage"), "ticket": state.get("ticket"),
                                               "write_interlock": wil.BOOTSTRAP}}), sort_keys=True), file=out)
        return 0


def _provision_witness_locked(data: Path, by: str, config: Any, out: Any) -> int:
    """Under agent.lock (the bot is stopped): create the Stage 2 rollback witness for a
    genuinely fresh epoch (stage2_witness.provision: exclusive link, refuses an existing
    witness, any Stage 2 row or hold, no epoch, no well-formed envelope account fingerprint
    (set-envelope first; no key and no raw account here), a path inside DATA_DIR
    or the checkout). Exit 0 = created and read back; 4 = refused; 1 = failed."""
    from datetime import datetime, timezone

    from stock_agent.ibkr import stage2_witness
    from stock_agent.ibkr.orders_store import SqliteOrderStore

    cfg = stage2_witness.from_config(config)
    store = SqliteOrderStore(data / ORDER_DB)
    try:
        def put_salt(salt: str) -> None:
            store.put_state(stage2_witness.SALT_KEY, salt, at=datetime.now(timezone.utc))
        got = stage2_witness.provision(store._db, cfg, by=by, put_salt=put_salt)
    except stage2_witness.WitnessError as e:
        print(json.dumps({"ok": False, "action": "provision-stage2-witness", "error": str(e)}), file=out)
        return 4
    except Exception as e:  # noqa: BLE001 - fixed category only (no path, digest or account)
        print(json.dumps({"ok": False, "action": "provision-stage2-witness", "error": type(e).__name__}), file=out)
        return 1
    finally:
        store.close()
    print(json.dumps({"ok": True, "action": "provision-stage2-witness", "provisioned_at": got["provisioned_at"]},
                     sort_keys=True), file=out)
    return 0


def _entry_lock_verb(action: str, data: Path, by: str, reason: str, config: Any, out: Any) -> int:
    """Stage 2 item 8: set or release the durable operator entry lock (entry_lock). Exit 0
    only after the readback agrees; 2 usage; 4 = not verified (treat entries as locked)."""
    from stock_agent.ibkr import entry_lock

    with _Scrubbing(Redactor(config=config)) as red:
        if not reason.strip():
            print(json.dumps({"ok": False, "action": action, "error": "--reason is required"}), file=out)
            return 2
        if not (data / ORDER_DB).is_file():
            print(json.dumps({"ok": False, "action": action, "error": f"no {ORDER_DB} in DATA_DIR"}), file=out)
            return 3
        path = entry_lock.path_for_db(data / ORDER_DB)
        try:
            fn = entry_lock.lock if action == "lock-entries" else entry_lock.release
            got = fn(path, by=red.text(by), reason_text=red.text(reason))
        except Exception as e:  # noqa: BLE001 - not verified
            print(json.dumps(red.value({"ok": False, "action": action, "unsafe": True,
                                        "error": f"{type(e).__name__}: not verified"})), file=out)
            return 4
        print(json.dumps(red.value({"ok": True, "action": action, "result": got})), file=out)
        return 0


def _first_confirm_verb(args: Any, data: Path, by: str, config: Any, out: Any) -> int:
    """Stage 2 item 4 d (lead ruling 28 Dec, option B): write the first-entry confirm REQUEST
    the running bot evaluates with its own broker read, or read the request and result. No
    client, no connect, no agent.lock, no SQLite. Exit 0 = recorded (NOT discharged) / read;
    1 = an unexpired request is already pending (nothing changed); 2 = usage (bad ref or
    day, no session left); 3 = no orders DB; 4 = not verified (assume nothing recorded)."""
    from datetime import date

    from stock_agent.ibkr import first_confirm

    action = args.action
    with _Scrubbing(Redactor(config=config)) as red:
        if not (data / ORDER_DB).is_file():
            print(json.dumps({"ok": False, "action": action, "error": f"no {ORDER_DB} in DATA_DIR"}), file=out)
            return 3
        db = data / ORDER_DB
        if action == "first-entry-status":
            try:
                got = first_confirm.status(db)
            except Exception as e:  # noqa: BLE001
                print(json.dumps({"ok": False, "action": action, "error": f"{type(e).__name__}: unreadable"}),
                      file=out)
                return 4
            print(json.dumps(red.value({"ok": True, "action": action, **got}), sort_keys=True), file=out)
            return 0
        try:
            day = date.fromisoformat(str(args.ny_day))
            got = first_confirm.request(db, ref=str(args.ref), ny_day=day, by=red.text(by))
        except first_confirm.Pending as e:
            print(json.dumps(red.value({"ok": False, "action": action, "error": f"refused: {e}; nothing changed"})),
                  file=out)
            return 1
        except ValueError as e:
            print(json.dumps(red.value({"ok": False, "action": action, "error": str(e)})), file=out)
            return 2
        except Exception as e:  # noqa: BLE001 - not verified
            print(json.dumps(red.value({"ok": False, "action": action, "unsafe": True,
                                        "error": f"{type(e).__name__}: not verified (assume nothing recorded)"})),
                  file=out)
            return 4
        print(json.dumps(red.value({"ok": True, "action": action, **got}), sort_keys=True), file=out)
        return 0


def _ny_time_today(day: Any, hhmm: str) -> Any:
    """HH:MM New York time on ``day`` as an aware UTC datetime (ValueError = usage)."""
    import re
    from datetime import datetime, time, timezone
    from zoneinfo import ZoneInfo

    if not re.fullmatch(r"\d{2}:\d{2}", hhmm):
        raise ValueError("--session-until is HH:MM, New York time")
    t = time.fromisoformat(hhmm)
    return datetime.combine(day, t, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)


def _rearm_release_verb(args: Any, data: Path, by: str, config: Any, out: Any) -> int:
    """Risk on b3ed837 (5): write the attended re-arm release REQUEST the running bot
    evaluates, or read the request and result. No client, no connect, no agent.lock; the
    interlock record is read only. Exit 0 = recorded (NOT released) / read; 1 = one is
    pending; 2 = usage or not releasable; 3 = no orders DB; 4 = not verified."""
    from datetime import date

    from stock_agent.ibkr import rearm_release

    action = args.action
    with _Scrubbing(Redactor(config=config)) as red:
        if not (data / ORDER_DB).is_file():
            print(json.dumps({"ok": False, "action": action, "error": f"no {ORDER_DB} in DATA_DIR"}), file=out)
            return 3
        db = data / ORDER_DB
        if action == "rearm-release-status":
            try:
                got = rearm_release.status(db)
            except Exception as e:  # noqa: BLE001
                print(json.dumps({"ok": False, "action": action, "error": f"{type(e).__name__}: unreadable"}),
                      file=out)
                return 4
            print(json.dumps(red.value({"ok": True, "action": action, **got}), sort_keys=True), file=out)
            return 0
        try:
            day = date.fromisoformat(str(args.ny_day))
            got = rearm_release.request(db, ny_day=day, by=red.text(by),
                                        owner_authorization=red.text(str(args.owner_authorization or "")),
                                        session_until=_ny_time_today(day, str(args.session_until)),
                                        first_ref=str(args.first_ref), scope=str(args.scope))
        except rearm_release.Pending as e:
            print(json.dumps(red.value({"ok": False, "action": action, "error": f"refused: {e}; nothing changed"})),
                  file=out)
            return 1
        except ValueError as e:
            print(json.dumps(red.value({"ok": False, "action": action, "error": str(e)})), file=out)
            return 2
        except Exception as e:  # noqa: BLE001 - not verified
            print(json.dumps(red.value({"ok": False, "action": action, "unsafe": True,
                                        "error": f"{type(e).__name__}: not verified (assume nothing recorded)"})),
                  file=out)
            return 4
        print(json.dumps(red.value({"ok": True, "action": action, **got}), sort_keys=True), file=out)
        return 0


def _hold_all_writes(data: Path, by: str, reason: str, config: Any, alert_factory: Callable[[Any], Any],
                     out: Any) -> int:
    """hold-all-writes: the durable hold first (under the write mutex, verified by readback),
    the audited alert after it (best effort: an alert failure never changes the exit)."""
    from datetime import datetime, timezone

    from stock_agent.ibkr import write_interlock as wil

    with _Scrubbing(Redactor(config=config)) as red:
        if not reason.strip():
            print(json.dumps({"ok": False, "action": "hold-all-writes", "error": "--reason is required"}), file=out)
            return 2
        # security S-B3-1c: --by / --reason through the pinned-account redactor, then the
        # page filter with currency amounts stripped, BEFORE anything is persisted (the
        # record's reason is paged on the next connect)
        by, reason = wil.operator_safe(red.text(by), 80), wil.operator_safe(red.text(reason))
        path = data / (ORDER_DB + ".write-interlock")
        try:
            rec = wil.hold_all_writes(path, by=by, reason=reason)
        except Exception as e:  # noqa: BLE001 - HoldUnsafe or anything else: never success
            print(json.dumps(red.value({"ok": False, "action": "hold-all-writes", "unsafe": True, "do_not_log_in": True,
                                        "error": red.text(f"{type(e).__name__}: {e}")}), sort_keys=True), file=out)
            return 4
        # lead on 39a8d78 (A) / risk on df08ece (4): the journal line is written and fsynced
        # under the same flock BEFORE each transport write, so it proves only a POSSIBLE
        # handoff (a crash or a late refusal after the line leaves the same line). Never read
        # as "nothing was sent", and never as "was handed".
        handed, hwhy = wil.read_handed(path, rec.get("epoch_id"))
        frames = [e for e in handed if e.get("kind") == "order"]
        refs = sorted({str(e.get("ref") or "?") for e in frames})
        if hwhy:
            sent_line = f"the handed-frame journal is not fully readable ({hwhy}): orders may be at IBKR"
        elif frames:
            sent_line = (f"{len(frames)} order frame(s) were possibly handed to the IBKR transport in this epoch "
                         "before the hold (recorded just before each transport write, not confirmed) and may be "
                         "at IBKR")
        else:
            sent_line = ("no handed order frame is recorded in this epoch; that is not proof that nothing is at "
                         "IBKR")
        line = (f"IBKR operator ({by}): every bot write held (hold-all-writes, record {rec['state']}); no tool clears "
                f"it in this release. From now on the bot hands no order frame to IBKR; {sent_line}. Check IBKR.")
        delivery: dict[str, Any] = {"overall": "unverified", "discord": "unknown", "telegram": "unknown"}
        try:
            alerts = alert_factory(config)
            raw = record_raw(alerts)
            key = f"ibkr-operator:hold-all-writes:{datetime.now(timezone.utc).isoformat()}"
            alerts.alert("critical", "IBKR operator action", red.text(line), key=key, mirror_telegram=True)
            # risk T5 / lead (B11): per-EVENT evidence from this command's own outbox item (the
            # ordinary path is unchanged; the object keeps its per-sink flags after the flush)
            item = next((x for x in list(getattr(alerts, "outbox", []) or [])
                         if getattr(getattr(x, "event", None), "key", None) == key), None)

            async def flush() -> None:
                try:
                    await alerts.flush()
                except Exception as e:  # noqa: BLE001 - reported as unverified below
                    logger.warning("IBKR operator alert flush failed (%s); alert delivery unverified",
                                   type(e).__name__)
                finally:
                    await _close_sinks(alerts)
            asyncio.run(flush())
            delivery = hold_receipt(alerts, item, raw)
        except Exception as e:  # noqa: BLE001 - the hold is durable and verified either way
            logger.warning("IBKR operator hold-all-writes alert failed (%s)", type(e).__name__)
        alerted = delivery["overall"] == "delivered"
        if not alerted:
            delivery["note"] = HOLD_ALERT_UNVERIFIED
        print(json.dumps(red.value({"ok": True, "action": "hold-all-writes", "alert": line, "alerted": alerted,
                                    "alert_delivery": delivery,
                                    "handed": {"frames": len(frames), "refs": refs, "journal_error": hwhy,
                                               "meaning": "recorded just before the transport write = possibly handed, possibly sent; not confirmed"},
                                    "result": {"write_interlock": rec["state"], "all_writes": True,
                                               "post_probe": bool(rec.get("post_probe")), "verified": True}}),
                         sort_keys=True), file=out)
        return 0


# risk T5 (B11): the hold-all-writes alert receipt. "delivered" ONLY on an exactly-True per-event
# result from every intended sink; partial is named; no route / a halted Discord / anything not
# proven = unverified. The exit status reflects the verified durable hold only.
HOLD_ALERT_UNVERIFIED = ("alert delivery unverified; do not rely on the shared outbox for retry. "
                         "Staffed broker route now: tell the on-call operator and check IBKR directly.")


def ordinary_intended_sinks(alerts: Any, ev: Any) -> tuple[bool, bool]:
    """(Discord intended, Telegram intended) for one ordinary event, computed EXACTLY as
    ``AlertService.flush`` does (a config-matrix test pins the two equal; no drift)."""
    from stock_agent.alerts import Severity

    discord, telegram = alerts.discord, alerts.telegram
    if ev.channel_key.startswith("options:"):
        fb_key = ev.channel_key.split(":", 1)[1]
        ch_id = discord.options_channel(fb_key) or discord.channels.get("risk", "")
    elif ev.channel_key in ("daily_pnl", "daily_summary", "weekly_eli5", "announcements"):
        ch_id = (
            discord.channels.get(ev.channel_key)
            or (discord.channels.get("daily_pnl") if ev.channel_key in ("daily_summary", "weekly_eli5") else "")
            or discord.channels.get("announcements", "")
        )
    else:
        ch_id = discord.channels.get(ev.channel_key) or discord.channels.get("risk", "")
    has_discord = bool(discord.token and ch_id)
    want_telegram = bool(telegram.enabled and (ev.mirror_telegram is True
                                               or (ev.mirror_telegram is None and ev.severity == Severity.CRITICAL)))
    return has_discord, want_telegram


def record_raw(alerts: Any) -> dict[str, dict[str, Any]]:
    """Risk T5 / lead R-N1 item 7 (B12): an OPERATOR-SCOPED recording proxy on this command's
    own AlertService (its sink objects and builders; alerts.py is unchanged): the RAW result of
    every ordinary send, per event id (the builder called just before each send names the
    event). A sink that cannot be wrapped records nothing (= unverified)."""
    raw: dict[str, dict[str, Any]] = {}
    cur: list[Any] = [None]
    for name in ("_build_discord_embeds", "_build_telegram_html"):
        orig = getattr(alerts, name, None)
        if not callable(orig):
            continue

        def build(*a: Any, _orig: Any = orig, **k: Any) -> Any:
            cur[0] = getattr(a[0] if a else k.get("ev"), "event_id", None)
            return _orig(*a, **k)
        try:
            setattr(alerts, name, build)
        except Exception:  # noqa: BLE001 - nothing recorded: unverified
            pass
    for sink, meth in (("discord", "send_payload_once"), ("telegram", "send_message")):
        target = getattr(alerts, sink, None)
        orig = getattr(target, meth, None)
        if not callable(orig):
            continue

        async def send(*a: Any, _orig: Any = orig, _sink: str = sink, **k: Any) -> Any:
            ev_id, out = cur[0], None
            try:
                out = await _orig(*a, **k)
                return out
            finally:
                if ev_id is not None:
                    raw.setdefault(ev_id, {})[_sink] = out
        try:
            setattr(target, meth, send)
        except Exception:  # noqa: BLE001 - nothing recorded: unverified
            pass
    return raw


def _raw_ok(sink: str, v: Any) -> bool:
    """Exactly True only (a Telegram 1 or a truthy object is never delivered)."""
    return v is True if sink == "telegram" else (v is True or getattr(v, "ok", None) is True)


def hold_receipt(alerts: Any, item: Any, raw: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Risk T5: per-sink results from this command's OWN outbox item after the flush; a sink
    is delivered only when its flag AND the RAW result recorded for this event are exactly
    True (lead R-N1 item 7: no recorded raw result = not delivered)."""
    if item is None:
        return {"overall": "unverified", "discord": "unknown", "telegram": "unknown",
                "why": "the alert was not queued"}
    want = dict(zip(("discord", "telegram"), ordinary_intended_sinks(alerts, item.event)))
    got = (raw or {}).get(getattr(item.event, "event_id", None)) or {}
    out: dict[str, Any] = {}
    for sink, intended in want.items():
        if not intended:
            out[sink] = "not intended"
        elif getattr(item, f"{sink}_done", None) is True and sink in got and _raw_ok(sink, got[sink]):
            out[sink] = "delivered"
        else:
            out[sink] = "not delivered"
    hit = [s for s, w in want.items() if w and out[s] == "delivered"]
    if not any(want.values()):
        out["overall"], out["why"] = "unverified", "no alert route configured"
    elif all(out[s] == "delivered" for s, w in want.items() if w):
        out["overall"] = "delivered"
    elif hit:
        out["overall"] = "partial"
    else:
        out["overall"] = "unverified"
    return out


async def _close_sinks(alerts: Any) -> None:
    for name in ("discord", "telegram"):         # flush opened their HTTP clients
        closer = getattr(getattr(alerts, name, None), "close", None)
        if closer is not None:
            try:
                await closer()
            except Exception:  # noqa: BLE001 - shutdown only
                pass


def _fail(config: Any, e: BaseException, out: Any, red: "Redactor | None" = None) -> int:
    red = red or Redactor(config=config)
    print(json.dumps({"ok": False, "error": red.text(f"{type(e).__name__}: {e}")}), file=out)
    return 3


def _entry_lock_state(db: Path) -> str:
    from stock_agent.ibkr import entry_lock

    return entry_lock.reason(entry_lock.path_for_db(db)) or "not locked"


def _status_locked(path: Path, settings: Any, config: Any, out: Any) -> int:
    from stock_agent.ibkr.settings import fingerprint

    account = str(settings.account or "").strip()
    if not account:
        print(json.dumps({"ok": False, "error": "no pinned IBKR account (IBKR_ACCOUNT)"}), file=out)
        return 3
    fp = f"fp:{fingerprint(account)}"
    with _Scrubbing(Redactor(account, fp, config)) as red:
        try:
            code, body = 0, {"ok": True, "action": "status", "account": fp,
                             "result": _jsonable(_status(path, settings)),
                             "entry_lock": _entry_lock_state(path)}
        except Exception as e:  # noqa: BLE001 - reported, exit 1
            code, body = 1, {"ok": False, "action": "status", "account": fp, "error": f"{type(e).__name__}: {e}"}
        print(json.dumps(red.value(body), sort_keys=True), file=out)
    return code


def _locked(args: argparse.Namespace, by: str, config: Any, factory: Callable[[Any], Any],
            alert_factory: Callable[[Any], Any], out: Any) -> int:
    from stock_agent.ibkr.settings import fingerprint

    with _Scrubbing(Redactor(config=config)) as red:
        try:
            client = factory(config)
            guard(client.ib)
            account = str(client.settings.account or "").strip()
        except Exception as e:  # noqa: BLE001 - precondition, redacted
            return _fail(config, e, out, red)
        if not account:
            print(json.dumps({"ok": False, "error": "no pinned IBKR account (IBKR_ACCOUNT)"}), file=out)
            return 3
        red.account, red.fp = account, f"fp:{fingerprint(account)}"
        if args.action not in OFFLINE and args.action not in CONNECTING:      # risk T1: closed set
            print(json.dumps({"ok": False, "action": args.action, "error": "unknown operator verb"}), file=out)
            return 2
        connecting = args.action in CONNECTING
        try:
            alerts = alert_factory(config)
        except Exception as e:  # noqa: BLE001 - precondition, redacted
            return _fail(config, e, out, red)
        if connecting:
            # lead R-G3: agent.lock is held (main) and this verb connects: the incident owner
            claim = getattr(alerts, "claim_incident_owner", None)
            if callable(claim):
                claim()

        def say(level: str, title: str, text: str, key: str | None = None, **kw: Any) -> None:
            alerts.alert(level, red.text(title), red.text(text), key=key, **kw)
        if connecting:
            client.session.alert = say              # risk T1: never for an offline verb
        box: dict[str, Any] = {}
        stop: BaseException | None = None
        try:
            code, result = asyncio.run(_run(client, args, by, account, say, alerts, box))
            body = {"ok": code == 0, "action": args.action, "account": red.fp, "result": _jsonable(result)}
        except BaseException as e:  # noqa: BLE001 - refusal: reported, exit 1
            code = 1
            # Security S7 on 25c56c4: an OS error's text (a server path) is never printed: its type only
            err = type(e).__name__ if isinstance(e, OSError) else f"{type(e).__name__}: {e}"
            body = {"ok": False, "action": args.action, "account": red.fp, "error": err}
            if not isinstance(e, Exception):
                stop = e                    # risk on B12 (1): a cancellation is reported, then propagates
        body.update(box)
        problem = _incident_problem(box.get("incident_delivery"))
        if problem is not None:
            # risk T4: latched into the result, stderr and the exit; the receipt above stays
            body["incident_pages"] = problem
            print(red.text(f"IBKR operator: incident page delivery problem: {problem}"), file=sys.stderr)
            logger.error("IBKR operator: incident page delivery problem: %s", red.text(problem))
            if code == 0:
                code = EXIT_NOTIFY_FAILED
        print(json.dumps(red.value(body), sort_keys=True), file=out)
        if stop is not None:
            raise stop
        return code


def _incident_problem(rep: Any) -> str | None:
    """Risk T4 / R-G4 (B11): the honest one-line problem of this command's incident pages, or
    None. Never "queued for the bot"; never a count of 0 when it could not be read."""
    if not isinstance(rep, dict):
        return None
    parts = []
    refused = rep.get("refused") or {}
    if refused.get("incident page refused: not the delivery owner"):
        parts.append(f"{refused['incident page refused: not the delivery owner']} incident page(s) refused: this "
                     "command is not the incident delivery owner (NOT_OWNER); not delivered")
    if refused.get("incident page refused: delivery stopped"):
        parts.append(f"{refused['incident page refused: delivery stopped']} incident page(s) refused after the "
                     "incident delivery stopped (STOPPED); not delivered")
    if refused.get("incident queue full"):
        parts.append(f"{refused['incident queue full']} incident page(s) refused: the incident queue was full; "
                     "not delivered")
    if refused.get("incident page refused by the store rules"):
        parts.append(f"{refused['incident page refused by the store rules']} incident page(s) refused by the "
                     "incident store rules; not delivered")
    if rep.get("load_refused"):
        parts.append("the incident store on disk was rejected at load and kept aside: its pending incident pages "
                     "(count unknown) were not loaded or sent")
    if rep.get("held"):
        parts.append(f"{rep['held']} incident page(s) held unresolved: the alert route configuration changed; "
                     "not sent (route/epoch changes are detected at process start only; an in-process mutation "
                     "of routing settings is unsupported and UNVERIFIED)")
    if rep.get("abandoned"):
        parts.append("the incident delivery task was abandoned at stop (delivery unverified)")
    elif rep.get("owner") and rep.get("abandoned") is None:
        parts.append("whether the incident delivery task was abandoned at stop is unknown (delivery unverified)")
    if rep.get("unadmitted"):
        parts.append(f"{rep['unadmitted']} handed-over incident entr(ies) not admitted at stop; not delivered")
    if rep.get("owner") and rep.get("final_save") is not True:
        parts.append("the final incident store save FAILED: pending incident pages are not durable")
    if rep.get("not_recorded_durably"):
        parts.append("unresolved destination not recorded durably: " + ", ".join(rep["not_recorded_durably"]))
    if rep.get("unresolved"):
        parts.append("destination send unresolved at stop (delivery unverified): " + ", ".join(rep["unresolved"]))
    return "; ".join(parts) or None


async def _step(what: str, fn: Callable[[], Any], failed: list[str], cut: list[str]) -> Any:
    """One guarded cleanup step (its attribute lookups included): a raise is named in the
    result and never skips the next one. Risk on B12 (1): a cancellation is named too (in
    ``cut``); the seal and the report still run and ``_run`` re-raises it after them."""
    try:
        got = fn()
        return await got if inspect.isawaitable(got) else got
    except asyncio.CancelledError:
        failed.append(what)
        cut.append(what)
        logger.warning("IBKR operator cleanup step %s cancelled; the rest still runs", what)
        return None
    except Exception as e:  # noqa: BLE001 - reported in the facts below
        failed.append(what)
        logger.warning("IBKR operator cleanup step %s failed (%s)", what, type(e).__name__)
        return None


async def _run(client: Any, args: argparse.Namespace, by: str, account: str, say: Callable[..., None],
               alerts: Any, box: dict[str, Any]) -> tuple[int, Any]:
    """Lead R-N1 item 2 (B12): ONE try/finally. Every cleanup step is guarded (a client close
    that raises never skips the flush, the incident pass, the seal or the sink closes), and the
    result always states three SEPARATE facts (state change / notification / durability) plus
    whether anything was abandoned; never a claim that delivery is quiescent."""
    from datetime import datetime, timezone

    raw: dict[str, dict[str, Any]] = {}
    state: dict[str, Any] = {"code": None, "key": None}
    try:
        try:
            raw = record_raw(alerts)
        except Exception:  # noqa: BLE001 - nothing recorded: every send unverified
            logger.warning("IBKR operator: the send recorder could not be installed (unverified)")
        code, result = await _act(client, args, by, account, say)
        state["code"] = code
        line = _summary(args.action, args, result) if code == 0 else None
        if line is not None:
            box["alert"] = f"IBKR operator ({_wil.operator_safe(str(by), 80).strip()}): {line}"
            state["key"] = f"ibkr-operator:{args.action}:{datetime.now(timezone.utc).isoformat()}"
            say("warning", "IBKR operator action", box["alert"], state["key"], mirror_telegram=True)
        return code, result
    finally:
        failed: list[str] = []
        cut: list[str] = []
        if args.action not in OFFLINE:
            await _step("client close", lambda: client.aclose(), failed, cut)
        notification = "none"
        if "alert" in box:          # only a done state change flushes; a refusal or no-op never does
            item = await _step("receipt lookup", lambda: next(
                (x for x in list(getattr(alerts, "outbox", []) or [])
                 if getattr(getattr(x, "event", None), "key", None) == state["key"]), None), failed, cut)
            await _step("alert flush", lambda: alerts.flush(), failed, cut)
            got = await _step("receipt", lambda: hold_receipt(alerts, item, raw)["overall"], failed, cut)
            notification = got if isinstance(got, str) else "unverified"   # never a claim of delivery
        incidents = await _step("incident lookup", lambda: getattr(alerts, "incidents", None)
                                if hasattr(type(alerts), "incidents") else None, failed, cut)
        pending_incidents: int | None = None if "incident lookup" in failed else 0
        durability = "unknown" if "incident lookup" in failed else "no incident delivery"
        rep: dict[str, Any] | None = None
        if incidents is not None and args.action in CONNECTING:
            # lead N6 / N5b (4) (B10) / R-G4 (B11): one bounded incident pass when no drain task
            # is running, then the seal (the one owned final save) before agent.lock is released
            async def scoped() -> None:
                async with asyncio.timeout(8):
                    await incidents.drain_scoped()
            await _step("incident pass", scoped, failed, cut)
            rep = await _step("incident seal", lambda: incidents.stop(), failed, cut)
            if not isinstance(rep, dict):       # risk on B13 (4): a seal that ran keeps ITS one report
                rep = await _step("incident report", lambda: incidents.stop_report, failed, cut)
            if not isinstance(rep, dict):
                rep = {"owner": True, "final_save": False, "pending": None, "abandoned": None}
            box["incident_delivery"] = rep
            # risk on B12 (1): a store rejected at load = the count is unknown (None), never a number
            pending_incidents = rep.get("pending") if isinstance(rep.get("pending"), int) \
                and not rep.get("load_refused") else None
            durability = ("incident store saved" if rep.get("final_save") is True and not rep.get("load_refused")
                          else "incident store NOT saved durably")
        elif incidents is not None:
            box["incident_delivery"] = {"owner": False, "refused": await _step(
                "incident refusals", lambda: {k: v for k, v in incidents.refused.items() if v}, failed, cut)}
            durability = "not the incident delivery owner"
        outbox = await _step("outbox count", lambda: len(getattr(alerts, "outbox", []) or []), failed, cut)
        box["alerts_pending"] = (None if pending_incidents is None or not isinstance(outbox, int)
                                 else outbox + pending_incidents)
        await _step("sink close", lambda: _close_sinks(alerts), failed, cut)
        abandoned = None if "incident lookup" in failed else False      # unknown is None, never False
        if rep is not None:
            abandoned = rep.get("abandoned") if isinstance(rep.get("abandoned"), bool) else None
        box["facts"] = {"state_change": {0: "done"}.get(state["code"], "not done" if state["code"] is not None
                                                       else "unknown"),
                        "notification": notification, "durability": durability,
                        "abandoned": abandoned, "cleanup_failed": failed}
        if cut:
            raise asyncio.CancelledError()      # risk on B12 (1): propagated AFTER the seal and report


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
