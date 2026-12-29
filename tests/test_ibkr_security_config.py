"""Focused offline tests for IBKR config validation, gateway mode file lock, I30 ceilings, and redaction."""

from __future__ import annotations

import logging
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from stock_agent.config import (
    DEFAULT_IBKR_GATEWAY_MODE_FILE,
    Config,
    Settings,
    SettingsError,
    load_settings,
)
from stock_agent.http_safety import RedactingLogFilter, scrub_secrets
from stock_agent.ibkr.settings import HEALTH_CLIENT_ID, IbkrSettings, fingerprint
from stock_agent.ibkr_options_risk import IbkrTier, tier_policy
from stock_agent.logging_setup import redact_text


def test_alpaca_default_requires_alpaca_keys_and_never_imports_ibkr() -> None:
    with pytest.raises(SettingsError, match="ALPACA_API_KEY"):
        load_settings({"BROKER": "alpaca"}, require_runtime_secrets=True)

    s = load_settings(
        {
            "ALPACA_API_KEY": "PKTESTSYNTH0001",
            "ALPACA_SECRET_KEY": "SKTESTSYNTH0001",
        },
        require_runtime_secrets=True,
    )
    assert s.BROKER == "alpaca"

    # Subprocess check: loading config under BROKER=alpaca never imports stock_agent.ibkr or ib_async.
    code = (
        "import sys; "
        "from stock_agent.config import load_settings; "
        "s = load_settings({'ALPACA_API_KEY': 'PK1', 'ALPACA_SECRET_KEY': 'SK1'}, require_runtime_secrets=True); "
        "assert s.BROKER == 'alpaca'; "
        "assert not any(m == 'ib_async' or m.startswith('stock_agent.ibkr') for m in sys.modules)"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_ibkr_boots_with_no_alpaca_keys_and_exposes_lowercase_attrs() -> None:
    s = load_settings(
        {
            "BROKER": "ibkr",
            "ALPACA_API_KEY": "",
            "ALPACA_SECRET_KEY": "",
            "ALPACA_BASE_URL": "https://unused.invalid",
            "IBKR_ACCOUNT": " U0000001 ",
        },
        require_runtime_secrets=True,
    )
    assert s.BROKER == "ibkr"
    assert s.IBKR_HOST == "127.0.0.1"
    assert s.IBKR_PORT == 4001
    assert s.IBKR_CLIENT_ID == 17
    assert s.IBKR_ACCOUNT == "U0000001"
    assert s.IBKR_ALLOW_LIVE is False
    assert s.IBKR_READ_ONLY is False
    assert s.IBKR_MARKET_DATA_TYPE == "realtime"
    assert s.IBKR_GATEWAY_MODE_FILE == DEFAULT_IBKR_GATEWAY_MODE_FILE

    cfg = Config.from_settings(s)
    assert cfg.ibkr_host == "127.0.0.1"
    assert cfg.ibkr_port == 4001
    assert cfg.ibkr_client_id == 17
    assert cfg.ibkr_account == "U0000001"
    assert cfg.ibkr_allow_live is False
    assert cfg.ibkr_read_only is False
    assert cfg.ibkr_market_data_type == "realtime"
    assert cfg.ibkr_gateway_mode_file == DEFAULT_IBKR_GATEWAY_MODE_FILE

    ib_s = IbkrSettings.from_config(cfg, {})
    assert ib_s.problem() is None
    assert ib_s.account == "U0000001"
    assert ib_s.gateway_mode_file == DEFAULT_IBKR_GATEWAY_MODE_FILE


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "10.0.0.5", "192.168.1.20", "ibkr.example.com"])
def test_ibkr_host_must_be_localhost(bad_host: str) -> None:
    with pytest.raises(SettingsError, match="IBKR_HOST"):
        load_settings({"BROKER": "ibkr", "IBKR_HOST": bad_host})
    assert IbkrSettings(host=bad_host).problem() == "IBKR_HOST must be localhost"


