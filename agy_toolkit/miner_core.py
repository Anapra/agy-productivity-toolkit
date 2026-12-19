#!/usr/bin/env python3
"""
Shared Mining, Canonical URI Matching, Locking, and Atomic Persistence Core.
Imported by universal_stop_miner.py, incremental_miner.py, mine_user_corrections.py,
universal_session_start.py, and promote_candidate.py.
"""
import argparse
import contextlib
import fcntl
import glob
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
import sys
from urllib.parse import unquote, urlparse

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit import config  # noqa: E402

ROOT_DIR = config.get_workspace_root()
PERSONAL_DIR = config.get_private_dir()
DB_PATH = os.path.join(config.get_cli_home(), "conversation_summaries.db")
BRAIN_DIR = os.path.join(config.get_cli_home(), "brain")

# Tuned Step 1B Correction Patterns (calibrated on 67 transcripts / 384 USER_INPUT turns)
STRICT_CORRECTION_PATTERNS = [
    ("strict_correction_prefix_v1", r"(?i)^correction:\s*(.+)"),
    ("strict_replace_with_v1", r"(?i)^replace\s+['\"]?(.+?)['\"]?\s+with\s+['\"]?(.+?)['\"]?(?:\.|$)"),
    ("strict_actually_v1", r"(?i)^actually,?\s+(?:it is|the|you|we)\s+(.+)"),
    ("strict_no_correction_v1", r"(?i)^no,?\s+(?:that is incorrect|do not|it should be)\s+(.+)"),
]

# Calibrated high-precision broadened ruleset (dropped noisy `instead of` and `\bcorrection\b`)
TUNED_CORRECTION_PATTERNS = STRICT_CORRECTION_PATTERNS + [
    ("broad_remember_never_always_v1", r"(?i)\b(?:remember this|never create|never use|always use|always type|do not create|don't create|do not write|don't write|stop creating)\b(.*)"),
    ("broad_told_earlier_v1", r"(?i)\b(?:i had told|i told you|as i said|earlier as well)\b(.*)"),
    ("broad_critique_problem_v1", r"(?i)\b(?:the biggest problem is|that is wrong|not what i|still uses)\b(.*)"),
]

# Backward-compatible alias for dry-run tooling
BROAD_CORRECTION_PATTERNS = TUNED_CORRECTION_PATTERNS

# Candidate Commit 3B speech-act detectors (kept separate from frozen `tuned`)
NEGATIVE_GUARDRAIL_V2 = (
    "broad_negative_guardrail_v2",
    r"(?i)\b(?:do not|don'?t|never)\s+(?:alter|modify|change|overwrite|create|delete|remove|touch|commit|push)\b.*",
)
PUSHBACK_QUESTION_V2 = (
    "broad_pushback_question_v2",
    r"(?i)\bwhy\s+(?:did|do|didn'?t|don'?t)\s+(?:you|u)\b.*",
)
SCOPE_CONSTRAINT_V2 = (
    "broad_scope_constraint_v2",
    r"(?i)\b(?:use only|only use)\b.*",
)

TUNED_V2_CORRECTION_PATTERNS = TUNED_CORRECTION_PATTERNS + [
    NEGATIVE_GUARDRAIL_V2,
    PUSHBACK_QUESTION_V2,
]

RULESETS = {
    "strict": STRICT_CORRECTION_PATTERNS,
    "tuned": TUNED_CORRECTION_PATTERNS,
    "tuned_v2": TUNED_V2_CORRECTION_PATTERNS,
    "tuned_v2_neg": TUNED_CORRECTION_PATTERNS + [NEGATIVE_GUARDRAIL_V2],
    "tuned_v2_pushback": TUNED_CORRECTION_PATTERNS + [PUSHBACK_QUESTION_V2],
    "tuned_v2_scope": TUNED_V2_CORRECTION_PATTERNS + [SCOPE_CONSTRAINT_V2],
}

# Credential / secret-rejection guard: never stage turns containing secrets/tokens
SECRET_INPUT_PATTERNS = [
    r"(?i)\b(?:api[_ -]?key|secret[_ -]?key|access[_ -]?token|private[_ -]?key|client[_ -]?secret)\b",
    r"(?i)\b(?:password|passwd|pwd)\s*[:=]\s*\S+",
    r"(?i)\bbearer\s+[A-Za-z0-9._\-]{12,}",
    r"\b(?:ogw_live_|sk-(?:ant-[A-Za-z0-9_\-]{12,}|[A-Za-z0-9_\-]{16,})|apify_api_[A-Za-z0-9]{12,}|AIza[A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{12,}|AKIA[0-9A-Z]{16})\b",
    r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b",
    r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s:@/]+:[^\s@/]+@[^\s/]+",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"(?i)(?:\.gemini_secrets|oauth_creds\.json|google_accounts\.json|\.env(?:\.[\w.-]+)?)\b",
]

HARD_DRAFT_PATTERNS = [
    r"^#+\s",                  # Markdown headers
    r"(?i)\bhere is (?:the|a) draft\b",
    r"(?i)\battached (?:is|are)\b",
    r"(?i)\bdear\s+[a-z]+",    # Email greetings
    r"(?i)\byang benar\b",     # Letter sign-offs
    r"(?i)\bexhibit\b",        # Legal exhibits
]

BULLET_DRAFT_PATTERN = r"^[-\*]\s"

CONTENT_DRAFT_PATTERNS = [
    HARD_DRAFT_PATTERNS[0],
    BULLET_DRAFT_PATTERN,
    *HARD_DRAFT_PATTERNS[1:],
]

