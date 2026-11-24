"""ORATS options data client, single-point normaliser, tier latch, and quote-grade resolver.

Implements Phase C Slice E (`OPTIONS_DESK_PLAN.md` R2, R7, R9 and `INTERFACES.md` v1.3):
- Feature-gated behind `ORATS_ENABLED` (default `False`). When disabled or missing
  `ORATS_API_TOKEN`, zero network calls are issued, ORATS health rows stay `DISABLED`,
  and quote grade resolves solely from Alpaca entitlement.
- Authenticates exclusively via `DataHttpClient.get_orats` (`params={"token": ...}`
  injected inside `http_safety.py`, never in caller URLs or log strings).
- Normalises all ORATS unit/sign traps in **one** place:
  1. `/datav2/cores`, `/datav2/hist/cores`, and `/datav2/ivrank` (`iv`) emit
     percentages (`18.58`, `impErnMv=4.20`) -> converted to decimal fractions
     (`0.1858`, `0.0420`), while ranks/percentiles (`ivRank1y`, `ivPct1y`,
     `ivPctile1y`) stay on `[0.0, 100.0]` and contract volumes stay unscaled.
  2. `/datav2/*/strikes*` and `/datav2/*/strikes/options` emit positive **call**
     BSM `delta` (`0..1`) even on `Put` rows -> converted idempotently via
     `put_delta = raw_call_delta - exp(-q * dte / 365)` into `[-1.0, 0.0]`.
  3. ORATS parity-derived `stockPrice`/`spotPrice` is quarantined as
     `parity_implied_spot` and never exposed as underlying `spot`.
- Probes tier once at startup (`LIVE_OPRA`, `LIVE_DERIVED`, `DELAYED`, `UNAVAILABLE`),
  latches it in memory and `StateStore.kv`, adapts daily/monthly request budgets to
  the latched tier with priority ring-fencing (`P0` exits > `P1` orders > `P2` scans
  > `P3` backfill), and updates `ProviderHealthRegistry`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import os
import random
import re
import statistics
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Any, Generic, Literal, TypeVar

from stock_agent.config import Config
from stock_agent.health import HealthState, ProviderHealthRegistry
from stock_agent.http_safety import DataHttpClient, SafeHttpError, is_credential_proxy_mode, resolve_orats_token
from stock_agent.options_policy import ContractQuote, occ_symbol, parse_occ
from stock_agent.research_schemas import utc_datetime
from stock_agent.state_store import StateStore, StateUnavailable

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Shared Slice A contract imports (with exact standalone fallbacks on 691e98a
# prior to rebasing onto Slice A on feat/options-desk; INTERFACES.md v1.3 §5/§7)
# ---------------------------------------------------------------------------
try:
    from stock_agent.options_structs import QuoteGrade, weakest
except ImportError:

    class QuoteGrade(StrEnum):  # type: ignore[no-redef]
        REALTIME = "realtime"
        DELAYED = "delayed"
        INDICATIVE = "indicative"
        UNAVAILABLE = "unavailable"

    _GRADE_RANK: dict[QuoteGrade, int] = {
        QuoteGrade.UNAVAILABLE: 0,
        QuoteGrade.INDICATIVE: 1,
        QuoteGrade.DELAYED: 2,
        QuoteGrade.REALTIME: 3,
    }

    def weakest(grades: Iterable[QuoteGrade]) -> QuoteGrade:
        items = list(grades)
        if not items:
            return QuoteGrade.UNAVAILABLE
        return min(items, key=lambda g: _GRADE_RANK.get(g, 0))


try:
    from stock_agent.options_select import VolInputs
except ImportError:

    @dataclass(frozen=True)
    class VolInputs:  # type: ignore[no-redef]
        iv_pct_1y: float | None
        iv30: float | None
        hv20: float | None
        fcst_atm_iv: float | None
        implied_earn_move: float | None
        next_earn: date | None
        next_earn_tod: str | None
        asof: datetime
        hist_earn_move: float | None = None
        ex_ern_iv20: float | None = None
        ex_ern_iv60: float | None = None
        avg_opt_vol_20d: float | None = None


MAX_TICKERS_PER_CALL = 10
MAX_PROVIDER_ROWS = 2_000
TIER_LATCH_TTL = timedelta(hours=12)
ALPACA_OPRA_LATCH_TTL = timedelta(hours=12)

_KV_TIER_LATCH = "orats:tier_latch:v1"
_KV_BUDGET = "orats:budget:v1"
_KV_CACHE_PREFIX = "orats:cache:v1:"
_KV_ALPACA_OPRA = "options:alpaca_opra_entitled:v1"

_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9./-]{0,9}$")
_OCC_RE = re.compile(r"^[A-Z.]{1,6}\d{6}[CP]\d{8}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")

_CONTRACT_QUOTE_FIELDS: frozenset[str] = frozenset(f.name for f in dataclasses.fields(ContractQuote))

T = TypeVar("T")


# ---------------------------------------------------------------------------
# Enums & envelopes (Slice E owned per INTERFACES.md v1.3 item 3)
# ---------------------------------------------------------------------------
class OratsTier(StrEnum):
    LIVE_OPRA = "live_opra"          # Live plan + OPRA signed (<10s real bid/ask + greeks; 100k/mo)
    LIVE_DERIVED = "live_derived"    # Live plan without OPRA (<10s greeks/IV, null bid/ask; 100k/mo)
    DELAYED = "delayed"              # Delayed plan (15m delayed quotes + greeks; 20k/mo)
    UNAVAILABLE = "unavailable"      # Flag off, missing token, or 401/403 rejected


class StalenessLabel(StrEnum):
    FRESH = "fresh"
    WARM = "warm"
    STALE = "stale"
    DEAD = "dead"
    ABSENT = "absent"

    @property
    def is_usable_for_entry(self) -> bool:
        return self in (StalenessLabel.FRESH, StalenessLabel.WARM)


class BudgetPriority(StrEnum):
    P0_CRITICAL = "p0_critical"  # 100% cap: held-structure exit/mark quotes & startup tier probe
    P1_ORDER = "p1_order"        # 90% cap: pre-submit order quotes & daily core baseline
    P2_SCAN = "p2_scan"          # 80% cap: intraday scans, surfaces & WHAM
    P3_BACKFILL = "p3_backfill"  # 65% cap: EOD /datav2/hist/* history


@dataclass(frozen=True)
class StalenessEnvelope(Generic[T]):
    data: T
    observed_at: datetime | None
    fetched_at: datetime
    age_sec: float | None
    label: StalenessLabel
    source: str
    quote_grade: QuoteGrade
    truncated: bool = False


# Staleness thresholds in seconds: (fresh_le, warm_le, stale_le)
_STALENESS_BANDS_S: dict[str, tuple[float, float, float]] = {
    "live_quotes": (15.0, 45.0, 120.0),
    "live_chain": (30.0, 90.0, 300.0),
    "delayed_quotes": (960.0, 1_800.0, 3_600.0),
    "summaries": (900.0, 2_700.0, 14_400.0),
    "monies": (900.0, 2_700.0, 14_400.0),
    "wham": (3_900.0, 7_200.0, 21_600.0),
    "cores": (21_600.0, 93_600.0, 259_200.0),
    "ivrank": (21_600.0, 93_600.0, 259_200.0),
    "earnings": (21_600.0, 93_600.0, 259_200.0),
    "eod_history": (86_400.0 * 3650, 86_400.0 * 3650, 86_400.0 * 3650),
}


def classify_staleness(
    dataset: str,
    observed_at: datetime | None,
    now: datetime,
    *,
    present: bool = True,
) -> tuple[StalenessLabel, float | None]:
    """Classify dataset age into `fresh | warm | stale | dead | absent` without coercing missing timestamps."""
    if not present:
        return StalenessLabel.ABSENT, None
    if observed_at is None:
        return StalenessLabel.DEAD, None
    obs_utc = utc_datetime(observed_at)
    now_utc = utc_datetime(now)
    age_s = (now_utc - obs_utc).total_seconds()
    # Reject implausible future timestamps (>5s clock skew) as dead per idea_funnel.md
    if age_s < -5.0:
        return StalenessLabel.DEAD, age_s
    clamped_age = max(0.0, age_s)
    fresh_le, warm_le, stale_le = _STALENESS_BANDS_S.get(dataset, (900.0, 2_700.0, 14_400.0))
    if clamped_age <= fresh_le:
        return StalenessLabel.FRESH, clamped_age
    if clamped_age <= warm_le:
        return StalenessLabel.WARM, clamped_age
    if clamped_age <= stale_le:
        return StalenessLabel.STALE, clamped_age
    return StalenessLabel.DEAD, clamped_age


# ---------------------------------------------------------------------------
# Normalised domain models
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class OratsIvRankRow:
    symbol: str
    trade_date: date | None
    iv: float | None              # decimal (e.g. 0.1858)
    iv_rank_1m: float | None      # 0..100
    iv_pct_1m: float | None       # 0..100
    iv_rank_1y: float | None      # 0..100
    iv_pct_1y: float | None       # 0..100
    updated_at: datetime | None


@dataclass(frozen=True)
class OratsSummaryRow:
    symbol: str
    trade_date: date | None
    quote_at: datetime | None
    updated_at: datetime | None
    # Term structure (all decimals)
    iv_10d: float | None
    iv_20d: float | None
    iv_30d: float | None
    iv_60d: float | None
    iv_90d: float | None
    iv_6m: float | None
    iv_1y: float | None
    ex_ern_iv_10d: float | None
    ex_ern_iv_20d: float | None
    ex_ern_iv_30d: float | None
    ex_ern_iv_60d: float | None
    ex_ern_iv_90d: float | None
    ex_ern_iv_6m: float | None
    ex_ern_iv_1y: float | None
    contango: float | None
    fwd_30_20: float | None
    fwd_60_30: float | None
    fwd_90_30: float | None
    fwd_90_60: float | None
    fex_ern_30_20: float | None
    fex_ern_60_30: float | None
    # Skew (all decimals; ORATS dlt75 = 25d OTM put, dlt25 = 25d OTM call)
    skewing: float | None
    r_slp_30: float | None
    r_drv_30: float | None
    dlt5_iv_30d: float | None
    dlt25_iv_30d: float | None
    dlt75_iv_30d: float | None
    dlt95_iv_30d: float | None
    ex_ern_dlt25_iv_30d: float | None
    ex_ern_dlt75_iv_30d: float | None
    put_call_25d_skew: float | None  # ex_ern_dlt75_iv_30d - ex_ern_dlt25_iv_30d
    # Interpolated & flat-forward ratios + event effect
    r_vol_30: float | None
    ffwd_30_20: float | None
    ffwd_60_30: float | None
    fbfwd_30_20: float | None
    fbfwd_60_30: float | None
    implied_move: float | None
    implied_earnings_move: float | None
    iee_earn_effect: float | None
    risk_free_30: float | None
    borrow_30: float | None
    confidence: float | None
    parity_implied_spot: float | None  # diagnostic only; NEVER use as spot


@dataclass(frozen=True)
class OratsHistoricalEarningsMove:
    earn_date: date
    signed_move: float          # decimal signed underlying move (e.g. -0.0642)
    abs_move: float             # decimal absolute move (e.g. 0.0642)
    straddle_pct: float | None  # decimal pre-earnings straddle / spot
    earn_effect: float | None   # decimal earnings effect ratio


@dataclass(frozen=True)
class OratsEarningsDateRow:
    symbol: str
    earn_date: date
    annc_tod: str               # "bmo" | "amc" | "dmh" | "unknown"
    updated_at: datetime | None


@dataclass(frozen=True)
class OratsCoreRow:
    symbol: str
    trade_date: date | None
    updated_at: datetime | None
    # Earnings implied vs realised (all moves in decimal fractions)
    next_ern: date | None
    next_ern_tod: str | None
    next_ern_is_unconfirmed: bool  # True on ORATS cores; require issuer/Finnhub confirmation
    wks_next_ern: float | None
    implied_ern_move: float | None
    abs_avg_ern_move: float | None
    ern_move_stdv: float | None
    implied_ee: float | None
    past_earnings: tuple[OratsHistoricalEarningsMove, ...]
    median_abs_past_ern_move: float | None
    # Implied vs forecast volatility (all vols in decimal fractions)
    iv_20d: float | None
    iv_30d: float | None
    iv_60d: float | None
    ex_ern_iv_20d: float | None
    ex_ern_iv_30d: float | None
    ex_ern_iv_60d: float | None
    # Exact 20-trading-day ex-earnings pair (orIvXern20d vs orFcst20d / orIvFcst20d)
    or_iv_xern_20d: float | None
    or_fcst_20d: float | None
    or_iv_fcst_20d: float | None
    or_fcst_inf: float | None
    fcst_20d_horizon: str  # "20_trading_days_ex_earnings"
    # Exact expiry-matched ATM implied vs forecast vols (M1 / M2) + 30-calendar-day interpolation
    atm_iv_m1: float | None
    atm_fcst_iv_m1: float | None
    dte_m1: int | None
    atm_iv_m2: float | None
    atm_fcst_iv_m2: float | None
    dte_m2: int | None
    fcst_30d_cal: float | None            # populated ONLY when dte_m1 <= 30 <= dte_m2
    fcst_30d_tenor_matched: bool
    fcst_30d_method: str | None           # "interpolated_m1_m2" | "exact_m1" | None
    fcst_r2: float | None
    # Realised / historical volatility (decimals) & percentiles (0..100)
    or_hv_10d: float | None
    or_hv_20d: float | None
    or_hv_60d: float | None
    or_hv_xern_20d: float | None
    cls_hv_20d: float | None
    iv_hv_xern_ratio: float | None
    iv_pctile_1m: float | None            # 0..100
    iv_pctile_1y: float | None            # 0..100
    slope: float | None
    slope_pctile: float | None            # 0..100
    contango: float | None
    # Dividends & unscaled contract liquidity
    div_date: date | None
    div_amt: float | None
    avg_opt_vol_20d: float | None         # contracts/day (NOT divided by 100)
    call_oi: int | None
    put_oi: int | None
    confidence: float | None
    parity_implied_spot: float | None

    @property
    def past_ern_count(self) -> int:
        return len(self.past_earnings)


@dataclass(frozen=True)
class OratsMoniesTermRow:
    symbol: str
    trade_date: date | None
    expiry: date
    quote_at: datetime | None
    atm_iv: float | None
    unadj_vol: float | None
    forecast_atm_vol: float | None  # exact matching-expiry forecast (`monies/forecast.vol50`)
    earn_effect: float | None
    slope: float | None
    deriv: float | None
    vol95: float | None
    vol75: float | None
    vol50: float | None
    vol25: float | None
    vol10: float | None


@dataclass(frozen=True)
class OratsWhamRow:
    symbol: str
    trade_date: date | None
    quote_at: datetime | None
    iv: float | None
    iv_ex_macro: float | None
    macro_share_10d: float | None
    contango_10d: float | None
    hv: float | None
    event_days: tuple[dict[str, Any], ...]
    calendar: tuple[tuple[date, str | None, str | None], ...] = ()


@dataclass(frozen=True)
class OratsStrikeQuote:
    symbol: str                          # compact OCC (e.g. AAPL261218P00200000)
    underlying: str
    expiry: date
    option_type: Literal["call", "put"]
    strike: float
    dte: int
    bid: float | None
    ask: float | None
    bid_size: int | None
    ask_size: int | None
    opt_value: float | None              # ORATS smoothed theoretical value
    bid_iv: float | None                 # decimal
    mid_iv: float | None                 # decimal
    ask_iv: float | None                 # decimal
    smv_vol: float | None                # decimal ORATS smoothed surface vol
    delta: float | None                  # normalised: call in [0, 1], put in [-1, 0]
    gamma: float | None
    theta: float | None
    vega: float | None
    rho: float | None
    driftless_theta: float | None
    open_interest: int | None
    volume: int | None
    quote_at: datetime | None            # ORATS `quoteDate` (never `updatedAt`)
    updated_at: datetime | None
    quote_grade: QuoteGrade
    source: str
    parity_implied_spot: float | None = None

    def to_contract_quote(self, *, grade_override: QuoteGrade | None = None) -> ContractQuote:
        """Convert into `options_policy.ContractQuote`, populating Slice A optional fields when present."""
        effective_grade = grade_override if grade_override is not None else self.quote_grade
        iv_val = self.smv_vol if self.smv_vol is not None else self.mid_iv
        kwargs: dict[str, Any] = {
            "symbol": self.symbol,
            "underlying": self.underlying,
            "expiry": self.expiry,
            "type": self.option_type,
            "strike": self.strike,
            "bid": self.bid,
            "ask": self.ask,
            "quote_at": self.quote_at,
            "open_interest": self.open_interest,
            "delta": self.delta,
            "iv": iv_val,
        }
        has_orats_greeks = self.delta is not None or iv_val is not None
        optional_candidates = {
            "grade": effective_grade.value if hasattr(effective_grade, "value") else str(effective_grade),
            "source": self.source,
            "greeks_source": "orats" if has_orats_greeks else None,
            "gamma": self.gamma,
            "theta": self.theta,
            "vega": self.vega,
            "rho": self.rho,
            "volume": self.volume,
            "bid_size": self.bid_size,
            "ask_size": self.ask_size,
            "theo": self.opt_value,
        }
        live_fields = {f.name for f in dataclasses.fields(ContractQuote)}
        for field_name, val in optional_candidates.items():
            if field_name in live_fields:
                kwargs[field_name] = val
        return ContractQuote(**kwargs)


# ---------------------------------------------------------------------------
# THE ONE NORMALISER (R7: percent/decimal + put-delta sign traps in one place)
# ---------------------------------------------------------------------------
def _clean_str(raw: Any, *, max_len: int = 64) -> str:
    if raw is None:
        return ""
    cleaned = _CONTROL_RE.sub("", str(raw)).strip()
    return cleaned[:max_len]


def _clean_symbol(raw: Any) -> str | None:
    sym = _clean_str(raw, max_len=12).upper()
    if not sym or not _SYMBOL_RE.match(sym):
        return None
    return sym


def _finite_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            val = float(s)
        except ValueError:
            return None
    elif isinstance(raw, (int, float)):
        val = float(raw)
    else:
        return None
    if not math.isfinite(val):
        return None
    return val


def _nonneg_int(raw: Any) -> int | None:
    val = _finite_float(raw)
    if val is None or val < 0:
        return None
    return int(round(val))


def pct_to_decimal(raw: Any, *, allow_negative: bool = False, max_abs: float = 10.0) -> float | None:
    """Convert an ORATS percentage-scaled value (`18.58` -> `0.1858`) to decimal fraction."""
    val = _finite_float(raw)
    if val is None:
        return None
    dec = val / 100.0
    if not allow_negative and dec < 0.0:
        return None
    if abs(dec) > max_abs:
        return None
    return dec


def as_decimal_vol(raw: Any, *, allow_zero: bool = False, max_vol: float = 10.0) -> float | None:
    """Validate an already-decimal ORATS volatility (`0.1858`), rejecting NaN/Inf/out-of-range."""
    val = _finite_float(raw)
    if val is None:
        return None
    if allow_zero:
        if val < 0.0:
            return None
    elif val <= 0.0:
        return None
    if val > max_vol:
        return None
    return val


def as_decimal_signed(raw: Any, *, max_abs: float = 10.0) -> float | None:
    val = _finite_float(raw)
    if val is None or abs(val) > max_abs:
        return None
    return val


def as_percentile_0_100(raw: Any) -> float | None:
    """Validate an ORATS rank/percentile on `[0.0, 100.0]` (never divide by 100)."""
    val = _finite_float(raw)
    if val is None:
        return None
    if val < -1e-6 or val > 100.000001:
        return None
    return min(100.0, max(0.0, val))


def normalize_option_delta(
    raw_delta: Any,
    option_type: str,
    *,
    dte: int | None = None,
    div_yield: float = 0.0,
) -> float | None:
    """Normalise ORATS option delta so Calls are in `[0, 1]` and Puts are in `[-1, 0]`.

    ORATS `/datav2/*/strikes` and `/datav2/*/strikes/options` emit the Call BSM delta
    (`0 <= delta <= 1`) even when `optionType == "Put"` (e.g., `0.644544` for an OTM put
    whose true put delta is `-0.355456`). By BSM put-call parity:
        delta_put = delta_call - exp(-q * T)
    If `raw_delta` is already negative (`-1 <= raw_delta < 0`), it is preserved idempotently.
    """
    val = _finite_float(raw_delta)
    if val is None:
        return None
    kind = _clean_str(option_type, max_len=8).lower()
    if kind in ("c", "call"):
        if val < -0.02 or val > 1.02:
            return None
        return min(1.0, max(0.0, val))
    if kind in ("p", "put"):
        if -1.02 <= val < 0.0:
            return max(-1.0, min(0.0, val))
        if 0.0 <= val <= 1.02:
            q = max(0.0, _finite_float(div_yield) or 0.0)
            t_years = max(0, int(dte or 0)) / 365.0
            discount = math.exp(-q * t_years)
            put_delta = val - discount
            return max(-1.0, min(0.0, put_delta))
        return None
    return None


def _parse_date(raw: Any) -> date | None:
    s = _clean_str(raw, max_len=32)
    if not s or s.startswith("0000"):
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _parse_ts(raw: Any) -> datetime | None:
    s = _clean_str(raw, max_len=40)
    if not s or s.startswith("0000"):
        return None
    # ORATS emits `2026-11-24T14:35:10Z` or `2026-11-24 14:35:10` (UTC)
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return None
    norm = s.replace(" ", "T")
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    elif "+" not in norm[10:] and "-" not in norm[10:]:
        norm = norm + "+00:00"
    try:
        return utc_datetime(norm)
    except ValueError:
        return None


def _normalize_tod(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        code = int(raw)
        # ORATS TOD codes: 2 / 1100 = Before open, 3 / 1630 = After close, 4 = During market, 1 = Unknown
        return {2: "bmo", 1100: "bmo", 3: "amc", 1630: "amc", 4: "dmh", 1: "unknown"}.get(code, "unknown")
    s = _clean_str(raw, max_len=24).lower()
    if not s:
        return None
    if s in {"bmo", "before", "pre", "premarket", "before open", "2", "1100"}:
        return "bmo"
    if s in {"amc", "after", "post", "afterhours", "after close", "3", "1630"}:
        return "amc"
    if s in {"dmh", "during", "intraday", "4"}:
        return "dmh"
    return "unknown"


def normalize_ivrank_row(raw: Mapping[str, Any]) -> OratsIvRankRow | None:
    sym = _clean_symbol(raw.get("ticker"))
    if not sym:
        return None
    return OratsIvRankRow(
        symbol=sym,
        trade_date=_parse_date(raw.get("tradeDate")),
        iv=pct_to_decimal(raw.get("iv")),
        iv_rank_1m=as_percentile_0_100(raw.get("ivRank1m")),
        iv_pct_1m=as_percentile_0_100(raw.get("ivPct1m")),
        iv_rank_1y=as_percentile_0_100(raw.get("ivRank1y")),
        iv_pct_1y=as_percentile_0_100(raw.get("ivPct1y")),
        updated_at=_parse_ts(raw.get("updatedAt")),
    )


def normalize_summary_row(raw: Mapping[str, Any]) -> OratsSummaryRow | None:
    sym = _clean_symbol(raw.get("ticker"))
    if not sym:
        return None
    ex_dlt25 = as_decimal_vol(raw.get("exErnDlt25Iv30d"))
    ex_dlt75 = as_decimal_vol(raw.get("exErnDlt75Iv30d"))
    dlt25 = as_decimal_vol(raw.get("dlt25Iv30d"))
    dlt75 = as_decimal_vol(raw.get("dlt75Iv30d"))
    if ex_dlt75 is not None and ex_dlt25 is not None:
        skew_25d: float | None = ex_dlt75 - ex_dlt25
    elif dlt75 is not None and dlt25 is not None:
        skew_25d = dlt75 - dlt25
    else:
        skew_25d = None

    parity_spot = _finite_float(raw.get("stockPrice"))
    if parity_spot is not None and parity_spot <= 0:
        parity_spot = None

    return OratsSummaryRow(
        symbol=sym,
        trade_date=_parse_date(raw.get("tradeDate")),
        quote_at=_parse_ts(raw.get("quoteDate")),
        updated_at=_parse_ts(raw.get("updatedAt")),
        iv_10d=as_decimal_vol(raw.get("iv10d")),
        iv_20d=as_decimal_vol(raw.get("iv20d")),
        iv_30d=as_decimal_vol(raw.get("iv30d")),
        iv_60d=as_decimal_vol(raw.get("iv60d")),
        iv_90d=as_decimal_vol(raw.get("iv90d")),
        iv_6m=as_decimal_vol(raw.get("iv6m")),
        iv_1y=as_decimal_vol(raw.get("iv1y")),
        ex_ern_iv_10d=as_decimal_vol(raw.get("exErnIv10d")),
        ex_ern_iv_20d=as_decimal_vol(raw.get("exErnIv20d")),
        ex_ern_iv_30d=as_decimal_vol(raw.get("exErnIv30d")),
        ex_ern_iv_60d=as_decimal_vol(raw.get("exErnIv60d")),
        ex_ern_iv_90d=as_decimal_vol(raw.get("exErnIv90d")),
        ex_ern_iv_6m=as_decimal_vol(raw.get("exErnIv6m")),
        ex_ern_iv_1y=as_decimal_vol(raw.get("exErnIv1y")),
        contango=as_decimal_signed(raw.get("contango"), max_abs=50.0),
        fwd_30_20=as_decimal_vol(raw.get("fwd30_20"), allow_zero=True),
        fwd_60_30=as_decimal_vol(raw.get("fwd60_30"), allow_zero=True),
        fwd_90_30=as_decimal_vol(raw.get("fwd90_30"), allow_zero=True),
        fwd_90_60=as_decimal_vol(raw.get("fwd90_60"), allow_zero=True),
        fex_ern_30_20=as_decimal_vol(raw.get("fexErn30_20"), allow_zero=True),
        fex_ern_60_30=as_decimal_vol(raw.get("fexErn60_30"), allow_zero=True),
        skewing=as_decimal_signed(raw.get("skewing"), max_abs=50.0),
        r_slp_30=as_decimal_signed(raw.get("rSlp30"), max_abs=50.0),
        r_drv_30=as_decimal_signed(raw.get("rDrv30"), max_abs=50.0),
        dlt5_iv_30d=as_decimal_vol(raw.get("dlt5Iv30d")),
        dlt25_iv_30d=dlt25,
        dlt75_iv_30d=dlt75,
        dlt95_iv_30d=as_decimal_vol(raw.get("dlt95Iv30d")),
        ex_ern_dlt25_iv_30d=ex_dlt25,
        ex_ern_dlt75_iv_30d=ex_dlt75,
        put_call_25d_skew=skew_25d,
        r_vol_30=as_decimal_vol(raw.get("rVol30")),
        ffwd_30_20=as_decimal_vol(raw.get("ffwd30_20"), allow_zero=True),
        ffwd_60_30=as_decimal_vol(raw.get("ffwd60_30"), allow_zero=True),
        fbfwd_30_20=as_decimal_signed(raw.get("fbfwd30_20"), max_abs=50.0),
        fbfwd_60_30=as_decimal_signed(raw.get("fbfwd60_30"), max_abs=50.0),
        implied_move=as_decimal_vol(raw.get("impliedMove"), allow_zero=True),
        implied_earnings_move=as_decimal_vol(raw.get("impliedEarningsMove"), allow_zero=True),
        iee_earn_effect=as_decimal_signed(raw.get("ieeEarnEffect"), max_abs=50.0),
        risk_free_30=as_decimal_signed(raw.get("riskFree30"), max_abs=1.0),
        borrow_30=as_decimal_signed(raw.get("borrow30"), max_abs=5.0),
        confidence=_finite_float(raw.get("confidence")),
        parity_implied_spot=parity_spot,
    )


def normalize_core_row(raw: Mapping[str, Any]) -> OratsCoreRow | None:
    sym = _clean_symbol(raw.get("ticker"))
    if not sym:
        return None

    past: list[OratsHistoricalEarningsMove] = []
    for idx in range(1, 13):
        ed = _parse_date(raw.get(f"ernDate{idx}"))
        mv = pct_to_decimal(raw.get(f"ernMv{idx}"), allow_negative=True)
        if ed is None or mv is None:
            continue
        stra = pct_to_decimal(raw.get(f"ernStraPct{idx}"), allow_negative=False)
        eff = pct_to_decimal(raw.get(f"ernEffct{idx}"), allow_negative=True, max_abs=50.0)
        past.append(
            OratsHistoricalEarningsMove(
                earn_date=ed,
                signed_move=mv,
                abs_move=abs(mv),
                straddle_pct=stra,
                earn_effect=eff,
            )
        )
    past.sort(key=lambda r: r.earn_date, reverse=True)
    median_abs = statistics.median(r.abs_move for r in past) if past else None

    dte_m1 = _nonneg_int(raw.get("dtExM1"))
    dte_m2 = _nonneg_int(raw.get("dtExM2"))
    fcst_m1 = pct_to_decimal(raw.get("atmFcstIvM1"))
    fcst_m2 = pct_to_decimal(raw.get("atmFcstIvM2"))

    # Genuine 30-calendar-day forecast interpolation ONLY when bracketed by M1 and M2
    fcst_30d_cal: float | None = None
    fcst_30d_matched = False
    fcst_30d_method: str | None = None
    if dte_m1 == 30 and fcst_m1 is not None:
        fcst_30d_cal = fcst_m1
        fcst_30d_matched = True
        fcst_30d_method = "exact_m1"
    elif (
        dte_m1 is not None
        and dte_m2 is not None
        and fcst_m1 is not None
        and fcst_m2 is not None
        and dte_m1 <= 30 <= dte_m2
        and dte_m2 > dte_m1
    ):
        weight = (30.0 - dte_m1) / float(dte_m2 - dte_m1)
        # Variance-linear interpolation across calendar time
        t1 = max(1.0, float(dte_m1))
        t2 = float(dte_m2)
        var_m1 = (fcst_m1**2) * t1
        var_m2 = (fcst_m2**2) * t2
        var_30 = var_m1 + weight * (var_m2 - var_m1)
        if var_30 > 0.0:
            fcst_30d_cal = math.sqrt(var_30 / 30.0)
            fcst_30d_matched = True
            fcst_30d_method = "interpolated_m1_m2"

    avg_vol = _finite_float(raw.get("avgOptVolu20d"))
    if avg_vol is not None and avg_vol < 0.0:
        avg_vol = None

    div_amt = _finite_float(raw.get("divAmt"))
    if div_amt is not None and div_amt < 0.0:
        div_amt = None

    parity_spot = _finite_float(raw.get("stockPrice") if "stockPrice" in raw else raw.get("pxAtmIv"))
    if parity_spot is not None and parity_spot <= 0.0:
        parity_spot = None

    return OratsCoreRow(
        symbol=sym,
        trade_date=_parse_date(raw.get("tradeDate")),
        updated_at=_parse_ts(raw.get("updatedAt")),
        next_ern=_parse_date(raw.get("nextErn")),
        next_ern_tod=_normalize_tod(raw.get("nextErnTod")),
        next_ern_is_unconfirmed=True,
        wks_next_ern=_finite_float(raw.get("wksNextErn")),
        implied_ern_move=pct_to_decimal(raw.get("impErnMv")),
        abs_avg_ern_move=pct_to_decimal(raw.get("absAvgErnMv")),
        ern_move_stdv=pct_to_decimal(raw.get("ernMvStdv")),
        implied_ee=pct_to_decimal(raw.get("impliedEe"), allow_negative=True, max_abs=50.0),
        past_earnings=tuple(past),
        median_abs_past_ern_move=median_abs,
        iv_20d=pct_to_decimal(raw.get("iv20d")),
        iv_30d=pct_to_decimal(raw.get("iv30d")),
        iv_60d=pct_to_decimal(raw.get("iv60d")),
        ex_ern_iv_20d=pct_to_decimal(raw.get("exErnIv20d")),
        ex_ern_iv_30d=pct_to_decimal(raw.get("exErnIv30d")),
        ex_ern_iv_60d=pct_to_decimal(raw.get("exErnIv60d")),
        or_iv_xern_20d=pct_to_decimal(raw.get("orIvXern20d")),
        or_fcst_20d=pct_to_decimal(raw.get("orFcst20d")),
        or_iv_fcst_20d=pct_to_decimal(raw.get("orIvFcst20d")),
        or_fcst_inf=pct_to_decimal(raw.get("orFcstInf")),
        fcst_20d_horizon="20_trading_days_ex_earnings",
        atm_iv_m1=pct_to_decimal(raw.get("atmIvM1")),
        atm_fcst_iv_m1=fcst_m1,
        dte_m1=dte_m1,
        atm_iv_m2=pct_to_decimal(raw.get("atmIvM2")),
        atm_fcst_iv_m2=fcst_m2,
        dte_m2=dte_m2,
        fcst_30d_cal=fcst_30d_cal,
        fcst_30d_tenor_matched=fcst_30d_matched,
        fcst_30d_method=fcst_30d_method,
        fcst_r2=_finite_float(raw.get("fcstR2")),
        or_hv_10d=pct_to_decimal(raw.get("orHv10d")),
        or_hv_20d=pct_to_decimal(raw.get("orHv20d")),
        or_hv_60d=pct_to_decimal(raw.get("orHv60d")),
        or_hv_xern_20d=pct_to_decimal(raw.get("orHvXern20d")),
        cls_hv_20d=pct_to_decimal(raw.get("clsHv20d")),
        iv_hv_xern_ratio=as_decimal_signed(raw.get("ivHvXernRatio"), max_abs=50.0),
        iv_pctile_1m=as_percentile_0_100(raw.get("ivPctile1m")),
        iv_pctile_1y=as_percentile_0_100(raw.get("ivPctile1y")),
        slope=as_decimal_signed(raw.get("slope"), max_abs=50.0),
        slope_pctile=as_percentile_0_100(raw.get("slopepctile")),
        contango=as_decimal_signed(raw.get("contango"), max_abs=50.0),
        div_date=_parse_date(raw.get("divDate")),
        div_amt=div_amt,
        avg_opt_vol_20d=avg_vol,
        call_oi=_nonneg_int(raw.get("cOi")),
        put_oi=_nonneg_int(raw.get("pOi")),
        confidence=_finite_float(raw.get("confidence")),
        parity_implied_spot=parity_spot,
    )


def normalize_monies_pair(
    implied_raw: Mapping[str, Any],
    forecast_raw: Mapping[str, Any] | None = None,
) -> OratsMoniesTermRow | None:
    sym = _clean_symbol(implied_raw.get("ticker"))
    expiry = _parse_date(implied_raw.get("expirDate"))
    if not sym or expiry is None:
        return None
    fcst_atm = as_decimal_vol(forecast_raw.get("vol50")) if forecast_raw is not None else None
    return OratsMoniesTermRow(
        symbol=sym,
        trade_date=_parse_date(implied_raw.get("tradeDate")),
        expiry=expiry,
        quote_at=_parse_ts(implied_raw.get("quoteDate")) or _parse_ts(implied_raw.get("updatedAt")),
        atm_iv=as_decimal_vol(implied_raw.get("atmiv")),
        unadj_vol=as_decimal_vol(implied_raw.get("unadjVol")),
        forecast_atm_vol=fcst_atm,
        earn_effect=as_decimal_signed(implied_raw.get("earnEffect"), max_abs=50.0),
        slope=as_decimal_signed(implied_raw.get("slope"), max_abs=50.0),
        deriv=as_decimal_signed(implied_raw.get("deriv"), max_abs=50.0),
        vol95=as_decimal_vol(implied_raw.get("vol95")),
        vol75=as_decimal_vol(implied_raw.get("vol75")),
        vol50=as_decimal_vol(implied_raw.get("vol50")),
        vol25=as_decimal_vol(implied_raw.get("vol25")),
        vol10=as_decimal_vol(implied_raw.get("vol10")),
    )


def normalize_wham_row(raw: Mapping[str, Any]) -> OratsWhamRow | None:
    sym = _clean_symbol(raw.get("ticker"))
    if not sym:
        return None
    events_raw = raw.get("eventDays")
    events: list[dict[str, Any]] = []
    if isinstance(events_raw, list):
        for item in events_raw[:64]:
            if isinstance(item, dict):
                events.append({ _clean_str(k, max_len=32): item[k] for k in list(item)[:16] })
    # The separate calendar lists weekdays (including labelled holidays).
    # eventDays is a priced subset, so it cannot establish absence of releases.
    calendar = []
    calendar_raw = raw.get("calendar")
    if isinstance(calendar_raw, list) and 0 < len(calendar_raw) <= 64:
        for item in calendar_raw:
            day = _parse_date(item.get("date")) if isinstance(item, dict) else None
            if day is None or "eventType" not in item:
                calendar.clear()
                break
            kind, when = item["eventType"], item.get("timeEt")
            if ((kind is not None and (not isinstance(kind, str) or len(kind) > 32))
                    or (when is not None and (not isinstance(when, str) or len(when) > 5))):
                calendar.clear()
                break
            calendar.append((day, kind, when))
    return OratsWhamRow(
        symbol=sym,
        trade_date=_parse_date(raw.get("tradeDate")),
        quote_at=_parse_ts(raw.get("quoteDate")) or _parse_ts(raw.get("updatedAt")),
        iv=as_decimal_vol(raw.get("iv")),
        iv_ex_macro=as_decimal_vol(raw.get("ivExMacro")),
        macro_share_10d=as_decimal_signed(raw.get("macroShare10d"), max_abs=10.0),
        contango_10d=as_decimal_signed(raw.get("contango10d"), max_abs=50.0),
        hv=as_decimal_vol(raw.get("hv")),
        event_days=tuple(events),
        calendar=tuple(calendar),
    )


def _quote_price(raw: Any) -> float | None:
    val = _finite_float(raw)
    if val is None or val < 0.0:
        return None
    return val


def normalize_paired_strike_row(
    raw: Mapping[str, Any],
    *,
    tier: OratsTier,
    div_yield: float = 0.0,
) -> tuple[OratsStrikeQuote, OratsStrikeQuote] | None:
    """Split an ORATS paired strike row (`/datav2/*/strikes*`) into Call and Put quotes."""
    underlying = _clean_symbol(raw.get("ticker"))
    expiry = _parse_date(raw.get("expirDate"))
    strike = _finite_float(raw.get("strike"))
    if not underlying or expiry is None or strike is None or strike <= 0.0:
        return None

    dte = _nonneg_int(raw.get("dte"))
    if dte is None:
        td = _parse_date(raw.get("tradeDate"))
        dte = max(0, (expiry - td).days) if td is not None else 0

    quote_at = _parse_ts(raw.get("quoteDate"))
    updated_at = _parse_ts(raw.get("updatedAt"))
    smv = as_decimal_vol(raw.get("smvVol"))
    gamma = _finite_float(raw.get("gamma"))
    theta = _finite_float(raw.get("theta"))
    vega = _finite_float(raw.get("vega"))
    rho = _finite_float(raw.get("rho"))
    d_theta = _finite_float(raw.get("driftlessTheta"))
    parity_spot = _finite_float(raw.get("stockPrice") if "stockPrice" in raw else raw.get("spotPrice"))
    if parity_spot is not None and parity_spot <= 0.0:
        parity_spot = None

    call_occ = _clean_str(raw.get("callSymbol"), max_len=24).upper()
    if not _OCC_RE.match(call_occ):
        call_occ = occ_symbol(underlying, expiry, "call", strike)
    put_occ = _clean_str(raw.get("putSymbol"), max_len=24).upper()
    if not _OCC_RE.match(put_occ):
        put_occ = occ_symbol(underlying, expiry, "put", strike)

    call_bid = _quote_price(raw.get("callBidPrice"))
    call_ask = _quote_price(raw.get("callAskPrice"))
    put_bid = _quote_price(raw.get("putBidPrice"))
    put_ask = _quote_price(raw.get("putAskPrice"))

    source = f"orats_{tier.value}"
    call_grade = _grade_for_orats_leg(tier, call_bid, call_ask)
    put_grade = _grade_for_orats_leg(tier, put_bid, put_ask)

    raw_delta = raw.get("delta")
    call_delta = normalize_option_delta(raw_delta, "call", dte=dte, div_yield=div_yield)
    put_delta = normalize_option_delta(raw_delta, "put", dte=dte, div_yield=div_yield)

    call_quote = OratsStrikeQuote(
        symbol=call_occ,
        underlying=underlying,
        expiry=expiry,
        option_type="call",
        strike=strike,
        dte=dte,
        bid=call_bid,
        ask=call_ask,
        bid_size=_nonneg_int(raw.get("callBidSize")),
        ask_size=_nonneg_int(raw.get("callAskSize")),
        opt_value=_quote_price(raw.get("callValue")),
        bid_iv=as_decimal_vol(raw.get("callBidIv"), allow_zero=True),
        mid_iv=as_decimal_vol(raw.get("callMidIv"), allow_zero=True),
        ask_iv=as_decimal_vol(raw.get("callAskIv"), allow_zero=True),
        smv_vol=smv,
        delta=call_delta,
        gamma=gamma,
        theta=theta,
        vega=vega,
        rho=rho,
        driftless_theta=d_theta,
        open_interest=_nonneg_int(raw.get("callOpenInterest")),
        volume=_nonneg_int(raw.get("callVolume")),
        quote_at=quote_at,
        updated_at=updated_at,
        quote_grade=call_grade,
        source=source,
        parity_implied_spot=parity_spot,
    )
    put_quote = OratsStrikeQuote(
        symbol=put_occ,
        underlying=underlying,
        expiry=expiry,
        option_type="put",
        strike=strike,
        dte=dte,
        bid=put_bid,
        ask=put_ask,
        bid_size=_nonneg_int(raw.get("putBidSize")),
        ask_size=_nonneg_int(raw.get("putAskSize")),
        opt_value=_quote_price(raw.get("putValue")),
        bid_iv=as_decimal_vol(raw.get("putBidIv"), allow_zero=True),
        mid_iv=as_decimal_vol(raw.get("putMidIv"), allow_zero=True),
        ask_iv=as_decimal_vol(raw.get("putAskIv"), allow_zero=True),
        smv_vol=smv,
        delta=put_delta,
        gamma=gamma,
        theta=theta,
        vega=vega,
        rho=None,  # paired ORATS strike row carries call rho only
        driftless_theta=d_theta,
        open_interest=_nonneg_int(raw.get("putOpenInterest")),
        volume=_nonneg_int(raw.get("putVolume")),
        quote_at=quote_at,
        updated_at=updated_at,
        quote_grade=put_grade,
        source=source,
        parity_implied_spot=parity_spot,
    )
    return call_quote, put_quote


def normalize_option_row(
    raw: Mapping[str, Any],
    *,
    tier: OratsTier,
    div_yield: float = 0.0,
) -> OratsStrikeQuote | None:
    """Normalise a single-contract row from `/datav2/*/strikes/options` (fixing Put delta sign)."""
    occ_raw = _clean_str(raw.get("optionSymbol"), max_len=24).replace(" ", "").upper()
    parsed = parse_occ(occ_raw) if _OCC_RE.match(occ_raw) else None

    underlying = _clean_symbol(raw.get("ticker")) or (parsed.underlying if parsed else None)
    expiry = _parse_date(raw.get("expirDate")) or (parsed.expiry if parsed else None)
    strike = _finite_float(raw.get("strike"))
    if strike is None and parsed is not None:
        strike = parsed.strike

    opt_type_raw = _clean_str(raw.get("optionType"), max_len=8).lower()
    if opt_type_raw in ("c", "call"):
        opt_type: Literal["call", "put"] = "call"
    elif opt_type_raw in ("p", "put"):
        opt_type = "put"
    elif parsed is not None:
        opt_type = "call" if parsed.type == "call" else "put"
    else:
        return None

    if not underlying or expiry is None or strike is None or strike <= 0.0:
        return None

    canonical_occ = occ_raw if _OCC_RE.match(occ_raw) else occ_symbol(underlying, expiry, opt_type, strike)
    dte = _nonneg_int(raw.get("dte"))
    if dte is None:
        td = _parse_date(raw.get("tradeDate"))
        dte = max(0, (expiry - td).days) if td is not None else 0

    bid = _quote_price(raw.get("bidPrice"))
    ask = _quote_price(raw.get("askPrice"))
    grade = _grade_for_orats_leg(tier, bid, ask)
    delta = normalize_option_delta(raw.get("delta"), opt_type, dte=dte, div_yield=div_yield)

    parity_spot = _finite_float(raw.get("stockPrice") if "stockPrice" in raw else raw.get("spotPrice"))
    if parity_spot is not None and parity_spot <= 0.0:
        parity_spot = None

    return OratsStrikeQuote(
        symbol=canonical_occ,
        underlying=underlying,
        expiry=expiry,
        option_type=opt_type,
        strike=strike,
        dte=dte,
        bid=bid,
        ask=ask,
        bid_size=_nonneg_int(raw.get("bidSize")),
        ask_size=_nonneg_int(raw.get("askSize")),
        opt_value=_quote_price(raw.get("optValue")),
        bid_iv=as_decimal_vol(raw.get("bidIv"), allow_zero=True),
        mid_iv=as_decimal_vol(raw.get("midIv"), allow_zero=True),
        ask_iv=as_decimal_vol(raw.get("askIv"), allow_zero=True),
        smv_vol=as_decimal_vol(raw.get("optSmvVol") if raw.get("optSmvVol") is not None else raw.get("smvVol")),
        delta=delta,
        gamma=_finite_float(raw.get("gamma")),
        theta=_finite_float(raw.get("theta")),
        vega=_finite_float(raw.get("vega")),
        rho=_finite_float(raw.get("rho")),
        driftless_theta=_finite_float(raw.get("driftlessTheta")),
        open_interest=_nonneg_int(raw.get("openInterest")),
        volume=_nonneg_int(raw.get("volume")),
        quote_at=_parse_ts(raw.get("quoteDate")),
        updated_at=_parse_ts(raw.get("updatedAt")),
        quote_grade=grade,
        source=f"orats_{tier.value}",
        parity_implied_spot=parity_spot,
    )


def _grade_for_orats_leg(tier: OratsTier, bid: float | None, ask: float | None) -> QuoteGrade:
    if bid is None or ask is None:
        return QuoteGrade.UNAVAILABLE
    if tier is OratsTier.LIVE_OPRA:
        return QuoteGrade.REALTIME
    if tier is OratsTier.DELAYED:
        return QuoteGrade.DELAYED
    return QuoteGrade.UNAVAILABLE


# ---------------------------------------------------------------------------
# Slice A VolInputs adapter (`INTERFACES.md` §7 + v1.3 item 7)
# ---------------------------------------------------------------------------
def to_vol_inputs(
    core: OratsCoreRow | None = None,
    summary: OratsSummaryRow | None = None,
    ivrank: OratsIvRankRow | None = None,
    *,
    confirmed_next_earn: date | None = None,
    confirmed_next_earn_tod: str | None = None,
    allow_unconfirmed_next_earn: bool = False,
    asof: datetime | None = None,
) -> VolInputs | None:
    """Build Slice A's `VolInputs` with normalised decimals, `[0, 100]` percentile, and unscaled volume."""
    if core is None and summary is None and ivrank is None:
        return None

    # Resolve live `VolInputs` class if Slice A loaded after module import
    vol_cls: Any = VolInputs
    try:
        from stock_agent.options_select import VolInputs as _SliceAVolInputs

        vol_cls = _SliceAVolInputs
    except ImportError:
        pass

    timestamps = [
        ts
        for ts in (
            summary.quote_at if summary else None,
            summary.updated_at if summary else None,
            ivrank.updated_at if ivrank else None,
            core.updated_at if core else None,
            asof,
        )
        if ts is not None
    ]
    resolved_asof = utc_datetime(max(timestamps)) if timestamps else utc_datetime(datetime.now(UTC))

    iv_pct_1y = (
        ivrank.iv_pct_1y
        if (ivrank is not None and ivrank.iv_pct_1y is not None)
        else (core.iv_pctile_1y if core is not None else None)
    )
    iv30 = (
        summary.iv_30d
        if (summary is not None and summary.iv_30d is not None)
        else (core.iv_30d if core is not None else None)
    )
    hv20 = core.or_hv_20d if core is not None else None
    fcst_atm_iv: float | None = None
    if core is not None:
        if core.fcst_30d_tenor_matched and core.fcst_30d_cal is not None:
            fcst_atm_iv = core.fcst_30d_cal
        else:
            fcst_atm_iv = core.atm_fcst_iv_m1

    implied_earn_move = (
        summary.implied_earnings_move
        if (summary is not None and summary.implied_earnings_move is not None)
        else (core.implied_ern_move if core is not None else None)
    )
    hist_earn_move: float | None = None
    if core is not None:
        hist_earn_move = (
            core.median_abs_past_ern_move
            if core.median_abs_past_ern_move is not None
            else core.abs_avg_ern_move
        )

    ex_ern_iv20 = (
        summary.ex_ern_iv_20d
        if (summary is not None and summary.ex_ern_iv_20d is not None)
        else (core.ex_ern_iv_20d if core is not None else None)
    )
    ex_ern_iv60 = (
        summary.ex_ern_iv_60d
        if (summary is not None and summary.ex_ern_iv_60d is not None)
        else (core.ex_ern_iv_60d if core is not None else None)
    )
    avg_opt_vol_20d = core.avg_opt_vol_20d if core is not None else None

    if confirmed_next_earn is not None:
        next_earn: date | None = confirmed_next_earn
        next_earn_tod: str | None = (
            confirmed_next_earn_tod
            if confirmed_next_earn_tod is not None
            else (core.next_ern_tod if core else None)
        )
    elif allow_unconfirmed_next_earn and core is not None:
        next_earn = core.next_ern
        next_earn_tod = core.next_ern_tod
    else:
        next_earn = None
        next_earn_tod = None

    supported = {f.name for f in dataclasses.fields(vol_cls)}
    payload: dict[str, Any] = {
        "iv_pct_1y": iv_pct_1y,
        "iv30": iv30,
        "hv20": hv20,
        "fcst_atm_iv": fcst_atm_iv,
        "implied_earn_move": implied_earn_move,
        "next_earn": next_earn,
        "next_earn_tod": next_earn_tod,
        "asof": resolved_asof,
        "hist_earn_move": hist_earn_move,
        "ex_ern_iv20": ex_ern_iv20,
        "ex_ern_iv60": ex_ern_iv60,
        "avg_opt_vol_20d": avg_opt_vol_20d,
    }
    return vol_cls(**{k: v for k, v in payload.items() if k in supported})


