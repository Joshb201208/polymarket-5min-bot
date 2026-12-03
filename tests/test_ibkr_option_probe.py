"""The IBKR option probe lane: pure logic (ticket, quotes, consume, lane states, M9/close)."""

from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal as D

import pytest

from stock_agent.ibkr import entry_fence
from stock_agent.ibkr import option_probe as op
from stock_agent.ibkr.entry_fence import FenceRefused

LONG, SHORT, UND = 701, 702, 700
REF = "sa-oprobe-0123456789ab"
EPOCH = "e1"


def ticket(**kw):
    t = {"account": "U0000001", "underlying": "SMH", "underlying_con_id": str(UND), "expiry": "20261231",
         "right": "C", "long_strike": "480", "short_strike": "485", "long_con_id": str(LONG),
         "short_con_id": str(SHORT), "ratio": "1:1", "exchange": "SMART", "side": "BUY", "qty": "1",
         "order_type": "LMT", "debit_ceiling": "1.85", "max_cost": "200", "tif": "DAY", "outside_rth": "false",
         "session": "2026-12-08", "not_after": "2026-12-08T19:00:00+00:00"}
    t.update(kw)
    return t


def leg(con, bid, ask, **kw):
    q = dict(con_id=con, bid=D(bid), ask=D(ask), bid_size=D(10), ask_size=D(10), bid_age_s=1.0, ask_age_s=1.0,
             market_data_type=1, initial_cache_cleared=True, open_interest=500, min_tick=D("0.01"), epoch=EPOCH)
    q.update(kw)
    return op.LegQuote(**q)


def order(**kw):
    o = dict(ref=REF, stage=2, account="U0000001", underlying="SMH", underlying_con_id=UND, expiry="20261231",
             right="C", long_strike=D(480), short_strike=D(485), long_con_id=LONG, short_con_id=SHORT, ratio="1:1",
             exchange="SMART", leg_exchanges=("SMART", "SMART"), side="BUY", qty=D(1), order_type="LMT",
             guaranteed=True, limit=D("1.80"), cost=D("194.3852"), tif="DAY", outside_rth=False,
             ny_day=date(2026, 12, 8), at=datetime(2026, 12, 8, 16, 0, tzinfo=timezone.utc))
    o.update(kw)
    return op.OptionProbeOrder(**o)


def fence(stage=2):
    return dict(entry_fence.fresh_state(), stage=stage)


def armed():
    return dict(op.fresh_state(), ticket=op.validate_ticket(ticket()), ticket_rev=1)


def consumed():
    return op.apply(fence(), armed(), order(), ticket_rev=1)


def _bound(lane):
    """P2a: the orderId is bound inside consume before placeOrder (and before 'sent')."""
    if lane.get("order_id") is None and lane["status"] == "pending_send":
        return op.bind_order_id(lane, ref=lane["record"]["ref"], order_id=12, client_id=7)
    return lane


# ------------------------------------------------------------------ ticket
def test_valid_ticket_normalises():
    t = op.validate_ticket(ticket())
    assert t["outside_rth"] == "false" and t["not_after"] == "2026-12-08T19:00:00+00:00"


@pytest.mark.parametrize(("kw", "why"), [
    ({"underlying": "SPY"}, "underlying"),
    ({"right": "P"}, "call spread"),
    ({"long_strike": "485", "short_strike": "480"}, "lower strike"),
    ({"debit_ceiling": "1.86"}, "debit_ceiling"),
    ({"debit_ceiling": "1.845"}, "whole cents"),
    ({"short_strike": "483", "debit_ceiling": "1.85"}, "half the width"),
    ({"max_cost": "200.01"}, "max_cost"),
    ({"max_cost": "199.38"}, "round-trip fee reserve"),       # 185 + 14.3852 = 199.3852
    ({"expiry": "20270115"}, "certified fee schedule"),      # B3 hard cap
    ({"expiry": "20261224"}, "not a standard monthly"),       # weekly other than 31 Dec
    ({"expiry": "20261218"}, "calendar days"),                # monthly but 10 DTE
    ({"session": "2026-12-12"}, "not a NY trading day"),
    ({"not_after": "2026-12-08T20:01:00+00:00"}, "15:00 ET"),   # 15:00 ET is the latest (B8)
    ({"not_after": "2026-12-08T14:45:00+00:00"}, "open \\+ 15"),
    ({"not_after": "2026-12-08T19:00:00"}, "UTC"),
    ({"tif": "GTC"}, "pins"), ({"exchange": "CBOE"}, "pins"), ({"qty": "2"}, "pins"),
    ({"outside_rth": "true"}, "outsideRth"),
    ({"long_con_id": str(UND)}, "three different"),
    ({"long_con_id": "0"}, "qualified conId"),
    ({"short_strike": "580"}, "width"),                                   # D4: O1 narrow only
    ({"long_strike": "484.5", "short_strike": "485", "debit_ceiling": "0.25"}, "width"),
    ({"long_strike": "480.25", "short_strike": "484.25"}, "0.50 strikes"),
    ({"max_cost": True}, "number"),
])
def test_ticket_rejects(kw, why):
    with pytest.raises(ValueError, match=why):
        op.validate_ticket(ticket(**kw))


