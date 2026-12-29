"""What holds on every machine: one list, what this machine lacks of it, and what of that is put there by itself.

The list is written on one machine and brought to all others as it is, so nobody sets up one machine after the other by hand.
Once an hour each machine compares itself with it (`harness_cli.hourly`). Only what is missing is put there, and only once. What
is there but different stays, because somebody may have meant it, and so does the gap where something was taken away again.
`harness doctor` says both, and so does the desk of whoever leads the machines. docs/everywhere.md has the form of the list."""

import fcntl
import glob
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
import tomllib
from collections import Counter, defaultdict
from collections.abc import Generator, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from datetime import datetime
from hashlib import sha256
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
    "file": ("is", "holds", "add", "same"),
    "setting": ("key", "is", "holds", "add"),
    "names_from_there": (),
}
SAME: Final = "same"
"""A file that is brought to every machine as it is on the one with the list (`harness_cli.rules_bring`)."""
_WORDS: Final = ("id", "what", "on", "why", "but")
_ID: Final = re.compile(r"[a-z0-9]+([.-][a-z0-9]+)*")
_GIT: Final = ("user.name", "user.email")
LIMIT_S: Final = 300
LATE_S: Final = 2 * 3600
"""After so long without knowing how an `add` went it is said. The look goes on with it each hour."""
_ADDS: Final = """echo $$ > "$2"
sh -c "$1" > "$3" 2>&1 < /dev/null
code=$?
echo "=$code" > "$2"
exit $code"""
"""Runs one `add`. Its input is the open file with the lock, and only this shell has it. So the lock stays until the `add` is
through, also if whoever began it was ended long before, and how it went is in the file. A program that the `add` leaves running
doesn't have the lock."""
THERE_S: Final = 60
_MARK: Final = "harness-names"
END: Final = "[end]"
"""The last line of the list. One that was cut off can still be read, but the exception behind an `add` may be what is gone."""

MISSING: Final = "missing"
OTHER: Final = "other"
_UNREAD: Final = "can't be read"
_NOTHING: Final = object()
_CUT: Final = "it was cut off halfway"
_LONG: Final = f"it was not through after {LIMIT_S // 60} minutes"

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
    # What comes by itself within the hour is no work for anybody.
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


def _names_of(one: object) -> bool:
    """Names for a list of settings. None at all is good as well: then those that came from here go again."""
    return one == [] or _texts(one)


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
        "setting": _file(row.get("setting"))
        and _texts(row.get("key"))
        and not ("holds" in row and ("is" in row or not _names_of(row["holds"]))),
        "names_from_there": row.get("names_from_there") is True,
    }
    if not good[of]:
        return f"has no {of} that can be used"
    if "least" in row and not (isinstance(row["least"], str) and tools.VERSION.fullmatch(row["least"])):  # fmt: skip
        return 'needs its least version in quotes, such as "1.7"'
    if "**" in str(row[of]):
        return "has a path with **, which can be any number of folders. A single * stands for one"
    if add is True and glob.has_magic(str(row[of])):
        return "has an add = true, which needs one file. A path with *, ? or [ can be several"
    if SAME in row and not (row[SAME] is True and add is None and str(row[of]).startswith("~/") and not glob.has_magic(str(row[of]))):  # fmt: skip
        return "can be the same everywhere (same = true) only as one file below the home folder, and it needs no add"
    json_ = of == "setting" and str(row[of]).endswith(".json")
    if json_ and "holds" in row and add not in (None, True):
        return "has names for a list (holds), which come and go with add = true and with no command"
    first = json_ and ("holds" in row or ("is" in row and len(row["key"]) == 1))
    if add is not None and not _text(add) and not (add is True and first):
        return "has an add that is no command, and no first line of a JSON file"
    but: object = row.get("but", {})
    if not isinstance(but, dict) or not all(map(_text, cast(dict[str, object], but).values())):  # fmt: skip
        return "doesn't say why a machine goes without it (but)"
    if "on" in row and not (_texts(row["on"]) and _text(row.get("why"))):
        return "doesn't say on which machines alone it holds and why (on, why)"
    return ""


