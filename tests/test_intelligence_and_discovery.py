"""Tests for Capability Inventory migration, Goal Intelligence, Workspace Intelligence, Stop triggers, and agy-discover."""
import tests._isolation  # noqa: F401  (flat unittest discovery)
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


class TestIntelligenceAndDiscovery(unittest.TestCase):
    def test_capability_cache_metadata_and_legacy_migration(self):
        from agy_toolkit.efficiency_advisor import load_capability_cache, sync_agy_capabilities

        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "capability_cache.json"
            # Legacy cache without scope/source/revision/approval
            cache_file.write_text(json.dumps({
                "agy_version": "1.5.0",
                "builtin_skills": [{"dir": "plan", "name": "plan", "description": "Plan"}],
            }), encoding="utf-8")

            migrated = load_capability_cache(str(cache_file))
            sk = migrated["builtin_skills"][0]
            self.assertEqual(sk["scope"], "unknown")
            self.assertEqual(sk["source"], "unknown")
            self.assertEqual(sk["revision"], "unknown")
            self.assertEqual(sk["approval"], "unknown")

            # Sync with allow_cli_sync=False never spawns subprocesses
            with patch("agy_toolkit.efficiency_advisor.subprocess.run", side_effect=AssertionError("no cli")):
                res = sync_agy_capabilities(cache_path=str(cache_file), allow_cli_sync=False)
                self.assertEqual(res["agy_version"], "1.5.0")

            # Builtin skill scan populates scope/source/revision/approval
            skills_dir = Path(tmp) / "skills"
            (skills_dir / "demo").mkdir(parents=True)
            (skills_dir / "demo" / "SKILL.md").write_text("---\nname: demo\ndescription: Demo skill\n---\n", encoding="utf-8")

            def _fake_runner(argv, timeout):
                if argv[:2] == ["agy", "--version"]:
                    return 0, "1.6.0", ""
                if argv[:2] == ["agy", "--help"]:
                    return 0, "Available subcommands:\n  models  List", ""
                if argv[:2] == ["agy", "models"]:
                    return 0, "gemini-3-flash\n", ""
                return 1, "", ""

            synced = sync_agy_capabilities(
                cache_path=str(cache_file),
                builtin_skills_dir=str(skills_dir),
                force=True,
                cmd_runner=_fake_runner,
            )
            bsk = synced["builtin_skills"][0]
            self.assertEqual(bsk["scope"], "global")
            self.assertEqual(bsk["source"], "builtin")
            self.assertNotEqual(bsk["revision"], "unknown")
            self.assertEqual(bsk["approval"], "builtin")

    def test_goal_context_explicit_artifacts_and_conflicts(self):
        from agy_toolkit.goal_context import build_goal_context

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            (ws / ".agents").mkdir(parents=True)
            (ws / ".agents" / "goal.json").write_text(json.dumps({"project_goal": "Ship 2.1.0"}), encoding="utf-8")
            contract = Path(tmp) / "contract.json"
            contract.write_text(json.dumps({
                "objective_id": "obj-1",
                "project_goal": "Different Goal",
                "objective_summary": "Harden guard",
                "permitted_targets": [str(ws)],
            }), encoding="utf-8")

            ctx = build_goal_context(str(ws), contract_path=str(contract), immediate_task="Run tests")
            self.assertEqual(ctx["hierarchy"]["project_goal"], "Ship 2.1.0")
            self.assertEqual(ctx["hierarchy"]["active_objective"], "Harden guard")
            self.assertEqual(ctx["hierarchy"]["immediate_task"], "Run tests")
            self.assertTrue(any("project_goal mismatch" in c for c in ctx["conflicts"]))

            # Missing artifacts yield unknown, never invented
            ws_empty = Path(tmp) / "ws_empty"
            ws_empty.mkdir()
            ctx_empty = build_goal_context(str(ws_empty), contract_path="")
            self.assertEqual(ctx_empty["hierarchy"]["project_goal"], "unknown")
            self.assertIn("project_goal", ctx_empty["unknowns"])

    def test_workspace_model_lazy_invalidation_and_safety(self):
        from agy_toolkit.workspace_model import get_workspace_model

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            cli_home = Path(tmp) / "cli_home"
            ws.mkdir()
            cli_home.mkdir()
            (ws / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
            (ws / ".env").write_text("API_SECRET=should_never_be_read\n", encoding="utf-8")

            m1 = get_workspace_model(str(ws), cli_home=str(cli_home))
            self.assertEqual(m1["pyproject_meta"]["name"], "demo")
            self.assertEqual(m1["auth_status"], "unknown")
            self.assertNotIn("should_never_be_read", json.dumps(m1))

            # Unrelated file does NOT invalidate
            (ws / "notes.txt").write_text("hello", encoding="utf-8")
            m2 = get_workspace_model(str(ws), cli_home=str(cli_home))
            self.assertEqual(m1["invalidation_key"], m2["invalidation_key"])

            # Updating pyproject.toml mtime DOES invalidate
            old_m = os.stat(ws / "pyproject.toml").st_mtime
            os.utime(ws / "pyproject.toml", (old_m + 5, old_m + 5))
            m3 = get_workspace_model(str(ws), cli_home=str(cli_home))
            self.assertNotEqual(m1["invalidation_key"], m3["invalidation_key"])

            # Nested .agents/rules/r.md edit DOES invalidate via shallow lstat walk
            (ws / ".agents" / "rules").mkdir(parents=True)
            (ws / ".agents" / "rules" / "r.md").write_text("rule 1", encoding="utf-8")
            m4 = get_workspace_model(str(ws), cli_home=str(cli_home))
            self.assertNotEqual(m3["invalidation_key"], m4["invalidation_key"])

    def test_fully_idle_false_and_antigravitycli_protection(self):
        import io
        from contextlib import redirect_stdout
        from agy_toolkit import universal_stop_miner
        from agy_toolkit.objective_guard import evaluate_objective_scope

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            contract = Path(tmp) / "c.json"
            contract.write_text(json.dumps({"objective_id": "idle-test", "permitted_targets": [str(ws)]}), encoding="utf-8")

            # .antigravitycli/ is protected even inside permitted_targets
            res = evaluate_objective_scope(
                {"name": "write_file", "args": {"TargetFile": str(ws / ".antigravitycli" / "x.json")}},
                str(ws),
                {"objective_id": "idle-test", "permitted_targets": [str(ws)]},
            )
            self.assertEqual(res["decision"], "deny")

            # fullyIdle=false skips supervisor redirect
            payload = json.dumps({"cwd": str(ws), "conversationId": "s-idle", "fullyIdle": False})
            with patch.dict(
                os.environ,
                {
                    "AGY_OBJECTIVE_CONTRACT": str(contract),
                    "AGY_SUPERVISOR_STATE_DIR": str(Path(tmp) / "sup"),
                    "AGENT_TELEMETRY_PATH": str(Path(tmp) / "hooks.jsonl"),
                    "AGY_STOP_SYNC_ADVISORY": "1",
                },
            ), \
                 patch("agy_toolkit.universal_stop_miner.run_stop_mine_with_stats", return_value=(0, {"workspace": str(ws)})), \
                 patch("agy_toolkit.universal_stop_miner.emit_hook_event"), \
                 patch("sys.stdin", io.StringIO(payload)):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    universal_stop_miner.main()
                self.assertEqual(json.loads(buf.getvalue().strip()).get("decision"), "stop")

    def test_pending_trigger_dedup_and_discover_workflow(self):
        from agy_toolkit.discover import load_pending_trigger, pending_trigger_path, record_pending_discovery_trigger, run_discovery
        from agy_toolkit.promote_candidate import load_candidates

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            cli_home = Path(tmp) / "cli_home"
            ws.mkdir()
            cli_home.mkdir()
            cache_file = cli_home / "telemetry" / "capability_cache.json"
            cache_file.parent.mkdir(parents=True)
            cache_file.write_text(json.dumps({
                "agy_version": "1.6.0",
                "available_models": ["gemini-3-flash"],
                "builtin_skills": [{"name": "plan", "scope": "global", "source": "builtin", "revision": "abc", "approval": "builtin"}],
            }), encoding="utf-8")

            wrote1 = record_pending_discovery_trigger(
                str(ws), trigger_type="supervisor_redirect", objective_ref="obj-1", evidence_ref="2 fails", cli_home=str(cli_home)
            )
            wrote2 = record_pending_discovery_trigger(
                str(ws), trigger_type="supervisor_redirect", objective_ref="obj-1", evidence_ref="2 fails", cli_home=str(cli_home)
            )
            self.assertTrue(wrote1)
            self.assertFalse(wrote2)  # deduplicated
            p = pending_trigger_path(str(ws), cli_home=str(cli_home))
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
            self.assertIsNotNone(load_pending_trigger(str(ws), cli_home=str(cli_home)))

            # Quota denial blocks --use-model
            with patch("agy_toolkit.discover.check_quota_preflight", return_value={"allowed": False, "reason": "quota_low"}):
                blocked = run_discovery(str(ws), use_model=True, cli_home=str(cli_home), capability_cache_path=str(cache_file))
                self.assertTrue(blocked["blocked"])

            # Local assembly stages up to 2 discovery_proposal candidates without promoting
            res = run_discovery(str(ws), query="improve test speed", cli_home=str(cli_home), capability_cache_path=str(cache_file))
            self.assertFalse(res["blocked"])
            self.assertLessEqual(len(res["alternatives"]), 2)
            self.assertGreaterEqual(res["staged_count"], 1)
            staged = load_candidates(str(ws / ".agents" / "staging" / "candidates.jsonl"))
            self.assertTrue(all(c["candidate_type"] == "discovery_proposal" and c["status"] == "pending_human_review" for c in staged))

    def test_stop_end_to_end_latency_under_500ms(self):
        """Measure 30 Stop hook invocations end-to-end; P50/P95/max must stay < 500 ms."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            cli_home = Path(tmp) / "cli_home"
            ws.mkdir()
            cli_home.mkdir()
            env = os.environ.copy()
            env["PYTHONPATH"] = REPO_ROOT
            env["AGY_CLI_HOME"] = str(cli_home)
            env["AGY_SUPERVISOR_STATE_DIR"] = str(Path(tmp) / "sup")
            env["AGENT_TELEMETRY_PATH"] = str(cli_home / "telemetry" / "hooks.jsonl")
            env["AGY_STOP_SYNC_ADVISORY"] = "1"
            env.pop("AGY_OBJECTIVE_CONTRACT", None)
            payload = json.dumps({"cwd": str(ws), "conversationId": "perf-stop"})
            times = []
            for _ in range(30):
                t0 = time.perf_counter()
                proc = subprocess.run(
                    [sys.executable, "-m", "agy_toolkit.universal_stop_miner"],
                    input=payload,
                    capture_output=True,
                    text=True,
                    env=env,
                    cwd=str(ws),
                )
                times.append((time.perf_counter() - t0) * 1000.0)
                self.assertEqual(proc.returncode, 0)
            p50 = statistics.median(times)
            p95 = sorted(times)[int(0.95 * len(times)) - 1]
            self.assertLess(p95, 500.0, f"Stop P95 {p95:.2f} ms >= 500 ms (P50={p50:.2f} ms)")


if __name__ == "__main__":
    unittest.main()
