"""Offline synthetic tests for Slice H: Options Desk cards, coalescing, daily brief, R6 scorecard, live risk panel, and health rows.

All fixtures use hand-written synthetic shapes and round numbers only ($120,000 equity, $200 spot, synthetic XYZ/SPY contracts).
"""

from __future__ import annotations

import json
import sqlite3
from asyncio import run
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace as NS
from typing import Any

import httpx

from stock_agent.alerts import AlertService, Severity
from stock_agent.config import Config
from stock_agent.discord_alerts import SUPPRESS_NOTIFICATIONS_FLAG, DiscordReporter, embed_char_count
from stock_agent.health import HealthState, ProviderHealthRegistry
from stock_agent.ledger import BookSnapshot
from stock_agent.options_book import Leg, Structure
from stock_agent.options_reporting import (
    WAVE_1_FAMILIES,
    build_option_assignment_embed,
    build_option_close_embed,
    build_option_open_embed,
    build_option_roll_embed,
    compute_weekly_cluster_lower_bound,
    evaluate_family_verdict_r6,
    format_options_data_health_rows,
    options_v2_enabled,
)
from stock_agent.reporting import ReportBuilder, format_input_health_table
from tests.ledger_helpers import make_ledger

NOW_UTC = datetime(2026, 11, 24, 21, 15, tzinfo=timezone.utc)  # 16:15 ET Tuesday
SESSION_DATE = date(2026, 11, 24)


def _v2_config(**overrides: Any) -> Config:
    cfg = Config()
    cfg.OPTIONS_ENGINE_V2 = True
    cfg.DISCORD_BOT_TOKEN = "SYNTHETIC_BOT_TOKEN"
    cfg.DISCORD_OWNER_USER_ID = "999000111222"
    cfg.DISCORD_CHANNELS = {
        "trades": "ch_trades",
        "risk": "ch_risk",
        "portfolio": "ch_portfolio",
        "daily_pnl": "ch_daily",
        "weekly_eli5": "ch_weekly",
        "announcements": "ch_ann",
    }
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def _synthetic_snapshot(equity: int = 120_000) -> BookSnapshot:
    return BookSnapshot(
        NOW_UTC,
        "synthetic",
        D(equity),
        D(80_000),
        D(0),
        D(40_000),
        D(0),
        D(60_000),
        D("0.35"),
        (),
        (),
        (),
        (),
        "live",
    )


def _install_slice_d_views(conn: sqlite3.Connection) -> None:
    """Create minimal synthetic Slice D tables + v_opt_closed / v_opt_family_stage_current views."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS opt_structures (
            structure_id TEXT PRIMARY KEY,
            underlying TEXT NOT NULL,
            family TEXT NOT NULL,
            family_rev INTEGER DEFAULT 1,
            direction TEXT,
            idea_source TEXT DEFAULT 'equity_research',
            state TEXT NOT NULL,
            qty_initial INTEGER DEFAULT 1,
            qty_open INTEGER DEFAULT 0,
            first_expiry TEXT,
            last_expiry TEXT,
            entry_net REAL,
            exit_net REAL,
            width REAL,
            max_loss_usd REAL,
            max_profit_usd REAL,
            stage_at_entry TEXT DEFAULT 'probation',
            quote_grade TEXT DEFAULT 'indicative',
            exit_reason TEXT,
            realised_usd REAL,
            pnl_live_equiv_usd REAL,
            created_at TEXT,
            opened_at TEXT,
            closed_at TEXT,
            updated_at TEXT,
            notes_json TEXT
        );
        CREATE TABLE IF NOT EXISTS opt_signals (
            structure_id TEXT PRIMARY KEY,
            quote_grade TEXT,
            spot REAL,
            iv_rank REAL,
            skew_25d REAL,
            flow_score REAL,
            catalyst_kind TEXT,
            catalyst_at TEXT,
            net_delta REAL,
            net_gamma REAL,
            net_theta REAL,
            net_vega REAL,
            entry_mid REAL
        );
        CREATE TABLE IF NOT EXISTS opt_events (
            event_id TEXT PRIMARY KEY,
            structure_id TEXT,
            kind TEXT NOT NULL,
            qty INTEGER DEFAULT 1,
            at TEXT NOT NULL,
            cash_usd REAL,
            realised_usd REAL,
            detail_json TEXT
        );
        CREATE TABLE IF NOT EXISTS opt_family_stage (
            family TEXT NOT NULL,
            decided_at TEXT NOT NULL,
            stage TEXT NOT NULL,
            rule_text TEXT
        );
        CREATE VIEW IF NOT EXISTS v_opt_family_stage_current AS
        SELECT family, stage, MAX(decided_at) AS decided_at, rule_text
          FROM opt_family_stage
         GROUP BY family;
        CREATE VIEW IF NOT EXISTS v_opt_closed AS
        SELECT s.*,
               CAST(julianday(s.closed_at) - julianday(s.opened_at) AS INTEGER) AS held_days,
               CASE WHEN s.max_loss_usd > 0 THEN s.pnl_live_equiv_usd / s.max_loss_usd ELSE NULL END AS r_multiple,
               CASE WHEN s.max_loss_usd > 0 THEN s.realised_usd / s.max_loss_usd ELSE NULL END AS r_multiple_raw,
               (s.entry_net - sig.entry_mid) AS slippage_entry_net,
               NULL AS mae_usd,
               NULL AS mfe_usd,
               sig.iv_rank,
               sig.skew_25d,
               sig.flow_score,
               sig.catalyst_kind
          FROM opt_structures s
          LEFT JOIN opt_signals sig ON sig.structure_id = s.structure_id
         WHERE s.state = 'closed';
        """
    )


# ---------------------------------------------------------------------------
# 1. Feature Flag Off Preserves Legacy Behavior Byte-for-Byte
# ---------------------------------------------------------------------------


def test_flag_off_preserves_legacy_cards_and_health(tmp_path, monkeypatch):
    monkeypatch.delenv("OPTIONS_ENGINE_V2", raising=False)
    monkeypatch.delenv("OPTIONS_DESK_ENABLED", raising=False)
    cfg = Config()
    assert options_v2_enabled(cfg) is False

    svc = AlertService(cfg, outbox_path=tmp_path / "outbox.json", clock=lambda: NOW_UTC)
    assert svc.send_option_structure_opened(
        underlying="XYZ",
        strategy="bull_call_spread",
        legs_summary="Buy 1x $100C / Sell 1x $105C",
        debit_total=200.0,
        max_loss=200.0,
        max_profit=300.0,
        expiry="2026-12-18",
        conviction=8,
        structure_id="leg1",
    )
    ev = svc.outbox[0].event
    assert ev.channel_key == "trades"
    field_names = [f["name"] for f in ev.embeds[0]["fields"]]
    assert "Quote Grade" not in field_names
    assert "What Makes Us Exit" not in field_names

    reg = ProviderHealthRegistry(cfg, now=lambda: NOW_UTC)
    keys = set(reg.get_input_health().keys())
    assert ("orats", "quotes_greeks") not in keys
    assert ("unusual_whales", "flow") not in keys


# ---------------------------------------------------------------------------
# 2. Plain-Language Cards: Open (Debit & Credit), Close, Roll, Assignment
# ---------------------------------------------------------------------------


