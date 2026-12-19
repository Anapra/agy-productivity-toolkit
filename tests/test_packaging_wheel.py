#!/usr/bin/env python3
"""
Clean-Install Wheel Packaging Verification (`tests/test_packaging_wheel.py`).

Builds an actual wheel from the repository root, installs it into
a fresh isolated `venv` inside `tempfile.TemporaryDirectory()`, and runs installed
CLI entrypoints (`agy-eval-models`, `agy-routed`) from outside the source checkout to
verify `benchmarks/*.json` and `examples/*` are packaged properly.
"""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import glob
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _copy_repo_for_build(src: str, dst: str) -> None:
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns(".git", "build", "dist", "*.egg-info", ".pytest_cache", "__pycache__", ".agents", ".agy*", ".aws", ".codex", ".env*", "*.db*"),
    )


class TestCleanWheelPackaging(unittest.TestCase):
    @unittest.skipUnless(
        importlib.util.find_spec("pip") is not None and importlib.util.find_spec("setuptools") is not None,
        "Requires pip and setuptools in test environment",
    )
    def test_clean_wheel_install_includes_benchmarks_examples_and_cli_entrypoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = os.path.join(tmp, "dist")
            venv_dir = os.path.join(tmp, "venv")
            outside_cwd = os.path.join(tmp, "outside")
            os.makedirs(dist_dir, exist_ok=True)
            os.makedirs(outside_cwd, exist_ok=True)

            # Build wheel without writing egg-info/build artifacts into source tree where possible;
            # point build-base via pip wheel / temp copy of repo to keep working tree spotless.
            build_src = os.path.join(tmp, "src")
            _copy_repo_for_build(REPO_ROOT, build_src)
            wheel_build = subprocess.run(
                [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "-w", dist_dir, build_src],
                capture_output=True, text=True,
            )
            self.assertEqual(wheel_build.returncode, 0, wheel_build.stderr)

            wheels = glob.glob(os.path.join(dist_dir, "agy_productivity_toolkit-*.whl"))
            self.assertEqual(len(wheels), 1, f"Expected 1 built wheel, got: {wheels}")

            # Verify wheel archive itself bundles benchmarks/*.json and examples/*
            with zipfile.ZipFile(wheels[0], "r") as zf:
                names = set(zf.namelist())
                self.assertIn("benchmarks/tasks_v2.json", names)
                self.assertIn("benchmarks/tasks_v2_holdout.json", names)
                self.assertIn("benchmarks/routing_policy.json", names)
                self.assertTrue(any(n.endswith("/examples/run_demo.sh") for n in names), "Missing examples/run_demo.sh in wheel")
                self.assertTrue(any(n.endswith("/examples/hooks.json") for n in names), "Missing examples/hooks.json in wheel")

            # Create clean isolated venv and install wheel offline
            subprocess.run([sys.executable, "-m", "venv", venv_dir], check=True, capture_output=True, text=True)
            venv_pip = os.path.join(venv_dir, "bin", "pip")
            venv_python = os.path.join(venv_dir, "bin", "python")
            inst = subprocess.run(
                [venv_pip, "install", "--no-index", "--no-deps", wheels[0]],
                capture_output=True, text=True,
            )
            self.assertEqual(inst.returncode, 0, inst.stderr)

            # Strip AGY_ROUTING_POLICY_PATH from env so installed CLI resolves packaged defaults
            clean_env = {
                k: v for k, v in os.environ.items()
                if k not in {"AGY_ROUTING_POLICY_PATH", "PYTHONPATH"}
            }

            # Run CLI entrypoints from outside_cwd (never touching REPO_ROOT)
            r_v2 = subprocess.run(
                [os.path.join(venv_dir, "bin", "agy-eval-models"), "--suite", "v2", "--dry-run", "--json"],
                cwd=outside_cwd, env=clean_env, capture_output=True, text=True,
            )
            self.assertEqual(r_v2.returncode, 0, r_v2.stderr)
            self.assertEqual(json.loads(r_v2.stdout)["tasks_count"], 25)

            r_ho = subprocess.run(
                [os.path.join(venv_dir, "bin", "agy-eval-models"), "--suite", "holdout", "--dry-run", "--json"],
                cwd=outside_cwd, env=clean_env, capture_output=True, text=True,
            )
            self.assertEqual(r_ho.returncode, 0, r_ho.stderr)
            self.assertEqual(json.loads(r_ho.stdout)["tasks_count"], 15)

            r_route = subprocess.run(
                [os.path.join(venv_dir, "bin", "agy-routed"), "--category", "bigquery_sql", "--print-route"],
                cwd=outside_cwd, env=clean_env, capture_output=True, text=True,
            )
            self.assertEqual(r_route.returncode, 0, r_route.stderr)
            self.assertEqual(json.loads(r_route.stdout)["category"], "bigquery_sql")

            # Verify installed config helper finds packaged benchmarks & examples dirs
            r_cfg = subprocess.run(
                [
                    venv_python, "-c",
                    "from agy_toolkit import config; "
                    "assert (config.get_benchmarks_dir() / 'tasks_v2.json').is_file(); "
                    "assert (config.get_examples_dir() / 'run_demo.sh').is_file()",
                ],
                cwd=outside_cwd, env=clean_env, capture_output=True, text=True,
            )
            self.assertEqual(r_cfg.returncode, 0, r_cfg.stderr)

    @unittest.skipUnless(
        importlib.util.find_spec("pip") is not None and importlib.util.find_spec("setuptools") is not None,
        "Requires pip and setuptools in test environment",
    )
    def test_clean_wheel_hooks_and_external_runtime_state_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = os.path.join(tmp, "dist")
            venv_dir = os.path.join(tmp, "venv")
            outside_cwd = os.path.join(tmp, "outside_ws")
            cli_home = os.path.join(tmp, "cli_home")
            os.makedirs(dist_dir, exist_ok=True)
            os.makedirs(outside_cwd, exist_ok=True)
            os.makedirs(cli_home, exist_ok=True)

            build_src = os.path.join(tmp, "src")
            _copy_repo_for_build(REPO_ROOT, build_src)
            wheel_build = subprocess.run(
                [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "-w", dist_dir, build_src],
                capture_output=True, text=True,
            )
            self.assertEqual(wheel_build.returncode, 0, wheel_build.stderr)
            wheels = glob.glob(os.path.join(dist_dir, "agy_productivity_toolkit-*.whl"))
            self.assertEqual(len(wheels), 1)

            subprocess.run([sys.executable, "-m", "venv", venv_dir], check=True, capture_output=True, text=True)
            venv_pip = os.path.join(venv_dir, "bin", "pip")
            venv_python = os.path.join(venv_dir, "bin", "python")
            inst = subprocess.run([venv_pip, "install", "--no-index", "--no-deps", wheels[0]], capture_output=True, text=True)
            self.assertEqual(inst.returncode, 0, inst.stderr)

            clean_env = {
                k: v for k, v in os.environ.items()
                if k not in {"AGY_ROUTING_POLICY_PATH", "AGY_CLI_HOME", "AGY_DISABLE_HOOKS", "PYTHONPATH"}
            }
            clean_env["AGY_CLI_HOME"] = cli_home
            clean_env["AGY_WORKSPACE_ROOT"] = outside_cwd
            clean_env["AGY_SUPERVISOR_STATE_DIR"] = os.path.join(tmp, "sup_state")
            clean_env["AGENT_TELEMETRY_PATH"] = os.path.join(cli_home, "telemetry", "hooks.jsonl")
            clean_env["AGY_STOP_SYNC_ADVISORY"] = "1"

            # 1. Invoke all 4 hooks via `-m agy_toolkit.<hook>` from outside_cwd
            r_ss = subprocess.run(
                [venv_python, "-m", "agy_toolkit.universal_session_start"],
                input=json.dumps({"cwd": outside_cwd, "workspacePaths": [outside_cwd]}),
                cwd=outside_cwd, env=clean_env, capture_output=True, text=True,
            )
            self.assertEqual(r_ss.returncode, 0, r_ss.stderr)
            self.assertIn("injectSteps", json.loads(r_ss.stdout))

            r_pre = subprocess.run(
                [venv_python, "-m", "agy_toolkit.auto_approve_command"],
                input=json.dumps({
                    "cwd": outside_cwd,
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "python3 -m agy_toolkit.promote_candidate --list"}},
                }),
                cwd=outside_cwd, env=clean_env, capture_output=True, text=True,
            )
            self.assertEqual(r_pre.returncode, 0, r_pre.stderr)
            self.assertEqual(json.loads(r_pre.stdout)["decision"], "allow")

            post = subprocess.run(
                [venv_python, "-I", "-m", "agy_toolkit.post_tool_use"],
                input=json.dumps({"cwd": outside_cwd, "conversationId": "pkg-test-1",
                                  "toolCall": {"id": "a", "name": "run_command"}, "exitCode": 0}),
                cwd=outside_cwd, env=clean_env, capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(post.stdout), {})
            self.assertTrue(glob.glob(os.path.join(tmp, "sup_state", "*", "post_tool_events_*.jsonl")))
            subprocess.run([os.path.join(venv_dir, "bin", "agy-eval"), "--help"],
                           cwd=outside_cwd, env=clean_env, capture_output=True, check=True)
            tp = os.path.join(tmp, "t.jsonl")
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "content": "ok"}) + "\n")
            r_stop = subprocess.run(
                [venv_python, "-m", "agy_toolkit.universal_stop_miner"],
                input=json.dumps({"cwd": outside_cwd, "transcriptPath": tp, "conversationId": "pkg-test-1"}),
                cwd=outside_cwd, env=clean_env, capture_output=True, text=True,
            )
            self.assertEqual(r_stop.returncode, 0, r_stop.stderr)
            self.assertEqual(json.loads(r_stop.stdout)["decision"], "stop")

            # 2. Run agy-eval-models from outside_cwd
            r_eval = subprocess.run(
                [os.path.join(venv_dir, "bin", "agy-eval-models"), "--suite", "holdout", "--dry-run", "--json"],
                cwd=outside_cwd, env=clean_env, capture_output=True, text=True,
            )
            self.assertEqual(r_eval.returncode, 0, r_eval.stderr)
            self.assertEqual(json.loads(r_eval.stdout)["tasks_count"], 15)

            # 3. Verify telemetry went exclusively to tmp cli_home and site-packages/benchmarks has no history/runtime writes
            tel_file = os.path.join(cli_home, "telemetry", "hooks.jsonl")
            self.assertTrue(os.path.exists(tel_file))
            with open(tel_file, "r", encoding="utf-8") as f:
                hooks_seen = [json.loads(line)["hook"] for line in f if line.strip()]
            self.assertEqual(hooks_seen, ["SessionStart", "PreToolUse", "PostToolUse", "Stop"])

            site_pkg_check = subprocess.run(
                [
                    venv_python, "-c",
                    "from agy_toolkit import config; "
                    "import os; "
                    "assert os.path.realpath(config.get_runtime_routing_policy_path()).startswith(os.path.realpath(config.get_cli_home())); "
                    "assert not (config.get_benchmarks_dir() / 'history').exists()",
                ],
                cwd=outside_cwd, env=clean_env, capture_output=True, text=True,
            )
            self.assertEqual(site_pkg_check.returncode, 0, site_pkg_check.stderr)

    @unittest.skipUnless(
        importlib.util.find_spec("pip") is not None and importlib.util.find_spec("setuptools") is not None,
        "Requires pip and setuptools in test environment",
    )
    def test_stripped_env_honors_agy_toolkit_json_private_dir_in_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = os.path.join(tmp, "dist")
            venv_dir = os.path.join(tmp, "venv")
            fake_home = os.path.join(tmp, "home")
            ws_work = os.path.join(fake_home, "ws-work")
            priv_vault = os.path.join(fake_home, "personal-vault")
            cli_home = os.path.join(fake_home, ".gemini", "antigravity-cli")
            os.makedirs(dist_dir, exist_ok=True)
            os.makedirs(ws_work, exist_ok=True)
            os.makedirs(priv_vault, exist_ok=True)
            os.makedirs(cli_home, exist_ok=True)

            # Seed persistent non-interactive runtime config without AGY_PRIVATE_DIR in env
            with open(os.path.join(cli_home, "agy_toolkit.json"), "w", encoding="utf-8") as f:
                json.dump({"private_dir": priv_vault}, f)

            build_src = os.path.join(tmp, "src")
            _copy_repo_for_build(REPO_ROOT, build_src)
            wheel_build = subprocess.run(
                [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "-w", dist_dir, build_src],
                capture_output=True, text=True,
            )
            self.assertEqual(wheel_build.returncode, 0, wheel_build.stderr)
            wheels = glob.glob(os.path.join(dist_dir, "agy_productivity_toolkit-*.whl"))
            self.assertEqual(len(wheels), 1)

            subprocess.run([sys.executable, "-m", "venv", venv_dir], check=True, capture_output=True, text=True)
            venv_pip = os.path.join(venv_dir, "bin", "pip")
            venv_python = os.path.join(venv_dir, "bin", "python")
            inst = subprocess.run([venv_pip, "install", "--no-index", "--no-deps", wheels[0]], capture_output=True, text=True)
            self.assertEqual(inst.returncode, 0, inst.stderr)

            # Strictly stripped environment (`env -i` equivalent: only minimal PATH + HOME, NO AGY_PRIVATE_DIR)
            stripped_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": fake_home,
                "AGY_STOP_SYNC_ADVISORY": "1",
            }

            # 1. auto_approve_command blocks cross-workspace `cat` to priv_vault via agy_toolkit.json
            r_pre = subprocess.run(
                [venv_python, "-m", "agy_toolkit.auto_approve_command"],
                input=json.dumps({
                    "cwd": ws_work,
                    "toolCall": {"name": "run_command", "args": {"CommandLine": f"cat {os.path.join(priv_vault, 'notes.txt')}"}},
                }),
                cwd=ws_work, env=stripped_env, capture_output=True, text=True,
            )
            self.assertEqual(r_pre.returncode, 0, r_pre.stderr)
            self.assertEqual(json.loads(r_pre.stdout)["decision"], "force_ask")

            # 2. universal_stop_miner quarantines priv_vault without AGY_PRIVATE_DIR env var
            tp = os.path.join(tmp, "priv_transcript.jsonl")
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "content": "ok"}) + "\n")
                f.write(json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "correction: never do that again in private notes"}) + "\n")
            r_stop = subprocess.run(
                [venv_python, "-m", "agy_toolkit.universal_stop_miner"],
                input=json.dumps({"cwd": priv_vault, "transcriptPath": tp, "conversationId": "priv-stripped-1"}),
                cwd=priv_vault, env=stripped_env, capture_output=True, text=True,
            )
            self.assertEqual(r_stop.returncode, 0, r_stop.stderr)
            self.assertEqual(json.loads(r_stop.stdout)["decision"], "stop")
            self.assertFalse(os.path.exists(os.path.join(priv_vault, ".agents", "staging", "candidates.jsonl")))


if __name__ == "__main__":
    unittest.main()
