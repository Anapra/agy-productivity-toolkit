#!/usr/bin/env python3
"""
Universal Stop Hook: Candidate Pattern Miner
Thin wrapper over agy_toolkit.miner_core with zero-PII latency telemetry.
"""
import json
import os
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
            [sys.executable, "-m", "agy_toolkit.efficiency_advisor", "--workspace", ws_real],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except Exception:
        pass
    return 0


def main():
    if os.environ.get("AGY_DISABLE_HOOKS") == "1":
        print(json.dumps({"decision": "stop"}))
        return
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
                    evaluate_objective_progress,
                    to_stop_hook_response,
                )

                contract, contract_err, _ = resolve_or_create_session_contract(
                    payload,
                    stats["workspace"],
                    private_dir=config.get_private_dir(),
                    create=True,
                )
                if contract and not contract_err:
                    obj_id = str(contract.get("objective_id", "default"))
                    sess_id = str(payload.get("conversationId") or payload.get("sessionId") or "default")
                    safe_obj = _safe_session_id(obj_id) or "default"
                    safe_sess = _safe_session_id(sess_id) or "default"
                    store = ObservationStore(stats["workspace"])
                    obs = store.load(objective_id=obj_id, session_id=sess_id)
                    tp_path = str(payload.get("transcriptPath", "") or "").strip()
                    cp_path = str(store.auth_dir / f"tp_cp_{safe_obj}_{safe_sess}.json")
                    trusted_evidence = extract_trusted_evidence_from_transcript(
                        tp_path,
                        checkpoint_path=cp_path,
                        task_summary=str(contract.get("objective_summary") or ""),
                    )
                    sup_decision = evaluate_objective_progress(
                        obs,
                        contract,
                        workspace=stats["workspace"],
                        session_id=sess_id,
                        store=store,
                        trusted_evidence=trusted_evidence,
                    )
                    non_continue_out = {} if os.environ.get("AGY_OBJECTIVE_CONTRACT", "").strip() else {"decision": "stop"}
                    if payload.get("continuationActive") is True and sup_decision.state == SupervisorState.REDIRECT:
                        stop_out = non_continue_out
                    else:
                        sup_resp = to_stop_hook_response(sup_decision)
                        stop_out = sup_resp if sup_resp.get("decision") == "continue" else non_continue_out

                    host_dec = "continue" if stop_out.get("decision") == "continue" else "stop"
                    sup_telemetry.update({
                        "objective_id": safe_obj,
                        "contract_available": True,
                        "criteria_readiness": str(contract.get("criteria_readiness") or "READY"),
                        "evidence_count": len(trusted_evidence) + len(obs),
                        "internal_decision": (
                            sup_decision.internal_decision.value
                            if getattr(sup_decision, "internal_decision", None)
                            else sup_decision.state.value
                        ),
                        "decision_reason": str(sup_decision.reason or "")[:160],
                        "redirect_count": int(sup_decision.redirect_count),
                        "decision": host_dec,
                        "host_response_decision": host_dec,
                        "escalation_reason": (
                            str(sup_decision.reason or "")[:160]
                            if sup_decision.state == SupervisorState.ESCALATE
                            else ""
                        ),
                    })

                    # Best-effort durable sync to OutcomeStore without impacting hook SLA or mock isolation
                    try:
                        from agy_toolkit.outcome_store import OutcomeStore

                        ostore = OutcomeStore(stats["workspace"])
                        durable = sync_contract_to_outcome_store(
                            contract,
                            workspace_dir=stats["workspace"],
                            session_id=sess_id,
                            outcome_store=ostore,
                        )
                        if durable:
                            sup_telemetry["objective_revision"] = int(durable.get("revision", 1))
                            sup_telemetry["change_fingerprint"] = str(durable.get("current_change_fingerprint") or "")
                            sup_telemetry["capture_completeness"] = str(durable.get("capture_completeness") or "unknown")
                            ostore.record_redirect_decision(
                                obj_id,
                                decision=str(sup_telemetry["internal_decision"]),
                                guidance=str(sup_decision.guidance or ""),
                                host_response=stop_out,
                                increment_redirect=False,
                                session_id=sess_id,
                            )
                    except Exception as p_exc:
                        sup_telemetry["persistence_error"] = type(p_exc).__name__

                    if sup_decision.state in (SupervisorState.REDIRECT, SupervisorState.ESCALATE):
                        try:
                            from agy_toolkit.discover import record_pending_discovery_trigger

                            record_pending_discovery_trigger(
                                stats["workspace"],
                                trigger_type=f"supervisor_{sup_decision.state.value.lower()}",
                                objective_ref=obj_id,
                                evidence_ref=sup_decision.reason,
                            )
                        except Exception:
                            pass
            except Exception as sup_exc:
                err = sup_exc
                stop_out = {"decision": "stop"}
                sup_telemetry["persistence_error"] = type(sup_exc).__name__
        if advisor_staged > 0 or miner_staged > 0:
            try:
                from agy_toolkit.discover import record_pending_discovery_trigger

                t_type = "advisor_friction" if advisor_staged > 0 else "env_recovery_pattern"
                record_pending_discovery_trigger(
                    stats["workspace"],
                    trigger_type=t_type,
                    evidence_ref=f"miner={miner_staged},advisor={advisor_staged}",
                )
            except Exception:
                pass
        print(json.dumps(stop_out))
    except Exception as exc:
        ok = False
        err = exc
        print(json.dumps({"decision": "stop"}))
    finally:
        telemetry_payload = {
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


def _slice_steps_to_current_task(steps: list[dict], task_summary: str | None) -> list[dict]:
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
    return steps[match_idx:] if match_idx is not None else steps


def extract_trusted_evidence_from_transcript(
    tp_path: str,
    allowed_root: str | None = None,
    checkpoint_path: str | None = None,
    stats_out: dict | None = None,
    task_summary: str | None = None,
) -> list[dict]:
    """Parse host-generated Antigravity transcript records incrementally into trusted supervisor evidence."""
    from agy_toolkit.miner_core import file_lock, validate_transcript_path

    if stats_out is not None:
        stats_out["records_read"] = 0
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
                if isinstance(cp, dict) and cp.get("tp_real") == tp_real:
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
            steps = _slice_steps_to_current_task(steps, task_summary)

        new_evidence: list[dict] = []
        _WRITE_TOOLS = {"write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}
        for inv, res_step in _pair_invocations_with_results(steps):
            tname = str(inv.get("tool_name") or "")
            content_str = str(res_step.get("content") or "")
            if tname in _WRITE_TOOLS and inv.get("path"):
                step_status = str(res_step.get("status") or "").upper()
                ev_w: dict = {
                    "source": "host_transcript",
                    "trusted_host_verified": True,
                    "tool_name": tname,
                    "target_path": str(inv["path"]),
                    "outcome": "failed" if step_status == "ERROR" or res_step.get("error") else "succeeded",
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
            m_code = _EXIT_CODE_RE.search(content_str)
            if not m_code:
                continue
            code = int(m_code.group(1))
            from agy_toolkit.miner_core import _excerpt

            ev_item: dict = {
                "source": "host_transcript",
                "trusted_host_verified": True,
                "tool_name": "run_command",
                "outcome": "succeeded" if code == 0 else "failed",
                "command": str(inv["command"]),
                "exit_code": code,
                "output_excerpt": _excerpt(content_str, max_len=400),
            }
            if res_step.get("step_index") is not None:
                ev_item["step_index"] = res_step.get("step_index")
            ev_ts = _parse_iso_epoch(res_step.get("created_at"))
            if ev_ts is not None:
                ev_item["ts"] = ev_ts
            new_evidence.append(ev_item)

        combined = _bound_evidence_list(cached_evidence + new_evidence)
        if checkpoint_path:
            import tempfile

            tmp_path = None
            try:
                cp_dir = os.path.dirname(os.path.abspath(checkpoint_path))
                os.makedirs(cp_dir, exist_ok=True)
                fd, tmp_path = tempfile.mkstemp(prefix=".cp_", dir=cp_dir, text=True)
                with os.fdopen(fd, "w", encoding="utf-8") as cfh:
                    json.dump({"tp_real": tp_real, "offset": new_offset, "evidence": combined}, cfh)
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
