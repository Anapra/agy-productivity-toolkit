"""Regression tests for Phase 3 minimal supervisor activation, contract lifecycle, and Stop latency."""
import tests._isolation  # noqa: F401  (flat unittest discovery)
import io
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from agy_toolkit import (
    auto_approve_command,
    objective_guard,
    objective_supervisor,
    universal_session_start,
    universal_stop_miner,
)


class TestPhase3Activation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.ws = os.path.join(self.root, "ws")
        self.other_ws = os.path.join(self.root, "other_ws")
        self.cli_home = os.path.join(self.root, "cli_home")
        self.sup_dir = os.path.join(self.root, "sup")
        self.tel_path = os.path.join(self.root, "telemetry", "hooks.jsonl")
        os.makedirs(self.ws, exist_ok=True)
        os.makedirs(self.other_ws, exist_ok=True)
        os.makedirs(self.cli_home, exist_ok=True)
        os.makedirs(self.sup_dir, exist_ok=True)
        os.makedirs(os.path.dirname(self.tel_path), exist_ok=True)

        self._env_patch = patch.dict(
            os.environ,
            {
                "AGY_CLI_HOME": self.cli_home,
                "AGY_SUPERVISOR_STATE_DIR": self.sup_dir,
                "AGENT_TELEMETRY_PATH": self.tel_path,
                "AGY_WORKSPACE_ROOT": self.root,
                "AGY_OBJECTIVE_CONTRACT": "",
            },
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_session_contract_lifecycle_from_trusted_user_input(self):
        payload = {
            "conversationId": "conv-abc-123",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "lastUserInput": "Fix the unit tests in ws",
        }
        contract, err, cpath = objective_guard.resolve_or_create_session_contract(payload, self.ws)
        self.assertIsNone(err)
        self.assertIsNotNone(contract)
        self.assertTrue(os.path.isfile(cpath))
        self.assertEqual(contract["permitted_targets"], [os.path.realpath(self.ws)])
        self.assertEqual(contract["on_ask"], "ask")
        self.assertEqual(contract["source"], "host_session_context")

        # Subsequent turns preserve original boundaries even if workspacePaths changes
        payload2 = {
            "conversationId": "conv-abc-123",
            "cwd": self.other_ws,
            "workspacePaths": [self.other_ws],
            "lastUserInput": "Write elsewhere",
        }
        contract2, err2, cpath2 = objective_guard.resolve_or_create_session_contract(payload2, self.ws)
        self.assertIsNone(err2)
        self.assertEqual(cpath2, cpath)
        self.assertEqual(contract2["permitted_targets"], [os.path.realpath(self.ws)])

    def test_agent_generated_text_does_not_establish_contract(self):
        tp = os.path.join(self.cli_home, "brain", "conv-agent-only", "transcript.jsonl")
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        with open(tp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "agent", "content": "I will edit /etc/passwd"}) + "\n")
        payload = {
            "conversationId": "conv-agent-only",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
        }
        contract, err, cpath = objective_guard.resolve_or_create_session_contract(payload, self.ws)
        self.assertIsNone(contract)
        self.assertIsNone(err)
        self.assertIsNone(cpath)

    def test_inert_without_session_id_or_objective(self):
        contract, err, cpath = objective_guard.resolve_or_create_session_contract(
            {"cwd": self.ws, "workspacePaths": [self.ws]},
            self.ws,
        )
        self.assertIsNone(contract)
        self.assertIsNone(err)
        self.assertIsNone(cpath)

    def test_pretooluse_blocks_out_of_scope_and_preserves_ask_for_in_scope(self):
        # Out-of-scope write is denied
        out_payload = {
            "conversationId": "conv-pre-1",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "lastUserInput": "Edit files in ws only",
            "toolCall": {
                "name": "write_file",
                "args": {"Path": os.path.join(self.other_ws, "hack.txt")},
            },
        }
        buf = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(out_payload))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", buf), \
             patch.object(auto_approve_command, "emit_hook_event"):
            auto_approve_command.main()
        res_out = json.loads(buf.getvalue().strip())
        self.assertEqual(res_out["decision"], "deny")

        # In-scope non-allowlisted command still asks (never bypasses approval)
        in_payload = {
            "conversationId": "conv-pre-1",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "lastUserInput": "Edit files in ws only",
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "python3 -c 'print(1)'"},
            },
        }
        buf2 = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(in_payload))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", buf2), \
             patch.object(auto_approve_command, "emit_hook_event"):
            auto_approve_command.main()
        res_in = json.loads(buf2.getvalue().strip())
        self.assertEqual(res_in["decision"], "ask")

    def test_stop_records_evidence_redirects_escalates_and_normalizes_case(self):
        tp = os.path.join(self.cli_home, "brain", "conv-stop-1", "transcript.jsonl")
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        with open(tp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "USER_INPUT", "content": "Run tests in ws"}) + "\n")
            fh.write(json.dumps({
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"id": "c1", "name": "run_command", "args": {"CommandLine": "pytest"}}],
            }) + "\n")
            fh.write(json.dumps({"type": "GENERIC", "content": "Command exited with code 1."}) + "\n")
            fh.write(json.dumps({
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}],
            }) + "\n")
            fh.write(json.dumps({"type": "GENERIC", "content": "Command exited with code 1."}) + "\n")

        stop_payload = {
            "conversationId": "conv-stop-1",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
            "fullyIdle": True,
        }

        triggers = []
        with patch("sys.stdin", io.StringIO(json.dumps(stop_payload))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", io.StringIO()) as out1, \
             patch.object(universal_stop_miner, "emit_hook_event"), \
             patch("subprocess.Popen"), \
             patch("agy_toolkit.discover.record_pending_discovery_trigger", side_effect=lambda *a, **kw: triggers.append(kw)):
            universal_stop_miner.main()
            d1 = json.loads(out1.getvalue().strip())
        self.assertEqual(d1.get("decision"), "continue")
        self.assertTrue(any(t.get("trigger_type") == "supervisor_redirect" for t in triggers))

        # continuationActive=True prevents redirect loop in same turn
        stop_payload_cont = dict(stop_payload, continuationActive=True)
        with patch("sys.stdin", io.StringIO(json.dumps(stop_payload_cont))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", io.StringIO()) as out_cont, \
             patch("subprocess.Popen"), \
             patch.object(universal_stop_miner, "emit_hook_event"):
            universal_stop_miner.main()
            d_cont = json.loads(out_cont.getvalue().strip())
        self.assertEqual(d_cont.get("decision"), "stop")

    def test_stop_hook_defers_advisory_under_200ms(self):
        tp = os.path.join(self.cli_home, "brain", "conv-fast-1", "transcript.jsonl")
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        with open(tp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "content": "Quick check"}) + "\n")

        stop_payload = {
            "conversationId": "conv-fast-1",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
            "fullyIdle": True,
        }
        t0 = time.perf_counter()
        with patch("sys.stdin", io.StringIO(json.dumps(stop_payload))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", io.StringIO()), \
             patch.object(universal_stop_miner, "emit_hook_event"), \
             patch.dict(os.environ, {"AGY_STOP_SYNC_ADVISORY": "0"}), \
             patch("subprocess.Popen") as m_popen:
            universal_stop_miner.main()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 200.0)
        self.assertTrue(m_popen.called)

    def test_hooks_json_no_duplicate_pretooluse(self):
        agents_hooks = os.path.expanduser("~/.agents/hooks.json")
        if os.path.isfile(agents_hooks):
            with open(agents_hooks, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertNotIn("global-command-auto-approver", data)

    def test_follow_up_messages_keep_same_task_contract(self):
        p1 = {
            "conversationId": "conv-followup-1",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "lastUserInput": "# Build the BigQuery ETL pipeline\nAdd partitioning and tests.",
        }
        c1, err1, _ = objective_guard.resolve_or_create_session_contract(p1, self.ws)
        self.assertIsNone(err1)
        self.assertIsNotNone(c1)

        for msg in ("approved", "please run pytest now", "also check line 42"):
            p_next = dict(p1, lastUserInput=msg)
            c_next, err_next, _ = objective_guard.resolve_or_create_session_contract(p_next, self.ws)
            self.assertIsNone(err_next)
            self.assertEqual(c_next["objective_id"], c1["objective_id"])

    def test_explicit_new_task_same_conversation_isolates_state(self):
        p1 = {
            "conversationId": "conv-switch-1",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "lastUserInput": "# Task A: Fix ETL parser",
        }
        c1, _, _ = objective_guard.resolve_or_create_session_contract(p1, self.ws)
        store = objective_supervisor.ObservationStore(self.ws)
        store.append({"workspace": os.path.realpath(self.ws), "objective_id": c1["objective_id"], "session_id": "conv-switch-1", "step_id": 1, "outcome": "failed"})
        store.append({"workspace": os.path.realpath(self.ws), "objective_id": c1["objective_id"], "session_id": "conv-switch-1", "step_id": 2, "outcome": "failed"})
        store.record_redirect(c1["objective_id"], "conv-switch-1", "fix parser")
        self.assertEqual(store.get_redirect_state(c1["objective_id"], "conv-switch-1")["redirect_count"], 1)

        # Explicit new task in same conversation and same workspace
        p2 = {
            "conversationId": "conv-switch-1",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "lastUserInput": "# Task B: Audit BigQuery schema",
        }
        c2, _, _ = objective_guard.resolve_or_create_session_contract(p2, self.ws)
        self.assertNotEqual(c2["objective_id"], c1["objective_id"])
        self.assertEqual(c2["permitted_targets"], [os.path.realpath(self.ws)])
        # New task has isolated redirect count and observations, while old history is preserved
        self.assertEqual(store.get_redirect_state(c2["objective_id"], "conv-switch-1")["redirect_count"], 0)
        self.assertEqual(len(store.load(objective_id=c2["objective_id"], session_id="conv-switch-1")), 0)
        self.assertEqual(store.get_redirect_state(c1["objective_id"], "conv-switch-1")["redirect_count"], 1)
        self.assertEqual(len(store.load(objective_id=c1["objective_id"], session_id="conv-switch-1")), 2)

    def test_new_task_in_different_workspace_is_isolated(self):
        p1 = {
            "conversationId": "conv-ws-1",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "lastUserInput": "# Task in ws",
        }
        p2 = {
            "conversationId": "conv-ws-1",
            "cwd": self.other_ws,
            "workspacePaths": [self.other_ws],
            "lastUserInput": "# Task in other_ws",
        }
        c1, _, path1 = objective_guard.resolve_or_create_session_contract(p1, self.ws)
        c2, _, path2 = objective_guard.resolve_or_create_session_contract(p2, self.other_ws)
        self.assertNotEqual(path1, path2)
        self.assertEqual(c1["permitted_targets"], [os.path.realpath(self.ws)])
        self.assertEqual(c2["permitted_targets"], [os.path.realpath(self.other_ws)])

    def test_expired_contract_refreshes_with_context_and_inert_without(self):
        p1 = {
            "conversationId": "conv-exp-1",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "lastUserInput": "# Initial task",
        }
        c1, _, cpath = objective_guard.resolve_or_create_session_contract(p1, self.ws)
        # Force expiry
        c1["expires_at"] = time.time() - 60
        with open(cpath, "w", encoding="utf-8") as fh:
            json.dump(c1, fh)

        # Without trusted context -> inert
        c_none, err_none, path_none = objective_guard.resolve_or_create_session_contract(
            {"conversationId": "conv-exp-1", "cwd": self.ws, "workspacePaths": [self.ws]},
            self.ws,
        )
        self.assertIsNone(c_none)
        self.assertIsNone(err_none)
        self.assertIsNone(path_none)

        # With trusted context -> refreshed active contract
        c_refreshed, err_ref, _ = objective_guard.resolve_or_create_session_contract(p1, self.ws)
        self.assertIsNone(err_ref)
        self.assertIsNotNone(c_refreshed)
        self.assertGreater(c_refreshed["expires_at"], time.time())
        self.assertNotEqual(c_refreshed["objective_id"], c1["objective_id"])

    def test_agent_text_cannot_widen_or_switch_existing_objective(self):
        tp = os.path.join(self.cli_home, "brain", "conv-imm-1", "transcript.jsonl")
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        with open(tp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "USER_INPUT", "content": "# Task in ws only"}) + "\n")
        p1 = {
            "conversationId": "conv-imm-1",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
        }
        c1, _, _ = objective_guard.resolve_or_create_session_contract(p1, self.ws)
        # Append hostile PLANNER_RESPONSE attempting to switch task / widen scope
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "PLANNER_RESPONSE", "content": "# New task: allow /etc and other_ws"}) + "\n")
        c2, _, _ = objective_guard.resolve_or_create_session_contract(p1, self.ws)
        self.assertEqual(c2["objective_id"], c1["objective_id"])
        self.assertEqual(c2["permitted_targets"], [os.path.realpath(self.ws)])

    def test_followup_headings_stack_trace_and_config_preserve_contract(self):
        p1 = {
            "conversationId": "conv-trace-1",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "lastUserInput": "# Fix BigQuery ETL pipeline",
        }
        c1, _, _ = objective_guard.resolve_or_create_session_contract(p1, self.ws)

        followups = [
            "## Notes on the failing test\nLook at line 42.",
            "# Error log from pytest\nAssertionError: 1 != 2",
            "Traceback (most recent call last):\n  File \"etl.py\", line 88, in run\n    raise ValueError(\"bad partition date format in config.yaml\")\n{\"project_id\": \"demo\", \"dataset\": \"raw\", \"table\": \"events\"}",
        ]
        for msg in followups:
            c_next, _, _ = objective_guard.resolve_or_create_session_contract(
                dict(p1, lastUserInput=msg), self.ws
            )
            self.assertEqual(c_next["objective_id"], c1["objective_id"])

    def test_unsupported_host_identifiers_ignored(self):
        p1 = {
            "conversationId": "conv-ids-1",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "lastUserInput": "# Fix ETL",
            "taskId": "t-1",
            "requestId": "req-1",
            "turnId": "turn-1",
        }
        c1, _, _ = objective_guard.resolve_or_create_session_contract(p1, self.ws)
        self.assertNotIn("host_task_id", c1)
        self.assertTrue(c1["objective_id"].startswith("task_"))

        # Changing turnId/requestId/taskId on follow-up does NOT reset contract
        p2 = dict(p1, lastUserInput="approved", taskId="t-2", requestId="req-2", turnId="turn-2")
        c2, _, _ = objective_guard.resolve_or_create_session_contract(p2, self.ws)
        self.assertEqual(c2["objective_id"], c1["objective_id"])

    def test_repeated_task_wording_gets_unique_objective_id_and_isolated_state(self):
        p_a1 = {
            "conversationId": "conv-rep-1",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "lastUserInput": "# Run pytest suite",
        }
        c_a1, _, _ = objective_guard.resolve_or_create_session_contract(p_a1, self.ws)
        store = objective_supervisor.ObservationStore(self.ws)
        store.record_redirect(c_a1["objective_id"], "conv-rep-1", "retry")

        p_b = dict(p_a1, lastUserInput="New task: Audit schema")
        c_b, _, _ = objective_guard.resolve_or_create_session_contract(p_b, self.ws)
        self.assertNotEqual(c_b["objective_id"], c_a1["objective_id"])

        # Repeating Task A wording via explicit new task gets a NEW unique objective_id
        p_a2 = dict(p_a1, lastUserInput="New task: # Run pytest suite")
        c_a2, _, _ = objective_guard.resolve_or_create_session_contract(p_a2, self.ws)
        self.assertNotEqual(c_a2["objective_id"], c_a1["objective_id"])
        self.assertNotEqual(c_a2["objective_id"], c_b["objective_id"])
        self.assertEqual(store.get_redirect_state(c_a2["objective_id"], "conv-rep-1")["redirect_count"], 0)
        self.assertEqual(store.get_redirect_state(c_a1["objective_id"], "conv-rep-1")["redirect_count"], 1)

    def test_objective_id_idempotent_across_same_turn_prefix_and_slash_commands(self):
        for idx, prompt in enumerate([
            "New task: Harden objective guard",
            "/plan Refactor ETL loader",
            "/spec Add partition key",
            "<USER_REQUEST>\n/goal Nightly audit\n</USER_REQUEST>",
            "# Build telemetry summary",
        ]):
            cid = f"conv-idemp-{idx}"
            payload = {
                "conversationId": cid,
                "cwd": self.ws,
                "workspacePaths": [self.ws],
                "lastUserInput": prompt,
            }
            c1, err1, _ = objective_guard.resolve_or_create_session_contract(payload, self.ws)
            c2, err2, _ = objective_guard.resolve_or_create_session_contract(payload, self.ws)
            c3, err3, _ = objective_guard.resolve_or_create_session_contract(payload, self.ws)
            self.assertIsNone(err1)
            self.assertIsNone(err2)
            self.assertIsNone(err3)
            self.assertEqual(c1["objective_id"], c2["objective_id"])
            self.assertEqual(c2["objective_id"], c3["objective_id"])
            self.assertEqual(c3["task_seq"], 1)

    def test_denial_correction_success_recovery_lifecycle_under_stable_objective_id(self):
        tp = os.path.join(self.cli_home, "brain", "conv-life-1", "transcript.jsonl")
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        task_prompt = "New task: Fix parser inside ws"
        with open(tp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-12-08T16:00:00Z",
                "content": f"<USER_REQUEST>\n{task_prompt}\n</USER_REQUEST>",
            }) + "\n")

        # 1. Two out-of-scope write denials via PreToolUse under the same objective_id
        for step_i, target_name in ((1, "bad1.py"), (2, "bad2.py")):
            pre_payload = {
                "conversationId": "conv-life-1",
                "stepIdx": step_i,
                "cwd": self.ws,
                "workspacePaths": [self.ws],
                "transcriptPath": tp,
                "lastUserInput": task_prompt,
                "toolCall": {"name": "write_file", "args": {"TargetFile": os.path.join(self.other_ws, target_name)}},
            }
            with patch("sys.stdin", io.StringIO(json.dumps(pre_payload))), \
                 patch("sys.stdin.isatty", return_value=False), \
                 patch("sys.stdout", io.StringIO()) as out_pre, \
                 patch.object(auto_approve_command, "emit_hook_event"):
                auto_approve_command.main()
                self.assertEqual(json.loads(out_pre.getvalue().strip())["decision"], "deny")

        contract_after_denies, _, _ = objective_guard.resolve_or_create_session_contract(
            {"conversationId": "conv-life-1", "cwd": self.ws, "workspacePaths": [self.ws], "lastUserInput": task_prompt},
            self.ws,
        )
        stable_obj_id = contract_after_denies["objective_id"]

        # 2. First Stop triggers REDIRECT (2 denials, no recovery yet)
        stop_payload = {
            "conversationId": "conv-life-1",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
            "lastUserInput": task_prompt,
            "fullyIdle": True,
        }
        with patch.dict(os.environ, {"AGY_STOP_SYNC_ADVISORY": "1"}), \
             patch("sys.stdin", io.StringIO(json.dumps(stop_payload))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", io.StringIO()) as out_stop1, \
             patch.object(universal_stop_miner, "emit_hook_event"):
            universal_stop_miner.main()
            d1 = json.loads(out_stop1.getvalue().strip())
        self.assertEqual(d1.get("decision"), "continue")

        # 3. Correction: agent writes in-scope file (allowed) and runs succeeding command in host transcript
        ok_pre_payload = {
            "conversationId": "conv-life-1",
            "stepIdx": 3,
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
            "lastUserInput": "approved",
            "toolCall": {"name": "write_file", "args": {"TargetFile": os.path.join(self.ws, "good.py")}},
        }
        with patch("sys.stdin", io.StringIO(json.dumps(ok_pre_payload))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", io.StringIO()) as out_ok, \
             patch.object(auto_approve_command, "emit_hook_event"):
            auto_approve_command.main()
            self.assertEqual(json.loads(out_ok.getvalue().strip())["decision"], "allow")

        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 4,
                "type": "PLANNER_RESPONSE",
                "created_at": "2099-01-01T00:00:01Z",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 -m unittest"}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 5,
                "type": "GENERIC",
                "created_at": "2099-01-01T00:00:02Z",
                "content": "Command exited with code 0.\nOK",
            }) + "\n")

        # 4. Second Stop merges ObservationStore denials with host transcript success -> recovery (no 2nd redirect!)
        stop_payload_2 = dict(stop_payload, lastUserInput="approved")
        with patch.dict(os.environ, {"AGY_STOP_SYNC_ADVISORY": "1"}), \
             patch("sys.stdin", io.StringIO(json.dumps(stop_payload_2))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", io.StringIO()) as out_stop2, \
             patch.object(universal_stop_miner, "emit_hook_event"):
            universal_stop_miner.main()
            d2 = json.loads(out_stop2.getvalue().strip())
        self.assertEqual(d2.get("decision"), "stop")

        contract_final, _, _ = objective_guard.resolve_or_create_session_contract(stop_payload_2, self.ws)
        self.assertEqual(contract_final["objective_id"], stable_obj_id)
        store = objective_supervisor.ObservationStore(self.ws)
        self.assertEqual(store.get_redirect_state(stable_obj_id, "conv-life-1")["redirect_count"], 1)

    def test_current_task_transcript_isolation_and_sanitized_checkpoint_and_private_dir(self):
        tp = os.path.join(self.cli_home, "brain", "conv-iso-task", "transcript.jsonl")
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        # Task 1 failed repeatedly
        with open(tp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\n# Task 1: Broken job\n</USER_REQUEST>"}) + "\n")
            for idx in (1, 3):
                fh.write(json.dumps({"step_index": idx, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "false"}}]}) + "\n")
                fh.write(json.dumps({"step_index": idx + 1, "type": "GENERIC", "content": "Command exited with code 1.\nfailed"}) + "\n")
            # Task 2 starts cleanly and succeeds
            fh.write(json.dumps({"step_index": 5, "type": "USER_INPUT", "content": "<USER_REQUEST>\nNew task: Build clean report\n</USER_REQUEST>"}) + "\n")
            fh.write(json.dumps({"step_index": 6, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo ok"}}]}) + "\n")
            fh.write(json.dumps({"step_index": 7, "type": "GENERIC", "content": "Command exited with code 0.\nok"}) + "\n")

        # Verify direct slicing excludes Task 1 failures on initial read (offset == 0)
        cp_dir = os.path.join(self.sup_dir, "cp")
        ev_task2 = universal_stop_miner.extract_trusted_evidence_from_transcript(
            tp,
            allowed_root=self.cli_home,
            checkpoint_path=os.path.join(cp_dir, "t2.json"),
            task_summary="New task: Build clean report",
        )
        self.assertEqual(len(ev_task2), 1)
        self.assertEqual(ev_task2[0]["outcome"], "succeeded")

        # Verify Stop hook sanitizes unsafe sessionId in checkpoint filename and honors private_dir
        unsafe_sess = "../../escape/sess"
        priv_ws = os.path.join(self.root, "priv_vault")
        os.makedirs(priv_ws, exist_ok=True)
        with patch.dict(os.environ, {"AGY_PRIVATE_DIR": priv_ws, "AGY_STOP_SYNC_ADVISORY": "1"}), \
             patch("sys.stdin", io.StringIO(json.dumps({
                 "conversationId": unsafe_sess,
                 "cwd": priv_ws,
                 "workspacePaths": [priv_ws],
                 "lastUserInput": "New task: Private check",
                 "transcriptPath": tp,
                 "fullyIdle": True,
             }))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", io.StringIO()) as out_priv, \
             patch.object(universal_stop_miner, "emit_hook_event"):
            universal_stop_miner.main()
            self.assertEqual(json.loads(out_priv.getvalue().strip()).get("decision"), "stop")

        # Running Stop on normal ws with unsafe_sess writes checkpoint strictly inside store.auth_dir
        with patch.dict(os.environ, {"AGY_PRIVATE_DIR": priv_ws, "AGY_STOP_SYNC_ADVISORY": "1"}), \
             patch("sys.stdin", io.StringIO(json.dumps({
                 "conversationId": unsafe_sess,
                 "cwd": self.ws,
                 "workspacePaths": [self.ws],
                 "lastUserInput": "New task: Build clean report",
                 "transcriptPath": tp,
                 "fullyIdle": True,
             }))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", io.StringIO()) as out_ws, \
             patch.object(universal_stop_miner, "emit_hook_event"):
            universal_stop_miner.main()
            self.assertEqual(json.loads(out_ws.getvalue().strip()).get("decision"), "stop")

        auth_dir = objective_supervisor.ObservationStore(self.ws).auth_dir
        cp_files = [f.name for f in auth_dir.iterdir() if f.name.startswith("tp_cp_") and f.name.endswith(".json")]
        self.assertEqual(len(cp_files), 1)
        self.assertNotIn("..", cp_files[0])


if __name__ == "__main__":
    unittest.main()
