#!/usr/bin/env python3
"""
Verification Suite for Proactive Efficiency & Capability Advisor (`efficiency_advisor.py`).
Covers local capability cache sync & gating, all 4 deterministic detectors,
30-day rejection cooldown + re-staging after expiry, 1-tip SessionStart cap with
exact wsIndex alignment, <5ms SessionStart overhead, --scaffold-skill opt-in,
Stop throttling, and personal workspace quarantine.
"""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG_DIR = os.path.join(REPO_ROOT, "agy_toolkit")
SCRIPTS_DIR = PKG_DIR
os.environ.setdefault("AGY_WORKSPACE_ROOT", "/workspace-root")
os.environ.setdefault("AGY_PRIVATE_DIR", "/workspace-root/private-workspace")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from agy_toolkit import auto_approve_command  # noqa: E402
from agy_toolkit import efficiency_advisor  # noqa: E402
from agy_toolkit import learning_quality_report  # noqa: E402
from agy_toolkit import miner_core  # noqa: E402
from agy_toolkit import promote_candidate  # noqa: E402
from agy_toolkit import rule_registry  # noqa: E402
from agy_toolkit import universal_session_start  # noqa: E402


class TestEfficiencyAdvisor(unittest.TestCase):
    def test_1_capability_cache_hash_gating_and_no_hallucinated_models(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, "telemetry", "capability_cache.json")
            skills_dir = os.path.join(tmp, "builtin_skills")
            os.makedirs(os.path.join(skills_dir, "native_swarm"), exist_ok=True)
            with open(os.path.join(skills_dir, "native_swarm", "SKILL.md"), "w", encoding="utf-8") as f:
                f.write("---\nname: native_swarm\ndescription: Coordinate parallel agents.\n---\n")

            calls: list[list[str]] = []

            def runner_v1(argv, timeout=2.0):
                calls.append(argv)
                if argv == ["agy", "--version"]:
                    return 0, "1.5.18", ""
                if argv == ["agy", "--help"]:
                    return 0, "  --resume  Resume conv\nAvailable subcommands:\n  agents  List agents\n  models  List models\n", ""
                if argv == ["agy", "models"]:
                    return 0, "gemini-4-hydrogen-high\ngemini-4-flash\n", ""
                return 1, "", "err"

            t0 = datetime(2026, 11, 27, 10, 0, 0, tzinfo=timezone.utc)
            c1 = efficiency_advisor.sync_agy_capabilities(
                cache_path=cache_path, builtin_skills_dir=skills_dir, now_utc=t0, cmd_runner=runner_v1
            )
            self.assertEqual(c1["agy_version"], "1.5.18")
            self.assertEqual(c1["available_models"], ["gemini-4-flash", "gemini-4-hydrogen-high"])
            self.assertFalse(efficiency_advisor.is_model_available("gemini-4-neon", c1))
            self.assertEqual(efficiency_advisor.detect_capability_unlock(tmp, cache=c1), [])

            # Second call within 24h & same version -> only `agy --version` runs (no `agy models`)
            calls.clear()
            t1 = t0 + timedelta(minutes=5)
            c2 = efficiency_advisor.sync_agy_capabilities(
                cache_path=cache_path, builtin_skills_dir=skills_dir, now_utc=t1, cmd_runner=runner_v1
            )
            self.assertEqual(calls, [["agy", "--version"]])
            self.assertEqual(c2["fingerprint"], c1["fingerprint"])

            # Version bump + new model `gemini-4-neon` unlocked -> refreshes cache & detects unlock
            def runner_v2(argv, timeout=2.0):
                if argv == ["agy", "--version"]:
                    return 0, "1.5.19", ""
                if argv == ["agy", "--help"]:
                    return 0, "  --resume  Resume conv\nAvailable subcommands:\n  agents  List agents\n  models  List models\n", ""
                if argv == ["agy", "models"]:
                    return 0, "gemini-4-hydrogen-high\ngemini-4-flash\ngemini-4-neon\n", ""
                return 1, "", "err"

            c3 = efficiency_advisor.sync_agy_capabilities(
                cache_path=cache_path, builtin_skills_dir=skills_dir, now_utc=t1, cmd_runner=runner_v2
            )
            self.assertTrue(efficiency_advisor.is_model_available("gemini-4-neon", c3))
            self.assertIn("gemini-4-neon", c3["newly_unlocked_models"])

            # Failing `agy models` preserves prior valid models without fabricating new ones
            def runner_fail_models(argv, timeout=2.0):
                if argv == ["agy", "--version"]:
                    return 0, "1.5.20", ""
                if argv == ["agy", "--help"]:
                    return 0, "Available subcommands:\n  agents  List agents\n", ""
                return 1, "", "read-only file system"

            c4 = efficiency_advisor.sync_agy_capabilities(
                cache_path=cache_path, builtin_skills_dir=skills_dir, now_utc=t1, cmd_runner=runner_fail_models
            )
            self.assertFalse(c4["models_sync_ok"])
            self.assertIn("read-only file system", c4["models_sync_error"])
            self.assertEqual(c4["available_models"], ["gemini-4-flash", "gemini-4-hydrogen-high", "gemini-4-neon"])

    def test_1b_agy_models_timeouts_table_parsing_and_error_diagnostics(self):
        expected_models = [
            "gemini-4-hydrogen-high",
            "gemini-4-hydrogen-xhigh",
            "gemini-4-hydrogen-medium",
            "gemini-4-hydrogen-low",
            "gemini-3.8-flash-high",
            "gemini-3.8-flash-medium",
            "gemini-3.8-flash-low",
            "claude-sonnet-4-6",
            "claude-opus-4-6-thinking",
            "gpt-oss-120b-medium",
        ]
        table_output = "\n".join([
            "MODEL                       DISPLAY NAME                  STATUS",
            "-----------------------------------------------------------------",
            "* gemini-4-hydrogen-high    Gemini 4 Hydrogen (High)      available",
            "  gemini-4-hydrogen-xhigh   Gemini 4 Hydrogen (XHigh)     available",
            "  gemini-4-hydrogen-medium  Gemini 4 Hydrogen (Medium)    available",
            "  gemini-4-hydrogen-low     Gemini 4 Hydrogen (Low)       available",
            "  gemini-3.8-flash-high     Gemini 3.8 Flash (High)       available",
            "  gemini-3.8-flash-medium   Gemini 3.8 Flash (Medium)     available",
            "  gemini-3.8-flash-low      Gemini 3.8 Flash (Low)        available",
            "  claude-sonnet-4-6         Claude Sonnet 4.6             available",
            "  claude-opus-4-6-thinking  Claude Opus 4.6 (Thinking)    available",
            "  gpt-oss-120b-medium       GPT OSS 120B (Medium)         available",
        ])

        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws, exist_ok=True)
            cache_path = os.path.join(tmp, "telemetry", "capability_cache.json")
            skills_dir = os.path.join(tmp, "skills")
            os.makedirs(skills_dir, exist_ok=True)
            observed_timeouts: dict[tuple[str, ...], float] = {}

            def runner_ok(argv, timeout=2.0):
                observed_timeouts[tuple(argv)] = timeout
                if argv == ["agy", "--version"]:
                    return 0, "1.5.18", ""
                if argv == ["agy", "--help"]:
                    return 0, "", "Available subcommands:\n  models  List models\n"
                if argv == ["agy", "models"]:
                    return 0, table_output, ""
                return 1, "", "unexpected"

            res = efficiency_advisor.run_efficiency_advisory(
                ws, dry_run=False, force_scan=True, cache_path=cache_path, telemetry_path="", db_path="", builtin_skills_dir=skills_dir, cmd_runner=runner_ok
            )
            self.assertEqual(observed_timeouts[("agy", "--version")], efficiency_advisor.AGY_VERSION_TIMEOUT_SECONDS)
            self.assertEqual(observed_timeouts[("agy", "--help")], efficiency_advisor.AGY_HELP_TIMEOUT_SECONDS)
            self.assertEqual(observed_timeouts[("agy", "models")], efficiency_advisor.AGY_MODELS_TIMEOUT_SECONDS)
            self.assertEqual(efficiency_advisor.AGY_MODELS_TIMEOUT_SECONDS, 15.0)

            cs = res["capabilities_summary"]
            self.assertTrue(cs["models_sync_ok"])
            self.assertEqual(cs["models_sync_error"], "")
            self.assertEqual(cs["available_models"], sorted(expected_models))

            # Timeout on subsequent forced sync preserves cached available_models and captures models_sync_error
            def runner_timeout(argv, timeout=2.0):
                observed_timeouts[tuple(argv)] = timeout
                if argv == ["agy", "--version"]:
                    return 0, "1.5.18", ""
                if argv == ["agy", "--help"]:
                    return 0, "", "Available subcommands:\n  models  List models\n"
                if argv == ["agy", "models"]:
                    return 124, "", "timeout"
                return 1, "", "unexpected"

            c_timeout = efficiency_advisor.sync_agy_capabilities(
                cache_path=cache_path, builtin_skills_dir=skills_dir, force=True, cmd_runner=runner_timeout
            )
            self.assertFalse(c_timeout["models_sync_ok"])
            self.assertEqual(c_timeout["models_sync_error"], "timeout")
            self.assertEqual(c_timeout["available_models"], sorted(expected_models))

            # Verify capabilities_summary propagates models_sync_error
            res2 = efficiency_advisor.run_efficiency_advisory(
                ws, dry_run=True, force_scan=True, cache_path=cache_path, telemetry_path="", db_path="", builtin_skills_dir=skills_dir, cmd_runner=runner_timeout
            )
            self.assertFalse(res2["capabilities_summary"]["models_sync_ok"])
            self.assertEqual(res2["capabilities_summary"]["models_sync_error"], "timeout")
            self.assertEqual(res2["capabilities_summary"]["available_models"], sorted(expected_models))

    def test_2_all_four_detectors_and_capability_gating(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "workspace-alpha")
            brain = os.path.join(tmp, "brain")
            db = os.path.join(tmp, "convs.db")
            tel = os.path.join(tmp, "hooks.jsonl")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            now = datetime(2026, 11, 27, 15, 0, 0, tzinfo=timezone.utc)

            # 1. Prompt-friction (>25% deny_shell_meta in last 7 days)
            with open(tel, "w", encoding="utf-8") as f:
                for i in range(6):
                    f.write(json.dumps({"ts": "2026-11-27T10:00:00Z", "hook": "PreToolUse", "workspace": "workspace-alpha", "rule_id": "deny_shell_meta"}) + "\n")
                for i in range(6):
                    f.write(json.dumps({"ts": "2026-11-27T10:01:00Z", "hook": "PreToolUse", "workspace": "workspace-alpha", "rule_id": "allow_readonly_util"}) + "\n")
                # Old event > 7d should be ignored
                f.write(json.dumps({"ts": "2026-11-01T10:00:00Z", "hook": "PreToolUse", "workspace": "workspace-alpha", "rule_id": "default_ask"}) + "\n")

            friction_tips = efficiency_advisor.detect_prompt_friction(ws, telemetry_path=tel, now_utc=now)
            self.assertEqual(len(friction_tips), 1)
            self.assertEqual(friction_tips[0]["detector_id"], "efficiency_prompt_friction_v1")
            self.assertIn("6/12", friction_tips[0]["evidence"])
            self.assertEqual(friction_tips[0]["candidate_type"], "efficiency_tip")

            # Seed DB + 3 conversations for Sequential-Batch, Repeated-Prompt, and Unlock detectors
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, last_modified_time TEXT)")
            for idx, cid in enumerate(("conv-rep-1", "conv-rep-2", "conv-rep-3")):
                conn.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?)", (cid, json.dumps([f"file://{ws}"]), f"2026-11-27T0{idx}:00:00Z"))
                ld = os.path.join(brain, cid, ".system_generated", "logs")
                os.makedirs(ld, exist_ok=True)
                steps = [
                    {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\nGenerate weekly Saudi BigQuery pipeline outreach summary report\n</USER_REQUEST>"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [
                        {"name": "read_file", "args": {"Path": "/workspace-root/workspace-alpha/dir1/a.py"}},
                        {"name": "read_file", "args": {"Path": "/workspace-root/workspace-alpha/dir2/b.py"}},
                        {"name": "edit_file", "args": {"Path": "/workspace-root/workspace-alpha/dir3/c.py"}},
                        {"name": "write_file", "args": {"Path": "/workspace-root/workspace-alpha/dir4/d.py"}},
                        {"name": "run_command", "args": {"CommandLine": "ls /workspace-root/workspace-alpha/dir5"}},
                    ]},
                ]
                with open(os.path.join(ld, "transcript.jsonl"), "w", encoding="utf-8") as tf:
                    for s in steps:
                        tf.write(json.dumps(s) + "\n")
            conn.commit()
            conn.close()

            cache_no_neon = {
                "available_models": ["gemini-4-hydrogen-high"],
                "newly_unlocked_models": ["gemini-4-neon"],  # NOT in available_models -> must be blocked!
                "subcommands": ["agents"],
                "builtin_skills": [{"dir": "native_swarm", "name": "native_swarm"}],
            }
            seq_tips = efficiency_advisor.detect_sequential_batch(
                ws, conv_ids=["conv-rep-1"], brain_dir=brain, db_path=db, cache=cache_no_neon, now_utc=now
            )
            self.assertEqual(len(seq_tips), 1)
            self.assertEqual(seq_tips[0]["detector_id"], "efficiency_sequential_batch_v1")

            rep_tips = efficiency_advisor.detect_repeated_prompts(
                ws, conv_ids=["conv-rep-1", "conv-rep-2", "conv-rep-3"], brain_dir=brain, db_path=db, now_utc=now
            )
            self.assertEqual(len(rep_tips), 1)
            self.assertEqual(rep_tips[0]["detector_id"], "efficiency_skill_candidate_v1")
            self.assertTrue(bool(rep_tips[0].get("skill_name")))

            # Capability unlock blocks unverified gemini-4-neon, passes when verified in available_models
            self.assertEqual(
                efficiency_advisor.detect_capability_unlock(ws, cache=cache_no_neon, conv_ids=["conv-rep-1"], brain_dir=brain, db_path=db),
                [],
            )
            cache_with_neon = {**cache_no_neon, "available_models": ["gemini-4-hydrogen-high", "gemini-4-neon"]}
            unlock_tips = efficiency_advisor.detect_capability_unlock(
                ws, cache=cache_with_neon, conv_ids=["conv-rep-1"], brain_dir=brain, db_path=db, now_utc=now
            )
            self.assertEqual(len(unlock_tips), 1)
            self.assertIn("gemini-4-neon", unlock_tips[0]["matchedRule"])

    def test_3_session_start_1_tip_cap_index_alignment_cooldown_and_scaffold_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws = os.path.join(root, "workspace-alpha")
            pers = os.path.join(root, "private-workspace")
            for d in (root, ws, pers):
                os.makedirs(os.path.join(d, ".agents", "staging"), exist_ok=True)
                os.makedirs(os.path.join(d, ".agents", "rules"), exist_ok=True)

            staging = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            # Pending layout: [1] tip-A, [2] rule-1, [3] tip-B, [4] tip-C
            rows = [
                {"candidate_type": "efficiency_tip", "tip_key": "tip-a", "detector_id": "efficiency_skill_candidate_v1", "skill_name": "weekly-outreach", "matchedRule": "Scaffold weekly-outreach", "proposed_rule": "Use weekly-outreach skill checklist.", "evidence": "3 convs", "raw": "Scaffold weekly-outreach", "status": "pending_human_review"},
                {"conversation_id": "abc12345", "stepIndex": 5, "raw": "Always verify BigQuery partition filters.", "matchedRule": "Always verify BigQuery partition filters.", "status": "pending_human_review"},
                {"candidate_type": "efficiency_tip", "tip_key": "tip-b", "detector_id": "efficiency_sequential_batch_v1", "matchedRule": "Use /swarm", "proposed_rule": "Use /swarm for batch dirs.", "evidence": "5 steps", "raw": "Use /swarm", "status": "pending_human_review"},
                {"candidate_type": "efficiency_tip", "tip_key": "tip-c", "detector_id": "efficiency_prompt_friction_v1", "matchedRule": "Split commands", "proposed_rule": "Split chained commands.", "evidence": "6/12", "raw": "Split commands", "status": "pending_human_review"},
            ]
            with open(staging, "w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r) + "\n")

            # Personal tip must stay quarantined from root
            with open(os.path.join(pers, ".agents", "staging", "candidates.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"candidate_type": "efficiency_tip", "tip_key": "pers-secret", "detector_id": "efficiency_prompt_friction_v1", "matchedRule": "SECRET_PERSONAL_TIP", "proposed_rule": "Secret.", "status": "pending_human_review"}) + "\n")

            with mock.patch.object(universal_session_start, "ROOT_DIR", root), \
                 mock.patch.object(universal_session_start, "PERSONAL_DIR", pers), \
                 mock.patch.object(universal_session_start, "trigger_incremental_mining", return_value=(0, False)):
                t0 = time.perf_counter()
                briefing, tel = universal_session_start.build_briefing_with_telemetry(ws)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertLess(tel["staging_read_ms"], 5.0)
                self.assertLess(elapsed_ms, 50.0)
                # 1 rule + 1 tip (capped from 3 tips), with tip-a keeping wsIndex=1 and rule keeping wsIndex=2
                self.assertEqual(tel["pending_count"], 2)
                self.assertIn("Scaffold weekly-outreach", briefing)
                self.assertIn("--promote 1 --rule \"Use weekly-outreach skill checklist.\"", briefing)
                self.assertIn("--promote 2 --rule \"Always verify BigQuery partition filters.\"", briefing)
                self.assertNotIn("Use /swarm", briefing)
                self.assertNotIn("Split commands", briefing)

                brief_root, _ = universal_session_start.build_briefing_with_telemetry(root)
                self.assertNotIn("SECRET_PERSONAL_TIP", brief_root)

            # Reject tip-b (#3) -> records 30-day cooldown in dismissed_tips.json
            items = promote_candidate.load_candidates(staging)
            promote_candidate.reject(items, [3], staging, reason="too_vague")
            dismissed = efficiency_advisor.load_dismissed_tips(ws)
            self.assertIn("tip-b", dismissed)
            self.assertTrue(efficiency_advisor.is_tip_cooled_down("tip-b", dismissed))

            # During cooldown, append_deduped_candidates skips rejected dedup key, while advisor skips cooled-down tips
            self.assertEqual(
                miner_core.append_deduped_candidates(ws, [{"candidate_type": "efficiency_tip", "tip_key": "tip-b", "status": "pending_human_review", "raw": "Use /swarm"}]),
                1,  # Re-stageable once cooldown expires (rejected row doesn't permanently block dedup)
            )
            # Simulate expired cooldown (>30 days)
            future = datetime.now(timezone.utc) + timedelta(days=31)
            self.assertFalse(efficiency_advisor.is_tip_cooled_down("tip-b", dismissed, now_utc=future))

            # Promote tip-a (#1) WITHOUT --scaffold-skill -> writes mined_rules.md, does NOT create SKILL.md
            res_no_scaffold = subprocess.run(
                [sys.executable, os.path.join(PKG_DIR, "promote_candidate.py"), "--workspace", ws, "--promote", "1", "--rule", "Use weekly-outreach skill checklist."],
                capture_output=True, text=True,
            )
            self.assertEqual(res_no_scaffold.returncode, 0, res_no_scaffold.stderr)
            self.assertFalse(os.path.exists(os.path.join(ws, ".agents", "skills", "weekly-outreach", "SKILL.md")))
            self.assertEqual(len(rule_registry.parse_mined_rules(ws)), 1)

            # Promote with --scaffold-skill explicitly -> creates .agents/skills/<name>/SKILL.md
            with open(staging, "a", encoding="utf-8") as f:
                f.write(json.dumps({"candidate_type": "efficiency_tip", "tip_key": "tip-skill-2", "detector_id": "efficiency_skill_candidate_v1", "skill_name": "bq-audit", "matchedRule": "Scaffold bq-audit", "proposed_rule": "Run bq-audit checklist.", "status": "pending_human_review"}) + "\n")
            items2 = promote_candidate.load_candidates(staging)
            pending_len = len([c for c in items2 if c.get("status") == "pending_human_review"])
            res_scaffold = subprocess.run(
                [sys.executable, os.path.join(PKG_DIR, "promote_candidate.py"), "--workspace", ws, "--promote", str(pending_len), "--rule", "Run bq-audit checklist.", "--scaffold-skill"],
                capture_output=True, text=True,
            )
            self.assertEqual(res_scaffold.returncode, 0, res_scaffold.stderr)
            self.assertTrue(os.path.exists(os.path.join(ws, ".agents", "skills", "bq-audit", "SKILL.md")))

            # Quality report tracks efficiency_tips without altering rule repeat_rate
            qrep = learning_quality_report.evaluate_workspace_quality(ws)
            self.assertGreaterEqual(qrep["efficiency_tips"]["promoted"], 2)
            self.assertEqual(qrep["efficiency_tips"]["active_cooldowns"], 1)

    def test_4_stop_throttle_and_auto_approve_gating(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            cache_path = os.path.join(tmp, "capability_cache.json")

            def runner(argv, timeout=2.0):
                if argv == ["agy", "--version"]:
                    return 0, "1.5.18", ""
                return 0, "", ""

            t0 = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)
            r1 = efficiency_advisor.run_efficiency_advisory(
                ws, dry_run=False, new_steps_delta=2, cache_path=cache_path, telemetry_path="", db_path="", now_utc=t0, cmd_runner=runner
            )
            self.assertFalse(r1["throttled"])
            # 2 minutes later with +3 steps (<10 steps & <15 min) -> throttled
            r2 = efficiency_advisor.run_efficiency_advisory(
                ws, dry_run=False, new_steps_delta=3, cache_path=cache_path, telemetry_path="", db_path="", now_utc=t0 + timedelta(minutes=2), cmd_runner=runner
            )
            self.assertTrue(r2["throttled"])
            # +7 more steps (total 10) -> runs unthrottled
            r3 = efficiency_advisor.run_efficiency_advisory(
                ws, dry_run=False, new_steps_delta=7, cache_path=cache_path, telemetry_path="", db_path="", now_utc=t0 + timedelta(minutes=3), cmd_runner=runner
            )
            self.assertFalse(r3["throttled"])

        self.assertEqual(
            auto_approve_command.evaluate_command(
                f"python3 {PKG_DIR}/efficiency_advisor.py --workspace /workspace-root --dry-run --json",
                {"cwd": "/workspace-root"},
            )["decision"],
            "allow",
        )
        self.assertEqual(
            auto_approve_command.evaluate_command(
                f"python3 {PKG_DIR}/efficiency_advisor.py --sync-capabilities",
                {"cwd": "/workspace-root"},
            )["decision"],
            "ask",
        )

    def test_5_lifecycle_resolve_tip_status_and_calibrated_friction_template(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws = os.path.join(root, "ws")
            os.makedirs(os.path.join(root, ".agents", "rules"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            tel = os.path.join(tmp, "hooks.jsonl")
            cache_path = os.path.join(tmp, "capability_cache.json")
            now = datetime(2026, 11, 27, 18, 0, 0, tzinfo=timezone.utc)

            # Verify calibrated deny_shell_meta template does not claim to eliminate default_ask prompts
            with open(tel, "w", encoding="utf-8") as f:
                for _ in range(7):
                    f.write(json.dumps({"ts": "2026-11-27T17:00:00Z", "hook": "PreToolUse", "workspace": "ws", "rule_id": "deny_shell_meta"}) + "\n")
                for _ in range(5):
                    f.write(json.dumps({"ts": "2026-11-27T17:01:00Z", "hook": "PreToolUse", "workspace": "ws", "rule_id": "allow_readonly_util"}) + "\n")
            tips = efficiency_advisor.detect_prompt_friction(ws, telemetry_path=tel, now_utc=now)
            self.assertEqual(len(tips), 1)
            tip = tips[0]
            self.assertIn("deny_shell_meta", tip["proposed_rule"])
            self.assertNotIn("auto-approval succeeds without prompts", tip["proposed_rule"])

            # 1. "new" when nothing staged or active
            self.assertEqual(efficiency_advisor.resolve_tip_status(tip, ws, root_dir=root, now_utc=now), "new")

            # Verify --dry-run returns resolved status "new" (not hardcoded pending_human_review)
            dry_new = efficiency_advisor.run_efficiency_advisory(
                ws,
                dry_run=True,
                force_scan=True,
                cache_path=cache_path,
                telemetry_path=tel,
                db_path="",
                root_dir=root,
                now_utc=now,
                cmd_runner=lambda argv, timeout=2.0: (0, "1.5.18", "") if argv == ["agy", "--version"] else (0, "", ""),
            )
            self.assertEqual(dry_new["tips"][0]["status"], "new")

            # 2. "pending_human_review" when staged pending
            staging = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            with open(staging, "w", encoding="utf-8") as f:
                f.write(json.dumps({**tip, "status": "pending_human_review"}) + "\n")
            self.assertEqual(efficiency_advisor.resolve_tip_status(tip, ws, root_dir=root, now_utc=now), "pending_human_review")

            # 3. "suppressed" when dismissed within 30-day cooldown
            with open(staging, "w", encoding="utf-8") as f:
                f.write(json.dumps({**tip, "status": "rejected", "rejection_reason": "too_vague"}) + "\n")
            efficiency_advisor.record_dismissed_tip(ws, tip, reason="too_vague", now_utc=now)
            self.assertEqual(efficiency_advisor.resolve_tip_status(tip, ws, root_dir=root, now_utc=now), "suppressed")

            # 4. "rejected" after 30-day cooldown expires without re-staging
            after_cooldown = now + timedelta(days=31)
            self.assertEqual(efficiency_advisor.resolve_tip_status(tip, ws, root_dir=root, now_utc=after_cooldown), "rejected")

            # 5. "promoted" when promoted in candidates.jsonl (and not retired), or active in mined_rules.md
            with open(staging, "w", encoding="utf-8") as f:
                f.write(json.dumps({**tip, "status": "promoted", "promoted_rule_id": "R-003"}) + "\n")
            self.assertEqual(efficiency_advisor.resolve_tip_status(tip, ws, root_dir=root, now_utc=now), "promoted")

            # If promoted_rule_id R-001 was retired and no active rule matches, status is not "promoted"
            with open(staging, "w", encoding="utf-8") as f:
                f.write(json.dumps({**tip, "status": "promoted", "promoted_rule_id": "R-001"}) + "\n")
            with open(rule_registry.retired_rules_path(ws), "w", encoding="utf-8") as rf:
                rf.write("# Retired\n- **[R-001]** *(retired: 2026-11-27T17:00:00Z | reason: superseded)* Old.\n")
            self.assertEqual(efficiency_advisor.resolve_tip_status(tip, ws, root_dir=root, now_utc=now), "suppressed")

            # Once matching calibrated rule is active in root mined_rules.md, resolves back to "promoted"
            with open(rule_registry.mined_rules_path(root), "w", encoding="utf-8") as mf:
                mf.write(f"# Root\n- **[R-003]** *(promoted: 2026-11-27T18:00:00Z | source: legacy:0 | detector: efficiency_prompt_friction_v1)* {tip['proposed_rule']}\n")
            self.assertEqual(efficiency_advisor.resolve_tip_status(tip, ws, root_dir=root, now_utc=now), "promoted")

    def test_6_detect_unbenchmarked_models_against_routing_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            pol_path = os.path.join(tmp, "routing_policy.json")
            with open(pol_path, "w", encoding="utf-8") as f:
                json.dump({
                    "default_route": {"primary_model": "gemini-3.8-flash-low", "fallback_models": ["gemini-4-hydrogen-medium", "gemini-4-hydrogen-high", "claude-sonnet-4-6"]},
                    "category_routes": {},
                }, f)

            cache_1519 = {
                "agy_version": "1.5.19",
                "available_models": [
                    "claude-opus-4-6-thinking",
                    "claude-sonnet-4-6",
                    "gemini-3.8-flash-high",
                    "gemini-3.8-flash-low",
                    "gemini-3.8-flash-medium",
                    "gemini-4-hydrogen-high",
                    "gemini-4-hydrogen-low",
                    "gemini-4-hydrogen-medium",
                    "gemini-4-hydrogen-xhigh",
                    "gpt-oss-120b-medium",
                ],
                "newly_unlocked_models": [],
            }
            tips = efficiency_advisor.detect_capability_unlock(
                tmp, cache=cache_1519, conv_ids=[], routing_policy_path=pol_path,
            )
            self.assertEqual(len(tips), 1)
            expected_new = [
                "claude-opus-4-6-thinking",
                "gemini-3.8-flash-high",
                "gemini-3.8-flash-medium",
                "gemini-4-hydrogen-low",
                "gemini-4-hydrogen-xhigh",
                "gpt-oss-120b-medium",
            ]
            self.assertEqual(sorted(tips[0]["unbenchmarked_models"]), expected_new)
            self.assertIn("--append-report", tips[0]["benchmark_command"])
            for m in expected_new:
                self.assertIn(m, tips[0]["matchedRule"])

    def test_7_stop_inprocess_never_spawns_cli_throttle_before_scan_removed_models_and_auto_resolve(self):
        from agy_toolkit import universal_stop_miner

        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws = os.path.join(root, "ws-alpha")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)
            cache_path = os.path.join(tmp, "capability_cache.json")
            pol_path = os.path.join(tmp, "routing_policy.json")
            tel_path = os.path.join(tmp, "hooks.jsonl")

            # Seed prior capability cache, then verify sync_agy_capabilities tracks removed_models
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "agy_version": "1.5.19",
                        "available_models": ["gemini-3.8-flash-low", "gemini-4-hydrogen-high"],
                        "subcommands": [],
                        "builtin_skills": [],
                        "models_sync_ok": True,
                    },
                    f,
                )

            def fake_run(cmd, *args, **kwargs):
                res = mock.Mock(returncode=0, stderr="")
                if cmd == ["agy", "--version"]:
                    res.stdout = "1.5.22"
                elif cmd == ["agy", "--help"]:
                    res.stdout = "Available subcommands:\n  usage  Show quota\n"
                elif cmd == ["agy", "models"]:
                    res.stdout = "gemini-4-hydrogen-high\ngemini-4-hydrogen-medium\n"
                else:
                    res.stdout = ""
                return res

            with mock.patch.object(efficiency_advisor.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(efficiency_advisor, "_scan_builtin_skills", return_value=([], "")):
                updated_cache = efficiency_advisor.sync_agy_capabilities(cache_path=cache_path)
            self.assertEqual(updated_cache["agy_version"], "1.5.22")
            self.assertEqual(updated_cache["removed_models"], ["gemini-3.8-flash-low"])
            self.assertEqual(updated_cache["newly_unlocked_models"], ["gemini-4-hydrogen-medium"])

            # Version-dynamic candidate filename in detect_capability_unlock
            with open(pol_path, "w", encoding="utf-8") as f:
                json.dump({"default_route": {"primary_model": "gemini-4-hydrogen-high", "fallback_models": []}, "category_routes": {}}, f)
            tips = efficiency_advisor.detect_capability_unlock(ws, cache=updated_cache, conv_ids=[], routing_policy_path=pol_path)
            self.assertEqual(len(tips), 1)
            self.assertIn("model_eval_v2_1.5.22_candidate.json", tips[0]["benchmark_command"])

            # Stage pending capability tip, then verify auto_resolve_stale_capability_tips resolves it when calibrated
            miner_core.append_deduped_candidates(ws, tips)
            with open(pol_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "default_route": {
                            "primary_model": "gemini-4-hydrogen-high",
                            "fallback_models": ["gemini-4-hydrogen-medium"],
                        },
                        "category_routes": {},
                    },
                    f,
                )
            resolved = efficiency_advisor.auto_resolve_stale_capability_tips(
                ws, cache=updated_cache, routing_policy_path=pol_path,
            )
            self.assertEqual(resolved, 1)
            with open(os.path.join(ws, ".agents", "staging", "candidates.jsonl"), "r", encoding="utf-8") as f:
                stored = json.loads(f.readline())
            self.assertEqual(stored["status"], "auto_resolved")
            self.assertEqual(stored["resolution_reason"], "calibrated_or_unavailable")

            # Stop run_efficiency_advisory with allow_cli_sync=False MUST NOT spawn subprocesses
            empty_db = os.path.join(tmp, "empty.db")
            with mock.patch.object(efficiency_advisor.subprocess, "run", side_effect=AssertionError("CLI must not run in Stop")):
                staged = efficiency_advisor.run_efficiency_advisory(
                    ws,
                    allow_cli_sync=False,
                    cache_path=cache_path,
                    telemetry_path=tel_path,
                    db_path=empty_db,
                    brain_dir=tmp,
                    builtin_skills_dir=tmp,
                    root_dir=root,
                    routing_policy_path=pol_path,
                )
            self.assertFalse(staged["throttled"])
            self.assertEqual(staged["staged_count"], 0)

            # Second Stop run within STOP_THROTTLE_SECONDS must exit BEFORE scanning telemetry or builtin skills
            with mock.patch.object(efficiency_advisor, "detect_prompt_friction", side_effect=AssertionError("throttled Stop must not scan")):
                staged_throttled = efficiency_advisor.run_efficiency_advisory(
                    ws,
                    allow_cli_sync=False,
                    cache_path=cache_path,
                    telemetry_path=tel_path,
                    db_path=empty_db,
                    brain_dir=tmp,
                    builtin_skills_dir=tmp,
                    root_dir=root,
                    routing_policy_path=pol_path,
                )
            self.assertTrue(staged_throttled["throttled"])
            self.assertEqual(staged_throttled["staged_count"], 0)

            # Stop wrapper emits miner_candidates_staged + advisor_candidates_staged and sums candidates_staged
            import io
            fake_stdin = io.StringIO(json.dumps({"cwd": ws, "transcriptPath": os.path.join(ws, "t.jsonl")}))
            fake_stdin.isatty = lambda: False
            with mock.patch.object(sys, "stdin", fake_stdin), \
                 mock.patch.object(universal_stop_miner, "resolve_target_workspace", return_value=ws), \
                 mock.patch.object(universal_stop_miner, "run_stop_mine_with_stats", return_value=(1, {
                     "workspace": ws,
                     "transcript_lines_read": 2,
                     "new_steps_delta": 1,
                     "candidates_staged": 1,
                     "secret_rejected_count": 0,
                     "excerpt_redacted_count": 0,
                 })), \
                 mock.patch.object(efficiency_advisor, "run_efficiency_advisory", return_value={"staged_count": 2, "throttled": False}) as mock_adv, \
                 mock.patch.object(universal_stop_miner, "emit_hook_event") as mock_emit, \
                 mock.patch("builtins.print"):
                universal_stop_miner.main()
            self.assertEqual(mock_adv.call_args.kwargs.get("allow_cli_sync"), False)
            emitted_payload = mock_emit.call_args.args[1]
            self.assertEqual(emitted_payload["miner_candidates_staged"], 1)
            self.assertEqual(emitted_payload["advisor_candidates_staged"], 2)
            self.assertEqual(emitted_payload["candidates_staged"], 3)

    def test_8_capability_unlock_emits_canonical_module_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            pol_path = os.path.join(tmp, "routing_policy.json")
            with open(pol_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "default_route": {"primary_model": "gemini-4-hydrogen-high", "fallback_models": []},
                        "category_routes": {},
                    },
                    f,
                )
            cache = {
                "agy_version": "1.5.22",
                "available_models": ["gemini-4-hydrogen-high", "gemini-4-hydrogen-low"],
                "subcommands": [],
                "builtin_skills": [],
                "models_sync_ok": True,
            }
            with mock.patch.object(sys, "executable", "/custom/venv/bin/python"):
                tips = efficiency_advisor.detect_capability_unlock(
                    tmp, cache=cache, conv_ids=[], routing_policy_path=pol_path,
                )
            self.assertEqual(len(tips), 1)
            cmd = tips[0]["benchmark_command"]
            self.assertIn("/custom/venv/bin/python -m agy_toolkit.eval_models", cmd)
            self.assertNotIn("eval_models.py", cmd)


if __name__ == "__main__":
    unittest.main()
