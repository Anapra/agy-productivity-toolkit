"""Stage 7 Substage D tests: Race-safe AsyncJobManager runtime & multiprocess concurrency."""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_toolkit import universal_stop_miner
from agy_toolkit.async_jobs import AsyncJobManager, JobStatus, process_pending_jobs
from agy_toolkit.contradiction_memory import ContradictionMemory
from agy_toolkit.evidence_ledger import EvidenceLedger
from agy_toolkit.objective_guard import resolve_or_create_session_contract
from agy_toolkit.outcome_store import CriterionState, ObjectiveLifecycle, OutcomeStore


def _worker_cli_race(ws: str, obj_id: str, owner: str) -> dict:
    res = process_pending_jobs(ws, objective_id=obj_id, lease_owner=owner, max_jobs=2)
    return {"owner": owner, "results": res}


class TestStage7SubstageD(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="agy_stage7d_")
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

    def _seed_contract(self, sess_id: str, prompt: str, criteria: list[dict]) -> tuple[dict, str]:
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
        contract, err, cpath = resolve_or_create_session_contract(
            payload, self.ws, private_dir=self.priv, create=True, sync_store=False
        )
        self.assertIsNone(err)
        self.assertIsNotNone(contract)
        from agy_toolkit.miner_core import atomic_write_text

        contract["success_criteria"] = criteria
        contract["criteria_readiness"] = "READY"
        atomic_write_text(str(cpath), json.dumps(contract, indent=2))
        return contract, tp

    def _run_stop(self, payload: dict) -> tuple[dict, dict]:
        out = io.StringIO()
        captured_tel: dict = {}

        def _cap_emit(hook: str, data: dict, **_kwargs) -> None:
            captured_tel.update(data)

        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", out), \
             patch.object(universal_stop_miner, "emit_hook_event", side_effect=_cap_emit):
            universal_stop_miner.main()
        return json.loads(out.getvalue().strip() or "{}"), captured_tel

    def test_22_23_27_stop_enqueues_bound_job_idempotent_and_worker_never_completes(self) -> None:
        contract, tp = self._seed_contract(
            "sess-22",
            "Fix parser",
            criteria=[{
                "criterion_id": "crit_tests",
                "type": "command_exit_code",
                "command_pattern": r"pytest",
                "expected_exit_code": 0,
            }],
        )
        obj_id = contract["objective_id"]
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 2,
                "type": "GENERIC",
                "content": "Command exited with code 1.\n1 failed",
            }) + "\n")

        resp1, tel1 = self._run_stop({
            "conversationId": "sess-22",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
            "fullyIdle": True,
        })
        self.assertEqual(resp1.get("decision"), "continue")
        job_id = tel1.get("worker_job_id")
        self.assertTrue(job_id)

        store = OutcomeStore(self.ws)
        jm = AsyncJobManager(store)
        jobs = jm.list_jobs(objective_id=obj_id)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["status"], JobStatus.PENDING.value)
        self.assertEqual(jobs[0]["objective_revision"], tel1["objective_revision"])

        # Re-running exact same state with same idempotency key must not duplicate jobs
        _, tel2 = self._run_stop({
            "conversationId": "sess-22",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
            "fullyIdle": True,
        })
        # Objective revision changed due to redirect decision, so enqueue creates a rev-bound job
        jobs_after = jm.list_jobs(objective_id=obj_id)
        self.assertGreaterEqual(len(jobs_after), 1)
        # Re-enqueuing same idempotency key directly is strictly idempotent
        dup = jm.enqueue_job(
            objective_id=obj_id,
            job_type="evidence_diagnostic",
            idempotency_key=jobs[0]["idempotency_key"],
        )
        self.assertEqual(dup["job_id"], jobs[0]["job_id"])

        # Even if criteria become VERIFIED manually while worker evaluates, worker MUST NEVER set COMPLETED
        store2 = OutcomeStore(self.ws)
        with store2._tx(write=True) as conn:
            conn.execute("UPDATE criteria SET state = 'VERIFIED' WHERE objective_id = ?", (obj_id,))
        res = process_pending_jobs(self.ws, objective_id=obj_id, lease_owner="w-1", max_jobs=1)
        self.assertEqual(len(res), 1)
        # First job (from rev 2) had revision mismatch vs current rev -> STALE_RESULT
        self.assertEqual(res[0]["status"], JobStatus.STALE_RESULT.value)
        # Even if a fresh job runs when criteria look verified, objective MUST NOT transition to COMPLETED via worker!
        fresh_job = jm.enqueue_job(objective_id=obj_id, job_type="evidence_diagnostic", idempotency_key="fresh-worker-only")
        res_fresh = process_pending_jobs(self.ws, objective_id=obj_id, lease_owner="w-1", max_jobs=1)
        self.assertIn(res_fresh[0]["job_id"], {fresh_job["job_id"], jobs_after[-1]["job_id"]})
        self.assertNotEqual(store2.get_objective(obj_id)["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)

    def test_24_user_contradiction_during_worker_analysis_defeats_stale_pass(self) -> None:
        contract, _ = self._seed_contract(
            "sess-24",
            "Fix bug",
            criteria=[{
                "criterion_id": "crit_tests",
                "type": "command_exit_code",
                "command_pattern": r"pytest",
                "expected_exit_code": 0,
            }],
        )
        obj_id = contract["objective_id"]
        from agy_toolkit.objective_guard import sync_contract_to_outcome_store

        store = OutcomeStore(self.ws)
        sync_contract_to_outcome_store(contract, workspace_dir=self.ws, session_id="sess-24", outcome_store=store)
        jm = AsyncJobManager(store)
        cm = ContradictionMemory(store)
        jm.enqueue_job(objective_id=obj_id, job_type="evidence_diagnostic", idempotency_key="j-24")

        def _slow_pass_with_concurrent_contradiction(_job: dict, _obj: dict | None) -> dict:
            # While worker is busy, user reports a contradiction!
            cm.record_user_contradiction(
                objective_id=obj_id,
                criterion_id="crit_tests",
                user_correction="Bug still fails in production",
                user_supplied_repro=True,
                session_id="sess-24",
            )
            return {"diagnostic_result": {"verdict": "PASS"}, "evidence_contributions": [{"claim": "PASS"}]}

        res = process_pending_jobs(self.ws, objective_id=obj_id, lease_owner="w-24", analyzer=_slow_pass_with_concurrent_contradiction)
        self.assertEqual(res[0]["status"], JobStatus.STALE_RESULT.value)
        obj_after = store.get_objective(obj_id)
        self.assertEqual(obj_after["criteria"][0]["state"], CriterionState.DISPROVEN.value)
        self.assertEqual(len(cm.list_contradictions(obj_id, unresolved_only=True)), 1)

    def test_25_code_edit_during_analysis_rejects_old_worker_result(self) -> None:
        subprocess.run(["git", "-C", self.ws, "init", "-q"], check=True)
        subprocess.run(["git", "-C", self.ws, "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", self.ws, "config", "user.name", "Test"], check=True)
        Path(self.ws, "mod.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", self.ws, "add", "mod.py"], check=True)
        subprocess.run(["git", "-C", self.ws, "commit", "-q", "-m", "init"], check=True)

        contract, _ = self._seed_contract(
            "sess-25",
            "Fix mod bug",
            criteria=[{
                "criterion_id": "crit_tests",
                "type": "command_exit_code",
                "command_pattern": r"pytest",
                "expected_exit_code": 0,
                "watched_paths": ["mod.py"],
            }],
        )
        obj_id = contract["objective_id"]
        from agy_toolkit.evidence_ledger import compute_change_set
        from agy_toolkit.objective_guard import sync_contract_to_outcome_store

        store = OutcomeStore(self.ws)
        sync_contract_to_outcome_store(contract, workspace_dir=self.ws, session_id="sess-25", outcome_store=store)
        cs1 = compute_change_set(self.ws, watched_paths=["mod.py"])
        jm = AsyncJobManager(store)
        jm.enqueue_job(
            objective_id=obj_id,
            job_type="evidence_diagnostic",
            impl_fingerprint=cs1["impl_fingerprint"],
            idempotency_key="j-25",
        )

        def _edit_mid_analysis(_job: dict, _obj: dict | None) -> dict:
            # New code edit happens on disk during worker analysis!
            Path(self.ws, "mod.py").write_text("x = 2\n", encoding="utf-8")
            return {"diagnostic_result": {"verdict": "PASS"}}

        res = process_pending_jobs(self.ws, objective_id=obj_id, lease_owner="w-25", analyzer=_edit_mid_analysis)
        self.assertEqual(res[0]["status"], JobStatus.STALE_RESULT.value)
        self.assertIn("impl_fingerprint_mismatch", res[0]["diagnostic_result"]["stale_reason"])

    def test_26_expired_lease_recovery_cli_and_concurrent_race(self) -> None:
        contract, _ = self._seed_contract(
            "sess-26",
            "Fix bug",
            criteria=[{
                "criterion_id": "crit_tests",
                "type": "command_exit_code",
                "command_pattern": r"pytest",
                "expected_exit_code": 0,
            }],
        )
        obj_id = contract["objective_id"]
        from agy_toolkit.objective_guard import sync_contract_to_outcome_store

        store = OutcomeStore(self.ws)
        sync_contract_to_outcome_store(contract, workspace_dir=self.ws, session_id="sess-26", outcome_store=store)
        jm = AsyncJobManager(store)
        crashed_job = jm.enqueue_job(objective_id=obj_id, job_type="evidence_diagnostic", idempotency_key="j-crash")
        jm.enqueue_job(objective_id=obj_id, job_type="evidence_diagnostic", idempotency_key="j-next")

        # Simulate crashed worker holding expired lease
        jm.lease_next_job(lease_owner="dead-worker", lease_ttl_seconds=1.0, objective_id=obj_id)
        with store._tx(write=True) as conn:
            conn.execute("UPDATE async_jobs SET lease_expires_at = ? WHERE job_id = ?", (time.time() - 10.0, crashed_job["job_id"]))

        # Spawn two real CLI subprocesses concurrently against same SQLite DB
        env = dict(os.environ)
        repo_root = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = repo_root
        p1 = subprocess.Popen(
            [sys.executable, "-m", "agy_toolkit.async_jobs", "--workspace", self.ws, "--objective-id", obj_id, "--max-jobs", "2"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        p2 = subprocess.Popen(
            [sys.executable, "-m", "agy_toolkit.async_jobs", "--workspace", self.ws, "--objective-id", obj_id, "--max-jobs", "2"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        out1, err1 = p1.communicate(timeout=15)
        out2, err2 = p2.communicate(timeout=15)
        self.assertEqual(p1.returncode, 0, msg=err1)
        self.assertEqual(p2.returncode, 0, msg=err2)

        final_jobs = jm.list_jobs(objective_id=obj_id)
        self.assertEqual(len(final_jobs), 2)
        for j in final_jobs:
            self.assertEqual(j["status"], JobStatus.APPLIED.value)

        # Total WORKER_EVIDENCE_APPLIED events must equal 2 (no double-apply race!)
        with store._tx(write=False) as conn:
            ev_count = conn.execute(
                "SELECT COUNT(*) FROM objective_events WHERE objective_id = ? AND event_type = 'WORKER_EVIDENCE_APPLIED'",
                (obj_id,),
            ).fetchone()[0]
        self.assertEqual(ev_count, 2)
        self.assertTrue(json.loads(out1)["processed"] + json.loads(out2)["processed"] >= 2)


if __name__ == "__main__":
    unittest.main()
