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


@dataclass
class SupervisorDecision:
    state: SupervisorState
    reason: str
    guidance: str = ""
    redirect_count: int = 0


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


def evaluate_objective_progress(
    observations: list[dict[str, Any]],
    contract: dict[str, Any] | None,
    *,
    workspace: str,
    session_id: str,
    store: ObservationStore | None = None,
    trusted_evidence: list[dict[str, Any]] | None = None,
) -> SupervisorDecision:
    """Evaluate objective progress from incremental observations."""
    if contract is None:
        return SupervisorDecision(
            state=SupervisorState.PAUSE,
            reason="No active objective contract; pausing for clarification.",
        )

    expires_at = contract.get("expires_at")
    if expires_at is not None:
        if isinstance(expires_at, bool):
            return SupervisorDecision(state=SupervisorState.PAUSE, reason="Invalid contract expires_at")
        try:
            if time.time() > float(expires_at):
                return SupervisorDecision(state=SupervisorState.PAUSE, reason="Objective contract expired")
        except (TypeError, ValueError):
            return SupervisorDecision(state=SupervisorState.PAUSE, reason="Invalid contract expires_at")

    objective_id = str(contract.get("objective_id", "default"))
    max_redirects = int(contract.get("max_redirects", 2))
    try:
        rstate = store.get_redirect_state(objective_id, session_id) if store else {"redirect_count": 0, "last_guidance": ""}
    except CorruptRedirectStateError as exc:
        return SupervisorDecision(state=SupervisorState.PAUSE, reason=f"Corrupt authoritative redirect state: {exc}")
    redirect_count = int(rstate.get("redirect_count", 0))
    last_guidance = str(rstate.get("last_guidance", ""))

    eval_obs = _merge_observations(observations, trusted_evidence)
    if not eval_obs:
        return SupervisorDecision(
            state=SupervisorState.CONTINUE,
            reason="No new observations yet; awaiting verifiable progress.",
            redirect_count=redirect_count,
        )

    # Check explicit deterministic success criteria first (terminal)
    if _all_success_criteria_satisfied(eval_obs, contract, workspace, trusted_evidence):
        return SupervisorDecision(
            state=SupervisorState.COMPLETED,
            reason="Approved objective success criteria satisfied.",
            redirect_count=redirect_count,
        )

    # Transition policy:
    # - 'running' indicates active work: wait (CONTINUE) without erasing prior failures.
    # - 'incomplete' / 'unknown' are neutral: they do not resolve prior failures.
    # - 'recovered' / 'succeeded' resolve trailing failures.
    latest_outcome = str(eval_obs[-1].get("outcome", "unknown"))
    if latest_outcome == "running":
        return SupervisorDecision(
            state=SupervisorState.CONTINUE,
            reason="Active operation running; preserving failure history until terminal outcome.",
            redirect_count=redirect_count,
        )

    # Count trailing unrecovered failures or scope denials
    trailing_failures = 0
    trailing_denies = 0
    for o in reversed(eval_obs):
        outcome = str(o.get("outcome", "unknown"))
        if outcome == "failed":
            trailing_failures += 1
        elif outcome == "denied":
            trailing_denies += 1
        elif outcome in ("recovered", "succeeded"):
            break
        else:
            # unknown / incomplete are neutral, not progress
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
            )
        guidance = _build_guidance(redirect_count, reason, last_guidance)
        new_count = store.record_redirect(objective_id, session_id, guidance) if store else redirect_count + 1
        return SupervisorDecision(
            state=SupervisorState.REDIRECT,
            reason=reason,
            guidance=guidance,
            redirect_count=new_count,
        )

    return SupervisorDecision(
        state=SupervisorState.CONTINUE,
        reason="Objective in progress.",
        redirect_count=redirect_count,
    )


def to_stop_hook_response(decision: SupervisorDecision) -> dict[str, Any]:
    """Translate internal SupervisorDecision into AGY Stop-hook JSON."""
    if decision.state == SupervisorState.REDIRECT:
        return {
            "decision": "continue",
            "reason": decision.guidance,
        }
    return {}
