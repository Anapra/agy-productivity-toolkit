"""Versioned telemetry schema validation. Stdlib only; fails closed on any invalid record.

Three record kinds are understood:
  hook            SessionStart / PreToolUse / PostToolUse / Stop events as emitted by emit_hook_event()
  supervisor      objective-supervisor state transitions
  rule_promotion  env-memory rule staging / human promotion log
Unknown extra keys are tolerated (forward compatibility) but known keys are type-checked.
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable

from . import SCHEMA_VERSION  # noqa: F401  (re-exported for callers)

KINDS = ("hook", "supervisor", "rule_promotion")
HOOKS = ("SessionStart", "PreToolUse", "PostToolUse", "Stop")
PRE_DECISIONS = ("allow", "ask", "deny", "force_ask")  # force_ask: seen in real telemetry; treated as non-allow
STOP_DECISIONS = ("stop", "continue")
SUPERVISOR_STATES = ("Continue", "Redirect", "Escalate", "Pause", "Completed")
SUPERVISOR_VERBS = ("continue", "stop")
PROMOTION_ACTIONS = ("stage", "promote", "reject")
ACCESS_MODES = ("read", "write")

MAX_TRACE_BYTES = 64 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024


class SchemaError(ValueError):
    """Raised for any record or file that does not satisfy the schema."""

    def __init__(self, message: str, line: int | None = None):
        self.line = line
        super().__init__(f"line {line}: {message}" if line is not None else message)


@dataclass(frozen=True, eq=False)
class TraceRecord:
    kind: str
    ts: float
    data: dict

    @property
    def hook(self):
        return self.data.get("hook")

    @property
    def session(self) -> str:
        return self.data.get("session") or "_default"

    def get(self, key, default=None):
        return self.data.get(key, default)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def parse_ts(value) -> float:
    if isinstance(value, bool):
        raise SchemaError("ts must be an ISO-8601 string or epoch seconds")
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value < 0:
            raise SchemaError("ts must be a finite, non-negative number")
        return float(value)
    if isinstance(value, str):
        s = value.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            raise SchemaError(f"ts is not ISO-8601: {value!r}") from None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    raise SchemaError("ts must be an ISO-8601 string or epoch seconds")


def _need(d: dict, key: str):
    if key not in d:
        raise SchemaError(f"missing required field {key!r}")
    return d[key]


def _opt_str(d: dict, key: str, allowed=None, allow_none=False):
    if key not in d:
        return
    v = d[key]
    if v is None and allow_none:
        return
    if not isinstance(v, str):
        raise SchemaError(f"{key!r} must be a string")
    if allowed is not None and v not in allowed:
        raise SchemaError(f"{key!r} must be one of {list(allowed)}, got {v!r}")


def _opt_nonneg_int(d: dict, key: str):
    if key in d and (not _is_int(d[key]) or d[key] < 0):
        raise SchemaError(f"{key!r} must be a non-negative integer")


def _validate_hook(d: dict) -> None:
    hook = _need(d, "hook")
    if hook not in HOOKS:
        raise SchemaError(f"'hook' must be one of {list(HOOKS)}, got {hook!r}")
    dur = _need(d, "duration_ms")
    if not _is_num(dur) or dur < 0:
        raise SchemaError("'duration_ms' must be a finite, non-negative number")
    if "ok" in d and not isinstance(d["ok"], bool):
        raise SchemaError("'ok' must be a boolean")
    _opt_str(d, "error", allow_none=True)
    if "decision" in d:
        if hook == "PreToolUse":
            _opt_str(d, "decision", PRE_DECISIONS)
        elif hook == "PostToolUse":
            raise SchemaError("Policy decisions do not describe execution")
        elif hook == "Stop":
            _opt_str(d, "decision", STOP_DECISIONS)
        else:
            _opt_str(d, "decision")
    if "schema_version" in d and (not _is_int(d["schema_version"]) or d["schema_version"] not in (1,2)):
        raise SchemaError("Unsupported hook schema")
    if d.get("schema_version") == 2:
        for key in ("host","workspace"):
            if not isinstance(_need(d,key), str) or not d[key]:
                raise SchemaError("Missing hook identity")
    for key in ("host","workspace","conversation","tool_call_id","tool_category","objective_id","tool_name","user_turn_id"):
        _opt_str(d,key)
    for key in ("user_turns","corrections"):
        if d.get(key) is not None:
            _opt_nonneg_int(d,key)
    _opt_nonneg_int(d, "objective_revision")
    _opt_str(d,"permission_outcome",("approved","denied","canceled","unknown"))
    _opt_str(d,"execution_outcome",("succeeded","failed","denied","canceled","timed_out","unknown"))
    if "tool_duration_ms" in d and (not _is_num(d["tool_duration_ms"]) or d["tool_duration_ms"] < 0):
        raise SchemaError("Invalid execution latency")
    _opt_str(d, "tool")
    _opt_str(d, "command_sig")
    _opt_str(d, "access", ACCESS_MODES)
    if "targets" in d:
        t = d["targets"]
        if not isinstance(t, list) or not all(isinstance(x, str) and x for x in t):
            raise SchemaError("'targets' must be a list of non-empty strings")
    _opt_nonneg_int(d, "tokens")
    for key in ("transcript_lines_read", "new_steps_delta", "candidates_staged"):
        _opt_nonneg_int(d, key)


def _validate_supervisor(d: dict) -> None:
    for key in ("session", "objective_id"):
        v = _need(d, key)
        if not isinstance(v, str) or not v:
            raise SchemaError(f"{key!r} must be a non-empty string")
    to = _need(d, "to")
    if to not in SUPERVISOR_STATES:
        raise SchemaError(f"'to' must be one of {list(SUPERVISOR_STATES)}, got {to!r}")
    if d.get("from") is not None and d["from"] not in SUPERVISOR_STATES:
        raise SchemaError(f"'from' must be null or one of {list(SUPERVISOR_STATES)}")
    for key in ("redirects", "max_redirects"):
        v = _need(d, key)
        if not _is_int(v) or v < 0:
            raise SchemaError(f"{key!r} must be a non-negative integer")
    emitted = _need(d, "emitted")
    if emitted not in SUPERVISOR_VERBS:
        raise SchemaError(f"'emitted' must be one of {list(SUPERVISOR_VERBS)}")
    _opt_str(d, "guidance_hash", allow_none=True)


def _validate_promotion(d: dict) -> None:
    action = _need(d, "action")
    if action not in PROMOTION_ACTIONS:
        raise SchemaError(f"'action' must be one of {list(PROMOTION_ACTIONS)}")
    rid = _need(d, "rule_id")
    if not isinstance(rid, str) or not rid:
        raise SchemaError("'rule_id' must be a non-empty string")
    if not isinstance(_need(d, "human_approved"), bool):
        raise SchemaError("'human_approved' must be a boolean")


def validate_record(obj) -> TraceRecord:
    if not isinstance(obj, dict):
        raise SchemaError("record must be a JSON object")
    kind = obj.get("kind", "hook")
    if kind not in KINDS:
        raise SchemaError(f"'kind' must be one of {list(KINDS)}, got {kind!r}")
    ts = parse_ts(_need(obj, "ts"))
    if "session" in obj and (not isinstance(obj["session"], str) or not obj["session"]):
        raise SchemaError("'session' must be a non-empty string")
    _opt_str(obj, "workspace", allow_none=True)
    {"hook": _validate_hook, "supervisor": _validate_supervisor,
     "rule_promotion": _validate_promotion}[kind](obj)
    if kind == "hook" and obj.get("tool_name") and not obj.get("tool"):
        obj = dict(obj, tool=obj["tool_name"])
    return TraceRecord(kind=kind, ts=ts, data=dict(obj))


def parse_lines(lines: Iterable[str]) -> list[TraceRecord]:
    records: list[TraceRecord] = []
    for n, line in enumerate(lines, 1):
        s = line.strip()
        if not s:
            continue
        if len(s.encode("utf-8", "replace")) > MAX_LINE_BYTES:
            raise SchemaError("line exceeds 1 MiB", n)
        try:
            obj = json.loads(s)
        except json.JSONDecodeError as exc:
            raise SchemaError(f"invalid JSON: {exc.msg}", n) from None
        try:
            records.append(validate_record(obj))
        except SchemaError as exc:
            raise SchemaError(str(exc), n) from None
    return records


def load_trace(path: str, max_bytes: int = MAX_TRACE_BYTES) -> list[TraceRecord]:
    """Strict loader: any problem (missing file, oversize, bad line) raises SchemaError."""
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        raise SchemaError(f"cannot read trace {path!r}: {exc.strerror or exc}") from None
    if size > max_bytes:
        raise SchemaError(f"trace {path!r} is {size} bytes, over the {max_bytes}-byte limit")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return parse_lines(fh)
    except UnicodeDecodeError as exc:
        raise SchemaError(f"trace {path!r} is not valid UTF-8: {exc.reason}") from None
    except OSError as exc:
        raise SchemaError(f"cannot read trace {path!r}: {exc.strerror or exc}") from None


def load_trace_lenient(path: str) -> tuple[list[TraceRecord], list[str]]:
    """Diagnostic loader: returns valid records plus a list of per-line error strings."""
    records: list[TraceRecord] = []
    errors: list[str] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for n, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    records.extend(parse_lines([line]))
                except SchemaError as exc:
                    errors.append(f"line {n}: {exc}")
    except OSError as exc:
        errors.append(f"cannot read trace {path!r}: {exc.strerror or exc}")
    return records, errors
