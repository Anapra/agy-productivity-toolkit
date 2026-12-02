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
        print(json.dumps({"decision": "stop"}))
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


if __name__ == "__main__":
    main()
