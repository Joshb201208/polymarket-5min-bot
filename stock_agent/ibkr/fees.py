"""Dated IBKR Singapore U.S. option fee reservation, not the actual fee ledger.

Only the explicit direct CBOE route is covered; a quote/underlying on CBOE does
not make a SMART order eligible. Sources checked 2026-11-24:

- IBKR SG: direct $1/contract, $1 minimum per combo leg, OCC, CAT, GST, and
  Oct 1 through Dec 31 options TAF holiday:
  https://www.interactivebrokers.com.sg/en/pricing/commissions-options.php
- Cboe venue schedule effective Nov 9, fee codes dated Nov 23:
  https://www.cboe.com/us/options/membership/fee_schedule/cboe/
  https://www.cboe.com/us/options/membership/fee_schedule/cboe/?csv=true&feedate=2026-11-23
- Cboe ORF $0.001248/contract-side (August 2026 amendment):
  https://www.sec.gov/files/rules/sro/cboe/2026/34-106188-ex5.pdf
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


SCHEDULES: tuple[IbkrOptionFeeSchedule, ...] = (
    IbkrOptionFeeSchedule(
        effective=date(2026, 11, 24),
        base_max_per_contract=D("1.00"), min_per_order=D("1.00"),
        occ_per_contract=D("0.025"), cat_per_contract=D("0.0003"),
        sec_rate_sell=D("0.0000206"), gst_multiplier=D("1.09"),
        orf_per_contract=D("0.001248"),
        exchange_max_per_contract=None,
        through=date(2026, 12, 31), sec_sell_reserve=D("0.25"),
        exchange_by_root=_CBOE_EXCHANGE_BOUND,
    ),
)


def schedule_for(day: date) -> IbkrOptionFeeSchedule:
    eligible = [s for s in SCHEDULES if s.effective <= day <= s.through]
    if not eligible:
        raise BrokerError("rejected", "IBKR option fee schedule is not in force on this date", path="ibkr:fees")
    return max(eligible, key=lambda s: s.effective)


def option_fee_bound(contracts: int = 1, *, side: str = "sell", premium: Decimal | float = 0,
                     now: datetime | date, schedule: IbkrOptionFeeSchedule | None = None,
                     symbol: str | None = None, route: OptionFeeRoute | str | None = None) -> Decimal:
    """Upper fee bound per contract for one leg fill of `contracts` (USD, GST included)."""
    if contracts < 1:
        raise ValueError("contracts must be >= 1")
    if side not in ("buy", "sell"):
        raise ValueError(f"side must be 'buy' or 'sell', not {side!r}")
    if symbol in CBOE_FEE_ROOTS:
        root = symbol
    else:
        try:
            root = parse_occ(occ_from_local_symbol(symbol or "")).root
        except (ContractError, ValueError):
            root = ""
    if route != OptionFeeRoute.CBOE or root not in CBOE_FEE_ROOTS:
        raise BrokerError("rejected", "IBKR option fee route or product is unlisted", path="ibkr:fees")
    if isinstance(now, datetime):
        if now.tzinfo is None or now.utcoffset() is None:
            raise BrokerError("rejected", "IBKR option fee clock has no time zone", path="ibkr:fees")
        day = now.astimezone(_NY).date()
    else:
        day = now
    s = schedule or schedule_for(day)
    if not s.effective <= day <= s.through or s.orf_per_contract is None:
        raise BrokerError("rejected", "IBKR option fee inputs unconfirmed for this date", path="ibkr:fees")
    n = D(contracts)
    base = max(s.base_max_per_contract * n, s.min_per_order) / n
    venue = dict(s.exchange_by_root).get(root) if s.exchange_max_per_contract is None else s.exchange_max_per_contract
    if venue is None:
        raise BrokerError("rejected", "IBKR option fee product not covered by dated row", path="ibkr:fees")
    per = base + venue + s.orf_per_contract + s.occ_per_contract + s.cat_per_contract
    if side == "sell":
        price = D(str(premium))
        if not price.is_finite() or price < 0:
            raise ValueError("sell premium must be finite and nonnegative")
        per += max(s.sec_sell_reserve, s.sec_rate_sell * price * 100)
    return (per * s.gst_multiplier).quantize(D("0.0001"), rounding=ROUND_CEILING)


__all__ = ["CBOE_FEE_ROOTS", "IbkrOptionFeeSchedule", "OptionFeeRoute", "SCHEDULES", "option_fee_bound", "schedule_for"]
