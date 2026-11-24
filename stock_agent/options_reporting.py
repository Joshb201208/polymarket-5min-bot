"""Options Desk plain-language cards, R6 weekly scorecard, daily brief, live risk panel, and data-health rows (Slice H).

All features here are pure formatting / SQLite read helpers gated by ``options_v2_enabled`` when integrated
into legacy hooks, so ``691e98a`` behavior stays byte-for-byte unchanged when ``OPTIONS_ENGINE_V2`` is off.
"""

from __future__ import annotations

import json
import logging
import math
import os
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from stock_agent.logging_setup import _IBKR_ACCOUNT_ID_RE

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")

# Discord embed palette
COLOR_OPEN_DEBIT = 0x3B82F6
COLOR_OPEN_CREDIT = 0x0EA5E9
COLOR_PROFIT = 0x22C55E
COLOR_LOSS = 0xEF4444
COLOR_ROLL = 0x8B5CF6
COLOR_ASSIGNMENT = 0xDC2626
COLOR_BRIEF = 0x2563EB
COLOR_PANEL_OK = 0x10B981
COLOR_PANEL_WARN = 0xF59E0B
COLOR_PANEL_CRIT = 0xEF4444

# Coalescing & cap constants (Slice H / reporting.md §3)
OPTIONS_MAX_EMBEDS_PER_BATCH = 5
OPTIONS_ROUTINE_POST_SESSION_CAP = 8
OPTIONS_COALESCE_WINDOW_SEC = 1800  # 30 minutes once session cap is reached
BLOCKED_OPTION_IDEA_SESSION_CAP = 3
LIVE_PANEL_KV_KEY = "discord.options_live_panel"

# Authoritative R3 defaults (OPTIONS_DESK_PLAN.md §R3)
R3_MAX_TOTAL_LOSS_PCT = 20.0
R3_MAX_TOTAL_LOSS_CEILING_PCT = 25.0
R3_MAX_OPEN_STRUCTURES = 20
R3_MAX_OPEN_STRUCTURES_CEILING = 24
R3_PROBATION_MAX_LOSS_PCT = 1.0
R3_PROMOTED_MIN_LOSS_PCT = 1.0
R3_PROMOTED_MAX_LOSS_PCT = 2.0
R3_SESSION_NEW_RISK_PCT = 4.0
R3_SESSION_MAX_NEW_STRUCTURES = 6
R3_SESSION_MAX_NEW_PROBATION_ONLY = 3
R3_ISSUER_CAP_PCT = 3.0
R3_SECTOR_CAP_PCT = 6.0
R3_EXPIRY_WEEK_CAP_PCT = 8.0
R3_EARNINGS_TOTAL_CAP_PCT = 3.0
R3_EARNINGS_ISSUER_CAP_PCT = 1.0
R3_DESK_SESSION_BRAKE_PCT = 2.0
R3_DESK_ROLLING20_THROTTLE_PCT = 4.0
R3_DESK_ROLLING20_PAUSE_PCT = 7.0
R3_ASSIGNMENT_ISSUER_GROSS_PCT = 25.0
R3_ASSIGNMENT_TOTAL_GROSS_PCT = 40.0
R3_HEDGE_30D_BUDGET_PCT = 0.75

# Authoritative R6 verdict thresholds (OPTIONS_DESK_PLAN.md §R6 + Slice K spec)
R6_PROMOTE_MIN_TRADES = 30
R6_PROMOTE_MIN_DAYS = 42  # 6 weeks
R6_PROMOTE_WINDOW_CAP = 40
R6_PROMOTE_MIN_MEAN_R = 0.10
R6_CUT_MIN_TRADES = 15
R6_PAUSE_MIN_TRADES = 8
R6_PAUSE_MEAN_R = -0.50
# fill provenance a scored trade may have (lead's R6 terminal-order ruling); only
# "activity" counts toward PROMOTE
R6_PROVED_PROVENANCE = frozenset({"activity", "order_record"})
R6_MAX_LOSS_BREACH_MULT = 1.05

# One-sided >=90% Student-t critical values by cluster count G (Slice K)
_CLUSTER_T_CRIT: dict[int, float] = {
    2: 3.078,
    3: 1.886,
    4: 1.638,
}
_CLUSTER_T_CRIT_5PLUS = 1.645


