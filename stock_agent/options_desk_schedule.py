"""Flagged, restart-safe dispatch for options scans (not an order authority)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

STATE_KEY = "options.desk_schedule.v1"
FREEZE_NAME = "options-deploy-freeze"
SCAN_TIMEOUT = 30
IDEA_TIMEOUT = 10
MONITOR_TIMEOUT = 25
MAX_EVENTS = 8
MAX_PENDING = 24
MAX_ACCEPTED = 96
MAX_BATCH = 6
CADENCE = timedelta(minutes=15)
SLOT_GRACE = timedelta(seconds=90)
EVENT_TTL = timedelta(minutes=10)
SOURCE_ALIASES = {"scan": "orats_scan", "market_move": "rescan", "research": "equity_research"}

WAVE_ONE = (
    "long_call", "long_put", "call_debit_spread", "put_debit_spread",
    "put_credit_spread", "call_credit_spread", "iron_condor", "long_straddle",
    "long_strangle", "protective_put", "index_put_hedge",
)


@dataclass(frozen=True)
class Nomination:
    key: str
    source: str
    symbol: str | None = None
    direction: str | None = None
    story_id: str | None = None


@dataclass(frozen=True)
class Scan:
    key: str
    nominations: tuple[Nomination, ...] = ()


class DeskSchedule:
    def __init__(self, ledger):
        self.ledger = ledger
        self._idea_locks: dict[str, asyncio.Lock] = {}

    def _state(self, now: datetime) -> dict:
        day = now.date().isoformat()
        state = self.ledger.risk_state_get(STATE_KEY, {})
        if state.get("session") == day:
            return state
        return {"session": day, "requests": {}, "seen": [], "claims": [], "event_count": 0, "cursor": 0}

    def enqueue(self, now: datetime, nomination: Nomination) -> str:
        # Persist only common scheduling metadata, not provider records or
        # extra fields on a structurally compatible FlowNomination.
        source = SOURCE_ALIASES.get(nomination.source, nomination.source)
        nomination = Nomination(nomination.key, source, nomination.symbol,
                                getattr(nomination, "direction", None), getattr(nomination, "story_id", None))
        state = self._state(now)
        requests = state["requests"]
        if not nomination.key or len(nomination.key) > 200:
            return "invalid_nomination"
        seen = state.setdefault("seen", list(requests))
        if nomination.key in seen:
            return "already_queued"
        for key, row in tuple(requests.items()):
            if now >= datetime.fromisoformat(row["expires_at"]):
                del requests[key]
        if state["event_count"] >= MAX_EVENTS or len(requests) >= MAX_PENDING or len(seen) >= MAX_ACCEPTED:
            return "session_scan_cap"
        seen.append(nomination.key)
        requests[nomination.key] = {
            "nomination": asdict(nomination), "expires_at": (now + EVENT_TTL).isoformat(),
        }
        self.ledger.risk_state_set(STATE_KEY, state)
        return "queued"

    def claim(self, now: datetime, start: datetime, end: datetime) -> Scan | None:
        if not start <= now < end:
            return None
        state = self._state(now)
        slot = (now - start) // CADENCE
        slot_key = f"{state['session']}:scheduled:{slot}"
        if now - (start + slot * CADENCE) < SLOT_GRACE and slot_key not in state["claims"]:
            state["claims"].append(slot_key)
            self.ledger.risk_state_set(STATE_KEY, state)
            return Scan(slot_key)
        if state["event_count"] >= MAX_EVENTS:
            return None
        pending = []
        for row in state["requests"].values():
            if now >= datetime.fromisoformat(row["expires_at"]):
                continue
            nomination = Nomination(**row["nomination"])
            if pending and (nomination.symbol is None or pending[0].symbol is None):
                break
            pending.append(nomination)
            if len(pending) >= MAX_BATCH:
                break
        if not pending:
            return None
        for nomination in pending:
            del state["requests"][nomination.key]
        state["event_count"] += 1
        key = f"{state['session']}:event:{state['event_count']}"
        state["claims"].append(key)
        self.ledger.risk_state_set(STATE_KEY, state)
        return Scan(key, tuple(pending))

    def universe_batch(self, now: datetime, symbols) -> tuple[str, ...]:
        names = tuple(dict.fromkeys(symbols))
        if not names:
            return ()
        state = self._state(now)
        offset = state["cursor"] % len(names)
        batch = (names[offset:] + names[:offset])[:MAX_BATCH]
        state["cursor"] = (offset + len(batch)) % len(names)
        self.ledger.risk_state_set(STATE_KEY, state)
        return batch

    async def evaluate(self, symbol: str, callback):
        key = symbol.upper()
        lock = self._idea_locks.setdefault(key, asyncio.Lock())
        if lock.locked():
            return None
        async with lock:
            try:
                async with asyncio.timeout(IDEA_TIMEOUT):
                    return await callback()
            finally:
                self._idea_locks.pop(key, None)


class CapitalLock(asyncio.Lock):
    """Detect an intervening stock/option commitment while pricing outside the lock."""

    generation = 0

    def release(self):
        super().release()
        self.generation += 1
