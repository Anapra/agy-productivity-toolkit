"""Objective Scope Guard for execution-time PreToolUse boundary enforcement."""
import json
import os
import re
import time
from typing import Any

from agy_toolkit.host_events import session_key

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
    if cleaned != raw_id or len(cleaned) > 64:
        import hashlib
        return cleaned[:31] + "_" + hashlib.sha256(raw_id.encode()).hexdigest()[:32]
    return cleaned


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


_NEW_TASK_H1_RE = re.compile(r"^#\s+(?!#)\S")
_FOLLOWUP_H1_RE = re.compile(
    r"^#\s+(?:notes?|errors?|logs?|output|trace|stack\s*trace|config(?:uration)?|follow-?up|update|status|summary|results?|diff|context)\b",
    re.IGNORECASE,
)
_NEW_TASK_PREFIX_RE = re.compile(
    r"^(?:new task|next task|switch to|now work on|separate task|unrelated task|start over|forget the previous)\b[:\s-]?",
    re.IGNORECASE,
)
_NEW_TASK_SLASH_RE = re.compile(r"^/(?:spec|plan|goal|teamwork)\b", re.IGNORECASE)


def _unwrap_user_request_text(raw: str) -> str:
    s = (raw or "").strip()
    m = re.match(r"^<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>$", s, re.DOTALL)
    return m.group(1).strip() if m else s


def _is_explicit_new_task(new_text: str, existing_contract: dict[str, Any]) -> bool:
    """Distinguish an explicit new user task from follow-ups, pasted logs, or ambiguous prompts."""
    text = _unwrap_user_request_text(new_text)
    if not text:
        return False
    prev_summary = _unwrap_user_request_text(str(existing_contract.get("objective_summary") or ""))
    if not prev_summary:
        return False

    if _NEW_TASK_PREFIX_RE.match(text) or _NEW_TASK_SLASH_RE.match(text):
        return text[:200] != prev_summary[:200]

    if _NEW_TASK_H1_RE.match(text) and not _FOLLOWUP_H1_RE.match(text):
        return text[:200] != prev_summary[:200]

    return False


def _build_task_objective_id(safe_sess: str, seq: int) -> str:
    import uuid

    return f"task_{safe_sess[:8]}_{seq:03d}_{uuid.uuid4().hex[:8]}"


