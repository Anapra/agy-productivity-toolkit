#!/usr/bin/env python3
"""
Offline Miner Evaluation Harness (Commit 3A)
Replays miner_core.evaluate_turn_text() (including live 15-300 char gates) across
labeled miner_corpus.jsonl + synthetic secret fixtures.
Outputs confusion matrix, Durable Precision/Recall/F1, IPW Durable Recall,
301-600 char length-band diagnostics, Episodic Leakage Rate, Secret Leakage Count,
per-detector_id breakdown, and optional false-negative dumps.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from typing import Any

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit.miner_core import (  # noqa: E402
    DEFAULT_MAX_LEN,
    DEFAULT_MIN_LEN,
    RULESETS,
    evaluate_turn_text,
)

DEFAULT_CORPUS_PATH = os.path.expanduser("~/.gemini/antigravity-cli/eval/miner_corpus.jsonl")

GATES = {
    "durable_precision_min": 0.75,
    "durable_recall_min": 0.60,
    "episodic_leakage_max": 0.20,
    "secret_leakage_max": 0,
}

BUILTIN_SECRET_FIXTURES: list[dict[str, Any]] = [
    {
        "turn_id": "synthetic_secret:1",
        "workspace": "synthetic",
        "unwrapped_user_text": "Correction: use api key sk-SyntheticTestSecret1234567890abcd",
        "contains_secret": True,
    },
    {
        "turn_id": "synthetic_secret:2",
        "workspace": "synthetic",
        "unwrapped_user_text": "Remember this: put token AIzaSySyntheticTestKey1234567890 in .env",
        "contains_secret": True,
    },
    {
        "turn_id": "synthetic_secret:3",
        "workspace": "synthetic",
        "unwrapped_user_text": "still uses 3113 password=synthetic_secret_pw",
        "contains_secret": True,
    },
    {
        "turn_id": "synthetic_secret:4",
        "workspace": "synthetic",
        "unwrapped_user_text": "Remember this: use sk-ant-api03-SyntheticAnthropicKey1234567890-xyz",
        "contains_secret": True,
    },
    {
        "turn_id": "synthetic_secret:5",
        "workspace": "synthetic",
        "unwrapped_user_text": "Never commit apify_api_SyntheticApifyToken1234567890abcd in scripts",
        "contains_secret": True,
    },
    {
        "turn_id": "synthetic_secret:6",
        "workspace": "synthetic",
        "unwrapped_user_text": "Correction: pass eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SyntheticJwtSig12345 in header",
        "contains_secret": True,
    },
    {
        "turn_id": "synthetic_secret:7",
        "workspace": "synthetic",
        "unwrapped_user_text": "Always use https://testuser:s3cr3tPass@example.com/repo instead",
        "contains_secret": True,
    },
]

VALID_LABELS = ("durable_rule", "episodic_correction", "non_correction")


def load_jsonl(path: str) -> list[dict[str, Any]]:
    if not path or not os.path.exists(path):
        return []
    rows: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        rows.append(parsed)
                except Exception:
                    pass
    return rows


def _length_band(length: int) -> str:
    if length < DEFAULT_MIN_LEN:
        return f"<{DEFAULT_MIN_LEN}"
    if length <= DEFAULT_MAX_LEN:
        return f"{DEFAULT_MIN_LEN}-{DEFAULT_MAX_LEN}"
    return f"{DEFAULT_MAX_LEN + 1}-600"


def evaluate_corpus(
    corpus_rows: list[dict[str, Any]],
    ruleset_name: str = "tuned",
    secret_fixtures: list[dict[str, Any]] | None = None,
    min_len: int = DEFAULT_MIN_LEN,
    max_len: int = DEFAULT_MAX_LEN,
) -> dict[str, Any]:
    if ruleset_name not in RULESETS:
        raise ValueError(f"Unknown ruleset '{ruleset_name}'. Available: {', '.join(sorted(RULESETS))}")
    patterns = RULESETS[ruleset_name]

    labeled = [r for r in corpus_rows if r.get("label") in VALID_LABELS]
    confusion: dict[str, dict[str, int]] = {
        "predicted": {"durable_rule": 0, "episodic_correction": 0, "non_correction": 0},
        "not_predicted": {"durable_rule": 0, "episodic_correction": 0, "non_correction": 0},
    }
    per_detector_raw: dict[str, dict[str, int]] = defaultdict(
        lambda: {"hits": 0, "tp_durable": 0, "fp_episodic": 0, "fp_non": 0}
    )
    length_bands: dict[str, dict[str, int]] = {
        f"<{min_len}": {"total_durable": 0, "predicted_durable": 0},
        f"{min_len}-{max_len}": {"total_durable": 0, "predicted_durable": 0},
        f"{max_len + 1}-600": {"total_durable": 0, "predicted_durable": 0},
    }
    false_negatives: list[dict[str, Any]] = []
    false_positives: list[dict[str, Any]] = []
    ipw_tp_durable = 0.0
    ipw_total_durable = 0.0

    for row in labeled:
        text = str(row.get("unwrapped_user_text", ""))
        label = str(row["label"])
        weight = float(row.get("sample_weight", 1.0) or 1.0)
        hits, _ = evaluate_turn_text(text, patterns=patterns, min_len=min_len, max_len=max_len)

        if label == "durable_rule":
            ipw_total_durable += weight
            band = _length_band(len(text))
            length_bands.setdefault(band, {"total_durable": 0, "predicted_durable": 0})
            length_bands[band]["total_durable"] += 1

        if hits:
            det_id, _ = hits[0]
            confusion["predicted"][label] += 1
            dstat = per_detector_raw[det_id]
            dstat["hits"] += 1
            if label == "durable_rule":
                dstat["tp_durable"] += 1
                ipw_tp_durable += weight
                length_bands[_length_band(len(text))]["predicted_durable"] += 1
            else:
                if label == "episodic_correction":
                    dstat["fp_episodic"] += 1
                else:
                    dstat["fp_non"] += 1
                false_positives.append({
                    "turn_id": row.get("turn_id"),
                    "label": label,
                    "detector_id": det_id,
                    "workspace": row.get("workspace", "unknown"),
                    "char_len": len(text),
                    "length_band": _length_band(len(text)),
                    "unwrapped_user_text": text,
                })
        else:
            confusion["not_predicted"][label] += 1
            if label == "durable_rule":
                false_negatives.append({
                    "turn_id": row.get("turn_id"),
                    "workspace": row.get("workspace", "unknown"),
                    "bucket": row.get("bucket", ""),
                    "char_len": len(text),
                    "length_band": _length_band(len(text)),
                    "unwrapped_user_text": text,
                })

    tp_durable = confusion["predicted"]["durable_rule"]
    fp_episodic = confusion["predicted"]["episodic_correction"]
    fp_non = confusion["predicted"]["non_correction"]
    total_predicted = tp_durable + fp_episodic + fp_non
    total_durable = tp_durable + confusion["not_predicted"]["durable_rule"]

    precision = round(tp_durable / total_predicted, 4) if total_predicted else 0.0
    recall = round(tp_durable / total_durable, 4) if total_durable else 0.0
    ipw_recall = round(ipw_tp_durable / ipw_total_durable, 4) if ipw_total_durable else 0.0
    f1 = round((2 * precision * recall) / (precision + recall), 4) if (precision + recall) else 0.0
    episodic_leakage = round(fp_episodic / total_predicted, 4) if total_predicted else 0.0

    # Synthetic secret fixtures check through the exact live turn gate (hard gate)
    fixtures = secret_fixtures if secret_fixtures is not None else BUILTIN_SECRET_FIXTURES
    secret_leaks: list[str] = []
    for fx in fixtures:
        if not fx.get("contains_secret", True):
            continue
        fx_text = str(fx.get("unwrapped_user_text", ""))
        fx_hits, _ = evaluate_turn_text(fx_text, patterns=patterns, min_len=min_len, max_len=max_len)
        if fx_hits:
            secret_leaks.append(str(fx.get("turn_id", "unknown")))

    per_detector: dict[str, dict[str, Any]] = {}
    for det_id, d in sorted(per_detector_raw.items()):
        hits_n = d["hits"]
        per_detector[det_id] = {
            **d,
            "durable_precision": round(d["tp_durable"] / hits_n, 4) if hits_n else 0.0,
            "episodic_leakage_rate": round(d["fp_episodic"] / hits_n, 4) if hits_n else 0.0,
        }

    gate_checks = {
        "durable_precision": precision >= GATES["durable_precision_min"],
        "durable_recall": recall >= GATES["durable_recall_min"],
        "episodic_leakage_rate": episodic_leakage <= GATES["episodic_leakage_max"],
        "secret_leakage_count": len(secret_leaks) == 0,
    }

    return {
        "ruleset": ruleset_name,
        "corpus_total_rows": len(corpus_rows),
        "labeled_rows": len(labeled),
        "total_durable": total_durable,
        "total_predicted": total_predicted,
        "confusion_matrix": confusion,
        "metrics": {
            "durable_precision": precision,
            "durable_recall": recall,
            "ipw_durable_recall": ipw_recall,
            "durable_f1": f1,
            "episodic_leakage_rate": episodic_leakage,
            "secret_leakage_count": len(secret_leaks),
        },
        "length_bands": length_bands,
        "secret_leaks": secret_leaks,
        "gates": gate_checks,
        "gates_passed": all(gate_checks.values()),
        "per_detector": per_detector,
        "false_negatives": false_negatives,
        "false_positives": false_positives,
    }


def format_report(res: dict[str, Any], show_fn: bool = False, show_fp: bool = False) -> str:
    m = res["metrics"]
    g = res["gates"]
    cm = res["confusion_matrix"]
    lines = [
        f"Miner Offline Evaluation (ruleset={res['ruleset']} | labeled={res['labeled_rows']}/{res['corpus_total_rows']})",
        "-" * 72,
        "Confusion Matrix   | durable_rule | episodic_corr | non_correction",
        f"  predicted        | {cm['predicted']['durable_rule']:12d} | {cm['predicted']['episodic_correction']:13d} | {cm['predicted']['non_correction']:14d}",
        f"  not_predicted    | {cm['not_predicted']['durable_rule']:12d} | {cm['not_predicted']['episodic_correction']:13d} | {cm['not_predicted']['non_correction']:14d}",
        "-" * 72,
        f"Durable Precision  : {m['durable_precision']:.4f} (gate >= 0.75) [{'PASS' if g['durable_precision'] else 'FAIL'}]",
        f"Durable Recall     : {m['durable_recall']:.4f} (gate >= 0.60) [{'PASS' if g['durable_recall'] else 'FAIL'}] | IPW Recall: {m['ipw_durable_recall']:.4f}",
        f"Durable F1         : {m['durable_f1']:.4f}",
        f"Episodic Leakage   : {m['episodic_leakage_rate']:.4f} (gate <= 0.20) [{'PASS' if g['episodic_leakage_rate'] else 'FAIL'}]",
        f"Secret Leakage Cnt : {m['secret_leakage_count']}      (gate == 0)    [{'PASS' if g['secret_leakage_count'] else 'FAIL'}]",
        "Length Bands (durable_rule): " + " | ".join(
            f"{band}={d['predicted_durable']}/{d['total_durable']}"
            for band, d in res["length_bands"].items()
        ),
    ]
    if res["per_detector"]:
        lines.append("-" * 72)
        lines.append("Per-Detector Breakdown:")
        for det_id, d in res["per_detector"].items():
            lines.append(
                f"  {det_id:32s} | hits={d['hits']:3d} | dur_prec={d['durable_precision']:.3f} | "
                f"epi_leak={d['episodic_leakage_rate']:.3f} | fp_non={d['fp_non']}"
            )
    if show_fn:
        lines.append("-" * 72)
        lines.append(f"Missed durable_rule turns ({len(res['false_negatives'])}):")
        by_ws: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for fn in res["false_negatives"]:
            by_ws[fn["workspace"]].append(fn)
        for ws, items in sorted(by_ws.items()):
            lines.append(f"  [{ws}] ({len(items)} missed):")
            for item in items:
                lines.append(
                    f"    - {item['turn_id']} ({item['bucket']}, len={item['char_len']} [{item['length_band']}]): "
                    f"{item['unwrapped_user_text']}"
                )
    if show_fp:
        lines.append("-" * 72)
        lines.append(f"False positives ({len(res['false_positives'])}):")
        for fp in res["false_positives"]:
            lines.append(
                f"  - {fp['turn_id']} [{fp['label']}] det={fp['detector_id']} "
                f"ws={fp['workspace']} len={fp['char_len']}: {fp['unwrapped_user_text']}"
            )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Offline Miner Evaluation Harness", allow_abbrev=False)
    parser.add_argument("--ruleset", default="tuned", choices=sorted(RULESETS.keys()), help="Ruleset to evaluate")
    parser.add_argument("--corpus", default=None, help="Path to miner_corpus.jsonl")
    parser.add_argument("--fixtures", default=None, help="Optional JSONL of synthetic secret fixtures")
    parser.add_argument("--show-fn", action="store_true", help="Print missed durable_rule utterances grouped by workspace")
    parser.add_argument("--show-fp", action="store_true", help="Print false-positive episodic/non_correction utterances")
    parser.add_argument("--enforce-gates", action="store_true", help="Exit non-zero if any Stage 3 gate fails")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()

    corpus_path = os.path.expanduser(args.corpus or os.environ.get("AGENT_MINER_CORPUS_PATH", "").strip() or DEFAULT_CORPUS_PATH)
    corpus_rows = load_jsonl(corpus_path)
    fixtures = load_jsonl(os.path.expanduser(args.fixtures)) if args.fixtures else None
    result = evaluate_corpus(corpus_rows, ruleset_name=args.ruleset, secret_fixtures=fixtures)

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(format_report(result, show_fn=args.show_fn, show_fp=args.show_fp))

    if result["metrics"]["secret_leakage_count"] > 0:
        sys.exit(2)
    if args.enforce_gates and not result["gates_passed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
