"""Strict reader of the pinned live account's USD spend proof (Risk ruling, 29 Dec 2026).

A separate live-only path. The general account mapper (account_map, account_proof
.mapper_rows) is not changed by it: those still take amounts from the summary only.

Account value keys: https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates

Rules for the rows this module reads (the source is a label given by the caller):
- only the pinned account and model ""; any other row refuses the whole read;
- only the exact keys in ALLOWLIST, and only currency USD. "All", BASE and other
  currencies are ignored, never used in place of USD and never a fallback. Other tags
  (such as $LEDGER-TotalCashBalance) never stand in for these keys;
- one key with two different values refuses the read;
- amounts parse strictly: plain decimal text, finite, no spaces.

Result: SpendProof(state, wallet, settled, source, reason)
- "proven": wallet and settled are both non-negative Decimals;
- "negative": the wallet or the computed settled amount is proven negative. The caller
  holds durably and pages;
- "refused": missing, malformed or conflicting evidence. No BUY. Never zero, never another
  figure.

Source (Risk ruling, 29 Dec 2026): one request-scoped reqAccountUpdatesMulti(pinned
account, model "", ledgerAndNLV=False) per refresh, never the stream. Shapes: only the
ones measured on the real Gateway (see SCHEDULE_SHAPE and WALLET_SHAPE); every other
shape is refused (no BUY).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

WALLET = "$LEDGER-CashBalance"
SCHEDULE, SCHEDULE_S = "SettledCashByDate", "SettledCashByDate-S"
ALLOWLIST = frozenset({WALLET, SCHEDULE, SCHEDULE_S})
NEW_YORK = ZoneInfo("America/New_York")

PROVEN, NEGATIVE, REFUSED = "proven", "negative", "refused"


@dataclass(frozen=True)
class SpendProof:
    state: str                          # PROVEN, NEGATIVE or REFUSED
    wallet: Decimal | None = None       # $LEDGER-CashBalance USD
    settled: Decimal | None = None      # min of both schedules, future debits deducted
    source: str = ""                    # the caller's label for the rows
    reason: str | None = None           # why not PROVEN (None when proven)
    shape: str | None = None            # masked() shape of an unexpected value (to log once)


def amount(raw: Any) -> Decimal | None:
    """A finite decimal from the broker's text (None: not one)."""
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        return None
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or abs(value) >= Decimal("1e100"):
        return None
    return value


# The shapes the lead measured on the real Gateway (29 Dec 2026, read-only): one
# SettledCashByDate(-S) USD row each, 8 digits ":" amount (seven decimals seen), and one
# $LEDGER-CashBalance USD row, a plain decimal (four decimals seen). The decimal count is
# not required; at least one digit on each side of the point is, with no exponent, no
# spaces and no separators. A leading "-" is NOT observed; lead ruling 29 Dec 2026: it is
# accepted ONLY so a negative reads as proven negative (durable hold + page, never a BUY).
AMOUNT = r"-?[0-9]+\.[0-9]+"
SCHEDULE_SHAPE = re.compile(rf"([0-9]{{8}}):({AMOUNT})")
# Measured on the real Gateway on 30 Dec 2026 (live, seconds after a stock BUY fill): two
# entries joined by ";" with no spaces and no trailing separator, masked shape
# DDDDDDDD:DDDD.DDDDDDD;DDDDDDDD:DDDD.DDDDDDDD (today, then a later date). Risk ruling C
# (30 Dec 2026): one or two entries only; more, or any other separator, is refused.
SCHEDULE_ENTRIES = re.compile(rf"([0-9]{{8}}:{AMOUNT})(?:;([0-9]{{8}}:{AMOUNT}))?")
WALLET_SHAPE = re.compile(AMOUNT)
MASK_MAX = 48


def masked(raw: Any) -> str:
    """A bounded, digit-masked shape of an unexpected value, for one log line: no amounts,
    no dates, no account ids."""
    if not isinstance(raw, str):
        return f"<{type(raw).__name__}>"
    text = "".join("D" if ch.isdigit() else ch if ch.isascii() and ch.isprintable() else "?" for ch in raw)
    return text[:MASK_MAX] + ("..." if len(text) > MASK_MAX else "")


def wallet_usd(raw: Any) -> Decimal | None:
    """The measured $LEDGER-CashBalance USD shape only (None: any other shape)."""
    if not isinstance(raw, str) or WALLET_SHAPE.fullmatch(raw) is None:
        return None
    return amount(raw)


