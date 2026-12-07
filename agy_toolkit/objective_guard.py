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
        return None, f"Objective contract not found: {path}"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:
        return None, f"Malformed objective contract: {exc}"

    if not isinstance(data, dict):
        return None, "Malformed objective contract: root must be a JSON object"
    permitted = data.get("permitted_targets")
    if not isinstance(permitted, list) or not permitted or not all(isinstance(p, str) and p.strip() for p in permitted):
        return None, "Malformed objective contract: permitted_targets must be a non-empty list of strings"
    expires_at = data.get("expires_at")
    if expires_at is not None and (isinstance(expires_at, bool) or not isinstance(expires_at, (int, float))):
        return None, "Malformed objective contract: expires_at must be a number"
    on_ask = data.get("on_ask")
    if on_ask is not None and on_ask not in ("deny", "ask"):
        return None, "Malformed objective contract: on_ask must be 'deny' or 'ask'"
    return data, None


def _safe_session_id(raw_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", str(raw_id or "").strip())
    return cleaned[:64]


def _supervisor_auth_dir(workspace_dir: str) -> str:
    import hashlib

    ws_real = os.path.realpath(workspace_dir)
    ws_hash = hashlib.sha256(ws_real.encode("utf-8")).hexdigest()[:16]
    base_dir = os.environ.get("AGY_SUPERVISOR_STATE_DIR", "").strip() or os.path.expanduser(
        "~/.local/share/agy-toolkit/supervisor"
    )
    return os.path.join(base_dir, ws_hash)


def _extract_trusted_user_objective(payload: dict[str, Any], workspace_dir: str) -> str:
    """Extract user-originated objective text from host payload or host user transcript records only."""
    direct = str(payload.get("lastUserInput") or "").strip()
    if direct:
        return direct

    tp_path = str(payload.get("transcriptPath") or "").strip()
    if not tp_path:
        return ""
    try:
        from agy_toolkit import config
        from agy_toolkit.miner_core import validate_transcript_path

        tp_real = validate_transcript_path(tp_path, [config.get_cli_home(), os.path.realpath(workspace_dir)])
        if not tp_real or not os.path.isfile(tp_real):
            return ""
        file_size = os.path.getsize(tp_real)
        last_user = ""
        with open(tp_real, "r", encoding="utf-8") as fh:
            if file_size > 65536:
                fh.seek(file_size - 65536)
                fh.readline()
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict) and rec.get("type") in ("USER_INPUT", "user"):
                    txt = str(rec.get("content") or rec.get("text") or "").strip()
                    if not txt and isinstance(rec.get("userInput"), dict):
                        txt = str(rec["userInput"].get("userResponse") or "").strip()
                    if txt:
                        last_user = txt
        return last_user
    except Exception:
        return ""


def _resolve_trusted_workspace_targets(
    payload: dict[str, Any], workspace_dir: str, private_dir: str | None = None
) -> list[str]:
    priv_real = os.path.realpath(os.path.expanduser(private_dir)) if private_dir else None
    raw_paths = payload.get("workspacePaths")
    candidates: list[str] = []
    if isinstance(raw_paths, list) and raw_paths:
        for p in raw_paths:
            if isinstance(p, str) and p.strip():
                candidates.append(p.strip())
    elif isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
        candidates.append(payload["cwd"].strip())
    elif workspace_dir:
        candidates.append(workspace_dir)

    targets: list[str] = []
    for raw in candidates:
        real = os.path.realpath(os.path.expanduser(raw))
        if real == "/" or not os.path.isdir(real):
            continue
        if priv_real and (real == priv_real or real.startswith(priv_real + os.sep)):
            continue
        if real not in targets:
            targets.append(real)
    return targets


_NEW_TASK_HEADING_RE = re.compile(r"^#{1,3}\s+\S")
_NEW_TASK_PREFIX_RE = re.compile(
    r"^(?:new task|next task|switch to|now work on|separate task|unrelated task|start over|forget the previous)\b[:\s-]?",
    re.IGNORECASE,
)
_NEW_TASK_SLASH_RE = re.compile(r"^/(?:spec|plan|goal|teamwork)\b", re.IGNORECASE)
_CONTINUATION_PREFIX_RE = re.compile(
    r"^(?:also|and|now|please|can you|could you|why|what about|check|fix|run|re-?run|update|try|approved|yes|ok|okay|continue|proceed)\b",
    re.IGNORECASE,
)


def _token_set(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9_]{4,}", text.lower())}


