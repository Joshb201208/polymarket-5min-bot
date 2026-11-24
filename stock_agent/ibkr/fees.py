"""Dated IBKR Singapore U.S. option fee reservation, not the actual fee ledger.

Explicit direct CBOE and verified US equity/ETF SMART routes have separate
allowances. Sources checked 2026-11-24:

- IBKR SG: direct $1/contract, $1 minimum per combo leg, OCC, CAT, GST, and
  Oct 1 through Dec 31 options TAF holiday:
  https://www.interactivebrokers.com.sg/en/pricing/commissions-options.php
- Cboe venue schedule effective Nov 9, fee codes dated Nov 23:
  https://www.cboe.com/us/options/membership/fee_schedule/cboe/
  https://www.cboe.com/us/options/membership/fee_schedule/cboe/?csv=true&feedate=2026-11-23
- IBKR client ORF effective November 1, up to $0.024 / contract-side, and CBOE $0.01248:
  https://www.interactivebrokers.com/support/faq/content/options-regulatory-fee-orf-1112364993
- Venue examples for the conservative SMART allowance, not exhaustive:
  https://www.cboe.com/us/options/membership/fee_schedule/bzx/
  https://www.miaxglobal.com/sites/default/files/filing-files/SR_SAPPHIRE_2026_30_1.pdf
- SEC Section 31 $20.60/million, effective April 4, 2026:
  https://www.sec.gov/rules-regulations/fee-rate-advisories/2026-2

No rebates assumed. Venue allowances cover fee code uncertainty; a separate
sell-side buffer covers $12,135.92 of proceeds per contract (or the supplied
higher estimated premium). Reconcile real execId fees separately; never use
the reservation as the live score. Expire the row at the end of the TAF holiday.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_CEILING, Decimal
from enum import StrEnum
from zoneinfo import ZoneInfo

from stock_agent.broker import BrokerError
from stock_agent.ibkr.contracts import ContractError, occ_from_local_symbol, parse_occ

D = Decimal
_NY = ZoneInfo("America/New_York")


class OptionFeeRoute(StrEnum):
    CBOE = "CBOE"
    SMART = "SMART"


CBOE_FEE_ROOTS = frozenset({"XSP", "SPY"})
# XSP: at least the largest explicit XSP transaction fee (XB/MY).
# SPY: $1.50 allowance over the dated penny route codes (RF $0.75; RJ $1.17)
# and possible add-ons; not a claimed broker pass-through.
_CBOE_EXCHANGE_BOUND = (("XSP", D("0.50")), ("SPY", D("1.50")))


@dataclass(frozen=True)
class IbkrOptionFeeSchedule:
    effective: date
    base_max_per_contract: Decimal          # top tier (premium >= 0.10)
    min_per_order: Decimal                  # minimum per order / per combo leg
    occ_per_contract: Decimal
    cat_per_contract: Decimal
    sec_rate_sell: Decimal                  # x proceeds
    gst_multiplier: Decimal                 # Singapore entity
    orf_per_contract: Decimal | None        # None = unconfirmed -> no bound
    exchange_max_per_contract: Decimal | None  # optional schedule-wide override for explicit dated models
    through: date
    sec_sell_reserve: Decimal
    exchange_by_root: tuple[tuple[str, Decimal], ...]
    smart_exchange_max_per_contract: Decimal | None = None
    smart_orf_per_contract: Decimal | None = None
    smart_taf_per_sell_contract: Decimal | None = None


SCHEDULES: tuple[IbkrOptionFeeSchedule, ...] = (
    IbkrOptionFeeSchedule(
        effective=date(2026, 11, 24),
        base_max_per_contract=D("1.00"), min_per_order=D("1.00"),
        occ_per_contract=D("0.025"), cat_per_contract=D("0.0003"),
        sec_rate_sell=D("0.0000206"), gst_multiplier=D("1.09"),
        orf_per_contract=D("0.01248"),
        exchange_max_per_contract=None,
        through=date(2026, 12, 31), sec_sell_reserve=D("0.25"),
        exchange_by_root=_CBOE_EXCHANGE_BOUND,
        # Apply the same allowance to every penny class; ignore all rebates.
        smart_exchange_max_per_contract=D("2.00"),
        smart_orf_per_contract=D("0.024"),
        smart_taf_per_sell_contract=D("0"),  # IBKR holiday, Oct 1–Dec 31 inclusive
    ),
)


def schedule_for(day: date) -> IbkrOptionFeeSchedule:
    eligible = [s for s in SCHEDULES if s.effective <= day <= s.through]
    if not eligible:
        raise BrokerError("rejected", "IBKR option fee schedule is not in force on this date", path="ibkr:fees")
    return max(eligible, key=lambda s: s.effective)


def _ny_day(now: datetime | date) -> date:
    if isinstance(now, datetime):
        if now.tzinfo is None or now.utcoffset() is None:
            raise BrokerError("rejected", "IBKR option fee clock has no time zone", path="ibkr:fees")
        return now.astimezone(_NY).date()
    return now


def sell_proceeds_cap(now: datetime | date) -> Decimal:
    """Gross USD proceeds per sell-leg contract supported by the flat SEC reserve."""
    s = schedule_for(_ny_day(now))
    return s.sec_sell_reserve / s.sec_rate_sell


def option_fee_bound(contracts: int = 1, *, side: str = "sell", premium: Decimal | float | None = None,
                     now: datetime | date, schedule: IbkrOptionFeeSchedule | None = None,
                     symbol: str | None = None, route: OptionFeeRoute | str | None = None,
                     us_equity_underlying: bool = False) -> Decimal:
    """Per-leg per-contract USD reservation incl. GST, not the measured fee.

    SMART callers must attest the IBKR underlying is a US-listed equity/ETF.
    Use one contract when reserving a possibly split execution's fees.
    """
    if contracts < 1:
        raise ValueError("contracts must be >= 1")
    if side not in ("buy", "sell"):
        raise ValueError(f"side must be 'buy' or 'sell', not {side!r}")
    if (isinstance(symbol, str) and 1 <= len(symbol) <= 16 and symbol.isascii()
            and symbol.replace(".", "").replace("-", "").isalnum() and symbol == symbol.upper()):
        root = symbol
    else:
        try:
            root = parse_occ(occ_from_local_symbol(symbol or "")).root
        except (ContractError, ValueError):
            root = ""
    smart = route == OptionFeeRoute.SMART
    if not ((route == OptionFeeRoute.CBOE and root in CBOE_FEE_ROOTS)
            or (smart and root and root != "XSP" and us_equity_underlying is True)):
        raise BrokerError("rejected", "IBKR option fee route or product is unlisted", path="ibkr:fees")
    day = _ny_day(now)
    s = schedule or schedule_for(day)
    if not s.effective <= day <= s.through:
        raise BrokerError("rejected", "IBKR option fee inputs unconfirmed for this date", path="ibkr:fees")
    n = D(contracts)
    price = D(str(premium)) if premium is not None else None
    if price is not None and (not price.is_finite() or price < 0):
        raise ValueError("option premium must be finite and nonnegative")
    if smart:
        # Highest (lowest-volume) IBKR Pro tier. Unknown premium uses the top bracket.
        commission = (D(".25") if price is not None and price < D(".05") else
                      D(".50") if price is not None and price < D(".10") else D(".65"))
        venue, orf, taf = s.smart_exchange_max_per_contract, s.smart_orf_per_contract, s.smart_taf_per_sell_contract
    else:
        commission, orf, taf = s.base_max_per_contract, s.orf_per_contract, D(0)
        venue = s.exchange_max_per_contract
        if venue is None:
            venue = dict(s.exchange_by_root).get(root)
    if venue is None or orf is None or taf is None:
        raise BrokerError("rejected", "IBKR option fee product not covered by dated row", path="ibkr:fees")
    per = max(commission * n, s.min_per_order) / n + venue + orf + s.occ_per_contract + s.cat_per_contract
    if side == "sell":
        per += max(s.sec_sell_reserve, s.sec_rate_sell * (price or D(0)) * 100) + taf
    return (per * s.gst_multiplier).quantize(D("0.0001"), rounding=ROUND_CEILING)


__all__ = [
    "CBOE_FEE_ROOTS", "IbkrOptionFeeSchedule", "OptionFeeRoute", "SCHEDULES",
    "option_fee_bound", "schedule_for", "sell_proceeds_cap",
]