def test_ticket_b8_latest_is_1500_et():
    assert op.validate_ticket(ticket(not_after="2026-12-08T20:00:00+00:00"))      # 15:00 ET exactly
    with pytest.raises(ValueError, match="15:00 ET"):
        op.validate_ticket(ticket(not_after="2026-12-08T20:00:01+00:00"))


def test_ticket_b8_half_day_uses_close_minus_10():
    # 24 Dec 2026 closes 13:00 ET: the latest not_after is 12:50 ET (17:50 UTC)
    if entry_fence.session_hours(date(2026, 12, 24)) is None or entry_fence.session_hours(date(2026, 12, 24))[1].hour != 13:
        pytest.skip("calendar has no 13:00 half day on 24 Dec")
    t = ticket(session="2026-12-24", expiry="20261231", not_after="2026-12-24T17:50:00+00:00")
    with pytest.raises(ValueError, match="calendar days"):     # only 7 DTE: refused anyway
        op.validate_ticket(t)


def test_ticket_exact_keys():
    with pytest.raises(ValueError, match="exactly"):
        op.validate_ticket(dict(ticket(), extra="x"))
    t = ticket()
    del t["session"]
    with pytest.raises(ValueError, match="exactly"):
        op.validate_ticket(t)


# ------------------------------------------------------------------ quotes and limit
def test_probe_limit_rounds_down_and_caps():
    t = op.validate_ticket(ticket())
    # long 2.40/2.50, short 0.80/0.90 -> natural 1.70, mid 1.60, limit 1.625 -> 1.62
    assert op.probe_limit(t, leg(LONG, "2.40", "2.50"), leg(SHORT, "0.80", "0.90"), epoch=EPOCH) == D("1.62")
    # expensive spread: capped at the 1.85 ceiling
    assert op.probe_limit(t, leg(LONG, "3.00", "3.10"), leg(SHORT, "0.90", "1.00"), epoch=EPOCH) == D("1.85")


@pytest.mark.parametrize(("kw", "why"), [
    ({"market_data_type": 3}, "live 1"),
    ({"initial_cache_cleared": False}, "initial cache"),
    ({"epoch": "e0"}, "another connection"),
    ({"min_tick": D("0.05")}, "min tick"),
    ({"bid_size": D(0)}, "two-sided"),
    ({"ask_size": None}, "two-sided"),
    ({"bid_age_s": 31.0}, "bid age"),
    ({"ask_age_s": 30.5}, "ask age"),         # X6: each side independently
    ({"bid_age_s": float("nan")}, "bid age"),
    ({"open_interest": 99}, "open interest"),
    ({"open_interest": None}, "open interest"),
    ({"open_interest": float("nan")}, "open interest"),
    ({"open_interest": float("inf")}, "open interest"),
    ({"open_interest": 99.0}, "open interest"),
    ({"open_interest": True}, "open interest"),
    ({"error_codes": frozenset({354})}, "market data error"),
    ({"market_data_type": True}, "live 1"),                               # D3: bool is not 1
    ({"bid_age_s": False}, "bid age"), ({"ask_age_s": True}, "ask age"),
])
def test_leg_quote_refusals(kw, why):
    with pytest.raises(FenceRefused, match=why):
        op.check_leg_quote(leg(LONG, "2.40", "2.50", **kw), str(LONG), epoch=EPOCH)


