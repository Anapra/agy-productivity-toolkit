#!/usr/bin/env python3
"""
Candidate Rule Promotion, Addressable Rule Registry & Online Feedback Utility
Usage:
  python3 promote_candidate.py --workspace <ws> --list
  python3 promote_candidate.py --workspace <ws> --promote <index> [--rule "<normalized text>"] [--force]
  python3 promote_candidate.py --workspace <ws> --promote-all [--force]
  python3 promote_candidate.py --workspace <ws> --reject <index> [--reason <enum>]
  python3 promote_candidate.py --workspace <ws> --retire <R-ID> --reason <enum>
  python3 promote_candidate.py --all-workspaces
  python3 promote_candidate.py --stats [--workspace <ws>] [--json]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit.miner_core import (  # noqa: E402
    PERSONAL_DIR,
    ROOT_DIR,
    _dedup_key,
    atomic_write_jsonl,
    atomic_write_text,
    file_lock,
    merge_pending_candidate,
)
from agy_toolkit.rule_registry import (  # noqa: E402
    DEFAULT_TOKEN_BUDGET,
    MAX_INJECTED_RULES,
    estimate_rules_tokens,
    find_redundant_matches,
    format_rule_line,
    has_gemini_include,
    mined_rules_path,
    next_rule_id,
    parse_mined_rules,
    parse_retired_rules,
    retired_rules_path,
    validate_basm_boundary,
)

PROMOTABLE_CANDIDATE_TYPES = frozenset({None, "", "env_procedure", "efficiency_tip"})
EXPERIMENT_STATUSES = ("deferred", "experiment_approved", "experiment_verified")

VALID_REJECTION_REASONS: tuple[str, ...] = (
    "false_positive",
    "episodic_only",
    "duplicate",
    "too_vague",
    "outdated",
    "unspecified",
)

VALID_RETIRE_REASONS: tuple[str, ...] = (
    "consolidated_to_gemini",
    "obsolete",
    "superseded",
    "ineffective",
)


def discover_all_workspaces() -> list[str]:
    workspaces = {os.path.realpath(ROOT_DIR)}
    for staging in glob.glob(f"{ROOT_DIR}/*/.agents/staging/candidates.jsonl") + glob.glob(f"{ROOT_DIR}/*/*/.agents/staging/candidates.jsonl"):
        workspaces.add(os.path.realpath(staging.split("/.agents/")[0]))
    for gemini in glob.glob(f"{ROOT_DIR}/*/GEMINI.md") + glob.glob(f"{ROOT_DIR}/*/*/GEMINI.md"):
        workspaces.add(os.path.realpath(os.path.dirname(gemini)))
    for agents_dir in glob.glob(f"{ROOT_DIR}/*/.agents") + glob.glob(f"{ROOT_DIR}/*/*/.agents"):
        workspaces.add(os.path.realpath(os.path.dirname(agents_dir)))
    return sorted(workspaces)


def load_candidates(staging_file: str) -> list[dict[str, Any]]:
    if not os.path.exists(staging_file):
        return []
    items: list[dict[str, Any]] = []
    with open(staging_file, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                try:
                    items.append(json.loads(line))
                except Exception:
                    pass
    return items


def save_candidates(staging_file: str, items: list[dict[str, Any]], *, locked: bool = False) -> None:
    if locked:
        lines = "".join(json.dumps(it) + "\n" for it in items)
        atomic_write_text(staging_file, lines)
    else:
        atomic_write_jsonl(staging_file, items)


def list_candidates(items: list[dict[str, Any]], ws_name: str = "") -> int:
    pending = [c for c in items if c.get("status") == "pending_human_review"]
    prefix = f"[{ws_name}] " if ws_name else ""
    print(f"{prefix}Total staged: {len(items)} | Pending review: {len(pending)}")
    if not pending:
        print(f"{prefix}No pending candidates.")
        return 0
    for i, c in enumerate(pending, 1):
        cid = (c.get("conversation_id") or "")[:8]
        cid_tag = f" | Conv: {cid} Step: {c.get('stepIndex')}" if cid else ""
        print(f"  [{i}] {c.get('timestamp')}{cid_tag} | Rule: {c.get('matchedRule')}")
        print(f"      Raw input: {c.get('raw')}")
    return len(pending)


def _is_caller_in_personal(caller_cwd: str | None = None) -> bool:
    caller_real = os.path.realpath(caller_cwd or os.getcwd())
    personal_canon = os.path.realpath(PERSONAL_DIR)
    return caller_real == personal_canon or caller_real.startswith(personal_canon + os.sep)


def scan_all_workspaces(caller_cwd: str | None = None) -> None:
    personal_canon = os.path.realpath(PERSONAL_DIR)
    in_personal = _is_caller_in_personal(caller_cwd)

    print("=" * 60)
    print("🔍 MULTI-WORKSPACE CANDIDATE LEARNINGS SCAN")
    print("=" * 60)
    total_found = 0
    workspaces = discover_all_workspaces()
    for ws in workspaces:
        ws_real = os.path.realpath(ws)
        staging_file = os.path.join(ws_real, ".agents", "staging", "candidates.jsonl")
        items = load_candidates(staging_file)
        pending = [c for c in items if c.get("status") == "pending_human_review"]
        if not pending:
            continue
        total_found += len(pending)
        if os.path.commonpath([ws_real, personal_canon]) == personal_canon and not in_personal:
            print(
                f"\n🔒 Workspace: {ws_real} ({len(pending)} pending — quarantined; "
                f"review inside {personal_canon} or with --workspace {personal_canon} --list)"
            )
            continue
        print(f"\n📂 Workspace: {ws_real} ({len(pending)} pending):")
        for i, c in enumerate(pending, 1):
            print(f"   [{i}] {c.get('timestamp')} | Rule: {c.get('matchedRule')}")
            print(f"       Raw input: \"{c.get('raw')}\"")
        print(f"   ↳ To promote: python3 {os.path.join(SCRIPTS_DIR, 'promote_candidate.py')} --workspace {ws_real} --promote <idx>")

    if total_found == 0:
        print(f"✓ All {len(workspaces)} workspaces are up to date (0 pending candidates across all workspaces).")
    else:
        print(f"\nTotal pending candidates across all workspaces: {total_found}")
    print("=" * 60)


def _merge_fresh_items(
    staging_file: str,
    caller_items: list[dict[str, Any]],
    updated_targets: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Re-load fresh candidates.jsonl and merge updated_targets by canonical semantic identity."""
    fresh = load_candidates(staging_file)
    if not fresh:
        return caller_items
    by_key = {_dedup_key(t): t for t in updated_targets}
    merged: list[dict[str, Any]] = []
    index_by_key: dict[tuple[Any, ...], int] = {}
    applied_target_keys: set[tuple[Any, ...]] = set()
    for row in fresh:
        k = _dedup_key(row)
        if k in by_key:
            if k not in applied_target_keys:
                applied_target_keys.add(k)
                index_by_key[k] = len(merged)
                merged.append(by_key[k])
            else:
                print(f"[merge] Collapsed duplicate row for updated candidate key {k[0]}:{k[1]}", file=sys.stderr)
            continue
        if k not in index_by_key:
            index_by_key[k] = len(merged)
            merged.append(row)
            continue
        ex_idx = index_by_key[k]
        ex_row = merged[ex_idx]
        ex_status = ex_row.get("status")
        cur_status = row.get("status")
        if ex_status == "pending_human_review" and cur_status == "pending_human_review":
            merged[ex_idx] = merge_pending_candidate(ex_row, row)
            print(f"[merge] Merged duplicate pending candidate {k[0]}:{k[1]}", file=sys.stderr)
        elif ex_status == "promoted" and cur_status == "pending_human_review":
            print(f"[merge] Suppressed duplicate pending candidate already promoted ({k[0]}:{k[1]})", file=sys.stderr)
        elif ex_status == "pending_human_review" and cur_status == "promoted":
            merged[ex_idx] = row
            print(f"[merge] Suppressed duplicate pending candidate already promoted ({k[0]}:{k[1]})", file=sys.stderr)
        elif ex_status == cur_status and ex_status in ("promoted", "rejected"):
            print(f"[merge] Collapsed duplicate terminal ({ex_status}) candidate {k[0]}:{k[1]}", file=sys.stderr)
        else:
            # Fail closed on ambiguous collisions (e.g. rejected vs pending): preserve both for review.
            print(
                f"[merge] Ambiguous identity collision ({ex_status} vs {cur_status}) for {k[0]}:{k[1]}; preserving both.",
                file=sys.stderr,
            )
            merged.append(row)
    for t in updated_targets:
        k = _dedup_key(t)
        if k not in applied_target_keys:
            applied_target_keys.add(k)
            merged.append(t)
    return merged


