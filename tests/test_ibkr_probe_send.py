"""P2 (the bot originates the stage 1 probe from the operator's ticket). Stage 2 (R3) is
not in this release: the production cap is stage 1 (lead, 3 Dec 2026).

Synthetic data only: account U0000001, round prices, 0000-padded ids.
"""

from __future__ import annotations

import types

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
from tests.test_ibkr_entry_fence import SPYX_CON, _alerts, _client, _send, _ticket
from tests.test_ibkr_equity import _MARKER, LIVE, _gateway_marker, req, run, stock  # noqa: F401

D = Decimal
NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
REF = re.compile(r"^sa-probe-[0-9a-f]{12}$")


def _q(at=NOW, *, bid=29.9, ask=30.0, symbol="SPYX", source="alpaca_iex_book", ask_size=100):
    return SimpleNamespace(symbol=symbol, bid=bid, ask=ask, as_of=at, source=source, ask_size=ask_size)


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
    await c.entry_stage_action(by="operator", resubmit_off=True)
    return ib, c


# ================================================================== the price rule

@pytest.mark.parametrize("age", [timedelta(0), timedelta(seconds=60)])
def test_p2_the_book_age_bounds_are_inclusive(age):
    """Approved Friday amendment: exactly 0 <= age <= 60 s."""
    assert probe_price(_q(NOW - age), NOW, _tk(), feed="iex")[1] == ""


@pytest.mark.parametrize("ask,want", [(30.0, "30.00"), (29.991, "30.00"), (29.5, "29.50"), (1.0, "1.00"),
                                      (0.50001, "0.5001"), (0.5, "0.5000")])
def test_p2_the_ask_is_rounded_up_to_a_valid_tick(ask, want):
    price, why = probe_price(_q(bid=min(ask, 0.4), ask=ask), NOW, _tk(), feed="iex")
    assert why == "" and price == D(want)


@pytest.mark.parametrize("q,why", [
    (None, "no quote"), (_q(symbol="OTHER"), "another symbol"), (_q(bid=0), "positive"),
    (_q(ask=0), "positive"), (_q(bid=None), "positive"), (_q(bid=float("nan")), "positive"),
    (_q(bid=30.5, ask=30.0), "crossed"), (_q(NOW - timedelta(seconds=61)), "not fresh"),
    (_q(NOW + timedelta(seconds=5)), "not fresh"), (_q(NOW.replace(tzinfo=None)), "no time"),
    (_q(ask=30.001), "above the ticket limit"),
    (_q(NOW + timedelta(seconds=1)), "not fresh"), (_q(NOW + timedelta(microseconds=1)), "not fresh"),
    (_q(NOW - timedelta(seconds=60, microseconds=1)), "not fresh"),
    (_q(ask_size=0), "offer size"), (_q(ask_size=None), "offer size"), (_q(ask_size=-100), "offer size")])
def test_p2_an_unusable_quote_or_a_price_above_the_limit_is_not_sent(q, why):
    price, got = probe_price(q, NOW, _tk(), feed="iex")
    assert price is None and why in got


def test_p2_the_all_in_cost_includes_the_fee_reserve():
    fee = stock_fee_reserve(D(1), D(30), _fee_minimum())
    assert fee > 0
    assert probe_price(_q(), NOW, _tk(max_cost=str(D(30) + fee)), feed="iex")[0] == D(30)
    price, why = probe_price(_q(), NOW, _tk(max_cost=str(D(30) + fee - D("0.01"))), feed="iex")
    assert price is None and "all-in" in why
    price, why = probe_price(_q(ask=37.0), NOW, _tk(limit="37", max_cost="40"), feed="iex")   # the $37.50 cap
    assert price is None and "37.50" in why


# ================================================================== P2: origination

