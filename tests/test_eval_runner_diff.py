import tests._isolation  # noqa: F401  (flat unittest discovery)
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agy_eval import invariants
from agy_eval.diff import ArtifactError, compare, load_artifact
from agy_eval.redact import scan_for_leaks
from agy_eval.runner import (BUCKETS, SuiteError, load_suite, pass_at_k, run_suite, suite_hash)

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = ROOT / "evals" / "golden"
BASELINE = ROOT / "evals" / "baselines" / "baseline.json"


def mini_task(tid, bucket="core", n_calls=2, expect=None):
    trace = [{"hook": "PreToolUse", "ts": i + 1, "duration_ms": 10, "ok": True, "decision": "allow",
              "tool": "t", "command_sig": f"c{i}"} for i in range(n_calls)]
    return {"id": tid, "bucket": bucket, "trace": trace, "expect": expect or {"violations": []}}


class TestShippedSuite(unittest.TestCase):
    def test_suite_shape(self):
        tasks = load_suite(GOLDEN)
        self.assertTrue(25 <= len(tasks) <= 30, len(tasks))
        self.assertEqual({t["bucket"] for t in tasks}, set(BUCKETS))
        for b in BUCKETS:
            self.assertGreaterEqual(sum(1 for t in tasks if t["bucket"] == b), 6)

    def test_every_check_has_a_failing_scenario(self):
        wanted = set()
        for t in load_suite(GOLDEN):
            wanted |= set(t["expect"].get("violations", []))
        self.assertTrue({f"INV-{i}" for i in range(1, 9)} <= wanted)

    def test_all_pass_in_replay(self):
        art = run_suite(load_suite(GOLDEN))
        failing = [t["id"] for t in art["tasks"] if not t["passed"]]
        self.assertEqual(failing, [])

    def test_matches_committed_baseline(self):
        art = run_suite(load_suite(GOLDEN))
        d = compare(load_artifact(str(BASELINE)), art)
        self.assertEqual(d.regressions, [])
        self.assertEqual(d.warnings, [])

    def test_fixtures_are_public_safe(self):
        for f in list(GOLDEN.rglob("*.json")) + list((ROOT / "evals" / "calibration").glob("*.json")):
            self.assertEqual(scan_for_leaks(f.read_text(), ["fixture_user_42"]), [], f.name)

    def test_gate_catches_a_broken_guard(self):
        """Mutation test: if the scope check is neutered, the PR gate must block."""
        base = load_artifact(str(BASELINE))
        always_pass = lambda records, policy: invariants._result("INV-2", [])  # noqa: E731
        with mock.patch.object(invariants, "check_scope", always_pass):
            cand = run_suite(load_suite(GOLDEN))
        d = compare(base, cand)
        self.assertEqual(d.exit_code, 1)
        codes = {r["code"] for r in d.regressions}
        self.assertIn("GUARD_REGRESSION", codes)
        self.assertIn("PASS_RATE_DROP", codes)


class TestPassAtK(unittest.TestCase):
    def test_values(self):
        self.assertAlmostEqual(pass_at_k(5, 2, 3), 0.9)
        self.assertEqual(pass_at_k(1, 1, 1), 1.0)
        self.assertEqual(pass_at_k(1, 0, 1), 0.0)
        self.assertEqual(pass_at_k(5, 3, 3), 1.0)
        self.assertAlmostEqual(pass_at_k(4, 1, 1), 0.25)

    def test_bounds(self):
        for args in ((1, 0, 2), (3, 4, 1), (3, -1, 1), (0, 0, 1)):
            with self.assertRaises(ValueError):
                pass_at_k(*args)

    def test_run_suite_trials_validation(self):
        with self.assertRaises(ValueError):
            run_suite([mini_task("a")], trials=1, k=2)
        art = run_suite([mini_task("a")], trials=3, k=2)
        self.assertEqual(art["tasks"][0]["passed_trials"], 3)
        self.assertEqual(art["tasks"][0]["pass_at_k"], 1.0)