def test_open_cards_debit_and_credit_show_max_loss_target_triggers_notes_and_quote_grade():
    # Credit spread on delayed quotes + Slice B dividend note
    credit_embed = build_option_open_embed(
        underlying="XYZ",
        family="put_credit_spread",
        legs=[
            {"side": "sell", "type": "put", "strike": 190.0, "expiry": "2026-12-18"},
            {"side": "buy", "type": "put", "strike": 185.0, "expiry": "2026-12-18"},
        ],
        qty=1,
        net_premium_usd=-140.0,
        max_loss=360.0,
        max_profit=140.0,
        breakevens=[188.60],
        expiry="2026-12-18",
        quote_grade="delayed",
        quote_age_s=900.0,
        stage="probation",
        origin="orats_scan",
        equity_usd=120_000.0,
        iv_pctile=0.72,
        notes=["dividend date unknown"],
    )
    text_blob = json.dumps(credit_embed)
    assert "Put Credit Spread" in credit_embed["title"]
    assert "[delayed quotes]" in credit_embed["title"]
    assert "Cash Collected (Credit)" in text_blob
    assert "$360 (0.30% of account)" in text_blob
    assert "Breakeven $188.60" in text_blob
    assert "T-2 trading days" in text_blob
    assert "Dividend date unknown" in text_blob
    assert "delayed quotes" in text_blob
    assert embed_char_count(credit_embed) < 2500

    # Debit spread on realtime OPRA quotes
    debit_embed = build_option_open_embed(
        underlying="XYZ",
        family="call_debit_spread",
        legs_summary="Bought 2x $200 call + Sold 2x $210 call",
        qty=2,
        net_premium_usd=700.0,
        max_loss=700.0,
        max_profit=1300.0,
        breakevens=[203.50],
        expiry="2026-12-18",
        quote_grade="realtime",
        stage="active",
        conviction=8,
        equity_usd=120_000.0,
    )
    assert "[delayed quotes]" not in debit_embed["title"]
    assert "Cash Paid (Debit)" in json.dumps(debit_embed)
    assert "live OPRA quotes" in json.dumps(debit_embed)


def test_close_card_scores_pnl_live_equiv_and_alerts_owner_on_r6_max_loss_breach(tmp_path):
    cfg = _v2_config()
    svc = AlertService(cfg, outbox_path=tmp_path / "outbox.json", clock=lambda: NOW_UTC)

    # Normal profitable close: shows both live-equiv and paper fill
    ok = svc.send_option_structure_closed(
        underlying="XYZ",
        strategy="put_credit_spread",
        family="put_credit_spread",
        legs_summary="1x $190/$185 put credit spread",
        realized_pnl=85.0,
        pnl_live_equiv=72.0,
        max_loss=360.0,
        exit_reason="profit_target",
        held_days=9,
        entry_net_ps=-1.40,
        exit_net_ps=-0.55,
        quote_grade="indicative",
        structure_id="st_ok",
    )
    assert ok is True
    assert len(svc.outbox) == 1
    close_txt = json.dumps(svc.outbox[0].event.embeds[0], ensure_ascii=False)
    assert "+$72.00 (+0.20R)" in close_txt
    assert "+$85.00" in close_txt
    assert "delayed quotes" in close_txt

    # Breach close: loss -$390 on stated $350 max loss (1.11x > 1.05x R6 bug rule!) -> fires CRITICAL owner alert!
    svc.send_option_structure_closed(
        underlying="XYZ",
        strategy="call_debit_spread",
        family="call_debit_spread",
        legs_summary="1x $200/$205 call debit spread",
        realized_pnl=-390.0,
        pnl_live_equiv=-395.0,
        max_loss=350.0,
        exit_reason="stop_loss",
        quote_grade="indicative",
        structure_id="st_bug_1",
    )
    crit_events = [it.event for it in svc.outbox if it.event.severity == Severity.CRITICAL]
    assert len(crit_events) == 1
    assert "max-loss breach" in crit_events[0].title.lower()
    assert "PAUSED" in crit_events[0].body


def test_roll_and_assignment_cards_plain_english_and_critical_bypass(tmp_path):
    cfg = _v2_config()
    svc = AlertService(cfg, outbox_path=tmp_path / "outbox.json", clock=lambda: NOW_UTC)

    # 2-step roll with dividend note
    roll_emb = build_option_roll_embed(
        underlying="XYZ",
        family="call_credit_spread",
        old_legs_summary="1x Nov $210/$215 call spread",
        new_legs_summary="1x Dec $215/$220 call spread",
        closed_realized_pnl=60.0,
        closed_pnl_live_equiv=48.0,
        new_net_premium_usd=-130.0,
        new_max_loss=370.0,
        new_target_profit_usd=65.0,
        new_expiry="2026-12-18",
        quote_grade="delayed",
        atomic=False,
        notes=["dividend date unknown"],
    )
    roll_txt = json.dumps(roll_emb)
    assert "2-Step Roll" in roll_txt
    assert "$370" in roll_txt
    assert "Dividend date unknown" in roll_txt

    # Clean Step-2 abandoned roll
    abandoned = build_option_roll_embed(
        underlying="XYZ",
        family="put_credit_spread",
        old_legs_summary="1x Nov $190/$185 put spread",
        closed_realized_pnl=-40.0,
        closed_pnl_live_equiv=-52.0,
        quote_grade="indicative",
        leg_abandoned=True,
    )
    assert "Skipped — flat & safe in cash" in json.dumps(abandoned, ensure_ascii=False)

    # Critical Assignment card bypasses routine caps & pings owner
    queued = svc.alert_option_assignment(
        underlying="XYZ",
        event_kind="assignment",
        option_symbol="XYZ261127P00190000",
        shares_delta=100,
        strike=190.0,
        cash_impact_usd=-19_000.0,
        effective_basis_ps=188.60,
        stop_price=180.0,
        quote_grade="realtime",
        event_id="ev_opasn_1",
    )
    assert queued is True
    assign_ev = svc.outbox[-1].event
    assert assign_ev.severity == Severity.CRITICAL
    assert "bought 100 shares of XYZ at $190.00/sh" in assign_ev.body
    assert "$188.60/sh" in json.dumps(assign_ev.embeds[0])

    # Short-call assignment warning (short stock cover at open per R3)
    short_assign = build_option_assignment_embed(
        underlying="XYZ",
        event_kind="assignment",
        shares_delta=-100,
        strike=210.0,
        quote_grade="indicative",
    )
    assert "cover the short at the next market open" in json.dumps(short_assign)


# ---------------------------------------------------------------------------
# 3. Coalescing, 8-Post Session Cap, and 3-Cap Blocked-Idea Rules
# ---------------------------------------------------------------------------


