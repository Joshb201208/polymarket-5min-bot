"""Stage 2 fast path, item 1: the launch envelope (Risk ruling 133b1567, ramp addendum e4f32657).

Synthetic fixtures only."""

from __future__ import annotations

import dataclasses
from decimal import Decimal

import pytest

from stock_agent.ibkr import entry_fence
from stock_agent.ibkr import stage2_envelope as s2e
from stock_agent.ibkr.entry_fence import FenceRefused
from tests.test_ibkr_entry_fence import DAY1, DAY2, _fo
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture

D = Decimal
FP = "hmac-sha256:" + "ab" * 32       # synthetic keyed fingerprint shape


def _b(e, *, mode="live", regime="margin_no_borrow", port=4001, fp=FP, epoch="epoch-1"):
    """``e`` bound to a synthetic identity (a stored envelope must be bound)."""
    return s2e.bind(e, account_mode=mode, account_regime=regime, endpoint_port=port, account_fp=fp, epoch_id=epoch)


def _prod_state(**kw):
    prod = getattr(entry_fence.fresh_state, "production", entry_fence.fresh_state)
    return {**prod(), **kw}


def test_the_steps_pin_risks_numbers():
    one, two, three = s2e.STEPS[1], s2e.STEPS[2], s2e.STEPS[3]
    assert (one.max_order_usd, one.max_day_usd, one.max_gross_pct, one.max_gross_usd, one.max_symbols,
            one.loss_pct, one.loss_usd, one.first_entry_usd) == (D(1250), D(5000), D("0.50"), D(5000), 4,
                                                                 D("0.02"), D(200), D(500))
    assert (two.max_order_usd, two.max_day_usd, two.max_gross_pct, two.max_gross_usd, two.max_symbols,
            two.loss_pct, two.loss_usd) == (D(2000), D(6000), D("0.80"), D(8000), 6, D("0.025"), D(250))
    assert (three.max_order_usd, three.max_day_usd, three.max_gross_pct, three.max_gross_usd, three.max_symbols,
            three.loss_pct, three.loss_usd) == (D(2500), D(8000), D("0.90"), D(9000), 8, D("0.03"), D(300))
    for e in (one, two, three):
        assert e.parent_aon is True and e.require_oca_echo is True and e.exit_margin_pct == D("0.01")
        assert s2e.validate(e) is e


@pytest.mark.parametrize("field,looser", [
    ("max_order_usd", "1250.01"), ("max_day_usd", "5001"), ("max_gross_pct", "0.51"), ("max_gross_usd", "5001"),
    ("max_symbols", 5), ("loss_pct", "0.021"), ("loss_usd", "201"), ("first_entry_usd", "501"),
    ("exit_margin_pct", "0.009"), ("parent_aon", False), ("require_oca_echo", False),
])
def test_a_looser_value_is_refused(field, looser):
    with pytest.raises(ValueError):
        s2e.for_step(1, **{field: looser})
    with pytest.raises(ValueError):
        s2e.from_dict(dict(s2e.to_dict(_b(s2e.STEPS[1])), **{field: looser if not isinstance(looser, str) else looser}))


def test_lower_values_are_accepted_and_round_trip():
    e = _b(s2e.for_step(2, max_order_usd="1000", max_symbols="3", exit_margin_pct="0.02"))
    assert e.step == 2 and e.max_order_usd == D(1000) and e.max_symbols == 3 and e.exit_margin_pct == D("0.02")
    assert s2e.from_dict(s2e.to_dict(e)) == e
    assert s2e.digest(s2e.to_dict(e)) == s2e.digest(s2e.to_dict(e)) != s2e.digest(None) == "none"


@pytest.mark.parametrize("bad", [
    None, {}, "x", {"step": 1},
    "extra", "missing", "bool_step", "float_amount", "nan", "zero", "step4",
])
def test_a_missing_or_malformed_envelope_is_refused(bad):
    good = s2e.to_dict(_b(s2e.STEPS[1]))
    raw = {"extra": dict(good, more=1), "missing": {k: v for k, v in good.items() if k != "loss_usd"},
           "bool_step": dict(good, step=True), "float_amount": dict(good, max_order_usd=1000.5),
           "nan": dict(good, max_day_usd="NaN"), "zero": dict(good, loss_usd="0"),
           "step4": dict(good, step=4)}.get(bad, bad) if isinstance(bad, str) else bad
    with pytest.raises(ValueError):
        s2e.from_dict(raw)


