"""Once-per-session durable records (I30 equity tier, and similar).

A record is a small JSON object stored in the core ``kv`` table under
``session_record:<name>``.  No new table or schema bump; a new broker epoch has a fresh
``state.db``, so records never carry across a cut-over.

``save_once`` is atomic (one ``BEGIN IMMEDIATE`` transaction, re-entrant, so callers can
wrap it together with other ledger writes such as the options capital lock): the first
save for a session wins, and a repeat for the same session returns the stored record
unchanged.  Policy (streaks, contiguity, hysteresis) belongs to the caller; ``previous``
is handed back so the caller can apply it.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

PREFIX = "session_record:"


def get(store: Any, name: str) -> dict | None:
    rows = store.query("SELECT value_json FROM kv WHERE key=?", (PREFIX + name,))
    return json.loads(rows[0][0]) if rows else None


def save_once(store: Any, name: str, session: str, record: dict[str, Any], *,
              now: datetime | None = None) -> tuple[dict, bool]:
    """Store ``record`` for ``session`` (an exchange date such as '2026-12-01') unless one is
    already stored for it.  Returns (stored record, written).  The stored record carries
    ``session``, ``saved_at`` and ``previous`` (the record of the last earlier session,
    without its own ``previous``)."""
    if not session:
        raise ValueError("session is required")
    key = PREFIX + name
    with store.transaction() as c:
        row = c.execute("SELECT value_json FROM kv WHERE key=?", (key,)).fetchone()
        cur = json.loads(row[0]) if row else None
        if cur is not None and cur.get("session") == session:
            return cur, False
        if cur is not None and str(cur.get("session")) > session:
            raise ValueError(f"session {session} is older than the stored {cur.get('session')}")
        at = (now or store.now()).isoformat()
        prev = None if cur is None else {k: v for k, v in cur.items() if k != "previous"}
        new = {**record, "session": session, "saved_at": at, "previous": prev}
        c.execute("INSERT OR REPLACE INTO kv(key, value_json, updated_at) VALUES (?, ?, ?)",
                  (key, json.dumps(new, default=str), at))
    return new, True