def test_float_oi_from_ib_async_accepted():
    op.check_leg_quote(leg(LONG, "2.40", "2.50", open_interest=500.0), str(LONG), epoch=EPOCH)


def test_leg_spread_and_cross():
    with pytest.raises(FenceRefused, match="spread over"):
        op.check_leg_quote(leg(LONG, "2.00", "2.50"), str(LONG), epoch=EPOCH)
    with pytest.raises(FenceRefused, match="crossed"):
        op.check_leg_quote(leg(LONG, "2.60", "2.50"), str(LONG), epoch=EPOCH)
    with pytest.raises(FenceRefused, match="no quote"):
        op.check_leg_quote(leg(SHORT, "2.40", "2.50"), str(LONG), epoch=EPOCH)


def test_one_sided_short_leg_blocks_the_limit():
    t = op.validate_ticket(ticket())
    with pytest.raises(FenceRefused, match=f"leg {SHORT}"):
        op.probe_limit(t, leg(LONG, "2.40", "2.50"), leg(SHORT, "0.80", "0.90", ask_size=D(0)), epoch=EPOCH)


def test_spot_quote_and_move():
    s = op.SpotQuote(UND, D("479.90"), D("480.10"), D(5), D(5), 1.0, 2.0, 1, True, EPOCH)
    assert op.check_spot_quote(s, str(UND), epoch=EPOCH) == D("480.00")
    for bad in (replace(s, market_data_type=True), replace(s, bid_age_s=False), replace(s, con_id=True),
                replace(s, ask_size=D(0)), replace(s, market_data_type=2), replace(s, ask_age_s=31.0),
                replace(s, epoch="old"), replace(s, initial_cache_cleared=False)):
        with pytest.raises(FenceRefused):
            op.check_spot_quote(bad, str(UND), epoch=EPOCH)
    op.check_spot_move(D(480), D("484.80"))
    with pytest.raises(FenceRefused, match="moved"):
        op.check_spot_move(D(480), D("484.81"))
    with pytest.raises(FenceRefused, match="unknown"):
        op.check_spot_move(D(480), None)


# ------------------------------------------------------------------ consume
def test_apply_debits_f6_and_goes_pending_send():
    f, lane = consumed()
    assert lane["status"] == "pending_send" and lane["ticket"] is None and lane["record"]["ref"] == REF
    assert f["day_usd"] == D("194.3852") and f["cum_usd"] == D("194.3852") and f["day"] == "2026-12-08"


@pytest.mark.parametrize(("kw", "why"), [
    ({"limit": D("1.86")}, "limit"),
    ({"limit": D("NaN")}, "limit"),
    ({"limit": D("1.795"), "cost": D("194.3852")}, "limit"),            # D4: whole cents only
    ({"at": datetime(2026, 12, 8, 20, 0, tzinfo=timezone.utc)}, "session"),   # 15:00 ET
    ({"cost": D("194.38")}, "all-in"),                 # below limit x 100 + reserve
    ({"cost": D("200.01"), "limit": D("1.85")}, "all-in"),
    ({"guaranteed": False}, "guaranteed"),
    ({"leg_exchanges": ("SMART", "CBOE")}, "exchange"),
    ({"long_con_id": 999}, "long conId"),
    ({"outside_rth": None}, "outsideRth"),
    ({"at": datetime(2026, 12, 8, 14, 40, tzinfo=timezone.utc)}, "session"),     # 9:40 ET < open + 15
    ({"at": datetime(2026, 12, 8, 19, 0, tzinfo=timezone.utc)}, "not_after"),
    ({"ny_day": date(2026, 12, 9)}, "session day"),
])
def test_check_ticket_refusals(kw, why):
    with pytest.raises(FenceRefused, match=why):
        op.apply(fence(), armed(), order(**kw), ticket_rev=1)


def test_apply_stage_rev_ref_and_one_shot():
    with pytest.raises(FenceRefused, match="effective stage"):
        op.apply(fence(stage=1), armed(), order(), ticket_rev=1)
    with pytest.raises(FenceRefused, match="revision"):
        op.apply(fence(), armed(), order(), ticket_rev=0)
    with pytest.raises(FenceRefused, match="revision"):
        op.apply(fence(), armed(), order(), ticket_rev=True)
    with pytest.raises(FenceRefused, match="ref"):
        op.apply(fence(), armed(), order(ref="sa-oprobe-XYZ"), ticket_rev=1)
    with pytest.raises(FenceRefused, match="no stored|none stored"):
        op.apply(fence(), op.fresh_state(), order(), ticket_rev=0)
    _, lane = consumed()
    with pytest.raises(FenceRefused, match="never re-armed"):
        op.apply(fence(), dict(lane, ticket=op.validate_ticket(ticket())), order(), ticket_rev=1)


