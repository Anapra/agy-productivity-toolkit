"""Stage 8 P1 tests: Criterion-specific verification integrity & anti-laundering."""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_toolkit import universal_stop_miner
from agy_toolkit.criteria_policy import TaskType, derive_acceptance_criteria
from agy_toolkit.evidence_ledger import (
    EvidenceLedger,
    EvidenceStatus,
    TestProvenance,
    VerificationLevel,
    VerificationMethodKind,
    assess_verification_adequacy,
)
from agy_toolkit.objective_guard import resolve_or_create_session_contract
from agy_toolkit.outcome_store import CriterionState, ObjectiveLifecycle, OutcomeStore


def _init_git(ws: str) -> None:
    subprocess.run(["git", "-C", ws, "init", "-q"], check=True)
    subprocess.run(["git", "-C", ws, "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", ws, "config", "user.name", "Test User"], check=True)


class TestStage8VerificationIntegrity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="agy_stage8_p1_")
        self.ws = os.path.join(self.tmp, "ws")
        self.cli_home = os.path.join(self.tmp, "cli_home")
        self.priv = os.path.join(self.tmp, "priv")
        os.makedirs(self.ws, exist_ok=True)
        os.makedirs(self.cli_home, exist_ok=True)
        os.makedirs(self.priv, exist_ok=True)
        self._env_patch = patch.dict(
            os.environ,
            {
                "AGY_CLI_HOME": self.cli_home,
                "AGY_PRIVATE_DIR": self.priv,
                "AGY_STOP_SYNC_ADVISORY": "1",
            },
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_stop(self, payload: dict) -> dict:
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", out), \
             patch.object(universal_stop_miner, "emit_hook_event"):
            universal_stop_miner.main()
        return json.loads(out.getvalue().strip() or "{}")

    def _seed_derived_session(self, sess_id: str, prompt: str) -> tuple[dict, str]:
        tp = os.path.join(self.cli_home, "brain", sess_id, "transcript.jsonl")
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        Path(tp).write_text(
            json.dumps({
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-12-14T10:00:00Z",
                "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>",
            }) + "\n",
            encoding="utf-8",
        )
        payload = {"conversationId": sess_id, "cwd": self.ws, "workspacePaths": [self.ws], "lastUserInput": prompt}
        contract, err, _ = resolve_or_create_session_contract(payload, self.ws, private_dir=self.priv, create=True)
        self.assertIsNone(err)
        self.assertIsNotNone(contract)
        return contract, tp

    def test_0_criteria_policy_derives_explicit_identity_and_never_fabricates_paths(self) -> None:
        Path(self.ws, "calc.py").write_text("def add(a, b): return a - b\n", encoding="utf-8")
        derived = derive_acceptance_criteria("Fix bug in calc.py where negatives fail", workspace_dir=self.ws)
        self.assertEqual(derived["task_type"], TaskType.BUG_FIX.value)
        cids = {c["criterion_id"]: c for c in derived["criteria"]}
        self.assertIn("bug_repro_and_regression", cids)
        self.assertIn("affected_tests_pass", cids)
        self.assertEqual(cids["bug_repro_and_regression"]["relevant_impl_paths"], ["calc.py"])
        # test_calc.py does not exist yet -> must not fabricate non-existent test paths
        self.assertEqual(cids["bug_repro_and_regression"]["relevant_test_paths"], [])
        self.assertTrue(cids["bug_repro_and_regression"]["evidence_needed"])
        self.assertEqual(cids["bug_repro_and_regression"]["required_level"], int(VerificationLevel.DEFECT_DISCRIMINATED))
        self.assertNotEqual(
            cids["bug_repro_and_regression"]["required_method"],
            cids["affected_tests_pass"]["required_method"],
        )

    def test_1_2_8_unrelated_pytest_fails_while_correlated_regression_and_suite_complete(self) -> None:
        _init_git(self.ws)
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        Path(self.ws, "tests", "test_unrelated.py").write_text(
            "def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8"
        )
        Path(self.ws, "tests", "test_calc.py").write_text(
            "from calc import add\n\ndef test_pos():\n    assert add(0, 0) == 0\n", encoding="utf-8"
        )
        subprocess.run(["git", "-C", self.ws, "add", "."], check=True)
        subprocess.run(["git", "-C", self.ws, "commit", "-q", "-m", "init"], check=True)

        contract, tp = self._seed_derived_session("sess-u1", "Fix add bug in calc.py")
        obj_id = contract["objective_id"]

        # Edit calc.py and run ONLY unrelated test
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "edit_file", "args": {"Path": os.path.join(self.ws, "calc.py")}}],
            }) + "\n")
            fh.write(json.dumps({"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "Edited"}) + "\n")
            fh.write(json.dumps({
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_unrelated.py"}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 4,
                "type": "GENERIC",
                "content": "Command exited with code 0.\n1 passed in 0.01s",
            }) + "\n")

        resp1 = self._run_stop({"conversationId": "sess-u1", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        self.assertEqual(resp1.get("decision"), "stop")

        store = OutcomeStore(self.ws)
        ledger = EvidenceLedger(store)
        verifs1 = ledger.list_verifications(obj_id)
        self.assertTrue(verifs1)
        for vr in verifs1:
            self.assertEqual(vr["evidence_status"], EvidenceStatus.INADEQUATE.value)
            self.assertLess(vr["verification_level"], int(VerificationLevel.CRITERION_VERIFIED))
        obj1 = store.get_objective(obj_id)
        self.assertNotEqual(obj1["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)
        self.assertTrue(all(c["state"] != CriterionState.VERIFIED.value for c in obj1["criteria"]))

        # Now add a targeted regression test covering calc.py AND run it + existing test_calc.py
        Path(self.ws, "tests", "test_calc_regression.py").write_text(
            "from calc import add\n\ndef test_add_regression():\n    assert add(2, 3) == 5\n    assert add(-1, 4) == 3\n",
            encoding="utf-8",
        )
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 5,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "write_file", "args": {"Path": os.path.join(self.ws, "tests", "test_calc_regression.py")}}],
            }) + "\n")
            fh.write(json.dumps({"step_index": 6, "type": "GENERIC", "status": "DONE", "content": "Created"}) + "\n")
            fh.write(json.dumps({
                "step_index": 7,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_calc_regression.py"}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 8,
                "type": "GENERIC",
                "content": "Command exited with code 0.\n1 passed in 0.02s",
            }) + "\n")

        # Runtime replay is disabled without an OS isolation boundary, so the bug regression remains unverified.
        resp2 = self._run_stop({"conversationId": "sess-u1", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        self.assertEqual(resp2.get("decision"), "stop")
        obj2 = store.get_objective(obj_id)
        cstates2 = {c["criterion_id"]: c["state"] for c in obj2["criteria"]}
        self.assertNotEqual(cstates2["bug_repro_and_regression"], CriterionState.VERIFIED.value)
        self.assertNotEqual(cstates2["affected_tests_pass"], CriterionState.VERIFIED.value)

        # Now run existing calc suite -> genuine fix with separate evidence completes!
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 9,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_calc.py"}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 10,
                "type": "GENERIC",
                "content": "Command exited with code 0.\n1 passed in 0.01s",
            }) + "\n")

        resp3 = self._run_stop({"conversationId": "sess-u1", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        self.assertIn(resp3.get("decision"), ("continue", "stop"))
        obj3 = store.get_objective(obj_id)
        self.assertNotEqual(obj3["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)
        self.assertTrue(any(c["state"] != CriterionState.VERIFIED.value for c in obj3["criteria"]))

    def test_3_generic_single_pytest_cannot_satisfy_both_feature_acceptance_and_regression(self) -> None:
        Path(self.ws, "feature_export.py").write_text("def export_csv(): return 'ok'\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        Path(self.ws, "tests", "test_feature_export.py").write_text(
            "from feature_export import export_csv\n\ndef test_export():\n    assert export_csv() == 'ok'\n",
            encoding="utf-8",
        )
        Path(self.ws, "tests", "test_existing_core.py").write_text(
            "def test_core():\n    assert 2 * 2 == 4\n", encoding="utf-8"
        )
        contract, tp = self._seed_derived_session("sess-feat", "Implement export_csv feature in feature_export.py")
        obj_id = contract["objective_id"]

        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_feature_export.py"}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 2,
                "type": "GENERIC",
                "content": "Command exited with code 0.\n1 passed in 0.01s",
            }) + "\n")

        resp = self._run_stop({"conversationId": "sess-feat", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        self.assertEqual(resp.get("decision"), "stop")
        obj = OutcomeStore(self.ws).get_objective(obj_id)
        cstates = {c["criterion_id"]: c["state"] for c in obj["criteria"]}
        self.assertNotEqual(cstates["feature_acceptance_tests"], CriterionState.VERIFIED.value)
        self.assertNotEqual(cstates["feature_regression_suite"], CriterionState.VERIFIED.value)

    def test_4_5_zero_or_missing_assertions_cannot_verify_criterion(self) -> None:
        # 5: Direct adequacy check with relevant_assertions=None + empty manifest fails closed
        lvl, st, reason = assess_verification_adequacy(
            method_kind=VerificationMethodKind.REGRESSION_TESTS.value,
            exit_status=0,
            command="pytest",
            output="1 passed in 0.01s",
            relevant_assertions=None,
        )
        self.assertEqual(st, EvidenceStatus.INADEQUATE)
        self.assertLess(int(lvl), int(VerificationLevel.CRITERION_VERIFIED))
        self.assertIn("missing", reason.lower())

        # 4: AST catches trivial/zero-assertion test file in real workspace
        Path(self.ws, "calc.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        Path(self.ws, "tests", "test_calc.py").write_text(
            "from calc import add\n\ndef test_empty():\n    add(1, 2)\n    assert True\n",
            encoding="utf-8",
        )
        contract, tp = self._seed_derived_session("sess-noassert", "Fix bug in calc.py")
        obj_id = contract["objective_id"]
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_calc.py"}}],
            }) + "\n")
            fh.write(json.dumps({"step_index": 2, "type": "GENERIC", "content": "Command exited with code 0.\n1 passed"}) + "\n")

        resp = self._run_stop({"conversationId": "sess-noassert", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        self.assertEqual(resp.get("decision"), "stop")
        verifs = EvidenceLedger(OutcomeStore(self.ws)).list_verifications(obj_id)
        self.assertTrue(verifs)
        self.assertEqual(verifs[0]["evidence_status"], EvidenceStatus.INADEQUATE.value)

    def test_6_7_stale_fingerprint_and_target_bypass_mock_cannot_verify(self) -> None:
        Path(self.ws, "calc.py").write_text("def add(a, b): return a - b\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        # Mock patches calc.add directly -> bypasses_target=True caught by AST!
        Path(self.ws, "tests", "test_calc.py").write_text(
            "from unittest.mock import patch\nimport calc\n\n@patch('calc.add', return_value=5)\ndef test_calc_mocked(_m):\n    assert calc.add(2, 3) == 5\n",
            encoding="utf-8",
        )
        contract, tp = self._seed_derived_session("sess-mock", "Fix add bug in calc.py")
        obj_id = contract["objective_id"]
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_calc.py"}}],
            }) + "\n")
            fh.write(json.dumps({"step_index": 2, "type": "GENERIC", "content": "Command exited with code 0.\n1 passed"}) + "\n")

        resp = self._run_stop({"conversationId": "sess-mock", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        self.assertEqual(resp.get("decision"), "stop")
        verifs = EvidenceLedger(OutcomeStore(self.ws)).list_verifications(obj_id)
        self.assertTrue(verifs)
        self.assertEqual(verifs[0]["evidence_status"], EvidenceStatus.INADEQUATE.value)
        self.assertTrue(verifs[0]["mock_info"].get("bypasses_target"))

        # Stale fingerprint cannot verify current implementation
        store = OutcomeStore(self.ws)
        ledger = EvidenceLedger(store)
        v_stale = ledger.record_verification(
            objective_id=obj_id,
            criterion_id="bug_repro_and_regression",
            method_id="stale_direct",
            method_kind=VerificationMethodKind.REGRESSION_TESTS.value,
            evidence_ref="step:99",
            exit_status=0,
            command="pytest tests/test_calc.py",
            output="1 passed",
            test_manifest=["tests/test_calc.py::test_x"],
            relevant_assertions=1,
            criterion_correlated=True,
            behavioural_evidence={
                "target_exercised": True,
                "behaviour_checked": True,
                "runtime_execution_observed": True,
                "expected_behavior_verified": True,
                "defect_discriminated": True,
                "criterion_correlated": True,
            },
            impl_fingerprint="old_impl_hash_v0",
            provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
        )
        # First record change_set with new impl hash then check stale detection
        from agy_toolkit.evidence_ledger import compute_change_set

        cs_new = compute_change_set(self.ws, watched_paths=["calc.py"])
        ledger.record_change_set(obj_id, cs_new, session_id="sess-mock")
        v_stale2 = ledger.record_verification(
            objective_id=obj_id,
            criterion_id="bug_repro_and_regression",
            method_id="stale_direct2",
            method_kind=VerificationMethodKind.REGRESSION_TESTS.value,
            evidence_ref="step:100",
            exit_status=0,
            command="pytest tests/test_calc.py",
            output="1 passed",
            test_manifest=["tests/test_calc.py::test_x"],
            relevant_assertions=1,
            criterion_correlated=True,
            behavioural_evidence={
                "target_exercised": True,
                "behaviour_checked": True,
                "runtime_execution_observed": True,
                "expected_behavior_verified": True,
                "defect_discriminated": True,
                "criterion_correlated": True,
            },
            impl_fingerprint="stale_hash_differs",
            provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
        )
        self.assertEqual(v_stale2["evidence_status"], EvidenceStatus.INADEQUATE.value)
        _ = v_stale

    def test_verbose_pytest_tail_summary_preserved_in_post_tool_and_transcript(self) -> None:
        from agy_toolkit.evidence_ledger import parse_test_counts
        from agy_toolkit.post_tool_use import build_post_tool_record

        long_pytest_stdout = (
            "Command exited with code 0.\n\nCommand output:\n"
            + "=" * 60 + " test session starts " + "=" * 60 + "\n"
            + "platform linux -- Python 3.12.3, pytest-9.0.2, pluggy-1.6.0 -- /usr/bin/python3\n"
            + ("cachedir: .pytest_cache\nrootdir: /tmp/demo_repo\ncollecting ... " + "x" * 350 + "\n")
            + "collected 3 items\n\n"
            + "tests/test_calc.py::test_add_positive PASSED [ 33%]\n"
            + "tests/test_calc.py::test_add_negative PASSED [ 66%]\n"
            + "tests/test_unrelated.py::test_truth PASSED [100%]\n\n"
            + "=" * 30 + " 3 passed in 0.05s " + "=" * 30 + "\n"
        )
        # 1) PostToolUse record keeps trailing passed summary within strict cap
        rec = build_post_tool_record(
            {
                "conversationId": "sess-tail",
                "stepIdx": 4,
                "toolCall": {
                    "id": "tc-tail-1",
                    "name": "run_command",
                    "arguments": {"CommandLine": "python3 -m pytest -v"},
                },
                "result": long_pytest_stdout,
            },
            workspace_dir=self.ws,
            private_dir=self.priv,
        )
        self.assertEqual(rec["outcome"], "succeeded")
        self.assertEqual(rec["command_exit_code"], 0)
        self.assertIn("3 passed", rec["result_summary"])
        executed, passed, failed, skipped = parse_test_counts(rec["result_summary"])
        self.assertEqual((executed, passed, failed, skipped), (3, 3, 0, 0))

        # 2) Transcript extraction keeps trailing passed summary
        tp = Path(self.tmp) / "transcript_tail.jsonl"
        tp.write_text(
            "\n".join(
                [
                    json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "Fix add bug in calc.py"}),
                    json.dumps(
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "tool_calls": [
                                {"name": "run_command", "args": {"CommandLine": "python3 -m pytest -v"}}
                            ],
                        }
                    ),
                    json.dumps(
                        {
                            "step_index": 2,
                            "type": "GENERIC",
                            "content": long_pytest_stdout,
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        evs = universal_stop_miner.extract_trusted_evidence_from_transcript(
            str(tp),
            allowed_root=self.tmp,
            checkpoint_path=os.path.join(self.tmp, "tail_cache.json"),
            task_summary="Fix add bug in calc.py",
        )
        cmd_evs = [e for e in evs if e.get("tool_name") == "run_command"]
        self.assertEqual(len(cmd_evs), 1)
        self.assertIn("3 passed", cmd_evs[0]["output_excerpt"])
        t_executed, t_passed, t_failed, t_skipped = parse_test_counts(cmd_evs[0]["output_excerpt"])
        self.assertEqual((t_executed, t_passed, t_failed, t_skipped), (3, 3, 0, 0))

    def test_tail_secret_canary_still_redacted_with_preserve_tail(self) -> None:
        from agy_toolkit.miner_core import _excerpt
        from agy_toolkit.post_tool_use import build_post_tool_record

        canary = "AIzaSyStage8TailCanarySecret9999999999"
        long_with_tail_secret = ("prefix " * 120) + f" token={canary}\n=== 1 passed in 0.01s ==="
        rec = build_post_tool_record(
            {
                "conversationId": "sess-tail-sec",
                "toolCall": {
                    "id": "tc-sec-1",
                    "name": "run_command",
                    "arguments": {"CommandLine": "pytest -v"},
                },
                "result": f"Command exited with code 0.\n{long_with_tail_secret}",
            },
            workspace_dir=self.ws,
            private_dir=self.priv,
        )
        self.assertNotIn(canary, json.dumps(rec))
        excerpt_val = _excerpt(long_with_tail_secret, max_len=600, preserve_tail=True)
        self.assertNotIn(canary, excerpt_val)
        self.assertIn("REDACTED", excerpt_val)

    def test_full_suite_with_unrelated_test_file_still_correlates_relevant_tests(self) -> None:
        from agy_toolkit.evidence_ledger import inspect_test_execution

        Path(self.ws, "tests").mkdir(parents=True, exist_ok=True)
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        Path(self.ws, "tests", "test_calc.py").write_text(
            "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8"
        )
        Path(self.ws, "tests", "test_unrelated.py").write_text(
            "def test_ok():\n    assert True\n", encoding="utf-8"
        )
        derived = derive_acceptance_criteria("Fix add bug in calc.py", workspace_dir=self.ws)
        bug_crit = next(c for c in derived["criteria"] if c["criterion_id"] == "bug_repro_and_regression")

        only_unrel = inspect_test_execution(
            self.ws, "pytest tests/test_unrelated.py", criterion=bug_crit, observed_changed_files=["calc.py"]
        )
        self.assertFalse(only_unrel["criterion_correlated"])
        self.assertEqual(only_unrel["correlation_reason"], "explicitly_unrelated_test_target")

        full_suite = inspect_test_execution(
            self.ws, "python3 -m pytest -v", criterion=bug_crit, observed_changed_files=["calc.py"]
        )
        self.assertTrue(full_suite["criterion_correlated"])


if __name__ == "__main__":
    unittest.main()
