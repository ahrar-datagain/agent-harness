"""Ask Codex which registrations it will run. Never edit or inspect its trust store."""

import json
import os
import selectors
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from harness_core.processes import finish_group

from .launcher import MARKER, command
from .settings import Change


def listing(home: Path, *, timeout: float = 15) -> dict[str, Any]:
    return listings(home, [Path.cwd()], timeout=timeout)[0]


def listings(
    home: Path, roots: list[Path], *, timeout: float = 15
) -> list[dict[str, Any]]:
    """One native query across all requested workspaces, including nested repositories."""
    # https://learn.chatgpt.com/docs/app-server — initialize once, then hooks/list.
    deadline = time.monotonic() + timeout
    with (
        subprocess.Popen(
            ["codex", "app-server", "--listen", "stdio://"],
            # Hook inspection needs local configuration only. Keep provider
            # startup from fetching remote plugin catalogs through Git.
            env={
                **os.environ,
                "CODEX_HOME": str(home),
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_ALLOW_PROTOCOL": "",
                "GIT_TERMINAL_PROMPT": "0",
            },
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
                {
                    "id": 2,
                    "method": "hooks/list",
                    "params": {"cwds": [str(root) for root in roots]},
                }
            )
            rows: list[dict[str, Any]] = result["data"]
            if len(rows) != len(roots):
                raise ValueError
            if any(not item["hooks"] for item in rows):
                features = rpc(
                    {"id": 3, "method": "experimentalFeature/list", "params": {}}
                )
                if any(
                    f["name"] == "hooks" and f["enabled"] is False
                    for f in features["data"]
                ):
                    for item in rows:
                        if not item["hooks"]:
                            item["disabled"] = True
            return rows
        finally:
            # communicate closes stdin and drains any remaining notifications.
            # Give Codex time to finish its own cleanup before escalating.
            try:
                try:
                    proc.communicate(timeout=1)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                        proc.communicate(timeout=1)
                    except ProcessLookupError, subprocess.TimeoutExpired:
                        pass
            finally:
                finish_group(proc)


def trust(change: Change, *, timeout: float = 15) -> str:
    try:
        data = listing(change.path.parent, timeout=timeout)
        if data.get("disabled"):
            return "disabled"
        if data.get("errors"):
            return "unknown"
        matches = [row for row in data["hooks"] if MARKER in (row.get("command") or "")]
        if not matches:
            warnings = data.get("warnings", [])
            # Codex reports EOF for an empty hooks.json. Only this known-empty
            # destination can be initialized despite its own parse warning.
            if change.before is not None and not change.before.strip(b" \t\r\n"):
                prefix = f"failed to parse hooks config {change.path}: EOF while parsing a value at line "
                warnings = [item for item in warnings if not item.startswith(prefix)]
            return "unknown" if warnings or change.status != "missing" else "missing"
        row = matches[0]
        if (
            len(matches) != 1
            or row["source"] != "user"
            or change.status == "missing"
            or not change.path.samefile(row["sourcePath"])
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
