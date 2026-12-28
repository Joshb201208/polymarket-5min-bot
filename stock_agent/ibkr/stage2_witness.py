"""Stage 2 rollback witness, kept OUTSIDE the orders DATA_DIR. Risk's advance ruling on
ee24ace and Security S1 on d940dcef, 28 Dec.

The orders DB and its ``.hw`` live in DATA_DIR, so a restore of that whole directory
brings back an older DB and an older ``.hw`` that agree with each other. This witness
lives elsewhere (pinned config ``IBKR_STAGE2_WITNESS_FILE``; Ops provisions
``/var/lib/ibkr-stage2-witness``), so an ordinary DATA_DIR restore leaves it at its
newer state. The restore is then detected and every Stage 2 write is held.

File (JSON, 0600, owner = the bot's euid, one link, at most 16 KiB)::

    {"v": 1, "kind": "ibkr-stage2-witness", "salt": <64 hex>, "binding": <64 hex>,
     "state": {...}, "held": null | {"at": <iso>, "code": <fixed text>},
     "dev": <int, informational>, "provisioned_at": <iso>, "provisioned_by": <operator>}

- ``salt`` is 32 random bytes, made at provisioning. It is also kept in the DB
  (adapter_state ``ibkr_stage2_witness_salt``).
- ``binding`` = HMAC-SHA256(salt, "<epoch_id>:<db st_ino>:<account_fp>"), where
  ``account_fp`` is the bare 64 hex of the durable Stage 2 envelope's keyed fingerprint
  (``"hmac-sha256:" + 64 hex``, written by set-envelope, read through stage2_envelope's
  single strict reader). It ties the witness to the approved account, the epoch
  (init-orders-db) and that DB file. Neither the raw account nor the envelope key is
  used here. The fingerprint is re-read on every check: a change = BINDING = HOLD. ``dev`` (the DB's st_dev) is informational:
  a change is logged, never enforced (it can change across a reboot).
- ``state`` (see ``state``) holds no money: the s2_log sequence and an HMAC chain over
  every s2_log row, the tripped NY session dates, the first-entry phase and ref, and the
  row counts of s2_confirm / s2_res / released s2_res / s2_flows.

Order of durability, inside the store's BEGIN IMMEDIATE: witness fsync, then ``.hw``,
then COMMIT. The witness is stamped FIRST. A crash after the witness write and before
COMMIT leaves the witness ahead of the DB. That case is a mismatch, which means HOLD;
it can never read as "witness behind = fine". The DB must EQUAL the witness: ahead,
behind or diverged are all a mismatch.

A mismatch, or a missing or unreadable witness once there is Stage 2 history, is a
STICKY hold. It is written into the witness when the witness is readable, and into the
DB (``s2_hold``). No code path clears it. Recovery is a separately approved procedure,
after a fresh full broker reconciliation; a new DB or epoch is never permission.

Only the explicit, stopped ``provision-stage2-witness`` operator verb creates the file
(exclusive link). Order: init-orders-db, then set-envelope (the keyed step), then
provisioning. It needs the epoch, the envelope's well-formed fingerprint, a DB with no
Stage 2 rows, and no witness file yet. The runtime never creates or recreates it.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import logging
import os
import secrets
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

V = 1
KIND = "ibkr-stage2-witness"
MAX_BYTES = 16384
SALT_KEY = "ibkr_stage2_witness_salt"
CONFIG_KEY = "IBKR_STAGE2_WITNESS_FILE"
EPOCH_KEY = "ibkr_bootstrap_epoch"       # write_interlock.EPOCH_KEY (init-orders-db)
S2_TABLES = ("s2_log", "s2_loss", "s2_res", "s2_first", "s2_flows", "s2_confirm")

# fixed, non-enumerating hold texts (Security: no paths, digests, nonces or money)
NOT_CONFIGURED = "Stage 2 rollback witness not configured"
NOT_ALLOWED = "Stage 2 rollback witness path not allowed"
NOT_PROVISIONED = "Stage 2 rollback witness not provisioned"
MISSING = "Stage 2 rollback witness missing"
UNREADABLE = "Stage 2 rollback witness unreadable"
BINDING = "Stage 2 rollback witness bound to another account fingerprint, epoch or orders DB"
MISMATCH = "Stage 2 risk state does not match its rollback witness"
HELD = "Stage 2 hard hold (rollback witness)"
NOT_PERSISTENT = "Stage 2 rollback witness has no persistent orders DB to protect"
HW_MISMATCH = "the orders DB does not match its high-water"
# reasons that are evidence of a restore / loss (sticky), versus setup gaps (not sticky)
STICKY = (MISSING, UNREADABLE, BINDING, MISMATCH)


class WitnessError(RuntimeError):
    """A witness file that cannot be trusted or written (the text is a fixed category)."""


@dataclass(frozen=True)
class WitnessConfig:
    path: Path | None              # IBKR_STAGE2_WITNESS_FILE (None = unset)
    data_dir: Path | None


def from_config(config: Any) -> WitnessConfig:
    raw = str(getattr(config, CONFIG_KEY, "") or "").strip()
    d = getattr(config, "DATA_DIR", None)
    return WitnessConfig(Path(raw) if raw else None, Path(d) if d else None)


def attach(store: Any, config: Any) -> Any:
    """Give an orders store its witness configuration (make_order_store, operator verbs)."""
    store.s2_witness = from_config(config)
    return store


def path_reason(cfg: WitnessConfig | None) -> str | None:
    """Security: canonical, outside DATA_DIR and the checkout, in a private directory
    owned by the bot's euid (lstat, never followed)."""
    if cfg is None or cfg.path is None:
        return NOT_CONFIGURED
    p = cfg.path
    try:
        if not p.is_absolute() or p.name in ("", ".", ".."):
            return NOT_ALLOWED
        parent = p.parent
        if parent.resolve(strict=True) != parent:
            return NOT_ALLOWED                       # a symlink or a non-canonical parent
        from stock_agent.config import _REPO_ROOT
        forbidden = [_REPO_ROOT.resolve()]
        if cfg.data_dir is not None:
            forbidden.append(cfg.data_dir.resolve())
        if any(parent == f or parent.is_relative_to(f) for f in forbidden):
            return NOT_ALLOWED
        st = os.lstat(parent)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
            return NOT_ALLOWED
        if os.path.lexists(p) and stat.S_ISLNK(os.lstat(p).st_mode):
            return NOT_ALLOWED
    except (OSError, ValueError, RuntimeError):
        return NOT_ALLOWED
    return None


