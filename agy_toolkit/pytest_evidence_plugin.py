"""Opt-in pytest instrumentation for the original test invocation."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any


_REPORT_PREFIX = "AGY_RUNTIME_EVIDENCE:"
_REPORT_LIMIT = 48_000
_ACTIVE_RECORDER: _RuntimeRecorder | None = None


def _hash_scalar(value: Any) -> str:
    if type(value) not in (str, int, float, bool, type(None)):
        return ""
    try:
        encoded = json.dumps(
            [type(value).__name__, value],
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def pytest_addoption(parser: Any) -> None:
    group = parser.getgroup("agy-evidence")
    group.addoption(
        "--agy-evidence-target",
        action="append",
        default=[],
        metavar="PATH::SYMBOL",
        help="Target implementation entry to observe (repeatable; opt-in only).",
    )


class _RuntimeRecorder:
    def __init__(self, config: Any):
        self.config = config
        self.workspace = Path.cwd().resolve()
        self.run_id = str(uuid.uuid4())
        self.targets: set[tuple[str, str]] = set()
        self.test_assertions: dict[tuple[str, int], set[str]] = {}
        self.observation_specs: dict[tuple[str, int], list[dict[str, str]]] = {}
        self.call_arg_names: dict[tuple[str, int], set[str]] = {}
        self.collected: set[str] = set()
        self.results: dict[str, str] = {}
        self.events: list[dict[str, Any]] = []
        self.last_lines: dict[int, int] = {}
        self.event_sequence = 0
        self.current_node = ""
        self.previous_trace = None
        self.trace_available = True
        self.trace_error = ""
        self.instrumentation_status = "INCOMPLETE"
        self.exit_status: int | None = None
        self.impl_hashes: dict[str, str] = {}
        self.test_hashes: dict[str, str] = {}

        for raw in config.getoption("--agy-evidence-target"):
            path_part, separator, symbol_part = str(raw).partition("::")
            if not separator or not path_part.strip() or not symbol_part.strip():
                self.trace_error = "invalid_target_specification"
                continue
            target_path = (self.workspace / path_part).resolve()
            if not target_path.is_file() or not target_path.is_relative_to(self.workspace):
                self.trace_error = "target_outside_workspace_or_missing"
                continue
            relative = target_path.relative_to(self.workspace).as_posix()
            symbol = symbol_part.rsplit(".", 1)[-1]
            self.targets.add((relative, symbol))
            self.impl_hashes[relative] = _hash_file(target_path)

    def collection_finished(self, session: Any) -> None:
        for item in session.items:
            nodeid = str(item.nodeid)
            self.collected.add(nodeid)
            path = Path(str(item.path)).resolve()
            if not path.is_relative_to(self.workspace):
                self.trace_error = "test_outside_workspace"
                continue
            relative = path.relative_to(self.workspace).as_posix()
            self.test_hashes[relative] = _hash_file(path)
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            except (OSError, UnicodeDecodeError, SyntaxError):
                self.trace_error = "test_source_unavailable"
                continue
            function_name = str(getattr(item, "originalname", "") or "")
            lines: set[int] = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function_name:
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Assert):
                            lines.add(int(sub.lineno))
                        elif isinstance(sub, (ast.With, ast.AsyncWith)) and any(
                            isinstance(item.context_expr, ast.Call)
                            and (
                                isinstance(item.context_expr.func, ast.Name)
                                and item.context_expr.func.id == "raises"
                                or isinstance(item.context_expr.func, ast.Attribute)
                                and item.context_expr.func.attr == "raises"
                            )
                            for item in sub.items
                        ):
                            lines.add(int(sub.lineno))
                        elif (
                            isinstance(sub, ast.Assign)
                            and len(sub.targets) == 1
                            and isinstance(sub.targets[0], ast.Name)
                            and isinstance(sub.value, ast.Attribute)
                            and isinstance(sub.value.value, ast.Name)
                        ):
                            self.observation_specs.setdefault((relative, int(sub.lineno)), []).append({
                                "variable": sub.targets[0].id,
                                "object_name": sub.value.value.id,
                                "attribute": sub.value.attr,
                            })
                        elif isinstance(sub, ast.Call):
                            names = {
                                arg.id for arg in sub.args if isinstance(arg, ast.Name)
                            } | {
                                kw.value.id for kw in sub.keywords if isinstance(kw.value, ast.Name)
                            }
                            self.call_arg_names.setdefault((relative, int(sub.lineno)), set()).update(names)
            for line in lines:
                self.test_assertions.setdefault((relative, line), set()).add(nodeid)

    def start_test(self, nodeid: str) -> None:
        self.current_node = nodeid
        self.last_lines.clear()
        self.previous_trace = sys.gettrace()
        if self.previous_trace is not None:
            self.trace_available = False
            self.trace_error = "existing_trace_function"
            return
        sys.settrace(self.trace)

    def finish_test(self, nodeid: str) -> None:
        if sys.gettrace() == self.trace:
            sys.settrace(self.previous_trace)
        self.previous_trace = None
        self.current_node = ""
        self.last_lines.clear()

    def _append_event(self, event: dict[str, Any]) -> None:
        self.event_sequence += 1
        event["sequence"] = self.event_sequence
        self.events.append(event)

    def _record_observation(self, frame: Any, relative: str, line: int) -> None:
        for spec in self.observation_specs.get((relative, line), []):
            variable = spec["variable"]
            object_name = spec["object_name"]
            if variable not in frame.f_locals or object_name not in frame.f_locals:
                continue
            observed = frame.f_locals[variable]
            observed_fingerprint = _hash_scalar(observed)
            instance = frame.f_locals[object_name]
            supported = bool(observed_fingerprint)
            try:
                instance_type = type(instance)
                instance_values = object.__getattribute__(instance, "__dict__")
                raw_value = instance_values.get(spec["attribute"]) if isinstance(instance_values, dict) else None
                supported = bool(
                    supported
                    and instance_type.__getattribute__ is object.__getattribute__
                    and instance_type.__setattr__ is object.__setattr__
                    and isinstance(instance_values, dict)
                    and spec["attribute"] in instance_values
                    and _hash_scalar(raw_value) == observed_fingerprint
                )
            except (AttributeError, TypeError):
                supported = False
            self._append_event({
                "kind": "OBSERVATION_EVENT",
                "node_id": self.current_node,
                "path": relative,
                "line": line,
                "variable": variable,
                "object_name": object_name,
                "attribute": spec["attribute"],
                "object_identity": id(instance),
                "value_fingerprint": observed_fingerprint if supported else "",
                "observation_supported": supported,
            })

    def trace(self, frame: Any, event: str, arg: Any) -> Any:
        if not self.current_node:
            return self.trace
        try:
            filename = Path(frame.f_code.co_filename).resolve()
            if not filename.is_relative_to(self.workspace):
                return self.trace
            relative = filename.relative_to(self.workspace).as_posix()
            if event == "call":
                symbol = frame.f_code.co_name
                if (relative, symbol) in self.targets:
                    caller = frame.f_back
                    callsite_path = ""
                    callsite_line = 0
                    argument_identities: dict[str, int] = {}
                    if caller is not None:
                        caller_path = Path(caller.f_code.co_filename).resolve()
                        if caller_path.is_relative_to(self.workspace):
                            callsite_path = caller_path.relative_to(self.workspace).as_posix()
                            callsite_line = int(caller.f_lineno)
                            argument_identities = {
                                name: id(caller.f_locals[name])
                                for name in self.call_arg_names.get((callsite_path, callsite_line), set())
                                if name in caller.f_locals
                            }
                    self._append_event({
                        "kind": "RUNTIME_TARGET_EVENT",
                        "node_id": self.current_node,
                        "path": relative,
                        "symbol": symbol,
                        "callsite_path": callsite_path,
                        "callsite_line": callsite_line,
                        "argument_identities": argument_identities,
                    })
            elif event == "exception" and (relative, frame.f_code.co_name) in self.targets:
                caller = frame.f_back
                if caller is not None and isinstance(arg, tuple) and len(arg) == 3:
                    caller_path = Path(caller.f_code.co_filename).resolve()
                    exception_type = arg[0].__name__ if isinstance(arg[0], type) else ""
                    if caller_path.is_relative_to(self.workspace) and exception_type:
                        self._append_event({
                            "kind": "TARGET_EXCEPTION_EVENT",
                            "node_id": self.current_node,
                            "path": relative,
                            "symbol": frame.f_code.co_name,
                            "exception_type": exception_type,
                            "callsite_path": caller_path.relative_to(self.workspace).as_posix(),
                            "callsite_line": int(caller.f_lineno),
                        })
            elif event == "line":
                frame_id = id(frame)
                previous_line = self.last_lines.get(frame_id)
                if previous_line is not None and relative == self.current_node.split("::", 1)[0].lstrip("./"):
                    self._record_observation(frame, relative, previous_line)
                self.last_lines[frame_id] = int(frame.f_lineno)
                for node_id in self.test_assertions.get((relative, int(frame.f_lineno)), set()):
                    if node_id == self.current_node:
                        self._append_event({
                            "kind": "ASSERTION_EVENT",
                            "node_id": node_id,
                            "path": relative,
                            "line": int(frame.f_lineno),
                        })
            if len(self.events) > 4000:
                self.trace_available = False
                self.trace_error = "event_limit_exceeded"
                return None
        except (OSError, RuntimeError, ValueError):
            self.trace_available = False
            self.trace_error = "trace_observation_error"
            return None
        return self.trace

    def log_report(self, report: Any) -> None:
        nodeid = str(report.nodeid)
        if report.when == "call" or (
            report.when == "setup" and report.outcome in ("failed", "skipped")
        ):
            self.results[nodeid] = str(report.outcome).upper()
        elif report.when == "teardown" and report.outcome == "failed":
            self.results[nodeid] = "FAILED"

    def build_report(self, exit_status: int) -> dict[str, Any]:
        self.exit_status = int(exit_status)
        result_ids = set(self.results)
        complete = bool(
            self.targets
            and self.trace_available
            and not self.trace_error
            and self.collected == result_ids
            and len(self.events) <= 4000
        )
        self.instrumentation_status = "COMPLETE" if complete else "INCOMPLETE"
        return {
            "schema_version": 1,
            "source": "agy_pytest_plugin",
            "invocation_id": self.run_id,
            "workspace_fingerprint": _hash_text(str(self.workspace)),
            "implementation_fingerprints": self.impl_hashes,
            "test_fingerprints": self.test_hashes,
            "targets": [
                {"path": path, "symbol": symbol}
                for path, symbol in sorted(self.targets)
            ],
            "collected_test_ids": sorted(self.collected),
            "test_results": self.results,
            "events": self.events,
            "process_exit_status": self.exit_status,
            "instrumentation_status": self.instrumentation_status,
            "instrumentation_error": self.trace_error,
            "trace_scope": "pytest_process_main_thread",
        }


def _hash_file(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _hash_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def pytest_configure(config: Any) -> None:
    global _ACTIVE_RECORDER
    recorder = _RuntimeRecorder(config)
    config._agy_runtime_recorder = recorder
    _ACTIVE_RECORDER = recorder


def pytest_collection_finish(session: Any) -> None:
    session.config._agy_runtime_recorder.collection_finished(session)


def pytest_runtest_logstart(nodeid: str, location: Any) -> None:
    if _ACTIVE_RECORDER is not None:
        _ACTIVE_RECORDER.start_test(nodeid)


def pytest_runtest_logfinish(nodeid: str, location: Any) -> None:
    if _ACTIVE_RECORDER is not None:
        _ACTIVE_RECORDER.finish_test(nodeid)


def pytest_runtest_logreport(report: Any) -> None:
    if _ACTIVE_RECORDER is not None:
        _ACTIVE_RECORDER.log_report(report)


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    global _ACTIVE_RECORDER
    recorder: _RuntimeRecorder = session.config._agy_runtime_recorder
    report = recorder.build_report(exitstatus)
    encoded = json.dumps(report, separators=(",", ":"), sort_keys=True)
    if len(encoded) > _REPORT_LIMIT:
        report["events"] = []
        report["instrumentation_status"] = "INCOMPLETE"
        report["instrumentation_error"] = "report_size_limit_exceeded"
        encoded = json.dumps(report, separators=(",", ":"), sort_keys=True)
    sys.stdout.write(f"\n{_REPORT_PREFIX}{encoded}\n")
    _ACTIVE_RECORDER = None
