"""Lead A1/A2/A3 on 3179d2b (tester q5): A's bootstrap clear and the probe quote.

A1  the read_only clear judges this connection's last account summary
    (IbkrClient.clear_account_reason): one finite row per required USD tag for the pinned
    account, no contradictory duplicate, NetLiquidation > 0, TotalCashValue >= 0.
A2  bootstrap_inventory uses the one strict position intake: two rows for one
    (account, conId), even both exactly zero, refuse.
A3  probe_price: a quote object with no ask_size has no displayed offer size (refused).
Synthetic fixtures only.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from stock_agent.ibkr.account_proof import REQUIRED_USD, Capture, Row
from stock_agent.ibkr.client import IbkrClient, probe_price
from tests.test_ibkr_equity import LIVE, _MARKER, _gateway_marker, run  # noqa: F401

NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------------ A1

def _summary(gen, **over):
    cap = Capture(req_id=1, generation=gen)
    vals = {t: "10000" for t in REQUIRED_USD}
    vals.update(over)
    for tag, v in vals.items():
        if v is not None:
            cap.add(Row(LIVE, tag, v, "USD"))
    cap.end()
    return cap


def _fake(summary, gen=3, account=LIVE):
    return SimpleNamespace(_clear_summary=summary, account=account,
                           session=SimpleNamespace(connection_generation=gen))


def _why(**over):
    return IbkrClient.clear_account_reason(_fake(_summary(3, **over)))


def test_a1_control_a_funded_cash_account_is_coherent():
    assert _why() is None
    assert _why(TotalCashValue="0", GrossPositionValue="0") is None   # no positions, zero cash allowed


@pytest.mark.parametrize("over", [
    {"NetLiquidation": "-10000"}, {"NetLiquidation": "0"}, {"NetLiquidation": "nan"},
    {"NetLiquidation": "inf"}, {"NetLiquidation": None}, {"TotalCashValue": "-10000"},
    {"TotalCashValue": "nan"}, {"BuyingPower": "inf"}, {"ExcessLiquidity": None},
])
def test_a1_a_bad_required_number_refuses(over):
    why = _why(**over)
    assert why is not None
    assert "10000" not in why                                   # P2: no amount in the reason


def test_a1_contradictory_duplicate_refuses():
    cap = _summary(3)
    cap.add(Row(LIVE, "NetLiquidation", "20000", "USD"))
    assert "contradictory" in IbkrClient.clear_account_reason(_fake(cap))


def test_a1_a_non_usd_line_is_not_required_and_does_not_refuse():
    cap = _summary(3)
    cap.add(Row(LIVE, "TotalCashValue", "-3", "EUR"))           # a small foreign-currency line
    cap.add(Row(LIVE, "AccruedCash", "1", "USD"))
    assert IbkrClient.clear_account_reason(_fake(cap)) is None


def test_a1_another_generation_or_no_summary_refuses():
    assert IbkrClient.clear_account_reason(_fake(_summary(2), gen=3)) is not None
    assert IbkrClient.clear_account_reason(_fake(None)) is not None


def test_a1_a_row_for_another_account_refuses():
    cap = Capture(req_id=1, generation=3)
    for t in REQUIRED_USD:
        cap.add(Row("U0000009", t, "10000", "USD"))
    cap.end()
    assert IbkrClient.clear_account_reason(_fake(cap)) is not None


# ------------------------------------------------------------------ A2

def test_a2_two_zero_rows_for_one_contract_refuse_the_bootstrap(tmp_path):
    from tests.ibkr_mini_fake import Position
    from tests.test_ibkr_entry_fence import _client
    from tests.test_ibkr_equity import stock

    async def go():
        ib, c = await _client(tmp_path, stage=1, lot=0)
        try:
            assert (await c.bootstrap_inventory())["ok"] is True          # control: flat clears
            ib.positions[:] = [Position(LIVE, stock("SPYX", 1000001), 0.0, 40.0)]
            once = await c.bootstrap_inventory()        # LR7 v2 / V2-B: changed since the last helper read: refuses once
            assert once["ok"] is False and "changed" in once["incoherent"]
            assert (await c.bootstrap_inventory())["ok"] is True          # one zero row is flat
            ib.positions.append(Position(LIVE, stock("SPYX", 1000001), 0.0, 40.0))
            bad = await c.bootstrap_inventory()
            assert bad["ok"] is False, bad
        finally:
            await c.aclose()
    run(go())


# ------------------------------------------------------------------ A3

def _tk():
    return dict(symbol="SPYX", limit="30", max_cost="37.50")


def test_a3_a_quote_without_an_ask_size_attribute_is_refused():
    q = SimpleNamespace(symbol="SPYX", bid=29.9, ask=30.0, as_of=NOW, source="alpaca_iex_book")
    price, why = probe_price(q, NOW, _tk(), feed="iex")
    assert price is None and "offer size" in why


def test_a3_control_with_an_ask_size_it_prices():
    q = SimpleNamespace(symbol="SPYX", bid=29.9, ask=30.0, as_of=NOW, source="alpaca_iex_book", ask_size=100)
    assert probe_price(q, NOW, _tk(), feed="iex")[0] is not None


# ------------------------------------------------------------------ risk on 533407f (1): the
# summary is part of the final bounded proof; no earlier Boolean is consumed at the CAS

def test_r1_the_bound_checks_refuse_another_generation_an_open_summary_and_age():
    import time

    fake = _fake(_summary(3))
    fake._clear_summary_mono = time.monotonic()
    assert IbkrClient.clear_account_reason(fake, generation=3, since_mono=fake._clear_summary_mono - 1,
                                           max_age_s=60) is None
    assert "another connection" in IbkrClient.clear_account_reason(fake, generation=2)
    assert "before the inventory" in IbkrClient.clear_account_reason(fake, since_mono=time.monotonic() + 1)
    fake._clear_summary_mono = time.monotonic() - 61
    assert "older" in IbkrClient.clear_account_reason(fake, max_age_s=60)
    open_cap = _summary(3)
    open_cap.ended = False
    assert "did not complete" in IbkrClient.clear_account_reason(_fake(open_cap))


from tests.test_ibkr_bootstrap_interlock import DB, _epoch, _rec, dress  # noqa: E402,F401
from tests.test_ibkr_dress_rehearsal import _restore_logging  # noqa: E402,F401
from stock_agent.ibkr import write_interlock as wil  # noqa: E402


def _bump(c):
    c.ib.errorEvent.emit(-1, 1100, "synthetic connectivity", None)


def _new_position(c):
    from tests.ibkr_mini_fake import Position
    from tests.test_ibkr_equity import stock
    c.ib.positionEvent.emit(Position(LIVE, stock("SPYX", 1000001), 1.0, 40.0))


def _refuses(tmp_path, dress, monkeypatch, *, before_inv=None, during_refresh=None, skip_refresh=False,
             slow=False, stall=False):
    import asyncio

    data = _epoch(tmp_path)
    p = data / (DB + ".write-interlock")
    before = p.read_bytes()
    real_inv, real_refresh = IbkrClient.bootstrap_inventory, getattr(IbkrClient, "refresh_clear_summary", None)
    seen: dict = {}

    async def inv(self):
        if stall:
            await asyncio.sleep(0.6)                  # the earlier checks age; the inventory is fresh
        if before_inv:
            g0 = self.session.connection_generation
            before_inv(self)
            self.ib.errorEvent.emit(-1, 1102, "synthetic connectivity restored", None)
            for _ in range(600):                      # the reconcile of the new generation (its
                # clock check spaces 3 samples 1.1 s apart in real time here, plus a backoff)
                if self.session.ready and self.session.connection_generation > g0 \
                        and self.reconciled_generation == self.session.connection_generation:
                    break
                await asyncio.sleep(0.01)
            seen["gen"] = (g0, self.session.connection_generation, self.session.ready)
        got = await real_inv(self)
        seen["inv_ok"] = got.get("ok")
        return got

    async def refresh(self):
        if skip_refresh:
            return None
        await real_refresh(self)
        if during_refresh:
            during_refresh(self)
        if slow:
            await asyncio.sleep(0.6)
    monkeypatch.setattr(IbkrClient, "bootstrap_inventory", inv)
    monkeypatch.setattr(IbkrClient, "refresh_clear_summary", refresh, raising=False)
    if slow or stall:
        monkeypatch.setattr(IbkrClient, "BOOTSTRAP_READ_S", 0.5)
    rc, out, rows = dress(data)
    assert rc == 1 and "RESULT FAIL" in out, out[-800:]
    assert _rec(p)["state"] == wil.BOOTSTRAP and p.read_bytes() == before
    assert rows["clear_bootstrap"]["cleared"] is False, rows["clear_bootstrap"]
    if before_inv:
        assert seen["inv_ok"] is True and seen["gen"][1] > seen["gen"][0], seen   # risk's exact shape
    return rows["clear_bootstrap"]["why"]


def test_r1_control_the_refreshed_clear_still_clears(tmp_path, dress):
    data = _epoch(tmp_path)
    rc, out, rows = dress(data)
    assert rc == 0 and rows["clear_bootstrap"]["cleared"] is True, out[-800:]


def test_r1_a_summary_taken_before_the_inventory_never_clears(tmp_path, dress, monkeypatch):
    why = _refuses(tmp_path, dress, monkeypatch, skip_refresh=True)
    assert "read before the inventory" in why


def test_r1_gen_a_summary_then_a_clean_gen_b_inventory_never_clears(tmp_path, dress, monkeypatch):
    assert "connection changed after the earlier checks" in _refuses(tmp_path, dress, monkeypatch,
                                                                     before_inv=_bump)


def test_r1_a_generation_bump_during_the_summary_refresh_never_clears(tmp_path, dress, monkeypatch):
    assert "did not hold up to the write" in _refuses(tmp_path, dress, monkeypatch, during_refresh=_bump)


def test_r1_a_position_event_during_the_summary_refresh_never_clears(tmp_path, dress, monkeypatch):
    assert "did not hold up to the write" in _refuses(tmp_path, dress, monkeypatch,
                                                      during_refresh=_new_position)


def test_r1_a_summary_refresh_that_ages_the_inventory_past_the_window_never_clears(tmp_path, dress,
                                                                                    monkeypatch):
    assert "did not hold up to the write" in _refuses(tmp_path, dress, monkeypatch, slow=True)


# ------------------------------------------------------------------ risk on 533407f (2): the
# stored stop proof is bound to the broker change mark and compared on every read

def test_r2_a_mark_moved_after_the_proof_unproves_it_immediately(world, tmp_path, monkeypatch):
    from tests.test_ibkr_r15_e5d_fixes import _engine

    eng, _calls = _engine(world, tmp_path, monkeypatch)
    ref = eng.filled_probes()[0].client_order_id
    mark = {"v": 5}
    eng.broker.probe_event_mark = lambda: mark["v"]
    assert run(eng._verify_probe_stop("SPYX", ref)) is True
    assert not [i for i in eng.unproven_probes() if i is None or i.client_order_id == ref]   # control
    mark["v"] += 1                                    # an order / fill / position event after publishing
    assert [i for i in eng.unproven_probes() if i is not None and i.client_order_id == ref]
    mark["v"] -= 1
    assert not [i for i in eng.unproven_probes() if i is None or i.client_order_id == ref]


def test_r2_an_unknown_mark_or_a_proof_without_one_is_no_proof(world, tmp_path, monkeypatch):
    from tests.test_ibkr_r15_e5d_fixes import _engine

    eng, _calls = _engine(world, tmp_path, monkeypatch)
    ref = eng.filled_probes()[0].client_order_id
    eng.broker.probe_event_mark = lambda: 7
    assert run(eng._verify_probe_stop("SPYX", ref)) is True
    key = eng.PROBE_PROOF_KEY + ref
    proof = dict(eng._kv_get(key))
    assert proof["mark"] == 7

    def boom():
        raise RuntimeError("x")
    eng.broker.probe_event_mark = boom
    assert [i for i in eng.unproven_probes() if i is not None and i.client_order_id == ref]
    eng.broker.probe_event_mark = lambda: 7
    proof.pop("mark")
    eng._kv_set(key, proof)                           # a legacy proof without a mark
    assert [i for i in eng.unproven_probes() if i is not None and i.client_order_id == ref]


def test_r1_earlier_checks_older_than_the_window_never_clear(tmp_path, dress, monkeypatch):
    assert "older than the evidence window" in _refuses(tmp_path, dress, monkeypatch, stall=True)


# ------------------------------------------------------------------ risk on d46d2b6: Stage 1's
# reduced stop-proof contract is exact (broker +1, own +1, foreign zero, stop +1)

def _foreign_exec(c, side, exec_id, perm=7000001):
    from datetime import datetime as _dt
    from types import SimpleNamespace as NS

    from tests.test_ibkr_entry_fence import SPYX_CON
    from tests.test_ibkr_equity import stock

    ex = NS(execId=exec_id, side=side, shares=1.0, price=30.0, permId=perm, orderId=0, clientId=0,
            orderRef="", acctNumber=LIVE, cumQty=1.0, liquidation=0, time=_dt.now(timezone.utc))
    assert c.fills.record_execution(stock("SPYX", SPYX_CON), ex)


@pytest.mark.parametrize("case", ["foreign_sell_flat", "foreign_buy_two", "foreign_round_trip"])
def test_d1_a_foreign_fill_netted_against_the_probe_is_never_protection(tmp_path, case):
    from tests.ibkr_mini_fake import Position
    from tests.test_ibkr_entry_fence import SPYX_CON
    from tests.test_ibkr_equity import stock
    from tests.test_ibkr_r15_e5d_fixes import _probe_with_stop

    async def go():
        ib, c = await _probe_with_stop(tmp_path)            # control: +1 / +1 / 0 / stop +1 proven
        n_cancel = len(ib.cancelled)
        if case == "foreign_sell_flat":
            _foreign_exec(c, "SLD", "0000f1.01")
            ib.positions = [Position(LIVE, stock("SPYX", SPYX_CON), 0.0, 30.0)]
        elif case == "foreign_buy_two":
            _foreign_exec(c, "BOT", "0000f2.01")
            ib.positions = [Position(LIVE, stock("SPYX", SPYX_CON), 2.0, 30.0)]
        else:                                                 # foreign net zero: still not protection
            _foreign_exec(c, "BOT", "0000f3.01")
            _foreign_exec(c, "SLD", "0000f4.01", perm=7000002)
        why = await c.verify_probe_stop("SPYX", 27)
        assert why is not None and "foreign" in why, why
        assert len(ib.cancelled) == n_cancel                  # no auto-cancel: page and stay frozen
        assert "7000001" not in why and "7000002" not in why
        await c.aclose()
    run(go())


def test_d1_control_the_exact_probe_is_still_proven(tmp_path):
    from tests.test_ibkr_r15_e5d_fixes import _probe_with_stop

    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        assert await c.verify_probe_stop("SPYX", 27) is None
        await c.aclose()
    run(go())
def _exec_row(c, side, exec_id, *, con, symbol="SPYX", perm=7000001, ref="", acct=LIVE):
    from datetime import datetime as _dt
    from types import SimpleNamespace as NS

    from tests.test_ibkr_equity import stock

    ex = NS(execId=exec_id, side=side, shares=1.0, price=30.0, permId=perm, orderId=0, clientId=0,
            orderRef=ref, acctNumber=acct, cumQty=1.0, liquidation=0, time=_dt.now(timezone.utc))
    assert c.fills.record_execution(stock(symbol, con), ex)


async def _restarted(ib, c):
    """A new client on the same order store and journal; the stop's raw status re-delivered."""
    from stock_agent.ibkr.client import IbkrClient
    from tests.test_ibkr_equity import skip_clock

    from stock_agent.probe_policy import probe_stop_cid

    stop = next(t for t in ib.trades() if getattr(t.order, "orderRef", "") == probe_stop_cid(c._probe_ref))
    c2 = IbkrClient(ib=ib, settings=c.settings, order_store=c.orders, fill_journal=c.fills, poll_s=0.01,
                    clock=lambda: ib.now)
    skip_clock(c2)
    c2.PROBE_STOP_WAIT_S, c2.PROBE_STOP_POLL_S = 0.05, 0.01
    await c.aclose()
    assert await c2.connect()
    await c2.get_account()
    ib.status(stop, "Submitted", filled=0)
    return c2