# ------------------------------------------------------------------ the state (no money)


def _has_tables(db: Any) -> bool:
    got = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return all(t in got for t in S2_TABLES)


def history(db: Any) -> bool:
    """Any Stage 2 row at all (an epoch with history is never provisioned fresh)."""
    got = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return any(t in got and db.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone() for t in S2_TABLES)


def db_salt(db: Any) -> str:
    try:
        r = db.execute("SELECT value FROM adapter_state WHERE key=?", (SALT_KEY,)).fetchone()
    except Exception:  # noqa: BLE001 - no adapter_state = no salt
        return ""
    v = None if r is None else r[0]
    return v if isinstance(v, str) and len(v) == 64 else ""


def _epoch(db: Any) -> str:
    try:
        r = db.execute("SELECT value FROM adapter_state WHERE key=?", (EPOCH_KEY,)).fetchone()
    except Exception:  # noqa: BLE001
        return ""
    v = None if r is None else r[0]
    return v if isinstance(v, str) else ""


EMPTY: dict[str, Any] = {"seq": 0, "chain": "0" * 64, "trips": [], "first": "none", "claims": 0, "res": 0,
                         "released": 0, "flows": 0}


def state(db: Any, salt: str | None = None) -> dict[str, Any]:
    """The Stage 2 progression, money-free. The HMAC chain (keyed by the salt) covers every
    s2_log row, so an edited or deleted row is caught without storing amounts."""
    key = bytes.fromhex(salt if salt is not None else db_salt(db) or "")
    chain, seq = "0" * 64, 0
    if not _has_tables(db):
        return dict(EMPTY)
    for row in db.execute("SELECT id, kind, ref, detail, at FROM s2_log ORDER BY id"):
        chain = hmac.new(key, (chain + json.dumps(list(row))).encode("utf-8"), hashlib.sha256).hexdigest()
        seq = int(row[0])
    first = db.execute("SELECT ref, settled_at FROM s2_first WHERE id=1").fetchone()
    return {
        "seq": seq, "chain": chain,
        "trips": sorted(str(r[0]) for r in db.execute("SELECT session FROM s2_loss WHERE tripped_at IS NOT NULL")),
        "first": "none" if first is None else f"{'discharged' if first[1] else 'reserved'}:{first[0]}",
        "claims": int(db.execute("SELECT COUNT(*) FROM s2_confirm").fetchone()[0]),
        "res": int(db.execute("SELECT COUNT(*) FROM s2_res").fetchone()[0]),
        "released": int(db.execute("SELECT COUNT(*) FROM s2_res WHERE released_at IS NOT NULL").fetchone()[0]),
        "flows": int(db.execute("SELECT COUNT(*) FROM s2_flows").fetchone()[0]),
    }


