"""Shared process-level isolation for both unittest and pytest test runners."""
from __future__ import annotations

import atexit
import os
import tempfile

_ISO_TMP: tempfile.TemporaryDirectory[str] | None = None
_ISO_ROOT: str | None = None


def ensure_test_isolation() -> str:
    """Ensure AGY runtime state/telemetry env vars point to an isolated temporary directory."""
    global _ISO_TMP, _ISO_ROOT
    if _ISO_ROOT is None:
        _ISO_TMP = tempfile.TemporaryDirectory(prefix="agy_test_iso_")
        _ISO_ROOT = _ISO_TMP.name
        atexit.register(_ISO_TMP.cleanup)

        sup_dir = os.path.join(_ISO_ROOT, "supervisor")
        tel_path = os.path.join(_ISO_ROOT, "telemetry", "hooks.jsonl")
        os.makedirs(sup_dir, exist_ok=True)
        os.makedirs(os.path.dirname(tel_path), exist_ok=True)

        os.environ.setdefault("AGY_SUPERVISOR_STATE_DIR", sup_dir)
        os.environ.setdefault("AGENT_TELEMETRY_PATH", tel_path)
    return _ISO_ROOT