@pytest.mark.parametrize("bad_cid", [0, -1, HEALTH_CLIENT_ID])
def test_ibkr_client_id_forbids_zero_negative_and_health_probe(bad_cid: int) -> None:
    with pytest.raises(SettingsError, match="IBKR_CLIENT_ID"):
        load_settings({"BROKER": "ibkr", "IBKR_CLIENT_ID": str(bad_cid)})
    assert IbkrSettings(client_id=bad_cid).problem() is not None


def test_gateway_mode_file_override_allowed_for_tests_refused_in_production(tmp_path: Path) -> None:
    custom = str(tmp_path / "mode")
    # Offline unit test override (require_runtime_secrets=False, MODE="PAPER") succeeds:
    test_s = load_settings({"BROKER": "ibkr", "IBKR_ALLOW_LIVE": "true", "IBKR_GATEWAY_MODE_FILE": custom})
    assert test_s.IBKR_GATEWAY_MODE_FILE == custom
    assert IbkrSettings.from_config(test_s, {}).gateway_mode_file == custom

    # Production startup (require_runtime_secrets=True) refuses any override:
    with pytest.raises(SettingsError, match="IBKR_GATEWAY_MODE_FILE"):
        load_settings(
            {"BROKER": "ibkr", "IBKR_GATEWAY_MODE_FILE": custom},
            require_runtime_secrets=True,
        )

    # Explicit MODE=LIVE also refuses any override even without require_runtime_secrets:
    with pytest.raises(SettingsError, match="IBKR_GATEWAY_MODE_FILE"):
        load_settings(
            {
                "BROKER": "ibkr",
                "STOCK_AGENT_MODE": "LIVE",
                "IBKR_GATEWAY_MODE_FILE": custom,
            }
        )


@pytest.mark.parametrize(
    "forbidden_key",
    ["IBKR_PASSWORD", "IBKR_USERNAME", "IB_PASSWORD", "IB_LOGIN_ID", "IbPassword", "IbLoginId"],
)
def test_forbidden_ibkr_credentials_in_env_or_dotenv_fail_closed(
    tmp_path: Path, forbidden_key: str
) -> None:
    with pytest.raises(SettingsError, match="Forbidden IBKR login credential"):
        load_settings({"BROKER": "ibkr", forbidden_key: "synth-never-in-dotenv"})

    dotenv = tmp_path / ".env"
    dotenv.write_text(f"BROKER=ibkr\n{forbidden_key}=synth-never-in-dotenv\n", encoding="utf-8")
    with pytest.raises(SettingsError, match="Forbidden IBKR login credential"):
        load_settings({}, env_file=dotenv)


