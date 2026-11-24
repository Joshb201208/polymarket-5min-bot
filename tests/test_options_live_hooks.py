"""Real-money epoch hooks on the options desk (state_ledger_engineer; options_engineer reviews).

Lead rulings: real commissions (all-in figure and currency) replace the modelled fee; a
non-USD fee without a broker rate stays provisional and alerts once; a fill correction
re-proves the order; watch-only legs are never adopted, closed or repaired. The Alpaca
book is untouched. Synthetic shapes only.
"""

from __future__ import annotations

import json

from stock_agent import broker_epoch
from stock_agent import options_live_hooks as hooks
from stock_agent.reconcile import FILL_CORRECTIONS_KEY
from tests.test_options_desk_engine_gates import evaluate, seed
from tests.test_options_desk_r6_scoring import STRADDLE, _desk, run


def _ibkr(st, world):
    broker_epoch.stamp_new(st, "ibkr", world.clock.now(), previous={"broker": "alpaca", "until": "x"})


def _with_fees(monkeypatch, m, fee="1.30", ccy="USD"):
    real = m.broker.get_activities

    async def fees(*a, **k):
        return [dict(x, commission=fee, commission_currency=ccy) for x in await real(*a, **k)]

    monkeypatch.setattr(m.broker, "get_activities", fees)


def _fees(st, cid):
    return st.conn.execute("SELECT actual_fees_usd FROM opt_orders WHERE client_order_id=?", (cid,)).fetchone()[0]


def _open(world, tmp_path, monkeypatch, live=True, **kw):
    seed(world, STRADDLE)
    m, st = _desk(world, tmp_path, STRADDLE)
    if live:
        _ibkr(st, world)
    _with_fees(monkeypatch, m, **kw)
    s = m.get(evaluate(m, STRADDLE, world).opened)
    return m, st, s, s.leg_fills[0]["cid"]


def test_live_epoch_records_real_commissions_on_proof(world, tmp_path, monkeypatch):
    m, st, s, cid = _open(world, tmp_path, monkeypatch)
    assert {f["proof"] for f in s.leg_fills} == {"activity"}
    assert _fees(st, cid) == round(1.30 * len(s.leg_fills), 4)
    assert cid not in (m.meta.get("fee_pending") or {})


def test_alpaca_book_keeps_the_modelled_fee(world, tmp_path, monkeypatch):
    m, st, s, cid = _open(world, tmp_path, monkeypatch, live=False)
    assert _fees(st, cid) is None and not m.meta.get("fee_pending")


def test_non_usd_fee_without_rate_is_provisional_alerts_once_then_converts(world, tmp_path, monkeypatch):
    m, st, s, cid = _open(world, tmp_path, monkeypatch, fee="2.00", ccy="SGD")
    assert _fees(st, cid) is None and cid in m.meta["fee_pending"]
    run(m.retry_fill_proofs())                                     # still no rate: no second alert
    assert m.meta["fee_ccy_alerted"] == [cid]
    assert len([a for a in m.alerts.sent if "fee currency unknown" in a[1]]) == 1
    m.fee_fx_to_usd = {"SGD": 0.75}                                # broker ExchangeRate arrives
    run(m.retry_fill_proofs())
    assert _fees(st, cid) == round(2.00 * 0.75 * len(s.leg_fills), 4)
    assert cid not in m.meta["fee_pending"]


def test_fill_correction_reproves_the_order(world, tmp_path, monkeypatch):
    m, st, s, cid = _open(world, tmp_path, monkeypatch)
    old = s.leg_fills[0]["slice_id"]
    st.kv_set(FILL_CORRECTIONS_KEY, [{"replaced": [old], "activity_id": "new-1", "order_id": None,
                                      "client_order_id": None, "symbol": s.leg_fills[0]["contract"], "at": "t"}])
    run(m.retry_fill_proofs())
    assert {f["proof"] for f in s.leg_fills} == {"activity"}      # re-proved from the venue fills
    assert m.meta["fill_corrections_seen"] == ["new-1"]
    before = list(s.leg_fills)
    run(m.retry_fill_proofs())                                     # handled once
    assert s.leg_fills == before


class _Core:
    def __init__(self, rows, live=True):
        self.rows, self.meta = rows, {}
        self._live = live

    def query(self, sql, args=()):
        return [(sym, json.dumps(n)) for sym, n in self.rows]

    def kv_get(self, key, default=None):
        return default


def test_adoption_waits_for_core_classification_and_skips_watch_only(monkeypatch):
    core = _Core([("AAA261224C00100000", {}), ("BBB261224P00095000", {"watch_only": True})])
    book = type("B", (), {"store": core})()
    monkeypatch.setattr(broker_epoch, "watch_only_foreign", lambda store: True)
    ok, held = hooks.split_adoptable(book, ["AAA261224C00100000", "BBB261224P00095000", "CCC261224C00050000"])
    assert ok == {"AAA261224C00100000"} and held == {"BBB261224P00095000", "CCC261224C00050000"}
    assert hooks.watch_only_contracts(book) == frozenset({"BBB261224P00095000"})
    monkeypatch.setattr(broker_epoch, "watch_only_foreign", lambda store: False)    # Alpaca: unchanged
    ok, held = hooks.split_adoptable(book, ["CCC261224C00050000"])
    assert ok == {"CCC261224C00050000"} and not held and hooks.watch_only_contracts(book) == frozenset()


def test_collapse_for_reproof_sums_slices():
    fills = [{"cid": "c", "purpose": "open", "contract": "X", "qty": 1, "price": 1.0, "at": "a", "proof": "activity"},
             {"cid": "c", "purpose": "open", "contract": "X", "qty": 3, "price": 2.0, "at": "b", "proof": "activity"},
             {"cid": "d", "purpose": "open", "contract": "Y", "qty": -1, "price": 5.0, "at": "a", "proof": "activity"}]
    out = hooks.collapse_for_reproof(fills, "c")
    rec = next(f for f in out if f["cid"] == "c")
    assert rec["qty"] == 4 and rec["price"] == 1.75 and rec["proof"] == "order_record" and rec["at"] == "b"
    assert any(f["cid"] == "d" for f in out)


def test_correction_with_failed_order_lookup_is_reproved_by_the_retry(world, tmp_path, monkeypatch):
    m, st, s, cid = _open(world, tmp_path, monkeypatch)
    st.kv_set(FILL_CORRECTIONS_KEY, [{"replaced": [s.leg_fills[0]["slice_id"]], "activity_id": "new-2",
                                      "order_id": None, "client_order_id": cid, "symbol": None, "at": "t"}])
    real = m.broker.get_order_by_client_id
    calls = {"n": 0}

    async def flaky(c):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("lookup down")
        return await real(c)

    monkeypatch.setattr(m.broker, "get_order_by_client_id", flaky)
    assert run(m.retry_fill_proofs()) == 1          # same pass: the order_record fallback is re-proved
    assert {f["proof"] for f in s.leg_fills} == {"activity"} and m.meta["fill_corrections_seen"] == ["new-2"]


def test_retry_with_nothing_to_do_does_not_save(world, tmp_path, monkeypatch):
    m, st, s, cid = _open(world, tmp_path, monkeypatch)
    saves = {"n": 0}
    orig = m._save
    monkeypatch.setattr(m, "_save", lambda *a, **k: (saves.__setitem__("n", saves["n"] + 1), orig(*a, **k)))
    run(m.retry_fill_proofs())
    assert saves["n"] == 0
