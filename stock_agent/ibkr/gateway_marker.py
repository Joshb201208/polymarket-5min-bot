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

import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_MODE_FILE = Path("/run/ibkr-gateway-health/mode")
HEALTH_USER = "ibkr-health"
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
                 now: Callable[[], float] = time.time, max_age_s: float = MAX_AGE_S) -> MarkerState:
    """Never raises. Checks every file; "invalid" beats "stop" beats "degraded"."""
    if not mode_file:
        return MarkerState("invalid", "gateway health marker path is not configured")
    mode_path = Path(mode_file)
    strict = (mode_path == DEFAULT_MODE_FILE) if strict is None else strict
    uid = _health_uid() if strict else None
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


def _one(p: Path, name: str, want: str, *, strict: bool, uid: int | None, t: float,
         max_age_s: float) -> MarkerState:
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return MarkerState("degraded", f"gateway health {name} file is missing")
    except OSError as e:
        return MarkerState("invalid", f"gateway health {name} file unreadable ({type(e).__name__})")
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return MarkerState("invalid", f"gateway health {name} file is not a regular file")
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
        with open(p, "rb") as fh:
            raw = fh.read(_MAX_BYTES + 1)
        text = raw.decode("ascii")
    except (OSError, UnicodeDecodeError) as e:
        return MarkerState("invalid", f"gateway health {name} file unreadable ({type(e).__name__})")
    if text == want:
        return MarkerState("ok")
    if name == "mode" and text == "read_only\n":
        return MarkerState("stop", "gateway health mode is 'read_only' (operator stop)")
    if name == "settings" and text == "unverified\n":
        return MarkerState("unverified", "gateway settings no longer verified")
    return MarkerState("invalid", f"gateway health {name} file is malformed")


def marker_problem(mode_file: Path | str | None, **kw: Any) -> str | None:
    """None when every marker is fresh and good, else the reason."""
    st = marker_state(mode_file, **kw)
    return None if st.ok else st.reason


__all__ = ["DEFAULT_MODE_FILE", "MAX_AGE_S", "MarkerState", "marker_problem", "marker_state"]
