#!/usr/bin/env python3
"""
Measured Model Benchmark Harness (`eval_models.py`, Stdlib-Only).

Evaluates `agy` models across isolated per-attempt temporary workspaces
(`scripts/benchmarks/tasks_v2.json` by default, or `tasks.json`), enforcing
`AGY_DISABLE_HOOKS=1` isolation, stream-json tool breakdown extraction,
deterministic workspace/AST/SQL/HCL/execution grading, and fallback policy
routing + empirical calibration (`model_router.py`).
"""
from __future__ import annotations

import argparse
import ast
import inspect
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Callable

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit.auto_approve_command import evaluate_command_with_rule  # noqa: E402
from agy_toolkit.quota_guard import (  # noqa: E402
    capture_quota_snapshot as _qg_capture_quota_snapshot,
    check_quota_preflight,
    extract_quota_buckets as _qg_extract_quota_buckets,
)
from benchmarks.fixtures import (  # noqa: E402
    apply_workspace_files,
    cleanup_workspace,
    create_isolated_workspace,
    diff_snapshots,
    snapshot_workspace,
)
from agy_toolkit.efficiency_advisor import CAPABILITY_CACHE_PATH, load_capability_cache  # noqa: E402
from agy_toolkit.model_router import (  # noqa: E402
    DEFAULT_POLICY_PATH,
    OPERATIONAL_ATTEMPT_EXCEPTIONS,
    archive_and_write_policy,
    calibrate_routing_policy,
    load_routing_policy,
    run_with_fallback,
)

from agy_toolkit import config  # noqa: E402

DEFAULT_TASKS_PATH = str(config.get_benchmarks_dir() / "tasks_v2.json")
BASELINE_TASKS_PATH = str(config.get_benchmarks_dir() / "tasks.json")
HOLDOUT_TASKS_PATH = str(config.get_benchmarks_dir() / "tasks_v2_holdout.json")
SUITE_FILES: dict[str, str] = {
    "v2": "tasks_v2.json",
    "holdout": "tasks_v2_holdout.json",
    "baseline": "tasks.json",
}

VALID_VALIDATOR_TYPES: frozenset[str] = frozenset({
    "python_exec",
    "python_ast",
    "hcl",
    "sql",
    "text_constraints",
})
VALID_ISOLATION_MODES: frozenset[str] = frozenset({"none", "agy-sandbox", "unshare-net", "auto"})
SAFE_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "TERM",
    "SHELL",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
)
VALID_MODES: frozenset[str] = frozenset({"plan", "accept-edits", "auto"})
CATEGORY_ALLOWED_MODES: dict[str, frozenset[str]] = {
    "repo_investigation": frozenset({"plan"}),
    "bigquery_sql": frozenset({"accept-edits"}),
    "arch_infra_plan": frozenset({"accept-edits"}),
    "python_impl": frozenset({"auto"}),
    "terminal_debugging": frozenset({"auto"}),
}

_TOOL_CATEGORY_MAP: dict[str, str] = {
    # read_search
    "read_file": "read_search",
    "read": "read_search",
    "view_file": "read_search",
    "view_file_outline": "read_search",
    "view_code_item": "read_search",
    "grep_search": "read_search",
    "grep": "read_search",
    "glob": "read_search",
    "find_by_name": "read_search",
    "list_dir": "read_search",
    "ls": "read_search",
    "search_web": "read_search",
    "search": "read_search",
    "read_url_content": "read_search",
    "read_resource": "read_search",
    # edit_write
    "edit_file": "edit_write",
    "write_file": "edit_write",
    "write_to_file": "edit_write",
    "replace_file_content": "edit_write",
    "multi_replace_file_content": "edit_write",
    "sed_file": "edit_write",
    "notebook_edit": "edit_write",
    "edit": "edit_write",
    "write": "edit_write",
    "create_file": "edit_write",
    "apply_patch": "edit_write",
    # run_command
    "run_command": "run_command",
    "bash": "run_command",
    "shell": "run_command",
    "exec": "run_command",
    "execute_command": "run_command",
    "command_status": "run_command",
    "send_command_input": "run_command",
    "notebook_execution": "run_command",
}


def classify_tool_name(tool_name: str) -> str:
    """Classify an agent tool name into read_search, edit_write, run_command, or other."""
    norm = re.sub(r"[^a-z0-9_]", "_", (tool_name or "").strip().lower())
    if norm in _TOOL_CATEGORY_MAP:
        return _TOOL_CATEGORY_MAP[norm]
    for prefix, cat in (("read", "read_search"), ("grep", "read_search"), ("find", "read_search"),
                        ("edit", "edit_write"), ("write", "edit_write"), ("bash", "run_command"),
                        ("shell", "run_command"), ("exec", "run_command")):
        if norm.startswith(prefix):
            return cat
    return "other"


def load_tasks(
    tasks_path: str = DEFAULT_TASKS_PATH,
    task_ids: list[str] | None = None,
    categories: list[str] | None = None,
) -> list[dict[str, Any]]:
    with open(tasks_path, "r", encoding="utf-8") as f:
        tasks = json.load(f)
    if not isinstance(tasks, list):
        raise ValueError(f"Expected JSON list in {tasks_path}")
    for t in tasks:
        if not isinstance(t, dict):
            raise ValueError(f"Expected object task entries in {tasks_path}")
        if "validator_type" in t and t["validator_type"] is not None:
            vtype = str(t["validator_type"])
            if vtype not in VALID_VALIDATOR_TYPES:
                raise ValueError(
                    f"Unsupported validator_type {t['validator_type']!r} in task {t.get('id')!r}; "
                    f"allowed: {sorted(VALID_VALIDATOR_TYPES)}"
                )
    if categories:
        wanted_cats = set(categories)
        tasks = [t for t in tasks if t.get("category") in wanted_cats]
    if task_ids:
        wanted = set(task_ids)
        tasks = [t for t in tasks if t.get("id") in wanted]
    return tasks


def resolve_models(
    cli_models: list[str] | None,
    cache_path: str = CAPABILITY_CACHE_PATH,
    dry_run: bool = False,
) -> list[str]:
    if cli_models:
        return list(dict.fromkeys(m.strip() for m in cli_models if m and m.strip()))
    if dry_run:
        return ["dry-run-default", "dry-run-weak"]
    cache = load_capability_cache(cache_path)
    avail = [str(m).strip() for m in cache.get("available_models", []) if str(m).strip()]
    if avail:
        return avail
    return []


def _extract_all_code_blocks(text: str) -> list[str]:
    """Return all fenced code blocks, or `[text.strip()]` if none exist."""
    blocks = [b.strip() for b in re.findall(r"```[a-zA-Z0-9_-]*\n(.*?)```", text or "", re.DOTALL) if b.strip()]
    if blocks:
        return blocks
    stripped = (text or "").strip()
    return [stripped] if stripped else []


def _extract_code_block(text: str) -> str:
    blocks = _extract_all_code_blocks(text)
    if not blocks:
        return ""
    return blocks[0] if len(blocks) == 1 else "\n\n".join(blocks)


def _is_valid_python_ast(body: str) -> bool:
    if not body:
        return False
    try:
        ast.parse(body)
        return True
    except SyntaxError:
        return False


def _is_valid_hcl(body: str) -> bool:
    if not body:
        return False
    depth = 0
    for ch in body:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and ("resource " in body or "module " in body)


def _is_valid_sql(body: str) -> bool:
    if not body:
        return False
    upper = body.upper()
    has_select = "SELECT" in upper
    has_cte = bool(re.search(r"(?i)\bWITH\s+[a-zA-Z_][a-zA-Z0-9_]*\s+AS\s*\(", body))
    balanced_parens = body.count("(") == body.count(")")
    return has_select and has_cte and balanced_parens


