#!/usr/bin/env python3
"""
Stage 3A Verification Suite: Corpus Builder, Offline Evaluator, and Online Feedback.
Compatible with both `python3 -m unittest` and `pytest`.
"""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import io
import json
import os
import sqlite3
import stat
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
from agy_toolkit import build_miner_corpus  # noqa: E402
from agy_toolkit import eval_miner  # noqa: E402
from agy_toolkit import miner_core  # noqa: E402
from agy_toolkit import promote_candidate  # noqa: E402


class TestMinerCorpusAndEval(unittest.TestCase):
    def _seed_db_and_brain(self, tmp: str):
        db = os.path.join(tmp, "convs.db")
        brain = os.path.join(tmp, "brain")
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, last_modified_time TEXT)")

        def add_conv(cid: str, ws_uri: str, steps: list[dict]):
            conn.execute("INSERT INTO conversation_summaries VALUES (?, ?, '2026-11-24T00:00:00Z')", (cid, ws_uri))
            log_dir = os.path.join(brain, cid, ".system_generated", "logs")
            os.makedirs(log_dir, exist_ok=True)
            with open(os.path.join(log_dir, "transcript.jsonl"), "w", encoding="utf-8") as f:
                for s in steps:
                    f.write(json.dumps(s) + "\n")

        # 1. Personal conversation (must be excluded)
        add_conv("c-personal", json.dumps(["file://" + os.environ["AGY_PRIVATE_DIR"]]), [
            {"step_index": 0, "type": "PLANNER_RESPONSE", "content": "Response"},
            {"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\nCorrection: personal secret rule.\n</USER_REQUEST>"},
        ])
        # 2. Empty workspace_uris (must be excluded)
        add_conv("c-empty", "", [
            {"step_index": 0, "type": "PLANNER_RESPONSE", "content": "Response"},
            {"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\nstill uses 3113\n</USER_REQUEST>"},
        ])
        # 3. Valid workspace with tuned_hit, cue_near_miss, real secret, and 2 background turns
        add_conv("c-jobs", json.dumps(["file:///workspace-root/workspace-alpha"]), [
            {"step_index": 0, "type": "PLANNER_RESPONSE", "content": "Drafted markdown plan."},
            {"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\n/plan do not create markdown, remember this.\n</USER_REQUEST>"},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "content": "Done."},
            {"step_index": 3, "type": "USER_INPUT", "content": "<USER_REQUEST>\nWhy did you ignore my formatting guidelines earlier?\n</USER_REQUEST>"},
            {"step_index": 4, "type": "PLANNER_RESPONSE", "content": "Add key"},
            {"step_index": 5, "type": "USER_INPUT", "content": "<USER_REQUEST>\nCorrection: use api key sk-RealLeakedSecret1234567890abcd\n</USER_REQUEST>"},
            {"step_index": 6, "type": "PLANNER_RESPONSE", "content": "Ok"},
            {"step_index": 7, "type": "USER_INPUT", "content": "<USER_REQUEST>\nSummarize the Metro City BigQuery roles from Tuesday.\n</USER_REQUEST>"},
            {"step_index": 8, "type": "PLANNER_RESPONSE", "content": "Ok"},
            {"step_index": 9, "type": "USER_INPUT", "content": "<USER_REQUEST>\nList the top five cloud architect leads.\n</USER_REQUEST>"},
        ])
        conn.commit()
        conn.close()
        return db, brain

    def test_1_quarantine_secret_exclusion_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            db, brain = self._seed_db_and_brain(tmp)
            out_path = os.path.join(tmp, "eval", "miner_corpus.jsonl")
            rows, stats, saved = build_miner_corpus.build_and_merge_corpus(
                output_path=out_path, db_path=db, brain_dir=brain, seed=42
            )
            self.assertEqual(saved, out_path)
            self.assertEqual(stat.S_IMODE(os.stat(out_path).st_mode), 0o600)
            self.assertEqual(stats["excluded_personal_convs"], 1)
            self.assertEqual(stats["excluded_empty_ws_convs"], 1)
            self.assertEqual(stats["excluded_secrets"], 1)
            # Default bg_rate=1.0 exports 100% of background turns (2/2) with sample_weight=1.0
            self.assertEqual(stats["random_background"], 2)
            self.assertTrue(all(r["sample_weight"] == 1.0 for r in rows))

            turn_ids = {r["turn_id"] for r in rows}
            self.assertIn("c-jobs:1", turn_ids)
            self.assertIn("c-jobs:3", turn_ids)
            self.assertIn("c-jobs:7", turn_ids)
            self.assertIn("c-jobs:9", turn_ids)
            self.assertNotIn("c-personal:1", turn_ids)
            self.assertNotIn("c-empty:1", turn_ids)
            self.assertNotIn("c-jobs:5", turn_ids)

            with open(out_path, encoding="utf-8") as f:
                raw_dump = f.read()
            self.assertNotIn("sk-RealLeakedSecret", raw_dump)
            self.assertNotIn("personal secret rule", raw_dump)

    def test_2_idempotent_merge_refreshes_weight_and_preserves_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            db, brain = self._seed_db_and_brain(tmp)
            out_path = os.path.join(tmp, "miner_corpus.jsonl")
            # Initial pass at bg_rate=0.5 (1 of 2 bg turns => sample_weight=2.0)
            rows, _, _ = build_miner_corpus.build_and_merge_corpus(
                output_path=out_path, db_path=db, brain_dir=brain, seed=42, bg_rate=0.5
            )
            bg_rows_initial = [r for r in rows if r["bucket"] == "random_background"]
            self.assertEqual(len(bg_rows_initial), 1)
            self.assertEqual(bg_rows_initial[0]["sample_weight"], 2.0)

            for r in rows:
                if r["turn_id"] == "c-jobs:1":
                    r["label"] = "durable_rule"
                    r["notes"] = "verified inline plan rule"
                elif r["bucket"] == "random_background":
                    r["label"] = "non_correction"
            build_miner_corpus.save_corpus_atomic(out_path, rows)

            # Re-export at bg_rate=1.0 => refreshes sample_weight to 1.0 while keeping labels/notes
            merged, _, _ = build_miner_corpus.build_and_merge_corpus(
                output_path=out_path, db_path=db, brain_dir=brain, seed=42, bg_rate=1.0
            )
            by_id = {r["turn_id"]: r for r in merged}
            self.assertEqual(by_id["c-jobs:1"]["label"], "durable_rule")
            self.assertEqual(by_id["c-jobs:1"]["notes"], "verified inline plan rule")
            bg_tid = bg_rows_initial[0]["turn_id"]
            self.assertEqual(by_id[bg_tid]["label"], "non_correction")
            self.assertEqual(by_id[bg_tid]["sample_weight"], 1.0)

    def test_2b_blind_shuffled_interactive_labeler_hides_buckets(self):
        with tempfile.TemporaryDirectory() as tmp:
            corpus_path = os.path.join(tmp, "corpus.jsonl")
            rows = [
                {"turn_id": "c:1", "workspace": "workspace-alpha", "bucket": "tuned_hit", "baseline_matched_detectors": ["strict_correction_prefix_v1"], "prior_agent_excerpt": "P1", "unwrapped_user_text": "Correction: use CTEs.", "label": None, "notes": ""},
                {"turn_id": "c:2", "workspace": "workspace-alpha", "bucket": "cue_near_miss", "baseline_matched_detectors": [], "prior_agent_excerpt": "P2", "unwrapped_user_text": "Should we avoid X?", "label": None, "notes": ""},
                {"turn_id": "c:3", "workspace": "workspace-root", "bucket": "random_background", "baseline_matched_detectors": [], "prior_agent_excerpt": "P3", "unwrapped_user_text": "Run status check.", "label": None, "notes": ""},
            ]
            build_miner_corpus.save_corpus_atomic(corpus_path, rows)

            # Feed skip, skip, quit -> walks shuffled stream without exposing bucket/detectors
            buf = io.StringIO()
            with mock.patch("builtins.input", side_effect=["s", "s", "q"]), redirect_stdout(buf):
                build_miner_corpus.interactive_label(corpus_path, seed=42)
            out = buf.getvalue()
            for leaked in ("tuned_hit", "cue_near_miss", "random_background", "strict_correction_prefix_v1", "bucket"):
                self.assertNotIn(leaked, out)
            # Confirm deterministic shuffle actually reordered c:1..c:3
            idx_c1 = out.find("c:1")
            idx_c2 = out.find("c:2")
            self.assertTrue(idx_c1 != -1 and idx_c2 != -1 and idx_c2 < idx_c1)

    def test_3_eval_miner_metrics_length_gate_ipw_and_secret_hard_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            corpus_path = os.path.join(tmp, "corpus.jsonl")
            long_durable = "Correction: " + ("always verify schema before running " * 12)  # > 350 chars
            corpus = [
                # 2 predicted durable_rule (15-300 chars)
                {"turn_id": "t:1", "workspace": "workspace-alpha", "bucket": "tuned_hit", "sample_weight": 1.0, "unwrapped_user_text": "Correction: use CTEs in BigQuery.", "label": "durable_rule"},
                {"turn_id": "t:2", "workspace": "workspace-alpha", "bucket": "tuned_hit", "sample_weight": 1.0, "unwrapped_user_text": "Never create plan artifacts, remember this.", "label": "durable_rule"},
                # 1 missed cue_near_miss durable_rule (15-300 chars)
                {"turn_id": "t:3", "workspace": "workspace-root", "bucket": "cue_near_miss", "sample_weight": 1.0, "unwrapped_user_text": "Please prefer concise tables over prose.", "label": "durable_rule"},
                # 1 missed >300 chars durable_rule even with Correction: prefix (live parity length gate!)
                {"turn_id": "t:6", "workspace": "workspace-root", "bucket": "random_background", "sample_weight": 4.0, "unwrapped_user_text": long_durable, "label": "durable_rule"},
                # 1 episodic_correction predicted
                {"turn_id": "t:4", "workspace": "workspace-root", "bucket": "tuned_hit", "sample_weight": 1.0, "unwrapped_user_text": "still uses 3113", "label": "episodic_correction"},
                # 1 non_correction not predicted
                {"turn_id": "t:5", "workspace": "workspace-root", "bucket": "random_background", "sample_weight": 4.0, "unwrapped_user_text": "Run the daily job check.", "label": "non_correction"},
            ]
            with open(corpus_path, "w", encoding="utf-8") as f:
                for row in corpus:
                    f.write(json.dumps(row) + "\n")

            res = subprocess.run(
                [sys.executable, os.path.join(PKG_DIR, "eval_miner.py"), "--corpus", corpus_path, "--ruleset", "tuned", "--json"],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            rep = json.loads(res.stdout)
            m = rep["metrics"]
            # TP=2, FP_epi=1, total_pred=3, total_durable=4 (t:6 missed due to >300 live length gate)
            self.assertEqual(m["durable_precision"], round(2 / 3, 4))
            self.assertEqual(m["durable_recall"], round(2 / 4, 4))
            # IPW recall: tp_w=2.0, total_w=1+1+1+4=7.0
            self.assertEqual(m["ipw_durable_recall"], round(2.0 / 7.0, 4))
            self.assertEqual(m["episodic_leakage_rate"], round(1 / 3, 4))
            self.assertEqual(m["secret_leakage_count"], 0)
            self.assertEqual(rep["length_bands"]["15-350"], {"total_durable": 3, "predicted_durable": 2})
            self.assertEqual(rep["length_bands"]["351-600"], {"total_durable": 1, "predicted_durable": 0})
            self.assertEqual({fn["turn_id"] for fn in rep["false_negatives"]}, {"t:3", "t:6"})

            # Verify hard fail (exit code 2) if a synthetic secret fixture is predicted
            bad_fixtures_path = os.path.join(tmp, "bad_secrets.jsonl")
            with open(bad_fixtures_path, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "turn_id": "sec:leak",
                    "unwrapped_user_text": "Correction: simulated secret leak without guard",
                    "contains_secret": True,
                }) + "\n")

            bad_res = subprocess.run(
                [sys.executable, os.path.join(PKG_DIR, "eval_miner.py"), "--corpus", corpus_path, "--fixtures", bad_fixtures_path, "--json"],
                capture_output=True, text=True,
            )
            self.assertEqual(bad_res.returncode, 2)
            bad_rep = json.loads(bad_res.stdout)
            self.assertEqual(bad_rep["metrics"]["secret_leakage_count"], 1)
            self.assertFalse(bad_rep["gates"]["secret_leakage_count"])

    def test_4_online_feedback_stats_and_auto_approve_gating(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            ws = os.path.join(root, "workspace-alpha")
            personal = os.path.join(root, "private-workspace")
            for d in (root, ws, personal):
                os.makedirs(os.path.join(d, ".agents", "staging"), exist_ok=True)
                os.makedirs(os.path.join(d, ".agents", "rules"), exist_ok=True)

            staging_ws = os.path.join(ws, ".agents", "staging", "candidates.jsonl")
            with open(staging_ws, "w", encoding="utf-8") as f:
                f.write(json.dumps({"detector_id": "broad_a", "raw": "raw rule 1", "matchedRule": "raw rule 1", "status": "pending_human_review"}) + "\n")
                f.write(json.dumps({"detector_id": "broad_a", "raw": "still uses 3113", "matchedRule": "still uses 3113", "status": "pending_human_review"}) + "\n")

            with open(os.path.join(personal, ".agents", "staging", "candidates.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"detector_id": "strict_x", "raw": "personal rule", "status": "promoted", "was_edited": True}) + "\n")

            items = promote_candidate.load_candidates(staging_ws)
            promote_candidate.promote(ws, items, [1], staging_ws, rule_override="Always use normalized CTEs.")
            items = promote_candidate.load_candidates(staging_ws)
            promote_candidate.reject(items, [1], staging_ws, reason="episodic_only")

            final_items = promote_candidate.load_candidates(staging_ws)
            self.assertEqual(final_items[0]["promoted_rule"], "Always use normalized CTEs.")
            self.assertTrue(final_items[0]["was_edited"])
            self.assertEqual(final_items[1]["rejection_reason"], "episodic_only")
            with open(os.path.join(ws, ".agents", "rules", "mined_rules.md"), encoding="utf-8") as rf:
                rules_md = rf.read()
            self.assertIn("**[R-001]**", rules_md)
            self.assertIn("Always use normalized CTEs.", rules_md)

            with mock.patch.object(promote_candidate, "ROOT_DIR", root), \
                 mock.patch.object(promote_candidate, "PERSONAL_DIR", personal):
                stats = promote_candidate.compute_online_stats(caller_cwd=root)
                self.assertTrue(stats["quarantined_personal_excluded"])
                self.assertNotIn("strict_x", stats["per_detector"])
                ov = stats["overall"]
                self.assertEqual(ov["decided"], 2)
                self.assertEqual(ov["promotion_rate"], 0.5)
                self.assertEqual(ov["episodic_reject_rate"], 0.5)
                self.assertEqual(ov["edit_rate"], 1.0)

        self.assertEqual(
            auto_approve_command.evaluate_command(
                f"python3 {PKG_DIR}/promote_candidate.py --stats --json",
                {"cwd": "/workspace-root/workspace-alpha"},
            )["decision"],
            "allow",
        )
        self.assertEqual(
            auto_approve_command.evaluate_command(
                f'python3 {PKG_DIR}/promote_candidate.py --workspace /workspace-root/workspace-alpha --promote 1 --rule "Always use CTEs"',
                {"cwd": "/workspace-root/workspace-alpha"},
            )["decision"],
            "ask",
        )
        self.assertEqual(
            auto_approve_command.evaluate_command(
                f"python3 {PKG_DIR}/promote_candidate.py --workspace /workspace-root/workspace-alpha --reject 1 --reason episodic_only",
                {"cwd": "/workspace-root/workspace-alpha"},
            )["decision"],
            "ask",
        )

    def test_5_tuned_v2_detectors_live_default_and_show_fp(self):
        # Verify `tuned` stays frozen while live default uses `tuned_v2`
        hits_frozen, _ = miner_core.evaluate_turn_text(
            "do not alter the script setup to run for last 24 hours",
            patterns=miner_core.RULESETS["tuned"],
        )
        self.assertEqual(hits_frozen, [])

        hits_v2_neg, _ = miner_core.evaluate_turn_text("do not alter the script setup to run for last 24 hours")
        self.assertEqual(hits_v2_neg[0][0], "broad_negative_guardrail_v2")

        hits_v2_pb, _ = miner_core.evaluate_turn_text("u have my linkedin profile why dont u use that.")
        self.assertEqual(hits_v2_pb[0][0], "broad_pushback_question_v2")

        # Verify --show-fp renders false-positive diagnostics cleanly
        with tempfile.TemporaryDirectory() as tmp:
            corpus_path = os.path.join(tmp, "corpus.jsonl")
            rows = [
                {"turn_id": "a:1", "workspace": "workspace-alpha", "bucket": "tuned_hit", "sample_weight": 1.0, "unwrapped_user_text": "Never create plan files, remember this.", "label": "durable_rule"},
                {"turn_id": "a:2", "workspace": "workspace-root", "bucket": "cue_near_miss", "sample_weight": 1.0, "unwrapped_user_text": "do not alter this temp file today", "label": "episodic_correction"},
            ]
            with open(corpus_path, "w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r) + "\n")
            res = subprocess.run(
                [sys.executable, os.path.join(PKG_DIR, "eval_miner.py"), "--corpus", corpus_path, "--ruleset", "tuned_v2", "--show-fp"],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0)
            self.assertIn("False positives (1):", res.stdout)
            self.assertIn("det=broad_negative_guardrail_v2", res.stdout)
            self.assertIn("[episodic_correction]", res.stdout)

    def test_6_secret_gaps_length_parity_bullets_and_detector_priority(self):
        # 1. Token-redaction gaps (sk-ant, apify_api_, JWT, URI credentials)
        for secret_text in (
            "Remember this: use sk-ant-api03-abcdef1234567890-xyz for anthropic",
            "Never commit apify_api_AbCdEfGhIjKlMnOpQrStUvWxYz123456 in code",
            "Correction: pass eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U in header",
            "Always use https://myuser:s3cr3tPass@example.com/repo instead",
        ):
            self.assertTrue(miner_core.has_secret_content(secret_text), secret_text)
            hits, rej = miner_core.evaluate_turn_text(secret_text)
            self.assertEqual(hits, [])
            self.assertTrue(rej)

        # 2. Live 301-350 char parity + multi-line bullet corrections vs drafts + detector priority
        corr_320 = "Correction: " + ("always verify partition filters before querying BigQuery tables " * 5) + "now."
        self.assertTrue(301 <= len(corr_320) <= 350, f"len={len(corr_320)}")
        bullet_corr = "Remember this:\n- Never create artifact markdown files\n- Always type plans inline"
        unprompted_bullets = "- First item in a random bullet list\n- Always verify later"
        heading_draft = "# Weekly Summary\n- Always keep this concise"
        multi_hit = "I told you earlier do not overwrite existing config files without asking"

        with tempfile.TemporaryDirectory() as tmp:
            tp = os.path.join(tmp, "transcript.jsonl")
            steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "content": "P0"},
                {"step_index": 1, "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{corr_320}\n</USER_REQUEST>"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "content": "P1"},
                {"step_index": 3, "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{bullet_corr}\n</USER_REQUEST>"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "content": "P2"},
                {"step_index": 5, "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{unprompted_bullets}\n</USER_REQUEST>"},
                {"step_index": 6, "type": "PLANNER_RESPONSE", "content": "P3"},
                {"step_index": 7, "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{heading_draft}\n</USER_REQUEST>"},
                {"step_index": 8, "type": "PLANNER_RESPONSE", "content": "P4"},
                {"step_index": 9, "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{multi_hit}\n</USER_REQUEST>"},
            ]
            with open(tp, "w", encoding="utf-8") as f:
                for s in steps:
                    f.write(json.dumps(s) + "\n")

            cands, _, _, _, _ = miner_core.extract_from_transcript_with_stats(tp, conversation_id="conv-parity")
            self.assertEqual([c["stepIndex"] for c in cands], [1, 3, 9])
            self.assertEqual(cands[2]["detector_id"], "broad_negative_guardrail_v2")


if __name__ == "__main__":
    unittest.main()