def _truthy(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return False
    return str(val).strip().lower() in {"1", "true", "yes", "on"}


def options_v2_enabled(config: Any | None = None, environ: Mapping[str, str] | None = None) -> bool:
    """Return True only when OPTIONS_ENGINE_V2 or OPTIONS_DESK_ENABLED is turned on."""
    env = environ if environ is not None else os.environ
    for flag in ("OPTIONS_ENGINE_V2", "OPTIONS_DESK_ENABLED"):
        if config is not None and hasattr(config, flag):
            val = getattr(config, flag)
            if val is not None and _truthy(val):
                return True
        if _truthy(env.get(flag)):
            return True
    return False


def format_broker_display_name(broker_name: str | None) -> str:
    """Human-friendly broker label without importing any broker adapter."""
    raw = str(broker_name or "").strip().lower()
    if raw == "ibkr":
        return "Interactive Brokers (IBKR)"
    if raw == "alpaca" or not raw:
        return "Alpaca"
    return raw.upper()


def resolve_broker_and_mode(
    *,
    broker_name: str | None = None,
    is_paper: bool | None = None,
    read_only: bool = False,
    write_reason: str | None = None,
    config: Any | None = None,
    store: Any | None = None,
) -> dict[str, Any]:
    """Resolve active broker, live/paper mode, read-only state, and cut-over epoch without importing IBKR code."""
    epoch_obj = None
    if store is not None:
        try:
            from stock_agent import broker_epoch

            epoch_obj = broker_epoch.read(store)
        except Exception:
            epoch_obj = None

    resolved_broker = str(broker_name or "").strip().lower()
    if not resolved_broker:
        if epoch_obj is not None and not epoch_obj.implicit and epoch_obj.broker:
            resolved_broker = str(epoch_obj.broker).strip().lower()
        elif config is not None:
            try:
                from stock_agent.broker_factory import broker_name as _cfg_broker_name

                resolved_broker = _cfg_broker_name(config)
            except Exception:
                resolved_broker = str(getattr(config, "BROKER", "alpaca") or "alpaca").strip().lower()
        else:
            resolved_broker = (os.getenv("BROKER") or "alpaca").strip().lower() or "alpaca"

    if is_paper is None:
        if epoch_obj is not None and not epoch_obj.implicit:
            is_paper = not epoch_obj.real_money
        elif config is not None:
            if resolved_broker == "ibkr":
                is_paper = False
            else:
                mode_str = str(getattr(config, "MODE", "PAPER") or "PAPER").strip().upper()
                is_paper = mode_str != "LIVE"
        else:
            is_paper = resolved_broker != "ibkr"

    mode_word = "PAPER" if is_paper else "LIVE"
    badge = f"{format_broker_display_name(resolved_broker)} • {mode_word}"
    if read_only:
        badge += " (READ-ONLY)"
    clean_reason = ""
    if read_only and write_reason:
        try:
            from stock_agent.alerts import redact_secrets_in_text

            clean_reason = redact_secrets_in_text(str(write_reason), config=config).strip()
        except Exception:
            clean_reason = str(write_reason).strip()

    return {
        "broker": resolved_broker,
        "broker_display": format_broker_display_name(resolved_broker),
        "is_paper": bool(is_paper),
        "mode": mode_word,
        "read_only": bool(read_only),
        "write_reason": clean_reason or None,
        "badge": badge,
        "epoch": epoch_obj,
    }


def format_broker_epoch_line(
    store_or_epoch: Any | None = None,
    *,
    cutover_date: date | str | None = None,
) -> str | None:
    """Render the I8 cut-over epoch line ('History before <date> was on Alpaca paper...').

    Returns ``None`` on unstamped Alpaca databases so pre-cutover output is unchanged.
    """
    ep = None
    raw_dict: Mapping[str, Any] | None = None
    if store_or_epoch is not None:
        if hasattr(store_or_epoch, "implicit") and hasattr(store_or_epoch, "broker"):
            ep = store_or_epoch
        elif isinstance(store_or_epoch, Mapping):
            raw_dict = store_or_epoch
        else:
            try:
                from stock_agent import broker_epoch

                ep = broker_epoch.read(store_or_epoch)
            except Exception:
                ep = None
                if hasattr(store_or_epoch, "kv_get"):
                    try:
                        got = store_or_epoch.kv_get("broker_epoch")
                        if isinstance(got, str) and got.strip():
                            got = json.loads(got)
                        if isinstance(got, Mapping):
                            raw_dict = got
                    except Exception:
                        raw_dict = None

    if ep is not None and getattr(ep, "implicit", True):
        ep = None

    if raw_dict is not None:
        prev = raw_dict.get("previous")
        if prev is None and raw_dict.get("prior_broker"):
            prev = {
                "broker": raw_dict.get("prior_broker"),
                "until": raw_dict.get("until") or raw_dict.get("started_at"),
            }
        started_raw = raw_dict.get("started_at")
        cur_broker = str(raw_dict.get("broker") or "ibkr").strip().lower()
        acct_kind = str(raw_dict.get("account_kind") or raw_dict.get("mode") or "live").strip().lower()
    else:
        prev = getattr(ep, "previous", None) if ep is not None else None
        started_raw = getattr(ep, "started_at", None) if ep is not None else None
        cur_broker = str(getattr(ep, "broker", "ibkr") or "ibkr").strip().lower()
        acct_kind = str(getattr(ep, "account_kind", None) or "live").strip().lower()

    if prev is None and cutover_date is None:
        return None

    prev_broker = str((prev or {}).get("broker") or "alpaca").strip().lower()
    until_raw = (prev or {}).get("until") if isinstance(prev, Mapping) else None

    date_str = ""
    for candidate in (until_raw, cutover_date, started_raw):
        if candidate is None or candidate == "":
            continue
        if isinstance(candidate, datetime):
            date_str = candidate.date().isoformat()
            break
        if isinstance(candidate, date):
            date_str = candidate.isoformat()
            break
        txt = str(candidate).strip()[:10]
        if len(txt) == 10 and txt[4] == "-" and txt[7] == "-":
            date_str = txt
            break

    if not date_str:
        return None
    if ep is None and raw_dict is None and cutover_date is None:
        return None

    if ep is None and raw_dict is None and cutover_date is not None:
        cur_broker = "ibkr"
    if cur_broker == "alpaca" and prev is None:
        return None

    prev_label = "Alpaca paper" if prev_broker == "alpaca" else f"{format_broker_display_name(prev_broker)}"
    cur_mode = "paper" if acct_kind == "paper" else "live"
    cur_label = f"{format_broker_display_name(cur_broker)} {cur_mode}"
    start_str = str(started_raw).strip()[:10] if started_raw else date_str
    return (
        f"History before {date_str} was on {prev_label} — "
        f"current {cur_label} book starts on {start_str}."
    )


def format_broker_commission_line(
    commission_usd: float | None,
    *,
    currency: str | None = None,
    provisional: bool = False,
) -> str | None:
    """Format real broker commission (incl. GST/exchange fees or provisional floor per I12/I17)."""
    ccy = str(currency or "USD").strip().upper() or "USD"
    if commission_usd is None and not provisional:
        return None
    if commission_usd is None:
        return "Provisional minimum applied — awaiting IBKR CommissionReport"
    amt = abs(float(commission_usd))
    if ccy == "USD":
        base = f"${amt:,.2f} USD"
    else:
        base = f"{amt:,.2f} {ccy}"
    if provisional:
        return f"{base} (provisional floor — awaiting final broker commission report)"
    return f"{base} (real broker commission & regulatory/GST fees)"


def _fmt_pct_cap(val: float) -> str:
    """Format a config percentage cap cleanly without trailing .0 when whole (e.g. 40 -> '40', 1.5 -> '1.5')."""
    f = float(val)
    if abs(f - round(f)) < 1e-6:
        return f"{round(f):.0f}"
    return f"{f:.2f}".rstrip("0").rstrip(".")


def format_read_only_banner(
    *,
    read_only: bool,
    has_open_positions: bool,
    write_reason: str | None = None,
) -> str | None:
    """Render the I19 READ-ONLY banner: critical warning when open positions exist, None otherwise."""
    if not read_only or not has_open_positions:
        return None
    why = f" ({write_reason})" if write_reason else ""
    return (
        f"🚨 **READ-ONLY MODE WITH OPEN POSITIONS{why}:** "
        "Account reads are active, but live order submission and automated protective exits are disabled — "
        "check `IBKR_ALLOW_LIVE=true` and your pinned `IBKR_ACCOUNT_ID`."
    )


def resolve_options_risk_display_caps(
    config: Any | None = None,
    *,
    equity_usd: float | None = None,
    tier: str | None = None,
    all_probation: bool = True,
) -> dict[str, Any]:
    """Read active options risk caps from config / I30 equity-tiered policy (never hard-code 1.5%/20%)."""
    if config is None:
        return {
            "profile_label": "R3",
            "tier": None,
            "max_total_loss_pct": R3_MAX_TOTAL_LOSS_PCT,
            "max_open_structures": R3_MAX_OPEN_STRUCTURES,
            "session_new_risk_pct": R3_SESSION_NEW_RISK_PCT,
            "session_max_opens": R3_SESSION_MAX_NEW_PROBATION_ONLY if all_probation else R3_SESSION_MAX_NEW_STRUCTURES,
            "earnings_total_cap_pct": R3_EARNINGS_TOTAL_CAP_PCT,
            "session_brake_pct": R3_DESK_SESSION_BRAKE_PCT,
            "rolling20_throttle_pct": R3_DESK_ROLLING20_THROTTLE_PCT,
            "rolling20_pause_pct": R3_DESK_ROLLING20_PAUSE_PCT,
        }
    try:
        from decimal import Decimal

        from stock_agent import ibkr_options_risk
        from stock_agent.options_desk_risk import risk_profile_from_config

        if ibkr_options_risk.enabled(config):
            if tier:
                resolved_tier = ibkr_options_risk.IbkrTier(str(tier).strip().upper())
            elif equity_usd is not None and float(equity_usd) >= 100_000:
                resolved_tier = ibkr_options_risk.IbkrTier.STANDARD
            elif equity_usd is not None and float(equity_usd) >= 25_000:
                resolved_tier = ibkr_options_risk.IbkrTier.MID
            else:
                resolved_tier = ibkr_options_risk.IbkrTier.SMALL
            tp = ibkr_options_risk.tier_policy(config, resolved_tier)
            base_rp = risk_profile_from_config(config)
            return {
                "profile_label": f"I30 {resolved_tier.value}",
                "tier": resolved_tier.value,
                "max_total_loss_pct": float(tp.total * Decimal(100)),
                "max_open_structures": int(tp.slots),
                "session_new_risk_pct": float(tp.new_risk * Decimal(100)),
                "session_max_opens": int(tp.opens),
                "earnings_total_cap_pct": float(base_rp.earnings_total * Decimal(100)),
                "session_brake_pct": float(tp.daily_latch * Decimal(100)),
                "rolling20_throttle_pct": float(tp.rolling_probation * Decimal(100)),
                "rolling20_pause_pct": float(tp.rolling_pause * Decimal(100)),
                "xsp_trade_pct": float(tp.xsp_trade * Decimal(100)),
                "other_trade_pct": float(tp.other_trade * Decimal(100)),
            }

        rp = risk_profile_from_config(config)
        prof_name = str(getattr(config, "OPTIONS_RISK_PROFILE", "standard") or "standard").strip().lower()
        opens_cap = min(rp.session_count, rp.probation_session_count) if all_probation else rp.session_count
        return {
            "profile_label": f"R3 ({prof_name})" if prof_name != "standard" else "R3",
            "tier": None,
            "max_total_loss_pct": float(rp.total_loss * Decimal(100)),
            "max_open_structures": int(rp.structures),
            "session_new_risk_pct": float(rp.session_risk * Decimal(100)),
            "session_max_opens": int(opens_cap),
            "earnings_total_cap_pct": float(rp.earnings_total * Decimal(100)),
            "session_brake_pct": float(rp.session_loss * Decimal(100)),
            "rolling20_throttle_pct": float(rp.rolling_probation * Decimal(100)),
            "rolling20_pause_pct": float(rp.rolling_pause * Decimal(100)),
            "probation_trade_pct": float(rp.probation_trade * Decimal(100)),
            "promoted_trade_pct": float(rp.promoted_trade * Decimal(100)),
        }
    except Exception as exc:
        logger.warning("Falling back to default options display caps (%s)", type(exc).__name__)
        return resolve_options_risk_display_caps(None, all_probation=all_probation)


# Canonical family mappings (INTERFACES.md §2)
LEGACY_TO_FAMILY: dict[str, str] = {
    "bull_call_spread": "call_debit_spread",
    "bear_put_spread": "put_debit_spread",
    "long_call": "long_call",
    "long_put": "long_put",
}

WAVE_1_FAMILIES: tuple[str, ...] = (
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
)

HEDGE_FAMILIES: frozenset[str] = frozenset({"protective_put", "index_put_hedge"})


@dataclass(frozen=True)
class FamilyMeta:
    family: str
    label: str
    is_credit: bool
    is_hedge: bool
    concept_blurb: str
    default_exit_triggers: tuple[str, ...]


FAMILY_META: dict[str, FamilyMeta] = {
    "long_call": FamilyMeta(
        family="long_call",
        label="Long Call",
        is_credit=False,
        is_hedge=False,
        concept_blurb="owns upside above our strike with worst-case loss strictly capped to cash paid",
        default_exit_triggers=(
            "Take profit at +80% to +100% gain on cash paid",
            "Cut loss if option value drops 50% or stock thesis breaks",
            "Close no later than 2 trading days before expiry (T-2 rule) so nothing sits into expiry pin risk",
        ),
    ),
    "long_put": FamilyMeta(
        family="long_put",
        label="Long Put",
        is_credit=False,
        is_hedge=False,
        concept_blurb="profits when the stock falls while capping worst-case loss to cash paid",
        default_exit_triggers=(
            "Take profit at +80% to +100% gain on cash paid",
            "Cut loss if option value drops 50% or bearish thesis breaks",
            "Close no later than 2 trading days before expiry (T-2 rule)",
        ),
    ),
    "call_debit_spread": FamilyMeta(
        family="call_debit_spread",
        label="Call Debit Spread",
        is_credit=False,
        is_hedge=False,
        concept_blurb="buys a call and sells a higher call to lower entry cost and cap both risk and upside",
        default_exit_triggers=(
            "Take profit at 65%–75% of max spread profit",
            "Cut loss at -50% of debit paid or if bullish thesis breaks",
            "Close at T-2 trading days before expiry (or before ex-dividend if short call is ITM)",
        ),
    ),
    "put_debit_spread": FamilyMeta(
        family="put_debit_spread",
        label="Put Debit Spread",
        is_credit=False,
        is_hedge=False,
        concept_blurb="buys a put and sells a lower put to cheapen bearish protection with capped risk",
        default_exit_triggers=(
            "Take profit at 65%–75% of max spread profit",
            "Cut loss at -50% of debit paid or if bearish thesis breaks",
            "Close no later than T-2 trading days before expiry",
        ),
    ),
    "put_credit_spread": FamilyMeta(
        family="put_credit_spread",
        label="Put Credit Spread",
        is_credit=True,
        is_hedge=False,
        concept_blurb="collects cash up front that we keep if the stock stays above our short put, with a lower long put capping worst-case loss",
        default_exit_triggers=(
            "Buy back to lock in 50% of credit collected",
            "Stop out if loss reaches 1.5x credit collected (or short put delta breaches 0.50)",
            "Mandatory close by T-2 trading days before expiry to prevent pin/assignment surprises",
        ),
    ),
    "call_credit_spread": FamilyMeta(
        family="call_credit_spread",
        label="Call Credit Spread",
        is_credit=True,
        is_hedge=False,
        concept_blurb="collects cash up front if the stock stays below our short call, with a higher long call capping worst-case loss",
        default_exit_triggers=(
            "Buy back to lock in 50% of credit collected",
            "Stop out if loss reaches 1.5x credit collected or before ex-dividend if short call is near/in the money",
            "Mandatory close by T-2 trading days before expiry",
        ),
    ),
    "iron_condor": FamilyMeta(
        family="iron_condor",
        label="Iron Condor",
        is_credit=True,
        is_hedge=False,
        concept_blurb="collects cash from both a put spread below and a call spread above when options look overpriced and the stock is range-bound",
        default_exit_triggers=(
            "Buy back to lock in 50% of total credit collected",
            "Stop out if loss hits 1.5x credit collected or either short strike is threatened",
            "Mandatory close by T-2 trading days before expiry (and before any ex-dividend risk on the short call)",
        ),
    ),
    "long_straddle": FamilyMeta(
        family="long_straddle",
        label="Long Straddle",
        is_credit=False,
        is_hedge=False,
        concept_blurb="buys both a call and a put at the same strike to profit from a big move in either direction around a catalyst",
        default_exit_triggers=(
            "Take profit at +60% gain or on the session immediately after the catalyst event",
            "Cut loss at -45% of debit paid if expected move fails to materialize",
            "Mandatory close after event passes or by T-2 trading days before expiry",
        ),
    ),
    "long_strangle": FamilyMeta(
        family="long_strangle",
        label="Long Strangle",
        is_credit=False,
        is_hedge=False,
        concept_blurb="buys an out-of-the-money call and put to profit from an outsized move either way with capped debit risk",
        default_exit_triggers=(
            "Take profit at +60% gain or on the session immediately after the catalyst event",
            "Cut loss at -45% of debit paid if volatility collapses without price follow-through",
            "Mandatory close after event passes or by T-2 trading days before expiry",
        ),
    ),
    "protective_put": FamilyMeta(
        family="protective_put",
        label="Protective Put",
        is_credit=False,
        is_hedge=True,
        concept_blurb="acts like crash insurance under an existing stock holding while keeping our normal stock stop in place",
        default_exit_triggers=(
            "Close or monetize if the protected stock lot is sold or drops deep through the put strike",
            "Close when the feared event/risk window passes",
            "Close or roll no later than T-2 trading days before expiry",
        ),
    ),
    "index_put_hedge": FamilyMeta(
        family="index_put_hedge",
        label="Index Put Spread Hedge",
        is_credit=False,
        is_hedge=True,
        concept_blurb="uses liquid SPY/QQQ/IWM put spreads to cushion the whole stock portfolio during a broad market selloff",
        default_exit_triggers=(
            "Monetize at 70% of max spread value during a market drop",
            "Unwind when market stress clears and index reclaims trend",
            "Close or roll no later than T-2 trading days before expiry",
        ),
    ),
    # Wave 2 & 3 display support
    "iron_butterfly": FamilyMeta(
        family="iron_butterfly",
        label="Iron Butterfly",
        is_credit=True,
        is_hedge=False,
        concept_blurb="collects credit centered on a target price with long wings capping loss on both sides",
        default_exit_triggers=(
            "Take profit at 35%–50% of credit collected",
            "Stop out at 1.5x credit loss",
            "Mandatory close by T-2 trading days before expiry",
        ),
    ),
    "cash_secured_put": FamilyMeta(
        family="cash_secured_put",
        label="Cash-Secured Put",
        is_credit=True,
        is_hedge=False,
        concept_blurb="gets paid cash to wait to buy 100 shares at a lower strike, fully backed by cash",
        default_exit_triggers=(
            "Buy back at 50%–65% of credit collected",
            "Close if stock thesis breaks or before T-2 unless willing to take share assignment",
        ),
    ),
    "covered_call": FamilyMeta(
        family="covered_call",
        label="Covered Call",
        is_credit=True,
        is_hedge=False,
        concept_blurb="collects option income against 100 owned shares (using a software stock stop while shares cover the call)",
        default_exit_triggers=(
            "Buy back call at 65%–75% profit",
            "Close call + shares together if stock breaches software stop",
            "Close or roll by T-2 trading days before expiry",
        ),
    ),
    "collar": FamilyMeta(
        family="collar",
        label="Protective Collar",
        is_credit=False,
        is_hedge=True,
        concept_blurb="pairs a protective put floor with a covered call cap on 100 owned shares (opened sequentially across the two legs)",
        default_exit_triggers=(
            "Unwind both option legs if underlying stock position is closed",
            "Close or roll both legs together by T-2 trading days before expiry",
        ),
    ),
    "calendar": FamilyMeta(
        family="calendar",
        label="Calendar Spread",
        is_credit=False,
        is_hedge=False,
        concept_blurb="sells a near-dated option and buys a longer-dated option at the same strike for capped debit risk",
        default_exit_triggers=(
            "Take profit at +35%–50% of debit paid",
            "Close whole spread by T-2 trading days before the front-month expiry",
        ),
    ),
    "diagonal": FamilyMeta(
        family="diagonal",
        label="Diagonal Spread",
        is_credit=False,
        is_hedge=False,
        concept_blurb="pairs a longer-dated option with a shorter-dated wing for defined debit risk",
        default_exit_triggers=(
            "Take profit at +40%–60% of debit paid",
            "Close whole spread by T-2 trading days before the front-month expiry",
        ),
    ),
    "custom": FamilyMeta(
        family="custom",
        label="Adopted Defined-Risk Option",
        is_credit=False,
        is_hedge=False,
        concept_blurb="inherited broker structure managed under defined-risk exit rules",
        default_exit_triggers=("Close on target/stop or no later than T-2 trading days before expiry",),
    ),
}


def canonical_family(family_or_strategy: str | None) -> str:
    raw = str(family_or_strategy or "").strip().lower()
    if not raw:
        return "custom"
    return LEGACY_TO_FAMILY.get(raw, raw)


def get_family_meta(family_or_strategy: str | None) -> FamilyMeta:
    fam = canonical_family(family_or_strategy)
    if fam in FAMILY_META:
        return FAMILY_META[fam]
    label = fam.replace("_", " ").title() if fam else "Options Structure"
    return FamilyMeta(
        family=fam,
        label=label,
        is_credit="credit" in fam,
        is_hedge="hedge" in fam or "protective" in fam,
        concept_blurb="defined-risk options structure with capped downside",
        default_exit_triggers=(
            "Take profit on target",
            "Cut loss on structure stop or broken thesis",
            "Close no later than T-2 trading days before expiry",
        ),
    )


def normalize_quote_grade(grade: Any) -> str:
    raw = str(grade or "").strip().lower()
    if raw in {"realtime", "delayed", "indicative", "unavailable"}:
        return raw
    return "indicative"


def format_quote_grade_badge(
    grade: Any,
    *,
    quote_age_s: float | None = None,
    broker_name: str | None = None,
) -> str:
    """Format quote grade per R2 & I10/I24 ('delayed quotes' / non-realtime label whenever below realtime)."""
    g = normalize_quote_grade(grade)
    age_note = f" ({quote_age_s:.0f}s old)" if quote_age_s is not None and quote_age_s >= 0 else ""
    brk = resolve_broker_and_mode(broker_name=broker_name)["broker"]
    if g == "realtime":
        return f"🟢 `realtime` — live OPRA quotes{age_note}"
    if g == "unavailable":
        return f"🔴 `unavailable` — option quotes unavailable{age_note} (new option opens paused; check OPRA/index entitlement)"
    if g == "delayed":
        if brk == "ibkr":
            return f"🟡 `delayed` — delayed quotes (IBKR delayed feed{age_note}; new live option opens paused)"
        return f"🟡 `delayed` — delayed quotes (15m ORATS feed{age_note}; 1-lot probation cap)"
    if brk == "ibkr":
        return f"🟡 `indicative` — delayed quotes (IBKR non-realtime feed{age_note}; new live option opens paused)"
    return f"🟡 `indicative` — delayed quotes (Alpaca indicative feed{age_note}; 1-lot probation cap)"


def humanize_idea_source(source: str | None) -> str:
    s = str(source or "").strip().lower()
    mapping = {
        "equity_research": "high-conviction stock research",
        "scheduled": "scheduled research",
        "scan": "scheduled options scan",
        "news": "live breaking-news reaction",
        "orats_scan": "ORATS volatility & skew screen",
        "uw_flow": "Unusual Whales institutional flow + news check",
        "hedge": "portfolio crash-hedge protection",
        "overlay": "existing stock-holding protection",
        "rescan": "intraday thesis follow-up",
        "adopted": "inherited broker position",
    }
    return mapping.get(s, s.replace("_", " ") if s else "scheduled desk scan")


def humanize_option_exit_reason(reason: str | None) -> str:
    r = str(reason or "").strip()
    if not r:
        return "Scheduled rule exit"
    key = r.lower().strip()
    mapping = {
        "profit_target": "Hit profit target — locked in gains",
        "take_profit": "Hit profit target — locked in gains",
        "stop_loss": "Hit loss-cut rule — exited to preserve remaining capital",
        "premium_stop": "Hit loss-cut rule — exited to preserve remaining capital",
        "credit_stop": "Hit 1.5x credit stop-loss — bought spread back before deeper loss",
        "delta_breach": "Short strike delta breached safety limit — exited early",
        "time_exit": "Mandatory T-2 pre-expiry safety exit (avoids expiry-day pin/assignment risk)",
        "time_exit_t2": "Mandatory T-2 pre-expiry safety exit (avoids expiry-day pin/assignment risk)",
        "dte_exit": "Mandatory T-2 pre-expiry safety exit (avoids expiry-day pin/assignment risk)",
        "near_expiry": "Mandatory pre-expiry safety exit (avoids expiry-day pin/assignment risk)",
        "post_event": "Catalyst event passed — closed volatility trade per plan",
        "event_passed": "Catalyst event passed — closed volatility trade per plan",
        "thesis_broken": "Underlying research thesis weakened/reversed — exited immediately",
        "ex_div_risk": "Closed ahead of ex-dividend date to avoid early short-call assignment",
        "benchmark_reclaimed": "Market stress cleared — closed portfolio hedge per plan",
        "protected_lot_closed": "Protected stock position was sold — closed linked put",
        "roll_out": "Closed near-dated structure as part of a planned roll",
        "assignment": "Settled via option assignment",
        "exercise": "Settled via option exercise",
    }
    return mapping.get(key, r)


# Blocked-idea / funnel reason dictionary (Slice H / reporting.md §7 + INTERFACES.md §7/§10)
OPTION_BLOCK_REASON_LABELS: dict[str, str] = {
    "opt_quote_stale": "option quote too old or missing",
    "opt_spread_too_wide": "bid-ask spread too wide (high slippage cost)",
    "wide_leg": "option leg bid-ask spread too wide (high slippage cost)",
    "illiquid": "low option open interest or volume",
    "opt_low_open_interest": "low option open interest or volume",
    "no_expiry": "no liquid expiration in target DTE window",
    "needs_greeks": "live/delayed Greeks unavailable (no local Black-Scholes guessing per R2)",
    "opt_iv_too_high_for_debit": "options overpriced for buying premium (high IV rank)",
    "opt_iv_too_low_for_credit": "option premium too thin to sell credit safely (low IV rank)",
    "reward_risk": "reward-to-risk ratio below family minimum",
    "opt_earnings_blackout": "earnings date falls inside trade window (3% total / 1% issuer cap)",
    "opt_earnings_cap": "3% earnings-spanning risk cap reached",
    "opt_budget_total_cap": "20% total options max-loss budget full",
    "opt_max_open_structures": "20-structure open slot limit full",
    "opt_session_new_risk_cap": "4% daily new-options risk cap reached",
    "opt_session_structure_cap": "daily new-structure count cap reached",
    "opt_issuer_cap": "3% single-issuer options risk cap reached",
    "opt_sector_cap": "6% sector options risk cap reached",
    "opt_expiry_week_cap": "8% single-expiration-week concentration cap reached",
    "opt_assignment_issuer_cap": "25% single-issuer gross assignment funding cap",
    "opt_assignment_total_cap": "40% aggregate gross assignment funding cap",
    "opt_desk_session_brake": "2% single-session options loss brake active today",
    "opt_desk_rolling20_throttle": "4% 20-session options loss throttle (1-lot probation only)",
    "opt_desk_rolling20_pause": "7% 20-session options loss pause (opens paused 5 sessions)",
    "opt_family_paused": "strategy family paused by weekly R6 scorecard",
    "opt_family_disabled": "strategy family not enabled in wave allow-list",
    "opt_probation_cap": "1-lot / 1.0% probation size cap",
    "opt_level_insufficient": "broker options approval level below structure requirement",
    "opt_conviction_floor": "research conviction below minimum floor (8 spreads / 9 singles)",
    "opt_flow_unconfirmed": "unusual options flow had no confirming news or vol edge (R4)",
    "opt_unbounded_payoff": "rejected because payoff was not strictly bounded",
    # Authoritative Slice B RiskVerdict codes
    "desk_assignment_issuer": "25% single-issuer gross assignment funding cap (excludes oversized 1-lot SPY/QQQ short legs)",
    "desk_assignment_total": "40% aggregate gross assignment funding cap (excludes oversized 1-lot SPY/QQQ short legs)",
    "desk_assignment_cash": "cash/margin reservation needed if short option leg were assigned (excludes oversized 1-lot SPY/QQQ short legs)",
    "desk_earnings_total": "3% total earnings-spanning options risk cap reached",
    "desk_earnings_issuer": "1% single-issuer earnings-spanning options risk cap reached",
    "desk_earnings_family": "short-premium structures blocked across earnings (debit/long-premium only per R3)",
    "desk_earnings_ambiguous": "earnings date/timing ambiguous inside option hold window",
    "desk_session_new_risk": "4% daily new-options risk cap reached",
    "desk_session_new_count": "6-structure daily new-open cap reached",
    "desk_session_new_probation": "3-structure daily probation open cap reached",
    "desk_stress_name": "single-name -10% shock stress cap reached",
    "desk_stress_index": "broad market -7% index crash stress cap reached",
    "desk_stress_iv": "volatility spike stress cap reached",
    "account_stress_name": "combined stock+options single-name crash stress limit",
    "account_stress_index": "combined stock+options market crash stress limit",
    "account_stress_maintenance": "projected broker maintenance margin floor under stress",
    "desk_net_delta": "options desk net directional delta limit reached",
    "desk_gross_delta": "options desk gross directional delta limit reached",
    "desk_net_gamma": "options desk net gamma convexity limit reached",
    "desk_gross_gamma": "options desk gross gamma limit reached",
    "desk_net_vega": "options desk net volatility (vega) exposure limit reached",
    "desk_gross_vega": "options desk gross volatility (vega) limit reached",
    "desk_net_theta": "options desk daily time-decay (theta) limit reached",
    "desk_gross_theta": "options desk gross theta limit reached",
    "desk_session_loss": "2% single-session options loss brake active today (exits still run)",
    "desk_rolling_throttle": "4% 20-session rolling options loss throttle (1-lot probation size only)",
    "desk_rolling_pause": "7% 20-session rolling options loss pause (new opens paused 5 sessions)",
    "orats_missing_key": "waiting for ORATS key (non-directional lane skipped; 4 directional lanes active)",
    "orats_disabled": "ORATS feed disabled (non-directional lane skipped; 4 directional lanes active)",
    "orats_surface_unavailable": "ORATS volatility surface unavailable (non-directional lane skipped)",
    "orats_surface_stale": "ORATS volatility surface stale beyond freshness window",
    "orats_earnings_unavailable": "ORATS implied earnings move unavailable",
    "orats_event_stale_or_unmatched": "ORATS catalyst/earnings date unmatched or stale",
    "finnhub_missing_key": "Finnhub earnings calendar key not configured",
    # IBKR live-safety, permissions, selection & I30 concentration gates (no hard-coded cap %s)
    "broker_read_only": "broker connection is in read-only mode (live order writes disabled)",
    "broker is read-only": "broker connection is in read-only mode (live order writes disabled)",
    "ibkr is read-only": "broker connection is in read-only mode (live order writes disabled)",
    "ibkr read-only": "broker connection is in read-only mode (live order writes disabled)",
    "ibkr_read_only": "broker connection is in read-only mode (live order writes disabled)",
    "gateway_marker_stale": "IB Gateway health marker is stale (live order writes paused)",
    "gateway_marker_missing": "IB Gateway health marker file is missing (live order writes paused)",
    "gateway_marker_invalid": "IB Gateway health marker failed integrity check (live order writes paused)",
    "gateway_marker_stop": "IB Gateway operator mode file is set to read-only stop",
    "gateway_marker_unverified": "IB Gateway settings verification marker is unverified (live order writes paused)",
    "ibkr_options_desk_only": "IBKR option orders must route through the V2 options desk",
    "watch_only_position": "existing position was opened outside the bot and is watch-only",
    "convert_cash_to_usd": "settled USD cash insufficient (bot never borrows USD silently against non-USD cash)",
    "broker_margin_evidence_unavailable": "verified settled-USD or broker margin snapshot not yet available",
    "margin_evidence_unavailable": "verified settled-USD or broker margin snapshot not yet available",
    "broker_margin_deficit": "settled USD cash or projected broker margin excess below safety floor",
    "quote_not_realtime": "live OPRA/index option quotes required to open on real money",
    "desk_realtime_required": "live OPRA realtime option quotes required to open",
    "realtime_quotes_required": "live OPRA realtime option quotes required to open",
    "sell_ask_not_fresh": "short-leg option ask was not a fresh (<30s) live OPRA quote at send time",
    "sell_ask_stale": "short-leg option ask was not a fresh (<30s) live OPRA quote at send time",
    "open_ask_missing": "short-leg option ask was not a fresh (<30s) live OPRA quote at send time",
    "a sell leg has no current ask": "short-leg option ask was not a fresh (<30s) live OPRA quote at send time",
    "realtime_leg_expired": "live OPRA option leg quotes aged past the freshness window before send",
    "realtime option leg evidence expired": "live OPRA option leg quotes aged past the freshness window before send",
    "sell_proceeds_exceed_reserve": "short-leg option premium exceeded the certified SEC fee reserve ceiling",
    "sell-leg proceeds exceed the fee reserve horizon": "short-leg option premium exceeded the certified SEC fee reserve ceiling",
    "opra_missing": "missing OPRA / Cboe index streaming market-data subscription",
    "day_trade_reserve": "day-trade brake active (one or zero day trades remaining in 5-day window)",
    "usd_cash_guard": "USD cash guard blocked debit while non-USD cash sits unconverted",
    "friction_gate": "all-in broker commission and bid-ask friction exceeded family cap",
    "ibkr_option_friction": "all-in broker commission and bid-ask friction exceeded family cap",
    "entry_friction": "all-in commission and bid-ask spread friction exceeded cap",
    "fees_unavailable": "dated broker option commission bound unavailable",
    "fee_unknown": "dated broker option commission bound unavailable",
    "broker_fee_unknown": "dated broker option commission bound unavailable",
    "fee_certification_missing": "send-time IBKR option fee certification missing or expired (re-certifies next scan)",
    "fee_certification_stale": "send-time IBKR option fee certification is from an earlier day or route",
    "fee_schedule_unavailable": "dated IBKR option fee schedule not in force for today",
    "fee_bound_changed": "verified IBKR option fee ceiling changed before order send",
    "broker option fee bound unavailable or increased": "verified IBKR option fee ceiling unavailable or increased before send",
    "route_dark": "option exchange route paused after real fill commission exceeded certified ceiling",
    "route_cboe": "CBOE option route paused after real fill commission exceeded certified ceiling",
    "route_smart": "SMART option route paused after real fill commission exceeded certified ceiling",
    "ibkr_route_dark": "option exchange route paused after real fill commission exceeded certified ceiling",
    "fee_overrun": "option exchange route paused after real fill commission exceeded certified ceiling",
    "fee_overrun_latch": "option exchange route paused after real fill commission exceeded certified ceiling",
    "ibkr_fee_overrun_latch": "option exchange route paused after real fill commission exceeded certified ceiling",
    "ibkr_planned_stop_loss": "planned stop-loss (including round-trip commissions) exceeded per-trade stop cap",
    "ibkr_session_tier_unproved": "session equity-tier risk anchor not yet verified",
    "risk_tier_unavailable": "session equity-tier risk anchor unavailable",
    "ibkr_xsp_settlement_or_expiry_unproved": "XSP PM cash-settlement proof or >7 DTE floor not met",
    "xsp_settlement_unverified": "XSP PM cash-settlement contract verification incomplete",
    "ibkr_native_credit_proof_unavailable": "verified IBKR native volatility proof unavailable for index credit",
    "native_authority_required": "verified IBKR native volatility and Greeks authority required",
    "ibkr_physical_delivery_unproved": "short physical-delivery option leg gated until delivery path is proved",
    "ibkr_certified_book_unproved": "open option structure missing certified max-loss proof",
    "ibkr_short_premium_concentration": "short-premium total open risk cap reached",
    "ibkr_xsp_concentration": "XSP total open risk cap reached",
    "ibkr_xsp_slots": "XSP concurrent structure slot limit reached",
    "ibkr_underlying_slots": "already holding an open option structure on this underlying",
    "ibkr_xsp_expiry_week": "XSP single-expiration-week risk cap reached",
    "ibkr_xsp_same_bias": "XSP same-direction short-leg limit reached",
    "ibkr_xsp_delta": "XSP net directional delta notional cap reached",
    "ibkr_xsp_vol_shock": "XSP +10 vol-point shock loss cap reached",
    "ibkr_directional_cluster": "correlated directional cluster loss cap reached",
    "option_permission_waiting": "waiting for IBKR options trading-permission verification",
    "option_permission_pending": "waiting for IBKR options trading-permission verification",
    "permission_pending": "waiting for IBKR options trading-permission verification",
    "waiting for ibkr permission check": "waiting for IBKR options trading-permission verification",
    "option_permission_denied": "IBKR account options trading level does not permit this strategy",
    "option_permission_dark": "IBKR account options trading level does not permit this strategy",
    "ibkr option permission not available for this family": "IBKR account options trading level does not permit this strategy",
    "perm_level_missing": "verified broker options trading permission level below structure requirement",
    # Desk package & selection gates
    "desk_probation_lots": "probation stage caps order size at 1 contract",
    "desk_trade_loss": "per-structure max-loss cap reached",
    "desk_total_loss": "total open options max-loss budget reached",
    "desk_structure_count": "open option structure slot limit reached",
    "max_loss_cap": "per-lot max loss above hard family cap",
    "underlying_role_conflict": "conflicting option role already open on this underlying",
    "family_paused_or_cut": "strategy family paused or cut by weekly R6 scorecard",
    "desk_earnings_window": "upcoming earnings release inside option hold window",
    "desk_earnings_calendar_unknown": "upcoming earnings date unverified for credit structure",
    "desk_issuer_concentration": "single-issuer options risk concentration cap reached",
    "desk_sector_concentration": "sector options risk concentration cap reached",
    "desk_expiry_concentration": "single-expiration-week options risk cap reached",
    "desk_underlying_already_open": "already holding an open option structure on this underlying",
    "desk_quote_grade": "option quote grade below required threshold",
    "desk_option_stress_stale": "option leg quote older than freshness window",
    "desk_option_quote_grade_mismatch": "option quote grade did not match leg quotes",
    "desk_option_quotes_unsynchronized": "multi-leg option quotes unsynchronized across gateway session",
    "desk_dividend_schedule_required": "dividend schedule required before short-call admission",
    "desk_option_book_mismatch": "options desk book out of sync with reconciled broker legs",
    "desk_option_reservation_insufficient": "option cash/margin reservation below required floor",
    "desk_pending_stock_buy_priority": "queued stock buy has capital priority over non-reducing hedge",
    "desk_hedge_stress_benefit": "candidate hedge did not reduce portfolio crash-stress loss",
    "account_beta_delta": "portfolio beta-weighted delta limit reached",
    "nonpositive_projected_equity": "projected post-fee account equity non-positive",
    "condor_universe": "iron condor restricted to approved index/ETF universe",
    "index_only": "strategy restricted to verified cash-settled index",
    "quote_skew": "multi-leg bid/ask quote timestamps skewed",
    "vol_unavailable": "volatility surface inputs unavailable",
    "event_move_unavailable": "historical event-move estimate unavailable",
    "vol_forecast_unavailable": "realized-volatility forecast unavailable",
    "credit_floor": "net credit below minimum family floor",
    "max_debit": "net debit above maximum family cap",
    "net_delta": "structure net delta outside target band",
    "breakeven_beyond_move": "straddle/strangle breakeven wider than expected move",
    "strangle_not_cheaper": "strangle not meaningfully cheaper than straddle",
    "no_shares": "no uncovered 100-share stock lot available",
    "debit_vs_notional": "protective put debit too expensive relative to stock value",
    "view_mismatch": "directional stock thesis conflicted with option setup",
}

_OPTION_BLOCK_PREFIX_LABELS: tuple[tuple[str, str], ...] = (
    ("ibkr_xsp_", "XSP index options risk rule"),
    ("ibkr_", "Interactive Brokers live-safety gate"),
    ("option_permission_", "Interactive Brokers options permission check"),
    ("desk_earnings_", "earnings-window options risk rule"),
    ("desk_session_new_", "daily new-options opening budget"),
    ("desk_stress_", "options desk stress-test limit"),
    ("account_stress_", "combined account crash-stress limit"),
    ("desk_net_", "options desk net Greek exposure cap"),
    ("desk_gross_", "options desk gross Greek exposure cap"),
    ("desk_assignment_", "gross share-assignment funding cap"),
    ("desk_", "options desk risk gate"),
)


def _match_ibkr_option_phrase(text: str) -> str | None:
    """Map compound IBKR option guard/marker/fee/ask phrases into plain English."""
    low = text.lower().strip()
    if "option route is dark after a fee overrun" in low or "fee overrun" in low:
        if "cboe" in low:
            return "CBOE option route paused after real fill commission exceeded certified ceiling"
        if "smart" in low:
            return "SMART option route paused after real fill commission exceeded certified ceiling"
        return "option exchange route paused after real fill commission exceeded certified ceiling"
    if "a sell leg has no current ask" in low:
        return "short-leg option ask was not a fresh (<30s) live OPRA quote at send time"
    if "sell-leg proceeds exceed the fee reserve horizon" in low:
        return "short-leg option premium exceeded the certified SEC fee reserve ceiling"
    if "realtime option leg evidence expired" in low:
        return "live OPRA option leg quotes aged past the freshness window before send"
    if "no fee certification" in low or "fee certification for " in low:
        return "send-time IBKR option fee certification missing or expired (re-certifies next scan)"
    if "fee bound for " in low and "changed" in low:
        return "verified IBKR option fee ceiling changed before order send"
    if (
        "fee schedule is not in force" in low
        or "no ibkr option fee schedule in force" in low
        or "fee inputs unconfirmed" in low
    ):
        return "dated IBKR option fee schedule not in force for today"
    if (
        "fee route or product is unlisted" in low
        or "not proven routable" in low
        or "not proven a us stock/etf option routable" in low
    ):
        return "option exchange route or underlying class not covered by verified IBKR fee schedule"
    if "broker option fee bound unavailable or increased" in low:
        return "verified IBKR option fee ceiling unavailable or increased before send"
    if "waiting for ibkr permission check" in low:
        return "waiting for IBKR options trading-permission verification"
    if "ibkr option permission not available" in low or "ibkr options permission changed" in low:
        return "IBKR account options trading level does not permit this strategy"
    if "ibkr account is not known yet" in low:
        return "waiting for verified IBKR account handshake before option open"
    if "gateway health" in low or "gateway settings no longer verified" in low:
        if "stale" in low:
            return "IB Gateway health marker is stale (live order writes paused)"
        if "missing" in low:
            return "IB Gateway health marker file is missing (live order writes paused)"
        if "operator stop" in low or "'read_only'" in low:
            return "IB Gateway operator mode file is set to read-only stop"
        if "no longer verified" in low or "unverified" in low:
            return "IB Gateway settings verification marker is unverified (live order writes paused)"
        return "IB Gateway health marker failed integrity check (live order writes paused)"
    return None


def humanize_option_block_reason(code: str) -> str:
    raw = str(code or "").strip()
    if not raw:
        return "risk or liquidity filter"
    full_low = raw.lower()
    if full_low in OPTION_BLOCK_REASON_LABELS:
        return OPTION_BLOCK_REASON_LABELS[full_low]
    phrase_lbl = _match_ibkr_option_phrase(raw)
    if phrase_lbl is not None:
        return phrase_lbl
    head, _, sub = raw.partition(":")
    key = head.lower().strip()
    if sub.strip():
        sub_phrase = _match_ibkr_option_phrase(sub.strip())
        if sub_phrase is not None and key in {"open rejected", "reprice refused", "ibkr read-only", "broker_read_only", "ibkr_option_permission"}:
            return sub_phrase
    base = OPTION_BLOCK_REASON_LABELS.get(key)
    if base is None:
        for pref, lbl in _OPTION_BLOCK_PREFIX_LABELS:
            if key.startswith(pref):
                tail = key[len(pref):].replace("_", " ")
                base = f"{lbl} ({tail})" if tail else lbl
                break
    if base:
        if sub.strip():
            clean_sub = _IBKR_ACCOUNT_ID_RE.sub("[IBKR_ACCOUNT_REDACTED]", sub.strip()).replace("_", " ")
            return f"{base} ({clean_sub})"
        return base
    return _IBKR_ACCOUNT_ID_RE.sub("[IBKR_ACCOUNT_REDACTED]", raw.replace("_", " "))


def humanize_option_order_notes(notes: Sequence[str] | None) -> list[str]:
    """Translate Selection / RiskVerdict.option_order_risk.notes into plain English for cards."""
    if not notes:
        return []
    out: list[str] = []
    for n in notes:
        s = str(n or "").strip()
        if not s:
            continue
        low = s.lower()
        if "dividend date unknown" in low or low == "dividend_date_unknown":
            out.append(
                "Dividend date unknown — watching short-call extrinsic value daily to guard against early assignment"
            )
        else:
            out.append(s)
    return out


def _fmt_usd(val: float | None, *, signed: bool = False, decimals: int = 0) -> str:
    if val is None or (isinstance(val, float) and (math.isnan(val) or math.isinf(val))):
        return "N/A"
    if signed:
        sign = "+" if val >= 0 else "-"
        return f"{sign}${abs(val):,.{decimals}f}"
    if val < 0:
        return f"-${abs(val):,.{decimals}f}"
    return f"${val:,.{decimals}f}"


def format_legs_plain(legs: Sequence[Any], qty: int = 1) -> str:
    """Turn a sequence of Leg / LegSpec / dicts into plain English."""
    if not legs:
        return f"{qty} contract structure"
    parts: list[str] = []
    for leg in legs:
        if isinstance(leg, Mapping):
            side = str(leg.get("side", "buy")).lower()
            opt_type = str(leg.get("type", "call")).lower()
            strike = leg.get("strike")
            expiry = leg.get("expiry", "")
            ratio = int(leg.get("ratio", 1) or 1)
        else:
            side = str(getattr(leg, "side", "buy")).lower()
            opt_type = str(getattr(leg, "type", "call")).lower()
            strike = getattr(leg, "strike", None)
            expiry = getattr(leg, "expiry", "")
            ratio = int(getattr(leg, "ratio", 1) or 1)
        verb = "Bought" if side == "buy" else "Sold"
        total_contracts = max(1, qty * ratio)
        strike_str = f"${float(strike):g}" if strike is not None else "?"
        exp_str = f" ({expiry})" if expiry else ""
        parts.append(f"{verb} {total_contracts}x {strike_str} {opt_type}{exp_str}")
    return " + ".join(parts)


# ---------------------------------------------------------------------------
# 1. Plain-Language Trade Lifecycle Cards (Open / Close / Roll / Assignment)
# ---------------------------------------------------------------------------

_UNSCORABLE_REASON_LABELS: dict[str, str] = {
    "missing_quote": "missing leg quote at fill",
    "missing_quote_at_fill": "missing leg quote at fill",
    "stale_quote": "stale leg quote beyond freshness window",
    "crossed_quote": "crossed/inverted leg quote at fill",
    "unproved_fill_slice": "unproved broker fill slice (missing broker timestamp)",
    "missing_broker_time": "missing broker fill timestamp",
    "missing_certified_max_loss": "missing certified max loss denominator",
    "incomplete_fills": "incomplete leg fill reconciliation",
}


def humanize_unscorable_reason(reason: Any) -> str:
    """Turn an R6 live_equiv_reason code or phrase into readable plain English."""
    raw = str(reason or "").strip()
    if not raw:
        return "missing/stale leg quote or unproved broker fill time"
    key = raw.lower().strip()
    if key in _UNSCORABLE_REASON_LABELS:
        return f"{_UNSCORABLE_REASON_LABELS[key]} ({raw})"
    return raw


def format_r10_earnings_cutoff_line(
    earnings_date: Any,
    earnings_cutoff_at: Any,
) -> str | None:
    """Render one additive plain-English R10 line for an earnings-spanning credit vertical.

    Preserves the prior-exchange-regular-close cutoff even for after-hours (AMC) releases,
    and flags ``earnings_date`` with ``earnings_cutoff_at=None`` as an urgent unresolved
    revision requiring immediate pre-print exit.
    """
    has_ed = earnings_date is not None and str(earnings_date).strip() != ""
    has_cut = earnings_cutoff_at is not None and str(earnings_cutoff_at).strip() != ""
    if not has_ed and not has_cut:
        return None

    ed_str = str(earnings_date).strip()[:10] if has_ed else "upcoming print"
    cutoff_dt: datetime | None = None
    if has_cut:
        try:
            parsed = datetime.fromisoformat(str(earnings_cutoff_at).strip().replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            cutoff_dt = parsed
        except ValueError:
            cutoff_dt = None

    if cutoff_dt is not None:
        et_dt = cutoff_dt.astimezone(ET)
        utc_dt = cutoff_dt.astimezone(timezone.utc)
        cutoff_lbl = f"{et_dt.strftime('%Y-%m-%d %H:%M ET')} ({utc_dt.strftime('%Y-%m-%d %H:%M UTC')})"
        return (
            f"📅 **Earnings Overlap (R10):** Expiry spans `{ed_str}` earnings — mandatory exit by "
            f"**prior regular close {cutoff_lbl}** (prior close enforced even for AMC; never held through print)."
        )
    return (
        f"⚠️ **Earnings Overlap (R10 URGENT):** Expiry spans `{ed_str}` earnings and prior regular-close "
        "cutoff is unresolved — mandatory immediate pre-print exit."
    )


def build_option_open_embed(
    *,
    underlying: str,
    family: str | None = None,
    strategy: str | None = None,
    legs_summary: str = "",
    legs: Sequence[Any] = (),
    qty: int = 1,
    net_premium_usd: float | None = None,
    debit_total: float | None = None,
    max_loss: float | None = None,
    max_profit: float | None = None,
    target_profit_usd: float | None = None,
    breakevens: Sequence[float] = (),
    expiry: str | date | None = None,
    exit_triggers: Sequence[str] | None = None,
    quote_grade: str | None = None,
    quote_age_s: float | None = None,
    stage: str | None = "probation",
    conviction: int | None = None,
    reason: str = "",
    origin: str = "SCHEDULED",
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
    config: Any = None,
) -> dict[str, Any]:
    """Build a plain-English Discord embed for an options open (debit or credit)."""
    sym = str(underlying or "?").upper()
    meta = get_family_meta(family or strategy)
    legs_txt = legs_summary.strip() or format_legs_plain(legs, qty=qty)
    live_mode = (is_paper is False) or (
        str(broker_name or "").strip().lower() == "ibkr" and is_paper is not True
    )

    # Signed net cash flow: + = debit paid, - = credit collected
    if net_premium_usd is not None:
        signed_cash = float(net_premium_usd)
    elif debit_total is not None:
        signed_cash = float(debit_total)
    else:
        signed_cash = 0.0

    is_credit = signed_cash < 0 or (signed_cash == 0.0 and meta.is_credit)
    cash_abs = abs(signed_cash)
    cash_field_name = "Cash Collected (Credit)" if is_credit else "Cash Paid (Debit)"
    cash_sentence = (
        f"collected **{_fmt_usd(cash_abs)}** up front"
        if is_credit
        else f"paid **{_fmt_usd(cash_abs)}** cash"
    )

    stage_norm = str(stage or "probation").strip().lower()
    if stage_norm == "probation":
        stage_badge = (
            "Probation (live 1-lot proof size)"
            if live_mode
            else "Probation (1-lot learning size)"
        )
    else:
        stage_badge = f"{stage_norm.title()} stage"
    grade_norm = normalize_quote_grade(quote_grade)
    grade_badge = format_quote_grade_badge(grade_norm, quote_age_s=quote_age_s, broker_name=broker_name)
    if grade_norm == "unavailable":
        delayed_tag = " [quotes unavailable]"
    elif grade_norm in {"delayed", "indicative"}:
        delayed_tag = " [delayed quotes]"
    else:
        delayed_tag = ""

    if max_loss is not None:
        pct_eq = (
            f" ({(float(max_loss) / float(equity_usd)) * 100.0:.2f}% of account)"
            if equity_usd and equity_usd > 0
            else ""
        )
        max_loss_line = f"**{_fmt_usd(float(max_loss))}**{pct_eq}"
        max_loss_field = f"{_fmt_usd(float(max_loss))}{pct_eq}"
    else:
        max_loss_line = "**Unknown — flagged for safety review**"
        max_loss_field = "Unknown (flagged)"

    if target_profit_usd is not None:
        target_str = _fmt_usd(float(target_profit_usd))
    elif max_profit is not None:
        mult = 0.50 if is_credit else 0.70
        target_str = f"~{_fmt_usd(float(max_profit) * mult)} (max {_fmt_usd(float(max_profit))})"
    else:
        target_str = f"~{_fmt_usd(cash_abs * 0.85)} (max uncapped)" if cash_abs > 0 else "Uncapped"

    if breakevens:
        be_str = " / ".join(f"${float(b):,.2f}" for b in breakevens)
        target_str = f"{target_str} • Breakeven {be_str}"

    iv_note = ""
    if iv_pctile is not None:
        pct_v = float(iv_pctile) * 100.0 if float(iv_pctile) <= 1.0 else float(iv_pctile)
        iv_note = (
            f" Option implied volatility is in the {pct_v:.0f}th percentile of its 1-year range."
        )

    why_txt = (reason or f"Setup from {humanize_idea_source(origin)}.").strip()
    triggers = list(exit_triggers) if exit_triggers else list(meta.default_exit_triggers)
    triggers_txt = "\n".join(f"• {t}" for t in triggers[:4])
    r10_line = format_r10_earnings_cutoff_line(earnings_date, earnings_cutoff_at)
    r10_desc = f"\n{r10_line}" if r10_line else ""

    desc = (
        f"Opened a **{meta.label}** on **{sym}** ({qty} lot{'s' if qty != 1 else ''}, {cash_sentence}) "
        f"via {humanize_idea_source(origin)}.{delayed_tag}\n\n"
        f"**Plain English:** This structure {meta.concept_blurb}.\n"
        f"**Why now:** {why_txt}{iv_note}\n"
        f"**Worst-case max loss if completely wrong:** {max_loss_line}{r10_desc}"
    )

    fields: list[dict[str, Any]] = []
    if broker_name is not None or is_paper is not None or read_only:
        bm = resolve_broker_and_mode(broker_name=broker_name, is_paper=is_paper, read_only=read_only)
        fields.append({"name": "Broker & Mode", "value": bm["badge"], "inline": True})
    fields.extend(
        [
            {"name": "Contracts", "value": legs_txt, "inline": False},
            {"name": cash_field_name, "value": _fmt_usd(cash_abs, decimals=0), "inline": True},
            {"name": "Max Possible Loss", "value": max_loss_field, "inline": True},
            {"name": "Target & Breakeven", "value": target_str, "inline": True},
            {"name": "Stage", "value": stage_badge, "inline": True},
        ]
    )
    comm_line = format_broker_commission_line(
        commission_usd, currency=commission_currency, provisional=commissions_provisional
    )
    if comm_line:
        fields.append({"name": "Broker Commissions", "value": comm_line, "inline": True})
    if expiry:
        fields.append({"name": "Expiration", "value": str(expiry), "inline": True})
    if conviction is not None:
        fields.append({"name": "Conviction", "value": f"{conviction}/10", "inline": True})
    fields.append({"name": "What Makes Us Exit", "value": triggers_txt, "inline": False})
    if r10_line:
        fields.append({"name": "Earnings Cutoff (R10)", "value": r10_line, "inline": False})
    note_lines = humanize_option_order_notes(notes)
    if note_lines:
        fields.append({"name": "Risk Notes", "value": "\n".join(f"• {x}" for x in note_lines[:3]), "inline": False})
    fields.append({"name": "Quote Grade", "value": grade_badge, "inline": False})

    return {
        "title": f"🎯 Options Opened — {sym} ({meta.label}){delayed_tag}",
        "description": desc,
        "color": COLOR_OPEN_CREDIT if is_credit else COLOR_OPEN_DEBIT,
        "fields": fields,
    }


def build_option_close_embed(
    *,
    underlying: str,
    family: str | None = None,
    strategy: str | None = None,
    legs_summary: str = "",
    realized_pnl: float | None,
    pnl_live_equiv: float | None = None,
    unscorable_reason: str | None = None,
    max_loss: float | None = None,
    exit_reason: str = "",
    realized_pnl_pct: float | None = None,
    held_days: int | None = None,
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
) -> dict[str, Any]:
    """Build a plain-English Discord embed for an options close, highlighting pnl_live_equiv and R.

    Per R2/R6 (H-01): when ``pnl_live_equiv`` is ``None``, never fall back to raw paper P&L;
    explicitly render ``unscorable: <reason>`` while still running the >1.05x max-loss check.
    On live money (I10/I17), ``pnl_live_equiv`` is actual net realized P&L after real broker commissions.
    """
    sym = str(underlying or "?").upper()
    meta = get_family_meta(family or strategy)
    live_mode = (is_paper is False) or (
        str(broker_name or "").strip().lower() == "ibkr" and is_paper is not True
    )
    is_scored = pnl_live_equiv is not None
    scored_val = float(pnl_live_equiv) if is_scored else None
    raw_val = float(realized_pnl) if realized_pnl is not None else None
    won = (scored_val >= 0.0) if scored_val is not None else ((raw_val or 0.0) >= 0.0)

    r_mult: float | None = None
    breach = False
    if max_loss is not None and float(max_loss) > 0:
        ml = float(max_loss)
        if scored_val is not None:
            r_mult = scored_val / ml
        if (raw_val is not None and raw_val < -R6_MAX_LOSS_BREACH_MULT * ml) or (
            scored_val is not None and scored_val < -R6_MAX_LOSS_BREACH_MULT * ml
        ):
            breach = True

    r_note = (
        f" ({r_mult:+.2f}R)"
        if r_mult is not None
        else (f" ({realized_pnl_pct:+.1%})" if is_scored and realized_pnl_pct is not None else "")
    )
    plain_exit = humanize_option_exit_reason(exit_reason)
    grade_norm = normalize_quote_grade(quote_grade)
    grade_badge = format_quote_grade_badge(grade_norm, broker_name=broker_name)
    if grade_norm == "unavailable":
        delayed_tag = " [quotes unavailable]"
    elif grade_norm in {"delayed", "indicative"}:
        delayed_tag = " [delayed quotes]"
    else:
        delayed_tag = ""
    r10_line = format_r10_earnings_cutoff_line(earnings_date, earnings_cutoff_at)

    breach_line = (
        f"\n🚨 **Model Breach Check:** Loss exceeded 1.05x stated max loss ({_fmt_usd(max_loss)}) — "
        "flagged for certified max-loss audit."
        if breach
        else ""
    )

    fill_kind_lbl = "broker fill" if live_mode else "paper fill"
    if scored_val is not None:
        word = "profit" if scored_val >= 0.0 else "loss"
        pnl_qualifier = "net realized" if live_mode else "live-equivalent"
        desc = (
            f"Closed our **{meta.label}** on **{sym}** for a **{_fmt_usd(abs(scored_val), decimals=2)} "
            f"{pnl_qualifier} {word}**{r_note}.{delayed_tag}\n\n"
            f"**Why we closed it:** {plain_exit}{breach_line}"
        )
        scored_field_val = f"{'✅' if won else '❌'} {_fmt_usd(scored_val, signed=True, decimals=2)}{r_note}"
    else:
        reason_lbl = humanize_unscorable_reason(unscorable_reason)
        raw_clause = (
            f"{_fmt_usd(raw_val, signed=True, decimals=2)} {fill_kind_lbl}"
            if raw_val is not None
            else f"{fill_kind_lbl} pending stock-book settlement"
        )
        desc = (
            f"Closed our **{meta.label}** on **{sym}** (**unscorable: {reason_lbl}**; "
            f"{raw_clause} — excluded from R6 promotion).{delayed_tag}\n\n"
            f"**Why we closed it:** {plain_exit}{breach_line}"
        )
        scored_field_val = f"⚪ unscorable: {reason_lbl}"

    scored_field_name = "Net Realized P&L (Scored)" if live_mode else "Live-Equiv Result (Scored)"
    raw_field_name = "Gross Broker Fill P&L" if live_mode else "Paper Fill Result"
    fields: list[dict[str, Any]] = []
    if broker_name is not None or is_paper is not None or read_only:
        bm = resolve_broker_and_mode(broker_name=broker_name, is_paper=is_paper, read_only=read_only)
        fields.append({"name": "Broker & Mode", "value": bm["badge"], "inline": True})
    fields.extend(
        [
            {"name": "Contracts", "value": legs_summary or meta.label, "inline": False},
            {
                "name": scored_field_name,
                "value": scored_field_val,
                "inline": True,
            },
            {
                "name": raw_field_name,
                "value": _fmt_usd(raw_val, signed=True, decimals=2) if raw_val is not None else "n/a (pending)",
                "inline": True,
            },
            {"name": "Exit Trigger", "value": plain_exit, "inline": False},
        ]
    )
    comm_line = format_broker_commission_line(
        commission_usd, currency=commission_currency, provisional=commissions_provisional
    )
    if comm_line:
        fields.append({"name": "Broker Commissions", "value": comm_line, "inline": False})
    if r10_line:
        fields.append({"name": "Earnings Cutoff (R10)", "value": r10_line, "inline": False})
    if entry_net_ps is not None and exit_net_ps is not None:
        fields.append(
            {
                "name": "Entry → Exit (per sh)",
                "value": f"{_fmt_usd(entry_net_ps, signed=True, decimals=2)} → {_fmt_usd(exit_net_ps, signed=True, decimals=2)}",
                "inline": True,
            }
        )
    if max_loss is not None:
        fields.append({"name": "Original Max Loss", "value": _fmt_usd(float(max_loss), decimals=0), "inline": True})
    if held_days is not None:
        fields.append({"name": "Days Held", "value": str(held_days), "inline": True})
    fields.append({"name": "Quote Grade", "value": grade_badge, "inline": False})

    return {
        "title": f"{'📈' if (won and is_scored) else ('⚪' if not is_scored and not breach else '📉')} Options Closed — {sym} ({meta.label}){delayed_tag}",
        "description": desc,
        "color": COLOR_LOSS if breach or (is_scored and not won) else (COLOR_PROFIT if is_scored else COLOR_BRIEF),
        "fields": fields,
    }


def build_option_roll_embed(
    *,
    underlying: str,
    family: str | None = None,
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
) -> dict[str, Any]:
    """Build a plain-English Discord embed for a 1-order atomic roll or 2-step close-then-open roll."""
    sym = str(underlying or "?").upper()
    meta = get_family_meta(family)
    live_mode = (is_paper is False) or (
        str(broker_name or "").strip().lower() == "ibkr" and is_paper is not True
    )
    fill_lbl = "broker fill" if live_mode else "paper fill"
    fill_short = "fill" if live_mode else "paper"
    grade_norm = normalize_quote_grade(quote_grade)
    grade_badge = format_quote_grade_badge(grade_norm, broker_name=broker_name)
    if grade_norm == "unavailable":
        delayed_tag = " [quotes unavailable]"
    elif grade_norm in {"delayed", "indicative"}:
        delayed_tag = " [delayed quotes]"
    else:
        delayed_tag = ""
    if closed_pnl_live_equiv is not None:
        qual = "net realized" if live_mode else "live-equiv"
        closed_scored_str = f"{_fmt_usd(float(closed_pnl_live_equiv), signed=True, decimals=2)} {qual}"
        closed_field_str = _fmt_usd(float(closed_pnl_live_equiv), signed=True, decimals=2)
    else:
        reason_lbl = humanize_unscorable_reason(closed_unscorable_reason)
        closed_scored_str = f"unscorable: {reason_lbl}"
        closed_field_str = f"⚪ unscorable: {reason_lbl} ({fill_short} {_fmt_usd(float(closed_realized_pnl), signed=True, decimals=2)})"

    comm_line = format_broker_commission_line(
        commission_usd, currency=commission_currency, provisional=commissions_provisional
    )

    if leg_abandoned:
        desc = (
            f"Closed the outgoing **{meta.label}** on **{sym}** ({closed_scored_str}; "
            f"{fill_short} {_fmt_usd(float(closed_realized_pnl), signed=True, decimals=2)}) "
            f"and **stayed flat** because the replacement leg did not clear liquidity/risk checks.{delayed_tag}\n\n"
            f"**Why:** {reason or 'Step 2 replacement did not meet entry filters, so we kept capital safe in cash.'}"
        )
        abandoned_fields: list[dict[str, Any]] = []
        if broker_name is not None or is_paper is not None or read_only:
            bm = resolve_broker_and_mode(broker_name=broker_name, is_paper=is_paper, read_only=read_only)
            abandoned_fields.append({"name": "Broker & Mode", "value": bm["badge"], "inline": True})
        abandoned_fields.extend(
            [
                {"name": "Step 1 Closed", "value": old_legs_summary, "inline": False},
                {"name": "Locked Result", "value": closed_field_str, "inline": True},
                {"name": "Step 2 Status", "value": "Skipped — flat & safe in cash", "inline": True},
            ]
        )
        if comm_line:
            abandoned_fields.append({"name": "Broker Commissions", "value": comm_line, "inline": False})
        abandoned_fields.append({"name": "Quote Grade", "value": grade_badge, "inline": False})
        return {
            "title": f"🔄 Options Roll Stopped Cleanly After Close — {sym}",
            "description": desc,
            "color": COLOR_ROLL,
            "fields": abandoned_fields,
        }

    mode_lbl = "Atomic 1-Order Roll" if atomic else "2-Step Roll (Close Then Re-Open)"
    triggers = list(exit_triggers) if exit_triggers else list(meta.default_exit_triggers)
    triggers_txt = "\n".join(f"• {t}" for t in triggers[:3])
    max_loss_txt = _fmt_usd(new_max_loss, decimals=0) if new_max_loss is not None else "Unknown (flagged)"
    target_txt = _fmt_usd(new_target_profit_usd, decimals=0) if new_target_profit_usd is not None else "Per family rule"
    net_txt = (
        f"{_fmt_usd(abs(new_net_premium_usd), decimals=0)} {'credit' if new_net_premium_usd < 0 else 'debit'}"
        if new_net_premium_usd is not None
        else "—"
    )

    desc = (
        f"Rolled our **{meta.label}** on **{sym}** ({mode_lbl}).{delayed_tag}\n\n"
        f"**Why:** {reason or 'Extended time / adjusted strikes while keeping worst-case loss strictly capped.'}\n"
        f"**Outgoing leg locked:** **{closed_scored_str}** "
        f"({_fmt_usd(closed_realized_pnl, signed=True, decimals=2)} {fill_lbl})\n"
        f"**New worst-case max loss:** **{max_loss_txt}**"
    )
    fields: list[dict[str, Any]] = []
    if broker_name is not None or is_paper is not None or read_only:
        bm = resolve_broker_and_mode(broker_name=broker_name, is_paper=is_paper, read_only=read_only)
        fields.append({"name": "Broker & Mode", "value": bm["badge"], "inline": True})
    fields.extend(
        [
            {"name": "Closed Outgoing Leg", "value": old_legs_summary, "inline": False},
            {"name": "Opened Replacement Leg", "value": new_legs_summary or meta.label, "inline": False},
            {"name": "Locked P&L (Step 1)", "value": closed_field_str, "inline": True},
            {"name": "New Cash Flow", "value": net_txt, "inline": True},
            {"name": "New Max Loss", "value": max_loss_txt, "inline": True},
            {"name": "New Target", "value": target_txt, "inline": True},
        ]
    )
    if comm_line:
        fields.append({"name": "Broker Commissions", "value": comm_line, "inline": False})
    if new_expiry:
        fields.append({"name": "New Expiration", "value": str(new_expiry), "inline": True})
    fields.append({"name": "What Makes Us Exit", "value": triggers_txt, "inline": False})
    note_lines = humanize_option_order_notes(notes)
    if note_lines:
        fields.append({"name": "Risk Notes", "value": "\n".join(f"• {x}" for x in note_lines[:3]), "inline": False})
    fields.append({"name": "Quote Grade", "value": grade_badge, "inline": False})

    return {
        "title": f"🔄 Options Rolled — {sym} ({meta.label}){delayed_tag}",
        "description": desc,
        "color": COLOR_ROLL,
        "fields": fields,
    }


def build_option_assignment_embed(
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
) -> dict[str, Any]:
    """Build a plain-English Critical alert embed for option assignment (OPASN) or exercise (OPEXC)."""
    sym = str(underlying or "?").upper()
    kind_lbl = "Exercise" if str(event_kind).lower().startswith("exerc") else "Assignment"
    abs_sh = abs(int(shares_delta))
    action_verb = "bought" if shares_delta > 0 else "delivered / sold"
    cash_val = (
        float(cash_impact_usd)
        if cash_impact_usd is not None
        else -float(shares_delta) * float(strike)
    )
    basis_txt = f"${float(effective_basis_ps):,.2f}/sh" if effective_basis_ps is not None else f"${float(strike):,.2f}/sh"
    grade_badge = format_quote_grade_badge(quote_grade, broker_name=broker_name)

    if follow_up_action:
        next_step = follow_up_action
    elif shares_delta < 0:
        next_step = (
            "If this created a short stock balance, new entries are locked and the bot will cover the short "
            "at the next market open per R3 safety rules."
        )
    elif stop_price is not None:
        next_step = f"Adopted the {abs_sh} shares with a protective stop at ${float(stop_price):,.2f}."
    else:
        next_step = (
            "Checking portfolio stock caps: will place a protective stop if within limits, or sell cleanly "
            "at the next regular market open."
        )

    max_risk_txt = (
        _fmt_usd(max_loss_after_usd, decimals=0)
        if max_loss_after_usd is not None
        else ("Stop-capped at open" if stop_price is None else _fmt_usd(max(0.0, (strike - stop_price) * abs_sh)))
    )

    desc = (
        f"**Option {kind_lbl} on {sym}:** Our contract `{option_symbol or sym}` settled into shares — "
        f"the account **{action_verb} {abs_sh} shares of {sym} at ${float(strike):,.2f}/sh**.\n\n"
        f"**Plain English:** Option {kind_lbl.lower()} turns the option contract into real stock shares at the strike price.\n"
        f"**Automated Next Step (Exit Trigger):** {next_step}"
    )
    fields: list[dict[str, Any]] = []
    if broker_name is not None or is_paper is not None or read_only:
        bm = resolve_broker_and_mode(broker_name=broker_name, is_paper=is_paper, read_only=read_only)
        fields.append({"name": "Broker & Mode", "value": bm["badge"], "inline": True})
    fields.extend(
        [
            {"name": "Shares Impact", "value": f"{shares_delta:+d} sh {sym} @ ${float(strike):,.2f}", "inline": True},
            {"name": "Cash Impact", "value": _fmt_usd(cash_val, signed=True, decimals=0), "inline": True},
            {"name": "Effective Cost Basis", "value": basis_txt, "inline": True},
            {"name": "Post-Assignment Max Loss / Protection", "value": max_risk_txt, "inline": True},
            {"name": "Target / Plan", "value": next_step, "inline": False},
        ]
    )
    comm_line = format_broker_commission_line(
        commission_usd, currency=commission_currency, provisional=commissions_provisional
    )
    if comm_line:
        fields.append({"name": "Broker Commissions", "value": comm_line, "inline": False})
    fields.append({"name": "Quote Grade", "value": grade_badge, "inline": False})
    return {
        "title": f"⚠️ Option {kind_lbl} — {sym} ({shares_delta:+d} shares)",
        "description": desc,
        "color": COLOR_ASSIGNMENT,
        "fields": fields,
    }


def summarize_card_batch_for_discord(
    cards: Sequence[dict[str, Any]],
    *,
    max_embeds: int = OPTIONS_MAX_EMBEDS_PER_BATCH,
) -> list[dict[str, Any]]:
    """Cap a single Discord trade-batch POST to <=5 embeds, summarizing overflow in embed #5."""
    items = list(cards)
    if len(items) <= max_embeds:
        return [dict(c.get("embed") or c) for c in items]

    ranked = sorted(
        items,
        key=lambda c: float(c.get("max_loss") or 0.0),
        reverse=True,
    )
    keep_n = max(1, max_embeds - 1)
    kept = [dict(c.get("embed") or c) for c in ranked[:keep_n]]
    rest = ranked[keep_n:]

    total_extra_risk = sum(float(c.get("max_loss") or 0.0) for c in rest)
    lines: list[str] = []
    for c in rest[:12]:
        emb = c.get("embed") or c
        title = str(emb.get("title") or c.get("summary") or "Options trade")
        ml = c.get("max_loss")
        ml_note = f" (max loss {_fmt_usd(float(ml))})" if ml is not None else ""
        lines.append(f"• {title}{ml_note}")
    if len(rest) > 12:
        lines.append(f"• …and {len(rest) - 12} more")

    overflow_embed: dict[str, Any] = {
        "title": f"📋 Plus {len(rest)} More Small Options Trade{'s' if len(rest) != 1 else ''}",
        "description": (
            f"Batched {len(rest)} smaller trade card(s) (combined max loss {_fmt_usd(total_extra_risk)}) "
            "to keep Discord readable:\n" + "\n".join(lines)
        ),
        "color": COLOR_BRIEF,
    }
    kept.append(overflow_embed)
    return kept


# ---------------------------------------------------------------------------
# 2. Weekly Per-Family Scorecard & Authoritative R6 Verdict Engine
# ---------------------------------------------------------------------------


def _parse_iso_dt(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _ny_iso_week(raw_ts: Any) -> tuple[int, int]:
    dt = _parse_iso_dt(raw_ts)
    if dt is None:
        return (1970, 1)
    et_dt = dt.astimezone(ET)
    iso = et_dt.isocalendar()
    return (int(iso.year), int(iso.week))


def _is_adopted_row(row: Mapping[str, Any]) -> bool:
    src = str(row.get("idea_source") or row.get("source") or "").strip().lower()
    stage = str(row.get("stage_at_entry") or "").strip().lower()
    fam = str(row.get("family") or "").strip().lower()
    return src in {"adopted", "legacy", "legacy_adopted", "rollback_import"} or stage == "adopted" or fam == "custom"


@dataclass(frozen=True)
class FamilyScorecardRow:
    family: str
    label: str
    is_hedge: bool
    current_stage: str
    closed_trades: int
    scorable_trades: int
    span_days: int
    cluster_weeks: int
    win_rate: float | None
    avg_win_usd: float | None
    avg_loss_usd: float | None
    expectancy_usd: float | None
    expectancy_r: float | None
    window_mean_r: float | None
    lower_bound_r: float | None
    pnl_live_equiv_usd: float
    pnl_paper_raw_usd: float
    max_loss_breach: bool
    breach_structure_ids: tuple[str, ...]
    quote_grade: str
    verdict: str  # PROMOTE | HOLD | CUT | PAUSE
    size_up_allowed: bool
    effective_stage_recommendation: str
    plain_reason: str
    # closed trades with no live-equivalent score (R6): never counted toward a verdict
    unscorable_structure_ids: tuple[str, ...] = ()
    # R6 fill provenance buckets of the scored trades: only "activity" ones count toward
    # PROMOTE; CUT/PAUSE count both
    activity_trades: int = 0
    order_record_trades: int = 0
    # Ordinary R6 performance track computed independently of >1.05x max-loss bug display
    performance_verdict: str = "HOLD"
    performance_stage_recommendation: str = "probation"
    performance_plain_reason: str = ""
    unscorable_reasons: dict[str, int] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "family": self.family,
            "label": self.label,
            "is_hedge": self.is_hedge,
            "current_stage": self.current_stage,
            "closed_trades": self.closed_trades,
            "scorable_trades": self.scorable_trades,
            "unscorable_trades": len(self.unscorable_structure_ids),
            "span_days": self.span_days,
            "cluster_weeks": self.cluster_weeks,
            "win_rate": round(self.win_rate, 4) if self.win_rate is not None else None,
            "avg_win_usd": round(self.avg_win_usd, 2) if self.avg_win_usd is not None else None,
            "avg_loss_usd": round(self.avg_loss_usd, 2) if self.avg_loss_usd is not None else None,
            "expectancy_usd": round(self.expectancy_usd, 2) if self.expectancy_usd is not None else None,
            "expectancy_r": round(self.expectancy_r, 4) if self.expectancy_r is not None else None,
            "window_mean_r": round(self.window_mean_r, 4) if self.window_mean_r is not None else None,
            "lower_bound_r": round(self.lower_bound_r, 4) if self.lower_bound_r is not None else None,
            "pnl_live_equiv_usd": round(self.pnl_live_equiv_usd, 2),
            "pnl_paper_raw_usd": round(self.pnl_paper_raw_usd, 2),
            "max_loss_breach": self.max_loss_breach,
            "breach_structure_ids": list(self.breach_structure_ids),
            "quote_grade": self.quote_grade,
            "verdict": self.verdict,
            "size_up_allowed": self.size_up_allowed,
            "effective_stage_recommendation": self.effective_stage_recommendation,
            "plain_reason": self.plain_reason,
            "performance_verdict": self.performance_verdict,
            "performance_stage_recommendation": self.performance_stage_recommendation,
            "performance_plain_reason": self.performance_plain_reason,
            "unscorable_structure_ids": list(self.unscorable_structure_ids),
            "unscorable_reasons": dict(self.unscorable_reasons),
            "activity_trades": self.activity_trades,
            "order_record_trades": self.order_record_trades,
            "evidence": dict(self.evidence),
        }


def compute_weekly_cluster_lower_bound(
    scorable_items: Sequence[tuple[float, tuple[int, int]]],
) -> tuple[float | None, float | None, int]:
    """Compute (mean_R, one_sided_90_lower_bound_R, cluster_count_G) on <=40 latest scorable closes.

    Implements Slice K's exact cluster-robust formula by NY ISO entry week:
      z_g = sum(R_i - mean_R) per cluster g
      SE = sqrt(G / (G - 1) * sum(z_g^2)) / N
      t_crit = {2: 3.078, 3: 1.886, 4: 1.638, >=5: 1.645}
      LB = mean_R - t_crit * SE
    """
    window = list(scorable_items)[-R6_PROMOTE_WINDOW_CAP:]
    n = len(window)
    if n == 0:
        return (None, None, 0)
    mean_r = sum(r for r, _ in window) / n
    by_week: dict[tuple[int, int], list[float]] = defaultdict(list)
    for r, wk in window:
        by_week[wk].append(r)
    g = len(by_week)
    if g < 2:
        return (mean_r, None, g)
    sum_z2 = 0.0
    for vals in by_week.values():
        z_g = sum(v - mean_r for v in vals)
        sum_z2 += z_g * z_g
    se = math.sqrt((g / (g - 1.0)) * sum_z2) / n
    t_crit = _CLUSTER_T_CRIT.get(g, _CLUSTER_T_CRIT_5PLUS)
    lb = mean_r - t_crit * se
    return (mean_r, lb, g)


def evaluate_family_verdict_r6(
    family: str,
    closed_rows: Sequence[Mapping[str, Any]],
    **kw: Any,
) -> FamilyScorecardRow:
    """R6 verdict for one family (see ``_evaluate_family_verdict_r6``) with the card's
    provenance bucket counts, unscorable reason breakdown, and independent
    ``performance_verdict`` + ``evidence`` metadata."""
    return _evaluate_family_verdict_r6(family, closed_rows, **kw)


def _evaluate_family_verdict_r6(
    family: str,
    closed_rows: Sequence[Mapping[str, Any]],
    *,
    current_stage: str = "probation",
    quote_grade: str = "indicative",
    as_of: datetime | date | None = None,
    hedge_budget_pct_used: float | None = None,
    hedge_stress_reduction_ok: bool = True,
    acknowledged_breach_ids: Collection[str] = (),
    since_closed_at: datetime | str | None = None,
) -> FamilyScorecardRow:
    """Evaluate a single family against authoritative R6 rules on pnl_live_equiv_usd.

    Priority order: PAUSE > CUT > PROMOTE > HOLD.
    PAUSE / CUT count every scored trade; PROMOTE counts only trades whose fills are
    all proved by broker FILL activities (``fill_provenance == "activity"``) -- one
    order-record fallback slice makes the trade non-promotable.
    Hedge families (protective_put, index_put_hedge) are judged on book stress reduction
    and premium budget, NOT standalone expectancy (except >1.05x max-loss bug PAUSE).
    ``performance_verdict`` / ``performance_plain_reason`` are always computed independently
    of >1.05x max-loss bug rows so operator-overridden historical bugs never mask ongoing
    performance PAUSE / CUT / PROMOTE decisions.
    """
    fam = canonical_family(family)
    meta = get_family_meta(fam)
    q_grade = normalize_quote_grade(quote_grade)
    stage_in = str(current_stage or "probation").strip().lower()
    ack_set = {str(x) for x in (acknowledged_breach_ids or ())}
    since_dt = _parse_iso_dt(since_closed_at) if since_closed_at is not None else None

    # Filter non-adopted rows for this family & sort deterministically by (closed_at, structure_id)
    all_fam_rows = [
        r for r in closed_rows
        if canonical_family(r.get("family") or r.get("strategy")) == fam and not _is_adopted_row(r)
    ]
    all_fam_rows.sort(
        key=lambda r: (
            str(r.get("closed_at") or r.get("updated_at") or ""),
            str(r.get("structure_id") or r.get("id") or ""),
        )
    )

    all_breach_ids: list[str] = []
    for r in all_fam_rows:
        sid = str(r.get("structure_id") or r.get("id") or "?")
        raw_pnl = r.get("realised_usd")
        if raw_pnl is None:
            raw_pnl = r.get("realized_pnl", 0.0)
        raw_val = float(raw_pnl or 0.0)
        live_eq = r.get("pnl_live_equiv_usd")
        if live_eq is None:
            live_eq = r.get("pnl_live_equiv")
        ml_raw = r.get("certified_max_loss")
        if ml_raw is None:
            ml_raw = r.get("max_loss_usd")
        if ml_raw is None:
            ml_raw = r.get("max_loss")
        ml = float(ml_raw) if ml_raw is not None and float(ml_raw) > 0 else None
        proved = r.get("fill_provenance") in R6_PROVED_PROVENANCE
        if proved and ml is not None:
            if raw_val < -R6_MAX_LOSS_BREACH_MULT * ml or (
                live_eq is not None and float(live_eq) < -R6_MAX_LOSS_BREACH_MULT * ml
            ):
                all_breach_ids.append(sid)

    if since_dt is not None:
        fam_rows = [
            r for r in all_fam_rows
            if (
                (_parse_iso_dt(r.get("closed_at") or r.get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc))
                > since_dt
            )
        ]
    else:
        fam_rows = all_fam_rows

    total_live_equiv = 0.0
    total_paper_raw = 0.0
    wins: list[float] = []
    losses: list[float] = []
    scorable: list[tuple[float, tuple[int, int], datetime | None, Any, str]] = []
    unscorable_ids: list[str] = []
    unscorable_reasons: dict[str, int] = defaultdict(int)
    act_count = 0
    rec_count = 0
    n_live = 0

    for r in fam_rows:
        sid = str(r.get("structure_id") or r.get("id") or "?")
        raw_pnl = r.get("realised_usd")
        if raw_pnl is None:
            raw_pnl = r.get("realized_pnl", 0.0)
        raw_val = float(raw_pnl or 0.0)

        live_eq = r.get("pnl_live_equiv_usd")
        if live_eq is None:
            live_eq = r.get("pnl_live_equiv")
        total_paper_raw += raw_val
        ml_raw = r.get("certified_max_loss")
        if ml_raw is None:
            ml_raw = r.get("max_loss_usd")
        if ml_raw is None:
            ml_raw = r.get("max_loss")
        ml = float(ml_raw) if ml_raw is not None and float(ml_raw) > 0 else None
        proved = r.get("fill_provenance") in R6_PROVED_PROVENANCE
        if live_eq is None or not proved or ml is None:
            # R6: unscorable (missing quote, unproved fill slice, no certified loss) is
            # listed, never scored with paper P&L.
            unscorable_ids.append(sid)
            reason_code = str(
                r.get("live_equiv_reason")
                or r.get("unscorable_reason")
                or (
                    "unproved_fill_slice"
                    if not proved
                    else ("missing_certified_max_loss" if live_eq is not None else "missing_live_equiv")
                )
            ).strip()
            unscorable_reasons[reason_code] += 1
            continue
        live_val = float(live_eq)
        n_live += 1
        total_live_equiv += live_val
        prov = r.get("fill_provenance")
        if prov == "activity":
            act_count += 1
        elif prov == "order_record":
            rec_count += 1

        if live_val > 0:
            wins.append(live_val)
        elif live_val < 0:
            losses.append(live_val)

        r_mult_col = r.get("r_multiple")
        r_val = float(r_mult_col) if r_mult_col is not None and live_eq is not None else (live_val / ml)
        entry_wk = _ny_iso_week(r.get("opened_at") or r.get("created_at") or r.get("closed_at"))
        close_dt = _parse_iso_dt(r.get("closed_at") or r.get("updated_at"))
        scorable.append((r_val, entry_wk, close_dt, prov, sid))

    n_closed = len(fam_rows)
    n_scorable = len(scorable)
    win_rate = (len(wins) / n_live) if n_live > 0 else None
    avg_win = (sum(wins) / len(wins)) if wins else None
    avg_loss = (sum(losses) / len(losses)) if losses else None
    expectancy_usd = (total_live_equiv / n_live) if n_live > 0 else None
    expectancy_r = (sum(x[0] for x in scorable) / n_scorable) if n_scorable > 0 else None

    # Span in calendar days from first scorable close
    span_days = 0
    if scorable:
        close_dates = [x[2].astimezone(ET).date() for x in scorable if x[2] is not None]
        if close_dates:
            first_d = min(close_dates)
            if isinstance(as_of, datetime):
                ref_d = max(max(close_dates), as_of.astimezone(ET).date())
            elif isinstance(as_of, date):
                ref_d = max(max(close_dates), as_of)
            else:
                ref_d = max(close_dates)
            span_days = max(0, (ref_d - first_d).days)

    win_mean_r, lb_r, g_weeks = compute_weekly_cluster_lower_bound([(x[0], x[1]) for x in scorable])

    # PROMOTE evidence: activity-proved trades only, judged on their own sample
    promo = [x for x in scorable if x[3] == "activity"]
    n_promo = len(promo)
    promo_span = 0
    promo_dates = [x[2].astimezone(ET).date() for x in promo if x[2] is not None]
    if promo_dates:
        first_p = min(promo_dates)
        if isinstance(as_of, datetime):
            ref_p = max(max(promo_dates), as_of.astimezone(ET).date())
        elif isinstance(as_of, date):
            ref_p = max(max(promo_dates), as_of)
        else:
            ref_p = max(promo_dates)
        promo_span = max(0, (ref_p - first_p).days)
    promo_mean_r, promo_lb_r, _ = compute_weekly_cluster_lower_bound([(x[0], x[1]) for x in promo])

    # Ordinary R6 performance evaluation (always computed independently of >1.05x bug display)
    expectancy_pause_triggered = False
    hedge_pause_triggered = False
    cut_triggered = False
    promote_eligible = False
    last_8_mean: float | None = None
    last_15_mean: float | None = None
    trailing_8_ids: list[str] = [x[4] for x in scorable[-R6_PAUSE_MIN_TRADES:]] if n_scorable >= R6_PAUSE_MIN_TRADES else []
    trailing_15_ids: list[str] = [x[4] for x in scorable[-R6_CUT_MIN_TRADES:]] if n_scorable >= R6_CUT_MIN_TRADES else []

    if meta.is_hedge:
        stress_items: list[tuple[float, str]] = []
        promo_benefits: list[float] = []  # activity-proved hedges only
        hedge_promo_dates: list[date] = []  # their close dates: the promotion cohort's span
        unscored = set(unscorable_ids)
        for r in fam_rows:
            sid_h = str(r.get("structure_id") or r.get("id") or "?")
            if sid_h in unscored:
                continue
            sb = r.get("stress_benefit_pct")
            if sb is None and r.get("notes_json"):
                try:
                    nj = json.loads(str(r["notes_json"])) if isinstance(r["notes_json"], str) else r["notes_json"]
                    if isinstance(nj, Mapping):
                        sb = nj.get("stress_benefit_pct")
                except Exception:
                    sb = None
            if sb is not None:
                try:
                    val_sb = float(sb)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(val_sb):
                    continue
                norm_sb = val_sb / 100.0 if abs(val_sb) > 1.5 else val_sb
                stress_items.append((norm_sb, sid_h))
                if r.get("fill_provenance") == "activity":
                    promo_benefits.append(norm_sb)
                    cd = _parse_iso_dt(r.get("closed_at") or r.get("updated_at"))
                    if cd is not None:
                        hedge_promo_dates.append(cd.astimezone(ET).date())

        stress_benefits = [v for v, _ in stress_items]
        if len(stress_items) >= R6_PAUSE_MIN_TRADES:
            trailing_8_ids = [sid_h for _, sid_h in stress_items[-R6_PAUSE_MIN_TRADES:]]
        if len(stress_items) >= R6_CUT_MIN_TRADES:
            trailing_15_ids = [sid_h for _, sid_h in stress_items[-R6_CUT_MIN_TRADES:]]

        hedge_span = 0
        if hedge_promo_dates:
            ref_h = max(hedge_promo_dates)
            if isinstance(as_of, datetime):
                ref_h = max(ref_h, as_of.astimezone(ET).date())
            elif isinstance(as_of, date):
                ref_h = max(ref_h, as_of)
            hedge_span = max(0, (ref_h - min(hedge_promo_dates)).days)

        def _median(vals: Sequence[float]) -> float:
            s = sorted(vals)
            m = len(s) // 2
            return s[m] if len(s) % 2 == 1 else 0.5 * (s[m - 1] + s[m])

        over_budget = (
            hedge_budget_pct_used is not None and float(hedge_budget_pct_used) > R3_HEDGE_30D_BUDGET_PCT
        )
        perf_size_up_ok = False
        if not hedge_stress_reduction_ok or over_budget:
            hedge_pause_triggered = True
            perf_verdict = "PAUSE"
            perf_rec_stage = "paused"
            perf_reason = (
                f"30-day hedge spend ({hedge_budget_pct_used:.2f}% of equity) exceeded {R3_HEDGE_30D_BUDGET_PCT:.2f}% cap — "
                "new hedges paused."
                if over_budget
                else "Hedge failed portfolio crash-stress reduction check — paused pending review."
            )
        elif len(stress_benefits) >= R6_PAUSE_MIN_TRADES and _median(stress_benefits[-R6_PAUSE_MIN_TRADES:]) <= 0.0:
            hedge_pause_triggered = True
            med8 = _median(stress_benefits[-R6_PAUSE_MIN_TRADES:])
            perf_verdict = "PAUSE"
            perf_rec_stage = "paused"
            perf_reason = f"Last {R6_PAUSE_MIN_TRADES} hedges had {med8:.1%} median crash-stress reduction (≤ 0%) — paused."
        elif len(stress_benefits) >= R6_CUT_MIN_TRADES and _median(stress_benefits[-R6_CUT_MIN_TRADES:]) < 0.10:
            cut_triggered = True
            med15 = _median(stress_benefits[-R6_CUT_MIN_TRADES:])
            perf_verdict = "CUT"
            perf_rec_stage = "probation"
            perf_reason = f"Last {R6_CUT_MIN_TRADES} hedges had {med15:.1%} median crash-stress reduction (< 10%) — cut to 1-lot probation."
        elif (
            len(promo_benefits) >= R6_PROMOTE_MIN_TRADES
            and hedge_span >= R6_PROMOTE_MIN_DAYS
            and _median(promo_benefits[-R6_PROMOTE_WINDOW_CAP:]) >= 0.10
        ):
            promote_eligible = True
            med_all = _median(promo_benefits[-R6_PROMOTE_WINDOW_CAP:])
            perf_verdict = "PROMOTE"
            perf_size_up_ok = q_grade == "realtime"
            perf_rec_stage = "active" if perf_size_up_ok else "probation"
            perf_reason = (
                f"Hedge passed R6 ({len(promo_benefits)} broker-proved closes over {hedge_span}d, {med_all:.1%} median stress reduction ≥ 10%, within budget)."
                if perf_size_up_ok
                else (
                    f"Hedge passed R6 ({med_all:.1%} median stress reduction ≥ 10%). "
                    "Ready to size up on real-time quotes; still one contract on delayed quotes."
                )
            )
        else:
            perf_verdict = "HOLD"
            perf_rec_stage = stage_in
            budget_note = (
                f"{hedge_budget_pct_used:.2f}%/{R3_HEDGE_30D_BUDGET_PCT:.2f}% 30d budget used"
                if hedge_budget_pct_used is not None
                else "within crash-insurance budget"
            )
            perf_reason = f"Judged on portfolio crash protection & premium budget ({budget_note}), not standalone R."
    else:
        if n_scorable >= R6_PAUSE_MIN_TRADES:
            last_8_mean = sum(x[0] for x in scorable[-R6_PAUSE_MIN_TRADES:]) / R6_PAUSE_MIN_TRADES
        if n_scorable >= R6_CUT_MIN_TRADES:
            last_15_mean = sum(x[0] for x in scorable[-R6_CUT_MIN_TRADES:]) / R6_CUT_MIN_TRADES

        perf_size_up_ok = False
        if last_8_mean is not None and last_8_mean <= R6_PAUSE_MEAN_R:
            expectancy_pause_triggered = True
            perf_verdict = "PAUSE"
            perf_rec_stage = "paused"
            perf_reason = (
                f"Last {R6_PAUSE_MIN_TRADES} trades averaged {last_8_mean:+.2f}R on live-equiv P&L "
                f"(below {R6_PAUSE_MEAN_R:+.2f}R floor) — new opens paused for 5 full trading sessions, then 1-lot probation."
            )
        elif last_15_mean is not None and last_15_mean < 0.0:
            cut_triggered = True
            perf_verdict = "CUT"
            perf_rec_stage = "probation"
            perf_reason = (
                f"Last {R6_CUT_MIN_TRADES} trades averaged {last_15_mean:+.2f}R (< 0R) on live-equiv P&L — "
                "cut back to 1-lot probation size."
            )
        elif (
            n_promo >= R6_PROMOTE_MIN_TRADES
            and promo_span >= R6_PROMOTE_MIN_DAYS
            and promo_mean_r is not None
            and promo_mean_r >= R6_PROMOTE_MIN_MEAN_R
            and promo_lb_r is not None
            and promo_lb_r > 0.0
        ):
            promote_eligible = True
            perf_size_up_ok = q_grade == "realtime"
            perf_verdict = "PROMOTE"
            perf_rec_stage = "active" if perf_size_up_ok else "probation"
            perf_reason = (
                f"Passed R6 promotion ({n_promo} broker-proved trades over {promo_span}d, {promo_mean_r:+.2f}R mean, "
                f"{promo_lb_r:+.2f}R cluster lower bound > 0) — recommendation eligible for active 1%–2% sizing."
                if perf_size_up_ok
                else (
                    f"Passed R6 statistical edge ({n_promo} broker-proved trades over {promo_span}d, "
                    f"{promo_mean_r:+.2f}R mean, {promo_lb_r:+.2f}R lower bound > 0). "
                    "Ready to size up on real-time quotes; still one contract on delayed quotes (recommendation only)."
                )
            )
        else:
            perf_verdict = "HOLD"
            perf_rec_stage = stage_in
            if n_scorable == 0 and unscorable_ids:
                top_ur = ", ".join(f"{k}×{v}" for k, v in sorted(unscorable_reasons.items()))
                perf_reason = (
                    f"{len(unscorable_ids)} closed trade(s), 0 scorable (unscorable: {top_ur}) — "
                    "staying on 1-lot probation; raw paper fills are never scored."
                )
            elif n_scorable == 0:
                perf_reason = "No closed trades yet — staying on 1-lot probation while sample builds."
            elif n_scorable < R6_PROMOTE_MIN_TRADES or span_days < R6_PROMOTE_MIN_DAYS:
                perf_reason = (
                    f"Learning sample ({n_scorable}/{R6_PROMOTE_MIN_TRADES} trades, {span_days}/{R6_PROMOTE_MIN_DAYS} days, "
                    f"{(expectancy_r or 0.0):+.2f}R live-equiv) — holding 1-lot probation."
                )
            elif n_promo < R6_PROMOTE_MIN_TRADES or promo_span < R6_PROMOTE_MIN_DAYS:
                perf_reason = (
                    f"Scored sample positive ({n_scorable} trades, {(win_mean_r or 0.0):+.2f}R), but promotion requires "
                    f"≥{R6_PROMOTE_MIN_TRADES} broker-activity-proved trades over ≥{R6_PROMOTE_MIN_DAYS}d "
                    f"(have {n_promo} activity-proved over {promo_span}d; order-record fills count toward CUT/PAUSE only)."
                )
            else:
                lb_txt = f"{promo_lb_r:+.2f}R" if promo_lb_r is not None else "N/A (<2 entry weeks)"
                perf_reason = (
                    f"Sample complete ({n_promo} activity-proved trades, {(promo_mean_r or 0.0):+.2f}R mean, lower bound {lb_txt}) "
                    "— positive edge not yet clear enough to promote; holding current stage."
                )

    unack_breach_ids = [sid for sid in all_breach_ids if sid not in ack_set]
    ack_breach_list = [sid for sid in all_breach_ids if sid in ack_set]
    has_breach = len(unack_breach_ids) > 0

    evidence: dict[str, Any] = {
        "rule_version": "r6_live_equiv_v2",
        "recent_sample_ids": [x[4] for x in scorable[-R6_PROMOTE_WINDOW_CAP:]],
        "activity_sample_ids": [x[4] for x in promo[-R6_PROMOTE_WINDOW_CAP:]],
        "trailing_8_ids": trailing_8_ids,
        "trailing_15_ids": trailing_15_ids,
        "closed_trades": n_closed,
        "scorable_trades": n_scorable,
        "activity_trades": act_count,
        "order_record_trades": rec_count,
        "unscorable_trades": len(unscorable_ids),
        "unscorable_reasons": dict(unscorable_reasons),
        "breach_structure_ids": list(unack_breach_ids),
        "acknowledged_breach_ids": ack_breach_list,
        "window_mean_r": round(win_mean_r, 4) if win_mean_r is not None else None,
        "lower_bound_r": round(lb_r, 4) if lb_r is not None else None,
        "trailing_8_mean_r": round(last_8_mean, 4) if last_8_mean is not None else None,
        "trailing_15_mean_r": round(last_15_mean, 4) if last_15_mean is not None else None,
        "promo_mean_r": round(promo_mean_r, 4) if promo_mean_r is not None else None,
        "promo_lower_bound_r": round(promo_lb_r, 4) if promo_lb_r is not None else None,
        "promo_span_days": promo_span,
        "cluster_weeks": g_weeks,
        "span_days": span_days,
        "expectancy_pause_triggered": expectancy_pause_triggered,
        "hedge_pause_triggered": hedge_pause_triggered,
        "cut_triggered": cut_triggered,
        "promote_eligible": promote_eligible,
        "pause_cooldown_sessions": 5 if (expectancy_pause_triggered or hedge_pause_triggered) else None,
    }

    if has_breach:
        final_verdict = "PAUSE"
        final_size_up = False
        final_stage = "paused"
        final_reason = (
            f"PAUSED (BUG CHECK — indefinite until explicit operator override): Trade(s) {', '.join(unack_breach_ids)} "
            "lost more than 1.05x certified max loss — owner alerted; family frozen until payoff/execution audit completes."
        )
    else:
        final_verdict = perf_verdict
        final_size_up = perf_size_up_ok
        final_stage = perf_rec_stage
        final_reason = perf_reason

    return FamilyScorecardRow(
        family=fam,
        unscorable_structure_ids=tuple(unscorable_ids),
        activity_trades=act_count,
        order_record_trades=rec_count,
        label=meta.label,
        is_hedge=meta.is_hedge,
        current_stage=stage_in,
        closed_trades=n_closed,
        scorable_trades=n_scorable,
        span_days=span_days,
        cluster_weeks=g_weeks,
        win_rate=win_rate,
        avg_win_usd=avg_win,
        avg_loss_usd=avg_loss,
        expectancy_usd=expectancy_usd,
        expectancy_r=expectancy_r,
        window_mean_r=win_mean_r,
        lower_bound_r=lb_r,
        pnl_live_equiv_usd=total_live_equiv,
        pnl_paper_raw_usd=total_paper_raw,
        max_loss_breach=has_breach,
        breach_structure_ids=tuple(unack_breach_ids),
        quote_grade=q_grade,
        verdict=final_verdict,
        size_up_allowed=final_size_up,
        effective_stage_recommendation=final_stage,
        plain_reason=final_reason,
        performance_verdict=perf_verdict,
        performance_stage_recommendation=perf_rec_stage,
        performance_plain_reason=perf_reason,
        unscorable_reasons=dict(unscorable_reasons),
        evidence=evidence,
    )


# ---------------------------------------------------------------------------
# 3. Options Data-Health Rows & Day-One Lane Coverage (ORATS, UW, Quote Grade)
# ---------------------------------------------------------------------------

DIRECTIONAL_WAVE_1_FAMILIES: tuple[str, ...] = (
    "long_call",
    "long_put",
    "call_debit_spread",
    "put_debit_spread",
)

NON_DIRECTIONAL_WAVE_1_FAMILIES: tuple[str, ...] = (
    "put_credit_spread",
    "call_credit_spread",
    "iron_condor",
    "long_straddle",
    "long_strangle",
    "protective_put",
    "index_put_hedge",
)

OPTIONS_HEALTH_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("alpaca", "options_quotes", "Options Quote Grade (Alpaca/OPRA)", "prices & bid/ask execution ladder"),
    ("orats", "quotes_greeks", "ORATS Quotes & Greeks", "option deltas, IV & credit-spread selection"),
    ("orats", "vol_surface", "ORATS Volatility Surface", "1-year IV rank, skew & earnings move"),
    ("orats", "eod_history", "ORATS Historical EOD", "offline replay & calibration"),
    ("unusual_whales", "flow", "Unusual Whales Options Flow", "unusual institutional sweeps (context only)"),
    ("unusual_whales", "market_positioning", "Unusual Whales Market Tide", "broad market put/call positioning"),
    ("unusual_whales", "darkpool", "Unusual Whales Dark Pool", "block print context"),
)


def _read_health_map(health_registry: Any | None) -> dict[tuple[str, str], dict[str, Any]]:
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    if health_registry is None:
        return by_key
    try:
        raw_rows: list[dict[str, Any]] = []
        if hasattr(health_registry, "summary_rows"):
            raw_rows = list(health_registry.summary_rows() or [])
        elif hasattr(health_registry, "get_input_health"):
            statuses = health_registry.get_input_health() or {}
            raw_rows = [
                st.to_dict() if hasattr(st, "to_dict") else dict(st)
                for st in statuses.values()
            ]
        for r in raw_rows:
            p = str(r.get("provider") or "").strip().lower()
            c = str(r.get("capability") or "").strip().lower()
            if p and c:
                by_key[(p, c)] = dict(r)
    except Exception as exc:
        logger.warning("Could not read options health rows (%s)", type(exc).__name__)
    return by_key


def classify_vendor_health_reason(row: Mapping[str, Any] | None) -> str:
    """Classify a vendor health row into healthy | missing_key | rejected | unexpected_shape | degraded."""
    if row is None:
        return "missing_key"
    state = str(row.get("state") or "unknown").strip().lower()
    latched = str(row.get("latched_reason") or "").strip().lower()
    err = str(row.get("last_error_summary") or "").strip().lower()
    status_code = row.get("last_status_code")

    if state in {"healthy", "ok"}:
        return "healthy"
    if state == "degraded" and str(row.get("tier") or "").strip().lower() == "live_derived":
        return "healthy"
    if latched == "missing_key" or state in {"absent", "disabled"}:
        return "missing_key"
    if any(tok in err for tok in ("missing_key", "not configured", "unconfigured", "orats disabled", "disabled")):
        return "missing_key"
    if (
        latched == "rejected_key"
        or state == "plan_blocked"
        or status_code in {401, 402, 403}
        or any(tok in err for tok in ("unauthorized", "rejected", "forbidden", "invalid key", "invalid token", "http 401", "http 403"))
    ):
        return "rejected"
    if (
        latched == "unexpected_shape"
        or any(tok in err for tok in ("unexpected", "shape", "schema", "malformed", "parse", "invalid json", "missing field", "payload"))
    ):
        return "unexpected_shape"
    if state == "unknown" and not err:
        return "missing_key"
    return "degraded"


def _detect_options_health_broker(
    by_key: Mapping[tuple[str, str], Mapping[str, Any]],
    broker_name: str | None = None,
) -> str:
    if broker_name and str(broker_name).strip():
        return str(broker_name).strip().lower()
    if any(p == "ibkr" for p, _ in by_key):
        return "ibkr"
    return "alpaca"


def format_options_lane_coverage_summary(
    health_registry: Any | None,
    *,
    blocked_counts: Mapping[str, int] | None = None,
    broker_name: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Summarize active directional lanes vs volatility/non-directional lanes in plain words."""
    by_key = _read_health_map(health_registry)
    active_broker = _detect_options_health_broker(by_key, broker_name)
    ibkr_vol_row = by_key.get(("ibkr", "vol_history")) or by_key.get(("ibkr", "vol_surface"))
    orats_candidates = [
        by_key[k]
        for k in (
            ("orats", "options_data"),
            ("orats", "vol_surface"),
            ("orats", "quotes_greeks"),
            ("orats", "tier"),
        )
        if k in by_key
    ]
    b_map = {str(k).lower(): int(v or 0) for k, v in (blocked_counts or {}).items()}
    orats_row: dict[str, Any] | None = None
    ibkr_vol_healthy = (
        ibkr_vol_row is not None and classify_vendor_health_reason(ibkr_vol_row) == "healthy"
    )

    if ibkr_vol_healthy:
        reason_code = "healthy"
    elif orats_candidates:
        priority = {"rejected": 4, "unexpected_shape": 3, "missing_key": 2, "degraded": 1, "healthy": 0}
        ranked = sorted(
            ((classify_vendor_health_reason(r), r) for r in orats_candidates),
            key=lambda pair: -priority.get(pair[0], 1),
        )
        reason_code, orats_row = ranked[0]
    elif b_map.get("orats_missing_key", 0) > 0:
        reason_code = "missing_key"
    else:
        reason_code = "missing_key"

    dir_labels = [get_family_meta(f).label for f in DIRECTIONAL_WAVE_1_FAMILIES]
    nondir_labels = [get_family_meta(f).label for f in NON_DIRECTIONAL_WAVE_1_FAMILIES]

    if reason_code == "healthy":
        nondir_status_short = "active"
        nondir_plain = (
            "active (IBKR IV/HV volatility feed & OPRA Greeks healthy)"
            if ibkr_vol_healthy
            else "active (ORATS volatility surface & Greeks healthy)"
        )
    elif reason_code == "missing_key":
        if active_broker == "ibkr":
            nondir_status_short = "waiting for IBKR IV/HV snapshot (no ORATS key)"
            nondir_plain = "waiting for IBKR IV/HV volatility snapshot (ORATS key not configured)"
        else:
            nondir_status_short = "waiting for ORATS key"
            nondir_plain = "waiting for ORATS key"
    elif reason_code == "rejected":
        code = (orats_row or {}).get("last_status_code") or 401
        nondir_status_short = "paused (ORATS key/plan rejected)"
        nondir_plain = f"paused — ORATS API key or plan rejected (HTTP {code})"
    elif reason_code == "unexpected_shape":
        nondir_status_short = "paused (ORATS unexpected response shape)"
        nondir_plain = "paused — ORATS returned an unexpected payload shape"
    else:
        err_s = str((orats_row or {}).get("last_error_summary") or "ORATS feed degraded").strip()[:90]
        nondir_status_short = "paused (ORATS feed degraded)"
        nondir_plain = f"paused — {err_s}"

    if reason_code == "healthy":
        text_out = (
            f"• **Directional Lanes (4 active):** {', '.join(dir_labels)}\n"
            f"• **Non-Directional / Volatility & Hedge Lanes (7 active):** {', '.join(nondir_labels)}"
        )
    else:
        per_lane_str = " • ".join(f"{lbl}: {nondir_status_short}" for lbl in nondir_labels)
        text_out = (
            f"• **Directional Lanes (4 active):** {', '.join(dir_labels)}\n"
            f"• **Non-Directional Lanes (7 — {nondir_plain}):** {per_lane_str}"
        )

    info: dict[str, Any] = {
        "directional_active_count": len(DIRECTIONAL_WAVE_1_FAMILIES),
        "directional_lanes": {f: "active" for f in DIRECTIONAL_WAVE_1_FAMILIES},
        "non_directional_count": len(NON_DIRECTIONAL_WAVE_1_FAMILIES),
        "non_directional_reason_code": reason_code,
        "non_directional_status": nondir_status_short,
        "non_directional_lanes": {f: nondir_status_short for f in NON_DIRECTIONAL_WAVE_1_FAMILIES},
    }
    return (text_out, info)


def format_options_data_health_rows(
    health_registry: Any | None,
    *,
    default_quote_grade: str | None = None,
    broker_name: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Build plain-English health rows for Quote Grade, IBKR IV/HV (when on IBKR), ORATS, and Unusual Whales."""
    by_key = _read_health_map(health_registry)
    active_broker = _detect_options_health_broker(by_key, broker_name)
    ibkr_vol_row = by_key.get(("ibkr", "vol_history")) or by_key.get(("ibkr", "vol_surface"))
    ibkr_vol_healthy = (
        ibkr_vol_row is not None and classify_vendor_health_reason(ibkr_vol_row) == "healthy"
    )

    icon_map = {
        "healthy": "✅",
        "ok": "✅",
        "degraded": "⚠️",
        "stale": "⚠️",
        "plan_blocked": "🔒",
        "unhealthy": "🚨",
        "dead": "🚨",
        "disabled": "⏸️",
        "absent": "⏸️",
        "unknown": "•",
    }

    lines: list[str] = []
    structured: list[dict[str, Any]] = []

    specs: list[tuple[str, str, str, str]] = []
    for prov, cap, label, role_desc in OPTIONS_HEALTH_SPECS:
        if prov == "alpaca" and cap == "options_quotes" and active_broker == "ibkr":
            specs.append(("ibkr", "options_quotes", "Options Quote Grade (IBKR/OPRA)", role_desc))
            if ibkr_vol_row is not None:
                specs.append(
                    (
                        "ibkr",
                        "vol_history",
                        "IBKR Implied & Historical Volatility",
                        "1-year IV percentile & HV20/HV60 volatility lanes (I6)",
                    )
                )
        else:
            specs.append((prov, cap, label, role_desc))

    for prov, cap, label, _role_desc in specs:
        row = by_key.get((prov, cap))
        if row is None and prov == "ibkr" and cap == "vol_history":
            row = ibkr_vol_row
        if row is None and prov == "orats":
            parent = by_key.get(("orats", "options_data")) or by_key.get(("orats", "tier"))
            if parent is not None:
                row = dict(parent)
                row["capability"] = cap
        elif row is None and prov == "unusual_whales":
            parent = by_key.get(("unusual_whales", "flow")) or by_key.get(("unusual_whales", "options_flow"))
            if parent is not None and classify_vendor_health_reason(parent) in {"missing_key", "rejected", "unexpected_shape"}:
                row = dict(parent)
                row["capability"] = cap

        if row is None and cap == "options_quotes" and prov in {"alpaca", "ibkr"}:
            g = normalize_quote_grade(default_quote_grade)
            badge = format_quote_grade_badge(g, broker_name=active_broker)
            req_live = active_broker == "ibkr"
            lines.append(f"• **{label}**: {badge}")
            structured.append(
                {
                    "provider": prov,
                    "capability": cap,
                    "label": label,
                    "state": "healthy" if g == "realtime" else ("unhealthy" if g == "unavailable" else "degraded"),
                    "quote_grade": g,
                    "required_for_trading": req_live,
                }
            )
            continue

        if row is None:
            if prov == "orats" and active_broker == "ibkr" and ibkr_vol_healthy:
                wait_lbl = "missing_key — optional on IBKR (IBKR IV/HV volatility feed active per I6)"
            elif prov == "orats":
                wait_lbl = "missing_key — waiting for ORATS key (4 directional lanes active)"
            else:
                wait_lbl = "missing_key — waiting for Unusual Whales key (context only; trading unaffected)"
            lines.append(f"⏸️ **{label}**: {wait_lbl}")
            structured.append(
                {
                    "provider": prov,
                    "capability": cap,
                    "label": label,
                    "state": "absent",
                    "reason_code": "missing_key",
                    "plain_reason": wait_lbl,
                    "required_for_trading": False,
                }
            )
            continue

        state = str(row.get("state") or "unknown").lower()
        icon = icon_map.get(state, "•")
        q_grade = row.get("quote_grade") or (default_quote_grade if prov in {"alpaca", "ibkr"} and cap == "options_quotes" else None)
        tier = row.get("tier")
        q_age = row.get("quote_age_sec")
        q_used = row.get("quota_used")
        q_limit = row.get("quota_limit")
        err = str(row.get("last_error_summary") or "").strip()

        vendor_reason = classify_vendor_health_reason(row) if prov in {"orats", "unusual_whales"} else None
        plain_reason_txt: str | None = None

        if prov in {"orats", "unusual_whales"} and vendor_reason == "missing_key":
            if prov == "orats" and active_broker == "ibkr" and ibkr_vol_healthy:
                plain_reason_txt = "missing_key — optional on IBKR (IBKR IV/HV volatility feed active per I6)"
            elif prov == "orats":
                plain_reason_txt = "missing_key — waiting for ORATS key (4 directional lanes active)"
            else:
                plain_reason_txt = "missing_key — waiting for Unusual Whales key (context only; trading unaffected)"
            lines.append(f"⏸️ **{label}**: {plain_reason_txt}")
        elif prov in {"orats", "unusual_whales"} and vendor_reason == "rejected":
            code = row.get("last_status_code") or (403 if state == "plan_blocked" else 401)
            if state == "plan_blocked" or code in {402, 403}:
                plain_reason_txt = f"rejected_key — endpoint not in current subscription plan (HTTP {code}; suppressed 24h)"
            else:
                plain_reason_txt = f"rejected_key — credential rejected (HTTP {code}; non-directional lanes paused)"
            lines.append(f"🔒 **{label}**: {plain_reason_txt}")
        elif prov in {"orats", "unusual_whales"} and vendor_reason == "unexpected_shape":
            from stock_agent.alerts import redact_secrets_in_text

            safe_err = redact_secrets_in_text(err)[:60] if err else ""
            err_tail = f" ({safe_err})" if safe_err else ""
            plain_reason_txt = f"unexpected_shape — payload failed validation{err_tail}; lane paused"
            lines.append(f"⚠️ **{label}**: {plain_reason_txt}")
        else:
            extras: list[str] = []
            if tier:
                extras.append(f"tier `{tier}`")
            if q_grade:
                extras.append(format_quote_grade_badge(q_grade, quote_age_s=q_age, broker_name=active_broker))
            elif q_age is not None:
                extras.append(f"quote age {float(q_age):.0f}s")
            if q_used is not None and q_limit and int(q_limit) > 0:
                pct = (float(q_used) / float(q_limit)) * 100.0
                warn = " ⚠️ near daily cap" if pct >= 80.0 else ""
                extras.append(f"quota {int(q_used):,}/{int(q_limit):,} ({pct:.1f}%){warn}")
            if state == "plan_blocked":
                code = row.get("last_status_code") or 403
                extras.append(f"endpoint not in current subscription plan (HTTP {code}; suppressed 24h)")
            elif state == "disabled":
                extras.append("disabled — key not configured (stock trading unaffected)")
            elif err and state in {"degraded", "stale", "unhealthy", "dead"}:
                extras.append(err[:90])

            detail_str = " — " + "; ".join(extras) if extras else ""
            lines.append(f"{icon} **{label}**: {state}{detail_str}")

        merged = dict(row)
        merged["label"] = label
        if vendor_reason is not None:
            merged["reason_code"] = vendor_reason
        if plain_reason_txt is not None:
            merged["plain_reason"] = plain_reason_txt
        if q_grade:
            merged["quote_grade"] = normalize_quote_grade(q_grade)
        structured.append(merged)

    return ("\n".join(lines), structured)


# ---------------------------------------------------------------------------
# 4. SQLite / Ledger Readers for Slice D Schema (with graceful fallback)
# ---------------------------------------------------------------------------


def read_closed_rows_from_ledger(ledger: Any | None, options_ledger: Any | None = None) -> list[dict[str, Any]]:
    """Read v_opt_closed rows via OptionsLedger.closed() or raw SQLite query on ledger.store.

    Per Lead's R6 ruling, retries live-equivalent scoring at report time when
    ``options_ledger.rescore_unscorable`` is available.
    """
    if options_ledger is not None and hasattr(options_ledger, "rescore_unscorable"):
        try:
            options_ledger.rescore_unscorable()
        except Exception as exc:
            logger.warning("OptionsLedger.rescore_unscorable() failed (%s)", type(exc).__name__)

    if options_ledger is not None and hasattr(options_ledger, "closed"):
        try:
            return [dict(r) if isinstance(r, Mapping) else r.__dict__ for r in (options_ledger.closed() or ())]
        except Exception as exc:
            logger.warning("OptionsLedger.closed() failed (%s)", type(exc).__name__)

    store = getattr(ledger, "store", None) if ledger is not None else None
    conn = getattr(store, "_conn", None) if store is not None else None
    if conn is not None:
        try:
            cur = conn.execute("SELECT * FROM v_opt_closed")
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]
        except Exception:
            pass
    return []


def read_family_stages_from_ledger(ledger: Any | None, options_ledger: Any | None = None) -> dict[str, str]:
    """Read current stage per family from OptionsLedger.family_stages() or v_opt_family_stage_current."""
    out: dict[str, str] = {}
    if options_ledger is not None and hasattr(options_ledger, "family_stages"):
        try:
            raw = options_ledger.family_stages()
            if isinstance(raw, Mapping):
                return {canonical_family(k): str(v).lower() for k, v in raw.items()}
            for row in raw or ():
                if isinstance(row, Mapping):
                    out[canonical_family(row.get("family"))] = str(row.get("stage") or "probation").lower()
            if out:
                return out
        except Exception:
            pass

    store = getattr(ledger, "store", None) if ledger is not None else None
    conn = getattr(store, "_conn", None) if store is not None else None
    if conn is not None:
        for sql in (
            "SELECT family, stage FROM v_opt_family_stage_current",
            "SELECT family, stage FROM opt_family_stage ORDER BY decided_at ASC",
        ):
            try:
                for fam, stg in conn.execute(sql).fetchall():
                    out[canonical_family(fam)] = str(stg or "probation").lower()
                if out:
                    return out
            except Exception:
                continue
    return out


def read_live_structures_from_ledger(ledger: Any | None, options_ledger: Any | None = None) -> list[dict[str, Any]]:
    """Read live opt_structures (+ latest opt_signals greeks if present) from Slice D tables."""
    if options_ledger is not None and hasattr(options_ledger, "live"):
        try:
            return [dict(r) if isinstance(r, Mapping) else r.__dict__ for r in (options_ledger.live() or ())]
        except Exception:
            pass

    store = getattr(ledger, "store", None) if ledger is not None else None
    conn = getattr(store, "_conn", None) if store is not None else None
    if conn is not None:
        try:
            cur = conn.execute(
                """
                SELECT s.*,
                       sig.net_delta, sig.net_gamma, sig.net_theta, sig.net_vega,
                       sig.spot AS entry_spot, sig.catalyst_kind, sig.catalyst_at
                  FROM opt_structures s
                  LEFT JOIN opt_signals sig ON sig.structure_id = s.structure_id
                 WHERE s.state IN ('pending', 'open', 'closing', 'unknown', 'repair')
                """
            )
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]
        except Exception:
            try:
                cur = conn.execute(
                    "SELECT * FROM opt_structures WHERE state IN ('pending', 'open', 'closing', 'unknown', 'repair')"
                )
                cols = [d[0] for d in cur.description]
                return [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]
            except Exception:
                pass
    return []


