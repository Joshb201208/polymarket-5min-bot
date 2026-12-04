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

B12 (lead R-N1..R-N5): deletion first. ONE thread owns all state (the loop thread while a loop is
attached, else the constructing thread); any other thread only ``put_nowait``s into ONE bounded
hand-over queue and wakes the loop (a full queue / a refusal is a counter: no I/O, no log, no
mutex). The store is loaded once, inside ``claim_owner``; capacity refuses (never slices); a
rejected store is kept aside and reported as ``load_refused``. Each page is ONE record (its
episode included); each degraded cause has ONE fixed notice slot carried only by this path. The
route is the configured channel NAME; every record stores the route names and
ALERT_ROUTE_EPOCH it was admitted under and is HELD (never sent, never retired) on reload when
either differs; any Discord floor gates every Discord route. The send fence is ONE check in the
child, in the same synchronous step as the transport call. Lead R-N7 (B15): the owner snapshots
its route stamp ONCE at the claim and EVERY page this process admits carries that stamp. Route /
epoch changes are detected at process start only; an in-process mutation of routing settings is
unsupported and UNVERIFIED (the same class as a same-stamp retarget). A record whose stamp differs
(HELD) never absorbs a fresh raise: reloaded records never join an episode or match an identity
or ACK, and they are never re-stamped or retired.

