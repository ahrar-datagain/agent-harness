"""The commands of a project that its agents ran most often: where somebody begins who has to name its main ways."""

from __future__ import annotations

import json
import re
import sqlite3
import tomllib
import zlib
from collections import Counter
from contextlib import suppress
from pathlib import Path
from typing import Any, Final

from harness_core import calm_git, files

_SCRIPT: Final = re.compile(r"\.(?:sh|py|m?js|ts|rb|pl)$")
_TARGET: Final = re.compile(r"^([\w-]+)\s*:(?!=)", re.M)
_CALL: Final = re.compile(
    # At the beginning of a command, behind settings and a time limit.
    r"(?:^|[;&|(]\s*|\b(?:then|do)\s+)(?:(?:timeout|nice|nohup|time|exec|env)\s+(?:-\S+\s+|\d+\w?\s+)*|\w+=\S*\s+)*"
    r"(?:(?:uv|poetry|pdm|hatch) run\s+(?:-\S+\s+)*)?"
    r"(?:(?P<by>npm|pnpm|yarn|bun)(?: run)?(?: -\S+)* (?P<script>[\w:.-]+)"
    r"|(?P<make>make|just) (?P<target>[\w-]+)"
    r"|(?P<how>(?:python3?|bash|sh|node|tsx)\s+(?:-\w\s+)*|\./)?(?P<file>[\w./@-]+)(?: (?P<word>[a-z][\w-]*))?)"
)


def _own(root: Path) -> tuple[set[str], set[str], set[str], set[str]]:
    """What can be called here: installed programs, scripts of packages, targets and files."""
    tracked = calm_git.look(root, "ls-files", "-z").decode(errors="replace").split("\0")
    programs, scripts, targets = set[str](), set[str](), set[str]()
    for name in tracked:
        last = name.rpartition("/")[2]
        if name.count("/") > 2 or last not in ("package.json", "pyproject.toml", "Makefile", "justfile"):  # fmt: skip
            continue
        with suppress(OSError, ValueError, AttributeError):
            text = (root / name).read_text()
            if last == "package.json":
                scripts |= {*json.loads(text).get("scripts", {})}
            elif last == "pyproject.toml":
                programs |= {*tomllib.loads(text).get("project", {}).get("scripts", {})}
            else:
                targets |= {*_TARGET.findall(text)}
    return programs, scripts, targets, {one for one in tracked if _SCRIPT.search(one)}


def _called(command: str, own: tuple[set[str], set[str], set[str], set[str]]) -> set[str]:  # fmt: skip
    programs, scripts, targets, tracked = own
    found = set[str]()
    for one in _CALL.finditer(command):
        file = one["file"] or ""
        program = file.rpartition("/")[2]
        if one["script"] in scripts:
            found.add(f"{one['by']} run {one['script']}")
        elif one["target"] in targets:
            found.add(f"{one['make']} {one['target']}")
        elif program in programs:
            found.add(f"{program} {one['word'] or ''}".strip())
        elif file in tracked and (one["how"] or file.endswith(".sh")):
            found.add(file)
    return found


def often(root: Path, state: Path, most: int = 6) -> list[tuple[str, int]]:
    """Each with how many pieces of work it occurs in, out of what the bench has recorded. Nothing if it has recorded nothing here."""
    store = state / "bench" / "bench.sqlite3"
    if not store.is_file():
        return []
    # A worktree has a name of its own, and a project can be a folder of repositories.
    main = Path(calm_git.look(root, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()).parent  # fmt: skip
    own, seen = _own(root), Counter[str]()
    with files.connection(store, 5) as db, suppress(sqlite3.OperationalError):
        for (data,) in db.execute("SELECT data FROM moments WHERE project IN (?, ?)", (main.name, main.parent.name)):  # fmt: skip
            steps: list[list[Any]] = json.loads(zlib.decompress(data))["steps"]
            lines = (line for _, line, *_ in steps if line.startswith("shell: "))
            seen.update({x for one in lines for x in _called(one.partition(" | ")[2], own)})  # fmt: skip
    return [(one, times) for one, times in seen.most_common(most) if times > 1]
