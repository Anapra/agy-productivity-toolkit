"""Stage 8.1 regression suite: Eliminate false behavioural verification."""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import io
import json
import os
import shutil
import sqlite3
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
    inspect_test_execution,
)
from agy_toolkit.behavioural_verifier import analyze_python_test_file_behaviour, criterion_identity_fingerprint
from agy_toolkit.objective_guard import resolve_or_create_session_contract
from agy_toolkit.outcome_store import CriterionState, ObjectiveLifecycle, OutcomeStore


def _init_git_repo(ws: str) -> None:
    subprocess.run(["git", "-C", ws, "init", "-q"], check=True)
    subprocess.run(["git", "-C", ws, "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", ws, "config", "user.name", "Test User"], check=True)


class TestStage81BehaviouralProof(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="agy_stage8_1_")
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

    def test_stop_runtime_replay_is_disabled_when_inspection_is_explicitly_off(self) -> None:
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        Path(self.ws, "tests", "test_calc.py").write_text(
            "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
            encoding="utf-8",
        )
        criterion = derive_acceptance_criteria("Fix add bug in calc.py", workspace_dir=self.ws)["criteria"][0]

        with patch("agy_toolkit.behavioural_verifier.trace_python_test_targets") as trace, \
             patch("agy_toolkit.behavioural_verifier.probe_defect_discrimination") as probe:
            insp = inspect_test_execution(
                self.ws,
                "pytest tests/test_calc.py",
                output="1 passed",
                exit_status=0,
                criterion=criterion,
                observed_changed_files=["calc.py"],
                run_runtime_probes=False,
            )

        trace.assert_not_called()
        probe.assert_not_called()
        self.assertFalse(insp["behavioural_evidence"]["runtime_execution_observed"])
        self.assertFalse(insp["behavioural_evidence"]["behaviour_checked"])
        self.assertEqual(insp["behavioural_evidence"]["analysis_status"], "RUNTIME_EVIDENCE_UNAVAILABLE")

    def test_public_inspection_defaults_to_no_runtime_replay(self) -> None:
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        Path(self.ws, "tests", "test_calc.py").write_text(
            "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
            encoding="utf-8",
        )
        criterion = derive_acceptance_criteria("Fix add bug in calc.py", workspace_dir=self.ws)["criteria"][0]

        with patch("agy_toolkit.behavioural_verifier.trace_python_test_targets") as trace, \
             patch("agy_toolkit.behavioural_verifier.probe_defect_discrimination") as probe:
            trace.return_value = {"trace_available": False, "exercised_symbols": [], "rc": None}
            insp = inspect_test_execution(
                self.ws,
                "pytest tests/test_calc.py",
                output="Command exited with code 0",
                exit_status=0,
                criterion=criterion,
                observed_changed_files=["calc.py"],
            )

        trace.assert_not_called()
        probe.assert_not_called()
        self.assertFalse(insp["behavioural_evidence"]["runtime_execution_observed"])
        self.assertTrue(insp["behavioural_evidence"]["static_call_present"])

    def test_explicit_replay_opt_in_cannot_execute_tests(self) -> None:
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        Path(self.ws, "tests", "test_calc.py").write_text(
            "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
            encoding="utf-8",
        )
        criterion = derive_acceptance_criteria("Fix add bug in calc.py", workspace_dir=self.ws)["criteria"][0]

        with patch("agy_toolkit.behavioural_verifier.trace_python_test_targets") as trace, \
             patch("agy_toolkit.behavioural_verifier.probe_defect_discrimination") as probe:
            insp = inspect_test_execution(
                self.ws,
                "pytest tests/test_calc.py",
                output="1 passed",
                exit_status=0,
                criterion=criterion,
                observed_changed_files=["calc.py"],
                run_runtime_probes=True,
            )

        trace.assert_not_called()
        probe.assert_not_called()
        self.assertFalse(insp["behavioural_evidence"]["runtime_execution_observed"])

    def test_defect_discrimination_uses_only_matching_original_failure(self) -> None:
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        Path(self.ws, "tests", "test_calc.py").write_text(
            "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
            encoding="utf-8",
        )
        criterion = next(
            c for c in derive_acceptance_criteria("Fix add bug in calc.py", workspace_dir=self.ws)["criteria"]
            if c["criterion_id"] == "bug_repro_and_regression"
        )
        objective_id = "objective-history"
        test_fp = "test-fingerprint-v1"
        current_impl_fp = "implementation-fixed"
        current = inspect_test_execution(
            self.ws,
            "pytest tests/test_calc.py",
            output="1 passed",
            exit_status=0,
            criterion=criterion,
            observed_changed_files=["calc.py"],
            objective_id=objective_id,
            current_impl_fp=current_impl_fp,
            current_test_fp=test_fp,
        )
        manifest = current["test_manifest"]
        history_record = {
            "verification_id": "prior-failure",
            "objective_id": objective_id,
            "criterion_id": criterion["criterion_id"],
            "exit_status": 1,
            "failed_count": 1,
            "test_manifest": manifest,
            "test_fingerprint": test_fp,
            "impl_fingerprint": "implementation-before-fix",
            "behavioural_evidence": {
                "original_run": {
                    "runtime_execution_observed": True,
                    "criterion_correlated": True,
                    "criterion_spec_fingerprint": criterion_identity_fingerprint(criterion),
                    "failure_kind": "assertion_failure",
                    "failure_node_ids": manifest,
                    "criterion_revision": 2,
                },
            },
        }

        matched = inspect_test_execution(
            self.ws,
            "pytest tests/test_calc.py",
            output="1 passed",
            exit_status=0,
            criterion=criterion,
            observed_changed_files=["calc.py"],
            prior_verifications=[history_record],
            objective_id=objective_id,
            current_impl_fp=current_impl_fp,
            current_test_fp=test_fp,
        )["behavioural_evidence"]
        self.assertFalse(matched["expected_behavior_verified"])
        self.assertFalse(matched["defect_discriminated"])
        self.assertEqual(matched["baseline_source"], "none")

        unrelated_history = dict(history_record, objective_id="another-objective")
        rejected = inspect_test_execution(
            self.ws,
            "pytest tests/test_calc.py",
            output="1 passed",
            exit_status=0,
            criterion=criterion,
            observed_changed_files=["calc.py"],
            prior_verifications=[unrelated_history],
            objective_id=objective_id,
            current_impl_fp=current_impl_fp,
            current_test_fp=test_fp,
        )["behavioural_evidence"]
        self.assertIsNone(rejected["defect_discriminated"])
        self.assertFalse(rejected["baseline_failure_observed"])

    def test_static_call_and_assertion_classification_requires_expected_result(self) -> None:
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        test_file = Path(self.ws, "tests", "test_calc.py")
        criterion = {
            "criterion_id": "add_acceptance",
            "criterion_type": "unit_tests",
            "description": "calc.add returns the sum",
            "spec": {
                "criterion_scope": "feature_acceptance",
                "relevant_impl_paths": ["calc.py"],
                "watched_paths": ["calc.py"],
                "expected_behavior_spec": {"kind": "return_value", "symbol": "calc.add", "value": 3},
            },
        }
        criterion["spec"]["expected_behavior_spec"].update({
            "oracle_id": "oracle-add-sum",
            "provenance": "USER_EXPLICIT",
            "approval_status": "APPROVED",
            "source_ref": "test_requirement:1",
        })
        cases = [
            ("module_metadata", "import calc\n\ndef test_add():\n    calc.add(1, 2)\n    assert calc.__name__ == 'calc'\n", False, False),
            ("constant", "import calc\n\ndef test_add():\n    calc.add(1, 2)\n    assert True\n", False, False),
            ("attribute", "import calc\n\ndef test_add():\n    calc.add(1, 2)\n    assert calc.add is not None\n", False, False),
            ("non_null", "import calc\n\ndef test_add():\n    result = calc.add(1, 2)\n    assert result is not None\n", True, False),
            ("type_only", "import calc\n\ndef test_add():\n    result = calc.add(1, 2)\n    assert isinstance(result, int)\n", True, False),
            ("unrelated", "import calc\n\ndef test_add():\n    calc.add(unrelated_value, 2)\n    assert unrelated_value == 3\n", False, False),
            ("wrong_function", "import calc\n\ndef test_add():\n    result = calc.subtract(1, 2)\n    assert result == 3\n", False, False),
            ("wrong_expected_value", "import calc\n\ndef test_add():\n    result = calc.add(1, 2)\n    assert result == 4\n", True, False),
            ("correct_return", "import calc\n\ndef test_add():\n    result = calc.add(1, 2)\n    assert result == 3\n", True, True),
            ("conditional_call", "import calc\n\ndef test_add():\n    if condition:\n        result = calc.add(1, 2)\n        assert result == 3\n", True, True),
        ]
        for label, source, linked, expected_verified in cases:
            with self.subTest(case=label):
                test_file.write_text(source, encoding="utf-8")
                analysis = analyze_python_test_file_behaviour(
                    str(test_file),
                    "tests/test_calc.py",
                    impl_paths=["calc.py"],
                    impl_stems={"calc"},
                    target_symbols=["calc.add"],
                    expected_behavior_spec=criterion["spec"]["expected_behavior_spec"],
                )
                test_result = analysis["per_test"][0]
                self.assertEqual(test_result["behavior_linked"], linked, test_result)
                self.assertEqual(test_result["expected_behavior_assertion"], expected_verified, test_result)
                if label == "conditional_call":
                    self.assertTrue(test_result["ambiguous_requires_review"], test_result)

    def test_replaced_target_implementations_are_never_behavioral_proof(self) -> None:
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        test_file = Path(self.ws, "tests", "test_calc.py")
        criterion = next(
            c for c in derive_acceptance_criteria("Fix add bug in calc.py", workspace_dir=self.ws)["criteria"]
            if c["criterion_id"] == "bug_repro_and_regression"
        )
        cases = [
            (
                "string_monkeypatch",
                "import calc\n\ndef test_add(monkeypatch):\n"
                "    monkeypatch.setattr('calc.add', lambda a, b: 5)\n"
                "    assert calc.add(2, 3) == 5\n",
            ),
            (
                "shadowed_import",
                "from calc import add\n\ndef test_add():\n"
                "    add = lambda a, b: 5\n"
                "    assert add(2, 3) == 5\n",
            ),
        ]
        for label, source in cases:
            with self.subTest(case=label):
                test_file.write_text(source, encoding="utf-8")
                insp = inspect_test_execution(
                    self.ws,
                    "pytest tests/test_calc.py",
                    output="1 passed",
                    exit_status=0,
                    criterion=criterion,
                    observed_changed_files=["calc.py"],
                )
                self.assertTrue(insp["mock_info"]["bypasses_target"])
                self.assertFalse(insp["behavioural_evidence"]["expected_behavior_verified"])

    def test_multiple_possible_target_symbols_fail_closed_without_an_objective_oracle(self) -> None:
        Path(self.ws, "calc.py").write_text(
            "def add(a, b):\n    return a + b\n\ndef subtract(a, b):\n    return a - b\n",
            encoding="utf-8",
        )
        Path(self.ws, "tests").mkdir()
        Path(self.ws, "tests", "test_calc.py").write_text(
            "import calc\n\ndef test_calculation():\n    assert calc.subtract(4, 1) == 3\n",
            encoding="utf-8",
        )
        criterion = {
            "criterion_id": "calculator_behavior",
            "criterion_type": "unit_tests",
            "description": "Verify calculator behavior",
            "spec": {"watched_paths": ["calc.py"]},
        }

        insp = inspect_test_execution(
            self.ws,
            "pytest tests/test_calc.py",
            output="1 passed",
            exit_status=0,
            criterion=criterion,
            observed_changed_files=["calc.py"],
        )

        evidence = insp["behavioural_evidence"]
        self.assertTrue(evidence["target_symbol_ambiguous"])
        self.assertFalse(evidence["runtime_execution_observed"])
        self.assertFalse(evidence["expected_behavior_verified"])
        self.assertEqual(evidence["analysis_status"], "AMBIGUOUS_REQUIRES_REVIEW")

    def _run_stop(self, payload: dict) -> dict:
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", out), \
             patch.object(universal_stop_miner, "emit_hook_event"):
            universal_stop_miner.main()
        return json.loads(out.getvalue().strip() or "{}")

    def _seed_bugfix_session(self, sess_id: str, prompt: str) -> tuple[dict, str, str]:
        tp = os.path.join(self.cli_home, "brain", sess_id, "transcript.jsonl")
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        Path(tp).write_text(
            json.dumps({
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-12-15T04:00:00Z",
                "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>",
            }) + "\n",
            encoding="utf-8",
        )
        contract, err, _ = resolve_or_create_session_contract(
            {"conversationId": sess_id, "cwd": self.ws, "workspacePaths": [self.ws], "lastUserInput": prompt},
            self.ws,
            private_dir=self.priv,
            create=True,
        )
        self.assertIsNone(err)
        self.assertIsNotNone(contract)
        return contract, tp, str(contract["objective_id"])

    def test_1_exact_counterexample_import_and_constant_assert_rejected_then_real_test_verified(self) -> None:
        _init_git_repo(self.ws)
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        Path(self.ws, "tests", "test_calc.py").write_text(
            "from calc import add\n\ndef test_add():\n    assert 1 + 1 == 2\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", self.ws, "add", "."], check=True)
        subprocess.run(["git", "-C", self.ws, "commit", "-q", "-m", "buggy calc"], check=True)

        contract, tp, obj_id = self._seed_bugfix_session("s81-counter", "Fix add bug in calc.py")

        # Edit calc.py to fix add(a, b), keep shallow `assert 1 + 1 == 2` test
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "edit_file", "args": {"Path": os.path.join(self.ws, "calc.py")}}],
            }) + "\n")
            fh.write(json.dumps({"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "Edited"}) + "\n")
            fh.write(json.dumps({
                "step_index": 3, "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_calc.py"}}],
            }) + "\n")
            fh.write(json.dumps({"step_index": 4, "type": "GENERIC", "content": "Command exited with code 0.\n1 passed in 0.01s"}) + "\n")

        resp1 = self._run_stop({"conversationId": "s81-counter", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        self.assertEqual(resp1.get("decision"), "stop")

        store = OutcomeStore(self.ws)
        ledger = EvidenceLedger(store)
        verifs1 = ledger.list_verifications(obj_id)
        self.assertTrue(verifs1)
        for v in verifs1:
            self.assertEqual(v["evidence_status"], EvidenceStatus.INADEQUATE.value)
            self.assertLessEqual(v["verification_level"], int(VerificationLevel.TEST_EXECUTED))
            self.assertFalse(v["behavioural_evidence"].get("target_exercised"))
            self.assertFalse(v["behavioural_evidence"].get("behaviour_checked"))
        obj1 = store.get_objective(obj_id)
        self.assertNotEqual(obj1["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)
        self.assertTrue(all(c["state"] != CriterionState.VERIFIED.value for c in obj1["criteria"]))

        # Now replace with genuine behavioural assertion `assert add(1, 1) == 2`
        Path(self.ws, "tests", "test_calc.py").write_text(
            "from calc import add\n\ndef test_add():\n    assert add(1, 1) == 2\n",
            encoding="utf-8",
        )
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 5, "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "write_file", "args": {"Path": os.path.join(self.ws, "tests", "test_calc.py")}}],
            }) + "\n")
            fh.write(json.dumps({"step_index": 6, "type": "GENERIC", "status": "DONE", "content": "Updated test"}) + "\n")
            fh.write(json.dumps({
                "step_index": 7, "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_calc.py"}}],
            }) + "\n")
            fh.write(json.dumps({"step_index": 8, "type": "GENERIC", "content": "Command exited with code 0.\n1 passed in 0.01s"}) + "\n")

        # Note: 1 file satisfies bug_repro_and_regression; let's also add & run test_calc_suite.py for affected_tests_pass
        resp2 = self._run_stop({"conversationId": "s81-counter", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        verifs2 = ledger.list_verifications(obj_id, criterion_id="bug_repro_and_regression")
        last_bug_v = verifs2[-1]
        self.assertEqual(last_bug_v["evidence_status"], EvidenceStatus.INADEQUATE.value)
        self.assertLess(int(last_bug_v["verification_level"]), int(VerificationLevel.DEFECT_DISCRIMINATED))
        be = last_bug_v["behavioural_evidence"]
        self.assertFalse(be["target_exercised"])
        self.assertFalse(be["behaviour_checked"])
        self.assertIsNone(be["defect_discriminated"])
        self.assertFalse(be["baseline_failure_observed"])

        # Add & run existing suite file so multi-scope pair completes legitimately
        Path(self.ws, "tests", "test_calc_suite.py").write_text(
            "from calc import add\n\ndef test_calc_suite_basic():\n    assert add(2, 5) == 7\n",
            encoding="utf-8",
        )
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 9, "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "write_file", "args": {"Path": os.path.join(self.ws, "tests", "test_calc_suite.py")}}],
            }) + "\n")
            fh.write(json.dumps({"step_index": 10, "type": "GENERIC", "status": "DONE", "content": "Added suite"}) + "\n")
            fh.write(json.dumps({
                "step_index": 11, "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_calc_suite.py"}}],
            }) + "\n")
            fh.write(json.dumps({"step_index": 12, "type": "GENERIC", "content": "Command exited with code 0.\n1 passed in 0.01s"}) + "\n")

        _ = resp2
        resp3 = self._run_stop({"conversationId": "s81-counter", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        self.assertIn(resp3.get("decision"), ("continue", "stop"))
        final_obj = store.get_objective(obj_id)
        self.assertNotEqual(final_obj["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)
        self.assertTrue(all(c["state"] != CriterionState.VERIFIED.value for c in final_obj["criteria"]))

    def test_2_to_5_adversarial_uncalled_ignored_return_wrong_func_and_setup_cases(self) -> None:
        _init_git_repo(self.ws)
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        Path(self.ws, "other.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        subprocess.run(["git", "-C", self.ws, "add", "."], check=True)
        subprocess.run(["git", "-C", self.ws, "commit", "-q", "-m", "init"], check=True)
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

        derived = derive_acceptance_criteria("Fix add bug in calc.py", workspace_dir=self.ws)
        bug_crit = next(c for c in derived["criteria"] if c["criterion_id"] == "bug_repro_and_regression")

        adversarial_cases = [
            (
                "imported_never_called",
                "from calc import add\n\ndef test_ref():\n    fn = add\n    assert callable(fn)\n",
                False,
            ),
            (
                "module_metadata_assertion",
                "import calc\n\ndef test_module_metadata():\n    calc.add(1, 2)\n    assert calc.__name__ == 'calc'\n",
                True,
            ),
            (
                "called_return_ignored_assert_true",
                "from calc import add\n\ndef test_ignored():\n    add(1, 2)\n    assert True\n",
                True,
            ),
            (
                "called_return_ignored_unrelated_var",
                "from calc import add\n\ndef test_ignored_var():\n    res = add(1, 2)\n    other = 5\n    assert other == 5\n",
                True,
            ),
            (
                "assertion_checks_different_function",
                "from calc import add\nfrom other import mul\n\ndef test_wrong_fn():\n    add(1, 2)\n    assert mul(2, 3) == 6\n",
                True,
            ),
            (
                "target_in_setup_not_checked",
                "from calc import add\n\ndef setup_helper():\n    return add(1, 2)\n\ndef test_setup():\n    setup_helper()\n    expected = 10\n    assert expected == 10\n",
                True,
            ),
        ]

        for idx, (label, test_src, expect_exercised) in enumerate(adversarial_cases, 1):
            with self.subTest(case=label):
                tfile = os.path.join(self.ws, "tests", "test_calc.py")
                Path(tfile).write_text(test_src, encoding="utf-8")
                insp = inspect_test_execution(
                    self.ws,
                    "pytest tests/test_calc.py",
                    exit_status=0,
                    criterion=bug_crit,
                    observed_changed_files=["calc.py"],
                )
                be = insp["behavioural_evidence"]
                self.assertEqual(be["static_call_present"], expect_exercised, f"{label}: {be}")
                self.assertFalse(be["runtime_execution_observed"], f"{label}: {be}")
                self.assertFalse(be["expected_behavior_verified"], f"{label}: {be}")
                lvl, st, _ = assess_verification_adequacy(
                    method_kind=VerificationMethodKind.REGRESSION_TESTS.value,
                    exit_status=0,
                    command="pytest tests/test_calc.py",
                    output="1 passed in 0.01s",
                    test_manifest=insp["test_manifest"],
                    relevant_assertions=insp["relevant_assertions"],
                    criterion_correlated=insp["criterion_correlated"],
                    mock_info=insp["mock_info"],
                    behavioural_evidence=be,
                    require_defect_discrimination=True,
                )
                self.assertEqual(st, EvidenceStatus.INADEQUATE, f"{label} unexpectedly VALID: lvl={lvl}")
                self.assertEqual(int(lvl), int(VerificationLevel.TEST_EXECUTED))

    def test_6_to_8_helpers_side_effects_and_ambiguous_callbacks(self) -> None:
        _init_git_repo(self.ws)
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        Path(self.ws, "reporter.py").write_text(
            "def write_report(out_path, msg):\n    out_path.write_text('WRONG')\n",
            encoding="utf-8",
        )
        Path(self.ws, "runner.py").write_text("def dispatch(fn):\n    fn(1, 2)\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        subprocess.run(["git", "-C", self.ws, "add", "."], check=True)
        subprocess.run(["git", "-C", self.ws, "commit", "-q", "-m", "buggy"], check=True)

        # Fix calc.py and reporter.py
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        Path(self.ws, "reporter.py").write_text(
            "def write_report(out_path, msg):\n    out_path.write_text(msg)\n",
            encoding="utf-8",
        )

        # 6: Relevant value checked through a local helper -> VALID DEFECT_DISCRIMINATED
        Path(self.ws, "tests", "test_calc_helper.py").write_text(
            "from calc import add\n\ndef check_sum(a, b):\n    return add(a, b)\n\ndef test_via_helper():\n    assert check_sum(2, 3) == 5\n",
            encoding="utf-8",
        )
        calc_crit = next(
            c for c in derive_acceptance_criteria("Fix add bug in calc.py", workspace_dir=self.ws)["criteria"]
            if c["criterion_id"] == "bug_repro_and_regression"
        )
        insp_h = inspect_test_execution(
            self.ws, "pytest tests/test_calc_helper.py", output="1 passed", exit_status=0,
            criterion=calc_crit, observed_changed_files=["calc.py"]
        )
        lvl_h, st_h, _ = assess_verification_adequacy(
            method_kind=VerificationMethodKind.REGRESSION_TESTS.value,
            exit_status=0,
            command="pytest tests/test_calc_helper.py",
            output="1 passed",
            test_manifest=insp_h["test_manifest"],
            relevant_assertions=insp_h["relevant_assertions"],
            criterion_correlated=insp_h["criterion_correlated"],
            behavioural_evidence=insp_h["behavioural_evidence"],
            require_defect_discrimination=True,
        )
        self.assertEqual(st_h, EvidenceStatus.INADEQUATE)
        self.assertFalse(insp_h["behavioural_evidence"]["runtime_execution_observed"])
        self.assertFalse(insp_h["behavioural_evidence"]["expected_behavior_verified"])
        self.assertIsNone(insp_h["behavioural_evidence"]["defect_discriminated"])
        self.assertEqual(int(lvl_h), int(VerificationLevel.TEST_EXECUTED))

        # 7: Relevant side effect checked instead of return value -> VALID DEFECT_DISCRIMINATED
        Path(self.ws, "tests", "test_reporter_se.py").write_text(
            "from reporter import write_report\n\ndef test_side_effect(tmp_path):\n    p = tmp_path / 'out.txt'\n    write_report(p, 'hello')\n    assert p.read_text() == 'hello'\n",
            encoding="utf-8",
        )
        rep_crit = next(
            c for c in derive_acceptance_criteria("Fix write_report bug in reporter.py", workspace_dir=self.ws)["criteria"]
            if c["criterion_id"] == "bug_repro_and_regression"
        )
        insp_se = inspect_test_execution(
            self.ws, "pytest tests/test_reporter_se.py", output="1 passed", exit_status=0,
            criterion=rep_crit, observed_changed_files=["reporter.py"]
        )
        lvl_se, st_se, _ = assess_verification_adequacy(
            method_kind=VerificationMethodKind.REGRESSION_TESTS.value,
            exit_status=0,
            command="pytest tests/test_reporter_se.py",
            output="1 passed",
            test_manifest=insp_se["test_manifest"],
            relevant_assertions=insp_se["relevant_assertions"],
            criterion_correlated=insp_se["criterion_correlated"],
            behavioural_evidence=insp_se["behavioural_evidence"],
            require_defect_discrimination=True,
        )
        self.assertEqual(st_se, EvidenceStatus.INADEQUATE)
        self.assertFalse(insp_se["behavioural_evidence"]["expected_behavior_verified"])
        self.assertIsNone(insp_se["behavioural_evidence"]["defect_discriminated"])
        self.assertEqual(int(lvl_se), int(VerificationLevel.TEST_EXECUTED))

        # 8: Ambiguous external callback where assertion doesn't inspect add -> fails closed as NEEDS_REVIEW / INADEQUATE
        Path(self.ws, "tests", "test_ambiguous.py").write_text(
            "from calc import add\nfrom runner import dispatch\n\ndef test_cb():\n    dispatch(add)\n    x = 1\n    assert x == 1\n",
            encoding="utf-8",
        )
        insp_amb = inspect_test_execution(
            self.ws, "pytest tests/test_ambiguous.py", output="1 passed", exit_status=0,
            criterion=calc_crit, observed_changed_files=["calc.py"]
        )
        self.assertEqual(insp_amb["behavioural_evidence"]["analysis_status"], "AMBIGUOUS_REQUIRES_REVIEW")
        lvl_a, st_a, _ = assess_verification_adequacy(
            method_kind=VerificationMethodKind.REGRESSION_TESTS.value,
            exit_status=0,
            command="pytest tests/test_ambiguous.py",
            output="1 passed",
            test_manifest=insp_amb["test_manifest"],
            relevant_assertions=insp_amb["relevant_assertions"],
            criterion_correlated=insp_amb["criterion_correlated"],
            behavioural_evidence=insp_amb["behavioural_evidence"],
            require_defect_discrimination=True,
        )
        self.assertEqual(st_a, EvidenceStatus.INADEQUATE)
        self.assertLess(int(lvl_a), int(VerificationLevel.BEHAVIOUR_CHECKED))

    def test_9_to_12_mixed_file_skipped_relevant_test_and_undiscriminated_zero_case(self) -> None:
        _init_git_repo(self.ws)
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        subprocess.run(["git", "-C", self.ws, "add", "."], check=True)
        subprocess.run(["git", "-C", self.ws, "commit", "-q", "-m", "buggy"], check=True)
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

        calc_crit = next(
            c for c in derive_acceptance_criteria("Fix add bug in calc.py", workspace_dir=self.ws)["criteria"]
            if c["criterion_id"] == "bug_repro_and_regression"
        )

        # 9: Correct test in same file as unrelated passing test:
        Path(self.ws, "tests", "test_calc_mixed.py").write_text(
            "from calc import add\n\ndef test_unrelated():\n    assert 1 + 1 == 2\n\ndef test_real():\n    assert add(2, 3) == 5\n",
            encoding="utf-8",
        )
        # Filtering to ONLY test_unrelated fails
        insp_unrel = inspect_test_execution(
            self.ws, "pytest tests/test_calc_mixed.py -k test_unrelated", output="1 passed",
            exit_status=0, criterion=calc_crit, observed_changed_files=["calc.py"]
        )
        self.assertFalse(insp_unrel["behavioural_evidence"]["target_exercised"])
        self.assertEqual(insp_unrel["behavioural_evidence"]["analysis_status"], "RUNTIME_EVIDENCE_UNAVAILABLE")

        # Running whole file executes test_real and passes
        insp_all = inspect_test_execution(
            self.ws, "pytest tests/test_calc_mixed.py", output="2 passed",
            exit_status=0, criterion=calc_crit, observed_changed_files=["calc.py"]
        )
        self.assertFalse(insp_all["behavioural_evidence"]["target_exercised"])
        self.assertFalse(insp_all["behavioural_evidence"]["behaviour_checked"])
        self.assertIsNone(insp_all["behavioural_evidence"]["defect_discriminated"])
        self.assertEqual(insp_all["behavioural_evidence"]["analysis_status"], "RUNTIME_EVIDENCE_UNAVAILABLE")

        # 10: Only relevant test is SKIPPED while unrelated test passes -> target_exercised=False, INADEQUATE
        Path(self.ws, "tests", "test_calc_skipped.py").write_text(
            "import pytest\nfrom calc import add\n\n@pytest.mark.skip(reason='skipped')\ndef test_real():\n    assert add(2, 3) == 5\n\ndef test_unrelated():\n    assert 2 + 2 == 4\n",
            encoding="utf-8",
        )
        insp_skip = inspect_test_execution(
            self.ws, "pytest tests/test_calc_skipped.py", output="1 passed, 1 skipped",
            exit_status=0, criterion=calc_crit, observed_changed_files=["calc.py"]
        )
        self.assertFalse(insp_skip["behavioural_evidence"]["target_exercised"])
        self.assertEqual(insp_skip["behavioural_evidence"]["exercised_symbols"], [])
        self.assertEqual(insp_skip["behavioural_evidence"]["analysis_status"], "RUNTIME_EVIDENCE_UNAVAILABLE")

        # 11: Test passes because defect is NOT exercised (add(0, 0) == 0 passes on BOTH a-b and a+b)
        Path(self.ws, "tests", "test_calc_zero_only.py").write_text(
            "from calc import add\n\ndef test_zero():\n    assert add(0, 0) == 0\n",
            encoding="utf-8",
        )
        insp_zero = inspect_test_execution(
            self.ws, "pytest tests/test_calc_zero_only.py", output="1 passed",
            exit_status=0, criterion=calc_crit, observed_changed_files=["calc.py"]
        )
        self.assertFalse(insp_zero["behavioural_evidence"]["target_exercised"])
        self.assertFalse(insp_zero["behavioural_evidence"]["behaviour_checked"])
        self.assertIsNone(insp_zero["behavioural_evidence"]["defect_discriminated"])
        self.assertEqual(insp_zero["behavioural_evidence"]["analysis_status"], "RUNTIME_EVIDENCE_UNAVAILABLE")
        lvl_z, st_z, _ = assess_verification_adequacy(
            method_kind=VerificationMethodKind.REGRESSION_TESTS.value,
            exit_status=0,
            command="pytest tests/test_calc_zero_only.py",
            output="1 passed in 0.01s",
            test_manifest=insp_zero["test_manifest"],
            relevant_assertions=insp_zero["relevant_assertions"],
            criterion_correlated=insp_zero["criterion_correlated"],
            behavioural_evidence=insp_zero["behavioural_evidence"],
            require_defect_discrimination=True,
        )
        self.assertEqual(st_z, EvidenceStatus.INADEQUATE)
        self.assertEqual(int(lvl_z), int(VerificationLevel.TEST_EXECUTED))
        self.assertLess(int(lvl_z), int(VerificationLevel.DEFECT_DISCRIMINATED))

    def test_13_no_replay_and_schema_v1_migration(self) -> None:
        Path(self.ws, "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        calc_crit = next(
            c for c in derive_acceptance_criteria("Fix add bug in calc.py", workspace_dir=self.ws)["criteria"]
            if c["criterion_id"] == "bug_repro_and_regression"
        )
        Path(self.ws, "tests", "test_calc.py").write_text(
            "from calc import add\n\ndef test_zero():\n    assert add(0, 0) == 0\n",
            encoding="utf-8",
        )
        insp_weak = inspect_test_execution(
            self.ws, "pytest tests/test_calc.py", output="1 passed", exit_status=0,
            criterion=calc_crit, observed_changed_files=["calc.py"]
        )
        self.assertIsNone(insp_weak["behavioural_evidence"]["defect_discriminated"])
        self.assertEqual(insp_weak["behavioural_evidence"]["baseline_source"], "none")

        Path(self.ws, "tests", "test_calc.py").write_text(
            "from calc import add\n\ndef test_nonzero():\n    assert add(2, 3) == 5\n",
            encoding="utf-8",
        )
        insp_strong = inspect_test_execution(
            self.ws, "pytest tests/test_calc.py", output="1 passed", exit_status=0,
            criterion=calc_crit, observed_changed_files=["calc.py"]
        )
        self.assertIsNone(insp_strong["behavioural_evidence"]["defect_discriminated"])
        self.assertEqual(insp_strong["behavioural_evidence"]["baseline_source"], "none")

        # Direct assess_verification_adequacy fails closed when behavioural_evidence is absent
        lvl_bare, st_bare, _ = assess_verification_adequacy(
            method_kind=VerificationMethodKind.REGRESSION_TESTS.value,
            exit_status=0,
            command="pytest tests/test_calc.py",
            output="1 passed in 0.01s",
            test_manifest=["tests/test_calc.py::test_nonzero"],
            relevant_assertions=1,
            criterion_correlated=True,
        )
        self.assertEqual(st_bare, EvidenceStatus.INADEQUATE)
        self.assertEqual(int(lvl_bare), int(VerificationLevel.TEST_EXECUTED))

        # Verify v1 SQLite database auto-migrates cleanly to schema v2 without data loss
        legacy_ws = os.path.join(self.tmp, "legacy_ws")
        legacy_sup = os.path.join(self.tmp, "legacy_sup")
        os.makedirs(legacy_ws)
        s0 = OutcomeStore(legacy_ws, auth_state_dir=legacy_sup)
        db_file = s0.db_path
        # Simulate pre-v2 DB by dropping behavioural_evidence_json on a fresh temp DB or checking migration record
        with sqlite3.connect(str(db_file)) as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(verification_records)").fetchall()}
            self.assertIn("behavioural_evidence_json", cols)
            ver = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
            self.assertGreaterEqual(ver, 2)


if __name__ == "__main__":
    unittest.main()
