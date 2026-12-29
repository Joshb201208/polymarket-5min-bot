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
    """The FakeGateway account is CASH (Security 218be1e2: live is hard cash-only); the operator
    pin (IBKR_EXPECTED_REGIME) matches it unless a test sets its own. Config loads once at
    import with no pin, so the client reads this from the environment."""
    import os
    if not os.environ.get("IBKR_EXPECTED_REGIME"):
        monkeypatch.setenv("IBKR_EXPECTED_REGIME", "cash")
        _live_regime_follows_the_real_profile(monkeypatch)


def _live_regime_follows_the_real_profile(monkeypatch):
    """Lead 29 Dec 2026: live runs only margin_no_borrow (TradingType-S STKNOPT, which the
    FakeGateway's live account sends). A live client built from config under this default
    pin gets that pin; paper keeps cash. A test that sets its own IBKR_EXPECTED_REGIME, or
    replaces the settings, is kept."""
    import dataclasses
    import os

    from stock_agent.ibkr.session import IbkrSettings

    real = IbkrSettings.from_config.__func__

    def from_config(cls, config=None, environ=None):
        s = real(cls, config, environ)
        env = os.environ if environ is None else environ
        pin = env.get("IBKR_EXPECTED_REGIME") or os.environ.get("IBKR_EXPECTED_REGIME")
        if s.allow_live is True and pin == "cash" and s.expected_regime == "cash":
            s = dataclasses.replace(s, expected_regime="margin_no_borrow")
        return s

    monkeypatch.setattr(IbkrSettings, "from_config", classmethod(from_config))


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

    from stock_agent.ibkr import stage2_envelope
    from tests.ibkr_mode_pin_shim import bound_test_envelope

    def stage_3_state():
        # Stage 2 fast path: tests that move to stage 2 get Risk's step 1 envelope as stored
        # by set-envelope; the missing / looser cases use the production state (no envelope).
        return {**production(), "stage": 3, "envelope": stage2_envelope.to_dict(bound_test_envelope())}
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
            if self.get_state(wil.EPOCH_KEY) is None:      # the epoch the test envelope is bound to
                from datetime import datetime as _dt
                from datetime import timezone as _tz

                from tests.ibkr_mode_pin_shim import TEST_EPOCH
                self.put_state(wil.EPOCH_KEY, TEST_EPOCH, at=_dt.now(_tz.utc))
    monkeypatch.setattr(orders_store.SqliteOrderStore, "__init__", init)


@pytest.fixture(autouse=True)
def _ibkr_synthetic_s2_witness(request, monkeypatch, tmp_path_factory):
    """Risk's advance ruling on ee24ace: in production a persistent orders DB without a
    provisioned Stage 2 rollback witness (outside DATA_DIR) holds every Stage 2 write.
    Each brand-new persistent store in a test gets its own witness, provisioned in a
    separate 0700 temp directory (as the operator verb would) and re-attached whenever
    the same DB file is reopened. Witness tests opt out with @pytest.mark.real_s2_witness."""
    if request.node.get_closest_marker("real_s2_witness"):
        yield
        return
    import hashlib as _h
    from pathlib import Path as _P

    from stock_agent.ibkr import orders_store, stage2_witness

    made: dict[str, object] = {}
    wdir = tmp_path_factory.mktemp("s2witness")
    wdir.chmod(0o700)
    real_init = orders_store.SqliteOrderStore.__init__
    real_from = stage2_witness.from_config

    def init(self, path=":memory:", *a, **k):
        key = str(_P(path).resolve()) if str(path) != ":memory:" else ""
        new = bool(key) and not _P(path).exists()
        real_init(self, path, *a, **k)
        if not key:
            return
        if new and key not in made:
            cfg = stage2_witness.WitnessConfig(wdir / (_h.sha256(key.encode()).hexdigest()[:16] + ".witness"),
                                               _P(key).parent)
            stage2_witness.provision(self._db, cfg, by="test-fixture", require_epoch=False,
                                     put_salt=lambda salt: self.put_state(stage2_witness.SALT_KEY, salt,
                                                                           at=__import__("datetime").datetime.now(
                                                                               __import__("datetime").timezone.utc)))
            made[key] = cfg
        if key in made:
            self.s2_witness = made[key]

    def from_config(config):
        cfg = real_from(config)
        if cfg.path is None and cfg.data_dir is not None:
            return made.get(str((cfg.data_dir / "ibkr_orders.sqlite3").resolve()), cfg)
        return cfg

    monkeypatch.setattr(orders_store.SqliteOrderStore, "__init__", init)
    monkeypatch.setattr(stage2_witness, "from_config", from_config)
    # option (b): the binding takes the durable envelope's keyed account fingerprint; ordinary
    # tests have no envelope, so they get one fixed synthetic fingerprint (the real reader
    # is exercised by the witness tests in test_ibkr_stage2_blocker5). Its own MonkeyPatch,
    # so a test's mid-test monkeypatch.undo() keeps it (the store patches above stay on the
    # shared one: they are layered over the interlock fixture's and must unwind with it).
    own = pytest.MonkeyPatch()
    own.setattr(stage2_witness, "_account_fp", lambda db: "0" * 64)
    try:
        yield
    finally:
        own.undo()


