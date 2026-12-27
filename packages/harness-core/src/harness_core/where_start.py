"""What a program consists of, in so few words that everybody has them who begins to work there: its parts, the ways through it, where each one
begins, what is run there most, and how to ask for more.

It is made before somebody asks (`keep`), by a process that takes only what is idle, once for each commit, and lies there finished. So a
hook reads one small file (`said`). Nobody waits for it: whoever comes before there is one gets it with their next message."""

import hashlib
import json
import os
import re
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
from harness_core.needs import ONE_PROJECT

type Row = dict[str, Any]

FORM: Final = 6
"""It goes up with every change of the text. Then each one is written anew."""
MOST: Final = 900
"""So many tokens it has at most, however large the program is, by a careful count (`tokens`)."""
LIMIT_S: Final = 1800
LOOKS_S: Final = 60
"""So long nobody looks again whether there is a new commit."""
WAITS_S: Final = 86_400
"""So long somebody is noted who began before there was one."""
ASKS_S: Final = 300
"""So long the first picture of a program waits for its ways. After that somebody has stopped the process that looked for them."""
SHARE: Final = 100
"""It is made anew only when it is this many times as old as it took to make. So a program with 20,000 files, for which it takes a minute
or two, doesn't cost a machine more than a hundredth of one processor, however often somebody commits there."""
LEAST: Final = 0.2
"""If less than this part of a program is in languages that are read here, a picture of it would lead somebody astray. Of more it says what it
lacks."""
_OFTEN: Final = 5
_WAYS: Final = "What people do here from beginning to end, and where that begins. `harness where --ways` says {}."
_SUBJECTS: Final = 110
"""So many letters the subjects of a wide part have in any case: it's in them that somebody finds what they look for."""
_WAYS_SHOWN: Final = (8, 5, 3)
"""So many of them, if there is no room for all with a sentence for each part."""
_PIECE: Final = re.compile(
    r"(?P<hump>(?<=[a-z\d])[A-Z][a-z]*)|[A-Z]?[a-z]+|[A-Z]+|\d|(?P<wide>[^\W\d_\x00-\x7f])|(?P<sign>[^\w\s]|_)"
)
_ANY: Final = frozenset("src source lib app".split())
BEGINS: Final = "What this program consists of, and the files that each part hangs on."
_ASK: Final = (
    'Before you search by hand, ask: `harness where "what you want to change or find"` names the places in seconds, and'
    " `harness where --show FILE:NAME` shows one with everything that uses it."
)


def _store(git: Sequence[Path]) -> Path:
    return where_picture.store(paths.resolve(), git).with_suffix(".start.json")


def _kept(at: Path) -> Row:
    said = files.read_state(at, default={})
    return said if isinstance(said, dict) and said.get("form") == FORM else {}


def said(folder: Path) -> str | None:
    """For a hook: the text for whoever works in this folder. Empty if it is no program that is read here, and None as long as it isn't made."""
    around = own_changes.checkouts(folder)
    if not 0 < len(around) <= ONE_PROJECT:
        return ""
    kept = _kept(_store([git for _, git in around]))
    # The first one of a program without its ways, while these are looked for: whoever waits for them has all of it in one.
    if not kept or kept.get("asks") and 0 <= time.time() - kept["made"] < ASKS_S:
        return None
    return str(kept["text"])


def _waits(who: str) -> Path:
    name = hashlib.sha256(who.encode()).hexdigest()[:24]
    return paths.resolve().state / "where" / "waits" / name


def begins(folder: Path, who: str) -> str:
    """At a start and at a turn. Whoever comes before there is one is noted, and has it with one of the next steps (`later`)."""
    text = said(folder)
    if text is None and who:
        mark = _waits(who)
        files.ensure_private_dir(mark.parent, base=paths.resolve().state)
        mark.touch(0o600)
    return text or ""


def later(folder: Path, who: str) -> str:
    """At a step: one question to the disk, and more only for whoever waits."""
    mark = _waits(who)
    if not who or not mark.exists() or (text := said(folder)) is None:
        return ""
    # harness: allow-private-unlink A mark in our own private state, for the one step that reads it.
    mark.unlink(missing_ok=True)
    return text


