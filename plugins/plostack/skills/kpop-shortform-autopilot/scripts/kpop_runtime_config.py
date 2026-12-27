#!/usr/bin/env python3
"""Safely initialize, inspect, and update Python K-pop runtime credentials."""

from __future__ import annotations

import argparse
import getpass
import json
from pathlib import Path
import sys

SKILL_ROOT = Path(__file__).resolve().parents[1]
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

from python.kpop_shortform.runtime_config import (
    DEFAULT_RUNTIME_CONFIG,
    RuntimeConfigError,
    initialize_runtime_config,
    load_runtime_credentials,
    set_runtime_credential,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Configure private K-pop shortform runtime credentials")
    parser.add_argument("--config", type=Path, default=DEFAULT_RUNTIME_CONFIG, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="create the private credential file if needed")
    commands.add_parser("status", help="show configured providers without exposing values")
    setter = commands.add_parser("set", help="prompt securely and store one provider credential")
    setter.add_argument("provider", choices=("gemini", "google-tts", "openai", "brave", "google-cse-key", "google-cse-cx"))
    return parser


def main() -> int:
    args = _parser().parse_args()
    path = args.config.expanduser()
    try:
        if args.command == "init":
            saved = initialize_runtime_config(path=path)
            print(f"RUNTIME_CONFIG_READY path={saved}")
            return 0
        if args.command == "set":
            value = getpass.getpass(f"Enter {args.provider} credential (input hidden): ")
            saved = set_runtime_credential(provider=args.provider, value=value, path=path)
            print(f"RUNTIME_CREDENTIAL_SAVED provider={args.provider} path={saved}")
            return 0
        credentials = load_runtime_credentials(path=path)
        print(json.dumps({"configPath": str(path), "configured": credentials.configured()}, ensure_ascii=False))
        return 0
    except RuntimeConfigError as error:
        print(f"RUNTIME_CONFIG_BLOCKED: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
