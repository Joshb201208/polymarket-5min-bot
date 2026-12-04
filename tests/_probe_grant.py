"""Test-only harness (B2, risk on 39a8d78 (ii)): open the probe's stop lane the way the
engine does, with the grant bound to the adapter's OWN fill evidence for the probe
(``probe_fill_evidence``). Tests of other behaviour use this; the binding itself is tested
directly in tests/test_ibkr_hold_all_writes.py (B2 section)."""

from __future__ import annotations

import inspect
from typing import Any


def grant_lane(c: Any, ref: str, stop_price: Any = 27.0) -> Any:
    lane = c.probe_stop_lane
    params = inspect.signature(lane).parameters
    if "binding" not in params:              # an earlier head (fail-before runs)
        return lane(ref, stop_price=stop_price) if "stop_price" in params else lane(ref)
    try:
        ev = c.probe_fill_evidence(ref)
    except Exception:  # noqa: BLE001 - no evidence: the lane refuses (and latches) on its own
        return lane(ref, stop_price=stop_price)
    binding = {k: ev.get(k) for k in ("ref", "order_id", "con_id", "gen", "epoch")}
    binding["exec_ids"] = list(ev.get("exec_ids") or ())
    return lane(ref, stop_price=stop_price, fill_price=ev["price"], binding=binding)
