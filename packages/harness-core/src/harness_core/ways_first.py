"""Where somebody begins who has to name the main ways of a project: what its agents ran most often, and which of the ways found in its code
no run goes."""

from __future__ import annotations

import json
import re
import sqlite3
import tomllib
import zlib
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final

from harness_core import calm_git, files

_SCRIPT: Final = re.compile(r"\.(?:sh|py|m?js|ts|rb|pl)$")
_TARGET: Final = re.compile(r"^([\w-]+)\s*:(?!=)", re.M)
# What is called at the beginning of a command, behind settings and a time limit.
_CALL: Final = re.compile(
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


_BY_ITSELF: Final = ("job", "event", "call")
"""Nobody starts these on purpose, so no script can name them."""
_PARAMETER: Final = re.compile(r"\\?\{[^/]*?\}|\\?\[[^/]*?\]|:[^/\\]+")


def _texts(root: Path, command: str) -> str:
    """The command, the scripts that it starts, and what lies beside them and is named there."""
    said = [command]
    for name in re.findall(r"[\w./@-]+\.\w+", command):
        at = root / name
        with suppress(OSError):
            if at.is_file() and at.stat().st_size < 300_000:
                said.append(at.read_text(errors="replace"))
                beside = (one for one in sorted(at.parent.iterdir())[:200] if one != at and one.suffix == at.suffix)  # fmt: skip
                said += [one.read_text(errors="replace") for one in beside if re.search(rf"\b{re.escape(one.stem)}\b", said[1])]  # fmt: skip
    return "\n".join(said)


def _named(step: Mapping[str, Any]) -> re.Pattern[str]:
    """How a script says this door: the address with anything for its parameters, or the word behind the name of the program."""
    label = str(step["label"])
    if step["kind"] == "command":
        program, _, word = label.partition(" ")
        said = rf"\b{re.escape(program)}[\"',\s]+{re.escape(word)}" if word else re.escape(label)  # fmt: skip
        return re.compile(rf"(?:{said}|[\"'`]{re.escape(word or label)})(?![\w-])")
    path = label.rpartition(" ")[2]
    parts = [r"[^\"'`\s/]+" if _PARAMETER.fullmatch(one) else re.escape(one) for one in path.split("/")]  # fmt: skip
    return re.compile(rf"{'/'.join(parts)}(?![\w/-])")


def not_gone(root: Path, named: Iterable[str], found: Sequence[Mapping[str, Any]]) -> list[str]:  # fmt: skip
    """Those of the found ways of which no run (`named`: the commands) goes at least half of the doors."""
    texts = [_texts(root, command) for command in named]
    left: list[str] = []
    for way in found:
        doors = [_named(step) for step in way["steps"] if step["kind"] not in _BY_ITSELF]  # fmt: skip
        if doors and not any(2 * sum(bool(door.search(text)) for door in doors) >= len(doors) for text in texts):  # fmt: skip
            left.append(str(way["name"]))
    return left


def often(root: Path, state: Path, most: int = 6) -> list[tuple[str, int]]:
    """Each with how many pieces of work it occurs in, out of what the bench has recorded. Nothing if it has recorded nothing
    here. A worktree has a name of its own, and a project can be a folder of repositories, so it goes by the main checkout and
    the folder around."""
    store = state / "bench" / "bench.sqlite3"
    if not store.is_file():
        return []
    main = Path(calm_git.look(root, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()).parent  # fmt: skip
    own, seen = _own(root), Counter[str]()
    with files.connection(store, 5) as db, suppress(sqlite3.OperationalError):
        for (data,) in db.execute("SELECT data FROM moments WHERE project IN (?, ?)", (main.name, main.parent.name)):  # fmt: skip
            steps: list[list[Any]] = json.loads(zlib.decompress(data))["steps"]
            lines = (line for _, line, *_ in steps if line.startswith("shell: "))
            seen.update({x for one in lines for x in _called(one.partition(" | ")[2], own)})  # fmt: skip
    return [(one, times) for one, times in seen.most_common(most) if times > 1]