def test_p2_the_bot_sends_the_ticket_probe_once_with_the_fee_in_the_debit(tmp_path):
    async def go():
        ib, c = await _armed(tmp_path)
        got = await _send(c, _quote(ib, ask=29.991))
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
        again = await _send(c, _quote(ib))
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
                await c.entry_stage_action(by="operator", resubmit_off=True)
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
        got = await _send(c, quote)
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
            c.orders.fence_operator(by="operator", at=ib.now, resubmit_off=True)
            return await inner(sym)
        with pytest.raises(BrokerError, match="not sent"):
            await _send(c, quote)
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
            await _send(c, _quote(ib))
        st = c.orders.fence_state()
        assert ib.placed == [] and st["ticket"] is None and st["probe_used"]
        assert [a for a in alerts if a[0] == "critical" and "probe not sent" in a[1]]
        assert not (await _send(c, _quote(ib)))["sent"]
        await c.aclose()
    run(go())


# ============================ this release: stage 2 fast path, stage 3 unreachable (lead, 28 Dec 2026)

def _production_cap(monkeypatch):
    monkeypatch.setattr(entry_fence, "STAGE_CAP", getattr(entry_fence.fresh_state, "production_cap", 2))


def test_production_cap_is_stage_2():
    assert getattr(entry_fence.fresh_state, "production_cap", entry_fence.STAGE_CAP) == 2


def test_stage_3_cannot_be_set_through_the_adapter_or_the_store_even_after_a_filled_probe(tmp_path, monkeypatch):
    async def go():
        ib, c = await _armed(tmp_path)
        got = await _send(c, _quote(ib))
        t = next(t for t in ib.trades() if t.order.orderRef == got["ref"])
        ib.fill(t, 1, 30.0, "0000e1").execution.time = ib.now
        ib.positions = [Position(LIVE, stock("SPYX", SPYX_CON), 1.0, 30.0)]
        _production_cap(monkeypatch)
        with pytest.raises(ValueError, match="not available in this release"):
            await c.entry_stage_action(by="operator", set_stage=3)
        with pytest.raises(ValueError, match="not available in this release"):
            c.orders.fence_operator(by="operator", at=ib.now, set_stage=3)
        assert c.orders.fence_state()["stage"] == 1 and c._stage() == 1
        await c.aclose()
    run(go())


def test_a_restored_db_that_says_stage_3_acts_as_stage_2(tmp_path, monkeypatch):
    async def go():
        ib, c = await _client(tmp_path, stage=3, durable=3, lot=0)   # written by an older release
        assert c.orders.fence_state()["stage"] == 3
        _production_cap(monkeypatch)
        assert c._stage() == 2
        n = len(ib.placed)
        with pytest.raises(BrokerError, match="stage 3"):
            c._option_write_gate("open")
        assert len(ib.placed) == n
        await c.aclose()
    run(go())


# ================================================================== P2: the scheduler hook

def _sched(broker, *, enabled=True, session=True, book=True, result=None, boom=None):
    from stock_agent.scheduler import StockAgentScheduler as Scheduler

    alerts, ran = [], []

    async def alert(sev, title, body, *, key=None):
        alerts.append((sev, title, key))

    async def probe_book(symbol, *, max_age_s=60):
        return _q()

    async def run_ibkr_probe(quote):
        ran.append(quote)
        if boom:
            raise boom
        return result
    prices = SimpleNamespace(probe_book=probe_book) if book else SimpleNamespace()
    s = SimpleNamespace(broker=broker, prices=prices, _alert=alert, engine=SimpleNamespace(run_ibkr_probe=run_ibkr_probe),
                        _session_broker=lambda: session, _entries_enabled=lambda: enabled,
                        _broker_protection_key=(1, NOW.date()))
    return (lambda: Scheduler._maybe_send_probe(s)), alerts, ran, s


_IBKR = SimpleNamespace(prepare_probe=lambda **kw: None)


@pytest.mark.parametrize("enabled,session,book,calls", [(True, True, True, 1), (False, True, True, 0),
                                                         (True, False, True, 0), (True, True, False, 0)])