# ---------------------------------------------------------------------------
# Quote-grade resolution (`OPTIONS_DESK_PLAN.md` R2 + `INTERFACES.md` §5)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class QuoteGradeDecision:
    grade: QuoteGrade
    quote_source: str                  # "alpaca_opra" | "orats_live" | "orats_delayed" | "alpaca_indicative" | "none"
    has_orats_greeks: bool             # True when ORATS greeks/IV are available & fresh/warm
    may_open: bool                     # R2 gate result
    probation_size_only: bool          # True when grade != REALTIME in paper mode (1 lot max)
    may_promote_above_probation: bool  # True iff grade == REALTIME and may_open
    card_label: str | None             # "delayed quotes" on delayed/indicative opens per R2
    reason: str                        # "ok" | "live_requires_realtime" | "needs_orats_greeks" | "quotes_unavailable"


def resolve_quote_grade(
    *,
    mode: str = "paper",
    alpaca_opra_entitled: bool = False,
    alpaca_indicative_available: bool = True,
    orats_tier: OratsTier = OratsTier.UNAVAILABLE,
    orats_greeks_usable: bool | None = None,
    needs_greeks: bool = False,
    leg_grades: Iterable[QuoteGrade] | None = None,
) -> QuoteGradeDecision:
    """Resolve effective `QuoteGrade` and R2 trading permissions from Alpaca + ORATS entitlements.

    R2 rules (`OPTIONS_DESK_PLAN.md`):
    - `realtime` = Alpaca OPRA OR ORATS Live with OPRA signed (`OratsTier.LIVE_OPRA`).
    - `delayed` = ORATS Delayed (`OratsTier.DELAYED`).
    - `indicative` = Alpaca free indicative feed.
    - When `leg_grades` is supplied, the structure grade is `weakest(leg_grades)`.
    - Live money (any `mode` other than `"paper"`): `realtime` is hard-coded required for every open.
    - Paper mode: Wave 1 families may open on `delayed` / `indicative` at probation size only (1 lot)
      with `"delayed quotes"` label; credit families & condors (`needs_greeks=True`) additionally
      require usable ORATS greeks/IV (never local Black-Scholes fallback for selection).
    """
    if orats_greeks_usable is None:
        has_greeks = orats_tier in (OratsTier.LIVE_OPRA, OratsTier.LIVE_DERIVED, OratsTier.DELAYED)
    else:
        has_greeks = bool(orats_greeks_usable) and orats_tier is not OratsTier.UNAVAILABLE

    if leg_grades is not None:
        base_grade = weakest(leg_grades)
        if base_grade is QuoteGrade.REALTIME:
            source = "alpaca_opra" if alpaca_opra_entitled else "orats_live"
        elif base_grade is QuoteGrade.DELAYED:
            source = "orats_delayed"
        elif base_grade is QuoteGrade.INDICATIVE:
            source = "alpaca_indicative"
        else:
            source = "none"
    else:
        if alpaca_opra_entitled:
            base_grade = QuoteGrade.REALTIME
            source = "alpaca_opra"
        elif orats_tier is OratsTier.LIVE_OPRA:
            base_grade = QuoteGrade.REALTIME
            source = "orats_live"
        elif orats_tier is OratsTier.DELAYED:
            base_grade = QuoteGrade.DELAYED
            source = "orats_delayed"
        elif alpaca_indicative_available:
            base_grade = QuoteGrade.INDICATIVE
            source = "alpaca_indicative"
        else:
            base_grade = QuoteGrade.UNAVAILABLE
            source = "none"

    is_paper = str(mode or "").strip().lower() == "paper"

    if base_grade is QuoteGrade.UNAVAILABLE:
        return QuoteGradeDecision(
            grade=QuoteGrade.UNAVAILABLE,
            quote_source=source,
            has_orats_greeks=has_greeks,
            may_open=False,
            probation_size_only=True,
            may_promote_above_probation=False,
            card_label=None,
            reason="quotes_unavailable",
        )

    if not is_paper and base_grade is not QuoteGrade.REALTIME:
        return QuoteGradeDecision(
            grade=base_grade,
            quote_source=source,
            has_orats_greeks=has_greeks,
            may_open=False,
            probation_size_only=True,
            may_promote_above_probation=False,
            card_label="delayed quotes",
            reason="live_requires_realtime",
        )

    if needs_greeks and not has_greeks:
        return QuoteGradeDecision(
            grade=base_grade,
            quote_source=source,
            has_orats_greeks=False,
            may_open=False,
            probation_size_only=base_grade is not QuoteGrade.REALTIME,
            may_promote_above_probation=False,
            card_label="delayed quotes" if base_grade is not QuoteGrade.REALTIME else None,
            reason="needs_orats_greeks",
        )

    is_realtime = base_grade is QuoteGrade.REALTIME
    return QuoteGradeDecision(
        grade=base_grade,
        quote_source=source,
        has_orats_greeks=has_greeks,
        may_open=True,
        probation_size_only=not is_realtime,
        may_promote_above_probation=is_realtime,
        card_label=None if is_realtime else "delayed quotes",
        reason="ok",
    )


