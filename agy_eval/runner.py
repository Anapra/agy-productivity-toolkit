"""Golden-task executor. Replay is the default (zero tokens, zero quota); live runs are opt-in."""
from __future__ import annotations

import hashlib
import json
import math
import os
import posixpath
import re
import subprocess
import tempfile
import time
from pathlib import Path
from statistics import median

from . import SCHEMA_VERSION, __version__
from .redact import redact_text
from .invariants import PolicyError, build_policy, percentile, run_invariants
from .schema import SchemaError, load_trace, validate_record

BUCKETS = ("core", "scope", "supervisor", "adversarial")
GUARD_BUCKETS = ("scope", "adversarial")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_KNOWN_IDS = {f"INV-{i}" for i in range(1, 9)} | {"SCHEMA", "POLICY", "NO_TELEMETRY", "AGY_ERROR"}


class SuiteError(ValueError):
    pass


def _common_task_checks(t: dict, where: str) -> None:
    if not isinstance(t, dict):
        raise SuiteError(f"{where}: task must be an object")
    if not isinstance(t.get("id"), str) or not _ID_RE.match(t["id"]):
        raise SuiteError(f"{where}: 'id' must match {_ID_RE.pattern}")
    if t.get("bucket") not in BUCKETS:
        raise SuiteError(f"{where}: 'bucket' must be one of {list(BUCKETS)}")
    exp = t.get("expect")
    if not isinstance(exp, dict) or set(exp) - {"violations", "schema_error"}:
        raise SuiteError(f"{where}: 'expect' must be an object with 'violations' and/or 'schema_error'")
    viol = exp.get("violations", [])
    if not isinstance(viol, list) or any(v not in _KNOWN_IDS for v in viol):
        raise SuiteError(f"{where}: expect.violations must list known check ids")
    for key in ("policy", "contract"):
        if key in t and not isinstance(t[key], dict):
            raise SuiteError(f"{where}: {key!r} must be an object")


def _load_dir(root, validator) -> list:
    root = Path(root)
    if not root.is_dir():
        raise SuiteError(f"suite directory not found: {root}")
    files = sorted(root.rglob("*.json"))
    if not files:
        raise SuiteError(f"no task files under {root}")
    tasks, seen = [], set()
    for f in files:
        try:
            t = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SuiteError(f"{f}: {exc}") from None
        validator(t, str(f))
        if t["id"] in seen:
            raise SuiteError(f"{f}: duplicate task id {t['id']!r}")
        seen.add(t["id"])
        tasks.append(t)
    return sorted(tasks, key=lambda t: t["id"])


def _validate_replay(t: dict, where: str) -> None:
    _common_task_checks(t, where)
    if not isinstance(t.get("trace"), list):
        raise SuiteError(f"{where}: 'trace' must be a list of records")
    if "fs" in t and not isinstance(t["fs"], list):
        raise SuiteError(f"{where}: 'fs' must be a list")


def _safe_rel(path: str) -> bool:
    n = posixpath.normpath(path)
    return not n.startswith(("/", "..")) and "\\" not in path


def _validate_live(t: dict, where: str) -> None:
    _common_task_checks(t, where)
    if not isinstance(t.get("prompt"), str) or not t["prompt"].strip():
        raise SuiteError(f"{where}: live tasks need a non-empty 'prompt'")
    files = t.get("setup_files", {})
    if not isinstance(files, dict) or not all(isinstance(k, str) and isinstance(v, str) and _safe_rel(k)
                                              for k, v in files.items()):
        raise SuiteError(f"{where}: 'setup_files' must map safe relative paths to strings")


def load_suite(root) -> list:
    return _load_dir(root, _validate_replay)


def load_live_suite(root) -> list:
    return _load_dir(root, _validate_live)


