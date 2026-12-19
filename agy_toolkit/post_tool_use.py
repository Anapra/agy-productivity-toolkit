#!/usr/bin/env python3
"""Hardened PostToolUse Hook & Secret-Safe Evidence Capture Store (stdlib-only)."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import sys
import time
import uuid
from pathlib import Path
from typing import Any

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit import config  # noqa: E402
from agy_toolkit.hook_telemetry import emit_hook_event, ms_since  # noqa: E402
from agy_toolkit.miner_core import has_secret_content, resolve_target_workspace  # noqa: E402
from agy_toolkit.objective_guard import (  # noqa: E402
    _WRITE_TOOL_NAMES,
    _extract_command_write_targets,
    _extract_write_tool_paths,
    _is_in_dir,
    _is_secret_path,
    _safe_session_id,
    _supervisor_auth_dir,
)

_EXIT_CODE_RE = re.compile(
    r"(?:Command exited with code|The command exited with code|Exit code:?|exit status)\s+(-?\d+)",
    re.I,
)
_RUNTIME_EVIDENCE_PREFIX = "AGY_RUNTIME_EVIDENCE:"

# Stdlib-only redaction patterns (aligned with agy_eval.redact + miner_core)
_REDACT_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "<REDACTED>"),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "<REDACTED>"),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{12,}\b"), "<REDACTED>"),
    ("openai_style_key", re.compile(r"\bsk-(?:ant-[A-Za-z0-9_-]{12,}|[A-Za-z0-9_-]{16,})"), "<REDACTED>"),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,})"), "<REDACTED>"),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), "<REDACTED>"),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "<REDACTED>"),
    ("apify_or_ogw", re.compile(r"\b(?:ogw_live_|apify_api_)[A-Za-z0-9_-]{8,}"), "<REDACTED>"),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"), "Bearer <REDACTED>"),
    ("url_creds", re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^\s:@/]+:[^\s@/]+@"), r"\1<REDACTED>@"),
    (
        "secret_assignment",
        re.compile(r"(?i)\b([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PWD|CREDENTIALS?|CREDS)[A-Z0-9_]*)\s*[:=]\s*(?!<REDACTED>)(\S+)"),
        r"\1=<REDACTED>",
    ),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "<EMAIL>"),
    ("home_path_posix", re.compile(r"(?:/home|/Users)/[^/\s\"'`:;,)]+"), "<HOME>"),
    ("home_path_windows", re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"'`]+"), "<HOME>"),
]


from agy_toolkit.host_events import session_key


def _scan_leaks(text: str) -> list[str]:
    hits: list[str] = []
    if not text:
        return hits
    for name, pat, _ in _REDACT_PATTERNS:
        if pat.search(text):
            hits.append(name)
    if has_secret_content(text):
        hits.append("secret_content_pattern")
    return hits


def _sanitize_text_strict(
    raw: str,
    *,
    max_len: int = 240,
    field_name: str = "text",
    redacted_fields: list[str] | None = None,
    private_dir: str | None = None,
    preserve_tail: bool = False,
) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    out = text
    priv = os.path.realpath(os.path.expanduser(private_dir)) if private_dir else os.path.realpath(config.get_private_dir())
    if priv and priv != "/" and priv in out:
        out = out.replace(priv, "[PRIVATE_WORKSPACE_PATH]")
    if private_dir and str(private_dir) != "/" and str(private_dir) in out:
        out = out.replace(str(private_dir), "[PRIVATE_WORKSPACE_PATH]")
    for _, pat, repl in _REDACT_PATTERNS:
        out = pat.sub(repl, out)
    if out != text and redacted_fields is not None and field_name not in redacted_fields:
        redacted_fields.append(field_name)
    # Fail closed: if sensitive patterns cannot be safely scrubbed, omit the unsafe text entirely
    if _scan_leaks(out):
        if redacted_fields is not None and field_name not in redacted_fields:
            redacted_fields.append(field_name)
        return ""
    compact = re.sub(r"\s+", " ", out).strip()
    if len(compact) <= max_len:
        return compact
    if preserve_tail and max_len >= 80:
        head_len = max(20, (max_len - 5) // 2 - 20)
        tail_len = max(40, max_len - head_len - 5)
        return f"{compact[:head_len]} ... {compact[-tail_len:]}"
    return compact[:max_len]


def _sanitize_path_for_record(
    raw_path: str,
    workspace_dir: str,
    *,
    private_dir: str | None = None,
    redacted_fields: list[str] | None = None,
) -> str:
    """Convert path to workspace-relative normalized form or redacted classification."""
    ws_real = os.path.realpath(workspace_dir)
    priv_real = os.path.realpath(os.path.expanduser(private_dir)) if private_dir else os.path.realpath(config.get_private_dir())
    expanded = os.path.expanduser(str(raw_path or "").strip())
    if not expanded:
        return ""
    cand = expanded if os.path.isabs(expanded) else os.path.join(ws_real, expanded)
    target_real = os.path.realpath(cand)

    if priv_real and _is_in_dir(target_real, priv_real) and not _is_in_dir(ws_real, priv_real):
        if redacted_fields is not None and "changed_paths" not in redacted_fields:
            redacted_fields.append("changed_paths")
        return "[PRIVATE_WORKSPACE_PATH]"

    if _is_secret_path(target_real):
        if redacted_fields is not None and "changed_paths" not in redacted_fields:
            redacted_fields.append("changed_paths")
        return "[SECRET_PATH]"

    if _is_in_dir(target_real, ws_real):
        rel = os.path.relpath(target_real, ws_real)
        return "." if rel == "." else rel.replace(os.sep, "/")

    redacted_abs = _sanitize_text_strict(
        target_real, max_len=200, field_name="changed_paths", redacted_fields=redacted_fields
    )
    if not redacted_abs:
        return "[REDACTED_OUTSIDE_PATH]"
    return f"outside_workspace:{redacted_abs}"


def _parse_command_exit_code(payload: dict[str, Any], result_str: str, err_str: str) -> int | None:
    codes = set()
    for source in (payload, payload.get("toolCall"), payload.get("result")):
        if isinstance(source, dict):
            for key in ("exitCode", "exit_code"):
                if type(source.get(key)) is int:
                    codes.add(source[key])
    for text in (result_str, err_str):
        codes.update(int(match) for match in _EXIT_CODE_RE.findall(text or ""))
    return codes.pop() if len(codes) == 1 else None


def _extract_runtime_evidence(
    result: str,
    command: str,
    *,
    tool_call_id: str,
    session_id: str,
    workspace_dir: str,
    exit_code: int | None,
) -> dict[str, Any] | None:
    if not tool_call_id or not session_id or exit_code is None:
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if "agy_toolkit.pytest_evidence_plugin" not in argv:
        return None
    if not any(arg == "--agy-evidence-target" or arg.startswith("--agy-evidence-target=") for arg in argv):
        return None
    if not any(Path(arg).name in {"pytest", "py.test"} for arg in argv) and not any(
        argv[index:index + 2] == ["-m", "pytest"] for index in range(len(argv))
    ):
        return None

    marker_lines = [
        line[len(_RUNTIME_EVIDENCE_PREFIX):]
        for line in (result or "").splitlines()
        if line.startswith(_RUNTIME_EVIDENCE_PREFIX)
    ]
    if len(marker_lines) != 1 or len(marker_lines[0]) > 48_000:
        return None
    try:
        report = json.loads(marker_lines[0])
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(report, dict) or report.get("schema_version") != 1:
        return None
    if report.get("source") != "agy_pytest_plugin" or report.get("instrumentation_status") != "COMPLETE":
        return None
    try:
        invocation_id = str(uuid.UUID(str(report.get("invocation_id") or "")))
    except (TypeError, ValueError, AttributeError):
        return None
    workspace_fingerprint = hashlib.sha256(
        os.path.realpath(workspace_dir).encode("utf-8")
    ).hexdigest()
    if report.get("workspace_fingerprint") != workspace_fingerprint:
        return None
    if report.get("process_exit_status") != exit_code:
        return None

    collected = report.get("collected_test_ids")
    results = report.get("test_results")
    targets = report.get("targets")
    events = report.get("events")
    if (
        not isinstance(collected, list)
        or not collected
        or any(not isinstance(node, str) or not node for node in collected)
        or len(collected) != len(set(collected))
        or not isinstance(results, dict)
        or set(results) != set(collected)
        or any(status not in {"PASSED", "FAILED", "SKIPPED"} for status in results.values())
        or not isinstance(targets, list)
        or not targets
        or not isinstance(events, list)
        or len(events) > 4000
    ):
        return None
    target_pairs: set[tuple[str, str]] = set()
    for target in targets:
        if not isinstance(target, dict):
            return None
        path, symbol = target.get("path"), target.get("symbol")
        if not isinstance(path, str) or not path or path.startswith(("/", "../")):
            return None
        if not isinstance(symbol, str) or not symbol:
            return None
        target_pairs.add((path, symbol))
    validated_events: list[dict[str, Any]] = []
    for event in events:
        if not isinstance(event, dict):
            return None
        kind, node_id, path = event.get("kind"), event.get("node_id"), event.get("path")
        if kind not in {
            "RUNTIME_TARGET_EVENT",
            "TARGET_EXCEPTION_EVENT",
            "ASSERTION_EVENT",
            "OBSERVATION_EVENT",
        } or node_id not in results:
            return None
        if not isinstance(path, str) or not path or path.startswith(("/", "../")):
            return None
        sequence = event.get("sequence")
        if sequence is not None and (
            isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1
        ):
            return None
        if kind in {"RUNTIME_TARGET_EVENT", "TARGET_EXCEPTION_EVENT"}:
            symbol = event.get("symbol")
            if not isinstance(symbol, str) or (path, symbol) not in target_pairs:
                return None
            validated = {
                "kind": kind, "node_id": node_id, "path": path, "symbol": symbol,
            }
            callsite_path = event.get("callsite_path")
            callsite_line = event.get("callsite_line")
            argument_identities = event.get("argument_identities")
            if (
                kind == "TARGET_EXCEPTION_EVENT"
                or callsite_path is not None
                or callsite_line is not None
                or argument_identities is not None
            ):
                if (
                    not isinstance(callsite_path, str)
                    or not callsite_path
                    or callsite_path.startswith(("/", "../"))
                    or isinstance(callsite_line, bool)
                    or not isinstance(callsite_line, int)
                    or callsite_line < 1
                    or kind == "RUNTIME_TARGET_EVENT"
                    and not isinstance(argument_identities, dict)
                    or isinstance(argument_identities, dict)
                    and any(
                        not isinstance(name, str)
                        or not name
                        or isinstance(identity, bool)
                        or not isinstance(identity, int)
                        or identity < 1
                        for name, identity in argument_identities.items()
                    )
                ):
                    return None
                validated.update({
                    "callsite_path": callsite_path,
                    "callsite_line": callsite_line,
                })
                if kind == "RUNTIME_TARGET_EVENT":
                    if not isinstance(argument_identities, dict) or any(
                        not isinstance(name, str)
                        or not name
                        or isinstance(identity, bool)
                        or not isinstance(identity, int)
                        or identity < 1
                        for name, identity in argument_identities.items()
                    ):
                        return None
                    validated["argument_identities"] = dict(argument_identities)
            if kind == "TARGET_EXCEPTION_EVENT":
                exception_type = event.get("exception_type")
                if not isinstance(exception_type, str) or not re.fullmatch(
                    r"[A-Za-z_][A-Za-z0-9_]*", exception_type
                ):
                    return None
                validated["exception_type"] = exception_type
            if sequence is not None:
                validated["sequence"] = sequence
            validated_events.append(validated)
        elif kind == "ASSERTION_EVENT":
            line_number = event.get("line")
            if isinstance(line_number, bool) or not isinstance(line_number, int) or line_number < 1:
                return None
            validated = {
                "kind": kind, "node_id": node_id, "path": path, "line": line_number,
            }
            if sequence is not None:
                validated["sequence"] = sequence
            validated_events.append(validated)
        else:
            line_number = event.get("line")
            variable, object_name, attribute = (
                event.get("variable"),
                event.get("object_name"),
                event.get("attribute"),
            )
            object_identity = event.get("object_identity")
            supported = event.get("observation_supported")
            value_fingerprint = event.get("value_fingerprint")
            if (
                isinstance(line_number, bool)
                or not isinstance(line_number, int)
                or line_number < 1
                or not all(isinstance(value, str) and value for value in (variable, object_name, attribute))
                or isinstance(object_identity, bool)
                or not isinstance(object_identity, int)
                or object_identity < 1
                or not isinstance(supported, bool)
                or not isinstance(sequence, int)
                or isinstance(sequence, bool)
                or sequence < 1
                or (supported and (
                    not isinstance(value_fingerprint, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", value_fingerprint)
                ))
                or (not supported and value_fingerprint not in ("", None))
            ):
                return None
            validated_events.append({
                "kind": kind,
                "node_id": node_id,
                "path": path,
                "line": line_number,
                "variable": variable,
                "object_name": object_name,
                "attribute": attribute,
                "object_identity": object_identity,
                "value_fingerprint": value_fingerprint or "",
                "observation_supported": supported,
                "sequence": sequence,
            })

    for fingerprints in (report.get("implementation_fingerprints"), report.get("test_fingerprints")):
        if not isinstance(fingerprints, dict) or not fingerprints:
            return None
        if any(
            not isinstance(path, str)
            or not isinstance(value, str)
            or not re.fullmatch(r"[a-f0-9]{64}", value)
            for path, value in fingerprints.items()
        ):
            return None

    return {
        "schema_version": 1,
        "provenance": "TEST_RUNNER_EVENT",
        "invocation_id": invocation_id,
        "source_event_id": f"post_tool:{tool_call_id}",
        "host_tool_call_id": tool_call_id,
        "session_id": session_id,
        "workspace_fingerprint": workspace_fingerprint,
        "implementation_fingerprints": report["implementation_fingerprints"],
        "test_fingerprints": report["test_fingerprints"],
        "targets": [
            {"path": path, "symbol": symbol}
            for path, symbol in sorted(target_pairs)
        ],
        "collected_test_ids": list(collected),
        "test_results": dict(results),
        "events": validated_events,
        "process_exit_status": exit_code,
        "host_observed_at": time.time(),
        "observation_completeness": "COMPLETE",
        "trust_boundary": "host_dispatched_post_tool_same_user_process",
    }


def post_tool_events_path(workspace_dir: str, session_id: str) -> Path:
    auth_dir = Path(_supervisor_auth_dir(workspace_dir))
    safe_sess = _safe_session_id(session_id) or "default"
    return auth_dir / f"post_tool_events_{safe_sess}.jsonl"


def build_post_tool_record(
    payload: dict[str, Any],
    workspace_dir: str,
    *,
    private_dir: str | None = None,
) -> dict[str, Any]:
    """Build a bounded, secret-redacted PostToolUse evidence record with exact outcome classification."""
    tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tc.get("name") or "")
    tool_id = str(tc.get("id") or "")
    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    err_str = str(payload.get("error") or "").strip()
    result_str = str(payload.get("result") or "").strip()

    redacted_fields: list[str] = []
    raw_changed_paths: list[str] = []
    if tool_name in _WRITE_TOOL_NAMES:
        raw_changed_paths = _extract_write_tool_paths(args) or []
    elif tool_name == "run_command":
        raw_changed_paths = _extract_command_write_targets(str(args.get("CommandLine") or ""))

    sanitized_paths: list[str] = []
    for rp in raw_changed_paths:
        sp = _sanitize_path_for_record(rp, workspace_dir, private_dir=private_dir, redacted_fields=redacted_fields)
        if sp and sp not in sanitized_paths:
            sanitized_paths.append(sp)

    cmd_exit_code = _parse_command_exit_code(payload, result_str, err_str) if tool_name == "run_command" else None
    tool_status = "error" if err_str else "ok"

    from agy_toolkit.host_events import terminal
    outcome = terminal(payload, cmd_exit_code)
    if tool_name == "run_command" and cmd_exit_code is None and outcome == "succeeded":
        outcome = "unknown"
    if outcome != "succeeded" and cmd_exit_code == 0:
        cmd_exit_code = None

    cmd_summary = (
        _sanitize_text_strict(
            str(args.get("CommandLine") or ""),
            max_len=240,
            field_name="command_summary",
            redacted_fields=redacted_fields,
            private_dir=private_dir,
        )
        if tool_name == "run_command"
        else ""
    )
    safe_error = _sanitize_text_strict(
        err_str,
        max_len=240,
        field_name="error",
        redacted_fields=redacted_fields,
        private_dir=private_dir,
        preserve_tail=True,
    )
    safe_result = _sanitize_text_strict(
        result_str,
        max_len=360,
        field_name="result_summary",
        redacted_fields=redacted_fields,
        private_dir=private_dir,
        preserve_tail=True,
    )
    safe_arg_keys = sorted(str(k)[:48] for k in args.keys())[:20] if isinstance(args, dict) else []

    record: dict[str, Any] = {
        "schema_version": 2,
        "source": "post_tool_use",
        "session_id": session_key(payload),
        "tool_call_id": tool_id,
        "tool_name": tool_name,
        "step_idx": payload.get("stepIdx"),
        "ts": time.time(),
        "tool_status": tool_status,
        "command_exit_code": cmd_exit_code,
        "outcome": outcome,
        "error": safe_error,
        "result_summary": safe_result,
        "changed_paths": sanitized_paths,
        "arg_keys": safe_arg_keys,
        "redacted_fields": redacted_fields,
    }
    if record["session_id"]:
        from agy_toolkit.objective_guard import resolve_or_create_session_contract
        contract, _, _ = resolve_or_create_session_contract(payload, workspace_dir, create=False)
        if contract and contract.get("objective_id"):
            from agy_toolkit.host_events import call_binding
            record.update(call_binding(workspace_dir, payload, contract))
    if tool_name == "run_command":
        record["command_summary"] = cmd_summary
        runtime_evidence = _extract_runtime_evidence(
            result_str,
            str(args.get("CommandLine") or ""),
            tool_call_id=tool_id,
            session_id=session_key(payload),
            workspace_dir=workspace_dir,
            exit_code=cmd_exit_code,
        )
        if runtime_evidence is not None and outcome in {"succeeded","failed"}:
            record["runtime_evidence"] = runtime_evidence
        elif _RUNTIME_EVIDENCE_PREFIX in result_str:
            record["runtime_evidence_status"] = "INCOMPLETE_OR_UNCORRELATED"

    # Final leak check across entire record before persistence
    for text_field in ("command_summary", "error", "result_summary"):
        if record.get(text_field) and _scan_leaks(str(record[text_field])):
            record[text_field] = ""
            if text_field not in record["redacted_fields"]:
                record["redacted_fields"].append(text_field)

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
            if record.get("tool_call_id"):
                for previous in load_post_tool_records(workspace_dir,session_id):
                    if (previous.get("tool_call_id")==record["tool_call_id"] and
                            {k:v for k,v in previous.items() if k!="ts"} == {k:v for k,v in record.items() if k!="ts"}):
                        return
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
                out.append(rec if isinstance(rec, dict) else {})
            except json.JSONDecodeError:
                out.append({})
    except OSError:
        return [{}]
    return out


def main() -> None:
    if os.environ.get("AGY_DISABLE_HOOKS") == "1":
        print(json.dumps({}))
        return
    payload = {}
    contract = None
    rec = {}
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
        sess_id = session_key(payload)
        rec = build_post_tool_record(payload, ws)
        tool_name = rec.get("tool_name", "")
        if sess_id and not _is_in_dir(ws,config.get_private_dir()):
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
                "_host_payload": payload,
                **({"objective_id": contract["objective_id"]} if contract and contract.get("objective_id") else {}),
                **{key: rec[key] for key in ("objective_id", "objective_revision") if key in rec},
                "execution_outcome": rec.get("outcome", "unknown"),
                "duration_ms": ms_since(t0),
                "ok": ok,
                "error": err,
                "tool_name": tool_name,
            },
        )


if __name__ == "__main__":
    main()
