"""Risk on B8 / lead ruling (B9) / lead model M1-M10 (B10): the dedicated delivery path for the
probe-stop / probe-hold / all-writes-hold incident page family (``probe_policy.is_incident_page_key``).

The ordinary alert outbox, its cap, scheduling and dispositions are untouched: family pages
never enter it (and never fall back to it). Two layers (M1):

- SINK STATE per configured route (``discord:<channel id>``, ``telegram``; plus the
  ``discord:*`` floor when Discord says a limit is global): its own attempts / backoff, its own
  next-eligible time, its own rate-limit-until (from a valid explicit Retry-After), at most ONE
  send in flight (a send that outlived its slice quarantines the route until the child really
  ends) and its own failures. A sink's wait or failure never moves another sink's schedule.
- ITEMS: FIFO, per-sink done flags only (a sink is done only on a RAW exactly-True result);
  an item is removed only when every configured sink is done. No per-item schedule: an item
  is woken by the earliest eligible sink it still needs, re-evaluated at least every 5 s.

Hard bounds (M3): a send not finished at its slice deadline is recorded non-True at once; a
later result is DISCARDED (never an ack); the cancelled child is never awaited. Every stage
per sink (render, construct, send, record) is fenced: a failure is a non-True outcome with
that sink's backoff and never skips the other sink or a later page; a render failure sends the
fixed page-safe fallback text instead (never drops the page). ``stop`` is bounded and persists.

Coalescing (M4 / M4a-c): a typed page (engine incident evidence) coalesces only on its exact
identity including the route, in process, never with a reloaded item. The closed REMINDER
inventory of fixed-text, tick-repeated scheduler pages (``REMINDER_KEYS``) follows the episode
model: repeated raises attach to the episode's ONE item; a sink already done is reminded no
sooner than ``critical_remind_sec`` (suppressed raises counted, journalled and stated in the
next delivered page); the episode BREAKS on an explicit reset (``reset_episode``), a re-raise
gap > 90 s, a digest or route change or a restart, and a break is a NEW item with no sink done.
Every other page is a new item. Reload never coalesces and never mints ack memory.

Persisted at ``<data dir>/alert_incidents.json`` (M5/M6): atomic replace, 0600, strict parse,
admission by ENCODED bytes, the written bytes re-validated by the reader before the replace
(a previously valid store is never replaced by one the reader would reject). Deadlines carry
the boot id, the monotonic and wall time they were set and the original wait: same boot and
consistent clocks resume by monotonic time, anything else restarts the full original wait
(never early); a clock step never rejects the store.

B11 (lead R-G2 / R-G3 / R-G4 / R-G5): ONE owner. Only a process holding the existing exclusive
agent.lock in a connecting context (the bot scheduler; the operator's connecting verbs) calls
``claim_owner``; any other instance never opens the store and refuses family pages
(``REFUSED`` with the NOT_OWNER cause). No union merge, no adoption, no store flock. ``stop``
ends in a one-way SEAL: STOPPING fences every send and save entry point (the cancelled task's
finally included) before the bounded wait; the one owned final save records any destination
whose send is still unresolved; after it nothing writes the store or starts a family send, and a
later page is refused with the STOPPED cause (logged, counted, reported; never deferred). Before
every transport admission the destination's in-flight marker (a provisional
``UNRESOLVED_HOLD_S`` rate entry, merged with any real floor) is saved; a failed marker save still
sends from memory under the WRITE cause and is reported as "unresolved destination not recorded
durably". These recovery windows are UNVERIFIED: an unsaved marker plus a repeated restart can
repeat an early re-send, and even a saved marker cannot recover a longer or global Retry-After
whose outcome was not durable before a crash.
"""

from __future__ import annotations

import asyncio
import dataclasses
import enum
import hashlib
import inspect
import json
import logging
import math
import os
import re
import stat
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

if TYPE_CHECKING:  # pragma: no cover
    from stock_agent.alerts import AlertEvent, AlertService

logger = logging.getLogger(__name__)

STORE_NAME = "alert_incidents.json"
STORE_VERSION = 3                       # B11 Risk 1: items carry their required destination set
MAX_FILE_BYTES = 524_288                # lead N1 / security re-ruling: 512 KiB; admission by encoded bytes
SINK_RESERVE_BYTES = 8_192              # room kept for the sink section when admitting an item
MAX_ITEMS = 32
INCIDENT_CAP = MAX_ITEMS
MAX_SINKS = 16
MAX_ATTEMPTS = 1_000_000
MAX_TITLE = 200
MAX_TITLE_BYTES = 1_536                 # lead N1: JSON-encoded bytes of the title
MAX_PERSISTED_TEXT = 1200               # lead on B9 (3b): one limit for the body and the reload
MAX_BODY_BYTES = 8_192                  # lead N1: JSON-encoded bytes of the body (whole-token trim)
MAX_KEY = 128
MAX_CHANNEL_KEY = 32                    # security S2 (B11): == the persisted route grammar
# lead R-G5 (B11): the provisional recovery hold of a destination whose send outcome is not yet
# durable (Risk owns the number; nothing else depends on its value). Never a cap on a real floor.
UNRESOLVED_HOLD_S = 300.0
DETAILS_SUFFIX = "Some details omitted; see server log."
LOAD_RESANITISE_LIMIT = MAX_PERSISTED_TEXT
BACKOFF_BASE_S = 15.0
BACKOFF_MAX_S = 900.0
# risk on B10 (5) / M6: the doubling stops at the cap BEFORE any arithmetic (15 * 2**6 >= 900)
BACKOFF_EXP_MAX = math.ceil(math.log2(BACKOFF_MAX_S / BACKOFF_BASE_S))
AUTH_FLOOR_S = 600.0                    # a 401/403 on a family sink: that sink only (M9)
MAX_REEVAL_S = 900.0
RETRY_AFTER_CEILING_S = 86_400.0
CLOCK_TOLERANCE_S = 2.0                 # M5: wall vs monotonic elapsed agreement on reload
# per-sink deadline slices under the scheduler's alert flush budget (8 s)
DISCORD_SLICE_S = 3.0
TELEGRAM_SLICE_S = 3.0
CLEANUP_RESERVE_S = 1.0
PASS_BUDGET_S = DISCORD_SLICE_S + TELEGRAM_SLICE_S + CLEANUP_RESERVE_S
STOP_BOUND_S = CLEANUP_RESERVE_S        # M3: stop() never waits longer for the drain task
IDLE_WAKE_S = 5.0
# lead N5b (2): an off-loop admission is durable within this bound of its enqueue (one loop
# wake + the 0.5 s loop flock bound + the fsyncs); past it the WRITE cause is raised
WAKE_DURABLE_BOUND_S = 2.0
SLICES = {"discord": DISCORD_SLICE_S, "telegram": TELEGRAM_SLICE_S}
# B11 Risk 4: the bounded hand-over of deferred work to the loop / owner thread
DEFER_JOURNAL_MAX = 64                  # journal entries (and suppressed keys) held per hand-over
DEFER_ROUNDS = 4                        # one _run_deferred pass re-runs work queued meanwhile, bounded
SINKS = ("discord", "telegram")
DISCORD_GLOBAL = "discord-global"       # lead P1 (never "discord:*": a channel key could be "*")
TELEGRAM_ROUTE = "telegram"
# lead M4b/M4c/M4d: the CLOSED reminder inventory (fixed text, re-raised every tick).
# Reminder policy only, never evidence equivalence; every other key is typed or a new item.
REMINDER_KEYS = frozenset({"ibkr-post-probe-held", "ibkr-probe-monitor-down", "ibkr-probe-monitor",
                           "ibkr-probe-recheck", "probe-stop:state"})
REMINDER_UNTYPED_PREFIX = "probe-stop:"  # M4d: probe-stop:<ref> ONLY while its identity is None
EPISODE_GAP_S = 90.0                    # 3 producer ticks: a longer gap breaks the episode
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"

DEGRADED_NOTICE_KEY = "incident-delivery-degraded"
DEGRADED_NOTICE_TITLE = "Incident page delivery degraded"
DEGRADED_NO_SINK = "no incident sink configured"
DEGRADED_NOT_RUNNING = "incident delivery not running"
DEGRADED_FULL = "incident queue full"
DEGRADED_STORE = "incident store unreadable"
DEGRADED_WRITE = "incident store not writable"
DEGRADED_RATE = "incident sink rate limited"
DEGRADED_UNSUPPORTED = "incident page details omitted"
DEGRADED_RESET = "incident episode reset failed"
DEGRADED_REFUSED = "incident page refused by the store rules"
DEGRADED_NOT_OWNER = "incident page refused: not the delivery owner"
DEGRADED_STOPPED = "incident page refused: delivery stopped"
DEGRADED_FULL_TEXT = ("The incident page queue is full; the newest incident page was not queued. "
                      "Incident delivery is degraded.")
DEGRADED_STORE_TEXT = ("The incident page store could not be read; its pending incident pages were dropped. "
                       "Incident delivery is degraded.")
DEGRADED_WRITE_TEXT = ("The incident page store could not be written safely; pending incident pages are kept "
                       "in memory only. Incident delivery is degraded.")
DEGRADED_RATE_TEXT = ("An incident page channel asked for a wait longer than 15 minutes; the page stays queued "
                      "for it. Incident delivery is degraded.")
DEGRADED_UNSUPPORTED_TEXT = ("An incident page carried details the incident path cannot keep; it was sent "
                             "without them. Incident delivery is degraded.")
# B11 Risk 4: a page the store rules (schema / encoded bytes) refuse is NOT a full queue: its
# own cause, sticky for the process lifetime (never cleared by the item count)
DEGRADED_REFUSED_TEXT = ("An incident page was refused by the incident store rules and was not queued; see the "
                         "server log. Incident delivery is degraded.")
DEGRADED_RESET_TEXT = ("An incident page episode could not be reset; its next page is sent in full. "
                       "Incident delivery is degraded.")
# the fixed, enumerated set of degraded causes; a cause with a text has ONE notice per episode
NOTICE_TEXT = {DEGRADED_FULL: DEGRADED_FULL_TEXT,
               DEGRADED_STORE: DEGRADED_STORE_TEXT, DEGRADED_WRITE: DEGRADED_WRITE_TEXT,
               DEGRADED_RATE: DEGRADED_RATE_TEXT, DEGRADED_UNSUPPORTED: DEGRADED_UNSUPPORTED_TEXT,
               DEGRADED_RESET: DEGRADED_RESET_TEXT, DEGRADED_REFUSED: DEGRADED_REFUSED_TEXT}
# lead N7 / P3: the display priority (closed set; STORE is sticky for the process lifetime)
CAUSE_ORDER = (DEGRADED_NOT_OWNER, DEGRADED_STOPPED, DEGRADED_STORE, DEGRADED_WRITE, DEGRADED_NOT_RUNNING,
               DEGRADED_NO_SINK, DEGRADED_FULL, DEGRADED_REFUSED, DEGRADED_UNSUPPORTED, DEGRADED_RESET,
               DEGRADED_RATE)
