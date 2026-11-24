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
import re
import stat
import time
from collections.abc import Callable
from pathlib import Path

DEFAULT_MODE_FILE = Path("/run/ibkr-gateway-health/mode")
HEALTH_USER = "ibkr-health"
MAX_AGE_S = 180.0
_FUTURE_SLACK_S = 5.0
_EXPECT = {"status": "ready\n", "mode": "write_enabled\n", "settings": "verified_by_operator\n"}
_MAX_BYTES = 64
_TOKEN = re.compile(r"[a-z_]{1,32}")


def _health_uid() -> int | None:
    try:
        import pwd

        return pwd.getpwnam(HEALTH_USER).pw_uid
    except (ImportError, KeyError):
        return None


def marker_problem(mode_file: Path | str | None, *, strict: bool | None = None,
                   now: Callable[[], float] = time.time, max_age_s: float = MAX_AGE_S) -> str | None:
    """None when writes may proceed, else a plain reason. Never raises."""
    if not mode_file:
        return "gateway health marker path is not configured"
    mode_path = Path(mode_file)
    strict = (mode_path == DEFAULT_MODE_FILE) if strict is None else strict
    uid = _health_uid() if strict else None
    if strict and uid is None:
        return f"gateway health user {HEALTH_USER!r} does not exist"
    t = now()
    for name, want in _EXPECT.items():
        p = mode_path if name == "mode" else mode_path.with_name(name)
        try:
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                return f"gateway health {name} file is not a regular file"
            if strict and (st.st_uid != uid or stat.S_IMODE(st.st_mode) != 0o644):
                return f"gateway health {name} file has the wrong owner or permissions"
            if stat.S_IMODE(st.st_mode) & 0o022:
                return f"gateway health {name} file is group/world writable"
            age = t - st.st_mtime
            if age < -_FUTURE_SLACK_S:
                return f"gateway health {name} file is dated in the future"
            if age > max_age_s:
                return f"gateway health {name} file is stale ({age:.0f}s old)"
            with open(p, "rb") as fh:
                raw = fh.read(_MAX_BYTES + 1)
        except OSError as e:
            return f"gateway health {name} file unreadable ({type(e).__name__})"
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError:
            return f"gateway health {name} file is malformed"
        if text != want:
            token = text[:-1] if text.endswith("\n") else text
            shown = repr(token) if _TOKEN.fullmatch(token) else "malformed"
            return f"gateway health {name} is {shown}, need exactly {want.strip()!r}"
    return None


__all__ = ["DEFAULT_MODE_FILE", "MAX_AGE_S", "marker_problem"]
