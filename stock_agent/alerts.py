"""Central operator alert service with severity tiers, deduplication and persistent outbox.

Public contract (DECISIONS C):
    from stock_agent.alerts import AlertService, Severity, alert
    alert(severity, title, body, key=None)

Design guarantees:
- ``alert(...)`` / ``service.emit(...)`` is synchronous and performs zero network I/O,
  so raising an alert inside trading, reconcile or risk code can never stall an order.
- Queued items and deduplication state persist on disk (``DATA_DIR/alert_outbox.json``),
  so alerts raised while Discord is unreachable are delivered once connectivity returns,
  and restart loops do not re-flood the channel.
- Every critical alert triggers a mobile notification via ``<@DISCORD_OWNER_USER_ID>``
  when set, or ``@here`` by default (DECISIONS B6). Nothing requires a new setting.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from stock_agent.config import Config, conviction_label, conviction_setting
from stock_agent.discord_alerts import DiscordReporter, SendOutcome
from stock_agent.logging_setup import redact_text
from stock_agent.probe_policy import PROBE_PAGE_KEY_PREFIXES, SCHEDULER_PAGE_KEYS, is_incident_page_key
from stock_agent.telegram_alerts import TelegramReporter, _escape_html

logger = logging.getLogger(__name__)


def redact_secrets_in_text(
    text: str,
    *,
    secrets: Iterable[str] = (),
    config: Any = None,
) -> str:
    """Mask URL query/S3 keys, auth headers, configured secrets, IBKR account IDs, and Telegram bot paths."""
    if not text:
        return ""
    extra_secrets: list[str] = list(secrets)
    for raw_acct in (
        getattr(config, "IBKR_ACCOUNT_ID", None) if config is not None else None,
        os.environ.get("IBKR_ACCOUNT_ID"),
    ):
        if isinstance(raw_acct, str) and len(raw_acct.strip()) >= 4:
            extra_secrets.append(raw_acct.strip())
    return redact_text(
        str(text),
        secrets=extra_secrets,
        mask_bot_id=True,
        include_config_secrets=True,
        config=config,
    )


def _redact_structure(value: Any, *, config: Any = None) -> Any:
    """Recursively scrub credentials from embed dicts, lists, and tuples."""
    if isinstance(value, str):
        return redact_secrets_in_text(value, config=config)
    if isinstance(value, dict):
        return {k: _redact_structure(v, config=config) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_structure(v, config=config) for v in value]
    if isinstance(value, tuple):
        return tuple(_redact_structure(v, config=config) for v in value)
    return value


def _default_now() -> datetime:
    sched = sys.modules.get("stock_agent.scheduler")
    if sched is not None and hasattr(sched, "_now_utc"):
        return sched._now_utc()
    return datetime.now(timezone.utc)


def _parse_dt(val: str | None) -> datetime | None:
    if not val:
        return None
    dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


def coerce_severity(value: Severity | str | Any) -> Severity:
    if isinstance(value, Severity):
        return value
    raw = str(getattr(value, "value", value)).strip().lower()
    if raw in ("critical", "crit", "error", "fatal", "high"):
        return Severity.CRITICAL
    if raw in ("warning", "warn", "medium"):
        return Severity.WARNING
    return Severity.INFO


class AlertCategory(StrEnum):
    GENERAL = "general"
    ORDER_REJECTED = "order_rejected"
    STOP_MISSING = "stop_missing"
    STOP_FILLED = "stop_filled"
    RECONCILE_DIFF = "reconcile_diff"
    INPUT_HEALTH = "input_health"
    SKIPPED_CYCLE = "skipped_cycle"
    UNHANDLED_EXCEPTION = "unhandled_exception"
    TRADE_FILL = "trade_fill"
    NEWS_REACTION = "news_reaction"
    OPTION_STRUCTURE = "option_structure"
    NORMALISE = "normalise"
    RISK_BLOCK = "risk_block"
    LIFECYCLE = "lifecycle"
    REPORT = "report"


_SEVERITY_RANK = {
    Severity.CRITICAL: 0,
    Severity.WARNING: 1,
    Severity.INFO: 2,
}

_SEVERITY_COLOR = {
    Severity.CRITICAL: 0xEF4444,
    Severity.WARNING: 0xF59E0B,
    Severity.INFO: 0x3B82F6,
}


@dataclass
class AlertEvent:
    event_id: str
    created_at: datetime
    severity: Severity
    title: str
    body: str
    key: str | None = None
    category: AlertCategory = AlertCategory.GENERAL
    channel_key: str = "risk"
    fields: list[tuple[str, str, bool]] = field(default_factory=list)
    embeds: list[dict[str, Any]] = field(default_factory=list)
    resolved: bool = False
    suppressed_before_this: int = 0
    mirror_telegram: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "created_at": self.created_at.isoformat(),
            "severity": self.severity.value,
            "title": self.title,
            "body": self.body,
            "key": self.key,
            "category": self.category.value,
            "channel_key": self.channel_key,
            "fields": [list(f) for f in self.fields],
            "embeds": self.embeds,
            "resolved": self.resolved,
            "suppressed_before_this": self.suppressed_before_this,
            "mirror_telegram": self.mirror_telegram,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AlertEvent:
        return cls(
            event_id=str(data["event_id"]),
            created_at=_parse_dt(data.get("created_at")) or _default_now(),
            severity=coerce_severity(data.get("severity", "info")),
            title=str(data.get("title", "")),
            body=str(data.get("body", "")),
            key=data.get("key"),
            category=AlertCategory(data.get("category", "general"))
            if data.get("category") in AlertCategory._value2member_map_
            else AlertCategory.GENERAL,
            channel_key=str(data.get("channel_key", "risk")),
            fields=[(str(f[0]), str(f[1]), bool(f[2])) for f in (data.get("fields") or []) if len(f) >= 3],
            embeds=list(data.get("embeds") or []),
            resolved=bool(data.get("resolved", False)),
            suppressed_before_this=int(data.get("suppressed_before_this", 0)),
            mirror_telegram=data.get("mirror_telegram"),
        )


@dataclass
class OutboxItem:
    event: AlertEvent
    attempts: int = 0
    next_attempt_at: datetime = field(default_factory=_default_now)
    last_error: str | None = None
    discord_done: bool = False
    telegram_done: bool = False
    # risk on B6 (4): the full identity of a probe / hold incident page (in memory only: an
    # item re-loaded from disk carries none, so its delivery never suppresses a later page)
    incident_identity: str | None = None
    page_digest: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event": self.event.to_dict(),
            "attempts": self.attempts,
            "next_attempt_at": self.next_attempt_at.isoformat(),
            "last_error": self.last_error,
            "discord_done": self.discord_done,
            "telegram_done": self.telegram_done,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OutboxItem:
        ev = AlertEvent.from_dict(data["event"])
        return cls(
            event=ev,
            attempts=int(data.get("attempts", 0)),
            next_attempt_at=_parse_dt(data.get("next_attempt_at")) or ev.created_at,
            last_error=data.get("last_error"),
            discord_done=bool(data.get("discord_done", False)),
            telegram_done=bool(data.get("telegram_done", False)),
        )


@dataclass
class DedupState:
    first_seen_at: datetime
    last_sent_at: datetime
    severity: Severity
    suppressed_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "first_seen_at": self.first_seen_at.isoformat(),
            "last_sent_at": self.last_sent_at.isoformat(),
            "severity": self.severity.value,
            "suppressed_count": self.suppressed_count,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DedupState:
        now = _default_now()
        return cls(
            first_seen_at=_parse_dt(data.get("first_seen_at")) or now,
            last_sent_at=_parse_dt(data.get("last_sent_at")) or now,
            severity=coerce_severity(data.get("severity", "warning")),
            suppressed_count=int(data.get("suppressed_count", 0)),
        )


class AlertService:
    """Non-blocking alert bus with deduplication, persistent outbox and plain-English formatters."""

    def __init__(
        self,
        config: Config | None = None,
        *,
        discord: DiscordReporter | None = None,
        telegram: TelegramReporter | None = None,
        journal: Any | None = None,
        outbox_path: Path | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config or Config()
        self.discord = discord or DiscordReporter(self.config)
        self.telegram = telegram or TelegramReporter(self.config)
        self.journal = journal
        self._clock = clock or _default_now
        data_dir = Path(getattr(self.config, "DATA_DIR", None) or os.environ.get("STOCK_DATA_DIR", "data/stock_agent"))
        self.outbox_path = Path(outbox_path) if outbox_path is not None else (data_dir / "alert_outbox.json")

        self.outbox: list[OutboxItem] = []
        self.active_keys: dict[str, DedupState] = {}
        self.blocked_buys: dict[str, dict[str, Any]] = {}
        self.options_sessions: dict[str, dict[str, Any]] = {}
        self.blocked_option_ideas: dict[str, dict[str, Any]] = {}
        self.options_live_panel_state: dict[str, str] = {}
        self._in_flight_ids: set[str] = set()
        self._discord_halted_until: datetime | None = None
        self._load()

    def __call__(
        self,
        severity: Severity | str,
        title: str,
        body: str,
        key: str | None = None,
        **kwargs: Any,
    ) -> bool:
        return self.alert(severity, title, body, key=key, **kwargs)

    @property
    def critical_remind_sec(self) -> int:
        return int(getattr(self.config, "ALERT_CRITICAL_REMIND_SEC", 3600))

    @property
    def warning_cooldown_sec(self) -> int:
        return int(getattr(self.config, "ALERT_WARNING_COOLDOWN_SEC", 14400))

    @property
    def info_cooldown_sec(self) -> int:
        return int(getattr(self.config, "ALERT_INFO_COOLDOWN_SEC", 3600))

    @property
    def max_outbox_items(self) -> int:
        return int(getattr(self.config, "ALERT_OUTBOX_MAX_ITEMS", 200))

    def _cooldown_for(self, severity: Severity) -> int:
        if severity == Severity.CRITICAL:
            return self.critical_remind_sec
        if severity == Severity.WARNING:
            return self.warning_cooldown_sec
        return self.info_cooldown_sec

    def _load(self) -> None:
        if not self.outbox_path.exists():
            return
        try:
            raw = json.loads(self.outbox_path.read_text(encoding="utf-8"))
            self.outbox = [OutboxItem.from_dict(x) for x in raw.get("outbox", [])]
            self.active_keys = {
                str(k): DedupState.from_dict(v)
                for k, v in (raw.get("active_keys") or {}).items()
            }
            loaded_blocked: dict[str, dict[str, Any]] = {}
            for day_k, state_v in (raw.get("blocked_buys") or {}).items():
                if not isinstance(state_v, dict):
                    continue
                seen_raw = state_v.get("seen") or []
                seen_clean = [str(x) for x in seen_raw if x]
                loaded_blocked[str(day_k)[:10]] = {
                    "seen": list(dict.fromkeys(seen_clean)),
                    "sent_count": max(0, int(state_v.get("sent_count", 0) or 0)),
                    "overflow_count": max(0, int(state_v.get("overflow_count", 0) or 0)),
                    "overflow_emitted": bool(state_v.get("overflow_emitted", False)),
                }
            self.blocked_buys = _prune_blocked_buy_sessions(loaded_blocked)
            loaded_opt_sessions: dict[str, dict[str, Any]] = {}
            for day_k, st_v in (raw.get("options_sessions") or {}).items():
                if not isinstance(st_v, dict):
                    continue
                loaded_opt_sessions[str(day_k)[:10]] = {
                    "posts_sent": max(0, int(st_v.get("posts_sent", 0) or 0)),
                    "last_post_at": str(st_v["last_post_at"]) if st_v.get("last_post_at") else None,
                    "pending_cards": list(st_v.get("pending_cards") or []),
                    "seen_card_keys": list(dict.fromkeys(str(x) for x in (st_v.get("seen_card_keys") or []) if x)),
                }
            self.options_sessions = _prune_blocked_buy_sessions(loaded_opt_sessions)
            loaded_opt_blocked: dict[str, dict[str, Any]] = {}
            for day_k, st_v in (raw.get("blocked_option_ideas") or {}).items():
                if not isinstance(st_v, dict):
                    continue
                loaded_opt_blocked[str(day_k)[:10]] = {
                    "seen": list(dict.fromkeys(str(x) for x in (st_v.get("seen") or []) if x)),
                    "sent_count": max(0, int(st_v.get("sent_count", 0) or 0)),
                    "overflow_count": max(0, int(st_v.get("overflow_count", 0) or 0)),
                    "overflow_emitted": bool(st_v.get("overflow_emitted", False)),
                }
            self.blocked_option_ideas = _prune_blocked_buy_sessions(loaded_opt_blocked)
            panel_raw = raw.get("options_live_panel_state")
            if isinstance(panel_raw, dict):
                self.options_live_panel_state = {str(k): str(v) for k, v in panel_raw.items() if v}
            if self._prune_active_keys(self._clock()):
                self._save()
        except Exception as e:
            logger.error("Could not read alert outbox %s (%s): %s — starting fresh queue", self.outbox_path, type(e).__name__, redact_secrets_in_text(str(e)))
            self.outbox = []
            self.active_keys = {}
            self.blocked_buys = {}
            self.options_sessions = {}
            self.blocked_option_ideas = {}
            self.options_live_panel_state = {}

    def _save(self) -> None:
        try:
            self.outbox_path.parent.mkdir(parents=True, exist_ok=True)
            self.blocked_buys = _prune_blocked_buy_sessions(self.blocked_buys)
            self.options_sessions = _prune_blocked_buy_sessions(self.options_sessions)
            self.blocked_option_ideas = _prune_blocked_buy_sessions(self.blocked_option_ideas)
            payload: dict[str, Any] = {
                "version": 1,
                "outbox": [item.to_dict() for item in self.outbox],
                "active_keys": {k: v.to_dict() for k, v in self.active_keys.items()},
            }
            if self.blocked_buys:
                payload["blocked_buys"] = self.blocked_buys
            if self.options_sessions:
                payload["options_sessions"] = self.options_sessions
            if self.blocked_option_ideas:
                payload["blocked_option_ideas"] = self.blocked_option_ideas
            if self.options_live_panel_state:
                payload["options_live_panel_state"] = self.options_live_panel_state
            fd, tmp_name = tempfile.mkstemp(
                prefix=".alert_outbox_",
                suffix=".tmp",
                dir=str(self.outbox_path.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, indent=2)
                    fh.flush()
                os.replace(tmp_name, self.outbox_path)
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise
        except Exception as e:
            logger.error("Could not persist alert outbox (%s): %s", type(e).__name__, e)

    def _prune_active_keys(self, now: datetime) -> bool:
        """Expire elapsed one-shot keys and bound active_keys to max_outbox_items."""
        changed = False
        queued_keys = {it.event.key for it in self.outbox if it.event.key}
        stale_crit_sec = max(self.critical_remind_sec * 24, 7 * 86400)

        for k in list(self.active_keys.keys()):
            if k in queued_keys:
                continue
            st = self.active_keys[k]
            elapsed = (now - st.last_sent_at).total_seconds()
            if st.severity != Severity.CRITICAL and elapsed >= self._cooldown_for(st.severity):
                self.active_keys.pop(k, None)
                changed = True
            elif st.severity == Severity.CRITICAL and elapsed >= stale_crit_sec:
                self.active_keys.pop(k, None)
                changed = True

        cap = max(1, self.max_outbox_items)
        while len(self.active_keys) > cap:
            # Prefer dropping non-queued keys first, then lowest severity (INFO -> WARNING -> CRITICAL), then oldest
            victim = min(
                self.active_keys.items(),
                key=lambda kv: (
                    1 if kv[0] in queued_keys else 0,
                    0 if kv[1].severity == Severity.INFO else (1 if kv[1].severity == Severity.WARNING else 2),
                    kv[1].last_sent_at,
                ),
            )[0]
            self.active_keys.pop(victim, None)
            changed = True
        return changed

    def _make_room_for(self, incoming_severity: Severity) -> bool:
        """Ensure room for incoming_severity without ever evicting a higher-severity alert."""
        cap = max(1, self.max_outbox_items)
        if incoming_severity == Severity.INFO:
            evictable = (Severity.INFO,)
        elif incoming_severity == Severity.WARNING:
            evictable = (Severity.INFO, Severity.WARNING)
        else:
            evictable = (Severity.INFO, Severity.WARNING, Severity.CRITICAL)

        while len(self.outbox) >= cap and self.outbox:
            idx_to_drop: int | None = None
            for target_sev in evictable:
                for i, item in enumerate(self.outbox):
                    if item.event.event_id in self._in_flight_ids:
                        continue
                    if item.event.severity == target_sev:
                        idx_to_drop = i
                        break
                if idx_to_drop is not None:
                    break
            if idx_to_drop is None:
                logger.warning(
                    "Alert outbox at cap (%d) with higher-severity items — rejecting %s alert",
                    cap,
                    incoming_severity.value,
                )
                return False
            dropped = self.outbox.pop(idx_to_drop)
            # If the evicted alert never reached Discord and has no remaining queued twin, un-poison its dedupe key
            dkey = dropped.event.key
            if dkey and not dropped.discord_done and not any(it.event.key == dkey for it in self.outbox):
                self.active_keys.pop(dkey, None)
            logger.warning(
                "Alert outbox at cap (%d) — dropped oldest %s alert: %s",
                cap,
                dropped.event.severity.value,
                dropped.event.title,
            )
        return True

    def _record_journal(self, event: AlertEvent, *, suppressed: bool = False) -> None:
        if self.journal is None or not hasattr(self.journal, "append"):
            return
        try:
            self.journal.append(
                "alert",
                event_id=event.event_id,
                severity=event.severity.value,
                category=event.category.value,
                key=event.key,
                title=event.title,
                body=event.body,
                resolved=event.resolved,
                suppressed=suppressed,
            )
        except Exception:
            pass

    def alert(
        self,
        severity: Severity | str,
        title: str,
        body: str,
        key: str | None = None,
        dedupe_window_sec: float | None = None,
        *,
        dedupe_window: float | None = None,
        category: AlertCategory = AlertCategory.GENERAL,
        channel_key: str | None = None,
        fields: Sequence[tuple[str, str, bool]] | None = None,
        embeds: list[dict[str, Any]] | None = None,
        resolved: bool = False,
        mirror_telegram: bool | None = None,
        incident: Any = None,
    ) -> bool:
        """Queue an alert without network I/O. Returns True if queued, False if deduplicated."""
        if dedupe_window_sec is None and dedupe_window is not None:
            dedupe_window_sec = dedupe_window
        sev = coerce_severity(severity)
        clean_title = redact_secrets_in_text(title, config=self.config).strip() or "Stock Agent Notice"
        clean_body = redact_secrets_in_text(body, config=self.config).strip()
        raw_key = key.strip() if isinstance(key, str) and key.strip() else None
        dedup_key = redact_secrets_in_text(raw_key, config=self.config) if raw_key else None
        if dedup_key and not resolved and is_incident_page_key(dedup_key):
            return self._incident_page(sev, clean_title, clean_body, dedup_key, incident,
                                       category=category, channel_key=channel_key, fields=fields,
                                       embeds=embeds, mirror_telegram=mirror_telegram)

        default_channel = "risk" if sev in (Severity.CRITICAL, Severity.WARNING) else "announcements"
        target_channel = channel_key or default_channel
        now = self._clock()
        self._prune_active_keys(now)
        suppressed_count = 0
        prev_key_snapshot: DedupState | None = None
        had_prev_key = False

        if dedup_key:
            state = self.active_keys.get(dedup_key)
            if resolved:
                had_unsent = any(it.event.key == dedup_key and not it.event.resolved for it in self.outbox)
                if had_unsent:
                    self.outbox = [
                        it for it in self.outbox
                        if not (it.event.key == dedup_key and not it.event.resolved)
                    ]
                if state is None and not had_unsent:
                    return False
                suppressed_count = state.suppressed_count if state is not None else 0
                self.active_keys.pop(dedup_key, None)
                sev = Severity.INFO
                clean_title = f"Resolved: {clean_title}"
            else:
                if state is not None:
                    window = float(dedupe_window_sec) if dedupe_window_sec is not None else float(self._cooldown_for(sev))
                    elapsed = (now - state.last_sent_at).total_seconds()
                    # Escalating from WARNING/INFO to CRITICAL bypasses warning cooldown
                    escalated = _SEVERITY_RANK[sev] < _SEVERITY_RANK[state.severity]
                    if not escalated and elapsed < window:
                        state.suppressed_count += 1
                        self._save()
                        return False
                    had_prev_key = True
                    prev_key_snapshot = DedupState(
                        first_seen_at=state.first_seen_at,
                        last_sent_at=state.last_sent_at,
                        severity=state.severity,
                        suppressed_count=state.suppressed_count,
                    )
                    suppressed_count = state.suppressed_count
                    state.last_sent_at = now
                    state.severity = sev
                    state.suppressed_count = 0
                else:
                    self.active_keys[dedup_key] = DedupState(
                        first_seen_at=now,
                        last_sent_at=now,
                        severity=sev,
                        suppressed_count=0,
                    )

        if not self._make_room_for(sev):
            if dedup_key and not resolved:
                if had_prev_key and prev_key_snapshot is not None:
                    self.active_keys[dedup_key] = prev_key_snapshot
                else:
                    self.active_keys.pop(dedup_key, None)
            self._prune_active_keys(now)
            self._save()
            return False

        clean_fields = [
            (
                redact_secrets_in_text(name, config=self.config),
                redact_secrets_in_text(val, config=self.config),
                bool(inl),
            )
            for name, val, inl in (fields or [])
        ]
        clean_embeds = _redact_structure(list(embeds or []), config=self.config)

        event = AlertEvent(
            event_id=f"alrt-{uuid.uuid4().hex[:16]}",
            created_at=now,
            severity=sev,
            title=clean_title,
            body=clean_body,
            key=dedup_key,
            category=category,
            channel_key=target_channel,
            fields=clean_fields,
            embeds=clean_embeds,
            resolved=resolved,
            suppressed_before_this=suppressed_count,
            mirror_telegram=mirror_telegram,
        )
        self.outbox.append(OutboxItem(event=event, next_attempt_at=now))
        self._prune_active_keys(now)
        self._save()
        self._record_journal(event)
        return True

    def _incident_identity(self, sev: Severity, title: str, body: str, key: str, incident: Any) -> str | None:
        """Risk on B6 (4): the full identity of a probe / hold page, or None (unknown: never
        suppressed). An engine probe page needs the engine's own incident identity (ref,
        attempt, generation, epoch, typed cause, durable status, mark, facts); a session hold
        page is identified by its exact key, title and body."""
        if incident is None and (key.startswith(PROBE_PAGE_KEY_PREFIXES) or key in SCHEDULER_PAGE_KEYS):
            return None                     # tester T1 on B7: the scheduler's pages carry no identity
        try:
            blob = json.dumps({"key": key, "severity": sev.value, "title": title, "body": body,
                               "incident": incident}, sort_keys=True, default=repr)
        except Exception:  # noqa: BLE001 - not renderable = unknown
            return None
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def _incident_page(self, sev: Severity, title: str, body: str, key: str, incident: Any, *,
                       category: AlertCategory, channel_key: str | None,
                       fields: Sequence[tuple[str, str, bool]] | None, embeds: list[dict[str, Any]] | None,
                       mirror_telegram: bool | None) -> bool:
        """Risk on B6 (4) / lead ruling, probe-stop / probe-hold / all-writes-hold keys ONLY:
        no key-only cooldown and no throttle state before delivery. Suppressed only when the
        same full identity was already DELIVERED with an exactly-True ack (recorded in
        ``flush``). An identical page still queued (unsent or retrying with backoff) is not
        queued twice: the queued one reaches the sink, so the repeats stay bounded."""
        ident = self._incident_identity(sev, title, body, key, incident)
        page = hashlib.sha256(json.dumps([key, sev.value, title, body]).encode("utf-8")).hexdigest()
        acked = self.__dict__.setdefault("_incident_acked", {})
        sent = self.__dict__.setdefault("_incident_page_sent", {})
        now = self._clock()
        last = sent.get(key)
        # tester T3: an UNKNOWN-identity page whose exact text was already delivered (True) is
        # re-sent at most once per critical remind interval: a bound, never a tight loop
        same_text_recent = (ident is None and last is not None and last[0] == page
                            and (now - last[1]).total_seconds() < self.critical_remind_sec)
        if (ident is not None and acked.get(key) == ident) or same_text_recent:
            self._record_journal(AlertEvent(event_id=f"alrt-{uuid.uuid4().hex[:16]}", created_at=now, severity=sev,
                                            title=title, body=body, key=key, category=category),
                                 suppressed=True)
            return False
        for it in self.outbox:
            if (it.event.key == key and not it.event.resolved and it.event.body == body
                    and it.event.title == title and it.event.severity == sev
                    and (it.incident_identity == ident or it.page_digest is None)):
                # the same page is queued: it is delivered once (tester on B7: an item reloaded
                # after a restart has no in-memory identity; the identical text coalesces with it)
                return False
        if not self._make_room_for(sev):
            self._save()
            return False
        default_channel = "risk" if sev in (Severity.CRITICAL, Severity.WARNING) else "announcements"
        event = AlertEvent(
            event_id=f"alrt-{uuid.uuid4().hex[:16]}", created_at=now, severity=sev, title=title, body=body,
            key=key, category=category, channel_key=channel_key or default_channel,
            fields=[(redact_secrets_in_text(n, config=self.config), redact_secrets_in_text(v, config=self.config),
                     bool(inl)) for n, v, inl in (fields or [])],
            embeds=_redact_structure(list(embeds or []), config=self.config), mirror_telegram=mirror_telegram)
        self.outbox.append(OutboxItem(event=event, next_attempt_at=now, incident_identity=ident, page_digest=page))
        self._save()
        self._record_journal(event)
        return True

    def emit(self, event: AlertEvent) -> bool:
        """Enqueue a pre-built AlertEvent."""
        return self.alert(
            event.severity,
            event.title,
            event.body,
            key=event.key,
            category=event.category,
            channel_key=event.channel_key,
            fields=event.fields,
            embeds=event.embeds,
            resolved=event.resolved,
            mirror_telegram=event.mirror_telegram,
        )

    def _build_discord_embeds(self, event: AlertEvent, now: datetime) -> list[dict[str, Any]]:
        if event.embeds:
            return event.embeds

        color = 0x10B981 if event.resolved else _SEVERITY_COLOR[event.severity]
        badge = {
            Severity.CRITICAL: "\U0001f6a8 Action Needed",
            Severity.WARNING: "\u26a0\ufe0f Heads Up",
            Severity.INFO: "\u2705 Resolved" if event.resolved else "\u2139\ufe0f Update",
        }[event.severity]

        desc_parts = []
        if event.body:
            desc_parts.append(event.body)
        if event.suppressed_before_this > 0:
            desc_parts.append(
                f"Note: {event.suppressed_before_this} identical notices were grouped since the previous alert."
            )
        delay_sec = (now - event.created_at).total_seconds()
        if delay_sec > 120:
            desc_parts.append(
                f"Delayed delivery: originally raised at {event.created_at.strftime('%Y-%m-%d %H:%M:%S UTC')} "
                "while Discord was unreachable."
            )

        embed_fields = [
            {"name": name, "value": val, "inline": inl}
            for name, val, inl in event.fields
        ]
        embed: dict[str, Any] = {
            "title": f"{badge} — {event.title}",
            "description": "\n\n".join(desc_parts),
            "color": color,
            "timestamp": event.created_at.isoformat(),
            "fields": embed_fields,
        }
        return [embed]

    def _build_telegram_html(self, event: AlertEvent) -> str:
        prefix = {
            Severity.CRITICAL: "\U0001f6a8 <b>CRITICAL</b>",
            Severity.WARNING: "\u26a0\ufe0f <b>WARNING</b>",
            Severity.INFO: "\u2139\ufe0f <b>UPDATE</b>",
        }[event.severity]
        lines = [f"{prefix}: <b>{_escape_html(event.title)}</b>"]
        if event.body:
            lines.append(_escape_html(event.body))
        for name, val, _ in event.fields:
            lines.append(f"• <b>{_escape_html(name)}:</b> {_escape_html(val)}")
        return "\n".join(lines)

    async def flush(self, *, max_items: int = 25, max_budget_sec: float = 8.0) -> int:
        """Drain due outbox items without blocking the main loop for long."""
        if not self.outbox:
            return 0

        start_ts = self._clock()
        delivered_count = 0
        changed = False

        # Snapshot due items as object references (CRITICAL first, FIFO within severity)
        indexed_due = [
            (idx, item)
            for idx, item in enumerate(self.outbox)
            if item.next_attempt_at <= self._clock()
        ]
        indexed_due.sort(key=lambda pair: (_SEVERITY_RANK[pair[1].event.severity], pair[0]))

        remove_ids: set[str] = set()
        deferred: Exception | None = None

        for _, item in indexed_due[:max_items]:
            now = self._clock()
            if (now - start_ts).total_seconds() >= max_budget_sec:
                break
            ev = item.event
            # Skip if superseded/evicted during a previous await
            if not any(x.event.event_id == ev.event_id for x in self.outbox):
                continue
            # risk on B7 (D4): single-flight for an incident page: a concurrent flush never
            # sends an item another flush is already delivering (checked BEFORE admission)
            if (ev.event_id in self._in_flight_ids and ev.key and not ev.resolved
                    and is_incident_page_key(ev.key)):
                continue

            if ev.channel_key.startswith("options:"):
                fb_key = ev.channel_key.split(":", 1)[1]
                ch_id = self.discord.options_channel(fb_key) or self.discord.channels.get("risk", "")
            elif ev.channel_key in ("daily_pnl", "daily_summary", "weekly_eli5", "announcements"):
                ch_id = (
                    self.discord.channels.get(ev.channel_key)
                    or (
                        self.discord.channels.get("daily_pnl")
                        if ev.channel_key in ("daily_summary", "weekly_eli5")
                        else ""
                    )
                    or self.discord.channels.get("announcements", "")
                )
            else:
                ch_id = self.discord.channels.get(ev.channel_key) or self.discord.channels.get("risk", "")
            has_discord = bool(self.discord.token and ch_id)
            want_telegram = bool(
                self.telegram.enabled
                and (
                    ev.mirror_telegram is True
                    or (ev.mirror_telegram is None and ev.severity == Severity.CRITICAL)
                )
            )
            if not has_discord and not want_telegram:
                # No configured sink: do not falsely claim delivery
                continue

            self._in_flight_ids.add(ev.event_id)
            # risk on B7 (D1-D3): an incident page (probe-stop / probe-hold / all-writes /
            # interlock) counts a sink as done only on its raw result being exactly True, backs
            # off on every not-True result on every sink combination, and a raising sink is
            # handled per item (the rest still drains; housekeeping runs before any re-raise)
            fam = bool(ev.key) and not ev.resolved and is_incident_page_key(ev.key)

            def _tg(r: Any, fam: bool = fam) -> Any:
                return r is True if fam else r
            try:
                permanent_discord_failure = False

                # 1. Discord delivery
                if has_discord and not item.discord_done:
                    if self._discord_halted_until and now < self._discord_halted_until:
                        item.next_attempt_at = self._discord_halted_until
                        changed = True
                        if want_telegram and not item.telegram_done:
                            item.telegram_done = _tg(await self.telegram.send_message(self._build_telegram_html(ev)))
                        continue

                    is_crit = ev.severity == Severity.CRITICAL and not ev.resolved
                    content, mentions = (
                        self.discord.build_critical_mention(ev.title)
                        if is_crit
                        else (None, {"parse": []})
                    )
                    embeds = self._build_discord_embeds(ev, now)
                    try:
                        outcome = await self.discord.send_payload_once(
                            ch_id,
                            content=content,
                            embeds=embeds,
                            allowed_mentions=mentions,
                        )
                    except Exception:
                        if not fam:
                            raise
                        # risk on B7 (D1/D3): a raising Discord sink is a not-acked result for an
                        # incident page: back off and still try the Telegram mirror
                        logger.warning("Discord sink raised on incident page %s; backing off", ev.key)
                        outcome = SendOutcome(ok=False, error="sink_raised")

                    if (outcome.ok is True) if fam else outcome.ok:
                        item.discord_done = True
                        changed = True
                    elif outcome.status_code == 429:
                        wait_s = outcome.retry_after_sec or 1.0
                        remaining_budget = max_budget_sec - (self._clock() - start_ts).total_seconds()
                        if wait_s <= 2.0 and wait_s < remaining_budget:
                            await asyncio.sleep(wait_s)
                            outcome2 = await self.discord.send_payload_once(
                                ch_id,
                                content=content,
                                embeds=embeds,
                                allowed_mentions=mentions,
                            )
                            if (outcome2.ok is True) if fam else outcome2.ok:
                                item.discord_done = True
                                changed = True
                            else:
                                item.attempts += 1
                                item.last_error = redact_secrets_in_text(outcome2.error)
                                item.next_attempt_at = self._clock() + timedelta(
                                    seconds=min(outcome2.retry_after_sec or 10.0, 300.0)
                                )
                                changed = True
                                continue
                        else:
                            item.attempts += 1
                            item.last_error = "rate_limited"
                            item.next_attempt_at = self._clock() + timedelta(seconds=min(wait_s, 300.0))
                            changed = True
                            continue
                    elif outcome.auth_error:
                        # Protect against Discord 10k/10min invalid-request IP ban
                        self._discord_halted_until = self._clock() + timedelta(seconds=600)
                        item.attempts += 1
                        item.last_error = redact_secrets_in_text(outcome.error)
                        item.next_attempt_at = self._discord_halted_until
                        changed = True
                        if want_telegram and not item.telegram_done:
                            item.telegram_done = _tg(await self.telegram.send_message(self._build_telegram_html(ev)))
                        continue
                    elif outcome.permanent_error:
                        logger.error(
                            "Dropping malformed Discord alert %s: %s",
                            ev.title,
                            redact_secrets_in_text(outcome.error),
                        )
                        permanent_discord_failure = True
                        item.last_error = redact_secrets_in_text(outcome.error)
                        changed = True
                        if fam:
                            # risk on B7 (D1): an incident page is never dropped unacked: kept,
                            # backing off, the other sink still tried
                            permanent_discord_failure = False
                            item.attempts += 1
                            item.next_attempt_at = self._clock() + timedelta(
                                seconds=min(15 * (2 ** max(0, item.attempts - 1)), 900))
                            if want_telegram and not item.telegram_done:
                                item.telegram_done = _tg(await self.telegram.send_message(
                                    self._build_telegram_html(ev)))
                            continue
                    else:
                        item.attempts += 1
                        backoff = min(15 * (2 ** max(0, item.attempts - 1)), 900)
                        item.last_error = redact_secrets_in_text(outcome.error)
                        item.next_attempt_at = self._clock() + timedelta(seconds=backoff)
                        changed = True
                        if want_telegram and not item.telegram_done:
                            item.telegram_done = _tg(await self.telegram.send_message(self._build_telegram_html(ev)))
                        continue

                # 2. Optional Telegram mirror
                if want_telegram and not item.telegram_done:
                    ok_tg = _tg(await self.telegram.send_message(self._build_telegram_html(ev)))
                    if ok_tg:
                        item.telegram_done = True
                        changed = True
                    elif fam:
                        # risk on B7 (D1): a not-True mirror result advances the attempt count
                        # and backs off (Telegram-only, or after Discord already succeeded)
                        item.attempts += 1
                        item.last_error = "telegram_not_acked"
                        item.next_attempt_at = self._clock() + timedelta(
                            seconds=min(15 * (2 ** max(0, item.attempts - 1)), 900))
                        changed = True
                    elif item.attempts >= 2:
                        changed = True

                discord_ok = item.discord_done if has_discord else False
                telegram_ok = item.telegram_done if want_telegram else False

                if fam:
                    # risk on B7 (D1): delivered only with an exactly-True ack from EACH configured
                    # sink; otherwise kept (the failing branch above set the backoff). The
                    # incident identity is remembered only then.
                    if ((not has_discord or item.discord_done is True)
                            and (not want_telegram or item.telegram_done is True)):
                        remove_ids.add(ev.event_id)
                        self.outbox = [x for x in self.outbox if x.event.event_id != ev.event_id]
                        delivered_count += 1
                        changed = True
                        if item.incident_identity is not None:
                            self.__dict__.setdefault("_incident_acked", {})[ev.key] = item.incident_identity
                        if item.page_digest is not None:
                            self.__dict__.setdefault("_incident_page_sent", {})[ev.key] = (item.page_digest,
                                                                                            self._clock())
                elif permanent_discord_failure and not telegram_ok:
                    # Permanently rejected by Discord and not delivered elsewhere: drop without counting as delivered
                    remove_ids.add(ev.event_id)
                    if ev.key and not any(
                        x.event.key == ev.key and x.event.event_id != ev.event_id for x in self.outbox
                    ):
                        self.active_keys.pop(ev.key, None)
                    changed = True
                elif (not has_discord or item.discord_done or permanent_discord_failure) and (
                    not want_telegram or item.telegram_done or item.attempts >= 2
                ):
                    if discord_ok or telegram_ok:
                        remove_ids.add(ev.event_id)
                        delivered_count += 1
                        changed = True
            except Exception as e:
                # risk on B6 (4) / B7 (D3): a sink that RAISES on an incident page backs off like
                # a not-True delivery, per item; the rest of the pass still drains and the
                # remove / persist housekeeping runs; the error is re-raised only after that.
                # Other alerts: unchanged (immediate re-raise)
                if not fam:
                    raise
                item.attempts += 1
                item.last_error = "sink_raised"
                item.next_attempt_at = self._clock() + timedelta(
                    seconds=min(15 * (2 ** max(0, item.attempts - 1)), 900))
                changed = True
                deferred = deferred or e
            finally:
                self._in_flight_ids.discard(ev.event_id)

        if remove_ids:
            self.outbox = [it for it in self.outbox if it.event.event_id not in remove_ids]

        if self._prune_active_keys(self._clock()):
            changed = True

        if changed:
            self._save()
        if deferred is not None:
            raise deferred
        return delivered_count

    async def alert_and_flush(
        self,
        severity: Severity | str,
        title: str,
        body: str,
        key: str | None = None,
        **kwargs: Any,
    ) -> bool:
        queued = self.alert(severity, title, body, key=key, **kwargs)
        if queued:
            await self.flush(max_items=5, max_budget_sec=4.0)
        return queued

    # ── Mandatory operator alert rules (plain English for the owner) ──

    def alert_order_rejected(
        self,
        symbol: str,
        side: str,
        qty: Any,
        reason: str,
        *,
        order_type: str = "stock",
    ) -> bool:
        sym = str(symbol).upper()
        side_word = str(side).lower()
        body = (
            f"The broker turned down our {order_type} {side_word} order for {qty} {sym}. "
            f"Reason given: {redact_secrets_in_text(reason)}."
        )
        return self.alert(
            Severity.CRITICAL,
            f"Order rejected for {sym}",
            body,
            key=f"order_rejected:{sym}:{side_word}:{order_type}",
            category=AlertCategory.ORDER_REJECTED,
            channel_key="risk",
        )

    def alert_missing_stop(
        self,
        symbol: str,
        qty: Any,
        reason: str,
        *,
        auto_repaired: bool = False,
        stop_price: Any = None,
    ) -> bool:
        sym = str(symbol).upper()
        if auto_repaired:
            price_note = f" at ${float(stop_price):,.2f}" if stop_price is not None else ""
            body = (
                f"{sym} ({qty} shares) did not have an active stop-loss order at the broker ({reason}). "
                f"The bot placed a fresh protective stop order{price_note}."
            )
            return self.alert(
                Severity.WARNING,
                f"Replaced missing stop on {sym}",
                body,
                key=f"stop_repaired:{sym}",
                category=AlertCategory.STOP_MISSING,
                channel_key="risk",
            )
        body = (
            f"{sym} ({qty} shares) is currently open WITHOUT a working stop-loss order at the broker. "
            f"Why: {redact_secrets_in_text(reason)}. Please check the account."
        )
        return self.alert(
            Severity.CRITICAL,
            f"Unprotected position: {sym} has no broker stop",
            body,
            key=f"stop_missing:{sym}",
            category=AlertCategory.STOP_MISSING,
            channel_key="risk",
        )

    def alert_stop_filled(
        self,
        symbol: str,
        qty: Any,
        fill_price: float,
        *,
        realized_pnl: float | None = None,
        hold_days: int | None = None,
        order_id: str | None = None,
    ) -> bool:
        sym = str(symbol).upper()
        pnl_sentence = ""
        if realized_pnl is not None:
            word = "gain" if realized_pnl >= 0 else "loss"
            pnl_sentence = f" Realized {word}: ${abs(realized_pnl):,.2f}."
        held_sentence = f" Held for {hold_days} days." if hold_days is not None else ""
        body = (
            f"The broker's protective stop-loss sold {qty} shares of {sym} at ${fill_price:,.2f}."
            f"{pnl_sentence}{held_sentence}"
        )
        key = f"stop_filled:{sym}:{order_id}" if order_id else None
        return self.alert(
            Severity.WARNING,
            f"Stop-loss triggered on {sym}",
            body,
            key=key,
            category=AlertCategory.STOP_FILLED,
            channel_key="trades",
            mirror_telegram=True,
        )

    def alert_reconcile_diffs(self, diffs: Iterable[Any]) -> int:
        """Raise plain-English alerts for every non-info reconcile difference."""
        diff_list = list(diffs or [])
        queued = 0
        for d in diff_list:
            sev = coerce_severity(getattr(d, "severity", "warning"))
            if sev == Severity.INFO:
                continue
            kind = str(getattr(getattr(d, "kind", ""), "value", getattr(d, "kind", "diff")))
            sym = getattr(d, "symbol", None) or "ACCOUNT"
            expl = getattr(d, "explanation", "") or "No matching broker activity found."
            action = getattr(d, "action", "")
            ledger_val = getattr(d, "ledger", None)
            broker_val = getattr(d, "broker", None)

            if kind == "short_stock":
                title = f"Unexpected short position in {sym}"
                body = (
                    f"The broker shows a short stock position in {sym} ({broker_val} shares), "
                    f"which is against our long-only stock rule. {expl}"
                )
                sev = Severity.CRITICAL
            else:
                title = f"Account sync difference on {sym} ({kind.replace('_', ' ')})"
                body = (
                    f"Our local record had `{ledger_val}` while the broker reports `{broker_val}`. "
                    f"{expl}" + (f" Action taken: {action}." if action else "")
                )

            if self.alert(
                sev,
                title,
                body,
                key=f"reconcile:{kind}:{sym}",
                category=AlertCategory.RECONCILE_DIFF,
                channel_key="risk",
            ):
                queued += 1
        return queued

    def alert_input_health(
        self,
        provider: str,
        capability: str,
        state: str,
        *,
        reason: str = "",
        required_for_trading: bool = False,
    ) -> bool:
        st = str(state).strip().lower()
        key = f"input:{provider}:{capability}"
        if st in ("healthy", "ok"):
            return self.alert(
                Severity.INFO,
                f"{provider} ({capability}) is working again",
                f"Connection to {provider} {capability} recovered.",
                key=key,
                category=AlertCategory.INPUT_HEALTH,
                channel_key="risk",
                resolved=True,
            )
        if st == "missing_key":
            return self.alert(
                Severity.WARNING,
                f"Options data key missing: {provider}",
                (
                    f"{provider} is enabled in configuration, but its API credential is not set. "
                    f"Options signals from {provider} are latched off until restart; "
                    "existing option exits and stock trading continue normally."
                ),
                key=f"input:{provider}:missing_key",
                category=AlertCategory.INPUT_HEALTH,
                channel_key="risk",
            )
        if st in ("disabled", "absent", "unknown"):
            return False

        sev = Severity.CRITICAL if (required_for_trading and st == "unhealthy") else Severity.WARNING
        impact = (
            "New entries that depend on this data are paused until it recovers; existing stops and exits still work."
            if required_for_trading
            else "The bot is continuing with backup sources and noting the gap in your daily brief."
        )
        why = f" Last error: {redact_secrets_in_text(reason)}." if reason else ""
        return self.alert(
            sev,
            f"Data source issue: {provider} ({capability}) is {st}",
            f"{provider} {capability} is currently {st}.{why} {impact}",
            key=key,
            category=AlertCategory.INPUT_HEALTH,
            channel_key="risk",
        )

    def handle_health_transition(self, status: Any, old_state: Any = None) -> bool:
        """Listener compatible with ``ProviderHealthRegistry.register_listener``."""
        provider = str(getattr(status, "provider", "unknown"))
        capability = str(getattr(status, "capability", "api"))
        raw_state = getattr(status, "state", "degraded")
        state_val = str(getattr(raw_state, "value", raw_state))
        latched_reason = str(getattr(status, "latched_reason", "") or "")
        if latched_reason == "missing_key":
            state_val = "missing_key"
        reason = str(getattr(status, "last_error_summary", "") or "")
        required = bool(getattr(status, "required_for_trading", False))
        return self.alert_input_health(
            provider,
            capability,
            state_val,
            reason=reason,
            required_for_trading=required,
        )

    def alert_skipped_cycle(self, job_name: str, reason: str, *, session_date: str | None = None) -> bool:
        day = session_date or self._clock().strftime("%Y-%m-%d")
        clean_job = job_name.replace("_", " ")
        return self.alert(
            Severity.WARNING,
            f"Skipped scheduled step: {clean_job}",
            f"The bot skipped `{clean_job}` because: {redact_secrets_in_text(reason)}.",
            key=f"skipped:{job_name}:{day}",
            category=AlertCategory.SKIPPED_CYCLE,
            channel_key="risk",
        )

    def alert_unhandled_exception(
        self,
        where: str,
        exc: BaseException | str,
        *,
        critical: bool = True,
    ) -> bool:
        exc_type = type(exc).__name__ if isinstance(exc, BaseException) else "Error"
        msg = redact_secrets_in_text(str(exc)) or exc_type
        sev = Severity.CRITICAL if critical else Severity.WARNING
        return self.alert(
            sev,
            f"Unexpected error in {where}",
            f"`{exc_type}` occurred during {where}: {msg[:500]}",
            key=f"exc:{where}:{exc_type}",
            category=AlertCategory.UNHANDLED_EXCEPTION,
            channel_key="risk",
        )

    def alert_deploy_event(
        self,
        event: str,
        commit_sha: str,
        *,
        reason: str = "",
        rollback: bool = False,
    ) -> bool:
        """Alert on in-place deploy or automatic rollback (DECISIONS B5)."""
        short_sha = str(commit_sha)[:12]
        if rollback:
            body = (
                f"An update failed its startup health check and was rolled back automatically to `{short_sha}`. "
                f"{redact_secrets_in_text(reason)}".strip()
            )
            return self.alert(
                Severity.CRITICAL,
                f"Update rolled back to {short_sha}",
                body,
                key=f"deploy:rollback:{short_sha}",
                category=AlertCategory.LIFECYCLE,
                channel_key="risk",
            )
        body = f"Bot updated cleanly to `{short_sha}` ({event}). {redact_secrets_in_text(reason)}".strip()
        return self.alert(
            Severity.INFO,
            f"Updated to {short_sha}",
            body,
            key=f"deploy:ok:{short_sha}",
            category=AlertCategory.LIFECYCLE,
            channel_key="announcements",
        )

    def send_daily_heartbeat_line(
        self,
        *,
        date_str: str | None = None,
        mode: str | None = None,
        note: str = "",
    ) -> bool:
        """Queue one quiet daily proof-of-life line to Discord (#system-logs) by default, even on weekends."""
        now = self._clock()
        day = date_str or now.strftime("%Y-%m-%d")
        run_mode = mode or str(getattr(self.config, "MODE", "PAPER"))
        extra = f" • {note}" if note else ""
        embed = {
            "title": f"\U0001f49a Daily Heartbeat — {day}",
            "description": f"Stock Agent is online and running normally in `{run_mode}` mode ({now.strftime('%H:%M UTC')}{extra}).",
            "color": 0x10B981,
        }
        return self.alert(
            Severity.INFO,
            f"Daily Heartbeat — {day}",
            f"Online in {run_mode} mode.",
            key=f"heartbeat:daily:{day}",
            dedupe_window_sec=72000,
            category=AlertCategory.LIFECYCLE,
            channel_key="system_logs",
            embeds=[embed],
            mirror_telegram=False,
        )

    # ── Intraday news reactions, options structures & first-run normalise ──

    def send_news_reaction(
        self,
        *,
        symbol: str,
        headline: str,
        source: str,
        published_at: datetime | str | None,
        decision: str,
        reason: str,
        conviction: int | None = None,
        action_summary: str | None = None,
        story_id: str | None = None,
    ) -> bool:
        """Plain-English message whenever the bot evaluates a material live news item (DECISIONS A5)."""
        sym = str(symbol).upper()
        dec = str(decision).strip().upper()
        acted = dec not in ("SKIP", "SKIPPED", "DECLINED", "HOLD", "NONE", "NO_ACTION", "REFUSED")

        if isinstance(published_at, datetime):
            time_str = published_at.strftime("%Y-%m-%d %H:%M UTC")
        elif published_at:
            time_str = str(published_at)
        else:
            time_str = "just now"

        outcome_line = action_summary or (
            f"Acted ({dec})" if acted else f"Declined to trade ({dec.lower().replace('_', ' ')})"
        )
        conv_text = f"{conviction}/10" if conviction is not None else "—"
        color = 0x22C55E if acted else 0x6B7280
        title_verb = f"News Trade — {sym}: {dec}" if acted else f"News Checked — {sym}: Passed"

        embed = {
            "title": f"\U0001f4f0 {title_verb}",
            "description": (
                f"**Story:** {headline}\n"
                f"**What we decided:** {outcome_line}\n"
                f"**Why:** {reason}"
            )[:4096],
            "color": color,
            "fields": [
                {"name": "Source", "value": source or "Market News", "inline": True},
                {"name": "Published", "value": time_str, "inline": True},
                {"name": "Conviction", "value": conv_text, "inline": True},
            ],
        }
        ch = "trades" if acted else "market_monitor"
        dedup = f"news_rx:{story_id}" if story_id else None
        return self.alert(
            Severity.INFO,
            title_verb,
            reason,
            key=dedup,
            category=AlertCategory.NEWS_REACTION,
            channel_key=ch,
            embeds=[embed],
            mirror_telegram=acted,
        )

    def send_option_structure_opened(
        self,
        *,
        underlying: str,
        strategy: str,
        legs_summary: str,
        debit_total: float,
        max_loss: float,
        max_profit: float | None = None,
        expiry: str | None = None,
        conviction: int | None = None,
        reason: str = "",
        origin: str = "SCHEDULED",
        structure_id: str | None = None,
        family: str | None = None,
        legs: Sequence[Any] = (),
        qty: int = 1,
        net_premium_usd: float | None = None,
        target_profit_usd: float | None = None,
        breakevens: Sequence[float] = (),
        exit_triggers: Sequence[str] | None = None,
        quote_grade: str | None = None,
        quote_age_s: float | None = None,
        stage: str | None = None,
        equity_usd: float | None = None,
        iv_pctile: float | None = None,
        notes: Sequence[str] | None = None,
        earnings_date: str | date | None = None,
        earnings_cutoff_at: str | None = None,
        broker_name: str | None = None,
        is_paper: bool | None = None,
        read_only: bool = False,
        commission_usd: float | None = None,
        commission_currency: str = "USD",
        commissions_provisional: bool = False,
        coalesce: bool = False,
        session_date: date | str | None = None,
    ) -> bool:
        """Plain-English message when an options trade opens, highlighting exact max loss."""
        from stock_agent.options_reporting import (
            build_option_open_embed,
            options_v2_enabled,
            resolve_broker_and_mode,
        )

        bm = resolve_broker_and_mode(
            broker_name=broker_name,
            is_paper=is_paper,
            read_only=read_only,
            config=self.config,
        )
        eff_broker = broker_name if broker_name is not None else ("ibkr" if bm["broker"] == "ibkr" else None)
        eff_paper = is_paper if is_paper is not None else (bm["is_paper"] if eff_broker is not None else None)

        has_v2_args = (
            any(
                x is not None
                for x in (
                    family,
                    net_premium_usd,
                    target_profit_usd,
                    exit_triggers,
                    quote_grade,
                    stage,
                    notes,
                    earnings_date,
                    earnings_cutoff_at,
                    eff_broker,
                    commission_usd,
                )
            )
            or bool(breakevens)
            or bool(legs)
            or bool(commissions_provisional)
        )
        if options_v2_enabled(self.config) or has_v2_args:
            embed = build_option_open_embed(
                underlying=underlying,
                family=family,
                strategy=strategy,
                legs_summary=legs_summary,
                legs=legs,
                qty=qty,
                net_premium_usd=net_premium_usd,
                debit_total=debit_total,
                max_loss=max_loss,
                max_profit=max_profit,
                target_profit_usd=target_profit_usd,
                breakevens=breakevens,
                expiry=expiry,
                exit_triggers=exit_triggers,
                quote_grade=quote_grade,
                quote_age_s=quote_age_s,
                stage=stage or "probation",
                conviction=conviction,
                reason=reason,
                origin=origin,
                equity_usd=equity_usd,
                iv_pctile=iv_pctile,
                notes=notes,
                earnings_date=earnings_date,
                earnings_cutoff_at=earnings_cutoff_at,
                broker_name=eff_broker,
                is_paper=eff_paper,
                read_only=bm["read_only"],
                commission_usd=commission_usd,
                commission_currency=commission_currency,
                commissions_provisional=commissions_provisional,
                config=self.config,
            )
            card_key = f"opt_open:{structure_id}" if structure_id else None
            return self.queue_option_card(
                embed,
                title=f"Options opened on {str(underlying).upper()}",
                body=str(embed.get("description") or ""),
                card_key=card_key,
                max_loss=max_loss,
                session_date=session_date,
                flush_now=not coalesce,
            )

        sym = str(underlying).upper()
        strat_label = strategy.replace("_", " ").title()
        origin_note = "live news reaction" if str(origin).upper() == "NEWS" else "scheduled research"
        upside_str = f"${max_profit:,.0f}" if max_profit is not None else "Uncapped"

        desc = (
            f"Opened a **{strat_label}** on **{sym}** (from {origin_note}).\n\n"
            f"**Why:** {reason or 'High-conviction directional setup.'}\n"
            f"**Worst-case loss if completely wrong:** **${max_loss:,.0f}** "
            "(risk is strictly capped to the cash paid)."
        )
        fields = [
            {"name": "Contracts", "value": legs_summary, "inline": False},
            {"name": "Cash Paid (Debit)", "value": f"${debit_total:,.0f}", "inline": True},
            {"name": "Max Possible Loss", "value": f"${max_loss:,.0f}", "inline": True},
            {"name": "Target Max Profit", "value": upside_str, "inline": True},
        ]
        if expiry:
            fields.append({"name": "Expiration", "value": str(expiry), "inline": True})
        if conviction is not None:
            fields.append({"name": "Conviction", "value": f"{conviction}/10", "inline": True})

        embed = {
            "title": f"\U0001f3af Options Opened — {sym} ({strat_label})",
            "description": desc,
            "color": 0x3B82F6,
            "fields": fields,
        }
        return self.alert(
            Severity.INFO,
            f"Options opened on {sym}",
            desc,
            key=f"opt_open:{structure_id}" if structure_id else None,
            category=AlertCategory.OPTION_STRUCTURE,
            channel_key="trades",
            embeds=[embed],
            mirror_telegram=True,
        )

    def send_option_structure_closed(
        self,
        *,
        underlying: str,
        strategy: str,
        legs_summary: str,
        realized_pnl: float | None,
        exit_reason: str,
        realized_pnl_pct: float | None = None,
        held_days: int | None = None,
        structure_id: str | None = None,
        family: str | None = None,
        pnl_live_equiv: float | None = None,
        unscorable_reason: str | None = None,
        max_loss: float | None = None,
        entry_net_ps: float | None = None,
        exit_net_ps: float | None = None,
        quote_grade: str | None = None,
        earnings_date: str | date | None = None,
        earnings_cutoff_at: str | None = None,
        broker_name: str | None = None,
        is_paper: bool | None = None,
        read_only: bool = False,
        commission_usd: float | None = None,
        commission_currency: str = "USD",
        commissions_provisional: bool = False,
        emit_breach_alert: bool = True,
        coalesce: bool = False,
        session_date: date | str | None = None,
    ) -> bool:
        """Plain-English message when an options structure closes, with clear exit reason."""
        from stock_agent.options_reporting import (
            R6_MAX_LOSS_BREACH_MULT,
            build_option_close_embed,
            options_v2_enabled,
            resolve_broker_and_mode,
        )

        bm = resolve_broker_and_mode(
            broker_name=broker_name,
            is_paper=is_paper,
            read_only=read_only,
            config=self.config,
        )
        eff_broker = broker_name if broker_name is not None else ("ibkr" if bm["broker"] == "ibkr" else None)
        eff_paper = is_paper if is_paper is not None else (bm["is_paper"] if eff_broker is not None else None)

        has_v2_args = (
            any(
                x is not None
                for x in (
                    family,
                    pnl_live_equiv,
                    unscorable_reason,
                    max_loss,
                    entry_net_ps,
                    exit_net_ps,
                    quote_grade,
                    earnings_date,
                    earnings_cutoff_at,
                    eff_broker,
                    commission_usd,
                )
            )
            or bool(commissions_provisional)
        )
        if options_v2_enabled(self.config) or has_v2_args:
            embed = build_option_close_embed(
                underlying=underlying,
                family=family,
                strategy=strategy,
                legs_summary=legs_summary,
                realized_pnl=realized_pnl,
                pnl_live_equiv=pnl_live_equiv,
                unscorable_reason=unscorable_reason,
                max_loss=max_loss,
                exit_reason=exit_reason,
                realized_pnl_pct=realized_pnl_pct,
                held_days=held_days,
                entry_net_ps=entry_net_ps,
                exit_net_ps=exit_net_ps,
                quote_grade=quote_grade,
                earnings_date=earnings_date,
                earnings_cutoff_at=earnings_cutoff_at,
                broker_name=eff_broker,
                is_paper=eff_paper,
                read_only=bm["read_only"],
                commission_usd=commission_usd,
                commission_currency=commission_currency,
                commissions_provisional=commissions_provisional,
            )
            # R6 mandatory owner bug alert if loss exceeds 1.05x stated max loss
            # (skipped when emit_breach_alert=False so certified_loss_breaches telemetry owns it)
            if emit_breach_alert and max_loss is not None and float(max_loss) > 0:
                ml = float(max_loss)
                raw_f = float(realized_pnl) if realized_pnl is not None else None
                scored_breach = pnl_live_equiv is not None and float(pnl_live_equiv) < -R6_MAX_LOSS_BREACH_MULT * ml
                if (raw_f is not None and raw_f < -R6_MAX_LOSS_BREACH_MULT * ml) or scored_breach:
                    self.alert_option_max_loss_breach(
                        underlying=underlying,
                        family=family or strategy,
                        structure_id=structure_id or "unknown",
                        stated_max_loss=ml,
                        realized_pnl=raw_f if raw_f is not None else float(pnl_live_equiv or 0.0),
                        pnl_live_equiv=float(pnl_live_equiv) if pnl_live_equiv is not None else None,
                    )
            card_key = f"opt_close:{structure_id}" if structure_id else None
            return self.queue_option_card(
                embed,
                title=f"Options closed on {str(underlying).upper()}",
                body=str(embed.get("description") or ""),
                card_key=card_key,
                max_loss=max_loss,
                session_date=session_date,
                flush_now=not coalesce,
            )

        sym = str(underlying).upper()
        strat_label = strategy.replace("_", " ").title()
        if realized_pnl is None:
            desc = (
                f"Closed our **{strat_label}** on **{sym}** (P&L pending stock-book settlement).\n\n"
                f"**Why we closed it:** {exit_reason}"
            )
            result_txt = "⚪ pending settlement"
            won = True
        else:
            won = realized_pnl >= 0
            word = "profit" if won else "loss"
            pct_note = f" ({realized_pnl_pct:+.1%})" if realized_pnl_pct is not None else ""
            desc = (
                f"Closed our **{strat_label}** on **{sym}** for a **${abs(realized_pnl):,.2f} {word}**{pct_note}.\n\n"
                f"**Why we closed it:** {exit_reason}"
            )
            result_txt = f"{'✅' if won else '❌'} ${realized_pnl:+,.2f}{pct_note}"
        fields = [
            {"name": "Contracts", "value": legs_summary, "inline": False},
            {"name": "Result", "value": result_txt, "inline": True},
            {"name": "Exit Rule", "value": exit_reason, "inline": True},
        ]
        if held_days is not None:
            fields.append({"name": "Days Held", "value": str(held_days), "inline": True})

        embed = {
            "title": f"{'📈' if won else '📉'} Options Closed — {sym} ({strat_label})",
            "description": desc,
            "color": 0x22C55E if won else 0xEF4444,
            "fields": fields,
        }
        return self.alert(
            Severity.INFO,
            f"Options closed on {sym}",
            desc,
            key=f"opt_close:{structure_id}" if structure_id else None,
            category=AlertCategory.OPTION_STRUCTURE,
            channel_key="trades",
            embeds=[embed],
            mirror_telegram=True,
        )

    def send_option_structure_rolled(
        self,
        *,
        underlying: str,
        family: str,
        old_legs_summary: str,
        new_legs_summary: str = "",
        closed_realized_pnl: float,
        closed_pnl_live_equiv: float | None = None,
        closed_unscorable_reason: str | None = None,
        new_net_premium_usd: float | None = None,
        new_max_loss: float | None = None,
        new_target_profit_usd: float | None = None,
        new_expiry: str | date | None = None,
        exit_triggers: Sequence[str] | None = None,
        quote_grade: str | None = None,
        atomic: bool = False,
        leg_abandoned: bool = False,
        reason: str = "",
        notes: Sequence[str] | None = None,
        broker_name: str | None = None,
        is_paper: bool | None = None,
        read_only: bool = False,
        commission_usd: float | None = None,
        commission_currency: str = "USD",
        commissions_provisional: bool = False,
        roll_id: str | None = None,
        coalesce: bool = False,
        session_date: date | str | None = None,
    ) -> bool:
        """Plain-English card for an atomic or 2-step options roll (or clean Step-2 skip)."""
        from stock_agent.options_reporting import build_option_roll_embed, resolve_broker_and_mode

        bm = resolve_broker_and_mode(
            broker_name=broker_name,
            is_paper=is_paper,
            read_only=read_only,
            config=self.config,
        )
        eff_broker = broker_name if broker_name is not None else ("ibkr" if bm["broker"] == "ibkr" else None)
        eff_paper = is_paper if is_paper is not None else (bm["is_paper"] if eff_broker is not None else None)

        embed = build_option_roll_embed(
            underlying=underlying,
            family=family,
            old_legs_summary=old_legs_summary,
            new_legs_summary=new_legs_summary,
            closed_realized_pnl=closed_realized_pnl,
            closed_pnl_live_equiv=closed_pnl_live_equiv,
            closed_unscorable_reason=closed_unscorable_reason,
            new_net_premium_usd=new_net_premium_usd,
            new_max_loss=new_max_loss,
            new_target_profit_usd=new_target_profit_usd,
            new_expiry=new_expiry,
            exit_triggers=exit_triggers,
            quote_grade=quote_grade,
            atomic=atomic,
            leg_abandoned=leg_abandoned,
            reason=reason,
            notes=notes,
            broker_name=eff_broker,
            is_paper=eff_paper,
            read_only=bm["read_only"],
            commission_usd=commission_usd,
            commission_currency=commission_currency,
            commissions_provisional=commissions_provisional,
        )
        card_key = f"opt_roll:{roll_id}" if roll_id else None
        return self.queue_option_card(
            embed,
            title=f"Options rolled on {str(underlying).upper()}",
            body=str(embed.get("description") or ""),
            card_key=card_key,
            max_loss=new_max_loss,
            session_date=session_date,
            flush_now=not coalesce,
        )

    def alert_option_assignment(
        self,
        *,
        underlying: str,
        event_kind: str = "assignment",
        option_symbol: str = "",
        shares_delta: int,
        strike: float,
        cash_impact_usd: float | None = None,
        effective_basis_ps: float | None = None,
        follow_up_action: str = "",
        stop_price: float | None = None,
        max_loss_after_usd: float | None = None,
        quote_grade: str | None = None,
        broker_name: str | None = None,
        is_paper: bool | None = None,
        read_only: bool = False,
        commission_usd: float | None = None,
        commission_currency: str = "USD",
        commissions_provisional: bool = False,
        event_id: str | None = None,
    ) -> bool:
        """Critical immediate owner alert for option assignment (OPASN) or exercise (OPEXC) — bypasses routine caps."""
        from stock_agent.options_reporting import (
            build_option_assignment_embed,
            resolve_broker_and_mode,
        )

        bm = resolve_broker_and_mode(
            broker_name=broker_name,
            is_paper=is_paper,
            read_only=read_only,
            config=self.config,
        )
        eff_broker = broker_name if broker_name is not None else ("ibkr" if bm["broker"] == "ibkr" else None)
        eff_paper = is_paper if is_paper is not None else (bm["is_paper"] if eff_broker is not None else None)

        embed = build_option_assignment_embed(
            underlying=underlying,
            event_kind=event_kind,
            option_symbol=option_symbol,
            shares_delta=shares_delta,
            strike=strike,
            cash_impact_usd=cash_impact_usd,
            effective_basis_ps=effective_basis_ps,
            follow_up_action=follow_up_action,
            stop_price=stop_price,
            max_loss_after_usd=max_loss_after_usd,
            quote_grade=quote_grade,
            broker_name=eff_broker,
            is_paper=eff_paper,
            read_only=bm["read_only"],
            commission_usd=commission_usd,
            commission_currency=commission_currency,
            commissions_provisional=commissions_provisional,
        )
        sym = str(underlying).upper()
        kind_lbl = "Exercise" if str(event_kind).lower().startswith("exerc") else "Assignment"
        dedup = f"opt_assign:{event_id or option_symbol or sym}:{shares_delta}"
        return self.alert(
            Severity.CRITICAL,
            f"Option {kind_lbl} on {sym} ({shares_delta:+d} shares)",
            str(embed.get("description") or ""),
            key=dedup,
            dedupe_window_sec=86400,
            category=AlertCategory.OPTION_STRUCTURE,
            channel_key="options:risk",
            embeds=[embed],
            mirror_telegram=True,
        )

    def alert_option_max_loss_breach(
        self,
        *,
        underlying: str,
        family: str,
        structure_id: str,
        stated_max_loss: float,
        realized_pnl: float,
        pnl_live_equiv: float | None = None,
    ) -> bool:
        """Critical R6 bug alert when any closed option trade loses >1.05x stated max loss."""
        from stock_agent.options_reporting import resolve_broker_and_mode

        bm = resolve_broker_and_mode(config=self.config)
        raw_lbl = "paper" if bm["is_paper"] else "broker"
        sym = str(underlying).upper()
        worst = min(float(realized_pnl), float(pnl_live_equiv)) if pnl_live_equiv is not None else float(realized_pnl)
        live_str = f"`${float(pnl_live_equiv):+,.2f}`" if pnl_live_equiv is not None else "`unscorable`"
        mult = abs(worst) / float(stated_max_loss) if stated_max_loss > 0 else 0.0
        body = (
            f"Closed **{family}** (`{structure_id}`) on **{sym}** lost **${abs(worst):,.2f}** "
            f"({raw_lbl} `${realized_pnl:+,.2f}`, live-equiv {live_str}), which is **{mult:.2f}x** "
            f"our stated worst-case max loss of **${stated_max_loss:,.2f}** (> 1.05x R6 bug threshold).\n\n"
            f"**Action taken:** Strategy family `{family}` is immediately **PAUSED** pending payoff/execution investigation."
        )
        return self.alert(
            Severity.CRITICAL,
            f"Options max-loss breach ({mult:.2f}x) — {sym} ({family})",
            body,
            key=f"opt_maxloss_breach:{structure_id}",
            dedupe_window_sec=86400 * 7,
            category=AlertCategory.RISK_BLOCK,
            channel_key="risk",
            mirror_telegram=True,
        )

    # --- IBKR live-operation plain-English alerts (I9..I30) ---

    def alert_ibkr_gateway_down(
        self,
        *,
        reason: str = "",
        error_code: int | str | None = None,
        has_open_positions: bool = False,
    ) -> bool:
        """Critical plain-English alert when IB Gateway / TWS API socket or IBKR upstream connectivity is down."""
        clean_reason = redact_secrets_in_text(str(reason or "").strip(), config=self.config)
        code_note = f" (IBKR code `{error_code}`)" if error_code is not None and str(error_code).strip() else ""
        detail_suffix = f": {clean_reason}" if clean_reason else ""
        pos_line = (
            "Open positions are temporarily unmonitored until the connection recovers.\n\n"
            if has_open_positions
            else "New orders and live stop adjustments are paused until the connection recovers.\n\n"
        )
        body = (
            f"Lost live API connection to IB Gateway{code_note}{detail_suffix}. "
            f"{pos_line}"
            "**What to do:** Check that IB Gateway is running on the trading host and confirm any "
            "pending IB Key login prompt on your phone."
        )
        return self.alert(
            Severity.CRITICAL,
            "Interactive Brokers Gateway disconnected",
            body,
            key="ibkr:gateway_down",
            dedupe_window_sec=1800,
            category=AlertCategory.INPUT_HEALTH,
            channel_key="health",
            mirror_telegram=True,
        )

    def resolve_ibkr_gateway_down(self, *, note: str = "") -> bool:
        clean_note = redact_secrets_in_text(str(note or "").strip(), config=self.config)
        msg = (
            f"IB Gateway API connection is back online and reconciled ({clean_note})."
            if clean_note
            else "IB Gateway API connection is back online and reconciled."
        )
        return self.resolve("ibkr:gateway_down", title="Interactive Brokers Gateway reconnected", body=msg)

    def alert_ibkr_weekly_relogin_needed(self, *, detail: str = "") -> bool:
        """Critical plain-English alert when IBKR's weekly Sunday re-authentication requires IB Key mobile approval."""
        clean_detail = redact_secrets_in_text(str(detail or "").strip(), config=self.config)
        extra = f" ({clean_detail})" if clean_detail else ""
        body = (
            f"Interactive Brokers requires your weekly security re-login{extra}; the bot cannot submit or "
            "manage orders until IB Gateway is authenticated.\n\n"
            "**What to do:** Open the IBKR Mobile app on your phone and tap Approve on the IB Key "
            "push notification (or sign back in to IB Gateway on the server)."
        )
        return self.alert(
            Severity.CRITICAL,
            "Action needed: approve weekly IBKR login on IB Key",
            body,
            key="ibkr:login_needed",
            dedupe_window_sec=3600,
            category=AlertCategory.INPUT_HEALTH,
            channel_key="health",
            mirror_telegram=True,
        )

    def resolve_ibkr_weekly_relogin(self, *, note: str = "") -> bool:
        clean_note = redact_secrets_in_text(str(note or "").strip(), config=self.config)
        msg = (
            f"Interactive Brokers session authenticated and ready ({clean_note})."
            if clean_note
            else "Interactive Brokers session authenticated and ready."
        )
        return self.resolve("ibkr:login_needed", title="Interactive Brokers login confirmed", body=msg)

    def alert_ibkr_market_data_not_live(
        self,
        *,
        quote_grade: str = "delayed",
        error_code: int | str | None = None,
        detail: str = "",
    ) -> bool:
        """Warning when IBKR option/index quotes are not realtime (blocks new option opens per I10/I24)."""
        grade_clean = str(quote_grade or "delayed").strip().lower() or "delayed"
        code_str = str(error_code).strip() if error_code is not None else ""
        clean_detail = redact_secrets_in_text(str(detail or "").strip(), config=self.config)
        if code_str == "10197" or "competing" in clean_detail.lower():
            action = (
                "**What to do:** Close any other open IBKR Mobile, Client Portal, or TWS session "
                "using the same login so IB Gateway regains live streaming quotes."
            )
        else:
            action = (
                "**What to do:** Enable US Equity & Options Add-On Streaming Bundle (OPRA) and Cboe One / "
                "US Index quotes in IBKR Client Portal -> Market Data Subscriptions, and close any competing IBKR login."
            )
        extra = f" ({clean_detail})" if clean_detail else ""
        code_lbl = f" [code `{code_str}`]" if code_str else ""
        body = (
            f"Interactive Brokers is returning **{grade_clean}** market data instead of live streaming quotes{code_lbl}{extra}. "
            "New live option entries are paused until realtime quotes return (existing protective exits still run).\n\n"
            f"{action}"
        )
        return self.alert(
            Severity.WARNING,
            f"Market data not live ({grade_clean}) — new option opens paused",
            body,
            key="ibkr:quote_grade_not_live",
            dedupe_window_sec=7200,
            category=AlertCategory.INPUT_HEALTH,
            channel_key="health",
            mirror_telegram=False,
        )

    def alert_ibkr_day_trade_brake(
        self,
        day_trades_remaining: int | None,
        *,
        symbol: str = "",
    ) -> bool:
        """Warning when PDT day-trades-remaining is <= 1. Silent on -1 / None (unlimited on IBKR SG or >=$25k per I17/I18)."""
        if day_trades_remaining is None:
            return False
        try:
            rem = int(day_trades_remaining)
        except (TypeError, ValueError):
            return False
        if rem < 0 or rem > 1:
            return False
        sym_note = f" (held back `{str(symbol).upper()}`)" if symbol else ""
        body = (
            f"Interactive Brokers reports **{rem}** day trade{'s' if rem != 1 else ''} remaining in the rolling 5-day window{sym_note}. "
            "Same-day round-trip entries are paused so our remaining day trade stays reserved for emergency exits.\n\n"
            "**What to do:** No action required; normal entries resume automatically as the 5-day day-trade window rolls forward."
        )
        return self.alert(
            Severity.WARNING,
            f"Day-trade brake active ({rem} remaining)",
            body,
            key="ibkr:day_trade_brake",
            dedupe_window_sec=14400,
            category=AlertCategory.RISK_BLOCK,
            channel_key="risk",
            mirror_telegram=False,
        )

    def alert_ibkr_usd_cash_guard(
        self,
        *,
        symbol: str = "",
        required_usd: float | None = None,
        settled_usd: float | None = None,
    ) -> bool:
        """Warning when an IBKR debit order is refused because settled USD cash is insufficient (I16/I21)."""
        sym_txt = f" for **{str(symbol).upper()}**" if symbol else ""
        nums = []
        if required_usd is not None:
            nums.append(f"needed `${float(required_usd):,.2f}`")
        if settled_usd is not None:
            nums.append(f"settled USD `${float(settled_usd):,.2f}`")
        num_txt = f" ({', '.join(nums)})" if nums else ""
        body = (
            f"Paused new USD debit order{sym_txt}{num_txt} because settled USD cash is below our safety floor; "
            "the bot never borrows USD silently against non-USD cash.\n\n"
            "**What to do:** Convert SGD or other non-USD cash to USD in IBKR Client Portal (or deposit USD) "
            "before the next entry window."
        )
        return self.alert(
            Severity.WARNING,
            "USD cash guard — convert cash to USD for new entries",
            body,
            key="ibkr:usd_cash_guard",
            dedupe_window_sec=14400,
            category=AlertCategory.RISK_BLOCK,
            channel_key="risk",
            mirror_telegram=False,
        )

    def alert_ibkr_read_only_mode(
        self,
        *,
        reason: str = "",
        has_open_positions: bool = False,
        account_fingerprint: str | None = None,
    ) -> bool:
        """Alert when IBKR boots or falls into read-only mode (I9/I19). Never includes raw account numbers."""
        clean_reason = redact_secrets_in_text(str(reason or "write gate disabled").strip(), config=self.config)
        fp_clean = redact_secrets_in_text(str(account_fingerprint or "").strip(), config=self.config)
        fp_note = f" (account fingerprint `{fp_clean}`)" if fp_clean else ""
        sev = Severity.CRITICAL if has_open_positions else Severity.WARNING
        pos_warn = (
            "**Open positions are NOT being actively exited while in READ-ONLY mode.**\n\n"
            if has_open_positions
            else "Account reads and reconciliation are working, and all order writes are refused.\n\n"
        )
        body = (
            f"Interactive Brokers is running in **READ-ONLY** mode{fp_note}: {clean_reason}. "
            f"{pos_warn}"
            "**What to do:** Verify `IBKR_ALLOW_LIVE=true`, your pinned `IBKR_ACCOUNT_ID`, and contract/entity "
            "handshake settings when you are ready to enable live order writes."
        )
        return self.alert(
            sev,
            "Interactive Brokers in READ-ONLY mode" + (" (positions open)" if has_open_positions else ""),
            body,
            key="ibkr:read_only_mode",
            dedupe_window_sec=14400,
            category=AlertCategory.RISK_BLOCK if has_open_positions else AlertCategory.STARTUP,
            channel_key="risk" if has_open_positions else "health",
            mirror_telegram=bool(has_open_positions),
        )

    def queue_option_card(
        self,
        embed: dict[str, Any],
        *,
        title: str,
        body: str,
        card_key: str | None = None,
        max_loss: float | None = None,
        session_date: date | str | None = None,
        flush_now: bool = True,
    ) -> bool:
        """Queue a routine option trade card with per-pass batching (<=5 embeds) and 8-post/session cap."""
        day_str = _session_day_str(session_date, self._clock)
        st = self.options_sessions.setdefault(
            day_str,
            {"posts_sent": 0, "last_post_at": None, "pending_cards": [], "seen_card_keys": []},
        )
        if card_key and card_key in st["seen_card_keys"]:
            return False
        if card_key:
            st["seen_card_keys"].append(card_key)

        st["pending_cards"].append(
            {
                "title": redact_secrets_in_text(title),
                "body": redact_secrets_in_text(body),
                "card_key": card_key,
                "max_loss": float(max_loss) if max_loss is not None else 0.0,
                "embed": _redact_structure(dict(embed)),
                "queued_at": self._clock().isoformat(),
            }
        )
        if flush_now:
            self.flush_options_card_batch(session_date=day_str, force=False)
        else:
            self._save()
        return True

    def flush_options_card_batch(
        self,
        *,
        session_date: date | str | None = None,
        force: bool = False,
    ) -> bool:
        """Flush queued option cards into 1 Discord message (<=5 embeds).

        Posts 1..8 flush immediately; once >=8 routine posts were sent in this ET session,
        cards coalesce into a 30-minute digest window unless ``force=True`` (e.g. session close).
        """
        from stock_agent.options_reporting import (
            OPTIONS_COALESCE_WINDOW_SEC,
            OPTIONS_MAX_EMBEDS_PER_BATCH,
            OPTIONS_ROUTINE_POST_SESSION_CAP,
            summarize_card_batch_for_discord,
        )

        day_str = _session_day_str(session_date, self._clock)
        st = self.options_sessions.get(day_str)
        if not st or not st.get("pending_cards"):
            return False

        now = self._clock()
        posts_sent = int(st.get("posts_sent", 0) or 0)
        last_post_dt = _parse_dt(st.get("last_post_at"))
        if not force and posts_sent >= OPTIONS_ROUTINE_POST_SESSION_CAP and last_post_dt is not None:
            if (now - last_post_dt).total_seconds() < OPTIONS_COALESCE_WINDOW_SEC:
                self._save()
                return False

        pending = list(st["pending_cards"])
        embeds = summarize_card_batch_for_discord(pending, max_embeds=OPTIONS_MAX_EMBEDS_PER_BATCH)
        first = pending[0]
        if len(pending) == 1:
            msg_title = str(first.get("title") or "Options Desk Trade")
            msg_body = str(first.get("body") or "")
            dedup_key = first.get("card_key")
        else:
            msg_title = f"Options Desk Batch — {len(pending)} trades ({day_str})"
            msg_body = f"Coalesced {len(pending)} options desk trade updates into one post."
            dedup_key = None

        queued = self.alert(
            Severity.INFO,
            msg_title,
            msg_body,
            key=dedup_key,
            category=AlertCategory.OPTION_STRUCTURE,
            channel_key="options:trades",
            embeds=embeds,
            mirror_telegram=(posts_sent < OPTIONS_ROUTINE_POST_SESSION_CAP),
        )
        if queued:
            st["pending_cards"] = []
            st["posts_sent"] = posts_sent + 1
            st["last_post_at"] = now.isoformat()
            self._save()
        return queued

    def alert_blocked_option_idea(
        self,
        underlying: str,
        family: str,
        reason_code: str,
        *,
        detail: str = "",
        scanner_only: bool = False,
        session_date: date | str | None = None,
    ) -> bool:
        """Emit up to 3 plain-English #risk notices per session for confirmed live-news option blocks.

        Routine scanner rejects (``scanner_only=True``) are silently recorded in the Daily Options Brief only.
        """
        if scanner_only:
            return False
        from stock_agent.options_reporting import (
            BLOCKED_OPTION_IDEA_SESSION_CAP,
            get_family_meta,
            humanize_option_block_reason,
        )

        sym = re.sub(r"[^A-Z0-9./-]", "", str(underlying or "").strip().upper())[:16]
        if not sym:
            return False
        meta = get_family_meta(family)
        bucket = str(reason_code or "risk_gate").partition(":")[0].strip().lower() or "risk_gate"
        day_str = _session_day_str(session_date, self._clock)

        state = self.blocked_option_ideas.setdefault(
            day_str,
            {"seen": [], "sent_count": 0, "overflow_count": 0, "overflow_emitted": False},
        )
        dedupe_sig = f"{sym}:{meta.family}:{bucket}"
        if dedupe_sig in state["seen"]:
            return False

        why_plain = humanize_option_block_reason(reason_code)
        extra = f" ({redact_secrets_in_text(detail.strip())})" if detail.strip() else ""
        body = (
            f"Skipped opening a **{meta.label}** on **{sym}** because of **{why_plain}**{extra}. "
            "All blocked option ideas are tallied in tonight's Daily Options Brief."
        )

        if int(state.get("sent_count", 0)) < BLOCKED_OPTION_IDEA_SESSION_CAP:
            state["seen"].append(dedupe_sig)
            state["sent_count"] = int(state.get("sent_count", 0)) + 1
            queued = self.alert(
                Severity.INFO,
                f"Option idea blocked — {sym} ({meta.label})",
                body,
                key=f"blocked_opt:{day_str}:{dedupe_sig}",
                dedupe_window_sec=86400,
                category=AlertCategory.RISK_BLOCK,
                channel_key="options:risk",
                mirror_telegram=False,
            )
            if not queued:
                state["seen"].remove(dedupe_sig)
                state["sent_count"] = max(0, int(state.get("sent_count", 1)) - 1)
                self._save()
                return False
            return True

        state["seen"].append(dedupe_sig)
        state["overflow_count"] = int(state.get("overflow_count", 0)) + 1
        self._save()
        return False

    def flush_blocked_option_overflow(self, session_date: date | str | None = None) -> bool:
        """Emit at most one 'and N more' summary when >3 live-news option ideas were blocked today."""
        from stock_agent.options_reporting import BLOCKED_OPTION_IDEA_SESSION_CAP

        day_str = _session_day_str(session_date, self._clock)
        state = self.blocked_option_ideas.get(day_str)
        if not state:
            return False
        overflow_n = int(state.get("overflow_count", 0) or 0)
        if overflow_n <= 0 or bool(state.get("overflow_emitted", False)):
            return False
        state["overflow_emitted"] = True
        body = (
            f"After the first {BLOCKED_OPTION_IDEA_SESSION_CAP} blocked-option notices in the {day_str} session, "
            f"risk/liquidity gates held back **{overflow_n} more** option idea(s). "
            "Full counts appear in tonight's Daily Options Brief."
        )
        queued = self.alert(
            Severity.INFO,
            f"Blocked option ideas — and {overflow_n} more",
            body,
            key=f"blocked_opt_overflow:{day_str}",
            dedupe_window_sec=172800,
            category=AlertCategory.RISK_BLOCK,
            channel_key="options:risk",
            mirror_telegram=False,
        )
        if not queued and f"blocked_opt_overflow:{day_str}" not in self.active_keys:
            state["overflow_emitted"] = False
            self._save()
            return False
        return queued

    async def upsert_options_live_risk_panel(
        self,
        embeds: list[dict[str, Any]],
        *,
        session_date: date | str | None = None,
        store: Any | None = None,
    ) -> bool:
        """Create once per ET session and PATCH in-place on refreshes (falls back to POST on 404)."""
        from stock_agent.options_reporting import LIVE_PANEL_KV_KEY

        day_str = _session_day_str(session_date, self._clock)
        ch_id = self.discord.options_channel("portfolio") or self.discord.channels.get("daily_pnl", "")
        if not ch_id:
            return False

        state = dict(self.options_live_panel_state)
        if store is not None and hasattr(store, "kv_get"):
            try:
                kv_val = store.kv_get(LIVE_PANEL_KV_KEY)
                if isinstance(kv_val, dict) and kv_val.get("message_id"):
                    state = {str(k): str(v) for k, v in kv_val.items() if v}
            except Exception:
                pass

        existing_msg_id = (
            state.get("message_id")
            if state.get("session_date") == day_str and state.get("channel_id") == ch_id
            else None
        )
        outcome = await self.discord.upsert_live_panel(
            ch_id,
            _redact_structure(list(embeds)),
            message_id=existing_msg_id,
        )
        if outcome.ok and outcome.message_id:
            new_state = {
                "session_date": day_str,
                "channel_id": ch_id,
                "message_id": str(outcome.message_id),
            }
            self.options_live_panel_state = new_state
            self._save()
            if store is not None and hasattr(store, "kv_set"):
                try:
                    store.kv_set(LIVE_PANEL_KV_KEY, new_state)
                except Exception:
                    pass
        return outcome.ok

    def send_normalise_plan(self, steps: Sequence[str], *, session_note: str = "") -> bool:
        """Post the one-time account clean-up plan before executing it (DECISIONS B3)."""
        bullet_list = "\n".join(f"{i}. {s}" for i, s in enumerate(steps, 1)) or "No clean-up actions needed."
        when_line = session_note or "These steps will run automatically five minutes after the next regular market open."
        desc = (
            "Before opening any new trades on the upgraded bot, here is the one-time clean-up plan "
            "to bring the broker account in line with all safety rules:\n\n"
            f"{bullet_list}\n\n"
            f"**When:** {when_line}"
        )
        embed = {
            "title": "\U0001f9f9 Account Clean-Up Plan (First Run)",
            "description": desc[:4096],
            "color": 0xF59E0B,
        }
        return self.alert(
            Severity.INFO,
            "Account clean-up plan",
            desc,
            key="normalise:plan:v1",
            category=AlertCategory.NORMALISE,
            channel_key="announcements",
            embeds=[embed],
            mirror_telegram=True,
        )

    def send_normalise_result(self, results: Sequence[str], *, all_clean: bool = True) -> bool:
        """Post the outcome of the one-time account clean-up (DECISIONS B3)."""
        bullet_list = "\n".join(f"• {r}" for r in results) or "• Account verified clean."
        status_line = (
            "All clean-up steps finished and the account matches our books. Normal trading is now unlocked."
            if all_clean
            else "Clean-up stopped partway through so nothing unsafe happens. New entries remain on hold — see details below."
        )
        embed = {
            "title": (
                "\u2705 Account Clean-Up Complete"
                if all_clean
                else "\U0001f6a8 Account Clean-Up Needs Attention"
            ),
            "description": f"{status_line}\n\n{bullet_list}"[:4096],
            "color": 0x10B981 if all_clean else 0xEF4444,
        }
        sev = Severity.INFO if all_clean else Severity.CRITICAL
        return self.alert(
            sev,
            "Account clean-up result",
            status_line,
            key=None if not all_clean else "normalise:result:v1",
            category=AlertCategory.NORMALISE,
            channel_key="announcements" if all_clean else "risk",
            embeds=[embed],
            mirror_telegram=True,
        )

    def alert_entries_locked(
        self,
        locks: Sequence[Any],
        *,
        session_date: Any = None,
    ) -> bool:
        """Alert when new buy entries are locked, stating exact lock(s) and clear condition(s) (DECISIONS A14c)."""
        lock_list = [x for x in (locks or ()) if x]
        if not lock_list:
            return False

        lines = [format_entry_lock_line(item) for item in lock_list]
        codes: list[str] = []
        for item in lock_list:
            if isinstance(item, dict):
                c = str(item.get("code") or item.get("lock") or "lock")
            elif isinstance(item, str):
                c = item[:32]
            else:
                c = str(getattr(item, "code", None) or getattr(item, "lock", None) or "lock")
            codes.append(c.strip().lower().replace(" ", "_"))
        code_sig = ",".join(sorted(set(codes))) or "locked"

        if session_date is not None and hasattr(session_date, "isoformat"):
            day_str = session_date.isoformat()[:10]
        elif session_date:
            day_str = str(session_date)[:10]
        else:
            day_str = self._clock().strftime("%Y-%m-%d")

        body = (
            "New buy orders are currently on hold (existing stops and protective exits remain active):\n"
            + "\n".join(f"• {ln}" for ln in lines)
        )
        return self.alert(
            Severity.WARNING,
            "New buy entries are locked",
            body,
            key=f"entries_locked:{day_str}:{code_sig}",
            dedupe_window_sec=72000,
            category=AlertCategory.RISK_BLOCK,
            channel_key="risk",
            mirror_telegram=True,
        )

    def alert_margin_trim(
        self,
        excess_pct: Any,
        target_pct: Any = 0.25,
        symbols: Sequence[str] = (),
        in_session: bool = True,
        *,
        reason: str = "",
    ) -> bool:
        """Critical alert when margin safety buffer drops below 15% or broker margin call fires (DECISIONS A13e)."""
        def _to_pct(val: Any, default: float) -> float:
            try:
                f = float(val)
            except (TypeError, ValueError):
                return default
            return f * 100.0 if abs(f) <= 1.5 else f

        cur_pct = _to_pct(excess_pct, 15.0)
        tgt_pct = _to_pct(target_pct, 25.0)
        sym_list = [str(s).upper() for s in (symbols or ()) if s]
        sym_txt = ", ".join(sym_list) if sym_list else "weakest-conviction stock holdings"
        when_txt = (
            "immediately during the open market session"
            if in_session
            else "five minutes after the next regular market open"
        )
        why_txt = f" Trigger: {redact_secrets_in_text(reason)}." if reason else ""
        body = (
            f"Margin safety cushion is at {cur_pct:.1f}% of account equity (below our 15.0% safety floor).{why_txt} "
            f"To prevent a broker liquidation, the bot is trimming {sym_txt} {when_txt} until margin excess "
            f"is back at or above {tgt_pct:.1f}% of equity (shares backing short calls are never touched)."
        )
        day_str = self._clock().strftime("%Y-%m-%d")
        return self.alert(
            Severity.CRITICAL,
            f"Margin buffer low ({cur_pct:.1f}%) — trimming to restore {tgt_pct:.0f}% cushion",
            body,
            key=f"margin_trim:{day_str}:{','.join(sorted(sym_list)) or 'account'}",
            dedupe_window_sec=3600,
            category=AlertCategory.RISK_BLOCK,
            channel_key="risk",
            mirror_telegram=True,
        )

    def alert_blocked_buy(
        self,
        symbol: str,
        code: str,
        reason: str = "",
        *,
        session_date: date | str | Any = None,
        risk_reasons: Sequence[str] = (),
        throttled: bool = False,
        **_: Any,
    ) -> bool:
        """Emit one plain-English #risk notice when an order-stage or open-handoff buy is blocked.

        Dedupes per ``(symbol, canonical_reason, ET session)`` across both displayed and
        overflowed blocks, caps individual notices at 10 per session, and tracks overflow
        durably so ``flush_blocked_buy_overflow`` emits at most one ``and N more`` summary.
        """
        sym = re.sub(r"[^A-Z0-9./-]", "", str(symbol or "").strip().upper())[:16]
        if not sym:
            return False

        classified = _classify_blocked_buy(
            sym,
            code,
            reason,
            risk_reasons=risk_reasons,
            throttled=throttled,
        )
        if classified is None:
            return False

        bucket, body = classified
        day_str = _session_day_str(session_date, self._clock)

        state = self.blocked_buys.setdefault(
            day_str,
            {"seen": [], "sent_count": 0, "overflow_count": 0, "overflow_emitted": False},
        )
        dedupe_pair = f"{sym}:{bucket}"
        if dedupe_pair in state["seen"]:
            return False

        if int(state.get("sent_count", 0)) < BLOCKED_BUY_SESSION_CAP:
            state["seen"].append(dedupe_pair)
            state["sent_count"] = int(state.get("sent_count", 0)) + 1
            queued = self.alert(
                Severity.INFO,
                f"Buy blocked — {sym}",
                body,
                key=f"blocked_buy:{day_str}:{sym}:{bucket}",
                dedupe_window_sec=86400,
                category=AlertCategory.RISK_BLOCK,
                channel_key="risk",
                mirror_telegram=False,
            )
            if not queued:
                state["seen"].remove(dedupe_pair)
                state["sent_count"] = max(0, int(state.get("sent_count", 1)) - 1)
                self._save()
                return False
            return True

        state["seen"].append(dedupe_pair)
        state["overflow_count"] = int(state.get("overflow_count", 0)) + 1
        self._save()
        return False

    def flush_blocked_buy_overflow(
        self,
        session_date: date | str | Any = None,
        *,
        before_session: date | str | Any = None,
    ) -> bool:
        """Emit at most one ``and N more`` #risk summary for completed session(s) above the 10-cap."""
        if before_session is not None:
            cutoff = _session_day_str(before_session, self._clock)
            emitted_any = False
            for prior_day in sorted(k for k in list(self.blocked_buys.keys()) if k < cutoff):
                if self._emit_session_overflow_once(prior_day):
                    emitted_any = True
            return emitted_any

        day_str = _session_day_str(session_date, self._clock)
        return self._emit_session_overflow_once(day_str)

    def _emit_session_overflow_once(self, day_str: str) -> bool:
        state = self.blocked_buys.get(day_str)
        if not state:
            return False
        overflow_n = int(state.get("overflow_count", 0) or 0)
        if overflow_n <= 0 or bool(state.get("overflow_emitted", False)):
            return False

        noun = "buy was" if overflow_n == 1 else "buys were"
        body = (
            f"After the first {BLOCKED_BUY_SESSION_CAP} blocked-buy notices in the {day_str} session, "
            f"risk rules held back additional setups — and {overflow_n} more blocked {noun} skipped. "
            "Full counts appear in the end-of-day Entry Funnel."
        )
        state["overflow_emitted"] = True
        queued = self.alert(
            Severity.INFO,
            f"Blocked buys — and {overflow_n} more",
            body,
            key=f"blocked_buy_overflow:{day_str}",
            dedupe_window_sec=172800,
            category=AlertCategory.RISK_BLOCK,
            channel_key="risk",
            mirror_telegram=False,
        )
        if not queued and f"blocked_buy_overflow:{day_str}" not in self.active_keys:
            state["overflow_emitted"] = False
            self._save()
            return False
        return queued


BLOCKED_BUY_SESSION_CAP = 10
_BLOCKED_BUY_HISTORY_CAP = 14
_ET_ZONE = ZoneInfo("America/New_York")

_CLUSTER_DISPLAY_NAMES: dict[str, str] = {
    "semiconductors": "Semiconductors",
    "megacaptech": "mega-cap technology",
    "chinaadrs": "China ADRs",
    "consumerdiscretionary": "consumer discretionary",
    "healthcare": "healthcare",
    "financials": "financials",
    "energy": "energy",
    "industrials": "industrials",
}

_CLEAN_LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z &/-]{0,31}$")

