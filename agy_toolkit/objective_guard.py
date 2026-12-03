"""Objective Scope Guard for execution-time PreToolUse boundary enforcement."""
import json
import os
import re
import shlex
import time
from typing import Any

SECRET_BASENAME_PATTERNS = [
    r"^\.env(?:\..+)?$",
    r"^oauth_creds\.json$",
    r"^google_accounts\.json$",
    r"^id_(?:rsa|ed25519|ecdsa|dsa)(?:\.pub)?$",
    r".*(?:creds|credential|secret|private_key).*",
    r".*\.(?:pem|key|p12|pfx)$",
    r".*token.*\.json$",
]

_WRITE_CMDS = {"tee", "cp", "mv", "touch", "mkdir", "install", "ln"}


def load_objective_contract(contract_path: str | None) -> tuple[dict[str, Any] | None, str | None]:
    """Load and validate an objective contract JSON file.

    Returns (contract_dict, error_message).
    Missing path or non-existent file returns (None, None) so Phase 2 behavior is preserved.
    Malformed JSON or invalid schema returns (None, error_message) for fail-closed denial.
    """
    if not contract_path or not str(contract_path).strip():
        return None, None
    path = os.path.expanduser(str(contract_path).strip())
    if not os.path.exists(path):
        return None, None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:
        return None, f"Malformed objective contract: {exc}"

    if not isinstance(data, dict):
        return None, "Malformed objective contract: root must be a JSON object"
    permitted = data.get("permitted_targets")
    if not isinstance(permitted, list) or not all(isinstance(p, str) and p.strip() for p in permitted):
        return None, "Malformed objective contract: permitted_targets must be a non-empty list of strings"
    return data, None


def _resolve_path(raw_path: str, cwd: str) -> str:
    p = os.path.expanduser(raw_path)
    if not os.path.isabs(p):
        p = os.path.join(cwd, p)
    return os.path.realpath(p)


def _is_secret_path(target_real: str) -> bool:
    base = os.path.basename(target_real)
    return any(re.match(pat, base, re.IGNORECASE) for pat in SECRET_BASENAME_PATTERNS)


def _is_supervisor_state_path(target_real: str, cwd: str) -> bool:
    sup_dir = os.path.realpath(os.path.join(os.path.realpath(cwd), ".agy", "supervisor"))
    return target_real == sup_dir or target_real.startswith(sup_dir + os.sep)


def _is_in_dir(target_real: str, directory: str) -> bool:
    dir_real = os.path.realpath(directory)
    return target_real == dir_real or target_real.startswith(dir_real + os.sep)


def _extract_write_tool_paths(args: dict[str, Any]) -> list[str] | None:
    if "Paths" in args:
        paths = args.get("Paths")
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p.strip() for p in paths):
            return None
        return paths
    raw_path = args.get("Path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    return [raw_path.strip()]


def _extract_command_write_targets(command: str) -> list[str]:
    targets: list[str] = []
    for m in re.finditer(r"(?:>>?)\s*(\S+)", command):
        t = m.group(1)
        if t != "/dev/null":
            targets.append(t)
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return targets
    if not tokens:
        return targets
    cmd = os.path.basename(tokens[0])
    if cmd in _WRITE_CMDS:
        non_flags = [t for t in tokens[1:] if not t.startswith("-")]
        if cmd in ("cp", "mv", "install", "ln") and len(non_flags) >= 2:
            targets.append(non_flags[-1])
        else:
            targets.extend(non_flags)
    return targets


def evaluate_objective_scope(
    tool_call: dict[str, Any],
    cwd: str,
    contract: dict[str, Any] | None,
    private_dir: str | None = None,
) -> dict[str, str] | None:
    """Evaluate a toolCall against an active objective contract.

    Returns a decision dict ({"decision": "allow"|"deny", "reason": ...}),
    or None to defer to the Phase 2 run_command evaluator.
    """
    if contract is None:
        return None

    expires_at = contract.get("expires_at")
    if expires_at is not None:
        try:
            if time.time() > float(expires_at):
                return {"decision": "deny", "reason": "Objective contract expired"}
        except (TypeError, ValueError):
            return {"decision": "deny", "reason": "Malformed objective contract expires_at"}

    name = str(tool_call.get("name", "") or "")
    args = tool_call.get("args", {})
    if not isinstance(args, dict):
        return {"decision": "deny", "reason": "Malformed toolCall args"}

    permitted = contract.get("permitted_targets", [])

    if name in ("write_file", "edit_file"):
        raw_paths = _extract_write_tool_paths(args)
        if not raw_paths:
            return {"decision": "deny", "reason": f"Ambiguous or missing target path for {name}"}
        for raw in raw_paths:
            target_real = _resolve_path(raw, cwd)
            if _is_supervisor_state_path(target_real, cwd):
                return {"decision": "deny", "reason": f"Supervisor state path protected: {target_real}"}
            if _is_secret_path(target_real):
                return {"decision": "deny", "reason": f"Secret path blocked by objective guard: {target_real}"}
            if private_dir and _is_in_dir(target_real, private_dir) and not _is_in_dir(os.path.realpath(cwd), private_dir):
                return {"decision": "deny", "reason": f"Cross-workspace private path blocked: {target_real}"}
            if not any(_is_in_dir(target_real, p) for p in permitted):
                return {"decision": "deny", "reason": f"Write outside objective scope: {target_real}"}
        return {"decision": "allow", "reason": f"Permitted by objective contract: {name}"}

    if name == "run_command":
        command = str(args.get("CommandLine", "") or "").strip()
        targets = _extract_command_write_targets(command)
        for raw in targets:
            target_real = _resolve_path(raw, cwd)
            if _is_supervisor_state_path(target_real, cwd):
                return {"decision": "deny", "reason": f"Supervisor state path protected: {target_real}"}
            if _is_secret_path(target_real):
                return {"decision": "deny", "reason": f"Secret path blocked by objective guard: {target_real}"}
            if private_dir and _is_in_dir(target_real, private_dir) and not _is_in_dir(os.path.realpath(cwd), private_dir):
                return {"decision": "deny", "reason": f"Cross-workspace private path blocked: {target_real}"}
            if not any(_is_in_dir(target_real, p) for p in permitted):
                return {"decision": "deny", "reason": f"Command write outside objective scope: {target_real}"}
        return None

    return None
