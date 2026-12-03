"""Durable write interlock (risk ruling (b), 3 Dec 2026) and durable entry freezes.

The interlock file ``<orders db>.write-interlock`` sits next to the high-water sidecar,
outside the orders DB. It is armed ("running") at connect BEFORE this process gets any
order write permission, and set back to "clean" only by a clean close of a process that
saw no sell-evidence write failure. So:

- a sell-evidence (write-ahead file) write failure writes "fault" when it can, and holds
  every new order in-process;
- if that "fault" write also fails, the file still says "running" (armed at connect), so
  the next process holds as well: a crash or a lost write can never re-admit writes;
- a missing file where the orders DB already has a high-water sidecar, an unreadable
  file or any state other than "clean" holds every new order (submits, replaces, stops)
  from boot, with a critical page on every boot. Own exact cancels still go.

Only the offline operator verb ``clear-write-interlock --proof TEXT`` (staffed
reconciliation) writes "clean" again. A fresh install (no orders DB sidecar yet) starts
clean.

Entry freezes (risk ruling (c)): ``<orders db>.entry-freeze`` keeps the engine's freezes
(e.g. a filled probe without a proven stop) across restarts. Cleared only by the offline
operator verb ``clear-entry-freeze --proof TEXT``.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CLEAN, RUNNING, FAULT = "clean", "running", "fault"


def interlock_path(store: Any) -> Path | None:
    hw = getattr(store, "_hw", None) if getattr(store, "persistent", False) else None
    return None if hw is None else Path(str(hw).removesuffix(".hw") + ".write-interlock")


def freeze_path(store: Any) -> Path | None:
    hw = getattr(store, "_hw", None) if getattr(store, "persistent", False) else None
    return None if hw is None else Path(str(hw).removesuffix(".hw") + ".entry-freeze")


def _write(path: Path, body: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(body, sort_keys=True))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_state(path: Path) -> tuple[str | None, str | None]:
    """(state, hold reason). A missing file with an existing sidecar, an unreadable file
    or a non-clean state is a hold."""
    hw = Path(str(path).removesuffix(".write-interlock") + ".hw")
    try:
        if not path.exists():
            if hw.exists():
                return None, "the write interlock file is missing but the orders DB has history"
            return CLEAN, None                       # fresh install
        body = json.loads(path.read_text(encoding="utf-8"))
        state = body.get("state")
    except Exception as e:  # noqa: BLE001 - fail closed
        return None, f"the write interlock file is unreadable ({type(e).__name__})"
    if state == CLEAN:
        return CLEAN, None
    if state == RUNNING:
        return state, "the previous process did not close cleanly (crash or lost write)"
    if state == FAULT:
        return state, f"a sell-evidence write failed ({body.get('why') or 'no detail'})"
    return None, f"the write interlock file has an unknown state ({str(state)[:20]})"


def write_state(path: Path, state: str, **extra: Any) -> None:
    _write(path, {"state": state, "at": datetime.now(timezone.utc).isoformat(), "pid": os.getpid(), **extra})


def read_freezes(path: Path) -> dict[str, str]:
    """Raises when unreadable (the caller holds)."""
    if not path.exists():
        return {}
    body = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(body, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in body.items()):
        raise ValueError("entry freeze file has an unexpected shape")
    return body


def write_freezes(path: Path, freezes: dict[str, str]) -> None:
    _write(path, dict(freezes))
