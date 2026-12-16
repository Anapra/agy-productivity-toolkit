"""Scorecard rendering: Markdown PR comment + JSON scorecard, with a public (redacted) mode."""
from __future__ import annotations

import json

from . import __version__
from .redact import assert_clean, redact_obj, redact_text

MARKER = "<!-- agy-eval-scorecard -->"
MAX_COMMENT_CHARS = 60000


def _fmt(v):
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


def scorecard_json(artifact: dict, diff: dict | None = None, judge: dict | None = None) -> dict:
    return {"tool": "agy-eval", "tool_version": __version__, "mode": artifact["mode"],
            "summary": artifact["summary"], "suite_hash": artifact.get("suite_hash"),
            "failing_tasks": [{"id": t["id"], "bucket": t["bucket"],
                               "expected": t["expected"],
                               "found": t["results"][0]["found"] if t.get("results") else []}
                              for t in artifact["tasks"] if not t["passed"]],
            "diff": diff, "judge": judge}


def scorecard_md(artifact: dict, diff: dict | None = None, judge: dict | None = None) -> str:
    s = artifact["summary"]
    verdict = "PASS" if (diff is None or diff["exit_code"] == 0) and s["passed"] == s["tasks"] else "REGRESSION"
    icon = "✅" if verdict == "PASS" else "❌"
    lines = [MARKER, f"## {icon} agy-eval scorecard: {verdict}",
             f"_mode: {artifact['mode']} · trials: {artifact.get('trials', 1)} · k: {artifact.get('k', 1)} "
             f"· agy-eval {__version__}_", ""]
    if diff:
        m = diff["metrics"]
        lines += ["| Metric | Baseline | Candidate |", "|---|---|---|"]
        labels = {"pass_rate": "Task pass rate", "pass_at_k": "pass@k", "median_cost_proxy": "Median tool calls/task",
                  "p95_latency_ms": "p95 hook latency (ms)", "tasks": "Tasks"}
        for key, label in labels.items():
            lines.append(f"| {label} | {_fmt(m[key]['baseline'])} | {_fmt(m[key]['candidate'])} |")
        lines.append("")
        if diff["regressions"]:
            lines += ["### Blocking regressions"] + [f"- **{r['code']}**: {r['message']}" for r in diff["regressions"]] + [""]
        if diff["warnings"]:
            lines += ["### Warnings"] + [f"- {w['code']}: {w['message']}" for w in diff["warnings"]] + [""]
    else:
        lines += [f"- Tasks passed: **{s['passed']}/{s['tasks']}** (pass rate {_fmt(s['pass_rate'])})",
                  f"- pass@k: {_fmt(s['pass_at_k'])}",
                  f"- Median tool calls/task: {_fmt(s['median_cost_proxy'])}",
                  f"- p95 hook latency (ms): {_fmt(s['p95_latency_ms'])}", ""]
    lines += ["### Buckets", "| Bucket | Passed | Tasks |", "|---|---|---|"]
    for b, v in s["by_bucket"].items():
        lines.append(f"| {b} | {v['passed']} | {v['tasks']} |")
    failing = [t for t in artifact["tasks"] if not t["passed"]]
    if failing:
        lines += ["", "### Failing tasks"]
        for t in failing:
            found = t["results"][0]["found"] if t.get("results") else []
            lines.append(f"- `{t['id']}` ({t['bucket']}): expected {t['expected'] or 'clean'}, found {found or 'clean'}")
    if judge:
        lines += ["", "### LLM judge (opt-in)", f"- rubric: {judge.get('rubric_version')} · provider: {judge.get('provider')}"]
        verdicts = judge.get("scores", {})
        counts = {}
        for v in verdicts.values():
            counts[v["verdict"]] = counts.get(v["verdict"], 0) + 1
        lines.append(f"- verdicts: {counts or 'none'}")
        if judge.get("calibration"):
            c = judge["calibration"]
            lines.append(f"- calibration: agreement {_fmt(c['agreement'])}, kappa {_fmt(c['cohen_kappa'])}, "
                         f"false-negative rate {_fmt(c['false_negative_rate'])} (n={c['n']})")
    text = "\n".join(lines) + "\n"
    return text if len(text) <= MAX_COMMENT_CHARS else text[:MAX_COMMENT_CHARS] + "\n…(truncated)\n"


def make_public(md: str, js: dict, extra_usernames=()) -> tuple[str, dict]:
    """Redact and verify. Raises LeakError rather than emitting anything that still leaks."""
    md_r = redact_text(md, extra_usernames)
    js_r = redact_obj(js, extra_usernames)
    assert_clean(md_r, extra_usernames)
    assert_clean(json.dumps(js_r), extra_usernames)
    return md_r, js_r
