#!/usr/bin/env python3
"""
Miner Evaluation Corpus Builder & Blind Interactive Labeler (Commit 3A)
- Reads conversation_summaries.db and brain/*/transcript.jsonl read-only.
- Hard-excludes AGY_PRIVATE_DIR, empty workspace_uris, turns <10 or >600 chars,
  and real secret-bearing turns (counted to stderr, never written to corpus JSONL).
- Defaults to exporting 100% of eligible background turns (bg_rate=1.0) with sample_weight=1.0
  for zero-variance population recall; supports --bg-rate < 1.0 with IPW sample_weight.
- Idempotent merge by turn_id preserves existing labels & notes while refreshing sample_weight.
- Blind --label CLI shuffles unlabeled order (seed=42) and hides bucket & detector fields.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sqlite3
import sys
from typing import Any

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit.miner_core import (  # noqa: E402
    BRAIN_DIR,
    DB_PATH,
    PERSONAL_DIR,
    TUNED_CORRECTION_PATTERNS,
    _excerpt,
    _find_prior_agent_step,
    atomic_write_text,
    file_lock,
    has_secret_content,
    match_correction_patterns,
    parse_workspace_uris,
    transcript_references_private_dir,
    unwrap_user_request,
)

DEFAULT_CORPUS_PATH = os.path.expanduser("~/.gemini/antigravity-cli/eval/miner_corpus.jsonl")

CUE_PATTERNS = [
    r"(?i)\bdon'?t\b",
    r"(?i)\bdo not\b",
    r"(?i)\bnever\b",
    r"(?i)\balways\b",
    r"(?i)\bstop\b",
    r"(?i)\bavoid\b",
    r"(?i)\bprefer\b",
    r"(?i)\bremember\b",
    r"(?i)\bshould\b",
    r"(?i)\bwrong\b",
    r"(?i)\bproblem\b",
    r"(?i)\bissue\b",
    r"(?i)\binstead\b",
    r"(?i)\bwhy did\b",
    r"(?i)\btold\b",
    r"(?i)\bearlier\b",
    r"(?i)\bnext time\b",
    r"(?i)\bfrom now on\b",
    r"(?i)\bmake sure\b",
]

VALID_LABELS = ("durable_rule", "episodic_correction", "non_correction")


def _resolve_corpus_path(output_path: str | None = None) -> str:
    if output_path:
        return os.path.expanduser(output_path)
    env_p = os.environ.get("AGENT_MINER_CORPUS_PATH", "").strip()
    return os.path.expanduser(env_p) if env_p else DEFAULT_CORPUS_PATH


def load_corpus(corpus_path: str) -> list[dict[str, Any]]:
    if not os.path.exists(corpus_path):
        return []
    rows: list[dict[str, Any]] = []
    with open(corpus_path, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, dict) and parsed.get("turn_id"):
                        rows.append(parsed)
                except Exception:
                    pass
    return rows


def save_corpus_atomic(corpus_path: str, rows: list[dict[str, Any]]) -> None:
    parent = os.path.dirname(os.path.abspath(corpus_path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    content = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    with file_lock(corpus_path):
        atomic_write_text(corpus_path, content)
        os.chmod(corpus_path, 0o600)


def _has_cue(text: str) -> bool:
    return any(re.search(p, text) for p in CUE_PATTERNS)


def collect_stratified_corpus(
    db_path: str = DB_PATH,
    brain_dir: str = BRAIN_DIR,
    seed: int = 42,
    bg_rate: float = 1.0,
    min_len: int = 10,
    max_len: int = 600,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Scan transcripts read-only and build deterministic stratified candidate records."""
    if not (0.0 < bg_rate <= 1.0):
        raise ValueError("bg_rate must be in (0.0, 1.0].")

    stats = {
        "conversations_scanned": 0,
        "excluded_personal_convs": 0,
        "excluded_empty_ws_convs": 0,
        "excluded_secrets": 0,
        "tuned_hit": 0,
        "cue_near_miss": 0,
        "random_background": 0,
        "background_pool": 0,
    }
    if not os.path.exists(db_path):
        return [], stats

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db_rows = conn.execute(
        "SELECT conversation_id, workspace_uris FROM conversation_summaries ORDER BY conversation_id ASC"
    ).fetchall()
    conn.close()

    tuned_rows: list[dict[str, Any]] = []
    cue_rows: list[dict[str, Any]] = []
    bg_pool: list[dict[str, Any]] = []

    for cid, raw_uris in db_rows:
        parsed_uris = parse_workspace_uris(raw_uris)
        tp = os.path.join(brain_dir, cid, ".system_generated", "logs", "transcript.jsonl")
        if any(os.path.commonpath([ws, os.path.realpath(PERSONAL_DIR)]) == os.path.realpath(PERSONAL_DIR) for ws in parsed_uris) or (
            not parsed_uris and transcript_references_private_dir(tp, raw_uris)
        ):
            stats["excluded_personal_convs"] += 1
            continue
        if not parsed_uris:
            stats["excluded_empty_ws_convs"] += 1
            continue

        if not os.path.exists(tp):
            continue

        stats["conversations_scanned"] += 1
        ws_name = os.path.basename(parsed_uris[0].rstrip("/")) or "root"

        try:
            with open(tp, "r", encoding="utf-8") as f:
                steps = [json.loads(line) for line in f if line.strip()]
        except Exception:
            continue

        for i, step in enumerate(steps):
            if step.get("type") != "USER_INPUT":
                continue
            prior_agent = _find_prior_agent_step(steps, i)
            if prior_agent is None:
                continue

            unwrapped = unwrap_user_request(step.get("content", ""))
            if len(unwrapped) < min_len or len(unwrapped) > max_len:
                continue

            if has_secret_content(unwrapped):
                stats["excluded_secrets"] += 1
                continue

            step_idx = step.get("step_index", i)
            turn_id = f"{cid}:{step_idx}"
            matched = match_correction_patterns(unwrapped, patterns=TUNED_CORRECTION_PATTERNS)
            record = {
                "turn_id": turn_id,
                "workspace": ws_name,
                "bucket": "",
                "sample_weight": 1.0,
                "prior_agent_excerpt": _excerpt(prior_agent.get("content", "")),
                "unwrapped_user_text": unwrapped,
                "baseline_matched_detectors": [det for det, _ in matched],
                "label": None,
                "notes": "",
            }
            if matched:
                record["bucket"] = "tuned_hit"
                tuned_rows.append(record)
            elif _has_cue(unwrapped):
                record["bucket"] = "cue_near_miss"
                cue_rows.append(record)
            else:
                record["bucket"] = "random_background"
                bg_pool.append(record)

    bg_pool_sorted = sorted(bg_pool, key=lambda r: r["turn_id"])
    stats["background_pool"] = len(bg_pool_sorted)
    if bg_rate >= 1.0 or not bg_pool_sorted:
        sampled_bg = bg_pool_sorted
    else:
        sample_k = max(1, round(bg_rate * len(bg_pool_sorted)))
        rng = random.Random(seed)
        sampled_bg = rng.sample(bg_pool_sorted, min(sample_k, len(bg_pool_sorted)))
        bg_weight = round(len(bg_pool_sorted) / len(sampled_bg), 4)
        for r in sampled_bg:
            r["sample_weight"] = bg_weight

    combined = sorted(tuned_rows + cue_rows + sampled_bg, key=lambda r: r["turn_id"])
    stats["tuned_hit"] = len(tuned_rows)
    stats["cue_near_miss"] = len(cue_rows)
    stats["random_background"] = len(sampled_bg)
    return combined, stats


