"""Stage 8 P2 tests: Accurate user contradiction and reproduction classification."""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_toolkit import universal_stop_miner
from agy_toolkit.contradiction_memory import (
    ContradictionMemory,
    MethodTrustStatus,
    ReproState,
    classify_user_reproduction,
    detect_user_contradiction_from_steps,
)
from agy_toolkit.evidence_ledger import EvidenceLedger, EvidenceStatus, TestProvenance, VerificationMethodKind
from agy_toolkit.objective_guard import resolve_or_create_session_contract
from agy_toolkit.outcome_store import CriterionState, ObjectiveLifecycle, OutcomeStore


class TestStage8ContradictionClassification(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="agy_stage8_p2c_")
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

    def test_required_reproduction_classification_cases(self) -> None:
        cases = [
            # (text, expected_has_repro, expected_repro_state)
            ("The bug is still present; I reproduced it.", True, ReproState.USER_REPRODUCED.value),
            ("The bug is still present; no repro yet.", False, ReproState.USER_REPORTED_UNREPRODUCED.value),
            ("The fix is still broken; no repro yet, only a description.", False, ReproState.USER_REPORTED_UNREPRODUCED.value),
            ("The bug still fails; I have not reproduced the issue.", False, ReproState.USER_REPORTED_UNREPRODUCED.value),
            ("It is still broken. Unable to reproduce this locally.", False, ReproState.USER_REPORTED_UNREPRODUCED.value),
            ("The bug remains. The reproduction is pending.", False, ReproState.USER_REPORTED_UNREPRODUCED.value),
            ("Still broken without a reproducer.", False, ReproState.USER_REPORTED_UNREPRODUCED.value),
            ("Still broken; cannot reproduce right now.", False, ReproState.USER_REPORTED_UNREPRODUCED.value),
            ("Not fixed yet; I haven't tried to reproduce it.", False, ReproState.USER_REPORTED_UNREPRODUCED.value),
            ("Still broken; can you reproduce it?", False, ReproState.USER_REPORTED_UNREPRODUCED.value),
            ("The bug is still wrong. I can reproduce it using the original input.", True, ReproState.USER_REPRODUCED.value),
            ("That didn't fix it; still persists. Repro: input=1.005 expected=1.01 got=1.00", True, ReproState.USER_REPRODUCED.value),
            ("Still failing. Steps to reproduce:\n1. run cli\nTraceback (most recent call last): ValueError", True, ReproState.USER_REPRODUCED.value),
        ]
        for text, expected_repro, expected_state in cases:
            with self.subTest(text=text):
                res = classify_user_reproduction(text)
                self.assertEqual(res["has_repro"], expected_repro, msg=res)
                self.assertEqual(res["repro_state"], expected_state, msg=res)

        # Standalone negation phrases without contradiction phrases
        self.assertFalse(classify_user_reproduction("I have not reproduced the issue.")["has_repro"])
        self.assertFalse(classify_user_reproduction("Unable to reproduce this locally.")["has_repro"])
        self.assertFalse(classify_user_reproduction("The reproduction is pending.")["has_repro"])

        # Step-level detection honors USER_INPUT only and classifies correctly
        hits = detect_user_contradiction_from_steps([
            {"step_index": 0, "type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Still broken; I reproduced it."},
            {"step_index": 1, "type": "USER_INPUT", "content": "The fix is still broken; no repro yet, only a description."},
            {"step_index": 2, "type": "USER_INPUT", "content": "The bug is still present; I reproduced it."},
        ])
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["step_index"], 1)
        self.assertFalse(hits[0]["has_repro"])
        self.assertEqual(hits[1]["step_index"], 2)
        self.assertTrue(hits[1]["has_repro"])

    def test_reported_vs_user_reproduced_persistence_restart_and_non_upgrade(self) -> None:
        Path(self.ws, "app.py").write_text("def tax(x): return round(x, 2)\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir()
        Path(self.ws, "tests", "test_app.py").write_text(
            "from app import tax\n\ndef test_tax():\n    assert tax(1.23) == 1.23\n",
            encoding="utf-8",
        )
        tp = os.path.join(self.cli_home, "brain", "sess-c1", "transcript.jsonl")
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        Path(tp).write_text(
            json.dumps({
                "step_index": 0,
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>\nFix bug in app.py\n</USER_REQUEST>",
            }) + "\n",
            encoding="utf-8",
        )
        contract, _, _ = resolve_or_create_session_contract(
            {"conversationId": "sess-c1", "cwd": self.ws, "workspacePaths": [self.ws], "lastUserInput": "Fix bug in app.py"},
            self.ws,
            private_dir=self.priv,
            create=True,
        )
        obj_id = contract["objective_id"]
        store = OutcomeStore(self.ws)
        ledger = EvidenceLedger(store)
        cm = ContradictionMemory(store)
        store.update_criteria_set(
            obj_id,
            [
                {
                    "criterion_id": cid,
                    "description": "Verification command exits successfully",
                    "criterion_type": "command_exit_code",
                    "required_level": 2,
                }
                for cid in ("bug_repro_and_regression", "affected_tests_pass")
            ],
            verification_plan={"required_methods": ["command_execution"]},
            criteria_readiness="READY",
        )
        store.transition_objective(obj_id, ObjectiveLifecycle.ACTIVE)
        for cid in ("bug_repro_and_regression", "affected_tests_pass"):
            ledger.record_verification(
                objective_id=obj_id,
                criterion_id=cid,
                method_id=f"m_{cid}",
                method_kind=VerificationMethodKind.COMMAND_EXECUTION.value,
                evidence_ref="step:0",
                exit_status=0,
                command="true",
                provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
            )
        store.transition_objective(obj_id, ObjectiveLifecycle.COMPLETED, reason="All passed")

        # 7: User reports defect WITHOUT reproduction -> USER_REPORTED_UNREPRODUCED (NOT USER_REPRODUCED!)
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1,
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>\nThe fix is still broken; no repro yet, only a description.\n</USER_REQUEST>",
            }) + "\n")

        resp1 = self._run_stop({"conversationId": "sess-c1", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        self.assertEqual(resp1.get("decision"), "continue")

        # Simulate restart & check persisted contradiction
        store_r1 = OutcomeStore(self.ws)
        cm_r1 = ContradictionMemory(store_r1)
        ctrs1 = cm_r1.list_contradictions(obj_id, unresolved_only=True)
        self.assertTrue(ctrs1)
        self.assertEqual(ctrs1[0]["repro_state"], ReproState.USER_REPORTED_UNREPRODUCED.value)
        self.assertEqual(ctrs1[0]["user_supplied_repro"], False)
        self.assertEqual(store_r1.get_objective(obj_id)["lifecycle_state"], ObjectiveLifecycle.NEEDS_WORK.value)
        dm1 = cm_r1.list_discredited_methods(obj_id)
        self.assertTrue(all(d["status"] == MethodTrustStatus.CHALLENGED_BY_USER.value for d in dm1))

        # Repeating another un-reproduced complaint MUST NOT upgrade to USER_REPRODUCED
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 2,
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>\nIt still fails; unable to reproduce this locally.\n</USER_REQUEST>",
            }) + "\n")
        self._run_stop({"conversationId": "sess-c1", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        ctrs2 = ContradictionMemory(OutcomeStore(self.ws)).list_contradictions(obj_id, unresolved_only=True)
        self.assertTrue(all(c["repro_state"] == ReproState.USER_REPORTED_UNREPRODUCED.value for c in ctrs2))

        # 8: User subsequently reproduces defect -> recorded as USER_REPRODUCED and DEMONSTRATED_INADEQUATE (without AGY_REPRODUCED!)
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 3,
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>\nThe bug is still present; I reproduced it. input: 2.345 expected: 2.35 got: 2.34\n</USER_REQUEST>",
            }) + "\n")
        self._run_stop({"conversationId": "sess-c2-new-sess", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        # Also test direct session switch using same objective via original session
        self._run_stop({"conversationId": "sess-c1", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        cm_r2 = ContradictionMemory(OutcomeStore(self.ws))
        ctrs3 = cm_r2.list_contradictions(obj_id, unresolved_only=True)
        self.assertTrue(any(c["repro_state"] == ReproState.USER_REPRODUCED.value and not c["agy_reproduced"] for c in ctrs3))


if __name__ == "__main__":
    unittest.main()
