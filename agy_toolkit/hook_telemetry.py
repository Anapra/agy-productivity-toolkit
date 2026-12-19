#!/usr/bin/env python3
"""
Fail-Safe, Zero-PII Hook Telemetry Module (stdlib-only).

Invariants:
1. Never break a hook: all I/O and serialization errors are swallowed silently.
2. Zero PII / zero secrets by construction: only explicitly whitelisted keys
   are emitted, and workspace values are reduced to canonical basenames.
3. Lock-file rotation: acquires fcntl.flock on a sidecar .lock file before
   rotating hooks.jsonl -> hooks.jsonl.1 at max_bytes (default 10 MB) with 0o600 mode.
"""
from __future__ import annotations

import fcntl
import json
import os
import time
from datetime import datetime, timezone
import sys
from typing import Any

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit import config  # noqa: E402

DEFAULT_TELEMETRY_PATH = os.path.join(config.get_telemetry_dir(), "hooks.jsonl")
DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # 10 MB

ALLOWED_COMMON_KEYS = frozenset({
    "ts",
    "hook",
    "workspace",
    "duration_ms",
    "ok",
    "error",
    "objective_id", "objective_revision", "user_turns", "corrections",
})

ALLOWED_HOOK_KEYS: dict[str, frozenset[str]] = {
    "PreToolUse": frozenset({
        "tool_name",
        "decision",
        "rule_id",
    }),
    "PostToolUse": frozenset({
        "tool_name",
    }),
    "SessionStart": frozenset({
        "miner_ms",
        "miner_timed_out",
        "git_ms",
        "git_timed_out",
        "personal_briefing_ms",
        "personal_timed_out",
        "staging_read_ms",
        "pending_count",
        "scan_status",
        "quarantined_pending_count",
        "timed_out",
        "rules_delivery_mode",
        "injected_rules_chars",
    }),
    "Stop": frozenset({
        "transcript_lines_read",
        "new_steps_delta",
        "candidates_staged",
        "miner_candidates_staged",
        "advisor_candidates_staged",
        "secret_rejected_count",
        "excerpt_redacted_count",
        "objective_id",
        "objective_revision",
        "contract_available",
        "criteria_readiness",
        "criteria_summary",
        "evidence_count",
        "ptu_records_loaded",
        "change_fingerprint",
        "capture_completeness",
        "verification_freshness",
        "contradiction_status",
        "env_classification",
        "supervisor_trigger",
        "internal_decision",
        "decision_reason",
        "redirect_count",
        "decision",
        "host_response_decision",
        "worker_job_id",
        "persistence_error",
        "escalation_reason",
    }),
}


def ms_since(start_ns: int) -> float:
    """Return elapsed milliseconds since perf_counter_ns() start_ns."""
    return round(max(0, time.perf_counter_ns() - start_ns) / 1_000_000.0, 3)


def sanitize_workspace_name(workspace_path: str | None) -> str:
    """Reduce a workspace path to its basename (never emit full paths)."""
    if not workspace_path:
        return "unknown"
    try:
        canon = os.path.realpath(str(workspace_path).strip())
        base = os.path.basename(canon.rstrip("/"))
        return base or "root"
    except Exception:
        return "unknown"


def sanitize_error_label(err: BaseException | str | None) -> str | None:
    """Return a short exception type/tag without paths or secret payloads."""
    if err is None:
        return None
    if isinstance(err, BaseException):
        return type(err).__name__
    text = str(err).strip().split("\n", 1)[0]
    return text[:48] if text else None


def _resolve_telemetry_path(telemetry_path: str | None) -> str:
    if telemetry_path:
        return telemetry_path
    env_path = os.environ.get("AGENT_TELEMETRY_PATH", "").strip()
    return env_path or DEFAULT_TELEMETRY_PATH


def _resolve_max_bytes(max_bytes: int | None) -> int:
    if max_bytes is not None:
        return max(1, int(max_bytes))
    env_val = os.environ.get("AGENT_TELEMETRY_MAX_BYTES", "").strip()
    if env_val:
        try:
            return max(1, int(env_val))
        except Exception:
            pass
    return DEFAULT_MAX_BYTES


def build_sanitized_record(hook: str, fields: dict[str, Any]) -> dict[str, Any]:
    """Build a strictly whitelisted JSONL record with zero PII/secrets."""
    allowed = ALLOWED_COMMON_KEYS | ALLOWED_HOOK_KEYS.get(hook, frozenset())
    record: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "hook": hook,
    }
    for key, val in fields.items():
        if key not in allowed or key in ("ts", "hook"):
            continue
        if key == "workspace":
            record["workspace"] = sanitize_workspace_name(val)
        elif key in {"decision_reason", "escalation_reason"}:
            codes = {"NEEDS_CRITERIA","AUTHORIZATION_REQUIRED","VERIFICATION_PLAN_MISSING",
                     "UNRESOLVED_CONTRADICTION","INCOMPLETE_CAPTURE","ENVIRONMENT_BLOCKED",
                     "REPEATED_SCOPE_DENIALS","REPEATED_ISSUE_FAILURE","REPEATED_VERIFICATION_METHOD"}
            record[key] = val if val in codes else (fields.get("internal_decision", "unknown") if val else "")
        elif key == "error":
            clean_err = sanitize_error_label(val)
            if clean_err is not None:
                record["error"] = clean_err
        elif isinstance(val, (bool, int, float, str)) or val is None:
            record[key] = val
    if isinstance(fields.get("_host_payload"), dict):
        from agy_toolkit.host_events import normalize
        record.update(normalize(hook, fields, fields["_host_payload"]))
    return record


def emit_hook_event(
    hook: str,
    fields: dict[str, Any],
    *,
    telemetry_path: str | None = None,
    max_bytes: int | None = None,
) -> None:
    """
    Append one whitelisted telemetry JSONL line atomically under a sidecar .lock.
    Swallows all errors silently so hooks never fail or alter stdout.
    """
    try:
        target = _resolve_telemetry_path(telemetry_path)
        limit = _resolve_max_bytes(max_bytes)
        record = build_sanitized_record(hook, fields)
        line = json.dumps(record, separators=(",", ":")) + "\n"

        parent = os.path.dirname(os.path.abspath(target))
        os.makedirs(parent, mode=0o700, exist_ok=True)
        lock_path = f"{target}.lock"

        with open(lock_path, "a+", encoding="utf-8") as lf:
            os.chmod(lock_path, 0o600)
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                if os.path.exists(target) and os.path.getsize(target) >= limit:
                    rotated = f"{target}.1"
                    os.replace(target, rotated)
                    try:
                        os.chmod(rotated, 0o600)
                    except Exception:
                        pass

                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    os.write(fd, line.encode("utf-8"))
                finally:
                    os.close(fd)
                os.chmod(target, 0o600)
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
