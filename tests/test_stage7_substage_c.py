"""Stage 7 Substage C tests: Live runtime evidence, PostToolUse & contradiction ingestion."""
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

from agy_toolkit import post_tool_use, universal_stop_miner
from agy_toolkit.contradiction_memory import ContradictionMemory, DisputeStatus, ReproState
from agy_toolkit.evidence_ledger import EvidenceLedger, EvidenceStatus
from agy_toolkit.objective_guard import resolve_or_create_session_contract
from agy_toolkit.outcome_store import CriterionState, ObjectiveLifecycle, OutcomeStore


def _make_git_ws(ws: str) -> None:
    subprocess.run(["git", "-C", ws, "init", "-q"], check=True)
    subprocess.run(["git", "-C", ws, "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", ws, "config", "user.name", "Test User"], check=True)
    Path(ws, "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    subprocess.run(["git", "-C", ws, "add", "app.py"], check=True)
    subprocess.run(["git", "-C", ws, "commit", "-q", "-m", "init"], check=True)


class TestStage7SubstageC(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="agy_stage7c_")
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

    def _seed_contract(self, sess_id: str, prompt: str, criteria: list[dict] | None = None) -> tuple[dict, str]:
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
        self.assertIsNotNone(cpath)
        if criteria is not None:
            from agy_toolkit.miner_core import atomic_write_text

            contract["success_criteria"] = criteria
            contract["criteria_readiness"] = "READY"
            atomic_write_text(str(cpath), json.dumps(contract, indent=2))
        return contract, tp

    def test_10_to_14_native_write_test_verification_and_final_edit_stales(self) -> None:
        _make_git_ws(self.ws)
        contract, tp = self._seed_contract(
            "sess-10",
            "Fix add bug in app.py",
            criteria=[{
                "criterion_id": "crit_pytest",
                "type": "command_exit_code",
                "command_pattern": r"pytest",
                "expected_exit_code": 0,
                "watched_paths": ["app.py"],
            }],
        )
        obj_id = contract["objective_id"]

        # Modify app.py + add correlated test_app.py and emit PostToolUse + host transcript test run
        Path(self.ws, "tests").mkdir(exist_ok=True)
        Path(self.ws, "tests", "test_app.py").write_text(
            "from app import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", self.ws, "add", "tests/test_app.py"], check=True)
        subprocess.run(["git", "-C", self.ws, "commit", "-q", "-m", "add test_app"], check=True)
        Path(self.ws, "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        with patch("sys.stdin", io.StringIO(json.dumps({
            "conversationId": "sess-10",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "stepIdx": 1,
            "toolCall": {"id": "call-edit-1", "name": "edit_file", "args": {"TargetFile": os.path.join(self.ws, "app.py")}},
            "result": "Edited app.py",
        }))), patch("sys.stdin.isatty", return_value=False), patch("sys.stdout", io.StringIO()), \
             patch.object(post_tool_use, "emit_hook_event"):
            post_tool_use.main()

        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "created_at": "2099-01-01T00:00:02Z",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q tests/test_app.py"}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 3,
                "type": "GENERIC",
                "created_at": "2099-01-01T00:00:03Z",
                "content": "Command exited with code 0.\n1 passed in 0.02s",
            }) + "\n")

        # Stop #1 -> change set + verification ingested -> COMPLETED (empty {} response)
        resp1 = self._run_stop({
            "conversationId": "sess-10",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
            "fullyIdle": True,
        })
        store = OutcomeStore(self.ws)
        ledger = EvidenceLedger(store)
        with store._tx(write=False) as conn:
            cs_rows = [dict(r) for r in conn.execute("SELECT capture_completeness, missing_sources_json, changed_files_json FROM change_sets").fetchall()]
        self.assertEqual(resp1.get("decision"), "stop", f"resp1={resp1}, cs_rows={cs_rows}")
        obj = store.get_objective(obj_id)
        self.assertIsNotNone(obj)
        self.assertEqual(obj["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)
        verifs = ledger.list_verifications(obj_id)
        self.assertEqual(len(verifs), 1)
        self.assertEqual(verifs[0]["evidence_status"], EvidenceStatus.VALID.value)
        self.assertTrue(verifs[0]["impl_fingerprint"])

        # Subsequent edit to app.py without re-running pytest MUST stale verification & block completion
        Path(self.ws, "app.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 4,
                "type": "PLANNER_RESPONSE",
                "created_at": "2099-01-01T00:00:04Z",
                "tool_calls": [{"name": "edit_file", "args": {"TargetFile": os.path.join(self.ws, "app.py")}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 5,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2099-01-01T00:00:05Z",
                "content": "Edited app.py",
            }) + "\n")

        resp2 = self._run_stop({
            "conversationId": "sess-10",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
            "fullyIdle": True,
        })
        self.assertEqual(resp2.get("decision"), "continue")
        obj2 = store.get_objective(obj_id)
        self.assertNotEqual(obj2["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)
        verifs2 = ledger.list_verifications(obj_id)
        self.assertEqual(verifs2[0]["evidence_status"], EvidenceStatus.STALE.value)

    def test_14b_edit_after_test_in_same_turn_stales_verification(self) -> None:
        _make_git_ws(self.ws)
        contract, tp = self._seed_contract(
            "sess-14b",
            "Fix bug in app.py",
            criteria=[{
                "criterion_id": "crit_pytest",
                "type": "command_exit_code",
                "command_pattern": r"pytest",
                "expected_exit_code": 0,
                "watched_paths": ["app.py"],
            }],
        )
        obj_id = contract["objective_id"]
        Path(self.ws, "tests").mkdir(exist_ok=True)
        Path(self.ws, "tests", "test_app.py").write_text(
            "from app import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", self.ws, "add", "tests/test_app.py"], check=True)
        subprocess.run(["git", "-C", self.ws, "commit", "-q", "-m", "add test_app"], check=True)
        Path(self.ws, "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
        with open(tp, "a", encoding="utf-8") as fh:
            # Test runs BEFORE the final edit in the same turn!
            fh.write(json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2099-01-01T00:00:01Z",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 2,
                "type": "GENERIC",
                "created_at": "2099-01-01T00:00:02Z",
                "content": "Command exited with code 0.\n1 passed",
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "created_at": "2099-01-01T00:00:03Z",
                "tool_calls": [{"name": "edit_file", "args": {"TargetFile": os.path.join(self.ws, "app.py")}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 4,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2099-01-01T00:00:04Z",
                "content": "Edited app.py",
            }) + "\n")

        resp = self._run_stop({
            "conversationId": "sess-14b",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
            "fullyIdle": True,
        })
        self.assertEqual(resp.get("decision"), "continue")
        ledger = EvidenceLedger(OutcomeStore(self.ws))
        verifs = ledger.list_verifications(obj_id)
        self.assertEqual(verifs[0]["evidence_status"], EvidenceStatus.STALE.value)

    def test_15_incomplete_capture_and_unclassified_post_tool_prevent_certification(self) -> None:
        _make_git_ws(self.ws)
        contract, tp = self._seed_contract(
            "sess-15",
            "Fix add bug",
            criteria=[{
                "criterion_id": "crit_pytest",
                "type": "command_exit_code",
                "command_pattern": r"pytest",
                "expected_exit_code": 0,
            }],
        )
        # Modify app.py WITHOUT recording any native write_file/edit_file event in transcript or PostToolUse
        Path(self.ws, "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        # Also drop a PostToolUse run_command with no exit code -> outcome="unknown"
        post_tool_use.append_post_tool_record(self.ws, "sess-15", {
            "schema_version": 2,
            "source": "post_tool_use",
            "session_id": "sess-15",
            "tool_call_id": "ptu-no-exit",
            "tool_name": "run_command",
            "step_idx": 1,
            "ts": 100.0,
            "tool_status": "ok",
            "command_exit_code": None,
            "outcome": "unknown",
            "command_summary": "pytest",
            "error": "",
            "result_summary": "done",
            "changed_paths": [],
        })
        resp = self._run_stop({
            "conversationId": "sess-15",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
            "fullyIdle": True,
        })
        self.assertEqual(resp.get("decision"), "continue")
        obj = OutcomeStore(self.ws).get_objective(contract["objective_id"])
        self.assertEqual(obj["capture_completeness"], "incomplete")
        self.assertNotEqual(obj["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)

    def test_16_to_21_user_contradiction_reopens_completed_and_survives_restart(self) -> None:
        contract, tp = self._seed_contract(
            "sess-16",
            "Fix tax bug",
            criteria=[{
                "criterion_id": "crit_tests",
                "description": "Tax verification command exits successfully",
                "type": "command_exit_code",
                "command_pattern": r"pytest",
                "expected_exit_code": 0,
                "required_level": 2,
                "watched_paths": ["tax.py"],
            }],
        )
        obj_id = contract["objective_id"]
        Path(self.ws, "tax.py").write_text("def tax_round(x):\n    return round(x, 2)\n", encoding="utf-8")
        Path(self.ws, "tests").mkdir(exist_ok=True)
        Path(self.ws, "tests", "test_tax_smoke.py").write_text(
            "from tax import tax_round\n\ndef test_tax_basic():\n    assert tax_round(1.234) == 1.23\n",
            encoding="utf-8",
        )
        Path(self.ws, "tests", "test_rounding_regression.py").write_text(
            "from tax import tax_round\n\ndef test_tax_half_up():\n    assert tax_round(2.345) == 2.35\n",
            encoding="utf-8",
        )
        with open(tp, "a", encoding="utf-8") as fh:
            # Model prose claiming fixed (must NOT count as contradiction or verification)
            fh.write(json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "content": "The bug still fails if you ask me? No, user confirmed approved and all fixed!",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_tax_smoke.py"}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 2,
                "type": "GENERIC",
                "created_at": "2099-01-01T00:00:02Z",
                "content": "Command exited with code 0.\n1 passed",
            }) + "\n")

        self.assertEqual(self._run_stop({
            "conversationId": "sess-16",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
            "fullyIdle": True,
        }).get("decision"), "stop")
        self.assertEqual(OutcomeStore(self.ws).get_objective(obj_id)["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)

        # User sends a correction WITH reproduction -> must reopen COMPLETED, mark USER_REPRODUCED, dispute prior verif
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 3,
                "type": "USER_INPUT",
                "created_at": "2099-01-01T00:00:03Z",
                "content": "<USER_REQUEST>\nThe bug still fails when rounding 2.345. Steps to reproduce: input: 2.345, expected: 2.35, got: 2.34\n</USER_REQUEST>",
            }) + "\n")

        resp2 = self._run_stop({
            "conversationId": "sess-16",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
            "fullyIdle": True,
        })
        self.assertEqual(resp2.get("decision"), "continue")

        # Simulate process restart with fresh OutcomeStore / ContradictionMemory / EvidenceLedger instances
        store_restarted = OutcomeStore(self.ws)
        cm_restarted = ContradictionMemory(store_restarted)
        ledger_restarted = EvidenceLedger(store_restarted)
        obj_after = store_restarted.get_objective(obj_id)
        self.assertEqual(obj_after["lifecycle_state"], ObjectiveLifecycle.NEEDS_WORK.value)
        ctrs = cm_restarted.list_contradictions(obj_id, unresolved_only=True)
        self.assertEqual(len(ctrs), 1)
        self.assertEqual(ctrs[0]["repro_state"], ReproState.USER_REPRODUCED.value)
        self.assertEqual(ctrs[0]["dispute_status"], DisputeStatus.UNRESOLVED.value)
        verifs_after = ledger_restarted.list_verifications(obj_id)
        self.assertEqual(verifs_after[0]["evidence_status"], EvidenceStatus.DISPUTED.value)

        # Re-running the SAME inadequate method cannot verify completion
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 4,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_tax_smoke.py"}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 5,
                "type": "GENERIC",
                "created_at": "2099-01-01T00:00:05Z",
                "content": "Command exited with code 0.\n1 passed",
            }) + "\n")

        resp3 = self._run_stop({
            "conversationId": "sess-16",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
            "fullyIdle": True,
        })
        self.assertEqual(resp3.get("decision"), "continue")
        # Contradiction remains unresolved!
        self.assertEqual(len(cm_restarted.list_contradictions(obj_id, unresolved_only=True)), 1)

        # Running a materially distinct regression check resolves contradiction and completes cleanly
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 6,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_rounding_regression.py"}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 7,
                "type": "GENERIC",
                "created_at": "2099-01-01T00:00:07Z",
                "content": "Command exited with code 0.\n1 passed",
            }) + "\n")

        resp4 = self._run_stop({
            "conversationId": "sess-16",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
            "fullyIdle": True,
        })
        self.assertEqual(resp4.get("decision"), "stop")
        self.assertEqual(OutcomeStore(self.ws).get_objective(obj_id)["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)
        self.assertEqual(len(ContradictionMemory(OutcomeStore(self.ws)).list_contradictions(obj_id, unresolved_only=True)), 0)
        # Historical disputed verification is preserved alongside the new valid one
        self.assertEqual(len(EvidenceLedger(OutcomeStore(self.ws)).list_verifications(obj_id)), 3)


if __name__ == "__main__":
    unittest.main()
