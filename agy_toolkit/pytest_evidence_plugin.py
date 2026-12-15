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
        self.collected: set[str] = set()
        self.results: dict[str, str] = {}
        self.events: list[dict[str, Any]] = []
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
                    lines.update(
                        sub.lineno
                        for sub in ast.walk(node)
                        if isinstance(sub, ast.Assert)
                    )
            for line in lines:
                self.test_assertions.setdefault((relative, line), set()).add(nodeid)

    def start_test(self, nodeid: str) -> None:
        self.current_node = nodeid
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
                    self.events.append({
                        "kind": "RUNTIME_TARGET_EVENT",
                        "node_id": self.current_node,
                        "path": relative,
                        "symbol": symbol,
                    })
            elif event == "line":
                for node_id in self.test_assertions.get((relative, int(frame.f_lineno)), set()):
                    if node_id == self.current_node:
                        self.events.append({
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
