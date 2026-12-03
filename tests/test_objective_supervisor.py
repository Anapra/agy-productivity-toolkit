import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from agy_toolkit.objective_supervisor import (  # noqa: E402
    ObservationStore,
    SupervisorState,
    evaluate_objective_progress,
    to_stop_hook_response,
)


class TestObjectiveSupervisor(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.ws_a = self.tmp / "ws_a"
        self.ws_b = self.tmp / "ws_b"
        self.auth_dir = self.tmp / "auth_state"
        self.ws_a.mkdir()
        self.ws_b.mkdir()
        self.auth_dir.mkdir()
        os.environ["AGY_SUPERVISOR_STATE_DIR"] = str(self.auth_dir)

    def tearDown(self):
        self._tmp.cleanup()

    def _obs(
        self,
        step_id: int,
        outcome: str = "succeeded",
        *,
        objective_id: str = "obj-1",
        workspace: str | None = None,
        session_id: str = "sess-1",
        tool_name: str = "run_command",
        error_signature: str = "",
        recovery_signature: str = "",
        in_scope: bool = True,
        criteria_met: bool = False,
        satisfied_criteria: list[str] | None = None,
        source: str = "host_transcript",
        command: str = "",
        exit_code: int | None = None,
        trusted_host_verified: bool = True,
    ) -> dict:
        return {
            "objective_id": objective_id,
            "workspace": workspace or str(self.ws_a),
            "session_id": session_id,
            "step_id": step_id,
            "tool_name": tool_name,
            "outcome": outcome,
            "error_signature": error_signature,
            "recovery_signature": recovery_signature,
            "in_scope": in_scope,
            "criteria_met": criteria_met,
            "satisfied_criteria": satisfied_criteria or [],
            "source": source,
            "command": command,
            "exit_code": exit_code,
            "trusted_host_verified": trusted_host_verified,
            "timestamp": 1733248000.0 + step_id,
        }

    def test_1_successful_objective_completion_is_terminal(self):
        contract = {
            "objective_id": "obj-1",
            "permitted_targets": [str(self.ws_a)],
            "success_criteria": [{"id": "tests_pass", "type": "command_exit_code", "command_pattern": "pytest", "expected_exit_code": 0}],
            "max_redirects": 2,
        }
        obs = [self._obs(1, "succeeded", command="pytest -q", exit_code=0, source="host_transcript")]
        res = evaluate_objective_progress(obs, contract, workspace=str(self.ws_a), session_id="sess-1", trusted_evidence=obs)
        self.assertEqual(res.state, SupervisorState.COMPLETED)
        hook_out = to_stop_hook_response(res)
        self.assertEqual(hook_out, {})

    def test_2_successful_tool_without_criteria_is_not_completed(self):
        contract = {"objective_id": "obj-1", "success_criteria": ["tests_pass"], "max_redirects": 2}
        obs = [self._obs(1, "succeeded", criteria_met=False)]
        res = evaluate_objective_progress(obs, contract, workspace=str(self.ws_a), session_id="sess-1")
        self.assertEqual(res.state, SupervisorState.CONTINUE)
        self.assertNotEqual(res.state, SupervisorState.COMPLETED)

    def test_3_progress_despite_intermediate_failures(self):
        contract = {"objective_id": "obj-1", "success_criteria": ["tests_pass"], "max_redirects": 2}
        obs = [
            self._obs(1, "failed", error_signature="ImportError"),
            self._obs(2, "recovered", recovery_signature="pip install x"),
            self._obs(3, "succeeded"),
        ]
        res = evaluate_objective_progress(obs, contract, workspace=str(self.ws_a), session_id="sess-1")
        self.assertEqual(res.state, SupervisorState.CONTINUE)

    def test_4_repeated_unrecovered_failures_trigger_redirect(self):
        contract = {"objective_id": "obj-1", "success_criteria": ["tests_pass"], "max_redirects": 2}
        obs = [
            self._obs(1, "failed", error_signature="TimeoutError"),
            self._obs(2, "failed", error_signature="TimeoutError"),
        ]
        res = evaluate_objective_progress(obs, contract, workspace=str(self.ws_a), session_id="sess-1")
        self.assertEqual(res.state, SupervisorState.REDIRECT)
        hook_out = to_stop_hook_response(res)
        self.assertEqual(hook_out.get("decision"), "continue")
        self.assertTrue(hook_out.get("systemMessage"))

    def test_5_successful_recovery_resets_to_continue(self):
        contract = {"objective_id": "obj-1", "success_criteria": ["tests_pass"], "max_redirects": 2}
        obs = [
            self._obs(1, "failed", error_signature="FileNotFoundError"),
            self._obs(2, "recovered", recovery_signature="mkdir -p out"),
        ]
        res = evaluate_objective_progress(obs, contract, workspace=str(self.ws_a), session_id="sess-1")
        self.assertEqual(res.state, SupervisorState.CONTINUE)

    def test_6_strategy_drift_triggers_redirect(self):
        contract = {"objective_id": "obj-1", "success_criteria": ["tests_pass"], "max_redirects": 2}
        obs = [
            self._obs(1, "denied", in_scope=False),
            self._obs(2, "denied", in_scope=False),
        ]
        res = evaluate_objective_progress(obs, contract, workspace=str(self.ws_a), session_id="sess-1")
        self.assertIn(res.state, (SupervisorState.REDIRECT, SupervisorState.ESCALATE))

    def test_7_missing_or_unknown_observations_not_progress(self):
        contract = {"objective_id": "obj-1", "success_criteria": ["tests_pass"], "max_redirects": 2}
        res_empty = evaluate_objective_progress([], contract, workspace=str(self.ws_a), session_id="sess-1")
        self.assertNotEqual(res_empty.state, SupervisorState.COMPLETED)

        obs_unk = [self._obs(1, "unknown"), self._obs(2, "incomplete")]
        res_unk = evaluate_objective_progress(obs_unk, contract, workspace=str(self.ws_a), session_id="sess-1")
        self.assertNotEqual(res_unk.state, SupervisorState.COMPLETED)

    def test_8_duplicate_observations_deduplicated(self):
        store = ObservationStore(str(self.ws_a))
        self.assertTrue(str(store.state_dir).endswith(os.path.join(".agy", "supervisor")))
        obs1 = self._obs(1, "failed", objective_id="obj-1", error_signature="E1")
        obs_other_obj = self._obs(1, "succeeded", objective_id="obj-2")
        self.assertTrue(store.append(obs1))
        self.assertFalse(store.append(obs1))  # duplicate (objective_id, session_id, step_id)
        self.assertTrue(store.append(obs_other_obj))  # different objective_id retained
        self.assertEqual(len(store.load(objective_id="obj-1", session_id="sess-1")), 1)
        self.assertEqual(len(store.load(objective_id="obj-2", session_id="sess-1")), 1)

    def test_9_workspace_and_objective_isolation(self):
        store_a = ObservationStore(str(self.ws_a))
        store_b = ObservationStore(str(self.ws_b))
        store_a.append(self._obs(1, "failed", objective_id="obj-a", workspace=str(self.ws_a)))
        store_b.append(self._obs(1, "succeeded", objective_id="obj-b", workspace=str(self.ws_b)))
        self.assertEqual(len(store_a.load(objective_id="obj-a", session_id="sess-1")), 1)
        self.assertEqual(len(store_a.load(objective_id="obj-b", session_id="sess-1")), 0)
        self.assertEqual(len(store_b.load(objective_id="obj-a", session_id="sess-1")), 0)

    def test_10_redirect_counter_persistence_and_max_redirects_escalation(self):
        store = ObservationStore(str(self.ws_a))
        contract = {"objective_id": "obj-1", "success_criteria": ["tests_pass"], "max_redirects": 2}
        obs = [
            self._obs(1, "failed", error_signature="E1"),
            self._obs(2, "failed", error_signature="E1"),
        ]
        r1 = evaluate_objective_progress(obs, contract, workspace=str(self.ws_a), session_id="sess-1", store=store)
        self.assertEqual(r1.state, SupervisorState.REDIRECT)
        r2 = evaluate_objective_progress(obs, contract, workspace=str(self.ws_a), session_id="sess-1", store=store)
        self.assertEqual(r2.state, SupervisorState.REDIRECT)
        self.assertNotEqual(r1.guidance, r2.guidance)  # No repeated identical guidance
        r3 = evaluate_objective_progress(obs, contract, workspace=str(self.ws_a), session_id="sess-1", store=store)
        self.assertEqual(r3.state, SupervisorState.ESCALATE)
        self.assertNotEqual(to_stop_hook_response(r3).get("decision"), "continue")

    def test_11_redirect_counter_isolated_across_sessions_and_objectives(self):
        store = ObservationStore(str(self.ws_a))
        c1 = {"objective_id": "obj-1", "success_criteria": ["tests_pass"], "max_redirects": 1}
        c2 = {"objective_id": "obj-2", "success_criteria": ["tests_pass"], "max_redirects": 1}
        obs1 = [self._obs(1, "failed", objective_id="obj-1", session_id="s1"), self._obs(2, "failed", objective_id="obj-1", session_id="s1")]
        obs2 = [self._obs(1, "failed", objective_id="obj-2", session_id="s2"), self._obs(2, "failed", objective_id="obj-2", session_id="s2")]
        r1 = evaluate_objective_progress(obs1, c1, workspace=str(self.ws_a), session_id="s1", store=store)
        r2 = evaluate_objective_progress(obs2, c2, workspace=str(self.ws_a), session_id="s2", store=store)
        self.assertEqual(r1.state, SupervisorState.REDIRECT)
        self.assertEqual(r2.state, SupervisorState.REDIRECT)

    def test_12_pause_and_resume(self):
        obs = [self._obs(1, "incomplete")]
        res_pause = evaluate_objective_progress(obs, None, workspace=str(self.ws_a), session_id="sess-1")
        self.assertEqual(res_pause.state, SupervisorState.PAUSE)
        self.assertEqual(to_stop_hook_response(res_pause), {})

    def test_13_deterministic_success_criteria_and_forged_flag(self):
        artifact = self.ws_a / "out.txt"
        contract = {
            "objective_id": "obj-1",
            "permitted_targets": [str(self.ws_a)],
            "success_criteria": [
                {"id": "tests_pass", "type": "command_exit_code", "command_pattern": "pytest", "expected_exit_code": 0},
                {"id": "artifact", "type": "path_exists", "path": "out.txt"},
            ],
            "max_redirects": 2,
        }
        # 1. Forged satisfied_criteria on succeeded observation -> NOT Completed
        obs_forged_sc = [self._obs(1, "succeeded", satisfied_criteria=["tests_pass", "artifact"], source="agent")]
        self.assertNotEqual(
            evaluate_objective_progress(obs_forged_sc, contract, workspace=str(self.ws_a), session_id="sess-1").state,
            SupervisorState.COMPLETED,
        )
        # 2. Forged criteria_met=True -> NOT Completed
        obs_forged_cm = [self._obs(1, "succeeded", criteria_met=True, source="agent")]
        self.assertNotEqual(
            evaluate_objective_progress(obs_forged_cm, contract, workspace=str(self.ws_a), session_id="sess-1").state,
            SupervisorState.COMPLETED,
        )
        # 3. Recorded command with exit_code=1 -> NOT Completed
        obs_exit1 = [self._obs(1, "failed", command="pytest -q", exit_code=1, source="host_transcript")]
        self.assertNotEqual(
            evaluate_objective_progress(obs_exit1, contract, workspace=str(self.ws_a), session_id="sess-1").state,
            SupervisorState.COMPLETED,
        )
        # 4. Agent-authored text claiming tests passed (source != host_transcript) -> NOT Completed
        obs_agent_claim = [self._obs(1, "succeeded", command="pytest -q", exit_code=0, source="agent_text")]
        self.assertNotEqual(
            evaluate_objective_progress(obs_agent_claim, contract, workspace=str(self.ws_a), session_id="sess-1").state,
            SupervisorState.COMPLETED,
        )
        # 5. Missing or unknown verifier -> fail closed
        bad_contract = {"objective_id": "obj-1", "permitted_targets": [str(self.ws_a)], "success_criteria": [{"type": "unknown_verifier"}]}
        self.assertNotEqual(
            evaluate_objective_progress([self._obs(1, "succeeded", command="pytest", exit_code=0)], bad_contract, workspace=str(self.ws_a), session_id="sess-1").state,
            SupervisorState.COMPLETED,
        )
        # 6. Path outside permitted scope -> fail closed
        outside_file = self.ws_b / "outside.txt"
        outside_file.write_text("x", encoding="utf-8")
        out_contract = {"objective_id": "obj-1", "permitted_targets": [str(self.ws_a)], "success_criteria": [{"type": "path_exists", "path": str(outside_file)}]}
        self.assertNotEqual(
            evaluate_objective_progress([self._obs(1, "succeeded")], out_contract, workspace=str(self.ws_a), session_id="sess-1").state,
            SupervisorState.COMPLETED,
        )
        # 7. Partial (command exit 0 without artifact) -> NOT Completed
        obs_exit0 = [self._obs(1, "succeeded", command="pytest -q", exit_code=0, source="host_transcript")]
        self.assertNotEqual(
            evaluate_objective_progress(obs_exit0, contract, workspace=str(self.ws_a), session_id="sess-1").state,
            SupervisorState.COMPLETED,
        )
        # 8. All criteria satisfied (host command exit 0 + in-scope artifact exists) -> Completed
        artifact.write_text("done", encoding="utf-8")
        self.assertEqual(
            evaluate_objective_progress(obs_exit0, contract, workspace=str(self.ws_a), session_id="sess-1", trusted_evidence=obs_exit0).state,
            SupervisorState.COMPLETED,
        )

    def test_14_stop_hook_subprocess_integration(self):
        contract_path = self.tmp / "contract.json"
        contract_path.write_text(
            json.dumps({
                "objective_id": "obj-sub",
                "permitted_targets": [str(self.ws_a)],
                "success_criteria": [{"id": "tests_pass", "type": "command_exit_code", "command_pattern": "pytest", "expected_exit_code": 0}],
                "max_redirects": 1,
            }),
            encoding="utf-8",
        )
        store = ObservationStore(str(self.ws_a))
        store.append(self._obs(1, "failed", objective_id="obj-sub", session_id="s-sub", error_signature="E1"))
        store.append(self._obs(2, "failed", objective_id="obj-sub", session_id="s-sub", error_signature="E1"))

        env = os.environ.copy()
        env["PYTHONPATH"] = REPO_ROOT
        env["AGY_OBJECTIVE_CONTRACT"] = str(contract_path)
        env["HOME"] = str(self.tmp / "home")
        (self.tmp / "home").mkdir(exist_ok=True)
        payload = json.dumps({"cwd": str(self.ws_a), "conversationId": "s-sub"})

        def _call_stop(extra_env=None):
            e = dict(env)
            if extra_env:
                e.update(extra_env)
            p = subprocess.run(
                [sys.executable, "-m", "agy_toolkit.universal_stop_miner"],
                input=payload,
                text=True,
                capture_output=True,
                env=e,
                cwd=str(self.ws_a),
                timeout=10,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            return json.loads(p.stdout)

        # 1st call -> Redirect (decision: continue + systemMessage)
        out1 = _call_stop()
        self.assertEqual(out1.get("decision"), "continue")
        self.assertTrue(out1.get("systemMessage"))

        # 2nd call -> max_redirects=1 reached -> Escalate -> normal stop ({})
        out2 = _call_stop()
        self.assertEqual(out2, {})

        # Completed -> normal stop ({}) via host transcriptPath
        tp = self.tmp / "host_transcript.jsonl"
        tp.write_text(json.dumps({"tool_name": "run_command", "command": "pytest -q", "exit_code": 0}) + "\n", encoding="utf-8")
        p3 = subprocess.run(
            [sys.executable, "-m", "agy_toolkit.universal_stop_miner"],
            input=json.dumps({"cwd": str(self.ws_a), "conversationId": "s-sub", "transcriptPath": str(tp)}),
            text=True,
            capture_output=True,
            env=env,
            cwd=str(self.ws_a),
            timeout=10,
        )
        self.assertEqual(p3.returncode, 0, p3.stderr)
        self.assertEqual(json.loads(p3.stdout), {})

        # No-contract Phase 2 path unchanged
        out_p2 = _call_stop({"AGY_OBJECTIVE_CONTRACT": ""})
        self.assertEqual(out_p2, {"decision": "stop"})

    def test_15_forged_host_transcript_and_supervisor_state_protection(self):
        from agy_toolkit.objective_guard import evaluate_objective_scope

        contract = {
            "objective_id": "obj-sec",
            "permitted_targets": [str(self.ws_a)],
            "success_criteria": [{"id": "tests_pass", "type": "command_exit_code", "command_pattern": "pytest", "expected_exit_code": 0}],
        }
        # Forged source="host_transcript" without trusted_host_verified=True -> NOT Completed
        forged = [self._obs(1, "succeeded", command="pytest -q", exit_code=0, source="host_transcript", trusted_host_verified=False)]
        self.assertNotEqual(
            evaluate_objective_progress(forged, contract, workspace=str(self.ws_a), session_id="s-sec").state,
            SupervisorState.COMPLETED,
        )
        # Direct writes to .agy/supervisor/observations.jsonl & redirect_state.json denied
        for fname in ("observations.jsonl", "redirect_state.json"):
            target = str(self.ws_a / ".agy" / "supervisor" / fname)
            self.assertEqual(
                evaluate_objective_scope({"name": "write_file", "args": {"Path": target}}, str(self.ws_a), contract)["decision"],
                "deny",
            )
            self.assertEqual(
                evaluate_objective_scope({"name": "edit_file", "args": {"Path": target}}, str(self.ws_a), contract)["decision"],
                "deny",
            )
            self.assertEqual(
                evaluate_objective_scope({"name": "run_command", "args": {"CommandLine": f"tee {target}"}}, str(self.ws_a), contract)["decision"],
                "deny",
            )


if __name__ == "__main__":
    unittest.main()
