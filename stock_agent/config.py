"""Validated runtime settings for stock_agent.

How to add a setting (for peer modules):
1. Add one typed field under your area's section on ``Settings`` below.
2. If the environment variable name differs from the attribute name, add an
   entry to ``_ENV_ALIASES``; otherwise ``os.environ[FIELD_NAME]`` is read
   automatically when non-empty.
3. ``Config.FIELD_NAME`` and ``Config().FIELD_NAME`` mirror ``Settings``
   automatically — never maintain a second copy of defaults.
4. Any field whose name ends with ``_KEY``, ``_SECRET``, ``_TOKEN``, or
   ``_PASSWORD`` MUST default to ``""`` and is automatically masked in
   ``repr()``, ``redacted_summary()``, and registered for log redaction.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Literal

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

PAPER_ALPACA_BASE_URL = "https://paper-api.alpaca.markets"
LIVE_ALPACA_BASE_URL = "https://api.alpaca.markets"
DEFAULT_ALPACA_DATA_URL = "https://data.alpaca.markets"

_REPO_ROOT = Path(__file__).resolve().parent.parent
_LOCAL_DATA_DIR = _REPO_ROOT / "data" / "stock_agent"
_VPS_DATA_DIR = Path("/root/polymarket-bot/data/stock_agent")

_SECRET_SUFFIXES = ("_KEY", "_SECRET", "_TOKEN", "_PASSWORD")
_SECRET_EXTRA_NAMES = frozenset({"HEARTBEAT_PING_URL", "HEARTBEAT_URL", "IBKR_ACCOUNT"})
_TRUE_STRINGS = frozenset({"1", "true", "yes", "on"})
_FALSE_STRINGS = frozenset({"0", "false", "no", "off"})
_VALID_RESEARCH_PROVIDERS = frozenset({"perplexity", "openai", "anthropic"})
_IBKR_LOCALHOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_IBKR_HEALTH_CLIENT_ID = 90
DEFAULT_IBKR_GATEWAY_MODE_FILE = "/run/ibkr-gateway-health/mode"
FORBIDDEN_IBKR_ENV_CREDENTIALS: tuple[str, ...] = (
    "IBKR_PASSWORD",
    "IBKR_USERNAME",
    "IB_PASSWORD",
    "IB_LOGIN_ID",
    "IbPassword",
    "IbLoginId",
)

# Retired v0 OPTIONS_* fields removed per OPTIONS_DESK_PLAN.md R3 / Slice I.
RETIRED_OPTIONS_V0_NAMES: tuple[str, ...] = (
    "OPTIONS_MAX_POSITIONS",
    "OPTIONS_MAX_SINGLE_TRADE_PCT",
    "OPTIONS_MAX_TOTAL_EXPOSURE_PCT",
    "OPTIONS_AUTO_CLOSE_PROFIT_PCT",
    "OPTIONS_AUTO_CLOSE_DTE",
    "OPTIONS_MIN_DTE",
    "OPTIONS_MAX_DTE",
    "OPTIONS_MIN_PREMIUM_PCT",
    "OPTIONS_SPREAD_WIDTH_MIN",
    "OPTIONS_SPREAD_WIDTH_MAX",
    "OPTIONS_MIN_RR_RATIO",
)

# Canonical option family sets (INTERFACES.md §2 / OPTIONS_DESK_PLAN.md R1).
DEFAULT_OPTIONS_FAMILIES: tuple[str, ...] = (
    "long_call",
    "long_put",
    "call_debit_spread",
    "put_debit_spread",
)

WAVE1_OPEN_FAMILIES: frozenset[str] = frozenset({
    "long_call",
    "long_put",
    "call_debit_spread",
    "put_debit_spread",
    "put_credit_spread",
    "call_credit_spread",
    "iron_condor",
    "long_straddle",
    "long_strangle",
    "protective_put",
    "index_put_hedge",
})

NON_WAVE1_FAMILIES: frozenset[str] = frozenset({
    "iron_butterfly",
    "cash_secured_put",
    "covered_call",
    "collar",
    "calendar",
    "diagonal",
    "custom",
})

ALL_KNOWN_FAMILIES: frozenset[str] = WAVE1_OPEN_FAMILIES | NON_WAVE1_FAMILIES

# Official IBKR Options Trading Permission Levels mapping:
# https://www.interactivebrokers.com/lib/cstools/faq/content/1421263358
# - Level 1: Covered Call / Buy-Write
# - Level 2: Long Call/Put, Protective Put, Long Straddle/Strangle, Long Debit Spreads, Collar
# - Level 3: Short Put, Credit Spreads, Short Iron Condor, Butterfly, Debit Calendar, Diagonal (short leg first)
# - Level 4: Uncapped / Custom strategies
IBKR_FAMILY_MIN_OPTIONS_LEVEL: dict[str, int] = {
    "covered_call": 1,
    "long_call": 2,
    "long_put": 2,
    "protective_put": 2,
    "index_put_hedge": 2,
    "long_straddle": 2,
    "long_strangle": 2,
    "call_debit_spread": 2,
    "put_debit_spread": 2,
    "collar": 2,
    "cash_secured_put": 3,
    "put_credit_spread": 3,
    "call_credit_spread": 3,
    "iron_condor": 3,
    "iron_butterfly": 3,
    "calendar": 3,
    "diagonal": 3,
    "custom": 4,
}

IbkrAttestedOptionsLevel = Literal["unknown", 0, 1, 2, 3, 4]
_IBKR_ACCOUNT_FP_RE = re.compile(r"^[0-9a-f]{12}$")
_IBKR_EPOCH_ID_RE = re.compile(r"^ep-[0-9a-f]{8,32}$")

_LEGACY_FAMILY_ALIASES: dict[str, str] = {
    "bull_call_spread": "call_debit_spread",
    "bear_put_spread": "put_debit_spread",
}

_FAMILY_STAGE_TIGHTNESS_RANK: dict[str, int] = {
    "active": 0,
    "probation": 1,
    "demoted": 2,
    "paused": 3,
    "killed": 4,
}
_FAMILY_STAGE_PREFIX = "OPTIONS_FAMILY_STAGE_"

# R3 hard code ceilings (OPTIONS_DESK_PLAN.md R3: 25% total / 24 structures / 3% per trade).
OPTIONS_HARD_MAX_LOSS_TOTAL_PCT = 0.25
OPTIONS_HARD_MAX_STRUCTURES = 24
OPTIONS_HARD_PER_TRADE_LOSS_PCT = 0.03
OPTIONS_HARD_SESSION_NEW_RISK_PCT = 0.05
OPTIONS_HARD_SESSION_MAX_NEW_STRUCTURES = 8

# Mapping from RiskProfile field key (options_desk_risk.py) -> (Settings field, standard default, small default).
_OPTIONS_DESK_RISK_SPECS: tuple[tuple[str, str, float | int, float | int], ...] = (
    ("total_loss", "OPTIONS_DESK_MAX_LOSS_TOTAL_PCT", 0.20, 0.20),
    ("structures", "OPTIONS_DESK_MAX_STRUCTURES", 20, 8),
    ("probation_trade", "OPTIONS_DESK_PROBATION_MAX_LOSS_PCT", 0.01, 0.01),
    ("promoted_trade", "OPTIONS_DESK_PROMOTED_MAX_LOSS_PCT", 0.02, 0.015),
    ("session_risk", "OPTIONS_DESK_SESSION_NEW_RISK_PCT", 0.04, 0.04),
    ("session_count", "OPTIONS_DESK_SESSION_MAX_NEW_STRUCTURES", 6, 3),
    ("probation_session_count", "OPTIONS_DESK_SESSION_PROBATION_MAX_NEW_STRUCTURES", 3, 3),
    ("issuer", "OPTIONS_DESK_ISSUER_MAX_LOSS_PCT", 0.03, 0.03),
    ("sector", "OPTIONS_DESK_SECTOR_MAX_LOSS_PCT", 0.06, 0.06),
    ("expiry_week", "OPTIONS_DESK_EXPIRY_WEEK_MAX_LOSS_PCT", 0.08, 0.08),
    ("earnings_total", "OPTIONS_DESK_EARNINGS_TOTAL_MAX_LOSS_PCT", 0.03, 0.03),
    ("earnings_issuer", "OPTIONS_DESK_EARNINGS_ISSUER_MAX_LOSS_PCT", 0.01, 0.01),
    ("session_loss", "OPTIONS_DESK_SESSION_LOSS_STOP_PCT", 0.02, 0.02),
    ("rolling_probation", "OPTIONS_DESK_ROLLING20_PROBATION_LOSS_PCT", 0.04, 0.04),
    ("rolling_pause", "OPTIONS_DESK_ROLLING20_PAUSE_LOSS_PCT", 0.07, 0.07),
    ("pause_sessions", "OPTIONS_DESK_ROLLING20_PAUSE_SESSIONS", 5, 5),
    ("assignment_issuer", "OPTIONS_DESK_GROSS_ASSIGNMENT_ISSUER_PCT", 0.25, 0.25),
    ("assignment_total", "OPTIONS_DESK_GROSS_ASSIGNMENT_TOTAL_PCT", 0.40, 0.40),
)
_OPTIONS_DESK_DEFAULT_BY_FIELD: dict[str, float | int] = {
    field_name: std_default for _, field_name, std_default, _ in _OPTIONS_DESK_RISK_SPECS
}

_OPTIONS_PAUSE_FILENAMES: tuple[str, ...] = (
    "PAUSED",
    "OPTIONS_PAUSED",
    "options-paused",
    "options-deploy-freeze",
)

_DEFAULT_DISCORD_CHANNEL_ENV: tuple[tuple[str, str, str], ...] = (
    ("announcements", "DISCORD_CH_ANNOUNCEMENTS", "1488045682710413312"),
    ("portfolio", "DISCORD_CH_PORTFOLIO", "1488045688171266138"),
    ("thesis", "DISCORD_CH_THESIS", "1488045703929401505"),
    ("trades", "DISCORD_CH_TRADES", "1488045709113426080"),
    ("daily_pnl", "DISCORD_CH_DAILY_PNL", "1488045714905759895"),
    ("risk", "DISCORD_CH_RISK", "1488045720241049661"),
    ("market_monitor", "DISCORD_CH_MARKET", "1488045725949366435"),
    ("screener", "DISCORD_CH_SCREENER", "1488045736938442784"),
    ("analyst", "DISCORD_CH_ANALYST", "1488045742458404886"),
    ("macro", "DISCORD_CH_MACRO", "1488045747965395075"),
    ("system_logs", "DISCORD_CH_LOGS", "1488045758627315782"),
    ("trade_history", "DISCORD_CH_HISTORY", "1488045763995893760"),
    ("what_bot_did", "DISCORD_CH_WHAT_BOT_DID", "1488046586272419860"),
    ("weekly_eli5", "DISCORD_CH_WEEKLY_ELI5", "1488046604798787605"),
)

_DEFAULT_PRIORITY_SYMBOLS = ["ANET", "BK", "GS", "JPM"]

_REQUIRED_SEMICONDUCTOR_CLUSTER_MEMBERS = ("NVDA", "AMD", "SMH", "SOXX")

_DEFAULT_SYMBOL_CLUSTERS: dict[str, list[str]] = {
    "Semiconductors": [
        "NVDA", "AMD", "AVGO", "TSM", "ASML", "MU", "INTC", "AMAT", "LRCX",
        "KLAC", "MRVL", "QCOM", "TXN", "ON", "ARM", "MCHP", "NXPI", "ADI", "SMH", "SOXX",
    ],
    "MegaCapTech": [
        "AAPL", "MSFT", "GOOGL", "GOOG", "META", "AMZN", "NVDA", "TSLA",
        "ORCL", "CRM", "ADBE",
    ],
    "ChinaADRs": ["BABA", "PDD", "JD", "BIDU", "NTES", "TCEHY", "NIO", "LI", "XPEV"],
    "Healthcare": [
        "LLY", "JNJ", "MRK", "PFE", "ABBV", "AMGN", "UNH", "BMY", "GILD",
        "ABT", "MDT", "TMO", "DHR", "ISRG", "REGN", "VRTX",
    ],
    "Financials": [
        "JPM", "BAC", "WFC", "GS", "MS", "C", "BRK.B", "V", "MA", "AXP",
        "BLK", "SCHW", "COF", "USB", "BK",
    ],
    "ConsumerDiscretionary": [
        "TJX", "AMZN", "HD", "LOW", "NKE", "SBUX", "MCD", "BKNG", "TSLA",
        "LULU", "ROST", "MELI",
    ],
    "Energy": ["XOM", "CVX", "COP", "OXY", "SLB", "EOG", "PXD", "MPC", "PSX"],
    "Industrials": [
        "ETN", "CAT", "DE", "HON", "UNP", "GE", "RTX", "LMT", "BA", "MMM",
        "EMR", "ITW",
    ],
}

_DEFAULT_SECTOR_MAP: dict[str, str] = {
    # Technology / Semiconductors
    "NVDA": "Technology", "AMD": "Technology", "AVGO": "Technology",
    "TSM": "Technology", "ASML": "Technology", "MU": "Technology",
    "INTC": "Technology", "AMAT": "Technology", "LRCX": "Technology",
    "KLAC": "Technology", "MRVL": "Technology", "QCOM": "Technology",
    "TXN": "Technology", "ON": "Technology", "ARM": "Technology",
    "ANET": "Technology", "SMH": "Technology", "SOXX": "Technology",
    # Technology / Software & Platforms
    "AAPL": "Technology", "MSFT": "Technology", "GOOGL": "Technology",
    "GOOG": "Technology", "META": "Technology", "ORCL": "Technology",
    "CRM": "Technology", "ADBE": "Technology",
    # Consumer discretionary
    "AMZN": "Consumer Discretionary", "TSLA": "Consumer Discretionary",
    "TJX": "Consumer Discretionary", "HD": "Consumer Discretionary",
    "LOW": "Consumer Discretionary", "NKE": "Consumer Discretionary",
    "SBUX": "Consumer Discretionary", "MCD": "Consumer Discretionary",
    "BKNG": "Consumer Discretionary", "LULU": "Consumer Discretionary",
    "ROST": "Consumer Discretionary",
    # China ADRs
    "BABA": "Consumer Discretionary", "PDD": "Consumer Discretionary",
    "JD": "Consumer Discretionary", "MELI": "Consumer Discretionary",
    "BIDU": "Communication Services", "NTES": "Communication Services",
    # Healthcare
    "LLY": "Healthcare", "JNJ": "Healthcare", "MRK": "Healthcare",
    "PFE": "Healthcare", "ABBV": "Healthcare", "AMGN": "Healthcare",
    "UNH": "Healthcare", "BMY": "Healthcare", "GILD": "Healthcare",
    "ABT": "Healthcare", "MDT": "Healthcare", "TMO": "Healthcare",
    "DHR": "Healthcare", "ISRG": "Healthcare", "REGN": "Healthcare",
    "VRTX": "Healthcare",
    # Financials
    "JPM": "Financials", "BAC": "Financials", "WFC": "Financials",
    "GS": "Financials", "MS": "Financials", "C": "Financials",
    "BRK.B": "Financials", "V": "Financials", "MA": "Financials",
    "AXP": "Financials", "BLK": "Financials", "SCHW": "Financials",
    "BK": "Financials", "COF": "Financials", "USB": "Financials",
    # Industrials
    "ETN": "Industrials", "CAT": "Industrials", "DE": "Industrials",
    "HON": "Industrials", "UNP": "Industrials", "GE": "Industrials",
    "RTX": "Industrials", "LMT": "Industrials", "BA": "Industrials",
    "MMM": "Industrials", "EMR": "Industrials", "ITW": "Industrials",
    # Energy
    "XOM": "Energy", "CVX": "Energy", "COP": "Energy", "OXY": "Energy",
    "SLB": "Energy", "EOG": "Energy",
}

_DEFAULT_CONVICTION_SIZE_MAP: dict[int, float] = {
    6: 0.03,  # starter: below CONVICTION_FULL_SIZE_MIN
    7: 0.05,
    8: 0.07,
    9: 0.08,
    10: 0.10,
}

# Field name -> environment variable name when they differ.
_ENV_ALIASES: dict[str, str] = {
    "MODE": "STOCK_AGENT_MODE",
    "DATA_DIR": "STOCK_DATA_DIR",
    "LOG_LEVEL": "STOCK_LOG_LEVEL",
    "HEARTBEAT_URL": "STOCK_HEARTBEAT_URL",
}


class SettingsError(ValueError):
    """Plain-language startup configuration error."""


class _ClassOrInstanceMethod:
    """Descriptor allowing ``Config.fn(...)`` and ``Config().fn(...)`` identically."""

    def __init__(self, fn: Callable[..., Any]) -> None:
        self._fn = fn

    def __get__(self, obj: Any, objtype: type | None = None) -> Callable[..., Any]:
        target = objtype if obj is None else obj
        return lambda *args, **kwargs: self._fn(target, *args, **kwargs)


def _default_data_dir() -> Path:
    try:
        return _VPS_DATA_DIR if _VPS_DATA_DIR.exists() else _LOCAL_DATA_DIR
    except (PermissionError, OSError):
        return _LOCAL_DATA_DIR


def _default_discord_channels() -> dict[str, str]:
    return {key: default for key, _, default in _DEFAULT_DISCORD_CHANNEL_ENV}


def _is_secret_field(name: str) -> bool:
    return name.endswith(_SECRET_SUFFIXES) or name in _SECRET_EXTRA_NAMES


def _parse_strict_bool(value: Any, env_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in _TRUE_STRINGS:
            return True
        if cleaned in _FALSE_STRINGS:
            return False
    raise SettingsError(
        f"Invalid boolean in {env_name}={value!r}: expected true/false, 1/0, yes/no, or on/off."
    )


def _candidate_data_dirs(data_dir: Path) -> list[Path]:
    dirs = [data_dir]
    if data_dir.parent.name == "data":
        dirs.append(data_dir.parent)
    return dirs


def pause_marker_present(path: Path) -> bool:
    """Security S3: an opening-only pause marker fails CLOSED. Only a clean "no such file"
    (lstat FileNotFoundError) means not paused; a regular file, any symlink (dangling or
    not), any non-regular file and any other OSError all mean PAUSED. Exits never read it."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return True


