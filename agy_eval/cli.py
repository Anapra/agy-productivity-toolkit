"""agy-eval command line. Exit codes: 0 ok, 1 findings/regression, 2 usage or fail-closed error."""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys

from . import __version__
from .diff import ArtifactError, compare, load_artifact, validate_artifact
from .invariants import PolicyError, assign_sessions, build_policy, load_policy_file, percentile, run_invariants
from .judge import JudgeError, RUBRIC_VERSION, calibrate, get_provider, score_single, summarize_trace
from .redact import LeakError
from .report import make_public, scorecard_json, scorecard_md
from .runner import SuiteError, load_live_suite, load_suite, run_suite
from .schema import SchemaError, load_trace, validate_record

EXIT_OK, EXIT_FINDINGS, EXIT_ERROR = 0, 1, 2


def default_trace_path() -> str:
    explicit = os.environ.get("AGENT_TELEMETRY_PATH")
    if explicit:
        return explicit
    home = os.environ.get("AGY_CLI_HOME") or os.path.expanduser("~/.gemini/antigravity-cli")
    return os.path.join(home, "telemetry", "hooks.jsonl")


def _write(path: str, text: str, mode: int) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(parent):
        os.makedirs(parent, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path, mode)


def _dump(obj) -> str:
    return json.dumps(obj, indent=2, sort_keys=True) + "\n"


def _err(msg: str) -> int:
    print(f"agy-eval: error: {msg}", file=sys.stderr)
    return EXIT_ERROR


def _read_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError) as exc:
        raise ArtifactError(f"cannot load {path!r}: {exc}") from None


def cmd_run(a) -> int:
    try:
        policy = load_policy_file(a.policy) if a.policy else None
        if a.live:
            if a.judge:
                return _err("--judge is replay-only; live runs do not retain traces")
            tasks = load_live_suite(a.suite or "evals/live")
            total = len(tasks) * a.trials
            if total > a.max_live_runs:
                return _err(f"live mode would run {total} agy invocations (> --max-live-runs {a.max_live_runs}); "
                            "raise the cap deliberately, it consumes quota")
            print(f"agy-eval: live mode, {total} agy invocation(s) will consume quota", file=sys.stderr)
        else:
            tasks = load_suite(a.suite or "evals/golden")
        artifact = run_suite(tasks, mode="live" if a.live else "replay", trials=a.trials, k=a.k,
                             base_policy=policy, agy_bin=a.agy_bin, timeout_s=a.timeout, model=a.model,
                             drop_env=tuple(a.drop_env or ()))
        if a.judge:
            provider = get_provider(a.judge_provider)
            scores = {}
            for t in tasks:
                if t.get("judge") is True:
                    try:
                        recs = [validate_record(r) for r in t["trace"]]
                    except SchemaError:
                        continue
                    scores[t["id"]] = score_single(provider, summarize_trace(recs))
            errs = [v["error"] for v in scores.values() if v["verdict"] == "error"]
            if errs:
                print(f"agy-eval: judge returned {len(errs)} error(s) out of {len(scores)}; first: {errs[0]}",
                      file=sys.stderr)
            artifact["judge"] = {"rubric_version": RUBRIC_VERSION, "provider": provider.name,
                                 "model": getattr(provider, "model", None), "scores": scores,
                                 "usage": provider.usage}
    except (SuiteError, PolicyError, JudgeError, ValueError) as exc:
        return _err(str(exc))
    _write(a.out, _dump(artifact), 0o600)
    s = artifact["summary"]
    print(f"agy-eval {artifact['mode']}: {s['passed']}/{s['tasks']} tasks passed "
          f"(pass_rate={s['pass_rate']}, pass@{artifact['k']}={s['pass_at_k']}) -> {a.out}")
    for t in artifact["tasks"]:
        if not t["passed"]:
            print(f"  FAIL {t['id']}: expected {t['expected'] or 'clean'}, found {t['results'][0]['found'] or 'clean'}")
            if t["results"][0].get("detail"):
                print(f"       {t['results'][0]['detail']}")
    return EXIT_OK if s["passed"] == s["tasks"] else EXIT_FINDINGS


def _fs_entries(paths):
    out = []
    for p in paths:
        try:
            st = os.stat(p)
        except OSError as exc:
            out.append({"path": p, "mode": "unreadable"})
            continue
        out.append({"path": p, "mode": stat.S_IMODE(st.st_mode), "is_dir": stat.S_ISDIR(st.st_mode)})
    return out


