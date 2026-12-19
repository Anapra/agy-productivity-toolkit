from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agy_toolkit.behavioural_verifier import (
    analyze_python_test_file_behaviour,
    criterion_identity_fingerprint,
)
from agy_toolkit.criteria_policy import derive_acceptance_criteria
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
)
from agy_toolkit.post_tool_use import build_post_tool_record


class TestStage93ExceptionAndFingerprintEvidence(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="agy_stage9_3_exceptions_")
        self.workspace = Path(self.tmp.name)
        (self.workspace / "tests").mkdir()
        (self.workspace / "calc.py").write_text(
            "def fail():\n    raise RuntimeError('expected')\n",
            encoding="utf-8",
        )
        (self.workspace / "other.py").write_text(
            "def fail():\n    return None\n",
            encoding="utf-8",
        )
        self.test_source = (
            "import pytest\n"
            "from calc import fail\n\n"
            "def test_fail():\n"
            "    with pytest.raises(RuntimeError):\n"
            "        fail()\n"
        )
        (self.workspace / "tests" / "test_calc.py").write_text(
            self.test_source,
            encoding="utf-8",
        )
        (self.workspace / "tests" / "test_other.py").write_text(
            "def test_other():\n    assert [] == list()\n",
            encoding="utf-8",
        )
        derived = derive_acceptance_criteria(
            "Verify fail raises RuntimeError",
            workspace_dir=str(self.workspace),
            explicit_criteria=[{
                "criterion_id": "fail_raises_runtime_error",
                "description": "fail raises RuntimeError",
                "criterion_type": "unit_tests",
                "watched_paths": ["calc.py", "other.py"],
                "target_symbols": ["calc.fail", "other.fail"],
                "expected_behavior_spec": self._oracle(),
            }],
            explicit_verification_plan={"required_methods": ["unit_tests"]},
        )
        self.assertEqual(derived["readiness"], "READY")
        self.store = OutcomeStore(
            str(self.workspace),
            auth_state_dir=str(self.workspace / "state"),
        )
        self.objective = self.store.create_objective(
            title="Verify fail raises RuntimeError",
            original_requirements="Verify fail raises RuntimeError",
            criteria=derived["criteria"],
            criteria_readiness=derived["readiness"],
            verification_plan=derived["verification_plan"],
            requirement_provenance=derived["requirement_provenance"],
            session_id="session-stage9-3-exception",
        )
        self.criterion = self.objective["criteria"][0]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_approved_oracle_uses_canonical_criterion_fingerprint(self) -> None:
        fingerprint = criterion_identity_fingerprint(self.criterion)
        criterion_spec = self.criterion.get("spec", self.criterion)

        self.assertEqual(
            fingerprint,
            "03d9617d8b80d4d63bfaccf010f95bc6972d31762a922344f91bf16d8280bc7c",
        )
        self.assertEqual(
            criterion_spec["expected_behavior_spec"]["criterion_spec_fingerprint"],
            fingerprint,
        )
        self.assertNotEqual(
            fingerprint,
            "22a6f4fa936eb145f094fe7538c125476794caef5b1a6832dfec58c0350462bd",
        )

    @staticmethod
    def _oracle() -> dict[str, str]:
        return {
            "oracle_id": "oracle-fail-runtime-error",
            "kind": "raises",
            "symbol": "calc.fail",
            "exception_type": "RuntimeError",
            "provenance": "USER_EXPLICIT",
            "approval_status": "APPROVED",
            "source_ref": "user_requirement:raises-runtime-error",
        }

    def _run_instrumented_test(self) -> tuple[str, dict]:
        command = (
            "python -m pytest -q -p agy_toolkit.pytest_evidence_plugin "
            "--agy-evidence-target calc.py::fail "
            "--agy-evidence-target other.py::fail "
            "tests/test_calc.py tests/test_other.py"
        )
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
        process = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "agy_toolkit.pytest_evidence_plugin",
                "--agy-evidence-target",
                "calc.py::fail",
                "--agy-evidence-target",
                "other.py::fail",
                "tests/test_calc.py",
                "tests/test_other.py",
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
                "conversationId": "session-stage9-3-exception",
                "toolCall": {
                    "id": "tool-stage9-3-exception",
                    "name": "run_command",
                    "args": {"CommandLine": command},
                },
                "exitCode": process.returncode,
                "result": process.stdout,
            },
            str(self.workspace),
        )
        return command, post_tool["runtime_evidence"]

    def _inspect(self, command: str, runtime_evidence: dict) -> dict:
        return inspect_test_execution(
            str(self.workspace),
            command,
            output="1 passed",
            exit_status=0,
            criterion=self.criterion,
            observed_changed_files=["calc.py", "other.py"],
            objective_id=self.objective["objective_id"],
            runtime_evidence=runtime_evidence,
            runtime_session_id="session-stage9-3-exception",
            runtime_source_event_id=runtime_evidence["source_event_id"],
            objective_revision=int(self.objective["revision"]),
        )

    def test_raise_oracle_requires_correlated_runtime_exception_event(self) -> None:
        test_path = self.workspace / "tests" / "test_calc.py"
        analysis = analyze_python_test_file_behaviour(
            str(test_path),
            "tests/test_calc.py",
            impl_paths=["calc.py"],
            impl_stems={"calc"},
            target_symbols=["calc.fail"],
            expected_behavior_spec=self.criterion.get("spec", self.criterion)["expected_behavior_spec"],
        )
        test = analysis["per_test"][0]
        self.assertTrue(test["expected_behavior_assertion"])
        self.assertEqual(test["expected_behavior_assertion_lines"], [5])
        self.assertEqual(test["expected_behavior_target_call_lines"], {5: [6]})

        command, runtime_evidence = self._run_instrumented_test()
        exception_events = [
            event for event in runtime_evidence["events"]
            if event["kind"] == "TARGET_EXCEPTION_EVENT"
        ]
        self.assertEqual(len(exception_events), 1)
        self.assertEqual(exception_events[0]["exception_type"], "RuntimeError")
        self.assertEqual(exception_events[0]["callsite_path"], "tests/test_calc.py")
        self.assertEqual(exception_events[0]["callsite_line"], 6)

        inspection = self._inspect(command, runtime_evidence)
        self.assertTrue(inspection["behavioural_evidence"]["expected_behavior_verified"])

    def test_same_named_exception_from_another_target_does_not_prove_oracle(self) -> None:
        command, runtime_evidence = self._run_instrumented_test()
        wrong_origin = dict(runtime_evidence)
        wrong_origin["events"] = [
            {
                **event,
                "path": "other.py",
            } if event["kind"] == "TARGET_EXCEPTION_EVENT" else dict(event)
            for event in runtime_evidence["events"]
        ]

        inspection = self._inspect(command, wrong_origin)
        self.assertEqual(
            inspection["behavioural_evidence"]["runtime_evidence_status"],
            "COMPLETE",
        )
        self.assertFalse(
            inspection["behavioural_evidence"]["expected_behavior_verified"]
        )

    def test_missing_or_out_of_scope_fingerprints_invalidate_runtime_evidence(self) -> None:
        command, runtime_evidence = self._run_instrumented_test()
        good = self._inspect(command, runtime_evidence)
        self.assertEqual(good["behavioural_evidence"]["runtime_evidence_status"], "COMPLETE")

        tampered_cases = []
        missing_impl = dict(runtime_evidence)
        missing_impl["implementation_fingerprints"] = {
            "calc.py": runtime_evidence["implementation_fingerprints"]["calc.py"],
        }
        tampered_cases.append(missing_impl)

        extra_impl = dict(runtime_evidence)
        extra_impl["implementation_fingerprints"] = {
            **runtime_evidence["implementation_fingerprints"],
            "unrelated.py": "a" * 64,
        }
        tampered_cases.append(extra_impl)

        missing_test = dict(runtime_evidence)
        missing_test["test_fingerprints"] = {
            "tests/test_calc.py": runtime_evidence["test_fingerprints"]["tests/test_calc.py"],
        }
        tampered_cases.append(missing_test)

        extra_test = dict(runtime_evidence)
        extra_test["test_fingerprints"] = {
            **runtime_evidence["test_fingerprints"],
            "tests/unrelated_test.py": "b" * 64,
        }
        tampered_cases.append(extra_test)

        for tampered in tampered_cases:
            with self.subTest(
                implementation_paths=sorted(tampered["implementation_fingerprints"]),
                test_paths=sorted(tampered["test_fingerprints"]),
            ):
                inspection = self._inspect(command, tampered)
                self.assertEqual(
                    inspection["behavioural_evidence"]["runtime_evidence_status"],
                    "INCOMPLETE",
                )
                self.assertFalse(
                    inspection["behavioural_evidence"]["expected_behavior_verified"]
                )

    def test_persisted_fingerprints_must_match_the_runtime_envelope(self) -> None:
        command, runtime_evidence = self._run_instrumented_test()
        inspection = self._inspect(command, runtime_evidence)
        envelope = inspection["evidence_envelope"]
        self.assertIsNotNone(envelope)
        implementation_fingerprint = stable_fingerprint(
            runtime_evidence["implementation_fingerprints"]
        )
        test_fingerprint = stable_fingerprint(runtime_evidence["test_fingerprints"])
        ledger = EvidenceLedger(self.store)
        common = {
            "objective_id": self.objective["objective_id"],
            "criterion_id": self.criterion["criterion_id"],
            "method_kind": VerificationMethodKind.UNIT_TESTS.value,
            "exit_status": 0,
            "command": command,
            "output": "1 passed",
            "test_manifest": inspection["test_manifest"],
            "relevant_assertions": inspection["relevant_assertions"],
            "criterion_correlated": inspection["criterion_correlated"],
            "behavioural_evidence": inspection["behavioural_evidence"],
            "evidence_envelope": envelope,
            "provenance": "POST_TOOL_USE",
            "session_id": "session-stage9-3-exception",
        }

        accepted = ledger.record_verification(
            method_id="verified_aggregate",
            evidence_ref="post_tool:verified-aggregate",
            impl_fingerprint=implementation_fingerprint,
            test_fingerprint=test_fingerprint,
            **common,
        )
        self.assertEqual(accepted["evidence_status"], EvidenceStatus.VALID.value)
        with self.store._tx(write=True) as conn:
            conn.execute(
                "UPDATE verification_records SET impl_fingerprint = ? WHERE verification_id = ?",
                ("tampered-aggregate", accepted["verification_id"]),
            )
        with self.assertRaises(InvalidTransitionError):
            self.store.transition_objective(
                self.objective["objective_id"],
                ObjectiveLifecycle.COMPLETED,
            )

    def test_ledger_rejects_mismatched_aggregate_fingerprint(self) -> None:
        command, runtime_evidence = self._run_instrumented_test()
        inspection = self._inspect(command, runtime_evidence)
        ledger = EvidenceLedger(self.store)
        verification = ledger.record_verification(
            objective_id=self.objective["objective_id"],
            criterion_id=self.criterion["criterion_id"],
            method_id="wrong_aggregate",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="post_tool:wrong-aggregate",
            exit_status=0,
            command=command,
            output="1 passed",
            test_manifest=inspection["test_manifest"],
            relevant_assertions=inspection["relevant_assertions"],
            criterion_correlated=inspection["criterion_correlated"],
            behavioural_evidence=inspection["behavioural_evidence"],
            evidence_envelope=inspection["evidence_envelope"],
            impl_fingerprint="wrong-implementation-fingerprint",
            test_fingerprint=stable_fingerprint(
                runtime_evidence["test_fingerprints"]
            ),
            provenance="POST_TOOL_USE",
            session_id="session-stage9-3-exception",
        )
        self.assertEqual(verification["evidence_status"], EvidenceStatus.INADEQUATE.value)

    def test_ambiguous_analysis_cannot_issue_or_persist_completion_authority(self) -> None:
        (self.workspace / "tests" / "test_calc.py").write_text(
            "import pytest\n"
            "from calc import fail\n\n"
            "def test_fail():\n"
            "    if True:\n"
            "        with pytest.raises(RuntimeError):\n"
            "            fail()\n",
            encoding="utf-8",
        )
        command, runtime_evidence = self._run_instrumented_test()
        inspection = self._inspect(command, runtime_evidence)
        evidence = inspection["behavioural_evidence"]

        self.assertEqual(evidence["analysis_status"], "AMBIGUOUS_REQUIRES_REVIEW")
        self.assertFalse(evidence["expected_behavior_verified"])
        self.assertIsNone(inspection["evidence_envelope"])

        verification = EvidenceLedger(self.store).record_verification(
            objective_id=self.objective["objective_id"],
            criterion_id=self.criterion["criterion_id"],
            method_id="ambiguous_test",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="post_tool:ambiguous-test",
            exit_status=0,
            command=command,
            output="1 passed",
            test_manifest=inspection["test_manifest"],
            relevant_assertions=inspection["relevant_assertions"],
            criterion_correlated=inspection["criterion_correlated"],
            behavioural_evidence=evidence,
            evidence_envelope=inspection["evidence_envelope"],
            provenance="POST_TOOL_USE",
            session_id="session-stage9-3-exception",
        )
        self.assertEqual(verification["evidence_status"], EvidenceStatus.INADEQUATE.value)
        with self.assertRaises(InvalidTransitionError):
            self.store.update_criterion_state(
                self.objective["objective_id"],
                self.criterion["criterion_id"],
                CriterionState.VERIFIED,
            )


if __name__ == "__main__":
    unittest.main()