def resolve_or_create_session_contract(
    payload: dict[str, Any],
    workspace_dir: str,
    *,
    private_dir: str | None = None,
    create: bool = True,
    sync_store: bool = True,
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

    raw_sess = session_key(payload)
    if not raw_sess or raw_sess.lower() == "default":
        return None, None, None
    safe_sess = _safe_session_id(raw_sess)
    if not safe_sess:
        return None, None, None

    auth_dir = _supervisor_auth_dir(workspace_dir)
    sess_contract_path = os.path.join(auth_dir, f"session_contract_{safe_sess}.json")

    from agy_toolkit.criteria_policy import request_intent
    from agy_toolkit import config
    private_dir = private_dir or config.get_private_dir()
    if _is_in_dir(os.path.realpath(workspace_dir), os.path.realpath(private_dir)):
        return None, None, None
    user_obj = _unwrap_user_request_text(_extract_trusted_user_objective(payload, workspace_dir))
    intent = request_intent(user_obj)
    now_ts = time.time()

    existing: dict[str, Any] | None = None
    prev_seq = 0
    if os.path.exists(sess_contract_path):
        loaded, err = load_objective_contract(sess_contract_path)
        if not err and loaded:
            prev_seq = int(loaded.get("task_seq") or 1)
            exp = loaded.get("expires_at")
            if exp is None or exp > now_ts:
                existing = loaded

    if (intent in {"review", "advisory", "research"} and not _NEW_TASK_PREFIX_RE.match(user_obj)
            or re.fullmatch(r"(?:hi|hello|thanks|thank you|good morning|bye)[!. ]*",user_obj,re.I)):
        return None, None, None
    if existing is not None:
        separate_request = (intent in {"implementation","troubleshooting"} and
                            re.match(r"^(?:fix|implement|diagnose|debug|refactor|create|build)\s+",user_obj,re.I)
                            and user_obj != existing.get("original_requirements"))
        if not separate_request and not _is_explicit_new_task(user_obj, existing):
            return existing, None, sess_contract_path

    if not create:
        return None, None, None

    if intent == "conversation" and not any(pattern.match(user_obj) for pattern in (
            _NEW_TASK_H1_RE, _NEW_TASK_PREFIX_RE, _NEW_TASK_SLASH_RE)):
        return None, None, None
    if not user_obj:
        return None, None, None

    targets = _resolve_trusted_workspace_targets(payload, workspace_dir, private_dir=private_dir)
    if not targets:
        return None, None, None

    next_seq = prev_seq + 1
    obj_id = _build_task_objective_id(safe_sess, next_seq)

    from agy_toolkit.criteria_policy import derive_acceptance_criteria

    ws_target = targets[0] if targets else workspace_dir
    derived = derive_acceptance_criteria(user_obj, workspace_dir=ws_target)
    contract: dict[str, Any] = {
        "schema_version": 2,
        "source": "host_session_context",
        "task_seq": next_seq,
        "objective_id": obj_id,
        "objective_summary": user_obj[:200],
        "original_requirements": user_obj,
        "request_intent": intent,
        "explicit_constraints": [line.strip() for line in user_obj.splitlines()
                                 if re.search(r"\b(?:must|never|only|without|preserve|avoid|do not|don.t)\b", line, re.I)],
        "task_type": derived["task_type"],
        "requirement_provenance": derived["requirement_provenance"],
        "criteria_readiness": derived["readiness"],
        "verification_plan": derived["verification_plan"],
        "require_live_e2e": derived["require_live_e2e"],
        "requires_authorization": derived["requires_authorization"],
        "clarification_questions": derived["clarification_questions"],
        "derived_criteria": derived["criteria"],
        "permitted_targets": targets,
        "on_ask": "ask",
        "max_redirects": 2,
        "success_criteria": [],
        "created_at": now_ts,
        "expires_at": now_ts + 12 * 3600,
    }

    try:
        import tempfile
        from agy_toolkit.miner_core import file_lock

        os.makedirs(auth_dir, exist_ok=True)
        with file_lock(sess_contract_path):
            if os.path.isfile(sess_contract_path):
                current, _ = load_objective_contract(sess_contract_path)
                if current and int(current.get("task_seq") or 1) > prev_seq:
                    if current.get("original_requirements") == user_obj:
                        return current, None, sess_contract_path
                    return None, "Concurrent objective change", sess_contract_path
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
    except OSError:
        return None, "Unable to persist objective", sess_contract_path

    if sync_store:
        try:
            sync_contract_to_outcome_store(contract, workspace_dir=ws_target, session_id=raw_sess)
        except Exception:
            return None, "Objective store unavailable", sess_contract_path

    return contract, None, sess_contract_path


def sync_contract_to_outcome_store(
    contract: dict[str, Any],
    *,
    workspace_dir: str,
    session_id: str = "",
    outcome_store: Any = None,
) -> dict[str, Any] | None:
    """Persist or bind a contract dict into the durable OutcomeStore."""
    from agy_toolkit.criteria_policy import CriteriaReadiness, derive_acceptance_criteria
    from agy_toolkit.outcome_store import ObjectiveLifecycle, OutcomeStore

    obj_id = str(contract.get("objective_id") or "").strip()
    if not obj_id:
        return None
    store = outcome_store or OutcomeStore(workspace_dir)
    existing = store.get_objective(obj_id)
    if existing is not None:
        if session_id and session_id not in existing.get("associated_sessions", []):
            return store.associate_session(obj_id, session_id)
        return existing

    reqs = str(contract.get("original_requirements") or contract.get("objective_summary") or obj_id)
    explicit_sc = contract.get("success_criteria") if isinstance(contract.get("success_criteria"), list) else None
    derived_list = contract.get("derived_criteria") if isinstance(contract.get("derived_criteria"), list) else None
    if explicit_sc:
        derived = derive_acceptance_criteria(reqs, workspace_dir=workspace_dir, explicit_criteria=explicit_sc)
    elif derived_list is not None:
        derived = {
            "task_type": contract.get("task_type", "unknown"),
            "readiness": contract.get("criteria_readiness", CriteriaReadiness.NEEDS_CRITERIA.value),
            "requirement_provenance": contract.get("requirement_provenance", "AGENT_PROPOSED"),
            "require_live_e2e": bool(contract.get("require_live_e2e", False)),
            "requires_authorization": bool(contract.get("requires_authorization", False)),
            "criteria": derived_list,
            "verification_plan": contract.get("verification_plan") or {},
        }
    else:
        derived = derive_acceptance_criteria(reqs, workspace_dir=workspace_dir)

    readiness = str(derived["readiness"])
    if readiness == CriteriaReadiness.AUTHORIZATION_REQUIRED.value:
        lc_state = ObjectiveLifecycle.BLOCKED
    elif readiness in (CriteriaReadiness.NEEDS_CRITERIA.value, CriteriaReadiness.VERIFICATION_PLAN_MISSING.value):
        lc_state = ObjectiveLifecycle.NEEDS_CRITERIA
    else:
        lc_state = ObjectiveLifecycle.ACTIVE

    return store.create_objective(
        objective_id=obj_id,
        title=str(contract.get("objective_summary") or reqs)[:240],
        original_requirements=reqs,
        explicit_constraints=list(contract.get("explicit_constraints") or []),
        requirement_provenance=str(derived["requirement_provenance"]),
        task_type=str(derived["task_type"]),
        lifecycle_state=lc_state,
        criteria_readiness=readiness,
        criteria=list(derived["criteria"]),
        verification_plan=dict(derived["verification_plan"]),
        permitted_targets=list(contract.get("permitted_targets") or [os.path.realpath(workspace_dir)]),
        max_redirects=int(contract.get("max_redirects", 2)),
        session_id=session_id,
        require_live_e2e=bool(derived["require_live_e2e"]),
        requires_authorization=bool(derived["requires_authorization"]),
        expires_at=contract.get("expires_at"),
    )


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


def _tokenize_shell_command(command: str) -> list[tuple[str, bool, bool]]:
    """Tokenize a POSIX shell command into (text, is_op, was_quoted) tuples.

    Properly separates unquoted control/redirection operators (e.g. ``;``, ``&&``,
    ``||``, ``2>``, ``&>``) from adjacent words such as ``2>/dev/null;`` while
    preserving quoted strings and backslash-escaped characters.
    Raises ValueError on unclosed quotes or trailing backslash.
    """
    tokens: list[tuple[str, bool, bool]] = []
    cur: list[str] = []
    cur_quoted = False
    has_token = False
    n = len(command)
    i = 0

    def flush_word() -> None:
        nonlocal cur, cur_quoted, has_token
        if has_token or cur:
            tokens.append(("".join(cur), False, cur_quoted))
            cur = []
            cur_quoted = False
            has_token = False

    while i < n:
        ch = command[i]
        if ch in " \t\r":
            flush_word()
            i += 1
        elif ch == "\n":
            flush_word()
            tokens.append(("\n", True, False))
            i += 1
        elif ch == "'":
            cur_quoted = True
            has_token = True
            i += 1
            end = command.find("'", i)
            if end == -1:
                raise ValueError("No closing quotation")
            cur.append(command[i:end])
            i = end + 1
        elif ch == '"':
            cur_quoted = True
            has_token = True
            i += 1
            while i < n and command[i] != '"':
                if command[i] == "\\" and i + 1 < n:
                    nxt = command[i + 1]
                    if nxt == "\n":
                        i += 2
                        continue
                    if nxt in ('"', "\\", "$", "`"):
                        cur.append(nxt)
                        i += 2
                        continue
                cur.append(command[i])
                i += 1
            if i >= n:
                raise ValueError("No closing quotation")
            i += 1
        elif ch == "\\":
            if i + 1 >= n:
                raise ValueError("No escaped character")
            nxt = command[i + 1]
            if nxt != "\n":
                cur.append(nxt)
                cur_quoted = True
                has_token = True
            i += 2
        elif ch in ("|", "&", ";", "(", ")", ">", "<"):
            # Handle multi-char operators in longest-match order
            op = ""
            for cand in ("&>>", "&&", "||", "|&", "&>", ">>", ">|", ">&", "<<", "<>", "<&", ";", "|", "&", "(", ")", ">", "<"):
                if command.startswith(cand, i):
                    op = cand
                    break
            # Attach numeric fd prefix (e.g. 2>/dev/null, 1>>out, 2>&1) when adjacent & unquoted
            is_redir_op = op in (">", ">>", ">|", ">&", "<", "<<", "<>", "<&")
            if is_redir_op and has_token and not cur_quoted and "".join(cur).isdigit():
                fd_op = "".join(cur) + op
                cur = []
                has_token = False
                tokens.append((fd_op, True, False))
            else:
                flush_word()
                tokens.append((op, True, False))
            i += len(op)
        else:
            cur.append(ch)
            has_token = True
            i += 1

    flush_word()
    return tokens


def _extract_command_write_targets(command: str) -> list[str]:
    targets: list[str] = []
    try:
        tokens = _tokenize_shell_command(command)
    except ValueError:
        # Fallback for unclosed quotes: conservative regex bounded at shell operators
        for m in re.finditer(r"(?:&?>>?|>\||>&)\s*(\"[^\"]*\"|'[^']*'|[^\s;|&()<>]+)", command):
            t = m.group(1).strip("\"'")
            if t and t != "/dev/null" and not t.startswith("&"):
                targets.append(t)
        return targets

    if not tokens:
        return targets

    _CTRL_OPS = {"|", "|&", "&&", "||", ";", "&", "(", ")", "\n"}
    _WRITE_REDIR_RE = re.compile(r"^(?:[0-9]+|&)?(?:>>?|>\||>&)$")
    _INPUT_REDIR_RE = re.compile(r"^[0-9]*(?:<<?|<>|<&)$")

    # Split into command segments on unquoted control operators
    segments: list[list[tuple[str, bool, bool]]] = []
    cur_seg: list[tuple[str, bool, bool]] = []
    for tok in tokens:
        text, is_op, _quoted = tok
        if is_op and text in _CTRL_OPS:
            if cur_seg:
                segments.append(cur_seg)
                cur_seg = []
        else:
            cur_seg.append(tok)
    if cur_seg:
        segments.append(cur_seg)

    _WRITE_CMDS_ALL = {"tee", "touch", "mkdir", "rm", "rmdir", "truncate"}
    _WRITE_CMDS_LAST = {"cp", "mv", "install", "ln"}

    for seg in segments:
        clean_seg: list[str] = []
        i = 0
        while i < len(seg):
            text, is_op, _quoted = seg[i]
            if is_op and _WRITE_REDIR_RE.match(text):
                if i + 1 < len(seg):
                    nxt_text, nxt_is_op, _ = seg[i + 1]
                    if not nxt_is_op:
                        is_fd_dup = text.endswith(">&") and (nxt_text.isdigit() or nxt_text == "-")
                        if nxt_text and nxt_text != "/dev/null" and not is_fd_dup:
                            targets.append(nxt_text)
                        i += 2
                        continue
                i += 1
                continue
            if is_op and _INPUT_REDIR_RE.match(text):
                # Consume input redirection operator and its filename/fd operand
                i += 2 if (i + 1 < len(seg) and not seg[i + 1][1]) else 1
                continue
            clean_seg.append(text)
            i += 1

        _ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
        while clean_seg:
            head_base = os.path.basename(clean_seg[0])
            if head_base in ("sudo", "env", "command"):
                clean_seg = clean_seg[1:]
                while clean_seg and clean_seg[0].startswith("-") and clean_seg[0] != "--":
                    clean_seg = clean_seg[1:]
                continue
            if _ENV_ASSIGN_RE.match(clean_seg[0]):
                clean_seg = clean_seg[1:]
                continue
            break
        if not clean_seg:
            continue

        cmd = os.path.basename(clean_seg[0])
        args_list = clean_seg[1:]
        non_flags = [t for t in args_list if not t.startswith("-")]
        if cmd in _WRITE_CMDS_ALL:
            targets.extend(non_flags)
        elif cmd in _WRITE_CMDS_LAST:
            explicit_targets: list[str] = []
            j = 0
            while j < len(args_list):
                tok = args_list[j]
                if tok in ("-t", "--target-directory") and j + 1 < len(args_list):
                    explicit_targets.append(args_list[j + 1])
                    j += 2
                    continue
                if tok.startswith("--target-directory="):
                    explicit_targets.append(tok.split("=", 1)[1])
                elif tok.startswith("-t") and len(tok) > 2:
                    explicit_targets.append(tok[2:])
                j += 1
            if explicit_targets:
                targets.extend(t for t in explicit_targets if t)
            elif len(non_flags) >= 2:
                targets.append(non_flags[-1])
        elif cmd == "sed":
            has_inplace = any(
                t == "-i" or t.startswith("-i") or t == "--in-place" or t.startswith("--in-place=")
                for t in args_list
            )
            if has_inplace:
                has_expr_flag = any(
                    t in ("-e", "-f", "--expression", "--file")
                    or t.startswith(("--expression=", "--file=", "-e", "-f"))
                    for t in args_list
                )
                sed_files: list[str] = []
                j = 0
                while j < len(args_list):
                    tok = args_list[j]
                    if tok in ("-e", "-f", "--expression", "--file"):
                        j += 2
                        continue
                    if tok.startswith("-"):
                        j += 1
                        continue
                    sed_files.append(tok)
                    j += 1
                if has_expr_flag:
                    targets.extend(sed_files)
                elif len(sed_files) >= 2:
                    targets.extend(sed_files[1:])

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
