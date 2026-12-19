"""AGY Engineering Productivity & Continuous Improvement Toolkit (Stdlib-Only)."""

__version__ = "2.2.0rc1"

from agy_toolkit.config import (
    BENCHMARKS_DIR,
    PACKAGE_DIR,
    REPO_ROOT,
    get_cli_home,
    get_private_dir,
    get_routing_history_dir,
    get_routing_policy_path,
    get_runtime_routing_policy_path,
    get_workspace_root,
)

__all__ = [
    "__version__",
    "BENCHMARKS_DIR",
    "PACKAGE_DIR",
    "REPO_ROOT",
    "get_cli_home",
    "get_private_dir",
    "get_routing_history_dir",
    "get_routing_policy_path",
    "get_runtime_routing_policy_path",
    "get_workspace_root",
]
