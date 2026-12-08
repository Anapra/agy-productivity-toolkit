#!/usr/bin/env python3
"""
Phase 2 Failure-to-Procedure Memory Extractor & Offline Replay CLI (Stdlib-Only).

Observes structured tool failures and verified same-turn / cross-EOF recoveries
purely from transcripts (no PostToolUse hook), strictly bounded to 4 environmental
failure classes (`missing_python_module`, `sandbox_hidden_path`,
`missing_binary_or_cmd`, `permission_or_ro_fs`). Stages lean 5-field
`env_procedure` candidates only after recurrence across >= 2 distinct sessions
with verified recovery, enforcing AGY_PRIVATE_DIR quarantine and secret scrubbing.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shlex
import sqlite3
import sys
import time
from datetime import datetime, timezone
from typing import Any

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if __package__ is None and _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit.miner_core import (  # noqa: E402
    BRAIN_DIR,
    DB_PATH,
    PERSONAL_DIR,
    ROOT_DIR,
    _dedup_key,
    append_deduped_candidates,
    atomic_write_json,
    atomic_write_text,
    compute_procedure_fingerprint,
    file_lock,
    has_secret_content,
    infer_conversation_id,
    parse_workspace_uris,
    transcript_references_private_dir,
    uri_matches_workspace,
)

ALLOWED_FAILURE_CLASSES: tuple[str, ...] = (
    "missing_python_module",
    "sandbox_hidden_path",
    "sandbox_network_isolation",
    "missing_binary_or_cmd",
    "permission_or_ro_fs",
)

MAX_PENDING_PER_CONV = 20
MAX_SAMPLE_STEPS = 10
RECURRENCE_MIN_SESSIONS = 2

TOOL_RESULT_STEP_TYPES = frozenset({
    "GENERIC",
    "RUN_COMMAND",
    "VIEW_FILE",
    "CODE_ACTION",
    "GREP_SEARCH",
    "LIST_DIRECTORY",
    "SEARCH_WEB",
    "READ_URL_CONTENT",
    "ERROR_MESSAGE",
})

_EXIT_CODE_RE = re.compile(r"(?:Command exited with code|The command exited with code)\s+(-?\d+)")
_TASK_ID_RUNNING_RE = re.compile(r"(?:task id:\s*|Task id\s+\")([A-Za-z0-9._:/-]+)")
_SYSTEM_SENDER_RE = re.compile(r"(?:sender=([A-Za-z0-9._:/-]+)|Task id\s+\"([A-Za-z0-9._:/-]+)\")")
_MOD_NOT_FOUND_RE = re.compile(r"(?:ModuleNotFoundError|ImportError):\s+No module named\s+['\"]?([A-Za-z0-9_.\-]+)['\"]?")
_CMD_NOT_FOUND_RE = re.compile(r"(?:^|\n)(?:[^\n:]*:\s*)?([A-Za-z0-9_.\-/]+):\s*(?:command not found|not found)\b", re.IGNORECASE)
_SANDBOX_MARKERS_RE = re.compile(r"(?i)(?:There were sandbox errors|sandbox errors that may or may not be related)")
_CLI_HIDDEN_PATH_RE = re.compile(r"(?:/home/[^/\s'\"]+|~)/\.gemini/antigravity-cli(?:/[^\s:'\"]*)?")
_HOME_PATH_RE = re.compile(r"/home/[^/\s'\"]+/")
_PERM_RO_RE = re.compile(r"(?i)(?:PermissionError|Permission denied|Read-only file system|Errno\s+(?:13|30)\b)")
_TDD_CMD_RE = re.compile(r"(?i)(?:\bunittest\b|\bpytest\b|\bnpm\s+test\b|\bcargo\s+test\b|\bgo\s+test\b|\bjest\b|\bvitest\b|\btox\b|\bnox\b)")
_TDD_OUT_RE = re.compile(r"(?:Ran\s+\d+\s+tests?|FAILED\s*\(|AssertionError|FAIL:\s+)")
_DIAG_CMD_RE = re.compile(r"^\s*(?:grep|rg|which|lsof|fuser|diff)\b")
_RUNTIME_EXC_RE = re.compile(r"\b(?:ValueError|KeyError|TypeError|AttributeError|IndexError|ZeroDivisionError|RuntimeError|NameError|SyntaxError|AssertionError):")
_UNSAFE_RECOVERY_RE = re.compile(r"(?i)(?:dangerouslySkipPermissions|--dangerously-skip-permissions)")
_SENSITIVE_CONFIG_RE = re.compile(r"(?i)(?:^|[/\\'\"\s])(?:settings|hooks)\.json\b")
_FILE_INSPECT_TOOLS = frozenset({"read_file", "view_file", "list_dir"})
_MUTATING_TOOLS = frozenset({"edit_file", "write_file", "write_to_file", "replace_file_content", "multi_replace_file_content"})
_NATIVE_FILE_TOOLS = _FILE_INSPECT_TOOLS | _MUTATING_TOOLS | frozenset({"grep_search", "find_by_name"})
_COMMAND_EXEC_TOOLS = frozenset({"run_command"})
_INLINE_PYTHON_RE = re.compile(r"^\s*(?:\S*/)?python3?(?:\.\d+)?\s+-c\b")
_LOCAL_REPO_MODULES = frozenset({"src", "app", "lib", "pkg", "tests", "scripts"})
_WHICH_PROBE_RE = re.compile(r"^\s*which\b")
_AUTH_FAILURE_RE = re.compile(
    r"(?i)(?:Permission denied\s*\(publickey\)|Authentication failed|Invalid username or (?:password|token)|"
    r"could not read Username|returned error:\s*(?:401|403)\b|publickey|bad credentials)"
)
_REPO_CONFIG_FAILURE_RE = re.compile(
    r"(?i)(?:not a git repository|does not appear to be a git repository|Repository not found|"
    r"No such remote\b|cannot change to ['\"][^'\"]+['\"]:\s*No such file or directory)"
)
_POLICY_EXEC_FAILURE_RE = re.compile(
    r"(?i)(?:denied by policy|Policy denied|explicitly restricted|tool unavailable|\bforce_ask\b|\bdeny_shell_meta\b)"
)
_NET_ISOLATION_RE = re.compile(
    r"(?i)(?:Temporary failure in name resolution|Could not resolve hostname\b|Could not resolve host:|"
    r"Name or service not known|Network is unreachable|No route to host)"
)
_NET_HOST_RE = re.compile(r"(?i)Could not resolve host(?:name)?[:\s]+([A-Za-z0-9._-]+)")
_MUTATING_REMOTE_CMD_RE = re.compile(
    r"(?i)(?:\bgit\s+(?:-\S+\s+\S+\s+)*push\b|\bgh\s+release\s+(?:create|delete|edit|upload)\b|"
    r"\bcurl\b[^\n]*-X\s*(?:POST|PUT|PATCH|DELETE)\b)"
)


def env_memory_state_path(workspace_dir: str) -> str:
    return os.path.join(os.path.realpath(workspace_dir), ".agents", "staging", "env_memory_state.json")


def _empty_state() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "pending_failures": {},
        "signatures": {},
        "processed_steps": {},
        "last_run": "",
    }


def load_env_memory_state(workspace_dir: str) -> dict[str, Any]:
    path = env_memory_state_path(workspace_dir)
    if not os.path.exists(path):
        return _empty_state()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return _empty_state()
        for k, default_val in _empty_state().items():
            data.setdefault(k, default_val if not isinstance(default_val, dict) else {})
        return data
    except Exception:
        return _empty_state()


def save_env_memory_state(workspace_dir: str, state: dict[str, Any]) -> None:
    path = env_memory_state_path(workspace_dir)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic_write_json(path, state)


def _unwrap_arg(val: Any) -> Any:
    if isinstance(val, str):
        s = val.strip()
        if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
            try:
                decoded = json.loads(s)
                return decoded
            except Exception:
                return s[1:-1]
        return s
    return val


def _sanitize_text(text: str, *, max_len: int = 200) -> str:
    raw = re.sub(r"\s+", " ", (text or "").strip())
    if _INLINE_PYTHON_RE.match(raw):
        # Never rewrite `/home/<user>/` to `~/` inside inline Python `-c` code (Python does not expand `~`),
        # and avoid emitting broken truncated `-c` snippets.
        if len(raw) > max_len:
            exe = raw.split()[0]
            return f"{exe} -c <inline-script>"
        return raw
    s = _HOME_PATH_RE.sub("~/", raw)
    if len(s) > max_len:
        s = s[: max_len - 3].rstrip() + "..."
    return s


def _extract_cmd_head(cmd: str) -> tuple[str, list[str]]:
    """Return `(executable_basename, non_flag_tokens)` for a shell command."""
    s = (cmd or "").strip()
    if not s:
        return "", []
    try:
        tokens = shlex.split(s)
    except ValueError:
        tokens = s.split()
    if not tokens:
        return "", []
    exe = os.path.basename(tokens[0].strip("\"'"))
    rest = [t for t in tokens[1:] if t and not t.startswith("-")]
    return exe, rest


def _extract_cmd_paths(cmd: str) -> set[str]:
    """Return normalized path-like tokens from a shell command."""
    s = (cmd or "").strip()
    if not s:
        return set()
    try:
        tokens = shlex.split(s)
    except ValueError:
        tokens = s.split()
    paths: set[str] = set()
    for tok in tokens:
        cleaned = tok.strip("\"'`.,);:]}")
        if "/" in cleaned or cleaned.startswith("~"):
            paths.add(_normalize_cli_target(cleaned))
    return paths


def _extract_invocation_meta(tc: dict[str, Any]) -> dict[str, Any]:
    name = str(tc.get("name") or "")
    raw_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    cmd = str(_unwrap_arg(raw_args.get("CommandLine") or raw_args.get("command") or "") or "").strip()
    bypass_raw = _unwrap_arg(raw_args.get("BypassSandbox"))
    bypass = bypass_raw is True or str(bypass_raw).strip().lower() == "true"
    path_arg = str(
        _unwrap_arg(
            raw_args.get("Path")
            or raw_args.get("path")
            or raw_args.get("TargetFile")
            or raw_args.get("AbsolutePath")
            or raw_args.get("DirectoryPath")
            or ""
        )
        or ""
    ).strip()
    return {
        "tool_name": name,
        "command": cmd,
        "bypass_sandbox": bypass,
        "path": path_arg,
    }


def _parse_exit_code(content: str) -> int | None:
    matches = _EXIT_CODE_RE.findall(content or "")
    if not matches:
        return None
    try:
        return int(matches[-1])
    except Exception:
        return None


def _normalize_cli_target(raw_path: str) -> str:
    norm = _HOME_PATH_RE.sub("~/", (raw_path or "").strip())
    norm = norm.strip("\"'`.,);:]}").rstrip("/")
    if "/.gemini/antigravity-cli" in norm:
        suffix = norm.split("/.gemini/antigravity-cli", 1)[1]
        if suffix in {"", "/installation_id", "/log", "/crashes"}:
            return "~/.gemini/antigravity-cli"
        if suffix.startswith("/telemetry"):
            return "~/.gemini/antigravity-cli/telemetry"
        if suffix.startswith("/brain"):
            return "~/.gemini/antigravity-cli/brain"
        return "~/.gemini/antigravity-cli" + suffix
    return norm or "filesystem"


def _references_private_dir(text: str, private_dir: str | None = None) -> bool:
    """Return True if `text` explicitly references `AGY_PRIVATE_DIR` (absolute or tilde-shortened)."""
    if not text:
        return False
    priv = os.path.realpath(private_dir or PERSONAL_DIR)
    if not priv or priv == "/":
        return False
    candidates = [priv]
    home = os.path.realpath(os.path.expanduser("~"))
    if home and priv.startswith(home + os.sep):
        candidates.append("~/" + os.path.relpath(priv, home).replace(os.sep, "/"))
    base = os.path.basename(priv)
    if base:
        tilde_base = f"~/{base}"
        if tilde_base not in candidates:
            candidates.append(tilde_base)
    for cand in candidates:
        pat = rf"(?:^|[\s'\"`=:,({{]){re.escape(cand)}(?:$|[/\s'\"`),:;}}])"
        if re.search(pat, text):
            return True
    return False


_TOOL_ERR_PREFIX_RE = re.compile(r"^(?:Error:|Permission denied|PermissionError|There were sandbox errors)", re.IGNORECASE)


def _is_step_failed(step_type: str, status: str, exit_code: int | None, content: str) -> bool:
    """Return True if a tool result step failed (non-zero exit, ERROR/INVALID status, or explicit tool Error prefix)."""
    return (
        step_type == "ERROR_MESSAGE"
        or status in {"ERROR", "INVALID"}
        or (exit_code is not None and exit_code != 0)
        or (exit_code is None and bool(_TOOL_ERR_PREFIX_RE.match((content or "").lstrip())))
    )


def classify_command_failure(
    command: str,
    output: str,
    *,
    exit_code: int | None = None,
    bypass_sandbox: bool = False,
) -> str:
    """Classify a failed command into a precise failure taxonomy."""
    text = f"{command or ''}\n{output or ''}"
    if _POLICY_EXEC_FAILURE_RE.search(output or ""):
        return "policy_or_execution_failure"
    if _AUTH_FAILURE_RE.search(output or ""):
        return "authentication_failure"
    if _REPO_CONFIG_FAILURE_RE.search(output or ""):
        return "repo_or_config_failure"
    if not bypass_sandbox and _NET_ISOLATION_RE.search(text):
        return "sandbox_network_isolation"
    if exit_code == 127 or _CMD_NOT_FOUND_RE.search(output or ""):
        return "policy_or_execution_failure"
    return "other"


def _classify_failure(
    inv: dict[str, Any],
    step: dict[str, Any],
    *,
    private_dir: str | None = None,
) -> tuple[dict[str, str] | None, str | None]:
    """
    Classify a tool step failure strictly into one of ALLOWED_FAILURE_CLASSES,
    or return `(None, noise_reason)` for TDD, diagnostic probe, or runtime errors.
    """
    content = str(step.get("content") or "")
    status = str(step.get("status") or "").upper()
    step_type = str(step.get("type") or "")
    tool_name = str(inv.get("tool_name") or "")
    is_native_file_tool = tool_name in _NATIVE_FILE_TOOLS
    # Never parse shell exit codes from returned document contents of native file/search tools.
    exit_code = None if is_native_file_tool else _parse_exit_code(content)
    if not _is_step_failed(step_type, status, exit_code, content):
        return None, None

    cmd = inv.get("command") or ""
    path_arg = inv.get("path") or ""
    if has_secret_content(cmd) or has_secret_content(content):
        return None, "secret_rejected"
    if (
        _references_private_dir(cmd, private_dir)
        or _references_private_dir(path_arg, private_dir)
        or _references_private_dir(content, private_dir)
    ):
        return None, "private_rejected"

    # Explicit non-sandbox taxonomies (check before generic _PERM_RO_RE)
    cmd_tax = classify_command_failure(
        cmd,
        content,
        exit_code=exit_code,
        bypass_sandbox=bool(inv.get("bypass_sandbox")),
    )
    if cmd_tax in {"authentication_failure", "repo_or_config_failure"}:
        return None, cmd_tax
    if _POLICY_EXEC_FAILURE_RE.search(content):
        return None, "policy_or_execution_failure"

    # 1. Sandbox-hidden / read-only CLI home path (check before TDD so sandbox errors still surface)
    if _SANDBOX_MARKERS_RE.search(content) or (
        _CLI_HIDDEN_PATH_RE.search(content) and _PERM_RO_RE.search(content)
    ):
        cli_m = _CLI_HIDDEN_PATH_RE.search(content) or _CLI_HIDDEN_PATH_RE.search(cmd)
        target = _normalize_cli_target(cli_m.group(0)) if cli_m else "~/.gemini/antigravity-cli"
        return {
            "failure_class": "sandbox_hidden_path",
            "trigger_signature": f"sandbox_hidden_path:{target}",
            "target": target,
        }, None

    # 1b. Sandbox network / DNS isolation (command execution in standard sandbox only)
    if not is_native_file_tool and cmd_tax == "sandbox_network_isolation":
        host_m = _NET_HOST_RE.search(content)
        target = host_m.group(1).lower() if host_m else "network"
        return {
            "failure_class": "sandbox_network_isolation",
            "trigger_signature": f"sandbox_network_isolation:{target}",
            "target": target,
        }, None

    # 2. Missing Python module (command execution only)
    mod_m = None if is_native_file_tool else _MOD_NOT_FOUND_RE.search(content)
    if mod_m:
        mod_root = mod_m.group(1).split(".", 1)[0].strip()
        if mod_root:
            if mod_root.lower() in _LOCAL_REPO_MODULES:
                return None, "local_module_import"
            return {
                "failure_class": "missing_python_module",
                "trigger_signature": f"missing_python_module:{mod_root}",
                "target": mod_root,
            }, None

    # 3. Missing CLI binary / command (command execution only)
    cmd_m = None if is_native_file_tool else _CMD_NOT_FOUND_RE.search(content)
    if not is_native_file_tool and (exit_code == 127 or cmd_m):
        raw_bin = cmd_m.group(1) if cmd_m else (cmd.strip().split()[0] if cmd.strip() else "")
        bin_name = os.path.basename(raw_bin.strip("\"'"))
        if bin_name and bin_name not in {"line", "bash", "sh", "zsh"}:
            return {
                "failure_class": "missing_binary_or_cmd",
                "trigger_signature": f"missing_binary_or_cmd:{bin_name}",
                "target": bin_name,
            }, None

    # 4. Expected TDD red-green failure exclusion
    if _TDD_CMD_RE.search(cmd) and _TDD_OUT_RE.search(content):
        return None, "tdd_exit"

    # 5. Expected diagnostic probe exit 1 exclusion (`grep`, `rg`, `which`, `lsof`, `fuser`, `diff`, `|| true`)
    if exit_code == 1 and (_DIAG_CMD_RE.search(cmd) or "|| true" in cmd) and not _PERM_RO_RE.search(content):
        return None, "diagnostic_probe"

    # 6. Generic permission / read-only filesystem outside sandbox CLI paths
    if _PERM_RO_RE.search(content):
        raw_target = inv.get("path") or ""
        if not raw_target:
            pm = re.search(r"(?:Permission denied|Read-only file system|Errno\s+(?:13|30))[:\s]+['\"]?((?:/|~/)[^\s'\"),:;]+)", content, re.IGNORECASE)
            raw_target = pm.group(1) if pm else ""
        if not raw_target and cmd:
            for tok in reversed(cmd.strip().split()):
                cleaned_tok = tok.strip("\"'`.,);:]}")
                if "/" in cleaned_tok or cleaned_tok.startswith("~"):
                    raw_target = cleaned_tok
                    break
        target = _normalize_cli_target(raw_target)
        if len(target) > 60:
            target = os.path.basename(target) or "filesystem"
        if not target or target in {"\"", "'", "quit"}:
            target = "filesystem"
        return {
            "failure_class": "permission_or_ro_fs",
            "trigger_signature": f"permission_or_ro_fs:{target}",
            "target": target,
        }, None

    # 7. Ordinary runtime exception / syntax error / non-environmental exit
    if _RUNTIME_EXC_RE.search(content) or exit_code is not None:
        return None, "runtime_exception"

    return None, "other"


def _matches_recovery(
    pending_fail: dict[str, Any],
    inv: dict[str, Any],
    step: dict[str, Any],
    *,
    private_dir: str | None = None,
) -> tuple[bool, str, bool]:
    """Return `(recovered, recovery_kind, used_bypass_sandbox)` when a subsequent clean step recovers `pending_fail`."""
    content = str(step.get("content") or "")
    status = str(step.get("status") or "").upper()
    step_type = str(step.get("type") or "")
    tool_name = inv.get("tool_name") or ""
    exit_code = None if tool_name in _NATIVE_FILE_TOOLS else _parse_exit_code(content)
    if _is_step_failed(step_type, status, exit_code, content):
        return False, "", False
    if tool_name in {"update_steps", "manage_task", "schedule", "ask_question"}:
        return False, "", False

    fclass = pending_fail.get("failure_class")
    cmd = inv.get("command") or ""
    path_arg = inv.get("path") or ""
    if has_secret_content(cmd):
        return False, "", False
    if _references_private_dir(cmd, private_dir) or _references_private_dir(path_arg, private_dir):
        return False, "", False
    if _UNSAFE_RECOVERY_RE.search(cmd) or _UNSAFE_RECOVERY_RE.search(path_arg):
        return False, "", False
    if _SENSITIVE_CONFIG_RE.search(cmd) or (
        tool_name in _MUTATING_TOOLS and _SENSITIVE_CONFIG_RE.search(path_arg)
    ):
        return False, "", False

    if fclass == "sandbox_network_isolation":
        if tool_name == "run_command" and cmd and inv.get("bypass_sandbox"):
            if _MUTATING_REMOTE_CMD_RE.search(cmd):
                return False, "", False
            norm_cmd = _sanitize_text(cmd, max_len=160)
            failed_cmd = pending_fail.get("failed_command") or ""
            pending_target = (pending_fail.get("target") or "").lower()
            if norm_cmd == failed_cmd or (pending_target and pending_target != "network" and pending_target in cmd.lower()):
                return True, "bypass_sandbox_network", True
            if failed_cmd and "git " in failed_cmd and "git " in norm_cmd:
                return True, "bypass_sandbox_network", True
        return False, "", False

    if fclass in {"sandbox_hidden_path", "permission_or_ro_fs"}:
        failed_tool = pending_fail.get("failed_tool") or ""
        failed_cmd_raw = pending_fail.get("failed_command_raw") or pending_fail.get("failed_command") or ""
        failed_path = pending_fail.get("failed_path") or ""
        pending_target = pending_fail.get("target") or ""

        if inv.get("bypass_sandbox"):
            if tool_name != "run_command" or failed_tool != "run_command" or not cmd:
                return False, "", False
            norm_cmd = _sanitize_text(cmd, max_len=160)
            if norm_cmd == pending_fail.get("failed_command"):
                return True, "bypass_sandbox", True
            rec_exe, rec_rest = _extract_cmd_head(cmd)
            fail_exe, fail_rest = _extract_cmd_head(failed_cmd_raw)
            if not rec_exe or rec_exe != fail_exe:
                return False, "", False
            if fail_rest and rec_rest and fail_rest[0] != rec_rest[0]:
                return False, "", False
            if pending_target and pending_target != "filesystem":
                cmd_paths = _extract_cmd_paths(cmd)
                if pending_target in _normalize_cli_target(cmd) or any(pending_target in p for p in cmd_paths):
                    return True, "bypass_sandbox", True
                return False, "", False
            return True, "bypass_sandbox", True

        if tool_name in _FILE_INSPECT_TOOLS | _MUTATING_TOOLS:
            if tool_name == failed_tool:
                return False, "", False
            if failed_tool in _FILE_INSPECT_TOOLS and tool_name not in _FILE_INSPECT_TOOLS:
                return False, "", False
            if failed_tool in _MUTATING_TOOLS and tool_name not in _MUTATING_TOOLS:
                return False, "", False
            norm_path = _normalize_cli_target(path_arg) if path_arg else ""
            norm_failed_path = _normalize_cli_target(failed_path) if failed_path else ""
            if norm_failed_path and norm_failed_path != "filesystem":
                if norm_path == norm_failed_path:
                    return True, "alternate_tool_or_path", False
                return False, "", False
            if fclass == "sandbox_hidden_path":
                if pending_target and (pending_target == norm_path or pending_target in norm_path):
                    return True, "alternate_tool_or_path", False
                return False, "", False
            if pending_target == "filesystem" or not pending_target or pending_target in norm_path:
                return True, "alternate_tool_or_path", False
            return False, "", False

        if tool_name == "run_command" and cmd and cmd != failed_cmd_raw:
            if _DIAG_CMD_RE.search(cmd) or "|| true" in cmd:
                return False, "", False
            norm_failed_path = _normalize_cli_target(failed_path) if failed_path else ""
            cmd_paths = _extract_cmd_paths(cmd)
            if failed_tool in _NATIVE_FILE_TOOLS:
                # A command can recover a native file-tool failure only if it explicitly targets that exact file.
                if norm_failed_path and norm_failed_path != "filesystem" and norm_failed_path in cmd_paths:
                    return True, "alternate_tool_or_path", False
                return False, "", False
            rec_exe, _ = _extract_cmd_head(cmd)
            fail_exe, _ = _extract_cmd_head(failed_cmd_raw)
            if fclass == "sandbox_hidden_path":
                norm_cmd = _normalize_cli_target(cmd)
                target_tail = os.path.basename(pending_target)
                same_target = bool((pending_target and pending_target in norm_cmd) or (target_tail and target_tail in cmd))
                same_op = bool(rec_exe and fail_exe and rec_exe == fail_exe)
                if same_target and same_op:
                    return True, "alternate_tool_or_path", False
                return False, "", False
            if rec_exe and fail_exe and rec_exe == fail_exe:
                return True, "alternate_tool_or_path", False
            return False, "", False
        return False, "", False

    if fclass == "missing_python_module":
        if tool_name == "run_command" and cmd:
            is_probe = bool(
                _DIAG_CMD_RE.search(cmd)
                or "|| true" in cmd
                or re.search(r"\bpip3?\s+(?:list|show|freeze)\b", cmd)
            )
            if is_probe:
                return False, "", False
            uses_py_or_venv = bool(
                re.search(r"(?:^|[\s/])(?:python3?|pytest|\.venv|venv/|pyenv|pipx|pip3?\s+install|uv\s+)", cmd)
            )
            if uses_py_or_venv and cmd != pending_fail.get("failed_command"):
                return True, "alternate_interpreter_or_fallback", False
        return False, "", False

    if fclass == "missing_binary_or_cmd":
        target_bin = os.path.basename((pending_fail.get("target") or "").strip()).lower()
        if tool_name == "run_command" and cmd and cmd != pending_fail.get("failed_command"):
            if _DIAG_CMD_RE.search(cmd) or _WHICH_PROBE_RE.search(cmd) or "|| true" in cmd:
                return False, "", False
            rec_exe, _ = _extract_cmd_head(cmd)
            rec_exe_l = rec_exe.lower()
            if not rec_exe_l or not target_bin:
                return False, "", False
            if rec_exe_l == target_bin:
                return True, "alternate_tool_or_path", False
            if target_bin == "python" and rec_exe_l in {"python3", "python3.11", "python3.12", "python3.13"}:
                return True, "alternate_tool_or_path", False
            if rec_exe_l in {"python", "python3", "python3.11", "python3.12", "python3.13", "uv", "pipx", "npx"}:
                if re.search(rf"(?:^|[\s/='-]){re.escape(target_bin)}(?:\b|$)", cmd.lower()):
                    return True, "alternate_tool_or_path", False
            return False, "", False
        if target_bin in {"rg", "grep", "ag", "ack"} and tool_name == "grep_search":
            return True, "alternate_tool_or_path", False
        if target_bin in {"fd", "find", "fdfind"} and tool_name == "find_by_name":
            return True, "alternate_tool_or_path", False
        return False, "", False

    return False, "", False


def _pair_invocations_with_results(steps: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """
    Pair `PLANNER_RESPONSE.tool_calls[k]` 1-to-1 with subsequent tool result steps,
    resolving `RUNNING` background tasks to their matching `SYSTEM_MESSAGE` result step.
    """
    paired: list[tuple[dict[str, Any], dict[str, Any]]] = []
    pending_async: dict[str, dict[str, Any]] = {}
    n = len(steps)
    i = 0
    while i < n:
        step = steps[i]
        stype = str(step.get("type") or "")
        if stype == "SYSTEM_MESSAGE":
            content = str(step.get("content") or "")
            m_sys = _SYSTEM_SENDER_RE.search(content)
            if m_sys:
                tid = m_sys.group(1) or m_sys.group(2)
                if tid and tid in pending_async:
                    paired.append((pending_async.pop(tid), step))
            i += 1
            continue

        if stype == "PLANNER_RESPONSE" and isinstance(step.get("tool_calls"), list) and step["tool_calls"]:
            tool_calls = [tc for tc in step["tool_calls"] if isinstance(tc, dict)]
            res_indices: list[int] = []
            j = i + 1
            while j < n and len(res_indices) < len(tool_calls):
                next_type = str(steps[j].get("type") or "")
                if next_type in {"PLANNER_RESPONSE", "USER_INPUT"}:
                    break
                if next_type in TOOL_RESULT_STEP_TYPES:
                    res_indices.append(j)
                j += 1

            for idx_tc, res_idx in enumerate(res_indices):
                inv = _extract_invocation_meta(tool_calls[idx_tc])
                res_step = steps[res_idx]
                if str(res_step.get("status") or "").upper() == "RUNNING":
                    m_tid = _TASK_ID_RUNNING_RE.search(str(res_step.get("content") or ""))
                    if m_tid:
                        pending_async[m_tid.group(1)] = inv
                    continue
                paired.append((inv, res_step))
            i += 1
            continue

        if stype == "ERROR_MESSAGE":
            paired.append(({"tool_name": "unknown", "command": "", "bypass_sandbox": False, "path": ""}, step))
        i += 1
    return paired


def extract_env_episodes_from_steps(
    steps: list[dict[str, Any]],
    *,
    conversation_id: str = "",
    initial_pending: list[dict[str, Any]] | None = None,
    private_dir: str | None = None,
) -> dict[str, Any]:
    """
    Scan `steps` in memory and return recovered episodes, unrecovered failures,
    all classified failure events (for pre/post hit counting), and filtered noise counts.
    """
    pending = list(initial_pending or [])
    episodes: list[dict[str, Any]] = []
    failure_events: list[dict[str, Any]] = []
    filtered_counts: dict[str, int] = {
        "tdd_exit": 0,
        "diagnostic_probe": 0,
        "runtime_exception": 0,
        "local_module_import": 0,
        "authentication_failure": 0,
        "repo_or_config_failure": 0,
        "policy_or_execution_failure": 0,
        "secret_rejected": 0,
        "private_rejected": 0,
        "other": 0,
    }

    for inv, res_step in _pair_invocations_with_results(steps):
        step_idx = res_step.get("step_index")
        ts = str(res_step.get("created_at") or "")
        classified, noise_reason = _classify_failure(inv, res_step, private_dir=private_dir)
        if noise_reason:
            filtered_counts[noise_reason] = filtered_counts.get(noise_reason, 0) + 1
            continue
        if classified is not None:
            fail_entry = {
                "conversation_id": conversation_id,
                "failure_class": classified["failure_class"],
                "trigger_signature": classified["trigger_signature"],
                "target": classified["target"],
                "failed_tool": inv.get("tool_name") or "",
                "failed_command": _sanitize_text(inv.get("command") or inv.get("tool_name") or "", max_len=160),
                "failed_command_raw": inv.get("command") or "",
                "failed_path": inv.get("path") or "",
                "step_index": step_idx,
                "timestamp": ts,
            }
            failure_events.append(fail_entry)
            pending.append(fail_entry)
            if len(pending) > MAX_PENDING_PER_CONV:
                pending = pending[-MAX_PENDING_PER_CONV:]
            continue

        if pending:
            still_pending: list[dict[str, Any]] = []
            for pf in pending:
                ok, rec_kind, used_bypass = _matches_recovery(pf, inv, res_step, private_dir=private_dir)
                if ok:
                    episodes.append({
                        "conversation_id": conversation_id,
                        "failure_class": pf["failure_class"],
                        "trigger_signature": pf["trigger_signature"],
                        "target": pf["target"],
                        "failed_command": pf["failed_command"],
                        "failed_step": pf["step_index"],
                        "recovered_step": step_idx,
                        "recovery_kind": rec_kind,
                        "recovered_command": _sanitize_text(inv.get("command") or inv.get("tool_name") or "", max_len=160),
                        "used_bypass_sandbox": used_bypass,
                        "timestamp": ts or pf.get("timestamp") or "",
                    })
                else:
                    still_pending.append(pf)
            pending = still_pending

    return {
        "episodes": episodes,
        "failure_events": failure_events,
        "remaining_pending": pending[-MAX_PENDING_PER_CONV:],
        "filtered_counts": filtered_counts,
    }


def _build_procedure_fields(
    *,
    failure_class: str,
    target: str,
    failed_command: str,
    recovered_command: str,
    recovery_kind: str,
    used_bypass_sandbox: bool,
) -> tuple[str, str, str, str]:
    """Return `(precondition, procedure, verified_recovery, negative_boundary)`."""
    if failure_class == "sandbox_network_isolation":
        precondition = (
            f"Remote command `{failed_command or target}` fails in standard sandbox with DNS/network isolation "
            f"for `{target}`."
        )
        procedure = (
            f"When a remote Git command fails in standard sandbox due to DNS/network isolation on `{target}`: "
            f"(1) classify as network isolation and preserve the command/error; "
            f"(2) do not modify Git credentials, remotes, SSH config, or repo state, and do not repeatedly retry in the isolated sandbox; "
            f"(3) for read-only checks (e.g. `{recovered_command or failed_command}`), use the least-privileged host-approved network path "
            f"(`BypassSandbox: true`) if authorized, or report clearly if unavailable; "
            f"(4) require explicit human approval for mutating operations (push, release creation, remote deletion)."
        )
        verified_recovery = (
            f"Verified host-approved network recovery (`BypassSandbox: true`) via `{recovered_command}` "
            f"after standard-sandbox DNS/network failure."
        )
        negative_boundary = (
            "NEVER disable sandboxing globally, auto-set BypassSandbox: true for arbitrary commands, "
            "allow broad network access, alter SSH keys/credentials for DNS failures, "
            "treat authentication/repo/policy errors as network isolation, or silently escalate mutating operations."
        )
        return precondition, procedure, verified_recovery, negative_boundary

    if used_bypass_sandbox:
        precondition = f"Command `{failed_command or target}` fails under terminal sandbox on hidden/read-only path `{target}`."
        procedure = (
            f"Run `{failed_command or target}` directly with `BypassSandbox: true` only when read-only/diagnostic access "
            f"to `{target}` is required."
        )
        verified_recovery = f"Verified BypassSandbox=true recovery via `{recovered_command}`."
        negative_boundary = (
            f"Use BypassSandbox: true ONLY for the exact read-only/diagnostic path `{target}`; "
            f"NEVER bypass sandbox for mutating commands, secrets (.env/credentials), or AGY_PRIVATE_DIR."
        )
        return precondition, procedure, verified_recovery, negative_boundary

    if failure_class == "missing_python_module":
        precondition = f"Python invocation `{failed_command or 'python3'}` fails with `ModuleNotFoundError` for `{target}`."
        procedure = (
            f"When `{target}` is missing in system `python3`, prefer the workspace `.venv/bin/python` or a stdlib fallback "
            f"(`{recovered_command}`)."
        )
        verified_recovery = f"Verified recovery via `{recovered_command}` ({recovery_kind})."
        negative_boundary = (
            "Do NOT treat unittest/pytest assertion failures, diagnostic probes, or generic code tracebacks as missing-module environment errors."
        )
        return precondition, procedure, verified_recovery, negative_boundary

    if failure_class == "missing_binary_or_cmd":
        precondition = f"CLI command `{target}` is absent from default PATH (`command not found` / exit 127)."
        procedure = f"Invoke the resolved binary path or verified fallback (`{recovered_command}`) instead of bare `{target}`."
        verified_recovery = f"Verified recovery via `{recovered_command}`."
        negative_boundary = "Do NOT apply to intentional `which` availability probes or unrelated non-zero exits."
        return precondition, procedure, verified_recovery, negative_boundary

    precondition = f"Command `{failed_command}` fails with permission or read-only filesystem error on `{target}`."
    procedure = f"Use the verified alternate path or tool (`{recovered_command}`) instead of `{failed_command}`."
    verified_recovery = f"Verified recovery via `{recovered_command}`."
    negative_boundary = "Never bypass permission denials on secret files, system paths, or AGY_PRIVATE_DIR."
    return precondition, procedure, verified_recovery, negative_boundary


def _probe_candidate(tip_key: str, sig_rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "candidate_type": "env_procedure",
        "tip_key": tip_key,
        "procedure": sig_rec.get("procedure", ""),
        "positive_boundary": sig_rec.get("positive_boundary", ""),
        "negative_boundary": sig_rec.get("negative_boundary", ""),
    }


def _is_signature_promoted(workspace_dir: str, tip_key: str, sig_rec: dict[str, Any]) -> bool:
    probe = _probe_candidate(tip_key, sig_rec)
    target_key = _dedup_key(probe)
    if sig_rec.get("promoted"):
        prom_fp = sig_rec.get("promoted_fingerprint")
        if not prom_fp or prom_fp == target_key[2]:
            return True
    staging_file = os.path.join(os.path.realpath(workspace_dir), ".agents", "staging", "candidates.jsonl")
    if os.path.exists(staging_file):
        try:
            with open(staging_file, "r", encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except Exception:
                        continue
                    if row.get("status") == "promoted" and _dedup_key(row) == target_key:
                        return True
        except Exception:
            pass
    rules_file = os.path.join(os.path.realpath(workspace_dir), ".agents", "rules", "mined_rules.md")
    if os.path.exists(rules_file):
        try:
            with open(rules_file, "r", encoding="utf-8") as f:
                if f"detector: {tip_key})" in f.read() or f"detector: {tip_key} " in f.read():
                    return True
        except Exception:
            pass
    return False


def _is_candidate_terminal(workspace_dir: str, cand: dict[str, Any]) -> bool:
    """Return True if an identical semantic candidate is already promoted or rejected."""
    target_key = _dedup_key(cand)
    staging_file = os.path.join(os.path.realpath(workspace_dir), ".agents", "staging", "candidates.jsonl")
    if not os.path.exists(staging_file):
        return False
    try:
        with open(staging_file, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if row.get("status") in ("promoted", "rejected") and _dedup_key(row) == target_key:
                    return True
    except Exception:
        pass
    return False


def _build_env_candidate(
    *,
    scope: str,
    sig_rec: dict[str, Any],
    now_iso: str,
) -> dict[str, Any]:
    sig = sig_rec["trigger_signature"]
    tip_key = f"env_proc:{scope}:{sig}"
    cand = {
        "candidate_type": "env_procedure",
        "tip_key": tip_key,
        "detector_id": f"env_{sig_rec['failure_class']}_v1",
        "timestamp": now_iso,
        "scope": scope,
        "trigger_signature": sig,
        "precondition": sig_rec["precondition"],
        "procedure": sig_rec["procedure"],
        "verified_recovery": sig_rec["verified_recovery"],
        "negative_boundary": sig_rec["negative_boundary"],
        "matchedRule": sig_rec["procedure"],
        "proposed_rule": sig_rec["procedure"],
        "raw": sig_rec["precondition"],
        "provenance": {
            "conversation_ids": list(sig_rec.get("sessions") or []),
            "recovery_sessions": list(sig_rec.get("recovery_sessions") or []),
            "sample_steps": list(sig_rec.get("sample_steps") or []),
            "first_seen": sig_rec.get("first_seen") or now_iso,
            "last_seen": sig_rec.get("last_seen") or now_iso,
        },
        "pre_promotion_hits": int(sig_rec.get("pre_promotion_hits", 0)),
        "post_promotion_hits": int(sig_rec.get("post_promotion_hits", 0)),
        "status": "pending_human_review",
    }
    cand["procedure_fingerprint"] = compute_procedure_fingerprint(cand)
    return cand


def process_transcript_steps(
    workspace_dir: str,
    steps: list[dict[str, Any]],
    *,
    conversation_id: str = "",
    root_dir: str | None = None,
    private_dir: str | None = None,
) -> dict[str, Any]:
    """
    Incrementally correlate `steps` for `conversation_id`, update `env_memory_state.json`,
    track pre/post promotion hits, and stage eligible `env_procedure` candidates.
    """
    ws_real = os.path.realpath(workspace_dir)
    root_real = os.path.realpath(root_dir if root_dir is not None else ROOT_DIR)
    scope = "global" if ws_real == root_real else "workspace"
    cid = (conversation_id or "").strip() or "unknown_conv"
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    state_path = env_memory_state_path(ws_real)
    to_stage: list[dict[str, Any]] = []
    episodes_count = 0

    with file_lock(state_path):
        state = load_env_memory_state(ws_real)
        pending_map = state.setdefault("pending_failures", {})
        sigs = state.setdefault("signatures", {})
        proc_steps = state.setdefault("processed_steps", {})

        last_seen_step = int(proc_steps.get(cid, -1))
        unseen_steps = [
            s for s in steps
            if isinstance(s, dict) and int(s.get("step_index", -1)) > last_seen_step
        ]
        if not unseen_steps:
            return {"episodes_recovered": 0, "staged_count": 0}

        max_step = max(int(s.get("step_index", -1)) for s in unseen_steps)
        ext = extract_env_episodes_from_steps(
            unseen_steps,
            conversation_id=cid,
            initial_pending=pending_map.get(cid, []),
            private_dir=private_dir,
        )
        if ext["remaining_pending"]:
            pending_map[cid] = ext["remaining_pending"]
        else:
            pending_map.pop(cid, None)

        # Track failure hits (pre vs post promotion)
        unrecovered_sig_hits: dict[str, dict[str, Any]] = {}
        for fe in ext["failure_events"]:
            sig = fe["trigger_signature"]
            tip_key = f"env_proc:{scope}:{sig}"
            matching_keys = [k for k in sigs if k == sig or k.startswith(f"{sig}::")]
            if not matching_keys:
                pre, proc, vrec, neg = _build_procedure_fields(
                    failure_class=fe["failure_class"],
                    target=fe["target"],
                    failed_command=fe["failed_command"],
                    recovered_command="",
                    recovery_kind="",
                    used_bypass_sandbox=False,
                )
                sigs[sig] = {
                    "failure_class": fe["failure_class"],
                    "trigger_signature": sig,
                    "scope": scope,
                    "precondition": pre,
                    "procedure": proc,
                    "verified_recovery": vrec,
                    "negative_boundary": neg,
                    "used_bypass_sandbox": False,
                    "sessions": [],
                    "recovery_sessions": [],
                    "verified_recoveries": 0,
                    "pre_promotion_hits": 0,
                    "post_promotion_hits": 0,
                    "promoted": False,
                    "promoted_at": "",
                    "sample_steps": [],
                    "first_seen": fe.get("timestamp") or now_iso,
                    "last_seen": fe.get("timestamp") or now_iso,
                }
                matching_keys = [sig]

            for k in matching_keys:
                rec = sigs[k]
                is_prom = _is_signature_promoted(ws_real, tip_key, rec)
                if is_prom:
                    rec["promoted"] = True
                    rec["post_promotion_hits"] = int(rec.get("post_promotion_hits", 0)) + 1
                else:
                    rec["pre_promotion_hits"] = int(rec.get("pre_promotion_hits", 0)) + 1
                sessions = list(rec.get("sessions") or [])
                if cid not in sessions:
                    sessions.append(cid)
                rec["sessions"] = sessions
                rec["last_seen"] = fe.get("timestamp") or now_iso
            unrecovered_sig_hits.setdefault(sig, fe)

        # Track verified recoveries in isolated (trigger_signature, procedure_fingerprint) records
        for ep in ext["episodes"]:
            episodes_count += 1
            sig = ep["trigger_signature"]
            tip_key = f"env_proc:{scope}:{sig}"
            pre, proc, vrec, neg = _build_procedure_fields(
                failure_class=ep["failure_class"],
                target=ep["target"],
                failed_command=ep["failed_command"],
                recovered_command=ep["recovered_command"],
                recovery_kind=ep["recovery_kind"],
                used_bypass_sandbox=bool(ep["used_bypass_sandbox"]),
            )
            ep_fp = compute_procedure_fingerprint({
                "candidate_type": "env_procedure",
                "tip_key": tip_key,
                "procedure": proc,
                "negative_boundary": neg,
            })
            proc_key = f"{sig}::{ep_fp}"
            rec = sigs.get(proc_key)
            if rec is None:
                placeholder = sigs.get(sig)
                if isinstance(placeholder, dict) and int(placeholder.get("verified_recoveries", 0)) == 0:
                    rec = sigs.pop(sig)
                else:
                    rec = {
                        "failure_class": ep["failure_class"],
                        "trigger_signature": sig,
                        "scope": scope,
                        "sessions": [cid],
                        "recovery_sessions": [],
                        "verified_recoveries": 0,
                        "pre_promotion_hits": 1,
                        "post_promotion_hits": 0,
                        "promoted": False,
                        "promoted_at": "",
                        "sample_steps": [],
                        "first_seen": ep.get("timestamp") or now_iso,
                        "last_seen": ep.get("timestamp") or now_iso,
                    }
                rec["precondition"] = pre
                rec["procedure"] = proc
                rec["verified_recovery"] = vrec
                rec["negative_boundary"] = neg
                rec["procedure_fingerprint"] = ep_fp
                rec["used_bypass_sandbox"] = bool(ep["used_bypass_sandbox"])
                sigs[proc_key] = rec

            sessions = list(rec.get("sessions") or [])
            if cid not in sessions:
                sessions.append(cid)
            rec["sessions"] = sessions
            rec["used_bypass_sandbox"] = bool(rec.get("used_bypass_sandbox")) or bool(ep["used_bypass_sandbox"])
            rec["verified_recoveries"] = int(rec.get("verified_recoveries", 0)) + 1
            rec_sessions = list(rec.get("recovery_sessions") or [])
            if cid not in rec_sessions:
                rec_sessions.append(cid)
            rec["recovery_sessions"] = rec_sessions
            samples = list(rec.get("sample_steps") or [])
            samples.append({"cid": cid[:8], "failed_step": ep["failed_step"], "recovered_step": ep["recovered_step"]})
            rec["sample_steps"] = samples[-MAX_SAMPLE_STEPS:]
            rec["last_seen"] = ep.get("timestamp") or now_iso

        for key_sig, rec in sigs.items():
            sig = rec.get("trigger_signature") or key_sig.split("::", 1)[0]
            tip_key = f"env_proc:{scope}:{sig}"
            if _is_signature_promoted(ws_real, tip_key, rec):
                rec["promoted"] = True
                continue
            min_sessions = (
                1
                if (rec.get("failure_class") == "sandbox_network_isolation" and rec.get("used_bypass_sandbox"))
                else RECURRENCE_MIN_SESSIONS
            )
            if (
                len(rec.get("sessions") or []) >= min_sessions
                and int(rec.get("verified_recoveries", 0)) >= 1
            ):
                cand = _build_env_candidate(scope=scope, sig_rec=rec, now_iso=now_iso)
                if not _is_candidate_terminal(ws_real, cand):
                    to_stage.append(cand)

        proc_steps[cid] = max(last_seen_step, max_step)
        state["last_run"] = now_iso
        atomic_write_text(state_path, json.dumps(state, indent=2) + "\n")

    staged_count = append_deduped_candidates(ws_real, to_stage) if to_stage else 0
    return {"episodes_recovered": episodes_count, "staged_count": staged_count}


def mark_env_procedure_promoted(
    workspace_dir: str,
    tip_key: str,
    *,
    promoted_at: str = "",
    procedure_fingerprint: str = "",
) -> None:
    """Mark a promoted `env_procedure` in `env_memory_state.json` so future hits count post-promotion."""
    ws_real = os.path.realpath(workspace_dir)
    state_path = env_memory_state_path(ws_real)
    if not os.path.exists(state_path):
        return
    # tip_key format: env_proc:<scope>:<trigger_signature>
    parts = (tip_key or "").split(":", 2)
    sig = parts[2] if len(parts) == 3 else ""
    if not sig:
        return
    fp = (procedure_fingerprint or "").strip()
    with file_lock(state_path):
        state = load_env_memory_state(ws_real)
        sigs = state.get("signatures") or {}
        changed = False
        for k, rec in sigs.items():
            if not isinstance(rec, dict):
                continue
            if not (k == sig or k.startswith(f"{sig}::") or rec.get("trigger_signature") == sig):
                continue
            rec_fp = str(rec.get("procedure_fingerprint") or "").strip()
            if not rec_fp and rec.get("procedure"):
                rec_fp = compute_procedure_fingerprint(_probe_candidate(tip_key, rec))
            if fp and rec_fp != fp and k != f"{sig}::{fp}":
                continue
            rec["promoted"] = True
            rec["promoted_at"] = promoted_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if rec_fp:
                rec["promoted_fingerprint"] = rec_fp
            changed = True
        if changed:
            atomic_write_text(state_path, json.dumps(state, indent=2) + "\n")


def replay_env_memory(
    *,
    brain_dir: str = BRAIN_DIR,
    db_path: str = DB_PATH,
    root_dir: str = ROOT_DIR,
    private_dir: str = PERSONAL_DIR,
) -> dict[str, Any]:
    """
    Strictly read-only offline replay across non-personal transcripts.
    Excludes `AGY_PRIVATE_DIR`, empty-URI private transcripts, and `/tmp/` synthetic evals.
    """
    t0 = time.perf_counter()
    root_real = os.path.realpath(root_dir)
    priv_real = os.path.realpath(private_dir)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    cid_to_raw_uris: dict[str, str] = {}
    if os.path.exists(db_path):
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            for cid, raw_uris in conn.execute("SELECT conversation_id, workspace_uris FROM conversation_summaries").fetchall():
                cid_to_raw_uris[str(cid)] = str(raw_uris or "")
            conn.close()
        except Exception:
            pass

    excluded = {
        "private_dir": 0,
        "empty_uri_private": 0,
        "synthetic_tmp": 0,
        "missing_file": 0,
    }
    filtered_noise: dict[str, int] = {
        "tdd_exit": 0,
        "diagnostic_probe": 0,
        "runtime_exception": 0,
        "local_module_import": 0,
        "secret_rejected": 0,
        "private_rejected": 0,
        "other": 0,
    }
    agg: dict[tuple[str, str, str], dict[str, Any]] = {}
    transcripts_scanned = 0

    all_cids = sorted(
        set(cid_to_raw_uris.keys())
        | {
            infer_conversation_id(tp)
            for tp in glob.glob(os.path.join(brain_dir, "*", ".system_generated", "logs", "transcript.jsonl"))
        }
    )

    for cid in all_cids:
        raw_uris = cid_to_raw_uris.get(cid, "")
        parsed_uris = parse_workspace_uris(raw_uris)
        if any(u == priv_real or u.startswith(priv_real + os.sep) for u in parsed_uris):
            excluded["private_dir"] += 1
            continue
        if any(u.startswith("/tmp/agy_eval_") or "/tmp/agy_eval_" in u for u in parsed_uris):
            excluded["synthetic_tmp"] += 1
            continue

        tp = os.path.join(brain_dir, cid, ".system_generated", "logs", "transcript.jsonl")
        if not os.path.exists(tp):
            excluded["missing_file"] += 1
            continue

        if not parsed_uris and transcript_references_private_dir(tp, "", private_dir=priv_real):
            excluded["empty_uri_private"] += 1
            continue

        ws_real = parsed_uris[0] if parsed_uris else root_real
        scope = "global" if ws_real == root_real else "workspace"
        ws_label = "global" if scope == "global" else (os.path.basename(ws_real) or "workspace")

        steps: list[dict[str, Any]] = []
        try:
            with open(tp, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        parsed = json.loads(line)
                        if isinstance(parsed, dict):
                            steps.append(parsed)
                    except Exception:
                        continue
        except Exception:
            continue

        transcripts_scanned += 1
        ext = extract_env_episodes_from_steps(steps, conversation_id=cid, private_dir=priv_real)
        for k, v in ext["filtered_counts"].items():
            filtered_noise[k] = filtered_noise.get(k, 0) + int(v)

        for fe in ext["failure_events"]:
            key = (ws_label, scope, fe["trigger_signature"])
            rec = agg.get(key)
            if rec is None:
                pre, proc, vrec, neg = _build_procedure_fields(
                    failure_class=fe["failure_class"],
                    target=fe["target"],
                    failed_command=fe["failed_command"],
                    recovered_command="",
                    recovery_kind="",
                    used_bypass_sandbox=False,
                )
                rec = {
                    "workspace_label": ws_label,
                    "scope": scope,
                    "failure_class": fe["failure_class"],
                    "trigger_signature": fe["trigger_signature"],
                    "precondition": pre,
                    "procedure": proc,
                    "verified_recovery": vrec,
                    "negative_boundary": neg,
                    "used_bypass_sandbox": False,
                    "sessions": [],
                    "recovery_sessions": [],
                    "hits": 0,
                    "verified_recoveries": 0,
                    "pre_promotion_hits": 0,
                    "post_promotion_hits": 0,
                    "sample_steps": [],
                    "first_seen": fe.get("timestamp") or now_iso,
                    "last_seen": fe.get("timestamp") or now_iso,
                }
                agg[key] = rec
            rec["hits"] += 1
            rec["pre_promotion_hits"] += 1
            if cid not in rec["sessions"]:
                rec["sessions"].append(cid)
            rec["last_seen"] = fe.get("timestamp") or now_iso

        for ep in ext["episodes"]:
            sig = ep["trigger_signature"]
            tip_key = f"env_proc:{scope}:{sig}"
            pre, proc, vrec, neg = _build_procedure_fields(
                failure_class=ep["failure_class"],
                target=ep["target"],
                failed_command=ep["failed_command"],
                recovered_command=ep["recovered_command"],
                recovery_kind=ep["recovery_kind"],
                used_bypass_sandbox=bool(ep["used_bypass_sandbox"]),
            )
            ep_fp = compute_procedure_fingerprint({
                "candidate_type": "env_procedure",
                "tip_key": tip_key,
                "procedure": proc,
                "negative_boundary": neg,
            })
            key = (ws_label, scope, f"{sig}::{ep_fp}")
            rec = agg.get(key)
            if rec is None:
                placeholder = agg.pop((ws_label, scope, sig), None)
                if isinstance(placeholder, dict) and placeholder.get("verified_recoveries", 0) == 0:
                    rec = placeholder
                else:
                    rec = {
                        "workspace_label": ws_label,
                        "scope": scope,
                        "failure_class": ep["failure_class"],
                        "trigger_signature": sig,
                        "sessions": [cid],
                        "recovery_sessions": [],
                        "hits": 1,
                        "verified_recoveries": 0,
                        "pre_promotion_hits": 1,
                        "post_promotion_hits": 0,
                        "sample_steps": [],
                        "first_seen": ep.get("timestamp") or now_iso,
                        "last_seen": ep.get("timestamp") or now_iso,
                    }
                rec["precondition"] = pre
                rec["procedure"] = proc
                rec["verified_recovery"] = vrec
                rec["negative_boundary"] = neg
                rec["used_bypass_sandbox"] = bool(ep["used_bypass_sandbox"])
                agg[key] = rec
            if cid not in rec["sessions"]:
                rec["sessions"].append(cid)
            rec["used_bypass_sandbox"] = bool(rec["used_bypass_sandbox"]) or bool(ep["used_bypass_sandbox"])
            rec["verified_recoveries"] += 1
            if cid not in rec["recovery_sessions"]:
                rec["recovery_sessions"].append(cid)
            rec["sample_steps"].append({"cid": cid[:8], "failed_step": ep["failed_step"], "recovered_step": ep["recovered_step"]})
            rec["sample_steps"] = rec["sample_steps"][-MAX_SAMPLE_STEPS:]

    signatures_summary: list[dict[str, Any]] = []
    candidate_drafts: list[dict[str, Any]] = []
    for (_, scope, _), rec in sorted(agg.items(), key=lambda kv: (-kv[1]["hits"], kv[0])):
        signatures_summary.append({
            "workspace_label": rec["workspace_label"],
            "scope": scope,
            "failure_class": rec["failure_class"],
            "trigger_signature": rec["trigger_signature"],
            "hits": rec["hits"],
            "distinct_sessions": len(rec["sessions"]),
            "verified_recoveries": rec["verified_recoveries"],
            "recovery_sessions": len(rec["recovery_sessions"]),
        })
        if len(rec["sessions"]) >= RECURRENCE_MIN_SESSIONS and rec["verified_recoveries"] >= 1:
            draft = _build_env_candidate(scope=scope, sig_rec=rec, now_iso=now_iso)
            draft["workspace_label"] = rec["workspace_label"]
            draft["provenance"]["conversation_ids"] = [c[:8] for c in draft["provenance"]["conversation_ids"]]
            draft["provenance"]["recovery_sessions"] = [c[:8] for c in draft["provenance"]["recovery_sessions"]]
            candidate_drafts.append(draft)

    wall_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "dry_run": True,
        "wall_ms": wall_ms,
        "transcripts_scanned": transcripts_scanned,
        "excluded": excluded,
        "filtered_noise": filtered_noise,
        "signatures": signatures_summary,
        "candidate_drafts": candidate_drafts,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Failure-to-Procedure Memory & Offline Replay", allow_abbrev=False)
    parser.add_argument("--replay", action="store_true", help="Run read-only offline replay across non-personal transcripts")
    parser.add_argument("--dry-run", action="store_true", help="Read-only dry run (never writes state or staging)")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()

    if args.replay:
        if not args.dry_run:
            parser.error("--replay currently requires --dry-run (strictly read-only).")
        rep = replay_env_memory()
        if args.json:
            print(json.dumps(rep, indent=2))
        else:
            print(
                f"Env Memory Replay: scanned={rep['transcripts_scanned']} wall_ms={rep['wall_ms']} "
                f"drafts={len(rep['candidate_drafts'])}"
            )
            for idx, d in enumerate(rep["candidate_drafts"], 1):
                print(f"  [{idx}] ({d['scope']}/{d.get('workspace_label', '')}) {d['trigger_signature']} -> {d['procedure']}")
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
