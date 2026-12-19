"""Host-specific normalization. Do not infer permission from a policy or hook exit."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from typing import Any

from agy_toolkit import __version__


def opaque(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]


def terminal(payload: dict, code: int | None = None) -> str:
    result = payload.get("result")
    nested = result if isinstance(result, dict) else {}
    call = payload.get("toolCall")
    sources = (payload, nested, call if isinstance(call, dict) else {})
    states = {
        str(src.get(key) or "").lower()
        for src in sources
        for key in ("status", "outcome", "state")
    } - {""}
    permission = str(payload.get("permissionOutcome") or "").lower()
    if permission in {
        "denied",
        "rejected",
        "blocked",
        "aborted",
        "canceled",
        "cancelled",
        "timeout",
        "timed_out",
    }:
        states.add(permission)
    if isinstance(result, str):
        negative = re.match(
            r"^(?:operation |command |tool )?(cancelled|canceled|denied|timeout|timed out|failed|error|incomplete)\b",
            result.strip(),
            re.I,
        )
        if negative:
            states.add(negative.group(1).lower().replace(" ", "_"))
    if any(
        src[key] != code or type(src[key]) is not int
        for src in sources
        for key in ("exitCode", "exit_code")
        if key in src
    ):
        return "unknown"
    for outcome, flags in (
        ("denied", ("denied", "rejected", "blocked")),
        ("canceled", ("cancelled", "canceled", "aborted")),
        ("timed_out", ("timeout", "timed_out", "timedout")),
    ):
        if states.intersection(flags) or any(
            src.get(k) is True
            for src in sources
            for k in (*flags, "timedOut" if outcome == "timed_out" else outcome)
        ):
            return outcome
    if any(
        src.get("error") or src.get("success") is False for src in sources
    ) or states.intersection({"failed", "error", "failure"}):
        return "failed"
    if states - {"ok", "done", "success", "succeeded", "completed"}:
        return "unknown"
    if any(src.get("incomplete") is True for src in sources):
        return "unknown"
    if code is not None:
        return "succeeded" if code == 0 else "failed"
    if states or payload.get("success") is True or nested.get("success") is True:
        return "succeeded"
    if isinstance(result, str) and re.fullmatch(
        r"(?:ok|(?:Edited|Wrote|Created|Updated) .+|Made \d+ replacements? in .+)",
        result.strip(),
        re.I,
    ):
        return "succeeded"
    return "unknown"


def normalize(hook: str, fields: dict[str, Any], payload: dict) -> dict:
    workspace = opaque(os.path.realpath(str(fields.get("workspace") or ".")))
    result = dict(
        schema_version=2,
        host="antigravity",
        runtime_version=__version__,
        workspace=workspace,
    )
    conv = str(payload.get("conversationId") or "")
    sess = str(payload.get("sessionId") or conv)
    if conv:
        result["conversation"] = opaque(workspace, conv)
    if sess:
        result["session"] = opaque(workspace, conv, sess)
    if fields.get("objective_id"):
        result["objective_id"] = opaque(workspace, str(fields["objective_id"]))
    if hook == "PreToolUse" and isinstance(payload.get("toolCall"), dict):
        args = payload["toolCall"].get("args")
        if isinstance(args, dict) and args and sess:
            result["command_sig"] = opaque(
                workspace, conv, sess, json.dumps(args, sort_keys=True)
            )
    if payload.get("userTurnId"):
        result["user_turn_id"] = opaque(
            workspace, conv, sess, str(payload["userTurnId"])
        )
    if hook in {"PreToolUse", "PostToolUse"}:
        call = payload.get("toolCall")
        call = call if isinstance(call, dict) else {}
        name = str(call.get("name") or fields.get("tool_name") or "unknown")
        category = (
            "command"
            if name == "run_command"
            else "write"
            if name
            in {
                "write_file",
                "edit_file",
                "write_to_file",
                "replace_file_content",
                "multi_replace_file_content",
            }
            else "read"
            if name in {"read_file", "view_file", "list_dir", "grep_search"}
            else "other"
        )
        result.update(
            tool=name if category != "other" else "other", tool_category=category
        )
        result["tool_name"] = result["tool"]
        if call.get("id") and sess:
            result["tool_call_id"] = opaque(workspace, conv, sess, str(call["id"]))
        approval = str(payload.get("permissionOutcome") or "").lower()
        result["permission_outcome"] = (
            approval if approval in {"approved", "denied", "canceled"} else "unknown"
        )
        if hook == "PostToolUse":
            result["execution_outcome"] = fields.get("execution_outcome", "unknown")
            duration = payload.get("toolDurationMs")
            if (
                type(duration) in (float, int)
                and 0 <= duration < 1e12
                and math.isfinite(duration)
            ):
                result["tool_duration_ms"] = duration
    return result


def session_key(payload: dict) -> str:
    conv = str(payload.get("conversationId") or "").strip()
    session = str(payload.get("sessionId") or "").strip()
    return (
        opaque(conv, session)
        if conv and session and session != conv
        else conv or session
    )


def call_binding(
    workspace: str,
    payload: dict,
    contract: dict,
    *,
    register: bool = False,
    denied: bool = False,
) -> dict:
    """Pin a tool to its originating contract. Never rebind a delayed duplicate."""
    call = payload.get("toolCall")
    session = session_key(payload)
    if not session or not isinstance(call, dict) or not call.get("id"):
        return {}
    from pathlib import Path
    from agy_toolkit.objective_guard import _supervisor_auth_dir
    from agy_toolkit.miner_core import file_lock, atomic_write_text
    import sqlite3
    from contextlib import closing

    key = opaque(session, str(call["id"]))
    signature = opaque(
        key, str(call.get("name")), json.dumps(call.get("args"), sort_keys=True)
    )
    path = Path(_supervisor_auth_dir(workspace)) / "calls" / (key + ".json")
    with file_lock(path):
        if denied:
            atomic_write_text(path, "{}")
            return {}
        if path.exists():
            record = json.loads(path.read_text())
            if record.get("call_signature") != signature:
                if register:
                    atomic_write_text(path, "{}")
                return {}
            if register and record.get("objective_id") != contract["objective_id"]:
                atomic_write_text(path, "{}")
                return {}
            return record
        database = path.parent.parent / "outcome_supervisor.db"
        epoch = revision = 1
        if database.exists():
            with closing(
                sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.2)
            ) as db:
                row = db.execute(
                    "SELECT revision, COALESCE((SELECT MAX(objective_revision) FROM objective_events "
                    "WHERE objective_id=o.objective_id AND event_type='CRITERIA_UPDATED'),1) "
                    "FROM objectives AS o WHERE objective_id=?",
                    (contract["objective_id"],),
                ).fetchone()
                if row:
                    revision, epoch = row
        if not register and (
            epoch > 1
            or contract.get("task_seq", 1) > 1
            or call.get("name") == "run_command"
        ):
            return {}
        record = dict(
            call_signature=signature,
            objective_id=contract["objective_id"],
            objective_revision=revision,
            criteria_epoch=epoch,
        )
        atomic_write_text(path, json.dumps(record))
        return record