def read_session_events_from_ledger(
    ledger: Any | None,
    session_date: date,
) -> list[dict[str, Any]]:
    """Read opt_events occurring on ET session_date from SQLite if opt_events exists."""
    store = getattr(ledger, "store", None) if ledger is not None else None
    conn = getattr(store, "_conn", None) if store is not None else None
    if conn is None:
        return []
    try:
        cur = conn.execute(
            """
            SELECT e.*, s.underlying, s.family, s.quote_grade, s.max_loss_usd, s.pnl_live_equiv_usd, s.realised_usd
              FROM opt_events e
              LEFT JOIN opt_structures s ON s.structure_id = e.structure_id
             ORDER BY e.at ASC
            """
        )
        cols = [d[0] for d in cur.description]
        out: list[dict[str, Any]] = []
        for raw in cur.fetchall():
            d = dict(zip(cols, raw, strict=False))
            dt = _parse_iso_dt(d.get("at"))
            if dt is not None and dt.astimezone(ET).date() == session_date:
                out.append(d)
        return out
    except Exception:
        return []


def read_blocked_ideas_from_journal(
    ledger: Any | None,
    session_date: date,
) -> tuple[dict[str, int], list[str]]:
    """Aggregate blocked option idea counts & R3 assignment-cap notes from Journal JSONL and/or SQLite."""
    counts: dict[str, int] = defaultdict(int)
    notes: list[str] = []
    if ledger is None:
        return ({}, [])

    def _ingest_event(ev_type: str, payload: Mapping[str, Any]) -> None:
        if ev_type in {"options.idea_funnel", "options_desk.funnel", "options_scan.funnel"}:
            for k, v in (payload.get("blocked_by_reason") or payload.get("rejects") or {}).items():
                counts[str(k)] += int(v or 0)
            if payload.get("assignment_cap_excluded_etfs"):
                syms = ", ".join(str(x) for x in payload["assignment_cap_excluded_etfs"])
                note = (
                    f"1-lot short-put/spread structures on **{syms}** are currently excluded by the "
                    f"{R3_ASSIGNMENT_ISSUER_GROSS_PCT:.0f}% single-issuer / {R3_ASSIGNMENT_TOTAL_GROSS_PCT:.0f}% "
                    "aggregate gross-assignment funding cap (R3)."
                )
                if note not in notes:
                    notes.append(note)
        else:
            reason = str(payload.get("reason") or payload.get("code") or "other")
            counts[reason] += 1
            sym = str(payload.get("underlying") or payload.get("symbol") or "").upper()
            if sym in {"SPY", "QQQ", "IWM"} and "assignment" in reason.lower():
                note = (
                    f"1-lot option structures with short legs on **{sym}** were excluded by the "
                    f"{R3_ASSIGNMENT_ISSUER_GROSS_PCT:.0f}%/{R3_ASSIGNMENT_TOTAL_GROSS_PCT:.0f}% gross-assignment funding cap (R3)."
                )
                if note not in notes:
                    notes.append(note)

    journal = getattr(ledger, "journal", None)
    if journal is not None and hasattr(journal, "read"):
        try:
            for ev in journal.read(
                kinds={"options.idea_funnel", "options.scan_reject", "options.blocked_idea", "options_desk.funnel", "options_scan.funnel"}
            ):
                if not isinstance(ev, Mapping):
                    continue
                dt = _parse_iso_dt(ev.get("ts"))
                ev_day_str = str(ev.get("session_date") or "")[:10]
                if ev_day_str:
                    if ev_day_str != session_date.isoformat():
                        continue
                elif dt is not None and dt.astimezone(ET).date() != session_date:
                    continue
                _ingest_event(str(ev.get("kind") or ""), ev)
        except Exception:
            pass

    store = getattr(ledger, "store", None)
    if store is not None and hasattr(store, "query"):
        try:
            rows = store.query(
                "SELECT ts, event_type, payload_json FROM journal_events "
                "WHERE event_type IN ('options.idea_funnel', 'options.scan_reject', 'options.blocked_idea')"
            )
            for ts_raw, ev_type, p_raw in rows:
                dt = _parse_iso_dt(ts_raw)
                if dt is not None and dt.astimezone(ET).date() != session_date:
                    continue
                payload = json.loads(p_raw) if isinstance(p_raw, str) else (p_raw or {})
                if isinstance(payload, Mapping):
                    _ingest_event(str(ev_type), payload)
        except Exception:
            pass
    return (dict(counts), notes)