The freeze (Risk on R-N3): a record's destination set (route + Telegram mirror) is fixed at
admission; the route NAME set covers which aliases resolve and whether Telegram is enabled. The
freeze covers PAGES only: an owed degraded notice is never stamped and goes to the routes of the
next process start by design. A changed channel id or chat under an unchanged name set and an unchanged
ALERT_ROUTE_EPOCH is NOT detected: that window is UNVERIFIED (bump the epoch on every destination
change). Rate floors are stored per route independently of the records and of the epoch: an
epoch change or an empty queue never shortens one, and a Discord floor whose route is no longer
configured gates every Discord route until it expires.
"""

from __future__ import annotations

import asyncio
import atexit
import dataclasses
import enum
import hashlib
import inspect
import json
import logging
import math
import os
import queue
import re
import stat
import sys
import threading
import time
import uuid
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:  # pragma: no cover
    from stock_agent.alerts import AlertEvent, AlertService

logger = logging.getLogger(__name__)

STORE_NAME = "alert_incidents.json"
STORE_VERSION = 4                       # B12 R-N3: items carry the route names + ALERT_ROUTE_EPOCH
STORE_VERSION_B11 = 3                   # read only: its records have no route stamp (held)
MAX_ROUTE_EPOCH = 9999                  # Security B12 (2): small, non-secret, under 5 digits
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
# per-sink deadline slices under the scheduler's alert flush budget (8 s)
DISCORD_SLICE_S = 3.0
TELEGRAM_SLICE_S = 3.0
CLEANUP_RESERVE_S = 1.0
PASS_BUDGET_S = DISCORD_SLICE_S + TELEGRAM_SLICE_S + CLEANUP_RESERVE_S
STOP_BOUND_S = CLEANUP_RESERVE_S        # M3: stop() never waits longer for the drain task
IDLE_WAKE_S = 5.0
SLICES = {"discord": DISCORD_SLICE_S, "telegram": TELEGRAM_SLICE_S}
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
DEGRADED_ROUTE = "incident route configuration changed"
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
# lead R-N3 (B12): sticky; the held records are never sent and never retired
DEGRADED_ROUTE_TEXT = ("The alert route names or ALERT_ROUTE_EPOCH changed while incident pages were pending; "
                       "those pages are held unresolved and were not sent. Check IBKR directly. Incident "
                       "delivery is degraded.")
DEGRADED_RESET_TEXT = ("An incident page episode could not be reset; its next page is sent in full. "
                       "Incident delivery is degraded.")
# the fixed, enumerated set of degraded causes; a cause with a text has ONE notice per episode
NOTICE_TEXT = {DEGRADED_FULL: DEGRADED_FULL_TEXT,
               DEGRADED_STORE: DEGRADED_STORE_TEXT, DEGRADED_WRITE: DEGRADED_WRITE_TEXT,
               DEGRADED_RATE: DEGRADED_RATE_TEXT, DEGRADED_UNSUPPORTED: DEGRADED_UNSUPPORTED_TEXT,
               DEGRADED_RESET: DEGRADED_RESET_TEXT, DEGRADED_REFUSED: DEGRADED_REFUSED_TEXT,
               DEGRADED_ROUTE: DEGRADED_ROUTE_TEXT}
# lead N7 / P3: the display priority (closed set; STORE is sticky for the process lifetime)
CAUSE_ORDER = (DEGRADED_NOT_OWNER, DEGRADED_STOPPED, DEGRADED_STORE, DEGRADED_ROUTE, DEGRADED_WRITE, DEGRADED_NOT_RUNNING,
               DEGRADED_NO_SINK, DEGRADED_FULL, DEGRADED_REFUSED, DEGRADED_UNSUPPORTED, DEGRADED_RESET,
               DEGRADED_RATE)
STICKY_CAUSES = frozenset({DEGRADED_STORE, DEGRADED_ROUTE, DEGRADED_REFUSED, DEGRADED_NOT_OWNER, DEGRADED_STOPPED})
# lead R-G4 (4): the local-only held receipts; refused under STOPPED they still emit the pinned
# local fallback sentence in scrubbed critical output
LOCAL_ONLY_KEYS = frozenset({"ibkr:all-writes-held", "ibkr:post-probe-held"})
DEGRADED_CAUSES = frozenset(CAUSE_ORDER)
# M3: the fixed page-safe text sent when a page cannot be rendered for a sink
FALLBACK_TITLE = "IBKR incident page"
# lead R-N2 (B12): the ONE fixed exit line (count only)
EXIT_LINE = ("IBKR incident pages refused or not admitted off the event loop and not in any stop report: {n}; "
             "not delivered. The durable all-writes latch is the safety; check IBKR directly.")
FALLBACK_TEXT = ("An IBKR incident page could not be formatted for this channel; see the server log. "
                 "Status or coverage unverified.")

_DOC_KEYS = frozenset({"version", "items", "sinks", "notices"})   # B11 Risk 5: owed notices
_ITEM_KEYS_B11 = frozenset({"id", "key", "severity", "title", "body", "channel_key", "telegram_mirror",
                            "discord_done", "telegram_done", "created_at", "page_digest", "identity", "required"})
_ITEM_KEYS = _ITEM_KEYS_B11 | {"route_names", "route_epoch"}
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


def _stamp_from(names: Any, epoch: Any) -> tuple[tuple[str, ...], int] | None:
    """Lead R-N3: a record's route stamp (sorted unique route names + ALERT_ROUTE_EPOCH); None
    for exactly (None, None): an unstamped record, persisted as such and held on every reload."""
    if names is None and epoch is None:
        return None
    if type(names) is not list or len(names) > MAX_SINKS or names != sorted(set(names)) \
            or any(type(n) is not str or not _ROUTE_RE.fullmatch(n) for n in names) \
            or type(epoch) is not int or not -1 <= epoch <= MAX_ROUTE_EPOCH:
        raise _Unsafe("route stamp")
    return tuple(names), epoch


def page_digest(key: str, sev: str, title: str, body: str) -> str:
    return hashlib.sha256(json.dumps([key, sev, title, body]).encode("utf-8")).hexdigest()


@dataclass(eq=False)
class IncidentItem:
    """ONE bounded record per page (B12): delivery state, the required destination set and the
    reminder episode all live here; nothing about a page is kept anywhere else."""
    event: AlertEvent
    route: str = "risk"                          # the effective channel key
    identity: str | None = None                  # typed evidence identity (None = untyped)
    digest: str | None = None                    # the page as enqueued
    reloaded: bool = False
    telegram_mirror: bool | None = None          # lead N4a: explicit routing control (None = default)
    # B11 Risk 1: the REQUIRED destination set (Discord route or None, Telegram wanted), fixed
    # at admission and persisted; None = no destination was configured (owed, never retired).
    required: tuple[str | None, bool] | None = None
    # lead R-N3 (B12): the configured route NAMES and ALERT_ROUTE_EPOCH at admission (None = a
    # pre-B12 record: unknown). A mismatch on reload HOLDS the record (never sent, never retired)
    stamp: tuple[tuple[str, ...], int] | None = None
    held: bool = False
    discord_done: bool = False                   # exactly True only
    telegram_done: bool = False                  # exactly True only
    done_at: dict[str, float] = field(default_factory=dict)
    suppressed: dict[str, int] = field(default_factory=dict)   # raises since the sink's last page
    reminder: bool = False                       # an M4b/M4d episode item
    durable: bool = False                        # lead N5b: on disk (set only after the save)
    last_error: str | None = None
    tried: int = -1                              # in-process attempt order (never persisted)
    deferred: bool = False                       # once deferred behind a newer same-key ack
    ep_tag: str | None = None                    # M4b: the episode's routing tag (in process)
    last_raise: float = 0.0                      # M4b: the episode's last raise (monotonic)
    suppressed_total: int = 0
    notice: str | None = None                    # the cause of a fixed degraded-notice slot


@dataclass(eq=False)
class SinkState:
    route: str
    attempts: int = 0                            # lead P2: in memory only
    next_at: float | None = None                 # monotonic; backoff (in memory only)
    rate_at: float | None = None                 # monotonic; a valid explicit Retry-After
    rate_entry: dict[str, Any] | None = None     # lead N3: the persisted entry (exact schema)
    child: asyncio.Future[Any] | None = None     # an abandoned send still running: quarantined
    last_error: str | None = None
    # lead R-G5 (B11): the in-flight marker (a provisional UNRESOLVED_HOLD_S rate entry) saved
    # BEFORE the transport admission; ``marker_done`` = its outcome is recorded (the marker is
    # dropped only by the successful save that persists that outcome)
    marker: dict[str, Any] | None = None
    marker_done: bool = False


def in_reminder_inventory(key: str, ident: str | None) -> bool:
    """Lead M4c-A / M4d (1): the closed inventory: the scheduler keys, ``probe-stop:state`` and
    ``probe-stop:<ref>`` ONLY while its identity is None (typed = exact identity only)."""
    return key in REMINDER_KEYS or (ident is None and key.startswith(REMINDER_UNTYPED_PREFIX))


OPEN, STOPPING, SEALED = "open", "stopping", "sealed"
_INSTANCES: weakref.WeakSet[IncidentDelivery] = weakref.WeakSet()


def _exit_line() -> None:
    """Lead R-N2 (B12): at interpreter exit (main thread, outside any order fence) ONE fixed-text
    line with the count of family pages refused or left un-admitted off the owner thread and not
    covered by a stop report. A hard kill prints nothing: the durable latch is the safety."""
    try:
        n, local = 0, False
        for inst in list(_INSTANCES):
            n += inst._silent + (inst._q.qsize() if inst._is_owner else 0)
            local = local or inst._silent_local
        if n:
            from stock_agent.probe_policy import LATCH_UNVERIFIED_TEXT
            sys.stderr.write(EXIT_LINE.format(n=n) + (f" {LATCH_UNVERIFIED_TEXT}" if local else "") + "\n")
    except Exception:  # noqa: BLE001 - exit only
        pass


atexit.register(_exit_line)


class _Fenced(Exception):
    """The child found delivery no longer OPEN at its transport admission: nothing was sent."""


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
        self._acked: dict[str, str] = {}                      # key -> typed identity delivered
        self._episodes: dict[str, IncidentItem] = {}          # key -> its record (an index only)
        # lead R-N1 item 5 (B12): the ONE bounded hand-over from any other thread; a worker only
        # put_nowait()s and wakes the loop. Never logs, never saves, never takes a page mutex.
        self._q: queue.Queue[tuple[Any, ...]] = queue.Queue(maxsize=MAX_ITEMS)
        # counters + the OPEN check-and-put of a hand-over (and the OPEN -> STOPPING step), so an
        # accepted entry is always seen by the final ingest; never held across I/O or a callback
        self._count_lock = threading.Lock()
        self._handover_full = False
        # lead on Test 7 (B13): a reset refused at the hand-over (set under _count_lock): the owner's
        # next ingest clears EVERY episode (a duplicate page, never a suppressed one)
        self._reset_lost = False
        self._claim_stamp: tuple[tuple[str, ...], int] | None = None
        self._dirty = False
        self._saving = False
        self._draining = False
        self._owner = threading.get_ident()                   # the constructing thread
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: int | None = None
        self._task: asyncio.Task[None] | None = None
        self._wake: asyncio.Event | None = None
        self._orphans: set[asyncio.Future[Any]] = set()
        self._causes: set[str] = set()
        # lead R-N1 item 3 (B12): ONE fixed notice slot per cause (outside the cap, never
        # refused), carried only by this path and kept (and stored) until an exactly-True ack
        self._notices: dict[str, IncidentItem] = {}
        self._noticed: set[str] = set()                       # delivered in this episode of the cause
        self._try_seq = 0
        # lead R-G3 (B11): explicit owner flag (default False), claimed at exactly two sites
        self._is_owner = False
        self._route_overflow = False
        self._loaded = False                                  # lead R-N8 (1): no save before a completed load
        self._owed: set[str] = set()                          # R-N9 (2): owed notices not built yet
        self._store_blocked = False                           # a rejected store could not be moved aside
        # lead R-G4 (B11): OPEN -> STOPPING -> SEALED, one way
        self._state = OPEN
        self._final_saving = False                           # the ONE owned final-save path
        self._sealing: asyncio.Future[dict[str, Any]] | None = None   # risk on B12 (2): the ONE seal
        self.refused: dict[str, int] = {DEGRADED_NOT_OWNER: 0, DEGRADED_STOPPED: 0, DEGRADED_FULL: 0,
                                        DEGRADED_REFUSED: 0}
        self._silent = 0                                     # off-thread refusals not yet reported
        self._silent_local = False
        self.load_refused = False                            # the store on disk was rejected (count unknown)
        self.marker_unsaved: set[str] = set()                # routes sent with no durable marker
        self.stop_report: dict[str, Any] | None = None
        self.last_save_ok: bool | None = None
        _INSTANCES.add(self)

    # ------------------------------------------------------------------ owner / seal
    def claim_owner(self) -> None:
        """Lead R-G3: called ONLY by the bot scheduler and the operator's connecting verbs, each
        under the exclusive agent.lock (a test pins the two call sites). Lead R-N1 item 2
        (B12): the store is loaded HERE, synchronously, inside the claim; nothing loads lazily."""
        if self._is_owner:
            return
        now = self._mono()                              # lead R-N10: the ONE clock read; raises NOT owner
        try:                                            # lead R-N7: the ONE snapshot of the route stamp
            stamp = self._stamp_now()
        except Exception as e:  # noqa: BLE001 - None: every loaded page held, every new one refused
            stamp = None
            logger.error("Incident page delivery: alert routes unreadable at the owner claim (%s)", type(e).__name__)
        # security S1: after the snapshot the route names come ONLY from the claim stamp. Security S2
        # (iii) / R-N8 (3): an UNKNOWN stamp, or (lead R-N4) more routes than the closed sink set can
        # persist: every page refused. Security on B15 (B): both flags set under the hand-over lock
        refuse = stamp is None or sum(1 for n in stamp[0] if n.startswith("discord:")) > MAX_SINKS - 2
        with self._count_lock:
            self._claim_stamp, self._route_overflow, self._is_owner = stamp, refuse, True
        if refuse:
            logger.error("Incident page delivery: the alert route stamp is unknown or more than %d Discord alert "
                         "routes are configured; every incident page is refused", MAX_SINKS - 2)
        self._load(now)                                 # lead R-N8: owner, stamp, LOAD, then causes
        self._loaded = True                             # R-N9 / R-N10: _load never raises (no clock; causes total)
        if self._route_overflow:
            self._cause_on(DEGRADED_REFUSED)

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
        if not self._is_owner or self._store_blocked:
            return False
        return self._state == OPEN or (self._state == STOPPING and self._final_saving)

    def _count(self, cause: str, *, silent: bool, local: bool = False) -> None:
        with self._count_lock:
            self.refused[cause] = self.refused.get(cause, 0) + 1
            if silent:
                self._silent += 1
                self._silent_local = self._silent_local or local

    def _refuse(self, cause: str, key: str) -> Admission:
        """Lead R-G3 / R-G4: a family page this instance may not take, on the owner thread: an
        error log with the scrubbed key, a counter and a sticky cause; never silent."""
        from stock_agent.probe_policy import LATCH_UNVERIFIED_TEXT
        self._count(cause, silent=False)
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
        return list(self._items)

    @items.setter
    def items(self, value: list[IncidentItem]) -> None:
        self._items = list(value)

    @property
    def sinks(self) -> dict[str, SinkState]:
        return self._sinks_state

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
        items = list(self._items)
        return {"pending": len(items) + self._q.qsize(), "not_durable": sum(1 for it in items if not it.durable),
                "degraded": self.degraded}

    # ------------------------------------------------------------------ threads
    def _attached(self) -> bool:
        loop = self._loop
        return loop is not None and self._thread is not None and loop.is_running() and not loop.is_closed()

    def _on_loop(self) -> bool:
        return self._attached() and threading.get_ident() == self._thread

    def _here(self) -> bool:
        """The ONE thread that owns this instance's state: the loop thread while a loop is
        attached, else the constructing thread. Every other thread only hands over."""
        if self._attached():
            return threading.get_ident() == self._thread
        return threading.get_ident() == self._owner

    def _wake_loop(self) -> None:
        loop = self._loop
        if loop is None:
            return                                      # start / a scoped pass / stop ingests it
        try:
            loop.call_soon_threadsafe(self._on_handover)
        except RuntimeError:                            # closing: the final ingest or the exit line
            pass

    def _on_handover(self) -> None:
        if not self._here() or self._state != OPEN:
            return                                      # STOPPING: the final ingest admits them
        self._ingest()
        self._save_if_dirty()
        self._poke()

    def _handover(self, entry: tuple[Any, ...], key: Any) -> Admission:
        """Lead R-N1 item 5 / R-N2 (B12): any thread but the owner's. NO I/O of any kind: a
        refusal is a counter (reported by the stop report, or the one exit line)."""
        cause: str | None = None
        with self._count_lock:                          # atomic with stop()'s OPEN -> STOPPING step
            if not self._is_owner:
                cause = DEGRADED_NOT_OWNER
            elif self._state != OPEN:
                cause = DEGRADED_STOPPED
            elif entry[0] == "page" and self._route_overflow:   # security on B15 (B): never told QUEUED
                cause = DEGRADED_REFUSED
            elif entry[0] == "page" and len(self._items) + self._q.qsize() >= self.cap:
                cause = DEGRADED_FULL
            else:
                try:
                    self._q.put_nowait(entry)
                except queue.Full:
                    cause = DEGRADED_FULL
            if cause is not None:                       # both flags under the lock the ingest swaps
                self._reset_lost |= entry[0] != "page"
                self._handover_full |= cause == DEGRADED_FULL
        if cause is not None:
            if entry[0] == "page":
                self._count(cause, silent=True, local=cause == DEGRADED_STOPPED and key in LOCAL_ONLY_KEYS)
            if entry[0] != "page" or cause == DEGRADED_FULL:   # (or a reset that could not be handed over)
                self._wake_loop()
            return Admission.REFUSED
        self._wake_loop()
        return Admission.QUEUED_NOT_DURABLE

    def _ingest(self, *, final: bool = False) -> int:
        """Owner thread: every handed-over entry, in call order (``final``: the entries
        accepted while OPEN are admitted during the seal)."""
        n = 0
        while True:
            with self._count_lock:                      # Test on B13 (5): the flags swap only AFTER the
                try:                                    # last entry (atomic with a hand-over's put)
                    entry = self._q.get_nowait()
                except queue.Empty:
                    hf, rl, self._handover_full, self._reset_lost = self._handover_full, self._reset_lost, False, False
                    break
            n += 1
            try:
                if entry[0] == "page":
                    self._admit_now(*entry[1:], save=False, final=final)   # risk on B15 (2): it counts
                elif entry[0] == "reset":
                    self._episodes.pop(entry[1], None)
                else:
                    self.reset_failed(entry[1])
            except Exception:  # noqa: BLE001 - one bad entry never stops the rest; a page is counted
                logger.exception("incident hand-over entry failed")
                if entry[0] == "page":
                    self._count(DEGRADED_REFUSED, silent=False)
        if rl:                                          # Test 7: which key is unknown: every episode
            self._episodes.clear()
        for cause in [DEGRADED_FULL] * hf + [DEGRADED_RESET] * rl:
            self._cause_on(cause)                       # risk on B13 (3): after the queue; total (R-N9)
        return n

    # ------------------------------------------------------------------ causes
    def _cause_on(self, cause: str) -> None:
        """Lead R-N9 (2): TOTAL by construction: the cause is recorded and logged first; the
        notice build is inside the ONE guard (``_owe``)."""
        new = cause not in self._causes
        self._causes.add(cause)
        if new:
            logger.error("Incident page delivery degraded: %s", cause)
        if cause in NOTICE_TEXT and cause not in self._notices and cause not in self._noticed:
            self._owe(cause)
            self._dirty = True                          # B11 Risk 5: an owed notice is persisted

    def _owe(self, cause: str) -> None:
        """Lead R-N9 (2): THE guard: a notice that cannot be built stays owed BY CAUSE NAME
        (persisted in the owed list) and is rebuilt on a later worker pass. Never raises."""
        try:
            self._notices[cause] = self._notice_item(cause)
            self._owed.discard(cause)
        except Exception as e:  # noqa: BLE001 - the debt is kept, never lost
            if cause not in self._owed:
                logger.error("Incident degraded notice not built yet (%s); still owed", type(e).__name__)
            self._owed.add(cause)

    def _cause_off(self, cause: str) -> None:
        if cause in STICKY_CAUSES:
            return                                   # lead N7 / B11 Risk 4: sticky for the process lifetime
        had = cause in self._causes
        self._causes.discard(cause)
        # Test T-a: a notice already owed stays owed until delivered; the next episode of the
        # cause notifies again
        self._noticed.discard(cause)
        if had:
            logger.warning("Incident page delivery no longer degraded: %s", cause)

    def _notice_item(self, cause: str) -> IncidentItem:
        from stock_agent.alerts import AlertEvent, Severity
        text = NOTICE_TEXT[cause]
        key = f"{DEGRADED_NOTICE_KEY}:{hashlib.sha256(text.encode()).hexdigest()[:8]}"
        ev = AlertEvent(event_id=f"alrt-{uuid.uuid4().hex[:16]}", created_at=self.svc._clock(),
                        severity=Severity.CRITICAL, title=DEGRADED_NOTICE_TITLE, body=text, key=key)
        req = self._routes(Severity.CRITICAL, "risk", None)
        return IncidentItem(event=ev, required=None if req == (None, False) else req, notice=cause)

    # ------------------------------------------------------------------ episodes
    def reset_episode(self, key: str) -> None:
        """M4c / M4d: the producer observed its condition clear: that key's episode ends now
        (in call order with raises; a key without an episode is a no-op)."""
        if not self._here():
            self._handover(("reset", key), key)
            return
        self._episodes.pop(key, None)

    def reset_failed(self, key: str) -> None:
        """M4c (ii): a reset that could not be applied is never silent: the episode is broken
        (the next raise pages in full) and a fixed degraded cause is set."""
        if not self._here():
            self._handover(("reset_failed", key), key)
            return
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
        """Queue without network I/O (lead N5b). On the owner thread: validation, capacity, the
        episode / identity decision and the admission, then (on the loop) the atomic save before
        returning (STORED only after it). From any other thread: the bounded hand-over only."""
        if not self._here():
            return self._handover(("page", sev, title, body, key, incident, channel_key, mirror, dropped), key)
        return self._admit_now(sev, title, body, key, incident, channel_key, mirror, dropped)

    def _admit_now(self, sev: Any, title: str, body: str, key: str, incident: Any, channel_key: str | None,
                   mirror: bool | None, dropped: dict[str, int] | None, *, save: bool = True,
                   final: bool = False) -> Admission:
        from stock_agent.alerts import AlertEvent, Severity
        key = safe_log_key(key)                         # security S3: scrubbed before any log
        if not self._is_owner:                          # lead R-G3: never the store, never a send
            return self._refuse(DEGRADED_NOT_OWNER, key)
        if self._state != OPEN and not (final and self._state == STOPPING):
            return self._refuse(DEGRADED_STOPPED, key)
        if self._route_overflow:                        # R-N4 / security S2 (iii): counted, seal unclean
            return self._refuse(DEGRADED_REFUSED, key)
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
            req = self._routes(sev, route, mirror)      # lead R-N11: unreadable is NOT empty: refused
        except Exception as e:  # noqa: BLE001 - security: an unreadable route logs its type name only
            logger.error("Incident page %s refused by the store rules (%s)", key,
                         e if isinstance(e, _Unsafe) else type(e).__name__)
            self._cause_on(DEGRADED_REFUSED)               # B11 Risk 4: never called FULL
            self._count(DEGRADED_REFUSED, silent=False)
            return Admission.REFUSED
        rtag = _required_tag(route, req, mirror)
        ident = incident_identity(sev_v, title, body, key, incident, rtag)
        digest = page_digest(key, sev_v, title, body)
        now = self._mono()
        journal: list[Any] = []
        decided, rules, item = self._decide(key, sev, title, body, route, ident, digest, now, journal, rtag)
        if decided is None:
            event = AlertEvent(event_id=f"alrt-{uuid.uuid4().hex[:16]}", created_at=self.svc._clock(),
                               severity=sev, title=title, body=body, key=key, channel_key=route)
            item = IncidentItem(event=event, route=route, identity=ident, digest=digest,
                                telegram_mirror=mirror, reminder=in_reminder_inventory(key, ident),
                                required=None if req == (None, False) else req, stamp=self._claim_stamp,
                                ep_tag=rtag, last_raise=now)
            if item.reminder:
                self._episodes[key] = item
            decided, rules = self._admit(item, journal)
        if decided is Admission.REFUSED:                # risk on B15 (2): every refusal counted ONCE
            self._cause_on(DEGRADED_REFUSED if rules else DEGRADED_FULL)
            self._count(DEGRADED_REFUSED if rules else DEGRADED_FULL, silent=False)
        if dropped and decided is not Admission.REFUSED:
            self._cause_on(DEGRADED_UNSUPPORTED)
        for ev in journal:
            self._journal(ev)
        if decided is Admission.SUPPRESSED or not decided or item is None:
            return decided
        if not self._attached():
            self._cause_on(DEGRADED_NOT_RUNNING)
        if save and self._on_loop():
            self._save()                                # N5b (3): STORED only after the save
            decided = Admission.STORED if item.durable else Admission.QUEUED_NOT_DURABLE
        else:
            decided = Admission.QUEUED_NOT_DURABLE      # N5b (4): start / a scoped pass / stop saves it
        self._poke()
        return decided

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
                digest: str, now: float, journal: list[Any],
                rtag: str) -> tuple[Admission | None, bool, IncidentItem | None]:
        """(admission, refused by the store rules, item); None = a new item. M4b/M4d episode
        model for the inventory; exact typed identity for the rest; untyped pages outside the
        inventory are always new items."""
        if not in_reminder_inventory(key, ident):
            if self._episodes.pop(key, None) is not None:       # M4d (2): identity-state change
                logger.info("Incident page %s: identity state changed; episode broken", key)
            if ident is None:
                return None, False, None
            if self._acked.get(key) == ident or any(
                    it.identity == ident and not it.reloaded for it in self._items):
                journal.append(self._sup_event(key, sev, title, body, route))
                return Admission.SUPPRESSED, False, None
            return None, False, None
        it = self._episodes.get(key)
        if it is None or it.digest != digest or it.ep_tag != rtag or now - it.last_raise > EPISODE_GAP_S:
            self._episodes.pop(key, None)
            return None, False, None
        it.last_raise = now
        remind = float(self.svc.critical_remind_sec)
        due: list[str] = []
        for s in SINKS:
            it.suppressed[s] = it.suppressed.get(s, 0) + 1
            if getattr(it, f"{s}_done") is True and now - it.done_at.get(s, now) >= remind:
                due.append(s)
        for s in due:
            setattr(it, f"{s}_done", False)          # the reminder for that sink
        if not self._pending(it) and self._needs(it):
            return (*self._admit(it, journal), it)     # a reminder / a retry; R-N9 (1): REFUSED as is
        it.suppressed_total += 1
        logger.info("Incident page %s: identical raise attached to its episode (%d so far)", key,
                    it.suppressed_total)
        journal.append(self._sup_event(key, sev, title, body, route))
        return Admission.SUPPRESSED, False, None

    def _sup_event(self, key: str, sev: Any, title: str, body: str, route: str) -> Any:
        from stock_agent.alerts import AlertEvent
        ev = AlertEvent(event_id=f"alrt-{uuid.uuid4().hex[:16]}", created_at=self.svc._clock(), severity=sev,
                        title=title, body=body, key=key, channel_key=route)
        return ("suppressed", ev)

    def _admit(self, item: IncidentItem, journal: list[Any]) -> tuple[Admission, bool]:
        """(admission, refused by the store rules). Lead R-N1 item 2: at capacity REFUSED,
        never an eviction or a slice."""
        if self._pending(item):
            return Admission.QUEUED_NOT_DURABLE, False
        rules = len(self._items) < self.cap and not self._fits(item)   # B11 Risk 4: its own cause
        if len(self._items) >= self.cap or rules:
            if self._episodes.get(item.event.key or "") is item:
                self._episodes.pop(item.event.key or "", None)
            return Admission.REFUSED, rules
        item.durable = False
        self._items.append(item)
        self._dirty = True
        journal.append(item.event)
        return Admission.QUEUED_NOT_DURABLE, False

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
        wake = self._wake
        if wake is not None and self._on_loop():
            wake.set()

    # ------------------------------------------------------------------ persistence
    def _rate_entry(self, wait: float, now: float | None = None,
                    at: str | None = None) -> tuple[dict[str, Any], float]:
        """Lead N3: the exact per-sink entry for a valid Retry-After of ``wait`` seconds. The
        runtime 429 path reads its own clocks; lead R-N12 (1): the restore passes the claim's ONE
        instant ``now`` and the persisted audit ``at`` (no clock read: the in-memory floor and
        the persisted deadline come from the same instant)."""
        now = self._mono() if now is None else now
        dl = int(round(now * 1e9)) + int(round(wait * 1e9))
        if not 0 <= dl <= 10 ** 18:
            dl = 0                                      # out of range: restored as the FULL wait
        entry = {"boot_id": self._boot_w, "mono_deadline_ns": dl, "wait_s": float(wait),
                 "not_before_at": at if at is not None else _iso(self.svc._clock() + timedelta(seconds=float(wait)))}
        return entry, now + wait

    def _restore_rate(self, entry: dict[str, Any], now_mono: float) -> tuple[dict[str, Any], float]:
        """Lead N3 / M5: same boot and deadline - now <= wait + 1 s -> the remaining time by
        monotonic (0 once the deadline has passed: test 1, B11); anything else (reboot, boot id unknown / mismatched, inconsistent) -> the
        FULL original wait from the claim instant (never early; not_before_at is audit only and
        carried forward unchanged). Lead R-N12 (1): reads NO clock."""
        wait = float(entry["wait_s"])
        now_ns = int(round(now_mono * 1e9))
        left_ns = entry["mono_deadline_ns"] - now_ns
        if isinstance(self._boot, str) and entry["boot_id"] == self._boot and entry["mono_deadline_ns"] > 0 \
                and left_ns <= round((wait + 1.0) * 1e9):
            # test 1 (B11): same boot, a deadline already passed -> no wait left (never the full
            # wait again); a future one -> exactly the remainder (never early)
            return entry, now_mono + max(0, left_ns) / 1e9
        return self._rate_entry(wait, now_mono, entry["not_before_at"])

    def _route_names(self) -> tuple[str, ...]:
        """Lead R-N3: the configured route NAMES (aliases only: never an id or a derivative)."""
        d = self.svc.discord
        chans = getattr(d, "channels", {}) or {}
        names = [f"discord:{k}" for k, v in chans.items()
                 if getattr(d, "token", None) and str(v or "") and valid_channel_key(str(k))]
        if getattr(self.svc.telegram, "enabled", False):
            names.append(TELEGRAM_ROUTE)
        return tuple(sorted(names))

    def _stamp_now(self) -> tuple[tuple[str, ...], int] | None:
        """R-N8 (3): an invalid ALERT_ROUTE_EPOCH is UNKNOWN (None), never a matchable value."""
        ep = getattr(getattr(self.svc, "config", None), "ALERT_ROUTE_EPOCH", 0)
        return (self._route_names(), ep) if type(ep) is int and 0 <= ep <= MAX_ROUTE_EPOCH else None

    def _item_doc(self, it: IncidentItem) -> dict[str, Any]:
        stamp = it.stamp
        return {"id": it.event.event_id, "key": it.event.key, "severity": it.event.severity.value,
                "title": it.event.title, "body": it.event.body, "channel_key": it.route,
                "telegram_mirror": it.telegram_mirror,
                "discord_done": it.discord_done is True, "telegram_done": it.telegram_done is True,
                "created_at": _iso(it.event.created_at),
                "page_digest": page_digest(it.event.key or "", it.event.severity.value, it.event.title,
                                           it.event.body),
                "identity": it.identity,
                "required": None if it.required is None else [it.required[0], it.required[1] is True],
                "route_names": None if stamp is None else list(stamp[0]),
                "route_epoch": None if stamp is None else stamp[1]}

    def _sink_docs(self) -> dict[str, Any]:
        """Each route's persisted wait: a real floor still running and / or the in-flight marker
        whose outcome is not yet durable, MERGED (the later deadline and the longer wait), so
        the provisional hold never shortens a real floor (Risk on R-G5 (1)). Lead R-N4: the
        routes are bounded at config (never silently dropped here)."""
        now = self._mono()
        out: dict[str, Any] = {}
        for r in sorted(self._sinks_state):
            st = self._sinks_state[r]
            if not _ROUTE_RE.fullmatch(r):
                raise _Unsafe("route name")
            entries = []
            if st.rate_at is not None and st.rate_at > now and st.rate_entry is not None:
                entries.append(st.rate_entry)
            if st.marker is not None and not st.marker_done:
                entries.append(st.marker)
            if entries:
                out[r] = _merge_entries(entries)
        if len(out) > MAX_SINKS:
            raise _Unsafe("more sink entries than the store holds")
        return out

    def _notice_docs(self) -> list[str]:
        """B11 Risk 5: the causes whose ONE notice is still owed, in CAUSE_ORDER."""
        return [c for c in CAUSE_ORDER if c in self._notices or c in self._owed]

    @staticmethod
    def _encode_docs(items: list[dict[str, Any]], sinks: dict[str, Any], notices: list[str] | None = None) -> bytes:
        return json.dumps({"version": STORE_VERSION, "items": items, "sinks": sinks, "notices": notices or []},
                          allow_nan=False).encode("utf-8")

    def _read_disk(self, now: float) -> tuple[Any, BaseException | None]:
        """Security B9 Part 3: O_NOFOLLOW|O_NONBLOCK, fstat regular / one link / owner / mode /
        size, strict parse at the claim's ONE monotonic instant ``now`` (lead R-N10: no clock read
        here). Returns (parsed or None when missing, error). A rejected file is moved aside
        (never silently destroyed)."""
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
            result: tuple[Any, BaseException | None] = (self._parse(raw, now), None)
        except Exception as e:  # noqa: BLE001
            result = (None, e)
        try:                                            # lead R-N12 (2): closed ONCE, after the result
            os.close(fd)
        except Exception as e:  # noqa: BLE001 - a close fault changes nothing
            logger.error("Incident page store: closing the read descriptor failed (%s)", type(e).__name__)
        if result[1] is not None:
            self._move_aside()
        return result

    def _move_aside(self) -> None:
        """Kept for the operator, never silently destroyed: if it cannot be moved aside, nothing
        replaces it (every save then fails visibly)."""
        try:
            if stat.S_ISREG(os.lstat(self.path).st_mode):
                os.replace(self.path, self.path.with_name(self.path.name + ".rejected"))
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001
            self._store_blocked = True

    def _load(self, now: float) -> None:
        """Lead R-N1 item 2 (B12): the ONE load, inside the owner claim. A rejected store is
        moved aside and reported as ``load_refused`` (its count unknown); a valid one above the
        cap is rejected by the parser (never sliced). Items whose configured sinks are all done
        are retired (no ack is minted); a record whose route stamp differs is HELD (R-N3)."""
        parsed, err = self._read_disk(now)            # lead R-N10: the claim's ONE clock instant
        if err is not None:
            self.load_refused = True
            logger.error("Incident page store rejected (%s); kept aside as %s.rejected; its pending incident "
                         "pages (count unknown) were not loaded", type(err).__name__, self.path.name)
            self._cause_on(DEGRADED_STORE)
            return
        if parsed is None:
            return
        items, sinks, problems, notices = parsed
        for cause in [c for c in notices if c not in self._notices]:   # B11 Risk 5: owed; never replaced
            self._owe(cause)                            # lead R-N9 (2): the same guarded build
        if problems:
            self._sink_problems(problems)
        stamp = self._claim_stamp
        names = set(() if stamp is None else stamp[0])
        folded = 0
        for route in sorted(sinks):
            st = sinks[route]
            if route.startswith("discord:") and route not in names:
                # lead R-N4: a floor on a route no longer configured still gates every Discord
                # route: kept under the global route
                folded += 1
                route = st.route = DISCORD_GLOBAL
            g = self._sinks_state.setdefault(route, st)
            live = [x for x in (g, st) if g is not st and x.rate_at is not None and x.rate_at > now
                    and x.rate_entry is not None]
            if live:
                # risk on B12 (5): MERGED (the later deadline AND the longer full wait), never one
                g.rate_entry, g.rate_at = _merge_entries([x.rate_entry for x in live]), max(x.rate_at for x in live)
        if folded:                                      # never sliced: every floor still gates
            logger.warning("Incident store: %d Discord rate floor(s) of routes not configured now gate every "
                           "Discord route", folded)
        kept = []
        for it in items:
            it.durable = True
            if self._finished(it):
                continue
            it.held = stamp is None or it.stamp is None or it.stamp != stamp   # two unknowns never match
            kept.append(it)
        self._items = kept
        if len(kept) != len(items):
            logger.warning("Incident store: %d fully delivered item(s) retired on load (no new ack)",
                           len(items) - len(kept))
            self._dirty = True
        held = sum(1 for it in kept if it.held)
        if held:
            logger.error("Incident store: %d pending incident page(s) HELD unresolved: the alert route names or "
                         "ALERT_ROUTE_EPOCH changed since they were queued; not sent", held)
            self._cause_on(DEGRADED_ROUTE)

    def _sink_problems(self, problems: dict[str, int]) -> None:
        if problems.get("ignored"):
            logger.error("Incident store: %d unknown sink entr%s ignored", problems["ignored"],
                         "y" if problems["ignored"] == 1 else "ies")
        if problems.get("malformed"):
            logger.error("Incident store: %d malformed sink entr%s ignored", problems["malformed"],
                         "y" if problems["malformed"] == 1 else "ies")
            self._cause_on(DEGRADED_STORE)

    def _parse(self, raw: bytes, now_mono: float, *,
               dry_run: bool = False) -> tuple[list[IncidentItem], dict[str, SinkState], dict[str, int], list[str]]:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dup_keys, parse_constant=_no_nan)
        if type(doc) is not dict or set(doc) != _DOC_KEYS \
                or type(doc["version"]) is not int or doc["version"] not in (STORE_VERSION, STORE_VERSION_B11) \
                or type(doc["items"]) is not list or len(doc["items"]) > MAX_ITEMS:
            raise _Unsafe("shape")
        seen: set[str] = set()
        items = [self._item_from(d, seen, dry_run=dry_run, version=doc["version"]) for d in doc["items"]]
        problems = {"ignored": 0, "malformed": 0}
        sinks: dict[str, SinkState] = {}
        sd_all = doc.get("sinks", {})
        if type(sd_all) is not dict:
            problems["malformed"] += 1                  # lead P1b: the STORE cause, items kept
            sd_all = {}
        for route in sorted(sd_all):                    # lead P1b: deterministic order
            sd = sd_all[route]
            if not _ROUTE_RE.fullmatch(route):          # never a name this writer produces
                problems["ignored"] += 1
                continue
            if sd is None:
                continue
            if not self._entry_ok(sd):
                problems["malformed"] += 1
                continue
            stt = SinkState(route=route)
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

    def _item_from(self, d: Any, seen: set[str], *, dry_run: bool = False,
                   version: int = STORE_VERSION) -> IncidentItem:
        from stock_agent.alerts import AlertEvent, Severity
        from stock_agent.logging_setup import PAGE_WITHHELD, page_safe_text
        keys = _ITEM_KEYS if version == STORE_VERSION else _ITEM_KEYS_B11
        if type(d) is not dict or set(d) != keys:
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
        stamp = _stamp_from(d.get("route_names"), d.get("route_epoch")) if version == STORE_VERSION else None
        if dry_run:
            return IncidentItem(event=None)  # type: ignore[arg-type]
        title = page_safe_text(title, MAX_TITLE).replace("\n", " ").strip() or PAGE_WITHHELD
        body = page_safe_text(body, LOAD_RESANITISE_LIMIT) or PAGE_WITHHELD
        sev = Severity(d["severity"])
        ev = AlertEvent(event_id=sid, created_at=created, severity=sev, title=title, body=body, key=key,
                        channel_key=ch)
        return IncidentItem(event=ev, route=ch, identity=ident, digest=page_digest(key, sev.value, title, body),
                            reloaded=True, telegram_mirror=d["telegram_mirror"], discord_done=d["discord_done"],
                            telegram_done=d["telegram_done"], durable=True, required=req, stamp=stamp)

    def _save_if_dirty(self) -> None:
        if self._dirty:
            self._save()

    def _save(self) -> bool:
        """Lead N5b / N1 / R-G3 / R-G4. Owner thread only (a worker never saves). Never by a
        non-owner; never once STOPPING is set except the ONE owned final save
        (``_final_saving``, set only by stop() around that call) and never after the seal.
        Encode, size-check BEFORE the temp file, re-validate with the READER, 0600
        O_EXCL|O_NOFOLLOW temp, fsync, atomic replace, dir fsync, then mark durable. This
        process is the only writer. Never re-entered (lead R-N1 item 2). Never raises."""
        final = self._final_saving
        if (final and self._state != STOPPING) or not self._loaded:     # R-N8 (1): never erases a store
            return False
        if not final and not self._may_write():
            return False
        if self._store_blocked or not self._here() or self._saving:
            self._dirty = True
            if self._store_blocked:
                self._cause_on(DEGRADED_WRITE)
            return False
        self._saving = True
        try:
            ok = self._save_locked()
            self.last_save_ok = ok
            return ok
        finally:
            self._saving = False

    def _save_locked(self) -> bool:
        tmp: str | None = None
        try:
            self._dirty = False
            snapshot = list(self._items)
            if len(snapshot) > MAX_ITEMS:
                raise _Unsafe("more items than the store holds")     # admission refuses first
            docs = [self._item_doc(it) for it in snapshot]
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
            for it in snapshot:
                it.durable = True
            for sst in cleared:                         # Risk on R-G5 (2): cleared only by the
                if sst.marker_done:                     # SUCCESSFUL save that records the outcome
                    sst.marker, sst.marker_done = None, False
            self._cause_off(DEGRADED_WRITE)
            return True
        except Exception as e:  # noqa: BLE001 - delivery goes on from memory; visible
            logger.error("Could not persist incident pages (%s)", type(e).__name__)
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
        """Start the loop-owned drain task (idempotent); call on the event loop. Every handed-
        over and not-yet-durable item is saved first (lead N5b (4)). Owner only; never after
        the seal (one way, lead R-G4)."""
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
        self._ingest()
        if self._dirty or any(not it.durable for it in self._items):
            self._save()
        self._task = self._loop.create_task(self._run(), name="stock-agent:incident-delivery")
        self._cause_off(DEGRADED_NOT_RUNNING)

    async def stop(self) -> dict[str, Any]:
        """M3 / M8 / N5b / lead R-G4: bounded, then SEALED (one way). Only the caller that moves
        OPEN -> STOPPING seals; any other caller awaits and returns that ONE report (Risk on B12
        (2)). STOPPING is set first: from here no page is admitted and no save runs except the
        ONE owned final save below; a send is fenced in the child at its transport admission
        (lead R-N1 item 1). The drain task is cancelled and waited for at most STOP_BOUND_S; still
        running when the wait ends (timed out or interrupted) = abandoned. The pages handed over
        while OPEN are admitted (one refused there is counted and the seal is not clean); the
        final save records every pending item and every destination whose send is unresolved
        (its in-flight marker); then the seal. Returns (and keeps as ``stop_report``) an honest
        outcome. A cancellation of the caller propagates after the seal."""
        if self._sealing is not None:
            return await asyncio.shield(self._sealing)
        if not self._is_owner or self._state == SEALED:
            if self.stop_report is None:
                self.stop_report = self._report(final_save=None, abandoned=False)
            return self.stop_report
        with self._count_lock:                          # no hand-over is accepted after this
            self._state = STOPPING
        sealing = self._sealing = asyncio.get_running_loop().create_future()
        task, self._task = self._task, None
        try:
            if task is not None:
                task.cancel()
                await asyncio.wait({task}, timeout=STOP_BOUND_S)
        finally:
            # risk on B13 (3): EVERY path out of here seals and completes the ONE report and the future;
            # a seal that raised reports final_save False, abandoned and pending unknown (None)
            report: dict[str, Any] = {"owner": True, "sealed": True, "final_save": False, "abandoned": None}
            try:
                try:
                    abandoned = task is not None and not task.done()
                    if abandoned:
                        logger.error("Incident page delivery did not stop within %.0f s; abandoned", STOP_BOUND_S)
                        self._abandon(task)
                    self._final_saving = True
                    ingested = None
                    try:
                        ingested = self._ingest(final=True)
                    except Exception:  # noqa: BLE001 - what is still handed over is reported (unadmitted)
                        logger.exception("Incident final hand-over ingest failed")
                    ok = self._save() is True and ingested is not None   # a failed final ingest: not ok
                finally:
                    self._final_saving = False
                    self._state = SEALED
                    self._loop = self._thread = self._wake = None
                    self._owner = threading.get_ident()
                report = self._report(final_save=ok, abandoned=abandoned)
                clean = ok and not report["unresolved"] and not report["not_recorded_durably"] and not abandoned \
                    and not report["held"] and not report["load_refused"] and not report["refused"] \
                    and not report["unadmitted"]
                (logger.info if clean else logger.error)(
                    "Incident page delivery sealed: final save %s; %d pending (%d not durable, %d held); unresolved "
                    "destinations %s; unresolved destination not recorded durably %s%s%s",
                    "ok" if ok else "FAILED", report["pending"], report["not_durable"], report["held"],
                    report["unresolved"] or "none", report["not_recorded_durably"] or "none",
                    "; the drain task was abandoned" if abandoned else "",
                    "; the store on disk was rejected at load (count unknown)" if report["load_refused"] else "")
            except Exception:  # noqa: BLE001 - sealed; the report says final_save False / unknown
                logger.exception("Incident page delivery sealed; the seal did not complete cleanly")
            finally:                                    # a waiter never waits forever
                self.stop_report = report
                if not sealing.done():
                    sealing.set_result(report)
        return report

    def _report(self, *, final_save: bool | None, abandoned: bool) -> dict[str, Any]:
        unresolved = sorted(r for r, st in self._sinks_state.items()
                            if (st.marker is not None and not st.marker_done)
                            or (st.child is not None and not st.child.done()))
        with self._count_lock:
            refused = {k: v for k, v in self.refused.items() if v}
            self._silent, self._silent_local = 0, False           # reported here (lead R-N2 (a))
        return {"owner": self._is_owner, "sealed": self._state == SEALED, "final_save": final_save,
                "abandoned": abandoned, "pending": len(self._items), "unadmitted": self._q.qsize(),
                "not_durable": sum(1 for it in self._items if not it.durable),
                "held": sum(1 for it in self._items if it.held), "load_refused": self.load_refused,
                "unresolved": unresolved, "not_recorded_durably": sorted(self.marker_unsaved),
                "refused": refused, "owed_notices": self._notice_docs()}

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
    def _routes(self, sev: Any, channel_key: str, mirror: bool | None = None) -> tuple[str | None, bool]:
        """(the Discord route or None, Telegram wanted). Lead R-N1 item 4 (B12): the route is the
        immutable configured NAME the page is sent to (its own channel key, else ``risk``); no
        alias canonicalisation (any Discord floor gates every Discord route, R-N4). Lead N4a: an
        explicit mirror flag is honoured exactly; None = Telegram for critical only. Lead R-N11:
        an UNREADABLE route RAISES (never read as an empty configuration, never a guess; (None,
        False) only for a readable, genuinely empty one). Both callers are guarded: ``enqueue``
        refuses the page (counted once, the store-rules cause) and ``_owe`` keeps a notice owed
        by cause name (rebuilt on a later worker pass / the next start)."""
        from stock_agent.alerts import Severity
        d = self.svc.discord
        chans = getattr(d, "channels", {}) or {}
        name = channel_key if str(chans.get(channel_key) or "") else ("risk" if str(chans.get("risk") or "") else None)
        droute = f"discord:{name}" if d.token and name is not None and valid_channel_key(name) else None
        tg = self.svc.telegram
        want_tg = bool(tg.enabled) and (mirror if mirror is not None else sev == Severity.CRITICAL)
        return droute, want_tg

    @staticmethod
    def _item_routes(it: IncidentItem) -> tuple[str | None, bool]:
        """B11 Risk 1: the item's REQUIRED destination set, fixed at admission; never today's
        enabled flags or channel map (None: no destination then: owed, never retired)."""
        return it.required if it.required is not None else (None, False)

    def _available(self, sink: str, route: str) -> bool:
        """B11 Risk 1: a required destination that is not configured now is never sent to and
        never counted as done; the item stays owed (the no-sink cause). Unreadable = unavailable."""
        try:
            if sink == "discord":
                return bool(getattr(self.svc.discord, "token", None)) and bool(self._channel_id(route))
            return bool(getattr(self.svc.telegram, "enabled", False))
        except Exception:  # noqa: BLE001 - security on B15 (A): fail closed
            return False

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
        """The earliest monotonic time the route may be sent to (inf while quarantined). Lead
        R-N4: ANY Discord rate floor (a route's or the global one) gates EVERY Discord route;
        Telegram is unaffected."""
        st = self._sinks_state.get(route)
        t = 0.0
        if st is not None:
            if st.child is not None and not st.child.done():
                return math.inf
            t = max(t, st.next_at or 0.0, st.rate_at or 0.0)
        if route.startswith("discord:"):
            for r, other in self._sinks_state.items():
                if r == DISCORD_GLOBAL or r.startswith("discord:"):
                    t = max(t, other.rate_at or 0.0)
        return t

    def _eligible(self, route: str) -> bool:
        return self._blocked_until(route) <= self._mono()

    def _next_wake(self) -> float:
        now = self._mono()
        live = [*self._notices.values(), *(it for it in self._items if not it.held)]
        ts = [self._blocked_until(r) for it in live for _s, r in self._needs(it)]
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
            self._ingest()
            for cause in sorted(self._owed):            # lead R-N9 (2): rebuilt on a worker pass
                self._owe(cause)
            self._save_if_dirty()
            # no head-of-line poison: the least recently attempted item goes first (FIFO among
            # the untried), so one always-failing page never starves the route; owed degraded
            # notices (Test T-a) go first; a HELD record (R-N3) is never sent (``_live``)
            order = list(self._notices.values()) + sorted(self._items, key=lambda x: x.tried)
            rank = {id(x): i for i, x in enumerate(self._items)}       # admission order
            # a pass never ENDS on a superseded body: once a NEWER item of the same key was
            # acked on a sink in this pass, an older same-key retry on that sink waits for the
            # next pass, ONCE per item (still retried, nothing dropped, never starved)
            acked: dict[tuple[str, str], int] = {}
            for item in order:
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
                        if not self._open() or not self._live(item):
                            break                       # the pass ends (the fence is in the child)
                        if not self._eligible(route):
                            continue
                        later = sum(SLICES[s] for s, _ in todo[i + 1:])
                        left = budget - (loop.time() - t0) - CLEANUP_RESERVE_S - later
                        sent = True
                        await self._deliver_sink(item, sink, route, min(SLICES[sink], left))
                        self._save_if_dirty()                # each sink outcome persisted at once
                        if getattr(item, f"{sink}_done") is True:
                            acked[(k, sink)] = max(acked.get((k, sink), -1), rank.get(id(item), -1))
                if self._live(item) and self._finished(item):
                    self._retire(item)
                    delivered += 1
                    self._save_if_dirty()
        finally:
            self._draining = False
            self._after_pass()
            if self._here():
                self._save_if_dirty()          # also on cancellation: persisted before propagating
        return delivered

    def _live(self, item: IncidentItem) -> bool:
        if item.notice is not None:
            return self._notices.get(item.notice) is item
        return any(x is item for x in self._items) and not item.held

    def _retire(self, item: IncidentItem) -> None:
        self._dirty = True
        if item.notice is not None:                    # an owed notice: delivered (B11 Risk 5)
            self._notices.pop(item.notice, None)
            self._noticed.add(item.notice)
            return
        self._items = [x for x in self._items if x is not item]
        if item.identity is not None and not item.reloaded:
            self._acked[item.event.key or ""] = item.identity

    def _after_pass(self) -> None:
        now = self._mono()
        live = [it for it in self._items if not it.held]
        if not any(self._item_routes(it) == (None, False) or self._unavailable(it) for it in live):
            self._cause_off(DEGRADED_NO_SINK)
        if not self._items:
            self._cause_off(DEGRADED_NOT_RUNNING)
        if len(self._items) < self.cap:
            self._cause_off(DEGRADED_FULL)
        needed = {r for it in live for _s, r in self._needs(it)}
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
        # lead R-G5: the destination's in-flight marker is saved BEFORE the transport admission;
        # a failed save is reported; the send attempt still proceeds from memory (WRITE cause)
        st.marker, _at = self._rate_entry(UNRESOLVED_HOLD_S)
        st.marker_done = False
        self._dirty = True
        if self._save():
            self.marker_unsaved.discard(route)
        else:
            self.marker_unsaved.add(route)
            logger.error("Incident page sink %s: unresolved destination not recorded durably before the send "
                         "attempt", route)
        try:
            coro = self._construct(sink, route, rendered)
        except Exception as e:  # noqa: BLE001
            logger.warning("Incident page sink %s could not start a send (%s)", sink, type(e).__name__)
            self._record(item, sink, st, None, "sink_construct")
            st.marker_done = True                       # nothing was handed to the transport
            return
        try:
            out, err = await self._send(coro, slice_s, st)
        except asyncio.CancelledError:
            self._record(item, sink, st, None, "cancelled")
            raise
        if err == "fenced":
            st.marker_done = True                       # lead R-N1 item 1: nothing was sent
            self.marker_unsaved.discard(route)
            return
        try:
            self._record(item, sink, st, out, err)
            if err not in ("sink_timeout", "sink_cancelled"):
                st.marker_done = True                   # outcome known: the next good save drops it
        except Exception as e:  # noqa: BLE001 - never an ack; this sink backs off
            logger.error("Incident page outcome not recorded (%s)", type(e).__name__)
            setattr(item, f"{sink}_done", False)
            self._fail(st, None, "record_failed")

    async def _fenced(self, coro: Any) -> Any:
        """Lead R-N1 item 1 (B12): THE fence: the state check and the transport call are one
        synchronous step of the child (no await between them). A send already past this step
        is on the wire: reported as unresolved / abandoned, never as fenced."""
        if not self._open():
            if inspect.iscoroutine(coro):
                coro.close()
            raise _Fenced
        return await coro

    async def _send(self, coro: Any, slice_s: float, st: SinkState) -> tuple[Any, str | None]:
        """(raw result, error tag). M3: a REAL bound. At the deadline the child is cancelled
        and abandoned (never awaited) and the route quarantined until it really ends; a result
        is accepted only if the child finished no later than the deadline. A raise is a
        result; a cancellation of the drain itself abandons the child and propagates."""
        if not inspect.isawaitable(coro):
            return coro, None                           # a synchronous sink: sent in this same step
        loop = asyncio.get_running_loop()
        budget = max(0.05, slice_s)
        deadline = loop.time() + budget
        child = asyncio.ensure_future(self._fenced(coro))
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
        if isinstance(e, _Fenced):
            return None, "fenced"
        if e is not None:
            logger.warning("Incident page sink raised (%s)", type(e).__name__)
            return None, "sink_raised"
        return child.result(), None

    def _quarantine(self, st: SinkState, child: asyncio.Future[Any]) -> None:
        if child.done():
            return
        st.child = child

        def _ended(f: asyncio.Future[Any]) -> None:
            if st.child is f:
                st.child = None
            self._poke()
        child.add_done_callback(_ended)
        self._abandon(child)

    @staticmethod
    def _typed(out: Any) -> tuple[bool, int | None, tuple[Any, ...], str | None, bool]:
        """(ok, status, stated retry-afters, scope, auth) of any sink result (ok: exactly True)."""
        if out is True or out is False or out is None:
            return out is True, None, (), None, False
        ok = getattr(out, "ok", None) is True
        status = getattr(out, "status_code", None)
        stated = getattr(out, "retry_after", None)
        if not isinstance(stated, tuple):
            stated = (getattr(out, "retry_after_sec", None),)
        return ok, status, stated, getattr(out, "scope", None), getattr(out, "auth_error", False) is True

    def _record(self, item: IncidentItem, sink: str, st: SinkState, out: Any, err: str | None) -> None:
        ok, status, stated, scope, auth = self._typed(out) if err is None else (False, None, (), None, False)
        if ok:
            setattr(item, f"{sink}_done", True)
            item.done_at[sink] = self._mono()
            item.suppressed[sink] = 0
            st.attempts, st.next_at, st.last_error = 0, None, None
        else:
            item.last_error = err or f"{sink}_not_acked"
            self._fail(st, status, item.last_error, stated=stated, scope=scope, auth=auth)
        self._dirty = True                              # saved by the caller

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
                target = self._sink(DISCORD_GLOBAL) if scope == SCOPE_GLOBAL and st.route.startswith("discord:") else st
                rec, at = self._rate_entry(ra)
                if target.rate_entry is not None and target.rate_at is not None and target.rate_at > self._mono():
                    # risk on B13 (g): an ACTIVE floor is MERGED (later deadline, longer full wait)
                    rec, at = _merge_entries([target.rate_entry, rec]), max(target.rate_at, at)
                target.rate_entry, target.rate_at = rec, at   # an expired floor is not carried
