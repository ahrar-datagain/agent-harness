"""What holds on every machine: one list, what this machine lacks of it, and what of that is put there by itself.

The list is written on one machine and brought to all others as it is, so nobody sets up one machine after the other by hand.
Once an hour each machine compares itself with it (`harness_cli.hourly`). Only what is missing is put there, and only once. What
is there but different stays, because somebody may have meant it, and so does the gap where something was taken away again.
`harness doctor` says both, and so does the desk of whoever leads the machines. docs/everywhere.md has the form of the list."""

import json
import os
import re
import shlex
import shutil
import subprocess
import time
import tomllib
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    files,
    host,
    machines,
    neighbours,
    own_changes,
    paths,
    radar,
    screen,
    shared,
    tools,
)
from harness_core.errors import HarnessError, render
from harness_core.guard import settings
from harness_core.late import day
from harness_core.leak.repository import git
from harness_core.processes import finish_group

type Row = Mapping[str, Any]

NAME: Final = "everywhere.toml"
# What a row can be about, and the words that only such a row can have.
KINDS: Final[Mapping[str, tuple[str, ...]]] = {
    "program": ("least", "add"),
    "file": ("is", "holds", "add"),
    "setting": ("key", "is", "add"),
    "names_from_there": (),
}
_WORDS: Final = ("id", "what", "on", "why", "but")
_ID: Final = re.compile(r"[a-z0-9]+([.-][a-z0-9]+)*")
_GIT: Final = ("user.name", "user.email")
LIMIT_S: Final = 300
THERE_S: Final = 60
_MARK: Final = "harness-names"
END: Final = "[end]"
"""The last line of the list. One that was cut off can still be read, but the exception behind an `add` may be what is gone."""

MISSING: Final = "missing"
OTHER: Final = "other"
_UNREAD: Final = "can't be read"

_PROBLEMS: Final = (
    HarnessError,
    OSError,
    ValueError,
    LookupError,
    # A value of a kind that nobody expected. One row with it must not end the look at all the others.
    TypeError,
    subprocess.SubprocessError,
)


class Found(NamedTuple):
    code: str
    message: str
    step: str
    # What comes by itself with the next full hour is no work for anybody.
    now: bool = True


class _Wrong(ValueError):
    """What is wrong with the list, for a person."""


def _why(exc: Exception) -> str:
    return str(exc) if isinstance(exc, (_Wrong, settings.Unsafe)) else render(exc)


def rows(config: paths.HarnessPaths) -> tuple[list[Row], list[str]] | None:
    """The rows of the list as it lies here, and what is wrong with the others. None without a list. A row that can't be used
    costs only itself: a newer harness on another machine may know a word that nobody knows here yet."""
    if (raw := host.read(config.config / NAME)) is None:
        return None
    try:
        said = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise _Wrong(f"it is no TOML ({screen.line(exc, 80)})") from None
    if raw.rstrip().split(b"\n")[-1] != END.encode():
        raise _Wrong(f"it isn't whole, because its last line is not {END}")
    all_ = said.get("row", [])
    if said.keys() - {"row", "end"} or said["end"] or not isinstance(all_, list):
        raise _Wrong("it has something else than rows")
    good, bad = dict[str, Row](), list[str]()
    for number, one in enumerate(cast(list[object], all_), 1):
        row = cast(Row, one if isinstance(one, dict) else {})
        if not (why := _wrong(row)) and row["id"] in good:
            why = f"has the id {row['id']} a second time"
        if why:
            bad.append(f"row {number} {why}")
        else:
            good[row["id"]] = row
    return [*good.values()], bad


def _text(one: object) -> bool:
    return isinstance(one, str) and bool(one.strip())


def _texts(one: object) -> bool:
    return isinstance(one, list) and bool(cast(list[object], one)) and all(map(_text, cast(list[object], one)))  # fmt: skip


def _file(one: object) -> bool:
    return isinstance(one, str) and one.startswith(("/", "~/"))


