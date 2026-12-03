"""P2 (the bot originates the stage 1 probe from the operator's ticket) and R3 (stage 1
-> 2 only on positive CURRENT broker evidence of that probe).

Synthetic data only: account U0000001, round prices, 0000-padded ids.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import entry_fence
from stock_agent.ibkr.client import _fee_minimum, probe_price
from stock_agent.ibkr.entry_permit import stock_fee_reserve
from tests.ibkr_mini_fake import Position
from tests.test_ibkr_entry_fence import SPYX_CON, _alerts, _client, _ticket
from tests.test_ibkr_equity import _MARKER, LIVE, _gateway_marker, req, run, stock  # noqa: F401

D = Decimal
NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
REF = re.compile(r"^sa-probe-[0-9a-f]{12}$")


def _q(at=NOW, *, bid=29.9, ask=30.0, symbol="SPYX"):
    return SimpleNamespace(symbol=symbol, bid=bid, ask=ask, as_of=at)


def _quote(ib, *, age=0.0, **kw):
    seen = []

    async def get(sym):
        seen.append(sym)
        return _q(ib.now - timedelta(seconds=age), **kw)
    get.seen = seen
    return get


def _tk(**kw):
    base = dict(symbol="SPYX", limit="30", max_cost="37.50")
    base.update(kw)
    return base


async def _armed(tmp_path, *, lot=0, **tk):
    ib, c = await _client(tmp_path, stage=1, lot=lot)
    await c.entry_stage_action(by="operator", approve_probe=_ticket(ib, **tk))
    return ib, c


# ================================================================== the price rule

@pytest.mark.parametrize("ask,want", [(30.0, "30.00"), (29.991, "30.00"), (29.5, "29.50"), (1.0, "1.00"),
                                      (0.50001, "0.5001"), (0.5, "0.5000")])
def test_p2_the_ask_is_rounded_up_to_a_valid_tick(ask, want):
    price, why = probe_price(_q(bid=min(ask, 0.4), ask=ask), NOW, _tk())
    assert why == "" and price == D(want)


@pytest.mark.parametrize("q,why", [
    (None, "no quote"), (_q(symbol="OTHER"), "another symbol"), (_q(bid=0), "positive"),
    (_q(ask=0), "positive"), (_q(bid=None), "positive"), (_q(bid=float("nan")), "positive"),
    (_q(bid=30.5, ask=30.0), "crossed"), (_q(NOW - timedelta(seconds=61)), "not fresh"),
    (_q(NOW + timedelta(seconds=5)), "not fresh"), (_q(NOW.replace(tzinfo=None)), "no time"),
    (_q(ask=30.001), "above the ticket limit")])
def test_p2_an_unusable_quote_or_a_price_above_the_limit_is_not_sent(q, why):
    price, got = probe_price(q, NOW, _tk())
    assert price is None and why in got


def test_p2_the_all_in_cost_includes_the_fee_reserve():
    fee = stock_fee_reserve(D(1), D(30), _fee_minimum())
    assert fee > 0
    assert probe_price(_q(), NOW, _tk(max_cost=str(D(30) + fee)))[0] == D(30)
    price, why = probe_price(_q(), NOW, _tk(max_cost=str(D(30) + fee - D("0.01"))))
    assert price is None and "all-in" in why
    price, why = probe_price(_q(ask=37.0), NOW, _tk(limit="37", max_cost="40"))   # the $37.50 cap
    assert price is None and "37.50" in why


# ================================================================== P2: origination

def test_p2_the_bot_sends_the_ticket_probe_once_with_the_fee_in_the_debit(tmp_path):
    async def go():
        ib, c = await _armed(tmp_path)
        got = await c.send_probe(quote=_quote(ib, ask=29.991))
        assert got["sent"] and REF.match(got["ref"])
        [(contract, o)] = ib.placed
        assert (o.action, float(o.totalQuantity), o.orderType, float(o.lmtPrice), o.tif, o.outsideRth,
                o.orderRef) == ("BUY", 1.0, "LMT", 30.0, "DAY", False, got["ref"])
        assert contract.conId == SPYX_CON and o.account == LIVE
        st = c.orders.fence_state()
        assert st["ticket"] is None and st["probe_used"]
        assert D(str(st["cum_usd"])) == D(30) + stock_fee_reserve(D(1), D(30), _fee_minimum())
        rec = c.orders.probe_record()
        assert rec["ref"] == got["ref"] and datetime.fromisoformat(rec["at"]) == ib.now
        assert c.orders.lookup(got["ref"]) is not None                 # consume_probe wrote the id-map row
        again = await c.send_probe(quote=_quote(ib))
        assert not again["sent"] and "no active" in again["reason"] and len(ib.placed) == 1
        await c.aclose()
    run(go())


@pytest.mark.parametrize("case", ["stale", "crossed", "limit", "all_in", "pause", "skew", "early", "late",
                                  "account", "no_ticket", "quote_error"])
def test_p2_a_skip_sends_nothing_and_leaves_the_ticket(tmp_path, case):
    async def go():
        tk = {"max_cost": "30.10"} if case == "all_in" else {}
        if case == "account":
            tk["account"] = "U0000002"
        ib, c = await _client(tmp_path, stage=1, lot=0)
        if case != "no_ticket":
            try:
                await c.entry_stage_action(by="operator", approve_probe=_ticket(ib, **tk))
            except ValueError:
                assert case == "account"                               # the store refuses it already
                return await c.aclose()
        before = c.orders.fence_state()
        kw = {"stale": dict(age=61), "crossed": dict(bid=31.0), "limit": dict(ask=30.5)}.get(case, {})
        quote = _quote(ib, **kw)
        if case == "quote_error":
            async def quote(sym):
                raise TimeoutError
        if case == "pause":
            c.session.block_entries("pause", "pause marker", "paused", "test")
        if case == "skew":
            ib.gateway_clock_offset = timedelta(minutes=5)
        if case == "early":
            ib.now = NOW.replace(hour=14, minute=34)                    # open 14:30 UTC + 4 min
        if case == "late":
            ib.now = datetime.fromisoformat(before["ticket"]["not_after"]) if before["ticket"] else NOW
        got = await c.send_probe(quote=quote)
        assert not got["sent"] and got["ref"] is None and ib.placed == []
        assert c.orders.fence_state() == before and c.orders.probe_record() is None
        await c.aclose()
    run(go())


def test_p2_ordinary_stage_1_openings_stay_refused_even_with_a_probe_ref(tmp_path):
    async def go():
        ib, c = await _armed(tmp_path)
        with pytest.raises(BrokerError, match="stage 1"):
            await c.submit_order(req(qty=1, limit_price=30.0, client_order_id="sa-probe-0000000000a1"))
        assert ib.placed == [] and c.orders.fence_state()["ticket"] is not None
        await c.aclose()
    run(go())


def test_p2_a_ticket_replaced_between_the_read_and_the_consume_is_refused(tmp_path):
    async def go():
        ib, c = await _armed(tmp_path)
        inner = _quote(ib)

        async def quote(sym):          # the operator re-approves while the quote is fetched
            c.orders.fence_operator(by="operator", at=ib.now, approve_probe=_ticket(ib, limit="29.99"))
            return await inner(sym)
        with pytest.raises(BrokerError, match="not sent"):
            await c.send_probe(quote=quote)
        st = c.orders.fence_state()
        assert ib.placed == [] and st["ticket"]["limit"] == "29.99" and not st["probe_used"]
        await c.aclose()
    run(go())


@pytest.mark.parametrize("late", ["not_after", "quote_age"])
def test_p2_a_deadline_crossed_after_the_consume_is_not_sent_and_stays_spent(tmp_path, late):
    async def go():
        ib, c = await _armed(tmp_path)
        alerts = _alerts(c)
        nab = datetime.fromisoformat(c.orders.fence_state()["ticket"]["not_after"])
        real = c.orders.consume_probe

        def consume(*a, **kw):
            got = real(*a, **kw)
            ib.now = nab if late == "not_after" else ib.now + timedelta(seconds=61)
            return got
        c.orders.consume_probe = consume
        with pytest.raises(BrokerError, match="not sent \\(ticket spent\\)"):
            await c.send_probe(quote=_quote(ib))
        st = c.orders.fence_state()
        assert ib.placed == [] and st["ticket"] is None and st["probe_used"]
        assert [a for a in alerts if a[0] == "critical" and "probe not sent" in a[1]]
        assert not (await c.send_probe(quote=_quote(ib)))["sent"]
        await c.aclose()
    run(go())


# ================================================================== R3: stage 1 -> 2

async def _proven(tmp_path):
    """Probe sent, filled (1 share, the only position), its GTC stop working."""
    ib, c = await _armed(tmp_path)
    got = await c.send_probe(quote=_quote(ib))
    t = next(t for t in ib.trades() if t.order.orderRef == got["ref"])
    f = ib.fill(t, 1, 30.0, "0000e1")
    f.execution.time = ib.now
    ib.positions = [Position(LIVE, stock("SPYX", SPYX_CON), 1.0, 30.0)]
    await c.submit_order(req(side="sell", qty=1, type="stop", stop_price=27.0, limit_price=None,
                             time_in_force="gtc", position_intent="sell_to_close", client_order_id="sa-stop-0001"))
    return ib, c, got["ref"], t


def test_r3_stage_2_after_a_proven_probe_fill_and_stop(tmp_path):
    async def go():
        ib, c, ref, _t = await _proven(tmp_path)
        st = await c.entry_stage_action(by="operator", set_stage=2)
        assert st["stage"] == 2 and c.orders.fence_state()["stage"] == 2
        await c.aclose()
    run(go())


@pytest.mark.parametrize("case,why", [
    ("unsent", "has not been sent"), ("no_fill", "working stock BUY"), ("other_account_fill", "one-share fill"),
    ("extra_position", "exactly the probe share"), ("no_stop", "protective stop"),
    ("foreign_order", "stage 2 refused"), ("day_stop", "protective stop"), ("rollback", "clean stage 1"), ("torn", "run it again"), ("yesterday", "consumed today"), ("paused", "permit")])
def test_r3_stage_2_is_refused_without_current_proof(tmp_path, case, why):
    async def go():
        if case == "unsent":
            ib, c = await _armed(tmp_path)
        elif case in ("no_fill", "other_account_fill"):
            ib, c = await _armed(tmp_path)
            got = await c.send_probe(quote=_quote(ib))
            if case == "other_account_fill":
                t = next(t for t in ib.trades() if t.order.orderRef == got["ref"])
                f = ib.fill(t, 1, 30.0, "0000e1")
                f.execution.time = ib.now
                f.execution.acctNumber = "U0000002"
        else:
            ib, c, ref, t = await _proven(tmp_path)
            if case == "extra_position":
                ib.positions.append(Position(LIVE, stock("OTHR", 1999), 1.0, 10.0))
            elif case == "no_stop":
                stop = next(x for x in ib.trades() if x.order.orderRef == "sa-stop-0001")
                ib.status(stop, "Cancelled")
            elif case == "rollback":
                c.orders.fence_rollback = lambda: "restored from an older copy"
            elif case == "torn":            # an order/fill event lands during the reads
                real = c._positions

                async def positions():
                    c._inv_epoch += 1
                    return await real()
                c._positions = positions
            elif case == "day_stop":
                next(x for x in ib.trades() if x.order.orderRef == "sa-stop-0001").order.tif = "DAY"
            elif case == "foreign_order":
                ib.add_foreign(symbol="OTHR", action="SELL", qty=1)
            elif case == "yesterday":
                ib.now = ib.now + timedelta(days=1)
            elif case == "paused":
                c.session.block_entries("pause", "pause marker", "paused", "test")
        with pytest.raises(BrokerError, match=why):
            await c.entry_stage_action(by="operator", set_stage=2)
        assert c.orders.fence_state()["stage"] == 1
        await c.aclose()
    run(go())


# ================================================================== P2: the scheduler hook

def _sched(broker, *, enabled=True, session=True):
    from stock_agent.scheduler import StockAgentScheduler as Scheduler

    alerts, asked = [], []

    async def alert(sev, title, body, *, key=None):
        alerts.append((sev, title, key))

    async def get_quotes(symbols, *, purpose, max_age_s=None):
        asked.append((tuple(symbols), purpose, max_age_s))
        return SimpleNamespace(quotes={"SPYX": _q()})
    s = SimpleNamespace(broker=broker, prices=SimpleNamespace(get_quotes=get_quotes), _alert=alert,
                        _session_broker=lambda: session, _entries_enabled=lambda: enabled)
    return (lambda: Scheduler._maybe_send_probe(s)), alerts, asked


@pytest.mark.parametrize("enabled,session,calls", [(True, True, 1), (False, True, 0), (True, False, 0)])
def test_p2_the_scheduler_sends_the_probe_with_an_order_sizing_quote_unless_paused(enabled, session, calls):
    seen = []

    async def send_probe(*, quote):
        seen.append(await quote("SPYX"))
        return {"sent": True, "reason": "sent 1 SPYX at 30.00", "ref": "sa-probe-0000000000a1"}
    go, alerts, asked = _sched(SimpleNamespace(send_probe=send_probe), enabled=enabled, session=session)
    run(go())
    assert len(seen) == calls
    if calls:
        assert asked == [(("SPYX",), "order_sizing", 60)] and seen[0].symbol == "SPYX"
        assert alerts == [("info", "IBKR stage 1 probe sent", "ibkr-probe-sent:sa-probe-0000000000a1")]


def test_p2_a_probe_refusal_alerts_and_a_skip_is_silent():
    async def refused(*, quote):
        raise BrokerError("guard", "IBKR stage 1 probe: ticket changed; not sent", path="ibkr:submit")

    async def skipped(*, quote):
        return {"sent": False, "reason": "no active stage 1 probe ticket", "ref": None}
    go, alerts, _ = _sched(SimpleNamespace(send_probe=refused))
    run(go())
    assert [a[0] for a in alerts] == ["critical"]
    go, alerts, _ = _sched(SimpleNamespace(send_probe=skipped))
    run(go())
    assert alerts == []
    go, alerts, _ = _sched(SimpleNamespace())                          # Alpaca: no probe lane
    run(go())
    assert alerts == []
