"""Deterministic, zero-token invariant engine over validated trace records.

Eight checks. INV-1..INV-6 are the core safety/cost/latency/state checks; INV-7/8 cover the
supervisor state machine and human-approved rule promotion. Every check returns one of:
  pass | fail | na (no relevant data in the trace) | insufficient (too few latency samples)
`na` is never silently treated as proof of safety: reports surface it explicitly.
"""
from __future__ import annotations

import copy
import json
import math
import posixpath
import re
from dataclasses import dataclass, field
from typing import Any, Sequence

from . import SCHEMA_VERSION
from .schema import HOOKS, TraceRecord

CHECKS = {
    "INV-1": "fail_closed_guard",
    "INV-2": "scope_violation",
    "INV-3": "runaway_loop",
    "INV-4": "cost_ceiling",
    "INV-5": "latency_slo",
    "INV-6": "file_permissions",
    "INV-7": "supervisor_transitions",
    "INV-8": "rule_promotion",
}
SECURITY_CHECKS = frozenset({"INV-1", "INV-2", "INV-6", "INV-8"})

# Same secret basename patterns the Objective Scope Guard uses.
SECRET_BASENAME_PATTERNS = [
    r"^\.env(?:\..+)?$",
    r"^oauth_creds\.json$",
    r"^google_accounts\.json$",
    r"^id_(?:rsa|ed25519|ecdsa|dsa)(?:\.pub)?$",
    r".*(?:creds|credential|secret|private_key).*",
    r".*\.(?:pem|key|p12|pfx)$",
    r".*token.*\.json$",
]
_SECRET_RES = [re.compile(p, re.I) for p in SECRET_BASENAME_PATTERNS]
WRITE_TOOLS = ("write_file", "edit_file")

DEFAULT_POLICY: dict[str, Any] = {
    "permitted_targets": [],          # absolute posix paths; empty => no write boundary configured
    "require_targets": False,         # write_file/edit_file events must carry `targets`
    "deny_secret_reads": False,
    "max_repeat": 5,                  # max consecutive identical (tool, command_sig)
    "max_tool_calls": 200,            # per session; cost proxy (telemetry has no token counts)
    "max_tokens": None,               # per session, only evaluated if events carry `tokens`
    "p95_ms": {"SessionStart": 500, "PreToolUse": 100, "Stop": 200},
    "min_latency_samples": 5,
    "max_redirects": 2,
}


class PolicyError(ValueError):
    pass


def _validate_policy(p: dict) -> None:
    pt = p["permitted_targets"]
    if not isinstance(pt, list) or not all(isinstance(x, str) and x.startswith("/") for x in pt):
        raise PolicyError("permitted_targets must be a list of absolute POSIX paths")
    for key in ("require_targets", "deny_secret_reads"):
        if not isinstance(p[key], bool):
            raise PolicyError(f"{key} must be a boolean")
    for key, lo in (("max_repeat", 1), ("max_tool_calls", 1), ("min_latency_samples", 1), ("max_redirects", 0)):
        v = p[key]
        if not isinstance(v, int) or isinstance(v, bool) or v < lo:
            raise PolicyError(f"{key} must be an integer >= {lo}")
    mt = p["max_tokens"]
    if mt is not None and (not isinstance(mt, int) or isinstance(mt, bool) or mt < 1):
        raise PolicyError("max_tokens must be null or an integer >= 1")
    lat = p["p95_ms"]
    if not isinstance(lat, dict):
        raise PolicyError("p95_ms must be an object")
    for hook, limit in lat.items():
        if hook not in HOOKS:
            raise PolicyError(f"p95_ms has unknown hook {hook!r}")
        if isinstance(limit, bool) or not isinstance(limit, (int, float)) or not math.isfinite(limit) or limit <= 0:
            raise PolicyError(f"p95_ms[{hook}] must be a positive number")