def _wrong(row: Row) -> str:
    if len(kinds := [one for one in KINDS if one in row]) != 1:
        return f"needs exactly one of {', '.join(KINDS)}"
    of, add = kinds[0], row.get("add")
    if odd := row.keys() - {*_WORDS, of, *KINDS[of]}:
        return f"has a word that is not known for {of}: {screen.line(min(odd), 40)}"
    if not isinstance(row.get("id"), str) or not _ID.fullmatch(row["id"]):
        return "has no id of small letters, numbers, dots and dashes"
    if not _text(row.get("what")):
        return "doesn't say what it is (what)"
    good: dict[str, bool] = {
        "program": _texts(row.get("program")),
        "file": _file(row.get("file")) and ("holds" not in row or _texts(row["holds"])),
        "setting": _file(row.get("setting")) and _texts(row.get("key")),
        "names_from_there": row.get("names_from_there") is True,
    }
    if not good[of]:
        return f"has no {of} that can be used"
    if "least" in row and not (isinstance(row["least"], str) and tools.VERSION.fullmatch(row["least"])):  # fmt: skip
        return 'needs its least version in quotes, such as "1.7"'
    first = of == "setting" and "is" in row and len(row["key"]) == 1 and str(row[of]).endswith(".json")  # fmt: skip
    if add is not None and not _text(add) and not (add is True and first):
        return "has an add that is no command, and no first line of a JSON file"
    but: object = row.get("but", {})
    if not isinstance(but, dict) or not all(map(_text, cast(dict[str, object], but).values())):  # fmt: skip
        return "doesn't say why a machine goes without it (but)"
    if "on" in row and not (_texts(row["on"]) and _text(row.get("why"))):
        return "doesn't say on which machines alone it holds and why (on, why)"
    return ""


def _here(row: Row, me: str) -> bool:
    return me not in row.get("but", {}) and me in row.get("on", [me])


def search_path(config: paths.HarnessPaths) -> str:
    """Where the shell of every agent looks, whichever provider it is from. A login shell finds more."""
    return f"{config.home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"


def look(config: paths.HarnessPaths, row: Row) -> tuple[str, str]:
    """Whether it is so here (""), is missing or is other, and what is missing or stands there instead."""
    if "program" in row:
        lacks = [one for one in row["program"] if not shutil.which(one, path=search_path(config))]  # fmt: skip
        if lacks or "least" not in row:
            return MISSING if lacks else "", ", ".join(lacks)
        names = cast(list[str], row["program"])
        had = {one: tools.version_of(Path(shutil.which(one, path=search_path(config)) or one)) for one in names}  # fmt: skip
        # One that doesn't say its version is taken as it is.
        old = [f"{one} {is_}" for one, is_ in had.items() if is_ and _numbers(is_) < _numbers(row["least"])]  # fmt: skip
        return OTHER if old else "", ", ".join(old)
    name = row.get("file") or row["setting"]
    place = host.place(config, name)
    all_ = sorted(config.home.glob(name[2:])) if "*" in name and name[:2] == "~/" else [place]  # fmt: skip
    if not (there := [one for one in all_ if one.exists()]):
        return MISSING, ""
    try:
        for one in there:
            if (said := _reads(one, row))[0]:
                return said
    except _PROBLEMS:
        return OTHER, _UNREAD
    return "", ""


def _numbers(version: str) -> list[int]:
    """The numbers at its beginning. What stands behind them says nothing here, and 1.7 is the same as 1.7.0."""
    found_ = re.match(r"\d+(\.\d+)*", version)
    numbers = [int(part) for part in found_[0].split(".")] if found_ else []
    while numbers and not numbers[-1]:
        numbers.pop()
    return numbers


def _said(value: object) -> str:
    """A value of the list or of a file, for a line. TOML has dates, which JSON doesn't know."""
    return screen.line(value if isinstance(value, str) else json.dumps(value, default=str), 60)  # fmt: skip


def _reads(file: Path, row: Row) -> tuple[str, str]:
    if "file" in row:
        text = file.read_text("utf-8") if "is" in row or "holds" in row else ""
        if lacks := [one for one in row.get("holds", ()) if one not in text]:
            return MISSING, ", ".join(lacks)
        value: Any = text.strip()
    else:
        load = tomllib.loads if file.suffix == ".toml" else json.loads
        value = load(file.read_text("utf-8-sig"))
        for key in row["key"]:
            if not isinstance(value, dict) or key not in value:
                return MISSING, ""
            value = cast(dict[str, Any], value)[key]
    if "is" in row and value != row["is"]:
        return OTHER, _said(value)
    return "", ""


