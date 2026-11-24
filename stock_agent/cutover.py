"""Broker cut-over: archive the Alpaca book, start a fresh IBKR epoch, restore for rollback.

Ruling I8 (a new book, histories never mix) with scheduler_deploy_engineer's layout:
the IBKR epoch lives in its OWN, initially empty ``DATA_DIR``; the Alpaca ``DATA_DIR`` is
never written by IBKR code.  Rollback is ``BROKER=alpaca`` with the Alpaca ``DATA_DIR``;
``restore`` puts the archived files back only if that directory was damaged or changed.

    python -m stock_agent.cutover archive --data-dir ALPACA_DIR [--out ARCHIVE_DIR]
    python -m stock_agent.cutover verify  --archive ARCHIVE_DIR
    python -m stock_agent.cutover start   --data-dir IBKR_DIR --archive ARCHIVE_DIR
    python -m stock_agent.cutover restore --data-dir ALPACA_DIR --archive ARCHIVE_DIR

Every command that touches a data directory takes that directory's ``agent.lock``
(non-blocking, exclusive: the same lock the agent holds) and refuses while it is held.
The lock file is never moved or removed.  Never archived or restored: ``.env`` and any
credential-like file, the lock, transient runtime status, freeze controls
(``pause-trading``) and logs.  Nothing is ever deleted: files that ``restore`` displaces
are moved into ``<data-dir>/displaced-<UTC time>/``.

The manifest holds paths, sizes and sha256 values only.  It never holds file contents,
account ids or secrets.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import shutil
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import broker_epoch

MANIFEST = "manifest.json"
LOCK = "agent.lock"
DB = "state.db"
# state directories and files that make up the Alpaca book (archived and restorable)
STATE_DIRS = ("journal", "backups", "legacy_v0")
STATE_FILES = ("alert_outbox.json", "market-calendar.json", "macro_state.json", "portfolio.json",
               "options_portfolio.json")
# never archived or restored
EXCLUDED_NAMES = {LOCK, "runtime-health.json", "deploy-status.json", "pause-trading", "logs"}
_SECRET_HINTS = (".env", "credential", "secret", "token", ".key", ".pem", "password")


class CutoverError(RuntimeError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(t: datetime) -> str:
    return t.strftime("%Y%m%dT%H%M%SZ")


def _secret_like(name: str) -> bool:
    n = name.lower()
    return any(h in n for h in _SECRET_HINTS)


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@contextmanager
def _locked(data_dir: Path) -> Iterator[None]:
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / LOCK).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CutoverError(f"{data_dir} is in use (agent.lock held): stop the agent first") from exc
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _members(data_dir: Path) -> tuple[list[Path], list[str]]:
    """(paths to archive relative to data_dir, names deliberately left out)."""
    keep: list[Path] = []
    skipped: list[str] = []
    for p in sorted(data_dir.iterdir()):
        name = p.name
        if name == DB or name.startswith(DB + "-") or name.startswith(DB + "."):
            continue                       # copied with the sqlite backup API, never raw
        if name in EXCLUDED_NAMES or _secret_like(name) or name.startswith(("displaced-", "archive")):
            skipped.append(name)
            continue
        if (p.is_dir() and name in STATE_DIRS) or (p.is_file() and name in STATE_FILES):
            for f in ([p] if p.is_file() else sorted(x for x in p.rglob("*") if x.is_file())):
                if not _secret_like(f.name):
                    keep.append(f.relative_to(data_dir))
        else:
            skipped.append(name)           # unknown: reported, not guessed at
    return keep, skipped


def _sqlite_copy(src: Path, dst: Path) -> None:
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        d = sqlite3.connect(str(dst))
        try:
            s.backup(d)
            d.execute("PRAGMA journal_mode=DELETE")
        finally:
            d.close()
    finally:
        s.close()


def _epoch_of(db: Path) -> dict[str, Any]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (broker_epoch.META_KEY,)).fetchone()
        last = conn.execute("SELECT MAX(ts) FROM broker_activities").fetchone()
    finally:
        conn.close()
    ep = json.loads(row[0]) if row and row[0] else {"broker": broker_epoch.DEFAULT_BROKER}
    return {"broker": ep.get("broker"), "epoch_id": ep.get("epoch_id"), "last_activity": last[0] if last else None}


def archive(data_dir: Path, out: Path | None = None, *, now: datetime | None = None) -> Path:
    data_dir = Path(data_dir)
    now = now or _now()
    if not (data_dir / DB).exists():
        raise CutoverError(f"no {DB} in {data_dir}")
    with _locked(data_dir):
        epoch = _epoch_of(data_dir / DB)
        dest = Path(out) if out else data_dir.parent / f"{data_dir.name}-archive" / f"{epoch['broker']}-{_stamp(now)}"
        if dest.exists() and any(dest.iterdir()):
            raise CutoverError(f"archive target {dest} is not empty")
        dest.mkdir(parents=True, exist_ok=True)
        _sqlite_copy(data_dir / DB, dest / DB)
        members, skipped = _members(data_dir)
        for rel in members:
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(data_dir / rel, dest / rel)
        files = {str(rel): {"sha256": _sha(dest / rel), "bytes": (dest / rel).stat().st_size}
                 for rel in [Path(DB), *members]}
        manifest = {"kind": "stock_agent.cutover.archive", "version": 1, "created_at": now.isoformat(),
                    "source_dir_name": data_dir.name, "epoch": epoch, "files": files, "not_archived": skipped}
        (dest / MANIFEST).write_text(json.dumps(manifest, indent=2, sort_keys=True))
    return dest


def verify(archive_dir: Path) -> dict[str, Any]:
    archive_dir = Path(archive_dir)
    try:
        manifest = json.loads((archive_dir / MANIFEST).read_text())
    except (OSError, ValueError) as e:
        raise CutoverError(f"no readable manifest in {archive_dir}: {e}") from e
    bad = [rel for rel, meta in manifest["files"].items()
           if not (archive_dir / rel).is_file() or _sha(archive_dir / rel) != meta["sha256"]]
    if bad:
        raise CutoverError(f"archive {archive_dir.name} failed verification: {', '.join(sorted(bad))}")
    conn = sqlite3.connect(f"file:{archive_dir / DB}?mode=ro", uri=True)
    try:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise CutoverError("archived state.db failed integrity_check")
    finally:
        conn.close()
    return manifest


def start(data_dir: Path, archive_dir: Path, *, broker: str = "ibkr", now: datetime | None = None) -> dict:
    """Create the new epoch's book in an EMPTY directory (only agent.lock may exist)."""
    from .journal import Journal
    from .state_store import StateStore

    data_dir, now = Path(data_dir), now or _now()
    manifest = verify(archive_dir)
    prev = manifest["epoch"]
    if prev.get("broker") == broker:
        raise CutoverError(f"archive is already a {broker} book; nothing to cut over")
    with _locked(data_dir):
        extra = [p.name for p in data_dir.iterdir() if p.name != LOCK]
        if extra:
            raise CutoverError(f"{data_dir} must be empty for a new epoch (found: {', '.join(sorted(extra))})")
        journal = Journal(data_dir / "journal", clock=lambda: now)
        store = StateStore(data_dir / DB, journal, clock=lambda: now)
        store.open()
        try:
            ep = broker_epoch.stamp_new(store, broker, now, previous={
                "broker": prev.get("broker"), "epoch_id": prev.get("epoch_id"), "until": now.isoformat(),
                "archive": Path(archive_dir).name})
        finally:
            store.close()
    return {"broker": ep.broker, "epoch_id": ep.epoch_id, "started_at": ep.started_at}


