"""Durable write interlock (risk ruling (b), 3 Dec 2026) and durable entry freezes.

The interlock file ``<orders db>.write-interlock`` sits next to the high-water sidecar,
outside the orders DB. Every record is versioned (``v`` 2) with a state, a tz-aware ``at``
and a fresh random ``nonce``; anything else (missing, unreadable, an unknown state, a
missing field) is HELD. Clean exists only as an explicitly written record.

- connect arms it: a CLEAN record is replaced by this process's own RUNNING record (new
  nonce) BEFORE the process gets any order write permission. Any other record holds every
  new order, stop and replace from boot (own exact cancels still go), with a critical page
  on every boot; a missing or corrupt record is first replaced by an explicit HELD record
  with a fresh nonce (the old bytes are kept beside it as ``.prior-<nonce>``).
- while running, the write boundary and every SELL release re-read the file and require
  this process's own RUNNING record (same nonce); any change holds (``own_running``).
- a sell-evidence (write-ahead file) write failure writes FAULT when it can; if that write
  also fails the file still says RUNNING, so the next process holds as well.
- a clean close of a process that still owns its RUNNING record writes CLEAN.

``init-orders-db`` writes BOOTSTRAP (held) before it creates the DB. The ONLY clear in this
release is the bootstrap of a new empty epoch, in one process on one connection: the dress
rehearsal ``--clear-bootstrap`` (Gateway health mode ``read_only``, zero socket order calls)
reads positions, all open orders, executions and history on one connection generation within
``BOOTSTRAP_READ_S`` and CAS-writes CLEARED (bound to the build, producer, canonical data dir,
account fingerprint and endpoint; expires after ``CLEAR_TTL_S``). The bot's first start
re-proves the same on its own connection (empty history, no quarantine, no ticket) and only
then CAS-writes its RUNNING record; any failure CAS-writes HELD. This proves emptiness and
freshness, not Gateway continuity, and is never reused for FAULT, RUNNING or HELD: those have
no tool recovery in this release (Stage 2 item "FAULT clear"), writes stay held and the
operator acts at IBKR directly. approve-probe refuses unless the record is CLEAN.

Entry freezes (risk ruling (c)): ``<orders db>.entry-freeze`` keeps the engine's freezes
(e.g. a filled probe without a proven stop) across restarts. No verb clears one in this
release (``clear-entry-freeze`` refuses; Stage 2 item "entry-freeze clear with broker proof").
Both files are written by ``_write``: a unique O_CREAT|O_EXCL|O_NOFOLLOW 0600 temp file,
fsync, atomic rename, directory fsync; free text is redacted and capped first.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

V = 2
CLEAN, RUNNING, FAULT = "clean", "running", "fault"
BOOTSTRAP = "bootstrap_unproven"     # init-orders-db: an empty directory is not broker evidence
HELD = "held_unproven"               # missing / corrupt at connect, a failed re-proof: NOT clearable here
CLEARED = "cleared_bootstrap"        # the dress bootstrap clear; the bot re-proves it before RUNNING
KNOWN = (CLEAN, RUNNING, FAULT, BOOTSTRAP, HELD, CLEARED)
CLEAR_TTL_S = 60 * 60                # a cleared_bootstrap record expires (the first start re-proves it)
_NONCE = re.compile(r"[0-9a-f]{16}")
_HOLD = {RUNNING: "the previous process did not close cleanly (crash or lost write)",
         BOOTSTRAP: "a new orders DB has no broker proof yet (init-orders-db)",
         HELD: "the record was missing, corrupt or failed a bootstrap re-proof (no tool clear in this release)",
         CLEARED: "a bootstrap clear waits for this process to re-prove an empty account"}


def interlock_path(store: Any) -> Path | None:
    hw = getattr(store, "_hw", None) if getattr(store, "persistent", False) else None
    return None if hw is None else Path(str(hw).removesuffix(".hw") + ".write-interlock")


def freeze_path(store: Any) -> Path | None:
    hw = getattr(store, "_hw", None) if getattr(store, "persistent", False) else None
    return None if hw is None else Path(str(hw).removesuffix(".hw") + ".entry-freeze")


def _write(path: Path, body: dict[str, Any]) -> None:
    """Security S1B: a unique temp file (O_CREAT|O_EXCL|O_NOFOLLOW, 0600), fsync, atomic
    replace, directory fsync; the final file is 0600."""
    data = json.dumps(body, sort_keys=True).encode("utf-8")
    tmp = path.with_name(f"{path.name}.tmp-{secrets.token_hex(8)}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    dfd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def clean_text(text: Any, limit: int = 300) -> str:
    """Operator text (by / proof / why) through the repo redactor BEFORE it is written."""
    from stock_agent.logging_setup import redact_text

    return redact_text(str(text), [], include_config_secrets=True)[:limit]


def _parse_at(v: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(v) if isinstance(v, str) else None
    except ValueError:
        return None
    return at if at is not None and at.tzinfo is not None else None


def read_record(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """(record, None) for a complete v2 record of a known state; else (None, why)."""
    try:
        if not path.exists():
            return None, "the write interlock file is missing"
        body = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001 - fail closed
        return None, f"the write interlock file is unreadable ({type(e).__name__})"
    if not (isinstance(body, dict) and body.get("v") == V and body.get("state") in KNOWN
            and _parse_at(body.get("at")) is not None and isinstance(body.get("nonce"), str)
            and _NONCE.fullmatch(body["nonce"])):
        return None, "the write interlock record is incomplete or of an unknown state"
    return body, None


def read_state(path: Path) -> tuple[str | None, str | None]:
    """(state, hold reason); only a complete CLEAN record has no hold reason."""
    rec, why = read_record(path)
    if rec is None:
        return None, why
    state = rec["state"]
    if state == CLEAN:
        return CLEAN, None
    if state == FAULT:
        return state, f"a sell-evidence write failed ({rec.get('why') or 'no detail'})"
    return state, _HOLD[state]


def write_state(path: Path, state: str, **extra: Any) -> dict[str, Any]:
    if state not in KNOWN:
        raise ValueError(f"unknown interlock state {state!r}")
    extra = {k: clean_text(v) if k in ("by", "proof", "why") else v for k, v in extra.items()}
    rec = {**extra, "v": V, "state": state, "at": datetime.now(timezone.utc).isoformat(),
           "nonce": secrets.token_hex(8), "pid": os.getpid()}
    _write(path, rec)
    return rec


def own_running(path: Path | None, nonce: str | None) -> bool:
    """True only while the file still holds this process's own RUNNING record."""
    if path is None or nonce is None:
        return False
    rec, _ = read_record(path)
    return rec is not None and rec["state"] == RUNNING and rec["nonce"] == nonce