_RISK_REASON_TOKEN_RE = re.compile(
    r"\b("
    r"sector_cap(?::[A-Za-z][A-Za-z &/-]{0,31})?"
    r"|cluster_cap(?::[A-Za-z][A-Za-z0-9 &/-]{0,31})?"
    r"|theme_cap(?::[A-Za-z][A-Za-z0-9 &/-]{0,31})?"
    r"|issuer_cap(?::[A-Za-z0-9._-]{1,12})?"
    r"|position_count|max_positions"
    r"|price_drift|price_ran_away|gap_drift"
    r"|margin_buffer|margin_call|buying_power_floor|cash_floor|gross_cap|insufficient_buying_power"
    r"|broker_read_only|convert_cash_to_usd|broker_margin_evidence_unavailable|broker_margin_deficit"
    r"|day_trade_reserve|watch_only_position|ibkr_options_desk_only"
    r"|drawdown_pause|drawdown_paused|drawdown_no_new_borrowing|drawdown_throttle"
    r"|sizing_limit|stop_risk_budget|entries_paused"
    r"|conviction_floor|conviction_adjustment|stale_signal"
    r"|near_target|top_up_conviction|top_up_thesis_change|top_up_below_stop|top_up_already_today"
    r")\b",
    re.IGNORECASE,
)