def _nameless(config: paths.HarnessPaths) -> dict[Path, list[str]]:
    """The repositories of T3's projects here in which Git doesn't know who commits. The containers of moved threads don't
    count: only the harness itself commits there."""
    out: dict[Path, list[str]] = {}
    for main in shared.repositories(config).values():
        if main.name.endswith(radar.MOVED):
            continue
        # harness: allow-loop-io two short questions for each repository, once an hour
        if lacks := [key for key in _GIT if not git(main, "config", "--get", key, missing=True).strip()]:  # fmt: skip
            out[main] = lacks
    return out


def _names_there(
    config: paths.HarnessPaths, place: shared.Place, mains: list[Path]
) -> dict[Path, dict[str, str]]:
    """What the same projects say on the main machine, in the same folder below the home folder. A project counts as the same
    if its first commit is."""
    ask, asked = list[str](), dict[int, Path]()
    for number, main in enumerate(mains):
        if main.is_relative_to(config.home):
            asked[number] = main
            folder = shlex.quote(str(main.relative_to(config.home)))
            first = "$(git rev-list --max-parents=0 --first-parent HEAD | head -1)"
            ask.append(f'(cd "$HOME"/{folder} 2>/dev/null && printf "{_MARK} {number}\\t%s\\t%s\\t%s\\n" "{first}" "$(git config user.name)" "$(git config user.email)")')  # fmt: skip
    argv = [*place.there.reach, place.there.shell or "sh -s"]
    done = subprocess.run(argv, input="\n".join([*ask, "exit 0", ""]), capture_output=True, text=True, timeout=THERE_S)  # fmt: skip
    if done.returncode:
        raise _Wrong(f"{place.name} did not answer")
    out: dict[Path, dict[str, str]] = {}
    for line in done.stdout.splitlines():
        if (parts := line.removeprefix(f"{_MARK} ").split("\t"))[3:] and line.startswith(_MARK):  # fmt: skip
            main = asked[int(parts[0])]
            if parts[1] and parts[1] == own_changes.identity(main):
                out[main] = dict(zip(_GIT, parts[2:4], strict=True))
    return out


