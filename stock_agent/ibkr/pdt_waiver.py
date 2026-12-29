"""The owner's PDT history waiver: one parser, shared by the bot and the Stage 2 observer
(lead PDT rulings P1/P2, 29 Dec 2026).

Our own day-trade count comes from the durable fill journal (stock_agent.ibkr.day_trades).
A prior session inside the 5-session window that the journal does not cover (no execution
coverage stamp) can only be covered by this waiver: the owner's explicit answer that there
were no day trades, and a later reconfirmation. Three caps keys, hash-pinned in caps.env
(STAGE2_CAPS_SHA256) like every other caps key; nothing is hardcoded::

    IBKR_PDT_WAIVER_ANSWER=no.<YYYYMMDDTHHMMSSZ>        the first answer and its UTC time
    IBKR_PDT_WAIVER_RECONFIRM=no.<YYYYMMDDTHHMMSSZ>     the reconfirmation and its UTC time
    IBKR_PDT_WAIVER_EVIDENCE_SHA256=<64 lowercase hex>  sha256 of the owner's evidence file

The values fit the caps overlay grammar ([A-Za-z0-9][A-Za-z0-9_.-]*). Valid iff all three
are present and well-formed, both answers are exactly "no", answer time <= reconfirm time
<= now, and the hash is 64 hex and not all zero. Anything else is invalid: the caller
refuses entries (never exits, stops or cancels).

The evidence hash is format-checked only at runtime (the evidence file is not deployed
with the bot). Ops and Security verify that it equals the evidence file's sha256 at r10.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

ANSWER_KEY = "IBKR_PDT_WAIVER_ANSWER"
RECONFIRM_KEY = "IBKR_PDT_WAIVER_RECONFIRM"
EVIDENCE_KEY = "IBKR_PDT_WAIVER_EVIDENCE_SHA256"
KEYS = (ANSWER_KEY, RECONFIRM_KEY, EVIDENCE_KEY)

_ANSWER = re.compile(r"no\.([0-9]{8}T[0-9]{6}Z)")
_HASH = re.compile(r"[0-9a-f]{64}")


class WaiverInvalid(ValueError):
    """The waiver is absent, blank or malformed, or its times are out of order."""


@dataclass(frozen=True)
class Waiver:
    answer_at: datetime        # UTC
    reconfirm_at: datetime     # UTC
    evidence_sha256: str


def _time(key: str, raw: Any) -> datetime:
    if not isinstance(raw, str) or not raw:
        raise WaiverInvalid(f"{key} is absent or blank")
    m = _ANSWER.fullmatch(raw)
    if m is None:
        raise WaiverInvalid(f"{key} is not no.<YYYYMMDDTHHMMSSZ>")
    try:
        return datetime.strptime(m[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError as e:
        raise WaiverInvalid(f"{key} has no valid UTC time") from e


def parse(values: Mapping[str, Any], now: datetime) -> Waiver:
    """The valid waiver from ``values`` (caps keys -> raw strings), or WaiverInvalid."""
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise WaiverInvalid("the clock is unknown")
    answer = _time(ANSWER_KEY, values.get(ANSWER_KEY))
    reconfirm = _time(RECONFIRM_KEY, values.get(RECONFIRM_KEY))
    digest = values.get(EVIDENCE_KEY)
    if not isinstance(digest, str) or not digest:
        raise WaiverInvalid(f"{EVIDENCE_KEY} is absent or blank")
    if _HASH.fullmatch(digest) is None or int(digest, 16) == 0:
        raise WaiverInvalid(f"{EVIDENCE_KEY} is not a non-zero 64-hex sha256")
    if reconfirm < answer:
        raise WaiverInvalid("the reconfirmation is earlier than the answer")
    if reconfirm > now.astimezone(timezone.utc):
        raise WaiverInvalid("the reconfirmation is in the future")
    return Waiver(answer, reconfirm, digest)


def check(values: Mapping[str, Any], now: datetime) -> tuple[Waiver | None, str]:
    """(waiver, "") when valid, else (None, why). Never raises."""
    try:
        return parse(values, now), ""
    except WaiverInvalid as e:
        return None, str(e)
    except Exception as e:  # noqa: BLE001 - anything unexpected is invalid
        return None, f"the waiver could not be read ({type(e).__name__})"


def from_config(config: Any) -> dict[str, Any]:
    """The bot's side: the three keys from the effective config (None when unset)."""
    return {k: getattr(config, k, None) for k in KEYS}


__all__ = ["ANSWER_KEY", "EVIDENCE_KEY", "KEYS", "RECONFIRM_KEY", "Waiver", "WaiverInvalid", "check",
           "from_config", "parse"]