def _db_identity(db: Any) -> tuple[int, int] | None:
    rows = db.execute("PRAGMA database_list").fetchall()
    f = next((r[2] for r in rows if r[1] == "main"), "") or ""
    if not f:
        return None
    st = os.stat(f)
    return st.st_dev, st.st_ino


FP_KEY = "account_fp"              # the durable envelope's keyed account fingerprint (Lead, 28 Dec)
FP_READER = "account_fp_hex"       # stage2_envelope's single strict reader (broker-execution owns it)


def _read_account_fp(db: Any) -> str | None:
    """The bare 64-hex account fingerprint from the durable Stage 2 envelope, through the ONE
    shared strict reader (stage2_envelope); None when the envelope, the field or the reader is
    absent or the value is not canonical. Never a second parser, never the raw account, never
    the envelope key (Security option (b))."""
    try:
        r = db.execute("SELECT state FROM entry_fence WHERE id=1").fetchone()
        env = json.loads(r[0]).get("envelope") if r is not None else None
        if not isinstance(env, dict) or env.get(FP_KEY) is None:
            return None
        from stock_agent.ibkr import stage2_envelope
        reader = getattr(stage2_envelope, FP_READER, None)
        if reader is None:
            return None                              # fail closed until the reader exists
        fp = reader(env[FP_KEY])
    except Exception:  # noqa: BLE001 - malformed = no fingerprint (refuse / hold)
        return None
    return fp if isinstance(fp, str) and len(fp) == 64 else None


def _account_fp(db: Any) -> str | None:
    return _read_account_fp(db)


def binding(db: Any, salt: str, fp: str) -> str:
    """Enforced: epoch, the DB file's inode, the durable envelope's keyed account fingerprint
    (bare 64 hex). st_dev is NOT bound (Lead / Risk / Security, 28 Dec): it can change across
    a reboot (LVM / dm / NVMe numbering) while the file is the same; it is kept in the
    witness for information only (``dev``)."""
    ident = _db_identity(db) or (0, 0)
    msg = f"{_epoch(db)}:{ident[1]}:{fp}".encode("ascii")
    return hmac.new(bytes.fromhex(salt), msg, hashlib.sha256).hexdigest()


# ------------------------------------------------------------------ file I/O


