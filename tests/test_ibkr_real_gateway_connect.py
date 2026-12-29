"""Lead 29 Dec (real Gateway, notes/ibkr/REAL_GATEWAY_DEFECTS_2026-12-29.md): the two
code defects the first live read-only connect found, pinned against the REAL ib_async
2.1.0 future table (ib_async.wrapper.Wrapper.startReq / _endReq: one future per constant
key, a second request replaces the first one's future, which then never resolves).

1. connect()'s own resync and the supervisor's raced on one generation; the second
   reqAllOpenOrders orphaned the first ("resync failed (timeout reqAllOpenOrders)").
2. The real Gateway silently drops a reqCurrentTime sent less than ~1 s after the previous
   one on the same connection; three back-to-back clock samples hung on sample 2.

The transport below answers like the Gateway did tonight: replies arrive on later loop
turns (never inside the request call), routed through the real Wrapper's keyed futures.
The mini fake supplies everything else. Synthetic account only (U0000001).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import tests.test_ibkr_equity as te
from stock_agent.broker import BrokerError
from stock_agent.ibkr import client as client_mod
from tests.ibkr_mini_fake import MiniIB
from tests.test_ibkr_equity import _gateway_marker, run  # noqa: F401  (autouse marker fixture)

ib_async = pytest.importorskip("ib_async")
from ib_async.wrapper import Wrapper  # noqa: E402


class KeyedWire(MiniIB):
    """MiniIB whose constant-keyed reads go through a real ib_async Wrapper future table.
    ``mono``: the client session's monotonic clock (wired by ``_make``), so the Gateway's
    reqCurrentTime gap rule and the client's spacing read the same clock."""

    clock_min_gap = 1.0

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.real = Wrapper(ib_async.IB())         # the SDK's own startReq/_endReq
        self.sent: list[str] = []
        self.dropped: list[str] = []
        self.mono = None
        self._clock_last: float | None = None
        self.on_clock_send = None                  # test hook, called after each send
        self.hold_next = False                     # answer the next one only later (late reply)
        self.held: list = []

    def _reply(self, fn, *args) -> None:
        asyncio.get_running_loop().call_soon(fn, *args)

    async def connectAsync(self, *a, **kw):
        await asyncio.sleep(0)                     # the real handshake yields to other tasks
        return await super().connectAsync(*a, **kw)

    def reqAllOpenOrdersAsync(self):
        fut = self.real.startReq("openOrders")
        self.sent.append("openOrders")

        def answer():
            listed = self._listed()
            for t in listed:
                self.wrapper.openOrder(t.order.orderId, t.contract, t.order, type("S", (), {"status": t.orderStatus.status})())
                if self.status_on_listing:
                    self.status(t, t.orderStatus.status)
            self.real._results.setdefault("openOrders", []).extend(listed)
            self.real.openOrderEnd()               # wrapper: _endReq("openOrders")
        self._reply(answer)
        return fut

    def reqPositionsAsync(self):
        fut = self.real.startReq("positions")
        self.sent.append("positions")

        def answer():
            self.real._results.setdefault("positions", []).extend(self.positions)
            self.real.positionEnd()                # wrapper: _endReq("positions")
        self._reply(answer)
        return fut

    def reqCurrentTimeAsync(self):
        fut = self.real.startReq("currentTime")
        self.sent.append("currentTime")
        now = self.mono()
        last, self._clock_last = self._clock_last, now
        if last is not None and now - last < self.clock_min_gap:
            self.dropped.append("currentTime")    # the real Gateway never answers it
            self._clock_last = last                # measured from the last ANSWERED one
            return fut
        t = (self.now + self.gateway_clock_offset).timestamp()
        if self.hold_next:                         # slower than the client's timeout
            self.hold_next = False
            self.held.append((self.connect_calls, int(t)))
        else:
            self._reply(self.real.currentTime, int(t))  # wrapper: whole epoch seconds, tz-aware
        if self.on_clock_send is not None:
            self.on_clock_send()
        return fut

    def release_held(self) -> None:
        """The late answer arrives now: the real Wrapper hands it to whatever "currentTime"
        future is current (the protocol message carries no request id). An answer held on a
        socket that has since been closed never arrives: a closed transport delivers nothing,
        and the new socket's stream starts empty."""
        for on, t in self.held:
            if on == self.connect_calls and self.connected:
                self._reply(self.real.currentTime, t)
        self.held.clear()


# The live spend proof's settled date must be today in both UTC and New York (Risk, 29 Dec
# 2026): the tests that need a permit run at a fixed weekday midday UTC, not the wall clock.
MIDDAY = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)


def _make(monkeypatch, now=None):
    monkeypatch.setattr(te, "MiniIB", KeyedWire)
    ib, c = te.make()
    ib.now = now or datetime.now(timezone.utc)
    return ib, c


def _orphans(ib) -> list[str]:
    return [k for k, f in ib.real._futures.items() if isinstance(k, str) and not f.done()]


def test_connect_racing_the_supervisor_runs_exactly_one_resync(monkeypatch):
    """(a) Before the fix the supervisor's resync overlapped connect()'s own on generation
    1: two reqAllOpenOrders, the first future orphaned, connect's resync timed out."""
    ib, c = _make(monkeypatch)
    runs: list[int] = []
    orig = c._resync

    async def counted():
        runs.append(c.session.connection_generation)
        await orig()
    c.session._resync_cbs[:] = [counted if cb == orig else cb for cb in c.session._resync_cbs]

    async def go():
        ok = await c.connect()
        for _ in range(20):                        # the supervisor gets every chance to start another
            await asyncio.sleep(0)
        return ok
    try:
        assert run(go()) is True
        assert runs == [1]                         # exactly one resync for generation 1
        assert ib.sent.count("openOrders") == 1 and ib.sent.count("positions") == 1
        assert _orphans(ib) == [] and ib.dropped == []
        assert c.session.ready and c.session.reconciled_generation == c.session.connection_generation == 1
        assert c.session.status_reason is None
    finally:
        run(c.aclose())


