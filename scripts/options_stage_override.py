#!/usr/bin/env python3
"""Guarded local operator CLI for audited R6 option-family stage overrides.

Usage examples (dry-run preview unless --confirm is passed):
    python scripts/options_stage_override.py \\
        --family put_credit_spread \\
        --action promote \\
        --approved-by owner \\
        --approval-ref card-2026-11-27 \\
        --reason "Approved Friday R6 promotion card after 32 certified closes" \\
        --confirm
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from stock_agent.config import (
    Config,
    SettingsError,
    apply_operator_stage_override,
    latest_family_stage_record,
    load_settings,
    normalize_option_family,
)
from stock_agent.options_ledger import OptionsLedger
from stock_agent.state_store import StateStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Record an audited R6 option-family stage override in state.db."
    )
    parser.add_argument("--data-dir", type=Path, default=None, help="Override DATA_DIR path.")
    parser.add_argument("--family", required=True, help="Canonical or legacy Wave-1 option family.")
    parser.add_argument(
        "--action",
        required=True,
        choices=("promote", "lift_cut", "lift_loss_bug", "probation", "pause", "kill"),
        help="Audited stage action to record.",
    )
    parser.add_argument("--approved-by", required=True, help="Approving operator identifier.")
    parser.add_argument("--approval-ref", default="", help="Optional R6 card or ticket reference.")
    parser.add_argument("--reason", required=True, help="Plain-language audit reason (>= 8 chars).")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Persist the decision to state.db (without --confirm, prints current state only).",
    )
    return parser


def run_cli(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = load_settings(load_dotenv_file=False, require_runtime_secrets=False)
        cfg = Config.from_settings(settings)
        if args.data_dir is not None:
            cfg = Config(
                **{
                    name: (args.data_dir if name == "DATA_DIR" else getattr(cfg, name))
                    for name in settings.model_fields_set | {"DATA_DIR"}
                }
            )
        canonical = normalize_option_family(args.family)
    except (SettingsError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    db_path = Path(cfg.DATA_DIR) / "state.db"
    store = StateStore(db_path)
    store.open()
    try:
        ledger = OptionsLedger(store)
        current = latest_family_stage_record(ledger, canonical)
        if not args.confirm:
            preview = {
                "mode": "dry_run",
                "family": canonical,
                "requested_action": args.action,
                "current": current,
                "note": "Re-run with --confirm to persist this audited decision.",
            }
            print(json.dumps(preview, sort_keys=True))
            return 0

        applied = apply_operator_stage_override(
            ledger,
            family=canonical,
            action=args.action,
            reason=args.reason,
            approved_by=args.approved_by,
            approval_ref=args.approval_ref,
            config=cfg,
        )
        print(json.dumps(applied, sort_keys=True))
        return 0
    except SettingsError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(run_cli())