def test_p2_the_scheduler_sends_only_through_the_engine_with_the_live_book(enabled, session, book, calls):
    """Item (c): the scheduler never submits; the engine's lifecycle does, priced from
    PriceService.probe_book (item d). No probe book = no probe."""
    from stock_agent.execution import ExecResult
    from stock_agent.ledger import IntentStatus
    done = ExecResult("in-0001", "SPYX", IntentStatus.FILLED, 1.0, 30.0, order_id="0001")
    go, alerts, ran, s = _sched(_IBKR, enabled=enabled, session=session, book=book, result=done)
    run(go())
    assert len(ran) == calls
    if calls:
        assert ran[0].__name__ == "probe_book"
        assert alerts == [("info", "IBKR stage 1 probe filled", "ibkr-probe-filled:in-0001")]
        assert s._broker_protection_key is None          # the session's stop check runs again


def test_p2_a_probe_crash_alerts_and_a_skip_is_silent():
    go, alerts, _, s = _sched(_IBKR, boom=RuntimeError("bug"))
    run(go())
    assert [a[0] for a in alerts] == ["critical"] and s._broker_protection_key is None
    go, alerts, _, s = _sched(_IBKR, result=None)
    run(go())
    assert alerts == [] and s._broker_protection_key is not None
    go, alerts, ran, _ = _sched(SimpleNamespace())                       # Alpaca: no probe lane
    run(go())
    assert alerts == [] and ran == []


# ================================================================== P2: quote provenance (item d)

@pytest.mark.parametrize("source,feed", [
    ("alpaca_iex", "iex"),               # get_quotes' source: as_of may be the trade time
    ("alpaca_sip_book", "iex"),          # another feed than the configured one
    ("finnhub_quote", "iex"), ("fmp_quote", "iex"), (None, "iex"),
    ("alpaca_delayed_sip_book", "delayed_sip"),     # delayed data is never approved
    ("alpaca_otc_book", "otc")])
def test_p2_a_quote_that_is_not_the_configured_live_book_vetoes_the_probe(source, feed):
    price, why = probe_price(_q(source=source), NOW, _tk(), feed=feed)
    assert price is None and "live" in why


@pytest.mark.parametrize("feed", ["iex", "sip"])
def test_p2_either_approved_live_feed_prices_the_probe_when_configured(feed):
    assert probe_price(_q(source=f"alpaca_{feed}_book"), NOW, _tk(), feed=feed)[0] == D(30)


def test_p2_the_adapter_reads_the_configured_feed(tmp_path, monkeypatch):
    from stock_agent.config import Config
    async def go():
        ib, c = await _armed(tmp_path)
        monkeypatch.setattr(Config, "ALPACA_DATA_FEED", "sip", raising=False)
        c.config = None
        got = await c.prepare_probe(quote=_quote(ib))                    # an iex book
        assert got["req"] is None and "live sip book" in got["reason"] and c._probe_lane is None
        assert (await c.prepare_probe(quote=_quote(ib, source="alpaca_sip_book")))["req"] is not None
        await c.aclose()
    run(go())


# ================================================================== P2: the lane is single use (item c)

def test_p2_the_lane_is_bound_to_one_ref_and_one_attempt(tmp_path):
    async def go():
        ib, c = await _armed(tmp_path)
        prep = await c.prepare_probe(quote=_quote(ib))
        with pytest.raises(BrokerError, match="stage 1"):             # another ref is an ordinary buy
            await c.submit_order(req(qty=1, limit_price=30.0, client_order_id="sa-probe-0000000000a1"))
        prep = await c.prepare_probe(quote=_quote(ib))
        c.drop_probe_lane(prep["ref"])
        with pytest.raises(BrokerError, match="stage 1"):             # dropped = gone
            await c.submit_order(prep["req"])
        prep = await c.prepare_probe(quote=_quote(ib))
        real = c.orders.consume_probe

        def refuse(*a, **kw):
            raise entry_fence.FenceRefused("test refusal")
        c.orders.consume_probe = refuse
        with pytest.raises(BrokerError, match="test refusal"):
            await c.submit_order(prep["req"])
        c.orders.consume_probe = real
        assert c._probe_lane is None                                   # a refusal never re-arms it
        with pytest.raises(BrokerError, match="stage 1"):
            await c.submit_order(prep["req"])
        assert ib.placed == [] and c.orders.fence_state()["ticket"] is not None
        await c.aclose()
    run(go())


