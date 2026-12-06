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
from agy_toolkit.hook_telemetry import sanitize_workspace_name
from agy_toolkit.miner_core import append_deduped_candidates, atomic_write_json
from agy_toolkit.quota_guard import check_quota_preflight
from agy_toolkit.workspace_model import get_workspace_model

SCHEMA_VERSION = 1


def pending_trigger_path(workspace_dir: str, cli_home: str | None = None) -> str:
    ws_real = os.path.realpath(workspace_dir)
    ws_hash = hashlib.sha256(ws_real.encode("utf-8")).hexdigest()[:16]
    base = cli_home or config.get_cli_home()
    return os.path.join(base, "discovery", ws_hash, "pending_discovery_trigger.json")


def load_pending_trigger(workspace_dir: str, cli_home: str | None = None) -> dict[str, Any] | None:
    path = pending_trigger_path(workspace_dir, cli_home=cli_home)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def record_pending_discovery_trigger(
    workspace_dir: str,
    *,
    trigger_type: str,
    objective_ref: str = "",
    evidence_ref: str = "",
    cli_home: str | None = None,
) -> bool:
    """Record a compact, deduplicated discovery trigger outside the user's project."""
    ws_real = os.path.realpath(workspace_dir)
    path = pending_trigger_path(ws_real, cli_home=cli_home)
    existing = load_pending_trigger(ws_real, cli_home=cli_home)
    if existing and (
        existing.get("trigger_type") == trigger_type
        and existing.get("objective_ref", "") == objective_ref
        and existing.get("evidence_ref", "") == evidence_ref
    ):
        return False

    record = {
        "schema_version": SCHEMA_VERSION,
        "trigger_type": str(trigger_type),
        "workspace_id": sanitize_workspace_name(ws_real),
        "objective_ref": str(objective_ref or ""),
        "evidence_ref": str(evidence_ref or ""),
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    atomic_write_json(path, record)
    os.chmod(path, 0o600)
    return True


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
    trigger = load_pending_trigger(ws_real, cli_home=cli_home)
    goal_ctx = build_goal_context(ws_real, immediate_task=query)
    ws_model = get_workspace_model(ws_real, cli_home=cli_home, capability_cache_path=capability_cache_path)
    cap_cache = load_capability_cache(capability_cache_path)

    if use_model:
        q_res = check_quota_preflight()
        if not q_res.get("allowed"):
            return {
                "workspace": ws_real,
                "blocked": True,
                "reason": q_res.get("reason", "quota_denied"),
                "alternatives": [],
                "staged_count": 0,
            }

    alternatives: list[dict[str, Any]] = []
    avail_models = cap_cache.get("available_models") or []
    builtin_skills = cap_cache.get("builtin_skills") or []
    clis = ws_model.get("available_clis") or {}

    # Deterministic local alternative 1: capability gap / unused builtin skill
    if builtin_skills and (trigger or query):
        skill_names = [s.get("name") for s in builtin_skills[:3] if isinstance(s, dict) and s.get("name")]
        if skill_names:
            alternatives.append({
                "project_goal": goal_ctx["hierarchy"]["project_goal"],
                "current_approach": trigger.get("trigger_type") if trigger else (query or "manual workflow"),
                "proposed_alternative": f"Leverage existing builtin skills ({', '.join(skill_names)})",
                "why_better": "Reuses already-installed capabilities without external dependencies.",
                "evidence_and_source": f"capability_cache ({len(builtin_skills)} builtin skills)",
                "required_capability": skill_names[0],
                "scope": "workspace",
                "effort_and_risk": "low effort / low risk",
                "first_step": f"Inspect {skill_names[0]} SKILL.md and test in a dry-run session.",
                "limitations": "Do not apply if the task requires external tools not present in builtin skills.",
            })

    # Deterministic local alternative 2: CLI tooling / test runner check
    if not clis.get("ruff") and len(alternatives) < 2:
        alternatives.append({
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
        })

    alternatives = alternatives[:2]
    staged_count = 0
    if stage and alternatives:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        to_stage = []
        for idx, alt in enumerate(alternatives):
            to_stage.append({
                "candidate_type": "discovery_proposal",
                "detector_id": "agy_discover_v1",
                "tip_key": f"discover:{sanitize_workspace_name(ws_real)}:{idx}:{hashlib.sha256(alt['proposed_alternative'].encode()).hexdigest()[:8]}",
                "timestamp": now_iso,
                "status": "pending_human_review",
                "originWorkspace": ws_real,
                "matchedRule": alt["proposed_alternative"],
                "proposal": alt,
            })
        staged_count = append_deduped_candidates(ws_real, to_stage)

    return {
        "workspace": ws_real,
        "blocked": False,
        "trigger": trigger,
        "goal_context": goal_ctx,
        "alternatives": alternatives,
        "staged_count": staged_count,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AGY Explicit Bounded Alternative Discovery")
    parser.add_argument("--workspace", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--query", default="", help="Explicit discovery query or immediate task")
    parser.add_argument("--use-model", action="store_true", help="Enable model-backed step (subject to quota_guard)")
    parser.add_argument("--no-stage", action="store_true", help="Do not stage proposals")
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
        print(f"AGY Discovery ({res['workspace']}): {len(res['alternatives'])} alternative(s), staged={res['staged_count']}")
        for i, alt in enumerate(res["alternatives"], 1):
            print(f"  [{i}] {alt['proposed_alternative']} — {alt['why_better']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