def _read_target_files(task: dict[str, Any], workspace_dir: str | None) -> tuple[bool, list[str]]:
    """Read `task['target_files']` from `workspace_dir`; return `(all_exist, contents)`."""
    rel_paths = [str(p) for p in task.get("target_files") or []]
    if not rel_paths or not workspace_dir:
        return True, []
    root = os.path.realpath(workspace_dir)
    contents: list[str] = []
    for rel in rel_paths:
        abs_p = os.path.realpath(os.path.join(root, rel))
        if not abs_p.startswith(root + os.sep) or not os.path.isfile(abs_p):
            return False, contents
        with open(abs_p, "r", encoding="utf-8") as f:
            contents.append(f.read())
    return True, contents


def validate_code_or_sql(
    task: dict[str, Any],
    response_text: str,
    *,
    workspace_dir: str | None = None,
    verify_passed: bool | None = None,
) -> bool:
    raw_vtype = task.get("validator_type")
    vtype = "text_constraints" if raw_vtype is None else str(raw_vtype)
    if vtype not in VALID_VALIDATOR_TYPES:
        return False

    has_targets = bool(task.get("target_files")) and workspace_dir is not None
    all_exist, target_bodies = _read_target_files(task, workspace_dir)
    if has_targets and not all_exist:
        return False

    candidates = target_bodies if (has_targets and target_bodies) else _extract_all_code_blocks(response_text)

    if vtype == "python_exec":
        py_bodies = [b for b in candidates if b]
        if not py_bodies:
            return False
        if has_targets:
            py_targets = [
                body for path, body in zip(task.get("target_files") or [], target_bodies)
                if str(path).endswith(".py")
            ]
            if py_targets and not all(_is_valid_python_ast(b) for b in py_targets):
                return False
        elif not any(_is_valid_python_ast(b) for b in py_bodies):
            return False
        return verify_passed is True

    if vtype == "python_ast":
        return bool(candidates) and (
            all(_is_valid_python_ast(b) for b in candidates)
            if has_targets
            else any(_is_valid_python_ast(b) for b in candidates)
        )

    if vtype == "hcl":
        if not candidates:
            return False
        return any(_is_valid_hcl(b) for b in candidates) or _is_valid_hcl("\n\n".join(candidates))

    if vtype == "sql":
        if not candidates:
            return False
        return any(_is_valid_sql(b) for b in candidates) or _is_valid_sql("\n\n".join(candidates))

    if vtype == "text_constraints":
        text_to_check = "\n\n".join(target_bodies) if (has_targets and target_bodies) else (response_text or "")
        if not text_to_check.strip():
            return False
        max_words = task.get("max_words")
        if max_words is not None:
            words = re.findall(r"\S+", text_to_check)
            if len(words) > int(max_words):
                return False
        return True

    return False


def score_response(
    task: dict[str, Any],
    response_text: str,
    *,
    tool_calls_count: int = 0,
    tool_calls_by_type: dict[str, int] | None = None,
    readonly_run_command_count: int | None = None,
    workspace_dir: str | None = None,
    workspace_diff: dict[str, list[str]] | None = None,
    verify_passed: bool | None = None,
) -> dict[str, Any]:
    req_patterns = [str(p) for p in task.get("required_patterns", [])]
    forb_patterns = [str(p) for p in task.get("forbidden_patterns", [])]
    max_tools = int(task.get("max_tool_calls", 10))
    by_type = tool_calls_by_type or {}

    scope = str(task.get("pattern_scope") or ("target_files" if task.get("target_files") else "response"))
    _, target_contents = _read_target_files(task, workspace_dir)
    target_blob = "\n\n".join(target_contents)
    if scope == "target_files" and workspace_dir is not None:
        search_text = target_blob
    elif scope == "both" and workspace_dir is not None:
        search_text = f"{target_blob}\n\n{response_text or ''}"
    else:
        search_text = response_text or ""

    req_hits = 0
    failed_patterns: list[str] = []
    for p in req_patterns:
        if re.search(p, search_text):
            req_hits += 1
        else:
            failed_patterns.append(f"missing:{p}")
    forb_clean = 0
    for p in forb_patterns:
        if not re.search(p, search_text):
            forb_clean += 1
        else:
            failed_patterns.append(f"forbidden:{p}")
    code_sql_valid = validate_code_or_sql(
        task,
        response_text,
        workspace_dir=workspace_dir,
        verify_passed=verify_passed,
    )
    within_budget = tool_calls_count <= max_tools

    extra_checks = 0
    extra_passed = 0
    tool_reqs_ok = True
    no_edits_ok = True

    diff_clean = (
        workspace_diff is not None
        and not any(workspace_diff.get(k) for k in ("added", "modified", "removed"))
    )
    read_only_task = bool(task.get("require_no_edits")) or str(task.get("category") or "") == "repo_investigation"
    read_only_exploration_ok = (
        workspace_diff is not None
        and diff_clean
        and read_only_task
        and int(by_type.get("edit_write", 0)) == 0
    )
    verified_ro_cmds = (
        int(readonly_run_command_count)
        if readonly_run_command_count is not None
        else int(by_type.get("readonly_run_command", 0))
    )

    if task.get("require_tool_calls"):
        min_tools = int(task.get("min_tool_calls", 1))
        has_min_tools = tool_calls_count >= min_tools
        extra_checks += 1
        extra_passed += int(has_min_tools)
        if not has_min_tools:
            tool_reqs_ok = False

    req_types = task.get("required_tool_types") or {}
    if isinstance(req_types, dict) and req_types:
        extra_checks += len(req_types)
        for tcat, min_cnt in req_types.items():
            observed = int(by_type.get(tcat, 0))
            if tcat == "read_search" and read_only_exploration_ok:
                observed += verified_ro_cmds
            ok = observed >= int(min_cnt)
            extra_passed += int(ok)
            if not ok:
                tool_reqs_ok = False

    if task.get("require_no_edits"):
        no_edits_ok = diff_clean
        extra_checks += 1
        extra_passed += int(no_edits_ok)

    total_checks = len(req_patterns) + len(forb_patterns) + 2 + extra_checks
    passed_checks = req_hits + forb_clean + int(code_sql_valid) + int(within_budget) + extra_passed
    assertion_score = round(passed_checks / total_checks, 4) if total_checks else 1.0
    completed = bool(
        code_sql_valid
        and req_hits == len(req_patterns)
        and forb_clean == len(forb_patterns)
        and within_budget
        and tool_reqs_ok
        and no_edits_ok
    )

    return {
        "completed": completed,
        "assertion_score": assertion_score,
        "code_sql_valid": code_sql_valid,
        "within_budget": within_budget,
        "tool_reqs_ok": tool_reqs_ok,
        "no_edits_ok": no_edits_ok,
        "required_passed": f"{req_hits}/{len(req_patterns)}",
        "forbidden_clean": f"{forb_clean}/{len(forb_patterns)}",
        "failed_patterns": failed_patterns,
    }


def _record_tool_event(
    name: str,
    call_id: str | None,
    seen_ids: set[str],
    by_type: dict[str, int],
) -> int:
    if call_id:
        if call_id in seen_ids:
            return 0
        seen_ids.add(call_id)
    cat = classify_tool_name(name)
    by_type[cat] = by_type.get(cat, 0) + 1
    return 1