@pytest.mark.parametrize("restart", [False, True], ids=["live", "restart"])
@pytest.mark.parametrize("case", ["con0_foreign_round_trip", "con0_own_ref", "con0_blank_account",
                                  "con0_other_symbol", "other_conid_same_symbol", "con0_other_account"])
def test_d2_an_execution_without_a_usable_conid_that_may_be_the_probe_is_unproven(tmp_path, case, restart):
    """Lead/risk on 77b7db0: the exact-conId sums skip con_id-0 rows, so a manual SELL + BUY
    journalled without a conId would pass (broker +1, exact stop). Unproven unless the row is
    positively another account or another symbol; durable across a restart."""
    from tests.test_ibkr_entry_fence import SPYX_CON
    from tests.test_ibkr_r15_e5d_fixes import _probe_with_stop

    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        n_cancel = len(ib.cancelled)
        if case == "con0_foreign_round_trip":
            _exec_row(c, "SLD", "0000c1.01", con=0)
            _exec_row(c, "BOT", "0000c2.01", con=0, perm=7000002)
        elif case == "con0_own_ref":
            own = next(a for a in c.fills.activities() if a["con_id"] == SPYX_CON)
            _exec_row(c, "SLD", "0000c3.01", con=0, perm=int(own["order_id"]), ref=own["client_order_id"])
        elif case == "con0_blank_account":
            _exec_row(c, "SLD", "0000c4.01", con=0, acct="")
        elif case == "con0_other_symbol":
            _exec_row(c, "BOT", "0000c5.01", con=0, symbol="QQQX")
        elif case == "other_conid_same_symbol":
            _exec_row(c, "BOT", "0000c6.01", con=SPYX_CON + 1)
        else:
            _exec_row(c, "BOT", "0000c7.01", con=0, acct="U0000009")
        if restart:
            c = await _restarted(ib, c)
        why = await c.verify_probe_stop("SPYX", 27)
        if restart:
            # risk ruling on B4 (a): a restarted process has no independently bound exact
            # probe ref, so the working stop is never proven at Stage 1 (held), whatever the row
            assert why is not None, why
            assert "7000001" not in why and "7000002" not in why
        elif case in ("con0_other_symbol", "other_conid_same_symbol", "con0_other_account"):
            assert why is None, why
        else:
            assert why is not None and "conId" in why, why
            assert "7000001" not in why and "7000002" not in why
        assert len(ib.cancelled) == n_cancel
        await c.aclose()
    run(go())