STICKY_CAUSES = frozenset({DEGRADED_STORE, DEGRADED_REFUSED, DEGRADED_NOT_OWNER, DEGRADED_STOPPED})
# lead R-G4 (4): the local-only held receipts; refused under STOPPED they still emit the pinned
# local fallback sentence in scrubbed critical output
LOCAL_ONLY_KEYS = frozenset({"ibkr:all-writes-held", "ibkr:post-probe-held"})
DEGRADED_CAUSES = frozenset(CAUSE_ORDER)
# M3: the fixed page-safe text sent when a page cannot be rendered for a sink
FALLBACK_TITLE = "IBKR incident page"
FALLBACK_TEXT = ("An IBKR incident page could not be formatted for this channel; see the server log. "
                 "Status or coverage unverified.")

_DOC_KEYS = frozenset({"version", "items", "sinks", "notices"})   # B11 Risk 5: owed notices
_ITEM_KEYS = frozenset({"id", "key", "severity", "title", "body", "channel_key", "telegram_mirror", "discord_done",
                        "telegram_done", "created_at", "page_digest", "identity", "required"})
_SINK_ENTRY_KEYS = frozenset({"boot_id", "mono_deadline_ns", "wait_s", "not_before_at"})   # lead N3 (exact)
_ID_RE = re.compile(r"alrt-[0-9a-f]{16}")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_ROUTE_RE = re.compile(r"telegram|discord-global|discord:[A-Za-z0-9_-]{1,32}")    # lead P1 / P1a
_DROUTE_RE = re.compile(r"discord:[A-Za-z0-9_-]{1,32}")
_CHKEY_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")              # security S2: == the route grammar
_BOOT_RE = re.compile(r"[0-9a-f-]{8,64}")
_MIN_TS = datetime(2020, 1, 1, tzinfo=timezone.utc)


class Admission(enum.IntEnum):
    """What ``enqueue`` did (lead q3 / N5 / P4). Truthy only when the page is queued; whether it
    is on disk is the explicit ``durable`` attribute. SUPPRESSED is NOT a delivery failure (the
    raise attached to a queued or delivered page): callers must never escalate or re-raise on it."""
    REFUSED = 0                 # not queued: visible refusal (degraded cause + log)
    STORED = 2                  # queued and durably persisted (the atomic save completed)
    QUEUED_NOT_DURABLE = 3      # queued in memory only (the save is retried from the loop; degraded)
    SUPPRESSED = 4              # coalesced / reminder-suppressed (journalled, counted)

    def __bool__(self) -> bool:
        return self in (Admission.STORED, Admission.QUEUED_NOT_DURABLE)

    @property
    def queued(self) -> bool:
        return bool(self)

    @property
    def durable(self) -> bool:
        return self is Admission.STORED


class _Unsafe(ValueError):
    """The incident store (or its directory) failed a Security check."""


def _no_dup_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise _Unsafe("duplicate key")
        out[k] = v
    return out


def _no_nan(_c: str) -> Any:
    raise _Unsafe("NaN / Infinity")


def _printable_ascii(s: str) -> bool:
    return s.isascii() and s.isprintable()


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat()


def _parse_utc(v: Any) -> datetime:
    """Any UTC ISO time (M5: no wall-clock plausibility window: a clock step never rejects)."""
    if type(v) is not str or len(v) > 40:
        raise _Unsafe("timestamp type")
    t = datetime.fromisoformat(v)
    if t.tzinfo is None or t.utcoffset() != timedelta(0):
        raise _Unsafe("timestamp")
    return t


def _finite(v: Any) -> bool:
    return type(v) in (int, float) and math.isfinite(float(v))


def _ensure_safe_dir(d: Path, *, create: bool = True) -> None:
    """Security B9 Part 3 (1): a real directory (never a symlink), created 0700, owned by root
    or this user and not group / world writable."""
    try:
        st = os.lstat(d)
    except FileNotFoundError:
        if not create:
            raise
        os.makedirs(d, mode=0o700, exist_ok=True)
        st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode):
        raise _Unsafe("data dir not a real directory")
    if hasattr(os, "geteuid") and (st.st_uid not in (0, os.geteuid()) or st.st_mode & 0o022):
        raise _Unsafe("data dir owner / mode")


def read_boot_id() -> str | None:
    """M5 / lead q2: this boot's id, read once; unreadable = None (= the full original wait)."""
    try:
        with open(BOOT_ID_PATH, encoding="ascii") as fh:
            v = fh.read(80).strip()
    except Exception:  # noqa: BLE001 - unknown boot
        return None
    return v if v and len(v) <= 64 and _printable_ascii(v) else None


def valid_retry_after(v: Any) -> float | None:
    """Risk on B9 (b): an explicit Retry-After counts only when finite, > 0 and <= 24 h;
    anything else (negative, NaN, non-numeric, a bool, huge) is invalid: normal backoff."""
    if type(v) not in (int, float):
        return None
    f = float(v)
    return f if math.isfinite(f) and 0.0 < f <= RETRY_AFTER_CEILING_S else None


def dropped_extras(category: Any, fields: Any, embeds: Any) -> dict[str, int]:
    """Lead N4/N4a: the DISPLAY-ONLY extras a family page carries that the incident path cannot
    keep (attribute name -> count). Default-equivalent extras (no fields, no embeds, the default
    category) are not listed. Routing controls are never in this set (see ``mirror_of``)."""
    from stock_agent.alerts import AlertCategory
    out: dict[str, int] = {}
    if fields is not None and not (isinstance(fields, (list, tuple)) and len(fields) == 0):
        try:
            out["fields"] = len(fields)
        except Exception:  # noqa: BLE001
            out["fields"] = 1
    if embeds is not None:
        try:
            out["embeds"] = len(embeds)
        except Exception:  # noqa: BLE001
            out["embeds"] = 1
    if category != AlertCategory.GENERAL:
        out["category"] = 1
    return out


def mirror_of(mirror_telegram: Any) -> bool | None:
    """Lead N4a: an explicit mirror flag is a ROUTING control, honoured exactly (True / False);
    None = the B9 severity default. Anything else is not a valid flag: None + error log."""
    if mirror_telegram is None or mirror_telegram is True or mirror_telegram is False:
        return mirror_telegram
    logger.error("Incident page: mirror_telegram is not a bool; the severity default applies")
    return None


def scrub_surrogates(s: str) -> str:
    """Lead N1: lone UTF-16 surrogates never reach the store (UTF-8 always encodes)."""
    return "".join("\ufffd" if 0xD800 <= ord(c) <= 0xDFFF else c for c in s) if any(
        0xD800 <= ord(c) <= 0xDFFF for c in s) else s


def json_bytes(s: str) -> int:
    return len(json.dumps(s).encode("utf-8"))