# ---------------------------------------------------------------------------
# 5. Live Options Risk Panel, Daily Options Brief & Weekly Per-Family Scorecard
# ---------------------------------------------------------------------------


def _approx_t_minus_2(exp_date: date) -> date:
    """Return 2 business days before expiry (weekday calendar fallback when exchange calendar absent)."""
    cur = exp_date
    steps = 0
    while steps < 2:
        cur -= timedelta(days=1)
        if cur.weekday() < 5:
            steps += 1
    return cur


def _parse_date_safe(val: Any) -> date | None:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    try:
        return date.fromisoformat(str(val)[:10])
    except ValueError:
        return None


def _extract_struct_dict(s: Any) -> dict[str, Any]:
    """Normalize either an options_book.Structure object or an opt_structures SQLite row dict."""
    if isinstance(s, Mapping):
        d = dict(s)
        ml = d.get("certified_max_loss")
        if ml is None:
            ml = d.get("max_loss_usd") if "max_loss_usd" in d else d.get("max_loss")
        return {
            "structure_id": str(d.get("structure_id") or d.get("id") or ""),
            "underlying": str(d.get("underlying") or "?").upper(),
            "family": canonical_family(d.get("family") or d.get("strategy")),
            "state": str(d.get("state") or "open").lower(),
            "qty": int(d.get("qty_open") or d.get("qty_initial") or d.get("qty") or 1),
            "first_expiry": _parse_date_safe(d.get("first_expiry") or d.get("expiry")),
            "max_loss_usd": float(ml) if ml is not None else None,
            "quote_grade": d.get("quote_grade"),
            "stage": str(d.get("stage_at_entry") or d.get("stage") or "probation").lower(),
            "opened_at": d.get("opened_at") or d.get("created_at"),
            "net_delta": d.get("net_delta"),
            "net_gamma": d.get("net_gamma"),
            "net_vega": d.get("net_vega"),
            "net_theta": d.get("net_theta"),
            "catalyst_kind": d.get("catalyst_kind"),
            "catalyst_at": d.get("catalyst_at"),
            "earnings_date": _parse_date_safe(d.get("earnings_date")),
            "earnings_cutoff_at": d.get("earnings_cutoff_at"),
            "unrealised_usd": d.get("unrealised_usd"),
            "idea_source": d.get("idea_source") or d.get("source") or "scan",
        }
    greeks = getattr(s, "entry_greeks", None) or getattr(s, "greeks", None) or {}
    ml = getattr(s, "certified_max_loss", None)
    if ml is None:
        ml = getattr(s, "max_loss", None)
    return {
        "structure_id": str(getattr(s, "id", "") or ""),
        "underlying": str(getattr(s, "underlying", "?") or "?").upper(),
        "family": canonical_family(getattr(s, "family", None) or getattr(s, "strategy", None)),
        "state": str(getattr(s, "state", "open") or "open").lower(),
        "qty": int(getattr(s, "qty", 1) or 1),
        "first_expiry": _parse_date_safe(getattr(s, "expiry", None)),
        "max_loss_usd": float(ml) if ml is not None else None,
        "quote_grade": getattr(s, "quote_grade", None),
        "stage": str(getattr(s, "stage_at_entry", None) or "probation").lower(),
        "opened_at": getattr(s, "opened_at", None),
        "net_delta": greeks.get("delta") if isinstance(greeks, Mapping) else None,
        "net_gamma": greeks.get("gamma") if isinstance(greeks, Mapping) else None,
        "net_vega": greeks.get("vega") if isinstance(greeks, Mapping) else None,
        "net_theta": greeks.get("theta") if isinstance(greeks, Mapping) else None,
        "catalyst_kind": None,
        "catalyst_at": None,
        "earnings_date": _parse_date_safe(getattr(s, "earnings_date", None)),
        "earnings_cutoff_at": getattr(s, "earnings_cutoff_at", None),
        "unrealised_usd": None,
        "idea_source": getattr(s, "idea_source", None) or getattr(s, "source", "scan"),
    }


