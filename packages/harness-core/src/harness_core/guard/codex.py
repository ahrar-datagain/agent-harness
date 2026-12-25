"""Ask Codex which registrations it will run. Never edit its trust store, and never judge what stands there."""

import json
import os
import selectors
import shutil
import signal
import subprocess
import tempfile
import time
import tomllib
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

from harness_core import files
from harness_core.processes import finish_group

from .launcher import MARKER, command
from .settings import Change

_PROXIES = tuple(
    name
    for way in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")
    for name in (way, way.lower())
)


def listing(home: Path, *, timeout: float = 15) -> dict[str, Any]:
    return listings(home, [Path.cwd()], timeout=timeout)[0]


def listings(
    home: Path,
    roots: list[Path],
    *,
    timeout: float = 15,
    alone: bool = False,
) -> list[dict[str, Any]]:
    """One native query across all requested workspaces, including nested repositories. `alone` it knows nothing but `home`:
    not the folder of whoever asks, no other home, and no way out of this machine."""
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
                **(dict.fromkeys(_PROXIES, "http://127.0.0.1:9") if alone else {}),
                **(
                    {"HOME": str(home), "NO_PROXY": "", "no_proxy": ""} if alone else {}
                ),
            },
            cwd=home if alone else None,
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
                    reply: object = json.loads(line)
                    if not isinstance(reply, dict):
                        raise ValueError
                    said = cast(dict[str, Any], reply)
                    if said.get("id") == message["id"]:
                        if not isinstance(said.get("result"), dict):
                            raise ValueError
                        return said["result"]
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


def of_a_copy(home: Path, state: Path, *, timeout: float = 15) -> dict[str, Any]:
    """What Codex says of the hooks of the user, asked in a folder of our own that is gone afterwards.

    Started in its real home Codex opens its databases there, reads the sign-in and looks for news on the network, only to
    list hooks. Here it finds a copy of `hooks.json` and what a person has decided about its entries, and nothing else. A
    hash depends on the entry and not on its folder, so the answer is the same. The keys are those of the copy."""
    file, conf = home / "hooks.json", home / "config.toml"
    text = conf.read_text("utf-8") if os.path.lexists(conf) else ""
    known = _table(tomllib.loads(text))
    decided = _table(_table(known.get("hooks", {})).get("state", {}))
    lines = ["[features]"]
    for name, value in _table(known.get("features", {})).items():
        if "hooks" in name and isinstance(value, bool):
            lines.append(f"{_toml(name)} = {_toml(value)}")
    # Nothing here needs what is loaded for these, and it would come from the network.
    lines += ["plugins = false", "apps = false"]
    files.ensure_private_dir(state, base=state.parent)
    for old in state.iterdir():
        # One that was ended from outside has left it. Another one that is just done takes its own away.
        with suppress(FileNotFoundError):
            if time.time() - old.lstat().st_mtime > 3600:
                shutil.rmtree(old, ignore_errors=True)
    # What Codex still writes at its end does not make its answer wrong.
    with tempfile.TemporaryDirectory(prefix="codex-", dir=state, ignore_cleanup_errors=True) as folder:  # fmt: skip
        # Codex names its entries by the folder without links.
        alone = Path(folder).resolve()
        (alone / "hooks.json").write_bytes(file.read_bytes())
        for key, row in decided.items():
            at, _, entry = key.partition("hooks.json:")
            if at and Path(at).resolve() == home.resolve():
                place = f"{alone / 'hooks.json'}:{entry}"
                lines.append(f"[hooks.state.{_toml(place)}]")
                for name, value in _table(row).items():
                    if not isinstance(value, str | int):
                        raise ValueError
                    lines.append(f"{_toml(name)} = {_toml(value)}")
        (alone / "config.toml").write_text("\n".join([*lines, ""]), "utf-8")
        return listings(alone, [alone], timeout=timeout, alone=True)[0]


def _toml(value: str | int) -> str:
    """As in JSON, only that TOML knows no pairs of escapes for one sign, and wants one for DEL."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _table(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError
    return cast(dict[str, Any], value)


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
