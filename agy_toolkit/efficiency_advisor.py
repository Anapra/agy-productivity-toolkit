#!/usr/bin/env python3
"""
Proactive Efficiency & Capability Advisor (Zero-LLM, Deterministic, Stdlib-Only).

Maintains a hash-gated local capability cache for `agy`, evaluates 4 deterministic
efficiency/capability detectors from telemetry (`hooks.jsonl`) and workspace transcripts,
and stages human-supervised `efficiency_tip` candidates into `.agents/staging/candidates.jsonl`
with a 30-day rejection cooldown in `.agents/staging/dismissed_tips.json`.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit import config  # noqa: E402
from agy_toolkit.hook_telemetry import sanitize_workspace_name  # noqa: E402
from agy_toolkit.miner_core import (  # noqa: E402
    BRAIN_DIR,
    DB_PATH,
    ROOT_DIR,
    atomic_write_json,
    append_deduped_candidates,
    file_lock,
    get_workspace_conversations,
    has_secret_content,
    match_correction_patterns,
    unwrap_user_request,
)
from agy_toolkit.rule_registry import (  # noqa: E402
    content_tokens,
    find_redundant_matches,
    overlap_metrics,
    parse_retired_rules,
)

CAPABILITY_CACHE_PATH = os.path.join(config.get_telemetry_dir(), "capability_cache.json")
TELEMETRY_PATH = os.path.join(config.get_telemetry_dir(), "hooks.jsonl")
BUILTIN_SKILLS_DIR = os.path.expanduser("~/.gemini/antigravity-cli/builtin/skills")

CAPABILITY_TTL_SECONDS = 24 * 3600
AGY_VERSION_TIMEOUT_SECONDS = 3.0
AGY_HELP_TIMEOUT_SECONDS = 5.0
AGY_MODELS_TIMEOUT_SECONDS = 15.0
STOP_THROTTLE_SECONDS = 15 * 60
STOP_THROTTLE_STEPS = 10
COOLDOWN_DAYS = 30

FRICTION_WINDOW_DAYS = 7
FRICTION_MIN_EVENTS = 10
FRICTION_RATIO_THRESHOLD = 0.25

SEQUENTIAL_BATCH_MIN_STEPS = 5
SEQUENTIAL_BATCH_MIN_DIRS = 3

REPEATED_PROMPT_MIN_CONVS = 3
REPEATED_PROMPT_JACCARD = 0.50

SEQUENTIAL_TOOL_NAMES = frozenset({"read_file", "edit_file", "write_file", "run_command"})
PARALLEL_TOOL_NAMES = frozenset({"invoke_subagent", "run_workflow", "swarm"})


def _default_cmd_runner(argv: list[str], timeout: float = 2.0) -> tuple[int, str, str]:
    try:
        res = subprocess.run(argv, shell=False, capture_output=True, text=True, timeout=timeout)
        return res.returncode, (res.stdout or "").strip(), (res.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as exc:
        return 1, "", str(exc)


def _parse_iso_utc(ts_str: str | None) -> datetime | None:
    s = (ts_str or "").strip()
    if not s:
        return None
    try:
        iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(iso_s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _scan_builtin_skills(skills_dir: str = BUILTIN_SKILLS_DIR) -> tuple[list[dict[str, Any]], str]:
    if not skills_dir or not os.path.isdir(skills_dir):
        return [], ""
    entries: list[dict[str, Any]] = []
    sig_parts: list[str] = []
    for entry in sorted(os.listdir(skills_dir)):
        skill_md = os.path.join(skills_dir, entry, "SKILL.md")
        if not os.path.isfile(skill_md):
            continue
        try:
            st = os.stat(skill_md)
            sig_parts.append(f"{entry}:{int(st.st_mtime)}:{st.st_size}")
            name = entry
            desc = ""
            with open(skill_md, "rb") as f:
                raw_bytes = f.read()
            head = raw_bytes[:2048].decode("utf-8", errors="replace")
            rev = hashlib.sha256(raw_bytes).hexdigest()[:12]
            fm = re.match(r"\A---\s*\n(.*?)\n---", head, re.DOTALL)
            if fm:
                fm_text = fm.group(1)
                nm = re.search(r"(?m)^name:\s*(.+)$", fm_text)
                dm = re.search(r"(?m)^description:\s*(.+)$", fm_text)
                if nm:
                    name = nm.group(1).strip().strip("\"'")
                if dm:
                    desc = dm.group(1).strip().strip("\"'")
            entries.append({
                "dir": entry,
                "name": name,
                "description": desc[:160],
                "scope": "global",
                "source": "builtin",
                "revision": rev,
                "approval": "builtin",
            })
        except Exception:
            continue
    return entries, "|".join(sig_parts)


def _parse_help_capabilities(help_text: str) -> dict[str, list[str]]:
    flags = sorted(set(re.findall(r"(?m)^\s+(--[a-zA-Z0-9-]+)\b", help_text or "")))
    subcommands: list[str] = []
    in_sub = False
    for line in (help_text or "").splitlines():
        if line.strip().startswith("Available subcommands:"):
            in_sub = True
            continue
        if in_sub:
            m = re.match(r"^\s{2}([a-zA-Z0-9-]+)\s+", line)
            if m:
                subcommands.append(m.group(1))
    return {"flags": flags, "subcommands": sorted(set(subcommands))}


def _parse_models_output(models_text: str) -> list[str]:
    models: list[str] = []
    for raw_line in (models_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # Skip glog/diagnostic/stacktrace and table border/header lines
        if re.match(r"^[IWEF]\d{4}\s", line) or line.startswith(("ERROR:", "Failed ", "-- ", "| google3/", "| \t", "Wraps:", "Error ", "+-")):
            continue
        if line.lower().startswith(("model", "id ", "name ", "---", "===", "available ")):
            continue
        # Extract model slugs from table columns or plain lines (must contain a hyphen, excluding flags/dates)
        cleaned = re.sub(r"[│|]", " ", line.lstrip("*-• "))
        for raw_tok in re.split(r"[\s,]+", cleaned):
            tok = raw_tok.strip().strip("`\"'()[]")
            if not tok or tok.startswith("-") or re.match(r"^\d{4}-\d{2}-\d{2}$", tok):
                continue
            if re.match(r"^[a-z][a-z0-9._-]*-[a-z0-9._-]+$", tok):
                models.append(tok)
                break
    return sorted(set(models))


def migrate_capability_cache(data: dict[str, Any]) -> dict[str, Any]:
    """Ensure capability entries carry scope/source/revision/approval without manufacturing provenance."""
    if not isinstance(data, dict):
        return {}
    skills = data.get("builtin_skills")
    if isinstance(skills, list):
        migrated_skills = []
        for sk in skills:
            if not isinstance(sk, dict):
                continue
            item = dict(sk)
            item.setdefault("scope", "unknown")
            item.setdefault("source", "unknown")
            item.setdefault("revision", "unknown")
            item.setdefault("approval", "unknown")
            migrated_skills.append(item)
        data["builtin_skills"] = migrated_skills
    return data


def load_capability_cache(cache_path: str = CAPABILITY_CACHE_PATH) -> dict[str, Any]:
    if not cache_path or not os.path.exists(cache_path):
        return {}
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return migrate_capability_cache(data) if isinstance(data, dict) else {}
    except Exception:
        return {}


def is_model_available(model_name: str, cache: dict[str, Any] | None) -> bool:
    if not cache or not model_name:
        return False
    avail = {str(m).strip().lower() for m in cache.get("available_models", []) if m}
    return model_name.strip().lower() in avail


def is_feature_available(feature_name: str, cache: dict[str, Any] | None) -> bool:
    if not cache or not feature_name:
        return False
    target = feature_name.strip().lower()
    subcmds = {str(s).strip().lower() for s in cache.get("subcommands", [])}
    flags = {str(f).strip().lower() for f in cache.get("flags", [])}
    skills = set()
    for sk in cache.get("builtin_skills", []):
        if isinstance(sk, dict):
            skills.add(str(sk.get("dir", "")).strip().lower())
            skills.add(str(sk.get("name", "")).strip().lower())
    return target in subcmds or target in flags or target in skills


def sync_agy_capabilities(
    *,
    cache_path: str = CAPABILITY_CACHE_PATH,
    builtin_skills_dir: str = BUILTIN_SKILLS_DIR,
    force: bool = False,
    write_cache: bool = True,
    allow_cli_sync: bool = True,
    ttl_seconds: int = CAPABILITY_TTL_SECONDS,
    now_utc: datetime | None = None,
    cmd_runner: Callable[[list[str], float], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """
    Sync local `agy` CLI version, available models, flags, and builtin skills into
    capability_cache.json, refreshing ONLY when version/models/skills change or TTL expires.
    When `allow_cli_sync=False`, returns the cached capability state without spawning `agy`.
    """
    now = now_utc or datetime.now(timezone.utc)
    prev = load_capability_cache(cache_path)
    if not allow_cli_sync and not force:
        return prev
    runner = cmd_runner or _default_cmd_runner

    rc_ver, out_ver, _ = runner(["agy", "--version"], AGY_VERSION_TIMEOUT_SECONDS)
    agy_version = out_ver.splitlines()[0].strip() if rc_ver == 0 and out_ver else str(prev.get("agy_version", ""))

    skills, skills_sig = _scan_builtin_skills(builtin_skills_dir)
    last_sync_dt = _parse_iso_utc(prev.get("last_synced_at"))
    ttl_expired = last_sync_dt is None or (now - last_sync_dt).total_seconds() >= ttl_seconds
    version_changed = bool(agy_version) and agy_version != prev.get("agy_version", "")
    skills_changed = skills_sig != prev.get("skills_signature", "")

    if prev and not force and not version_changed and not ttl_expired and not skills_changed:
        return prev

    # Refresh help if version changed or missing
    if force or version_changed or not prev.get("subcommands"):
        rc_help, out_help, err_help = runner(["agy", "--help"], AGY_HELP_TIMEOUT_SECONDS)
        help_text = out_help or err_help
        parsed_help = _parse_help_capabilities(help_text) if rc_help in (0, 2) and help_text else {
            "flags": list(prev.get("flags", [])),
            "subcommands": list(prev.get("subcommands", [])),
        }
    else:
        parsed_help = {
            "flags": list(prev.get("flags", [])),
            "subcommands": list(prev.get("subcommands", [])),
        }

    # Refresh `agy models` only on version change, TTL expiry, or force
    prev_models = list(prev.get("available_models", []))
    models_sync_ok = bool(prev.get("models_sync_ok", False))
    models_sync_error = str(prev.get("models_sync_error", ""))
    available_models = prev_models
    models_raw_hash = str(prev.get("models_hash", ""))

    if force or version_changed or ttl_expired or "available_models" not in prev:
        rc_mod, out_mod, err_mod = runner(["agy", "models"], AGY_MODELS_TIMEOUT_SECONDS)
        parsed_models = _parse_models_output(out_mod) if rc_mod == 0 and out_mod else []
        if rc_mod == 0 and parsed_models:
            available_models = parsed_models
            models_sync_ok = True
            models_sync_error = ""
            models_raw_hash = hashlib.sha256(out_mod.encode("utf-8")).hexdigest()[:16]
        else:
            models_sync_ok = False
            models_sync_error = (
                err_mod
                or out_mod
                or (f"agy models exited with code {rc_mod}" if rc_mod != 0 else "agy models returned 0 parseable models")
            ).strip()[:240]

    fp_input = f"{agy_version}|{models_raw_hash}|{skills_sig}|{','.join(parsed_help['subcommands'])}"
    fingerprint = hashlib.sha256(fp_input.encode("utf-8")).hexdigest()[:20]

    # Detect newly unlocked and removed models/version relative to prior cache
    prev_model_set = {m.lower() for m in prev_models}
    avail_model_set = {m.lower() for m in available_models}
    newly_unlocked_models = [m for m in available_models if m.lower() not in prev_model_set] if prev_models else []
    removed_models = [m for m in prev_models if m.lower() not in avail_model_set] if (prev_models and available_models) else []
    newly_unlocked_version = agy_version if (prev.get("agy_version") and version_changed) else str(prev.get("newly_unlocked_version", ""))
    if not newly_unlocked_models:
        newly_unlocked_models = [
            m for m in prev.get("newly_unlocked_models", [])
            if m.lower() in avail_model_set
        ]
    if not removed_models and not available_models:
        removed_models = list(prev.get("removed_models", []))

    cache = {
        "agy_version": agy_version,
        "previous_version": prev.get("agy_version", "") if version_changed else prev.get("previous_version", ""),
        "newly_unlocked_version": newly_unlocked_version,
        "available_models": available_models,
        "previous_models": prev_models if (newly_unlocked_models or removed_models) else prev.get("previous_models", []),
        "newly_unlocked_models": newly_unlocked_models,
        "removed_models": removed_models,
        "models_sync_ok": models_sync_ok,
        "models_sync_error": models_sync_error,
        "models_hash": models_raw_hash,
        "flags": parsed_help["flags"],
        "subcommands": parsed_help["subcommands"],
        "builtin_skills": skills,
        "skills_signature": skills_sig,
        "fingerprint": fingerprint,
        "last_synced_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    if write_cache and (
        force
        or fingerprint != prev.get("fingerprint")
        or models_sync_ok != prev.get("models_sync_ok")
        or models_sync_error != prev.get("models_sync_error")
        or not os.path.exists(cache_path)
        or ttl_expired
    ):
        try:
            os.makedirs(os.path.dirname(os.path.abspath(cache_path)), mode=0o700, exist_ok=True)
            atomic_write_json(cache_path, cache)
            os.chmod(cache_path, 0o600)
        except OSError:
            pass

    return cache


def dismissed_tips_path(workspace_dir: str) -> str:
    return os.path.join(os.path.realpath(workspace_dir), ".agents", "staging", "dismissed_tips.json")


def load_dismissed_tips(workspace_dir: str) -> dict[str, Any]:
    dpath = dismissed_tips_path(workspace_dir)
    if not os.path.exists(dpath):
        return {}
    try:
        with open(dpath, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def is_tip_cooled_down(tip_key: str, dismissed: dict[str, Any], now_utc: datetime | None = None) -> bool:
    if not tip_key or tip_key not in dismissed:
        return False
    entry = dismissed.get(tip_key)
    if not isinstance(entry, dict):
        return False
    until_dt = _parse_iso_utc(entry.get("cooldown_until"))
    if until_dt is None:
        return False
    now = now_utc or datetime.now(timezone.utc)
    return now < until_dt


def record_dismissed_tip(
    workspace_dir: str,
    candidate: dict[str, Any],
    reason: str = "unspecified",
    *,
    cooldown_days: int = COOLDOWN_DAYS,
    now_utc: datetime | None = None,
) -> None:
    tip_key = str(candidate.get("tip_key") or candidate.get("detector_id") or "").strip()
    if not tip_key:
        return
    now = now_utc or datetime.now(timezone.utc)
    until = now + timedelta(days=cooldown_days)
    dpath = dismissed_tips_path(workspace_dir)
    with file_lock(dpath):
        data = load_dismissed_tips(workspace_dir)
        data[tip_key] = {
            "detector_id": str(candidate.get("detector_id") or ""),
            "rejected_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "cooldown_until": until.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "reason": reason,
        }
        os.makedirs(os.path.dirname(dpath), exist_ok=True)
        with open(dpath, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")


def _make_tip(
    *,
    tip_key: str,
    detector_id: str,
    summary: str,
    proposed_rule: str,
    evidence: str,
    workspace_dir: str,
    skill_name: str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    now = now_utc or datetime.now(timezone.utc)
    ws_real = os.path.realpath(workspace_dir)
    tip: dict[str, Any] = {
        "timestamp": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "candidate_type": "efficiency_tip",
        "tip_key": tip_key,
        "detector_id": detector_id,
        "workspace_uri": f"file://{ws_real}",
        "matchedRule": summary,
        "proposed_rule": proposed_rule,
        "evidence": evidence,
        "raw": f"{summary} ({evidence})",
        "status": "pending_human_review",
    }
    if skill_name:
        tip["skill_name"] = skill_name
    return tip


def detect_prompt_friction(
    workspace_dir: str,
    *,
    telemetry_path: str = TELEMETRY_PATH,
    now_utc: datetime | None = None,
    window_days: int = FRICTION_WINDOW_DAYS,
    min_events: int = FRICTION_MIN_EVENTS,
    ratio_threshold: float = FRICTION_RATIO_THRESHOLD,
) -> list[dict[str, Any]]:
    """Detector 1: Flag >25% PreToolUse prompt friction from deny_shell_meta or default_ask in last 7d."""
    if not telemetry_path or not os.path.exists(telemetry_path):
        return []
    now = now_utc or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=window_days)
    ws_name = sanitize_workspace_name(workspace_dir)

    total = 0
    rule_counts: Counter[str] = Counter()
    try:
        with open(telemetry_path, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if ev.get("hook") != "PreToolUse" or ev.get("workspace") != ws_name:
                    continue
                ev_dt = _parse_iso_utc(ev.get("ts"))
                if ev_dt is None or ev_dt < cutoff:
                    continue
                total += 1
                rid = str(ev.get("rule_id") or "")
                if rid in ("deny_shell_meta", "default_ask"):
                    rule_counts[rid] += 1
    except Exception:
        return []

    friction = rule_counts["deny_shell_meta"] + rule_counts["default_ask"]
    if total < min_events or friction == 0:
        return []
    ratio = friction / total
    if ratio <= ratio_threshold:
        return []

    top_rule, top_count = rule_counts.most_common(1)[0]
    evidence = (
        f"{friction}/{total} PreToolUse checks ({ratio:.1%}) in the last {window_days}d triggered prompts "
        f"(deny_shell_meta={rule_counts['deny_shell_meta']}, default_ask={rule_counts['default_ask']})"
    )
    if top_rule == "deny_shell_meta":
        summary = "Split chained shell commands into separate calls to avoid deny_shell_meta prompts"
        proposed_rule = (
            "Avoid chaining shell commands with &&, ;, or subshells in run_command; "
            "split read-only checks into separate single commands so they do not trigger shell-chaining (deny_shell_meta) prompts."
        )
    else:
        summary = "Prefer pre-approved read-only utilities or explicit tool calls to cut default_ask friction"
        proposed_rule = (
            "Prefer built-in read_file/run_command read-only utilities (ls, grep, git status/diff/log) "
            "over ad-hoc scripts to minimize default_ask confirmation prompts."
        )

    return [
        _make_tip(
            tip_key=f"efficiency_prompt_friction_v1:{ws_name}:{top_rule}",
            detector_id="efficiency_prompt_friction_v1",
            summary=summary,
            proposed_rule=proposed_rule,
            evidence=evidence,
            workspace_dir=workspace_dir,
            now_utc=now,
        )
    ]


def _extract_dir_from_tool_call(tc: dict[str, Any]) -> str | None:
    name = str(tc.get("name") or "")
    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    if name in ("read_file", "edit_file", "write_file"):
        raw_path = str(args.get("Path") or args.get("path") or "").strip().strip("\"'")
        if raw_path:
            return os.path.dirname(os.path.normpath(raw_path)) or "/"
    elif name == "run_command":
        cmd = str(args.get("CommandLine") or args.get("command") or "").strip().strip("\"'")
        m = re.search(r"(/[^\s'\";&|]+)", cmd)
        if m:
            p = os.path.normpath(m.group(1))
            return p if os.path.isdir(p) else (os.path.dirname(p) or "/")
    return None


def detect_sequential_batch(
    workspace_dir: str,
    *,
    conv_ids: list[str] | None = None,
    brain_dir: str = BRAIN_DIR,
    db_path: str = DB_PATH,
    cache: dict[str, Any] | None = None,
    min_steps: int = SEQUENTIAL_BATCH_MIN_STEPS,
    min_dirs: int = SEQUENTIAL_BATCH_MIN_DIRS,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Detector 2: Recommend /swarm or parallel subagents when >=5 sequential steps cross >=3 dirs."""
    has_parallel = (
        is_feature_available("native_swarm", cache)
        or is_feature_available("agents", cache)
        or is_feature_available("run-workflow", cache)
    )
    if cache is not None and not has_parallel:
        return []

    cids = conv_ids if conv_ids is not None else get_workspace_conversations(workspace_dir, limit=5, db_path=db_path)
    ws_name = sanitize_workspace_name(workspace_dir)

    for cid in cids:
        tp = os.path.join(brain_dir, cid, ".system_generated", "logs", "transcript.jsonl")
        if not os.path.exists(tp):
            continue
        seq_count = 0
        dirs: set[str] = set()
        used_parallel = False
        try:
            with open(tp, "r", encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        step = json.loads(line)
                    except Exception:
                        continue
                    if step.get("type") == "USER_INPUT":
                        if seq_count >= min_steps and len(dirs) >= min_dirs and not used_parallel:
                            break
                        seq_count = 0
                        dirs = set()
                        used_parallel = False
                        continue
                    for tc in step.get("tool_calls") or []:
                        if not isinstance(tc, dict):
                            continue
                        tname = str(tc.get("name") or "")
                        if tname in PARALLEL_TOOL_NAMES:
                            used_parallel = True
                        elif tname in SEQUENTIAL_TOOL_NAMES:
                            seq_count += 1
                            d = _extract_dir_from_tool_call(tc)
                            if d:
                                dirs.add(d)
        except Exception:
            continue

        if seq_count >= min_steps and len(dirs) >= min_dirs and not used_parallel:
            evidence = f"Conv {cid[:8]} ran {seq_count} sequential file/command calls across {len(dirs)} directories without parallel subagents"
            return [
                _make_tip(
                    tip_key=f"efficiency_sequential_batch_v1:{ws_name}",
                    detector_id="efficiency_sequential_batch_v1",
                    summary="Use /swarm or parallel subagents for multi-directory batch work",
                    proposed_rule=(
                        "When a task spans 3+ independent directories or 5+ sequential file/command steps, "
                        "fan out work with /swarm or parallel invoke_subagent calls instead of sequential turns."
                    ),
                    evidence=evidence,
                    workspace_dir=workspace_dir,
                    now_utc=now_utc,
                )
            ]
    return []


def _slugify_skill_name(tokens: list[str]) -> str:
    clean = [re.sub(r"[^a-z0-9]+", "", t.lower()) for t in tokens[:4]]
    clean = [c for c in clean if c]
    return "-".join(clean[:3]) or "repeated-workflow"


def detect_repeated_prompts(
    workspace_dir: str,
    *,
    conv_ids: list[str] | None = None,
    brain_dir: str = BRAIN_DIR,
    db_path: str = DB_PATH,
    min_convs: int = REPEATED_PROMPT_MIN_CONVS,
    jaccard_threshold: float = REPEATED_PROMPT_JACCARD,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Detector 3: Propose scaffolding `.agents/skills/<name>/SKILL.md` for >=3 repeated task prompts."""
    ws_real = os.path.realpath(workspace_dir)
    existing_skills = set()
    ws_skills_dir = os.path.join(ws_real, ".agents", "skills")
    if os.path.isdir(ws_skills_dir):
        existing_skills = {d.lower() for d in os.listdir(ws_skills_dir)}

    cids = conv_ids if conv_ids is not None else get_workspace_conversations(ws_real, limit=15, db_path=db_path)
    prompts: list[tuple[str, str]] = []
    for cid in cids:
        tp = os.path.join(brain_dir, cid, ".system_generated", "logs", "transcript.jsonl")
        if not os.path.exists(tp):
            continue
        try:
            with open(tp, "r", encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        step = json.loads(line)
                    except Exception:
                        continue
                    if step.get("type") != "USER_INPUT":
                        continue
                    unwrapped = unwrap_user_request(step.get("content", ""))
                    if not unwrapped or len(unwrapped) < 20 or len(unwrapped) > 400:
                        continue
                    if unwrapped.startswith("/") and " " not in unwrapped.strip():
                        continue
                    if has_secret_content(unwrapped) or match_correction_patterns(unwrapped):
                        continue
                    if len(content_tokens(unwrapped)) < 3:
                        continue
                    prompts.append((cid, unwrapped))
        except Exception:
            continue

    clusters: list[dict[str, Any]] = []
    for cid, text in prompts:
        placed = False
        for cl in clusters:
            if overlap_metrics(text, cl["anchor"])["max_jaccard"] >= jaccard_threshold:
                cl["cids"].add(cid)
                cl["samples"].append(text)
                placed = True
                break
        if not placed:
            clusters.append({"anchor": text, "cids": {cid}, "samples": [text]})

    clusters.sort(key=lambda c: len(c["cids"]), reverse=True)
    for cl in clusters:
        if len(cl["cids"]) < min_convs:
            continue
        slug = _slugify_skill_name(content_tokens(cl["anchor"]))
        if slug in existing_skills:
            continue
        evidence = f"Similar workflow prompt recurred across {len(cl['cids'])} conversations (e.g., \"{cl['anchor'][:72]}\")"
        return [
            _make_tip(
                tip_key=f"efficiency_skill_candidate_v1:{slug}",
                detector_id="efficiency_skill_candidate_v1",
                summary=f"Scaffold reusable skill `.agents/skills/{slug}/SKILL.md`",
                proposed_rule=(
                    f"Use the `{slug}` skill checklist in `.agents/skills/{slug}/SKILL.md` for recurring "
                    f"tasks matching \"{cl['anchor'][:80]}\"."
                ),
                evidence=evidence,
                workspace_dir=ws_real,
                skill_name=slug,
                now_utc=now_utc,
            )
        ]
    return []


def _load_calibrated_models(policy_path: str | None) -> set[str]:
    """Return lowercase model IDs already represented in `routing_policy.json`."""
    if not policy_path or not os.path.exists(policy_path):
        return set()
    try:
        with open(policy_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return set()
    if not isinstance(data, dict):
        return set()
    models: set[str] = set()
    routes: list[Any] = [data.get("default_route")]
    cat_routes = data.get("category_routes")
    if isinstance(cat_routes, dict):
        routes.extend(cat_routes.values())
    for rt in routes:
        if not isinstance(rt, dict):
            continue
        pm = str(rt.get("primary_model") or "").strip().lower()
        if pm:
            models.add(pm)
        for fb in rt.get("fallback_models") or []:
            fb_s = str(fb).strip().lower()
            if fb_s:
                models.add(fb_s)
    return models


def detect_capability_unlock(
    workspace_dir: str,
    *,
    cache: dict[str, Any] | None,
    conv_ids: list[str] | None = None,
    brain_dir: str = BRAIN_DIR,
    db_path: str = DB_PATH,
    routing_policy_path: str | None = None,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Detector 4: Surface newly unlocked or unbenchmarked verified `agy` models."""
    if not cache:
        return []
    avail_map = {str(m).lower(): str(m) for m in cache.get("available_models", []) if m}
    calibrated_models = _load_calibrated_models(routing_policy_path)
    unlocked = [
        avail_map[m.lower()]
        for m in cache.get("newly_unlocked_models", [])
        if m.lower() in avail_map and (not calibrated_models or m.lower() not in calibrated_models)
    ]
    unbenchmarked = [
        m for m in avail_map.values()
        if calibrated_models and m.lower() not in calibrated_models
    ]
    discovered = list(dict.fromkeys([*unlocked, *unbenchmarked]))
    if not discovered:
        return []

    cids = conv_ids if conv_ids is not None else get_workspace_conversations(workspace_dir, limit=5, db_path=db_path)
    tool_counts: Counter[str] = Counter()
    for cid in cids:
        tp = os.path.join(brain_dir, cid, ".system_generated", "logs", "transcript.jsonl")
        if not os.path.exists(tp):
            continue
        try:
            with open(tp, "r", encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        step = json.loads(line)
                    except Exception:
                        continue
                    for tc in step.get("tool_calls") or []:
                        if isinstance(tc, dict) and tc.get("name"):
                            tool_counts[str(tc["name"])] += 1
        except Exception:
            continue

    dominant = tool_counts.most_common(1)[0] if tool_counts else ("general", 0)
    ver_slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(cache.get("agy_version") or "").strip()).strip("_") or "latest"
    cand_report = os.path.join(config.get_telemetry_dir(), f"model_eval_v2_{ver_slug}_candidate.json")
    models_arg = " ".join(discovered)
    py_exe = shlex.quote(sys.executable or "python3")
    eval_cmd = f"{py_exe} -m agy_toolkit.eval_models --models {models_arg} --output {cand_report} --append-report"

    if len(discovered) == 1:
        top_model = discovered[0]
        tip_key = f"efficiency_capability_unlock_v1:{top_model}"
        summary = f"New model `{top_model}` available in `agy`"
        proposed_rule = (
            f"Consider evaluating `{top_model}` via `{eval_cmd}` before updating routing_policy.json."
            if unbenchmarked
            else f"Consider pairing `{top_model}` via `--model {top_model}` for complex {os.path.basename(os.path.realpath(workspace_dir))} workflows."
        )
        evidence = (
            f"Local `agy models` newly reports `{top_model}` available "
            f"(workspace dominant tool: {dominant[0]} x{dominant[1]})"
        )
    else:
        tip_key = f"efficiency_capability_unlock_v1:batch:{len(discovered)}:{hashlib.sha256(models_arg.encode('utf-8')).hexdigest()[:8]}"
        summary = f"{len(discovered)} unbenchmarked `agy` models available: {', '.join(discovered)}"
        proposed_rule = f"Benchmark new models cleanly without altering live routing: `{eval_cmd}`"
        evidence = (
            f"`agy models` reports {len(discovered)} model(s) absent from routing_policy.json "
            f"(workspace dominant tool: {dominant[0]} x{dominant[1]})"
        )

    tip = _make_tip(
        tip_key=tip_key,
        detector_id="efficiency_capability_unlock_v1",
        summary=summary,
        proposed_rule=proposed_rule,
        evidence=evidence,
        workspace_dir=workspace_dir,
        now_utc=now_utc,
    )
    tip["unbenchmarked_models"] = discovered
    tip["benchmark_command"] = eval_cmd
    return [tip]


def scaffold_skill(workspace_dir: str, skill_name: str, summary: str, proposed_rule: str) -> str:
    """Create `.agents/skills/<skill_name>/SKILL.md` safely when --scaffold-skill is passed."""
    slug = re.sub(r"[^a-z0-9_-]+", "-", (skill_name or "").strip().lower()).strip("-")
    if not slug or not re.match(r"^[a-z0-9][a-z0-9_-]*$", slug):
        raise ValueError(f"Invalid skill name: {skill_name!r}")
    skill_dir = os.path.join(os.path.realpath(workspace_dir), ".agents", "skills", slug)
    skill_md = os.path.join(skill_dir, "SKILL.md")
    if os.path.exists(skill_md):
        return skill_md
    os.makedirs(skill_dir, exist_ok=True)
    content = (
        "---\n"
        f"name: {slug}\n"
        f"description: {summary}\n"
        "---\n\n"
        f"# {slug}\n\n"
        f"## Workflow Standard\n- {proposed_rule}\n"
    )
    with file_lock(skill_md):
        with open(skill_md, "w", encoding="utf-8") as f:
            f.write(content)
    return skill_md


def _advisor_state_path(workspace_dir: str) -> str:
    return os.path.join(os.path.realpath(workspace_dir), ".agents", "staging", "advisor_state.json")


def _load_advisor_state(workspace_dir: str) -> dict[str, Any]:
    path = _advisor_state_path(workspace_dir)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_advisor_state(workspace_dir: str, state: dict[str, Any]) -> None:
    path = _advisor_state_path(workspace_dir)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic_write_json(path, state)


def _load_staging_rows(workspace_dir: str) -> list[dict[str, Any]]:
    staging_file = os.path.join(os.path.realpath(workspace_dir), ".agents", "staging", "candidates.jsonl")
    if not os.path.exists(staging_file):
        return []
    rows: list[dict[str, Any]] = []
    try:
        with open(staging_file, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    try:
                        parsed = json.loads(line)
                        if isinstance(parsed, dict):
                            rows.append(parsed)
                    except Exception:
                        pass
    except Exception:
        return []
    return rows


def resolve_tip_status(
    tip: dict[str, Any],
    workspace_dir: str,
    *,
    root_dir: str = ROOT_DIR,
    now_utc: datetime | None = None,
) -> str:
    """
    Resolve an efficiency tip's lifecycle status against live staging, retired/active rules,
    and dismissed_tips.json cooldowns:
      - 'promoted'
      - 'pending_human_review'
      - 'suppressed'
      - 'rejected'
      - 'new'
    """
    ws_real = os.path.realpath(workspace_dir)
    root_real = os.path.realpath(root_dir) if root_dir else ws_real
    tip_key = str(tip.get("tip_key") or tip.get("detector_id") or "").strip()
    rows = _load_staging_rows(ws_real)
    matching_rows = [r for r in rows if tip_key and str(r.get("tip_key") or "") == tip_key]

    retired_ids = {str(r.get("id", "")).upper() for r in parse_retired_rules(ws_real)}
    if root_real != ws_real:
        retired_ids.update(str(r.get("id", "")).upper() for r in parse_retired_rules(root_real))

    for row in reversed(matching_rows):
        if row.get("status") == "promoted":
            prom_id = str(row.get("promoted_rule_id") or "").strip().upper()
            if not prom_id or prom_id not in retired_ids:
                return "promoted"

    proposed = str(tip.get("proposed_rule") or tip.get("matchedRule") or "").strip()
    if proposed:
        conflicts = find_redundant_matches(proposed, ws_real, root_dir=root_real)
        if any(str(c.get("location", "")).endswith("mined_rules.md") for c in conflicts):
            return "promoted"

    if any(r.get("status") == "pending_human_review" for r in matching_rows):
        return "pending_human_review"

    dismissed = load_dismissed_tips(ws_real)
    if is_tip_cooled_down(tip_key, dismissed, now_utc=now_utc):
        return "suppressed"

    if any(r.get("status") == "rejected" for r in matching_rows):
        return "rejected"

    return "new"


def auto_resolve_stale_capability_tips(
    workspace_dir: str,
    *,
    cache: dict[str, Any] | None = None,
    routing_policy_path: str | None = None,
    now_utc: datetime | None = None,
) -> int:
    """
    Auto-resolve pending `efficiency_capability_unlock_v1` tips whose target models are
    now calibrated in `routing_policy.json` or absent from `cache["available_models"]`.
    """
    ws_real = os.path.realpath(workspace_dir)
    staging_file = os.path.join(ws_real, ".agents", "staging", "candidates.jsonl")
    if not os.path.exists(staging_file):
        return 0
    eff_policy_path = routing_policy_path if routing_policy_path is not None else config.get_routing_policy_path()
    calibrated_models = _load_calibrated_models(eff_policy_path)
    avail_set = {str(m).strip().lower() for m in (cache or {}).get("available_models", []) if m}
    if not calibrated_models and not avail_set:
        return 0

    now = now_utc or datetime.now(timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    resolved_count = 0

    with file_lock(staging_file):
        items = _load_staging_rows(ws_real)
        if not items:
            return 0
        changed = False
        for row in items:
            if (
                row.get("candidate_type") != "efficiency_tip"
                or row.get("detector_id") != "efficiency_capability_unlock_v1"
                or row.get("status") != "pending_human_review"
            ):
                continue
            target_models = [str(m).strip().lower() for m in (row.get("unbenchmarked_models") or []) if str(m).strip()]
            if not target_models:
                continue
            all_resolved = all(
                (m in calibrated_models) or (bool(avail_set) and m not in avail_set)
                for m in target_models
            )
            if all_resolved:
                row["status"] = "auto_resolved"
                row["resolved_at"] = now_iso
                row["resolution_reason"] = "calibrated_or_unavailable"
                resolved_count += 1
                changed = True
        if changed:
            content = "".join(json.dumps(it) + "\n" for it in items)
            from agy_toolkit.miner_core import atomic_write_text  # noqa: E402
            atomic_write_text(staging_file, content)
    return resolved_count


def run_efficiency_advisory(
    workspace_dir: str,
    *,
    dry_run: bool = False,
    force_scan: bool = False,
    allow_cli_sync: bool = True,
    new_steps_delta: int = 0,
    cache_path: str = CAPABILITY_CACHE_PATH,
    telemetry_path: str = TELEMETRY_PATH,
    db_path: str = DB_PATH,
    brain_dir: str = BRAIN_DIR,
    builtin_skills_dir: str = BUILTIN_SKILLS_DIR,
    root_dir: str = ROOT_DIR,
    routing_policy_path: str | None = None,
    now_utc: datetime | None = None,
    cmd_runner: Callable[[list[str], float], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """
    Sync hash-gated capabilities and evaluate the 4 deterministic detectors.
    In live Stop mode (dry_run=False, force_scan=False), checks the >=10 steps / >=15m
    throttle BEFORE any capability CLI subprocess or transcript scan, and respects
    `allow_cli_sync=False` to guarantee zero `agy` subprocess spawns during `Stop`.
    """
    now = now_utc or datetime.now(timezone.utc)
    ws_real = os.path.realpath(workspace_dir)

    adv_state = _load_advisor_state(ws_real)
    accum_steps = int(adv_state.get("pending_steps_since_scan", 0)) + max(0, int(new_steps_delta))
    last_scan_dt = _parse_iso_utc(adv_state.get("last_scan_at"))
    elapsed_ok = last_scan_dt is None or (now - last_scan_dt).total_seconds() >= STOP_THROTTLE_SECONDS
    steps_ok = accum_steps >= STOP_THROTTLE_STEPS

    if not dry_run and not force_scan and not (elapsed_ok or steps_ok):
        adv_state["pending_steps_since_scan"] = accum_steps
        _save_advisor_state(ws_real, adv_state)
        cached = load_capability_cache(cache_path)
        return {
            "workspace": ws_real,
            "dry_run": False,
            "throttled": True,
            "staged_count": 0,
            "tips": [],
            "capabilities_summary": {
                "agy_version": cached.get("agy_version", ""),
                "models_count": len(cached.get("available_models", [])),
                "models_sync_ok": bool(cached.get("models_sync_ok", False)),
                "models_sync_error": str(cached.get("models_sync_error", "")),
                "builtin_skills_count": len(cached.get("builtin_skills", [])),
            },
        }

    cache = sync_agy_capabilities(
        cache_path=cache_path,
        builtin_skills_dir=builtin_skills_dir,
        write_cache=not dry_run,
        allow_cli_sync=allow_cli_sync,
        now_utc=now,
        cmd_runner=cmd_runner,
    )

    eff_policy_path = routing_policy_path if routing_policy_path is not None else config.get_routing_policy_path()
    conv_ids = get_workspace_conversations(ws_real, limit=15, db_path=db_path)
    raw_tips: list[dict[str, Any]] = []
    raw_tips.extend(detect_prompt_friction(ws_real, telemetry_path=telemetry_path, now_utc=now))
    raw_tips.extend(detect_sequential_batch(ws_real, conv_ids=conv_ids[:5], brain_dir=brain_dir, db_path=db_path, cache=cache, now_utc=now))
    raw_tips.extend(detect_repeated_prompts(ws_real, conv_ids=conv_ids, brain_dir=brain_dir, db_path=db_path, now_utc=now))
    raw_tips.extend(detect_capability_unlock(
        ws_real,
        cache=cache,
        conv_ids=conv_ids[:5],
        brain_dir=brain_dir,
        db_path=db_path,
        routing_policy_path=eff_policy_path,
        now_utc=now,
    ))

    resolved_tips: list[dict[str, Any]] = []
    to_stage: list[dict[str, Any]] = []
    for tip in raw_tips:
        resolved_status = resolve_tip_status(tip, ws_real, root_dir=root_dir, now_utc=now)
        tip_copy = {**tip, "status": resolved_status}
        resolved_tips.append(tip_copy)
        if resolved_status in ("new", "rejected"):
            to_stage.append({**tip, "status": "pending_human_review"})

    staged_count = 0
    if not dry_run:
        auto_resolve_stale_capability_tips(
            ws_real,
            cache=cache,
            routing_policy_path=eff_policy_path,
            now_utc=now,
        )
        if to_stage:
            staged_count = append_deduped_candidates(ws_real, to_stage)
            if staged_count > 0:
                staged_keys = {t["tip_key"] for t in to_stage}
                for t in resolved_tips:
                    if t["tip_key"] in staged_keys and t["status"] in ("new", "rejected"):
                        t["status"] = "pending_human_review"
        _save_advisor_state(
            ws_real,
            {
                "last_scan_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "pending_steps_since_scan": 0,
            },
        )

    return {
        "workspace": ws_real,
        "dry_run": dry_run,
        "throttled": False,
        "staged_count": staged_count,
        "tips": resolved_tips,
        "capabilities_summary": {
            "agy_version": cache.get("agy_version", ""),
            "available_models": cache.get("available_models", []),
            "models_sync_ok": bool(cache.get("models_sync_ok", False)),
            "models_sync_error": str(cache.get("models_sync_error", "")),
            "builtin_skills_count": len(cache.get("builtin_skills", [])),
            "subcommands": cache.get("subcommands", []),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Proactive Efficiency & Capability Advisor", allow_abbrev=False)
    parser.add_argument("--workspace", default=None, help="Target workspace directory")
    parser.add_argument("--dry-run", action="store_true", help="Analyze without modifying staging files")
    parser.add_argument("--sync-capabilities", action="store_true", help="Force refresh of capability_cache.json")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()

    target_ws = os.path.realpath(args.workspace or os.getcwd())
    if args.sync_capabilities:
        sync_agy_capabilities(force=True)
    res = run_efficiency_advisory(target_ws, dry_run=args.dry_run, force_scan=True)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        cs = res["capabilities_summary"]
        print(
            f"Efficiency Advisor [{os.path.basename(target_ws)}] "
            f"(agy={cs['agy_version'] or 'unknown'}, models={len(cs.get('available_models', []))}, "
            f"skills={cs['builtin_skills_count']}, tips={len(res['tips'])})"
        )
        for idx, t in enumerate(res["tips"], 1):
            print(f"  [{idx}] {t['detector_id']}: {t['matchedRule']}")
            print(f"      Evidence: {t['evidence']}")
            print(f"      Rule: {t['proposed_rule']}")


if __name__ == "__main__":
    main()
