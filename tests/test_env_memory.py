#!/usr/bin/env python3
"""
Phase 2 Verification Suite: Failure-to-Procedure Memory (`agy_toolkit/env_memory.py`).
Covers multi-tool batch pairing, cross-EOF pending state, TDD/probe/runtime exclusion,
>=2 session recurrence + recovery correlation, BypassSandbox negative boundaries,
AGY_PRIVATE_DIR quarantine, pre/post promotion tracking, and read-only replay.
"""
from __future__ import annotations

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


if __name__ == "__main__":
    unittest.main()
