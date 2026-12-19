"""Explicit offline deployment. Quiesce writers before taking snapshots or switching hooks."""

from __future__ import annotations

import argparse
from contextlib import closing, ExitStack
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import shlex
import sqlite3
import sys
import tempfile
import zipfile

from agy_toolkit import __version__
from agy_toolkit.miner_core import atomic_write_text, file_lock
from agy_toolkit.rule_registry import build_canonical_hooks_config


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def inventory(root: Path, dest: Path | None = None) -> dict[str, str]:
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Expected an existing state directory")
    manifest = {}
    for src in sorted(root.rglob("*")):
        if src.is_symlink():
            raise ValueError("State contains a symbolic link")
        if src.is_dir() or src.name.endswith((".lock", "-wal", "-shm")):
            continue
        if not src.is_file():
            raise ValueError("Unexpected state entry")
        relative = src.relative_to(root)
        target = dest / relative if dest else None
        if target:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if src.suffix in {".db", ".sqlite", ".sqlite3"}:
            with closing(sqlite3.connect(src.as_uri() + "?mode=ro", uri=True)) as db:
                if (
                    db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                    or db.execute("PRAGMA foreign_key_check").fetchone()
                ):
                    raise ValueError("Invalid database")
                if src.name == "outcome_supervisor.db":
                    from agy_toolkit.outcome_store import SCHEMA_VERSION, _DDL

                    version = db.execute(
                        "SELECT MAX(version) FROM schema_migrations"
                    ).fetchone()[0]
                    if version != SCHEMA_VERSION:
                        raise ValueError(
                            "Reconcile supervisor schema on a copy before deployment"
                        )
                    with closing(sqlite3.connect(":memory:")) as reference:
                        reference.executescript(_DDL)
                        for (table,) in reference.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ):
                            required = set(
                                reference.execute(
                                    "SELECT name, type FROM pragma_table_info(?)",
                                    (table,),
                                )
                            )
                            actual = set(
                                db.execute(
                                    "SELECT name, type FROM pragma_table_info(?)",
                                    (table,),
                                )
                            )
                            if not required.issubset(actual):
                                raise ValueError("Incomplete supervisor schema")
                checksum = hashlib.sha256()
                for line in db.iterdump():
                    checksum.update(line.encode() + b"\n")
                manifest[str(relative)] = checksum.hexdigest()
                if target:
                    with closing(sqlite3.connect(target)) as snapshot:
                        db.backup(snapshot)
        else:
            content = src.read_bytes()
            manifest[str(relative)] = digest(content)
            if target:
                target.write_bytes(content)
        if target:
            target.chmod(0o600)
    return manifest


def reconcile(sources: list[Path], target: Path) -> None:
    """Union disjoint workspace trees. Require identical snapshots for overlapping workspaces."""
    if not sources or any(
        p.resolve().is_relative_to(target.resolve())
        or target.resolve().is_relative_to(p.resolve())
        for p in sources
    ):
        raise ValueError("Require separate state roots")
    expected = {}
    for source in sources:
        entries = inventory(source)
        overlap = {Path(k).parts[0] for k in expected} & {
            Path(k).parts[0] for k in entries
        }
        for key in expected.keys() | entries.keys():
            if Path(key).parts[0] in overlap and expected.get(key) != entries.get(key):
                raise ValueError(
                    "Conflicting workspace state. Reconcile explicitly on copies."
                )
        expected.update(entries)
    if target.exists():
        if expected != inventory(target):
            raise ValueError("State differs from previous migration")
        return
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        stage = Path(tmp) / "state"
        stage.mkdir(mode=0o700)
        for source in sources:
            inventory(source, stage)
        if inventory(stage) != expected:
            raise ValueError("Snapshot changed during copy")
        stage.rename(target)


