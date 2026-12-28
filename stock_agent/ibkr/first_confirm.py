"""The operator's first-entry confirm request (lead ruling, 28 Dec 2026, option B).

The first-live checkpoint (stage2_risk, item 4 d) is discharged only by an audited operator
action. The bot is running when the operator acts, so this works like the item 8 entry
lock: a request file beside the orders DB that the bot reads and evaluates with its own
live broker read.

Files (all 0600, beside ``ibkr_orders.sqlite3``):
- ``<db>.first-entry-confirm``: the REQUEST {v, ref, ny_day, nonce, by, at, expires_at}.
  Only the operator verb ``confirm-first-entry`` writes it (atomic write, fsync,
  readback). Writing it needs no broker connection and no write path.
- ``<db>.first-entry-confirm.result``: the bot's latest RESULT {nonce, ref, ny_day, by,
  outcome, reason, at, evidence}. outcome is one of "discharged" | "refused" | "void" |
  "ignored". It is written only by the bot.
- ``<db>.first-entry-confirm.log``: an append-only audit trail (JSON lines, fsynced).
  The verb writes "request" and "replaced"; the bot writes the results.

Rules (lead conditions 1-6):
1. A request names the exact first-entry ref and the New York day it is valid on, and
   carries a nonce. Another ref or day is refused, and the request is consumed.
2. It expires 30 minutes after it is written or at that day's close, whichever comes
   first. After that it is void: there is no late auto-pass.
3. One evaluation consumes it, on a pass or a refusal. The nonce is claimed durably
   (s2_confirm) BEFORE evaluation, so a crash never evaluates it twice. Each evaluation
   gives one result row, one result file, one log line and one alert. After a refusal
   a new request is needed.
4. The verb's exit 0 means "REQUEST recorded, NOT discharged". ``first-entry-status``
   (read-only) prints the pending request and the latest result.
5. A malformed, oversized, symlinked, foreign-owned, group/world-readable or duplicate
   request is ignored: it is consumed and alerted, never discharged.
6. A hold, latch or freeze at evaluation time is a refusal (stage2_risk.confirm_first_entry).
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import stat
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from stock_agent.ibkr.calendar import ET
from stock_agent.ibkr.entry_fence import session_hours

logger = logging.getLogger(__name__)

SUFFIX = ".first-entry-confirm"
RESULT_SUFFIX = SUFFIX + ".result"
LOG_SUFFIX = SUFFIX + ".log"
TTL = timedelta(minutes=30)
SKEW = timedelta(minutes=2)
MAX_BYTES = 2048
V = 1
FIELDS = frozenset({"v", "ref", "ny_day", "nonce", "by", "at", "expires_at"})
REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
NONCE_RE = re.compile(r"[0-9a-f]{32}")
MESSAGE = "REQUEST recorded, NOT discharged"


class Pending(Exception):
    """An unexpired request is already waiting (the verb refuses; nothing changed)."""


# ------------------------------------------------------------------ paths


def path_for_db(db: Path) -> Path:
    return db.with_name(db.name + SUFFIX)


def request_path(store: Any) -> Path | None:
    hw = getattr(store, "_hw", None) if getattr(store, "persistent", False) else None
    return None if hw is None else Path(str(hw).removesuffix(".hw") + SUFFIX)


def _result_path(req: Path) -> Path:
    return req.with_name(req.name + ".result")


def _log_path(req: Path) -> Path:
    return req.with_name(req.name + ".log")


def _append_log(req: Path, row: dict[str, Any]) -> None:
    fd = os.open(str(_log_path(req)), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(fd, (json.dumps(row, sort_keys=True, default=str) + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path: Path, body: dict[str, Any]) -> None:
    from stock_agent.ibkr.write_interlock import _write as atomic
    atomic(path, json.loads(json.dumps(body, default=str)))


def ny_day_of(at: datetime) -> date:
    return at.astimezone(ET).date()


# ------------------------------------------------------------------ reading a request


def _aware(v: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(v) if isinstance(v, str) else None
    except ValueError:
        return None
    return at if at is not None and at.tzinfo is not None else None


def read_request(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """(record, None) for a well-formed request; (None, why) otherwise; (None, None) = none."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, None
    except Exception as e:  # noqa: BLE001
        return None, f"unreadable ({type(e).__name__})"
    if not stat.S_ISREG(st.st_mode):
        return None, "not a regular file"
    if st.st_uid != os.getuid():
        return None, "foreign owner"
    if st.st_mode & 0o077:
        return None, "group or world access"
    if st.st_size > MAX_BYTES:
        return None, "oversized"
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            raw = os.read(fd, MAX_BYTES + 1)
        finally:
            os.close(fd)
        rec = json.loads(raw)
    except Exception as e:  # noqa: BLE001
        return None, f"malformed ({type(e).__name__})"
    if not isinstance(rec, dict) or set(rec) != FIELDS or rec.get("v") != V:
        return None, "malformed (fields or version)"
    if not (isinstance(rec["ref"], str) and REF_RE.fullmatch(rec["ref"])):
        return None, "malformed (ref)"
    if not (isinstance(rec["nonce"], str) and NONCE_RE.fullmatch(rec["nonce"])):
        return None, "malformed (nonce)"
    if not (isinstance(rec["by"], str) and rec["by"].strip()):
        return None, "malformed (by)"
    try:
        date.fromisoformat(rec["ny_day"])
    except (TypeError, ValueError):
        return None, "malformed (ny_day)"
    at, exp = _aware(rec["at"]), _aware(rec["expires_at"])
    if at is None or exp is None or not at < exp <= at + TTL:
        return None, "malformed (times)"
    return rec, None


