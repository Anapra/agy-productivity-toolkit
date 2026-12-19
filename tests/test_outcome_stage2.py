"""Stage 2 Acceptance & Integration Tests: Evidence Ledger, Change-Set Correlation, and Provenance."""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_toolkit import post_tool_use, universal_stop_miner
from agy_toolkit.evidence_ledger import (
    EvidenceLedger,
    EvidenceStatus,
    TestProvenance,
    VerificationLevel,
    VerificationMethodKind,
    compute_change_set,
)
from agy_toolkit.outcome_store import CriterionState, ObjectiveLifecycle, OutcomeStore


class TestStage2EvidenceLedger(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.ws = self.tmp / "ws"
        self.cli_home = self.tmp / "cli_home"
        self.sup_dir = self.tmp / "sup"
        self.tel_path = self.tmp / "telemetry" / "hooks.jsonl"
        self.ws.mkdir()
        self.cli_home.mkdir()
        self.sup_dir.mkdir()
        self.tel_path.parent.mkdir()
        self._env_patch = patch.dict(
            os.environ,
            {
                "AGY_CLI_HOME": str(self.cli_home),
                "AGY_SUPERVISOR_STATE_DIR": str(self.sup_dir),
                "AGENT_TELEMETRY_PATH": str(self.tel_path),
            },
        )
        self._env_patch.start()
        self.store = OutcomeStore(str(self.ws), auth_state_dir=str(self.sup_dir))
        self.ledger = EvidenceLedger(self.store)

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def _init_git_ws(self):
        subprocess.run(["git", "-C", str(self.ws), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.ws), "config", "user.email", "test@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.ws), "config", "user.name", "Test"], check=True, capture_output=True)
        (self.ws / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.ws / "other.py").write_text("X = 1\n", encoding="utf-8")
        (self.ws / "tests").mkdir(exist_ok=True)
        (self.ws / "tests" / "test_app.py").write_text("def test_add():\n    assert True\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.ws), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.ws), "commit", "-m", "init"], check=True, capture_output=True)

    def test_7_final_code_edit_after_passing_test_stales_affected_evidence(self):
        self._init_git_ws()
        obj = self.store.create_objective(
            title="Fix add",
            original_requirements="Fix add function",
            criteria=[
                {
                    "criterion_id": "c_app",
                    "description": "app verification command exits successfully",
                    "criterion_type": "command_exit_code",
                    "required_level": 2,
                    "watched_paths": ["app.py", "tests/test_app.py"],
                },
                {
                    "criterion_id": "c_other",
                    "description": "other verification command exits successfully",
                    "criterion_type": "command_exit_code",
                    "required_level": 2,
                    "watched_paths": ["other.py"],
                },
            ],
            verification_plan={"required_methods": ["unit_tests"]},
            session_id="s1",
        )
        # Edit app.py and verify c_app and c_other
        (self.ws / "app.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
        cs1 = compute_change_set(str(self.ws), watched_paths=["app.py", "tests/test_app.py"], observed_writes=[str(self.ws / "app.py")])
        self.ledger.record_change_set(obj["objective_id"], cs1, session_id="s1")

        v_app = self.ledger.record_verification(
            objective_id=obj["objective_id"],
            criterion_id="c_app",
            method_id="pytest_app",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="step:10",
            exit_status=0,
            command="pytest tests/test_app.py",
            output="1 passed in 0.05s",
            relevant_assertions=1,
            behavioural_evidence={
                "target_exercised": True,
                "runtime_execution_observed": True,
                "behaviour_checked": True,
                "expected_behavior_verified": True,
            },
            impl_fingerprint=cs1["impl_fingerprint"],
            test_fingerprint=cs1["test_fingerprint"],
            provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
        )
        self.assertEqual(v_app["evidence_status"], EvidenceStatus.VALID.value)
        self.assertEqual(v_app["verification_level"], int(VerificationLevel.COMMAND_EXITED_ZERO))

        cs_other = compute_change_set(str(self.ws), watched_paths=["other.py"])
        v_other = self.ledger.record_verification(
            objective_id=obj["objective_id"],
            criterion_id="c_other",
            method_id="pytest_other",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="step:11",
            exit_status=0,
            command="pytest tests/test_other.py",
            output="1 passed in 0.04s",
            relevant_assertions=1,
            behavioural_evidence={
                "target_exercised": True,
                "runtime_execution_observed": True,
                "behaviour_checked": True,
                "expected_behavior_verified": True,
            },
            impl_fingerprint=cs_other["impl_fingerprint"],
            test_fingerprint=cs_other["test_fingerprint"],
            provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
        )
        self.assertEqual(v_other["evidence_status"], EvidenceStatus.VALID.value)

        # Now make a final edit to app.py AFTER the passing test
        (self.ws / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        cs2 = compute_change_set(str(self.ws), watched_paths=["app.py", "tests/test_app.py"], observed_writes=[str(self.ws / "app.py")])
        cs_res = self.ledger.record_change_set(obj["objective_id"], cs2, session_id="s1")
        self.assertIn(v_app["verification_id"], cs_res["stale_verifications"])
        self.assertIn("c_app", cs_res["stale_criteria"])
        # Scoped invalidation: unrelated c_other stays VALID/VERIFIED
        self.assertNotIn("c_other", cs_res["stale_criteria"])

        reloaded = self.store.get_objective(obj["objective_id"])
        states = {c["criterion_id"]: c["state"] for c in reloaded["criteria"]}
        self.assertEqual(states["c_app"], CriterionState.STALE.value)
        self.assertEqual(states["c_other"], CriterionState.VERIFIED.value)
        # Objective cannot complete while c_app is STALE
        with self.assertRaises(Exception):
            self.store.transition_objective(obj["objective_id"], ObjectiveLifecycle.COMPLETED)

    def test_8_zero_tests_or_zero_assertions_cannot_prove_correctness(self):
        obj = self.store.create_objective(
            title="Zero test check",
            original_requirements="Fix parser",
            criteria=[{"criterion_id": "c1", "description": "tests pass", "criterion_type": "unit_tests"}],
            verification_plan={"required_methods": ["unit_tests"]},
        )
        v_empty = self.ledger.record_verification(
            objective_id=obj["objective_id"],
            criterion_id="c1",
            method_id="pytest_empty",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="step:1",
            exit_status=0,
            command="pytest",
            output="collected 0 items / no tests ran",
            provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
        )
        self.assertEqual(v_empty["evidence_status"], EvidenceStatus.INADEQUATE.value)
        self.assertLess(v_empty["verification_level"], int(VerificationLevel.TESTS_EXECUTED))

        v_no_assert = self.ledger.record_verification(
            objective_id=obj["objective_id"],
            criterion_id="c1",
            method_id="pytest_no_assert",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="step:2",
            exit_status=0,
            command="pytest",
            output="1 passed in 0.01s",
            relevant_assertions=0,
            provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
        )
        self.assertEqual(v_no_assert["evidence_status"], EvidenceStatus.INADEQUATE.value)
        reloaded = self.store.get_objective(obj["objective_id"])
        self.assertNotEqual(reloaded["criteria"][0]["state"], CriterionState.VERIFIED.value)

    def test_9_mock_bypassing_defect_cannot_establish_actual_behaviour(self):
        obj = self.store.create_objective(
            title="Mock bypass",
            original_requirements="Fix API client",
            criteria=[{"criterion_id": "c1", "description": "client works", "criterion_type": "integration_tests"}],
            verification_plan={"required_methods": ["integration_tests"]},
        )
        v = self.ledger.record_verification(
            objective_id=obj["objective_id"],
            criterion_id="c1",
            method_id="mocked_client_test",
            method_kind=VerificationMethodKind.INTEGRATION_TESTS.value,
            evidence_ref="step:3",
            exit_status=0,
            command="pytest tests/test_client.py",
            output="2 passed in 0.1s",
            mock_info={"has_mocks": True, "bypasses_target": True, "mocked_targets": ["ApiClient.send"]},
            provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
        )
        self.assertEqual(v["evidence_status"], EvidenceStatus.INADEQUATE.value)
        self.assertLess(v["verification_level"], int(VerificationLevel.CRITERION_VERIFIED))

    def test_10_test_provenance_distinguishes_existing_user_and_agent_created(self):
        obj = self.store.create_objective(
            title="Provenance test",
            original_requirements="User requires acceptance test",
            criteria=[{
                "criterion_id": "c_user",
                "description": "User acceptance check",
                "criterion_type": "project_acceptance_tests",
                "provenance": "USER_EXPLICIT",
            }],
            verification_plan={"required_methods": ["project_acceptance_tests"]},
        )
        # Agent-created test alone cannot substitute for user/project acceptance oracle
        v_agent = self.ledger.record_verification(
            objective_id=obj["objective_id"],
            criterion_id="c_user",
            method_id="agent_test_1",
            method_kind=VerificationMethodKind.PROJECT_ACCEPTANCE_TESTS.value,
            evidence_ref="step:4",
            exit_status=0,
            command="pytest tests/test_agent_new.py",
            output="3 passed in 0.1s",
            relevant_assertions=1,
            behavioural_evidence={
                "target_exercised": True,
                "runtime_execution_observed": True,
                "behaviour_checked": True,
                "expected_behavior_verified": True,
            },
            provenance=TestProvenance.AGENT_CREATED_TEST.value,
        )
        self.assertEqual(v_agent["provenance"], TestProvenance.AGENT_CREATED_TEST.value)
        self.assertEqual(v_agent["evidence_status"], EvidenceStatus.INADEQUATE.value)

        # User-provided test verifies criterion
        v_user = self.ledger.record_verification(
            objective_id=obj["objective_id"],
            criterion_id="c_user",
            method_id="user_accept_1",
            method_kind=VerificationMethodKind.PROJECT_ACCEPTANCE_TESTS.value,
            evidence_ref="step:5",
            exit_status=0,
            command="pytest tests/test_acceptance.py",
            output="3 passed in 0.2s",
            relevant_assertions=1,
            behavioural_evidence={
                "target_exercised": True,
                "runtime_execution_observed": True,
                "behaviour_checked": True,
                "expected_behavior_verified": True,
            },
            provenance=TestProvenance.USER_PROVIDED_TEST.value,
        )
        self.assertEqual(v_user["provenance"], TestProvenance.USER_PROVIDED_TEST.value)
        self.assertEqual(v_user["evidence_status"], EvidenceStatus.INADEQUATE.value)
        self.assertNotEqual(self.store.get_objective(obj["objective_id"])["criteria"][0]["state"], CriterionState.VERIFIED.value)

    def test_11_dry_run_cannot_satisfy_live_e2e(self):
        obj = self.store.create_objective(
            title="Live E2E",
            original_requirements="Deploy and run live E2E verification",
            criteria=[{"criterion_id": "c_e2e", "description": "Live E2E", "criterion_type": "e2e_tests"}],
            verification_plan={"required_methods": ["e2e_tests"]},
            require_live_e2e=True,
        )
        v_dry = self.ledger.record_verification(
            objective_id=obj["objective_id"],
            criterion_id="c_e2e",
            method_id="e2e_dry",
            method_kind=VerificationMethodKind.E2E_TESTS.value,
            evidence_ref="step:6",
            exit_status=0,
            command="pytest tests/test_e2e.py --dry-run",
            output="1 passed in 0.01s",
            is_dry_run=True,
            provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
        )
        self.assertEqual(v_dry["evidence_status"], EvidenceStatus.INADEQUATE.value)
        self.assertIn("Dry run", v_dry["result_summary"])

    def test_12_missing_native_write_evidence_surfaces_incomplete_capture(self):
        self._init_git_ws()
        (self.ws / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
        obj = self.store.create_objective(
            title="Incomplete capture",
            original_requirements="Edit app.py",
            criteria=[{"criterion_id": "c1", "description": "tests pass", "criterion_type": "unit_tests"}],
            verification_plan={"required_methods": ["unit_tests"]},
        )
        cs = compute_change_set(str(self.ws), observed_writes=[], require_write_observation=True)
        self.assertEqual(cs["capture_completeness"], "incomplete")
        self.assertIn("native_write_evidence_missing", cs["missing_sources"])
        self.ledger.record_change_set(obj["objective_id"], cs)

        v = self.ledger.record_verification(
            objective_id=obj["objective_id"],
            criterion_id="c1",
            method_id="pytest_app",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="step:7",
            exit_status=0,
            command="pytest",
            output="1 passed in 0.05s",
            impl_fingerprint=cs["impl_fingerprint"],
        )
        self.assertEqual(v["evidence_status"], EvidenceStatus.INADEQUATE.value)
        self.assertIn("incomplete", v["result_summary"].lower())

    def test_post_tool_use_and_transcript_extract_native_writes(self):
        payload = {
            "conversationId": "conv-ptu-1",
            "cwd": str(self.ws),
            "workspacePaths": [str(self.ws)],
            "stepIdx": 2,
            "error": "",
            "result": "Made 1 replacement in app.py",
            "toolCall": {
                "id": "call_123",
                "name": "edit_file",
                "args": {"Path": str(self.ws / "app.py"), "Target": "a", "Replacement": "b"},
            },
        }
        buf = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", buf), \
             patch.object(post_tool_use, "emit_hook_event"):
            post_tool_use.main()
        self.assertEqual(json.loads(buf.getvalue().strip()), {})
        recs = post_tool_use.load_post_tool_records(str(self.ws), "conv-ptu-1")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["tool_name"], "edit_file")
        self.assertEqual(recs[0]["changed_paths"], ["app.py"])

        # Transcript extraction also captures native write_file/edit_file + run_command output excerpt
        tp = self.cli_home / "brain" / "conv-ptu-1" / "transcript_full.jsonl"
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(
            json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "write_file", "args": {"Path": str(self.ws / "new.py"), "Content": "x=1"}}],
            }) + "\n" + json.dumps({
                "step_index": 2,
                "type": "GENERIC",
                "status": "DONE",
                "content": "Created file.",
            }) + "\n" + json.dumps({
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}],
            }) + "\n" + json.dumps({
                "step_index": 4,
                "type": "GENERIC",
                "status": "DONE",
                "content": "Command exited with code 0.\n3 passed in 0.12s",
            }) + "\n",
            encoding="utf-8",
        )
        ev = universal_stop_miner.extract_trusted_evidence_from_transcript(str(tp), allowed_root=str(self.cli_home))
        self.assertEqual(len(ev), 2)
        self.assertEqual(ev[0]["tool_name"], "write_file")
        self.assertEqual(ev[0]["target_path"], str(self.ws / "new.py"))
        self.assertEqual(ev[1]["tool_name"], "run_command")
        self.assertIn("3 passed", ev[1]["output_excerpt"])


if __name__ == "__main__":
    unittest.main()
