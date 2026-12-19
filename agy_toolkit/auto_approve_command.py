#!/usr/bin/env python3
"""
PreToolUse Auto-Approval Hook for Antigravity CLI (Hardened with shlex, Quarantine & Telemetry)
1. STRICT DENY-LIST runs FIRST (returns force_ask).
2. Shell-chaining, subshell/command substitution, unsafe redirects, secret files,
   and cross-workspace private-dir access (when cwd is outside AGY_PRIVATE_DIR)
   are blocked or forced to ask.
3. STRICT ALLOW-LIST uses shlex.split on validated pipeline segments:
   - Blanket `python3 *.py`, `python3 -c`, and `pytest` are NOT auto-approved.
   - `promote_candidate.py` is auto-approved ONLY with read-only flags (`--list`, `--all-workspaces`).
   - `hook_latency_report.py` is auto-approved ONLY with read-only flags (`--json`, `--path`).
4. Emits zero-PII latency/decision telemetry in a finally block without altering stdout.
"""
import json
import os
import re
import shlex
import sys
import time

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit import config  # noqa: E402
from agy_toolkit.hook_telemetry import emit_hook_event, ms_since  # noqa: E402
from agy_toolkit.objective_guard import (
    evaluate_objective_scope,
    load_objective_contract,
    resolve_or_create_session_contract,
)  # noqa: E402

PERSONAL_DIR = os.path.realpath(config.get_private_dir())
ROOT_DIR = os.path.realpath(config.get_workspace_root())
PROMOTE_SCRIPT = os.path.realpath(os.path.join(SCRIPTS_DIR, "promote_candidate.py"))
LATENCY_REPORT_SCRIPT = os.path.realpath(os.path.join(SCRIPTS_DIR, "hook_latency_report.py"))
QUALITY_REPORT_SCRIPT = os.path.realpath(os.path.join(SCRIPTS_DIR, "learning_quality_report.py"))
EFFICIENCY_ADVISOR_SCRIPT = os.path.realpath(os.path.join(SCRIPTS_DIR, "efficiency_advisor.py"))
TELEMETRY_DIR = os.path.realpath(config.get_telemetry_dir())
CANONICAL_VENV_BIN = os.path.realpath(os.path.expanduser("~/.local/share/agy-toolkit/venv/bin"))

# 1. STRICT DENY-LIST: Evaluated FIRST. Any match immediately forces user prompt (force_ask).
STRICT_DENY_PATTERNS = [
    r"\brm\b",
    r"\bunlink\b",
    r"\bshred\b",
    r"\btruncate\b",
    r"\bdrop\s+database\b",
    r"\bmkfs\b",
    r"\bdd\b",
    r"\bchmod\b",
    r"\bchown\b",
    r"\bkill\b",
    r"\bpkill\b",
    r"\bfind\b.*-(delete|exec|execdir|ok)\b",
    r"\b(shutil\.rmtree|shutil\.move|shutil\.copytree)\b",
    r"\b(os\.remove|os\.unlink|os\.rmdir|os\.system|os\.popen|os\.exec[a-z]*)\b",
    r"\b(subprocess\.(?:run|call|Popen|check_output|check_call))\b",
    r"\b(__import__|eval|exec)\b",
    r"\bgit\s+(reset|clean|checkout\s+\.|restore\s+\.|branch\s+-[dD]|push\s+--force)\b",
    r"\bterraform\s+(apply|destroy)\b",
    r"\bgcloud\s+.*(delete|destroy|drop)\b",
    r"\bgsutil\s+.*(rm|rb)\b",
]

SECRET_BASENAME_PATTERNS = [
    r"^\.env(?:\..+)?$",
    r"^oauth_creds\.json$",
    r"^google_accounts\.json$",
    r"^id_(?:rsa|ed25519|ecdsa|dsa)(?:\.pub)?$",
    r".*(?:creds|credential|secret|private_key).*",
    r".*\.(?:pem|key|p12|pfx)$",
    r".*token.*\.json$",
]

SAFE_LOG_RE = re.compile(r"^/tmp/[\w.\-]+\.log$")
PIPE_FILTER_CMDS = {"head", "tail", "grep", "wc", "cat"}


from agy_toolkit.host_events import session_key


