"""What a program consists of, in so few words that everybody has them who begins to work there: its parts, where each one begins, what is
run there most, and how to ask for more.

It is made before somebody asks (`keep`), by a process that takes only what is idle, once for each commit, and lies there finished. So a
hook reads one small file (`said`). Nobody waits for it: whoever comes before there is one gets it with their next message."""

import json
import os
import signal
import sqlite3
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final

from harness_core import (
    files,
    migration_view,
    needs,
    own_changes,
    paths,
    screen,
    threads,
    ways_first,
    ways_found,
    where,
    where_picture,
)
from harness_core.errors import HarnessError

type Row = dict[str, Any]

FORM: Final = 2
"""It goes up with every change of the text. Then each one is written anew."""
MOST: Final = 2_450
"""So many letters it has at most. Of such text two models count 2.75 to 3.05 letters to a token, so that is less than 900."""
LIMIT_S: Final = 1800
LOOKS_S: Final = 60
"""So long nobody looks again whether there is a new commit."""
SHARE: Final = 100
"""It is made anew only when it is this many times as old as it took to make. So a program with 20,000 files, for which it takes a minute
or two, doesn't cost a machine more than a hundredth of one processor, however often somebody commits there."""
LEAST: Final = 0.2
"""If less than this part of a program is in languages that are read here, a picture of it would lead somebody astray. Of more it says what it
lacks."""
_OFTEN: Final = 5
_ANY: Final = frozenset("src source lib app".split())
_ABOVE: Final = (
    "What this program consists of, and the files that each part hangs on.{}"
)
_ASK: Final = (
    'Before you search by hand, ask: `harness where "what you want to change or find"` names the places in seconds, and'
    " `harness where --show FILE:NAME` shows one with everything that uses it. What people do here from beginning to end: `harness where --ways`."
)


def _store(git: Sequence[Path]) -> Path:
    return where_picture.store(paths.resolve(), git).with_suffix(".start.json")


def _kept(at: Path) -> Row:
    said = files.read_state(at, default={})
    return said if isinstance(said, dict) and said.get("form") == FORM else {}


def said(folder: Path) -> str:
    """For a hook: the text for whoever works in this folder. Empty if there is none yet, or no program that is read here."""
    around = own_changes.checkouts(folder)
    if not 0 < len(around) <= needs.ONE_PROJECT:
        return ""
    return str(_kept(_store([git for _, git in around])).get("text", ""))


def look(folder: Path) -> None:
    """After a hook has answered: have it made if there is none, or if there is a new commit and it is old enough."""
    around = own_changes.checkouts(folder)
    if not 0 < len(around) <= needs.ONE_PROJECT:
        return
    at = _store([git for _, git in around])
    mark = at.with_suffix(".looked")
    with suppress(FileNotFoundError):
        if 0 <= time.time() - mark.stat().st_mtime < LOOKS_S:
            return
    files.ensure_private_dir(at.parent, base=paths.resolve().state)
    mark.touch(0o600)
    if _is_due(at, around):
        migration_view.away("from harness_core.where_start import keep; keep(*sys.argv[2:])", str(folder), idle=True)  # fmt: skip


def _is_due(at: Path, around: Sequence[tuple[Path, Path]]) -> bool:
    kept = _kept(at)
    if not kept:
        return True
    if 0 <= time.time() - kept["made"] < SHARE * kept["took"]:
        return False
    # harness: allow-loop-io the few repositories of one project
    return kept["commits"] != [where.tip(repo) for repo, _ in around]


def everywhere() -> None:
    """Once an hour, for all projects of this machine that T3 knows. So a program has its picture before anybody begins there, and
    whoever begins after a fetch has the new one."""
    os.nice(19)
    folders = [Path(folder) for _, folder in threads.for_work()[0]]
    for folder in folders:
        with suppress(*_BROKEN):
            around = own_changes.checkouts(folder)
            if 0 < len(around) <= needs.ONE_PROJECT and _is_due(_store([git for _, git in around]), around):  # fmt: skip
                keep(str(folder))


_BROKEN: Final = (HarnessError, OSError, sqlite3.Error, ValueError, LookupError, RecursionError, MemoryError)  # fmt: skip


