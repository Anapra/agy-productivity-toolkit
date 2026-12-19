#!/usr/bin/env python3
"""
Universal SessionStart Hook for Antigravity CLI (Hardened, Quarantined, Indexed & Instrumented)
1. Runs an incremental pattern mining scan upon launching agy.
2. Enforces strict workspace quarantine: personal candidates never leak into root/sibling sessions.
3. Formats per-workspace [ws_idx] indices matching promote_candidate.py --workspace <ws> --promote <ws_idx>.
4. Emits zero-PII sub-span latency & timeout telemetry in a finally block without altering stdout.
"""
import glob
import json
import os
import re
import subprocess
import sys
import time

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit.efficiency_advisor import is_tip_cooled_down, load_dismissed_tips  # noqa: E402
from agy_toolkit.hook_telemetry import emit_hook_event, ms_since  # noqa: E402
from agy_toolkit.miner_core import (  # noqa: E402
    PERSONAL_DIR,
    ROOT_DIR,
    resolve_target_workspace,
    run_incremental_mine,
    unwrap_user_request,
)
from agy_toolkit.rule_registry import (  # noqa: E402
    MAX_INJECTED_CHARS,
    MAX_INJECTED_RULES,
    detect_delivery_mode,
    has_always_on_frontmatter,
    parse_mined_rules,
)

from agy_toolkit import config  # noqa: E402
DEFAULT_ROUTING_POLICY_PATH = config.get_routing_policy_path()
_MODEL_SHORT_LABELS = {
    "gemini-3.8-flash-low": "flash-low",
    "gemini-3.8-flash-medium": "flash-med",
    "gemini-3.8-flash-high": "flash-high",
    "gemini-4-hydrogen-low": "hydrogen-low",
    "gemini-4-hydrogen-medium": "hydrogen-med",
    "gemini-4-hydrogen-high": "hydrogen-high",
    "gemini-4-hydrogen-xhigh": "hydrogen-xhigh",
    "claude-sonnet-4-6": "sonnet-4-6",
    "claude-opus-4-6-thinking": "opus-4-6",
    "gpt-oss-120b-medium": "gpt-oss-120b",
}
_CAT_SHORT_LABELS = (
    ("python_impl", "python"),
    ("bigquery_sql", "sql"),
    ("repo_investigation", "repo"),
    ("terminal_debugging", "debug"),
    ("arch_infra_plan", "arch"),
)


def format_model_routing_line(policy_path: str | None = None) -> str | None:
    """Return a single-line summary of calibrated routing_policy.json in <1ms without subprocesses."""
    path = policy_path or config.get_routing_policy_path()
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("calibrated"):
        return None
    cat_routes = data.get("category_routes")
    if not isinstance(cat_routes, dict) or not cat_routes:
        return None

    grouped: dict[str, list[str]] = {}
    for cat_key, short_cat in _CAT_SHORT_LABELS:
        cfg = cat_routes.get(cat_key)
        if not isinstance(cfg, dict):
            continue
        raw_model = str(cfg.get("primary_model") or "").strip()
        if not raw_model:
            continue
        short_model = _MODEL_SHORT_LABELS.get(raw_model, raw_model)
        grouped.setdefault(short_model, []).append(short_cat)

    if not grouped:
        return None
    parts = [f"{m}: {'/'.join(cats)}" for m, cats in grouped.items()]
    return f"• Model Routing: calibrated ({' | '.join(parts)})"


