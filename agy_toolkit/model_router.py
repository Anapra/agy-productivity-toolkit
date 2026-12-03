#!/usr/bin/env python3
"""
Explicit Model Fallback Policy Engine & Empirical Calibrator (Stdlib-Only).

Implements:
- `load_routing_policy(path)`
- `select_route(task, policy)`
- `evaluate_attempt_escalation(attempt_result, route)`
- `run_with_fallback(task=..., policy=..., attempt_fn=...)`
- `calibrate_routing_policy(report_data, min_completion_rate=0.8, min_avg_score=0.85)`
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Callable

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
from agy_toolkit import config  # noqa: E402

DEFAULT_POLICY_PATH = config.get_routing_policy_path()
DEFAULT_HISTORY_DIR = config.get_routing_history_dir()
BASELINE_REFERENCE_TS = "sample-baseline"

# Only operational/transient runtime failures should convert into fallback escalations;
# programming errors (TypeError, KeyError, AttributeError, ValueError, etc.) must propagate.
OPERATIONAL_ATTEMPT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    subprocess.SubprocessError,
    TimeoutError,
    OSError,
    json.JSONDecodeError,
    RuntimeError,
)


def compute_report_sha256(report_data: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 digest over canonicalized benchmark results and batches."""
    rows = report_data.get("results")
    if rows is None:
        rows = report_data.get("runs") or []
    canonical_obj: dict[str, Any] = {"results": rows}
    if report_data.get("batches"):
        canonical_obj["batches"] = report_data["batches"]
    encoded = json.dumps(canonical_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _extract_report_recorded_at(report_data: dict[str, Any], results: list[dict[str, Any]]) -> str:
    top_ts = str(report_data.get("recorded_at") or "").strip()
    if top_ts:
        return top_ts
    batches = report_data.get("batches")
    if isinstance(batches, list) and batches:
        for batch in reversed(batches):
            if isinstance(batch, dict):
                bts = str(batch.get("recorded_at") or "").strip()
                if bts and bts != "prior":
                    return bts
    row_ts = [
        str(r.get("batch_recorded_at") or r.get("recorded_at") or "").strip()
        for r in results
        if isinstance(r, dict) and (r.get("batch_recorded_at") or r.get("recorded_at"))
    ]
    return max(row_ts) if row_ts else ""


def _normalize_route(raw: dict[str, Any], defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dict(defaults or {})
    merged = {**base, **(raw or {})}
    primary = str(merged.get("primary_model") or "").strip()
    if not primary:
        raise ValueError("Route missing non-empty 'primary_model'")
    fallbacks = [
        str(m).strip()
        for m in (merged.get("fallback_models") or [])
        if str(m).strip() and str(m).strip() != primary
    ]
    fallbacks = list(dict.fromkeys(fallbacks))
    return {
        "primary_model": primary,
        "fallback_models": fallbacks,
        "max_wall_ms": float(merged.get("max_wall_ms", 60000.0)),
        "max_tool_calls": int(merged.get("max_tool_calls", 14)),
        "max_tokens": int(merged["max_tokens"]) if merged.get("max_tokens") is not None else None,
    }


def load_routing_policy(path: str | None = None) -> dict[str, Any]:
    resolved_path = path if path is not None else config.get_routing_policy_path()
    with open(resolved_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in routing policy: {resolved_path}")
    default_route = _normalize_route(data.get("default_route") or {})
    raw_cats = data.get("category_routes") or {}
    if not isinstance(raw_cats, dict):
        raise ValueError("'category_routes' must be an object")
    cat_routes = {
        str(cat): _normalize_route(cfg, defaults=default_route)
        for cat, cfg in raw_cats.items()
        if isinstance(cfg, dict)
    }
    policy: dict[str, Any] = {
        "schema_version": int(data.get("schema_version", 1)),
        "calibrated": bool(data.get("calibrated", False)),
        "calibrated_at": str(data.get("calibrated_at") or ""),
        "baseline_reference": str(data.get("baseline_reference") or ""),
        "calibration_notes": str(data.get("calibration_notes") or ""),
        "default_route": default_route,
        "category_routes": cat_routes,
    }
    if isinstance(data.get("provenance"), dict):
        policy["provenance"] = dict(data["provenance"])
    return policy


def select_route(task: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    default_route = _normalize_route(policy.get("default_route") or {})
    category = str(task.get("category") or "").strip()
    cat_cfg = (policy.get("category_routes") or {}).get(category)
    route = _normalize_route(cat_cfg or {}, defaults=default_route)
    if task.get("max_tool_calls") is not None:
        route["max_tool_calls"] = min(route["max_tool_calls"], int(task["max_tool_calls"]))
    return route


def evaluate_attempt_escalation(attempt_result: dict[str, Any], route: dict[str, Any]) -> tuple[bool, str]:
    """Return `(should_escalate, reason)` based on explicit failure & budget rules."""
    if attempt_result.get("timed_out"):
        return True, "timed_out"
    exit_code = int(attempt_result.get("exit_code", 0))
    if exit_code != 0:
        return True, f"exit_code_{exit_code}"
    final_ok = attempt_result["final_completion"] if "final_completion" in attempt_result else attempt_result.get("completed")
    validated_pass = attempt_result.get("task_validation_passed") is True and bool(final_ok)
    if attempt_result.get("response_present") is False and not validated_pass:
        return True, "empty_response"
    if attempt_result.get("task_validation_passed") is False and (
        "verify_output" in attempt_result or "assertion_score" not in attempt_result
    ):
        return True, "validation_failed"

    if not bool(final_ok):
        return True, "assertions_failed"

    max_wall_ms = route.get("max_wall_ms")
    if max_wall_ms is not None and float(attempt_result.get("wall_ms", 0.0)) > float(max_wall_ms):
        return True, "max_wall_ms_exceeded"

    max_tools = route.get("max_tool_calls")
    if max_tools is not None and int(attempt_result.get("tool_calls_count", 0)) > int(max_tools):
        return True, "max_tool_calls_exceeded"

    max_tokens = route.get("max_tokens")
    in_tok = attempt_result.get("input_tokens")
    out_tok = attempt_result.get("output_tokens")
    if max_tokens is not None and (in_tok is not None or out_tok is not None):
        total_tokens = int(in_tok or 0) + int(out_tok or 0)
        if total_tokens > int(max_tokens):
            return True, "max_tokens_exceeded"

    return False, ""


def _build_operational_failure_result(model: str, task: dict[str, Any], exc: BaseException) -> dict[str, Any]:
    is_timeout = isinstance(exc, (subprocess.TimeoutExpired, TimeoutError))
    return {
        "model": model,
        "task_id": str(task.get("id") or ""),
        "category": str(task.get("category") or ""),
        "completed": False,
        "process_success": False,
        "response_present": False,
        "task_validation_passed": None,
        "final_completion": False,
        "assertion_score": 0.0,
        "exit_code": 124 if is_timeout else 1,
        "timed_out": is_timeout,
        "tool_calls_count": 0,
        "wall_ms": 0.0,
        "input_tokens": None,
        "output_tokens": None,
        "error_type": type(exc).__name__,
        "error_message": str(exc),
    }


def run_with_fallback(
    *,
    task: dict[str, Any],
    policy: dict[str, Any],
    attempt_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """
    Execute `task` using `select_route(task, policy)`.

    `attempt_fn(model, task_snapshot)` is responsible for provisioning and
    cleaning up its own fresh isolated workspace so failed partial edits never
    leak across fallback attempts. `task` is deep-copied before each call to
    guarantee zero prompt/constraint/assertion drift.

    Operational exceptions (`OPERATIONAL_ATTEMPT_EXCEPTIONS`) convert into failed
    attempt records that trigger fallback escalation; programming bugs propagate.
    """
    route = select_route(task, policy)
    candidates = [route["primary_model"]] + [
        m for m in route.get("fallback_models", []) if m != route["primary_model"]
    ]

    attempt_history: list[dict[str, Any]] = []
    attempt_results: list[dict[str, Any]] = []
    first_trigger_reason = ""
    chosen: dict[str, Any] | None = None

    for idx, model in enumerate(candidates):
        try:
            res = attempt_fn(model, copy.deepcopy(task))
        except OPERATIONAL_ATTEMPT_EXCEPTIONS as exc:
            res = _build_operational_failure_result(model, task, exc)

        should_escalate, reason = evaluate_attempt_escalation(res, route)
        if idx == 0 and should_escalate:
            first_trigger_reason = reason

        proc_ok = res.get("process_success")
        if proc_ok is None:
            proc_ok = bool(not res.get("timed_out") and int(res.get("exit_code", 0)) == 0)
        resp_present = res.get("response_present")
        if resp_present is None and "response_text" in res:
            resp_present = bool(str(res.get("response_text") or "").strip())
        final_comp = bool(res["final_completion"] if "final_completion" in res else res.get("completed"))

        hist_entry: dict[str, Any] = {
            "attempt": idx + 1,
            "model": model,
            "resolved_model": res.get("resolved_model"),
            "completed": bool(res.get("completed", final_comp)),
            "process_success": bool(proc_ok),
            "response_present": resp_present,
            "task_validation_passed": res.get("task_validation_passed"),
            "final_completion": final_comp,
            "assertion_score": float(res.get("assertion_score", 0.0)),
            "exit_code": int(res.get("exit_code", 0)),
            "timed_out": bool(res.get("timed_out", False)),
            "tool_calls_count": int(res.get("tool_calls_count", 0)),
            "wall_ms": float(res.get("wall_ms", 0.0)),
            "input_tokens": res.get("input_tokens"),
            "output_tokens": res.get("output_tokens"),
            "escalated": bool(should_escalate and idx + 1 < len(candidates)),
            "trigger_reason": reason,
        }
        if res.get("error_type"):
            hist_entry["error_type"] = str(res["error_type"])
            hist_entry["error_message"] = str(res.get("error_message") or "")
        if "failed_patterns" in res and res["failed_patterns"] is not None:
            hist_entry["failed_patterns"] = [str(p) for p in res["failed_patterns"]]

        attempt_history.append(hist_entry)
        attempt_results.append(res)

        if not should_escalate:
            chosen = res
            break

    if chosen is None:
        # Prefer any passing attempt (even if slow), else highest assertion score.
        chosen = max(
            attempt_results,
            key=lambda r: (
                int(bool(r.get("final_completion", r.get("completed")))),
                float(r.get("assertion_score", 0.0)),
                -float(r.get("wall_ms", 0.0)),
            ),
        )

    return {
        **chosen,
        "primary_model": route["primary_model"],
        "final_model": chosen.get("model", route["primary_model"]),
        "fallback_triggered": len(attempt_history) > 1,
        "fallback_reason": first_trigger_reason,
        "attempt_history": attempt_history,
    }


def _aggregate_model_stats(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_model: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        if r.get("model"):
            by_model[str(r["model"])].append(r)

    stats: list[dict[str, Any]] = []
    for model, mrows in by_model.items():
        n = len(mrows)
        comp = sum(1 for r in mrows if r.get("completed")) / n
        score = sum(float(r.get("assertion_score", 0.0)) for r in mrows) / n
        walls = sorted(float(r.get("wall_ms", 0.0)) for r in mrows)
        mean_wall = sum(walls) / n
        p95_idx = max(0, min(len(walls) - 1, math.ceil(0.95 * len(walls)) - 1))
        max_tools = max(int(r.get("tool_calls_count", 0)) for r in mrows)
        toks = [
            int(r.get("input_tokens") or 0) + int(r.get("output_tokens") or 0)
            for r in mrows
            if r.get("input_tokens") is not None or r.get("output_tokens") is not None
        ]
        avg_tok = (sum(toks) / len(toks)) if toks else 0.0
        max_tok = max(toks) if toks else None
        stats.append({
            "model": model,
            "tasks_total": n,
            "completion_rate": round(comp, 4),
            "avg_assertion_score": round(score, 4),
            "mean_wall_ms": round(mean_wall, 3),
            "p95_wall_ms": round(walls[p95_idx], 3),
            "max_tool_calls": max_tools,
            "avg_tokens": round(avg_tok, 1),
            "max_tokens": max_tok,
        })
    return stats


def _build_route_from_stats(
    stats: list[dict[str, Any]],
    *,
    min_completion_rate: float,
    min_avg_score: float,
    base_route: dict[str, Any] | None = None,
    include_below_threshold: bool = False,
    overall_eligible_models: set[str] | None = None,
) -> tuple[dict[str, Any], bool]:
    eligible = [
        s for s in stats
        if s["completion_rate"] >= min_completion_rate and s["avg_assertion_score"] >= min_avg_score
    ]
    if eligible:
        eligible.sort(key=lambda s: (-s["completion_rate"], -s["avg_assertion_score"], s["mean_wall_ms"], s["avg_tokens"]))
        non_eligible = [s for s in stats if s not in eligible]
        non_eligible.sort(key=lambda s: (-s["completion_rate"], -s["avg_assertion_score"], s["mean_wall_ms"], s["avg_tokens"]))
        ordered = (eligible + non_eligible) if include_below_threshold else eligible
        met_threshold = True
    else:
        pool = stats
        if not include_below_threshold and overall_eligible_models:
            filtered_pool = [s for s in stats if s["model"] in overall_eligible_models]
            if filtered_pool:
                pool = filtered_pool
        ordered = sorted(
            pool,
            key=lambda s: (-s["completion_rate"], -s["avg_assertion_score"], s["mean_wall_ms"], s["avg_tokens"]),
        )
        met_threshold = False

    primary_stat = ordered[0]
    fallbacks = [s["model"] for s in ordered[1:]]
    floor_wall = float((base_route or {}).get("max_wall_ms", 45000.0))
    derived_wall = max(floor_wall, round(primary_stat["p95_wall_ms"] * 1.5, 1))
    derived_tools = max(int((base_route or {}).get("max_tool_calls", 10)), primary_stat["max_tool_calls"] + 2)
    derived_tokens = (
        max(int((base_route or {}).get("max_tokens") or 20000), int(primary_stat["max_tokens"] * 1.5))
        if primary_stat["max_tokens"] is not None
        else (base_route or {}).get("max_tokens", 25000)
    )

    return {
        "primary_model": primary_stat["model"],
        "fallback_models": fallbacks,
        "max_wall_ms": derived_wall,
        "max_tool_calls": derived_tools,
        "max_tokens": derived_tokens,
    }, met_threshold


def calibrate_routing_policy(
    report_data: dict[str, Any],
    *,
    min_completion_rate: float = 0.8,
    min_avg_score: float = 0.85,
    base_policy: dict[str, Any] | None = None,
    baseline_reference: str | None = None,
    available_models: list[str] | set[str] | None = None,
    include_below_threshold: bool = False,
) -> dict[str, Any]:
    """
    Calibrate `routing_policy.json` empirically from benchmark `results` (or legacy `runs`) rows.

    Ranks models qualifying above `min_completion_rate` and `min_avg_score`
    quality-first (completion_rate desc, avg_assertion_score desc, then fastest
    mean_wall_ms / fewest avg_tokens) per category as `primary_model`, excludes
    below-threshold and unavailable models by default, and persists cryptographic report provenance.
    """
    raw_results = report_data.get("results")
    if raw_results is None:
        raw_results = report_data.get("runs")
    if not isinstance(raw_results, list) or not raw_results:
        raise ValueError("Cannot calibrate routing policy from empty benchmark results")

    raw_models = sorted({str(r.get("model")) for r in raw_results if isinstance(r, dict) and r.get("model")})
    excluded_unavailable_models: list[str] = []
    results = raw_results
    if available_models is not None:
        avail_set = {str(m).strip() for m in available_models if str(m).strip()}
        excluded_unavailable_models = [m for m in raw_models if m not in avail_set]
        results = [r for r in raw_results if isinstance(r, dict) and str(r.get("model") or "").strip() in avail_set]
        if not results:
            raise ValueError("Cannot calibrate routing policy: no benchmark rows match available_models")

    base_default = (base_policy or {}).get("default_route")
    base_cats = (base_policy or {}).get("category_routes") or {}

    overall_stats = _aggregate_model_stats(results)
    overall_eligible_models = {
        s["model"]
        for s in overall_stats
        if s["completion_rate"] >= min_completion_rate
    }
    default_route, default_met = _build_route_from_stats(
        overall_stats,
        min_completion_rate=min_completion_rate,
        min_avg_score=min_avg_score,
        base_route=base_default,
        include_below_threshold=include_below_threshold,
        overall_eligible_models=overall_eligible_models,
    )

    by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in results:
        cat = str(r.get("category") or "").strip()
        if cat:
            by_cat[cat].append(r)

    category_routes: dict[str, dict[str, Any]] = {}
    below_threshold_categories: list[str] = []
    for cat in sorted(by_cat):
        cat_stats = _aggregate_model_stats(by_cat[cat])
        route, met = _build_route_from_stats(
            cat_stats,
            min_completion_rate=min_completion_rate,
            min_avg_score=min_avg_score,
            base_route=base_cats.get(cat) or default_route,
            include_below_threshold=include_below_threshold,
            overall_eligible_models=overall_eligible_models,
        )
        category_routes[cat] = route
        if not met:
            below_threshold_categories.append(cat)

    report_sha256 = compute_report_sha256(report_data)
    report_recorded_at = _extract_report_recorded_at(report_data, results)
    resolved_baseline = (
        str(baseline_reference or "").strip()
        or str(report_data.get("baseline_reference") or "").strip()
        or report_recorded_at
        or str((base_policy or {}).get("baseline_reference") or "").strip()
        or BASELINE_REFERENCE_TS
    )
    report_models = sorted({str(r.get("model")) for r in results if isinstance(r, dict) and r.get("model")})
    report_task_ids = {str(r.get("task_id")) for r in results if isinstance(r, dict) and r.get("task_id")}

    return {
        "schema_version": 1,
        "calibrated": True,
        "calibrated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "baseline_reference": resolved_baseline,
        "provenance": {
            "report_sha256": report_sha256,
            "report_recorded_at": report_recorded_at,
            "report_tasks_count": len(report_task_ids),
            "report_models_count": len(report_models),
            "report_models": report_models,
            "excluded_unavailable_models": excluded_unavailable_models,
            "include_below_threshold": include_below_threshold,
            "baseline_reference": resolved_baseline,
        },
        "calibration_thresholds": {
            "min_completion_rate": min_completion_rate,
            "min_avg_score": min_avg_score,
        },
        "below_threshold_categories": below_threshold_categories,
        "default_route_met_threshold": default_met,
        "default_route": default_route,
        "category_routes": category_routes,
    }


def archive_and_write_policy(
    policy_path: str | None,
    new_policy: dict[str, Any],
    *,
    history_dir: str | None = None,
) -> str | None:
    """Archive any existing `policy_path` into `history_dir` before writing `new_policy`."""
    archived_path: str | None = None
    runtime_default = os.path.abspath(config.get_runtime_routing_policy_path())
    target_abs = os.path.abspath(policy_path) if policy_path else runtime_default
    if history_dir:
        hist_dir = os.path.abspath(history_dir)
    elif target_abs == runtime_default:
        hist_dir = os.path.abspath(config.get_routing_history_dir())
    else:
        hist_dir = os.path.join(os.path.dirname(target_abs), "history")

    if os.path.exists(target_abs):
        os.makedirs(hist_dir, exist_ok=True)
        ts_slug = ""
        try:
            with open(target_abs, "r", encoding="utf-8") as f:
                old_data = json.load(f)
            raw_ts = str(old_data.get("calibrated_at") or "")
            ts_slug = "".join(ch for ch in raw_ts if ch.isalnum() or ch in ("-", "_"))
        except Exception:
            ts_slug = ""
        if not ts_slug:
            ts_slug = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

        candidate = os.path.join(hist_dir, f"routing_policy_{ts_slug}.json")
        suffix = 1
        while os.path.exists(candidate):
            candidate = os.path.join(hist_dir, f"routing_policy_{ts_slug}_{suffix}.json")
            suffix += 1
        shutil.copy2(target_abs, candidate)
        archived_path = candidate

    os.makedirs(os.path.dirname(target_abs), exist_ok=True)
    with open(target_abs, "w", encoding="utf-8") as f:
        json.dump(new_policy, f, indent=2)
        f.write("\n")
    return archived_path
