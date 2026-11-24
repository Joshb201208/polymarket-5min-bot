from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

from stock_agent.alerts import (
    AlertService,
    format_cash_jump_alert,
    format_manual_option_close_alert,
    format_manual_stock_close_alert,
    format_unknown_fee_currency_alert,
    redact_secrets_in_text,
)
from stock_agent.config import Config
from stock_agent.discord_alerts import DiscordReporter, _scrub_discord_error
from stock_agent.ledger import BookSnapshot, EquityMark, Holding, OptionLeg
from stock_agent.models import Trade
from stock_agent.options_reporting import (
    build_option_assignment_embed,
    build_option_close_embed,
    build_option_open_embed,
    build_option_roll_embed,
    format_broker_epoch_line,
    humanize_option_block_reason,
    render_daily_options_brief,
    render_options_live_risk_panel,
    render_weekly_options_scorecard,
    resolve_broker_and_mode,
    resolve_options_risk_display_caps,
)
from stock_agent.reporting import ReportBuilder

NOW_UTC = datetime(2026, 11, 24, 21, 30, tzinfo=timezone.utc)
SESSION_DATE = date(2026, 11, 24)


def _ibkr_config(**overrides):
    base_cfg = Config()
    defaults = {
        k: getattr(base_cfg, k)
        for k in dir(base_cfg)
        if not k.startswith("_") and not callable(getattr(base_cfg, k))
    }
    defaults.update(
        {
            "ALPACA_API_KEY": "",
            "ALPACA_SECRET_KEY": "",
            "BROKER": "ibkr",
            "MODE": "LIVE",
            "IBKR_TRADING_MODE": "live",
            "IBKR_ALLOW_LIVE": True,
            "IBKR_ACCOUNT_ID": "U0000001",
            "STARTING_CAPITAL": 10000.0,
            "MAX_POSITION_PCT": 0.15,
            "MAX_SECTOR_PCT": 0.40,
            "MAX_GROSS_EXPOSURE_PCT": 1.0,
            "effective_max_gross_exposure_pct": 1.0,
            "MIN_CONVICTION": 7,
            "OPTIONS_ENABLED": True,
            "OPTIONS_ENGINE_V2": True,
            "OPTIONS_DESK_ENABLED": True,
            "DISCORD_BOT_TOKEN": "",
            "DISCORD_OWNER_USER_ID": "100200300",
            "DISCORD_CHANNELS": {
                "trades": "ch-trades",
                "risk": "ch-risk",
                "health": "ch-health",
                "daily": "ch-daily",
                "morning": "ch-morning",
                "announcements": "ch-ann",
                "options_desk": "ch-opt",
            },
            "DISCORD_CH_TRADES": "ch-trades",
            "DISCORD_CH_RISK": "ch-risk",
            "DISCORD_CH_HEALTH": "ch-health",
            "DISCORD_CH_DAILY": "ch-daily",
            "DISCORD_CH_MORNING": "ch-morning",
            "DISCORD_CH_ANNOUNCEMENTS": "ch-ann",
            "DISCORD_CH_OPTIONS_DESK": "ch-opt",
            "TELEGRAM_BOT_TOKEN": "",
            "TELEGRAM_CHAT_ID": "",
        }
    )
    defaults.update(overrides)
    return NS(**defaults)


class _FakeIbkrBroker:
    def __init__(self, *, is_paper: bool = False, writable: bool = True, write_reason: str | None = None):
        self.capabilities = NS(name="ibkr")
        self.is_paper = is_paper
        self.writable = writable
        self.exits_writable = writable
        self.write_reason = write_reason


class _FakeStore:
    def __init__(self, kv: dict | None = None):
        self._kv = dict(kv or {})

    def get_meta(self, key: str):
        val = self._kv.get(key)
        if val is None:
            return None
        return val if isinstance(val, str) else json.dumps(val)

    def kv_get(self, key: str, default=None):
        return self._kv.get(key, default)

    def query(self, _sql: str, _params=()):
        return []


