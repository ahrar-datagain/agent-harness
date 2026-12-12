"""Ask Codex which registrations it will run. Never edit or inspect its trust store."""

import json
import os
import selectors
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from .launcher import MARKER, command
from .settings import Change


def listing(home: Path) -> dict[str, Any]:
    # https://learn.chatgpt.com/docs/app-server — initialize once, then hooks/list.
    deadline = time.monotonic() + 5
    with (
        subprocess.Popen(
            ["codex", "app-server", "--listen", "stdio://"],
            env={**os.environ, "CODEX_HOME": str(home)},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as proc,
        selectors.DefaultSelector() as selector,
    ):
        assert proc.stdin and proc.stdout
        try:
            selector.register(proc.stdout, selectors.EVENT_READ)
            pending = bytearray()

            def rpc(message: dict[str, Any]) -> dict[str, Any]:
                assert proc.stdin and proc.stdout
                proc.stdin.write((json.dumps(message) + "\n").encode())
                proc.stdin.flush()
                if "id" not in message:
                    return {}
                while time.monotonic() < deadline:
                    if b"\n" not in pending:
                        if not selector.select(deadline - time.monotonic()):
                            break
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        pending.extend(chunk)
                        continue
                    line, _, tail = pending.partition(b"\n")
                    pending[:] = tail
                    reply: dict[str, Any] = json.loads(line)
                    if reply.get("id") == message["id"]:
                        return reply["result"]
                raise TimeoutError

            rpc(
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {"name": "harness", "version": "1"},
                        "capabilities": {"experimentalApi": True},
                    },
                }
            )
            rpc({"method": "initialized"})
            result = rpc(
                {"id": 2, "method": "hooks/list", "params": {"cwds": [os.getcwd()]}}
            )
            data = result["data"][0]
            if not data["hooks"]:
                features = rpc(
                    {"id": 3, "method": "experimentalFeature/list", "params": {}}
                )
                if any(
                    f["name"] == "hooks" and f["enabled"] is False
                    for f in features["data"]
                ):
                    data["disabled"] = True
            return data
        finally:
            try:
                proc.stdin.close()
            except BrokenPipeError:
                pass
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()


def trust(change: Change) -> str:
    try:
        data = listing(change.path.parent)
        if data.get("disabled"):
            return "disabled"
        if data.get("errors"):
            return "unknown"
        matches = [row for row in data["hooks"] if MARKER in (row.get("command") or "")]
        if not matches:
            return (
                "unknown"
                if data.get("warnings") or change.status != "missing"
                else "missing"
            )
        row = matches[0]
        if (
            len(matches) != 1
            or row["source"] != "user"
            or row["sourcePath"] != str(change.path)
            or change.status == "missing"
        ):
            return "duplicate"
        if row["enabled"] is not True:
            return "disabled"
        if (
            row["handlerType"] != "command"
            or row["eventName"] != "preToolUse"
            or row["matcher"] != "^Bash$"
            or row["command"] != command(change.state)
            or row["async"] is not False
        ):
            return "modified"
        state = row["trustStatus"]
        return state if state in ("trusted", "modified", "untrusted") else "unknown"
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        subprocess.SubprocessError,
    ):
        return "unknown"