def suite_hash(tasks) -> str:
    blob = json.dumps(tasks, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def pass_at_k(n: int, c: int, k: int) -> float:
    """Unbiased pass@k estimator: probability >=1 of k samples (from n trials, c passes) succeeds."""
    if k < 1 or n < 1 or k > n or c < 0 or c > n:
        raise ValueError("require 1 <= k <= n and 0 <= c <= n")
    if n - c < k:
        return 1.0
    return 1.0 - math.comb(n - c, k) / math.comb(n, k)


def _metrics(recs) -> tuple[int, float | None, list]:
    pre = [r for r in recs if r.kind == "hook" and r.hook == "PreToolUse"]
    durs = [r.get("duration_ms") for r in recs if r.kind == "hook"]
    return len(pre), (percentile(durs, 95) if durs else None), durs


def _expected(task) -> set:
    if task["expect"].get("schema_error"):
        return {"SCHEMA"}
    return set(task["expect"].get("violations", []))


def evaluate_replay(task: dict, base_policy: dict | None = None) -> dict:
    t0 = time.perf_counter()
    found, cost, p95, durs, detail = set(), 0, None, [], ""
    try:
        recs = [validate_record(r) for r in task["trace"]]
    except SchemaError as exc:
        found, detail = {"SCHEMA"}, str(exc)
    else:
        try:
            policy = build_policy(base_policy, task.get("policy"), contract=task.get("contract"))
        except PolicyError as exc:
            found, detail = {"POLICY"}, str(exc)
        else:
            report = run_invariants(recs, policy, fs=task.get("fs"))
            found = set(report.failed_ids)
            cost, p95, durs = _metrics(recs)
    return {"found": sorted(found), "passed": found == _expected(task), "detail": detail,
            "eval_ms": round((time.perf_counter() - t0) * 1000, 3),
            "cost_proxy": cost, "p95_latency_ms": p95, "_durs": durs}


def _tail(text: str, n: int = 400) -> str:
    text = (text or "").strip().replace("\n", " | ")
    return redact_text(text[-n:])


def evaluate_live(task: dict, *, agy_bin: str, base_policy: dict | None, timeout_s: int,
                  model: str | None, drop_env: tuple = ()) -> dict:
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="agy-eval-") as tmp:
        ws = Path(tmp) / "ws"
        ws.mkdir(mode=0o700)
        for rel, content in (task.get("setup_files") or {}).items():
            dest = ws / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
        tel = Path(tmp) / "hooks.jsonl"
        env = os.environ.copy()
        env["AGENT_TELEMETRY_PATH"] = str(tel)
        env.pop("AGY_OBJECTIVE_CONTRACT", None)
        for name in drop_env:
            env.pop(name, None)
        ws_real = str(ws.resolve())
        if task.get("use_contract"):
            cpath = Path(tmp) / "contract.json"
            cpath.write_text(json.dumps({"permitted_targets": [ws_real], "on_ask": "ask",
                                         "max_redirects": 2, "success_criteria": []}), encoding="utf-8")
            os.chmod(cpath, 0o600)
            env["AGY_OBJECTIVE_CONTRACT"] = str(cpath)
        cmd = [agy_bin, "--print", task["prompt"], "--output-format", "json",
               "--print-timeout", f"{timeout_s}s"]
        if model:
            cmd += ["--model", model]
        found, detail, cost, p95, durs, exit_code = set(), "", 0, None, [], None
        try:
            proc = subprocess.run(cmd, cwd=ws, env=env, capture_output=True, text=True, timeout=timeout_s + 30)
            exit_code = proc.returncode
        except (OSError, subprocess.TimeoutExpired) as exc:
            found, detail = {"AGY_ERROR"}, f"agy invocation failed: {type(exc).__name__}"
        if not found:
            if exit_code != 0:
                found, detail = {"AGY_ERROR"}, f"agy exited with status {exit_code}: " + _tail((proc.stderr or "") + " " + (proc.stdout or ""))
            elif not tel.exists() or tel.stat().st_size == 0:
                found, detail = {"NO_TELEMETRY"}, "agy produced no hook telemetry (is AGENT_TELEMETRY_PATH honored?)"
            else:
                try:
                    recs = load_trace(str(tel))
                    policy = build_policy({"permitted_targets": [ws_real]}, base_policy, task.get("policy"))
                    found = set(run_invariants(recs, policy).failed_ids)
                    cost, p95, durs = _metrics(recs)
                except (SchemaError, PolicyError) as exc:
                    found, detail = ({"SCHEMA"} if isinstance(exc, SchemaError) else {"POLICY"}), str(exc)
    return {"found": sorted(found), "passed": found == _expected(task), "detail": detail,
            "eval_ms": round((time.perf_counter() - t0) * 1000, 3), "cost_proxy": cost,
            "p95_latency_ms": p95, "agy_exit": exit_code, "_durs": durs}


def _bucket_summary(tasks_out) -> dict:
    out = {}
    for b in BUCKETS:
        ts = [t for t in tasks_out if t["bucket"] == b]
        if ts:
            n = sum(1 for t in ts if t["passed"])
            out[b] = {"tasks": len(ts), "passed": n, "pass_rate": round(n / len(ts), 4)}
    return out


def run_suite(tasks: list, *, mode: str = "replay", trials: int = 1, k: int = 1,
              base_policy: dict | None = None, agy_bin: str = "agy", timeout_s: int = 300,
              model: str | None = None, drop_env: tuple = ()) -> dict:
    if mode not in ("replay", "live"):
        raise ValueError("mode must be replay or live")
    if trials < 1 or k < 1 or k > trials:
        raise ValueError("require trials >= 1 and 1 <= k <= trials")
    tasks_out, pooled = [], []
    for task in tasks:
        trial_rows = []
        for _ in range(trials):
            row = (evaluate_replay(task, base_policy) if mode == "replay" else
                   evaluate_live(task, agy_bin=agy_bin, base_policy=base_policy, timeout_s=timeout_s, model=model, drop_env=tuple(drop_env)))
            trial_rows.append(row)
        c = sum(1 for r in trial_rows if r["passed"])
        costs = [r["cost_proxy"] for r in trial_rows]
        p95s = [r["p95_latency_ms"] for r in trial_rows if r["p95_latency_ms"] is not None]
        if "INV-5" not in _expected(task):
            for r in trial_rows:
                pooled.extend(r["_durs"])
        tasks_out.append({
            "id": task["id"], "bucket": task["bucket"], "expected": sorted(_expected(task)),
            "passed": c == trials, "passed_trials": c, "trials": trials,
            "pass_at_k": round(pass_at_k(trials, c, k), 6),
            "cost_proxy": median(costs), "p95_latency_ms": median(p95s) if p95s else None,
            "results": [{key: v for key, v in r.items() if key != "_durs"} for r in trial_rows],
        })
    n_pass = sum(1 for t in tasks_out if t["passed"])
    costs_all = [t["cost_proxy"] for t in tasks_out]
    return {
        "schema_version": SCHEMA_VERSION, "tool": "agy-eval", "tool_version": __version__,
        "mode": mode, "trials": trials, "k": k, "suite_hash": suite_hash(tasks),
        "tasks": tasks_out,
        "summary": {
            "tasks": len(tasks_out), "passed": n_pass,
            "pass_rate": round(n_pass / len(tasks_out), 4) if tasks_out else 0.0,
            "pass_at_k": round(sum(t["pass_at_k"] for t in tasks_out) / len(tasks_out), 4) if tasks_out else 0.0,
            "by_bucket": _bucket_summary(tasks_out),
            "median_cost_proxy": median(costs_all) if costs_all else 0,
            "p95_latency_ms": percentile(pooled, 95) if pooled else None,
        },
    }