def promote(
    workspace_dir: str,
    items: list[dict[str, Any]],
    indices: list[int],
    staging_file: str,
    rule_override: str | None = None,
    rule_overrides: list[str] | None = None,
    force: bool = False,
    _locked: bool = False,
    scaffold_skill_flag: bool = False,
) -> bool:
    unique_indices = list(dict.fromkeys(indices))

    cleaned_overrides: list[str] | None = None
    if rule_overrides is not None:
        cleaned_overrides = [str(r or "").strip() for r in rule_overrides]
        if any(not r for r in cleaned_overrides) or len(cleaned_overrides) != len(unique_indices):
            raise ValueError("Number of non-empty --rule overrides must match promoted candidate count.")
    elif rule_override is not None:
        cleaned_single = rule_override.strip()
        if cleaned_single:
            if len(unique_indices) > 1:
                raise ValueError("--rule override can only be used when promoting a single candidate.")
            cleaned_overrides = [cleaned_single]

    def _run_locked() -> bool:
        pending = [c for c in items if c.get("status") == "pending_human_review"]
        rules_file = mined_rules_path(workspace_dir)
        planned: list[tuple[dict[str, Any], str]] = []

        for pos, idx in enumerate(unique_indices):
            if 1 <= idx <= len(pending):
                target = pending[idx - 1]
                ctype = target.get("candidate_type")
                if ctype not in PROMOTABLE_CANDIDATE_TYPES:
                    print(f"Refused candidate [{idx}]: candidate_type '{ctype}' cannot be promoted into mined_rules.md.")
                    return False
                if ctype == "env_procedure" or any(k in target for k in ("positive_boundary", "negative_boundary")):
                    basm_ok, basm_err = validate_basm_boundary(
                        target,
                        target_scope=target.get("target_scope"),
                        expected_revision=target.get("expected_revision"),
                    )
                    if not basm_ok:
                        print(f"Refused candidate [{idx}]: {basm_err}")
                        return False
                if ctype == "env_procedure":
                    default_rule = str(target.get("procedure") or target.get("proposed_rule") or "").strip()
                elif ctype == "efficiency_tip":
                    default_rule = str(target.get("proposed_rule") or "").strip()
                else:
                    default_rule = str(target.get("matchedRule", target.get("raw", ""))).strip()
                final_rule = cleaned_overrides[pos] if cleaned_overrides is not None else default_rule
                planned.append((target, final_rule))
            else:
                print(f"Index {idx} out of range.")

        if not planned:
            return False

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        os.makedirs(os.path.dirname(rules_file), exist_ok=True)
        formatted_lines: list[str] = []
        working_rules: list[dict[str, Any]] = []
        updated_targets: list[dict[str, Any]] = []

        with file_lock(rules_file):
            existing_rules = parse_mined_rules(workspace_dir)
            retired_rules = parse_retired_rules(workspace_dir)
            fresh_for_ids = load_candidates(staging_file)
            historical_ids = [
                str(it.get("promoted_rule_id") or "")
                for it in (items + fresh_for_ids)
                if it.get("promoted_rule_id")
            ]
            working_rules = list(existing_rules)

            for pos, (target, final_rule) in enumerate(planned):
                idx = unique_indices[pos]
                ctype = target.get("candidate_type")
                if ctype == "env_procedure":
                    default_rule = str(target.get("procedure") or target.get("proposed_rule") or "").strip()
                elif ctype == "efficiency_tip":
                    default_rule = str(target.get("proposed_rule") or "").strip()
                else:
                    default_rule = str(target.get("matchedRule", target.get("raw", ""))).strip()
                raw_cid = str(target.get("conversation_id") or "").strip()
                has_real_source = bool(raw_cid) and target.get("stepIndex") is not None
                cid_short = raw_cid[:8] if raw_cid else "legacy"
                step_idx = target.get("stepIndex") if target.get("stepIndex") is not None else 0
                source_key = f"{cid_short}:{step_idx}"

                existing_by_src = (
                    next((r for r in working_rules if r.get("source") == source_key), None)
                    if has_real_source
                    else None
                )
                tip_key = str(target.get("tip_key") or "").strip() if ctype in ("efficiency_tip", "env_procedure") else ""
                active_rule_ids = {r.get("id") for r in working_rules}
                existing_by_tip = None
                if tip_key and existing_by_src is None:
                    existing_by_tip = next(
                        (
                            r
                            for r in working_rules
                            if f"detector: {tip_key})" in str(r.get("raw_line") or "")
                            or f"detector: {tip_key} " in str(r.get("raw_line") or "")
                        ),
                        None,
                    )
                    if existing_by_tip is None:
                        target_key = _dedup_key(target)
                        promoted_row = next(
                            (
                                it
                                for it in fresh_for_ids
                                if it.get("status") == "promoted"
                                and _dedup_key(it) == target_key
                                and it.get("promoted_rule_id") in active_rule_ids
                            ),
                            None,
                        )
                        if promoted_row is not None:
                            existing_by_tip = next(
                                (r for r in working_rules if r.get("id") == promoted_row.get("promoted_rule_id")),
                                None,
                            )
                existing_match = existing_by_src or existing_by_tip
                if existing_match is not None:
                    target["status"] = "promoted"
                    target["promoted_at"] = now_iso
                    target["promoted_rule_id"] = existing_match["id"]
                    target["promoted_rule"] = existing_match["text"]
                    target["was_edited"] = cleaned_overrides is not None and final_rule != default_rule
                    updated_targets.append(target)
                    continue

                if not force:
                    conflicts = find_redundant_matches(final_rule, workspace_dir, root_dir=ROOT_DIR)
                    if conflicts:
                        top = conflicts[0]
                        print(
                            f"Blocked candidate [{idx}] due to redundancy ({top['similarity']:.2f} overlap with "
                            f"{top['location']} {top['id']}): \"{top['text'][:100]}\". Pass --force to override."
                        )
                        return False

                rid = next_rule_id(working_rules, retired_rules=retired_rules, extra_ids=historical_ids)
                det_id = str(target.get("detector_id") or "legacy")
                line = format_rule_line(
                    rid,
                    final_rule,
                    promoted_date=now_iso,
                    source=source_key,
                    detector=det_id,
                )
                formatted_lines.append(line)
                working_rules.append({"id": rid, "source": source_key, "text": final_rule, "raw_line": line, "chars": len(line)})
                historical_ids.append(rid)

                target["status"] = "promoted"
                target["promoted_at"] = now_iso
                target["promoted_rule_id"] = rid
                target["promoted_rule"] = final_rule
                target["was_edited"] = cleaned_overrides is not None and final_rule != default_rule
                if ctype == "env_procedure" and tip_key:
                    from agy_toolkit.env_memory import mark_env_procedure_promoted
                    from agy_toolkit.miner_core import compute_procedure_fingerprint

                    proc_fp = str(target.get("procedure_fingerprint") or compute_procedure_fingerprint(target))
                    mark_env_procedure_promoted(
                        workspace_dir,
                        tip_key,
                        promoted_at=now_iso,
                        procedure_fingerprint=proc_fp,
                    )
                if scaffold_skill_flag and target.get("candidate_type") == "efficiency_tip" and target.get("skill_name"):
                    from agy_toolkit.efficiency_advisor import scaffold_skill

                    skill_path = scaffold_skill(
                        workspace_dir,
                        str(target["skill_name"]),
                        str(target.get("matchedRule", "")),
                        final_rule,
                    )
                    target["scaffolded_skill_path"] = skill_path
                    print(f"Scaffolded skill file: {skill_path}")
                updated_targets.append(target)

            if formatted_lines:
                existing_text = ""
                if os.path.exists(rules_file):
                    with open(rules_file, "r", encoding="utf-8") as f:
                        existing_text = f.read()
                if not existing_text.strip():
                    prefix = "" if has_gemini_include(workspace_dir) else "---\ntrigger: always_on\n---\n\n"
                    existing_text = (
                        f"{prefix}# Validated Workspace Rules & Guardrails: {os.path.basename(workspace_dir)}\n"
                        "# NOTE: Rules here are promoted only after human verification. Staged candidates reside in candidates.jsonl.\n"
                    )
                if not existing_text.endswith("\n"):
                    existing_text += "\n"
                new_content = existing_text + "\n" + "\n".join(formatted_lines) + "\n"
                atomic_write_text(rules_file, new_content)

        merged_items = _merge_fresh_items(staging_file, items, updated_targets)
        save_candidates(staging_file, merged_items, locked=True)
        print(f"Successfully promoted {len(formatted_lines)} rule(s) to {rules_file}")

        est_tokens = estimate_rules_tokens(working_rules)
        if len(working_rules) > MAX_INJECTED_RULES or est_tokens > DEFAULT_TOKEN_BUDGET:
            print(
                f"Warning: {rules_file} now has {len(working_rules)} active rules (~{est_tokens} est. tokens), "
                f"exceeding budget ({MAX_INJECTED_RULES} rules / {DEFAULT_TOKEN_BUDGET} tokens). Consider retiring or consolidating."
            )
        return True

    if _locked:
        return _run_locked()
    with file_lock(staging_file):
        return _run_locked()


