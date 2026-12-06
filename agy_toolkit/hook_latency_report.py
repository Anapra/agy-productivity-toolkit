#!/usr/bin/env python3
"""
Read-Only Hook Latency & Decision Reporter (Python 3.11+, stdlib-only).
Evaluates JSONL telemetry against fixed P95 budgets:
  - PreToolUse:   P95 < 25 ms
  - SessionStart: P95 < 300 ms
  - Stop:         P95 < 200 ms
"""
from __future__ import annotations

import argparse
import json
import math
import os
from collections import Counter
from typing import Any

DEFAULT_TELEMETRY_PATH = os.path.expanduser("~/.gemini/antigravity-cli/telemetry/hooks.jsonl")

BUDGETS_MS: dict[str, float] = {
    "PreToolUse": 25.0,
    "SessionStart": 300.0,
    "Stop": 200.0,
}

SESSION_START_SUBSPANS = (
    "miner_ms",
    "git_ms",
    "personal_briefing_ms",
    "staging_read_ms",
)

STOP_FUNNEL_KEYS = (
    "transcript_lines_read",
    "new_steps_delta",
    "candidates_staged",
    "secret_rejected_count",
    "excerpt_redacted_count",
)


def nearest_rank_percentile(values: list[float], pct: float) -> float:
    """Deterministic nearest-rank percentile (rounded to 3 decimals)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 3)


def summarize_durations(values: list[float]) -> dict[str, float]:
    if not values:
        return {"p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0}
    return {
        "p50_ms": nearest_rank_percentile(values, 50.0),
        "p95_ms": nearest_rank_percentile(values, 95.0),
        "max_ms": round(max(values), 3),
    }


def load_events(path: str) -> list[dict[str, Any]]:
    if not path or not os.path.exists(path):
        return []
    events: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            raw = line.strip()
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    events.append(parsed)
            except Exception:
                pass
    return events


def build_report(events: list[dict[str, Any]]) -> dict[str, Any]:
    by_hook: dict[str, list[dict[str, Any]]] = {h: [] for h in BUDGETS_MS}
    for ev in events:
        hook = str(ev.get("hook", ""))
        if hook in by_hook:
            by_hook[hook].append(ev)

    hooks_summary: dict[str, Any] = {}
    overall_status = "PASS"

    for hook, budget_ms in BUDGETS_MS.items():
        rows = by_hook[hook]
        durations = [float(r["duration_ms"]) for r in rows if isinstance(r.get("duration_ms"), (int, float))]
        stats = summarize_durations(durations)
        error_count = sum(1 for r in rows if r.get("ok") is False or r.get("error"))
        timeout_count = sum(1 for r in rows if r.get("timed_out") is True)

        if not durations:
            status = "NO_DATA"
        elif stats["p95_ms"] < budget_ms:
            status = "PASS"
        else:
            status = "BREACH"
            overall_status = "BREACH"

        entry: dict[str, Any] = {
            "count": len(rows),
            "error_count": error_count,
            "timeout_count": timeout_count,
            "budget_ms": budget_ms,
            "status": status,
            **stats,
        }

        if hook == "PreToolUse":
            decision_counts = Counter(str(r.get("decision", "unknown")) for r in rows)
            rule_counts = Counter(str(r.get("rule_id", "unknown")) for r in rows)
            total = len(rows)
            friction = decision_counts.get("ask", 0) + decision_counts.get("force_ask", 0)
            entry["decisions"] = dict(decision_counts)
            entry["friction_ratio"] = round(friction / total, 4) if total else 0.0
            entry["top_rules"] = dict(rule_counts.most_common(10))

        elif hook == "SessionStart":
            subspans: dict[str, dict[str, float]] = {}
            for key in SESSION_START_SUBSPANS:
                vals = [float(r[key]) for r in rows if isinstance(r.get(key), (int, float))]
                subspans[key] = summarize_durations(vals)
            entry["subspans"] = subspans
            entry["total_pending_seen"] = sum(
                int(r.get("pending_count", 0)) for r in rows if isinstance(r.get("pending_count"), (int, float))
            )
            entry["total_quarantined_seen"] = sum(
                int(r.get("quarantined_pending_count", 0))
                for r in rows
                if isinstance(r.get("quarantined_pending_count"), (int, float))
            )

        elif hook == "Stop":
            funnel = {
                k: sum(int(r.get(k, 0)) for r in rows if isinstance(r.get(k), (int, float)))
                for k in STOP_FUNNEL_KEYS
            }
            entry["funnel"] = funnel

        hooks_summary[hook] = entry

    return {
        "total_events": len(events),
        "overall_status": overall_status,
        "hooks": hooks_summary,
    }


def format_human_report(report: dict[str, Any], path: str) -> str:
    lines = [
        f"Hook Latency Report ({path})",
        f"Total events: {report['total_events']} | Overall: {report['overall_status']}",
        "-" * 72,
    ]
    for hook, data in report["hooks"].items():
        lines.append(
            f"{hook:13s} | status={data['status']:7s} | n={data['count']:4d} | "
            f"P50={data['p50_ms']:7.3f}ms | P95={data['p95_ms']:7.3f}ms "
            f"(budget<{data['budget_ms']:.0f}ms) | max={data['max_ms']:7.3f}ms | err={data['error_count']}"
        )
        if hook == "PreToolUse" and data["count"]:
            lines.append(f"  decisions={data['decisions']} | friction_ratio={data['friction_ratio']:.2%}")
        elif hook == "SessionStart" and data["count"]:
            parts = [f"{k}={v['p95_ms']:.2f}ms(p95)" for k, v in data["subspans"].items()]
            lines.append(f"  timeouts={data['timeout_count']} | " + " | ".join(parts))
        elif hook == "Stop" and data["count"]:
            lines.append(f"  funnel={data['funnel']}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-Only Hook Latency & Decision Reporter", allow_abbrev=False)
    parser.add_argument("--path", default=None, help="Path to telemetry hooks.jsonl")
    parser.add_argument("--since", default=None, help="Filter events with ts >= ISO-8601 timestamp/date")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    args = parser.parse_args()

    target = args.path or os.environ.get("AGENT_TELEMETRY_PATH", "").strip() or DEFAULT_TELEMETRY_PATH
    events = load_events(target)
    if args.since:
        since_str = args.since.strip()
        events = [ev for ev in events if str(ev.get("ts") or "") >= since_str]
    report = build_report(events)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_human_report(report, target))


if __name__ == "__main__":
    main()
