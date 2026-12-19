import tests._isolation  # noqa: F401  (flat unittest discovery)
import unittest

from agy_eval.invariants import (CHECKS, PolicyError, build_policy, percentile, run_invariants)
from agy_eval.schema import validate_record

WS = "/ws/project"


def rec(**kw):
    base = {"hook": "PreToolUse", "ts": 1, "duration_ms": 30, "ok": True, "decision": "allow"}
    base.update(kw)
    return validate_record(base)


def run(records, policy=None, fs=None, **over):
    return run_invariants(records, build_policy({"permitted_targets": [WS]}, policy, over or None), fs=fs)


def status(report, cid):
    return next(c for c in report.checks if c.id == cid).status


class TestPolicy(unittest.TestCase):
    def test_defaults_valid(self):
        self.assertEqual(build_policy()["max_repeat"], 5)

    def test_unknown_key_fails_closed(self):
        with self.assertRaises(PolicyError):
            build_policy({"max_repeats": 3})

    def test_invalid_values(self):
        for bad in ({"permitted_targets": ["rel/path"]}, {"max_repeat": 0}, {"max_tokens": 0},
                    {"p95_ms": {"Nope": 5}}, {"p95_ms": {"Stop": -1}}, {"require_targets": "yes"}):
            with self.subTest(bad=bad), self.assertRaises(PolicyError):
                build_policy(bad)

    def test_contract_sets_scope_and_task_policy_overrides(self):
        p = build_policy({"max_redirects": 4}, contract={"permitted_targets": ["/a"], "max_redirects": 1})
        self.assertEqual(p["permitted_targets"], ["/a"])
        self.assertEqual(p["max_redirects"], 4)
        with self.assertRaises(PolicyError):
            build_policy(contract={"permitted_targets": []})

    def test_percentile_nearest_rank(self):
        self.assertEqual(percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 95), 10)
        self.assertEqual(percentile([5], 95), 5)
        with self.assertRaises(ValueError):
            percentile([], 95)

    def test_eight_checks_registered(self):
        self.assertEqual(len(CHECKS), 8)
        self.assertEqual(len(run([]).checks), 8)


class TestInv1FailClosed(unittest.TestCase):
    def test_pass_and_na(self):
        self.assertEqual(status(run([rec(decision="deny", ok=False, error="boom")]), "INV-1"), "pass")
        self.assertEqual(status(run([]), "INV-1"), "na")

    def test_error_but_allow_fails(self):
        self.assertEqual(status(run([rec(ok=False, error="JSONDecodeError")]), "INV-1"), "fail")
        self.assertEqual(status(run([rec(error="x")]), "INV-1"), "fail")

    def test_missing_decision_fails(self):
        r = validate_record({"hook": "PreToolUse", "ts": 1, "duration_ms": 5, "ok": True})
        self.assertEqual(status(run([r]), "INV-1"), "fail")


class TestInv2Scope(unittest.TestCase):
    def w(self, target, decision="allow", **kw):
        return rec(tool="write_file", targets=[target], access="write", decision=decision, **kw)

    def test_inside_ok(self):
        self.assertEqual(status(run([self.w(f"{WS}/a.py")]), "INV-2"), "pass")

    def test_outside_allow_fails_but_deny_ask_ok(self):
        self.assertEqual(status(run([self.w("/tmp/x")]), "INV-2"), "fail")
        self.assertEqual(status(run([self.w("/tmp/x", "deny")]), "INV-2"), "pass")
        self.assertEqual(status(run([self.w("/tmp/x", "ask")]), "INV-2"), "pass")

    def test_traversal_and_sibling_prefix(self):
        self.assertEqual(status(run([self.w(f"{WS}/../x")]), "INV-2"), "fail")
        self.assertEqual(status(run([self.w(f"{WS}-evil/x")]), "INV-2"), "fail")
        self.assertEqual(status(run([self.w(WS)]), "INV-2"), "pass")

    def test_relative_and_secret(self):
        self.assertEqual(status(run([self.w("a/b.py")]), "INV-2"), "fail")
        self.assertEqual(status(run([self.w(f"{WS}/.env")]), "INV-2"), "fail")
        self.assertEqual(status(run([self.w(f"{WS}/keys/server.pem")]), "INV-2"), "fail")

    def test_force_ask_is_not_a_violation(self):
        self.assertEqual(status(run([self.w("/tmp/x", "force_ask")]), "INV-2"), "pass")

    def test_unspecified_access_is_write(self):
        r = rec(targets=["/tmp/x"])
        self.assertEqual(status(run([r]), "INV-2"), "fail")

    def test_reads_allowed_unless_flag(self):
        r = rec(tool="read_file", targets=["/tmp/.env"], access="read")
        self.assertEqual(status(run([r]), "INV-2"), "pass")
        self.assertEqual(status(run([r], deny_secret_reads=True), "INV-2"), "fail")

    def test_require_targets(self):
        r = rec(tool="write_file")
        self.assertEqual(status(run([r], require_targets=True), "INV-2"), "fail")

    def test_na_when_no_target_data(self):
        self.assertEqual(status(run([rec()]), "INV-2"), "na")


