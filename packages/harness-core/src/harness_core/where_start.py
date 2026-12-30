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
    where_shared,
)
from harness_core.errors import HarnessError
from harness_core.needs import ONE_PROJECT

type Row = dict[str, Any]

FORM: Final = 7
MOST: Final = 900
LIMIT_S: Final = 1800
LOOKS_S: Final = 60
WAITS_S: Final = 86_400
ASKS_S: Final = 300
SHARE: Final = 100
LEAST: Final = 0.2
_OFTEN: Final = 5
_WAYS: Final = "What people do here from beginning to end, and where that begins. `harness where --ways` says {}."
_SUBJECTS: Final = 110
_WAYS_SHOWN: Final = (8, 5, 3)
_PIECE: Final = re.compile(r"(?P<hump>(?<=[a-z\d])[A-Z][a-z]*)|[A-Z]?[a-z]+|[A-Z]+|\d|(?P<wide>[^\W\d_\x00-\x7f])|(?P<sign>[^\w\s]|_)")
_ANY: Final = frozenset("src source lib app".split())
BEGINS: Final = "What this program consists of, and the files that each part hangs on."
_ASK: Final = (
    'Before you search by hand, ask: `harness where "what you want to change or find"` names the places in seconds, and'
    " `harness where --show FILE:NAME` shows one with everything that uses it."
)


def _store(git: Sequence[Path]) -> Path:
    return where_picture.store(paths.resolve(), git).with_suffix(".common.start.json")


def _kept(at: Path) -> Row:
    said = files.read_state(at, default={})
    return said if isinstance(said, dict) and said.get("form") == FORM else {}


def said(folder: Path) -> str | None:
    around = own_changes.checkouts(folder)
    if not 0 < len(around) <= ONE_PROJECT:
        return ""
    kept = _kept(_store([git for _, git in around]))
    if not kept or kept.get("asks") and 0 <= time.time() - kept["made"] < ASKS_S:
        return None
    return str(kept["text"])


def _waits(who: str) -> Path:
    name = hashlib.sha256(who.encode()).hexdigest()[:24]
    return paths.resolve().state / "where" / "waits" / name


def begins(folder: Path, who: str) -> str:
    text = said(folder)
    if text is None and who:
        mark = _waits(who)
        files.ensure_private_dir(mark.parent, base=paths.resolve().state)
        mark.touch(0o600)
    return text or ""


def later(folder: Path, who: str) -> str:
    mark = _waits(who)
    if not who or not mark.exists() or (text := said(folder)) is None:
        return ""
    mark.unlink(missing_ok=True)
    return text


def look(folder: Path) -> None:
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
        migration_view.away("from harness_core.where_start import keep; keep(*sys.argv[2:])", str(folder), idle=True)


def _is_due(at: Path, around: Sequence[tuple[Path, Path]]) -> bool:
    kept = _kept(at)
    commits = list(where.lines(around).values())
    return not kept or kept["mapped"] != commits or _is_old(kept, commits) or time.time() - kept.get("sentences", kept["made"]) >= 3600


def _is_old(kept: Row, commits: Sequence[str]) -> bool:
    if not kept:
        return True
    wait = SHARE * kept["took"]
    if kept["of"] == commits and kept["ways"] is not None:
        if not kept.get("retry"):
            return False
        wait = max(wait, kept["retry"])
    return not 0 <= time.time() - kept["made"] < wait


def everywhere() -> None:
    os.nice(19)
    for mark in _waits("").parent.glob("*"):
        with suppress(OSError):
            if time.time() - mark.stat().st_mtime > WAITS_S:
                mark.unlink()
    folders = [Path(folder) for _, folder in threads.for_work()[0]]
    for folder in folders:
        with suppress(*_BROKEN):
            around = own_changes.checkouts(folder)
            if 0 < len(around) <= ONE_PROJECT and _is_due(_store([git for _, git in around]), around):
                keep(str(folder))


_BROKEN: Final = (HarnessError, OSError, sqlite3.Error, ValueError, LookupError, RecursionError, MemoryError)


def keep(folder: str) -> None:
    signal.alarm(LIMIT_S)
    around = own_changes.checkouts(Path(folder))
    at = _store([git for _, git in around])
    config = paths.resolve()
    files.ensure_private_dir(at.parent, base=config.state)
    try:
        with files.exclusive_lock(at.with_suffix(".lock"), timeout_s=0):
            began, kept = time.time(), _kept(at)
            ends = where.lines(around)
            commits = list(ends.values())
            pinned = [(repo, git, ends[repo]) for repo, git in around if repo in ends]
            old, new = _is_old(kept, commits), {"form": FORM, "of": commits, "mapped": commits}

            def write(row: Row) -> None:
                files.atomic_write(at, json.dumps(row, ensure_ascii=False).encode())

            try:
                if not pinned:
                    raise where.NoAnswer("where_no_code", others="")
                root = Path(folder)
                with where.of_the_line(root, LIMIT_S, idle=True, pinned=pinned, share=LEAST) as maps:
                    all_ = [one.of for one in maps]
                here = where_shared.pinned(around, ends, all_)
                parts = where_picture.picture(root, here, LIMIT_S, idle=True)
                often = [one for repo, _ in around for one in ways_first.often(repo, config.state)] if old else []

                def made(ways: Sequence[Row] | None) -> Row:
                    return {
                        **new,
                        "made": time.time(),
                        "took": time.time() - began,
                        "why_not": "",
                        "ways": None if ways is None else len(ways),
                        "text": _text(parts, often, where.not_read(all_), ways or ()),
                    }

                if not kept:
                    write({**made(None), "asks": True})
                ways, retry = _ways(root, here, parts)
                migration_view.away(
                    "from harness_core.where_says import fill; fill(sys.argv[2])",
                    folder,
                    idle=True,
                )
                new["sentences"] = int(time.time())
                if old:
                    write(
                        {
                            **made(ways),
                            "retry": max(retry, where_shared.retry_after(parts)),
                        }
                    )
                else:
                    write({**kept, "mapped": commits, "sentences": new["sentences"]})
            except where.NoAnswer as exc:
                if exc.code != "where_no_code":
                    raise
                text = ""
                if exc.others:
                    text = f"There is no map of this program, because hardly any of it is in Python, TypeScript or JavaScript.{exc.others} Search it with `git grep`."
                write({**new, "made": time.time(), "took": time.time() - began, "why_not": exc.why, "ways": 0, "text": text})
    except HarnessError as exc:
        if exc.code != "state_lock_busy":
            raise
    finally:
        signal.alarm(0)


