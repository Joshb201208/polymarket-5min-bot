"""Slice I offline security, R3 hard ceilings, redaction, HTTP safety & kill-switch tests.

All credentials, query tokens, and presigned URL parameters in this file are
constructed dynamically from synthetic primitives — never vendor payloads or
literal secret-like tokens in source code.
"""

from __future__ import annotations

import asyncio
import logging
import re
import tomllib
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from stock_agent.alerts import AlertService, redact_secrets_in_text
from stock_agent.config import (
    ALL_KNOWN_FAMILIES,
    NON_WAVE1_FAMILIES,
    OPTIONS_HARD_MAX_LOSS_TOTAL_PCT,
    OPTIONS_HARD_MAX_STRUCTURES,
    OPTIONS_HARD_PER_TRADE_LOSS_PCT,
    OPTIONS_HARD_SESSION_MAX_NEW_STRUCTURES,
    OPTIONS_HARD_SESSION_NEW_RISK_PCT,
    RETIRED_OPTIONS_V0_NAMES,
    WAVE1_OPEN_FAMILIES,
    Config,
    Settings,
    SettingsError,
    load_settings,
)
from stock_agent.health import HealthState, InputHealthRegistry, InputHealthStatus
from stock_agent.http_safety import (
    ALLOWED_HTTPS_HOSTS,
    DEFAULT_ORATS_S3_MAX_BYTES,
    DataHttpClient,
    SafeHttpError,
    is_allowed_orats_s3_redirect_host,
    scrub_secrets,
    validate_outbound_url,
)
from stock_agent.logging_setup import SecretRedactingFilter, redact_text


def _synth_uuid(seed: int = 42) -> str:
    return str(uuid.UUID(int=seed))


def _synth_sig(char: str = "a", length: int = 64) -> str:
    return char * length


# ---------------------------------------------------------------------------
# 1. Retired v0 OPTIONS_* fields + clean_server_env coverage
# ---------------------------------------------------------------------------


def test_retired_options_v0_fields_removed_from_settings_and_config(tmp_path: Path) -> None:
    assert len(RETIRED_OPTIONS_V0_NAMES) == 11
    cfg = Config(DATA_DIR=tmp_path / "data")
    for name in RETIRED_OPTIONS_V0_NAMES:
        assert name not in Settings.model_fields
        assert not hasattr(Config, name)
        assert not hasattr(cfg, name)
        s_extra = Settings(**{name: 1})
        assert not hasattr(s_extra, name)
        assert name not in s_extra.model_fields_set

    # Legacy server .env containing retired v0 fields still loads cleanly and logs one warning.
    s = load_settings(
        environ={name: "1" for name in RETIRED_OPTIONS_V0_NAMES},
        warn_retired=True,
    )
    assert s.OPTIONS_DESK_ENABLED is False


