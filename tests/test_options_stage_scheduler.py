"""R6 scheduler decisions on a booted production scheduler and a synthetic exchange."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from stock_agent.config import SettingsError, apply_operator_stage_override
from stock_agent.options_families import Family
from stock_agent.reporting import ReportBuilder
from stock_agent.scheduler import StockAgentScheduler
from tests.options_support import main_config
from tests.test_options_ledger_provenance import _close_in_two_attempts, _open_struct, _rows


def _scheduler():
    return StockAgentScheduler(main_config(OPTIONS_DESK_ENABLED=True, OPTIONS_ENGINE_V2=True,
                                           OPTIONS_DESK_LEDGER=True, OPTIONS_MODE="defined_risk"))


def _card(verdict, n):
    ids = [f"synthetic-close-{i}" for i in range(n)]
    return {
        "verdict": "PAUSE",  # Display may report an older bug alongside an independent review.
        "max_loss_breach": True,
        "performance_verdict": verdict,
        "performance_plain_reason": f"R6 synthetic {verdict} threshold",
        "evidence": {
            "expectancy_pause_triggered": verdict == "PAUSE",
            "cut_triggered": verdict == "CUT",
            "trailing_8_ids": ids[-8:],
            "trailing_15_ids": ids[-15:],
        },
    }


def test_weekly_review_mutates_only_risk_reducing_stages(world):
    async def check():
        # Christmas is skipped; the Christmas Eve half day counts as a full scheduled session.
        world.clock.set_et(2026, 12, 18, 16, 1)
        sched = _scheduler()
        await sched.startup()
        try:
            ledger = sched.options_ledger
            ledger.set_family_stage("long_call", "active", "operator", {}, decided_by="operator")
            ledger.set_family_stage("long_put", "killed", "manual hold", {}, decided_by="operator")
            world.clock.advance(seconds=1)
            score = {"families": {
                "put_credit_spread": _card("PAUSE", 8),
                "call_debit_spread": _card("CUT", 15),
                "long_call": _card("CUT", 15),
                "long_put": _card("CUT", 15),
                "long_straddle": _card("PROMOTE", 40),
            }}
            builder = AsyncMock()
            builder.build_weekly_options_scorecard.return_value = ([], score)
            builder.build_daily_options_brief.return_value = ([], {})
            review_at = world.clock.now_et()
            await sched._queue_options_close_reports(builder, None, review_at, week_end=True)
            assert sched._option_family_stage(Family.PUT_CREDIT_SPREAD) == "paused"
            assert sched._option_family_stage(Family.LONG_CALL) == "probation"
            assert sched._option_family_stage(Family.LONG_PUT) == "killed"
            assert sched._option_family_stage(Family.LONG_STRADDLE) == "probation"
            decisions = ledger.family_stage_decisions()
            assert "long_straddle" not in decisions
            pause = decisions["put_credit_spread"]
            assert pause["rule_text"] == "R6 synthetic PAUSE threshold"
            assert pause["evidence"]["resume_after"] == "2026-12-28T16:00:00-05:00"
            assert len(pause["evidence"]["decision_structure_ids"]) == 8

            world.clock.set_et(2026, 12, 28, 15, 59, 59)
            await sched.calendar.refresh()
            await sched._notification_tick()
            assert sched._option_family_stage(Family.PUT_CREDIT_SPREAD) == "paused"
            world.clock.advance(seconds=1)
            await sched._notification_tick()
            assert sched._option_family_stage(Family.PUT_CREDIT_SPREAD) == "probation"
            world.clock.advance(seconds=1)
            await sched._queue_options_close_reports(builder, None, world.clock.now_et(), week_end=True)
            assert sched._option_family_stage(Family.PUT_CREDIT_SPREAD) == "probation"
            assert ledger.family_stage_decisions()["long_call"] == decisions["long_call"]
            assert (await sched._option_order_gate("exit")).allowed is False  # regular session ended
            world.assert_no_orders()
        finally:
            await sched._cleanup()

    asyncio.run(check())


def test_certified_loss_holds_after_monitor_and_survives_calendar(world, monkeypatch):
    async def check():
        world.clock.set_et(2026, 11, 24, 10)
        sched = _scheduler()
        await sched.startup()
        try:
            ledger = sched.options_ledger
            async def confirmed_close():
                trade = _open_struct(sid="bug-trade")
                trade.max_loss = trade.certified_max_loss = 100.0
                _close_in_two_attempts(sched.options_store, trade, "activity")
                # Synthetic accounting defect: the independently tracked raw result breaches the pinned certificate.
                sched.store.conn.execute("UPDATE opt_structures SET realised_usd=-105.01 WHERE structure_id=?",
                                         ("bug-trade",))

            monkeypatch.setattr(sched, "_check_options_positions", AsyncMock(side_effect=confirmed_close))
            await sched._run_options_lane(world.clock.now_et())
            assert sched._option_family_stage(Family.LONG_CALL) == "paused"
            assert (await sched._option_order_gate("exit")).allowed
            issue = ledger.family_stage_decisions()["long_call"]
            assert issue["evidence"]["structure_id"] == "bug-trade"
            alerts = [item.event for item in sched.alerts.outbox if item.event.key == "options-r6-max-loss:bug-trade"]
            assert len(alerts) == 1 and "bug-trade" in alerts[0].body

            monkeypatch.setattr(sched, "_check_options_positions", AsyncMock())
            world.clock.advance(days=10)
            await sched._run_options_lane(world.clock.now_et())
            assert ledger.family_stage_decisions()["long_call"] == issue
            ledger.set_family_stage("long_call", "probation", "unaudited release attempt", {},
                                    decided_by="operator")
            await sched._run_options_lane(world.clock.now_et())
            assert sched._option_family_stage(Family.LONG_CALL) == "paused"
            apply_operator_stage_override(ledger, family="long_call", action="lift_loss_bug",
                                          reason="synthetic incident verified and resolved",
                                          approved_by="synthetic_owner", config=sched.config)
            world.clock.advance(seconds=1)
            await sched._run_options_lane(world.clock.now_et())
            assert sched._option_family_stage(Family.LONG_CALL) == "probation"
            assert len([i for i in sched.alerts.outbox if i.event.key == "options-r6-max-loss:bug-trade"]) == 1
            world.assert_no_orders()
        finally:
            await sched._cleanup()

    asyncio.run(check())


def test_cut_stays_in_force_after_a_later_weekly_pause_expires(world):
    async def check():
        world.clock.set_et(2026, 12, 18, 16, 20)
        sched = _scheduler()
        try:
            await sched.startup()
            ledger = sched.options_ledger
            builder = AsyncMock()
            builder.build_daily_options_brief.return_value = ([], {})
            cut, pause = _card("CUT", 15), _card("PAUSE", 8)
            builder.build_weekly_options_scorecard.return_value = ([], {"families": {"long_call": cut}})
            await sched._queue_options_close_reports(builder, None, world.clock.now_et(), week_end=True)
            world.clock.set_et(2026, 12, 24, 13, 20)
            await sched.calendar.refresh()
            builder.build_weekly_options_scorecard.return_value = ([], {"families": {"long_call": pause}})
            await sched._queue_options_close_reports(builder, None, world.clock.now_et(), week_end=True)
            assert ledger.stage_of("long_call") == "paused"
            world.clock.set_et(2027, 1, 4, 16, 1)
            await sched.calendar.refresh()
            await sched._notification_tick()
            assert ledger.stage_of("long_call") == "probation"
            assert ledger.family_stage_decisions()["long_call"]["evidence"]["verdict"] == "CUT"

            def operator(action):
                return apply_operator_stage_override(
                    ledger, family="long_call", action=action, reason="synthetic approval evidence",
                    approved_by="synthetic_owner", config=sched.config,
                )

            with pytest.raises(SettingsError, match="lift_cut"):
                operator("promote")
            world.clock.advance(seconds=1)
            operator("lift_cut")
            world.clock.advance(seconds=1)
            operator("promote")
            assert ledger.stage_of("long_call") == "active"
            world.assert_no_orders()
        finally:
            await sched._cleanup()

    asyncio.run(check())


def test_real_weekly_scorecard_applies_proved_losses_not_raw_guesses(world, monkeypatch):
    async def check():
        world.clock.set_et(2026, 12, 18, 16, 20)
        sched = _scheduler()
        try:
            await sched.startup()
            ledger = sched.options_ledger
            pause = _rows(8, "order_record", -300.0)
            cut = [{**row, "family": "long_call"} for row in _rows(15, "activity", -60.0)]
            unproved = [{**row, "family": "long_put", "pnl_live_equiv_usd": None}
                        for row in _rows(15, None, -300.0)]
            cleared = {**cut[0], "structure_id": "resolved-bug", "realised_usd": -420.01}
            monkeypatch.setattr(ledger, "closed", lambda: [*pause, *cut[1:], cleared, *unproved])
            sched.store.kv_set("options.r6.acknowledged_breach_ids", ["resolved-bug"])
            builder = ReportBuilder(config=sched.config, ledger=sched.ledger, options_ledger=ledger,
                                    health_registry=sched.health, clock=world.clock.now)
            scorecard = builder.build_weekly_options_scorecard
            received = {}

            async def capture_scorecard(**kwargs):
                embeds, payload = await scorecard(**kwargs)
                received.update(payload)
                return embeds, payload

            monkeypatch.setattr(builder, "build_weekly_options_scorecard", capture_scorecard)
            await sched._queue_options_close_reports(builder, sched.ledger.last_snapshot(), world.clock.now_et(),
                                                     week_end=True)
            assert sched._option_family_stage(Family.PUT_CREDIT_SPREAD) == "paused"
            assert ledger.family_stage_decisions()["long_call"]["evidence"]["verdict"] == "CUT"
            assert sched._option_family_stage(Family.LONG_CALL) == "probation"
            assert "long_put" not in ledger.family_stage_decisions()
            assert received["families"]["long_put"]["performance_verdict"] == "HOLD"
            assert received["families"]["long_call"]["evidence"]["acknowledged_breach_ids"] == ["resolved-bug"]
            assert any(ev.event.key == "weekly_options_scorecard:2026-50" for ev in sched.alerts.outbox)
            world.assert_no_orders()
        finally:
            await sched._cleanup()

    asyncio.run(check())