def test_ibkr_settings_write_gate_reason_enforces_pin_live_and_read_only() -> None:
    live_acct = "U0000001"
    paper_acct = "DU0000001"
    paper_marker = "/run/ibkr-paper-health/mode"
    live = dict(allow_live=True, expected_regime="margin_no_borrow")
    paper = dict(allow_live=False, port=4002, expected_regime="cash", gateway_mode_file=paper_marker)

    assert IbkrSettings(account="", **live).write_gate_reason(
        managed_accounts=[live_acct]
    ) == "IBKR_ACCOUNT is not pinned"
    assert IbkrSettings(account="U0000002", **live).write_gate_reason(
        managed_accounts=[live_acct]
    ) == "IBKR_ACCOUNT does not match the gateway's account"
    assert IbkrSettings(account=live_acct, allow_live=False, expected_regime="cash").write_gate_reason(
        managed_accounts=[live_acct]
    ) == "live account and IBKR_ALLOW_LIVE is not true"
    assert IbkrSettings(account=live_acct, read_only=True, **live).write_gate_reason(
        managed_accounts=[live_acct]
    ) == "IBKR_READ_ONLY is true"

    # Multi-account allowed when pinned account is in managedAccounts() (INTERFACES §10b)
    assert (
        IbkrSettings(account=live_acct, **live).write_gate_reason(
            managed_accounts=[live_acct, "U0000009"]
        )
        is None
    )
    # paper gate G2 + Security 218be1e2 symmetric tuple: paper = DU on 127.0.0.1:4002 with
    # regime cash or regt and the paper marker; live = U on 127.0.0.1:4001 with regime
    # margin_no_borrow (lead 29 Dec 2026)
    assert IbkrSettings(account=paper_acct, **paper).write_gate_reason(managed_accounts=[paper_acct]) is None
    assert IbkrSettings(account=paper_acct, **dict(paper, expected_regime="regt")).write_gate_reason(
        managed_accounts=[paper_acct]) is None
    assert IbkrSettings(account=paper_acct, **dict(paper, port=4001)).write_gate_reason(
        managed_accounts=[paper_acct]
    ) == "paper mode (IBKR_ALLOW_LIVE false) needs 127.0.0.1 and IBKR_PORT 4002"
    assert IbkrSettings(account=paper_acct, **dict(paper, expected_regime="portfolio")).write_gate_reason(
        managed_accounts=[paper_acct]
    ) == "paper mode needs IBKR_EXPECTED_REGIME exactly cash or regt"
    assert IbkrSettings(account=paper_acct, **dict(paper, gateway_mode_file="/run/ibkr-gateway-health/mode")
                        ).write_gate_reason(managed_accounts=[paper_acct]
    ) == "paper mode needs the paper gateway health marker path"
    assert IbkrSettings(account=paper_acct, allow_live=True, port=4002, expected_regime="cash").write_gate_reason(
        managed_accounts=[paper_acct]
    ) == "paper account and IBKR_ALLOW_LIVE is true (live mode refuses a paper identity)"
    assert IbkrSettings(account=live_acct, port=4002, **live).write_gate_reason(
        managed_accounts=[live_acct]
    ) == "live mode (IBKR_ALLOW_LIVE true) needs 127.0.0.1 and IBKR_PORT 4001"
    assert IbkrSettings(account=live_acct, allow_live=True, expected_regime="regt").write_gate_reason(
        managed_accounts=[live_acct]
    ) == "live mode needs IBKR_EXPECTED_REGIME margin_no_borrow"
    assert IbkrSettings(account=live_acct, allow_live=True, expected_regime="cash").write_gate_reason(
        managed_accounts=[live_acct]
    ) == "live mode needs IBKR_EXPECTED_REGIME margin_no_borrow"
    assert IbkrSettings(account=live_acct, gateway_mode_file=paper_marker, **live).write_gate_reason(
        managed_accounts=[live_acct]
    ) == "live mode refuses the paper gateway health marker"
    assert IbkrSettings(account=live_acct, allow_live=False, port=4002, expected_regime="cash").write_gate_reason(
        managed_accounts=[live_acct]
    ) == "live account and IBKR_ALLOW_LIVE is not true"
    assert IbkrSettings(account="DU0000002", **paper).write_gate_reason(
        managed_accounts=[paper_acct]
    ) == "IBKR_ACCOUNT does not match the gateway's account"
    # unknown mode: an unrecognised IBKR_ALLOW_LIVE is neither live nor paper
    odd = IbkrSettings.from_config(None, {"IBKR_ALLOW_LIVE": "maybe", "IBKR_ACCOUNT": live_acct,
                                          "IBKR_EXPECTED_REGIME": "cash"})
    assert odd.allow_live is None
    assert odd.write_gate_reason(managed_accounts=[live_acct]) == (
        "IBKR_ALLOW_LIVE is not a strict true/false (unknown mode)")