class _FakeLedger:
    def __init__(self, snap: BookSnapshot, marks: list[EquityMark], *, kv: dict | None = None):
        self._snap = snap
        self._marks = marks
        self.store = _FakeStore(kv)
        self.journal = NS(read=lambda **_kw: [])

    def last_snapshot(self):
        return self._snap

    def latest_snapshot(self):
        return self._snap

    def equity_marks(self, *_args, **_kw):
        return list(self._marks)

    def cash_flows(self, *_args, **_kw):
        return []

    def list_intents(self, **_kw):
        return []

    def trading_block(self):
        return None


def _make_snapshot(*, with_holding: bool = True) -> BookSnapshot:
    holdings = (
        (
            Holding(
                symbol="AAA",
                qty=Decimal("10"),
                qty_available=Decimal("10"),
                avg_cost=Decimal("100.00"),
                price=Decimal("105.00"),
                price_ok=True,
                market_value=Decimal("1050.00"),
                lastday_price=Decimal("103.00"),
            ),
        )
        if with_holding
        else ()
    )
    legs = (
        (
            OptionLeg(
                occ_symbol="XSP261218P00580000",
                underlying="XSP",
                right="put",
                strike=Decimal("580.00"),
                expiry=date(2026, 12, 18),
                qty=Decimal("-1"),
                multiplier=100,
                avg_cost=Decimal("1.50"),
                price=Decimal("1.10"),
                price_ok=True,
                market_value=Decimal("-110.00"),
            ),
        )
        if with_holding
        else ()
    )
    return BookSnapshot(
        as_of=NOW_UTC,
        run_id="run_ibkr_1",
        equity=Decimal("10300.00"),
        cash=Decimal("9360.00"),
        long_mv=Decimal("1050.00") if with_holding else Decimal("0.00"),
        short_mv=Decimal("0.00"),
        options_mv=Decimal("-110.00") if with_holding else Decimal("0.00"),
        last_equity=Decimal("10220.00"),
        buying_power=Decimal("9360.00"),
        holdings=holdings,
        legs=legs,
        open_orders=(),
        diffs=(),
        quality="live",
        account_flags={},
    )


def _embed_blob(embeds: list[dict] | dict) -> str:
    items = [embeds] if isinstance(embeds, dict) else list(embeds)
    parts: list[str] = []
    for e in items:
        parts.append(str(e.get("title") or ""))
        parts.append(str(e.get("description") or ""))
        if isinstance(e.get("footer"), dict):
            parts.append(str(e["footer"].get("text") or ""))
        for f in e.get("fields") or []:
            parts.append(f"{f.get('name')}: {f.get('value')}")
    return "\n".join(parts)


