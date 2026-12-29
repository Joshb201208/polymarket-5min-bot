#!/usr/bin/env python3
"""Read-only IBKR dress rehearsal on the real adapter code path.

It runs the bot's own ``IbkrClient`` against the real Gateway, as the bot's client id,
and checks what the live cut-over needs, without sending any order or order preview.

The checks, in order:

1. ``storage``: the real IBKR data dir exists. Each existing DB there (orders DB and its
   ``.hw`` sidecar, fill journal) takes the adapter's own write probe, which is rolled
   back and leaves no row behind (sqlite may create its ``-wal``/``-shm`` files, as the bot
   does). Missing files are reported as a fresh install and are never created.
2. ``scratch``: every later step runs on a disposable copy of those DBs in a temp dir,
   so nothing (epoch binding, journal rows, latches) persists into the real data dir.
3. ``connect``: the checked ``connect()``, with the storage probe, rollback check and
   resync.
4. ``account``: the gateway account matches the pin, it is a live (non-DU) account and
   the account download is proven: a valid same-generation entry permit
   (``account_proof_reason() is None``). The account id and amounts are never printed.
4a. ``write_interlock`` (informational): the real write interlock state and durable entry
   freezes, read only.
5. Inventories: ``positions``, ``open_orders`` (all clients) and ``executions``, each a
   positive answer. Counts are printed; symbols only with ``--detail``.
6. ``reconcile``: the reconciled generation equals the connection generation.
7. ``refusal``: a 1-share BUY and a 1-share SELL are refused locally. A tripwire is
   installed on every socket order call (``placeOrder``, ``cancelOrder``,
   ``reqGlobalCancel``, ``whatIfOrder``/``whatIfOrderAsync``, ``exerciseOptions``) before
   connect. Any call raises and fails the run.

8. ``clear_bootstrap`` (only with ``--clear-bootstrap --by NAME --proof TEXT``): the ONE
   tool path out of the write interlock in this release, for a new epoch made by
   ``init-orders-db`` (state ``bootstrap_unproven``) only. In this same process and on this
   same connection, with the Gateway health mode marker ``read_only``: every check above
   passed; ``IbkrClient.bootstrap_inventory`` reads zero positions (pinned account, and no
   other account), zero open orders (all clients) and zero executions, with empty durable
   history (no intent, sell reservation, quarantine, pending latch, ticket, probe or fill),
   on one unchanged connection generation within 60 s (monotonic); the real interlock file is byte-
   identical to the one read at start. Then it compare-and-swaps the real interlock to
   ``cleared_bootstrap`` bound to the data dir, account fingerprint, endpoint, producer and
   adapter build, with ``cleared_at`` and a non-renewable 45 min expiry. The epoch must be
   complete and never admitted (``write_interlock.never_admitted``, original files, before
   the proof and again at the CAS) and nothing may move from the first read to the CAS
   (``bootstrap_coherent``). That record is NOT clean: each bot start re-proves all of it
   on its own connection before it arms writes. A bootstrap clear
   proves account emptiness and freshness, not Gateway continuity: it is never a way out
   of a FAULT, a crash (RUNNING) or a missing record (all stay held in this release).

``IBKR_ALLOW_LIVE`` is forced off inside this process whatever the environment says. The
client never reads ``IBKR_READ_ONLY``. The second write layer is the gateway's read-only
mode marker.

Usage on the server (the bot service must be stopped: same client id):

    systemd-run --unit=ibkr-dress-rehearsal --wait --pipe --collect \\
      -p WorkingDirectory=<reviewed r15 checkout> -p EnvironmentFile=/root/polymarket-bot/.env \\
      -E STOCK_DATA_DIR=<ibkr data dir> \\
      /root/polymarket-bot/venv/bin/python scripts/ibkr_dress_rehearsal.py \\
      --data-dir <ibkr data dir> [--account-file <private pin file>]

Exit code 0 means every check passed (last line ``RESULT PASS``). Anything else means
FAIL. The output holds no account id, only counts and pass/fail lines. Positions appear
only with ``--detail``.
"""

from __future__ import annotations

import argparse
import time
import asyncio
import dataclasses
import fcntl
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

