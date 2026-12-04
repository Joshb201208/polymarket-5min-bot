"""Option previews are OFF in the hold-all-writes release at every stage (risk on bca40e6
(3); lead): ``option_preview_off()`` always returns a refusal reason, pinned by
tests/test_ibkr_hold_all_writes.py::test_w_option_previews_are_off_in_this_release_at_every_stage.

The preview MECHANICS tests (what-if never transmits, permission latches, dark families)
keep their assertions unchanged and run against the pre-release gate, the release-cap-only
rule as of bca40e6, through this one explicit fixture. It is test-only: nothing in
stock_agent can reach it, and the production gate is tested separately.
"""

from __future__ import annotations

import pytest


def _gate_as_of_bca40e6() -> str | None:
    from stock_agent.ibkr import entry_fence

    if entry_fence.STAGE_CAP < 2:
        return f"option previews are off at release cap stage {entry_fence.STAGE_CAP}"
    return None


@pytest.fixture
def previews_reenabled(monkeypatch):
    from stock_agent.ibkr import options_exec_ibkr as ox

    monkeypatch.setattr(ox, "option_preview_off", _gate_as_of_bca40e6)
    return _gate_as_of_bca40e6
