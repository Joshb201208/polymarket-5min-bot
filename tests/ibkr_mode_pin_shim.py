"""Test-only mode pin helpers (Risk addendum 78a2c069 items 1-2; Security dca98859).

Synthetic per-mode envelope keys (never real key material) and the bound identity of the
standard test envelope (live, cash, 4001, U0000001, the conftest test epoch).
"""

from __future__ import annotations

TEST_LIVE_KEY = bytes(range(32))
TEST_PAPER_KEY = bytes(range(100, 132))
TEST_EPOCH = "test-epoch-0001"
TEST_ACCOUNT = "U0000001"


def synthetic_key_provider(settings, data_dir):
    from stock_agent.ibkr import mode_pin

    mode = mode_pin.mode_of(getattr(settings, "allow_live", None))
    if mode is None:
        raise ValueError("unknown mode: no envelope key")
    return TEST_LIVE_KEY if mode == "live" else TEST_PAPER_KEY


def bound_test_envelope(step=1, *, allow_live=True, regime="cash", account=TEST_ACCOUNT, epoch=TEST_EPOCH):
    from stock_agent.ibkr import mode_pin, stage2_envelope

    port = mode_pin.LIVE_PORT if allow_live else mode_pin.PAPER_PORT
    key = TEST_LIVE_KEY if allow_live else TEST_PAPER_KEY
    return stage2_envelope.bind(stage2_envelope.STEPS[step], account_mode="live" if allow_live else "paper",
                                account_regime=regime, endpoint_port=port, epoch_id=epoch,
                                account_fp=mode_pin.keyed_fp(key, allow_live=allow_live, regime=regime,
                                                             port=port, account=account))


