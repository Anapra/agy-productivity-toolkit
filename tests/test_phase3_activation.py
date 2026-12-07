"""Regression tests for Phase 3 minimal supervisor activation, contract lifecycle, and Stop latency."""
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
        os.makedirs(self.ws, exist_ok=True)
        os.makedirs(self.other_ws, exist_ok=True)
        os.makedirs(self.cli_home, exist_ok=True)
        os.makedirs(self.sup_dir, exist_ok=True)

        self._env_patch = patch.dict(
            os.environ,
            {
                "AGY_CLI_HOME": self.cli_home,
                "AGY_SUPERVISOR_STATE_DIR": self.sup_dir,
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


if __name__ == "__main__":
    unittest.main()