def provision_held(path: Path, *, why: str, by: str | None = None) -> dict[str, Any]:
    """Replace a missing, corrupt or non-clearable-but-safe record with an explicit HELD
    record (fresh nonce). Existing bytes are kept beside it, never discarded."""
    nonce_hint = secrets.token_hex(8)
    if path.exists():
        keep = path.with_name(f"{path.name}.prior-{nonce_hint}")
        _write_bytes(keep, path.read_bytes())
    return write_state(path, HELD, why=why[:300], **({"by": by} if by else {}))


def _write_bytes(path: Path, data: bytes) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cas(path: Path, nonce: str, state: str, **extra: Any) -> dict[str, Any]:
    """Compare-and-swap: write ``state`` only if the file still holds the complete record
    with ``nonce`` (callers hold agent.lock, so no other process writes in between)."""
    rec, why = read_record(path)
    if rec is None or rec["nonce"] != nonce:
        raise RuntimeError(f"the write interlock changed ({why or 'another record'})")
    return write_state(path, state, **extra)


def build_ids() -> dict[str, str | None]:
    """The reviewed producer (dress script) and the adapter build a bootstrap clear binds."""
    root = Path(__file__).resolve().parents[2]
    out: dict[str, str | None] = {}
    for key, rel in (("producer_sha256", "scripts/ibkr_dress_rehearsal.py"),
                     ("client_sha256", "stock_agent/ibkr/client.py"),
                     ("interlock_sha256", "stock_agent/ibkr/write_interlock.py")):
        try:
            out[key] = file_sha256(root / rel)
        except OSError:
            out[key] = None                     # unknown build = a clear / re-proof refuses
    return out


def inventory_text(inv: dict[str, Any]) -> str:
    if inv.get("error"):
        return str(inv["error"])
    keys = ("positions", "positions_other_accounts", "open_orders", "executions", "generation",
            "generation_after", "elapsed_s")
    hist = {k: v for k, v in (inv.get("history") or {}).items() if v}
    return ", ".join(f"{k} {inv.get(k)}" for k in keys) + (f", history {hist}" if hist else "")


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