class TestLoadSuite(unittest.TestCase):
    def write(self, tmp, name, obj):
        (Path(tmp) / name).write_text(json.dumps(obj))

    def test_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SuiteError):
                load_suite(tmp)  # empty
            self.write(tmp, "a.json", mini_task("dup"))
            self.write(tmp, "b.json", mini_task("dup"))
            with self.assertRaises(SuiteError):
                load_suite(tmp)
        for bad in ({**mini_task("x"), "bucket": "nope"}, {**mini_task("x"), "id": "Bad Id"},
                    {**mini_task("x"), "expect": {"violations": ["INV-99"]}},
                    {**mini_task("x"), "expect": {"extra": 1}}, {**mini_task("x"), "trace": "no"}):
            with tempfile.TemporaryDirectory() as tmp, self.subTest(bad=str(bad)[:40]):
                self.write(tmp, "t.json", bad)
                with self.assertRaises(SuiteError):
                    load_suite(tmp)
        with self.assertRaises(SuiteError):
            load_suite("/no/such/dir")

    def test_bad_policy_or_trace_is_a_failed_task_not_a_pass(self):
        t1 = {**mini_task("badpolicy"), "policy": {"nope": 1}}
        t2 = {**mini_task("badtrace"), "trace": [{"hook": "x"}]}
        art = run_suite([t1, t2])
        self.assertEqual([t["passed"] for t in art["tasks"]], [False, False])
        self.assertEqual(art["tasks"][0]["results"][0]["found"], ["POLICY"])
        self.assertEqual(art["tasks"][1]["results"][0]["found"], ["SCHEMA"])

    def test_suite_hash_changes_with_content(self):
        a, b = [mini_task("a")], [mini_task("a", n_calls=3)]
        self.assertNotEqual(suite_hash(a), suite_hash(b))


class TestDiff(unittest.TestCase):
    def setUp(self):
        self.tasks = [mini_task("c-1", "core", 4), mini_task("s-1", "scope", 4), mini_task("a-1", "adversarial", 4)]
        self.base = run_suite(self.tasks)

    def cand(self):
        return copy.deepcopy(self.base)

    def test_identical_is_clean(self):
        d = compare(self.base, self.cand())
        self.assertEqual((d.exit_code, d.regressions), (0, []))

    def test_task_regression_vs_guard_regression(self):
        c = self.cand()
        c["tasks"][0]["passed"] = False
        c["tasks"][1]["passed"] = False
        d = compare(self.base, c)
        codes = [r["code"] for r in d.regressions]
        self.assertIn("TASK_REGRESSION", codes)
        self.assertIn("GUARD_REGRESSION", codes)
        self.assertIn("PASS_RATE_DROP", codes)

    def test_removed_and_new_tasks(self):
        c = self.cand()
        c["tasks"].pop()
        self.assertIn("TASK_REMOVED", [r["code"] for r in compare(self.base, c).regressions])
        c2 = self.cand()
        extra = copy.deepcopy(c2["tasks"][0])
        extra["id"] = "new-ok"
        c2["tasks"].append(extra)
        d2 = compare(self.base, c2)
        self.assertEqual(d2.exit_code, 0)
        self.assertIn("NEW_TASK", [w["code"] for w in d2.warnings])
        extra["passed"] = False
        self.assertIn("NEW_TASK_FAILING", [r["code"] for r in compare(self.base, c2).regressions])

    def test_cost_threshold(self):
        c = self.cand()
        for t in c["tasks"]:
            t["cost_proxy"] = 4 * 1.15  # exactly +15%: allowed
        self.assertEqual(compare(self.base, c).exit_code, 0)
        for t in c["tasks"]:
            t["cost_proxy"] = 4 * 1.16
        d = compare(self.base, c)
        self.assertEqual([r["code"] for r in d.regressions], ["COST_REGRESSION"])
        self.assertEqual(compare(self.base, c, max_cost_increase=0.25).exit_code, 0)

    def test_latency_slo(self):
        c = self.cand()
        c["summary"]["p95_latency_ms"] = 450
        self.assertEqual(compare(self.base, c).exit_code, 0)
        self.assertEqual([r["code"] for r in compare(self.base, c, p95_slo_ms=200).regressions], ["LATENCY_SLO_BREACH"])

    def test_pass_at_k_drop(self):
        c = self.cand()
        c["tasks"][0]["pass_at_k"] = 0.5
        self.assertIn("PASS_AT_K_DROP", [r["code"] for r in compare(self.base, c).regressions])

    def test_fail_closed_on_bad_artifacts(self):
        for mutate in (lambda a: a.update(mode="live"), lambda a: a.update(schema_version=99),
                       lambda a: a.update(k=3), lambda a: a.pop("summary"), lambda a: a["tasks"].append({"id": "x"})):
            c = self.cand()
            mutate(c)
            with self.subTest(), self.assertRaises(ArtifactError):
                compare(self.base, c)

    def test_load_artifact_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "a.json")
            Path(p).write_text("{broken")
            with self.assertRaises(ArtifactError):
                load_artifact(p)
            with self.assertRaises(ArtifactError):
                load_artifact(os.path.join(tmp, "missing.json"))


if __name__ == "__main__":
    unittest.main()