DETECTOR_PRIORITY = {
    "strict_correction_prefix_v1": 1,
    "strict_replace_with_v1": 1,
    "strict_actually_v1": 1,
    "strict_no_correction_v1": 1,
    "broad_negative_guardrail_v2": 2,
    "broad_scope_constraint_v2": 3,
    "broad_remember_never_always_v1": 4,
    "broad_critique_problem_v1": 5,
    "broad_pushback_question_v2": 6,
    "broad_told_earlier_v1": 7,
}

AGENT_STEP_TYPES = {"PLANNER_RESPONSE", "ASSISTANT_RESPONSE", "GENERIC"}
SKIPPABLE_INTERMEDIATE_TYPES = {
    "LIST_DIRECTORY",
    "VIEW_FILE",
    "RUN_COMMAND",
    "GREP_SEARCH",
    "CODE_ACTION",
    "READ_URL_CONTENT",
    "SEARCH_WEB",
    "SYSTEM_MESSAGE",
    "CHECKPOINT",
    "ERROR_MESSAGE",
    "CONVERSATION_HISTORY",
}


@contextlib.contextmanager
def file_lock(target_path):
    """Acquire an exclusive advisory lock via a sibling .lock file."""
    parent = os.path.dirname(os.path.abspath(target_path))
    os.makedirs(parent, exist_ok=True)
    lock_path = f"{target_path}.lock"
    with open(lock_path, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def atomic_write_text(target_path, content):
    """Atomically replace target_path with content inside the same directory."""
    parent = os.path.dirname(os.path.abspath(target_path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", dir=parent, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def atomic_write_json(target_path, data):
    """Write JSON atomically under an exclusive file lock."""
    with file_lock(target_path):
        atomic_write_text(target_path, json.dumps(data, indent=2) + "\n")


def atomic_write_jsonl(target_path, items):
    """Write a list of dicts as JSONL atomically under an exclusive file lock."""
    lines = "".join(json.dumps(it) + "\n" for it in items)
    with file_lock(target_path):
        atomic_write_text(target_path, lines)


def parse_workspace_uris(raw_uris):
    """Parse workspace_uris from DB (JSON list or string) into canonical realpaths."""
    if not raw_uris:
        return []
    if isinstance(raw_uris, list):
        candidates = raw_uris
    elif isinstance(raw_uris, str):
        s = raw_uris.strip()
        if not s:
            return []
        try:
            parsed = json.loads(s)
            candidates = parsed if isinstance(parsed, list) else [str(parsed)]
        except Exception:
            candidates = [part.strip() for part in s.split(",") if part.strip()]
    else:
        return []

    resolved = []
    for uri in candidates:
        if not isinstance(uri, str) or not uri.strip():
            continue
        u = uri.strip()
        if u.startswith("file://"):
            parsed_u = urlparse(u)
            path = unquote(parsed_u.path)
        else:
            path = unquote(u)
        path = path.rstrip("/") or "/"
        resolved.append(os.path.realpath(path))
    return resolved


def uri_matches_workspace(raw_uris, workspace_dir):
    """Return True iff at least one parsed URI resolves to os.path.realpath(workspace_dir)."""
    ws_real = os.path.realpath(workspace_dir)
    return ws_real in parse_workspace_uris(raw_uris)


def resolve_target_workspace(payload=None):
    """Resolve the canonical workspace root from hook payload cwd/workspacePaths."""
    payload = payload or {}
    cwd = str(payload.get("cwd", "") or "").strip()
    if not cwd and payload.get("workspacePaths"):
        cwd = str(payload["workspacePaths"][0] or "").strip()
    if not cwd:
        cwd = os.getcwd()

    cwd_real = os.path.realpath(cwd)
    if "/.agents" in cwd_real:
        cwd_real = cwd_real.split("/.agents")[0] or "/"

    stop_dir = os.path.realpath(ROOT_DIR)
    curr = cwd_real
    while True:
        if os.path.isdir(os.path.join(curr, ".agents")) or os.path.isfile(os.path.join(curr, "GEMINI.md")):
            return curr
        if curr == stop_dir or curr == "/" or os.path.dirname(curr) == curr:
            break
        curr = os.path.dirname(curr)

    return cwd_real


def unwrap_user_request(raw_content):
    """Extract inner text between <USER_REQUEST> and </USER_REQUEST>, stripping metadata."""
    if not raw_content:
        return ""
    text = str(raw_content).strip()
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, re.DOTALL)
    if m:
        return m.group(1).strip()
    text = re.sub(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", "", text, flags=re.DOTALL).strip()
    return text


def infer_conversation_id(transcript_path, payload=None):
    """Extract conversation_id from payload or transcriptPath."""
    if payload:
        cid = str(payload.get("conversationId") or payload.get("conversation_id") or "").strip()
        if cid:
            return cid
    norm = os.path.normpath(transcript_path or "")
    parts = norm.split(os.sep)
    if "brain" in parts:
        idx = parts.index("brain")
        if idx + 1 < len(parts):
            return parts[idx + 1]
    return ""


def _find_prior_agent_step(steps, user_idx):
    """Walk backward skipping intermediate tool/system steps to find the prior agent turn."""
    j = user_idx - 1
    while j >= 0:
        stype = steps[j].get("type")
        if stype in AGENT_STEP_TYPES:
            return steps[j]
        if stype == "USER_INPUT":
            return None
        if stype in SKIPPABLE_INTERMEDIATE_TYPES:
            j -= 1
            continue
        j -= 1
    return None


def has_secret_content(text):
    """Return True if text matches any credential/secret pattern."""
    return bool(text) and any(re.search(sp, text) for sp in SECRET_INPUT_PATTERNS)


def normalize_for_matching(unwrapped):
    """Strip optional leading /slash-command prefix before evaluating correction rules."""
    return re.sub(r"^/[a-zA-Z0-9_-]+\s+", "", unwrapped or "")


def match_correction_patterns(unwrapped, patterns=None):
    """
    Evaluate unwrapped user text against patterns (respecting draft & secret guards).
    Returns list of (detector_id, matched_text) ordered by detector specificity.
    """
    if not unwrapped or has_secret_content(unwrapped):
        return []
    if any(re.search(dp, unwrapped, re.MULTILINE) for dp in HARD_DRAFT_PATTERNS):
        return []
    active_patterns = patterns if patterns is not None else TUNED_V2_CORRECTION_PATTERNS
    match_view = normalize_for_matching(unwrapped)
    if re.search(BULLET_DRAFT_PATTERN, unwrapped, re.MULTILINE):
        first_line = next((ln.strip() for ln in match_view.splitlines() if ln.strip()), "")
        if not first_line or re.match(BULLET_DRAFT_PATTERN, first_line) or not any(
            re.search(pat, first_line) for _, pat in active_patterns
        ):
            return []
    raw_hits = []
    for idx, (detector_id, pattern) in enumerate(active_patterns):
        match = re.search(pattern, match_view)
        if match:
            raw_hits.append((DETECTOR_PRIORITY.get(detector_id, 99), idx, detector_id, match.group(0).strip()))
    raw_hits.sort(key=lambda item: (item[0], item[1]))
    return [(det_id, m_text) for _, _, det_id, m_text in raw_hits]


DEFAULT_MIN_LEN = 15
DEFAULT_MAX_LEN = 350


def evaluate_turn_text(unwrapped, patterns=None, min_len=DEFAULT_MIN_LEN, max_len=DEFAULT_MAX_LEN):
    """
    Live & offline canonical turn gate:
    Enforces [min_len, max_len], secret rejection, draft rejection, and pattern matching.
    Returns (hits, rejected_by_secret).
    """
    if not unwrapped or len(unwrapped) < min_len or len(unwrapped) > max_len:
        return [], False
    if has_secret_content(unwrapped):
        return [], True
    hits = match_correction_patterns(unwrapped, patterns=patterns)
    return hits, False


def _excerpt_with_redaction_flag(text, max_len=160, *, preserve_tail=False):
    raw = text or ""
    if has_secret_content(raw):
        return "[REDACTED: credential/secret]", True
    compact = re.sub(r"\s+", " ", raw.strip())
    if len(compact) <= max_len:
        return compact, False
    if preserve_tail and max_len >= 80:
        head_len = max(20, (max_len - 5) // 2 - 40)
        tail_len = max(40, max_len - head_len - 5)
        return f"{compact[:head_len]} ... {compact[-tail_len:]}", False
    return compact[:max_len], False


def _excerpt(text, max_len=160, *, preserve_tail=False):
    excerpt_text, _ = _excerpt_with_redaction_flag(text, max_len=max_len, preserve_tail=preserve_tail)
    return excerpt_text


def get_workspace_conversations(workspace_dir, limit=10, db_path=DB_PATH, *, strict=False):
    """Fetch conversation IDs whose canonicalized workspace_uris match workspace_dir."""
    if not os.path.exists(db_path):
        return []
    ws_real = os.path.realpath(workspace_dir)
    base_name = os.path.basename(ws_real)
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cursor = conn.cursor()
        # Coarse SQL LIKE pre-filter, then strict canonical Python check
        query = (
            "SELECT conversation_id, workspace_uris FROM conversation_summaries "
            "WHERE workspace_uris LIKE ? ORDER BY last_modified_time DESC LIMIT ?"
        )
        rows = cursor.execute(query, (f"%{base_name}%", max(limit * 50, 1000))).fetchall()
        conn.close()
        matched = []
        for cid, raw_uris in rows:
            if uri_matches_workspace(raw_uris, ws_real):
                matched.append(cid)
                if len(matched) >= limit:
                    break
        return matched
    except Exception:
        if strict:
            raise
        return []


def get_conversation_workspace_uri(conversation_id, fallback_workspace, db_path=DB_PATH):
    """Look up canonical file:// URI for a conversation from DB or fallback."""
    if conversation_id and os.path.exists(db_path):
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            row = conn.execute(
                "SELECT workspace_uris FROM conversation_summaries WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            conn.close()
            if row:
                uris = parse_workspace_uris(row[0])
                if uris:
                    return f"file://{uris[0]}"
        except Exception:
            pass
    return f"file://{os.path.realpath(fallback_workspace)}"


def load_miner_state(workspace_dir):
    state_file = os.path.join(workspace_dir, ".agents", "staging", "miner_state.json")
    if os.path.exists(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("processed_convs"), dict):
                    return data
        except Exception:
            pass
    return {"processed_convs": {}}


def purge_foreign_conv_ids(workspace_dir, db_path=DB_PATH):
    """Remove conversation IDs from miner_state.json whose DB workspace_uris != workspace_dir."""
    if not os.path.exists(db_path):
        return 0
    ws_real = os.path.realpath(workspace_dir)
    state_file = os.path.join(ws_real, ".agents", "staging", "miner_state.json")
    if not os.path.exists(state_file):
        return 0

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        rows = conn.execute("SELECT conversation_id, workspace_uris FROM conversation_summaries").fetchall()
        conn.close()
        cid_map = {cid: raw_uris for cid, raw_uris in rows}
    except Exception:
        return 0

    with file_lock(state_file):
        state = load_miner_state(ws_real)
        processed = state.get("processed_convs", {})
        if not processed:
            return 0

        kept = {}
        removed_cids = set()
        for cid, step in processed.items():
            if cid in cid_map and not uri_matches_workspace(cid_map[cid], ws_real):
                removed_cids.add(cid)
            else:
                kept[cid] = step

        removed = len(removed_cids)
        if removed:
            state["processed_convs"] = kept
            for dict_key in ("byte_offsets", "last_agent_contents"):
                if isinstance(state.get(dict_key), dict):
                    for rcid in removed_cids:
                        state[dict_key].pop(rcid, None)
            state["purged_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            atomic_write_text(state_file, json.dumps(state, indent=2) + "\n")
        return removed


def transcript_references_private_dir(transcript_path, workspace_uri="", private_dir=None):
    """Return True if workspace_uri or an empty-workspace transcript references the private dir."""
    priv = str(private_dir if private_dir is not None else PERSONAL_DIR or "").strip()
    if priv and any(os.path.commonpath([ws,os.path.realpath(priv)]) == os.path.realpath(priv) for ws in parse_workspace_uris(workspace_uri)):
        return True
    if parse_workspace_uris(workspace_uri):
        return False
    if not transcript_path or not os.path.exists(transcript_path):
        return False
    if not priv or priv in ("/", "~"):
        return False
    priv_norm = os.path.normpath(os.path.expanduser(priv))
    priv_real = os.path.realpath(priv_norm)
    priv_candidates = {p for p in (priv_norm, priv_real) if p and p != "/"}
    priv_base = os.path.basename(priv_norm.rstrip("/"))
    patterns = [re.compile(re.escape(p) + r"(?:[/\\\"'\s,\}\]]|$)") for p in priv_candidates]
    if priv_base:
        patterns.append(re.compile(r"(?:^|[\s\"'(=:/~])/" + re.escape(priv_base) + r"(?:[/\\\"'\s,\}\]]|$)"))
        patterns.append(re.compile(r"~/" + re.escape(priv_base) + r"(?:[/\\\"'\s,\}\]]|$)"))
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                for pat in patterns:
                    if pat.search(line):
                        return True
    except Exception:
        return False
    return False


def validate_transcript_path(tp_path, allowed_roots=None):
    """Return realpath of tp_path if it exists and is inside allowed_roots, else None."""
    tp_str = str(tp_path or "").strip()
    if not tp_str or not os.path.exists(tp_str):
        return None
    if allowed_roots is None:
        roots = [config.get_cli_home()]
    elif isinstance(allowed_roots, str):
        roots = [allowed_roots]
    else:
        roots = [r for r in allowed_roots if r]
    tp_real = os.path.realpath(tp_str)
    for r in roots:
        r_real = os.path.realpath(r)
        if tp_real == r_real or tp_real.startswith(r_real + os.sep):
            return tp_real
    return None


def extract_from_transcript_with_stats(
    transcript_path,
    last_processed_step=-1,
    conversation_id="",
    workspace_uri="",
    patterns=None,
    min_len=DEFAULT_MIN_LEN,
    max_len=DEFAULT_MAX_LEN,
    start_offset=0,
    prior_agent_hint=None,
    budget_seconds=None,
    env_steps_out=None,
    allowed_root=None,
):
    """
    Incrementally scan transcript_path from start_offset for step_index > last_processed_step.
    Returns (candidates, max_step_idx, total_steps, last_user_idx, stats).
    """
    stats = {
        "lines_read": 0,
        "new_steps_delta": 0,
        "secret_rejected": 0,
        "excerpt_redacted": 0,
        "bad_lines": 0,
        "step_errors": 0,
        "end_offset": 0,
        "last_agent_content": prior_agent_hint,
        "timed_out": False,
    }
    if not transcript_path or not os.path.exists(transcript_path):
        return [], last_processed_step, 0, -1, stats
    if allowed_root is not None or os.environ.get("AGY_CLI_HOME", "").strip():
        roots = allowed_root if allowed_root is not None else config.get_cli_home()
        if validate_transcript_path(transcript_path, roots) is None:
            return [], last_processed_step, 0, -1, stats

    t_start = time.monotonic()
    active_patterns = patterns if patterns is not None else TUNED_V2_CORRECTION_PATTERNS
    cid = conversation_id or infer_conversation_id(transcript_path)
    candidates = []
    max_step = last_processed_step
    total_steps = 0
    last_user_idx = -1

    try:
        file_size = os.path.getsize(transcript_path)
        seek_offset = int(start_offset or 0)
        if seek_offset < 0 or seek_offset > file_size:
            seek_offset = 0
            stats["last_agent_content"] = None

        steps = []
        end_offset = seek_offset
        with open(transcript_path, "rb") as f:
            if seek_offset > 0:
                f.seek(seek_offset)
            while True:
                if budget_seconds is not None and (time.monotonic() - t_start) >= float(budget_seconds):
                    stats["timed_out"] = True
                    break
                pos_before = f.tell()
                raw_line = f.readline()
                if not raw_line:
                    break
                line_text = raw_line.decode("utf-8", errors="replace").strip()
                if not line_text:
                    end_offset = f.tell()
                    continue
                try:
                    parsed = json.loads(line_text)
                    if not isinstance(parsed, dict):
                        raise ValueError("JSONL line must decode to object")
                    steps.append(parsed)
                    end_offset = f.tell()
                except Exception:
                    stats["bad_lines"] += 1
                    stats["step_errors"] += 1
                    # If this is an incomplete trailing line without newline at EOF, stop before it
                    if not raw_line.endswith(b"\n") and f.tell() >= file_size:
                        break
                    end_offset = f.tell()

        stats["end_offset"] = end_offset
        total_steps = len(steps)
        stats["lines_read"] = total_steps
        last_agent_content = stats["last_agent_content"]

        for i, step in enumerate(steps):
            if budget_seconds is not None and (time.monotonic() - t_start) >= float(budget_seconds):
                stats["timed_out"] = True
                break
            step_idx = step.get("step_index", i)
            if step_idx > max_step:
                max_step = step_idx

            if step.get("type") in AGENT_STEP_TYPES:
                last_agent_content = step.get("content", "")

            if step.get("type") == "USER_INPUT":
                last_user_idx = step_idx

            if step_idx <= last_processed_step:
                continue

            stats["new_steps_delta"] += 1

            if step.get("type") != "USER_INPUT":
                continue

            prior_agent = _find_prior_agent_step(steps, i)
            if prior_agent is not None:
                prior_content = prior_agent.get("content", "")
            elif seek_offset > 0 and last_agent_content is not None:
                prior_content = last_agent_content
            else:
                continue

            unwrapped = unwrap_user_request(step.get("content", ""))
            hits, secret_rejected = evaluate_turn_text(
                unwrapped,
                patterns=active_patterns,
                min_len=min_len,
                max_len=max_len,
            )
            if secret_rejected:
                stats["secret_rejected"] += 1
                continue

            if hits:
                detector_id, matched_text = hits[0]
                excerpt_text, was_redacted = _excerpt_with_redaction_flag(prior_content)
                if was_redacted:
                    stats["excerpt_redacted"] += 1
                candidates.append(
                    {
                        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "conversation_id": cid,
                        "stepIndex": step_idx,
                        "workspace_uri": workspace_uri,
                        "turn_timestamp": step.get("created_at", ""),
                        "prior_agent_excerpt": excerpt_text,
                        "detector_id": detector_id,
                        "raw": unwrapped,
                        "matchedRule": matched_text,
                        "status": "pending_human_review",
                    }
                )
        stats["last_agent_content"] = last_agent_content
        if isinstance(env_steps_out, list):
            env_steps_out.extend(s for s in steps if s.get("step_index", -1) > last_processed_step)
    except Exception:
        pass

    return candidates, max_step, total_steps, last_user_idx, stats


def extract_from_transcript(
    transcript_path,
    last_processed_step=-1,
    conversation_id="",
    workspace_uri="",
    patterns=None,
    min_len=DEFAULT_MIN_LEN,
    max_len=DEFAULT_MAX_LEN,
):
    """Backward-compatible 4-tuple wrapper over extract_from_transcript_with_stats."""
    cands, max_step, total_steps, last_user_idx, _ = extract_from_transcript_with_stats(
        transcript_path,
        last_processed_step=last_processed_step,
        conversation_id=conversation_id,
        workspace_uri=workspace_uri,
        patterns=patterns,
        min_len=min_len,
        max_len=max_len,
    )
    return cands, max_step, total_steps, last_user_idx


def _normalize_identity_text(value):
    return re.sub(r"\s+", " ", str(value or "").strip())


def compute_procedure_fingerprint(item):
    """Return a deterministic semantic fingerprint without raw transcript or secrets."""
    ctype = str(item.get("candidate_type") or "").strip()
    tip_key = str(item.get("tip_key") or "").strip()
    proc_text = _normalize_identity_text(
        item.get("procedure") or item.get("proposed_rule") or item.get("matchedRule") or ""
    )
    pos_boundary = _normalize_identity_text(item.get("positive_boundary") or "")
    neg_boundary = _normalize_identity_text(item.get("negative_boundary") or "")
    payload = json.dumps(
        {
            "candidate_type": ctype,
            "tip_key": tip_key,
            "procedure": proc_text,
            "positive_boundary": pos_boundary,
            "negative_boundary": neg_boundary,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _dedup_key(item):
    ctype = item.get("candidate_type")
    if ctype == "env_procedure" and item.get("tip_key"):
        return ("env_procedure", str(item.get("tip_key")).strip(), compute_procedure_fingerprint(item))
    if ctype == "discovery_proposal" and item.get("tip_key"):
        return (ctype, str(item["tip_key"]).strip())
    if ctype == "efficiency_tip" and item.get("tip_key"):
        return ("efficiency_tip", str(item.get("tip_key")).strip())
    cid = str(item.get("conversation_id") or "").strip()
    step_idx = item.get("stepIndex")
    if cid and step_idx is not None:
        return ("cid_step", cid, int(step_idx))
    return ("legacy_raw", str(item.get("raw", "")).strip().lower(), step_idx)


def _merge_bounded_list(existing, incoming, *, limit=20):
    merged = list(existing or [])
    seen = set()
    deduped = []
    for item in merged + list(incoming or []):
        marker = json.dumps(item, sort_keys=True) if isinstance(item, dict) else str(item)
        if marker in seen:
            continue
        seen.add(marker)
        deduped.append(item)
    return deduped[-limit:]


def merge_pending_candidate(existing, incoming):
    """Merge bounded provenance and hit counts from an incoming pending duplicate."""
    merged = dict(existing)
    if incoming.get("procedure_fingerprint") and not merged.get("procedure_fingerprint"):
        merged["procedure_fingerprint"] = incoming["procedure_fingerprint"]
    ex_prov = existing.get("provenance")
    in_prov = incoming.get("provenance")
    if isinstance(ex_prov, dict) or isinstance(in_prov, dict):
        ex_p = dict(ex_prov) if isinstance(ex_prov, dict) else {}
        in_p = dict(in_prov) if isinstance(in_prov, dict) else {}
        ex_p["conversation_ids"] = _merge_bounded_list(
            ex_p.get("conversation_ids"), in_p.get("conversation_ids"), limit=20
        )
        ex_p["recovery_sessions"] = _merge_bounded_list(
            ex_p.get("recovery_sessions"), in_p.get("recovery_sessions"), limit=20
        )
        ex_p["sample_steps"] = _merge_bounded_list(
            ex_p.get("sample_steps"), in_p.get("sample_steps"), limit=5
        )
        first_vals = [v for v in (ex_p.get("first_seen"), in_p.get("first_seen")) if v]
        last_vals = [v for v in (ex_p.get("last_seen"), in_p.get("last_seen")) if v]
        if first_vals:
            ex_p["first_seen"] = min(first_vals)
        if last_vals:
            ex_p["last_seen"] = max(last_vals)
        merged["provenance"] = ex_p
    if "pre_promotion_hits" in existing or "pre_promotion_hits" in incoming:
        merged["pre_promotion_hits"] = max(
            int(existing.get("pre_promotion_hits", 0) or 0),
            int(incoming.get("pre_promotion_hits", 0) or 0),
        )
    if incoming.get("timestamp") and (not merged.get("timestamp") or incoming["timestamp"] > merged["timestamp"]):
        merged["timestamp"] = incoming["timestamp"]
    return merged


def append_deduped_candidates(workspace_dir, candidates):
    """Append candidates deduped by canonical semantic identity atomically under flock."""
    if not candidates:
        return 0
    staging_dir = os.path.join(workspace_dir, ".agents", "staging")
    os.makedirs(staging_dir, exist_ok=True)
    staging_file = os.path.join(staging_dir, "candidates.jsonl")

    rules_file = os.path.join(workspace_dir, ".agents", "rules", "mined_rules.md")
    promoted_tip_keys = set()
    if os.path.exists(rules_file):
        try:
            with open(rules_file, "r", encoding="utf-8") as rf:
                for m in re.finditer(r"detector:\s*([A-Za-z0-9_.:-]+)", rf.read()):
                    promoted_tip_keys.add(("efficiency_tip", m.group(1).strip()))
        except Exception:
            pass

    with file_lock(staging_file):
        existing_items = []
        existing_keys = set(promoted_tip_keys)
        existing_by_key = {}
        if os.path.exists(staging_file):
            try:
                with open(staging_file, "r", encoding="utf-8") as f:
                    for line in f:
                        if line.strip():
                            try:
                                parsed = json.loads(line)
                                idx = len(existing_items)
                                existing_items.append(parsed)
                                if parsed.get("candidate_type") == "efficiency_tip" and parsed.get("status") not in (
                                    "pending_human_review",
                                    "promoted",
                                ):
                                    continue
                                k = _dedup_key(parsed)
                                existing_keys.add(k)
                                if k not in existing_by_key or parsed.get("status") in ("promoted", "rejected"):
                                    existing_by_key[k] = idx
                            except Exception:
                                pass
            except Exception:
                pass

        new_items = []
        modified = False
        for c in candidates:
            if c.get("candidate_type") == "env_procedure" and not c.get("procedure_fingerprint"):
                c = dict(c)
                c["procedure_fingerprint"] = compute_procedure_fingerprint(c)
            k = _dedup_key(c)
            if k in existing_by_key:
                ex_idx = existing_by_key[k]
                target_items = existing_items
                target_idx = ex_idx
                if ex_idx >= len(existing_items):
                    target_items = new_items
                    target_idx = ex_idx - len(existing_items)
                ex_row = target_items[target_idx]
                if ex_row.get("status") == "pending_human_review" and c.get("status", "pending_human_review") == "pending_human_review":
                    merged_row = merge_pending_candidate(ex_row, c)
                    if merged_row != ex_row:
                        target_items[target_idx] = merged_row
                        modified = True
                continue
            if k not in existing_keys:
                existing_keys.add(k)
                existing_by_key[k] = len(existing_items) + len(new_items)
                new_items.append(c)

        if new_items or modified:
            all_items = existing_items + new_items
            content = "".join(json.dumps(it) + "\n" for it in all_items)
            atomic_write_text(staging_file, content)
            return len(new_items)

    return 0


def append_audit_log(workspace_dir, entry):
    staging_dir = os.path.join(workspace_dir, ".agents", "staging")
    os.makedirs(staging_dir, exist_ok=True)
    audit_log = os.path.join(staging_dir, "miner_audit.log")
    with file_lock(audit_log):
        with open(audit_log, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")


def update_cursor(workspace_dir, cid_to_step, byte_offsets=None, last_agent_contents=None):
    """Update shared miner_state.json cursor atomically under flock."""
    if not cid_to_step and not byte_offsets:
        return
    staging_dir = os.path.join(workspace_dir, ".agents", "staging")
    os.makedirs(staging_dir, exist_ok=True)
    state_file = os.path.join(staging_dir, "miner_state.json")
    with file_lock(state_file):
        state = load_miner_state(workspace_dir)
        processed = state.get("processed_convs", {})
        offsets = state.get("byte_offsets", {}) if isinstance(state.get("byte_offsets"), dict) else {}
        agent_hints = state.get("last_agent_contents", {}) if isinstance(state.get("last_agent_contents"), dict) else {}
        for cid, step_idx in (cid_to_step or {}).items():
            if not cid:
                continue
            prev = processed.get(cid, -1)
            if step_idx > prev:
                processed[cid] = step_idx
        for cid, off in (byte_offsets or {}).items():
            if cid and off is not None:
                offsets[cid] = int(off)
        for cid, content in (last_agent_contents or {}).items():
            if cid and content is not None:
                agent_hints[cid] = _excerpt(content, max_len=240)
        state["processed_convs"] = processed
        if offsets:
            state["byte_offsets"] = offsets
        if agent_hints:
            state["last_agent_contents"] = agent_hints
        state["last_run"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        atomic_write_text(state_file, json.dumps(state, indent=2) + "\n")


def run_stop_mine_with_stats(payload, workspace_override=None, budget_seconds=0.15):
    """Entrypoint logic for Stop hooks returning (staged_count, telemetry_stats)."""
    transcript_path = str(payload.get("transcriptPath", "") or "").strip()
    target_workspace = os.path.realpath(workspace_override) if workspace_override else resolve_target_workspace(payload)
    stop_stats = {
        "workspace": target_workspace,
        "transcript_lines_read": 0,
        "new_steps_delta": 0,
        "candidates_staged": 0,
        "secret_rejected_count": 0,
        "excerpt_redacted_count": 0,
        "timed_out": False,
    }
    if not transcript_path:
        return 0, stop_stats
    if validate_transcript_path(transcript_path, [config.get_cli_home(), target_workspace]) is None:
        return 0, stop_stats

    cid = infer_conversation_id(transcript_path, payload)
    state = load_miner_state(target_workspace)
    last_step = state.get("processed_convs", {}).get(cid, -1) if cid else -1
    start_offset = state.get("byte_offsets", {}).get(cid, 0) if cid and isinstance(state.get("byte_offsets"), dict) else 0
    prior_hint = state.get("last_agent_contents", {}).get(cid) if cid and isinstance(state.get("last_agent_contents"), dict) else None
    ws_uri = get_conversation_workspace_uri(cid, target_workspace)
    if transcript_references_private_dir(transcript_path, ws_uri):
        return 0, stop_stats

    delta_steps = []
    candidates, max_step, total_steps, last_user_idx, stats = extract_from_transcript_with_stats(
        transcript_path,
        last_processed_step=last_step,
        conversation_id=cid,
        workspace_uri=ws_uri,
        start_offset=start_offset,
        prior_agent_hint=prior_hint,
        budget_seconds=budget_seconds,
        env_steps_out=delta_steps,
        allowed_root=[config.get_cli_home(), target_workspace],
    )
    staged_count = append_deduped_candidates(target_workspace, candidates)
    env_staged = 0
    if delta_steps and not stats.get("timed_out"):
        try:
            from agy_toolkit.env_memory import process_transcript_steps

            env_res = process_transcript_steps(target_workspace, delta_steps, conversation_id=cid, root_dir=ROOT_DIR)
            env_staged = int(env_res.get("staged_count", 0))
            staged_count += env_staged
        except Exception:
            pass

    if cid and (max_step > last_step or stats.get("end_offset", 0) != start_offset):
        update_cursor(
            target_workspace,
            {cid: max_step} if max_step > last_step else {},
            byte_offsets={cid: stats.get("end_offset", 0)},
            last_agent_contents={cid: stats.get("last_agent_content")} if stats.get("last_agent_content") is not None else None,
        )

    append_audit_log(
        target_workspace,
        {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "conversationId": cid,
            "scannedFromStep": last_step,
            "totalSteps": total_steps,
            "lastStepIndex": max_step,
            "lastUserStepIndex": last_user_idx,
            "newCandidatesFound": staged_count,
            "badLines": stats.get("bad_lines", 0),
            "stepErrors": stats.get("step_errors", 0),
        },
    )
    stop_stats.update(
        {
            "transcript_lines_read": stats["lines_read"],
            "new_steps_delta": stats["new_steps_delta"],
            "candidates_staged": staged_count,
            "secret_rejected_count": stats["secret_rejected"],
            "excerpt_redacted_count": stats["excerpt_redacted"],
            "timed_out": bool(stats.get("timed_out", False)),
        }
    )
    return staged_count, stop_stats


def run_stop_mine(payload, workspace_override=None):
    """Backward-compatible wrapper returning staged_count."""
    staged_count, _ = run_stop_mine_with_stats(payload, workspace_override=workspace_override)
    return staged_count


def run_incremental_mine(workspace_dir, db_path=DB_PATH, brain_dir=BRAIN_DIR, budget_seconds=1.5):
    """
    Entrypoint logic for SessionStart incremental mining with monotonic soft budget.
    Stages candidates BEFORE updating miner_state.json. Returns (staged_count, timed_out).
    """
    t_start = time.monotonic()
    ws_real = os.path.realpath(workspace_dir)
    state = load_miner_state(ws_real)
    processed = state.get("processed_convs", {})
    byte_offsets_in = state.get("byte_offsets", {}) if isinstance(state.get("byte_offsets"), dict) else {}
    agent_hints_in = state.get("last_agent_contents", {}) if isinstance(state.get("last_agent_contents"), dict) else {}
    conv_ids = get_workspace_conversations(ws_real, db_path=db_path, strict=True)

    all_new_candidates = []
    updates = {}
    offset_updates = {}
    hint_updates = {}
    timed_out = False

    for cid in conv_ids:
        if (time.monotonic() - t_start) >= budget_seconds:
            timed_out = True
            break
        transcript_path = os.path.join(brain_dir, cid, ".system_generated", "logs", "transcript.jsonl")
        last_step = processed.get(cid, -1)
        start_offset = byte_offsets_in.get(cid, 0)
        prior_hint = agent_hints_in.get(cid)
        ws_uri = get_conversation_workspace_uri(cid, ws_real, db_path=db_path)
        if transcript_references_private_dir(transcript_path, ws_uri):
            continue
        delta_steps = []
        candidates, max_step, _, _, stats = extract_from_transcript_with_stats(
            transcript_path,
            last_processed_step=last_step,
            conversation_id=cid,
            workspace_uri=ws_uri,
            start_offset=start_offset,
            prior_agent_hint=prior_hint,
            env_steps_out=delta_steps,
        )
        if candidates:
            all_new_candidates.extend(candidates)
        if delta_steps:
            try:
                from agy_toolkit.env_memory import process_transcript_steps

                process_transcript_steps(ws_real, delta_steps, conversation_id=cid, root_dir=ROOT_DIR)
            except Exception:
                pass
        updates[cid] = max_step
        if os.path.exists(transcript_path):
            offset_updates[cid] = stats.get("end_offset", 0)
        if stats.get("last_agent_content") is not None:
            hint_updates[cid] = _excerpt(stats.get("last_agent_content"), max_len=240)

    # Stage candidates BEFORE advancing miner_state.json cursors
    staged_count = append_deduped_candidates(ws_real, all_new_candidates)

    if updates or not os.path.exists(os.path.join(ws_real, ".agents", "staging", "miner_state.json")):
        staging_dir = os.path.join(ws_real, ".agents", "staging")
        os.makedirs(staging_dir, exist_ok=True)
        state_file = os.path.join(staging_dir, "miner_state.json")
        with file_lock(state_file):
            cur_state = load_miner_state(ws_real)
            cur_proc = cur_state.get("processed_convs", {})
            cur_offs = cur_state.get("byte_offsets", {}) if isinstance(cur_state.get("byte_offsets"), dict) else {}
            cur_hints = cur_state.get("last_agent_contents", {}) if isinstance(cur_state.get("last_agent_contents"), dict) else {}
            for cid, step_idx in updates.items():
                if step_idx > cur_proc.get(cid, -1):
                    cur_proc[cid] = step_idx
            for cid, off in offset_updates.items():
                cur_offs[cid] = int(off)
            for cid, hint in hint_updates.items():
                cur_hints[cid] = hint
            cur_state["processed_convs"] = cur_proc
            if cur_offs:
                cur_state["byte_offsets"] = cur_offs
            if cur_hints:
                cur_state["last_agent_contents"] = cur_hints
            cur_state["last_run"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            atomic_write_text(state_file, json.dumps(cur_state, indent=2) + "\n")

    return staged_count, timed_out


def dry_run_all_transcripts(use_broad=False, brain_dir=BRAIN_DIR, db_path=DB_PATH):
    """Read-only scan across all transcripts in brain_dir for pattern calibration."""
    patterns = BROAD_CORRECTION_PATTERNS if use_broad else STRICT_CORRECTION_PATTERNS
    cid_to_ws = {}
    if os.path.exists(db_path):
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            for cid, raw_uris in conn.execute("SELECT conversation_id, workspace_uris FROM conversation_summaries").fetchall():
                uris = parse_workspace_uris(raw_uris)
                cid_to_ws[cid] = f"file://{uris[0]}" if uris else ""
            conn.close()
        except Exception:
            pass

    transcripts = sorted(glob.glob(os.path.join(brain_dir, "*", ".system_generated", "logs", "transcript.jsonl")))
    results = []
    for tp in transcripts:
        cid = infer_conversation_id(tp)
        ws_uri = cid_to_ws.get(cid, "")
        if transcript_references_private_dir(tp, ws_uri):
            continue
        cands, _, _, _ = extract_from_transcript(
            tp,
            last_processed_step=-1,
            conversation_id=cid,
            workspace_uri=ws_uri,
            patterns=patterns,
        )
        results.extend(cands)
    return len(transcripts), results


def main():
    parser = argparse.ArgumentParser(description="Shared Miner Core & Dry-Run Calibrator")
    parser.add_argument("--dry-run", action="store_true", help="Read-only scan across all transcripts")
    parser.add_argument("--broad", action="store_true", help="Use candidate broadened patterns during dry-run")
    args = parser.parse_args()

    if args.dry_run:
        n_files, hits = dry_run_all_transcripts(use_broad=args.broad)
        mode = "BROAD" if args.broad else "STRICT"
        print(f"DRY-RUN ({mode}): scanned {n_files} transcripts | matches={len(hits)}")
        for idx, h in enumerate(hits, 1):
            print(f"  [{idx}] cid={h['conversation_id'][:8]} step={h['stepIndex']} ws={h['workspace_uri']} det={h['detector_id']}")
            print(f"      raw={h['raw']}")
            print(f"      matched={h['matchedRule']}")
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