# ================================================================== resubmit-OFF preflight (lead, Friday)

def test_no_probe_without_the_audited_resubmit_off_declaration(tmp_path):
    async def go():
        ib, c = await _client(tmp_path, stage=1, lot=0)
        await c.entry_stage_action(by="operator", approve_probe=_ticket(ib))
        got = await c.prepare_probe(quote=_quote(ib))
        assert got["req"] is None and "resubmission OFF" in got["reason"] and c._probe_lane is None
        assert ib.placed == []
        await c.entry_stage_action(by="operator", resubmit_off=True)
        assert (await c.prepare_probe(quote=_quote(ib)))["req"] is not None
        await c.aclose()
    run(go())


def test_a_new_or_revoked_ticket_voids_the_resubmit_off_declaration():
    st = entry_fence.fresh_state()
    with pytest.raises(ValueError, match="approve it first"):
        entry_fence.operator_action(st, resubmit_off=True)
    tk = dict(_ticket(SimpleNamespace(now=NOW)))
    st = entry_fence.operator_action(st, approve_probe=tk)
    with pytest.raises(ValueError, match="its own operator action"):
        entry_fence.operator_action(st, resubmit_off=True, revoke_probe=True)
    st = entry_fence.operator_action(st, resubmit_off=True)
    entry_fence.check_resubmit_off(st)
    for change in (dict(approve_probe=tk), dict(revoke_probe=True)):
        with pytest.raises(entry_fence.FenceRefused, match="resubmission OFF"):
            entry_fence.check_resubmit_off(entry_fence.operator_action(st, **change))
    old = entry_fence.dump(st).replace(f', "resubmit_off": {st["resubmit_off"]}', "")
    assert "resubmit_off" not in old and entry_fence.load(old)["resubmit_off"] is None   # older state: not declared
    with pytest.raises(ValueError, match="resubmit-off"):
        entry_fence.load(entry_fence.dump(dict(st, resubmit_off="yes")))


# ============================== risk BLOCK on f6305be: the bound probe and the final gate

def _flip(c, ib, how):
    """Things that can change while consume_probe fsyncs (no await in between)."""
    from pathlib import Path

    from tests.test_ibkr_equity import write_marker
    if how == "marker_read_only":
        write_marker(Path(_MARKER["path"]).parent, mode="read_only\n")
    elif how == "generation":
        c.session.connection_generation += 1
    elif how == "admission":
        c.set_write_admission(lambda: "IBKR entry conditions changed (test)")
    elif how == "operator_pause":
        c.set_entry_pause(lambda: "operator entry pause")
    elif how == "entry_block":
        c.session.block_entries("test", "a new block (test)", "t", "b")
    elif how == "clock_back":
        ib.now = ib.now - timedelta(seconds=1)
    elif how == "rollback":
        c.orders.fence_rollback = lambda: "the orders DB is rolled back (test)"


@pytest.mark.parametrize("how", ["marker_read_only", "generation", "admission", "operator_pause", "entry_block",
                                 "clock_back", "rollback"])
def test_a_gate_that_closes_during_the_consume_stops_the_socket_write(tmp_path, how):
    """Risk (2): synchronous post-consume gate, without the spend permit the consume voids."""
    async def go():
        ib, c = await _armed(tmp_path)
        alerts = _alerts(c)
        real = c.orders.consume_probe

        def consume(*a, **kw):
            got = real(*a, **kw)
            _flip(c, ib, how)
            return got
        c.orders.consume_probe = consume
        with pytest.raises(BrokerError, match="not sent \\(ticket spent\\)"):
            await _send(c, _quote(ib))
        assert ib.placed == [] and c.orders.fence_state()["ticket"] is None
        assert [a for a in alerts if a[0] == "critical" and "probe not sent" in a[1]]
        await c.aclose()
    run(go())


