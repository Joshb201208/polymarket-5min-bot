"""Options permission seam over FakeIbkr: the attested level grants, the what-if preview and
real rejections only deny, ambiguity grants nothing (synthetic)."""

from __future__ import annotations

import asyncio

import pytest

from stock_agent.broker import BrokerError
from tests.test_ibkr_options_exec import CLOSE_CREDIT, OPEN_CREDIT, body, world  # noqa: F401
from tests._preview_seam import previews_reenabled  # noqa: F401

FP, EPOCH = "0123456789ab", "ep-000000000001"


def run(c):
    return asyncio.run(c)


@pytest.fixture
def seam(world):  # noqa: F811
    gw, ib, opts = world
    alerts = []
    level = {"v": 3}
    opts.account_fp = lambda: FP
    opts.epoch_id = lambda: EPOCH
    opts.attested_level = lambda epoch, fp: level["v"] if (epoch, fp) == (EPOCH, FP) else None
    opts.on_permission_dark = lambda fam, title, text: alerts.append((fam, title))
    opts.what_if_timeout_s = 0.05
    ib.errorEvent += opts.on_ib_error
    return gw, ib, opts, alerts, level


@pytest.mark.usefixtures("previews_reenabled")   # previews are off in this release; mechanics only
def test_attested_level_grants_and_preview_never_transmits(seam):
    gw, ib, opts, alerts, _ = seam
    st = run(opts.option_open_permission("credit_vertical", minimum_level=3, body=body(OPEN_CREDIT, -1.05, "sa-p1")))
    assert st == "permitted" and not gw.orders and gw.what_if_requests[-1]["whatIf"] is True
    assert run(opts.option_open_permission("credit_vertical", minimum_level=3)) == "permitted"
    assert not alerts


def test_unbound_or_unknown_attestation_is_pending(seam):
    gw, ib, opts, alerts, level = seam
    level["v"] = None
    assert run(opts.option_open_permission("credit_vertical", minimum_level=3)) == "pending"
    level["v"] = 3
    opts.epoch_id = lambda: None
    assert run(opts.option_open_permission("credit_vertical", minimum_level=3)) == "pending"


def test_level_below_minimum_is_denied_without_latching(seam):
    gw, ib, opts, alerts, level = seam
    level["v"] = 2
    assert run(opts.option_open_permission("credit_vertical", minimum_level=3)) == "denied"
    assert opts.option_permission_state() == {} and not alerts


@pytest.mark.usefixtures("previews_reenabled")   # previews are off in this release; mechanics only
def test_preview_permission_refusal_latches_dark_with_one_alert(seam):
    gw, ib, opts, alerts, _ = seam
    gw.behaviour.options_level = 2  # the account really lacks level 3
    b = body(OPEN_CREDIT, -1.05, "sa-p2")
    assert run(opts.option_open_permission("credit_vertical", minimum_level=3, body=b)) == "denied"
    assert run(opts.option_open_permission("credit_vertical", minimum_level=3, body=b)) == "denied"
    assert list(opts.option_permission_state()) == ["credit_vertical"]
    assert alerts == [("credit_vertical", "IBKR options permission needed: credit_vertical")]
    with pytest.raises(BrokerError) as e:  # the adapter refuses the open too
        run(opts.submit_raw_order(b))
    assert e.value.kind == "guard" and not gw.orders


@pytest.mark.parametrize("fault", ["error", "timeout"])
def test_ambiguous_preview_grants_nothing_and_latches_nothing(seam, fault):
    gw, ib, opts, alerts, _ = seam
    fam, _need = gw.option_strategy(*_built(opts, OPEN_CREDIT))
    gw.behaviour.what_if_fault = {fam: fault}
    st = run(opts.option_open_permission("credit_vertical", minimum_level=3, body=body(OPEN_CREDIT, -1.05, "sa-p3")))
    assert st == "pending" and opts.option_permission_state() == {} and not alerts