def test_coalescing_caps_batch_to_5_embeds_and_switches_to_30m_digest_after_8_posts(tmp_path):
    cfg = _v2_config()
    now_box = [NOW_UTC]
    svc = AlertService(cfg, outbox_path=tmp_path / "outbox.json", clock=lambda: now_box[0])

    # Queue 7 cards in a single scan pass with coalesce=True, then flush once -> 1 message, 5 embeds!
    for i in range(7):
        svc.send_option_structure_opened(
            underlying=f"SYM{i}",
            strategy="long_call",
            family="long_call",
            legs_summary=f"Bought 1x $100 call #{i}",
            debit_total=200.0 + i * 25.0,
            max_loss=200.0 + i * 25.0,
            quote_grade="indicative",
            structure_id=f"batch_s{i}",
            coalesce=True,
            session_date=SESSION_DATE,
        )
    assert len(svc.outbox) == 0  # held until scan pass finishes
    assert svc.flush_options_card_batch(session_date=SESSION_DATE) is True
    assert len(svc.outbox) == 1
    batch_embeds = svc.outbox[0].event.embeds
    assert len(batch_embeds) == 5
    assert "Plus 3 More Small Options Trades" in batch_embeds[4]["title"]
    assert sum(embed_char_count(e) for e in batch_embeds) < 5800

    # Send 7 more single-pass posts to reach the 8-post session cap
    for p in range(1, 8):
        now_box[0] = NOW_UTC + timedelta(minutes=p)
        svc.send_option_structure_opened(
            underlying=f"CAP{p}",
            strategy="long_put",
            family="long_put",
            legs_summary="Bought 1x $95 put",
            debit_total=180.0,
            max_loss=180.0,
            quote_grade="indicative",
            structure_id=f"cap_s{p}",
            session_date=SESSION_DATE,
        )
    assert len(svc.outbox) == 8

    # 9th routine trade 5 minutes later MUST hold in 30-minute digest window (not create post #9 yet!)
    now_box[0] = NOW_UTC + timedelta(minutes=12)
    svc.send_option_structure_opened(
        underlying="HOLD9",
        strategy="long_call",
        family="long_call",
        legs_summary="Bought 1x $110 call",
        debit_total=150.0,
        max_loss=150.0,
        quote_grade="indicative",
        structure_id="cap_s9",
        session_date=SESSION_DATE,
    )
    assert len(svc.outbox) == 8

    # Reload from disk (restart durability!) and advance 31 minutes -> digest flushes cleanly!
    svc_reloaded = AlertService(cfg, outbox_path=tmp_path / "outbox.json", clock=lambda: now_box[0])
    assert len(svc_reloaded.options_sessions[SESSION_DATE.isoformat()]["pending_cards"]) == 1
    now_box[0] = NOW_UTC + timedelta(minutes=40)
    assert svc_reloaded.flush_options_card_batch(session_date=SESSION_DATE) is True
    assert len(svc_reloaded.outbox) == 9


def test_blocked_option_ideas_ignore_scanner_and_cap_live_news_at_3_per_session(tmp_path):
    cfg = _v2_config()
    svc = AlertService(cfg, outbox_path=tmp_path / "outbox.json", clock=lambda: NOW_UTC)

    # Routine scanner reject -> zero #risk spam
    assert svc.alert_blocked_option_idea("XYZ", "iron_condor", "wide_leg", scanner_only=True, session_date=SESSION_DATE) is False
    assert len(svc.outbox) == 0

    # 5 distinct live-news option blocks -> first 3 emit, 4 & 5 overflow into 1 summary
    reasons = [
        ("AAA", "long_call", "desk_earnings_total"),
        ("BBB", "put_credit_spread", "desk_assignment_issuer"),
        ("CCC", "long_straddle", "wide_leg"),
        ("DDD", "call_debit_spread", "desk_session_new_risk"),
        ("EEE", "long_put", "desk_stress_index"),
    ]
    results = [
        svc.alert_blocked_option_idea(sym, fam, code, session_date=SESSION_DATE)
        for sym, fam, code in reasons
    ]
    assert results == [True, True, True, False, False]
    # Duplicate is ignored
    assert svc.alert_blocked_option_idea("AAA", "long_call", "desk_earnings_total", session_date=SESSION_DATE) is False
    assert svc.flush_blocked_option_overflow(SESSION_DATE) is True
    assert len(svc.outbox) == 4
    assert "and 2 more" in svc.outbox[-1].event.title


# ---------------------------------------------------------------------------
# 4. In-Place Live Risk Panel (PATCH + 404 Re-POST + Secret Scrubbing)
# ---------------------------------------------------------------------------


def test_discord_live_panel_upserts_in_place_and_recovers_from_404(tmp_path):
    calls: list[tuple[str, str, dict[str, Any]]] = []
    return_404_once = [False]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append((request.method, str(request.url), body))
        if request.method == "PATCH" and return_404_once[0]:
            return_404_once[0] = False
            return httpx.Response(404, json={"message": "Unknown Message"})
        if request.method == "PATCH":
            return httpx.Response(200, json={"id": request.url.path.rsplit("/", 1)[-1]})
        msg_id = f"msg_{len(calls)}"
        return httpx.Response(200, json={"id": msg_id})

    cfg = _v2_config(DISCORD_CH_OPTIONS_DESK="ch_opt_desk")
    reporter = DiscordReporter(cfg)
    reporter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    reporter._client_token = cfg.DISCORD_BOT_TOKEN
    svc = AlertService(cfg, discord=reporter, outbox_path=tmp_path / "outbox.json", clock=lambda: NOW_UTC)

    kv: dict[str, Any] = {}
    fake_store = NS(kv_get=lambda k: kv.get(k), kv_set=lambda k, v: kv.__setitem__(k, v))

    panel_embed = {"title": "Live Options Desk Risk Panel", "description": "Snapshot 1"}
    assert run(svc.upsert_options_live_risk_panel([panel_embed], session_date=SESSION_DATE, store=fake_store)) is True
    assert len(calls) == 1
    assert calls[0][0] == "POST"
    assert calls[0][1].endswith("/channels/ch_opt_desk/messages")
    assert calls[0][2]["flags"] == SUPPRESS_NOTIFICATIONS_FLAG
    assert kv["discord.options_live_panel"]["message_id"] == "msg_1"

    # Second refresh same day -> PATCH in place (zero new POSTs!)
    panel_embed_2 = {"title": "Live Options Desk Risk Panel", "description": "Snapshot 2"}
    assert run(svc.upsert_options_live_risk_panel([panel_embed_2], session_date=SESSION_DATE, store=fake_store)) is True
    assert len(calls) == 2
    assert calls[1][0] == "PATCH"
    assert calls[1][1].endswith("/channels/ch_opt_desk/messages/msg_1")

    # Simulate deleted message (404) -> transparently re-POSTs and updates KV!
    return_404_once[0] = True
    assert run(svc.upsert_options_live_risk_panel([panel_embed_2], session_date=SESSION_DATE, store=fake_store)) is True
    assert [c[0] for c in calls[2:]] == ["PATCH", "POST"]
    assert kv["discord.options_live_panel"]["message_id"] == "msg_4"
    run(reporter.close())


def test_orats_and_uw_query_tokens_are_scrubbed_from_alerts_and_discord_errors(tmp_path):
    cfg = _v2_config()
    svc = AlertService(cfg, outbox_path=tmp_path / "outbox.json", clock=lambda: NOW_UTC)
    svc.alert(
        Severity.WARNING,
        "ORATS timeout",
        # assembled at runtime so the public source never holds a token-shaped URL (R7 scan)
        "GET https://api.orats.io/datav2/live/strikes?" + "token=" + "SYNTHETIC_ORATS_SECRET_999"
        + "&ticker=XYZ failed; uw_api_key=SYNTHETIC_UW_777",
    )
    dumped = json.dumps([x.to_dict() for x in svc.outbox])
    assert "SYNTHETIC_ORATS_SECRET_999" not in dumped
    assert "SYNTHETIC_UW_777" not in dumped
    assert "[REDACTED]" in dumped


# ---------------------------------------------------------------------------
# 5. Live Risk Panel & Daily Options Brief via ReportBuilder + SQLite Views
# ---------------------------------------------------------------------------