def look(folder: Path) -> None:
    """After a hook has answered: have it made if there is none, or if there is a new commit and it is old enough."""
    around = own_changes.checkouts(folder)
    if not 0 < len(around) <= ONE_PROJECT:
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
    """Whether there is a new commit. Its map is always made, and from it the text, as soon as that is old enough (`_is_old`)."""
    kept = _kept(at)
    # harness: allow-loop-io the few repositories of one project
    commits = [where.tip(repo) for repo, _ in around]
    return not kept or kept["mapped"] != commits or _is_old(kept, commits)


def _is_old(kept: Row, commits: Sequence[str]) -> bool:
    """Whether the text says how it was at an earlier commit or lacks the ways, and may be made anew."""
    return not kept or (kept["of"] != commits or kept["ways"] is None) and not 0 <= time.time() - kept["made"] < SHARE * kept["took"]  # fmt: skip


def everywhere() -> None:
    """Once an hour, for all projects of this machine that T3 knows. So a program has its picture before anybody begins there, and
    whoever begins after a fetch has the new one."""
    os.nice(19)
    for mark in _waits("").parent.glob("*"):
        with suppress(OSError):
            if time.time() - mark.stat().st_mtime > WAITS_S:
                mark.unlink()
    folders = [Path(folder) for _, folder in threads.for_work()[0]]
    for folder in folders:
        with suppress(*_BROKEN):
            around = own_changes.checkouts(folder)
            if 0 < len(around) <= ONE_PROJECT and _is_due(_store([git for _, git in around]), around):  # fmt: skip
                keep(str(folder))


_BROKEN: Final = (HarnessError, OSError, sqlite3.Error, ValueError, LookupError, RecursionError, MemoryError)  # fmt: skip


def keep(folder: str) -> None:
    """Make the map of the main line as it stands now, its parts, the ways through it and then this text. In a process of its own, one for
    each program."""
    signal.alarm(LIMIT_S)
    around = own_changes.checkouts(Path(folder))
    at = _store([git for _, git in around])
    config = paths.resolve()
    files.ensure_private_dir(at.parent, base=config.state)
    try:
        with files.exclusive_lock(at.with_suffix(".lock"), timeout_s=0):
            began, kept = time.time(), _kept(at)
            # harness: allow-loop-io the few repositories of one project
            commits = [where.tip(repo) for repo, _ in around]
            old, new = _is_old(kept, commits), {"form": FORM, "of": commits, "mapped": commits}  # fmt: skip

            def write(row: Row) -> None:
                files.atomic_write(at, json.dumps(row, ensure_ascii=False).encode())

            try:
                all_ = where.readable(around, LEAST, line=True)
                with where.of_the_line(Path(folder), LIMIT_S, idle=True):
                    pass
                often = [one for repo, _ in around for one in ways_first.often(repo, config.state)] if old else []  # fmt: skip
                parts = where_picture.kept(Path(folder), LIMIT_S) if old else {}

                def made(ways: Sequence[Row] | None) -> Row:
                    return {**new, "made": time.time(), "took": took, "why_not": "", "ways": None if ways is None else len(ways), "text": _text(parts, often, where.not_read(all_), ways or ())}  # fmt: skip

                took = time.time() - began
                if not kept:
                    write({**made(None), "asks": True})
                # Until they are there everybody has the text of before. One with the ways of another commit would name what is gone.
                ways = _ways(Path(folder), commits)
                if ways is None:
                    # harness: allow-loop-io the few repositories of one project
                    if [where.tip(repo) for repo, _ in around] != commits:
                        # The line has moved on meanwhile. The next look makes all of it of the commit that is there then.
                        if not kept:
                            # harness: allow-private-unlink The unfinished one that this process has just written.
                            at.unlink()
                        return
                    took = time.time() - began
                write(made(ways) if old else {**kept, "mapped": commits})
            except where.NoAnswer as exc:
                # That is so as long as the commit is. Any other reason can be gone the next time.
                if exc.code != "where_no_code":
                    raise
                text = ""
                if exc.others:
                    text = f"There is no map of this program, because hardly any of it is in Python, TypeScript or JavaScript.{exc.others} Search it with `git grep`."  # fmt: skip
                write({**new, "made": time.time(), "took": time.time() - began, "why_not": exc.why, "ways": 0, "text": text})  # fmt: skip
    except HarnessError as exc:
        # Another one is at it.
        if exc.code != "state_lock_busy":
            raise
    finally:
        signal.alarm(0)


