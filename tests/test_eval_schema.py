import tests._isolation  # noqa: F401  (flat unittest discovery)
import json
import os
import tempfile
import unittest

from agy_eval.schema import (SchemaError, load_trace, load_trace_lenient, parse_lines, parse_ts, validate_record)

GOOD = {"hook": "PreToolUse", "ts": "2026-12-01T10:00:00Z", "duration_ms": 41, "ok": True, "decision": "allow"}


class TestSchema(unittest.TestCase):
    def test_valid_hook_record(self):
        r = validate_record(GOOD)
        self.assertEqual(r.kind, "hook")
        self.assertEqual(r.hook, "PreToolUse")
        self.assertEqual(r.session, "_default")

    def test_unknown_keys_tolerated(self):
        validate_record({**GOOD, "future_field": {"x": 1}})

    def test_ts_forms(self):
        self.assertEqual(parse_ts(0), 0.0)
        self.assertAlmostEqual(parse_ts("2026-12-01T10:00:00Z"), parse_ts("2026-12-01T10:00:00+00:00"))
        self.assertAlmostEqual(parse_ts("2026-12-01T10:00:00"), parse_ts("2026-12-01T10:00:00Z"))
        for bad in (True, None, "yesterday", -1, float("nan"), []):
            with self.assertRaises(SchemaError):
                parse_ts(bad)

    def test_rejections(self):
        bad_cases = [
            "not-an-object", [], {**GOOD, "hook": "PostToolUse"}, {**GOOD, "duration_ms": "fast"},
            {**GOOD, "duration_ms": -1}, {**GOOD, "duration_ms": True}, {**GOOD, "decision": "maybe"},
            {**GOOD, "ok": "yes"}, {**GOOD, "targets": "x"}, {**GOOD, "targets": [""]},
            {**GOOD, "access": "append"}, {**GOOD, "tokens": -5}, {**GOOD, "session": ""},
            {k: v for k, v in GOOD.items() if k != "duration_ms"},
            {k: v for k, v in GOOD.items() if k != "ts"}, {**GOOD, "kind": "mystery"},
        ]
        for case in bad_cases:
            with self.subTest(case=case), self.assertRaises(SchemaError):
                validate_record(case)

    def test_force_ask_is_accepted(self):
        validate_record({**GOOD, "decision": "force_ask"})

    def test_stop_decisions(self):
        validate_record({"hook": "Stop", "ts": 1, "duration_ms": 5, "decision": "continue"})
        with self.assertRaises(SchemaError):
            validate_record({"hook": "Stop", "ts": 1, "duration_ms": 5, "decision": "allow"})

    def test_supervisor_and_promotion(self):
        sup = {"kind": "supervisor", "ts": 1, "session": "s", "objective_id": "o", "from": None, "to": "Redirect",
               "redirects": 1, "max_redirects": 2, "emitted": "continue"}
        validate_record(sup)
        for patch in ({"to": "Panic"}, {"redirects": -1}, {"emitted": "go"}, {"from": "Nope"}, {"objective_id": ""}):
            with self.assertRaises(SchemaError):
                validate_record({**sup, **patch})
        promo = {"kind": "rule_promotion", "ts": 1, "action": "promote", "rule_id": "r", "human_approved": True}
        validate_record(promo)
        for patch in ({"action": "delete"}, {"rule_id": ""}, {"human_approved": "yes"}):
            with self.assertRaises(SchemaError):
                validate_record({**promo, **patch})

    def test_parse_lines_reports_line_numbers(self):
        lines = [json.dumps(GOOD), "", "{not json", json.dumps(GOOD)]
        with self.assertRaises(SchemaError) as cm:
            parse_lines(lines)
        self.assertEqual(cm.exception.line, 3)
        self.assertIn("line 3", str(cm.exception))

    def test_load_trace_fail_closed(self):
        with self.assertRaises(SchemaError):
            load_trace("/definitely/not/here.jsonl")
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "t.jsonl")
            with open(p, "w") as fh:
                fh.write(json.dumps(GOOD) + "\n" + json.dumps({**GOOD, "duration_ms": "x"}) + "\n")
            with self.assertRaises(SchemaError):
                load_trace(p)
            recs, errs = load_trace_lenient(p)
            self.assertEqual(len(recs), 1)
            self.assertEqual(len(errs), 1)
            with self.assertRaises(SchemaError):
                load_trace(p, max_bytes=10)
            with open(p, "wb") as fh:
                fh.write(b"\xff\xfe\x00bad")
            with self.assertRaises(SchemaError):
                load_trace(p)


if __name__ == "__main__":
    unittest.main()