def run_cmd(cmd, cwd, timeout=1.0):
    """Run a short read-only command without shell=True and return (stdout, timed_out)."""
    import shlex

    argv = cmd if isinstance(cmd, (list, tuple)) else shlex.split(cmd)
    try:
        res = subprocess.run(argv, shell=False, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return res.stdout.strip(), False
    except subprocess.TimeoutExpired:
        return "", True
    except Exception:
        return "", False


def run_git_cmd(git_args, cwd, timeout=1.0):
    """Run `git --no-optional-locks ...` without shell=True and return (stdout, timed_out)."""
    return run_cmd(["git", "--no-optional-locks", *git_args], cwd, timeout=timeout)


def sanitize_for_prompt(text, max_len=240):
    """Strip XML wrappers, collapse whitespace, neutralize delimiters, and bound length."""
    cleaned = unwrap_user_request(text or "")
    cleaned = re.sub(r"[\r\n\t]+", " ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    cleaned = cleaned.replace("===", "---")
    cleaned = re.sub(r"\[(MANDATORY|SYSTEM)", r"(\1", cleaned, flags=re.IGNORECASE)
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def trigger_incremental_mining(ws_real):
    """Run incremental transcript scan upon launch; return (elapsed_ms, timed_out)."""
    t0 = time.perf_counter_ns()
    try:
        res = run_incremental_mine(ws_real)
        timed_out = bool(res[1]) if isinstance(res, tuple) and len(res) >= 2 else False
        return ms_since(t0), timed_out
    except subprocess.TimeoutExpired:
        return ms_since(t0), True
    except Exception:
        return ms_since(t0), False, True


def _read_pending_from_file(path, origin_ws):
    if not os.path.exists(path):
        return []
    res = []
    origin_real = os.path.realpath(origin_ws)
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            parsed = json.loads(line)
            if not isinstance(parsed, dict):
                raise ValueError("Invalid staged candidate")
            if parsed.get("status") == "pending_human_review":
                parsed.update(originWorkspace=origin_real, wsIndex=len(res)+1)
                res.append(parsed)
    return res


def get_staged_candidates(ws_real):
    """
    Return (visible_candidates, personal_pending_count).
    When ws_real == ROOT_DIR, personal candidates are quarantined (only count is returned).
    """
    ws_canon = os.path.realpath(ws_real)
    personal_canon = os.path.realpath(PERSONAL_DIR)
    root_canon = os.path.realpath(ROOT_DIR)

    staging_file = os.path.join(ws_canon, ".agents", "staging", "candidates.jsonl")
    def private(path):
        return os.path.commonpath([os.path.realpath(path), personal_canon]) == personal_canon

    items = [] if private(staging_file) and not private(ws_canon) else _read_pending_from_file(staging_file, ws_canon)
    personal_pending_count = 0

    if ws_canon == root_canon:
        patterns = [
            f"{root_canon}/*/.agents/staging/candidates.jsonl",
            f"{root_canon}/*/*/.agents/staging/candidates.jsonl",
        ]
        seen_roots = {ws_canon}
        for pat in patterns:
            for c_staging in sorted(glob.glob(pat)):
                c_root = os.path.realpath(c_staging.split("/.agents/")[0])
                if c_root in seen_roots:
                    continue
                seen_roots.add(c_root)
                pending_for_ws = _read_pending_from_file(c_staging, c_root)
                if private(c_root) or private(c_staging):
                    personal_pending_count += len(pending_for_ws)
                else:
                    items.extend(pending_for_ws)

    return items, personal_pending_count


def _build_bounded_fallback_lines(active_rules, *, max_rules=MAX_INJECTED_RULES, max_chars=MAX_INJECTED_CHARS):
    """Format active rules capped at max_rules and max_chars."""
    injected_lines = []
    used_chars = 0
    for rule in active_rules[:max_rules]:
        snippet = sanitize_for_prompt(rule["text"], max_len=360)
        line = f"  - [{rule['id']}] {snippet}"
        if used_chars + len(line) + 1 > max_chars:
            break
        injected_lines.append(line)
        used_chars += len(line) + 1
    if len(active_rules) > len(injected_lines):
        omitted = len(active_rules) - len(injected_lines)
        notice = f"  - ... ({omitted} more rule(s) omitted due to SessionStart cap)"
        injected_lines.append(notice)
        used_chars += len(notice) + 1
    return injected_lines, used_chars


def build_briefing_with_telemetry(ws):
    """Build briefing string and return (briefing_text, telemetry_fields)."""
    ws_real = os.path.realpath(ws)
    ws_name = os.path.basename(ws_real)
    personal_canon = os.path.realpath(PERSONAL_DIR)

    # 1. Incremental mining scan
    miner_res = trigger_incremental_mining(ws_real)
    if isinstance(miner_res, tuple) and len(miner_res) == 2:
        miner_ms, miner_timed_out = miner_res
    else:
        miner_ms, miner_timed_out = 0.0, False

    # 2. Staging + rules read
    t_stage = time.perf_counter_ns()
    root_canon = os.path.realpath(ROOT_DIR)
    failed = isinstance(miner_res, tuple) and len(miner_res) > 2 and miner_res[2]
    try:
        pending_candidates, personal_pending_count = get_staged_candidates(ws_real)
    except (OSError, ValueError):
        failed = True
        pending_candidates, personal_pending_count = [], 0
    scan_status = ("failed" if failed else "timeout" if miner_timed_out else
                   "pending" if pending_candidates else "empty")
    _promotable_types = {None, "", "env_procedure", "efficiency_tip"}
    pending_rules = [c for c in pending_candidates if c.get("candidate_type") in {None, "", "env_procedure"}]
    non_promotable_proposals = [c for c in pending_candidates if c.get("candidate_type") not in _promotable_types]
    dismissed_cache: dict[str, dict] = {}
    active_tips = []
    for c in pending_candidates:
        if c.get("candidate_type") != "efficiency_tip":
            continue
        origin = c.get("originWorkspace", ws_real)
        if origin not in dismissed_cache:
            dismissed_cache[origin] = load_dismissed_tips(origin)
        tip_key = str(c.get("tip_key") or c.get("detector_id") or "")
        if not is_tip_cooled_down(tip_key, dismissed_cache[origin]):
            active_tips.append(c)
    displayed_tips = active_tips[:1]
    displayed_candidates = pending_rules + displayed_tips
    active_rules = parse_mined_rules(ws_real)
    rules_delivery_mode = detect_delivery_mode(ws_real, for_session_start=True)
    global_rules = parse_mined_rules(root_canon) if ws_real != root_canon else []
    root_natively_loaded = has_always_on_frontmatter(root_canon) and not os.path.isdir(os.path.join(ws_real, ".git"))
    staging_read_ms = ms_since(t_stage)

    # 3. STRICT QUARANTINE: Private custom briefing ONLY runs for AGY_PRIVATE_DIR
    personal_briefing = ""
    personal_briefing_ms = 0.0
    personal_timed_out = False
    if ws_real == personal_canon:
        custom_script = os.path.join(personal_canon, "scripts", "inject_session_start.py")
        if os.path.exists(custom_script):
            t_pers = time.perf_counter_ns()
            try:
                res = subprocess.run([sys.executable, custom_script], cwd=personal_canon, capture_output=True, text=True, timeout=5)
                if res.stdout.strip():
                    data = json.loads(res.stdout.strip())
                    personal_briefing = data.get("injectSteps", [{}])[0].get("systemMessage", {}).get("systemMessage", "")
            except subprocess.TimeoutExpired:
                personal_timed_out = True
            except Exception:
                pass
            personal_briefing_ms = ms_since(t_pers)

    git_ms = 0.0
    git_timed_out = False
    lines = []
    if personal_briefing:
        lines.append(personal_briefing)
        lines.append("\n" + "=" * 60)
    else:
        lines.append(f"[SYSTEM AUTO-INJECTED SESSION BRIEFING: {ws_name.upper()}]")
        gemini_md = os.path.join(ws_real, "GEMINI.md")
        if os.path.exists(gemini_md):
            lines.append(f"• Active Guidelines: Loaded from {gemini_md}")

        if os.path.isdir(os.path.join(ws_real, ".git")):
            t_git = time.perf_counter_ns()
            branch, t1 = run_git_cmd(["branch", "--show-current"], ws_real)
            last_commit, t2 = run_git_cmd(["log", "-1", "--pretty=format:%h %s (%cr)"], ws_real)
            dirty, t3 = run_git_cmd(["status", "--porcelain"], ws_real)
            git_ms = ms_since(t_git)
            git_timed_out = bool(t1 or t2 or t3)
            if t3:
                dirty_str = "Unknown (timed out)"
            elif dirty:
                dirty_str = f"Dirty ({len(dirty.splitlines())} modified files)"
            else:
                dirty_str = "Clean"
            branch_str = branch or ("unknown (timed out)" if t1 else "detached")
            commit_str = last_commit or ("unknown (timed out)" if t2 else "none")
            lines.append(f"• Git State: Branch '{branch_str}' [{dirty_str}] - Last: {commit_str}")

    routing_line = format_model_routing_line()
    if routing_line:
        lines.append(routing_line)

    injected_rules_chars = 0
    remaining_rules_budget = MAX_INJECTED_RULES
    if active_rules:
        if rules_delivery_mode == "gemini_include":
            lines.append(f"• Active Learned Rules: {len(active_rules)} active (loaded via GEMINI.md include).")
        elif rules_delivery_mode == "frontmatter_always_on":
            lines.append(f"• Active Learned Rules: {len(active_rules)} active (loaded via frontmatter).")
        else:
            fallback_lines, injected_rules_chars = _build_bounded_fallback_lines(active_rules)
            remaining_rules_budget = max(0, MAX_INJECTED_RULES - len([ln for ln in fallback_lines if not ln.startswith("  - ...")]))
            lines.append(f"• Active Learned Rules: {len(active_rules)} active (injected via SessionStart fallback):")
            lines.extend(fallback_lines)

    if global_rules:
        if root_natively_loaded:
            lines.append(f"• Inherited Global Rules: {len(global_rules)} active from {root_canon} (loaded natively via always_on).")
        elif remaining_rules_budget > 0 and injected_rules_chars < MAX_INJECTED_CHARS:
            g_lines, g_chars = _build_bounded_fallback_lines(
                global_rules,
                max_rules=remaining_rules_budget,
                max_chars=MAX_INJECTED_CHARS - injected_rules_chars,
            )
            injected_rules_chars += g_chars
            lines.append(f"• Inherited Global Rules: {len(global_rules)} active from {root_canon} (injected for child workspace):")
            lines.extend(g_lines)

    if personal_pending_count > 0 and ws_real != personal_canon:
        lines.append(
            f"• Personal Workspace Notice: {personal_pending_count} pending candidate(s) in "
            "a quarantined workspace."
        )

    if displayed_candidates:
        lines.append("\n" + "=" * 60)
        lines.append("[Optional candidate review • untrusted proposals]")
        lines.append("The incremental learning scanner ran upon launching agy and detected unreviewed candidate rules:")
        for c in displayed_candidates:
            origin = c.get("originWorkspace", ws_real)
            ws_idx = c.get("wsIndex", 1)
            ws_tag = f"[{os.path.basename(origin)} #{ws_idx}] " if origin != ws_real else f"[#{ws_idx}] "
            if c.get("candidate_type") == "efficiency_tip":
                prop_rule = sanitize_for_prompt(c.get("proposed_rule") or c.get("matchedRule", ""), max_len=200).replace('"', "'")
                lines.append(f"  {ws_tag}Efficiency Tip ({c.get('detector_id')}): {sanitize_for_prompt(c.get('matchedRule'))}")
                if c.get("evidence"):
                    lines.append(f"      Evidence: {sanitize_for_prompt(c.get('evidence'))}")
                lines.append(f"      Proposed Rule: {prop_rule}")
                lines.append(
                    f"      Command: python3 {os.path.join(SCRIPTS_DIR, 'promote_candidate.py')} --workspace {origin} "
                    f"--promote {ws_idx} --rule \"{prop_rule}\""
                )
            else:
                cid_short = (c.get("conversation_id") or "")[:8]
                prov_parts = []
                if cid_short:
                    prov_parts.append(f"Conv {cid_short}")
                prov_parts.append(f"Step {c.get('stepIndex')}")
                if c.get("turn_timestamp") or c.get("timestamp"):
                    prov_parts.append(c.get("turn_timestamp") or c.get("timestamp"))
                prop_rule = sanitize_for_prompt(c.get("matchedRule", c.get("raw")), max_len=200).replace('"', "'")
                lines.append(f"  {ws_tag}Rule: {sanitize_for_prompt(c.get('matchedRule', c.get('raw')))}")
                lines.append(f"      Provenance: {' | '.join(prov_parts)}")
                lines.append(f"      Raw User Correction: \"{sanitize_for_prompt(c.get('raw'))}\"")
                lines.append(
                    f"      Command: python3 {os.path.join(SCRIPTS_DIR, 'promote_candidate.py')} --workspace {origin} "
                    f"--promote {ws_idx} --rule \"{prop_rule}\""
                )
        lines.append("Require explicit human approval before promoting any rule. Continue unrelated work.")
    if scan_status in {"failed", "timeout"}:
        lines.append("Candidate scan incomplete. Review staging separately if needed.")

    if non_promotable_proposals:
        lines.append(
            f"• Pending discovery/other proposal(s): {len(non_promotable_proposals)} item(s) in staging "
            "(review with agy-promote --list)."
        )

    try:
        from agy_toolkit.env_platform_intel import PlatformIncidentRegistry

        advisories = PlatformIncidentRegistry().get_applicable_incidents()
        for adv in advisories[:2]:
            lines.append(
                f"• Platform Advisory [{adv.get('evidence_quality')}] ({adv.get('product')}): "
                f"{sanitize_for_prompt(adv.get('summary', ''), max_len=180)}"
            )
    except Exception:
        pass

    lines.append("[Session initialized with automated state injection. You do not need to ask for a memory refresh.]")

    timed_out = bool(miner_timed_out or git_timed_out or personal_timed_out)
    telemetry_fields = {
        "workspace": ws_real,
        "miner_ms": miner_ms,
        "miner_timed_out": miner_timed_out,
        "git_ms": git_ms,
        "git_timed_out": git_timed_out,
        "personal_briefing_ms": personal_briefing_ms,
        "personal_timed_out": personal_timed_out,
        "staging_read_ms": staging_read_ms,
        "scan_status": scan_status,
        "pending_count": len(displayed_candidates),
        "quarantined_pending_count": personal_pending_count,
        "timed_out": timed_out,
        "rules_delivery_mode": rules_delivery_mode,
        "injected_rules_chars": injected_rules_chars,
    }
    return "\n".join(lines), telemetry_fields


def build_briefing_for_workspace(ws):
    """Backward-compatible wrapper returning only the briefing string."""
    briefing, _ = build_briefing_with_telemetry(ws)
    return briefing


def main():
    if os.environ.get("AGY_DISABLE_HOOKS") == "1":
        print(json.dumps({"injectSteps": []}))
        return
    payload = {}
    contract = None
    t0 = time.perf_counter_ns()
    target_workspace = os.getcwd()
    telemetry_fields = {}
    ok = True
    err = None

    try:
        if sys.stdin.isatty():
            target_workspace = resolve_target_workspace({"cwd": os.getcwd()})
            briefing, telemetry_fields = build_briefing_with_telemetry(target_workspace)
            print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": briefing}}]}))
            return

        raw = sys.stdin.read()
        try:
            payload = json.loads(raw) if raw.strip() else {}
            if not isinstance(payload, dict):
                payload = {}
        except Exception:
            payload = {}

        target_workspace = resolve_target_workspace(payload)
        try:
            from agy_toolkit.objective_guard import resolve_or_create_session_contract

            contract, contract_error, _ = resolve_or_create_session_contract(payload, target_workspace, create=True)
            if contract_error:
                ok,err=False,"ContractUnavailable"
        except Exception as exc:
            ok,err=False,exc
        briefing, telemetry_fields = build_briefing_with_telemetry(target_workspace)
        if contract and contract.get("objective_id"):
            from agy_toolkit.continuity import restore, checkpoint
            from agy_toolkit.outcome_store import OutcomeStore
            from agy_toolkit.host_events import session_key
            sid = session_key(payload)
            obj = OutcomeStore(target_workspace).get_objective(contract["objective_id"])
            if obj:
                telemetry_fields["objective_revision"]=obj["revision"]
            hint = restore(target_workspace, sid, contract)
            if (not hint and obj and sid in obj["associated_sessions"] and obj["revision"] == 1):
                checkpoint(target_workspace, sid, obj)
            if hint:
                briefing += "\n" + hint
            elif contract.get("criteria_readiness") == "NEEDS_CRITERIA" and contract.get("derived_criteria"):
                briefing += "\nConfirm the expected behaviour before certifying completion. Treat unapproved criteria as proposals."
        print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": briefing}}]}))
    except Exception as exc:
        ok = False
        err = exc
        print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": "[SessionStart fallback]"}}]}))
    finally:
        telemetry_fields.setdefault("workspace", target_workspace)
        telemetry_fields["duration_ms"] = ms_since(t0)
        telemetry_fields["ok"] = ok
        telemetry_fields["error"] = err
        telemetry_fields["_host_payload"] = payload
        if contract and contract.get("objective_id"):
            telemetry_fields["objective_id"] = contract["objective_id"]
        emit_hook_event("SessionStart", telemetry_fields)


if __name__ == "__main__":
    main()