def test_the_fence_refuses_a_stage_2_entry_without_a_valid_envelope():
    st = _prod_state(stage=2)
    with pytest.raises(FenceRefused, match="Stage 2 envelope is not usable"):
        entry_fence.apply(st, _fo("sa-e-0", cost=100))
    looser = dict(s2e.to_dict(_b(s2e.STEPS[1])), max_order_usd="9999")
    with pytest.raises(FenceRefused, match="not usable"):
        entry_fence.apply(dict(st, envelope=looser), _fo("sa-e-1", cost=100))


def test_the_fence_uses_the_lower_of_the_state_and_envelope_caps():
    env = s2e.to_dict(_b(s2e.for_step(1, max_day_usd="2000")))
    st = _prod_state(stage=2, envelope=env)
    assert st["per_order_cap"] == D(1500) and st["day_cap"] == D(3000)
    with pytest.raises(FenceRefused, match="per-order cap of 1250"):
        entry_fence.apply(st, _fo("sa-e-2", cost=D("1250.01")))
    st = entry_fence.apply(st, _fo("sa-e-3", cost=1250, day=DAY1))
    with pytest.raises(FenceRefused, match="day cap"):
        entry_fence.apply(st, _fo("sa-e-4", cost=751, day=DAY1))      # 2001 > min(3000, 2000)
    st = entry_fence.apply(st, _fo("sa-e-5", cost=750, day=DAY1))
    st = entry_fence.apply(st, _fo("sa-e-6", cost=1250, day=DAY2))    # the next NY day
    assert st["day_usd"] == D(1250) and st["cum_usd"] == D(3250)


def test_stage_2_needs_a_valid_envelope_and_a_looser_one_is_never_stored(monkeypatch):
    monkeypatch.setattr(entry_fence, "STAGE_CAP", 2)
    st = _prod_state()
    with pytest.raises(ValueError, match="needs a valid Stage 2 envelope"):
        entry_fence.operator_action(st, set_stage=2)
    with pytest.raises(ValueError, match="looser"):
        entry_fence.operator_action(st, envelope=dict(s2e.to_dict(_b(s2e.STEPS[1])), loss_usd="250"))
    with pytest.raises(ValueError, match="not bound"):                 # an unbound envelope is never stored
        entry_fence.operator_action(st, envelope=s2e.to_dict(s2e.STEPS[1]))
    st = entry_fence.operator_action(st, envelope=s2e.to_dict(_b(s2e.STEPS[1])))
    st = entry_fence.operator_action(st, set_stage=2)
    assert st["stage"] == 2 and s2e.from_dict(st["envelope"]) == _b(s2e.STEPS[1])
    assert entry_fence.load(entry_fence.dump(st))["envelope"] == st["envelope"]
    bad = entry_fence.dump(dict(st, envelope=dict(st["envelope"], max_symbols=9)))
    with pytest.raises(ValueError):
        entry_fence.load(bad)


def test_state_written_before_the_envelope_loads_with_none():
    st = _prod_state()
    old = {k: v for k, v in st.items() if k != "envelope"}
    assert entry_fence.load(entry_fence.dump(old))["envelope"] is None


def test_stage2_enabled_needs_stage_2_and_a_valid_envelope(tmp_path, monkeypatch):
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    from tests.test_ibkr_equity import make
    from tests.ibkr_mode_pin_shim import bound_test_envelope
    from tests.test_ibkr_entry_fence import AT

    monkeypatch.setattr(entry_fence, "STAGE_CAP", 2)
    _ib, c = make()
    c.orders = SqliteOrderStore(tmp_path / "o.sqlite3")
    c.settings = dataclasses.replace(c.settings, entry_stage=2)
    c.orders.fence_operator(by="operator", at=AT, set_stage=2)       # the suite state carries step 1
    assert c._stage() == 2 and c.stage2_enabled() and c.stage2_envelope() == bound_test_envelope()
    c.settings = dataclasses.replace(c.settings, entry_stage=1)
    assert not c.stage2_enabled()
    c.settings = dataclasses.replace(c.settings, entry_stage=2)
    monkeypatch.setattr(c.orders, "fence_state", lambda: dict(_prod_state(stage=2)))
    assert c.stage2_envelope() is None and not c.stage2_enabled()
