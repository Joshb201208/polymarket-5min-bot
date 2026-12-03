"""Options settings, read in exactly one place.

`OPTIONS_MODE` decides what the options module may do:

- ``defined_risk`` (code default): open and manage defined-risk debit structures.
- ``close_only``: never open; manage, exit and repair what exists.
- ``off``: no options orders at all, except the repair of short stock or of an
  orphan short leg, which is a mechanical fix and always runs.

The legacy ``OPTIONS_ENABLED=false`` maps to ``off`` when ``OPTIONS_MODE`` is
not set. Every other number here is a code default the owner never has to set.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from .config import conviction_setting

logger = logging.getLogger(__name__)


class OptionsMode(StrEnum):
    OFF = "off"
    CLOSE_ONLY = "close_only"
    DEFINED_RISK = "defined_risk"

    @property
    def may_open(self) -> bool:
        return self is OptionsMode.DEFINED_RISK

    @property
    def may_manage(self) -> bool:
        return self is not OptionsMode.OFF


_LEGACY_FAMILIES = ("long_call", "long_put", "call_debit_spread", "put_debit_spread")


@dataclass(frozen=True)
class OptionsSettings:
    mode: OptionsMode = OptionsMode.DEFINED_RISK
    # budgets (fractions of equity), lead decision A4
    max_loss_per_structure_pct: float = 0.03
    max_loss_total_pct: float = 0.10
    max_open_structures: int = 6
    # entry gate
    # Defaults mirror Config (OPTIONS_* / OWNER_OPTION_MIN_CONVICTION); load_options_settings copies them.
    min_effective_conviction: int = 7  # defined-risk spreads
    min_raw_conviction: int = 7  # the model's own grade, ordinary (non-owner) ideas
    single_option_min_conviction: int = 9  # a lone option is the preferred shape
    single_fallback_min_conviction: int = 8  # below this a lone option is never opened
    owner_min_effective_conviction: int = 8  # owner option ideas keep their pre-release floor
    # contract selection
    min_dte: int = 21
    max_dte: int = 60
    target_dte: int = 35
    min_width_pct: float = 0.05
    max_width_pct: float = 0.12
    min_reward_risk: float = 1.0
    max_quote_age_s: int = 120
    max_leg_spread_pct: float = 0.15
    max_underlying_move_pct: float = 0.01  # spot may move this much between pricing and the risk check
    min_open_interest: int = 100
    limit_slippage_frac: float = 0.25  # of the distance from mid to the natural price
    # exits
    profit_target_frac: float = 0.50  # of max profit (spreads) / of debit (single options)
    loss_limit_frac: float = 0.50  # of debit
    exit_trading_days_before_expiry: int = 2
    open_grace_minutes: int = 5
    # cool-down (trading days)
    cooldown_after_loss: int = 10
    cooldown_after_two_losses: int = 30
    # news-driven entries
    max_news_opens_per_session: int = 2
    # order handling
    # closing without usable option quotes (Alpaca rejects option market orders with no quote:
    # "no available quote ... please reenter with a limit order", seen live 25 Nov 2026)
    close_noquote_haircut: float = 0.10  # of net intrinsic, for what we receive
    close_short_cushion_pct: float = 0.02  # of spot, per short contract, for what we may pay
    close_short_cushion_min: float = 0.10
    close_deep_otm_pct: float = 0.05  # every short this far OTM and no intrinsic: may expire
    close_backoff_minutes: tuple[int, ...] = (1, 2, 4, 8, 15)
    close_max_tries_per_session: int = 6
    fill_wait_seconds: int = 60
    fill_poll_seconds: float = 2.0
    # options desk (INTERFACES.md §1); declared on Config by slice I, read here only
    engine_v2: bool = False
    desk_enabled: bool = False
    families: tuple[str, ...] = _LEGACY_FAMILIES
    # options desk slice C: signed (credit/debit) mleg execution engine, off by default
    exec_v2: bool = False


_LEGACY_FALSE = {"false", "0", "no", "off"}


def _get(source: Any, name: str) -> Any:
    if source is None:
        return None
    if isinstance(source, Mapping):
        return source.get(name)
    return getattr(source, name, None)


def resolve_mode(config: Any = None, environ: Mapping[str, str] | None = None) -> OptionsMode:
    """The single reader of OPTIONS_MODE / OPTIONS_ENABLED.

    Precedence: config.OPTIONS_MODE, then the environment's OPTIONS_MODE, then the
    legacy OPTIONS_ENABLED flag (false -> off), then the code default.
    An unknown value is loud and falls back to ``close_only``: never to opening.
    """
    env = os.environ if environ is None else environ
    raw = _get(config, "OPTIONS_MODE") or env.get("OPTIONS_MODE")
    if raw:
        value = str(raw).strip().lower()
        try:
            return OptionsMode(value)
        except ValueError:
            logger.error("OPTIONS_MODE=%r is not one of off|close_only|defined_risk; using close_only", raw)
            return OptionsMode.CLOSE_ONLY
    legacy_env = env.get("OPTIONS_ENABLED")
    if legacy_env is not None:
        return OptionsMode.OFF if legacy_env.strip().lower() in _LEGACY_FALSE else OptionsMode.DEFINED_RISK
    return OptionsMode.DEFINED_RISK


# Budgets and conviction floors have one numerical source: Config, when present.
_SHARED_BUDGETS = {
    "max_loss_per_structure_pct": "RISK_OPTION_MAX_LOSS_PCT",
    "max_loss_total_pct": "RISK_OPTION_TOTAL_LOSS_PCT",
    "max_open_structures": "RISK_OPTION_MAX_STRUCTURES",
    "min_effective_conviction": "OPTIONS_MIN_EFFECTIVE_CONVICTION",
    "min_raw_conviction": "OPTIONS_MIN_RAW_CONVICTION",
    "single_option_min_conviction": "OPTIONS_SINGLE_MIN_CONVICTION",
    "single_fallback_min_conviction": "OPTIONS_SINGLE_FALLBACK_MIN_CONVICTION",
    "owner_min_effective_conviction": "OWNER_OPTION_MIN_CONVICTION",
}


def load_options_settings(config: Any = None, environ: Mapping[str, str] | None = None) -> OptionsSettings:
    base = OptionsSettings()
    shared: dict[str, Any] = {}
    for field_name, cfg_name in _SHARED_BUDGETS.items():
        v = _get(config, cfg_name)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            shared[field_name] = type(getattr(base, field_name))(v)
    env = os.environ if environ is None else environ
    raw_families = _get(config, "OPTIONS_FAMILIES")
    if raw_families is None:
        raw_families = env.get("OPTIONS_FAMILIES")
    desk = {
        "engine_v2": resolve_flag("OPTIONS_ENGINE_V2", config, environ),
        "desk_enabled": resolve_flag("OPTIONS_DESK_ENABLED", config, environ),
        "families": _families(raw_families),
    }
    if config is not None:  # LIVE isolation guard (see config.conviction_setting)
        shared["min_effective_conviction"] = conviction_setting(config, "OPTIONS_MIN_EFFECTIVE_CONVICTION")
    return replace(base, mode=resolve_mode(config, environ), exec_v2=resolve_flag("OPTIONS_EXEC_V2", config, environ),
                   **shared, **desk)


def _flag(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _families(v: Any) -> tuple[str, ...]:
    if v is None:
        return _LEGACY_FAMILIES
    items = v.split(",") if isinstance(v, str) else list(v) if isinstance(v, (list, tuple, set, frozenset)) else None
    if items is None:
        return _LEGACY_FAMILIES
    out = tuple(dict.fromkeys(str(x).strip().lower() for x in items if str(x).strip()))
    return out


_TRUE = {"true", "1", "yes", "on"}


def resolve_flag(name: str, config: Any = None, environ: Mapping[str, str] | None = None) -> bool:
    """A default-off boolean flag: config attribute first, then the environment."""
    env = os.environ if environ is None else environ
    raw = _get(config, name)
    if raw is None:
        raw = env.get(name)
    if isinstance(raw, bool):
        return raw
    return raw is not None and str(raw).strip().lower() in _TRUE