def reject(
    items: list[dict[str, Any]],
    indices: list[int],
    staging_file: str,
    reason: str = "unspecified",
    _locked: bool = False,
) -> None:
    if reason not in VALID_REJECTION_REASONS:
        raise ValueError(f"Invalid rejection reason '{reason}'. Valid options: {', '.join(VALID_REJECTION_REASONS)}")

    def _run_locked() -> None:
        pending = [c for c in items if c.get("status") == "pending_human_review"]
        unique_indices = list(dict.fromkeys(indices))
        rejected_targets: list[dict[str, Any]] = []
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        ws_for_tip = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(staging_file))))
        for idx in unique_indices:
            if 1 <= idx <= len(pending):
                target = pending[idx - 1]
                target["status"] = "rejected"
                target["rejected_at"] = now_iso
                target["rejection_reason"] = reason
                if target.get("candidate_type") == "efficiency_tip":
                    from agy_toolkit.efficiency_advisor import record_dismissed_tip

                    record_dismissed_tip(ws_for_tip, target, reason=reason)
                rejected_targets.append(target)
            else:
                print(f"Index {idx} out of range.")
        if rejected_targets:
            merged_items = _merge_fresh_items(staging_file, items, rejected_targets)
            save_candidates(staging_file, merged_items, locked=True)
            print(f"Rejected {len(rejected_targets)} candidate(s) (reason: {reason}).")

    if _locked:
        _run_locked()
    else:
        with file_lock(staging_file):
            _run_locked()