def read(path: Path) -> dict[str, Any] | None:
    """None = no file; WitnessError(UNREADABLE) when it is not a trusted, valid witness."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        return None
    except OSError:
        raise WitnessError(UNREADABLE) from None
    try:
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1
                    or st.st_mode & 0o077):
                raise WitnessError(UNREADABLE)
            raw = f.read(MAX_BYTES + 1)
            end = os.fstat(f.fileno())
            cur = os.lstat(path)
        ident = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)  # noqa: E731
        if len(raw) > MAX_BYTES or ident(st) != ident(end) or ident(st) != ident(cur):
            raise WitnessError(UNREADABLE)
        w = json.loads(raw)
        if (not isinstance(w, dict) or w.get("v") != V or w.get("kind") != KIND
                or not isinstance(w.get("salt"), str) or len(w["salt"]) != 64
                or not isinstance(w.get("binding"), str) or not isinstance(w.get("state"), dict)):
            raise WitnessError(UNREADABLE)
        bytes.fromhex(w["salt"])
        return w
    except WitnessError:
        raise
    except Exception:  # noqa: BLE001 - malformed = untrusted
        raise WitnessError(UNREADABLE) from None


def _encode(w: dict[str, Any]) -> bytes:
    raw = (json.dumps(w, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    if len(raw) > MAX_BYTES:
        raise WitnessError("Stage 2 rollback witness too large")
    return raw


def _sync_dir(d: Path) -> None:
    fd = os.open(d, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class _Lock:
    """<witness>.lock: serialises witness writers (flock; 0600, never followed)."""

    def __init__(self, path: Path) -> None:
        self.p = path.with_name(path.name + ".lock")

    def __enter__(self) -> _Lock:
        self.fd = os.open(self.p, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a: Any) -> None:
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)


def _tmp(path: Path, raw: bytes) -> Path:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def write(path: Path, w: dict[str, Any]) -> None:
    """Replace an EXISTING witness (never creates one): temp 0600 + fsync, replace, dir fsync."""
    raw = _encode(w)
    with _Lock(path):
        st = os.lstat(path)                          # FileNotFoundError: never re-created here
        if not stat.S_ISREG(st.st_mode):
            raise WitnessError(UNREADABLE)
        tmp = _tmp(path, raw)
        try:
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        _sync_dir(path.parent)


# ------------------------------------------------------------------ runtime check


def _held(code: Any) -> str:
    return f"{HELD}: {code if code in STICKY else 'recorded'}"


def is_sticky(why: str | None) -> bool:
    """A reason that is (or makes) a permanent hold, as opposed to a setup gap."""
    return why is not None and (why in STICKY or why.startswith(HELD))


def _db_hold(db: Any) -> str | None:
    try:
        r = db.execute("SELECT code FROM s2_hold WHERE id=1").fetchone()
    except Exception:  # noqa: BLE001 - no table yet = no DB-side hold
        return None
    return None if r is None else _held(r[0])


def reason(db: Any, cfg: WitnessConfig | None) -> str | None:
    """None, or the fixed category of why Stage 2 state cannot be trusted (read only).
    An in-memory DB has nothing to protect (the read-only client): None."""
    if _db_identity(db) is None:
        return None
    if why := _db_hold(db):
        return why
    if why := path_reason(cfg):
        return why
    assert cfg is not None and cfg.path is not None
    try:
        w = read(cfg.path)
    except WitnessError:
        return UNREADABLE
    if w is None:
        return MISSING if history(db) else NOT_PROVISIONED
    if w.get("held"):
        return _held(w["held"].get("code") if isinstance(w["held"], dict) else None)
    salt = db_salt(db)
    fp = _account_fp(db)                             # re-read from the durable envelope every time
    if not salt or fp is None or not hmac.compare_digest(salt, w["salt"]) or not hmac.compare_digest(
            binding(db, salt, fp), w["binding"]):
        return BINDING
    if state(db, salt) != w["state"]:
        return MISMATCH
    _note_dev(db, w)
    return None


def _note_dev(db: Any, w: dict[str, Any]) -> None:
    """Informational only: the DB's device number moved (e.g. renumbered at boot)."""
    ident = _db_identity(db)
    if ident is not None and w.get("dev") is not None and w.get("dev") != ident[0]:
        logger.warning("Stage 2 rollback witness: the orders DB device number changed (informational, not enforced)")


def guard(db: Any, cfg: WitnessConfig | None) -> str | None:
    """``reason``, made sticky for evidence of a restore or loss: written into the witness
    (when readable) and into the DB (``s2_hold``, in the caller's transaction)."""
    why = reason(db, cfg)
    if why not in STICKY:
        return why
    at = datetime.now(timezone.utc).isoformat()
    try:
        db.execute("CREATE TABLE IF NOT EXISTS s2_hold (id INTEGER PRIMARY KEY CHECK (id=1), at TEXT, code TEXT)")
        db.execute("INSERT OR IGNORE INTO s2_hold (id, at, code) VALUES (1,?,?)", (at, why))
    except Exception:  # noqa: BLE001 - still refused now; detected again next time
        pass
    if cfg is not None and cfg.path is not None and why != UNREADABLE:
        try:
            w = read(cfg.path)
            if w is not None and not w.get("held"):
                write(cfg.path, {**w, "held": {"at": at, "code": why}})
        except Exception:  # noqa: BLE001 - the DB-side hold and the condition remain
            pass
    return why


