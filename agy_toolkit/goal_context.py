"""Goal Intelligence from explicit structured artifacts only (no transcript scraping, no LLM)."""
from __future__ import annotations

import json
import os
from typing import Any

from agy_toolkit import config
from agy_toolkit.miner_core import validate_transcript_path
from agy_toolkit.objective_guard import load_objective_contract
from agy_toolkit.rule_registry import parse_mined_rules


def _load_explicit_goal_file(workspace_dir: str) -> tuple[dict[str, Any] | None, str | None]:
    ws_real = os.path.realpath(workspace_dir)
    for rel in (os.path.join(".agents", "goal.json"), os.path.join(".agy", "goal.json")):
        path = os.path.join(ws_real, rel)
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    return data, path
            except Exception:
                return None, path
    return None, None


def build_goal_context(
    workspace_dir: str,
    *,
    contract_path: str | None = None,
    contract: dict[str, Any] | None = None,
    immediate_task: str = "",
    artifact_dir: str | None = None,
) -> dict[str, Any]:
    """Assemble compact Project Goal -> Active Objective -> Immediate Task hierarchy from explicit artifacts."""
    ws_real = os.path.realpath(workspace_dir)
    conflicts: list[str] = []
    unknowns: list[str] = []
    sources: list[str] = []

    active_contract = contract
    if active_contract is None:
        cpath = contract_path if contract_path is not None else os.environ.get("AGY_OBJECTIVE_CONTRACT", "").strip()
        if cpath:
            loaded_c, err = load_objective_contract(cpath)
            if err:
                conflicts.append(f"Contract load error: {err}")
            elif loaded_c:
                active_contract = loaded_c
                sources.append(cpath)

    goal_data, goal_file = _load_explicit_goal_file(ws_real)
    if goal_file and goal_data is not None:
        sources.append(goal_file)

    # Bind brain artifact directory strictly via hook-supplied artifactDirectoryPath inside AGY_CLI_HOME/brain
    if artifact_dir:
        brain_root = os.path.join(config.get_cli_home(), "brain")
        art_real = validate_transcript_path(artifact_dir, brain_root)
        if art_real and os.path.isdir(art_real):
            sources.append(art_real)

    project_goal = None
    if goal_data and isinstance(goal_data.get("project_goal"), str) and goal_data["project_goal"].strip():
        project_goal = goal_data["project_goal"].strip()

    contract_pg = None
    if active_contract and isinstance(active_contract.get("project_goal"), str) and active_contract["project_goal"].strip():
        contract_pg = active_contract["project_goal"].strip()

    if project_goal and contract_pg and project_goal != contract_pg:
        conflicts.append(f"project_goal mismatch: goal_file='{project_goal}' vs contract='{contract_pg}'")
    elif not project_goal and contract_pg:
        project_goal = contract_pg

    if not project_goal:
        unknowns.append("project_goal")

    active_objective = None
    if active_contract:
        active_objective = str(
            active_contract.get("objective_summary") or active_contract.get("objective_id") or ""
        ).strip() or None
    if not active_objective:
        unknowns.append("active_objective")

    task_str = (immediate_task or "").strip() or None
    if not task_str:
        unknowns.append("immediate_task")

    rules = parse_mined_rules(ws_real)
    explicit_constraints = [r.get("text", "") for r in rules if r.get("text")]

    return {
        "workspace": ws_real,
        "hierarchy": {
            "project_goal": project_goal or "unknown",
            "active_objective": active_objective or "unknown",
            "immediate_task": task_str or "unknown",
        },
        "explicit_constraints": explicit_constraints[:10],
        "conflicts": conflicts,
        "unknowns": unknowns,
        "sources": sources,
    }
