"""R8 release gate: roll back to 691e98a with every wave 1 family open.

The new code writes the desk tables and the old-shape mirror; then the real
691e98a OptionsManager (extracted from git history, run in a subprocess with
its own test fakes) reconciles and monitors against a fake broker holding
exactly those legs.  It must adopt nothing, mark nothing REPAIR, and send no
order at all before T-2; at T-2 its only orders are whole-structure closes.

Needs commit 691e98a in the local git history (CI checks out with
fetch-depth 0).  A missing commit fails the gate; set OPTIONS_R8_GATE=skip to
skip it on purpose.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from stock_agent.options_ledger import MIRROR_KEY
from tests.options_ledger_support import (
    WAVE1, itm_short_call_world, make_store, open_filled, rollback_world, stressed_world,
)

OLD = "691e98a"
REPO = Path(__file__).resolve().parents[1]
DRIVER = Path(__file__).with_name("rollback_r8_old_side.py")


def _old_tree(dest: Path) -> Path:
    try:
        ok = subprocess.run(["git", "cat-file", "-e", f"{OLD}^{{commit}}"], cwd=REPO,
                            capture_output=True).returncode == 0
    except FileNotFoundError:
        ok = False
    if not ok:
        if os.environ.get("OPTIONS_R8_GATE") == "skip":
            pytest.skip(f"OPTIONS_R8_GATE=skip and {OLD} not in history")
        pytest.fail(f"R8 rollback gate needs commit {OLD} in git history (fetch-depth 0); "
                    "set OPTIONS_R8_GATE=skip to skip deliberately")
    tar = subprocess.run(["git", "archive", "--format=tar", OLD, "stock_agent", "tests"], cwd=REPO,
                         capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(tar)) as t:
        t.extractall(dest, filter="data")
    shutil.copy(DRIVER, dest / "tests" / DRIVER.name)
    return dest


@pytest.fixture(scope="module")
def old_tree(tmp_path_factory):
    return _old_tree(tmp_path_factory.mktemp("old691e98a"))


@pytest.fixture(scope="module")
def desk_db(tmp_path_factory):
    d = tmp_path_factory.mktemp("desk")
    store, led = make_store(d / "state.db")
    ids = {fam: open_filled(led, fam) for fam in WAVE1}
    assert len(led.live()) == len(WAVE1)
    store.close()
    (d / "quotes.json").write_text(json.dumps(rollback_world()))
    return d, ids


def _run_old(old_tree: Path, desk_db, tmp_path: Path, mode: str, at: str, world: dict | None = None) -> dict:
    src, _ = desk_db
    world_file = src / "quotes.json"
    if world is not None:
        world_file = tmp_path / "world.json"
        world_file.write_text(json.dumps(world))
    db = tmp_path / "state.db"
    shutil.copy(src / "state.db", db)
    out = tmp_path / "out.json"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ALPACA", "OPTIONS_"))}
    env["PYTHONPATH"] = str(old_tree)
    p = subprocess.run([sys.executable, "-m", "tests.rollback_r8_old_side", str(db), mode, at,
                        str(world_file), str(out)], cwd=old_tree, env=env, capture_output=True,
                       text=True, timeout=240)
    assert p.returncode == 0, p.stderr[-4000:]
    res = json.loads(out.read_text())
    res["db"] = db
    res["world"] = json.loads(world_file.read_text())
    return res


def _closed_families(res: dict) -> set[str]:
    """Check every order 691e98a sent is a whole-structure close, and return the
    families it closed.  Lone legs, opening sides, oversize quantities, wrong-signed
    limits and anything on the protected shares fail."""
    held = res["world"]["positions"]
    shares = set(res["world"]["shares"])
    legsets = {frozenset(lg.contract for lg in WAVE1[f][2]): f for f in WAVE1}
    fams = set()
    for o in res["orders"]:
        body = o["json"] or {}
        assert not any(sym in o["path"] for sym in shares), f"order on protected shares: {o}"
        if o["method"] != "POST":
            continue
        assert body.get("symbol") not in shares, f"order on protected shares: {body}"
        legs = body.get("legs") or [{"symbol": body["symbol"], "side": body["side"],
                                     "position_intent": body.get("position_intent")}]
        syms = frozenset(lg["symbol"] for lg in legs)
        assert syms in legsets, f"order is not a whole structure: {sorted(syms)}"
        fam = legsets[syms]
        fams.add(fam)
        qty = int(body["qty"])
        for lg in legs:
            h = held[lg["symbol"]]
            assert lg["side"] == ("sell" if h > 0 else "buy"), f"{fam}: {lg} does not reduce {h}"
            assert qty * int(lg.get("ratio_qty") or 1) <= abs(h)
            assert lg.get("position_intent") in (None, "sell_to_close", "buy_to_close"), lg
        if body.get("order_class") == "mleg" and body.get("type") == "limit":
            lim = float(body["limit_price"])
            if WAVE1[fam][3] > 0:  # a debit structure closes for a credit
                assert lim <= 0, f"{fam}: debit-structure close with a debit limit {lim}"
            else:  # a credit structure closes for a debit
                assert lim > 0, f"{fam}: credit-structure close with a credit limit {lim}"
    return fams


def _quiet(res: dict, ids: dict) -> None:
    assert res["health_ok"]
    rec = res["reconcile"]
    assert rec["adopted"] == [] and rec["repair"] == [] and rec["unknown"] == [] and rec["mismatched"] == []
    assert rec["closed"] == [] and rec["short_stock"] == {}
    assert res["monitor_repairs"] == [] and res["covered"] == []
    assert res["orders"] == [], res["orders"]
    book = {b["id"]: b for b in res["book"]}
    assert set(book) == set(ids.values())
    assert all(b["state"] == "open" and b["source"] != "adopted" for b in book.values())


@pytest.mark.parametrize("mode", ["off", "close_only", "defined_risk"])
def test_rollback_with_wave1_open_sends_nothing(old_tree, desk_db, tmp_path, mode):
    _, ids = desk_db
    res = _run_old(old_tree, desk_db, tmp_path, mode, "2026-11-23T11:00:00")
    _quiet(res, ids)
    assert _closed_families(res) == set()
    # roll forward: the tables are untouched and nothing was adopted or changed
    store, led = make_store(res["db"])
    try:
        assert len(led.live()) == len(WAVE1)
        ch = led.foreign_changes()
        assert ch == {"added": [], "changed": [], "missing": []}
    finally:
        store.close()


def test_rollback_at_t_minus_2_only_closes_whole_structures(old_tree, desk_db, tmp_path):
    _, ids = desk_db
    res = _run_old(old_tree, desk_db, tmp_path, "close_only", "2026-12-22T11:00:00")
    rec = res["reconcile"]
    assert rec["adopted"] == [] and rec["repair"] == [] and res["monitor_repairs"] == []
    # pinned: 691e98a's time exit closes every wave 1 family, UNKNOWN ones included,
    # so nothing the desk opened rides into expiry after a rollback
    assert _closed_families(res) == set(WAVE1)
    assert {r for _sid, r, _res in res["monitor_exits"]} <= {"time_exit"}
    # roll forward: the desk sees the old code's closes as foreign changes before any open
    store, led = make_store(res["db"])
    try:
        assert led.foreign_mirror()
        ch = led.foreign_changes()
        assert ch["added"] == [] and set(ch["changed"]) <= set(ids.values()) and ch["changed"]
        assert {r["structure_id"] for r in led.live()} == set(ids.values())  # tables untouched
        assert led.store.kv_get(MIRROR_KEY)["schema"] == 1
    finally:
        store.close()


def test_gate_has_teeth_without_the_mirror(old_tree, desk_db, tmp_path):
    """Control: drop the condor from the mirror and 691e98a adopts its legs at
    the broker as two unknown spreads, so the desk would lose them.  The gate
    above passes because of the mirror, not because the old code is idle."""
    src, _ = desk_db
    bare = tmp_path / "bare"
    bare.mkdir()
    shutil.copy(src / "quotes.json", bare / "quotes.json")
    shutil.copy(src / "state.db", bare / "state.db")
    store, led = make_store(bare / "state.db")
    blob = led.store.kv_get(MIRROR_KEY)
    blob["structures"] = [d for d in blob["structures"] if d["strategy"] not in ("iron_condor",)]
    led.store.kv_set(MIRROR_KEY, blob)
    store.close()
    res = _run_old(old_tree, (bare, None), tmp_path, "off", "2026-11-23T11:00:00")
    adopted = [b for b in res["book"] if b["source"] == "adopted"]
    assert len(res["reconcile"]["adopted"]) == 2 and len(adopted) == 2
    condor = sorted(lg.contract for lg in WAVE1["iron_condor"][2])
    assert sorted(sym for b in adopted for sym in b["legs"]) == condor


def test_rollback_with_stressed_marks(old_tree, desk_db, tmp_path):
    """Big moves before T-2: only the legacy families' own limits may fire
    (parity with 691e98a); the new families get no order at all, because the
    mirror hides their signed net from the debit-only rules."""
    res = _run_old(old_tree, desk_db, tmp_path, "close_only", "2026-11-23T11:00:00", stressed_world())
    rec = res["reconcile"]
    assert rec["adopted"] == [] and rec["repair"] == [] and res["monitor_repairs"] == [] and res["covered"] == []
    fams = _closed_families(res)
    assert fams <= {"long_call", "long_put", "call_debit_spread", "put_debit_spread"}
    assert {r for _sid, r, _res in res["monitor_exits"]} <= {"profit_target", "loss_limit"}


def test_rollback_with_in_the_money_short_calls(old_tree, desk_db, tmp_path):
    """FFF/GGG short 105 calls in the money at 108: 691e98a's ex-dividend rule
    closes the whole structure, never the short call alone."""
    res = _run_old(old_tree, desk_db, tmp_path, "close_only", "2026-11-23T11:00:00", itm_short_call_world())
    rec = res["reconcile"]
    assert rec["adopted"] == [] and rec["repair"] == [] and res["monitor_repairs"] == [] and res["covered"] == []
    assert _closed_families(res) == {"call_credit_spread", "iron_condor"}
    assert {r for _sid, r, _res in res["monitor_exits"]} == {"ex_dividend"}