def test_apply_respects_day_and_cumulative_caps():
    with pytest.raises(FenceRefused, match="day cap"):
        op.apply(dict(fence(), day="2026-12-08", day_usd=D(2900)), armed(), order(), ticket_rev=1)
    with pytest.raises(FenceRefused, match="cumulative"):
        op.apply(dict(fence(), cum_usd=D(5900)), armed(), order(), ticket_rev=1)
    with pytest.raises(FenceRefused, match="backwards"):
        op.apply(dict(fence(), day="2026-12-09"), armed(), order(), ticket_rev=1)


# ------------------------------------------------------------------ lane states (O2 / X3)
def test_crash_after_commit_holds_and_never_replaces():
    _, lane = consumed()
    held = op.on_load(lane)
    assert held["status"] == "hold" and not op.stage_change_allowed(held)
    with pytest.raises(ValueError, match="never be used"):
        op.operator_action(held, approve=ticket())
    with pytest.raises(ValueError):
        op.transition(held, "not_sent_recheck_failed", ref=REF)


def test_one_replacement_only_from_not_sent():
    _, lane = consumed()
    ns = op.transition(lane, "not_sent_recheck_failed", ref=REF)
    assert ns["history"][-1]["outcome"] == "not_sent_recheck_failed"
    re1 = op.operator_action(ns, approve=ticket())
    assert re1["status"] == "idle" and re1["replaces_used"] == 1 and re1["ticket_rev"] == 2
    f, lane2 = op.apply(fence(), re1, order(ref="sa-oprobe-ba9876543210"), ticket_rev=2)
    ns2 = op.transition(lane2, "not_sent_recheck_failed", ref="sa-oprobe-ba9876543210")
    with pytest.raises(ValueError, match="already used"):
        op.operator_action(ns2, approve=ticket())


def test_audited_clear_needs_every_read_none_and_never_rearms():
    _, lane = consumed()
    held = op.on_load(lane)
    proof = {"by": "josh", "at": "2026-12-08T17:00:00+00:00", "open_orders": "none", "completed_orders": "none",
             "executions": "none", "positions": "none"}
    with pytest.raises(ValueError, match="'none'"):
        op.operator_action(held, clear_no_send=dict(proof, executions="1 fill"))
    for at in ("yesterday", "2026-12-08T17:00:00", "2026-12-08T12:00:00-05:00"):
        with pytest.raises(ValueError, match="UTC ISO"):
            op.operator_action(held, clear_no_send=dict(proof, at=at))
    with pytest.raises(ValueError, match="'none'"):
        op.operator_action(held, clear_no_send={k: v for k, v in proof.items() if k != "positions"})
    cleared = op.operator_action(held, clear_no_send=proof)
    assert cleared["status"] == "cleared_no_send" and cleared["history"][-1]["executions"] == "none"
    with pytest.raises(ValueError):
        op.operator_action(cleared, approve=ticket())
    with pytest.raises(ValueError, match="only a held"):
        op.operator_action(op.transition(_bound(lane), "sent", ref=REF), clear_no_send=proof)
    with pytest.raises(ValueError, match="only a held"):
        op.operator_action(lane, clear_no_send=proof)            # pending_send may be in flight


def test_perm_id_binds_once():
    _, lane = consumed()
    sent = op.transition(_bound(lane), "sent", ref=REF, perm_id=42)
    assert sent["perm_id"] == 42 and op.load(op.dump(sent)) == sent
    assert op.transition(sent, "open", ref=REF, perm_id=42)["perm_id"] == 42
    with pytest.raises(ValueError, match="different"):
        op.transition(sent, "open", ref=REF, perm_id=43)
    with pytest.raises(ValueError, match="positive int"):
        op.transition(lane, "not_sent_recheck_failed", ref=REF, perm_id=42)
    with pytest.raises(ValueError, match="positive int"):
        op.transition(_bound(lane), "sent", ref=REF, perm_id=True)
    with pytest.raises(ValueError, match="inconsistent"):
        op.load(op.dump(dict(lane, perm_id=42)))                  # pending_send never has one


