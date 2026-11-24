"""Engine-side scenario gates S2, S3, S8, S9, S12 for every desk family (slice J on slice A).

Each family in tests/options_desk_shapes.DESK_CASES is asked of slice A's
`evaluate_idea` against FakeAlpaca through the real client, on a synthetic
Black-Scholes chain with round parameters. The risk layer is the capturing
stand-in from tests/test_options_desk_engine.py, so these gates prove A's
plumbing; B's suite proves the admission rules. Broker-side gates (S1, S4-S7,
S10, S11) live in tests/test_options_desk_gates.py.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from stock_agent.options_book import StructState
from stock_agent.options_desk_engine import DeskHooks
from stock_agent.options_families import Family, Role, View
from stock_agent.options_ideas import DeskIdea, EntryProof, IdeaSource, ProofKind
from stock_agent.options_policy import ExitReason
from stock_agent.options_settings import OptionsMode
from stock_agent.options_select import VolInputs
from tests.fakes import occ_symbol
from tests.options_backtest_synth import bs
from tests.options_desk_shapes import DESK_CASES, SPOT, DeskCase, seed_bs_chain
from tests.options_support import make_manager
from tests.test_options_desk_engine import DeskRisk, orats

TODAY = date(2026, 11, 23)
IDS = [c.family for c in DESK_CASES]


def run(coro):
    return asyncio.run(coro)


def seed(world, case: DeskCase) -> list[str]:
    world.clock.set_et(2026, 11, 23, 10, 0)
    spot = SPOT[case.underlying]
    world.price(case.underlying, spot, spread=0.02)
    if case.shares:
        world.alpaca.seed_position(case.underlying, case.shares, spot)
    return seed_bs_chain(world.alpaca, case.underlying, spot, today=TODAY, vol=case.vol, skew=case.skew,
                         half_spread=0.01)


def hooks_for(case: DeskCase, *, greeks: bool = True, **over) -> DeskHooks:
    def vol(sym, quotes, now):
        q, _ = orats(sym, quotes, now)
        return q, VolInputs(asof=now, iv_pct_1y=80.0, iv30=case.vol, hv20=case.vol * 0.7,
                            fcst_atm_iv=case.fcst)

    kw = dict(context=lambda now: "ctx", earnings=lambda s: (True, None), dividends=lambda s: ())
    if greeks:
        kw["vol"] = vol
    if "condor_universe" in case.hooks:
        kw["condor_universe"] = lambda: frozenset(case.hooks["condor_universe"])
    kw.update(over)
    return DeskHooks(**kw)


def manager(world, tmp_path, case: DeskCase, *, risk=None, hooks=None, mode=OptionsMode.DEFINED_RISK):
    risk = risk or DeskRisk()
    m = make_manager(world, tmp_path, mode=mode, risk=risk, universe=(case.underlying,), engine_v2=True,
                     desk_enabled=True, families=(case.family,))
    m._desk = hooks or hooks_for(case)
    if case.shares:
        lot = SimpleNamespace(qty=case.shares, qty_available=case.shares, meta=SimpleNamespace(position_id="lot-1"))
        m._snapshot = lambda: SimpleNamespace(holding=lambda s: lot if s == case.underlying else None)
    return m, risk


def idea(case: DeskCase, now, idea_id: str = "i1") -> DeskIdea:
    kind, fam = ProofKind(case.proof), Family(case.family)
    extra = {"position_id": "lot-1"} if kind is ProofKind.PROTECT_LOT else {}
    proof = EntryProof(kind, 1, case.underlying, View(case.view), (fam,), {"policy_preview": True, "conflict_clear": True, "typed_authority": True},
                       ("synthetic",), now - timedelta(minutes=1), now + timedelta(minutes=30), **extra)
    meta = ({"vol_forecast": str(case.fcst), "vol_forecast_asof": proof.asof.isoformat(),
             "vol_forecast_expires_at": (now + timedelta(minutes=2)).isoformat()}
            if kind is ProofKind.VOL_CHEAP else {})
    return DeskIdea(idea_id, IdeaSource.ORATS_SCAN, case.underlying, Role(case.role), proof, 1.0, now,
                    now + timedelta(minutes=20), family_hint=fam, meta=meta)


def evaluate(m, case, world, idea_id="i1"):
    now = world.clock.now()
    return run(m.evaluate_idea(idea(case, now, idea_id), deadline=now + timedelta(seconds=10)))


def option_orders(world) -> list[dict]:
    out = []
    for r in world.orders_sent():
        body = r.json or {}
        if body.get("order_class") == "mleg" or len(str(body.get("symbol", ""))) > 10:
            out.append(body)
    return out


def _intents(body: dict) -> list[str]:
    return [str(lg.get("position_intent")) for lg in body.get("legs") or [body]]


def opens(world) -> set[str]:
    """Structures the engine tried to open: one per structure id, however many ladder rungs."""
    return {b["client_order_id"].split("-")[3] for b in option_orders(world)
            if all(i.endswith("_to_open") for i in _intents(b))}


def requote(world, symbols, fn) -> None:
    a = world.alpaca
    for s in symbols:
        q = a.quotes[s]
        bid, ask = fn(q.bid, q.ask)
        a.set_option_quote(s, bid, ask)


# ---------------------------------------------------------------- baseline
@pytest.mark.parametrize("case", DESK_CASES, ids=IDS)
def test_family_opens_on_the_synthetic_chain(world, tmp_path, case):
    """The positive control every gate below is measured against."""
    seed(world, case)
    m, risk = manager(world, tmp_path, case)
    out = evaluate(m, case, world)
    assert out.opened, out.reason
    st = m.get(out.opened)
    assert st.family == case.family and st.st is StructState.OPEN and st.max_loss and st.max_loss > 0
    assert len(opens(world)) == 1 and risk.intents[0].option_family == case.family
    assert risk.intents[0].option_max_loss == pytest.approx(st.max_loss, abs=1.0)


@pytest.mark.parametrize("bad", ["missing", "expired", "future", "nan"])
def test_cheap_desk_proof_never_falls_back_to_generic_forecast(world, tmp_path, bad):
    case = next(c for c in DESK_CASES if c.family == "long_straddle")
    seed(world, case)
    m, risk = manager(world, tmp_path, case)
    now = world.clock.now()
    good = idea(case, now)
    meta = dict(good.meta)
    if bad == "missing":
        del meta["vol_forecast"]
    elif bad == "expired":
        meta["vol_forecast_expires_at"] = now.isoformat()
    elif bad == "future":
        meta["vol_forecast_asof"] = (now + timedelta(seconds=1)).isoformat()
    else:
        meta["vol_forecast"] = "nan"
    out = run(m.evaluate_idea(replace(good, meta=meta), deadline=now + timedelta(seconds=10)))
    assert not out.opened and out.reason == "select: vol_unavailable"
    assert not risk.intents and not option_orders(world)


# ---------------------------------------------------------------- S2 budget
@pytest.mark.parametrize("case", DESK_CASES, ids=IDS)
def test_s2_risk_refusal_sends_nothing(world, tmp_path, case):
    seed(world, case)
    m, risk = manager(world, tmp_path, case, risk=DeskRisk(ok=False, reasons=("option_max_loss_over_cap",)))
    out = evaluate(m, case, world)
    assert not out.opened and "option_max_loss_over_cap" in out.reason
    assert risk.intents and option_orders(world) == []


@pytest.mark.parametrize("case", DESK_CASES, ids=IDS)
def test_s2_small_account_selection_cap_sends_nothing(world, tmp_path, case):
    """Per-trade cap is width/credit (payoff) against equity, not marks: a $2,000 account
    has a $20 probation cap, below every synthetic structure's max loss."""
    seed(world, case)
    world.alpaca.cash = 2_000.0 - case.shares * SPOT[case.underlying]  # equity $2,000 including any lot
    m, risk = manager(world, tmp_path, case)
    out = evaluate(m, case, world)
    assert not out.opened and out.reason.startswith("select:"), out.reason
    assert not risk.intents and option_orders(world) == []


