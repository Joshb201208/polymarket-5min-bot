"""Risk + lead BLOCK on e5d4bce (binding, 4 Dec 2026) and risk RULING B.

- (b) RULING B: the durable proof-in-progress record is written at a successful TCP
  connect, BEFORE the first API handshake byte (a guarded first send on the SDK socket);
  a failed write sends zero API bytes, ever, and leaves HELD. Real ib_async over a
  loopback socket.
- (a) after the probe, the raw generation-loss handler itself makes the record durable
  HELD and pages critical with the staffed hand-off text (no reconnect, no property read).
- (c) the monitor re-verifies proven probes (refresh), invalidates a proof that went bad,
  pages while the broker is down, and never goes quiet at Stage 1 (risk RULING on 3179d2b: no automatic settlement).
- (d) the possibly-sent flag and the original generation are set before placeOrder; a
  raising send is durable HELD and pages.
Synthetic data only (U0000001, round prices, 0000-padded ids).
"""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace

import pytest

from stock_agent.ibkr import ib_types
from stock_agent.ibkr import write_interlock as wil
from stock_agent.ibkr.orders_store import SqliteOrderStore
from tests.test_ibkr_bootstrap_interlock import DB, _epoch, _rec, dress  # noqa: F401
from tests.test_ibkr_dress_rehearsal import _restore_logging  # noqa: F401
from tests.test_ibkr_entry_fence import _alerts
from tests.test_ibkr_equity import _MARKER, _gateway_marker, make, run  # noqa: F401

real_sdk = pytest.mark.skipif(not ib_types.REAL_IB_ASYNC, reason="needs the real ib_async SDK")


def _p(data):
    return data / (DB + ".write-interlock")


def _cleared(tmp_path, dress):  # noqa: F811 - the fixture
    data = _epoch(tmp_path)
    assert dress(data)[0] == 0
    assert _rec(_p(data))["state"] == wil.CLEARED
    return data


class _Silent:
    """Accepts TCP, snapshots the interlock record when the first API byte arrives, never
    answers (the handshake stalls)."""

    def __init__(self, rec_path):
        self.rec_path, self.nbytes, self.at_first_byte, self.accepted = rec_path, 0, None, 0

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._conn, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _conn(self, r, w):
        self.accepted += 1
        try:
            while chunk := await r.read(4096):
                if self.at_first_byte is None:
                    self.at_first_byte = _rec(self.rec_path)
                self.nbytes += len(chunk)
        except ConnectionError:
            return

    async def stop(self):
        self.server.close()


def _real_client(data, port):
    import ib_async

    from stock_agent.ibkr.client import IbkrClient
    _ib, c0 = make()
    s = dataclasses.replace(c0.settings, host="127.0.0.1", port=port, connect_timeout=0.5)
    return IbkrClient(ib=ib_async.IB(), settings=s, order_store=SqliteOrderStore(data / DB), poll_s=0.01)


@real_sdk
@pytest.mark.real_interlock
@pytest.mark.real_admission
def test_b_the_record_is_durable_before_the_first_handshake_byte_and_a_stall_holds(tmp_path, dress):
    data = _cleared(tmp_path, dress)

    async def go():
        srv = _Silent(_p(data))
        c = _real_client(data, await srv.start())
        try:
            try:
                await asyncio.wait_for(c.connect(), 15)
            except Exception:  # noqa: BLE001
                pass
            assert srv.nbytes > 0 and srv.at_first_byte is not None
            assert srv.at_first_byte.get("proof_started"), srv.at_first_byte   # durable BEFORE byte 1
            assert not c._interlock_armed
        finally:
            await c.aclose()
            c.orders.close()
            await srv.stop()
    run(go())
    assert _rec(_p(data))["state"] == wil.HELD                     # a stalled handshake is not transport


