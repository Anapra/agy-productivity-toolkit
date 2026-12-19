import tests._isolation  # noqa: F401  (flat unittest discovery)
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

DESTINATIONS = (
    "HOME",
    "AGY_CLI_HOME",
    "AGY_SUPERVISOR_STATE_DIR",
    "AGY_PRIVATE_DIR",
    "AGY_WORKSPACE_ROOT",
    "TMPDIR",
    "TEMP",
    "TMP",
    "AGENT_TELEMETRY_PATH",
)


class TestIsolation(unittest.TestCase):
    def test_sentinels(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as base:
            sentinel = Path(base) / "inherited"
            sentinel.mkdir()
            marker = sentinel / "hooks"
            marker.write_text("unchanged")
            env = dict(os.environ, **dict.fromkeys(DESTINATIONS, str(sentinel)))
            env["AGENT_TELEMETRY_PATH"] = str(marker)
            probe = """
import os, tempfile, subprocess, sys
tempfile.gettempdir()
from tests._isolation import ensure_test_isolation
root = ensure_test_isolation()
assert tempfile.gettempdir().startswith(root + '/')
for key in sys.argv[1:]:
    assert os.environ[key].startswith(root + '/'), key
subprocess.run([sys.executable, '-c', 'import os; open(os.environ["AGENT_TELEMETRY_PATH"],"a").write("probe")'], check=True)
"""
            subprocess.run(
                [sys.executable, "-c", probe, *DESTINATIONS], check=True, env=env
            )
            self.assertEqual(list(sentinel.iterdir()), [marker])
            self.assertEqual(marker.read_text(), "unchanged")
