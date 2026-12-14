"""Deterministic Acceptance-Criteria Derivation & Readiness Policy (Stage 1, stdlib-only)."""
from __future__ import annotations

import os
import re
from enum import Enum
from typing import Any


class TaskType(str, Enum):
    BUG_FIX = "bug_fix"
    NEW_FEATURE = "new_feature"
    REFACTORING = "refactoring"
    CONFIG_CHANGE = "config_change"
    SECURITY_CHANGE = "security_change"
    DATA_PIPELINE = "data_pipeline"
    UNKNOWN = "unknown"


class CriteriaReadiness(str, Enum):
    READY = "READY"
    NEEDS_CRITERIA = "NEEDS_CRITERIA"
    VERIFICATION_PLAN_MISSING = "VERIFICATION_PLAN_MISSING"
    AUTHORIZATION_REQUIRED = "AUTHORIZATION_REQUIRED"


class RequirementProvenance(str, Enum):
    USER_EXPLICIT = "USER_EXPLICIT"
    PROJECT_SPEC = "PROJECT_SPEC"
    AGENT_PROPOSED = "AGENT_PROPOSED"
    LEGACY_MIGRATED = "LEGACY_MIGRATED"


_SECURITY_RE = re.compile(
    r"\b(?:security|auth(?:entication|orization)?|iam|rbac|acl|oauth|jwt|token|secret|credential|tls|ssl|firewall|permission|least\s+privilege)\b",
    re.I,
)
_HIGH_RISK_RE = re.compile(
    r"\b(?:prod(?:uction)?\s+(?:config|db|database|deploy|cluster|iam)|drop\s+table|delete\s+data|truncate|billing|iam\s+policy|terraform\s+(?:apply|destroy)|kms|root\s+access)\b",
    re.I,
)
_DATA_PIPELINE_RE = re.compile(
    r"\b(?:pipeline|etl|elt|bigquery|dataflow|dataproc|spark|dbt|schema|reconcil(?:e|iation)|backfill|ingestion|warehouse|parquet)\b",
    re.I,
)
_CONFIG_RE = re.compile(
    r"\b(?:config(?:uration)?|settings\.json|hooks\.json|env(?:ironment)?\s+var|yaml|toml|terraform|helm|k8s|kubernetes|docker)\b",
    re.I,
)
_REFACTOR_RE = re.compile(
    r"\b(?:refactor|rename|extract|split|consolidate|restructure|deduplicate|clean\s*up)\b",
    re.I,
)
_BUG_FIX_RE = re.compile(
    r"\b(?:fix|bug|defect|error|exception|crash|broken|regression|failing|fail(?:s|ed)?|incorrect|wrong)\b",
    re.I,
)
_NEW_FEATURE_RE = re.compile(
    r"\b(?:implement|add|create|build|introduce|support|develop|enable)\b",
    re.I,
)

_E2E_REQUIREMENT_RE = re.compile(
    r"\b(?:end[- ]to[- ]end|e2e|live\s+verification|live\s+test|integration\s+test|full\s+suite|real\s+hook)\b",
    re.I,
)

# Ambiguity patterns per domain/task type
_AMBIGUOUS_ROUNDING_RE = re.compile(
    r"\bround(?:ing)?\b",
    re.I,
)
_EXPLICIT_ROUNDING_SPEC_RE = re.compile(
    r"\b(?:half[-_ ]?(?:up|even|down)|banker|floor|ceil(?:ing)?|truncate|decimal\s+places?|precision\s*(?:=|:|of)?\s*\d+|2\s*dp|cents)\b",
    re.I,
)
_UNDERSPECIFIED_GENERIC_RE = re.compile(
    r"^\s*(?:fix\s+it|make\s+it\s+better|improve\s+(?:this|it|code|performance)|clean\s+up\s+(?:this|the\s+code)|update\s+(?:config|settings)|do\s+the\s+task)\s*[.!?]*\s*$",
    re.I,
)
_BEHAVIOUR_CHANGE_HINT_RE = re.compile(
    r"\b(?:also\s+change|and\s+(?:change|alter|modify)\s+(?:output|api|behaviour|behavior)|while\s+changing)\b",
    re.I,
)
_EXPLICIT_AUTH_RE = re.compile(
    r"\b(?:authorized|approved|explicitly\s+approved|confirmed\s+by\s+user)\b",
    re.I,
)


