"""Live defect 2026-11-24: Alpaca rejects OPXRC as a server-side activity filter
(422 "invalid activity type: OPXRC"), which made every options monitor cycle
stop at reconcile, so no exits, repairs or scans ran. The manager now reads
activities unfiltered and filters locally."""

import asyncio

import pytest

from stock_agent.broker import AlpacaClient, BrokerError
from stock_agent.options_book import StructState
from stock_agent.options_manager import OPTION_ACTIVITY_TYPES
from stock_agent.research_schemas import Direction
from tests.options_support import StubGate, make_manager, seed_chain


def run(coro):
    return asyncio.run(coro)


def _activity_reads(world):
    return world.net.requests(service="alpaca", method="GET", path="/v2/account/activities*")


def test_fake_rejects_opxrc_filter_like_the_live_api(world):
    client = AlpacaClient("https://paper-api.alpaca.markets", "k", "s")
    with pytest.raises(BrokerError, match="422.*invalid activity type: OPXRC"):
        run(client.get_activities(("FILL", "OPXRC")))
    assert run(client.get_activities(None)) is not None


def test_monitor_reconciles_and_reaches_exits_without_server_side_type_filter(world, tmp_path):
    world.clock.set_et(2026, 11, 23, 10, 0)
    seed_chain(world)
    gate = StubGate()
    gate.set("AAA", Direction.BUY, 8)
    m = make_manager(world, tmp_path, gate=gate)
    out = run(m.scan())
    st = m.get(out[0].opened)
    assert st is not None
    world.clock.set_et(2026, 12, 22, 10, 0)  # T-2: time exit due
    seed_chain(world)
    n0 = len(_activity_reads(world))
    res = run(m.monitor())
    assert not res.skipped, res.skipped
    assert res.reconcile is not None
    assert res.exits and res.exits[0][1] == "time_exit"
    assert st.st is StructState.CLOSED
    reads = _activity_reads(world)[n0:]
    assert reads
    for r in reads:
        assert "activity_types" not in r.params
        assert r.path.rstrip("/") == "/v2/account/activities"


def test_both_exercise_spellings_still_parsed_locally():
    assert {"OPEXC", "OPXRC", "OPASN", "OPEXP", "OPTRD", "FILL"} <= set(OPTION_ACTIVITY_TYPES)


def _open_one(world, tmp_path):
    world.clock.set_et(2026, 11, 23, 10, 0)
    seed_chain(world)
    gate = StubGate()
    gate.set("AAA", Direction.BUY, 8)
    m = make_manager(world, tmp_path, gate=gate)
    run(m.scan())
    fills = [a for a in world.alpaca.activities if a.get("activity_type") == "FILL" and a.get("order_id")]
    assert fills
    return m, fills[0]["order_id"]


def test_desk_fill_read_uses_the_fill_filter_when_accepted(world, tmp_path):
    m, oid = _open_one(world, tmp_path)
    n0 = len(_activity_reads(world))
    rows = run(m._order_fill_activities(oid))
    assert rows and all(a["activity_type"] == "FILL" and a["order_id"] == oid for a in rows)
    reads = _activity_reads(world)[n0:]
    assert [r.path.rstrip("/") for r in reads] == ["/v2/account/activities/FILL"]


def test_desk_fill_read_falls_back_unfiltered_when_the_filter_is_rejected(world, tmp_path, monkeypatch):
    import tests.fakes.alpaca as fake_alpaca

    m, oid = _open_one(world, tmp_path)
    expected = run(m._order_fill_activities(oid))
    monkeypatch.setattr(fake_alpaca, "SERVER_FILTER_ACTIVITY_TYPES",
                        fake_alpaca.SERVER_FILTER_ACTIVITY_TYPES - {"FILL"})
    n0 = len(_activity_reads(world))
    rows = run(m._order_fill_activities(oid))
    assert rows == expected
    reads = _activity_reads(world)[n0:]
    assert [r.path.rstrip("/") for r in reads] == ["/v2/account/activities/FILL", "/v2/account/activities"]
    assert "activity_types" not in reads[-1].params and reads[-1].params.get("order_id") == oid


def test_desk_fill_read_does_not_swallow_other_errors():
    class Broker:
        async def get_activities(self, *a, **k):
            raise BrokerError("server", "boom", status=500)

    from stock_agent.options_desk_engine import DeskEngineMixin

    eng = DeskEngineMixin.__new__(DeskEngineMixin)
    eng.broker = Broker()
    with pytest.raises(BrokerError):
        run(eng._order_fill_activities("o0000001"))


def test_no_server_side_activity_filter_other_than_fill_on_head():
    """Audit: every production get_activities call sends no type filter or exactly FILL."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "stock_agent"
    calls = []
    for p in root.rglob("*.py"):
        for m in re.finditer(r"get_activities\(\s*([^,)\n]*)", p.read_text()):
            arg = m.group(1).strip()
            if arg.startswith(("self", "activity_types")):  # the definitions
                continue
            calls.append((p.name, arg))
    assert calls
    assert {a for _, a in calls} <= {"None", '("FILL"'}, calls  # the regex stops at the tuple comma
