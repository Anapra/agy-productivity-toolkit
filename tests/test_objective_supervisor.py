import tests._isolation  # noqa: F401  (flat unittest discovery)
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


def _mp_record_redirect(ws: str, auth_dir: str, obj_id: str, sess_id: str, guidance: str) -> None:
    store = ObservationStore(ws, auth_state_dir=auth_dir)
    store.record_redirect(obj_id, sess_id, guidance)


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
        self._orig_sup_dir = os.environ.get("AGY_SUPERVISOR_STATE_DIR")
        self._orig_tel_path = os.environ.get("AGENT_TELEMETRY_PATH")
        os.environ["AGY_SUPERVISOR_STATE_DIR"] = str(self.auth_dir)
        os.environ["AGENT_TELEMETRY_PATH"] = str(self.tmp / "hooks.jsonl")

    def tearDown(self):
        if self._orig_sup_dir is None:
            os.environ.pop("AGY_SUPERVISOR_STATE_DIR", None)
        else:
            os.environ["AGY_SUPERVISOR_STATE_DIR"] = self._orig_sup_dir
        if self._orig_tel_path is None:
            os.environ.pop("AGENT_TELEMETRY_PATH", None)
        else:
            os.environ["AGENT_TELEMETRY_PATH"] = self._orig_tel_path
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
        self.assertTrue(hook_out.get("reason"))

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
        env["AGY_SUPERVISOR_STATE_DIR"] = str(self.auth_dir)
        env["AGENT_TELEMETRY_PATH"] = str(self.tmp / "hooks.jsonl")
        env["AGY_STOP_SYNC_ADVISORY"] = "1"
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

        # 1st call -> Redirect (decision: continue + reason)
        out1 = _call_stop()
        self.assertEqual(out1.get("decision"), "continue")
        self.assertTrue(out1.get("reason"))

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
        # Direct writes to .agy/supervisor/observations.jsonl, redirect_state.json & external redirect_file denied
        ext_redirect = str(ObservationStore(str(self.ws_a)).redirect_file)
        for target in (
            str(self.ws_a / ".agy" / "supervisor" / "observations.jsonl"),
            str(self.ws_a / ".agy" / "supervisor" / "redirect_state.json"),
            ext_redirect,
        ):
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

    def test_16_redirect_state_durability_permissions_and_corrupt_fail_closed(self):
        import stat
        store = ObservationStore(str(self.ws_a))
        store.append(self._obs(1, "failed"))
        store.record_redirect("obj-dur", "s-dur", "pivot")
        self.assertEqual(stat.S_IMODE(store.obs_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(store.redirect_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(store.auth_dir.stat().st_mode), 0o700)

        # Corrupt JSON must NOT reset redirect_count to 0; must fail closed (PAUSE / {})
        store.redirect_file.write_text("{corrupt json", encoding="utf-8")
        dec = evaluate_objective_progress(
            [self._obs(1, "failed"), self._obs(2, "failed")],
            {"objective_id": "obj-dur", "max_redirects": 3},
            workspace=str(self.ws_a),
            session_id="s-dur",
            store=store,
        )
        self.assertEqual(dec.state, SupervisorState.PAUSE)
        self.assertEqual(to_stop_hook_response(dec), {})

    def test_17_live_antigravity_transcript_correlation_and_path_validation(self):
        from agy_toolkit.universal_stop_miner import extract_trusted_evidence_from_transcript

        cli_home = self.tmp / "agy_cli_home"
        cli_home.mkdir()
        real_tp = cli_home / "transcript.jsonl"
        real_tp.write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}]}) + "\n"
            + json.dumps({"type": "GENERIC", "content": "Command exited with code 0."}) + "\n",
            encoding="utf-8",
        )
        ev = extract_trusted_evidence_from_transcript(str(real_tp), allowed_root=str(cli_home))
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["tool_name"], "run_command")
        self.assertEqual(ev[0]["command"], "pytest -q")
        self.assertEqual(ev[0]["exit_code"], 0)
        self.assertTrue(ev[0]["trusted_host_verified"])

        # Forged flat transcript row must NOT produce trusted evidence
        forged_tp = cli_home / "forged.jsonl"
        forged_tp.write_text(json.dumps({"tool_name": "run_command", "command": "pytest -q", "exit_code": 0}) + "\n", encoding="utf-8")
        self.assertEqual(extract_trusted_evidence_from_transcript(str(forged_tp), allowed_root=str(cli_home)), [])

        # Transcript outside allowed_root must be rejected
        outside_tp = self.tmp / "outside_transcript.jsonl"
        outside_tp.write_text(real_tp.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(extract_trusted_evidence_from_transcript(str(outside_tp), allowed_root=str(cli_home)), [])

    def test_18_incremental_transcript_checkpoint_no_rescan(self):
        from agy_toolkit.universal_stop_miner import extract_trusted_evidence_from_transcript

        cli_home = self.tmp / "agy_cli_inc"
        cli_home.mkdir()
        tp = cli_home / "inc.jsonl"
        cp = self.auth_dir / "cp.json"
        tp.write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}]}) + "\n"
            + json.dumps({"type": "GENERIC", "content": "Command exited with code 1."}) + "\n",
            encoding="utf-8",
        )
        s1 = {}
        ev1 = extract_trusted_evidence_from_transcript(str(tp), allowed_root=str(cli_home), checkpoint_path=str(cp), stats_out=s1)
        self.assertEqual(s1["records_read"], 2)
        self.assertEqual(len(ev1), 1)
        self.assertEqual(ev1[0]["exit_code"], 1)

        # Second call with unchanged transcript -> 0 records read
        s2 = {}
        ev2 = extract_trusted_evidence_from_transcript(str(tp), allowed_root=str(cli_home), checkpoint_path=str(cp), stats_out=s2)
        self.assertEqual(s2["records_read"], 0)
        self.assertEqual(len(ev2), 1)

        # Append 2 new records -> only 2 new records read
        with tp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}]}) + "\n")
            fh.write(json.dumps({"type": "GENERIC", "content": "Command exited with code 0."}) + "\n")
        s3 = {}
        ev3 = extract_trusted_evidence_from_transcript(str(tp), allowed_root=str(cli_home), checkpoint_path=str(cp), stats_out=s3)
        self.assertEqual(s3["records_read"], 2)
        self.assertEqual(len(ev3), 2)
        self.assertEqual(ev3[1]["exit_code"], 0)

    def test_19_multiprocessing_redirect_counter_no_lost_updates(self):
        import multiprocessing

        ctx = multiprocessing.get_context("spawn")
        procs = []
        n_procs = 6
        for i in range(n_procs):
            p = ctx.Process(
                target=_mp_record_redirect,
                args=(str(self.ws_a), str(self.auth_dir), "obj-mp", "s-mp", f"g-{i}"),
            )
            procs.append(p)
            p.start()
        for p in procs:
            p.join(timeout=10)
            self.assertEqual(p.exitcode, 0)

        store = ObservationStore(str(self.ws_a), auth_state_dir=str(self.auth_dir))
        self.assertEqual(store.get_redirect_state("obj-mp", "s-mp")["redirect_count"], n_procs)

    def test_20_running_incomplete_unknown_and_recovery_transitions(self):
        contract = {"objective_id": "obj-trans", "max_redirects": 3}
        f1 = self._obs(1, "failed")
        f2 = self._obs(2, "failed")
        run_obs = self._obs(3, "running")
        inc_obs = self._obs(3, "incomplete")
        unk_obs = self._obs(3, "unknown")
        rec_obs = self._obs(3, "recovered")

        self.assertEqual(evaluate_objective_progress([f1, run_obs], contract, workspace=str(self.ws_a), session_id="s-t1").state, SupervisorState.CONTINUE)
        self.assertEqual(evaluate_objective_progress([f1, f2, run_obs], contract, workspace=str(self.ws_a), session_id="s-t2").state, SupervisorState.CONTINUE)
        self.assertEqual(evaluate_objective_progress([f1, f2, inc_obs], contract, workspace=str(self.ws_a), session_id="s-t3").state, SupervisorState.REDIRECT)
        self.assertEqual(evaluate_objective_progress([f1, f2, unk_obs], contract, workspace=str(self.ws_a), session_id="s-t4").state, SupervisorState.REDIRECT)
        self.assertEqual(evaluate_objective_progress([f1, f2, rec_obs], contract, workspace=str(self.ws_a), session_id="s-t5").state, SupervisorState.CONTINUE)

    def test_21_stop_hook_component_fault_isolation(self):
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from agy_toolkit import universal_stop_miner

        c_path = self.tmp / "c21.json"
        c_path.write_text(json.dumps({
            "objective_id": "obj-21",
            "permitted_targets": [str(self.ws_a)],
            "max_redirects": 2,
        }), encoding="utf-8")
        store = ObservationStore(str(self.ws_a), auth_state_dir=str(self.auth_dir))
        store.append(self._obs(1, "failed", objective_id="obj-21", session_id="s-21"))
        store.append(self._obs(2, "failed", objective_id="obj-21", session_id="s-21"))

        payload_str = json.dumps({"cwd": str(self.ws_a), "conversationId": "s-21"})
        orig_contract = os.environ.get("AGY_OBJECTIVE_CONTRACT")
        os.environ["AGY_OBJECTIVE_CONTRACT"] = str(c_path)
        try:
            # 1. Miner & advisor fail -> supervisor still runs and returns Redirect
            with patch.object(universal_stop_miner, "run_stop_mine_with_stats", side_effect=RuntimeError("miner boom")), \
                 patch("sys.stdin", io.StringIO(payload_str)), \
                 patch.object(universal_stop_miner, "emit_hook_event"):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    universal_stop_miner.main()
                out1 = json.loads(buf.getvalue().strip())
                self.assertEqual(out1.get("decision"), "stop")

            # 2. Supervisor fails -> miner still runs, Stop falls back to {"decision": "stop"}
            with patch.object(universal_stop_miner, "run_stop_mine_with_stats", return_value=(0, {"workspace": str(self.ws_a), "staged_count": 1})) as m_mine, \
                 patch("agy_toolkit.objective_supervisor.evaluate_outcome", side_effect=RuntimeError("sup boom")), \
                 patch("sys.stdin", io.StringIO(payload_str)), \
                 patch.object(universal_stop_miner, "emit_hook_event"):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    universal_stop_miner.main()
                out2 = json.loads(buf.getvalue().strip())
                self.assertEqual(out2, {"decision": "stop"})
                m_mine.assert_called_once()
        finally:
            if orig_contract is None:
                os.environ.pop("AGY_OBJECTIVE_CONTRACT", None)
            else:
                os.environ["AGY_OBJECTIVE_CONTRACT"] = orig_contract


if __name__ == "__main__":
    unittest.main()
