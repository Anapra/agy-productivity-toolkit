#!/usr/bin/env python3
"""Lightweight PostToolUse Hook & Evidence Capture Store (stdlib-only)."""
from __future__ import annotations

import fcntl
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit.hook_telemetry import emit_hook_event, ms_since  # noqa: E402
from agy_toolkit.miner_core import resolve_target_workspace  # noqa: E402
from agy_toolkit.objective_guard import (  # noqa: E402
    _WRITE_TOOL_NAMES,
    _extract_command_write_targets,
    _extract_write_tool_paths,
    _safe_session_id,
    _supervisor_auth_dir,
)


def post_tool_events_path(workspace_dir: str, session_id: str) -> Path:
    auth_dir = Path(_supervisor_auth_dir(workspace_dir))
    safe_sess = _safe_session_id(session_id) or "default"
    return auth_dir / f"post_tool_events_{safe_sess}.jsonl"


def build_post_tool_record(payload: dict[str, Any], workspace_dir: str) -> dict[str, Any]:
    """Build a bounded, secret-safe PostToolUse evidence record from host hook payload."""
    tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tc.get("name") or "")
    tool_id = str(tc.get("id") or "")
    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    err_str = str(payload.get("error") or "").strip()
    result_str = str(payload.get("result") or "").strip()

    changed_paths: list[str] = []
    if tool_name in _WRITE_TOOL_NAMES:
        raw_paths = _extract_write_tool_paths(args) or []
        for rp in raw_paths:
            p = os.path.expanduser(rp)
            if not os.path.isabs(p):
                p = os.path.join(os.path.realpath(workspace_dir), p)
            changed_paths.append(os.path.realpath(p))
    elif tool_name == "run_command":
        cmd = str(args.get("CommandLine") or "")
        for rp in _extract_command_write_targets(cmd):
            p = os.path.expanduser(rp)
            if not os.path.isabs(p):
                p = os.path.join(os.path.realpath(workspace_dir), p)
            changed_paths.append(os.path.realpath(p))

    record: dict[str, Any] = {
        "source": "post_tool_use",
        "trusted_host_verified": True,
        "session_id": str(payload.get("conversationId") or payload.get("sessionId") or ""),
        "tool_call_id": tool_id,
        "tool_name": tool_name,
        "step_idx": payload.get("stepIdx"),
        "ts": time.time(),
        "outcome": "failed" if err_str else "succeeded",
        "error": err_str[:300] if err_str else "",
        "result_summary": result_str[:300] if result_str else "",
        "changed_paths": changed_paths,
    }
    if tool_name == "run_command":
        record["command"] = str(args.get("CommandLine") or "")[:300]
    return record


def append_post_tool_record(workspace_dir: str, session_id: str, record: dict[str, Any]) -> None:
    path = post_tool_events_path(workspace_dir, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    lock_path = path.with_suffix(".lock")
    with lock_path.open("a+", encoding="utf-8") as lfh:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


def load_post_tool_records(workspace_dir: str, session_id: str) -> list[dict[str, Any]]:
    path = post_tool_events_path(workspace_dir, session_id)
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
                if isinstance(rec, dict):
                    out.append(rec)
            except json.JSONDecodeError:
                continue
    except OSError:
        return []
    return out


def main() -> None:
    if os.environ.get("AGY_DISABLE_HOOKS") == "1":
        print(json.dumps({}))
        return
    t0 = time.perf_counter_ns()
    ws = os.getcwd()
    tool_name = ""
    ok = True
    err = None
    try:
        if sys.stdin.isatty():
            print(json.dumps({}))
            return
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        ws = resolve_target_workspace(payload)
        sess_id = str(payload.get("conversationId") or payload.get("sessionId") or "").strip()
        rec = build_post_tool_record(payload, ws)
        tool_name = rec.get("tool_name", "")
        if sess_id:
            append_post_tool_record(ws, sess_id, rec)
        print(json.dumps({}))
    except Exception as exc:
        ok = False
        err = exc
        print(json.dumps({}))
    finally:
        emit_hook_event(
            "PostToolUse",
            {
                "workspace": ws,
                "duration_ms": ms_since(t0),
                "ok": ok,
                "error": err,
                "tool_name": tool_name,
            },
        )


if __name__ == "__main__":
    main()
