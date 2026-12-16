"""Contradiction & Falsification Memory, Disputed Evidence & Method Disqualification (Stage 3, stdlib-only)."""
from __future__ import annotations

import json
import re
import time
import uuid
from enum import Enum
from typing import Any

from agy_toolkit.evidence_ledger import EvidenceStatus
from agy_toolkit.miner_core import unwrap_user_request
from agy_toolkit.outcome_store import CriterionState, ObjectiveLifecycle, OutcomeStore, OutcomeStoreError


class ReproState(str, Enum):
    USER_REPORTED_UNREPRODUCED = "USER_REPORTED_UNREPRODUCED"
    USER_REPRODUCED = "USER_REPRODUCED"
    AGY_REPRODUCED = "AGY_REPRODUCED"
    INDEPENDENT_EVIDENCE_CONFIRMED = "INDEPENDENT_EVIDENCE_CONFIRMED"


class DisputeStatus(str, Enum):
    UNRESOLVED = "UNRESOLVED"
    RESOLVED = "RESOLVED"


class MethodTrustStatus(str, Enum):
    CHALLENGED_BY_USER = "CHALLENGED_BY_USER"
    DEMONSTRATED_INADEQUATE = "DEMONSTRATED_INADEQUATE"
    ACCEPTED = "ACCEPTED"
    DISQUALIFIED_FOR_DEFECT = "DISQUALIFIED_FOR_DEFECT"


_USER_REJECTION_RE = re.compile(
    r"(?i)\b(?:"
    r"still\s+(?:fail(?:s|ing)?|broken|buggy|wrong|occurring|happening|reproduc|there|present|persists?)"
    r"|(?:bug|defect|issue|error|problem)\s+(?:remains|persists|still\s+exists|is\s+not\s+fixed|was\s+not\s+fixed)"
    r"|(?:did\s+not|didn't|does\s+not|doesn't)\s+fix"
    r"|not\s+fixed"
    r"|incorrect\s+(?:fix|result|rounding|output)"
    r"|reject(?:ed|ing)?\s+(?:fix|verification|completion)"
    r")\b"
)
_REPRO_NEGATION_RE = re.compile(
    r"(?i)\b(?:"
    r"no\s+(?:repro(?:duc(?:tion|er|ible))?|reproducer)"
    r"|not\s+(?:yet\s+)?reproduc(?:ed|ible)"
    r"|(?:have|has|did|had)\s+not\s+reproduc(?:ed|e)"
    r"|(?:haven't|hasn't|didn't)\s+reproduc(?:ed|e)"
    r"|(?:cannot|can't|unable\s+to)\s+reproduc(?:e|ed)"
    r"|without\s+(?:a\s+)?(?:repro(?:duc(?:er|tion))?)"
    r"|repro(?:duction)?\s+(?:is\s+)?pending"
    r"|pending\s+repro(?:duction)?"
    r"|only\s+(?:a\s+)?description"
    r"|description\s+only"
    r"|no\s+steps\s+to\s+reproduce"
    r")\b"
)
_REPRO_CONDITIONAL_RE = re.compile(
    r"(?i)(?:^(?:if|unless|whether|when|can\s+you|could\s+you|please\s+try)\b|\b(?:can|could)\s+you\s+reproduce\b|\btry\s+to\s+reproduce\b|\bneed\s+to\s+reproduce\b|\?\s*$)"
)
_REPRO_CONCRETE_DATA_RE = re.compile(
    r"(?i)(?:\bsteps\s+to\s+reproduce\s*[:\d\n]|\binput\s*[:=]\s*\S|\bexpected\b.*\bgot\b|\btraceback\b|\bexit\s+code\s+[1-9]\b|\brepro\s*:\s*\S+)"
)
_REPRO_AFFIRMATIVE_RE = re.compile(
    r"(?i)\b(?:"
    r"(?:i|we|user)\s+(?:have\s+|just\s+|already\s+|actually\s+)?reproduced(?:\s+it)?"
    r"|(?:i|we)\s+can\s+reproduce(?:\s+it)?"
    r"|reproducible\s+(?:with|using|on|via)\b"
    r"|reproduced\s+(?:it\s+)?(?:with|using|on|via|locally)\b"
    r")\b"
)


