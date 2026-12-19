#!/usr/bin/env python3
"""
Phase 2 Verification Suite: Failure-to-Procedure Memory (`agy_toolkit/env_memory.py`).
Covers multi-tool batch pairing, cross-EOF pending state, TDD/probe/runtime exclusion,
>=2 session recurrence + recovery correlation, BypassSandbox negative boundaries,
AGY_PRIVATE_DIR quarantine, pre/post promotion tracking, and read-only replay.
"""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from agy_toolkit import env_memory  # noqa: E402
from agy_toolkit import miner_core  # noqa: E402
from agy_toolkit import promote_candidate  # noqa: E402


def _write_jsonl(path: str, rows: list[dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")


class TestEnvMemory(unittest.TestCase):
    def test_1_multi_tool_batch_and_async_running_pairing(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "root", "ws-a")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            tp = os.path.join(tmp, "t_batch.jsonl")

            # Multi-tool PLANNER_RESPONSE with 9 tool calls: tool_calls[8] corresponds to step 9 (0+9)
            tool_calls = [
                {"name": "run_command", "args": {"CommandLine": json.dumps(f"ls -la /tmp/ok_{idx}")}}
                for idx in range(8)
            ]
            tool_calls.append({"name": "run_command", "args": {"CommandLine": json.dumps("agy usage --json")}})

            steps = [
                {"step_index": 0, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T18:08:09Z", "tool_calls": tool_calls},
            ]
            for idx in range(8):
                steps.append({
                    "step_index": idx + 1,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-12-02T18:08:17Z",
                    "content": "Command exited with code 0.\n\nCommand output:\nok",
                })
            # 9th result step (step_index 9) fails with sandbox read-only on CLI_HOME
            steps.append({
                "step_index": 9,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-02T18:09:02Z",
                "content": (
                    "Command exited with code 1.\n\nThere were sandbox errors.\n"
                    "Failed to start: open /home/user/.gemini/antigravity-cli/installation_id: read-only file system"
                ),
            })
            # Async RUNNING recovery via BypassSandbox=true -> SYSTEM_MESSAGE completion
            steps.append({
                "step_index": 10,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-02T18:09:03Z",
                "tool_calls": [{"name": "run_command", "args": {"BypassSandbox": "true", "CommandLine": json.dumps("agy usage --json")}}],
            })
            steps.append({
                "step_index": 11,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": "2026-12-02T18:09:04Z",
                "content": "Tool is running as a background task with task id: conv-batch/task-11",
            })
            steps.append({
                "step_index": 12,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "created_at": "2026-12-02T18:09:08Z",
                "content": "[Message] sender=conv-batch/task-11 content=Task id \"conv-batch/task-11\" finished with result:\nCommand exited with code 0.\n\n{\"status\":\"SUCCESS\"}",
            })

            _write_jsonl(tp, steps)
            res = env_memory.extract_env_episodes_from_steps(steps, conversation_id="conv-batch")
            self.assertEqual(len(res["episodes"]), 1)
            ep = res["episodes"][0]
            self.assertEqual(ep["failure_class"], "sandbox_hidden_path")
            self.assertEqual(ep["failed_step"], 9)
            self.assertEqual(ep["recovered_step"], 12)
            self.assertTrue(ep["used_bypass_sandbox"])
            self.assertIn("agy usage --json", ep["failed_command"])

    def test_2_cross_eof_pending_correlation_and_recurrence_staging_with_tight_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws = os.path.join(root, "ws-proj")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)

            # Session 1: failure happens before EOF; recovery arrives in second incremental chunk
            s1_chunk1 = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "agy usage --json"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nThere were sandbox errors.\nopen /home/u/.gemini/antigravity-cli/installation_id: read-only file system"},
            ]
            s1_chunk2 = [
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"BypassSandbox": "true", "CommandLine": "agy usage --json"}}]},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n{\"status\":\"SUCCESS\"}"},
            ]

            r1a = env_memory.process_transcript_steps(ws, s1_chunk1, conversation_id="conv-s1", root_dir=root)
            self.assertEqual(r1a["staged_count"], 0)

            r1b = env_memory.process_transcript_steps(ws, s1_chunk2, conversation_id="conv-s1", root_dir=root)
            # Still only 1 distinct session -> must NOT stage yet
            self.assertEqual(r1b["staged_count"], 0)
            self.assertEqual(promote_candidate.load_candidates(os.path.join(ws, ".agents", "staging", "candidates.jsonl")), [])

            # Session 2: same failure + verified BypassSandbox recovery -> >=2 sessions -> stages 1 candidate
            s2_steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "agy usage --json"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nThere were sandbox errors.\nopen /home/u/.gemini/antigravity-cli/installation_id: read-only file system"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"BypassSandbox": "true", "CommandLine": "agy usage --json"}}]},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n{\"status\":\"SUCCESS\"}"},
            ]
            r2 = env_memory.process_transcript_steps(ws, s2_steps, conversation_id="conv-s2", root_dir=root)
            self.assertEqual(r2["staged_count"], 1)

            cands = promote_candidate.load_candidates(os.path.join(ws, ".agents", "staging", "candidates.jsonl"))
            self.assertEqual(len(cands), 1)
            c = cands[0]
            self.assertEqual(c["candidate_type"], "env_procedure")
            self.assertEqual(c["scope"], "workspace")
            self.assertEqual(c["status"], "pending_human_review")
            self.assertIn("trigger_signature", c)
            self.assertIn("precondition", c)
            self.assertIn("procedure", c)
            self.assertIn("verified_recovery", c)
            self.assertIn("negative_boundary", c)
            self.assertIn("provenance", c)
            self.assertEqual(c["pre_promotion_hits"], 2)
            self.assertEqual(c["post_promotion_hits"], 0)
            # Tight BypassSandbox negative boundary
            nb = c["negative_boundary"].lower()
            self.assertIn("bypasssandbox", nb)
            self.assertIn("mutat", nb)
            self.assertIn("secret", nb)
            self.assertIn("private", nb)

            # Re-processing / 3rd session before promotion must NOT duplicate candidate row
            r3 = env_memory.process_transcript_steps(ws, s2_steps, conversation_id="conv-s3", root_dir=root)
            self.assertEqual(r3["staged_count"], 0)
            self.assertEqual(len(promote_candidate.load_candidates(os.path.join(ws, ".agents", "staging", "candidates.jsonl"))), 1)

    def test_3_excludes_tdd_diagnostic_probes_runtime_exceptions_and_unrecovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws = os.path.join(root, "ws-noise")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)

            noise_steps = [
                # Expected TDD unittest failure
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 -B -m unittest discover -s tests"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nRan 44 tests\nFAILED (failures=3, errors=1)\nAssertionError: True is not false"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 -B -m unittest discover -s tests"}}]},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nRan 44 tests\nOK"},
                # Expected diagnostic grep probe exit 1
                {"step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "grep -rn foo /tmp/bar"}}]},
                {"step_index": 5, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nNo output from the command."},
                # Generic runtime exception (ValueError)
                {"step_index": 6, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 app.py"}}]},
                {"step_index": 7, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nTraceback (most recent call last):\nValueError: invalid literal"},
                {"step_index": 8, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 app.py"}}]},
                {"step_index": 9, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nok"},
            ]
            ext = env_memory.extract_env_episodes_from_steps(noise_steps, conversation_id="conv-noise")
            self.assertEqual(ext["episodes"], [])
            self.assertGreaterEqual(ext["filtered_counts"]["tdd_exit"], 1)
            self.assertGreaterEqual(ext["filtered_counts"]["diagnostic_probe"], 1)
            self.assertGreaterEqual(ext["filtered_counts"]["runtime_exception"], 1)

            # Unrecovered missing_python_module across 2 sessions (even followed by `which` / `pip list` probe) must NOT stage
            unrec_steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 -c 'import docx'"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nModuleNotFoundError: No module named 'docx'"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "which python3; pip list | grep docx || true"}}]},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n/usr/bin/python3"},
            ]
            env_memory.process_transcript_steps(ws, unrec_steps, conversation_id="conv-u1", root_dir=root)
            r_u2 = env_memory.process_transcript_steps(ws, unrec_steps, conversation_id="conv-u2", root_dir=root)
            self.assertEqual(r_u2["staged_count"], 0)

    def test_4_promotion_and_post_promotion_hit_tracking(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws = os.path.join(root, "ws-py")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)

            mod_steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 parse_doc.py"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nModuleNotFoundError: No module named 'docx'"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": ".venv/bin/python parse_doc.py"}}]},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nok"},
            ]
            env_memory.process_transcript_steps(ws, mod_steps, conversation_id="conv-p1", root_dir=root)
            r2 = env_memory.process_transcript_steps(ws, mod_steps, conversation_id="conv-p2", root_dir=root)
            self.assertEqual(r2["staged_count"], 1)

            staging = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            items = promote_candidate.load_candidates(staging)
            self.assertTrue(promote_candidate.promote(ws, items, [1], staging))

            promoted_items = promote_candidate.load_candidates(staging)
            self.assertEqual(promoted_items[0]["status"], "promoted")
            self.assertEqual(promoted_items[0]["promoted_rule_id"], "R-001")

            # Subsequent matching failure increments post_promotion_hits, freezing pre_promotion_hits
            env_memory.process_transcript_steps(ws, mod_steps, conversation_id="conv-p3", root_dir=root)
            state = env_memory.load_env_memory_state(ws)
            sig_rec = next(iter(state["signatures"].values()))
            self.assertEqual(sig_rec["pre_promotion_hits"], 2)
            self.assertEqual(sig_rec["post_promotion_hits"], 1)

    def test_5_private_quarantine_and_readonly_replay_excludes_private_and_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws = os.path.join(root, "ws-real")
            priv = os.path.join(root, "personal")
            brain = os.path.join(tmp, "brain")
            db = os.path.join(tmp, "convs.db")
            os.makedirs(ws, exist_ok=True)
            os.makedirs(priv, exist_ok=True)

            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, last_modified_time TEXT)")
            conn.execute("INSERT INTO conversation_summaries VALUES ('c_real_1', ?, '2026-12-02T10:00:00Z')", (json.dumps([f"file://{ws}"]),))
            conn.execute("INSERT INTO conversation_summaries VALUES ('c_real_2', ?, '2026-12-02T11:00:00Z')", (json.dumps([f"file://{ws}"]),))
            conn.execute("INSERT INTO conversation_summaries VALUES ('c_priv_db', ?, '2026-12-02T12:00:00Z')", (json.dumps([f"file://{priv}"]),))
            conn.execute("INSERT INTO conversation_summaries VALUES ('c_priv_empty', '', '2026-12-02T12:05:00Z')")
            conn.execute("INSERT INTO conversation_summaries VALUES ('c_tmp_eval', ?, '2026-12-02T12:10:00Z')", (json.dumps(["file:///tmp/agy_eval_xyz123"]),))
            conn.commit()
            conn.close()

            real_steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "sqlfluff lint query.sql"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 127.\nbash: line 1: sqlfluff: command not found"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "~/.local/bin/sqlfluff lint query.sql"}}]},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nAll Finished!"},
            ]
            priv_steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": f"python3 {priv}/secret_tool.py"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nModuleNotFoundError: No module named 'priv_secret_mod'"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": f"{priv}/.venv/bin/python {priv}/secret_tool.py"}}]},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nok"},
            ]
            for cid, rows in [
                ("c_real_1", real_steps),
                ("c_real_2", real_steps),
                ("c_priv_db", priv_steps),
                ("c_priv_empty", priv_steps),
                ("c_tmp_eval", priv_steps),
            ]:
                _write_jsonl(os.path.join(brain, cid, ".system_generated", "logs", "transcript.jsonl"), rows)

            with mock.patch.object(miner_core, "PERSONAL_DIR", priv):
                rep = env_memory.replay_env_memory(
                    brain_dir=brain,
                    db_path=db,
                    root_dir=root,
                    private_dir=priv,
                )

            self.assertEqual(rep["transcripts_scanned"], 2)
            self.assertEqual(rep["excluded"]["private_dir"], 1)
            self.assertEqual(rep["excluded"]["empty_uri_private"], 1)
            self.assertEqual(rep["excluded"]["synthetic_tmp"], 1)
            self.assertEqual(len(rep["candidate_drafts"]), 1)
            draft = rep["candidate_drafts"][0]
            self.assertIn("sqlfluff", draft["trigger_signature"])
            self.assertNotIn("priv_secret_mod", json.dumps(rep))
            # Replay MUST be strictly read-only (no env_memory_state.json or candidates.jsonl written)
            self.assertFalse(os.path.exists(os.path.join(ws, ".agents", "staging", "env_memory_state.json")))
            self.assertFalse(os.path.exists(os.path.join(ws, ".agents", "staging", "candidates.jsonl")))

    def test_6_rejects_unsafe_recoveries_and_private_paths_in_root_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws = os.path.join(root, "ws-sec")
            priv = os.path.join(root, "personal")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            os.makedirs(priv, exist_ok=True)

            # Policy-weakening recoveries (dangerouslySkipPermissions or mutating settings/hooks.json) MUST be rejected
            unsafe_steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "replace_file_content", "args": {"TargetFile": "~/.gemini/antigravity-cli/settings.json"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Error: open /home/u/.gemini/antigravity-cli/settings.json: read-only file system"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 -c \"d['dangerouslySkipPermissions'] = True\""}}]},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nok"},
                # Unrelated `ls -la` after sandbox_hidden_path failure must NOT match recovery
                {"step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 -m unittest discover"}}]},
                {"step_index": 5, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nThere were sandbox errors.\nopen /home/u/.gemini/antigravity-cli/brain/x: read-only file system"},
                {"step_index": 6, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls -la ~/scripts/*.py"}}]},
                {"step_index": 7, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nok"},
                # Same-tool `list_dir` without BypassSandbox must NOT recommend `list_dir` instead of `list_dir`
                {"step_index": 8, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "list_dir", "args": {"DirectoryPath": "~/.gemini/antigravity-cli"}}]},
                {"step_index": 9, "type": "GENERIC", "status": "DONE", "content": "Error: permission denied /home/u/.gemini/antigravity-cli"},
                {"step_index": 10, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "list_dir", "args": {"DirectoryPath": "/tmp"}}]},
                {"step_index": 11, "type": "GENERIC", "status": "DONE", "content": "ok"},
            ]
            ext_unsafe = env_memory.extract_env_episodes_from_steps(unsafe_steps, conversation_id="conv-unsafe", private_dir=priv)
            self.assertEqual(ext_unsafe["episodes"], [])

            env_memory.process_transcript_steps(ws, unsafe_steps, conversation_id="conv-u1", root_dir=root, private_dir=priv)
            r_unsafe = env_memory.process_transcript_steps(ws, unsafe_steps, conversation_id="conv-u2", root_dir=root, private_dir=priv)
            self.assertEqual(r_unsafe["staged_count"], 0)

            # Root-scoped session touching AGY_PRIVATE_DIR (e.g. ~/personal/exit-letter.pdf) must be rejected
            root_priv_steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 -c \"fitz.open('~/personal/exit-letter.pdf')\""}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nModuleNotFoundError: No module named 'pytesseract'"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "read_file", "args": {"Path": f"{priv}/exit-letter.pdf"}}]},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "ok"},
            ]
            ext_priv = env_memory.extract_env_episodes_from_steps(root_priv_steps, conversation_id="conv-root-priv", private_dir=priv)
            self.assertEqual(ext_priv["failure_events"], [])
            self.assertEqual(ext_priv["episodes"], [])
            self.assertGreaterEqual(ext_priv["filtered_counts"].get("private_rejected", 0), 1)

    def test_7_stripped_env_persists_private_dir_via_agy_toolkit_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = os.path.join(tmp, "home")
            priv_vault = os.path.join(fake_home, "personal-vault")
            ws_work = os.path.join(fake_home, "ws-work")
            cli_home = os.path.join(fake_home, ".gemini", "antigravity-cli")
            brain = os.path.join(cli_home, "brain")
            db = os.path.join(cli_home, "conversation_summaries.db")
            os.makedirs(priv_vault, exist_ok=True)
            os.makedirs(ws_work, exist_ok=True)
            os.makedirs(brain, exist_ok=True)

            with open(os.path.join(cli_home, "agy_toolkit.json"), "w", encoding="utf-8") as f:
                json.dump({"private_dir": priv_vault}, f)

            # Precedence: AGY_PRIVATE_DIR env var -> agy_toolkit.json -> default
            from agy_toolkit import config
            override_dir = os.path.join(fake_home, "override-vault")
            with mock.patch.dict(os.environ, {"HOME": fake_home, "AGY_CLI_HOME": cli_home}, clear=True):
                self.assertEqual(config.get_private_dir(), os.path.realpath(priv_vault))
            with mock.patch.dict(
                os.environ,
                {"HOME": fake_home, "AGY_CLI_HOME": cli_home, "AGY_PRIVATE_DIR": override_dir},
                clear=True,
            ):
                self.assertEqual(config.get_private_dir(), os.path.realpath(override_dir))

            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, last_modified_time TEXT)")
            conn.execute("INSERT INTO conversation_summaries VALUES ('c_priv_cfg', ?, '2026-12-02T10:00:00Z')", (json.dumps([f"file://{priv_vault}"]),))
            conn.execute("INSERT INTO conversation_summaries VALUES ('c_ws_clean', ?, '2026-12-02T11:00:00Z')", (json.dumps([f"file://{ws_work}"]),))
            conn.commit()
            conn.close()

            priv_steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": f"python3 {priv_vault}/tool.py"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nModuleNotFoundError: No module named 'priv_cfg_mod'"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": f"{priv_vault}/.venv/bin/python {priv_vault}/tool.py"}}]},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nok"},
            ]
            ws_steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 -c \"open('~/personal-vault/a.pdf')\""}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nModuleNotFoundError: No module named 'priv_leak_mod'"},
            ]
            _write_jsonl(os.path.join(brain, "c_priv_cfg", ".system_generated", "logs", "transcript.jsonl"), priv_steps)
            _write_jsonl(os.path.join(brain, "c_ws_clean", ".system_generated", "logs", "transcript.jsonl"), ws_steps)

            # Stripped environment (`env -i` equivalent: minimal PATH + HOME + PYTHONPATH only, NO AGY_PRIVATE_DIR)
            stripped_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": fake_home,
                "PYTHONPATH": REPO_ROOT,
            }
            proc = subprocess.run(
                [sys.executable, "-m", "agy_toolkit.env_memory", "--replay", "--dry-run", "--json"],
                cwd=ws_work, env=stripped_env, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            rep = json.loads(proc.stdout)
            self.assertEqual(rep["transcripts_scanned"], 1)
            self.assertEqual(rep["excluded"]["private_dir"], 1)
            self.assertGreaterEqual(rep["filtered_noise"].get("private_rejected", 0), 1)
            self.assertNotIn("priv_cfg_mod", proc.stdout)
            self.assertNotIn("priv_leak_mod", proc.stdout)

    def test_8_tightened_module_and_binary_recovery_precision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws = os.path.join(root, "ws-prec")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)

            # 1. Generic local repo packages (src, app, lib, pkg, tests, scripts) excluded from missing_python_module
            local_mod_steps = []
            idx = 0
            for mod_name in ("src", "app", "lib", "pkg", "tests", "scripts"):
                local_mod_steps.extend([
                    {"step_index": idx, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": f"python3 {mod_name}/main.py"}}]},
                    {"step_index": idx + 1, "type": "GENERIC", "status": "DONE", "content": f"Command exited with code 1.\nModuleNotFoundError: No module named '{mod_name}'"},
                    {"step_index": idx + 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "replace_file_content", "args": {"TargetFile": f"{mod_name}/main.py"}}]},
                    {"step_index": idx + 3, "type": "GENERIC", "status": "DONE", "content": "ok"},
                ])
                idx += 4

            # 2. missing_python_module:pypdf -> read_file must NOT count as verified recovery
            # 3. missing_binary_or_cmd:rg -> read_file must NOT count as verified recovery
            precision_steps = local_mod_steps + [
                {"step_index": idx, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 -c 'import pypdf'"}}]},
                {"step_index": idx + 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nModuleNotFoundError: No module named 'pypdf'"},
                {"step_index": idx + 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "read_file", "args": {"Path": "doc.pdf"}}]},
                {"step_index": idx + 3, "type": "GENERIC", "status": "DONE", "content": "ok"},
                {"step_index": idx + 4, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "rg pattern file.py"}}]},
                {"step_index": idx + 5, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 127.\nbash: line 1: rg: command not found"},
                {"step_index": idx + 6, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "read_file", "args": {"Path": "file.py"}}]},
                {"step_index": idx + 7, "type": "GENERIC", "status": "DONE", "content": "ok"},
            ]
            ext = env_memory.extract_env_episodes_from_steps(precision_steps, conversation_id="conv-prec")
            self.assertEqual(ext["episodes"], [])
            sigs = [fe["trigger_signature"] for fe in ext["failure_events"]]
            for mod_name in ("src", "app", "lib", "pkg", "tests", "scripts"):
                self.assertNotIn(f"missing_python_module:{mod_name}", sigs)

            # Matching search tool (grep_search for missing_binary_or_cmd:rg) DOES recover
            search_steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "rg pattern file.py"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 127.\nbash: line 1: rg: command not found"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "grep_search", "args": {"Query": "pattern"}}]},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "ok"},
            ]
            ext_search = env_memory.extract_env_episodes_from_steps(search_steps, conversation_id="conv-rg-search")
            self.assertEqual(len(ext_search["episodes"]), 1)
            self.assertEqual(ext_search["episodes"][0]["trigger_signature"], "missing_binary_or_cmd:rg")
            self.assertEqual(ext_search["episodes"][0]["recovered_command"], "grep_search")


class TestSandboxNetworkIsolationRecovery(unittest.TestCase):
    def test_failure_classifier_distinguishes_network_auth_repo_and_policy(self):
        # 1. Standard-sandbox DNS failure -> sandbox_network_isolation
        self.assertEqual(
            env_memory.classify_command_failure(
                "git -C /home/user/agy-productivity-toolkit ls-remote origin HEAD",
                "Command exited with code 128.\nssh: Could not resolve hostname github.com: Temporary failure in name resolution",
                exit_code=128,
                bypass_sandbox=False,
            ),
            "sandbox_network_isolation",
        )
        # 2. SSH public-key failure -> authentication_failure (not network isolation)
        self.assertEqual(
            env_memory.classify_command_failure(
                "git ls-remote origin HEAD",
                "Command exited with code 128.\ngit@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.",
                exit_code=128,
                bypass_sandbox=False,
            ),
            "authentication_failure",
        )
        # 3. Repository not found -> repo_or_config_failure (not network isolation)
        self.assertEqual(
            env_memory.classify_command_failure(
                "git ls-remote origin HEAD",
                "Command exited with code 128.\nERROR: Repository not found.\nfatal: Could not read from remote repository.",
                exit_code=128,
                bypass_sandbox=False,
            ),
            "repo_or_config_failure",
        )
        # 4. Explicit permission policy denial -> policy_or_execution_failure (not network isolation)
        self.assertEqual(
            env_memory.classify_command_failure(
                "git push origin main",
                "Command denied by policy (force_ask): explicit execution restriction.",
                exit_code=1,
                bypass_sandbox=False,
            ),
            "policy_or_execution_failure",
        )

    def test_sandbox_vs_host_approved_recovery_stages_and_promotes(self):
        from agy_toolkit import rule_registry

        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws = os.path.join(root, "ws-git")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)

            # Standard sandbox DNS failure followed by identical retry in sandbox (must NOT recover),
            # then mutating git push in BypassSandbox (must NOT recover),
            # then identical read-only ls-remote in BypassSandbox=true (DOES recover & stage).
            steps = [
                {
                    "step_index": 0,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-06T22:13:00Z",
                    "tool_calls": [
                        {"name": "run_command", "args": {"CommandLine": "git -C /home/user/agy-productivity-toolkit ls-remote origin HEAD"}}
                    ],
                },
                {
                    "step_index": 1,
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-12-06T22:13:01Z",
                    "content": "Command exited with code 128.\n\nssh: Could not resolve hostname github.com: Temporary failure in name resolution\nfatal: Could not read from remote repository.",
                },
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-06T22:13:05Z",
                    "tool_calls": [
                        {"name": "run_command", "args": {"BypassSandbox": "true", "CommandLine": "git -C /home/user/agy-productivity-toolkit push origin main"}}
                    ],
                },
                {
                    "step_index": 3,
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-12-06T22:13:06Z",
                    "content": "Command exited with code 0.",
                },
                {
                    "step_index": 4,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-06T22:13:10Z",
                    "tool_calls": [
                        {"name": "run_command", "args": {"BypassSandbox": "true", "CommandLine": "git -C /home/user/agy-productivity-toolkit ls-remote origin HEAD"}}
                    ],
                },
                {
                    "step_index": 5,
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-12-06T22:13:11Z",
                    "content": "Command exited with code 0.\n\n125ed010c2a073ab710e09236cdcb5cd31e6284e\tHEAD",
                },
            ]

            res = env_memory.process_transcript_steps(
                ws,
                steps,
                conversation_id="conv-net-iso-1",
                root_dir=root,
            )
            self.assertEqual(res["episodes_recovered"], 1)
            self.assertEqual(res["staged_count"], 1)

            cand_file = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            with open(cand_file, "r", encoding="utf-8") as fh:
                rows = [json.loads(line) for line in fh if line.strip()]
            self.assertEqual(len(rows), 1)
            cand = rows[0]
            self.assertEqual(cand["candidate_type"], "env_procedure")
            self.assertEqual(cand["trigger_signature"], "sandbox_network_isolation:github.com")
            self.assertEqual(cand["scope"], "workspace")
            self.assertEqual(cand["status"], "pending_human_review")
            self.assertEqual(cand["provenance"]["conversation_ids"], ["conv-net-iso-1"])
            self.assertEqual(cand["provenance"]["recovery_sessions"], ["conv-net-iso-1"])
            self.assertIn("NEVER disable sandboxing globally", cand["negative_boundary"])
            self.assertIn("require explicit human approval for mutating operations", cand["procedure"])

            # Existing promotion & retrieval workflow works in isolated root/workspace
            with mock.patch.object(promote_candidate, "ROOT_DIR", root):
                ok = promote_candidate.promote(ws, rows, [1], cand_file)
                self.assertTrue(ok)
                rules = rule_registry.parse_mined_rules(ws)
                self.assertEqual(len(rules), 1)
                self.assertIn("BypassSandbox: true", rules[0]["text"])

                # A genuinely duplicate procedure remains blocked by redundancy check without --force
                dup_cand = dict(cand)
                dup_cand["status"] = "pending_human_review"
                dup_cand["procedure_fingerprint"] = "dup_test_fp_0001"
                dup_cand["tip_key"] = "env_proc:workspace:sandbox_network_isolation:github.com:dup"
                dup_file = os.path.join(ws, ".agents", "staging", "dup_candidates.jsonl")
                _write_jsonl(dup_file, [dup_cand])
                dup_ok = promote_candidate.promote(ws, [dup_cand], [1], dup_file)
                self.assertFalse(dup_ok)


class TestCandidateLifecycleAndDeduplication(unittest.TestCase):
    def _env_cand(
        self,
        *,
        tip_key="env_proc:global:sandbox_hidden_path:~/.gemini/antigravity-cli",
        procedure="Run `agy usage` directly with `BypassSandbox: true` only when read-only/diagnostic access to `~/.gemini/antigravity-cli` is required.",
        negative_boundary="Use BypassSandbox: true ONLY for `~/.gemini/antigravity-cli`; NEVER bypass sandbox for secrets.",
        status="pending_human_review",
        cid="conv-1",
        step=10,
        include_fp=True,
    ):
        cand = {
            "candidate_type": "env_procedure",
            "tip_key": tip_key,
            "detector_id": "env_sandbox_hidden_path_v1",
            "timestamp": "2026-12-06T22:13:36Z",
            "scope": "global",
            "trigger_signature": tip_key.split(":", 2)[-1],
            "precondition": f"Command fails on {tip_key}",
            "procedure": procedure,
            "verified_recovery": f"Verified via {procedure}",
            "negative_boundary": negative_boundary,
            "matchedRule": procedure,
            "proposed_rule": procedure,
            "raw": f"Raw error in {cid}",
            "provenance": {
                "conversation_ids": [cid],
                "recovery_sessions": [cid],
                "sample_steps": [{"cid": cid[:8], "failed_step": step, "recovered_step": step + 2}],
                "first_seen": "2026-12-06T21:00:00Z",
                "last_seen": "2026-12-06T21:10:00Z",
            },
            "pre_promotion_hits": 1,
            "post_promotion_hits": 0,
            "status": status,
        }
        if include_fp:
            cand["procedure_fingerprint"] = miner_core.compute_procedure_fingerprint(cand)
        return cand

    def test_rejected_identical_procedure_does_not_reappear(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            rejected = self._env_cand(
                procedure="Run `chmod +x ~/.local/bin/agy-status` with `BypassSandbox: true`.",
                status="rejected",
            )
            rejected["rejected_at"] = "2026-12-06T21:13:19Z"
            rejected["rejection_reason"] = "episodic_only"
            cand_file = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            miner_core.atomic_write_jsonl(cand_file, [rejected])

            incoming = self._env_cand(
                procedure="Run `chmod +x ~/.local/bin/agy-status` with `BypassSandbox: true`.",
                status="pending_human_review",
                cid="conv-2",
            )
            self.assertEqual(miner_core.append_deduped_candidates(ws, [incoming]), 0)
            rows = promote_candidate.load_candidates(cand_file)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "rejected")

    def test_rejected_broad_tip_key_allows_distinct_procedure(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            rejected = self._env_cand(
                procedure="Run `chmod +x ~/.local/bin/agy-status` with `BypassSandbox: true`.",
                status="rejected",
                include_fp=False,  # Legacy record without stored fingerprint
            )
            cand_file = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            miner_core.atomic_write_jsonl(cand_file, [rejected])

            distinct = self._env_cand(
                procedure="Run `agy usage` directly with `BypassSandbox: true` only when read-only/diagnostic access to `~/.gemini/antigravity-cli` is required.",
                status="pending_human_review",
                cid="8ed515b9-67d1-4ede-9ada-e78afc23d514",
                step=97,
            )
            self.assertEqual(miner_core.append_deduped_candidates(ws, [distinct]), 1)
            rows = promote_candidate.load_candidates(cand_file)
            self.assertEqual(len(rows), 2)
            self.assertEqual([r["status"] for r in rows], ["rejected", "pending_human_review"])

    def test_promoted_identical_suppressed_while_distinct_permitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            promoted = self._env_cand(
                procedure="Run `agy usage` directly with `BypassSandbox: true` only when read-only/diagnostic access to `~/.gemini/antigravity-cli` is required.",
                status="promoted",
            )
            promoted["promoted_rule_id"] = "R-001"
            cand_file = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            miner_core.atomic_write_jsonl(cand_file, [promoted])

            same = self._env_cand(
                procedure="Run `agy usage` directly with `BypassSandbox: true` only when read-only/diagnostic access to `~/.gemini/antigravity-cli` is required.",
                cid="conv-dup",
            )
            self.assertEqual(miner_core.append_deduped_candidates(ws, [same]), 0)

            distinct = self._env_cand(
                procedure="Use `agy status --json` instead of reading `~/.gemini/antigravity-cli` directly.",
                cid="conv-new",
            )
            self.assertEqual(miner_core.append_deduped_candidates(ws, [distinct]), 1)
            rows = promote_candidate.load_candidates(cand_file)
            self.assertEqual(len(rows), 2)

    def test_pending_duplicates_merge_provenance_and_distinct_both_survive(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            c1 = self._env_cand(cid="conv-a", step=10)
            c1_dup = self._env_cand(cid="conv-b", step=20)
            c1_dup["pre_promotion_hits"] = 2
            c_distinct = self._env_cand(procedure="Use fallback tool instead.", cid="conv-c", step=30)

            self.assertEqual(miner_core.append_deduped_candidates(ws, [c1]), 1)
            self.assertEqual(miner_core.append_deduped_candidates(ws, [c1_dup]), 0)
            self.assertEqual(miner_core.append_deduped_candidates(ws, [c_distinct]), 1)

            cand_file = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            rows = promote_candidate.load_candidates(cand_file)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["provenance"]["conversation_ids"], ["conv-a", "conv-b"])
            self.assertEqual(rows[0]["pre_promotion_hits"], 2)

    def test_pending_duplicates_in_same_batch_merge_without_crashing(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            first = self._env_cand(cid="conv-a", step=10)
            duplicate = self._env_cand(cid="conv-b", step=20)
            duplicate["pre_promotion_hits"] = 2

            self.assertEqual(miner_core.append_deduped_candidates(ws, [first, duplicate]), 1)

            cand_file = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            rows = promote_candidate.load_candidates(cand_file)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["provenance"]["conversation_ids"], ["conv-a", "conv-b"])
            self.assertEqual(rows[0]["pre_promotion_hits"], 2)

    def test_promote_candidate_3_cannot_drop_candidate_2_with_rejected_tip_key_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)
            cand_file = os.path.join(ws, ".agents", "staging", "candidates.jsonl")

            rejected_chmod = self._env_cand(
                procedure="Run `chmod +x ~/.local/bin/agy-status` with `BypassSandbox: true`.",
                status="rejected",
                include_fp=False,
            )
            pending_agy_usage = self._env_cand(
                procedure="Run `agy usage` directly with `BypassSandbox: true` only when read-only/diagnostic access to `~/.gemini/antigravity-cli` is required.",
                status="pending_human_review",
                cid="8ed515b9-67d1-4ede-9ada-e78afc23d514",
                step=97,
            )
            pending_net = self._env_cand(
                tip_key="env_proc:global:sandbox_network_isolation:example.org",
                procedure="Use BypassSandbox: true for read-only git ls-remote on example.org.",
                negative_boundary="NEVER disable sandboxing globally.",
                status="pending_human_review",
                cid="conv-net",
                step=8,
            )
            miner_core.atomic_write_jsonl(cand_file, [rejected_chmod, pending_agy_usage, pending_net])

            items = promote_candidate.load_candidates(cand_file)
            ok = promote_candidate.promote(ws, items, [2], cand_file, force=True)
            self.assertTrue(ok)

            after = promote_candidate.load_candidates(cand_file)
            self.assertEqual(len(after), 3)
            self.assertEqual(after[0]["status"], "rejected")
            self.assertEqual(after[1]["status"], "pending_human_review")
            self.assertIn("agy usage", after[1]["procedure"])
            self.assertEqual(after[2]["status"], "promoted")

    def test_merge_fresh_items_fails_closed_on_ambiguous_collision_and_fingerprint_excludes_secrets(self):
        c_secret_a = self._env_cand(cid="conv-1")
        c_secret_a["raw"] = "OPENAI_API_KEY=sk-secret-1234567890"
        c_secret_b = self._env_cand(cid="conv-2")
        c_secret_b["raw"] = "clean raw text"
        self.assertEqual(
            miner_core.compute_procedure_fingerprint(c_secret_a),
            miner_core.compute_procedure_fingerprint(c_secret_b),
        )

        with tempfile.TemporaryDirectory() as tmp:
            cand_file = os.path.join(tmp, "candidates.jsonl")
            r_rej = self._env_cand(status="rejected", include_fp=False)
            r_pend = self._env_cand(status="pending_human_review", include_fp=False)
            miner_core.atomic_write_jsonl(cand_file, [r_rej, r_pend])
            merged = promote_candidate._merge_fresh_items(cand_file, [r_rej, r_pend], [])
            self.assertEqual(len(merged), 2)


class TestEvidenceIntegrityAndCorrelation(unittest.TestCase):
    def test_native_file_read_with_error_text_not_classified_as_failure(self):
        steps = [
            {
                "step_index": 0,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [{"name": "read_file", "args": {"Path": "/home/u/repo/tests/test_env_memory.py"}}],
            },
            {
                "step_index": 1,
                "type": "GENERIC",
                "status": "DONE",
                "content": (
                    "Showing lines 115-120 of 460\n"
                    "119: Command exited with code 1.\n"
                    "There were sandbox errors.\n"
                    "open /home/u/.gemini/antigravity-cli/installation_id: read-only file system\n"
                    "Permission denied\n"
                    "ModuleNotFoundError: No module named 'fake_mod'\n"
                    "Temporary failure in name resolution"
                ),
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [{
                    "name": "run_command",
                    "args": {
                        "CommandLine": (
                            "python3 -c \"import json, sys; sys.path.insert(0, '/home/u/repo'); "
                            "open('/home/u/.gemini/antigravity-cli/brain/c1/.system_generated/logs/transcript.jsonl')\""
                        )
                    },
                }],
            },
            {
                "step_index": 3,
                "type": "GENERIC",
                "status": "DONE",
                "content": "Command exited with code 0.\n[]",
            },
        ]
        ext = env_memory.extract_env_episodes_from_steps(steps, conversation_id="conv-doc-read")
        self.assertEqual(ext["failure_events"], [])
        self.assertEqual(ext["episodes"], [])

    def test_unrelated_commands_do_not_pair_as_recovery(self):
        steps = [
            # Explicit read_file error on repo file -> later python3 -c reading transcript.jsonl must NOT recover
            {
                "step_index": 0,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [{"name": "read_file", "args": {"Path": "/home/u/repo/tests/test_env_memory.py"}}],
            },
            {
                "step_index": 1,
                "type": "ERROR_MESSAGE",
                "status": "ERROR",
                "content": "Error: permission denied /home/u/.gemini/antigravity-cli/x",
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [{
                    "name": "run_command",
                    "args": {
                        "CommandLine": "python3 -c \"open('/home/u/.gemini/antigravity-cli/brain/c1/.system_generated/logs/transcript.jsonl')\""
                    },
                }],
            },
            {
                "step_index": 3,
                "type": "GENERIC",
                "status": "DONE",
                "content": "Command exited with code 0.\nok",
            },
            # agy plugin validate failure -> check_quota_preflight with BypassSandbox: true must NOT recover
            {
                "step_index": 4,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "agy plugin validate ~/.agents/hooks.json"}}],
            },
            {
                "step_index": 5,
                "type": "GENERIC",
                "status": "DONE",
                "content": "Command exited with code 1.\nThere were sandbox errors.\nopen /home/u/.gemini/antigravity-cli/installation_id: read-only file system",
            },
            {
                "step_index": 6,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [{
                    "name": "run_command",
                    "args": {"BypassSandbox": "true", "CommandLine": "python3 -c \"from agy_toolkit.quota_guard import check_quota_preflight\""}
                }],
            },
            {
                "step_index": 7,
                "type": "GENERIC",
                "status": "DONE",
                "content": "Command exited with code 0.\nok",
            },
        ]
        ext = env_memory.extract_env_episodes_from_steps(steps, conversation_id="conv-unrel")
        self.assertEqual(ext["episodes"], [])

    def test_distinct_procedures_under_same_signature_remain_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws = os.path.join(root, "ws-iso")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)

            agy_steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "agy usage"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nopen /home/u/.gemini/antigravity-cli/installation_id: read-only file system"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"BypassSandbox": "true", "CommandLine": "agy usage"}}]},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nQuota: 89%"},
            ]
            chmod_steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "chmod +x ~/.local/bin/agy-status"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nThere were sandbox errors.\nchmod: changing permissions: Read-only file system"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"BypassSandbox": "true", "CommandLine": "chmod +x ~/.local/bin/agy-status"}}]},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nok"},
            ]
            env_memory.process_transcript_steps(ws, agy_steps, conversation_id="conv-agy-1", root_dir=root)
            env_memory.process_transcript_steps(ws, chmod_steps, conversation_id="conv-chmod-1", root_dir=root)
            state = env_memory.load_env_memory_state(ws)
            sigs = state["signatures"]
            self.assertEqual(len(sigs), 2)
            procs = [v["procedure"] for v in sigs.values()]
            self.assertTrue(any("agy usage" in p for p in procs))
            self.assertTrue(any("chmod +x" in p for p in procs))
            for rec in sigs.values():
                self.assertEqual(len(rec["sample_steps"]), 1)

    def test_inline_python_sanitization_never_rewrites_to_tilde(self):
        long_py = (
            "python3 -c \"import json, sys; sys.path.insert(0, '/home/user/agy-productivity-toolkit'); "
            "from agy_toolkit import env_memory; "
            "steps = [json.loads(l) for l in open('/home/user/.gemini/antigravity-cli/brain/c1/.system_generated/logs/transcript.jsonl')]; "
            "print(len(steps))\""
        )
        sanitized = env_memory._sanitize_text(long_py, max_len=160)
        self.assertNotIn("~/", sanitized)
        self.assertEqual(sanitized, "python3 -c <inline-script>")

    def test_cross_conversation_pending_failure_does_not_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws = os.path.join(root, "ws-xconv")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            s1 = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "agy usage"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nopen /home/u/.gemini/antigravity-cli/installation_id: read-only file system"},
            ]
            s2 = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"BypassSandbox": "true", "CommandLine": "agy usage"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nQuota: 89%"},
            ]
            r1 = env_memory.process_transcript_steps(ws, s1, conversation_id="conv-a", root_dir=root)
            r2 = env_memory.process_transcript_steps(ws, s2, conversation_id="conv-b", root_dir=root)
            self.assertEqual(r1["episodes_recovered"], 0)
            self.assertEqual(r2["episodes_recovered"], 0)
            self.assertEqual(r2["staged_count"], 0)

    def test_missing_binary_recovery_rejects_unrelated_commands(self):
        steps = [
            # 1. rg missing -> ls -la (unrelated, must NOT recover)
            {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "rg pattern src/"}}]},
            {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 127.\nbash: line 1: rg: command not found"},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls -la"}}]},
            {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nok"},
            # 2. pytest missing -> grep -n and unrelated python3 -c (must NOT recover)
            {"step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/"}}]},
            {"step_index": 5, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 127.\nbash: line 1: pytest: command not found"},
            {"step_index": 6, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "grep -n foo bar.py"}}]},
            {"step_index": 7, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n1:foo"},
            {"step_index": 8, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 -c 'print(1)'"}}]},
            {"step_index": 9, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n1"},
            # 3. sqlite3 missing -> python3 -m unittest (unrelated, must NOT recover)
            {"step_index": 10, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "sqlite3 db.sqlite .tables"}}]},
            {"step_index": 11, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 127.\nbash: line 1: sqlite3: command not found"},
            {"step_index": 12, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 -m unittest"}}]},
            {"step_index": 13, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nOK"},
        ]
        ext = env_memory.extract_env_episodes_from_steps(steps, conversation_id="conv-bin-neg")
        self.assertEqual(ext["episodes"], [])

        # 4. pytest missing -> <venv>/bin/python -m pytest DOES recover
        ok_steps = [
            {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/"}}]},
            {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 127.\nbash: line 1: pytest: command not found"},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "/opt/venv/bin/python -m pytest tests/"}}]},
            {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n5 passed"},
        ]
        ext_ok = env_memory.extract_env_episodes_from_steps(ok_steps, conversation_id="conv-bin-ok")
        self.assertEqual(len(ext_ok["episodes"]), 1)
        self.assertEqual(ext_ok["episodes"][0]["trigger_signature"], "missing_binary_or_cmd:pytest")
        self.assertIn("pytest", ext_ok["episodes"][0]["recovered_command"])

    def test_fingerprint_specific_promotion_marking(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws = os.path.join(root, "ws-fp")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)

            # Two distinct recovery procedures under the same missing_binary_or_cmd:pytest signature
            for cid in ("conv-a1", "conv-a2"):
                env_memory.process_transcript_steps(
                    ws,
                    [
                        {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}]},
                        {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 127.\nbash: line 1: pytest: command not found"},
                        {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": ".venv/bin/python -m pytest -q"}}]},
                        {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nok"},
                    ],
                    conversation_id=cid,
                    root_dir=root,
                )
            for cid in ("conv-b1", "conv-b2"):
                env_memory.process_transcript_steps(
                    ws,
                    [
                        {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}]},
                        {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 127.\nbash: line 1: pytest: command not found"},
                        {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "/usr/local/bin/pytest -q"}}]},
                        {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nok"},
                    ],
                    conversation_id=cid,
                    root_dir=root,
                )

            cpath = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            cands = promote_candidate.load_candidates(cpath)
            self.assertEqual(len(cands), 2)
            fp_first = cands[0]["procedure_fingerprint"]
            fp_second = cands[1]["procedure_fingerprint"]
            self.assertNotEqual(fp_first, fp_second)

            promote_candidate.promote(
                ws,
                cands,
                [1],
                cpath,
                rule_overrides=["Prefer .venv/bin/python -m pytest over bare pytest."],
                force=True,
            )

            state = env_memory.load_env_memory_state(ws)
            sigs = state["signatures"]
            rec_first = next(v for v in sigs.values() if v.get("procedure_fingerprint") == fp_first)
            rec_second = next(v for v in sigs.values() if v.get("procedure_fingerprint") == fp_second)
            self.assertTrue(rec_first["promoted"])
            self.assertFalse(rec_second["promoted"])
            self.assertEqual(rec_first.get("promoted_fingerprint"), fp_first)
            self.assertFalse(rec_second.get("promoted_fingerprint"))


if __name__ == "__main__":
    unittest.main()