# ---------------------------------------------------------------- S3 quote gates
def _stale(world, case, syms):
    world.alpaca.behaviour.quotes_stay_fresh_in_session = False  # the fake's quotes keep their own time
    world.clock.advance(minutes=20)
    world.price(case.underlying, SPOT[case.underlying], spread=0.02)  # spot fresh, options not


def _zero_bid(world, case, syms):
    requote(world, syms, lambda b, a: (0.0, a))


def _wide(world, case, syms):
    requote(world, syms, lambda b, a: (round((b + a) / 2 * 0.90, 2), round((b + a) / 2 * 1.10 + 0.01, 2)))


S3 = {"stale_quote": _stale, "zero_bid": _zero_bid, "spread_over_15pct": _wide}


@pytest.mark.parametrize("breach", list(S3), ids=list(S3))
@pytest.mark.parametrize("case", DESK_CASES, ids=IDS)
def test_s3_quote_gates_send_nothing(world, tmp_path, case, breach):
    syms = seed(world, case)
    m, risk = manager(world, tmp_path, case)
    S3[breach](world, case, syms)
    out = evaluate(m, case, world)
    assert not out.opened, f"{breach} opened {case.family}"
    assert option_orders(world) == [] and not risk.intents, out.reason


@pytest.mark.parametrize("case", DESK_CASES, ids=IDS)
def test_s3_missing_greeks_sends_nothing(world, tmp_path, case):
    seed(world, case)
    m, risk = manager(world, tmp_path, case, hooks=hooks_for(case, greeks=False))
    world.alpaca.greeks.clear()  # neither the broker nor the vol hook has greeks
    out = evaluate(m, case, world)
    assert not out.opened and option_orders(world) == [] and not risk.intents, out.reason


