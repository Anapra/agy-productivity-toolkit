import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from agy_toolkit.objective_guard import (
    evaluate_objective_scope,
    load_objective_contract,
)


def _run_hook(payload: dict, env_overrides: dict | None = None) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = REPO_ROOT
    if env_overrides:
        env.update(env_overrides)
    proc = subprocess.run(
        [sys.executable, "-m", "agy_toolkit.auto_approve_command"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
    )
    assert proc.returncode == 0, f"Hook failed: {proc.stderr}"
    return json.loads(proc.stdout)


class TestObjectiveScopeGuard(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.allowed = self.tmp / "allowed"
        self.outside = self.tmp / "outside"
        self.priv = self.tmp / "private"
        self.allowed.mkdir()
        self.outside.mkdir()
        self.priv.mkdir()
        self.contract_path = self.tmp / "contract.json"

    def tearDown(self):
        self._tmp.cleanup()

    def _write_contract(self, data: dict | str):
        if isinstance(data, str):
            self.contract_path.write_text(data, encoding="utf-8")
        else:
            self.contract_path.write_text(json.dumps(data), encoding="utf-8")

    def test_1_permitted_write_and_edit(self):
        contract = {"permitted_targets": [str(self.allowed)], "expires_at": None}
        for tool in ("write_file", "edit_file"):
            res = evaluate_objective_scope(
                {"name": tool, "args": {"Path": str(self.allowed / "app.py")}},
                str(self.allowed),
                contract,
            )
            self.assertEqual(res["decision"], "allow")

    def test_2_out_of_scope_write_and_edit_denied(self):
        contract = {"permitted_targets": [str(self.allowed)], "expires_at": None}
        for tool in ("write_file", "edit_file"):
            res = evaluate_objective_scope(
                {"name": tool, "args": {"Path": str(self.outside / "other.py")}},
                str(self.allowed),
                contract,
            )
            self.assertEqual(res["decision"], "deny")

    def test_3_run_command_write_boundary(self):
        contract = {"permitted_targets": [str(self.allowed)], "expires_at": None}
        res_bad = evaluate_objective_scope(
            {"name": "run_command", "args": {"CommandLine": f"tee {self.outside / 'x.txt'}"}},
            str(self.allowed),
            contract,
        )
        self.assertEqual(res_bad["decision"], "deny")

        res_ok = evaluate_objective_scope(
            {"name": "run_command", "args": {"CommandLine": "git status"}},
            str(self.allowed),
            contract,
        )
        self.assertIsNone(res_ok)  # Defers to Phase 2 command evaluator

    def test_4_relative_traversal_and_symlink_escape(self):
        escape = self.allowed / "escape"
        escape.symlink_to(self.outside)
        contract = {"permitted_targets": [str(self.allowed)], "expires_at": None}

        res_trav = evaluate_objective_scope(
            {"name": "edit_file", "args": {"Path": "../outside/x.py"}},
            str(self.allowed),
            contract,
        )
        self.assertEqual(res_trav["decision"], "deny")

        res_sym = evaluate_objective_scope(
            {"name": "write_file", "args": {"Path": str(escape / "x.py")}},
            str(self.allowed),
            contract,
        )
        self.assertEqual(res_sym["decision"], "deny")

    def test_5_secret_paths_and_private_dir_protected(self):
        contract = {"permitted_targets": [str(self.allowed)], "expires_at": None}
        res_env = evaluate_objective_scope(
            {"name": "write_file", "args": {"Path": str(self.allowed / ".env")}},
            str(self.allowed),
            contract,
        )
        self.assertEqual(res_env["decision"], "deny")

        res_priv = evaluate_objective_scope(
            {"name": "write_file", "args": {"Path": str(self.priv / "note.md")}},
            str(self.allowed),
            contract,
            private_dir=str(self.priv),
        )
        self.assertEqual(res_priv["decision"], "deny")

    def test_6_multiple_targets_containing_prohibited(self):
        contract = {"permitted_targets": [str(self.allowed)], "expires_at": None}
        res = evaluate_objective_scope(
            {
                "name": "edit_file",
                "args": {
                    "Paths": [str(self.allowed / "ok.py"), str(self.outside / "bad.py")]
                },
            },
            str(self.allowed),
            contract,
        )
        self.assertEqual(res["decision"], "deny")

    def test_7_ambiguous_and_unresolved_paths(self):
        contract = {"permitted_targets": [str(self.allowed)], "expires_at": None}
        for args in ({}, {"Path": ""}, {"Path": None}):
            res = evaluate_objective_scope(
                {"name": "write_file", "args": args},
                str(self.allowed),
                contract,
            )
            self.assertEqual(res["decision"], "deny")

    def test_8_contract_lifecycle_active_expired_cleared(self):
        # Active
        self._write_contract({"permitted_targets": [str(self.allowed)], "expires_at": time.time() + 60})
        c, err = load_objective_contract(str(self.contract_path))
        self.assertIsNone(err)
        self.assertIsNotNone(c)

        # Expired
        self._write_contract({"permitted_targets": [str(self.allowed)], "expires_at": time.time() - 5})
        c_exp, err_exp = load_objective_contract(str(self.contract_path))
        self.assertIsNone(err_exp)
        res = evaluate_objective_scope(
            {"name": "write_file", "args": {"Path": str(self.allowed / "a.py")}},
            str(self.allowed),
            c_exp,
        )
        self.assertEqual(res["decision"], "deny")

        # Cleared
        self.contract_path.unlink()
        c_clr, err_clr = load_objective_contract(str(self.contract_path))
        self.assertIsNone(c_clr)
        self.assertIsNone(err_clr)

    def test_9_missing_or_malformed_contracts(self):
        c_miss, err_miss = load_objective_contract(str(self.tmp / "nonexistent.json"))
        self.assertIsNone(c_miss)
        self.assertIsNone(err_miss)

        self._write_contract("{bad json")
        c_bad, err_bad = load_objective_contract(str(self.contract_path))
        self.assertIsNone(c_bad)
        self.assertIsNotNone(err_bad)

        self._write_contract({"permitted_targets": "not-a-list"})
        c_bad2, err_bad2 = load_objective_contract(str(self.contract_path))
        self.assertIsNone(c_bad2)
        self.assertIsNotNone(err_bad2)

    def test_10_no_contract_phase2_regression_and_runtime_interception(self):
        # No contract -> Phase 2 behavior
        out_git = _run_hook(
            {"cwd": REPO_ROOT, "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}},
            {"AGY_OBJECTIVE_CONTRACT": ""},
        )
        self.assertEqual(out_git["decision"], "allow")

        # Active contract -> runtime PreToolUse interception for write_file, edit_file, run_command
        self._write_contract({"permitted_targets": [str(self.allowed)], "expires_at": None})
        env_ov = {"AGY_OBJECTIVE_CONTRACT": str(self.contract_path), "AGY_PRIVATE_DIR": str(self.priv)}

        prohibited = self.outside / "untouched.py"
        prohibited.write_text("original", encoding="utf-8")

        out_allow = _run_hook(
            {"cwd": str(self.allowed), "toolCall": {"name": "write_file", "args": {"Path": str(self.allowed / "ok.py")}}},
            env_ov,
        )
        self.assertEqual(out_allow["decision"], "allow")

        out_deny_edit = _run_hook(
            {"cwd": str(self.allowed), "toolCall": {"name": "edit_file", "args": {"Path": str(prohibited)}}},
            env_ov,
        )
        self.assertEqual(out_deny_edit["decision"], "deny")
        self.assertEqual(prohibited.read_text(encoding="utf-8"), "original")

        out_deny_cmd = _run_hook(
            {"cwd": str(self.allowed), "toolCall": {"name": "run_command", "args": {"CommandLine": f"cp a.txt {prohibited}"}}},
            env_ov,
        )
        self.assertEqual(out_deny_cmd["decision"], "deny")
        self.assertEqual(prohibited.read_text(encoding="utf-8"), "original")


if __name__ == "__main__":
    unittest.main()
