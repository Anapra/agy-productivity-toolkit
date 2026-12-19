"""Deterministic Acceptance-Criteria Derivation & Readiness Policy (Stage 1, stdlib-only)."""
from __future__ import annotations

import os
import re
import time
from enum import Enum
from typing import Any


class TaskType(str, Enum):
    BUG_FIX = "bug_fix"
    NEW_FEATURE = "new_feature"
    REFACTORING = "refactoring"
    CONFIG_CHANGE = "config_change"
    SECURITY_CHANGE = "security_change"
    DATA_PIPELINE = "data_pipeline"
    TROUBLESHOOT = "troubleshooting"
    VERIFICATION = "verification"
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
_EXPLICIT_AUTH_VALID_PROVENANCE = frozenset({"USER_EXPLICIT", "USER_CONFIRMATION"})
_UNTRUSTED_PRINCIPALS = frozenset({"", "agent", "model", "assistant", "system", "system_auto", "unknown", "untrusted"})
DEFAULT_AUTH_MAX_AGE_SECONDS = 3600.0


def validate_authorization(
    authorization: dict[str, Any] | None,
    *,
    expected_action: str = "",
    expected_objective_id: str = "",
    expected_targets: list[str] | None = None,
    now_ts: float | None = None,
    max_age_seconds: float = DEFAULT_AUTH_MAX_AGE_SECONDS,
) -> tuple[bool, str]:
    """Validate a structured, scoped, non-expired user authorization signal.

    Never accepts requirement prose, agent claims, or bare booleans.
    """
    if not isinstance(authorization, dict) or not authorization:
        return False, "missing_structured_authorization"

    principal = str(authorization.get("principal") or "").strip()
    if not principal or principal.lower() in _UNTRUSTED_PRINCIPALS:
        return False, "invalid_or_untrusted_principal"

    provenance = str(authorization.get("provenance") or "").strip()
    if provenance not in _EXPLICIT_AUTH_VALID_PROVENANCE:
        return False, f"untrusted_authorization_provenance:{provenance or 'missing'}"

    conf_ref = str(authorization.get("confirmation_ref") or "").strip()
    if not conf_ref:
        return False, "missing_confirmation_ref"

    ts_raw = authorization.get("timestamp")
    if isinstance(ts_raw, bool) or not isinstance(ts_raw, (int, float)):
        return False, "missing_or_invalid_timestamp"
    now = float(now_ts if now_ts is not None else time.time())
    age = now - float(ts_raw)
    if age < -60.0 or age > float(max_age_seconds):
        return False, "expired_or_future_authorization"

    exp_raw = authorization.get("expires_at")
    if exp_raw is not None:
        if isinstance(exp_raw, bool) or not isinstance(exp_raw, (int, float)):
            return False, "invalid_expires_at"
        if now > float(exp_raw):
            return False, "authorization_expired"

    auth_action = str(authorization.get("action") or "").strip()
    if not auth_action or auth_action == "*":
        return False, "missing_or_wildcard_action"
    if expected_action and auth_action != expected_action:
        return False, f"action_mismatch:{auth_action}!={expected_action}"

    auth_obj = str(authorization.get("objective_id") or "").strip()
    if not auth_obj:
        return False, "missing_objective_id"
    if expected_objective_id and auth_obj != expected_objective_id:
        return False, f"objective_mismatch:{auth_obj}!={expected_objective_id}"

    raw_scope = authorization.get("target_scope")
    if isinstance(raw_scope, str) and raw_scope.strip():
        auth_targets = [raw_scope.strip()]
    elif isinstance(raw_scope, list) and raw_scope and all(isinstance(x, str) and x.strip() for x in raw_scope):
        auth_targets = [x.strip() for x in raw_scope]
    else:
        return False, "missing_target_scope"

    if "*" in auth_targets or "/" in auth_targets:
        return False, "overbroad_target_scope"

    if expected_targets:
        norm_auth = [os.path.realpath(os.path.expanduser(t)) for t in auth_targets]
        for exp_t in expected_targets:
            exp_real = os.path.realpath(os.path.expanduser(exp_t))
            covered = any(exp_real == a or exp_real.startswith(a + os.sep) for a in norm_auth)
            if not covered:
                return False, f"target_scope_mismatch:{exp_real}"

    return True, "authorized"