def transition_candidate_status(
    items: list[dict[str, Any]],
    indices: list[int],
    staging_file: str,
    new_status: str,
) -> int:
    """Transition pending/experiment candidates to deferred, experiment_approved, or experiment_verified."""
    if new_status not in EXPERIMENT_STATUSES:
        raise ValueError(f"Unsupported status '{new_status}'. Expected one of {EXPERIMENT_STATUSES}")
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    updated: list[dict[str, Any]] = []
    with file_lock(staging_file):
        eligible = [c for c in items if c.get("status") in ("pending_human_review", "deferred", "experiment_approved")]
        for idx in list(dict.fromkeys(indices)):
            if 1 <= idx <= len(eligible):
                target = eligible[idx - 1]
                target["status"] = new_status
                target[f"{new_status}_at"] = now_iso
                updated.append(target)
        if updated:
            merged = _merge_fresh_items(staging_file, items, updated)
            save_candidates(staging_file, merged, locked=True)
    return len(updated)


def retire_rule(workspace_dir: str, rule_id: str, reason: str) -> bool:
    if reason not in VALID_RETIRE_REASONS:
        raise ValueError(f"Invalid retire reason '{reason}'. Valid options: {', '.join(VALID_RETIRE_REASONS)}")

    target_id = rule_id.strip().upper()
    rules_file = mined_rules_path(workspace_dir)
    retired_file = retired_rules_path(workspace_dir)
    if not os.path.exists(rules_file):
        print(f"No mined_rules.md found at {rules_file}.")
        return False

    rules = parse_mined_rules(workspace_dir)
    match_rule = next((r for r in rules if r["id"].upper() == target_id), None)
    if not match_rule:
        print(f"Rule {target_id} not found in {rules_file}.")
        return False

    # 1. Write to retired_rules.md idempotently BEFORE deleting from mined_rules.md
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    promoted_meta = match_rule.get("promoted_at") or "unknown"
    source_meta = match_rule.get("source") or "legacy"
    detector_meta = match_rule.get("detector") or "legacy"
    retired_entry = (
        f"- **[{match_rule['id']}]** *(retired: {now_iso} | reason: {reason} | "
        f"promoted: {promoted_meta} | source: {source_meta} | detector: {detector_meta})* {match_rule['text']}"
    )
    os.makedirs(os.path.dirname(retired_file), exist_ok=True)
    with file_lock(retired_file):
        existing_ret = ""
        if os.path.exists(retired_file):
            with open(retired_file, "r", encoding="utf-8") as f:
                existing_ret = f.read()
        already_retired = any(r["id"].upper() == target_id for r in parse_retired_rules(workspace_dir))
        if not already_retired:
            if not existing_ret.strip():
                existing_ret = f"# Retired Workspace Rules: {os.path.basename(workspace_dir)}\n"
            if not existing_ret.endswith("\n"):
                existing_ret += "\n"
            atomic_write_text(retired_file, existing_ret + retired_entry + "\n")

    # 2. Remove from mined_rules.md
    with file_lock(rules_file):
        with open(rules_file, "r", encoding="utf-8") as f:
            raw_lines = f.read().splitlines()
        removed = False
        kept_lines: list[str] = []
        for ln in raw_lines:
            if not removed and ln.strip() == match_rule["raw_line"]:
                removed = True
                continue
            kept_lines.append(ln)
        if not removed:
            print(f"Rule {target_id} line no longer present in {rules_file}.")
            return False
        atomic_write_text(rules_file, "\n".join(kept_lines).rstrip() + "\n")

    print(f"Retired {match_rule['id']} to {retired_file} (reason: {reason}).")
    return True