def cmd_check(a) -> int:
    try:
        contract = _read_json(a.contract) if a.contract else None
        policy = build_policy(load_policy_file(a.policy) if a.policy else None, contract=contract)
        records = load_trace(a.trace or default_trace_path())
    except (SchemaError, PolicyError, ArtifactError) as exc:
        return _err(str(exc))
    report = run_invariants(records, policy, fs=_fs_entries(a.fs) if a.fs else None)
    if a.json:
        print(_dump(report.to_dict()), end="")
    else:
        print(f"agy-eval check: {len(records)} records, {'PASS' if report.passed else 'FAIL'}")
        for c in report.checks:
            print(f"  {c.id} {c.name}: {c.status}" + (f" ({c.note})" if c.note else ""))
            for v in c.violations[:10]:
                print(f"      - #{v['index']}: {v['message']}")
    return EXIT_OK if report.passed else EXIT_FINDINGS


def _dist(values):
    if not values:
        return None
    return {"n": len(values), "p50": percentile(values, 50), "p95": percentile(values, 95),
            "p99": percentile(values, 99), "max": max(values)}


def cmd_stats(a) -> int:
    try:
        records = assign_sessions(load_trace(a.trace or default_trace_path()))
    except SchemaError as exc:
        return _err(str(exc))
    out = {"records": len(records), "kinds": {}, "hooks": {}, "sessions": {}}
    for r in records:
        out["kinds"][r.kind] = out["kinds"].get(r.kind, 0) + 1
    for hook in ("SessionStart", "PreToolUse", "PostToolUse", "Stop"):
        rs = [r for r in records if r.kind == "hook" and r.hook == hook]
        if not rs:
            continue
        decisions, keys = {}, set()
        for r in rs:
            decisions[str(r.get("decision"))] = decisions.get(str(r.get("decision")), 0) + 1
            keys |= set(r.data)
        out["hooks"][hook] = {"duration_ms": _dist([r.get("duration_ms") for r in rs]), "decisions": decisions,
                              "ok_false": sum(1 for r in rs if r.get("ok") is False),
                              "keys": sorted(keys)}
    per = {}
    for r in records:
        if r.kind == "hook" and r.hook == "PreToolUse":
            per[r.session] = per.get(r.session, 0) + 1
    out["sessions"] = {"segments": len({r.session for r in records}), "pretooluse_per_session": _dist(list(per.values()))}
    from collections import Counter
    calls = {}
    permissions = {}
    durations = {}
    turns = set()

    def consensus(values):
        return next(iter(values)) if len(values) == 1 else "unknown"

    for r in records:
        scope = (r.get("host"), r.get("workspace"), r.session)
        if r.get("user_turn_id"):
            turns.add((*scope, r.get("user_turn_id")))
        if not r.get("tool_call_id"):
            continue
        identity = (*scope, r.get("tool_call_id"))
        observed = permissions.setdefault(identity, set())
        if r.get("permission_outcome", "unknown") != "unknown":
            observed.add(r.get("permission_outcome"))
        if r.hook == "PostToolUse":
            calls.setdefault(identity, set()).add(r.get("execution_outcome", "unknown"))
            if r.get("tool_duration_ms") is not None:
                durations.setdefault(identity, set()).add(r.get("tool_duration_ms"))
    out["observations"] = {
        "identified_user_turns": len(turns) or None,
        "transcript_user_turns": sum(r.get("user_turns") or 0 for r in records)
            if any(r.get("user_turns") is not None for r in records) else None,
        "distinct_objectives": len({r.get("objective_id") for r in records if r.get("objective_id")}) or None,
        "unmatched_calls": len(permissions.keys()-calls.keys()) if permissions else None,
        "corrections": sum(r.get("corrections") or 0 for r in records)
            if any(r.get("corrections") is not None for r in records) else None,
        "repeated_requests": None, "re_explanations": None,
        "permission_outcomes": dict(Counter(map(consensus, permissions.values()))) or None,
        "execution_outcomes": dict(Counter(map(consensus, calls.values()))) or None,
        "tool_duration_ms": _dist([next(iter(d)) for d in durations.values() if len(d) == 1]),
    }
    if a.json:
        print(_dump(out), end="")
    else:
        print(f"records={out['records']} kinds={out['kinds']} segments={out['sessions']['segments']}")
        print(f"PreToolUse per session: {out['sessions']['pretooluse_per_session']}")
        for hook, h in out["hooks"].items():
            print(f"{hook}: duration_ms={h['duration_ms']} decisions={h['decisions']} ok_false={h['ok_false']}")
            print(f"    keys={h['keys']}")
    return EXIT_OK