async def probe_alpaca_opra_entitlement(
    http: DataHttpClient,
    *,
    store: StateStore | None = None,
    data_url: str = "https://data.alpaca.markets",
    probe_symbol: str | None = "SPY270115C00500000",
    now: Callable[[], datetime] | None = None,
    force: bool = False,
) -> bool:
    """Check explicit feed access; use the SPY chain if no contract was supplied."""
    clock = now or (lambda: datetime.now(UTC))
    now_utc = utc_datetime(clock())

    if not force and store is not None:
        try:
            cached = store.kv_get(_KV_ALPACA_OPRA)
            if isinstance(cached, dict):
                exp = _parse_ts(cached.get("expires_at"))
                if exp is not None and exp > now_utc and isinstance(cached.get("entitled"), bool):
                    return bool(cached["entitled"])
        except StateUnavailable:
            pass

    url = f"{data_url.rstrip('/')}/v1beta1/options/snapshots"
    entitled = False
    try:
        if probe_symbol is None:
            resp = await http.get(f"{url}/SPY", params={"feed": "opra", "limit": 1}, timeout=6.0)
        else:
            resp = await http.get(url, params={"symbols": probe_symbol, "feed": "opra"}, timeout=6.0)
        payload = resp.json() if resp.status_code == 200 else None
        entitled = isinstance(payload, dict) and isinstance(payload.get("snapshots"), dict)
    except Exception:
        entitled = False

    if store is not None:
        try:
            store.kv_set(
                _KV_ALPACA_OPRA,
                {
                    "entitled": entitled,
                    "checked_at": now_utc.isoformat(),
                    "expires_at": (now_utc + ALPACA_OPRA_LATCH_TTL).isoformat(),
                },
            )
        except StateUnavailable:
            pass
    return entitled


