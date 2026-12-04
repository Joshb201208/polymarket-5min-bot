"""Risk on B8 / lead ruling (B9): the dedicated delivery path for the probe-stop / probe-hold /
all-writes-hold incident page family (``probe_policy.is_incident_page_key``).

The ordinary alert outbox, its cap, scheduling and dispositions are untouched: family pages
never enter it. This path:

- queues a page without network I/O; a page from another thread (the IBKR session worker) is
  handed to the owning event loop thread-safely, never awaiting notification I/O;
- delivers from ONE loop-owned single-flight drain; each item's due time is re-checked LIVE on
  a monotonic timeline immediately before admission;
- counts a sink as done only when its RAW result is exactly True (``SendOutcome.ok is True`` /
  the Telegram return ``is True``); an exactly-True sink is never re-sent; the item is
  removed only when EVERY configured sink is exactly True;
- backs off (15 s doubling, max 900 s) on every other result, a raise, a timeout or a 429
  (its retry-after a floor), whichever sink failed; the other sink is still tried;
- gives every send a deadline slice that leaves room for the second sink and the cleanup;
- persists every sink outcome and removal before the item leaves flight; an external
  cancellation is honoured only after that housekeeping (never swallowed);
- has its own bounded capacity: a full queue rejects the NEWEST page, sets a visible
  degraded state (log + ``state()``) and sends ONE fixed-text ordinary notice; never an
  eviction by ordinary alerts, never an ack on enqueue, on restart or with no sink.

Persisted at ``<data dir>/alert_incidents.json`` (atomic replace, mode 0600, strict parse,
size bound); titles and bodies are already page-safe text. After a restart a pending item is
delivered again (no ack memory is persisted, so changed evidence is never deduped).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import logging
import os
import re
import stat
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from stock_agent.probe_policy import PROBE_PAGE_KEY_PREFIXES, SCHEDULER_PAGE_KEYS

if TYPE_CHECKING:  # pragma: no cover
    from stock_agent.alerts import AlertEvent, AlertService

logger = logging.getLogger(__name__)

STORE_NAME = "alert_incidents.json"
STORE_VERSION = 1
MAX_FILE_BYTES = 131_072                       # security B9 Part 3 (3)
MAX_ITEMS = 32
MAX_ATTEMPTS = 1_000_000
MAX_TITLE = 200
INCIDENT_CAP = MAX_ITEMS
BACKOFF_BASE_S = 15.0
BACKOFF_MAX_S = 900.0
# per-sink deadline slices under the scheduler's real alert flush budget (8 s): the first
# sink never takes the second sink's slice or the cleanup reserve
DISCORD_SLICE_S = 3.0
TELEGRAM_SLICE_S = 3.0
CLEANUP_RESERVE_S = 1.0
PASS_BUDGET_S = DISCORD_SLICE_S + TELEGRAM_SLICE_S + CLEANUP_RESERVE_S
IDLE_WAKE_S = 5.0
DEGRADED_NOTICE_KEY = "incident-delivery-degraded"
DEGRADED_NOTICE_TITLE = "Incident page delivery degraded"
DEGRADED_FULL_TEXT = ("The incident page queue is full; the newest incident page was not queued. "
                      "Incident delivery is degraded.")
DEGRADED_NO_SINK = "no incident sink configured"
DEGRADED_FULL = "incident queue full"
DEGRADED_STORE = "incident store unreadable"
DEGRADED_STORE_TEXT = ("The incident page store could not be read; its pending incident pages were dropped. "
                       "Incident delivery is degraded.")
DEGRADED_WRITE = "incident store not writable"
DEGRADED_WRITE_TEXT = ("The incident page store could not be written safely; pending incident pages are kept "
                       "in memory only. Incident delivery is degraded.")
# lead on B9 (3b): ONE limit for a persisted body and the re-sanitise on load (>= it; Security
# suggested 1000 for the load, the lead ruled 1200 for both)
MAX_PERSISTED_TEXT = 1200
LOAD_RESANITISE_LIMIT = MAX_PERSISTED_TEXT
MAX_RELOAD_DELAY_S = 900.0
# risk on B9 (b): an item is re-evaluated at least every MAX_REEVAL_S; a sink that gave a valid
# explicit Retry-After (finite, > 0, <= RETRY_AFTER_CEILING_S) is not sent to before it
MAX_REEVAL_S = 900.0
RETRY_AFTER_CEILING_S = 86_400.0
DEGRADED_RATE = "incident sink rate limited"
DEGRADED_RATE_TEXT = ("An incident page channel asked for a wait longer than 15 minutes; the page stays queued "
                      "for it. Incident delivery is degraded.")
# the fixed, enumerated set of degraded causes (each has at most one notice per episode)
DEGRADED_CAUSES = frozenset({DEGRADED_NO_SINK, DEGRADED_FULL, DEGRADED_STORE, DEGRADED_WRITE, DEGRADED_RATE})
_ITEM_KEYS = frozenset({"id", "key", "severity", "title", "body", "channel_key", "discord_done", "telegram_done",
                        "attempts", "created_at", "next_due_at", "page_digest", "discord_not_before_at"})
_ID_RE = re.compile(r"alrt-[0-9a-f]{16}")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_MIN_TS = datetime(2026, 1, 1, tzinfo=timezone.utc)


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
    if type(v) is not str:
        raise _Unsafe("timestamp type")
    t = datetime.fromisoformat(v)
    if t.tzinfo is None or t.utcoffset() != timedelta(0) or t < _MIN_TS:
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


def valid_retry_after(v: Any) -> float | None:
    """Risk on B9 (b): an explicit Retry-After counts only when finite, > 0 and <= 24 h;
    anything else (negative, NaN, non-numeric, a bool, huge) is invalid: normal backoff."""
    if type(v) not in (int, float):
        return None
    f = float(v)
    return f if math.isfinite(f) and 0.0 < f <= RETRY_AFTER_CEILING_S else None


def accepts(sev: Any, category: Any, fields: Any, embeds: Any, mirror_telegram: Any) -> bool:
    """Risk on B9 (a)/(e): the incident path takes only what it persists and re-renders
    byte-identically: critical / warning, the default category, no fields / embeds and the
    default Telegram mirroring. No family producer sends anything else (tests); anything
    else is refused here and stays on the ordinary path."""
    from stock_agent.alerts import AlertCategory, Severity
    return (sev in (Severity.CRITICAL, Severity.WARNING) and category == AlertCategory.GENERAL
            and not fields and embeds is None and mirror_telegram is None)


def accepts_logged(sev: Any, category: Any, fields: Any, embeds: Any, mirror_telegram: Any, key: str) -> bool:
    ok = accepts(sev, category, fields, embeds, mirror_telegram)
    if not ok:
        logger.error("Incident page %s refused by the incident path (unsupported severity or attributes); "
                     "sent as an ordinary alert", key)
    return ok


def backoff_s(attempts: int) -> float:
    return min(BACKOFF_BASE_S * (2 ** max(0, attempts - 1)), BACKOFF_MAX_S)


def incident_identity(sev: str, title: str, body: str, key: str, incident: Any) -> str | None:
    """The full identity of a family page, or None (unknown: suppressed only by the text bound).
    An engine probe page needs the engine's incident; a scheduler page carries none; a session
    hold page is identified by its exact key, title and body."""
    if incident is None and (key.startswith(PROBE_PAGE_KEY_PREFIXES) or key in SCHEDULER_PAGE_KEYS):
        return None
    try:
        blob = json.dumps({"key": key, "severity": sev, "title": title, "body": body, "incident": incident},
                          sort_keys=True, default=repr)
    except Exception:  # noqa: BLE001 - not renderable = unknown
        return None
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def page_digest(key: str, sev: str, title: str, body: str) -> str:
    return hashlib.sha256(json.dumps([key, sev, title, body]).encode("utf-8")).hexdigest()


@dataclass
class IncidentItem:
    event: AlertEvent
    due: float                                  # monotonic seconds
    attempts: int = 0
    discord_done: bool = False                  # exactly True only
    telegram_done: bool = False                 # exactly True only
    identity: str | None = None
    digest: str | None = None
    reloaded: bool = False
    last_error: str | None = None
    discord_not_before: float | None = None     # monotonic; a valid Retry-After (risk on B9 (b))


class IncidentDelivery:
    """See the module docstring. One instance per AlertService."""

    def __init__(self, svc: AlertService, path: Path, *, mono: Callable[[], float] | None = None,
                 cap: int = INCIDENT_CAP) -> None:
        self.svc = svc
        self.path = Path(path)
        self.cap = cap
        self._mono = mono or time.monotonic
        self._items: list[IncidentItem] = []
        self._loaded = False
        self._acked: dict[str, str] = {}                      # key -> identity (exactly-True delivered)
        self._sent: dict[str, tuple[str, float]] = {}         # key -> (digest, mono) (exactly-True delivered)
        self._lock = threading.RLock()
        self._draining = False
        self._in_flight: set[str] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: int | None = None
        self._task: asyncio.Task[None] | None = None
        self._wake: asyncio.Event | None = None
        self.degraded: str | None = None
        self._notice_sent: set[str] = set()       # one fixed notice per degraded cause

    @property
    def items(self) -> list[IncidentItem]:
        """The pending items; the store is read on first use (after the timeline is set)."""
        if not self._loaded:
            self._loaded = True
            self._load()
        return self._items

    @items.setter
    def items(self, value: list[IncidentItem]) -> None:
        self._loaded = True
        self._items = value

    # ------------------------------------------------------------------ state
    def state(self) -> dict[str, Any]:
        with self._lock:
            return {"pending": len(self.items), "degraded": self.degraded}

    def _set_degraded(self, why: str | None) -> None:
        if why != self.degraded:
            if why:
                logger.error("Incident page delivery degraded: %s", why)
            else:
                logger.warning("Incident page delivery no longer degraded")
        self.degraded = why

    # ------------------------------------------------------------------ enqueue
    def enqueue(self, sev: Any, title: str, body: str, key: str, incident: Any, *, category: Any,
                channel_key: str | None, fields: Any, mirror_telegram: bool | None) -> bool:
        """Queue without network I/O. From a thread other than the owning loop's, the page is
        handed to the loop (thread-safe) and True ("handed over", never an ack) is returned."""
        loop = self._loop
        if loop is not None and self._thread is not None and threading.get_ident() != self._thread \
                and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._enqueue_now, sev, title, body, key, incident, category,
                                          channel_key, fields, mirror_telegram)
                return True
            except RuntimeError:                              # the loop is closing: queue directly
                pass
        return self._enqueue_now(sev, title, body, key, incident, category, channel_key, fields,
                                 mirror_telegram)

    def _enqueue_now(self, sev: Any, title: str, body: str, key: str, incident: Any, category: Any,
                     channel_key: str | None, fields: Any, mirror_telegram: bool | None) -> bool:
        from stock_agent.alerts import AlertEvent, Severity
        from stock_agent.logging_setup import page_safe_text
        from stock_agent.logging_setup import PAGE_WITHHELD
        # risk on B9 (a): the same filter the reload applies, so a reloaded page is byte-identical
        title = page_safe_text(title, MAX_TITLE).replace("\n", " ").strip() or PAGE_WITHHELD
        body = page_safe_text(body, MAX_PERSISTED_TEXT) or PAGE_WITHHELD
        if not title.isprintable():
            title = " ".join(title.split()) if " ".join(title.split()).isprintable() else PAGE_WITHHELD
        with self._lock:
            sev_v = sev.value
            ident = incident_identity(sev_v, title, body, key, incident)
            digest = page_digest(key, sev_v, title, body)
            now = self._mono()
            last = self._sent.get(key)
            same_text_recent = (ident is None and last is not None and last[0] == digest
                                and now - last[1] < self.svc.critical_remind_sec)
            if (ident is not None and self._acked.get(key) == ident) or same_text_recent:
                self.svc._record_journal(AlertEvent(event_id=f"alrt-{uuid.uuid4().hex[:16]}",
                                                    created_at=self.svc._clock(), severity=sev, title=title,
                                                    body=body, key=key, category=category), suppressed=True)
                return False
            for it in self.items:
                if it.digest == digest and (it.identity == ident or it.reloaded):
                    return False                               # the same page is queued: delivered once
            if len(self.items) >= self.cap:
                self._overflow()
                return False
            default_channel = "risk" if sev in (Severity.CRITICAL, Severity.WARNING) else "announcements"
            event = AlertEvent(event_id=f"alrt-{uuid.uuid4().hex[:16]}", created_at=self.svc._clock(),
                               severity=sev, title=title, body=body, key=key, category=category,
                               channel_key=channel_key or default_channel,
                               fields=[(str(n), str(v), bool(i)) for n, v, i in (fields or [])],
                               mirror_telegram=mirror_telegram)
            self.items.append(IncidentItem(event=event, due=now, identity=ident, digest=digest))
            self._save()
            self.svc._record_journal(event)
        self._poke()
        return True

    def _overflow(self) -> None:
        self._set_degraded(DEGRADED_FULL)
        self._notice(DEGRADED_FULL_TEXT)

    def _notice(self, text: str) -> None:
        if text not in self._notice_sent:
            try:
                full = len(self.svc.outbox) >= max(1, self.svc.max_outbox_items)
            except Exception:  # noqa: BLE001 - unknown = do not risk an ordinary eviction
                full = True
            if full:        # test T3: a family-caused notice never evicts an ordinary alert
                logger.error("Incident delivery degraded notice withheld: the ordinary alert queue is full")
                return      # not recorded: the next trigger tries again
            self._notice_sent.add(text)
            try:                                            # ONE fixed ordinary notice per episode
                # its own key per cause: the ordinary per-key throttle never folds two causes
                self.svc.alert("critical", DEGRADED_NOTICE_TITLE, text,
                               key=f"{DEGRADED_NOTICE_KEY}:{hashlib.sha256(text.encode()).hexdigest()[:8]}")
            except Exception:  # noqa: BLE001 - the degraded state is still visible in the log
                logger.exception("incident degraded notice not queued")

    def _poke(self) -> None:
        wake = self._wake
        if wake is not None:
            wake.set()

    # ------------------------------------------------------------------ persistence
    def _save(self) -> None:
        """Security B9 Part 3 (1)(2): fixed name under the data dir; the dir a real, owner-only
        directory; the target a regular file (else refused: degraded); a 0600 O_EXCL|O_NOFOLLOW
        sibling temp, fsync, atomic replace, dir fsync. Never raises."""
        with self._lock:
            now_mono, wall = self._mono(), self.svc._clock()
            payload = {"version": STORE_VERSION, "items": [{
                "id": it.event.event_id, "key": it.event.key, "severity": it.event.severity.value,
                "title": it.event.title, "body": it.event.body, "channel_key": it.event.channel_key,
                "discord_done": it.discord_done is True, "telegram_done": it.telegram_done is True,
                "attempts": min(it.attempts, MAX_ATTEMPTS), "created_at": _iso(it.event.created_at),
                "next_due_at": _iso(wall + timedelta(seconds=max(0.0, it.due - now_mono))),
                "page_digest": it.digest,
                "discord_not_before_at": (None if it.discord_not_before is None
                                          or it.discord_not_before <= now_mono else
                                          _iso(wall + timedelta(seconds=it.discord_not_before - now_mono))),
            } for it in self.items]}
            tmp: str | None = None
            try:
                d = self.path.parent
                _ensure_safe_dir(d)
                try:
                    st = os.lstat(self.path)
                except FileNotFoundError:
                    st = None
                if st is not None and not stat.S_ISREG(st.st_mode):
                    raise _Unsafe("target not a regular file")
                data = json.dumps(payload, allow_nan=False).encode("utf-8")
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
                if self.degraded == DEGRADED_WRITE:
                    self._set_degraded(None)
            except Exception as e:  # noqa: BLE001 - delivery goes on from memory; visible
                logger.error("Could not persist incident pages (%s)", type(e).__name__)
                self._set_degraded(DEGRADED_WRITE)
                self._notice(DEGRADED_WRITE_TEXT)
            finally:
                if tmp is not None:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass

    def _load(self) -> None:
        """Security B9 Part 3 (1)-(5): O_NOFOLLOW|O_NONBLOCK, fstat regular / one link / owner /
        mode / size, duplicate-key and NaN rejecting parse, exact schema, text re-sanitised
        (digest recomputed, identity None), due time clamped. Anything else: contents dropped,
        degraded, one fixed notice. A missing file is a clean empty queue."""
        from stock_agent.logging_setup import PAGE_WITHHELD, page_safe_text
        try:
            _ensure_safe_dir(self.path.parent, create=False)
            fd = os.open(str(self.path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        except FileNotFoundError:
            return
        except Exception as e:  # noqa: BLE001
            return self._reject(e)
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
            doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dup_keys, parse_constant=_no_nan)
            if type(doc) is not dict or set(doc) != {"version", "items"} or type(doc["version"]) is not int \
                    or doc["version"] != STORE_VERSION or type(doc["items"]) is not list \
                    or len(doc["items"]) > MAX_ITEMS:
                raise _Unsafe("shape")
            now_mono, wall = self._mono(), self.svc._clock()
            items: list[IncidentItem] = []
            seen: set[str] = set()
            for d in doc["items"]:
                items.append(self._item_from(d, seen, now_mono, wall, page_safe_text, PAGE_WITHHELD))
            self._items = items
        except Exception as e:  # noqa: BLE001
            self._reject(e)
        finally:
            os.close(fd)

    def _item_from(self, d: Any, seen: set[str], now_mono: float, wall: datetime, page_safe_text: Any,
                   withheld: str) -> IncidentItem:
        from stock_agent.alerts import AlertEvent, Severity
        from stock_agent.probe_policy import is_incident_page_key
        if type(d) is not dict or set(d) != _ITEM_KEYS:
            raise _Unsafe("item keys")
        sid, key, title, body, ch = d["id"], d["key"], d["title"], d["body"], d["channel_key"]
        if type(sid) is not str or not _ID_RE.fullmatch(sid) or sid in seen:
            raise _Unsafe("id")
        seen.add(sid)
        if type(key) is not str or not 1 <= len(key) <= 128 or not _printable_ascii(key) \
                or is_incident_page_key(key) is not True:
            raise _Unsafe("key")
        if d["severity"] not in ("critical", "warning") or type(d["severity"]) is not str:
            raise _Unsafe("severity")
        if type(title) is not str or not 1 <= len(title) <= MAX_TITLE or not title.isprintable():
            raise _Unsafe("title")
        if type(body) is not str or not 1 <= len(body) <= MAX_PERSISTED_TEXT or not body.strip() or "\x00" in body:
            raise _Unsafe("body")
        if type(ch) is not str or not 1 <= len(ch) <= 64 or not _printable_ascii(ch):
            raise _Unsafe("channel")
        if type(d["discord_done"]) is not bool or type(d["telegram_done"]) is not bool:
            raise _Unsafe("done")
        if type(d["attempts"]) is not int or not 0 <= d["attempts"] <= MAX_ATTEMPTS:
            raise _Unsafe("attempts")
        created, due_at = _parse_utc(d["created_at"]), _parse_utc(d["next_due_at"])
        nb_raw = d["discord_not_before_at"]
        nb_at = None if nb_raw is None else _parse_utc(nb_raw)
        if nb_at is not None and (nb_at - wall).total_seconds() > RETRY_AFTER_CEILING_S + 1.0:
            raise _Unsafe("not-before")
        if type(d["page_digest"]) is not str or not _DIGEST_RE.fullmatch(d["page_digest"]):
            raise _Unsafe("digest")
        # (5) re-sanitised (the body limit >= the persisted maximum: the fixed sentences survive)
        title = page_safe_text(title, MAX_TITLE).replace("\n", " ").strip() or withheld
        body = page_safe_text(body, LOAD_RESANITISE_LIMIT) or withheld
        sev = Severity(d["severity"])
        ev = AlertEvent(event_id=sid, created_at=created, severity=sev, title=title, body=body, key=key,
                        channel_key=ch)
        # lead (3a): the wall due time onto the monotonic timeline, clamped to [0, 900 s]
        delay = min(max((due_at - wall).total_seconds(), 0.0), MAX_RELOAD_DELAY_S)
        nb = None if nb_at is None else now_mono + max((nb_at - wall).total_seconds(), 0.0)
        return IncidentItem(event=ev, due=now_mono + delay, attempts=d["attempts"],
                            discord_done=d["discord_done"], telegram_done=d["telegram_done"], identity=None,
                            digest=page_digest(key, sev.value, title, body), reloaded=True,
                            discord_not_before=nb)

    def _reject(self, e: BaseException) -> None:
        self._items = []
        self._set_degraded(DEGRADED_STORE)
        logger.error("Incident page store rejected (%s); its contents were dropped", type(e).__name__)
        self._notice(DEGRADED_STORE_TEXT)

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        """Start the loop-owned drain task (idempotent); call on the event loop."""
        if self._task is not None and not self._task.done():
            return
        self._loop = asyncio.get_running_loop()
        self._thread = threading.get_ident()
        self._wake = asyncio.Event()
        self._task = self._loop.create_task(self._run(), name="stock-agent:incident-delivery")

    async def stop(self) -> None:
        """Stop the drain task; the item in flight is finalised (backoff + persist) first. A
        cancellation of the caller is re-raised after that, never swallowed."""
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await asyncio.shield(asyncio.wait({task}))
        except asyncio.CancelledError:
            await asyncio.wait({task})
            raise
        finally:
            self._save()
            self._loop = self._thread = self._wake = None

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
            with self._lock:
                nxt = min((it.due for it in self.items), default=None)
            delay = IDLE_WAKE_S if nxt is None else min(IDLE_WAKE_S, max(0.05, nxt - self._mono()))
            try:
                await asyncio.wait_for(wake.wait(), timeout=delay)
            except TimeoutError:
                pass
            wake.clear()

    # ------------------------------------------------------------------ drain
    def _sinks(self, ev: AlertEvent) -> tuple[str, bool, bool]:
        from stock_agent.alerts import Severity
        d = self.svc.discord
        ch_id = d.channels.get(ev.channel_key) or d.channels.get("risk", "")
        has_discord = bool(d.token and ch_id)
        tg = self.svc.telegram
        want_tg = bool(tg.enabled and (ev.mirror_telegram is True
                                       or (ev.mirror_telegram is None and ev.severity == Severity.CRITICAL)))
        return ch_id, has_discord, want_tg

    async def drain(self) -> int:
        """One single-flight pass over the due items. Returns the number delivered."""
        if self._draining:
            return 0
        self._draining = True
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        delivered = 0
        admitted = False
        try:
            with self._lock:
                order = list(self.items)
            for item in order:
                ev = item.event
                with self._lock:                        # the LIVE due time and membership
                    if item not in self.items or ev.event_id in self._in_flight or item.due > self._mono():
                        continue
                    ch_id, has_d, want_t = self._sinks(ev)
                    nb = item.discord_not_before
                    need_d = has_d and item.discord_done is not True and (nb is None or nb <= self._mono())
                    need_t = want_t and item.telegram_done is not True
                    if not has_d and not want_t:
                        self._set_degraded(DEGRADED_NO_SINK)
                        item.attempts += 1
                        item.last_error = "no_sink"
                        item.due = self._mono() + backoff_s(item.attempts)
                        self._save()
                        continue
                    if not need_d and not need_t:
                        # risk on B9 (b): only a Retry-After wait is left: re-evaluated, not sent
                        item.due = self._next_due(item, 0.0)
                        self._update_rate_degraded()
                        self._save()
                        continue
                    need_s = (DISCORD_SLICE_S if need_d else 0) + (TELEGRAM_SLICE_S if need_t else 0) \
                        + CLEANUP_RESERVE_S
                    if admitted and loop.time() - t0 + need_s > PASS_BUDGET_S:
                        break                           # no room for its sinks + cleanup: next pass
                    admitted = True
                    self._in_flight.add(ev.event_id)
                try:
                    if await self._deliver(item, ch_id, need_d, need_t, has_d, want_t, loop, t0):
                        delivered += 1
                finally:
                    self._in_flight.discard(ev.event_id)
        finally:
            self._draining = False
        return delivered

    async def _send(self, coro: Any, slice_s: float) -> tuple[Any, str | None]:
        """(raw result, error tag). A timeout and a raise are results, a cancellation of the
        drain itself propagates."""
        try:
            return await asyncio.wait_for(coro, timeout=max(0.05, slice_s)), None
        except TimeoutError:
            return None, "sink_timeout"
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("Incident page sink raised (%s)", type(e).__name__)
            return None, "sink_raised"

    async def _deliver(self, item: IncidentItem, ch_id: str, need_d: bool, need_t: bool, has_d: bool,
                       want_t: bool, loop: asyncio.AbstractEventLoop, t0: float) -> bool:
        ev = item.event
        failed: list[str] = []
        floor = 0.0
        try:
            if need_d:
                halted = self.svc._discord_halted_until
                if halted is not None and self.svc._clock() < halted:
                    failed.append("discord_halted")
                    floor = max(floor, (halted - self.svc._clock()).total_seconds())
                else:
                    content, mentions = self.svc.discord.build_critical_mention(ev.title) \
                        if ev.severity.value == "critical" else (None, {"parse": []})
                    embeds = self.svc._build_discord_embeds(ev, self.svc._clock())
                    left = PASS_BUDGET_S - (loop.time() - t0) - CLEANUP_RESERVE_S \
                        - (TELEGRAM_SLICE_S if need_t else 0.0)
                    out, err = await self._send(self.svc.discord.send_payload_once(
                        ch_id, content=content, embeds=embeds, allowed_mentions=mentions),
                        min(DISCORD_SLICE_S, left))
                    if err is None and getattr(out, "ok", None) is True:
                        item.discord_done = True
                        item.discord_not_before = None
                    else:
                        failed.append(err or "discord_not_acked")
                        status = getattr(out, "status_code", None)
                        ra = valid_retry_after(getattr(out, "retry_after_sec", None)) if status == 429 else None
                        if ra is not None:          # risk on B9 (b): never sent to before it
                            item.discord_not_before = self._mono() + ra
                        if getattr(out, "auth_error", False):
                            from datetime import timedelta
                            # protect against the Discord invalid-request ban, as the legacy path
                            self.svc._discord_halted_until = self.svc._clock() + timedelta(seconds=600)
                            floor = max(floor, 600.0)
                    with self._lock:
                        self._save()                    # each sink outcome persisted at once
            if need_t:
                left = PASS_BUDGET_S - (loop.time() - t0) - CLEANUP_RESERVE_S
                out, err = await self._send(self.svc.telegram.send_message(self.svc._build_telegram_html(ev)),
                                            min(TELEGRAM_SLICE_S, left))
                if err is None and out is True:
                    item.telegram_done = True
                else:
                    failed.append(err or "telegram_not_acked")
        except asyncio.CancelledError:
            failed.append("cancelled")
            self._finalise(item, failed, floor, has_d, want_t)
            raise
        return self._finalise(item, failed, floor, has_d, want_t)

    def _next_due(self, item: IncidentItem, floor: float) -> float:
        """S-B8-2 + risk on B9 (b): now + max(the backoff, the halt floor, the sink's Retry-After
        wait), never later than MAX_REEVAL_S: the other sink, the degraded state and the ack
        state keep progressing while one sink waits."""
        now = self._mono()
        nb = item.discord_not_before
        wait = 0.0 if nb is None else max(nb - now, 0.0)
        return now + min(max(backoff_s(item.attempts), floor, wait), MAX_REEVAL_S)

    def _update_rate_degraded(self) -> None:
        now = self._mono()
        long_wait = any(it.discord_not_before is not None and it.discord_not_before - now > MAX_REEVAL_S
                        and it.discord_done is not True for it in self._items)
        if long_wait:
            if self.degraded in (None, DEGRADED_RATE):
                self._set_degraded(DEGRADED_RATE)
            self._notice(DEGRADED_RATE_TEXT)
        elif self.degraded == DEGRADED_RATE:
            self._set_degraded(None)
            self._notice_sent.discard(DEGRADED_RATE_TEXT)

    def _finalise(self, item: IncidentItem, failed: list[str], floor: float, has_d: bool, want_t: bool) -> bool:
        with self._lock:
            done = (not has_d or item.discord_done is True) and (not want_t or item.telegram_done is True)
            if done:
                self.items = [x for x in self.items if x is not item]
                key = item.event.key or ""
                if item.identity is not None:
                    self._acked[key] = item.identity
                if item.digest is not None:
                    self._sent[key] = (item.digest, self._mono())
                if self.degraded == DEGRADED_NO_SINK:
                    self._set_degraded(None)
            else:
                item.attempts += 1
                item.last_error = ",".join(failed) or "not_acked"
                item.due = self._next_due(item, floor)
            self._update_rate_degraded()
            if self.degraded == DEGRADED_FULL and len(self.items) < self.cap:
                self._set_degraded(None)
                self._notice_sent.discard(DEGRADED_FULL_TEXT)
            self._save()
            return done