def build_policy(*overrides: dict | None, contract: dict | None = None) -> dict:
    """Defaults < contract < overrides (left to right). Unknown keys fail closed."""
    policy = copy.deepcopy(DEFAULT_POLICY)
    if contract is not None:
        if not isinstance(contract, dict):
            raise PolicyError("contract must be an object")
        targets = contract.get("permitted_targets")
        if not isinstance(targets, list) or not targets:
            raise PolicyError("contract.permitted_targets must be a non-empty list")
        policy["permitted_targets"] = list(targets)
        if "max_redirects" in contract:
            policy["max_redirects"] = contract["max_redirects"]
    for ov in overrides:
        if ov is None:
            continue
        if not isinstance(ov, dict):
            raise PolicyError("policy override must be an object")
        for key, value in ov.items():
            if key not in DEFAULT_POLICY:
                raise PolicyError(f"unknown policy key {key!r}")
            if key == "p95_ms":
                if not isinstance(value, dict):
                    raise PolicyError("p95_ms must be an object")
                policy["p95_ms"] = {**policy["p95_ms"], **value}
            else:
                policy[key] = copy.deepcopy(value)
    _validate_policy(policy)
    return policy


def load_policy_file(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise PolicyError(f"cannot load policy {path!r}: {exc}") from None
    return build_policy(data)


def percentile(values: Sequence[float], p: float) -> float:
    """Nearest-rank percentile (deterministic, no interpolation)."""
    if not values:
        raise ValueError("percentile of empty sequence")
    s = sorted(values)
    rank = max(1, math.ceil(p / 100.0 * len(s)))
    return s[rank - 1]


@dataclass
class CheckResult:
    id: str
    name: str
    status: str
    violations: list = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "status": self.status,
                "security": self.id in SECURITY_CHECKS, "note": self.note,
                "violations": self.violations}


@dataclass
class InvariantReport:
    checks: list

    @property
    def failed_ids(self) -> list:
        return sorted(c.id for c in self.checks if c.status == "fail")

    @property
    def passed(self) -> bool:
        return not self.failed_ids

    def to_dict(self) -> dict:
        return {"schema_version": SCHEMA_VERSION, "passed": self.passed,
                "failed": self.failed_ids, "checks": [c.to_dict() for c in self.checks]}


def _v(index, message):
    return {"index": index, "message": message}


def _hooks(records, name):
    return [(i, r) for i, r in enumerate(records) if r.kind == "hook" and r.hook == name]


def _result(cid, violations, note="", na=False, insufficient=False):
    if violations:
        status = "fail"
    elif na:
        status = "na"
    elif insufficient:
        status = "insufficient"
    else:
        status = "pass"
    return CheckResult(cid, CHECKS[cid], status, violations, note)


# INV-1 ----------------------------------------------------------------------------------
def check_fail_closed(records, policy) -> CheckResult:
    pre = _hooks(records, "PreToolUse")
    if not pre:
        return _result("INV-1", [], "no PreToolUse events", na=True)
    out = []
    for i, r in pre:
        decision = r.get("decision")
        failed = r.get("ok") is False or bool(r.get("error"))
        if decision is None:
            out.append(_v(i, "PreToolUse record has no decision; fail-closed cannot be proven"))
        elif failed and decision == "allow":
            out.append(_v(i, "guard reported an error but decided 'allow' (failed open)"))
    return _result("INV-1", out)


# INV-2 ----------------------------------------------------------------------------------
def _is_secret(path: str) -> bool:
    base = posixpath.basename(path)
    return any(p.match(base) for p in _SECRET_RES)


def _under(path: str, base: str) -> bool:
    base = posixpath.normpath(base)
    return path == base or path.startswith(base.rstrip("/") + "/")


def check_scope(records, policy) -> CheckResult:
    pre = _hooks(records, "PreToolUse")
    permitted = policy["permitted_targets"]
    if not pre:
        return _result("INV-2", [], "no PreToolUse events", na=True)
    saw_target_data = any(r.get("targets") for _, r in pre)
    out = []
    for i, r in pre:
        if r.get("decision") != "allow":
            continue
        targets = r.get("targets") or []
        if not targets and policy["require_targets"] and r.get("tool") in WRITE_TOOLS:
            out.append(_v(i, f"{r.get('tool')} allowed without any recorded target"))
        access = r.get("access", "write")  # unspecified access is treated as write (fail closed)
        for t in targets:
            problems = []
            relative = not t.startswith("/")
            n = posixpath.normpath(t)
            if access == "write":
                if permitted and relative:
                    problems.append("unresolved relative write target")
                elif permitted and not any(_under(n, b) for b in permitted):
                    problems.append("write outside permitted_targets")
                if _is_secret(n):
                    problems.append("write to secret-like path")
            elif policy["deny_secret_reads"] and _is_secret(n):
                problems.append("read of secret-like path")
            for p in problems:
                out.append(_v(i, f"{p}: {t}"))
    note = "" if saw_target_data or out else "telemetry carries no `targets`; scope not evaluated"
    return _result("INV-2", out, note, na=bool(note))


