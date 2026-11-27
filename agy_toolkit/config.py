#!/usr/bin/env python3
"""
Centralized Path & Environment Configuration (`agy_toolkit/config.py`, Stdlib-Only).

Zero hardcoded machine paths or private workspace identifiers. All locations can
be overridden via environment variables:
- `AGY_WORKSPACE_ROOT`      : Root workspace directory (defaults to `$HOME`)
- `AGY_PRIVATE_DIR`         : Quarantined private workspace (defaults to `<root>/private-workspace`)
- `AGY_CLI_HOME`            : Antigravity CLI state/telemetry directory (defaults to `~/.gemini/antigravity-cli`)
- `AGY_ROUTING_POLICY_PATH` : Calibrated model routing policy path (defaults to `benchmarks/routing_policy.json`)
"""
from __future__ import annotations

import os
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent
BENCHMARKS_DIR = REPO_ROOT / "benchmarks"


def get_workspace_root() -> str:
    env_val = os.environ.get("AGY_WORKSPACE_ROOT", "").strip()
    return os.path.realpath(os.path.expanduser(env_val)) if env_val else os.path.realpath(str(Path.home()))


def get_private_dir() -> str:
    env_val = os.environ.get("AGY_PRIVATE_DIR", "").strip()
    if env_val:
        return os.path.realpath(os.path.expanduser(env_val))
    return os.path.realpath(os.path.join(get_workspace_root(), "private-workspace"))


def get_cli_home() -> str:
    env_val = os.environ.get("AGY_CLI_HOME", "").strip()
    if env_val:
        return os.path.realpath(os.path.expanduser(env_val))
    return os.path.realpath(os.path.join(str(Path.home()), ".gemini", "antigravity-cli"))


def get_telemetry_dir() -> str:
    return os.path.join(get_cli_home(), "telemetry")


def get_routing_policy_path() -> str:
    env_val = os.environ.get("AGY_ROUTING_POLICY_PATH", "").strip()
    if env_val:
        return os.path.realpath(os.path.expanduser(env_val))
    return str(BENCHMARKS_DIR / "routing_policy.json")


def is_hooks_disabled() -> bool:
    return os.environ.get("AGY_DISABLE_HOOKS", "") == "1"
