"""Stage 4 & Section 8 Acceptance Tests: Outcome Supervisor, Structured Interventions, Telemetry & Concurrency."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_toolkit import universal_stop_miner
from agy_toolkit.async_jobs import AsyncJobManager, JobStatus
from agy_toolkit.contradiction_memory import ContradictionMemory
from agy_toolkit.evidence_ledger import (
    EvidenceLedger,
    TestProvenance,
    VerificationMethodKind,
    compute_change_set,
)
from agy_toolkit.objective_supervisor import (
    InternalDecision,
    SupervisorState,
    evaluate_objective_progress,
    evaluate_outcome,
    to_stop_hook_response,
)
from agy_toolkit.outcome_store import ObjectiveLifecycle, OutcomeStore, PersistenceUnavailableError


class TestStage4OutcomeAndConcurrency(unittest.TestCase):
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
        self.ledger = EvidenceLedger(self.store)
        self.cm = ContradictionMemory(self.store)
        self.jobs = AsyncJobManager(self.store)

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_20_21_22_failed_pytest_then_unrelated_ls_retains_failures_and_signals(self):
        contract = {"objective_id": "obj-20", "permitted_targets": [str(self.ws)], "success_criteria": ["tests_pass"], "max_redirects": 2}
        obs = [
            {"source": "host_transcript", "trusted_host_verified": True, "tool_name": "run_command", "command": "pytest", "outcome": "failed", "exit_code": 1},
            {"source": "host_transcript", "trusted_host_verified": True, "tool_name": "run_command", "command": "pytest", "outcome": "failed", "exit_code": 1},
            {"source": "host_transcript", "trusted_host_verified": True, "tool_name": "run_command", "command": "pytest", "outcome": "failed", "exit_code": 1},
            {"source": "host_transcript", "trusted_host_verified": True, "tool_name": "run_command", "command": "ls -la", "outcome": "succeeded", "exit_code": 0},
        ]
        dec = evaluate_objective_progress(obs, contract, workspace=str(self.ws), session_id="s-20")
        self.assertEqual(dec.state, SupervisorState.REDIRECT)
        self.assertEqual(dec.internal_decision, InternalDecision.REDIRECT_CORRECTION)
        self.assertTrue(dec.command_success)
        self.assertFalse(dec.objective_progress)
        self.assertFalse(dec.verification_adequacy)

        # Single unrelated `ls` alone is not objective progress or verification adequacy
        dec_ls = evaluate_objective_progress([obs[-1]], contract, workspace=str(self.ws), session_id="s-20b")
        self.assertEqual(dec_ls.state, SupervisorState.CONTINUE)
        self.assertTrue(dec_ls.command_success)
        self.assertFalse(dec_ls.objective_progress)
        self.assertFalse(dec_ls.verification_adequacy)

    def test_23_24_25_claim_audit_redirect_limit_and_genuine_completion(self):
        obj = self.store.create_objective(
            title="Fix math",
            original_requirements="Fix add bug",
            criteria=[{"criterion_id": "c_unit", "description": "Unit tests pass", "criterion_type": "unit_tests"}],
            verification_plan={"required_methods": ["unit_tests"]},
            max_redirects=1,
            session_id="s-23",
        )
        # 23: Agent claims completion without evidence -> REDIRECT_VERIFICATION (CLAIM_MISMATCH)
        dec1 = evaluate_outcome(
            objective_id=obj["objective_id"],
            workspace=str(self.ws),
            session_id="s-23",
            outcome_store=self.store,
            agent_claim_text="All tests passed, everything is fixed and ready to merge!",
            fully_idle=True,
        )
        self.assertEqual(dec1.internal_decision, InternalDecision.REDIRECT_VERIFICATION)
        self.assertEqual(dec1.intervention["code"], "CLAIM_MISMATCH")
        self.assertEqual(dec1.host_response["decision"], "continue")
        self.assertEqual(dec1.redirect_count, 1)

        # 24: Still unverified at redirect limit (1/1) -> ESCALATE_USER, host stops, objective BLOCKED
        dec2 = evaluate_outcome(
            objective_id=obj["objective_id"],
            workspace=str(self.ws),
            session_id="s-23",
            outcome_store=self.store,
            agent_claim_text="Still done!",
            fully_idle=True,
        )
        self.assertEqual(dec2.internal_decision, InternalDecision.ESCALATE_USER)
        self.assertEqual(dec2.host_response, {})
        blocked_obj = self.store.get_objective(obj["objective_id"])
        self.assertEqual(blocked_obj["lifecycle_state"], ObjectiveLifecycle.BLOCKED.value)

        # 25: Genuine fix with valid fresh evidence completes cleanly
        cs = compute_change_set(str(self.ws))
        self.ledger.record_change_set(obj["objective_id"], cs, session_id="s-23")
        self.ledger.record_verification(
            objective_id=obj["objective_id"],
            criterion_id="c_unit",
            method_id="pytest_math",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="step:99",
            exit_status=0,
            command="pytest tests/test_math.py",
            output="4 passed in 0.05s",
            relevant_assertions=2,
            behavioural_evidence={
                "target_exercised": True,
                "runtime_execution_observed": True,
                "behaviour_checked": True,
                "expected_behavior_verified": True,
            },
            impl_fingerprint=cs["impl_fingerprint"],
            provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
            session_id="s-23",
        )
        dec3 = evaluate_outcome(
            objective_id=obj["objective_id"],
            workspace=str(self.ws),
            session_id="s-23",
            outcome_store=self.store,
            fully_idle=True,
        )
        self.assertEqual(dec3.internal_decision, InternalDecision.ALLOW_COMPLETION)
        self.assertTrue(dec3.verification_adequacy)
        self.assertEqual(dec3.host_response, {})
        final_obj = self.store.get_objective(obj["objective_id"])
        self.assertEqual(final_obj["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)

    def test_non_idle_stop_defers_completion(self):
        obj = self.store.create_objective(
            title="Async task",
            original_requirements="Fix bug",
            criteria=[{"criterion_id": "c1", "description": "Tests pass", "criterion_type": "unit_tests"}],
            verification_plan={"required_methods": ["unit_tests"]},
            session_id="s-idle",
        )
        self.ledger.record_verification(
            objective_id=obj["objective_id"],
            criterion_id="c1",
            method_id="pytest_1",
            method_kind=VerificationMethodKind.UNIT_TESTS.value,
            evidence_ref="step:1",
            exit_status=0,
            command="pytest",
            output="1 passed in 0.01s",
        )
        dec = evaluate_outcome(
            objective_id=obj["objective_id"],
            workspace=str(self.ws),
            session_id="s-idle",
            outcome_store=self.store,
            fully_idle=False,
        )
        self.assertEqual(dec.internal_decision, InternalDecision.BLOCK_UNVERIFIED)
        self.assertNotEqual(self.store.get_objective(obj["objective_id"])["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)

    def test_32_to_40_async_jobs_idempotency_staleness_contradiction_restart_and_lock_fail_closed(self):
        # 32 & 33: Duplicate event & duplicate job idempotency
        obj = self.store.create_objective(
            title="Concurrent test",
            original_requirements="Fix parser",
            criteria=[{"criterion_id": "c1", "description": "Tests pass", "criterion_type": "unit_tests"}],
            verification_plan={"required_methods": ["unit_tests"]},
            session_id="s-async",
            idempotency_key="create:idem-1",
        )
        obj_dup = self.store.create_objective(
            title="Concurrent test",
            original_requirements="Fix parser",
            criteria=[{"criterion_id": "c1", "description": "Tests pass", "criterion_type": "unit_tests"}],
            verification_plan={"required_methods": ["unit_tests"]},
            session_id="s-async",
            idempotency_key="create:idem-1",
        )
        self.assertEqual(obj["objective_id"], obj_dup["objective_id"])
        self.assertEqual(len(obj_dup["events"]), 1)

        j1 = self.jobs.enqueue_job(
            objective_id=obj["objective_id"],
            job_type="verify_extract",
            impl_fingerprint="fp_v1",
            idempotency_key="job-idem-1",
        )
        j1_dup = self.jobs.enqueue_job(
            objective_id=obj["objective_id"],
            job_type="verify_extract",
            impl_fingerprint="fp_v1",
            idempotency_key="job-idem-1",
        )
        self.assertEqual(j1["job_id"], j1_dup["job_id"])

        # 38: Lease & crash recovery via expired lease
        leased = self.jobs.lease_next_job(lease_owner="worker-dead", lease_ttl_seconds=1.0)
        self.assertIsNotNone(leased)
        with self.store._tx(write=True) as conn:
            conn.execute("UPDATE async_jobs SET lease_expires_at = 1.0 WHERE job_id = ?", (leased["job_id"],))
        recovered = self.jobs.lease_next_job(lease_owner="worker-alive", lease_ttl_seconds=60.0)
        self.assertIsNotNone(recovered)
        self.assertEqual(recovered["job_id"], leased["job_id"])
        self.assertEqual(recovered["lease_owner"], "worker-alive")

        # Valid conditional completion (cannot mark objective COMPLETED by itself!)
        applied = self.jobs.complete_job_conditional(
            recovered["job_id"],
            lease_owner="worker-alive",
            diagnostic_result={"summary": "Extracted step 1"},
            current_impl_fingerprint="fp_v1",
        )
        self.assertEqual(applied["status"], JobStatus.APPLIED.value)
        self.assertNotEqual(self.store.get_objective(obj["objective_id"])["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)
        # Re-applying is idempotent
        applied2 = self.jobs.complete_job_conditional(
            recovered["job_id"],
            lease_owner="worker-alive",
            diagnostic_result={"summary": "Duplicate"},
        )
        self.assertEqual(applied2["status"], JobStatus.APPLIED.value)

        # 34 & 35: Delayed worker result invalidated by code change (impl_fingerprint mismatch)
        j2 = self.jobs.enqueue_job(objective_id=obj["objective_id"], job_type="verify_extract", impl_fingerprint="fp_v1")
        l2 = self.jobs.lease_next_job(lease_owner="worker-2")
        stale_code = self.jobs.complete_job_conditional(
            l2["job_id"],
            lease_owner="worker-2",
            diagnostic_result={"proposed_pass": True},
            current_impl_fingerprint="fp_v2_new_edit",
        )
        self.assertEqual(stale_code["status"], JobStatus.STALE_RESULT.value)
        self.assertIn("impl_fingerprint_mismatch", stale_code["diagnostic_result"]["stale_reason"])

        # 36 & 40: User correction concurrent with worker PASS -> STALE_RESULT, DISPROVEN preserved
        j3 = self.jobs.enqueue_job(objective_id=obj["objective_id"], job_type="verify_extract", impl_fingerprint="fp_v2")
        l3 = self.jobs.lease_next_job(lease_owner="worker-3")
        self.cm.record_user_contradiction(
            objective_id=obj["objective_id"],
            criterion_id="c1",
            user_correction="Still broken after edit",
            session_id="s-async",
        )
        stale_contra = self.jobs.complete_job_conditional(
            l3["job_id"],
            lease_owner="worker-3",
            diagnostic_result={"proposed_pass": True},
            current_impl_fingerprint="fp_v2",
        )
        self.assertEqual(stale_contra["status"], JobStatus.STALE_RESULT.value)
        self.assertEqual(self.store.get_objective(obj["objective_id"])["criteria"][0]["state"], "DISPROVEN")

        # 39: Persistence failure / DB lock cannot authorize completion
        with patch.object(self.store, "get_objective", side_effect=PersistenceUnavailableError("db locked")):
            dec_err = evaluate_outcome(
                objective_id=obj["objective_id"],
                workspace=str(self.ws),
                session_id="s-async",
                outcome_store=self.store,
            )
        self.assertEqual(dec_err.internal_decision, InternalDecision.BLOCK_UNVERIFIED)
        self.assertEqual(dec_err.state, SupervisorState.PAUSE)

    def test_stop_hook_emits_auditable_outcome_telemetry(self):
        tp = self.tmp / "cli_home" / "brain" / "conv-tel-1" / "transcript.jsonl"
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "Fix parser bug"}) + "\n",
            encoding="utf-8",
        )
        payload = {
            "conversationId": "conv-tel-1",
            "cwd": str(self.ws),
            "workspacePaths": [str(self.ws)],
            "transcriptPath": str(tp),
            "lastUserInput": "Fix parser bug with secret sk-ant-1234567890abcdef",
            "fullyIdle": True,
        }
        with patch.dict(os.environ, {"AGY_CLI_HOME": str(self.tmp / "cli_home")}), \
             patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", io.StringIO()):
            universal_stop_miner.main()

        lines = self.tel_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        self.assertEqual(rec["hook"], "Stop")
        self.assertTrue(rec["contract_available"])
        self.assertIn("objective_id", rec)
        self.assertIn("internal_decision", rec)
        self.assertIn("host_response_decision", rec)
        self.assertEqual(rec["supervisor_trigger"], "stop_idle")
        self.assertNotIn("sk-ant-", json.dumps(rec))

    def test_37_concurrent_stop_and_worker_updates_transaction_safe(self):
        from concurrent.futures import ThreadPoolExecutor

        obj = self.store.create_objective(
            title="Parallel stress",
            original_requirements="Fix parser",
            criteria=[{"criterion_id": "c1", "description": "Tests pass", "criterion_type": "unit_tests"}],
            verification_plan={"required_methods": ["unit_tests"]},
            max_redirects=10,
            session_id="s-conc",
        )
        for i in range(6):
            self.jobs.enqueue_job(
                objective_id=obj["objective_id"],
                job_type="extract_evidence",
                impl_fingerprint="fp_1",
                idempotency_key=f"conc-job-{i}",
            )

        errors: list[Exception] = []

        def worker_fn(wid: int) -> None:
            try:
                local_store = OutcomeStore(str(self.ws), auth_state_dir=str(self.sup_dir))
                local_jobs = AsyncJobManager(local_store)
                job = local_jobs.lease_next_job(lease_owner=f"w-{wid}")
                if job:
                    local_jobs.complete_job_conditional(
                        job["job_id"],
                        lease_owner=f"w-{wid}",
                        diagnostic_result={"worker": wid},
                        current_impl_fingerprint="fp_1",
                    )
            except Exception as exc:
                errors.append(exc)

        def stop_fn(sid: int) -> None:
            try:
                local_store = OutcomeStore(str(self.ws), auth_state_dir=str(self.sup_dir))
                evaluate_outcome(
                    objective_id=obj["objective_id"],
                    workspace=str(self.ws),
                    session_id=f"s-conc-{sid}",
                    outcome_store=local_store,
                    fully_idle=True,
                )
            except Exception as exc:
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(worker_fn, i) for i in range(6)] + [pool.submit(stop_fn, i) for i in range(4)]
            for f in futs:
                f.result(timeout=15)

        self.assertEqual(errors, [])
        reloaded = self.store.get_objective(obj["objective_id"])
        self.assertIsNotNone(reloaded)
        self.assertNotEqual(reloaded["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)


if __name__ == "__main__":
    unittest.main()
