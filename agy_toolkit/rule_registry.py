#!/usr/bin/env python3
"""
Shared Rule Registry, Delivery Detection, and Normalized Similarity Helpers (stdlib-only).
Imported by promote_candidate.py, universal_session_start.py, and learning_quality_report.py.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shlex
import sys
import tempfile
from datetime import datetime, timezone
from typing import Any

MAX_INJECTED_RULES = 15
MAX_INJECTED_CHARS = 4800
DEFAULT_TOKEN_BUDGET = 1200
REDUNDANCY_JACCARD_THRESHOLD = 0.45

GLOBAL_HOOKS_PATH = os.path.expanduser("~/.gemini/config/hooks.json")

STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "could",
    "did", "do", "does", "for", "from", "had", "has", "have", "here", "how",
    "if", "in", "into", "is", "it", "its", "just", "let", "lets", "may", "me",
    "my", "of", "on", "or", "our", "out", "over", "please", "so", "some",
    "that", "the", "their", "them", "then", "there", "these", "they", "this",
    "to", "up", "us", "was", "we", "were", "what", "when", "where", "which",
    "who", "why", "will", "with", "would", "you", "your",
})

ADDRESSABLE_RULE_RE = re.compile(
    r"^-\s+\*\*\[(R-\d+)\]\*\*\s+\*\(promoted:\s*([^|)]+)\|\s*source:\s*([^|)]+)\|\s*detector:\s*([^)]+)\)\*\s*(.+)$"
)
DRIFTED_ADDRESSABLE_RULE_RE = re.compile(
    r"^-\s+\*\*\[(R-\d+)\]\*\*\s+\*\(([^)]+)\)\*\s*(.+)$"
)
RETIRED_RULE_RE = re.compile(r"^-\s+\*\*\[(R-\d+)\]\*\*\s*(.*)$")
GEMINI_INCLUDE_RE = re.compile(
    r"(?:@\[[^\]]*\]\((?:\./)?\.agents/rules/mined_rules\.md\)|@\[?(?:\./)?\.agents/rules/mined_rules\.md\]?)"
)
FRONTMATTER_ALWAYS_ON_RE = re.compile(r"\A---\s*\n.*?\btrigger:\s*always_on\b.*?\n---", re.DOTALL)


def content_tokens(text: str) -> list[str]:
    """Extract normalized lowercase content tokens (excluding stopwords)."""
    cleaned = re.sub(r"\*\*\[R-\d+\]\*\*|\*\(promoted:[^)]+\)\*", " ", text or "")
    words = re.findall(r"[a-z0-9_]{2,}", cleaned.lower())
    return [w for w in words if w not in STOPWORDS]


def content_bigrams(tokens: list[str]) -> set[tuple[str, str]]:
    if len(tokens) < 2:
        return set()
    return {(tokens[i], tokens[i + 1]) for i in range(len(tokens) - 1)}


def overlap_metrics(text_a: str, text_b: str) -> dict[str, Any]:
    """Compute token Jaccard, bigram Jaccard, and shared non-stopword bigram count."""
    tok_a = content_tokens(text_a)
    tok_b = content_tokens(text_b)
    set_a, set_b = set(tok_a), set(tok_b)
    tok_union = set_a | set_b
    token_jaccard = (len(set_a & set_b) / len(tok_union)) if tok_union else 0.0

    bi_a = content_bigrams(tok_a)
    bi_b = content_bigrams(tok_b)
    bi_union = bi_a | bi_b
    shared_bigrams = len(bi_a & bi_b)
    bigram_jaccard = (shared_bigrams / len(bi_union)) if bi_union else 0.0

    return {
        "token_jaccard": round(token_jaccard, 4),
        "bigram_jaccard": round(bigram_jaccard, 4),
        "max_jaccard": round(max(token_jaccard, bigram_jaccard), 4),
        "shared_bigrams": shared_bigrams,
    }


def mined_rules_path(workspace_dir: str) -> str:
    return os.path.join(os.path.realpath(workspace_dir), ".agents", "rules", "mined_rules.md")


def retired_rules_path(workspace_dir: str) -> str:
    return os.path.join(os.path.realpath(workspace_dir), ".agents", "rules", "retired_rules.md")


def parse_mined_rules(workspace_dir: str) -> list[dict[str, Any]]:
    """Parse active rules from .agents/rules/mined_rules.md (R-xxx, drifted, and H-nnn hand-added bullets)."""
    rpath = mined_rules_path(workspace_dir)
    if not os.path.exists(rpath):
        return []
    rules: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    next_h_fallback = 1

    try:
        with open(rpath, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except Exception:
        return []

    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("- "):
            continue
        m = ADDRESSABLE_RULE_RE.match(stripped)
        if m:
            rid = m.group(1).strip()
            promoted_at = m.group(2).strip()
            source = m.group(3).strip()
            detector = m.group(4).strip()
            text = m.group(5).strip()
            seen_ids.add(rid)
        else:
            dm = DRIFTED_ADDRESSABLE_RULE_RE.match(stripped)
            if dm:
                rid = dm.group(1).strip()
                meta = dm.group(2).strip()
                text = dm.group(3).strip()
                pm = re.search(r"promoted:\s*([^|)]+)", meta)
                sm = re.search(r"synced from:\s*([^|)]+)", meta)
                promoted_at = pm.group(1).strip() if pm else ""
                source = f"synced:{sm.group(1).strip()}" if sm else "drifted"
                detector = "drifted"
                seen_ids.add(rid)
            else:
                while f"H-{next_h_fallback:03d}" in seen_ids:
                    next_h_fallback += 1
                rid = f"H-{next_h_fallback:03d}"
                seen_ids.add(rid)
                next_h_fallback += 1
                promoted_at = ""
                source = "legacy"
                detector = "legacy"
                text = stripped[2:].strip()

        rules.append({
            "id": rid,
            "promoted_at": promoted_at,
            "source": source,
            "detector": detector,
            "text": text,
            "raw_line": stripped,
            "chars": len(stripped),
        })
    return rules


def parse_retired_rules(workspace_dir: str) -> list[dict[str, Any]]:
    """Parse retired rule entries, metadata, and R-nnn IDs from .agents/rules/retired_rules.md."""
    rpath = retired_rules_path(workspace_dir)
    if not os.path.exists(rpath):
        return []
    retired: list[dict[str, Any]] = []
    try:
        with open(rpath, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                m = RETIRED_RULE_RE.match(stripped)
                if m:
                    rid = m.group(1).strip()
                    rest = m.group(2).strip()
                    retired_at = ""
                    reason = ""
                    promoted_at = ""
                    source = ""
                    detector = ""
                    text = rest
                    meta_m = re.match(r"^\*\(([^)]+)\)\*\s*(.*)$", rest)
                    if meta_m:
                        meta = meta_m.group(1)
                        text = meta_m.group(2).strip()
                        for key, attr in (
                            ("retired", "retired_at"),
                            ("reason", "reason"),
                            ("promoted", "promoted_at"),
                            ("source", "source"),
                            ("detector", "detector"),
                        ):
                            km = re.search(rf"{key}:\s*([^|)]+)", meta)
                            if km:
                                val = km.group(1).strip()
                                if attr == "retired_at":
                                    retired_at = val
                                elif attr == "reason":
                                    reason = val
                                elif attr == "promoted_at":
                                    promoted_at = val
                                elif attr == "source":
                                    source = val
                                elif attr == "detector":
                                    detector = val
                    retired.append({
                        "id": rid,
                        "retired_at": retired_at,
                        "reason": reason,
                        "promoted_at": promoted_at,
                        "source": source,
                        "detector": detector,
                        "text": text,
                        "raw_line": stripped,
                    })
    except Exception:
        return []
    return retired


def next_rule_id(
    rules: list[dict[str, Any]],
    retired_rules: list[dict[str, Any]] | None = None,
    extra_ids: list[str] | None = None,
) -> str:
    """Return the next monotonic R-nnn ID across active, retired, and historical IDs."""
    max_num = 0
    for r in list(rules) + list(retired_rules or []):
        m = re.match(r"^R-(\d+)$", str(r.get("id", "")))
        if m:
            max_num = max(max_num, int(m.group(1)))
    for raw_id in extra_ids or []:
        m = re.match(r"^R-(\d+)$", str(raw_id or "").strip().upper())
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"R-{max_num + 1:03d}"


def format_rule_line(
    rule_id: str,
    rule_text: str,
    promoted_date: str | None = None,
    source: str = "manual:0",
    detector: str = "manual",
) -> str:
    p_date = promoted_date or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    clean_text = re.sub(r"\s+", " ", (rule_text or "").strip())
    return f"- **[{rule_id}]** *(promoted: {p_date} | source: {source} | detector: {detector})* {clean_text}"


def estimate_rules_tokens(rules: list[dict[str, Any]]) -> int:
    total_chars = sum(int(r.get("chars", len(r.get("raw_line", "")))) for r in rules)
    return round(total_chars / 4.0) if total_chars else 0


def has_gemini_include(workspace_dir: str) -> bool:
    gpath = os.path.join(os.path.realpath(workspace_dir), "GEMINI.md")
    if not os.path.exists(gpath):
        return False
    try:
        with open(gpath, "r", encoding="utf-8") as f:
            return bool(GEMINI_INCLUDE_RE.search(f.read()))
    except Exception:
        return False


def has_always_on_frontmatter(workspace_dir: str) -> bool:
    rpath = mined_rules_path(workspace_dir)
    if not os.path.exists(rpath):
        return False
    try:
        with open(rpath, "r", encoding="utf-8") as f:
            return bool(FRONTMATTER_ALWAYS_ON_RE.match(f.read()))
    except Exception:
        return False


def _is_command_for(cmd: str, script_name: str, module_name: str) -> bool:
    try:
        tokens = shlex.split(cmd, posix=True)
    except ValueError:
        tokens = cmd.split()
    for i, tok in enumerate(tokens):
        if os.path.basename(tok) == script_name:
            return True
        if tok == "-m" and i + 1 < len(tokens) and tokens[i + 1] == module_name:
            return True
    return False


def _is_session_start_command(cmd: str) -> bool:
    return _is_command_for(cmd, "universal_session_start.py", "agy_toolkit.universal_session_start")


def _is_pre_tool_use_command(cmd: str) -> bool:
    return _is_command_for(cmd, "auto_approve_command.py", "agy_toolkit.auto_approve_command")


def _is_post_tool_use_command(cmd: str) -> bool:
    return _is_command_for(cmd, "post_tool_use.py", "agy_toolkit.post_tool_use")


def _is_stop_command(cmd: str) -> bool:
    return _is_command_for(cmd, "universal_stop_miner.py", "agy_toolkit.universal_stop_miner")


def _has_registered_hook(
    candidate_paths: list[str],
    event_name: str,
    cmd_predicate: Any,
) -> bool:
    for hpath in candidate_paths:
        if not hpath or not os.path.exists(hpath):
            continue
        try:
            with open(hpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                continue
            for group in data.values():
                if not isinstance(group, dict) or group.get("enabled") is False:
                    continue
                if event_name not in group or not isinstance(group[event_name], list):
                    continue
                for entry in group[event_name]:
                    if not isinstance(entry, dict):
                        continue
                    if cmd_predicate(str(entry.get("command", ""))):
                        return True
                    for sub in entry.get("hooks", []) if isinstance(entry.get("hooks"), list) else []:
                        if isinstance(sub, dict) and cmd_predicate(str(sub.get("command", ""))):
                            return True
        except Exception:
            pass
    return False


def has_session_start_hook(workspace_dir: str, global_hooks_path: str | None = None) -> bool:
    candidate_paths = [
        os.path.join(os.path.realpath(workspace_dir), ".agents", "hooks.json"),
        os.path.expanduser(global_hooks_path or GLOBAL_HOOKS_PATH),
    ]
    return _has_registered_hook(candidate_paths, "SessionStart", _is_session_start_command)


def has_post_tool_use_hook(workspace_dir: str, global_hooks_path: str | None = None) -> bool:
    candidate_paths = [
        os.path.join(os.path.realpath(workspace_dir), ".agents", "hooks.json"),
        os.path.expanduser(global_hooks_path or GLOBAL_HOOKS_PATH),
    ]
    return _has_registered_hook(candidate_paths, "PostToolUse", _is_post_tool_use_command)


def detect_delivery_mode(workspace_dir: str, for_session_start: bool = False) -> str:
    """
    Determine how .agents/rules/mined_rules.md is delivered:
      - 'gemini_include': GEMINI.md contains @[...](.agents/rules/mined_rules.md)
      - 'frontmatter_always_on': mined_rules.md starts with trigger: always_on
      - 'session_start_injected': active rules exist and SessionStart hook injects them
      - 'none': no active delivery (or active rules == 0 without include)
    """
    if has_gemini_include(workspace_dir):
        return "gemini_include"
    if has_always_on_frontmatter(workspace_dir):
        return "frontmatter_always_on"
    active_rules = parse_mined_rules(workspace_dir)
    if active_rules and (for_session_start or has_session_start_hook(workspace_dir)):
        return "session_start_injected"
    return "none"


def extract_gemini_rule_units(workspace_dir: str) -> list[str]:
    """Return meaningful rule lines/statements from GEMINI.md for redundancy comparison."""
    gpath = os.path.join(os.path.realpath(workspace_dir), "GEMINI.md")
    if not os.path.exists(gpath):
        return []
    units: list[str] = []
    try:
        with open(gpath, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or line == "---":
                    continue
                if GEMINI_INCLUDE_RE.search(line):
                    continue
                units.append(line.lstrip("-* ").strip())
    except Exception:
        pass
    return units


def parse_effective_rules(workspace_dir: str, root_dir: str | None = None) -> list[dict[str, Any]]:
    """Return workspace-local rules plus inherited global rules from root_dir (when distinct)."""
    ws_real = os.path.realpath(workspace_dir)
    effective = [{**r, "scope": "workspace"} for r in parse_mined_rules(ws_real)]
    if root_dir:
        root_real = os.path.realpath(root_dir)
        if ws_real != root_real:
            for r in parse_mined_rules(root_real):
                effective.append({**r, "scope": "global"})
    return effective


def find_redundant_matches(
    candidate_text: str,
    workspace_dir: str,
    threshold: float = REDUNDANCY_JACCARD_THRESHOLD,
    root_dir: str | None = None,
) -> list[dict[str, Any]]:
    """Compare candidate_text against local (and optional global root) mined_rules.md and GEMINI.md units."""
    ws_real = os.path.realpath(workspace_dir)
    locations: list[tuple[str, str]] = [(ws_real, "")]
    if root_dir:
        root_real = os.path.realpath(root_dir)
        if root_real != ws_real:
            locations.append((root_real, "global/"))

    conflicts: list[dict[str, Any]] = []
    for base_dir, prefix in locations:
        for rule in parse_mined_rules(base_dir):
            ov = overlap_metrics(candidate_text, rule["text"])
            if ov["max_jaccard"] >= threshold:
                conflicts.append({
                    "location": f"{prefix}mined_rules.md",
                    "id": rule["id"],
                    "similarity": ov["max_jaccard"],
                    "text": rule["text"],
                })
        for unit in extract_gemini_rule_units(base_dir):
            ov = overlap_metrics(candidate_text, unit)
            if ov["max_jaccard"] >= threshold:
                conflicts.append({
                    "location": f"{prefix}GEMINI.md",
                    "id": f"{prefix}GEMINI.md",
                    "similarity": ov["max_jaccard"],
                    "text": unit,
                })
    conflicts.sort(key=lambda c: c["similarity"], reverse=True)
    return conflicts


def validate_basm_boundary(
    entry: dict[str, Any],
    *,
    target_scope: str | None = None,
    expected_revision: str | None = None,
) -> tuple[bool, str]:
    """Validate BASM positive/negative boundaries, provenance, and approval for executable capabilities."""
    if not isinstance(entry, dict):
        return False, "BASM error: capability entry must be an object"

    neg = entry.get("negative_boundary")
    if not isinstance(neg, str) or not neg.strip():
        return False, "BASM error: missing or empty negative_boundary"

    pos = entry.get("positive_boundary") or entry.get("precondition") or entry.get("scope")
    if not isinstance(pos, str) or not pos.strip():
        return False, "BASM error: missing positive_boundary/precondition"

    # Detect obvious positive/negative contradiction on identical token phrases
    if neg.strip().lower() == pos.strip().lower():
        return False, "BASM error: conflicting positive_boundary and negative_boundary"

    # Provenance check (source/detector_id/tip_key and optional revision match)
    src = entry.get("source") or entry.get("detector_id") or entry.get("tip_key")
    if not isinstance(src, str) or not src.strip():
        return False, "BASM error: missing provenance (source/detector_id)"

    rev = entry.get("revision")
    if expected_revision is not None and rev is not None and str(rev) != str(expected_revision):
        return False, f"BASM error: revision mismatch ({rev} != {expected_revision})"

    # Prevent workspace-to-global scope escape
    entry_scope = str(entry.get("scope") or "").strip().lower()
    if entry_scope == "workspace" and str(target_scope or "").strip().lower() == "global":
        return False, "BASM error: workspace-scoped capability cannot be promoted to global"

    if entry.get("approval") in ("revoked", "rejected", "retired"):
        return False, f"BASM error: capability approval is {entry.get('approval')}"

    return True, "ok"


def build_canonical_hooks_config(python_exe: str = "python3") -> dict[str, Any]:
    """Return canonical AGY hooks.json dictionary aligned with Antigravity 1.5.30 host schema."""
    py = shlex.quote(python_exe) if " " in python_exe else python_exe
    return {
        "session-init": {
            "SessionStart": [
                {
                    "type": "command",
                    "command": f"{py} -m agy_toolkit.universal_session_start",
                    "timeout": 15,
                }
            ]
        },
        "global-command-auto-approver": {
            "PreToolUse": [
                {
                    "matcher": "run_command",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{py} -m agy_toolkit.auto_approve_command",
                            "timeout": 10,
                        }
                    ],
                }
            ]
        },
        "post-tool-evidence": {
            "PostToolUse": [
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{py} -m agy_toolkit.post_tool_use",
                            "timeout": 10,
                        }
                    ],
                }
            ]
        },
        "pattern-reinforcement": {
            "Stop": [
                {
                    "type": "command",
                    "command": f"{py} -m agy_toolkit.universal_stop_miner",
                    "timeout": 15,
                }
            ]
        },
    }


def _config_has_event_cmd(data: dict[str, Any], event_name: str, cmd_predicate: Any) -> bool:
    for group in data.values():
        if not isinstance(group, dict) or group.get("enabled") is False:
            continue
        entries = group.get(event_name)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if cmd_predicate(str(entry.get("command", ""))):
                return True
            for sub in entry.get("hooks", []) if isinstance(entry.get("hooks"), list) else []:
                if isinstance(sub, dict) and cmd_predicate(str(sub.get("command", ""))):
                    return True
    return False


def merge_hooks_config(
    existing: dict[str, Any] | None,
    *,
    python_exe: str = "python3",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Safely merge canonical AGY hooks into an existing hooks.json mapping without dropping custom hooks."""
    base = copy.deepcopy(existing) if isinstance(existing, dict) else {}
    canonical = build_canonical_hooks_config(python_exe=python_exe)
    predicates = {
        "session-init": ("SessionStart", _is_session_start_command),
        "global-command-auto-approver": ("PreToolUse", _is_pre_tool_use_command),
        "post-tool-evidence": ("PostToolUse", _is_post_tool_use_command),
        "pattern-reinforcement": ("Stop", _is_stop_command),
    }

    added: list[str] = []
    preserved_existing: list[str] = list(base.keys())
    for group_name, group_spec in canonical.items():
        ev_name, pred = predicates[group_name]
        if _config_has_event_cmd(base, ev_name, pred):
            continue
        if group_name not in base:
            base[group_name] = group_spec
            added.append(group_name)
        elif isinstance(base[group_name], dict):
            existing_list = base[group_name].get(ev_name)
            if not isinstance(existing_list, list):
                base[group_name][ev_name] = group_spec[ev_name]
                added.append(group_name)

    return base, {
        "added_groups": added,
        "preserved_groups": preserved_existing,
    }


