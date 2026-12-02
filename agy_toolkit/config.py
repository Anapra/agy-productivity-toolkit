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
import sys
from importlib import resources
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent


def get_benchmarks_dir() -> Path:
    """Resolve `benchmarks` directory from source checkout or installed wheel package data."""
    checkout_dir = REPO_ROOT / "benchmarks"
    if (checkout_dir / "tasks_v2.json").is_file() or checkout_dir.is_dir():
        return checkout_dir
    try:
        pkg_dir = Path(str(resources.files("benchmarks")))
        if pkg_dir.is_dir():
            return pkg_dir
    except Exception:
        pass
    return checkout_dir


def get_examples_dir() -> Path:
    """Resolve `examples` directory from source checkout or installed wheel share data."""
    checkout_dir = REPO_ROOT / "examples"
    if checkout_dir.is_dir():
        return checkout_dir
    installed_dir = Path(sys.prefix) / "share" / "agy-productivity-toolkit" / "examples"
    if installed_dir.is_dir():
        return installed_dir
    return checkout_dir


BENCHMARKS_DIR = get_benchmarks_dir()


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


def get_runtime_routing_policy_path() -> str:
    """Return the writable runtime routing policy path (outside the package/repo)."""
    env_val = os.environ.get("AGY_ROUTING_POLICY_PATH", "").strip()
    if env_val:
        return os.path.realpath(os.path.expanduser(env_val))
    return os.path.join(get_cli_home(), "routing_policy.json")


def get_routing_history_dir() -> str:
    """Return the writable runtime routing policy archive directory."""
    return os.path.join(get_cli_home(), "history")


def get_routing_policy_path() -> str:
    """Return the active policy read path: env override, runtime policy if present, else bundled default."""
    env_val = os.environ.get("AGY_ROUTING_POLICY_PATH", "").strip()
    if env_val:
        return os.path.realpath(os.path.expanduser(env_val))
    runtime_path = os.path.join(get_cli_home(), "routing_policy.json")
    if os.path.exists(runtime_path):
        return runtime_path
    return str(get_benchmarks_dir() / "routing_policy.json")


def is_hooks_disabled() -> bool:
    return os.environ.get("AGY_DISABLE_HOOKS", "") == "1"
