"""Durable, ACID, revision-controlled Outcome Supervisor Store (SQLite WAL + fcntl, stdlib-only)."""
from __future__ import annotations

import contextlib
import fcntl
import glob
import hashlib
import json
import os
import sqlite3
import time
import uuid
from enum import Enum
from pathlib import Path
from typing import Any, Iterator

from agy_toolkit.evidence_envelope import stable_fingerprint

SCHEMA_VERSION = 3


class ObjectiveLifecycle(str, Enum):
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    NEEDS_CRITERIA = "NEEDS_CRITERIA"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    NEEDS_WORK = "NEEDS_WORK"
    BLOCKED = "BLOCKED"
    SUPERSEDED = "SUPERSEDED"
    REOPENED = "REOPENED"
    ABANDONED = "ABANDONED"


class CriterionState(str, Enum):
    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    VERIFIED = "VERIFIED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    DISPROVEN = "DISPROVEN"
    STALE = "STALE"
    NEEDS_REVIEW = "NEEDS_REVIEW"


LEGAL_OBJECTIVE_TRANSITIONS: dict[ObjectiveLifecycle, frozenset[ObjectiveLifecycle]] = {
    ObjectiveLifecycle.DRAFT: frozenset({
        ObjectiveLifecycle.ACTIVE,
        ObjectiveLifecycle.NEEDS_CRITERIA,
        ObjectiveLifecycle.BLOCKED,
        ObjectiveLifecycle.ABANDONED,
        ObjectiveLifecycle.SUPERSEDED,
    }),
    ObjectiveLifecycle.NEEDS_CRITERIA: frozenset({
        ObjectiveLifecycle.ACTIVE,
        ObjectiveLifecycle.VERIFYING,
        ObjectiveLifecycle.BLOCKED,
        ObjectiveLifecycle.ABANDONED,
        ObjectiveLifecycle.SUPERSEDED,
    }),
    ObjectiveLifecycle.ACTIVE: frozenset({
        ObjectiveLifecycle.NEEDS_CRITERIA,
        ObjectiveLifecycle.VERIFYING,
        ObjectiveLifecycle.COMPLETED,
        ObjectiveLifecycle.NEEDS_WORK,
        ObjectiveLifecycle.BLOCKED,
        ObjectiveLifecycle.SUPERSEDED,
        ObjectiveLifecycle.ABANDONED,
    }),
    ObjectiveLifecycle.VERIFYING: frozenset({
        ObjectiveLifecycle.COMPLETED,
        ObjectiveLifecycle.NEEDS_WORK,
        ObjectiveLifecycle.BLOCKED,
        ObjectiveLifecycle.ACTIVE,
        ObjectiveLifecycle.NEEDS_CRITERIA,
        ObjectiveLifecycle.SUPERSEDED,
    }),
    ObjectiveLifecycle.NEEDS_WORK: frozenset({
        ObjectiveLifecycle.ACTIVE,
        ObjectiveLifecycle.VERIFYING,
        ObjectiveLifecycle.NEEDS_CRITERIA,
        ObjectiveLifecycle.BLOCKED,
        ObjectiveLifecycle.COMPLETED,
        ObjectiveLifecycle.SUPERSEDED,
        ObjectiveLifecycle.ABANDONED,
    }),
    ObjectiveLifecycle.BLOCKED: frozenset({
        ObjectiveLifecycle.ACTIVE,
        ObjectiveLifecycle.NEEDS_CRITERIA,
        ObjectiveLifecycle.VERIFYING,
        ObjectiveLifecycle.NEEDS_WORK,
        ObjectiveLifecycle.COMPLETED,
        ObjectiveLifecycle.SUPERSEDED,
        ObjectiveLifecycle.ABANDONED,
    }),
    ObjectiveLifecycle.COMPLETED: frozenset({
        ObjectiveLifecycle.REOPENED,
        ObjectiveLifecycle.SUPERSEDED,
    }),
    ObjectiveLifecycle.REOPENED: frozenset({
        ObjectiveLifecycle.ACTIVE,
        ObjectiveLifecycle.NEEDS_CRITERIA,
        ObjectiveLifecycle.VERIFYING,
        ObjectiveLifecycle.NEEDS_WORK,
        ObjectiveLifecycle.BLOCKED,
        ObjectiveLifecycle.COMPLETED,
        ObjectiveLifecycle.SUPERSEDED,
        ObjectiveLifecycle.ABANDONED,
    }),
    ObjectiveLifecycle.SUPERSEDED: frozenset(),
    ObjectiveLifecycle.ABANDONED: frozenset({ObjectiveLifecycle.REOPENED}),
}


class OutcomeStoreError(Exception):
    """Base error for OutcomeStore operations."""


class RevisionConflictError(OutcomeStoreError):
    """Raised when optimistic CAS revision check fails."""


class InvalidTransitionError(OutcomeStoreError):
    """Raised on illegal lifecycle transition."""


class PersistenceUnavailableError(OutcomeStoreError):
    """Raised when SQLite persistence cannot be safely read or committed."""


_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at REAL NOT NULL,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS objectives (
    objective_id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    title TEXT NOT NULL,
    original_requirements TEXT NOT NULL,
    explicit_constraints_json TEXT NOT NULL,
    requirement_provenance TEXT NOT NULL,
    task_type TEXT NOT NULL DEFAULT 'unknown',
    lifecycle_state TEXT NOT NULL,
    criteria_readiness TEXT NOT NULL,
    verification_plan_json TEXT NOT NULL,
    permitted_targets_json TEXT NOT NULL,
    max_redirects INTEGER NOT NULL DEFAULT 2,
    redirect_count INTEGER NOT NULL DEFAULT 0,
    last_guidance TEXT NOT NULL DEFAULT '',
    completion_reason TEXT NOT NULL DEFAULT '',
    blockage_reason TEXT NOT NULL DEFAULT '',
    last_decision TEXT NOT NULL DEFAULT '',
    last_host_response_json TEXT NOT NULL DEFAULT '{}',
    associated_sessions_json TEXT NOT NULL,
    active_session_id TEXT NOT NULL DEFAULT '',
    current_change_fingerprint TEXT NOT NULL DEFAULT '',
    capture_completeness TEXT NOT NULL DEFAULT 'unknown',
    require_live_e2e INTEGER NOT NULL DEFAULT 0,
    requires_authorization INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL
);

CREATE TABLE IF NOT EXISTS objective_sessions (
    objective_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    associated_at REAL NOT NULL,
    PRIMARY KEY (objective_id, session_id)
);

CREATE TABLE IF NOT EXISTS criteria (
    criterion_id TEXT NOT NULL,
    objective_id TEXT NOT NULL,
    description TEXT NOT NULL,
    criterion_type TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    provenance TEXT NOT NULL,
    mandatory INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL,
    evidence_refs_json TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL,
    PRIMARY KEY (objective_id, criterion_id)
);