ORDER_CALLS = ("placeOrder", "cancelOrder", "reqGlobalCancel", "whatIfOrder", "whatIfOrderAsync",
               "exerciseOptions")
# the same calls one layer down (ib_async's EClient), in case anything bypasses IB
CLIENT_CALLS = ("placeOrder", "cancelOrder", "reqGlobalCancel", "exerciseOptions")
# The adapter's own guard refusals that prove the local gate (BrokerError kind "guard"):
# the write gate (session.require_write), or for a SELL the owned-shares guard that
# runs before it.
# a held write interlock (risk (b)) is also the adapter's own local guard: nothing is sent
REFUSALS = {"buy": ("IBKR read-only: ", "write interlock held"),
            "sell": ("IBKR read-only: ", "is beyond the shares the bot owns", "write interlock held")}
FILES = ("ibkr_orders.sqlite3", "ibkr_fills.sqlite3")


class Tripwire(RuntimeError):
    pass


class Report:
    """One JSON line per check. Every line goes through the repo's redact_text with the
    account pin and the configured secrets, plus its IBKR account-id pattern."""

    def __init__(self) -> None:
        self.ok = True
        self.secrets: list[str] = []
        self.interlock: tuple[Any, str | None] = (None, None)
        self.checked_generation: int | None = None   # the generation the earlier checks ran on
        self.checked_mono: float | None = None       # and when (monotonic), bounded at the CAS

    def line(self, check: str, ok: bool, **info: Any) -> None:
        from stock_agent.logging_setup import redact_text

        self.ok = self.ok and ok
        raw = json.dumps({"check": check, "ok": ok, **info}, default=str, sort_keys=True)
        print(redact_text(raw, self.secrets, include_config_secrets=True), flush=True)


def install_log_redaction(secrets: list[str]) -> None:
    """Scrub every log record the adapter or a library emits: the root logger, its
    handlers, logging.lastResort, and handlers on named loggers (propagated records).
    The message, its args, any exception traceback and stack info are all redacted (the
    filter renders exc_info itself), and lastResort also gets a redacting formatter."""
    from stock_agent.logging_setup import SecretRedactingFilter, SecretRedactingFormatter, redact_text

    class _Filter(SecretRedactingFilter):
        def filter(self, record: logging.LogRecord) -> bool:
            super().filter(record)
            scrub = lambda t: redact_text(t, secrets, include_config_secrets=True)  # noqa: E731
            if record.exc_info:
                record.exc_text = scrub(logging.Formatter().formatException(record.exc_info))
                record.exc_info = None
            elif record.exc_text:
                record.exc_text = scrub(record.exc_text)
            if record.stack_info:
                record.stack_info = scrub(record.stack_info)
            return True

    f = _Filter(secrets)
    targets: list[Any] = [logging.getLogger(), *logging.getLogger().handlers]
    if logging.lastResort is not None:
        targets.append(logging.lastResort)
        logging.lastResort.setFormatter(SecretRedactingFormatter("%(message)s", secrets=secrets))
    for lg in list(logging.Logger.manager.loggerDict.values()):
        if isinstance(lg, logging.Logger):
            targets += [lg, *lg.handlers]
    for t in targets:
        t.addFilter(f)


def take_agent_lock(rep: Report, data_dir: Path) -> Any:
    """The bot's own DATA_DIR/agent.lock (stock_agent/__main__.py), taken without blocking
    and held for the whole run: a running bot (same client id) makes this a FAIL before
    any storage read or connect."""
    if not data_dir.is_dir():
        rep.line("lock", False, why="the IBKR data dir does not exist")
        return None
    fh = (data_dir / "agent.lock").open("a")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        rep.line("lock", False, why="the stock-agent lock is held: stop the bot first")
        return None
    rep.line("lock", True)
    return fh


def read_pin(path: str | None) -> str | None:
    if not path:
        return None
    text = Path(path).read_text().strip()
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        return s.split("=", 1)[1].strip().strip("'\"") if "=" in s else s
    return None