def test_transitions_and_stage_change():
    _, lane = consumed()
    sent = op.transition(_bound(lane), "sent", ref=REF)
    opened = op.transition(sent, "open", ref=REF)
    assert op.transition(opened, "closed", ref=REF)["status"] == "closed"
    with pytest.raises(ValueError, match="not allowed"):
        op.transition(opened, "not_sent_recheck_failed", ref=REF)
    with pytest.raises(ValueError, match="no option probe record"):
        op.transition(sent, "open", ref="sa-oprobe-ffffffffffff")
    a = armed()
    assert op.on_stage_change(a)["ticket"] is None and op.on_stage_change(a)["ticket_rev"] == 2
    assert op.operator_action(a, revoke=True)["ticket"] is None


def test_dump_load_roundtrip_and_malformed():
    _, lane = consumed()
    assert op.load(op.dump(lane)) == lane
    assert op.load(None) == op.fresh_state()
    for bad in ('{"x": 1}', op.dump(dict(lane, status="weird")), op.dump(dict(lane, replaces_used=2)),
                op.dump(dict(lane, status="idle"))):
        with pytest.raises(ValueError):
            op.load(bad)


# ------------------------------------------------------------------ M9 / close (B1 / B2 / X1)
HELD = {LONG: D(1), SHORT: D(-1)}


def opened():
    _, lane = consumed()
    return op.transition(op.transition(_bound(lane), "sent", ref=REF), "open", ref=REF)


def test_positions_match_exact_only():
    lane = opened()
    assert op.positions_match(lane, HELD, days_left=5, underlying_unexplained=D(0))
    assert not op.positions_match(lane, {}, days_left=5, underlying_unexplained=D(0))      # D1: open + {} mismatch
    sent = op.transition(_bound(consumed()[1]), "sent", ref=REF)
    assert op.positions_match(sent, {}, days_left=5, underlying_unexplained=D(0))
    assert not op.positions_match(sent, HELD, days_left=5, underlying_unexplained=D(0))
    pending = consumed()[1]
    assert not op.positions_match(pending, {}, days_left=5, underlying_unexplained=D(0))   # D1
    assert op.m9_lane_freeze_reason(pending) and op.m9_lane_freeze_reason(op.on_load(pending))
    assert op.m9_lane_freeze_reason(sent) is None
    for junk in ({LONG: D("NaN")}, {LONG: True}, {LONG: "x"}):
        assert not op.positions_match(sent, junk, days_left=5, underlying_unexplained=D(0))
    assert not op.positions_match(sent, {}, days_left=5, underlying_unexplained=D("NaN"))
    assert not op.positions_match(lane, {LONG: D(1)}, days_left=5, underlying_unexplained=D(0))              # broken leg
    assert not op.positions_match(lane, {SHORT: D(-1)}, days_left=5, underlying_unexplained=D(0))            # assigned long?
    assert not op.positions_match(lane, {LONG: D(2), SHORT: D(-1)}, days_left=5, underlying_unexplained=D(0))
    assert not op.positions_match(lane, HELD, days_left=1, underlying_unexplained=D(0))                      # X1: M9 freeze
    assert not op.positions_match(lane, HELD, days_left=None, underlying_unexplained=D(0))
    held = op.on_load(consumed()[1])
    assert not op.positions_match(held, {}, days_left=5, underlying_unexplained=D(0))   # X3: hold never exempt
    assert not op.positions_match(lane, HELD, days_left=5, underlying_unexplained=D(-100))   # assignment
    assert not op.positions_match(lane, HELD, days_left=5, underlying_unexplained=None)
    assert not op.positions_match(op.fresh_state(), {}, days_left=5, underlying_unexplained=D(0))


def close_order(**kw):
    o = dict(bag_action="BUY", legs=((LONG, "SELL", D(1), 2), (SHORT, "BUY", D(1), 2)), limit=D("-0.50"), qty=D(1),
             tif="DAY", outside_rth=False, smart_routing=[], symbol="SMH", sec_type="BAG", exchange="SMART",
             order_type="LMT", leg_exchanges=("SMART", "SMART"), held=HELD)
    o.update(kw)
    return o