def request_intent(text: str) -> str:
    """Classify request form before interpreting domain keywords."""
    text = re.sub(r"^(?:#+\s*|please\s+|(?:can|could|would) you\s+|(?:new|next) task:\s*)+", "", text.strip().lower())
    if re.match(r"(write|create|build|make) (?:me )?(?:an? )?(email|poem|story|letter|summary|message|presentation|list)\b",text):
        return "advisory"
    if re.match(r"(review|audit|inspect|assess)\b", text):
        return "review"
    if re.match(r"(research|compare|look up|explore|find out)\b", text):
        return "research"
    if re.match(r"(how|what|why|when|where|should|explain|recommend|suggest|advise|describe|plan)\b", text):
        return "advisory"
    if re.match(r"(diagnose|debug|troubleshoot|investigate|reproduce)\b", text):
        return "troubleshooting"
    if re.match(r"(run|verify|test|validate)\b", text):
        return "verification"
    if re.match(r"(implement|fix|repair|resolve|correct|patch|add|create|build|update|change|modify|edit|write|refactor|rename|replace|remove|migrate|integrate|optimize|enable|disable|deploy|configure|harden|improve|extend|upgrade|install)\b", text):
        return "implementation"
    return "conversation"


def classify_task_type(requirements_text: str) -> TaskType:
    """Deterministically classify a requirement into a structured TaskType."""
    text = (requirements_text or "").strip()
    if not text:
        return TaskType.UNKNOWN
    if _SECURITY_RE.search(text):
        return TaskType.SECURITY_CHANGE
    intent = request_intent(text)
    if intent == "troubleshooting":
        return TaskType.TROUBLESHOOT
    if intent == "verification":
        return TaskType.VERIFICATION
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
    if intent == "implementation":
        return TaskType.NEW_FEATURE
    return TaskType.UNKNOWN


def _detect_test_command(workspace_dir: str) -> str:
    if workspace_dir:
        ws = os.path.realpath(workspace_dir)
        if os.path.isfile(os.path.join(ws, "pyproject.toml")) or os.path.isdir(os.path.join(ws, "tests")):
            return "pytest"
        if os.path.isfile(os.path.join(ws, "package.json")):
            return "npm test"
        try:
            if any(
                os.path.isfile(os.path.join(ws, n)) and (n.startswith("test_") or n.endswith("_test.py"))
                for n in os.listdir(ws)
            ):
                return r"(?:pytest|unittest)"
        except OSError:
            pass
    return "pytest"


_MENTIONED_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_./-]+\.(?:py|js|ts|tsx|go|rs|java|yaml|yml|toml|json|sql|sh))\b"
)