def test_redaction_scrubs_ibkr_accounts_and_logins_without_corrupting_occ_or_hex() -> None:
    s = Settings(BROKER="ibkr", IBKR_ACCOUNT="U0000001")
    cfg = Config.from_settings(s)

    # repr and redacted_summary never leak raw IBKR_ACCOUNT
    assert "U0000001" not in repr(s)
    assert "U0000001" not in repr(cfg)
    assert "U0000001" not in repr(IbkrSettings(account="U0000001"))
    summary = s.redacted_summary()
    assert "U0000001" not in str(summary)
    assert summary["ibkr"]["account_pinned"] is True
    assert summary["ibkr"]["account_fingerprint"] == fingerprint("U0000001")

    raw_msg = (
        "acct U0000001 paper DU0000002 advisor FA000003 DF0000004 "
        "IbLoginId=synth_user_99 IbPassword=synth_pass_99 "
        "occ1=U261218C00025000 occ2=UAL261218C00095000 occ3=DUOL261218P00250000 "
        "fp=fa0123456789"
    )
    cleaned = scrub_secrets(raw_msg, config=cfg)
    assert "U0000001" not in cleaned
    assert "DU0000002" not in cleaned
    assert "FA000003" not in cleaned
    assert "DF0000004" not in cleaned
    assert "synth_user_99" not in cleaned
    assert "synth_pass_99" not in cleaned
    # OCC option symbols & lowercase hex digests stay untouched
    assert "U261218C00025000" in cleaned
    assert "UAL261218C00095000" in cleaned
    assert "DUOL261218P00250000" in cleaned
    assert "fa0123456789" in cleaned
    assert redact_text("ibkr_username: synth_op_user") == "ibkr_username: [REDACTED]"

    # Log filter scrubs args and exception tracebacks
    flt = RedactingLogFilter(config=cfg)
    rec = logging.LogRecord("test", logging.WARNING, __file__, 1, "Managed %s", ("U0000001",), None)
    assert flt.filter(rec) is True
    assert "U0000001" not in rec.getMessage()


def test_i30_ibkr_options_settings_match_risk_engine_and_enforce_ceilings() -> None:
    s = load_settings({"BROKER": "ibkr"})
    small = tier_policy(s, IbkrTier.SMALL)
    mid = tier_policy(s, IbkrTier.MID)
    assert (small.xsp_trade, small.other_trade, small.total, small.new_risk) == (
        Decimal("0.05"),
        Decimal("0.03"),
        Decimal("0.40"),
        Decimal("0.10"),
    )
    assert (small.daily_latch, small.rolling_probation, small.rolling_pause) == (
        Decimal("0.04"),
        Decimal("0.08"),
        Decimal("0.12"),
    )
    assert small.directional_cluster == Decimal("0.12")
    assert (mid.xsp_trade, mid.other_trade, mid.total) == (
        Decimal("0.03"),
        Decimal("0.02"),
        Decimal("0.30"),
    )

    # Tightening within ceilings succeeds, including shorthand directional-cluster alias:
    tighter = load_settings(
        {
            "BROKER": "ibkr",
            "IBKR_OPTIONS_SMALL_MAX_XSP_LOSS_PCT": "0.04",
            "IBKR_OPTIONS_CORRELATED_DIRECTIONAL_MAX_OPEN_LOSS_PCT": "0.10",
        }
    )
    assert tighter.IBKR_OPTIONS_SMALL_MAX_XSP_LOSS_PCT == pytest.approx(0.04)
    assert tighter.IBKR_OPTIONS_CORRELATED_DIRECTIONAL_CLUSTER_MAX_OPEN_LOSS_PCT == pytest.approx(0.10)

    # Outer ceiling violations fail at boot:
    with pytest.raises(SettingsError, match="IBKR_OPTIONS_SMALL_MAX_XSP_LOSS_PCT"):
        load_settings({"BROKER": "ibkr", "IBKR_OPTIONS_SMALL_MAX_XSP_LOSS_PCT": "0.06"})
    with pytest.raises(SettingsError, match="IBKR_OPTIONS_SMALL_MAX_OPEN_LOSS_PCT"):
        load_settings({"BROKER": "ibkr", "IBKR_OPTIONS_SMALL_MAX_OPEN_LOSS_PCT": "0.45"})
    with pytest.raises(SettingsError, match="IBKR_OPTIONS_SMALL_ROLLING_PAUSE_PCT"):
        load_settings({"BROKER": "ibkr", "IBKR_OPTIONS_SMALL_ROLLING_PAUSE_PCT": "0.15"})

    # Coherence ordering violations fail at boot:
    with pytest.raises(SettingsError, match="SESSION_LOSS_LATCH_PCT"):
        load_settings(
            {
                "BROKER": "ibkr",
                "IBKR_OPTIONS_SMALL_SESSION_LOSS_LATCH_PCT": "0.04",
                "IBKR_OPTIONS_SMALL_ROLLING_PROBATION_PCT": "0.04",
            }
        )
    with pytest.raises(SettingsError, match="MAX_NEW_SESSION_LOSS_PCT"):
        load_settings(
            {
                "BROKER": "ibkr",
                "IBKR_OPTIONS_SMALL_MAX_XSP_LOSS_PCT": "0.05",
                "IBKR_OPTIONS_SMALL_MAX_NEW_SESSION_LOSS_PCT": "0.04",
            }
        )