def test_clean_server_env_strips_retired_options_v0_fields(tmp_path: Path) -> None:
    from scripts.clean_server_env import main as clean_env_main

    env_path = tmp_path / ".env"
    lines = [
        "ALPACA_API_KEY=synth_alpaca_key",
        "ALPACA_SECRET_KEY=synth_alpaca_secret",
        "ALPACA_PAPER=true",
        "STOCK_AGENT_MODE=PAPER",
        "FINNHUB_API_KEY=synth_finnhub",
        "FMP_API_KEY=synth_fmp",
        "PERPLEXITY_API_KEY=synth_pplx",
        "OPENAI_API_KEY=synth_openai",
        "ANTHROPIC_API_KEY=synth_anthropic",
        "DISCORD_BOT_TOKEN=synth_discord",
        "DISCORD_CHANNEL_ID=123456",
        "OPTIONS_MODE=defined_risk",
        "OPTIONS_DESK_ENABLED=false",
    ]
    for idx, retired_name in enumerate(RETIRED_OPTIONS_V0_NAMES, start=1):
        lines.append(f"{retired_name}={idx}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    rc = clean_env_main([str(env_path), "--apply"])
    assert rc == 0
    cleaned_keys = {
        ln.split("=", 1)[0]
        for ln in env_path.read_text(encoding="utf-8").splitlines()
        if ln and not ln.startswith("#")
    }
    assert not (cleaned_keys & set(RETIRED_OPTIONS_V0_NAMES))
    assert "OPTIONS_DESK_ENABLED" in cleaned_keys


# ---------------------------------------------------------------------------
# 2. R3 hard ceilings (25% / 24 structures / 3% per trade) & tighten-only .env
# ---------------------------------------------------------------------------


def test_r3_hard_ceilings_match_ruling_and_forbid_loosening() -> None:
    assert OPTIONS_HARD_MAX_LOSS_TOTAL_PCT == 0.25
    assert OPTIONS_HARD_MAX_STRUCTURES == 24
    assert OPTIONS_HARD_PER_TRADE_LOSS_PCT == 0.03
    assert OPTIONS_HARD_SESSION_NEW_RISK_PCT == 0.05
    assert OPTIONS_HARD_SESSION_MAX_NEW_STRUCTURES == 8

    # Standard profile defaults: 20% / 20 / 2% promoted / 1% probation / 4% session / 6 structures.
    s_std = Settings()
    assert s_std.OPTIONS_RISK_PROFILE == "standard"
    assert s_std.OPTIONS_DESK_MAX_LOSS_TOTAL_PCT == 0.20
    assert s_std.OPTIONS_DESK_MAX_STRUCTURES == 20
    assert s_std.OPTIONS_DESK_PROBATION_MAX_LOSS_PCT == 0.01
    assert s_std.OPTIONS_DESK_PROMOTED_MAX_LOSS_PCT == 0.02
    assert s_std.OPTIONS_DESK_SESSION_NEW_RISK_PCT == 0.04
    assert s_std.OPTIONS_DESK_SESSION_MAX_NEW_STRUCTURES == 6
    assert s_std.OPTIONS_DESK_SESSION_PROBATION_MAX_NEW_STRUCTURES == 3
    assert s_std.options_desk_risk_overrides() == {}

    # Tightening below standard defaults succeeds and exports only explicit overrides.
    cfg_tight = Config(
        OPTIONS_DESK_MAX_LOSS_TOTAL_PCT=0.15,
        OPTIONS_DESK_MAX_STRUCTURES=12,
        OPTIONS_DESK_PROMOTED_MAX_LOSS_PCT=0.015,
    )
    assert cfg_tight.options_desk_risk_overrides() == {
        "total_loss": 0.15,
        "structures": 12,
        "promoted_trade": 0.015,
    }

    # Attempting to loosen above active profile default (even within 25%/24/3% code ceiling) fails closed.
    for bad_kwargs in (
        {"OPTIONS_DESK_MAX_LOSS_TOTAL_PCT": 0.22},
        {"OPTIONS_DESK_MAX_LOSS_TOTAL_PCT": 0.30},
        {"OPTIONS_DESK_MAX_STRUCTURES": 21},
        {"OPTIONS_DESK_MAX_STRUCTURES": 25},
        {"OPTIONS_DESK_PROMOTED_MAX_LOSS_PCT": 0.025},
        {"OPTIONS_DESK_PROMOTED_MAX_LOSS_PCT": 0.04},
        {"OPTIONS_DESK_PROBATION_MAX_LOSS_PCT": 0.015},
        {"OPTIONS_DESK_SESSION_NEW_RISK_PCT": 0.045},
        {"OPTIONS_DESK_SESSION_MAX_NEW_STRUCTURES": 7},
        {"OPTIONS_DESK_ROLLING20_PAUSE_LOSS_PCT": 0.09},
        {"OPTIONS_DESK_ROLLING20_PAUSE_SESSIONS": 3},  # pause_sessions >= 5 only tightens upward
        {"RISK_OPTION_MAX_LOSS_PCT": 0.035},
        {"RISK_OPTION_TOTAL_LOSS_PCT": 0.26},
        {"RISK_OPTION_MAX_STRUCTURES": 25},
    ):
        with pytest.raises((ValidationError, SettingsError)):
            Config(**bad_kwargs)


def test_r3_small_profile_switches_defaults_and_tightens_against_small_caps() -> None:
    cfg_small = Config(OPTIONS_RISK_PROFILE="small")
    assert cfg_small.OPTIONS_DESK_MAX_LOSS_TOTAL_PCT == 0.20
    assert cfg_small.OPTIONS_DESK_MAX_STRUCTURES == 8
    assert cfg_small.OPTIONS_DESK_PROMOTED_MAX_LOSS_PCT == 0.015
    assert cfg_small.OPTIONS_DESK_SESSION_MAX_NEW_STRUCTURES == 3
    assert cfg_small.OPTIONS_DESK_SESSION_PROBATION_MAX_NEW_STRUCTURES == 3
    # Implicit profile defaults do not emit overrides; tightening does.
    assert cfg_small.options_desk_risk_overrides() == {}

    cfg_small_tight = Config(OPTIONS_RISK_PROFILE="small", OPTIONS_DESK_MAX_STRUCTURES=6)
    assert cfg_small_tight.options_desk_risk_overrides() == {"structures": 6}

    with pytest.raises(SettingsError):
        Config(OPTIONS_RISK_PROFILE="small", OPTIONS_DESK_MAX_STRUCTURES=10)
    with pytest.raises(SettingsError):
        Config(OPTIONS_RISK_PROFILE="small", OPTIONS_DESK_PROMOTED_MAX_LOSS_PCT=0.02)


def test_config_class_and_instance_methods_both_work() -> None:
    assert isinstance(Config.options_desk_risk_overrides(), dict)
    assert isinstance(Config.secret_values(), tuple)
    assert isinstance(Config.is_options_paused(), bool)
    assert Config.resolve_family_stage_override("long_call") is None


# ---------------------------------------------------------------------------
# 3. Kill switches: OPTIONS_MODE, OPTIONS_PAUSED, pause files, family flags
# ---------------------------------------------------------------------------


def test_kill_switches_pause_files_and_family_stage_overrides(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    settings = load_settings(
        environ={
            "DATA_DIR": str(data_dir),
            "OPTIONS_FAMILIES": "long_call,put_debit_spread,protective_put",
            "OPTIONS_FAMILY_STAGE_PUT_DEBIT_SPREAD": "paused",
            "OPTIONS_FAMILY_STAGE_PROTECTIVE_PUT": "probation",
        }
    )
    cfg = Config(
        DATA_DIR=data_dir,
        OPTIONS_FAMILIES=settings.OPTIONS_FAMILIES,
        OPTIONS_FAMILY_STAGE_OVERRIDES=settings.OPTIONS_FAMILY_STAGE_OVERRIDES,
    )
    assert cfg.OPTIONS_MODE == "defined_risk"
    assert cfg.OPTIONS_ENGINE_V2 is False
    assert cfg.OPTIONS_DESK_ENABLED is False
    assert cfg.OPTIONS_DESK_LEDGER is False
    assert cfg.OPTIONS_EXEC_V2 is False
    assert cfg.ORATS_ENABLED is False
    assert cfg.UNUSUAL_WHALES_ENABLED is False
    assert cfg.is_options_paused() is False

    # Runtime pause files pause new option entries without restarting the service.
    data_dir.mkdir(parents=True, exist_ok=True)
    for pause_name in ("OPTIONS_PAUSED", "options-paused", "options-deploy-freeze"):
        p = data_dir / pause_name
        p.write_text("paused\n", encoding="utf-8")
        assert cfg.is_options_paused() is True
        assert cfg.resolve_open_families() == ()
        p.unlink()
        assert cfg.is_options_paused() is False

    # Explicit env pause or close_only mode also pauses new openings while leaving exits untouched.
    assert Config(DATA_DIR=data_dir, OPTIONS_PAUSED=True).is_options_paused() is True
    assert Config(DATA_DIR=data_dir, OPTIONS_MODE="close_only").is_options_paused() is True
    assert Config(DATA_DIR=data_dir, OPTIONS_MODE="off").is_options_paused() is True

    # Family allow-list & tighten-only stage overrides:
    assert len(WAVE1_OPEN_FAMILIES) == 11
    assert "covered_call" in NON_WAVE1_FAMILIES
    assert "naked_short_put" not in ALL_KNOWN_FAMILIES
    assert cfg.resolve_open_families() == ("long_call", "protective_put")
    assert cfg.resolve_family_stage_override("long_call") is None
    assert cfg.resolve_family_stage_override("put_debit_spread") == "paused"
    # Tightening-only against ledger stage: cannot promote paused -> probation via .env!
    assert cfg.resolve_family_stage_override("protective_put", ledger_stage="active") == "probation"
    assert cfg.resolve_family_stage_override("protective_put", ledger_stage="paused") == "paused"

    # Rejects "promoted", non-wave1 families in OPTIONS_FAMILIES, or unknown families:
    with pytest.raises(SettingsError):
        load_settings(environ={"OPTIONS_FAMILY_STAGE_LONG_CALL": "promoted"})
    with pytest.raises(SettingsError):
        Config(OPTIONS_FAMILIES="long_call,covered_call")
    with pytest.raises(SettingsError):
        Config(OPTIONS_FAMILIES="long_call,naked_short_put")


# ---------------------------------------------------------------------------
# 4. http_safety: allow-list, ORATS query-token exception & S3 1-hop redirect
# ---------------------------------------------------------------------------


def test_http_safety_allowlist_and_orats_query_token_exception() -> None:
    assert ALLOWED_HTTPS_HOSTS["api.orats.io"] == frozenset({"GET"})
    assert ALLOWED_HTTPS_HOSTS["api.unusualwhales.com"] == frozenset({"GET"})
    assert DEFAULT_ORATS_S3_MAX_BYTES == 8 * 1024 * 1024

    tok = _synth_uuid(101)
    # Token in query is rejected everywhere except GET api.orats.io/datav2/* with allow_orats_query_token=True.
    with pytest.raises(SafeHttpError):
        validate_outbound_url(
            "https://api.unusualwhales.com/api/stock/AAPL/option-contracts",
            params={"token": tok},
        )
    with pytest.raises(SafeHttpError):
        validate_outbound_url(
            "https://api.orats.io/v1/legacy",
            params={"token": tok},
            allow_orats_query_token=True,
        )
    with pytest.raises(SafeHttpError):
        validate_outbound_url(
            "https://api.orats.io/datav2/strikes",
            params={"token": tok},
            allow_orats_query_token=False,
        )

    # Deprecated or account-scoped UW paths are blocked fail-closed.
    with pytest.raises(SafeHttpError):
        validate_outbound_url("https://api.unusualwhales.com/api/stock/AAPL/flow-alerts")
    with pytest.raises(SafeHttpError):
        validate_outbound_url("https://api.unusualwhales.com/api/portfolio")

    # Scoped exception works ONLY when allow_orats_query_token=True on /datav2/*.
    host, path = validate_outbound_url(
        "https://api.orats.io/datav2/strikes",
        params={"tickers": "SPY", "token": tok},
        allow_orats_query_token=True,
    )
    assert (host, path) == ("api.orats.io", "/datav2/strikes")

    # Other credential params (e.g. apikey=) remain forbidden even on ORATS /datav2/*.
    with pytest.raises(SafeHttpError):
        validate_outbound_url(
            "https://api.orats.io/datav2/strikes",
            params={"apikey": tok},
            allow_orats_query_token=True,
        )

    # S3 redirect host validator accepts strictly AWS S3 hosts.
    assert is_allowed_orats_s3_redirect_host("orats-prod-data.s3.us-east-1.amazonaws.com")
    assert is_allowed_orats_s3_redirect_host("s3.amazonaws.com")
    assert not is_allowed_orats_s3_redirect_host("amazonaws.com")
    assert not is_allowed_orats_s3_redirect_host("evilamazonaws.com")
    assert not is_allowed_orats_s3_redirect_host("amazonaws.com.attacker.example")


def test_data_http_client_orats_s3_single_hop_redirect_strips_auth_and_scrubs() -> None:
    asyncio.run(_check_orats_s3_single_hop())


async def _check_orats_s3_single_hop() -> None:
    tok = _synth_uuid(202)
    amz_sig = _synth_sig("b", 64)
    amz_tok = "IQoJb3JpZ2luX2Vj" + ("Z" * 24)
    seen_requests: list[httpx.Request] = []

    s3_url = (
        "https://orats-synth-bucket.s3.us-east-1.amazonaws.com/datav2/strikes.json"
        f"?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Security-Token={amz_tok}&X-Amz-Signature={amz_sig}"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.url.host == "api.orats.io":
            assert request.url.params.get("token") == tok
            assert "authorization" not in {k.lower() for k in request.headers.keys()}
            return httpx.Response(302, headers={"Location": s3_url})
        if request.url.host == "orats-synth-bucket.s3.us-east-1.amazonaws.com":
            assert "authorization" not in {k.lower() for k in request.headers.keys()}
            assert "cookie" not in {k.lower() for k in request.headers.keys()}
            return httpx.Response(200, json={"data": [{"ticker": "SPY", "dte": 21}]})
        raise AssertionError(f"Unexpected host {request.url.host}")

    cfg = Config(ORATS_ENABLED=True, ORATS_API_TOKEN=tok)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as raw_client:
        http = DataHttpClient(config=cfg, client=raw_client)
        resp = await http.get(
            "https://api.orats.io/datav2/strikes",
            params={"tickers": "SPY"},
            headers={"Authorization": "Bearer should_not_forward"},
        )

    assert resp.status_code == 200
    assert resp.json() == {"data": [{"ticker": "SPY", "dte": 21}]}
    assert len(seen_requests) == 2
    assert tok not in str(resp.request.url)
    assert amz_sig not in str(resp.request.url)
    assert amz_tok not in str(resp.request.url)


def test_data_http_client_blocks_bad_redirects_second_hop_oversize_and_scrubs_errors() -> None:
    asyncio.run(_check_orats_and_uw_blocked_paths())


async def _check_orats_and_uw_blocked_paths() -> None:
    tok = _synth_uuid(303)
    uw_key = "uw_" + ("k" * 24)
    amz_sig = _synth_sig("c", 64)
    cfg = Config(
        ORATS_ENABLED=True,
        ORATS_API_TOKEN=tok,
        UNUSUAL_WHALES_ENABLED=True,
        UNUSUAL_WHALES_API_KEY=uw_key,
    )

    # 1) Redirect to non-S3 host is blocked and scrubbed.
    def bad_host_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"Location": f"https://evil.example.com/steal?X-Amz-Signature={amz_sig}"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_host_handler)) as raw:
        http = DataHttpClient(config=cfg, client=raw)
        with pytest.raises(SafeHttpError) as exc_info:
            await http.get("https://api.orats.io/datav2/strikes", params={"tickers": "SPY"})
    assert tok not in str(exc_info.value)
    assert amz_sig not in str(exc_info.value)
    assert exc_info.value.__cause__ is None

    # 2) Redirect Location leaking ORATS token is blocked fail-closed.
    def leaked_token_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"Location": f"https://orats-a.s3.amazonaws.com/a?token={tok}"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(leaked_token_handler)) as raw:
        http = DataHttpClient(config=cfg, client=raw)
        with pytest.raises(SafeHttpError) as exc_leak:
            await http.get("https://api.orats.io/datav2/strikes")
    assert tok not in str(exc_leak.value)

    # 3) Second redirect hop from S3 is blocked (max 1 hop).
    s3_hop_1 = f"https://orats-a.s3.amazonaws.com/a?X-Amz-Signature={amz_sig}"
    s3_hop_2 = f"https://orats-b.s3.amazonaws.com/b?X-Amz-Signature={amz_sig}"

    def two_hop_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.orats.io":
            return httpx.Response(302, headers={"Location": s3_hop_1})
        return httpx.Response(302, headers={"Location": s3_hop_2})

    async with httpx.AsyncClient(transport=httpx.MockTransport(two_hop_handler)) as raw:
        http = DataHttpClient(config=cfg, client=raw)
        with pytest.raises(SafeHttpError) as exc_info2:
            await http.get("https://api.orats.io/datav2/strikes")
    assert tok not in str(exc_info2.value)
    assert amz_sig not in str(exc_info2.value)

    # 4) Oversized S3 body is aborted before unbounded buffering.
    def huge_s3_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.orats.io":
            return httpx.Response(302, headers={"Location": s3_hop_1})
        return httpx.Response(200, content=b"x" * 2048)

    async with httpx.AsyncClient(transport=httpx.MockTransport(huge_s3_handler)) as raw:
        http = DataHttpClient(config=cfg, client=raw)
        with pytest.raises(SafeHttpError):
            await http.get("https://api.orats.io/datav2/strikes", max_bytes=1024)

    # 5) Unusual Whales uses Authorization Bearer header and blocks redirects.
    def uw_redirect_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == f"Bearer {uw_key}"
        return httpx.Response(302, headers={"Location": "https://api.unusualwhales.com/api/market/top"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(uw_redirect_handler)) as raw:
        http = DataHttpClient(config=cfg, client=raw)
        with pytest.raises(SafeHttpError, match="Blocked unexpected HTTP 302 redirect"):
            await http.get("https://api.unusualwhales.com/api/stock/SPY/option-contracts")


# ---------------------------------------------------------------------------
# 5. Unified redaction across logging_setup, http_safety, alerts & Config
# ---------------------------------------------------------------------------


def test_unified_redaction_covers_orats_uw_s3_and_configured_secrets(tmp_path: Path) -> None:
    orats_tok = _synth_uuid(404)
    uw_tok = "uw_live_" + ("z" * 24)
    amz_sig = _synth_sig("d", 64)
    amz_sec = "IQoJb3JpZ2lu" + ("Q" * 28)
    amz_cred = "AKIA" + ("S" * 16) + "%2F20261124%2Fus-east-1%2Fs3%2Faws4_request"

    sample = (
        f"GET https://api.orats.io/datav2/hist/strikes?tickers=AAPL&token={orats_tok} -> "
        f"https://orats.s3.amazonaws.com/f.parquet?X-Amz-Credential={amz_cred}"
        f"&X-Amz-Security-Token={amz_sec}&X-Amz-Signature={amz_sig} | "
        f"Authorization: Bearer {uw_tok} | ORATS_API_TOKEN={orats_tok} | "
        f"UNUSUAL_WHALES_API_KEY={uw_tok}"
    )

    cfg = Config(ORATS_API_TOKEN=orats_tok, UNUSUAL_WHALES_API_KEY=uw_tok)
    assert orats_tok in cfg.secret_values()
    assert uw_tok in cfg.secret_values()

    scrubbed_log = redact_text(sample, secrets=cfg.secret_values())
    scrubbed_http = scrub_secrets(sample, config=cfg)
    scrubbed_alert = redact_secrets_in_text(sample, secrets=cfg.secret_values())
    for output in (scrubbed_log, scrubbed_http, scrubbed_alert):
        assert orats_tok not in output
        assert uw_tok not in output
        assert amz_sig not in output
        assert amz_sec not in output
        assert "AKIA" not in output
        assert "token=[REDACTED]" in output
        assert "X-Amz-Signature=[REDACTED]" in output
        assert "X-Amz-Security-Token=[REDACTED]" in output
        assert "X-Amz-Credential=[REDACTED]" in output

    filt = SecretRedactingFilter(secrets=cfg.secret_values())
    record = logging.LogRecord(
        name="stock_agent.orats",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Provider failure payload=%s",
        args=({"raw": f"echo {orats_tok} and {uw_tok}"},),
        exc_info=None,
    )
    assert filt.filter(record) is True
    rendered = record.getMessage()
    assert orats_tok not in rendered
    assert uw_tok not in rendered

    alert_service = AlertService(cfg, outbox_path=tmp_path / "alert_outbox.json")
    alert_service.alert("warning", "Provider leak check", f"Alert leak check {orats_tok} {uw_tok}", key="leak-1")
    assert len(alert_service.outbox) == 1
    sanitized_alert = alert_service.outbox[0].event.body
    assert orats_tok not in sanitized_alert
    assert uw_tok not in sanitized_alert


# ---------------------------------------------------------------------------
# 6. .gitleaks.toml rules catch synthetic leaks & pass clean strings
# ---------------------------------------------------------------------------


def test_gitleaks_toml_parses_and_catches_orats_uw_and_s3_patterns() -> None:
    gitleaks_path = Path(__file__).resolve().parents[1] / ".gitleaks.toml"
    parsed = tomllib.loads(gitleaks_path.read_text(encoding="utf-8"))
    rules = {rule["id"]: re.compile(rule["regex"]) for rule in parsed.get("rules", [])}
    assert {
        "orats-query-or-env-token",
        "unusual-whales-api-key",
        "aws-s3-presigned-url-signature",
    } <= set(rules.keys())

    tok = _synth_uuid(505)
    uw_key = "uw_secret_" + ("m" * 22)
    sig = _synth_sig("e", 64)

    assert rules["orats-query-or-env-token"].search(
        f"https://api.orats.io/datav2/strikes?tickers=SPY&token={tok}"
    )
    assert rules["orats-query-or-env-token"].search(f"ORATS_API_TOKEN={tok}")
    assert not rules["orats-query-or-env-token"].search("ORATS_API_TOKEN=")
    assert not rules["orats-query-or-env-token"].search(
        "https://api.orats.io/datav2/strikes?tickers=SPY&token=[REDACTED]"
    )

    assert rules["unusual-whales-api-key"].search(f"UNUSUAL_WHALES_API_KEY={uw_key}")
    assert not rules["unusual-whales-api-key"].search("UNUSUAL_WHALES_API_KEY=")

    assert rules["aws-s3-presigned-url-signature"].search(
        f"https://bucket.s3.amazonaws.com/obj?X-Amz-Signature={sig}"
    )
    assert not rules["aws-s3-presigned-url-signature"].search(
        "https://bucket.s3.amazonaws.com/obj?X-Amz-Signature=[REDACTED]"
    )


# ---------------------------------------------------------------------------
# 7. Missing/rejected-key latch: desk degrades, exits & equity untouched
# ---------------------------------------------------------------------------


def test_missing_and_rejected_key_latch_degrades_options_vendors_only(tmp_path: Path) -> None:
    from stock_agent.state_store import StateStore

    now = datetime(2026, 11, 24, 14, 35, tzinfo=timezone.utc)
    transitions: list[tuple[str, str, HealthState, HealthState]] = []

    cfg = Config(
        DATA_DIR=tmp_path,
        ORATS_ENABLED=True,
        ORATS_API_TOKEN="",
        UNUSUAL_WHALES_ENABLED=True,
        UNUSUAL_WHALES_API_KEY="uw_bad_" + ("x" * 24),
        PERPLEXITY_API_KEY="pplx_" + ("y" * 20),
    )
    store = StateStore(tmp_path / "state.db")
    store.open()
    try:
        registry = InputHealthRegistry(
            config=cfg,
            store=store,
            now=lambda: now,
            on_transition=lambda updated, prev: transitions.append(
                (updated.provider, updated.capability, prev, updated.state)
            ),
        )

        # Probe latches missing ORATS key once without network I/O and emits transition once.
        probed = registry.probe_options_provider_keys(at=now)
        assert isinstance(probed["orats"], InputHealthStatus)
        assert probed["orats"].state is HealthState.ABSENT
        assert probed["orats"].latched_reason == "missing_key"
        assert registry.is_blocked("orats", "options_data", now=now) is True
        assert registry.is_options_signal_available("orats", "options_data", now=now) is False

        # Repeated probe in same session does NOT re-emit transition/alert spam.
        registry.probe_options_provider_keys(at=now)
        assert len([t for t in transitions if t[0] == "orats"]) == 1

        # Credit spreads & condor drop out when ORATS is unavailable; debit/single-leg families remain openable.
        kept = registry.filter_openable_families_by_health(
            ("long_call", "put_debit_spread", "put_credit_spread", "iron_condor"),
            now=now,
        )
        assert kept == ("long_call", "put_debit_spread")

        # 401/403 rejected key -> latches PLAN_BLOCKED (rejected_key) with scrubbed summary.
        uw_secret = cfg.UNUSUAL_WHALES_API_KEY
        st_rejected = registry.latch_rejected_key(
            "unusual_whales",
            "flow",
            status_code=401,
            summary=f"401 Unauthorized Authorization: Bearer {uw_secret}",
            at=now,
        )
        assert st_rejected.state is HealthState.PLAN_BLOCKED
        assert st_rejected.latched_reason == "rejected_key"
        assert st_rejected.last_error_summary is not None
        assert uw_secret not in st_rejected.last_error_summary
        assert registry.is_blocked("unusual_whales", "flow", now=now) is True

        # Startup tier detection persists cleanly and marks vendor signal healthy.
        st_tier = registry.record_provider_tier("orats", "delayed", at=now)
        assert st_tier.state is HealthState.HEALTHY
        assert registry.provider_tier("orats") == "delayed"
        assert registry.is_options_signal_available("orats", "options_data", now=now) is True

        # Equity ResearchGate A12 is completely untouched by UW latch!
        registry.record_broker_ok(at=now)
        registry.record_quote("AAPL", now, source="alpaca", fresh=True, now=now)
        registry.record_news_poll(["AAPL"], now, source="alpaca", ok=True)
        registry.record_llm_ok("perplexity", at=now)
        assert registry.research_entry_blockers("AAPL", now=now) == ()

        # Persisted across restart:
        reloaded = InputHealthRegistry(
            config=cfg,
            store=store,
            now=lambda: now,
        )
        assert reloaded.is_blocked("unusual_whales", "flow", now=now) is True
        assert reloaded.provider_tier("orats") == "delayed"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 9. Production Boot Wiring (__main__.py -> load_settings -> Config.from_settings -> StockAgentScheduler)
# ---------------------------------------------------------------------------


def test_main_boot_wiring_propagates_flags_stage_overrides_and_missing_key_latches(
    tmp_path: Path,
    world: object,
) -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from stock_agent.options_registry import Family
    from stock_agent.options_settings import load_options_settings
    from stock_agent.scheduler import StockAgentScheduler

    # 1. Verify load_options_settings honors environ fallback consistently across all desk flags.
    env_only = load_options_settings(
        None,
        environ={
            "OPTIONS_ENGINE_V2": "true",
            "OPTIONS_DESK_ENABLED": "true",
            "OPTIONS_EXEC_V2": "true",
            "OPTIONS_FAMILIES": "long_call,put_credit_spread",
        },
    )
    assert env_only.engine_v2 is True
    assert env_only.desk_enabled is True
    assert env_only.exec_v2 is True
    assert env_only.families == ("long_call", "put_credit_spread")

    # 2. Boot through exact __main__.py sequence: load_settings(env) -> Config.from_settings(settings)
    data_dir = tmp_path / "boot_data"
    alp_id = "-".join(("PK", "SYNTH", "BOOT", "01"))
    alp_sec = "-".join(("SK", "SYNTH", "BOOT", "02"))
    llm_key = "-".join(("PPLX", "SYNTH", "BOOT", "03"))
    settings = load_settings(
        environ={
            "MODE": "PAPER",
            "DATA_DIR": str(data_dir),
            "ALPACA_API_KEY": alp_id,
            "ALPACA_SECRET_KEY": alp_sec,
            "PERPLEXITY_API_KEY": llm_key,
            "OPTIONS_ENGINE_V2": "true",
            "OPTIONS_DESK_ENABLED": "true",
            "OPTIONS_DESK_LEDGER": "true",
            "OPTIONS_EXEC_V2": "true",
            "OPTIONS_RISK_PROFILE": "small",
            "OPTIONS_FAMILIES": "long_call,put_credit_spread,iron_condor",
            "OPTIONS_STAGE_OVERRIDES": "iron_condor:paused",
            "OPTIONS_FAMILY_STAGES": "put_credit_spread=probation",
            "ORATS_ENABLED": "true",
            "ORATS_API_TOKEN": "",
            "UNUSUAL_WHALES_ENABLED": "true",
            "UNUSUAL_WHALES_API_KEY": "",
        },
        require_runtime_secrets=True,
    )
    runtime_config = Config.from_settings(settings)

    # Implicit small-account risk defaults are preserved (not overwritten as explicit overrides!)
    assert runtime_config.options_desk_risk_overrides() == {}
    assert runtime_config.OPTIONS_FAMILY_STAGE_OVERRIDES == {
        "iron_condor": "paused",
        "put_credit_spread": "probation",
    }

    snapshot = SimpleNamespace(
        load=AsyncMock(return_value=None),
        options_vol=AsyncMock(),
        earnings=AsyncMock(),
        poll=AsyncMock(),
    )
    context = SimpleNamespace(context=Mock(), prepare=AsyncMock())
    async def _exercise_boot() -> None:
        sched = StockAgentScheduler(
            runtime_config,
            services=SimpleNamespace(
                options_snapshot_factory=Mock(return_value=snapshot),
                options_context_factory=Mock(return_value=context),
            ),
        )
        try:
            sched.store.open()
            assert sched._desk_enabled() is True
            assert sched._desk_provider is not None
            assert sched.options_ledger is not None
            assert sched.options.settings.engine_v2 is True
            assert sched.options.settings.desk_enabled is True
            assert sched.options.settings.exec_v2 is True
            assert sched.options.settings.families == (
                "long_call",
                "put_credit_spread",
                "iron_condor",
            )

            # Stage overrides resolve through StockAgentScheduler._option_family_stage:
            assert sched._option_family_stage(Family.IRON_CONDOR) == "paused"
            assert sched._option_family_stage(Family.PUT_CREDIT_SPREAD) == "probation"

            # Seam 10: Startup probe latches blank ORATS & UW keys when enabled as missing_key (ABSENT, NOT DISABLED!)
            await sched._desk_provider.probe()
            sched.health.probe_options_provider_keys()
            for cap in ("tier", "quotes_greeks", "vol_surface", "eod_history", "options_data"):
                st_orats = sched.health.status("orats", cap)
                assert st_orats is not None
                assert st_orats.state is HealthState.ABSENT
                assert st_orats.latched_reason == "missing_key"
                assert st_orats.required_for_trading is False

            for cap in ("flow", "market_positioning", "darkpool"):
                st_uw = sched.health.status("unusual_whales", cap)
                assert st_uw is not None
                assert st_uw.state is HealthState.ABSENT
                assert st_uw.latched_reason == "missing_key"
                assert st_uw.required_for_trading is False

            # One-time owner warning alert emitted per missing-key provider (deduped across probes):
            missing_alerts = [
                item.event
                for item in sched.alerts.outbox
                if item.event.key in {"input:orats:missing_key", "input:unusual_whales:missing_key"}
            ]
            assert {ev.key for ev in missing_alerts} == {
                "input:orats:missing_key",
                "input:unusual_whales:missing_key",
            }
            assert len(missing_alerts) == 2

            # Running provider.probe() + probe_options_provider_keys() makes zero vendor network calls,
            # preserves missing_key (does NOT overwrite with DISABLED), and emits zero duplicate alerts!
            await sched._desk_provider.probe()
            sched.health.probe_options_provider_keys()
            assert sched.health.status("orats", "quotes_greeks").latched_reason == "missing_key"  # type: ignore[union-attr]
            assert sched.health.status("unusual_whales", "flow").latched_reason == "missing_key"  # type: ignore[union-attr]
            missing_alerts_after = [
                item.event
                for item in sched.alerts.outbox
                if item.event.key in {"input:orats:missing_key", "input:unusual_whales:missing_key"}
            ]
            assert len(missing_alerts_after) == 2

            # Equity ResearchGate A12 remains completely green:
            now = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
            sched.health.record_broker_ok(at=now)
            sched.health.record_quote("SPY", now, source="alpaca", fresh=True, now=now)
            sched.health.record_news_poll(["SPY"], now, source="alpaca", ok=True)
            sched.health.record_llm_ok("perplexity", at=now)
            assert sched.health.research_entry_blockers("SPY", now=now) == ()
            assert world.net.requests(service="orats") == []
            assert world.net.requests(service="uw") == []
        finally:
            await sched._desk_provider.aclose()
            await sched.http.aclose()
            sched.store.close()

    asyncio.run(_exercise_boot())


# ---------------------------------------------------------------------------
# 10. Audited Durable R6 Operator Stage Overrides & Guarded CLI
# ---------------------------------------------------------------------------


def test_audited_r6_operator_stage_overrides_and_cli_guards(tmp_path: Path) -> None:
    from scripts.options_stage_override import run_cli
    from stock_agent.config import apply_operator_stage_override, latest_family_stage_record
    from stock_agent.options_ledger import OptionsLedger
    from stock_agent.state_store import StateStore

    data_dir = tmp_path / "r6_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config(DATA_DIR=data_dir)

    clock_step = [0]

    def next_iso() -> str:
        clock_step[0] += 1
        return f"2026-11-24T15:00:{clock_step[0]:02d}+00:00"

    store = StateStore(data_dir / "state.db")
    store.open()
    try:
        ledger = OptionsLedger(store, clock=next_iso)

        # 1. Probation -> Active approved promotion works and writes operator audit evidence:
        promoted = apply_operator_stage_override(
            ledger,
            family="put_credit_spread",
            action="promote",
            approved_by="owner",
            approval_ref="card-r6-001",
            reason="Approved Friday R6 promotion card after 34 certified closes",
            config=cfg,
        )
        assert promoted["stage"] == "active"
        assert promoted["rule_text"] == "R6_OPERATOR_PROMOTE"
        assert ledger.stage_of("put_credit_spread") == "active"

        # Tighter .env stage override STILL clamps active -> paused without touching ledger history:
        cfg_clamped = Config(
            DATA_DIR=data_dir,
            OPTIONS_FAMILY_STAGE_OVERRIDES={"put_credit_spread": "paused"},
        )
        assert (
            cfg_clamped.resolve_family_stage_override(
                "put_credit_spread", ledger.stage_of("put_credit_spread")
            )
            == "paused"
        )

        # 2. Automatic R6 weekly CUT (stage='probation', decided_by='r6_weekly_review', verdict='CUT'):
        # Direct promote is refused until lift_cut acknowledges the CUT!
        ledger.set_family_stage(
            "put_credit_spread",
            "probation",
            "R6_WEEKLY_CUT",
            {"verdict": "CUT", "cohort_n": 20, "mean_r": -0.12},
            decided_by="r6_weekly_review",
        )
        with pytest.raises(SettingsError, match="lift_cut"):
            apply_operator_stage_override(
                ledger,
                family="put_credit_spread",
                action="promote",
                approved_by="owner",
                reason="Attempt direct promote without acknowledging CUT",
                config=cfg,
            )

        lifted_cut = apply_operator_stage_override(
            ledger,
            family="put_credit_spread",
            action="lift_cut",
            approved_by="owner",
            approval_ref="cut-review-1",
            reason="Reviewed cohort slippage and approved resuming normal probation",
            config=cfg,
        )
        assert lifted_cut["stage"] == "probation"
        assert lifted_cut["verdict"] == "CUT_LIFTED"
        assert latest_family_stage_record(ledger, "put_credit_spread")["evidence"]["pending_cut"] is False

        # After lift_cut, operator promote succeeds again:
        rep = apply_operator_stage_override(
            ledger,
            family="put_credit_spread",
            action="promote",
            approved_by="owner",
            reason="Re-promoted after post-cut probation cohort passed",
            config=cfg,
        )
        assert rep["stage"] == "active"

        # 3. Certified max-loss bug hold (decided_by='r6_certified_max_loss') with underlying CUT:
        # lift_loss_bug refuses non-bug pauses (e.g. weekly expectancy pause), lifts bug pause to
        # probation, AND preserves underlying pending_cut!
        ledger.set_family_stage(
            "iron_condor",
            "paused",
            "R6_WEEKLY_PAUSE",
            {"verdict": "PAUSE", "sessions": 5},
            decided_by="r6_weekly_review",
        )
        with pytest.raises(SettingsError, match="r6_certified_max_loss"):
            apply_operator_stage_override(
                ledger,
                family="iron_condor",
                action="lift_loss_bug",
                approved_by="owner",
                reason="Should refuse lifting weekly expectancy pause via lift_loss_bug",
                config=cfg,
            )

        ledger.set_family_stage(
            "iron_condor",
            "paused",
            "R6_CERTIFIED_MAX_LOSS_BREACH",
            {
                "structure_id": "struct-synth-bug-01",
                "ratio": 1.09,
                "pending_cut": True,
                "prior_cut": {"cohort_id": "wk-47"},
            },
            decided_by="r6_certified_max_loss",
        )
        from stock_agent.config import acknowledged_loss_bug_breach_ids

        assert acknowledged_loss_bug_breach_ids(ledger) == frozenset()
        lifted_bug = apply_operator_stage_override(
            ledger,
            family="iron_condor",
            action="lift_loss_bug",
            approved_by="owner",
            reason="Root-caused fee rounding on 4-leg condor and verified fix",
            config=cfg,
        )
        assert lifted_bug["stage"] == "probation"
        assert lifted_bug["pending_cut"] is True
        assert lifted_bug["prior_cut"] == {"cohort_id": "wk-47"}
        assert acknowledged_loss_bug_breach_ids(ledger) == frozenset({"struct-synth-bug-01"})
        with pytest.raises(SettingsError, match="lift_cut"):
            apply_operator_stage_override(
                ledger,
                family="iron_condor",
                action="promote",
                approved_by="owner",
                reason="Must still lift underlying CUT before promoting iron_condor",
                config=cfg,
            )

        # 4. Pause files & Wave 2/3 disabled families cannot be bypassed:
        pause_marker = data_dir / "OPTIONS_PAUSED"
        pause_marker.write_text("paused\n", encoding="utf-8")
        with pytest.raises(SettingsError, match="paused or frozen"):
            apply_operator_stage_override(
                ledger,
                family="long_call",
                action="promote",
                approved_by="owner",
                reason="Cannot promote while runtime pause file is active",
                config=cfg,
            )
        pause_marker.unlink()

        with pytest.raises(SettingsError, match="disabled in Wave 1"):
            apply_operator_stage_override(
                ledger,
                family="covered_call",
                action="promote",
                approved_by="owner",
                reason="Wave 2/3 covered_call must never open in Wave 1",
                config=cfg,
            )
    finally:
        store.close()

    # 5. Guarded CLI dry-run (no --confirm) does not mutate DB; --confirm persists atomically:
    rc_dry = run_cli(
        [
            "--data-dir",
            str(data_dir),
            "--family",
            "long_call",
            "--action",
            "promote",
            "--approved-by",
            "owner",
            "--reason",
            "Dry run check for long_call promotion",
        ]
    )
    assert rc_dry == 0

    store_verify = StateStore(data_dir / "state.db")
    store_verify.open()
    try:
        assert OptionsLedger(store_verify).stage_of("long_call") == "probation"
    finally:
        store_verify.close()

    rc_confirm = run_cli(
        [
            "--data-dir",
            str(data_dir),
            "--family",
            "long_call",
            "--action",
            "promote",
            "--approved-by",
            "owner",
            "--approval-ref",
            "cli-001",
            "--reason",
            "Confirmed promotion of long_call via guarded CLI",
            "--confirm",
        ]
    )
    assert rc_confirm == 0

    store_verify2 = StateStore(data_dir / "state.db")
    store_verify2.open()
    try:
        assert OptionsLedger(store_verify2).stage_of("long_call") == "active"
    finally:
        store_verify2.close()


# ---------------------------------------------------------------------------
# 11. Day-One No-Vendor-Key State & Hidden-Input Secret Helper
# ---------------------------------------------------------------------------


def test_day_one_no_orats_key_runs_four_directional_families_and_reports_waiting_lanes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from scripts.set_server_secret import update_secret_in_env_file
    from stock_agent.options_reporting import format_options_data_health_rows

    now = datetime(2026, 11, 24, 15, 30, tzinfo=timezone.utc)
    cfg = Config(
        DATA_DIR=tmp_path,
        OPTIONS_ENGINE_V2=True,
        OPTIONS_DESK_ENABLED=True,
        OPTIONS_FAMILIES=WAVE1_OPEN_FAMILIES,
        ORATS_ENABLED=True,
        ORATS_API_TOKEN="",
        UNUSUAL_WHALES_ENABLED=True,
        UNUSUAL_WHALES_API_KEY="",
    )
    reg = InputHealthRegistry(config=cfg, now=lambda: now)
    reg.probe_options_provider_keys(at=now)

    # Exact 4 directional families remain openable without ORATS or UW:
    openable_now = reg.filter_openable_families_by_health(WAVE1_OPEN_FAMILIES, now=now)
    assert len(openable_now) == 4
    assert set(openable_now) == {
        "long_call",
        "long_put",
        "call_debit_spread",
        "put_debit_spread",
    }

    # Every other Wave-1 lane reports "waiting for ORATS key":
    lanes = reg.describe_options_family_lanes(WAVE1_OPEN_FAMILIES, now=now)
    for fam in ("long_call", "long_put", "call_debit_spread", "put_debit_spread"):
        assert lanes[fam] == "active"
    for fam in (
        "put_credit_spread",
        "call_credit_spread",
        "iron_condor",
        "long_straddle",
        "long_strangle",
        "protective_put",
        "index_put_hedge",
    ):
        assert lanes[fam] == "waiting for ORATS key"

    # Daily brief health text plainly reports missing_key + "waiting for ORATS key":
    brief_txt, _ = format_options_data_health_rows(reg, default_quote_grade="indicative")
    assert "missing_key" in brief_txt
    assert "waiting for ORATS key" in brief_txt

    # Startup shape-validation failure latches unexpected_shape cleanly without leaking keys:
    synth_key = "-".join(("orats", "synth", _synth_uuid(77)))
    st_shape = reg.latch_unexpected_shape(
        "orats",
        "quotes_greeks",
        summary=f"unexpected_shape: missing data array at https://api.orats.io/datav2/cores?token={synth_key}",
        at=now,
    )
    assert st_shape.state is HealthState.UNHEALTHY
    assert st_shape.latched_reason == "unexpected_shape"
    assert synth_key not in (st_shape.last_error_summary or "")
    shape_txt, _ = format_options_data_health_rows(reg, default_quote_grade="indicative")
    assert "unexpected_shape" in shape_txt
    assert synth_key not in shape_txt

    # Hidden-input helper writes 0600 .env without echoing or printing the pasted value:
    env_path = tmp_path / ".env"
    env_path.write_text("MODE=PAPER\nORATS_ENABLED=true\n", encoding="utf-8")
    pasted_val = "-".join(("synth", "hidden", "orats", "987654"))
    rc = update_secret_in_env_file(
        env_path,
        "ORATS_API_TOKEN",
        prompt_fn=lambda _prompt: pasted_val,
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert pasted_val not in captured.out
    assert pasted_val not in captured.err
    assert (env_path.stat().st_mode & 0o777) == 0o600
    loaded = load_settings(env_file=env_path, load_dotenv_file=True, environ={})
    assert loaded.ORATS_API_TOKEN == pasted_val