def test_ibkr_funnel_and_option_refusal_codes_render_plain_english():
    stock_codes = (
        "broker_read_only",
        "intent_expired:broker_read_only",
        "broker_session",
        "gateway_marker_stale",
        "gateway_marker_missing",
        "gateway_marker_invalid",
        "gateway_marker_stop",
        "gateway_marker_unverified",
        "capital_lock_busy",
        "research_inputs_pending",
        "top_up_already_today",
        "top_up_thesis_direction",
        "nothing_to_sell",
        "exit_cap",
        "convert_cash_to_usd",
        "risk_refused:convert_cash_to_usd",
        "broker_margin_evidence_unavailable",
        "margin_evidence_unavailable",
        "broker_margin_deficit",
        "day_trade_reserve",
        "watch_only_position",
        "ibkr_options_desk_only",
        "cash_floor",
        "unexpected_short",
    )
    for code in stock_codes:
        label = ReportBuilder._humanize_funnel_reason(code)
        assert label, code
        assert "_" not in label, f"raw snake_case leaked for {code}: {label}"
        if "read_only" in code:
            assert "read-only" in label.lower()

    # Legacy fallback classification when skip_code was omitted
    assert (
        ReportBuilder._classify_intent_skip_key(
            "",
            {},
            "broker is read-only: IBKR_ALLOW_LIVE is false",
            "skipped",
        )
        == "broker_read_only"
    )
    assert (
        ReportBuilder._classify_intent_skip_key(
            "",
            {},
            "IBKR read-only: gateway health ready file is stale (195s old)",
            "skipped",
        )
        == "gateway_marker_stale"
    )

    option_codes = (
        "broker_read_only",
        "broker is read-only: IBKR_ALLOW_LIVE is false",
        "gateway_marker_stale",
        "IBKR read-only: gateway health ready file is stale (195s old)",
        "IBKR read-only: gateway health mode is 'read_only' (operator stop)",
        "ibkr_short_premium_concentration",
        "ibkr_xsp_concentration",
        "ibkr_xsp_slots",
        "ibkr_underlying_slots",
        "ibkr_xsp_expiry_week",
        "ibkr_xsp_same_bias",
        "ibkr_xsp_delta",
        "ibkr_xsp_vol_shock",
        "ibkr_directional_cluster",
        "ibkr_session_tier_unproved",
        "desk_realtime_required",
        "ibkr_xsp_settlement_or_expiry_unproved",
        "ibkr_native_credit_proof_unavailable",
        "ibkr_physical_delivery_unproved",
        "ibkr_certified_book_unproved",
        "ibkr_planned_stop_loss",
        "ibkr_option_friction",
        "option_permission_waiting",
        "option_permission_pending",
        "waiting for IBKR permission check",
        "option_permission_denied",
        "IBKR option permission not available for this family",
        "fees_unavailable",
        "fee_unknown",
        "broker option fee bound unavailable or increased",
        "open rejected: no fee certification for XSP; open refused (the next scan re-certifies)",
        "open rejected: IBKR option fee schedule is not in force on this date",
        "route_dark",
        "route_CBOE",
        "route_SMART",
        "fee_overrun_latch",
        "open rejected: IBKR CBOE option route is dark after a fee overrun; open refused",
        "sell_ask_not_fresh",
        "open rejected: a sell leg has no current ask; open refused (the next scan re-certifies)",
        "open rejected: sell-leg proceeds exceed the fee reserve horizon; open refused (the next scan re-certifies)",
        "realtime option leg evidence expired",
        "broker_margin_evidence_unavailable",
        "realtime_quotes_required",
        "native_authority_required",
        "risk_tier_unavailable",
        "entry_friction",
    )
    for code in option_codes:
        label = humanize_option_block_reason(code)
        assert label and label != code, f"unmapped option block code: {code}"
        assert "_" not in label, f"raw snake_case leaked for {code}: {label}"
        # I30: must not hard-code small-account cap percentages in static block labels
        assert "1.5%" not in label and "20%" not in label

        via_funnel = ReportBuilder._humanize_funnel_reason(code.partition(":")[0])
        assert "_" not in via_funnel


def test_blocked_buy_alerts_cover_broker_read_only_and_ibkr_risk_codes(tmp_path):
    svc = AlertService(_ibkr_config(), outbox_path=tmp_path / "outbox.json", clock=lambda: NOW_UTC)

    cases = [
        ("AAA", "broker_read_only", "broker is read-only: IBKR_ALLOW_LIVE is false", (), "read-only mode"),
        ("BBB", "intent_expired", "earlier held: broker is read-only", ("broker_read_only",), "read-only mode"),
        ("CCC", "risk_refused", "risk refused", ("convert_cash_to_usd",), "settled USD cash"),
        ("DDD", "risk_refused", "risk refused", ("day_trade_reserve",), "day trades remain"),
        ("EEE", "risk_refused", "risk refused", ("broker_margin_deficit",), "safety floor"),
        ("FFF", "symbol_blocked", "position was not opened by the bot (watch-only)", (), "watch-only"),
        ("GGG", "broker_read_only", "IBKR read-only: gateway health ready file is stale (195s old)", (), "health marker is stale"),
        ("HHH", "risk_refused", "risk refused", ("broker_margin_evidence_unavailable",), "margin figures"),
    ]
    for sym, code, reason, risk_reasons, expected_phrase in cases:
        ok = svc.alert_blocked_buy(
            sym,
            code,
            reason,
            session_date=SESSION_DATE,
            risk_reasons=risk_reasons,
        )
        assert ok is True, f"expected blocked-buy alert for {code}"
        body = svc.outbox[-1].event.body
        assert expected_phrase in body
        assert "U0000001" not in body