def render_options_live_risk_panel(
    *,
    session_date: date,
    now_et: datetime,
    equity_usd: float | None,
    live_structures: Sequence[Any],
    unknown_risk_count: int = 0,
    session_new_risk_usd: float = 0.0,
    session_new_count: int = 0,
    all_probation: bool = True,
    earnings_risk_usd: float = 0.0,
    desk_session_pnl_usd: float = 0.0,
    desk_rolling20_pnl_usd: float = 0.0,
    upcoming_earnings: Mapping[str, date | str] | None = None,
    health_registry: Any | None = None,
    default_quote_grade: str | None = None,
    config: Any | None = None,
    broker_name: str | None = None,
    is_paper: bool | None = None,
    read_only: bool = False,
    write_reason: str | None = None,
    epoch_line: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Render the single-embed Live Options Risk Panel (R3 budgets, Greeks, expiries, earnings, health)."""
    norm_structs = [_extract_struct_dict(s) for s in live_structures]
    active = [s for s in norm_structs if s["state"] in {"pending", "open", "closing", "unknown", "repair"}]

    known_max_loss = sum(float(s["max_loss_usd"]) for s in active if s["max_loss_usd"] is not None)
    unk_count = int(unknown_risk_count) + sum(1 for s in active if s["max_loss_usd"] is None)
    open_count = len(active)

    eq = float(equity_usd) if equity_usd is not None and float(equity_usd) > 0 else None
    caps = resolve_options_risk_display_caps(config, equity_usd=eq, all_probation=all_probation)
    cap_lbl = str(caps["profile_label"])
    cap_total_pct = float(caps["max_total_loss_pct"])
    cap_slots = int(caps["max_open_structures"])
    cap_brake_pct = float(caps["session_brake_pct"])
    cap_throttle_pct = float(caps["rolling20_throttle_pct"])
    cap_pause_pct = float(caps["rolling20_pause_pct"])
    budget_limit_usd = (eq * cap_total_pct / 100.0) if eq else None
    used_pct_eq = (known_max_loss / eq * 100.0) if eq else None
    new_limit_usd = (eq * float(caps["session_new_risk_pct"]) / 100.0) if eq else None
    new_count_cap = int(caps["session_max_opens"])
    earn_cap_pct = float(caps["earnings_total_cap_pct"])
    earn_limit_usd = (eq * earn_cap_pct / 100.0) if eq else None
    bm = resolve_broker_and_mode(
        broker_name=broker_name, is_paper=is_paper, read_only=read_only, write_reason=write_reason, config=config
    )
    show_broker = broker_name is not None or is_paper is not None or read_only or config is not None

    # Desk brake status (R3)
    sess_loss_pct = (min(0.0, float(desk_session_pnl_usd)) / eq * -100.0) if eq else 0.0
    roll20_loss_pct = (min(0.0, float(desk_rolling20_pnl_usd)) / eq * -100.0) if eq else 0.0
    if unk_count > 0 or sess_loss_pct >= cap_brake_pct or roll20_loss_pct >= cap_pause_pct:
        panel_color = COLOR_PANEL_CRIT
        brake_status = (
            "🚨 Desk brake ACTIVE — new option opens paused (exits & stops remain active)"
            if (sess_loss_pct >= cap_brake_pct or roll20_loss_pct >= cap_pause_pct)
            else f"🚨 {unk_count} structure(s) with unknown max loss — new opens blocked until reconciled"
        )
    elif roll20_loss_pct >= cap_throttle_pct or (used_pct_eq is not None and used_pct_eq >= cap_total_pct * 0.80):
        panel_color = COLOR_PANEL_WARN
        brake_status = (
            f"⚠️ 20-session loss throttle ({roll20_loss_pct:.1f}% ≥ {_fmt_pct_cap(cap_throttle_pct)}%) — 1-lot probation only"
            if roll20_loss_pct >= cap_throttle_pct
            else "⚠️ Options risk budget above 80% full"
        )
    else:
        panel_color = COLOR_PANEL_OK
        brake_status = f"✅ Normal — within all {cap_lbl} safety caps"

    # Risk budget lines (never sum unknown max loss as $0!)
    if unk_count > 0 and known_max_loss <= 0:
        total_risk_str = f"**Unknown ({unk_count} structure(s); no known maximum)**"
    elif unk_count > 0:
        total_risk_str = f"**{_fmt_usd(known_max_loss)} known + {unk_count} structure(s) with unknown max loss**"
    elif budget_limit_usd is not None and used_pct_eq is not None:
        total_risk_str = (
            f"**{_fmt_usd(known_max_loss)} / {_fmt_usd(budget_limit_usd)}** "
            f"({used_pct_eq:.1f}% of equity; {_fmt_pct_cap(cap_total_pct)}% {cap_lbl} cap)"
        )
    else:
        total_risk_str = f"**{_fmt_usd(known_max_loss)}** (equity snapshot pending)"

    new_risk_str = (
        f"{_fmt_usd(session_new_risk_usd)} / {_fmt_usd(new_limit_usd)} • {session_new_count}/{new_count_cap} opens today"
        if new_limit_usd is not None
        else f"{_fmt_usd(session_new_risk_usd)} • {session_new_count}/{new_count_cap} opens today"
    )
    earn_str = (
        f"{_fmt_usd(earnings_risk_usd)} / {_fmt_usd(earn_limit_usd)} ({_fmt_pct_cap(earn_cap_pct)}% cap)"
        if earn_limit_usd is not None
        else _fmt_usd(earnings_risk_usd)
    )
    budget_block = (
        f"• **Open + Pending Max Loss:** {total_risk_str}\n"
        f"• **Open Structures:** {open_count} / {cap_slots} slots\n"
        f"• **New Risk Today:** {new_risk_str}\n"
        f"• **Earnings-Spanning Risk:** {earn_str}\n"
        f"• **Desk Loss Brakes:** Today {sess_loss_pct:.2f}%/{_fmt_pct_cap(cap_brake_pct)}% • "
        f"20d {roll20_loss_pct:.2f}%/{_fmt_pct_cap(cap_throttle_pct)}%–{_fmt_pct_cap(cap_pause_pct)}%"
    )

    # Portfolio Greeks (plain English)
    has_any_greek = any(
        s[k] is not None for s in active for k in ("net_delta", "net_gamma", "net_vega", "net_theta")
    )
    if not active:
        greeks_txt = "Flat (0 open option structures)"
        greeks_dict = {"delta": 0.0, "gamma": 0.0, "vega": 0.0, "theta": 0.0, "known": True}
    elif not has_any_greek:
        greeks_src = "OPRA/broker" if (show_broker and bm["broker"] == "ibkr") else "ORATS"
        greeks_txt = f"N/A (awaiting {greeks_src} Greeks snapshot — no local Black-Scholes guessing per R2)"
        greeks_dict = {"delta": None, "gamma": None, "vega": None, "theta": None, "known": False}
    else:
        tot_delta = sum(float(s["net_delta"] or 0.0) for s in active)
        tot_gamma = sum(float(s["net_gamma"] or 0.0) for s in active)
        tot_vega = sum(float(s["net_vega"] or 0.0) for s in active)
        tot_theta = sum(float(s["net_theta"] or 0.0) for s in active)
        greeks_txt = (
            f"• **Directional Tilt (Delta):** {_fmt_usd(tot_delta, signed=True)} per 1% move\n"
            f"• **Big-Move Curvature (5% Gamma):** {_fmt_usd(tot_gamma, signed=True)}\n"
            f"• **Volatility Sensitivity (Vega):** {_fmt_usd(tot_vega, signed=True)} per +1 IV pt\n"
            f"• **Daily Time Decay (Theta):** {_fmt_usd(tot_theta, signed=True)}/day"
        )
        greeks_dict = {"delta": tot_delta, "gamma": tot_gamma, "vega": tot_vega, "theta": tot_theta, "known": True}

    # Upcoming expiries (<= 7 calendar days) with mandatory T-2 exit date
    exp_lines: list[str] = []
    for s in sorted(active, key=lambda x: x["first_expiry"] or date.max):
        exp_d = s["first_expiry"]
        if exp_d is None:
            continue
        dte = (exp_d - session_date).days
        if dte <= 10:
            t2 = _approx_t_minus_2(exp_d)
            urgent = " ⚠️ **T-2 flat rule due!**" if session_date >= t2 else f" (mandatory exit by {t2.isoformat()})"
            exp_lines.append(
                f"• **{s['underlying']}** {get_family_meta(s['family']).label} — exp `{exp_d.isoformat()}` ({dte}d){urgent}"
            )
    expiries_txt = "\n".join(exp_lines[:6]) if exp_lines else "None expiring in the next 10 days."

    # Upcoming earnings (<= 10 calendar days) + R10 earnings-spanning cutoffs on held structures
    earn_lines: list[str] = []
    r10_seen_syms: set[str] = set()
    for s in active:
        r10_txt = format_r10_earnings_cutoff_line(s.get("earnings_date"), s.get("earnings_cutoff_at"))
        if r10_txt:
            r10_seen_syms.add(s["underlying"])
            earn_lines.append(f"• **{s['underlying']}** {get_family_meta(s['family']).label}: {r10_txt}")
    earn_map = dict(upcoming_earnings or {})
    for s in active:
        if s["catalyst_kind"] == "earnings" and s["catalyst_at"] and s["underlying"] not in earn_map:
            earn_map[s["underlying"]] = s["catalyst_at"]
    for sym, ed_raw in sorted(earn_map.items()):
        if sym in r10_seen_syms:
            continue
        ed = _parse_date_safe(ed_raw)
        if ed is None:
            continue
        days_away = (ed - session_date).days
        if 0 <= days_away <= 10:
            earn_lines.append(f"• **{sym}** reports `{ed.isoformat()}` (in {days_away}d)")
    earnings_txt = "\n".join(earn_lines[:6]) if earn_lines else "No earnings within 10 days on open option underlyings."

    # Quote grade & vendor health strip
    grades = [normalize_quote_grade(s["quote_grade"]) for s in active if s["quote_grade"]]
    effective_grade = (
        "unavailable"
        if "unavailable" in grades
        else (
            "indicative"
            if "indicative" in grades
            else ("delayed" if "delayed" in grades else (grades[0] if grades else normalize_quote_grade(default_quote_grade)))
        )
    )
    health_txt, health_rows = format_options_data_health_rows(
        health_registry,
        default_quote_grade=effective_grade,
        broker_name=bm["broker"] if show_broker else None,
    )
    compact_health = "\n".join(health_txt.splitlines()[:4])

    desc_lines = [f"**Status:** {brake_status}"]
    if show_broker:
        desc_lines.insert(0, f"**Broker:** {bm['badge']}")
    read_only_banner = format_read_only_banner(
        read_only=read_only, has_open_positions=bool(active), write_reason=bm["write_reason"]
    )
    if read_only_banner:
        desc_lines.insert(0, read_only_banner)
        panel_color = COLOR_PANEL_CRIT
    desc_lines.append(
        f"**Active Quote Grade:** {format_quote_grade_badge(effective_grade, broker_name=bm['broker'] if show_broker else None)}"
    )
    if epoch_line:
        desc_lines.append(f"ℹ️ {epoch_line}")
    embed: dict[str, Any] = {
        "title": f"🎛️ Live Options Desk Risk Panel — {session_date.isoformat()}",
        "description": "\n".join(desc_lines),
        "color": panel_color,
        "fields": [
            {"name": f"{cap_lbl} Risk Budgets & Headroom", "value": budget_block, "inline": False},
            {"name": "Portfolio Greeks (Plain English)", "value": greeks_txt, "inline": False},
            {"name": "Upcoming Expiries & Mandatory T-2 Exits", "value": expiries_txt, "inline": False},
            {"name": "Upcoming Earnings Watch", "value": earnings_txt, "inline": False},
            {"name": "Options Data Health (ORATS • UW • Quotes)", "value": compact_health, "inline": False},
        ],
        "footer": {
            "text": f"Updated {now_et.strftime('%H:%M:%S ET')} • Edited in-place silently • Stock Agent Options Desk"
        },
    }

    payload = {
        "session_date": session_date.isoformat(),
        "known_max_loss_usd": round(known_max_loss, 2),
        "unknown_risk_count": unk_count,
        "open_structures": open_count,
        "max_open_structures": cap_slots,
        "max_loss_budget_pct": cap_total_pct,
        "risk_profile": cap_lbl,
        "risk_caps": caps,
        "broker": bm["broker"],
        "is_paper": bm["is_paper"],
        "read_only": bm["read_only"],
        "read_only_with_positions": bool(read_only_banner),
        "epoch_line": epoch_line,
        "used_pct_of_equity": round(used_pct_eq, 3) if used_pct_eq is not None else None,
        "quote_grade": effective_grade,
        "greeks": greeks_dict,
        "health_rows": health_rows,
        "brake_status": brake_status,
        "r10_earnings_spanning_count": len(r10_seen_syms),
    }
    return ([embed], payload)


def render_daily_options_brief(
    *,
    session_date: date,
    equity_usd: float | None,
    live_structures: Sequence[Any],
    closed_today_rows: Sequence[Mapping[str, Any]],
    events_today: Sequence[Mapping[str, Any]] = (),
    unrealized_pnl_usd: float | None = 0.0,
    unmarked_count: int = 0,
    unknown_risk_count: int = 0,
    blocked_counts: Mapping[str, int] | None = None,
    assignment_cap_notes: Sequence[str] = (),
    recovery_line: str | None = None,
    upcoming_earnings: Mapping[str, date | str] | None = None,
    health_registry: Any | None = None,
    default_quote_grade: str | None = None,
    config: Any | None = None,
    broker_name: str | None = None,
    is_paper: bool | None = None,
    read_only: bool = False,
    write_reason: str | None = None,
    epoch_line: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Render the end-of-day Daily Options Desk Brief (single compact Discord message)."""
    norm_live = [_extract_struct_dict(s) for s in live_structures if _extract_struct_dict(s)["state"] in {"pending", "open", "closing", "unknown", "repair"}]
    caps = resolve_options_risk_display_caps(config, equity_usd=equity_usd)
    cap_total_pct = float(caps["max_total_loss_pct"])
    cap_slots = int(caps["max_open_structures"])
    bm = resolve_broker_and_mode(
        broker_name=broker_name, is_paper=is_paper, read_only=read_only, write_reason=write_reason, config=config
    )
    show_broker = broker_name is not None or is_paper is not None or read_only or config is not None
    live_money = show_broker and not bm["is_paper"]
    eq_lbl = "net realized" if live_money else "live-equiv"
    fill_lbl = "broker fill" if live_money else "paper"

    realized_live_equiv = 0.0
    realized_paper_raw = 0.0
    scored_closed_count = 0
    unscorable_closed_count = 0
    for r in closed_today_rows:
        raw_v = float(r.get("realised_usd") if r.get("realised_usd") is not None else (r.get("realized_pnl") or 0.0))
        eq_raw = r.get("pnl_live_equiv_usd") if r.get("pnl_live_equiv_usd") is not None else r.get("pnl_live_equiv")
        realized_paper_raw += raw_v
        if eq_raw is not None:
            realized_live_equiv += float(eq_raw)
            scored_closed_count += 1
        else:
            unscorable_closed_count += 1

    known_max_loss = sum(float(s["max_loss_usd"]) for s in norm_live if s["max_loss_usd"] is not None)
    unk_risk = int(unknown_risk_count) + sum(1 for s in norm_live if s["max_loss_usd"] is None)

    if unmarked_count > 0 and (unrealized_pnl_usd is None or unrealized_pnl_usd == 0.0):
        open_pnl_str = f"N/A ({unmarked_count} open structure(s) awaiting trusted mark)"
    elif unmarked_count > 0:
        open_pnl_str = f"{_fmt_usd(unrealized_pnl_usd, signed=True, decimals=2)} known + {unmarked_count} unmarked"
    else:
        open_pnl_str = _fmt_usd(unrealized_pnl_usd or 0.0, signed=True, decimals=2)

    if unk_risk > 0 and known_max_loss <= 0:
        risk_str = f"unknown ({unk_risk} structure(s); no known maximum)"
    elif unk_risk > 0:
        risk_str = f"{_fmt_usd(known_max_loss)} known + {unk_risk} structure(s) with unknown max loss"
    elif equity_usd and equity_usd > 0:
        risk_str = f"{_fmt_usd(known_max_loss)} ({known_max_loss / float(equity_usd) * 100.0:.1f}% of equity vs {_fmt_pct_cap(cap_total_pct)}% cap)"
    else:
        risk_str = _fmt_usd(known_max_loss)

    # Activity summary
    opens_n = sum(1 for e in events_today if str(e.get("kind")) in {"open", "partial_open"})
    closes_n = max(len(closed_today_rows), sum(1 for e in events_today if str(e.get("kind")) == "close"))
    rolls_n = sum(1 for e in events_today if str(e.get("kind")) in {"roll_out", "roll_in"})
    assign_n = sum(1 for e in events_today if str(e.get("kind")) in {"assignment", "exercise"})

    trade_lines: list[str] = []
    for r in list(closed_today_rows)[:5]:
        sym = str(r.get("underlying") or "?").upper()
        fam_lbl = get_family_meta(r.get("family") or r.get("strategy")).label
        eq_raw = r.get("pnl_live_equiv_usd") if r.get("pnl_live_equiv_usd") is not None else r.get("pnl_live_equiv")
        raw_v = float(r.get("realised_usd") if r.get("realised_usd") is not None else (r.get("realized_pnl") or 0.0))
        qg = normalize_quote_grade(r.get("quote_grade") or default_quote_grade)
        if eq_raw is not None:
            trade_lines.append(
                f"• Closed **{sym}** {fam_lbl}: **{_fmt_usd(float(eq_raw), signed=True, decimals=2)}** {eq_lbl} "
                f"({humanize_option_exit_reason(r.get('exit_reason'))}; `{qg}`)"
            )
        else:
            ur = humanize_unscorable_reason(r.get("live_equiv_reason") or r.get("unscorable_reason"))
            trade_lines.append(
                f"• Closed **{sym}** {fam_lbl}: **unscorable: {ur}** "
                f"({fill_lbl} {_fmt_usd(raw_v, signed=True, decimals=2)}; {humanize_option_exit_reason(r.get('exit_reason'))}; `{qg}`)"
            )
    if not trade_lines:
        trade_lines.append(
            f"• Opened {opens_n} • Closed {closes_n} • Rolled {rolls_n} • Assigned/Exercised {assign_n}"
            if (opens_n or closes_n or rolls_n or assign_n)
            else "• Quiet session — no option structures opened or closed today."
        )

    # Blocked ideas & R3 SPY/QQQ assignment-cap note
    b_counts = dict(blocked_counts or {})
    notes_out = list(assignment_cap_notes)
    for k in b_counts:
        if any(tag in k.lower() for tag in ("desk_assignment_", "opt_assignment_")):
            auto_note = (
                f"1-lot short-leg credit structures on high-share-price ETFs (**SPY / QQQ**) were held back by the "
                f"{R3_ASSIGNMENT_ISSUER_GROSS_PCT:.0f}% issuer / {R3_ASSIGNMENT_TOTAL_GROSS_PCT:.0f}% total gross-assignment funding cap (R3)."
            )
            if not notes_out:
                notes_out.append(auto_note)
            break

    if b_counts:
        top_b = sorted(b_counts.items(), key=lambda kv: (-int(kv[1]), kv[0]))[:5]
        blocked_txt = "\n".join(f"• {humanize_option_block_reason(k)}: **{v}**" for k, v in top_b)
    else:
        blocked_txt = "No qualified option setups were blocked by risk/liquidity filters today."
    if notes_out:
        blocked_txt += "\n" + "\n".join(f"ℹ️ {n}" for n in notes_out[:2])

    # Tomorrow's T-2 watchlist + R10 earnings-spanning cutoffs
    next_watch: list[str] = []
    r10_watch_syms: set[str] = set()
    for s in sorted(norm_live, key=lambda x: x["first_expiry"] or date.max):
        r10_txt = format_r10_earnings_cutoff_line(s.get("earnings_date"), s.get("earnings_cutoff_at"))
        if r10_txt:
            r10_watch_syms.add(s["underlying"])
            next_watch.append(f"• **{s['underlying']}** {get_family_meta(s['family']).label}: {r10_txt}")
        exp_d = s["first_expiry"]
        if exp_d is not None:
            t2 = _approx_t_minus_2(exp_d)
            if (t2 - session_date).days <= 2:
                next_watch.append(
                    f"• **{s['underlying']}** {get_family_meta(s['family']).label}: mandatory T-2 exit window (`{t2.isoformat()}` before `{exp_d.isoformat()}` expiry)"
                )
    for sym, ed_raw in sorted((upcoming_earnings or {}).items()):
        if sym in r10_watch_syms:
            continue
        ed = _parse_date_safe(ed_raw)
        if ed is not None and 0 <= (ed - session_date).days <= 3:
            next_watch.append(f"• **{sym}** earnings on `{ed.isoformat()}`")
    watch_txt = "\n".join(next_watch[:5]) if next_watch else "No mandatory T-2 option exits or imminent earnings tomorrow."

    lane_txt, lane_info = format_options_lane_coverage_summary(
        health_registry, blocked_counts=b_counts, broker_name=bm["broker"] if show_broker else None
    )
    health_txt, health_rows = format_options_data_health_rows(
        health_registry,
        default_quote_grade=default_quote_grade,
        broker_name=bm["broker"] if show_broker else None,
    )

    if unscorable_closed_count > 0 and scored_closed_count == 0:
        scored_summary_str = f"**unscorable ({unscorable_closed_count} close(s) missing live-equiv quote)**"
    elif unscorable_closed_count > 0:
        scored_summary_str = f"**{_fmt_usd(realized_live_equiv, signed=True, decimals=2)}** (+{unscorable_closed_count} unscorable)"
    else:
        scored_summary_str = f"**{_fmt_usd(realized_live_equiv, signed=True, decimals=2)}**"

    if live_money:
        desc = (
            f"Plain-English recap of our Options Desk for **{session_date.isoformat()}**.\n"
            f"**Broker:** {bm['badge']}\n"
            f"**Today's Net Realized Desk P&L (after real broker commissions):** {scored_summary_str} "
            f"(gross broker fills: {_fmt_usd(realized_paper_raw, signed=True, decimals=2)}) • "
            f"**Open Mark-to-Market:** {open_pnl_str}"
        )
    else:
        desc = (
            f"Plain-English recap of our Options Desk for **{session_date.isoformat()}**.\n"
            + (f"**Broker:** {bm['badge']}\n" if show_broker else "")
            + f"**Today's Scored Desk P&L (Live-Equiv):** {scored_summary_str} "
            f"(paper fills: {_fmt_usd(realized_paper_raw, signed=True, decimals=2)}) • "
            f"**Open Mark-to-Market:** {open_pnl_str}"
        )
    read_only_banner = format_read_only_banner(
        read_only=read_only, has_open_positions=bool(norm_live), write_reason=bm["write_reason"]
    )
    if read_only_banner:
        desc = f"{read_only_banner}\n{desc}"
    if epoch_line:
        desc += f"\nℹ️ {epoch_line}"
    clean_recovery: str | None = None
    if isinstance(recovery_line, str):
        stripped_rec = recovery_line.strip()
        if stripped_rec and "\n" not in stripped_rec and "\r" not in stripped_rec:
            from stock_agent.alerts import redact_secrets_in_text

            clean_recovery = redact_secrets_in_text(stripped_rec)[:240]

    fields: list[dict[str, Any]] = [
        {
            "name": "Open Risk & Activity",
            "value": (
                f"• **Open Max Loss:** {risk_str}\n"
                f"• **Open Structures:** {len(norm_live)}/{cap_slots}\n"
                f"• **Today's Counts:** {opens_n} opened • {closes_n} closed • {rolls_n} rolled • {assign_n} assigned"
            ),
            "inline": False,
        },
        {
            "name": "Strategy Lane Status",
            "value": lane_txt[:1020],
            "inline": False,
        },
    ]
    if clean_recovery:
        fields.append({"name": "Close Recovery", "value": f"⚠️ {clean_recovery}", "inline": False})
    fields.extend(
        [
            {"name": "Today's Closed / Notable Trades", "value": "\n".join(trade_lines), "inline": False},
            {"name": "Why We Passed on Blocked Option Ideas", "value": blocked_txt[:1020], "inline": False},
            {"name": "Tomorrow's Mandatory Exits & Watchlist", "value": watch_txt[:1020], "inline": False},
            {"name": "Options Data Health (ORATS • Unusual Whales • Quote Grade)", "value": health_txt[:1020], "inline": False},
        ]
    )

    embed: dict[str, Any] = {
        "title": f"🧭 Daily Options Desk Brief — {session_date.isoformat()}",
        "description": desc,
        "color": (
            COLOR_PANEL_CRIT
            if read_only_banner
            else (
                COLOR_BRIEF
                if (unscorable_closed_count > 0 and scored_closed_count == 0)
                else (COLOR_PROFIT if realized_live_equiv >= 0 else COLOR_LOSS)
            )
        ),
        "fields": fields,
    }

    payload = {
        "session_date": session_date.isoformat(),
        "open_count": len(norm_live),
        "opened_today": opens_n,
        "closed_today": closes_n,
        "scored_closed_today": scored_closed_count,
        "unscorable_closed_today": unscorable_closed_count,
        "rolled_today": rolls_n,
        "assigned_today": assign_n,
        "realized_pnl_live_equiv_usd": round(realized_live_equiv, 2) if (scored_closed_count > 0 or closes_n == 0) else None,
        "realized_pnl_paper_raw_usd": round(realized_paper_raw, 2),
        "unrealized_pnl_usd": round(float(unrealized_pnl_usd), 2) if unrealized_pnl_usd is not None and unmarked_count == 0 else None,
        "unmarked_count": unmarked_count,
        "known_max_loss_usd": round(known_max_loss, 2),
        "unknown_risk_count": unk_risk,
        "blocked_by_reason": b_counts,
        "assignment_cap_notes": list(notes_out),
        "recovery_line": clean_recovery,
        "r10_earnings_spanning_count": len(r10_watch_syms),
        "lane_status": lane_info,
        "health_rows": health_rows,
        "broker": bm["broker"],
        "is_paper": bm["is_paper"],
        "read_only": bm["read_only"],
        "read_only_with_positions": bool(read_only_banner),
        "epoch_line": epoch_line,
        "risk_profile": caps["profile_label"],
    }
    return ([embed], payload)


R6_STAGE_GOVERNANCE_POLICY_TEXT = (
    "• **Expectancy PAUSE (`≤ −0.50R` over last 8):** Automatic 5 full trading sessions paused, then returns to 1-lot probation.\n"
    "• **Max-Loss Bug PAUSE (`> 1.05×` certified max loss):** Indefinite freeze + critical alert until explicit operator override.\n"
    "• **CUT (`< 0R` over last 15):** Automatic cut back to 1-lot probation (indefinite until promoted).\n"
    "• **PROMOTE (`≥ 30` broker-activity-proved trades, `≥ 45d`, `≥ +0.15R`, LB90 `> 0`):** Recommendation only — never auto-sizes up without operator/realtime confirmation."
)


def render_weekly_options_scorecard(
    *,
    as_of_date: date,
    closed_rows: Sequence[Mapping[str, Any]],
    family_stages: Mapping[str, str] | None = None,
    quote_grade: str = "indicative",
    hedge_budget_pct_used: float | None = None,
    hedge_stress_reduction_ok: bool = True,
    health_registry: Any | None = None,
    acknowledged_breach_ids: Collection[str] = (),
    since_by_family: Mapping[str, datetime | str] | None = None,
    config: Any | None = None,
    broker_name: str | None = None,
    is_paper: bool | None = None,
    read_only: bool = False,
    write_reason: str | None = None,
    has_open_positions: bool = False,
    epoch_line: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Render the Weekly Per-Family Options Scorecard with authoritative R6 verdicts on pnl_live_equiv."""
    stages = {canonical_family(k): str(v).lower() for k, v in (family_stages or {}).items()}
    since_map = {canonical_family(k): v for k, v in (since_by_family or {}).items()}
    q_grade = normalize_quote_grade(quote_grade)
    bm = resolve_broker_and_mode(
        broker_name=broker_name, is_paper=is_paper, read_only=read_only, write_reason=write_reason, config=config
    )
    show_broker = broker_name is not None or is_paper is not None or read_only or config is not None
    live_money = show_broker and not bm["is_paper"]

    # Include all 11 Wave-1 families plus any non-adopted family with closed rows
    seen_fams = list(WAVE_1_FAMILIES)
    for r in closed_rows:
        if _is_adopted_row(r):
            continue
        f = canonical_family(r.get("family") or r.get("strategy"))
        if f and f not in seen_fams:
            seen_fams.append(f)

    family_cards: list[FamilyScorecardRow] = []
    breaches: list[dict[str, Any]] = []

    for fam in seen_fams:
        row_eval = evaluate_family_verdict_r6(
            fam,
            closed_rows,
            current_stage=stages.get(fam, "probation"),
            quote_grade=q_grade,
            as_of=as_of_date,
            hedge_budget_pct_used=hedge_budget_pct_used if fam in HEDGE_FAMILIES else None,
            hedge_stress_reduction_ok=hedge_stress_reduction_ok if fam in HEDGE_FAMILIES else True,
            acknowledged_breach_ids=acknowledged_breach_ids,
            since_closed_at=since_map.get(fam),
        )
        family_cards.append(row_eval)
        if row_eval.max_loss_breach:
            breaches.append(
                {
                    "family": row_eval.family,
                    "structure_ids": list(row_eval.breach_structure_ids),
                }
            )

    # Separate Adopted / Legacy bucket (never mixed into strategy edge verdicts!)
    adopted_rows = [r for r in closed_rows if _is_adopted_row(r)]
    adopted_scored_pnl = sum(
        float(r.get("pnl_live_equiv_usd") if r.get("pnl_live_equiv_usd") is not None else r.get("pnl_live_equiv"))
        for r in adopted_rows
        if (r.get("pnl_live_equiv_usd") is not None or r.get("pnl_live_equiv") is not None)
    )
    adopted_paper_pnl = sum(
        float(r.get("realised_usd") if r.get("realised_usd") is not None else (r.get("realized_pnl") or 0.0))
        for r in adopted_rows
    )

    verdict_icons = {
        "PROMOTE": "🟢 PROMOTE (Rec)",
        "HOLD": "🔵 HOLD",
        "CUT": "🟠 CUT → Probation",
        "PAUSE": "🛑 PAUSE",
    }

    speculative_lines: list[str] = []
    hedge_lines: list[str] = []

    for fc in family_cards:
        v_badge = verdict_icons.get(fc.verdict, fc.verdict)
        if fc.closed_trades == 0:
            stats_str = "0 trades • Win rate N/A • Avg win/loss N/A • Expectancy N/A"
        elif fc.scorable_trades == 0:
            ur_summary = ", ".join(f"{k}×{v}" for k, v in sorted(fc.unscorable_reasons.items())) or "unscorable"
            stats_str = (
                f"{fc.closed_trades} tr (0 scorable; unscorable: {ur_summary}) | "
                f"Live-Equiv unscorable (paper {_fmt_usd(fc.pnl_paper_raw_usd, signed=True, decimals=0)})"
            )
        else:
            wr_s = f"{fc.win_rate * 100.0:.0f}%" if fc.win_rate is not None else "N/A"
            aw_s = _fmt_usd(fc.avg_win_usd, decimals=0) if fc.avg_win_usd is not None else "N/A"
            al_s = _fmt_usd(fc.avg_loss_usd, decimals=0) if fc.avg_loss_usd is not None else "N/A"
            exp_r_s = f"{fc.expectancy_r:+.2f}R" if fc.expectancy_r is not None else "N/A"
            lb_s = f", LB90 {fc.lower_bound_r:+.2f}R" if fc.lower_bound_r is not None and not fc.is_hedge else ""
            stats_str = (
                f"{fc.closed_trades} tr | WR {wr_s} | W {aw_s} / L {al_s} | "
                f"Exp {_fmt_usd(fc.expectancy_usd, signed=True, decimals=0)} ({exp_r_s}{lb_s}) | "
                f"Live-Equiv {_fmt_usd(fc.pnl_live_equiv_usd, signed=True, decimals=0)} "
                f"(paper {_fmt_usd(fc.pnl_paper_raw_usd, signed=True, decimals=0)})"
            )
        entry_line = f"**{fc.label}** — {v_badge}\n  {stats_str}\n  ↳ {fc.plain_reason}"
        if fc.max_loss_breach and fc.performance_verdict != "HOLD":
            entry_line += f"\n  ↳ Underlying R6 track: **{fc.performance_verdict}** ({fc.performance_plain_reason})"
        if fc.closed_trades:
            entry_line += (
                f"\n  Fill proof: {fc.activity_trades} broker activity (count toward promotion), "
                f"{fc.order_record_trades} order record (cut/pause only), "
                f"{len(fc.unscorable_structure_ids)} unscorable"
            )
        if fc.unscorable_structure_ids:
            ur_txt = ", ".join(f"{k}×{v}" for k, v in sorted(fc.unscorable_reasons.items()))
            ur_suffix = f" [{ur_txt}]" if ur_txt else ""
            entry_line += (
                f"\n  Unscorable, not counted: {len(fc.unscorable_structure_ids)} "
                f"({', '.join(fc.unscorable_structure_ids[:6])}){ur_suffix}"
            )
        if fc.is_hedge:
            hedge_lines.append(entry_line)
        else:
            speculative_lines.append(entry_line)

    total_live_eq = sum(fc.pnl_live_equiv_usd for fc in family_cards)
    total_paper = sum(fc.pnl_paper_raw_usd for fc in family_cards)
    total_trades = sum(fc.closed_trades for fc in family_cards)
    total_scorable = sum(fc.scorable_trades for fc in family_cards)
    total_unscorable = sum(len(fc.unscorable_structure_ids) for fc in family_cards)
    total_activity = sum(fc.activity_trades for fc in family_cards)
    total_order_record = sum(fc.order_record_trades for fc in family_cards)

    # Split speculative lines across 2 fields if >1024 chars so nothing truncates
    spec_fields: list[dict[str, Any]] = []
    chunk: list[str] = []
    chunk_len = 0
    part = 1
    for line in speculative_lines:
        if chunk and chunk_len + len(line) + 2 > 980:
            title_s = "Strategy Families (Scored on Live-Equiv P&L)" if part == 1 else f"Strategy Families (Part {part})"
            spec_fields.append({"name": title_s, "value": "\n".join(chunk), "inline": False})
            chunk = []
            chunk_len = 0
            part += 1
        chunk.append(line)
        chunk_len += len(line) + 2
    if chunk:
        title_s = "Strategy Families (Scored on Live-Equiv P&L)" if part == 1 else f"Strategy Families (Part {part})"
        spec_fields.append({"name": title_s, "value": "\n".join(chunk), "inline": False})

    fields: list[dict[str, Any]] = list(spec_fields)
    fields.append(
        {
            "name": "Portfolio Hedges (Scored on Crash Stress Reduction & 0.75% Budget, Not Standalone R)",
            "value": "\n".join(hedge_lines)[:1020] if hedge_lines else "No hedge families registered.",
            "inline": False,
        }
    )
    fields.append(
        {
            "name": "Stage Governance Policy (R6)",
            "value": R6_STAGE_GOVERNANCE_POLICY_TEXT,
            "inline": False,
        }
    )
    if adopted_rows:
        fields.append(
            {
                "name": "Adopted / Inherited Positions (Excluded from Strategy Edge Stats)",
                "value": (
                    f"{len(adopted_rows)} closed structure(s) • Live-Equiv {_fmt_usd(adopted_scored_pnl, signed=True, decimals=2)} "
                    f"(paper {_fmt_usd(adopted_paper_pnl, signed=True, decimals=2)})"
                ),
                "inline": False,
            }
        )

    health_txt, health_rows = format_options_data_health_rows(
        health_registry, default_quote_grade=q_grade, broker_name=bm["broker"] if show_broker else None
    )
    fields.append(
        {
            "name": "Quote Grade & Options Data Feeds",
            "value": health_txt[:1020],
            "inline": False,
        }
    )

    if live_money:
        basis_line = (
            "**All verdicts use `pnl_live_equiv` = real net realized P&L after actual broker commissions & fees "
            "(I10/I17)** — gross fills are never scored.\n"
        )
    else:
        basis_line = (
            "**All verdicts use `pnl_live_equiv` (after spread haircut & regulatory fees per R2/R6)** — never raw paper fills.\n"
        )
    ro_banner = format_read_only_banner(
        read_only=bm["read_only"],
        has_open_positions=has_open_positions,
        write_reason=bm["write_reason"],
    )
    header_lines = ""
    if ro_banner:
        header_lines += f"{ro_banner}\n"
    if show_broker:
        header_lines += f"**Broker:** {bm['badge']}\n"
    if epoch_line:
        header_lines += f"ℹ️ {epoch_line}\n"
    desc = (
        f"Weekly plain-English review of every options family as of **{as_of_date.isoformat()}**.\n"
        + header_lines
        + basis_line
        + f"**Closed Trades:** {total_trades} ({total_activity} activity-proved • {total_order_record} order-record • {total_unscorable} unscorable) • "
        f"**Scored Live-Equiv P&L:** **{_fmt_usd(total_live_eq, signed=True, decimals=2)}** "
        f"({'gross broker' if live_money else 'raw paper'}: {_fmt_usd(total_paper, signed=True, decimals=2)}) • **Quote Grade:** `{q_grade}`"
    )
    embed: dict[str, Any] = {
        "title": f"🏆 Weekly Options Per-Family Scorecard (R6) — {as_of_date.isoformat()}",
        "description": desc,
        "color": COLOR_LOSS if (breaches or ro_banner) else (COLOR_PROFIT if total_live_eq >= 0 else COLOR_BRIEF),
        "fields": fields,
    }

    scorecard_dict = {
        "as_of_date": as_of_date.isoformat(),
        "quote_grade": q_grade,
        "total_closed_trades": total_trades,
        "total_scorable_trades": total_scorable,
        "total_activity_trades": total_activity,
        "total_order_record_trades": total_order_record,
        "total_unscorable_trades": total_unscorable,
        "total_pnl_live_equiv_usd": round(total_live_eq, 2),
        "total_pnl_paper_raw_usd": round(total_paper, 2),
        "acknowledged_breach_ids": sorted({str(x) for x in (acknowledged_breach_ids or ())}),
        "stage_governance_policy": {
            "expectancy_pause_sessions": 5,
            "expectancy_pause_resume_stage": "probation",
            "max_loss_breach_pause": "indefinite_until_override",
            "cut_duration": "indefinite_probation",
            "promote_mode": "recommendation_only",
        },
        "families": {fc.family: fc.to_dict() for fc in family_cards},
        "adopted_closed_count": len(adopted_rows),
        "adopted_pnl_usd": round(adopted_scored_pnl, 2),
        "adopted_paper_pnl_usd": round(adopted_paper_pnl, 2),
        "max_loss_breaches": breaches,
        "health_rows": health_rows,
        "broker": bm["broker"],
        "is_paper": bm["is_paper"],
        "read_only": bm["read_only"],
        "epoch_line": epoch_line,
        "pnl_basis": "net_realized_after_broker_commissions" if live_money else "paper_live_equivalent",
    }
    return ([embed], scorecard_dict)


__all__ = [
    "BLOCKED_OPTION_IDEA_SESSION_CAP",
    "DIRECTIONAL_WAVE_1_FAMILIES",
    "FAMILY_META",
    "FamilyMeta",
    "FamilyScorecardRow",
    "HEDGE_FAMILIES",
    "LEGACY_TO_FAMILY",
    "LIVE_PANEL_KV_KEY",
    "NON_DIRECTIONAL_WAVE_1_FAMILIES",
    "OPTIONS_COALESCE_WINDOW_SEC",
    "OPTIONS_HEALTH_SPECS",
    "OPTIONS_MAX_EMBEDS_PER_BATCH",
    "OPTIONS_ROUTINE_POST_SESSION_CAP",
    "OPTION_BLOCK_REASON_LABELS",
    "R3_ASSIGNMENT_ISSUER_GROSS_PCT",
    "R3_ASSIGNMENT_TOTAL_GROSS_PCT",
    "R3_DESK_ROLLING20_PAUSE_PCT",
    "R3_DESK_ROLLING20_THROTTLE_PCT",
    "R3_DESK_SESSION_BRAKE_PCT",
    "R3_EARNINGS_ISSUER_CAP_PCT",
    "R3_EARNINGS_TOTAL_CAP_PCT",
    "R3_EXPIRY_WEEK_CAP_PCT",
    "R3_HEDGE_30D_BUDGET_PCT",
    "R3_ISSUER_CAP_PCT",
    "R3_MAX_OPEN_STRUCTURES",
    "R3_MAX_TOTAL_LOSS_PCT",
    "R3_PROBATION_MAX_LOSS_PCT",
    "R3_PROMOTED_MAX_LOSS_PCT",
    "R3_SECTOR_CAP_PCT",
    "R3_SESSION_MAX_NEW_PROBATION_ONLY",
    "R3_SESSION_MAX_NEW_STRUCTURES",
    "R3_SESSION_NEW_RISK_PCT",
    "R6_CUT_MIN_TRADES",
    "R6_MAX_LOSS_BREACH_MULT",
    "R6_PAUSE_MEAN_R",
    "R6_PAUSE_MIN_TRADES",
    "R6_PROMOTE_MIN_DAYS",
    "R6_PROMOTE_MIN_MEAN_R",
    "R6_PROMOTE_MIN_TRADES",
    "R6_PROMOTE_WINDOW_CAP",
    "R6_STAGE_GOVERNANCE_POLICY_TEXT",
    "WAVE_1_FAMILIES",
    "build_option_assignment_embed",
    "build_option_close_embed",
    "build_option_open_embed",
    "build_option_roll_embed",
    "canonical_family",
    "classify_vendor_health_reason",
    "compute_weekly_cluster_lower_bound",
    "evaluate_family_verdict_r6",
    "format_broker_commission_line",
    "format_broker_display_name",
    "format_broker_epoch_line",
    "format_legs_plain",
    "format_options_data_health_rows",
    "format_options_lane_coverage_summary",
    "format_quote_grade_badge",
    "format_r10_earnings_cutoff_line",
    "format_read_only_banner",
    "get_family_meta",
    "humanize_idea_source",
    "humanize_option_block_reason",
    "humanize_option_exit_reason",
    "humanize_option_order_notes",
    "humanize_unscorable_reason",
    "normalize_quote_grade",
    "options_v2_enabled",
    "read_blocked_ideas_from_journal",
    "read_closed_rows_from_ledger",
    "read_family_stages_from_ledger",
    "read_live_structures_from_ledger",
    "read_session_events_from_ledger",
    "render_daily_options_brief",
    "render_options_live_risk_panel",
    "render_weekly_options_scorecard",
    "resolve_broker_and_mode",
    "resolve_options_risk_display_caps",
    "summarize_card_batch_for_discord",
]