def _resolve_caller_context(payload):
    cwd = str(payload.get("cwd", "") or "").strip()
    if not cwd and payload.get("workspacePaths"):
        cwd = str(payload["workspacePaths"][0] or "").strip()
    if not cwd:
        cwd = os.getcwd()
    caller_real = os.path.realpath(cwd)
    in_personal = caller_real == PERSONAL_DIR or caller_real.startswith(PERSONAL_DIR + os.sep)
    return caller_real, in_personal


def _has_unquoted_subshell_or_newline(cmd):
    """Detect newlines or $(, `(backtick), <( , >( outside single quotes."""
    if "\n" in cmd or "\r" in cmd:
        return True
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "\\" and not in_single and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single:
            if ch == "`":
                return True
            if ch in ("$", "<", ">") and i + 1 < n and cmd[i + 1] == "(":
                return True
        i += 1
    return False


def _scan_shell_structure(cmd):
    """
    Scan command tracking quote state.
    Returns (has_chaining_or_subshell, has_unsafe_redirect, pipe_segments_or_None).
    """
    in_single = False
    in_double = False
    segments = []
    cur = []
    i = 0
    n = len(cmd)

    while i < n:
        ch = cmd[i]
        if ch == "\\" and not in_single and i + 1 < n:
            cur.append(cmd[i : i + 2])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            cur.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            cur.append(ch)
            i += 1
            continue

        if not in_single and not in_double:
            if cmd[i : i + 4] == "2>&1" and (i + 4 == n or cmd[i + 4].isspace() or cmd[i + 4] == "|"):
                i += 4
                continue
            m_redir = re.match(r"^(?:[12&])?>\s*(\S+)", cmd[i:])
            if m_redir and not cmd[i:].startswith(">>"):
                target = m_redir.group(1)
                if target == "/dev/null" or SAFE_LOG_RE.match(target):
                    i += m_redir.end()
                    continue
                return False, True, None
            if ch in (">", "<"):
                return False, True, None
            if ch in (";", "(", ")"):
                return True, False, None
            if ch == "&":
                return True, False, None
            if ch == "|":
                if i + 1 < n and cmd[i + 1] == "|":
                    return True, False, None
                segments.append("".join(cur).strip())
                cur = []
                i += 1
                continue

        cur.append(ch)
        i += 1

    if in_single or in_double:
        return True, False, None

    segments.append("".join(cur).strip())
    if any(not seg for seg in segments):
        return True, False, None
    return False, False, segments


def _is_root_or_ancestor(path_real):
    """Return True if path_real is ROOT_DIR or a strict ancestor containing PERSONAL_DIR."""
    norm = path_real.rstrip("/") or "/"
    if path_real == ROOT_DIR:
        return True
    if norm == "/":
        return True
    return PERSONAL_DIR.startswith(norm + "/")


def _iter_path_candidates(tokens):
    """Yield non-flag argument values and --flag=value RHS values from shlex tokens."""
    cmd = tokens[0] if tokens else ""
    args = tokens[1:]

    if cmd == "find":
        # Only yield search root path(s) before the first predicate/expression token
        for tok in args:
            if tok.startswith("-") or tok in {"!", "(", ")"}:
                break
            yield tok
        return

    if cmd == "grep":
        skip_next = False
        saw_pattern = False
        has_explicit_pattern_flag = any(
            a in {"-e", "--regexp", "-f", "--file"}
            or a.startswith("--regexp=")
            or a.startswith("--file=")
            for a in args
        )
        for tok in args:
            if skip_next:
                # Only -f/--file takes a path; -e/--regexp takes a regex pattern
                skip_next = False
                continue
            if tok in {"-e", "--regexp"}:
                skip_next = True
                continue
            if tok in {"-f", "--file"}:
                # Next token is a file path; let normal loop yield it via explicit handling
                skip_next = False
                continue
            if tok.startswith("-"):
                if "=" in tok and (tok.startswith("--file=") or tok.startswith("-f=")):
                    yield tok.split("=", 1)[1]
                continue
            if not has_explicit_pattern_flag and not saw_pattern:
                saw_pattern = True
                continue
            yield tok
        return

    for tok in args:
        if tok.startswith("-"):
            if "=" in tok:
                yield tok.split("=", 1)[1]
            continue
        yield tok


