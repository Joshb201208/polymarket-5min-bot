"""Hand-written synthetic wave 1 structures for the desk ledger tests (R1).

Round numbers and made-up underlyings only; nothing here is vendor data.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

from stock_agent.options_ledger import FillEvidence, LegRow, OptionsLedger, OrderSpec, SignalSnapshot, StructureSpec
from stock_agent.options_policy import occ_symbol
from stock_agent.state_store import StateStore

EXP = date(2026, 12, 24)
T0 = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)


def leg(und: str, right: str, k: float, side: str, ratio: int = 1, exp: date = EXP) -> LegRow:
    return LegRow(occ_symbol(und, exp, right, k), right, float(k), exp, side, ratio)


# family -> (underlying, direction, legs, signed entry net per share, max loss $ per unit, width)
WAVE1 = {
    "long_call": ("AAA", "bullish", [leg("AAA", "call", 100, "buy")], 4.00, 400.0, None),
    "long_put": ("BBB", "bearish", [leg("BBB", "put", 100, "buy")], 4.00, 400.0, None),
    "call_debit_spread": ("CCC", "bullish", [leg("CCC", "call", 100, "buy"), leg("CCC", "call", 105, "sell")],
                          2.00, 200.0, 5.0),
    "put_debit_spread": ("DDD", "bearish", [leg("DDD", "put", 100, "buy"), leg("DDD", "put", 95, "sell")],
                         2.00, 200.0, 5.0),
    "put_credit_spread": ("EEE", "bullish", [leg("EEE", "put", 95, "sell"), leg("EEE", "put", 90, "buy")],
                          -1.50, 350.0, 5.0),
    "call_credit_spread": ("FFF", "bearish", [leg("FFF", "call", 105, "sell"), leg("FFF", "call", 110, "buy")],
                           -1.50, 350.0, 5.0),
    "iron_condor": ("GGG", "range", [leg("GGG", "put", 90, "buy"), leg("GGG", "put", 95, "sell"),
                                     leg("GGG", "call", 105, "sell"), leg("GGG", "call", 110, "buy")],
                    -2.00, 300.0, 5.0),
    "long_straddle": ("HHH", "long_vol", [leg("HHH", "call", 100, "buy"), leg("HHH", "put", 100, "buy")],
                      8.00, 800.0, None),
    "long_strangle": ("JJJ", "long_vol", [leg("JJJ", "call", 105, "buy"), leg("JJJ", "put", 95, "buy")],
                      5.00, 500.0, None),
    "protective_put": ("KKK", "protect", [leg("KKK", "put", 95, "buy")], 2.00, 200.0, None),
    "index_put_hedge": ("SPY", "protect", [leg("SPY", "put", 500, "buy"), leg("SPY", "put", 480, "sell")],
                        5.00, 500.0, 20.0),
}


def make_store(path: Path, clock=lambda: T0) -> tuple[StateStore, OptionsLedger]:
    store = StateStore(path, clock=clock)
    ledger = OptionsLedger(store, clock)
    store.open()
    return store, ledger


def spec_for(family: str, qty: int = 1, **kw) -> tuple[StructureSpec, OrderSpec, SignalSnapshot]:
    und, view, legs, net, ml, width = WAVE1[family]
    spec = StructureSpec(
        underlying=und, family=family, direction=view, idea_source=kw.pop("idea_source", "scan"), qty=qty,
        legs=legs, entry_limit_net=net, max_loss_usd=ml * qty, stage_at_entry="probation", width=width,
        max_profit_usd=None if width is None else round((width * 100 - ml) * qty, 2),
        equity_position_id="pos-kkk-1" if family == "protective_put" else None,
        equity_shares=100 * qty if family == "protective_put" else None, **kw)
    order = OrderSpec(limit_net=net, quote_grade="indicative", body={"order_class": "mleg"},
                      mid_net=net, natural_net=round(net + 0.10, 2))
    sig = SignalSnapshot(quote_grade="indicative", spot=100.0, iv_rank=40.0, entry_mid=net,
                         entry_natural=round(net + 0.10, 2), flow_score=0.5, catalyst_kind="none", dte=31)
    return spec, order, sig


def open_filled(ledger: OptionsLedger, family: str, qty: int = 1, fill_net: float | None = None,
                broker_id: str | None = None) -> str:
    spec, order, sig = spec_for(family, qty)
    sid = ledger.open_structure(spec, order, sig)
    cid = ledger.orders(sid)[0]["client_order_id"]
    ledger.order_submitted(cid, broker_id or f"bo-{family}")
    ledger.order_terminal(cid, "filled", qty, spec.entry_limit_net if fill_net is None else fill_net, [f"ev-{sid}"])
    return sid


def leg_fill(cid: str, contract: str, qty: int, price: float, n: int) -> FillEvidence:
    return FillEvidence(f"{cid}-{n}", cid, contract, qty, price, T0)


# per-leg mid prices for the rollback runs: legacy families are quoted at their entry
# value so 691e98a's profit/loss limits stay quiet; no short call is in the money
LEG_MIDS = {
    "long_call": [4.0], "long_put": [4.0], "call_debit_spread": [3.0, 1.0], "put_debit_spread": [3.0, 1.0],
    "put_credit_spread": [2.5, 1.0], "call_credit_spread": [2.5, 1.0], "iron_condor": [0.5, 1.5, 1.5, 0.5],
    "long_straddle": [4.0, 4.0], "long_strangle": [2.5, 2.5], "protective_put": [2.0],
    "index_put_hedge": [8.0, 3.0],
}
SPOTS = {"SPY": 500.0}


def rollback_world(qty: int = 1) -> dict:
    """What the fake broker holds when every wave 1 family is open once."""
    mids: dict[str, float] = {}
    pos: dict[str, int] = {}
    for fam, (und, _view, legs, *_rest) in WAVE1.items():
        mids[und] = SPOTS.get(und, 100.0)
        for lg, mid in zip(legs, LEG_MIDS[fam]):
            mids[lg.contract] = mid
            pos[lg.contract] = pos.get(lg.contract, 0) + lg.sign * lg.ratio * qty
    return {"mids": mids, "positions": pos, "shares": {"KKK": 100 * qty}}


def stressed_world() -> dict:
    """Marks moved hard: credit shapes at about 2x their credit against them,
    debit shapes up about 60%, long volatility down 50%."""
    w = rollback_world()
    m = w["mids"]
    for fam, (_und, _view, legs, *_rest) in WAVE1.items():
        for lg in legs:
            if fam in ("put_credit_spread", "call_credit_spread", "iron_condor"):
                if lg.open_side == "sell":
                    m[lg.contract] = round(m[lg.contract] + (4.0 if fam == "iron_condor" else 3.0), 2)
            elif fam in ("long_straddle", "long_strangle"):
                m[lg.contract] = round(m[lg.contract] * 0.5, 2)
            elif lg.open_side == "buy":
                m[lg.contract] = round(m[lg.contract] * 1.6, 2) if len(legs) == 1 else round(m[lg.contract] + 1.2, 2)
    return w


def itm_short_call_world(spot: float = 108.0) -> dict:
    """FFF and GGG at 108: their short 105 calls are in the money with 0.10 of extrinsic."""
    w = rollback_world()
    for und, fam in (("FFF", "call_credit_spread"), ("GGG", "iron_condor")):
        w["mids"][und] = spot
        for lg in WAVE1[fam][2]:
            if lg.right == "call":
                w["mids"][lg.contract] = round(max(spot - lg.strike, 0.0) + 0.10, 2)
    return w