def test_ibkr_reports_show_live_badge_epoch_line_read_only_banner_and_never_hardcode_alpaca():
    cfg = _ibkr_config()
    snap = _make_snapshot(with_holding=True)
    marks = [
        EquityMark(
            session_date=SESSION_DATE,
            quality="close",
            equity=Decimal("10300.00"),
            cash=Decimal("9360.00"),
            long_mv=Decimal("1050.00"),
            short_mv=Decimal("0.00"),
            options_mv=Decimal("-110.00"),
            taken_at=NOW_UTC,
        ),
    ]

    # 1. Clean IBKR account with NO prior Alpaca history -> "Alpaca" must never appear!
    clean_epoch_kv = {
        "broker_epoch": {
            "broker": "ibkr",
            "epoch_id": "ep-clean000001",
            "started_at": "2026-11-24T08:00:00+00:00",
            "account_kind": "live",
            "account_fp": "a1b2c3d4e5f6",
            "previous": None,
        }
    }
    clean_ledger = _FakeLedger(snap, marks, kv=clean_epoch_kv)
    assert format_broker_epoch_line(clean_ledger.store) is None
    ro_broker = _FakeIbkrBroker(is_paper=False, writable=False, write_reason="IBKR_ALLOW_LIVE is false")
    rb_clean = ReportBuilder(
        cfg,
        ledger=clean_ledger,
        broker=ro_broker,
        benchmark_tracker=None,
        clock=lambda: NOW_UTC,
    )

    mb_embeds = asyncio.run(rb_clean.build_morning_brief(as_of=NOW_UTC))
    mb_text = _embed_blob(mb_embeds)
    assert "Interactive Brokers" in mb_text
    assert "READ-ONLY" in mb_text
    assert "open positions are NOT being actively exited" in mb_text.lower() or "open positions" in mb_text.lower()
    assert "Alpaca" not in mb_text

    # 2. Cutover account WITH prior Alpaca paper epoch -> shows exact I8 epoch line!
    epoch_kv = {
        "broker_epoch": {
            "broker": "ibkr",
            "epoch_id": "ep-cutover0001",
            "account_kind": "live",
            "account_fp": "a1b2c3d4e5f6",
            "started_at": "2026-11-24T08:00:00+00:00",
            "previous": {"broker": "alpaca", "until": "2026-11-24T07:59:00+00:00"},
        }
    }
    epoch_line = format_broker_epoch_line(epoch_kv["broker_epoch"])
    assert "History before 2026-11-24 was on Alpaca paper" in (epoch_line or "")

    live_broker = _FakeIbkrBroker(is_paper=False, writable=True)
    epoch_ledger = _FakeLedger(snap, marks, kv=epoch_kv)
    rb_epoch = ReportBuilder(
        cfg,
        ledger=epoch_ledger,
        broker=live_broker,
        benchmark_tracker=None,
        clock=lambda: NOW_UTC,
    )

    close_rep = NS(
        session_date=SESSION_DATE,
        day_pnl=Decimal("80.00"),
        day_pnl_pct=Decimal("0.78"),
        fees=Decimal("2.60"),
        commissions_provisional=True,
        attribution_held={
            "since": "2026-11-24T15:00:00+00:00",
            "residual": "500.00",
            "threshold": "25.00",
            "reason": "unrecorded cash inflow",
        },
    )
    ds_embeds = asyncio.run(rb_epoch.build_daily_summary(as_of=NOW_UTC, close_report=close_rep))
    ds_text = _embed_blob(ds_embeds)
    assert "Interactive Brokers (IBKR) • LIVE" in ds_text
    assert "History before 2026-11-24 was on Alpaca paper" in ds_text
    assert "Performance Attribution On Hold" in ds_text
    assert "**ON HOLD**" in ds_text
    assert "python -m stock_agent.cash_flows record-cash-flow" in ds_text
    assert "$2.60 USD" in ds_text
    assert "provisional" in ds_text.lower()

    wk_embeds, wk_sc = asyncio.run(rb_epoch.build_weekly_scorecard(as_of=NOW_UTC))
    wk_text = _embed_blob(wk_embeds)
    assert "Weekly Live Scorecard" in wk_embeds[0]["title"]
    assert "Paper-Test" not in wk_embeds[0]["title"]
    assert wk_sc["account"]["broker"] == "ibkr"
    assert wk_sc["account"]["is_paper"] is False
    assert "History before 2026-11-24 was on Alpaca paper" in wk_text


