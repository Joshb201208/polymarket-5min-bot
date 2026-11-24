"""Alpaca per-contract options fees, as dated schedules.

Source: Alpaca Securities "Broker Fee Schedule", revised 17 November 2026,
https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf (read 24 Nov 2026).
Equity options, retail order flow:

- commission: $0 (index options carry $0.50 per contract; the desk trades ETF options only)
- Options Regulatory Fee (ORF): $0.015 per contract, buys and sells
- OCC clearing fee: $0.025 per contract, buys and sells
- FINRA CAT: $0.000003 per executed equivalent share, 100 shares per contract, buys and sells
- FINRA TAF: $0 per contract, sells only
- SEC transaction fee: 0.0000206 x trade value, sells only

When Alpaca revises the schedule, append a new `FeeSchedule` with its effective
date; never edit a past row, so old trades keep the fees that applied to them.
Trades dated before the first row use the first row (no older schedule is recorded).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

CONTRACT_MULTIPLIER = 100


@dataclass(frozen=True)
class FeeSchedule:
    effective: date
    source: str
    commission_per_contract: float
    orf_per_contract: float
    occ_per_contract: float
    cat_per_share: float
    taf_per_contract_sell: float
    sec_rate_sell: float
    index_option_fee_per_contract: float


SCHEDULES: tuple[FeeSchedule, ...] = (
    FeeSchedule(
        effective=date(2026, 11, 17),
        source="https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf (revised 2026-11-17)",
        commission_per_contract=0.0,
        orf_per_contract=0.015,
        occ_per_contract=0.025,
        cat_per_share=0.000003,
        taf_per_contract_sell=0.0,
        sec_rate_sell=0.0000206,
        index_option_fee_per_contract=0.50,
    ),
)


def schedule_for(trade_date: date | None) -> FeeSchedule:
    """The schedule in force on `trade_date` (latest row with effective <= date)."""
    if trade_date is None:
        return SCHEDULES[-1]
    chosen = SCHEDULES[0]
    for s in SCHEDULES:
        if s.effective <= trade_date:
            chosen = s
    return chosen


def option_fees(contracts: int, side: str, price: float, trade_date: date | None = None,
                *, index_option: bool = False) -> float:
    """Dollar fees for one fill of `contracts` at per-share `price` on `side` ('buy'/'sell')."""
    if contracts < 0:
        raise ValueError("contracts must be >= 0")
    if side not in ("buy", "sell"):
        raise ValueError(f"side must be 'buy' or 'sell', not {side!r}")
    s = schedule_for(trade_date)
    per = s.commission_per_contract + s.orf_per_contract + s.occ_per_contract + s.cat_per_share * CONTRACT_MULTIPLIER
    if index_option:
        per += s.index_option_fee_per_contract
    fee = per * contracts
    if side == "sell":
        fee += s.taf_per_contract_sell * contracts
        fee += s.sec_rate_sell * max(price, 0.0) * CONTRACT_MULTIPLIER * contracts
    return fee
