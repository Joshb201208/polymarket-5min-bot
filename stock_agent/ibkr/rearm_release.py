"""The attended release of "rearm_admission" (Risk on b3ed837 (5)).

After clear-all-writes-hold and the start's re-proof, the bot is RUNNING with new entries
blocked under the key "rearm_admission" (RUNNING is not admission). This is the one way
to lift that key, and only that key. It works like confirm-first-entry: an offline
operator verb writes a REQUEST beside the orders DB; the running bot evaluates it with
its own fresh broker reads.

Files (0600, beside ``ibkr_orders.sqlite3``):
- ``<db>.rearm-release``: the REQUEST {v, nonce, by, owner_authorization, ny_day, at,
  expires_at, epoch_id, interlock_nonce, owner, rearm_origin, session, scope}. Risk on
  c30a336 (R2 a): ``session`` is the exact authorized attended window {ny_day, from,
  until} and ``scope`` the exact authorized scope {release: "rearm_admission", first_ref,
  rearm_origin}, recorded with the authorization text and checked by the bot. Written only by the verb
  ``release-rearm-admission``, which reads the interlock record (read only) and binds the
  request to its epoch, the RUNNING record's nonce, the running process (owner: boot id
  and process start time) and the re-arm token that process re-proved.
- ``<db>.rearm-release.result``: the bot's latest RESULT {nonce, outcome, reason, at}; a
  "released" result also carries ``until``, the approved deadline of the run's one
  non-renewable window (kept as a record; since 706a020 (R12) no grant consumes it).
  outcome is "released" | "refused" | "void" | "ignored".
- ``<db>.rearm-release.log``: append-only audit (JSON lines, fsynced).

Rules:
1. Single use: the nonce is claimed durably (orders DB adapter_state) BEFORE any check, so
   a crash never evaluates it twice. One evaluation consumes it, pass or refusal.
2. Expiring: 30 minutes or the New York day's close, whichever is first. No late pass.
3. Bound: another epoch, another RUNNING record (a restart, a hold, any CAS), another
   process or another re-arm token is refused.
4. Owner authorization: a non-empty explicit text, kept in the audit, with the exact
   authorized session (now inside it, at evaluation and at commit) and scope (only
   rearm_admission, of this re-arm, for this original first entry).
5. Proof (client.release_rearm_admission): the first-entry checkpoint already discharged;
   a fresh whole-account inventory equal to the re-armed digest (unmodified) with every
   position a pinned PROTECTED bracket; a fresh proven account view issuing an entry
   permit (Multi / stream proof); a fresh Stage 2 snapshot with no gap, no loss latch and
   (live) the PDT gate admitting; nothing moved during the reads. Then only
   "rearm_admission" is removed. No manual bypass exists.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SUFFIX = ".rearm-release"
TTL = timedelta(minutes=30)
SKEW = timedelta(minutes=2)
MAX_BYTES = 4096
V = 2
FIELDS = frozenset({"v", "nonce", "by", "owner_authorization", "ny_day", "at", "expires_at", "epoch_id",
                    "interlock_nonce", "owner", "rearm_origin", "session", "scope"})
SCOPE = "rearm_admission"
SESSION_MAX = timedelta(hours=8)                    # one staffed, time-bounded window
NONCE_RE = re.compile(r"[0-9a-f]{32}")
MESSAGE = "REQUEST recorded, NOT released"
CLAIM_PREFIX = "rearm_release:"


class Pending(Exception):
    """An unexpired request is already waiting (nothing changed)."""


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
    if not (isinstance(rec["nonce"], str) and NONCE_RE.fullmatch(rec["nonce"])):
        return None, "malformed (nonce)"
    for k in ("by", "owner_authorization", "epoch_id", "interlock_nonce", "rearm_origin"):
        if not (isinstance(rec[k], str) and rec[k].strip()):
            return None, f"malformed ({k})"
    if not isinstance(rec["owner"], dict) or not rec["owner"]:
        return None, "malformed (owner)"
    try:
        date.fromisoformat(rec["ny_day"])
    except (TypeError, ValueError):
        return None, "malformed (ny_day)"
    at, exp = _aware(rec["at"]), _aware(rec["expires_at"])
    if at is None or exp is None or not at < exp <= at + TTL:
        return None, "malformed (times)"
    if (why := _session_scope_problem(rec, at, exp)) is not None:
        return None, f"malformed ({why})"
    return rec, None


def _session_scope_problem(rec: dict[str, Any], at: datetime, exp: datetime) -> str | None:
    ses, sc = rec.get("session"), rec.get("scope")
    if not isinstance(ses, dict) or set(ses) != {"ny_day", "from", "until"} or ses["ny_day"] != rec["ny_day"]:
        return "session"
    frm, until = _aware(ses["from"]), _aware(ses["until"])
    if frm is None or until is None or frm != at or not exp <= until <= frm + SESSION_MAX:
        return "session window"
    if (not isinstance(sc, dict) or set(sc) != {"release", "first_ref", "rearm_origin"} or sc["release"] != SCOPE
            or sc["rearm_origin"] != rec["rearm_origin"]
            or not (isinstance(sc["first_ref"], str) and sc["first_ref"].strip())):
        return "scope"
    return None


def session_scope_gap(req: dict[str, Any], now: datetime, *, rearm_origin: Any, first_ref: Any) -> str | None:
    """Risk on c30a336 (R2 a): the bot's check of the recorded authorization: ``now`` inside
    the authorized session, the scope exactly rearm_admission of this re-arm token and
    this original first entry. None = it matches."""
    ses, sc = req.get("session") or {}, req.get("scope") or {}
    frm, until = _aware(ses.get("from")), _aware(ses.get("until"))
    if frm is None or until is None or not frm <= now < until:
        return "outside the authorized session"
    if sc.get("release") != SCOPE or sc.get("rearm_origin") != rearm_origin or rearm_origin is None:
        return "the authorized scope is not rearm_admission of this re-arm"
    if sc.get("first_ref") != first_ref or first_ref is None:
        return "the authorization names another first entry"
    return None


# ------------------------------------------------------------------ the operator verb side (no broker)


def approved_until(req: dict[str, Any]) -> datetime | None:
    """Risk on 59d1076 (R9): the approved deadline of a release: the earlier of its expiry and
    the authorized session's end. A record of the one window; nothing opens the wire on it (R12)."""
    try:
        exp = _aware(req.get("expires_at"))
        until = _aware((req.get("session") or {}).get("until"))
    except Exception:  # noqa: BLE001 - malformed = no deadline
        return None
    return min(exp, until) if exp is not None and until is not None else None