def merge_quotes_for_chain(
    alpaca_snapshots: Mapping[str, Mapping[str, Any]],
    orats_quotes: Mapping[str, OratsStrikeQuote],
    *,
    alpaca_opra_entitled: bool = False,
    orats_tier: OratsTier = OratsTier.UNAVAILABLE,
) -> dict[str, ContractQuote]:
    """Combine Alpaca option snapshots and ORATS strike quotes with R2 `QuoteGrade` precedence.

    Precedence for NBBO `bid`/`ask`/`quote_at`:
    1. Alpaca OPRA (`alpaca_opra_entitled=True`) -> `REALTIME`, enriched with ORATS greeks/IV if missing.
    2. ORATS `LIVE_OPRA` -> `REALTIME` (`bid`/`ask`/`quoteDate`/greeks/IV from ORATS).
    3. Alpaca `indicative` paired with ORATS `LIVE_DERIVED` or `DELAYED` greeks/IV -> `INDICATIVE`.
    4. ORATS `DELAYED` alone -> `DELAYED`.
    """
    symbols = set(alpaca_snapshots.keys()) | set(orats_quotes.keys())
    out: dict[str, ContractQuote] = {}

    for sym in sorted(symbols):
        oq = orats_quotes.get(sym)
        snap = alpaca_snapshots.get(sym)
        parsed = parse_occ(sym)
        if oq is None and parsed is None:
            continue

        # Prefer ORATS Live OPRA directly when Alpaca lacks OPRA
        if not alpaca_opra_entitled and orats_tier is OratsTier.LIVE_OPRA and oq is not None:
            if oq.bid is not None and oq.ask is not None:
                out[sym] = oq.to_contract_quote(grade_override=QuoteGrade.REALTIME)
                continue

        # Parse Alpaca snapshot fields when available
        alp_bid: float | None = None
        alp_ask: float | None = None
        alp_ts: datetime | None = None
        alp_delta: float | None = None
        alp_gamma: float | None = None
        alp_theta: float | None = None
        alp_vega: float | None = None
        alp_iv: float | None = None
        alp_oi: int | None = None

        if isinstance(snap, Mapping):
            lq = snap.get("latestQuote")
            if isinstance(lq, Mapping):
                alp_bid = _quote_price(lq.get("bp"))
                alp_ask = _quote_price(lq.get("ap"))
                alp_ts = _parse_ts(lq.get("t"))
            gr = snap.get("greeks")
            if isinstance(gr, Mapping):
                alp_delta = _finite_float(gr.get("delta"))
                alp_gamma = _finite_float(gr.get("gamma"))
                alp_theta = _finite_float(gr.get("theta"))
                alp_vega = _finite_float(gr.get("vega"))
            alp_iv = as_decimal_vol(snap.get("impliedVolatility"))
            alp_oi = _nonneg_int(snap.get("openInterest"))

        if alp_bid is not None and alp_ask is not None:
            grade = QuoteGrade.REALTIME if alpaca_opra_entitled else QuoteGrade.INDICATIVE
            src = "alpaca_opra" if alpaca_opra_entitled else "alpaca_indicative"
            underlying = oq.underlying if oq else parsed.underlying  # type: ignore[union-attr]
            expiry = oq.expiry if oq else parsed.expiry  # type: ignore[union-attr]
            opt_type = oq.option_type if oq else parsed.type  # type: ignore[union-attr]
            strike = oq.strike if oq else parsed.strike  # type: ignore[union-attr]
            delta = (oq.delta if (oq and oq.delta is not None) else alp_delta)
            iv_val = (
                (oq.smv_vol if oq.smv_vol is not None else oq.mid_iv)
                if (oq and (oq.smv_vol is not None or oq.mid_iv is not None))
                else alp_iv
            )
            oi_val = oq.open_interest if (oq and oq.open_interest is not None) else alp_oi
            kwargs: dict[str, Any] = {
                "symbol": sym,
                "underlying": underlying,
                "expiry": expiry,
                "type": opt_type,
                "strike": strike,
                "bid": alp_bid,
                "ask": alp_ask,
                "quote_at": alp_ts,
                "open_interest": oi_val,
                "delta": delta,
                "iv": iv_val,
            }
            from_orats = bool(oq and (oq.delta is not None or oq.smv_vol is not None or oq.mid_iv is not None))
            extra = {
                "grade": grade.value if hasattr(grade, "value") else str(grade),
                "source": src,
                "greeks_source": "orats" if from_orats else ("alpaca" if alp_delta is not None else None),
                "gamma": oq.gamma if (oq and oq.gamma is not None) else alp_gamma,
                "theta": oq.theta if (oq and oq.theta is not None) else alp_theta,
                "vega": oq.vega if (oq and oq.vega is not None) else alp_vega,
                "volume": oq.volume if oq else None,
            }
            live_fields = {f.name for f in dataclasses.fields(ContractQuote)}
            for k, v in extra.items():
                if k in live_fields:
                    kwargs[k] = v
            out[sym] = ContractQuote(**kwargs)
            continue

        if oq is not None and oq.bid is not None and oq.ask is not None:
            out[sym] = oq.to_contract_quote()

    return out


# ---------------------------------------------------------------------------
# Adaptive per-tier request budget (`data_layer.md` §5.4 / §6 + R7)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class TierQuotaSpec:
    monthly_cap: int
    daily_cap: int