# ---------------------------------------------------------------- S8 restart
@pytest.mark.parametrize("case", DESK_CASES, ids=IDS)
def test_s8_crash_between_submit_and_fill_gives_one_structure(world, tmp_path, case):
    seed(world, case)
    m, _ = manager(world, tmp_path, case)
    orig = m.broker.submit_raw_order

    async def submit_then_die(body):
        await orig(body)
        raise ConnectionError("process killed after submit")

    m.broker.submit_raw_order = submit_then_die
    try:
        evaluate(m, case, world)
    except Exception:
        pass
    assert len(opens(world)) == 1
    m2, _ = manager(world, tmp_path, case)
    run(m2.reconcile())
    live = m2.live()
    assert len(live) == 1 and live[0].family == case.family, [(s.family, s.st) for s in m2.structures]
    assert live[0].st in (StructState.PENDING, StructState.OPEN)  # the rung may still be working
    out = evaluate(m2, case, world, idea_id="i2")
    assert not out.opened and len(opens(world)) == 1  # the restart never doubles the structure


# ---------------------------------------------------------------- S9 mode switch
def _with_mode(m, mode):
    m.settings = type(m.settings)(**{**m.settings.__dict__, "mode": mode})


@pytest.mark.parametrize("case", DESK_CASES, ids=IDS)
def test_s9_close_only_blocks_opens_but_exits_run(world, tmp_path, case):
    seed(world, case)
    m, _ = manager(world, tmp_path, case)
    first = evaluate(m, case, world)
    assert first.opened, first.reason
    _with_mode(m, OptionsMode.CLOSE_ONLY)
    n_open = len(opens(world))
    out = evaluate(m, case, world, idea_id="i2")
    assert not out.opened and "close_only" in out.reason and len(opens(world)) == n_open

    async def due(st, now):
        return ExitReason.PROFIT_TARGET

    m._exit_due_v2 = due
    world.clock.advance(minutes=1)
    res = run(m.monitor())
    assert res.exits, res
    closes = [b for b in option_orders(world) if not all(i.endswith("_to_open") for i in _intents(b))]
    assert closes and all(i.endswith("_to_close") for b in closes for i in _intents(b))