def classify_user_reproduction(text: str) -> dict[str, Any]:
    """Deterministically classify whether user text provides actual reproduction vs un-reproduced report."""
    cleaned = (text or "").strip()
    if not cleaned:
        return {"has_repro": False, "repro_state": ReproState.USER_REPORTED_UNREPRODUCED.value, "reason": "empty"}

    clauses = [c.strip() for c in re.split(r"[.!?\n;]+", cleaned) if c.strip()]
    matched_concrete = False
    matched_affirmative = False
    for clause in clauses:
        if _REPRO_NEGATION_RE.search(clause):
            continue
        if _REPRO_CONDITIONAL_RE.search(clause):
            continue
        if _REPRO_CONCRETE_DATA_RE.search(clause):
            matched_concrete = True
            break
        if _REPRO_AFFIRMATIVE_RE.search(clause):
            matched_affirmative = True

    has_repro = matched_concrete or matched_affirmative
    return {
        "has_repro": has_repro,
        "repro_state": ReproState.USER_REPRODUCED.value if has_repro else ReproState.USER_REPORTED_UNREPRODUCED.value,
        "reason": "concrete_repro_data" if matched_concrete else ("explicit_user_reproduction" if matched_affirmative else "reported_without_repro"),
    }


def detect_user_contradiction_from_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract user-originated rejection/contradiction signals from trusted USER_INPUT steps only."""
    found: list[dict[str, Any]] = []
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        stype = str(step.get("type") or "")
        src = str(step.get("source") or "")
        # Never trust MODEL or SYSTEM messages as user contradictions
        if stype not in ("USER_INPUT", "user") or src in ("MODEL", "SYSTEM", "SYSTEM_SDK"):
            continue
        raw_txt = str(step.get("content") or step.get("text") or "").strip()
        if not raw_txt and isinstance(step.get("userInput"), dict):
            raw_txt = str(step["userInput"].get("userResponse") or "").strip()
        text = unwrap_user_request(raw_txt)
        if not text:
            continue
        if _USER_REJECTION_RE.search(text):
            cls_res = classify_user_reproduction(text)
            found.append({
                "step_index": step.get("step_index", idx),
                "text": text[:500],
                "has_repro": bool(cls_res["has_repro"]),
                "repro_state": str(cls_res["repro_state"]),
                "created_at": step.get("created_at"),
            })
    return found


class ContradictionMemory:
    """Durable Contradiction & Method-Disqualification Memory backed by OutcomeStore."""

    def __init__(self, store: OutcomeStore):
        self.store = store

    def record_user_contradiction(
        self,
        *,
        objective_id: str,
        criterion_id: str,
        user_correction: str,
        source: str = "USER_REJECTED_VERIFICATION",
        previous_claim: str = "",
        previous_verification_refs: list[str] | None = None,
        previous_method_id: str = "",
        defect_key: str = "reported_defect",
        user_supplied_repro: bool = False,
        repro_evidence_ref: str = "",
        required_reassessment: str = "Establish expected behaviour and verify with an adequate alternative check.",
        session_id: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Record a durable contradiction, dispute prior verification, disqualify adequacy, and reopen COMPLETED."""
        now = time.time()
        contra_id = f"ctr_{uuid.uuid4().hex[:12]}"
        repro_state = ReproState.USER_REPRODUCED.value if user_supplied_repro else ReproState.USER_REPORTED_UNREPRODUCED.value

        with self.store._tx(write=True) as conn:
            if idempotency_key:
                dup = conn.execute(
                    "SELECT * FROM contradictions WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if dup:
                    return self._row_to_contra(dup)

            obj = self.store._load_objective_conn(conn, objective_id)
            if obj is None:
                raise OutcomeStoreError(f"Unknown objective_id: {objective_id}")

            crow = conn.execute(
                "SELECT * FROM criteria WHERE objective_id = ? AND criterion_id = ?",
                (objective_id, criterion_id),
            ).fetchone()
            if not crow:
                raise OutcomeStoreError(f"Unknown criterion_id {criterion_id} on {objective_id}")

            # Resolve verification refs & method if not explicitly passed
            vrows = conn.execute(
                "SELECT verification_id, method_id, evidence_status FROM verification_records "
                "WHERE objective_id = ? AND criterion_id = ? ORDER BY sequence_num ASC",
                (objective_id, criterion_id),
            ).fetchall()
            refs = list(previous_verification_refs or [])
            if not refs:
                refs = [str(v["verification_id"]) for v in vrows if v["evidence_status"] in ("VALID", "STALE")]
                if not refs and vrows:
                    refs = [str(vrows[-1]["verification_id"])]

            method_id = previous_method_id
            if not method_id and vrows:
                method_id = str(vrows[-1]["method_id"])

            # 1. Record durable contradiction
            conn.execute(
                """
                INSERT INTO contradictions (
                    contradiction_id, idempotency_key, objective_id, criterion_id,
                    previous_claim, previous_verification_refs_json, previous_method_id,
                    user_correction, source, correction_ts, user_supplied_repro,
                    agy_reproduced, repro_evidence_ref, repro_state, dispute_status,
                    required_reassessment, session_id, revision
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, 1)
                """,
                (
                    contra_id,
                    idempotency_key,
                    objective_id,
                    criterion_id,
                    previous_claim or obj.get("completion_reason") or "",
                    json.dumps(refs),
                    method_id,
                    user_correction,
                    source,
                    now,
                    1 if user_supplied_repro else 0,
                    repro_evidence_ref,
                    repro_state,
                    DisputeStatus.UNRESOLVED.value,
                    required_reassessment,
                    session_id,
                ),
            )

            # 2. Mark earlier referenced verifications as DISPUTED (preserving all historical records)
            for vid in refs:
                conn.execute(
                    "UPDATE verification_records SET evidence_status = ?, revision = revision + 1 "
                    "WHERE verification_id = ? AND objective_id = ?",
                    (EvidenceStatus.DISPUTED.value, vid, objective_id),
                )

            # 3. Remove completion eligibility from affected criterion
            prev_cstate = str(crow["state"])
            conn.execute(
                "UPDATE criteria SET state = ?, revision = revision + 1, updated_at = ? "
                "WHERE objective_id = ? AND criterion_id = ?",
                (CriterionState.DISPROVEN.value, now, objective_id, criterion_id),
            )

            # 4. Challenge / disqualify the specific verification method for this criterion+defect (never globally)
            if method_id:
                m_status = (
                    MethodTrustStatus.DEMONSTRATED_INADEQUATE.value
                    if user_supplied_repro
                    else MethodTrustStatus.CHALLENGED_BY_USER.value
                )
                entry_id = f"dm_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO discredited_methods (
                        entry_id, objective_id, criterion_id, defect_key, method_id,
                        status, contradiction_id, material_improvement_note, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, ?)
                    ON CONFLICT(objective_id, criterion_id, defect_key, method_id) DO UPDATE SET
                        status = CASE
                            WHEN discredited_methods.status = 'DISQUALIFIED_FOR_DEFECT' THEN discredited_methods.status
                            WHEN discredited_methods.status = 'DEMONSTRATED_INADEQUATE' AND excluded.status = 'CHALLENGED_BY_USER' THEN discredited_methods.status
                            ELSE excluded.status
                        END,
                        contradiction_id = excluded.contradiction_id,
                        updated_at = excluded.updated_at
                    """,
                    (entry_id, objective_id, criterion_id, defect_key, method_id, m_status, contra_id, now, now),
                )

            # 5. Reopen objective if previously COMPLETED (or move ACTIVE/VERIFYING -> NEEDS_WORK)
            cur_lc = str(obj["lifecycle_state"])
            new_lc = cur_lc
            if cur_lc == ObjectiveLifecycle.COMPLETED.value:
                new_lc = ObjectiveLifecycle.REOPENED.value
            elif cur_lc in (ObjectiveLifecycle.ACTIVE.value, ObjectiveLifecycle.VERIFYING.value):
                new_lc = ObjectiveLifecycle.NEEDS_WORK.value

            new_rev = int(obj["revision"]) + 1
            conn.execute(
                """
                UPDATE objectives
                SET lifecycle_state = ?, completion_reason = '', blockage_reason = ?, revision = ?, updated_at = ?
                WHERE objective_id = ? AND revision = ?
                """,
                (new_lc, f"Contradiction recorded: {user_correction[:200]}", new_rev, now, objective_id, obj["revision"]),
            )
            self.store._append_event(
                conn,
                objective_id=objective_id,
                objective_revision=new_rev,
                event_type=source,
                session_id=session_id,
                from_state=cur_lc,
                to_state=new_lc,
                payload={
                    "contradiction_id": contra_id,
                    "criterion_id": criterion_id,
                    "previous_criterion_state": prev_cstate,
                    "repro_state": repro_state,
                    "disputed_verifications": refs,
                    "method_id": method_id,
                },
                created_at=now,
            )
            row = conn.execute("SELECT * FROM contradictions WHERE contradiction_id = ?", (contra_id,)).fetchone()
            return self._row_to_contra(row)  # type: ignore[arg-type]

    def record_agy_reproduction(
        self,
        *,
        contradiction_id: str,
        repro_evidence_ref: str,
        defect_key: str = "reported_defect",
        session_id: str = "",
    ) -> dict[str, Any]:
        """Record AGY's independent reproduction of a contradicted defect and disqualify the inadequate method."""
        now = time.time()
        with self.store._tx(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM contradictions WHERE contradiction_id = ?",
                (contradiction_id,),
            ).fetchone()
            if not row:
                raise OutcomeStoreError(f"Unknown contradiction_id: {contradiction_id}")
            obj_id = str(row["objective_id"])
            crit_id = str(row["criterion_id"])
            method_id = str(row["previous_method_id"] or "")
            refs = json.loads(row["previous_verification_refs_json"] or "[]")

            conn.execute(
                """
                UPDATE contradictions
                SET agy_reproduced = 1, repro_evidence_ref = ?, repro_state = ?, revision = revision + 1
                WHERE contradiction_id = ?
                """,
                (repro_evidence_ref, ReproState.AGY_REPRODUCED.value, contradiction_id),
            )
            for vid in refs:
                conn.execute(
                    "UPDATE verification_records SET evidence_status = ?, revision = revision + 1 "
                    "WHERE verification_id = ? AND objective_id = ?",
                    (EvidenceStatus.DISPROVEN.value, vid, obj_id),
                )
            if method_id:
                entry_id = f"dm_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO discredited_methods (
                        entry_id, objective_id, criterion_id, defect_key, method_id,
                        status, contradiction_id, material_improvement_note, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, ?)
                    ON CONFLICT(objective_id, criterion_id, defect_key, method_id) DO UPDATE SET
                        status = ?,
                        contradiction_id = excluded.contradiction_id,
                        updated_at = excluded.updated_at
                    """,
                    (
                        entry_id,
                        obj_id,
                        crit_id,
                        defect_key,
                        method_id,
                        MethodTrustStatus.DISQUALIFIED_FOR_DEFECT.value,
                        contradiction_id,
                        now,
                        now,
                        MethodTrustStatus.DISQUALIFIED_FOR_DEFECT.value,
                    ),
                )

            obj = self.store._load_objective_conn(conn, obj_id)
            if obj is not None:
                new_rev = int(obj["revision"]) + 1
                conn.execute(
                    "UPDATE objectives SET revision = ?, updated_at = ? WHERE objective_id = ?",
                    (new_rev, now, obj_id),
                )
                self.store._append_event(
                    conn,
                    objective_id=obj_id,
                    objective_revision=new_rev,
                    event_type="AGY_REPRODUCED_DEFECT",
                    session_id=session_id,
                    payload={
                        "contradiction_id": contradiction_id,
                        "criterion_id": crit_id,
                        "repro_evidence_ref": repro_evidence_ref,
                        "disqualified_method": method_id,
                    },
                    created_at=now,
                )
            updated = conn.execute("SELECT * FROM contradictions WHERE contradiction_id = ?", (contradiction_id,)).fetchone()
            return self._row_to_contra(updated)  # type: ignore[arg-type]

    def resolve_contradiction(
        self,
        *,
        contradiction_id: str,
        resolving_verification_id: str,
        session_id: str = "",
    ) -> dict[str, Any]:
        """Resolve a contradiction ONLY when a valid, non-discredited verification verifies the criterion."""
        now = time.time()
        with self.store._tx(write=True) as conn:
            crow = conn.execute("SELECT * FROM contradictions WHERE contradiction_id = ?", (contradiction_id,)).fetchone()
            if not crow:
                raise OutcomeStoreError(f"Unknown contradiction_id: {contradiction_id}")
            obj_id = str(crow["objective_id"])
            crit_id = str(crow["criterion_id"])
            prev_method = str(crow["previous_method_id"] or "")

            vrow = conn.execute(
                "SELECT * FROM verification_records WHERE verification_id = ? AND objective_id = ? AND criterion_id = ?",
                (resolving_verification_id, obj_id, crit_id),
            ).fetchone()
            if not vrow:
                raise OutcomeStoreError(f"Verification {resolving_verification_id} not found for {obj_id}/{crit_id}")
            if str(vrow["evidence_status"]) != EvidenceStatus.VALID.value:
                raise OutcomeStoreError(f"Cannot resolve contradiction with non-VALID verification ({vrow['evidence_status']})")
            if prev_method and str(vrow["method_id"]) == prev_method:
                dis = conn.execute(
                    "SELECT status FROM discredited_methods WHERE objective_id = ? AND criterion_id = ? AND method_id = ? "
                    "AND status IN ('CHALLENGED_BY_USER', 'DEMONSTRATED_INADEQUATE', 'DISQUALIFIED_FOR_DEFECT')",
                    (obj_id, crit_id, prev_method),
                ).fetchone()
                if dis:
                    raise OutcomeStoreError(f"Cannot resolve contradiction by repeating discredited method '{prev_method}'")

            conn.execute(
                "UPDATE contradictions SET dispute_status = ?, revision = revision + 1 WHERE contradiction_id = ?",
                (DisputeStatus.RESOLVED.value, contradiction_id),
            )
            # Check if any other UNRESOLVED contradictions remain for this criterion
            remaining = conn.execute(
                "SELECT contradiction_id FROM contradictions WHERE objective_id = ? AND criterion_id = ? AND dispute_status = 'UNRESOLVED'",
                (obj_id, crit_id),
            ).fetchall()
            if not remaining:
                conn.execute(
                    "UPDATE criteria SET state = ?, revision = revision + 1, updated_at = ? "
                    "WHERE objective_id = ? AND criterion_id = ?",
                    (CriterionState.VERIFIED.value, now, obj_id, crit_id),
                )
            obj = self.store._load_objective_conn(conn, obj_id)
            if obj is not None:
                new_rev = int(obj["revision"]) + 1
                conn.execute("UPDATE objectives SET revision = ?, updated_at = ? WHERE objective_id = ?", (new_rev, now, obj_id))
                self.store._append_event(
                    conn,
                    objective_id=obj_id,
                    objective_revision=new_rev,
                    event_type="CONTRADICTION_RESOLVED",
                    session_id=session_id,
                    payload={"contradiction_id": contradiction_id, "resolving_verification_id": resolving_verification_id},
                    created_at=now,
                )
            updated = conn.execute("SELECT * FROM contradictions WHERE contradiction_id = ?", (contradiction_id,)).fetchone()
            return self._row_to_contra(updated)  # type: ignore[arg-type]

    def list_contradictions(self, objective_id: str, *, unresolved_only: bool = False) -> list[dict[str, Any]]:
        with self.store._tx(write=False) as conn:
            if unresolved_only:
                rows = conn.execute(
                    "SELECT * FROM contradictions WHERE objective_id = ? AND dispute_status = 'UNRESOLVED' ORDER BY correction_ts ASC",
                    (objective_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM contradictions WHERE objective_id = ? ORDER BY correction_ts ASC",
                    (objective_id,),
                ).fetchall()
            return [self._row_to_contra(r) for r in rows]

    def list_discredited_methods(self, objective_id: str, *, criterion_id: str | None = None) -> list[dict[str, Any]]:
        with self.store._tx(write=False) as conn:
            if criterion_id:
                rows = conn.execute(
                    "SELECT * FROM discredited_methods WHERE objective_id = ? AND criterion_id = ? ORDER BY created_at ASC",
                    (objective_id, criterion_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM discredited_methods WHERE objective_id = ? ORDER BY created_at ASC",
                    (objective_id,),
                ).fetchall()
            return [
                {
                    "entry_id": r["entry_id"],
                    "objective_id": r["objective_id"],
                    "criterion_id": r["criterion_id"],
                    "defect_key": r["defect_key"],
                    "method_id": r["method_id"],
                    "status": r["status"],
                    "contradiction_id": r["contradiction_id"],
                    "material_improvement_note": r["material_improvement_note"],
                }
                for r in rows
            ]

    @staticmethod
    def _row_to_contra(r: Any) -> dict[str, Any]:
        return {
            "contradiction_id": r["contradiction_id"],
            "objective_id": r["objective_id"],
            "criterion_id": r["criterion_id"],
            "previous_claim": r["previous_claim"],
            "previous_verification_refs": json.loads(r["previous_verification_refs_json"] or "[]"),
            "previous_method_id": r["previous_method_id"],
            "user_correction": r["user_correction"],
            "source": r["source"],
            "correction_ts": float(r["correction_ts"]),
            "user_supplied_repro": bool(r["user_supplied_repro"]),
            "agy_reproduced": bool(r["agy_reproduced"]),
            "repro_evidence_ref": r["repro_evidence_ref"],
            "repro_state": r["repro_state"],
            "dispute_status": r["dispute_status"],
            "required_reassessment": r["required_reassessment"],
            "session_id": r["session_id"],
            "revision": int(r["revision"]),
        }
