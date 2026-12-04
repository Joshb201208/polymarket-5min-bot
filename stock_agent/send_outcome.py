"""Risk on B9 / lead model M2 (B10): the typed result of ONE incident-path send.

Returned only by the reporters' incident functions (``DiscordReporter.send_incident_payload``,
``TelegramReporter.send_incident_message``); the ordinary send functions, their payloads and
their results are unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SCOPE_ROUTE = "route"
SCOPE_GLOBAL = "global"


@dataclass(frozen=True)
class SinkOutcome:
    ok: bool                                   # delivered only when exactly True
    status_code: int | None = None
    # every Retry-After the provider stated (body and header), raw; the caller validates each
    # and never waits less than the longest valid one
    retry_after: tuple[Any, ...] = ()
    scope: str | None = None                   # SCOPE_GLOBAL when the provider says so
    auth_error: bool = False
    error: str | None = None


def header_seconds(value: Any) -> float | None:
    """A Retry-After style header in seconds; anything unparseable is None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return float(value.strip())
    except ValueError:
        return None
