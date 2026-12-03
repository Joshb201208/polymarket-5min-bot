"""Security (3 Dec 2026): ib_async's default 1102 handler re-requests the account summary
without ever cancelling it; IBKR allows two live summaries (error 322). make_ib detaches
it, and an account refresh refused with 322 fails closed. Synthetic data only."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr.ib_api import detach_summary_resubscribe, make_ib
from tests.test_ibkr_equity import _MARKER, LIVE, _gateway_marker, make, req, run  # noqa: F401


class _Event:
    """eventkit.Event's connect / disconnect / __contains__ semantics for bound methods."""

    def __init__(self, *, sticky=False):
        self.slots, self.sticky = [], sticky

    def connect(self, f):
        self.slots.append((f.__self__, f.__func__))
        return self
    __iadd__ = connect

    def disconnect(self, f):
        if not self.sticky:
            self.slots = [s for s in self.slots if s != (f.__self__, f.__func__)]

    def __contains__(self, f):
        return (f.__self__, f.__func__) in self.slots

    def emit(self, *a):
        for obj, func in list(self.slots):
            func(obj, *a)


class _IB:
    """ib_async 2.1.0 IB.__init__: ``self.errorEvent += self._onError``; on 1102 it fires
    reqAccountSummaryAsync() (a new, never-cancelled subscription)."""
    sticky = False

    def __init__(self):
        self.summaries = 0
        self.errorEvent = _Event(sticky=self.sticky)
        self.errorEvent += self._onError

    def _onError(self, reqId, errorCode, errorString, contract):  # noqa: N802,N803
        if errorCode == 1102:
            self.summaries += 1


def test_make_ib_detaches_the_1102_account_summary_resubscribe(monkeypatch):
    monkeypatch.setitem(sys.modules, "ib_async", SimpleNamespace(IB=_IB))
    ib = make_ib()
    assert ib._onError not in ib.errorEvent
    for _ in range(3):                                   # three 1102 blips: no new subscription
        ib.errorEvent.emit(-1, 1102, "Connectivity restored", None)
    assert ib.summaries == 0
    raw = _IB()                                          # (without the detach it would leak)
    raw.errorEvent.emit(-1, 1102, "Connectivity restored", None)
    assert raw.summaries == 1


def test_a_handler_that_stays_attached_or_an_unknown_ib_is_refused(monkeypatch):
    class Sticky(_IB):
        sticky = True
    monkeypatch.setitem(sys.modules, "ib_async", SimpleNamespace(IB=Sticky))
    with pytest.raises(RuntimeError, match="still attached"):
        make_ib()
    with pytest.raises(RuntimeError, match="unknown version"):
        detach_summary_resubscribe(SimpleNamespace(errorEvent=_Event()))


def test_an_account_refresh_refused_with_322_fails_closed():
    """IBKR answers the summary with error 322 (both slots taken) and no rows: the refresh
    is unknown, never the earlier funds; new entries pause with an alert."""
    async def go():
        ib, c = make()
        said = []
        c.session._say = lambda level, title, body, key: said.append((level, title))
        assert await c.connect()
        await c.get_account()
        assert c.session.account_proof_reason() is None

        def refuse(kind, req_id):
            if kind == "summary":
                ib.errorEvent.emit(req_id, 322, "Maximum number of account summary requests exceeded", None)
        ib.before, ib.summary_answers = refuse, False
        with pytest.raises(BrokerError):
            await c.get_account()
        assert c._account_rows == []
        assert c.session.account_proof_reason() is not None
        with pytest.raises(BrokerError, match="paused|permit|not proven"):
            await c.submit_order(req())
        assert ib.placed == []
        assert any(level == "critical" for level, _t in said)
        await c.aclose()
    run(go())
