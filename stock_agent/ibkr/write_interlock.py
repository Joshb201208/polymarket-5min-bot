"""Durable write interlock (risk ruling (b), 3 Dec 2026) and durable entry freezes.

The interlock file ``<orders db>.write-interlock`` sits next to the high-water sidecar,
outside the orders DB. Every record is versioned (``v`` 2) with a state, a tz-aware ``at``
and a fresh random ``nonce``; anything else (missing, unreadable, an unknown state, a
missing field) is HELD. Clean exists only as an explicitly written record.

- connect never arms a record directly (lead/risk 4 Dec (d)): a CLEARED or CLEAN record is
  re-proved in full on this process's own connection (the epoch, the 45-min provenance, a
  coherent flat inventory) and only then replaced by its own RUNNING record (CAS: expected
  prior state + nonce). Any other record holds every
  new order, stop and replace from boot (own exact cancels still go), with a critical page
  on every boot; a missing or corrupt record is first replaced by an explicit HELD record
  with a fresh nonce (the old bytes are kept beside it as ``.prior-<nonce>``).
- while running, the write boundary and every SELL release re-read the file and require
  this process's own RUNNING record (same nonce); any change holds (``own_running``).
- a sell-evidence (write-ahead file) write failure writes FAULT when it can; if that write
  also fails the file still says RUNNING, so the next process holds as well.
- a clean close of a process that still owns its RUNNING record writes CLEAN (CAS from its
  own RUNNING only; provenance and expiry kept).

``init-orders-db`` writes BOOTSTRAP (held) before it creates the DB. The ONLY clear in this
release is the bootstrap of a new empty epoch, in one process on one connection: the dress
rehearsal ``--clear-bootstrap`` (Gateway health mode ``read_only``, zero socket order calls)
reads positions, all open orders, executions and history on one connection generation within
``BOOTSTRAP_READ_S`` and CAS-writes CLEARED (bound to the build, producer, canonical data dir,
account fingerprint and endpoint; non-renewable, 45 min from the clear, ``CLEAR_TTL_S``).
Each of the two bot starts (A read-only, B write mode) re-proves the same on its own
connection (``never_admitted`` epoch, coherent flat inventory) and only then CAS-writes its
RUNNING record; any failure CAS-writes HELD (docs/ibkr_operator_actions.md). This proves emptiness and
freshness, not Gateway continuity, and is never reused for FAULT, RUNNING or HELD: those have
no tool recovery in this release (Stage 2 item "FAULT clear"), writes stay held and the
operator acts at IBKR directly. approve-probe refuses unless the record is CLEAN with an
unexpired provenance, and binds its ticket to the epoch.

Entry freezes (risk ruling (c)): ``<orders db>.entry-freeze`` keeps the engine's freezes
(e.g. a filled probe without a proven stop) across restarts. No verb clears one in this
release (``clear-entry-freeze`` refuses; Stage 2 item "entry-freeze clear with broker proof").
Both files are written by ``_write``: a unique O_CREAT|O_EXCL|O_NOFOLLOW 0600 temp file,
fsync, atomic rename, directory fsync; free text is redacted and capped first.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

V = 2
CLEAN, RUNNING, FAULT = "clean", "running", "fault"
BOOTSTRAP = "bootstrap_unproven"     # init-orders-db: an empty directory is not broker evidence
HELD = "held_unproven"               # missing / corrupt at connect, a failed re-proof: NOT clearable here
CLEARED = "cleared_bootstrap"        # the dress bootstrap clear; the bot re-proves it before RUNNING
# Risk 30 Dec (clear-all-writes-hold): a reviewed re-arm of an all-writes HELD record on a
# NON-empty account; the next start re-proves the same inventory, then RUNNING (never admission)
REARMED = "rearmed_reviewed"
KNOWN = (CLEAN, RUNNING, FAULT, BOOTSTRAP, HELD, CLEARED, REARMED)
REARM_TTL_S = 45 * 60                # non-renewable, from the re-arm (issued_at) to the re-proof CAS (R6)
CLEAR_TTL_S = 45 * 60                # risk: non-renewable, from the dress clear to the final paused arm
EPOCH_KEY = "ibkr_bootstrap_epoch"   # adapter_state row init-orders-db writes: the epoch identity
# the epoch identity and the dress clear's provenance: carried unchanged into every later
# record of the epoch (cas), never authorisation by themselves; bound_ticket: approve-probe
PROVENANCE = ("run_id", "binding", "cleared_at", "expires_at", "first_read_at")
IMMUTABLE = ("epoch_id", *PROVENANCE)
CARRY = ("epoch_id", "init_complete", *PROVENANCE, "bound_ticket", "rearm_spent", "rearm_origin", "rearmed_from")
PROBE_TTL_S: float | None = None     # risk: a probe-time TTL is parameterised, off in this release
_NONCE = re.compile(r"[0-9a-f]{16}")
_HOLD = {RUNNING: "the previous process did not close cleanly (crash or lost write)",
         BOOTSTRAP: "a new orders DB has no broker proof yet (init-orders-db)",
         HELD: "the record was missing, corrupt or failed a bootstrap re-proof (no tool clear in this release)",
         CLEARED: "a bootstrap clear waits for this process to re-prove an empty account",
         REARMED: "a reviewed all-writes re-arm waits for this process to re-prove the same account"}


# Hold-all-writes (risk pre-ruling on the 4 Dec design 9fd63906): one shared, bounded write
# mutex per epoch dir, separate from the bot's lifetime agent.lock, so the operator can hold a
# RUNNING bot. Every interlock write (cas / write_state / provision_held) and the bot's final
# order-byte handoff (client wire fence) run under it; it is re-entrant per thread (one flock
# fd per process and path) and never held across an await, a callback or a SQLite call.
MUTEX_BOT_S = 0.25          # the bot's wire path: a timeout drops the bytes and latches the hold
MUTEX_OPERATOR_S = 5.0      # hold-all-writes
_MUTEX_POLL_S = 0.005
_mutex_local = threading.local()


class MutexTimeout(RuntimeError):
    """The write mutex was not acquired within its bound (fail closed: nothing sent / written)."""


class HoldUnsafe(RuntimeError):
    """hold-all-writes could not durably verify the hold: unsafe, do not log in."""


def mutex_path(path: Path) -> Path:
    return path.with_name(path.name + ".mutex")


@contextmanager
def mutex(path: Path, timeout_s: float = MUTEX_BOT_S) -> Any:
    """The shared write mutex of the interlock file ``path`` (bounded; MutexTimeout)."""
    mp = str(mutex_path(Path(path)))
    held = getattr(_mutex_local, "held", None)
    if held is not None and held[0] == mp:      # re-entrant within this thread
        held[1] += 1
        try:
            yield
        finally:
            held[1] -= 1
        return
    if held is not None:
        raise RuntimeError("a second write mutex in one thread (lock order)")
    fd = os.open(mp, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise MutexTimeout(f"the write mutex was not acquired within {timeout_s:g} s") from None
                time.sleep(_MUTEX_POLL_S)
        _mutex_local.held = [mp, 1]
        try:
            yield
        finally:
            _mutex_local.held = None
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def all_writes_held(rec: dict[str, Any] | None) -> bool:
    """The sticky all-writes subtype: an operator / bot hold-all-writes, or post-probe."""
    return isinstance(rec, dict) and bool(rec.get("all_writes") or rec.get("post_probe"))


def ever_bound(rec: dict[str, Any]) -> bool:
    """Risk pre-ruling: post_probe whenever a ticket was ever bound in this epoch; an unknown
    or incomplete epoch is never inferred never-bound (True)."""
    epoch = rec.get("epoch_id")
    if not (isinstance(epoch, str) and _NONCE.fullmatch(epoch)) or rec.get("init_complete") is not True:
        return True
    return rec.get("bound_ticket") is not None or bool(rec.get("post_probe"))


def hold_all_writes(path: Path, *, by: str, reason: str, writer: str = "operator",
                    timeout_s: float = MUTEX_OPERATOR_S) -> dict[str, Any]:
    """CAS any readable record to a sticky all-writes HELD (FAULT / HELD keep their state),
    under the write mutex, then read it back byte for byte. Idempotent. Raises HoldUnsafe
    (never rewrites a missing / corrupt record, never reports success) when it cannot."""
    try:
        with mutex(path, timeout_s):
            rec, why = read_record(path)
            if rec is None:
                raise HoldUnsafe(f"{why}; the record was not rewritten")
            if rec.get("all_writes") and rec["state"] in (HELD, FAULT):
                out = rec
            else:
                target = rec["state"] if rec["state"] in (HELD, FAULT) else HELD
                hold = {"by": operator_safe(by, 80), "at": datetime.now(timezone.utc).isoformat(),
                        "reason": operator_safe(reason), "writer": writer, "writer_pid": os.getpid(),
                        "writer_uid": os.getuid() if hasattr(os, "getuid") else None}
                held_from = {k: rec.get(k) for k in ("state", "nonce", "pid", "at", "why")}
                out = cas(path, rec["nonce"], target, expect=rec["state"], all_writes=True,
                          **({"post_probe": True} if ever_bound(rec) else {}),
                          operator_hold=hold, held_from=held_from, prior=rec["state"],
                          why=f"hold-all-writes ({writer}): {operator_safe(reason, 200)}")
            back = path.read_bytes()
    except HoldUnsafe:
        raise
    except Exception as e:  # noqa: BLE001 - mutex timeout, write / fsync failure, changed record
        raise HoldUnsafe(f"the hold was not durably written ({type(e).__name__}: {clean_text(e, 200)})") from e
    want = json.dumps(out, sort_keys=True).encode("utf-8")
    if back != want or not all_writes_held(read_record(path)[0]):
        raise HoldUnsafe("the hold's readback does not match what was written")
    return out


HANDED_MAX_LINE = 512


HANDED_MAX_BYTES = 16 * 1024 * 1024      # security S-B2-4: read cap of the journal


def handed_path(path: Path) -> Path:
    """The append-only journal of order frames handed to the IBKR transport (lead on 39a8d78
    (A)): one line per frame, written and fsynced UNDER the write mutex immediately before
    the transport write. No frame bytes, no account, no permId/orderId: kind, message id,
    op, the bot's order ref, the epoch, the generation, the writer pid and the time."""
    return path.with_name(path.name + ".handed")


