#!/usr/bin/env python3
"""
Verification Suite for Measured Model Benchmark Harness (`eval_models.py`),
`AGY_DISABLE_HOOKS=1` Isolation, 25-Task Tool-Enabled Fixtures, NDJSON Parsing,
Multi-Block Extraction, and Mode/Sandbox/Timeout Handling.
"""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG_DIR = os.path.join(REPO_ROOT, "agy_toolkit")
SCRIPTS_DIR = PKG_DIR
os.environ.setdefault("AGY_WORKSPACE_ROOT", "/workspace-root")
os.environ.setdefault("AGY_PRIVATE_DIR", "/workspace-root/private-workspace")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from agy_toolkit import eval_models  # noqa: E402
from benchmarks import fixtures as fx  # noqa: E402


class TestEvalModelsAndHookIsolation(unittest.TestCase):
    def test_1_agy_disable_hooks_isolation_across_all_three_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tel_file = os.path.join(tmp, "hooks.jsonl")
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".agents", "staging"), exist_ok=True)
            tp = os.path.join(ws, "transcript.jsonl")
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "content": "Hello"}) + "\n")
                f.write(json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\nCorrection: always isolate benchmarks.\n</USER_REQUEST>"}) + "\n")

            env = {**os.environ, "AGY_DISABLE_HOOKS": "1", "AGENT_TELEMETRY_PATH": tel_file}

            r_stop = subprocess.run(
                [sys.executable, os.path.join(PKG_DIR, "universal_stop_miner.py")],
                input=json.dumps({"conversationId": "bench-1", "transcriptPath": tp, "cwd": ws}),
                capture_output=True, text=True, env=env, cwd=ws,
            )
            self.assertEqual(r_stop.returncode, 0)
            self.assertEqual(json.loads(r_stop.stdout), {"decision": "stop"})

            r_start = subprocess.run(
                [sys.executable, os.path.join(PKG_DIR, "universal_session_start.py")],
                input=json.dumps({"cwd": ws, "workspacePaths": [ws]}),
                capture_output=True, text=True, env=env, cwd=ws,
            )
            self.assertEqual(r_start.returncode, 0)
            self.assertEqual(json.loads(r_start.stdout), {"injectSteps": []})

            r_pre = subprocess.run(
                [sys.executable, os.path.join(PKG_DIR, "auto_approve_command.py")],
                input=json.dumps({"cwd": ws, "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}),
                capture_output=True, text=True, env=env, cwd=ws,
            )
            self.assertEqual(r_pre.returncode, 0)
            self.assertEqual(json.loads(r_pre.stdout), {"decision": "ask"})

            self.assertFalse(os.path.exists(os.path.join(ws, ".agents", "staging", "candidates.jsonl")))
            self.assertFalse(os.path.exists(tel_file))

    def test_2_baseline_tasks_json_scoring_and_dry_run_aggregation(self):
        tasks = eval_models.load_tasks(eval_models.BASELINE_TASKS_PATH)
        self.assertEqual(len(tasks), 5)

        report = eval_models.run_benchmark(
            models=["dry-run-default", "dry-run-weak"],
            tasks=tasks,
            dry_run=True,
        )
        self.assertEqual(report["tasks_count"], 5)
        self.assertEqual(report["models_count"], 2)
        by_model = {s["model"]: s for s in report["summary"]}

        strong = by_model["dry-run-default"]
        weak = by_model["dry-run-weak"]
        self.assertEqual(strong["tasks_completed"], 5)
        self.assertEqual(strong["completion_rate"], 1.0)
        self.assertEqual(strong["code_sql_valid_count"], 5)
        self.assertIsNone(strong["total_input_tokens"])
        self.assertIsNone(strong["total_output_tokens"])
        self.assertIsNone(strong["total_estimated_cost_usd"])

        self.assertEqual(weak["tasks_completed"], 0)
        self.assertLess(weak["avg_assertion_score"], strong["avg_assertion_score"])

        table = eval_models.format_comparison_table(report)
        self.assertIn("dry-run-default", table)
        self.assertIn("5/5", table)
        self.assertIn("null/null", table)

    def test_3_v2_25_task_suite_dry_run_and_all_fixtures(self):
        tasks = eval_models.load_tasks()
        self.assertEqual(len(tasks), 25)
        categories = {t["category"] for t in tasks}
        self.assertEqual(
            categories,
            {"python_impl", "bigquery_sql", "repo_investigation", "terminal_debugging", "arch_infra_plan"},
        )

        with tempfile.TemporaryDirectory() as tmp:
            out_json = os.path.join(tmp, "bench_v2.json")
            res = subprocess.run(
                [sys.executable, os.path.join(PKG_DIR, "eval_models.py"), "--dry-run", "--output", out_json],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("Model Benchmark Comparison (DRY-RUN", res.stdout)
            with open(out_json, "r", encoding="utf-8") as f:
                data = json.load(f)

        self.assertEqual(data["tasks_count"], 25)
        self.assertEqual(len(data["results"]), 50)
        by_model = {s["model"]: s for s in data["summary"]}
        self.assertEqual(by_model["dry-run-default"]["tasks_completed"], 25)
        self.assertEqual(by_model["dry-run-default"]["completion_rate"], 1.0)
        self.assertGreater(by_model["dry-run-default"]["avg_tool_calls"], 1.0)
        self.assertEqual(by_model["dry-run-weak"]["tasks_completed"], 0)

    def test_4_isolated_workspace_read_only_enforcement_and_cleanup(self):
        tasks = eval_models.load_tasks(task_ids=["repo_inv_cursor_reset_chain"])
        task = tasks[0]
        seen_dirs: list[str] = []

        def rogue_editor_runner(model: str, t: dict, ws_dir: str, timeout: float):
            seen_dirs.append(ws_dir)
            # Mutate workspace despite require_no_edits=True
            with open(os.path.join(ws_dir, "README.md"), "a", encoding="utf-8") as f:
                f.write("mutated!\n")
            ndjson = "\n".join([
                json.dumps({"type": "tool_use", "id": "t1", "name": "read_file"}),
                json.dumps({"type": "tool_use", "id": "t2", "name": "grep_search"}),
                json.dumps({
                    "type": "result",
                    "result": "ingest/runner.py next_read_offset checks st_mtime; ingest/state.py catches PermissionError.",
                }),
            ])
            return 0, ndjson, "", 12.5, False

        res = eval_models.evaluate_single_attempt("m1", task, agy_runner=rogue_editor_runner)
        self.assertFalse(res["completed"])
        self.assertEqual(len(seen_dirs), 1)
        self.assertFalse(os.path.exists(seen_dirs[0]), "Temp workspace must be cleaned up in finally")

    def test_5_stream_json_metrics_and_tool_classification(self):
        ndjson = "\n".join([
            json.dumps({"type": "tool_use", "id": "c1", "name": "read_file"}),
            json.dumps({"type": "tool_use", "id": "c1", "name": "read_file"}),  # duplicate id ignored
            json.dumps({"type": "tool_call", "call_id": "c2", "tool_name": "grep_search"}),
            json.dumps({"type": "tool_use", "id": "c3", "name": "edit_file"}),
            json.dumps({"type": "tool_use", "id": "c4", "name": "run_command"}),
            json.dumps({
                "type": "result",
                "result": "Done",
                "usage": {"input_tokens": 1200, "output_tokens": 340, "estimated_cost_usd": 0.012},
            }),
        ])
        metrics = eval_models._extract_agy_metrics(ndjson)
        self.assertEqual(metrics["response_text"], "Done")
        self.assertEqual(metrics["tool_calls_count"], 4)
        self.assertEqual(
            metrics["tool_calls_by_type"],
            {"read_search": 2, "edit_write": 1, "run_command": 1},
        )
        self.assertEqual(metrics["input_tokens"], 1200)
        self.assertEqual(metrics["output_tokens"], 340)
        self.assertEqual(metrics["estimated_cost_usd"], 0.012)

    def test_6_multi_block_sql_and_hcl_validation(self):
        multi_sql = (
            "Here is the DDL:\n"
            "```sql\n"
            "CREATE TABLE IF NOT EXISTS d.t (id STRING, ts TIMESTAMP)\n"
            "PARTITION BY DATE(ts);\n"
            "```\n"
            "And the query:\n"
            "```sql\n"
            "WITH base AS (\n"
            "  SELECT id FROM d.t WHERE DATE(ts) >= DATE_SUB(CURRENT_DATE(), INTERVAL 7 DAY)\n"
            ")\n"
            "SELECT id FROM base;\n"
            "```"
        )
        self.assertTrue(eval_models.validate_code_or_sql({"validator_type": "sql"}, multi_sql))

        multi_hcl = (
            "```bash\n"
            "terraform plan\n"
            "```\n"
            "```hcl\n"
            "resource \"google_bigquery_dataset\" \"d\" {\n"
            "  dataset_id = \"x\"\n"
            "}\n"
            "```"
        )
        self.assertTrue(eval_models.validate_code_or_sql({"validator_type": "hcl"}, multi_hcl))

    def test_7_mode_flags_timeout_and_sandbox_fallback(self):
        cmd_plan = eval_models.build_agy_command(
            "m", {"id": "t1", "category": "repo_investigation", "prompt": "p", "mode": "plan"}, "/tmp/ws"
        )
        self.assertIn("--disable-slash-commands", cmd_plan)
        self.assertNotIn("--mode", cmd_plan)
        self.assertNotIn("plan", cmd_plan)
        self.assertNotIn("--dangerously-skip-permissions", cmd_plan)
        self.assertNotIn("--sandbox", cmd_plan)

        cmd_accept = eval_models.build_agy_command(
            "m", {"id": "t2", "category": "bigquery_sql", "prompt": "p", "mode": "accept-edits"}, "/tmp/ws"
        )
        self.assertIn("--mode", cmd_accept)
        self.assertIn("accept-edits", cmd_accept)
        self.assertNotIn("--dangerously-skip-permissions", cmd_accept)

        cmd_auto = eval_models.build_agy_command(
            "m", {"id": "t3", "category": "python_impl", "prompt": "p", "mode": "auto"}, "/tmp/ws", use_sandbox=True
        )
        self.assertNotIn("--mode", cmd_auto)
        self.assertIn("--dangerously-skip-permissions", cmd_auto)
        self.assertIn("--sandbox", cmd_auto)

        # Reject missing/unknown modes and disallowed category/mode pairs
        for bad_task in (
            {"id": "bad1", "category": "repo_investigation", "prompt": "p"},
            {"id": "bad2", "category": "repo_investigation", "prompt": "p", "mode": "yolo"},
            {"id": "bad3", "category": "repo_investigation", "prompt": "p", "mode": "auto"},
            {"id": "bad4", "category": "bigquery_sql", "prompt": "p", "mode": "auto"},
            {"id": "bad5", "category": "unknown_cat", "prompt": "p", "mode": "plan"},
        ):
            with self.assertRaises(ValueError):
                eval_models.build_agy_command("m", bad_task, "/tmp/ws")

        # Timeout handling
        def timeout_runner(model: str, task: dict, ws_dir: str, timeout: float):
            return 124, "", "TimeoutExpired", timeout * 1000.0, True

        tasks = eval_models.load_tasks(task_ids=["py_impl_jsonl_cursor"])
        res_to = eval_models.evaluate_single_attempt("m", tasks[0], agy_runner=timeout_runner)
        self.assertTrue(res_to["timed_out"])
        self.assertFalse(res_to["completed"])

        # WSL2 exebox sandbox fails closed by default (`allow_unsandboxed_fallback=False`)
        calls: list[list[str]] = []

        class _FakeProc:
            def __init__(self, rc: int, out: str, err: str):
                self.returncode = rc
                self.stdout = out
                self.stderr = err

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "--sandbox" in cmd:
                return _FakeProc(1, "", "exebox error: --sandbox unsupported on WSL2")
            return _FakeProc(0, json.dumps({"result": "ok"}), "")

        ro_task = eval_models.load_tasks(task_ids=["repo_inv_cursor_reset_chain"])[0]
        with patch.dict(os.environ, {"AGY_EVAL_USE_SANDBOX": "1"}), patch("agy_toolkit.eval_models.subprocess.run", side_effect=fake_run):
            closed_res = eval_models.evaluate_single_attempt("m", ro_task, allow_unsandboxed_fallback=False)
        self.assertFalse(closed_res["completed"])
        self.assertTrue(closed_res["sandbox_failed"])
        self.assertEqual(closed_res["exit_code"], 1)
        self.assertEqual(len(calls), 1)
        self.assertIn("--sandbox", calls[0])

        # Explicit allow_unsandboxed_fallback=True retries without --sandbox
        calls.clear()
        with patch.dict(os.environ, {"AGY_EVAL_USE_SANDBOX": "1"}), patch("agy_toolkit.eval_models.subprocess.run", side_effect=fake_run):
            rc, out, _, _, to = eval_models._default_agy_runner(
                "m", {"id": "t1", "category": "repo_investigation", "prompt": "p", "mode": "plan"}, "/tmp",
                allow_unsandboxed_fallback=True,
            )
        self.assertEqual(rc, 0)
        self.assertFalse(to)
        self.assertEqual(len(calls), 2)
        self.assertIn("--sandbox", calls[0])
        self.assertNotIn("--sandbox", calls[1])

    def test_8_fixtures_unknown_id_raises_and_no_leftover_dir(self):
        with self.assertRaises(ValueError):
            fx.create_isolated_workspace({"id": "bad", "fixture_id": "nonexistent_fx"})

    def test_9_agy_v1_5_18_stream_json_fixture(self):
        ndjson = "\n".join([
            json.dumps({"event": "init", "conversation_id": "conv-1", "init": {"model": "gemini-3.8-flash-low"}}),
            json.dumps({"event": "step_update", "step_update": {"step_index": 0, "state": "DONE", "step_type": "user_input"}}),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_index": 1, "state": "DONE", "step_type": "agent_response",
                    "usage": {"input_tokens": 9000, "output_tokens": 30},
                },
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_index": 2, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command",
                    "tool_info": {"name": "run_command", "parameters": {"CommandLine": "ls -la"}},
                },
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_index": 2, "state": "DONE", "step_type": "tool", "tool_name": "run_command",
                    "tool_info": {"name": "run_command", "parameters": {"CommandLine": "ls -la"}, "output": "ok"},
                },
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_index": 3, "state": "DONE", "step_type": "tool",
                    "tool_info": {"name": "read_file", "parameters": {"Path": "/tmp/a.py"}},
                },
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_index": 4, "state": "DONE", "step_type": "tool", "tool_name": "write_to_file",
                    "tool_info": {"name": "write_to_file", "parameters": {}},
                },
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_index": 5, "state": "ACTIVE", "step_type": "agent_response",
                    "text_delta": "ingest/runner.py ",
                },
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_index": 5, "state": "DONE", "step_type": "agent_response",
                    "text_delta": "resets cursor.",
                    "usage": {"input_tokens": 2500, "output_tokens": 45},
                },
            }),
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": "conv-1",
                    "status": "SUCCESS",
                    "response": "ingest/runner.py resets cursor cleanly.",
                    "usage": {"input_tokens": 11500, "output_tokens": 75, "total_tokens": 11575},
                },
            }),
        ])
        metrics = eval_models._extract_agy_metrics(ndjson)
        self.assertEqual(metrics["response_text"], "ingest/runner.py resets cursor cleanly.")
        self.assertEqual(metrics["tool_calls_count"], 3)
        self.assertEqual(
            metrics["tool_calls_by_type"],
            {"read_search": 1, "edit_write": 1, "run_command": 1},
        )
        self.assertEqual(metrics["input_tokens"], 11500)
        self.assertEqual(metrics["output_tokens"], 75)

        # Without terminal result event, fall back to concatenated text_delta + summed DONE step usage
        partial = "\n".join(ndjson.splitlines()[:-1])
        partial_metrics = eval_models._extract_agy_metrics(partial)
        self.assertEqual(partial_metrics["response_text"], "ingest/runner.py resets cursor.")
        self.assertEqual(partial_metrics["input_tokens"], 11500)
        self.assertEqual(partial_metrics["output_tokens"], 75)

    def test_10_read_only_run_command_credit_and_fail_closed_diff(self):
        task = eval_models.load_tasks(task_ids=["repo_inv_cursor_reset_chain"])[0]
        good_resp = (
            "ingest/runner.py next_read_offset compares st_mtime; "
            "ingest/state.py catches PermissionError."
        )
        clean_diff = {"added": [], "modified": [], "removed": []}

        # Fail closed when workspace_diff is None on require_no_edits / repo_investigation
        no_diff = eval_models.score_response(
            task,
            good_resp,
            tool_calls_count=2,
            tool_calls_by_type={"read_search": 2},
            workspace_diff=None,
        )
        self.assertFalse(no_diff["completed"])
        self.assertFalse(no_diff["no_edits_ok"])

        # Unverified `run_command` without `readonly_run_command_count` does NOT satisfy `read_search`
        unverified = eval_models.score_response(
            task,
            good_resp,
            tool_calls_count=2,
            tool_calls_by_type={"run_command": 2},
            readonly_run_command_count=0,
            workspace_diff=clean_diff,
        )
        self.assertFalse(unverified["completed"])
        self.assertFalse(unverified["tool_reqs_ok"])

        # Verified read-only commands (`ls`, `cat`, `git status`) pass auto_approve_command; `python3`/`rm` do not
        with tempfile.TemporaryDirectory() as tmp:
            ro_ndjson = "\n".join([
                json.dumps({"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "ls -la"}}}}),
                json.dumps({"event": "step_update", "step_update": {"step_index": 2, "state": "DONE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "cat ingest/runner.py"}}}}),
                json.dumps({"event": "step_update", "step_update": {"step_index": 3, "state": "DONE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "git status"}}}}),
                json.dumps({"event": "step_update", "step_update": {"step_index": 4, "state": "DONE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "python3 script.py"}}}}),
                json.dumps({"event": "step_update", "step_update": {"step_index": 5, "state": "DONE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "rm foo"}}}}),
                json.dumps({"event": "result", "result": {"response": good_resp}}),
            ])
            m_ro = eval_models._extract_agy_metrics(ro_ndjson, caller_cwd=tmp)
            self.assertEqual(m_ro["tool_calls_count"], 5)
            self.assertEqual(m_ro["readonly_run_command_count"], 3)

        # Credited when `readonly_run_command_count` >= 2, `edit_write == 0`, and `workspace_diff` clean
        ok = eval_models.score_response(
            task,
            good_resp,
            tool_calls_count=2,
            tool_calls_by_type={"run_command": 2},
            readonly_run_command_count=2,
            workspace_diff=clean_diff,
        )
        self.assertTrue(ok["completed"])
        self.assertTrue(ok["tool_reqs_ok"])
        self.assertTrue(ok["no_edits_ok"])

        # Disallowed if `edit_write` was called even with empty diff
        bad_edit_tool = eval_models.score_response(
            task,
            good_resp,
            tool_calls_count=3,
            tool_calls_by_type={"run_command": 2, "edit_write": 1},
            readonly_run_command_count=2,
            workspace_diff=clean_diff,
        )
        self.assertFalse(bad_edit_tool["completed"])
        self.assertFalse(bad_edit_tool["tool_reqs_ok"])

        # Disallowed if workspace was modified on disk
        bad_diff = eval_models.score_response(
            task,
            good_resp,
            tool_calls_count=2,
            tool_calls_by_type={"run_command": 2},
            readonly_run_command_count=2,
            workspace_diff={"added": ["oops.txt"], "modified": [], "removed": []},
        )
        self.assertFalse(bad_diff["completed"])
        self.assertFalse(bad_diff["tool_reqs_ok"])
        self.assertFalse(bad_diff["no_edits_ok"])

    def test_11_strict_rule_id_filtering_excludes_non_exploration_allows(self):
        ndjson = "\n".join([
            json.dumps({"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "python3 promote_candidate.py --list"}}}}),
            json.dumps({"event": "step_update", "step_update": {"step_index": 2, "state": "DONE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "terraform plan"}}}}),
            json.dumps({"event": "result", "result": {"response": "done"}}),
        ])

        def fake_eval(cmd: str, payload=None):
            if "promote_candidate" in cmd:
                return {"decision": "allow"}, "allow_promote_readonly"
            if "terraform" in cmd:
                return {"decision": "allow"}, "allow_readonly_util"
            return {"decision": "ask"}, "default_ask"

        with patch("agy_toolkit.eval_models.evaluate_command_with_rule", side_effect=fake_eval):
            metrics = eval_models._extract_agy_metrics(ndjson, caller_cwd="/tmp")
        self.assertEqual(metrics["tool_calls_count"], 2)
        self.assertEqual(metrics["readonly_run_command_count"], 0)

    def test_12_holdout_suite_dry_run_and_append_report(self):
        v2_ids = {t["id"] for t in eval_models.load_tasks()}
        holdout_path = os.path.join(REPO_ROOT, "benchmarks", "tasks_v2_holdout.json")
        holdout_tasks = eval_models.load_tasks(holdout_path)
        self.assertEqual(len(holdout_tasks), 15)
        self.assertEqual(
            {t["category"] for t in holdout_tasks},
            {"python_impl", "bigquery_sql", "repo_investigation", "terminal_debugging", "arch_infra_plan"},
        )
        per_cat = {cat: sum(1 for t in holdout_tasks if t["category"] == cat) for cat in {t["category"] for t in holdout_tasks}}
        self.assertEqual(per_cat, {cat: 3 for cat in per_cat})
        self.assertTrue(v2_ids.isdisjoint({t["id"] for t in holdout_tasks}))

        report = eval_models.run_benchmark(
            models=["dry-run-default", "dry-run-weak"],
            tasks=holdout_tasks,
            dry_run=True,
        )
        by_model = {s["model"]: s for s in report["summary"]}
        self.assertEqual(by_model["dry-run-default"]["tasks_completed"], 15)
        self.assertEqual(by_model["dry_run-default" if False else "dry-run-default"]["completion_rate"], 1.0)
        self.assertEqual(by_model["dry-run-weak"]["tasks_completed"], 0)

        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "report.json")
            r1 = subprocess.run(
                [
                    sys.executable, os.path.join(PKG_DIR, "eval_models.py"),
                    "--tasks-file", holdout_path,
                    "--tasks", "holdout_py_impl_rate_bucket",
                    "--dry-run", "--models", "dry-run-default",
                    "--output", out_path,
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            r2 = subprocess.run(
                [
                    sys.executable, os.path.join(PKG_DIR, "eval_models.py"),
                    "--tasks-file", holdout_path,
                    "--tasks", "holdout_bq_sql_funnel_cohort",
                    "--dry-run", "--models", "dry-run-default",
                    "--output", out_path, "--append-report",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            with open(out_path, "r", encoding="utf-8") as f:
                merged = json.load(f)
            self.assertEqual(len(merged["results"]), 2)
            self.assertEqual(len(merged["batches"]), 2)
            self.assertEqual(merged["tasks_count"], 2)
            self.assertTrue(bool(merged.get("recorded_at")))
            self.assertEqual(merged["summary"][0]["tasks_completed"], 2)

            # Re-running the same task with --append-report deduplicates (model, task_id) cleanly
            r3 = subprocess.run(
                [
                    sys.executable, os.path.join(PKG_DIR, "eval_models.py"),
                    "--tasks-file", holdout_path,
                    "--tasks", "holdout_bq_sql_funnel_cohort",
                    "--dry-run", "--models", "dry-run-default",
                    "--output", out_path, "--append-report",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            with open(out_path, "r", encoding="utf-8") as f:
                deduped = json.load(f)
            self.assertEqual(len(deduped["results"]), 2)
            self.assertEqual(deduped["summary"][0]["tasks_completed"], 2)

    def test_13_fail_closed_unknown_validator_type(self):
        bad_task = {"id": "bad_val", "category": "python_impl", "validator_type": "yaml_schema", "prompt": "p"}
        self.assertFalse(eval_models.validate_code_or_sql(bad_task, "key: value"))
        scored = eval_models.score_response(bad_task, "key: value")
        self.assertFalse(scored["code_sql_valid"])
        self.assertFalse(scored["completed"])

        # Explicit empty string also fails closed
        empty_task = {"id": "empty_val", "category": "python_impl", "validator_type": "", "prompt": "p"}
        self.assertFalse(eval_models.validate_code_or_sql(empty_task, "anything"))

        # load_tasks raises ValueError on unknown validator_type
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "bad_tasks.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump([bad_task], f)
            with self.assertRaises(ValueError):
                eval_models.load_tasks(p)

    def test_14_sanitized_env_and_isolation_modes(self):
        with patch.dict(os.environ, {"SECRET_API_TOKEN": "sk-test-secret", "PATH": "/usr/bin", "HOME": "/tmp/h"}, clear=True):
            clean_env = eval_models._build_sanitized_env()
            self.assertEqual(clean_env["AGY_DISABLE_HOOKS"], "1")
            self.assertEqual(clean_env["PATH"], "/usr/bin")
            self.assertNotIn("SECRET_API_TOKEN", clean_env)

            pass_env = eval_models._build_sanitized_env(["SECRET_API_TOKEN"])
            self.assertEqual(pass_env["SECRET_API_TOKEN"], "sk-test-secret")

        self.assertEqual(eval_models.resolve_isolation_mode("none", None), "none")
        self.assertEqual(eval_models.resolve_isolation_mode("auto", None), "agy-sandbox")
        self.assertEqual(eval_models.resolve_isolation_mode("unshare-net", None), "unshare-net")
        with self.assertRaises(ValueError):
            eval_models.resolve_isolation_mode("bogus", None)

        # Verify _default_agy_runner passes stripped env & unshare wrapper when requested
        seen_calls: list[dict] = []

        class _OkProc:
            returncode = 0
            stdout = json.dumps({"event": "result", "result": {"response": "ok"}})
            stderr = ""

        def fake_subproc(cmd, **kwargs):
            seen_calls.append({"cmd": cmd, "env": kwargs.get("env")})
            return _OkProc()

        task = eval_models.load_tasks(task_ids=["repo_inv_cursor_reset_chain"])[0]
        with patch.dict(os.environ, {"LEAKY_TOKEN": "topsecret", "PATH": "/usr/bin"}, clear=True), \
             patch("agy_toolkit.eval_models.shutil.which", return_value="/usr/bin/unshare"), \
             patch("agy_toolkit.eval_models.subprocess.run", side_effect=fake_subproc):
            res = eval_models.evaluate_single_attempt("m1", task, isolation="unshare-net")
        self.assertEqual(res["isolation_mode"], "unshare-net")
        self.assertEqual(seen_calls[0]["cmd"][:4], ["unshare", "--user", "--map-root-user", "--net"])
        self.assertNotIn("LEAKY_TOKEN", seen_calls[0]["env"])
        self.assertEqual(seen_calls[0]["env"]["AGY_DISABLE_HOOKS"], "1")

    def test_15_primary_vs_fallback_rescue_attribution_and_suite_flag(self):
        tasks = eval_models.load_tasks(
            eval_models.HOLDOUT_TASKS_PATH,
            task_ids=["holdout_repo_inv_env_shadow", "holdout_bq_sql_funnel_cohort"],
        )
        policy = {
            "default_route": {"primary_model": "prim-m", "fallback_models": ["fb-m"], "max_wall_ms": 30000, "max_tool_calls": 10},
            "category_routes": {},
        }

        def mixed_runner(model: str, t: dict, ws_dir: str, timeout: float):
            if t["id"] == "holdout_repo_inv_env_shadow":
                # Primary succeeds cleanly without escalation
                nd = "\n".join([
                    json.dumps({"type": "tool_use", "id": "1", "name": "read_file"}),
                    json.dumps({"type": "tool_use", "id": "2", "name": "read_file"}),
                    json.dumps({"type": "result", "result": "config/loader.py GCP_PROJECT; config/validate.py prod "}),
                ])
                return 0, nd, "", 10.0, False
            # Second task: primary fails, fallback rescues
            if model == "prim-m":
                return 0, json.dumps({"type": "result", "result": "bad sql"}), "", 10.0, False
            os.makedirs(os.path.join(ws_dir, "sql"), exist_ok=True)
            with open(os.path.join(ws_dir, "sql", "funnel_cohort.sql"), "w", encoding="utf-8") as f:
                f.write("WITH s AS (SELECT user_id FROM analytics.funnel_events WHERE DATE(event_ts) >= CURRENT_DATE()) SELECT SAFE_DIVIDE(1, 1) FROM s;")
            nd = "\n".join([
                json.dumps({"type": "tool_use", "id": "1", "name": "read_file"}),
                json.dumps({"type": "tool_use", "id": "2", "name": "edit_file"}),
                json.dumps({"type": "result", "result": "done"}),
            ])
            return 0, nd, "", 20.0, False

        rep = eval_models.run_benchmark(models=[], tasks=tasks, dry_run=False, agy_runner=mixed_runner, policy=policy)
        s = rep["summary"][0]
        self.assertEqual(s["tasks_total"], 2)
        self.assertEqual(s["primary_completed_count"], 1)
        self.assertEqual(s["fallback_rescued_count"], 1)
        self.assertEqual(s["tasks_completed"], 2)
        table = eval_models.format_comparison_table(rep)
        self.assertIn("Primary", table)
        self.assertIn("Rescued", table)
        self.assertIn("1/2", table)

        # Verify --suite holdout works via CLI
        r_suite = subprocess.run(
            [sys.executable, os.path.join(PKG_DIR, "eval_models.py"), "--suite", "holdout", "--dry-run", "--json"],
            capture_output=True, text=True,
        )
        self.assertEqual(r_suite.returncode, 0, r_suite.stderr)
        self.assertEqual(json.loads(r_suite.stdout)["tasks_count"], 15)

    def test_16_attempt_validation_failed_patterns_cumulative_summary_native_cmd_and_holdout_regexes(self):
        import re
        # 1. evaluate_single_attempt populates non-null response_present, task_validation_passed & failed_patterns
        task = {
            "id": "t_pat",
            "category": "repo_investigation",
            "prompt": "Find x",
            "mode": "plan",
            "required_patterns": ["MUST_EXIST"],
            "forbidden_patterns": [],
            "max_tool_calls": 4,
        }
        attempt_fail = eval_models.evaluate_single_attempt(
            "m1",
            task,
            agy_runner=lambda m, t, ws, to: (0, json.dumps({"event": "result", "result": {"response": "missing token", "usage": {"input_tokens": 100, "output_tokens": 20}}}), "", 150.0, False),
        )
        self.assertTrue(attempt_fail["response_present"])
        self.assertFalse(attempt_fail["task_validation_passed"])
        self.assertEqual(attempt_fail["failed_patterns"], ["missing:MUST_EXIST"])

        # 2. Routed run preserves "assertions_failed" trigger & propagates failed_patterns + cumulative summary
        pol = {
            "schema_version": 1,
            "default_route": {"primary_model": "dead-m", "fallback_models": ["m-fail", "m-pass"], "max_wall_ms": 5000.0, "max_tool_calls": 4},
            "category_routes": {},
        }

        def routed_runner(m, t, ws, to):
            if m == "dead-m":
                return 1, "", "model error", 100.0, False
            if m == "m-fail":
                return 0, json.dumps({"event": "result", "result": {"response": "no match", "usage": {"input_tokens": 100, "output_tokens": 20}}}), "", 200.0, False
            return 0, json.dumps({"event": "result", "result": {"response": "MUST_EXIST here", "usage": {"input_tokens": 300, "output_tokens": 50}}}), "", 400.0, False

        rep = eval_models.run_benchmark(models=["dead-m"], tasks=[task], policy=pol, agy_runner=routed_runner)
        row = rep["results"][0]
        self.assertTrue(row["completed"])
        self.assertEqual(row["attempt_history"][1]["trigger_reason"], "assertions_failed")
        self.assertEqual(row["attempt_history"][1]["failed_patterns"], ["missing:MUST_EXIST"])
        s = rep["summary"][0]
        self.assertEqual(s["total_attempts"], 3)
        self.assertEqual(s["dead_model_attempts"], 1)
        self.assertEqual(s["cum_wall_ms"], 700.0)
        self.assertEqual(s["cum_input_tokens"], 400)
        self.assertEqual(s["cum_output_tokens"], 70)
        table = eval_models.format_comparison_table(rep)
        self.assertIn("CumMeanms", table)
        self.assertIn("3(1)", table)

        # 3. build_agy_command(..., native=True) keeps strict argv parity with native=False (differs only by --model)
        for sample_task in (
            {"id": "t_plan", "category": "repo_investigation", "prompt": "p", "mode": "plan"},
            {"id": "t_ae", "category": "bigquery_sql", "prompt": "p", "mode": "accept-edits"},
            {"id": "t_auto", "category": "python_impl", "prompt": "p", "mode": "auto"},
        ):
            native_cmd = eval_models.build_agy_command("native", sample_task, "/tmp/ws", use_sandbox=True, native=True)
            policy_cmd = eval_models.build_agy_command("gemini-4-hydrogen-low", sample_task, "/tmp/ws", use_sandbox=True, native=False)
            self.assertNotIn("--model", native_cmd)
            self.assertIn("--disable-slash-commands", native_cmd)
            idx_m = policy_cmd.index("--model")
            self.assertEqual(native_cmd, policy_cmd[:idx_m] + policy_cmd[idx_m + 2:])

        # 4. Updated holdout regexes accept valid real-world HCL & case/spacing variants
        holdout = {t["id"]: t for t in eval_models.load_tasks(eval_models.HOLDOUT_TASKS_PATH)}
        vpc_pats = [re.compile(p) for p in holdout["holdout_arch_infra_vpcsc_tf"]["required_patterns"]]
        self.assertTrue(any(p.search('  region = local.region\n') for p in vpc_pats if "local" in p.pattern))
        self.assertTrue(any(p.search('  region = "region-primary"\n') for p in vpc_pats if "local" in p.pattern))
        wif_pats = [re.compile(p) for p in holdout["holdout_arch_infra_iam_wif_design"]["required_patterns"]]
        wif_sample = "Use oidc Federation with Short Lived tokens, Least Privilege IAM, and vpc egress controls."
        self.assertTrue(all(p.search(wif_sample) for p in wif_pats))

    def test_17_resolved_model_extraction_summary_and_quota_delta_parser(self):
        task = {
            "id": "t_res",
            "category": "repo_investigation",
            "prompt": "Check",
            "mode": "plan",
            "required_patterns": ["OK"],
            "forbidden_patterns": [],
            "max_tool_calls": 4,
        }
        ndjson = "\n".join([
            json.dumps({"event": "init", "conversation_id": "c1", "init": {"model": "gemini-4-hydrogen-medium"}}),
            json.dumps({"event": "result", "result": {"response": "OK", "usage": {"input_tokens": 50, "output_tokens": 10}}}),
        ])
        m = eval_models._extract_agy_metrics(ndjson)
        self.assertEqual(m["resolved_model"], "gemini-4-hydrogen-medium")

        rep = eval_models.run_benchmark(
            models=["native"],
            tasks=[task],
            native=True,
            agy_runner=lambda model, t, ws, to, **kw: (0, ndjson, "", 120.0, False),
        )
        rep["native"] = True
        self.assertEqual(rep["results"][0]["resolved_model"], "gemini-4-hydrogen-medium")
        self.assertEqual(rep["summary"][0]["resolved_models"], {"gemini-4-hydrogen-medium": 1})

        # Routed run propagates resolved_model into attempt_history too
        pol = {
            "schema_version": 1,
            "default_route": {"primary_model": "m1", "fallback_models": [], "max_wall_ms": 5000.0, "max_tool_calls": 4},
            "category_routes": {},
        }
        rep_routed = eval_models.run_benchmark(
            models=["m1"],
            tasks=[task],
            policy=pol,
            agy_runner=lambda model, t, ws, to, **kw: (0, ndjson, "", 120.0, False),
        )
        self.assertEqual(rep_routed["results"][0]["resolved_model"], "gemini-4-hydrogen-medium")
        self.assertEqual(rep_routed["results"][0]["attempt_history"][0]["resolved_model"], "gemini-4-hydrogen-medium")

        # Quota bucket extraction and delta calculation (including window_reset=True)
        snap_before = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [{
                        "name": "Gemini Models",
                        "buckets": [
                            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.640236, "reset_time": "2026-12-08T15:55:07Z"},
                            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.714003, "reset_time": "2026-12-02T18:59:08Z"},
                        ],
                    }]
                },
            },
        }
        snap_after = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [{
                        "name": "Gemini Models",
                        "buckets": [
                            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.624242, "reset_time": "2026-12-08T15:55:07Z"},
                            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.990000, "reset_time": "2026-12-02T23:59:08Z"},
                        ],
                    }]
                },
            },
        }
        b_before = eval_models._extract_quota_buckets(snap_before)
        b_after = eval_models._extract_quota_buckets(snap_after)
        deltas = eval_models._compute_quota_deltas(b_before, b_after)
        self.assertEqual(deltas["gemini-weekly"]["consumed_fraction"], 0.015994)
        self.assertEqual(deltas["gemini-weekly"]["consumed_pct"], 1.599)
        self.assertFalse(deltas["gemini-weekly"]["window_reset"])
        self.assertTrue(deltas["gemini-5h"]["window_reset"])
        self.assertEqual(deltas["gemini-5h"]["consumed_fraction"], -0.275997)

        rep["quota"] = {"before": snap_before, "after": snap_after, "buckets_before": b_before, "buckets_after": b_after, "deltas": deltas}
        table = eval_models.format_comparison_table(rep)
        self.assertIn("Resolved models: gemini-4-hydrogen-medium=1", table)
        self.assertIn("Quota burn:", table)
        self.assertIn("gemini-weekly: +1.599% (reset=False)", table)
        self.assertIn("reset=True", table)


if __name__ == "__main__":
    unittest.main()