def request(db: Path, *, ny_day: date, by: str, owner_authorization: str, session_until: datetime,
            first_ref: str, scope: str = SCOPE, now: datetime | None = None) -> dict[str, Any]:
    """Write a request bound to the interlock record as it is now (read only). ValueError =
    usage or not releasable (nothing written); Pending = one waits; else not verified."""
    from stock_agent.ibkr import write_interlock as wil
    from stock_agent.ibkr.first_confirm import expiry, ny_day_of

    now = now or datetime.now(timezone.utc)
    auth = wil.operator_safe(owner_authorization, 200).strip() if str(owner_authorization or "").strip() else ""
    if not auth:
        raise ValueError("--owner-authorization needs the owner's explicit authorization text")
    if ny_day != ny_day_of(now):
        raise ValueError(f"--ny-day {ny_day} is not today's New York day ({ny_day_of(now)})")
    exp = expiry(now, ny_day)
    if exp is None or exp <= now:
        raise ValueError(f"{ny_day} has no open session left (a request would be void)")
    if scope != SCOPE:
        raise ValueError(f"--scope must be exactly {SCOPE} (the only releasable scope)")
    ref = str(first_ref or "").strip()
    if not ref or ref != first_ref:
        raise ValueError("--first-ref needs the original first entry's exact client order id")
    if session_until.tzinfo is None or not now < session_until <= now + SESSION_MAX:
        raise ValueError("--session-until must be later today, within 8 hours (the staffed window)")
    exp = min(exp, session_until)
    rec, why = wil.read_record(Path(str(db) + ".write-interlock"))
    if not (isinstance(rec, dict) and rec.get("state") == wil.RUNNING and rec.get("rearm_origin")
            and rec.get("epoch_id") and isinstance(rec.get("owner"), dict)):
        raise ValueError("the write interlock is not a RUNNING record re-proved from a re-arm "
                         f"({why or (rec.get('state') if isinstance(rec, dict) else 'unreadable')})")
    path = path_for_db(db)
    prior, pwhy = read_request(path)
    safe_by = wil.operator_safe(by, 80)
    if prior is not None:
        if now < datetime.fromisoformat(prior["expires_at"]):
            raise Pending(f"request {prior['nonce'][:8]} is still pending until {prior['expires_at']}")
        _append_log(path, {"event": "replaced", "by": safe_by, "at": now.isoformat(), "nonce": prior["nonce"],
                           "why": "expired"})
    elif pwhy is not None:
        _append_log(path, {"event": "replaced", "by": safe_by, "at": now.isoformat(), "why": pwhy})
    body = {"v": V, "nonce": secrets.token_hex(16), "by": safe_by, "owner_authorization": auth,
            "ny_day": ny_day.isoformat(), "at": now.isoformat(), "expires_at": exp.isoformat(),
            "epoch_id": str(rec["epoch_id"]), "interlock_nonce": str(rec["nonce"]), "owner": rec["owner"],
            "rearm_origin": str(rec["rearm_origin"]),
            "session": {"ny_day": ny_day.isoformat(), "from": now.isoformat(), "until": session_until.isoformat()},
            "scope": {"release": SCOPE, "first_ref": ref, "rearm_origin": str(rec["rearm_origin"])}}
    _append_log(path, dict(body, event="request"))
    if os.path.lexists(path) and not os.path.isfile(path):
        raise RuntimeError("the request path is not a regular file")
    _write(path, body)
    back, bwhy = read_request(path)
    if back != body:
        raise RuntimeError(f"the request readback failed ({bwhy or 'differs'})")
    return {"message": MESSAGE, "nonce": body["nonce"], "expires_at": body["expires_at"],
            "request_path": str(path), "result_path": str(_result_path(path))}


