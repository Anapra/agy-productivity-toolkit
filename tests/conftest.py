"""Global pytest isolation for AGY supervisor state."""
import os
import tempfile
import pytest


@pytest.fixture(scope="session", autouse=True)
def isolate_supervisor_state_dir():
    """Ensure all tests and child subprocesses use an isolated temporary AGY_SUPERVISOR_STATE_DIR."""
    orig = os.environ.get("AGY_SUPERVISOR_STATE_DIR")
    with tempfile.TemporaryDirectory(prefix="agy_pytest_sup_") as tmp_sup:
        os.environ["AGY_SUPERVISOR_STATE_DIR"] = tmp_sup
        try:
            yield tmp_sup
        finally:
            if orig is None:
                os.environ.pop("AGY_SUPERVISOR_STATE_DIR", None)
            else:
                os.environ["AGY_SUPERVISOR_STATE_DIR"] = orig