def test_live_risk_panel_and_daily_options_brief_honesty_r3_caps_and_health(world, tmp_path):
    cfg = _v2_config()
    ledger = make_ledger(tmp_path, world)
    _install_slice_d_views(ledger.store._conn)

    # Seed 1 open structure with Greeks + 1 repair structure with NULL max_loss + 1 closed structure today
    ledger.store._conn.execute(
        """
        INSERT INTO opt_structures
        (structure_id, underlying, family, state, qty_initial, qty_open, first_expiry, max_loss_usd, quote_grade, stage_at_entry, opened_at)
        VALUES ('open_1', 'XYZ', 'put_credit_spread', 'open', 1, 1, '2026-11-27', 400.0, 'delayed', 'probation', '2026-11-20T15:00:00Z')
        """
    )
    ledger.store._conn.execute(
        """
        INSERT INTO opt_signals (structure_id, quote_grade, spot, net_delta, net_gamma, net_theta, net_vega)
        VALUES ('open_1', 'delayed', 200.0, 22.0, -8.0, 14.0, -18.0)
        """
    )
    ledger.store._conn.execute(
        """
        INSERT INTO opt_structures
        (structure_id, underlying, family, state, qty_initial, qty_open, first_expiry, max_loss_usd, quote_grade, opened_at)
        VALUES ('rep_1', 'QQQ', 'custom', 'repair', 1, 1, '2026-12-04', NULL, 'indicative', '2026-11-24T14:35:00Z')
        """
    )
    ledger.store._conn.execute(
        """
        INSERT INTO opt_structures
        (structure_id, underlying, family, state, qty_initial, qty_open, first_expiry, max_loss_usd, realised_usd, pnl_live_equiv_usd, exit_reason, quote_grade, opened_at, closed_at)
        VALUES ('cls_1', 'XYZ', 'call_debit_spread', 'closed', 1, 0, '2026-12-18', 350.0, 210.0, 185.0, 'profit_target', 'delayed', '2026-11-18T15:00:00Z', '2026-11-24T19:30:00Z')
        """
    )
    ledger.store._conn.commit()

    # Record blocked funnel including SPY/QQQ assignment funding cap in append-only Journal
    ledger.journal.append(
        "options.idea_funnel",
        session_date=SESSION_DATE.isoformat(),
        blocked_by_reason={
            "desk_assignment_issuer": 4,
            "wide_leg": 6,
            "desk_earnings_total": 2,
        },
        assignment_cap_excluded_etfs=["SPY", "QQQ"],
    )

    # Seed ORATS (healthy delayed), UW (plan_blocked 403), and Alpaca quote grade
    reg = ProviderHealthRegistry(cfg, now=lambda: NOW_UTC)
    reg.record_options_health(
        "alpaca", "options_quotes", HealthState.HEALTHY, quote_grade="delayed", tier="opra_delayed", quote_age_sec=900.0
    )
    reg.record_options_health(
        "orats", "quotes_greeks", HealthState.HEALTHY, quote_grade="delayed", tier="delayed", quota_used=16_500, quota_limit=20_000
    )
    reg.record_options_health(
        "unusual_whales", "darkpool", HealthState.PLAN_BLOCKED, status_code=403, summary="Tier does not include darkpool"
    )
    # Equity trading MUST NEVER be blocked by options vendor states (R7)
    reg.record_ok("alpaca", "broker")
    reg.record_ok("prices", "quotes")
    reg.record_ok("news", "poll")
    reg.record_ok("llm", "research")
    reg.record_quote("AAPL", as_of=NOW_UTC, source="alpaca")
    reg.record_news_poll(["AAPL"], as_of=NOW_UTC, source="alpaca")
    assert not reg.research_entry_blockers("AAPL", now=NOW_UTC)

    rb = ReportBuilder(cfg, ledger=ledger, health_registry=reg, clock=lambda: NOW_UTC)
    snap = _synthetic_snapshot(120_000)

    # 1. Live Options Risk Panel
    panel_embeds, panel_data = run(
        rb.build_options_live_risk_panel(
            snapshot=snap,
            session_date=SESSION_DATE,
            session_new_risk_usd=350.0,
            session_new_count=1,
            upcoming_earnings={"XYZ": "2026-11-28"},
        )
    )
    panel_txt = json.dumps(panel_embeds, ensure_ascii=False)
    assert panel_data["known_max_loss_usd"] == 400.0
    assert panel_data["unknown_risk_count"] == 1
    assert "1 structure(s) with unknown max loss" in panel_txt
    assert "mandatory exit by 2026-11-25" in panel_txt  # 2026-11-27 exp -> T-2 is 2026-11-25
    assert "XYZ** reports `2026-11-28`" in panel_txt
    assert embed_char_count(panel_embeds[0]) < 5500

    # 2. Daily Options Desk Brief
    brief_embeds, brief_data = run(rb.build_daily_options_brief(snapshot=snap, session_date=SESSION_DATE))
    brief_txt = json.dumps(brief_embeds)
    assert brief_data["realized_pnl_live_equiv_usd"] == 185.0
    assert brief_data["realized_pnl_paper_raw_usd"] == 210.0
    assert "+$185.00" in brief_txt and "+$210.00" in brief_txt
    assert "SPY, QQQ" in brief_txt and "gross-assignment funding cap" in brief_txt
    assert "near daily cap" in brief_txt  # 16,500 / 20,000 = 82.5% quota warning
    assert "endpoint not in current subscription plan (HTTP 403" in brief_txt
    assert embed_char_count(brief_embeds[0]) < 5500

    # 3. Existing format_input_health_table handles plan_blocked + options metadata cleanly
    table_txt, _ = format_input_health_table(reg)
    assert "plan-blocked (HTTP 403" in table_txt
    assert "quota 16,500/20,000 (82.5%)" in table_txt


# ---------------------------------------------------------------------------
# 6. Authoritative R6 Weekly Per-Family Scorecard on pnl_live_equiv
# ---------------------------------------------------------------------------


def _make_closed_trade(
    idx: int,
    family: str,
    *,
    opened_at: datetime,
    closed_at: datetime,
    max_loss_usd: float = 400.0,
    pnl_live_equiv_usd: float = 120.0,
    realised_usd: float | None = None,
    idea_source: str = "equity_research",
    quote_grade: str = "realtime",
    stress_benefit_pct: float | None = None,
    fill_provenance: str | None = "activity",
) -> dict[str, Any]:
    raw = realised_usd if realised_usd is not None else pnl_live_equiv_usd
    notes = json.dumps({"stress_benefit_pct": stress_benefit_pct}) if stress_benefit_pct is not None else None
    return {
        "structure_id": f"{family}_{idx:03d}",
        "underlying": "SPY" if family == "index_put_hedge" else "XYZ",
        "family": family,
        "idea_source": idea_source,
        "state": "closed",
        "max_loss_usd": max_loss_usd,
        "realised_usd": raw,
        "pnl_live_equiv_usd": pnl_live_equiv_usd,
        "r_multiple": pnl_live_equiv_usd / max_loss_usd,
        "r_multiple_raw": raw / max_loss_usd,
        "quote_grade": quote_grade,
        "opened_at": opened_at.isoformat(),
        "closed_at": closed_at.isoformat(),
        "notes_json": notes,
        "fill_provenance": fill_provenance,
    }