def _is_explicit_new_task(new_text: str, existing_contract: dict[str, Any]) -> bool:
    """Distinguish an explicit new user task from ordinary follow-ups or ambiguous prompts."""
    text = new_text.strip()
    if not text:
        return False
    prev_summary = str(existing_contract.get("objective_summary") or "").strip()
    if not prev_summary or text[:200] == prev_summary:
        return False

    if _NEW_TASK_HEADING_RE.match(text) or _NEW_TASK_PREFIX_RE.match(text) or _NEW_TASK_SLASH_RE.match(text):
        return True

    # Short follow-ups or continuation-phrased turns stay bound to the current task
    if len(text) < 120 or _CONTINUATION_PREFIX_RE.match(text):
        return False

    new_tokens = _token_set(text[:400])
    prev_tokens = _token_set(prev_summary)
    if not new_tokens or not prev_tokens:
        return False
    overlap = len(new_tokens & prev_tokens) / max(1, len(new_tokens | prev_tokens))
    return overlap < 0.15


def _build_task_objective_id(safe_sess: str, user_obj: str, host_task_id: str = "", refresh_nonce: str = "") -> str:
    import hashlib

    if host_task_id:
        return f"req_{_safe_session_id(host_task_id)[:24]}"
    digest_src = f"{user_obj}\n{refresh_nonce}" if refresh_nonce else user_obj
    task_hash = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:10]
    return f"task_{safe_sess[:8]}_{task_hash}"


