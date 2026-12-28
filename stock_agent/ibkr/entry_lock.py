"""Operator entry lock (Stage 2 item 8, lead 8 Dec 2026).

Stops NEW ENTRIES only. Exits, stop changes and monitoring keep working. It can be set
while the bot runs and it is durable across restarts and reconnects: it is a file beside
the orders DB (``<db>.entry-lock``), written only by the operator verbs ``lock-entries`` and
``release-entries`` (atomic write, fsync, readback). The bot only reads it, at every
opening admission (client._final_admission); it never writes, renews or removes it.

- Present = locked, whatever its content. Present but unreadable or malformed = locked.
  Any error other than "no such file" while checking = locked (fail closed).
- Releasing is an audited operator action: a line (who, when, reason, the lock it
  released) is appended and fsynced to ``<db>.entry-lock.log`` BEFORE the lock file is
  removed. Setting appends a line too. Nothing releases it by itself.
- hold-all-writes stays the separate emergency verb (write_interlock).
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from stock_agent.ibkr.write_interlock import _write, operator_safe

SUFFIX = ".entry-lock"
LOG_SUFFIX = ".entry-lock.log"
MAX_BYTES = 4096


def lock_path(store: Any) -> Path | None:
    hw = getattr(store, "_hw", None) if getattr(store, "persistent", False) else None
    return None if hw is None else Path(str(hw).removesuffix(".hw") + SUFFIX)


def path_for_db(db: Path) -> Path:
    return db.with_name(db.name + SUFFIX)


def _read(path: Path, n: int) -> bytes:
    """Security F1: never follows a symlink (O_NOFOLLOW: a link raises, so it reads as locked)."""
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        return os.read(fd, n)
    finally:
        os.close(fd)


def reason(path: Path | None) -> str | None:
    """None = not locked. Else why new entries are refused (no operator free text)."""
    if path is None:
        return None                     # no persistent store: nothing can be locked durably
    try:
        os.lstat(path)                  # Security F1: a dangling symlink is present (= locked)
    except FileNotFoundError:
        return None
    except Exception as e:  # noqa: BLE001 - unknown = locked
        return f"the operator entry lock could not be checked ({type(e).__name__})"
    try:
        raw = _read(path, MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("oversized")
        rec = json.loads(raw)
        if not isinstance(rec, dict) or not isinstance(rec.get("by"), str) or not isinstance(rec.get("at"), str):
            raise ValueError("malformed")
    except Exception:  # noqa: BLE001 - present = locked
        return "new entries are locked by the operator (lock record unreadable)"
    return "new entries are locked by the operator (lock-entries)"


def _append_log(path: Path, row: dict[str, Any]) -> None:
    log = path.with_name(path.name.removesuffix(SUFFIX) + LOG_SUFFIX)
    fd = os.open(str(log), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(fd, (json.dumps(row, sort_keys=True) + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def lock(path: Path, *, by: str, reason_text: str) -> dict[str, Any]:
    """Set (or keep) the lock; idempotent: an existing lock is never overwritten."""
    if not reason_text.strip():
        raise ValueError("--reason is required")
    rec = {"by": operator_safe(by, 80), "at": datetime.now(timezone.utc).isoformat(),
           "reason": operator_safe(reason_text)}
    if os.path.lexists(path):
        _append_log(path, dict(rec, event="lock-kept"))
        if reason(path) is None:        # Security F1: the bot must read what the operator is told
            raise RuntimeError("the entry lock readback failed")
        return {"locked": True, "already": True}
    _append_log(path, dict(rec, event="lock"))
    _write(path, rec)
    if reason(path) is None:
        raise RuntimeError("the entry lock readback failed")
    return {"locked": True, "already": False}


def release(path: Path, *, by: str, reason_text: str) -> dict[str, Any]:
    """The audited release: the log line is durable before the lock file is removed."""
    if not reason_text.strip():
        raise ValueError("--reason is required")
    if not os.path.lexists(path):
        return {"locked": False, "already": True}
    try:
        prior = _read(path, MAX_BYTES).decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        prior = f"unreadable ({type(e).__name__})"
    _append_log(path, {"event": "release", "by": operator_safe(by, 80), "at": datetime.now(timezone.utc).isoformat(),
                       "reason": operator_safe(reason_text), "released": operator_safe(prior, 600)})
    os.unlink(path)
    dfd = os.open(str(path.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
    if reason(path) is not None:
        raise RuntimeError("the entry lock is still present after release")
    return {"locked": False, "already": False}


__all__ = ["LOG_SUFFIX", "SUFFIX", "lock", "lock_path", "path_for_db", "reason", "release"]