def status(db: Path) -> dict[str, Any]:
    """Read-only: the pending request (without the binding detail) and the latest result."""
    path = path_for_db(db)
    pending, why = read_request(path)
    result = None
    rp = _result_path(path)
    try:
        if rp.is_file():
            result = json.loads(rp.read_text(encoding="utf-8")[: MAX_BYTES * 4])
    except Exception as e:  # noqa: BLE001
        result = {"unreadable": type(e).__name__}
    show = None if pending is None else {k: pending[k] for k in ("nonce", "by", "ny_day", "at", "expires_at",
                                                                 "session")}
    return {"pending": show, "pending_problem": why, "result": result,
            "released": isinstance(result, dict) and result.get("outcome") == "released"}


# ------------------------------------------------------------------ the bot side


def _consume(path: Path, nonce: str | None, raw_problem: bool) -> None:
    try:
        cur, why = read_request(path)
        if (cur is not None and cur["nonce"] == nonce) or (cur is None and why is not None and raw_problem):
            os.unlink(path)
    except FileNotFoundError:
        pass


async def process(client: Any) -> dict[str, Any] | None:
    """Evaluate a waiting request once (never raises). None = nothing to do."""
    import logging
    try:
        path = request_path(client.orders)
        if path is None or not os.path.lexists(path) or getattr(client, "_rearm_release_busy", False):
            return None                          # (the release's own account read re-enters here)
        client._rearm_release_busy = True
        try:
            return await _process(client, path)
        finally:
            client._rearm_release_busy = False
    except Exception as e:  # noqa: BLE001 - the request voids by expiry; the block stays
        logging.getLogger(__name__).exception("re-arm release request not processed: %s", type(e).__name__)
        return None


