"""Validated IBKR adapter settings, loopback host guard, and redacted account fingerprint.

Sources:
- TWS API connection & clientId=0 master reservation:
  https://ibkrcampus.com/docs/tws-api/doc/connectivity/establishing-an-api-connection
- Localhost-only socket trust:
  https://www.interactivebrokers.com/docs/tws-api/doc/connectivity/remote-tws-api-connections-with-trader-workstation.md
- Managed accounts & multi-account pin:
  https://www.interactivebrokers.com/docs/tws-api/doc/accounts/managed-accounts
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from stock_agent.config import (
    IBKR_FAMILY_MIN_OPTIONS_LEVEL,
    IbkrAttestedOptionsLevel,
    IbkrOptionsLevelAttestation,
    _parse_ibkr_options_attestation_spec,
    _parse_ibkr_options_level,
    ibkr_account_fingerprint,
    ibkr_family_min_options_level,
    resolve_ibkr_options_level,
)

LOCALHOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost"})
HEALTH_CLIENT_ID = 90  # reserved for ibkr-gateway-health probe
# Lead ruling R3 (owner-declared exclusive trading): the bot's ledger covers the account
# only on this pinned API client id; any other configured or connected id = scope unknown.
EXCLUSIVE_CLIENT_ID = 17
DEFAULT_GATEWAY_MODE_FILE = "/run/ibkr-gateway-health/mode"
IBKR_MARKET_DATA_TYPES: frozenset[str] = frozenset({"auto", "realtime"})
_TRUE: frozenset[str] = frozenset({"1", "true", "yes", "on"})


def _strict_bool(raw: Any) -> Any:
    """IBKR_ALLOW_LIVE: True / False, or None when unrecognised (unknown mode refuses writes)."""
    from stock_agent.ibkr.session import _strict_bool as strict

    return strict(raw)


def fingerprint(account: str) -> str:
    """Return a 12-hex SHA-256 account fingerprint safe for logs, alerts, and epochs."""
    return ibkr_account_fingerprint(account)


@dataclass(frozen=True)
class IbkrSettings:
    """Immutable connection, live-pin, and gateway-health-marker settings for ``IbkrClient``."""

    host: str = "127.0.0.1"
    port: int = 4001
    client_id: int = 17
    account: str = ""
    allow_live: bool = False
    read_only: bool = False
    market_data_type: str = "realtime"
    gateway_mode_file: str = DEFAULT_GATEWAY_MODE_FILE
    # Security 218be1e2 s.2: the regime pin is part of the mode tuple (live cash; paper cash|regt)
    expected_regime: str = ""
    stage2_envelope_key_file: str = ""
    options_level: IbkrAttestedOptionsLevel = "unknown"
    options_level_account_fp: str = ""
    options_level_epoch_id: str = ""
    connect_timeout: float = 8.0
    request_timeout: float = 15.0
    ack_timeout: float = 10.0
    max_backoff: float = 60.0
    pacing_per_s: float = 40.0

    @classmethod
    def from_config(
        cls,
        config: Any = None,
        environ: Mapping[str, str] | None = None,
    ) -> IbkrSettings:
        env = os.environ if environ is None else environ

        def pick(attr: str, var: str, default: Any) -> Any:
            val = None
            if config is not None:
                val = getattr(config, attr, None)
                if val is None or val == "":
                    val = getattr(config, var, None)
            if val is None or val == "":
                val = env.get(var)
            return default if val is None or val == "" else val

        def pick_bool(attr: str, var: str, default: bool) -> bool:
            raw = pick(attr, var, default)
            if isinstance(raw, bool):
                return raw
            return str(raw).strip().lower() in _TRUE

        compact_att = pick("ibkr_options_level_attestation", "IBKR_OPTIONS_LEVEL_ATTESTATION", "")
        raw_lvl = pick("ibkr_options_level", "IBKR_OPTIONS_LEVEL", "")
        raw_fp = pick("ibkr_options_level_account_fp", "IBKR_OPTIONS_LEVEL_ACCOUNT_FP", "")
        raw_ep = pick("ibkr_options_level_epoch_id", "IBKR_OPTIONS_LEVEL_EPOCH_ID", "")
        if compact_att and raw_lvl == "" and raw_fp == "" and raw_ep == "":
            try:
                opt_lvl, opt_fp, opt_ep = _parse_ibkr_options_attestation_spec(str(compact_att))
            except ValueError:
                opt_lvl, opt_fp, opt_ep = "unknown", "", ""
        else:
            try:
                opt_lvl = _parse_ibkr_options_level("unknown" if raw_lvl == "" else raw_lvl)
            except ValueError:
                opt_lvl = "unknown"
            opt_fp = str(raw_fp).strip().lower()
            opt_ep = str(raw_ep).strip()

        return cls(
            host=str(pick("ibkr_host", "IBKR_HOST", cls.host)).strip(),
            port=int(pick("ibkr_port", "IBKR_PORT", cls.port)),
            client_id=int(pick("ibkr_client_id", "IBKR_CLIENT_ID", cls.client_id)),
            account=str(pick("ibkr_account", "IBKR_ACCOUNT", "")).strip(),
            allow_live=_strict_bool(pick("ibkr_allow_live", "IBKR_ALLOW_LIVE", False)),
            read_only=pick_bool("ibkr_read_only", "IBKR_READ_ONLY", False),
            market_data_type=str(
                pick("ibkr_market_data_type", "IBKR_MARKET_DATA_TYPE", cls.market_data_type)
            )
            .strip()
            .lower(),
            gateway_mode_file=str(
                pick("ibkr_gateway_mode_file", "IBKR_GATEWAY_MODE_FILE", cls.gateway_mode_file)
            ).strip(),
            expected_regime=str(pick("ibkr_expected_regime", "IBKR_EXPECTED_REGIME", "")).strip().lower(),
            stage2_envelope_key_file=str(
                pick("ibkr_stage2_envelope_key_file", "IBKR_STAGE2_ENVELOPE_KEY_FILE", "")
            ).strip(),
            options_level=opt_lvl,
            options_level_account_fp=opt_fp,
            options_level_epoch_id=opt_ep,
        )

    @property
    def account_fingerprint(self) -> str:
        return fingerprint(self.account)

    def resolve_options_level(
        self,
        *,
        store: Any = None,
        epoch_id: str | None = None,
        broker_account_fp: str | None = None,
    ) -> IbkrOptionsLevelAttestation:
        return resolve_ibkr_options_level(
            self,
            store=store,
            epoch_id=epoch_id,
            broker_account_fp=broker_account_fp,
        )

    def problem(self) -> str | None:
        if self.host not in LOCALHOSTS:
            return "IBKR_HOST must be localhost"
        if not (1 <= self.port <= 65535):
            return "IBKR_PORT must be in 1..65535"
        if self.client_id < 0:
            return "IBKR_CLIENT_ID must be positive"
        if self.client_id == 0:
            return "IBKR_CLIENT_ID 0 is the TWS master id and is not allowed"
        if self.client_id == HEALTH_CLIENT_ID:
            return "IBKR_CLIENT_ID 90 is reserved for the gateway health probe"
        if self.market_data_type not in IBKR_MARKET_DATA_TYPES:
            return "IBKR_MARKET_DATA_TYPE must be 'auto' or 'realtime'"
        if not self.gateway_mode_file:
            return "IBKR_GATEWAY_MODE_FILE must be non-empty"
        return None

    def write_gate_reason(
        self,
        *,
        managed_accounts: Sequence[str],
        resolved_account: str | None = None,
    ) -> str | None:
        """Return plain read-only reason when I9/I19 live-pin or local read-only gate blocks writes."""
        if self.read_only:
            return "IBKR_READ_ONLY is true"
        accounts = [a for a in managed_accounts if a]
        acct = resolved_account
        if acct is None:
            if self.account and self.account in accounts:
                acct = self.account
            elif len(accounts) == 1:
                acct = accounts[0]
        if not acct:
            return (
                "gateway reported no account"
                if not accounts
                else "several managed accounts and no matching IBKR_ACCOUNT pin"
            )
        if not self.account:
            return "IBKR_ACCOUNT is not pinned"
        if self.account != acct or self.account not in accounts:
            return "IBKR_ACCOUNT does not match the gateway's account"
        from stock_agent.ibkr.session import cross_mode_reason   # paper gate G2: the same rule
        return cross_mode_reason(self, acct)

    def __repr__(self) -> str:
        masked_acct = "'<REDACTED>'" if self.account else "''"
        return (
            f"IbkrSettings(host={self.host!r}, port={self.port!r}, client_id={self.client_id!r}, "
            f"account={masked_acct}, allow_live={self.allow_live!r}, read_only={self.read_only!r}, "
            f"market_data_type={self.market_data_type!r}, gateway_mode_file={self.gateway_mode_file!r})"
        )


__all__ = [
    "DEFAULT_GATEWAY_MODE_FILE",
    "EXCLUSIVE_CLIENT_ID",
    "HEALTH_CLIENT_ID",
    "IBKR_FAMILY_MIN_OPTIONS_LEVEL",
    "IBKR_MARKET_DATA_TYPES",
    "IbkrAttestedOptionsLevel",
    "IbkrOptionsLevelAttestation",
    "IbkrSettings",
    "LOCALHOSTS",
    "fingerprint",
    "ibkr_account_fingerprint",
    "ibkr_family_min_options_level",
    "resolve_ibkr_options_level",
]