def _has_glob_chars(val):
    return any(ch in val for ch in ("*", "?", "["))


def _expand_home_vars(val):
    home = os.path.expanduser("~")
    return os.path.expanduser(val).replace("${HOME}", home).replace("$HOME", home)


def _is_secret_path(val, caller_real):
    path_part = val.split(":", 1)[1] if ":" in val and not val.startswith("/") else val
    for candidate_val in (val, path_part):
        expanded = _expand_home_vars(candidate_val)
        base = os.path.basename(expanded.rstrip("/")).lower()
        resolved_base = os.path.basename(os.path.realpath(os.path.join(caller_real, expanded))).lower()
        for candidate in (base, resolved_base):
            if not candidate:
                continue
            for pat in SECRET_BASENAME_PATTERNS:
                if re.match(pat, candidate):
                    return True
    return False


def _targets_personal(val, caller_real):
    path_part = val.split(":", 1)[1] if ":" in val and not val.startswith("/") else val
    for candidate_val in (val, path_part):
        expanded = _expand_home_vars(candidate_val)
        resolved = os.path.realpath(os.path.join(caller_real, expanded))
        if resolved == PERSONAL_DIR or resolved.startswith(PERSONAL_DIR + os.sep):
            return True
    return False


def _targets_mnt(val, caller_real):
    path_part = val.split(":", 1)[1] if ":" in val and not val.startswith("/") else val
    for candidate_val in (val, path_part):
        expanded = _expand_home_vars(candidate_val)
        resolved = os.path.realpath(os.path.join(caller_real, expanded))
        if expanded == "/mnt" or expanded.startswith("/mnt/") or resolved == "/mnt" or resolved.startswith("/mnt/"):
            return True
    return False


def _check_segment_paths(tokens, caller_real, in_personal):
    """Return (rule_id, block_reason) if any arg accesses a secret, globbed, /mnt, or quarantined personal path."""
    for val in _iter_path_candidates(tokens):
        if _has_glob_chars(val):
            return "deny_glob_path", f"Glob wildcard on path argument requires confirmation: {val[:60]}"
        if _targets_mnt(val, caller_real):
            return "deny_mnt_path", f"Windows host /mnt path requires confirmation: {val[:60]}"
        if _is_secret_path(val, caller_real):
            return "deny_secret_path", f"Sensitive/credential path requires confirmation: {val[:60]}"
        if not in_personal and _targets_personal(val, caller_real):
            return "deny_personal_cross_ws", f"Cross-workspace access to {PERSONAL_DIR} blocked: {val[:60]}"
    return None, None


def _validate_promote_flags(flag_args):
    """Allow strictly read-only promote_candidate flags and reject mutating flags."""
    mutating_flags = {"--promote", "--promote-all", "--reject", "--rule", "--reason", "--retire", "--force", "--scaffold-skill"}
    allowed_flags = {"--list", "--all-workspaces", "--stats", "--workspace", "--json"}
    i = 0
    saw_readonly_flag = False
    while i < len(flag_args):
        a = flag_args[i]
        if a in mutating_flags or any(a.startswith(mf + "=") for mf in mutating_flags):
            return None
        if a in {"--list", "--all-workspaces", "--stats"}:
            saw_readonly_flag = True
            i += 1
        elif a == "--json":
            i += 1
        elif a == "--workspace":
            if i + 1 >= len(flag_args):
                return None
            i += 2
        elif a.startswith("--workspace="):
            i += 1
        elif a in allowed_flags:
            i += 1
        else:
            return None
    return "allow_promote_readonly" if saw_readonly_flag else None


def _validate_latency_flags(flag_args, caller_real):
    """Allow hook_latency_report only with optional --json and telemetry-scoped --path."""
    i = 0
    while i < len(flag_args):
        a = flag_args[i]
        if a == "--json":
            i += 1
        elif a == "--path":
            if i + 1 >= len(flag_args):
                return None
            p_val = flag_args[i + 1]
            p_real = os.path.realpath(os.path.join(caller_real, os.path.expanduser(p_val)))
            if not (p_real == TELEMETRY_DIR or p_real.startswith(TELEMETRY_DIR + os.sep)):
                return None
            i += 2
        elif a.startswith("--path="):
            p_val = a.split("=", 1)[1]
            p_real = os.path.realpath(os.path.join(caller_real, os.path.expanduser(p_val)))
            if not (p_real == TELEMETRY_DIR or p_real.startswith(TELEMETRY_DIR + os.sep)):
                return None
            i += 1
        else:
            return None
    return "allow_hook_latency_report"


