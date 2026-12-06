"""Minimal, lazy, read-only Workspace Intelligence consuming existing capability_cache."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tomllib
from typing import Any

from agy_toolkit import config
from agy_toolkit.efficiency_advisor import CAPABILITY_CACHE_PATH, load_capability_cache
from agy_toolkit.miner_core import atomic_write_json

SAFE_CLI_PROBES = ("python3", "pytest", "git", "agy", "ruff", "mypy", "node", "npm")


def _workspace_model_path(workspace_dir: str, cli_home: str | None = None) -> str:
    ws_real = os.path.realpath(workspace_dir)
    ws_hash = hashlib.sha256(ws_real.encode("utf-8")).hexdigest()[:16]
    base = cli_home or config.get_cli_home()
    return os.path.join(base, "workspace_models", f"{ws_hash}.json")


def _get_git_head(ws_real: str) -> str:
    if not os.path.exists(os.path.join(ws_real, ".git")):
        return ""
    try:
        res = subprocess.run(
            ["git", "-C", ws_real, "rev-parse", "HEAD"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        return res.stdout.strip() if res.returncode == 0 else ""
    except Exception:
        return ""


def _shallow_agents_walk_sig(ws_real: str, max_depth: int = 3, max_entries: int = 200) -> list[int]:
    """Bounded shallow os.lstat walk of .agents/ so nested rule/skill edits invalidate cache."""
    agents_dir = os.path.join(ws_real, ".agents")
    if not os.path.isdir(agents_dir):
        return [0, 0]
    count = 0
    max_mtime_ns = 0
    stack: list[tuple[str, int]] = [(agents_dir, 0)]
    while stack and count < max_entries:
        cur_dir, depth = stack.pop()
        try:
            st_dir = os.lstat(cur_dir)
            max_mtime_ns = max(max_mtime_ns, int(st_dir.st_mtime_ns))
        except OSError:
            continue
        if depth >= max_depth:
            continue
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    if count >= max_entries:
                        break
                    count += 1
                    try:
                        st = entry.stat(follow_symlinks=False)
                        max_mtime_ns = max(max_mtime_ns, int(st.st_mtime_ns))
                        if entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
                            stack.append((entry.path, depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue
    return [count, max_mtime_ns]


def _compute_invalidation_key(ws_real: str) -> dict[str, Any]:
    def _mtime(rel: str) -> float | None:
        p = os.path.join(ws_real, rel)
        try:
            return os.stat(p).st_mtime if os.path.exists(p) else None
        except OSError:
            return None

    return {
        "git_head": _get_git_head(ws_real),
        "pyproject_mtime": _mtime("pyproject.toml"),
        "package_json_mtime": _mtime("package.json"),
        "agents_walk_sig": _shallow_agents_walk_sig(ws_real),
    }


def get_workspace_model(
    workspace_dir: str,
    *,
    cli_home: str | None = None,
    capability_cache_path: str = CAPABILITY_CACHE_PATH,
) -> dict[str, Any]:
    """Lazily load or build minimal workspace metadata without recursive scanning or secret access."""
    ws_real = os.path.realpath(workspace_dir)
    model_path = _workspace_model_path(ws_real, cli_home=cli_home)
    inv_key = _compute_invalidation_key(ws_real)

    if os.path.isfile(model_path):
        try:
            with open(model_path, "r", encoding="utf-8") as fh:
                cached = json.load(fh)
            if isinstance(cached, dict) and cached.get("invalidation_key") == inv_key:
                return cached
        except Exception:
            pass

    pyproject_meta: dict[str, Any] = {}
    pp_path = os.path.join(ws_real, "pyproject.toml")
    if os.path.isfile(pp_path):
        try:
            with open(pp_path, "rb") as fh:
                pp_data = tomllib.load(fh)
            proj = pp_data.get("project") or {}
            pyproject_meta = {
                "name": proj.get("name"),
                "version": proj.get("version"),
                "scripts": sorted((proj.get("scripts") or {}).keys()),
            }
        except Exception:
            pass

    package_json_meta: dict[str, Any] = {}
    pj_path = os.path.join(ws_real, "package.json")
    if os.path.isfile(pj_path):
        try:
            with open(pj_path, "r", encoding="utf-8") as fh:
                pj_data = json.load(fh)
            if isinstance(pj_data, dict):
                package_json_meta = {
                    "name": pj_data.get("name"),
                    "version": pj_data.get("version"),
                    "scripts": sorted((pj_data.get("scripts") or {}).keys()),
                }
        except Exception:
            pass

    agents_entries: list[str] = []
    agents_dir = os.path.join(ws_real, ".agents")
    if os.path.isdir(agents_dir):
        try:
            agents_entries = sorted(os.listdir(agents_dir))
        except OSError:
            pass

    available_clis = {cli: shutil.which(cli) is not None for cli in SAFE_CLI_PROBES}
    cap_cache = load_capability_cache(capability_cache_path)

    model = {
        "schema_version": 1,
        "workspace": ws_real,
        "invalidation_key": inv_key,
        "pyproject_meta": pyproject_meta,
        "package_json_meta": package_json_meta,
        "agents_entries": agents_entries,
        "available_clis": available_clis,
        "auth_status": "unknown",
        "capability_summary": {
            "agy_version": cap_cache.get("agy_version", ""),
            "builtin_skills_count": len(cap_cache.get("builtin_skills", [])),
            "available_models_count": len(cap_cache.get("available_models", [])),
        },
    }

    try:
        os.makedirs(os.path.dirname(model_path), mode=0o700, exist_ok=True)
        atomic_write_json(model_path, model)
        os.chmod(model_path, 0o600)
    except OSError:
        pass
    return model