def record_handed(path: Path, entry: dict[str, Any]) -> None:
    """Append one "possibly handed" line (O_APPEND|O_NOFOLLOW, 0600, fsync, then the
    directory fsync on EVERY append). Called under the mutex; a failure raises and the
    caller does not send."""
    line = (json.dumps({k: clean_text(v, 128) if isinstance(v, str) else v for k, v in entry.items()},
                       sort_keys=True) + "\n").encode("utf-8")
    if len(line) > HANDED_MAX_LINE:
        raise ValueError("handed-frame line too long")
    hp = handed_path(path)
    flags = (os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
             | getattr(os, "O_NONBLOCK", 0))     # security S-B2-4: a FIFO never blocks under the flock
    try:
        fd = os.open(str(hp), flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        fd = os.open(str(hp), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("the handed-frame journal is not a regular file")
        if stat.S_IMODE(st.st_mode) & 0o077:
            os.fchmod(fd, 0o600)                 # security S-B2-4: never looser than 0600
        if os.write(fd, line) != len(line):
            raise OSError("short write to the handed-frame journal")
        os.fsync(fd)
    finally:
        os.close(fd)
    # risk on df08ece (4) / 3721d2e (2): the journal is crash-durable only once its directory
    # entry is. A name left by a first creation whose file or directory fsync failed is not
    # known durable, so the directory is fsynced after EVERY append; a failure raises (the
    # caller does not send)
    dfd = os.open(str(hp.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def read_handed(path: Path, epoch_id: Any = None) -> tuple[list[dict[str, Any]], str | None]:
    """(entries of this epoch, None) or ([...], why the journal is not fully readable). A
    missing journal = no entry; an unreadable or malformed line is reported, never hidden."""
    hp = handed_path(path)
    try:
        fd = os.open(str(hp), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return [], None
    except OSError as e:
        return [], f"the handed-frame journal is unreadable ({type(e).__name__})"
    with os.fdopen(fd, "rb") as f:
        # security S-B2-4: a regular file only (a FIFO never hangs the operator verb), capped
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            return [], "the handed-frame journal is not a regular file"
        raw = f.read(HANDED_MAX_BYTES + 1)
    if len(raw) > HANDED_MAX_BYTES:
        return [], f"the handed-frame journal exceeds {HANDED_MAX_BYTES} bytes: orders may be at IBKR"
    out, bad = [], 0
    for ln in raw.splitlines():
        try:
            e = json.loads(ln, object_pairs_hook=_no_duplicate_keys)
            if not isinstance(e, dict):
                raise ValueError
        except Exception:  # noqa: BLE001 - counted, never dropped silently
            bad += 1
            continue
        if epoch_id is None or e.get("epoch") == epoch_id:
            out.append(e)
    if raw and not raw.endswith(b"\n"):
        bad += 1
    return out, (f"{bad} handed-frame journal line(s) are malformed" if bad else None)


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Risk on B5 (1): a JSON object with a repeated key (last-wins ambiguity) is malformed."""
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


def interlock_path(store: Any) -> Path | None:
    hw = getattr(store, "_hw", None) if getattr(store, "persistent", False) else None
    return None if hw is None else Path(str(hw).removesuffix(".hw") + ".write-interlock")


def freeze_path(store: Any) -> Path | None:
    hw = getattr(store, "_hw", None) if getattr(store, "persistent", False) else None
    return None if hw is None else Path(str(hw).removesuffix(".hw") + ".entry-freeze")


FREEZE_AUDIT_DONE = frozenset({"cleared", "resolved"})   # the audit states of a finished freeze clear
FREEZE_AUDIT_MAX_BYTES = 256 * 1024


def freeze_audit_path(fpath: Path | None) -> Path | None:
    return None if fpath is None else Path(str(fpath) + "-audit")


def read_freeze_audit(fpath: Path | None) -> tuple[list[dict[str, Any]], str | None]:
    """(records, None) or ([], why) for the bracket-freeze clear audit beside ``fpath`` (the
    entry-freeze file). Missing = no record. Security on 259f76c (4): opened O_NOFOLLOW |
    O_NONBLOCK, a regular file only, size-capped, a JSON list of objects; anything else is
    reported (callers hold entries on it), never hidden."""
    ap = freeze_audit_path(fpath)
    if ap is None:
        return [], None
    try:
        body = read_private_json(ap, FREEZE_AUDIT_MAX_BYTES, "the freeze audit")
    except FileNotFoundError:
        return [], None
    except ValueError as e:
        return [], str(e)
    if not isinstance(body, list) or not all(isinstance(r, dict) for r in body):
        return [], "the freeze audit has an unexpected shape"
    return body, None


def read_private_json(path: Path | str, cap: int, what: str) -> Any:
    """Security on b3ed837 (5): one JSON document from an operator / bot private file.
    O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC (a FIFO or symlink never blocks or redirects), a
    regular file only, no group / other permission bits (st_mode & 0o077 == 0), at most
    ``cap`` bytes read in a loop, UTF-8, and no repeated JSON key. FileNotFoundError when
    absent; anything else is ValueError with fixed text (no content)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        raise
    except OSError as e:
        raise ValueError(f"{what} is unreadable ({type(e).__name__})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{what} is not a regular file")
        if st.st_mode & 0o077:
            raise ValueError(f"{what} is readable or writable by group or others (chmod 600)")
        if st.st_size > cap:
            raise ValueError(f"{what} exceeds {cap} bytes")
        chunks: list[bytes] = []
        n = 0
        while n <= cap:
            try:
                b = os.read(fd, min(65536, cap + 1 - n))
            except BlockingIOError:
                raise ValueError(f"{what} is unreadable (BlockingIOError)") from None
            if not b:
                break
            chunks.append(b)
            n += len(b)
    finally:
        os.close(fd)
    raw = b"".join(chunks)
    if len(raw) > cap:
        raise ValueError(f"{what} exceeds {cap} bytes")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except Exception as e:  # noqa: BLE001 - reported, fixed text
        raise ValueError(f"{what} is not valid JSON ({type(e).__name__})") from None


def rearm_audit_path(path: Path) -> Path:
    return Path(str(path) + "-rearm-audit")


REARM_AUDIT_DONE = frozenset({"rearmed", "refused"})


def read_rearm_audit(path: Path) -> tuple[list[dict[str, Any]], str | None]:
    """The clear-all-writes-hold audit beside the interlock ``path`` (as read_freeze_audit:
    O_NOFOLLOW, a regular file, capped, a JSON list of objects; else the reason)."""
    got, why = read_freeze_audit(Path(str(rearm_audit_path(path))[: -len("-audit")]))
    return got, (None if why is None else why.replace("freeze audit", "re-arm audit"))


_OCA = re.compile(r"oca:(none|[0-9a-f]{16})")
_DEC = re.compile(r"-?[0-9]{1,12}(\.[0-9]{1,8})?")


def _canon_dec(v: Any, what: str) -> str:
    from decimal import Decimal

    s = str(v).strip()
    if not _DEC.fullmatch(s):
        raise ValueError(f"{what} is not a plain decimal")
    d = Decimal(s).normalize()
    return format(d if d != 0 else Decimal(0), "f")


def _canon_int(v: Any, what: str) -> int:
    if type(v) is not int or v <= 0:
        raise ValueError(f"{what} is not a positive integer")
    return v


def rearm_canonical(inv: Any) -> dict[str, Any]:
    """The canonical whole-account inventory a re-arm binds (Risk 30 Dec): positions,
    working orders (with each stop's permId and OCA digest, never the raw group), and
    executions. Raises ValueError on any other shape (unknown keys too)."""
    if not isinstance(inv, dict) or set(inv) - {"positions", "orders", "executions"} \
            or not all(isinstance(inv.get(k), list) for k in ("positions", "orders", "executions")):
        raise ValueError("the readback needs exactly positions, orders and executions lists")
    pos, ords, exe = [], [], []
    for r in inv["positions"]:
        if not isinstance(r, dict) or set(r) != {"con_id", "qty"}:
            raise ValueError("a position needs exactly con_id and qty")
        q = _canon_dec(r["qty"], "a position qty")
        if q != "0":
            pos.append({"con_id": _canon_int(r["con_id"], "a position con_id"), "qty": q})
    for r in inv["orders"]:
        keys = {"perm", "con_id", "action", "type", "qty", "aux", "oca_digest", "tif", "outside_rth", "parent_perm",
                "status", "remaining"}
        if not isinstance(r, dict) or set(r) != keys:
            raise ValueError("a working order needs exactly " + ", ".join(sorted(keys)))
        if r["action"] not in ("BUY", "SELL") or not isinstance(r["type"], str) or not r["type"].isalnum():
            raise ValueError("a working order's action or type is malformed")
        if not (isinstance(r["oca_digest"], str) and _OCA.fullmatch(r["oca_digest"])):
            raise ValueError("a working order's oca_digest is malformed")
        # Risk on b3ed837 (3): the exact protective fields: GTC, RTH, linkage, status, remaining
        if not (isinstance(r["tif"], str) and r["tif"].isalnum()) or type(r["outside_rth"]) is not bool \
                or not (isinstance(r["status"], str) and r["status"].isalnum()):
            raise ValueError("a working order's tif, outside_rth or status is malformed")
        if type(r["parent_perm"]) is not int or r["parent_perm"] < 0:
            raise ValueError("a working order's parent_perm is malformed")
        ords.append({"perm": _canon_int(r["perm"], "an order perm"), "con_id": _canon_int(r["con_id"], "an order con_id"),
                     "action": r["action"], "type": r["type"].upper(), "qty": _canon_dec(r["qty"], "an order qty"),
                     "aux": _canon_dec(r["aux"], "an order aux"), "oca_digest": r["oca_digest"],
                     "tif": r["tif"].upper(), "outside_rth": r["outside_rth"], "parent_perm": r["parent_perm"],
                     "status": r["status"], "remaining": _canon_dec(r["remaining"], "an order remaining")})
    for r in inv["executions"]:
        keys = {"exec_id", "perm", "con_id", "side", "shares"}
        if not isinstance(r, dict) or set(r) != keys:
            raise ValueError("an execution needs exactly " + ", ".join(sorted(keys)))
        if not (isinstance(r["exec_id"], str) and 0 < len(r["exec_id"]) <= 64 and r["exec_id"].isprintable()) \
                or r["side"] not in ("BOT", "SLD"):
            raise ValueError("an execution's exec_id or side is malformed")
        exe.append({"exec_id": r["exec_id"], "perm": _canon_int(r["perm"], "an execution perm"),
                    "con_id": _canon_int(r["con_id"], "an execution con_id"), "side": r["side"],
                    "shares": _canon_dec(r["shares"], "an execution shares")})
    for name, rows, key in (("position", pos, "con_id"), ("order", ords, "perm"), ("execution", exe, "exec_id")):
        if len({r[key] for r in rows}) != len(rows):
            raise ValueError(f"a {name} is listed twice")
    order = (lambda r: json.dumps(r, sort_keys=True))
    return {"positions": sorted(pos, key=order), "orders": sorted(ords, key=order), "executions": sorted(exe, key=order)}


def freeze_state(fpath: Path | None) -> tuple[str | None, str | None]:
    """(sha256 of the durable entry-freeze file's bytes, or "none" when absent; why not
    usable). An unreadable file or an unfinished freeze-clear audit is not usable. Bound at
    re-arm issue and re-checked at its consumption (Risk on b3ed837 (3))."""
    if fpath is None:
        return None, "no durable entry-freeze file path"
    try:
        sha = file_sha256(fpath) if fpath.exists() else "none"
    except OSError as e:
        return None, f"the entry freezes are unreadable ({type(e).__name__})"
    audit, why = read_freeze_audit(fpath)
    if why is not None:
        return None, why
    if any(r.get("state") not in FREEZE_AUDIT_DONE for r in audit):
        return None, "an entry-freeze clear did not finish (its audit is open)"
    return sha, None


def rearm_digest(inv: Any) -> str:
    """"rearm:" + sha256 of the canonical inventory (no ids or amounts leave in the clear)."""
    body = json.dumps(rearm_canonical(inv), sort_keys=True, separators=(",", ":"))
    return "rearm:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


REARM_NEVER_CLEARS = ("proof_started", "bootstrap_burned", "rearm_proof_started")
"""Security on b3ed837 (2): the hold flags clear-all-writes-hold never clears. A record that
carries one is refused (it stays HELD). The re-arm clears exactly REARM_CLEARS, each named in
rearm_cleared, rearmed_from and the audit; post_probe only when the orders DB shows no probe
was ever used (the caller checks the fence: hold_all_writes stamps it on every bound epoch)."""
REARM_CLEARS = ("all_writes", "post_probe", "operator_hold", "held_from")


def rearm_blockers(rec: Any) -> list[str]:
    return [k for k in REARM_NEVER_CLEARS if isinstance(rec, dict) and rec.get(k)]


def issue_rearm(path: Path, *, basis: dict[str, Any], basis_sha256: str, token: dict[str, Any]) -> dict[str, Any]:
    """clear-all-writes-hold's one durable step (Risk 30 Dec): compare-and-clear the EXACT
    all-writes HELD record (``basis`` and the file's sha256) to REARMED, under the write
    mutex. The epoch, provenance and ticket are carried; the hold's evidence is kept in
    ``rearmed_from``; the token (single-use, never seen spent) binds the old nonce."""
    with mutex(path):
        rec, why = read_record(path)
        if rec is None or rec != basis or file_sha256(path) != basis_sha256:
            raise RuntimeError(f"the write interlock changed ({why or 'another record'})")
        if rec["state"] != HELD or not rec.get("all_writes"):
            raise RuntimeError("only an all-writes HELD record is re-armed")
        if blocked := rearm_blockers(rec):          # Security on b3ed837 (2): never dropped
            raise RuntimeError(f"the held record carries a hold the re-arm never clears ({', '.join(blocked)})")
        if token.get("token_id") in (rec.get("rearm_spent") or []) or token.get("from_nonce") != rec["nonce"]:
            raise RuntimeError("the re-arm token is spent or bound to another hold")
        carried = {k: rec[k] for k in CARRY if k in rec}
        carried["rearmed_from"] = {k: rec.get(k) for k in ("state", "nonce", "at", "why", "all_writes", "post_probe",
                                                            "operator_hold", "held_from", "prior")}
        carried["rearm_cleared"] = sorted(k for k in REARM_CLEARS if k in rec)
        return write_state(path, REARMED, **carried, rearm=token)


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
    dfd = os.open(str(path.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def clean_text(text: Any, limit: int = 300) -> str:
    """Operator text (by / proof / why) through the repo redactor BEFORE it is written."""
    from stock_agent.logging_setup import redact_text

    return redact_text(str(text), [], include_config_secrets=True)[:limit]


OPERATOR_REDACTED = "[redacted]"


def operator_safe(text: Any, limit: int = 300) -> str:
    """Security S-B3-1c: operator free text before it is persisted (and later paged):
    currency amounts stripped, then the page filter (secrets, account ids, 5+ digit
    numbers, filesystem paths, permId / orderId / execId tokens)."""
    from stock_agent.logging_setup import PAGE_WITHHELD, page_safe_text

    out = page_safe_text(text, limit)
    # security on B4: a field the filter emptied is never persisted, paged or printed blank
    return out if out.strip() and out != PAGE_WITHHELD else OPERATOR_REDACTED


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
    if rec.get("proof_started") is not None:     # security S-E1: an interrupted start proof
        return state, (f"an earlier start proof began at {rec.get('proof_started')} and never finished "
                       "(hard stop): not retryable")
    if rec.get("all_writes"):                    # hold-all-writes: every write, own cancels too
        h = rec.get("operator_hold") if isinstance(rec.get("operator_hold"), dict) else {}
        return state, (f"every write is held ({h.get('writer') or 'hold-all-writes'} at {h.get('at') or '?'}): "
                       "no orders, stops, replaces or cancels; no tool clears it in this release")
    if state == CLEAN:
        return CLEAN, None
    if state == FAULT:
        return state, f"a sell-evidence write failed ({rec.get('why') or 'no detail'})"
    return state, _HOLD[state]


def owner_id(pid: int | None = None) -> dict[str, Any] | None:
    """Stage 2 takeover (lead ruling C1): the kernel boot id and the process start time
    (clock ticks since boot, /proc/<pid>/stat field 22) that bind a RUNNING record to
    exactly one process. None when either is unreadable (never provably dead later)."""
    pid = os.getpid() if pid is None else int(pid)
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        start = int(stat[stat.rindex(")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None
    return {"boot_id": boot, "pid": pid, "start": start} if boot else None


def owner_dead(rec: dict[str, Any] | None) -> bool:
    """True only when the record's owner is PROVABLY gone: another boot, or the same boot
    and its pid is absent or now belongs to a process with another start time. A record
    without a complete binding, or anything unreadable, is not provably dead."""
    own = rec.get("owner") if isinstance(rec, dict) else None
    if not (isinstance(own, dict) and isinstance(own.get("boot_id"), str) and own["boot_id"]
            and isinstance(own.get("pid"), int) and own["pid"] > 0 and isinstance(own.get("start"), int)):
        return False
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return False
    if not boot:
        return False
    if boot != own["boot_id"]:
        return True                          # a reboot: the old owner is dead by definition
    if own["pid"] == os.getpid():
        return False
    if not Path(f"/proc/{own['pid']}").exists():
        return Path("/proc/self").exists()   # /proc mounted and the pid is gone
    now = owner_id(own["pid"])
    return now is not None and now["start"] != own["start"]


TAKEOVER_BLOCKERS = ("post_probe", "all_writes", "proof_started", "operator_hold", "bootstrap_burned",
                     "rearm_origin")
"""Security on b3ed837 (1): a re-armed run's RUNNING record is never taken over (its admission
is this process's own re-proof); after a crash it stays held for the staffed re-arm route."""


def takeover_running(path: Path, basis: dict[str, Any], *, epoch_id: Any, audit: dict[str, Any]) -> dict[str, Any]:
    """Stage 2 (lead ruling C1/C2/C6): CAS a dead owner's RUNNING record of the SAME epoch
    to a new RUNNING record owned by this process. Raises on anything else (held)."""
    with mutex(path):
        rec, why = read_record(path)
        if rec is None or rec != basis:
            raise RuntimeError(f"the write interlock changed ({why or 'another record'})")
        if rec["state"] != RUNNING or any(rec.get(k) for k in TAKEOVER_BLOCKERS):
            raise RuntimeError("only a plain RUNNING record can be taken over")
        if epoch_id is None or rec.get("epoch_id") != epoch_id:
            raise RuntimeError("the RUNNING record belongs to another epoch")
        if not owner_dead(rec):
            raise RuntimeError("the RUNNING record's owner is not provably dead")
        fields = _cas_fields(rec, RUNNING, {"takeover": {**audit, "from_nonce": rec["nonce"],
                                                         "from_pid": rec.get("pid")}})
        return write_state(path, RUNNING, **fields)


def write_state(path: Path, state: str, **extra: Any) -> dict[str, Any]:
    if state not in KNOWN:
        raise ValueError(f"unknown interlock state {state!r}")
    extra = {k: clean_text(v) if k in ("by", "proof", "why") else v for k, v in extra.items()}
    extra.pop("owner", None)
    if state == RUNNING and (own := owner_id()) is not None:     # Stage 2 takeover binding (C1)
        extra["owner"] = own
    rec = {**extra, "v": V, "state": state, "at": datetime.now(timezone.utc).isoformat(),
           "nonce": secrets.token_hex(8), "pid": os.getpid()}
    with mutex(path):
        _write(path, rec)
    return rec


def own_running(path: Path | None, nonce: str | None) -> bool:
    """True only while the file still holds this process's own RUNNING record."""
    if path is None or nonce is None:
        return False
    rec, _ = read_record(path)
    return rec is not None and rec["state"] == RUNNING and rec["nonce"] == nonce


def provision_held(path: Path, *, why: str, by: str | None = None, post_probe: bool = False) -> dict[str, Any]:
    """Replace a missing, corrupt or non-clearable-but-safe record with an explicit HELD
    record (fresh nonce). Existing bytes are kept beside it, never discarded. ``post_probe``
    (risk on 3179d2b (7)) marks the all-writes subtype, which ``cas`` never drops."""
    nonce_hint = secrets.token_hex(8)
    with mutex(path):
        if path.exists():
            keep = path.with_name(f"{path.name}.prior-{nonce_hint}")
            _write_bytes(keep, path.read_bytes())
        return write_state(path, HELD, why=why[:300], **({"by": by} if by else {}),
                           **({"post_probe": True} if post_probe else {}))


def _write_bytes(path: Path, data: bytes) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cas(path: Path, nonce: str, state: str, *, expect: str | tuple[str, ...], **extra: Any) -> dict[str, Any]:
    """Compare-and-swap (risk T2): write ``state`` only if the file still holds a complete
    record in the expected prior state(s) AND with ``nonce`` (callers hold agent.lock, the
    shared owner lock, so no other process writes in between). The epoch identity and the
    bootstrap provenance are carried unchanged into every later record and can never be
    rewritten; bound_ticket is carried unless explicitly replaced. Under the write mutex."""
    with mutex(path):
        return _cas_locked(path, nonce, state, expect=expect, **extra)


def _cas_locked(path: Path, nonce: str, state: str, *, expect: str | tuple[str, ...], **extra: Any) -> dict[str, Any]:
    rec, why = read_record(path)
    want = (expect,) if isinstance(expect, str) else tuple(expect)
    if rec is None or rec["nonce"] != nonce or rec["state"] not in want:
        raise RuntimeError(f"the write interlock changed ({why or 'another record or state'})")
    return write_state(path, state, **_cas_fields(rec, state, extra))


def _cas_fields(rec: dict[str, Any], state: str, extra: dict[str, Any]) -> dict[str, Any]:
    """The CAS rules (carried epoch / provenance, sticky subtypes, immutables) applied to
    ``rec``; the fields of the record that replaces it."""
    carried = {k: rec[k] for k in CARRY if k in rec}
    if rec.get("proof_started") is not None:     # security S-E1: never laundered back to a clear
        if state in (CLEAN, CLEARED):
            raise RuntimeError("a record with a start proof in progress never returns to clean or cleared")
        if state in (HELD, FAULT):
            carried["proof_started"] = rec["proof_started"]      # kept for audit
    if rec.get("state") == REARMED:
        # Risk 30 Dec: a re-arm token is single-use: whatever follows, it is spent; only the
        # re-proving start (rearm_proof = the token) reaches RUNNING, every failure is HELD
        tok = (rec.get("rearm") or {}).get("token_id")
        if state == REARMED:
            # Security on b3ed837 (3): the ONE same-state step, the re-proof's durable mark
            # before its first broker read (a crash from here is a spent token at next start)
            if rec.get("rearm_proof_started") is not None or not extra.get("rearm_proof_started"):
                raise RuntimeError("a re-armed record is only re-marked once, by its re-proof's start")
            if set(extra) - {"rearm_proof_started"}:
                raise RuntimeError("the re-proof mark carries nothing else")
            return {**carried, "rearm": rec.get("rearm"), "rearm_proof_started": extra["rearm_proof_started"]}
        if state not in (RUNNING, HELD, FAULT):
            raise RuntimeError("a re-armed record only goes to running (re-proved), held or fault")
        if state == RUNNING and (not tok or extra.get("rearm_proof") != tok):
            raise RuntimeError("only the re-proof of this re-arm token reaches running")
        if state == RUNNING:                     # Risk on b3ed837 (3): the expiry, inside the CAS
            # Risk on c30a336 (R6): the 45 minutes bound the COMPLETION of the re-proof (this
            # CAS, under the write mutex), measured from the token's issued_at at the re-arm;
            # never the process start. A start in time whose reads finish late is HELD.
            exp = _parse_at((rec.get("rearm") or {}).get("expires_at"))
            if exp is None or datetime.now(timezone.utc) >= exp:
                raise RuntimeError("the re-arm token expired")
        carried["rearm_spent"] = [*list(rec.get("rearm_spent") or []), tok]
        if state != RUNNING:
            carried["all_writes"] = True          # a failed re-proof is the all-writes hold again
    if rec.get("post_probe"):                    # risk on 335cbf1 (1): the all-writes hold sticks
        if state in (CLEAN, CLEARED, RUNNING):
            raise RuntimeError("a post-probe hold never returns to clean, cleared or running")
        carried["post_probe"] = True
    if rec.get("all_writes"):                    # hold-all-writes: sticky, its evidence carried
        if state in (CLEAN, CLEARED, RUNNING):
            raise RuntimeError("an all-writes hold never returns to clean, cleared or running")
        carried["all_writes"] = True
        for k in ("operator_hold", "held_from"):
            if k in rec:
                carried[k] = rec[k]
    for k in IMMUTABLE:
        if k in extra and k in carried and extra[k] != carried[k]:
            raise RuntimeError(f"the interlock {k} is immutable within an epoch")
    if carried.get("init_complete") is True and extra.get("init_complete", True) is not True:
        raise RuntimeError("init completion cannot be undone")
    return {**carried, **extra}


def prepare_cas(path: Path, basis: dict[str, Any], state: str, **extra: Any) -> dict[str, Any]:
    """Risk on 3721d2e (1): the slow half of a CAS, OUTSIDE any gate or flock: the record
    that would replace exactly ``basis`` (same CAS rules) is written to a unique temp file
    and fsynced. Nothing is published here; ``publish_prepared_locked`` is the only
    linearisation point and ``discard_prepared`` removes an unpublished temp."""
    if state not in KNOWN:
        raise ValueError(f"unknown interlock state {state!r}")
    fields = {k: clean_text(v) if k in ("by", "proof", "why") else v for k, v in _cas_fields(basis, state, extra).items()}
    fields.pop("owner", None)
    if state == RUNNING and (own := owner_id()) is not None:     # Stage 2 takeover binding (C1)
        fields["owner"] = own
    rec = {**fields, "v": V, "state": state, "at": datetime.now(timezone.utc).isoformat(),
           "nonce": secrets.token_hex(8), "pid": os.getpid()}
    data = json.dumps(rec, sort_keys=True).encode("utf-8")
    tmp = path.with_name(f"{path.name}.tmp-{secrets.token_hex(8)}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return {"tmp": tmp, "rec": rec, "basis": dict(basis)}


def publish_prepared_locked(path: Path, prep: dict[str, Any], check: Callable[[], bool],
                            admit: Any = None) -> dict[str, Any] | None:
    """Caller holds the interlock flock (and its own publication gate). The file must
    still be exactly the prepared basis, and ``check()`` (the caller's epoch / close /
    absolute monotonic bound test) must pass IMMEDIATELY before the atomic replace, which
    is the linearisation point; then the directory fsync. ``admit`` (the caller's close-
    request lock, risk on B4 (1)) is held across exactly ``check()`` and the replace, so a
    close request is ordered strictly before (nothing published) or after. None = not
    published."""
    rec, _ = read_record(path)
    if rec is None or rec != prep["basis"] or prep.get("tmp") is None:
        return None
    with admit if admit is not None else contextlib.nullcontext():
        if not check():
            return None
        os.replace(prep["tmp"], path)
        prep["tmp"] = None
    dfd = os.open(str(path.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
    return prep["rec"]


def discard_prepared(prep: dict[str, Any] | None) -> None:
    tmp = (prep or {}).get("tmp")
    if tmp is not None:
        prep["tmp"] = None
        try:
            os.unlink(tmp)
        except OSError:
            pass


def ticket_sha256(ticket: Any) -> str:
    return hashlib.sha256(json.dumps(ticket, sort_keys=True).encode("utf-8")).hexdigest()


def provenance_expired(rec: dict[str, Any], now: datetime) -> str | None:
    """None while the record carries an intact dress-clear provenance whose non-renewable
    45 min (from the clear) have not run out; else why not."""
    if not isinstance(rec.get("binding"), dict) or not isinstance(rec.get("run_id"), str):
        return "the record carries no bootstrap provenance"
    cleared, exp = _parse_at(rec.get("cleared_at")), _parse_at(rec.get("expires_at"))
    if cleared is None or exp is None or exp - cleared != timedelta(seconds=CLEAR_TTL_S) or now < cleared:
        return "the bootstrap provenance is malformed"
    if now > exp:
        return f"the bootstrap clear expired at {exp.isoformat()} (45 min from the clear, not renewable)"
    return None


_OPERATOR_LABEL = "operator "
_HOLD_BOOK_KEY = "ibkr_hold_book"


def _ro(path: Path) -> Any:
    import sqlite3

    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


def never_admitted(db: Path, rec: dict[str, Any], *, allow_ref: str | None = None) -> list[str]:
    """Risk (2): the epoch's ORIGINAL artefacts, read from disk (read-only), are exactly as
    init-orders-db left them plus offline operator actions: the epoch identity row matches
    the record's (init complete), and no id map, send, intent, reservation, latch,
    quarantine, foreign activity, option state, fill, high-water send or sell-evidence file
    exists, with no deleted rows either (sqlite_sequence). A probe ticket is allowed only
    when it is exactly the one bound to this epoch (approve-probe) and unused.
    ``allow_ref`` (the final probe socket check only) also admits that one consumed probe's
    own id-map row, entry intent, send row and debit. Returns the gaps (empty = proven)."""
    from stock_agent.ibkr import entry_fence

    epoch = rec.get("epoch_id")
    if not (isinstance(epoch, str) and _NONCE.fullmatch(epoch)) or rec.get("init_complete") is not True:
        return ["the record has no complete init-orders-db epoch"]
    if not db.is_file():
        return ["the orders DB is missing"]
    gaps: list[str] = []
    bound = rec.get("bound_ticket")
    # state ledger L1 (29 Dec 2026): a PDT exec_coverage stamp is a read-only reconciliation
    # (no send); its deletes are still caught by sqlite_sequence. short_position still holds.
    may_have_rows = {"entry_fence", "entry_fence_log", "send_log", "adapter_state", "sqlite_sequence",
                     "exec_coverage"}
    if allow_ref:
        may_have_rows |= {"orders", "entry_intents"}

    def ours(ref: Any) -> bool:
        return str(ref).startswith(_OPERATOR_LABEL) or (allow_ref is not None and ref == allow_ref)
    try:
        con = _ro(db)
    except Exception as e:  # noqa: BLE001
        return [f"the orders DB is unreadable ({type(e).__name__})"]
    try:
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        counts = {t: con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
        gaps += [f"{t} has {n} rows" for t, n in counts.items() if n and t not in may_have_rows]
        state = dict(con.execute("SELECT key, value FROM adapter_state").fetchall())
        if state.get(EPOCH_KEY) != epoch:
            gaps.append("the orders DB is not this epoch's (identity row missing or different)")
        # the Stage 2 rollback witness salt (provision-stage2-witness; stage2_witness.SALT_KEY)
        if set(state) - {EPOCH_KEY, _HOLD_BOOK_KEY, "ibkr_stage2_witness_salt"}:
            gaps.append("adapter state has rows init-orders-db did not write")
        if _HOLD_BOOK_KEY in state:
            hb = json.loads(state[_HOLD_BOOK_KEY])
            if any(hb.get(k) for k in ("execs", "cancel_holds", "covered", "order_shares", "fixes")):
                gaps.append("the hold book holds executions or orders")
        for kind, ref in con.execute("SELECT kind, client_order_id FROM send_log"):
            if not ((kind == "operator" and str(ref).startswith(_OPERATOR_LABEL)) or (allow_ref and ref == allow_ref)):
                gaps.append("the send log has a send row")
                break
        if any(not ours(r[0]) for r in con.execute("SELECT client_order_id FROM entry_fence_log")):
            gaps.append("the entry fence log has a send row")
        if allow_ref:
            for t in ("orders", "entry_intents"):
                if any(r[0] != allow_ref for r in con.execute(f"SELECT client_order_id FROM {t}")):
                    gaps.append(f"{t} has a row of another order")
        if "sqlite_sequence" in tables:
            for name, seq in con.execute("SELECT name, seq FROM sqlite_sequence").fetchall():
                if int(seq) != counts.get(name, 0):
                    gaps.append(f"{name} had rows deleted")
        row = con.execute("SELECT state FROM entry_fence WHERE id=1").fetchone()
        st = entry_fence.load(None if row is None else row[0])
    except Exception as e:  # noqa: BLE001 - unknown = admitted
        return gaps + [f"the orders DB could not be checked ({type(e).__name__})"]
    finally:
        con.close()
    probe = st.get("probe")
    spent = allow_ref is not None and isinstance(probe, dict) and probe.get("ref") == allow_ref
    if (st.get("probe_used") or probe is not None) and not spent:
        gaps.append("the probe ticket of this epoch is spent")
    if not spent and (st.get("day_usd") or st.get("cum_usd")):
        gaps.append("the entry budget was debited")
    tk = st.get("ticket")
    if tk is not None:
        if not isinstance(bound, dict) or bound.get("sha256") != ticket_sha256(tk) \
                or bound.get("rev") != st.get("ticket_rev") or bound.get("epoch_id") != epoch:
            gaps.append("the probe ticket is not the one bound to this epoch")
    if st.get("resubmit_off") not in (None, st.get("ticket_rev")):
        gaps.append("the resubmit declaration is for another ticket")
    return gaps + _side_files(db, allow_ref)


def _side_files(db: Path, allow_ref: str | None) -> list[str]:
    gaps: list[str] = []
    hw = db.with_name(db.name + ".hw")
    try:
        if hw.exists():
            h = json.loads(hw.read_text(encoding="utf-8"))
            if any(s.get("kind") != "operator" and not (allow_ref and s.get("ref") == allow_ref)
                   for s in h.get("sends", [])):
                gaps.append("the high-water sidecar records a send")
            if not allow_ref and (str(h.get("cum_usd")) != "0" or str(h.get("day_usd")) != "0" or h.get("probe_used")):
                gaps.append("the high-water sidecar records a debit")
    except Exception as e:  # noqa: BLE001
        gaps.append(f"the high-water sidecar is unreadable ({type(e).__name__})")
    wal = db.with_name(db.name + ".latch-wal")
    try:
        with os.scandir(wal) as it:
            if [e.name for e in it if e.name != ".probe.tmp"]:
                gaps.append("sell evidence is pending (.latch-wal)")
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        gaps.append(f"the sell-evidence folder is unreadable ({type(e).__name__})")
    fills = db.with_name("ibkr_fills.sqlite3")
    if fills.exists():
        try:
            con = _ro(fills)
            try:
                for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                    if t != "write_probe" and con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]:
                        gaps.append(f"the fill journal has {t} rows")
            finally:
                con.close()
        except Exception as e:  # noqa: BLE001
            gaps.append(f"the fill journal is unreadable ({type(e).__name__})")
    return gaps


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
    text = ", ".join(f"{k} {inv.get(k)}" for k in keys) + (f", history {hist}" if hist else "")
    if inv.get("incoherent"):              # an event voided the proof: say so first
        text = f"{inv['incoherent']}; {text}"
    return text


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