def _validate_quality_flags(flag_args):
    """Allow read-only learning_quality_report flags."""
    i = 0
    while i < len(flag_args):
        a = flag_args[i]
        if a in {"--all-workspaces", "--json"}:
            i += 1
        elif a == "--workspace":
            if i + 1 >= len(flag_args):
                return None
            i += 2
        elif a.startswith("--workspace="):
            i += 1
        else:
            return None
    return "allow_learning_quality_report"


def _validate_advisor_flags(flag_args):
    """Allow efficiency_advisor only when --dry-run is passed without capability sync."""
    i = 0
    saw_dry_run = False
    while i < len(flag_args):
        a = flag_args[i]
        if a == "--dry-run":
            saw_dry_run = True
            i += 1
        elif a == "--json":
            i += 1
        elif a == "--workspace":
            if i + 1 >= len(flag_args):
                return None
            i += 2
        elif a.startswith("--workspace="):
            i += 1
        else:
            return None
    return "allow_efficiency_advisor_dryrun" if saw_dry_run else None


def _is_canonical_python_cmd(cmd):
    base = os.path.basename(cmd)
    if base not in {"python3", "python"}:
        return False
    if cmd == base:
        return True
    cmd_real = os.path.realpath(os.path.expanduser(cmd))
    allowed_bins = {
        os.path.join(CANONICAL_VENV_BIN, "python"),
        os.path.join(CANONICAL_VENV_BIN, "python3"),
        os.path.realpath(sys.executable),
    }
    return cmd_real in allowed_bins


def _canonical_console_script_name(cmd):
    base = os.path.basename(cmd)
    if base not in {"agy-promote", "agy-latency", "agy-quality-report", "agy-advisor"}:
        return None
    if cmd == base:
        return base
    cmd_dir = os.path.dirname(os.path.realpath(os.path.expanduser(cmd)))
    if cmd_dir in {CANONICAL_VENV_BIN, os.path.dirname(os.path.realpath(sys.executable))}:
        return base
    return None


def _validate_toolkit_target(target_key, flag_args, caller_real):
    if target_key == "promote":
        return _validate_promote_flags(flag_args)
    if target_key == "latency":
        return _validate_latency_flags(flag_args, caller_real)
    if target_key == "quality":
        return _validate_quality_flags(flag_args)
    if target_key == "advisor":
        return _validate_advisor_flags(flag_args)
    return None


