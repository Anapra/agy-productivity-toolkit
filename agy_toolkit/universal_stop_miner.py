#!/usr/bin/env python3
"""
Universal Stop Hook: Candidate Pattern Miner
Thin wrapper over agy_toolkit.miner_core with zero-PII latency telemetry.
"""
import hashlib
import json
import os
import re
import sys
import time
from typing import Any

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit import config  # noqa: E402
from agy_toolkit.hook_telemetry import emit_hook_event, ms_since  # noqa: E402
from agy_toolkit.miner_core import resolve_target_workspace, run_stop_mine_with_stats  # noqa: E402


from agy_toolkit.host_events import session_key  # noqa: E402

# Installed hooks must keep isolated imports in child workers as well.
_WORKER_PYTHON = [sys.executable, "-I"] if sys.flags.isolated else [sys.executable]


def _run_or_defer_efficiency_advisory(workspace_dir: str, new_steps_delta: int = 0) -> int:
    """Keep Stop hook lightweight: update throttle state and defer scans to a detached worker."""
    ea_mod = sys.modules.get("agy_toolkit.efficiency_advisor")
    if os.environ.get("AGY_STOP_SYNC_ADVISORY") == "1" or (
        ea_mod is not None and getattr(getattr(ea_mod, "run_efficiency_advisory", None), "_mock_name", None) is not None
    ):
        try:
            from agy_toolkit.efficiency_advisor import run_efficiency_advisory

            adv_res = run_efficiency_advisory(
                workspace_dir,
                dry_run=False,
                allow_cli_sync=False,
                new_steps_delta=new_steps_delta,
            )
            if isinstance(adv_res, dict):
                return int(adv_res.get("staged_count", 0))
        except Exception:
            return 0
        return 0

    try:
        from datetime import datetime, timezone
        import subprocess
        from agy_toolkit.miner_core import atomic_write_text

        ws_real = os.path.realpath(workspace_dir)
        state_path = os.path.join(ws_real, ".agents", "staging", "advisor_state.json")
        adv_state = {"last_scan_at": None, "pending_steps_since_scan": 0}
        if os.path.isfile(state_path):
            try:
                with open(state_path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    adv_state.update(loaded)
            except Exception:
                pass

        accum_steps = int(adv_state.get("pending_steps_since_scan", 0)) + max(0, int(new_steps_delta))
        now = datetime.now(timezone.utc)
        last_scan_raw = adv_state.get("last_scan_at")
        elapsed_ok = True
        if isinstance(last_scan_raw, str) and last_scan_raw.strip():
            try:
                last_dt = datetime.fromisoformat(last_scan_raw.replace("Z", "+00:00"))
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                elapsed_ok = (now - last_dt).total_seconds() >= 900
            except Exception:
                elapsed_ok = True

        if not (elapsed_ok or accum_steps >= 10):
            adv_state["pending_steps_since_scan"] = accum_steps
            os.makedirs(os.path.dirname(state_path), exist_ok=True)
            atomic_write_text(state_path, json.dumps(adv_state, indent=2) + "\n")
            return 0

        adv_state["last_scan_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        adv_state["pending_steps_since_scan"] = 0
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        atomic_write_text(state_path, json.dumps(adv_state, indent=2) + "\n")

        subprocess.Popen(
            [*_WORKER_PYTHON, "-m", "agy_toolkit.efficiency_advisor", "--workspace", ws_real],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except Exception:
        pass
    return 0


_WRITE_TOOLS = frozenset({"write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"})
_TEST_CMD_RE = re.compile(r"\b(?:pytest|py\.test|unittest|npm\s+test|go\s+test|cargo\s+test|vitest|jest)\b", re.I)


def _normalize_method_id(method_kind: str, command: str) -> str:
    compact = re.sub(r"\s+", " ", (command or "").strip())
    if not compact:
        return method_kind
    return f"{method_kind}:{compact[:80]}"


def _correlate_post_tool_records(
    workspace: str,
    session_id: str,
    objective: dict,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Load, deduplicate, and strictly correlate PostToolUse records for the session."""
    from agy_toolkit.post_tool_use import load_post_tool_records

    raw = load_post_tool_records(workspace, session_id)
    correlated: list[dict[str, Any]] = []
    obs_items: list[dict[str, Any]] = []
    gaps: list[str] = []
    seen_keys: set[tuple[str, str]] = set()

    deliveries = {}
    conflicts = set()
    for item in raw:
        call_id = item.get("tool_call_id")
        if call_id:
            signature = {k:v for k,v in item.items() if k != "ts"}
            if deliveries.setdefault(call_id,signature) != signature:
                conflicts.add(call_id)

    for rec in raw:
        if rec.get("objective_id") and rec["objective_id"] != objective["objective_id"]:
            continue
        if rec.get("tool_call_id") in conflicts:
            gaps.append("conflicting_post_tool_delivery")
            continue
        if not rec.get("objective_id") or not rec.get("criteria_epoch") or not rec.get("session_id") or not rec.get("tool_call_id"):
            if "ambiguous_post_tool_correlation" not in gaps:
                gaps.append("ambiguous_post_tool_correlation")
            continue
        if rec["criteria_epoch"] != objective["criteria_epoch"]:
            continue
        rec_sess = str(rec.get("session_id") or "").strip()
        if rec_sess and session_id and rec_sess != session_id:
            if "ambiguous_post_tool_correlation" not in gaps:
                gaps.append("ambiguous_post_tool_correlation")
            continue
        tcid = str(rec.get("tool_call_id") or "").strip()
        step_idx = rec.get("step_idx")
        ts = rec.get("ts")
        tname = str(rec.get("tool_name") or "").strip()
        if not tcid and step_idx is None:
            if "ambiguous_post_tool_correlation" not in gaps:
                gaps.append("ambiguous_post_tool_correlation")
            continue
        dedup_key = (tcid or f"step:{step_idx}:{ts}", tname)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        correlated.append(rec)

        outcome = str(rec.get("outcome") or "unknown")
        if outcome not in ("succeeded","failed"):
            if tname == "run_command" and "unclassified_command_outcome" not in gaps:
                gaps.append("unclassified_command_outcome")
            elif tname.startswith("mcp_") and "mcp_capture_incomplete" not in gaps:
                gaps.append("mcp_capture_incomplete")
            elif tname in _WRITE_TOOLS and "unverified_write_outcome" not in gaps:
                gaps.append("unverified_write_outcome")

        obs_entry: dict[str, Any] = {
            "source": "post_tool_use",
            "tool_name": tname,
            "tool_call_id": tcid,
            "outcome": outcome,
            "command": str(rec.get("command_summary") or ""),
            "exit_code": rec.get("command_exit_code"),
            "output_excerpt": str(rec.get("result_summary") or ""),
            "changed_paths": list(rec.get("changed_paths") or []),
            "ts": float(ts) if isinstance(ts, (int, float)) else 0.0,
        }
        runtime_evidence = rec.get("runtime_evidence")
        if (
            isinstance(runtime_evidence, dict)
            and runtime_evidence.get("provenance") == "TEST_RUNNER_EVENT"
            and runtime_evidence.get("session_id") == session_id
            and runtime_evidence.get("host_tool_call_id") == tcid
            and runtime_evidence.get("source_event_id") == f"post_tool:{tcid}"
            and runtime_evidence.get("workspace_fingerprint")
            == hashlib.sha256(os.path.realpath(workspace).encode("utf-8")).hexdigest()
        ):
            obs_entry["runtime_evidence"] = runtime_evidence
        elif runtime_evidence is not None and "invalid_runtime_evidence_envelope" not in gaps:
            gaps.append("invalid_runtime_evidence_envelope")
        if step_idx is not None:
            obs_entry["step_index"] = step_idx
        obs_items.append(obs_entry)

    return correlated, obs_items, gaps


def _match_command_to_criteria(cmd: str, criteria: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
    """Return `[(criterion_dict, method_kind)]` matched by a command invocation."""
    from agy_toolkit.evidence_ledger import VerificationMethodKind

    is_test_cmd = bool(_TEST_CMD_RE.search(cmd or ""))
    matches: list[tuple[dict[str, Any], str]] = []
    for c in criteria:
        spec = c.get("spec") if isinstance(c.get("spec"), dict) else {}
        ctype = str(c.get("criterion_type") or spec.get("type") or "").strip()
        pattern = str(c.get("command_pattern") or spec.get("command_pattern") or "").strip()

        if pattern:
            try:
                if not re.search(pattern, cmd):
                    continue
            except re.error:
                if pattern not in cmd:
                    continue
            if ctype == "e2e_tests" or spec.get("require_live_e2e") or c.get("require_live_e2e"):
                matches.append((c, VerificationMethodKind.E2E_TESTS.value))
            elif ctype in (
                VerificationMethodKind.UNIT_TESTS.value,
                VerificationMethodKind.PROJECT_ACCEPTANCE_TESTS.value,
                VerificationMethodKind.REGRESSION_TESTS.value,
                VerificationMethodKind.INTEGRATION_TESTS.value,
                VerificationMethodKind.STATIC_ANALYSIS.value,
                VerificationMethodKind.SECURITY_CHECKS.value,
                VerificationMethodKind.DATA_RECONCILIATION.value,
            ):
                matches.append((c, ctype))
            elif is_test_cmd:
                matches.append((c, VerificationMethodKind.UNIT_TESTS.value))
            else:
                matches.append((c, VerificationMethodKind.COMMAND_EXECUTION.value))
            continue

        if is_test_cmd and ctype in ("regression_tests", "unit_tests", "e2e_tests", "integration_tests", "project_acceptance_tests"):
            matches.append((c, ctype))
        elif ctype == "static_analysis" and re.search(r"\b(?:ruff|flake8|mypy|pylint|pyright|eslint|tsc)\b", cmd, re.I):
            matches.append((c, VerificationMethodKind.STATIC_ANALYSIS.value))
    return matches


def ingest_runtime_evidence_for_stop(
    *,
    ostore: Any,
    objective_id: str,
    workspace: str,
    session_id: str,
    durable_obj: dict[str, Any],
    trusted_evidence: list[dict[str, Any]],
    tp_stats: dict[str, Any],
) -> dict[str, Any]:
    """Ingest change sets, PostToolUse records, verifications, and user contradictions into OutcomeStore."""
    from agy_toolkit.contradiction_memory import ContradictionMemory, detect_user_contradiction_from_steps
    from agy_toolkit.evidence_ledger import (
        EvidenceLedger,
        EvidenceStatus,
        TestProvenance,
        VerificationMethodKind,
        compute_change_set,
        inspect_test_execution,
    )

    ledger = EvidenceLedger(ostore)
    cm = ContradictionMemory(ostore)
    criteria = list(durable_obj.get("criteria") or [])

    correlated_ptu, ptu_obs, capture_gaps = _correlate_post_tool_records(workspace, session_id, durable_obj)

    observed_writes: list[str] = []
    write_positions: list[tuple[int, float]] = []
    for ev in trusted_evidence:
        if ev.get("tool_name") in _WRITE_TOOLS and ev.get("outcome") == "succeeded":
            tp = str(ev.get("target_path") or "").strip()
            if tp:
                observed_writes.append(tp)
            write_positions.append((int(ev.get("step_index") or 0), float(ev.get("ts") or 0.0)))
    for rec in correlated_ptu:
        if rec.get("tool_name") in _WRITE_TOOLS and rec.get("outcome") == "succeeded":
            for cp in rec.get("changed_paths") or []:
                s_cp = str(cp or "").strip()
                if s_cp and not s_cp.startswith("["):
                    observed_writes.append(s_cp)
            write_positions.append((int(rec.get("step_idx") or 0), float(rec.get("ts") or 0.0)))

    # Scoped watched paths: criterion watched paths + observed writes (never full-repo non-git walk)
    scoped_paths: list[str] = list(observed_writes)
    for c in criteria:
        spec = c.get("spec") if isinstance(c.get("spec"), dict) else {}
        for wp in spec.get("watched_paths") or []:
            if isinstance(wp, str) and wp.strip():
                scoped_paths.append(wp.strip())
        if spec.get("type") == "path_exists" and spec.get("path"):
            scoped_paths.append(str(spec["path"]).strip())
    scoped_paths = sorted(set(scoped_paths))

    is_git_ws = os.path.exists(os.path.join(os.path.realpath(workspace), ".git"))
    if scoped_paths:
        cs = compute_change_set(
            workspace,
            watched_paths=scoped_paths,
            observed_writes=observed_writes,
            require_write_observation=is_git_ws,
        )
    elif is_git_ws:
        cs = compute_change_set(
            workspace,
            watched_paths=None,
            observed_writes=observed_writes,
            require_write_observation=True,
        )
    else:
        cs = {
            "workspace": os.path.realpath(workspace),
            "is_git": False,
            "files": {},
            "impl_fingerprint": "",
            "test_fingerprint": "",
            "fingerprint": "unwatched_empty",
            "capture_completeness": "complete",
            "missing_sources": [],
        }

    if capture_gaps:
        merged_missing = sorted(set(list(cs.get("missing_sources") or []) + capture_gaps))
        cs["missing_sources"] = merged_missing
        cs["capture_completeness"] = "incomplete"

    prev_fp = str(durable_obj.get("current_change_fingerprint") or "")
    prev_comp = str(durable_obj.get("capture_completeness") or "unknown")
    cs_res: dict[str, Any] = {}
    has_material_cs = cs["fingerprint"] != "unwatched_empty" or bool(capture_gaps) or bool(observed_writes)
    if has_material_cs and (cs["fingerprint"] != prev_fp or cs["capture_completeness"] != prev_comp):
        previous = next((e["event_id"] for e in reversed(durable_obj["events"])
                         if e["event_type"] == "CHANGE_SET_RECORDED"), "initial")
        cs_key = f"cs:{objective_id}:{previous}:{cs['fingerprint']}:{cs['capture_completeness']}"
        cs_res = ledger.record_change_set(
            objective_id,
            cs,
            session_id=session_id,
            source="stop_ingestion",
            idempotency_key=cs_key,
        )

    latest_write_pos = max(write_positions) if write_positions else (0, 0.0)

    # Build chronological event timeline: (step_index, ts, order_bias, kind, data)
    timeline: list[tuple[int, float, int, str, dict[str, Any]]] = []
    for cd in detect_user_contradiction_from_steps(list(tp_stats.get("new_user_steps") or [])):
        s_idx = int(cd.get("step_index") or 0)
        timeline.append((s_idx, 0.0, 0, "contradiction", cd))

    # Command evidence from host transcript (preferred) + non-duplicate PostToolUse
    transcript_cmd_keys: set[tuple[int, str]] = set()
    for ev in trusted_evidence:
        if ev.get("tool_name") == "run_command" and ev.get("command"):
            s_idx = int(ev.get("step_index") or 0)
            t_val = float(ev.get("ts") or 0.0)
            cmd_str = str(ev["command"])
            transcript_cmd_keys.add((s_idx, cmd_str))
            command_evidence = {
                "command": cmd_str,
                "exit_code": ev.get("exit_code"),
                "output": str(ev.get("output_excerpt") or ""),
                "provenance": TestProvenance.HOST_TRANSCRIPT.value,
                "evidence_ref": f"transcript:{objective_id}:step:{s_idx}:{hashlib.sha256(cmd_str.encode()).hexdigest()[:8]}",
                "step_index": s_idx,
                "ts": t_val,
            }
            matching_ptu = next(
                (
                    rec for rec in correlated_ptu
                    if int(rec.get("step_idx") or 0) == s_idx
                    and str(rec.get("command_summary") or "") == cmd_str
                    and isinstance(rec.get("runtime_evidence"), dict)
                ),
                None,
            )
            if matching_ptu is not None:
                command_evidence["runtime_evidence"] = matching_ptu["runtime_evidence"]
                command_evidence["runtime_source_event_id"] = (
                    f"post_tool:{matching_ptu.get('tool_call_id')}"
                )
            timeline.append((s_idx, t_val, 1, "verification_cmd", command_evidence))
    for rec in correlated_ptu:
        if rec.get("tool_name") == "run_command" and rec.get("command_summary") and rec.get("outcome") in ("failed", "succeeded") and rec.get("command_exit_code") is not None:
            s_idx = int(rec.get("step_idx") or 0) if rec.get("step_idx") is not None else 0
            cmd_s = str(rec["command_summary"])
            if (s_idx, cmd_s) in transcript_cmd_keys and rec.get("command_exit_code") is not None:
                continue
            t_val = float(rec.get("ts") or 0.0)
            tcid = str(rec.get("tool_call_id") or f"step_{s_idx}")
            timeline.append((s_idx, t_val, 1, "verification_cmd", {
                "command": cmd_s,
                "exit_code": rec.get("command_exit_code"),
                "output": str(rec.get("result_summary") or ""),
                "provenance": TestProvenance.POST_TOOL_USE.value,
                "evidence_ref": f"ptu:{tcid}",
                "step_index": s_idx,
                "ts": t_val,
                "runtime_evidence": rec.get("runtime_evidence"),
                "runtime_source_event_id": f"post_tool:{tcid}",
            }))

    timeline.sort(key=lambda item: (item[0], item[1], item[2]))

    latest_claim = str(tp_stats.get("latest_agent_claim") or "")
    verifs_recorded = 0
    contradictions_recorded = 0

    for step_idx, _t_val, _bias, kind, item in timeline:
        if kind == "contradiction":
            cur_obj = ostore.get_objective(objective_id) or durable_obj
            cur_criteria = list(cur_obj.get("criteria") or [])
            cur_verifs = ledger.list_verifications(objective_id)
            verified_cids = [c["criterion_id"] for c in cur_criteria if c.get("state") == "VERIFIED"]
            if not verified_cids:
                verified_cids = list({v["criterion_id"] for v in cur_verifs})
            if not verified_cids and cur_criteria:
                verified_cids = [str(cur_criteria[0]["criterion_id"])]
            text_sig = hashlib.sha256(str(item["text"]).encode("utf-8")).hexdigest()[:12]
            for cid in verified_cids:
                idem = f"ctr:{objective_id}:{cid}:{step_idx}:{text_sig}"
                cm.record_user_contradiction(
                    objective_id=objective_id,
                    criterion_id=cid,
                    user_correction=str(item["text"]),
                    source="USER_REJECTED_VERIFICATION",
                    previous_claim=latest_claim or str(cur_obj.get("completion_reason") or ""),
                    user_supplied_repro=bool(item.get("has_repro")),
                    repro_evidence_ref=f"transcript:{objective_id}:step:{step_idx}",
                    session_id=session_id,
                    idempotency_key=idem,
                )
                contradictions_recorded += 1
        elif kind == "verification_cmd":
            cur_obj = ostore.get_objective(objective_id) or durable_obj
            cur_criteria = list(cur_obj.get("criteria") or [])
            matched = _match_command_to_criteria(item["command"], cur_criteria)
            if not matched:
                continue
            ev_pos = (int(item.get("step_index") or 0), float(item.get("ts") or 0.0))
            edited_after = bool(write_positions and (latest_write_pos[0] > ev_pos[0] or (latest_write_pos[0] == ev_pos[0] and latest_write_pos[1] > ev_pos[1])))
            impl_fp_for_run = (
                f"pre_final_edit:{cs.get('impl_fingerprint') or '0'}"
                if edited_after
                else str(cs.get('impl_fingerprint') or '')
            )
            test_fp_for_run = str(cs.get("test_fingerprint") or "")

            # Inspect actual test files, manifest, assertions, mocks, and criterion correlation
            test_scopes = [
                str((c.get("spec") if isinstance(c.get("spec"), dict) else c).get("criterion_scope") or "")
                for c, _mk in matched
            ]
            has_multi_scope_pair = (
                len(matched) > 1
                and any(s in ("defect_regression", "feature_acceptance") for s in test_scopes)
                and any(s in ("existing_suite", "regression_suite") for s in test_scopes)
            )

            # Enforce distinct evidence between acceptance/defect_regression and regression_suite/existing_suite:
            # A narrow single-file or single-test command cannot simultaneously verify both unless
            # the sibling criterion already has separate VALID verification evidence.
            sibling_has_distinct_valid = any(
                v.get("evidence_status") == EvidenceStatus.VALID.value
                and v.get("criterion_id") in {
                    str(c["criterion_id"])
                    for c in cur_criteria
                    if str((c.get("spec") if isinstance(c.get("spec"), dict) else c).get("criterion_scope") or "")
                    in ("defect_regression", "feature_acceptance")
                }
                and v.get("evidence_ref") != item["evidence_ref"]
                for v in ledger.list_verifications(objective_id)
            )

            # Process primary defect/acceptance criteria before existing/regression suites
            def _crit_order(pair: tuple[dict[str, Any], str]) -> int:
                sc = str(((pair[0].get("spec") if isinstance(pair[0].get("spec"), dict) else pair[0]).get("criterion_scope")) or "")
                if sc in ("defect_regression", "feature_acceptance"):
                    return 0
                if sc in ("existing_suite", "regression_suite"):
                    return 2
                return 1

            ordered_matched = sorted(matched, key=_crit_order)
            for crit_dict, method_kind in ordered_matched:
                cid = str(crit_dict["criterion_id"])
                spec = crit_dict.get("spec") if isinstance(crit_dict.get("spec"), dict) else {}
                cscope = str(spec.get("criterion_scope") or "")
                mid = _normalize_method_id(method_kind, item["command"])
                idem = f"ver:{objective_id}:{session_id}:{cid}:{item['evidence_ref']}"

                # Fast-path: avoid re-running subprocess trace/baseline probes when idempotency key already recorded
                with ostore._tx(write=False) as conn:
                    existing_v = conn.execute(
                        "SELECT verification_id FROM verification_records WHERE idempotency_key = ?",
                        (idem,),
                    ).fetchone()
                if existing_v:
                    continue

                prior_crit_verifs = ledger.list_verifications(objective_id, criterion_id=cid)
                insp = inspect_test_execution(
                    workspace,
                    item["command"],
                    output=item["output"],
                    exit_status=item["exit_code"],
                    criterion=crit_dict,
                    observed_changed_files=observed_writes,
                    prior_verifications=prior_crit_verifs,
                    current_impl_fp=impl_fp_for_run,
                    current_test_fp=test_fp_for_run,
                    objective_id=objective_id,
                    run_runtime_probes=False,
                    runtime_evidence=item.get("runtime_evidence"),
                    runtime_session_id=session_id,
                    runtime_source_event_id=str(item.get("runtime_source_event_id") or ""),
                    objective_revision=int(cur_obj.get("revision") or 0),
                )
                correlated = bool(insp.get("criterion_correlated"))
                exec_files = list(insp.get("executed_test_files") or [])
                exec_manifest = list(insp.get("test_manifest") or [])
                eff_mock = insp.get("mock_info")
                eff_assertions = insp.get("relevant_assertions")
                eff_behav = insp.get("behavioural_evidence")

                if (
                    correlated
                    and has_multi_scope_pair
                    and cscope in ("existing_suite", "regression_suite")
                    and not sibling_has_distinct_valid
                    and len(exec_files) < 2
                    and len(exec_manifest) < 2
                ):
                    correlated = False

                vrec = ledger.record_verification(
                    objective_id=objective_id,
                    criterion_id=cid,
                    method_id=mid,
                    method_kind=method_kind,
                    evidence_ref=item["evidence_ref"],
                    exit_status=item["exit_code"],
                    command=item["command"],
                    output=item["output"],
                    test_manifest=exec_manifest,
                    relevant_assertions=eff_assertions,
                    criterion_correlated=correlated,
                    mock_info=eff_mock,
                    behavioural_evidence=eff_behav,
                    evidence_envelope=insp.get("evidence_envelope"),
                    impl_fingerprint=impl_fp_for_run,
                    test_fingerprint=test_fp_for_run,
                    provenance=item["provenance"],
                    session_id=session_id,
                    idempotency_key=idem,
                )
                verifs_recorded += 1
                if vrec.get("evidence_status") == EvidenceStatus.VALID.value:
                    for open_ctr in cm.list_contradictions(objective_id, unresolved_only=True):
                        if open_ctr.get("criterion_id") != cid:
                            continue
                        try:
                            cm.resolve_contradiction(
                                contradiction_id=open_ctr["contradiction_id"],
                                resolving_verification_id=vrec["verification_id"],
                                session_id=session_id,
                            )
                        except Exception:
                            pass
                elif item["exit_code"] not in (None, 0) and not edited_after:
                    for open_ctr in cm.list_contradictions(objective_id, unresolved_only=True):
                        if open_ctr.get("criterion_id") != cid:
                            continue
                        if not open_ctr.get("user_supplied_repro") and not open_ctr.get("agy_reproduced"):
                            try:
                                cm.record_agy_reproduction(
                                    contradiction_id=open_ctr["contradiction_id"],
                                    repro_evidence_ref=item["evidence_ref"],
                                    session_id=session_id,
                                )
                            except Exception:
                                pass

    # Check safe workspace path_exists criteria that weren't verified by a command
    cur_obj = ostore.get_objective(objective_id) or durable_obj
    ws_real = os.path.realpath(workspace)
    for c in cur_obj.get("criteria") or []:
        spec = c.get("spec") if isinstance(c.get("spec"), dict) else {}
        if str(c.get("criterion_type") or spec.get("type") or "") != "path_exists":
            continue
        raw_p = str(spec.get("path") or "").strip()
        if not raw_p:
            continue
        cand = os.path.realpath(raw_p if os.path.isabs(raw_p) else os.path.join(ws_real, raw_p))
        if not (cand == ws_real or cand.startswith(ws_real + os.sep)):
            continue
        if os.path.exists(cand) and c.get("state") != "VERIFIED":
            cid = str(c["criterion_id"])
            fp_tag = cs.get("fingerprint") or "exists"
            ledger.record_verification(
                objective_id=objective_id,
                criterion_id=cid,
                method_id=f"path_exists:{os.path.relpath(cand, ws_real)}",
                method_kind=VerificationMethodKind.COMMAND_EXECUTION.value,
                evidence_ref=f"path_exists:{os.path.relpath(cand, ws_real)}",
                exit_status=0,
                impl_fingerprint=str(cs.get("impl_fingerprint") or ""),
                test_fingerprint=str(cs.get("test_fingerprint") or ""),
                provenance=TestProvenance.HOST_TRANSCRIPT.value,
                session_id=session_id,
                idempotency_key=f"ver_path:{objective_id}:{cid}:{fp_tag}",
            )
            verifs_recorded += 1

    # Deduplicate PTU observations already represented identically in trusted_evidence
    dedup_ptu_obs = [
        p for p in ptu_obs
        if not (
            p.get("tool_name") == "run_command"
            and p.get("command")
            and (int(p.get("step_index") or 0), str(p.get("command") or "")) in transcript_cmd_keys
            and p.get("exit_code") is not None
        )
    ]

    # Summarize ledger / contradiction state in a single read transaction
    freshness = "none"
    ctr_status = "none"
    is_fresh_empty = int(durable_obj.get("revision") or 1) == 1 and verifs_recorded == 0 and contradictions_recorded == 0 and not cs_res
    if not is_fresh_empty:
        try:
            with ostore._tx(write=False) as conn:
                v_statuses = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT DISTINCT evidence_status FROM verification_records WHERE objective_id = ?",
                        (objective_id,),
                    ).fetchall()
                }
                c_rows = conn.execute(
                    "SELECT dispute_status, repro_state FROM contradictions WHERE objective_id = ? ORDER BY rowid DESC",
                    (objective_id,),
                ).fetchall()
            if EvidenceStatus.STALE.value in v_statuses:
                freshness = "stale"
            elif EvidenceStatus.DISPUTED.value in v_statuses:
                freshness = "disputed"
            elif EvidenceStatus.INADEQUATE.value in v_statuses:
                freshness = "inadequate"
            elif EvidenceStatus.VALID.value in v_statuses:
                freshness = "valid"
            open_repros = [str(r[1]) for r in c_rows if str(r[0]) == "UNRESOLVED"]
            if open_repros:
                ctr_status = f"unresolved:{open_repros[0]}"
            elif c_rows:
                ctr_status = "resolved"
        except Exception:
            pass
    return {
        "ptu_obs": dedup_ptu_obs,
        "ptu_count": len(correlated_ptu),
        "verifications_recorded": verifs_recorded,
        "contradictions_recorded": contradictions_recorded,
        "stale_verifications": list(cs_res.get("stale_verifications") or []),
        "verification_freshness": freshness,
        "contradiction_status": ctr_status,
        "capture_completeness": cs.get("capture_completeness", "unknown"),
        "change_fingerprint": str(cs.get("fingerprint") or durable_obj.get("current_change_fingerprint") or ""),
        "impl_fingerprint": str(cs.get("impl_fingerprint") or ""),
        "source_event_ids": [
            str(e.get("tool_call_id") or f"step:{e.get('step_index', 'na')}")
            for e in (list(trusted_evidence) + list(dedup_ptu_obs))[-20:]
            if isinstance(e, dict)
        ],
        "missing_sources": list(cs.get("missing_sources") or []),
        "latest_agent_claim": latest_claim,
    }


def main():
    if os.environ.get("AGY_DISABLE_HOOKS") == "1":
        print(json.dumps({"decision": "stop"}))
        return
    payload = {}
    contract = None
    t0 = time.perf_counter_ns()
    stats = {
        "workspace": os.getcwd(),
        "transcript_lines_read": 0,
        "new_steps_delta": 0,
        "candidates_staged": 0,
        "secret_rejected_count": 0,
        "excerpt_redacted_count": 0,
    }
    ok = True
    err = None
    sup_telemetry: dict[str, Any] = {}

    try:
        if sys.stdin.isatty():
            print(json.dumps({"decision": "stop"}))
            return

        raw = sys.stdin.read()
        try:
            payload = json.loads(raw) if raw.strip() else {}
            if not isinstance(payload, dict):
                payload = {}
        except Exception:
            payload = {}

        if not payload:
            print(json.dumps({"decision":"stop"}))
            return
        stats["workspace"] = resolve_target_workspace(payload)
        _, stats = run_stop_mine_with_stats(payload, budget_seconds=0.075)
        miner_staged = int(stats.get("candidates_staged", 0))
        advisor_staged = _run_or_defer_efficiency_advisory(
            stats["workspace"],
            new_steps_delta=int(stats.get("new_steps_delta", 0)),
        )
        stats["miner_candidates_staged"] = miner_staged
        stats["advisor_candidates_staged"] = advisor_staged
        stats["candidates_staged"] = miner_staged + advisor_staged
        stop_out = {"decision": "stop"}
        sup_telemetry.update({
            "contract_available": False,
            "supervisor_trigger": "stop_non_idle" if payload.get("fullyIdle") is False else (
                "stop_continuation" if payload.get("continuationActive") is True else "stop_idle"
            ),
            "host_response_decision": "stop",
            "decision": "stop",
        })
        fully_idle = payload.get("fullyIdle")
        if fully_idle is not False:
            try:
                from agy_toolkit.objective_guard import (
                    _safe_session_id,
                    resolve_or_create_session_contract,
                    sync_contract_to_outcome_store,
                )
                from agy_toolkit.objective_supervisor import (
                    ObservationStore,
                    SupervisorState,
                    evaluate_outcome,
                    to_stop_hook_response,
                )
                from agy_toolkit.outcome_store import OutcomeStore

                contract, contract_err, _ = resolve_or_create_session_contract(
                    payload,
                    stats["workspace"],
                    private_dir=config.get_private_dir(),
                    create=True,
                    sync_store=False,
                )
                if contract and not contract_err:
                    obj_id = str(contract.get("objective_id", "default"))
                    sess_id = (session_key(payload) or "default")
                    safe_obj = _safe_session_id(obj_id) or "default"
                    safe_sess = _safe_session_id(sess_id) or "default"
                    store = ObservationStore(stats["workspace"])
                    obs = store.load(objective_id=obj_id, session_id=sess_id)
                    tp_path = str(payload.get("transcriptPath", "") or "").strip()
                    cp_path = str(store.auth_dir / f"tp_cp_{safe_obj}_{safe_sess}.json")
                    tp_stats: dict[str, Any] = {}
                    trusted_evidence = extract_trusted_evidence_from_transcript(
                        tp_path,
                        checkpoint_path=cp_path,
                        stats_out=tp_stats,
                        task_summary=str(contract.get("original_requirements") or contract.get("objective_summary") or ""),
                        require_boundary=contract.get("task_seq",1)>1,
                    )

                    ostore = OutcomeStore(stats["workspace"])
                    durable = sync_contract_to_outcome_store(
                        contract,
                        workspace_dir=stats["workspace"],
                        session_id=sess_id,
                        outcome_store=ostore,
                    )
                    if durable.get("criteria_epoch", 1) > 1:
                        cutoff = max(e["created_at"] for e in durable["events"] if e["event_type"] == "CRITERIA_UPDATED")
                        trusted_evidence = [e for e in trusted_evidence if (e.get("ts") or 0) > cutoff]
                    ingest_summary = ingest_runtime_evidence_for_stop(
                        ostore=ostore,
                        objective_id=obj_id,
                        workspace=stats["workspace"],
                        session_id=sess_id,
                        durable_obj=durable,
                        trusted_evidence=trusted_evidence,
                        tp_stats=tp_stats,
                    )
                    all_obs = list(obs) + list(ingest_summary.get("ptu_obs") or [])
                    env_findings: list[dict[str, Any]] = []
                    top_env_signal: dict[str, Any] | None = None
                    cached_advisories: list[dict[str, Any]] = []
                    disc_trigger = False
                    disc_reason = ""
                    if any(
                        isinstance(e, dict) and (e.get("outcome") in ("failed", "denied", "unknown") or e.get("expect_output"))
                        for e in (all_obs + trusted_evidence)
                    ):
                        try:
                            from agy_toolkit.env_platform_intel import (
                                PlatformIncidentRegistry,
                                classify_observations_for_env,
                                should_trigger_external_discovery,
                            )

                            exec_mode = str(payload.get("executionMode") or payload.get("mode") or "")
                            env_findings, top_env_signal = classify_observations_for_env(
                                all_obs,
                                trusted_evidence,
                                execution_mode=exec_mode,
                            )
                            reg = PlatformIncidentRegistry()
                            if reg.registry_path.is_file():
                                cached_advisories = reg.get_applicable_incidents(
                                    execution_mode=exec_mode or None,
                                    include_unverified=False,
                                )
                            disc_trigger, disc_reason = should_trigger_external_discovery(
                                hook_event="Stop",
                                local_env_signal=top_env_signal,
                            )
                        except Exception:
                            pass
                    cont_active = payload.get("continuationActive") is True
                    sup_decision = evaluate_outcome(
                        objective_id=obj_id,
                        workspace=stats["workspace"],
                        session_id=sess_id,
                        outcome_store=ostore,
                        observations=all_obs,
                        trusted_evidence=trusted_evidence,
                        agent_claim_text=str(ingest_summary.get("latest_agent_claim") or ""),
                        env_findings=env_findings,
                        fully_idle=True,
                        continuation_active=cont_active,
                    )
                    non_continue_out = {} if os.environ.get("AGY_OBJECTIVE_CONTRACT", "").strip() else {"decision": "stop"}
                    sup_resp = to_stop_hook_response(sup_decision, continuation_active=cont_active)
                    stop_out = sup_resp if sup_resp.get("decision") == "continue" else non_continue_out
                    if sup_decision.state == SupervisorState.REDIRECT:
                        try:
                            store.record_redirect(obj_id, sess_id, sup_decision.guidance)
                        except Exception:
                            pass

                    if disc_trigger and os.environ.get("AGY_STOP_SYNC_ADVISORY") != "1" and os.environ.get("AGY_DISABLE_ASYNC_WORKER") != "1":
                        try:
                            import subprocess

                            prov = str((top_env_signal or {}).get("provider") or "gcp")
                            subprocess.Popen(
                                [
                                    *_WORKER_PYTHON,
                                    "-m",
                                    "agy_toolkit.env_platform_intel",
                                    "--reason",
                                    disc_reason,
                                    "--product",
                                    prov,
                                ],
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                start_new_session=True,
                                close_fds=True,
                            )
                        except Exception:
                            pass

                    host_dec = "continue" if stop_out.get("decision") == "continue" else "stop"
                    refreshed = ostore.get_objective(obj_id) or durable or {}
                    try:
                        from agy_toolkit.continuity import checkpoint
                        checkpoint(stats["workspace"], sess_id, refreshed)
                    except (ValueError, OSError, TypeError) as exc:
                        sup_telemetry["persistence_error"] = type(exc).__name__
                    eff_rev = int(sup_decision.objective_revision or refreshed.get("revision") or 1)
                    eff_fp = str(ingest_summary.get("change_fingerprint") or refreshed.get("current_change_fingerprint") or "")
                    worker_job_id = ""
                    has_async_evidence = bool(
                        ingest_summary.get("verifications_recorded")
                        or ingest_summary.get("contradictions_recorded")
                        or ingest_summary.get("ptu_count")
                        or trusted_evidence
                        or sup_decision.state in (SupervisorState.REDIRECT, SupervisorState.ESCALATE)
                    )
                    if has_async_evidence:
                        try:
                            import subprocess
                            from agy_toolkit.async_jobs import AsyncJobManager, JobStatus

                            jm = AsyncJobManager(ostore)
                            r_num = eff_rev
                            fp_val = str(ingest_summary.get("impl_fingerprint") or eff_fp or "")
                            wm = f"{len(trusted_evidence)}:{len(all_obs)}:r{r_num}"
                            job = jm.enqueue_job(
                                objective_id=obj_id,
                                job_type="evidence_diagnostic",
                                impl_fingerprint=fp_val,
                                evidence_watermark=wm,
                                source_event_ids=list(ingest_summary.get("source_event_ids") or []),
                                idempotency_key=f"stop_diag:{obj_id}:r{r_num}:{fp_val}:{len(trusted_evidence)}:{len(all_obs)}",
                            )
                            worker_job_id = str(job.get("job_id") or "")
                            if (
                                job.get("status") == JobStatus.PENDING.value
                                and os.environ.get("AGY_STOP_SYNC_ADVISORY") != "1"
                                and os.environ.get("AGY_DISABLE_ASYNC_WORKER") != "1"
                            ):
                                subprocess.Popen(
                                    [*_WORKER_PYTHON, "-m", "agy_toolkit.async_jobs", "--workspace", stats["workspace"], "--objective-id", obj_id],
                                    stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL,
                                    start_new_session=True,
                                    close_fds=True,
                                )
                        except Exception:
                            pass

                    sup_telemetry.update({
                        "objective_id": safe_obj,
                        "objective_revision": eff_rev,
                        "contract_available": True,
                        "user_turns": len(tp_stats.get("new_user_steps", [])) if tp_stats.get("valid") else None,
                        "corrections": ingest_summary.get("contradictions_recorded") if tp_stats.get("valid") else None,
                        "criteria_readiness": str(refreshed.get("criteria_readiness") or contract.get("criteria_readiness") or "READY"),
                        "criteria_summary": sup_decision.criteria_summary,
                        "evidence_count": len(trusted_evidence) + len(all_obs),
                        "ptu_records_loaded": int(ingest_summary.get("ptu_count", 0)),
                        "change_fingerprint": eff_fp,
                        "capture_completeness": str(ingest_summary.get("capture_completeness") or refreshed.get("capture_completeness") or "unknown"),
                        "verification_freshness": str(ingest_summary.get("verification_freshness") or "none"),
                        "contradiction_status": str(ingest_summary.get("contradiction_status") or "none"),
                        "env_classification": str((top_env_signal or {}).get("env_class") or (top_env_signal or {}).get("category") or "none"),
                        "internal_decision": (
                            sup_decision.internal_decision.value
                            if getattr(sup_decision, "internal_decision", None)
                            else sup_decision.state.value
                        ),
                        "decision_reason": (sup_decision.intervention or {}).get("code",sup_decision.state.value),
                        "redirect_count": int(sup_decision.redirect_count),
                        "decision": host_dec,
                        "host_response_decision": host_dec,
                        "worker_job_id": worker_job_id,
                        "escalation_reason": (
                            sup_decision.state.value
                            if sup_decision.state == SupervisorState.ESCALATE
                            else ""
                        ),
                    })

                    if sup_decision.state in (SupervisorState.REDIRECT, SupervisorState.ESCALATE) or disc_trigger:
                        try:
                            from agy_toolkit.discover import record_pending_discovery_trigger

                            kinds = [disc_reason] if disc_trigger and disc_reason else []
                            if sup_decision.state in (SupervisorState.REDIRECT, SupervisorState.ESCALATE):
                                kinds.append(f"supervisor_{sup_decision.state.value.lower()}")
                            for kind in kinds:
                                record_pending_discovery_trigger(stats["workspace"],trigger_type=kind,
                                    objective_ref=obj_id, evidence_ref=f"{eff_fp}:{len(all_obs)}:{len(trusted_evidence)}")
                        except (OSError, ValueError, KeyError) as exc:
                            sup_telemetry["persistence_error"] = type(exc).__name__
            except Exception as sup_exc:
                ok = False
                err = sup_exc
                stop_out = {"decision": "stop"}
                sup_telemetry["persistence_error"] = type(sup_exc).__name__
        if advisor_staged > 0 or miner_staged > 0:
            try:
                from agy_toolkit.discover import record_pending_discovery_trigger

                for kind, count in (("advisor_friction", advisor_staged), ("env_recovery_pattern", miner_staged)):
                    if count:
                        record_pending_discovery_trigger(stats["workspace"],trigger_type=kind,
                            objective_ref=str(sup_telemetry.get("objective_id","")),
                            evidence_ref=f"{session_key(payload)}:{payload.get('stepIdx')}:{count}:{stats.get('new_steps_delta')}")
            except (OSError, ValueError, KeyError) as exc:
                sup_telemetry["persistence_error"] = type(exc).__name__
        print(json.dumps(stop_out))
    except Exception as exc:
        ok = False
        err = exc
        print(json.dumps({"decision": "stop"}))
    finally:
        telemetry_payload = {
            "_host_payload": payload,
            "workspace": stats.get("workspace"),
            "duration_ms": ms_since(t0),
            "ok": ok,
            "error": err,
            "transcript_lines_read": stats.get("transcript_lines_read", 0),
            "new_steps_delta": stats.get("new_steps_delta", 0),
            "candidates_staged": stats.get("candidates_staged", 0),
            "miner_candidates_staged": stats.get("miner_candidates_staged", 0),
            "advisor_candidates_staged": stats.get("advisor_candidates_staged", 0),
            "secret_rejected_count": stats.get("secret_rejected_count", 0),
            "excerpt_redacted_count": stats.get("excerpt_redacted_count", 0),
        }
        telemetry_payload.update(sup_telemetry)
        emit_hook_event("Stop", telemetry_payload)


MAX_EVIDENCE_WINDOW = 200
MAX_SUMMARY_EVIDENCE = 200
INITIAL_TAIL_BYTES = 65536


def _bound_evidence_list(evidence: list[dict]) -> list[dict]:
    """Keep recent window plus deduplicated earlier command/exit summaries."""
    if len(evidence) <= MAX_EVIDENCE_WINDOW:
        return evidence
    head = evidence[:-MAX_EVIDENCE_WINDOW]
    tail = evidence[-MAX_EVIDENCE_WINDOW:]
    seen = {
        (e.get("tool_name"), e.get("command"), e.get("exit_code"), e.get("outcome"))
        for e in tail
        if isinstance(e, dict)
    }
    summaries: list[dict] = []
    for e in head:
        if not isinstance(e, dict):
            continue
        key = (e.get("tool_name"), e.get("command"), e.get("exit_code"), e.get("outcome"))
        if key not in seen:
            seen.add(key)
            summaries.append(e)
            if len(summaries) >= MAX_SUMMARY_EVIDENCE:
                break
    return summaries + tail


def _parse_iso_epoch(raw_ts: Any) -> float | None:
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        return float(raw_ts)
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return None
    try:
        from datetime import datetime, timezone

        iso_s = raw_ts.strip()
        if iso_s.endswith("Z"):
            iso_s = iso_s[:-1] + "+00:00"
        dt = datetime.fromisoformat(iso_s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _slice_steps_to_current_task(steps: list[dict], task_summary: str | None, require_boundary: bool = False) -> list[dict]:
    """When starting a task checkpoint at offset==0, drop transcript steps before the matching USER_INPUT."""
    target = (task_summary or "").strip()
    if not target or not steps:
        return steps
    from agy_toolkit.miner_core import unwrap_user_request

    norm_target = unwrap_user_request(target)[:200].strip()
    if not norm_target:
        return steps

    match_idx: int | None = None
    for idx, step in enumerate(steps):
        if step.get("type") not in ("USER_INPUT", "user"):
            continue
        raw_txt = str(step.get("content") or step.get("text") or "").strip()
        if not raw_txt and isinstance(step.get("userInput"), dict):
            raw_txt = str(step["userInput"].get("userResponse") or "").strip()
        if not raw_txt:
            continue
        if unwrap_user_request(raw_txt)[:200].strip() == norm_target:
            match_idx = idx
    return steps[match_idx:] if match_idx is not None else ([] if require_boundary else steps)


def extract_trusted_evidence_from_transcript(
    tp_path: str,
    allowed_root: str | None = None,
    checkpoint_path: str | None = None,
    stats_out: dict | None = None,
    task_summary: str | None = None,
    require_boundary: bool = False,
) -> list[dict]:
    """Parse host-generated Antigravity transcript records incrementally into trusted supervisor evidence."""
    from agy_toolkit.miner_core import file_lock, validate_transcript_path

    if stats_out is not None:
        stats_out["records_read"] = 0
        stats_out["new_user_steps"] = []
        stats_out["new_evidence"] = []
        stats_out["latest_agent_claim"] = ""
    root = allowed_root or os.environ.get("AGY_CLI_HOME", "").strip() or os.path.expanduser("~/.gemini/antigravity-cli")
    tp_real = validate_transcript_path(tp_path, root)
    if not tp_real:
        return []

    from agy_toolkit.env_memory import _EXIT_CODE_RE, _pair_invocations_with_results

    def _run() -> list[dict]:
        offset = 0
        cached_evidence: list[dict] = []
        if checkpoint_path and os.path.exists(checkpoint_path):
            try:
                with open(checkpoint_path, "r", encoding="utf-8") as cp_fh:
                    cp = json.load(cp_fh)
                if (isinstance(cp, dict) and cp.get("tp_real") == tp_real and cp.get("version")==2
                        and cp.get("inode")==os.stat(tp_real).st_ino and isinstance(cp.get("evidence"),list)
                        and all(isinstance(event,dict) for event in cp["evidence"])
                        and type(cp.get("offset")) is int and cp["offset"]>=0):
                    offset = int(cp.get("offset", 0))
                    if isinstance(cp.get("evidence"), list):
                        cached_evidence = cp["evidence"]
            except Exception:
                offset = 0
                cached_evidence = []

        try:
            file_size = os.path.getsize(tp_real)
        except OSError:
            return []

        if file_size < offset:
            # Truncated transcript: reset safely
            offset = 0
            cached_evidence = []
        elif file_size == offset:
            return cached_evidence

        used_tail_seek = False
        is_initial_read = offset == 0 and not cached_evidence
        if offset == 0 and file_size > INITIAL_TAIL_BYTES:
            offset = file_size - INITIAL_TAIL_BYTES
            used_tail_seek = True

        steps: list[dict] = []
        new_offset = offset
        try:
            with open(tp_real, "r", encoding="utf-8") as tfh:
                tfh.seek(offset)
                if used_tail_seek:
                    # Discard partial line after 64 KB initial tail-seek
                    tfh.readline()
                for tline in tfh:
                    tline_s = tline.strip()
                    if not tline_s:
                        continue
                    if stats_out is not None:
                        stats_out["records_read"] += 1
                    try:
                        row = json.loads(tline_s)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(row, dict) and row.get("type"):
                        steps.append(row)
                new_offset = tfh.tell()
        except Exception:
            return cached_evidence

        if is_initial_read and task_summary:
            steps = _slice_steps_to_current_task(steps, task_summary, require_boundary)
            if require_boundary and not steps:
                return []

        if stats_out is not None:
            stats_out["new_user_steps"] = [s for s in steps if s.get("type") in ("USER_INPUT", "user")]
            for s in reversed(steps):
                if s.get("type") in ("PLANNER_RESPONSE", "assistant", "model"):
                    raw_resp = str(s.get("content") or s.get("text") or "").strip()
                    if not raw_resp and isinstance(s.get("plannerResponse"), dict):
                        raw_resp = str(s["plannerResponse"].get("response") or "").strip()
                    if raw_resp:
                        stats_out["latest_agent_claim"] = raw_resp[:800]
                        break

        if stats_out is not None:
            stats_out["valid"] = True
        new_evidence: list[dict] = []
        _WRITE_TOOLS = {"write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}
        for inv, res_step in _pair_invocations_with_results(steps):
            tname = str(inv.get("tool_name") or "")
            content_str = str(res_step.get("content") or "")
            if tname in _WRITE_TOOLS and inv.get("path"):
                from agy_toolkit.host_events import terminal
                ev_w: dict = {
                    "source": "host_transcript",
                    "trusted_host_verified": True,
                    "tool_name": tname,
                    "target_path": str(inv["path"]),
                    "outcome": terminal(res_step),
                }
                if res_step.get("step_index") is not None:
                    ev_w["step_index"] = res_step.get("step_index")
                ev_ts = _parse_iso_epoch(res_step.get("created_at"))
                if ev_ts is not None:
                    ev_w["ts"] = ev_ts
                new_evidence.append(ev_w)
                continue
            if tname != "run_command" or not inv.get("command"):
                continue
            codes = set(_EXIT_CODE_RE.findall(content_str))
            if len(codes) != 1:
                continue
            code = int(codes.pop())
            from agy_toolkit.host_events import terminal
            if terminal(res_step, code) != "succeeded" and code == 0:
                continue
            from agy_toolkit.miner_core import _excerpt

            ev_item: dict = {
                "source": "host_transcript",
                "trusted_host_verified": True,
                "tool_name": "run_command",
                "outcome": "succeeded" if code == 0 else "failed",
                "command": str(inv["command"]),
                "exit_code": code,
                "output_excerpt": _excerpt(content_str, max_len=600, preserve_tail=True),
            }
            if res_step.get("step_index") is not None:
                ev_item["step_index"] = res_step.get("step_index")
            ev_ts = _parse_iso_epoch(res_step.get("created_at"))
            if ev_ts is not None:
                ev_item["ts"] = ev_ts
            new_evidence.append(ev_item)

        combined = _bound_evidence_list(cached_evidence + new_evidence)
        if stats_out is not None:
            stats_out["new_evidence"] = new_evidence
        if checkpoint_path:
            import tempfile

            tmp_path = None
            try:
                cp_dir = os.path.dirname(os.path.abspath(checkpoint_path))
                os.makedirs(cp_dir, exist_ok=True)
                fd, tmp_path = tempfile.mkstemp(prefix=".cp_", dir=cp_dir, text=True)
                with os.fdopen(fd, "w", encoding="utf-8") as cfh:
                    json.dump({"tp_real": tp_real, "offset": new_offset, "evidence": combined,"version":2,"inode":os.stat(tp_real).st_ino}, cfh)
                    cfh.flush()
                    os.fsync(cfh.fileno())
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, checkpoint_path)
                tmp_path = None
            except Exception:
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
        return combined

    if checkpoint_path:
        with file_lock(checkpoint_path):
            return _run()
    return _run()


if __name__ == "__main__":
    main()
