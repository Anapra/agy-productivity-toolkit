"""Stage 7 Substage A Tests: Structured High-Risk Authorization & Hardened PostToolUse Persistence."""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_toolkit import post_tool_use
from agy_toolkit.criteria_policy import (
    CriteriaReadiness,
    derive_acceptance_criteria,
    validate_authorization,
)


class TestStage7SubstageAAuthAndPostToolUse(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.ws = self.tmp / "ws"
        self.priv = self.tmp / "private-ws"
        self.sup_dir = self.tmp / "sup"
        self.ws.mkdir()
        self.priv.mkdir()
        self.sup_dir.mkdir()
        self._env_patch = patch.dict(
            os.environ,
            {
                "AGY_SUPERVISOR_STATE_DIR": str(self.sup_dir),
                "AGY_PRIVATE_DIR": str(self.priv),
            },
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_authorization_negative_and_conditional_prose_never_authorizes(self):
        negative_cases = [
            "Update production IAM policy. Do not proceed unless explicitly approved.",
            "Modify security boundary and IAM roles. This change is not authorized.",
            "Deploy production config changes. The user has not approved this action.",
            "Alter billing IAM policy. Proceed only after the user confirms.",
            'Update production database credentials; quote: "explicitly approved" — do NOT run without user consent.',
            "Agent says: the user approved this production IAM change already.",
        ]
        for req in negative_cases:
            res = derive_acceptance_criteria(req, workspace_dir=str(self.ws), authorized=False)
            self.assertEqual(res["readiness"], CriteriaReadiness.AUTHORIZATION_REQUIRED.value, req)
            self.assertTrue(res["requires_authorization"], req)

        # Bare authorized=True without structured authorization record ALSO fails closed
        bare = derive_acceptance_criteria(
            "Update production IAM policy",
            workspace_dir=str(self.ws),
            authorized=True,
        )
        self.assertEqual(bare["readiness"], CriteriaReadiness.AUTHORIZATION_REQUIRED.value)
        self.assertTrue(bare["requires_authorization"])

    def test_authorization_structured_validation_scope_expiry_and_principal(self):
        now = time.time()
        valid_auth = {
            "principal": "user:anand",
            "provenance": "USER_EXPLICIT",
            "action": "security_change",
            "target_scope": [str(self.ws)],
            "objective_id": "obj-iam-1",
            "confirmation_ref": "user_step_12",
            "timestamp": now - 10,
            "expires_at": now + 600,
        }
        res_ok = derive_acceptance_criteria(
            "Update security boundary and run least privilege checks",
            workspace_dir=str(self.ws),
            objective_id="obj-iam-1",
            authorization=valid_auth,
        )
        self.assertEqual(res_ok["readiness"], CriteriaReadiness.NEEDS_CRITERIA.value)
        self.assertFalse(res_ok["requires_authorization"])

        # Wrong resource / target scope
        wrong_res = dict(valid_auth, target_scope=[str(self.tmp / "other_ws")])
        ok_wr, reason_wr = validate_authorization(
            wrong_res, expected_action="security_change", expected_objective_id="obj-iam-1", expected_targets=[str(self.ws)]
        )
        self.assertFalse(ok_wr)
        self.assertIn("target_scope_mismatch", reason_wr)

        # Expired authorization
        expired = dict(valid_auth, expires_at=now - 5)
        ok_exp, reason_exp = validate_authorization(
            expired, expected_action="security_change", expected_objective_id="obj-iam-1", expected_targets=[str(self.ws)]
        )
        self.assertFalse(ok_exp)
        self.assertEqual(reason_exp, "authorization_expired")

        # Mismatched objective_id
        wrong_obj = dict(valid_auth, objective_id="obj-other")
        ok_obj, reason_obj = validate_authorization(
            wrong_obj, expected_action="security_change", expected_objective_id="obj-iam-1", expected_targets=[str(self.ws)]
        )
        self.assertFalse(ok_obj)
        self.assertIn("objective_mismatch", reason_obj)

        # Untrusted agent principal or provenance
        agent_auth = dict(valid_auth, principal="agent", provenance="AGENT_PROPOSED")
        ok_ag, _ = validate_authorization(agent_auth)
        self.assertFalse(ok_ag)

    def test_post_tool_use_secret_canaries_and_path_sanitization(self):
        canaries = [
            "AIzaSyDummyGoogleKey1234567890abcd",
            "sk-ant-SuperSecretKey1234567890abcdef",
            "ghp_1234567890abcdefghijklmnopqrstuvwxyz",
            "AKIA1234567890ABCDEF",
            "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.sig12345678",
            "mySecretPass123!",
            "https://alice:topsecretpass@internal.example.com/repo",
            "/home/alice/secret-repo/file.py",
        ]
        payload = {
            "conversationId": "conv-sec-ptu",
            "cwd": str(self.ws),
            "stepIdx": 4,
            "error": (
                f"Failed with AIzaSyDummyGoogleKey1234567890abcd "
                f"Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.sig12345678 "
                f"PASSWORD=mySecretPass123! in /home/alice/secret-repo/file.py"
            ),
            "result": (
                f"Output token ghp_1234567890abcdefghijklmnopqrstuvwxyz "
                f"AKIA1234567890ABCDEF https://alice:topsecretpass@internal.example.com/repo"
            ),
            "toolCall": {
                "id": "tc-sec-1",
                "name": "run_command",
                "args": {
                    "CommandLine": (
                        "curl -H 'Authorization: sk-ant-SuperSecretKey1234567890abcdef' "
                        f"https://example.test > {self.priv / 'notes.txt'}"
                    ),
                },
            },
        }
        buf = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdin.isatty", return_value=False), \
             patch("sys.stdout", buf), \
             patch.object(post_tool_use, "emit_hook_event"):
            post_tool_use.main()

        recs = post_tool_use.load_post_tool_records(str(self.ws), "conv-sec-ptu")
        self.assertEqual(len(recs), 1)
        serialized = json.dumps(recs[0])
        for canary in canaries:
            self.assertNotIn(canary, serialized, f"Canary leaked in PostToolUse record: {canary}")
        self.assertNotIn(str(self.priv), serialized)
        self.assertIn("[PRIVATE_WORKSPACE_PATH]", recs[0]["changed_paths"])
        self.assertTrue(len(recs[0]["redacted_fields"]) >= 1)

    def test_post_tool_use_command_outcome_requires_exit_code(self):
        cases = [
            # (error, result, extra_payload, expected_outcome, expected_exit_code)
            ("", "Command exited with code 0.\n3 passed", {}, "succeeded", 0),
            ("", "Command exited with code 1.\n1 failed", {}, "failed", 1),
            ("permission check failed", "", {}, "failed", None),
            ("", "Some command output with no exit status", {}, "unknown", None),
            ("", "", {"exitCode": 0}, "succeeded", 0),
            ("", "", {"exitCode": 2}, "failed", 2),
        ]
        for idx, (err_s, res_s, extra, exp_out, exp_code) in enumerate(cases):
            payload = {
                "conversationId": f"conv-out-{idx}",
                "cwd": str(self.ws),
                "stepIdx": idx,
                "error": err_s,
                "result": res_s,
                "toolCall": {"id": f"tc-{idx}", "name": "run_command", "args": {"CommandLine": "pytest -q"}},
                **extra,
            }
            rec = post_tool_use.build_post_tool_record(payload, str(self.ws))
            self.assertEqual(rec["outcome"], exp_out, f"case {idx}: {rec}")
            self.assertEqual(rec["command_exit_code"], exp_code, f"case {idx}: {rec}")


if __name__ == "__main__":
    unittest.main()
