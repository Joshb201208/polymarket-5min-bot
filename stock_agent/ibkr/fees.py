"""IBKR option fee bound per leg per contract, as dated schedules (IBKR Singapore, US options).

The bound is an upper estimate used before an order exists; real fees come from the
CommissionReport afterwards (fills.py). Production formula, per leg and side:

    (max(base_per_contract * n, min_per_order) / n  +  exchange  +  ORF  +  OCC  +  CAT
     + SEC on sells) * GST

base is the top tiered rate (premium unknown at bound time). A schedule row with an
unconfirmed input (None) refuses the bound rather than guessing; the desk then treats the
fee as unknown. Sources (read 24 Nov 2026):

- commissions, tiers, per-leg minimum: https://www.interactivebrokers.com.sg/en/pricing/commissions-options.php
- ORF: https://www.interactivebrokers.com/support/faq/content/options-regulatory-fee-orf-1112364993
- Cboe exchange fees: https://www.cboe.com/us/options/membership/fee_schedule/cboe/
- SEC Section 31 rate: https://www.sec.gov/files/rules/sro/cboe/2026/34-106188-ex5.pdf

Append a new row with its effective date when a source changes; never edit a past row.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from stock_agent.broker import BrokerError

D = Decimal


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
    exchange_max_per_contract: Decimal | None  # worst venue fee; None = unconfirmed


SCHEDULES: tuple[IbkrOptionFeeSchedule, ...] = (
    IbkrOptionFeeSchedule(
        effective=date(2026, 11, 24),
        base_max_per_contract=D("0.65"), min_per_order=D("1.00"),
        occ_per_contract=D("0.025"), cat_per_contract=D("0.0003"),
        sec_rate_sell=D("0.0000206"), gst_multiplier=D("1.09"),
        orf_per_contract=D("0.001248"),
        exchange_max_per_contract=None,  # pending strategy_analyst's confirmed Cboe/route row
    ),
)


def schedule_for(day: date) -> IbkrOptionFeeSchedule:
    chosen = SCHEDULES[0]
    for s in SCHEDULES:
        if s.effective <= day:
            chosen = s
    return chosen


def option_fee_bound(contracts: int = 1, *, side: str = "sell", premium: Decimal | float = 0,
                     now: datetime | date, schedule: IbkrOptionFeeSchedule | None = None) -> Decimal:
    """Upper fee bound per contract for one leg fill of `contracts` (USD, GST included)."""
    if contracts < 1:
        raise ValueError("contracts must be >= 1")
    if side not in ("buy", "sell"):
        raise ValueError(f"side must be 'buy' or 'sell', not {side!r}")
    s = schedule or schedule_for(now.date() if isinstance(now, datetime) else now)
    if s.orf_per_contract is None or s.exchange_max_per_contract is None:
        raise BrokerError("rejected", "IBKR option fee inputs unconfirmed for this date", path="ibkr:fees")
    n = D(contracts)
    base = max(s.base_max_per_contract * n, s.min_per_order) / n
    per = base + s.exchange_max_per_contract + s.orf_per_contract + s.occ_per_contract + s.cat_per_contract
    if side == "sell":
        per += s.sec_rate_sell * D(str(premium)) * 100
    return (per * s.gst_multiplier).quantize(D("0.0001"))


__all__ = ["IbkrOptionFeeSchedule", "SCHEDULES", "option_fee_bound", "schedule_for"]