def _pause_file_exists(data_dir: Path) -> bool:
    return any(pause_marker_present(base / "PAUSED") for base in _candidate_data_dirs(data_dir))


def _options_pause_file_reasons(data_dir: Path) -> list[str]:
    found: list[str] = []
    for base in _candidate_data_dirs(data_dir):
        for marker in _OPTIONS_PAUSE_FILENAMES:
            if pause_marker_present(base / marker):
                reason = f"file:{marker}"
                if reason not in found:
                    found.append(reason)
    return found


def normalize_option_family(raw_family: str) -> str:
    """Normalize canonical or legacy option family name; raises ValueError on unknown."""
    cleaned = str(raw_family).strip().lower()
    cleaned = _LEGACY_FAMILY_ALIASES.get(cleaned, cleaned)
    if cleaned not in ALL_KNOWN_FAMILIES:
        raise ValueError(f"Unknown option family {raw_family!r}")
    return cleaned


def ibkr_account_fingerprint(account: str) -> str:
    """Return the 12-hex SHA-256 prefix of an IBKR account id (safe for logs, state, and .env)."""
    cleaned = str(account or "").strip()
    if not cleaned:
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]


def ibkr_family_min_options_level(family: str) -> int:
    """Return the minimum IBKR Options Trading Permission Level (1..4) for ``family``."""
    canonical = normalize_option_family(family)
    return IBKR_FAMILY_MIN_OPTIONS_LEVEL[canonical]


def _parse_ibkr_options_level(value: Any) -> IbkrAttestedOptionsLevel:
    if isinstance(value, bool):
        raise ValueError(
            "IBKR_OPTIONS_LEVEL must be 'unknown' or an integer level 0..4, not a boolean"
        )
    if value is None:
        return "unknown"
    if isinstance(value, int):
        if 0 <= value <= 4:
            return value  # type: ignore[return-value]
        raise ValueError(f"IBKR_OPTIONS_LEVEL must be 'unknown' or 0..4 (got {value})")
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in {"", "unknown"}:
            return "unknown"
        if cleaned in {"none", "0", "level_0", "level0"}:
            return 0
        for lvl in (1, 2, 3, 4):
            if cleaned in {str(lvl), f"level_{lvl}", f"level{lvl}"}:
                return lvl  # type: ignore[return-value]
    raise ValueError(f"IBKR_OPTIONS_LEVEL must be 'unknown' or 0..4 (got {value!r})")


def _parse_ibkr_options_attestation_spec(
    raw: str,
) -> tuple[IbkrAttestedOptionsLevel, str, str]:
    cleaned = str(raw or "").strip()
    if cleaned.lower() in {"", "unknown"}:
        return "unknown", "", ""
    parts = cleaned.split(":")
    if len(parts) != 3:
        raise ValueError(
            "IBKR_OPTIONS_LEVEL_ATTESTATION must be 'unknown' or '<level>:<12hex_fp>:<epoch_id>'"
        )
    lvl_s, fp_s, ep_s = (p.strip() for p in parts)
    lvl = _parse_ibkr_options_level(lvl_s)
    fp = fp_s.lower()
    if lvl == "unknown":
        if fp or ep_s:
            raise ValueError(
                "IBKR_OPTIONS_LEVEL_ATTESTATION with 'unknown' level must not include binding tokens"
            )
        return "unknown", "", ""
    if not _IBKR_ACCOUNT_FP_RE.fullmatch(fp):
        raise ValueError(
            "IBKR_OPTIONS_LEVEL_ATTESTATION account fingerprint must be 12 lowercase hex chars"
        )
    if not _IBKR_EPOCH_ID_RE.fullmatch(ep_s):
        raise ValueError(
            "IBKR_OPTIONS_LEVEL_ATTESTATION epoch_id must match 'ep-<hex>'"
        )
    return lvl, fp, ep_s


@dataclass(frozen=True)
class IbkrOptionsLevelAttestation:
    """Evaluated operator options-level attestation bound to pinned account fingerprint and epoch."""

    attested_level: IbkrAttestedOptionsLevel
    effective_level: int | None
    valid: bool
    reason: str
    attested_account_fp: str = ""
    attested_epoch_id: str = ""

    def check_minimum_level(
        self, minimum_level: int
    ) -> Literal["permitted", "denied", "pending"]:
        if not self.valid or self.effective_level is None:
            return "pending"
        if int(self.effective_level) < int(minimum_level):
            return "denied"
        return "permitted"

    def required_level(self, family: str) -> int:
        return ibkr_family_min_options_level(family)

    def check_family(self, family: str) -> Literal["permitted", "denied", "pending"]:
        return self.check_minimum_level(self.required_level(family))

    def allowed_family(self, family: str) -> bool:
        return self.check_family(family) == "permitted"

    def permission_to_request(self, family: str) -> str:
        return f"IBKR Options Level {self.required_level(family)}"


def _pick_attr(target: Any, *names: str) -> Any:
    for name in names:
        val = getattr(target, name, None)
        if val is not None and val != "":
            return val
    return None


def resolve_ibkr_options_level(
    config: Any = None,
    *,
    store: Any = None,
    epoch_id: str | None = None,
    pinned_account_fp: str | None = None,
    broker_account_fp: str | None = None,
) -> IbkrOptionsLevelAttestation:
    """Resolve the operator-attested IBKR options level against pinned account and active epoch.

    Changing ``IBKR_ACCOUNT``, connecting to a different broker account, or cutting a new
    ``broker_epoch`` invalidates the attestation immediately (``valid=False``, ``effective_level=None``)
    without raising during config load so existing equity stops and option exits stay operational.
    """
    target = Config if config is None else config

    compact_raw = _pick_attr(
        target, "IBKR_OPTIONS_LEVEL_ATTESTATION", "ibkr_options_level_attestation"
    )
    raw_level = _pick_attr(target, "IBKR_OPTIONS_LEVEL", "ibkr_options_level", "options_level")
    raw_fp = _pick_attr(
        target,
        "IBKR_OPTIONS_LEVEL_ACCOUNT_FP",
        "ibkr_options_level_account_fp",
        "options_level_account_fp",
    )
    raw_ep = _pick_attr(
        target,
        "IBKR_OPTIONS_LEVEL_EPOCH_ID",
        "ibkr_options_level_epoch_id",
        "options_level_epoch_id",
    )

    if compact_raw is not None and raw_level is None and raw_fp is None and raw_ep is None:
        try:
            parsed_level, att_fp, att_epoch = _parse_ibkr_options_attestation_spec(str(compact_raw))
        except ValueError:
            return IbkrOptionsLevelAttestation(
                attested_level="unknown",
                effective_level=None,
                valid=False,
                reason="ibkr_options_level_invalid",
            )
    else:
        try:
            parsed_level = _parse_ibkr_options_level(
                "unknown" if raw_level is None else raw_level
            )
        except ValueError:
            return IbkrOptionsLevelAttestation(
                attested_level="unknown",
                effective_level=None,
                valid=False,
                reason="ibkr_options_level_invalid",
            )
        att_fp = "" if raw_fp is None else str(raw_fp).strip().lower()
        att_epoch = "" if raw_ep is None else str(raw_ep).strip()

    if parsed_level == "unknown":
        return IbkrOptionsLevelAttestation(
            attested_level="unknown",
            effective_level=None,
            valid=False,
            reason="ibkr_options_level_unattested",
            attested_account_fp=att_fp,
            attested_epoch_id=att_epoch,
        )

    if not _IBKR_ACCOUNT_FP_RE.fullmatch(att_fp) or not _IBKR_EPOCH_ID_RE.fullmatch(att_epoch):
        return IbkrOptionsLevelAttestation(
            attested_level=parsed_level,
            effective_level=None,
            valid=False,
            reason="ibkr_options_level_missing_binding",
            attested_account_fp=att_fp,
            attested_epoch_id=att_epoch,
        )

    if pinned_account_fp is not None:
        clean_pinned_fp = str(pinned_account_fp).strip().lower()
    else:
        raw_acct = _pick_attr(target, "IBKR_ACCOUNT", "ibkr_account", "account")
        clean_pinned_fp = ibkr_account_fingerprint(str(raw_acct or ""))
    if not clean_pinned_fp:
        return IbkrOptionsLevelAttestation(
            attested_level=parsed_level,
            effective_level=None,
            valid=False,
            reason="ibkr_account_not_pinned",
            attested_account_fp=att_fp,
            attested_epoch_id=att_epoch,
        )
    if clean_pinned_fp != att_fp:
        return IbkrOptionsLevelAttestation(
            attested_level=parsed_level,
            effective_level=None,
            valid=False,
            reason="ibkr_options_level_pinned_account_mismatch",
            attested_account_fp=att_fp,
            attested_epoch_id=att_epoch,
        )

    if broker_account_fp is not None:
        clean_broker_fp = str(broker_account_fp).strip().lower()
        if not clean_broker_fp or clean_broker_fp != att_fp:
            return IbkrOptionsLevelAttestation(
                attested_level=parsed_level,
                effective_level=None,
                valid=False,
                reason="ibkr_options_level_broker_account_mismatch",
                attested_account_fp=att_fp,
                attested_epoch_id=att_epoch,
            )

    resolved_epoch_id = str(epoch_id).strip() if epoch_id is not None else ""
    if not resolved_epoch_id and store is not None:
        from stock_agent import broker_epoch

        ep = broker_epoch.read(store)
        if ep.implicit or ep.broker != "ibkr" or not ep.epoch_id:
            return IbkrOptionsLevelAttestation(
                attested_level=parsed_level,
                effective_level=None,
                valid=False,
                reason="ibkr_epoch_uninitialized",
                attested_account_fp=att_fp,
                attested_epoch_id=att_epoch,
            )
        if not ep.account_fp:
            return IbkrOptionsLevelAttestation(
                attested_level=parsed_level,
                effective_level=None,
                valid=False,
                reason="ibkr_epoch_unbound",
                attested_account_fp=att_fp,
                attested_epoch_id=att_epoch,
            )
        if str(ep.account_fp).strip().lower() != att_fp:
            return IbkrOptionsLevelAttestation(
                attested_level=parsed_level,
                effective_level=None,
                valid=False,
                reason="ibkr_options_level_epoch_account_mismatch",
                attested_account_fp=att_fp,
                attested_epoch_id=att_epoch,
            )
        resolved_epoch_id = str(ep.epoch_id).strip()

    if not resolved_epoch_id:
        return IbkrOptionsLevelAttestation(
            attested_level=parsed_level,
            effective_level=None,
            valid=False,
            reason="ibkr_epoch_unverified",
            attested_account_fp=att_fp,
            attested_epoch_id=att_epoch,
        )
    if resolved_epoch_id != att_epoch:
        return IbkrOptionsLevelAttestation(
            attested_level=parsed_level,
            effective_level=None,
            valid=False,
            reason="ibkr_options_level_epoch_mismatch",
            attested_account_fp=att_fp,
            attested_epoch_id=att_epoch,
        )

    return IbkrOptionsLevelAttestation(
        attested_level=parsed_level,
        effective_level=int(parsed_level),
        valid=True,
        reason="verified",
        attested_account_fp=att_fp,
        attested_epoch_id=att_epoch,
    )


def _validate_family_stage_overrides(raw: Mapping[str, Any]) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for raw_family, raw_stage in raw.items():
        fam = normalize_option_family(str(raw_family))
        stage = str(raw_stage).strip().lower()
        if stage not in _FAMILY_STAGE_TIGHTNESS_RANK:
            allowed = ", ".join(_FAMILY_STAGE_TIGHTNESS_RANK)
            raise ValueError(
                f"Invalid stage override {raw_stage!r} for family {fam!r} (expected one of: {allowed})"
            )
        normalized[fam] = stage
    return normalized


def _merge_stage_overrides(target: dict[str, str], incoming: Mapping[str, str]) -> None:
    for fam, stage in incoming.items():
        prev = target.get(fam)
        if prev is None or _FAMILY_STAGE_TIGHTNESS_RANK[stage] >= _FAMILY_STAGE_TIGHTNESS_RANK[prev]:
            target[fam] = stage


