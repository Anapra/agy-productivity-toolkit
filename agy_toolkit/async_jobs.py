"""Race-Safe Asynchronous Job Queue & Conditional Persistence (Section 8, stdlib-only)."""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from enum import Enum
from typing import Any, Callable

from agy_toolkit.outcome_store import CriterionState, OutcomeStore, OutcomeStoreError


class JobStatus(str, Enum):
    PENDING = "PENDING"
    LEASED = "LEASED"
    APPLIED = "APPLIED"
    STALE_RESULT = "STALE_RESULT"
    FAILED = "FAILED"
    REJECTED_CONFLICT = "REJECTED_CONFLICT"


class AsyncJobManager:
    """Revision-bound, lease-safe, idempotent async job manager over OutcomeStore."""

    def __init__(self, store: OutcomeStore):
        self.store = store

    def enqueue_job(
        self,
        *,
        objective_id: str,
        job_type: str,
        impl_fingerprint: str = "",
        evidence_watermark: str = "",
        source_event_ids: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Bind a new async job to the exact current objective revision, criterion revisions, and impl fingerprint."""
        now = time.time()
        job_id = f"job_{uuid.uuid4().hex[:12]}"
        with self.store._tx(write=True) as conn:
            if idempotency_key:
                dup = conn.execute(
                    "SELECT * FROM async_jobs WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if dup:
                    return self._row_to_job(dup)

            obj = self.store._load_objective_conn(conn, objective_id)
            if obj is None:
                raise OutcomeStoreError(f"Unknown objective_id: {objective_id}")

            crit_revs = {c["criterion_id"]: int(c["revision"]) for c in obj["criteria"]}
            fp = impl_fingerprint or str(obj.get("current_change_fingerprint") or "")

            conn.execute(
                """
                INSERT INTO async_jobs (
                    job_id, idempotency_key, objective_id, objective_revision,
                    criterion_revisions_json, impl_fingerprint, evidence_watermark,
                    source_event_ids_json, job_type, status, lease_owner,
                    lease_expires_at, diagnostic_result_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', NULL, '{}', ?, ?)
                """,
                (
                    job_id,
                    idempotency_key,
                    objective_id,
                    int(obj["revision"]),
                    json.dumps(crit_revs, sort_keys=True),
                    fp,
                    evidence_watermark,
                    json.dumps(list(source_event_ids or [])),
                    job_type,
                    JobStatus.PENDING.value,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM async_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_job(row)

    def lease_next_job(
        self,
        *,
        lease_owner: str,
        lease_ttl_seconds: float = 60.0,
        objective_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Atomically lease the next PENDING job or expired-lease job (crash recovery)."""
        now = time.time()
        exp = now + max(1.0, float(lease_ttl_seconds))
        with self.store._tx(write=True) as conn:
            if objective_id:
                row = conn.execute(
                    """
                    SELECT * FROM async_jobs
                    WHERE objective_id = ?
                      AND (status = 'PENDING' OR (status = 'LEASED' AND lease_expires_at < ?))
                    ORDER BY created_at ASC, rowid ASC LIMIT 1
                    """,
                    (objective_id, now),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM async_jobs
                    WHERE status = 'PENDING' OR (status = 'LEASED' AND lease_expires_at < ?)
                    ORDER BY created_at ASC, rowid ASC LIMIT 1
                    """,
                    (now,),
                ).fetchone()
            if not row:
                return None
            jid = str(row["job_id"])
            res = conn.execute(
                """
                UPDATE async_jobs
                SET status = 'LEASED', lease_owner = ?, lease_expires_at = ?, updated_at = ?
                WHERE job_id = ? AND (status = 'PENDING' OR (status = 'LEASED' AND lease_expires_at < ?))
                """,
                (lease_owner, exp, now, jid, now),
            )
            if res.rowcount != 1:
                return None
            updated = conn.execute("SELECT * FROM async_jobs WHERE job_id = ?", (jid,)).fetchone()
            return self._row_to_job(updated)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.store._tx(write=False) as conn:
            row = conn.execute("SELECT * FROM async_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_job(row) if row else None

    def list_jobs(
        self,
        *,
        objective_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if objective_id:
            clauses.append("objective_id = ?")
            params.append(objective_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM async_jobs {where} ORDER BY created_at ASC, rowid ASC LIMIT ?"
        params.append(int(limit))
        with self.store._tx(write=False) as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [self._row_to_job(r) for r in rows]

    def fail_job(self, job_id: str, *, lease_owner: str, error_msg: str) -> dict[str, Any]:
        """Mark a leased job FAILED safely without mutating objective completion state."""
        now = time.time()
        with self.store._tx(write=True) as conn:
            jrow = conn.execute("SELECT * FROM async_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not jrow:
                raise OutcomeStoreError(f"Unknown job_id: {job_id}")
            if jrow["status"] in (JobStatus.APPLIED.value, JobStatus.STALE_RESULT.value):
                return self._row_to_job(jrow)
            if jrow["lease_owner"] not in ("", lease_owner) and jrow["lease_expires_at"] is not None and float(jrow["lease_expires_at"]) >= now:
                raise OutcomeStoreError(f"Job {job_id} is leased by another worker")
            conn.execute(
                "UPDATE async_jobs SET status = ?, diagnostic_result_json = ?, updated_at = ? WHERE job_id = ?",
                (JobStatus.FAILED.value, json.dumps({"error": str(error_msg)[:240]}), now, job_id),
            )
            return self._row_to_job(conn.execute("SELECT * FROM async_jobs WHERE job_id = ?", (job_id,)).fetchone())

    def complete_job_conditional(
        self,
        job_id: str,
        *,
        lease_owner: str,
        diagnostic_result: dict[str, Any],
        current_impl_fingerprint: str | None = None,
        evidence_contributions: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Conditionally apply worker evidence if objective/criterion revisions & fingerprints still match.

        Workers NEVER authorize objective completion. Stale or contradicted results are retained as
        historical diagnostics with job status `STALE_RESULT`, never overwriting newer state.
        """
        now = time.time()
        with self.store._tx(write=True) as conn:
            jrow = conn.execute("SELECT * FROM async_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not jrow:
                raise OutcomeStoreError(f"Unknown job_id: {job_id}")

            cur_status = str(jrow["status"])
            if cur_status in (JobStatus.APPLIED.value, JobStatus.STALE_RESULT.value):
                # Idempotent: already finalized
                return self._row_to_job(jrow)

            if cur_status == JobStatus.LEASED.value and jrow["lease_owner"] not in ("", lease_owner):
                if jrow["lease_expires_at"] is None or float(jrow["lease_expires_at"]) >= now:
                    raise OutcomeStoreError(f"Job {job_id} is actively leased by another worker")

            obj_id = str(jrow["objective_id"])
            obj = self.store._load_objective_conn(conn, obj_id)
            if obj is None:
                conn.execute(
                    "UPDATE async_jobs SET status = ?, diagnostic_result_json = ?, updated_at = ? WHERE job_id = ?",
                    (JobStatus.STALE_RESULT.value, json.dumps({"stale_reason": "objective_missing", **diagnostic_result}), now, job_id),
                )
                return self._row_to_job(conn.execute("SELECT * FROM async_jobs WHERE job_id = ?", (job_id,)).fetchone())

            stale_reason = ""
            job_rev = int(jrow["objective_revision"])
            if int(obj["revision"]) != job_rev:
                stale_reason = f"objective_revision_mismatch:{job_rev}->{obj['revision']}"

            if not stale_reason:
                expected_crit_revs = json.loads(jrow["criterion_revisions_json"] or "{}")
                actual_crit = {c["criterion_id"]: c for c in obj["criteria"]}
                for cid, exp_crev in expected_crit_revs.items():
                    cobj = actual_crit.get(cid)
                    if not cobj or int(cobj["revision"]) != int(exp_crev):
                        stale_reason = f"criterion_revision_mismatch:{cid}"
                        break
                    if cobj["state"] in (CriterionState.DISPROVEN.value, CriterionState.STALE.value):
                        stale_reason = f"criterion_invalidated:{cid}:{cobj['state']}"
                        break

            if not stale_reason:
                job_fp = str(jrow["impl_fingerprint"] or "")
                latest_fp = current_impl_fingerprint if current_impl_fingerprint is not None else str(obj.get("current_change_fingerprint") or "")
                if job_fp and latest_fp and job_fp != latest_fp:
                    stale_reason = f"impl_fingerprint_mismatch:{job_fp}->{latest_fp}"

            if not stale_reason:
                open_contra = conn.execute(
                    "SELECT contradiction_id FROM contradictions WHERE objective_id = ? AND dispute_status = 'UNRESOLVED'",
                    (obj_id,),
                ).fetchall()
                if open_contra:
                    stale_reason = "unresolved_contradiction_present"

            if not stale_reason:
                newer_invalid = conn.execute(
                    "SELECT verification_id FROM verification_records "
                    "WHERE objective_id = ? AND evidence_status IN ('DISPUTED', 'DISPROVEN', 'STALE') "
                    "AND executed_at >= ?",
                    (obj_id, float(jrow["created_at"])),
                ).fetchall()
                if newer_invalid:
                    stale_reason = "newer_invalidated_verification_present"

            if stale_reason:
                payload = {"stale_reason": stale_reason, "needs_reevaluation": True, "diagnostic": diagnostic_result}
                conn.execute(
                    "UPDATE async_jobs SET status = ?, diagnostic_result_json = ?, updated_at = ? WHERE job_id = ?",
                    (JobStatus.STALE_RESULT.value, json.dumps(payload), now, job_id),
                )
                self.store._append_event(
                    conn,
                    objective_id=obj_id,
                    objective_revision=int(obj["revision"]),
                    event_type="WORKER_STALE_RESULT",
                    payload={"job_id": job_id, **payload},
                    idempotency_key=f"job_stale:{job_id}",
                    created_at=now,
                )
                return self._row_to_job(conn.execute("SELECT * FROM async_jobs WHERE job_id = ?", (job_id,)).fetchone())

            # Conditions match: apply bounded evidence contribution (NEVER marks objective COMPLETED!)
            applied_payload = {"diagnostic": diagnostic_result, "evidence_contributions": list(evidence_contributions or [])}
            conn.execute(
                "UPDATE async_jobs SET status = ?, diagnostic_result_json = ?, updated_at = ? WHERE job_id = ?",
                (JobStatus.APPLIED.value, json.dumps(applied_payload), now, job_id),
            )
            self.store._append_event(
                conn,
                objective_id=obj_id,
                objective_revision=int(obj["revision"]),
                event_type="WORKER_EVIDENCE_APPLIED",
                payload={"job_id": job_id, "job_type": jrow["job_type"], **applied_payload},
                idempotency_key=f"job_applied:{job_id}",
                created_at=now,
            )
            return self._row_to_job(conn.execute("SELECT * FROM async_jobs WHERE job_id = ?", (job_id,)).fetchone())

    @staticmethod
    def _row_to_job(r: Any) -> dict[str, Any]:
        return {
            "job_id": r["job_id"],
            "idempotency_key": r["idempotency_key"],
            "objective_id": r["objective_id"],
            "objective_revision": int(r["objective_revision"]),
            "criterion_revisions": json.loads(r["criterion_revisions_json"] or "{}"),
            "impl_fingerprint": r["impl_fingerprint"],
            "evidence_watermark": r["evidence_watermark"],
            "source_event_ids": json.loads(r["source_event_ids_json"] or "[]"),
            "job_type": r["job_type"],
            "status": r["status"],
            "lease_owner": r["lease_owner"],
            "lease_expires_at": float(r["lease_expires_at"]) if r["lease_expires_at"] is not None else None,
            "diagnostic_result": json.loads(r["diagnostic_result_json"] or "{}"),
            "created_at": float(r["created_at"]),
            "updated_at": float(r["updated_at"]),
        }


def _compute_live_impl_fingerprint(workspace_dir: str, obj: dict[str, Any] | None) -> str | None:
    """Compute live scoped implementation fingerprint without full non-git repo walk."""
    if not obj:
        return None
    from agy_toolkit.evidence_ledger import compute_change_set

    watched: list[str] = []
    for c in obj.get("criteria") or []:
        spec = c.get("spec") if isinstance(c.get("spec"), dict) else {}
        for wp in spec.get("watched_paths") or []:
            if isinstance(wp, str) and wp.strip():
                watched.append(wp.strip())
    is_git_ws = os.path.exists(os.path.join(os.path.realpath(workspace_dir), ".git"))
    if watched:
        cs = compute_change_set(workspace_dir, watched_paths=sorted(set(watched)), require_write_observation=False)
        return str(cs.get("impl_fingerprint") or "")
    if is_git_ws:
        cs = compute_change_set(workspace_dir, watched_paths=None, require_write_observation=False)
        return str(cs.get("impl_fingerprint") or "")
    return str(obj.get("current_change_fingerprint") or "")


def process_pending_jobs(
    workspace_dir: str,
    *,
    objective_id: str | None = None,
    lease_owner: str | None = None,
    lease_ttl_seconds: float = 60.0,
    max_jobs: int = 5,
    auth_state_dir: str | None = None,
    analyzer: Callable[[dict[str, Any], dict[str, Any] | None], dict[str, Any]] | None = None,
    reevaluate: bool = True,
) -> list[dict[str, Any]]:
    """Lease pending/expired jobs, analyze bounded state, persist conditionally, and re-evaluate safely."""
    from agy_toolkit.evidence_ledger import EvidenceLedger
    from agy_toolkit.objective_supervisor import evaluate_outcome

    worker_id = lease_owner or f"worker_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    ostore = OutcomeStore(workspace_dir, auth_state_dir=auth_state_dir)
    jm = AsyncJobManager(ostore)
    ledger = EvidenceLedger(ostore)
    results: list[dict[str, Any]] = []

    for _ in range(max(1, int(max_jobs))):
        job = jm.lease_next_job(
            lease_owner=worker_id,
            lease_ttl_seconds=lease_ttl_seconds,
            objective_id=objective_id,
        )
        if not job:
            break
        jid = str(job["job_id"])
        oid = str(job["objective_id"])
        try:
            live_obj = ostore.get_objective(oid)
            if analyzer is not None:
                analysis = dict(analyzer(job, live_obj) or {})
            else:
                verifs = ledger.list_verifications(oid)
                valid_cnt = sum(1 for v in verifs if v.get("evidence_status") == "VALID")
                stale_cnt = sum(1 for v in verifs if v.get("evidence_status") == "STALE")
                disputed_cnt = sum(1 for v in verifs if v.get("evidence_status") == "DISPUTED")
                analysis = {
                    "diagnostic_result": {
                        "worker": worker_id,
                        "job_type": job["job_type"],
                        "analyzed_revision": job["objective_revision"],
                        "valid_verifs": valid_cnt,
                        "stale_verifs": stale_cnt,
                        "disputed_verifs": disputed_cnt,
                    },
                    "evidence_contributions": [
                        {
                            "kind": "bounded_ledger_diagnostic",
                            "objective_id": oid,
                            "analyzed_revision": job["objective_revision"],
                            "valid_verifs": valid_cnt,
                            "stale_verifs": stale_cnt,
                            "disputed_verifs": disputed_cnt,
                        }
                    ],
                }

            diag = dict(analysis.get("diagnostic_result") or {"summary": "diagnostic_complete"})
            contribs = list(analysis.get("evidence_contributions") or [])
            # Re-fetch current objective and live fingerprint right before conditional commit
            latest_obj = ostore.get_objective(oid)
            live_fp = analysis.get("current_impl_fingerprint")
            if live_fp is None:
                live_fp = _compute_live_impl_fingerprint(workspace_dir, latest_obj)

            done_job = jm.complete_job_conditional(
                jid,
                lease_owner=worker_id,
                diagnostic_result=diag,
                current_impl_fingerprint=live_fp,
                evidence_contributions=contribs,
            )
            if done_job.get("status") == JobStatus.APPLIED.value and reevaluate and latest_obj is not None:
                sup_dec = evaluate_outcome(
                    objective_id=oid,
                    workspace=workspace_dir,
                    session_id=str(latest_obj.get("active_session_id") or ""),
                    outcome_store=ostore,
                    fully_idle=True,
                    is_background_worker=True,
                )
                done_job = dict(done_job)
                done_job["reevaluation_decision"] = (
                    sup_dec.internal_decision.value if sup_dec.internal_decision else sup_dec.state.value
                )
            results.append(done_job)
        except Exception as exc:
            try:
                failed = jm.fail_job(jid, lease_owner=worker_id, error_msg=f"{type(exc).__name__}: {exc}")
                results.append(failed)
            except Exception:
                results.append({"job_id": jid, "objective_id": oid, "status": "ERROR", "error": str(exc)[:200]})
    return results


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Process bounded AGY Outcome Supervisor async jobs.")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--objective-id", default=None)
    parser.add_argument("--max-jobs", type=int, default=5)
    parser.add_argument("--lease-ttl", type=float, default=60.0)
    args = parser.parse_args(argv)
    res = process_pending_jobs(
        args.workspace,
        objective_id=args.objective_id,
        lease_ttl_seconds=args.lease_ttl,
        max_jobs=args.max_jobs,
    )
    print(json.dumps({"processed": len(res), "jobs": [{"job_id": j.get("job_id"), "status": j.get("status")} for j in res]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