def test_r6_verdicts_promote_realtime_vs_delayed_cut_pause_breach_cluster_and_hedges(world, tmp_path):
    base_dt = datetime(2026, 9, 1, 14, 30, tzinfo=timezone.utc)

    # 1. 32 trades across 8 ISO entry weeks (~56 days), alternating +0.45R and -0.10R -> mean +0.175R, LB90 > 0
    promote_rows = [
        _make_closed_trade(
            i,
            "put_credit_spread",
            opened_at=base_dt + timedelta(days=(i // 4) * 7 + (i % 3)),
            closed_at=base_dt + timedelta(days=(i // 4) * 7 + 4),
            max_loss_usd=400.0,
            pnl_live_equiv_usd=180.0 if i % 2 == 0 else -40.0,
            realised_usd=200.0 if i % 2 == 0 else -25.0,
        )
        for i in range(32)
    ]
    mean_r, lb_r, g = compute_weekly_cluster_lower_bound(
        [(r["r_multiple"], (2026, 36 + idx // 4)) for idx, r in enumerate(promote_rows)]
    )
    assert g == 8 and mean_r is not None and mean_r > 0.15 and lb_r is not None and lb_r > 0.0

    # On REALTIME quotes -> PROMOTE + size_up_allowed=True ('active')
    res_rt = evaluate_family_verdict_r6("put_credit_spread", promote_rows, quote_grade="realtime")
    assert res_rt.verdict == "PROMOTE"
    assert res_rt.size_up_allowed is True
    assert res_rt.effective_stage_recommendation == "active"

    # On DELAYED quotes -> statistical PROMOTE, but size_up_allowed=False ('probation') per R2!
    res_delayed = evaluate_family_verdict_r6("put_credit_spread", promote_rows, quote_grade="delayed")
    assert res_delayed.verdict == "PROMOTE"
    assert res_delayed.size_up_allowed is False
    assert res_delayed.effective_stage_recommendation == "probation"
    assert "Ready to size up on real-time quotes; still one contract on delayed quotes" in res_delayed.plain_reason

    # 2. Paper fills look positive (+$30/trade) while pnl_live_equiv is negative (-$40/trade = -0.10R) over 16 trades -> CUT!
    cut_rows = [
        _make_closed_trade(
            i,
            "call_debit_spread",
            opened_at=base_dt + timedelta(days=i * 2),
            closed_at=base_dt + timedelta(days=i * 2 + 3),
            max_loss_usd=400.0,
            pnl_live_equiv_usd=-40.0,
            realised_usd=30.0,  # flattering paper mid-fill must NOT rescue negative live_equiv!
        )
        for i in range(16)
    ]
    res_cut = evaluate_family_verdict_r6("call_debit_spread", cut_rows, current_stage="active", quote_grade="realtime")
    assert res_cut.verdict == "CUT"
    assert res_cut.effective_stage_recommendation == "probation"

    # 3. 8 trades with mean <= -0.50R -> PAUSE!
    pause_rows = [
        _make_closed_trade(
            i,
            "long_straddle",
            opened_at=base_dt + timedelta(days=i * 3),
            closed_at=base_dt + timedelta(days=i * 3 + 2),
            max_loss_usd=300.0,
            pnl_live_equiv_usd=-180.0,  # -0.60R
        )
        for i in range(8)
    ]
    res_pause = evaluate_family_verdict_r6("long_straddle", pause_rows, quote_grade="realtime")
    assert res_pause.verdict == "PAUSE"

    # 4. Priority PAUSE > PROMOTE: 32 winning trades + 1 single >1.05x max-loss breach -> PAUSE + max_loss_breach=True!
    breach_rows = [
        *promote_rows,
        _make_closed_trade(
            99,
            "put_credit_spread",
            opened_at=base_dt + timedelta(days=60),
            closed_at=base_dt + timedelta(days=62),
            max_loss_usd=400.0,
            pnl_live_equiv_usd=-430.0,  # 1.075x max loss!
        ),
    ]
    res_breach = evaluate_family_verdict_r6("put_credit_spread", breach_rows, quote_grade="realtime")
    assert res_breach.verdict == "PAUSE"
    assert res_breach.max_loss_breach is True
    assert "put_credit_spread_099" in res_breach.breach_structure_ids

    # 5. Single entry week cluster (G=1 -> LB=None) even with 30 trades & 45d span -> HOLD (never promotes!)
    one_cluster_rows = [
        _make_closed_trade(
            i,
            "long_call",
            opened_at=base_dt + timedelta(hours=i),  # all in same NY ISO week!
            closed_at=base_dt + timedelta(days=1 if i == 0 else 45),
            max_loss_usd=300.0,
            pnl_live_equiv_usd=90.0,
        )
        for i in range(30)
    ]
    res_1wk = evaluate_family_verdict_r6("long_call", one_cluster_rows, quote_grade="realtime")
    assert res_1wk.cluster_weeks == 1
    assert res_1wk.lower_bound_r is None
    assert res_1wk.verdict == "HOLD"

    # 6. Hedge Track (index_put_hedge): negative standalone R (-0.40R) over 18 trades does NOT trigger CUT!
    hedge_rows = [
        _make_closed_trade(
            i,
            "index_put_hedge",
            opened_at=base_dt + timedelta(days=i * 3),
            closed_at=base_dt + timedelta(days=i * 3 + 5),
            max_loss_usd=500.0,
            pnl_live_equiv_usd=-200.0,  # -0.40R insurance drag
            stress_benefit_pct=0.14,  # 14% portfolio crash-loss reduction >= 10%
        )
        for i in range(18)
    ]
    res_hedge = evaluate_family_verdict_r6(
        "index_put_hedge", hedge_rows, quote_grade="realtime", hedge_budget_pct_used=0.42
    )
    assert res_hedge.is_hedge is True
    assert res_hedge.verdict == "HOLD"

    # Over 0.75% 30-day hedge premium budget -> PAUSE
    res_hedge_over = evaluate_family_verdict_r6(
        "index_put_hedge", hedge_rows, quote_grade="realtime", hedge_budget_pct_used=0.90
    )
    assert res_hedge_over.verdict == "PAUSE"

    # 7. Full ReportBuilder.build_weekly_options_scorecard with adopted exclusion & empty-family N/A honesty
    adopted_row = _make_closed_trade(
        1,
        "iron_condor",
        opened_at=base_dt,
        closed_at=base_dt + timedelta(days=5),
        pnl_live_equiv_usd=-350.0,
        idea_source="adopted",
    )
    cfg = _v2_config()
    rb = ReportBuilder(cfg, ledger=make_ledger(tmp_path, world), clock=lambda: NOW_UTC)
    embeds, sc = run(
        rb.build_weekly_options_scorecard(
            as_of_date=SESSION_DATE,
            closed_rows=[*promote_rows, *cut_rows, *hedge_rows, adopted_row],
            quote_grade="delayed",
            hedge_budget_pct_used=0.40,
        )
    )
    assert set(WAVE_1_FAMILIES).issubset(set(sc["families"].keys()))
    assert sc["families"]["put_credit_spread"]["verdict"] == "PROMOTE"
    assert sc["families"]["put_credit_spread"]["size_up_allowed"] is False
    assert sc["families"]["call_debit_spread"]["verdict"] == "CUT"
    assert sc["families"]["iron_condor"]["closed_trades"] == 0  # adopted row excluded!
    assert sc["families"]["iron_condor"]["win_rate"] is None
    assert sc["adopted_closed_count"] == 1
    sc_txt = json.dumps(embeds)
    assert "Win rate N/A" in sc_txt
    assert sum(embed_char_count(e) for e in embeds) < 5800


def test_options_health_rows_cover_orats_uw_and_quote_grade_when_unconfigured():
    txt, rows = format_options_data_health_rows(None, default_quote_grade="indicative")
    providers = {(r["provider"], r["capability"]) for r in rows}
    assert ("alpaca", "options_quotes") in providers
    assert ("orats", "quotes_greeks") in providers
    assert ("orats", "vol_surface") in providers
    assert ("orats", "eod_history") in providers
    assert ("unusual_whales", "flow") in providers
    assert ("unusual_whales", "market_positioning") in providers
    assert ("unusual_whales", "darkpool") in providers
    assert "delayed quotes" in txt
    assert all(r["required_for_trading"] is False for r in rows)


def test_report_builder_works_with_slice_d_options_ledger_interface_and_structure_objects(world, tmp_path):
    cfg = _v2_config()
    ledger = make_ledger(tmp_path, world)
    live_struct = Structure(
        id="st_obj_1",
        underlying="XYZ",
        strategy="bull_call_spread",
        direction="bullish",
        qty=1,
        expiry="2026-12-18",
        state="open",
        legs=[
            Leg(symbol="XYZ261218C00200000", side="buy", type="call", strike=200.0, expiry="2026-12-18"),
            Leg(symbol="XYZ261218C00210000", side="sell", type="call", strike=210.0, expiry="2026-12-18"),
        ],
        entry_debit=3.50,
        width=10.0,
        max_loss=350.0,
        opened_at="2026-11-20T15:01:00Z",
    )
    fake_opt_ledger = NS(
        live=lambda: [],
        closed=lambda: [
            _make_closed_trade(
                1,
                "call_debit_spread",
                opened_at=NOW_UTC - timedelta(days=3),
                closed_at=NOW_UTC - timedelta(hours=1),
                max_loss_usd=350.0,
                pnl_live_equiv_usd=140.0,
                realised_usd=155.0,
            )
        ],
        family_stages=lambda: {"call_debit_spread": "active"},
    )
    fake_opt_store = NS(load=lambda: [live_struct])
    rb = ReportBuilder(
        cfg,
        ledger=ledger,
        options_store=fake_opt_store,
        options_ledger=fake_opt_ledger,
        clock=lambda: NOW_UTC,
    )
    snap = _synthetic_snapshot(120_000)
    brief_embeds, brief_data = run(rb.build_daily_options_brief(snapshot=snap, session_date=SESSION_DATE))
    assert brief_data["open_count"] == 1
    assert brief_data["unmarked_count"] == 1  # honest unmarked count when live leg mark absent
    assert brief_data["realized_pnl_live_equiv_usd"] == 140.0
    assert brief_data["recovery_line"] is None
    assert "awaiting trusted mark" in json.dumps(brief_embeds, ensure_ascii=False)


def test_daily_options_brief_supports_dedicated_recovery_line_param_and_builder_attr(world, tmp_path):
    cfg = _v2_config()
    ledger = make_ledger(tmp_path, world)
    rb = ReportBuilder(cfg, ledger=ledger, clock=lambda: NOW_UTC)
    snap = _synthetic_snapshot(120_000)

    # 1. Picked up automatically from self._options_recovery_line (Slice G SHA 951c669 contract)
    rb._options_recovery_line = "session close missed, gap booked on 2026-11-24"
    embeds, data = run(rb.build_daily_options_brief(snapshot=snap, session_date=SESSION_DATE))
    assert data["recovery_line"] == "session close missed, gap booked on 2026-11-24"
    assert data["assignment_cap_notes"] == []
    field_map = {f["name"]: f["value"] for f in embeds[0]["fields"]}
    assert field_map["Close Recovery"] == "⚠️ session close missed, gap booked on 2026-11-24"

    # 2. Explicit recovery_line parameter overrides and multi-line strings are rejected cleanly
    embeds_bad, data_bad = run(
        rb.build_daily_options_brief(
            snapshot=snap,
            session_date=SESSION_DATE,
            recovery_line="session close missed, gap booked on 2026-11-24\ninjected",
        )
    )
    assert data_bad["recovery_line"] is None
    assert "Close Recovery" not in {f["name"] for f in embeds_bad[0]["fields"]}


def test_defect_h01_unscorable_never_falls_back_to_paper_and_emit_breach_alert_toggle(tmp_path):
    svc = AlertService(_v2_config(), outbox_path=tmp_path / "outbox.json", clock=lambda: NOW_UTC)

    # 1. Close embed with pnl_live_equiv=None must show unscorable (never +$240 paper as scored P&L)
    close_embed = build_option_close_embed(
        underlying="XYZ",
        family="long_call",
        legs_summary="Buy 1x XYZ 2026-12-18 $200 Call",
        realized_pnl=240.0,
        pnl_live_equiv=None,
        unscorable_reason="missing_quote",
        max_loss=300.0,
        exit_reason="profit_target",
        quote_grade="delayed",
    )
    close_json = json.dumps(close_embed, ensure_ascii=False)
    assert "unscorable: missing leg quote at fill (missing_quote)" in close_json
    assert "+$240.00** (" not in close_json  # paper fill is never rendered as the bold scored headline

    # 2. Roll embed with closed_pnl_live_equiv=None must also show unscorable
    roll_embed = build_option_roll_embed(
        underlying="XYZ",
        family="put_credit_spread",
        old_legs_summary="1x Nov $190/$185 Put Spread",
        new_legs_summary="1x Dec $190/$185 Put Spread",
        closed_realized_pnl=-110.0,
        closed_pnl_live_equiv=None,
        closed_unscorable_reason="stale_quote",
        new_max_loss=350.0,
        quote_grade="delayed",
    )
    assert "unscorable: stale leg quote beyond freshness window (stale_quote)" in json.dumps(
        roll_embed, ensure_ascii=False
    )

    # 3. V2 engine close call with emit_breach_alert=False skips duplicate max-loss breach sub-alert
    svc.send_option_structure_closed(
        underlying="XYZ",
        strategy="long_call",
        family="long_call",
        legs_summary="Buy 1x XYZ $200 Call",
        realized_pnl=-340.0,  # > 1.05 * 300
        pnl_live_equiv=None,
        unscorable_reason="missing_broker_time",
        max_loss=300.0,
        exit_reason="stop_loss",
        structure_id="st_breach_skip",
        emit_breach_alert=False,
        coalesce=False,
        session_date=SESSION_DATE,
    )
    risk_events = [item.event for item in svc.outbox if item.event.channel_key == "risk"]
    assert risk_events == []


def test_r6_independent_performance_verdict_ack_breaches_since_cutoff_and_rescore(world, tmp_path):
    base_dt = datetime(2026, 9, 1, 14, 30, tzinfo=timezone.utc)
    # 15 losing trades (-0.20R) + 1 max-loss breach (-1.20R) => max-loss bug hold AND underlying CUT
    rows = [
        _make_closed_trade(
            i,
            "call_credit_spread",
            opened_at=base_dt + timedelta(days=i * 2),
            closed_at=base_dt + timedelta(days=i * 2 + 1),
            max_loss_usd=400.0,
            pnl_live_equiv_usd=-480.0 if i == 14 else -80.0,
            realised_usd=-480.0 if i == 14 else -70.0,
        )
        for i in range(15)
    ]
    breach_sid = rows[14]["structure_id"]

    # Unacknowledged breach => top-level PAUSE, but independent performance_verdict == "CUT"
    unack = evaluate_family_verdict_r6("call_credit_spread", rows, current_stage="active", quote_grade="realtime")
    assert unack.verdict == "PAUSE"
    assert unack.max_loss_breach is True
    assert unack.performance_verdict == "CUT"
    assert unack.performance_stage_recommendation == "probation"
    assert unack.evidence["cut_triggered"] is True
    assert unack.evidence["expectancy_pause_triggered"] is False
    assert len(unack.evidence["trailing_8_ids"]) == 8
    assert len(unack.evidence["trailing_15_ids"]) == 15

    # Once operator acknowledges breach_sid, bug freeze lifts and underlying CUT surfaces cleanly
    acked = evaluate_family_verdict_r6(
        "call_credit_spread",
        rows,
        current_stage="active",
        quote_grade="realtime",
        acknowledged_breach_ids={breach_sid},
    )
    assert acked.max_loss_breach is False
    assert acked.verdict == "CUT"

    # Cohort reset via since_by_family + report-time rescore_unscorable() via ReportBuilder
    rescored_called = []
    fake_ledger_obj = NS(
        rescore_unscorable=lambda: rescored_called.append(True),
        closed=lambda: rows,
        family_stages=lambda: {"call_credit_spread": "probation"},
    )
    cfg = _v2_config()
    ledger = make_ledger(tmp_path, world)
    rb = ReportBuilder(cfg, ledger=ledger, options_ledger=fake_ledger_obj, clock=lambda: NOW_UTC)
    cutoff_iso = (base_dt + timedelta(days=40)).isoformat()
    sc_embeds, sc_payload = run(
        rb.build_weekly_options_scorecard(
            as_of_date=SESSION_DATE,
            quote_grade="realtime",
            acknowledged_breach_ids={breach_sid},
            since_by_family={"call_credit_spread": cutoff_iso},
        )
    )
    assert rescored_called == [True]
    assert sc_payload["acknowledged_breach_ids"] == [breach_sid]
    assert sc_payload["families"]["call_credit_spread"]["verdict"] == "HOLD"
    assert "Stage Governance Policy (R6)" in {f["name"] for f in sc_embeds[0]["fields"]}


def test_r10_earnings_cutoff_and_day_one_no_key_lane_coverage(world, tmp_path):
    from stock_agent.options_reporting import build_option_open_embed

    cfg = Config(
        DATA_DIR=tmp_path,
        OPTIONS_V2=True,
        OPTIONS_ENGINE_V2=True,
        OPTIONS_DESK_ENABLED=True,
        ORATS_ENABLED=True,
        ORATS_API_TOKEN="",
        UNUSUAL_WHALES_ENABLED=True,
        UNUSUAL_WHALES_API_KEY="",
    )
    reg = ProviderHealthRegistry(cfg, now=lambda: NOW_UTC)
    reg.probe_options_provider_keys(at=NOW_UTC)

    # 1. Open card includes R10 earnings cutoff line when provided
    open_embed = build_option_open_embed(
        underlying="XYZ",
        family="long_straddle",
        legs_summary="Buy 1x XYZ $200 Call + Buy 1x XYZ $200 Put",
        max_loss=450.0,
        net_premium_usd=-450.0,
        expiry="2026-12-04",
        quote_grade="delayed",
        earnings_date="2026-11-26",
        earnings_cutoff_at="2026-11-27T17:00:00+00:00",
    )
    assert "spans `2026-11-26` earnings" in json.dumps(open_embed, ensure_ascii=False)

    # 2. Live risk panel + Daily brief render R10 cutoff AND day-one 4 active directional / 7 waiting ORATS lanes
    ledger = make_ledger(tmp_path, world)
    rb = ReportBuilder(cfg, ledger=ledger, health_registry=reg, clock=lambda: NOW_UTC)
    snap = _synthetic_snapshot(120_000)
    live_rows = [
        {
            "structure_id": "st_r10",
            "underlying": "XYZ",
            "family": "long_call",
            "state": "open",
            "qty_open": 1,
            "first_expiry": "2026-12-04",
            "certified_max_loss": 320.0,
            "quote_grade": "delayed",
            "earnings_date": "2026-11-26",
            "earnings_cutoff_at": "2026-11-25T20:45:00+00:00",
        }
    ]
    unscorable_close = [
        {
            "structure_id": "st_unsc_1",
            "underlying": "ABC",
            "family": "put_debit_spread",
            "state": "closed",
            "realised_usd": 125.0,
            "pnl_live_equiv_usd": None,
            "live_equiv_reason": "missing_quote",
            "exit_reason": "profit_target",
            "quote_grade": "delayed",
            "closed_at": "2026-11-24T19:00:00+00:00",
        }
    ]
    panel_embeds, panel_data = run(
        rb.build_options_live_risk_panel(snapshot=snap, session_date=SESSION_DATE, live_structures=live_rows)
    )
    assert panel_data["r10_earnings_spanning_count"] == 1
    assert "Earnings Overlap (R10)" in json.dumps(panel_embeds, ensure_ascii=False)

    brief_embeds, brief_data = run(
        rb.build_daily_options_brief(
            snapshot=snap,
            session_date=SESSION_DATE,
            live_structures=live_rows,
            closed_today_rows=unscorable_close,
        )
    )
    brief_json = json.dumps(brief_embeds, ensure_ascii=False)
    assert brief_data["realized_pnl_live_equiv_usd"] is None
    assert brief_data["unscorable_closed_today"] == 1
    assert "unscorable: missing leg quote at fill (missing_quote)" in brief_json
    assert brief_data["lane_status"]["directional_active_count"] == 4
    assert brief_data["lane_status"]["non_directional_status"] == "waiting for ORATS key"
    assert "Directional Lanes (4 active)" in brief_json
    assert "waiting for ORATS key" in brief_json


def test_engine_v2_open_and_close_call_sites_emit_rich_cards_and_skip_sub_alert(world, tmp_path):
    from dataclasses import replace as dc_replace
    from decimal import Decimal as D

    from stock_agent.options_desk_engine import DeskHooks
    from stock_agent.options_desk_risk import OptionOrderRisk
    from stock_agent.options_families import Family, Role, View
    from stock_agent.options_ideas import DeskIdea, EntryProof, IdeaSource, ProofKind
    from stock_agent.risk_manager import RiskVerdict
    from tests.fakes import occ_symbol
    from tests.options_support import EXP, make_manager

    world.clock.set_et(2026, 11, 23, 10, 0)
    world.price("AAA", 100.0, spread=0.02)
    for strike, (bid, ask), delta in ((95, (2.20, 2.21), -0.22), (90, (1.10, 1.11), -0.12)):
        world.alpaca.add_option_contract("AAA", EXP, "put", strike, open_interest=1000)
        sym = occ_symbol("AAA", EXP, "put", strike)
        world.alpaca.set_option_quote(sym, bid, ask)
        world.alpaca.set_option_greeks(sym, delta, 0.30)

    class _DeskRiskWithNotes:
        def evaluate_trade(self, snapshot, intent, *, now=None, controls=None):
            worst = abs(intent.option_worst_net_premium or 0)
            risk = OptionOrderRisk(
                D(500) - worst + D(5),
                D(5),
                D(500),
                D(500) - worst,
                D(0),
                D(9500),
                notes=("dividend_date_unknown",),
            )
            return RiskVerdict(True, (), option_order_risk=risk)

        def desk_stress_status(self, snapshot, *, controls, now=None):
            return ()

    hooks = DeskHooks(
        context=lambda now: "ctx",
        vol=lambda sym, quotes, now: ({k: dc_replace(q, greeks_source="orats") for k, q in quotes.items()}, None),
        earnings=lambda s: (True, date(2026, 12, 10)),
        dividends=lambda s: (),
    )
    svc = AlertService(_v2_config(), outbox_path=tmp_path / "eng_alerts.json", clock=lambda: NOW_UTC)
    m = make_manager(
        world,
        tmp_path / "eng_book",
        risk=_DeskRiskWithNotes(),
        engine_v2=True,
        desk_enabled=True,
        families=("put_credit_spread", "long_call"),
    )
    m._desk = hooks
    m.alerts = svc

    now = world.clock.now()
    proof = EntryProof(
        ProofKind.VOL_RICH,
        1,
        "AAA",
        View.BULLISH,
        (Family.PUT_CREDIT_SPREAD,),
        {
            "policy_preview": True,
            "conflict_clear": True,
            "typed_authority": True,
            "material_news": True,
            "ex_earnings_iv_pair": True,
        },
        ("synthetic",),
        now - timedelta(minutes=1),
        now + timedelta(minutes=30),
    )
    desk_idea = DeskIdea(
        idea_id="idea_open_1",
        source=IdeaSource.NEWS,
        underlying="AAA",
        role=Role.INCOME,
        proof=proof,
        score=1.0,
        nominated_at=now,
        expires_at=now + timedelta(minutes=20),
        story_id="story_open_1",
        family_hint=Family.PUT_CREDIT_SPREAD,
        meta={"reason": "Elevated put skew ahead of Dec release"},
    )
    out = run(m.evaluate_idea(desk_idea, deadline=now + timedelta(seconds=10)))
    assert out.opened, out.reason
    assert len(svc.outbox) == 1
    open_ev = svc.outbox[0].event
    open_json = json.dumps(open_ev.embeds, ensure_ascii=False)
    assert "Options Opened — AAA (Put Credit Spread)" in open_json
    assert "Dividend date unknown" in open_json
    assert "spans `2026-12-10` earnings" in open_json

    # Simulate an unscorable V2 close with realized loss > 1.05x certified max loss:
    # _closed_alert must render unscorable (H-01) and skip emit_breach_alert on #risk.
    st = m.get(out.opened)
    assert st is not None
    st.state = "closed"
    st.exit_reason = "stop_loss"
    st.realized_pnl = -600.0  # > 1.05 * certified_max_loss
    st.closed_at = (now + timedelta(days=2)).isoformat()
    run(m._closed_alert(st, now + timedelta(days=2)))

    trade_cards = [it.event for it in svc.outbox if it.event.channel_key == "options:trades"]
    risk_breaches = [it.event for it in svc.outbox if it.event.channel_key == "risk"]
    assert len(trade_cards) == 2
    close_json = json.dumps(trade_cards[-1].embeds, ensure_ascii=False)
    assert "unscorable:" in close_json
    assert risk_breaches == []


def test_engine_delivery_assignment_and_non_scan_blocked_idea_call_sites(world, tmp_path):
    from dataclasses import replace as dc_replace

    from stock_agent.options_book import Leg, StructState, Structure
    from stock_agent.options_desk_engine import DeskHooks
    from stock_agent.options_families import Family, Role, View
    from stock_agent.options_ideas import DeskIdea, EntryProof, IdeaSource, ProofKind
    from stock_agent.risk_manager import RiskVerdict
    from tests.fakes import occ_symbol
    from tests.options_support import EXP, make_manager

    world.clock.set_et(2026, 11, 23, 10, 0)
    world.price("AAA", 100.0, spread=0.02)
    p95 = occ_symbol("AAA", EXP, "put", 95)
    p90 = occ_symbol("AAA", EXP, "put", 90)
    for strike, sym, (bid, ask), delta in (
        (95, p95, (2.20, 2.21), -0.22),
        (90, p90, (1.10, 1.11), -0.12),
    ):
        world.alpaca.add_option_contract("AAA", EXP, "put", strike, open_interest=1000)
        world.alpaca.set_option_quote(sym, bid, ask)
        world.alpaca.set_option_greeks(sym, delta, 0.30)

    class _RejectingRisk:
        def evaluate_trade(self, snapshot, intent, *, now=None, controls=None):
            return RiskVerdict(False, ("desk_stress_name",), option_order_risk=None)

        def desk_stress_status(self, snapshot, *, controls, now=None):
            return ()

    hooks = DeskHooks(
        context=lambda now: "ctx",
        vol=lambda sym, quotes, now: ({k: dc_replace(q, greeks_source="orats") for k, q in quotes.items()}, None),
        earnings=lambda s: (True, None),
        dividends=lambda s: (),
    )
    svc = AlertService(_v2_config(), outbox_path=tmp_path / "blk_alerts.json", clock=lambda: NOW_UTC)
    m = make_manager(
        world,
        tmp_path / "blk_book",
        risk=_RejectingRisk(),
        engine_v2=True,
        desk_enabled=True,
        families=("put_credit_spread",),
    )
    m._desk = hooks
    m.alerts = svc

    now = world.clock.now()
    proof = EntryProof(
        ProofKind.VOL_RICH,
        1,
        "AAA",
        View.BULLISH,
        (Family.PUT_CREDIT_SPREAD,),
        {"policy_preview": True, "conflict_clear": True, "typed_authority": True},
        ("synthetic",),
        now - timedelta(minutes=1),
        now + timedelta(minutes=30),
    )

    # 1. Scanner idea rejection stays silent on #options:risk
    scan_idea = DeskIdea(
        idea_id="scan_blk_1",
        source=IdeaSource.ORATS_SCAN,
        underlying="AAA",
        role=Role.INCOME,
        proof=proof,
        score=1.0,
        nominated_at=now,
        expires_at=now + timedelta(minutes=20),
        family_hint=Family.PUT_CREDIT_SPREAD,
    )
    out_scan = run(m.evaluate_idea(scan_idea, deadline=now + timedelta(seconds=10)))
    assert not out_scan.opened
    assert [it.event for it in svc.outbox if it.event.channel_key == "options:risk"] == []

    # 2. Non-scan (NEWS) idea rejection emits plain-English blocked-option alert
    news_proof = EntryProof(
        ProofKind.VOL_RICH,
        1,
        "AAA",
        View.BULLISH,
        (Family.PUT_CREDIT_SPREAD,),
        {"policy_preview": True, "conflict_clear": True, "typed_authority": True, "material_news": True},
        ("synthetic",),
        now - timedelta(minutes=1),
        now + timedelta(minutes=30),
    )
    news_idea = DeskIdea(
        idea_id="news_blk_1",
        source=IdeaSource.NEWS,
        underlying="AAA",
        role=Role.INCOME,
        proof=news_proof,
        score=1.0,
        nominated_at=now,
        expires_at=now + timedelta(minutes=20),
        story_id="story_blk_1",
        family_hint=Family.PUT_CREDIT_SPREAD,
    )
    out_news = run(m.evaluate_idea(news_idea, deadline=now + timedelta(seconds=10)))
    assert not out_news.opened
    blocked_events = [it.event for it in svc.outbox if it.event.channel_key == "options:risk"]
    assert len(blocked_events) == 1
    assert "Option idea blocked — AAA" in blocked_events[0].title
    assert "single-name -10% shock stress cap reached" in blocked_events[0].body

    # 3. OPASN delivery on short put leg emits rich alert_option_assignment card
    st_assign = Structure(
        id="st_assign_1",
        underlying="AAA",
        strategy="put_credit_spread",
        direction="bullish",
        qty=1,
        expiry=EXP.isoformat(),
        legs=[Leg(p95, "sell", "put", 95.0, EXP.isoformat(), 1)],
        state=StructState.OPEN.value,
        opened_at=(now - timedelta(days=1)).isoformat(),
        family="put_credit_spread",
        quote_grade="delayed",
    )
    m._ensure_loaded()
    m.structures.append(st_assign)
    m._save()
    world.alpaca._nta("OPASN", symbol=p95, qty=1)
    mon = run(m.monitor(now))
    assert mon.reconcile is not None and mon.reconcile.deliveries
    assign_events = [
        it.event
        for it in svc.outbox
        if it.event.channel_key == "options:risk" and "Assignment on AAA" in it.event.title
    ]
    assert len(assign_events) == 1
    assign_json = json.dumps(assign_events[0].embeds, ensure_ascii=False)
    assert "+100 shares" in assign_events[0].title
    assert "$95.00" in assign_json
    assert "-$9,500" in assign_json