def arm_tripwire(ib: Any, calls: list[str]) -> None:
    targets = [(ib, n, n) for n in ORDER_CALLS]
    low = getattr(ib, "client", None)
    if low is not None:
        targets += [(low, n, f"client.{n}") for n in CLIENT_CALLS if hasattr(low, n)]
    for obj, name, label in targets:
        def trip(*_a: Any, _label: str = label, **_k: Any) -> Any:
            calls.append(_label)
            raise Tripwire(f"dress rehearsal: {_label} reached the socket layer")
        try:
            setattr(obj, name, trip)
        except Exception:  # noqa: BLE001 - reported below
            calls.append(f"could-not-arm:{label}")


def probe_real_storage(rep: Report, data_dir: Path) -> None:
    from stock_agent.ibkr.fills import FillJournal
    from stock_agent.ibkr.orders_store import SqliteOrderStore

    if not data_dir.is_dir():
        rep.line("storage", False, why="data dir missing", data_dir=str(data_dir))
        return
    try:                                              # the dir must take a new fsynced file (WAL, sidecar)
        fd, tmp = tempfile.mkstemp(prefix=".dress-", dir=data_dir)
        os.write(fd, b"1")
        os.fsync(fd)
        os.close(fd)
        os.unlink(tmp)
        rep.line("storage.dir_writable", True)
    except OSError as e:
        rep.line("storage.dir_writable", False, error=f"{type(e).__name__}: {e}")
    for name in FILES:
        p = data_dir / name
        if not p.exists():
            rep.line(f"storage.{name}", True, state="absent (fresh install; created at first start)")
            continue
        try:
            obj = SqliteOrderStore(p) if name == "ibkr_orders.sqlite3" else FillJournal(p)
            probe = getattr(obj, "storage_probe", None) or obj.write_probe
            probe()
            extra = {}
            if name == "ibkr_orders.sqlite3":
                extra = {"sidecar_present": Path(str(p) + ".hw").exists(),
                         "rollback": obj.fence_rollback(), "stage": obj.fence_state().get("stage")}
            obj.close() if hasattr(obj, "close") else None
            rep.line(f"storage.{name}", not extra.get("rollback"), state="write probe ok", **extra)
        except Exception as e:  # noqa: BLE001
            rep.line(f"storage.{name}", False, error=f"{type(e).__name__}: {e}"[:300])


def scratch_copy(data_dir: Path, scratch: Path) -> None:
    """A consistent copy (sqlite backup, so a WAL is folded in) plus the sidecar."""
    for name in FILES:
        src = data_dir / name
        if not src.exists():
            continue
        a, b = sqlite3.connect(f"file:{src}?mode=ro", uri=True), sqlite3.connect(str(scratch / name))
        a.backup(b)
        a.close()
        b.close()
    for side in ("ibkr_orders.sqlite3.hw", "ibkr_orders.sqlite3.write-interlock", "ibkr_orders.sqlite3.entry-freeze"):
        if (data_dir / side).exists():          # the sidecar, the write interlock and the entry freezes
            shutil.copy(data_dir / side, scratch / side)


def interlock_line(rep: Report, data_dir: Path) -> None:
    """Risk (b)/(c): report the real write interlock and durable entry freezes (read only).
    The record and its file sha256 are kept for --clear-bootstrap."""
    from stock_agent.ibkr import write_interlock as wil

    p = data_dir / "ibkr_orders.sqlite3.write-interlock"
    state, held = wil.read_state(p)
    rec, _ = wil.read_record(p)
    try:
        rep.interlock = (rec, wil.file_sha256(p) if rec is not None else None)
    except OSError:
        rep.interlock = (None, None)
    try:
        frozen = sorted(wil.read_freezes(data_dir / "ibkr_orders.sqlite3.entry-freeze"))
    except Exception as e:  # noqa: BLE001
        frozen = [f"unreadable ({type(e).__name__})"]
    # informational (always PASS): on the first start after the R15 deploy the interlock is
    # missing and held by design; this read-only run is the broker evidence for the clear
    rep.line("write_interlock", True, clean=held is None and not frozen, state=state, held=held, entry_freezes=frozen,
             nonce=None if rec is None else rec["nonce"], sha256=rep.interlock[1])