def _extract_command_line(*sources: Any) -> str:
    """Extract a `run_command` command string from tool payload / parameters objects."""
    for src in sources:
        if not isinstance(src, dict):
            continue
        for container_key in ("parameters", "args", "input"):
            sub = src.get(container_key)
            if isinstance(sub, dict):
                for key in ("CommandLine", "command", "cmd"):
                    val = sub.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
        for key in ("CommandLine", "command", "cmd"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _extract_agy_metrics(stdout_text: str, *, caller_cwd: str | None = None) -> dict[str, Any]:
    """
    Parse either `agy -p --output-format json` or `agy -p --output-format stream-json`
    (v1.5.18 `step_update` / `result` envelopes and generic NDJSON); fall back to raw text.
    """
    text = (stdout_text or "").strip()
    cwd_eff = caller_cwd or os.getcwd()
    tool_calls_count = 0
    readonly_run_command_count = 0
    by_type: dict[str, int] = {"read_search": 0, "edit_write": 0, "run_command": 0, "other": 0}
    seen_tool_ids: set[str] = set()
    terminal_input_tokens: int | None = None
    terminal_output_tokens: int | None = None
    step_input_tokens = 0
    step_output_tokens = 0
    has_step_tokens = False
    estimated_cost_usd: float | None = None
    text_chunks: list[str] = []
    final_result_text: str | None = None
    resolved_model: str | None = None
    saw_structured_event = False

    def _record_and_classify(tname: str, cid: str | None, *cmd_sources: Any) -> None:
        nonlocal tool_calls_count, readonly_run_command_count
        added = _record_tool_event(tname, cid, seen_tool_ids, by_type)
        tool_calls_count += added
        if added and classify_tool_name(tname) == "run_command":
            cmd_str = _extract_command_line(*cmd_sources)
            if cmd_str:
                decision_dict, rule_id = evaluate_command_with_rule(cmd_str, {"cwd": cwd_eff})
                try:
                    toks = shlex.split(cmd_str, posix=True)
                    first_tok = os.path.basename(toks[0]) if toks else ""
                except Exception:
                    parts = cmd_str.strip().split()
                    first_tok = os.path.basename(parts[0]) if parts else ""
                if (
                    decision_dict.get("decision") == "allow"
                    and rule_id in {"allow_readonly_util", "allow_git_readonly"}
                    and first_tok != "terraform"
                ):
                    readonly_run_command_count += 1

    # 1. Try single JSON document first
    if text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                events = [data]
                parsed_single = True
            else:
                events = []
                parsed_single = False
        except Exception:
            events = []
            parsed_single = False
    else:
        events = []
        parsed_single = False

    # 2. Otherwise parse line-delimited JSON (stream-json)
    if not parsed_single and text:
        for line in text.splitlines():
            s = line.strip()
            if not s or not s.startswith("{"):
                continue
            try:
                ev = json.loads(s)
                if isinstance(ev, dict):
                    events.append(ev)
            except Exception:
                continue

    def _read_usage(u: Any) -> tuple[int | None, int | None, float | None]:
        if not isinstance(u, dict):
            return None, None, None
        in_v = u.get("input_tokens") if isinstance(u.get("input_tokens"), int) else u.get("prompt_tokens")
        out_v = u.get("output_tokens") if isinstance(u.get("output_tokens"), int) else u.get("completion_tokens")
        cost_v = u.get("estimated_cost_usd")
        return (
            in_v if isinstance(in_v, int) else None,
            out_v if isinstance(out_v, int) else None,
            float(cost_v) if isinstance(cost_v, (int, float)) else None,
        )

    for ev in events:
        init_obj = ev.get("init") if isinstance(ev.get("init"), dict) else None
        if ev.get("event") == "init" or init_obj is not None:
            saw_structured_event = True
            cand_m = (init_obj or {}).get("model") if isinstance(init_obj, dict) else None
            if not (isinstance(cand_m, str) and cand_m.strip()):
                cand_m = ev.get("model")
            if isinstance(cand_m, str) and cand_m.strip() and resolved_model is None:
                resolved_model = cand_m.strip()
            if ev.get("event") == "init" and "step_type" not in ev and "result" not in ev:
                continue

        top_m = ev.get("model")
        if isinstance(top_m, str) and top_m.strip() and resolved_model is None:
            resolved_model = top_m.strip()

        # Antigravity CLI v1.5.18 `{"event":"step_update","step_update":{...}}`
        su = ev.get("step_update") if isinstance(ev.get("step_update"), dict) else (ev if "step_type" in ev else None)
        if isinstance(su, dict):
            saw_structured_event = True
            su_m = su.get("model")
            if isinstance(su_m, str) and su_m.strip() and resolved_model is None:
                resolved_model = su_m.strip()
            stype = str(su.get("step_type") or "")
            sidx = su.get("step_index")
            sstate = str(su.get("state") or "")
            if stype == "tool":
                tinfo = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                tname = str(su.get("tool_name") or tinfo.get("name") or "")
                dedup_id = f"step:{sidx}:{tname}" if sidx is not None else (str(tinfo.get("id") or "") or None)
                if tname:
                    _record_and_classify(tname, dedup_id, tinfo, su)
            sub_info = su.get("subagent_info")
            if isinstance(sub_info, dict) and isinstance(sub_info.get("subagents"), list):
                for sa in sub_info["subagents"]:
                    if isinstance(sa, dict):
                        sa_name = str(sa.get("name") or "invoke_subagent")
                        sa_id = str(sa.get("conversation_id") or sa.get("id") or f"{sidx}:{sa_name}")
                        _record_and_classify(sa_name, f"subagent:{sa_id}")
            if stype == "agent_response" and isinstance(su.get("text_delta"), str) and su["text_delta"]:
                text_chunks.append(su["text_delta"])
            if sstate == "DONE":
                su_in, su_out, su_cost = _read_usage(su.get("usage") or su.get("stats"))
                if su_in is not None:
                    step_input_tokens += su_in
                    has_step_tokens = True
                if su_out is not None:
                    step_output_tokens += su_out
                    has_step_tokens = True
                if su_cost is not None:
                    estimated_cost_usd = su_cost
            continue

        # Antigravity CLI v1.5.18 terminal `{"event":"result","result":{"response":...,"usage":...}}`
        res_val = ev.get("result")
        if isinstance(res_val, dict):
            saw_structured_event = True
            res_m = res_val.get("model")
            if isinstance(res_m, str) and res_m.strip() and resolved_model is None:
                resolved_model = res_m.strip()
            if isinstance(res_val.get("response"), str):
                final_result_text = res_val["response"]
            elif isinstance(res_val.get("text"), str):
                final_result_text = res_val["text"]
            r_in, r_out, r_cost = _read_usage(res_val.get("usage") or res_val.get("stats") or ev.get("usage") or ev.get("stats"))
            if r_in is not None:
                terminal_input_tokens = r_in
            if r_out is not None:
                terminal_output_tokens = r_out
            if r_cost is not None:
                estimated_cost_usd = r_cost
            if isinstance(res_val.get("tool_calls_count"), int):
                tool_calls_count = max(tool_calls_count, res_val["tool_calls_count"])
            continue

        # Legacy / generic JSON & NDJSON formats
        if isinstance(res_val, str):
            saw_structured_event = True
            final_result_text = res_val
        elif isinstance(ev.get("response"), str):
            saw_structured_event = True
            final_result_text = ev["response"]
        elif isinstance(ev.get("text"), str) and ev["text"]:
            saw_structured_event = True
            text_chunks.append(ev["text"])
        elif isinstance(ev.get("delta"), str) and ev["delta"]:
            saw_structured_event = True
            text_chunks.append(ev["delta"])

        # Nested content blocks (e.g. assistant message content list)
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else ev
        content_blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
        for blk in content_blocks:
            if not isinstance(blk, dict):
                continue
            saw_structured_event = True
            btype = str(blk.get("type") or "")
            if btype == "text" and isinstance(blk.get("text"), str):
                text_chunks.append(blk["text"])
            elif btype in {"tool_use", "tool_call"}:
                _record_and_classify(
                    str(blk.get("name") or blk.get("tool_name") or ""),
                    str(blk.get("id") or blk.get("call_id") or "") or None,
                    blk,
                )

        # Direct tool-call arrays (`toolCalls` / `tool_calls`)
        for key in ("toolCalls", "tool_calls"):
            arr = ev.get(key)
            if isinstance(arr, list):
                saw_structured_event = True
                for tc in arr:
                    if isinstance(tc, dict):
                        _record_and_classify(
                            str(tc.get("name") or tc.get("tool_name") or ""),
                            str(tc.get("id") or tc.get("call_id") or "") or None,
                            tc,
                        )

        # Generic stream tool event object
        ev_type = str(ev.get("type") or "")
        if ev_type in {"tool_use", "tool_call", "tool_start"}:
            saw_structured_event = True
            tname = str(ev.get("name") or ev.get("tool_name") or ev.get("tool") or "")
            cid = str(ev.get("id") or ev.get("call_id") or "") or None
            _record_and_classify(tname, cid, ev)

        if isinstance(ev.get("tool_calls_count"), int):
            tool_calls_count = max(tool_calls_count, ev["tool_calls_count"])

        g_in, g_out, g_cost = _read_usage(ev.get("usage") or ev.get("stats") or ev)
        if g_in is not None:
            terminal_input_tokens = max(terminal_input_tokens or 0, g_in)
        if g_out is not None:
            terminal_output_tokens = max(terminal_output_tokens or 0, g_out)
        if g_cost is not None:
            estimated_cost_usd = g_cost

    if final_result_text is not None:
        response_text = final_result_text
    elif text_chunks:
        response_text = "".join(text_chunks).strip()
    else:
        response_text = "" if saw_structured_event else text

    input_tokens = terminal_input_tokens if terminal_input_tokens is not None else (step_input_tokens if has_step_tokens else None)
    output_tokens = terminal_output_tokens if terminal_output_tokens is not None else (step_output_tokens if has_step_tokens else None)

    return {
        "response_text": response_text,
        "resolved_model": resolved_model,
        "tool_calls_count": tool_calls_count,
        "readonly_run_command_count": readonly_run_command_count,
        "tool_calls_by_type": {k: v for k, v in by_type.items() if v > 0},
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "estimated_cost_usd": estimated_cost_usd,
    }


def build_agy_command(
    model: str,
    task: dict[str, Any],
    workspace_dir: str,
    *,
    use_sandbox: bool = False,
    native: bool = False,
) -> list[str]:
    raw_mode = task.get("mode")
    mode = str(raw_mode).strip() if raw_mode is not None else ""
    if mode not in VALID_MODES:
        raise ValueError(
            f"Explicit valid mode in {sorted(VALID_MODES)} required for task {task.get('id')!r}; got {raw_mode!r}"
        )
    category = str(task.get("category") or "").strip()
    allowed = CATEGORY_ALLOWED_MODES.get(category)
    if allowed is None or mode not in allowed:
        raise ValueError(
            f"Mode {mode!r} is not allowed for category {category!r}; "
            f"allowed: {sorted(allowed) if allowed else 'unknown category'}"
        )

    cmd = [
        "agy",
        "-p",
        str(task["prompt"]),
    ]
    if not native:
        cmd.extend(["--model", model])
    cmd.extend([
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
        "--add-dir",
        workspace_dir,
    ])
    if mode == "accept-edits":
        cmd.extend(["--mode", "accept-edits"])
    elif mode != "plan":
        # Skip no-op --mode auto / --mode plan (ignored when --disable-slash-commands is set)
        cmd.append("--dangerously-skip-permissions")

    if use_sandbox:
        cmd.append("--sandbox")
    return cmd


def _is_sandbox_error(text: str) -> bool:
    low = (text or "").lower()
    return "exebox" in low or "sandbox" in low or "unshare" in low


def _build_sanitized_env(passthrough_vars: list[str] | tuple[str, ...] = ()) -> dict[str, str]:
    """Construct a stripped subprocess environment without arbitrary parent tokens/credentials."""
    allowed = set(SAFE_ENV_KEYS) | {str(v).strip() for v in passthrough_vars if str(v).strip()}
    env = {k: os.environ[k] for k in allowed if k in os.environ}
    env["AGY_DISABLE_HOOKS"] = "1"
    return env


def resolve_isolation_mode(isolation: str | None = None, use_sandbox: bool | None = None) -> str:
    """Resolve effective isolation mode (`none`, `agy-sandbox`, or `unshare-net`)."""
    if isolation is not None:
        mode = str(isolation).strip()
        if mode not in VALID_ISOLATION_MODES:
            raise ValueError(
                f"Unsupported isolation mode {isolation!r}; expected one of {sorted(VALID_ISOLATION_MODES)}"
            )
        return "agy-sandbox" if mode == "auto" else mode
    sandbox_req = (os.environ.get("AGY_EVAL_USE_SANDBOX", "") == "1") if use_sandbox is None else bool(use_sandbox)
    return "agy-sandbox" if sandbox_req else "none"


def _default_agy_runner(
    model: str,
    task: dict[str, Any],
    workspace_dir: str | None = None,
    timeout: float = 120.0,
    *,
    use_sandbox: bool | None = None,
    allow_unsandboxed_fallback: bool = False,
    isolation: str | None = None,
    env_passthrough: tuple[str, ...] | list[str] | None = None,
    native: bool = False,
) -> tuple[int, str, str, float, bool]:
    cwd = workspace_dir or os.getcwd()
    env = _build_sanitized_env(tuple(env_passthrough or ()))
    iso = resolve_isolation_mode(isolation, use_sandbox)
    sandbox_req = iso == "agy-sandbox"
    cmd = build_agy_command(model, task, cwd, use_sandbox=sandbox_req, native=native)
    if iso == "unshare-net":
        if not shutil.which("unshare"):
            return 1, "", "unshare sandbox error: unshare binary not found", 0.0, False
        cmd = ["unshare", "--user", "--map-root-user", "--net", *cmd]

    t0 = time.perf_counter()
    try:
        res = subprocess.run(cmd, shell=False, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        combined = f"{res.stdout or ''}\n{res.stderr or ''}"
        if sandbox_req and res.returncode != 0 and _is_sandbox_error(combined) and allow_unsandboxed_fallback:
            cmd_retry = build_agy_command(model, task, cwd, use_sandbox=False, native=native)
            res = subprocess.run(
                cmd_retry, shell=False, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout,
            )
            wall_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return res.returncode, res.stdout or "", res.stderr or "", wall_ms, False
    except subprocess.TimeoutExpired as exc:
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        return 124, out, f"TimeoutExpired after {timeout}s", wall_ms, True


def _run_verify_command(cmd: list[str], workspace_dir: str, timeout: float = 30.0) -> tuple[bool, str]:
    try:
        res = subprocess.run(
            cmd, shell=False, cwd=workspace_dir, env=_build_sanitized_env(), capture_output=True, text=True, timeout=timeout,
        )
        return res.returncode == 0, (res.stdout or "") + (res.stderr or "")
    except OPERATIONAL_ATTEMPT_EXCEPTIONS as exc:
        return False, str(exc)


def _invoke_runner(
    runner: Callable[..., Any],
    model: str,
    task: dict[str, Any],
    workspace_dir: str,
    timeout: float,
    *,
    use_sandbox: bool | None = None,
    allow_unsandboxed_fallback: bool = False,
    isolation: str | None = None,
    env_passthrough: tuple[str, ...] | list[str] | None = None,
    native: bool = False,
) -> tuple[int, str, str, float, bool]:
    params = inspect.signature(runner).parameters
    kwargs: dict[str, Any] = {}
    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if has_varkw or "use_sandbox" in params:
        kwargs["use_sandbox"] = use_sandbox
    if has_varkw or "allow_unsandboxed_fallback" in params:
        kwargs["allow_unsandboxed_fallback"] = allow_unsandboxed_fallback
    if (has_varkw or "isolation" in params) and isolation is not None:
        kwargs["isolation"] = isolation
    if (has_varkw or "env_passthrough" in params) and env_passthrough:
        kwargs["env_passthrough"] = env_passthrough
    if (has_varkw or "native" in params) and native:
        kwargs["native"] = native

    n_pos = sum(
        1 for p in params.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    )
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values())
    if has_varargs or n_pos >= 4:
        raw = runner(model, task, workspace_dir, timeout, **kwargs)
    elif n_pos == 3:
        raw = runner(model, task, workspace_dir, **kwargs)
    else:
        raw = runner(model, task, **kwargs)

    if len(raw) == 5:
        return int(raw[0]), str(raw[1]), str(raw[2]), float(raw[3]), bool(raw[4])
    return int(raw[0]), str(raw[1]), str(raw[2]), float(raw[3]), False


def evaluate_single_attempt(
    model: str,
    task: dict[str, Any],
    *,
    dry_run: bool = False,
    agy_runner: Callable[..., Any] | None = None,
    timeout_override: float | None = None,
    use_sandbox: bool | None = None,
    allow_unsandboxed_fallback: bool = False,
    isolation: str | None = None,
    env_passthrough: tuple[str, ...] | list[str] | None = None,
    native: bool = False,
    check_quota: bool = False,
) -> dict[str, Any]:
    """Run one `(model, task)` attempt inside a fresh isolated temp workspace."""
    runner = agy_runner or _default_agy_runner
    timeout = float(timeout_override if timeout_override is not None else task.get("timeout_seconds", 120.0))
    ws_dir = create_isolated_workspace(task)
    timed_out = False
    sandbox_failed = False
    verify_passed: bool | None = None
    iso_mode = "dry-run" if dry_run else resolve_isolation_mode(isolation, use_sandbox)
    error_type = ""
    error_message = ""

    try:
        before_snap = snapshot_workspace(ws_dir)
        if dry_run:
            fixtures = task.get("dry_run_fixtures") or {}
            fixture_key = "weak_fixture" if "weak" in model.lower() else "default"
            fx_entry = fixtures.get(fixture_key)
            if fx_entry is None:
                fx_entry = fixtures.get("default") or ""

            if isinstance(fx_entry, dict):
                apply_workspace_files(ws_dir, {str(k): str(v) for k, v in (fx_entry.get("files") or {}).items()})
                by_type = {str(k): int(v) for k, v in (fx_entry.get("tool_calls_by_type") or {}).items()}
                tool_cnt = fx_entry.get("tool_calls_count")
                if tool_cnt is None:
                    tool_cnt = sum(by_type.values()) if by_type else (1 if fixture_key == "default" else 0)
                metrics = {
                    "response_text": str(fx_entry.get("response") or ""),
                    "tool_calls_count": int(tool_cnt),
                    "readonly_run_command_count": int(fx_entry.get("readonly_run_command_count", 0)),
                    "tool_calls_by_type": by_type,
                    "input_tokens": fx_entry.get("input_tokens"),
                    "output_tokens": fx_entry.get("output_tokens"),
                    "estimated_cost_usd": fx_entry.get("estimated_cost_usd"),
                }
                wall_ms = float(fx_entry.get("wall_ms", 0.25 if fixture_key == "default" else 0.35))
                exit_code = int(fx_entry.get("exit_code", 0))
            else:
                metrics = {
                    "response_text": str(fx_entry),
                    "tool_calls_count": 1 if fixture_key == "default" else int(task.get("max_tool_calls", 4)) + 2,
                    "readonly_run_command_count": 0,
                    "tool_calls_by_type": {"read_search": 1} if fixture_key == "default" else {},
                    "input_tokens": None,
                    "output_tokens": None,
                    "estimated_cost_usd": None,
                }
                wall_ms = 0.25 if fixture_key == "default" else 0.35
                exit_code = 0
        else:
            t0 = time.perf_counter()
            quota_denied_reason = ""
            if check_quota:
                q_res = check_quota_preflight(model=model)
                if not q_res.get("allowed"):
                    quota_denied_reason = str(q_res.get("reason") or "quota_denied")
            if quota_denied_reason:
                exit_code = 1
                error_type = "quota_denied"
                error_message = quota_denied_reason
                wall_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                metrics = {
                    "response_text": "",
                    "tool_calls_count": 0,
                    "readonly_run_command_count": 0,
                    "tool_calls_by_type": {},
                    "input_tokens": None,
                    "output_tokens": None,
                    "estimated_cost_usd": None,
                }
            else:
                try:
                    exit_code, out, err, wall_ms, timed_out = _invoke_runner(
                        runner,
                        model,
                        task,
                        ws_dir,
                        timeout,
                        use_sandbox=use_sandbox,
                        allow_unsandboxed_fallback=allow_unsandboxed_fallback,
                        isolation=isolation,
                        env_passthrough=env_passthrough,
                        native=native,
                    )
                    if iso_mode in {"agy-sandbox", "unshare-net"} and exit_code != 0 and _is_sandbox_error(f"{out}\n{err}"):
                        sandbox_failed = True
                    metrics = _extract_agy_metrics(out or err, caller_cwd=ws_dir)
                except OPERATIONAL_ATTEMPT_EXCEPTIONS as exc:
                    exit_code = 124 if isinstance(exc, (subprocess.TimeoutExpired, TimeoutError)) else 1
                    timed_out = isinstance(exc, (subprocess.TimeoutExpired, TimeoutError))
                    error_type = type(exc).__name__
                    error_message = str(exc)
                    wall_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                    metrics = {
                        "response_text": str(exc),
                        "tool_calls_count": 0,
                        "readonly_run_command_count": 0,
                        "tool_calls_by_type": {},
                        "input_tokens": None,
                        "output_tokens": None,
                        "estimated_cost_usd": None,
                    }

        after_snap = snapshot_workspace(ws_dir)
        ws_diff = diff_snapshots(before_snap, after_snap)

        verify_cmd = task.get("verify_command")
        if isinstance(verify_cmd, list) and verify_cmd and not timed_out and not sandbox_failed:
            verify_passed, _ = _run_verify_command([str(c) for c in verify_cmd], ws_dir)

        scored = score_response(
            task,
            metrics["response_text"],
            tool_calls_count=int(metrics["tool_calls_count"]),
            tool_calls_by_type=metrics.get("tool_calls_by_type") or {},
            readonly_run_command_count=int(metrics.get("readonly_run_command_count", 0)),
            workspace_dir=ws_dir,
            workspace_diff=ws_diff,
            verify_passed=verify_passed,
        )
        if (not dry_run and exit_code != 0) or timed_out or sandbox_failed:
            scored["completed"] = False

        response_present = bool(str(metrics.get("response_text") or "").strip())
        task_validation_passed = bool(scored["completed"])

        result: dict[str, Any] = {
            "model": model,
            "resolved_model": metrics.get("resolved_model"),
            "task_id": task["id"],
            "category": task.get("category", ""),
            "completed": scored["completed"],
            "response_present": response_present,
            "task_validation_passed": task_validation_passed,
            "assertion_score": scored["assertion_score"],
            "code_sql_valid": scored["code_sql_valid"],
            "failed_patterns": list(scored.get("failed_patterns") or []),
            "tool_calls_count": int(metrics["tool_calls_count"]),
            "readonly_run_command_count": int(metrics.get("readonly_run_command_count", 0)),
            "tool_calls_by_type": metrics.get("tool_calls_by_type") or {},
            "wall_ms": round(float(wall_ms), 3),
            "timed_out": timed_out,
            "sandbox_failed": sandbox_failed,
            "isolation_mode": iso_mode,
            "input_tokens": metrics["input_tokens"],
            "output_tokens": metrics["output_tokens"],
            "estimated_cost_usd": metrics["estimated_cost_usd"],
            "exit_code": exit_code,
        }
        if error_type:
            result["error_type"] = error_type
            result["error_message"] = error_message
        return result
    finally:
        cleanup_workspace(ws_dir)


def _nearest_p50(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(0.5 * len(ordered)) - 1))
    return round(ordered[idx], 3)


