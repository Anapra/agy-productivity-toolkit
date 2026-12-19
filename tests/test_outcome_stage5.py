"""Stage 5 Acceptance & Integration Tests: Environment & Platform Intelligence."""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_toolkit import universal_session_start
from agy_toolkit.env_platform_intel import (
    EvidenceQuality,
    IncidentLifecycle,
    PlatformIncidentRegistry,
    classify_local_environment_signal,
    should_trigger_external_discovery,
)
from agy_toolkit.evidence_ledger import EvidenceLedger, EvidenceStatus, VerificationMethodKind
from agy_toolkit.objective_supervisor import InternalDecision, evaluate_outcome
from agy_toolkit.outcome_store import OutcomeStore


class TestStage5EnvironmentAndPlatform(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.ws = self.tmp / "ws"
        self.cli_home = self.tmp / "cli_home"
        self.sup_dir = self.tmp / "sup"
        self.ws.mkdir()
        self.cli_home.mkdir()
        self.sup_dir.mkdir()
        self._env_patch = patch.dict(
            os.environ,
            {
                "AGY_CLI_HOME": str(self.cli_home),
                "AGY_SUPERVISOR_STATE_DIR": str(self.sup_dir),
                "AGY_WORKSPACE_ROOT": str(self.tmp),
            },
        )
        self._env_patch.start()
        self.registry = PlatformIncidentRegistry(str(self.cli_home))

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_26_http_429_classified_using_context_not_implementation_defect(self):
        sig_gemini = classify_local_environment_signal(
            command="python3 call_gemini.py",
            error="HTTP 429 RESOURCE_EXHAUSTED from Gemini API",
            exit_code=1,
        )
        self.assertEqual(sig_gemini["env_class"], "HTTP_429")
        self.assertEqual(sig_gemini["provider"], "gemini")
        self.assertFalse(sig_gemini["ambiguous_context"])
        self.assertTrue(sig_gemini["is_environment_issue"])
        self.assertFalse(sig_gemini["is_implementation_defect"])

        sig_ambig = classify_local_environment_signal(
            command="curl https://example.test/api",
            output="HTTP 429 Too Many Requests",
            exit_code=1,
        )
        self.assertEqual(sig_ambig["env_class"], "HTTP_429")
        self.assertTrue(sig_ambig["ambiguous_context"])
        self.assertFalse(sig_ambig["is_implementation_defect"])

        # Supervisor treats blocking environmental signal as ESCALATE_USER (BLOCKED), not code failure
        store = OutcomeStore(str(self.ws), auth_state_dir=str(self.sup_dir))
        obj = store.create_objective(
            title="Call Gemini API",
            original_requirements="Run Gemini extraction",
            criteria=[{"criterion_id": "c1", "description": "API call passes", "criterion_type": "command_execution"}],
            verification_plan={"required_methods": ["command_execution"]},
        )
        dec = evaluate_outcome(
            objective_id=obj["objective_id"],
            workspace=str(self.ws),
            session_id="s-429",
            outcome_store=store,
            env_findings=[sig_gemini],
        )
        self.assertEqual(dec.internal_decision, InternalDecision.ESCALATE_USER)
        self.assertIn("HTTP_429", dec.reason)

    def test_27_print_mode_permission_limitation_classified_as_host_capability(self):
        sig = classify_local_environment_signal(
            command="agy --print 'run ls'",
            error='jetski: no output produced — a tool required the "command" permission that headless mode cannot prompt for, so it was auto-denied.',
            exit_code=0,
            execution_mode="print",
        )
        self.assertEqual(sig["category"], "host_capability_limitation")
        self.assertEqual(sig["env_class"], "print_mode_permission_denied")
        self.assertTrue(sig["is_environment_issue"])
        self.assertFalse(sig["is_implementation_defect"])

    def test_28_missing_output_with_zero_exit_not_treated_as_success(self):
        sig = classify_local_environment_signal(
            command="python3 run_job.py",
            output="",
            exit_code=0,
            expect_output=True,
        )
        self.assertEqual(sig["category"], "missing_output_anomaly")
        self.assertTrue(sig["blocking"])

        store = OutcomeStore(str(self.ws), auth_state_dir=str(self.sup_dir))
        ledger = EvidenceLedger(store)
        obj = store.create_objective(
            title="Output check",
            original_requirements="Run job and produce output",
            criteria=[{"criterion_id": "c1", "description": "Output emitted", "criterion_type": "command_execution"}],
            verification_plan={"required_methods": ["command_execution"]},
        )
        ver = ledger.record_verification(
            objective_id=obj["objective_id"],
            criterion_id="c1",
            method_id="job_cmd",
            method_kind=VerificationMethodKind.COMMAND_EXECUTION.value,
            evidence_ref="step:1",
            exit_status=0,
            command="python3 run_job.py",
            output="",
            expect_output=True,
        )
        self.assertEqual(ver["evidence_status"], EvidenceStatus.INADEQUATE.value)

    def test_29_30_31_incident_registry_quality_advisory_and_lifecycle_filtering(self):
        # 29: Single community report remains unverified and is not surfaced as actionable advisory
        comm = self.registry.record_incident(
            source_url="https://reddit.com/r/example/123",
            product="antigravity-cli",
            affected_versions=["1.5.30"],
            evidence_quality=EvidenceQuality.COMMUNITY_REPORTED,
            lifecycle=IncidentLifecycle.ACTIVE,
            summary="Someone reported intermittent hang",
        )
        self.assertFalse(comm["verified_for_advisory"])
        self.assertFalse(comm["auto_promote_rule"])
        self.assertEqual(self.registry.get_applicable_incidents(product="antigravity-cli", version="1.5.30"), [])

        # 30: Applicable confirmed advisory is surfaced in SessionStart without auto-promoting a coding rule
        conf = self.registry.record_incident(
            incident_id="inc-gcp-429",
            source_url="https://cloud.google.com/status/incident/123",
            product="antigravity-cli",
            affected_versions=["1.5.30"],
            execution_mode="print",
            evidence_quality=EvidenceQuality.OFFICIAL,
            lifecycle=IncidentLifecycle.ACTIVE,
            confidence=0.95,
            summary="Known print-mode command permission limitation without allow-rules",
            workaround="Use permissions.allow in settings.json",
        )
        self.assertTrue(conf["verified_for_advisory"])
        self.assertFalse(conf["auto_promote_rule"])
        applicable = self.registry.get_applicable_incidents(
            product="antigravity-cli", version="1.5.30", execution_mode="print"
        )
        self.assertEqual(len(applicable), 1)

        with patch.object(universal_session_start, "ROOT_DIR", str(self.tmp)), \
             patch.object(universal_session_start, "PERSONAL_DIR", str(self.tmp / "private")), \
             patch.object(universal_session_start, "trigger_incremental_mining", return_value=(0, False)):
            briefing, _ = universal_session_start.build_briefing_with_telemetry(str(self.ws))
            self.assertIn("Platform Advisory [OFFICIAL]", briefing)
            self.assertFalse((self.ws / ".agents" / "rules" / "mined_rules.md").exists())

            # 31: Resolved or non-applicable incidents do not continuously interrupt the user
            self.assertEqual(
                self.registry.get_applicable_incidents(product="antigravity-cli", version="1.6.0", execution_mode="print"),
                [],
            )
            self.registry.update_lifecycle("inc-gcp-429", IncidentLifecycle.RESOLVED)
            briefing_after, _ = universal_session_start.build_briefing_with_telemetry(str(self.ws))
            self.assertNotIn("Platform Advisory", briefing_after)

        # PreToolUse NEVER triggers external discovery
        trig_pre, reason_pre = should_trigger_external_discovery(
            hook_event="PreToolUse", explicit_user_request=True
        )
        self.assertFalse(trig_pre)
        self.assertEqual(reason_pre, "forbidden_in_synchronous_pretooluse")


if __name__ == "__main__":
    unittest.main()
