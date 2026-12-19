"""Bounded local recovery hints. Never authorize completion or replay work."""

from __future__ import annotations

import json
from pathlib import Path
import time

from agy_toolkit.host_events import opaque
from agy_toolkit.miner_core import atomic_write_text, file_lock
from agy_toolkit.objective_guard import _supervisor_auth_dir
from agy_toolkit.outcome_store import OutcomeStore


def _path(workspace: str, session: str) -> Path:
    return Path(_supervisor_auth_dir(workspace)) / f"resume-{opaque(session)}.json"


def _identity(workspace: str, session: str, obj: dict) -> dict:
    root = Path(workspace).resolve()
    paths = {".git/HEAD", ".git/index"}
    for criterion in obj["criteria"]:
        spec = criterion["spec"]
        for field in ("watched_paths", "relevant_impl_paths", "relevant_test_paths"):
            paths.update(spec.get(field) or [])
    if len(paths) > 64:
        raise ValueError("Recovery scope exceeds limit")
    stamps = []
    for path in sorted(paths):
        file = (root / path).resolve()
        if not file.is_relative_to(root):
            raise ValueError("Recovery path outside workspace")
        try:
            stat = file.stat()
            stamps.append((path, stat.st_ino, stat.st_size, stat.st_mtime_ns))
        except FileNotFoundError:
            stamps.append((path, None))
    return {
        "version": 1,
        "scope": opaque(str(root), session, obj["objective_id"]),
        "revision": obj["revision"],
        "stamp": opaque(json.dumps(stamps)),
        "fingerprint": obj["current_change_fingerprint"],
    }


def checkpoint(workspace: str, session: str, obj: dict) -> Path:
    path = _path(workspace, session)
    identity = _identity(workspace, session, obj)
    with file_lock(path):
        try:
            previous = json.loads(path.read_text())
        except (FileNotFoundError, ValueError):
            previous = None
        if not isinstance(previous, dict) or previous.get("identity") != identity:
            atomic_write_text(
                path,
                json.dumps(dict(identity=identity, saved=time.time(), delivered=False)),
            )
    return path


def restore(workspace: str, session: str, contract: dict) -> str:
    path = _path(workspace, session)
    if not session or not path.is_file():
        return ""
    with file_lock(path):
        try:
            if path.stat().st_size > 4096:
                return ""
            record = json.loads(path.read_text())
            obj = OutcomeStore(workspace).get_objective(contract["objective_id"])
            if (
                not obj
                or session not in obj["associated_sessions"]
                or not isinstance(record, dict)
                or record.get("delivered") is not False
                or not 0 <= time.time() - record["saved"] <= 43200
                or obj["lifecycle_state"] in {"COMPLETED", "ABANDONED", "SUPERSEDED"}
                or (obj["expires_at"] and time.time() >= obj["expires_at"])
                or record["identity"] != _identity(workspace, session, obj)
            ):
                return ""
            record["delivered"] = True
            atomic_write_text(path, json.dumps(record))
        except (ValueError, KeyError, TypeError, OSError):
            return ""
    pending = sum(c["mandatory"] and c["state"] != "VERIFIED" for c in obj["criteria"])
    return (
        f"Resuming objective {record['identity']['scope'][:12]} at revision {obj['revision']}. "
        f"{pending} required criteria remain unverified. Review the original requirements, "
        "constraints and current files before continuing. Obtain approval for any missing oracle."
    )
