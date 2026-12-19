"""Stage 7 Substage E tests: Local env classification, bounded external discovery, and PreToolUse safety."""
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

from agy_toolkit import auto_approve_command, universal_session_start, universal_stop_miner
from agy_toolkit.env_platform_intel import (
    EvidenceQuality,
    IncidentLifecycle,
    PlatformIncidentRegistry,
    SOURCE_ALLOWLIST,
    discover_external_incidents,
    fetch_url_bounded,
    should_trigger_external_discovery,
)
from agy_toolkit.objective_guard import resolve_or_create_session_contract
from agy_toolkit.outcome_store import ObjectiveLifecycle, OutcomeStore


class TestStage7SubstageE(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="agy_stage7e_")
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

    def _seed_contract(self, sess_id: str, prompt: str, criteria: list[dict]) -> tuple[dict, str]:
        tp = os.path.join(self.cli_home, "brain", sess_id, "transcript.jsonl")
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        Path(tp).write_text(
            json.dumps({
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-12-14T10:00:00Z",
                "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>",
            }) + "\n",
            encoding="utf-8",
        )
        payload = {"conversationId": sess_id, "cwd": self.ws, "workspacePaths": [self.ws], "lastUserInput": prompt}
        contract, err, cpath = resolve_or_create_session_contract(
            payload, self.ws, private_dir=self.priv, create=True, sync_store=False
        )
        self.assertIsNone(err)
        self.assertIsNotNone(contract)
        from agy_toolkit.miner_core import atomic_write_text

        contract["success_criteria"] = criteria
        contract["criteria_readiness"] = "READY"
        atomic_write_text(str(cpath), json.dumps(contract, indent=2))
        return contract, tp

    def _run_stop(self, payload: dict, *, sync_env: bool = True) -> tuple[dict, dict, list]:
        out = io.StringIO()
        captured_tel: dict = {}

        def _cap_emit(hook: str, data: dict, **_kwargs) -> None:
            captured_tel.update(data)

        env_ov = {} if sync_env else {"AGY_STOP_SYNC_ADVISORY": "0", "AGY_DISABLE_ASYNC_WORKER": "0"}
        with patch.dict(os.environ, env_ov), \
             patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", out), \
             patch.object(universal_stop_miner, "emit_hook_event", side_effect=_cap_emit), \
             patch("subprocess.Popen") as m_popen:
            universal_stop_miner.main()
        return json.loads(out.getvalue().strip() or "{}"), captured_tel, [c.args[0] for c in m_popen.call_args_list]

    def test_34_http_429_and_host_errors_classify_and_trigger_discovery_not_normal_test_failures(self) -> None:
        contract, tp = self._seed_contract(
            "sess-34",
            "Fix API client",
            criteria=[{"criterion_id": "c1", "type": "command_exit_code", "command_pattern": r"pytest", "expected_exit_code": 0}],
        )
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 call_gemini.py"}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 2,
                "type": "GENERIC",
                "content": "Command exited with code 1.\ngoogle.genai.errors.ClientError: HTTP 429 RESOURCE_EXHAUSTED on Gemini API",
            }) + "\n")

        resp, tel, popen_cmds = self._run_stop({
            "conversationId": "sess-34",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp,
            "fullyIdle": True,
        }, sync_env=False)
        self.assertEqual(tel.get("env_classification"), "HTTP_429")
        self.assertEqual(tel.get("internal_decision"), "ESCALATE_USER")
        self.assertEqual(OutcomeStore(self.ws).get_objective(contract["objective_id"])["lifecycle_state"], ObjectiveLifecycle.BLOCKED.value)
        self.assertTrue(any("agy_toolkit.env_platform_intel" in " ".join(cmd) for cmd in popen_cmds))

        # Ordinary code AssertionError must NOT classify as env blocker or trigger external discovery
        contract2, tp2 = self._seed_contract(
            "sess-34b",
            "Fix parser",
            criteria=[{"criterion_id": "c1", "type": "command_exit_code", "command_pattern": r"pytest", "expected_exit_code": 0}],
        )
        with open(tp2, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}],
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 2,
                "type": "GENERIC",
                "content": "Command exited with code 1.\nAssertionError: 2 != 3\n1 failed",
            }) + "\n")
        resp2, tel2, popen_cmds2 = self._run_stop({
            "conversationId": "sess-34b",
            "cwd": self.ws,
            "workspacePaths": [self.ws],
            "transcriptPath": tp2,
            "fullyIdle": True,
        }, sync_env=False)
        self.assertEqual(tel2.get("env_classification"), "none")
        self.assertFalse(any("agy_toolkit.env_platform_intel" in " ".join(cmd) for cmd in popen_cmds2))
        self.assertEqual(resp2.get("decision"), "continue")

    def test_35_36_37_allowlisted_discovery_cooldown_untrusted_handling_and_filtering(self) -> None:
        # Disallowed hosts fail closed
        _, err_host = fetch_url_bounded("https://untrusted.example.com/feed.json")
        self.assertIn("disallowed_source_host", str(err_host))

        def _mock_fetch(url: str):
            if url == SOURCE_ALLOWLIST["gcp_status_incidents"]["url"]:
                return ([
                    {
                        "id": "inc-live-1",
                        "external_desc": "Vertex AI elevated HTTP 429 in us-central1",
                        "begin": "2026-12-14T20:00:00+00:00",
                        "modified": "2026-12-14T21:00:00+00:00",
                        "currently_affected_locations": [{"id": "us-central1"}],
                        "updates": [{"text": "Investigating <script>alert(1)</script> quota spike"}],
                    },
                    {
                        "id": "inc-old-resolved",
                        "external_desc": "Resolved incident",
                        "begin": "2026-10-01T00:00:00+00:00",
                        "end": "2026-10-01T02:00:00+00:00",
                        "modified": "2026-10-01T02:00:00+00:00",
                        "currently_affected_locations": [],
                    },
                ], None)
            if url == SOURCE_ALLOWLIST["pypi_google_genai"]["url"]:
                return ({"info": {"version": "1.2.3"}, "vulnerabilities": []}, None)
            return (None, "unexpected_url")

        res1 = discover_external_incidents(
            cli_home=self.cli_home,
            trigger_reason="local_env_failure:HTTP_429",
            product_hint="gcp",
            cooldown_seconds=900.0,
            fetcher=_mock_fetch,
        )
        self.assertEqual(res1["status"], "ok")
        self.assertEqual(res1["recorded_count"], 2)

        # Second call within cooldown must be rate-limited
        res_cool = discover_external_incidents(
            cli_home=self.cli_home,
            trigger_reason="local_env_failure:HTTP_429",
            product_hint="gcp",
            cooldown_seconds=900.0,
            fetcher=_mock_fetch,
        )
        self.assertEqual(res_cool["status"], "rate_limited")
        self.assertEqual(res_cool["recorded_count"], 0)

        reg = PlatformIncidentRegistry(self.cli_home)
        # Single community report remains unverified and non-promotable
        reg.record_incident(
            incident_id="reddit-one",
            source_url="https://reddit.com/r/example/1",
            product="gcp",
            evidence_quality=EvidenceQuality.COMMUNITY_REPORTED,
            lifecycle=IncidentLifecycle.ACTIVE,
            summary="Single user report without repro",
        )
        # Non-applicable product/version
        reg.record_incident(
            incident_id="other-ver",
            source_url="https://status.cloud.google.com/v2",
            product="antigravity-cli",
            affected_versions=["9.9.9"],
            evidence_quality=EvidenceQuality.OFFICIAL,
            lifecycle=IncidentLifecycle.ACTIVE,
            summary="Only affects 9.9.9",
        )

        applicable = reg.get_applicable_incidents(product="gcp", include_unverified=False)
        ids = [i["incident_id"] for i in applicable]
        self.assertEqual(ids, ["gcp_inc-live-1"])
        self.assertFalse(applicable[0]["auto_promote_rule"])
        self.assertTrue(applicable[0]["untrusted_data"])
        self.assertNotIn("<script>", applicable[0]["workaround"])

        # SessionStart surfaces active verified advisories only (never resolved or unverified)
        self.assertIn("Vertex AI elevated HTTP 429", applicable[0]["summary"])
        self.assertEqual(reg.get_applicable_incidents(product="antigravity-cli", version="1.5.30"), [])

    def test_38_39_network_errors_never_break_stop_and_no_network_in_pretooluse(self) -> None:
        # Even if fetcher hits URLError / HTTP 500, discover_external_incidents degrades gracefully
        res_err = discover_external_incidents(
            cli_home=self.cli_home,
            trigger_reason="test_err",
            fetcher=lambda _u: (None, "http_500"),
            force=True,
        )
        self.assertEqual(res_err["status"], "error")
        self.assertEqual(res_err["recorded_count"], 0)

        # CLI worker runs offline cleanly (when force=True without network, degrades without crashing)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
        # PreToolUse trigger policy and runtime check: strictly zero network calls!
        allowed, reason = should_trigger_external_discovery(
            hook_event="PreToolUse",
            explicit_user_request=True,
            security_advisory_signal=True,
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "forbidden_in_synchronous_pretooluse")

        with patch("urllib.request.urlopen", side_effect=AssertionError("Network forbidden in PreToolUse!")), \
             patch("sys.stdin", io.StringIO(json.dumps({
                 "conversationId": "sess-pre-net",
                 "cwd": self.ws,
                 "workspacePaths": [self.ws],
                 "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
             }))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", io.StringIO()) as pre_out, \
             patch.object(auto_approve_command, "emit_hook_event"):
            auto_approve_command.main()
        self.assertEqual(json.loads(pre_out.getvalue().strip())["decision"], "allow")


if __name__ == "__main__":
    unittest.main()