@pytest.mark.parametrize("case", DESK_CASES, ids=IDS)
def test_s9_off_sends_no_options_orders(world, tmp_path, case):
    seed(world, case)
    m, risk = manager(world, tmp_path, case, mode=OptionsMode.OFF)
    out = evaluate(m, case, world)
    run(m.monitor())
    assert not out.opened and not risk.intents and option_orders(world) == []


# ---------------------------------------------------------------- S12 reconcile first
def _foreign_short_put(world) -> str:
    """A naked short put nobody booked: uncapped risk until it is handled."""
    a = world.alpaca
    exp = date(2026, 12, 18)
    world.price("ZZZ", 50.0, spread=0.02)
    a.add_option_contract("ZZZ", exp, "put", 50, open_interest=1000)
    zp = occ_symbol("ZZZ", exp, "put", 50)
    px, d = bs("put", 50.0, 50.0, 25 / 365, 0.3)
    a.set_option_quote(zp, round(px - 0.01, 2), round(px + 0.01, 2))
    a.set_option_greeks(zp, d, 0.3)
    a.seed_position(zp, -1, 2.0)
    return zp


@pytest.mark.parametrize("case", DESK_CASES, ids=IDS)
def test_s12_unknown_broker_option_blocks_opens_until_handled(world, tmp_path, case):
    seed(world, case)
    zp = _foreign_short_put(world)
    m, risk = manager(world, tmp_path, case)
    run(m.reconcile())  # the scheduler reconciles options at startup and on freeze reads
    assert m.open_blocker()
    out = evaluate(m, case, world)
    assert not out.opened and not risk.intents and not opens(world), out.reason
    body = {"symbol": zp, "qty": "1", "side": "buy", "type": "limit", "time_in_force": "day",
            "limit_price": f"{world.alpaca.quotes[zp].ask:.2f}", "position_intent": "buy_to_close",
            "client_order_id": "manual-buyback-1"}
    run(m.broker.submit_raw_order(body))  # bought back by hand: a FILL activity explains the leg
    assert world.alpaca.position(zp) is None
    run(m.reconcile())
    assert m.open_blocker() is None
    out = evaluate(m, case, world, idea_id="i2")
    assert out.opened, out.reason


def test_s12_unknown_position_since_last_reconcile_blocks_the_next_open(world, tmp_path):
    case = DESK_CASES[0]
    seed(world, case)
    m, risk = manager(world, tmp_path, case)
    run(m.reconcile())
    _foreign_short_put(world)
    out = evaluate(m, case, world)
    assert not out.opened and not opens(world), out.reason


def test_call_floor_feasibility():
    """Evidence for K: inside A's call vertical bands (short delta 0.16-0.27, wing <= 0.18,
    gap >= 0.04, width <= 6% spot), a flat-vol BS chain never pays the 0.22 x width floor."""
    for vol in (0.15, 0.30, 0.45):
        for dte in (24, 32, 45):
            t, best = dte / 365, 0.0
            for ks in range(95, 125):
                ps, ds = bs("call", 100.0, ks, t, vol)
                if not 0.16 <= ds <= 0.27:
                    continue
                for kw in range(ks + 1, ks + 7):
                    pw, dw = bs("call", 100.0, kw, t, vol)
                    if dw <= 0.18 and ds - dw >= 0.04:
                        best = max(best, (ps - pw) / (kw - ks))
            assert 0.15 < best < 0.22, (vol, dte, best)
