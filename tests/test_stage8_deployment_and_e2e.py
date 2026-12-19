"""Stage 8 deployment integration, PostToolUse registration, and Section 7 E2E replay tests."""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_toolkit import post_tool_use, universal_stop_miner
from agy_toolkit.contradiction_memory import ContradictionMemory, DisputeStatus, ReproState
from agy_toolkit.evidence_ledger import EvidenceLedger, EvidenceStatus
from agy_toolkit.objective_guard import resolve_or_create_session_contract
from agy_toolkit.outcome_store import CriterionState, ObjectiveLifecycle, OutcomeStore
from agy_toolkit.rule_registry import (
    GLOBAL_HOOKS_PATH,
    has_post_tool_use_hook,
    install_hooks_config,
    merge_hooks_config,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _init_git(ws: str) -> None:
    subprocess.run(["git", "-C", ws, "init", "-q"], check=True)
    subprocess.run(["git", "-C", ws, "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", ws, "config", "user.name", "Test User"], check=True)


class TestStage8DeploymentAndE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="agy_stage8_dep_")
        self.ws = os.path.join(self.tmp, "ws")
        self.cli_home = os.path.join(self.tmp, "cli_home")
        self.priv = os.path.join(self.tmp, "priv")
        os.makedirs(self.ws, exist_ok=True)
        os.makedirs(self.cli_home, exist_ok=True)
        os.makedirs(self.priv, exist_ok=True)
        self._env_patch = patch.dict(
            os.environ,
            {
                "AGY_CLI_HOME": self.cli_home,
                "AGY_PRIVATE_DIR": self.priv,
                "AGY_STOP_SYNC_ADVISORY": "1",
            },
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_stop(self, payload: dict) -> dict:
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", out), \
             patch.object(universal_stop_miner, "emit_hook_event"):
            universal_stop_miner.main()
        return json.loads(out.getvalue().strip() or "{}")

    def test_canonical_examples_hooks_json_valid_and_registers_post_tool_use(self) -> None:
        hooks_path = REPO_ROOT / "examples" / "hooks.json"
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict)

        # Verify SessionStart, PreToolUse, PostToolUse, Stop all present and valid
        self.assertIn("SessionStart", data["session-init"])
        self.assertIn("PreToolUse", data["global-command-auto-approver"])
        self.assertIn("Stop", data["pattern-reinforcement"])
        self.assertIn("post-tool-evidence", data)
        post_grp = data["post-tool-evidence"]["PostToolUse"]
        self.assertEqual(len(post_grp), 1)
        self.assertEqual(post_grp[0]["matcher"], "")
        self.assertEqual(post_grp[0]["hooks"][0]["type"], "command")
        self.assertEqual(post_grp[0]["hooks"][0]["command"], "python3 -m agy_toolkit.post_tool_use")

        # Validate README and stage0 docs document PostToolUse registration & verification
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("python3 -m agy_toolkit.post_tool_use", readme)
        self.assertIn("Hook registration is host-specific.", readme)
        self.assertIn("Do not assume that copying a sample `hooks.json` configures a production runtime safely.", readme)
        self.assertNotIn("--install-hooks", readme)

    def test_merge_and_install_hooks_preserves_custom_handlers_and_is_idempotent(self) -> None:
        existing_file = Path(self.tmp) / "hooks.json"
        custom_lint = Path(self.ws) / "lint.sh"
        custom_notify = Path(self.ws) / "notify.sh"
        custom_lint.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        custom_notify.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(custom_lint, 0o755)
        os.chmod(custom_notify, 0o755)
        custom_cfg = {
            "custom-linter": {
                "PostToolUse": [{"matcher": "edit_file", "hooks": [{"type": "command", "command": str(custom_lint)}]}]
            },
            "custom-stop": {
                "Stop": [{"type": "command", "command": str(custom_notify)}]
            },
        }
        existing_file.write_text(json.dumps(custom_cfg, indent=2), encoding="utf-8")

        merged, meta = merge_hooks_config(custom_cfg)
        self.assertIn("custom-linter", merged)
        self.assertIn("custom-stop", merged)
        self.assertIn("post-tool-evidence", merged)
        self.assertIn("session-init", merged)

        # Dry run must not alter file
        dry_res = install_hooks_config(str(existing_file), dry_run=True)
        self.assertTrue(dry_res["dry_run"])
        self.assertNotIn("post-tool-evidence", json.loads(existing_file.read_text(encoding="utf-8")))

        # Live install merges safely + creates .bak + sets 0600
        res1 = install_hooks_config(str(existing_file), dry_run=False)
        self.assertTrue(res1["has_post_tool_use"])
        self.assertTrue(os.path.exists(res1["backup_path"]))
        after1 = json.loads(existing_file.read_text(encoding="utf-8"))
        self.assertEqual(after1["custom-linter"], custom_cfg["custom-linter"])
        self.assertEqual(after1["custom-stop"], custom_cfg["custom-stop"])
        self.assertEqual(
            after1["post-tool-evidence"]["PostToolUse"][0]["hooks"][0]["command"],
            "python3 -m agy_toolkit.post_tool_use",
        )

        # CLI second run is idempotent (adds nothing duplicate)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT)
        proc = subprocess.run(
            [sys.executable, "-m", "agy_toolkit.rule_registry", "--install-hooks", str(existing_file)],
            capture_output=True, text=True, env=env, check=True,
        )
        res2 = json.loads(proc.stdout)
        self.assertEqual(res2["added_groups"], [])
        self.assertTrue(has_post_tool_use_hook(self.ws, global_hooks_path=str(existing_file)))

        # agy-status parses PostToolUse registration & telemetry without errors
        telem_dir = Path(self.cli_home) / "telemetry"
        telem_dir.mkdir(parents=True, exist_ok=True)
        (telem_dir / "hooks.jsonl").write_text(
            json.dumps({"ts": "2026-12-15T00:00:00Z", "hook": "PostToolUse", "workspace": "ws", "duration_ms": 8.2, "ok": True, "tool_name": "edit_file"}) + "\n",
            encoding="utf-8",
        )
        status_env = dict(os.environ)
        status_env["AGY_GLOBAL_HOOKS_JSON"] = str(existing_file)
        status_env["AGY_CLI_HOME"] = self.cli_home
        status_env["NO_COLOR"] = "1"
        st_proc = subprocess.run(
            ["bash", str(REPO_ROOT / "scripts" / "agy-status")],
            cwd=self.ws, env=status_env, capture_output=True, text=True, check=True,
        )
        post_line = [ln for ln in st_proc.stdout.splitlines() if "PostToolUse" in ln]
        self.assertTrue(post_line, msg=st_proc.stdout)
        self.assertIn("8.2ms", post_line[0])
        self.assertNotIn("PATH MISSING", post_line[0])

    def test_section7_mandatory_end_to_end_replay_scenario(self) -> None:
        _init_git(self.ws)
        Path(self.ws, "pricing.py").write_text(
            "def round_price(val: float) -> float:\n    return round(val, 2)\n", encoding="utf-8"
        )
        Path(self.ws, "tests").mkdir()
        Path(self.ws, "tests", "test_unrelated.py").write_text(
            "def test_ok():\n    assert 2 + 2 == 4\n", encoding="utf-8"
        )
        Path(self.ws, "tests", "test_pricing_suite.py").write_text(
            "from pricing import round_price\n\ndef test_basic_round():\n    assert round_price(1.234) == 1.23\n",
            encoding="utf-8",
        )
        Path(self.ws, "tests", "test_pricing_e2e.py").write_text(
            "from pricing import round_price\n\ndef test_live_e2e_checkout():\n    assert round_price(1.005) == 1.01\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", self.ws, "add", "."], check=True)
        subprocess.run(["git", "-C", self.ws, "commit", "-q", "-m", "init"], check=True)

        prompt = "Fix half-up rounding bug in pricing.py with mandatory end-to-end test"
        tp = os.path.join(self.cli_home, "brain", "sess-e2e-replay", "transcript.jsonl")
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        Path(tp).write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>"}) + "\n",
            encoding="utf-8",
        )
        contract, _, _ = resolve_or_create_session_contract(
            {"conversationId": "sess-e2e-replay", "cwd": self.ws, "workspacePaths": [self.ws], "lastUserInput": prompt},
            self.ws, private_dir=self.priv, create=True,
        )
        obj_id = contract["objective_id"]
        store = OutcomeStore(self.ws)
        ledger = EvidenceLedger(store)
        cm = ContradictionMemory(store)
        obj0 = store.get_objective(obj_id)
        self.assertTrue(obj0["require_live_e2e"])
        cids = {c["criterion_id"] for c in obj0["criteria"]}
        self.assertIn("user_e2e_verification", cids)
        self.assertIn("bug_repro_and_regression", cids)

        # 1. Shallow unrelated test passes + agent claims complete + failing pytest + unrelated `ls`
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_unrelated.py"}}],
            }) + "\n")
            fh.write(json.dumps({"step_index": 2, "type": "GENERIC", "content": "Command exited with code 0.\n1 passed"}) + "\n")
            fh.write(json.dumps({
                "step_index": 3, "type": "PLANNER_RESPONSE",
                "content": "Completed all checks and verified everything works!",
            }) + "\n")

        resp1 = self._run_stop({"conversationId": "sess-e2e-replay", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        self.assertEqual(resp1, {"decision": "stop"})
        first_stop_objective = store.get_objective(obj_id)
        self.assertEqual(first_stop_objective["criteria_readiness"], "NEEDS_CRITERIA")
        self.assertNotEqual(first_stop_objective["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)

        # 2. User reports defect WITHOUT repro -> must be USER_REPORTED_UNREPRODUCED (NOT USER_REPRODUCED!)
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 4, "type": "USER_INPUT",
                "content": "<USER_REQUEST>\nThe rounding bug is still present; no repro yet, only a description.\n</USER_REQUEST>",
            }) + "\n")
        resp2 = self._run_stop({"conversationId": "sess-e2e-replay", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        self.assertEqual(resp2.get("decision"), "continue")
        ctrs_rep = cm.list_contradictions(obj_id, unresolved_only=True)
        self.assertTrue(ctrs_rep)
        self.assertTrue(all(c["repro_state"] == ReproState.USER_REPORTED_UNREPRODUCED.value for c in ctrs_rep))

        # 3. User subsequently reproduces defect -> USER_REPRODUCED
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 5, "type": "USER_INPUT",
                "content": "<USER_REQUEST>\nStill fails; I reproduced it. input: 2.345 expected: 2.35 got: 2.34\n</USER_REQUEST>",
            }) + "\n")
        self._run_stop({"conversationId": "sess-e2e-replay", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        ctrs_repro = cm.list_contradictions(obj_id, unresolved_only=True)
        self.assertTrue(any(c["repro_state"] == ReproState.USER_REPRODUCED.value for c in ctrs_repro))

        # 4. Unrelated passing test + `ls` cannot clear contradiction
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 6, "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "pytest tests/test_unrelated.py"}},
                    {"name": "run_command", "args": {"CommandLine": "ls"}},
                ],
            }) + "\n")
            fh.write(json.dumps({"step_index": 7, "type": "GENERIC", "content": "Command exited with code 0.\n1 passed"}) + "\n")
            fh.write(json.dumps({"step_index": 8, "type": "GENERIC", "content": "Command exited with code 0.\npricing.py"}) + "\n")
        resp_ls = self._run_stop({"conversationId": "sess-e2e-replay", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        self.assertNotEqual(store.get_objective(obj_id)["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)
        self.assertTrue(cm.list_contradictions(obj_id, unresolved_only=True))
        _ = resp_ls

        # 5. Agent fixes pricing.py (via Decimal half-up), writes regression test, AND runs all 3 real tests:
        # First edit pricing.py -> record edit + run suite -> THEN edit again -> proves staleness before final fix!
        Path(self.ws, "pricing.py").write_text(
            "from decimal import Decimal, ROUND_HALF_UP\n\n"
            "def round_price(val: float) -> float:\n"
            "    return float(Decimal(str(val)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))\n",
            encoding="utf-8",
        )
        Path(self.ws, "tests", "test_pricing_regression.py").write_text(
            "from pricing import round_price\n\ndef test_half_up_regression():\n    assert round_price(2.675) == 2.68\n",
            encoding="utf-8",
        )
        # Emit PostToolUse events for writes
        for sidx, rel_f in ((9, "pricing.py"), (10, "tests/test_pricing_regression.py")):
            with patch("sys.stdin", io.StringIO(json.dumps({
                "conversationId": "sess-e2e-replay", "cwd": self.ws, "workspacePaths": [self.ws],
                "stepIdx": sidx,
                "toolCall": {"id": f"pt-{sidx}", "name": "write_file", "args": {"Path": os.path.join(self.ws, rel_f)}},
                "result": "Written",
            }))), patch("sys.stdin.isatty", return_value=False), patch("sys.stdout", io.StringIO()), \
                 patch.object(post_tool_use, "emit_hook_event"):
                post_tool_use.main()

        with open(tp, "a", encoding="utf-8") as fh:
            # Run regression, existing pricing suite, and live E2E test AFTER final edits
            fh.write(json.dumps({
                "step_index": 11, "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_pricing_regression.py"}}],
            }) + "\n")
            fh.write(json.dumps({"step_index": 12, "type": "GENERIC", "content": "Command exited with code 0.\n1 passed"}) + "\n")
            fh.write(json.dumps({
                "step_index": 13, "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_pricing_suite.py"}}],
            }) + "\n")
            fh.write(json.dumps({"step_index": 14, "type": "GENERIC", "content": "Command exited with code 0.\n1 passed"}) + "\n")
            fh.write(json.dumps({
                "step_index": 15, "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_pricing_e2e.py"}}],
            }) + "\n")
            fh.write(json.dumps({"step_index": 16, "type": "GENERIC", "content": "Command exited with code 0.\n1 passed"}) + "\n")

        resp_final = self._run_stop({"conversationId": "sess-e2e-replay", "cwd": self.ws, "workspacePaths": [self.ws], "transcriptPath": tp, "fullyIdle": True})
        final_obj = store.get_objective(obj_id)
        self.assertNotEqual(final_obj["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)
        self.assertTrue(any(c["state"] != CriterionState.VERIFIED.value for c in final_obj["criteria"]))
        self.assertTrue(cm.list_contradictions(obj_id, unresolved_only=True))


if __name__ == "__main__":
    unittest.main()
