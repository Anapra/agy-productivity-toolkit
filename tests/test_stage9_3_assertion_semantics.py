from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agy_toolkit.behavioural_verifier import (
    _verified_expected_assertion_nodes,
    analyze_python_test_file_behaviour,
)
from agy_toolkit.criteria_policy import derive_acceptance_criteria
from agy_toolkit.evidence_envelope import stable_fingerprint
from agy_toolkit.evidence_ledger import EvidenceLedger, EvidenceStatus, VerificationMethodKind, inspect_test_execution
from agy_toolkit.outcome_store import OutcomeStore
from agy_toolkit.post_tool_use import build_post_tool_record


class TestStage93AssertionSemantics(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="agy_stage9_3_assertions_")
        self.workspace = Path(self.tmp.name)
        (self.workspace / "tests").mkdir()
        (self.workspace / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n\n"
            "def process(obj):\n    obj.state = 'done'\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _analyze(self, source: str, *, oracle: dict[str, object]) -> list[dict]:
        path = self.workspace / "tests" / "test_calc.py"
        path.write_text(source, encoding="utf-8")
        result = analyze_python_test_file_behaviour(
            str(path),
            "tests/test_calc.py",
            impl_paths=["calc.py"],
            impl_stems={"calc"},
            target_symbols=[str(oracle["symbol"])],
            expected_behavior_spec=oracle,
        )
        return result["per_test"]

    def _run_and_record_side_effect(
        self,
        implementation: str,
        test_source: str,
        *,
        tool_call_id: str,
    ) -> tuple[subprocess.CompletedProcess[str], dict, dict, OutcomeStore, str]:
        (self.workspace / "calc.py").write_text(implementation, encoding="utf-8")
        test_path = self.workspace / "tests" / "test_calc.py"
        test_path.write_text(test_source, encoding="utf-8")
        oracle = self._side_effect_oracle()
        derived = derive_acceptance_criteria(
            "Verify process completes the record",
            workspace_dir=str(self.workspace),
            explicit_criteria=[{
                "criterion_id": "process_sets_state",
                "description": "process changes state to done",
                "criterion_type": "unit_tests",
                "watched_paths": ["calc.py"],
                "target_symbols": ["calc.process"],
                "expected_behavior_spec": oracle,
            }],
            explicit_verification_plan={"required_methods": ["unit_tests"]},
        )
        self.assertEqual(derived["readiness"], "READY")
        state_dir = self.workspace / f"state-{tool_call_id}"
        store = OutcomeStore(str(self.workspace), auth_state_dir=str(state_dir))
        objective = store.create_objective(
            title="Verify process state change",
            original_requirements="Verify process completes the record",
            criteria=derived["criteria"],
            criteria_readiness=derived["readiness"],
            verification_plan=derived["verification_plan"],
            requirement_provenance=derived["requirement_provenance"],
            session_id="session-stage9-3",
        )
        command = (
            "python -m pytest -q -p agy_toolkit.pytest_evidence_plugin "
            "--agy-evidence-target calc.py::process tests/test_calc.py"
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
                "calc.py::process",
                "tests/test_calc.py",
            ],
            cwd=self.workspace,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        report_line = next(
            line for line in process.stdout.splitlines()
            if line.startswith("AGY_RUNTIME_EVIDENCE:")
        )
        post_tool = build_post_tool_record(
            {
                "conversationId": "session-stage9-3",
                "toolCall": {
                    "id": tool_call_id,
                    "name": "run_command",
                    "args": {"CommandLine": command},
                },
                "exitCode": process.returncode,
                "result": process.stdout,
            },
            str(self.workspace),
        )
        runtime_evidence = post_tool["runtime_evidence"]
        criterion = objective["criteria"][0]
        inspection = inspect_test_execution(
            str(self.workspace),
            command,
            output=process.stdout,
            exit_status=process.returncode,
            criterion=criterion,
            observed_changed_files=["calc.py"],
            objective_id=objective["objective_id"],
            runtime_evidence=runtime_evidence,
            runtime_session_id="session-stage9-3",
            runtime_source_event_id=runtime_evidence["source_event_id"],
            objective_revision=int(objective["revision"]),
        )
        verification = EvidenceLedger(store).record_verification(
            objective_id=objective["objective_id"],
            criterion_id="process_sets_state",
            method_id="instrumented_pytest",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref=f"post_tool:{tool_call_id}",
            exit_status=process.returncode,
            command=command,
            output=process.stdout,
            test_manifest=inspection["test_manifest"],
            relevant_assertions=inspection["relevant_assertions"],
            criterion_correlated=inspection["criterion_correlated"],
            behavioural_evidence=inspection["behavioural_evidence"],
            evidence_envelope=inspection["evidence_envelope"],
            impl_fingerprint=stable_fingerprint(runtime_evidence["implementation_fingerprints"]),
            test_fingerprint=stable_fingerprint(runtime_evidence["test_fingerprints"]),
            provenance="POST_TOOL_USE",
            session_id="session-stage9-3",
        )
        return process, inspection["behavioural_evidence"], verification, store, objective["objective_id"]

    @staticmethod
    def _return_oracle() -> dict[str, object]:
        return {
            "oracle_id": "oracle-add-sum",
            "kind": "return_value",
            "symbol": "calc.add",
            "value": 3,
            "operator": "eq",
            "provenance": "USER_EXPLICIT",
            "approval_status": "APPROVED",
            "source_ref": "user_requirement:add-sum",
        }

    @staticmethod
    def _side_effect_oracle() -> dict[str, object]:
        return {
            "oracle_id": "oracle-process-state",
            "kind": "side_effect",
            "symbol": "calc.process",
            "attribute": "state",
            "value": "done",
            "operator": "eq",
            "provenance": "USER_EXPLICIT",
            "approval_status": "APPROVED",
            "source_ref": "user_requirement:process-state",
        }

    def test_direct_return_and_alias_propagation_remain_supported(self) -> None:
        tests = self._analyze(
            "import calc\n\n"
            "def test_direct():\n"
            "    assert calc.add(1, 2) == 3\n\n"
            "def test_reversed_comparison():\n"
            "    assert 3 == calc.add(1, 2)\n\n"
            "def test_alias():\n"
            "    result = calc.add(1, 2)\n"
            "    alias = result\n"
            "    assert alias == 3\n",
            oracle=self._return_oracle(),
        )

        self.assertEqual(len(tests), 3)
        self.assertTrue(all(test["expected_behavior_assertion"] for test in tests))

    def test_tainted_names_and_compound_expressions_do_not_prove_return_values(self) -> None:
        tests = self._analyze(
            "import calc\n\n"
            "def test_boolean_and():\n"
            "    result = calc.add(1, 2)\n"
            "    unrelated_value = 3\n"
            "    assert (result and unrelated_value) == 3\n\n"
            "def test_boolean_or():\n"
            "    result = calc.add(1, 2)\n"
            "    assert (result or 3) == 3\n\n"
            "def test_unrelated_value():\n"
            "    result = calc.add(1, 2)\n"
            "    unrelated_value = 3\n"
            "    assert unrelated_value == 3\n\n"
            "def test_conditional_substitution():\n"
            "    result = calc.add(1, 2)\n"
            "    assert (result if result else 3) == 3\n\n"
            "def test_wrapper_call():\n"
            "    result = calc.add(1, 2)\n"
            "    assert abs(result) == 3\n\n"
            "def test_destructured_target_result():\n"
            "    result, remainder = calc.add(1, 2)\n"
            "    assert result == 3\n",
            oracle=self._return_oracle(),
        )

        self.assertEqual(len(tests), 6)
        self.assertTrue(all(not test["expected_behavior_assertion"] for test in tests))

    def test_multiple_target_calls_without_unique_return_origin_are_not_proof(self) -> None:
        tests = self._analyze(
            "import calc\n\n"
            "def test_multiple_calls():\n"
            "    result = calc.add(1, 2) + calc.add(3, 4)\n"
            "    assert result == 3\n",
            oracle=self._return_oracle(),
        )

        self.assertFalse(tests[0]["expected_behavior_assertion"])

    def test_runtime_return_proof_requires_the_asserted_target_callsite(self) -> None:
        source = (
            "import calc\n\n"
            "def test_add():\n"
            "    result = calc.add(1, 2)\n"
            "    calc.add(3, 4)\n"
            "    assert result == 3\n"
        )
        self._analyze(source, oracle=self._return_oracle())
        test_path = self.workspace / "tests" / "test_calc.py"
        analysis = analyze_python_test_file_behaviour(
            str(test_path),
            "tests/test_calc.py",
            impl_paths=["calc.py"],
            impl_stems={"calc"},
            target_symbols=["calc.add"],
            expected_behavior_spec=self._return_oracle(),
        )
        test = analysis["per_test"][0]
        assertion_line = test["expected_behavior_assertion_lines"][0]
        asserted_call_line = test["expected_behavior_target_call_lines"][assertion_line][0]
        runtime_trace = {
            "expected_assertion_events": {(test["node_id"], assertion_line)},
            "target_events": [{
                "node_id": test["node_id"],
                "path": "calc.py",
                "symbol": "add",
                "callsite_path": "tests/test_calc.py",
                "callsite_line": asserted_call_line + 1,
            }],
        }

        self.assertEqual(
            _verified_expected_assertion_nodes(
                self._return_oracle(), runtime_trace, [analysis], {"calc.py"}
            ),
            set(),
        )
        runtime_trace["target_events"][0]["callsite_line"] = asserted_call_line
        self.assertEqual(
            _verified_expected_assertion_nodes(
                self._return_oracle(), runtime_trace, [analysis], {"calc.py"}
            ),
            {test["node_id"]},
        )

    def test_side_effect_requires_a_causal_before_call_after_transition(self) -> None:
        tests = self._analyze(
            "import calc\n\n"
            "class Record:\n"
            "    def __init__(self, state):\n"
            "        self.state = state\n\n"
            "def test_causal_transition():\n"
            "    obj = Record('pending')\n"
            "    before = obj.state\n"
            "    calc.process(obj)\n"
            "    after = obj.state\n"
            "    assert before != after\n"
            "    assert after == 'done'\n\n"
            "def test_preexisting_state():\n"
            "    obj = Record('done')\n"
            "    calc.process(obj)\n"
            "    assert obj.state == 'done'\n\n"
            "def test_missing_before_state():\n"
            "    obj = Record('pending')\n"
            "    calc.process(obj)\n"
            "    after = obj.state\n"
            "    assert after == 'done'\n\n"
            "def test_change_before_target_call():\n"
            "    obj = Record('pending')\n"
            "    obj.state = 'done'\n"
            "    before = obj.state\n"
            "    calc.process(obj)\n"
            "    after = obj.state\n"
            "    assert before != after\n"
            "    assert after == 'done'\n\n"
            "def test_unrelated_change_after_target_call():\n"
            "    obj = Record('pending')\n"
            "    before = obj.state\n"
            "    calc.process(obj)\n"
            "    obj.state = 'done'\n"
            "    after = obj.state\n"
            "    assert before != after\n"
            "    assert after == 'done'\n",
            oracle=self._side_effect_oracle(),
        )

        self.assertEqual(len(tests), 5)
        self.assertTrue(tests[0]["expected_behavior_assertion"])
        self.assertEqual(len(tests[0]["side_effect_proofs"]), 1)
        self.assertTrue(all(
            not tests[index]["expected_behavior_assertion"]
            for index in (1, 2, 4)
        ))
        self.assertEqual(len(tests[3]["side_effect_proofs"]), 1)

    def test_runtime_causal_transition_authorizes_and_persists_verification(self) -> None:
        process, evidence, verification, store, objective_id = self._run_and_record_side_effect(
            "def process(obj):\n    obj.state = 'done'\n",
            "from calc import process\n\n"
            "class Record:\n"
            "    def __init__(self):\n"
            "        self.state = 'pending'\n\n"
            "def test_process_changes_state():\n"
            "    obj = Record()\n"
            "    before = obj.state\n"
            "    process(obj)\n"
            "    after = obj.state\n"
            "    assert before != after\n"
            "    assert after == 'done'\n",
            tool_call_id="causal-transition",
        )

        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertTrue(evidence["expected_behavior_verified"])
        self.assertEqual(verification["evidence_status"], EvidenceStatus.VALID.value)
        objective = store.get_objective(objective_id)
        self.assertEqual(objective["criteria"][0]["state"], "VERIFIED")
        self.assertEqual(objective["lifecycle_state"], "ACTIVE")

    def test_noop_target_cannot_verify_preexisting_expected_state(self) -> None:
        process, evidence, verification, store, objective_id = self._run_and_record_side_effect(
            "def process(obj):\n    return None\n",
            "from calc import process\n\n"
            "class Record:\n"
            "    def __init__(self):\n"
            "        self.state = 'done'\n\n"
            "def test_process_does_not_change_state():\n"
            "    obj = Record()\n"
            "    process(obj)\n"
            "    assert obj.state == 'done'\n",
            tool_call_id="noop-preexisting",
        )

        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertFalse(evidence["expected_behavior_verified"])
        self.assertEqual(verification["evidence_status"], EvidenceStatus.INADEQUATE.value)
        objective = store.get_objective(objective_id)
        self.assertNotEqual(objective["criteria"][0]["state"], "VERIFIED")

    def test_state_changed_before_target_call_does_not_authorize_verification(self) -> None:
        process, evidence, verification, store, objective_id = self._run_and_record_side_effect(
            "def process(obj):\n    return None\n",
            "from calc import process\n\n"
            "class Record:\n"
            "    def __init__(self):\n"
            "        self.state = 'pending'\n\n"
            "def test_change_precedes_target():\n"
            "    obj = Record()\n"
            "    obj.state = 'done'\n"
            "    before = obj.state\n"
            "    process(obj)\n"
            "    after = obj.state\n"
            "    assert before != after\n"
            "    assert after == 'done'\n",
            tool_call_id="state-before-target",
        )

        self.assertEqual(process.returncode, 1)
        self.assertFalse(evidence["expected_behavior_verified"])
        self.assertEqual(verification["evidence_status"], EvidenceStatus.INADEQUATE.value)
        self.assertNotEqual(store.get_objective(objective_id)["criteria"][0]["state"], "VERIFIED")

    def test_unrelated_state_mutation_after_target_does_not_authorize_verification(self) -> None:
        process, evidence, verification, store, objective_id = self._run_and_record_side_effect(
            "def process(obj):\n    return None\n",
            "from calc import process\n\n"
            "class Record:\n"
            "    def __init__(self):\n"
            "        self.state = 'pending'\n\n"
            "def test_unrelated_change():\n"
            "    obj = Record()\n"
            "    before = obj.state\n"
            "    process(obj)\n"
            "    obj.state = 'done'\n"
            "    after = obj.state\n"
            "    assert before != after\n"
            "    assert after == 'done'\n",
            tool_call_id="unrelated-state-change",
        )

        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertFalse(evidence["expected_behavior_verified"])
        self.assertEqual(verification["evidence_status"], EvidenceStatus.INADEQUATE.value)
        self.assertNotEqual(store.get_objective(objective_id)["criteria"][0]["state"], "VERIFIED")


if __name__ == "__main__":
    unittest.main()