def trim_to_bytes(s: str, limit: int) -> str:
    """Whole-token trim until the JSON-encoded form fits ``limit`` bytes."""
    if json_bytes(s) <= limit:
        return s
    toks = s.split(" ")
    while len(toks) > 1 and json_bytes(" ".join(toks) + " ...") > limit:
        toks.pop()
    out = " ".join(toks) + " ..."
    while json_bytes(out) > limit and out:                 # one giant token: hard cut
        out = out[: max(0, len(out) - max(1, len(out) // 8))]
    return out


def fit_text(s: str, max_chars: int, max_bytes: int) -> str:
    """Security S1 (B11): BOTH caps in one step. The byte trim's " ..." tail can push a text
    of wide / astral characters past its character cap (a valid page then refused as FULL);
    this alternates the two trims until both hold (each step strictly shortens the text)."""
    s = trim_to_bytes(s, max_bytes)
    while s and (len(s) > max_chars or json_bytes(s) > max_bytes):
        if len(s) > max_chars:
            cut = s[: max(0, max_chars - 4)].rstrip()
            s = f"{cut} ..." if cut else ""
        if json_bytes(s) > max_bytes:
            s = trim_to_bytes(s, max_bytes)
    return s


def valid_key(key: Any) -> bool:
    return type(key) is str and 1 <= len(key) <= MAX_KEY and _printable_ascii(key)


def valid_channel_key(ch: Any) -> bool:
    """Security S2 (B11): the family channel-key grammar IS the persisted route grammar
    ([A-Za-z0-9_-]{1,32}), so a Retry-After floor on any admitted route can always be saved."""
    return type(ch) is str and _CHKEY_RE.fullmatch(ch) is not None


class _OwnedRLock:
    """B11 Risk 4: a re-entrant mutex that can say whether the CALLING thread holds it, so no
    deferred action (journal, ordinary notice admission, a save) ever runs under it."""

    def __init__(self) -> None:
        self._l = threading.RLock()
        self._who: int | None = None
        self._depth = 0

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        ok = self._l.acquire(blocking, timeout)
        if ok:
            self._who = threading.get_ident()
            self._depth += 1
        return ok

    def release(self) -> None:
        self._depth -= 1
        if self._depth == 0:
            self._who = None
        self._l.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *exc: Any) -> None:
        self.release()

    def held(self) -> bool:
        return self._who == threading.get_ident()


def safe_log_key(key: Any) -> str:
    """Security S3 (B11): a family key as it may appear in a log line or the store: account
    ids and configured secrets redacted FIRST, then sanitised to printable ASCII <= 128."""
    from stock_agent.logging_setup import redact_text
    return sanitise_key(redact_text(scrub_surrogates(str(key)), include_config_secrets=True))


def sanitise_key(key: str) -> str:
    """Lead N4: an overlong / non-ASCII family key -> printable ASCII <= 128 with a hash
    suffix (the family prefix is kept); error log with no raw value."""
    if valid_key(key):
        return key
    h = hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    base = "".join(c for c in key if c.isascii() and c.isprintable())
    out = f"{base[: MAX_KEY - 17]}~{h}"
    logger.error("Incident page key not printable ASCII <= %d (length %d); sanitised with a hash suffix",
                 MAX_KEY, len(key))
    return out


def check_fields(key: Any, sev: Any, title: Any, body: Any, ch: Any, mirror: Any) -> None:
    """THE loader rules, applied at admission too (lead N1: the writer cannot produce a file its
    own loader rejects). Raises _Unsafe."""
    from stock_agent.probe_policy import is_incident_page_key
    if not valid_key(key) or is_incident_page_key(key) is not True:
        raise _Unsafe("key")
    if type(sev) is not str or sev not in ("critical", "warning", "info"):
        raise _Unsafe("severity")
    if type(title) is not str or not 1 <= len(title) <= MAX_TITLE or not title.isprintable() \
            or json_bytes(title) > MAX_TITLE_BYTES:
        raise _Unsafe("title")
    if type(body) is not str or not 1 <= len(body) <= MAX_PERSISTED_TEXT or not body.strip() or "\x00" in body \
            or json_bytes(body) > MAX_BODY_BYTES:
        raise _Unsafe("body")
    if any(0xD800 <= ord(c) <= 0xDFFF for c in title + body):
        raise _Unsafe("surrogate")
    if not valid_channel_key(ch):
        raise _Unsafe("channel")
    if mirror is not None and type(mirror) is not bool:
        raise _Unsafe("mirror")


def backoff_s(attempts: int) -> float:
    """15 s doubling, max 900 s; the exponent is clamped FIRST (no overflow for any
    store-valid attempts count, risk on B10 (5))."""
    exp = min(max(0, int(attempts) - 1), BACKOFF_EXP_MAX)
    return min(BACKOFF_BASE_S * (2 ** exp), BACKOFF_MAX_S)


def incident_identity(sev: str, title: str, body: str, key: str, incident: Any, route: str = "risk") -> str | None:
    """M4: the exact TYPED identity of a page (the engine's incident evidence, the text and the
    route), or None: a page without typed evidence never matches anything by identity."""
    if incident is None:
        return None
    try:
        blob = json.dumps({"key": key, "severity": sev, "title": title, "body": body, "incident": incident,
                           "route": route}, sort_keys=True, default=repr)
    except Exception:  # noqa: BLE001 - not renderable = unknown
        return None
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _required_tag(route: str, req: tuple[str | None, bool], mirror: bool | None) -> str:
    """B11 Risk 1: the routing part of a page's identity / episode: the channel key, the
    explicit mirror flag and the required destination set fixed at admission."""
    return json.dumps([route, mirror, req[0], req[1] is True])


def _required_from(v: Any) -> tuple[str | None, bool] | None:
    if v is None:
        return None
    if type(v) is not list or len(v) != 2 or type(v[1]) is not bool \
            or not (v[0] is None or (type(v[0]) is str and _DROUTE_RE.fullmatch(v[0]))) \
            or (v[0] is None and v[1] is False):
        raise _Unsafe("required")
    return (v[0], v[1])


def _merge_entries(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Risk on R-G5 (1): one persisted entry no shorter than ANY of ``entries`` on either reload
    rule (same boot: the later monotonic deadline; reboot: the longer full wait)."""
    if len(entries) == 1:
        return dict(entries[0])
    later = max(entries, key=lambda e: e["mono_deadline_ns"])
    longer = max(entries, key=lambda e: float(e["wait_s"]))
    out = dict(later)
    out["wait_s"] = float(longer["wait_s"])
    out["not_before_at"] = max(e["not_before_at"] for e in entries)
    if any(e["mono_deadline_ns"] == 0 for e in entries):
        out["mono_deadline_ns"] = 0                     # an out-of-range one: the full wait
    return out


def page_digest(key: str, sev: str, title: str, body: str) -> str:
    return hashlib.sha256(json.dumps([key, sev, title, body]).encode("utf-8")).hexdigest()


@dataclass(eq=False)
class IncidentItem:
    event: AlertEvent
    route: str = "risk"                          # the effective channel key
    identity: str | None = None                  # typed evidence identity (None = untyped)
    digest: str | None = None                    # the page as enqueued
    reloaded: bool = False
    telegram_mirror: bool | None = None          # lead N4a: explicit routing control (None = default)
    # B11 Risk 1: the REQUIRED destination set (Discord route or None, Telegram wanted), fixed
    # at admission and persisted; None only while no destination was configured (fixed at the
    # first pass that sees one). Retirement needs an exact-True ack from every member.
    required: tuple[str | None, bool] | None = None
    discord_done: bool = False                   # exactly True only
    telegram_done: bool = False                  # exactly True only
    done_at: dict[str, float] = field(default_factory=dict)
    suppressed: dict[str, int] = field(default_factory=dict)   # raises since the sink's last page
    reminder: bool = False                       # an M4b/M4d episode item
    durable: bool = False                        # lead N5b: on disk (set only after the save)
    last_error: str | None = None
    tried: int = -1                              # in-process attempt order (never persisted)
    queued_at: float | None = None               # monotonic admission time (N5b durable bound)
    deferred: bool = False                       # once deferred behind a newer same-key ack


@dataclass(eq=False)
class SinkState:
    route: str
    attempts: int = 0                            # lead P2: in memory only
    next_at: float | None = None                 # monotonic; backoff (in memory only)
    rate_at: float | None = None                 # monotonic; a valid explicit Retry-After
    rate_entry: dict[str, Any] | None = None     # lead N3: the persisted entry (exact schema)
    disk_entry: dict[str, Any] | None = None     # the entry as last read (applied once only)
    child: asyncio.Future[Any] | None = None     # an abandoned send still running: quarantined
    last_error: str | None = None
    # lead R-G5 (B11): the in-flight marker (a provisional UNRESOLVED_HOLD_S rate entry) saved
    # BEFORE the transport admission; ``marker_done`` = its outcome is recorded (the marker is
    # dropped only by the successful save that persists that outcome)
    marker: dict[str, Any] | None = None
    marker_done: bool = False


@dataclass(eq=False)
class Episode:
    """M4b / M4d: one in-process episode of an inventoried reminder page."""
    item: IncidentItem
    digest: str
    route: str
    last_raise: float
    first_suppressed: float | None = None
    last_suppressed: float | None = None
    suppressed_total: int = 0


def in_reminder_inventory(key: str, ident: str | None) -> bool:
    """Lead M4c-A / M4d (1): the closed inventory: the scheduler keys, ``probe-stop:state`` and
    ``probe-stop:<ref>`` ONLY while its identity is None (typed = exact identity only)."""
    return key in REMINDER_KEYS or (ident is None and key.startswith(REMINDER_UNTYPED_PREFIX))


OPEN, STOPPING, SEALED = "open", "stopping", "sealed"


class IncidentDelivery:
    """See the module docstring. One instance per AlertService."""

    def __init__(self, svc: AlertService, path: Path, *, mono: Callable[[], float] | None = None,
                 cap: int = INCIDENT_CAP, boot_id: str | None | object = ...) -> None:
        self.svc = svc
        self.path = Path(path)
        self.cap = cap
        self._mono = mono or time.monotonic
        self._boot = read_boot_id() if boot_id is ... else boot_id
        # lead N3: an unknown boot is written as a process-unique id (never matches: full wait)
        self._boot_w = self._boot if isinstance(self._boot, str) and _BOOT_RE.fullmatch(self._boot) \
            else str(uuid.uuid4())
        self._items: list[IncidentItem] = []
        self._sinks_state: dict[str, SinkState] = {}
        self._loaded = False
        self._acked: dict[str, str] = {}                      # key -> typed identity delivered
        self._sent: dict[str, tuple[str, float]] = {}         # key -> (digest, mono) delivered (record)
        self._episodes: dict[str, Episode] = {}
        self._force_break: set[str] = set()
        self._lock = _OwnedRLock()                            # N5b: never held across disk I/O
        self._save_lock = threading.Lock()                    # one writer in this process
        self._dirty = False
        self._seq = 0
        self._draining = False
        self._owner = threading.get_ident()                   # the constructing thread
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: int | None = None
        self._task: asyncio.Task[None] | None = None
        self._wake: asyncio.Event | None = None
        # B11 Risk 4: the hand-over to the loop / owner is BOUNDED and coalesced: each deferred
        # action is queued at most once; journal entries are capped (DEFER_JOURNAL_MAX), a
        # suppressed raise coalesces per key with its count, and any overflow is counted + logged
        self._deferred: dict[Callable[[], None], None] = {}
        self._journal_q: list[Any] = []
        self._sup_q: dict[str, list[Any]] = {}               # key -> [suppressed event, count]
        self._journal_over = 0
        self._deferred_scheduled = False
        self._orphans: set[asyncio.Future[Any]] = set()
        self._causes: set[str] = set()
        self._notice_pending: dict[str, str] = {}            # text -> cause, until admitted
        self._notice_sent: set[str] = set()
        # Test T-a: a notice the ordinary queue cannot take is carried by THIS path's own sinks
        # (in memory, outside the cap; at most one per fixed notice text)
        self._notice_items: dict[str, IncidentItem] = {}
        self._try_seq = 0
        # lead R-G3 (B11): explicit owner flag (default False), claimed at exactly two sites
        self._is_owner = False
        # lead R-G4 (B11): OPEN -> STOPPING -> SEALED, one way; changed under the mutex only
        self._state = OPEN
        self._final_saving = False                           # the ONE owned final-save path
        self.refused: dict[str, int] = {DEGRADED_NOT_OWNER: 0, DEGRADED_STOPPED: 0}
        self.marker_unsaved: set[str] = set()                # routes sent with no durable marker
        self.stop_report: dict[str, Any] | None = None
        self.last_save_ok: bool | None = None

    # ------------------------------------------------------------------ owner / seal
    def claim_owner(self) -> None:
        """Lead R-G3: called ONLY by the bot scheduler and the operator's connecting verbs, each
        under the exclusive agent.lock (a test pins the two call sites)."""
        self._is_owner = True

    @property
    def is_owner(self) -> bool:
        return self._is_owner

    @property
    def sealed(self) -> bool:
        return self._state == SEALED

    def _open(self) -> bool:
        return self._is_owner and self._state == OPEN

    def _may_write(self) -> bool:
        """Lead R-G4 (1): STOPPING / SEALED fence every save except the owned final save."""
        if not self._is_owner:
            return False
        return self._state == OPEN or (self._state == STOPPING and self._final_saving)

    def _refuse(self, cause: str, key: str, body: str) -> Admission:
        """Lead R-G3 / R-G4: a family page this instance may not take: an error log with the
        scrubbed key, a counter and a sticky cause; never the deferred list, never silent."""
        from stock_agent.probe_policy import LATCH_UNVERIFIED_TEXT
        with self._lock:
            self.refused[cause] = self.refused.get(cause, 0) + 1
            self._causes.add(cause)
        if cause == DEGRADED_STOPPED and key in LOCAL_ONLY_KEYS:     # R-G4: whatever the body says
            logger.critical("Incident page %s refused (%s); not delivered and not recoverable from the "
                            "ledger. %s", key, cause, LATCH_UNVERIFIED_TEXT)
        else:
            logger.error("Incident page %s refused (%s); not delivered", key, cause)
        return Admission.REFUSED

    # ------------------------------------------------------------------ state
    @property
    def items(self) -> list[IncidentItem]:
        """The pending items (a snapshot under the lock; the store is read on first use; a
        non-owner never opens it)."""
        self._ensure_loaded()
        with self._lock:
            return list(self._items)

    @items.setter
    def items(self, value: list[IncidentItem]) -> None:
        with self._lock:
            self._loaded = True
            self._items = list(value)

    @property
    def sinks(self) -> dict[str, SinkState]:
        self._ensure_loaded()
        return self._sinks_state

    def _ensure_loaded(self) -> None:
        if self._loaded or not self._is_owner or self._state == SEALED:
            return
        if not self._on_loop_or_unattached_owner():
            self._defer(self._ensure_loaded)            # N5b: never disk I/O off the loop
            return
        raw, err = self._read_disk()                            # disk I/O outside the mutex
        with self._lock:
            if self._loaded:
                return
            self._loaded = True
            self._apply_load(raw, err)
        if self._dirty and self._on_loop_or_unattached_owner():
            self._save()
        if self._inline_ok():
            self._run_deferred()                        # B11 Risk 4: the notice queued under the mutex

    @property
    def degraded(self) -> str | None:
        """The most important active degraded cause (all of them: ``causes``)."""
        return next((c for c in CAUSE_ORDER if c in self._causes), None)

    @property
    def causes(self) -> frozenset[str]:
        return frozenset(self._causes)

    @property
    def running(self) -> bool:
        t, loop = self._task, self._loop
        return t is not None and not t.done() and loop is not None and loop.is_running() and not loop.is_closed()

    def state(self) -> dict[str, Any]:
        items = self.items
        with self._lock:
            return {"pending": len(items), "not_durable": sum(1 for it in items if not it.durable),
                    "degraded": self.degraded}

    # ------------------------------------------------------------------ threads
    def _attached(self) -> bool:
        loop = self._loop
        return loop is not None and self._thread is not None and loop.is_running() and not loop.is_closed()

    def _on_loop(self) -> bool:
        return self._attached() and threading.get_ident() == self._thread

    def _on_loop_or_unattached_owner(self) -> bool:
        if self._attached():
            return threading.get_ident() == self._thread
        return threading.get_ident() == self._owner

    def _inline_ok(self) -> bool:
        """B11 Risk 4: deferred work runs inline only on the loop / owner thread and NEVER while
        that thread holds the incident mutex (ordinary notice admission and its persistence,
        the journal and every save run outside it)."""
        return self._on_loop_or_unattached_owner() and not self._lock.held()

    def _defer(self, fn: Callable[[], None]) -> None:
        """Lead N5: journal / notice / wake run on the loop thread (or the owner thread when no
        loop is attached); from any other thread (or under the mutex) they are queued for it,
        each action at most once (B11 Risk 4)."""
        if self._inline_ok():
            fn()
            return
        with self._lock:
            self._deferred.setdefault(fn, None)
            schedule = self._schedule_locked()
        self._schedule(schedule)

    def _defer_journal(self, ev: Any) -> None:
        """B11 Risk 4: bounded. A suppressed raise coalesces per key (one journal entry with its
        count); an admitted page's entry is kept up to DEFER_JOURNAL_MAX; beyond that the
        overflow is counted and logged, never silently lost."""
        if self._inline_ok():
            self._journal(ev)
            return
        with self._lock:
            if isinstance(ev, tuple):
                k = ev[1].key or ""
                cur = self._sup_q.get(k)
                if cur is not None:
                    cur[0], cur[1] = ev, cur[1] + 1
                elif len(self._sup_q) < DEFER_JOURNAL_MAX:
                    self._sup_q[k] = [ev, 1]
                else:
                    self._journal_over += 1
            elif len(self._journal_q) < DEFER_JOURNAL_MAX:
                self._journal_q.append(ev)
            else:
                self._journal_over += 1
            schedule = self._schedule_locked()
        self._schedule(schedule)

    def _schedule_locked(self) -> bool:
        schedule = not self._deferred_scheduled and self._attached()
        if schedule:
            self._deferred_scheduled = True
        return schedule

    def _schedule(self, schedule: bool) -> None:
        if schedule:
            try:
                self._loop.call_soon_threadsafe(self._run_deferred)   # type: ignore[union-attr]
            except RuntimeError:                      # closing: run at the next start / drain
                with self._lock:
                    self._deferred_scheduled = False

    def _run_deferred(self) -> None:
        if self._lock.held():                         # B11 Risk 4: never under the mutex
            with self._lock:
                schedule = self._schedule_locked()
            self._schedule(schedule)
            return
        for _round in range(DEFER_ROUNDS):
            with self._lock:
                self._deferred_scheduled = False
                todo = list(self._deferred)
                self._deferred.clear()
                journal, self._journal_q = self._journal_q, []
                sup, self._sup_q = self._sup_q, {}
                over, self._journal_over = self._journal_over, 0
            if not (todo or journal or sup or over):
                break
            for ev in journal:
                self._journal(ev)
            for k, (ev, n) in sup.items():
                self._journal(ev)
                if n > 1:
                    logger.warning("Incident page %s: %d suppressed raises handed over; journalled once",
                                   safe_log_key(k), n)
            if over:
                logger.error("Incident page journal hand-over full: %d entries not journalled", over)
            for fn in todo:
                try:
                    fn()
                except Exception:  # noqa: BLE001 - one deferred action never stops the rest
                    logger.exception("incident deferred action failed")
        if self._dirty and self._on_loop_or_unattached_owner() and self._attached():
            self._save()

    # ------------------------------------------------------------------ causes
    def _cause_on(self, cause: str) -> None:
        with self._lock:
            new = cause not in self._causes
            self._causes.add(cause)
            text = NOTICE_TEXT.get(cause)
            if text is not None and text not in self._notice_sent and text not in self._notice_items:
                if text not in self._notice_pending:
                    self._dirty = True                  # B11 Risk 5: an owed notice is persisted
                self._notice_pending[text] = cause      # Test T-a: an owed notice is never doubled
        if new:
            logger.error("Incident page delivery degraded: %s", cause)
        if NOTICE_TEXT.get(cause) is not None:
            self._defer(self._flush_notices)

    def _cause_off(self, cause: str) -> None:
        if cause in STICKY_CAUSES:
            return                                   # lead N7 / B11 Risk 4: sticky for the process lifetime
        with self._lock:
            had = cause in self._causes
            self._causes.discard(cause)
            text = NOTICE_TEXT.get(cause)
            if text is not None:
                # Test T-a: a notice already owed stays pending until delivered (never withheld
                # because the cause cleared first); the next episode of the cause notifies again
                self._notice_sent.discard(text)
        if had:
            logger.warning("Incident page delivery no longer degraded: %s", cause)

    def _flush_notices(self) -> None:
        """M9: each cause's ONE fixed ordinary notice is pending until the ordinary queue
        admits it without evicting anything (atomic with ordinary writers); retried on every
        pass as room appears; marked sent only after admission. Owner / loop thread only."""
        with self._lock:
            pending = list(self._notice_pending)
        for text in pending:
            try:
                key = f"{DEGRADED_NOTICE_KEY}:{hashlib.sha256(text.encode()).hexdigest()[:8]}"
                admitted = self.svc.admit_notice_without_eviction("critical", DEGRADED_NOTICE_TITLE, text, key=key)
            except Exception as e:  # noqa: BLE001 - stays pending; the cause is still logged
                logger.error("Incident degraded notice not queued (%s); retried", type(e).__name__)
                continue
            if admitted is None:
                # Test T-a: never dependent on ordinary capacity: this path's sinks carry it
                with self._lock:
                    self._notice_pending.pop(text, None)
                    if text not in self._notice_items:
                        self._notice_items[text] = self._notice_item(key, text)
                logger.error("Incident degraded notice: the ordinary alert queue is full; sent on the incident path")
                continue
            with self._lock:
                self._notice_pending.pop(text, None)
                self._notice_sent.add(text)
                self._dirty = True                      # B11 Risk 5: no longer owed on disk

    def _notice_item(self, key: str, text: str) -> IncidentItem:
        from stock_agent.alerts import AlertEvent, Severity
        ev = AlertEvent(event_id=f"alrt-{uuid.uuid4().hex[:16]}", created_at=self.svc._clock(),
                        severity=Severity.CRITICAL, title=DEGRADED_NOTICE_TITLE, body=text, key=key)
        return IncidentItem(event=ev, durable=False)

    # ------------------------------------------------------------------ episodes
    def reset_episode(self, key: str) -> None:
        """M4c / M4d: the producer observed its condition clear: that key's episode ends now
        (in call order with raises; a key without an episode is a no-op)."""
        with self._lock:
            self._episodes.pop(key, None)
            self._force_break.discard(key)

    def reset_failed(self, key: str) -> None:
        """M4c (ii): a reset that could not be applied is never silent: the episode is force-
        broken (the next raise pages in full) and a fixed degraded cause is set."""
        self._force_break.add(key)                      # first, even if the lock is the fault
        with self._lock:
            self._episodes.pop(key, None)
        self._cause_on(DEGRADED_RESET)

    # ------------------------------------------------------------------ enqueue
    def _clean(self, title: str, body: str, *, suffix: bool = False) -> tuple[str, str]:
        from stock_agent.logging_setup import PAGE_WITHHELD, page_safe_text
        title = scrub_surrogates(str(title))
        body = scrub_surrogates(str(body))
        title = page_safe_text(title, MAX_TITLE).replace("\n", " ").strip() or PAGE_WITHHELD
        tail = f"\n\n{DETAILS_SUFFIX}" if suffix else ""
        body = page_safe_text(body, MAX_PERSISTED_TEXT - len(tail)) or PAGE_WITHHELD
        if not title.isprintable():
            title = " ".join(title.split()) if " ".join(title.split()).isprintable() else PAGE_WITHHELD
        if not body.strip() or "\x00" in body:
            body = PAGE_WITHHELD
        title = scrub_surrogates(fit_text(title, MAX_TITLE, MAX_TITLE_BYTES)) or PAGE_WITHHELD
        body = scrub_surrogates(fit_text(body, MAX_PERSISTED_TEXT - len(tail),
                                         MAX_BODY_BYTES - json_bytes(tail) + 2)) or PAGE_WITHHELD
        return title, body + tail

    def enqueue(self, sev: Any, title: str, body: str, key: str, incident: Any, *,
                channel_key: str | None = None, mirror: bool | None = None,
                dropped: dict[str, int] | None = None, **_ignored: Any) -> Admission:
        """Queue without network I/O (lead N5b). Validation, capacity, the episode / identity
        decision and the in-memory admission happen synchronously under the in-memory mutex,
        in call order, on any thread; the mutex is never held across disk I/O. On the loop
        thread the atomic save runs before returning (STORED only after it); on any other
        thread, or with no loop attached, there is no disk I/O here (QUEUED_NOT_DURABLE; the
        loop saves on its next wake / at start)."""
        from stock_agent.alerts import AlertEvent, Severity
        key = safe_log_key(key)                         # security S3: scrubbed before any log
        if not self._is_owner:                          # lead R-G3: never the store, never a send
            return self._refuse(DEGRADED_NOT_OWNER, key, str(body))
        if self._state != OPEN:                         # lead R-G4: never the deferred list
            return self._refuse(DEGRADED_STOPPED, key, str(body))
        if dropped:
            # lead N4a: attribute NAMES and counts only, never the raw values
            logger.error("Incident page %s: unsupported details dropped (%s); sent without them", key,
                         ", ".join(f"{n}={c}" for n, c in sorted(dropped.items())))
        title, body = self._clean(title, body, suffix=bool(dropped))
        default_route = "risk" if sev in (Severity.CRITICAL, Severity.WARNING) else "announcements"
        route = channel_key if channel_key is not None else default_route
        sev_v = sev.value
        try:
            check_fields(key, sev_v, title, body, route, mirror)
        except _Unsafe as e:
            logger.error("Incident page %s refused by the store rules (%s)", key, e)
            self._cause_on(DEGRADED_REFUSED)               # B11 Risk 4: never called FULL
            return Admission.REFUSED
        req = self._routes_for(sev, route, mirror)
        rtag = _required_tag(route, req, mirror)
        ident = incident_identity(sev_v, title, body, key, incident, rtag)
        digest = page_digest(key, sev_v, title, body)
        self._ensure_loaded()
        self._check_durable_lag()
        journal: list[AlertEvent] = []
        admitted_item: IncidentItem | None = None
        with self._lock:
            # lead R-G4 (1): admission and the seal share this gate: a page taken here is in the
            # final snapshot; once STOPPING is set no page is taken
            stopped = self._state != OPEN
            decided: Admission | None = None
            rules = False
            if not stopped:
                now = self._mono()
                decided = self._decide(key, sev, title, body, route, ident, digest, now, journal, rtag)
                if decided is None:
                    event = AlertEvent(event_id=f"alrt-{uuid.uuid4().hex[:16]}", created_at=self.svc._clock(),
                                       severity=sev, title=title, body=body, key=key, channel_key=route)
                    item = IncidentItem(event=event, route=route, identity=ident, digest=digest,
                                        telegram_mirror=mirror, reminder=in_reminder_inventory(key, ident),
                                        queued_at=now, required=None if req == (None, False) else req)
                    if item.reminder:
                        self._episodes[key] = Episode(item=item, digest=digest, route=rtag, last_raise=now)
                    decided = self._admit(item, journal)
                    rules = self._refused_rules           # read under the same mutex hold
                    admitted_item = item if decided else None
                else:
                    admitted_item = self._reinstalled
                    self._reinstalled = None
        if stopped:
            return self._refuse(DEGRADED_STOPPED, key, body)
        if decided is Admission.REFUSED:
            self._cause_on(DEGRADED_REFUSED if rules else DEGRADED_FULL)
        if dropped and decided is not Admission.REFUSED:
            self._cause_on(DEGRADED_UNSUPPORTED)
        for ev in journal:
            self._defer_journal(ev)
        if decided is Admission.SUPPRESSED or admitted_item is None:
            return decided
        if not self._attached():
            self._cause_on(DEGRADED_NOT_RUNNING)
        if self._on_loop():
            self._save()                                # N5b (3): STORED only after the save
            decided = Admission.STORED if admitted_item.durable else Admission.QUEUED_NOT_DURABLE
        else:
            decided = Admission.QUEUED_NOT_DURABLE
            if self._attached():
                self._defer(self._save_if_dirty)        # N5b (2): the loop saves on this wake
            # N5b (4): no loop attached: memory only (start / a scoped drain / cleanup saves it)
        self._poke()
        if self._inline_ok():
            self._run_deferred()                        # B11 Risk 4: anything queued under the mutex
        return decided

    _reinstalled: IncidentItem | None = None
    _refused_rules = False

    def _check_durable_lag(self) -> None:
        """N5b (2): any thread, memory only. With a loop attached, a page still not durable
        WAKE_DURABLE_BOUND_S after its admission raises the WRITE cause (cleared by the next
        successful save). Without a loop the NOT_RUNNING cause already says it."""
        if not self._attached():
            return
        with self._lock:
            now = self._mono()
            late = any(not it.durable and it.queued_at is not None and now - it.queued_at > WAKE_DURABLE_BOUND_S
                       for it in self._items)
        if late:
            self._cause_on(DEGRADED_WRITE)

    def _journal(self, ev: Any, suppressed: bool = False) -> None:
        if isinstance(ev, tuple):
            ev, suppressed = ev[1], True
        try:
            if suppressed:
                self.svc._record_journal(ev, suppressed=True)
            else:
                self.svc._record_journal(ev)
        except Exception:  # noqa: BLE001 - the log line still records it
            logger.exception("incident page not journalled")

    def _pending(self, item: IncidentItem) -> bool:
        return any(x is item for x in self._items)

    def _decide(self, key: str, sev: Any, title: str, body: str, route: str, ident: str | None,
                digest: str, now: float, journal: list[Any], rtag: str | None = None) -> Admission | None:
        """None = a new item. M4b/M4d episode model for the inventory; exact typed identity for
        the rest; untyped pages outside the inventory are always new items. Under the lock."""
        self._reinstalled = None
        if not in_reminder_inventory(key, ident):
            if self._episodes.pop(key, None) is not None:       # M4d (2): identity-state change
                logger.info("Incident page %s: identity state changed; episode broken", key)
            self._force_break.discard(key)
            if ident is None:
                return None
            if self._acked.get(key) == ident or any(
                    it.identity == ident and not it.reloaded for it in self._items):
                journal.append(self._sup_event(key, sev, title, body, route))
                return Admission.SUPPRESSED
            return None
        ep = self._episodes.get(key)
        broken = (ep is None or key in self._force_break or ep.digest != digest
                  or ep.route != (route if rtag is None else rtag)
                  or now - ep.last_raise > EPISODE_GAP_S)
        self._force_break.discard(key)
        if broken:
            self._episodes.pop(key, None)
            return None
        assert ep is not None
        ep.last_raise = now
        it = ep.item
        remind = float(self.svc.critical_remind_sec)
        due: list[str] = []
        for s in SINKS:
            it.suppressed[s] = it.suppressed.get(s, 0) + 1
            if getattr(it, f"{s}_done") is True and now - it.done_at.get(s, now) >= remind:
                due.append(s)
        for s in due:
            setattr(it, f"{s}_done", False)          # the reminder for that sink
        if not self._pending(it) and self._needs(it):
            res = self._admit(it, journal)            # a reminder (or a retry of a refused one)
            if res:
                self._reinstalled = it
                return res
        ep.suppressed_total += 1
        ep.first_suppressed = now if ep.first_suppressed is None else ep.first_suppressed
        ep.last_suppressed = now
        logger.info("Incident page %s: identical raise attached to its episode (%d so far)", key,
                    ep.suppressed_total)
        journal.append(self._sup_event(key, sev, title, body, route))
        return Admission.SUPPRESSED

    def _sup_event(self, key: str, sev: Any, title: str, body: str, route: str) -> Any:
        from stock_agent.alerts import AlertEvent
        ev = AlertEvent(event_id=f"alrt-{uuid.uuid4().hex[:16]}", created_at=self.svc._clock(), severity=sev,
                        title=title, body=body, key=key, channel_key=route)
        return ("suppressed", ev)

    def _admit(self, item: IncidentItem, journal: list[Any]) -> Admission:
        """In memory, under the lock (no I/O)."""
        if self._pending(item):
            return Admission.QUEUED_NOT_DURABLE
        self._refused_rules = False
        if len(self._items) < self.cap and not self._fits(item):
            self._refused_rules = True                  # B11 Risk 4: its own cause, not FULL
        if len(self._items) >= self.cap or self._refused_rules:
            for k, ep in list(self._episodes.items()):
                if ep.item is item:
                    self._episodes.pop(k, None)
            return Admission.REFUSED
        item.durable = False
        self._items.append(item)
        self._dirty = True
        self._seq += 1
        journal.append(item.event)
        return Admission.QUEUED_NOT_DURABLE

    def _fits(self, item: IncidentItem) -> bool:
        """M6 / N1: admission by ENCODED bytes, the item validated by the reader's rules."""
        try:
            d = self._item_doc(item)
            self._item_from(json.loads(json.dumps(d)), set(), dry_run=True)
            raw = self._encode_docs([self._item_doc(it) for it in self._items] + [d], self._sink_docs())
        except Exception as e:  # noqa: BLE001 - the reader would refuse it: refused now
            logger.error("Incident page refused by the store schema (%s)", type(e).__name__)
            return False
        return len(raw) <= MAX_FILE_BYTES - SINK_RESERVE_BYTES

    def _poke(self) -> None:
        wake, loop = self._wake, self._loop
        if wake is None or loop is None:
            return
        if threading.get_ident() == self._thread:
            wake.set()
        else:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass

    # ------------------------------------------------------------------ persistence
    def _rate_entry(self, wait: float) -> tuple[dict[str, Any], float]:
        """Lead N3: the exact per-sink entry for a valid Retry-After of ``wait`` seconds."""
        now = self._mono()
        dl = int(round(now * 1e9)) + int(round(wait * 1e9))
        if not 0 <= dl <= 10 ** 18:
            dl = 0                                      # out of range: restored as the FULL wait
        entry = {"boot_id": self._boot_w, "mono_deadline_ns": dl, "wait_s": float(wait),
                 "not_before_at": _iso(self.svc._clock() + timedelta(seconds=float(wait)))}
        return entry, now + wait

    def _restore_rate(self, entry: dict[str, Any], now_mono: float) -> tuple[dict[str, Any], float]:
        """Lead N3 / M5: same boot and deadline - now <= wait + 1 s -> the remaining time by
        monotonic (0 once the deadline has passed: test 1, B11); anything else (reboot, boot id unknown / mismatched, inconsistent) -> the
        FULL original wait from now (never early; not_before_at is audit only)."""
        wait = float(entry["wait_s"])
        now_ns = int(round(now_mono * 1e9))
        left_ns = entry["mono_deadline_ns"] - now_ns
        if isinstance(self._boot, str) and entry["boot_id"] == self._boot and entry["mono_deadline_ns"] > 0 \
                and left_ns <= round((wait + 1.0) * 1e9):
            # test 1 (B11): same boot, a deadline already passed -> no wait left (never the full
            # wait again); a future one -> exactly the remainder (never early)
            return entry, now_mono + max(0, left_ns) / 1e9
        fresh, _at = self._rate_entry(wait)
        return fresh, now_mono + wait

    def _item_doc(self, it: IncidentItem) -> dict[str, Any]:
        return {"id": it.event.event_id, "key": it.event.key, "severity": it.event.severity.value,
                "title": it.event.title, "body": it.event.body, "channel_key": it.route,
                "telegram_mirror": it.telegram_mirror,
                "discord_done": it.discord_done is True, "telegram_done": it.telegram_done is True,
                "created_at": _iso(it.event.created_at),
                "page_digest": page_digest(it.event.key or "", it.event.severity.value, it.event.title,
                                           it.event.body),
                "identity": it.identity,
                "required": None if it.required is None else [it.required[0], it.required[1] is True]}

    def _sink_docs(self) -> dict[str, Any]:
        """Each route's persisted wait: a real floor still running and / or the in-flight marker
        whose outcome is not yet durable, MERGED (the later deadline and the longer wait), so
        the provisional hold never shortens a real floor (Risk on R-G5 (1))."""
        now = self._mono()
        out: dict[str, Any] = {}
        for r in sorted(self._sinks_state):
            st = self._sinks_state[r]
            if not _ROUTE_RE.fullmatch(r) or len(out) >= MAX_SINKS:
                continue
            entries = []
            if st.rate_at is not None and st.rate_at > now and st.rate_entry is not None:
                entries.append(st.rate_entry)
            if st.marker is not None and not st.marker_done:
                entries.append(st.marker)
            if entries:
                out[r] = _merge_entries(entries)
        return out

    def _notice_docs(self) -> list[str]:
        """B11 Risk 5: the causes whose ONE notice is still owed (pending admission to the
        ordinary queue, or carried on this path and not yet delivered), in CAUSE_ORDER."""
        owed = set(self._notice_pending) | set(self._notice_items)
        return [c for c in CAUSE_ORDER if NOTICE_TEXT.get(c) in owed]

    @staticmethod
    def _encode_docs(items: list[dict[str, Any]], sinks: dict[str, Any], notices: list[str] | None = None) -> bytes:
        return json.dumps({"version": STORE_VERSION, "items": items, "sinks": sinks, "notices": notices or []},
                          allow_nan=False).encode("utf-8")

    def _read_disk(self) -> tuple[Any, BaseException | None]:
        """Security B9 Part 3: O_NOFOLLOW|O_NONBLOCK, fstat regular / one link / owner / mode /
        size, strict parse. Returns (parsed or None when missing, error). A rejected file is
        moved aside (never silently destroyed). Disk I/O only: never under the mutex."""
        try:
            _ensure_safe_dir(self.path.parent, create=False)
            fd = os.open(str(self.path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        except FileNotFoundError:
            return None, None
        except Exception as e:  # noqa: BLE001
            self._move_aside()
            return None, e
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > MAX_FILE_BYTES:
                raise _Unsafe("not a single regular file within the size bound")
            if hasattr(os, "geteuid") and (st.st_uid not in (0, os.geteuid()) or st.st_mode & 0o077):
                raise _Unsafe("owner / mode")
            raw = b""
            while len(raw) <= MAX_FILE_BYTES:
                chunk = os.read(fd, MAX_FILE_BYTES + 1 - len(raw))
                if not chunk:
                    break
                raw += chunk
            if len(raw) > MAX_FILE_BYTES:
                raise _Unsafe("size")
            parsed = self._parse(raw, self._mono())
        except Exception as e:  # noqa: BLE001
            os.close(fd)
            self._move_aside()
            return None, e
        os.close(fd)
        return parsed, None

    def _move_aside(self) -> None:
        try:                                   # kept for the operator, never silently destroyed
            if stat.S_ISREG(os.lstat(self.path).st_mode):
                os.replace(self.path, self.path.with_name(self.path.name + ".rejected"))
        except Exception:  # noqa: BLE001 - the next save replaces it
            pass

    def _apply_load(self, parsed: Any, err: BaseException | None) -> None:
        """Under the mutex: the first load. Items whose configured sinks are all done are
        retired (no ack is minted)."""
        if err is not None:
            self._reject(err)
            return
        if parsed is None:
            return
        items, sinks, problems, notices = parsed
        for cause in notices:                           # B11 Risk 5: still owed after a restart
            text = NOTICE_TEXT[cause]
            if text not in self._notice_sent and text not in self._notice_items:
                self._notice_pending.setdefault(text, cause)
        if problems:
            self._sink_problems(problems)
        for route, st in sinks.items():
            self._sinks_state.setdefault(route, st)
        for it in items:
            it.durable = True
        kept = [it for it in items if not self._finished(it)]
        # N5b: a page admitted in memory before the first load (a worker thread never reads the
        # disk) is kept after the loaded ones; the next save persists it
        ids = {it.event.event_id for it in kept}
        early = [it for it in self._items if it.event.event_id not in ids]
        self._items = kept + early
        if early:
            self._dirty = True
        if len(kept) != len(items):
            logger.warning("Incident store: %d fully delivered item(s) retired on load (no new ack)",
                           len(items) - len(kept))
            self._dirty = True

    def _sink_problems(self, problems: dict[str, int]) -> None:
        if problems.get("ignored"):
            logger.error("Incident store: %d unknown or excess sink entr%s ignored", problems["ignored"],
                         "y" if problems["ignored"] == 1 else "ies")
        if problems.get("malformed"):
            logger.error("Incident store: %d malformed sink entr%s ignored", problems["malformed"],
                         "y" if problems["malformed"] == 1 else "ies")
            self._cause_on(DEGRADED_STORE)

    def _parse(self, raw: bytes, now_mono: float, *,
               dry_run: bool = False) -> tuple[list[IncidentItem], dict[str, SinkState], dict[str, int], list[str]]:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dup_keys, parse_constant=_no_nan)
        if type(doc) is not dict or set(doc) != _DOC_KEYS \
                or type(doc["version"]) is not int or doc["version"] != STORE_VERSION \
                or type(doc["items"]) is not list or len(doc["items"]) > MAX_ITEMS:
            raise _Unsafe("shape")
        seen: set[str] = set()
        items = [self._item_from(d, seen, dry_run=dry_run) for d in doc["items"]]
        problems = {"ignored": 0, "malformed": 0}
        sinks: dict[str, SinkState] = {}
        sd_all = doc.get("sinks", {})
        if type(sd_all) is not dict:
            problems["malformed"] += 1                  # lead P1b: the STORE cause, items kept
            sd_all = {}
        for route in sorted(sd_all):                    # lead P1b: deterministic order
            sd = sd_all[route]
            if not _ROUTE_RE.fullmatch(route) or len(sinks) >= MAX_SINKS:
                problems["ignored"] += 1
                continue
            if sd is None:
                continue
            if not self._entry_ok(sd):
                problems["malformed"] += 1
                continue
            stt = SinkState(route=route, disk_entry=dict(sd))
            if not dry_run:
                stt.rate_entry, stt.rate_at = self._restore_rate(sd, now_mono)
            sinks[route] = stt
        notices = doc["notices"]
        if type(notices) is not list or len(notices) > len(NOTICE_TEXT) or len(set(map(str, notices))) != len(notices) \
                or any(type(c) is not str or c not in NOTICE_TEXT for c in notices):
            raise _Unsafe("notices")
        return items, sinks, problems, list(notices)

    @staticmethod
    def _entry_ok(sd: Any) -> bool:
        if type(sd) is not dict or set(sd) != _SINK_ENTRY_KEYS:
            return False
        b, dl, w, nb = sd["boot_id"], sd["mono_deadline_ns"], sd["wait_s"], sd["not_before_at"]
        if type(b) is not str or not _BOOT_RE.fullmatch(b):
            return False
        if type(dl) is not int or not 0 <= dl <= 10 ** 18:
            return False
        if type(w) not in (int, float) or not math.isfinite(float(w)) or not 0.0 < float(w) <= RETRY_AFTER_CEILING_S:
            return False
        try:
            return _parse_utc(nb) >= _MIN_TS
        except Exception:  # noqa: BLE001
            return False

    def _item_from(self, d: Any, seen: set[str], *, dry_run: bool = False) -> IncidentItem:
        from stock_agent.alerts import AlertEvent, Severity
        from stock_agent.logging_setup import PAGE_WITHHELD, page_safe_text
        if type(d) is not dict or set(d) != _ITEM_KEYS:
            raise _Unsafe("item keys")
        sid, key, title, body, ch = d["id"], d["key"], d["title"], d["body"], d["channel_key"]
        if type(sid) is not str or not _ID_RE.fullmatch(sid) or sid in seen:
            raise _Unsafe("id")
        seen.add(sid)
        check_fields(key, d["severity"], title, body, ch, d["telegram_mirror"])
        if type(d["discord_done"]) is not bool or type(d["telegram_done"]) is not bool:
            raise _Unsafe("done")
        created = _parse_utc(d["created_at"])
        if type(d["page_digest"]) is not str or not _DIGEST_RE.fullmatch(d["page_digest"]):
            raise _Unsafe("digest")
        ident = d["identity"]
        if ident is not None and (type(ident) is not str or not _DIGEST_RE.fullmatch(ident)):
            raise _Unsafe("identity")
        req = _required_from(d["required"])
        if dry_run:
            return IncidentItem(event=None)  # type: ignore[arg-type]
        title = page_safe_text(title, MAX_TITLE).replace("\n", " ").strip() or PAGE_WITHHELD
        body = page_safe_text(body, LOAD_RESANITISE_LIMIT) or PAGE_WITHHELD
        sev = Severity(d["severity"])
        ev = AlertEvent(event_id=sid, created_at=created, severity=sev, title=title, body=body, key=key,
                        channel_key=ch)
        return IncidentItem(event=ev, route=ch, identity=ident, digest=page_digest(key, sev.value, title, body),
                            reloaded=True, telegram_mirror=d["telegram_mirror"], discord_done=d["discord_done"],
                            telegram_done=d["telegram_done"], durable=True, required=req)

    def _reject(self, e: BaseException) -> None:
        # only the DISK contents are dropped: a page admitted in memory before the first load
        # (and this process's own sink state) is kept; the next save persists it
        if self._items:
            self._dirty = True
        logger.error("Incident page store rejected (%s); its contents were dropped", type(e).__name__)
        self._cause_on(DEGRADED_STORE)

    def _save_if_dirty(self) -> None:
        if self._dirty:
            self._save()

    def _save(self) -> bool:
        """Lead N5b / N1 / R-G3 / R-G4. Loop thread (or the owner with no loop attached) only;
        from any other thread the save is deferred to the loop. Never by a non-owner; never once
        STOPPING is set except the ONE owned final save (``_final_saving``, set only by stop() on
        the loop thread around that call) and never after the seal.
        Snapshot under the mutex, release; encode, size-check BEFORE the temp file, re-validate
        with the READER, 0600 O_EXCL|O_NOFOLLOW temp, fsync, atomic replace, dir fsync; re-take
        the mutex to mark durable. This process is the only writer (no merge). Never raises."""
        final = self._final_saving
        if final and self._state != STOPPING:
            return False
        if not final and not self._may_write():
            return False
        if not self._on_loop_or_unattached_owner():
            self._defer(self._save_if_dirty)
            return False
        if not self._loaded:
            self._ensure_loaded()                        # never replace a store not yet read
            if not self._loaded:
                return False
        if not self._save_lock.acquire(blocking=False):
            self._dirty = True                           # the running save picks it up next
            return False
        try:
            ok = self._save_locked()
            self.last_save_ok = ok
            return ok
        finally:
            self._save_lock.release()

    def _save_locked(self) -> bool:
        tmp: str | None = None
        try:
            with self._lock:
                self._dirty = False
                snapshot = list(self._items)
                keep = snapshot[:MAX_ITEMS]
                docs = [self._item_doc(it) for it in keep]
                sinks = self._sink_docs()
                notices = self._notice_docs()
                cleared = [st for st in self._sinks_state.values() if st.marker is not None and st.marker_done]
            data = self._encode_docs(docs, sinks, notices)
            if len(data) > MAX_FILE_BYTES:
                raise _Unsafe("encoded store over the size bound")
            self._parse(data, self._mono(), dry_run=True)
            d = self.path.parent
            _ensure_safe_dir(d)
            try:
                st = os.lstat(self.path)
            except FileNotFoundError:
                st = None
            if st is not None and not stat.S_ISREG(st.st_mode):
                raise _Unsafe("target not a regular file")
            tmp = str(d / f".alert_incidents.{os.getpid()}.{uuid.uuid4().hex}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                os.fchmod(fd, 0o600)
                view = memoryview(data)
                while view:
                    n = os.write(fd, view)
                    view = view[n:]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, self.path)
            tmp = None
            dfd = os.open(str(d), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
            with self._lock:
                for it in keep:
                    it.durable = True
                for sst in cleared:                     # Risk on R-G5 (2): cleared only by the
                    if sst.marker_done:                 # SUCCESSFUL save that records the outcome
                        sst.marker, sst.marker_done = None, False
                over = len(snapshot) > MAX_ITEMS
            if over:
                self._cause_on(DEGRADED_FULL)
            self._cause_off(DEGRADED_WRITE)
            return True
        except Exception as e:  # noqa: BLE001 - delivery goes on from memory; visible
            logger.error("Could not persist incident pages (%s)", type(e).__name__)
            with self._lock:
                self._dirty = True
            self._cause_on(DEGRADED_WRITE)
            return False
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        """Start the loop-owned drain task (idempotent); call on the event loop. Every
        not-yet-durable item is saved first (lead N5b (4)). Owner only; never after the seal
        (one way, lead R-G4)."""
        if not self._is_owner:
            logger.error("Incident page delivery not started: this process is not the delivery owner")
            return
        if self._state != OPEN:
            return
        if self._task is not None and not self._task.done():
            return
        self._loop = asyncio.get_running_loop()
        self._thread = threading.get_ident()
        self._wake = asyncio.Event()
        self._ensure_loaded()
        self._run_deferred()
        with self._lock:
            undurable = any(not it.durable for it in self._items)
        if undurable or self._dirty:
            self._save()
        self._task = self._loop.create_task(self._run(), name="stock-agent:incident-delivery")
        self._cause_off(DEGRADED_NOT_RUNNING)

    async def stop(self) -> dict[str, Any]:
        """M3 / M8 / N5b / lead R-G4: bounded, then SEALED (one way). STOPPING is set first
        under the admission gate: from here no page is admitted, no send is started and no save
        runs except the ONE owned final save below (a cancelled or abandoned task's finally is
        fenced). The drain task is cancelled and waited for at most STOP_BOUND_S (abandoned
        otherwise); deferred work runs; the final save records every pending item and every
        destination whose send is unresolved (its in-flight marker); then the seal. Returns
        (and keeps as ``stop_report``) an honest outcome. A cancellation of the caller
        propagates after the seal."""
        if not self._is_owner or self._state == SEALED:
            if self.stop_report is None:
                self.stop_report = self._report(final_save=None, abandoned=False)
            return self.stop_report
        with self._lock:
            self._state = STOPPING
        task, self._task = self._task, None
        abandoned = False
        try:
            if task is not None:
                task.cancel()
                done, _ = await asyncio.wait({task}, timeout=STOP_BOUND_S)
                if not done:
                    logger.error("Incident page delivery did not stop within %.0f s; abandoned", STOP_BOUND_S)
                    abandoned = True
                    self._abandon(task)
        finally:
            self._run_deferred()
            self._final_saving = True
            try:
                ok = self._save()
            finally:
                self._final_saving = False
                with self._lock:
                    self._state = SEALED
                self._loop = self._thread = self._wake = None
                self._owner = threading.get_ident()
            report = self.stop_report = self._report(final_save=ok, abandoned=abandoned)
            clean = ok and not report["unresolved"] and not report["not_recorded_durably"] and not abandoned
            (logger.info if clean else logger.error)(
                "Incident page delivery sealed: final save %s; %d pending (%d not durable); unresolved "
                "destinations %s; unresolved destination not recorded durably %s%s",
                "ok" if ok else "FAILED", report["pending"], report["not_durable"], report["unresolved"] or "none",
                report["not_recorded_durably"] or "none", "; the drain task was abandoned" if abandoned else "")
        return report

    def _report(self, *, final_save: bool | None, abandoned: bool) -> dict[str, Any]:
        with self._lock:
            unresolved = sorted(r for r, st in self._sinks_state.items()
                                if (st.marker is not None and not st.marker_done)
                                or (st.child is not None and not st.child.done()))
            return {"owner": self._is_owner, "sealed": self._state == SEALED, "final_save": final_save,
                    "abandoned": abandoned, "pending": len(self._items),
                    "not_durable": sum(1 for it in self._items if not it.durable),
                    "unresolved": unresolved, "not_recorded_durably": sorted(self.marker_unsaved),
                    "refused": {k: v for k, v in self.refused.items() if v},
                    "owed_notices": self._notice_docs()}

    def _abandon(self, fut: asyncio.Future[Any]) -> None:
        """Cancel and never await; keep it referenced until done; its result is discarded."""
        fut.cancel()
        if fut.done():
            return
        self._orphans.add(fut)

        def _gone(f: asyncio.Future[Any]) -> None:
            self._orphans.discard(f)
            if not f.cancelled():
                f.exception()                   # retrieved (and discarded)
        fut.add_done_callback(_gone)

    async def _run(self) -> None:
        while True:
            try:
                await self.drain()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the task never dies on one bad pass
                logger.exception("incident delivery pass failed")
            wake = self._wake
            if wake is None:
                return
            delay = self._next_wake()
            try:
                await asyncio.wait_for(wake.wait(), timeout=delay)
            except TimeoutError:
                pass
            wake.clear()

    async def drain_scoped(self) -> int:
        """M8: one explicit bounded pass for one-shot / startup callers when the drain task is
        not running (a running task owns delivery: no second sender). Owner only (R-G3)."""
        if self.running or not self._open():
            return 0
        return await self.drain()

    # ------------------------------------------------------------------ routing
    def _routes(self, ev: AlertEvent, mirror: bool | None = None) -> tuple[str | None, bool]:
        """(the Discord route or None, Telegram wanted). Lead P1: one state per DESTINATION:
        routes resolving to the same channel share the lexicographically smallest channel
        key (in memory; no URL / id / derivative persisted). Lead N4a: an explicit mirror flag
        is honoured exactly; None = Telegram for critical only."""
        from stock_agent.alerts import Severity
        d = self.svc.discord
        chans = getattr(d, "channels", {}) or {}
        ch_id = str(chans.get(ev.channel_key) or chans.get("risk", "") or "")
        droute = None
        if d.token and ch_id:
            # security S2: only names the persisted route grammar can carry name the state
            names = sorted(str(k) for k, v in chans.items() if str(v or "") == ch_id and valid_channel_key(str(k)))
            droute = f"discord:{names[0]}" if names else "discord:risk"
        tg = self.svc.telegram
        want_tg = bool(tg.enabled) and (mirror if mirror is not None else ev.severity == Severity.CRITICAL)
        return droute, want_tg

    def _routes_for(self, sev: Any, channel_key: str, mirror: bool | None) -> tuple[str | None, bool]:
        from types import SimpleNamespace
        return self._routes(SimpleNamespace(channel_key=channel_key, severity=sev), mirror)  # type: ignore[arg-type]

    def _item_routes(self, it: IncidentItem) -> tuple[str | None, bool]:
        """B11 Risk 1: the item's REQUIRED destination set, fixed at admission; never today's
        enabled flags or channel map (an item admitted with no destination is fixed at the
        first pass that sees one)."""
        if it.required is not None:
            return it.required
        cur = self._routes(it.event, it.telegram_mirror)
        if cur != (None, False):
            it.required = cur
            if any(x is it for x in self._items):
                self._dirty = True
        return cur

    def _available(self, sink: str, route: str) -> bool:
        """B11 Risk 1: a required destination that is not configured now is never sent to and
        never counted as done; the item stays owed (the no-sink cause)."""
        if sink == "discord":
            return bool(getattr(self.svc.discord, "token", None)) and bool(self._channel_id(route))
        return bool(getattr(self.svc.telegram, "enabled", False))

    def _unavailable(self, it: IncidentItem) -> bool:
        return any(not self._available(s, r) for s, r in self._needs(it))

    def _channel_id(self, route: str) -> str:
        chans = getattr(self.svc.discord, "channels", {}) or {}
        return str(chans.get(route[len("discord:"):]) or "")

    def _needs(self, it: IncidentItem) -> list[tuple[str, str]]:
        droute, want_t = self._item_routes(it)
        out: list[tuple[str, str]] = []
        if droute is not None and it.discord_done is not True:
            out.append(("discord", droute))
        if want_t and it.telegram_done is not True:
            out.append(("telegram", TELEGRAM_ROUTE))
        return out

    def _finished(self, it: IncidentItem) -> bool:
        droute, want_t = self._item_routes(it)
        if droute is None and not want_t:
            return False
        return (droute is None or it.discord_done is True) and (not want_t or it.telegram_done is True)

    def _sink(self, route: str) -> SinkState:
        st = self._sinks_state.get(route)
        if st is None:
            st = self._sinks_state[route] = SinkState(route=route)
        return st

    def _blocked_until(self, route: str) -> float:
        """The earliest monotonic time the route may be sent to (inf while quarantined)."""
        st = self._sinks_state.get(route)
        t = 0.0
        if st is not None:
            if st.child is not None and not st.child.done():
                return math.inf
            t = max(t, st.next_at or 0.0, st.rate_at or 0.0)
        if route.startswith("discord:"):
            g = self._sinks_state.get(DISCORD_GLOBAL)
            if g is not None:
                t = max(t, g.rate_at or 0.0)
        return t

    def _eligible(self, route: str) -> bool:
        return self._blocked_until(route) <= self._mono()

    def _next_wake(self) -> float:
        with self._lock:
            now = self._mono()
            owed = list(self._notice_items.values())
            ts = [self._blocked_until(r) for it in [*owed, *self._items] for _s, r in self._needs(it)]
        finite = [t for t in ts if t != math.inf]
        if not finite:
            return IDLE_WAKE_S
        return min(IDLE_WAKE_S, max(0.05, min(finite) - now))

    # ------------------------------------------------------------------ drain
    async def drain(self, *, budget: float = PASS_BUDGET_S) -> int:
        """One single-flight pass: FIFO items, each sink sent only when ITS route is eligible
        (LIVE check immediately before admission). Returns the number of items delivered."""
        if self._draining or not self._open():          # lead R-G3 / R-G4: owner, before the seal
            return 0
        self._draining = True
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        delivered = 0
        sent = False
        try:
            self._ensure_loaded()
            self._check_durable_lag()
            if self._on_loop_or_unattached_owner():
                self._run_deferred()
                self._save_if_dirty()
            self._flush_notices()
            with self._lock:
                # no head-of-line poison: the least recently attempted item goes first
                # (FIFO among the untried), so one always-failing page never starves the route;
                # owed degraded notices (Test T-a) go first
                order = list(self._notice_items.values()) + sorted(self._items, key=lambda x: x.tried)
                rank = {id(x): i for i, x in enumerate(self._items)}       # admission order
            # a pass never ENDS on a superseded body: once a NEWER item of the same key was
            # acked on a sink in this pass, an older same-key retry on that sink waits for the
            # next pass, ONCE per item (still retried, nothing dropped, never starved)
            acked: dict[tuple[str, str], int] = {}
            for item in order:
                with self._lock:
                    if not self._live(item):
                        continue
                    droute, want_t = self._item_routes(item)
                    if droute is None and not want_t:
                        self._cause_on(DEGRADED_NO_SINK)
                        continue
                    k = item.event.key or ""
                    todo = []
                    for s, r in self._needs(item):
                        if not self._available(s, r):
                            self._cause_on(DEGRADED_NO_SINK)     # B11 Risk 1: owed, not sent
                            continue
                        if not self._eligible(r):
                            continue
                        if acked.get((k, s), -1) > rank.get(id(item), -1) and not item.deferred:
                            item.deferred = True
                            continue
                        todo.append((s, r))
                if todo:
                    need = sum(SLICES[s] for s, _ in todo) + CLEANUP_RESERVE_S
                    if sent and loop.time() - t0 + need > budget:
                        break                           # no room for its sinks + cleanup: next pass
                    for i, (sink, route) in enumerate(todo):
                        if not self._open():
                            break                       # lead R-G4: STOPPING fences every send
                        with self._lock:
                            if not self._eligible(route):
                                continue
                        later = sum(SLICES[s] for s, _ in todo[i + 1:])
                        left = budget - (loop.time() - t0) - CLEANUP_RESERVE_S - later
                        sent = True
                        await self._deliver_sink(item, sink, route, min(SLICES[sink], left))
                        self._save_if_dirty()                # each sink outcome persisted at once
                        if getattr(item, f"{sink}_done") is True:
                            acked[(k, sink)] = max(acked.get((k, sink), -1), rank.get(id(item), -1))
                with self._lock:
                    done = self._live(item) and self._finished(item)
                    if done:
                        self._retire(item)
                        delivered += 1
                if done:
                    self._save_if_dirty()
        finally:
            self._draining = False
            self._after_pass()
            if self._on_loop_or_unattached_owner():
                self._save_if_dirty()          # also on cancellation: persisted before propagating
        return delivered

    def _live(self, item: IncidentItem) -> bool:
        return any(x is item for x in self._items) or any(x is item for x in self._notice_items.values())

    def _retire(self, item: IncidentItem) -> None:
        for text, x in list(self._notice_items.items()):
            if x is item:                              # an owed notice: delivered
                del self._notice_items[text]
                self._notice_sent.add(text)
                self._dirty = True                     # B11 Risk 5: no longer owed on disk
                return
        self._items = [x for x in self._items if x is not item]
        self._dirty = True
        key = item.event.key or ""
        if item.identity is not None and not item.reloaded:
            self._acked[key] = item.identity
        if item.digest is not None:
            self._sent[key] = (item.digest, self._mono())

    def _after_pass(self) -> None:
        with self._lock:
            self._after_pass_locked()
        if self._inline_ok():
            self._run_deferred()                        # B11 Risk 4: queued under the mutex
        self._flush_notices()

    def _after_pass_locked(self) -> None:
        now = self._mono()
        if not any(self._item_routes(it) == (None, False) or self._unavailable(it) for it in self._items):
            self._cause_off(DEGRADED_NO_SINK)
        if not self._items:
            self._cause_off(DEGRADED_NOT_RUNNING)
        if len(self._items) < self.cap:
            self._cause_off(DEGRADED_FULL)
        needed = {r for it in self._items for _s, r in self._needs(it)}
        long_wait = any(self._blocked_until(r) - now > MAX_REEVAL_S and self._blocked_until(r) != math.inf
                        for r in needed)
        if long_wait:
            self._cause_on(DEGRADED_RATE)
        else:
            self._cause_off(DEGRADED_RATE)

    def _effective(self, item: IncidentItem, sink: str) -> AlertEvent:
        """The page as sent to this sink: the suppressed-raise count of an episode is stated."""
        n = item.suppressed.get(sink, 0)
        if n <= 0 or not item.reminder:
            return item.event
        from stock_agent.logging_setup import page_safe_text
        tail = f" ({n} identical raise{'s' if n != 1 else ''} since the last page.)"
        body = page_safe_text(item.event.body, MAX_PERSISTED_TEXT - len(tail)) + tail
        return dataclasses.replace(item.event, body=body)

    def _render(self, item: IncidentItem, sink: str) -> tuple[Any, Any]:
        ev = self._effective(item, sink)
        if sink == "discord":
            d = self.svc.discord
            content, mentions = d.build_critical_mention(ev.title) if ev.severity.value == "critical" \
                else (None, {"parse": []})
            return (content, mentions), self.svc._build_discord_embeds(ev, self.svc._clock())
        return None, self.svc._build_telegram_html(ev)

    @staticmethod
    def _fallback(sink: str) -> tuple[Any, Any]:
        from stock_agent.telegram_alerts import _escape_html
        if sink == "discord":
            return (None, {"parse": []}), [{"title": FALLBACK_TITLE, "description": FALLBACK_TEXT,
                                           "color": 0xE74C3C}]
        return None, f"<b>{_escape_html(FALLBACK_TITLE)}</b>\n{_escape_html(FALLBACK_TEXT)}"

    def _construct(self, sink: str, route: str, rendered: tuple[Any, Any]) -> Any:
        head, payload = rendered
        if sink == "discord":
            d = self.svc.discord
            ch_id = self._channel_id(route)
            content, mentions = head
            fn = getattr(d, "send_incident_payload", None)
            if not callable(fn):
                fn = d.send_payload_once
            return fn(ch_id, content=content, embeds=payload, allowed_mentions=mentions)
        tg = self.svc.telegram
        fn = getattr(tg, "send_incident_message", None)
        return fn(payload) if callable(fn) else tg.send_message(payload)

    async def _deliver_sink(self, item: IncidentItem, sink: str, route: str, slice_s: float) -> None:
        """M3: render, construct, send and record are fenced; any failure is a non-True outcome
        for THIS sink (its backoff) and never skips the other sink or a later page."""
        st = self._sink(route)
        self._try_seq += 1
        item.tried = self._try_seq
        try:
            rendered = self._render(item, sink)
        except Exception as e:  # noqa: BLE001 - the fixed fallback text, never a dropped page
            logger.error("Incident page %s could not be rendered for %s (%s); fallback text sent",
                         item.event.key, sink, type(e).__name__)
            rendered = self._fallback(sink)
        if not self._open():
            return                                      # lead R-G4: no send after STOPPING
        # lead R-G5: the destination's in-flight marker is saved BEFORE the transport admission;
        # a failed save still sends from memory (WRITE cause) and is reported
        with self._lock:
            st.marker, _at = self._rate_entry(UNRESOLVED_HOLD_S)
            st.marker_done = False
            self._dirty = True
        if self._save():
            self.marker_unsaved.discard(route)
        else:
            self.marker_unsaved.add(route)
            logger.error("Incident page sink %s: unresolved destination not recorded durably; sent from memory",
                         route)
        if not self._open():
            return                                      # STOPPING while saving: the marker stays
        try:
            coro = self._construct(sink, route, rendered)
        except Exception as e:  # noqa: BLE001
            logger.warning("Incident page sink %s could not start a send (%s)", sink, type(e).__name__)
            self._record(item, sink, st, None, "sink_construct")
            with self._lock:
                st.marker_done = True                   # nothing was handed to the transport
            return
        try:
            out, err = await self._send(coro, slice_s, st)
        except asyncio.CancelledError:
            self._record(item, sink, st, None, "cancelled")
            raise
        try:
            self._record(item, sink, st, out, err)
            if err not in ("sink_timeout", "sink_cancelled"):
                with self._lock:
                    st.marker_done = True               # outcome known: the next good save drops it
        except Exception as e:  # noqa: BLE001 - never an ack; this sink backs off
            logger.error("Incident page outcome not recorded (%s)", type(e).__name__)
            with self._lock:
                setattr(item, f"{sink}_done", False)
                self._fail(st, None, "record_failed")

    async def _send(self, coro: Any, slice_s: float, st: SinkState) -> tuple[Any, str | None]:
        """(raw result, error tag). M3: a REAL bound. At the deadline the child is cancelled
        and abandoned (never awaited) and the route quarantined until it really ends; a result
        is accepted only if the child finished no later than the deadline. A raise is a
        result; a cancellation of the drain itself abandons the child and propagates."""
        if not inspect.isawaitable(coro):
            return coro, None
        loop = asyncio.get_running_loop()
        budget = max(0.05, slice_s)
        deadline = loop.time() + budget
        child = asyncio.ensure_future(coro)
        finished: list[float] = []
        child.add_done_callback(lambda _f: finished.append(loop.time()))
        try:
            await asyncio.wait({child}, timeout=budget)
        except asyncio.CancelledError:
            self._quarantine(st, child)
            raise
        if not child.done() or not finished or finished[0] > deadline:
            self._quarantine(st, child)
            return None, "sink_timeout"
        if child.cancelled():
            return None, "sink_cancelled"
        e = child.exception()
        if e is not None:
            logger.warning("Incident page sink raised (%s)", type(e).__name__)
            return None, "sink_raised"
        return child.result(), None

    def _quarantine(self, st: SinkState, child: asyncio.Future[Any]) -> None:
        if child.done():
            return
        st.child = child

        def _ended(f: asyncio.Future[Any]) -> None:
            with self._lock:
                if st.child is f:
                    st.child = None
            self._poke()
        child.add_done_callback(_ended)
        self._abandon(child)

    @staticmethod
    def _typed(out: Any) -> tuple[bool, int | None, tuple[Any, ...], str | None, bool]:
        """(ok, status, stated retry-afters, scope, auth) of any sink result."""
        if out is True or out is False or out is None:
            return out is True, None, (), None, False
        ok = getattr(out, "ok", None) is True
        status = getattr(out, "status_code", None)
        stated = getattr(out, "retry_after", None)
        if not isinstance(stated, tuple):
            stated = (getattr(out, "retry_after_sec", None),)
        return ok, status, stated, getattr(out, "scope", None), getattr(out, "auth_error", False) is True

    def _record(self, item: IncidentItem, sink: str, st: SinkState, out: Any, err: str | None) -> None:
        with self._lock:
            ok, status, stated, scope, auth = self._typed(out) if err is None else (False, None, (), None, False)
            if ok:
                setattr(item, f"{sink}_done", True)
                item.done_at[sink] = self._mono()
                item.suppressed[sink] = 0
                st.attempts, st.next_at, st.last_error = 0, None, None
            else:
                item.last_error = err or f"{sink}_not_acked"
                self._fail(st, status, item.last_error, stated=stated, scope=scope, auth=auth)
            self._dirty = True                          # saved by the caller, outside the mutex

    def _fail(self, st: SinkState, status: int | None, why: str, *, stated: tuple[Any, ...] = (),
              scope: str | None = None, auth: bool = False) -> None:
        from stock_agent.send_outcome import SCOPE_GLOBAL
        st.attempts = min(st.attempts + 1, MAX_ATTEMPTS)
        st.last_error = why
        wait = backoff_s(st.attempts)
        if auth:
            wait = max(wait, AUTH_FLOOR_S)
        st.next_at = self._mono() + wait                # lead P2: backoff in memory only
        if status == 429:
            valid = [v for v in (valid_retry_after(x) for x in stated) if v is not None]
            if valid:                                   # never shorter than the longest stated wait
                ra = max(valid)
                target = st
                if scope == SCOPE_GLOBAL and st.route.startswith("discord:"):
                    target = self._sink(DISCORD_GLOBAL)
                rec, at = self._rate_entry(ra)
                if target.rate_at is None or at > target.rate_at:
                    target.rate_entry, target.rate_at = rec, at