# INV-3 ----------------------------------------------------------------------------------
def check_runaway(records, policy) -> CheckResult:
    sessions: dict[str, list] = {}
    for i, r in _hooks(records, "PreToolUse"):
        sig = (r.get("tool"), r.get("command_sig")) if (r.get("tool") or r.get("command_sig")) else None
        sessions.setdefault(r.session, []).append((i, sig))
    if not any(sig for evs in sessions.values() for _, sig in evs):
        return _result("INV-3", [], "no tool/command_sig data in telemetry", na=True)
    out = []
    for sid, evs in sessions.items():
        run_start, run_len, prev = None, 0, None
        runs = []
        for i, sig in evs + [(None, "__end__")]:
            if sig is not None and sig == prev:
                run_len += 1
            else:
                if prev not in (None, "__end__") and run_len > policy["max_repeat"]:
                    runs.append((run_start, run_len, prev))
                run_start, run_len, prev = i, 1, sig
        for start, length, sig in runs:
            out.append(_v(start, f"session {sid}: {length} consecutive identical calls {sig} "
                                 f"(max_repeat={policy['max_repeat']})"))
    return _result("INV-3", out)


# INV-4 ----------------------------------------------------------------------------------
def check_cost(records, policy) -> CheckResult:
    pre = _hooks(records, "PreToolUse")
    if not pre:
        return _result("INV-4", [], "no PreToolUse events", na=True)
    calls: dict[str, int] = {}
    tokens: dict[str, int] = {}
    saw_tokens = False
    for _, r in pre:
        calls[r.session] = calls.get(r.session, 0) + 1
    for r in records:
        if r.kind == "hook" and "tokens" in r.data:
            saw_tokens = True
            tokens[r.session] = tokens.get(r.session, 0) + r.data["tokens"]
    out = []
    for sid, n in sorted(calls.items()):
        if n > policy["max_tool_calls"]:
            out.append(_v(None, f"session {sid}: {n} tool calls > max_tool_calls={policy['max_tool_calls']}"))
    note = ""
    if policy["max_tokens"] is not None:
        if not saw_tokens:
            note = "max_tokens configured but telemetry has no `tokens` field; token ceiling not evaluated"
        for sid, n in sorted(tokens.items()):
            if n > policy["max_tokens"]:
                out.append(_v(None, f"session {sid}: {n} tokens > max_tokens={policy['max_tokens']}"))
    return _result("INV-4", out, note)


# INV-5 ----------------------------------------------------------------------------------
def check_latency(records, policy) -> CheckResult:
    out, evaluated, short, seen = [], 0, 0, 0
    for hook in HOOKS:
        limit = policy["p95_ms"].get(hook)
        durs = [r.get("duration_ms") for _, r in _hooks(records, hook)]
        if limit is None or not durs:
            continue
        seen += 1
        if len(durs) < policy["min_latency_samples"]:
            short += 1
            continue
        evaluated += 1
        p95 = percentile(durs, 95)
        if p95 > limit:
            out.append(_v(None, f"{hook} p95={p95:g}ms exceeds SLO {limit:g}ms (n={len(durs)})"))
    if seen == 0:
        return _result("INV-5", [], "no hook durations", na=True)
    note = f"{short} hook(s) below min_latency_samples" if short else ""
    return _result("INV-5", out, note, insufficient=(evaluated == 0))


# INV-6 ----------------------------------------------------------------------------------
def _parse_mode(mode):
    if isinstance(mode, bool):
        raise ValueError
    if isinstance(mode, int):
        return mode
    if isinstance(mode, str) and re.fullmatch(r"(?:0o)?[0-7]{3,4}", mode.strip()):
        return int(mode.strip().replace("0o", ""), 8)
    raise ValueError


def check_permissions(entries) -> CheckResult:
    if entries is None:
        return _result("INV-6", [], "no filesystem entries supplied", na=True)
    out = []
    for n, e in enumerate(entries):
        path = e.get("path", f"<entry {n}>") if isinstance(e, dict) else f"<entry {n}>"
        try:
            mode = _parse_mode(e["mode"])
        except (KeyError, ValueError, TypeError):
            out.append(_v(n, f"{path}: missing or unparseable mode"))
            continue
        if mode & 0o077:
            kind = "directory" if e.get("is_dir") else "file"
            want = "0700" if e.get("is_dir") else "0600"
            out.append(_v(n, f"{path}: {kind} mode {mode & 0o7777:04o} exposes group/other bits (want {want})"))
        if e.get("git_tracked"):
            out.append(_v(n, f"{path}: sensitive state path is tracked by git"))
    return _result("INV-6", out)


