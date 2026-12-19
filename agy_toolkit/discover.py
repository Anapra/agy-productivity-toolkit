"""Explicit, bounded, quota-gated alternative discovery (`agy-discover`) and Stop trigger recorder."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any

from agy_toolkit import config
from agy_toolkit.efficiency_advisor import CAPABILITY_CACHE_PATH, load_capability_cache
from agy_toolkit.goal_context import build_goal_context
from agy_toolkit.host_events import opaque
from agy_toolkit.miner_core import (
    append_deduped_candidates,
    atomic_write_text,
    file_lock,
)
from agy_toolkit.quota_guard import (
    check_quota_preflight as check_quota_preflight,
)  # legacy import
from agy_toolkit.workspace_model import get_workspace_model

SCHEMA_VERSION = 2


def pending_trigger_path(workspace_dir: str, cli_home: str | None = None) -> str:
    ws_real = os.path.realpath(workspace_dir)
    ws_hash = hashlib.sha256(ws_real.encode("utf-8")).hexdigest()[:16]
    base = cli_home or config.get_cli_home()
    return os.path.join(base, "discovery", ws_hash, "pending_discovery_trigger.json")


def _entry(workspace: str, kind: str, objective: str, evidence: str) -> dict:
    scope = opaque(os.path.realpath(workspace))
    identifier = opaque(scope, kind, objective, evidence)
    if kind not in {
        "supervisor_redirect",
        "supervisor_escalate",
        "advisor_friction",
        "env_recovery_pattern",
        "explicit_user_investigation",
        "security_advisory",
        "host_version_changed",
        "repeated_unexplained_env_failures",
    }:
        kind = "environment" if kind.startswith("local_env_failure:") else "other"
    return dict(
        trigger_id=identifier,
        trigger_type=kind,
        workspace_id=scope,
        objective_ref=opaque(scope, objective),
        evidence_ref=opaque(scope, evidence),
        timestamp=datetime.now(timezone.utc).isoformat(),
        status="pending",
    )


def _queue(path: str, workspace: str) -> list[dict]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return []
    if data.get("schema_version") == 1 and data.get("trigger_type"):
        return [
            _entry(
                workspace,
                data["trigger_type"],
                data.get("objective_ref", ""),
                data.get("evidence_ref", ""),
            )
        ]
    if data.get("schema_version") != 2 or not isinstance(data.get("entries"), list):
        raise ValueError("Invalid discovery queue")
    return data["entries"]


def pending_triggers(workspace_dir: str, cli_home: str | None = None) -> list[dict]:
    return [
        r
        for r in _queue(pending_trigger_path(workspace_dir, cli_home), workspace_dir)
        if r["status"] == "pending"
    ]


def load_pending_trigger(
    workspace_dir: str, cli_home: str | None = None
) -> dict | None:
    return next(iter(pending_triggers(workspace_dir, cli_home)), None)


def record_pending_discovery_trigger(
    workspace_dir: str,
    *,
    trigger_type: str,
    objective_ref: str = "",
    evidence_ref: str = "",
    cli_home: str | None = None,
) -> bool:
    path = pending_trigger_path(workspace_dir, cli_home)
    entry = _entry(workspace_dir, trigger_type, objective_ref, evidence_ref)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with file_lock(path):
        rows = _queue(path, workspace_dir)
        if any(row["trigger_id"] == entry["trigger_id"] for row in rows):
            return False
        atomic_write_text(
            path, json.dumps({"schema_version": 2, "entries": [*rows, entry]})
        )
        return True


def _acknowledge(workspace: str, cli_home: str | None, identifier: str) -> None:
    path = pending_trigger_path(workspace, cli_home)
    with file_lock(path):
        rows = _queue(path, workspace)
        for row in rows:
            if row["trigger_id"] == identifier:
                row["status"] = "processed_locally"
        atomic_write_text(path, json.dumps({"schema_version": 2, "entries": rows}))


def run_discovery(
    workspace_dir: str,
    *,
    query: str = "",
    use_model: bool = False,
    stage: bool = True,
    cli_home: str | None = None,
    capability_cache_path: str = CAPABILITY_CACHE_PATH,
) -> dict[str, Any]:
    """Assemble local goal, capability, and workspace context; stage up to 2 bounded alternatives."""
    ws_real = os.path.realpath(workspace_dir)
    if use_model:
        return dict(
            blocked=True,
            reason="model_research_unimplemented",
            research_performed=False,
            alternatives=[],
            staged_count=0,
        )
    trigger = load_pending_trigger(ws_real, cli_home=cli_home)
    goal_ctx = build_goal_context(ws_real, immediate_task=query)
    ws_model = get_workspace_model(
        ws_real, cli_home=cli_home, capability_cache_path=capability_cache_path
    )
    cap_cache = load_capability_cache(capability_cache_path)

    alternatives: list[dict[str, Any]] = []
    avail_models = cap_cache.get("available_models") or []
    builtin_skills = cap_cache.get("builtin_skills") or []
    clis = ws_model.get("available_clis") or {}

    # Deterministic local alternative 1: capability gap / unused builtin skill
    if builtin_skills and (trigger or query):
        skill_names = [
            s.get("name")
            for s in builtin_skills[:3]
            if isinstance(s, dict) and s.get("name")
        ]
        if skill_names:
            alternatives.append(
                {
                    "project_goal": goal_ctx["hierarchy"]["project_goal"],
                    "current_approach": trigger.get("trigger_type")
                    if trigger
                    else (query or "manual workflow"),
                    "proposed_alternative": f"Leverage existing builtin skills ({', '.join(skill_names)})",
                    "why_better": "Reuses already-installed capabilities without external dependencies.",
                    "evidence_and_source": f"capability_cache ({len(builtin_skills)} builtin skills)",
                    "required_capability": skill_names[0],
                    "scope": "workspace",
                    "effort_and_risk": "low effort / low risk",
                    "first_step": f"Inspect {skill_names[0]} SKILL.md and test in a dry-run session.",
                    "limitations": "Do not apply if the task requires external tools not present in builtin skills.",
                }
            )

    # Deterministic local alternative 2: CLI tooling / test runner check
    if not clis.get("ruff") and len(alternatives) < 2:
        alternatives.append(
            {
                "project_goal": goal_ctx["hierarchy"]["project_goal"],
                "current_approach": "manual or ad-hoc linting/checks",
                "proposed_alternative": "Use pytest-focused verification with existing stdlib/CLI tools",
                "why_better": "Deterministic local verification without adding unapproved packages.",
                "evidence_and_source": f"workspace_model (models={len(avail_models)}, clis={sum(1 for v in clis.values() if v)})",
                "required_capability": "pytest",
                "scope": "workspace",
                "effort_and_risk": "low effort / zero risk",
                "first_step": "Run pytest on the affected module before staging any changes.",
                "limitations": "Does not replace integration tests for live host hooks.",
            }
        )

    alternatives = alternatives[:2]
    staged_count = 0
    if stage and alternatives:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        to_stage = []
        for alt in alternatives:
            to_stage.append(
                {
                    "candidate_type": "discovery_proposal",
                    "detector_id": "agy_discover_v1",
                    "tip_key": "discover:"
                    + opaque(ws_real, json.dumps(alt, sort_keys=True)),
                    "timestamp": now_iso,
                    "status": "pending_human_review",
                    "originWorkspace": ws_real,
                    "matchedRule": alt["proposed_alternative"],
                    "proposal": alt,
                }
            )
        staged_count = append_deduped_candidates(ws_real, to_stage)

    if stage and trigger:
        _acknowledge(ws_real, cli_home, trigger["trigger_id"])
    return {
        "research_performed": False,
        "workspace": ws_real,
        "blocked": False,
        "trigger": trigger,
        "goal_context": goal_ctx,
        "alternatives": alternatives,
        "staged_count": staged_count,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="AGY Explicit Bounded Alternative Discovery"
    )
    parser.add_argument(
        "--workspace", default=os.getcwd(), help="Target workspace directory"
    )
    parser.add_argument(
        "--query", default="", help="Explicit discovery query or immediate task"
    )
    parser.add_argument(
        "--use-model",
        action="store_true",
        help="Unavailable. Model research is not implemented.",
    )
    parser.add_argument(
        "--no-stage", action="store_true", help="Do not stage proposals"
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    res = run_discovery(
        args.workspace,
        query=args.query,
        use_model=args.use_model,
        stage=not args.no_stage,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        if res.get("blocked"):
            print(f"Discovery blocked: {res.get('reason')}", file=sys.stderr)
            return 2
        print(
            f"AGY Discovery ({res['workspace']}): {len(res['alternatives'])} alternative(s), staged={res['staged_count']}"
        )
        for i, alt in enumerate(res["alternatives"], 1):
            print(f"  [{i}] {alt['proposed_alternative']} — {alt['why_better']}")
    return 2 if res.get("blocked") else 0


if __name__ == "__main__":
    raise SystemExit(main())
