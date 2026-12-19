from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agy_toolkit.criteria_policy import derive_acceptance_criteria
from agy_toolkit.behavioural_verifier import criterion_identity_fingerprint
from agy_toolkit.evidence_envelope import stable_fingerprint
from agy_toolkit.evidence_ledger import (
    EvidenceLedger,
    EvidenceStatus,
    VerificationMethodKind,
    inspect_test_execution,
)
from agy_toolkit.outcome_store import (
    CriterionState,
    InvalidTransitionError,
    ObjectiveLifecycle,
    OutcomeStore,
    OutcomeStoreError,
)
from agy_toolkit.post_tool_use import build_post_tool_record


class TestStage92EvidenceIntegrity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="agy_stage9_2_")
        self.workspace = Path(self.tmp) / "workspace"
        (self.workspace / "tests").mkdir(parents=True)
        (self.workspace / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n", encoding="utf-8"
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _criterion(self) -> dict:
        return next(
            criterion
            for criterion in derive_acceptance_criteria(
                "Fix add bug in calc.py", workspace_dir=str(self.workspace)
            )["criteria"]
            if criterion["criterion_id"] == "bug_repro_and_regression"
        )

    def _write_test(self, source: str) -> None:
        (self.workspace / "tests" / "test_calc.py").write_text(source, encoding="utf-8")

    def test_test_counts_and_static_calls_do_not_claim_runtime_execution(self) -> None:
        self._write_test(
            "from calc import add\n\n"
            "def test_add():\n"
            "    assert add(1, 2) == 3\n"
        )

        inspection = inspect_test_execution(
            str(self.workspace),
            "pytest tests/test_calc.py",
            output="1 passed",
            exit_status=0,
            criterion=self._criterion(),
            observed_changed_files=["calc.py"],
        )
        evidence = inspection["behavioural_evidence"]

        self.assertTrue(evidence["static_call_present"])
        self.assertFalse(evidence["runtime_execution_observed"])
        self.assertFalse(evidence["assertion_observed"])
        self.assertFalse(evidence["expected_behavior_verified"])
        self.assertEqual(evidence["analysis_status"], "RUNTIME_EVIDENCE_UNAVAILABLE")

    def test_unreachable_target_call_is_not_promoted_by_aggregate_counts(self) -> None:
        self._write_test(
            "from calc import add\n\n"
            "def test_add():\n"
            "    return\n"
            "    result = add(1, 2)\n"
            "    assert result == 3\n"
        )

        inspection = inspect_test_execution(
            str(self.workspace),
            "pytest tests/test_calc.py",
            output="1 passed",
            exit_status=0,
            criterion=self._criterion(),
            observed_changed_files=["calc.py"],
        )

        self.assertFalse(inspection["behavioural_evidence"]["runtime_execution_observed"])
        self.assertFalse(inspection["behavioural_evidence"]["expected_behavior_verified"])

    def test_arbitrary_literal_is_not_an_expected_behavior_oracle(self) -> None:
        self._write_test(
            "from calc import add\n\n"
            "def test_add():\n"
            "    result = add(1, 2)\n"
            "    assert result == 3\n"
        )
        criterion = {
            "criterion_id": "add_returns_sum",
            "criterion_type": "unit_tests",
            "description": "Check add behavior",
            "spec": {
                "watched_paths": ["calc.py"],
                "target_symbols": ["calc.add"],
            },
        }

        inspection = inspect_test_execution(
            str(self.workspace),
            "pytest tests/test_calc.py",
            output="1 passed",
            exit_status=0,
            criterion=criterion,
            observed_changed_files=["calc.py"],
        )

        self.assertFalse(inspection["behavioural_evidence"]["expected_behavior_verified"])
        self.assertIn("ORACLE_MISSING", inspection["behavioural_evidence"]["evidence_states"])
        self.assertEqual(
            inspection["behavioural_evidence"]["analysis_status"],
            "RUNTIME_EVIDENCE_UNAVAILABLE",
        )

    def test_behavioral_criteria_without_approved_oracle_need_resolution(self) -> None:
        derived = derive_acceptance_criteria(
            "Add a feature",
            workspace_dir=str(self.workspace),
            explicit_criteria=[{
                "criterion_id": "feature_result",
                "description": "Return the expected feature result",
                "criterion_type": "unit_tests",
                "watched_paths": ["calc.py"],
            }],
            explicit_verification_plan={"required_methods": ["unit_tests"]},
        )

        self.assertEqual(derived["readiness"], "NEEDS_CRITERIA")
        self.assertEqual(derived["oracle_readiness"], {"feature_result": "MISSING"})

    def test_direct_caller_booleans_cannot_authorize_ledger_verification(self) -> None:
        store = OutcomeStore(
            str(self.workspace),
            auth_state_dir=str(Path(self.tmp) / "state"),
        )
        objective = store.create_objective(
            title="Fix add",
            original_requirements="Fix add bug",
            criteria=[{
                "criterion_id": "add_regression",
                "description": "add returns sum",
                "criterion_type": "unit_tests",
                "watched_paths": ["calc.py"],
            }],
            verification_plan={"required_methods": ["unit_tests"]},
        )

        verification = EvidenceLedger(store).record_verification(
            objective_id=objective["objective_id"],
            criterion_id="add_regression",
            method_id="caller_claim",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="caller:forged",
            exit_status=0,
            command="pytest tests/test_calc.py",
            output="1 passed",
            test_manifest=["tests/test_calc.py::test_add"],
            relevant_assertions=1,
            criterion_correlated=True,
            behavioural_evidence={
                "runtime_execution_observed": True,
                "expected_behavior_verified": True,
                "target_exercised": True,
                "behaviour_checked": True,
            },
        )

        self.assertEqual(verification["evidence_status"], EvidenceStatus.INADEQUATE.value)
        self.assertEqual(
            store.get_objective(objective["objective_id"])["criteria"][0]["state"],
            "IN_PROGRESS",
        )
        with self.assertRaises(InvalidTransitionError):
            store.update_criterion_state(
                objective["objective_id"],
                "add_regression",
                CriterionState.VERIFIED,
            )
        with self.assertRaises(InvalidTransitionError):
            store.transition_objective(
                objective["objective_id"],
                ObjectiveLifecycle.COMPLETED,
            )

    def test_explicit_pytest_plugin_observes_original_target_and_assertion_events(self) -> None:
        self._write_test(
            "from calc import add\n\n"
            "def test_add():\n"
            "    assert add(1, 2) == 3\n"
        )
        repository_root = Path(__file__).resolve().parent.parent
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(repository_root)

        process = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "agy_toolkit.pytest_evidence_plugin",
                "--agy-evidence-target",
                "calc.py::add",
                "tests/test_calc.py",
            ],
            cwd=self.workspace,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        reports = [
            json.loads(line.removeprefix("AGY_RUNTIME_EVIDENCE:"))
            for line in process.stdout.splitlines()
            if line.startswith("AGY_RUNTIME_EVIDENCE:")
        ]
        self.assertEqual(len(reports), 1)
        report = reports[0]
        self.assertEqual(report["instrumentation_status"], "COMPLETE")
        self.assertEqual(report["test_results"], {"tests/test_calc.py::test_add": "PASSED"})
        self.assertIn("RUNTIME_TARGET_EVENT", {event["kind"] for event in report["events"]})
        self.assertIn("ASSERTION_EVENT", {event["kind"] for event in report["events"]})
        command = (
            "python -m pytest -p agy_toolkit.pytest_evidence_plugin "
            "--agy-evidence-target calc.py::add tests/test_calc.py"
        )
        post_tool = build_post_tool_record(
            {
                "conversationId": "session-runtime-test",
                "toolCall": {
                    "id": "tool-call-runtime-test",
                    "name": "run_command",
                    "args": {"CommandLine": command},
                },
                "exitCode": 0,
                "result": f"Command exited with code 0\nAGY_RUNTIME_EVIDENCE:{json.dumps(report)}",
            },
            str(self.workspace),
        )
        envelope = post_tool["runtime_evidence"]
        self.assertEqual(envelope["provenance"], "TEST_RUNNER_EVENT")
        self.assertEqual(envelope["host_tool_call_id"], "tool-call-runtime-test")
        self.assertEqual(envelope["session_id"], "session-runtime-test")
        self.assertNotIn("trusted_host_verified", post_tool)

    def test_instrumented_result_requires_runtime_assertion_and_approved_oracle(self) -> None:
        self._write_test(
            "from calc import add\n\n"
            "def test_add():\n"
            "    result = add(1, 2)\n"
            "    assert result == 3\n"
        )
        derived = derive_acceptance_criteria(
            "Verify add returns the sum",
            workspace_dir=str(self.workspace),
            explicit_criteria=[{
                "criterion_id": "add_returns_sum",
                "criterion_type": "unit_tests",
                "description": "add returns sum",
                "watched_paths": ["calc.py"],
                "target_symbols": ["calc.add"],
                "expected_behavior_spec": {
                    "oracle_id": "oracle-add-sum",
                    "kind": "return_value",
                    "symbol": "calc.add",
                    "value": 3,
                    "operator": "eq",
                    "provenance": "USER_EXPLICIT",
                    "approval_status": "APPROVED",
                    "source_ref": "user_requirement:1",
                },
            }],
            explicit_verification_plan={"required_methods": ["unit_tests"]},
        )
        self.assertEqual(derived["readiness"], "READY")
        criterion = derived["criteria"][0]
        store = OutcomeStore(
            str(self.workspace),
            auth_state_dir=str(Path(self.tmp) / "runtime-state"),
        )
        objective = store.create_objective(
            title="Verify add behavior",
            original_requirements="Verify add returns the sum",
            criteria=[criterion],
            criteria_readiness=derived["readiness"],
            verification_plan=derived["verification_plan"],
            requirement_provenance=derived["requirement_provenance"],
            session_id="session-runtime-test",
        )
        stored_criterion = objective["criteria"][0]
        repository_root = Path(__file__).resolve().parent.parent
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(repository_root)
        command = (
            "python -m pytest -q -p agy_toolkit.pytest_evidence_plugin "
            "--agy-evidence-target calc.py::add tests/test_calc.py"
        )
        process = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "agy_toolkit.pytest_evidence_plugin",
                "--agy-evidence-target",
                "calc.py::add",
                "tests/test_calc.py",
            ],
            cwd=self.workspace,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        report_line = next(
            line for line in process.stdout.splitlines()
            if line.startswith("AGY_RUNTIME_EVIDENCE:")
        )
        post_tool = build_post_tool_record(
            {
                "conversationId": "session-runtime-test",
                "toolCall": {
                    "id": "tool-call-runtime-test",
                    "name": "run_command",
                    "args": {"CommandLine": command},
                },
                "exitCode": 0,
                "result": f"Command exited with code 0\n{report_line}",
            },
            str(self.workspace),
        )

        inspection = inspect_test_execution(
            str(self.workspace),
            command,
            output=process.stdout,
            exit_status=0,
            criterion=stored_criterion,
            observed_changed_files=["calc.py"],
            objective_id=objective["objective_id"],
            runtime_evidence=post_tool["runtime_evidence"],
            runtime_session_id="session-runtime-test",
            runtime_source_event_id=post_tool["runtime_evidence"]["source_event_id"],
            objective_revision=int(objective["revision"]),
        )
        evidence = inspection["behavioural_evidence"]

        self.assertTrue(evidence["test_identity_confirmed"])
        self.assertTrue(evidence["runtime_execution_observed"])
        self.assertTrue(evidence["assertion_observed"])
        self.assertTrue(evidence["expected_behavior_verified"])
        self.assertEqual(evidence["analysis_status"], "VERIFIED")
        self.assertIsNotNone(inspection["evidence_envelope"])
        self.assertTrue(inspection["evidence_envelope"].pipeline_issued)
        verification = EvidenceLedger(store).record_verification(
            objective_id=objective["objective_id"],
            criterion_id="add_returns_sum",
            method_id="instrumented_pytest",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="post_tool:tool-call-runtime-test",
            exit_status=0,
            command=command,
            output=process.stdout,
            test_manifest=inspection["test_manifest"],
            relevant_assertions=inspection["relevant_assertions"],
            criterion_correlated=inspection["criterion_correlated"],
            mock_info=inspection["mock_info"],
            behavioural_evidence=evidence,
            evidence_envelope=inspection["evidence_envelope"],
            impl_fingerprint=stable_fingerprint(
                post_tool["runtime_evidence"]["implementation_fingerprints"]
            ),
            test_fingerprint=stable_fingerprint(
                post_tool["runtime_evidence"]["test_fingerprints"]
            ),
            provenance="POST_TOOL_USE",
            session_id="session-runtime-test",
        )
        self.assertEqual(verification["evidence_status"], EvidenceStatus.VALID.value)
        self.assertEqual(
            verification["evidence_envelope"]["source_event_id"],
            post_tool["runtime_evidence"]["source_event_id"],
        )
        self.assertEqual(
            store.get_objective(objective["objective_id"])["criteria"][0]["state"],
            "VERIFIED",
        )
        with self.assertRaises(OutcomeStoreError):
            EvidenceLedger(store).record_verification(
                objective_id=objective["objective_id"],
                criterion_id="add_returns_sum",
                method_id="replayed_pytest",
                method_kind=VerificationMethodKind.UNIT_TESTS.value,
                evidence_ref="replay",
                exit_status=0,
                command=command,
                output=process.stdout,
                test_manifest=inspection["test_manifest"],
                relevant_assertions=inspection["relevant_assertions"],
                criterion_correlated=inspection["criterion_correlated"],
                behavioural_evidence=evidence,
                evidence_envelope=inspection["evidence_envelope"],
                impl_fingerprint=stable_fingerprint(
                    post_tool["runtime_evidence"]["implementation_fingerprints"]
                ),
                test_fingerprint=stable_fingerprint(
                    post_tool["runtime_evidence"]["test_fingerprints"]
                ),
                provenance="POST_TOOL_USE",
                session_id="session-runtime-test",
                idempotency_key="different-replay-key",
            )

    def test_defect_discrimination_requires_matching_original_failure(self) -> None:
        self._write_test(
            "from calc import add\n\n"
            "def test_add():\n"
            "    assert add(2, 3) == 5\n"
        )
        derived = derive_acceptance_criteria(
            "Verify add returns the sum",
            workspace_dir=str(self.workspace),
            explicit_criteria=[{
                "criterion_id": "add_returns_sum",
                "description": "add returns sum",
                "criterion_type": "unit_tests",
                "criterion_scope": "defect_regression",
                "require_defect_discrimination": True,
                "required_level": 6,
                "watched_paths": ["calc.py"],
                "target_symbols": ["calc.add"],
                "expected_behavior_spec": {
                    "oracle_id": "oracle-add-sum",
                    "kind": "return_value",
                    "symbol": "calc.add",
                    "value": 5,
                    "operator": "eq",
                    "provenance": "USER_EXPLICIT",
                    "approval_status": "APPROVED",
                    "source_ref": "user_requirement:1",
                },
            }],
            explicit_verification_plan={"required_methods": ["unit_tests"]},
        )
        self.assertEqual(derived["readiness"], "READY")
        store = OutcomeStore(
            str(self.workspace),
            auth_state_dir=str(Path(self.tmp) / "history-state"),
        )
        objective = store.create_objective(
            title="Fix add",
            original_requirements="Verify add returns the sum",
            criteria=derived["criteria"],
            criteria_readiness=derived["readiness"],
            verification_plan=derived["verification_plan"],
            requirement_provenance=derived["requirement_provenance"],
            session_id="session-history-test",
        )
        criterion = objective["criteria"][0]
        command = (
            "python -m pytest -q -p agy_toolkit.pytest_evidence_plugin "
            "--agy-evidence-target calc.py::add tests/test_calc.py"
        )
        repository_root = Path(__file__).resolve().parent.parent
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(repository_root)

        def verify_current_implementation(tool_call_id: str, expected_exit: int) -> dict:
            process = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "-p",
                    "agy_toolkit.pytest_evidence_plugin",
                    "--agy-evidence-target",
                    "calc.py::add",
                    "tests/test_calc.py",
                ],
                cwd=self.workspace,
                env=environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            self.assertEqual(process.returncode, expected_exit, process.stdout + process.stderr)
            report_line = next(
                line for line in process.stdout.splitlines()
                if line.startswith("AGY_RUNTIME_EVIDENCE:")
            )
            post_tool = build_post_tool_record(
                {
                    "conversationId": "session-history-test",
                    "toolCall": {
                        "id": tool_call_id,
                        "name": "run_command",
                        "args": {"CommandLine": command},
                    },
                    "exitCode": expected_exit,
                    "result": f"Command exited with code {expected_exit}\n{report_line}",
                },
                str(self.workspace),
            )
            self.assertIn("runtime_evidence", post_tool)
            runtime_evidence = post_tool["runtime_evidence"]
            impl_fingerprint = stable_fingerprint(
                runtime_evidence["implementation_fingerprints"]
            )
            test_fingerprint = stable_fingerprint(runtime_evidence["test_fingerprints"])
            inspection = inspect_test_execution(
                str(self.workspace),
                command,
                output=process.stdout,
                exit_status=expected_exit,
                criterion=store.get_objective(objective["objective_id"])["criteria"][0],
                observed_changed_files=["calc.py"],
                prior_verifications=EvidenceLedger(store).list_verifications(objective["objective_id"]),
                current_impl_fp=impl_fingerprint,
                current_test_fp=test_fingerprint,
                objective_id=objective["objective_id"],
                runtime_evidence=runtime_evidence,
                runtime_session_id="session-history-test",
                runtime_source_event_id=runtime_evidence["source_event_id"],
                objective_revision=int(
                    store.get_objective(objective["objective_id"])["revision"]
                ),
            )
            inspection["process_output"] = process.stdout
            inspection["impl_fingerprint"] = impl_fingerprint
            inspection["test_fingerprint"] = test_fingerprint
            return inspection

        (self.workspace / "calc.py").write_text(
            "def add(a, b):\n    return a - b\n", encoding="utf-8"
        )
        baseline = verify_current_implementation("tool-call-baseline", 1)
        baseline_record = EvidenceLedger(store).record_verification(
            objective_id=objective["objective_id"],
            criterion_id="add_returns_sum",
            method_id="baseline_pytest",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="post_tool:tool-call-baseline",
            exit_status=1,
            command=command,
            output=baseline["process_output"],
            test_manifest=baseline["test_manifest"],
            relevant_assertions=baseline["relevant_assertions"],
            criterion_correlated=baseline["criterion_correlated"],
            behavioural_evidence=baseline["behavioural_evidence"],
            evidence_envelope=baseline["evidence_envelope"],
            impl_fingerprint=baseline["impl_fingerprint"],
            test_fingerprint=baseline["test_fingerprint"],
            provenance="POST_TOOL_USE",
            session_id="session-history-test",
        )
        self.assertEqual(baseline_record["evidence_status"], EvidenceStatus.INADEQUATE.value)
        self.assertTrue(baseline_record["evidence_envelope"])

        (self.workspace / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n", encoding="utf-8"
        )
        corrected = verify_current_implementation("tool-call-corrected", 0)
        evidence = corrected["behavioural_evidence"]
        self.assertTrue(evidence["baseline_failure_observed"])
        self.assertTrue(evidence["defect_discriminated"])
        self.assertEqual(evidence["baseline_source"], "prior_original_test_failure")


if __name__ == "__main__":
    unittest.main()