def test_the_post_consume_gate_passes_on_its_own_spent_permit(tmp_path):
    """The consume's own capital event (spent permit) is the only block it tolerates."""
    async def go():
        ib, c = await _armed(tmp_path)
        c.set_entry_pause(lambda: None)
        # B2 (lead scope ruling 2b): the scheduler registers its sink-time pause witness with it
        c.set_sink_witness(owner=types.SimpleNamespace(_shutdown=False), config=types.SimpleNamespace(), paths=())
        c.set_write_admission(lambda: None)
        got = await _send(c, _quote(ib))
        assert got["sent"] and len(ib.placed) == 1
        await c.aclose()
    run(go())


@pytest.mark.parametrize("change", [dict(limit_price=31.0), dict(limit_price=29.99), dict(qty=2),
                                    dict(symbol="OTHER"), dict(time_in_force="gtc"), dict(type="market")])
def test_a_mutated_prepared_request_never_changes_what_reaches_the_socket(tmp_path, change):
    """Risk (7): ticket limit $31, the book prices $30; the same ref with any other field
    is refused before the consume (ticket unchanged, nothing at the socket)."""
    async def go():
        ib, c = await _armed(tmp_path, limit="31")
        prep = await c.prepare_probe(quote=_quote(ib))
        assert prep["req"].limit_price == 30.0
        bad = prep["req"].model_copy(update=change)
        with pytest.raises(BrokerError, match="not sent"):
            await c.submit_order(bad)
        assert ib.placed == [] and c.orders.fence_state()["ticket"] is not None
        assert c._probe_lane is None                                   # one attempt, never re-armed
        await c.aclose()
    run(go())


def test_a_bound_quote_gone_stale_before_the_consume_refuses_with_the_ticket_unchanged(tmp_path):
    async def go():
        ib, c = await _armed(tmp_path)
        prep = await c.prepare_probe(quote=_quote(ib, age=59))
        ib.now = ib.now + timedelta(seconds=2)
        with pytest.raises(BrokerError, match="ticket unchanged"):
            await c.submit_order(prep["req"])
        assert ib.placed == [] and c.orders.fence_state()["ticket"] is not None
        await c.aclose()
    run(go())


def test_a_future_dated_book_is_never_sent(tmp_path):
    async def go():
        ib, c = await _armed(tmp_path)
        got = await _send(c, _quote(ib, age=-1))
        assert not got["sent"] and "not fresh" in got["reason"] and ib.placed == []
        await c.aclose()
    run(go())


# ================================================================== the clock proof (Risk R11)

def test_a_clock_fault_during_the_quote_read_arms_no_lane(tmp_path):
    async def go():
        ib, c = await _armed(tmp_path)
        real = _quote(ib)

        async def quote(sym):
            c._clock_measure_fault()                 # lands while prepare_probe awaits the quote
            return await real(sym)
        got = await c.prepare_probe(quote=quote)
        assert got["req"] is None and "clock" in got["reason"] and c._probe_lane is None
        await c.aclose()
    run(go())


def test_the_prepared_lane_is_bound_to_its_clock_proof_at_consume(tmp_path):
    """A skew episode cleared by a clean reseed, and a fresh account proof, between prepare
    and submit: the lane's clock token is void, so nothing is sent and the ticket stays."""
    async def go():
        ib, c = await _armed(tmp_path)
        prep = await c.prepare_probe(quote=_quote(ib))
        assert prep["req"] is not None
        ib.gateway_clock_offset = timedelta(seconds=60)
        await c._check_clock()
        ib.gateway_clock_offset = timedelta(0)
        await c._check_clock()
        await c.get_account()
        assert c.session.permit is not None and not c.session.entry_blocks
        with pytest.raises(BrokerError, match="clock proof changed"):
            await c.submit_order(prep["req"])
        assert ib.placed == [] and c.orders.fence_state()["ticket"] is not None
        await c.aclose()
    run(go())
