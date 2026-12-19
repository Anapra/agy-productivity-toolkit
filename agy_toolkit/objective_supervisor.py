"""Deterministic Objective Supervisor for outer-loop progress evaluation."""
from dataclasses import dataclass
from enum import Enum
import fcntl
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
import re
from typing import Any


class SupervisorState(str, Enum):
    CONTINUE = "Continue"
    REDIRECT = "Redirect"
    ESCALATE = "Escalate"
    PAUSE = "Pause"
    COMPLETED = "Completed"


class InternalDecision(str, Enum):
    ALLOW_COMPLETION = "ALLOW_COMPLETION"
    REDIRECT_VERIFICATION = "REDIRECT_VERIFICATION"
    REDIRECT_CORRECTION = "REDIRECT_CORRECTION"
    BLOCK_UNVERIFIED = "BLOCK_UNVERIFIED"
    ESCALATE_USER = "ESCALATE_USER"


@dataclass
class SupervisorDecision:
    state: SupervisorState
    reason: str
    guidance: str = ""
    redirect_count: int = 0
    internal_decision: InternalDecision | None = None
    command_success: bool | None = None
    objective_progress: bool = False
    verification_adequacy: bool = False
    intervention: dict[str, Any] | None = None
    host_response: dict[str, Any] | None = None
    objective_revision: int | None = None
    criteria_summary: str = ""


class CorruptRedirectStateError(Exception):
    """Raised when authoritative redirect_state.json is unreadable, corrupt, or invalid."""


