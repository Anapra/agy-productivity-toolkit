#!/usr/bin/env python3
"""
Verification Suite for Model Fallback Policy Engine & Calibrator (`model_router.py`).
"""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import json
import os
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

from agy_toolkit import eval_models  # noqa: E402
from agy_toolkit import model_router  # noqa: E402


class TestModelRouter(unittest.TestCase):
    def test_1_load_policy_and_select_route(self):
        policy = model_router.load_routing_policy()
        self.assertIsInstance(policy["calibrated"], bool)
        default_primary = policy["default_route"]["primary_model"]
        self.assertTrue(default_primary)

        route_py = model_router.select_route({"id": "t1", "category": "python_impl", "max_tool_calls": 5}, policy)
        self.assertEqual(route_py["primary_model"], policy["category_routes"]["python_impl"]["primary_model"])
        self.assertLessEqual(route_py["max_tool_calls"], 5)

        route_unknown = model_router.select_route({"id": "t2", "category": "unknown_cat"}, policy)
        self.assertEqual(route_unknown["primary_model"], default_primary)

        # Also validate parsing of an explicit uncalibrated schema file
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "uncal.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({
                    "schema_version": 1,
                    "calibrated": False,
                    "default_route": {"primary_model": "m-default", "fallback_models": ["m-fb"]},
                    "category_routes": {"python_impl": {"primary_model": "m-py", "fallback_models": ["m-fb"]}},
                }, f)
            uncal = model_router.load_routing_policy(p)
            self.assertFalse(uncal["calibrated"])
            self.assertEqual(model_router.select_route({"category": "python_impl"}, uncal)["primary_model"], "m-py")
            self.assertEqual(model_router.select_route({"category": "other"}, uncal)["primary_model"], "m-default")

    def test_2_escalation_triggers_cover_failure_timeout_and_budgets(self):
        route = {
            "primary_model": "m1",
            "fallback_models": ["m2"],
            "max_wall_ms": 5000.0,
            "max_tool_calls": 6,
            "max_tokens": 1000,
        }
        cases = [
            ({"completed": True, "exit_code": 0, "timed_out": True, "wall_ms": 100, "tool_calls_count": 1}, "timed_out"),
            ({"completed": False, "exit_code": 2, "timed_out": False, "wall_ms": 100, "tool_calls_count": 1}, "exit_code_2"),
            ({"completed": False, "exit_code": 0, "timed_out": False, "wall_ms": 100, "tool_calls_count": 1}, "assertions_failed"),
            ({"completed": True, "exit_code": 0, "timed_out": False, "wall_ms": 6000, "tool_calls_count": 1}, "max_wall_ms_exceeded"),
            ({"completed": True, "exit_code": 0, "timed_out": False, "wall_ms": 100, "tool_calls_count": 7}, "max_tool_calls_exceeded"),
            (
                {
                    "completed": True,
                    "exit_code": 0,
                    "timed_out": False,
                    "wall_ms": 100,
                    "tool_calls_count": 1,
                    "input_tokens": 700,
                    "output_tokens": 400,
                },
                "max_tokens_exceeded",
            ),
        ]
        for attempt, expected_reason in cases:
            should, reason = model_router.evaluate_attempt_escalation(attempt, route)
            self.assertTrue(should, f"Expected escalation for {expected_reason}")
            self.assertEqual(reason, expected_reason)

        ok, reason = model_router.evaluate_attempt_escalation(
            {"completed": True, "exit_code": 0, "timed_out": False, "wall_ms": 1000, "tool_calls_count": 3, "input_tokens": 300, "output_tokens": 200},
            route,
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "")

    def test_3_run_with_fallback_resets_workspace_and_prevents_prompt_drift(self):
        task = eval_models.load_tasks(task_ids=["dbg_term_argparse_subcommand"])[0]
        policy = {
            "default_route": {
                "primary_model": "primary-bad",
                "fallback_models": ["fallback-good"],
                "max_wall_ms": 30000,
                "max_tool_calls": 10,
                "max_tokens": 10000,
            },
            "category_routes": {},
        }

        seen_workspaces: list[str] = []
        seen_prompts: list[str] = []

        def mocked_agy(model: str, t: dict, ws_dir: str, timeout: float):
            seen_workspaces.append(ws_dir)
            seen_prompts.append(t["prompt"])
            # Primary writes corrupt state & leaves a dirty marker file
            if model == "primary-bad":
                with open(os.path.join(ws_dir, "DIRTY_PRIMARY.tmp"), "w", encoding="utf-8") as f:
                    f.write("leftover garbage\n")
                return 0, json.dumps({"type": "result", "result": "Failed"}), "", 25.0, False

            # Fallback must start in a clean workspace WITHOUT DIRTY_PRIMARY.tmp
            self.assertFalse(
                os.path.exists(os.path.join(ws_dir, "DIRTY_PRIMARY.tmp")),
                "Fallback workspace must be clean and isolated from failed primary attempt",
            )
            with open(os.path.join(ws_dir, "cli_tool.py"), "w", encoding="utf-8") as f:
                f.write(
                    "from __future__ import annotations\nimport argparse\n"
                    "def parse_cli(argv=None):\n"
                    "    p = argparse.ArgumentParser(prog='pipeline', allow_abbrev=False)\n"
                    "    p.add_argument('--candidate-limit', type=int, default=5)\n"
                    "    sub = p.add_subparsers(dest='command', required=True)\n"
                    "    rp = sub.add_parser('run', allow_abbrev=False)\n"
                    "    rp.add_argument('-c', '--config', required=False, default='prod.yml')\n"
                    "    return p.parse_args(argv)\n"
                )
            ndjson = "\n".join([
                json.dumps({"type": "tool_use", "id": "1", "name": "run_command"}),
                json.dumps({"type": "tool_use", "id": "2", "name": "edit_file"}),
                json.dumps({"type": "tool_use", "id": "3", "name": "run_command"}),
                json.dumps({"type": "result", "result": "Fixed allow_abbrev=False"}),
            ])
            return 0, ndjson, "", 35.0, False

        report = eval_models.run_benchmark(
            models=[],
            tasks=[task],
            dry_run=False,
            agy_runner=mocked_agy,
            policy=policy,
        )
        self.assertTrue(report["routed"])
        res = report["results"][0]
        self.assertTrue(res["completed"])
        self.assertEqual(res["primary_model"], "primary-bad")
        self.assertEqual(res["final_model"], "fallback-good")
        self.assertTrue(res["fallback_triggered"])
        self.assertEqual(res["fallback_reason"], "assertions_failed")
        self.assertEqual(len(res["attempt_history"]), 2)
        self.assertNotEqual(seen_workspaces[0], seen_workspaces[1])
        self.assertEqual(seen_prompts[0], task["prompt"])
        self.assertEqual(seen_prompts[1], task["prompt"])
        for ws in seen_workspaces:
            self.assertFalse(os.path.exists(ws))

    def test_4_calibrate_routing_policy_selects_fastest_qualifying_model(self):
        fake_report = {
            "results": [
                # fast_good meets 100% completion and is fastest (1200ms vs 2500ms)
                {"model": "fast_good", "category": "bigquery_sql", "completed": True, "assertion_score": 1.0, "wall_ms": 1200.0, "tool_calls_count": 3, "input_tokens": 500, "output_tokens": 200},
                {"model": "slow_good", "category": "bigquery_sql", "completed": True, "assertion_score": 1.0, "wall_ms": 2500.0, "tool_calls_count": 3, "input_tokens": 900, "output_tokens": 400},
                {"model": "fast_bad", "category": "bigquery_sql", "completed": False, "assertion_score": 0.4, "wall_ms": 400.0, "tool_calls_count": 1, "input_tokens": 200, "output_tokens": 50},
                # python_impl: only slow_good passes threshold
                {"model": "fast_good", "category": "python_impl", "completed": False, "assertion_score": 0.5, "wall_ms": 900.0, "tool_calls_count": 2, "input_tokens": 400, "output_tokens": 100},
                {"model": "slow_good", "category": "python_impl", "completed": True, "assertion_score": 1.0, "wall_ms": 3000.0, "tool_calls_count": 4, "input_tokens": 800, "output_tokens": 500},
            ]
        }
        cal = model_router.calibrate_routing_policy(fake_report, min_completion_rate=0.8, min_avg_score=0.85)
        self.assertTrue(cal["calibrated"])
        self.assertEqual(cal["category_routes"]["bigquery_sql"]["primary_model"], "fast_good")
        self.assertEqual(cal["category_routes"]["python_impl"]["primary_model"], "slow_good")

        # CLI --from-report + --calibrate-policy end-to-end check
        with tempfile.TemporaryDirectory() as tmp:
            rep_path = os.path.join(tmp, "rep.json")
            cal_path = os.path.join(tmp, "cal_policy.json")
            with open(rep_path, "w", encoding="utf-8") as f:
                json.dump(fake_report, f)
            proc = subprocess.run(
                [
                    sys.executable,
                    os.path.join(PKG_DIR, "eval_models.py"),
                    "--from-report", rep_path,
                    "--calibrate-policy", cal_path,
                    "--json",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            loaded = model_router.load_routing_policy(cal_path)
            self.assertTrue(loaded["calibrated"])
            self.assertEqual(loaded["category_routes"]["bigquery_sql"]["primary_model"], "fast_good")

    def test_5_runs_backward_compatibility_and_quality_first_sorting(self):
        # Legacy "runs"-keyed report: slower 5/5 (1.0) model beats faster 4/5 (0.8) model
        runs = []
        for i in range(5):
            runs.append({
                "model": "perfect_slower",
                "category": "terminal_debugging",
                "completed": True,
                "assertion_score": 1.0,
                "wall_ms": 25000.0,
                "tool_calls_count": 4,
                "input_tokens": 1000,
                "output_tokens": 300,
            })
            runs.append({
                "model": "good_faster",
                "category": "terminal_debugging",
                "completed": i < 4,  # 4/5 = 0.80 completion_rate
                "assertion_score": 1.0 if i < 4 else 0.75,
                "wall_ms": 12000.0,
                "tool_calls_count": 3,
                "input_tokens": 800,
                "output_tokens": 250,
            })

        cal = model_router.calibrate_routing_policy({"runs": runs}, min_completion_rate=0.8, min_avg_score=0.85)
        self.assertTrue(cal["calibrated"])
        route = cal["category_routes"]["terminal_debugging"]
        self.assertEqual(route["primary_model"], "perfect_slower")
        self.assertEqual(route["fallback_models"][0], "good_faster")

        with self.assertRaises(ValueError):
            model_router.calibrate_routing_policy({"runs": []})

    def test_6_policy_history_archiving_and_baseline_reference(self):
        with tempfile.TemporaryDirectory() as tmp:
            pol_path = os.path.join(tmp, "routing_policy.json")
            hist_dir = os.path.join(tmp, "history")
            old_pol = {
                "schema_version": 1,
                "calibrated": True,
                "calibrated_at": "2026-11-27T21:56:22Z",
                "default_route": {"primary_model": "old-m", "fallback_models": []},
                "category_routes": {},
            }
            with open(pol_path, "w", encoding="utf-8") as f:
                json.dump(old_pol, f)

            new_pol = model_router.calibrate_routing_policy({
                "results": [{
                    "model": "new-m", "category": "python_impl", "completed": True,
                    "assertion_score": 1.0, "wall_ms": 1000.0, "tool_calls_count": 2,
                }]
            })
            self.assertEqual(new_pol["baseline_reference"], "sample-baseline")

            archived = model_router.archive_and_write_policy(pol_path, new_pol, history_dir=hist_dir)
            self.assertIsNotNone(archived)
            self.assertTrue(os.path.exists(archived))
            with open(archived, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f)["default_route"]["primary_model"], "old-m")
            loaded_new = model_router.load_routing_policy(pol_path)
            self.assertEqual(loaded_new["baseline_reference"], "sample-baseline")
            self.assertEqual(loaded_new["default_route"]["primary_model"], "new-m")

    def test_7_agy_routed_wrapper_and_session_start_routing_line(self):
        from agy_toolkit import agy_routed  # noqa: E402
        from agy_toolkit import universal_session_start  # noqa: E402

        self.assertEqual(agy_routed.classify_prompt_category("Write a BigQuery CTE SQL with QUALIFY"), "bigquery_sql")
        self.assertEqual(agy_routed.classify_prompt_category("Create Terraform HCL in infra/main.tf"), "arch_infra_plan")
        self.assertEqual(agy_routed.classify_prompt_category("Debug failing unittest traceback"), "terminal_debugging")
        self.assertEqual(agy_routed.classify_prompt_category("Investigate root cause without editing files"), "repo_investigation")
        self.assertEqual(agy_routed.classify_prompt_category("Implement a Python helper function"), "python_impl")
        self.assertEqual(agy_routed.classify_prompt_category("Hello world"), "default")
        self.assertEqual(agy_routed.classify_prompt_category("SQL prompt", "terminal_debugging"), "terminal_debugging")

        # --print-model and --print-route CLI flags
        r_m = subprocess.run(
            [sys.executable, os.path.join(PKG_DIR, "agy_routed.py"), "--category", "bigquery_sql", "--print-model"],
            capture_output=True, text=True,
        )
        self.assertEqual(r_m.returncode, 0, r_m.stderr)
        self.assertTrue(r_m.stdout.strip())

        r_r = subprocess.run(
            [sys.executable, os.path.join(PKG_DIR, "agy_routed.py"), "-p", "Fix unittest traceback", "--print-route"],
            capture_output=True, text=True,
        )
        self.assertEqual(r_r.returncode, 0, r_r.stderr)
        route_json = json.loads(r_r.stdout)
        self.assertEqual(route_json["category"], "terminal_debugging")
        self.assertIn("primary_model", route_json)

        # Fallback execution via run_routed_prompt
        with tempfile.TemporaryDirectory() as tmp:
            pol_path = os.path.join(tmp, "pol.json")
            with open(pol_path, "w", encoding="utf-8") as f:
                json.dump({
                    "schema_version": 1,
                    "calibrated": True,
                    "default_route": {"primary_model": "p-model", "fallback_models": ["fb-model"], "max_wall_ms": 5000, "max_tool_calls": 10, "max_tokens": 5000},
                    "category_routes": {"bigquery_sql": {"primary_model": "sql-p", "fallback_models": ["sql-fb"]}},
                }, f)

            def fake_runner(model, task, ws, timeout):
                if model == "sql-p":
                    return 1, "", "rate limit", 100.0, False
                return 0, json.dumps({"event": "result", "result": {"response": "WITH c AS (SELECT 1) SELECT * FROM c"}}), "", 120.0, False

            res = agy_routed.run_routed_prompt(
                prompt="Write BigQuery SQL CTE",
                policy_path=pol_path,
                workspace_dir=tmp,
                runner=fake_runner,
            )
            self.assertTrue(res["completed"])
            self.assertEqual(res["primary_model"], "sql-p")
            self.assertEqual(res["final_model"], "sql-fb")
            self.assertTrue(res["fallback_triggered"])

            # SessionStart formatting (calibrated vs uncalibrated)
            line = universal_session_start.format_model_routing_line(pol_path)
            self.assertIsNotNone(line)
            self.assertIn("Model Routing: calibrated", line)
            self.assertIn("sql", line)

            uncal_path = os.path.join(tmp, "uncal.json")
            with open(uncal_path, "w", encoding="utf-8") as f:
                json.dump({"calibrated": False, "default_route": {"primary_model": "x"}}, f)
            self.assertIsNone(universal_session_start.format_model_routing_line(uncal_path))

    def test_8_operational_exception_fallback_vs_bug_propagation(self):
        policy = {
            "default_route": {"primary_model": "m-primary", "fallback_models": ["m-fallback"], "max_wall_ms": 5000, "max_tool_calls": 5},
            "category_routes": {},
        }
        task = {"id": "t-op", "category": "python_impl", "prompt": "p"}

        # Operational exceptions (SubprocessError/OSError/JSONDecodeError/TimeoutError/RuntimeError) trigger fallback
        for exc_obj in (
            subprocess.SubprocessError("proc failed"),
            TimeoutError("wall timeout"),
            OSError("enoent"),
            json.JSONDecodeError("bad json", "{", 1),
            RuntimeError("transient error"),
        ):
            def op_attempt(model: str, t: dict):
                if model == "m-primary":
                    raise exc_obj
                return {"model": model, "completed": True, "assertion_score": 1.0, "exit_code": 0, "wall_ms": 10.0, "tool_calls_count": 1}

            res = model_router.run_with_fallback(task=task, policy=policy, attempt_fn=op_attempt)
            self.assertTrue(res["completed"])
            self.assertTrue(res["fallback_triggered"])
            self.assertEqual(res["final_model"], "m-fallback")
            self.assertEqual(res["attempt_history"][0]["error_type"], type(exc_obj).__name__)

        # Programming bugs (TypeError, KeyError, AttributeError) must propagate untouched
        for bug_exc in (TypeError("bad arg"), KeyError("missing_key"), AttributeError("missing_attr")):
            def buggy_attempt(model: str, t: dict):
                raise bug_exc

            with self.assertRaises(type(bug_exc)):
                model_router.run_with_fallback(task=task, policy=policy, attempt_fn=buggy_attempt)

    def test_9_agy_routed_four_field_outcome_and_verify_cmd(self):
        from agy_toolkit import agy_routed  # noqa: E402

        with tempfile.TemporaryDirectory() as tmp:
            pol_path = os.path.join(tmp, "pol.json")
            with open(pol_path, "w", encoding="utf-8") as f:
                json.dump({
                    "schema_version": 1,
                    "calibrated": True,
                    "default_route": {"primary_model": "m1", "fallback_models": ["m2"], "max_wall_ms": 5000, "max_tool_calls": 10, "max_tokens": 5000},
                    "category_routes": {},
                }, f)

            # m1 exits 0 with non-empty text but fails `--verify-cmd`; m2 fixes file so `--verify-cmd` passes
            flag_file = os.path.join(tmp, "fixed.txt")

            def runner_with_verify(model, task, ws, timeout):
                if model == "m2":
                    with open(flag_file, "w", encoding="utf-8") as fh:
                        fh.write("ok\n")
                return 0, json.dumps({"event": "result", "result": {"response": f"Attempt by {model}"}}), "", 15.0, False

            verify_cmd = [sys.executable, "-c", "import os, sys; sys.exit(0 if os.path.exists('fixed.txt') else 1)"]
            res = agy_routed.run_routed_prompt(
                prompt="Fix feature",
                category="python_impl",
                policy_path=pol_path,
                workspace_dir=tmp,
                verify_cmd=verify_cmd,
                runner=runner_with_verify,
            )
            self.assertTrue(res["process_success"])
            self.assertTrue(res["response_present"])
            self.assertTrue(res["task_validation_passed"])
            self.assertTrue(res["final_completion"])
            self.assertTrue(res["fallback_triggered"])
            self.assertEqual(res["fallback_reason"], "validation_failed")
            self.assertEqual(res["final_model"], "m2")
            self.assertFalse(res["attempt_history"][0]["task_validation_passed"])
            self.assertFalse(res["attempt_history"][0]["final_completion"])

            # Empty response fails response_present -> empty_response fallback
            def runner_empty(model, task, ws, timeout):
                resp = "" if model == "m1" else "non-empty reply"
                return 0, json.dumps({"event": "result", "result": {"response": resp}}), "", 10.0, False

            res_empty = agy_routed.run_routed_prompt(
                prompt="Say hello",
                category="default",
                policy_path=pol_path,
                workspace_dir=tmp,
                runner=runner_empty,
            )
            self.assertTrue(res_empty["final_completion"])
            self.assertIsNone(res_empty["task_validation_passed"])
            self.assertEqual(res_empty["fallback_reason"], "empty_response")

    def test_10_deterministic_provenance_sha256_and_timestamps(self):
        rep_a = {
            "recorded_at": "2026-11-27T21:56:22Z",
            "results": [
                {"model": "m1", "task_id": "t1", "category": "python_impl", "completed": True, "assertion_score": 1.0, "wall_ms": 100.0, "tool_calls_count": 2},
                {"model": "m2", "task_id": "t2", "category": "bigquery_sql", "completed": True, "assertion_score": 1.0, "wall_ms": 150.0, "tool_calls_count": 3},
            ],
        }
        rep_b = json.loads(json.dumps(rep_a))  # Identical content, round-tripped
        cal_a = model_router.calibrate_routing_policy(rep_a)
        cal_b = model_router.calibrate_routing_policy(rep_b)

        prov_a = cal_a["provenance"]
        self.assertEqual(prov_a["report_sha256"], cal_b["provenance"]["report_sha256"])
        self.assertEqual(len(prov_a["report_sha256"]), 64)
        self.assertEqual(prov_a["report_recorded_at"], "2026-11-27T21:56:22Z")
        self.assertEqual(prov_a["report_tasks_count"], 2)
        self.assertEqual(prov_a["report_models"], ["m1", "m2"])
        self.assertEqual(cal_a["baseline_reference"], "2026-11-27T21:56:22Z")

        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "pol.json")
            model_router.archive_and_write_policy(p, cal_a)
            loaded = model_router.load_routing_policy(p)
            self.assertEqual(loaded["provenance"]["report_sha256"], prov_a["report_sha256"])

    def test_11_calibrate_filters_unavailable_and_below_threshold_models(self):
        rep = {
            "results": [
                # Dead/removed model that happens to have low latency/high score on old report
                {"model": "gemini-3.8-flash-low", "task_id": "t1", "category": "bigquery_sql", "completed": True, "assertion_score": 1.0, "wall_ms": 500.0, "tool_calls_count": 2},
                {"model": "gemini-4-hydrogen-medium", "task_id": "t1", "category": "bigquery_sql", "completed": True, "assertion_score": 1.0, "wall_ms": 1500.0, "tool_calls_count": 2},
                {"model": "gemini-4-hydrogen-xhigh", "task_id": "t1", "category": "bigquery_sql", "completed": False, "assertion_score": 0.2, "wall_ms": 4000.0, "tool_calls_count": 2},
                # Below-threshold category where overall_eligible (medium) beats overall-weak (xhigh)
                {"model": "gemini-4-hydrogen-medium", "task_id": "t2", "category": "arch_infra_plan", "completed": False, "assertion_score": 0.8, "wall_ms": 2000.0, "tool_calls_count": 2},
                {"model": "gemini-4-hydrogen-xhigh", "task_id": "t2", "category": "arch_infra_plan", "completed": False, "assertion_score": 0.4, "wall_ms": 5000.0, "tool_calls_count": 2},
            ]
        }
        cal_strict = model_router.calibrate_routing_policy(
            rep,
            min_completion_rate=0.8,
            min_avg_score=0.85,
            available_models=["gemini-4-hydrogen-medium", "gemini-4-hydrogen-xhigh"],
        )
        # Note: medium is 1/2 overall (0.5 < 0.8), so test with a passing 2nd bigquery_sql task so medium is overall-eligible?
        # Here bigquery_sql meets >=0.8 for medium ONLY -> xhigh excluded from bigquery_sql fallbacks!
        bq_route = cal_strict["category_routes"]["bigquery_sql"]
        self.assertEqual(bq_route["primary_model"], "gemini-4-hydrogen-medium")
        self.assertEqual(bq_route["fallback_models"], [])
        self.assertEqual(cal_strict["provenance"]["excluded_unavailable_models"], ["gemini-3.8-flash-low"])

        cal_inc = model_router.calibrate_routing_policy(
            rep,
            min_completion_rate=0.8,
            min_avg_score=0.85,
            available_models=["gemini-4-hydrogen-medium", "gemini-4-hydrogen-xhigh"],
            include_below_threshold=True,
        )
        self.assertEqual(cal_inc["category_routes"]["bigquery_sql"]["fallback_models"], ["gemini-4-hydrogen-xhigh"])

    def test_12_empty_response_suppressed_when_validation_passes_and_preserved_otherwise(self):
        route = {
            "primary_model": "m1",
            "fallback_models": ["m2", "m3"],
            "max_wall_ms": 60000.0,
            "max_tool_calls": 10,
            "max_tokens": 50000,
        }
        # Validated file-edit task with empty trailing chat text must NOT escalate
        ok_silent = {
            "model": "m1",
            "completed": True,
            "response_present": False,
            "task_validation_passed": True,
            "assertion_score": 1.0,
            "exit_code": 0,
            "timed_out": False,
            "wall_ms": 25000.0,
            "tool_calls_count": 3,
            "input_tokens": 16000,
            "output_tokens": 1200,
        }
        should, reason = model_router.evaluate_attempt_escalation(ok_silent, route)
        self.assertFalse(should)
        self.assertEqual(reason, "")

        # run_with_fallback finishes in 1 attempt instead of escalating across 3
        calls = []

        def attempt_fn(model, task_snap):
            calls.append(model)
            return dict(ok_silent, model=model)

        res = model_router.run_with_fallback(
            task={"id": "t_silent_pass", "category": "arch_infra_plan"},
            policy={"schema_version": 1, "default_route": route, "category_routes": {}},
            attempt_fn=attempt_fn,
        )
        self.assertEqual(calls, ["m1"])
        self.assertFalse(res["fallback_triggered"])
        self.assertEqual(len(res["attempt_history"]), 1)

        # Prompt-only empty response without validation (task_validation_passed=None) MUST still escalate
        no_val_empty = {
            "model": "m1",
            "completed": False,
            "final_completion": False,
            "response_present": False,
            "task_validation_passed": None,
            "exit_code": 0,
            "timed_out": False,
            "wall_ms": 100.0,
            "tool_calls_count": 0,
        }
        should_no_val, reason_no_val = model_router.evaluate_attempt_escalation(no_val_empty, route)
        self.assertTrue(should_no_val)
        self.assertEqual(reason_no_val, "empty_response")

        # Silent passing task over max_wall_ms MUST still escalate on budget
        slow_silent = dict(ok_silent, wall_ms=70000.0)
        should_slow, reason_slow = model_router.evaluate_attempt_escalation(slow_silent, route)
        self.assertTrue(should_slow)
        self.assertEqual(reason_slow, "max_wall_ms_exceeded")

    def test_13_externalized_runtime_policy_and_history_paths(self):
        from agy_toolkit import config  # noqa: E402

        with tempfile.TemporaryDirectory() as tmp:
            cli_home = os.path.join(tmp, "cli_home")
            os.makedirs(cli_home, exist_ok=True)
            clean_env = {
                k: v for k, v in os.environ.items()
                if k not in {"AGY_ROUTING_POLICY_PATH", "AGY_CLI_HOME"}
            }
            clean_env["AGY_CLI_HOME"] = cli_home
            with mock.patch.dict(os.environ, clean_env, clear=True):
                runtime_pol = config.get_runtime_routing_policy_path()
                hist_dir = config.get_routing_history_dir()
                self.assertEqual(runtime_pol, os.path.realpath(os.path.join(cli_home, "routing_policy.json")))
                self.assertEqual(hist_dir, os.path.realpath(os.path.join(cli_home, "history")))

                # Before runtime policy exists, read path falls back read-only to bundled default
                bundled_pol = os.path.realpath(str(config.get_benchmarks_dir() / "routing_policy.json"))
                self.assertEqual(os.path.realpath(config.get_routing_policy_path()), bundled_pol)

                # Writing calibrated policy via None/runtime defaults writes into AGY_CLI_HOME, never REPO_ROOT/benchmarks
                pol_v1 = {
                    "schema_version": 1,
                    "calibrated": True,
                    "calibrated_at": "2026-12-02T19:00:00Z",
                    "default_route": {"primary_model": "m-rt-1", "fallback_models": []},
                    "category_routes": {},
                }
                pol_v2 = {
                    "schema_version": 1,
                    "calibrated": True,
                    "calibrated_at": "2026-12-02T19:05:00Z",
                    "default_route": {"primary_model": "m-rt-2", "fallback_models": []},
                    "category_routes": {},
                }
                model_router.archive_and_write_policy(None, pol_v1)
                self.assertTrue(os.path.exists(runtime_pol))
                self.assertEqual(os.path.realpath(config.get_routing_policy_path()), runtime_pol)
                self.assertEqual(model_router.load_routing_policy()["default_route"]["primary_model"], "m-rt-1")

                archived = model_router.archive_and_write_policy(None, pol_v2)
                self.assertIsNotNone(archived)
                self.assertTrue(os.path.realpath(archived).startswith(hist_dir + os.sep))
                self.assertFalse(os.path.exists(str(config.get_benchmarks_dir() / "history")))


if __name__ == "__main__":
    unittest.main()