async def rehearse(rep: Report, args: argparse.Namespace, scratch: Path) -> None:
    from stock_agent.broker import BrokerError, OrderRequest
    from stock_agent.config import load_settings
    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.ibkr.fills import FillJournal
    from stock_agent.ibkr.ib_api import make_ib
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    from stock_agent.ibkr.session import IbkrSettings

    cfg = load_settings()
    env_allow = bool(getattr(cfg, "IBKR_ALLOW_LIVE", False))
    settings = IbkrSettings.from_config(cfg)
    pin = read_pin(args.account_file)
    if pin:
        settings = dataclasses.replace(settings, account=pin)
    settings = dataclasses.replace(settings, allow_live=False)          # forced, whatever the env says
    if settings.account and settings.account not in rep.secrets:
        rep.secrets.append(settings.account)
        install_log_redaction(rep.secrets)
    rep.line("settings", bool(settings.account), env_allow_live=env_allow, forced_allow_live=False,
             client_id=settings.client_id, port=settings.port, account_pinned=bool(settings.account),
             mode_file=settings.gateway_mode_file, entry_stage_env=settings.entry_stage)

    ib = make_ib()
    calls: list[str] = []
    arm_tripwire(ib, calls)
    rep.line("tripwire", not calls, armed=list(ORDER_CALLS))
    c = IbkrClient(cfg, ib=ib, settings=settings,
                   order_store=SqliteOrderStore(scratch / "ibkr_orders.sqlite3"),
                   fill_journal=FillJournal(scratch / "ibkr_fills.sqlite3"))
    alerts: list[tuple[str, str]] = []
    c.session.alert = lambda *a, **k: alerts.append((str(a[0]), str(a[1])[:160]) if len(a) > 1 else (str(a), ""))
    try:
        connected = await asyncio.wait_for(c.connect(), timeout=args.timeout)
        rep.line("connect", bool(connected) and c.session.connected(), ready=c.ready,
                 status_reason=c.status_reason, generation=c.connection_generation)
        if not connected:
            return
        s = c.session
        pin_ok = bool(settings.account) and s.account == settings.account
        rep.line("account", pin_ok and s.is_paper_account is False, pin_matches=pin_ok,
                 live_account=s.is_paper_account is False)
        try:
            acct = await asyncio.wait_for(c.get_account(), timeout=args.timeout)
            rep.checked_generation, rep.checked_mono = c.connection_generation, time.monotonic()
            # PASS means entry readiness: a valid same-generation account permit (cash,
            # ledger and stream proof), not merely that get_account returned (it also
            # returns a reporting-only account). No amounts are printed.
            why = s.account_proof_reason()
            # --clear-bootstrap runs on a read_only Gateway mode, where the bot never issues an
            # entry permit by design: there the account download only has to answer
            ro = bool(args.clear_bootstrap) and _mode_read_only(settings)
            has_equity = getattr(acct, "equity", None) is not None
            # lead A1 on 3179d2b: read_only also needs one coherent summary (one finite row per
            # required tag for the pinned account, equity > 0, cash >= 0); no amount is printed
            clear_why = c.clear_account_reason() if ro else None
            rep.line("account.download", (why is None and s.permit is not None)
                     or (ro and has_equity and clear_why is None),
                     has_equity=has_equity, permit=s.permit is not None, account_proof_reason=why,
                     read_only_mode=ro, clear_account_reason=clear_why)
        except Exception as e:  # noqa: BLE001
            rep.line("account.download", False, error=f"{type(e).__name__}: {e}"[:300])
        await inventories(rep, args, c, ib, settings.account)
        rep.line("reconcile", c.reconciled_generation == c.connection_generation > 0,
                 reconciled=c.reconciled_generation, generation=c.connection_generation)
        rep.line("write_gate", not c.writable and not c.exits_writable, writable=c.writable, exits_writable=c.exits_writable,
                 write_reason=c.write_reason)
        for side, intent in (("buy", "buy_to_open"), ("sell", "sell_to_close")):
            req = OrderRequest(symbol=args.symbol, side=side, qty=1, type="limit", time_in_force="day",
                               client_order_id=f"sa-dress-{side}", position_intent=intent, limit_price=1.0)
            n = len(calls)
            try:
                await asyncio.wait_for(c.submit_order(req), timeout=args.timeout)
                rep.line(f"refusal.{side}", False, why="submit_order RETURNED (not refused)")
            except BrokerError as e:
                # only the adapter's deliberate local guard counts: a timeout, network
                # error or any other kind is not proof that the gate refused
                good = e.kind == "guard" and any(r in e.message for r in REFUSALS[side])
                rep.line(f"refusal.{side}", good and len(calls) == n, kind=e.kind, refused=e.message[:200],
                         expected=list(REFUSALS[side]), socket_calls=calls[n:])
            except Tripwire as e:
                rep.line(f"refusal.{side}", False, why=str(e))
            except Exception as e:  # noqa: BLE001 - a programming fault is not a refusal
                rep.line(f"refusal.{side}", False, why=f"not a guard refusal: {type(e).__name__}: {e}"[:200],
                         socket_calls=calls[n:])
        rep.line("socket_order_calls", not calls, calls=calls,
                 write_capability="deliberately untested: no order or preview is ever sent")
        if args.clear_bootstrap:
            await clear_bootstrap(rep, args, c, settings)
            rep.line("socket_order_calls.final", not calls, calls=calls)
    finally:
        rep.line("alerts", True, alerts=alerts)
        await c.aclose()