def compute_online_stats(
    workspace_filter: str | None = None,
    caller_cwd: str | None = None,
) -> dict[str, Any]:
    """Aggregate online promotion, episodic rejection, and edit rates per detector_id."""
    personal_canon = os.path.realpath(PERSONAL_DIR)
    in_personal = _is_caller_in_personal(caller_cwd)

    if workspace_filter:
        ws_real = os.path.realpath(workspace_filter)
        if os.path.commonpath([ws_real, personal_canon]) == personal_canon and not in_personal:
            workspaces: list[str] = []
        else:
            workspaces = [ws_real]
    else:
        workspaces = [
            ws for ws in discover_all_workspaces()
            if in_personal or os.path.commonpath([os.path.realpath(ws), personal_canon]) != personal_canon
        ]

    per_detector: dict[str, dict[str, int]] = defaultdict(lambda: {
        "total": 0,
        "pending": 0,
        "promoted": 0,
        "rejected": 0,
        "edited": 0,
        "episodic_only": 0,
    })

    for ws in workspaces:
        staging_file = os.path.join(os.path.realpath(ws), ".agents", "staging", "candidates.jsonl")
        for item in load_candidates(staging_file):
            if item.get("candidate_type") in ("efficiency_tip", "env_procedure"):
                continue
            det = str(item.get("detector_id") or "legacy_unknown")
            status = item.get("status")
            bucket = per_detector[det]
            bucket["total"] += 1
            if status == "pending_human_review":
                bucket["pending"] += 1
            elif status == "promoted":
                bucket["promoted"] += 1
                if item.get("was_edited") is True:
                    bucket["edited"] += 1
            elif status == "rejected":
                bucket["rejected"] += 1
                if item.get("rejection_reason") == "episodic_only":
                    bucket["episodic_only"] += 1

    def _finalize(counts: dict[str, int]) -> dict[str, Any]:
        decided = counts["promoted"] + counts["rejected"]
        return {
            **counts,
            "decided": decided,
            "promotion_rate": round(counts["promoted"] / decided, 4) if decided else 0.0,
            "episodic_reject_rate": round(counts["episodic_only"] / decided, 4) if decided else 0.0,
            "edit_rate": round(counts["edited"] / counts["promoted"], 4) if counts["promoted"] else 0.0,
        }

    overall_counts = {k: sum(d[k] for d in per_detector.values()) for k in ("total", "pending", "promoted", "rejected", "edited", "episodic_only")}
    return {
        "workspaces_scanned": len(workspaces),
        "quarantined_personal_excluded": (not in_personal) and (workspace_filter is None or os.path.realpath(workspace_filter) == personal_canon),
        "overall": _finalize(overall_counts),
        "per_detector": {det: _finalize(counts) for det, counts in sorted(per_detector.items())},
    }