def schedule_usd(raw: Any, at: datetime) -> tuple[Decimal | None, str | None]:
    """(settled USD for spending, None) or (None, reason without digits).

    Only the measured shapes (Risk ruling C, 30 Dec 2026): one entry date ":" amount, or
    two such entries joined by ";" (SCHEDULE_ENTRIES). Any other separator, a third
    entry, spaces, an exponent or a missing digit around the point is refused; an
    unverified syntax never parses as zero. Every date must be a calendar date, strictly
    increasing; the first must equal the read's UTC date and its New York date. The
    result is the minimum of the amounts: a later debit (a buy still settling) is
    deducted, a later inflow (a sale still settling) is never credited."""
    if not isinstance(raw, str):
        return None, "settlement schedule is not text"
    m = SCHEDULE_ENTRIES.fullmatch(raw)
    if m is None:
        return None, "settlement schedule is not a measured one or two date and amount shape"
    dates, values = [], []
    for entry in (g for g in m.groups() if g is not None):
        e = SCHEDULE_SHAPE.fullmatch(entry)
        if e is None:
            return None, "settlement schedule entry is malformed"
        try:
            dates.append(datetime.strptime(e.group(1), "%Y%m%d").date())
        except ValueError:
            return None, "settlement schedule date is not a calendar date"
        value = amount(e.group(2))
        if value is None:
            return None, "settlement schedule amount is malformed"
        values.append(value)
    if any(b <= a for a, b in zip(dates, dates[1:])):
        return None, "settlement schedule dates are not strictly increasing"
    if dates[0] != at.astimezone(timezone.utc).date() or dates[0] != at.astimezone(NEW_YORK).date():
        return None, "settlement schedule first date is not today in both UTC and New York"
    return min(values), None


def spend_proof(rows: Iterable[Any], *, account: str, at: datetime, source: str) -> SpendProof:
    """The pinned account's USD wallet and settled cash from ``rows`` (see the module doc).
    ``at`` is the verified read time (timezone-aware); ``source`` labels the rows."""
    def refuse(reason: str, raw: Any = None) -> SpendProof:
        return SpendProof(REFUSED, source=source, reason=reason, shape=None if raw is None else masked(raw))

    if not account or at.utcoffset() is None:
        return refuse("no pinned account or no verified read time")
    fields: dict[str, Any] = {}
    for row in rows:
        if getattr(row, "account", None) != account or getattr(row, "modelCode", "") != "":
            return refuse("a row for another account or a model on this request")
        tag = getattr(row, "tag", None)
        if tag not in ALLOWLIST:
            continue
        if getattr(row, "currency", None) != "USD":
            continue                                   # never a substitute, never a fallback
        value = getattr(row, "value", None)
        if tag in fields and fields[tag] != value:
            return refuse(f"conflicting {tag} USD rows")
        fields[tag] = value
    # Risk S3b/T3 (29 Dec 2026): on a valid, unconflicted, pinned request, ANY independently
    # proven negative (the wallet, or either exact current-date schedule) is NEGATIVE whatever
    # its partners say, even missing or malformed. Nothing else is read as negative. Two-date
    # schedules (Risk ruling C, 30 Dec): a negative entry of a fully valid schedule is NEGATIVE.
    wallet = wallet_usd(fields[WALLET]) if WALLET in fields else None
    if wallet is not None and wallet < 0:
        return SpendProof(NEGATIVE, wallet, None, source, "proven negative USD wallet")
    negative = [v for v, _ in (schedule_usd(fields[t], at) for t in (SCHEDULE, SCHEDULE_S) if t in fields)
                if v is not None and v < 0]
    if negative:
        return SpendProof(NEGATIVE, wallet, min(negative), source, "proven negative USD settled")
    if WALLET not in fields:
        return refuse(f"{WALLET} USD is missing")
    if wallet is None:
        return refuse(f"{WALLET} USD is malformed", fields[WALLET])
    for tag in (SCHEDULE, SCHEDULE_S):
        if tag not in fields:
            return refuse(f"{tag} USD is missing")
    schedules = []
    for tag in (SCHEDULE, SCHEDULE_S):
        value, why = schedule_usd(fields[tag], at)
        if value is None:
            return refuse(f"{tag} USD: {why}", fields[tag])
        schedules.append(value)
    settled = min(schedules)
    if wallet < 0 or settled < 0:
        which = "wallet" if wallet < 0 else "settled"
        return SpendProof(NEGATIVE, wallet, settled, source, f"proven negative USD {which}")
    return SpendProof(PROVEN, wallet, settled, source)


__all__ = ["ALLOWLIST", "NEGATIVE", "PROVEN", "REFUSED", "SCHEDULE", "SCHEDULE_ENTRIES", "SCHEDULE_S", "WALLET",
           "SpendProof", "amount", "masked", "schedule_usd", "spend_proof", "wallet_usd"]