def _allow_first_segment_rule_id(tokens, caller_real, in_personal):
    """Return rule_id string if allowed, else None."""
    cmd = tokens[0]
    args = tokens[1:]

    if cmd in {"ls", "head", "tail", "wc", "cat"}:
        if cmd == "cat" and not args:
            return None
        return "allow_readonly_util"

    if cmd == "which":
        if len(args) == 1 and re.match(r"^[a-zA-Z0-9_.\-]+$", args[0]) is not None:
            return "allow_readonly_util"
        return None

    if cmd == "grep":
        has_recursive = any(
            a in {"-r", "-R", "--recursive", "--dereference-recursive"}
            or (a.startswith("-") and not a.startswith("--") and ("r" in a or "R" in a))
            for a in args
        )
        if has_recursive and not in_personal:
            for val in _iter_path_candidates(tokens):
                resolved = os.path.realpath(os.path.join(caller_real, _expand_home_vars(val)))
                if _is_root_or_ancestor(resolved):
                    return None
            if not list(_iter_path_candidates(tokens)) and _is_root_or_ancestor(caller_real):
                return None
        return "allow_readonly_util" if len(args) >= 2 else None

    if cmd == "pdftotext":
        return "allow_readonly_util" if (len(args) == 2 and args[1] == "-") else None

    if cmd == "git":
        if not args:
            return None
        sub = args[0]
        unsafe_git_flags = {"--output", "--ext-diff", "--textconv"}
        if any(a in unsafe_git_flags or a.startswith("--output=") for a in args[1:]):
            return None
        if sub in {"status", "diff", "log", "show", "rev-parse"}:
            return "allow_git_readonly"
        if sub == "branch":
            unsafe_branch_flags = {"-d", "-D", "-m", "-M", "-c", "-C", "--delete", "--move", "--copy"}
            if not any(a in unsafe_branch_flags for a in args[1:]):
                return "allow_git_readonly"
        return None

    if cmd == "find":
        if not args:
            return None
        target_root = os.path.realpath(os.path.join(caller_real, _expand_home_vars(args[0])))
        if not in_personal and _is_root_or_ancestor(target_root):
            if target_root != ROOT_DIR:
                return None
            if "-maxdepth" not in args:
                return None
            idx = args.index("-maxdepth")
            if idx + 1 >= len(args) or args[idx + 1] not in {"0", "1"}:
                return None
        allowed_find_flags = {"-name", "-iname", "-type", "-maxdepth", "-mindepth", "-mtime", "-path", "-not", "-o", "-a", "!"}
        i = 1
        while i < len(args):
            a = args[i]
            if a in {"-not", "-o", "-a", "!"}:
                i += 1
            elif a in allowed_find_flags:
                i += 2
            else:
                return None
        return "allow_readonly_util"

    if cmd == "terraform":
        if not args:
            return None
        if args[0] in {"plan", "validate", "version"} or args[:2] == ["fmt", "-check"]:
            return "allow_readonly_util"
        return None

    if cmd == "gcloud":
        if not args:
            return None
        if args[0] == "config":
            return "allow_readonly_util" if (len(args) >= 2 and args[1] in {"list", "get", "get-value"}) else None
        if (
            args[:2] in (["auth", "list"], ["storage", "ls"])
            or args[:3] in (["compute", "instances", "list"], ["run", "services", "list"], ["functions", "list"])
        ):
            return "allow_readonly_util"
        return None

    if cmd == "gsutil":
        return "allow_readonly_util" if (bool(args) and args[0] in {"ls", "stat"}) else None

    if cmd == "docker":
        return "allow_readonly_util" if (bool(args) and (args[0] in {"ps", "logs", "images"} or args[:2] == ["compose", "ps"])) else None

    if cmd == "pm2":
        return "allow_readonly_util" if (bool(args) and args[0] in {"status", "logs", "list"}) else None

    console_name = _canonical_console_script_name(cmd)
    if console_name:
        console_targets = {
            "agy-promote": "promote",
            "agy-latency": "latency",
            "agy-quality-report": "quality",
            "agy-advisor": "advisor",
        }
        return _validate_toolkit_target(console_targets[console_name], args, caller_real)

    if _is_canonical_python_cmd(cmd):
        if not args:
            return None
        if args[0] == "-m":
            if len(args) < 2:
                return None
            mod_targets = {
                "agy_toolkit.promote_candidate": "promote",
                "agy_toolkit.hook_latency_report": "latency",
                "agy_toolkit.learning_quality_report": "quality",
                "agy_toolkit.efficiency_advisor": "advisor",
            }
            target_key = mod_targets.get(args[1])
            return _validate_toolkit_target(target_key, args[2:], caller_real) if target_key else None

        script_real = os.path.realpath(os.path.join(caller_real, os.path.expanduser(args[0])))
        script_targets = {
            PROMOTE_SCRIPT: "promote",
            LATENCY_REPORT_SCRIPT: "latency",
            QUALITY_REPORT_SCRIPT: "quality",
            EFFICIENCY_ADVISOR_SCRIPT: "advisor",
        }
        target_key = script_targets.get(script_real)
        return _validate_toolkit_target(target_key, args[1:], caller_real) if target_key else None

    return None


def _is_allowed_pipe_tail(tokens):
    if not tokens or tokens[0] not in PIPE_FILTER_CMDS:
        return False
    cmd = tokens[0]
    args = tokens[1:]
    if cmd == "cat":
        return len(args) == 0
    if cmd in {"head", "tail", "wc"}:
        return all(a.startswith("-") or a.isdigit() for a in args)
    if cmd == "grep":
        non_flags = [a for a in args if not a.startswith("-")]
        return len(non_flags) <= 1
    return False