def here(row: Row, me: str) -> bool:
    """Whether a row of the list holds on this machine."""
    return me not in row.get("but", {}) and me in row.get("on", [me])


def search_path(config: paths.HarnessPaths) -> str:
    return paths.search_path(config.home)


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
    if not (there := _there(config, row)):
        # Without the file each name of a list is missing, just as without the list.
        return MISSING, ", ".join(row["holds"]) if "setting" in row and "holds" in row else ""  # fmt: skip
    try:
        said = [_reads(one, row) for one in there]
    except _PROBLEMS:
        return OTHER, _UNREAD
    # One that is different comes first: what puts the others there could write over it.
    return min(said, key=lambda one: (OTHER, MISSING, "").index(one[0]))


def _there(config: paths.HarnessPaths, row: Row) -> list[Path]:
    """All files here that the row means. One whose name really has a * or a [ in it is meant as well."""
    name = str(row.get("file") or row["setting"])
    found_ = {host.place(config, name)}
    if glob.has_magic(name):
        top, rest = (config.home, name[2:]) if name[:2] == "~/" else (Path("/"), name)
        found_ |= {*top.glob(rest.lstrip("/"))}
    return sorted(one for one in found_ if one.exists())


def _mark(config: paths.HarnessPaths, row: Row) -> str:
    """What is there now. It says something else once anybody has put it there anew or changed it."""
    is_: list[object]
    if "setting" in row:
        # The file itself changes all the time.
        is_ = [_worth(one, row["key"]) for one in _there(config, row)]
    elif "program" in row:
        names = cast(list[str], row["program"])
        where = [shutil.which(one, path=search_path(config)) for one in names]
        is_ = [(one, _changed(Path(one))) for one in where if one]
    else:
        is_ = [(one, _changed(one)) for one in _there(config, row)]
    return _short(is_)


def _worth(file: Path, keys: Iterable[str]) -> object:
    try:
        return _value(file, keys)
    except _PROBLEMS:
        # An `add` that broke off can leave half a file, and in that no key has a value.
        return _UNREAD, _changed(file)


def _traces(config: paths.HarnessPaths, row: Row) -> str:
    """The same for all that an `add` can have changed. In a file with settings that is more than the key."""
    if "setting" not in row:
        return _mark(config, row)
    return _short([(one, sha256(one.read_bytes()).hexdigest() if one.is_file() else "") for one in _there(config, row)])  # fmt: skip


def _left(config: paths.HarnessPaths, row: Row, state: str) -> str:
    """What stands there after an `add` that went wrong. If it is still missing, a corrected `add` is a reason to try again."""
    return _mark(config, row) + (_short([row.get("add")]) if state == MISSING else "")


def _short(is_: list[object]) -> str:
    text = json.dumps(is_, default=lambda one: "" if one is _NOTHING else str(one))
    return sha256(text.encode()).hexdigest()[:16]


def _changed(one: Path) -> int:
    """When it was changed last, or anything in that folder."""
    return max(part.stat().st_ctime_ns for part in (one, *one.rglob("*")) if part.exists())  # fmt: skip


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


def _value(file: Path, keys: Iterable[str]) -> Any:
    load = tomllib.loads if file.suffix == ".toml" else json.loads
    value: Any = load(file.read_text("utf-8-sig"))
    for key in keys:
        if not isinstance(value, dict) or key not in value:
            return _NOTHING
        value = cast(dict[str, Any], value)[key]
    return value


def _reads(file: Path, row: Row) -> tuple[str, str]:
    if "file" in row:
        text = file.read_text("utf-8") if "is" in row or "holds" in row else ""
        wants = str(row.get("is")).strip()
        if lacks := [one for one in row.get("holds", ()) if one not in text]:
            return MISSING, ", ".join(lacks)
        value: Any = text.strip()
    else:
        value, wants = _value(file, row["key"]), row.get("is")
        if "holds" in row and (value is _NOTHING or isinstance(value, list)):
            has = [] if value is _NOTHING else cast(list[object], value)
            lacks = [one for one in row["holds"] if one not in has]
            return MISSING if lacks else "", ", ".join(lacks)
        if "holds" in row:
            return OTHER, _said(value)
        if value is _NOTHING:
            return MISSING, ""
    if "is" in row and value != wants:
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


