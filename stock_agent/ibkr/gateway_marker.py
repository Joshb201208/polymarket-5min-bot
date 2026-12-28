"""Gateway health marker gate (lead ruling; contract from ibkr_gateway_ops_engineer, c807f5d).

The health service (non-root `ibkr-health` user, timer every ~60 s) atomically rewrites
three sibling files on every successful run:

    status    exactly "ready\\n"
    mode      exactly "write_enabled\\n" or "read_only\\n"
    settings  exactly "verified_by_operator\\n" or "unverified\\n"

Writes are allowed only when all three say the good thing, each file is at most
MAX_AGE_S old (mtime; a future mtime fails closed), and, on the production path, each is
a regular non-symlink file owned by `ibkr-health` with mode exactly 0644. Anything else
(missing, unreadable, stale, malformed) is read-only. This is in addition to, never
instead of, IBKR_ALLOW_LIVE + the account pin + session readiness.
"""

from __future__ import annotations

import hashlib
import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_MODE_FILE = Path("/run/ibkr-gateway-health/mode")
HEALTH_USER = "ibkr-health"
# Security plan r3 review (138f1dd5) G5: the paper profile's marker is this fixed path,
# written by its own user, and is ALWAYS read strictly (owner + 0644); a caller cannot turn
# that off. The live default path, live user and strict rule are unchanged.
PAPER_MODE_FILE = Path("/run/ibkr-paper-health/mode")
PAPER_HEALTH_USER = "ibkr-stage2-paper-health"
MAX_AGE_S = 180.0
_FUTURE_SLACK_S = 5.0
_EXPECT = {"status": "ready\n", "mode": "write_enabled\n", "settings": "verified_by_operator\n"}
_MAX_BYTES = 64


def _health_uid() -> int | None:
    try:
        import pwd

        return pwd.getpwnam(HEALTH_USER).pw_uid
    except (ImportError, KeyError):
        return None


def _paper_health_uid() -> int | None:
    try:
        import pwd

        return pwd.getpwnam(PAPER_HEALTH_USER).pw_uid
    except (ImportError, KeyError):
        return None


def mode_path_reason(allow_live: Any, mode_file: Any) -> str | None:
    """G5: paper mode (IBKR_ALLOW_LIVE exactly false) reads only the paper marker path; live
    mode never reads it. Unknown mode refuses. Fixed text only."""
    p = Path(str(mode_file)) if mode_file else None
    if allow_live is False:
        return None if p == PAPER_MODE_FILE else "paper mode needs the paper gateway health marker path"
    if allow_live is True:
        return None if p is not None and p != PAPER_MODE_FILE else "live mode refuses the paper gateway health marker"
    return "IBKR_ALLOW_LIVE is not a strict true/false (unknown mode)"


@dataclass(frozen=True)
class MarkerState:
    """kind: "ok" | "stop" (fresh mode=read_only: the operator said stop) | "unverified"
    (fresh settings=unverified: attestation lapsed, not an instruction) | "degraded"
    (stale or missing: the health check is not reporting) | "invalid"
    (wrong owner/mode, symlink, unreadable, malformed, future-dated: fail closed)."""

    kind: str
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.kind == "ok"


def marker_state(mode_file: Path | str | None, *, strict: bool | None = None,
                 now: Callable[[], float] = time.time, max_age_s: float = MAX_AGE_S,
                 uid: int | None = None, paper_uid: int | None = None) -> MarkerState:
    """Never raises. Checks every file; "invalid" beats "stop" beats "degraded". ``uid``: the
    health user's uid resolved earlier (the write-flock sink never looks it up);
    ``paper_uid`` likewise for the paper path, which is always strict (G5)."""
    if not mode_file:
        return MarkerState("invalid", "gateway health marker path is not configured")
    mode_path = Path(mode_file)
    if mode_path == PAPER_MODE_FILE:
        strict = True                                   # G5: never non-strict, whatever was asked
        uid = paper_uid if paper_uid is not None else _paper_health_uid()
        if uid is None:
            return MarkerState("invalid", f"gateway health user {PAPER_HEALTH_USER!r} does not exist")
    else:
        strict = (mode_path == DEFAULT_MODE_FILE) if strict is None else strict
        uid = (uid if uid is not None else _health_uid()) if strict else None
        if strict and uid is None:
            return MarkerState("invalid", f"gateway health user {HEALTH_USER!r} does not exist")
    t = now()
    found: dict[str, MarkerState] = {}
    for name, want in _EXPECT.items():
        p = mode_path if name == "mode" else mode_path.with_name(name)
        found[name] = _one(p, name, want, strict=strict, uid=uid, t=t, max_age_s=max_age_s)
    for kind in ("invalid", "stop", "unverified", "degraded"):
        bad = [m.reason for m in found.values() if m.kind == kind]
        if bad:
            return MarkerState(kind, "; ".join(r for r in bad if r))
    return MarkerState("ok")


_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)


def _read_fd(fd: int, limit: int) -> bytes:
    """Read at most ``limit`` bytes from ``fd`` (looping over short reads)."""
    chunks, n = [], 0
    while n < limit:
        b = os.read(fd, limit - n)
        if not b:
            break
        chunks.append(b)
        n += len(b)
    return b"".join(chunks)


