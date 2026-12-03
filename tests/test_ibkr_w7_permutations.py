"""W7 arrival-order permutations (test_harness, adversarial): raw orderStatus vs completed
-orders evidence for one own SELL 29, in every order, across a connection-generation
bump (B) and a process restart (X). Invariant: once exact evidence has shown 29 filled,
no later/earlier 0 (raw or completed, any order, any reset) can release the old SELL or
let a second SELL 29 reach the socket. Liveness: consistent zero-only evidence still
releases (the fix must not just refuse everything); evidence on another order does not
poison this one."""

import copy
import itertools

import pytest

from stock_agent.broker import BrokerError
from tests.ibkr_mini_fake import OrderStatus, Trade
from tests.test_ibkr_entry_fence import _exit
from tests.test_ibkr_equity import _gateway_marker, run  # noqa: F401
from tests.test_ibkr_n_rulings import _client, _restart


@pytest.fixture(autouse=True)
def marker(_gateway_marker):
    pass


def _done(t, n):
    o = copy.copy(t.order)
    o.filledQuantity = float(n)
    return Trade(t.contract, o, OrderStatus(orderId=o.orderId, status="Cancelled", permId=o.permId), [], [])


async def _play(tmp_path, steps):
    ib, c = await _client(tmp_path, stage=2, lot=29)
    await c.submit_order(_exit(29, "sa-old"))
    t = ib._trades[-1]
    rows = []

    async def completed(api_only):
        return list(rows)

    ib.reqCompletedOrdersAsync = completed
    for s in steps:
        kind, n = s[0], s[1:]
        if kind == "R":
            ib.status(t, "Cancelled", filled=int(n))
        elif kind == "C":
            rows[:] = [_done(t, int(n))]
            t.orderStatus.status = "Cancelled"   # the broker reports it done: no longer an open order
            await c._load_completed()
        elif kind == "E":          # completed read answers, without this order
            rows[:] = []
            await c._load_completed()
        elif kind == "B":
            c.session._bump("synthetic Gateway restored")
        elif kind == "X":
            c = await _restart(tmp_path, c, ib)
        else:  # pragma: no cover
            raise AssertionError(s)
    return ib, c, t


def _conflicts():
    pos = ["R29", "C29"]
    zero = ["R0", "C0"]
    out = []
    for p, z in itertools.product(pos, zero):
        for order in ((p, z), (z, p)):
            out.append(list(order))
            for reset in ("B", "X"):
                out.append([order[0], reset, order[1]])
                out.append([*order, reset, "R0"])
                out.append([*order, reset, "C0"])
                out.append([*order, reset, "E"])
    out.append(["R29", "C29", "X", "C0", "R0"])
    out.append(["C29", "B", "X", "E", "C0"])
    uniq = []
    for o in out:
        if o not in uniq:
            uniq.append(o)
    # Only consistent zero evidence exists when the restart's settle runs: releasing then
    # is the liveness case X-C0; the 29 arrives after the release (positions in the fake
    # stay 29, so the second SELL is coherent). Not distinguishable at decision time.
    late = (["C0", "X", "R29"], ["C0", "X", "C29"])
    return [pytest.param(o, marks=pytest.mark.xfail(strict=True, reason="29 only after a released zero"))
            if o in late else o for o in uniq]


@pytest.mark.parametrize("steps", _conflicts(), ids=lambda s: "-".join(s))
def test_w7_permutation_29_then_or_after_0_never_releases(tmp_path, steps):
    async def go():
        ib, c, t = await _play(tmp_path, steps)
        try:
            assert c._terminal_proof("sa-old", t.contract.conId, set()) is None
            with pytest.raises(BrokerError):
                await c.submit_order(_exit(29, "sa-next"))
            assert len(ib.placed) == 1, "a second SELL 29 reached the socket"
            assert "sa-old" in c.orders.open_sell_intents()
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


@pytest.mark.parametrize("steps", [["R0", "C0"], ["C0", "R0"], ["R0", "B", "C0"], ["X", "C0"]],
                         ids=lambda s: "-".join(s))
def test_w7_liveness_consistent_zero_still_releases(tmp_path, steps):
    async def go():
        ib, c, t = await _play(tmp_path, steps)
        try:
            await c.submit_order(_exit(29, "sa-next"))
            assert len(ib.placed) == 2 and "sa-old" not in c.orders.open_sell_intents()
        finally:
            await c.aclose()
            c.orders.close()
    run(go())


def test_w7_positive_evidence_on_another_order_does_not_poison_this_one(tmp_path):
    """A completed row for a different permId/orderId reporting 29 must not block the
    release of sa-old on its own consistent zero evidence."""
    async def go():
        ib, c, t = await _play(tmp_path, ["R0"])
        other = _done(t, 29)
        other.order.permId, other.order.orderId = t.order.permId + 777, t.order.orderId + 777
        other.orderStatus.permId = other.order.permId

        async def completed(api_only):
            return [_done(t, 0), other]

        ib.reqCompletedOrdersAsync = completed
        await c._load_completed()
        try:
            await c.submit_order(_exit(29, "sa-next"))
            assert len(ib.placed) == 2
        finally:
            await c.aclose()
            c.orders.close()
    run(go())