_IGNORED_BLOCKED_BUY_CODES: frozenset[str] = frozenset(
    {
        # Research-stage candidate skips (never reached order stage or open handoff)
        "non_entry_direction",
        "conviction_below_floor",
        "llm_budget",
        "llm_unavailable",
        "llm_malformed",
        "llm_timeout",
        "llm_error",
        "no_tradable_universe",
        "required_source_unavailable",
        "not_tradable",
        "quote_stale_or_unavailable",
        "add_thesis_not_strengthened",
        "add_thesis_not_reaffirmed",
        "handoff_pending",
        # Transient execution holds / retries
        "market_closed",
        "cleanup_pending",
        "books_untrusted",
        "research_inputs_pending",
        "quote_unavailable",
        "risk_controls_unavailable",
        "stale_broker_book",
        "stale_quote",
        "handoff_input_timeout",
        "handoff_input_unavailable",
        "handoff_execution_window_closed",
        # Non-blocked handoffs, duplicates, routine top-up skips, and broker errors alerted separately
        "handoff_promoted",
        "handoff_reanchored",
        "handoff_buy_pending",
        "handoff_superseded",
        "handoff_already_processed",
        "duplicate",
        "near_target",
        "top_up_already_today",
        "top_up_conviction",
        "top_up_thesis_change",
        "top_up_below_stop",
        "top_up_requires_holding",
        "top_up_intent_required",
        "broker_rejected",
        "symbol_blocked",
        "short_open",
        "unexpected_short",
        "unpriced_holding",
        "nothing_to_sell",
        "exit_cap",
    }
)