def classify_task_type(requirements_text: str) -> TaskType:
    """Deterministically classify a requirement into a structured TaskType."""
    text = (requirements_text or "").strip()
    if not text:
        return TaskType.UNKNOWN
    if _SECURITY_RE.search(text):
        return TaskType.SECURITY_CHANGE
    if _DATA_PIPELINE_RE.search(text):
        return TaskType.DATA_PIPELINE
    if _CONFIG_RE.search(text) and not _NEW_FEATURE_RE.search(text) and not _BUG_FIX_RE.search(text):
        return TaskType.CONFIG_CHANGE
    if _REFACTOR_RE.search(text) and not _BUG_FIX_RE.search(text) and not _NEW_FEATURE_RE.search(text):
        return TaskType.REFACTORING
    if _BUG_FIX_RE.search(text):
        return TaskType.BUG_FIX
    if _NEW_FEATURE_RE.search(text):
        return TaskType.NEW_FEATURE
    if _CONFIG_RE.search(text):
        return TaskType.CONFIG_CHANGE
    if _REFACTOR_RE.search(text):
        return TaskType.REFACTORING
    return TaskType.UNKNOWN


def _detect_test_command(workspace_dir: str) -> str:
    if workspace_dir:
        ws = os.path.realpath(workspace_dir)
        if os.path.isfile(os.path.join(ws, "pyproject.toml")) or os.path.isdir(os.path.join(ws, "tests")):
            return "pytest"
        if os.path.isfile(os.path.join(ws, "package.json")):
            return "npm test"
    return "pytest"


def _extract_explicit_user_criteria(
    requirements_text: str,
    explicit_criteria: list[dict[str, Any]] | None,
    workspace_dir: str,
) -> tuple[list[dict[str, Any]], bool]:
    """Extract user-supplied explicit criteria and whether live E2E verification is mandatory."""
    criteria: list[dict[str, Any]] = []
    require_e2e = bool(_E2E_REQUIREMENT_RE.search(requirements_text or ""))

    if explicit_criteria:
        for idx, raw in enumerate(explicit_criteria, 1):
            if isinstance(raw, dict):
                c = dict(raw)
                c.setdefault("criterion_id", str(c.get("id") or f"user_crit_{idx}"))
                c.setdefault("description", str(c.get("description") or c.get("type") or f"User criterion {idx}"))
                c.setdefault("criterion_type", str(c.get("type") or c.get("criterion_type") or "command_exit_code"))
                c["provenance"] = RequirementProvenance.USER_EXPLICIT.value
                c.setdefault("mandatory", True)
                if c.get("require_live_e2e") or c.get("criterion_type") == "e2e_tests":
                    require_e2e = True
                criteria.append(c)
            elif isinstance(raw, str) and raw.strip():
                criteria.append({
                    "criterion_id": f"user_crit_{idx}",
                    "description": raw.strip(),
                    "criterion_type": "user_requirement",
                    "type": "user_requirement",
                    "provenance": RequirementProvenance.USER_EXPLICIT.value,
                    "mandatory": True,
                })

    if require_e2e and not any(c.get("criterion_type") == "e2e_tests" or c.get("require_live_e2e") for c in criteria):
        criteria.append({
            "criterion_id": "user_e2e_verification",
            "description": "Execute explicit end-to-end verification against live/realistic target (dry-run insufficient).",
            "criterion_type": "e2e_tests",
            "type": "e2e_tests",
            "require_live_e2e": True,
            "allow_dry_run": False,
            "provenance": RequirementProvenance.USER_EXPLICIT.value,
            "mandatory": True,
            "command_pattern": _detect_test_command(workspace_dir),
        })

    return criteria, require_e2e


