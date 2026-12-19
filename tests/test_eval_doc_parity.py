import tests._isolation  # noqa: F401  (flat unittest discovery)
import unittest
from pathlib import Path

from agy_eval.cli import build_parser
from agy_eval.invariants import CHECKS

ROOT = Path(__file__).resolve().parent.parent
DOC = (ROOT / "docs" / "agy-eval.md").read_text(encoding="utf-8")
SCHEMA_DOC = (ROOT / "docs" / "telemetry-schema.md").read_text(encoding="utf-8")


def subparsers():
    parser = build_parser()
    action = next(a for a in parser._actions if a.__class__.__name__ == "_SubParsersAction")
    return action.choices


class TestDocParity(unittest.TestCase):
    def test_every_command_is_documented(self):
        for name in subparsers():
            self.assertIn(f"agy-eval {name}", DOC, name)

    def test_every_flag_is_documented(self):
        for name, sp in subparsers().items():
            for action in sp._actions:
                for opt in action.option_strings:
                    if opt.startswith("--") and opt != "--help":
                        self.assertIn(opt, DOC, f"{name} {opt}")

    def test_defaults_in_docs_match_code(self):
        sp = subparsers()
        self.assertEqual(sp["diff"].get_default("max_cost_increase"), 0.15)
        self.assertIn("(default 0.15)", DOC)
        self.assertEqual(sp["run"].get_default("max_live_runs"), 5)
        self.assertIn("(default 5)", DOC)
        self.assertEqual(sp["calibrate"].get_default("max_false_negative_rate"), 0.10)
        self.assertIn("(default 0.10)", DOC)

    def test_exit_codes_and_checks_documented(self):
        for code in ("| 0 |", "| 1 |", "| 2 |"):
            self.assertIn(code, DOC)
        for cid, name in CHECKS.items():
            self.assertIn(cid, DOC)
            self.assertIn(cid, SCHEMA_DOC)
            self.assertIn(name, DOC)

    def test_workflows_reference_real_commands(self):
        for wf in (ROOT / ".github" / "workflows").glob("agy-eval-*.yml"):
            text = wf.read_text()
            for line in text.splitlines():
                if "python -m agy_eval " in line:
                    cmd = line.split("python -m agy_eval ", 1)[1].split()[0]
                    self.assertIn(cmd, subparsers(), f"{wf.name}: unknown command {cmd}")


if __name__ == "__main__":
    unittest.main()