def test_a_queued_resync_for_a_reconciled_generation_is_a_no_op(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        before = list(ib.sent)
        await asyncio.gather(c.session._resync(), c.session._resync())
        return before
    try:
        before = run(go())
        assert ib.sent == before and _orphans(ib) == []
    finally:
        run(c.aclose())


def test_concurrent_open_order_and_position_reads_never_orphan_a_future(monkeypatch):
    """Independently of the resync: every reqAllOpenOrders / reqPositions on one connection
    is serialized (bootstrap_inventory, _refresh_open, _positions share the key locks)."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        got = await asyncio.gather(c._refresh_open(), c._refresh_open(), c._positions(), c._positions())
        return got
    try:
        got = run(go())
        assert all(isinstance(g, list) for g in got) and _orphans(ib) == []
    finally:
        run(c.aclose())


def test_clock_check_completes_on_a_gateway_that_drops_a_close_second_current_time(monkeypatch):
    """(b) Three samples, each at least CLOCK_SPACING_S after the previous send (the wait
    advances the session's monotonic clock here, so the Gateway rule sees the same gap)."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        n0 = ib.sent.count("currentTime")
        at = await c._check_clock()
        at2, at3 = await asyncio.gather(c._check_clock(), c._check_clock())   # two callers, one socket
        return n0, at, at2, at3
    try:
        n0, at, at2, at3 = run(go())
        assert n0 == client_mod.CLOCK_SAMPLES                         # the resync's check seeds
        assert ib.sent.count("currentTime") == client_mod.CLOCK_SAMPLES + 3 and ib.dropped == []   # +1 each
        assert all(x.tzinfo is not None for x in (at, at2, at3)) and _orphans(ib) == []
        assert "clock_skew" not in c.session.entry_blocks
    finally:
        run(c.aclose())


def test_without_spacing_the_second_sample_is_dropped_and_the_check_fails_closed(monkeypatch):
    """The rule the transport models (and why the spacing exists): back-to-back samples
    lose one and the check raises a timeout, never a clock verdict from a subset."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        c._clock_spacing_s = 0.0
        with pytest.raises(BrokerError, match="reqCurrentTime timed out"):
            await c._check_clock()
    try:
        run(go())
        assert ib.dropped == ["currentTime"]
    finally:
        run(c.aclose())


def test_a_dropped_sample_still_spaces_the_next_one(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        t0 = c._clock_sent
        assert t0 is not None
        before = c._clock_mono()
        await c._clock_space()                     # within the interval of the last send: waits
        assert c._clock_mono() - t0 >= client_mod.CLOCK_SPACING_S - 1e-9
        assert c._clock_mono() > before
    try:
        run(go())
    finally:
        run(c.aclose())


# ------------------------------------------------ the rolling clock window (Risk 29 Dec)

def _sends(ib) -> int:
    return ib.sent.count("currentTime")


def test_back_to_back_account_reads_cost_one_spaced_sample_each(monkeypatch):
    """A desk idea (IDEA_TIMEOUT 10 s) reads the account twice: after the seed each check is
    one fresh sample, judged with the latest two of the same generation; <= 1.2 s each."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        costs = []
        for _ in range(3):
            n, t0 = _sends(ib), c._clock_mono()
            await c.get_account()
            costs.append((_sends(ib) - n, c._clock_mono() - t0))
        return costs
    try:
        costs = run(go())
        assert [n for n, _ in costs] == [1, 1, 1] and ib.dropped == [] and _orphans(ib) == []
        assert all(dt <= 1.2 for _, dt in costs), costs
        assert len(c._clock_win) == client_mod.CLOCK_SAMPLES
    finally:
        run(c.aclose())


def test_a_window_older_than_the_limit_reseeds_with_three(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        n = _sends(ib)
        await c._check_clock()
        assert _sends(ib) - n == 1
        c.clock_skip += client_mod.CLOCK_WINDOW_S + 1.0          # the history is now stale
        n = _sends(ib)
        await c._check_clock()
        return _sends(ib) - n
    try:
        assert run(go()) == client_mod.CLOCK_SAMPLES
        assert ib.dropped == [] and _orphans(ib) == []
    finally:
        run(c.aclose())


def test_a_failed_sample_fails_the_check_and_vetoes_entries_on_that_socket(monkeypatch):
    """Risk R1: a timed-out sample makes the socket clock-ambiguous at once: entries vetoed
    (sticky), the permit revoked, the window emptied, and no further clock request on that
    socket (the close is held back by the rate limit here, so the socket stays)."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        c._clock_closes = [c.session._mono()]                    # a close just happened: none now
        c._clock_spacing_s = 0.0                                  # the next sample is dropped
        with pytest.raises(BrokerError, match="reqCurrentTime timed out"):
            await c._check_clock()
        assert c._clock_win == [] and c.session.permit is None
        assert "clock_ambiguous" in c.session.entry_blocks
        c._clock_spacing_s = client_mod.CLOCK_SPACING_S
        n = _sends(ib)
        at = await c._check_clock()                               # local time, no verdict
        assert at.tzinfo is not None and c._clock_win == []
        assert "clock_ambiguous" in c.session.entry_blocks
        return _sends(ib) - n
    try:
        assert run(go()) == 0                                     # nothing more sent on that socket
        assert ib.connect_calls == 1
    finally:
        run(c.aclose())


def test_a_new_generation_discards_the_window(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        await c._check_clock()
        g0 = c.session.connection_generation
        n = _sends(ib)
        c.session._bump("synthetic upstream bump")               # same socket, new generation
        for _ in range(1000):
            if c.session.ready and c.session.reconciled_generation == g0 + 1:
                break
            await asyncio.sleep(0.01)
        assert c.session.ready and c.session.reconciled_generation == g0 + 1
        assert {w[1] for w in c._clock_win} == {g0 + 1}
        return _sends(ib) - n
    try:
        assert run(go()) == client_mod.CLOCK_SAMPLES             # the new generation's resync reseeds
        assert ib.dropped == [] and _orphans(ib) == []
    finally:
        run(c.aclose())


def test_one_fresh_out_of_bounds_sample_pauses_entries_at_once(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        assert "clock_skew" not in c.session.entry_blocks
        ib.gateway_clock_offset = timedelta(seconds=60)
        n = _sends(ib)
        await c._check_clock()
        return _sends(ib) - n
    try:
        assert run(go()) == 1
        assert "clock_skew" in c.session.entry_blocks and c.clock_skew_s > 50 and c._clock_win == []
    finally:
        run(c.aclose())


def test_after_a_bad_sample_only_three_good_samples_clear_the_pause(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        ib.gateway_clock_offset = timedelta(seconds=60)
        await c._check_clock()
        ib.gateway_clock_offset = timedelta(0)                  # the clock is fine again
        n = _sends(ib)
        await c._check_clock()
        return _sends(ib) - n
    try:
        assert run(go()) == client_mod.CLOCK_SAMPLES
        assert "clock_skew" not in c.session.entry_blocks
    finally:
        run(c.aclose())


def test_a_warm_check_is_judged_as_the_worst_of_three(monkeypatch):
    """A within-bounds +4 s seed, then a fresh 0 s sample: the verdict keeps +4 s (the worst
    of the fresh sample and the two before it), not the fresh sample alone."""
    ib, c = _make(monkeypatch)

    async def go():
        ib.gateway_clock_offset = timedelta(seconds=4)
        assert await c.connect() is True
        ib.gateway_clock_offset = timedelta(0)
        n = _sends(ib)
        await c._check_clock()
        return _sends(ib) - n
    try:
        assert run(go()) == 1
        assert c.clock_skew_s >= 3.0 and "clock_skew" not in c.session.entry_blocks
    finally:
        run(c.aclose())


def test_a_generation_bump_mid_check_gives_no_verdict_and_the_next_reseeds(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        c.clock_skip += client_mod.CLOCK_WINDOW_S + 1.0          # force a 3-sample seed
        calls = []

        def bump():
            calls.append(1)
            if len(calls) == 1:
                c.session._bump("synthetic upstream bump")
        ib.on_clock_send = bump
        skew0 = c.clock_skew_s
        await c._check_clock()                                    # no verdict: nothing kept
        ib.on_clock_send = None
        assert len(calls) == 1 and c._clock_win == [] and c.clock_skew_s == skew0
        assert not c.session.ready                                # the new generation is unreconciled
        g = c.session.connection_generation
        for _ in range(1000):                                     # its own resync reseeds
            if c.session.ready and c.session.reconciled_generation == g:
                break
            await asyncio.sleep(0.01)
        assert c.session.reconciled_generation == g and len(c._clock_win) == client_mod.CLOCK_SAMPLES
        assert {w[1] for w in c._clock_win} == {g}
    try:
        run(go())
    finally:
        run(c.aclose())


def test_a_malformed_reply_fails_and_empties_the_window(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        c._clock_closes = [c.session._mono()]                    # no close now: the socket stays
        loop = asyncio.get_running_loop()

        def naive():
            c._clock_tx = (c.now(), c._clock_mono())              # it was sent
            c._clock_tx_seq = c.session.transport_seq
            c._clock_sent = c._clock_mono()
            f = loop.create_future()
            f.set_result(datetime(2026, 12, 29, 12, 0, 0))         # no tzinfo
            return f
        real_send, c._send_clock = c._send_clock, naive
        with pytest.raises(BrokerError, match="not timezone-aware"):
            await c._check_clock()
        c._send_clock = real_send
        assert c._clock_win == [] and "clock_ambiguous" in c.session.entry_blocks
        n = _sends(ib)
        await c._check_clock()
        return _sends(ib) - n
    try:
        assert run(go()) == 0                                     # ambiguous: nothing sent
    finally:
        run(c.aclose())


def test_a_late_answer_on_the_ambiguous_socket_is_never_judged(monkeypatch):
    """The timed-out sample's answer (here 40 s stale, out of bounds) arrives later on the
    same socket. No clock request is sent there any more, so no future exists for the real
    Wrapper to resolve with it: nothing is judged and nothing seeds (no sacrificial sample)."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        c._clock_closes = [c.session._mono()]                    # no close now: the socket stays
        ib.hold_next = True
        with pytest.raises(BrokerError, match="reqCurrentTime timed out"):
            await c._check_clock()
        ib.now = ib.now + timedelta(seconds=40)                  # the held answer is now 40 s old
        n = _sends(ib)
        ib.release_held()
        await asyncio.sleep(0)
        await c._check_clock()
        await c.get_clock()
        return _sends(ib) - n
    try:
        assert run(go()) == 0
        assert "clock_skew" not in c.session.entry_blocks and c._clock_win == []
        assert "clock_ambiguous" in c.session.entry_blocks and _orphans(ib) == []
    finally:
        run(c.aclose())


def test_get_clock_shares_the_one_clock_gate(monkeypatch):
    """The scheduler's get_clock right after a check, and concurrent with one: spaced like
    every sample, never two currentTime requests in flight, nothing dropped or orphaned."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        await c.get_clock()                                       # right after the resync's check
        await asyncio.gather(c.get_clock(), c._check_clock(), c.get_clock())
    try:
        run(go())
        assert ib.dropped == [] and _orphans(ib) == []
    finally:
        run(c.aclose())



# ------------------------------------------------ clock-request faults (Risk R1/R2)

async def _new_transport(c, seq):
    """Wait until the supervisor has reconnected on a new socket and reconciled it."""
    for _ in range(2000):
        s = c.session
        if s.transport_seq > seq and s.ready and s.reconciled_generation == s.connection_generation:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("no reconnect")


async def _fault(c, ib):
    """One timed-out clock sample on the current socket (its answer never comes)."""
    ib.hold_next = True
    with pytest.raises(BrokerError, match="reqCurrentTime timed out"):
        await c._check_clock()
    ib.held.clear()


def test_fault_veto_close_new_connection_three_clean_samples_clear(monkeypatch):
    ib, c = _make(monkeypatch)
    seen = []

    async def go():
        assert await c.connect() is True
        seq = c.session.transport_seq
        await _fault(c, ib)
        seen.append(("clock_ambiguous" in c.session.entry_blocks, c.session.permit is None))
        await _new_transport(c, seq)
        n_conn = ib.connect_calls
        return seq, n_conn
    try:
        seq, n_conn = run(go())
        assert seen == [(True, True)]                              # veto before the close
        assert n_conn == 2 and c.session.transport_seq == seq + 1
        assert len(c._clock_win) == client_mod.CLOCK_SAMPLES        # the new socket's own seed
        assert {w[1] for w in c._clock_win} == {c.session.connection_generation}
        assert "clock_ambiguous" not in c.session.entry_blocks and c._clock_fault_seq is None
        assert len(c._clock_closes) == 1
    finally:
        run(c.aclose())


@pytest.mark.parametrize("at", [1, 2, 3, None])
def test_a_late_reply_from_the_closed_socket_is_never_judged_during_the_reseed(monkeypatch, at):
    """The faulted request's answer (40 s stale) is released during seed sample #1, #2, #3
    of the new socket, or never: it belonged to the closed transport, so it never resolves a
    new-socket future, and the clean seed clears the veto."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        seq = c.session.transport_seq
        ib.hold_next = True
        with pytest.raises(BrokerError, match="reqCurrentTime timed out"):
            await c._check_clock()
        assert "clock_ambiguous" in c.session.entry_blocks
        ib.now = ib.now + timedelta(seconds=40)
        n0 = _sends(ib)
        count = []

        def maybe_release():
            count.append(1)
            if at is not None and len(count) == at:
                ib.release_held()
        ib.on_clock_send = maybe_release
        await _new_transport(c, seq)
        ib.on_clock_send = None
        return _sends(ib) - n0
    try:
        assert run(go()) == client_mod.CLOCK_SAMPLES                # the seed only: no sacrificial
        assert "clock_skew" not in c.session.entry_blocks and all(abs(w[2]) < 3 for w in c._clock_win)
        assert "clock_ambiguous" not in c.session.entry_blocks and _orphans(ib) == []
    finally:
        run(c.aclose())


def test_a_logical_generation_bump_on_the_same_socket_never_clears(monkeypatch):
    """A 1101/1102-style bump is not a new transport: its resync completes (readers and
    exits go on) but sends no clock request and the veto stays."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        c._clock_closes = [c.session._mono()]                    # no close now
        await _fault(c, ib)
        g0 = c.session.connection_generation
        n = _sends(ib)
        c.session._bump("synthetic upstream bump")
        for _ in range(1000):
            if c.session.ready and c.session.reconciled_generation == g0 + 1:
                break
            await asyncio.sleep(0.01)
        assert c.session.ready and c.session.reconciled_generation == g0 + 1
        await c._check_clock()
        return _sends(ib) - n
    try:
        assert run(go()) == 0
        assert "clock_ambiguous" in c.session.entry_blocks and ib.connect_calls == 1
    finally:
        run(c.aclose())


def test_a_fault_on_the_new_socket_closes_again_within_the_bound(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        seq = c.session.transport_seq
        await _fault(c, ib)
        await _new_transport(c, seq)
        assert "clock_ambiguous" not in c.session.entry_blocks
        c.skip += client_mod.CLOCK_FAULT_CLOSE_GAP_S + 1.0       # past the 5-minute gap
        await _fault(c, ib)                                       # the new socket faults too
        assert "clock_ambiguous" in c.session.entry_blocks
        await _new_transport(c, seq + 1)
    try:
        run(go())
        assert ib.connect_calls == 3 and len(c._clock_closes) == 2
        assert "clock_ambiguous" not in c.session.entry_blocks
    finally:
        run(c.aclose())


def test_a_second_fault_within_five_minutes_does_not_close(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        seq = c.session.transport_seq
        await _fault(c, ib)
        await _new_transport(c, seq)
        await _fault(c, ib)                                       # within the gap: no close
        for _ in range(20):
            await asyncio.sleep(0.01)
    try:
        run(go())
        assert ib.connect_calls == 2 and len(c._clock_closes) == 1
        assert "clock_ambiguous" in c.session.entry_blocks
    finally:
        run(c.aclose())


def test_the_close_limit_makes_the_veto_sticky_and_closes_no_more(monkeypatch):
    ib, c = _make(monkeypatch)
    pages = []

    async def go():
        assert await c.connect() is True
        c.session._say = lambda level, title, body, key: pages.append(key)
        t = c.session._mono()
        c._clock_closes = [t - 3000.0, t - 2000.0, t - 1000.0]   # three already this run
        seq = c.session.transport_seq
        epoch0 = c._clock_epoch
        await _fault(c, ib)
        for _ in range(20):
            await asyncio.sleep(0.01)
        assert ib.connect_calls == 1                              # no fourth close
        assert c._clock_epoch == epoch0 + 2 and c.session.permit is None    # fault, then the limit
        c.session._safe_disconnect()                              # a reconnect for another reason
        await _new_transport(c, seq)
        await c._check_clock()                                    # clean samples on the new socket
        c.skip += client_mod.CLOCK_FAULT_CLOSE_GAP_S + 1.0
        await c._check_clock()
    try:
        run(go())
        assert c._clock_close_exhausted and len(c._clock_closes) == 3
        assert "clock_ambiguous" in c.session.entry_blocks         # sticky until a restart
        assert "clock_close_limit" in c.session.entry_blocks
        assert pages.count("clock_close_limit") == 1
    finally:
        run(c.aclose())


def test_get_clock_failure_vetoes_and_revokes_and_then_never_sends(monkeypatch):
    """Risk R2: get_clock goes through the same fault entry point (veto, permit revoked);
    while the socket is ambiguous it sends nothing and returns the market clock from the
    trusted local clock, so the exit session gate keeps working."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        c._clock_closes = [c.session._mono()]                    # no close now
        c._clock_spacing_s = 0.0
        with pytest.raises(BrokerError, match="reqCurrentTime timed out"):
            await c.get_clock()
        c._clock_spacing_s = client_mod.CLOCK_SPACING_S
        assert "clock_ambiguous" in c.session.entry_blocks and c.session.permit is None
        n = _sends(ib)
        mc = await c.get_clock()
        return _sends(ib) - n, mc
    try:
        sent, mc = run(go())
        assert sent == 0 and mc is not None
    finally:
        run(c.aclose())


def test_get_clock_gives_no_answer_when_the_generation_changes_mid_request(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        ib.on_clock_send = lambda: c.session._bump("synthetic upstream bump")
        try:
            with pytest.raises(BrokerError, match="connection changed during the clock read"):
                await c.get_clock()
        finally:
            ib.on_clock_send = None
    try:
        run(go())
        assert "clock_ambiguous" not in c.session.entry_blocks     # answered: not ambiguous
    finally:
        run(c.aclose())


def test_a_clock_fault_close_waits_for_an_order_write_in_progress(monkeypatch):
    """Lead (3): the close takes the order-write lock, so it never lands between a write's
    checks and its socket write; it runs once that write is done."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        seq = c.session.transport_seq
        await c._write_lock.acquire()                             # an own order write in flight
        try:
            await _fault(c, ib)
            for _ in range(20):
                await asyncio.sleep(0.01)
            assert ib.connected and ib.connect_calls == 1         # not closed under the write
        finally:
            c._write_lock.release()
        await _new_transport(c, seq)
    try:
        run(go())
        assert ib.connect_calls == 2
    finally:
        run(c.aclose())

# ------------------------------------------------ capture cursors inside the key locks (R4)

def test_queued_open_order_reads_capture_only_their_own_raw_rows(monkeypatch):
    """Risk R4: a reader queued on the openOrders lock takes its raw-row cursor only once it
    holds the lock, so its wire proof never includes the previous request's rows (a mixed
    capture would falsely freeze exact stop proof, bracket.py)."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        ib.add_foreign(symbol="SPYX", action="SELL", qty=10, client_id=0, order_id=0)
        a, b = await asyncio.gather(c._refresh_open(), c._refresh_open())
        return a, b
    try:
        a, b = run(go())
        assert a.wire is not None and b.wire is not None
        assert len(a.wire) == 1 and len(b.wire) == 1, (len(a.wire), len(b.wire))
        assert {r["seq"] for r in a.wire}.isdisjoint({r["seq"] for r in b.wire})
        assert _orphans(ib) == []
    finally:
        run(c.aclose())


def test_queued_position_reads_register_their_capture_inside_the_lock(monkeypatch):
    ib, c = _make(monkeypatch)
    seen: list[int] = []
    real = ib.reqPositionsAsync

    def counted():
        fut = real()                               # its answer arrives on a later loop turn;
        asyncio.get_running_loop().call_soon(      # the captures live while it is in flight
            lambda: seen.append(len(c._pos_captures)))
        return fut
    ib.reqPositionsAsync = counted

    async def go():
        assert await c.connect() is True
        seen.clear()
        await asyncio.gather(c._positions(), c._positions())
    try:
        run(go())
        assert seen == [1, 1], seen                # never the queued reader's capture too
        assert _orphans(ib) == []
    finally:
        run(c.aclose())


# ------------------------------------------------ transport round trip (R3)

def test_a_pacing_wait_before_the_send_never_widens_the_clock_allowance(monkeypatch):
    """Risk R3: the half-RTT allowance is the transport's round trip, stamped at the actual
    send and receive, not the pacing queue's wait in front of it."""
    ib, c = _make(monkeypatch)
    real_paced = c._paced

    async def slow_paced(what):
        if what == "reqCurrentTime":
            c.clock_skip += 3.0                         # a 3 s pacing wait, wall and monotonic
            ib.now = ib.now + timedelta(seconds=3)
        return await real_paced(what)

    async def go():
        assert await c.connect() is True
        c.clock_skip += client_mod.CLOCK_WINDOW_S + 1.0  # reseed: 3 fresh samples
        c._paced = slow_paced
        await c._check_clock()
    try:
        run(go())
        assert len(c._clock_win) == client_mod.CLOCK_SAMPLES
        assert all(w[3] < 0.1 for w in c._clock_win), [w[3] for w in c._clock_win]
    finally:
        run(c.aclose())


def test_a_wall_step_during_a_round_trip_fails_the_check_closed(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        ib.on_clock_send = lambda: setattr(ib, "now", ib.now + timedelta(seconds=5))   # wall jumps
        with pytest.raises(BrokerError, match="wall and monotonic clocks disagree"):
            await c._check_clock()
        ib.on_clock_send = None
    try:
        run(go())
        assert c._clock_win == []
    finally:
        run(c.aclose())



# ------------------------------------------------ positive clock proof (Risk R5)

def _observed(c):
    seen = []

    async def obs(summary, at):
        seen.append(at)
    c._s2_observe = obs
    return seen


def test_a_proven_clock_issues_a_permit_and_stamps_the_baseline(monkeypatch):
    """Control: the normal path still proves the account and observes the summary."""
    ib, c = _make(monkeypatch, MIDDAY)

    async def go():
        assert await c.connect() is True
        seen = _observed(c)
        await c.get_account()
        return seen
    try:
        seen = run(go())
        assert c.session.permit is not None and len(seen) == 1
    finally:
        run(c.aclose())


@pytest.mark.parametrize("state", ["ambiguous", "measure", "skew"])
def test_no_permit_and_no_baseline_without_positive_clock_evidence(monkeypatch, state):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        c._clock_closes = [c.session._mono()]                    # no close: the socket stays
        if state == "ambiguous":
            await _fault(c, ib)
        elif state == "skew":
            ib.gateway_clock_offset = timedelta(seconds=60)
        seen = _observed(c)
        if state == "measure":                                    # the refresh's own sample
            ib.on_clock_send = lambda: setattr(ib, "now", ib.now + timedelta(seconds=5))
            with pytest.raises(BrokerError, match="wall and monotonic clocks disagree"):
                await c.get_account()
            ib.on_clock_send = None
            assert "clock_measure" in c.session.entry_blocks
        else:
            await c.get_account()
        return seen
    try:
        seen = run(go())
        assert c.session.permit is None and seen == []
    finally:
        run(c.aclose())


def test_a_clock_fault_after_the_check_but_before_issuance_voids_the_permit(monkeypatch):
    """The proof is re-checked after the last await: a fault landing while the refresh
    awaits its budget read leaves no permit and no baseline stamp."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        seen = _observed(c)
        real = c._permit_budget

        async def budget(at):
            out = await real(at)
            c._clock_measure_fault()                              # lands after the clock check
            return out
        c._permit_budget = budget
        await c.get_account()
        return seen
    try:
        seen = run(go())
        assert c.session.permit is None and seen == []
    finally:
        run(c.aclose())


def test_no_verdict_across_a_reconnect_is_no_clock_proof(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        c.clock_skip += client_mod.CLOCK_WINDOW_S + 1.0          # force a 3-sample seed
        calls = []

        def bump():
            calls.append(1)
            if len(calls) == 1:
                c.session._bump("synthetic upstream bump")
        ib.on_clock_send = bump
        try:
            return await c._check_clock_proven()
        finally:
            ib.on_clock_send = None
    try:
        _at, proof = run(go())
        assert proof is None
    finally:
        run(c.aclose())


# ------------------------------------------------ answered but untrustworthy (Risk R6)

def test_an_elapsed_disagreement_vetoes_and_revokes_and_three_good_on_the_same_socket_clear(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        seq = c.session.transport_seq
        ib.on_clock_send = lambda: setattr(ib, "now", ib.now + timedelta(seconds=5))   # wall jumps
        with pytest.raises(BrokerError, match="wall and monotonic clocks disagree"):
            await c._check_clock()
        ib.on_clock_send = None
        assert "clock_measure" in c.session.entry_blocks and c.session.permit is None
        assert "clock_ambiguous" not in c.session.entry_blocks
        for _ in range(20):
            await asyncio.sleep(0.01)
        n = _sends(ib)
        _at, proof = await c._check_clock_proven()
        return seq, _sends(ib) - n, proof
    try:
        seq, sent, proof = run(go())
        assert sent == client_mod.CLOCK_SAMPLES and proof is not None      # a pure 3-good reseed
        assert ib.connect_calls == 1 and c.session.transport_seq == seq    # no close
        assert "clock_measure" not in c.session.entry_blocks
    finally:
        run(c.aclose())


def test_get_clock_applies_the_same_elapsed_check(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        ib.on_clock_send = lambda: setattr(ib, "now", ib.now + timedelta(seconds=5))
        try:
            with pytest.raises(BrokerError, match="wall and monotonic clocks disagree"):
                await c.get_clock()
        finally:
            ib.on_clock_send = None
    try:
        run(go())
        assert "clock_measure" in c.session.entry_blocks and c.session.permit is None
        assert ib.connect_calls == 1
    finally:
        run(c.aclose())


# ------------------------------------------------ close accounting and send binding (Risk R7)

def test_the_close_is_counted_when_it_happens_not_when_it_was_queued(monkeypatch):
    """A close held 400 s behind an order write counts from the moment it lands: a fault
    on the replacement 1 s later is inside the 5-minute gap and closes nothing."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        seq = c.session.transport_seq
        await c._write_lock.acquire()
        try:
            await _fault(c, ib)
            for _ in range(20):
                await asyncio.sleep(0.01)
            c.skip += 400.0                                       # the write held the lock 400 s
        finally:
            c._write_lock.release()
        await _new_transport(c, seq)
        landed = c._clock_closes[0]
        c.skip += 1.0
        await _fault(c, ib)                                       # the replacement faults 1 s later
        for _ in range(20):
            await asyncio.sleep(0.01)
        return landed
    try:
        landed = run(go())
        assert ib.connect_calls == 2 and len(c._clock_closes) == 1
        assert c.session._mono() - landed < 10.0                  # stamped at the actual close
        assert "clock_ambiguous" in c.session.entry_blocks
    finally:
        run(c.aclose())


def test_a_request_sent_on_a_replaced_socket_never_poisons_the_new_one(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        seq = c.session.transport_seq
        ib.hold_next = True
        ib.on_clock_send = lambda: asyncio.get_running_loop().call_soon(c.session._safe_disconnect)
        try:
            with pytest.raises(BrokerError):
                await c._check_clock()                            # sent on seq; fails after the swap
        finally:
            ib.on_clock_send = None
        await _new_transport(c, seq)
        for _ in range(20):
            await asyncio.sleep(0.01)
    try:
        run(go())
        assert "clock_ambiguous" not in c.session.entry_blocks
        assert c._clock_fault_seq is None and c._clock_closes == [] and ib.connect_calls == 2
    finally:
        run(c.aclose())


# ------------------------------------------------ cancellation before / after the send (R8)

def test_a_cancel_during_the_spacing_wait_sends_nothing_and_is_no_fault(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        waiting = asyncio.Event()

        async def sleep(_s):
            waiting.set()
            await asyncio.Event().wait()
        c._clock_sleep = sleep
        n, epoch = _sends(ib), c._clock_epoch
        t = asyncio.ensure_future(c._check_clock())
        await waiting.wait()
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        return _sends(ib) - n, c._clock_epoch - epoch
    try:
        assert run(go()) == (0, 0)
        assert "clock_ambiguous" not in c.session.entry_blocks and ib.connect_calls == 1
    finally:
        run(c.aclose())


def test_a_cancel_after_the_send_is_a_fault(monkeypatch):
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        c._clock_closes = [c.session._mono()]                    # keep the socket for the asserts
        sent = asyncio.Event()
        ib.hold_next = True
        ib.on_clock_send = sent.set
        n = _sends(ib)
        t = asyncio.ensure_future(c._check_clock())
        await sent.wait()
        ib.on_clock_send = None
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        return _sends(ib) - n
    try:
        assert run(go()) == 1
        assert "clock_ambiguous" in c.session.entry_blocks and c.session.permit is None
    finally:
        run(c.aclose())


# ------------------------------------------------ skew is a full clock fault (Risk R9/R10)

def test_a_skew_and_a_clean_reseed_during_the_budget_read_leave_no_permit(monkeypatch):
    """R9: the refresh's proof token was taken before a skew episode that a separate clean
    reseed then cleared while it awaited its budget: the token is void, no permit."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        seen = _observed(c)
        real = c._permit_budget

        async def budget(at):
            out = await real(at)
            ib.gateway_clock_offset = timedelta(seconds=60)
            await c._check_clock()                                # skew
            ib.gateway_clock_offset = timedelta(0)
            await c._check_clock()                                # a clean 3-sample reseed
            assert "clock_skew" not in c.session.entry_blocks
            return out
        c._permit_budget = budget
        await c.get_account()
        return seen
    try:
        seen = run(go())
        assert c.session.permit is None and seen == []
    finally:
        run(c.aclose())


def test_a_prior_permit_does_not_survive_a_skew_episode(monkeypatch):
    ib, c = _make(monkeypatch, MIDDAY)

    async def go():
        assert await c.connect() is True
        await c.get_account()
        assert c.session.permit is not None
        ib.gateway_clock_offset = timedelta(seconds=60)
        await c._check_clock()
        assert c.session.permit is None
        ib.gateway_clock_offset = timedelta(0)
        await c._check_clock()                                    # the block clears; the permit stays gone
    try:
        run(go())
        assert "clock_skew" not in c.session.entry_blocks and c.session.permit is None
    finally:
        run(c.aclose())


def test_get_clock_judges_its_own_offset_and_falls_back_to_local_time(monkeypatch):
    """R10: an out-of-bounds get_clock answer takes the skew fault path; the market clock
    returned is the local one (display / exit gate only under the veto)."""
    ib, c = _make(monkeypatch)

    async def go():
        assert await c.connect() is True
        await c.get_account()
        epoch = c._clock_epoch
        ib.gateway_clock_offset = timedelta(seconds=60)
        mc = await c.get_clock()
        return mc, epoch
    try:
        mc, epoch = run(go())
        assert "clock_skew" in c.session.entry_blocks and c.session.permit is None
        assert c._clock_epoch == epoch + 1
        assert abs((mc.timestamp - ib.now).total_seconds()) < 5          # local, not the gateway's +60 s
    finally:
        run(c.aclose())



@pytest.mark.parametrize("block", ["clock_skew", "clock_ambiguous", "clock_measure", "clock_close_limit"])
def test_the_fence_day_is_unknown_under_any_clock_fault(monkeypatch, block):
    """Self-audit (B): an opening's F6 New York day comes from the clock only while no
    clock fault state is present (unknown day = the fence refuses the opening)."""
    ib, c = _make(monkeypatch)
    c.session.entry_blocks[block] = "synthetic"
    order = type("O", (), {"action": "BUY", "totalQuantity": 1, "orderType": "LMT",
                                                    "lmtPrice": 1.0, "tif": "DAY", "outsideRth": False})()
    f = c._fence_order("ref-1", order, None, None)
    assert f.ny_day is None and f.at is None


def _read_only_after_connect(c, ib):
    """Connected in write mode, then the Gateway flips to the Read-Only API (error 321 on
    every order-information read, no End). request_timeout is long, so only a fail-fast
    on the 321 finishes inside the test's bound."""
    import dataclasses
    c.settings = dataclasses.replace(c.settings, request_timeout=30.0)
    ib.read_only_api = True


def test_a_321_fails_the_completed_orders_read_at_once_and_detaches(monkeypatch):
    ib, c = te.make()

    async def go():
        assert await c.connect() is True
        _read_only_after_connect(c, ib)
        before = len(ib.errorEvent)
        got = await asyncio.wait_for(c._load_completed(), 5)
        return got, before, len(ib.errorEvent)
    try:
        got, before, after = run(go())
        assert got is False and c._completed_rows == {} and c._completed_at is None
        assert after == before                     # the 321 listener is detached
    finally:
        run(c.aclose())


def test_a_321_for_another_request_does_not_end_the_completed_orders_read(monkeypatch):
    """Control: only reqId -1 (the order-information refusal) ends the read early; any
    other 321 leaves it to its own answer or timeout."""
    ib, c = te.make()

    async def go():
        assert await c.connect() is True
        import dataclasses
        c.settings = dataclasses.replace(c.settings, request_timeout=0.5)
        ib.completed_answers = False                 # the read never answers
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, ib.errorEvent.emit, 7, 321, "Error validating request (synthetic)", None)
        t0 = loop.time()
        got = await asyncio.wait_for(c._load_completed(), 5)
        return got, loop.time() - t0
    try:
        got, took = run(go())
        assert got is False and took >= 0.45         # waited out its own timeout
    finally:
        run(c.aclose())


def test_r15_a_321_sent_synchronously_at_dispatch_is_seen(monkeypatch):
    """ib_async sends reqCompletedOrders inside the call and returns a future; a 321 that
    arrives before the call returns must still end the read (listener attached first)."""
    ib, c = te.make()

    async def go():
        assert await c.connect() is True
        _read_only_after_connect(c, ib)

        def sync_dispatch(_api_only):
            ib.errorEvent.emit(-1, 321, "Error validating request (synthetic)", None)
            return asyncio.get_running_loop().create_future()    # never answered
        ib.reqCompletedOrdersAsync = sync_dispatch
        return await asyncio.wait_for(c._load_completed(), 5)
    try:
        assert run(go()) is False
    finally:
        run(c.aclose())


def test_r15_an_observed_321_wins_over_a_ready_answer(monkeypatch):
    """Tie: the 321 and the SDK's answer are both ready when the read wakes; the refusal
    wins (no list is trusted from a refused request)."""
    ib, c = te.make()

    async def go():
        assert await c.connect() is True

        async def both(_api_only):
            ib.errorEvent.emit(-1, 321, "Error validating request (synthetic)", None)
            return []
        ib.reqCompletedOrdersAsync = both
        return await asyncio.wait_for(c._load_completed(), 5)
    try:
        assert run(go()) is False and c._completed_known is False
    finally:
        run(c.aclose())


def test_r15_a_321_after_a_known_result_clears_it_so_a_miss_is_unknown(monkeypatch):
    ib, c = te.make()

    async def go():
        assert await c.connect() is True
        assert await c._load_completed() is True and c._completed_known is True   # known
        _read_only_after_connect(c, ib)
        got = await asyncio.wait_for(c._load_completed(), 5)
        assert got is False and c._completed_known is False and c._completed == []
        with pytest.raises(BrokerError, match="completed orders unknown"):
            await asyncio.wait_for(c._require_completed("a missing order"), 5)
    try:
        run(go())
    finally:
        run(c.aclose())


def test_a_real_time_stall_inside_a_simulated_round_trip_is_not_a_clock_fault(monkeypatch):
    """Test-harness flake (lead, full run): the fake's wall clock is simulated, so a real
    event-loop stall longer than CLOCK_ELAPSED_TOL_S inside one reqCurrentTime round trip
    used to read as "local wall and monotonic clocks disagree". The helper simulates both
    together; the product tolerance is unchanged."""
    ib, c = te.make()
    inner = ib.reqCurrentTimeAsync

    async def stalled():
        await asyncio.sleep(client_mod.CLOCK_ELAPSED_TOL_S + 0.15)   # real time only
        return await inner()

    async def go():
        assert await c.connect() is True
        ib.reqCurrentTimeAsync = stalled
        await c._check_clock()
        return dict(c.session.entry_blocks)
    try:
        blocks = run(go())
        assert "clock_measure" not in blocks and c._clock_measure_bad is False
    finally:
        run(c.aclose())


def test_a_simulated_wall_and_monotonic_disagreement_still_trips_the_check(monkeypatch):
    """Control: a round trip whose SIMULATED monotonic elapsed disagrees with its wall
    elapsed still trips the unchanged product check."""
    ib, c = te.make()
    inner = ib.reqCurrentTimeAsync

    async def slow_mono():
        c.clock_skip += client_mod.CLOCK_ELAPSED_TOL_S + 0.15        # monotonic only
        return await inner()

    async def go():
        assert await c.connect() is True
        ib.reqCurrentTimeAsync = slow_mono
        try:
            await c._check_clock()
        except BrokerError:
            pass
        return dict(c.session.entry_blocks)
    try:
        assert "clock_measure" in run(go())
    finally:
        run(c.aclose())