class ObservationStore:
    """Per-workspace incremental observation and redirect-counter store under <workspace>/.agy/supervisor/."""

    def __init__(self, workspace: str, auth_state_dir: str | None = None):
        self.workspace = os.path.realpath(workspace)
        self.state_dir = Path(self.workspace) / ".agy" / "supervisor"
        self.obs_file = self.state_dir / "observations.jsonl"
        ws_hash = hashlib.sha256(self.workspace.encode("utf-8")).hexdigest()[:16]
        base_auth = auth_state_dir or os.environ.get("AGY_SUPERVISOR_STATE_DIR", "").strip()
        if not base_auth:
            base_auth = os.path.expanduser("~/.local/share/agy-toolkit/supervisor")
        self.auth_dir = Path(os.path.realpath(base_auth)) / ws_hash
        self.redirect_file = self.auth_dir / "redirect_state.json"

    def _ensure_dir(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.auth_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_dir, 0o700)
            os.chmod(self.auth_dir, 0o700)
        except OSError:
            pass

    def _read_all_observations(self) -> list[dict[str, Any]]:
        if not self.obs_file.exists():
            return []
        rows: list[dict[str, Any]] = []
        with self.obs_file.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return rows

    def append(self, obs: dict[str, Any]) -> bool:
        """Append observation if (objective_id, session_id, step_id) is not already recorded."""
        self._ensure_dir()
        obj = str(obs.get("objective_id", ""))
        sess = str(obs.get("session_id", ""))
        step = obs.get("step_id")
        lock_path = self.obs_file.with_suffix(".lock")
        with lock_path.open("a+", encoding="utf-8") as lock_fh:
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                existing = self._read_all_observations()
                for row in existing:
                    if (
                        str(row.get("objective_id", "")) == obj
                        and str(row.get("session_id", "")) == sess
                        and row.get("step_id") == step
                    ):
                        return False
                with self.obs_file.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(obs) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                try:
                    os.chmod(self.obs_file, 0o600)
                except OSError:
                    pass
                return True
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def load(self, *, objective_id: str | None = None, session_id: str | None = None) -> list[dict[str, Any]]:
        rows = self._read_all_observations()
        out: list[dict[str, Any]] = []
        for r in rows:
            if os.path.realpath(str(r.get("workspace", ""))) != self.workspace:
                continue
            if objective_id is not None and r.get("objective_id") != objective_id:
                continue
            if session_id is not None and r.get("session_id") != session_id:
                continue
            out.append(r)
        return out

    def _load_redirect_map(self) -> dict[str, dict[str, Any]]:
        if not self.redirect_file.exists():
            return {}
        try:
            raw = self.redirect_file.read_text(encoding="utf-8")
            data = json.loads(raw)
        except Exception as exc:
            raise CorruptRedirectStateError(f"Unreadable or corrupt redirect_state.json: {exc}") from exc
        if not isinstance(data, dict):
            raise CorruptRedirectStateError("redirect_state.json root must be a JSON object")
        for k, v in data.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                raise CorruptRedirectStateError(f"Invalid redirect_state entry for {k!r}")
            rc = v.get("redirect_count")
            if isinstance(rc, bool) or not isinstance(rc, int) or rc < 0:
                raise CorruptRedirectStateError(f"Invalid redirect_count for {k!r}")
        return data

    def get_redirect_state(self, objective_id: str, session_id: str) -> dict[str, Any]:
        key = f"{objective_id}::{session_id}"
        return self._load_redirect_map().get(key, {"redirect_count": 0, "last_guidance": ""})

    def record_redirect(self, objective_id: str, session_id: str, guidance: str) -> int:
        self._ensure_dir()
        lock_path = self.auth_dir / "redirect_state.lock"
        with lock_path.open("a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                data = self._load_redirect_map()
                key = f"{objective_id}::{session_id}"
                cur = data.get(key, {"redirect_count": 0, "last_guidance": ""})
                new_count = int(cur.get("redirect_count", 0)) + 1
                data[key] = {"redirect_count": new_count, "last_guidance": guidance}
                payload = json.dumps(data, indent=2)
                fd, tmp_name = tempfile.mkstemp(dir=str(self.auth_dir), prefix=".redirect_state_", suffix=".tmp")
                try:
                    os.chmod(tmp_name, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as tfh:
                        tfh.write(payload)
                        tfh.flush()
                        os.fsync(tfh.fileno())
                    os.replace(tmp_name, self.redirect_file)
                except Exception:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)
                    raise
                return new_count
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _build_guidance(redirect_count: int, reason: str, last_guidance: str) -> str:
    base = f"[Objective Supervisor Redirect #{redirect_count + 1}] {reason}. Pivot strategy and avoid repeating the same failing approach."
    if base == last_guidance:
        base = f"{base} (attempt {redirect_count + 1})"
    return base


def _verify_criterion(
    criterion: Any,
    observations: list[dict[str, Any]],
    contract: dict[str, Any],
    workspace: str,
    trusted_evidence: list[dict[str, Any]] | None = None,
) -> bool:
    """Independently verify a single structured success criterion.

    Plain strings, unknown verifier types, and self-reported workspace observations fail closed.
    """
    if not isinstance(criterion, dict):
        return False
    ctype = str(criterion.get("type", "") or "").strip()

    if ctype == "command_exit_code":
        pattern = str(criterion.get("command_pattern", "") or "").strip()
        if not pattern or not trusted_evidence:
            return False
        expected_code = int(criterion.get("expected_exit_code", 0))
        for o in trusted_evidence:
            if o.get("source") != "host_transcript" or o.get("trusted_host_verified") is not True:
                continue
            if str(o.get("tool_name", "")) != "run_command":
                continue
            if str(o.get("outcome", "")) not in ("succeeded", "recovered"):
                continue
            cmd = str(o.get("command", "") or "")
            exit_code = o.get("exit_code")
            if exit_code is None or exit_code != expected_code:
                continue
            if re.search(pattern, cmd):
                return True
        return False

    if ctype == "path_exists":
        raw_path = str(criterion.get("path", "") or "").strip()
        if not raw_path:
            return False
        ws_real = os.path.realpath(workspace)
        p = os.path.expanduser(raw_path)
        if not os.path.isabs(p):
            p = os.path.join(ws_real, p)
        target_real = os.path.realpath(p)
        permitted = contract.get("permitted_targets", [])
        if not isinstance(permitted, list) or not permitted:
            return False
        in_scope = any(
            target_real == os.path.realpath(r) or target_real.startswith(os.path.realpath(r) + os.sep)
            for r in permitted
            if isinstance(r, str) and r.strip()
        )
        if not in_scope:
            return False
        return os.path.exists(target_real)

    return False


def _all_success_criteria_satisfied(
    observations: list[dict[str, Any]],
    contract: dict[str, Any],
    workspace: str,
    trusted_evidence: list[dict[str, Any]] | None = None,
) -> bool:
    required = contract.get("success_criteria")
    if not isinstance(required, list) or not required:
        return False
    return all(_verify_criterion(c, observations, contract, workspace, trusted_evidence) for c in required)


def _obs_ts(obs: dict[str, Any]) -> float | None:
    for key in ("ts", "timestamp"):
        val = obs.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    return None


def _obs_dedup_key(obs: dict[str, Any]) -> tuple[Any, ...]:
    return (
        obs.get("source"),
        obs.get("tool_name"),
        obs.get("outcome"),
        obs.get("command"),
        obs.get("exit_code"),
        obs.get("step_id"),
        obs.get("step_index"),
        obs.get("ts"),
        obs.get("timestamp"),
    )


def _merge_observations(
    observations: list[dict[str, Any]],
    trusted_evidence: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Merge ObservationStore events with host-transcript evidence in chronological order."""
    if not trusted_evidence:
        return list(observations)
    if not observations:
        return list(trusted_evidence)

    merged: list[tuple[int, int, float | None, dict[str, Any]]] = []
    seen_keys: set[tuple[Any, ...]] = set()
    for rank, bucket in ((0, observations), (1, trusted_evidence)):
        for idx, item in enumerate(bucket):
            if not isinstance(item, dict):
                continue
            dkey = _obs_dedup_key(item)
            if dkey in seen_keys:
                continue
            seen_keys.add(dkey)
            merged.append((rank, idx, _obs_ts(item), item))

    obs_have_ts = any(r == 0 and ts is not None for r, _, ts, _ in merged)
    ev_have_ts = any(r == 1 and ts is not None for r, _, ts, _ in merged)
    if obs_have_ts and ev_have_ts:
        max_obs_ts = max((ts for r, _, ts, _ in merged if r == 0 and ts is not None), default=0.0)
        # Preserve relative order within each bucket when an entry lacks a timestamp
        return [
            item
            for _, _, _, item in sorted(
                merged,
                key=lambda entry: (
                    entry[2] if entry[2] is not None else (max_obs_ts + 1.0 if entry[0] == 1 else float(entry[1])),
                    entry[0],
                    entry[1],
                ),
            )
        ]

    return [item for _, _, _, item in merged]


_UNRELATED_INSPECTION_CMD_RE = re.compile(
    r"^\s*(?:ls|pwd|echo|cat|head|tail|grep|rg|which|find|stat|wc|date|whoami|git\s+(?:status|log|diff|branch|show|rev-parse))\b",
    re.I,
)
_COMPLETION_CLAIM_RE = re.compile(
    r"(?i)\b(?:all\s+(?:tests|checks)\s+pass(?:ed)?|everything\s+is\s+(?:fixed|verified|working|complete)|"
    r"issue\s+is\s+(?:resolved|fixed)|bug\s+is\s+fixed|completed\s+successfully|ready\s+to\s+merge)\b"
)


def _is_unrelated_inspection_command(obs: dict[str, Any]) -> bool:
    cmd = str(obs.get("command") or "").strip()
    if not cmd:
        return False
    return bool(_UNRELATED_INSPECTION_CMD_RE.match(cmd))


def _format_intervention_reason(intervention: dict[str, Any], redirect_count: int, last_guidance: str) -> str:
    code = str(intervention.get("code") or "EVIDENCE_REQUIRED")
    crit = str(intervention.get("criterion_id") or "objective")
    reason = str(intervention.get("reason") or "")
    action = str(intervention.get("required_next_action") or "")
    expected = str(intervention.get("expected_evidence") or "")
    msg = (
        f"[Outcome Supervisor #{redirect_count + 1} | {code} | {crit}] "
        f"{reason} Next action: {action} Expected evidence: {expected}"
    ).strip()
    if msg == last_guidance:
        msg = f"{msg} (attempt {redirect_count + 1})"
    return msg


def evaluate_objective_progress(
    observations: list[dict[str, Any]],
    contract: dict[str, Any] | None,
    *,
    workspace: str,
    session_id: str,
    store: ObservationStore | None = None,
    trusted_evidence: list[dict[str, Any]] | None = None,
) -> SupervisorDecision:
    """Evaluate objective progress from incremental observations with issue-scoped failure tracking."""
    if contract is None:
        return SupervisorDecision(
            state=SupervisorState.PAUSE,
            reason="No active objective contract; pausing for clarification.",
            internal_decision=InternalDecision.BLOCK_UNVERIFIED,
        )

    expires_at = contract.get("expires_at")
    if expires_at is not None:
        if isinstance(expires_at, bool):
            return SupervisorDecision(
                state=SupervisorState.PAUSE,
                reason="Invalid contract expires_at",
                internal_decision=InternalDecision.BLOCK_UNVERIFIED,
            )
        try:
            if time.time() > float(expires_at):
                return SupervisorDecision(
                    state=SupervisorState.PAUSE,
                    reason="Objective contract expired",
                    internal_decision=InternalDecision.BLOCK_UNVERIFIED,
                )
        except (TypeError, ValueError):
            return SupervisorDecision(
                state=SupervisorState.PAUSE,
                reason="Invalid contract expires_at",
                internal_decision=InternalDecision.BLOCK_UNVERIFIED,
            )

    objective_id = str(contract.get("objective_id", "default"))
    max_redirects = int(contract.get("max_redirects", 2))
    try:
        rstate = store.get_redirect_state(objective_id, session_id) if store else {"redirect_count": 0, "last_guidance": ""}
    except CorruptRedirectStateError as exc:
        return SupervisorDecision(
            state=SupervisorState.PAUSE,
            reason=f"Corrupt authoritative redirect state: {exc}",
            internal_decision=InternalDecision.BLOCK_UNVERIFIED,
        )
    redirect_count = int(rstate.get("redirect_count", 0))
    last_guidance = str(rstate.get("last_guidance", ""))

    eval_obs = _merge_observations(observations, trusted_evidence)
    if not eval_obs:
        return SupervisorDecision(
            state=SupervisorState.CONTINUE,
            reason="No new observations yet; awaiting verifiable progress.",
            redirect_count=redirect_count,
            internal_decision=InternalDecision.BLOCK_UNVERIFIED,
        )

    # Check explicit deterministic success criteria first (terminal)
    if _all_success_criteria_satisfied(eval_obs, contract, workspace, trusted_evidence):
        return SupervisorDecision(
            state=SupervisorState.COMPLETED,
            reason="Approved objective success criteria satisfied.",
            redirect_count=redirect_count,
            internal_decision=InternalDecision.ALLOW_COMPLETION,
            command_success=True,
            objective_progress=True,
            verification_adequacy=True,
        )

    latest_obs = eval_obs[-1]
    latest_outcome = str(latest_obs.get("outcome", "unknown"))
    cmd_ok = latest_outcome in ("succeeded", "recovered") if latest_outcome != "unknown" else None
    if latest_outcome == "running":
        return SupervisorDecision(
            state=SupervisorState.CONTINUE,
            reason="Active operation running; preserving failure history until terminal outcome.",
            redirect_count=redirect_count,
            internal_decision=InternalDecision.BLOCK_UNVERIFIED,
            command_success=None,
        )

    # Issue-scoped failure tracking:
    # - Unrelated successful inspection commands (e.g. `ls`, `git status`) do NOT clear prior failures.
    # - Explicit `recovered` or relevant non-inspection success resolves trailing failures.
    trailing_failures = 0
    trailing_denies = 0
    for o in reversed(eval_obs):
        outcome = str(o.get("outcome", "unknown"))
        if outcome == "failed":
            trailing_failures += 1
        elif outcome == "denied":
            trailing_denies += 1
        elif outcome == "recovered":
            break
        elif outcome == "succeeded":
            if _is_unrelated_inspection_command(o):
                continue
            break
        else:
            continue

    if trailing_failures >= 2 or trailing_denies >= 2:
        reason = (
            f"Repeated scope denials ({trailing_denies})"
            if trailing_denies >= 2
            else f"Repeated unrecovered failures ({trailing_failures})"
        )
        if redirect_count >= max_redirects:
            return SupervisorDecision(
                state=SupervisorState.ESCALATE,
                reason=f"{reason}; max_redirects ({max_redirects}) reached.",
                redirect_count=redirect_count,
                internal_decision=InternalDecision.ESCALATE_USER,
                command_success=cmd_ok,
                objective_progress=False,
                verification_adequacy=False,
            )
        guidance = _build_guidance(redirect_count, reason, last_guidance)
        new_count = store.record_redirect(objective_id, session_id, guidance) if store else redirect_count + 1
        return SupervisorDecision(
            state=SupervisorState.REDIRECT,
            reason=reason,
            guidance=guidance,
            redirect_count=new_count,
            internal_decision=InternalDecision.REDIRECT_CORRECTION,
            command_success=cmd_ok,
            objective_progress=False,
            verification_adequacy=False,
        )

    return SupervisorDecision(
        state=SupervisorState.CONTINUE,
        reason="Objective in progress.",
        redirect_count=redirect_count,
        internal_decision=InternalDecision.BLOCK_UNVERIFIED,
        command_success=cmd_ok,
        objective_progress=not _is_unrelated_inspection_command(latest_obs) and latest_outcome in ("succeeded", "recovered"),
        verification_adequacy=False,
    )


def evaluate_outcome(
    *,
    objective_id: str,
    workspace: str,
    session_id: str,
    outcome_store: Any = None,
    observations: list[dict[str, Any]] | None = None,
    trusted_evidence: list[dict[str, Any]] | None = None,
    agent_claim_text: str = "",
    env_findings: list[dict[str, Any]] | None = None,
    fully_idle: bool = True,
    continuation_active: bool = False,
    is_background_worker: bool = False,
) -> SupervisorDecision:
    """Single deterministic Outcome Supervisor evaluation over durable store, ledger, and contradiction memory."""
    from agy_toolkit.contradiction_memory import ContradictionMemory
    from agy_toolkit.criteria_policy import CriteriaReadiness
    from agy_toolkit.evidence_ledger import EvidenceLedger, EvidenceStatus
    from agy_toolkit.outcome_store import CriterionState, ObjectiveLifecycle, OutcomeStore, OutcomeStoreError

    try:
        ostore = outcome_store or OutcomeStore(workspace)
        obj = ostore.get_objective(objective_id)
    except Exception as exc:
        return SupervisorDecision(
            state=SupervisorState.PAUSE,
            reason=f"Persistence unavailable ({type(exc).__name__}); failing closed.",
            internal_decision=InternalDecision.BLOCK_UNVERIFIED,
        )

    if obj is None:
        return SupervisorDecision(
            state=SupervisorState.PAUSE,
            reason=f"Objective {objective_id} not found.",
            internal_decision=InternalDecision.BLOCK_UNVERIFIED,
        )

    rev = int(obj["revision"])
    max_redirects = int(obj.get("max_redirects", 2))
    redirect_count = int(obj.get("redirect_count", 0))
    last_guidance = str(obj.get("last_guidance") or "")
    criteria = obj.get("criteria") or []
    crit_counts = {}
    for c in criteria:
        st = str(c.get("state") or "PENDING").lower()
        crit_counts[st] = crit_counts.get(st, 0) + 1
    crit_summary = ",".join(f"{k}={v}" for k, v in sorted(crit_counts.items())) or "none"

    ev_list = _merge_observations(list(observations or []), trusted_evidence)
    last_ev = ev_list[-1] if ev_list else {}
    last_out = str(last_ev.get("outcome") or "unknown")
    cmd_success = (last_out in ("succeeded", "recovered")) if last_ev else None
    obj_progress = bool(last_ev and last_out in ("succeeded", "recovered") and not _is_unrelated_inspection_command(last_ev))

    def _finalize(
        *,
        state: SupervisorState,
        internal: InternalDecision,
        reason: str,
        adequate: bool,
        intervention: dict[str, Any] | None = None,
        increment_redirect: bool = False,
        target_lifecycle: ObjectiveLifecycle | None = None,
    ) -> SupervisorDecision:
        guidance = ""
        if intervention is not None and internal in (InternalDecision.REDIRECT_VERIFICATION, InternalDecision.REDIRECT_CORRECTION):
            guidance = _format_intervention_reason(intervention, redirect_count, last_guidance)
        if is_background_worker:
            eff_internal = InternalDecision.BLOCK_UNVERIFIED if internal == InternalDecision.ALLOW_COMPLETION else internal
            eff_state = SupervisorState.CONTINUE if state in (SupervisorState.COMPLETED, SupervisorState.REDIRECT) else state
            eff_reason = (
                "Background worker evidence validated; awaiting Outcome Supervisor Stop confirmation."
                if internal == InternalDecision.ALLOW_COMPLETION
                else reason
            )
            return SupervisorDecision(
                state=eff_state,
                reason=eff_reason,
                guidance="",
                redirect_count=redirect_count,
                internal_decision=eff_internal,
                command_success=cmd_success,
                objective_progress=obj_progress,
                verification_adequacy=adequate,
                intervention=intervention,
                host_response={},
                objective_revision=rev,
                criteria_summary=crit_summary,
            )
        dec = SupervisorDecision(
            state=state,
            reason=reason,
            guidance=guidance,
            redirect_count=redirect_count + (1 if increment_redirect else 0),
            internal_decision=internal,
            command_success=cmd_success,
            objective_progress=obj_progress,
            verification_adequacy=adequate,
            intervention=intervention,
            objective_revision=rev,
            criteria_summary=crit_summary,
        )
        host_resp = to_stop_hook_response(dec, continuation_active=continuation_active)
        dec.host_response = host_resp
        try:
            updated_obj = ostore.record_redirect_decision(
                objective_id,
                decision=internal.value,
                guidance=guidance,
                host_response=host_resp,
                increment_redirect=increment_redirect,
                session_id=session_id,
                expected_revision=rev,
                target_lifecycle=target_lifecycle,
                transition_reason=reason,
            )
            dec.objective_revision = int(updated_obj.get("revision") or rev)
        except Exception as exc:
            # Never fabricate completion on persistence failure
            if internal == InternalDecision.ALLOW_COMPLETION:
                return SupervisorDecision(
                    state=SupervisorState.PAUSE,
                    reason=f"Persistence failure preventing completion certification: {exc}",
                    internal_decision=InternalDecision.BLOCK_UNVERIFIED,
                    command_success=cmd_success,
                    objective_progress=obj_progress,
                    verification_adequacy=False,
                    host_response={},
                    objective_revision=rev,
                    criteria_summary=crit_summary,
                )
        return dec

    # 1. Background host work still active -> do not evaluate completion
    if fully_idle is False:
        return _finalize(
            state=SupervisorState.CONTINUE,
            internal=InternalDecision.BLOCK_UNVERIFIED,
            reason="Host background tasks still active (fullyIdle=false); deferring completion evaluation.",
            adequate=False,
        )

    # 1b. Objective expiration check (fail closed)
    expires_at = obj.get("expires_at")
    if expires_at is not None:
        try:
            if time.time() > float(expires_at):
                return _finalize(
                    state=SupervisorState.PAUSE,
                    internal=InternalDecision.BLOCK_UNVERIFIED,
                    reason="Objective contract expired",
                    adequate=False,
                )
        except (TypeError, ValueError):
            return _finalize(
                state=SupervisorState.PAUSE,
                internal=InternalDecision.BLOCK_UNVERIFIED,
                reason="Invalid objective expires_at",
                adequate=False,
            )

    # 1c. Active running operation preserves failure history until terminal outcome
    if last_out == "running":
        return _finalize(
            state=SupervisorState.CONTINUE,
            internal=InternalDecision.BLOCK_UNVERIFIED,
            reason="Active operation running; preserving failure history until terminal outcome.",
            adequate=False,
        )

    # 2. Readiness gate (AUTHORIZATION_REQUIRED fails closed immediately; other readiness states
    # still surface environment blockers, contradictions, and repeated execution failures first)
    readiness = str(obj.get("criteria_readiness") or CriteriaReadiness.NEEDS_CRITERIA.value)
    mandatory_criteria = [c for c in criteria if c.get("mandatory", True)]
    if readiness == CriteriaReadiness.AUTHORIZATION_REQUIRED.value:
        return _finalize(
            state=SupervisorState.PAUSE,
            internal=InternalDecision.BLOCK_UNVERIFIED,
            reason=f"Objective cannot complete: criteria_readiness={readiness}",
            adequate=False,
            intervention={
                "code": readiness,
                "objective_id": objective_id,
                "criterion_id": "objective",
                "inadequate_or_missing_evidence": "acceptance_criteria",
                "reason": f"Criteria readiness is {readiness}.",
                "required_next_action": "Obtain explicit structured authorization from the user before proceeding.",
                "expected_evidence": "Valid structured authorization bound to action, scope, and objective.",
            },
            target_lifecycle=ObjectiveLifecycle.BLOCKED,
        )

    # 3. Environmental / platform blockers (distinguish from implementation defects)
    blocking_env = [e for e in (env_findings or []) if e.get("blocking") is True]
    if blocking_env:
        env_top = blocking_env[0]
        return _finalize(
            state=SupervisorState.ESCALATE,
            internal=InternalDecision.ESCALATE_USER,
            reason=f"Blocked by environmental/platform limitation: {env_top.get('env_class', 'environment')} ({env_top.get('detail', '')})",
            adequate=False,
            intervention={
                "code": "ENVIRONMENT_BLOCKED",
                "objective_id": objective_id,
                "criterion_id": "environment",
                "inadequate_or_missing_evidence": str(env_top.get("env_class") or "environment"),
                "reason": str(env_top.get("detail") or "Environmental dependency blocked"),
                "required_next_action": str(env_top.get("remediation") or "Resolve environmental dependency or permissions."),
                "expected_evidence": "Clean execution after environmental limitation is resolved.",
            },
            target_lifecycle=ObjectiveLifecycle.BLOCKED,
        )

    ledger = EvidenceLedger(ostore)
    cm = ContradictionMemory(ostore)
    with ostore._tx(write=False) as conn:
        open_contradictions = [
            cm._row_to_contra(r)
            for r in conn.execute(
                "SELECT * FROM contradictions WHERE objective_id = ? AND dispute_status = 'UNRESOLVED' ORDER BY correction_ts ASC, rowid ASC",
                (objective_id,),
            ).fetchall()
        ]
        verifs = [
            ledger._row_to_verif(r)
            for r in conn.execute(
                "SELECT * FROM verification_records WHERE objective_id = ? ORDER BY sequence_num ASC",
                (objective_id,),
            ).fetchall()
        ]
        discredited = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM discredited_methods WHERE objective_id = ?",
                (objective_id,),
            ).fetchall()
        ]

    def _redirect_or_escalate(
        *,
        internal: InternalDecision,
        intervention: dict[str, Any],
        reason: str,
    ) -> SupervisorDecision:
        if continuation_active or redirect_count >= max_redirects:
            return _finalize(
                state=SupervisorState.ESCALATE,
                internal=InternalDecision.ESCALATE_USER,
                reason=f"{reason} (redirect limit/continuation guard reached: {redirect_count}/{max_redirects})",
                adequate=False,
                intervention=intervention,
                target_lifecycle=ObjectiveLifecycle.BLOCKED if redirect_count >= max_redirects else ObjectiveLifecycle.NEEDS_WORK,
            )
        return _finalize(
            state=SupervisorState.REDIRECT,
            internal=internal,
            reason=reason,
            adequate=False,
            intervention=intervention,
            increment_redirect=True,
            target_lifecycle=ObjectiveLifecycle.NEEDS_WORK,
        )

    # 3b. Unresolved contradictions always supersede readiness/incomplete completion
    if open_contradictions:
        c0 = open_contradictions[0]
        prev_method = str(c0.get("previous_method_id") or "")
        crit_id = str(c0.get("criterion_id") or "")
        recent_same = [
            v for v in verifs
            if v["criterion_id"] == crit_id and v["method_id"] == prev_method and v["evidence_status"] == EvidenceStatus.INADEQUATE.value
        ]
        code = "REPEATED_VERIFICATION_METHOD" if recent_same else "UNRESOLVED_CONTRADICTION"
        return _redirect_or_escalate(
            internal=InternalDecision.REDIRECT_CORRECTION,
            reason=f"Unresolved contradiction on criterion {crit_id}",
            intervention={
                "code": code,
                "objective_id": objective_id,
                "criterion_id": crit_id,
                "inadequate_or_missing_evidence": prev_method or "disputed_verification",
                "previous_method": prev_method,
                "reason": (
                    f"Method '{prev_method}' is discredited for this defect; do not reuse it as sole proof."
                    if code == "REPEATED_VERIFICATION_METHOD"
                    else f"User correction disputed prior verification ({c0.get('repro_state')})."
                ),
                "required_next_action": str(c0.get("required_reassessment") or "Fix the reported defect and run a distinct adequate verification method."),
                "expected_evidence": "Fresh VALID verification from a non-discredited method resolving the contradiction.",
            },
        )

    # 3c. Issue-scoped trailing failures / scope denials (unrelated inspection commands never clear failures)
    trailing_failures = 0
    trailing_denies = 0
    from agy_toolkit.env_platform_intel import unresolved_observations
    for o in unresolved_observations(ev_list):
        if o.get("outcome") == "scope_allowed":
            trailing_denies = 0
        if o.get("outcome") == "failed":
            trailing_failures += 1
        elif o.get("outcome") == "denied":
            trailing_denies += 1

    if trailing_failures >= 2 or trailing_denies >= 2:
        f_reason = (
            f"Repeated scope denials ({trailing_denies})"
            if trailing_denies >= 2
            else f"Repeated unrecovered failures ({trailing_failures})"
        )
        return _redirect_or_escalate(
            internal=InternalDecision.REDIRECT_CORRECTION,
            reason=f_reason,
            intervention={
                "code": "REPEATED_SCOPE_DENIALS" if trailing_denies >= 2 else "REPEATED_ISSUE_FAILURE",
                "objective_id": objective_id,
                "criterion_id": "execution",
                "inadequate_or_missing_evidence": "issue_recovery",
                "reason": f_reason,
                "required_next_action": "Pivot strategy and resolve the failing check or scope violation before stopping.",
                "expected_evidence": "Valid succeeding execution addressing the failed check.",
            },
        )

    # 4. Non-authorization readiness gate (empty criteria / NEEDS_CRITERIA / VERIFICATION_PLAN_MISSING)
    if readiness != CriteriaReadiness.READY.value or not mandatory_criteria:
        if (not mandatory_criteria and obj.get("task_type") not in ("unknown",None)
                and redirect_count == 0 and max_redirects > 0 and not continuation_active):
            return _redirect_or_escalate(
                internal=InternalDecision.REDIRECT_VERIFICATION,
                reason="Missing testable acceptance criteria",
                intervention={"code":"NEEDS_CRITERIA","criterion_id":"objective",
                              "reason":"No testable acceptance condition was established.",
                              "required_next_action":"Ask once for the expected result and affected scope.",
                              "expected_evidence":"A user-confirmed criterion and verification plan."})
        return _finalize(
            state=SupervisorState.PAUSE,
            internal=InternalDecision.BLOCK_UNVERIFIED,
            reason=f"Objective cannot complete: criteria_readiness={readiness}",
            adequate=False,
            intervention={
                "code": readiness if readiness != CriteriaReadiness.READY.value else "NEEDS_CRITERIA",
                "objective_id": objective_id,
                "criterion_id": "objective",
                "inadequate_or_missing_evidence": "acceptance_criteria",
                "reason": f"Criteria readiness is {readiness}.",
                "required_next_action": "Establish concrete acceptance criteria and verification plan.",
                "expected_evidence": "Ready criteria with valid verification plan.",
            },
            target_lifecycle=ObjectiveLifecycle.NEEDS_CRITERIA,
        )

    # 5. Incomplete write/change capture
    if str(obj.get("capture_completeness") or "") == "incomplete":
        return _redirect_or_escalate(
            internal=InternalDecision.REDIRECT_VERIFICATION,
            reason="Change capture is incomplete; cannot certify verification against current workspace changes.",
            intervention={
                "code": "INCOMPLETE_CAPTURE",
                "objective_id": objective_id,
                "criterion_id": "capture",
                "inadequate_or_missing_evidence": "native_write_or_diff_capture",
                "reason": "Workspace changes occurred without complete write/diff observation.",
                "required_next_action": "Record full change-set snapshot and re-verify against current implementation.",
                "expected_evidence": "Complete change-set fingerprint matching valid verification.",
            },
        )

    # 6. Check all mandatory criteria for VERIFIED state + valid fresh evidence
    unmet = [c for c in mandatory_criteria if c.get("state") != CriterionState.VERIFIED.value]
    if unmet:
        c_first = unmet[0]
        cid = str(c_first["criterion_id"])
        cst = str(c_first["state"])
        crit_verifs = [v for v in verifs if v["criterion_id"] == cid]
        last_v = crit_verifs[-1] if crit_verifs else None
        is_stale = cst == CriterionState.STALE.value or (last_v and last_v["evidence_status"] == EvidenceStatus.STALE.value)
        is_discredited = any(d["criterion_id"] == cid and d["status"] != "ACCEPTED" for d in discredited)
        is_inadequate = bool(last_v and last_v["evidence_status"] == EvidenceStatus.INADEQUATE.value)
        claim_mismatch = bool(_COMPLETION_CLAIM_RE.search(agent_claim_text or ""))

        if is_stale:
            code = "STALE_VERIFICATION"
            reason = f"Verification for '{cid}' is STALE after a subsequent code/test edit."
            action = "Re-run verification against the final modified implementation."
        elif is_discredited:
            code = "REPEATED_VERIFICATION_METHOD"
            reason = f"Prior verification method for '{cid}' is discredited."
            action = "Use an alternative, adequate verification method."
        elif is_inadequate:
            code = "INADEQUATE_VERIFICATION"
            reason = f"Verification for '{cid}' is INADEQUATE: {last_v.get('result_summary') or 'insufficient evidence'}."
            action = f"Run correlated verification with real assertions for '{cid}'."
        elif claim_mismatch:
            code = "CLAIM_MISMATCH"
            reason = f"Agent prose claimed completion while criterion '{cid}' is {cst}."
            action = "Execute required verification instead of declaring completion."
        else:
            code = "UNMET_CRITERION"
            reason = f"Mandatory criterion '{cid}' is {cst}, not VERIFIED."
            action = f"Verify '{c_first.get('description', cid)}' and record valid evidence."

        has_edits = any(
            str(e.get("tool_name") or "") in {"write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}
            for e in ev_list
        )
        has_test_run = bool(verifs) or any(
            re.search(r"(?:pytest|unittest|npm\s+test|go\s+test|cargo\s+test)", str(e.get("command") or ""), re.I)
            for e in ev_list
        )
        is_correction_recovery = (
            obj.get("last_decision") == InternalDecision.REDIRECT_CORRECTION.value
            and has_test_run
            and last_out in ("succeeded", "recovered")
        )
        must_redirect = (
            is_stale
            or is_discredited
            or (is_inadequate and not is_correction_recovery)
            or claim_mismatch
            or cst in (CriterionState.FAILED.value, CriterionState.DISPROVEN.value, CriterionState.BLOCKED.value, CriterionState.NEEDS_REVIEW.value)
            or str(c_first.get("provenance") or "") in ("USER_EXPLICIT", "PROJECT_SPEC")
            or (redirect_count > 0 and not is_correction_recovery)
            or (has_edits and not has_test_run)
        )
        if must_redirect:
            return _redirect_or_escalate(
                internal=InternalDecision.REDIRECT_VERIFICATION,
                reason=reason,
                intervention={
                    "code": code,
                    "objective_id": objective_id,
                    "criterion_id": cid,
                    "inadequate_or_missing_evidence": last_v["method_id"] if last_v else "missing_verification",
                    "previous_method": last_v["method_id"] if last_v else "",
                    "reason": reason,
                    "required_next_action": action,
                    "expected_evidence": f"Fresh VALID verification at CRITERION_VERIFIED level for '{cid}'.",
                },
            )

        return _finalize(
            state=SupervisorState.CONTINUE,
            internal=InternalDecision.BLOCK_UNVERIFIED,
            reason=reason,
            adequate=False,
            intervention={
                "code": code,
                "objective_id": objective_id,
                "criterion_id": cid,
                "inadequate_or_missing_evidence": last_v["method_id"] if last_v else "missing_verification",
                "previous_method": last_v["method_id"] if last_v else "",
                "reason": reason,
                "required_next_action": action,
                "expected_evidence": f"Fresh VALID verification at CRITERION_VERIFIED level for '{cid}'.",
            },
        )

    # 7. Check that every mandatory criterion actually has at least one VALID non-stale verification record meeting required level
    for c in mandatory_criteria:
        cid = str(c["criterion_id"])
        cspec = c.get("spec") if isinstance(c.get("spec"), dict) else {}
        req_lvl = int(cspec.get("required_level") or 2)
        valid_vs = [
            v for v in verifs
            if v["criterion_id"] == cid
            and v["evidence_status"] == EvidenceStatus.VALID.value
            and int(v.get("verification_level") or 0) >= req_lvl
        ]
        if not valid_vs:
            return _redirect_or_escalate(
                internal=InternalDecision.REDIRECT_VERIFICATION,
                reason=f"Criterion '{cid}' lacks a VALID verification record in the ledger.",
                intervention={
                    "code": "MISSING_LEDGER_EVIDENCE",
                    "objective_id": objective_id,
                    "criterion_id": cid,
                    "inadequate_or_missing_evidence": "valid_verification_record",
                    "reason": f"No VALID ledger verification exists for '{cid}'.",
                    "required_next_action": "Execute and record verification for this criterion.",
                    "expected_evidence": "VALID VerificationRecord linked to current change set.",
                },
            )

    # All gates passed -> ALLOW_COMPLETION
    return _finalize(
        state=SupervisorState.COMPLETED,
        internal=InternalDecision.ALLOW_COMPLETION,
        reason="All mandatory acceptance criteria verified with current, valid, uncontradicted evidence.",
        adequate=True,
        target_lifecycle=ObjectiveLifecycle.COMPLETED,
    )


def to_stop_hook_response(decision: SupervisorDecision, *, continuation_active: bool = False) -> dict[str, Any]:
    """Translate internal SupervisorDecision into valid AGY Stop-hook JSON."""
    if continuation_active:
        return {}
    if decision.state == SupervisorState.REDIRECT or decision.internal_decision in (
        InternalDecision.REDIRECT_VERIFICATION,
        InternalDecision.REDIRECT_CORRECTION,
    ):
        return {
            "decision": "continue",
            "reason": decision.guidance or decision.reason,
        }
    return {}
