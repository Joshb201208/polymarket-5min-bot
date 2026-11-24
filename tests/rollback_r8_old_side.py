"""R8 rollback gate, old side.  NOT a test module: tests/test_options_ledger_rollback.py
copies this file into a ``git archive 691e98a`` tree and runs it there, so every
import below resolves to the 691e98a code and its own test fakes.

argv: <state.db> <mode> <ET datetime ISO, naive> <world.json> <out.json>
world.json: {mids: {symbol: mid}, positions: {occ: signed qty}, shares: {symbol: qty}}
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import pytest

from stock_agent.options_book import KvOptionsStore
from stock_agent.options_policy import parse_occ
from stock_agent.options_settings import OptionsMode
from stock_agent.state_store import StateStore
from tests.fakes.world import FakeWorld
from tests.options_support import make_manager


def main() -> None:
    db, mode, at, quotes_path, out_path = sys.argv[1:6]
    quotes = json.loads(Path(quotes_path).read_text())
    t = datetime.fromisoformat(at)
    mp = pytest.MonkeyPatch()
    tmp = Path(tempfile.mkdtemp())
    w = FakeWorld()
    w.install(mp, data_dir=tmp)
    w.clock.set_et(t.year, t.month, t.day, t.hour, t.minute)
    a = w.alpaca

    store = StateStore(Path(db))
    health = store.open()
    # the broker holds what the desk holds, whatever the book says
    unds = set()
    for sym, qty in quotes["positions"].items():
        o = parse_occ(sym)
        unds.add(o.underlying)
        a.add_option_contract(o.underlying, o.expiry, o.type, o.strike)
        mid = quotes["mids"][sym]
        a.seed_position(sym, qty, mid)
        a.set_option_quote(sym, round(mid - 0.05, 2), round(mid + 0.05, 2))
    for u in unds:
        w.price(u, quotes["mids"].get(u, 100.0), spread=0.05)
    for sym, qty in quotes["shares"].items():
        a.seed_position(sym, qty, quotes["mids"].get(sym, 100.0))

    m = make_manager(w, tmp, mode=OptionsMode(mode), universe=tuple(sorted(unds)), store=KvOptionsStore(store))
    rec = asyncio.run(m.reconcile())
    mon = asyncio.run(m.monitor())
    sent = [{"method": r.method, "path": r.path, "json": r.json} for r in w.orders_sent()]
    book = store.kv_get(KvOptionsStore.KEY)
    out = {
        "health_ok": health.ok,
        "reconcile": {k: list(v) if isinstance(v, (list, tuple)) else v for k, v in vars(rec).items()},
        "monitor_exits": [list(x) for x in mon.exits],
        "monitor_repairs": list(mon.repairs),
        "monitor_skipped": mon.skipped,
        "covered": [list(x) for x in m.covered],
        "orders": sent,
        "book": [{"id": d["id"], "state": d["state"], "source": d["source"], "strategy": d["strategy"],
                  "legs": sorted(lg["symbol"] for lg in d["legs"])} for d in book["structures"]],
    }
    store.close()
    mp.undo()
    Path(out_path).write_text(json.dumps(out, default=str))


if __name__ == "__main__":
    main()
