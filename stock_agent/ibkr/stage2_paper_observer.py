"""One-shot, read-only Stage 2 PAPER activation evidence. Never live OBS3."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import grp
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import pwd
import re
import secrets
import stat
import sys
import time

from stock_agent.ibkr import stage2_observer as live
from stock_agent.ibkr.first_contact import ReadOnlyIb, Report, Settings, StepTimeout, _Runner


ROOT = Path(__file__).resolve().parents[2]
RUNTIME = Path("/run/ibkr-stage2-paper")
VIEW = RUNTIME / "view"
PIN = RUNTIME / "observer.json"
MANIFEST = RUNTIME / "view-manifest.json"
SELF_NETNS = Path("/proc/self/ns/net")
USER = "ibkr-stage2-paper-obs"
ENGINE_USER = "ibkr-stage2-paper"
UNIT = "0::/system.slice/ibkr-stage2-paper-observer.service"
HOST, PORT, ENGINE, CLIENT = "127.0.0.1", 4002, 93, 94
MAX_SECONDS = 600
UTC = timezone.utc
WORKING = frozenset({"PreSubmitted", "Submitted"})
HELD_STATUSES = frozenset({"PreSubmitted", "Inactive"})
SAFE_STATUSES = WORKING | HELD_STATUSES | {"ApiPending", "PendingSubmit", "PendingCancel", "Filled",
                                           "Cancelled", "ApiCancelled"}
PIN_FIELDS = frozenset({"schema", "mode", "broker", "host", "port", "engine_client", "allow_live",
                        "expected_regime", "account", "account_fp", "head", "config_sha256", "epoch", "cutoff_utc",
                        "network_ns_dev", "network_ns_ino", "view_manifest_sha256"})
require = live._require
Hold = live.Hold


class InconclusiveHoldReason(RuntimeError):
    pass


class HoldForReview(RuntimeError):
    pass


class PaperCutoff(Hold):
    pass


@dataclass(frozen=True, repr=False)
class Profile:
    account: str
    account_fp: str
    head: str
    config_sha256: str
    manifest_sha256: str
    regime: str
    epoch: Path
    cutoff: datetime
    netns: tuple[int, int]


def _unique_pairs(pairs):
    row = dict(pairs)
    require(len(row) == len(pairs), "duplicate Paper profile field")
    return row


def _profile(raw: bytes) -> Profile:
    p = json.loads(raw, object_pairs_hook=_unique_pairs)
    require(type(p) is dict and p.keys() == PIN_FIELDS, "Paper profile fields do not match")
    require((p["schema"], p["mode"], p["broker"], p["host"], p["port"], p["engine_client"])
            == ("stage2-paper-observer-v1", "PAPER", "ibkr", HOST, PORT, ENGINE)
            and type(p["port"]) is type(p["engine_client"]) is int and p["allow_live"] is False
            and p["expected_regime"] in {"cash", "regt"}
            and re.fullmatch(r"DU[0-9]{6,10}", p["account"]), "Paper-only profile or identity does not match")
    require(_hex(p["head"], 40) and _hex(p["config_sha256"], 64) and _hex(p["view_manifest_sha256"], 64),
            "Paper build or configuration digest is invalid")
    require(_hex(p["account_fp"], 64), "Paper durable account fingerprint pin is invalid")
    require(re.fullmatch(rf"{re.escape(str(VIEW))}/data-ibkr-stage2-paper-[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}",
                         p["epoch"]), "Paper epoch is not in the dedicated view")
    cutoff = datetime.strptime(p["cutoff_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    require(_utc(cutoff) == p["cutoff_utc"], "Paper cutoff is not canonical UTC")
    netns = p["network_ns_dev"], p["network_ns_ino"]
    require(all(type(n) is int and n > 0 for n in netns), "invalid pinned host network namespace")
    return Profile(p["account"], p["account_fp"], p["head"], p["config_sha256"], p["view_manifest_sha256"], p["expected_regime"],
                   Path(p["epoch"]), cutoff, netns)


def _utc(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hex(value, length):
    return isinstance(value, str) and re.fullmatch(rf"[a-f0-9]{{{length}}}", value) and int(value, 16)


def _read_pinned(path: Path, limit: int) -> bytes:
    require(path.resolve(strict=True) == path, "unsafe Paper profile path")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and st.st_gid == os.getegid()
                and stat.S_IMODE(st.st_mode) == 0o440 and st.st_nlink == 1, "unsafe Paper profile file")
        raw = f.read(limit + 1)
        end = path.lstat()
        require(len(raw) <= limit and (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                == (end.st_dev, end.st_ino, end.st_size, end.st_mtime_ns, end.st_ctime_ns),
                "Paper profile changed while reading")
        return raw


def _verify_view(raw: bytes, p: Profile):
    # Ops generates this private pin from the reviewed git archive; the mount is an
    # extracted archive rather than a writable Git worktree. Refuse unlisted files.
    require(hashlib.sha256(raw).hexdigest() == p.manifest_sha256, "Paper view manifest digest differs")
    m = json.loads(raw, object_pairs_hook=_unique_pairs)
    require(type(m) is dict and m.keys() == {"head", "archive_sha256", "files"} and m["head"] == p.head
            and _hex(m["archive_sha256"], 64) and type(m["files"]) is dict and m["files"],
            "Paper view manifest is invalid")
    tracked = m["files"]
    overlays = {"data", p.epoch.name}
    allowed_dirs = {"."}
    for path, digest in tracked.items():
        parts = path.split("/")
        require(all(part not in {"", ".", "..", ".git"} for part in parts) and parts[0] not in overlays
                and _hex(digest, 64), "Paper archive path or digest is invalid")
        allowed_dirs.update(parent.as_posix() for parent in Path(path).parents)
    require("stock_agent/ibkr/stage2_paper_observer.py" in tracked, "Paper observer is absent from archive manifest")
    actual = set()

    def walk_error(exc):
        raise exc

    for directory, dirs, names in os.walk(VIEW, onerror=walk_error):
        base = Path(directory)
        if base == VIEW:
            dirs[:] = [n for n in dirs if n not in overlays]
        for name in dirs:
            sub = base / name
            require(not sub.is_symlink() and sub.relative_to(VIEW).as_posix() in allowed_dirs,
                    "unlisted or linked directory in Paper archive view")
        for name in names:
            path = base / name
            rel = path.relative_to(VIEW).as_posix()
            require(rel in tracked and stat.S_ISREG(path.lstat().st_mode),
                    "unlisted or linked file in Paper archive view")
            with path.open("rb") as f:
                require(hashlib.file_digest(f, "sha256").hexdigest() == tracked[rel], "Paper view file digest differs")
            actual.add(rel)
    require(actual == tracked.keys(), "Paper view is missing approved archive files")


def _scope(now: datetime) -> Profile:
    # Deployment checks the unit's ordered settings, listener ownership, and two-way
    # no-forwarding proofs separately. A Paper socket is never used to infer them.
    require(ROOT == VIEW and os.geteuid() == pwd.getpwnam(USER).pw_uid != 0
            and os.getegid() == grp.getgrnam(USER).gr_gid != 0
            and live.SELF_CGROUP.read_text(encoding="ascii").splitlines() == [UNIT]
            and re.fullmatch(r"[a-f0-9]{32}", os.environ.get("INVOCATION_ID", ""))
            and int(os.environ["INVOCATION_ID"], 16), "not in the dedicated Paper observer unit")
    p = _profile(_read_pinned(PIN, 4096))
    actual = SELF_NETNS.stat()
    require((actual.st_dev, actual.st_ino) == p.netns, "Paper service is not in the pinned host network namespace")
    require(now < p.cutoff, "Paper cutoff elapsed")
    for path in (VIEW, VIEW / "data", p.epoch):
        require(path.resolve(strict=True) == path and path.is_dir() and os.statvfs(path).f_flag & os.ST_RDONLY,
                "Paper checkout and stores are not mounted read-only")
    _verify_view(_read_pinned(MANIFEST, 512 * 1024), p)
    return p


def _ledger(p: Profile, pair: tuple | None = None, *, terminal: live.Order | None = None,
            at: datetime | None = None) -> bool:
    """Use a read-only transaction on the isolated epoch, never initialize it."""
    from stock_agent.ibkr import stage2_envelope, write_interlock
    from stock_agent.ibkr_operator import _read_only_store

    require(os.statvfs(p.epoch).f_flag & os.ST_RDONLY, "Paper epoch mount is not read-only")
    path = p.epoch / "ibkr_orders.sqlite3"
    engine_uid = pwd.getpwnam(ENGINE_USER).pw_uid
    require(engine_uid != 0 and engine_uid != os.geteuid(), "Paper writer and observer identities are not distinct")
    for f in (path, *(Path(str(path) + suffix) for suffix in ("-wal", "-shm", ".hw"))):
        if f == path or os.path.lexists(f):
            st = f.lstat()
            require(stat.S_ISREG(st.st_mode) and st.st_uid == engine_uid and st.st_nlink == 1,
                    "unsafe Paper order-store path")
    store = _read_only_store(path)
    try:
        db = store._db
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        fence = store._fence_row(db)
        require(fence["stage"] == 2 and not store._rollback_reason(db)
                and stage2_envelope.from_dict(fence["envelope"]).step == 1,
                "Paper Step 1 durable state is not proved")
        epoch_row = db.execute("SELECT value FROM adapter_state WHERE key=?", (write_interlock.EPOCH_KEY,)).fetchone()
        _envelope_pin(p, fence["envelope"], epoch_row[0] if epoch_row else None)
        require(not (store.pending_latches() or store.foreign_open() or store.quarantined()
                     or store.open_intents() or store.open_sell_intents()), "Paper durable activity remains unresolved")
        send_rows = tuple(db.execute("SELECT client_order_id,client_id,con_id,side FROM send_log WHERE kind='send'"))
        id_rows = tuple(db.execute("SELECT client_order_id,client_id,order_id,perm_id FROM orders"))
        sends, ids = set(send_rows), set(id_rows)
        require(len(sends) == len(send_rows) and len(ids) == len(id_rows), "Paper durable order identity is ambiguous")
        if pair is None:
            require(not (sends or ids), "Paper epoch is not an unused attempt")
            return True
        wanted_sends = {(o.ref, ENGINE, o.con, o.action.lower()) for o in pair}
        wanted_ids = {(o.ref, ENGINE, o.id, o.perm) for o in pair}
        require(sends <= wanted_sends and ids <= wanted_ids, "Paper ledger contains an unrelated send or order")
        groups = store.bracket_groups(open_only=False)
        if len(groups) != 1:
            return False
        group = groups[0]
        parent, stop = pair
        require(group.get("closed_at") is None and group["ref"] == parent.ref
                and (group["parent_id"], group["stop_id"]) == (parent.id, stop.id)
                and (group["parent_perm"], group["stop_perm"]) == (parent.perm, stop.perm)
                and (group["tp_id"], group["tp_perm"], live._decimal(group["tp_price"])) == (0, 0, 0),
                "Paper bracket group does not match the observed pair")
        require(group.get("stop_transmit") is True, "durable Paper final-stop transmit provenance is not proved")
        if terminal is not None and not terminal.hold_carried:
            scope = live.Scope(p.epoch, p.head, p.config_sha256, p.account, ENGINE)
            if not live._durable_parent_matches(group.get("parent_fill"), terminal, scope, parent.id, at):
                return False
        return sends == wanted_sends and ids == wanted_ids and live._durable_oca_matches(stop, group.get("oca_seen"))
    finally:
        store.close()


def _envelope_pin(p: Profile, envelope, epoch_id):
    """Match the current bootstrap epoch and the root-owned expected MAC digest."""
    from stock_agent.ibkr.stage2_envelope import account_fp_hex

    require(type(envelope) is dict and (envelope.get("account_mode"), envelope.get("account_regime"),
                                       envelope.get("endpoint_port")) == ("paper", p.regime, PORT)
            and type(envelope.get("endpoint_port")) is int, "durable Paper envelope scope differs from the profile")
    require(isinstance(epoch_id, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", epoch_id)
            and envelope.get("epoch_id") == epoch_id, "durable Paper envelope epoch differs from the store")
    try:
        fp = account_fp_hex(envelope.get("account_fp"))
    except ValueError:
        raise Hold("durable Paper envelope account fingerprint is invalid") from None
    require(hmac.compare_digest(fp, p.account_fp), "durable Paper envelope account pin does not match")


def _key(o):
    return o.client, o.id, o.perm


def _prefill(opened, positions, completed, executions):
    require(not (positions or completed or executions), "Paper fill or disposition preceded positive prefill evidence")
    if len(opened) != 2:
        return None
    parents = [o for o in opened if o.action == "BUY"]
    require(len(parents) == 1, "Paper bracket has no unique working BUY")
    parent = parents[0]
    stop = next(o for o in opened if o is not parent)
    require(parent.client == stop.client == ENGINE and stop.id != parent.id and stop.perm != parent.perm
            and parent.ref and stop.ref == parent.ref + "-sl" and parent.parent == parent.parent_perm == 0
            and parent.model == stop.model == ""
            and parent.kind == "LMT" and parent.tif == "DAY" and parent.status in WORKING
            and parent.qty == parent.remaining == 1 and parent.filled == 0 and live._held_tokens(parent.why_held) == (),
            "Paper parent is not an exact unfilled one-share BUY")
    require(_attached(parent, stop) and stop.qty == stop.remaining == 1 and stop.filled == 0,
            "Paper child is not the exact attached one-share stop")
    require(_unique_oca(stop, opened), "Paper stop OCA echo is ambiguous or shares its group")
    return parent, stop


def _positive_parent_hold(stop, tokens):
    # A locate indicates an unrelated hold; trigger alone describes a resting stop.
    return stop.status in HELD_STATUSES and tokens in (("child",), ("child", "trigger"))


def _unique_oca(stop, opened):
    return live._single_stop_oca(stop, opened)


def _attached(parent, stop):
    return (stop.client == ENGINE and stop.action == "SELL" and stop.kind == "STP" and stop.tif == "GTC"
            and stop.con == parent.con and stop.parent == parent.id and stop.parent_perm in (0, parent.perm)
            and 0 < stop.stop < parent.limit)


def _protected(pair, opened, positions, completed, executions, armed_at, cutoff):
    parent, held = pair
    stops = [o for o in opened if o.action == "SELL"]
    require(len(stops) == 1 and _key(stops[0]) == _key(held), "Paper linked stop missing or extra all-client SELL")
    stop = stops[0]
    require(_attached(parent, stop) and stop.ref == held.ref and stop.stop == held.stop
            and (stop.group, stop.oca_type) == (held.group, held.oca_type) and _unique_oca(stop, opened)
            and stop.qty == 1 and stop.filled == 0 and stop.remaining == 1,
            "Paper protective stop shape, quantity or linkage differs")
    require(len(completed) <= 1 and all(o.perm == parent.perm and o.ref == parent.ref for o in completed)
            and all(o == stop or _key(o) == _key(parent) for o in opened), "unexpected Paper order disposition")
    if not completed:
        return None
    fill = completed[0]
    require(fill.status == "Filled" and fill.action == "BUY" and fill.kind == parent.kind and fill.tif == parent.tif
            and fill.qty == fill.filled == 1 and fill.con == parent.con
            and fill.id in (0, parent.id) and fill.client in (0, ENGINE) and fill.model == stop.model == ""
            and fill.status_identity in (None, (ENGINE, parent.id)), "Paper BUY is not terminal filled exactly one")
    if not positions or not executions or len(opened) != 1:
        return None
    require(positions == (live.Position(parent.con, Decimal(1)),) and len(executions) == 1,
            "Paper BUY execution and independent position do not reconcile")
    (execution,) = executions
    require((execution.perm, execution.con, execution.side, execution.quantity, execution.model,
             execution.client, execution.order_id, execution.ref)
            == (parent.perm, parent.con, "BOT", 1, "", ENGINE, parent.id, parent.ref)
            and isinstance(execution.at, datetime) and execution.at.tzinfo
            and armed_at <= execution.at < cutoff, "Paper BUY execution is not attributed to this order and slot")
    return fill, stop


def _account(p, values, summary):
    from stock_agent.ibkr.client import _norm_regime

    require(isinstance(values, (list, tuple)) and isinstance(summary, (list, tuple))
            and all(r.account == p.account for r in (*values, *summary)), "Paper account data is incomplete or foreign")
    require({_norm_regime(str(r.value)) for r in values if r.tag == "TradingType-S"} == {p.regime}
            and {str(r.value).lower() for r in values if r.tag == "AccountReady"} == {"true"},
            "Paper broker account regime or readiness differs from the pin")
    settled = [r.value for r in summary if r.tag == "SettledCash" and r.currency == "USD"]
    require(len(settled) == 1 and live._decimal(settled[0]) > 0, "positive simulated USD SettledCash not proved")


async def _observe(raw, p: Profile, emit, now, mono, sleep=asyncio.sleep):
    from ib_async.ib import StartupFetch

    scope = live.Scope(p.epoch, p.head, p.config_sha256, p.account, ENGINE)
    settings = Settings(account=p.account, host=HOST, port=PORT, client_id=CLIENT, step_timeout=8,
                        deadline_s=min(MAX_SECONDS, (p.cutoff - now()).total_seconds()))
    ib = ReadOnlyIb(raw)
    rep = Report()
    run = _Runner(ib, settings, rep, now, mono)
    cb = live._OrderCallbacks(raw.wrapper)
    event = ib.errorEvent

    def on_error(_req, code, *_):
        rep.errors.append((code, ""))

    def connected():
        require(ib.isConnected() and all(code in live.INFO_CODES for code, _ in rep.errors),
                "Paper disconnect or unapproved broker callback")

    def expired():
        return now() >= p.cutoff or run.left() <= 0

    def clean():
        connected()
        if expired():
            raise PaperCutoff("Paper observation cutoff elapsed")

    async def read(name, *args):
        try:
            value = await run.call(name, getattr(ib, name), *args)
        except StepTimeout:
            clean()
            raise
        clean()
        return value

    sequence = 0
    nonce, parent_token, stop_token = (secrets.token_hex(16) for _ in range(3))
    group_key = secrets.token_bytes(32)

    def receipt(phase, *, at=None, **data):
        nonlocal sequence
        if at is None:
            clean()
            at = now()
        sequence += 1
        emit("PAPEROBS1 " + json.dumps(dict(schema="paperobs1", phase=phase, sequence=sequence, run=nonce,
                                            utc=_utc(at), head=p.head, config_sha256=p.config_sha256,
                                            paper_account_match=True, **data), separators=(",", ":"), sort_keys=True))

    def echo(o, *, role, token, linked=None):
        def qty(q):
            return format(q.normalize(), "f")

        require(p.account not in o.group, "Paper OCA label includes the private account pin")
        held = live._held_tokens(o.why_held) if o.hold_carried else ("not-carried",)
        return dict(role=role, token=token, parent_token=linked, direction=o.action, kind=o.kind, tif=o.tif,
                    total=qty(o.qty), filled=qty(o.filled), remaining=None if o.status == "Filled" else qty(o.remaining),
                    status=o.status if o.status in SAFE_STATUSES else "unrecognized_or_redacted",
                    held_tokens=held if held is not None else ("unknown",), **live._oca_receipt(o, group_key))

    def prefill_receipt(phase, pair, *, at=None):
        parent, stop = pair
        receipt(phase, at=at, all_client_sell_count=1, position="0",
                orders=[echo(parent, role="buy", token=parent_token),
                        echo(stop, role="stop", token=stop_token, linked=parent_token)])

    def inconclusive(ambiguous):
        pending_pair, at = ambiguous
        prefill_receipt("inconclusive_hold_reason", pending_pair, at=at)
        raise InconclusiveHoldReason

    async def book():
        positions = live._positions(await read("reqPositionsAsync"), scope)
        executions = live._executions(await read("reqExecutionsAsync"), scope)
        cb.opens = []
        try:
            cached = await read("reqAllOpenOrdersAsync")
            opens = cb.opens
        finally:
            cb.opens = None
        require(len(cached) == len(opens), "Paper all-client callback capture is incomplete")
        done = live._orders(await read("reqCompletedOrdersAsync", False), scope, current=False)
        if positions != live._positions(await read("reqPositionsAsync"), scope) or executions != live._executions(
                await read("reqExecutionsAsync"), scope):
            return None
        return opens, positions, executions, cb.add_terminal_evidence(done)

    event += on_error
    try:
        require(run.left() > 0, "Paper cutoff elapsed")
        await run.call("connectAsync", ib.connectAsync, HOST, PORT, clientId=CLIENT, timeout=7, readonly=True,
                       account=p.account, raiseSyncErrors=True, fetchFields=StartupFetch.ACCOUNT_UPDATES)
        clean()
        require(list(ib.managedAccounts()) == [p.account], "Paper broker account does not match the DU pin")
        clock = await read("reqCurrentTimeAsync")
        require(isinstance(clock, datetime) and clock.tzinfo and abs((now() - clock).total_seconds()) <= 10,
                "Paper broker clock is not current")
        _account(p, ib.accountValues(), await read("accountSummaryAsync"))
        baseline = await book()
        require(baseline is not None and not any(baseline), "Paper broker baseline is not empty and stable")
        armed_at = now().replace(microsecond=0)
        receipt("ready", account_regime_match=True, settled_usd_positive=True)
        pair, ambiguous = None, None
        while True:
            try:
                clean()
                current = await book()
            except PaperCutoff:
                if pair is None and ambiguous is not None:
                    inconclusive(ambiguous)
                raise
            if current is not None:
                rows, positions, executions, done = current
                if pair is None:
                    if (positions or executions or done) and ambiguous is not None:
                        inconclusive(ambiguous)
                    require(not (positions or executions or done), "Paper fill or disposition preceded positive prefill evidence")
                require(len(rows) <= 2, "additional Paper orders visible across clients")
                opened = cb.snapshot(rows, scope)
                if opened is not None:
                    if pair is None:
                        candidate = _prefill(opened, positions, done, executions)
                        if candidate:
                            require(ambiguous is None or tuple(map(_key, ambiguous[0])) == tuple(map(_key, candidate)),
                                    "Paper parent or child identity changed between observations")
                            reason = live._held_tokens(candidate[1].why_held)
                            if _positive_parent_hold(candidate[1], reason):
                                pair = candidate
                                prefill_receipt("prefill", pair)
                            elif reason not in ((), ("trigger",)):
                                prefill_receipt("hold_for_review", candidate)
                                raise HoldForReview
                            else:
                                ambiguous = candidate, now()
                    else:
                        result = _protected(pair, opened, positions, done, executions, armed_at, p.cutoff)
                        if result:
                            fill, stop = result
                            orders = [echo(fill, role="buy", token=parent_token),
                                      echo(stop, role="stop", token=stop_token, linked=parent_token)]
                            if (not live._terminal_reason_clear(fill, allow_not_carried=True)
                                    or live._held_tokens(stop.why_held) not in ((), ("trigger",))):
                                receipt("hold_for_review", all_client_sell_count=1, position="1", buy_execution="1",
                                        orders=orders)
                                raise HoldForReview
                            if stop.status in WORKING and _ledger(p, pair, terminal=fill, at=now()):
                                receipt("protected", all_client_sell_count=1, position="1", buy_execution="1",
                                        orders=orders)
                                return
            await sleep(min(0.25, max(0, run.left())))
    finally:
        event -= on_error
        cb.close()
        ib.disconnect()


def main(argv=None) -> int:
    previous = logging.root.manager.disable
    logging.disable(max(previous, logging.CRITICAL))
    try:
        require(not (sys.argv[1:] if argv is None else argv), "Paper observer accepts no options or overrides")
        now = lambda: datetime.now(UTC)
        p = _scope(now())
        _ledger(p)
        from stock_agent.ibkr.ib_api import make_ib

        asyncio.run(_observe(make_ib(), p, lambda line: print(line, flush=True), now, time.monotonic))
        print("STAGE2 PAPER OBSERVER PAPER-EVIDENCE-COMPLETE", flush=True)
        return 0
    except InconclusiveHoldReason:
        print("STAGE2 PAPER OBSERVER INCONCLUSIVE-ON-HOLD-REASON", flush=True)
        return 2
    except HoldForReview:
        print("STAGE2 PAPER OBSERVER HOLD-FOR-REVIEW", flush=True)
        return 2
    except Hold as exc:
        print(f"STAGE2 PAPER OBSERVER HOLD: {exc}", file=sys.stderr, flush=True)
        return 1
    except Exception:
        print("STAGE2 PAPER OBSERVER HOLD: required Paper observation not verified", file=sys.stderr, flush=True)
        return 1
    finally:
        logging.disable(previous)


if __name__ == "__main__":
    raise SystemExit(main())
