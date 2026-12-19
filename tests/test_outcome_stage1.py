"""Stage 1 Acceptance & Integration Tests: Persistent Objective Tracking, Criteria Policy, and Migration."""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_toolkit import objective_guard
from agy_toolkit.criteria_policy import (
    CriteriaReadiness,
    RequirementProvenance,
    TaskType,
    derive_acceptance_criteria,
)
from agy_toolkit.evidence_ledger import EvidenceLedger
from agy_toolkit.outcome_store import (
    CriterionState,
    InvalidTransitionError,
    ObjectiveLifecycle,
    OutcomeStore,
    RevisionConflictError,
)


class TestStage1OutcomeTracking(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.ws = self.tmp / "ws"
        self.sup_dir = self.tmp / "sup"
        self.tel_path = self.tmp / "telemetry" / "hooks.jsonl"
        self.ws.mkdir()
        self.sup_dir.mkdir()
        self.tel_path.parent.mkdir()
        self._env_patch = patch.dict(
            os.environ,
            {
                "AGY_SUPERVISOR_STATE_DIR": str(self.sup_dir),
                "AGENT_TELEMETRY_PATH": str(self.tel_path),
            },
        )
        self._env_patch.start()
        self.store = OutcomeStore(str(self.ws), auth_state_dir=str(self.sup_dir))

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_1_empty_acceptance_criteria_cannot_complete(self):
        obj = self.store.create_objective(
            title="Empty contract",
            original_requirements="Do something",
            lifecycle_state=ObjectiveLifecycle.ACTIVE,
            criteria_readiness=CriteriaReadiness.NEEDS_CRITERIA.value,
            criteria=[],
            session_id="sess-1",
        )
        with self.assertRaises(InvalidTransitionError):
            self.store.transition_objective(obj["objective_id"], ObjectiveLifecycle.COMPLETED)

        # Even if readiness is forced READY, zero mandatory criteria still fails closed
        with self.assertRaises(InvalidTransitionError):
            self.store.transition_objective(
                obj["objective_id"],
                ObjectiveLifecycle.COMPLETED,
                criteria_readiness=CriteriaReadiness.READY.value,
            )

    def test_2_unambiguous_bug_fix_gets_agent_proposed_defaults(self):
        res = derive_acceptance_criteria(
            "Fix bug in parser where trailing commas cause IndexError",
            workspace_dir=str(self.ws),
        )
        self.assertEqual(res["task_type"], TaskType.BUG_FIX.value)
        self.assertEqual(res["readiness"], CriteriaReadiness.NEEDS_CRITERIA.value)
        self.assertEqual(res["requirement_provenance"], RequirementProvenance.AGENT_PROPOSED.value)
        self.assertGreaterEqual(len(res["criteria"]), 2)
        self.assertTrue(all(c["provenance"] == RequirementProvenance.AGENT_PROPOSED.value for c in res["criteria"]))
        self.assertTrue(res["verification_plan"].get("required_methods"))
        self.assertTrue(all(value == "MISSING" for value in res["oracle_readiness"].values()))

    def test_3_ambiguous_rounding_requires_clarification_vs_explicit_rounding_ready(self):
        amb = derive_acceptance_criteria("Implement rounding for invoice totals", workspace_dir=str(self.ws))
        self.assertEqual(amb["readiness"], CriteriaReadiness.NEEDS_CRITERIA.value)
        self.assertEqual(amb["criteria"], [])
        self.assertTrue(any("rounding" in q.lower() for q in amb["clarification_questions"]))

        unamb = derive_acceptance_criteria(
            "Implement half-up rounding to 2 decimal places for invoice totals",
            workspace_dir=str(self.ws),
        )
        self.assertEqual(unamb["readiness"], CriteriaReadiness.NEEDS_CRITERIA.value)
        self.assertGreaterEqual(len(unamb["criteria"]), 1)

    def test_4_explicit_user_e2e_criteria_remain_mandatory_across_sessions(self):
        derived = derive_acceptance_criteria(
            "Add webhook endpoint and run live end-to-end verification against staging",
            workspace_dir=str(self.ws),
        )
        self.assertTrue(derived["require_live_e2e"])
        self.assertEqual(derived["requirement_provenance"], RequirementProvenance.USER_EXPLICIT.value)
        e2e_crit = [c for c in derived["criteria"] if c["criterion_type"] == "e2e_tests"]
        self.assertEqual(len(e2e_crit), 1)
        self.assertFalse(e2e_crit[0]["allow_dry_run"])
        self.assertEqual(e2e_crit[0]["provenance"], RequirementProvenance.USER_EXPLICIT.value)

        obj = self.store.create_objective(
            title="Webhook E2E",
            original_requirements="Add webhook endpoint and run live end-to-end verification",
            requirement_provenance=derived["requirement_provenance"],
            task_type=derived["task_type"],
            criteria_readiness=derived["readiness"],
            criteria=derived["criteria"],
            verification_plan=derived["verification_plan"],
            require_live_e2e=derived["require_live_e2e"],
            session_id="sess-a",
        )
        # Continue same objective in a second session; E2E criterion remains mandatory
        continued = self.store.associate_session(obj["objective_id"], "sess-b")
        self.assertEqual(continued["associated_sessions"], ["sess-a", "sess-b"])
        self.assertTrue(continued["require_live_e2e"])
        self.assertTrue(any(c["criterion_type"] == "e2e_tests" and c["mandatory"] for c in continued["criteria"]))

    def test_5_different_objectives_in_same_conversation_stay_separate(self):
        p1 = {
            "conversationId": "conv-multi-1",
            "cwd": str(self.ws),
            "workspacePaths": [str(self.ws)],
            "lastUserInput": "# Task A: Fix bug in parser",
        }
        p2 = {
            "conversationId": "conv-multi-1",
            "cwd": str(self.ws),
            "workspacePaths": [str(self.ws)],
            "lastUserInput": "New task: Refactor config loader",
        }
        c1, err1, _ = objective_guard.resolve_or_create_session_contract(p1, str(self.ws))
        c2, err2, _ = objective_guard.resolve_or_create_session_contract(p2, str(self.ws))
        self.assertIsNone(err1)
        self.assertIsNone(err2)
        self.assertNotEqual(c1["objective_id"], c2["objective_id"])

        objs = self.store.find_objectives_for_session("conv-multi-1")
        ids = [o["objective_id"] for o in objs]
        self.assertIn(c1["objective_id"], ids)
        self.assertIn(c2["objective_id"], ids)
        self.assertEqual(len(ids), 2)

    def test_6_similar_objectives_across_different_sessions_not_merged(self):
        p1 = {
            "conversationId": "conv-s1",
            "cwd": str(self.ws),
            "workspacePaths": [str(self.ws)],
            "lastUserInput": "Fix bug in parser",
        }
        p2 = {
            "conversationId": "conv-s2",
            "cwd": str(self.ws),
            "workspacePaths": [str(self.ws)],
            "lastUserInput": "Fix bug in parser",
        }
        c1, _, _ = objective_guard.resolve_or_create_session_contract(p1, str(self.ws))
        c2, _, _ = objective_guard.resolve_or_create_session_contract(p2, str(self.ws))
        self.assertNotEqual(c1["objective_id"], c2["objective_id"])
        self.assertEqual(len(self.store.find_objectives_for_session("conv-s1")), 1)
        self.assertEqual(len(self.store.find_objectives_for_session("conv-s2")), 1)

    def test_verification_plan_missing_distinct_and_high_risk_auth(self):
        missing_plan = derive_acceptance_criteria(
            "Fix parser",
            workspace_dir=str(self.ws),
            explicit_criteria=[{"id": "c1", "type": "command_exit_code", "command_pattern": "pytest"}],
            explicit_verification_plan={},
        )
        self.assertEqual(missing_plan["readiness"], CriteriaReadiness.VERIFICATION_PLAN_MISSING.value)

        high_risk = derive_acceptance_criteria(
            "Update production IAM policy and billing config",
            workspace_dir=str(self.ws),
        )
        self.assertEqual(high_risk["readiness"], CriteriaReadiness.AUTHORIZATION_REQUIRED.value)
        self.assertTrue(high_risk["requires_authorization"])

    def test_lifecycle_transitions_reopen_and_cas_conflict(self):
        obj = self.store.create_objective(
            title="Lifecycle test",
            original_requirements="Fix parser bug",
            criteria=[{"criterion_id": "c1", "description": "pytest passes", "criterion_type": "command_exit_code"}],
            verification_plan={"required_methods": ["unit_tests"]},
            criteria_readiness=CriteriaReadiness.READY.value,
            lifecycle_state=ObjectiveLifecycle.ACTIVE,
            session_id="sess-lc",
        )
        obj = self.store.transition_objective(obj["objective_id"], ObjectiveLifecycle.VERIFYING, expected_revision=1)
        self.assertEqual(obj["revision"], 2)

        # CAS conflict with stale revision=1
        with self.assertRaises(RevisionConflictError):
            self.store.transition_objective(obj["objective_id"], ObjectiveLifecycle.NEEDS_WORK, expected_revision=1)

        obj = EvidenceLedger(self.store).record_verification(
            objective_id=obj["objective_id"],
            criterion_id="c1",
            method_id="verification_command",
            method_kind="command_execution",
            evidence_ref="step:1",
            exit_status=0,
            command="true",
        )
        current_objective = self.store.get_objective(obj["objective_id"])
        obj = self.store.transition_objective(
            obj["objective_id"],
            ObjectiveLifecycle.COMPLETED,
            expected_revision=current_objective["revision"],
            reason="All verified",
        )
        self.assertEqual(obj["lifecycle_state"], ObjectiveLifecycle.COMPLETED.value)

        # Reopen completed objective cleanly
        reopened = self.store.reopen_objective(
            obj["objective_id"], reason="User reported regression", session_id="sess-lc-2"
        )
        self.assertEqual(reopened["lifecycle_state"], ObjectiveLifecycle.REOPENED.value)
        self.assertEqual(reopened["completion_reason"], "")
        self.assertGreaterEqual(len(reopened["events"]), 4)

    def test_legacy_migration_preserves_sources_redirects_and_supports_rollback(self):
        # Seed legacy files exactly as v2.1.0 produces them
        auth_dir = self.store.auth_dir
        auth_dir.mkdir(parents=True, exist_ok=True)
        legacy_contract_1 = auth_dir / "session_contract_legacyA.json"
        legacy_contract_2 = auth_dir / "session_contract_legacyB.json"
        legacy_contract_1.write_text(json.dumps({
            "objective_id": "task_legacyA_001",
            "objective_summary": "Fix ETL job",
            "permitted_targets": [str(self.ws)],
            "max_redirects": 2,
            "success_criteria": [{"id": "t1", "type": "command_exit_code", "command_pattern": "pytest"}],
            "created_at": 1700000000.0,
        }), encoding="utf-8")
        legacy_contract_2.write_text(json.dumps({
            "objective_id": "task_legacyB_001",
            "objective_summary": "Fix ETL job",  # Same summary, different session: must NOT merge
            "permitted_targets": [str(self.ws)],
            "max_redirects": 2,
            "success_criteria": [],
            "created_at": 1700000100.0,
        }), encoding="utf-8")
        redirect_file = auth_dir / "redirect_state.json"
        redirect_file.write_text(json.dumps({
            "task_legacyA_001::legacyA": {"redirect_count": 2, "last_guidance": "check schema"},
        }), encoding="utf-8")
        obs_dir = self.ws / ".agy" / "supervisor"
        obs_dir.mkdir(parents=True, exist_ok=True)
        obs_file = obs_dir / "observations.jsonl"
        obs_file.write_text(
            json.dumps({"objective_id": "task_legacyA_001", "session_id": "legacyA", "step_id": 1, "outcome": "failed"}) + "\n",
            encoding="utf-8",
        )

        dry = self.store.migrate_legacy_state(dry_run=True)
        self.assertEqual(dry["contract_files"], 2)
        self.assertEqual(dry["observations"], 1)

        res1 = self.store.migrate_legacy_state()
        self.assertEqual(res1["migrated_objectives"], 2)
        self.assertEqual(res1["migrated_observations"], 1)
        self.assertEqual(res1["preserved_redirects"], 1)

        # Idempotent second run
        res2 = self.store.migrate_legacy_state()
        self.assertEqual(res2["migrated_objectives"], 0)
        self.assertEqual(res2["migrated_observations"], 0)

        obj_a = self.store.get_objective("task_legacyA_001")
        obj_b = self.store.get_objective("task_legacyB_001")
        self.assertIsNotNone(obj_a)
        self.assertIsNotNone(obj_b)
        self.assertEqual(obj_a["redirect_count"], 2)
        self.assertEqual(obj_a["last_guidance"], "check schema")
        self.assertEqual(obj_a["requirement_provenance"], "LEGACY_MIGRATED")
        self.assertEqual(obj_b["criteria_readiness"], "NEEDS_CRITERIA")

        # Legacy files remain intact as rollback sources
        self.assertTrue(legacy_contract_1.is_file())
        self.assertTrue(redirect_file.is_file())
        self.assertTrue(obs_file.is_file())

        # Rollback removes only migrated rows while preserving legacy files
        rb = self.store.rollback_migration()
        self.assertEqual(rb["rolled_back_objectives"], 2)
        self.assertIsNone(self.store.get_objective("task_legacyA_001"))
        self.assertTrue(legacy_contract_1.is_file())

    def test_private_file_permissions_on_store(self):
        dir_mode = stat.S_IMODE(os.stat(self.store.auth_dir).st_mode)
        db_mode = stat.S_IMODE(os.stat(self.store.db_path).st_mode)
        self.assertEqual(dir_mode & 0o077, 0)
        self.assertEqual(db_mode & 0o077, 0)


if __name__ == "__main__":
    unittest.main()