def _mode_read_only(settings: Any) -> bool:
    try:
        return Path(settings.gateway_mode_file).read_text(encoding="utf-8") == "read_only\n"
    except (OSError, TypeError, ValueError):
        return False


async def clear_bootstrap(rep: Report, args: argparse.Namespace, c: Any, settings: Any) -> None:
    """Check 8 (see the module docstring). Writes only the real interlock file, by CAS."""
    import secrets as _secrets
    from datetime import datetime, timedelta, timezone

    from stock_agent.ibkr import write_interlock as wil

    real = Path(args.data_dir)
    path = real / "ibkr_orders.sqlite3.write-interlock"
    rec0, sha0 = rep.interlock

    def fail(why: str) -> None:
        rep.line("clear_bootstrap", False, why=why, cleared=False)

    if not str(args.by or "").strip() or len(str(args.proof or "").strip()) < 20:
        return fail("--by and a --proof of at least 20 characters are required")
    if rec0 is None or rec0.get("state") != wil.BOOTSTRAP:
        return fail("only a bootstrap_unproven interlock (a new epoch from init-orders-db) can be cleared in this "
                    f"release; this one is {None if rec0 is None else rec0.get('state')}")
    db = real / "ibkr_orders.sqlite3"
    if gaps := wil.never_admitted(db, rec0):     # risk (2): the REAL dir's original artefacts
        return fail("the epoch is not a complete, never-admitted init-orders-db epoch: " + "; ".join(gaps[:4]))
    if not rep.ok:
        return fail("an earlier check failed")
    if not _mode_read_only(settings):
        return fail("the Gateway health mode marker must read read_only for the bootstrap clear")
    inv = await asyncio.wait_for(c.bootstrap_inventory(), timeout=args.timeout)
    if not inv.get("ok"):
        return fail(f"the account is not provably empty: {wil.inventory_text(inv)}")
    try:   # risk on 533407f: the account summary is part of the final bounded proof
        await asyncio.wait_for(c.refresh_clear_summary(), timeout=args.timeout)
    except Exception as e:  # noqa: BLE001
        return fail(f"the account summary could not be re-read ({type(e).__name__})")
    from stock_agent.ibkr import mode_pin

    # Security 218be1e2 s.2(3): the clear binds the mode the BOT will run in (this process is
    # forced read-only), fixed by the pinned account + endpoint + regime; neither = unknown
    bind = {**c.bootstrap_binding(), "data_dir": os.path.realpath(str(real)),
            "allow_live": mode_pin.intended_allow_live(account=settings.account, host=settings.host,
                                                       port=settings.port, regime=settings.expected_regime)}
    if any(v is None for v in bind.values()):
        return fail("the account pin, endpoint or build is unknown")
    try:
        same = wil.file_sha256(path) == sha0
    except OSError:
        same = False
    first = datetime.fromisoformat(inv["first_read_at"])
    now = datetime.now(timezone.utc)
    if not same:
        return fail("the real interlock changed during the run")
    # no await from here to the CAS: risk (1) coherence (nothing moved since the first read,
    # same generation, 0..60 s monotonic), the real epoch re-read, the read_only mode
    if not _mode_read_only(settings) or c.session.connection_generation != inv["generation"] \
            or (now - first).total_seconds() > c.BOOTSTRAP_READ_S or (why := c.bootstrap_coherent(inv)) \
            or (why := "; ".join(wil.never_admitted(db, rec0)[:4])):
        return fail("the connection, the inventory, the epoch, the read_only mode or the 60 s bound did not hold "
                    "up to the write")
    # risk on 533407f: no earlier Boolean is consumed here. The summary was re-read after the
    # inventory (same generation, completed, pinned, monotonic age), the inventory is still
    # coherent through that await (bootstrap_coherent above), and the earlier checks ran on
    # this same connection generation.
    if why := c.clear_account_reason(generation=inv["generation"], since_mono=inv["t0_mono"],
                                     max_age_s=c.BOOTSTRAP_READ_S):
        return fail(f"the account summary does not prove the clear: {why}")
    if rep.checked_generation is None or rep.checked_generation != inv["generation"]:
        return fail("the connection changed after the earlier checks; run the dress again")
    if rep.checked_mono is None or not 0 <= time.monotonic() - rep.checked_mono <= c.BOOTSTRAP_READ_S:
        return fail("the earlier checks are older than the evidence window; run the dress again")
    try:
        rec = wil.cas(path, rec0["nonce"], wil.CLEARED, expect=wil.BOOTSTRAP, by=args.by, proof=args.proof,
                      prior_nonce=rec0["nonce"], run_id=_secrets.token_hex(8), binding=bind,
                      first_read_at=inv["first_read_at"], cleared_at=now.isoformat(),
                      inventory={k: inv[k] for k in ("positions", "open_orders", "executions", "generation")},
                      expires_at=(now + timedelta(seconds=wil.CLEAR_TTL_S)).isoformat())
    except Exception as e:  # noqa: BLE001
        return fail(f"the interlock write failed ({type(e).__name__})")
    rep.line("clear_bootstrap", True, cleared=True, state=wil.CLEARED, nonce=rec["nonce"], run_id=rec["run_id"],
             expires_at=rec["expires_at"], inventory=rec["inventory"],
             next="start the bot (it re-proves an empty account before arming writes), then approve-probe")