def test_options_cards_panel_brief_and_scorecard_are_config_driven_and_ibkr_live_aware():
    # Custom equity-tiered config (proving I30 config-driven caps, never hard-coded 1.5% / 20%)
    cfg = _ibkr_config(
        IBKR_OPTIONS_SMALL_MAX_OPEN_LOSS_PCT=0.35,
        IBKR_OPTIONS_SMALL_MAX_XSP_LOSS_PCT=0.045,
        IBKR_OPTIONS_SMALL_MAX_OTHER_LOSS_PCT=0.025,
        IBKR_OPTIONS_SMALL_MAX_SLOTS=9,
        IBKR_OPTIONS_SMALL_MAX_OPENS_PER_SESSION=3,
    )
    caps = resolve_options_risk_display_caps(cfg, equity_usd=10000.0)
    assert caps["tier"] == "SMALL"
    assert caps["max_total_loss_pct"] == 35.0
    assert caps["xsp_trade_pct"] == 4.5
    assert caps["other_trade_pct"] == 2.5
    assert caps["max_open_structures"] == 9
    assert caps["session_max_opens"] == 3

    panel_embeds, _ = render_options_live_risk_panel(
        session_date=SESSION_DATE,
        now_et=NOW_UTC,
        equity_usd=10000.0,
        live_structures=[],
        default_quote_grade="realtime",
        config=cfg,
        broker_name="ibkr",
        is_paper=False,
        read_only=True,
        write_reason="account mismatch",
    )
    panel_txt = _embed_blob(panel_embeds)
    assert "Interactive Brokers (IBKR) • LIVE (READ-ONLY)" in panel_txt
    assert "35%" in panel_txt
    assert "0 / 9" in panel_txt
    assert "0/3 opens today" in panel_txt
    assert "Alpaca" not in panel_txt

    open_card = build_option_open_embed(
        underlying="XSP",
        family="put_credit_spread",
        legs_summary="Sold 1x XSP $580P / Bought 1x XSP $575P",
        net_premium_usd=-120.0,
        max_loss=380.0,
        equity_usd=10000.0,
        quote_grade="realtime",
        broker_name="ibkr",
        is_paper=False,
        commission_usd=1.96,
        commissions_provisional=False,
        config=cfg,
    )
    open_txt = _embed_blob(open_card)
    assert "Interactive Brokers (IBKR) • LIVE" in open_txt
    assert "Probation (live 1-lot proof size)" in open_txt
    assert "$1.96 USD" in open_txt
    assert "Alpaca" not in open_txt

    close_card = build_option_close_embed(
        underlying="XSP",
        family="put_credit_spread",
        legs_summary="Closed 1x XSP $580/$575P",
        realized_pnl=65.0,
        pnl_live_equiv=61.08,
        max_loss=380.0,
        exit_reason="profit_target",
        quote_grade="realtime",
        broker_name="ibkr",
        is_paper=False,
        commission_usd=3.92,
        commissions_provisional=True,
    )
    close_txt = _embed_blob(close_card)
    assert "Net Realized P&L (Scored)" in close_txt
    assert "Gross Broker Fill P&L" in close_txt
    assert "Paper Fill Result" not in close_txt
    assert "$3.92 USD" in close_txt and "provisional" in close_txt.lower()

    roll_card = build_option_roll_embed(
        underlying="XSP",
        family="put_credit_spread",
        old_legs_summary="XSP Nov $580/$575P",
        new_legs_summary="XSP Dec $575/$570P",
        closed_realized_pnl=40.0,
        closed_pnl_live_equiv=36.0,
        new_net_premium_usd=-130.0,
        new_max_loss=370.0,
        quote_grade="realtime",
        broker_name="ibkr",
        is_paper=False,
        commission_usd=3.92,
    )
    assert "net realized" in _embed_blob(roll_card)
    assert "broker fill" in _embed_blob(roll_card)
    assert "Alpaca" not in _embed_blob(roll_card)

    assign_card = build_option_assignment_embed(
        underlying="AAA",
        event_kind="assignment",
        option_symbol="AAA261218P00100000",
        shares_delta=100,
        strike=100.0,
        broker_name="ibkr",
        is_paper=False,
        commission_usd=0.0,
    )
    assert "Interactive Brokers (IBKR) • LIVE" in _embed_blob(assign_card)

    brief_embeds, _ = render_daily_options_brief(
        session_date=SESSION_DATE,
        equity_usd=10000.0,
        live_structures=[],
        closed_today_rows=[],
        events_today=[],
        blocked_counts={"broker_read_only": 2, "ibkr_xsp_concentration": 1},
        default_quote_grade="delayed",
        config=cfg,
        broker_name="ibkr",
        is_paper=False,
    )
    brief_txt = _embed_blob(brief_embeds)
    assert "read-only mode" in brief_txt
    assert "XSP total open risk cap reached" in brief_txt
    assert "Alpaca" not in brief_txt

    sc_embeds, _ = render_weekly_options_scorecard(
        as_of_date=SESSION_DATE,
        closed_rows=[],
        quote_grade="realtime",
        config=cfg,
        broker_name="ibkr",
        is_paper=False,
        read_only=True,
        has_open_positions=True,
    )
    sc_txt = _embed_blob(sc_embeds)
    assert "READ-ONLY MODE WITH OPEN POSITIONS" in sc_txt
    assert "protective exits are disabled" in sc_txt
    assert "after actual broker commissions & fees" in sc_txt
    assert "Alpaca" not in sc_txt


