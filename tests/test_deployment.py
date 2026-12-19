import tests._isolation  # noqa: F401
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from agy_toolkit import deploy


class Deployment(unittest.TestCase):
    def test_reconcile_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, other, target = (root / n for n in ("old", "other", "next"))
            for folder in (source, other):
                (folder / "ws").mkdir(parents=True)
                with sqlite3.connect(folder / "ws/runtime.db") as db:
                    db.execute("create table events (id integer primary key)")
            deploy.reconcile([source, other], target)
            deploy.reconcile([source, other], target)
            with sqlite3.connect(other / "ws/runtime.db") as db:
                db.execute("insert into events values (1)")
            with self.assertRaises(ValueError):
                deploy.reconcile([source, other], root / "conflict")
            config = root / "hooks.json"
            original = {"custom": {"Stop": [{"type": "command", "command": "notify"}]}}
            config.write_text(json.dumps(original))
            updated = deploy.registrations(original, target)
            self.assertEqual(updated["custom"], original["custom"])
            self.assertEqual(updated, deploy.registrations(updated, target))
            self.assertEqual(json.dumps(updated).count("AGY_SUPERVISOR_STATE_DIR="), 4)
            second = root / "local.json"
            second.write_text(
                json.dumps(
                    {
                        "old": {
                            "Stop": [
                                {
                                    "type": "command",
                                    "command": "/usr/bin/env AGY_SUPERVISOR_STATE_DIR=/old /old/python -m agy_toolkit.universal_stop_miner",
                                }
                            ]
                        }
                    }
                )
            )
            paths = [config, second]
            bundle = root / "bundle"
            deploy.prepare(paths, [source], bundle, "synthetic")
            deploy.switch(paths, bundle)
            self.assertEqual(
                (config.read_text() + second.read_text()).count(
                    "AGY_SUPERVISOR_STATE_DIR="
                ),
                4,
            )
            self.assertNotIn("/old/python", second.read_text())
            target = bundle / "state"
            (target / "new").write_text("later")
            deploy.switch(paths, bundle, restore=True)
            self.assertIn("/old/python", second.read_text())
            self.assertEqual(json.loads(config.read_text()), original)
            self.assertEqual((target / "new").read_text(), "later")

    def test_invalid_schema_and_changed_plan(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "old"
            source.mkdir()
            hooks = root / "hooks"
            hooks.write_text("{}")
            bundle = root / "backup"
            deploy.prepare([hooks], [source], bundle, "synthetic")
            (bundle / "activated-0").write_text("{}")
            with self.assertRaises(ValueError):
                deploy.switch([hooks], bundle)
            database = source / "outcome_supervisor.db"
            with sqlite3.connect(database) as db:
                db.execute("CREATE TABLE schema_migrations (version INTEGER)")
                db.execute("INSERT INTO schema_migrations VALUES (9999)")
            with self.assertRaises(ValueError):
                deploy.reconcile([source], root / "next")