def _parse_stage_overrides_spec(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        return _validate_family_stage_overrides(raw)
    if not isinstance(raw, str):
        raise ValueError("Stage overrides must be a mapping or 'family:stage,family=stage' string")
    text = raw.strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON stage overrides: {exc.msg}") from exc
        if not isinstance(decoded, Mapping):
            raise ValueError("JSON stage overrides must decode to an object")
        return _validate_family_stage_overrides(decoded)
    merged: dict[str, str] = {}
    for token in text.replace(";", ",").split(","):
        item = token.strip()
        if not item:
            continue
        sep = ":" if ":" in item else ("=" if "=" in item else None)
        if sep is None:
            raise ValueError(
                f"Invalid stage override entry {item!r}; expected 'family:stage' or 'family=stage'"
            )
        fam_raw, stage_raw = item.split(sep, 1)
        validated = _validate_family_stage_overrides({fam_raw.strip(): stage_raw.strip()})
        _merge_stage_overrides(merged, validated)
    return merged


class Settings(BaseModel):
    """Single validated settings object loaded at startup."""

    model_config = ConfigDict(extra="ignore", validate_default=True)

    _BOOL_FIELDS: ClassVar[frozenset[str]] = frozenset({
        "STOCK_AGENT_LIVE_CONFIRMED",
        "STOCK_TRADING_PAUSED",
        "STOCK_AGENT_CREDENTIAL_PROXY",
        "RISK_PAUSE_NEW_BUYS",
        "MARGIN_ENABLED",
        "EARNINGS_CHECK_ENABLED",
        "FMP_QUOTES_ENABLED",
        "TIPRANKS_ENABLED",
        "ORATS_ENABLED",
        "UNUSUAL_WHALES_ENABLED",
        "OPTIONS_ENABLED",
        "OPTIONS_ENGINE_V2",
        "OPTIONS_DESK_ENABLED",
        "OPTIONS_DESK_LEDGER",
        "OPTIONS_EXEC_V2",
        "OPTIONS_PAUSED",
        "IBKR_ALLOW_LIVE",
        "IBKR_READ_ONLY",
        "RESEARCH_SHARE_NOTES",
        "RESEARCH_SHADOW_WEEKLY_DEEP",
        "RESEARCH_SHADOW_BUY_SECOND_OPINION",
    })

    # ── Broker, mode & safety locks (owned by security_config / broker_execution) ──
    BROKER: Literal["alpaca", "ibkr"] = "alpaca"
    ALPACA_API_KEY: str = ""
    ALPACA_SECRET_KEY: str = ""
    ALPACA_BASE_URL: str = PAPER_ALPACA_BASE_URL
    ALPACA_DATA_URL: str = DEFAULT_ALPACA_DATA_URL
    ALPACA_DATA_FEED: str = "iex"
    MODE: Literal["PAPER", "LIVE"] = "PAPER"
    STOCK_AGENT_LIVE_CONFIRMED: bool = False
    STOCK_TRADING_PAUSED: bool = False
    STOCK_AGENT_CREDENTIAL_PROXY: bool = False
    IBKR_HOST: str = "127.0.0.1"
    IBKR_PORT: int = Field(default=4001, ge=1, le=65535)
    IBKR_CLIENT_ID: int = Field(default=17, ge=1)
    IBKR_ACCOUNT: str = ""
    IBKR_ALLOW_LIVE: bool = False
    IBKR_READ_ONLY: bool = False
    IBKR_MARKET_DATA_TYPE: Literal["auto", "realtime"] = "realtime"
    IBKR_GATEWAY_MODE_FILE: str = DEFAULT_IBKR_GATEWAY_MODE_FILE
    # Stage 2 rollback witness (stage2_witness): an absolute path OUTSIDE DATA_DIR and the
    # checkout, in a 0700 directory owned by the bot (Ops: /var/lib/ibkr-stage2-witness).
    # Unset = no Stage 2 write (hold).
    IBKR_STAGE2_WITNESS_FILE: str = ""
    # The account's securities regime as the operator expects it (margin_no_borrow | cash |
    # regt | portfolio). Entries need TradingType-S to equal it; unset = no new trades.
    # Lead 29 Dec: live runs margin_no_borrow only (the broker's exact TradingType-S STKNOPT),
    # valid only with LIVE + IBKR_ALLOW_LIVE + MARGIN_ENABLED false + every options switch off.
    IBKR_EXPECTED_REGIME: Literal["", "margin_no_borrow", "cash", "regt", "portfolio"] = ""
    # Lead ruling F6: the staged entry budget (1 = the one-share probe, 2 = small US stock
    # longs, 3 = policy caps). Unset, or anything but 1/2/3, = stage 1 (entry_fence).
    IBKR_ENTRY_STAGE: str = ""
    # Stage 2 items 5/6 (lead 8 Dec): one USD amount per Stage 2 trading day; can only
    # lower Risk's code ceilings (stage2_caps). A day beyond the list = no new entry.
    IBKR_S2_POSITION_CAPS_USD: str = "1000,1000,1250,1250,1250"
    IBKR_S2_INVESTED_CAPS_USD: str = "3000,3000,4000,4000,4000"
    # Lead PDT rulings (29 Dec 2026): the owner's PDT waiver (stock_agent.ibkr.pdt_waiver);
    # no.<YYYYMMDDTHHMMSSZ> twice and the evidence sha256. Unset = no waiver coverage.
    IBKR_PDT_WAIVER_ANSWER: str = ""
    IBKR_PDT_WAIVER_RECONFIRM: str = ""
    IBKR_PDT_WAIVER_EVIDENCE_SHA256: str = ""
    IBKR_OPTIONS_LEVEL: IbkrAttestedOptionsLevel = "unknown"
    IBKR_OPTIONS_LEVEL_ACCOUNT_FP: str = ""
    IBKR_OPTIONS_LEVEL_EPOCH_ID: str = ""

    # ── Research pipeline & LLM routes (owned by research_pipeline) ────────────────
    PERPLEXITY_API_KEY: str = ""
    OPENAI_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""
    RESEARCH_PROVIDER_ORDER: tuple[str, ...] = ("perplexity", "openai", "anthropic")
    RESEARCH_PERPLEXITY_MODEL: str = "anthropic/claude-sonnet-5-5"
    RESEARCH_OPENAI_MODEL: str = "gpt-6-luna"
    RESEARCH_ANTHROPIC_MODEL: str = "claude-sonnet-5-5"
    RESEARCH_OPENAI_CONFIRM_MODEL: str = "gpt-5.6-luna"
    RESEARCH_ANTHROPIC_CONFIRM_MODEL: str = "claude-haiku-5-5"
    RESEARCH_PERPLEXITY_CONFIRM_MODEL: str = "openai/gpt-6-luna"
    RESEARCH_THESIS_MAX_AGE_H: int = Field(default=96, ge=1)
    RESEARCH_MAX_ADJUSTMENT: int = Field(default=1, ge=0, le=1)
    RESEARCH_WEEKLY_BUDGET_USD: float = Field(default=15.0, ge=0.0)
    OPTIONS_STRATEGIST_SESSION_BUDGET_USD: float = Field(default=0.25, ge=0.0, le=0.25)
    OPTIONS_STRATEGIST_WEEKLY_BUDGET_USD: float = Field(default=1.25, ge=0.0, le=1.25)
    RESEARCH_EXIT_RESERVE_PCT: int = Field(default=20, ge=0, lt=100)
    RESEARCH_MAX_MODEL_EXITS_PER_SESSION: int = Field(default=4, ge=1)
    RESEARCH_SHARE_NOTES: bool = False
    RESEARCH_SHADOW_WEEKLY_DEEP: bool = False
    RESEARCH_SHADOW_BUY_SECOND_OPINION: bool = False

    # ── News, options data & market data providers (owned by news_data / security_config) ──
    FMP_API_KEY: str = ""
    FMP_QUOTES_ENABLED: bool = True
    FINNHUB_API_KEY: str = ""
    SEC_USER_AGENT: str = ""
    ORATS_ENABLED: bool = False
    ORATS_API_TOKEN: str = ""
    UNUSUAL_WHALES_ENABLED: bool = False
    UNUSUAL_WHALES_API_KEY: str = ""
    TIPRANKS_ENABLED: bool = True
    TIPRANKS_MIN_SMART_SCORE: int = Field(default=8, ge=1, le=10)
    TIPRANKS_UNIVERSE_LIMIT: int = Field(default=100, ge=1, le=10_000)
    TIPRANKS_UNIVERSE_SLICE: int = Field(default=20, ge=0, le=10_000)
    PRIORITY_SYMBOLS: list[str] = Field(default_factory=lambda: list(_DEFAULT_PRIORITY_SYMBOLS))
    MIN_MARKET_CAP: int = Field(default=10_000_000_000, ge=0)
    UNIVERSE_SIZE: int = Field(default=50, ge=1)
    DEEP_ANALYSIS_SIZE: int = Field(default=20, ge=1)

    # ── Alerts & reporting (owned by alerts_reporting) ─────────────────────────────
    DISCORD_BOT_TOKEN: str = ""
    DISCORD_CHANNELS: dict[str, str] = Field(default_factory=_default_discord_channels)
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""
    HEARTBEAT_URL: str = ""
    HEARTBEAT_PING_URL: str = ""
    HEARTBEAT_INTERVAL_SEC: int = Field(default=300, ge=1)
    ALERT_CRITICAL_REMIND_SEC: int = Field(default=3600, ge=1)
    ALERT_WARNING_COOLDOWN_SEC: int = Field(default=14400, ge=0)
    ALERT_INFO_COOLDOWN_SEC: int = Field(default=3600, ge=0)
    ALERT_OUTBOX_MAX_ITEMS: int = Field(default=200, ge=1)
    # lead R-N3 (B12): non-secret, operator-bumped whenever an alert route's TARGET changes
    # under an unchanged name; pending incident pages queued under another epoch are held
    ALERT_ROUTE_EPOCH: int = Field(default=0, ge=0, le=9999)

    # ── Risk limits (owned by risk_limits / security_config) ───────────────────────
    MAX_POSITION_PCT: float = Field(default=0.15, gt=0.0, le=1.0)
    MARGIN_ENABLED: bool = True
    MAX_GROSS_EXPOSURE_PCT: float = Field(default=2.00, gt=0.0, le=2.0)
    MARGIN_MIN_EXCESS_PCT: float = Field(default=0.25, gt=0.0, lt=1.0)
    MARGIN_TRIM_EXCESS_PCT: float = Field(default=0.15, gt=0.0, lt=1.0)
    MARGIN_INTEREST_RATE_PCT: float = Field(default=6.5, ge=0.0, le=100.0)
    MAX_POSITIONS: int = Field(default=20, ge=1)
    MAX_NEW_STOCK_POSITIONS_PER_SESSION: int = Field(default=3, ge=1)
    MAX_SECTOR_PCT: float = Field(default=0.40, gt=0.0, le=1.0)
    MAX_CLUSTER_PCT: float = Field(default=0.48, gt=0.0, le=1.0)
    MIN_FREE_CASH_PCT: float = Field(default=0.02, ge=0.0, lt=1.0)
    MAX_INITIAL_STOP_RISK_PCT: float = Field(default=0.01, gt=0.0, le=1.0)
    CONVICTION_MAX_ADJUSTMENT: int = Field(default=1, ge=0, le=1)
    TOP_UP_TARGET_TOLERANCE: float = Field(default=0.90, gt=0.0, le=1.0)
    MAX_ENTRY_SIGNAL_HOURS: int = Field(default=96, ge=1)
    MAX_ENTRY_PRICE_DRIFT_PCT: float = Field(default=0.03, gt=0.0, lt=1.0)
    MAX_ENTRY_QUOTE_AGE_SECONDS: int = Field(default=60, ge=1)
    RISK_DRIFT_BUFFER_PCT: float = Field(default=0.02, ge=0.0, lt=1.0)
    RISK_TRIM_HEADROOM_PCT: float = Field(default=0.02, ge=0.0, lt=1.0)
    RISK_DRIFT_CONFIRM_SESSIONS: int = Field(default=2, ge=1)
    RISK_PAUSE_NEW_BUYS: bool = False
    DRAWDOWN_ALERT_PCT: float = Field(default=0.10, gt=0.0, lt=1.0)
    DRAWDOWN_THROTTLE_PCT: float = Field(default=0.15, gt=0.0, lt=1.0)
    DRAWDOWN_PAUSE_PCT: float = Field(default=0.20, gt=0.0, lt=1.0)
    DRAWDOWN_THROTTLE_SCALE: float = Field(default=0.50, gt=0.0, le=1.0)
    DRAWDOWN_RECOVERY_SESSIONS: int = Field(default=5, ge=1, le=10_000)
    DRAWDOWN_ROLLING_SESSIONS: int = Field(default=252, ge=2, le=10_000)
    DRAWDOWN_PAUSE_MAX_SESSIONS: int = Field(default=21, ge=1, le=10_000)
    # Legacy options path limits kept at 691e98a defaults, bounded by R3 hard ceilings (3% / 25% / 24).
    RISK_OPTION_MAX_LOSS_PCT: float = Field(
        default=0.03, gt=0.0, le=OPTIONS_HARD_PER_TRADE_LOSS_PCT
    )
    RISK_OPTION_TOTAL_LOSS_PCT: float = Field(
        default=0.10, gt=0.0, le=OPTIONS_HARD_MAX_LOSS_TOTAL_PCT
    )
    RISK_OPTION_MAX_STRUCTURES: int = Field(
        default=6, ge=1, le=OPTIONS_HARD_MAX_STRUCTURES
    )
    # Conviction floors (release 15). Every entry floor is read from here (stocks) or from
    # OptionsSettings via the OPTIONS_* fields below; nothing else hard-codes a grade.
    MIN_CONVICTION: int = Field(default=6, ge=1, le=10)  # stock raw + effective floor
    CONVICTION_FULL_SIZE_MIN: int = Field(default=7, ge=1, le=10)  # grades below are "starter" buys
    CONVICTION_RISK_OFF_STEP: int = Field(default=1, ge=0, le=4)  # cautious regime: floor + this
    MIN_CONVICTION_EVENT: int = Field(default=7, ge=1, le=10)  # news/earnings/bearish theses
    TOP_UP_MIN_CONVICTION: int = Field(default=8, ge=1, le=10)
    OWNER_MIN_CONVICTION: int = Field(default=7, ge=1, le=10)
    OPTIONS_MIN_EFFECTIVE_CONVICTION: int = Field(default=7, ge=1, le=10)
    OPTIONS_MIN_RAW_CONVICTION: int = Field(default=7, ge=1, le=10)
    OPTIONS_SINGLE_MIN_CONVICTION: int = Field(default=9, ge=1, le=10)  # a lone option is preferred
    OPTIONS_SINGLE_FALLBACK_MIN_CONVICTION: int = Field(default=8, ge=1, le=10)  # below: spreads only
    OWNER_OPTION_MIN_CONVICTION: int = Field(default=8, ge=1, le=10)
    STARTER_MAX_PER_SESSION: int = Field(default=2, ge=0, le=100)
    STARTER_MAX_EXPOSURE_PCT: float = Field(default=0.09, gt=0.0, le=1.0)
    # LIVE-mode isolation: with these off, LIVE keeps the pre-release floors (stock 7, spreads 8).
    STARTER_ALLOW_LIVE: bool = False
    OPTIONS_SPREAD_7_ALLOW_LIVE: bool = False
    OPTIONS_LIVE_MIN_EFFECTIVE_CONVICTION: int = Field(default=8, ge=1, le=10)
    CONVICTION_SIZE_MAP: dict[int, float] = Field(
        default_factory=lambda: dict(_DEFAULT_CONVICTION_SIZE_MAP)
    )
    STOP_ATR_PERIOD: int = Field(default=14, ge=1)
    STOP_ATR_MULTIPLE: float = Field(default=2.5, gt=0.0)
    STOP_LOSS_PCT_MIN: float = Field(default=0.07, gt=0.0, lt=1.0)
    STOP_LOSS_PCT_MAX: float = Field(default=0.12, gt=0.0, lt=1.0)
    STOP_LOSS_PCT: float = Field(default=0.07, gt=0.0, lt=1.0)
    SYMBOL_CLUSTERS: dict[str, list[str]] = Field(
        default_factory=lambda: copy.deepcopy(_DEFAULT_SYMBOL_CLUSTERS)
    )
    SECTOR_MAP: dict[str, str] = Field(default_factory=lambda: dict(_DEFAULT_SECTOR_MAP))

    # ── Options desk flags, kill switches & R3 ceilings (owned by options / security_config) ──
    OPTIONS_MODE: Literal["defined_risk", "close_only", "off"] = "defined_risk"
    OPTIONS_ENABLED: bool = True
    OPTIONS_ENGINE_V2: bool = False
    OPTIONS_DESK_ENABLED: bool = False
    OPTIONS_DESK_LEDGER: bool = False
    OPTIONS_EXEC_V2: bool = False
    OPTIONS_PAUSED: bool = False
    OPTIONS_RISK_PROFILE: Literal["standard", "small"] = "standard"
    OPTIONS_FAMILIES: tuple[str, ...] = DEFAULT_OPTIONS_FAMILIES
    OPTIONS_FAMILY_STAGE_OVERRIDES: dict[str, str] = Field(default_factory=dict)

    # R3 capital, concentration & brake limits (.env may only tighten active profile defaults;
    # hard ceilings 25% total / 24 structures / 3% per trade enforced in code).
    OPTIONS_DESK_MAX_LOSS_TOTAL_PCT: float = Field(
        default=0.20, gt=0.0, le=OPTIONS_HARD_MAX_LOSS_TOTAL_PCT
    )
    OPTIONS_DESK_MAX_STRUCTURES: int = Field(
        default=20, ge=1, le=OPTIONS_HARD_MAX_STRUCTURES
    )
    OPTIONS_DESK_PROBATION_MAX_LOSS_PCT: float = Field(default=0.01, gt=0.0, le=0.01)
    OPTIONS_DESK_PROMOTED_MAX_LOSS_PCT: float = Field(
        default=0.02, gt=0.0, le=OPTIONS_HARD_PER_TRADE_LOSS_PCT
    )
    OPTIONS_DESK_SESSION_NEW_RISK_PCT: float = Field(
        default=0.04, gt=0.0, le=OPTIONS_HARD_SESSION_NEW_RISK_PCT
    )
    OPTIONS_DESK_SESSION_MAX_NEW_STRUCTURES: int = Field(
        default=6, ge=1, le=OPTIONS_HARD_SESSION_MAX_NEW_STRUCTURES
    )
    OPTIONS_DESK_SESSION_PROBATION_MAX_NEW_STRUCTURES: int = Field(default=3, ge=1, le=3)
    OPTIONS_DESK_ISSUER_MAX_LOSS_PCT: float = Field(default=0.03, gt=0.0, le=0.03)
    OPTIONS_DESK_SECTOR_MAX_LOSS_PCT: float = Field(default=0.06, gt=0.0, le=0.06)
    OPTIONS_DESK_EXPIRY_WEEK_MAX_LOSS_PCT: float = Field(default=0.08, gt=0.0, le=0.08)
    OPTIONS_DESK_EARNINGS_TOTAL_MAX_LOSS_PCT: float = Field(default=0.03, gt=0.0, le=0.03)
    OPTIONS_DESK_EARNINGS_ISSUER_MAX_LOSS_PCT: float = Field(default=0.01, gt=0.0, le=0.01)
    OPTIONS_DESK_SESSION_LOSS_STOP_PCT: float = Field(default=0.02, gt=0.0, le=0.02)
    OPTIONS_DESK_ROLLING20_PROBATION_LOSS_PCT: float = Field(default=0.04, gt=0.0, le=0.04)
    OPTIONS_DESK_ROLLING20_PAUSE_LOSS_PCT: float = Field(default=0.07, gt=0.0, le=0.07)
    OPTIONS_DESK_ROLLING20_PAUSE_SESSIONS: int = Field(default=5, ge=5, le=252)
    OPTIONS_DESK_GROSS_ASSIGNMENT_ISSUER_PCT: float = Field(default=0.25, gt=0.0, le=0.25)
    OPTIONS_DESK_GROSS_ASSIGNMENT_TOTAL_PCT: float = Field(default=0.40, gt=0.0, le=0.40)

    # I30 IBKR equity-tiered options exposure & brake limits (validated against outer ceilings).
    IBKR_OPTIONS_RISK_PROFILE: Literal["EQUITY_TIERED"] = "EQUITY_TIERED"
    IBKR_OPTIONS_SMALL_MAX_XSP_LOSS_PCT: float = Field(default=0.05, gt=0.0, le=0.05)
    IBKR_OPTIONS_SMALL_MAX_OTHER_LOSS_PCT: float = Field(default=0.03, gt=0.0, le=0.03)
    IBKR_OPTIONS_SMALL_MAX_OPEN_LOSS_PCT: float = Field(default=0.40, gt=0.0, le=0.40)
    IBKR_OPTIONS_SMALL_MAX_NEW_SESSION_LOSS_PCT: float = Field(default=0.10, gt=0.0, le=0.10)
    IBKR_OPTIONS_SMALL_MAX_SLOTS: int = Field(default=12, ge=1, le=12)
    IBKR_OPTIONS_SMALL_MAX_OPENS_PER_SESSION: int = Field(default=4, ge=1, le=4)
    IBKR_OPTIONS_SMALL_SESSION_LOSS_LATCH_PCT: float = Field(default=0.04, gt=0.0, le=0.04)
    IBKR_OPTIONS_SMALL_ROLLING_PROBATION_PCT: float = Field(default=0.08, gt=0.0, le=0.08)
    IBKR_OPTIONS_SMALL_ROLLING_PAUSE_PCT: float = Field(default=0.12, gt=0.0, le=0.12)

    IBKR_OPTIONS_MID_MAX_XSP_LOSS_PCT: float = Field(default=0.03, gt=0.0, le=0.03)
    IBKR_OPTIONS_MID_MAX_OTHER_LOSS_PCT: float = Field(default=0.02, gt=0.0, le=0.02)
    IBKR_OPTIONS_MID_MAX_OPEN_LOSS_PCT: float = Field(default=0.30, gt=0.0, le=0.30)
    IBKR_OPTIONS_MID_MAX_NEW_SESSION_LOSS_PCT: float = Field(default=0.06, gt=0.0, le=0.06)
    IBKR_OPTIONS_MID_MAX_SLOTS: int = Field(default=10, ge=1, le=10)
    IBKR_OPTIONS_MID_MAX_OPENS_PER_SESSION: int = Field(default=3, ge=1, le=3)
    IBKR_OPTIONS_MID_SESSION_LOSS_LATCH_PCT: float = Field(default=0.03, gt=0.0, le=0.03)
    IBKR_OPTIONS_MID_ROLLING_PROBATION_PCT: float = Field(default=0.06, gt=0.0, le=0.06)
    IBKR_OPTIONS_MID_ROLLING_PAUSE_PCT: float = Field(default=0.10, gt=0.0, le=0.10)

    IBKR_OPTIONS_FRICTION_MAX_PCT: float = Field(default=0.22, gt=0.0, le=0.22)
    IBKR_OPTIONS_XSP_CONDOR_FRICTION_MAX_PCT: float = Field(default=0.25, gt=0.0, le=0.25)
    IBKR_OPTIONS_PLANNED_STOP_MAX_PCT: float = Field(default=0.0175, gt=0.0, le=0.0175)
    IBKR_OPTIONS_SHORT_PREMIUM_MAX_OPEN_LOSS_PCT: float = Field(default=0.20, gt=0.0, le=0.20)
    IBKR_OPTIONS_XSP_MAX_OPEN_LOSS_PCT: float = Field(default=0.15, gt=0.0, le=0.15)
    IBKR_OPTIONS_XSP_MAX_EXPIRY_WEEK_LOSS_PCT: float = Field(default=0.10, gt=0.0, le=0.10)
    IBKR_OPTIONS_XSP_MAX_STRUCTURES: int = Field(default=3, ge=1, le=3)
    IBKR_OPTIONS_XSP_MAX_SAME_BIAS: int = Field(default=2, ge=1, le=2)
    IBKR_OPTIONS_XSP_MAX_NET_DELTA_NOTIONAL_PCT: float = Field(default=1.0, gt=0.0, le=1.0)
    IBKR_OPTIONS_XSP_MAX_VOL_SHOCK_LOSS_PCT: float = Field(default=0.05, gt=0.0, le=0.05)
    IBKR_OPTIONS_CORRELATED_DIRECTIONAL_CLUSTER_MAX_OPEN_LOSS_PCT: float = Field(
        default=0.12, gt=0.0, le=0.12
    )

    # ── Schedule, paths & logging (owned by scheduler_deploy / security_config) ────
    WEEKLY_ANALYSIS_DAY: int = Field(default=6, ge=0, le=6)
    MIDWEEK_ANALYSIS_DAY: int = Field(default=2, ge=0, le=6)
    SCAN_INTERVAL_MINUTES: int = Field(default=30, ge=1)
    EARNINGS_CHECK_ENABLED: bool = True
    EARNINGS_LOOKBACK_DAYS: int = Field(default=2, ge=1)
    DATA_DIR: Path = Field(default_factory=_default_data_dir)
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    @field_validator("MODE", "IBKR_OPTIONS_RISK_PROFILE", mode="before")
    @classmethod
    def _normalize_mode(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("ALPACA_BASE_URL", "ALPACA_DATA_URL", mode="before")
    @classmethod
    def _normalize_url(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().rstrip("/")
        return value

    @field_validator(
        "BROKER",
        "IBKR_EXPECTED_REGIME",
        "IBKR_MARKET_DATA_TYPE",
        "OPTIONS_MODE",
        "OPTIONS_RISK_PROFILE",
        mode="before",
    )
    @classmethod
    def _normalize_lower_enum(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("IBKR_HOST", "IBKR_ACCOUNT", "IBKR_GATEWAY_MODE_FILE", mode="before")
    @classmethod
    def _strip_ibkr_strings(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("IBKR_OPTIONS_LEVEL", mode="before")
    @classmethod
    def _validate_ibkr_options_level(cls, value: Any) -> IbkrAttestedOptionsLevel:
        return _parse_ibkr_options_level(value)

    @field_validator("IBKR_OPTIONS_LEVEL_ACCOUNT_FP", mode="before")
    @classmethod
    def _validate_ibkr_options_level_account_fp(cls, value: Any) -> str:
        cleaned = "" if value is None else str(value).strip().lower()
        if cleaned and not _IBKR_ACCOUNT_FP_RE.fullmatch(cleaned):
            raise ValueError(
                "IBKR_OPTIONS_LEVEL_ACCOUNT_FP must be a 12-character lowercase hex SHA-256 "
                "account fingerprint (never a raw account id)"
            )
        return cleaned

    @field_validator("IBKR_OPTIONS_LEVEL_EPOCH_ID", mode="before")
    @classmethod
    def _validate_ibkr_options_level_epoch_id(cls, value: Any) -> str:
        cleaned = "" if value is None else str(value).strip()
        if cleaned and not _IBKR_EPOCH_ID_RE.fullmatch(cleaned):
            raise ValueError("IBKR_OPTIONS_LEVEL_EPOCH_ID must match 'ep-<hex>'")
        return cleaned

    @field_validator("LOG_LEVEL", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("OPTIONS_FAMILIES", mode="before")
    @classmethod
    def _parse_options_families(cls, value: Any) -> tuple[str, ...]:
        if isinstance(value, str):
            raw_items = [part.strip() for part in value.split(",") if part.strip()]
        elif isinstance(value, (list, tuple, set, frozenset)):
            raw_items = [str(part).strip() for part in value if str(part).strip()]
        else:
            raise ValueError("OPTIONS_FAMILIES must be a comma-separated string or sequence of family names")

        parsed: list[str] = []
        for raw_item in raw_items:
            canonical = normalize_option_family(raw_item)
            if canonical in NON_WAVE1_FAMILIES:
                raise ValueError(
                    f"Family {canonical!r} is disabled for Wave 1 opening and cannot be added to OPTIONS_FAMILIES"
                )
            if canonical not in parsed:
                parsed.append(canonical)
        return tuple(parsed)

    @field_validator("OPTIONS_FAMILY_STAGE_OVERRIDES", mode="before")
    @classmethod
    def _parse_family_stage_overrides(cls, value: Any) -> dict[str, str]:
        return _parse_stage_overrides_spec(value)

    @field_validator("PRIORITY_SYMBOLS", mode="before")
    @classmethod
    def _parse_priority_symbols(cls, value: Any) -> list[str]:
        if isinstance(value, str):
            items = [part.strip().upper() for part in value.split(",") if part.strip()]
            return items or list(_DEFAULT_PRIORITY_SYMBOLS)
        if isinstance(value, (list, tuple)):
            return [str(part).strip().upper() for part in value if str(part).strip()]
        raise ValueError("PRIORITY_SYMBOLS must be a comma-separated string or list of symbols")

    @field_validator("RESEARCH_PROVIDER_ORDER", mode="before")
    @classmethod
    def _parse_provider_order(cls, value: Any) -> tuple[str, ...]:
        if isinstance(value, str):
            items = tuple(part.strip().lower() for part in value.split(",") if part.strip())
        elif isinstance(value, (list, tuple)):
            items = tuple(str(part).strip().lower() for part in value if str(part).strip())
        else:
            raise ValueError("RESEARCH_PROVIDER_ORDER must be comma-separated provider names")
        if not items:
            raise ValueError("RESEARCH_PROVIDER_ORDER must name at least one provider")
        unknown = [item for item in items if item not in _VALID_RESEARCH_PROVIDERS]
        if unknown:
            raise ValueError(
                f"Unknown provider(s) in RESEARCH_PROVIDER_ORDER: {', '.join(unknown)}"
            )
        return items

    @field_validator("DATA_DIR", mode="before")
    @classmethod
    def _parse_data_dir(cls, value: Any) -> Path:
        if value is None or value == "":
            return _default_data_dir()
        path = Path(value)
        return path if path.name else _default_data_dir()

    @field_validator("SYMBOL_CLUSTERS")
    @classmethod
    def _retain_required_semiconductor_members(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        # Typed overrides may add custom clusters but must not separate the ETF
        # exposure from NVDA/AMD and thereby sidestep the concentration cap.
        members = value.get("Semiconductors", _DEFAULT_SYMBOL_CLUSTERS["Semiconductors"])
        return {**value, "Semiconductors": list(dict.fromkeys((*members, *_REQUIRED_SEMICONDUCTOR_CLUSTER_MEMBERS)))}

    @field_validator(
        "DRAWDOWN_ROLLING_SESSIONS",
        "DRAWDOWN_PAUSE_MAX_SESSIONS",
        "DRAWDOWN_RECOVERY_SESSIONS",
        "TIPRANKS_MIN_SMART_SCORE",
        "TIPRANKS_UNIVERSE_LIMIT",
        "TIPRANKS_UNIVERSE_SLICE",
        "RISK_OPTION_MAX_STRUCTURES",
        "OPTIONS_DESK_MAX_STRUCTURES",
        "OPTIONS_DESK_SESSION_MAX_NEW_STRUCTURES",
        "OPTIONS_DESK_SESSION_PROBATION_MAX_NEW_STRUCTURES",
        "OPTIONS_DESK_ROLLING20_PAUSE_SESSIONS",
        "IBKR_PORT",
        "IBKR_CLIENT_ID",
        "IBKR_OPTIONS_SMALL_MAX_SLOTS",
        "IBKR_OPTIONS_SMALL_MAX_OPENS_PER_SESSION",
        "IBKR_OPTIONS_MID_MAX_SLOTS",
        "IBKR_OPTIONS_MID_MAX_OPENS_PER_SESSION",
        "IBKR_OPTIONS_XSP_MAX_STRUCTURES",
        "IBKR_OPTIONS_XSP_MAX_SAME_BIAS",
        mode="before",
    )
    @classmethod
    def _parse_strict_session_count(cls, value: Any) -> int:
        if isinstance(value, bool):
            raise ValueError("must be a whole integer, not a boolean")
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            cleaned = value.strip()
            if cleaned and (
                cleaned.isdigit()
                or (cleaned[0] in "+-" and len(cleaned) > 1 and cleaned[1:].isdigit())
            ):
                return int(cleaned)
        raise ValueError("must be a whole integer")

    @model_validator(mode="after")
    def _validate_consistency(self) -> Settings:
        if self.IBKR_HOST not in _IBKR_LOCALHOSTS:
            raise ValueError(
                f"IBKR_HOST must be localhost (127.0.0.1, ::1, or localhost); got {self.IBKR_HOST!r}."
            )
        if self.IBKR_CLIENT_ID == 0:
            raise ValueError("IBKR_CLIENT_ID=0 is reserved for TWS GUI master id and is not allowed.")
        if self.IBKR_CLIENT_ID == _IBKR_HEALTH_CLIENT_ID:
            raise ValueError(
                f"IBKR_CLIENT_ID={_IBKR_HEALTH_CLIENT_ID} is reserved for ibkr-gateway-health."
            )
        if not self.IBKR_GATEWAY_MODE_FILE:
            raise ValueError("IBKR_GATEWAY_MODE_FILE must be a non-empty path.")
        if self.IBKR_OPTIONS_LEVEL != "unknown" and (
            not self.IBKR_OPTIONS_LEVEL_ACCOUNT_FP or not self.IBKR_OPTIONS_LEVEL_EPOCH_ID
        ):
            raise ValueError(
                f"IBKR_OPTIONS_LEVEL={self.IBKR_OPTIONS_LEVEL} requires both "
                "IBKR_OPTIONS_LEVEL_ACCOUNT_FP and IBKR_OPTIONS_LEVEL_EPOCH_ID."
            )

        if self.BROKER == "alpaca":
            if self.MODE == "PAPER":
                if self.ALPACA_BASE_URL != PAPER_ALPACA_BASE_URL:
                    raise ValueError(
                        "STOCK_AGENT_MODE is PAPER, so ALPACA_BASE_URL must be "
                        f"{PAPER_ALPACA_BASE_URL} (got {self.ALPACA_BASE_URL!r})."
                    )
                if self.STOCK_AGENT_LIVE_CONFIRMED:
                    raise ValueError(
                        "STOCK_AGENT_LIVE_CONFIRMED=true cannot be set while STOCK_AGENT_MODE is PAPER."
                    )
            elif self.MODE == "LIVE":
                if self.ALPACA_BASE_URL != LIVE_ALPACA_BASE_URL:
                    raise ValueError(
                        "STOCK_AGENT_MODE is LIVE, so ALPACA_BASE_URL must be explicitly set to "
                        f"{LIVE_ALPACA_BASE_URL} (got {self.ALPACA_BASE_URL!r})."
                    )
                if not self.STOCK_AGENT_LIVE_CONFIRMED:
                    raise ValueError(
                        "STOCK_AGENT_MODE is LIVE, which requires explicit second confirmation "
                        "STOCK_AGENT_LIVE_CONFIRMED=true."
                    )
                if self.STOCK_AGENT_CREDENTIAL_PROXY:
                    raise ValueError(
                        "STOCK_AGENT_CREDENTIAL_PROXY cannot be enabled when STOCK_AGENT_MODE is LIVE."
                    )
        else:
            if (self.MODE == "LIVE" or self.IBKR_ALLOW_LIVE) and self.STOCK_AGENT_CREDENTIAL_PROXY:
                raise ValueError(
                    "STOCK_AGENT_CREDENTIAL_PROXY cannot be enabled when IBKR live mode is active."
                )
            if (
                self.MODE == "LIVE"
                and self.IBKR_GATEWAY_MODE_FILE != DEFAULT_IBKR_GATEWAY_MODE_FILE
            ):
                raise ValueError(
                    "IBKR_GATEWAY_MODE_FILE cannot be overridden in production/live deployment; "
                    f"must remain {DEFAULT_IBKR_GATEWAY_MODE_FILE!r}."
                )

        # I30 IBKR options coherence invariants across SMALL, MID, and shared caps.
        for tier_name, xsp_t, other_t, new_r, tot_r, slots, opens, latch, prob, pause in (
            (
                "SMALL",
                self.IBKR_OPTIONS_SMALL_MAX_XSP_LOSS_PCT,
                self.IBKR_OPTIONS_SMALL_MAX_OTHER_LOSS_PCT,
                self.IBKR_OPTIONS_SMALL_MAX_NEW_SESSION_LOSS_PCT,
                self.IBKR_OPTIONS_SMALL_MAX_OPEN_LOSS_PCT,
                self.IBKR_OPTIONS_SMALL_MAX_SLOTS,
                self.IBKR_OPTIONS_SMALL_MAX_OPENS_PER_SESSION,
                self.IBKR_OPTIONS_SMALL_SESSION_LOSS_LATCH_PCT,
                self.IBKR_OPTIONS_SMALL_ROLLING_PROBATION_PCT,
                self.IBKR_OPTIONS_SMALL_ROLLING_PAUSE_PCT,
            ),
            (
                "MID",
                self.IBKR_OPTIONS_MID_MAX_XSP_LOSS_PCT,
                self.IBKR_OPTIONS_MID_MAX_OTHER_LOSS_PCT,
                self.IBKR_OPTIONS_MID_MAX_NEW_SESSION_LOSS_PCT,
                self.IBKR_OPTIONS_MID_MAX_OPEN_LOSS_PCT,
                self.IBKR_OPTIONS_MID_MAX_SLOTS,
                self.IBKR_OPTIONS_MID_MAX_OPENS_PER_SESSION,
                self.IBKR_OPTIONS_MID_SESSION_LOSS_LATCH_PCT,
                self.IBKR_OPTIONS_MID_ROLLING_PROBATION_PCT,
                self.IBKR_OPTIONS_MID_ROLLING_PAUSE_PCT,
            ),
        ):
            if not (max(xsp_t, other_t) <= new_r <= tot_r):
                raise ValueError(
                    f"IBKR_OPTIONS_{tier_name}_* must satisfy "
                    "max(MAX_XSP_LOSS_PCT, MAX_OTHER_LOSS_PCT) <= MAX_NEW_SESSION_LOSS_PCT <= MAX_OPEN_LOSS_PCT."
                )
            if not (latch < prob < pause):
                raise ValueError(
                    f"IBKR_OPTIONS_{tier_name}_* brakes must satisfy "
                    "SESSION_LOSS_LATCH_PCT < ROLLING_PROBATION_PCT < ROLLING_PAUSE_PCT."
                )
            if opens > slots:
                raise ValueError(
                    f"IBKR_OPTIONS_{tier_name}_MAX_OPENS_PER_SESSION must not exceed MAX_SLOTS."
                )
        if self.IBKR_OPTIONS_XSP_MAX_SAME_BIAS > self.IBKR_OPTIONS_XSP_MAX_STRUCTURES:
            raise ValueError(
                "IBKR_OPTIONS_XSP_MAX_SAME_BIAS must not exceed IBKR_OPTIONS_XSP_MAX_STRUCTURES."
            )

        if "OPTIONS_ENABLED" in self.model_fields_set and "OPTIONS_MODE" not in self.model_fields_set:
            object.__setattr__(
                self,
                "OPTIONS_MODE",
                "defined_risk" if self.OPTIONS_ENABLED else "off",
            )
        else:
            object.__setattr__(self, "OPTIONS_ENABLED", self.OPTIONS_MODE != "off")

        # Lead ruling 29 Dec 2026 (Risk rule 1, Security item 1): the margin_no_borrow pin is a
        # live-only, no-borrow, stock-only pin. Any other combination refuses to load. Checked
        # after OPTIONS_ENABLED / OPTIONS_MODE are reconciled above.
        if self.IBKR_EXPECTED_REGIME == "margin_no_borrow" and not (
            self.MODE == "LIVE"
            and self.IBKR_ALLOW_LIVE is True
            and self.MARGIN_ENABLED is False
            and self.OPTIONS_ENABLED is False
            and self.OPTIONS_DESK_ENABLED is False
            and self.OPTIONS_MODE == "off"
        ):
            raise ValueError(
                "IBKR_EXPECTED_REGIME=margin_no_borrow needs STOCK_AGENT_MODE LIVE, IBKR_ALLOW_LIVE true, "
                "MARGIN_ENABLED false, OPTIONS_ENABLED false, OPTIONS_DESK_ENABLED false and OPTIONS_MODE off."
            )

        if not (self.STOP_LOSS_PCT_MIN <= self.STOP_LOSS_PCT <= self.STOP_LOSS_PCT_MAX):
            raise ValueError(
                "STOP_LOSS_PCT_MIN, STOP_LOSS_PCT, and STOP_LOSS_PCT_MAX must satisfy "
                "STOP_LOSS_PCT_MIN <= STOP_LOSS_PCT <= STOP_LOSS_PCT_MAX."
            )
        if not (self.DRAWDOWN_ALERT_PCT < self.DRAWDOWN_THROTTLE_PCT < self.DRAWDOWN_PAUSE_PCT):
            raise ValueError(
                "Drawdown thresholds must satisfy "
                "DRAWDOWN_ALERT_PCT < DRAWDOWN_THROTTLE_PCT < DRAWDOWN_PAUSE_PCT."
            )
        if self.CONVICTION_SIZE_MAP and max(self.CONVICTION_SIZE_MAP.values()) > self.MAX_POSITION_PCT:
            raise ValueError(
                "CONVICTION_SIZE_MAP tiers must not exceed MAX_POSITION_PCT."
            )
        missing = [g for g in range(self.MIN_CONVICTION, 11) if g not in self.CONVICTION_SIZE_MAP]
        if missing:
            raise ValueError(
                f"CONVICTION_SIZE_MAP has no size for conviction {missing} at or above MIN_CONVICTION."
            )
        if self.MIN_CONVICTION > self.CONVICTION_FULL_SIZE_MIN:
            raise ValueError("MIN_CONVICTION must not exceed CONVICTION_FULL_SIZE_MIN.")
        if self.MARGIN_TRIM_EXCESS_PCT >= self.MARGIN_MIN_EXCESS_PCT:
            raise ValueError("MARGIN_TRIM_EXCESS_PCT must be less than MARGIN_MIN_EXCESS_PCT.")

        # R3 tightening-only check: explicitly set OPTIONS_DESK_* values may only tighten active profile.
        use_small = self.OPTIONS_RISK_PROFILE == "small"
        for _, field_name, std_default, small_default in _OPTIONS_DESK_RISK_SPECS:
            if field_name not in self.model_fields_set:
                if use_small:
                    object.__setattr__(self, field_name, small_default)
                continue
            profile_default = small_default if use_small else std_default
            actual = getattr(self, field_name)
            if field_name == "OPTIONS_DESK_ROLLING20_PAUSE_SESSIONS":
                if actual < profile_default:
                    raise ValueError(
                        f"{field_name} may only tighten (>={profile_default} sessions; got {actual})."
                    )
            elif actual > profile_default:
                raise ValueError(
                    f"{field_name} may only tighten active {self.OPTIONS_RISK_PROFILE} profile "
                    f"default (<={profile_default}; got {actual})."
                )
        if self.OPTIONS_DESK_ROLLING20_PROBATION_LOSS_PCT > self.OPTIONS_DESK_ROLLING20_PAUSE_LOSS_PCT:
            raise ValueError(
                "OPTIONS_DESK_ROLLING20_PROBATION_LOSS_PCT must not exceed "
                "OPTIONS_DESK_ROLLING20_PAUSE_LOSS_PCT."
            )
        return self

    @property
    def effective_max_gross_exposure_pct(self) -> float:
        return self.MAX_GROSS_EXPOSURE_PCT if self.MARGIN_ENABLED else 1.0

    @property
    def trading_base_url(self) -> str:
        """Single validated broker trading URL for both equities and options."""
        return self.ALPACA_BASE_URL

    @property
    def market_data_url(self) -> str:
        """Single validated broker market-data URL."""
        return self.ALPACA_DATA_URL

    @property
    def LIVE_TRADING_CONFIRMED(self) -> bool:
        return self.STOCK_AGENT_LIVE_CONFIRMED

    @property
    def ibkr_host(self) -> str:
        return self.IBKR_HOST

    @property
    def ibkr_port(self) -> int:
        return self.IBKR_PORT

    @property
    def ibkr_client_id(self) -> int:
        return self.IBKR_CLIENT_ID

    @property
    def ibkr_account(self) -> str:
        return self.IBKR_ACCOUNT

    @property
    def ibkr_allow_live(self) -> bool:
        return self.IBKR_ALLOW_LIVE

    @property
    def ibkr_read_only(self) -> bool:
        return self.IBKR_READ_ONLY

    @property
    def ibkr_market_data_type(self) -> str:
        return self.IBKR_MARKET_DATA_TYPE

    @property
    def ibkr_gateway_mode_file(self) -> str:
        return self.IBKR_GATEWAY_MODE_FILE

    @property
    def ibkr_options_level(self) -> IbkrAttestedOptionsLevel:
        return self.IBKR_OPTIONS_LEVEL

    @property
    def ibkr_options_level_account_fp(self) -> str:
        return self.IBKR_OPTIONS_LEVEL_ACCOUNT_FP

    @property
    def ibkr_options_level_epoch_id(self) -> str:
        return self.IBKR_OPTIONS_LEVEL_EPOCH_ID

    @property
    def ibkr_account_fingerprint(self) -> str:
        return ibkr_account_fingerprint(self.IBKR_ACCOUNT)

    def resolve_ibkr_options_level(
        self,
        *,
        store: Any = None,
        epoch_id: str | None = None,
        pinned_account_fp: str | None = None,
        broker_account_fp: str | None = None,
    ) -> IbkrOptionsLevelAttestation:
        return resolve_ibkr_options_level(
            self,
            store=store,
            epoch_id=epoch_id,
            pinned_account_fp=pinned_account_fp,
            broker_account_fp=broker_account_fp,
        )

    def is_trading_paused(self, data_dir: Path | None = None) -> bool:
        """True when new entries are paused by env switch or local PAUSED file."""
        if self.STOCK_TRADING_PAUSED or self.RISK_PAUSE_NEW_BUYS:
            return True
        return _pause_file_exists(data_dir if data_dir is not None else self.DATA_DIR)

    def options_pause_reasons(self, data_dir: Path | None = None) -> tuple[str, ...]:
        """Bounded reasons pausing new option openings (exits/repairs/equity stops unaffected)."""
        reasons: list[str] = []
        if self.OPTIONS_MODE != "defined_risk":
            reasons.append(f"options_mode:{self.OPTIONS_MODE}")
        if self.OPTIONS_PAUSED:
            reasons.append("env:OPTIONS_PAUSED")
        if self.STOCK_TRADING_PAUSED:
            reasons.append("env:STOCK_TRADING_PAUSED")
        if self.RISK_PAUSE_NEW_BUYS:
            reasons.append("env:RISK_PAUSE_NEW_BUYS")
        target_dir = data_dir if data_dir is not None else self.DATA_DIR
        reasons.extend(_options_pause_file_reasons(Path(target_dir)))
        return tuple(reasons)

    def is_options_paused(self, data_dir: Path | None = None) -> bool:
        """True when new option openings are paused by mode, env flag, or local pause file."""
        return bool(self.options_pause_reasons(data_dir=data_dir))

    def options_desk_risk_overrides(self) -> dict[str, float | int]:
        """Return only explicitly configured R3 desk overrides for ``RiskProfile.tightened``."""
        overrides: dict[str, float | int] = {}
        for profile_key, field_name, _, _ in _OPTIONS_DESK_RISK_SPECS:
            if field_name in self.model_fields_set:
                overrides[profile_key] = getattr(self, field_name)
        return overrides

    def resolve_open_families(self) -> tuple[str, ...]:
        """Return Wave-1 families permitted to open after mode, pause, and stage overrides."""
        if self.is_options_paused():
            return ()
        allowed: list[str] = []
        for fam in self.OPTIONS_FAMILIES:
            if fam not in WAVE1_OPEN_FAMILIES:
                continue
            override = self.OPTIONS_FAMILY_STAGE_OVERRIDES.get(fam)
            if override in {"paused", "killed"}:
                continue
            allowed.append(fam)
        return tuple(allowed)

    def resolve_family_stage_override(
        self,
        family: str,
        ledger_stage: str | None = None,
    ) -> str | None:
        """Apply R6 tightening-only ``OPTIONS_FAMILY_STAGE_<FAMILY>`` override."""
        return resolve_family_stage_override(family, ledger_stage, config=self)

    def secret_values(self) -> tuple[str, ...]:
        """Non-empty configured secret values for log redaction (never print)."""
        values: list[str] = []
        for name in type(self).model_fields:
            if _is_secret_field(name):
                val = getattr(self, name, "")
                if isinstance(val, str) and val:
                    values.append(val)
        return tuple(values)

    def redacted_summary(self) -> dict[str, Any]:
        """Safe startup summary with zero secret values."""
        return {
            "broker": self.BROKER,
            "mode": self.MODE,
            "trading_base_url": self.trading_base_url,
            "market_data_url": self.market_data_url,
            "live_confirmed": self.STOCK_AGENT_LIVE_CONFIRMED,
            "options_mode": self.OPTIONS_MODE,
            "options_engine_v2": self.OPTIONS_ENGINE_V2,
            "options_desk_enabled": self.OPTIONS_DESK_ENABLED,
            "options_paused": self.is_options_paused(),
            "trading_paused": self.is_trading_paused(),
            "log_level": self.LOG_LEVEL,
            "data_dir": str(self.DATA_DIR),
            "ibkr": {
                "host": self.IBKR_HOST,
                "port": self.IBKR_PORT,
                "client_id": self.IBKR_CLIENT_ID,
                "account_pinned": bool(self.IBKR_ACCOUNT),
                "account_fingerprint": self.ibkr_account_fingerprint,
                "allow_live": self.IBKR_ALLOW_LIVE,
                "read_only": self.IBKR_READ_ONLY,
                "market_data_type": self.IBKR_MARKET_DATA_TYPE,
                "gateway_mode_file": self.IBKR_GATEWAY_MODE_FILE,
                "options_risk_profile": self.IBKR_OPTIONS_RISK_PROFILE,
                "options_level": self.IBKR_OPTIONS_LEVEL,
                "options_level_account_fp": self.IBKR_OPTIONS_LEVEL_ACCOUNT_FP,
                "options_level_epoch_id": self.IBKR_OPTIONS_LEVEL_EPOCH_ID,
                "options_level_pinned_account_matches": bool(
                    self.IBKR_OPTIONS_LEVEL != "unknown"
                    and self.ibkr_account_fingerprint
                    and self.ibkr_account_fingerprint == self.IBKR_OPTIONS_LEVEL_ACCOUNT_FP
                ),
            },
            "providers_configured": {
                "alpaca": bool(self.ALPACA_API_KEY and self.ALPACA_SECRET_KEY),
                "perplexity": bool(self.PERPLEXITY_API_KEY),
                "openai": bool(self.OPENAI_API_KEY),
                "anthropic": bool(self.ANTHROPIC_API_KEY),
                "fmp": bool(self.FMP_API_KEY),
                "finnhub": bool(self.FINNHUB_API_KEY),
                "orats": bool(self.ORATS_API_TOKEN),
                "unusual_whales": bool(self.UNUSUAL_WHALES_API_KEY),
                "tipranks": bool(self.TIPRANKS_ENABLED),
                "discord": bool(self.DISCORD_BOT_TOKEN),
                "telegram": bool(self.TELEGRAM_BOT_TOKEN and self.TELEGRAM_CHAT_ID),
                "heartbeat": bool(self.HEARTBEAT_PING_URL or self.HEARTBEAT_URL),
            },
            "limits": {
                "max_position_pct": self.MAX_POSITION_PCT,
                "max_sector_pct": self.MAX_SECTOR_PCT,
                "max_cluster_pct": self.MAX_CLUSTER_PCT,
                "margin_enabled": self.MARGIN_ENABLED,
                "max_gross_exposure_pct": self.effective_max_gross_exposure_pct,
                "margin_min_excess_pct": self.MARGIN_MIN_EXCESS_PCT,
                "margin_trim_excess_pct": self.MARGIN_TRIM_EXCESS_PCT,
                "margin_interest_rate_pct": self.MARGIN_INTEREST_RATE_PCT,
                "drawdown_alert_pct": self.DRAWDOWN_ALERT_PCT,
                "drawdown_throttle_pct": self.DRAWDOWN_THROTTLE_PCT,
                "drawdown_pause_pct": self.DRAWDOWN_PAUSE_PCT,
                "drawdown_recovery_sessions": self.DRAWDOWN_RECOVERY_SESSIONS,
                "drawdown_rolling_sessions": self.DRAWDOWN_ROLLING_SESSIONS,
                "drawdown_pause_max_sessions": self.DRAWDOWN_PAUSE_MAX_SESSIONS,
                "max_positions": self.MAX_POSITIONS,
                "max_new_stock_positions_per_session": self.MAX_NEW_STOCK_POSITIONS_PER_SESSION,
                "min_conviction": self.MIN_CONVICTION,
                "conviction_full_size_min": self.CONVICTION_FULL_SIZE_MIN,
                "starter_max_per_session": self.STARTER_MAX_PER_SESSION,
                "starter_max_exposure_pct": self.STARTER_MAX_EXPOSURE_PCT,
                "options_min_effective_conviction": self.OPTIONS_MIN_EFFECTIVE_CONVICTION,
                "research_weekly_budget_usd": self.RESEARCH_WEEKLY_BUDGET_USD,
                "options_risk_profile": self.OPTIONS_RISK_PROFILE,
            },
        }

    def __repr__(self) -> str:
        parts: list[str] = []
        for name in type(self).model_fields:
            val = getattr(self, name)
            if _is_secret_field(name):
                shown = "'<REDACTED>'" if val else "''"
            else:
                shown = repr(val)
            parts.append(f"{name}={shown}")
        return f"Settings({', '.join(parts)})"

    __str__ = __repr__


def _format_validation_error(err: ValidationError) -> str:
    messages: list[str] = []
    for item in err.errors():
        loc = ".".join(str(part) for part in item.get("loc", ()))
        env_name = _ENV_ALIASES.get(loc, loc) if loc else "configuration"
        msg = item.get("msg", "invalid value")
        if msg.startswith("Value error, "):
            msg = msg.removeprefix("Value error, ")
        if env_name and env_name not in msg:
            messages.append(f"{env_name}: {msg}")
        else:
            messages.append(msg)
    return "Invalid configuration: " + "; ".join(messages)


def load_settings(
    environ: Mapping[str, str] | None = None,
    *,
    env_file: Path | None = None,
    load_dotenv_file: bool = False,
    require_runtime_secrets: bool = False,
    warn_retired: bool = False,
) -> Settings:
    """Load and validate ``Settings`` from ``environ`` (and optional ``.env`` file).

    Unknown extra environment variables (including legacy variables on the server)
    are ignored so start-up succeeds with today's ``.env`` unchanged.
    """
    merged: dict[str, str] = {}
    dotenv_path = env_file if env_file is not None else (_REPO_ROOT / ".env" if load_dotenv_file else None)
    if dotenv_path is not None and dotenv_path.is_file():
        for k, v in dotenv_values(dotenv_path).items():
            if k and v is not None:
                merged[k] = v

    raw_env = os.environ if environ is None else environ
    merged.update({str(k): str(v) for k, v in raw_env.items()})

    forbidden_present = [
        name for name in FORBIDDEN_IBKR_ENV_CREDENTIALS if str(merged.get(name, "")).strip()
    ]
    if forbidden_present:
        raise SettingsError(
            f"Forbidden IBKR login credential(s) found in environment or .env ({', '.join(forbidden_present)}). "
            "IBKR credentials must live exclusively in /etc/ibkr-gateway/config.ini on the server, never in .env."
        )

    # Support shorthand alias if IBKR_OPTIONS_CORRELATED_DIRECTIONAL_CLUSTER_MAX_OPEN_LOSS_PCT is unset.
    if (
        "IBKR_OPTIONS_CORRELATED_DIRECTIONAL_CLUSTER_MAX_OPEN_LOSS_PCT" not in merged
        and merged.get("IBKR_OPTIONS_CORRELATED_DIRECTIONAL_MAX_OPEN_LOSS_PCT", "").strip()
    ):
        merged["IBKR_OPTIONS_CORRELATED_DIRECTIONAL_CLUSTER_MAX_OPEN_LOSS_PCT"] = merged[
            "IBKR_OPTIONS_CORRELATED_DIRECTIONAL_MAX_OPEN_LOSS_PCT"
        ]

    # Support compact IBKR_OPTIONS_LEVEL_ATTESTATION="<level>:<12hex_fp>:<epoch_id>".
    raw_attestation = merged.get("IBKR_OPTIONS_LEVEL_ATTESTATION", "").strip()
    if raw_attestation:
        try:
            att_lvl, att_fp, att_ep = _parse_ibkr_options_attestation_spec(raw_attestation)
        except ValueError as exc:
            raise SettingsError(f"Invalid configuration: IBKR_OPTIONS_LEVEL_ATTESTATION: {exc}") from exc
        if merged.get("IBKR_OPTIONS_LEVEL", "").strip():
            try:
                explicit_lvl = _parse_ibkr_options_level(merged["IBKR_OPTIONS_LEVEL"])
            except ValueError as exc:
                raise SettingsError(f"Invalid configuration: IBKR_OPTIONS_LEVEL: {exc}") from exc
            if explicit_lvl != att_lvl:
                raise SettingsError(
                    "Invalid configuration: IBKR_OPTIONS_LEVEL disagrees with IBKR_OPTIONS_LEVEL_ATTESTATION."
                )
        if merged.get("IBKR_OPTIONS_LEVEL_ACCOUNT_FP", "").strip():
            if merged["IBKR_OPTIONS_LEVEL_ACCOUNT_FP"].strip().lower() != att_fp:
                raise SettingsError(
                    "Invalid configuration: IBKR_OPTIONS_LEVEL_ACCOUNT_FP disagrees with IBKR_OPTIONS_LEVEL_ATTESTATION."
                )
        if merged.get("IBKR_OPTIONS_LEVEL_EPOCH_ID", "").strip():
            if merged["IBKR_OPTIONS_LEVEL_EPOCH_ID"].strip() != att_ep:
                raise SettingsError(
                    "Invalid configuration: IBKR_OPTIONS_LEVEL_EPOCH_ID disagrees with IBKR_OPTIONS_LEVEL_ATTESTATION."
                )
        merged["IBKR_OPTIONS_LEVEL"] = str(att_lvl)
        merged["IBKR_OPTIONS_LEVEL_ACCOUNT_FP"] = att_fp
        merged["IBKR_OPTIONS_LEVEL_EPOCH_ID"] = att_ep

    raw_values: dict[str, Any] = {}

    channels: dict[str, str] = {}
    any_channel_override = False
    for key, env_var, default_id in _DEFAULT_DISCORD_CHANNEL_ENV:
        val = merged.get(env_var, "").strip()
        if val:
            channels[key] = val
            any_channel_override = True
        else:
            channels[key] = default_id
    if any_channel_override:
        raw_values["DISCORD_CHANNELS"] = channels

    # OPTIONS_MODE takes precedence; legacy OPTIONS_ENABLED=false maps to "off".
    raw_opt_mode = merged.get("OPTIONS_MODE", "").strip()
    raw_opt_enabled = merged.get("OPTIONS_ENABLED", "").strip()
    if raw_opt_mode:
        raw_values["OPTIONS_MODE"] = raw_opt_mode
    elif raw_opt_enabled:
        enabled = _parse_strict_bool(raw_opt_enabled, "OPTIONS_ENABLED")
        raw_values["OPTIONS_MODE"] = "defined_risk" if enabled else "off"

    # Per-family stage tightening overrides:
    # OPTIONS_STAGE_OVERRIDES / OPTIONS_FAMILY_STAGES ("fam:stage,...") and
    # OPTIONS_FAMILY_STAGE_<FAMILY>=probation|active|demoted|paused|killed
    stage_overrides: dict[str, str] = {}
    for aggregate_key in ("OPTIONS_FAMILY_STAGES", "OPTIONS_STAGE_OVERRIDES"):
        raw_spec = merged.get(aggregate_key, "").strip()
        if raw_spec:
            try:
                _merge_stage_overrides(stage_overrides, _parse_stage_overrides_spec(raw_spec))
            except ValueError as exc:
                raise SettingsError(f"Invalid configuration: {aggregate_key}: {exc}") from exc
    for env_key, env_val in merged.items():
        if env_key.startswith(_FAMILY_STAGE_PREFIX) and env_val.strip():
            raw_family = env_key.removeprefix(_FAMILY_STAGE_PREFIX)
            try:
                fam = normalize_option_family(raw_family)
                _merge_stage_overrides(
                    stage_overrides, _validate_family_stage_overrides({fam: env_val})
                )
            except ValueError as exc:
                raise SettingsError(f"Invalid configuration: {env_key}: {exc}") from exc
    if stage_overrides:
        raw_values["OPTIONS_FAMILY_STAGE_OVERRIDES"] = stage_overrides

    for field_name, field_info in Settings.model_fields.items():
        if field_name in {
            "DISCORD_CHANNELS",
            "OPTIONS_MODE",
            "OPTIONS_ENABLED",
            "OPTIONS_FAMILY_STAGE_OVERRIDES",
        }:
            continue
        env_name = _ENV_ALIASES.get(field_name, field_name)
        if env_name not in merged:
            if field_name == "HEARTBEAT_URL" and "HEARTBEAT_URL" in merged:
                env_name = "HEARTBEAT_URL"
            else:
                continue

        raw_str = merged[env_name]
        if _is_secret_field(field_name) or field_info.annotation is str:
            if raw_str != "" or _is_secret_field(field_name) or field_name == "TELEGRAM_CHAT_ID":
                raw_values[field_name] = raw_str.strip() if not _is_secret_field(field_name) else raw_str
            continue

        if raw_str.strip() == "":
            continue

        if field_name in Settings._BOOL_FIELDS:
            raw_values[field_name] = _parse_strict_bool(raw_str, env_name)
        else:
            raw_values[field_name] = raw_str

    try:
        settings = Settings(**raw_values)
    except ValidationError as exc:
        raise SettingsError(_format_validation_error(exc)) from exc

    if require_runtime_secrets:
        if settings.BROKER == "alpaca":
            missing: list[str] = []
            if not settings.ALPACA_API_KEY.strip():
                missing.append("ALPACA_API_KEY")
            if not settings.ALPACA_SECRET_KEY.strip():
                missing.append("ALPACA_SECRET_KEY")
            if missing:
                raise SettingsError(
                    f"Missing required broker setting(s): {', '.join(missing)}. "
                    "Set them in the environment or .env before starting stock_agent."
                )
        elif settings.IBKR_GATEWAY_MODE_FILE != DEFAULT_IBKR_GATEWAY_MODE_FILE:
            raise SettingsError(
                "IBKR_GATEWAY_MODE_FILE cannot be overridden in production/live deployment; "
                f"must remain {DEFAULT_IBKR_GATEWAY_MODE_FILE!r}."
            )

    if warn_retired:
        log = logging.getLogger(__name__)
        if "MAX_TOTAL_EXPOSURE_PCT" in merged:
            log.warning(
                "MAX_TOTAL_EXPOSURE_PCT is retired and ignored; use MAX_GROSS_EXPOSURE_PCT."
            )
        present_retired_options = [name for name in RETIRED_OPTIONS_V0_NAMES if name in merged]
        if present_retired_options:
            log.warning(
                "Retired v0 options setting(s) ignored (%s); use R3 OPTIONS_DESK_* / RISK_OPTION_* settings.",
                ", ".join(present_retired_options),
            )
    return settings


def _compute_options_desk_overrides(target: Any) -> dict[str, float | int]:
    explicit = set(getattr(target, "_explicit_fields", ()))
    use_small = str(getattr(target, "OPTIONS_RISK_PROFILE", "standard") or "standard").strip().lower() == "small"
    overrides: dict[str, float | int] = {}
    for profile_key, field_name, std_default, small_default in _OPTIONS_DESK_RISK_SPECS:
        profile_default = small_default if use_small else std_default
        val = getattr(target, field_name, profile_default)
        if field_name in explicit or val != profile_default:
            overrides[profile_key] = val
    return overrides


def _compute_options_pause_reasons(target: Any, data_dir: Path | None = None) -> tuple[str, ...]:
    reasons: list[str] = []
    opt_mode = str(getattr(target, "OPTIONS_MODE", "defined_risk") or "defined_risk").strip().lower()
    if opt_mode != "defined_risk":
        reasons.append(f"options_mode:{opt_mode}")
    if bool(getattr(target, "OPTIONS_PAUSED", False)):
        reasons.append("env:OPTIONS_PAUSED")
    if bool(getattr(target, "STOCK_TRADING_PAUSED", False)):
        reasons.append("env:STOCK_TRADING_PAUSED")
    if bool(getattr(target, "RISK_PAUSE_NEW_BUYS", False)):
        reasons.append("env:RISK_PAUSE_NEW_BUYS")
    resolved_dir = data_dir if data_dir is not None else getattr(target, "DATA_DIR", _default_data_dir())
    reasons.extend(_options_pause_file_reasons(Path(resolved_dir)))
    return tuple(reasons)


def is_options_paused(config: Any = None, *, data_dir: Path | None = None) -> bool:
    """Return True when new option openings are paused (exits, repairs & equity untouched)."""
    target = Config if config is None else config
    return bool(_compute_options_pause_reasons(target, data_dir=data_dir))


def resolve_family_stage_override(
    family: str,
    ledger_stage: str | None = None,
    *,
    config: Any = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve R6 per-family stage override; never loosens ``ledger_stage``.

    - If ``ledger_stage`` is ``None``, returns the configured override stage (or ``None``).
    - If ``ledger_stage`` is provided, returns ``max(ledger_stage, override)`` by tightness
      (``active < probation < demoted < paused < killed``), so ``.env`` can only tighten.
    """
    canonical = normalize_option_family(family)
    target = Config if config is None else config
    overrides_map = getattr(target, "OPTIONS_FAMILY_STAGE_OVERRIDES", None)
    override: str | None = None
    if isinstance(overrides_map, Mapping) and canonical in overrides_map:
        override = str(overrides_map[canonical]).strip().lower()

    if environ is not None:
        for aggregate_key in ("OPTIONS_FAMILY_STAGES", "OPTIONS_STAGE_OVERRIDES"):
            raw_spec = environ.get(aggregate_key, "").strip()
            if raw_spec:
                parsed_map = _parse_stage_overrides_spec(raw_spec)
                if canonical in parsed_map:
                    candidate = parsed_map[canonical]
                    if override is None or (
                        _FAMILY_STAGE_TIGHTNESS_RANK[candidate] > _FAMILY_STAGE_TIGHTNESS_RANK[override]
                    ):
                        override = candidate
        env_key = f"{_FAMILY_STAGE_PREFIX}{canonical.upper()}"
        raw_env_val = environ.get(env_key, "").strip().lower()
        if raw_env_val:
            validated = _validate_family_stage_overrides({canonical: raw_env_val})[canonical]
            if override is None or (
                _FAMILY_STAGE_TIGHTNESS_RANK[validated] > _FAMILY_STAGE_TIGHTNESS_RANK[override]
            ):
                override = validated

    if ledger_stage is None:
        return override

    base_stage = str(ledger_stage).strip().lower()
    if base_stage not in _FAMILY_STAGE_TIGHTNESS_RANK:
        raise ValueError(f"Unknown ledger stage {ledger_stage!r}")
    if override is None:
        return base_stage
    return (
        override
        if _FAMILY_STAGE_TIGHTNESS_RANK[override] >= _FAMILY_STAGE_TIGHTNESS_RANK[base_stage]
        else base_stage
    )


_KV_ACKNOWLEDGED_BREACH_IDS = "options.r6.acknowledged_breach_ids"


def acknowledged_loss_bug_breach_ids(ledger: Any) -> frozenset[str]:
    """Return structure IDs whose ``>1.05x`` max-loss breach hold was explicitly lifted by an operator."""
    store = getattr(ledger, "store", None)
    kv_get = getattr(store, "kv_get", None) if store is not None else None
    if not callable(kv_get):
        return frozenset()
    raw = kv_get(_KV_ACKNOWLEDGED_BREACH_IDS, [])
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(str(item).strip() for item in raw if str(item).strip())


def latest_family_stage_record(ledger: Any, family: str) -> dict[str, Any]:
    """Return the latest durable ``opt_family_stage`` record (with parsed evidence) for ``family``."""
    canonical = normalize_option_family(family)
    store = getattr(ledger, "store", None)
    conn = getattr(store, "conn", None) if store is not None else None
    if conn is not None:
        row = conn.execute(
            "SELECT family, decided_at, stage, rule_text, evidence_json, decided_by "
            "FROM opt_family_stage WHERE family = ? ORDER BY decided_at DESC LIMIT 1",
            (canonical,),
        ).fetchone()
        if row is not None:
            raw_ev = row["evidence_json"] if isinstance(row, Mapping) or hasattr(row, "keys") else row[4]
            try:
                parsed_ev = json.loads(raw_ev) if raw_ev else {}
            except (TypeError, ValueError):
                parsed_ev = {}
            if not isinstance(parsed_ev, dict):
                parsed_ev = {}
            if hasattr(row, "keys"):
                return {
                    "family": str(row["family"]),
                    "decided_at": str(row["decided_at"]),
                    "stage": str(row["stage"]).strip().lower(),
                    "rule_text": str(row["rule_text"]),
                    "decided_by": str(row["decided_by"]),
                    "evidence": parsed_ev,
                }
            return {
                "family": str(row[0]),
                "decided_at": str(row[1]),
                "stage": str(row[2]).strip().lower(),
                "rule_text": str(row[3]),
                "decided_by": str(row[5]),
                "evidence": parsed_ev,
            }
    fallback_stage = (
        str(ledger.stage_of(canonical, default="probation")).strip().lower()
        if hasattr(ledger, "stage_of")
        else "probation"
    )
    return {
        "family": canonical,
        "decided_at": "",
        "stage": fallback_stage,
        "rule_text": "DEFAULT_PROBATION",
        "decided_by": "default",
        "evidence": {},
    }


def _record_has_pending_cut(record: Mapping[str, Any]) -> bool:
    stage = str(record.get("stage", "probation")).strip().lower()
    if stage == "demoted":
        return True
    decided_by = str(record.get("decided_by", "")).strip()
    ev = record.get("evidence") if isinstance(record.get("evidence"), Mapping) else {}
    verdict = str(ev.get("verdict", "")).strip().upper()
    underlying = str(ev.get("underlying_verdict", "")).strip().upper()
    if bool(ev.get("pending_cut")) or underlying == "CUT" or isinstance(ev.get("prior_cut"), Mapping):
        return True
    return stage == "probation" and decided_by == "r6_weekly_review" and verdict == "CUT"


def apply_operator_stage_override(
    ledger: Any,
    *,
    family: str,
    action: Literal["promote", "lift_cut", "lift_loss_bug", "pause", "kill", "probation"],
    reason: str,
    approved_by: str,
    approval_ref: str = "",
    config: Any = None,
) -> dict[str, Any]:
    """Record an audited durable R6 operator stage decision in ``opt_family_stage``.

    ``.env`` stage settings remain strictly tighten-only; promotions and lifts of R6
    ``CUT`` or certified max-loss bug holds require explicit owner approval metadata
    and never bypass active kill switches, tighter ``.env`` stage ceilings, or
    Wave 2/3 family blocks.
    """
    from stock_agent.logging_setup import redact_text

    try:
        canonical = normalize_option_family(family)
    except ValueError as exc:
        raise SettingsError(str(exc)) from exc

    act = str(action).strip().lower()
    allowed_actions = {"promote", "lift_cut", "lift_loss_bug", "pause", "kill", "probation"}
    if act not in allowed_actions:
        raise SettingsError(f"Unsupported operator stage action {action!r}")

    if canonical in NON_WAVE1_FAMILIES and act not in {"pause", "kill"}:
        raise SettingsError(
            f"Family {canonical!r} is disabled in Wave 1 and cannot be promoted or set to probation"
        )

    clean_by = redact_text(str(approved_by or "").strip())[:120]
    clean_ref = redact_text(str(approval_ref or "").strip())[:120]
    clean_reason = redact_text(str(reason or "").strip())[:500]
    if not clean_by:
        raise SettingsError("Operator stage override requires non-empty approved_by")
    if len(clean_reason) < 8:
        raise SettingsError("Operator stage override requires a descriptive reason (>= 8 chars)")

    target_cfg = Config if config is None else config
    is_loosening = act in {"promote", "lift_cut", "lift_loss_bug"}
    if is_loosening:
        if is_options_paused(target_cfg):
            raise SettingsError(
                "Cannot promote or lift family stage while options openings are paused or frozen"
            )
        explicit_fields = getattr(target_cfg, "_explicit_fields", None)
        if explicit_fields is None and hasattr(target_cfg, "model_fields_set"):
            explicit_fields = getattr(target_cfg, "model_fields_set", ())
        if explicit_fields and "OPTIONS_FAMILIES" in explicit_fields:
            configured_families = getattr(target_cfg, "OPTIONS_FAMILIES", WAVE1_OPEN_FAMILIES)
            if canonical not in configured_families:
                raise SettingsError(
                    f"Cannot promote or lift {canonical!r} while it is excluded from OPTIONS_FAMILIES"
                )

    store = getattr(ledger, "store", None)
    txn_factory = getattr(store, "transaction", None) if store is not None else None
    txn_cm = txn_factory() if callable(txn_factory) else contextlib.nullcontext()

    with txn_cm:
        latest = latest_family_stage_record(ledger, canonical)
        current_stage = latest["stage"]
        prev_decided_by = latest["decided_by"]
        prev_decided_at = latest["decided_at"]
        prev_ev = latest["evidence"]
        pending_cut = _record_has_pending_cut(latest)

        preserve_pending_cut = False
        verdict = ""
        if act == "promote":
            if current_stage != "probation":
                raise SettingsError(
                    f"Cannot promote {canonical!r} directly from stage {current_stage!r}; stage must be 'probation'"
                )
            if pending_cut:
                raise SettingsError(
                    f"Family {canonical!r} has an unacknowledged R6 CUT hold; run lift_cut before promote"
                )
            target_stage = "active"
            rule_text = "R6_OPERATOR_PROMOTE"
            verdict = "PROMOTED"
        elif act == "lift_cut":
            if current_stage not in {"probation", "demoted"} or not pending_cut:
                raise SettingsError(
                    f"Cannot lift_cut for {canonical!r}: current stage is {current_stage!r} without an active R6 CUT hold"
                )
            target_stage = "probation"
            rule_text = "R6_OPERATOR_LIFT_CUT"
            verdict = "CUT_LIFTED"
        elif act == "lift_loss_bug":
            if current_stage != "paused" or prev_decided_by != "r6_certified_max_loss":
                raise SettingsError(
                    f"Cannot lift_loss_bug for {canonical!r}: latest stage is {current_stage!r} "
                    f"(decided_by={prev_decided_by!r}, expected 'r6_certified_max_loss')"
                )
            target_stage = "probation"
            rule_text = "R6_OPERATOR_LIFT_LOSS_BUG"
            verdict = "LOSS_BUG_LIFTED"
            preserve_pending_cut = bool(
                prev_ev.get("pending_cut")
                or str(prev_ev.get("underlying_verdict", "")).strip().upper() == "CUT"
                or isinstance(prev_ev.get("prior_cut"), Mapping)
            )
        elif act == "probation":
            if _FAMILY_STAGE_TIGHTNESS_RANK["probation"] < _FAMILY_STAGE_TIGHTNESS_RANK[current_stage]:
                raise SettingsError(
                    f"Action 'probation' is tighten-only and cannot loosen {current_stage!r}; "
                    "use lift_cut or lift_loss_bug"
                )
            target_stage = "probation"
            rule_text = "R6_OPERATOR_TIGHTEN"
            verdict = "PROBATION"
            preserve_pending_cut = pending_cut
        elif act == "pause":
            target_stage = "paused"
            rule_text = "R6_OPERATOR_TIGHTEN"
            verdict = "PAUSE"
            preserve_pending_cut = pending_cut
        else:  # kill
            target_stage = "killed"
            rule_text = "R6_OPERATOR_TIGHTEN"
            verdict = "KILLED"
            preserve_pending_cut = pending_cut

        if is_loosening:
            env_override = resolve_family_stage_override(canonical, None, config=target_cfg)
            if (
                env_override is not None
                and _FAMILY_STAGE_TIGHTNESS_RANK[env_override] > _FAMILY_STAGE_TIGHTNESS_RANK[target_stage]
            ):
                raise SettingsError(
                    f"Cannot set {canonical!r} to {target_stage!r}: tighter .env stage override "
                    f"{env_override!r} is active"
                )

        evidence: dict[str, Any] = {
            "action": act,
            "verdict": verdict,
            "previous_stage": current_stage,
            "previous_decided_by": prev_decided_by,
            "target_stage": target_stage,
            "approved_by": clean_by,
            "approval_ref": clean_ref,
            "reason": clean_reason,
            "consumed_decided_at": prev_decided_at,
            "pending_cut": preserve_pending_cut,
        }
        if preserve_pending_cut and isinstance(prev_ev.get("prior_cut"), Mapping):
            evidence["prior_cut"] = dict(prev_ev["prior_cut"])

        if act == "lift_loss_bug":
            ack_ids = set(acknowledged_loss_bug_breach_ids(ledger))
            single_id = str(prev_ev.get("structure_id", "") or "").strip()
            if single_id:
                ack_ids.add(single_id)
            for list_key in ("structure_ids", "breach_ids"):
                raw_ids = prev_ev.get(list_key)
                if isinstance(raw_ids, (list, tuple, set, frozenset)):
                    for item in raw_ids:
                        cleaned_id = str(item).strip()
                        if cleaned_id:
                            ack_ids.add(cleaned_id)
            evidence["acknowledged_breach_ids"] = sorted(ack_ids)
            kv_set = getattr(store, "kv_set", None) if store is not None else None
            if callable(kv_set) and ack_ids:
                kv_set(_KV_ACKNOWLEDGED_BREACH_IDS, sorted(ack_ids))

        ledger.set_family_stage(canonical, target_stage, rule_text, evidence, decided_by="operator")

    return {
        "family": canonical,
        "stage": target_stage,
        "rule_text": rule_text,
        "decided_by": "operator",
        **evidence,
    }


class _ConfigMeta(type):
    """Keeps ``Config.trading_base_url`` and ``Config.market_data_url`` synced with ``Config``."""

    @property
    def trading_base_url(cls) -> str:
        return str(getattr(cls, "ALPACA_BASE_URL", PAPER_ALPACA_BASE_URL)).rstrip("/")

    @property
    def market_data_url(cls) -> str:
        return str(getattr(cls, "ALPACA_DATA_URL", DEFAULT_ALPACA_DATA_URL)).rstrip("/")

    @property
    def LIVE_TRADING_CONFIRMED(cls) -> bool:
        return bool(getattr(cls, "STOCK_AGENT_LIVE_CONFIRMED", False))

    @property
    def effective_max_gross_exposure_pct(cls) -> float:
        return cls.MAX_GROSS_EXPOSURE_PCT if cls.MARGIN_ENABLED else 1.0

    @property
    def ibkr_host(cls) -> str:
        return str(getattr(cls, "IBKR_HOST", "127.0.0.1"))

    @property
    def ibkr_port(cls) -> int:
        return int(getattr(cls, "IBKR_PORT", 4001))

    @property
    def ibkr_client_id(cls) -> int:
        return int(getattr(cls, "IBKR_CLIENT_ID", 17))

    @property
    def ibkr_account(cls) -> str:
        return str(getattr(cls, "IBKR_ACCOUNT", ""))

    @property
    def ibkr_allow_live(cls) -> bool:
        return bool(getattr(cls, "IBKR_ALLOW_LIVE", False))

    @property
    def ibkr_read_only(cls) -> bool:
        return bool(getattr(cls, "IBKR_READ_ONLY", False))

    @property
    def ibkr_market_data_type(cls) -> str:
        return str(getattr(cls, "IBKR_MARKET_DATA_TYPE", "realtime"))

    @property
    def ibkr_gateway_mode_file(cls) -> str:
        return str(getattr(cls, "IBKR_GATEWAY_MODE_FILE", DEFAULT_IBKR_GATEWAY_MODE_FILE))

    @property
    def ibkr_options_level(cls) -> IbkrAttestedOptionsLevel:
        return getattr(cls, "IBKR_OPTIONS_LEVEL", "unknown")

    @property
    def ibkr_options_level_account_fp(cls) -> str:
        return str(getattr(cls, "IBKR_OPTIONS_LEVEL_ACCOUNT_FP", ""))

    @property
    def ibkr_options_level_epoch_id(cls) -> str:
        return str(getattr(cls, "IBKR_OPTIONS_LEVEL_EPOCH_ID", ""))

    @property
    def ibkr_account_fingerprint(cls) -> str:
        return ibkr_account_fingerprint(str(getattr(cls, "IBKR_ACCOUNT", "")))


class Config(metaclass=_ConfigMeta):
    """Backward-compatible wrapper around ``Settings``.

    Supports both ``Config.X`` class-attribute access (including ``monkeypatch.setattr(Config, ...)``
    in ``FakeWorld``) and ``Config()`` / ``Config(**overrides)`` validated instance access.
    """

    _explicit_fields: frozenset[str] = frozenset()

    def __init__(self, **overrides: Any) -> None:
        seed: dict[str, Any] = {}
        cls = type(self)
        cls_explicit = set(getattr(cls, "_explicit_fields", ()))
        for name in Settings.model_fields:
            if name in _OPTIONS_DESK_DEFAULT_BY_FIELD:
                val = getattr(cls, name)
                if name in cls_explicit or val != _OPTIONS_DESK_DEFAULT_BY_FIELD[name]:
                    seed[name] = val
                continue
            val = getattr(cls, name)
            if isinstance(val, (dict, list)):
                val = copy.deepcopy(val)
            seed[name] = val
        seed.update(overrides)
        try:
            validated = Settings(**seed)
        except ValidationError as exc:
            raise SettingsError(_format_validation_error(exc)) from exc
        self._settings = validated
        self._explicit_fields = frozenset(
            (cls_explicit | set(overrides.keys())) & set(Settings.model_fields)
        )
        for name in Settings.model_fields:
            val = getattr(validated, name)
            if isinstance(val, (dict, list)):
                val = copy.deepcopy(val)
            object.__setattr__(self, name, val)

    @classmethod
    def from_settings(cls, settings: Settings) -> Config:
        """Construct a runtime ``Config`` from ``Settings`` preserving explicit-override provenance."""
        instance = cls.__new__(cls)
        object.__setattr__(instance, "_settings", settings)
        object.__setattr__(instance, "_explicit_fields", frozenset(settings.model_fields_set))
        for name in Settings.model_fields:
            val = getattr(settings, name)
            if isinstance(val, (dict, list)):
                val = copy.deepcopy(val)
            object.__setattr__(instance, name, val)
        return instance

    @property
    def trading_base_url(self) -> str:
        return str(self.ALPACA_BASE_URL).rstrip("/")

    @property
    def market_data_url(self) -> str:
        return str(self.ALPACA_DATA_URL).rstrip("/")

    @property
    def LIVE_TRADING_CONFIRMED(self) -> bool:
        return bool(self.STOCK_AGENT_LIVE_CONFIRMED)

    @property
    def effective_max_gross_exposure_pct(self) -> float:
        return self.MAX_GROSS_EXPOSURE_PCT if self.MARGIN_ENABLED else 1.0

    @property
    def ibkr_host(self) -> str:
        return str(self.IBKR_HOST)

    @property
    def ibkr_port(self) -> int:
        return int(self.IBKR_PORT)

    @property
    def ibkr_client_id(self) -> int:
        return int(self.IBKR_CLIENT_ID)

    @property
    def ibkr_account(self) -> str:
        return str(self.IBKR_ACCOUNT)

    @property
    def ibkr_allow_live(self) -> bool:
        return bool(self.IBKR_ALLOW_LIVE)

    @property
    def ibkr_read_only(self) -> bool:
        return bool(self.IBKR_READ_ONLY)

    @property
    def ibkr_market_data_type(self) -> str:
        return str(self.IBKR_MARKET_DATA_TYPE)

    @property
    def ibkr_gateway_mode_file(self) -> str:
        return str(self.IBKR_GATEWAY_MODE_FILE)

    @property
    def ibkr_options_level(self) -> IbkrAttestedOptionsLevel:
        return self.IBKR_OPTIONS_LEVEL

    @property
    def ibkr_options_level_account_fp(self) -> str:
        return str(self.IBKR_OPTIONS_LEVEL_ACCOUNT_FP)

    @property
    def ibkr_options_level_epoch_id(self) -> str:
        return str(self.IBKR_OPTIONS_LEVEL_EPOCH_ID)

    @property
    def ibkr_account_fingerprint(self) -> str:
        return ibkr_account_fingerprint(str(self.IBKR_ACCOUNT))

    resolve_ibkr_options_level = _ClassOrInstanceMethod(
        lambda target, **kwargs: resolve_ibkr_options_level(target, **kwargs)
    )

    is_trading_paused = _ClassOrInstanceMethod(
        lambda target, data_dir=None: (
            bool(getattr(target, "STOCK_TRADING_PAUSED", False))
            or bool(getattr(target, "RISK_PAUSE_NEW_BUYS", False))
            or _pause_file_exists(
                Path(data_dir if data_dir is not None else getattr(target, "DATA_DIR", _default_data_dir()))
            )
        )
    )

    options_pause_reasons = _ClassOrInstanceMethod(_compute_options_pause_reasons)

    is_options_paused = _ClassOrInstanceMethod(
        lambda target, data_dir=None: bool(_compute_options_pause_reasons(target, data_dir=data_dir))
    )

    options_desk_risk_overrides = _ClassOrInstanceMethod(_compute_options_desk_overrides)

    resolve_family_stage_override = _ClassOrInstanceMethod(
        lambda target, family, ledger_stage=None: resolve_family_stage_override(
            family, ledger_stage, config=target
        )
    )

    resolve_open_families = _ClassOrInstanceMethod(
        lambda target: (
            ()
            if bool(_compute_options_pause_reasons(target))
            else tuple(
                fam
                for fam in getattr(target, "OPTIONS_FAMILIES", DEFAULT_OPTIONS_FAMILIES)
                if fam in WAVE1_OPEN_FAMILIES
                and getattr(target, "OPTIONS_FAMILY_STAGE_OVERRIDES", {}).get(fam)
                not in {"paused", "killed"}
            )
        )
    )

    secret_values = _ClassOrInstanceMethod(
        lambda target: tuple(
            val
            for name in Settings.model_fields
            if _is_secret_field(name)
            for val in (getattr(target, name, ""),)
            if isinstance(val, str) and val
        )
    )

    def redacted_summary(self) -> dict[str, Any]:
        use_small = str(getattr(self, "OPTIONS_RISK_PROFILE", "standard") or "standard").strip().lower() == "small"
        profile_defaults = {
            field_name: (small_default if use_small else std_default)
            for _, field_name, std_default, small_default in _OPTIONS_DESK_RISK_SPECS
        }
        seed: dict[str, Any] = {}
        for name in Settings.model_fields:
            if name in profile_defaults and name not in self._explicit_fields:
                if getattr(self, name) == profile_defaults[name]:
                    continue
            seed[name] = getattr(self, name)
        current = Settings(**seed)
        return current.redacted_summary()

    def __repr__(self) -> str:
        parts: list[str] = []
        for name in Settings.model_fields:
            val = getattr(self, name, None)
            if _is_secret_field(name):
                shown = "'<REDACTED>'" if val else "''"
            else:
                shown = repr(val)
            parts.append(f"{name}={shown}")
        return f"Config({', '.join(parts)})"

    __str__ = __repr__


def _sync_config_class(settings: Settings) -> None:
    Config._explicit_fields = frozenset(settings.model_fields_set)
    for name in Settings.model_fields:
        val = getattr(settings, name)
        if isinstance(val, (dict, list)):
            val = copy.deepcopy(val)
        setattr(Config, name, val)


def _raw_conviction_setting(config: Any, name: str) -> int:
    value = getattr(config, name, None)
    if type(value) is int:
        return value
    return int(Settings.model_fields[name].default)


def is_paper(config: Any) -> bool:
    """Only an explicit PAPER mode counts as paper; anything else gets the LIVE guards.

    On IBKR the account decides paper versus live, and IBKR_ALLOW_LIVE is what permits a
    real-money account, so anything but an explicit False there (unset, None, a string)
    also counts as live.
    """
    if str(getattr(config, "MODE", "") or "").strip().upper() != "PAPER":
        return False
    broker = str(getattr(config, "BROKER", "") or "").strip().lower()
    return not (broker == "ibkr" and getattr(config, "IBKR_ALLOW_LIVE", None) is not False)


def conviction_setting(config: Any, name: str) -> int:
    """A conviction floor from `config`, falling back to the code default for fakes.

    LIVE isolation: outside PAPER, unless STARTER_ALLOW_LIVE, the stock floor is the
    full-size floor (no starters); unless OPTIONS_SPREAD_7_ALLOW_LIVE, the spread floor is
    OPTIONS_LIVE_MIN_EFFECTIVE_CONVICTION.
    """
    value = _raw_conviction_setting(config, name)
    if not is_paper(config):
        if name == "MIN_CONVICTION" and getattr(config, "STARTER_ALLOW_LIVE", False) is not True:
            value = max(value, _raw_conviction_setting(config, "CONVICTION_FULL_SIZE_MIN"))
        elif (name == "OPTIONS_MIN_EFFECTIVE_CONVICTION"
              and getattr(config, "OPTIONS_SPREAD_7_ALLOW_LIVE", False) is not True):
            value = max(value, _raw_conviction_setting(config, "OPTIONS_LIVE_MIN_EFFECTIVE_CONVICTION"))
    return value


def sizing_grade(raw: Any, effective: Any, config: Any) -> Any:
    """The grade an ordinary stock buy is sized and tagged at: a raw grade below the
    full-size floor is never promoted to full size by the +/-1 adjustment."""
    full_min = conviction_setting(config, "CONVICTION_FULL_SIZE_MIN")
    if type(raw) is int and type(effective) is int and raw < full_min:
        return min(effective, full_min - 1)
    return effective


def is_starter(grade: Any, config: Any) -> bool:
    """A stock buy below the full-size tier is a smaller "starter" position."""
    return type(grade) is int and conviction_setting(config, "MIN_CONVICTION") <= grade < conviction_setting(
        config, "CONVICTION_FULL_SIZE_MIN")


def conviction_label(grade: Any, config: Any) -> str:
    """Plain wording for reports: "starter (conviction 6)" or "conviction 8/10"."""
    if is_starter(grade, config):
        return f"starter (conviction {grade})"
    return f"conviction {grade}/10"


_DEFAULT_SETTINGS = load_settings()
_sync_config_class(_DEFAULT_SETTINGS)

__all__ = [
    "ALL_KNOWN_FAMILIES",
    "Config",
    "DEFAULT_ALPACA_DATA_URL",
    "DEFAULT_IBKR_GATEWAY_MODE_FILE",
    "DEFAULT_OPTIONS_FAMILIES",
    "FORBIDDEN_IBKR_ENV_CREDENTIALS",
    "IBKR_FAMILY_MIN_OPTIONS_LEVEL",
    "IbkrAttestedOptionsLevel",
    "IbkrOptionsLevelAttestation",
    "LIVE_ALPACA_BASE_URL",
    "NON_WAVE1_FAMILIES",
    "OPTIONS_HARD_MAX_LOSS_TOTAL_PCT",
    "OPTIONS_HARD_MAX_STRUCTURES",
    "OPTIONS_HARD_PER_TRADE_LOSS_PCT",
    "OPTIONS_HARD_SESSION_MAX_NEW_STRUCTURES",
    "OPTIONS_HARD_SESSION_NEW_RISK_PCT",
    "PAPER_ALPACA_BASE_URL",
    "RETIRED_OPTIONS_V0_NAMES",
    "Settings",
    "SettingsError",
    "WAVE1_OPEN_FAMILIES",
    "acknowledged_loss_bug_breach_ids",
    "apply_operator_stage_override",
    "conviction_label",
    "conviction_setting",
    "ibkr_account_fingerprint",
    "ibkr_family_min_options_level",
    "is_options_paused",
    "is_paper",
    "is_starter",
    "latest_family_stage_record",
    "load_settings",
    "normalize_option_family",
    "resolve_family_stage_override",
    "resolve_ibkr_options_level",
    "sizing_grade",
]
