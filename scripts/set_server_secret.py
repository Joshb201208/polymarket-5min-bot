#!/usr/bin/env python3
"""Hidden-input helper for setting API keys in server .env without echoing values.

Example on droplet:
    python scripts/set_server_secret.py --env-file /opt/stock-agent/.env --key ORATS_API_TOKEN
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

ALLOWED_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "ORATS_API_TOKEN",
        "UNUSUAL_WHALES_API_KEY",
        "ALPACA_API_KEY",
        "ALPACA_SECRET_KEY",
        "PERPLEXITY_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "FMP_API_KEY",
        "FINNHUB_API_KEY",
        "DISCORD_BOT_TOKEN",
        "TELEGRAM_BOT_TOKEN",
    }
)


def _upsert_env_line(existing_text: str, key: str, value: str) -> str:
    lines = existing_text.splitlines()
    replaced = False
    out: list[str] = []
    prefix = f"{key}="
    for line in lines:
        stripped = line.lstrip()
        if not stripped.startswith("#") and stripped.startswith(prefix):
            if not replaced:
                out.append(f"{key}={value}")
                replaced = True
            continue
        out.append(line)
    if not replaced:
        if out and out[-1].strip():
            out.append("")
        out.append(f"{key}={value}")
    return "\n".join(out) + "\n"


def update_secret_in_env_file(
    env_file: Path,
    key: str,
    *,
    prompt_fn: Callable[[str], str] = getpass.getpass,
) -> int:
    clean_key = key.strip().upper()
    if clean_key not in ALLOWED_SECRET_KEYS:
        print(
            f"ERROR: Unsupported secret key {key!r}. Allowed: {', '.join(sorted(ALLOWED_SECRET_KEYS))}",
            file=sys.stderr,
        )
        return 2

    raw_secret = prompt_fn(f"Paste hidden value for {clean_key}: ").strip()
    if not raw_secret:
        print(f"ERROR: Empty value received for {clean_key}; file not modified.", file=sys.stderr)
        return 2
    if any(ch in raw_secret for ch in ("\n", "\r", "\x00")):
        print(f"ERROR: Invalid control character in input for {clean_key}.", file=sys.stderr)
        return 2

    existing = env_file.read_text(encoding="utf-8") if env_file.exists() else ""
    updated = _upsert_env_line(existing, clean_key, raw_secret)

    env_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".env.secret.", dir=str(env_file.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, env_file)
        os.chmod(env_file, 0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    print(f"Updated {clean_key} in {env_file} (permissions 0600; value hidden).")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Prompt securely (hidden input) to set a secret in .env without echoing."
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
        help="Path to target .env file (default: ./.env).",
    )
    parser.add_argument(
        "--key",
        required=True,
        choices=sorted(ALLOWED_SECRET_KEYS),
        help="Secret variable name to update.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return update_secret_in_env_file(args.env_file, args.key)


if __name__ == "__main__":
    raise SystemExit(main())
