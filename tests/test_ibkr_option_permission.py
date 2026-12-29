"""IBKR options-permission seam over FakeIbkr (lead ruling, amended).

Primary proof is the operator-attested options level, bound to the pinned account fingerprint
and epoch. The what-if preview is negative-only: a permission refusal there or on a real order
turns the family dark with one alert; ambiguity grants nothing. Exits are never gated.
IBKR strategy chart: https://www.interactivebrokers.com/lib/cstools/faq/content/1421263358
Error codes: https://interactivebrokers.github.io/tws-api/message_codes.html
ASSUMPTIONS PERM-1, PERM-2, FK-14. Synthetic account ids, round prices. Skips until the seam
(broker_execution) and the attested-level setting (security_config) are on the branch.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime

import pytest

from stock_agent.broker import BrokerError
from tests.fakes import ET
from tests.fakes.ibkr import FakeGateway, FakeIbkr, client_kwargs, write_gateway_marker
from tests._preview_seam import previews_reenabled  # noqa: F401

pytestmark = pytest.mark.world_start(datetime(2026, 11, 23, 10, 0, tzinfo=ET))

# lead 29 Dec 2026 (A): live runs no options, so the option seam runs in paper scope (DU,
# 127.0.0.1:4002, the strict paper marker, regime cash)
ACCOUNT = "DU0000001"
EPOCH = "ep-000000000001"
EXP = date(2026, 12, 18)
SYM = {(k, r): f"AAA261218{r}000{k}000" for k in (45, 50, 55) for r in ("C", "P")}
DEBIT, CREDIT = "debit_vertical", "credit_vertical"     # desk family names; desk owns min levels


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def gw(world):
    g = FakeGateway(world.clock, account=ACCOUNT, cash=10_000.0)
    g.add_stock("AAA")
    g.price(g.stock("AAA"), 49.99, 50.01)
    for (k, r) in SYM:
        c = g.add_option("AAA", EXP, k, r)
        g.price(c, 2.00 if k == 50 else 0.80, 2.10 if k == 50 else 0.90)
    return g


@pytest.fixture(autouse=True)
def _healthy_marker(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    from stock_agent.ibkr import gateway_marker

    marker = write_gateway_marker(tmp_path / "ibkr-health")
    monkeypatch.setenv("IBKR_GATEWAY_MODE_FILE", marker)
    monkeypatch.setattr(gateway_marker, "PAPER_MODE_FILE", Path(marker))
    monkeypatch.setattr(gateway_marker, "_paper_health_uid", os.geteuid)


def _attest(monkeypatch, config, level: int | None, *, account: str = ACCOUNT, epoch: str = EPOCH) -> None:
    """Operator attestation of the options level, bound to account fingerprint + epoch.
    security_config owns the setting; this is the only place that knows its shape."""
    try:
        from stock_agent.config import resolve_ibkr_options_level  # noqa: F401
    except ImportError:
        pytest.skip("resolve_ibkr_options_level is not on this branch yet (security_config_engineer)")
    try:
        from stock_agent.config import ibkr_account_fingerprint
    except ImportError:
        pytest.skip("account fingerprint helper not on this branch yet (security_config_engineer)")
    vals = {"IBKR_OPTIONS_LEVEL": "unknown", "IBKR_OPTIONS_LEVEL_ACCOUNT_FP": "", "IBKR_OPTIONS_LEVEL_EPOCH_ID": ""}
    if level is not None:
        vals = {"IBKR_OPTIONS_LEVEL": str(level), "IBKR_OPTIONS_LEVEL_ACCOUNT_FP": ibkr_account_fingerprint(account),
                "IBKR_OPTIONS_LEVEL_EPOCH_ID": epoch}
    monkeypatch.delenv("IBKR_OPTIONS_LEVEL_ATTESTATION", raising=False)
    for k, v in vals.items():
        monkeypatch.setenv(k, v)
        monkeypatch.setattr(config, k, level if (k == "IBKR_OPTIONS_LEVEL" and level is not None) else v,
                            raising=False)


def make(world, gw, monkeypatch, *, level: int | None = 3, account: str = ACCOUNT, attest_account: str = ACCOUNT):
    try:
        from stock_agent.ibkr.client import IbkrClient
        from stock_agent.ibkr.options_exec_ibkr import attach_ibkr_options
    except ImportError:
        pytest.skip("IbkrClient / IbkrOptions are not on this branch yet")
    env = {"BROKER": "ibkr", "IBKR_ACCOUNT": account, "IBKR_ALLOW_LIVE": "false", "IBKR_CLIENT_ID": "17",
           "IBKR_PORT": "4002"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    from stock_agent.config import Config

    try:
        from tests.fakes.ibkr import sync_ibkr_config
    except ImportError:
        pass
    else:
        sync_ibkr_config(monkeypatch, Config)
    _attest(monkeypatch, Config, level, account=attest_account)
    client = IbkrClient(config=Config, ib=FakeIbkr(gw), **client_kwargs(gw, Config))
    attach_ibkr_options(client)
    if not hasattr(client, "option_open_permission"):
        pytest.skip("option_open_permission seam is not on this branch yet (broker_execution_engineer)")
    alerts: list = []
    client.on_option_permission_dark = lambda family, title, body: alerts.append((family, title, body))
    run(client.get_account())                          # connect: the account fingerprint comes from the session
    client.book_epoch_id = EPOCH                        # the scheduler sets this after a bound preflight
    from tests.ibkr_fee_cert import ready_for_opens

    ready_for_opens(monkeypatch, client.options, gw)    # the desk's scan-time fee certification
    if hasattr(client.options, "what_if_timeout_s"):
        client.options.what_if_timeout_s = 0.05         # keep the ambiguous-timeout case fast
    return client, alerts


def _legs_body(kind: str, cid: str, credit: float = 1.05):
    from stock_agent.options_exec import open_legs, order_body

    if kind == CREDIT:   # sell 50P / buy 45P
        return order_body(open_legs([(SYM[(50, "P")], "sell", 1), (SYM[(45, "P")], "buy", 1)]), 1, -credit, cid,
                          expect="credit")
    return order_body(open_legs([(SYM[(45, "C")], "buy", 1), (SYM[(50, "C")], "sell", 1)]), 1, 2.00, cid,
                      expect="debit")


async def _ok(b, family, level, body=None):
    return await b.option_open_permission(family, minimum_level=level, body=body, epoch_id=EPOCH)


# ------------------------------------------------------------------ attestation is primary
def test_unknown_attestation_keeps_every_family_pending(world, gw, monkeypatch):
    b, alerts = make(world, gw, monkeypatch, level=None)

    async def go():
        for fam, lvl in ((DEBIT, 2), (CREDIT, 3), ("covered_call", 1)):
            assert await _ok(b, fam, lvl) == "pending"
        assert await _ok(b, CREDIT, 3, _legs_body(CREDIT, "sa-pp-1")) == "pending"   # preview cannot help
    run(go())
    assert gw.orders == {} and alerts == [] and b.option_permission_state(epoch_id=EPOCH) == {}


def test_attested_level_grants_by_the_ibkr_chart_and_a_preview_never_upgrades(world, gw, monkeypatch):
    b, alerts = make(world, gw, monkeypatch, level=2)
    gw.behaviour.options_level = 4                      # the real account could do more: irrelevant

    async def go():
        assert await _ok(b, DEBIT, 2) == "permitted"
        assert await _ok(b, CREDIT, 3) == "denied"
        n = len(gw.what_if_requests)
        assert await _ok(b, CREDIT, 3, _legs_body(CREDIT, "sa-pp-2")) == "denied"   # clean preview: still no
        assert len(gw.what_if_requests) >= n
    run(go())
    assert gw.orders == {} and alerts == []


@pytest.mark.usefixtures("previews_reenabled")   # previews are off in this release; mechanics only
def test_clean_preview_is_permitted_and_transmits_nothing(world, gw, monkeypatch):
    b, alerts = make(world, gw, monkeypatch, level=3)

    async def go():
        assert await _ok(b, CREDIT, 3, _legs_body(CREDIT, "sa-pp-3")) == "permitted"
    run(go())
    assert gw.what_if_requests and all(r["whatIf"] for r in gw.what_if_requests)
    assert gw.orders == {} and gw.positions == {} and alerts == []


@pytest.mark.usefixtures("previews_reenabled")   # previews are off in this release; mechanics only
# -------------------------------------------------------- negative evidence: preview refusal
def test_preview_permission_refusal_turns_the_family_dark_with_one_alert(world, gw, monkeypatch):
    b, alerts = make(world, gw, monkeypatch, level=3)
    gw.behaviour.options_level = 2                      # attestation overstated

    async def go():
        assert await _ok(b, CREDIT, 3, _legs_body(CREDIT, "sa-pp-4")) == "denied"
        assert await _ok(b, CREDIT, 3) == "denied"                                  # latched, no body
        assert await _ok(b, CREDIT, 3, _legs_body(CREDIT, "sa-pp-5")) == "denied"
        assert await _ok(b, DEBIT, 2, _legs_body(DEBIT, "sa-pp-6")) == "permitted"  # only that family
    run(go())
    st = b.option_permission_state(epoch_id=EPOCH)
    assert set(st) == {CREDIT} and st[CREDIT]["state"] == "dark" and st[CREDIT]["code"] == 201
    assert len(alerts) == 1 and alerts[0][0] == CREDIT
    assert alerts[0][1] == f"IBKR options permission needed: {CREDIT}"
    assert "Client Portal" in alerts[0][2]
    assert gw.orders == {}


@pytest.mark.usefixtures("previews_reenabled")   # previews are off in this release; mechanics only
def test_dark_latch_survives_a_restart(world, gw, monkeypatch):
    b, alerts = make(world, gw, monkeypatch, level=3)
    gw.behaviour.options_level = 2
    run(_ok(b, CREDIT, 3, _legs_body(CREDIT, "sa-pp-7")))
    gw.behaviour.options_level = 3                      # even if the account later looks fine
    b.ib.disconnect()                                   # the restarted process reuses the client id
    b2, alerts2 = make(world, gw, monkeypatch, level=3)
    assert run(_ok(b2, CREDIT, 3)) == "denied"
    assert CREDIT in b2.option_permission_state(epoch_id=EPOCH)
    assert len(alerts) == 1 and alerts2 == []           # one alert per account/epoch/family


# ----------------------------------------------------------------------- ambiguity grants nothing
@pytest.mark.parametrize("fault", ["error", "timeout"])
def test_ambiguous_preview_is_pending_and_latches_nothing(world, gw, monkeypatch, fault):
    b, alerts = make(world, gw, monkeypatch, level=3)
    gw.behaviour.what_if_fault = {CREDIT: fault}

    async def go():
        return await asyncio.wait_for(_ok(b, CREDIT, 3, _legs_body(CREDIT, "sa-pp-8")), 60)
    assert run(go()) == "pending"
    assert b.option_permission_state(epoch_id=EPOCH) == {} and alerts == [] and gw.orders == {}


def test_generic_201_without_permission_wording_is_not_a_revocation(world, gw, monkeypatch):
    b, alerts = make(world, gw, monkeypatch, level=3)
    gw.behaviour.options_level = 2
    gw.behaviour.permission_reject_text = "Order rejected - reason:Price is outside the allowed band"
    assert run(_ok(b, CREDIT, 3, _legs_body(CREDIT, "sa-pp-9"))) == "pending"
    assert b.option_permission_state(epoch_id=EPOCH) == {} and alerts == []


# ----------------------------------------------------------------- real-order revocation
def _cleared_then_submitted(world, gw, b, cid):
    async def go():
        body = _legs_body(CREDIT, cid)
        assert await _ok(b, CREDIT, 3, body) == "permitted"
        gw.behaviour.options_level = 2                  # permission removed after the preview
        with pytest.raises(BrokerError):
            o = await b.submit_raw_order(body)
            await asyncio.sleep(0)
            gw.pump()
            done = await b.wait_terminal(o.id, timeout_s=60)
            if done.status in ("rejected", "canceled", "cancelled"):
                raise BrokerError("rejected")          # either shape is fine; the latch is the point
    run(go())


@pytest.mark.usefixtures("previews_reenabled")   # previews are off in this release; mechanics only
def test_real_order_permission_rejection_turns_the_family_dark(world, gw, monkeypatch):
    b, alerts = make(world, gw, monkeypatch, level=3)
    _cleared_then_submitted(world, gw, b, "sa-pp-10")
    assert gw.positions == {}
    assert b.option_permission_state(epoch_id=EPOCH)[CREDIT]["code"] == 201
    assert run(_ok(b, CREDIT, 3)) == "denied"
    assert [a[0] for a in alerts] == [CREDIT]


@pytest.mark.usefixtures("previews_reenabled")   # previews are off in this release; mechanics only
def test_late_async_permission_rejection_on_a_working_order_is_caught(world, gw, monkeypatch):
    b, alerts = make(world, gw, monkeypatch, level=3)

    async def go():
        body = _legs_body(CREDIT, "sa-pp-11", credit=1.90)   # not marketable: it rests
        assert await _ok(b, CREDIT, 3, body) == "permitted"
        await b.submit_raw_order(body)                  # acknowledged, resting
        assert any(not r.done for r in gw.orders.values())
        gw.reject_late()                                # 201 permission arrives on errorEvent later
        await asyncio.sleep(0)
    run(go())
    assert CREDIT in b.option_permission_state(epoch_id=EPOCH)
    assert [a[0] for a in alerts] == [CREDIT]


def test_rejection_of_an_unrecorded_order_darkens_all_option_opens(world, gw, monkeypatch):
    b, alerts = make(world, gw, monkeypatch, level=3)
    gw.behaviour.options_level = 2

    async def go():
        with pytest.raises(BrokerError):                # never went through option_open_permission
            o = await b.submit_raw_order(_legs_body(CREDIT, "sa-pp-12"))
            gw.pump()
            if (await b.wait_terminal(o.id, timeout_s=60)).status in ("rejected", "canceled", "cancelled"):
                raise BrokerError("rejected")
        assert await _ok(b, DEBIT, 2) == "denied"
    run(go())
    assert "*" in b.option_permission_state(epoch_id=EPOCH)
    assert len(alerts) == 1


@pytest.mark.usefixtures("previews_reenabled")   # previews are off in this release; mechanics only
def test_closing_a_held_spread_is_never_gated_by_a_dark_family(world, gw, monkeypatch):
    from stock_agent.options_exec import close_legs, open_legs, order_body

    b, alerts = make(world, gw, monkeypatch, level=3)
    legs = open_legs([(SYM[(50, "P")], "sell", 1), (SYM[(45, "P")], "buy", 1)])

    async def go():
        o = await b.submit_raw_order(order_body(legs, 1, -1.05, "sa-pp-13", expect="credit"))
        world.clock.advance(61)
        await asyncio.sleep(0)
        gw.pump()
        assert (await b.wait_terminal(o.id, timeout_s=60)).status == "filled"
        gw.behaviour.options_level = 2
        assert await _ok(b, CREDIT, 3, _legs_body(CREDIT, "sa-pp-14")) == "denied"   # now dark
        c = await b.submit_raw_order(order_body(close_legs(legs), 1, 0.90, "sa-pp-15", expect="debit"))
        assert c.client_order_id == "sa-pp-15"
    run(go())
    assert len(alerts) == 1


# ------------------------------------------------------------ binding to account and epoch
def test_attestation_for_another_account_is_pending(world, gw, monkeypatch):
    b, alerts = make(world, gw, monkeypatch, level=3, attest_account="DU0000002")
    assert run(_ok(b, DEBIT, 2)) == "pending"
    assert gw.orders == {} and alerts == []


def test_attestation_for_another_epoch_is_pending(world, gw, monkeypatch):
    b, alerts = make(world, gw, monkeypatch, level=3)
    assert run(b.option_open_permission(DEBIT, minimum_level=2, epoch_id="ep-000000000002")) == "pending"
    b.book_epoch_id = None
    assert run(b.option_open_permission(DEBIT, minimum_level=2)) == "pending"            # no epoch at all


def test_fee_overrun_before_bind_darkens_smart_and_alerts_once_after_bind(world, gw, monkeypatch):
    """Strategy/lead blocker 2: an overrun commission arriving before the scheduler binds the
    epoch and the alert callback still latches the route (by account fingerprint) and raises
    exactly one critical alert once bound; exits stay open."""
    client, alerts = make(world, gw, monkeypatch)
    client.on_option_permission_dark = None            # before _sync_session_broker wires it
    client.book_epoch_id = None
    gw.behaviour.option_commission_per_contract = 5.0  # synthetic: above the SMART ceiling
    run(client.options.submit_raw_order(_legs_body(CREDIT, "sa-fee-1")))
    gw.pump()
    assert set(client.options.option_route_state()) == {"SMART"} and alerts == []
    client.book_epoch_id = EPOCH                       # bind
    client.on_option_permission_dark = lambda family, title, body: alerts.append((family, title, body))
    for _ in range(2):
        with pytest.raises(BrokerError):
            run(client.option_fee_bound("AAA", now=world.clock.now()))
    assert [a[0] for a in alerts] == ["route_SMART"]