def _one(p: Path, name: str, want: str, *, strict: bool, uid: int | None, t: float,
         max_age_s: float) -> MarkerState:
    """Security S-B2-2 (df08ece): lstat, then open the same name with O_NOFOLLOW |
    O_NONBLOCK and require the open descriptor to be the lstat'ed regular inode; owner, mode
    and age are validated from fstat of that descriptor and the content is read from it (no
    stat-to-open race)."""
    try:
        ls = os.lstat(p)
    except FileNotFoundError:
        return MarkerState("degraded", f"gateway health {name} file is missing")
    except OSError as e:
        return MarkerState("invalid", f"gateway health {name} file unreadable ({type(e).__name__})")
    if stat.S_ISLNK(ls.st_mode) or not stat.S_ISREG(ls.st_mode):
        return MarkerState("invalid", f"gateway health {name} file is not a regular file")
    try:
        fd = os.open(str(p), _OPEN_FLAGS)
    except OSError as e:
        return MarkerState("invalid", f"gateway health {name} file unreadable ({type(e).__name__})")
    try:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (ls.st_dev, ls.st_ino) or not stat.S_ISREG(st.st_mode):
            return MarkerState("invalid", f"gateway health {name} file changed while it was opened")
        if strict and (st.st_uid != uid or stat.S_IMODE(st.st_mode) != 0o644):
            return MarkerState("invalid", f"gateway health {name} file has the wrong owner or permissions")
        if stat.S_IMODE(st.st_mode) & 0o022:
            return MarkerState("invalid", f"gateway health {name} file is group/world writable")
        age = t - st.st_mtime
        if age < -_FUTURE_SLACK_S:
            return MarkerState("invalid", f"gateway health {name} file is dated in the future")
        if age > max_age_s:
            return MarkerState("degraded", f"gateway health {name} file is stale ({age:.0f}s old)")
        try:
            text = _read_fd(fd, _MAX_BYTES + 1).decode("ascii")
        except (OSError, UnicodeDecodeError) as e:
            return MarkerState("invalid", f"gateway health {name} file unreadable ({type(e).__name__})")
    except OSError as e:
        return MarkerState("invalid", f"gateway health {name} file unreadable ({type(e).__name__})")
    finally:
        os.close(fd)
    if text == want:
        return MarkerState("ok")
    if name == "mode" and text == "read_only\n":
        return MarkerState("stop", "gateway health mode is 'read_only' (operator stop)")
    if name == "settings" and text == "unverified\n":
        return MarkerState("unverified", "gateway settings no longer verified")
    return MarkerState("invalid", f"gateway health {name} file is malformed")


def marker_paths(mode_file: Path | str) -> tuple[Path, ...]:
    """Every file ``marker_state`` reads for this mode file."""
    mode_path = Path(mode_file)
    return tuple(mode_path if name == "mode" else mode_path.with_name(name) for name in _EXPECT)


_WITNESS_MAX = 4096


def file_witness(paths: Any) -> tuple[tuple[Any, ...], ...]:
    """Lead on the B2 draft (tester): the identity of each local witness file, taken under
    the write flock: absent (a clean lstat ENOENT only), or (device, inode, size, mtime_ns,
    ctime_ns, sha256 of the content) read through O_NOFOLLOW from a regular file whose open
    descriptor is the lstat'ed inode. Any other error, a symlink, a non-regular or an
    oversized file RAISES (the caller refuses). No callback, no SQLite, no network."""
    out: list[tuple[Any, ...]] = []
    for p in paths:
        p = str(p)
        try:
            ls = os.lstat(p)
        except FileNotFoundError:
            out.append((p, "absent"))
            continue
        if not stat.S_ISREG(ls.st_mode):
            raise OSError(f"witness {p} is not a regular file")
        fd = os.open(p, _OPEN_FLAGS)
        try:
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) != (ls.st_dev, ls.st_ino) or not stat.S_ISREG(st.st_mode):
                raise OSError(f"witness {p} changed while it was opened")
            if st.st_size > _WITNESS_MAX:
                raise OSError(f"witness {p} is too large")
            raw = _read_fd(fd, _WITNESS_MAX + 1)     # security S-B2-2: loop over short reads
            if len(raw) > _WITNESS_MAX or len(raw) != st.st_size:
                raise OSError(f"witness {p} changed size while it was read")
        finally:
            os.close(fd)
        out.append((p, st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_size, st.st_mtime_ns, st.st_ctime_ns,
                    hashlib.sha256(raw).hexdigest()))
    return tuple(out)


def boot_health_uid() -> int | None:
    """The health user's uid, resolved once at startup (outside any write flock)."""
    try:
        return _health_uid()
    except Exception:  # noqa: BLE001 - unknown = the sink's strict check fails closed
        return None


def boot_paper_health_uid() -> int | None:
    """The paper health user's uid, resolved once at startup (None = the paper path fails closed)."""
    try:
        return _paper_health_uid()
    except Exception:  # noqa: BLE001
        return None


def marker_problem(mode_file: Path | str | None, **kw: Any) -> str | None:
    """None when every marker is fresh and good, else the reason."""
    st = marker_state(mode_file, **kw)
    return None if st.ok else st.reason


__all__ = ["DEFAULT_MODE_FILE", "MAX_AGE_S", "MarkerState", "marker_problem", "marker_state"]
