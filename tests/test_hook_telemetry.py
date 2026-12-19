#!/usr/bin/env python3
"""
Stage 2 Deterministic Verification Suite for Hook Telemetry & Latency Reporter.
Compatible with both `python3 -m unittest` and `pytest`.
"""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG_DIR = os.path.join(REPO_ROOT, "agy_toolkit")
SCRIPTS_DIR = PKG_DIR
os.environ.setdefault("AGY_WORKSPACE_ROOT", "/workspace-root")
os.environ.setdefault("AGY_PRIVATE_DIR", "/workspace-root/private-workspace")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from agy_toolkit import hook_latency_report  # noqa: E402
from agy_toolkit import hook_telemetry  # noqa: E402
from agy_toolkit import universal_session_start  # noqa: E402


class TestHookTelemetryAndReporter(unittest.TestCase):
    def test_1_whitelist_and_zero_pii_enforcement(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = os.path.join(tmp, "hooks.jsonl")
            hook_telemetry.emit_hook_event(
                "PreToolUse",
                {
                    "workspace": "/workspace-root/private-workspace",
                    "duration_ms": 1.23,
                    "ok": True,
                    "tool_name": "run_command",
                    "decision": "force_ask",
                    "rule_id": "deny_secret_path",
                    # Disallowed PII/secret fields that must be stripped
                    "raw": "sk-secret-value-12345",
                    "command": "cat .env",
                    "matchedRule": "secret matched rule",
                    "transcriptPath": "/workspace-root/private-workspace/secret.jsonl",
                },
                telemetry_path=tpath,
            )
            with open(tpath, "r", encoding="utf-8") as f:
                rec = json.loads(f.read().strip())

            self.assertEqual(rec["hook"], "PreToolUse")
            self.assertEqual(rec["workspace"], "private-workspace")
            self.assertEqual(rec["decision"], "force_ask")
            self.assertEqual(rec["rule_id"], "deny_secret_path")
            for forbidden in ("raw", "command", "matchedRule", "transcriptPath"):
                self.assertNotIn(forbidden, rec)
            serialized = json.dumps(rec)
            self.assertNotIn("/workspace-root/private-workspace", serialized)
            self.assertNotIn("sk-secret", serialized)
            self.assertNotIn("cat .env", serialized)

    def test_2_permissions_and_atomic_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = os.path.join(tmp, "hooks.jsonl")
            # Emit first record (small max_bytes triggers rotation on second emit)
            hook_telemetry.emit_hook_event(
                "Stop",
                {"workspace": tmp, "duration_ms": 2.5, "ok": True, "candidates_staged": 1},
                telemetry_path=tpath,
                max_bytes=80,
            )
            mode = stat.S_IMODE(os.stat(tpath).st_mode)
            self.assertEqual(mode, 0o600)

            hook_telemetry.emit_hook_event(
                "Stop",
                {"workspace": tmp, "duration_ms": 3.5, "ok": True, "candidates_staged": 2},
                telemetry_path=tpath,
                max_bytes=80,
            )
            rotated = f"{tpath}.1"
            self.assertTrue(os.path.exists(rotated))
            self.assertEqual(stat.S_IMODE(os.stat(tpath).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(rotated).st_mode), 0o600)
            with open(rotated, "r", encoding="utf-8") as f1:
                self.assertEqual(json.loads(f1.read().strip())["candidates_staged"], 1)
            with open(tpath, "r", encoding="utf-8") as f2:
                self.assertEqual(json.loads(f2.read().strip())["candidates_staged"], 2)

    def test_3_fail_safe_unwritable_telemetry_path(self):
        env = os.environ.copy()
        env["AGENT_TELEMETRY_PATH"] = "/dev/null/unwritable/hooks.jsonl"
        env["AGY_STOP_SYNC_ADVISORY"] = "1"

        with tempfile.TemporaryDirectory() as ws:
            env["AGY_SUPERVISOR_STATE_DIR"] = os.path.join(ws, "sup_state")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)
            tp = os.path.join(ws, "transcript.jsonl")
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>"}) + "\n")

            cases = [
                (os.path.join(PKG_DIR, "auto_approve_command.py"), json.dumps({"cwd": ws, "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}), "decision", "allow"),
                (os.path.join(PKG_DIR, "universal_session_start.py"), json.dumps({"cwd": ws, "workspacePaths": [ws]}), "injectSteps", None),
                (os.path.join(PKG_DIR, "universal_stop_miner.py"), json.dumps({"conversationId": "c-failsafe", "transcriptPath": tp, "cwd": ws}), "decision", "stop"),
            ]
            for script, payload, expected_key, expected_val in cases:
                res = subprocess.run([sys.executable, script], input=payload, capture_output=True, text=True, cwd=ws, env=env)
                self.assertEqual(res.returncode, 0, f"{script} failed: {res.stderr}")
                out = json.loads(res.stdout.strip())
                self.assertIn(expected_key, out)
                if expected_val is not None:
                    self.assertEqual(out[expected_key], expected_val)

    def test_4_end_to_end_hook_spans(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = os.path.join(tmp, "hooks.jsonl")
            ws = os.path.join(tmp, "workspace-alpha")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)

            tp = os.path.join(ws, "transcript.jsonl")
            steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "content": "Leaked sk-SecretToken1234567890 here"},
                {"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\nnever print that again, remember this\n</USER_REQUEST>"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "content": "Okay"},
                {"step_index": 3, "type": "USER_INPUT", "content": "<USER_REQUEST>\nUse api key sk-AnotherSecret1234567890 and remember this\n</USER_REQUEST>"},
            ]
            with open(tp, "w", encoding="utf-8") as f:
                for s in steps:
                    f.write(json.dumps(s) + "\n")

            env = os.environ.copy()
            env["AGENT_TELEMETRY_PATH"] = tpath
            env["AGY_SUPERVISOR_STATE_DIR"] = os.path.join(tmp, "sup_state")
            env["AGY_STOP_SYNC_ADVISORY"] = "1"

            # 1. PreToolUse
            res1 = subprocess.run(
                [sys.executable, os.path.join(PKG_DIR, "auto_approve_command.py")],
                input=json.dumps({"cwd": ws, "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}),
                capture_output=True, text=True, cwd=ws, env=env,
            )
            self.assertEqual(res1.returncode, 0)

            # 2. SessionStart
            res2 = subprocess.run(
                [sys.executable, os.path.join(PKG_DIR, "universal_session_start.py")],
                input=json.dumps({"cwd": ws, "workspacePaths": [ws]}),
                capture_output=True, text=True, cwd=ws, env=env,
            )
            self.assertEqual(res2.returncode, 0)

            # 3. Stop
            res3 = subprocess.run(
                [sys.executable, os.path.join(PKG_DIR, "universal_stop_miner.py")],
                input=json.dumps({"conversationId": "conv-e2e-span", "transcriptPath": tp, "cwd": ws}),
                capture_output=True, text=True, cwd=ws, env=env,
            )
            self.assertEqual(res3.returncode, 0)

            events = hook_latency_report.load_events(tpath)
            self.assertEqual([e["hook"] for e in events], ["PreToolUse", "SessionStart", "Stop"])

            pre, start, stop = events
            self.assertEqual(pre["decision"], "allow")
            self.assertEqual(pre["rule_id"], "allow_git_readonly")
            self.assertEqual(pre["tool_name"], "run_command")

            for k in ("miner_ms", "git_ms", "personal_briefing_ms", "staging_read_ms", "pending_count", "quarantined_pending_count", "timed_out"):
                self.assertIn(k, start)

            self.assertEqual(stop["transcript_lines_read"], 4)
            self.assertEqual(stop["new_steps_delta"], 4)
            self.assertEqual(stop["candidates_staged"], 1)
            self.assertEqual(stop["secret_rejected_count"], 1)
            self.assertEqual(stop["excerpt_redacted_count"], 1)

    def test_5_session_start_timeout_visibility(self):
        with tempfile.TemporaryDirectory() as ws:
            os.makedirs(os.path.join(ws, ".git"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)
            with mock.patch.object(universal_session_start, "trigger_incremental_mining", return_value=(1.0, False)), \
                 mock.patch.object(universal_session_start.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd="git", timeout=3)):
                _, telemetry = universal_session_start.build_briefing_with_telemetry(ws)
                self.assertTrue(telemetry["git_timed_out"])
                self.assertTrue(telemetry["timed_out"])

    def test_6_reporter_math_and_budget_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = os.path.join(tmp, "hooks.jsonl")
            records = []
            # 20 PreToolUse events: 1..19ms + one 20ms => P50=10ms, P95=19ms (<25 PASS), max=20ms
            # 15 allow, 3 ask, 2 force_ask => friction_ratio = 5/20 = 0.25
            for i in range(1, 21):
                dec = "allow" if i <= 15 else ("ask" if i <= 18 else "force_ask")
                records.append({
                    "ts": "2026-11-24T20:00:00Z",
                    "hook": "PreToolUse",
                    "workspace": "workspace-alpha",
                    "duration_ms": float(i),
                    "ok": True,
                    "tool_name": "run_command",
                    "decision": dec,
                    "rule_id": "allow_git_readonly" if dec == "allow" else "default_ask",
                })
            # 2 SessionStart events: 100ms, 350ms => P95=350ms (>=300 BREACH)
            records.append({
                "ts": "2026-11-24T20:00:01Z", "hook": "SessionStart", "workspace": "workspace-root",
                "duration_ms": 100.0, "ok": True, "miner_ms": 40.0, "git_ms": 20.0,
                "personal_briefing_ms": 0.0, "staging_read_ms": 5.0, "pending_count": 1,
                "quarantined_pending_count": 2, "timed_out": False,
            })
            records.append({
                "ts": "2026-11-24T20:00:02Z", "hook": "SessionStart", "workspace": "private-workspace",
                "duration_ms": 350.0, "ok": True, "miner_ms": 120.0, "git_ms": 30.0,
                "personal_briefing_ms": 180.0, "staging_read_ms": 10.0, "pending_count": 0,
                "quarantined_pending_count": 0, "timed_out": True,
            })
            # 2 Stop events: 10ms, 50ms => P95=50ms (<200 PASS)
            records.append({
                "ts": "2026-11-24T20:00:03Z", "hook": "Stop", "workspace": "workspace-alpha",
                "duration_ms": 10.0, "ok": True, "transcript_lines_read": 10,
                "new_steps_delta": 4, "candidates_staged": 1, "secret_rejected_count": 0,
                "excerpt_redacted_count": 0,
            })
            records.append({
                "ts": "2026-11-24T20:00:04Z", "hook": "Stop", "workspace": "workspace-alpha",
                "duration_ms": 50.0, "ok": True, "transcript_lines_read": 25,
                "new_steps_delta": 6, "candidates_staged": 2, "secret_rejected_count": 1,
                "excerpt_redacted_count": 1,
            })
            with open(tpath, "w", encoding="utf-8") as f:
                for r in records:
                    f.write(json.dumps(r) + "\n")

            res = subprocess.run(
                [sys.executable, os.path.join(PKG_DIR, "hook_latency_report.py"), "--path", tpath, "--json"],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0)
            rep = json.loads(res.stdout)
            self.assertEqual(rep["overall_status"], "BREACH")

            pre = rep["hooks"]["PreToolUse"]
            self.assertEqual(pre["status"], "PASS")
            self.assertEqual(pre["p50_ms"], 10.0)
            self.assertEqual(pre["p95_ms"], 19.0)
            self.assertEqual(pre["max_ms"], 20.0)
            self.assertEqual(pre["decisions"], {"allow": 15, "ask": 3, "force_ask": 2})
            self.assertEqual(pre["friction_ratio"], 0.25)

            ss = rep["hooks"]["SessionStart"]
            self.assertEqual(ss["status"], "BREACH")
            self.assertEqual(ss["p50_ms"], 100.0)
            self.assertEqual(ss["p95_ms"], 350.0)
            self.assertEqual(ss["timeout_count"], 1)
            self.assertEqual(ss["total_pending_seen"], 1)
            self.assertEqual(ss["total_quarantined_seen"], 2)

            st = rep["hooks"]["Stop"]
            self.assertEqual(st["status"], "PASS")
            self.assertEqual(st["p95_ms"], 50.0)
            self.assertEqual(
                st["funnel"],
                {
                    "transcript_lines_read": 35,
                    "new_steps_delta": 10,
                    "candidates_staged": 3,
                    "secret_rejected_count": 1,
                    "excerpt_redacted_count": 1,
                },
            )

    def test_5_stop_whitelist_allows_miner_and_advisor_staged_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            tel = os.path.join(tmp, "hooks.jsonl")
            hook_telemetry.emit_hook_event(
                "Stop",
                {
                    "workspace": tmp,
                    "duration_ms": 12.5,
                    "transcript_lines_read": 4,
                    "new_steps_delta": 2,
                    "miner_candidates_staged": 1,
                    "advisor_candidates_staged": 1,
                    "candidates_staged": 2,
                    "secret_rejected_count": 0,
                    "excerpt_redacted_count": 0,
                },
                telemetry_path=tel,
            )
            with open(tel, "r", encoding="utf-8") as f:
                ev = json.loads(f.readline())
            self.assertEqual(ev["miner_candidates_staged"], 1)
            self.assertEqual(ev["advisor_candidates_staged"], 1)
            self.assertEqual(ev["candidates_staged"], 2)


if __name__ == "__main__":
    unittest.main()
