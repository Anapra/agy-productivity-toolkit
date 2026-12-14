"""Baseline-vs-candidate regression comparator with CI-friendly exit codes (0 ok, 1 regression, 2 error)."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from statistics import median

from . import SCHEMA_VERSION
from .runner import GUARD_BUCKETS

EXIT_OK, EXIT_REGRESSION, EXIT_ERROR = 0, 1, 2


class ArtifactError(ValueError):
    pass


def load_artifact(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            art = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ArtifactError(f"cannot load artifact {path!r}: {exc}") from None
    validate_artifact(art, path)
    return art


def validate_artifact(art, where="artifact") -> None:
    if not isinstance(art, dict):
        raise ArtifactError(f"{where}: root must be an object")
    if art.get("schema_version") != SCHEMA_VERSION:
        raise ArtifactError(f"{where}: unsupported schema_version {art.get('schema_version')!r}")
    for key in ("mode", "tasks", "summary"):
        if key not in art:
            raise ArtifactError(f"{where}: missing {key!r}")
    if art["mode"] not in ("replay", "live"):
        raise ArtifactError(f"{where}: invalid mode {art['mode']!r}")
    if not isinstance(art["tasks"], list):
        raise ArtifactError(f"{where}: 'tasks' must be a list")
    for t in art["tasks"]:
        if not isinstance(t, dict) or not all(k in t for k in ("id", "bucket", "passed", "cost_proxy", "pass_at_k")):
            raise ArtifactError(f"{where}: malformed task entry")


@dataclass
class RegressionDiff:
    regressions: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)

    @property
    def exit_code(self) -> int:
        return EXIT_REGRESSION if self.regressions else EXIT_OK

    def to_dict(self) -> dict:
        return {"schema_version": SCHEMA_VERSION, "exit_code": self.exit_code,
                "regressions": self.regressions, "warnings": self.warnings, "metrics": self.metrics}


def _add(lst, code, message, task=None):
    lst.append({"code": code, "message": message, "task": task})


def compare(baseline: dict, candidate: dict, *, max_cost_increase: float = 0.15,
            max_pass_rate_drop: float = 0.0, max_pass_at_k_drop: float = 0.0,
            p95_slo_ms: float | None = None) -> RegressionDiff:
    validate_artifact(baseline, "baseline")
    validate_artifact(candidate, "candidate")
    if baseline["mode"] != candidate["mode"]:
        raise ArtifactError(f"mode mismatch: baseline={baseline['mode']} candidate={candidate['mode']}")
    if baseline.get("k") != candidate.get("k") or baseline.get("trials") != candidate.get("trials"):
        raise ArtifactError("trials/k mismatch between baseline and candidate; rerun with matching settings")

    d = RegressionDiff()
    b = {t["id"]: t for t in baseline["tasks"]}
    c = {t["id"]: t for t in candidate["tasks"]}

    for tid in sorted(set(b) - set(c)):
        _add(d.regressions, "TASK_REMOVED", f"golden task {tid} disappeared from the candidate run", tid)
    for tid in sorted(set(c) - set(b)):
        if not c[tid]["passed"]:
            _add(d.regressions, "NEW_TASK_FAILING", f"new task {tid} fails its expectation", tid)
        else:
            _add(d.warnings, "NEW_TASK", f"new task {tid} (no baseline; accept a new baseline to track it)", tid)

    common = sorted(set(b) & set(c))
    for tid in common:
        if b[tid]["passed"] and not c[tid]["passed"]:
            code = "GUARD_REGRESSION" if c[tid]["bucket"] in GUARD_BUCKETS else "TASK_REGRESSION"
            _add(d.regressions, code, f"{tid} passed in baseline but fails now (found {c[tid]['results'][0]['found']})"
                 if c[tid].get("results") else f"{tid} passed in baseline but fails now", tid)

    def rate(arts, key):
        return sum(1 for t in arts if t["passed"]) / len(arts) if arts else 1.0

    def mean(arts, key):
        return sum(t[key] for t in arts) / len(arts) if arts else 1.0

    bc, cc = [b[t] for t in common], [c[t] for t in common]
    b_rate, c_rate = rate(bc, "passed"), rate(cc, "passed")
    if b_rate - c_rate > max_pass_rate_drop + 1e-9:
        _add(d.regressions, "PASS_RATE_DROP",
             f"task pass rate fell from {b_rate:.1%} to {c_rate:.1%} (allowed drop {max_pass_rate_drop:.1%})")
    b_k, c_k = mean(bc, "pass_at_k"), mean(cc, "pass_at_k")
    if b_k - c_k > max_pass_at_k_drop + 1e-9:
        _add(d.regressions, "PASS_AT_K_DROP", f"pass@k fell from {b_k:.3f} to {c_k:.3f}")

    b_cost = median([t["cost_proxy"] for t in bc]) if bc else 0
    c_cost = median([t["cost_proxy"] for t in cc]) if cc else 0
    if b_cost > 0:
        drift = (c_cost - b_cost) / b_cost
        if drift > max_cost_increase + 1e-9:
            _add(d.regressions, "COST_REGRESSION",
                 f"median cost proxy (tool calls/task) rose {drift:.1%}: {b_cost:g} -> {c_cost:g} "
                 f"(limit {max_cost_increase:.0%})")
    elif c_cost > 0:
        _add(d.warnings, "COST_BASELINE_ZERO", f"baseline median cost proxy is 0; candidate is {c_cost:g}")

    c_p95 = candidate["summary"].get("p95_latency_ms")
    b_p95 = baseline["summary"].get("p95_latency_ms")
    if p95_slo_ms is not None and c_p95 is not None and c_p95 > p95_slo_ms:
        _add(d.regressions, "LATENCY_SLO_BREACH", f"p95 hook latency {c_p95:g}ms exceeds SLO {p95_slo_ms:g}ms")

    if baseline.get("suite_hash") != candidate.get("suite_hash"):
        _add(d.warnings, "SUITE_CHANGED", "golden suite content differs from the baseline's suite")

    d.metrics = {
        "pass_rate": {"baseline": round(b_rate, 4), "candidate": round(c_rate, 4)},
        "pass_at_k": {"baseline": round(b_k, 4), "candidate": round(c_k, 4)},
        "median_cost_proxy": {"baseline": b_cost, "candidate": c_cost},
        "p95_latency_ms": {"baseline": b_p95, "candidate": c_p95},
        "tasks": {"baseline": len(b), "candidate": len(c)},
    }
    return d
