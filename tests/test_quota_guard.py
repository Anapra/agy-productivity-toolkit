"""Tests for deterministic fail-closed quota circuit breaker (`agy_toolkit.quota_guard`)."""
import tests._isolation  # noqa: F401  (flat unittest discovery)
import json
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


def _snapshot(buckets: list[dict], captured_at: float | None = None) -> dict:
    snap = {
        "command": {
            "data": {
                "groups": [
                    {"buckets": buckets}
                ]
            }
        }
    }
    if captured_at is not None:
        snap["captured_at"] = captured_at
    return snap


class TestQuotaGuard(unittest.TestCase):
    def test_valid_snapshot_allows_above_threshold(self):
        from agy_toolkit.quota_guard import evaluate_quota_snapshot

        snap = _snapshot([
            {"id": "gemini-5h", "remaining_fraction": 0.92, "reset_time": "2026-12-06T22:00:00Z", "window": "5h"},
            {"id": "gemini-weekly", "remaining_fraction": 0.65, "reset_time": "2026-12-10T00:00:00Z", "window": "weekly"},
        ])
        res = evaluate_quota_snapshot(snap, model="gemini-3-flash")
        self.assertTrue(res["allowed"])
        self.assertEqual(res["bucket_id"], "gemini-5h")

    def test_split_5h_and_weekly_thresholds(self):
        from agy_toolkit.quota_guard import evaluate_quota_snapshot

        # 5h = 0.7130, weekly = 0.60 -> ALLOW
        s_ok = _snapshot([
            {"id": "gemini-5h", "remaining_fraction": 0.7130, "window": "5h"},
            {"id": "gemini-weekly", "remaining_fraction": 0.60, "window": "weekly"},
        ])
        self.assertTrue(evaluate_quota_snapshot(s_ok, model="gemini-4-hydrogen-low")["allowed"])

        # 5h = 0.10, weekly = 0.50 -> ALLOW (exact boundary)
        s_edge = _snapshot([
            {"id": "gemini-5h", "remaining_fraction": 0.10, "window": "5h"},
            {"id": "gemini-weekly", "remaining_fraction": 0.50, "window": "weekly"},
        ])
        self.assertTrue(evaluate_quota_snapshot(s_edge, model="gemini-4-hydrogen-low")["allowed"])

        # 5h = 0.099, weekly = 0.80 -> DENY (5h below 0.10)
        s_low_5h = _snapshot([
            {"id": "gemini-5h", "remaining_fraction": 0.099, "window": "5h"},
            {"id": "gemini-weekly", "remaining_fraction": 0.80, "window": "weekly"},
        ])
        r_5h = evaluate_quota_snapshot(s_low_5h, model="gemini-4-hydrogen-low")
        self.assertFalse(r_5h["allowed"])
        self.assertIn("gemini-5h", r_5h["reason"])

        # 5h = 0.90, weekly = 0.499 -> DENY (weekly below 0.50)
        s_low_wk = _snapshot([
            {"id": "gemini-5h", "remaining_fraction": 0.90, "window": "5h"},
            {"id": "gemini-weekly", "remaining_fraction": 0.499, "window": "weekly"},
        ])
        r_wk = evaluate_quota_snapshot(s_low_wk, model="gemini-4-hydrogen-low")
        self.assertFalse(r_wk["allowed"])
        self.assertIn("gemini-weekly", r_wk["reason"])

    def test_fail_closed_on_missing_malformed_stale_or_error_snapshot(self):
        from agy_toolkit.quota_guard import evaluate_quota_snapshot

        for bad in [
            None,
            {},
            {"error": "command failed"},
            {"command": {"data": {}}},
            _snapshot([]),
            _snapshot([{"id": "gemini-weekly", "remaining_fraction": 0.99}]),  # missing gemini-5h bucket
            _snapshot([{"id": "gemini-5h", "remaining_fraction": "bad"}]),
            _snapshot([{"id": "gemini-5h", "remaining_fraction": 0.95}], captured_at=time.time() - 3600),
        ]:
            res = evaluate_quota_snapshot(bad, bucket_id="gemini-5h", max_age_seconds=300)
            self.assertFalse(res["allowed"], f"Expected denial for {bad!r}, got {res}")

    def test_preflight_denies_when_agy_usage_unavailable_or_nonzero(self):
        from agy_toolkit.quota_guard import check_quota_preflight

        with patch("agy_toolkit.quota_guard.subprocess.run", side_effect=FileNotFoundError("agy not found")):
            res = check_quota_preflight(model="gemini-3-flash")
            self.assertFalse(res["allowed"])

        fake_proc = subprocess.CompletedProcess(["agy", "usage", "--json"], returncode=1, stdout="", stderr="auth error token=secret123")
        with patch("agy_toolkit.quota_guard.subprocess.run", return_value=fake_proc):
            res = check_quota_preflight(model="gemini-3-flash")
            self.assertFalse(res["allowed"])
            self.assertNotIn("secret123", res["reason"])

        bad_json = subprocess.CompletedProcess(["agy", "usage", "--json"], returncode=0, stdout="{not json", stderr="")
        with patch("agy_toolkit.quota_guard.subprocess.run", return_value=bad_json):
            res = check_quota_preflight(model="gemini-3-flash")
            self.assertFalse(res["allowed"])

    def test_fallback_usage_enforces_zero_turns_and_epoch_sentinel(self):
        from agy_toolkit.quota_guard import check_quota_preflight, evaluate_quota_snapshot

        snap_untouched = _snapshot([
            {"id": "gemini-5h", "remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z", "window": "5h"}
        ])
        # A sentinel cannot establish eligibility. An actual report must cover both windows.
        self.assertFalse(evaluate_quota_snapshot(snap_untouched, bucket_id="gemini-5h")["allowed"])
        reported = _snapshot([{"id":"gemini-5h","remaining_fraction":1.0},
                              {"id":"gemini-weekly","remaining_fraction":1.0}])
        self.assertTrue(evaluate_quota_snapshot(reported,bucket_id="gemini-5h")["allowed"])

        # Fallback succeeds when num_turns == 0
        def _fake_subproc_ok(cmd, **kwargs):
            if cmd[:2] == ["agy", "usage"]:
                return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr="unknown subcommand")
            fb_payload = dict(reported)
            fb_payload["num_turns"] = 0
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=json.dumps(fb_payload), stderr="")

        with patch("agy_toolkit.quota_guard.subprocess.run", side_effect=_fake_subproc_ok):
            self.assertTrue(check_quota_preflight(model="gemini-3-flash")["allowed"])

        # Fallback fails closed when num_turns != 0 (anti-billing guard)
        def _fake_subproc_billed(cmd, **kwargs):
            if cmd[:2] == ["agy", "usage"]:
                return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr="unknown")
            fb_payload = dict(reported)
            fb_payload["num_turns"] = 1
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=json.dumps(fb_payload), stderr="")

        with patch("agy_toolkit.quota_guard.subprocess.run", side_effect=_fake_subproc_billed):
            res = check_quota_preflight(model="gemini-3-flash")
            self.assertFalse(res["allowed"])
            self.assertIn("nonzero_turns", res["reason"])

    def test_eval_models_denial_blocks_primary_and_fallback_attempts(self):
        from agy_toolkit import eval_models

        task = {
            "id": "t-quota-1",
            "category": "python_edit",
            "prompt": "Say ok",
            "timeout_seconds": 10,
            "max_tool_calls": 2,
            "validator": {"type": "non_empty_response"},
        }
        called = []

        def _should_not_run(*args, **kwargs):
            called.append(args)
            return 0, "ok", "", 1.0, False

        deny_res = {"allowed": False, "reason": "quota_below_threshold:gemini-5h", "bucket_id": "gemini-5h", "remaining_fraction": 0.0896}
        with patch("agy_toolkit.eval_models.check_quota_preflight", return_value=deny_res):
            att = eval_models.evaluate_single_attempt(
                "gemini-3-flash",
                task,
                dry_run=False,
                agy_runner=_should_not_run,
                check_quota=True,
            )
        self.assertEqual(called, [])
        self.assertEqual(att["error_type"], "quota_denied")
        self.assertFalse(att["completed"])

        # Dry-run fixture evaluation continues to work without quota
        fx_task = dict(task)
        fx_task["dry_run_fixtures"] = {"default": "ok"}
        fx_att = eval_models.evaluate_single_attempt("gemini-3-flash", fx_task, dry_run=True)
        self.assertTrue(fx_att["completed"])


if __name__ == "__main__":
    unittest.main()