def expiry(at: datetime, ny_day: date) -> datetime | None:
    try:
        hours = session_hours(ny_day)
    except Exception:  # noqa: BLE001 - outside the reviewed calendar: no session
        return None
    if hours is None:
        return None
    return min(at + TTL, hours[1]).astimezone(timezone.utc)


# ------------------------------------------------------------------ the operator verb side (no broker)


def request(db: Path, *, ref: str, ny_day: date, by: str, now: datetime | None = None) -> dict[str, Any]:
    """Write a request (atomic, fsync, readback). ValueError = usage (nothing written);
    Pending = an unexpired request is waiting (nothing written); anything else = not
    verified. Exit 0 text: MESSAGE."""
    from stock_agent.ibkr.write_interlock import operator_safe

    now = now or datetime.now(timezone.utc)
    if not isinstance(ref, str) or not REF_RE.fullmatch(ref):
        raise ValueError("--ref must be the first entry's client order id")
    if ny_day != ny_day_of(now):
        raise ValueError(f"--ny-day {ny_day} is not today's New York day ({ny_day_of(now)})")
    exp = expiry(now, ny_day)
    if exp is None or exp <= now:
        raise ValueError(f"{ny_day} has no open session left (a request would be void)")
    safe_by = operator_safe(by, 80)
    path = path_for_db(db)
    prior, why = read_request(path)
    if prior is not None:
        if now < datetime.fromisoformat(prior["expires_at"]):
            raise Pending(f"request {prior['nonce'][:8]} for {prior['ref']} is still pending until "
                          f"{prior['expires_at']}")
        _append_log(path, {"event": "replaced", "by": safe_by, "at": now.isoformat(), "nonce": prior["nonce"],
                           "why": "expired"})
    elif why is not None:
        _append_log(path, {"event": "replaced", "by": safe_by, "at": now.isoformat(), "why": why})
    rec = {"v": V, "ref": ref, "ny_day": ny_day.isoformat(), "nonce": secrets.token_hex(16), "by": safe_by,
           "at": now.isoformat(), "expires_at": exp.isoformat()}
    _append_log(path, dict(rec, event="request"))
    if os.path.lexists(path) and not os.path.isfile(path):
        raise RuntimeError("the request path is not a regular file")
    _write(path, rec)
    back, bwhy = read_request(path)
    if back != rec:
        raise RuntimeError(f"the request readback failed ({bwhy or 'differs'})")
    return {"message": MESSAGE, **rec, "request_path": str(path), "result_path": str(_result_path(path))}


def status(db: Path) -> dict[str, Any]:
    """Read-only: the pending request (if any) and the bot's latest result."""
    path = path_for_db(db)
    pending, why = read_request(path)
    result = None
    rp = _result_path(path)
    try:
        if rp.is_file():
            result = json.loads(rp.read_text(encoding="utf-8")[: MAX_BYTES * 4])
    except Exception as e:  # noqa: BLE001
        result = {"unreadable": type(e).__name__}
    return {"pending": pending, "pending_problem": why, "result": result, "request_path": str(path),
            "result_path": str(rp), "discharged": isinstance(result, dict) and result.get("outcome") == "discharged"}


# ------------------------------------------------------------------ the bot side


def _consume(path: Path, nonce: str | None, raw_problem: bool) -> None:
    """Remove the request just evaluated: only if it is still the same request (a newer
    one written meanwhile stays), or the same malformed file."""
    try:
        cur, why = read_request(path)
        if (cur is not None and cur["nonce"] == nonce) or (cur is None and why is not None and raw_problem):
            os.unlink(path)
    except FileNotFoundError:
        pass