def restore(data_dir: Path, archive_dir: Path, *, now: datetime | None = None) -> dict:
    """Put an archived book back.  Files that differ are displaced (moved), never deleted."""
    data_dir, archive_dir, now = Path(data_dir), Path(archive_dir), now or _now()
    manifest = verify(archive_dir)
    with _locked(data_dir):
        displaced_dir = data_dir / f"displaced-{_stamp(now)}"
        moved: list[str] = []
        restored: list[str] = []
        for rel, meta in sorted(manifest["files"].items()):
            target = data_dir / rel
            if target.is_file() and rel != DB and _sha(target) == meta["sha256"]:
                continue
            if rel == DB:
                live = [Path(str(target) + s) for s in ("", "-wal", "-shm") if Path(str(target) + s).exists()]
                if live and _db_matches(target, archive_dir / DB):
                    continue
                for p in live:
                    (displaced_dir / p.name).parent.mkdir(parents=True, exist_ok=True)
                    p.replace(displaced_dir / p.name)
                    moved.append(p.name)
            elif target.exists():
                (displaced_dir / rel).parent.mkdir(parents=True, exist_ok=True)
                target.replace(displaced_dir / rel)
                moved.append(rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(archive_dir / rel, target)
            restored.append(rel)
    return {"restored": restored, "displaced": moved,
            "displaced_dir": displaced_dir.name if moved else None, "epoch": manifest["epoch"]}


def _db_matches(live: Path, archived: Path) -> bool:
    """Same logical content (a raw hash differs after any WAL checkpoint)."""
    def dump(p: Path) -> str:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try:
            return hashlib.sha256("\n".join(conn.iterdump()).encode()).hexdigest()
        finally:
            conn.close()
    try:
        return dump(live) == dump(archived)
    except sqlite3.Error:
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m stock_agent.cutover", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("archive")
    a.add_argument("--data-dir", required=True, type=Path)
    a.add_argument("--out", type=Path)
    v = sub.add_parser("verify")
    v.add_argument("--archive", required=True, type=Path)
    s = sub.add_parser("start")
    s.add_argument("--data-dir", required=True, type=Path)
    s.add_argument("--archive", required=True, type=Path)
    s.add_argument("--broker", default="ibkr")
    r = sub.add_parser("restore")
    r.add_argument("--data-dir", required=True, type=Path)
    r.add_argument("--archive", required=True, type=Path)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "archive":
            out: Any = {"archive": str(archive(args.data_dir, args.out))}
        elif args.cmd == "verify":
            m = verify(args.archive)
            out = {"ok": True, "files": len(m["files"]), "epoch": m["epoch"], "not_archived": m["not_archived"]}
        elif args.cmd == "start":
            out = start(args.data_dir, args.archive, broker=args.broker)
            out["next"] = f"set DATA_DIR={args.data_dir} and BROKER={args.broker}, then start the agent"
        else:
            out = restore(args.data_dir, args.archive)
            out["next"] = f"set DATA_DIR={args.data_dir} and BROKER={out['epoch'].get('broker')}, then start"
    except CutoverError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