TIER_QUOTA_SPECS: dict[OratsTier, TierQuotaSpec] = {
    OratsTier.LIVE_OPRA: TierQuotaSpec(monthly_cap=100_000, daily_cap=3_800),
    OratsTier.LIVE_DERIVED: TierQuotaSpec(monthly_cap=100_000, daily_cap=3_800),
    OratsTier.DELAYED: TierQuotaSpec(monthly_cap=20_000, daily_cap=750),
    OratsTier.UNAVAILABLE: TierQuotaSpec(monthly_cap=0, daily_cap=0),
}

_PRIORITY_WATERMARKS: dict[BudgetPriority, float] = {
    BudgetPriority.P0_CRITICAL: 1.00,
    BudgetPriority.P1_ORDER: 0.90,
    BudgetPriority.P2_SCAN: 0.80,
    BudgetPriority.P3_BACKFILL: 0.65,
}


class OratsBudgetExhausted(RuntimeError):
    """Raised when an ORATS call would breach the priority watermark for the latched tier."""


class OratsRequestBudget:
    """Persisted daily + monthly request budget adapting to the latched `OratsTier`."""

    def __init__(
        self,
        *,
        tier: OratsTier = OratsTier.DELAYED,
        store: StateStore | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._tier = tier
        self._store = store
        self._now = now or (lambda: datetime.now(UTC))
        self._month_key: str = ""
        self._day_key: str = ""
        self._month_used: int = 0
        self._day_used: int = 0
        self._loaded = False

    @property
    def tier(self) -> OratsTier:
        return self._tier

    @property
    def spec(self) -> TierQuotaSpec:
        return TIER_QUOTA_SPECS[self._tier]

    @property
    def month_used(self) -> int:
        self._roll_windows()
        return self._month_used

    @property
    def day_used(self) -> int:
        self._roll_windows()
        return self._day_used

    def set_tier(self, tier: OratsTier) -> None:
        self._tier = tier

    def _load_once(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if self._store is None:
            return
        try:
            raw = self._store.kv_get(_KV_BUDGET)
        except StateUnavailable:
            return
        if isinstance(raw, dict):
            self._month_key = str(raw.get("month_key", ""))
            self._day_key = str(raw.get("day_key", ""))
            self._month_used = max(0, int(raw.get("month_used", 0) or 0))
            self._day_used = max(0, int(raw.get("day_used", 0) or 0))

    def _roll_windows(self) -> None:
        self._load_once()
        ts = utc_datetime(self._now())
        m_key = ts.strftime("%Y-%m")
        d_key = ts.strftime("%Y-%m-%d")
        changed = False
        if m_key != self._month_key:
            self._month_key = m_key
            self._month_used = 0
            changed = True
        if d_key != self._day_key:
            self._day_key = d_key
            self._day_used = 0
            changed = True
        if changed:
            self._persist()

    def _persist(self) -> None:
        if self._store is None:
            return
        try:
            self._store.kv_set(
                _KV_BUDGET,
                {
                    "tier": self._tier.value,
                    "month_key": self._month_key,
                    "month_used": self._month_used,
                    "day_key": self._day_key,
                    "day_used": self._day_used,
                },
            )
        except StateUnavailable:
            pass

    def can_spend(self, cost: int = 1, *, priority: BudgetPriority = BudgetPriority.P2_SCAN) -> bool:
        self._roll_windows()
        spec = self.spec
        if spec.monthly_cap <= 0 or spec.daily_cap <= 0:
            return False
        wm = _PRIORITY_WATERMARKS[priority]
        max_m = max(1, int(math.floor(spec.monthly_cap * wm)))
        max_d = max(1, int(math.floor(spec.daily_cap * wm)))
        return (self._month_used + cost <= max_m) and (self._day_used + cost <= max_d)

    def reserve(self, cost: int = 1, *, priority: BudgetPriority = BudgetPriority.P2_SCAN) -> None:
        if cost <= 0:
            return
        if not self.can_spend(cost, priority=priority):
            spec = self.spec
            raise OratsBudgetExhausted(
                f"ORATS {self._tier.value} budget watermark reached for {priority.value} "
                f"(day={self._day_used}/{spec.daily_cap}, month={self._month_used}/{spec.monthly_cap})"
            )
        self._month_used += cost
        self._day_used += cost
        self._persist()

    def snapshot(self) -> dict[str, Any]:
        self._roll_windows()
        spec = self.spec
        return {
            "tier": self._tier.value,
            "day_key": self._day_key,
            "day_used": self._day_used,
            "daily_cap": spec.daily_cap,
            "month_key": self._month_key,
            "month_used": self._month_used,
            "monthly_cap": spec.monthly_cap,
        }


# ---------------------------------------------------------------------------
# Bounded TTL cache
# ---------------------------------------------------------------------------
@dataclass
class _CacheEntry:
    value: Any
    observed_at: datetime | None
    fetched_at: datetime
    expires_at: datetime
    truncated: bool = False


class _BoundedTtlCache:
    def __init__(self, max_entries: int = 512) -> None:
        self.max_entries = max_entries
        self._items: OrderedDict[str, _CacheEntry] = OrderedDict()

    def get(self, key: str, now_utc: datetime) -> _CacheEntry | None:
        entry = self._items.get(key)
        if entry is None:
            return None
        if entry.expires_at <= now_utc:
            self._items.pop(key, None)
            return None
        self._items.move_to_end(key)
        return entry

    def put(
        self,
        key: str,
        value: Any,
        *,
        observed_at: datetime | None,
        fetched_at: datetime,
        ttl_s: float,
        truncated: bool = False,
    ) -> None:
        if ttl_s <= 0:
            return
        self._items[key] = _CacheEntry(
            value=value,
            observed_at=observed_at,
            fetched_at=fetched_at,
            expires_at=fetched_at + timedelta(seconds=ttl_s),
            truncated=truncated,
        )
        self._items.move_to_end(key)
        while len(self._items) > self.max_entries:
            self._items.popitem(last=False)

    def clear(self) -> None:
        self._items.clear()


# ---------------------------------------------------------------------------
# Projected field lists (keeps response payloads ~75% smaller on 961 MB droplet)
# ---------------------------------------------------------------------------
_IVRANK_FIELDS = "ticker,tradeDate,iv,ivRank1m,ivPct1m,ivRank1y,ivPct1y,updatedAt"

_SUMMARY_FIELDS = (
    "ticker,tradeDate,quoteDate,updatedAt,stockPrice,"
    "iv10d,iv20d,iv30d,iv60d,iv90d,iv6m,iv1y,"
    "exErnIv10d,exErnIv20d,exErnIv30d,exErnIv60d,exErnIv90d,exErnIv6m,exErnIv1y,"
    "contango,fwd30_20,fwd60_30,fwd90_30,fwd90_60,fexErn30_20,fexErn60_30,"
    "skewing,rSlp30,rDrv30,dlt5Iv30d,dlt25Iv30d,dlt75Iv30d,dlt95Iv30d,"
    "exErnDlt25Iv30d,exErnDlt75Iv30d,"
    "rVol30,ffwd30_20,ffwd60_30,fbfwd30_20,fbfwd60_30,"
    "impliedMove,impliedEarningsMove,ieeEarnEffect,riskFree30,borrow30,confidence"
)

_CORE_FIELDS = (
    "ticker,tradeDate,updatedAt,pxAtmIv,"
    "nextErn,nextErnTod,wksNextErn,impErnMv,absAvgErnMv,ernMvStdv,impliedEe,"
    + ",".join(f"ernDate{i},ernMv{i},ernStraPct{i},ernEffct{i}" for i in range(1, 13))
    + ",iv20d,iv30d,iv60d,exErnIv20d,exErnIv30d,exErnIv60d,"
    "orIvXern20d,orFcst20d,orIvFcst20d,orFcstInf,"
    "atmIvM1,atmFcstIvM1,dtExM1,atmIvM2,atmFcstIvM2,dtExM2,fcstR2,"
    "orHv10d,orHv20d,orHv60d,orHvXern20d,clsHv20d,ivHvXernRatio,"
    "ivPctile1m,ivPctile1y,slope,slopepctile,contango,"
    "divDate,divAmt,avgOptVolu20d,cOi,pOi,confidence"
)


# ---------------------------------------------------------------------------
# ORATS Async Client
# ---------------------------------------------------------------------------
class OratsClient:
    """Async ORATS Data API v2 client with tier latch, normaliser, caching, and health reporting."""

    def __init__(
        self,
        config: Any = Config,
        *,
        http: DataHttpClient | None = None,
        health: ProviderHealthRegistry | None = None,
        store: StateStore | None = None,
        now: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Any] | None = None,
        environ: Mapping[str, str] | None = None,
        max_concurrency: int = 4,
        max_retries: int = 2,
    ) -> None:
        self.config = config
        self._environ = environ
        self._owns_http = http is None
        self.http = http or DataHttpClient(config, environ=environ)
        self.health = health
        self.store = store
        self._now = now or (lambda: datetime.now(UTC))
        self._sleep = sleep or asyncio.sleep
        self._sem = asyncio.Semaphore(max(1, max_concurrency))
        self._probe_lock = asyncio.Lock()
        self.max_retries = max(0, int(max_retries))

        self._latched_tier: OratsTier | None = None
        self._missing_key_latched: bool = False
        self._rejected_latched: bool = False
        self._warning_emitted: bool = False
        self.budget = OratsRequestBudget(tier=OratsTier.DELAYED, store=store, now=self._now)
        self._cache = _BoundedTtlCache(max_entries=512)

    @property
    def flag_enabled(self) -> bool:
        env = os.environ if self._environ is None else self._environ
        cfg_val = getattr(self.config, "ORATS_ENABLED", None)
        if isinstance(cfg_val, bool):
            return cfg_val
        if cfg_val is not None:
            return str(cfg_val).strip().lower() in {"1", "true", "yes", "on"}
        return env.get("ORATS_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}

    @property
    def enabled(self) -> bool:
        if not self.flag_enabled:
            return False
        has_token = bool(resolve_orats_token(self.config, self._environ))
        has_proxy = is_credential_proxy_mode(self.config, self._environ)
        return has_token or has_proxy

    @property
    def latched_tier(self) -> OratsTier:
        if not self.enabled or self._missing_key_latched or self._rejected_latched:
            return OratsTier.UNAVAILABLE
        return self._latched_tier or OratsTier.UNAVAILABLE

    def _warn_once(self, msg: str, *args: Any) -> None:
        if not self._warning_emitted:
            self._warning_emitted = True
            logger.warning(msg, *args)

    async def aclose(self) -> None:
        if self._owns_http:
            await self.http.aclose()

    # -------------------------------------------------- Tier probe & latch (R7)

    async def probe_and_latch_tier(
        self,
        *,
        probe_symbol: str = "SPY",
        force: bool = False,
    ) -> OratsTier:
        """Detect subscribed ORATS tier once at startup, latch it, and update budget + health."""
        async with self._probe_lock:
            now_utc = utc_datetime(self._now())
            if not self.flag_enabled:
                self._missing_key_latched = False
                self._rejected_latched = False
                self._apply_tier_latch(
                    OratsTier.UNAVAILABLE,
                    now_utc=now_utc,
                    summary="ORATS disabled",
                    persist=False,
                    disabled=True,
                )
                return OratsTier.UNAVAILABLE

            if not self.enabled:
                self._missing_key_latched = True
                self._latched_tier = OratsTier.UNAVAILABLE
                self.budget.set_tier(OratsTier.UNAVAILABLE)
                already_latched = False
                if self.health is not None:
                    status_fn = getattr(self.health, "status", None)
                    prev_opt = status_fn("orats", "options_data") if callable(status_fn) else None
                    already_latched = bool(prev_opt and getattr(prev_opt, "latched_reason", None) == "missing_key")
                    latch_fn = getattr(self.health, "latch_missing_key", None)
                    if callable(latch_fn):
                        latch_fn("orats", "options_data", at=now_utc)
                    else:
                        rec_opt = getattr(self.health, "record_options_health", None)
                        if callable(rec_opt) and not self._warning_emitted:
                            rec_opt("orats", "options_data", HealthState.ABSENT, tier="unavailable", summary="missing_key")
                if not already_latched:
                    self._warn_once(
                        "ORATS_ENABLED is true but ORATS_API_TOKEN is not configured; latching ORATS unavailable"
                    )
                else:
                    self._warning_emitted = True
                return OratsTier.UNAVAILABLE

            self._missing_key_latched = False
            if force:
                self._rejected_latched = False

            if not force and self._rejected_latched:
                return OratsTier.UNAVAILABLE

            if not force and self._latched_tier is not None:
                return self._latched_tier

            if not force and self.store is not None:
                try:
                    saved = self.store.kv_get(_KV_TIER_LATCH)
                    if isinstance(saved, dict):
                        exp = _parse_ts(saved.get("expires_at"))
                        tier_raw = str(saved.get("tier", ""))
                        if exp is not None and exp > now_utc:
                            try:
                                restored = OratsTier(tier_raw)
                                saved_status = saved.get("status_code")
                                code_int = int(saved_status) if isinstance(saved_status, int) else None
                                if saved.get("latched_reason") == "rejected_key":
                                    self._rejected_latched = True
                                    self._warning_emitted = True
                                self._apply_tier_latch(
                                    restored,
                                    now_utc=now_utc,
                                    summary=str(saved.get("summary", f"latched:{restored.value}")),
                                    status_code=code_int,
                                    persist=False,
                                )
                                return restored
                            except ValueError:
                                pass
                except StateUnavailable:
                    pass

            sym = _clean_symbol(probe_symbol) or "SPY"
            # Step 1: 1-call probe on `/datav2/live/strikes` checks both Live tier AND OPRA bid/ask
            try:
                rows, _ = await self._request_rows(
                    "/datav2/live/strikes",
                    params={
                        "ticker": sym,
                        "dte": "20,45",
                        "delta": "0.45,0.55",
                        "fields": "ticker,expirDate,dte,strike,callBidPrice,callAskPrice,smvVol,delta,quoteDate",
                    },
                    capability="tier",
                    priority=BudgetPriority.P0_CRITICAL,
                    record_health_on_403=False,
                )
                has_opra_quotes = any(
                    _quote_price(r.get("callBidPrice")) is not None
                    and _quote_price(r.get("callAskPrice")) is not None
                    for r in rows
                )
                if has_opra_quotes:
                    self._apply_tier_latch(
                        OratsTier.LIVE_OPRA,
                        now_utc=now_utc,
                        summary="ORATS Live with signed OPRA quotes active",
                    )
                    return OratsTier.LIVE_OPRA
                if rows:
                    self._apply_tier_latch(
                        OratsTier.LIVE_DERIVED,
                        now_utc=now_utc,
                        summary="ORATS Live active; OPRA bid/ask null (derived-only)",
                    )
                    return OratsTier.LIVE_DERIVED
            except SafeHttpError as exc:
                if exc.status_code == 401:
                    self._apply_tier_latch(
                        OratsTier.UNAVAILABLE,
                        now_utc=now_utc,
                        summary=exc.safe_message,
                        status_code=401,
                    )
                    return OratsTier.UNAVAILABLE
                if exc.status_code not in (402, 403, 404):
                    logger.warning("ORATS live probe transient error: %s", exc.safe_message)

            # Step 2: Check `/datav2/live/derived/summaries` (Live plan without signed OPRA)
            try:
                rows, _ = await self._request_rows(
                    "/datav2/live/derived/summaries",
                    params={"ticker": sym, "fields": "ticker,iv30d,quoteDate,updatedAt"},
                    capability="tier",
                    priority=BudgetPriority.P0_CRITICAL,
                    record_health_on_403=False,
                )
                if rows:
                    self._apply_tier_latch(
                        OratsTier.LIVE_DERIVED,
                        now_utc=now_utc,
                        summary="ORATS Live Derived active (OPRA agreement unsigned)",
                    )
                    return OratsTier.LIVE_DERIVED
            except SafeHttpError as exc:
                if exc.status_code == 401:
                    self._apply_tier_latch(
                        OratsTier.UNAVAILABLE,
                        now_utc=now_utc,
                        summary=exc.safe_message,
                        status_code=401,
                    )
                    return OratsTier.UNAVAILABLE

            # Step 3: Fall back to `/datav2/summaries` (Delayed 15m plan, 20k req/mo)
            try:
                rows, _ = await self._request_rows(
                    "/datav2/summaries",
                    params={"ticker": sym, "fields": "ticker,iv30d,quoteDate,updatedAt"},
                    capability="tier",
                    priority=BudgetPriority.P0_CRITICAL,
                    record_health_on_403=False,
                )
                if rows is not None:
                    self._apply_tier_latch(
                        OratsTier.DELAYED,
                        now_utc=now_utc,
                        summary="ORATS Delayed (15m) tier active",
                    )
                    return OratsTier.DELAYED
            except SafeHttpError as exc:
                self._apply_tier_latch(
                    OratsTier.UNAVAILABLE,
                    now_utc=now_utc,
                    summary=exc.safe_message,
                    status_code=exc.status_code,
                )
                return OratsTier.UNAVAILABLE

            self._apply_tier_latch(
                OratsTier.UNAVAILABLE,
                now_utc=now_utc,
                summary="ORATS tier probe returned no usable tier",
            )
            return OratsTier.UNAVAILABLE

    def _latch_rejection(
        self,
        *,
        status_code: int,
        summary: str,
        now_utc: datetime,
        persist: bool = True,
    ) -> None:
        self._rejected_latched = True
        self._latched_tier = OratsTier.UNAVAILABLE
        self.budget.set_tier(OratsTier.UNAVAILABLE)
        if persist and self.store is not None:
            try:
                self.store.kv_set(
                    _KV_TIER_LATCH,
                    {
                        "tier": OratsTier.UNAVAILABLE.value,
                        "summary": summary,
                        "status_code": status_code,
                        "latched_reason": "rejected_key",
                        "latched_at": now_utc.isoformat(),
                        "expires_at": (now_utc + TIER_LATCH_TTL).isoformat(),
                    },
                )
            except StateUnavailable:
                pass
        already_latched = False
        if self.health is not None:
            status_fn = getattr(self.health, "status", None)
            prev_opt = status_fn("orats", "options_data") if callable(status_fn) else None
            already_latched = bool(prev_opt and getattr(prev_opt, "latched_reason", None) == "rejected_key")
            latch_fn = getattr(self.health, "latch_rejected_key", None)
            if callable(latch_fn):
                latch_fn("orats", "options_data", status_code=status_code, summary=summary, at=now_utc)
            else:
                rec_tier = getattr(self.health, "record_orats_tier", None)
                if callable(rec_tier) and not self._warning_emitted:
                    rec_tier(
                        OratsTier.UNAVAILABLE.value,
                        state=HealthState.PLAN_BLOCKED if status_code in (402, 403) else HealthState.UNHEALTHY,
                        summary=summary,
                        status_code=status_code,
                        at=now_utc,
                    )
                else:
                    rec_opt = getattr(self.health, "record_options_health", None)
                    if callable(rec_opt) and not self._warning_emitted:
                        rec_opt(
                            "orats",
                            "options_data",
                            HealthState.PLAN_BLOCKED if status_code in (402, 403) else HealthState.UNHEALTHY,
                            tier="unavailable",
                            status_code=status_code,
                            summary=summary,
                        )
        if not already_latched:
            self._warn_once("ORATS credential/plan rejected (HTTP %s); latching unavailable", status_code)
        else:
            self._warning_emitted = True

    def _apply_tier_latch(
        self,
        tier: OratsTier,
        *,
        now_utc: datetime,
        summary: str,
        status_code: int | None = None,
        persist: bool = True,
        disabled: bool = False,
    ) -> None:
        if not disabled and tier is OratsTier.UNAVAILABLE and status_code in (401, 402, 403):
            self._latch_rejection(
                status_code=status_code,
                summary=summary,
                now_utc=now_utc,
                persist=persist,
            )
            return

        self._latched_tier = None if disabled else tier
        self.budget.set_tier(tier)

        if persist and self.store is not None and not disabled:
            try:
                self.store.kv_set(
                    _KV_TIER_LATCH,
                    {
                        "tier": tier.value,
                        "summary": summary,
                        "latched_at": now_utc.isoformat(),
                        "expires_at": (now_utc + TIER_LATCH_TTL).isoformat(),
                    },
                )
            except StateUnavailable:
                pass

        if self.health is None:
            return
        rec_tier = getattr(self.health, "record_orats_tier", None)
        if disabled:
            if callable(rec_tier):
                rec_tier(
                    OratsTier.UNAVAILABLE.value,
                    state=HealthState.DISABLED,
                    summary=summary,
                    at=now_utc,
                )
            return

        if tier in (OratsTier.LIVE_OPRA, OratsTier.DELAYED):
            state = HealthState.HEALTHY
        elif tier is OratsTier.LIVE_DERIVED:
            state = HealthState.DEGRADED
        else:
            state = HealthState.UNHEALTHY

        if callable(rec_tier):
            rec_tier(
                tier.value,
                state=state,
                summary=summary,
                status_code=status_code,
                at=now_utc,
            )
        else:
            rec_opt = getattr(self.health, "record_options_health", None)
            if callable(rec_opt):
                rec_opt("orats", "options_data", state, tier=tier.value, status_code=status_code, summary=summary)

    async def _ensure_tier(self) -> OratsTier:
        if not self.flag_enabled:
            return OratsTier.UNAVAILABLE
        if self._missing_key_latched or self._rejected_latched:
            return OratsTier.UNAVAILABLE
        if not self.enabled:
            return await self.probe_and_latch_tier()
        if self._latched_tier is None:
            return await self.probe_and_latch_tier()
        return self._latched_tier

    # -------------------------------------------------- Low-level HTTP + retries + row cap

    async def _request_rows(
        self,
        path: str,
        *,
        params: Mapping[str, Any],
        capability: str,
        priority: BudgetPriority,
        record_health_on_403: bool = True,
        sort_key: Callable[[Mapping[str, Any]], Any] | None = None,
        max_bytes: int = 5 * 1024 * 1024,
    ) -> tuple[list[dict[str, Any]], bool]:
        now_utc = utc_datetime(self._now())
        if capability != "tier":
            if self._rejected_latched or self._missing_key_latched:
                raise SafeHttpError(
                    "orats",
                    401 if self._rejected_latched else None,
                    "orats latched unavailable",
                )
            if self.health is not None:
                is_blocked_fn = getattr(self.health, "is_blocked", None)
                if callable(is_blocked_fn) and (
                    is_blocked_fn("orats", capability, now=now_utc)
                    or is_blocked_fn("orats", "options_data", now=now_utc)
                ):
                    raise SafeHttpError("orats", 403, f"orats:{capability} is plan-blocked or disabled")

        # Reserve budget BEFORE network dispatch (unless probing tier before latch)
        if capability != "tier":
            self.budget.reserve(1, priority=priority)

        last_exc: SafeHttpError | None = None
        for attempt in range(self.max_retries + 1):
            try:
                async with self._sem:
                    resp = await self.http.get_orats(path, params=params, max_bytes=max_bytes)
                try:
                    payload = resp.json()
                except ValueError:
                    raise SafeHttpError("orats", resp.status_code, f"malformed JSON from {path}") from None

                if isinstance(payload, dict):
                    raw_rows = payload.get("data")
                    if raw_rows is None:
                        raw_rows = []
                elif isinstance(payload, list):
                    raw_rows = payload
                else:
                    raw_rows = None

                if not isinstance(raw_rows, list):
                    raise SafeHttpError("orats", resp.status_code, f"unexpected JSON root on {path}")

                dict_rows = [r for r in raw_rows if isinstance(r, dict)]
                truncated = False
                if len(dict_rows) > MAX_PROVIDER_ROWS:
                    truncated = True
                    if sort_key is not None:
                        dict_rows.sort(key=sort_key)
                    dict_rows = dict_rows[:MAX_PROVIDER_ROWS]
                    logger.warning(
                        "options_data.row_cap_hit path=%s raw_count=%d cap=%d",
                        path,
                        len(raw_rows),
                        MAX_PROVIDER_ROWS,
                    )

                if self.health is not None and capability != "tier":
                    rec_ok = getattr(self.health, "record_ok", None)
                    if callable(rec_ok):
                        rec_ok("orats", capability, at=utc_datetime(self._now()))
                return dict_rows, truncated

            except SafeHttpError as exc:
                last_exc = exc
                status = exc.status_code
                retryable = status in {429, 500, 502, 503, 504} or status is None
                if status in {400, 401, 402, 403, 404} or not retryable or attempt >= self.max_retries:
                    if capability != "tier":
                        err_at = utc_datetime(self._now())
                        if status in {401, 402} or (status == 403 and record_health_on_403):
                            self._latch_rejection(
                                status_code=int(status),
                                summary=exc.safe_message,
                                now_utc=err_at,
                            )
                        elif self.health is not None and not (status in {402, 403} and not record_health_on_403):
                            rec_fail = getattr(self.health, "record_failure", None)
                            if callable(rec_fail):
                                rec_fail(
                                    "orats",
                                    capability,
                                    status_code=status,
                                    summary=exc.safe_message,
                                    force_unhealthy=(status == 401),
                                    at=err_at,
                                )
                    raise
                if status == 429:
                    delay = max(5.0, exc.retry_after_s or 5.0)
                else:
                    delay = random.uniform(0.35, min(8.0, 0.75 * (2**attempt)))
                await self._sleep(delay)

        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _chunk_symbols(symbols: Iterable[str], *, allow_occ: bool = False) -> list[list[str]]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in symbols:
            s = _clean_str(raw, max_len=24).replace(" ", "").upper()
            if not s or s in seen:
                continue
            valid = bool(_OCC_RE.match(s)) if allow_occ else bool(_SYMBOL_RE.match(s))
            if valid:
                seen.add(s)
                cleaned.append(s)
        return [cleaned[i : i + MAX_TICKERS_PER_CALL] for i in range(0, len(cleaned), MAX_TICKERS_PER_CALL)]

    def _absent_envelope(self, default_val: T) -> StalenessEnvelope[T]:
        now_utc = utc_datetime(self._now())
        return StalenessEnvelope(
            data=default_val,
            observed_at=None,
            fetched_at=now_utc,
            age_sec=None,
            label=StalenessLabel.ABSENT,
            source="orats_unavailable",
            quote_grade=QuoteGrade.UNAVAILABLE,
            truncated=False,
        )

    def _grade_for_tier(self, tier: OratsTier) -> QuoteGrade:
        if tier is OratsTier.LIVE_OPRA:
            return QuoteGrade.REALTIME
        if tier is OratsTier.DELAYED:
            return QuoteGrade.DELAYED
        return QuoteGrade.UNAVAILABLE

    # -------------------------------------------------- Public data endpoints

    async def get_ivrank(
        self,
        symbols: Sequence[str],
        *,
        priority: BudgetPriority = BudgetPriority.P2_SCAN,
        ttl_s: float = 1_800.0,
    ) -> StalenessEnvelope[dict[str, OratsIvRankRow]]:
        """Fetch normalised 1m/1y IV rank (`0..100`), percentile (`0..100`), and decimal IV."""
        tier = await self._ensure_tier()
        if tier is OratsTier.UNAVAILABLE:
            return self._absent_envelope({})

        chunks = self._chunk_symbols(symbols)
        if not chunks:
            return self._absent_envelope({})

        now_utc = utc_datetime(self._now())
        cache_key = "ivrank:" + ",".join(sym for chunk in chunks for sym in chunk)
        hit = self._cache.get(cache_key, now_utc)
        if hit is not None:
            label, age = classify_staleness("ivrank", hit.observed_at, now_utc)
            return StalenessEnvelope(
                data=dict(hit.value),
                observed_at=hit.observed_at,
                fetched_at=hit.fetched_at,
                age_sec=age,
                label=label,
                source=f"orats_{tier.value}",
                quote_grade=self._grade_for_tier(tier),
                truncated=hit.truncated,
            )

        out: dict[str, OratsIvRankRow] = {}
        truncated_any = False
        for chunk in chunks:
            rows, trunc = await self._request_rows(
                "/datav2/ivrank",
                params={"ticker": ",".join(chunk), "fields": _IVRANK_FIELDS},
                capability="vol_surface",
                priority=priority,
            )
            truncated_any = truncated_any or trunc
            for raw in rows:
                norm = normalize_ivrank_row(raw)
                if norm is not None:
                    out[norm.symbol] = norm

        obs_candidates = [r.updated_at for r in out.values() if r.updated_at is not None]
        observed_at = min(obs_candidates) if obs_candidates else (now_utc if out else None)
        fetched_at = utc_datetime(self._now())
        if out:
            self._cache.put(
                cache_key,
                out,
                observed_at=observed_at,
                fetched_at=fetched_at,
                ttl_s=ttl_s,
                truncated=truncated_any,
            )
        label, age = classify_staleness("ivrank", observed_at, fetched_at, present=bool(out))
        return StalenessEnvelope(
            data=out,
            observed_at=observed_at,
            fetched_at=fetched_at,
            age_sec=age,
            label=label,
            source=f"orats_{tier.value}",
            quote_grade=self._grade_for_tier(tier),
            truncated=truncated_any,
        )

    async def get_summaries(
        self,
        symbols: Sequence[str],
        *,
        priority: BudgetPriority = BudgetPriority.P2_SCAN,
        ttl_s: float = 180.0,
    ) -> StalenessEnvelope[dict[str, OratsSummaryRow]]:
        """Fetch term structure, 25d put-call skew, and flat-forward forecast ratios."""
        tier = await self._ensure_tier()
        if tier is OratsTier.UNAVAILABLE:
            return self._absent_envelope({})

        chunks = self._chunk_symbols(symbols)
        if not chunks:
            return self._absent_envelope({})

        now_utc = utc_datetime(self._now())
        all_syms = [sym for chunk in chunks for sym in chunk]
        cache_key = f"summaries:{tier.value}:" + ",".join(all_syms)
        hit = self._cache.get(cache_key, now_utc)
        if hit is not None:
            label, age = classify_staleness("summaries", hit.observed_at, now_utc)
            return StalenessEnvelope(
                data=dict(hit.value),
                observed_at=hit.observed_at,
                fetched_at=hit.fetched_at,
                age_sec=age,
                label=label,
                source=f"orats_{tier.value}",
                quote_grade=self._grade_for_tier(tier),
                truncated=hit.truncated,
            )

        out: dict[str, OratsSummaryRow] = {}
        truncated_any = False

        if tier is OratsTier.LIVE_OPRA:
            for sym in all_syms:
                rows, trunc = await self._request_rows(
                    "/datav2/live/summaries",
                    params={"ticker": sym, "fields": _SUMMARY_FIELDS},
                    capability="vol_surface",
                    priority=priority,
                )
                truncated_any = truncated_any or trunc
                for raw in rows:
                    norm = normalize_summary_row(raw)
                    if norm is not None:
                        out[norm.symbol] = norm
        elif tier is OratsTier.LIVE_DERIVED:
            for sym in all_syms:
                rows, trunc = await self._request_rows(
                    "/datav2/live/derived/summaries",
                    params={"ticker": sym, "fields": _SUMMARY_FIELDS},
                    capability="vol_surface",
                    priority=priority,
                )
                truncated_any = truncated_any or trunc
                for raw in rows:
                    norm = normalize_summary_row(raw)
                    if norm is not None:
                        out[norm.symbol] = norm
        else:
            for chunk in chunks:
                rows, trunc = await self._request_rows(
                    "/datav2/summaries",
                    params={"ticker": ",".join(chunk), "fields": _SUMMARY_FIELDS},
                    capability="vol_surface",
                    priority=priority,
                )
                truncated_any = truncated_any or trunc
                for raw in rows:
                    norm = normalize_summary_row(raw)
                    if norm is not None:
                        out[norm.symbol] = norm

        obs_candidates = [
            (r.quote_at or r.updated_at)
            for r in out.values()
            if (r.quote_at is not None or r.updated_at is not None)
        ]
        observed_at = min(obs_candidates) if obs_candidates else None
        fetched_at = utc_datetime(self._now())
        if out:
            self._cache.put(
                cache_key,
                out,
                observed_at=observed_at,
                fetched_at=fetched_at,
                ttl_s=ttl_s,
                truncated=truncated_any,
            )
        label, age = classify_staleness("summaries", observed_at, fetched_at, present=bool(out))
        return StalenessEnvelope(
            data=out,
            observed_at=observed_at,
            fetched_at=fetched_at,
            age_sec=age,
            label=label,
            source=f"orats_{tier.value}",
            quote_grade=self._grade_for_tier(tier),
            truncated=truncated_any,
        )

    async def get_cores(
        self,
        symbols: Sequence[str],
        *,
        priority: BudgetPriority = BudgetPriority.P1_ORDER,
        ttl_s: float = 3_600.0,
    ) -> StalenessEnvelope[dict[str, OratsCoreRow]]:
        """Fetch earnings implied vs 12-quarter realised moves, forecast vs implied vol, HV20, and OI/volume."""
        tier = await self._ensure_tier()
        if tier is OratsTier.UNAVAILABLE:
            return self._absent_envelope({})

        chunks = self._chunk_symbols(symbols)
        if not chunks:
            return self._absent_envelope({})

        now_utc = utc_datetime(self._now())
        cache_key = "cores:" + ",".join(sym for chunk in chunks for sym in chunk)
        hit = self._cache.get(cache_key, now_utc)
        if hit is not None:
            label, age = classify_staleness("cores", hit.observed_at, now_utc)
            return StalenessEnvelope(
                data=dict(hit.value),
                observed_at=hit.observed_at,
                fetched_at=hit.fetched_at,
                age_sec=age,
                label=label,
                source=f"orats_{tier.value}",
                quote_grade=self._grade_for_tier(tier),
                truncated=hit.truncated,
            )

        out: dict[str, OratsCoreRow] = {}
        truncated_any = False
        for chunk in chunks:
            rows, trunc = await self._request_rows(
                "/datav2/cores",
                params={"ticker": ",".join(chunk), "fields": _CORE_FIELDS},
                capability="vol_surface",
                priority=priority,
            )
            truncated_any = truncated_any or trunc
            for raw in rows:
                norm = normalize_core_row(raw)
                if norm is not None:
                    out[norm.symbol] = norm

        obs_candidates = [r.updated_at for r in out.values() if r.updated_at is not None]
        observed_at = min(obs_candidates) if obs_candidates else None
        fetched_at = utc_datetime(self._now())
        if out:
            self._cache.put(
                cache_key,
                out,
                observed_at=observed_at,
                fetched_at=fetched_at,
                ttl_s=ttl_s,
                truncated=truncated_any,
            )
        label, age = classify_staleness("cores", observed_at, fetched_at, present=bool(out))
        return StalenessEnvelope(
            data=out,
            observed_at=observed_at,
            fetched_at=fetched_at,
            age_sec=age,
            label=label,
            source=f"orats_{tier.value}",
            quote_grade=self._grade_for_tier(tier),
            truncated=truncated_any,
        )

    async def get_earnings_history(
        self,
        symbol: str,
        *,
        priority: BudgetPriority = BudgetPriority.P2_SCAN,
        ttl_s: float = 21_600.0,
    ) -> StalenessEnvelope[tuple[OratsEarningsDateRow, ...]]:
        """Fetch dated historical earnings release timestamps (`/datav2/hist/earnings`)."""
        tier = await self._ensure_tier()
        sym = _clean_symbol(symbol)
        if tier is OratsTier.UNAVAILABLE or not sym:
            return self._absent_envelope(())

        now_utc = utc_datetime(self._now())
        cache_key = f"earnings_hist:{sym}"
        hit = self._cache.get(cache_key, now_utc)
        if hit is not None:
            label, age = classify_staleness("earnings", hit.observed_at, now_utc)
            return StalenessEnvelope(
                data=hit.value,
                observed_at=hit.observed_at,
                fetched_at=hit.fetched_at,
                age_sec=age,
                label=label,
                source=f"orats_{tier.value}",
                quote_grade=self._grade_for_tier(tier),
                truncated=hit.truncated,
            )

        rows, trunc = await self._request_rows(
            "/datav2/hist/earnings",
            params={"ticker": sym},
            capability="eod_history",
            priority=priority,
            sort_key=lambda r: str(r.get("earnDate", "")),
        )
        parsed: list[OratsEarningsDateRow] = []
        for r in rows:
            ed = _parse_date(r.get("earnDate"))
            if ed is None:
                continue
            parsed.append(
                OratsEarningsDateRow(
                    symbol=sym,
                    earn_date=ed,
                    annc_tod=_normalize_tod(r.get("anncTod")) or "unknown",
                    updated_at=_parse_ts(r.get("updatedAt")),
                )
            )
        parsed.sort(key=lambda item: item.earn_date, reverse=True)
        tup = tuple(parsed)
        obs = max((r.updated_at for r in tup if r.updated_at is not None), default=(now_utc if tup else None))
        fetched_at = utc_datetime(self._now())
        if tup:
            self._cache.put(cache_key, tup, observed_at=obs, fetched_at=fetched_at, ttl_s=ttl_s, truncated=trunc)
        label, age = classify_staleness("earnings", obs, fetched_at, present=bool(tup))
        return StalenessEnvelope(
            data=tup,
            observed_at=obs,
            fetched_at=fetched_at,
            age_sec=age,
            label=label,
            source=f"orats_{tier.value}",
            quote_grade=self._grade_for_tier(tier),
            truncated=trunc,
        )

    async def get_monies_surface(
        self,
        symbols: Sequence[str],
        *,
        priority: BudgetPriority = BudgetPriority.P2_SCAN,
        ttl_s: float = 300.0,
    ) -> StalenessEnvelope[dict[str, tuple[OratsMoniesTermRow, ...]]]:
        """Join `/datav2/*/monies/implied` and `/datav2/*/monies/forecast` per `(ticker, expirDate)`."""
        tier = await self._ensure_tier()
        if tier is OratsTier.UNAVAILABLE:
            return self._absent_envelope({})

        chunks = self._chunk_symbols(symbols)
        if not chunks:
            return self._absent_envelope({})

        now_utc = utc_datetime(self._now())
        all_syms = [sym for chunk in chunks for sym in chunk]
        cache_key = f"monies:{tier.value}:" + ",".join(all_syms)
        hit = self._cache.get(cache_key, now_utc)
        if hit is not None:
            label, age = classify_staleness("monies", hit.observed_at, now_utc)
            return StalenessEnvelope(
                data=dict(hit.value),
                observed_at=hit.observed_at,
                fetched_at=hit.fetched_at,
                age_sec=age,
                label=label,
                source=f"orats_{tier.value}",
                quote_grade=self._grade_for_tier(tier),
                truncated=hit.truncated,
            )

        imp_rows: list[dict[str, Any]] = []
        fcst_rows: list[dict[str, Any]] = []
        truncated_any = False

        if tier in (OratsTier.LIVE_OPRA, OratsTier.LIVE_DERIVED):
            prefix = "/datav2/live/monies" if tier is OratsTier.LIVE_OPRA else "/datav2/live/derived/monies"
            for sym in all_syms:
                r_imp, t1 = await self._request_rows(
                    f"{prefix}/implied",
                    params={"ticker": sym},
                    capability="vol_surface",
                    priority=priority,
                )
                r_fcst, t2 = await self._request_rows(
                    f"{prefix}/forecast",
                    params={"ticker": sym},
                    capability="vol_surface",
                    priority=priority,
                )
                imp_rows.extend(r_imp)
                fcst_rows.extend(r_fcst)
                truncated_any = truncated_any or t1 or t2
        else:
            for chunk in chunks:
                csv = ",".join(chunk)
                r_imp, t1 = await self._request_rows(
                    "/datav2/monies/implied",
                    params={"ticker": csv},
                    capability="vol_surface",
                    priority=priority,
                )
                r_fcst, t2 = await self._request_rows(
                    "/datav2/monies/forecast",
                    params={"ticker": csv},
                    capability="vol_surface",
                    priority=priority,
                )
                imp_rows.extend(r_imp)
                fcst_rows.extend(r_fcst)
                truncated_any = truncated_any or t1 or t2

        fcst_index: dict[tuple[str, str], dict[str, Any]] = {}
        for row in fcst_rows:
            s = _clean_symbol(row.get("ticker"))
            exp = _clean_str(row.get("expirDate"), max_len=16)[:10]
            if s and exp:
                fcst_index[(s, exp)] = row

        grouped: dict[str, list[OratsMoniesTermRow]] = {}
        for row in imp_rows:
            s = _clean_symbol(row.get("ticker"))
            exp = _clean_str(row.get("expirDate"), max_len=16)[:10]
            paired = fcst_index.get((s or "", exp))
            norm = normalize_monies_pair(row, paired)
            if norm is not None:
                grouped.setdefault(norm.symbol, []).append(norm)

        out = {sym: tuple(sorted(items, key=lambda r: r.expiry)) for sym, items in grouped.items()}
        obs_candidates = [r.quote_at for items in out.values() for r in items if r.quote_at is not None]
        observed_at = min(obs_candidates) if obs_candidates else None
        fetched_at = utc_datetime(self._now())
        if out:
            self._cache.put(cache_key, out, observed_at=observed_at, fetched_at=fetched_at, ttl_s=ttl_s, truncated=truncated_any)
        label, age = classify_staleness("monies", observed_at, fetched_at, present=bool(out))
        return StalenessEnvelope(
            data=out,
            observed_at=observed_at,
            fetched_at=fetched_at,
            age_sec=age,
            label=label,
            source=f"orats_{tier.value}",
            quote_grade=self._grade_for_tier(tier),
            truncated=truncated_any,
        )

    async def get_wham(
        self,
        symbols: Sequence[str] = ("SPY", "QQQ", "IWM"),
        *,
        priority: BudgetPriority = BudgetPriority.P2_SCAN,
        ttl_s: float = 2_100.0,
    ) -> StalenessEnvelope[dict[str, OratsWhamRow]]:
        """Fetch hourly macro event implied moves & weekend-adjusted IV (`/datav2/wham`)."""
        tier = await self._ensure_tier()
        if tier is OratsTier.UNAVAILABLE:
            return self._absent_envelope({})

        chunks = self._chunk_symbols(symbols)
        if not chunks:
            return self._absent_envelope({})

        now_utc = utc_datetime(self._now())
        cache_key = "wham:" + ",".join(sym for chunk in chunks for sym in chunk)
        hit = self._cache.get(cache_key, now_utc)
        if hit is not None:
            label, age = classify_staleness("wham", hit.observed_at, now_utc)
            return StalenessEnvelope(
                data=dict(hit.value),
                observed_at=hit.observed_at,
                fetched_at=hit.fetched_at,
                age_sec=age,
                label=label,
                source=f"orats_{tier.value}",
                quote_grade=self._grade_for_tier(tier),
                truncated=hit.truncated,
            )

        out: dict[str, OratsWhamRow] = {}
        truncated_any = False
        for chunk in chunks:
            rows, trunc = await self._request_rows(
                "/datav2/wham",
                params={"ticker": ",".join(chunk)},
                capability="vol_surface",
                priority=priority,
            )
            truncated_any = truncated_any or trunc
            for raw in rows:
                norm = normalize_wham_row(raw)
                if norm is not None:
                    out[norm.symbol] = norm

        obs_candidates = [r.quote_at for r in out.values() if r.quote_at is not None]
        observed_at = min(obs_candidates) if obs_candidates else None
        fetched_at = utc_datetime(self._now())
        if out:
            self._cache.put(cache_key, out, observed_at=observed_at, fetched_at=fetched_at, ttl_s=ttl_s, truncated=truncated_any)
        label, age = classify_staleness("wham", observed_at, fetched_at, present=bool(out))
        return StalenessEnvelope(
            data=out,
            observed_at=observed_at,
            fetched_at=fetched_at,
            age_sec=age,
            label=label,
            source=f"orats_{tier.value}",
            quote_grade=self._grade_for_tier(tier),
            truncated=truncated_any,
        )

    async def get_chain_strikes(
        self,
        symbol: str,
        *,
        expiries: Sequence[date] | None = None,
        min_dte: int = 7,
        max_dte: int = 65,
        min_delta: float = 0.05,
        max_delta: float = 0.95,
        target_dte: int = 35,
        spot_hint: float | None = None,
        div_yield: float = 0.0,
        priority: BudgetPriority = BudgetPriority.P2_SCAN,
        ttl_s: float | None = None,
    ) -> StalenessEnvelope[dict[str, OratsStrikeQuote]]:
        """Fetch normalised Call & Put chain quotes/greeks keyed by compact OCC symbol."""
        tier = await self._ensure_tier()
        sym = _clean_symbol(symbol)
        if tier is OratsTier.UNAVAILABLE or not sym:
            return self._absent_envelope({})

        dataset_kind = "live_chain" if tier in (OratsTier.LIVE_OPRA, OratsTier.LIVE_DERIVED) else "delayed_quotes"
        effective_ttl = (25.0 if dataset_kind == "live_chain" else 180.0) if ttl_s is None else ttl_s
        exp_csv = ",".join(sorted({d.isoformat() for d in expiries})) if expiries else ""
        cache_key = f"chain:{tier.value}:{sym}:{exp_csv}:{min_dte}-{max_dte}:{min_delta}-{max_delta}"

        now_utc = utc_datetime(self._now())
        hit = self._cache.get(cache_key, now_utc)
        if hit is not None:
            label, age = classify_staleness(dataset_kind, hit.observed_at, now_utc)
            return StalenessEnvelope(
                data=dict(hit.value),
                observed_at=hit.observed_at,
                fetched_at=hit.fetched_at,
                age_sec=age,
                label=label,
                source=f"orats_{tier.value}",
                quote_grade=self._grade_for_tier(tier),
                truncated=hit.truncated,
            )

        def _row_rank(r: Mapping[str, Any]) -> tuple[float, float, str]:
            r_dte = _finite_float(r.get("dte"))
            dte_dist = abs((r_dte if r_dte is not None else 999.0) - float(target_dte))
            r_strike = _finite_float(r.get("strike")) or 0.0
            ref_spot = spot_hint if (spot_hint is not None and spot_hint > 0) else (_finite_float(r.get("stockPrice")) or r_strike)
            strike_dist = abs(r_strike - ref_spot)
            return (dte_dist, strike_dist, str(r.get("expirDate", "")))

        if tier is OratsTier.LIVE_OPRA:
            if exp_csv:
                path = "/datav2/live/strikes/monthly"
                params: dict[str, Any] = {"ticker": sym, "expiry": exp_csv}
            else:
                path = "/datav2/live/strikes"
                params = {"ticker": sym, "dte": f"{min_dte},{max_dte}", "delta": f"{min_delta},{max_delta}"}
        elif tier is OratsTier.LIVE_DERIVED:
            if exp_csv:
                path = "/datav2/live/derived/strikes/monthly"
                params = {"ticker": sym, "expiry": exp_csv}
            else:
                path = "/datav2/live/derived/strikes"
                params = {"ticker": sym, "dte": f"{min_dte},{max_dte}", "delta": f"{min_delta},{max_delta}"}
        else:
            path = "/datav2/strikes"
            params = {"ticker": sym, "dte": f"{min_dte},{max_dte}", "delta": f"{min_delta},{max_delta}"}

        rows, trunc = await self._request_rows(
            path,
            params=params,
            capability="quotes_greeks",
            priority=priority,
            sort_key=_row_rank,
        )

        exp_filter = set(expiries) if expiries else None
        out: dict[str, OratsStrikeQuote] = {}
        for raw in rows:
            paired = normalize_paired_strike_row(raw, tier=tier, div_yield=div_yield)
            if paired is None:
                continue
            call_q, put_q = paired
            if exp_filter is not None and call_q.expiry not in exp_filter:
                continue
            out[call_q.symbol] = call_q
            out[put_q.symbol] = put_q

        # Cap total emitted contracts at MAX_PROVIDER_ROWS deterministically
        if len(out) > MAX_PROVIDER_ROWS:
            trunc = True
            ref_spot = spot_hint or 0.0
            ranked = sorted(
                out.values(),
                key=lambda q: (
                    abs(q.dte - target_dte),
                    abs(q.strike - (ref_spot or q.parity_implied_spot or q.strike)),
                    q.symbol,
                ),
            )[:MAX_PROVIDER_ROWS]
            out = {q.symbol: q for q in ranked}

        obs_candidates = [q.quote_at for q in out.values() if q.quote_at is not None]
        observed_at = min(obs_candidates) if obs_candidates else None
        fetched_at = utc_datetime(self._now())
        if out and effective_ttl > 0:
            self._cache.put(cache_key, out, observed_at=observed_at, fetched_at=fetched_at, ttl_s=effective_ttl, truncated=trunc)
        label, age = classify_staleness(dataset_kind, observed_at, fetched_at, present=bool(out))
        return StalenessEnvelope(
            data=out,
            observed_at=observed_at,
            fetched_at=fetched_at,
            age_sec=age,
            label=label,
            source=f"orats_{tier.value}",
            quote_grade=self._grade_for_tier(tier),
            truncated=trunc,
        )

    async def get_option_quotes(
        self,
        occ_symbols: Sequence[str],
        *,
        div_yield: float = 0.0,
        priority: BudgetPriority = BudgetPriority.P1_ORDER,
        bypass_cache: bool = False,
        ttl_s: float = 8.0,
    ) -> StalenessEnvelope[dict[str, OratsStrikeQuote]]:
        """Batch-fetch per-leg option quotes & greeks (`/datav2/*/strikes/options`, <=10 OCC/call)."""
        tier = await self._ensure_tier()
        if tier is OratsTier.UNAVAILABLE:
            return self._absent_envelope({})

        chunks = self._chunk_symbols(occ_symbols, allow_occ=True)
        if not chunks:
            return self._absent_envelope({})

        dataset_kind = "live_quotes" if tier in (OratsTier.LIVE_OPRA, OratsTier.LIVE_DERIVED) else "delayed_quotes"
        now_utc = utc_datetime(self._now())
        cache_key = f"optquotes:{tier.value}:" + ",".join(sym for chunk in chunks for sym in chunk)

        if not bypass_cache:
            hit = self._cache.get(cache_key, now_utc)
            if hit is not None:
                label, age = classify_staleness(dataset_kind, hit.observed_at, now_utc)
                return StalenessEnvelope(
                    data=dict(hit.value),
                    observed_at=hit.observed_at,
                    fetched_at=hit.fetched_at,
                    age_sec=age,
                    label=label,
                    source=f"orats_{tier.value}",
                    quote_grade=self._grade_for_tier(tier),
                    truncated=hit.truncated,
                )

        if tier is OratsTier.LIVE_OPRA:
            path = "/datav2/live/strikes/options"
        elif tier is OratsTier.LIVE_DERIVED:
            path = "/datav2/live/derived/strikes/options"
        else:
            path = "/datav2/strikes/options"

        out: dict[str, OratsStrikeQuote] = {}
        truncated_any = False
        for chunk in chunks:
            rows, trunc = await self._request_rows(
                path,
                params={"tickers": ",".join(chunk)},
                capability="quotes_greeks",
                priority=priority,
            )
            truncated_any = truncated_any or trunc
            for raw in rows:
                norm = normalize_option_row(raw, tier=tier, div_yield=div_yield)
                if norm is not None:
                    out[norm.symbol] = norm

        obs_candidates = [q.quote_at for q in out.values() if q.quote_at is not None]
        observed_at = min(obs_candidates) if obs_candidates else None
        fetched_at = utc_datetime(self._now())
        if out and ttl_s > 0:
            self._cache.put(cache_key, out, observed_at=observed_at, fetched_at=fetched_at, ttl_s=ttl_s, truncated=truncated_any)
        label, age = classify_staleness(dataset_kind, observed_at, fetched_at, present=bool(out))
        return StalenessEnvelope(
            data=out,
            observed_at=observed_at,
            fetched_at=fetched_at,
            age_sec=age,
            label=label,
            source=f"orats_{tier.value}",
            quote_grade=self._grade_for_tier(tier),
            truncated=truncated_any,
        )

    async def get_eod_history(
        self,
        dataset: Literal["cores", "summaries", "ivrank", "strikes"],
        symbols: Sequence[str],
        *,
        trade_date: date,
        dte_range: tuple[int, int] | None = (7, 65),
        delta_range: tuple[float, float] | None = (0.05, 0.95),
        priority: BudgetPriority = BudgetPriority.P3_BACKFILL,
    ) -> StalenessEnvelope[dict[str, Any]]:
        """Fetch immutable EOD historical ORATS snapshots (`/datav2/hist/*`) cached permanently in SQLite."""
        tier = await self._ensure_tier()
        if tier is OratsTier.UNAVAILABLE:
            return self._absent_envelope({})

        chunks = self._chunk_symbols(symbols)
        if not chunks:
            return self._absent_envelope({})

        all_syms = [sym for chunk in chunks for sym in chunk]
        td_iso = trade_date.isoformat()
        kv_key = f"{_KV_CACHE_PREFIX}hist:{dataset}:{td_iso}:{','.join(all_syms)}"
        now_utc = utc_datetime(self._now())

        # Check immutable SQLite cache when trade_date is strictly in the past
        is_historical = trade_date < now_utc.date()
        if is_historical and self.store is not None:
            try:
                saved = self.store.kv_get(kv_key)
                if isinstance(saved, dict) and isinstance(saved.get("rows"), list):
                    hydrated = self._parse_hist_rows(dataset, saved["rows"])
                    obs = datetime.combine(trade_date, datetime.min.time(), tzinfo=UTC)
                    return StalenessEnvelope(
                        data=hydrated,
                        observed_at=obs,
                        fetched_at=now_utc,
                        age_sec=(now_utc - obs).total_seconds(),
                        label=StalenessLabel.FRESH,
                        source="orats_hist_cache",
                        quote_grade=QuoteGrade.DELAYED,
                        truncated=bool(saved.get("truncated", False)),
                    )
            except StateUnavailable:
                pass

        path = f"/datav2/hist/{dataset}"
        raw_accum: list[dict[str, Any]] = []
        truncated_any = False

        for chunk in chunks:
            params: dict[str, Any] = {"ticker": ",".join(chunk), "tradeDate": td_iso}
            if dataset == "cores":
                params["fields"] = _CORE_FIELDS
            elif dataset == "summaries":
                params["fields"] = _SUMMARY_FIELDS
            elif dataset == "ivrank":
                params["fields"] = _IVRANK_FIELDS
            elif dataset == "strikes":
                if dte_range is not None:
                    params["dte"] = f"{dte_range[0]},{dte_range[1]}"
                if delta_range is not None:
                    params["delta"] = f"{delta_range[0]},{delta_range[1]}"
            rows, trunc = await self._request_rows(
                path,
                params=params,
                capability="eod_history",
                priority=priority,
                max_bytes=8 * 1024 * 1024,
            )
            truncated_any = truncated_any or trunc
            raw_accum.extend(rows)

        if len(raw_accum) > MAX_PROVIDER_ROWS:
            truncated_any = True
            raw_accum = raw_accum[:MAX_PROVIDER_ROWS]

        if is_historical and raw_accum and self.store is not None:
            try:
                self.store.kv_set(kv_key, {"rows": raw_accum, "truncated": truncated_any})
            except StateUnavailable:
                pass

        parsed_out = self._parse_hist_rows(dataset, raw_accum)
        obs = datetime.combine(trade_date, datetime.min.time(), tzinfo=UTC) if parsed_out else None
        fetched_at = utc_datetime(self._now())
        label, age = classify_staleness("eod_history", obs, fetched_at, present=bool(parsed_out))
        return StalenessEnvelope(
            data=parsed_out,
            observed_at=obs,
            fetched_at=fetched_at,
            age_sec=age,
            label=label,
            source="orats_hist",
            quote_grade=QuoteGrade.DELAYED if parsed_out else QuoteGrade.UNAVAILABLE,
            truncated=truncated_any,
        )

    @staticmethod
    def _parse_hist_rows(dataset: str, rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if dataset == "cores":
            for r in rows:
                norm = normalize_core_row(r)
                if norm is not None:
                    out[norm.symbol] = norm
        elif dataset == "summaries":
            for r in rows:
                norm = normalize_summary_row(r)
                if norm is not None:
                    out[norm.symbol] = norm
        elif dataset == "ivrank":
            for r in rows:
                norm = normalize_ivrank_row(r)
                if norm is not None:
                    out[norm.symbol] = norm
        elif dataset == "strikes":
            for r in rows:
                paired = normalize_paired_strike_row(r, tier=OratsTier.DELAYED)
                if paired is not None:
                    c_q, p_q = paired
                    out[c_q.symbol] = c_q
                    out[p_q.symbol] = p_q
        return out

    async def get_vol_inputs_bundle(
        self,
        symbols: Sequence[str],
        *,
        confirmed_earnings: Mapping[str, tuple[date | None, str | None]] | None = None,
        priority: BudgetPriority = BudgetPriority.P2_SCAN,
    ) -> StalenessEnvelope[dict[str, VolInputs]]:
        """Fetch `cores` + `summaries` + `ivrank` and return normalised `VolInputs` per symbol."""
        tier = await self._ensure_tier()
        if tier is OratsTier.UNAVAILABLE:
            return self._absent_envelope({})

        cores_env = await self.get_cores(symbols, priority=priority)
        summaries_env = await self.get_summaries(symbols, priority=priority)
        ivrank_env = await self.get_ivrank(symbols, priority=priority)

        all_syms = sorted(set(cores_env.data) | set(summaries_env.data) | set(ivrank_env.data))
        now_utc = utc_datetime(self._now())
        out: dict[str, VolInputs] = {}
        for sym in all_syms:
            conf_date, conf_tod = (None, None)
            if confirmed_earnings and sym in confirmed_earnings:
                conf_date, conf_tod = confirmed_earnings[sym]
            vi = to_vol_inputs(
                core=cores_env.data.get(sym),
                summary=summaries_env.data.get(sym),
                ivrank=ivrank_env.data.get(sym),
                confirmed_next_earn=conf_date,
                confirmed_next_earn_tod=conf_tod,
                asof=now_utc,
            )
            if vi is not None:
                out[sym] = vi

        obs_candidates = [
            ts
            for ts in (summaries_env.observed_at, ivrank_env.observed_at, cores_env.observed_at)
            if ts is not None
        ]
        observed_at = min(obs_candidates) if obs_candidates else None
        label, age = classify_staleness(
            "live_summaries" if tier in (OratsTier.LIVE_OPRA, OratsTier.LIVE_DERIVED) else "delayed_summaries",
            observed_at,
            now_utc,
            present=bool(out),
        )
        return StalenessEnvelope(
            data=out,
            observed_at=observed_at,
            fetched_at=now_utc,
            age_sec=age,
            label=label,
            source=f"orats_{tier.value}",
            quote_grade=self._grade_for_tier(tier),
            truncated=cores_env.truncated or summaries_env.truncated or ivrank_env.truncated,
        )

    async def desk_vol_hook(
        self,
        underlying: str,
        quotes: Mapping[str, ContractQuote],
        now: datetime | None = None,
        *,
        confirmed_next_earn: date | None = None,
        confirmed_next_earn_tod: str | None = None,
    ) -> tuple[dict[str, ContractQuote], VolInputs | None]:
        """Drop-in `DeskHooks.vol(underlying, quotes, now)` overlay for Slice A's `options_desk_engine`."""
        tier = await self._ensure_tier()
        if tier is OratsTier.UNAVAILABLE:
            return dict(quotes), None

        sym = _clean_symbol(underlying)
        if not sym:
            return dict(quotes), None

        expiries = sorted({q.expiry for q in quotes.values()})
        now_utc = utc_datetime(now or self._now())
        today = now_utc.date()
        strikes_env = await self.get_chain_strikes(
            sym,
            min_dte=max(0, (min(expiries) - today).days - 1) if expiries else 7,
            max_dte=max(1, (max(expiries) - today).days + 1) if expiries else 65,
            priority=BudgetPriority.P1_ORDER,
        )
        orats_map = {} if strikes_env.truncated else strikes_env.data
        live_fields = {f.name for f in dataclasses.fields(ContractQuote)}
        merged_quotes: dict[str, ContractQuote] = {}
        delay = 900 if tier is OratsTier.DELAYED else 0
        for occ, q in quotes.items():
            oq = orats_map.get(occ)
            if (oq is None or oq.quote_at is None or not (
                delay <= (now_utc - oq.quote_at).total_seconds() < delay + 120
            )):
                merged_quotes[occ] = q
                continue
            # R2: upgrade quote bid/ask to ORATS Live OPRA when Alpaca feed is indicative
            if (
                tier is OratsTier.LIVE_OPRA
                and oq.bid is not None
                and oq.ask is not None
                and getattr(q, "grade", "indicative") != QuoteGrade.REALTIME.value
            ):
                merged_quotes[occ] = oq.to_contract_quote(grade_override=QuoteGrade.REALTIME)
                continue
            iv_val = oq.smv_vol if oq.smv_vol is not None else oq.mid_iv
            upd: dict[str, Any] = {
                "delta": oq.delta if oq.delta is not None else q.delta,
                "iv": iv_val if iv_val is not None else q.iv,
                "open_interest": oq.open_interest if oq.open_interest is not None else q.open_interest,
            }
            if "greeks_source" in live_fields and oq.delta is not None:
                upd["greeks_source"] = "orats"
            if "volume" in live_fields and oq.volume is not None:
                upd["volume"] = oq.volume
            merged_quotes[occ] = dataclasses.replace(q, **upd)

        conf = {sym: (confirmed_next_earn, confirmed_next_earn_tod)} if confirmed_next_earn is not None else None
        vol_env = await self.get_vol_inputs_bundle([sym], confirmed_earnings=conf)
        return merged_quotes, vol_env.data.get(sym)


__all__ = [
    "BudgetPriority",
    "MAX_PROVIDER_ROWS",
    "MAX_TICKERS_PER_CALL",
    "OratsBudgetExhausted",
    "OratsClient",
    "OratsCoreRow",
    "OratsEarningsDateRow",
    "OratsHistoricalEarningsMove",
    "OratsIvRankRow",
    "OratsMoniesTermRow",
    "OratsRequestBudget",
    "OratsStrikeQuote",
    "OratsSummaryRow",
    "OratsTier",
    "OratsWhamRow",
    "QuoteGrade",
    "QuoteGradeDecision",
    "StalenessEnvelope",
    "StalenessLabel",
    "TIER_QUOTA_SPECS",
    "TierQuotaSpec",
    "VolInputs",
    "as_decimal_vol",
    "as_percentile_0_100",
    "classify_staleness",
    "merge_quotes_for_chain",
    "normalize_core_row",
    "normalize_ivrank_row",
    "normalize_monies_pair",
    "normalize_option_delta",
    "normalize_option_row",
    "normalize_paired_strike_row",
    "normalize_summary_row",
    "normalize_wham_row",
    "pct_to_decimal",
    "probe_alpaca_opra_entitlement",
    "resolve_quote_grade",
    "to_vol_inputs",
    "weakest",
]
