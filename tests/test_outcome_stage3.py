"""Stage 3 Acceptance & Integration Tests: Contradiction & Falsification Memory."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_toolkit.contradiction_memory import (
    ContradictionMemory,
    DisputeStatus,
    MethodTrustStatus,
    ReproState,
    detect_user_contradiction_from_steps,
)
from agy_toolkit.evidence_ledger import (
    EvidenceLedger,
    EvidenceStatus,
    TestProvenance,
    VerificationMethodKind,
)
from agy_toolkit.outcome_store import CriterionState, ObjectiveLifecycle, OutcomeStore, OutcomeStoreError


class TestStage3ContradictionMemory(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.ws = self.tmp / "ws"
        self.sup_dir = self.tmp / "sup"
        self.ws.mkdir()
        self.sup_dir.mkdir()
        self._env_patch = patch.dict(os.environ, {"AGY_SUPERVISOR_STATE_DIR": str(self.sup_dir)})
        self._env_patch.start()
        self.store = OutcomeStore(str(self.ws), auth_state_dir=str(self.sup_dir))
        self.ledger = EvidenceLedger(self.store)
        self.cm = ContradictionMemory(self.store)

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def _create_verified_completed_objective(self) -> tuple[str, str]:
        obj = self.store.create_objective(
            title="Fix rounding",
            original_requirements="Fix half-up rounding to 2dp",
            criteria=[
                {"criterion_id": "c_round", "description": "Rounding passes", "criterion_type": "unit_tests"},
                {"criterion_id": "c_other", "description": "Other tests pass", "criterion_type": "unit_tests"},
            ],
            verification_plan={"required_methods": ["unit_tests"]},
            session_id="sess-1",
        )
        v1 = self.ledger.record_verification(
            objective_id=obj["objective_id"],
            criterion_id="c_round",
            method_id="pytest_smoke_rounding",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="step:10",
            exit_status=0,
            command="pytest tests/test_smoke.py",
            output="2 passed in 0.05s",
            relevant_assertions=1,
            behavioural_evidence={
                "target_exercised": True,
                "runtime_execution_observed": True,
                "behaviour_checked": True,
                "expected_behavior_verified": True,
            },
            provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
        )
        self.ledger.record_verification(
            objective_id=obj["objective_id"],
            criterion_id="c_other",
            method_id="pytest_other",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="step:11",
            exit_status=0,
            command="pytest tests/test_other.py",
            output="4 passed in 0.05s",
            relevant_assertions=1,
            behavioural_evidence={
                "target_exercised": True,
                "runtime_execution_observed": True,
                "behaviour_checked": True,
                "expected_behavior_verified": True,
            },
            provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
        )
        self.store.transition_objective(
            obj["objective_id"], ObjectiveLifecycle.COMPLETED, reason="Initial verification passed"
        )
        return obj["objective_id"], v1["verification_id"]

    def test_13_to_19_full_contradiction_repro_disqualification_and_restoration(self):
        obj_id, v1_id = self._create_verified_completed_objective()

        # 13 & 14: User reports bug remains AND supplies reproduction -> USER_REPRODUCED (not AGY_REPRODUCED)
        ctr = self.cm.record_user_contradiction(
            objective_id=obj_id,
            criterion_id="c_round",
            user_correction="Rounding bug still occurs: input=1.005 expected=1.01 got=1.00",
            user_supplied_repro=True,
            repro_evidence_ref="user_msg:step_20",
            session_id="sess-2",
        )
        self.assertEqual(ctr["source"], "USER_REJECTED_VERIFICATION")
        self.assertTrue(ctr["user_supplied_repro"])
        self.assertFalse(ctr["agy_reproduced"])
        self.assertEqual(ctr["repro_state"], ReproState.USER_REPRODUCED.value)
        self.assertEqual(ctr["dispute_status"], DisputeStatus.UNRESOLVED.value)

        # Objective reopened, criterion DISPROVEN, prior verification DISPUTED
        reloaded = self.store.get_objective(obj_id)
        self.assertEqual(reloaded["lifecycle_state"], ObjectiveLifecycle.REOPENED.value)
        crit_states = {c["criterion_id"]: c["state"] for c in reloaded["criteria"]}
        self.assertEqual(crit_states["c_round"], CriterionState.DISPROVEN.value)
        self.assertEqual(crit_states["c_other"], CriterionState.VERIFIED.value)
        verifs = {v["verification_id"]: v for v in self.ledger.list_verifications(obj_id, criterion_id="c_round")}
        self.assertEqual(verifs[v1_id]["evidence_status"], EvidenceStatus.DISPUTED.value)

        # 15: AGY independently reproduces defect -> AGY_REPRODUCED + DISQUALIFIED_FOR_DEFECT
        ctr2 = self.cm.record_agy_reproduction(
            contradiction_id=ctr["contradiction_id"],
            repro_evidence_ref="step:25:python_repro",
            session_id="sess-2",
        )
        self.assertTrue(ctr2["agy_reproduced"])
        self.assertEqual(ctr2["repro_state"], ReproState.AGY_REPRODUCED.value)
        verifs2 = {v["verification_id"]: v for v in self.ledger.list_verifications(obj_id, criterion_id="c_round")}
        self.assertEqual(verifs2[v1_id]["evidence_status"], EvidenceStatus.DISPROVEN.value)

        discredited = self.cm.list_discredited_methods(obj_id, criterion_id="c_round")
        self.assertEqual(len(discredited), 1)
        self.assertEqual(discredited[0]["method_id"], "pytest_smoke_rounding")
        self.assertEqual(discredited[0]["status"], MethodTrustStatus.DISQUALIFIED_FOR_DEFECT.value)

        # 16: Survives process restart & new session (fresh OutcomeStore/ContradictionMemory instances)
        store_restarted = OutcomeStore(str(self.ws), auth_state_dir=str(self.sup_dir))
        ledger_restarted = EvidenceLedger(store_restarted)
        cm_restarted = ContradictionMemory(store_restarted)
        store_restarted.associate_session(obj_id, "sess-3")
        open_ctrs = cm_restarted.list_contradictions(obj_id, unresolved_only=True)
        self.assertEqual(len(open_ctrs), 1)
        self.assertEqual(open_ctrs[0]["contradiction_id"], ctr["contradiction_id"])

        # 17: Re-running the inadequate method cannot restore completion eligibility
        v_repeat = ledger_restarted.record_verification(
            objective_id=obj_id,
            criterion_id="c_round",
            method_id="pytest_smoke_rounding",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="step:30",
            exit_status=0,
            command="pytest tests/test_smoke.py",
            output="2 passed in 0.05s",
            provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
            session_id="sess-3",
        )
        self.assertEqual(v_repeat["evidence_status"], EvidenceStatus.INADEQUATE.value)
        with self.assertRaises(OutcomeStoreError):
            cm_restarted.resolve_contradiction(
                contradiction_id=ctr["contradiction_id"],
                resolving_verification_id=v_repeat["verification_id"],
                session_id="sess-3",
            )

        # Unrelated objective/criterion using pytest is NOT globally discredited
        other_obj = store_restarted.create_objective(
            title="Other task",
            original_requirements="Fix unrelated CLI",
            criteria=[{"criterion_id": "c_cli", "description": "CLI tests pass", "criterion_type": "unit_tests"}],
            verification_plan={"required_methods": ["unit_tests"]},
        )
        v_unrelated = ledger_restarted.record_verification(
            objective_id=other_obj["objective_id"],
            criterion_id="c_cli",
            method_id="pytest_cli",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="step:31",
            exit_status=0,
            command="pytest tests/test_cli.py",
            output="3 passed in 0.04s",
            relevant_assertions=1,
            behavioural_evidence={
                "target_exercised": True,
                "runtime_execution_observed": True,
                "behaviour_checked": True,
                "expected_behavior_verified": True,
            },
            provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
        )
        self.assertEqual(v_unrelated["evidence_status"], EvidenceStatus.VALID.value)

        # 18 & 19: Adequate alternative verification method restores completion eligibility & preserves history
        v_alt = ledger_restarted.record_verification(
            objective_id=obj_id,
            criterion_id="c_round",
            method_id="pytest_boundary_decimal_suite",
            method_kind=VerificationMethodKind.REGRESSION_TESTS.value,
            evidence_ref="step:35",
            exit_status=0,
            command="pytest tests/test_rounding_boundaries.py",
            output="8 passed in 0.08s",
            relevant_assertions=4,
            behavioural_evidence={
                "target_exercised": True,
                "runtime_execution_observed": True,
                "behaviour_checked": True,
                "expected_behavior_verified": True,
                "defect_discriminated": True,
            },
            provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
            session_id="sess-3",
        )
        self.assertEqual(v_alt["evidence_status"], EvidenceStatus.VALID.value)
        resolved = cm_restarted.resolve_contradiction(
            contradiction_id=ctr["contradiction_id"],
            resolving_verification_id=v_alt["verification_id"],
            session_id="sess-3",
        )
        self.assertEqual(resolved["dispute_status"], DisputeStatus.RESOLVED.value)

        completed_again = store_restarted.transition_objective(
            obj_id, ObjectiveLifecycle.COMPLETED, reason="Boundary regression suite verified"
        )
        self.assertEqual(completed_again["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)

        # 19: Historical evidence preserved (v1 DISPROVEN, v_repeat INADEQUATE, v_alt VALID)
        all_hist = ledger_restarted.list_verifications(obj_id, criterion_id="c_round")
        self.assertEqual(len(all_hist), 3)
        self.assertEqual([h["evidence_status"] for h in all_hist], ["DISPROVEN", "INADEQUATE", "VALID"])

    def test_detect_user_contradiction_ignores_model_and_system_steps(self):
        steps = [
            {"step_index": 0, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "The bug is still there."},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "content": "not fixed yet"},
            {
                "step_index": 2,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "<USER_REQUEST>\nThat didn't fix it; the bug still persists. Repro: input=1.005 expected=1.01 got=1.00\n</USER_REQUEST>",
            },
        ]
        hits = detect_user_contradiction_from_steps(steps)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["step_index"], 2)
        self.assertTrue(hits[0]["has_repro"])


if __name__ == "__main__":
    unittest.main()
