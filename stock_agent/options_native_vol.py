"""Independent native volatility admission. RV is historical, never an ORATS forecast."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from stock_agent.options_families import Family
from stock_agent.options_tables import CONDOR_ETFS

NATIVE_VOL_MODEL = "ibkr_iv30_rv30_proxy_v1"
_CREDIT = frozenset({Family.PUT_CREDIT_SPREAD, Family.CALL_CREDIT_SPREAD, Family.IRON_CONDOR})
_CHEAP = frozenset({Family.LONG_STRADDLE, Family.LONG_STRANGLE})


@dataclass(frozen=True)
class NativeVolProof:
    symbol: str
    iv30: float
    rv30: float
    percentile: float  # 0–100 empirical rank, not an interpolated IV forecast
    iv_history_count: int
    rv_return_count: int
    realtime_at: datetime
    expires_at: datetime
    calendar_id: str
    expiry_before: date | None  # issuer date; no expiry on or after this date
    official_macro_through: date | None  # official coverage of intended hold
    model: str = NATIVE_VOL_MODEL
    underlier_id: int | None = None
    connection_epoch: int | None = None

    def allows(self, family: Family, now: datetime) -> bool:
        if (
            self.model != NATIVE_VOL_MODEL or not self.symbol or not self.calendar_id
            or not all(t.utcoffset() is not None for t in (now, self.realtime_at, self.expires_at))
            or not self.realtime_at <= now < self.expires_at
            or self.expires_at > self.realtime_at + timedelta(seconds=30)
            or not 200 <= self.iv_history_count <= 252 or self.rv_return_count != 21
            or not all(math.isfinite(v) for v in (self.iv30, self.rv30, self.percentile))
            or not 0 < self.iv30 <= 5 or not 0 < self.rv30 <= 5 or not 0 <= self.percentile <= 100
        ):
            return False
        if self.symbol == "XSP":
            if (self.expiry_before is not None or self.official_macro_through is None or family not in _CREDIT
                    or type(self.underlier_id) is not int or self.underlier_id <= 0):
                return False
        elif family in _CREDIT:
            if self.official_macro_through is not None or self.expiry_before is None:
                return False
        elif family in _CHEAP:
            if self.official_macro_through is not None or self.symbol not in CONDOR_ETFS and self.expiry_before is None:
                return False
        if family in _CREDIT:
            floor, ratio, gap = (60, 1.15, .04) if family is Family.IRON_CONDOR else (55, 1.12, .03)
            return (
                (family is not Family.IRON_CONDOR or self.symbol == "XSP")
                and self.percentile >= floor and self.iv30 >= max(self.rv30 * ratio, self.rv30 + gap)
            )
        if family in _CHEAP:
            return self.percentile <= 40 and self.rv30 >= max(self.iv30 * 1.10, self.iv30 + .02)
        return False
