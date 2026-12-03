"""Test setup.

`stock_agent.config.Config` reads the environment when it is imported, so the
environment has to be cleaned before any test module imports it. That is why
this happens at module level and not in a fixture.

Tests never touch the network and never read the real `.env`.
"""

import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Settings that would change the limits or the trading mode under test.
_OVERRIDES = (
    "STOCK_AGENT_MODE",
    "ALPACA_BASE_URL",
    "MAX_POSITION_PCT",
    "MAX_TOTAL_EXPOSURE_PCT",
    "MAX_CLUSTER_PCT",
    "PRIORITY_SYMBOLS",
    "OPTIONS_ENABLED",
    "TIPRANKS_ENABLED",
    "TIPRANKS_MIN_SMART_SCORE",
    "TIPRANKS_UNIVERSE_LIMIT",
    "TIPRANKS_UNIVERSE_SLICE",
    "STOCK_LOG_LEVEL",
    "OPTIONS_MODE",
    "STOCK_AGENT_LIVE_CONFIRMED",
    "STOCK_TRADING_PAUSED",
    "RISK_PAUSE_NEW_BUYS",
)
# Credentials are blanked so no test can reach a real account by accident.
_CREDENTIALS = (
    "ALPACA_API_KEY",
    "ALPACA_SECRET_KEY",
    "PERPLEXITY_API_KEY",
    "OPENAI_API_KEY",
    "FMP_API_KEY",
    "FINNHUB_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "DISCORD_BOT_TOKEN",
    "ANTHROPIC_API_KEY",
    "TIPRANKS_API_KEY",
    "TIPRANKS_API_TOKEN",
    "TIPRANKS_EMAIL",
    "TIPRANKS_PASSWORD",
)

for _name in _OVERRIDES:
    os.environ.pop(_name, None)
for _name in _CREDENTIALS:
    os.environ[_name] = ""

# State files go to a throwaway directory, never to data/stock_agent.
os.environ["STOCK_DATA_DIR"] = tempfile.mkdtemp(prefix="stock_agent_tests_")


# ---------------------------------------------------------------- fakes
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _empty_owner_focus(monkeypatch, tmp_path_factory):
    """Tests never depend on the owner's real watch list.

    `stock_agent/owner_focus.json` changes whenever the owner updates it, so
    every test starts from an empty list and passes its own symbols in.
    """
    from stock_agent import research_focus

    empty = tmp_path_factory.mktemp("focus") / "owner_focus.json"
    empty.write_text("[]")
    monkeypatch.setitem(research_focus.load_focus.__kwdefaults__, "path", empty)


@pytest.fixture(autouse=True)
def _ibkr_expected_regime(monkeypatch):
    """The FakeGateway account is REGT; the operator pin (IBKR_EXPECTED_REGIME) matches it
    unless a test sets its own. Config loads once at import with no pin, so the client
    reads this from the environment."""
    import os
    if not os.environ.get("IBKR_EXPECTED_REGIME"):
        monkeypatch.setenv("IBKR_EXPECTED_REGIME", "regt")


@pytest.fixture(autouse=True)
def _ibkr_entry_stage(monkeypatch):
    """Lead ruling F6: IBKR_ENTRY_STAGE defaults to 1 (one probe share). Tests written for
    the policy caps run at stage 3 unless they set their own; the F6 tests set it."""
    import os
    if not os.environ.get("IBKR_ENTRY_STAGE"):
        monkeypatch.setenv("IBKR_ENTRY_STAGE", "3")
    # M3: the effective stage is min(config, the durable stage in the state DB); a fresh
    # DB is stage 1 in production. Pre-F6 tests start from a durable stage 3 here; the
    # production default is proven in tests/test_ibkr_entry_fence.py with this undone.
    from stock_agent.ibkr import entry_fence

    production = entry_fence.fresh_state

    def stage_3_state():
        return {**production(), "stage": 3}
    stage_3_state.production = production  # type: ignore[attr-defined]
    # N3: production caps the stage at 2 in code (entry_fence.STAGE_CAP); the pre-F6 tests of
    # the stage 3 paths (options, modify) lift it here only. Undone in test_ibkr_entry_fence.
    stage_3_state.production_cap = entry_fence.STAGE_CAP  # type: ignore[attr-defined]
    monkeypatch.setattr(entry_fence, "fresh_state", stage_3_state)
    monkeypatch.setattr(entry_fence, "STAGE_CAP", 3)


@pytest.fixture(autouse=True)
def _ibkr_synthetic_clean_interlock(request, monkeypatch):
    """Risk (a74bc63 BLOCK): in production a missing write interlock is HELD. Tests that
    build a brand-new persistent orders store get an explicit synthetic CLEAN record (v2,
    by="test-fixture"), as if an operator had bootstrapped it. Interlock tests opt out with
    @pytest.mark.real_interlock."""
    if request.node.get_closest_marker("real_interlock"):
        return
    from pathlib import Path as _P

    from stock_agent.ibkr import orders_store
    from stock_agent.ibkr import write_interlock as wil

    real_init = orders_store.SqliteOrderStore.__init__

    def init(self, path=":memory:", *a, **k):
        new = str(path) != ":memory:" and not _P(path).exists()
        real_init(self, path, *a, **k)
        lock = wil.interlock_path(self)
        if new and lock is not None and not lock.exists():
            wil.write_state(lock, wil.CLEAN, by="test-fixture")
    monkeypatch.setattr(orders_store.SqliteOrderStore, "__init__", init)


@pytest.fixture
def world(request, monkeypatch, tmp_path):
    """The simulated outside world (clock, broker, providers), installed.

    Starts Monday 23 Nov 2026 09:00 ET, or at the aware datetime given by
    `@pytest.mark.world_start(dt)`. Every HTTP request the code makes is
    answered by a fake; state files go to this test's own tmp_path.
    """
    from tests.fakes.world import FakeWorld

    mark = request.node.get_closest_marker("world_start")
    w = FakeWorld(start=mark.args[0]) if mark else FakeWorld()
    w.install(monkeypatch, data_dir=tmp_path)
    yield w
    w.assert_no_unexpected_hosts()


@pytest.fixture(autouse=True)
def _ibkr_synthetic_admission(request, monkeypatch):
    """Lead/risk 4 Dec (d): production arms NO record directly; every start runs the full
    admission proof of a never-admitted bootstrap epoch, and the probe a current flat proof.
    A pre-epoch synthetic test record (CLEAN without an epoch_id: the fixture above, its
    clean-close successors and older tests) and in-memory stores keep the earlier direct arm here, in tests
    only. Any record with an epoch gets the real proof; @pytest.mark.real_admission turns
    this shim off entirely."""
    if request.node.get_closest_marker("real_admission"):
        return
    from tests.ibkr_admission_shim import install

    install(monkeypatch.setattr)
