"""Broker stamp and ledger epoch (IBKR brief I8, I9).

Each ``state.db`` belongs to exactly one broker account: one *epoch*.  The stamp is a
JSON value in the core ``meta`` table (key ``broker_epoch``) - no new table and no
schema bump, so older code ignores it and the R8 rollback is unaffected.

    {"broker": "ibkr", "epoch_id": "...", "started_at": "...", "account_kind": "live",
     "account_fp": "<12 hex>", "previous": {"broker": "alpaca", "until": "..."}}

* ``account_fp`` is a sha256 prefix of the broker-reported account id.  The account id
  itself is never stored, logged or journaled.
* An unstamped database is an Alpaca database (everything before this change).  With
  ``BROKER=alpaca`` nothing is written: today's behaviour, byte for byte.
* With ``BROKER=ibkr`` an unstamped database that already holds history is refused:
  Alpaca history must never mix with IBKR history in scorecards or P&L brakes.  Run the
  cut-over (``stock_agent.cutover``) which archives it and starts a fresh stamped book.
* A stamp/broker or stamp/account mismatch blocks trading for this process only (not
  persisted): fixing the setting and restarting clears it.

Nothing here imports IBKR code; callers never branch on the broker name - they compare
the configured name with the stamp.
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

META_KEY = "broker_epoch"
DEFAULT_BROKER = "alpaca"
# tables whose rows mean "this book has history" (an unstamped DB with any is Alpaca's)
HISTORY_TABLES = ("broker_activities", "order_intents", "positions_meta", "equity_marks")


@dataclass(frozen=True)
class Epoch:
    broker: str
    epoch_id: str | None
    started_at: str | None
    account_kind: str | None   # live | paper | None (not yet seen)
    account_fp: str | None
    previous: dict | None = None
    implicit: bool = False     # no stamp: an Alpaca database from before epochs existed

    @property
    def live(self) -> bool:
        return self.account_kind == "live"

    @property
    def real_money(self) -> bool:
        """Treated as real money: any stamped epoch not proved paper (unbound counts)."""
        return not self.implicit and self.account_kind != "paper"


def configured_broker() -> str:
    return (os.getenv("BROKER") or DEFAULT_BROKER).strip().lower() or DEFAULT_BROKER


def account_fingerprint(account_id: str | None) -> str | None:
    """Equality token for an account id; the id itself is never kept."""
    if not account_id:
        return None
    return hashlib.sha256(str(account_id).encode()).hexdigest()[:12]   # same as IbkrClient.account_fingerprint


def read(store: Any) -> Epoch:
    raw = store.get_meta(META_KEY)
    if not raw:
        return Epoch(broker=DEFAULT_BROKER, epoch_id=None, started_at=None, account_kind=None,
                     account_fp=None, implicit=True)
    d = json.loads(raw)
    return Epoch(broker=str(d.get("broker") or DEFAULT_BROKER), epoch_id=d.get("epoch_id"),
                 started_at=d.get("started_at"), account_kind=d.get("account_kind"),
                 account_fp=d.get("account_fp"), previous=d.get("previous"))


def _write(store: Any, ep: Epoch) -> None:
    store.set_meta(META_KEY, json.dumps({
        "broker": ep.broker, "epoch_id": ep.epoch_id, "started_at": ep.started_at,
        "account_kind": ep.account_kind, "account_fp": ep.account_fp, "previous": ep.previous}))


def has_history(store: Any) -> bool:
    for t in HISTORY_TABLES:
        try:
            if store.query(f"SELECT 1 FROM {t} LIMIT 1"):  # noqa: S608 - fixed table names
                return True
        except Exception:
            continue
    return False


def stamp_new(store: Any, broker: str, now: datetime, *, previous: dict | None = None) -> Epoch:
    """Stamp a fresh (empty) book as the start of a broker epoch."""
    ep = Epoch(broker=broker, epoch_id=f"ep-{uuid.uuid4().hex[:12]}", started_at=now.isoformat(),
               account_kind=None, account_fp=None, previous=previous)
    _write(store, ep)
    if getattr(store, "journal", None) is not None:
        store.journal.append("state_event", event="epoch_started", broker=broker, epoch_id=ep.epoch_id,
                             previous_broker=(previous or {}).get("broker"))
    return ep


def boot_check(store: Any, now: datetime, *, broker: str | None = None) -> str | None:
    """At boot (no broker call): the trading-block reason, or None.

    Stamps an empty book for a non-default broker on first boot."""
    broker = (broker or configured_broker()).lower()
    ep = read(store)
    if ep.implicit:
        if broker == DEFAULT_BROKER:
            return None                                   # today's Alpaca book, untouched
        if has_history(store):
            return (f"state.db holds {DEFAULT_BROKER} history but BROKER={broker}; run the cut-over "
                    "(archive, then a fresh epoch) - histories never mix")
        stamp_new(store, broker, now)
        return None
    if ep.broker != broker:
        return (f"state.db belongs to the {ep.broker} epoch started {ep.started_at} but BROKER={broker}; "
                "set BROKER back or restore the matching archive")
    return None


def account_check(store: Any, *, account_id: str | None = None, account_fp: str | None = None,
                  is_paper: bool | None = None, bind: bool = True) -> str | None:
    """After the first broker read: bind the epoch to the account, or refuse a different one.

    The first account seen is recorded (fingerprint and live/paper); afterwards any other
    account, or a live/paper flip, is a block reason.  No-op on an implicit Alpaca book."""
    ep = read(store)
    if ep.implicit:
        return None
    fp = account_fp or account_fingerprint(account_id)
    kind = None if is_paper is None else ("paper" if is_paper else "live")
    if fp is None:
        return None if ep.account_fp is None else "broker did not report its account; cannot match the epoch"
    if ep.account_fp is None:
        if not bind:
            return None                     # not bound yet; a read-only/unverified broker never binds
        _write(store, Epoch(**{**ep.__dict__, "account_fp": fp, "account_kind": kind or ep.account_kind}))
        if getattr(store, "journal", None) is not None:
            store.journal.append("state_event", event="epoch_bound", epoch_id=ep.epoch_id, account_kind=kind)
        return None
    if ep.account_fp != fp:
        return "broker account differs from the one this book belongs to; read-only until resolved"
    if kind is not None and ep.account_kind is not None and kind != ep.account_kind:
        return f"account is now {kind} but this book is {ep.account_kind}; read-only until resolved"
    return None


def history_line(store: Any) -> str | None:
    """Report line for the epoch start, e.g. 'History before 2026-12-01 was on alpaca.'"""
    ep = read(store)
    if ep.implicit or not ep.previous:
        return None
    day = (ep.started_at or "")[:10]
    return f"History before {day} was on {ep.previous.get('broker', 'the previous broker')}."


def watch_only_foreign(store: Any) -> bool:
    """Lead ruling: on a live account anything the bot did not create is watch-only."""
    if os.getenv("LEDGER_FOREIGN_WATCH_ONLY", "").strip().lower() in ("1", "true", "yes"):
        return True
    return read(store).real_money


@dataclass(frozen=True)
class Preflight:
    ok: bool                 # False: refuse recovery, submits and stop placement
    reason: str | None
    bound: bool              # the epoch is bound to the broker's account


def broker_preflight(store: Any, broker: Any) -> Preflight:
    """Scheduler pre-resume check, after the broker handshake and BEFORE any engine
    recovery (stop placement, cancels, resubmits) or the first reconcile.

    Binds an unbound epoch to the broker's account only when the broker is writable
    (verified, pinned, not read-only); a read-only broker never binds.  An implicit
    (Alpaca, unstamped) book always passes, as today."""
    ep = read(store)
    if ep.implicit:
        return Preflight(True, None, False)
    fp = getattr(broker, "account_fingerprint", None)
    paper = getattr(broker, "is_paper", None)
    writable = bool(getattr(broker, "writable", True))
    if not isinstance(fp, str):
        fp = None
    if not isinstance(paper, bool):
        paper = None
    reason = account_check(store, account_fp=fp, is_paper=paper, bind=writable)
    if reason:
        return Preflight(False, reason, ep.account_fp is not None)
    now = read(store)
    if now.account_fp is None:
        why = "broker account not verified yet" if fp is None else "broker is read-only; epoch not bound"
        return Preflight(False, why, False)
    return Preflight(True, None, True)