_ROUTINE_SIZING_TOKENS: frozenset[str] = frozenset(
    {
        "near_target",
        "top_up_conviction",
        "top_up_thesis_change",
        "top_up_below_stop",
        "top_up_already_today",
        "top_up_requires_holding",
        "top_up_intent_required",
    }
)


def _prune_blocked_buy_sessions(
    sessions: Mapping[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    if not sessions:
        return {}
    kept_keys = sorted(sessions.keys())[-_BLOCKED_BUY_HISTORY_CAP:]
    return {k: sessions[k] for k in kept_keys}


def _session_day_str(
    session_date: date | str | Any,
    clock: Callable[[], datetime],
) -> str:
    if session_date is not None and hasattr(session_date, "isoformat"):
        return str(session_date.isoformat())[:10]
    if session_date:
        txt = str(session_date).strip()[:10]
        if re.match(r"^\d{4}-\d{2}-\d{2}$", txt):
            return txt
    now = clock()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(_ET_ZONE).strftime("%Y-%m-%d")


def _clean_sector_label(detail: str) -> str:
    candidate = detail.strip()
    if candidate and _CLEAN_LABEL_RE.match(candidate) and candidate.lower() not in {"unknown", "none"}:
        return candidate
    return ""


def _clean_cluster_label(detail: str) -> str:
    candidate = detail.strip()
    if not candidate:
        return ""
    key = re.sub(r"[^a-z0-9]", "", candidate.lower())
    if key in _CLUSTER_DISPLAY_NAMES:
        return _CLUSTER_DISPLAY_NAMES[key]
    if _CLEAN_LABEL_RE.match(candidate) and candidate.lower() not in {"unknown", "none"}:
        return candidate
    return ""


def _extract_risk_tokens(reason: str, risk_reasons: Sequence[str]) -> list[str]:
    tokens: list[str] = []
    for raw in risk_reasons or ():
        txt = str(raw or "").strip()
        if txt:
            tokens.append(txt)
    if reason:
        for match in _RISK_REASON_TOKEN_RE.finditer(str(reason)):
            tokens.append(match.group(1).strip())
    return tokens


def _classify_risk_token(
    sym: str,
    token: str,
    *,
    throttled: bool = False,
) -> tuple[str, str] | None:
    head, _, detail = token.partition(":")
    norm = head.strip().lower()
    if norm in _ROUTINE_SIZING_TOKENS:
        return None

    if norm == "sector_cap":
        sec = _clean_sector_label(detail)
        target = sec if sec else "its sector"
        return (
            "sector_cap",
            f"Could not buy {sym} because {target} is already at our 40% single-sector limit.",
        )

    if norm in {"cluster_cap", "theme_cap"}:
        theme = _clean_cluster_label(detail)
        if theme:
            return (
                "theme_cap",
                f"Could not buy {sym} because our {theme} theme group is already at the 48% concentration limit.",
            )
        return (
            "theme_cap",
            f"Could not buy {sym} because its theme group is already at our 48% concentration limit.",
        )

    if norm == "issuer_cap":
        return (
            "issuer_cap",
            f"Could not buy {sym} because we are already at our 15% single-stock position limit in {sym}.",
        )

    if norm in {"position_count", "max_positions"}:
        return (
            "max_positions",
            f"Could not buy {sym} because all 20 stock slots are currently full.",
        )

    if norm in {"price_drift", "price_ran_away", "gap_drift"}:
        return (
            "gap_drift",
            f"Skipped buying {sym} because the live price moved more than 3% away from our analysed entry price.",
        )

    if norm in {"margin_buffer", "margin_call"}:
        return (
            "margin",
            f"Could not buy {sym} because the order would push our margin safety cushion below 25% of equity.",
        )

    if norm == "gross_cap":
        return (
            "margin",
            f"Could not buy {sym} because total portfolio exposure is already at our 150% gross cap.",
        )

    if norm in {"buying_power_floor", "cash_floor", "insufficient_buying_power", "margin"}:
        return (
            "margin",
            f"Could not buy {sym} because overnight buying power is below our safety floor.",
        )

    if norm in {"broker_read_only", "ibkr_read_only"}:
        low_det = detail.lower()
        if "gateway health" in low_det and "stale" in low_det:
            return (
                "gateway_marker_stale",
                f"Could not buy {sym} because the IB Gateway health marker is stale, pausing new live order writes until the gateway heartbeat updates.",
            )
        return (
            "broker_read_only",
            f"Could not buy {sym} because the broker connection is in read-only mode (live order submission disabled).",
        )

    if norm in {
        "gateway_marker_stale",
        "gateway_marker_missing",
        "gateway_marker_invalid",
        "gateway_marker_stop",
        "gateway_marker_unverified",
    }:
        if norm == "gateway_marker_stop":
            return (
                "gateway_marker_stop",
                f"Could not buy {sym} because the IB Gateway operator mode file is set to read-only stop.",
            )
        return (
            "gateway_marker_stale",
            f"Could not buy {sym} because the IB Gateway health verification marker is stale or unverified, pausing new live order writes.",
        )

    if norm in {"convert_cash_to_usd", "usd_cash_guard"}:
        return (
            "usd_cash_guard",
            f"Could not buy {sym} because settled USD cash is insufficient; convert non-USD cash to USD first (the bot never borrows USD silently).",
        )

    if norm in {"broker_margin_evidence_unavailable", "margin_evidence_unavailable"}:
        return (
            "margin",
            f"Could not buy {sym} because settled USD cash and broker margin figures have not been verified yet on this connection.",
        )

    if norm == "broker_margin_deficit":
        return (
            "margin",
            f"Could not buy {sym} because settled USD cash or projected broker margin excess is below our safety floor.",
        )

    if norm == "day_trade_reserve":
        return (
            "day_trade_brake",
            f"Could not buy {sym} because one or zero day trades remain in the 5-day window, keeping our last day trade reserved for exits.",
        )

    if norm == "watch_only_position":
        return (
            "watch_only",
            f"Skipped buying {sym} because our existing {sym} position was opened outside the bot and is marked watch-only.",
        )

    if norm == "ibkr_options_desk_only":
        return (
            "options_desk_only",
            f"Skipped {sym} because Interactive Brokers option orders must run through the V2 options desk.",
        )

    if norm in {"drawdown_pause", "drawdown_paused"}:
        return (
            "drawdown_pause",
            f"Could not buy {sym} because portfolio drawdown reached our 20% safety brake, pausing new stock buys.",
        )

    if norm in {"drawdown_no_new_borrowing", "drawdown_throttle"}:
        return (
            "drawdown_throttle",
            f"Could not buy {sym} because our 15% drawdown guard blocks new margin borrowing until equity recovers.",
        )

    if norm in {"sizing_limit", "stop_risk_budget"}:
        if throttled:
            return (
                "drawdown_throttle",
                f"Could not buy {sym} because drawdown risk throttling reduced the allowed position size below one share.",
            )
        return (
            "sizing_limit",
            f"Could not buy {sym} because our per-trade stop-loss risk budget sized the order below one share.",
        )

    starter = conviction_label(conviction_setting(Config, "MIN_CONVICTION"), Config)
    if norm == "starter_session_cap":
        return (
            "starter_session_cap",
            f"Skipped the {starter} buy of {sym} because the per-session starter-buy limit was reached.",
        )

    if norm in {"starter_exposure_cap", "starter_exposure_unknown"}:
        why = ("total open and pending starter positions are at their equity cap" if norm == "starter_exposure_cap"
               else "open starter exposure could not be read")
        return (
            norm,
            f"Skipped the {starter} buy of {sym} because {why}.",
        )

    if norm == "starter_prior_commitment_unresolved":
        return (
            norm,
            f"Skipped the {starter} buy of {sym} because an earlier {starter} buy of it is not yet resolved.",
        )

    if norm == "starter_no_primary_evidence":
        return (
            norm,
            f"Skipped the {starter} buy of {sym} because its thesis cites no dated primary evidence.",
        )

    if norm == "entries_paused":
        return (
            "entries_paused",
            f"Could not buy {sym} because new buy entries are paused by operator setting.",
        )

    if norm in {"conviction_floor", "conviction_adjustment", "stale_signal"}:
        return (
            "recheck_failed",
            f"Skipped buying {sym} because the pre-trade research recheck did not clear the setup.",
        )

    return None


def _classify_blocked_buy(
    sym: str,
    code: str,
    reason: str = "",
    *,
    risk_reasons: Sequence[str] = (),
    throttled: bool = False,
) -> tuple[str, str] | None:
    norm_code = str(code or "").strip().lower()
    if norm_code == "symbol_blocked" and (
        "watch-only" in str(reason or "").lower() or "watch_only" in str(reason or "").lower()
    ):
        return (
            "watch_only",
            f"Skipped buying {sym} because our existing {sym} position was opened outside the bot and is marked watch-only.",
        )
    if not norm_code or norm_code in _IGNORED_BLOCKED_BUY_CODES:
        return None

    tokens = _extract_risk_tokens(reason, risk_reasons)
    lower_tokens = {t.partition(":")[0].strip().lower() for t in tokens}

    # Direct or risk-refused/risk-size-zero rules
    if norm_code in {"risk_refused", "risk_size_zero"}:
        for tok in tokens:
            classified = _classify_risk_token(sym, tok, throttled=throttled)
            if classified is not None:
                return classified
        if lower_tokens and lower_tokens.issubset(_ROUTINE_SIZING_TOKENS):
            return None
        if norm_code == "risk_size_zero":
            if throttled:
                return (
                    "drawdown_throttle",
                    f"Could not buy {sym} because drawdown risk throttling reduced the allowed position size below one share.",
                )
            return (
                "sizing_limit",
                f"Could not buy {sym} because portfolio risk limits sized the order below one share.",
            )
        return (
            "risk_limit",
            f"Could not buy {sym} because portfolio risk limits held back the order.",
        )

    direct = _classify_risk_token(
        sym,
        f"{norm_code}:{reason}" if reason and norm_code in {"broker_read_only", "ibkr_read_only"} else norm_code,
        throttled=throttled,
    )
    if direct is not None:
        return direct

    # Order-stage and market-open handoff recheck refusals
    if norm_code in {
        "research_stale",
        "research_gate_refused",
        "position_changed",
        "top_up_thesis_direction",
        "handoff_gate_refused",
        "handoff_thesis_changed",
        "handoff_position_changed",
        "handoff_exit_pending",
        "handoff_reanchor_unavailable",
        "recheck_failed",
    }:
        raw_ctx = {str(r or "").partition(":")[0].strip().lower() for r in (risk_reasons or ())}
        if norm_code in {"position_changed", "handoff_position_changed"}:
            return (
                "recheck_failed",
                f"Skipped buying {sym} because our {sym} holding changed before the order could be placed, so the pre-trade recheck stopped the buy.",
            )
        if norm_code == "handoff_exit_pending":
            return (
                "recheck_failed",
                f"Skipped buying {sym} because an exit order is already open for {sym}, so the pre-trade recheck cancelled the buy.",
            )
        if norm_code in {"top_up_thesis_direction", "handoff_thesis_changed"}:
            return (
                "recheck_failed",
                f"Skipped buying {sym} because our latest research recheck no longer rates {sym} an actionable buy.",
            )
        if raw_ctx & {"llm_budget", "budget"}:
            return (
                "recheck_failed",
                f"Skipped buying {sym} because the weekly AI research budget was exhausted before the market-open recheck could run.",
            )
        if "llm_unavailable" in raw_ctx:
            return (
                "recheck_failed",
                f"Skipped buying {sym} because no AI review route was available for the market-open recheck.",
            )
        if raw_ctx & {"auth", "plan_blocked"}:
            return (
                "recheck_failed",
                f"Skipped buying {sym} because the pre-trade recheck lacked an authenticated market-data or news feed.",
            )
        if "new_material_news_after_single_review" in raw_ctx:
            return (
                "recheck_failed",
                f"Skipped buying {sym} because fresh material news arrived after the market-open recheck.",
            )
        if "targeted_review_already_attempted" in raw_ctx:
            return (
                "recheck_failed",
                f"Skipped buying {sym} because its one market-open recheck was already attempted without a usable result.",
            )
        if raw_ctx & {
            "buy_thesis_or_conviction_changed",
            "top_up_baseline_changed",
            "targeted_review_did_not_qualify",
        }:
            return (
                "recheck_failed",
                f"Skipped buying {sym} because the market-open recheck lowered conviction below our buy threshold.",
            )
        return (
            "recheck_failed",
            f"Skipped buying {sym} because the pre-trade research recheck did not clear the setup.",
        )

    # Session-close handoff / queued-intent expiry (including all-day holds expiring once at close)
    if norm_code in {"handoff_expired", "intent_expired"}:
        raw_ctx = {str(r or "").partition(":")[0].strip().lower() for r in (risk_reasons or ())}
        reason_lc = str(reason or "").lower()
        if "broker_read_only" in raw_ctx or "read-only" in reason_lc or "read_only" in reason_lc:
            return (
                "broker_read_only",
                f"Skipped buying {sym} because the broker stayed in read-only mode until the session close, so the queued buy expired.",
            )
        if norm_code == "handoff_expired":
            if "llm_unavailable" in raw_ctx:
                return (
                    "handoff_expired",
                    f"Skipped buying {sym} because the open handoff expired at the session close; "
                    "the last recheck was waiting for an AI review route to become available.",
                )
            if raw_ctx & {
                "quote_stale_or_unavailable",
                "news_stale_or_unavailable",
                "broker_book_unavailable",
                "handoff_input_timeout",
                "handoff_input_unavailable",
            }:
                return (
                    "handoff_expired",
                    f"Skipped buying {sym} because the queued open handoff expired at the session close before live market and news checks cleared.",
                )
            return (
                "handoff_expired",
                f"Skipped buying {sym} because the queued open handoff expired at the session close without clearing for entry.",
            )
        if "earlier held:" in reason_lc or "retrying" in reason_lc:
            return (
                "handoff_expired",
                f"Skipped buying {sym} because the queued buy order stayed on hold until the session close and expired before live checks cleared.",
            )
        return (
            "handoff_expired",
            f"Skipped buying {sym} because the queued buy order expired at the session close before entry conditions cleared.",
        )

    return None


def format_entry_lock_line(item: Any) -> str:
    """Format any lock dict/object/string into the canonical A14c line."""
    if isinstance(item, str):
        txt = redact_secrets_in_text(item.strip())
        if txt.lower().startswith("entries locked:"):
            return txt
        return f"Entries locked: {txt} — clears when the blocking condition resolves"
    if isinstance(item, dict):
        lock = str(item.get("lock") or item.get("code") or "safety lock").strip()
        detail = str(item.get("detail") or "").strip()
        clears = str(item.get("clears_when") or item.get("clear_condition") or "the safety check passes").strip()
    else:
        lock = str(getattr(item, "lock", None) or getattr(item, "code", None) or "safety lock").strip()
        detail = str(getattr(item, "detail", None) or "").strip()
        clears = str(
            getattr(item, "clears_when", None)
            or getattr(item, "clear_condition", None)
            or "the safety check passes"
        ).strip()
    lock_txt = f"{lock} ({detail})" if detail and detail not in lock else lock
    return redact_secrets_in_text(f"Entries locked: {lock_txt} — clears when {clears}")


def format_cash_jump_alert(
    residual: Any,
    *,
    threshold: Any = None,
) -> tuple[str, str]:
    """Plain-English title and body for ``state:cash_jump`` (I27 unexplained cash movement hold)."""
    try:
        res_val = float(residual)
        direction = "increased" if res_val >= 0 else "decreased"
        amt_str = f"USD {abs(res_val):,.2f}"
    except (TypeError, ValueError):
        direction = "moved"
        amt_str = f"USD {residual}"
    thresh_note = ""
    if threshold is not None:
        try:
            thresh_note = f" (above our USD {float(threshold):,.2f} check threshold)"
        except (TypeError, ValueError):
            thresh_note = ""
    title = "Performance numbers on hold — record deposit or withdrawal"
    body = (
        f"Account cash {direction} by about **{amt_str}** more than today's fills, commissions, and recorded cash flows explain{thresh_note}. "
        "Return and benchmark attribution numbers are on hold so a deposit, withdrawal, or FX conversion is never miscounted as trading P&L; "
        "live trading and protective stops continue normally.\n\n"
        "**What to do:** Run `python -m stock_agent.cash_flows record-cash-flow` to log the deposit, withdrawal, or currency conversion."
    )
    return title, body


def format_manual_stock_close_alert(
    symbol: str,
    sold_qty: Any,
    managed_after: Any,
    *,
    price: Any = None,
) -> tuple[str, str]:
    """Plain-English title and body for ``state:manual_close:<pid>:<n>`` when shares are sold outside the bot."""
    sym = str(symbol or "").strip().upper() or "STOCK"
    try:
        sold_f = float(sold_qty)
        sold_txt = f"{int(sold_f)}" if sold_f.is_integer() else f"{sold_f:g}"
    except (TypeError, ValueError):
        sold_txt = str(sold_qty)
    try:
        rem_f = float(managed_after)
        rem_txt = f"{int(rem_f)}" if rem_f.is_integer() else f"{rem_f:g}"
    except (TypeError, ValueError):
        rem_txt = str(managed_after)
    px_note = ""
    if price is not None:
        try:
            px_f = float(price)
            if px_f > 0:
                px_note = f" (marked near `${px_f:,.2f}`)"
        except (TypeError, ValueError):
            px_note = ""
    title = f"Manual share sale synced — {sym} ({sold_txt} sold)"
    body = (
        f"Detected **{sold_txt}** bot-managed share{'s' if sold_txt != '1' else ''} of **{sym}** sold outside the bot{px_note}. "
        f"Updated our ledger to **{rem_txt}** managed share{'s' if rem_txt != '1' else ''} remaining and resized protective stops to match (never selling more than is held)."
    )
    return title, body


def format_manual_option_close_alert(
    occ_symbol: str,
    book_qty: Any,
    broker_qty: Any,
) -> tuple[str, str]:
    """Plain-English title and body for ``state:manual_option_close:<sym>:<qty>`` when an option leg changes outside the bot."""
    sym = str(occ_symbol or "").strip().upper() or "OPTION"
    title = f"Manual option position change — {sym}"
    body = (
        f"Broker holds **{broker_qty}** contract(s) of `{sym}` versus **{book_qty}** in the bot's options book "
        "(an option leg was closed or adjusted outside the bot). "
        "New entries on this underlying are paused until the options book is reconciled.\n\n"
        "**What to do:** Confirm the manual option trade in IBKR and run options reconciliation before opening new structures on this ticker."
    )
    return title, body


def format_unknown_fee_currency_alert(
    underlying: str,
    currencies: Sequence[str],
) -> tuple[str, str]:
    """Plain-English title and body for ``opt-fee-ccy-<cid>`` when an option commission arrives in a non-USD currency with no FX rate."""
    sym = str(underlying or "").strip().upper() or "OPTIONS"
    ccy_list = sorted({redact_secrets_in_text(str(c).strip().upper()) for c in (currencies or ()) if str(c).strip()})
    ccy_txt = ", ".join(ccy_list) if ccy_list else "non-USD"
    title = f"Options fee currency unknown: {sym} ({ccy_txt})"  # keeps the pre-IBKR title stem
    body = (
        f"Interactive Brokers reported an option commission on **{sym}** in **{ccy_txt}** without a live `{ccy_txt}/USD` conversion rate. "
        "Today's commission total is marked **provisional** until the FX rate is recorded.\n\n"
        "**What to do:** Check the fill's commission currency in IBKR Client Portal; once a USD FX rate is available on the next sync, "
        "commission totals will finalize automatically."
    )
    return title, body


_DEFAULT_SERVICE: AlertService | None = None


def set_default_alert_service(service: AlertService | None) -> None:
    global _DEFAULT_SERVICE
    _DEFAULT_SERVICE = service


def get_default_alert_service() -> AlertService:
    global _DEFAULT_SERVICE
    if _DEFAULT_SERVICE is None:
        _DEFAULT_SERVICE = AlertService()
    return _DEFAULT_SERVICE


def alert(
    severity: Severity | str,
    title: str,
    body: str,
    key: str | None = None,
    **kwargs: Any,
) -> bool:
    """Module-level alert entry point matching ``alert(severity, title, body, key=None)``."""
    return get_default_alert_service().alert(severity, title, body, key=key, **kwargs)


__all__ = [
    "AlertCategory",
    "AlertEvent",
    "AlertService",
    "BLOCKED_BUY_SESSION_CAP",
    "DedupState",
    "OutboxItem",
    "Severity",
    "alert",
    "coerce_severity",
    "format_cash_jump_alert",
    "format_entry_lock_line",
    "format_manual_option_close_alert",
    "format_manual_stock_close_alert",
    "format_unknown_fee_currency_alert",
    "get_default_alert_service",
    "redact_secrets_in_text",
    "set_default_alert_service",
    "datetime",
]