def test_requirements_ibkr_separate_and_hash_pinned() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    base_reqs = (repo_root / "requirements.txt").read_text(encoding="utf-8")
    ibkr_reqs = (repo_root / "requirements-ibkr.txt").read_text(encoding="utf-8")

    assert "ib-async" not in base_reqs and "ib_async" not in base_reqs
    for pkg in ("ib-async==2.1.0", "aeventkit==2.1.0", "nest-asyncio==1.6.0", "tzdata==2025.3", "numpy==2.4.4"):
        assert pkg in ibkr_reqs
    assert "--hash=sha256:f6d8b991bdbd6dd38e700c61b3dced06ebe0f14be4e5263e2ef10ba10b88d434" in ibkr_reqs


def test_ibkr_options_level_default_unknown_leaves_all_families_dark() -> None:
    from stock_agent.config import ALL_KNOWN_FAMILIES, IBKR_FAMILY_MIN_OPTIONS_LEVEL, resolve_ibkr_options_level

    assert set(IBKR_FAMILY_MIN_OPTIONS_LEVEL) == set(ALL_KNOWN_FAMILIES)
    s = load_settings({"BROKER": "ibkr", "IBKR_ACCOUNT": "U0000001"})
    assert s.IBKR_OPTIONS_LEVEL == "unknown"
    att = resolve_ibkr_options_level(
        s, epoch_id="ep-000000000001", broker_account_fp=s.ibkr_account_fingerprint
    )
    assert not att.valid and att.effective_level is None
    assert att.reason == "ibkr_options_level_unattested"
    for fam in ALL_KNOWN_FAMILIES:
        assert not att.allowed_family(fam)
        assert att.check_family(fam) == "pending"


def test_ibkr_options_level_requires_valid_fingerprint_and_epoch_binding() -> None:
    from stock_agent.config import ibkr_account_fingerprint

    fp = ibkr_account_fingerprint("U0000001")

    # Numeric level without binding tokens is rejected at config load:
    with pytest.raises(SettingsError, match="requires both IBKR_OPTIONS_LEVEL_ACCOUNT_FP and IBKR_OPTIONS_LEVEL_EPOCH_ID"):
        load_settings({"BROKER": "ibkr", "IBKR_ACCOUNT": "U0000001", "IBKR_OPTIONS_LEVEL": "3"})

    # Raw account ID in IBKR_OPTIONS_LEVEL_ACCOUNT_FP is rejected (must be 12-hex SHA-256 prefix):
    with pytest.raises(SettingsError, match="12-character lowercase hex SHA-256"):
        load_settings(
            {
                "BROKER": "ibkr",
                "IBKR_ACCOUNT": "U0000001",
                "IBKR_OPTIONS_LEVEL": "3",
                "IBKR_OPTIONS_LEVEL_ACCOUNT_FP": "U0000001",
                "IBKR_OPTIONS_LEVEL_EPOCH_ID": "ep-000000000001",
            }
        )

    # Out-of-range level is rejected:
    with pytest.raises(SettingsError, match="IBKR_OPTIONS_LEVEL"):
        load_settings(
            {
                "BROKER": "ibkr",
                "IBKR_ACCOUNT": "U0000001",
                "IBKR_OPTIONS_LEVEL": "5",
                "IBKR_OPTIONS_LEVEL_ACCOUNT_FP": fp,
                "IBKR_OPTIONS_LEVEL_EPOCH_ID": "ep-000000000001",
            }
        )


