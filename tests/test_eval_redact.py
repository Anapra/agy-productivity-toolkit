import tests._isolation  # noqa: F401  (flat unittest discovery)
import unittest

from agy_eval.redact import LeakError, assert_clean, redact_obj, redact_text, scan_for_leaks


class TestRedact(unittest.TestCase):
    def test_paths(self):
        out = redact_text("open /home/alice/proj/a.py and /Users/bob/x and C:\\Users\\carol\\f.txt")
        self.assertNotIn("alice", out)
        self.assertNotIn("bob", out)
        self.assertNotIn("carol", out)
        self.assertIn("<HOME>/proj/a.py", out)

    def test_secrets(self):
        samples = ["AIza" + "A" * 35, "sk-" + "b" * 30, "ghp_" + "c" * 36, "xoxb-" + "1234567890-abcdef",
                   "AKIA" + "A" * 16, "Authorization: Bearer " + "d" * 24,
                   "eyJ" + "a" * 10 + "." + "b" * 10 + "." + "c" * 10,
                   "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----"]
        for s in samples:
            with self.subTest(s=s[:12]):
                out = redact_text(f"x {s} y")
                self.assertEqual(scan_for_leaks(out), [])
                self.assertNotIn(s, out)

    def test_env_assignment_and_email(self):
        out = redact_text("GEMINI_API_KEY=abc123 AGY_PRIVATE_DIR=/p me@example.com")
        self.assertIn("GEMINI_API_KEY=<REDACTED>", out)
        self.assertIn("<EMAIL>", out)
        self.assertIn("AGY_PRIVATE_DIR=/p", out)

    def test_extra_usernames_and_objects(self):
        obj = {"a": ["fixture_user_42 wrote /home/fixture_user_42/x"], "n": 3, "k": {"deep": "user fixture_user_42"}}
        out = redact_obj(obj, ["fixture_user_42"])
        self.assertNotIn("fixture_user_42", str(out))
        self.assertEqual(out["n"], 3)

    def test_idempotent_and_assert_clean(self):
        once = redact_text("GEMINI_API_KEY=abc /home/x/y")
        self.assertEqual(redact_text(once), once)
        assert_clean(once)
        with self.assertRaises(LeakError):
            assert_clean("path /home/leak/here")
        with self.assertRaises(LeakError):
            assert_clean("hello fixture_user_42", ["fixture_user_42"])


class TestMakePublic(unittest.TestCase):
    def test_refuses_to_emit_when_redaction_fails(self):
        from unittest import mock

        from agy_eval import report
        with mock.patch.object(report, "redact_text", lambda text, users=(): text), \
                mock.patch.object(report, "redact_obj", lambda obj, users=(): obj):
            with self.assertRaises(LeakError):
                report.make_public("see /home/leak/file", {"a": "b"})

    def test_clean_input_roundtrips(self):
        from agy_eval import report
        md, js = report.make_public("all good /home/leak/f", {"p": "/Users/x/y"})
        self.assertNotIn("leak", md)
        self.assertEqual(js["p"], "<HOME>/y")


if __name__ == "__main__":
    unittest.main()