def _default_criteria_for_task_type(
    task_type: TaskType,
    requirements_text: str,
    workspace_dir: str,
) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
    """Return `(agent_proposed_criteria, clarification_questions, verification_plan)`."""
    text = (requirements_text or "").strip()
    test_cmd = _detect_test_command(workspace_dir)
    questions: list[str] = []

    if _UNDERSPECIFIED_GENERIC_RE.match(text):
        questions.append("Specify the expected behaviour, affected files/components, and concrete acceptance condition.")
        return [], questions, {}

    if _AMBIGUOUS_ROUNDING_RE.search(text) and not _EXPLICIT_ROUNDING_SPEC_RE.search(text):
        questions.append(
            "Rounding rule is ambiguous: specify rounding mode (e.g., half-up, half-even, floor/ceil) and decimal precision."
        )
        return [], questions, {}

    if task_type == TaskType.BUG_FIX:
        criteria = [
            {
                "criterion_id": "bug_repro_and_regression",
                "description": "Reproduce defect where feasible, add regression check, and verify expected behaviour.",
                "criterion_type": "regression_tests",
                "type": "regression_tests",
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
                "expected_behaviour": "Regression test fails before fix or directly covers defect boundary and passes after final edit.",
            },
            {
                "criterion_id": "affected_tests_pass",
                "description": f"Affected existing test suite passes ({test_cmd}).",
                "criterion_type": "command_exit_code",
                "type": "command_exit_code",
                "command_pattern": test_cmd,
                "expected_exit_code": 0,
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
            },
        ]
        plan = {
            "required_methods": ["regression_tests", "unit_tests"],
            "steps": ["Reproduce defect", "Apply minimal fix", "Run regression and affected unit tests"],
        }
        return criteria, questions, plan

    if task_type == TaskType.REFACTORING:
        if _BEHAVIOUR_CHANGE_HINT_RE.search(text):
            questions.append("Behavioural changes appear implied during refactoring; confirm whether external outputs should change.")
            return [], questions, {}
        criteria = [
            {
                "criterion_id": "preserve_observable_behaviour",
                "description": f"Preserve externally observable behaviour; existing tests pass ({test_cmd}).",
                "criterion_type": "command_exit_code",
                "type": "command_exit_code",
                "command_pattern": test_cmd,
                "expected_exit_code": 0,
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
            },
            {
                "criterion_id": "verify_structural_change",
                "description": "Verify intended structural change and static checks without regression.",
                "criterion_type": "static_analysis",
                "type": "static_analysis",
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
            },
        ]
        plan = {
            "required_methods": ["unit_tests", "static_analysis"],
            "steps": ["Run baseline tests", "Apply structural refactor", "Re-run tests and static checks"],
        }
        return criteria, questions, plan

    if task_type == TaskType.NEW_FEATURE:
        if len(text.split()) < 4:
            questions.append("Feature scope, inputs/outputs, and acceptance conditions are underspecified.")
            return [], questions, {}
        criteria = [
            {
                "criterion_id": "feature_acceptance_tests",
                "description": "Verify requested inputs, outputs, and acceptance behaviour via targeted tests.",
                "criterion_type": "unit_tests",
                "type": "unit_tests",
                "command_pattern": test_cmd,
                "expected_exit_code": 0,
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
            },
            {
                "criterion_id": "feature_regression_suite",
                "description": f"Existing relevant regression tests pass ({test_cmd}).",
                "criterion_type": "command_exit_code",
                "type": "command_exit_code",
                "command_pattern": test_cmd,
                "expected_exit_code": 0,
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
            },
        ]
        plan = {
            "required_methods": ["unit_tests", "regression_tests"],
            "steps": ["Implement feature", "Add acceptance tests", "Run test suite"],
        }
        return criteria, questions, plan

    if task_type == TaskType.CONFIG_CHANGE:
        if not re.search(r"[=/._-]", text):
            questions.append("Clarify target environment, expected config values, and rollback scope.")
            return [], questions, {}
        criteria = [
            {
                "criterion_id": "config_effective_state",
                "description": "Validate configuration syntax and effective resulting state within allowed scope.",
                "criterion_type": "command_exit_code",
                "type": "command_exit_code",
                "command_pattern": test_cmd,
                "expected_exit_code": 0,
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
            },
        ]
        plan = {
            "required_methods": ["static_analysis", "command_execution"],
            "steps": ["Validate config schema", "Verify effective state and rollback plan"],
        }
        return criteria, questions, plan

    if task_type == TaskType.SECURITY_CHANGE:
        if not re.search(r"\b(?:boundary|threat|check|test|least\s+privilege|validate|reject)\b", text, re.I):
            questions.append("Specify threat assumptions, affected security boundary, and acceptable risk/checks.")
            return [], questions, {}
        criteria = [
            {
                "criterion_id": "security_boundary_checks",
                "description": "Verify security requirement, affected boundary, and least-privilege checks pass.",
                "criterion_type": "security_checks",
                "type": "security_checks",
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
            },
        ]
        plan = {
            "required_methods": ["security_checks", "unit_tests"],
            "steps": ["Verify threat boundary", "Run security and regression checks"],
        }
        return criteria, questions, plan

    if task_type == TaskType.DATA_PIPELINE:
        if not re.search(r"\b(?:schema|idempoten|reconcil|count|partition|transform|test|threshold)\b", text, re.I):
            questions.append("Specify data schemas, quality thresholds, idempotency, or publication/retention policy.")
            return [], questions, {}
        criteria = [
            {
                "criterion_id": "pipeline_reconciliation",
                "description": "Verify schema, transformation correctness, idempotency, and data reconciliation.",
                "criterion_type": "data_reconciliation",
                "type": "data_reconciliation",
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
            },
        ]
        plan = {
            "required_methods": ["data_reconciliation", "unit_tests"],
            "steps": ["Validate input/output schemas", "Verify transformation and reconciliation checks"],
        }
        return criteria, questions, plan

    questions.append("Unable to derive unambiguous acceptance criteria from requirements; specify expected verifiable outcome.")
    return [], questions, {}