def _extract_relevant_paths_from_text(
    requirements_text: str,
    workspace_dir: str,
) -> tuple[list[str], list[str]]:
    """Return `(relevant_impl_paths, relevant_test_paths)` without fabricating missing paths."""
    impl_paths: list[str] = []
    test_paths: list[str] = []
    ws_real = os.path.realpath(workspace_dir) if workspace_dir else ""
    for m in _MENTIONED_FILE_RE.finditer(requirements_text or ""):
        raw = m.group(1).strip("./")
        base = os.path.basename(raw).lower()
        is_test = (
            raw.lower().startswith("tests/")
            or "/tests/" in raw.lower()
            or base.startswith("test_")
            or base.endswith("_test.py")
            or ".test." in base
            or ".spec." in base
        )
        if is_test:
            if raw not in test_paths:
                test_paths.append(raw)
        else:
            if raw not in impl_paths:
                impl_paths.append(raw)
            if ws_real:
                stem = os.path.splitext(base)[0]
                for cand in (f"tests/test_{stem}.py", f"test_{stem}.py", f"tests/{stem}_test.py"):
                    if os.path.isfile(os.path.join(ws_real, cand)) and cand not in test_paths:
                        test_paths.append(cand)
    return impl_paths, test_paths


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
        impl_paths, test_paths = _extract_relevant_paths_from_text(requirements_text, workspace_dir)
        criteria.append({
            "criterion_id": "user_e2e_verification",
            "description": "Execute explicit end-to-end verification against live/realistic target (dry-run insufficient).",
            "criterion_type": "e2e_tests",
            "type": "e2e_tests",
            "criterion_scope": "live_e2e",
            "required_method": "e2e_tests",
            "required_level": 5,
            "require_live_e2e": True,
            "allow_dry_run": False,
            "relevant_impl_paths": impl_paths,
            "relevant_test_paths": test_paths,
            "watched_paths": impl_paths,
            "provenance": RequirementProvenance.USER_EXPLICIT.value,
            "mandatory": True,
            "command_pattern": _detect_test_command(workspace_dir),
            "expected_behaviour": "Live end-to-end test exercises real behaviour end-to-end (no dry-run or bypassing mocks).",
            "evidence_needed": "Live E2E test execution with assertions covering target behaviour.",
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

    if task_type in (TaskType.TROUBLESHOOT, TaskType.VERIFICATION):
        description = ("Reproduce the symptom and verify the diagnosis against a control."
                       if task_type == TaskType.TROUBLESHOOT else "Verify the requested checks and report failures.")
        return [{"criterion_id": "requested_check", "description": description,
                 "criterion_type": "project_acceptance_tests", "mandatory": True,
                 "required_level": 5, "provenance": RequirementProvenance.AGENT_PROPOSED.value}], [], {
                     "required_methods": ["project_acceptance_tests"], "steps": [description]}

    if task_type == TaskType.BUG_FIX:
        impl_paths, test_paths = _extract_relevant_paths_from_text(text, workspace_dir)
        criteria = [
            {
                "criterion_id": "bug_repro_and_regression",
                "description": "Verify targeted regression check covering reported defect behaviour and affected paths passes after final edit.",
                "criterion_type": "regression_tests",
                "type": "regression_tests",
                "criterion_scope": "defect_regression",
                "required_method": "regression_tests",
                "required_level": 6,
                "require_defect_discrimination": True,
                "require_live_e2e": False,
                "relevant_impl_paths": impl_paths,
                "relevant_test_paths": test_paths,
                "watched_paths": impl_paths,
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
                "expected_behaviour": f"Regression test exercising defect behaviour ({text[:140]}) fails before fix or directly asserts fixed behaviour after final edit.",
                "evidence_needed": "Passing regression test demonstrating target execution, assertion on target output/side-effect, and defect-discriminating failure on pre-fix/defective baseline.",
            },
            {
                "criterion_id": "affected_tests_pass",
                "description": f"Affected existing project test suite passes ({test_cmd}).",
                "criterion_type": "unit_tests",
                "type": "unit_tests",
                "criterion_scope": "existing_suite",
                "required_method": "unit_tests",
                "required_level": 5,
                "require_live_e2e": False,
                "command_pattern": test_cmd,
                "expected_exit_code": 0,
                "relevant_impl_paths": impl_paths,
                "relevant_test_paths": test_paths,
                "watched_paths": impl_paths,
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
                "expected_behaviour": "Existing relevant project tests execute and pass against the current implementation.",
                "evidence_needed": "Passing suite execution covering affected module/tests with non-zero relevant assertions.",
            },
        ]
        plan = {
            "required_methods": ["regression_tests", "unit_tests"],
            "steps": [
                "Reproduce defect where feasible",
                "Apply minimal fix",
                "Run defect-targeted regression check with assertions",
                "Run affected existing test suite",
            ],
        }
        return criteria, questions, plan

    if task_type == TaskType.REFACTORING:
        if _BEHAVIOUR_CHANGE_HINT_RE.search(text):
            questions.append("Behavioural changes appear implied during refactoring; confirm whether external outputs should change.")
            return [], questions, {}
        impl_paths, test_paths = _extract_relevant_paths_from_text(text, workspace_dir)
        criteria = [
            {
                "criterion_id": "preserve_observable_behaviour",
                "description": f"Preserve externally observable behaviour; existing tests pass ({test_cmd}).",
                "criterion_type": "unit_tests",
                "type": "unit_tests",
                "criterion_scope": "existing_suite",
                "required_method": "unit_tests",
                "required_level": 5,
                "require_live_e2e": False,
                "command_pattern": test_cmd,
                "expected_exit_code": 0,
                "relevant_impl_paths": impl_paths,
                "relevant_test_paths": test_paths,
                "watched_paths": impl_paths,
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
                "expected_behaviour": "Externally observable behaviour remains unchanged across existing tests.",
                "evidence_needed": "Passing relevant unit tests with non-zero assertions after final edit.",
            },
            {
                "criterion_id": "verify_structural_change",
                "description": "Verify intended structural change and static checks without regression.",
                "criterion_type": "static_analysis",
                "type": "static_analysis",
                "criterion_scope": "static_analysis",
                "required_method": "static_analysis",
                "required_level": 2,
                "require_live_e2e": False,
                "relevant_impl_paths": impl_paths,
                "relevant_test_paths": [],
                "watched_paths": impl_paths,
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
                "expected_behaviour": "Static analysis / lint / type checks pass cleanly after refactoring.",
                "evidence_needed": "Passing static check invocation against current implementation.",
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
        impl_paths, test_paths = _extract_relevant_paths_from_text(text, workspace_dir)
        criteria = [
            {
                "criterion_id": "feature_acceptance_tests",
                "description": "Verify requested feature inputs, outputs, and acceptance behaviour via targeted tests.",
                "criterion_type": "unit_tests",
                "type": "unit_tests",
                "criterion_scope": "feature_acceptance",
                "required_method": "unit_tests",
                "required_level": 5,
                "require_live_e2e": False,
                "relevant_impl_paths": impl_paths,
                "relevant_test_paths": test_paths,
                "watched_paths": impl_paths,
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
                "expected_behaviour": f"Targeted acceptance tests verify requested behaviour ({text[:140]}) with concrete assertions.",
                "evidence_needed": "Passing feature-specific tests exercising new/modified behaviour with non-zero assertions.",
            },
            {
                "criterion_id": "feature_regression_suite",
                "description": f"Existing relevant regression tests pass ({test_cmd}) without breaking existing behaviour.",
                "criterion_type": "regression_tests",
                "type": "regression_tests",
                "criterion_scope": "regression_suite",
                "required_method": "regression_tests",
                "required_level": 5,
                "require_live_e2e": False,
                "command_pattern": test_cmd,
                "expected_exit_code": 0,
                "relevant_impl_paths": impl_paths,
                "relevant_test_paths": test_paths,
                "watched_paths": impl_paths,
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
                "expected_behaviour": "Existing project regression suite runs separately or across full suite and passes.",
                "evidence_needed": "Separate regression suite execution or full multi-file suite evidence with assertions.",
            },
        ]
        plan = {
            "required_methods": ["unit_tests", "regression_tests"],
            "steps": ["Implement feature", "Add and run targeted feature acceptance tests", "Run existing regression test suite"],
        }
        return criteria, questions, plan

    if task_type == TaskType.CONFIG_CHANGE:
        if not re.search(r"[=/._-]", text):
            questions.append("Clarify target environment, expected config values, and rollback scope.")
            return [], questions, {}
        impl_paths, test_paths = _extract_relevant_paths_from_text(text, workspace_dir)
        criteria = [
            {
                "criterion_id": "config_effective_state",
                "description": "Validate configuration syntax and effective resulting state within allowed scope.",
                "criterion_type": "command_exit_code",
                "type": "command_exit_code",
                "criterion_scope": "config_verification",
                "required_level": 2,
                "command_pattern": test_cmd,
                "expected_exit_code": 0,
                "relevant_impl_paths": impl_paths,
                "relevant_test_paths": test_paths,
                "watched_paths": impl_paths,
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
                "expected_behaviour": "Effective configuration validates cleanly and operational state matches requested change.",
                "evidence_needed": "Validation command exiting 0 with concrete operational output within scope.",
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
        impl_paths, test_paths = _extract_relevant_paths_from_text(text, workspace_dir)
        criteria = [
            {
                "criterion_id": "pipeline_reconciliation",
                "description": "Verify schema, transformation correctness, idempotency, and data reconciliation.",
                "criterion_type": "data_reconciliation",
                "type": "data_reconciliation",
                "criterion_scope": "data_pipeline",
                "required_level": 5,
                "relevant_impl_paths": impl_paths,
                "relevant_test_paths": test_paths,
                "watched_paths": impl_paths,
                "provenance": RequirementProvenance.AGENT_PROPOSED.value,
                "mandatory": True,
                "expected_behaviour": "Pipeline tests exercise transformation and assert input/output schema and count reconciliation.",
                "evidence_needed": "Executed tests or reconciliation checks demonstrating transformation and count/schema assertions.",
            },
        ]
        plan = {
            "required_methods": ["data_reconciliation", "unit_tests"],
            "steps": ["Validate input/output schemas", "Verify transformation and reconciliation checks"],
        }
        return criteria, questions, plan

    questions.append("Unable to derive unambiguous acceptance criteria from requirements; specify expected verifiable outcome.")
    return [], questions, {}


def _bind_approved_behavior_oracles(criteria: list[dict[str, Any]]) -> tuple[dict[str, str], list[str]]:
    """Bind explicitly approved behavior oracles to their initial criterion revision."""
    from agy_toolkit.behavioural_verifier import criterion_identity_fingerprint

    behavioral_types = {
        "unit_tests",
        "project_acceptance_tests",
        "regression_tests",
        "integration_tests",
        "e2e_tests",
        "data_reconciliation",
        "security_checks",
    }
    readiness: dict[str, str] = {}
    unresolved: list[str] = []
    for criterion in criteria:
        criterion_id = str(criterion.get("criterion_id") or "")
        criterion_type = str(criterion.get("criterion_type") or criterion.get("type") or "")
        if criterion_type not in behavioral_types or criterion.get("mandatory", True) is False:
            continue
        oracle = criterion.get("expected_behavior_spec")
        if not isinstance(oracle, dict):
            readiness[criterion_id] = "MISSING"
            unresolved.append(criterion_id)
            continue
        bound_oracle = dict(oracle)
        oracle_provenance = str(bound_oracle.get("provenance") or "")
        criterion_provenance = str(criterion.get("provenance") or "")
        provenance_matches = (
            oracle_provenance in {"USER_EXPLICIT", "USER_APPROVED"}
            if criterion_provenance == RequirementProvenance.USER_EXPLICIT.value
            else oracle_provenance == RequirementProvenance.PROJECT_SPEC.value
            if criterion_provenance == RequirementProvenance.PROJECT_SPEC.value
            else oracle_provenance == "USER_APPROVED"
        )
        oracle_kind = str(bound_oracle.get("kind") or "")
        oracle_shape_valid = (
            oracle_kind == "raises" and bool(str(bound_oracle.get("exception_type") or "").strip())
        ) or (
            oracle_kind in {"return_value", "comparison", "side_effect"}
            and "value" in bound_oracle
        )
        if (
            not provenance_matches
            or bound_oracle.get("approval_status") != "APPROVED"
            or not str(bound_oracle.get("oracle_id") or "").strip()
            or not str(bound_oracle.get("source_ref") or "").strip()
            or not oracle_shape_valid
        ):
            readiness[criterion_id] = "UNAPPROVED"
            unresolved.append(criterion_id)
            continue
        bound_oracle["criterion_id"] = criterion_id
        bound_oracle["criterion_revision"] = 1
        criterion["expected_behavior_spec"] = bound_oracle
        bound_oracle["criterion_spec_fingerprint"] = criterion_identity_fingerprint(criterion)
        readiness[criterion_id] = "APPROVED"
    return readiness, unresolved


def derive_acceptance_criteria(
    requirements_text: str,
    *,
    workspace_dir: str = "",
    explicit_criteria: list[dict[str, Any] | str] | None = None,
    spec_criteria: list[dict[str, Any]] | None = None,
    explicit_verification_plan: dict[str, Any] | None = None,
    authorization: dict[str, Any] | None = None,
    objective_id: str = "",
    target_resource: str = "",
    authorized: bool = False,
) -> dict[str, Any]:
    """Derive criteria, provenance, readiness, and verification plan using fail-closed policy.

    - Explicit user acceptance requirements always take precedence over inferred defaults.
    - Agent-proposed defaults carry `AGENT_PROPOSED` provenance and never overwrite user-explicit criteria.
    - Ambiguous or underspecified requirements mark `NEEDS_CRITERIA` with clarification questions.
    - Missing verification plan is marked `VERIFICATION_PLAN_MISSING` (distinct from `FAILED`).
    - High-risk security/IAM/billing/prod/data-loss changes require a valid structured authorization;
      requirement prose and bare `authorized=True` booleans never grant approval.
    """
    text = (requirements_text or "").strip()
    task_type = classify_task_type(text)
    high_risk = bool(_HIGH_RISK_RE.search(text)) or task_type == TaskType.SECURITY_CHANGE
    expected_targets = [target_resource] if target_resource else ([workspace_dir] if workspace_dir else None)
    auth_ok, auth_reason = validate_authorization(
        authorization,
        expected_action=task_type.value,
        expected_objective_id=objective_id,
        expected_targets=expected_targets,
    )
    # Bare `authorized=True` without a valid structured authorization record must fail closed.
    is_authorized = auth_ok
    _ = authorized  # retained strictly for call-signature backward compatibility; never trusts raw bool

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

    if explicit_criteria is None and not spec_list:
        proposed_criteria, questions, base_plan = _default_criteria_for_task_type(task_type, text, workspace_dir)
    else:
        base_plan = {}

    if user_criteria or spec_list:
        # User or spec criteria take precedence; combine with non-conflicting task defaults when explicit_criteria wasn't supplied
        req_methods = []
        for c in user_criteria + spec_list + proposed_criteria:
            ct = str(c.get("criterion_type") or c.get("type") or "command_execution")
            if ct not in req_methods:
                req_methods.append(ct)
        for rm in list(base_plan.get("required_methods") or []):
            if rm not in req_methods:
                req_methods.append(rm)
        if require_e2e and "e2e_tests" not in req_methods:
            req_methods.append("e2e_tests")
        steps = list(base_plan.get("steps") or ["Verify explicit user/spec criteria"])
        if require_e2e and "Run live E2E verification" not in steps:
            steps.append("Run live E2E verification")
        derived_plan = {"required_methods": req_methods, "steps": steps}
    else:
        derived_plan = base_plan

    combined_criteria = user_criteria + spec_list + proposed_criteria
    oracle_readiness, unresolved_oracle_criteria = _bind_approved_behavior_oracles(combined_criteria)
    verification_plan = explicit_verification_plan if explicit_verification_plan is not None else derived_plan

    if high_risk and not is_authorized:
        readiness = CriteriaReadiness.AUTHORIZATION_REQUIRED
        if not questions:
            questions.append("High-risk security, data-loss, IAM, billing, or production change requires explicit user authorization.")
    elif not combined_criteria or (questions and explicit_criteria is None and not spec_list):
        readiness = CriteriaReadiness.NEEDS_CRITERIA
        if not questions:
            questions.append("No verifiable acceptance criteria defined; specify testable success criteria.")
    elif not verification_plan or not isinstance(verification_plan, dict) or not verification_plan.get("required_methods"):
        readiness = CriteriaReadiness.VERIFICATION_PLAN_MISSING
    else:
        readiness = CriteriaReadiness.READY

    if unresolved_oracle_criteria:
        if readiness == CriteriaReadiness.READY:
            readiness = CriteriaReadiness.NEEDS_CRITERIA
        for criterion_id in unresolved_oracle_criteria:
            question = (
                f"Criterion '{criterion_id}' needs an explicitly approved, criterion-bound expected-behaviour oracle."
            )
            if question not in questions:
                questions.append(question)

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
        "authorization_reason": auth_reason if high_risk else "not_required",
        "criteria": combined_criteria,
        "oracle_readiness": oracle_readiness,
        "verification_plan": verification_plan if isinstance(verification_plan, dict) else {},
        "clarification_questions": questions,
    }
