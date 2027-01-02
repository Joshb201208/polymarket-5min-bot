"""Risk on c30a336 (R1): the open-order read's socket identity is bound at the actual SDK
dispatch (after pacing), not before the pacing wait. Synthetic fixtures only."""

from __future__ import annotations

import pytest

from stock_agent.broker import BrokerError
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture
from tests.test_ibkr_stage2_bracket import _s2_client, run, s2  # noqa: F401


@pytest.mark.parametrize("change", ["socket", "generation"])
def test_a_turnover_during_pacing_refuses_before_dispatch_and_taints_nothing(tmp_path, monkeypatch, s2, change):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        real = c._paced

        async def paced(what):
            await real(what)
            if what == "reqAllOpenOrders":             # the socket turns over inside the pacing wait
                if change == "socket":
                    c.session.transport_seq += 1
                else:
                    c.session.connection_generation += 1
        monkeypatch.setattr(c, "_paced", paced)
        reads = ib.order_requests.count("reqAllOpenOrders")
        with pytest.raises(BrokerError, match="changed before dispatch"):
            await c._refresh_open()
        assert ib.order_requests.count("reqAllOpenOrders") == reads      # nothing sent
        assert c._open_tainted() is None and "open_orders_timeout" not in c.session.entry_blocks
        assert c._open_orders_cut is None
        monkeypatch.setattr(c, "_paced", real)
        await c.aclose()
    run(go())


def test_a_timeout_is_attributed_to_the_socket_it_was_dispatched_on(tmp_path, monkeypatch, s2):
    """The socket sampled at dispatch (after pacing) is the one tainted by its timeout."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        seen = {}
        real = c._open_timed_out

        def timed_out(seq, cause=""):
            seen["seq"] = seq
            return real(seq, cause)
        monkeypatch.setattr(c, "_open_timed_out", timed_out)
        ib.all_open_drop_ends = 1
        seq = c.session.transport_seq
        with pytest.raises(BrokerError):
            await c._refresh_open()
        assert seen["seq"] == seq and "open_orders_timeout" in c.session.entry_blocks
        await c.aclose()
    run(go())