def build_and_merge_corpus(
    output_path: str | None = None,
    db_path: str = DB_PATH,
    brain_dir: str = BRAIN_DIR,
    seed: int = 42,
    bg_rate: float = 1.0,
) -> tuple[list[dict[str, Any]], dict[str, int], str]:
    target = _resolve_corpus_path(output_path)
    existing = {r["turn_id"]: r for r in load_corpus(target)}
    fresh_rows, stats = collect_stratified_corpus(
        db_path=db_path, brain_dir=brain_dir, seed=seed, bg_rate=bg_rate
    )

    merged_by_id: dict[str, dict[str, Any]] = dict(existing)
    for row in fresh_rows:
        tid = row["turn_id"]
        if tid in existing:
            prev = existing[tid]
            row["label"] = prev.get("label")
            row["notes"] = prev.get("notes", "")
        # Fresh row overwrites sample_weight while preserving label & notes
        merged_by_id[tid] = row

    final_rows = sorted(merged_by_id.values(), key=lambda r: r["turn_id"])
    save_corpus_atomic(target, final_rows)
    return final_rows, stats, target


def interactive_label(corpus_path: str, seed: int = 42) -> None:
    rows = load_corpus(corpus_path)
    if not rows:
        print(f"No corpus found at {corpus_path}. Run without --label first.")
        return

    unlabeled_indices = [idx for idx, r in enumerate(rows) if r.get("label") not in VALID_LABELS]
    print(f"Loaded {len(rows)} corpus turns ({len(unlabeled_indices)} unlabeled).")
    if not unlabeled_indices:
        print("All turns are already labeled.")
        return

    # Blind order: deterministically shuffle unlabeled indices so bucket order never leaks
    random.Random(seed).shuffle(unlabeled_indices)

    key_map = {
        "d": "durable_rule",
        "durable": "durable_rule",
        "e": "episodic_correction",
        "episodic": "episodic_correction",
        "n": "non_correction",
        "non_correction": "non_correction",
    }

    labeled_now = 0
    for pos, row_idx in enumerate(unlabeled_indices, 1):
        row = rows[row_idx]
        print("\n" + "=" * 72)
        print(f"[{pos}/{len(unlabeled_indices)}] {row['turn_id']} | ws={row['workspace']}")
        print(f"Prior agent: {row.get('prior_agent_excerpt', '')}")
        print(f"User text:   {row.get('unwrapped_user_text', '')}")
        print("-" * 72)
        while True:
            ans = input("Label [d]urable / [e]pisodic / [n]on_correction / [s]kip / [q]uit: ").strip().lower()
            if ans in ("q", "quit"):
                print(f"Stopped after labeling {labeled_now} turn(s).")
                return
            if ans in ("s", "skip", ""):
                break
            if ans in key_map:
                row["label"] = key_map[ans]
                note = input("Optional note (Enter to skip): ").strip()
                if note:
                    row["notes"] = note
                save_corpus_atomic(corpus_path, rows)
                labeled_now += 1
                break
            print("Invalid input. Use d, e, n, s, or q.")

    print(f"\nCompleted labeling pass. Newly labeled: {labeled_now} turn(s).")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build and label miner evaluation corpus", allow_abbrev=False)
    parser.add_argument("--output", default=None, help="Output corpus JSONL path")
    parser.add_argument("--label", action="store_true", help="Run blind interactive labeling CLI on unlabeled rows")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic sampling/shuffle seed")
    parser.add_argument("--bg-rate", type=float, default=1.0, help="Background sampling rate in (0.0, 1.0] (default 1.0 = full pool)")
    args = parser.parse_args()

    target = _resolve_corpus_path(args.output)
    if args.label:
        interactive_label(target, seed=args.seed)
        return

    rows, stats, saved_path = build_and_merge_corpus(output_path=target, seed=args.seed, bg_rate=args.bg_rate)
    labeled_count = sum(1 for r in rows if r.get("label") in VALID_LABELS)
    print(f"Corpus written: {saved_path}")
    print(
        f"Buckets: tuned_hit={stats['tuned_hit']} | cue_near_miss={stats['cue_near_miss']} | "
        f"random_background={stats['random_background']} (from {stats['background_pool']} pool)"
    )
    print(
        f"Total exported turns: {len(rows)} | Labeled: {labeled_count} | Unlabeled: {len(rows) - labeled_count} | "
        f"Excluded convs (personal={stats['excluded_personal_convs']}, empty_ws={stats['excluded_empty_ws_convs']})"
    )
    if stats["excluded_secrets"]:
        print(f"Excluded {stats['excluded_secrets']} real secret-bearing turn(s) from corpus.", file=sys.stderr)


if __name__ == "__main__":
    main()
