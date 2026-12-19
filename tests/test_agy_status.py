"""Regression tests for scripts/agy-status hook registration and telemetry detection."""
import tests._isolation  # noqa: F401  (flat unittest discovery)
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGY_STATUS = os.path.join(REPO_ROOT, "scripts", "agy-status")


class TestAgyStatus(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.ws = self.root / "workspace"
        self.venv = self.root / "venv"
        self.cli_home = self.home / ".gemini" / "antigravity-cli"
        self.tel_file = self.cli_home / "telemetry" / "hooks.jsonl"
        self.global_hooks = self.home / ".gemini" / "config" / "hooks.json"
        self.user_hooks = self.home / ".agents" / "hooks.json"
        self.ws_hooks = self.ws / ".agents" / "hooks.json"

        (self.home / ".gemini" / "config").mkdir(parents=True)
        (self.home / ".agents").mkdir(parents=True)
        (self.ws / ".agents").mkdir(parents=True)
        self.tel_file.parent.mkdir(parents=True)
        (self.venv / "bin").mkdir(parents=True)

        # Create executable dummy python binary
        self.py_bin = self.venv / "bin" / "python"
        self.py_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.py_bin.chmod(self.py_bin.stat().st_mode | stat.S_IXUSR)

        meta_dir = self.venv / "lib" / "python3.11" / "site-packages" / "agy_productivity_toolkit-2.1.0.dist-info"
        meta_dir.mkdir(parents=True)
        (meta_dir / "METADATA").write_text("Name: agy-productivity-toolkit\nVersion: 2.1.0\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _run_status(self, cwd: Path | None = None) -> str:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "NO_COLOR": "1",
            "AGY_VENV_DIR": str(self.venv),
            "AGY_CLI_HOME": str(self.cli_home),
            "AGY_GLOBAL_HOOKS_JSON": str(self.global_hooks),
        }
        proc = subprocess.run(
            [AGY_STATUS],
            cwd=str(cwd or self.ws),
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def _write_json(self, path: Path, data: dict):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def _write_telemetry(self, events: list[dict]):
        self.tel_file.write_text(
            "\n".join(json.dumps(e) for e in events) + "\n",
            encoding="utf-8",
        )

    def test_global_pretooluse_and_user_fallback_with_telemetry(self):
        self._write_json(
            self.global_hooks,
            {
                "global-command-auto-approver": {
                    "PreToolUse": [
                        {
                            "matcher": "run_command",
                            "hooks": [{"type": "command", "command": f"{self.py_bin} -m agy_toolkit.auto_approve_command"}],
                        }
                    ]
                }
            },
        )
        self._write_json(
            self.user_hooks,
            {
                "session-init": {"SessionStart": [{"type": "command", "command": f"{self.py_bin} -m agy_toolkit.universal_session_start"}]},
                "pattern-reinforcement": {"Stop": [{"type": "command", "command": f"{self.py_bin} -m agy_toolkit.universal_stop_miner"}]},
            },
        )
        self._write_telemetry(
            [
                {"ts": "2026-12-08T10:00:00Z", "hook": "SessionStart", "duration_ms": 120.5, "ok": True},
                {"ts": "2026-12-08T10:01:00Z", "hook": "PreToolUse", "duration_ms": 14.2, "ok": True, "decision": "allow"},
                {"ts": "2026-12-08T10:02:00Z", "hook": "Stop", "duration_ms": 95.0, "ok": True},
            ]
        )
        # Run from a workspace without its own .agents/hooks.json -> falls back to ~/.agents/hooks.json
        no_ws_hooks_dir = self.root / "plain_ws"
        no_ws_hooks_dir.mkdir()
        out = self._run_status(cwd=no_ws_hooks_dir)
        self.assertIn("PreToolUse    ✓ HOST VERIFIED (global)", out)
        self.assertIn("SessionStart  ✓ OBSERVED (user)", out)
        self.assertIn("Stop          ✓ OBSERVED (user)", out)
        self.assertNotIn("NOT REGISTERED", out)
        self.assertNotIn("DUPLICATE", out)

    def test_workspace_scope_precedence_no_false_duplicate_against_user_fallback(self):
        self._write_json(
            self.global_hooks,
            {
                "global-pre": {
                    "PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": f"{self.py_bin} -m p"}]}]
                }
            },
        )
        self._write_json(
            self.user_hooks,
            {
                "session-init": {"SessionStart": [{"type": "command", "command": f"{self.py_bin} -m s"}]},
                "pattern-reinforcement": {"Stop": [{"type": "command", "command": f"{self.py_bin} -m st"}]},
            },
        )
        self._write_json(
            self.ws_hooks,
            {
                "session-init": {"SessionStart": [{"type": "command", "command": f"{self.py_bin} -m s"}]},
                "pattern-reinforcement": {"Stop": [{"type": "command", "command": f"{self.py_bin} -m st"}]},
            },
        )
        out = self._run_status(cwd=self.ws)
        self.assertIn("PreToolUse    ● REGISTERED (global) · execution unverified", out)
        self.assertIn("SessionStart  ● REGISTERED (workspace) · execution unverified", out)
        self.assertIn("Stop          ● REGISTERED (workspace) · execution unverified", out)
        self.assertNotIn("DUPLICATE", out)
        self.assertNotIn("ATTENTION", out)

    def test_registered_unverified_vs_missing_vs_observed_unregistered_vs_path_missing(self):
        missing_bin = self.venv / "bin" / "does_not_exist"
        self._write_json(
            self.global_hooks,
            {
                "pre-ok": {
                    "PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": f"{self.py_bin} -m p"}]}]
                }
            },
        )
        self._write_json(
            self.ws_hooks,
            {
                "stop-bad": {"Stop": [{"type": "command", "command": f"{missing_bin} -m st"}]}
            },
        )
        # SessionStart is unregistered in configs, yet observed in telemetry
        self._write_telemetry(
            [{"ts": "2026-12-08T11:00:00Z", "hook": "SessionStart", "duration_ms": 50.0, "ok": True}]
        )
        out = self._run_status(cwd=self.ws)
        self.assertIn("PreToolUse    ● REGISTERED (global) · execution unverified", out)
        self.assertIn("SessionStart  ▲ OBSERVED (unregistered in checked configs)", out)
        self.assertIn("Stop          ✗ PATH MISSING (workspace)", out)
        self.assertIn("Stop executable missing", out)

        # If telemetry removed and global hooks removed, PreToolUse & SessionStart show MISSING
        self.tel_file.unlink()
        self.global_hooks.unlink()
        out2 = self._run_status(cwd=self.ws)
        self.assertIn("PreToolUse    ○ MISSING", out2)
        self.assertIn("SessionStart  ○ MISSING", out2)
        self.assertIn("PreToolUse hook is MISSING", out2)

    def test_same_file_duplicate_and_cross_file_overlap_without_false_disjoint_warning(self):
        # 1. Same-file duplicate PreToolUse (2 handlers with same matcher in global)
        self._write_json(
            self.global_hooks,
            {
                "h1": {"PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": f"{self.py_bin} -m a"}]}]},
                "h2": {"PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": f"{self.py_bin} -m b"}]}]},
            },
        )
        out_dup = self._run_status(cwd=self.ws)
        self.assertIn("DUPLICATE ×2", out_dup)
        self.assertIn("PreToolUse has 2 duplicate registrations (global:2)", out_dup)

        # 2. Disjoint matchers (run_command vs write_file) -> NO duplicate/overlap warning
        self._write_json(
            self.global_hooks,
            {
                "h1": {"PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": f"{self.py_bin} -m a"}]}]},
            },
        )
        self._write_json(
            self.ws_hooks,
            {
                "h2": {"PreToolUse": [{"matcher": "write_file", "hooks": [{"type": "command", "command": f"{self.py_bin} -m b"}]}]},
            },
        )
        out_disjoint = self._run_status(cwd=self.ws)
        self.assertIn("2 disjoint", out_disjoint)
        self.assertNotIn("DUPLICATE", out_disjoint)
        self.assertNotIn("OVERLAP", out_disjoint)
        self.assertNotIn("duplicate registrations", out_disjoint)
        self.assertNotIn("overlapping registrations", out_disjoint)

        # 3. Overlapping regex vs literal (run_command vs run_.*) -> OVERLAP warning
        self._write_json(
            self.ws_hooks,
            {
                "h2": {"PreToolUse": [{"matcher": "run_.*", "hooks": [{"type": "command", "command": f"{self.py_bin} -m b"}]}]},
            },
        )
        out_overlap = self._run_status(cwd=self.ws)
        self.assertIn("OVERLAP ×2", out_overlap)
        self.assertIn("PreToolUse has 2 potentially overlapping registrations (global:1, workspace:1)", out_overlap)

        # 4. Disabled hook block ("enabled": false) is NOT counted as duplicate
        self._write_json(
            self.ws_hooks,
            {
                "h2": {
                    "enabled": False,
                    "PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": f"{self.py_bin} -m b"}]}],
                }
            },
        )
        out_disabled = self._run_status(cwd=self.ws)
        self.assertIn("PreToolUse    ● REGISTERED (global) · execution unverified", out_disabled)
        self.assertNotIn("DUPLICATE", out_disabled)

    def test_large_telemetry_beyond_32kb_tail_still_observed(self):
        self._write_json(
            self.global_hooks,
            {
                "pre": {"PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": f"{self.py_bin} -m a"}]}]}
            },
        )
        self._write_json(
            self.ws_hooks,
            {
                "ss": {"SessionStart": [{"type": "command", "command": f"{self.py_bin} -m b"}]},
                "stop": {"Stop": [{"type": "command", "command": f"{self.py_bin} -m c"}]},
            },
        )
        events = [
            {"ts": "2026-12-08T08:00:00Z", "hook": "SessionStart", "duration_ms": 110.0, "ok": True},
            {"ts": "2026-12-08T08:05:00Z", "hook": "Stop", "duration_ms": 80.0, "ok": True},
        ]
        # Append > 64KB of PreToolUse events after SessionStart/Stop
        for i in range(600):
            events.append(
                {
                    "ts": "2026-12-08T09:00:00Z",
                    "hook": "PreToolUse",
                    "duration_ms": 10.0,
                    "ok": True,
                    "decision": "allow",
                    "rule_id": f"allow_readonly_util_{i:04d}_padding_for_size",
                }
            )
        self._write_telemetry(events)
        self.assertGreater(self.tel_file.stat().st_size, 65536)

        out = self._run_status(cwd=self.ws)
        self.assertIn("SessionStart  ✓ OBSERVED (workspace) · 2026-12-08 08:00Z", out)
        self.assertIn("Stop          ✓ OBSERVED (workspace) · 2026-12-08 08:05Z", out)
        self.assertIn("PreToolUse    ✓ HOST VERIFIED (global) · 2026-12-08 09:00Z", out)

    def test_same_home_dir_does_not_double_count_user_hooks(self):
        self._write_json(
            self.user_hooks,
            {
                "ss": {"SessionStart": [{"type": "command", "command": f"{self.py_bin} -m b"}]},
                "stop": {"Stop": [{"type": "command", "command": f"{self.py_bin} -m c"}]},
            },
        )
        out = self._run_status(cwd=self.home)
        self.assertIn("SessionStart  ● REGISTERED (user) · execution unverified", out)
        self.assertIn("Stop          ● REGISTERED (user) · execution unverified", out)
        self.assertNotIn("DUPLICATE", out)


if __name__ == "__main__":
    unittest.main()