def _ways(root: Path, here: where_shared.Program, parts: Row) -> tuple[list[Row] | None, int]:
    with suppress(*_BROKEN):
        kept = ways_found.keep(root, LIMIT_S, pinned=(here, parts))
        if kept["commits"] == parts["commits"]:
            return ways_found.whole(kept), where_shared.retry_after(kept)
    return None, 0


def _text(kept: Mapping[str, Any], often: Sequence[tuple[str, int]], left: str, ways: Sequence[Mapping[str, Any]]) -> str:
    parts: list[where_picture.Part] = sorted(kept["parts"], key=lambda part: -part["lines"])
    if not parts:
        return ""
    some = sorted(often, key=lambda one: -one[1])[:_OFTEN]
    end = [f"This is not the whole program.{left}"] if left else []
    end += [f"Run here most often: {', '.join(f'`{screen.name(one)}`' for one, _ in some)}."] if some else []
    many = [n for n in (len(ways), *_WAYS_SHOWN) if n <= len(ways)] or [0]
    sizes = [(many[0], 2, 200)]
    sizes += [(n, 1, letters) for n in many[:-1] or many for letters in range(200, 40, -10)]
    sizes += [(n, 1, letters) for n in many[-2:] for letters in (40, 30, 0)]
    for n, files_, letters in sizes:
        text = "\n".join([*_rows(parts, files_, letters, ways[:n], len(ways)), *end, _ASK])
        if tokens(text) <= MOST:
            return text
    more = "The smaller parts: `harness where --parts`."
    for n in range(len(parts) - 1, 0, -1):
        text = "\n".join([*_rows(parts[:n], 1, 0, ways[: many[-1]], len(ways)), more, *end, _ASK])
        if tokens(text) <= MOST:
            return text
    return "\n".join([BEGINS, more, _ASK])


def tokens(text: str) -> int:
    found = 0.0
    for one in _PIECE.finditer(text):
        found += 1.6 if one["wide"] else 1.1 if one["sign"] else -(-len(one[0]) // 3) + bool(one["hump"])
    return round(found)


def _rows(parts: Sequence[where_picture.Part], many: int, letters: int, ways: Sequence[Mapping[str, Any]], all_ways: int) -> list[str]:
    shown = [part["main_files"][:many] for part in parts]
    doors = [str(way["steps"][0]["at"]) for way in ways]
    short = _short([*(file for some in shown for file in some), *(door.partition(":")[0] for door in doors)])
    lies = ", ".join(f"{name}/ lies in {folder}" for folder, name in short.items())
    rows = [BEGINS + (f" {screen.name(lies)}." if lies else "")]
    for part, some in zip(parts, shown, strict=True):
        within = ", ".join(where_picture.subjects(part))
        does = screen.line(within or part["does"], 200)
        if len(does) > (most := max(_SUBJECTS, letters) if within else letters):
            does = f"{does[:most].rpartition(' ')[0].rstrip(',')} …" if most else ""
        named = ", ".join(screen.name(_cut(file, short)) for file in some)
        rows.append(f"- {screen.line(part['name'], 60)}: {f'{does} ' if does else ''}{named}")
    rows += [_WAYS.format("each step" if len(ways) == all_ways else f"all {all_ways}, step by step")] if ways else []
    rows += [f"- {screen.line(way['name'], 80)}: {screen.name(_cut(door, short))}" for way, door in zip(ways, doors, strict=True)]
    return rows


def _short(named: Sequence[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    left = [*named]
    tops = {file.partition("/")[0] for file in named}
    for _ in range(2):
        saves: dict[tuple[str, str], int] = {}
        for file in left:
            steps = file.split("/")[:-1]
            for n in range(1, len(steps)):
                name = steps[n] if steps[n] not in _ANY else "/".join(steps[n - 1 : n + 1])
                folder = "/".join(steps[: n + 1]).removesuffix(name)
                if folder:
                    key = folder, name
                    saves[key] = saves.get(key, -len(folder) - len(name) - 14) + len(folder)
        good = {key: much for key, much in saves.items() if much > 0 and key[1].partition("/")[0] not in tops}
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