CREATE TABLE IF NOT EXISTS objective_events (
    event_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    objective_id TEXT NOT NULL,
    objective_revision INTEGER NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS change_sets (
    change_set_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    objective_id TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL,
    changed_files_json TEXT NOT NULL,
    capture_completeness TEXT NOT NULL,
    missing_sources_json TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS verification_records (
    verification_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    objective_id TEXT NOT NULL,
    criterion_id TEXT NOT NULL,
    method_id TEXT NOT NULL,
    method_kind TEXT NOT NULL,
    test_manifest_json TEXT NOT NULL,
    evidence_ref TEXT NOT NULL,
    sequence_num INTEGER NOT NULL,
    executed_at REAL NOT NULL,
    exit_status INTEGER,
    tests_executed INTEGER NOT NULL DEFAULT 0,
    passed_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    result_summary TEXT NOT NULL DEFAULT '',
    input_expected_json TEXT NOT NULL DEFAULT '{}',
    mock_info_json TEXT NOT NULL DEFAULT '{}',
    impl_fingerprint TEXT NOT NULL DEFAULT '',
    test_fingerprint TEXT NOT NULL DEFAULT '',
    verification_scope TEXT NOT NULL DEFAULT '',
    provenance TEXT NOT NULL,
    verification_level INTEGER NOT NULL,
    evidence_status TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    behavioural_evidence_json TEXT NOT NULL DEFAULT '{}',
    evidence_envelope_json TEXT NOT NULL DEFAULT '{}',
    source_event_id TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS contradictions (
    contradiction_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    objective_id TEXT NOT NULL,
    criterion_id TEXT NOT NULL,
    previous_claim TEXT NOT NULL DEFAULT '',
    previous_verification_refs_json TEXT NOT NULL,
    previous_method_id TEXT NOT NULL DEFAULT '',
    user_correction TEXT NOT NULL,
    source TEXT NOT NULL,
    correction_ts REAL NOT NULL,
    user_supplied_repro INTEGER NOT NULL DEFAULT 0,
    agy_reproduced INTEGER NOT NULL DEFAULT 0,
    repro_evidence_ref TEXT NOT NULL DEFAULT '',
    repro_state TEXT NOT NULL,
    dispute_status TEXT NOT NULL,
    required_reassessment TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS discredited_methods (
    entry_id TEXT PRIMARY KEY,
    objective_id TEXT NOT NULL,
    criterion_id TEXT NOT NULL,
    defect_key TEXT NOT NULL,
    method_id TEXT NOT NULL,
    status TEXT NOT NULL,
    contradiction_id TEXT NOT NULL DEFAULT '',
    material_improvement_note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(objective_id, criterion_id, defect_key, method_id)
);

CREATE TABLE IF NOT EXISTS async_jobs (
    job_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    objective_id TEXT NOT NULL,
    objective_revision INTEGER NOT NULL,
    criterion_revisions_json TEXT NOT NULL,
    impl_fingerprint TEXT NOT NULL,
    evidence_watermark TEXT NOT NULL DEFAULT '',
    source_event_ids_json TEXT NOT NULL,
    job_type TEXT NOT NULL,
    status TEXT NOT NULL,
    lease_owner TEXT NOT NULL DEFAULT '',
    lease_expires_at REAL,
    diagnostic_result_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_obj_sessions_sid ON objective_sessions(session_id);
CREATE INDEX IF NOT EXISTS idx_events_obj ON objective_events(objective_id, created_at);
CREATE INDEX IF NOT EXISTS idx_verif_obj_crit ON verification_records(objective_id, criterion_id, sequence_num);
CREATE INDEX IF NOT EXISTS idx_contra_obj ON contradictions(objective_id, dispute_status);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON async_jobs(status, lease_expires_at);
"""


def _safe_chmod(path: Path | str, mode: int) -> None:
    try:
        if os.path.exists(path):
            os.chmod(path, mode)
    except OSError:
        pass


def _json_loads_safe(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _criterion_required_level(criterion: dict[str, Any]) -> int:
    spec = criterion.get("spec") if isinstance(criterion.get("spec"), dict) else criterion
    try:
        if spec.get("required_level") is not None:
            return int(spec["required_level"])
    except (TypeError, ValueError):
        pass
    if spec.get("require_defect_discrimination") or spec.get("criterion_scope") == "defect_regression":
        return 6
    criterion_type = str(criterion.get("criterion_type") or "")
    return 2 if criterion_type in {"command_execution", "command_exit_code", "static_analysis"} else 5


def _has_authoritative_verification(
    conn: sqlite3.Connection,
    objective: dict[str, Any],
    criterion: dict[str, Any],
    *,
    evidence_refs: list[str] | None = None,
) -> bool:
    criterion_id = str(criterion.get("criterion_id") or "")
    spec = criterion.get("spec") if isinstance(criterion.get("spec"), dict) else criterion
    revision = int(criterion.get("revision") or 0)
    required_level = _criterion_required_level(criterion)
    refs = set(evidence_refs or [])
    rows = conn.execute(
        "SELECT verification_id, executed_at, verification_level, behavioural_evidence_json, "
        "impl_fingerprint, test_fingerprint, "
        "evidence_envelope_json, source_event_id FROM verification_records "
        "WHERE objective_id = ? AND criterion_id = ? AND evidence_status = 'VALID' "
        "AND verification_level >= ? ORDER BY sequence_num DESC",
        (objective["objective_id"], criterion_id, required_level),
    ).fetchall()
    workspace_fingerprint = hashlib.sha256(
        os.path.realpath(str(objective.get("workspace") or "")).encode("utf-8")
    ).hexdigest()
    expected_oracle = spec.get("expected_behavior_spec")
    expected_oracle_id = str(expected_oracle.get("oracle_id") or "") if isinstance(expected_oracle, dict) else ""
    cutoff = max((event["created_at"] for event in objective.get("events", [])
                  if event["event_type"] == "CRITERIA_UPDATED"), default=0)
    for row in rows:
        if row["executed_at"] <= cutoff:
            continue
        verification_id = str(row["verification_id"])
        if refs and verification_id not in refs:
            continue
        if required_level < 3:
            return True
        envelope = _json_loads_safe(row["evidence_envelope_json"], {})
        behavioural = _json_loads_safe(row["behavioural_evidence_json"], {})
        derived = envelope.get("derived_attributes") if isinstance(envelope, dict) else None
        if not isinstance(envelope, dict) or not isinstance(derived, dict):
            continue
        if (
            not row["source_event_id"]
            or envelope.get("source_event_id") != row["source_event_id"]
            or envelope.get("provenance") != "TEST_RUNNER_EVENT"
            or envelope.get("source_type") != "TEST_RUNNER_EVENT"
            or envelope.get("observation_completeness") != "COMPLETE"
            or envelope.get("trust_boundary") != "host_dispatched_post_tool_same_user_process"
            or envelope.get("objective_id") != objective["objective_id"]
            or envelope.get("criterion_id") != criterion_id
            or envelope.get("criterion_revision") != revision
            or envelope.get("criterion_spec_fingerprint") != behavioural.get("criterion_spec_fingerprint")
            or envelope.get("workspace_fingerprint") != workspace_fingerprint
            or not envelope.get("session_id")
            or envelope.get("session_id") not in objective.get("associated_sessions", [])
            or envelope.get("oracle_id") != expected_oracle_id
            or envelope.get("oracle_revision") != (revision if expected_oracle_id else 0)
            or envelope.get("implementation_fingerprint")
            != stable_fingerprint(envelope.get("implementation_file_fingerprints") or {})
            or envelope.get("test_fingerprint")
            != stable_fingerprint(envelope.get("test_file_fingerprints") or {})
            or row["impl_fingerprint"] != envelope.get("implementation_fingerprint")
            or row["test_fingerprint"] != envelope.get("test_fingerprint")
            or derived.get("ambiguous_requires_review") is not False
            or behavioural.get("ambiguous_requires_review") is not False
            or behavioural.get("analysis_status") == "AMBIGUOUS_REQUIRES_REVIEW"
            or behavioural.get("ambiguous_indirect") is True
            or derived.get("runtime_execution_observed") is not True
            or derived.get("assertion_observed") is not True
            or derived.get("behavior_linked") is not True
            or derived.get("expected_behavior_verified") is not True
        ):
            continue
        if required_level >= 6 and derived.get("defect_discriminated") is not True:
            continue
        return True
    return False


_INITIALIZED_DB_PATHS: set[str] = set()


class OutcomeStore:
    """Durable ACID SQLite-backed Outcome Supervisor store under `<auth_dir>/outcome_supervisor.db`."""

    def __init__(self, workspace: str, auth_state_dir: str | None = None):
        self.workspace = os.path.realpath(workspace)
        ws_hash = hashlib.sha256(self.workspace.encode("utf-8")).hexdigest()[:16]
        base_auth = auth_state_dir or os.environ.get("AGY_SUPERVISOR_STATE_DIR", "").strip()
        if not base_auth:
            base_auth = os.path.expanduser("~/.local/share/agy-toolkit/supervisor")
        self.auth_dir = Path(os.path.realpath(base_auth)) / ws_hash
        self.db_path = self.auth_dir / "outcome_supervisor.db"
        self.lock_path = self.auth_dir / "outcome_supervisor.db.lock"
        self.legacy_state_dir = Path(self.workspace) / ".agy" / "supervisor"
        db_key = str(self.db_path)
        if db_key not in _INITIALIZED_DB_PATHS or not self.db_path.is_file():
            self._init_db()
            _INITIALIZED_DB_PATHS.add(db_key)

    def _ensure_dirs(self) -> None:
        self.auth_dir.mkdir(parents=True, exist_ok=True)
        _safe_chmod(self.auth_dir, 0o700)

    def _fix_db_perms(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.db_path) + suffix)
            _safe_chmod(p, 0o600)
        _safe_chmod(self.lock_path, 0o600)

    @contextlib.contextmanager
    def _tx(self, *, write: bool = True, init_wal: bool = False) -> Iterator[sqlite3.Connection]:
        self._ensure_dirs()
        conn: sqlite3.Connection | None = None
        try:
            with open(self.lock_path, "a+", encoding="utf-8") as lfh:
                _safe_chmod(self.lock_path, 0o600)
                fcntl.flock(lfh.fileno(), fcntl.LOCK_EX if write else fcntl.LOCK_SH)
                try:
                    conn = sqlite3.connect(
                        str(self.db_path),
                        timeout=5.0,
                        isolation_level=None,
                    )
                    conn.row_factory = sqlite3.Row
                    conn.execute("PRAGMA busy_timeout = 5000")
                    conn.execute("PRAGMA foreign_keys = OFF")
                    if init_wal and write:
                        conn.execute("PRAGMA journal_mode = WAL")
                    if write:
                        conn.execute("PRAGMA synchronous = NORMAL")
                        conn.execute("BEGIN IMMEDIATE")
                    else:
                        conn.execute("BEGIN")
                    yield conn
                    if conn.in_transaction:
                        if write:
                            conn.execute("COMMIT")
                        else:
                            conn.execute("ROLLBACK")
                except Exception:
                    if conn is not None and conn.in_transaction:
                        try:
                            conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                    raise
                finally:
                    if conn is not None:
                        conn.close()
                    if write:
                        self._fix_db_perms()
                    fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
        except sqlite3.Error as exc:
            raise PersistenceUnavailableError(f"SQLite persistence error: {exc}") from exc

    def _init_db(self) -> None:
        with self._tx(write=True, init_wal=True) as conn:
            conn.executescript(_DDL)
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(verification_records)").fetchall()
            }
            if "behavioural_evidence_json" not in cols:
                conn.execute(
                    "ALTER TABLE verification_records ADD COLUMN behavioural_evidence_json TEXT NOT NULL DEFAULT '{}'"
                )
            if "evidence_envelope_json" not in cols:
                conn.execute(
                    "ALTER TABLE verification_records ADD COLUMN evidence_envelope_json TEXT NOT NULL DEFAULT '{}'"
                )
            if "source_event_id" not in cols:
                conn.execute(
                    "ALTER TABLE verification_records ADD COLUMN source_event_id TEXT NOT NULL DEFAULT ''"
                )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_verification_source_event "
                "ON verification_records(objective_id, criterion_id, source_event_id) "
                "WHERE source_event_id != ''"
            )
            row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
            cur_v = int(row["v"]) if row and row["v"] is not None else 0
            if cur_v < 1:
                conn.execute(
                    "INSERT OR REPLACE INTO schema_migrations (version, applied_at, notes) VALUES (?, ?, ?)",
                    (1, time.time(), "Initial Outcome Supervisor schema v1"),
                )
            if cur_v < SCHEMA_VERSION:
                conn.execute(
                    "INSERT OR REPLACE INTO schema_migrations (version, applied_at, notes) VALUES (?, ?, ?)",
                    (SCHEMA_VERSION, time.time(), "Persist provenance-bound verification evidence envelopes"),
                )

    def _append_event(
        self,
        conn: sqlite3.Connection,
        *,
        objective_id: str,
        objective_revision: int,
        event_type: str,
        session_id: str = "",
        from_state: str | None = None,
        to_state: str | None = None,
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        created_at: float | None = None,
    ) -> str:
        if idempotency_key:
            existing = conn.execute(
                "SELECT event_id FROM objective_events WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing:
                return str(existing["event_id"])
        event_id = f"evt_{uuid.uuid4().hex[:16]}"
        conn.execute(
            """
            INSERT INTO objective_events (
                event_id, idempotency_key, objective_id, objective_revision,
                session_id, event_type, from_state, to_state, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                idempotency_key,
                objective_id,
                objective_revision,
                session_id or "",
                event_type,
                from_state,
                to_state,
                json.dumps(payload or {}, sort_keys=True),
                created_at if created_at is not None else time.time(),
            ),
        )
        return event_id

    def create_objective(
        self,
        *,
        objective_id: str | None = None,
        title: str,
        original_requirements: str,
        explicit_constraints: list[str] | None = None,
        requirement_provenance: str = "USER_EXPLICIT",
        task_type: str = "unknown",
        lifecycle_state: str | ObjectiveLifecycle = ObjectiveLifecycle.ACTIVE,
        criteria_readiness: str = "READY",
        criteria: list[dict[str, Any]] | None = None,
        verification_plan: dict[str, Any] | None = None,
        permitted_targets: list[str] | None = None,
        max_redirects: int = 2,
        session_id: str = "",
        require_live_e2e: bool = False,
        requires_authorization: bool = False,
        expires_at: float | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Create a durable objective with criteria and initial event atomically."""
        now = time.time()
        obj_id = objective_id or f"obj_{uuid.uuid4().hex[:12]}"
        lc = ObjectiveLifecycle(lifecycle_state).value
        if lc == ObjectiveLifecycle.COMPLETED.value:
            raise InvalidTransitionError("Cannot create an objective in COMPLETED state")
        sessions = [session_id] if session_id else []
        targets = permitted_targets if permitted_targets else [self.workspace]

        with self._tx(write=True) as conn:
            if idempotency_key:
                dup = conn.execute(
                    "SELECT objective_id FROM objective_events WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if dup:
                    return self._load_objective_conn(conn, str(dup["objective_id"]))  # type: ignore[return-value]

            existing = conn.execute(
                "SELECT objective_id FROM objectives WHERE objective_id = ?",
                (obj_id,),
            ).fetchone()
            if existing:
                return self._load_objective_conn(conn, obj_id)  # type: ignore[return-value]

            conn.execute(
                """
                INSERT INTO objectives (
                    objective_id, workspace, title, original_requirements,
                    explicit_constraints_json, requirement_provenance, task_type,
                    lifecycle_state, criteria_readiness, verification_plan_json,
                    permitted_targets_json, max_redirects, redirect_count,
                    last_guidance, completion_reason, blockage_reason,
                    last_decision, last_host_response_json,
                    associated_sessions_json, active_session_id,
                    current_change_fingerprint, capture_completeness,
                    require_live_e2e, requires_authorization,
                    revision, created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', '', '', '', '{}', ?, ?, '', 'unknown', ?, ?, 1, ?, ?, ?)
                """,
                (
                    obj_id,
                    self.workspace,
                    title[:240],
                    original_requirements,
                    json.dumps(list(explicit_constraints or [])),
                    requirement_provenance,
                    task_type,
                    lc,
                    criteria_readiness,
                    json.dumps(verification_plan or {}),
                    json.dumps(targets),
                    int(max_redirects),
                    json.dumps(sessions),
                    session_id or "",
                    1 if require_live_e2e else 0,
                    1 if requires_authorization else 0,
                    now,
                    now,
                    expires_at,
                ),
            )
            if session_id:
                conn.execute(
                    "INSERT OR IGNORE INTO objective_sessions (objective_id, session_id, associated_at) VALUES (?, ?, ?)",
                    (obj_id, session_id, now),
                )
            for idx, crit in enumerate(criteria or [], 1):
                cid = str(crit.get("criterion_id") or crit.get("id") or f"crit_{idx}")
                desc = str(crit.get("description") or cid)
                ctype = str(crit.get("criterion_type") or crit.get("type") or "command_exit_code")
                prov = str(crit.get("provenance") or requirement_provenance)
                mandatory = 1 if crit.get("mandatory", True) else 0
                cstate = CriterionState(str(crit.get("state") or CriterionState.PENDING.value)).value
                if cstate == CriterionState.VERIFIED.value:
                    raise InvalidTransitionError("Criteria must be verified by the evidence ledger")
                ev_refs = list(crit.get("evidence_refs") or [])
                conn.execute(
                    """
                    INSERT INTO criteria (
                        criterion_id, objective_id, description, criterion_type,
                        spec_json, provenance, mandatory, state, evidence_refs_json,
                        revision, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        cid,
                        obj_id,
                        desc,
                        ctype,
                        json.dumps(crit),
                        prov,
                        mandatory,
                        cstate,
                        json.dumps(ev_refs),
                        now,
                    ),
                )
            self._append_event(
                conn,
                objective_id=obj_id,
                objective_revision=1,
                event_type="OBJECTIVE_CREATED",
                session_id=session_id,
                from_state=None,
                to_state=lc,
                payload={"criteria_readiness": criteria_readiness, "criteria_count": len(criteria or [])},
                idempotency_key=idempotency_key,
                created_at=now,
            )
            return self._load_objective_conn(conn, obj_id)  # type: ignore[return-value]

    def _load_objective_conn(self, conn: sqlite3.Connection, objective_id: str) -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM objectives WHERE objective_id = ?", (objective_id,)).fetchone()
        if not row:
            return None
        crit_rows = conn.execute(
            "SELECT * FROM criteria WHERE objective_id = ? ORDER BY rowid ASC",
            (objective_id,),
        ).fetchall()
        criteria = []
        for cr in crit_rows:
            spec = _json_loads_safe(cr["spec_json"], {})
            criteria.append({
                "criterion_id": cr["criterion_id"],
                "objective_id": cr["objective_id"],
                "description": cr["description"],
                "criterion_type": cr["criterion_type"],
                "spec": spec,
                "provenance": cr["provenance"],
                "mandatory": bool(cr["mandatory"]),
                "state": cr["state"],
                "evidence_refs": _json_loads_safe(cr["evidence_refs_json"], []),
                "revision": int(cr["revision"]),
                "updated_at": float(cr["updated_at"]),
            })
        evt_rows = conn.execute(
            "SELECT event_id, objective_revision, session_id, event_type, from_state, to_state, payload_json, created_at "
            "FROM objective_events WHERE objective_id = ? ORDER BY created_at ASC, rowid ASC",
            (objective_id,),
        ).fetchall()
        events = [
            {
                "event_id": er["event_id"],
                "objective_revision": int(er["objective_revision"]),
                "session_id": er["session_id"],
                "event_type": er["event_type"],
                "from_state": er["from_state"],
                "to_state": er["to_state"],
                "payload": _json_loads_safe(er["payload_json"], {}),
                "created_at": float(er["created_at"]),
            }
            for er in evt_rows
        ]
        return {
            "criteria_epoch": max((e["objective_revision"] for e in events if e["event_type"] == "CRITERIA_UPDATED"), default=1),
            "objective_id": row["objective_id"],
            "workspace": row["workspace"],
            "title": row["title"],
            "original_requirements": row["original_requirements"],
            "explicit_constraints": _json_loads_safe(row["explicit_constraints_json"], []),
            "requirement_provenance": row["requirement_provenance"],
            "task_type": row["task_type"],
            "lifecycle_state": row["lifecycle_state"],
            "criteria_readiness": row["criteria_readiness"],
            "verification_plan": _json_loads_safe(row["verification_plan_json"], {}),
            "permitted_targets": _json_loads_safe(row["permitted_targets_json"], []),
            "max_redirects": int(row["max_redirects"]),
            "redirect_count": int(row["redirect_count"]),
            "last_guidance": row["last_guidance"],
            "completion_reason": row["completion_reason"],
            "blockage_reason": row["blockage_reason"],
            "last_decision": row["last_decision"],
            "last_host_response": _json_loads_safe(row["last_host_response_json"], {}),
            "associated_sessions": _json_loads_safe(row["associated_sessions_json"], []),
            "active_session_id": row["active_session_id"],
            "current_change_fingerprint": row["current_change_fingerprint"],
            "capture_completeness": row["capture_completeness"],
            "require_live_e2e": bool(row["require_live_e2e"]),
            "requires_authorization": bool(row["requires_authorization"]),
            "revision": int(row["revision"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "expires_at": float(row["expires_at"]) if row["expires_at"] is not None else None,
            "criteria": criteria,
            "events": events,
        }

    def get_objective(self, objective_id: str) -> dict[str, Any] | None:
        with self._tx(write=False) as conn:
            return self._load_objective_conn(conn, objective_id)

    def find_objectives_for_session(self, session_id: str) -> list[dict[str, Any]]:
        """Return all objectives associated with `session_id` (supports multiple objectives per session)."""
        with self._tx(write=False) as conn:
            rows = conn.execute(
                """
                SELECT o.objective_id FROM objectives o
                JOIN objective_sessions os_map ON o.objective_id = os_map.objective_id
                WHERE os_map.session_id = ?
                ORDER BY o.created_at ASC, o.rowid ASC
                """,
                (session_id,),
            ).fetchall()
            out = []
            for r in rows:
                obj = self._load_objective_conn(conn, str(r["objective_id"]))
                if obj is not None:
                    out.append(obj)
            return out

    def list_objectives(self, *, state: str | None = None) -> list[dict[str, Any]]:
        with self._tx(write=False) as conn:
            if state:
                rows = conn.execute(
                    "SELECT objective_id FROM objectives WHERE lifecycle_state = ? ORDER BY updated_at DESC",
                    (state,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT objective_id FROM objectives ORDER BY updated_at DESC").fetchall()
            return [obj for r in rows if (obj := self._load_objective_conn(conn, str(r["objective_id"]))) is not None]

    def associate_session(self, objective_id: str, session_id: str) -> dict[str, Any]:
        """Bind an additional session to an existing durable objective (cross-session continuation)."""
        if not session_id:
            raise OutcomeStoreError("session_id must be non-empty")
        now = time.time()
        with self._tx(write=True) as conn:
            obj = self._load_objective_conn(conn, objective_id)
            if obj is None:
                raise OutcomeStoreError(f"Unknown objective_id: {objective_id}")
            sessions = list(obj["associated_sessions"])
            if session_id not in sessions:
                sessions.append(session_id)
            new_rev = int(obj["revision"]) + 1
            res = conn.execute(
                """
                UPDATE objectives
                SET associated_sessions_json = ?, active_session_id = ?, revision = ?, updated_at = ?
                WHERE objective_id = ? AND revision = ?
                """,
                (json.dumps(sessions), session_id, new_rev, now, objective_id, obj["revision"]),
            )
            if res.rowcount != 1:
                raise RevisionConflictError(f"Revision conflict associating session to {objective_id}")
            conn.execute(
                "INSERT OR IGNORE INTO objective_sessions (objective_id, session_id, associated_at) VALUES (?, ?, ?)",
                (objective_id, session_id, now),
            )
            self._append_event(
                conn,
                objective_id=objective_id,
                objective_revision=new_rev,
                event_type="SESSION_ASSOCIATED",
                session_id=session_id,
                payload={"associated_sessions": sessions},
                created_at=now,
            )
            return self._load_objective_conn(conn, objective_id)  # type: ignore[return-value]

    def transition_objective(
        self,
        objective_id: str,
        to_state: str | ObjectiveLifecycle,
        *,
        expected_revision: int | None = None,
        reason: str = "",
        session_id: str = "",
        idempotency_key: str | None = None,
        payload: dict[str, Any] | None = None,
        criteria_readiness: str | None = None,
    ) -> dict[str, Any]:
        """Atomically transition objective lifecycle state with CAS and audit trail."""
        target = ObjectiveLifecycle(to_state)
        now = time.time()
        with self._tx(write=True) as conn:
            if idempotency_key:
                dup = conn.execute(
                    "SELECT event_id FROM objective_events WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if dup:
                    obj_cur = self._load_objective_conn(conn, objective_id)
                    if obj_cur is None:
                        raise OutcomeStoreError(f"Unknown objective_id: {objective_id}")
                    return obj_cur

            obj = self._load_objective_conn(conn, objective_id)
            if obj is None:
                raise OutcomeStoreError(f"Unknown objective_id: {objective_id}")
            cur_rev = int(obj["revision"])
            if expected_revision is not None and cur_rev != expected_revision:
                raise RevisionConflictError(
                    f"Objective {objective_id} revision mismatch: expected {expected_revision}, actual {cur_rev}"
                )
            cur_state = ObjectiveLifecycle(obj["lifecycle_state"])
            if target != cur_state and target not in LEGAL_OBJECTIVE_TRANSITIONS.get(cur_state, frozenset()):
                raise InvalidTransitionError(f"Illegal objective transition: {cur_state.value} -> {target.value}")

            # Fail closed on COMPLETED if readiness != READY or mandatory criteria missing/unverified
            if target == ObjectiveLifecycle.COMPLETED:
                readiness = criteria_readiness or obj["criteria_readiness"]
                if readiness != "READY":
                    raise InvalidTransitionError(f"Cannot complete objective with criteria_readiness={readiness}")
                mandatory_criteria = [c for c in obj["criteria"] if c.get("mandatory", True)]
                if not mandatory_criteria:
                    raise InvalidTransitionError("Cannot complete objective with zero mandatory criteria")
                unmet = [
                    c["criterion_id"]
                    for c in mandatory_criteria
                    if c["state"] != CriterionState.VERIFIED.value
                    or not _has_authoritative_verification(conn, obj, c)
                ]
                if unmet:
                    raise InvalidTransitionError(
                        f"Cannot complete objective without current authoritative verification: {unmet}"
                    )

            new_rev = cur_rev + 1
            comp_reason = reason if target == ObjectiveLifecycle.COMPLETED else obj["completion_reason"]
            block_reason = reason if target in (ObjectiveLifecycle.BLOCKED, ObjectiveLifecycle.NEEDS_WORK) else obj["blockage_reason"]
            if target == ObjectiveLifecycle.REOPENED:
                comp_reason = ""
                block_reason = reason
            new_readiness = criteria_readiness if criteria_readiness is not None else obj["criteria_readiness"]

            res = conn.execute(
                """
                UPDATE objectives
                SET lifecycle_state = ?, criteria_readiness = ?, completion_reason = ?, blockage_reason = ?,
                    revision = ?, updated_at = ?
                WHERE objective_id = ? AND revision = ?
                """,
                (target.value, new_readiness, comp_reason, block_reason, new_rev, now, objective_id, cur_rev),
            )
            if res.rowcount != 1:
                raise RevisionConflictError(f"Concurrent update during transition of {objective_id}")
            self._append_event(
                conn,
                objective_id=objective_id,
                objective_revision=new_rev,
                event_type="LIFECYCLE_TRANSITION",
                session_id=session_id,
                from_state=cur_state.value,
                to_state=target.value,
                payload={"reason": reason, **(payload or {})},
                idempotency_key=idempotency_key,
                created_at=now,
            )
            return self._load_objective_conn(conn, objective_id)  # type: ignore[return-value]

    def reopen_objective(
        self,
        objective_id: str,
        *,
        reason: str,
        session_id: str = "",
        expected_revision: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Reopen a previously completed (or abandoned) objective."""
        return self.transition_objective(
            objective_id,
            ObjectiveLifecycle.REOPENED,
            expected_revision=expected_revision,
            reason=reason,
            session_id=session_id,
            idempotency_key=idempotency_key,
        )

    def update_criteria_set(
        self,
        objective_id: str,
        criteria: list[dict[str, Any]],
        *,
        verification_plan: dict[str, Any] | None = None,
        criteria_readiness: str = "READY",
        expected_revision: int | None = None,
        session_id: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Attach or update criteria and verification plan atomically."""
        now = time.time()
        with self._tx(write=True) as conn:
            if idempotency_key:
                dup = conn.execute(
                    "SELECT event_id FROM objective_events WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if dup:
                    return self._load_objective_conn(conn, objective_id)  # type: ignore[return-value]
            obj = self._load_objective_conn(conn, objective_id)
            if obj is None:
                raise OutcomeStoreError(f"Unknown objective_id: {objective_id}")
            cur_rev = int(obj["revision"])
            if expected_revision is not None and cur_rev != expected_revision:
                raise RevisionConflictError(f"Revision conflict updating criteria for {objective_id}")
            new_rev = cur_rev + 1
            previous = {c["criterion_id"]: c["spec"] for c in obj["criteria"]}
            changed_plan = verification_plan is not None and verification_plan != obj["verification_plan"]
            changed = changed_plan
            if changed_plan:
                conn.execute("UPDATE criteria SET state='PENDING', evidence_refs_json='[]', "
                             "revision=revision+1, updated_at=? WHERE objective_id=?", (now, objective_id))
                conn.execute("UPDATE verification_records SET evidence_status='STALE', revision=revision+1 "
                             "WHERE objective_id=? AND evidence_status='VALID'", (objective_id,))
            for idx, crit in enumerate(criteria, 1):
                cid = str(crit.get("criterion_id") or crit.get("id") or f"crit_{idx}")
                desc = str(crit.get("description") or cid)
                ctype = str(crit.get("criterion_type") or crit.get("type") or "command_exit_code")
                prov = str(crit.get("provenance") or "AGENT_PROPOSED")
                mandatory = 1 if crit.get("mandatory", True) else 0
                cstate = CriterionState(str(crit.get("state") or CriterionState.PENDING.value)).value
                if cstate == CriterionState.VERIFIED.value:
                    raise InvalidTransitionError("Criteria must be verified by the evidence ledger")
                if previous.get(cid) == crit:
                    continue
                changed = True
                ev_refs = []
                conn.execute("UPDATE verification_records SET evidence_status='STALE', revision=revision+1 "
                             "WHERE objective_id=? AND criterion_id=? AND evidence_status='VALID'", (objective_id,cid))
                conn.execute(
                    """
                    INSERT INTO criteria (
                        criterion_id, objective_id, description, criterion_type,
                        spec_json, provenance, mandatory, state, evidence_refs_json, revision, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(objective_id, criterion_id) DO UPDATE SET
                        description = excluded.description,
                        criterion_type = excluded.criterion_type,
                        spec_json = excluded.spec_json,
                        provenance = excluded.provenance,
                        mandatory = excluded.mandatory,
                        state = excluded.state, evidence_refs_json = '[]',
                        revision = criteria.revision + 1,
                        updated_at = excluded.updated_at
                    """,
                    (cid, objective_id, desc, ctype, json.dumps(crit), prov, mandatory, cstate, json.dumps(ev_refs), now),
                )
            if not changed and criteria_readiness == obj["criteria_readiness"]:
                return obj
            if obj["lifecycle_state"] == ObjectiveLifecycle.COMPLETED.value:
                conn.execute("UPDATE objectives SET lifecycle_state='REOPENED', completion_reason='' WHERE objective_id=?", (objective_id,))
            vp_json = json.dumps(verification_plan if verification_plan is not None else obj["verification_plan"])
            res = conn.execute(
                """
                UPDATE objectives
                SET criteria_readiness = ?, verification_plan_json = ?, revision = ?, updated_at = ?
                WHERE objective_id = ? AND revision = ?
                """,
                (criteria_readiness, vp_json, new_rev, now, objective_id, cur_rev),
            )
            if res.rowcount != 1:
                raise RevisionConflictError(f"Revision conflict updating criteria for {objective_id}")
            self._append_event(
                conn,
                objective_id=objective_id,
                objective_revision=new_rev,
                event_type="CRITERIA_UPDATED",
                session_id=session_id,
                payload={"criteria_readiness": criteria_readiness, "count": len(criteria)},
                idempotency_key=idempotency_key,
                created_at=now,
            )
            return self._load_objective_conn(conn, objective_id)  # type: ignore[return-value]

    def update_criterion_state(
        self,
        objective_id: str,
        criterion_id: str,
        to_state: str | CriterionState,
        *,
        expected_revision: int | None = None,
        evidence_refs: list[str] | None = None,
        reason: str = "",
        session_id: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Atomically update a single criterion's state and record transition event."""
        target = CriterionState(to_state)
        now = time.time()
        with self._tx(write=True) as conn:
            if idempotency_key:
                dup = conn.execute(
                    "SELECT event_id FROM objective_events WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if dup:
                    return self._load_objective_conn(conn, objective_id)  # type: ignore[return-value]
            obj = self._load_objective_conn(conn, objective_id)
            if obj is None:
                raise OutcomeStoreError(f"Unknown objective_id: {objective_id}")
            cur_obj_rev = int(obj["revision"])
            if expected_revision is not None and cur_obj_rev != expected_revision:
                raise RevisionConflictError(f"Objective revision mismatch for {objective_id}")

            crow = conn.execute(
                "SELECT state, evidence_refs_json, revision FROM criteria WHERE objective_id = ? AND criterion_id = ?",
                (objective_id, criterion_id),
            ).fetchone()
            if not crow:
                raise OutcomeStoreError(f"Unknown criterion_id {criterion_id} on {objective_id}")
            prev_cstate = str(crow["state"])
            cur_crev = int(crow["revision"])
            merged_refs = _json_loads_safe(crow["evidence_refs_json"], [])
            for ref in evidence_refs or []:
                if ref and ref not in merged_refs:
                    merged_refs.append(ref)
            if target == CriterionState.VERIFIED and not _has_authoritative_verification(
                conn,
                obj,
                {
                    "criterion_id": criterion_id,
                    "criterion_type": str(
                        next((c.get("criterion_type") for c in obj["criteria"] if c.get("criterion_id") == criterion_id), "")
                    ),
                    "spec": json.loads(
                        conn.execute(
                            "SELECT spec_json FROM criteria WHERE objective_id = ? AND criterion_id = ?",
                            (objective_id, criterion_id),
                        ).fetchone()["spec_json"] or "{}"
                    ),
                    "revision": cur_crev,
                },
                evidence_refs=merged_refs,
            ):
                raise InvalidTransitionError("Criteria must reference valid authoritative verification evidence")

            conn.execute(
                """
                UPDATE criteria
                SET state = ?, evidence_refs_json = ?, revision = ?, updated_at = ?
                WHERE objective_id = ? AND criterion_id = ? AND revision = ?
                """,
                (target.value, json.dumps(merged_refs), cur_crev + 1, now, objective_id, criterion_id, cur_crev),
            )
            new_obj_rev = cur_obj_rev + 1
            conn.execute(
                "UPDATE objectives SET revision = ?, updated_at = ? WHERE objective_id = ? AND revision = ?",
                (new_obj_rev, now, objective_id, cur_obj_rev),
            )
            self._append_event(
                conn,
                objective_id=objective_id,
                objective_revision=new_obj_rev,
                event_type="CRITERION_STATE_CHANGED",
                session_id=session_id,
                from_state=prev_cstate,
                to_state=target.value,
                payload={"criterion_id": criterion_id, "reason": reason, "evidence_refs": list(evidence_refs or [])},
                idempotency_key=idempotency_key,
                created_at=now,
            )
            return self._load_objective_conn(conn, objective_id)  # type: ignore[return-value]

    def record_redirect_decision(
        self,
        objective_id: str,
        *,
        decision: str,
        guidance: str = "",
        host_response: dict[str, Any] | None = None,
        increment_redirect: bool = False,
        session_id: str = "",
        expected_revision: int | None = None,
        target_lifecycle: str | ObjectiveLifecycle | None = None,
        transition_reason: str = "",
    ) -> dict[str, Any]:
        """Atomically persist supervisor decision, host response, and optional lifecycle transition."""
        now = time.time()
        with self._tx(write=True) as conn:
            obj = self._load_objective_conn(conn, objective_id)
            if obj is None:
                raise OutcomeStoreError(f"Unknown objective_id: {objective_id}")
            cur_rev = int(obj["revision"])
            if expected_revision is not None and cur_rev != expected_revision:
                raise RevisionConflictError(f"Objective {objective_id} revision conflict")

            cur_state = ObjectiveLifecycle(obj["lifecycle_state"])
            next_state = cur_state
            comp_reason = obj["completion_reason"]
            block_reason = obj["blockage_reason"]

            if target_lifecycle is not None:
                target = ObjectiveLifecycle(target_lifecycle)
                if target != cur_state:
                    if cur_state == ObjectiveLifecycle.COMPLETED and target != ObjectiveLifecycle.SUPERSEDED:
                        # Enforce COMPLETED -> REOPENED -> target transition invariant atomically
                        if target not in LEGAL_OBJECTIVE_TRANSITIONS.get(ObjectiveLifecycle.REOPENED, frozenset()):
                            raise InvalidTransitionError(f"Illegal objective transition: REOPENED -> {target.value}")
                        comp_reason = ""
                        block_reason = transition_reason
                    elif target not in LEGAL_OBJECTIVE_TRANSITIONS.get(cur_state, frozenset()):
                        raise InvalidTransitionError(f"Illegal objective transition: {cur_state.value} -> {target.value}")

                    if target == ObjectiveLifecycle.COMPLETED:
                        readiness = obj["criteria_readiness"]
                        if readiness != "READY":
                            raise InvalidTransitionError(f"Cannot complete objective with criteria_readiness={readiness}")
                        mandatory_criteria = [c for c in obj["criteria"] if c.get("mandatory", True)]
                        if not mandatory_criteria:
                            raise InvalidTransitionError("Cannot complete objective with zero mandatory criteria")
                        unmet = [c["criterion_id"] for c in mandatory_criteria if c["state"] != CriterionState.VERIFIED.value
                                 or not _has_authoritative_verification(conn, obj, c)]
                        if unmet:
                            raise InvalidTransitionError(f"Cannot complete objective with unverified mandatory criteria: {unmet}")
                        comp_reason = transition_reason
                    elif target in (ObjectiveLifecycle.BLOCKED, ObjectiveLifecycle.NEEDS_WORK):
                        block_reason = transition_reason
                    elif target == ObjectiveLifecycle.REOPENED:
                        comp_reason = ""
                        block_reason = transition_reason
                    next_state = target

            new_rc = int(obj["redirect_count"]) + (1 if increment_redirect else 0)
            new_guidance = guidance if guidance else obj["last_guidance"]
            new_rev = cur_rev + 1
            conn.execute(
                """
                UPDATE objectives
                SET lifecycle_state = ?, completion_reason = ?, blockage_reason = ?,
                    redirect_count = ?, last_guidance = ?, last_decision = ?,
                    last_host_response_json = ?, revision = ?, updated_at = ?
                WHERE objective_id = ? AND revision = ?
                """,
                (
                    next_state.value,
                    comp_reason,
                    block_reason,
                    new_rc,
                    new_guidance,
                    decision,
                    json.dumps(host_response or {}),
                    new_rev,
                    now,
                    objective_id,
                    cur_rev,
                ),
            )
            if next_state != cur_state:
                self._append_event(
                    conn,
                    objective_id=objective_id,
                    objective_revision=new_rev,
                    event_type="OBJECTIVE_TRANSITION",
                    from_state=cur_state.value,
                    to_state=next_state.value,
                    session_id=session_id,
                    payload={"reason": transition_reason},
                    created_at=now,
                )
            self._append_event(
                conn,
                objective_id=objective_id,
                objective_revision=new_rev,
                event_type="SUPERVISOR_DECISION",
                session_id=session_id,
                payload={
                    "decision": decision,
                    "redirect_count": new_rc,
                    "host_response": host_response or {},
                },
                created_at=now,
            )
            return self._load_objective_conn(conn, objective_id)  # type: ignore[return-value]

    def migrate_legacy_state(self, *, dry_run: bool = False) -> dict[str, Any]:
        """Idempotently migrate legacy session contracts, observations.jsonl, and redirect_state.json.

        - Preserves all legacy files untouched as rollback sources.
        - Never merges different sessions unless objective_id matches explicitly.
        - Never resets redirect counts or deletes observations.
        """
        contract_files = sorted(glob.glob(str(self.auth_dir / "session_contract_*.json")))
        redirect_file = self.auth_dir / "redirect_state.json"
        obs_file = self.legacy_state_dir / "observations.jsonl"

        redirect_map: dict[str, dict[str, Any]] = {}
        if redirect_file.is_file():
            try:
                loaded_r = json.loads(redirect_file.read_text(encoding="utf-8"))
                if isinstance(loaded_r, dict):
                    redirect_map = loaded_r
            except Exception as exc:
                raise OutcomeStoreError(f"Legacy redirect_state.json unreadable: {exc}") from exc

        observations: list[dict[str, Any]] = []
        if obs_file.is_file():
            for raw_line in obs_file.read_text(encoding="utf-8").splitlines():
                s = raw_line.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                    if isinstance(rec, dict):
                        observations.append(rec)
                except json.JSONDecodeError:
                    continue

        migrated_objectives = 0
        migrated_observations = 0
        preserved_redirects = 0
        validated_ids: list[str] = []

        if dry_run:
            return {
                "dry_run": True,
                "contract_files": len(contract_files),
                "redirect_entries": len(redirect_map),
                "observations": len(observations),
                "legacy_files_preserved": True,
            }

        with self._tx(write=True) as conn:
            for cpath in contract_files:
                try:
                    c = json.loads(Path(cpath).read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(c, dict):
                    continue
                obj_id = str(c.get("objective_id") or "").strip()
                if not obj_id:
                    continue
                sess_name = Path(cpath).stem.replace("session_contract_", "", 1)
                rkey = f"{obj_id}::{sess_name}"
                r_entry = redirect_map.get(rkey, {})
                rc = int(r_entry.get("redirect_count", 0)) if isinstance(r_entry, dict) else 0
                lg = str(r_entry.get("last_guidance", "")) if isinstance(r_entry, dict) else ""

                existing = conn.execute(
                    "SELECT objective_id FROM objectives WHERE objective_id = ?",
                    (obj_id,),
                ).fetchone()
                if existing:
                    validated_ids.append(obj_id)
                    continue

                now = time.time()
                summary = str(c.get("objective_summary") or obj_id)
                raw_crit = c.get("success_criteria") if isinstance(c.get("success_criteria"), list) else []
                readiness = "READY" if raw_crit else "NEEDS_CRITERIA"
                lc_state = ObjectiveLifecycle.ACTIVE.value if raw_crit else ObjectiveLifecycle.NEEDS_CRITERIA.value

                conn.execute(
                    """
                    INSERT INTO objectives (
                        objective_id, workspace, title, original_requirements,
                        explicit_constraints_json, requirement_provenance, task_type,
                        lifecycle_state, criteria_readiness, verification_plan_json,
                        permitted_targets_json, max_redirects, redirect_count,
                        last_guidance, completion_reason, blockage_reason,
                        last_decision, last_host_response_json,
                        associated_sessions_json, active_session_id,
                        current_change_fingerprint, capture_completeness,
                        require_live_e2e, requires_authorization,
                        revision, created_at, updated_at, expires_at
                    ) VALUES (?, ?, ?, ?, '[]', 'LEGACY_MIGRATED', 'unknown', ?, ?, '{}', ?, ?, ?, ?, '', '', '', '{}', ?, ?, '', 'unknown', 0, 0, 1, ?, ?, ?)
                    """,
                    (
                        obj_id,
                        self.workspace,
                        summary[:240],
                        summary,
                        lc_state,
                        readiness,
                        json.dumps(c.get("permitted_targets") or [self.workspace]),
                        int(c.get("max_redirects", 2)),
                        rc,
                        lg,
                        json.dumps([sess_name] if sess_name else []),
                        sess_name,
                        float(c.get("created_at") or now),
                        now,
                        c.get("expires_at"),
                    ),
                )
                if sess_name:
                    conn.execute(
                        "INSERT OR IGNORE INTO objective_sessions (objective_id, session_id, associated_at) VALUES (?, ?, ?)",
                        (obj_id, sess_name, now),
                    )
                for idx, sc in enumerate(raw_crit, 1):
                    if isinstance(sc, dict):
                        cid = str(sc.get("id") or sc.get("criterion_id") or f"legacy_crit_{idx}")
                        ctype = str(sc.get("type") or "command_exit_code")
                        desc = str(sc.get("description") or ctype)
                        spec = sc
                    else:
                        cid = f"legacy_crit_{idx}"
                        ctype = "user_requirement"
                        desc = str(sc)
                        spec = {"description": desc, "type": ctype}
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO criteria (
                            criterion_id, objective_id, description, criterion_type,
                            spec_json, provenance, mandatory, state, evidence_refs_json,
                            revision, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'LEGACY_MIGRATED', 1, 'PENDING', '[]', 1, ?)
                        """,
                        (cid, obj_id, desc, ctype, json.dumps(spec), now),
                    )
                self._append_event(
                    conn,
                    objective_id=obj_id,
                    objective_revision=1,
                    event_type="LEGACY_MIGRATED",
                    session_id=sess_name,
                    to_state=lc_state,
                    payload={"source_file": os.path.basename(cpath), "redirect_count": rc},
                    idempotency_key=f"migrate_contract:{obj_id}",
                    created_at=now,
                )
                migrated_objectives += 1
                if rc > 0:
                    preserved_redirects += 1
                validated_ids.append(obj_id)

            for idx, obs in enumerate(observations):
                obj_id = str(obs.get("objective_id") or "").strip()
                if not obj_id:
                    continue
                sess = str(obs.get("session_id") or "")
                step_id = obs.get("step_id", idx)
                idem = f"migrate_obs:{obj_id}:{sess}:{step_id}"
                before = conn.execute(
                    "SELECT event_id FROM objective_events WHERE idempotency_key = ?",
                    (idem,),
                ).fetchone()
                if before is None:
                    self._append_event(
                        conn,
                        objective_id=obj_id,
                        objective_revision=1,
                        event_type="LEGACY_OBSERVATION",
                        session_id=sess,
                        payload=obs,
                        idempotency_key=idem,
                        created_at=float(obs.get("timestamp") or time.time()),
                    )
                    migrated_observations += 1

        manifest = {
            "schema_version": SCHEMA_VERSION,
            "migrated_at": time.time(),
            "migrated_objective_ids": validated_ids,
            "migrated_objectives": migrated_objectives,
            "migrated_observations": migrated_observations,
            "preserved_redirects": preserved_redirects,
            "rollback_sources": {
                "contract_files": contract_files,
                "redirect_file": str(redirect_file) if redirect_file.is_file() else None,
                "observations_file": str(obs_file) if obs_file.is_file() else None,
            },
        }
        manifest_path = self.auth_dir / "migration_v1_manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        _safe_chmod(manifest_path, 0o600)
        return manifest

    def rollback_migration(self) -> dict[str, Any]:
        """Remove ONLY rows imported with LEGACY_MIGRATED provenance, leaving legacy files intact."""
        removed = 0
        with self._tx(write=True) as conn:
            rows = conn.execute(
                "SELECT objective_id FROM objectives WHERE requirement_provenance = 'LEGACY_MIGRATED'"
            ).fetchall()
            ids = [str(r["objective_id"]) for r in rows]
            for oid in ids:
                conn.execute("DELETE FROM criteria WHERE objective_id = ?", (oid,))
                conn.execute("DELETE FROM objective_sessions WHERE objective_id = ?", (oid,))
                conn.execute("DELETE FROM objective_events WHERE objective_id = ?", (oid,))
                conn.execute("DELETE FROM objectives WHERE objective_id = ?", (oid,))
                removed += 1
            conn.execute("DELETE FROM objective_events WHERE event_type = 'LEGACY_OBSERVATION'")
        return {"rolled_back_objectives": removed, "legacy_files_intact": True}
