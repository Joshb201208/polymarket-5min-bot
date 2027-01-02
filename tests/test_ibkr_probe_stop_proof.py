"""Risk BLOCK on f6305be (1)/(6): the filled probe is protected only on the adapter's
strict proof (``verify_probe_stop``): a fresh all-client read with exactly one working
SELL of the conId that passes W9b ``_working_stop`` (durable reservation + send-record
ids + this connection's raw working status), covering exactly the bot's own journaled
share, with a fresh positions read that agrees. PendingSubmit is "not yet protected".

Synthetic data only: U0000001, round prices, 0000-padded ids.
"""

from __future__ import annotations

import pytest

from tests.ibkr_mini_fake import Position
from tests.test_ibkr_entry_fence import SPYX_CON, _send
from tests.test_ibkr_equity import _MARKER, LIVE, _gateway_marker, req, run, stock  # noqa: F401
from tests.test_ibkr_probe_send import _armed, _quote


async def _filled_probe(tmp_path):
    ib, c = await _armed(tmp_path)
    c.PROBE_STOP_WAIT_S, c.PROBE_STOP_POLL_S = 0.05, 0.01
    got = await _send(c, _quote(ib))
    t = next(t for t in ib.trades() if t.order.orderRef == got["ref"])
    ib.fill(t, 1, 30.0, "0000e1").execution.time = ib.now
    ib.positions = [Position(LIVE, stock("SPYX", SPYX_CON), 1.0, 30.0)]
    return ib, c


async def _stop(c, ref=None):
    from stock_agent.probe_policy import probe_stop_cid
    ref = ref or probe_stop_cid(c._probe_ref)    # unit P: only the probe's bound stop id
    from tests._probe_grant import grant_lane
    with grant_lane(c, c._probe_ref, 27.0):  # the lane + grant
        await c.submit_order(req(side="sell", qty=1, type="stop", stop_price=27.0, time_in_force="gtc",
                                 position_intent="sell_to_close", client_order_id=ref))
    return next(t for t in c.ib.trades() if t.order.orderRef == ref)


def test_the_strict_proof_holds_for_the_exact_stop_and_fails_otherwise(tmp_path):
    async def go():
        ib, c = await _filled_probe(tmp_path)
        assert "0 working SELL" in await c.verify_probe_stop("SPYX", 27)             # no stop yet
        s = await _stop(c)
        assert await c.verify_probe_stop("SPYX", 27) is None
        ib.status(s, "PendingSubmit", filled=0)                                  # risk repro (6)
        why = await c.verify_probe_stop("SPYX", 27)
        assert why is not None and "not proven working" in why
        ib.status(s, "Submitted", filled=0)
        assert await c.verify_probe_stop("SPYX", 27) is None
        assert "not the recorded 26" in await c.verify_probe_stop("SPYX", 26)     # another stop price
        assert "no recorded stop price" in await c.verify_probe_stop("SPYX", None)
        assert "no recorded stop price" in await c.verify_probe_stop("SPYX")
        ib.wire_order(s).auxPrice = 1.7976931348623157e308                      # UNSET_DOUBLE decode
        assert "not proven working" in await c.verify_probe_stop("SPYX", 27)
        ib.wire_order(s).auxPrice = 27.0
        ib.positions = [Position(LIVE, stock("SPYX", SPYX_CON), 2.0, 30.0)]      # account disagrees
        assert "IBKR holds 2" in await c.verify_probe_stop("SPYX", 27)
        ib.positions = [Position(LIVE, stock("SPYX", SPYX_CON), 1.0, 30.0)]
        f = ib.add_foreign(symbol="SPYX", action="SELL", qty=1, aux=20.0, client_id=99, order_id=990,
                           ref="manual-0001")
        f.contract.conId = SPYX_CON
        f.order.account = LIVE
        assert "2 working SELL" in await c.verify_probe_stop("SPYX", 27)             # all clients count
        await c.aclose()
    run(go())


def test_a_read_failure_is_never_proof(tmp_path):
    async def go():
        ib, c = await _filled_probe(tmp_path)
        await _stop(c)

        async def down(*a, **k):
            raise TimeoutError("no answer (test)")
        ib.reqAllOpenOrdersAsync = down
        why = await c.verify_probe_stop("SPYX", 27)
        assert why is not None and "could not be verified" in why
        await c.aclose()
    run(go())
