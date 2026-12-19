"""Install an exact wheel into a disposable venv and rehearse a split WSL deployment."""

import hashlib
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile


def verify(wheel: Path, expected: str, root: Path) -> None:
    if not __debug__:
        raise RuntimeError("Run verification without Python optimization")
    if hashlib.sha256(wheel.read_bytes()).hexdigest() != expected:
        raise ValueError("Unexpected artifact")
    env = dict(
        PATH="/usr/bin:/bin",
        HOME=str(root),
        TMPDIR=str(root),
        PIP_NO_INDEX="1",
        AGY_DISABLE_ASYNC_WORKER="1",
        AGY_STOP_SYNC_ADVISORY="1",
        AGY_WORKSPACE_ROOT=str(root),
        AGY_PRIVATE_DIR=str(root / "private"),
        AGY_CLI_HOME=str(root / "cli"),
        AGENT_TELEMETRY_PATH=str(root / "trace"),
    )
    ws = root / "workspace"
    ws.mkdir()

    def run(*cmd, data=None):
        return subprocess.run(
            cmd,
            input=json.dumps(data) if data is not None else None,
            cwd=ws,
            env=env,
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            timeout=90,
        ).stdout

    run(sys.executable, "-I", "-m", "venv", root / "venv")
    python = root / "venv/bin/python"
    run(python, "-I", "-m", "pip", "install", "--no-deps", "--no-index", wheel)
    first, second = root / "global.json", root / "local.json"
    first.write_text(
        json.dumps(
            {
                "unrelated": {"Stop": [{"type": "command", "command": "notify"}]},
                "post": {
                    "PostToolUse": [
                        {
                            "matcher": "",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "/old/python -m agy_toolkit.post_tool_use",
                                }
                            ],
                        }
                    ]
                },
            }
        )
    )
    second.write_text(
        json.dumps(
            {
                "local": {
                    "Stop": [
                        {
                            "type": "command",
                            "command": "/usr/bin/env AGY_SUPERVISOR_STATE_DIR=/old /other/python -m agy_toolkit.universal_stop_miner",
                        }
                    ]
                }
            }
        )
    )
    before = [p.read_bytes() for p in (first, second)]
    old = root / "previous"
    other = root / "older"
    old.mkdir()
    other.mkdir()
    bundle = root / "deployment"

    def deploy(action, *args):
        run(
            python,
            "-I",
            "-m",
            "agy_toolkit.deploy",
            action,
            "--wheel",
            wheel,
            "--sha256",
            expected,
            "--bundle",
            bundle,
            "--config",
            first,
            "--config",
            second,
            *args,
        )

    deploy("prepare", "--source", old, "--source", other)
    deploy("activate")
    deploy("health")
    commands = {}
    for path in (first, second):
        for group in json.loads(path.read_text()).values():
            for event, handlers in group.items():
                for handler in handlers:
                    for hook in handler.get("hooks", [handler]):
                        if hook["command"] == "notify":
                            continue
                        args = shlex.split(hook["command"])
                        assert (
                            args[2] == str(python)
                            and args[1] == f"AGY_SUPERVISOR_STATE_DIR={bundle}/state"
                        )
                        assert event not in commands
                        commands[event] = args
    payload = dict(
        cwd=str(ws),
        workspacePaths=[str(ws)],
        conversationId="fixture",
        sessionId="session",
        lastUserInput="Fix the parser bug in parser.py",
    )
    call = dict(id="call-one", name="run_command", args={"CommandLine": "git status"})
    for event in ("SessionStart", "PreToolUse", "PostToolUse", "Stop"):
        data = dict(payload)
        if event in ("PreToolUse", "PostToolUse"):
            data["toolCall"] = call
        if event == "PostToolUse":
            data.update(
                exitCode=0,
                status="DONE",
                toolDurationMs=9,
                permissionOutcome="approved",
            )
        reply = json.loads(run(*commands[event], data=data))
        if event == "PreToolUse":
            assert reply["decision"] == "allow"
        if event == "SessionStart":
            assert reply["injectSteps"]
    records = [json.loads(line) for line in (root / "trace").read_text().splitlines()]
    assert [r["hook"] for r in records] == [
        "SessionStart",
        "PreToolUse",
        "PostToolUse",
        "Stop",
    ]
    assert all(r["ok"] for r in records)
    assert (
        len({r["session"] for r in records})
        == len({r["objective_id"] for r in records})
        == 1
    )
    assert (
        records[3]["ptu_records_loaded"] == 1
        and records[3]["internal_decision"] == "BLOCK_UNVERIFIED"
    )
    assert records[1]["tool_call_id"] == records[2]["tool_call_id"]
    stats = json.loads(
        run(
            python, "-I", "-m", "agy_eval", "stats", "--trace", root / "trace", "--json"
        )
    )
    assert stats["observations"]["execution_outcomes"] == {"succeeded": 1}
    deploy("health")
    deploy("rollback")
    assert before == [p.read_bytes() for p in (first, second)]
    assert len(list((bundle / "state").glob("*/outcome_supervisor.db"))) == 1
    assert not list(old.iterdir()) and not list(other.iterdir())
    print(
        "Verified isolated installation, four hooks, evaluation, health and rollback",
        records[0]["runtime_version"],
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        verify(Path(sys.argv[1]).resolve(), sys.argv[2], Path(tmp))