@pytest.fixture(autouse=True)
def _ibkr_test_mode_pin_key(request, monkeypatch):
    if request.node.get_closest_marker("real_mode_pin"):
        return
    """Risk addendum 78a2c069 items 1-2 / Security dca98859: synthetic per-mode envelope
    keys through the injected key seam; @pytest.mark.real_mode_pin keeps the production
    key-file provider."""
    from stock_agent.ibkr import mode_pin
    from tests.ibkr_mode_pin_shim import synthetic_key_provider

    monkeypatch.setattr(mode_pin, "KEY_PROVIDER", synthetic_key_provider)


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


# ------------------------------------------------------- no external network
# A test that reaches a real host is a bug: it depends on someone else's server, it can hang,
# and on a production box it could act on a real account. Every test runs with outbound
# connects and DNS lookups restricted to loopback / unix sockets; anything else raises
# immediately and names the destination. Installed at import so session fixtures are covered.
import ipaddress as _ipaddress  # noqa: E402
import socket as _socket  # noqa: E402


class ExternalNetworkBlocked(OSError):
    """Raised when a test tries to reach a non-loopback address."""


# Product code may catch the OSError (a failed broker call is handled like any outage), so
# every attempt is also recorded and the test fails at teardown; see _no_external_network.
_BLOCKED_ATTEMPTS: list[str] = []


_LOCAL_NAMES = {None, "", "localhost", "localhost.localdomain"}
_real_connect = _socket.socket.connect
_real_connect_ex = _socket.socket.connect_ex
_real_getaddrinfo = _socket.getaddrinfo


def _is_loopback_host(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host in _LOCAL_NAMES:
        return True
    try:
        return _ipaddress.ip_address(str(host).split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _check_addr(sock, addr) -> None:
    if sock.family not in (_socket.AF_INET, _socket.AF_INET6):
        return  # AF_UNIX and friends are local by construction
    host = addr[0] if isinstance(addr, tuple) and addr else addr
    if not _is_loopback_host(host):
        _BLOCKED_ATTEMPTS.append(f"connect {addr!r}")
        raise ExternalNetworkBlocked(f"test tried to connect to {addr!r}; tests are offline")


def _guarded_connect(self, addr):
    _check_addr(self, addr)
    return _real_connect(self, addr)


def _guarded_connect_ex(self, addr):
    _check_addr(self, addr)
    return _real_connect_ex(self, addr)


def _guarded_getaddrinfo(host, *args, **kwargs):
    if not _is_loopback_host(host):
        _BLOCKED_ATTEMPTS.append(f"resolve {host!r}")
        raise ExternalNetworkBlocked(f"test tried to resolve {host!r}; tests are offline")
    return _real_getaddrinfo(host, *args, **kwargs)


_socket.socket.connect = _guarded_connect  # type: ignore[method-assign]
_socket.socket.connect_ex = _guarded_connect_ex  # type: ignore[method-assign]
_socket.getaddrinfo = _guarded_getaddrinfo


@pytest.fixture(autouse=True)
def _no_external_network(request):
    """Fail any test that tried to reach a real host, even if the code under test swallowed the
    error. Tests of the guard itself opt out with @pytest.mark.allow_blocked_network."""
    _BLOCKED_ATTEMPTS.clear()
    yield
    attempts, _BLOCKED_ATTEMPTS[:] = list(_BLOCKED_ATTEMPTS), []
    if attempts and not request.node.get_closest_marker("allow_blocked_network"):
        pytest.fail("test tried to reach the network (blocked): " + "; ".join(attempts[:5]), pytrace=False)


@pytest.fixture(autouse=True)
def _strip_dress_rehearsal_log_redaction():
    """scripts/ibkr_dress_rehearsal.py install_log_redaction adds its local _Filter to the
    root logger, every handler, lastResort and every named logger, which is right for the
    one-shot script. A test that runs it (directly or through the `dress` fixture) must not
    leave it behind: it formats records and clears record.args for later tests. After every
    test, remove only that class and put lastResort's formatter back."""
    import logging

    last = logging.lastResort
    fmt = last.formatter if last is not None else None
    yield
    qual = "install_log_redaction.<locals>._Filter"
    targets = [logging.getLogger(), *logging.getLogger().handlers]
    for lg in list(logging.Logger.manager.loggerDict.values()):
        if isinstance(lg, logging.Logger):
            targets += [lg, *lg.handlers]
    if last is not None:
        targets.append(last)
    for t in targets:
        t.filters[:] = [f for f in t.filters if type(f).__qualname__ != qual]
    if last is not None:
        last.setFormatter(fmt)