def test_real_rejection_on_a_ladder_rung_flips_its_family_dark(seam):
    gw, ib, opts, alerts, _ = seam
    assert run(opts.option_open_permission("credit_vertical", minimum_level=3)) == "permitted"
    opts.register_option_family("sa-ladder", "credit_vertical")
    gw.behaviour.options_level = 2  # permission withdrawn after the preview
    try:
        run(opts.submit_raw_order(body(OPEN_CREDIT, -1.05, "sa-ladder-1")))
    except BrokerError:
        pass
    gw.pump()
    assert "credit_vertical" in opts.option_permission_state()
    assert alerts == [("credit_vertical", "IBKR options permission needed: credit_vertical")]


def _built(opts, legs):
    from stock_agent.ibkr.combos import build_option_order

    return run(build_option_order(opts.ib, opts.cache, body(legs, -1.05, "sa-x"), account=opts.account))


def test_client_seam_is_pending_until_the_book_epoch_is_bound(tmp_path, world):  # noqa: F811
    from types import SimpleNamespace

    from stock_agent.broker_factory import make_broker
    from tests.fakes.ibkr import FakeIbkr
    from tests.test_ibkr_options_exec import ACCT

    gw, ib, _ = world
    cfg = SimpleNamespace(BROKER="ibkr", DATA_DIR=str(tmp_path / "d"))
    b = make_broker(cfg, environ={"BROKER": "ibkr", "IBKR_ACCOUNT": ACCT, "IBKR_ALLOW_LIVE": "true"}, ib=FakeIbkr(gw))
    assert b.capabilities.option_permission_probe is True
    assert run(b.option_open_permission("credit_vertical", minimum_level=3)) == "pending"
    assert b.option_permission_state() == {}


@pytest.mark.usefixtures("previews_reenabled")   # previews are off in this release; mechanics only
def test_ambiguous_preview_backs_off_until_the_next_session_day(seam):
    gw, ib, opts, alerts, _ = seam
    fam, _need = gw.option_strategy(*_built(opts, OPEN_CREDIT))
    gw.behaviour.what_if_fault = {fam: "error"}
    b = body(OPEN_CREDIT, -1.05, "sa-p4")
    assert run(opts.option_open_permission("credit_vertical", minimum_level=3, body=b)) == "pending"
    n = len(gw.what_if_requests)
    gw.behaviour.what_if_fault = {}
    assert run(opts.option_open_permission("credit_vertical", minimum_level=3, body=b)) == "pending"
    assert len(gw.what_if_requests) == n  # no second preview the same day
    opts.clock.__self__.advance(days=1)  # the SimClock behind opts.clock
    assert run(opts.option_open_permission("credit_vertical", minimum_level=3, body=b)) == "permitted"


def test_a_family_that_turns_dark_during_the_build_is_not_sent(seam, monkeypatch):
    gw, ib, opts, alerts, _ = seam
    opts.register_option_family("sa-late", "credit_vertical")
    import stock_agent.ibkr.options_exec_ibkr as mod

    real = mod.build_option_order

    async def build_then_reject(*a, **k):
        out = await real(*a, **k)
        opts.latch_dark("credit_vertical", code=201, reason="trading permissions")
        return out

    monkeypatch.setattr(mod, "build_option_order", build_then_reject)
    with pytest.raises(BrokerError) as e:
        run(opts.submit_raw_order(body(OPEN_CREDIT, -1.05, "sa-late-1")))
    assert e.value.kind == "guard" and not gw.orders and opts.store.lookup("sa-late-1") is None


def test_a_cancelled_preview_also_backs_off_for_the_session_day(seam):
    gw, ib, opts, alerts, _ = seam
    fam, _need = gw.option_strategy(*_built(opts, OPEN_CREDIT))
    gw.behaviour.what_if_fault = {fam: "timeout"}
    opts.what_if_timeout_s = 30
    b = body(OPEN_CREDIT, -1.05, "sa-p5")

    async def bounded():
        try:
            await asyncio.wait_for(opts.option_open_permission("credit_vertical", minimum_level=3, body=b), 0.05)
        except TimeoutError:
            pass
        n = len(gw.what_if_requests)
        assert await opts.option_open_permission("credit_vertical", minimum_level=3, body=b) == "pending"
        assert len(gw.what_if_requests) == n

    run(bounded())