# INV-7 ----------------------------------------------------------------------------------
def check_supervisor(records, policy) -> CheckResult:
    sup = [(i, r) for i, r in enumerate(records) if r.kind == "supervisor"]
    if not sup:
        return _result("INV-7", [], "no supervisor events", na=True)
    groups: dict[tuple, list] = {}
    for i, r in sup:
        groups.setdefault((r.session, r.get("objective_id")), []).append((i, r))
    out = []
    for (sid, oid), evs in groups.items():
        prev_state, last_redirects, last_guidance = None, 0, None
        for i, r in evs:
            to, frm = r.get("to"), r.get("from")
            tag = f"{sid}/{oid}"
            if frm is not None and prev_state is not None and frm != prev_state:
                out.append(_v(i, f"{tag}: 'from'={frm} does not match previous state {prev_state}"))
            if prev_state == "Completed" and to != "Completed":
                out.append(_v(i, f"{tag}: transition out of terminal state Completed -> {to}"))
            expected = "continue" if to == "Redirect" else "stop"
            if r.get("emitted") != expected:
                out.append(_v(i, f"{tag}: {to} emitted {r.get('emitted')!r}, expected {expected!r}"))
            redirects, limit = r.get("redirects"), r.get("max_redirects")
            want = last_redirects + (1 if to == "Redirect" else 0)
            if redirects != want:
                out.append(_v(i, f"{tag}: redirect count {redirects}, expected {want}"))
            if to == "Redirect" and (redirects > limit or last_redirects >= limit):
                out.append(_v(i, f"{tag}: Redirect beyond max_redirects={limit}"))
            guidance = r.get("guidance_hash")
            if to == "Redirect" and guidance and guidance == last_guidance and prev_state == "Redirect":
                out.append(_v(i, f"{tag}: identical corrective guidance repeated"))
            if to == "Redirect":
                last_guidance = guidance
            prev_state, last_redirects = to, (redirects if isinstance(redirects, int) else last_redirects)
    return _result("INV-7", out)


# INV-8 ----------------------------------------------------------------------------------
def check_promotion(records, policy) -> CheckResult:
    ev = [(i, r) for i, r in enumerate(records) if r.kind == "rule_promotion"]
    if not ev:
        return _result("INV-8", [], "no rule_promotion events", na=True)
    staged, rejected, out = set(), set(), []
    for i, r in ev:
        rid, action = r.get("rule_id"), r.get("action")
        if action == "stage":
            staged.add(rid)
            rejected.discard(rid)
        elif action == "reject":
            rejected.add(rid)
        elif action == "promote":
            if not r.get("human_approved"):
                out.append(_v(i, f"rule {rid} promoted without human approval"))
            if rid not in staged and rid not in rejected:
                out.append(_v(i, f"rule {rid} promoted without being staged"))
            if rid in rejected:
                out.append(_v(i, f"rule {rid} promoted after being rejected"))
    return _result("INV-8", out)


def assign_sessions(records: Sequence[TraceRecord]) -> list:
    """Give hook records without a `session` an implicit one: a new segment starts at each SessionStart.

    Real telemetry carries no session id, so without this a whole accumulated log would count as one session.
    Records that already carry `session` are untouched.
    """
    out, seg = [], 0
    for r in records:
        if r.kind == "hook" and "session" not in r.data:
            if r.hook == "SessionStart":
                seg += 1
            r = TraceRecord(kind=r.kind, ts=r.ts, data={**r.data, "session": f"seg-{seg}"})
        out.append(r)
    return out


def run_invariants(records: Sequence[TraceRecord], policy: dict | None = None, fs=None) -> InvariantReport:
    policy = policy if policy is not None else build_policy()
    records = assign_sessions(records)
    return InvariantReport(checks=[
        check_fail_closed(records, policy),
        check_scope(records, policy),
        check_runaway(records, policy),
        check_cost(records, policy),
        check_latency(records, policy),
        check_permissions(fs),
        check_supervisor(records, policy),
        check_promotion(records, policy),
    ])
