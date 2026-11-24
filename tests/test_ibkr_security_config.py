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

    assert IbkrSettings(account="", allow_live=True).write_gate_reason(
        managed_accounts=[live_acct]
    ) == "IBKR_ACCOUNT is not pinned"
    assert IbkrSettings(account="U0000002", allow_live=True).write_gate_reason(
        managed_accounts=[live_acct]
    ) == "IBKR_ACCOUNT does not match the gateway's account"
    assert IbkrSettings(account=live_acct, allow_live=False).write_gate_reason(
        managed_accounts=[live_acct]
    ) == "live account and IBKR_ALLOW_LIVE is not true"
    assert IbkrSettings(account=live_acct, allow_live=True, read_only=True).write_gate_reason(
        managed_accounts=[live_acct]
    ) == "IBKR_READ_ONLY is true"

    # Multi-account allowed when pinned account is in managedAccounts() (INTERFACES §10b)
    assert (
        IbkrSettings(account=live_acct, allow_live=True).write_gate_reason(
            managed_accounts=[live_acct, "U0000009"]
        )
        is None
    )
    assert (
        IbkrSettings(account=paper_acct, allow_live=False).write_gate_reason(
            managed_accounts=[paper_acct]
        )
        is None
    )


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