def main() -> None:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--workspace", default=None, help="Workspace directory (defaults to current directory)")
    parser.add_argument("--all-workspaces", action="store_true", help="Scan all registered workspaces")
    parser.add_argument("--list", action="store_true", help="List staged candidates")
    parser.add_argument("--promote", type=int, nargs="+", help="1-based index(es) of pending candidate(s) to promote")
    parser.add_argument("--promote-all", action="store_true", help="Promote all pending candidates (requires --rule for each)")
    parser.add_argument("--rule", action="append", default=None, help="Normalized rule text (required for --promote / --promote-all; repeat for multiple indices)")
    parser.add_argument("--force", action="store_true", help="Bypass pre-promotion redundancy check")
    parser.add_argument("--scaffold-skill", action="store_true", help="Scaffold .agents/skills/<name>/SKILL.md when promoting a skill tip")
    parser.add_argument("--reject", type=int, nargs="+", help="1-based index(es) of pending candidate(s) to reject")
    parser.add_argument("--retire", default=None, help="Retire active rule ID (e.g. R-001) to retired_rules.md")
    parser.add_argument("--reason", default=None, help="Reason enum for --reject or --retire")
    parser.add_argument("--stats", action="store_true", help="Show online promotion/rejection/edit rates per detector_id")
    parser.add_argument("--json", action="store_true", help="Emit JSON for --stats")
    args = parser.parse_args()

    if args.stats:
        stats = compute_online_stats(workspace_filter=args.workspace)
        if args.json:
            print(json.dumps(stats, indent=2))
        else:
            ov = stats["overall"]
            print(f"Online Candidate Feedback Stats (workspaces={stats['workspaces_scanned']})")
            print(
                f"Overall: total={ov['total']} decided={ov['decided']} promoted={ov['promoted']} "
                f"rejected={ov['rejected']} promo_rate={ov['promotion_rate']:.1%} "
                f"episodic_reject={ov['episodic_reject_rate']:.1%} edit_rate={ov['edit_rate']:.1%}"
            )
            for det, d in stats["per_detector"].items():
                print(
                    f"  {det}: total={d['total']} decided={d['decided']} "
                    f"promo_rate={d['promotion_rate']:.1%} episodic_reject={d['episodic_reject_rate']:.1%} "
                    f"edit_rate={d['edit_rate']:.1%}"
                )
        return

    if args.all_workspaces:
        scan_all_workspaces()
        return

    target_ws = os.path.realpath(args.workspace or os.getcwd())
    if args.retire is not None:
        if not args.reason:
            parser.error(f"--retire requires --reason ({', '.join(VALID_RETIRE_REASONS)})")
        if args.reason not in VALID_RETIRE_REASONS:
            parser.error(f"Invalid --reason '{args.reason}' for --retire. Choose from: {', '.join(VALID_RETIRE_REASONS)}")
        ok = retire_rule(target_ws, args.retire, args.reason)
        if not ok:
            sys.exit(1)
        return

    staging_file = os.path.join(target_ws, ".agents", "staging", "candidates.jsonl")

    if args.list:
        items = load_candidates(staging_file)
        count = list_candidates(items, os.path.basename(target_ws))
        if count == 0 and not args.workspace:
            print("\nScanning all registered workspaces...")
            scan_all_workspaces()
    elif args.promote_all:
        with file_lock(staging_file):
            items = load_candidates(staging_file)
            pending = [c for c in items if c.get("status") == "pending_human_review"]
            overrides = [r.strip() for r in (args.rule or []) if r and r.strip()]
            if not pending:
                print("No pending candidates to promote.")
                return
            if len(overrides) != len(pending):
                parser.error(
                    f"--promote-all requires explicit --rule overrides for all {len(pending)} pending candidate(s); "
                    f"got {len(overrides)}."
                )
            promote(
                target_ws,
                items,
                list(range(1, len(pending) + 1)),
                staging_file,
                rule_overrides=overrides,
                force=args.force,
                _locked=True,
                scaffold_skill_flag=args.scaffold_skill,
            )
    elif args.promote is not None:
        unique_prom = list(dict.fromkeys(args.promote))
        overrides = [r.strip() for r in (args.rule or []) if r and r.strip()]
        if len(overrides) != len(unique_prom):
            parser.error(
                f"--promote requires a non-empty --rule override for each candidate index "
                f"(expected {len(unique_prom)}, got {len(overrides)})."
            )
        with file_lock(staging_file):
            items = load_candidates(staging_file)
            promote(
                target_ws,
                items,
                unique_prom,
                staging_file,
                rule_overrides=overrides,
                force=args.force,
                _locked=True,
                scaffold_skill_flag=args.scaffold_skill,
            )
    elif args.reject is not None:
        rej_reason = args.reason or "unspecified"
        if rej_reason not in VALID_REJECTION_REASONS:
            parser.error(f"Invalid --reason '{rej_reason}' for --reject. Choose from: {', '.join(VALID_REJECTION_REASONS)}")
        with file_lock(staging_file):
            items = load_candidates(staging_file)
            reject(items, args.reject, staging_file, reason=rej_reason, _locked=True)
    else:
        items = load_candidates(staging_file)
        count = list_candidates(items, os.path.basename(target_ws))
        if count == 0 and not args.workspace:
            print("\nScanning all registered workspaces...")
            scan_all_workspaces()


if __name__ == "__main__":
    main()