def registrations(existing: dict, state: Path) -> dict:
    if not isinstance(existing, dict) or not state.is_absolute():
        raise ValueError("Invalid hooks or state")
    result = json.loads(json.dumps(existing))
    canonical = build_canonical_hooks_config()
    for group, spec in canonical.items():
        event, entries = next(iter(spec.items()))
        item = entries[0]
        hook = item.get("hooks", entries)[0]
        module = hook["command"].split()[-1]
        command = shlex.join(
            [
                "/usr/bin/env",
                "AGY_SUPERVISOR_STATE_DIR=" + str(state.resolve()),
                sys.executable,
                "-I",
                "-m",
                module,
            ]
        )
        matched = False
        for section in result.values():
            if not isinstance(section, dict):
                continue
            for name, handlers in section.items():
                if not isinstance(handlers, list):
                    continue
                for entry in handlers:
                    if not isinstance(entry, dict):
                        continue
                    for old in entry.get("hooks", [entry]):
                        args = shlex.split(old.get("command", ""))
                        script = module.split(".")[-1] + ".py"
                        if module not in args and script not in [
                            os.path.basename(x) for x in args
                        ]:
                            continue
                        if (
                            len(args) in (5, 6)
                            and args[0] in {"env", "/usr/bin/env"}
                            and args[1].startswith("AGY_SUPERVISOR_STATE_DIR=")
                        ):
                            args = args[2:]
                            if args[1:2] == ["-I"]:
                                args.pop(1)
                        if (
                            matched
                            or name != event
                            or entry.get("matcher", "") != item.get("matcher", "")
                            or old.get("type") != "command"
                            or not (
                                args == shlex.split(command)
                                or (
                                    args[-2:] == ["-m", module]
                                    and len(args) == 3
                                    and Path(args[0]).name.startswith("python")
                                )
                                or (
                                    len(args) == 2
                                    and Path(args[0]).name.startswith("python")
                                    and Path(args[1]).name == script
                                )
                            )
                        ):
                            raise ValueError("Ambiguous toolkit registration")
                        old["command"] = command
                        matched = True
        if not matched:
            hook["command"] = command
            result.setdefault(group, {}).setdefault(event, []).extend(entries)
    return result


def verify(wheel: Path, sha256: str) -> None:
    if (
        digest(wheel.read_bytes()) != sha256
        or sys.prefix == sys.base_prefix
        or not sys.flags.isolated
    ):
        raise ValueError("Require verified wheel and isolated venv interpreter (-I)")
    if metadata.version("agy-productivity-toolkit") != __version__:
        raise ValueError("Version mismatch")
    import agy_eval
    import agy_toolkit

    with zipfile.ZipFile(wheel) as archive:
        for package in (agy_toolkit, agy_eval):
            directory = Path(package.__file__).resolve().parent
            if not directory.is_relative_to(Path(sys.prefix).resolve()):
                raise ValueError("Module outside environment")
            members = {
                n
                for n in archive.namelist()
                if n.startswith(package.__name__ + "/") and n.endswith(".py")
            }
            if not members or members != {
                str(p.relative_to(directory.parent)) for p in directory.rglob("*.py")
            }:
                raise ValueError("Unexpected installed modules")
            for member in members:
                if (directory.parent / member).read_bytes() != archive.read(member):
                    raise ValueError("Installed source differs from artifact")


def configure(files: list[dict], state: Path) -> list[dict]:
    """Check for duplicates across registries. Keep each handler at its existing scope."""
    combined = {}
    owners = {}
    for index, groups in enumerate(files):
        for key, spec in groups.items():
            alias = f"{index}/{key}"
            combined[alias] = spec
            owners[alias] = index, key
    updated = registrations(combined, state)
    result = [{} for _ in files]
    for alias, spec in updated.items():
        index, key = owners.get(alias, (0, alias))
        if key in result[index]:
            raise ValueError("Conflicting registration group")
        result[index][key] = spec
    return result