def stamp(db: Any, cfg: WitnessConfig | None) -> bool:
    """Inside the caller's BEGIN IMMEDIATE, after its writes and BEFORE COMMIT: carry the
    Stage 2 state into the witness (fsynced). Raises on failure (the caller rolls back; a
    replaced witness that then has no commit is ahead = HOLD next time). Returns False
    when there is nothing to stamp (an in-memory DB, or the state is unchanged)."""
    if _db_identity(db) is None:
        return False
    if (why := path_reason(cfg)) is not None:
        raise WitnessError(why)
    assert cfg is not None and cfg.path is not None
    w = read(cfg.path)
    if w is None:
        raise WitnessError(NOT_PROVISIONED)
    if w.get("held"):
        raise WitnessError(HELD)
    st = state(db, w["salt"])
    if st == w["state"]:
        return False
    ident = _db_identity(db)
    write(cfg.path, {**w, "state": st, "dev": ident[0] if ident else None})
    return True


# ------------------------------------------------------------------ provisioning (stopped bot only)


def provision(db: Any, cfg: WitnessConfig, *, by: str, put_salt: Any, require_epoch: bool = True) -> dict[str, Any]:
    """Create the witness for a genuinely fresh epoch: an exclusive link, never a replace.
    ``put_salt(salt)`` stores the salt in the DB's adapter_state BEFORE the witness exists
    (a crash in between leaves a salt and no witness: re-run; the same salt is reused).
    Refuses (WitnessError) when the path is not allowed, the epoch is not initialised, the
    durable envelope has no well-formed keyed account fingerprint, the DB has any Stage 2
    row or a hold, or a witness file already exists. Needs no key and no raw account."""
    if (why := path_reason(cfg)) is not None:
        raise WitnessError(why)
    assert cfg.path is not None
    if require_epoch and not _epoch(db):
        raise WitnessError("Stage 2 rollback witness needs an initialised epoch (init-orders-db)")
    fp = _account_fp(db)
    if fp is None:
        raise WitnessError("Stage 2 rollback witness needs the durable envelope's account fingerprint (set-envelope)")
    if _db_identity(db) is None:
        raise WitnessError("Stage 2 rollback witness needs a file orders DB")
    if history(db) or _db_hold(db):
        raise WitnessError("Stage 2 history already exists: not a fresh epoch; no witness is provisioned")
    with _Lock(cfg.path):
        if os.path.lexists(cfg.path):
            raise WitnessError("a Stage 2 rollback witness already exists: not replaced")
        salt = db_salt(db)
        if not salt:
            salt = secrets.token_hex(32)
            put_salt(salt)
            if db_salt(db) != salt:
                raise WitnessError("the witness salt was not stored in the orders DB")
        w = {"v": V, "kind": KIND, "salt": salt, "binding": binding(db, salt, fp),
             "state": state(db, salt), "held": None, "dev": _db_identity(db)[0], "provisioned_at": datetime.now(timezone.utc).isoformat(),
             "provisioned_by": str(by)[:80]}
        tmp = _tmp(cfg.path, _encode(w))
        try:
            os.link(tmp, cfg.path)                   # exclusive: FileExistsError if it appeared
        finally:
            tmp.unlink(missing_ok=True)
        _sync_dir(cfg.path.parent)
    if read(cfg.path) != w:
        raise WitnessError(UNREADABLE)
    return {"provisioned_at": w["provisioned_at"], "state": w["state"]}


__all__ = ["CONFIG_KEY", "EMPTY", "is_sticky", "SALT_KEY", "WitnessConfig", "WitnessError", "attach", "from_config", "guard",
           "path_reason", "provision", "reason", "stamp", "state"]
