"""Test-only (see tests/conftest.py _ibkr_synthetic_admission): the earlier direct arm for
a pre-epoch synthetic CLEAN record (no epoch_id) and in-memory stores. Production arms no
record directly. Also used by subprocess children that have no conftest."""

from __future__ import annotations

from typing import Any, Callable


def install(setattr_: Callable[[Any, str, Any], Any]) -> None:
    from stock_agent.ibkr import write_interlock as wil
    from stock_agent.ibkr.client import IbkrClient

    real_arm = IbkrClient._arm_interlock
    real_proof = IbkrClient._probe_current_proof
    real_check = IbkrClient._probe_current_check
    real_inv = IbkrClient._probe_inventory_now

    def fixture_rec(rec):
        return isinstance(rec, dict) and rec.get("state") == wil.CLEAN and "epoch_id" not in rec

    def arm(self):              # the earlier synchronous arm, before the connect
        real_arm(self)
        rec = self._bootstrap_pending
        if not fixture_rec(rec):
            return
        self._bootstrap_pending = None
        path = wil.interlock_path(self.orders)
        self._interlock_nonce = wil.cas(path, rec["nonce"], wil.RUNNING, expect=wil.CLEAN)["nonce"]
        self._interlock_armed, self._interlock_hold, self._fixture_armed = True, None, True

    async def proof(self):
        if getattr(self, "_fixture_armed", False) or wil.interlock_path(self.orders) is None:
            return {"fixture": True}, None
        return await real_proof(self)

    def check(self, lane, ref, gen):
        if (lane.get("current") or {}).get("fixture"):
            return None
        return real_check(self, lane, ref, gen)
    def inv_now(self, lane, gen):     # B2: the sink's in-memory twin of the check above
        if (lane.get("current") or {}).get("fixture"):
            return None
        return real_inv(self, lane, gen)
    setattr_(IbkrClient, "_arm_interlock", arm)
    setattr_(IbkrClient, "_probe_current_proof", proof)
    setattr_(IbkrClient, "_probe_current_check", check)
    setattr_(IbkrClient, "_probe_inventory_now", inv_now)

