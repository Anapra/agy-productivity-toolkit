#!/usr/bin/env python3
"""
Incremental Pattern Miner for Antigravity Workspaces
Thin wrapper over agy_toolkit.miner_core.
"""
import os
import sys

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agy_toolkit.miner_core import run_incremental_mine  # noqa: E402

if __name__ == "__main__":
    ws = sys.argv[1] if len(sys.argv) > 1 else os.getcwd()
    res = run_incremental_mine(ws)
    new_found = res[0] if isinstance(res, tuple) else res
    print(f"Incremental scan completed for {ws}. New candidates staged: {new_found}")
