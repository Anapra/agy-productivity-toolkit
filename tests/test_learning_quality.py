#!/usr/bin/env python3
"""
Stage 4 Verification Suite: Delivery Wiring, Addressable Rule Registry,
Redundancy/Budget Guards, Retirement, and Learning Quality Reporter.
Compatible with both `python3 -m unittest` and `pytest`.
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
from datetime import datetime, timezone
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG_DIR = os.path.join(REPO_ROOT, "agy_toolkit")
SCRIPTS_DIR = PKG_DIR
os.environ.setdefault("AGY_WORKSPACE_ROOT", "/workspace-root")
os.environ.setdefault("AGY_PRIVATE_DIR", "/workspace-root/private-workspace")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from agy_toolkit import auto_approve_command  # noqa: E402
from agy_toolkit import learning_quality_report  # noqa: E402
from agy_toolkit import promote_candidate  # noqa: E402
from agy_toolkit import rule_registry  # noqa: E402
from agy_toolkit import universal_session_start  # noqa: E402


class TestStage4LearningQuality(unittest.TestCase):
    def test_1_stable_rule_ids_and_legacy_parsing(self):
        with tempfile.TemporaryDirectory() as ws:
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            rules_p = os.path.join(ws, ".agents", "rules", "mined_rules.md")
            with open(rules_p, "w", encoding="utf-8") as f:
                f.write("# Rules\n- Legacy constraint on CTEs.\n")

            parsed = rule_registry.parse_mined_rules(ws)
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0]["id"], "H-001")
            self.assertEqual(rule_registry.next_rule_id(parsed), "R-001")

            staging = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            with open(staging, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "conversation_id": "abcdef12-0000-0000-0000-000000000000",
                    "stepIndex": 42,
                    "detector_id": "broad_negative_guardrail_v2",
                    "raw": "Do not alter daily script setup during historical backfills.",
                    "matchedRule": "Do not alter daily script setup during historical backfills.",
                    "status": "pending_human_review",
                }) + "\n")

            items = promote_candidate.load_candidates(staging)
            ok = promote_candidate.promote(ws, items, [1], staging)
            self.assertTrue(ok)
            updated_rules = rule_registry.parse_mined_rules(ws)
            self.assertEqual([r["id"] for r in updated_rules], ["H-001", "R-001"])
            self.assertEqual(updated_rules[1]["source"], "abcdef12:42")
            self.assertEqual(updated_rules[1]["detector"], "broad_negative_guardrail_v2")

    def test_2_redundancy_block_force_override_budget_and_retire(self):
        with tempfile.TemporaryDirectory() as ws:
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            with open(os.path.join(ws, "GEMINI.md"), "w", encoding="utf-8") as f:
                f.write("# Project\n- Never generate external artifact markdown files when planning inline.\n")

            staging = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            with open(staging, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "conversation_id": "11112222-0000",
                    "stepIndex": 7,
                    "detector_id": "broad_remember_never_always_v1",
                    "raw": "Never generate external artifact markdown files when planning.",
                    "matchedRule": "Never generate external artifact markdown files when planning.",
                    "status": "pending_human_review",
                }) + "\n")

            items = promote_candidate.load_candidates(staging)
            blocked = promote_candidate.promote(ws, items, [1], staging, force=False)
            self.assertFalse(blocked)
            self.assertEqual(rule_registry.parse_mined_rules(ws), [])

            forced = promote_candidate.promote(ws, items, [1], staging, force=True)
            self.assertTrue(forced)
            self.assertEqual(len(rule_registry.parse_mined_rules(ws)), 1)

            # Retire R-001 atomically to retired_rules.md
            retired_ok = promote_candidate.retire_rule(ws, "R-001", "consolidated_to_gemini")
            self.assertTrue(retired_ok)
            self.assertEqual(rule_registry.parse_mined_rules(ws), [])
            with open(rule_registry.retired_rules_path(ws), encoding="utf-8") as rf:
                retired_md = rf.read()
            self.assertIn("**[R-001]**", retired_md)
            self.assertIn("reason: consolidated_to_gemini", retired_md)

    def test_3_session_start_anti_double_injection_caps_and_personal(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws_inc = os.path.join(tmp, "ws_include")
            ws_fb = os.path.join(tmp, "ws_fallback")
            ws_pers = os.path.join(tmp, "private-workspace")
            for d in (ws_inc, ws_fb, ws_pers):
                os.makedirs(os.path.join(d, ".agents", "rules"), exist_ok=True)
                os.makedirs(os.path.join(d, ".agents", "staging"), exist_ok=True)

            # 1. Workspace with GEMINI.md include -> compact status line only (no double-injection)
            with open(os.path.join(ws_inc, "GEMINI.md"), "w", encoding="utf-8") as f:
                f.write("# WS\n@[Learned Rules](.agents/rules/mined_rules.md)\n")
            with open(os.path.join(ws_inc, ".agents", "rules", "mined_rules.md"), "w", encoding="utf-8") as f:
                f.write("- **[R-001]** *(promoted: 2026-11-24 | source: a:1 | detector: d)* Always use CTEs.\n")

            with mock.patch.object(universal_session_start, "ROOT_DIR", tmp), \
                 mock.patch.object(universal_session_start, "PERSONAL_DIR", ws_pers), \
                 mock.patch.object(universal_session_start, "trigger_incremental_mining", return_value=(1.0, False)):
                b_inc, tel_inc = universal_session_start.build_briefing_with_telemetry(ws_inc)
                self.assertEqual(tel_inc["rules_delivery_mode"], "gemini_include")
                self.assertEqual(tel_inc["injected_rules_chars"], 0)
                self.assertIn("loaded via GEMINI.md include", b_inc)
                self.assertNotIn("Always use CTEs.", b_inc)

                # 2. Fallback workspace without GEMINI.md include -> capped injection (MAX_INJECTED_RULES=15)
                with open(os.path.join(ws_fb, ".agents", "rules", "mined_rules.md"), "w", encoding="utf-8") as f:
                    for idx in range(1, 20):
                        f.write(f"- **[R-{idx:03d}]** *(promoted: 2026-11-24 | source: a:{idx} | detector: d)* Fallback rule number {idx}.\n")
                b_fb, tel_fb = universal_session_start.build_briefing_with_telemetry(ws_fb)
                self.assertEqual(tel_fb["rules_delivery_mode"], "session_start_injected")
                self.assertGreater(tel_fb["injected_rules_chars"], 0)
                self.assertLessEqual(tel_fb["injected_rules_chars"], rule_registry.MAX_INJECTED_CHARS + 120)
                self.assertIn("[R-015]", b_fb)
                self.assertNotIn("[R-016]", b_fb)
                self.assertIn("4 more rule(s) omitted", b_fb)

                # 3. Personal workspace without include -> injects rule text cleanly inside personal
                with open(os.path.join(ws_pers, ".agents", "rules", "mined_rules.md"), "w", encoding="utf-8") as f:
                    f.write("- **[R-001]** *(promoted: 2026-11-17 | source: legacy:0 | detector: manual)* Keep LHDN decoupled.\n")
                b_pers, tel_pers = universal_session_start.build_briefing_with_telemetry(ws_pers)
                self.assertEqual(tel_pers["rules_delivery_mode"], "session_start_injected")
                self.assertIn("Keep LHDN decoupled.", b_pers)

    def test_4_learning_quality_report_all_five_metrics_and_quarantine(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws_good = os.path.join(root, "workspace-alpha")
            ws_gap = os.path.join(root, "unwired-ws")
            ws_pers = os.path.join(root, "private-workspace")
            brain = os.path.join(tmp, "brain")
            db = os.path.join(tmp, "convs.db")

            for d in (root, ws_good, ws_gap, ws_pers):
                os.makedirs(os.path.join(d, ".agents", "rules"), exist_ok=True)
                os.makedirs(os.path.join(d, ".agents", "staging"), exist_ok=True)

            # ws_good has GEMINI.md include, 1 ineffective repeated rule, and 1 stale rule (>30d, 0 repeats)
            with open(os.path.join(ws_good, "GEMINI.md"), "w", encoding="utf-8") as f:
                f.write("# Jobs KSA\n@[Learned Rules](.agents/rules/mined_rules.md)\n")
            with open(os.path.join(ws_good, ".agents", "rules", "mined_rules.md"), "w", encoding="utf-8") as f:
                f.write(
                    "- **[R-001]** *(promoted: 2026-11-10 | source: c1:1 | detector: broad_remember_never_always_v1)* "
                    "Never create markdown artifact files in plan mode.\n"
                    "- **[R-002]** *(promoted: 2026-10-01 | source: c2:1 | detector: strict_correction_prefix_v1)* "
                    "Always include BigQuery partition filters on billing queries.\n"
                )

            # ws_gap has active rule, NO GEMINI.md include, and NO SessionStart hook => delivery_gap=True
            with open(os.path.join(ws_gap, ".agents", "rules", "mined_rules.md"), "w", encoding="utf-8") as f:
                f.write("- **[R-001]** *(promoted: 2026-11-20 | source: c3:1 | detector: d)* Active but undelivered.\n")

            # personal has secret rule text that must stay quarantined from --all-workspaces outside personal
            with open(os.path.join(ws_pers, ".agents", "rules", "mined_rules.md"), "w", encoding="utf-8") as f:
                f.write("- **[R-001]** *(promoted: 2026-11-10 | source: p1:1 | detector: d)* SECRET_PERSONAL_TIN_999.\n")

            # Seed DB + transcript with a post-promotion repeat of R-001 in ws_good
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, last_modified_time TEXT)")
            conn.execute("INSERT INTO conversation_summaries VALUES ('c-repeat', ?, '2026-11-20T12:00:00Z')", (json.dumps([f"file://{ws_good}"]),))
            conn.commit()
            conn.close()

            log_dir = os.path.join(brain, "c-repeat", ".system_generated", "logs")
            os.makedirs(log_dir, exist_ok=True)
            with open(os.path.join(log_dir, "transcript.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "content": "Created plan artifact."}) + "\n")
                f.write(json.dumps({
                    "step_index": 1,
                    "type": "USER_INPUT",
                    "created_at": "2026-11-20T12:00:00Z",
                    "content": "<USER_REQUEST>\nDo not create markdown artifact files in plan mode.\n</USER_REQUEST>",
                }) + "\n")
                # Seed 19 more non-repeat turns (>= MIN_EXPOSURE_TURNS=20 for R-002)
                for turn_idx in range(2, 21):
                    f.write(json.dumps({
                        "step_index": turn_idx * 2,
                        "type": "PLANNER_RESPONSE",
                        "content": f"Ack {turn_idx}",
                    }) + "\n")
                    f.write(json.dumps({
                        "step_index": turn_idx * 2 + 1,
                        "type": "USER_INPUT",
                        "created_at": "2026-11-20T12:05:00Z",
                        "content": f"<USER_REQUEST>\nCheck status item {turn_idx}.\n</USER_REQUEST>",
                    }) + "\n")

            # Seed 20 rejected episodic candidates => Stage 5 trigger fires!
            with open(os.path.join(ws_good, ".agents", "staging", "candidates.jsonl"), "w", encoding="utf-8") as f:
                for idx in range(20):
                    f.write(json.dumps({
                        "detector_id": "broad_pushback_question_v2",
                        "status": "rejected",
                        "rejection_reason": "episodic_only",
                        "raw": f"epi {idx}",
                    }) + "\n")

            now_fixed = datetime(2026, 11, 24, 12, 0, 0, tzinfo=timezone.utc)
            with mock.patch.object(promote_candidate, "ROOT_DIR", root), \
                 mock.patch.object(promote_candidate, "PERSONAL_DIR", ws_pers), \
                 mock.patch.object(learning_quality_report, "PERSONAL_DIR", ws_pers):
                rep = learning_quality_report.build_quality_report(
                    all_workspaces=True,
                    caller_cwd=root,
                    db_path=db,
                    brain_dir=brain,
                    now_utc=now_fixed,
                )

            self.assertEqual(rep["quarantined_workspaces"], [os.path.realpath(ws_pers)])
            self.assertNotIn("SECRET_PERSONAL_TIN_999", json.dumps(rep))
            self.assertIn(os.path.realpath(ws_gap), rep["summary"]["delivery_gap_workspaces"])
            self.assertTrue(rep["summary"]["stage5_escalation_triggered"])

            by_ws = {w["workspace"]: w for w in rep["workspaces"]}
            good_rep = by_ws[os.path.realpath(ws_good)]
            self.assertEqual(good_rep["delivery_mode"], "gemini_include")
            self.assertEqual(good_rep["repeat_correction_rate"], 0.5)  # 1 of 2 rules repeated
            self.assertEqual(good_rep["repeated_rules"][0]["rule_id"], "R-001")
            self.assertEqual(good_rep["graduation_queue"][0]["rule_id"], "R-002")

    def test_5_auto_approve_gating_for_retire_force_and_quality_report(self):
        self.enterContext(mock.patch.multiple(auto_approve_command, ROOT_DIR="/workspace-root",
                                              PERSONAL_DIR="/workspace-root/private-workspace"))
        self.assertEqual(
            auto_approve_command.evaluate_command(
                f"python3 {PKG_DIR}/learning_quality_report.py --all-workspaces --json",
                {"cwd": "/workspace-root/workspace-alpha"},
            )["decision"],
            "allow",
        )
        self.assertEqual(
            auto_approve_command.evaluate_command(
                f"python3 {PKG_DIR}/learning_quality_report.py --workspace /workspace-root/private-workspace --json",
                {"cwd": "/workspace-root/workspace-alpha"},
            )["decision"],
            "force_ask",
        )
        self.assertEqual(
            auto_approve_command.evaluate_command(
                f"python3 {PKG_DIR}/promote_candidate.py --workspace /workspace-root/workspace-alpha --retire R-001 --reason obsolete",
                {"cwd": "/workspace-root/workspace-alpha"},
            )["decision"],
            "ask",
        )
        self.assertEqual(
            auto_approve_command.evaluate_command(
                f"python3 {PKG_DIR}/promote_candidate.py --workspace /workspace-root/workspace-alpha --promote 1 --force",
                {"cwd": "/workspace-root/workspace-alpha"},
            )["decision"],
            "ask",
        )

    def test_6_retired_id_non_reuse_format_drift_and_bare_include(self):
        with tempfile.TemporaryDirectory() as ws:
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            # Pre-seed retired R-001 and R-999
            with open(rule_registry.retired_rules_path(ws), "w", encoding="utf-8") as f:
                f.write("# Retired\n- **[R-001]** *(retired: 2026-11-24T00:00:00Z | reason: obsolete)* Old.\n")
                f.write("- **[R-999]** *(retired: 2026-11-24T00:00:00Z | reason: obsolete)* Canary.\n")
            # Format-drifted rule (| synced from: ...) must keep its R-001 ID
            with open(rule_registry.mined_rules_path(ws), "w", encoding="utf-8") as f:
                f.write(
                    "# Rules\n"
                    "- **[R-001]** *(promoted: 2026-11-26 | synced from: workspace-alpha/mined_rules.md)* Write direct notes.\n"
                )
            parsed = rule_registry.parse_mined_rules(ws)
            self.assertEqual(parsed[0]["id"], "R-001")
            self.assertEqual(parsed[0]["source"], "synced:workspace-alpha/mined_rules.md")
            self.assertEqual(
                rule_registry.next_rule_id(parsed, retired_rules=rule_registry.parse_retired_rules(ws)),
                "R-1000",
            )

        # Workspace without GEMINI.md include gets trigger: always_on frontmatter on init
        with tempfile.TemporaryDirectory() as ws_no_inc:
            os.makedirs(os.path.join(ws_no_inc, ".agents", "staging"), exist_ok=True)
            staging = os.path.join(ws_no_inc, ".agents", "staging", "candidates.jsonl")
            with open(staging, "w", encoding="utf-8") as f:
                f.write(json.dumps({"raw": "Always verify BigQuery partitions.", "matchedRule": "Always verify BigQuery partitions.", "status": "pending_human_review"}) + "\n")
                f.write(json.dumps({"raw": "Never overwrite terraform state manually.", "matchedRule": "Never overwrite terraform state manually.", "status": "pending_human_review"}) + "\n")
            items = promote_candidate.load_candidates(staging)
            self.assertTrue(promote_candidate.promote(ws_no_inc, items, [1], staging))
            self.assertEqual(rule_registry.detect_delivery_mode(ws_no_inc, for_session_start=True), "frontmatter_always_on")
            self.assertTrue(promote_candidate.retire_rule(ws_no_inc, "R-001", "obsolete"))
            items = promote_candidate.load_candidates(staging)
            self.assertTrue(promote_candidate.promote(ws_no_inc, items, [1], staging))
            active = rule_registry.parse_mined_rules(ws_no_inc)
            self.assertEqual([r["id"] for r in active], ["R-002"])

            # Bare @.agents/rules/mined_rules.md and @[.agents/rules/mined_rules.md] recognized
            for inc_line in ("@.agents/rules/mined_rules.md", "@[.agents/rules/mined_rules.md]"):
                with open(os.path.join(ws_no_inc, "GEMINI.md"), "w", encoding="utf-8") as gf:
                    gf.write(f"# WS\n{inc_line}\n")
                self.assertTrue(rule_registry.has_gemini_include(ws_no_inc))
                self.assertEqual(rule_registry.detect_delivery_mode(ws_no_inc, for_session_start=True), "gemini_include")

    def test_7_global_root_inheritance_redundancy_and_multi_index_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            child = os.path.join(root, "workspace-alpha")
            pers = os.path.join(root, "private-workspace")
            for d in (root, child, pers):
                os.makedirs(os.path.join(d, ".agents", "rules"), exist_ok=True)
                os.makedirs(os.path.join(d, ".agents", "staging"), exist_ok=True)

            with open(os.path.join(root, ".agents", "rules", "mined_rules.md"), "w", encoding="utf-8") as f:
                f.write("- **[R-001]** *(promoted: 2026-11-25 | source: a:1 | detector: manual)* Never create external artifact markdown files when planning.\n")
            with open(os.path.join(child, "GEMINI.md"), "w", encoding="utf-8") as f:
                f.write("# Child\n@[Learned Rules](.agents/rules/mined_rules.md)\n")

            effective = rule_registry.parse_effective_rules(child, root_dir=root)
            self.assertEqual([(r["id"], r["scope"]) for r in effective], [("R-001", "global")])

            conflicts = rule_registry.find_redundant_matches(
                "Never create external artifact markdown files when planning.",
                child,
                root_dir=root,
            )
            self.assertTrue(conflicts and conflicts[0]["location"] == "global/mined_rules.md")

            with mock.patch.object(universal_session_start, "ROOT_DIR", root), \
                 mock.patch.object(universal_session_start, "PERSONAL_DIR", pers), \
                 mock.patch.object(universal_session_start, "trigger_incremental_mining", return_value=(1.0, False)):
                b_child, _ = universal_session_start.build_briefing_with_telemetry(child)
                self.assertIn("Inherited Global Rules: 1 active", b_child)
                self.assertIn("Never create external artifact markdown files when planning.", b_child)

            # Atomic multi-index --promote 1 2 with explicit --rule overrides (no index shifting)
            staging = os.path.join(child, ".agents", "staging", "candidates.jsonl")
            with open(staging, "w", encoding="utf-8") as f:
                f.write(json.dumps({"raw": "Always verify BigQuery schema.", "matchedRule": "Always verify BigQuery schema.", "status": "pending_human_review"}) + "\n")
                f.write(json.dumps({"raw": "Always include partition filters.", "matchedRule": "Always include partition filters.", "status": "pending_human_review"}) + "\n")
                f.write(json.dumps({"raw": "Third candidate to reject.", "matchedRule": "Third candidate to reject.", "status": "pending_human_review"}) + "\n")
            res = subprocess.run(
                [
                    sys.executable,
                    os.path.join(PKG_DIR, "promote_candidate.py"),
                    "--workspace", child,
                    "--promote", "1", "2", "1",
                    "--rule", "Always verify BigQuery schema.",
                    "--rule", "Always include partition filters.",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            cands = promote_candidate.load_candidates(staging)
            self.assertEqual([c["status"] for c in cands], ["promoted", "promoted", "pending_human_review"])
            self.assertEqual([c["promoted_rule_id"] for c in cands[:2]], ["R-001", "R-002"])

            # CLI --promote without --rule and --promote-all without --rule must fail
            no_rule = subprocess.run(
                [sys.executable, os.path.join(PKG_DIR, "promote_candidate.py"), "--workspace", child, "--promote", "1"],
                capture_output=True, text=True,
            )
            self.assertNotEqual(no_rule.returncode, 0)
            no_rule_all = subprocess.run(
                [sys.executable, os.path.join(PKG_DIR, "promote_candidate.py"), "--workspace", child, "--promote-all"],
                capture_output=True, text=True,
            )
            self.assertNotEqual(no_rule_all.returncode, 0)

    def test_8_retire_metadata_source_idempotency_global_hook_and_cohort_exposure(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            global_hooks = os.path.join(tmp, "global_hooks.json")
            with open(global_hooks, "w", encoding="utf-8") as hf:
                json.dump({"session-init": {"SessionStart": [{"type": "command", "command": f"python3 {PKG_DIR}/universal_session_start.py"}]}}, hf)

            with mock.patch.object(rule_registry, "GLOBAL_HOOKS_PATH", global_hooks):
                self.assertTrue(rule_registry.has_session_start_hook(ws))

            staging = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            # Two pending candidates with the same source (conv1111:9) -> promote idempotently creates 1 rule
            with open(staging, "w", encoding="utf-8") as f:
                f.write(json.dumps({"conversation_id": "conv1111-0000", "stepIndex": 9, "detector_id": "broad_negative_guardrail_v2", "raw": "Never delete BigQuery partitions.", "matchedRule": "Never delete BigQuery partitions.", "status": "pending_human_review"}) + "\n")
                f.write(json.dumps({"conversation_id": "conv1111-0000", "stepIndex": 9, "detector_id": "broad_negative_guardrail_v2", "raw": "Never delete BigQuery partitions.", "matchedRule": "Never delete BigQuery partitions.", "status": "pending_human_review"}) + "\n")
            items = promote_candidate.load_candidates(staging)
            self.assertTrue(promote_candidate.promote(ws, items, [1, 2], staging))
            active = rule_registry.parse_mined_rules(ws)
            self.assertEqual(len(active), 1)
            self.assertEqual(active[0]["source"], "conv1111:9")

            # Retire R-001 -> preserves promoted/source/detector metadata
            self.assertTrue(promote_candidate.retire_rule(ws, "R-001", "ineffective"))
            retired = rule_registry.parse_retired_rules(ws)
            self.assertEqual(len(retired), 1)
            self.assertEqual(retired[0]["source"], "conv1111:9")
            self.assertEqual(retired[0]["detector"], "broad_negative_guardrail_v2")
            self.assertTrue(bool(retired[0]["promoted_at"]))

            # Fractional ISO-8601 timestamp parsing & MIN_EXPOSURE_TURNS=20 + retired cohort inclusion
            self.assertIsNotNone(learning_quality_report._parse_date("2026-11-20T12:00:00.123456Z"))
            # Seed R-001 with an earlier ISO-8601 promotion timestamp so the test turn falls strictly inside (promoted_at, retired_at]
            with open(rule_registry.retired_rules_path(ws), "w", encoding="utf-8") as rf:
                rf.write(
                    "# Retired Workspace Rules: ws\n"
                    "- **[R-001]** *(retired: 2026-11-27T05:00:00.500000Z | reason: ineffective | "
                    "promoted: 2026-11-27T01:00:00.123456Z | source: conv1111:9 | detector: broad_negative_guardrail_v2)* "
                    "Never delete BigQuery partitions.\n"
                )
            brain = os.path.join(tmp, "brain")
            db = os.path.join(tmp, "convs.db")
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, last_modified_time TEXT)")
            conn.execute("INSERT INTO conversation_summaries VALUES ('c1', ?, '2026-11-27T12:00:00Z')", (json.dumps([f"file://{ws}"]),))
            conn.commit()
            conn.close()
            log_dir = os.path.join(brain, "c1", ".system_generated", "logs")
            os.makedirs(log_dir, exist_ok=True)
            # Active R-002 with < 20 exposure turns and 0 repeats -> insufficient_exposure
            with open(rule_registry.mined_rules_path(ws), "w", encoding="utf-8") as f:
                f.write(
                    "---\ntrigger: always_on\n---\n"
                    "- **[R-002]** *(promoted: 2026-11-27T01:00:00.250000Z | source: c2:1 | detector: manual)* Always keep staging clean.\n"
                )
            with open(os.path.join(log_dir, "transcript.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "content": "P"}) + "\n")
                f.write(json.dumps({"step_index": 1, "type": "USER_INPUT", "created_at": "2026-11-27T02:00:00.500000Z", "content": "<USER_REQUEST>\nDo not delete BigQuery partitions.\n</USER_REQUEST>"}) + "\n")

            rep = learning_quality_report.evaluate_workspace_quality(ws, db_path=db, brain_dir=brain)
            # Retired R-001 had a repeat -> counted in measurable_rules (1); active R-002 has < 20 turns & 0 repeats -> insufficient_exposure_count=1
            self.assertEqual(rep["retired_rules_count"], 1)
            self.assertEqual(rep["insufficient_exposure_count"], 1)
            self.assertEqual(rep["measurable_rules"], 1)
            self.assertEqual(rep["repeat_correction_rate"], 1.0)

    def test_9_env_procedures_reported_with_pre_post_hit_counters(self):
        from agy_toolkit import env_memory  # noqa: E402

        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            os.makedirs(os.path.join(ws, ".agents", "rules"), exist_ok=True)
            mod_steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 run.py"}}]},
                {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 1.\nModuleNotFoundError: No module named 'yaml'"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": ".venv/bin/python run.py"}}]},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nok"},
            ]
            env_memory.process_transcript_steps(ws, mod_steps, conversation_id="c1", root_dir=tmp)
            env_memory.process_transcript_steps(ws, mod_steps, conversation_id="c2", root_dir=tmp)
            staging = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            items = promote_candidate.load_candidates(staging)
            self.assertTrue(promote_candidate.promote(ws, items, [1], staging))
            env_memory.process_transcript_steps(ws, mod_steps, conversation_id="c3", root_dir=tmp)

            rep = learning_quality_report.evaluate_workspace_quality(ws, db_path=os.path.join(tmp, "missing.db"), brain_dir=tmp)
            self.assertIn("env_procedures", rep)
            self.assertEqual(rep["env_procedures"]["promoted"], 1)
            self.assertEqual(rep["env_procedures"]["pre_promotion_hits"], 2)
            self.assertEqual(rep["env_procedures"]["post_promotion_hits"], 1)


if __name__ == "__main__":
    unittest.main()