def test_ibkr_operator_alerts_day_trade_minus_one_silence_and_ledger_keys(tmp_path):
    svc = AlertService(_ibkr_config(), outbox_path=tmp_path / "alerts.json", clock=lambda: NOW_UTC)

    # 1. Gateway down + recovery
    assert svc.alert_ibkr_gateway_down(reason="socket closed on U0000001", error_code=1100, has_open_positions=True)
    gw_body = svc.outbox[-1].event.body
    assert "**What to do:**" in gw_body
    assert "U0000001" not in gw_body

    # 2. Weekly Sunday IB Key re-login
    assert svc.alert_ibkr_weekly_relogin_needed(detail="Sunday security reset")
    login_body = svc.outbox[-1].event.body
    assert "IBKR Mobile" in login_body and "IB Key" in login_body

    # 3. Market data not live (10197 competing session vs 354 missing OPRA)
    assert svc.alert_ibkr_market_data_not_live(quote_grade="delayed", error_code=10197, detail="competing session")
    assert "Close any other open IBKR Mobile" in svc.outbox[-1].event.body

    # 4. Day-trade brake: MUST stay silent on -1 (IBKR SG / >=$25k unlimited) and None and >1!
    before_n = len(svc.outbox)
    assert svc.alert_ibkr_day_trade_brake(-1, symbol="AAA") is False
    assert svc.alert_ibkr_day_trade_brake(None, symbol="AAA") is False
    assert svc.alert_ibkr_day_trade_brake(3, symbol="AAA") is False
    assert len(svc.outbox) == before_n

    # Fires when 1 day trade remains
    assert svc.alert_ibkr_day_trade_brake(1, symbol="AAA") is True
    assert "1** day trade remaining" in svc.outbox[-1].event.body

    # 5. USD cash guard & read-only mode (fingerprint only, never raw account ID)
    assert svc.alert_ibkr_usd_cash_guard(symbol="AAA", required_usd=1000.0, settled_usd=200.0) is True
    assert "never borrows USD silently" in svc.outbox[-1].event.body

    assert (
        svc.alert_ibkr_read_only_mode(
            reason="account U0000001 mismatch",
            has_open_positions=True,
            account_fingerprint="a1b2c3d4e5f6",
        )
        is True
    )
    ro_body = svc.outbox[-1].event.body
    assert "a1b2c3d4e5f6" in ro_body
    assert "U0000001" not in ro_body

    # 6. state_ledger_engineer's 4 alert keys & wording helpers
    cj_title, cj_body = format_cash_jump_alert(Decimal("-350.00"), threshold=Decimal("25.00"))
    assert "on hold" in cj_title.lower()
    assert "USD 350.00" in cj_body
    assert "python -m stock_agent.cash_flows record-cash-flow" in cj_body
    assert "trading and protective stops continue normally" in cj_body

    ms_title, ms_body = format_manual_stock_close_alert("AAA", 5, 15, price="102.50")
    assert "AAA" in ms_title
    assert "sold outside the bot" in ms_body
    assert "15" in ms_body

    mo_title, mo_body = format_manual_option_close_alert("XSP261218P00580000", -2, -1)
    assert "XSP261218P00580000" in mo_title
    assert "closed or adjusted outside the bot" in mo_body

    fc_title, fc_body = format_unknown_fee_currency_alert("XSP", ["SGD"])
    assert "SGD" in fc_title
    assert "provisional" in fc_body.lower()