def derive_acceptance_criteria(
    requirements_text: str,
    *,
    workspace_dir: str = "",
    explicit_criteria: list[dict[str, Any] | str] | None = None,
    spec_criteria: list[dict[str, Any]] | None = None,
    explicit_verification_plan: dict[str, Any] | None = None,
    authorized: bool = False,
) -> dict[str, Any]:
    """Derive criteria, provenance, readiness, and verification plan using fail-closed policy.

    - Explicit user acceptance requirements always take precedence over inferred defaults.
    - Agent-proposed defaults carry `AGENT_PROPOSED` provenance and never overwrite user-explicit criteria.
    - Ambiguous or underspecified requirements mark `NEEDS_CRITERIA` with clarification questions.
    - Missing verification plan is marked `VERIFICATION_PLAN_MISSING` (distinct from `FAILED`).
    - High-risk security/IAM/billing/prod/data-loss changes require explicit authorization.
    """
    text = (requirements_text or "").strip()
    task_type = classify_task_type(text)
    high_risk = bool(_HIGH_RISK_RE.search(text)) or task_type == TaskType.SECURITY_CHANGE
    is_authorized = authorized or bool(_EXPLICIT_AUTH_RE.search(text))

    user_criteria, require_e2e = _extract_explicit_user_criteria(
        text,
        explicit_criteria if explicit_criteria is not None else None,
        workspace_dir,
    )

    spec_list: list[dict[str, Any]] = []
    for idx, sc in enumerate(spec_criteria or [], 1):
        if isinstance(sc, dict):
            item = dict(sc)
            item.setdefault("criterion_id", str(item.get("id") or f"spec_crit_{idx}"))
            item.setdefault("description", str(item.get("description") or item.get("type") or f"Spec criterion {idx}"))
            item.setdefault("criterion_type", str(item.get("type") or item.get("criterion_type") or "project_acceptance_tests"))
            item["provenance"] = RequirementProvenance.PROJECT_SPEC.value
            item.setdefault("mandatory", True)
            spec_list.append(item)

    # Check if explicit_criteria was intentionally passed as empty [] (e.g. incomplete contract)
    explicit_empty = explicit_criteria is not None and len(explicit_criteria) == 0

    proposed_criteria: list[dict[str, Any]] = []
    questions: list[str] = []
    derived_plan: dict[str, Any] = {}

    if not user_criteria and not spec_list and not explicit_empty:
        proposed_criteria, questions, derived_plan = _default_criteria_for_task_type(task_type, text, workspace_dir)
    elif user_criteria or spec_list:
        # User or spec criteria take precedence; build plan if none supplied
        req_methods = []
        for c in user_criteria + spec_list:
            ct = str(c.get("criterion_type") or c.get("type") or "command_execution")
            if ct not in req_methods:
                req_methods.append(ct)
        if require_e2e and "e2e_tests" not in req_methods:
            req_methods.append("e2e_tests")
        derived_plan = {"required_methods": req_methods, "steps": ["Verify explicit user/spec criteria"]}

    combined_criteria = user_criteria + spec_list + proposed_criteria
    verification_plan = explicit_verification_plan if explicit_verification_plan is not None else derived_plan

    if high_risk and not is_authorized:
        readiness = CriteriaReadiness.AUTHORIZATION_REQUIRED
        if not questions:
            questions.append("High-risk security, data-loss, IAM, billing, or production change requires explicit user authorization.")
    elif not combined_criteria:
        readiness = CriteriaReadiness.NEEDS_CRITERIA
        if not questions:
            questions.append("No verifiable acceptance criteria defined; specify testable success criteria.")
    elif not verification_plan or not isinstance(verification_plan, dict) or not verification_plan.get("required_methods"):
        readiness = CriteriaReadiness.VERIFICATION_PLAN_MISSING
    else:
        readiness = CriteriaReadiness.READY

    if user_criteria:
        overall_prov = RequirementProvenance.USER_EXPLICIT.value
    elif spec_list:
        overall_prov = RequirementProvenance.PROJECT_SPEC.value
    elif proposed_criteria:
        overall_prov = RequirementProvenance.AGENT_PROPOSED.value
    else:
        overall_prov = RequirementProvenance.USER_EXPLICIT.value

    return {
        "task_type": task_type.value,
        "readiness": readiness.value,
        "requirement_provenance": overall_prov,
        "require_live_e2e": require_e2e,
        "requires_authorization": high_risk and not is_authorized,
        "criteria": combined_criteria,
        "verification_plan": verification_plan if isinstance(verification_plan, dict) else {},
        "clarification_questions": questions,
    }
