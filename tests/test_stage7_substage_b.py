"""Stage 7 Substage B Tests: Live Stop Hook Uses evaluate_outcome() as Authoritative Decision."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_toolkit import universal_stop_miner
from agy_toolkit.evidence_ledger import EvidenceLedger, TestProvenance, VerificationMethodKind
from agy_toolkit.objective_supervisor import InternalDecision, SupervisorDecision, SupervisorState
from agy_toolkit.outcome_store import CriterionState, ObjectiveLifecycle, OutcomeStore, PersistenceUnavailableError


class TestStage7SubstageBLiveStopAuthority(unittest.TestCase):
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
                "AGY_STOP_SYNC_ADVISORY": "1",
                "AGY_OBJECTIVE_CONTRACT": "",
            },
        )
        self._env_patch.start()
        self.store = OutcomeStore(str(self.ws), auth_state_dir=str(self.sup_dir))

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def _run_stop(self, payload: dict) -> dict:
        buf = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", buf):
            universal_stop_miner.main()
        return json.loads(buf.getvalue().strip())

    def test_active_objective_uses_evaluate_outcome_and_legacy_cannot_override(self):
        tp = self.cli_home / "brain" / "conv-b1" / "transcript_full.jsonl"
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Fix parser bug"}) + "\n",
            encoding="utf-8",
        )
        # Mock legacy evaluator to return COMPLETED; live Stop MUST NOT call or obey it
        with patch(
            "agy_toolkit.objective_supervisor.evaluate_objective_progress",
            return_value=SupervisorDecision(state=SupervisorState.COMPLETED, reason="legacy override"),
        ) as m_legacy, patch(
            "agy_toolkit.objective_supervisor.evaluate_outcome",
            wraps=__import__("agy_toolkit.objective_supervisor", fromlist=["evaluate_outcome"]).evaluate_outcome,
        ) as m_outcome:
            # First turn creates objective; force its criterion STALE in OutcomeStore
            from agy_toolkit.objective_guard import resolve_or_create_session_contract

            contract, _, _ = resolve_or_create_session_contract(
                {"conversationId": "conv-b1", "cwd": str(self.ws), "workspacePaths": [str(self.ws)], "lastUserInput": "Fix parser bug"},
                str(self.ws),
            )
            self.store.update_criterion_state(
                contract["objective_id"], contract["derived_criteria"][0]["criterion_id"], CriterionState.STALE
            )

            out = self._run_stop({
                "conversationId": "conv-b1",
                "cwd": str(self.ws),
                "workspacePaths": [str(self.ws)],
                "transcriptPath": str(tp),
                "lastUserInput": "Fix parser bug",
                "fullyIdle": True,
            })

        self.assertEqual(m_legacy.call_count, 0)
        self.assertEqual(m_outcome.call_count, 1)
        self.assertEqual(out["decision"], "continue")
        self.assertIn("STALE_VERIFICATION", out["reason"])

        obj = self.store.get_objective(contract["objective_id"])
        self.assertEqual(obj["last_decision"], InternalDecision.REDIRECT_VERIFICATION.value)
        self.assertEqual(obj["last_host_response"]["decision"], "continue")

    def test_blocked_disproven_and_missing_store_state_fail_closed(self):
        tp = self.cli_home / "brain" / "conv-b2" / "transcript_full.jsonl"
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Update production IAM policy"}) + "\n",
            encoding="utf-8",
        )
        out_auth = self._run_stop({
            "conversationId": "conv-b2",
            "cwd": str(self.ws),
            "workspacePaths": [str(self.ws)],
            "transcriptPath": str(tp),
            "lastUserInput": "Update production IAM policy",
            "fullyIdle": True,
        })
        self.assertEqual(out_auth, {"decision": "stop"})
        objs = self.store.find_objectives_for_session("conv-b2")
        self.assertEqual(len(objs), 1)
        self.assertEqual(objs[0]["lifecycle_state"], ObjectiveLifecycle.BLOCKED.value)
        self.assertEqual(objs[0]["last_decision"], InternalDecision.BLOCK_UNVERIFIED.value)

        # Missing/unavailable OutcomeStore fails closed cleanly without completion
        with patch("agy_toolkit.outcome_store.OutcomeStore.get_objective", side_effect=PersistenceUnavailableError("db down")):
            out_err = self._run_stop({
                "conversationId": "conv-b2",
                "cwd": str(self.ws),
                "workspacePaths": [str(self.ws)],
                "transcriptPath": str(tp),
                "lastUserInput": "Update production IAM policy",
                "fullyIdle": True,
            })
        self.assertEqual(out_err, {"decision": "stop"})

    def test_unscoped_session_does_not_acquire_another_sessions_objective(self):
        self.store.create_objective(
            objective_id="obj-other-session",
            title="Other work",
            original_requirements="Fix other",
            criteria=[{"criterion_id": "c1", "description": "Tests", "criterion_type": "unit_tests"}],
            verification_plan={"required_methods": ["unit_tests"]},
            session_id="sess-A",
        )
        out = self._run_stop({"cwd": str(self.ws), "workspacePaths": [str(self.ws)], "fullyIdle": True})
        self.assertEqual(out, {"decision": "stop"})
        self.assertEqual(self.store.find_objectives_for_session("default"), [])
        self.assertEqual(self.store.get_objective("obj-other-session")["associated_sessions"], ["sess-A"])


if __name__ == "__main__":
    unittest.main()