@real_sdk
@pytest.mark.real_interlock
@pytest.mark.real_admission
def test_b_a_failed_boundary_write_sends_zero_api_bytes_ever_and_holds(tmp_path, dress, monkeypatch):
    data = _cleared(tmp_path, dress)
    real_cas, failed = wil.cas, []

    def cas(path, nonce, state, **kw):
        if "proof_started" in kw and not failed:
            failed.append(1)
            raise OSError(5, "I/O error (synthetic)")
        return real_cas(path, nonce, state, **kw)
    monkeypatch.setattr(wil, "cas", cas)

    async def go():
        srv = _Silent(_p(data))
        c = _real_client(data, await srv.start())
        try:
            for _ in range(2):                                     # a retry sends nothing either
                try:
                    await asyncio.wait_for(c.connect(), 15)
                except Exception:  # noqa: BLE001
                    pass
            await asyncio.sleep(0.1)
            assert failed and srv.accepted >= 1 and srv.nbytes == 0
            assert not c._interlock_armed
        finally:
            await c.aclose()
            c.orders.close()
            await srv.stop()
    run(go())
    assert _rec(_p(data))["state"] == wil.HELD


@pytest.mark.real_interlock
@pytest.mark.real_admission
def test_b_the_fake_handshake_is_guarded_too(tmp_path, dress):
    """The mini fake routes its handshake through client.conn.sendMsg like the SDK: the
    record carries proof_started when the first byte is sent."""
    from tests.test_ibkr_bootstrap_interlock import _boot

    data = _cleared(tmp_path, dress)
    at = {}

    class Sent(list):
        def append(self, msg):
            at.setdefault("rec", _rec(_p(data)))
            super().append(msg)

    def tweak(ib):
        ib.client.conn.sent = Sent()

    run(_boot(data, tweak=tweak, must_connect=False))
    assert at["rec"].get("proof_started")


# ================================================================ (a) immediate hold + page

async def _probe_with_stop(tmp_path):
    from tests.test_ibkr_probe_stop_proof import _filled_probe
    from tests.test_ibkr_equity import req

    from stock_agent.probe_policy import probe_stop_cid

    ib, c = await _filled_probe(tmp_path)
    from tests._probe_grant import grant_lane
    with grant_lane(c, c._probe_ref, 27.0):   # unit P: the lane, its grant, the bound id
        await c.submit_order(req(side="sell", qty=1, type="stop", stop_price=27.0, time_in_force="gtc",
                                 position_intent="sell_to_close", client_order_id=probe_stop_cid(c._probe_ref)))
    assert await c.verify_probe_stop("SPYX", 27) is None
    return ib, c


@pytest.mark.parametrize("how", ["1100", "1101", "disconnect"])
def test_a_the_raw_loss_handler_itself_holds_durably_and_pages_with_the_handoff(tmp_path, how, monkeypatch):
    from stock_agent.ibkr import client as client_mod

    async def go():
        ib, c = await _probe_with_stop(tmp_path)
        seen = _alerts(c)
        monkeypatch.setattr(type(c), "post_probe_held", property(lambda s: pytest.fail("property read")))
        connects = []
        monkeypatch.setattr(c, "connect", lambda *a, **k: connects.append(1))
        if how == "disconnect":
            ib.disconnect()
        else:
            ib.errorEvent.emit(-1, int(how), "connectivity (synthetic)", None)   # synchronous, no await
        path = wil.interlock_path(c.orders)
        assert wil.read_record(path)[0]["state"] == wil.HELD
        pages = [x for x in seen if x[0] == "critical" and "all writes held" in x[1]]
        assert pages and client_mod.IbkrClient.POST_PROBE_HANDOFF in pages[0][2]
        # superseded by the risk RULING on 3179d2b: the exact staffed text (no unconditional "place a stop")
        from stock_agent.probe_policy import PROBE_STAFFED_TEXT
        assert client_mod.IbkrClient.POST_PROBE_HANDOFF == PROBE_STAFFED_TEXT
        assert "no working, pending, or unresolved SELL" in PROBE_STAFFED_TEXT
        assert connects == []
        monkeypatch.undo()
        await c.aclose()
    run(go())


# ================================================================ (d) pre-send mark

def test_d_the_mark_and_original_generation_precede_placeorder_and_a_raise_holds(tmp_path):
    from tests.test_ibkr_entry_fence import _send
    from tests.test_ibkr_probe_send import _armed, _quote

    async def go():
        ib, c = await _armed(tmp_path)
        gen0, inside = c.session.connection_generation, {}

        def place(contract, order):
            inside.update(sent=c._probe_sent, gen=c._probe_gen)
            raise RuntimeError("send raised (synthetic)")
        ib.placeOrder = place
        seen = _alerts(c)
        try:
            await _send(c, _quote(ib))
        except Exception:  # noqa: BLE001
            pass
        try:
            assert inside == {"sent": True, "gen": gen0}
            assert wil.read_record(wil.interlock_path(c.orders))[0]["state"] == wil.HELD
            assert [x for x in seen if x[0] == "critical"]
        finally:
            await c.aclose()
    run(go())