def claim(store: Any, nonce: str, at: datetime) -> bool:
    """The durable single-use claim, before any check (False = already claimed)."""
    key = CLAIM_PREFIX + nonce
    if store.get_state(key) is not None:
        return False
    store.put_state(key, "claimed", at=at)
    return store.get_state(key) == "claimed"


async def _process(client: Any, path: Path) -> dict[str, Any]:
    from stock_agent.ibkr.first_confirm import ny_day_of

    now = client.now()
    rec, why = read_request(path)
    if rec is None:
        return _finish(client, path, None, "ignored", f"the request file is {why}", now, raw_problem=True)
    if not claim(client.orders, rec["nonce"], now):
        return _finish(client, path, rec, "ignored", "duplicate request (this nonce was already evaluated)", now)
    at, exp = datetime.fromisoformat(rec["at"]), datetime.fromisoformat(rec["expires_at"])
    if at > now + SKEW:
        return _finish(client, path, rec, "ignored", "the request is dated in the future", now)
    if now >= exp or ny_day_of(now) != date.fromisoformat(rec["ny_day"]):
        return _finish(client, path, rec, "void", f"expired at {rec['expires_at']} (unused)", now)
    try:
        await client.release_rearm_admission(rec, deadline=exp)
    except Exception as e:  # noqa: BLE001 - every refusal keeps the block
        from stock_agent.broker import BrokerError
        reason = str(e) if isinstance(e, BrokerError) else f"the check failed ({type(e).__name__})"
        return _finish(client, path, rec, "refused", reason, now)
    return _finish(client, path, rec, "released", "rearm_admission released (other blocks untouched)", now,
                   until=approved_until(rec))


def _finish(client: Any, path: Path, rec: dict[str, Any] | None, outcome: str, reason: str, now: datetime, *,
            raw_problem: bool = False, until: datetime | None = None) -> dict[str, Any]:
    import logging

    from stock_agent.ibkr.write_interlock import operator_safe

    nonce = rec["nonce"] if rec else None
    result = {"nonce": nonce, "by": rec["by"] if rec else None, "outcome": outcome,
              "reason": operator_safe(reason, 300), "at": now.isoformat()}
    if outcome == "released":            # R9: the approved deadline (a record; R12: opens nothing)
        result["until"] = until.isoformat() if until is not None else None
    steps: list[str] = []
    for name, fn in (("result file", lambda: _write(_result_path(path), result)),
                     ("consume", lambda: _consume(path, nonce, raw_problem)),
                     ("log", lambda: _append_log(path, dict(result, event="result",
                                                            owner_authorization=(rec or {}).get(
                                                                "owner_authorization"))))):
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - reported in the alert
            steps.append(f"{name} ({type(e).__name__})")
    say = getattr(getattr(client, "session", None), "_say", None)
    text = f"re-arm release {outcome}: {result['reason']}" + (f" [not saved: {', '.join(steps)}]" if steps else "")
    if say is not None:
        try:
            say("warning" if outcome == "released" else "critical", "IBKR re-arm release", text,
                f"rearm-release:{(nonce or 'bad')[:8]}:{outcome}")
        except Exception as e:  # noqa: BLE001
            logging.getLogger(__name__).warning("re-arm release alert failed: %s", type(e).__name__)
    logging.getLogger(__name__).warning("IBKR %s", text)
    return result


__all__ = ["MESSAGE", "Pending", "SUFFIX", "TTL", "approved_until", "claim", "path_for_db", "process", "read_request", "request",
           "request_path", "status"]
