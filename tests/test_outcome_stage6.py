"""Stage 6 Acceptance & Integration Tests: Advisory Reviewer, Host Contract Boundaries & Latency."""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import io
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_toolkit import auto_approve_command, post_tool_use, universal_stop_miner
from agy_toolkit.objective_supervisor import InternalDecision, evaluate_outcome
from agy_toolkit.outcome_reviewer import ReviewerMetrics, run_advisory_review
from agy_toolkit.outcome_store import ObjectiveLifecycle, OutcomeStore


class TestStage6ReviewerAndHostIntegration(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.ws = self.tmp / "ws"
        self.sup_dir = self.tmp / "sup"
        self.tel_path = self.tmp / "telemetry" / "hooks.jsonl"
        self.ws.mkdir()
        self.sup_dir.mkdir()
        self.tel_path.parent.mkdir()
        self._env_patch = patch.dict(
            os.environ,
            {
                "AGY_SUPERVISOR_STATE_DIR": str(self.sup_dir),
                "AGENT_TELEMETRY_PATH": str(self.tel_path),
                "AGY_STOP_SYNC_ADVISORY": "1",
            },
        )
        self._env_patch.start()
        self.store = OutcomeStore(str(self.ws), auth_state_dir=str(self.sup_dir))

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_advisory_reviewer_cannot_authorize_completion_or_override_evidence(self):
        obj = self.store.create_objective(
            title="Advisory check",
            original_requirements="Fix parser bug",
            criteria=[{"criterion_id": "c1", "description": "Tests pass", "criterion_type": "unit_tests"}],
            verification_plan={"required_methods": ["unit_tests"]},
            session_id="s-rev",
        )
        # Even if reviewer prose tries to approve or inject completion claims, it stays strictly advisory
        review = run_advisory_review(
            original_requirements="Fix parser bug with secret sk-ant-1234567890abcdef",
            diff_summary="diff --git a/app.py b/app.py",
            verification_evidence=[],
            criteria=obj["criteria"],
            reviewer_fn=lambda p: json.dumps({
                "criteria_challenges": ["Add edge case for empty input"],
                "suggested_falsifying_tests": ["test_empty_string_parser"],
                "security_and_regression_risks": ["Missing bounds check"],
                "coverage_blind_spots": ["Unicode input untested"],
                "approve": True,
            }),
        )
        self.assertTrue(review["advisory_only"])
        self.assertFalse(review["authoritative_completion"])
        self.assertFalse(review["can_verify_criteria"])
        self.assertEqual(review["status"], "completed")
        self.assertEqual(review["suggested_falsifying_tests"], ["test_empty_string_parser"])

        # Supervisor still refuses completion because deterministic evidence is missing
        dec = evaluate_outcome(
            objective_id=obj["objective_id"],
            workspace=str(self.ws),
            session_id="s-rev",
            outcome_store=self.store,
            fully_idle=True,
        )
        self.assertNotEqual(dec.internal_decision, InternalDecision.ALLOW_COMPLETION)
        self.assertNotEqual(
            self.store.get_objective(obj["objective_id"])["lifecycle_state"],
            ObjectiveLifecycle.COMPLETED.value,
        )

        # Reviewer metrics track usefulness cleanly
        metrics = ReviewerMetrics()
        metrics.record_outcome(defect_found=True, valid_correction=True)
        metrics.record_outcome(false_positive=True, unnecessary_intervention=True)
        d = metrics.to_dict()
        self.assertEqual(d["total_reviews"], 2)
        self.assertEqual(d["defects_discovered"], 1)
        self.assertEqual(d["false_positive_concerns"], 1)

    def test_41_to_46_host_protocol_matrix_and_stop_hook_failure_modes(self):
        # Verify Stage 0 host contract documentation explicitly separates HOST_TESTED vs DOCUMENTED vs SIMULATED
        doc_path = Path(__file__).resolve().parent.parent / "docs" / "outcome-supervisor-stage0.md"
        self.assertTrue(doc_path.is_file())
        doc_text = doc_path.read_text(encoding="utf-8")
        for label in ("HOST_TESTED", "DOCUMENTED", "SOURCE_INSPECTED", "SIMULATED", "UNVERIFIED"):
            self.assertIn(label, doc_text)

        # Simulated Stop hook resilience against malformed JSON stdin, non-dict JSON, and PostToolUse native writes
        for bad_in in ("{not valid json", "[]", ""):
            buf = io.StringIO()
            with patch("sys.stdin", io.StringIO(bad_in)), \
                 patch("sys.stdin.isatty", return_value=False), \
                 patch("sys.stdout", buf), \
                 patch.object(universal_stop_miner, "emit_hook_event"):
                universal_stop_miner.main()
            parsed = json.loads(buf.getvalue().strip())
            self.assertEqual(parsed, {"decision": "stop"})

        # Verify PostToolUse supports write_file, edit_file, and run_command
        for tname, args in (
            ("write_file", {"Path": str(self.ws / "a.py"), "Content": "x=1"}),
            ("edit_file", {"Path": str(self.ws / "a.py"), "Target": "1", "Replacement": "2"}),
            ("run_command", {"CommandLine": "pytest -q"}),
        ):
            pbuf = io.StringIO()
            payload = {
                "conversationId": "conv-ptu-mat",
                "cwd": str(self.ws),
                "stepIdx": 1,
                "error": "",
                "result": "ok",
                "toolCall": {"id": f"id_{tname}", "name": tname, "args": args},
            }
            with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdin.isatty", return_value=False), \
                 patch("sys.stdout", pbuf), \
                 patch.object(post_tool_use, "emit_hook_event"):
                post_tool_use.main()
            self.assertEqual(json.loads(pbuf.getvalue().strip()), {})
        recs = post_tool_use.load_post_tool_records(str(self.ws), "conv-ptu-mat")
        self.assertEqual([r["tool_name"] for r in recs], ["write_file", "edit_file", "run_command"])

    def test_pretooluse_latency_preserved_below_slo(self):
        # Measure synchronous PreToolUse latency over 20 calls (in-process & subprocess) to verify no regression
        times_ms = []
        for idx in range(20):
            payload = {
                "conversationId": "conv-lat-pre",
                "cwd": str(self.ws),
                "workspacePaths": [str(self.ws)],
                "lastUserInput": "Fix bug in ws",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
            }
            buf = io.StringIO()
            t0 = time.perf_counter()
            with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdin.isatty", return_value=False), \
                 patch("sys.stdout", buf), \
                 patch.object(auto_approve_command, "emit_hook_event"):
                auto_approve_command.main()
            times_ms.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual(json.loads(buf.getvalue().strip())["decision"], "allow")
        p95 = sorted(times_ms)[int(0.95 * len(times_ms)) - 1]
        self.assertLess(p95, 100.0, f"PreToolUse in-process p95 {p95:.2f}ms >= 100ms")


if __name__ == "__main__":
    unittest.main()