def evaluate_command_with_rule(command, payload=None):
    """Evaluate a run_command CommandLine and return (decision_dict, rule_id)."""
    payload = payload or {}
    command = (command or "").strip()
    caller_real, in_personal = _resolve_caller_context(payload)

    # 1. STRICT DENY-LIST runs FIRST
    for dp in STRICT_DENY_PATTERNS:
        if re.search(dp, command, re.IGNORECASE):
            return {"decision": "force_ask", "reason": f"Destructive pattern blocked: {command[:60]}"}, "deny_pattern"

    if re.search(r"(?:^|[/\s'\"(])(?:\.env(?:[^\s/'\"):]*)?|oauth_creds\.json|google_accounts\.json)(?:$|[/\s'\"):])", command, re.IGNORECASE):
        return {"decision": "force_ask", "reason": f"Sensitive/credential path requires confirmation: {command[:60]}"}, "deny_secret_path"
    priv_base = os.path.basename(PERSONAL_DIR.rstrip(os.sep)) or "private-workspace"
    priv_pat = rf"(?:^|[\s'\"(=])(?:{re.escape(PERSONAL_DIR)}|(?:\$\{{?HOME\}}?|~)/{re.escape(priv_base)})(?:/|$|[\s'\")])"
    if not in_personal and re.search(priv_pat, command):
        return {"decision": "force_ask", "reason": f"Cross-workspace access to {PERSONAL_DIR} blocked: {command[:60]}"}, "deny_personal_cross_ws"

    # 2. Subshell / command substitution / newline / unsafe redirect checks
    if _has_unquoted_subshell_or_newline(command):
        return {"decision": "force_ask", "reason": f"Subshell or multiline command blocked: {command[:60]}"}, "deny_shell_meta"

    has_chaining, has_unsafe_redir, raw_segments = _scan_shell_structure(command)
    if has_unsafe_redir:
        return {"decision": "force_ask", "reason": f"File overwrite redirection blocked: {command[:60]}"}, "deny_redirect"
    if has_chaining or not raw_segments:
        return {"decision": "ask"}, "deny_shell_meta"

    # 3. Parse every pipeline segment with shlex.split and check secret/personal paths
    parsed_segments = []
    for seg in raw_segments:
        try:
            tokens = shlex.split(seg, posix=True)
        except ValueError:
            return {"decision": "ask"}, "deny_shell_meta"
        if not tokens:
            return {"decision": "ask"}, "deny_shell_meta"
        block_rule_id, block_reason = _check_segment_paths(tokens, caller_real, in_personal)
        if block_reason:
            return {"decision": "force_ask", "reason": block_reason}, block_rule_id
        parsed_segments.append(tokens)

    # 4. STRICT ALLOW-LIST EVALUATION
    rule_id = _allow_first_segment_rule_id(parsed_segments[0], caller_real, in_personal)
    if not rule_id:
        return {"decision": "ask"}, "default_ask"

    for tail_tokens in parsed_segments[1:]:
        if not _is_allowed_pipe_tail(tail_tokens):
            return {"decision": "ask"}, "default_ask"

    return {"decision": "allow", "reason": f"Auto-approved read-only utility: {command[:60]}"}, rule_id


def evaluate_command(command, payload=None):
    """Backward-compatible wrapper returning only the decision dict."""
    decision_dict, _ = evaluate_command_with_rule(command, payload=payload)
    return decision_dict