def test_account_id_redaction_preserves_fingerprints_and_occ_symbols_and_respects_import_hygiene():
    cfg = _ibkr_config(IBKR_ACCOUNT_ID="U1234567")
    raw = (
        "Account U1234567 and paper DU7654321 (fingerprint a1b2c3d4e5f6) "
        "traded option U261218C00025000 with ibkr_account_id=U9999999"
    )
    redacted = redact_secrets_in_text(raw, config=cfg)
    assert "U1234567" not in redacted
    assert "DU7654321" not in redacted
    assert "U9999999" not in redacted
    assert "a1b2c3d4e5f6" in redacted
    assert "U261218C00025000" in redacted

    discord_scrubbed = _scrub_discord_error(raw)
    assert "U1234567" not in discord_scrubbed
    assert "DU7654321" not in discord_scrubbed
    assert "U9999999" not in discord_scrubbed
    assert "a1b2c3d4e5f6" in discord_scrubbed
    assert "U261218C00025000" in discord_scrubbed

    # DiscordReporter mode & commission rendering on IBKR vs Alpaca
    da_ibkr = DiscordReporter(_ibkr_config())
    assert da_ibkr.mode == "Interactive Brokers • LIVE"
    captured: list[dict] = []

    async def _fake_send(_ch, emb):
        captured.append(emb)
        return True

    da_ibkr.send_embed = _fake_send  # type: ignore[method-assign]
    tr = Trade(symbol="AAA", action="BUY", shares=10, price=100.0, reason="entry signal", timestamp=NOW_UTC.isoformat())
    asyncio.run(da_ibkr.send_trade_alert(tr, commission_usd=1.09, commissions_provisional=True))
    trade_blob = _embed_blob(captured[-1])
    assert "Commission" in trade_blob
    assert "$1.09" in trade_blob and "provisional" in trade_blob
    assert "Interactive Brokers • LIVE" in trade_blob

    # I3 import hygiene: in a clean Python process under BROKER=alpaca, reporting/alerts never import stock_agent.ibkr or ib_async
    assert resolve_broker_and_mode(config=NS(BROKER="alpaca"))["broker"] == "alpaca"
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import os, sys; os.environ['BROKER'] = 'alpaca'; "
                "import stock_agent.reporting, stock_agent.options_reporting, stock_agent.alerts, stock_agent.discord_alerts; "
                "bad = [m for m in sys.modules if m == 'ib_async' or m == 'stock_agent.ibkr' or m.startswith('stock_agent.ibkr.')]; "
                "assert not bad, bad"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_broker_stated_exactly_once_per_message_on_both_alpaca_and_ibkr():
    snap = _make_snapshot(with_holding=True)
    marks = [
        EquityMark(
            session_date=SESSION_DATE,
            quality="close",
            equity=Decimal("10300.00"),
            cash=Decimal("9360.00"),
            long_mv=Decimal("1050.00"),
            short_mv=Decimal("0.00"),
            options_mv=Decimal("-110.00"),
            taken_at=NOW_UTC,
        ),
    ]

    alpaca_cfg = _ibkr_config(
        BROKER="alpaca",
        MODE="PAPER",
        IBKR_ALLOW_LIVE=False,
        IBKR_ACCOUNT_ID="",
    )
    alpaca_broker = NS(
        capabilities=NS(name="alpaca", real_commissions=False, native_multileg=True),
        is_paper=True,
        writable=True,
        write_reason=None,
    )
    ibkr_cfg = _ibkr_config()
    ibkr_broker = _FakeIbkrBroker(is_paper=False, writable=True)

    cases = [
        ("alpaca", alpaca_cfg, alpaca_broker, "Alpaca • PAPER"),
        ("ibkr", ibkr_cfg, ibkr_broker, "Interactive Brokers (IBKR) • LIVE"),
    ]

    for label, cfg, brk, badge in cases:
        ledger_ok = _FakeLedger(snap, marks, kv={})
        rb_ok = ReportBuilder(
            cfg,
            ledger=ledger_ok,
            broker=brk,
            benchmark_tracker=None,
            clock=lambda: NOW_UTC,
        )
        ledger_empty = _FakeLedger(None, [], kv={})
        rb_empty = ReportBuilder(
            cfg,
            ledger=ledger_empty,
            broker=brk,
            benchmark_tracker=None,
            clock=lambda: NOW_UTC,
        )

        mb_ok = _embed_blob(asyncio.run(rb_ok.build_morning_brief(as_of=NOW_UTC)))
        mb_fb = _embed_blob(asyncio.run(rb_empty.build_morning_brief(as_of=NOW_UTC)))
        ds_ok = _embed_blob(asyncio.run(rb_ok.build_daily_summary(as_of=NOW_UTC)))
        ds_fb = _embed_blob(asyncio.run(rb_empty.build_daily_summary(as_of=NOW_UTC)))
        wk_embeds, _ = asyncio.run(rb_ok.build_weekly_scorecard(as_of=NOW_UTC))
        wk_blob = _embed_blob(wk_embeds)
        opt_panel_embeds, _ = asyncio.run(rb_ok.build_options_live_risk_panel(session_date=SESSION_DATE))
        opt_panel_blob = _embed_blob(opt_panel_embeds)
        opt_brief_embeds, _ = asyncio.run(rb_ok.build_daily_options_brief(session_date=SESSION_DATE))
        opt_brief_blob = _embed_blob(opt_brief_embeds)
        opt_wk_embeds, _ = asyncio.run(rb_ok.build_weekly_options_scorecard(as_of_date=SESSION_DATE))
        opt_wk_blob = _embed_blob(opt_wk_embeds)

        for msg_name, blob in (
            ("morning_brief", mb_ok),
            ("morning_brief_fallback", mb_fb),
            ("daily_summary", ds_ok),
            ("daily_summary_fallback", ds_fb),
            ("weekly_scorecard", wk_blob),
            ("options_risk_panel", opt_panel_blob),
            ("daily_options_brief", opt_brief_blob),
            ("weekly_options_scorecard", opt_wk_blob),
        ):
            assert blob.count(badge) == 1, f"{label} {msg_name} must state '{badge}' once, got {blob.count(badge)}:\n{blob}"
            assert "Broker & Mode" not in blob, f"{label} {msg_name} still carries duplicate Broker & Mode field"

        assert f"Broker: **{badge}** (`revamp`) |" in wk_blob
        assert "Mode: **" not in wk_blob

