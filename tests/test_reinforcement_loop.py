#!/usr/bin/env python3
"""
Step 1A Safety, Quarantine, Unwrapping, and Auto-Approval Verification Suite.
Compatible with both `python3 -m unittest` and `pytest`.
"""
import tests._isolation  # noqa: F401  (flat unittest discovery)
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG_DIR = os.path.join(REPO_ROOT, "agy_toolkit")
SCRIPTS_DIR = PKG_DIR
os.environ.setdefault("AGY_WORKSPACE_ROOT", "/workspace-root")
os.environ.setdefault("AGY_PRIVATE_DIR", "/workspace-root/private-workspace")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from agy_toolkit import auto_approve_command  # noqa: E402
from agy_toolkit import miner_core  # noqa: E402
from agy_toolkit import promote_candidate  # noqa: E402
from agy_toolkit import universal_session_start  # noqa: E402


class TestAutoApproveHardening(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.multiple(auto_approve_command, ROOT_DIR="/workspace-root",
                                              PERSONAL_DIR="/workspace-root/private-workspace"))

    def _eval(self, cmd, cwd="/workspace-root/workspace-alpha"):
        return auto_approve_command.evaluate_command(cmd, {"cwd": cwd})["decision"]

    def test_rejects_shell_chaining_and_subshells(self):
        self.assertEqual(self._eval("ls -la; id"), "ask")
        self.assertEqual(self._eval("ls -la && git status"), "ask")
        self.assertEqual(self._eval("ls -la || git status"), "ask")
        self.assertEqual(self._eval("ls $(whoami)"), "force_ask")
        self.assertEqual(self._eval('ls "$(whoami)"'), "force_ask")
        self.assertEqual(self._eval("ls `id`"), "force_ask")
        self.assertEqual(self._eval("ls\nid"), "force_ask")
        self.assertEqual(self._eval("cat <(ls)"), "force_ask")

    def test_redirects(self):
        self.assertEqual(self._eval("cat README.md > out.txt"), "force_ask")
        self.assertEqual(self._eval("cat README.md >> out.txt"), "force_ask")
        self.assertEqual(self._eval("ls -la > /dev/null"), "allow")
        self.assertEqual(self._eval("ls -la > /tmp/check.log"), "allow")
        self.assertEqual(self._eval("ls -la 2>&1 | head -n 5"), "allow")

    def test_blocks_secrets_and_cross_workspace_personal(self):
        self.assertEqual(self._eval("cat .env"), "force_ask")
        self.assertEqual(self._eval("cat /workspace-root/.gemini/oauth_creds.json"), "force_ask")
        self.assertEqual(self._eval("cat keys/service_secret.json"), "force_ask")
        self.assertEqual(self._eval("cat /workspace-root/private-workspace/case.md", cwd="/workspace-root/workspace-alpha"), "force_ask")
        self.assertEqual(self._eval("cat ../private-workspace/case.md", cwd="/workspace-root/workspace-alpha"), "force_ask")
        self.assertEqual(self._eval("cat private-workspace/case.md", cwd="/workspace-root"), "force_ask")
        self.assertEqual(self._eval("ls /workspace-root/private-workspace", cwd="/workspace-root"), "force_ask")
        # Inside personal, non-secret reads are allowed
        self.assertEqual(self._eval("cat /workspace-root/private-workspace/notes.md", cwd="/workspace-root/private-workspace"), "allow")
        # Recursive root traversal cannot auto-allow from outside personal
        self.assertEqual(self._eval("grep -r foo /workspace-root", cwd="/workspace-root"), "ask")
        self.assertEqual(self._eval("find /workspace-root -name '*.md'", cwd="/workspace-root"), "ask")
        self.assertEqual(self._eval("find /workspace-root -maxdepth 1 -name '*.md'", cwd="/workspace-root"), "allow")

    def test_python_and_pytest_gating(self):
        self.assertEqual(
            self._eval(f"python3 {PKG_DIR}/promote_candidate.py --workspace /workspace-root/workspace-alpha --list"),
            "allow",
        )
        self.assertEqual(
            self._eval(f"python3 {PKG_DIR}/promote_candidate.py --all-workspaces"),
            "allow",
        )
        self.assertEqual(
            self._eval(f"python3 {PKG_DIR}/promote_candidate.py --workspace /workspace-root/workspace-alpha --promote 1"),
            "ask",
        )
        self.assertEqual(
            self._eval(f"python3 {PKG_DIR}/promote_candidate.py --workspace /workspace-root/workspace-alpha --promote-all"),
            "ask",
        )
        self.assertEqual(
            self._eval(f"python3 {PKG_DIR}/promote_candidate.py --workspace /workspace-root/workspace-alpha --reject 1"),
            "ask",
        )
        self.assertEqual(
            self._eval(f"python3 {PKG_DIR}/hook_latency_report.py --json"),
            "allow",
        )
        self.assertEqual(
            self._eval(f"python3 {PKG_DIR}/hook_latency_report.py --path ~/.gemini/antigravity-cli/telemetry/hooks.jsonl --json"),
            "allow",
        )
        self.assertEqual(
            self._eval(f"python3 {PKG_DIR}/hook_latency_report.py --path /tmp/other.jsonl --json"),
            "ask",
        )
        self.assertEqual(
            self._eval(f"python3 {PKG_DIR}/hook_latency_report.py --path /workspace-root/private-workspace/x.jsonl"),
            "force_ask",
        )
        self.assertEqual(
            self._eval(f"python3 {PKG_DIR}/hook_latency_report.py --path .env"),
            "force_ask",
        )
        self.assertEqual(self._eval("python3 /tmp/arbitrary.py"), "ask")
        self.assertEqual(self._eval("python3 -c \"print(1+1)\""), "ask")
        self.assertEqual(self._eval("python3 -c \"print(open('.env').read())\""), "force_ask")
        self.assertEqual(self._eval("pytest"), "ask")
        self.assertEqual(self._eval("pytest tests/"), "ask")

    def test_canonical_module_and_console_script_auto_approve_gating(self):
        venv_py = os.path.expanduser("~/.local/share/agy-toolkit/venv/bin/python")
        venv_bin = os.path.expanduser("~/.local/share/agy-toolkit/venv/bin")
        # Allowed read-only canonical module invocations (python3 and canonical venv python)
        self.assertEqual(self._eval("python3 -m agy_toolkit.promote_candidate --workspace /workspace-root/workspace-alpha --list"), "allow")
        self.assertEqual(self._eval(f"{venv_py} -m agy_toolkit.promote_candidate --all-workspaces"), "allow")
        self.assertEqual(self._eval("python3 -m agy_toolkit.hook_latency_report --json"), "allow")
        self.assertEqual(self._eval(f"{venv_py} -m agy_toolkit.learning_quality_report --all-workspaces --json"), "allow")
        self.assertEqual(self._eval("python3 -m agy_toolkit.efficiency_advisor --dry-run --json"), "allow")

        # Allowed read-only packaged console entrypoints
        self.assertEqual(self._eval("agy-promote --list"), "allow")
        self.assertEqual(self._eval(f"{venv_bin}/agy-latency --json"), "allow")
        self.assertEqual(self._eval("agy-quality-report --json"), "allow")
        self.assertEqual(self._eval("agy-advisor --dry-run"), "allow")

        # Mutating flags, unsafe invocations, secrets, and personal quarantine MUST remain gated
        self.assertEqual(self._eval("python3 -m agy_toolkit.promote_candidate --promote 1"), "ask")
        self.assertEqual(self._eval("agy-promote --retire R-001 --reason obsolete"), "ask")
        self.assertEqual(self._eval("agy-promote --reject 1 --reason false_positive"), "ask")
        self.assertEqual(self._eval("python3 -m agy_toolkit.efficiency_advisor --dry-run --sync-capabilities"), "ask")
        self.assertEqual(self._eval("agy-advisor --sync-capabilities"), "ask")
        self.assertEqual(self._eval("python3 -c \"print(1)\""), "ask")
        self.assertEqual(self._eval("agy-promote --list && ls"), "ask")
        self.assertEqual(self._eval("python3 -m agy_toolkit.hook_latency_report --path .env"), "force_ask")
        self.assertEqual(
            self._eval("python3 -m agy_toolkit.promote_candidate --workspace /workspace-root/private-workspace --list"),
            "force_ask",
        )

    def test_safe_read_only_commands_still_allowed(self):
        self.assertEqual(self._eval("git status"), "allow")
        self.assertEqual(self._eval("git log -n 5"), "allow")
        self.assertEqual(self._eval("git branch -D main"), "force_ask")
        self.assertEqual(self._eval("git diff --output=leak.txt"), "ask")
        self.assertEqual(self._eval("git diff --ext-diff"), "ask")
        self.assertEqual(self._eval("git show HEAD:.env"), "force_ask")
        self.assertEqual(self._eval("git show HEAD:private-workspace/case.md", cwd="/workspace-root"), "force_ask")
        self.assertEqual(self._eval("python3 -c \"open('~/private-workspace/case.md')\""), "force_ask")
        self.assertEqual(self._eval("cat README.md | grep -n overview"), "allow")

    def test_hardened_glob_brace_ancestor_and_terraform_guards(self):
        self.assertEqual(self._eval("cat .env*"), "force_ask")
        self.assertEqual(self._eval("cat pers*/notes.md", cwd="/workspace-root"), "force_ask")
        self.assertEqual(self._eval("cat ${HOME}/private-workspace/notes.md", cwd="/workspace-root/workspace-alpha"), "force_ask")
        with mock.patch.object(auto_approve_command, "ROOT_DIR", "/home/workspace-root"), \
             mock.patch.object(auto_approve_command, "PERSONAL_DIR", "/home/workspace-root/private-workspace"):
            self.assertEqual(self._eval("find /home -maxdepth 3", cwd="/home/workspace-root/workspace-alpha"), "ask")
            self.assertEqual(self._eval("grep -r test /home", cwd="/home/workspace-root/workspace-alpha"), "ask")
        self.assertEqual(self._eval("terraform show -json"), "ask")
        self.assertEqual(self._eval("terraform plan"), "allow")
        # find predicate values like *.md remain allowed with maxdepth 1
        self.assertEqual(self._eval("find /workspace-root -maxdepth 1 -name '*.md'", cwd="/workspace-root"), "allow")
        self.assertEqual(
            self._eval(f"python3 {PKG_DIR}/learning_quality_report.py --json"),
            "allow",
        )
        # Windows /mnt paths must never be auto-approved
        self.assertEqual(self._eval("cat /mnt/c/Users/test/file.txt"), "force_ask")
        self.assertEqual(self._eval("ls /mnt"), "force_ask")

    def test_session_start_git_no_optional_locks_timeout_and_miner_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".git"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)

            def _fake_git(git_args, cwd, timeout=1.0):
                if git_args[0] == "status":
                    return "", True
                if git_args[0] == "branch":
                    return "main", False
                return "abc123 init", False

            with mock.patch.object(universal_session_start, "ROOT_DIR", tmp), \
                 mock.patch.object(universal_session_start, "PERSONAL_DIR", os.path.join(tmp, "private-workspace")), \
                 mock.patch.object(universal_session_start, "run_git_cmd", side_effect=_fake_git), \
                 mock.patch.object(universal_session_start, "run_incremental_mine", return_value=(0, True)):
                briefing, tel = universal_session_start.build_briefing_with_telemetry(ws)
                self.assertIn("Unknown (timed out)", briefing)
                self.assertTrue(tel["git_timed_out"])
                self.assertTrue(tel["miner_timed_out"])
                self.assertTrue(tel["timed_out"])