def _ways(root: Path, commits: Sequence[str]) -> list[Row] | None:
    """The ways through the program at these commits. None if they can't be had now: then the text goes out without them, and is made again."""
    with suppress(*_BROKEN):
        kept = ways_found.keep(root, LIMIT_S)
        if sorted(kept["commits"].values()) == sorted(commits):
            return ways_found.whole(kept)
    return None


# ---- The text -----------------------------------------------------------------------------------------------------------


def _text(kept: Mapping[str, Any], often: Sequence[tuple[str, int]], left: str, ways: Sequence[Mapping[str, Any]]) -> str:  # fmt: skip
    """As much as fits. First the second file of each part goes, then the end of its sentence, then the ways that say least, the rest of the
    sentences, and at last what would be the smallest parts."""
    parts: list[where_picture.Part] = sorted(kept["parts"], key=lambda part: -part["lines"])  # fmt: skip
    if not parts:
        return ""
    some = sorted(often, key=lambda one: -one[1])[:_OFTEN]
    end = [f"This is not the whole program.{left}"] if left else []
    end += [f"Run here most often: {', '.join(f'`{screen.name(one)}`' for one, _ in some)}."] if some else []  # fmt: skip
    many = [n for n in (len(ways), *_WAYS_SHOWN) if n <= len(ways)] or [0]
    sizes = [(many[0], 2, 200)]
    sizes += [(n, 1, letters) for n in many[:-1] or many for letters in range(200, 40, -10)]  # fmt: skip
    sizes += [(n, 1, letters) for n in many[-2:] for letters in (40, 30, 0)]
    for n, files_, letters in sizes:
        text = "\n".join(
            [*_rows(parts, files_, letters, ways[:n], len(ways)), *end, _ASK]
        )
        if tokens(text) <= MOST:
            return text
    more = "The smaller parts: `harness where --parts`."
    for n in range(len(parts) - 1, 0, -1):
        text = "\n".join(
            [*_rows(parts[:n], 1, 0, ways[: many[-1]], len(ways)), more, *end, _ASK]
        )
        if tokens(text) <= MOST:
            return text
    # A name as long as a page, for example.
    return "\n".join([BEGINS, more, _ASK])


def tokens(text: str) -> int:
    """How many tokens a provider makes of it at most. On ten texts, seven of real programs and three with awkward names of files, this was one to
    a fifth more than what Claude counted. By letters alone one with numbers in its names had twice as many as it should."""
    found = 0.0
    for one in _PIECE.finditer(text):
        # A letter of another alphabet is one or two.
        found += (
            1.6
            if one["wide"]
            else 1.1
            if one["sign"]
            else -(-len(one[0]) // 3) + bool(one["hump"])
        )
    return round(found)


def _rows(parts: Sequence[where_picture.Part], many: int, letters: int, ways: Sequence[Mapping[str, Any]], all_ways: int) -> list[str]:  # fmt: skip
    shown = [part["main_files"][:many] for part in parts]
    doors = [str(way["steps"][0]["at"]) for way in ways]
    short = _short([*(file for some in shown for file in some), *(door.partition(":")[0] for door in doors)])  # fmt: skip
    lies = ", ".join(f"{name}/ lies in {folder}" for folder, name in short.items())
    rows = [BEGINS + (f" {screen.name(lies)}." if lies else "")]
    for part, some in zip(parts, shown, strict=True):
        # Of a wide part the subjects in it say more than its sentence.
        within = ", ".join(where_picture.subjects(part))
        does = screen.line(within or part["does"], 200)
        if len(does) > (most := max(_SUBJECTS, letters) if within else letters):
            does = f"{does[:most].rpartition(' ')[0].rstrip(',')} …" if most else ""
        named = ", ".join(screen.name(_cut(file, short)) for file in some)
        rows.append(f"- {screen.line(part['name'], 60)}: {f'{does} ' if does else ''}{named}")  # fmt: skip
    rows += [_WAYS.format("each step" if len(ways) == all_ways else f"all {all_ways}, step by step")] if ways else []  # fmt: skip
    rows += [f"- {screen.line(way['name'], 80)}: {screen.name(_cut(door, short))}" for way, door in zip(ways, doors, strict=True)]  # fmt: skip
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