def switch(paths: list[Path], bundle: Path, *, restore: bool = False) -> None:
    """Commit one atomic replacement per file under ordered locks, with crash recovery."""
    with ExitStack() as locks:
        for path in sorted(paths):
            locks.enter_context(file_lock(path))
        original = [(bundle / f"original-{i}").read_text() for i in range(len(paths))]
        activated = [(bundle / f"activated-{i}").read_text() for i in range(len(paths))]
        manifest = json.loads((bundle / "manifest").read_text())
        if [digest(t.encode()) for t in original + activated] != manifest[
            "config_digests"
        ]:
            raise ValueError("Prepared configuration changed")
        for i, path in enumerate(paths):
            if path.read_text() not in (
                [original[i], activated[i]] if restore else [original[i]]
            ):
                raise ValueError("Concurrent hooks edit. Reconcile before continuing.")
        changed = []
        try:
            for i, path in enumerate(paths):
                atomic_write_text(path, original[i] if restore else activated[i])
                changed.append(i)
        except Exception:
            if not restore:
                for i in reversed(changed):
                    atomic_write_text(paths[i], original[i])
            raise


def prepare(
    paths: list[Path], sources: list[Path], bundle: Path, wheel_hash: str
) -> None:
    if (
        not sources
        or any(
            p.is_symlink() or bundle.resolve().is_relative_to(p.resolve())
            for p in sources
        )
        or any(
            p.resolve().is_relative_to(q.resolve())
            for i, p in enumerate(sources)
            for j, q in enumerate(sources)
            if i != j
        )
    ):
        raise ValueError("Identify independent state roots")
    bundle.mkdir(mode=0o700)
    originals = [path.read_text() for path in paths]
    updated = configure([json.loads(text) for text in originals], bundle / "state")
    for i, text in enumerate(originals):
        (bundle / f"original-{i}").write_text(text)
        (bundle / f"activated-{i}").write_text(json.dumps(updated[i], indent=2) + "\n")
    snapshots = []
    for i, source in enumerate(sources):
        snapshots.append(bundle / f"snapshot-{i}")
        reconcile([source.resolve()], snapshots[-1])
    reconcile(snapshots, bundle / "state")
    (bundle / "manifest").write_text(
        json.dumps(
            {
                "sources": [str(p.resolve()) for p in sources],
                "wheel": wheel_hash,
                "config_digests": [
                    digest((bundle / f"{label}-{i}").read_bytes())
                    for label in ("original", "activated")
                    for i in range(len(paths))
                ],
                "interpreter": sys.executable,
                "paths": [str(p.resolve()) for p in paths],
            }
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "activate", "health", "rollback"])
    parser.add_argument("--config", type=Path, required=True, action="append")
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--source", type=Path, action="append", default=[])
    parser.add_argument("--wheel", type=Path)
    parser.add_argument("--sha256")
    args = parser.parse_args()
    bundle = args.bundle.resolve()
    state = bundle / "state"
    paths = [p.resolve() for p in args.config]
    if any(p.is_symlink() for p in args.config) or len(paths) != len(set(paths)):
        parser.error("Use distinct actual configuration files")
    if args.action != "prepare":
        plan = json.loads((bundle / "manifest").read_text())
        if [str(p) for p in paths] != plan["paths"]:
            parser.error("Use the original configuration files in order")
    if args.action == "rollback":
        switch(paths, bundle, restore=True)
        print(json.dumps({"action": "rollback", "state_retained": True}))
        return
    if not args.wheel or not args.sha256:
        parser.error("Supply --wheel and --sha256")
    verify(args.wheel, args.sha256)
    if args.action == "prepare":
        prepare(paths, args.source, bundle, args.sha256)
    else:
        if (
            args.sha256 != plan["wheel"]
            or sys.executable != plan["interpreter"]
            or not state.is_dir()
        ):
            raise ValueError("Deployment identity mismatch")
        if args.action == "activate":
            for i, source in enumerate(plan["sources"]):
                reconcile([Path(source)], bundle / f"snapshot-{i}")
            reconcile([Path(p) for p in plan["sources"]], state)
            switch(paths, bundle)
        try:
            current = [json.loads(p.read_text()) for p in paths]
            if current != configure(current, state):
                raise ValueError("Registration mismatch")
            inventory(state)
        except Exception:
            if args.action == "activate":
                switch(paths, bundle, restore=True)
            raise
    print(
        json.dumps(
            {"action": args.action, "version": __version__, "sha256": args.sha256}
        )
    )


if __name__ == "__main__":
    main()