class TestMinerCoreUnwrappingAndIsolation(unittest.TestCase):
    def test_unwrap_plan_metadata_and_relaxed_prior_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            tp = os.path.join(tmp, "transcript.jsonl")
            plan_blob = "X" * 4000
            steps = [
                {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "Drafted plan and saved file."},
                {"step_index": 2, "type": "RUN_COMMAND", "content": "ls"},
                {
                    "step_index": 3,
                    "type": "USER_INPUT",
                    "created_at": "2026-11-24T10:00:00Z",
                    "content": (
                        "<USER_REQUEST>\nCorrection: never create external plan artifacts.\n</USER_REQUEST>\n"
                        f"<ADDITIONAL_METADATA>\n{plan_blob}\n</ADDITIONAL_METADATA>"
                    ),
                },
            ]
            with open(tp, "w", encoding="utf-8") as f:
                for s in steps:
                    f.write(json.dumps(s) + "\n")

            cands, max_step, total, last_u = miner_core.extract_from_transcript(
                tp, last_processed_step=-1, conversation_id="conv-1", workspace_uri="file:///workspace-root/workspace-alpha"
            )
            self.assertEqual(len(cands), 1)
            self.assertEqual(max_step, 3)
            self.assertEqual(total, 4)
            self.assertEqual(last_u, 3)
            c = cands[0]
            self.assertEqual(c["conversation_id"], "conv-1")
            self.assertEqual(c["stepIndex"], 3)
            self.assertEqual(c["raw"], "Correction: never create external plan artifacts.")
            self.assertEqual(c["prior_agent_excerpt"], "Drafted plan and saved file.")
            self.assertEqual(c["detector_id"], "strict_correction_prefix_v1")

    def test_dedup_by_conv_and_step_preserves_repeat_corrections(self):
        with tempfile.TemporaryDirectory() as ws:
            c1 = {"conversation_id": "conv-a", "stepIndex": 4, "raw": "Correction: use CTEs.", "matchedRule": "Correction: use CTEs.", "status": "pending_human_review"}
            c2 = {"conversation_id": "conv-b", "stepIndex": 2, "raw": "Correction: use CTEs.", "matchedRule": "Correction: use CTEs.", "status": "pending_human_review"}
            self.assertEqual(miner_core.append_deduped_candidates(ws, [c1]), 1)
            # Same (conv, step) does not duplicate
            self.assertEqual(miner_core.append_deduped_candidates(ws, [c1]), 0)
            # Same raw in different conversation IS preserved as repeat signal
            self.assertEqual(miner_core.append_deduped_candidates(ws, [c2]), 1)

    def test_canonical_uri_and_symlink_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_ws = os.path.join(tmp, "workspace-signals")
            os.makedirs(real_ws)
            link_ws = os.path.join(tmp, "mena-hiring-signal")
            os.symlink(real_ws, link_ws)

            root_ws = os.path.join(tmp, "root")
            personal_ws = os.path.join(root_ws, "private-workspace")
            os.makedirs(personal_ws)

            db = os.path.join(tmp, "convs.db")
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, last_modified_time TEXT)")
            conn.execute("INSERT INTO conversation_summaries VALUES ('c-root', ?, '2026-11-24T01:00:00Z')", (json.dumps([f"file://{root_ws}"]),))
            conn.execute("INSERT INTO conversation_summaries VALUES ('c-pers', ?, '2026-11-24T02:00:00Z')", (json.dumps([f"file://{personal_ws}"]),))
            conn.execute("INSERT INTO conversation_summaries VALUES ('c-mena', ?, '2026-11-24T03:00:00Z')", (json.dumps([f"file://{real_ws}/"]),))
            conn.commit()
            conn.close()

            self.assertEqual(miner_core.get_workspace_conversations(root_ws, db_path=db), ["c-root"])
            self.assertEqual(miner_core.get_workspace_conversations(personal_ws, db_path=db), ["c-pers"])
            self.assertEqual(miner_core.get_workspace_conversations(link_ws, db_path=db), ["c-mena"])

            # Polluted miner_state.json purge
            staging = os.path.join(root_ws, ".agents", "staging")
            os.makedirs(staging)
            state_p = os.path.join(staging, "miner_state.json")
            miner_core.atomic_write_json(state_p, {"processed_convs": {"c-root": 10, "c-pers": 55}})
            removed = miner_core.purge_foreign_conv_ids(root_ws, db_path=db)
            self.assertEqual(removed, 1)
            self.assertEqual(miner_core.load_miner_state(root_ws)["processed_convs"], {"c-root": 10})

    def test_tuned_patterns_and_secret_rejection_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            tp = os.path.join(tmp, "transcript.jsonl")
            steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "content": "Response 1"},
                {"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\n/plan correction: always type plans inline.\n</USER_REQUEST>"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "content": "Response 2"},
                {"step_index": 3, "type": "USER_INPUT", "content": "<USER_REQUEST>\n/plan in plan mode do not create markdown just paste in chat, remember this.\n</USER_REQUEST>"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "content": "Response 3"},
                {"step_index": 5, "type": "USER_INPUT", "content": "<USER_REQUEST>\nrun pipeline with live data instead of dummy data\n</USER_REQUEST>"},
                {"step_index": 6, "type": "PLANNER_RESPONSE", "content": "Response 4"},
                {"step_index": 7, "type": "USER_INPUT", "content": "<USER_REQUEST>\ncorrection done , review changes in docs\n</USER_REQUEST>"},
                {"step_index": 8, "type": "PLANNER_RESPONSE", "content": "Response 5"},
                {"step_index": 9, "type": "USER_INPUT", "content": "<USER_REQUEST>\nAdd api key ogw_live_1234567890abcdef and still uses 3113\n</USER_REQUEST>"},
                {"step_index": 10, "type": "PLANNER_RESPONSE", "content": "Response 6"},
                {"step_index": 11, "type": "USER_INPUT", "content": "<USER_REQUEST>\nstill uses 3113\n</USER_REQUEST>"},
            ]
            with open(tp, "w", encoding="utf-8") as f:
                for s in steps:
                    f.write(json.dumps(s) + "\n")

            cands, _, _, _ = miner_core.extract_from_transcript(tp, conversation_id="conv-tuned")
            matched_steps = [c["stepIndex"] for c in cands]
            self.assertEqual(matched_steps, [1, 3, 11])

    def test_promote_candidate_disallows_abbreviated_flags(self):
        res = subprocess.run(
            [sys.executable, os.path.join(PKG_DIR, "promote_candidate.py"), "--prom", "1"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)

    def test_redacts_secret_in_prior_agent_excerpt(self):
        with tempfile.TemporaryDirectory() as tmp:
            tp = os.path.join(tmp, "transcript.jsonl")
            steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "content": "Here is sk-SecretToken1234567890 and password=mysecretpass."},
                {"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\nnever print that again, remember this\n</USER_REQUEST>"},
            ]
            with open(tp, "w", encoding="utf-8") as f:
                for s in steps:
                    f.write(json.dumps(s) + "\n")

            cands, _, _, _ = miner_core.extract_from_transcript(tp, conversation_id="conv-excerpt-secret")
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["prior_agent_excerpt"], "[REDACTED: credential/secret]")
            self.assertNotIn("sk-SecretToken", cands[0]["prior_agent_excerpt"])
            self.assertNotIn("mysecretpass", cands[0]["prior_agent_excerpt"])

    def test_torn_jsonl_tail_seeking_truncation_and_incremental_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            brain = os.path.join(tmp, "brain")
            db = os.path.join(tmp, "convs.db")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)

            cid = "c-tail-001"
            log_dir = os.path.join(brain, cid, ".system_generated", "logs")
            os.makedirs(log_dir, exist_ok=True)
            tp = os.path.join(log_dir, "transcript.jsonl")
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "content": "Prior agent reply."}) + "\n")
                f.write("{corrupt torn line\n")
                f.write(json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\nCorrection: always parse line by line.\n</USER_REQUEST>"}) + "\n")

            cands, max_step, total, _, stats = miner_core.extract_from_transcript_with_stats(tp, conversation_id=cid)
            self.assertEqual(stats["bad_lines"], 1)
            self.assertEqual(stats["step_errors"], 1)
            self.assertEqual(len(cands), 1)
            self.assertEqual(max_step, 1)
            first_offset = stats["end_offset"]

            # Append step 2 -> byte-offset tail seeking uses prior_agent_hint cleanly
            with open(tp, "a", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 2, "type": "USER_INPUT", "content": "<USER_REQUEST>\nRemember this: never drop tail steps.\n</USER_REQUEST>"}) + "\n")
            cands2, max_step2, _, _, stats2 = miner_core.extract_from_transcript_with_stats(
                tp,
                last_processed_step=max_step,
                conversation_id=cid,
                start_offset=first_offset,
                prior_agent_hint=stats["last_agent_content"],
            )
            self.assertEqual(len(cands2), 1)
            self.assertEqual(max_step2, 2)
            self.assertEqual(cands2[0]["prior_agent_excerpt"], "Prior agent reply.")

            # Truncated/shrunk file falls back to offset 0
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "content": "Reset."}) + "\n")
                f.write(json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\nCorrection: handle shrunk files.\n</USER_REQUEST>"}) + "\n")
            cands3, _, _, _, _ = miner_core.extract_from_transcript_with_stats(
                tp, last_processed_step=-1, conversation_id=cid, start_offset=999999
            )
            self.assertEqual(len(cands3), 1)

            # run_incremental_mine stages BEFORE updating state and respects soft budget
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, last_modified_time TEXT)")
            conn.execute("INSERT INTO conversation_summaries VALUES (?, ?, '2026-11-27T00:00:00Z')", (cid, json.dumps([f"file://{ws}"])))
            conn.commit()
            conn.close()
            staged, timed_out = miner_core.run_incremental_mine(ws, db_path=db, brain_dir=brain, budget_seconds=0.0)
            self.assertEqual((staged, timed_out), (0, True))
            staged2, timed_out2 = miner_core.run_incremental_mine(ws, db_path=db, brain_dir=brain, budget_seconds=5.0)
            self.assertEqual((staged2, timed_out2), (1, False))