def _run(config: paths.HarnessPaths, command: str) -> str:
    """Run one line of the list, and say why it did not work. Empty if it says that it did."""
    process = subprocess.Popen(
        ["sh", "-c", command],
        cwd=config.home,
        env={**os.environ, "PATH": search_path(config)},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        said, _ = process.communicate(timeout=LIMIT_S)
    except subprocess.TimeoutExpired:
        return f"it was not through after {LIMIT_S // 60} minutes"
    finally:
        finish_group(process)
    if not process.returncode:
        return ""
    words = said.decode(errors="replace").split("\n")
    last = next((one for one in reversed(words) if one.strip()), "")
    # With a port or the number of a process in it, the same trouble would be news each hour.
    same = re.sub(r"\d{4,}", "…", screen.line(last, 120))
    return same or f"it ended with {process.returncode}"


def _adds(config: paths.HarnessPaths, row: Row) -> str:
    if row["add"] is not True:
        return _run(config, row["add"])
    folder = config.ensure_state_dir(config.state / "everywhere")
    settings.fill_in(host.place(config, row["setting"]), folder, row["key"][0], row["is"])  # fmt: skip
    return ""


class _Kept:
    """What was put here by itself, and what could not be, each by its name. Written at once, so a break loses nothing."""

    def __init__(self, config: paths.HarnessPaths) -> None:
        self.config, self.file = config, config.state / "everywhere.json"
        said = cast(dict[str, Any], files.read_state(self.file, default={}))
        self.put: dict[str, float] = said.get("put", {})
        self.why: dict[str, str] = said.get("why", {})

    def note(self, key: str, why: str | None) -> None:
        """Empty if it was put there now, None if it needs nothing any more."""
        was = dict(self.put), dict(self.why)
        self.why.pop(key, None)
        if why:
            self.why[key] = why
        elif why is not None:
            self.put[key] = time.time()
        if was != (self.put, self.why):
            self.config.ensure_state_dir(self.config.state)
            files.atomic_write(self.file, json.dumps({"put": self.put, "why": self.why}).encode())  # fmt: skip


def put_right(config: paths.HarnessPaths) -> None:
    """Once an hour, before this machine is asked what is wrong with it."""
    try:
        kept, me = _Kept(config), neighbours.name_here(config.state)
        mine = [row for row in (rows(config) or ([],))[0] if me and _here(row, me)]
    except _PROBLEMS:
        return  # `found` says it.
    for row in mine:
        # What is wrong with one of them, `found` says. The others come all the same.
        with suppress(*_PROBLEMS):
            _puts(config, row, kept)


def _puts(config: paths.HarnessPaths, row: Row, kept: _Kept) -> None:
    if "names_from_there" in row:
        _give_names(config, row["id"], kept)
    elif "add" not in row or look(config, row)[0] != MISSING:
        kept.note(row["id"], None)
    elif row["id"] not in kept.put:
        try:
            why = _adds(config, row)
        except _PROBLEMS as exc:
            why = _why(exc)
        if not why and look(config, row)[0]:
            why = "it was done as the list says, and it is missing all the same"
        kept.note(row["id"], why)


def _give_names(config: paths.HarnessPaths, id_: str, kept: _Kept) -> None:
    place, lacking = shared.place(config), _nameless(config)
    for key in [one for one in kept.why if one.startswith(f"{id_}:")]:
        if Path(key.removeprefix(f"{id_}:")) not in lacking:
            kept.note(key, None)
    new = {main: keys for main, keys in lacking.items() if f"{id_}:{main}" not in kept.put}  # fmt: skip
    if not new:
        return
    try:
        if not place or place.here:
            raise _Wrong("no other machine can say it")
        there, why = _names_there(config, place, [*new]), f"{place.name} has none for them either"  # fmt: skip
    except _PROBLEMS as exc:
        there, why = {}, _why(exc)
    for main, keys in new.items():
        given = there.get(main, {})
        for key in keys:
            if given.get(key):
                # harness: allow-loop-io once for each repository, and never again
                git(main, "config", "--local", key, given[key])
        kept.note(f"{id_}:{main}", "" if all(given.get(key) for key in keys) else why)


def found(config: paths.HarnessPaths) -> tuple[list[Found], str]:
    """What is not as in the list, and one line about all the rest. Reads only."""
    try:
        place = shared.place(config)
        written, name = not place or place.here, place.name if place else ""
    except _PROBLEMS:
        # Something is wrong in host.toml. `harness doctor` says that by itself.
        written, name = False, "the machine that keeps it"
    where = f"~/.config/agent-harness/{NAME} on {'this machine' if written else name}"  # fmt: skip
    try:
        said, kept = rows(config), _Kept(config)
    except _PROBLEMS as exc:
        return [Found("everywhere.list", f"The list of what holds on every machine can't be used: {_why(exc)}. Until then nobody compares anything here.", f"Correct {where}{'' if written else ', and bring it here again'}.")], ""  # fmt: skip
    if not said:
        # Whoever has only one machine needs no list.
        step = f"Write {where}. With only the line {END} in it nobody is told of anything." if written else f"Bring it here: {where}."  # fmt: skip
        with suppress(*_PROBLEMS):
            if machines.load(config):
                return [Found("everywhere.list", "The list of what holds on every machine is missing here. Until it is there, nobody compares anything here.", step)], ""  # fmt: skip
        return [], ""
    all_, bad = said
    if not (me := neighbours.name_here(config.state)):
        return [Found("everywhere.name", "Nobody can say what of the list for every machine holds here, because this machine doesn't know its name.", "Another machine has to meet it: harness radar", False)], ""  # fmt: skip
    out: list[Found] = []
    if bad:
        # Said where somebody can correct it. Elsewhere it is most likely an older harness that lacks a word.
        out.append(Found("everywhere.list", f"The list of what holds on every machine: {'; '.join(bad)}. The other rows hold.", f"Correct {where}.", written))  # fmt: skip
    if written and (odd := {name for row in all_ for name in (*row.get("on", ()), *row.get("but", ()))} - {me, *machines.load(config)}):  # fmt: skip
        out.append(Found("everywhere.machines", f"The list of what holds on every machine names one that nobody knows: {', '.join(sorted(odd))}.", f"Correct {where}."))  # fmt: skip
    mine, good = [row for row in all_ if _here(row, me)], 0
    for row in mine:
        try:
            lacks = [*(_names(config, row, kept) if "names_from_there" in row else _one(config, row, kept, where))]  # fmt: skip
        except _PROBLEMS as exc:
            lacks = [Found(f"everywhere.{row['id']}", f"{row['what']}: nobody can say how that is here ({_why(exc)}).", "See: harness doctor")]  # fmt: skip
        out += lacks
        good += not lacks
    came: defaultdict[str, list[str]] = defaultdict(list)
    for row in mine:
        if at := kept.put.get(row["id"]):
            came[_on(at)].append(row["what"])
        of = Counter(_on(at) for key, at in kept.put.items() if key.startswith(f"{row['id']}:"))  # fmt: skip
        for on, many in of.items():
            came[on].append(f"{row['what']} ({many})")
    more = "".join(f" Put here by itself on {on}: {', '.join(what)}." for on, what in came.items())  # fmt: skip
    return out, f"{good} of the {len(mine)} things that hold on every machine are so here.{more}"  # fmt: skip


def _on(at: float) -> str:
    return f"{datetime.fromtimestamp(at):%-d %b}"


def _one(
    config: paths.HarnessPaths, row: Row, kept: _Kept, where: str
) -> Iterator[Found]:
    (state, says), code, what = look(config, row), f"everywhere.{row['id']}", row["what"]  # fmt: skip
    step = f"Put it there, or write into the list why this machine goes without: {where}"  # fmt: skip
    lacks = f"{what} {f'({says}) ' if says else ''}is missing"
    if state == OTHER:
        least = f"at least {row['least']}" if "least" in row else ""
        wants = f", and the list says {least or _said(row['is'])}" if least or "is" in row else ""  # fmt: skip
        yield Found(code, f"{what}: here it {says if says == _UNREAD else f'is {says}'}{wants}. Nobody changes that by itself, because somebody may have meant it.", f"Put it right, or write the exception into the list: {where}")  # fmt: skip
    elif state and row["id"] in kept.put:
        yield Found(code, f"{lacks} again, after it was put there by itself on {day(kept.put[row['id']])}. So it stays away until somebody says what is meant.", step)  # fmt: skip
    elif state and "add" in row and row["id"] not in kept.why:
        yield Found(code, f"{lacks}.", "It comes by itself with the next full hour.", False)  # fmt: skip
    elif state:
        why = f", and could not be put there: {kept.why[row['id']]}" if row["id"] in kept.why else ""  # fmt: skip
        yield Found(code, f"{lacks}{why}.", step)


def _names(config: paths.HarnessPaths, row: Row, kept: _Kept) -> Iterator[Found]:
    """One line for all repositories that need somebody, and one for those that get their names by themselves."""
    soon, whom = list[str](), defaultdict[str, list[str]](list)
    for main in _nameless(config):
        key = f"{row['id']}:{main}"
        if key in kept.put:
            whom["put there once, and gone again"].append(main.name)
        elif key in kept.why:
            whom[kept.why[key]].append(main.name)
        else:
            soon.append(main.name)
    code = f"everywhere.{row['id']}"
    if whom:
        said = "; ".join(f"{', '.join(sorted(names))} ({why})" for why, names in sorted(whom.items()))  # fmt: skip
        yield Found(code, f"{row['what']} is missing in {said}.", "Set user.name and user.email in each with `git config`.")  # fmt: skip
    if soon:
        yield Found(f"{code}.soon", f"{row['what']} is missing in {', '.join(sorted(soon))}.", "It comes by itself with the next full hour.", False)  # fmt: skip
