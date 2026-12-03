"""test_harness_engineer (lead ruling, 4 Dec): on a REAL ib_async IB object (no socket) the
adapter is subscribed to every event the coherent quiet window relies on, and emitting each
one voids both the bootstrap proof and the send-time flat proof. Real-SDK envs only."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

ib_async = pytest.importorskip("ib_async")
if not hasattr(ib_async, "IB") or getattr(ib_async, "__file__", "").find("site-packages") < 0:
    pytest.skip("needs the real ib_async package", allow_module_level=True)

from stock_agent.ibkr.client import IbkrClient  # noqa: E402
from tests.test_ibkr_equity import PersistentStore, _gateway_marker, make  # noqa: E402,F401

SIGNALS = ("openOrderEvent", "orderStatusEvent", "execDetailsEvent", "commissionReportEvent",
           "positionEvent", "updatePortfolioEvent")


def _real_client():
    _ib, c0 = make()
    ib = ib_async.IB()
    c = IbkrClient(ib=ib, settings=c0.settings, order_store=PersistentStore(), poll_s=0.01, clock=lambda: None)
    return ib, c


def _subscribed(ev, name, c):
    """eventkit's own membership test (Event.__contains__) for the handler the design names:
    the coherence signal for the six inventory events; any session handler for the two
    connection events (they move the connection generation)."""
    if name in SIGNALS:
        return c._on_signal in ev
    return any(getattr(c.session, a) in ev for a in dir(c.session)
               if a.startswith("_on") and callable(getattr(c.session, a, None)))


@pytest.mark.parametrize("name", SIGNALS + ("errorEvent", "disconnectedEvent"))
def test_the_adapter_is_subscribed_on_the_real_ib_object(name):
    ib, c = _real_client()
    ev = getattr(ib, name)
    assert _subscribed(ev, name, c), f"IbkrClient/IbkrSession is not subscribed to the real IB.{name}"


def _args(name):
    t = SimpleNamespace(contract=SimpleNamespace(conId=0, symbol="SPYX", secType="STK"),
                        order=SimpleNamespace(orderId=0, permId=0, clientId=9, account="U0000009", orderRef=""),
                        orderStatus=SimpleNamespace(status="Cancelled"), fills=[], log=[])
    fill = SimpleNamespace(contract=t.contract, execution=SimpleNamespace(execId="0000e.01", acctNumber="U0000009"),
                           commissionReport=SimpleNamespace(execId="0000e.01"))
    pos = SimpleNamespace(account="U0000009", contract=t.contract, position=0.0, avgCost=0.0)
    return {"openOrderEvent": (t,), "orderStatusEvent": (t,), "execDetailsEvent": (t, fill),
            "commissionReportEvent": (t, fill, fill.commissionReport), "positionEvent": (pos,),
            "updatePortfolioEvent": (SimpleNamespace(account="U0000009", contract=t.contract, position=0.0),),
            "disconnectedEvent": (), "errorEvent": (-1, 1100, "synthetic connectivity lost", None)}[name]


@pytest.mark.parametrize("name", SIGNALS + ("errorEvent", "disconnectedEvent"))
def test_each_real_event_voids_the_bootstrap_and_the_send_time_proof(name):
    ib, c = _real_client()
    inv = {"coherence": list(c.coherence()), "t0_mono": time.monotonic(), "generation": 0}
    assert c.bootstrap_coherent(inv) is None                       # quiet: the proof holds
    getattr(ib, name).emit(*_args(name))
    # the bootstrap proof (dress clear and every start) and the probe's current proof
    # (_probe_current_check) both use bootstrap_coherent on their own first-read snapshot
    assert c.bootstrap_coherent(inv) is not None, f"IB.{name} did not void the proof"