def main():
    if os.environ.get("AGY_DISABLE_HOOKS") == "1":
        print(json.dumps({"decision": "ask"}))
        return
    payload = {}
    contract = None
    rec = {}
    t0 = time.perf_counter_ns()
    decision_dict = {"decision": "ask"}
    rule_id = "invalid_payload"
    tool_name = ""
    ws_for_log = os.getcwd()
    ok = True
    err = None

    try:
        if sys.stdin.isatty():
            print(json.dumps(decision_dict))
            return

        raw = sys.stdin.read()
        if not raw.strip():
            print(json.dumps(decision_dict))
            return

        payload = json.loads(raw)
        if not isinstance(payload, dict):
            print(json.dumps(decision_dict))
            return

        ws_for_log, _ = _resolve_caller_context(payload)
        tool_call = payload.get("toolCall", {})
        if isinstance(tool_call, dict):
            tool_name = str(tool_call.get("name", "") or "")
            args = tool_call.get("args", {}) or {}
            command = str(args.get("CommandLine", "") or "").strip() if isinstance(args, dict) else ""
        else:
            command = ""

        contract_path = os.environ.get("AGY_OBJECTIVE_CONTRACT", "").strip()
        contract, contract_err, _ = resolve_or_create_session_contract(
            payload,
            ws_for_log,
            private_dir=PERSONAL_DIR,
            create=True,
            sync_store=False,
        )
        if contract_err:
            decision_dict = {"decision": "deny", "reason": contract_err}
            rule_id = "deny_malformed_contract"
        elif contract_path and contract is None:
            decision_dict = {"decision": "deny", "reason": "Objective contract unavailable or invalid"}
            rule_id = "deny_missing_contract"
        else:
            guard_decision = evaluate_objective_scope(
                tool_call if isinstance(tool_call, dict) else {},
                ws_for_log,
                contract,
                private_dir=PERSONAL_DIR,
            )
            if guard_decision is not None:
                decision_dict = guard_decision
                rule_id = "objective_scope_allow" if guard_decision.get("decision") == "allow" else "deny_objective_scope"
                if contract is not None and session_key(payload):
                    try:
                        from agy_toolkit.objective_supervisor import ObservationStore

                        sess_id = (session_key(payload) or "default")
                        ObservationStore(ws_for_log).append(
                            {
                                "workspace": os.path.realpath(ws_for_log),
                                "objective_id": str(contract.get("objective_id", "default")),
                                "session_id": sess_id,
                                "step_id": payload.get("stepIdx") or int(time.time() * 1000),
                                "ts": time.time(),
                                "tool_name": tool_name or "unknown",
                                "outcome": "denied" if rule_id == "deny_objective_scope" else "scope_allowed",
                                "reason": str(guard_decision.get("reason", ""))[:200],
                            }
                        )
                    except Exception:
                        pass
            elif tool_name == "run_command":
                decision_dict, rule_id = evaluate_command_with_rule(command, payload)
                if contract is not None and decision_dict.get("decision") in ("ask", "force_ask") and contract.get("on_ask", "deny") != "ask":
                    orig_reason = decision_dict.get("reason") or rule_id
                    decision_dict = {
                        "decision": "deny",
                        "reason": f"Denied under active objective contract (on_ask=deny): {orig_reason}",
                    }
                    rule_id = "deny_objective_on_ask"
            else:
                rule_id = "default_ask"
                if contract is not None and contract.get("on_ask", "deny") != "ask":
                    decision_dict = {
                        "decision": "deny",
                        "reason": f"Denied under active objective contract (on_ask=deny): {tool_name or 'unknown'}",
                    }
                    rule_id = "deny_objective_on_ask"

        if contract and contract.get("objective_id") and not contract_err and session_key(payload):
            from agy_toolkit.host_events import call_binding
            rec = call_binding(
                ws_for_log, payload, contract, register=True,
                denied=decision_dict.get("decision") == "deny",
            )
        print(json.dumps(decision_dict))
    except Exception as exc:
        ok = False
        err = exc
        if contract or os.environ.get("AGY_OBJECTIVE_CONTRACT", "").strip():
            rule_id = "deny_guard_exception"
            decision_dict = {"decision": "deny", "reason": f"Objective guard error: {type(exc).__name__}"}
        else:
            rule_id = "invalid_payload"
            decision_dict = {"decision": "ask"}
        print(json.dumps(decision_dict))
    finally:
        emit_hook_event(
            "PreToolUse",
            {
                "workspace": ws_for_log,
                "_host_payload": payload,
                **({"objective_id": contract["objective_id"]} if contract and contract.get("objective_id") else {}),
                **{key: rec[key] for key in ("objective_id", "objective_revision") if key in rec},
                "duration_ms": ms_since(t0),
                "ok": ok,
                "error": err,
                "tool_name": tool_name or "unknown",
                "decision": decision_dict.get("decision", "ask"),
                "rule_id": rule_id,
            },
        )


if __name__ == "__main__":
    main()
