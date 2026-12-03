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

Only the offline operator verb ``clear-write-interlock --dress-output FILE --proof TEXT``
(staffed reconciliation bound to today's dress rehearsal, check_dress) writes "clean"
again. ``init-orders-db`` writes BOOTSTRAP (held). A dir with no sidecar and no
interlock file is treated as clean by the library; the runner refuses without an orders DB.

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
BOOTSTRAP = "bootstrap_unproven"     # init-orders-db: an empty directory is not broker evidence
DRESS_MAX_AGE_S = 12 * 3600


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
    if state == BOOTSTRAP:
        return state, "a new orders DB has no broker proof yet (init-orders-db)"
    if state == FAULT:
        return state, f"a sell-evidence write failed ({body.get('why') or 'no detail'})"
    return None, f"the write interlock file has an unknown state ({str(state)[:20]})"


def write_state(path: Path, state: str, **extra: Any) -> None:
    _write(path, {"state": state, "at": datetime.now(timezone.utc).isoformat(), "pid": os.getpid(), **extra})


def check_dress(text: str | None, now: datetime, *, bootstrap: bool) -> dict[str, Any]:
    """The dress-rehearsal output a clear binds: last line RESULT PASS, a ``started`` line
    with its UTC time on the same NY day as ``now`` and at most DRESS_MAX_AGE_S old, a
    connect/reconcile on one generation; for the bootstrap state zero open orders (all
    clients), zero positions and zero executions today. Returns what is recorded; raises
    ValueError naming the gap."""
    import hashlib
    from zoneinfo import ZoneInfo

    if not text or not text.strip():
        raise ValueError("--dress-output is required (the read-only dress rehearsal output of today)")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if lines[-1].strip() != "RESULT PASS":
        raise ValueError("the dress rehearsal output does not end with RESULT PASS")
    rows: dict[str, dict[str, Any]] = {}
    for ln in lines[:-1]:
        try:
            row = json.loads(ln)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("check"), str):
            rows[row["check"]] = row
    try:
        at = datetime.fromisoformat(str(rows["started"]["at"]))
    except (KeyError, ValueError):
        raise ValueError("the dress rehearsal output has no started time") from None
    ny = ZoneInfo("America/New_York")
    if at.tzinfo is None or not 0 <= (now - at).total_seconds() <= DRESS_MAX_AGE_S \
            or at.astimezone(ny).date() != now.astimezone(ny).date():
        raise ValueError(f"the dress rehearsal ran at {at.isoformat()}: not from today within "
                         f"{DRESS_MAX_AGE_S // 3600} h")
    con, rec = rows.get("connect") or {}, rows.get("reconcile") or {}
    gen = con.get("generation")
    if not (con.get("ok") and rec.get("ok") and isinstance(gen, int) and gen > 0 and rec.get("generation") == gen):
        raise ValueError("the dress rehearsal has no connected, reconciled generation")
    pos, opn, exe = rows.get("positions") or {}, rows.get("open_orders") or {}, rows.get("executions") or {}
    counts = {"positions": pos.get("count"), "open_orders": opn.get("count"),
              "open_orders_adapter": opn.get("adapter_count"), "executions_today": exe.get("today")}
    if not (pos.get("ok") and opn.get("ok") and exe.get("ok")):
        raise ValueError("the dress rehearsal inventories are not all positive answers")
    if bootstrap and any(v != 0 for v in counts.values()):
        raise ValueError(f"a bootstrap clear needs zero open orders, positions and executions: {counts}")
    return {"sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "at": at.isoformat(), "generation": gen,
            **counts}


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
