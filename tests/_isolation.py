"""Initialize before importing runtime modules, including unittest flat discovery."""

import os
from pathlib import Path
import tempfile

_ROOT = tempfile.TemporaryDirectory(prefix="agy-test-", dir="/tmp")


def ensure_test_isolation() -> str:
    return _ROOT.name


root = Path(_ROOT.name)
for name in tuple(os.environ):
    if name.startswith("AGY_") or name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        os.environ.pop(name)
for key, folder in {
    "HOME": "home",
    "AGY_CLI_HOME": "home/.gemini/antigravity-cli",
    "AGY_WORKSPACE_ROOT": "home/.gemini/antigravity-cli/tmp",
    "AGY_PRIVATE_DIR": "home/.gemini/antigravity-cli/tmp/private-workspace",
    "AGY_SUPERVISOR_STATE_DIR": "supervisor",
    "TMPDIR": "home/.gemini/antigravity-cli/tmp",
    "TEMP": "home/.gemini/antigravity-cli/tmp",
    "TMP": "home/.gemini/antigravity-cli/tmp",
    "XDG_CONFIG_HOME": "config",
    "XDG_CACHE_HOME": "cache",
    "XDG_DATA_HOME": "data",
}.items():
    (root / folder).mkdir(parents=True, exist_ok=True)
    os.environ[key] = str(root / folder)
tempfile.tempdir = os.environ["TMPDIR"]
os.environ.update(
    AGENT_TELEMETRY_PATH=str(root / "home/.gemini/antigravity-cli/hooks.jsonl"),
    AGY_DISABLE_ASYNC_WORKER="1",
    AGY_STOP_SYNC_ADVISORY="1",
    PIP_NO_INDEX="1",
)
