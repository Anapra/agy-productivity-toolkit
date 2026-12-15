"""Typed provenance envelope for verification evidence."""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


EVIDENCE_SCHEMA_VERSION = 1
_PIPELINE_ISSUER = object()


class EvidenceProvenance(str, Enum):
    STATIC_ANALYSIS = "STATIC_ANALYSIS"
    AGENT_REPORTED = "AGENT_REPORTED"
    HOST_COMMAND_EVENT = "HOST_COMMAND_EVENT"
    TEST_RUNNER_EVENT = "TEST_RUNNER_EVENT"
    RUNTIME_TARGET_EVENT = "RUNTIME_TARGET_EVENT"
    ASSERTION_EVENT = "ASSERTION_EVENT"
    ORACLE_VERIFIED_RESULT = "ORACLE_VERIFIED_RESULT"
    HISTORICAL_DEFECT_EVIDENCE = "HISTORICAL_DEFECT_EVIDENCE"
    USER_VERIFICATION = "USER_VERIFICATION"
    SYNTHETIC_TEST_FIXTURE = "SYNTHETIC_TEST_FIXTURE"
    MIGRATED_LEGACY = "MIGRATED_LEGACY"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class EvidenceEnvelope:
    evidence_id: str
    schema_version: int
    source_type: str
    source_event_id: str
    invocation_id: str
    session_id: str
    workspace_fingerprint: str
    objective_id: str
    objective_revision: int
    criterion_id: str
    criterion_revision: int
    criterion_spec_fingerprint: str
    oracle_id: str
    oracle_revision: int
    test_identity: tuple[str, ...]
    test_fingerprint: str
    implementation_fingerprint: str
    test_file_fingerprints: dict[str, str]
    implementation_file_fingerprints: dict[str, str]
    execution_sequence: int
    observed_events: tuple[dict[str, Any], ...]
    provenance: EvidenceProvenance
    observation_completeness: str
    trust_boundary: str
    derived_attributes: dict[str, Any]
    _issuer_token: object | None = field(default=None, repr=False, compare=False)

    @classmethod
    def _issue_from_runtime_pipeline(cls, **values: Any) -> EvidenceEnvelope:
        return cls(**values, _issuer_token=_PIPELINE_ISSUER)

    @property
    def pipeline_issued(self) -> bool:
        return self._issuer_token is _PIPELINE_ISSUER

    @classmethod
    def from_mapping(cls, value: Any) -> EvidenceEnvelope | None:
        if not isinstance(value, dict):
            return None
        try:
            provenance = EvidenceProvenance(str(value.get("provenance") or "UNKNOWN"))
            identity = value.get("test_identity")
            events = value.get("observed_events")
            attributes = value.get("derived_attributes")
            test_fingerprints = value.get("test_file_fingerprints")
            implementation_fingerprints = value.get("implementation_file_fingerprints")
            if (
                not isinstance(identity, (list, tuple))
                or any(not isinstance(node, str) or not node for node in identity)
                or not isinstance(events, (list, tuple))
                or any(not isinstance(event, dict) for event in events)
                or not isinstance(attributes, dict)
                or not isinstance(test_fingerprints, dict)
                or not isinstance(implementation_fingerprints, dict)
            ):
                return None
            envelope = cls(
                evidence_id=str(value.get("evidence_id") or ""),
                schema_version=int(value.get("schema_version") or 0),
                source_type=str(value.get("source_type") or ""),
                source_event_id=str(value.get("source_event_id") or ""),
                invocation_id=str(value.get("invocation_id") or ""),
                session_id=str(value.get("session_id") or ""),
                workspace_fingerprint=str(value.get("workspace_fingerprint") or ""),
                objective_id=str(value.get("objective_id") or ""),
                objective_revision=int(value.get("objective_revision") or 0),
                criterion_id=str(value.get("criterion_id") or ""),
                criterion_revision=int(value.get("criterion_revision") or 0),
                criterion_spec_fingerprint=str(value.get("criterion_spec_fingerprint") or ""),
                oracle_id=str(value.get("oracle_id") or ""),
                oracle_revision=int(value.get("oracle_revision") or 0),
                test_identity=tuple(identity),
                test_fingerprint=str(value.get("test_fingerprint") or ""),
                implementation_fingerprint=str(value.get("implementation_fingerprint") or ""),
                test_file_fingerprints={
                    str(path): str(fingerprint)
                    for path, fingerprint in test_fingerprints.items()
                },
                implementation_file_fingerprints={
                    str(path): str(fingerprint)
                    for path, fingerprint in implementation_fingerprints.items()
                },
                execution_sequence=int(value.get("execution_sequence") or 0),
                observed_events=tuple(dict(event) for event in events),
                provenance=provenance,
                observation_completeness=str(value.get("observation_completeness") or ""),
                trust_boundary=str(value.get("trust_boundary") or ""),
                derived_attributes=dict(attributes),
            )
        except (TypeError, ValueError, OverflowError):
            return None
        return envelope

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value.pop("_issuer_token", None)
        value["provenance"] = self.provenance.value
        value["test_identity"] = list(self.test_identity)
        value["observed_events"] = [dict(event) for event in self.observed_events]
        return value


def new_evidence_id() -> str:
    return f"ev_{uuid.uuid4().hex}"


def fingerprint_workspace(workspace: str) -> str:
    return hashlib.sha256(workspace.encode("utf-8")).hexdigest()


def stable_fingerprint(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
