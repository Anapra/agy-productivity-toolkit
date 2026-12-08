"""Global pytest isolation for AGY supervisor state and telemetry."""
import os
import tempfile
import pytest

from tests._isolation import ensure_test_isolation

ensure_test_isolation()


@pytest.fixture(scope="session", autouse=True)
def isolate_supervisor_state_dir():
    """Ensure all tests and child subprocesses use an isolated temporary AGY_SUPERVISOR_STATE_DIR."""
    orig_sup = os.environ.get("AGY_SUPERVISOR_STATE_DIR")
    orig_tel = os.environ.get("AGENT_TELEMETRY_PATH")
    with tempfile.TemporaryDirectory(prefix="agy_pytest_sup_") as tmp_sup:
        os.environ["AGY_SUPERVISOR_STATE_DIR"] = tmp_sup
        os.environ.setdefault("AGENT_TELEMETRY_PATH", os.path.join(tmp_sup, "hooks.jsonl"))
        try:
            yield tmp_sup
        finally:
            if orig_sup is None:
                os.environ.pop("AGY_SUPERVISOR_STATE_DIR", None)
            else:
                os.environ["AGY_SUPERVISOR_STATE_DIR"] = orig_sup
            if orig_tel is None:
                os.environ.pop("AGENT_TELEMETRY_PATH", None)
            else:
                os.environ["AGENT_TELEMETRY_PATH"] = orig_tel