def test_ibkr_options_level_family_mapping_and_invalidation_on_account_or_epoch_change(
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    from datetime import UTC, datetime

    from stock_agent import broker_epoch
    from stock_agent.config import ibkr_account_fingerprint, resolve_ibkr_options_level
    from stock_agent.state_store import StateStore

    now = datetime(2026, 11, 24, 13, 0, tzinfo=UTC)
    store = StateStore(tmp_path / "state.db")
    store.open()
    request.addfinalizer(store.close)
    ep = broker_epoch.stamp_new(store, "ibkr", now)
    fp1 = ibkr_account_fingerprint("U0000001")

    # Before the epoch in state.db is bound to U0000001, store-based resolution stays pending:
    s_l2 = load_settings(
        {
            "BROKER": "ibkr",
            "IBKR_ACCOUNT": "U0000001",
            "IBKR_OPTIONS_LEVEL": "level_2",
            "IBKR_OPTIONS_LEVEL_ACCOUNT_FP": fp1,
            "IBKR_OPTIONS_LEVEL_EPOCH_ID": ep.epoch_id,
        }
    )
    att_unbound = resolve_ibkr_options_level(s_l2, store=store, broker_account_fp=fp1)
    assert not att_unbound.valid and att_unbound.reason == "ibkr_epoch_unbound"

    # Bind epoch to U0000001 via broker_epoch.account_check:
    assert broker_epoch.account_check(store, account_id="U0000001", is_paper=False, bind=True) is None
    assert broker_epoch.read(store).account_fp == fp1

    # Level 2 bound to U0000001 and ep.epoch_id:
    att2 = resolve_ibkr_options_level(s_l2, store=store, broker_account_fp=fp1)
    assert att2.valid and att2.effective_level == 2 and att2.reason == "verified"
    for allowed_l2 in (
        "covered_call",
        "long_call",
        "long_put",
        "protective_put",
        "index_put_hedge",
        "long_straddle",
        "long_strangle",
        "call_debit_spread",
        "put_debit_spread",
        "collar",
    ):
        assert att2.allowed_family(allowed_l2)
        assert att2.check_family(allowed_l2) == "permitted"
    for denied_l3 in ("put_credit_spread", "call_credit_spread", "iron_condor", "cash_secured_put"):
        assert not att2.allowed_family(denied_l3)
        assert att2.check_family(denied_l3) == "denied"
        assert att2.permission_to_request(denied_l3) == "IBKR Options Level 3"

    # Compact IBKR_OPTIONS_LEVEL_ATTESTATION for Level 3 permits credit spreads & iron condors:
    s_l3 = load_settings(
        {
            "BROKER": "ibkr",
            "IBKR_ACCOUNT": "U0000001",
            "IBKR_OPTIONS_LEVEL_ATTESTATION": f"3:{fp1}:{ep.epoch_id}",
        }
    )
    att3 = resolve_ibkr_options_level(s_l3, store=store, broker_account_fp=fp1)
    assert att3.valid and att3.effective_level == 3
    assert att3.allowed_family("iron_condor") and att3.allowed_family("put_credit_spread")
    assert not att3.allowed_family("custom") and att3.check_family("custom") == "denied"

    # Changing the pinned IBKR_ACCOUNT still boots (so exits keep running) and invalidates the attestation:
    s_changed_pin = load_settings(
        {
            "BROKER": "ibkr",
            "IBKR_ACCOUNT": "U0000002",
            "IBKR_OPTIONS_LEVEL": "3",
            "IBKR_OPTIONS_LEVEL_ACCOUNT_FP": fp1,
            "IBKR_OPTIONS_LEVEL_EPOCH_ID": ep.epoch_id,
        }
    )
    assert s_changed_pin.redacted_summary()["ibkr"]["options_level_pinned_account_matches"] is False
    att_bad_pin = resolve_ibkr_options_level(s_changed_pin, store=store)
    assert not att_bad_pin.valid and att_bad_pin.effective_level is None
    assert att_bad_pin.reason == "ibkr_options_level_pinned_account_mismatch"
    assert att_bad_pin.check_family("long_call") == "pending"

    # Broker reporting a different account fingerprint invalidates it:
    fp2 = ibkr_account_fingerprint("U0000002")
    att_bad_broker = resolve_ibkr_options_level(s_l3, store=store, broker_account_fp=fp2)
    assert not att_bad_broker.valid and att_bad_broker.reason == "ibkr_options_level_broker_account_mismatch"

    # Calling without store or epoch_id fails closed:
    att_no_epoch = resolve_ibkr_options_level(s_l3, broker_account_fp=fp1)
    assert not att_no_epoch.valid and att_no_epoch.reason == "ibkr_epoch_unverified"

    # Cutting a new epoch invalidates the old attestation immediately:
    ep_new = broker_epoch.stamp_new(store, "ibkr", now)
    assert broker_epoch.account_check(store, account_id="U0000001", is_paper=False, bind=True) is None
    assert ep_new.epoch_id != ep.epoch_id
    att_old_epoch = resolve_ibkr_options_level(s_l3, store=store, broker_account_fp=fp1)
    assert not att_old_epoch.valid and att_old_epoch.effective_level is None
    assert att_old_epoch.reason == "ibkr_options_level_epoch_mismatch"


def test_ibkr_client_permission_seam_integrates_with_attested_level(tmp_path: Path) -> None:
    import asyncio

    from stock_agent.broker_factory import make_broker
    from stock_agent.config import ibkr_account_fingerprint, load_settings
    from tests.fakes.clock import SimClock
    from tests.fakes.ibkr import FakeGateway, FakeIbkr, write_gateway_marker

    acct = "U0000001"
    fp = ibkr_account_fingerprint(acct)
    epoch = "ep-112233445566"
    clock = SimClock.at_et(2026, 11, 24, 10, 0)
    mode_file = write_gateway_marker(tmp_path / "gw")

    gw = FakeGateway(clock, cash=10_000.0, account=acct)
    cfg = load_settings(
        {
            "BROKER": "ibkr",
            "IBKR_ACCOUNT": acct,
            "IBKR_ALLOW_LIVE": "true",
            "IBKR_GATEWAY_MODE_FILE": mode_file,
            "IBKR_OPTIONS_LEVEL": "2",
            "IBKR_OPTIONS_LEVEL_ACCOUNT_FP": fp,
            "IBKR_OPTIONS_LEVEL_EPOCH_ID": epoch,
            "STOCK_AGENT_DATA_DIR": str(tmp_path / "data"),
        }
    )
    client = make_broker(cfg, ib=FakeIbkr(gw))
    asyncio.run(client.connect())
    try:
        # Before book_epoch_id is bound -> pending:
        assert asyncio.run(client.option_open_permission("long_call", minimum_level=2)) == "pending"

        # Bound to matching epoch -> Level 2 permitted, Level 3 denied:
        client.book_epoch_id = epoch
        assert asyncio.run(client.option_open_permission("long_call", minimum_level=2)) == "permitted"
        assert asyncio.run(client.option_open_permission("iron_condor", minimum_level=3)) == "denied"

        # Bound to a different epoch -> pending:
        client.book_epoch_id = "ep-999999999999"
        assert asyncio.run(client.option_open_permission("long_call", minimum_level=2)) == "pending"
    finally:
        asyncio.run(client.close())