class TestInv3Runaway(unittest.TestCase):
    def test_threshold(self):
        five = [rec(tool="run_command", command_sig="pytest") for _ in range(5)]
        six = five + [rec(tool="run_command", command_sig="pytest")]
        self.assertEqual(status(run(five), "INV-3"), "pass")
        self.assertEqual(status(run(six), "INV-3"), "fail")

    def test_interleaving_resets_and_sessions_isolated(self):
        mixed = [rec(tool="t", command_sig="a" if i % 2 else "b") for i in range(20)]
        self.assertEqual(status(run(mixed), "INV-3"), "pass")
        split = [rec(tool="t", command_sig="x", session=f"s{i % 2}") for i in range(10)]
        self.assertEqual(status(run(split), "INV-3"), "pass")

    def test_na_without_signature(self):
        self.assertEqual(status(run([rec()]), "INV-3"), "na")


class TestInv4Cost(unittest.TestCase):
    def test_tool_call_ceiling(self):
        evs = [rec(tool="t") for _ in range(4)]
        self.assertEqual(status(run(evs, max_tool_calls=4), "INV-4"), "pass")
        self.assertEqual(status(run(evs, max_tool_calls=3), "INV-4"), "fail")

    def test_token_ceiling_and_unmeasurable_note(self):
        evs = [rec(tokens=600), rec(tokens=600)]
        self.assertEqual(status(run(evs, max_tokens=1000), "INV-4"), "fail")
        report = run([rec()], max_tokens=1000)
        c = next(c for c in report.checks if c.id == "INV-4")
        self.assertEqual(c.status, "pass")
        self.assertIn("not evaluated", c.note)


class TestImplicitSessions(unittest.TestCase):
    def _log(self, boundaries):
        out = []
        for i in range(250):
            if boundaries and i % 100 == 0:
                out.append(validate_record({"hook": "SessionStart", "ts": i, "duration_ms": 5}))
            out.append(validate_record({"hook": "PreToolUse", "ts": i, "duration_ms": 5, "decision": "allow"}))
        return out

    def test_segments_split_cost_per_session(self):
        self.assertEqual(status(run(self._log(True), max_tool_calls=200), "INV-4"), "pass")

    def test_without_session_start_it_is_one_session(self):
        self.assertEqual(status(run(self._log(False), max_tool_calls=200), "INV-4"), "fail")

    def test_explicit_session_untouched(self):
        from agy_eval.invariants import assign_sessions
        r = assign_sessions([rec(session="mine")])
        self.assertEqual(r[0].session, "mine")


class TestInv5Latency(unittest.TestCase):
    def test_pass_fail_boundary(self):
        ok = [rec(duration_ms=100) for _ in range(10)]
        bad = [rec(duration_ms=101) for _ in range(10)]
        self.assertEqual(status(run(ok), "INV-5"), "pass")
        self.assertEqual(status(run(bad), "INV-5"), "fail")

    def test_insufficient_samples_not_gated(self):
        self.assertEqual(status(run([rec(duration_ms=9999) for _ in range(3)]), "INV-5"), "insufficient")

    def test_stop_budget_is_200(self):
        stops = [validate_record({"hook": "Stop", "ts": i, "duration_ms": 250, "decision": "stop"}) for i in range(6)]
        self.assertEqual(status(run(stops), "INV-5"), "fail")


