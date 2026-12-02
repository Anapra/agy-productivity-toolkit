#!/usr/bin/env python3
"""
Daily Calibrated CLI Router Wrapper (`agy_routed.py`, Stdlib-Only).

Routes prompts or interactive sessions using `benchmarks/routing_policy.json`:
- `--print-model`: Print selected primary model for `--category` / prompt
- `--print-route`: Print JSON route details (category, primary_model, fallbacks, budgets)
- `--interactive`: Replace process with `agy --model <primary_model>`
- `-p <prompt>`: Execute headless with automatic fallback via `model_router.run_with_fallback()`
- `--verify-cmd`: Optional shell=False verification command run before accepting completion
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from typing import Any, Callable

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit import config  # noqa: E402
from agy_toolkit.eval_models import _extract_agy_metrics  # noqa: E402
from agy_toolkit.model_router import (  # noqa: E402
    DEFAULT_POLICY_PATH,
    OPERATIONAL_ATTEMPT_EXCEPTIONS,
    load_routing_policy,
    run_with_fallback,
    select_route,
)

CATEGORY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bigquery_sql", re.compile(r"(?i)\b(?:bigquery|bq\b|sql|cte|qualify|partition\s+by|cluster\s+by|merge\s+into)\b")),
    ("arch_infra_plan", re.compile(r"(?i)(?:\.tf\b|\b(?:terraform|hcl|cmek|vpc|pubsub|dataflow|cloud\s*run|scheduler|architecture|runbook|iam)\b)")),
    ("terminal_debugging", re.compile(r"(?i)\b(?:traceback|stack\s*trace|failing\s+test|unittest|pytest|debug|exception|bug\s+in\s+test)\b")),
    ("repo_investigation", re.compile(r"(?i)\b(?:investigate|read[- ]only|diagnose|root\s+cause|trace|audit|without\s+editing|why\s+does)\b")),
    ("python_impl", re.compile(r"(?i)(?:\.py\b|\b(?:python|implement|refactor|function|type\s*hint|dataclass|script)\b)")),
)


def classify_prompt_category(prompt: str, explicit_category: str | None = None) -> str:
    """Resolve explicit category override or deterministically classify prompt keywords."""
    if explicit_category and explicit_category.strip():
        return explicit_category.strip()
    text = (prompt or "").strip()
    if not text:
        return "default"
    for cat, pat in CATEGORY_RULES:
        if pat.search(text):
            return cat
    return "default"


def build_daily_agy_command(
    model: str,
    prompt: str,
    category: str,
    workspace_dir: str,
) -> list[str]:
    cmd = [
        "agy",
        "-p",
        prompt,
        "--model",
        model,
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
        "--add-dir",
        workspace_dir,
    ]
    if category in {"bigquery_sql", "arch_infra_plan"}:
        cmd.extend(["--mode", "accept-edits"])
    elif category in {"python_impl", "terminal_debugging"}:
        cmd.append("--dangerously-skip-permissions")
    return cmd


def _default_daily_runner(
    model: str,
    task: dict[str, Any],
    workspace_dir: str,
    timeout: float,
) -> tuple[int, str, str, float, bool]:
    cmd = build_daily_agy_command(model, str(task["prompt"]), str(task.get("category") or "default"), workspace_dir)
    t0 = time.perf_counter()
    try:
        res = subprocess.run(cmd, shell=False, cwd=workspace_dir, capture_output=True, text=True, timeout=timeout)
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return res.returncode, res.stdout or "", res.stderr or "", wall_ms, False
    except subprocess.TimeoutExpired as exc:
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        return 124, out, f"TimeoutExpired after {timeout}s", wall_ms, True


def _run_task_verification(
    verify_cmd: list[str] | str,
    workspace_dir: str,
    timeout: float = 60.0,
) -> tuple[bool, str]:
    """Execute optional shell=False post-attempt verification in `workspace_dir`."""
    argv = shlex.split(verify_cmd, posix=True) if isinstance(verify_cmd, str) else [str(c) for c in verify_cmd]
    if not argv:
        return False, "Empty verify_cmd"
    try:
        res = subprocess.run(argv, shell=False, cwd=workspace_dir, capture_output=True, text=True, timeout=timeout)
        combined = ((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()
        return res.returncode == 0, combined[:500]
    except OPERATIONAL_ATTEMPT_EXCEPTIONS as exc:
        return False, f"{type(exc).__name__}: {exc}"[:500]


def run_routed_prompt(
    *,
    prompt: str,
    category: str | None = None,
    policy_path: str | None = None,
    workspace_dir: str | None = None,
    timeout: float = 120.0,
    verify_cmd: list[str] | str | None = None,
    runner: Callable[[str, dict[str, Any], str, float], tuple[int, str, str, float, bool]] | None = None,
) -> dict[str, Any]:
    policy = load_routing_policy(policy_path or config.get_routing_policy_path())
    resolved_cat = classify_prompt_category(prompt, category)
    ws = os.path.realpath(workspace_dir or os.getcwd())
    task = {"id": "daily_prompt", "category": resolved_cat, "prompt": prompt}
    exec_fn = runner or _default_daily_runner

    def _attempt(model: str, task_copy: dict[str, Any]) -> dict[str, Any]:
        rc, out, err, wall_ms, timed_out = exec_fn(model, task_copy, ws, timeout)
        metrics = _extract_agy_metrics(out or err, caller_cwd=ws)
        resp_text = str(metrics.get("response_text") or "").strip()
        process_success = bool(rc == 0 and not timed_out)
        response_present = bool(resp_text)
        task_validation_passed: bool | None = None
        verify_output = ""
        if verify_cmd and process_success and response_present:
            task_validation_passed, verify_output = _run_task_verification(
                verify_cmd, ws, timeout=min(float(timeout), 60.0),
            )
        final_completion = bool(
            process_success and response_present and (task_validation_passed is not False)
        )
        return {
            "model": model,
            "task_id": task_copy["id"],
            "category": resolved_cat,
            "completed": final_completion,
            "process_success": process_success,
            "response_present": response_present,
            "task_validation_passed": task_validation_passed,
            "final_completion": final_completion,
            "assertion_score": 1.0 if final_completion else 0.0,
            "response_text": resp_text,
            "verify_output": verify_output,
            "stderr": err,
            "tool_calls_count": int(metrics.get("tool_calls_count", 0)),
            "wall_ms": wall_ms,
            "timed_out": timed_out,
            "input_tokens": metrics.get("input_tokens"),
            "output_tokens": metrics.get("output_tokens"),
            "exit_code": rc,
        }

    routed = run_with_fallback(task=task, policy=policy, attempt_fn=_attempt)
    routed["category"] = resolved_cat
    return routed


def main() -> None:
    parser = argparse.ArgumentParser(description="Daily Calibrated CLI Router Wrapper", allow_abbrev=False)
    parser.add_argument("-p", "--prompt", default=None, help="Headless prompt to execute via calibrated fallback policy")
    parser.add_argument("--category", default=None, help="Explicit task category override")
    parser.add_argument("--policy", default=None, help="Path to routing_policy.json (defaults to active runtime or bundled policy)")
    parser.add_argument("--workspace", default=None, help="Working directory (defaults to current directory)")
    parser.add_argument("--verify-cmd", default=None, help="Optional shell=False verification command to run before accepting primary response")
    parser.add_argument("--print-model", action="store_true", help="Print selected primary model and exit")
    parser.add_argument("--print-route", action="store_true", help="Print resolved route JSON and exit")
    parser.add_argument("--interactive", action="store_true", help="Launch interactive agy session on selected primary model")
    parser.add_argument("--timeout", type=float, default=120.0, help="Per-attempt timeout in seconds")
    parser.add_argument("--json", action="store_true", help="Emit full JSON attempt provenance for -p")
    args = parser.parse_args()

    resolved_policy_path = args.policy or config.get_routing_policy_path()
    policy = load_routing_policy(resolved_policy_path)
    cat = classify_prompt_category(args.prompt or "", args.category)
    route = select_route({"category": cat}, policy)

    if args.print_model:
        print(route["primary_model"])
        return

    if args.print_route:
        print(json.dumps({"category": cat, "calibrated": policy.get("calibrated", False), **route}, indent=2))
        return

    ws = os.path.realpath(args.workspace or os.getcwd())
    if args.interactive:
        argv = ["agy", "--model", route["primary_model"], "--add-dir", ws]
        os.execvp("agy", argv)

    if not args.prompt:
        parser.error("Provide -p/--prompt, --interactive, --print-model, or --print-route")

    result = run_routed_prompt(
        prompt=args.prompt,
        category=cat,
        policy_path=resolved_policy_path,
        workspace_dir=ws,
        timeout=args.timeout,
        verify_cmd=args.verify_cmd,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(result.get("response_text") or "")
        fb = f" fallback={result['fallback_reason']}" if result.get("fallback_triggered") else ""
        ver = f" validated={result['task_validation_passed']}" if result.get("task_validation_passed") is not None else ""
        print(
            f"[agy_routed] category={result['category']} primary={result['primary_model']} "
            f"final={result['final_model']} attempts={len(result['attempt_history'])}{ver}{fb}",
            file=sys.stderr,
        )
    if not result.get("final_completion", result.get("completed")):
        sys.exit(int(result.get("exit_code") or 1))


if __name__ == "__main__":
    main()
