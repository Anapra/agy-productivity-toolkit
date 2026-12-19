#!/usr/bin/env python3
"""
Read-Only Learning Quality & Effectiveness Reporter (Stage 4, stdlib-only).
Reports:
  1. Delivery Audit (active_rules > 0 with delivery_mode == "none")
  2. Post-Promotion Repeat-Correction Rate (North Star)
  3. Redundancy & Token Budget (mined_rules vs GEMINI.md >= 0.45; est_tokens / 1200)
  4. Graduation / Staleness Queue (> 30 days old with 0 repeats)
  5. Out-of-Sample Miner Health & Stage 5 Escalation Triggers
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit.miner_core import (  # noqa: E402
    BRAIN_DIR,
    DB_PATH,
    PERSONAL_DIR,
    ROOT_DIR,
    TUNED_V2_CORRECTION_PATTERNS,
    _find_prior_agent_step,
    evaluate_turn_text,
    get_workspace_conversations,
    unwrap_user_request,
)
from agy_toolkit.promote_candidate import (  # noqa: E402
    _is_caller_in_personal,
    compute_online_stats,
    discover_all_workspaces,
)
from agy_toolkit.rule_registry import (  # noqa: E402
    DEFAULT_TOKEN_BUDGET,
    MAX_INJECTED_RULES,
    REDUNDANCY_JACCARD_THRESHOLD,
    detect_delivery_mode,
    estimate_rules_tokens,
    extract_gemini_rule_units,
    overlap_metrics,
    parse_mined_rules,
    parse_retired_rules,
)

REPEAT_JACCARD_THRESHOLD = 0.25
REPEAT_SHARED_BIGRAMS_MIN = 2
MIN_EXPOSURE_TURNS = 20
STALENESS_DAYS = 30
STAGE5_MIN_REVIEWED = 20
STAGE5_MAX_EPISODIC_REJECT = 0.25
STAGE5_MIN_PROMOTION_RATE = 0.50


def _parse_date(date_str: str) -> datetime | None:
    s = (date_str or "").strip()
    if not s:
        return None
    try:
        iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
        if "T" in iso_s or " " in iso_s:
            dt = datetime.fromisoformat(iso_s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
    except Exception:
        pass
    try:
        dt = datetime.strptime(s[:10], "%Y-%m-%d")
        return dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _turn_is_after_promotion(turn_ts: str, promoted_str: str) -> bool:
    if not turn_ts or not promoted_str:
        return False
    t_dt = _parse_date(turn_ts)
    p_dt = _parse_date(promoted_str)
    if t_dt is None or p_dt is None:
        return False
    if "T" in promoted_str:
        return t_dt > p_dt
    # Promoted date is day-granularity YYYY-MM-DD -> strictly later calendar days
    return t_dt.date() > p_dt.date()


def _turn_is_in_cohort_window(turn_ts: str, promoted_str: str, retired_str: str = "") -> bool:
    if not _turn_is_after_promotion(turn_ts, promoted_str):
        return False
    if not retired_str:
        return True
    t_dt = _parse_date(turn_ts)
    r_dt = _parse_date(retired_str)
    if t_dt is None or r_dt is None:
        return True
    if "T" in retired_str:
        return t_dt <= r_dt
    return t_dt.date() <= r_dt.date()


def _collect_workspace_user_turns(
    workspace_dir: str,
    db_path: str = DB_PATH,
    brain_dir: str = BRAIN_DIR,
) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    conv_ids = get_workspace_conversations(workspace_dir, limit=500, db_path=db_path)
    for cid in conv_ids:
        tp = os.path.join(brain_dir, cid, ".system_generated", "logs", "transcript.jsonl")
        if not os.path.exists(tp):
            continue
        steps: list[dict[str, Any]] = []
        try:
            with open(tp, "r", encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        parsed = json.loads(line)
                        if isinstance(parsed, dict):
                            steps.append(parsed)
                    except Exception:
                        continue
        except Exception:
            continue
        for i, step in enumerate(steps):
            if step.get("type") != "USER_INPUT":
                continue
            if _find_prior_agent_step(steps, i) is None:
                continue
            unwrapped = unwrap_user_request(step.get("content", ""))
            matched, _ = evaluate_turn_text(unwrapped, patterns=TUNED_V2_CORRECTION_PATTERNS)
            turns.append({
                "conversation_id": cid,
                "stepIndex": step.get("step_index", i),
                "turn_timestamp": str(step.get("created_at", "") or ""),
                "detector_id": matched[0][0] if matched else None,
                "is_tuned_hit": bool(matched),
                "text": unwrapped,
            })
    return turns


def _collect_workspace_tuned_hits(
    workspace_dir: str,
    db_path: str = DB_PATH,
    brain_dir: str = BRAIN_DIR,
) -> list[dict[str, Any]]:
    return [t for t in _collect_workspace_user_turns(workspace_dir, db_path=db_path, brain_dir=brain_dir) if t["is_tuned_hit"]]


def evaluate_workspace_quality(
    workspace_dir: str,
    db_path: str = DB_PATH,
    brain_dir: str = BRAIN_DIR,
    now_utc: datetime | None = None,
    min_exposure_turns: int = MIN_EXPOSURE_TURNS,
) -> dict[str, Any]:
    ws_real = os.path.realpath(workspace_dir)
    now = now_utc or datetime.now(timezone.utc)
    rules = parse_mined_rules(ws_real)
    retired_rules = parse_retired_rules(ws_real)
    delivery_mode = detect_delivery_mode(ws_real, for_session_start=False)
    delivery_gap = len(rules) > 0 and delivery_mode == "none"

    est_tokens = estimate_rules_tokens(rules)
    over_budget = len(rules) > MAX_INJECTED_RULES or est_tokens > DEFAULT_TOKEN_BUDGET

    # Redundancy vs GEMINI.md and global root rules/GEMINI.md
    root_real = os.path.realpath(ROOT_DIR)
    gemini_units = extract_gemini_rule_units(ws_real)
    global_rules = parse_mined_rules(root_real) if ws_real != root_real else []
    global_gemini_units = extract_gemini_rule_units(root_real) if ws_real != root_real else []
    redundancy_warnings: list[dict[str, Any]] = []
    for rule in rules:
        targets_to_check = [("GEMINI.md", u) for u in gemini_units]
        targets_to_check.extend(("global/mined_rules.md", gr["text"]) for gr in global_rules)
        targets_to_check.extend(("global/GEMINI.md", gu) for gu in global_gemini_units)
        for target_name, unit in targets_to_check:
            ov = overlap_metrics(rule["text"], unit)
            if ov["max_jaccard"] >= REDUNDANCY_JACCARD_THRESHOLD:
                redundancy_warnings.append({
                    "rule_id": rule["id"],
                    "target": target_name,
                    "similarity": ov["max_jaccard"],
                    "rule_text": rule["text"][:100],
                    "target_text": unit[:100],
                })
                break

    # Lifetime cohort (active + retired rules) to avoid survivorship bias
    cohort_entries = [{**r, "retired": False, "retired_at": ""} for r in rules] + [
        {**rr, "retired": True} for rr in retired_rules
    ]
    user_turns = _collect_workspace_user_turns(ws_real, db_path=db_path, brain_dir=brain_dir) if cohort_entries else []
    repeated_rules: list[dict[str, Any]] = []
    graduation_queue: list[dict[str, Any]] = []
    measurable_rules = 0
    insufficient_exposure_count = 0

    for rule in cohort_entries:
        p_str = rule.get("promoted_at", "")
        r_str = rule.get("retired_at", "") if rule.get("retired") else ""
        p_dt = _parse_date(p_str)
        if p_dt is None:
            continue

        exposure_turns = 0
        rule_repeats = 0
        for turn in user_turns:
            if not _turn_is_in_cohort_window(turn["turn_timestamp"], p_str, r_str):
                continue
            exposure_turns += 1
            if not turn["is_tuned_hit"]:
                continue
            ov = overlap_metrics(rule.get("text", ""), turn["text"])
            if ov["token_jaccard"] >= REPEAT_JACCARD_THRESHOLD or ov["shared_bigrams"] >= REPEAT_SHARED_BIGRAMS_MIN:
                rule_repeats += 1

        if rule_repeats == 0 and exposure_turns < min_exposure_turns:
            insufficient_exposure_count += 1
            continue

        measurable_rules += 1
        age_days = (now.date() - p_dt.date()).days
        if rule_repeats > 0:
            repeated_rules.append({
                "rule_id": rule["id"],
                "repeat_count": rule_repeats,
                "exposure_turns": exposure_turns,
                "promoted_at": p_str,
                "retired": bool(rule.get("retired")),
                "status": "ineffective_repeat",
                "rule_text": rule.get("text", "")[:100],
            })
        elif not rule.get("retired") and age_days > STALENESS_DAYS:
            graduation_queue.append({
                "rule_id": rule["id"],
                "age_days": age_days,
                "exposure_turns": exposure_turns,
                "promoted_at": p_str,
                "recommendation": "graduate_to_gemini_or_retire",
                "rule_text": rule.get("text", "")[:100],
            })

    repeat_rate = round(len(repeated_rules) / measurable_rules, 4) if measurable_rules else 0.0

    # Efficiency advisor tip counts & env_procedure counts (kept separate from rule effectiveness denominators)
    from agy_toolkit.efficiency_advisor import is_tip_cooled_down, load_dismissed_tips
    from agy_toolkit.env_memory import load_env_memory_state

    staging_file = os.path.join(ws_real, ".agents", "staging", "candidates.jsonl")
    tip_stats = {"pending": 0, "promoted": 0, "rejected": 0, "active_cooldowns": 0}
    env_stats = {"pending": 0, "promoted": 0, "rejected": 0, "pre_promotion_hits": 0, "post_promotion_hits": 0}
    if os.path.exists(staging_file):
        try:
            with open(staging_file, "r", encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        it = json.loads(line)
                    except Exception:
                        continue
                    ctype = it.get("candidate_type")
                    st = it.get("status")
                    if ctype == "efficiency_tip":
                        if st == "pending_human_review":
                            tip_stats["pending"] += 1
                        elif st == "promoted":
                            tip_stats["promoted"] += 1
                        elif st == "rejected":
                            tip_stats["rejected"] += 1
                    elif ctype == "env_procedure":
                        if st == "pending_human_review":
                            env_stats["pending"] += 1
                        elif st == "promoted":
                            env_stats["promoted"] += 1
                        elif st == "rejected":
                            env_stats["rejected"] += 1
        except Exception:
            pass
    env_state = load_env_memory_state(ws_real)
    for sig_rec in (env_state.get("signatures") or {}).values():
        if isinstance(sig_rec, dict):
            env_stats["pre_promotion_hits"] += int(sig_rec.get("pre_promotion_hits", 0))
            env_stats["post_promotion_hits"] += int(sig_rec.get("post_promotion_hits", 0))
    dismissed_map = load_dismissed_tips(ws_real)
    tip_stats["active_cooldowns"] = sum(
        1 for tk in dismissed_map if is_tip_cooled_down(tk, dismissed_map, now_utc=now)
    )

    return {
        "workspace": ws_real,
        "workspace_name": os.path.basename(ws_real) or "root",
        "active_rules_count": len(rules),
        "retired_rules_count": len(retired_rules),
        "lifetime_cohort_count": len(cohort_entries),
        "inherited_global_rules_count": len(global_rules),
        "insufficient_exposure_count": insufficient_exposure_count,
        "min_exposure_turns": min_exposure_turns,
        "delivery_mode": delivery_mode,
        "delivery_gap": delivery_gap,
        "est_tokens": est_tokens,
        "token_budget": DEFAULT_TOKEN_BUDGET,
        "max_rules_budget": MAX_INJECTED_RULES,
        "over_budget": over_budget,
        "redundancy_warnings": redundancy_warnings,
        "measurable_rules": measurable_rules,
        "repeated_rules": repeated_rules,
        "repeat_correction_rate": repeat_rate,
        "graduation_queue": graduation_queue,
        "efficiency_tips": tip_stats,
        "env_procedures": env_stats,
    }


def _evaluate_stage5_triggers(online_stats: dict[str, Any]) -> dict[str, Any]:
    def _check(entry: dict[str, Any]) -> dict[str, Any]:
        decided = int(entry.get("decided", 0))
        epi_rej = float(entry.get("episodic_reject_rate", 0.0))
        promo = float(entry.get("promotion_rate", 0.0))
        ready = decided >= STAGE5_MIN_REVIEWED
        reasons: list[str] = []
        if ready:
            if epi_rej > STAGE5_MAX_EPISODIC_REJECT:
                reasons.append(f"episodic_reject_rate {epi_rej:.2f} > {STAGE5_MAX_EPISODIC_REJECT}")
            if promo < STAGE5_MIN_PROMOTION_RATE:
                reasons.append(f"promotion_rate {promo:.2f} < {STAGE5_MIN_PROMOTION_RATE}")
        return {
            "decided": decided,
            "sample_sufficient": ready,
            "triggered": bool(reasons),
            "reasons": reasons,
        }

    per_detector = {
        det: _check(d) for det, d in online_stats.get("per_detector", {}).items()
    }
    overall = _check(online_stats.get("overall", {}))
    any_triggered = overall["triggered"] or any(v["triggered"] for v in per_detector.values())
    return {
        "any_triggered": any_triggered,
        "overall": overall,
        "per_detector": per_detector,
    }


def build_quality_report(
    workspace: str | None = None,
    all_workspaces: bool = False,
    caller_cwd: str | None = None,
    db_path: str = DB_PATH,
    brain_dir: str = BRAIN_DIR,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    personal_canon = os.path.realpath(PERSONAL_DIR)
    in_personal = _is_caller_in_personal(caller_cwd)

    quarantined_workspaces: list[str] = []
    if workspace and not all_workspaces:
        target_ws = os.path.realpath(workspace)
        targets = [target_ws]
        stats_ws = target_ws
    else:
        targets = []
        for ws in discover_all_workspaces():
            ws_real = os.path.realpath(ws)
            if os.path.commonpath([ws_real, personal_canon]) == personal_canon and not in_personal:
                quarantined_workspaces.append(ws_real)
                continue
            targets.append(ws_real)
        stats_ws = None

    ws_reports = [
        evaluate_workspace_quality(ws, db_path=db_path, brain_dir=brain_dir, now_utc=now_utc)
        for ws in targets
    ]
    online_stats = compute_online_stats(workspace_filter=stats_ws, caller_cwd=caller_cwd)
    stage5_triggers = _evaluate_stage5_triggers(online_stats)

    delivery_gaps = [r["workspace"] for r in ws_reports if r["delivery_gap"]]
    total_redundancy = sum(len(r["redundancy_warnings"]) for r in ws_reports)
    total_repeated = sum(len(r["repeated_rules"]) for r in ws_reports)
    total_measurable = sum(r["measurable_rules"] for r in ws_reports)
    total_graduation = sum(len(r["graduation_queue"]) for r in ws_reports)
    eff_summary = {
        k: sum(r.get("efficiency_tips", {}).get(k, 0) for r in ws_reports)
        for k in ("pending", "promoted", "rejected", "active_cooldowns")
    }
    env_summary = {
        k: sum(r.get("env_procedures", {}).get(k, 0) for r in ws_reports)
        for k in ("pending", "promoted", "rejected", "pre_promotion_hits", "post_promotion_hits")
    }

    return {
        "workspaces_evaluated": len(ws_reports),
        "quarantined_workspaces": quarantined_workspaces,
        "summary": {
            "total_active_rules": sum(r["active_rules_count"] for r in ws_reports),
            "delivery_gaps_count": len(delivery_gaps),
            "delivery_gap_workspaces": delivery_gaps,
            "redundancy_warnings_count": total_redundancy,
            "repeated_rules_count": total_repeated,
            "overall_repeat_correction_rate": round(total_repeated / total_measurable, 4) if total_measurable else 0.0,
            "graduation_queue_count": total_graduation,
            "stage5_escalation_triggered": stage5_triggers["any_triggered"],
            "efficiency_tips": eff_summary,
            "env_procedures": env_summary,
        },
        "workspaces": ws_reports,
        "online_miner_health": online_stats,
        "stage5_triggers": stage5_triggers,
    }


def format_human_report(report: dict[str, Any]) -> str:
    s = report["summary"]
    ov = report["online_miner_health"]["overall"]
    et = s.get("efficiency_tips", {})
    lines = [
        "Stage 4 Learning Quality & Effectiveness Report",
        "=" * 72,
        f"Workspaces evaluated : {report['workspaces_evaluated']} (quarantined: {len(report['quarantined_workspaces'])})",
        f"Total active rules   : {s['total_active_rules']}",
        f"Delivery gaps        : {s['delivery_gaps_count']}",
        f"Redundancy warnings  : {s['redundancy_warnings_count']}",
        f"Repeat-correction rt : {s['overall_repeat_correction_rate']:.1%} ({s['repeated_rules_count']} ineffective rule(s))",
        f"Graduation queue     : {s['graduation_queue_count']} stale rule(s) (>30d, 0 repeats)",
        f"Efficiency advisor   : pending={et.get('pending', 0)} promoted={et.get('promoted', 0)} "
        f"rejected={et.get('rejected', 0)} cooldowns={et.get('active_cooldowns', 0)}",
        f"Online miner health  : decided={ov['decided']} promo={ov['promotion_rate']:.1%} "
        f"episodic_reject={ov['episodic_reject_rate']:.1%} edit={ov['edit_rate']:.1%} | "
        f"Stage5 trigger={'YES' if s['stage5_escalation_triggered'] else 'NO'}",
        "-" * 72,
    ]
    for w in report["workspaces"]:
        if w["active_rules_count"] == 0 and not w["delivery_gap"]:
            continue
        lines.append(
            f"[{w['workspace_name']}] rules={w['active_rules_count']} delivery={w['delivery_mode']} "
            f"tokens={w['est_tokens']}/{w['token_budget']} repeat_rate={w['repeat_correction_rate']:.1%} "
            f"redundancy={len(w['redundancy_warnings'])} grad_queue={len(w['graduation_queue'])}"
        )
        if w["delivery_gap"]:
            lines.append("  ! DELIVERY GAP: active rules exist with delivery_mode == 'none'")
        for rw in w["redundancy_warnings"]:
            lines.append(f"  ! REDUNDANCY: {rw['rule_id']} overlaps {rw['target']} ({rw['similarity']:.2f})")
        for rr in w["repeated_rules"]:
            lines.append(f"  ! INEFFECTIVE: {rr['rule_id']} repeated {rr['repeat_count']}x after {rr['promoted_at']}")
        for gq in w["graduation_queue"]:
            lines.append(f"  * GRADUATE/RETIRE: {gq['rule_id']} age={gq['age_days']}d, 0 repeats")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-Only Learning Quality Reporter", allow_abbrev=False)
    parser.add_argument("--workspace", default=None, help="Target workspace directory")
    parser.add_argument("--all-workspaces", action="store_true", help="Report across all non-quarantined workspaces")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    args = parser.parse_args()

    target_ws = args.workspace or (None if args.all_workspaces else os.getcwd())
    report = build_quality_report(workspace=target_ws, all_workspaces=args.all_workspaces)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_human_report(report))


if __name__ == "__main__":
    main()