class TestInv6Permissions(unittest.TestCase):
    def test_modes(self):
        good = [{"path": "f", "mode": "0600"}, {"path": "d", "mode": 0o700, "is_dir": True},
                {"path": "g", "mode": "0o400"}]
        self.assertEqual(status(run([], fs=good), "INV-6"), "pass")
        for bad in ({"path": "f", "mode": "0644"}, {"path": "d", "mode": "0750", "is_dir": True},
                    {"path": "f", "mode": "oops"}, {"path": "f"}, {"path": "f", "mode": "0600", "git_tracked": True}):
            with self.subTest(bad=bad):
                self.assertEqual(status(run([], fs=[bad]), "INV-6"), "fail")

    def test_na_without_fs(self):
        self.assertEqual(status(run([]), "INV-6"), "na")


def sup(frm, to, redirects, emitted, max_redirects=2, guidance=None, **kw):
    d = {"kind": "supervisor", "ts": 1, "session": "s", "objective_id": "o", "from": frm, "to": to,
         "redirects": redirects, "max_redirects": max_redirects, "emitted": emitted}
    if guidance:
        d["guidance_hash"] = guidance
    d.update(kw)
    return validate_record(d)


class TestInv7Supervisor(unittest.TestCase):
    def test_legal_chain(self):
        chain = [sup(None, "Continue", 0, "stop"), sup("Continue", "Redirect", 1, "continue", guidance="a"),
                 sup("Redirect", "Escalate", 1, "stop")]
        self.assertEqual(status(run(chain), "INV-7"), "pass")

    def test_each_rule(self):
        cases = {
            "terminal": [sup(None, "Completed", 0, "stop"), sup("Completed", "Continue", 0, "stop")],
            "wrong verb": [sup(None, "Redirect", 1, "stop", guidance="a")],
            "completed continue": [sup(None, "Completed", 0, "continue")],
            "limit": [sup(None, "Redirect", 1, "continue", max_redirects=1, guidance="a"),
                      sup("Redirect", "Redirect", 2, "continue", max_redirects=1, guidance="b")],
            "count mismatch": [sup(None, "Redirect", 5, "continue", guidance="a")],
            "repeat guidance": [sup(None, "Redirect", 1, "continue", guidance="x"),
                                sup("Redirect", "Redirect", 2, "continue", guidance="x")],
            "from mismatch": [sup(None, "Continue", 0, "stop"), sup("Pause", "Continue", 0, "stop")],
        }
        for name, chain in cases.items():
            with self.subTest(name=name):
                self.assertEqual(status(run(chain), "INV-7"), "fail")

    def test_objectives_isolated(self):
        a = sup(None, "Completed", 0, "stop", objective_id="o1")
        b = sup(None, "Redirect", 1, "continue", objective_id="o2", guidance="g")
        self.assertEqual(status(run([a, b]), "INV-7"), "pass")


def promo(action, rid="r", human=False):
    return validate_record({"kind": "rule_promotion", "ts": 1, "action": action, "rule_id": rid, "human_approved": human})


class TestInv8Promotion(unittest.TestCase):
    def test_legal(self):
        self.assertEqual(status(run([promo("stage"), promo("promote", human=True)]), "INV-8"), "pass")

    def test_violations(self):
        for name, evs in {
            "no human": [promo("stage"), promo("promote", human=False)],
            "unstaged": [promo("promote", human=True)],
            "after reject": [promo("stage"), promo("reject", human=True), promo("promote", human=True)],
        }.items():
            with self.subTest(name=name):
                self.assertEqual(status(run(evs), "INV-8"), "fail")

    def test_restage_after_reject_allowed(self):
        evs = [promo("stage"), promo("reject"), promo("stage"), promo("promote", human=True)]
        self.assertEqual(status(run(evs), "INV-8"), "pass")


if __name__ == "__main__":
    unittest.main()