def resolve_or_create_session_contract(
    payload: dict[str, Any],
    workspace_dir: str,
    *,
    private_dir: str | None = None,
    create: bool = True,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Resolve explicit AGY_OBJECTIVE_CONTRACT or a task-scoped contract from trusted host context.

    Returns (contract_dict, error_message, contract_path).
    Remains inert (None, None, None) if no explicit contract and no reliable trusted context exist.
    """
    explicit_path = os.environ.get("AGY_OBJECTIVE_CONTRACT", "").strip()
    if explicit_path:
        contract, err = load_objective_contract(explicit_path)
        return contract, err, explicit_path

    if not isinstance(payload, dict):
        return None, None, None

    raw_sess = str(payload.get("conversationId") or payload.get("sessionId") or "").strip()
    if not raw_sess or raw_sess.lower() == "default":
        return None, None, None
    safe_sess = _safe_session_id(raw_sess)
    if not safe_sess:
        return None, None, None

    auth_dir = _supervisor_auth_dir(workspace_dir)
    sess_contract_path = os.path.join(auth_dir, f"session_contract_{safe_sess}.json")

    host_task_id = str(payload.get("taskId") or payload.get("requestId") or payload.get("turnId") or "").strip()
    user_obj = _extract_trusted_user_objective(payload, workspace_dir)
    now_ts = time.time()

    existing: dict[str, Any] | None = None
    existing_expired = False
    if os.path.exists(sess_contract_path):
        loaded, err = load_objective_contract(sess_contract_path)
        if not err and loaded:
            exp = loaded.get("expires_at")
            if exp is not None and exp <= now_ts:
                existing_expired = True
            else:
                existing = loaded

    if existing is not None:
        # Preserve existing task contract on follow-ups or ambiguous boundaries
        same_host_task = bool(host_task_id and existing.get("host_task_id") == host_task_id)
        new_host_task = bool(host_task_id and existing.get("host_task_id") and existing.get("host_task_id") != host_task_id)
        if same_host_task or (not new_host_task and not _is_explicit_new_task(user_obj, existing)):
            return existing, None, sess_contract_path

    if not create:
        return (existing, None, sess_contract_path) if existing is not None else (None, None, None)

    if not user_obj:
        return None, None, None

    targets = _resolve_trusted_workspace_targets(payload, workspace_dir, private_dir=private_dir)
    if not targets:
        return None, None, None

    refresh_nonce = f"{now_ts:.6f}" if existing_expired else ""
    obj_id = _build_task_objective_id(safe_sess, user_obj, host_task_id=host_task_id, refresh_nonce=refresh_nonce)
    contract: dict[str, Any] = {
        "schema_version": 1,
        "source": "host_session_context",
        "objective_id": obj_id,
        "objective_summary": user_obj[:200],
        "permitted_targets": targets,
        "on_ask": "ask",
        "max_redirects": 2,
        "success_criteria": [],
        "created_at": now_ts,
        "expires_at": now_ts + 12 * 3600,
    }
    if host_task_id:
        contract["host_task_id"] = host_task_id

    try:
        import tempfile
        from agy_toolkit.miner_core import file_lock

        os.makedirs(auth_dir, exist_ok=True)
        with file_lock(sess_contract_path):
            fd, tmp_path = tempfile.mkstemp(prefix=".sc_", dir=auth_dir, text=True)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(contract, fh, indent=2)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, sess_contract_path)
            except Exception:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
                raise
    except Exception:
        return None, None, None

    return contract, None, sess_contract_path


def _resolve_path(raw_path: str, cwd: str) -> str:
    p = os.path.expanduser(raw_path)
    if not os.path.isabs(p):
        p = os.path.join(cwd, p)
    return os.path.realpath(p)


def _is_secret_path(target_real: str) -> bool:
    base = os.path.basename(target_real)
    return any(re.match(pat, base, re.IGNORECASE) for pat in SECRET_BASENAME_PATTERNS)


def _is_supervisor_state_path(target_real: str, cwd: str) -> bool:
    ws_real = os.path.realpath(cwd)
    for rel in (os.path.join(".agy", "supervisor"), ".antigravitycli"):
        prot_dir = os.path.realpath(os.path.join(ws_real, rel))
        if target_real == prot_dir or target_real.startswith(prot_dir + os.sep):
            return True
    ext_sup = os.environ.get("AGY_SUPERVISOR_STATE_DIR", "").strip()
    sup_root = os.path.realpath(ext_sup) if ext_sup else os.path.realpath(os.path.expanduser("~/.local/share/agy-toolkit/supervisor"))
    if target_real == sup_root or target_real.startswith(sup_root + os.sep):
        return True
    contract_env = os.environ.get("AGY_OBJECTIVE_CONTRACT", "").strip()
    if contract_env:
        contract_real = os.path.realpath(contract_env)
        if target_real == contract_real:
            return True
    return False


def _is_in_dir(target_real: str, directory: str) -> bool:
    dir_real = os.path.realpath(directory)
    return target_real == dir_real or target_real.startswith(dir_real + os.sep)


_WRITE_TOOL_NAMES = {
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
}


def _extract_write_tool_paths(args: dict[str, Any]) -> list[str] | None:
    if "Paths" in args:
        paths = args.get("Paths")
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p.strip() for p in paths):
            return None
        return [p.strip() for p in paths]
    for key in ("Path", "TargetFile", "AbsolutePath", "file_path", "path"):
        raw_path = args.get(key)
        if isinstance(raw_path, str) and raw_path.strip():
            return [raw_path.strip()]
    return None


def _extract_command_write_targets(command: str) -> list[str]:
    targets: list[str] = []
    try:
        lexer = shlex.shlex(command, posix=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        # Fallback for unclosed quotes: conservative regex
        for m in re.finditer(r"(?:>>?)\s*(\S+)", command):
            t = m.group(1).strip("\"'")
            if t and t != "/dev/null" and not t.startswith("&"):
                targets.append(t)
        return targets

    if not tokens:
        return targets

    # Split into segments on |, &&, ||, ;
    segments: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok in ("|", "&&", "||", ";"):
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append(cur)

    _REDIR_OPS = {">", ">>", "1>", "1>>", "2>", "2>>", "&>", "&>>"}
    _WRITE_CMDS_ALL = {"tee", "touch", "mkdir", "rm", "rmdir", "truncate"}
    _WRITE_CMDS_LAST = {"cp", "mv", "install", "ln"}

    for seg in segments:
        clean_seg: list[str] = []
        i = 0
        while i < len(seg):
            tok = seg[i]
            if tok in _REDIR_OPS:
                if i + 1 < len(seg):
                    t = seg[i + 1]
                    if t != "/dev/null" and not t.startswith("&"):
                        targets.append(t)
                    i += 2
                    continue
            elif tok.startswith((">", ">>", "1>", "2>", "&>")) and not re.match(r"^[0-9&]*>&[0-9]+$", tok):
                t = re.sub(r"^[0-9&]*>>?", "", tok)
                if t and t != "/dev/null" and not t.startswith("&"):
                    targets.append(t)
                i += 1
                continue
            elif re.match(r"^[0-9&]*>&[0-9]+$", tok):
                i += 1
                continue
            clean_seg.append(tok)
            i += 1

        while clean_seg and os.path.basename(clean_seg[0]) in ("sudo", "env", "command"):
            clean_seg = clean_seg[1:]
        if not clean_seg:
            continue

        cmd = os.path.basename(clean_seg[0])
        non_flags = [t for t in clean_seg[1:] if not t.startswith("-")]
        if cmd in _WRITE_CMDS_ALL:
            targets.extend(non_flags)
        elif cmd in _WRITE_CMDS_LAST and len(non_flags) >= 2:
            targets.append(non_flags[-1])
        elif cmd == "sed":
            has_inplace = any(t == "-i" or t.startswith("-i") or t == "--in-place" for t in clean_seg[1:])
            if has_inplace and len(non_flags) >= 2:
                targets.append(non_flags[-1])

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

    if name in _WRITE_TOOL_NAMES:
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
