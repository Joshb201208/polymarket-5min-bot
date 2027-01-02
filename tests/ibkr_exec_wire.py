"""Test support (Risk Q2 on d57e38f): MiniIB's reqExecutions delivered the way ib_async
2.1.0 receives it, through wrapper.execDetails(reqId, contract, execution) rows and one
wrapper.execDetailsEnd(reqId), with the request id pending in wrapper._futures while the
rows arrive. Patched per test (monkeypatch); tests/ibkr_mini_fake.py is not edited."""

from __future__ import annotations

import itertools

from tests.ibkr_mini_fake import MiniIB, _MiniWrapper

_IDS = itertools.count(70000)


def _futures(w):
    return w.__dict__.setdefault("_futures", {})


def _exec_details(self, reqId, contract, execution):  # noqa: N803 - the SDK's names
    self._ib.raw_exec_seen = getattr(self._ib, "raw_exec_seen", 0) + 1


def _exec_details_end(self, reqId):  # noqa: N803
    return None


async def _req_executions(self, execFilter=None):  # noqa: N803
    w, req = self.wrapper, next(_IDS)
    _futures(w)[req] = True
    try:
        for f in list(self.executions):
            w.execDetails(req, f.contract, f.execution)
        extra = getattr(self, "exec_wire_extra", None)
        if extra is not None:
            extra(w, req)
        w.execDetailsEnd(req)
    finally:
        _futures(w).pop(req, None)
    return list(self.executions)


def live_exec(ib, fill, req=-1):
    """An unsolicited execution as the Gateway sends it (no request pending)."""
    ib.wrapper.execDetails(req, fill.contract, fill.execution)


def install(monkeypatch):
    monkeypatch.setattr(_MiniWrapper, "execDetails", _exec_details, raising=False)
    monkeypatch.setattr(_MiniWrapper, "execDetailsEnd", _exec_details_end, raising=False)
    monkeypatch.setattr(MiniIB, "reqExecutionsAsync", _req_executions)
