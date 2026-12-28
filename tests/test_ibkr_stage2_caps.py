"""Stage 2 items 5 and 6: sizing caps as configuration, exposure incl. working/unknown."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from stock_agent.config import Settings
from stock_agent.ibkr import stage2_caps as s2
from stock_agent.ibkr.entry_fence import STAGE_CAP, FenceRefused

D = Decimal


def _scheds(pos=s2.DEFAULT_POSITION_CAPS, inv=s2.DEFAULT_INVESTED_CAPS):
    return (s2.parse_schedule(pos, s2.POSITION_CEILING_USD, "position"),
            s2.parse_schedule(inv, s2.INVESTED_CEILING_USD, "invested"))


def test_defaults_are_risks_numbers_and_match_the_settings_defaults():
    pos, inv = _scheds()
    assert [s2.caps_for(i, pos, inv) for i in range(1, 6)] == [
        (D(1000), D(3000)), (D(1000), D(3000)), (D(1250), D(4000)), (D(1250), D(4000)), (D(1250), D(4000))]
    f = Settings.model_fields
    assert f["IBKR_S2_POSITION_CAPS_USD"].default == s2.DEFAULT_POSITION_CAPS
    assert f["IBKR_S2_INVESTED_CAPS_USD"].default == s2.DEFAULT_INVESTED_CAPS


def test_the_release_caps_the_stage_at_2_stage_3_stays_unreachable():
    from stock_agent.ibkr import entry_fence
    assert STAGE_CAP == 2 and entry_fence.fresh_state.production_cap == 2


def test_a_day_beyond_the_schedule_refuses():
    pos, inv = _scheds()
    with pytest.raises(FenceRefused, match="beyond the configured cap schedule"):
        s2.caps_for(6, pos, inv)
    for bad in (0, -1, True, None, 1.0):
        with pytest.raises(FenceRefused, match="trading day is unknown"):
            s2.caps_for(bad, pos, inv)


@pytest.mark.parametrize("raw", ["", "  ", "1000,", "abc", "0", "-5", "NaN", "Infinity", "1250.01",
                                 ",".join(["100"] * 21)])
def test_a_bad_or_raised_position_schedule_is_refused(raw):
    with pytest.raises(ValueError):
        s2.parse_schedule(raw, s2.POSITION_CEILING_USD, "position")


def test_configuration_can_lower_but_not_raise():
    assert s2.parse_schedule("500,800", s2.POSITION_CEILING_USD, "p") == (D(500), D(800))
    with pytest.raises(ValueError):
        s2.parse_schedule("3000,4001", s2.INVESTED_CEILING_USD, "i")


def test_trading_day_index_counts_ny_sessions_only():
    # Fri 4 Dec 2026, Mon 7 Dec, Tue 8 Dec: three sessions (the weekend does not count)
    assert s2.trading_day_index(date(2026, 12, 4), date(2026, 12, 4)) == 1
    assert s2.trading_day_index(date(2026, 12, 4), date(2026, 12, 8)) == 3
    with pytest.raises(ValueError, match="before"):
        s2.trading_day_index(date(2026, 12, 8), date(2026, 12, 7))
    with pytest.raises(ValueError, match="not a New York trading day"):
        s2.trading_day_index(date(2026, 12, 4), date(2026, 12, 5))     # Saturday


def test_exposure_counts_held_working_and_unknown_and_unknown_amount_is_none():
    per, total = s2.exposure({"AAA": D(400)}, [("AAA", D(100)), ("BBB", D(250))], [("CCC", "50")])
    assert per == {"AAA": D(500), "BBB": D(250), "CCC": D(50)} and total == D(800)
    for bad in (None, "x", D("NaN"), D(-1), True):
        assert s2.exposure({"AAA": D(1)}, [], [("BBB", bad)]) is None
    assert s2.exposure({"": D(1)}, [], []) is None


def test_check_refuses_over_either_cap_and_on_unknowns():
    exp = s2.exposure({"AAA": D(900)}, [("BBB", D(1500))], [("CCC", D(500))])
    s2.check("AAA", D(100), exp, D(1000), D(3000))                       # exactly at both caps
    with pytest.raises(FenceRefused, match="per-position cap"):
        s2.check("AAA", D("100.01"), exp, D(1000), D(3100))
    with pytest.raises(FenceRefused, match="total invested"):
        s2.check("DDD", D(101), exp, D(1000), D(3000))                   # working + unknown count
    with pytest.raises(FenceRefused, match="exposure is unknown"):
        s2.check("AAA", D(1), None, D(1000), D(3000))
    for bad in (None, 0, D("NaN"), -1):
        with pytest.raises(FenceRefused, match="no bounded all-in cost"):
            s2.check("AAA", bad, exp, D(1000), D(3000))