def keep(folder: str) -> None:
    """Make the map of the main line as it stands now, its parts, this text and then the ways through it. In a process of its own, one for
    each program."""
    signal.alarm(LIMIT_S)
    around = own_changes.checkouts(Path(folder))
    at = _store([git for _, git in around])
    config = paths.resolve()
    files.ensure_private_dir(at.parent, base=config.state)
    try:
        with files.exclusive_lock(at.with_suffix(".lock"), timeout_s=0):
            began = time.time()
            commits, text, why = list[str](), "", ""
            try:
                # harness: allow-loop-io the few repositories of one project
                commits = [where.tip(repo) for repo, _ in around]
                left = where.not_read(where.readable(around, LEAST))
                often = [one for repo, _ in around for one in ways_first.often(repo, config.state)]  # fmt: skip
                text = _text(where_picture.kept(Path(folder), LIMIT_S), often, left)
            except where.NoAnswer as exc:
                why = exc.why
            row = {"form": FORM, "commits": commits, "made": time.time(), "took": time.time() - began, "text": text, "why_not": why}  # fmt: skip
            files.atomic_write(at, json.dumps(row, ensure_ascii=False).encode())
            if not why:
                # The text is there for everybody before the ways are asked for, and stays if they can't be had.
                with suppress(*_BROKEN):
                    ways_found.keep(Path(folder), LIMIT_S)
    except HarnessError as exc:
        # Another one is at it.
        if exc.code != "state_lock_busy":
            raise
    finally:
        signal.alarm(0)


# ---- The text -----------------------------------------------------------------------------------------------------------


def _text(kept: Mapping[str, Any], often: Sequence[tuple[str, int]], left: str = "") -> str:  # fmt: skip
    """As much as fits: first the second file of each part goes, then the end of its sentence, and at last what would be the smallest parts."""
    parts: list[where_picture.Part] = sorted(kept["parts"], key=lambda part: -part["lines"])  # fmt: skip
    if not parts:
        return ""
    end = [_ASK]
    if often:
        some = sorted(often, key=lambda one: -one[1])[:_OFTEN]
        end = [f"Run here most often: {', '.join(f'`{screen.name(one)}`' for one, _ in some)}.", _ASK]  # fmt: skip
    if left:
        end = [f"This is not the whole program.{left}", *end]
    text = ""
    for many, letters in (
        (2, 200),
        *((1, letters) for letters in range(200, 20, -10)),
        (1, 0),
    ):
        text = "\n".join(_rows(parts, many, letters) + end)
        if len(text) <= MOST:
            return text
    while len(text) > MOST and len(parts) > 1:
        parts = parts[:-1]
        more = "The smaller parts: harness where --parts"
        text = "\n".join([*_rows(parts, 1, 0), more, *end])
    return text


def _rows(parts: Sequence[where_picture.Part], many: int, letters: int) -> list[str]:
    shown = [part["main_files"][:many] for part in parts]
    short = _short([file for some in shown for file in some])
    lies = ", ".join(f"{name}/ lies in {folder}" for folder, name in short.items())
    rows = [_ABOVE.format(f" {screen.name(lies)}." if lies else "")]
    for part, some in zip(parts, shown, strict=True):
        does = screen.line(part["does"], 200) if letters else ""
        if len(does) > letters:
            does = (
                f"{does[:letters].rpartition(' ')[0].rstrip(',')} …" if letters else ""
            )
        named = ", ".join(screen.name(_cut(file, short)) for file in some)
        rows.append(f"- {screen.line(part['name'], 60)}: {f'{does} ' if does else ''}{named}")  # fmt: skip
    return rows


def _short(named: Sequence[str]) -> dict[str, str]:
    """Up to two folders in which many of these files lie, so that their long beginning is said once: `core/src/ lies in packages/`."""
    found: dict[str, str] = {}
    left = [*named]
    tops = {file.partition("/")[0] for file in named}
    for _ in range(2):
        saves: dict[tuple[str, str], int] = {}
        for file in left:
            steps = file.split("/")[:-1]
            for n in range(1, len(steps)):
                # Every second folder is called `src`, so that alone would say nothing.
                name = (
                    steps[n] if steps[n] not in _ANY else "/".join(steps[n - 1 : n + 1])
                )
                folder = "/".join(steps[: n + 1]).removesuffix(name)
                if folder:
                    key = folder, name
                    saves[key] = saves.get(key, -len(folder) - len(name) - 14) + len(
                        folder
                    )
        good = {key: much for key, much in saves.items() if much > 0 and key[1].partition("/")[0] not in tops}  # fmt: skip
        if not good:
            break
        folder, name = max(good, key=lambda key: (good[key], key))
        found[folder] = name
        tops.add(name.partition("/")[0])
        left = [file for file in left if not file.startswith(f"{folder}{name}/")]
    return found


def _cut(file: str, short: Mapping[str, str]) -> str:
    for folder, name in short.items():
        if file.startswith(f"{folder}{name}/"):
            return file[len(folder) :]
    return file