def test_close_order_shape_b1():
    lane = opened()
    assert op.is_probe_close_order(lane, **close_order())
    assert op.is_probe_close_order(lane, **close_order(limit=D(0)))
    for kw in ({"bag_action": "SELL"}, {"limit": D("0.01")}, {"limit": None}, {"qty": D(2)},
               {"tif": "GTC"}, {"outside_rth": None},
               {"legs": ((LONG, "BUY", D(1), 2), (SHORT, "SELL", D(1), 2))},     # that is an OPEN
               {"legs": ((LONG, "SELL", D(1), 0), (SHORT, "BUY", D(1), 2))},     # openClose not 2
               {"legs": ((LONG, "SELL", D(1), 2),)}, {"held": {LONG: D(1)}},
               {"smart_routing": [("NonGuaranteed", "1")]}, {"smart_routing": None},
               {"sec_type": "OPT"}, {"symbol": "NVDA"}, {"exchange": "CBOE"}, {"order_type": "MKT"},
               {"leg_exchanges": ("SMART", "CBOE")},
               {"bag_action": "SELL", "legs": ((LONG, "BUY", D(1), 2), (SHORT, "SELL", D(1), 2)),
                "limit": D("0.50")}):
        assert not op.is_probe_close_order(lane, **close_order(**kw)), kw
    assert not op.is_probe_close_order(consumed()[1], **close_order())          # not open yet


WO = dict(tif="DAY", outside_rth=False, smart_routing=(), symbol="SMH", sec_type="BAG", exchange="SMART",
          order_type="LMT", leg_exchanges=("SMART", "SMART"))


def test_working_match_b2():
    lane = opened()
    close = op.WorkingOption("sa-opt-close-1", 55, "BUY", ((LONG, "SELL", D(1), 2), (SHORT, "BUY", D(1), 2)), D(0), D(1),
                             **WO)
    assert op.working_match(lane, [], HELD)
    assert op.working_match(lane, [close], HELD, close_refs=frozenset({"sa-opt-close-1"}))
    assert not op.working_match(lane, [close], HELD)                         # unrecorded close
    assert not op.working_match(lane, [close, close], HELD, close_refs=frozenset({"sa-opt-close-1"}))
    sent = op.transition(_bound(consumed()[1]), "sent", ref=REF)
    open_bag = op.WorkingOption(REF, 42, "BUY", ((LONG, "BUY", D(1), 0), (SHORT, "SELL", D(1), 0)), D("1.80"), D(1),
                                **WO)
    assert op.working_match(sent, [open_bag], {})                             # permId not bound yet
    bound = op.transition(_bound(consumed()[1]), "sent", ref=REF, perm_id=42)
    assert op.working_match(bound, [open_bag], {})
    assert not op.working_match(bound, [replace(open_bag, perm_id=43)], {})   # reused ref, other permId
    assert not op.working_match(sent, [open_bag], {LONG: D(1)})              # partial fill
    assert not op.working_match(sent, [replace(open_bag, qty=D(2))], {})
    assert not op.working_match(sent, [replace(open_bag, exchange="CBOE")], {})
    assert not op.working_match(op.on_load(consumed()[1]), [], {})            # hold never exempt
    assert not op.working_match(consumed()[1], [open_bag], {})               # D1: pending_send freezes
    for kw in ({"limit": D("4.95")}, {"limit": D("1.815")}, {"limit": D("NaN")}, {"limit": None}, {"tif": "GTC"},
               {"outside_rth": True}, {"smart_routing": (("NonGuaranteed", "1"),)}, {"leg_exchanges": ("SMART",)},
               {"legs": ((LONG, "BUY", D(1), 2), (SHORT, "SELL", D(1), 0))},
               {"legs": ((LONG, "BUY", D(1), True), (SHORT, "SELL", D(1), 0))}):
        assert not op.working_match(sent, [replace(open_bag, **kw)], {}), kw   # D2
    assert not op.working_match(sent, [open_bag], {LONG: "junk"})        # D3


def test_exits_b4():
    e = op.probe_exits(D("1.60"), D(5))
    assert e.target_value == D("3.30") and e.stop_value == D("0.80") and e.time_exit_sessions == 2
    for bad in ((D(0), D(5)), (D(5), D(5)), (D("NaN"), D(5))):
        with pytest.raises(ValueError):
            op.probe_exits(*bad)