async def process(client: Any) -> dict[str, Any] | None:
    """Evaluate a waiting request once (never raises). None = nothing to do."""
    try:
        path = request_path(client.orders)
        if path is None or not os.path.lexists(path):
            return None
        return await _process(client, path)
    except Exception as e:  # noqa: BLE001 - the request stays; it voids by expiry
        logger.exception("first-entry confirm request not processed: %s", type(e).__name__)
        return None


async def _process(client: Any, path: Path) -> dict[str, Any]:
    from stock_agent.ibkr import stage2_risk

    now = client.now()
    rec, why = read_request(path)
    if rec is None:
        return _finish(client, path, None, "ignored", f"the request file is {why}", now, raw_problem=True)
    if not client.orders.s2_confirm_claim(rec, at=now):
        return _finish(client, path, rec, "ignored", "duplicate request (this nonce was already evaluated)", now,
                       claimed=False)
    at, exp = datetime.fromisoformat(rec["at"]), datetime.fromisoformat(rec["expires_at"])
    day = date.fromisoformat(rec["ny_day"])
    if at > now + SKEW:
        return _finish(client, path, rec, "ignored", "the request is dated in the future", now)
    if now >= exp or ny_day_of(now) != day:
        return _finish(client, path, rec, "void", f"expired at {rec['expires_at']} (unused)", now)
    first = client.orders.s2_first()
    if first is None or first["ref"] != rec["ref"]:
        return _finish(client, path, rec, "refused",
                       f"{rec['ref']} is not the pending first entry ({first['ref'] if first else 'none'})", now)
    if first["settled_at"] is not None:
        return _finish(client, path, rec, "refused", f"{rec['ref']} was already discharged", now)
    try:
        got = await stage2_risk.confirm_first_entry(client, by=rec["by"], deadline=exp, nonce=rec["nonce"],
                                                     ny_day=day)
    except stage2_risk.FirstEntryRefused as e:
        return _finish(client, path, rec, "refused", str(e), now)
    except Exception as e:  # noqa: BLE001 - unknown = refused
        return _finish(client, path, rec, "refused", f"the check failed ({type(e).__name__})", now)
    if got.get("already"):
        return _finish(client, path, rec, "refused", f"{rec['ref']} was already discharged", now)
    return _finish(client, path, rec, "discharged", "the first entry is fully protected", now, evidence=got)


RAW_IDS = ("parent_id", "parent_perm", "stop_id", "stop_perm")   # Security: kept in the DB only


def _finish(client: Any, path: Path, rec: dict[str, Any] | None, outcome: str, reason: str, now: datetime, *,
            evidence: dict[str, Any] | None = None, claimed: bool = True, raw_problem: bool = False
            ) -> dict[str, Any]:
    nonce = rec["nonce"] if rec else None
    result = {"nonce": nonce, "ref": rec["ref"] if rec else None, "ny_day": rec["ny_day"] if rec else None,
              "by": rec["by"] if rec else None, "outcome": outcome, "reason": reason, "at": now.isoformat(),
              "evidence": {k: str(v) for k, v in (evidence or {}).items() if k not in RAW_IDS}}
    steps: list[str] = []
    if rec is not None and claimed:
        try:
            client.orders.s2_confirm_finish(nonce, outcome, reason, at=now)
        except Exception as e:  # noqa: BLE001
            steps.append(f"result row ({type(e).__name__})")
    for name, fn in (("result file", lambda: _write(_result_path(path), result)),
                     ("consume", lambda: _consume(path, nonce, raw_problem)),
                     ("log", lambda: _append_log(path, dict(result, event="result")))):
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - reported in the alert
            steps.append(f"{name} ({type(e).__name__})")
    say = getattr(getattr(client, "session", None), "_say", None)
    text = f"first-entry confirm {outcome}: {reason}" + (f" [not saved: {', '.join(steps)}]" if steps else "")
    if say is not None:
        try:
            say("warning" if outcome == "discharged" else "critical", "IBKR first-entry confirm", text,
                f"first-confirm:{(nonce or 'bad')[:8]}:{outcome}")
        except Exception as e:  # noqa: BLE001
            logger.warning("first-entry confirm alert failed: %s", type(e).__name__)
    logger.warning("IBKR %s", text)
    return result


__all__ = ["MESSAGE", "Pending", "SUFFIX", "TTL", "path_for_db", "process", "read_request", "request",
           "request_path", "status"]