class TestQuarantineAndPerWorkspaceIndex(unittest.TestCase):
    def test_session_start_quarantines_personal_and_uses_per_ws_indices(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            personal = os.path.join(root, "private-workspace")
            jobs = os.path.join(root, "workspace-alpha")
            for d in (root, personal, jobs):
                os.makedirs(os.path.join(d, ".agents", "staging"), exist_ok=True)
                os.makedirs(os.path.join(d, ".agents", "rules"), exist_ok=True)

            with open(os.path.join(personal, ".agents", "rules", "mined_rules.md"), "w") as f:
                f.write("# Rules\n- Keep tracks decoupled.\n")

            with open(os.path.join(root, ".agents", "staging", "candidates.jsonl"), "w") as f:
                f.write(json.dumps({"raw": "Root rule 1", "matchedRule": "Root rule 1", "status": "pending_human_review"}) + "\n")
            with open(os.path.join(jobs, ".agents", "staging", "candidates.jsonl"), "w") as f:
                f.write(json.dumps({"raw": "Jobs rule 1", "matchedRule": "Jobs rule 1", "status": "pending_human_review"}) + "\n")
            with open(os.path.join(personal, ".agents", "staging", "candidates.jsonl"), "w") as f:
                f.write(json.dumps({"raw": "SECRET_TIN_99999", "matchedRule": "SECRET_TIN_99999", "status": "pending_human_review"}) + "\n")

            with mock.patch.object(universal_session_start, "ROOT_DIR", root), \
                 mock.patch.object(universal_session_start, "PERSONAL_DIR", personal), \
                 mock.patch.object(universal_session_start, "trigger_incremental_mining"):
                briefing_root = universal_session_start.build_briefing_for_workspace(root)
                self.assertNotIn("SECRET_TIN_99999", briefing_root)
                self.assertIn("1 pending candidate(s)", briefing_root)
                # Both root and workspace-alpha candidates must get wsIndex 1 (NOT global [2] for workspace-alpha)
                self.assertIn(f"--workspace {os.path.realpath(jobs)} --promote 1", briefing_root)
                self.assertNotIn(f"--workspace {os.path.realpath(jobs)} --promote 2", briefing_root)

                briefing_personal = universal_session_start.build_briefing_for_workspace(personal)
                self.assertIn("SECRET_TIN_99999", briefing_personal)
                self.assertIn("Active Learned Rules: 1 active", briefing_personal)

    def test_promote_candidate_all_workspaces_quarantines_personal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            personal = os.path.join(root, "private-workspace")
            jobs = os.path.join(root, "workspace-alpha")
            for d in (root, personal, jobs):
                os.makedirs(os.path.join(d, ".agents", "staging"), exist_ok=True)
            with open(os.path.join(personal, ".agents", "staging", "candidates.jsonl"), "w") as f:
                f.write(json.dumps({"timestamp": "2026-11-24T00:00:00Z", "raw": "SECRET_CASE_XYZ", "matchedRule": "SECRET_CASE_XYZ", "status": "pending_human_review"}) + "\n")
            with open(os.path.join(jobs, ".agents", "staging", "candidates.jsonl"), "w") as f:
                f.write(json.dumps({"timestamp": "2026-11-24T00:00:00Z", "raw": "Jobs safe rule", "matchedRule": "Jobs safe rule", "status": "pending_human_review"}) + "\n")

            with mock.patch.object(promote_candidate, "ROOT_DIR", root), \
                 mock.patch.object(promote_candidate, "PERSONAL_DIR", personal):
                buf_out = io.StringIO()
                with redirect_stdout(buf_out):
                    promote_candidate.scan_all_workspaces(caller_cwd=root)
                out = buf_out.getvalue()
                self.assertNotIn("SECRET_CASE_XYZ", out)
                self.assertIn("quarantined", out)
                self.assertIn("Jobs safe rule", out)

                buf_pers = io.StringIO()
                with redirect_stdout(buf_pers):
                    promote_candidate.scan_all_workspaces(caller_cwd=personal)
                self.assertIn("SECRET_CASE_XYZ", buf_pers.getvalue())

    def test_interleaved_status_ws_index_alignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "workspace-alpha")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            staging_file = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            rows = [
                {"raw": "Old promoted rule", "matchedRule": "Old promoted rule", "status": "promoted"},
                {"raw": "Old rejected rule", "matchedRule": "Old rejected rule", "status": "rejected"},
                {"raw": "Active pending rule", "matchedRule": "Active pending rule", "status": "pending_human_review"},
            ]
            with open(staging_file, "w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r) + "\n")

            with mock.patch.object(universal_session_start, "ROOT_DIR", tmp), \
                 mock.patch.object(universal_session_start, "PERSONAL_DIR", os.path.join(tmp, "private-workspace")), \
                 mock.patch.object(universal_session_start, "trigger_incremental_mining"):
                briefing = universal_session_start.build_briefing_for_workspace(ws)
                self.assertIn(f"--workspace {os.path.realpath(ws)} --promote 1", briefing)
                self.assertNotIn("--promote 3", briefing)

            # Verify promote_candidate targets the same pending item at index 1
            items = promote_candidate.load_candidates(staging_file)
            with redirect_stdout(io.StringIO()):
                promote_candidate.promote(ws, items, [1], staging_file)
            updated = promote_candidate.load_candidates(staging_file)
            self.assertEqual([x["status"] for x in updated], ["promoted", "rejected", "promoted"])


class TestSubprocessHookContract(unittest.TestCase):
    def setUp(self):
        self._tel_tmp = tempfile.TemporaryDirectory()
        self._telemetry_path = os.path.join(self._tel_tmp.name, "hooks.jsonl")
        self._cli_home = os.path.join(self._tel_tmp.name, "cli_home")

    def tearDown(self):
        self._tel_tmp.cleanup()

    def _run_hook(self, script, stdin_text, cwd=None):
        env = {
            **os.environ,
            "AGENT_TELEMETRY_PATH": self._telemetry_path,
            "AGY_CLI_HOME": self._cli_home,
            "AGY_SUPERVISOR_STATE_DIR": os.path.join(self._tel_tmp.name, "sup_state"),
            "AGY_STOP_SYNC_ADVISORY": "1",
        }
        return subprocess.run(
            [sys.executable, script],
            input=stdin_text,
            capture_output=True,
            text=True,
            cwd=cwd,
            env=env,
        )

    def test_auto_approve_subprocess_contract(self):
        script = os.path.join(PKG_DIR, "auto_approve_command.py")
        for payload in ["", "{malformed json", json.dumps({"cwd": "/workspace-root", "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}})]:
            res = self._run_hook(script, payload)
            self.assertEqual(res.returncode, 0)
            out = json.loads(res.stdout.strip())
            self.assertIn("decision", out)

    def test_session_start_subprocess_contract(self):
        script = os.path.join(PKG_DIR, "universal_session_start.py")
        with tempfile.TemporaryDirectory() as ws:
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)
            for payload in ["", "{malformed json", json.dumps({"cwd": ws, "workspacePaths": [ws]})]:
                res = self._run_hook(script, payload, cwd=ws)
                self.assertEqual(res.returncode, 0)
                out = json.loads(res.stdout.strip())
                self.assertIn("injectSteps", out)

    def test_stop_miner_subprocess_contract_and_empty_workspace_uris(self):
        script = os.path.join(PKG_DIR, "universal_stop_miner.py")
        with tempfile.TemporaryDirectory() as ws:
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            tp = os.path.join(ws, "transcript.jsonl")
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "content": "Old response"}) + "\n")
                f.write(json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\nstill uses 3113\n</USER_REQUEST>"}) + "\n")

            # Empty/malformed payloads must still exit 0 with valid JSON
            for payload in ["", "{malformed json"]:
                res = self._run_hook(script, payload, cwd=ws)
                self.assertEqual(res.returncode, 0)
                self.assertEqual(json.loads(res.stdout.strip()).get("decision"), "stop")

            # Real transcript with an empty workspace_uris DB row (like c76609de)
            res = self._run_hook(
                script,
                json.dumps({"conversationId": "c76609de-0000-0000-0000-000000000000", "transcriptPath": tp, "cwd": ws}),
                cwd=ws,
            )
            self.assertEqual(res.returncode, 0)
            self.assertEqual(json.loads(res.stdout.strip()).get("decision"), "stop")
            cands = promote_candidate.load_candidates(os.path.join(ws, ".agents", "staging", "candidates.jsonl"))
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["raw"], "still uses 3113")
            self.assertTrue(os.path.exists(self._telemetry_path))
            with open(self._telemetry_path, "r", encoding="utf-8") as tf:
                tel_lines = [json.loads(line) for line in tf if line.strip()]
            self.assertTrue(any(ev.get("hook") == "Stop" for ev in tel_lines))

    def test_private_dir_content_filter_stop_budget_promoted_tip_dedup_and_unittest_gate(self):
        # 1. python3 -m unittest remains gated behind "ask"
        res_ut = auto_approve_command.evaluate_command(
            "python3 -B -m unittest discover -s /workspace-root/workspace-alpha/tests",
            {"cwd": "/workspace-root/workspace-alpha"},
        )
        self.assertEqual(res_ut["decision"], "ask")

        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            priv = os.path.join(tmp, "private-ws")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)
            tp = os.path.join(tmp, "priv_leak_transcript.jsonl")
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "content": f"Reading {priv}/notes.md"}) + "\n")
                f.write(json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\ndon't read private notes again\n</USER_REQUEST>"}) + "\n")

            with mock.patch.object(miner_core, "PERSONAL_DIR", priv):
                self.assertTrue(miner_core.transcript_references_private_dir(tp, ""))
                staged_cnt, _ = miner_core.run_stop_mine_with_stats(
                    {"cwd": ws, "transcriptPath": tp, "conversationId": "anon-empty-ws"},
                    workspace_override=ws,
                )
            self.assertEqual(staged_cnt, 0)
            self.assertEqual(promote_candidate.load_candidates(os.path.join(ws, ".agents", "staging", "candidates.jsonl")), [])

            # 2. extract_from_transcript_with_stats enforces budget_seconds=0.0 cleanly
            tp2 = os.path.join(tmp, "normal.jsonl")
            with open(tp2, "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "content": "Hello"}) + "\n")
                f.write(json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\ndon't skip tests\n</USER_REQUEST>"}) + "\n")
            cands_to, _, _, _, stats_to = miner_core.extract_from_transcript_with_stats(tp2, budget_seconds=0.0)
            self.assertEqual(cands_to, [])
            self.assertTrue(stats_to["timed_out"])

            # 3. Duplicate promoted tip rows collapse cleanly via _merge_fresh_items & promote() idempotency
            staging = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            dup_tip = {
                "candidate_type": "efficiency_tip",
                "tip_key": "efficiency_prompt_friction_v1",
                "detector_id": "efficiency_prompt_friction_v1",
                "matchedRule": "Split chained commands",
                "proposed_rule": "Split chained commands into separate single commands.",
                "raw": "Split chained commands into separate single commands.",
                "status": "pending_human_review",
            }
            with open(staging, "w", encoding="utf-8") as f:
                f.write(json.dumps({**dup_tip, "status": "promoted", "promoted_rule_id": "R-001", "promoted_rule": dup_tip["proposed_rule"]}) + "\n")
                f.write(json.dumps({**dup_tip, "status": "promoted", "promoted_rule_id": "R-001", "promoted_rule": dup_tip["proposed_rule"]}) + "\n")
                f.write(json.dumps(dup_tip) + "\n")
            with open(os.path.join(ws, ".agents", "rules", "mined_rules.md"), "w", encoding="utf-8") as f:
                f.write(
                    "# Rules\n- **[R-001]** *(promoted: 2026-11-27T18:00:00Z | source: legacy:0 | detector: efficiency_prompt_friction_v1)* "
                    + dup_tip["proposed_rule"] + "\n"
                )
            items = promote_candidate.load_candidates(staging)
            self.assertTrue(promote_candidate.promote(ws, items, [1], staging))
            after = promote_candidate.load_candidates(staging)
            self.assertEqual(len(after), 1)
            self.assertEqual(after[0]["promoted_rule_id"], "R-001")
            self.assertEqual(miner_core.append_deduped_candidates(ws, [dup_tip]), 0)

    def test_stop_hook_stages_env_procedure_within_budget_and_quarantines_private(self):
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws = os.path.join(root, "ws-stop")
            priv = os.path.join(root, "private-ws")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)
            os.makedirs(priv, exist_ok=True)

            # Session 1 via Stop
            tp1 = os.path.join(ws, "s1.jsonl")
            _s1 = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 s1.py"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nModuleNotFoundError: No module named 'httpx'"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": ".venv/bin/python s1.py"}}]},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nok"},
            ]
            with open(tp1, "w", encoding="utf-8") as f:
                for row in _s1:
                    f.write(json.dumps(row) + "\n")

            tp2 = os.path.join(ws, "s2.jsonl")
            with open(tp2, "w", encoding="utf-8") as f:
                for row in _s1:
                    f.write(json.dumps(row) + "\n")

            with mock.patch.object(miner_core, "PERSONAL_DIR", priv), \
                 mock.patch.object(miner_core, "ROOT_DIR", root):
                t0 = time.perf_counter()
                miner_core.run_stop_mine_with_stats({"cwd": ws, "transcriptPath": tp1, "conversationId": "stop-s1"}, workspace_override=ws)
                staged_cnt, _ = miner_core.run_stop_mine_with_stats({"cwd": ws, "transcriptPath": tp2, "conversationId": "stop-s2"}, workspace_override=ws)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertEqual(staged_cnt, 1)
                self.assertLess(elapsed_ms, 200.0)


if __name__ == "__main__":
    unittest.main()