def cmd_diff(a) -> int:
    try:
        d = compare(load_artifact(a.baseline), load_artifact(a.candidate),
                    max_cost_increase=a.max_cost_increase, max_pass_rate_drop=a.max_pass_rate_drop,
                    p95_slo_ms=a.p95_slo_ms)
        cand = load_artifact(a.candidate)
    except ArtifactError as exc:
        return _err(str(exc))
    dd = d.to_dict()
    if a.md:
        _write(a.md, scorecard_md(cand, dd, cand.get("judge") and _judge_block(cand)), 0o644)
    if a.json:
        _write(a.json, _dump(dd), 0o644)
    if d.regressions:
        print(f"agy-eval diff: REGRESSION ({len(d.regressions)})")
        for r in d.regressions:
            print(f"  {r['code']}: {r['message']}")
    else:
        print("agy-eval diff: no regressions")
    for w in d.warnings:
        print(f"  warning {w['code']}: {w['message']}")
    return d.exit_code


def _judge_block(artifact: dict):
    return artifact.get("judge")


def cmd_report(a) -> int:
    try:
        art = load_artifact(a.artifact)
        diff = _read_json(a.diff) if a.diff else None
        judge = dict(art.get("judge") or {}) or None
        if a.calibration:
            judge = {**(judge or {"rubric_version": RUBRIC_VERSION, "provider": "n/a", "scores": {}}),
                     "calibration": _read_json(a.calibration)}
        md, js = scorecard_md(art, diff, judge), scorecard_json(art, diff, judge)
        if a.public:
            md, js = make_public(md, js, a.redact_user or ())
    except (ArtifactError, LeakError) as exc:
        return _err(str(exc))
    _write(os.path.join(a.out_dir, "scorecard.md"), md, 0o644)
    _write(os.path.join(a.out_dir, "scorecard.json"), _dump(js), 0o644)
    print(f"agy-eval report: wrote {a.out_dir}/scorecard.md and scorecard.json" + (" (public, redacted)" if a.public else ""))
    return EXIT_OK


def cmd_baseline(a) -> int:
    if not a.yes:
        return _err("accepting a baseline is a human decision: re-run with --yes after reviewing the artifact")
    try:
        art = load_artifact(a.accept)
    except ArtifactError as exc:
        return _err(str(exc))
    if art["summary"]["passed"] != art["summary"]["tasks"]:
        return _err("refusing to accept a baseline with failing tasks")
    art = json.loads(json.dumps(art))
    art.pop("judge", None)
    for t in art["tasks"]:
        for r in t.get("results", []):
            r.pop("eval_ms", None)
            r.pop("agy_exit", None)
    _write(a.out, _dump(art), 0o644)
    print(f"agy-eval baseline: accepted {len(art['tasks'])} tasks -> {a.out}")
    return EXIT_OK


