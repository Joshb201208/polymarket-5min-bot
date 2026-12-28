"""Interactive Brokers adapter (BROKER=ibkr). Importing this package does not import
ib_async; IbkrClient talks to a narrow IbApi (ib_api.py), real = ib_async.IB built lazily."""

from __future__ import annotations

from decimal import Decimal

from stock_agent.broker_protocol import BrokerCapabilities

IBKR_CAPABILITIES = BrokerCapabilities(
    name="ibkr",
    combo_limit_sign="debit_positive",
    native_combo_orders=True,
    stock_option_combos=True,
    what_if_margin=True,
    per_execution_fills=True,
    real_commissions=True,
    fractional_shares=False,
    option_quote_grades=("realtime", "delayed"),
    native_vol_history=True,
    account_config_writable=False,
    activities_history_days=0,
    market_orders_for_options=False,  # live money: every option order is a capped limit
    min_commission_per_option_leg=Decimal("1.00"),
    session_recovery=True,
    option_permission_probe=True,
    gtc_life_days=80,  # renew well inside IBKR's GTC lifetime (ASSUMPTIONS Boot-5 / gtc row)
    gap_exit_on_unfilled_stop=True,
    native_bracket=True,  # used only while client.stage2_enabled() (Stage 2 fast path)
)


def __getattr__(name: str):
    if name == "IbkrClient":
        from stock_agent.ibkr.client import IbkrClient  # ibkr_equity_broker_engineer (feat/ibkr-equity)

        return IbkrClient
    raise AttributeError(name)


__all__ = ["IBKR_CAPABILITIES", "IbkrClient"]
