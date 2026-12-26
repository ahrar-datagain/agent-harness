"""Programs that a run asks for by name, such as `node-22`, and where this machine has them.

`[tools]` in host.toml says it, in one line each: `node-22 = "/opt/node-22/bin/node"`. Nothing is searched or fetched.
"""

import re
import shutil
import socket
import subprocess
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast

from harness_core import host, paths
from harness_core.errors import HarnessError

# A program and the first number of its version. The program is also the name of the file.
NAME: Final = re.compile(r"([a-z][a-z0-9_+-]{0,30})-(\d{1,4})")
VERSION: Final = re.compile(r"\d+(\.\d+)+[\w.+-]*", re.ASCII)


@dataclass(frozen=True)
class Tool:
    path: Path
    version: str


def fits(name: str, version: str) -> bool:
    """Whether a program of this version is what `name` asks for."""
    named = NAME.fullmatch(name)
    if not named or not VERSION.fullmatch(version):
        return False
    return version.partition(".")[0] == named[2]


def find(config: paths.HarnessPaths, name: str) -> Tool:
    """Where this machine has it, and its whole version. Otherwise the error says what is missing."""
    table = host.settings(config).get("tools", {})
    if not isinstance(table, dict):
        raise _missing("tool_settings_invalid", name)
    place = cast(dict[str, object], table).get(name)
    if not isinstance(place, str):
        raise _missing("tool_unknown", name)
    program = name.rpartition("-")[0]
    path = host.place(config, place)
    if not path.is_absolute() or path.name != program or not shutil.which(path):
        raise _missing("tool_missing", name)
    version = version_of(path)
    if not fits(name, version):
        raise _missing("tool_wrong_version", name, version=version or "none")
    return Tool(path, version)


def first(tools: Sequence[Tool], usual: str) -> str:
    """A search path that has the folders of these before the usual ones.

    So what belongs to a program is found as well, as `npm` beside `node`. One folder must not hide another tool.
    """
    found = ":".join([*(str(tool.path.parent) for tool in tools), usual])
    for tool in tools:
        if shutil.which(tool.path.name, path=found) != str(tool.path):
            raise _missing("tool_hidden", tool.path.name)
    return found


def why(error: HarnessError) -> str:
    """What is missing, and on which machine, for a person who can put it there. Empty if it is about something else."""
    said = error.detail
    what = {
        "tool_settings_invalid": "[tools] in host.toml is no table",
        "tool_unknown": "[tools] in host.toml has no line {tool}",
        "tool_missing": "the line {tool} in [tools] of host.toml does not lead to such a program",
        "tool_wrong_version": "the program of {tool} in [tools] of host.toml says that it is version {version}",
        "tool_hidden": "the folder of another tool has a {tool} too",
    }.get(error.code)
    return f"on {socket.gethostname()}: {what.format(**said)}" if what else ""


def _missing(code: str, tool: str, **more: str) -> HarnessError:
    return HarnessError(code, detail={"tool": tool, **more})


def version_of(path: Path) -> str:
    """Read like the versions in `runtimes` of a report (`_verify_plugins/harness_results.py`), so both can be compared."""
    with suppress(OSError, subprocess.SubprocessError):
        done = subprocess.run(
            [path, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=True,
        )
        if said := VERSION.search(done.stdout.decode(errors="replace")):
            return said[0]
    return ""
