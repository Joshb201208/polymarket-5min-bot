"""Stage 2 entry-only operator pause. No Gateway connection or orders-store writes.

The two legacy markers are independent vetoes. A missing grant is the durable
default HOLD, including during an interrupted two-marker removal. The single
grant publication is the release commit point, never a marker unlink.

HOLD/expiry is effective for any entry that has not yet passed the socket gate;
an entry already past it may still be sent. Read back open orders and positions.

Follow-up, Stage 2 entry veto at the transport leaf: bind opening-frame identity
to the existing exact-frame token and recheck the grant and markers after the
journal fsync. Record a proven-unsent entry refusal without latching exits.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager, suppress
from datetime import date, datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid


ROOT = Path(__file__).resolve().parents[1]
ORDER_DB = "ibkr_orders.sqlite3"
PAUSE = "pause-trading"
GRANT = ".stage2-entry-release"
ORIGIN = ".stage2-pause-origin"
MAX_AGE = timedelta(days=7)
MAX_BYTES = 16384
HELD = "Stage 2 entries held (pause marker or no valid release grant)"
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


class Refused(Exception):
    pass


def _named_epoch(epoch: Path) -> bool:
    m = re.fullmatch(r"data-ibkr-stage2-(\d{4}-\d{2}-\d{2})", epoch.name)
    if m is None:
        return False
    try:
        date.fromisoformat(m[1])
    except ValueError:
        return False
    return True


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _clock() -> int:
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


def _stamp(value: str) -> datetime:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value):
        raise ValueError("use YYYY-MM-DDTHH:MM:SSZ")
    return datetime.fromisoformat(value)


def _read(path: Path) -> tuple[bytes, os.stat_result]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
            raise Refused("untrusted file")
        raw = f.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise Refused("oversized file")
        end = os.fstat(f.fileno())
        current = path.lstat()
        identity = lambda s: (s.st_dev, s.st_ino, s.st_mtime_ns, s.st_ctime_ns, s.st_size)
        if identity(st) != identity(end) or identity(st) != identity(current):
            raise Refused("file changed while reading")
        return raw, st


def _record(path: Path) -> dict:
    obj = json.loads(_read(path)[0])
    if not isinstance(obj, dict):
        raise Refused("not an object")
    return obj


def _sync(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _encode(obj: dict) -> bytes:
    return (json.dumps(obj, sort_keys=True, allow_nan=False) + "\n").encode()


def _publish(path: Path, raw: bytes, *, replace: bool = False) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".stage2-tmp-", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
            if replace:
                os.replace(tmp, path)
            else:
                os.link(tmp, path, follow_symlinks=False)
                tmp.unlink()
            _sync(path.parent)
        finally:
            with suppress(FileNotFoundError):
                tmp.unlink()


def _present(path: Path) -> bool:
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def _markers(epoch: Path) -> tuple[Path, Path]:
    return ROOT / "data" / PAUSE, epoch / PAUSE


def _grant_valid(epoch: Path) -> bool:
    try:
        g = _record(epoch / GRANT)
        st = epoch.stat()
        now = _now()
        start, end = datetime.fromisoformat(g["at"]), _stamp(g["expires"])
        mono = _clock()
        return (g["event"] == "release" and g["epoch"] == str(epoch)
                and g["epoch_id"] == [st.st_dev, st.st_ino]
                and g["boot_id"] == BOOT_ID.read_text().strip()
                and start <= now < end <= start + MAX_AGE
                and type(g["mono_start"]) is int and type(g["mono_end"]) is int
                and g["mono_start"] <= mono < g["mono_end"])
    except (OSError, ValueError, TypeError, KeyError, OverflowError, Refused):
        return False


def hold_reason(epoch: Path | None, stage: object) -> str | None:
    """Entry-only read. A named Stage 2 epoch stays held even after a config downgrade."""
    named = epoch is not None and _named_epoch(epoch)
    if str(stage).strip() != "2":
        return HELD if named else None
    try:
        if (not named or epoch.parent != ROOT
                or epoch.resolve(strict=True) != epoch
                or any(_present(p) for p in _markers(epoch)) or not _grant_valid(epoch)):
            return HELD
    except (OSError, ValueError, RuntimeError):
        return HELD
    return None


def broker_hold_reason(orders: object, settings: object) -> str | None:
    hw = getattr(orders, "_hw", None)
    epoch = Path(hw).parent if hw else None
    stage = getattr(settings, "entry_stage", 1)
    reason = hold_reason(epoch, stage)
    if reason or epoch is None or not _named_epoch(epoch):
        return reason
    # Do not admit on a visible rename while release is still fsyncing it (or
    # rolling it back). This lock is not held across the subsequent SDK call.
    from stock_agent.ibkr import write_interlock

    try:
        with write_interlock.mutex(_interlock(epoch)):
            return hold_reason(epoch, stage)
    except (OSError, RuntimeError):
        return HELD


def rearm_confirm_hold(orders: object, settings: object) -> str | None:
    """Risk on 59d1076 (R10), read only: the Stage 2 hold as the re-arm's first-entry
    confirmation sees it. Tolerated is exactly the deliberate state, positively verified
    under the interlock mutex: both pause markers present, trusted and well formed (the
    recorded install stamp and fingerprint, or the plain hold stamp when there is no install
    record), and no grant at all. Anything else (a grant present or unreadable, a marker
    missing, foreign, malformed or unreadable, a bad install record, not a canonical Stage 2
    epoch directly under the checkout, a mutex failure) holds. The deploy hold is not a
    bot-side input: the operator verifies it independently.

    Risk on 706a020 (R13): the check is unconditional. An open state (both pauses absent, or
    a valid grant, however correctly issued) is not the deliberate hold and refuses."""
    hw = getattr(orders, "_hw", None)
    epoch = Path(hw).parent if hw else None
    try:
        if (str(getattr(settings, "entry_stage", 1)).strip() != "2" or epoch is None
                or not _named_epoch(epoch) or epoch.parent != ROOT or epoch.resolve(strict=True) != epoch):
            return HELD
        from stock_agent.ibkr import write_interlock
        with write_interlock.mutex(_interlock(epoch)):
            return None if _deliberate_hold(epoch) else HELD
    except Exception:  # noqa: BLE001 - unknown, unreadable or a mutex failure: held
        return HELD


def _deliberate_hold(epoch: Path) -> bool:
    """Both markers well formed and no grant (raises on anything unreadable)."""
    try:
        (epoch / GRANT).lstat()
        return False                          # a grant (valid or not) is not the deliberate state
    except FileNotFoundError:
        pass
    proof = _origin(epoch) if _present(epoch / ORIGIN) else None
    expected = _encode(proof["stamp"]) if proof is not None else _encode({"state": "hold"})
    for label, path in zip(("global", "epoch"), _markers(epoch), strict=True):
        if proof is not None:
            if _fingerprint(path, stamp=expected) != proof["markers"][label]:
                return False
        elif _read(path)[0] != expected:
            return False
    return True


def _target(config: object, raw: str) -> Path:
    epoch = Path(raw)
    if str(epoch) != raw or epoch.parent != ROOT or not _named_epoch(epoch):
        raise Refused("expected a canonical Stage 2 epoch directly under the checkout")
    if (getattr(config, "BROKER", None) != "ibkr"
            or epoch.resolve(strict=True) != epoch or not epoch.is_dir()
            or Path(config.DATA_DIR).resolve(strict=True) != epoch):
        raise Refused("effective Config.DATA_DIR is not the expected IBKR Stage 2 epoch")
    for path in (epoch, ROOT / "data"):
        st = path.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
            raise Refused("untrusted pause directory")
    return epoch


@contextmanager
def _lock(path: Path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
            raise Refused("untrusted lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("lock contention") from None
        now = path.lstat()
        if (now.st_dev, now.st_ino) != (st.st_dev, st.st_ino):
            raise Refused("lock path changed")
        yield
    finally:
        os.close(fd)


def _stopped() -> None:
    out = subprocess.run(
        ["/usr/bin/systemctl", "show", "--all", "stock-agent.service",
         "--property=LoadState,ActiveState,MainPID,ControlPID,Job"],
        capture_output=True, text=True, timeout=5, check=True,
    )
    fields = dict(line.split("=", 1) for line in out.stdout.splitlines())
    if (fields.get("LoadState") != "loaded" or fields.get("ActiveState") not in {"inactive", "failed"}
            or fields.get("MainPID") != "0" or fields.get("ControlPID") != "0" or fields.get("Job") not in {"", "0"}):
        raise Refused("stock unit is not positively stopped")
    # The reviewed install excludes manual writers too. Catch a detached module process
    # without logging command lines; the epoch's own agent.lock independently excludes it.
    for path in Path("/proc").iterdir():
        if not path.name.isdecimal() or int(path.name) == os.getpid():
            continue
        try:
            argv = (path / "cmdline").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            continue
        if {b"stock_agent", b"stock_agent.__main__", b"stock_agent.ibkr_operator"}.intersection(argv) or any(
                arg.endswith((b"/stock_agent/__main__.py", b"/stock-agent")) for arg in argv):
            raise Refused("stock writer process present")


def _fingerprint(path: Path, *, stamp: bytes | None = None) -> dict:
    raw, st = _read(path)
    if stamp is not None and raw != stamp:
        raise Refused("a pause marker does not have the recorded install stamp")
    return {"device": st.st_dev, "inode": st.st_ino, "mtime_ns": st.st_mtime_ns,
            "sha256": hashlib.sha256(raw).hexdigest()}


def _origin(epoch: Path) -> dict:
    obj = _record(epoch / ORIGIN)
    stamp = obj["stamp"]
    if (stamp["epoch"] != str(epoch) or not stamp["install_id"]
            or not isinstance(stamp["at"], str) or set(obj["markers"]) != {"global", "epoch"}):
        raise Refused("install provenance invalid")
    return obj


def _audit(epoch: Path, row: dict) -> None:
    _publish(epoch / (".stage2-pause-audit-" + row["operation"]), _encode(row))


def _install(epoch: Path, args: argparse.Namespace, row: dict) -> None:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", args.install_id):
        raise Refused("invalid install id")
    with _lock(epoch / "agent.lock"):
        _stopped()
        if _present(epoch / ORIGIN) or _present(epoch / GRANT):
            raise Refused("existing Stage 2 provenance or grant")
        paths = _markers(epoch)
        before = [_fingerprint(p) if _present(p) else None for p in paths]
        if args.adopt_existing != (before[0] is not None) or (before[1] and not args.adopt_existing):
            raise Refused("explicit stopped adoption required for a preexisting marker")
        stamp = {"epoch": str(epoch), "install_id": args.install_id, "at": row["at"]}
        _audit(epoch, dict(row, stamp=stamp, prior=before, adopted=args.adopt_existing))
        _stopped()
        for path, prior in zip(paths, before, strict=True):
            if prior is not None and _fingerprint(path) != prior:
                raise Refused("marker changed during adoption")
            _publish(path, _encode(stamp), replace=prior is not None)
        proof = {"stamp": stamp, "markers": dict(zip(("global", "epoch"), map(_fingerprint, paths), strict=True))}
        _publish(epoch / ORIGIN, _encode(proof))
        if _origin(epoch) != proof:
            raise RuntimeError("install provenance readback failed")


def _valid_stage(epoch: Path, config: object) -> None:
    from stock_agent.ibkr import stage2_envelope
    from stock_agent.ibkr.entry_fence import entry_stage
    from stock_agent.ibkr_operator import _read_only_store

    if entry_stage(config.IBKR_ENTRY_STAGE) != 2:
        raise Refused("configured stage is not 2")
    if not stat.S_ISREG((epoch / ORDER_DB).lstat().st_mode):
        raise Refused("orders DB is not a regular file")
    store = _read_only_store(epoch / ORDER_DB)
    try:
        state = store._fence_row(store._db)
        if state.get("stage") != 2 or store._rollback_reason(store._db):
            raise Refused("durable stage 2 or high-water proof missing")
        stage2_envelope.from_dict(state.get("envelope"))
    finally:
        store.close()


def _revoke(epoch: Path) -> None:
    path = epoch / GRANT
    if _present(path):
        # Preserve even a damaged record without reading or following it.
        # The history name is never treated as a grant.
        path.rename(epoch / (".stage2-pause-revoked-" + uuid.uuid4().hex))
    _sync(epoch)


def _restore(epoch: Path) -> None:
    """Never adopt an existing foreign marker, or depend on the orders store."""
    proof = None
    with suppress(OSError, ValueError, TypeError, KeyError, Refused):
        proof = _origin(epoch)
    failures = []
    for label, path in zip(("global", "epoch"), _markers(epoch), strict=True):
        try:
            if not _present(path):
                stamp = proof["stamp"] if proof else {"state": "hold"}
                _publish(path, _encode(stamp))
                if proof:
                    proof["markers"][label] = _fingerprint(path)
            _sync(path.parent)
        except (OSError, Refused) as exc:
            failures.append(exc)
    if failures:
        raise failures[0]
    if proof:
        _publish(epoch / ORIGIN, _encode(proof), replace=True)


def _interlock(epoch: Path) -> Path:
    return epoch / (ORDER_DB + ".write-interlock")


def _hold(epoch: Path, row: dict) -> None:
    # Each operation independently attempts containment even if the other fails.
    try:
        _revoke(epoch)
    finally:
        _restore(epoch)
    if _present(epoch / GRANT) or not all(_present(p) for p in _markers(epoch)):
        raise RuntimeError("HOLD readback failed")
    _audit(epoch, row)


def _release(epoch: Path, config: object, args: argparse.Namespace, row: dict) -> None:
    from stock_agent.ibkr import write_interlock

    end = _stamp(args.expires)
    if not _now() < end <= _now() + MAX_AGE or _present(epoch / GRANT):
        raise Refused("invalid expiry or prior grant; use hold before a fresh release")
    if getattr(args, "rearm_release", None) is not None:
        # lead on 706a020 (R12, Option X): no grant binds or opens a re-armed run
        raise Refused("a re-armed run never opens its writes: no grant binds a re-arm (--rearm-release is "
                      "refused); stop it to the all-writes hold and use the audited return to normal")
    _valid_stage(epoch, config)
    proof = _origin(epoch)
    owned = list(zip(("global", "epoch"), _markers(epoch), strict=True))

    def verify(label: str, path: Path) -> None:
        if _fingerprint(path, stamp=_encode(proof["stamp"])) != proof["markers"][label]:
            raise Refused("a pause marker is not the recorded install marker")

    for label, path in owned:
        verify(label, path)
    gpath = epoch / GRANT
    with write_interlock.mutex(_interlock(epoch), timeout_s=write_interlock.MUTEX_OPERATOR_S):
        now, mono, eid = _now(), _clock(), epoch.stat()
        if not now < end <= now + MAX_AGE:
            raise Refused("release deadline expired")
        grant = dict(row, at=now.isoformat(), expires=args.expires, epoch_id=[eid.st_dev, eid.st_ino],
                     boot_id=BOOT_ID.read_text().strip(), mono_start=mono,
                     mono_end=mono + int((end - now) / timedelta(microseconds=1)) * 1000)
        _audit(epoch, dict(grant, event="release-prepared", stamp=proof["stamp"]))
        try:
            for label, path in owned:
                verify(label, path)
                path.unlink()
                _sync(path.parent)
            if any(_present(path) for _, path in owned) or _now() >= end or _clock() >= grant["mono_end"]:
                raise Refused("marker changed or release deadline expired")
            _publish(gpath, _encode(grant))  # final commit; readers at the wire share this mutex
            if not _grant_valid(epoch) or any(_present(path) for _, path in owned):
                raise RuntimeError("release readback failed")
        except Exception:
            try:
                _revoke(epoch)
            finally:
                _restore(epoch)
            raise


def main(argv: list[str] | None = None, *, config: object | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--epoch", required=True, help="canonical effective Stage 2 DATA_DIR")
    parser.add_argument("--by", required=True, help="non-secret operator identifier")
    verbs = parser.add_subparsers(dest="action", required=True)
    install = verbs.add_parser("install-hold")
    install.add_argument("--install-id", required=True)
    install.add_argument("--adopt-existing", action="store_true")
    release = verbs.add_parser("release")
    release.add_argument("--expires", required=True, type=str)
    release.add_argument("--rearm-release", default=None,
                         help="refused since 706a020 (R12): no grant binds or opens a re-armed run")
    verbs.add_parser("hold")
    args = parser.parse_args(argv)
    try:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", args.by):
            parser.error("--by must be a non-secret identifier")
        if args.action == "release":
            try:
                _stamp(args.expires)
            except ValueError:
                parser.error("--expires must be YYYY-MM-DDTHH:MM:SSZ")
        if config is None:
            from stock_agent.ibkr_operator import _load_config
            config = _load_config()
        epoch = _target(config, args.epoch)
        row = dict(event=args.action, epoch=str(epoch), operation=uuid.uuid4().hex,
                   by=args.by, uid=os.geteuid(), at=_now().isoformat())
        with _lock(ROOT / "data" / "deploy.lock"):
            if args.action == "hold":
                _hold(epoch, row)
            elif args.action == "release":
                _release(epoch, config, args, row)
            else:
                _install(epoch, args, row)
    except (Refused, FileNotFoundError, ValueError, KeyError):
        print("STAGE2 PAUSE ACTION NOT VERIFIED", file=sys.stderr)
        return 4 if args.action == "hold" else 1
    except Exception:  # no private paths, configuration or exception text on the console
        print("STAGE2 PAUSE ACTION NOT VERIFIED: CONTAIN AND RECONCILE; DO NOT RETRY", file=sys.stderr)
        return 4
    print({"install-hold": "STAGE2 INSTALL HOLD PASS", "hold": "STAGE2 DURABLE HOLD PASS",
           "release": "STAGE2 RELEASE PASS"}[args.action])
    if args.action == "hold":
        print("READ BACK OPEN ORDERS AND POSITIONS AFTER HOLD.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
