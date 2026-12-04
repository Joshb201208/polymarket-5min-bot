"""Cross-cutting IBKR cut-over & live-money coverage suite (notes/ibkr/requirements.md, I1-I30).

Covers:
  - I3: Lazy-import isolation under default BROKER=alpaca (stock_agent.ibkr & ib_async stay unloaded)
  - I1: Full Broker protocol method & signature parity across Broker, AlpacaClient, and IbkrClient
  - I1 / I5 / I10 / I13 / I15 / I23: IBKR_CAPABILITIES vs ALPACA_CAPABILITIES invariants
  - I9 / I19: Live gate & read-only first-contact handshake (reads + what_if work; all writes refused)
  - I17 / I18 / I21: IBKR Singapore SettledCash fallback, DayTradesRemaining=-1 vs 0/1 reserve brake,
    and $LEDGER:ALL foreign-cash USD-loan guard
  - I12 / I20: XSP IND@CBOE cash-settled PM-settled European index proof vs AM / physical fail-closed
  - I23 / I25: Option market-order refusal, credit-negative BAG limit sign without NonGuaranteed,
    and ibkr::auto_liquidate liquidation attribution
  - I26 (Amended): Zero-Alpaca-key boot under BROKER=ibkr keeps stock protection & options desk working
    while blocking unbacked stock research entries
  - I30: Equity-tiered exposure profile (SMALL < $25k: 5% XSP credit, 3% other, 40% open max loss,
    12 slots, 4 opens/session, 4%/8%/12% brakes, 12% correlated directional cluster)
  - I2 / R7: Public-repo privacy scan (synthetic account IDs only across stock_agent/ and tests/)
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
import inspect
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

from stock_agent.broker import AlpacaClient, BrokerError, BrokerOrder, OrderRequest
from stock_agent.broker_factory import broker_name, make_broker
from stock_agent.broker_protocol import ALPACA_CAPABILITIES, Broker
from stock_agent.health import HealthState
from stock_agent.ibkr import IBKR_CAPABILITIES, IbkrClient
from stock_agent.ibkr.account_map import map_account
from stock_agent.ibkr.combos import Quote, build_option_order
from stock_agent.ibkr.contracts import ConIdCache, index_settlement_proof
from stock_agent.ibkr.fills import LIQUIDATION_SOURCE
from stock_agent.ibkr.ib_types import AccountValue, Contract, ContractDetails
from stock_agent.ibkr_options_risk import IbkrTier, advance_tier, tier_policy
from stock_agent.options_book import Leg, StructState, Structure
from stock_agent.options_exec import ExecSpecError, is_broker_liquidation
from stock_agent.options_manager import OptionsManager
from stock_agent.options_policy import ExitReason, occ_symbol
from stock_agent.options_settings import OptionsMode, OptionsSettings
from stock_agent.scheduler import StockAgentScheduler
from tests.fakes import ET
from tests.fakes.ibkr import FakeGateway, FakeIbkr, client_kwargs, sync_ibkr_config, write_gateway_marker
from tests.options_support import main_config
from tests._preview_seam import previews_reenabled  # noqa: F401

SYNTHETIC_LIVE_ACCOUNT = "U0000001"
SYNTHETIC_MISMATCH_ACCOUNT = "U0000002"
NOW_UTC = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 1. I3: Lazy-import isolation under default BROKER=alpaca
# ---------------------------------------------------------------------------


def test_i3_default_alpaca_broker_never_imports_ibkr_or_ib_async() -> None:
    """I3: Importing stock_agent and constructing the default Alpaca broker leaves IBKR unloaded."""
    repo_root = Path(__file__).resolve().parents[1]
    code = (
        "import os, sys; "
        "os.environ.pop('BROKER', None); "
        "os.environ.setdefault('ALPACA_API_KEY', 'synthetic-key'); "
        "os.environ.setdefault('ALPACA_SECRET_KEY', 'synthetic-secret'); "
        "os.environ.setdefault('ALPACA_BASE_URL', 'https://paper-api.alpaca.markets'); "
        "from stock_agent.broker_factory import broker_name, make_broker; "
        "assert broker_name() == 'alpaca'; "
        "b = make_broker(); "
        "assert b.capabilities.name == 'alpaca'; "
        "leaked = [m for m in sys.modules if m == 'ib_async' or m.startswith(('ib_async.', 'stock_agent.ibkr'))]; "
        "assert not leaked, f'IBKR modules imported under BROKER=alpaca: {leaked}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Subprocess failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"

    with pytest.raises(ValueError, match="BROKER must be one of"):
        broker_name(environ={"BROKER": "robinhood"})


# ---------------------------------------------------------------------------
# 2. I1: Broker protocol parity & capabilities invariants
# ---------------------------------------------------------------------------


def test_i1_broker_protocol_and_signature_parity_across_alpaca_and_ibkr(world, tmp_path, monkeypatch) -> None:
    """I1: Every Broker protocol method/property exists on AlpacaClient and IbkrClient with compatible parameters."""
    protocol_members = [
        name
        for name, val in Broker.__dict__.items()
        if not name.startswith("_") and (callable(val) or isinstance(val, property))
    ]
    assert len(protocol_members) >= 19

    for cls in (AlpacaClient, IbkrClient):
        for member in protocol_members:
            assert hasattr(cls, member), f"{cls.__name__} missing Broker member {member!r}"
            proto_attr = getattr(Broker, member)
            impl_attr = getattr(cls, member)
            if isinstance(proto_attr, property):
                assert isinstance(impl_attr, property) or not callable(impl_attr), (
                    f"{cls.__name__}.{member} must be a property/attribute"
                )
                continue
            proto_sig = inspect.signature(proto_attr)
            impl_sig = inspect.signature(impl_attr)
            has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in impl_sig.parameters.values())
            for pname, param in proto_sig.parameters.items():
                if pname == "self" or param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                    continue
                assert pname in impl_sig.parameters or has_var_kw, (
                    f"{cls.__name__}.{member} missing parameter {pname!r} from Broker protocol"
                )

    from stock_agent.config import Config

    marker = write_gateway_marker(tmp_path / "ibkr-health")
    monkeypatch.setenv("IBKR_GATEWAY_MODE_FILE", marker)
    monkeypatch.setenv("IBKR_ACCOUNT", SYNTHETIC_LIVE_ACCOUNT)
    monkeypatch.setenv("IBKR_ALLOW_LIVE", "false")
    monkeypatch.setattr(Config, "BROKER", "ibkr", raising=False)
    sync_ibkr_config(monkeypatch, Config)
    gw = FakeGateway(world.clock, account=SYNTHETIC_LIVE_ACCOUNT, cash=10_000.0)
    ibkr_client = make_broker(
        config=Config,
        ib=FakeIbkr(gw),
        **client_kwargs(gw, Config),
    )
    monkeypatch.setattr(Config, "BROKER", "alpaca", raising=False)
    alpaca_client = make_broker(config=Config)
    try:
        assert isinstance(alpaca_client, Broker)
        assert isinstance(ibkr_client, Broker)
        assert hasattr(ibkr_client, "options") and ibkr_client.options is not None
    finally:
        _run(alpaca_client.close())
        _run(ibkr_client.close())


def test_ibkr_capabilities_enforce_live_money_rules() -> None:
    """I5 / I10 / I13 / I15 / I23: Capability flags distinguish IBKR live execution from Alpaca."""
    assert ALPACA_CAPABILITIES.name == "alpaca"
    assert ALPACA_CAPABILITIES.combo_limit_sign == "debit_positive"
    assert ALPACA_CAPABILITIES.fractional_shares is True
    assert ALPACA_CAPABILITIES.account_config_writable is True
    assert ALPACA_CAPABILITIES.market_orders_for_options is True

    assert IBKR_CAPABILITIES.name == "ibkr"
    assert IBKR_CAPABILITIES.combo_limit_sign == "debit_positive"  # seam stays debit_positive; combos.py negates on BAG
    assert IBKR_CAPABILITIES.native_combo_orders is True
    assert IBKR_CAPABILITIES.stock_option_combos is True
    assert IBKR_CAPABILITIES.what_if_margin is True
    assert IBKR_CAPABILITIES.per_execution_fills is True
    assert IBKR_CAPABILITIES.real_commissions is True
    assert IBKR_CAPABILITIES.fractional_shares is False
    assert IBKR_CAPABILITIES.native_vol_history is True
    assert IBKR_CAPABILITIES.account_config_writable is False
    assert IBKR_CAPABILITIES.activities_history_days == 0  # TWS session execution history resets at midnight
    assert IBKR_CAPABILITIES.market_orders_for_options is False
    assert IBKR_CAPABILITIES.min_commission_per_option_leg == Decimal("1.00")
    assert IBKR_CAPABILITIES.session_recovery is True


# ---------------------------------------------------------------------------
# 3. I9 & I19: Live gate & read-only first-contact handshake
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("previews_reenabled")   # previews are off in this release; mechanics only
@pytest.mark.parametrize(
    ("allow_live", "pinned_account"),
    [
        ("false", SYNTHETIC_LIVE_ACCOUNT),
        ("true", ""),
        ("true", SYNTHETIC_MISMATCH_ACCOUNT),
    ],
)
def test_i9_i19_read_only_handshake_allows_reads_and_what_if_but_blocks_every_write(
    world, tmp_path, monkeypatch, allow_live: str, pinned_account: str
) -> None:
    """I9 + I19: Without IBKR_ALLOW_LIVE=true AND matching IBKR_ACCOUNT, reads + what_if work and all writes fail."""
    world.clock.set_et(2026, 11, 24, 10, 15)
    marker = write_gateway_marker(tmp_path / "ibkr-health")
    monkeypatch.setenv("IBKR_GATEWAY_MODE_FILE", marker)

    gw = FakeGateway(world.clock, account=SYNTHETIC_LIVE_ACCOUNT, cash=10_000.0)
    gw.add_stock("AAA")
    gw.price(gw.stock("AAA"), 99.98, 100.02)
    exp = date(2026, 12, 18)
    c_put_short = gw.add_option("AAA", exp, 95.0, "P")
    c_put_long = gw.add_option("AAA", exp, 90.0, "P")
    gw.price(c_put_short, 1.45, 1.55)
    gw.price(c_put_long, 0.45, 0.55)
    occ_short = occ_symbol("AAA", exp, "put", 95.0)
    occ_long = occ_symbol("AAA", exp, "put", 90.0)

    env = {
        "BROKER": "ibkr",
        "IBKR_ACCOUNT": pinned_account,
        "IBKR_ALLOW_LIVE": allow_live,
        "IBKR_CLIENT_ID": "17",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    from stock_agent.config import Config

    monkeypatch.setattr(Config, "BROKER", "ibkr", raising=False)
    sync_ibkr_config(monkeypatch, Config)
    client = make_broker(config=Config, environ=env, ib=FakeIbkr(gw), **client_kwargs(gw, Config))

    async def check() -> None:
        try:
            acct = await client.get_account()
            assert acct.equity == Decimal("10000")
            cfg = await client.get_account_config()
            assert cfg.suspend_trade is True and cfg.no_shorting is True and cfg.fractional_trading is False
            assert await client.get_positions() == []
            assert await client.list_orders("open") == []
            assert await client.get_activities(("FILL",)) == []
            assert (await client.get_clock()).is_open is True
            assert len(await client.get_calendar(date(2026, 11, 23), date(2026, 11, 27))) >= 4

            # I19: non-transmitting what_if preview works during Phase B Step 1 read-only handshake
            preview = await client.options.what_if(
                {
                    "client_order_id": "sa-opt-whatif-1",
                    "order_class": "mleg",
                    "type": "limit",
                    "time_in_force": "day",
                    "qty": 1,
                    "limit_price": -0.95,
                    "legs": [
                        {"symbol": occ_short, "side": "sell", "position_intent": "sell_to_open", "ratio_qty": 1},
                        {"symbol": occ_long, "side": "buy", "position_intent": "buy_to_open", "ratio_qty": 1},
                    ],
                }
            )
            assert preview.currency == "USD"
            assert gw.orders == {}

            # Every mutating method must fail closed before reaching the gateway
            stock_req = OrderRequest(
                symbol="AAA",
                side="buy",
                qty=1,
                type="limit",
                time_in_force="day",
                client_order_id="sa-ro-stock-1",
                position_intent="buy_to_open",
                limit_price=100.05,
            )
            write_calls = [
                ("submit_order", lambda: client.submit_order(stock_req), ("guard", "rejected")),
                (
                    "submit_raw_order",
                    lambda: client.submit_raw_order(
                        {
                            "client_order_id": "sa-ro-opt-1",
                            "symbol": occ_long,
                            "side": "buy",
                            "position_intent": "buy_to_open",
                            "type": "limit",
                            "time_in_force": "day",
                            "qty": 1,
                            "limit_price": 0.55,
                        }
                    ),
                    ("guard", "rejected"),
                ),
                ("cancel_order", lambda: client.cancel_order("999"), ("guard", "rejected", "not_found")),
                (
                    "replace_order",
                    lambda: client.replace_order("999", qty=1, limit_price=100.00),
                    ("guard", "rejected", "not_found"),
                ),
                ("exercise", lambda: client.exercise(occ_long), ("guard", "rejected")),
                ("do_not_exercise", lambda: client.do_not_exercise(occ_long), ("guard", "rejected")),
                ("set_account_config", lambda: client.set_account_config(no_shorting=True), ("guard", "rejected")),
            ]
            for label, fn, allowed_kinds in write_calls:
                with pytest.raises(BrokerError) as exc_info:
                    await fn()
                assert exc_info.value.kind in allowed_kinds, f"{label} raised {exc_info.value.kind!r}"
            assert gw.orders == {}
            assert gw.exercise_requests == []
        finally:
            await client.close()

    _run(check())


# ---------------------------------------------------------------------------
# 4. I17, I18, I21: IBKR Singapore account tags, day-trade brake, USD cash guard
# ---------------------------------------------------------------------------


def test_i17_i21_ibkr_singapore_missing_settled_cash_unlimited_day_trades_and_foreign_cash_guard() -> None:
    """I17 + I21: Missing SettledCash falls back to USD ledger cash; DayTradesRemaining=-1; foreign cash never funds USD."""
    sg_rows = [
        AccountValue(SYNTHETIC_LIVE_ACCOUNT, "NetLiquidation", "10000.00", "USD", ""),
        AccountValue(SYNTHETIC_LIVE_ACCOUNT, "TotalCashValue", "10000.00", "USD", ""),
        AccountValue(SYNTHETIC_LIVE_ACCOUNT, "BuyingPower", "20000.00", "USD", ""),
        AccountValue(SYNTHETIC_LIVE_ACCOUNT, "EquityWithLoanValue", "10000.00", "USD", ""),
        AccountValue(SYNTHETIC_LIVE_ACCOUNT, "InitMarginReq", "0.00", "USD", ""),
        AccountValue(SYNTHETIC_LIVE_ACCOUNT, "MaintMarginReq", "0.00", "USD", ""),
        AccountValue(SYNTHETIC_LIVE_ACCOUNT, "AvailableFunds", "10000.00", "USD", ""),
        AccountValue(SYNTHETIC_LIVE_ACCOUNT, "ExcessLiquidity", "10000.00", "USD", ""),
        AccountValue(SYNTHETIC_LIVE_ACCOUNT, "DayTradesRemaining", "-1", "", ""),
        AccountValue(SYNTHETIC_LIVE_ACCOUNT, "TradingType-S", "RegTMargin", "", ""),
        AccountValue(SYNTHETIC_LIVE_ACCOUNT, "AccountReady", "true", "", ""),
        AccountValue(SYNTHETIC_LIVE_ACCOUNT, "BaseCurrency", "USD", "", ""),
    ]
    acct_sg = map_account(
        sg_rows,
        at=NOW_UTC,
        usd_ledger_cash=Decimal("10000.00"),
        unsettled_usd_debits=Decimal("250.00"),
    )
    cap_sg = acct_sg.margin_capacity
    assert cap_sg is not None and cap_sg.ready is True
    assert cap_sg.day_trades_remaining == -1  # I17: -1 = unlimited on IBKR SG / non-PDT accounts
    assert cap_sg.settled_cash == Decimal("9750.00")  # I17: derived cleanly without US/CA SettledCash tag
    assert cap_sg.foreign_cash_present is False

    # I21: Foreign cash (SGD 13,500) with only USD 100 actual CashBalance must cap settled USD cash at 100
    mixed_rows = [
        *sg_rows,
        AccountValue(SYNTHETIC_LIVE_ACCOUNT, "CashBalance", "100.00", "USD", ""),
        AccountValue(SYNTHETIC_LIVE_ACCOUNT, "CashBalance", "13500.00", "SGD", ""),
    ]
    acct_mixed = map_account(
        mixed_rows,
        at=NOW_UTC,
        usd_ledger_cash=Decimal("100.00"),
        unsettled_usd_debits=Decimal("0.00"),
    )
    cap_mixed = acct_mixed.margin_capacity
    assert cap_mixed is not None
    assert cap_mixed.foreign_cash_present is True
    assert cap_mixed.settled_cash == Decimal("100.00")


def test_i18_day_trade_reserve_holds_same_day_profit_target_but_never_blocks_risk_exits(tmp_path) -> None:
    """I18: When DayTradesRemaining <= 1 on a same-day open, profit-target holds while stop/risk exits still execute."""
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from stock_agent.margin_capacity import MarginCapacity, MarginRegime
    from stock_agent.options_book import KvOptionsStore
    from stock_agent.state_store import StateStore

    store = StateStore(tmp_path / "i18_day_trade.db", clock=lambda: NOW_UTC)
    store.open()
    try:
        base_cap = MarginCapacity(
            at=NOW_UTC,
            currency="USD",
            regime=MarginRegime.REG_T,
            equity=Decimal("10000"),
            buying_power=Decimal("20000"),
            settled_cash=Decimal("10000"),
            equity_with_loan=Decimal("10000"),
            initial_margin=Decimal("0"),
            maintenance_margin=Decimal("0"),
            available=Decimal("10000"),
            excess=Decimal("10000"),
            day_trades_remaining=1,
            ready=True,
        )
        current_cap = {"cap": base_cap}
        broker = AsyncMock()
        broker.capabilities = IBKR_CAPABILITIES

        mgr = OptionsManager(
            broker=broker,
            store=KvOptionsStore(store),
            risk=AsyncMock(),
            snapshot=lambda: SimpleNamespace(margin_capacity=current_cap["cap"]),
            gate=AsyncMock(return_value=(True, "ok")),
            calendar=AsyncMock(),
            market_gate=AsyncMock(),
            spot=AsyncMock(return_value=100.0),
            settings=OptionsSettings(mode=OptionsMode.DEFINED_RISK, engine_v2=True, desk_enabled=True),
            now=lambda: NOW_UTC,
        )
        same_day_struct = Structure(
            id="st-same-day",
            underlying="AAA",
            strategy="call_debit_spread",
            family="call_debit_spread",
            direction="bullish",
            qty=1,
            expiry="2026-12-18",
            legs=[Leg(occ_symbol("AAA", date(2026, 12, 18), "call", 100.0), "buy", "call", 100.0, "2026-12-18", 1)],
            state=StructState.OPEN.value,
            opened_at=NOW_UTC.isoformat(),
        )
        # Same-day reserve triggers when DayTradesRemaining == 1 or 0 ...
        assert _run(mgr._reserve_day_trade(same_day_struct, NOW_UTC)) is True
        current_cap["cap"] = replace(base_cap, day_trades_remaining=0)
        assert _run(mgr._reserve_day_trade(same_day_struct, NOW_UTC)) is True
        # ... and never triggers when IBKR SG reports DayTradesRemaining == -1 (unlimited, I17).
        current_cap["cap"] = replace(base_cap, day_trades_remaining=-1)
        assert _run(mgr._reserve_day_trade(same_day_struct, NOW_UTC)) is False
        # Verify OptionsManager only gates PROFIT_TARGET on _reserve_day_trade, never STOP_LOSS / TIME_EXIT / R10.
        src = inspect.getsource(OptionsManager)
        assert "reason is ExitReason.PROFIT_TARGET and await self._reserve_day_trade" in src
        assert "ExitReason.STOP_LOSS" not in src.split("_reserve_day_trade")[0].splitlines()[-1]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 5. I12 & I20: XSP European cash-settled PM-settled index proof
# ---------------------------------------------------------------------------


def test_i12_i20_xsp_index_settlement_proof_accepts_pm_cash_index_and_rejects_am_or_etf() -> None:
    """I12 + I20: Only verified PM-settled, European, cash-settled XSP IND@CBOE passes index_settlement_proof."""
    exp = date(2026, 12, 18)
    xsp_occ = occ_symbol("XSP", exp, "put", 580.0)
    valid_details = ContractDetails(
        contract=Contract(
            secType="OPT",
            symbol="XSP",
            localSymbol=xsp_occ,
            tradingClass="XSP",
            multiplier="100",
            exchange="SMART",
            currency="USD",
        ),
        underSecType="IND",
        realExpirationDate="20261218",
        lastTradeTime="16:00:00",
    )
    valid_details.settlementMethod = "Cash"
    ok, reason = index_settlement_proof(xsp_occ, valid_details)
    assert ok is True and "pm/european/cash" in reason

    # AM-settled series (morning lastTradeTime) must fail closed
    am_details = ContractDetails(
        contract=valid_details.contract,
        underSecType="IND",
        realExpirationDate="20261218",
        lastTradeTime="09:30:00",
    )
    am_details.settlementMethod = "Cash"
    ok_am, reason_am = index_settlement_proof(xsp_occ, am_details)
    assert ok_am is False and "AM-settled" in reason_am

    # Physical delivery or non-index ETF (SPY) must fail closed
    spy_occ = occ_symbol("SPY", exp, "put", 580.0)
    spy_details = ContractDetails(
        contract=Contract(
            secType="OPT",
            symbol="SPY",
            localSymbol=spy_occ,
            tradingClass="SPY",
            multiplier="100",
            exchange="SMART",
            currency="USD",
        ),
        underSecType="STK",
        realExpirationDate="20261218",
        lastTradeTime="16:00:00",
    )
    spy_details.settlementMethod = "Physical"
    ok_spy, _ = index_settlement_proof(spy_occ, spy_details)
    assert ok_spy is False


# ---------------------------------------------------------------------------
# 6. I23 & I25: Combo credit sign, no market option opens, liquidation flag
# ---------------------------------------------------------------------------


def test_i23_i25_combo_credit_negative_no_market_options_and_ibkr_liquidation_source(world) -> None:
    """I23 + I25: Market option orders refused; combo credit uses negative lmtPrice without NonGuaranteed; liquidation maps."""
    world.clock.set_et(2026, 11, 24, 10, 15)
    gw = FakeGateway(world.clock, account=SYNTHETIC_LIVE_ACCOUNT, cash=10_000.0)
    gw.add_stock("AAA")
    exp = date(2026, 12, 18)
    gw.add_option("AAA", exp, 95.0, "P")
    gw.add_option("AAA", exp, 90.0, "P")
    occ_short = occ_symbol("AAA", exp, "put", 95.0)
    occ_long = occ_symbol("AAA", exp, "put", 90.0)
    ib = FakeIbkr(gw)
    _run(ib.connectAsync("127.0.0.1", 4001, clientId=17))
    try:
        cache = ConIdCache()
        quotes: dict[str, Quote] = {
            occ_short: (1.45, 1.55),
            occ_long: (0.45, 0.55),
        }

        # Market option order must be rejected before submission (I23)
        with pytest.raises((ExecSpecError, BrokerError, ValueError)):
            _run(
                build_option_order(
                    ib,
                    cache,
                    {
                        "client_order_id": "sa-opt-mkt-refuse",
                        "symbol": occ_long,
                        "side": "buy",
                        "position_intent": "buy_to_open",
                        "type": "market",
                        "time_in_force": "day",
                        "qty": 1,
                    },
                    account=SYNTHETIC_LIVE_ACCOUNT,
                    quotes=quotes,
                )
            )

        # 2-leg credit spread builds a guaranteed BAG combo with negative lmtPrice (credit received)
        bag_contract, bag_order = _run(
            build_option_order(
                ib,
                cache,
                {
                    "client_order_id": "sa-opt-pcs-open-1",
                    "order_class": "mleg",
                    "type": "limit",
                    "time_in_force": "day",
                    "qty": 1,
                    "limit_price": -0.95,
                    "legs": [
                        {"symbol": occ_short, "side": "sell", "position_intent": "sell_to_open", "ratio_qty": 1},
                        {"symbol": occ_long, "side": "buy", "position_intent": "buy_to_open", "ratio_qty": 1},
                    ],
                },
                account=SYNTHETIC_LIVE_ACCOUNT,
                quotes=quotes,
            )
        )
        assert bag_contract.secType == "BAG"
        assert bag_order.orderType == "LMT"
        assert bag_order.lmtPrice == pytest.approx(-0.95)
        routing = dict(getattr(bag_order, "smartComboRoutingParams", None) or [])
        assert routing.get("NonGuaranteed") != "1"
    finally:
        ib.disconnect()

    # I25: Broker liquidation classifier accepts IBKR Execution.liquidation != 0 source
    assert LIQUIDATION_SOURCE == "ibkr::auto_liquidate"
    ibkr_liq_order = BrokerOrder(id="liq-1", client_order_id="", status="filled", source=LIQUIDATION_SOURCE)
    bot_order = BrokerOrder(id="bot-1", client_order_id="sa-opt-close-1", status="filled", source="ibkr::sa")
    assert is_broker_liquidation(ibkr_liq_order) is True
    assert is_broker_liquidation(bot_order) is False


# ---------------------------------------------------------------------------
# 7. I30: Equity-tiered exposure profile (< $25k SMALL tier)
# ---------------------------------------------------------------------------


def test_i30_small_tier_exposure_profile_and_ceiling_validation() -> None:
    """I30: $10k account anchors in SMALL tier with 5% XSP, 3% other, 40% total, 12 slots, 4 opens, 4/8/12% brakes."""
    anchor = advance_tier(
        None,
        session=date(2026, 11, 24),
        previous=None,
        source_at=NOW_UTC,
        equity=Decimal("10000"),
    )
    assert anchor.tier is IbkrTier.SMALL

    pol = tier_policy(SimpleNamespace(), IbkrTier.SMALL)
    assert pol.xsp_trade == Decimal("0.05")
    assert pol.other_trade == Decimal("0.03")
    assert pol.total == Decimal("0.40")
    assert pol.new_risk == Decimal("0.10")
    assert pol.slots == 12
    assert pol.opens == 4
    assert pol.daily_latch == Decimal("0.04")
    assert pol.rolling_probation == Decimal("0.08")
    assert pol.rolling_pause == Decimal("0.12")
    assert pol.directional_cluster == Decimal("0.12")

    # Config override above ceiling must fail closed
    with pytest.raises(ValueError, match="invalid I30 limit"):
        tier_policy(SimpleNamespace(IBKR_OPTIONS_SMALL_MAX_XSP_LOSS_PCT="0.06"), IbkrTier.SMALL)


# ---------------------------------------------------------------------------
# 8. Amended I26: Zero-Alpaca-key boot under BROKER=ibkr
# ---------------------------------------------------------------------------


def test_i26_zero_alpaca_keys_boot_keeps_protection_and_options_gate_while_blocking_stock_entries(
    world, monkeypatch
) -> None:
    """Amended I26: BROKER=ibkr boots with ALPACA_API_KEY='', FINNHUB_API_KEY='', FMP_API_KEY=''."""
    monkeypatch.setenv("STOCK_DATA_DIR", str(world.data_dir))
    world.clock.set_et(2026, 11, 24, 10, 15)

    class _NativeBroker(AlpacaClient):
        capabilities = IBKR_CAPABILITIES
        ready = True
        writable = True
        connection_generation = 1
        account_fingerprint = "abcdef012345"

        async def connect(self) -> bool:
            return True

        @property
        def is_paper(self) -> bool:
            return False

        def set_write_admission(self, callback) -> None:
            self._write_admission = callback

    # Construct transport before clearing Alpaca credentials from runtime config
    native_broker = _NativeBroker()
    conf = main_config(
        OPTIONS_DESK_ENABLED=True,
        OPTIONS_ENGINE_V2=True,
        OPTIONS_DESK_LEDGER=True,
        OPTIONS_MODE="defined_risk",
        ALPACA_API_KEY="",
        ALPACA_SECRET_KEY="",
        FINNHUB_API_KEY="",
        FMP_API_KEY="",
    )
    conf.BROKER = "ibkr"
    conf.ALPACA_BASE_URL = ""

    async def check() -> None:
        sched = StockAgentScheduler(conf, services=SimpleNamespace(broker=native_broker))
        try:
            await sched.startup()
            await sched._sync_session_broker("initial handshake")
            assert sched._state_ready and sched._reconciled
            assert sched.health.status("ibkr", "broker").state is HealthState.HEALTHY
            assert sched.health.status("alpaca", "broker") is None

            # Protective exits and options entry gate stay operational; unbacked stock entry fails closed
            sched._normalised = True
            await sched.calendar.refresh()
            assert (await sched.market_gate("protection")).allowed is True
            assert (await sched._option_order_gate("exit")).allowed is True
            assert (await sched._option_order_gate("entry")).allowed is True
            stock_entry = await sched.market_gate("entry")
            assert stock_entry.allowed is False
            assert "stock research data unavailable" in stock_entry.reason
        finally:
            await sched._cleanup()

    _run(check())


# ---------------------------------------------------------------------------
# 9. I2 / R7: Public-repo privacy scan across stock_agent/ and tests/
# ---------------------------------------------------------------------------

_ALLOWED_SYNTHETIC_IBKR_IDS = frozenset(
    {
        "U0000000",
        "U0000001",
        "U0000002",
        "U0000003",
        "U0000009",
        "U1111111",
        "U1234567",
        "U2222222",
        "U7654321",
        "U9999999",
        "DU000000",
        "DU0000000",
        "DU0000001",
        "DU0000002",
        "DU0000009",
        "DU000001",
        "DU1111111",
        "DU1234567",
        "DU7654321",
        "DU9999999",
    }
)
_IBKR_ACCOUNT_RE = re.compile(r"\b(?:DU|U)\d{6,9}\b")


def test_i2_public_repo_contains_only_synthetic_ibkr_account_ids() -> None:
    """I2 / R7: No non-synthetic IBKR Uxxxxxxx or DUxxxxxxx account numbers appear in code or IBKR tests."""
    repo_root = Path(__file__).resolve().parents[1]
    targets = [
        *sorted((repo_root / "stock_agent").rglob("*.py")),
        *sorted((repo_root / "tests").glob("test_ibkr*.py")),
        repo_root / "tests" / "ibkr_mini_fake.py",
        repo_root / "tests" / "fakes" / "ibkr.py",
    ]
    unexpected: list[str] = []
    for path in targets:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        for match in _IBKR_ACCOUNT_RE.findall(text):
            if match not in _ALLOWED_SYNTHETIC_IBKR_IDS:
                rel = path.relative_to(repo_root)
                unexpected.append(f"{rel}: {match}")
    assert not unexpected, f"Non-synthetic IBKR account IDs detected in public repo: {unexpected}"


# ---------------------------------------------------------------------------
# 10. End-to-end ExecutionEngine + real IbkrClient live-safety verification
# ---------------------------------------------------------------------------


def test_execution_engine_with_real_ibkr_client_end_to_end(world, tmp_path, monkeypatch) -> None:
    """I19 / I22 / I23 / I25: ExecutionEngine wired to real IbkrClient works in read-only handshake and live mode."""
    from datetime import timedelta

    from stock_agent.config import Config
    from stock_agent.execution import ExecSettings, ExecutionEngine
    from stock_agent.journal import Journal
    from stock_agent.ledger import IntentStatus, Ledger
    from stock_agent.market_calendar import MarketCalendar
    from stock_agent.risk_manager import RiskManager
    from stock_agent.state_store import StateStore
    from tests.exec_helpers import FakePrices, enqueue

    world.clock.set_et(2026, 11, 24, 10, 15)
    world.price("AAA", 50.0, spread=0.02)
    marker = write_gateway_marker(tmp_path / "ibkr-health")
    monkeypatch.setenv("IBKR_GATEWAY_MODE_FILE", marker)

    gw = FakeGateway(world.clock, account=SYNTHETIC_LIVE_ACCOUNT, cash=10_000.0)
    gw.add_stock("AAA")
    gw.price(gw.stock("AAA"), 49.99, 50.01)

    def _complete_sg_mapper(rows, *, at, usd_ledger_cash=None, unsettled_usd_debits=None):
        """Bridge FakeGateway rows until FakeGateway + IbkrClient wire TradingType-S/LookAheadNextChange/debits."""
        tags = {r.tag for r in rows}
        extra = list(rows)
        if "TradingType-S" not in tags:
            extra.append(AccountValue(SYNTHETIC_LIVE_ACCOUNT, "TradingType-S", "RegTMargin", "", ""))
        if "AccountReady" not in tags:
            extra.append(AccountValue(SYNTHETIC_LIVE_ACCOUNT, "AccountReady", "true", "", ""))
        if "LookAheadNextChange" not in tags:
            extra.append(
                AccountValue(
                    SYNTHETIC_LIVE_ACCOUNT,
                    "LookAheadNextChange",
                    (at + timedelta(hours=4)).isoformat(),
                    "",
                    "",
                )
            )
        debits = Decimal("0.00") if unsettled_usd_debits is None else unsettled_usd_debits
        return map_account(extra, at=at, usd_ledger_cash=usd_ledger_cash, unsettled_usd_debits=debits)

    journal = Journal(tmp_path / "journal")
    store = StateStore(tmp_path / "state.db", journal, clock=world.clock.now)
    store.open()

    # Step 1: Read-only handshake (IBKR_ALLOW_LIVE=false) -> monitor_tick / normalise_step / ensure_protection send 0 orders
    ro_env = {
        "BROKER": "ibkr",
        "IBKR_ACCOUNT": SYNTHETIC_LIVE_ACCOUNT,
        "IBKR_ALLOW_LIVE": "false",
        "IBKR_GATEWAY_MODE_FILE": marker,
    }
    for k, v in ro_env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(Config, "BROKER", "ibkr", raising=False)
    sync_ibkr_config(monkeypatch, Config)
    ro_client = make_broker(
        config=Config,
        environ=ro_env,
        ib=FakeIbkr(gw),
        account_mapper=_complete_sg_mapper,
        **client_kwargs(gw, Config),
    )
    try:
        ledger = Ledger(store, journal, broker=ro_client, clock=world.clock.now)
        cal = MarketCalendar(ro_client, tmp_path / "cal.json", now=world.clock.now)
        alerts: list[tuple[str, str, str]] = []
        eng_ro = ExecutionEngine(
            ro_client,
            ledger,
            RiskManager(Config),
            cal,
            FakePrices(world),
            alert=lambda sev, title, body, key=None: alerts.append((sev, title, body)),
            now=world.clock.now,
            settings=ExecSettings(),
        )
        assert eng_ro._gtc_life_days() == 80
        _run(ledger.refresh("ro-boot"))
        st = _run(eng_ro.normalise_step())
        assert st.state == "waiting" and "read-only" in st.detail
        _run(eng_ro.monitor_tick())
        assert gw.orders == {}
        assert not [a for a in alerts if a[0] == "critical"]
    finally:
        _run(ro_client.close())

    # Step 2: Live mode (IBKR_ALLOW_LIVE=true + pinned IBKR_ACCOUNT) -> whole-share buy + GTC stop + verify_protection
    live_env = {
        "BROKER": "ibkr",
        "IBKR_ACCOUNT": SYNTHETIC_LIVE_ACCOUNT,
        "IBKR_ALLOW_LIVE": "true",
        "IBKR_GATEWAY_MODE_FILE": marker,
    }
    for k, v in live_env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(Config, "BROKER", "ibkr", raising=False)
    sync_ibkr_config(monkeypatch, Config)
    live_client = make_broker(
        config=Config,
        environ=live_env,
        ib=FakeIbkr(gw),
        account_mapper=_complete_sg_mapper,
        **client_kwargs(gw, Config),
    )
    try:
        store.kv_set(ExecutionEngine.NORMALISE_KEY, {"state": "done"})
        ledger_live = Ledger(store, journal, broker=live_client, clock=world.clock.now)
        cal_live = MarketCalendar(live_client, tmp_path / "cal-live.json", now=world.clock.now)
        eng_live = ExecutionEngine(
            live_client,
            ledger_live,
            RiskManager(Config),
            cal_live,
            FakePrices(world),
            now=world.clock.now,
            settings=ExecSettings(),
        )
        _run(ledger_live.refresh("live-boot"))
        intent = enqueue(eng_live, "AAA", "buy", ref=50.0)
        res = _run(eng_live.execute_intent(intent))
        assert res.status == IntentStatus.FILLED, res
        assert float(res.filled_qty).is_integer() and res.filled_qty >= 1
        open_orders = _run(live_client.list_orders("open"))
        stops = [o for o in open_orders if o.symbol == "AAA" and o.type == "stop" and o.side == "sell"]
        assert len(stops) == 1 and stops[0].time_in_force == "gtc" and stops[0].qty == res.filled_qty
        rep = _run(eng_live.verify_protection())
        assert rep.kept == ["AAA"] and not rep.placed
    finally:
        _run(live_client.close())
        store.close()