def _went(config: paths.HarnessPaths, id_: str, what: str = "run") -> Path:
    """How the last `add` of a row went: its number while it runs, then `=` and its exit code. In `log` is what it has said."""
    return config.state / "everywhere" / f"{id_}.{what}"


@contextmanager
def _alone(config: paths.HarnessPaths, id_: str) -> Generator[int | None]:
    """The file that says how the last `add` of this row went, for one alone. None while one is under way, whoever began it."""
    config.ensure_state_dir(config.state / "everywhere")
    file = _went(config, id_)
    fd = os.open(file, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield fd
    finally:
        # Not unlocked: if an `add` still has it, it stays with that one.
        os.close(fd)


def _run(config: paths.HarnessPaths, id_: str, command: str, lock: int) -> str:
    """Run one line of the list, and say why it did not work. Empty if it says that it did."""
    file, log = _went(config, id_), _went(config, id_, "log")
    files.atomic_write(log, b"")
    process = subprocess.Popen(
        ["sh", "-c", _ADDS, "sh", command, str(file), str(log)],
        cwd=config.home,
        env={**os.environ, "PATH": search_path(config)},
        stdin=lock,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        return _ended(log, process.wait(LIMIT_S))
    except subprocess.TimeoutExpired:
        return _LONG
    finally:
        finish_group(process)


def _ended(log: Path, code: int) -> str:
    if not code:
        return ""
    with suppress(OSError):
        with log.open("rb") as file:
            file.seek(max(0, file.seek(0, os.SEEK_END) - 4096))
            words = file.read().decode(errors="replace").split("\n")
        last = next((one for one in reversed(words) if one.strip()), "")
        # With a port or the number of a process in it, the same trouble would be news each hour.
        if same := re.sub(r"\d{4,}", "…", screen.line(last, 120)):
            return same
    return f"it ended with {code}"


def _adds(config: paths.HarnessPaths, row: Row, lock: int) -> str:
    if row["add"] is not True:
        return _run(config, row["id"], row["add"], lock)
    file = host.place(config, row["setting"])
    # On a new machine even the folder of a provider can be missing.
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings.fill_in(file, config.state / "everywhere", row["key"][0], row["is"])
    # As a command says it. Else it would come once more if this breaks off now and somebody takes it away.
    os.pwrite(lock, b"=0", 0)
    return ""


def _wish(row: Row) -> str:
    return _short([row.get("file"), row.get("is")])


class _Kept:
    """What was put here by itself, and what could not be, each by its name. Written at once, so a break loses nothing.

    `began` is what somebody is putting here, or was when they were ended, and `stood` what was there before. `left` is what stood
    there after an `add` that went wrong and had changed something: as long as it is still the same, it may be only half of it.
    `ours` is what came from here into lists of somebody's settings, by row: the file, the way to the list, and the names. `theirs`
    are the names of a row that somebody else had put there already."""

    def __init__(self, config: paths.HarnessPaths) -> None:
        self.config, self.file = config, config.state / "everywhere.json"
        said = cast(dict[str, Any], files.read_state(self.file, default={}))
        self.put: dict[str, float] = said.get("put", {})
        self.wish: dict[str, str] = said.get("wish", {})
        self.why: dict[str, str] = said.get("why", {})
        self.began: dict[str, float] = said.get("began", {})
        self.left: dict[str, str] = said.get("left", {})
        self.stood: dict[str, str] = said.get("stood", {})
        self.ours: dict[str, tuple[str, list[str], list[str]]] = {id_: tuple(one) for id_, one in said.get("ours", {}).items()}  # fmt: skip
        self.theirs: dict[str, list[str]] = said.get("theirs", {})
        self.was = self._all()

    def _all(self) -> str:
        return json.dumps({"put": self.put, "wish": self.wish, "why": self.why, "began": self.began, "left": self.left, "stood": self.stood, "ours": self.ours, "theirs": self.theirs})  # fmt: skip

    def compare(self, row: Row) -> tuple[str, str]:
        state, says = look(self.config, row)
        id_ = row["id"]
        if id_ in self.put and not _follows(row):
            wish = _wish(row)
            if not state:
                self.wish.setdefault(id_, wish)
            if self.wish.get(id_) != wish:
                del self.put[id_]
        return state, says

    def _write(self) -> None:
        if (now := self._all()) != self.was:
            self.config.ensure_state_dir(self.config.state)
            files.atomic_write(self.file, now.encode())
            self.was = now

    def begins(self, *keys: str) -> None:
        """Before anything is done. Else what was put there in the moment of a restart would come back once more after somebody
        has taken it away."""
        self.began |= dict.fromkeys(keys, time.time())
        self._write()

    def note(self, key: str, why: str | None, left: str = "") -> None:
        """Empty if it was put there now, None if it needs nothing any more."""
        for one in (self.why, self.began, self.left, self.stood):
            one.pop(key, None)
        if why:
            self.why[key] = why
            if left:
                self.left[key] = left
        elif why is not None:
            self.put[key] = time.time()
        self._write()

    def half(self, row: Row) -> bool:
        """Whether there is still just what an `add` has left that went wrong."""
        left = self.left.get(row["id"])
        return bool(left) and _left(self.config, row, look(self.config, row)[0]) == left  # fmt: skip

    def changed(self, row: Row) -> bool:
        """Whether something is different since an `add` began. An older harness didn't note what stood there."""
        stood = self.stood.get(row["id"])
        return bool(stood) and _traces(self.config, row) != stood


def put_right(config: paths.HarnessPaths) -> None:
    """Once an hour, before this machine is asked what is wrong with it."""
    try:
        kept, me, said = _Kept(config), neighbours.name_here(config.state), rows(config)
    except _PROBLEMS:
        return  # `found` says it.
    if not said or not me:
        return
    mine = [row for row in said[0] if here(row, me)]
    for row in mine:
        # What is wrong with one of them, `found` says. The others come all the same.
        with suppress(*_PROBLEMS):
            if not _follows(row):
                _puts(config, row, kept)
    lists = {row["id"]: row for row in mine if _follows(row)}
    for id_ in {**kept.ours, **lists}:
        # A row that nobody can read here may be the very one that still wants them.
        if id_ in lists or not said[1]:
            _keeps(config, id_, lists.get(id_), kept)


def _follows(row: Row) -> bool:
    """Whether a row puts names into a list of settings, which go again when it names them no more."""
    return "setting" in row and "holds" in row and row.get("add") is True


def _keeps(config: paths.HarnessPaths, id_: str, row: Row | None, kept: _Kept) -> None:  # fmt: skip
    """Have in a list of somebody's settings what the row names, and nothing more that came from here: so the way back for all machines
    is the row. What a person has put there stays, and what they have taken out stays out."""
    try:
        at, keys, names = kept.ours.get(id_) or ("", [], [])
        if row and not at and id_ in kept.put:
            # A command had put them there, before there was this way.
            at, keys, names = row["setting"], row["key"], [one for one in row["holds"] if one not in look(config, row)[1].split(", ")]  # fmt: skip
        same = row and (at, keys) == (row["setting"], row["key"])
        folder = config.ensure_state_dir(config.state / "everywhere")
        if names and not same:
            if (file := host.place(config, at)).exists():
                settings.keep_in(file, folder, keys, [], names)
            names = []
        if not row:
            del kept.ours[id_]
            kept.theirs.pop(id_, None)
            kept.put.pop(id_, None)
            kept.note(id_, None)
            return
        file, wants = host.place(config, row["setting"]), cast(list[str], row["holds"])
        # What stood there before us is somebody's own as well. Once they take it out, it stays out like one of ours.
        theirs = [one for one in kept.theirs.get(id_, []) if same and one in wants]
        new, old = [one for one in wants if one not in (*names, *theirs)], [one for one in names if one not in wants]  # fmt: skip
        put = list[str]()
        if old or (new and look(config, row)[0]):
            file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            put = settings.keep_in(file, folder, row["key"], new, old)
        kept.ours[id_] = (row["setting"], row["key"], [one for one in names if one in wants] + put)  # fmt: skip
        kept.theirs[id_] = theirs + [one for one in new if one not in put]
        kept.note(id_, "" if put else None)
    except _PROBLEMS as exc:
        kept.note(id_, _why(exc))


def _puts(config: paths.HarnessPaths, row: Row, kept: _Kept) -> None:
    id_ = row["id"]
    if "names_from_there" in row:
        _give_names(config, id_, kept)
        return
    if "add" not in row and id_ in kept.put and id_ not in kept.wish:
        kept.compare(row)
    began = "add" in row and id_ in kept.began
    if not began and ("add" not in row or kept.compare(row)[0] != MISSING):
        if not kept.half(row):
            kept.note(id_, None)
        return
    if not began and (id_ in kept.put or kept.half(row)):
        return
    with _alone(config, id_) as lock:
        if lock is None:
            _too_long(config, id_, kept)
            return
        if began:
            said = os.pread(lock, 64, 0).decode(errors="replace").strip()
            if said == "=0":
                kept.note(id_, "")
                return
            number = said.removeprefix("=")
            why = _ended(_went(config, id_, "log"), int(number)) if number != said and number.isdigit() else _CUT  # fmt: skip
            if look(config, row)[0] != MISSING or kept.changed(row):
                _note(config, row, kept, why)
                return
        os.ftruncate(lock, 0)
        kept.stood[id_] = _traces(config, row)
        kept.wish[id_] = _wish(row)
        kept.begins(id_)
        try:
            why = _adds(config, row, lock)
        except _PROBLEMS as exc:
            why = _why(exc)
        _note(config, row, kept, why)


def _note(config: paths.HarnessPaths, row: Row, kept: _Kept, why: str) -> None:
    """How an `add` went. What it says itself counts, unless what is there now is word for word what the list wants."""
    state = look(config, row)[0]
    if state:
        why = why or "it was done as the list says, and it is missing all the same"
    elif "is" in row:
        why = ""
    some = why and (state != MISSING or kept.changed(row))
    kept.note(row["id"], why, _left(config, row, state) if some else "")


def _too_long(config: paths.HarnessPaths, id_: str, kept: _Kept) -> None:
    """End an `add` that hangs and that nobody waits for any more. Only its own shell has the lock, so it is still that one."""
    if time.time() - kept.began.get(id_, time.time()) < LIMIT_S:
        return
    with suppress(ValueError, ProcessLookupError):
        os.killpg(int(_went(config, id_).read_text()), signal.SIGKILL)


def _give_names(config: paths.HarnessPaths, id_: str, kept: _Kept) -> None:
    place, lacking = shared.place(config), _nameless(config)
    for key in [one for one in {**kept.why, **kept.began} if one.startswith(f"{id_}:")]:
        if Path(key.removeprefix(f"{id_}:")) not in lacking:
            kept.note(key, "" if key in kept.began else None)
    new = {main: keys for main, keys in lacking.items() if f"{id_}:{main}" not in kept.put}  # fmt: skip
    if not new:
        return
    try:
        if not place or place.here:
            raise _Wrong("no other machine can say it")
        there, why = _names_there(config, place, [*new]), f"{place.name} has none for them either"  # fmt: skip
    except _PROBLEMS as exc:
        there, why = {}, _why(exc)
    kept.begins(*(f"{id_}:{main}" for main in new if any(there.get(main, {}).values())))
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
    mine, good = [row for row in all_ if here(row, me)], 0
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
    (state, says), code, what = kept.compare(row), f"everywhere.{row['id']}", row["what"]  # fmt: skip
    if "add" in row and (since := kept.began.get(row["id"])):
        if time.time() - since > LATE_S:
            yield Found(code, f"{what} was to be put there on {day(since)}, and nobody knows how that went.", f"Look at it yourself: {_went(config, row['id'], 'log')}")  # fmt: skip
            return
        yield Found(code, f"{what} is just being put there, or that was cut off.", "The next hourly look goes on with it.", False)  # fmt: skip
        return
    if state == MISSING and kept.half(row):
        yield Found(code, f"{what} is missing. Putting it there went wrong when it had changed something already ({kept.why.get(row['id'], '')}), so nobody tries that again by itself.", f"Put it there yourself. Or correct its `add`, and it is tried again within the hour: {where}")  # fmt: skip
        return
    if kept.half(row):
        yield Found(code, f"{what} may be there only in part: putting it there went wrong ({kept.why.get(row['id'], '')}).", "Put it right yourself. Or take away what is there, and it comes anew within the hour.")  # fmt: skip
        return
    step = f"Put it there, or write into the list why this machine goes without: {where}"  # fmt: skip
    lacks = f"{what} {f'({says}) ' if says else ''}is missing"
    if state == OTHER:
        least = f"at least {row['least']}" if "least" in row else ""
        wants = f", and the list says {least or _said(row['is'])}" if least or "is" in row else ""  # fmt: skip
        yield Found(code, f"{what}: here it {says if says == _UNREAD else f'is {says}'}{wants}. Nobody changes that by itself, because somebody may have meant it.", f"Put it right, or write the exception into the list: {where}")  # fmt: skip
    elif state and _follows(row) and row["id"] in kept.ours and not _to_come(row, says, kept):  # fmt: skip
        yield Found(code, f"{lacks} again: somebody has taken it out, so it stays out until somebody says what is meant.", step)  # fmt: skip
    elif state and row["id"] in kept.put and not _to_come(row, says, kept):
        yield Found(code, f"{lacks} again, after it was put there by itself on {day(kept.put[row['id']])}. So it stays away until somebody says what is meant.", step)  # fmt: skip
    elif state and "add" in row and row["id"] not in kept.why:
        yield Found(code, f"{lacks}.", "It comes by itself within the hour.", False)  # fmt: skip
    elif state:
        why = f", and could not be put there: {kept.why[row['id']]}" if row["id"] in kept.why else ""  # fmt: skip
        yield Found(code, f"{lacks}{why}.", step)


def _to_come(row: Row, says: str, kept: _Kept) -> bool:
    """Whether a list lacks a name that hasn't been there yet, because the row names it only now."""
    been = {*kept.ours.get(row["id"], ("", [], []))[2], *kept.theirs.get(row["id"], [])}
    return _follows(row) and not {*says.split(", ")} <= been


def reasons(config: paths.HarnessPaths, words: Iterable[str] = ()) -> dict[str, str]:
    """What a row puts into a list of somebody's settings here, why, and how a name comes out again: by the id of the row, only
    those with all of `words`. For whoever misses something that such a list takes away."""
    try:
        said, me, place = rows(config), neighbours.name_here(config.state), shared.place(config)  # fmt: skip
    except _PROBLEMS:
        return {}  # `found` says it.
    out = dict[str, str]()
    for row in said[0] if said and me else []:
        state, lacks = look(config, row) if _follows(row) and here(row, me) else (OTHER, "")  # fmt: skip
        # What somebody has taken out here is back already.
        names = "" if state == OTHER else ", ".join(one for one in row["holds"] if one not in lacks.split(", "))  # fmt: skip
        about = " ".join((row["id"], row["what"], names, row.get("why", ""))).casefold()
        if names and all(one.casefold() in about for one in words):
            why = f", because {row['why'].rstrip('.')}" if row.get("why") else ""
            on = "this machine" if not place or place.here else place.name
            out[row["id"]] = f"{row['what']} has {names}{why}. To have one back here, take it out of {'.'.join(row['key'])} in {row['setting']}: it stays out. On all machines: take it out of the row {row['id']} in ~/.config/agent-harness/{NAME} on {on}."  # fmt: skip
    return out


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
        yield Found(f"{code}.soon", f"{row['what']} is missing in {', '.join(sorted(soon))}.", "It comes by itself within the hour.", False)  # fmt: skip