def install_hooks_config(
    target_path: str | None = None,
    *,
    python_exe: str = "python3",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Install or safely merge AGY hooks (including PostToolUse) into `target_path`."""
    dest = os.path.realpath(os.path.expanduser(target_path or GLOBAL_HOOKS_PATH))
    existing: dict[str, Any] = {}
    if os.path.exists(dest):
        with open(dest, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if not isinstance(loaded, dict):
            raise ValueError(f"Existing hooks config must be a JSON object: {dest}")
        existing = loaded

    merged, meta = merge_hooks_config(existing, python_exe=python_exe)
    backup_path = ""
    if not dry_run:
        parent = os.path.dirname(dest)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        if os.path.exists(dest) and meta["added_groups"]:
            backup_path = f"{dest}.bak"
            with open(dest, "r", encoding="utf-8") as orig, open(backup_path, "w", encoding="utf-8") as bkp:
                bkp.write(orig.read())
            os.chmod(backup_path, 0o600)
        payload = json.dumps(merged, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".hooks_", dir=parent, text=True)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tfh:
                tfh.write(payload)
                tfh.flush()
                os.fsync(tfh.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, dest)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    return {
        "target_path": dest,
        "dry_run": dry_run,
        "backup_path": backup_path,
        "has_post_tool_use": _config_has_event_cmd(merged, "PostToolUse", _is_post_tool_use_command),
        **meta,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AGY Rule Registry & safe hooks.json installer.")
    parser.add_argument("--install-hooks", nargs="?", const=GLOBAL_HOOKS_PATH, metavar="PATH", help="Safely merge AGY hooks (including PostToolUse) into hooks.json")
    parser.add_argument("--python-exe", default="python3", help="Python interpreter for hook commands")
    parser.add_argument("--dry-run", action="store_true", help="Preview merge without modifying files")
    args = parser.parse_args(argv)
    if args.install_hooks:
        res = install_hooks_config(args.install_hooks, python_exe=args.python_exe, dry_run=bool(args.dry_run))
        print(json.dumps(res, indent=2))
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