# ================================================================ (c) the monitor

def _engine(world, tmp_path, monkeypatch):
    from tests.test_ibkr_probe_lifecycle import _book, _setup

    eng, calls = _setup(world, tmp_path, monkeypatch)
    eng.broker.ready, eng.broker.connection_generation = True, 4
    assert run(eng.run_ibkr_probe(_book)).filled_qty == 1
    assert calls["verify"] == ["SPYX"] and eng.unproven_probes() == []
    return eng, calls


def _crit(eng):
    return [t for s, t, _ in eng.alerts if s == "critical"]


def test_c_refresh_re_verifies_a_proven_probe_and_invalidates_a_bad_proof(world, tmp_path, monkeypatch):
    eng, calls = _engine(world, tmp_path, monkeypatch)
    run(eng.recheck_probe_stops())
    assert calls["verify"] == ["SPYX"]                               # plain cycle: proven = not re-read
    calls["proof"] = "0 working SELL order(s) of conId 1, not exactly one own stop"
    run(eng.recheck_probe_stops(refresh=True))
    assert calls["verify"] == ["SPYX", "SPYX"] and _crit(eng) and calls["freeze"]
    assert eng.unproven_probes() != []                               # the stored proof is dead
    calls["proof"] = ""
    run(eng.recheck_probe_stops())
    assert eng.unproven_probes() == []                               # a fresh strict proof restores it


def test_c_invalidate_on_loss_freezes_at_once(world, tmp_path, monkeypatch):
    eng, calls = _engine(world, tmp_path, monkeypatch)
    assert eng.invalidate_probe_proofs("IBKR is down (test)") == 1
    assert eng.unproven_probes() != [] and calls["freeze"]


@pytest.mark.parametrize("flat", [None, "1 order(s) of conId 1 still listed", "no fresh positions read"])
def test_c_closed_is_never_quiet_at_stage_1(world, tmp_path, monkeypatch, flat):
    """Superseded by the risk RULING on 3179d2b: at Stage 1 there is no automatic
    settlement. A closed probe is never taken out of the monitor, even when a (legacy)
    flat verifier would say flat: the stop re-check runs and pages."""
    eng, calls = _engine(world, tmp_path, monkeypatch)
    meta = eng.ledger.open_position_meta("SPYX")
    with eng.ledger.store.transaction() as conn:
        conn.execute("UPDATE positions_meta SET closed_at=? WHERE symbol=?", ("2026-11-23T15:00:00", "SPYX"))
    assert eng.ledger.open_position_meta("SPYX") is None and meta is not None
    asked = []

    async def verify_probe_flat(symbol, ref=None):
        asked.append(symbol)
        return flat
    eng.broker.verify_probe_flat = verify_probe_flat
    calls["proof"] = "the bot has no recorded stop price for the probe position"
    crit0 = len(_crit(eng))
    run(eng.recheck_probe_stops(refresh=True))
    assert asked == []                                    # the settle verifier is not in the path
    assert len(_crit(eng)) > crit0 and eng.filled_probes() != []


def test_c_scheduler_pages_every_tick_while_down_and_on_a_post_probe_hold(monkeypatch):
    from stock_agent.scheduler import StockAgentScheduler

    alerts = []

    async def alert(sev, title, body, *, key=None):
        alerts.append((sev, key))

    inval = []
    fake = SimpleNamespace(_shutdown=False, _probe_monitor_generation=None, _probe_monitor_at=None,
                           _probe_monitor_mark=None, PROBE_MONITOR_REFRESH_S=60.0, _alert=alert,
                           engine=SimpleNamespace(invalidate_probe_proofs=lambda why: inval.append(why) or 1))
    fake.broker = SimpleNamespace(post_probe_hold_reason="connection changed after the probe (test)")
    fake._session_broker = lambda: True
    fake._broker_read_generation = lambda: None                  # down
    for _ in range(3):
        run(StockAgentScheduler._monitor_probe_stops(fake))
    assert [k for s, k in alerts if s == "critical"].count("ibkr-probe-monitor-down") == 3
    assert [k for s, k in alerts if s == "critical"].count("ibkr-post-probe-held") == 3
    assert len(inval) == 3
