"""Local Environment Classification & Bounded External Incident Registry (Stage 5, stdlib-only)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from enum import Enum
from pathlib import Path
from typing import Any

from agy_toolkit import config
from agy_toolkit.miner_core import atomic_write_text, file_lock


class EvidenceQuality(str, Enum):
    OFFICIAL = "OFFICIAL"
    MAINTAINER_CONFIRMED = "MAINTAINER_CONFIRMED"
    CORROBORATED = "CORROBORATED"
    COMMUNITY_REPORTED = "COMMUNITY_REPORTED"
    LOCALLY_REPRODUCED = "LOCALLY_REPRODUCED"
    UNVERIFIED = "UNVERIFIED"


class IncidentLifecycle(str, Enum):
    ACTIVE = "ACTIVE"
    RESOLVED = "RESOLVED"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    STALE = "STALE"


_ACTIONABLE_QUALITY = frozenset({
    EvidenceQuality.OFFICIAL.value,
    EvidenceQuality.MAINTAINER_CONFIRMED.value,
    EvidenceQuality.CORROBORATED.value,
    EvidenceQuality.LOCALLY_REPRODUCED.value,
})

_HTTP_429_RE = re.compile(r"\b(?:HTTP\s*429|429\s+Too\s+Many\s+Requests|status[=:\s]+429|rate[_ ]?limit|RESOURCE_EXHAUSTED)\b", re.I)
_PROVIDER_CTX_RE = re.compile(r"\b(gemini|vertex|google\s*cloud|gcp|github|openai|anthropic|pypi|npm|quota)\b", re.I)
_PRINT_PERM_RE = re.compile(
    r"(?:headless mode cannot prompt for|permission check failed for unsandboxed|denied_actions|required the \"command\" permission)",
    re.I,
)
_SERVICE_DISABLED_RE = re.compile(
    r"(?:SERVICE_DISABLED|API has not been used in project\s+\S+\s+before or it is disabled|Enable it by visiting)",
    re.I,
)
_IAM_PERM_RE = re.compile(r"\b(?:PERMISSION_DENIED|USER_PROJECT_DENIED|IAM_PERMISSION_DENIED)\b", re.I)
_AUTH_ERR_RE = re.compile(r"\b(?:UNAUTHENTICATED|HTTP\s*401|Invalid credentials|token expired)\b", re.I)
_MODEL_UNAVAIL_RE = re.compile(r"\b(?:model_not_found|models/\S+\s+is not found|unsupported model|NOT_FOUND.*model)\b", re.I)


def classify_local_environment_signal(
    *,
    command: str = "",
    output: str = "",
    error: str = "",
    exit_code: int | None = None,
    execution_mode: str = "",
    expect_output: bool = False,
) -> dict[str, Any]:
    """Distinguish environmental/platform/host limitations from implementation defects using context."""
    combined = f"{error or ''}\n{output or ''}".strip()

    if exit_code == 0 and expect_output and not (output or "").strip():
        return {
            "category": "missing_output_anomaly",
            "is_environment_issue": True,
            "is_implementation_defect": False,
            "blocking": True,
            "confidence": "high",
            "detail": "Process exited 0 with missing output where output was expected.",
            "remediation": "Re-run with explicit stdout/artifact verification; do not treat empty output as success.",
        }

    if _PRINT_PERM_RE.search(combined) or (execution_mode == "print" and "auto-denied" in combined.lower()):
        return {
            "category": "host_capability_limitation",
            "env_class": "print_mode_permission_denied",
            "is_environment_issue": True,
            "is_implementation_defect": False,
            "blocking": True,
            "confidence": "high",
            "detail": "Antigravity print mode cannot prompt interactively for unsandboxed/command permissions.",
            "remediation": "Configure explicit permissions.allow rules or run in interactive mode.",
        }

    if _SERVICE_DISABLED_RE.search(combined):
        return {
            "category": "gcp_api_configuration",
            "env_class": "SERVICE_DISABLED",
            "is_environment_issue": True,
            "is_implementation_defect": False,
            "blocking": True,
            "confidence": "high",
            "detail": "Target GCP API is not enabled in the configured project.",
            "remediation": "Enable the required GCP API or verify target project/billing-project.",
        }

    if _IAM_PERM_RE.search(combined):
        return {
            "category": "identity_authorization",
            "env_class": "PERMISSION_DENIED",
            "is_environment_issue": True,
            "is_implementation_defect": False,
            "blocking": True,
            "confidence": "high",
            "detail": "Identity lacks required IAM or quota-project authorization.",
            "remediation": "Verify IAM roles, ADC identity, or X-Goog-User-Project configuration.",
        }

    if _AUTH_ERR_RE.search(combined):
        return {
            "category": "authentication_limitation",
            "env_class": "UNAUTHENTICATED",
            "is_environment_issue": True,
            "is_implementation_defect": False,
            "blocking": True,
            "confidence": "high",
            "detail": "Missing or expired authentication credentials.",
            "remediation": "Refresh non-interactive credentials or re-authenticate.",
        }

    if _HTTP_429_RE.search(combined):
        prov_m = _PROVIDER_CTX_RE.search(f"{command}\n{combined}")
        provider = prov_m.group(1).lower() if prov_m else "unknown_provider"
        ambiguous = provider == "unknown_provider" and "resource_exhausted" not in combined.lower()
        return {
            "category": "provider_rate_limit_or_quota",
            "env_class": "HTTP_429",
            "provider": provider,
            "ambiguous_context": ambiguous,
            "is_environment_issue": True,
            "is_implementation_defect": False,
            "blocking": True,
            "confidence": "medium" if ambiguous else "high",
            "detail": (
                f"HTTP 429 / quota limit observed for {provider} (ambiguous context; not classified as code defect)."
                if ambiguous
                else f"Provider/service rate limit or quota exhaustion on {provider} (note: AGY quota_guard only monitors AGY quota)."
            ),
            "remediation": "Respect Retry-After / exponential backoff or verify external provider quota.",
        }

    if _MODEL_UNAVAIL_RE.search(combined):
        return {
            "category": "model_or_tool_availability",
            "env_class": "MODEL_UNAVAILABLE",
            "is_environment_issue": True,
            "is_implementation_defect": False,
            "blocking": True,
            "confidence": "high",
            "detail": "Requested model or endpoint is unavailable in the current tier/region.",
            "remediation": "Select an available model from `agy models` or supported region.",
        }

    return {
        "category": "none_or_implementation",
        "is_environment_issue": False,
        "is_implementation_defect": exit_code not in (0, None),
        "blocking": False,
        "confidence": "low",
        "detail": "",
        "remediation": "",
    }


def should_trigger_external_discovery(
    *,
    hook_event: str,
    host_version_changed: bool = False,
    local_env_signal: dict[str, Any] | None = None,
    repeated_unexplained_env_failures: int = 0,
    explicit_user_request: bool = False,
    security_advisory_signal: bool = False,
) -> tuple[bool, str]:
    """Relevance-driven activation policy: NEVER runs in synchronous PreToolUse."""
    if hook_event == "PreToolUse":
        return False, "forbidden_in_synchronous_pretooluse"
    if explicit_user_request:
        return True, "explicit_user_investigation"
    if security_advisory_signal:
        return True, "security_advisory"
    if host_version_changed:
        return True, "host_version_changed"
    if local_env_signal and local_env_signal.get("is_environment_issue"):
        return True, f"local_env_failure:{local_env_signal.get('env_class') or local_env_signal.get('category')}"
    if repeated_unexplained_env_failures >= 2:
        return True, "repeated_unexplained_env_failures"
    return False, "no_relevant_trigger"


def _sanitize_untrusted_text(text: str, max_len: int = 240) -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", str(text or "")).strip()
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    return cleaned[:max_len]


class PlatformIncidentRegistry:
    """Cached, bounded external ecosystem incident registry under `<cli_home>/platform_intel/incident_registry.json`."""

    def __init__(self, cli_home: str | None = None):
        base = cli_home or config.get_cli_home()
        self.base_dir = Path(os.path.realpath(base)) / "platform_intel"
        self.registry_path = self.base_dir / "incident_registry.json"

    def _load_raw(self) -> dict[str, Any]:
        if not self.registry_path.is_file():
            return {"schema_version": 1, "incidents": {}}
        try:
            data = json.loads(self.registry_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("incidents"), dict):
                return data
        except Exception:
            pass
        return {"schema_version": 1, "incidents": {}}

    def _save_raw(self, data: dict[str, Any]) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.base_dir, 0o700)
        except OSError:
            pass
        atomic_write_text(str(self.registry_path), json.dumps(data, indent=2) + "\n")
        try:
            os.chmod(self.registry_path, 0o600)
        except OSError:
            pass

    def record_incident(
        self,
        *,
        incident_id: str | None = None,
        source_url: str,
        product: str,
        affected_versions: list[str] | None = None,
        execution_mode: str = "any",
        region: str = "global",
        evidence_quality: str | EvidenceQuality = EvidenceQuality.COMMUNITY_REPORTED,
        lifecycle: str | IncidentLifecycle = IncidentLifecycle.ACTIVE,
        confidence: float = 0.3,
        reproduction_evidence: str = "",
        summary: str,
        workaround: str = "",
        observation_date: str = "",
    ) -> dict[str, Any]:
        """Store an external incident as untrusted data with explicit quality and lifecycle."""
        qual = EvidenceQuality(evidence_quality).value
        lc = IncidentLifecycle(lifecycle).value
        # Single community report without corroboration or local reproduction stays UNVERIFIED / non-rule
        if qual == EvidenceQuality.COMMUNITY_REPORTED.value and not reproduction_evidence:
            effective_verified = False
        else:
            effective_verified = qual in _ACTIONABLE_QUALITY

        iid = incident_id or f"inc_{hashlib.sha256(f'{source_url}:{summary}'.encode()).hexdigest()[:12]}"
        now_ts = time.time()
        record = {
            "incident_id": iid,
            "source_url": str(source_url)[:300],
            "observation_date": observation_date or time.strftime("%Y-%m-%d", time.gmtime(now_ts)),
            "product": str(product).lower().strip(),
            "affected_versions": list(affected_versions or ["*"]),
            "execution_mode": str(execution_mode or "any").lower(),
            "region": str(region or "global"),
            "evidence_quality": qual,
            "verified_for_advisory": effective_verified,
            "auto_promote_rule": False,  # External material NEVER auto-promotes to AGY rules
            "lifecycle": lc,
            "confidence": max(0.0, min(1.0, float(confidence))),
            "reproduction_evidence": _sanitize_untrusted_text(reproduction_evidence, 240),
            "summary": _sanitize_untrusted_text(summary, 280),
            "workaround": _sanitize_untrusted_text(workaround, 240),
            "last_reviewed_at": now_ts,
            "untrusted_data": True,
        }
        with file_lock(str(self.registry_path)):
            data = self._load_raw()
            data["incidents"][iid] = record
            self._save_raw(data)
        return record

    def update_lifecycle(self, incident_id: str, lifecycle: str | IncidentLifecycle) -> dict[str, Any] | None:
        lc = IncidentLifecycle(lifecycle).value
        with file_lock(str(self.registry_path)):
            data = self._load_raw()
            rec = data["incidents"].get(incident_id)
            if not rec:
                return None
            rec["lifecycle"] = lc
            rec["last_reviewed_at"] = time.time()
            self._save_raw(data)
            return rec

    def get_incident(self, incident_id: str) -> dict[str, Any] | None:
        return self._load_raw()["incidents"].get(incident_id)

    def get_applicable_incidents(
        self,
        *,
        product: str | None = None,
        version: str | None = None,
        execution_mode: str | None = None,
        include_unverified: bool = False,
    ) -> list[dict[str, Any]]:
        """Return ONLY ACTIVE, applicable incidents (never interrupts with RESOLVED/NOT_APPLICABLE/STALE)."""
        incidents = list(self._load_raw()["incidents"].values())
        out: list[dict[str, Any]] = []
        for rec in incidents:
            if rec.get("lifecycle") != IncidentLifecycle.ACTIVE.value:
                continue
            if not include_unverified and not rec.get("verified_for_advisory"):
                continue
            if product and rec.get("product") not in (product.lower(), "*"):
                continue
            aff_vers = rec.get("affected_versions") or ["*"]
            if version and "*" not in aff_vers and version not in aff_vers:
                continue
            rec_mode = rec.get("execution_mode", "any")
            if execution_mode and rec_mode not in ("any", execution_mode.lower()):
                continue
            out.append(rec)
        return out