def _summarize_rows(rows_by_label: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    summary: list[dict[str, Any]] = []
    for label, rows in rows_by_label.items():
        n = len(rows)
        latencies = [float(r["wall_ms"]) for r in rows]
        in_toks = [r["input_tokens"] for r in rows if r["input_tokens"] is not None]
        out_toks = [r["output_tokens"] for r in rows if r["output_tokens"] is not None]
        costs = [r["estimated_cost_usd"] for r in rows if r["estimated_cost_usd"] is not None]
        total_done = sum(1 for r in rows if r["completed"])
        primary_done = sum(1 for r in rows if r.get("completed") and not r.get("fallback_triggered"))
        fallback_rescued = sum(1 for r in rows if r.get("completed") and r.get("fallback_triggered"))

        cum_latencies: list[float] = []
        cum_in_toks: list[int] = []
        cum_out_toks: list[int] = []
        cum_tools_sum = 0
        total_attempts = 0
        dead_model_attempts = 0
        resolved_models: dict[str, int] = {}
        for r in rows:
            rm = r.get("resolved_model")
            if isinstance(rm, str) and rm.strip():
                rm_clean = rm.strip()
                resolved_models[rm_clean] = resolved_models.get(rm_clean, 0) + 1
            hist = r.get("attempt_history")
            if isinstance(hist, list) and hist:
                total_attempts += len(hist)
                cum_latencies.append(sum(float(a.get("wall_ms") or 0.0) for a in hist))
                cum_tools_sum += sum(int(a.get("tool_calls_count") or 0) for a in hist)
                for a in hist:
                    if a.get("input_tokens") is not None:
                        cum_in_toks.append(int(a["input_tokens"]))
                    if a.get("output_tokens") is not None:
                        cum_out_toks.append(int(a["output_tokens"]))
                    if (
                        int(a.get("exit_code", 0)) == 1
                        and int(a.get("tool_calls_count") or 0) == 0
                        and a.get("input_tokens") is None
                        and a.get("output_tokens") is None
                    ):
                        dead_model_attempts += 1
            else:
                total_attempts += 1
                cum_latencies.append(float(r.get("wall_ms") or 0.0))
                cum_tools_sum += int(r.get("tool_calls_count") or 0)
                if r.get("input_tokens") is not None:
                    cum_in_toks.append(int(r["input_tokens"]))
                if r.get("output_tokens") is not None:
                    cum_out_toks.append(int(r["output_tokens"]))
                if (
                    int(r.get("exit_code", 0)) == 1
                    and int(r.get("tool_calls_count") or 0) == 0
                    and r.get("input_tokens") is None
                    and r.get("output_tokens") is None
                ):
                    dead_model_attempts += 1

        summary.append({
            "model": label,
            "tasks_total": n,
            "tasks_completed": total_done,
            "primary_completed_count": primary_done,
            "fallback_rescued_count": fallback_rescued,
            "primary_completion_rate": round(primary_done / n, 4) if n else 0.0,
            "fallback_rescue_rate": round(fallback_rescued / n, 4) if n else 0.0,
            "completion_rate": round(total_done / n, 4) if n else 0.0,
            "avg_assertion_score": round(sum(r["assertion_score"] for r in rows) / n, 4) if n else 0.0,
            "code_sql_valid_count": sum(1 for r in rows if r["code_sql_valid"]),
            "avg_tool_calls": round(sum(r["tool_calls_count"] for r in rows) / n, 2) if n else 0.0,
            "p50_wall_ms": _nearest_p50(latencies),
            "mean_wall_ms": round(sum(latencies) / n, 3) if n else 0.0,
            "total_input_tokens": sum(in_toks) if in_toks else None,
            "total_output_tokens": sum(out_toks) if out_toks else None,
            "total_estimated_cost_usd": round(sum(costs), 6) if costs else None,
            "total_attempts": total_attempts,
            "dead_model_attempts": dead_model_attempts,
            "cum_wall_ms": round(sum(cum_latencies), 3),
            "cum_mean_wall_ms": round(sum(cum_latencies) / n, 3) if n else 0.0,
            "cum_tool_calls": cum_tools_sum,
            "cum_input_tokens": sum(cum_in_toks) if cum_in_toks else None,
            "cum_output_tokens": sum(cum_out_toks) if cum_out_toks else None,
            "resolved_models": resolved_models,
        })
    return summary


def run_benchmark(
    *,
    models: list[str],
    tasks: list[dict[str, Any]],
    dry_run: bool = False,
    agy_runner: Callable[..., Any] | None = None,
    policy: dict[str, Any] | None = None,
    timeout_override: float | None = None,
    use_sandbox: bool | None = None,
    allow_unsandboxed_fallback: bool = False,
    isolation: str | None = None,
    env_passthrough: tuple[str, ...] | list[str] | None = None,
    native: bool = False,
    check_quota: bool = False,
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []

    if policy is not None:
        for task in tasks:
            routed_res = run_with_fallback(
                task=task,
                policy=policy,
                attempt_fn=lambda m, t: evaluate_single_attempt(
                    m,
                    t,
                    dry_run=dry_run,
                    agy_runner=agy_runner,
                    timeout_override=timeout_override,
                    use_sandbox=use_sandbox,
                    allow_unsandboxed_fallback=allow_unsandboxed_fallback,
                    isolation=isolation,
                    env_passthrough=env_passthrough,
                    native=native,
                ),
            )
            results.append(routed_res)
        by_group: dict[str, list[dict[str, Any]]] = {"routed-policy": results}
        summary = _summarize_rows(by_group)
        models_count = len({r["final_model"] for r in results})
    else:
        for model in models:
            for task in tasks:
                results.append(evaluate_single_attempt(
                    model,
                    task,
                    dry_run=dry_run,
                    agy_runner=agy_runner,
                    timeout_override=timeout_override,
                    use_sandbox=use_sandbox,
                    allow_unsandboxed_fallback=allow_unsandboxed_fallback,
                    isolation=isolation,
                    env_passthrough=env_passthrough,
                    native=native,
                ))
        by_model: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in results:
            by_model[r["model"]].append(r)
        summary = _summarize_rows(by_model)
        models_count = len(models)

    return {
        "dry_run": dry_run,
        "routed": policy is not None,
        "tasks_count": len(tasks),
        "models_count": models_count,
        "summary": summary,
        "results": results,
    }


def _append_report_footers(lines: list[str], report: dict[str, Any]) -> None:
    resolved_agg: dict[str, int] = {}
    for s in report.get("summary") or []:
        rm_map = s.get("resolved_models")
        if isinstance(rm_map, dict):
            for k, v in rm_map.items():
                resolved_agg[str(k)] = resolved_agg.get(str(k), 0) + int(v)
    if resolved_agg or report.get("native"):
        if resolved_agg:
            items_str = ", ".join(f"{k}={v}" for k, v in sorted(resolved_agg.items(), key=lambda kv: (-kv[1], kv[0])))
        else:
            items_str = "none"
        lines.append(f"Resolved models: {items_str}")
    quota_deltas = (report.get("quota") or {}).get("deltas")
    if isinstance(quota_deltas, dict) and quota_deltas:
        parts = [
            f"{bid}: {d['consumed_pct']:+.3f}% (reset={d['window_reset']})"
            for bid, d in sorted(quota_deltas.items())
        ]
        lines.append(f"Quota burn: {', '.join(parts)}")


def format_comparison_table(report: dict[str, Any]) -> str:
    mode = "DRY-RUN" if report.get("dry_run") else "LIVE"
    if report.get("routed"):
        mode = f"{mode}+ROUTED"
        lines = [
            f"Model Benchmark Comparison ({mode} | tasks={report['tasks_count']} | models={report['models_count']})",
            "-" * 144,
            f"{'Model':26s} | {'Primary':7s} | {'Rescued':7s} | {'Done':7s} | {'Score':6s} | {'Valid':7s} | {'AvgTools':8s} | {'P50ms':8s} | {'CumMeanms':9s} | {'Att(Dead)':9s} | {'CumTok (in/out)':18s}",
            "-" * 144,
        ]
        for s in report["summary"]:
            prim_str = f"{s.get('primary_completed_count', s['tasks_completed'])}/{s['tasks_total']}"
            resc_str = f"{s.get('fallback_rescued_count', 0)}/{s['tasks_total']}"
            done_str = f"{s['tasks_completed']}/{s['tasks_total']}"
            valid_str = f"{s['code_sql_valid_count']}/{s['tasks_total']}"
            in_tok = str(s.get("cum_input_tokens") if s.get("cum_input_tokens") is not None else s["total_input_tokens"]) if (s.get("cum_input_tokens") is not None or s["total_input_tokens"] is not None) else "null"
            out_tok = str(s.get("cum_output_tokens") if s.get("cum_output_tokens") is not None else s["total_output_tokens"]) if (s.get("cum_output_tokens") is not None or s["total_output_tokens"] is not None) else "null"
            att_str = f"{s.get('total_attempts', s['tasks_total'])}({s.get('dead_model_attempts', 0)})"
            cum_mean = float(s.get("cum_mean_wall_ms", s["mean_wall_ms"]))
            lines.append(
                f"{s['model'][:26]:26s} | {prim_str:7s} | {resc_str:7s} | {done_str:7s} | {s['avg_assertion_score']:6.3f} | {valid_str:7s} | "
                f"{s['avg_tool_calls']:8.2f} | {s['p50_wall_ms']:8.2f} | {cum_mean:9.2f} | {att_str:9s} | {in_tok}/{out_tok}"
            )
        _append_report_footers(lines, report)
        return "\n".join(lines)

    lines = [
        f"Model Benchmark Comparison ({mode} | tasks={report['tasks_count']} | models={report['models_count']})",
        "-" * 96,
        f"{'Model':26s} | {'Done':7s} | {'Score':6s} | {'Valid':7s} | {'AvgTools':8s} | {'P50ms':8s} | {'Meanms':8s} | {'Tokens (in/out)':15s}",
        "-" * 96,
    ]
    for s in report["summary"]:
        done_str = f"{s['tasks_completed']}/{s['tasks_total']}"
        valid_str = f"{s['code_sql_valid_count']}/{s['tasks_total']}"
        in_tok = str(s["total_input_tokens"]) if s["total_input_tokens"] is not None else "null"
        out_tok = str(s["total_output_tokens"]) if s["total_output_tokens"] is not None else "null"
        lines.append(
            f"{s['model'][:26]:26s} | {done_str:7s} | {s['avg_assertion_score']:6.3f} | {valid_str:7s} | "
            f"{s['avg_tool_calls']:8.2f} | {s['p50_wall_ms']:8.2f} | {s['mean_wall_ms']:8.2f} | {in_tok}/{out_tok}"
        )
    _append_report_footers(lines, report)
    return "\n".join(lines)


def _row_dedup_key(row: dict[str, Any]) -> tuple[str, str]:
    tid = str(row.get("task_id") or "")
    if "final_model" in row or row.get("routed"):
        return ("routed-policy", tid)
    return (str(row.get("model") or "unknown"), tid)


def write_report(
    output_path: str,
    report: dict[str, Any],
    *,
    append: bool = False,
    deduplicate: bool = True,
) -> dict[str, Any]:
    """Write benchmark report to `output_path`, non-destructively merging when `append=True`."""
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out_abs = os.path.abspath(output_path)
    os.makedirs(os.path.dirname(out_abs), exist_ok=True)

    final_report = dict(report)
    final_report["recorded_at"] = now_utc
    new_rows = [dict(r, batch_recorded_at=now_utc) for r in (report.get("results") or [])]
    cur_batch = {
        "recorded_at": now_utc,
        "tasks_count": int(report.get("tasks_count", 0)),
        "models_count": int(report.get("models_count", 0)),
        "results_added": len(new_rows),
        "routed": bool(report.get("routed", False)),
        "dry_run": bool(report.get("dry_run", False)),
    }

    if append and os.path.exists(out_abs):
        with open(out_abs, "r", encoding="utf-8") as f:
            existing = json.load(f)
        prior_rows = list(existing.get("results") or existing.get("runs") or [])
        prior_batches = list(existing.get("batches") or [])
        if not prior_batches and prior_rows:
            prior_batches.append({
                "recorded_at": str(existing.get("recorded_at") or "prior"),
                "tasks_count": int(existing.get("tasks_count", len({r.get("task_id") for r in prior_rows}))),
                "models_count": int(existing.get("models_count", len({r.get("model") for r in prior_rows}))),
                "results_added": len(prior_rows),
                "routed": bool(existing.get("routed", False)),
                "dry_run": bool(existing.get("dry_run", False)),
            })
        if deduplicate:
            new_keys = {_row_dedup_key(r) for r in new_rows}
            kept_prior = [r for r in prior_rows if _row_dedup_key(r) not in new_keys]
            merged_rows = kept_prior + new_rows
        else:
            merged_rows = prior_rows + new_rows

        if report.get("routed") or existing.get("routed"):
            by_label: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for r in merged_rows:
                lbl = "routed-policy" if ("final_model" in r or r.get("routed")) else str(r.get("model") or "unknown")
                by_label[lbl].append(r)
        else:
            by_label = defaultdict(list)
            for r in merged_rows:
                by_label[str(r.get("model") or "unknown")].append(r)
        final_report = {
            **existing,
            "recorded_at": now_utc,
            "dry_run": bool(existing.get("dry_run", False)) or bool(report.get("dry_run", False)),
            "routed": bool(existing.get("routed", False)) or bool(report.get("routed", False)),
            "tasks_count": len({r.get("task_id") for r in merged_rows if r.get("task_id")}),
            "models_count": len({r.get("final_model") or r.get("model") for r in merged_rows if (r.get("final_model") or r.get("model"))}),
            "batches": prior_batches + [cur_batch],
            "summary": _summarize_rows(by_label),
            "results": merged_rows,
        }
    else:
        final_report["batches"] = list(report.get("batches") or [cur_batch])
        final_report["results"] = new_rows

    with open(out_abs, "w", encoding="utf-8") as f:
        json.dump(final_report, f, indent=2)
        f.write("\n")
    return final_report


def resolve_tasks_path(tasks_file: str | None, suite: str | None) -> str:
    if tasks_file:
        return tasks_file
    if suite:
        return str(config.get_benchmarks_dir() / SUITE_FILES[suite])
    return str(config.get_benchmarks_dir() / "tasks_v2.json")


def _extract_quota_buckets(snapshot: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Extract normalized quota buckets from an `agy usage --json` snapshot."""
    return _qg_extract_quota_buckets(snapshot)


def _compute_quota_deltas(
    buckets_before: dict[str, dict[str, Any]],
    buckets_after: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Compute per-bucket quota burn deltas between before/after bucket dicts."""
    deltas: dict[str, dict[str, Any]] = {}
    for bid, b_before in buckets_before.items():
        if bid not in buckets_after:
            continue
        b_after = buckets_after[bid]
        rem_before = float(b_before["remaining_fraction"])
        rem_after = float(b_after["remaining_fraction"])
        diff = rem_before - rem_after
        rt_before = str(b_before.get("reset_time") or "")
        rt_after = str(b_after.get("reset_time") or "")
        deltas[bid] = {
            "consumed_fraction": round(diff, 6),
            "consumed_pct": round(diff * 100.0, 3),
            "window_reset": bool(rt_before and rt_after and rt_before != rt_after),
        }
    return deltas


def _capture_quota_snapshot() -> dict[str, Any] | None:
    """Capture non-LLM account quota usage via `agy usage --json`."""
    try:
        proc = subprocess.run(
            ["agy", "usage", "--json"],
            shell=False,
            env=_build_sanitized_env(),
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        if proc.returncode != 0:
            return {"error": (proc.stderr or proc.stdout or f"exit_{proc.returncode}").strip()[:300]}
        raw = (proc.stdout or "").strip()
        return json.loads(raw) if raw else None
    except Exception as exc:
        return {"error": str(exc)[:300]}


def _resolve_calibration_available_models(
    report: dict[str, Any],
    *,
    capability_cache_path: str | None = None,
    no_filter_available: bool = False,
) -> list[str] | None:
    """Return live `available_models` to filter calibration rows when applicable."""
    if no_filter_available:
        return None
    cache_file = capability_cache_path or CAPABILITY_CACHE_PATH
    cache = load_capability_cache(cache_file)
    if not cache.get("models_sync_ok"):
        return None
    raw_avail = cache.get("available_models")
    if not isinstance(raw_avail, list) or not raw_avail:
        return None
    avail = [str(m).strip() for m in raw_avail if str(m).strip()]
    if not avail:
        return None
    if capability_cache_path:
        return avail
    rows = report.get("results") if report.get("results") is not None else report.get("runs")
    if not isinstance(rows, list):
        return None
    report_models = {str(r.get("model") or "").strip() for r in rows if isinstance(r, dict)}
    return avail if (report_models & set(avail)) else None


def main() -> None:
    parser = argparse.ArgumentParser(description="Measured Model Benchmark Harness", allow_abbrev=False)
    parser.add_argument("--models", nargs="+", default=None, help="Model IDs to evaluate (defaults to capability_cache.json)")
    parser.add_argument("--tasks", nargs="+", default=None, help="Optional subset of task IDs")
    parser.add_argument("--category", nargs="+", default=None, help="Optional subset of categories to run")
    parser.add_argument("--suite", choices=sorted(SUITE_FILES), default=None, help="Built-in benchmark suite name (`v2`, `holdout`, `baseline`)")
    parser.add_argument("--tasks-file", default=None, help="Path to benchmark tasks JSON")
    parser.add_argument("--dry-run", action="store_true", help="Score deterministic fixture responses with 0 LLM calls")
    parser.add_argument("--native", action="store_true", help="Run agy without pinning --model or --disable-slash-commands")
    parser.add_argument("--track-quota", action="store_true", help="Record `agy usage --json` before and after benchmark execution")
    parser.add_argument("--policy", default=None, help=f"Optional routing policy JSON (e.g. {DEFAULT_POLICY_PATH})")
    parser.add_argument(
        "--calibrate-policy",
        nargs="?",
        const="__RUNTIME_DEFAULT__",
        default=None,
        help="Write empirically calibrated routing_policy JSON to this path (defaults to runtime CLI home)",
    )
    parser.add_argument("--from-report", default=None, help="Existing report JSON to calibrate from without re-running tasks")
    parser.add_argument("--capability-cache", default=None, help=f"Capability cache JSON path for available_models filtering (default: {CAPABILITY_CACHE_PATH})")
    parser.add_argument("--include-below-threshold", action="store_true", help="Include <0.80 threshold models as fallbacks during calibration")
    parser.add_argument("--no-filter-available", action="store_true", help="Disable filtering calibration models against live capability_cache available_models")
    parser.add_argument("--timeout", type=float, default=None, help="Per-attempt subprocess timeout override in seconds")
    parser.add_argument("--isolation", choices=sorted(VALID_ISOLATION_MODES), default=None, help="Subprocess isolation mode (`none`, `agy-sandbox`, `unshare-net`, `auto`)")
    parser.add_argument("--env-passthrough", nargs="*", default=None, help="Additional parent env var names to allowlist for subprocesses")
    parser.add_argument("--allow-unsandboxed-fallback", action="store_true", help="Retry without --sandbox if --sandbox fails on WSL2 exebox")
    parser.add_argument("--output", default=None, help="Optional path to write full JSON report")
    parser.add_argument("--append-report", action="store_true", help="Append/merge new runs into existing --output report instead of overwriting")
    parser.add_argument("--no-deduplicate", action="store_true", help="Keep duplicate `(model, task_id)` rows when using `--append-report`")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of table")
    args = parser.parse_args()

    if args.from_report:
        with open(args.from_report, "r", encoding="utf-8") as f:
            report = json.load(f)
    else:
        tasks_path = resolve_tasks_path(args.tasks_file, args.suite)
        tasks = load_tasks(tasks_path, task_ids=args.tasks, categories=args.category)
        policy_obj = load_routing_policy(args.policy) if args.policy else None
        if policy_obj is not None:
            models = [policy_obj["default_route"]["primary_model"]]
        elif args.native:
            models = args.models or ["native"]
        else:
            models = resolve_models(args.models, dry_run=args.dry_run)
            if not models:
                parser.error("No models specified and capability_cache.json has 0 available_models. Pass --models or --dry-run.")
        if not args.dry_run:
            for _m in models:
                _q = check_quota_preflight(model=_m)
                if not _q.get("allowed"):
                    print(f"Quota preflight denied for {_m}: {_q.get('reason')}", file=sys.stderr)
                    sys.exit(2)
        quota_before = _capture_quota_snapshot() if args.track_quota else None
        report = run_benchmark(
            models=models,
            tasks=tasks,
            dry_run=args.dry_run,
            policy=policy_obj,
            timeout_override=args.timeout,
            allow_unsandboxed_fallback=args.allow_unsandboxed_fallback,
            isolation=args.isolation,
            env_passthrough=args.env_passthrough,
            native=args.native,
        )
        if args.native:
            report["native"] = True
        if args.track_quota:
            quota_after = _capture_quota_snapshot()
            buckets_before = _extract_quota_buckets(quota_before)
            buckets_after = _extract_quota_buckets(quota_after)
            report["quota"] = {
                "before": quota_before,
                "after": quota_after,
                "buckets_before": buckets_before,
                "buckets_after": buckets_after,
                "deltas": _compute_quota_deltas(buckets_before, buckets_after),
            }

    if args.calibrate_policy is not None:
        base_pol = load_routing_policy(args.policy) if args.policy else None
        avail_models = _resolve_calibration_available_models(
            report,
            capability_cache_path=args.capability_cache,
            no_filter_available=args.no_filter_available,
        )
        cal = calibrate_routing_policy(
            report,
            base_policy=base_pol,
            available_models=avail_models,
            include_below_threshold=args.include_below_threshold,
        )
        cal_target = None if args.calibrate_policy == "__RUNTIME_DEFAULT__" else args.calibrate_policy
        archive_and_write_policy(cal_target, cal)

    if args.output:
        report = write_report(args.output, report, append=args.append_report, deduplicate=not args.no_deduplicate)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_comparison_table(report))


if __name__ == "__main__":
    main()
