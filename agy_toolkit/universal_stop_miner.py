#!/usr/bin/env python3
"""
Universal Stop Hook: Candidate Pattern Miner
Thin wrapper over agy_toolkit.miner_core with zero-PII latency telemetry.
"""
import json
import os
import sys
import time

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit.hook_telemetry import emit_hook_event, ms_since  # noqa: E402
from agy_toolkit.miner_core import resolve_target_workspace, run_stop_mine_with_stats  # noqa: E402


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
        _, stats = run_stop_mine_with_stats(payload)
        miner_staged = int(stats.get("candidates_staged", 0))
        advisor_staged = 0
        try:
            from agy_toolkit.efficiency_advisor import run_efficiency_advisory

            adv_res = run_efficiency_advisory(
                stats["workspace"],
                dry_run=False,
                allow_cli_sync=False,
                new_steps_delta=stats.get("new_steps_delta", 0),
            )
            if isinstance(adv_res, dict):
                advisor_staged = int(adv_res.get("staged_count", 0))
        except Exception:
            pass
        stats["miner_candidates_staged"] = miner_staged
        stats["advisor_candidates_staged"] = advisor_staged
        stats["candidates_staged"] = miner_staged + advisor_staged
        stop_out = {"decision": "stop"}
        fully_idle = payload.get("fullyIdle")
        contract_path = os.environ.get("AGY_OBJECTIVE_CONTRACT", "").strip()
        if contract_path and fully_idle is not False:
            try:
                from agy_toolkit.objective_guard import load_objective_contract
                from agy_toolkit.objective_supervisor import (
                    ObservationStore,
                    evaluate_objective_progress,
                    to_stop_hook_response,
                )

                contract, contract_err = load_objective_contract(contract_path)
                if contract and not contract_err:
                    obj_id = str(contract.get("objective_id", "default"))
                    sess_id = str(payload.get("conversationId") or payload.get("sessionId") or "default")
                    store = ObservationStore(stats["workspace"])
                    obs = store.load(objective_id=obj_id, session_id=sess_id)
                    tp_path = str(payload.get("transcriptPath", "") or "").strip()
                    cp_path = str(store.auth_dir / f"tp_cp_{obj_id}_{sess_id}.json")
                    trusted_evidence = extract_trusted_evidence_from_transcript(tp_path, checkpoint_path=cp_path)
                    sup_decision = evaluate_objective_progress(
                        obs,
                        contract,
                        workspace=stats["workspace"],
                        session_id=sess_id,
                        store=store,
                        trusted_evidence=trusted_evidence,
                    )
                    sup_resp = to_stop_hook_response(sup_decision)
                    stop_out = sup_resp if sup_resp.get("decision") == "continue" else {}
                    if sup_decision.state.value in ("redirect", "escalate"):
                        try:
                            from agy_toolkit.discover import record_pending_discovery_trigger

                            record_pending_discovery_trigger(
                                stats["workspace"],
                                trigger_type=f"supervisor_{sup_decision.state.value}",
                                objective_ref=obj_id,
                                evidence_ref=sup_decision.reason,
                            )
                        except Exception:
                            pass
            except Exception as sup_exc:
                err = sup_exc
                stop_out = {"decision": "stop"}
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
        emit_hook_event(
            "Stop",
            {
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
            },
        )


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


def extract_trusted_evidence_from_transcript(
    tp_path: str,
    allowed_root: str | None = None,
    checkpoint_path: str | None = None,
    stats_out: dict | None = None,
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

        if offset == 0 and file_size > INITIAL_TAIL_BYTES:
            offset = file_size - INITIAL_TAIL_BYTES

        steps: list[dict] = []
        new_offset = offset
        try:
            with open(tp_real, "r", encoding="utf-8") as tfh:
                tfh.seek(offset)
                if offset > 0 and not cached_evidence:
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

        new_evidence: list[dict] = []
        for inv, res_step in _pair_invocations_with_results(steps):
            if inv.get("tool_name") != "run_command" or not inv.get("command"):
                continue
            m_code = _EXIT_CODE_RE.search(str(res_step.get("content") or ""))
            if not m_code:
                continue
            code = int(m_code.group(1))
            new_evidence.append({
                "source": "host_transcript",
                "trusted_host_verified": True,
                "tool_name": "run_command",
                "outcome": "succeeded" if code == 0 else "failed",
                "command": str(inv["command"]),
                "exit_code": code,
            })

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