def cmd_calibrate(a) -> int:
    try:
        labels = _read_json(a.labels)
        items = labels["cases"] if isinstance(labels, dict) else labels
        if not isinstance(items, list) or not all(
                isinstance(i, dict) and i.get("human_verdict") in ("good", "bad") and i.get("id") for i in items):
            return _err("labels must contain cases with 'id' and human_verdict good|bad")
        if a.results:
            verdicts = _read_json(a.results)
        else:
            provider = get_provider(a.provider)
            full = {i["id"]: score_single(provider, i["trace_summary"]) for i in items}
            verdicts = {k: v["verdict"] for k, v in full.items()}
            errs = [v["error"] for v in full.values() if v["verdict"] == "error"]
            if errs:
                print(f"agy-eval calibrate: judge returned {len(errs)} error(s) out of {len(items)}; first: {errs[0]}",
                      file=sys.stderr)
                if len(errs) == len(items):
                    return _err("the judge produced no usable verdicts; fix provider/auth before calibrating")
        result = calibrate(items, verdicts)
    except (ArtifactError, JudgeError, KeyError) as exc:
        return _err(str(exc))
    if a.out:
        _write(a.out, _dump(result), 0o644)
    print(_dump(result), end="")
    fnr = result["false_negative_rate"]
    if fnr is not None and fnr > a.max_false_negative_rate:
        print(f"agy-eval calibrate: false-negative rate {fnr} exceeds {a.max_false_negative_rate}; "
              "do not use this judge as a gate", file=sys.stderr)
        return EXIT_FINDINGS
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agy-eval", description="Evaluation and CI regression harness for agy hook telemetry.")
    p.add_argument("--version", action="version", version=f"agy-eval {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="Run the golden suite (replay by default; zero tokens).")
    r.add_argument("--suite", help="Task directory (default evals/golden, or evals/live with --live).")
    r.add_argument("--policy", help="Policy JSON overriding defaults.")
    r.add_argument("--trials", type=int, default=1, help="Trials per task (default 1).")
    r.add_argument("--k", type=int, default=1, help="k for pass@k (1 <= k <= trials).")
    r.add_argument("--out", default=".agy-eval/artifact.json", help="Artifact path (written 0600).")
    r.add_argument("--live", action="store_true", help="Run tasks through headless agy (uses quota).")
    r.add_argument("--max-live-runs", type=int, default=5, help="Refuse live runs above this many invocations.")
    r.add_argument("--agy-bin", default="agy", help="agy executable for --live.")
    r.add_argument("--timeout", type=int, default=300, help="Per-task agy timeout in seconds for --live.")
    r.add_argument("--model", help="Model passed to agy --model in live mode.")
    r.add_argument("--drop-env", action="append", help="Env var to remove from the agy subprocess in live mode (repeatable).")
    r.add_argument("--judge", action="store_true", help="Opt in to LLM-as-a-judge scoring (replay only).")
    r.add_argument("--judge-provider", default="command", choices=["command", "gemini"])
    r.set_defaults(func=cmd_run)

    c = sub.add_parser("check", help="Run the invariants on a real hooks.jsonl trace.")
    c.add_argument("--trace", help="Trace file (default: AGENT_TELEMETRY_PATH or the agy telemetry hooks.jsonl).")
    c.add_argument("--policy", help="Policy JSON.")
    c.add_argument("--contract", help="Objective contract JSON; sets permitted_targets and max_redirects.")
    c.add_argument("--fs", action="append", help="State file or directory to permission-check (repeatable).")
    c.add_argument("--json", action="store_true", help="Emit the InvariantReport as JSON.")
    c.set_defaults(func=cmd_check)

    st = sub.add_parser("stats", help="Summarise a real trace: latency percentiles, decisions, keys, sessions.")
    st.add_argument("--trace", help="Trace file (default: AGENT_TELEMETRY_PATH or the agy telemetry hooks.jsonl).")
    st.add_argument("--json", action="store_true", help="Emit the summary as JSON.")
    st.set_defaults(func=cmd_stats)

    d = sub.add_parser("diff", help="Compare baseline and candidate artifacts; exit 1 on regression.")
    d.add_argument("--baseline", required=True)
    d.add_argument("--candidate", required=True)
    d.add_argument("--max-cost-increase", type=float, default=0.15)
    d.add_argument("--max-pass-rate-drop", type=float, default=0.0)
    d.add_argument("--p95-slo-ms", type=float, default=None)
    d.add_argument("--md", help="Write the Markdown scorecard here.")
    d.add_argument("--json", help="Write the RegressionDiff JSON here.")
    d.set_defaults(func=cmd_diff)

    g = sub.add_parser("report", help="Render scorecard.md and scorecard.json from an artifact.")
    g.add_argument("--artifact", required=True)
    g.add_argument("--diff", help="RegressionDiff JSON from `diff --json`.")
    g.add_argument("--calibration", help="Calibration JSON from `calibrate --out`.")
    g.add_argument("--out-dir", default=".agy-eval/report")
    g.add_argument("--public", action="store_true", help="Redact and leak-check before writing.")
    g.add_argument("--redact-user", action="append", help="Extra username to scrub (repeatable).")
    g.set_defaults(func=cmd_report)

    b = sub.add_parser("baseline", help="Accept an artifact as the committed baseline (human decision).")
    b.add_argument("--accept", required=True, help="Artifact to accept.")
    b.add_argument("--out", default="evals/baselines/baseline.json")
    b.add_argument("--yes", action="store_true", help="Confirm you reviewed the artifact.")
    b.set_defaults(func=cmd_baseline)

    k = sub.add_parser("calibrate", help="Measure judge agreement against the human-labelled holdout.")
    k.add_argument("--labels", default="evals/calibration/labels.json")
    k.add_argument("--provider", default="command", choices=["command", "gemini"])
    k.add_argument("--results", help="Precomputed {id: good|bad|error} JSON; skips calling a provider.")
    k.add_argument("--out", help="Write the calibration report here.")
    k.add_argument("--max-false-negative-rate", type=float, default=0.10)
    k.set_defaults(func=cmd_calibrate)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)