async def _raw(ib: Any, name: str, timeout: float, lock: Any = None) -> list[Any]:
    """``lock``: the adapter's lock for a request ib_async keys by a constant ("positions",
    "openOrders"), so this raw read never overlaps the adapter's own on one connection."""
    if lock is not None:
        async with lock:
            got = await asyncio.wait_for(getattr(ib, name)(), timeout=timeout)
    else:
        got = await asyncio.wait_for(getattr(ib, name)(), timeout=timeout)
    if not isinstance(got, (list, tuple)):
        raise TypeError(f"{name} gave {type(got).__name__}, not a list: unknown, not empty")
    return list(got)


async def inventories(rep: Report, args: argparse.Namespace, c: Any, ib: Any, account: str) -> None:
    """Each inventory must be a positive list answer from the Gateway (N5: None or any
    other answer is unknown, never empty), cross-checked against the adapter's view; with
    --expect-flat (the default) the account must also hold no position and no working
    order (any client). Executions use the adapter's strict journal path."""
    t = args.timeout
    try:
        raw = [p for p in await _raw(ib, "reqPositionsAsync", t, c._positions_lock)
               if getattr(p, "account", None) == account and float(p.position)]
        mine = await asyncio.wait_for(c.get_positions(), timeout=t)
        same = sorted(int(p.contract.conId) for p in raw) == sorted(int(p.con_id or 0) for p in mine) \
            if all(hasattr(p, "con_id") for p in mine) else len(raw) == len(mine)
        flat = not raw if args.expect_flat else True
        info: dict[str, Any] = {"count": len(raw), "adapter_count": len(mine), "matches_adapter": same,
                                "expect_flat": args.expect_flat}
        if args.detail:
            info["positions"] = [(p.symbol, p.qty) for p in mine]
        rep.line("positions", same and flat, **info)
    except Exception as e:  # noqa: BLE001
        rep.line("positions", False, error=f"{type(e).__name__}: {e}"[:300])
    try:
        raw = [x for x in await _raw(ib, "reqAllOpenOrdersAsync", t, c._open_lock)
               if getattr(x.order, "account", "") in ("", account)]
        mine = await asyncio.wait_for(c.list_orders("open"), timeout=t)
        flat = not raw and not mine if args.expect_flat else True
        rep.line("open_orders", flat, count=len(raw), adapter_count=len(mine), expect_flat=args.expect_flat,
                 by_status=sorted({str(getattr(o, "status", "?")) for o in mine}))
    except Exception as e:  # noqa: BLE001
        rep.line("open_orders", False, error=f"{type(e).__name__}: {e}"[:300])
    try:
        await asyncio.wait_for(c._journal_executions(strict=True), timeout=t)
        raw = [f for f in await _raw(ib, "reqExecutionsAsync", t)
               if getattr(f.execution, "acctNumber", "") == account]
        known = c.fills.exec_ids()
        missing = [f.execution.execId for f in raw if str(f.execution.execId) not in known]
        rep.line("executions", not missing, today=len(raw), journal=len(known), unjournaled=len(missing))
    except Exception as e:  # noqa: BLE001
        rep.line("executions", False, error=f"{type(e).__name__}: {e}"[:300])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--data-dir", default=os.environ.get("STOCK_DATA_DIR", ""), help="the real IBKR data dir")
    ap.add_argument("--account-file", default=None, help="private file holding the IBKR_ACCOUNT pin")
    ap.add_argument("--symbol", default="SPY", help="symbol for the refused 1-share orders")
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--detail", action="store_true", help="also print position symbols and quantities")
    ap.add_argument("--allow-holdings", dest="expect_flat", action="store_false",
                    help="do not require a flat account (default: no position, no working order)")
    ap.add_argument("--clear-bootstrap", action="store_true",
                    help="check 8: clear a new epoch's bootstrap_unproven interlock on proof of an empty account")
    ap.add_argument("--by", default="", help="operator name (with --clear-bootstrap)")
    ap.add_argument("--proof", default="", help="what the operator checked (with --clear-bootstrap)")
    args = ap.parse_args(argv)
    rep = Report()
    if not args.data_dir:
        rep.line("args", False, why="--data-dir or STOCK_DATA_DIR is required")
        print("RESULT FAIL")
        return 2
    data_dir = Path(args.data_dir)
    pin = read_pin(args.account_file) if args.account_file else None
    rep.secrets = [pin] if pin else []
    install_log_redaction(rep.secrets)
    from datetime import datetime, timezone

    rep.line("started", True, at=datetime.now(timezone.utc).isoformat())   # the bootstrap clear binds its first_read_at window
    lock = take_agent_lock(rep, data_dir)
    if lock is None:
        print("RESULT FAIL", flush=True)
        return 1
    try:
        return _run_locked(rep, args, data_dir)
    finally:
        lock.close()


def _run_locked(rep: Report, args: argparse.Namespace, data_dir: Path) -> int:
    probe_real_storage(rep, data_dir)
    with tempfile.TemporaryDirectory(prefix="ibkr-dress-") as tmp:
        scratch = Path(tmp)
        try:
            if data_dir.is_dir():
                interlock_line(rep, data_dir)
                scratch_copy(data_dir, scratch)
            os.environ["STOCK_DATA_DIR"] = str(scratch)       # anything else the config opens: scratch
            rep.line("scratch", True, copied=sorted(p.name for p in scratch.iterdir()))
            asyncio.run(rehearse(rep, args, scratch))
        except Exception as e:  # noqa: BLE001
            rep.line("run", False, error=f"{type(e).__name__}: {e}"[:400])
    print("RESULT PASS" if rep.ok else "RESULT FAIL", flush=True)
    return 0 if rep.ok else 1


if __name__ == "__main__":
    sys.exit(main())
