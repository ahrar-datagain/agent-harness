"""Bring one piece of the copy back: into a clone of its project, in a new folder on a new branch.

It needs the copy and the clone, and asks nobody. Of the copy only the tables count, so it does not matter what became of
the rest. Everything is read and checked before the first thing is written. What comes back is exactly what was copied, or it
is named, and nothing that exists is changed.

The copy can come from another machine, so nothing in a table is believed: no number, no path and no kind of file."""

import os
import re
import shutil
import stat
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO, Final, NamedTuple

from harness_core import calm_git, copies, copies_text, files, paths, stopping
from harness_core.copies_allowed import LINK, PART, SAID
from harness_core.copies_pieces import (
    FOLDER,
    OLD,
    STAGED,
    STASH,
    UNDER,
    UNTRACKED,
    number,
)
from harness_core.copies_text import COMMITTED, CUT, IN, KEPT, OPEN, OUT, File, Table
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID
from harness_core.move_there import No, run_git

SERVER: Final = "from the server"
LINE: Final = "from the common line"
LAST: Final = "from its last commit"
"""Where an older version of a file comes from that stands in place of the one that the copy lacks."""

ABSENT: Final = "absent"
OLDER: Final = "older"
NOTE: Final = "cut"
NUMBER: Final = "number"
NAMELESS: Final = "nameless"
OTHER: Final = "other"

LIST: Final = "harness-copies-back.txt"
"""All that is not as it was. It lies where Git keeps what belongs to the new folder, so nobody commits it."""

_OWN: Final = (
    *("-c", "user.name=harness copies", "-c", "user.email=harness-copies@localhost"),
    *("-c", "i18n.commitEncoding=UTF-8"),
)
# Nothing is fetched, whatever the clone would do by itself.
_ALONE: Final = {
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_ALLOW_PROTOCOL": "",
    "GIT_NO_REPLACE_OBJECTS": "1",
}
# What somebody has set for their own checkouts. Of line ends only what the project says in `.gitattributes` counts, and what is
# in a submodule is a piece of its own.
_NOT_THEIRS: Final = {
    "core.autocrlf": "false",
    "core.eol": "lf",
    "submodule.recurse": "false",
}
_MODES: Final = ("100644", "100755", LINK, PART)
_MOST: Final = 20


class Left(NamedTuple):
    """Something that is not as it was."""

    path: str
    what: str
    """`OLDER`, `ABSENT`, `NOTE`, `NUMBER`, `NAMELESS` or `OTHER`."""
    why: str
    from_: str = ""


class Back(NamedTuple):
    folder: Path
    branch: str
    commit: str
    """Empty if there was no commit yet."""
    left: list[Left]
    remarks: list[str]
    list_: Path | None
    """Where all of them are named."""


class Stays(No):
    """It failed, and something of it is still there."""


class _Stands(NamedTuple):
    """The version of a file that stands somewhere."""

    mode: str
    oid: str
    cut: bool
    from_: str
    rest: str = ""
    """The number of what is left of it if something was cut out. Older tables have none."""

    @property
    def is_(self) -> str:
        """The number that its content must have."""
        return self.rest if self.cut else self.oid


# --- what the copy says ---------------------------------------------------------------------------------------------------


class _Copy:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.unread: list[str] = []
        """Why a table could not be read. One that is broken keeps no other piece back."""
        if not (root / "pieces").is_dir():
            raise No(f"There is no copy in {root}.")

    def find(self, project: str, name: str) -> tuple[Path, Table]:
        """The one piece with this name. `project` and `name` can be given as the list shows them, or by their end."""
        projects = {project.rstrip("/"), copies.shown(Path(project).absolute())}
        found: list[tuple[Path, Table]] = []
        for part in ("pieces", "old"):
            for at in sorted((self.root / part).rglob("*.files")):
                for table in self._tables(at, part == "pieces"):
                    repo = copies_text.unquoted(table.about["repository"])
                    if any(
                        f"/{repo}".endswith(f"/{one}") for one in projects
                    ) and self._is(name, at, table):
                        found.append((at, table))
        repos = {table.about["repository"] for _, table in found}
        if len(found) == 1:
            at, table = found[0]
            # Only the top of it was read so far.
            return at, self.table(at) if self._text(at)[:3] != "old" else table
        if not found:
            text = f"No piece of a project {project} is called {name}. {copies_text.LIST} in {self.root} has the names."
            if self.unread:
                text += f"\n{copies_text.many(len(self.unread), 'table')} could not be read:"
                text += "".join(f"\n  {one}" for one in self.unread[:_MOST])
            raise No(text)
        rows = [
            f"  {table.about['repository']}  {table.about['kind']} {table.about['name']}  "
            + (
                table.about["commit"][:12]
                if table.about["kind"] == OLD
                else self._text(at)
            )
            for at, table in found
        ]
        say = "the last part of its line in place of the name"
        say = say if len(repos) == 1 else "more of the project's folder"
        raise No(
            f"{len(found)} pieces have this name. Give {say}:\n"
            + "\n".join(rows[:_MOST])
        )

    def _is(self, name: str, at: Path, table: Table) -> bool:
        its = copies_text.unquoted(table.about["name"])
        # A name can have had many old states in one week, and one text has them all.
        if table.about["kind"] == OLD and _COMMIT.fullmatch(name):
            if table.about["commit"].startswith(name.lower()):
                return True
        # A folder and an old state are known by their end, and any piece by its text.
        end = table.about["kind"] in (FOLDER, OLD) and its.endswith(f"/{name}")
        return end or name in (its, table.about["name"], self._text(at))

    def _text(self, at: Path) -> str:
        return str(at.relative_to(self.root).with_suffix(""))

    def _tables(self, at: Path, top: bool) -> list[Table]:
        try:
            found = _tables(at, _top(at) if top else _read(at), top)
        except (No, OSError) as error:
            self.unread.append(str(error))
            return []
        whole = [one for one in found if one.about["files"]]
        self.unread += [f"{at} {_NO_END}."] * (len(whole) < len(found))
        return whole

    def table(self, at: Path) -> Table:
        found = _tables(at, _read(at))
        if len(found) != 1:
            raise No(f"{at} is no table of one piece.")
        if not found[0].about["files"]:
            raise No(f"{at} {_NO_END}.")
        return found[0]

    def lines(self, at: Path, table: Table) -> list[tuple[Path, Table]]:
        """The tables of the common line below a piece, from the server up."""
        found: list[tuple[Path, Table]] = []
        # The first part says which kind of table it is, and the last one is its name.
        place = Path(*at.relative_to(self.root).parts[1:-1])
        line, seen = table.about["line"], set[str]()
        while line:
            if not OID.fullmatch(line) or line in seen:
                raise No(f"The table {at} names no commit of the common line.")
            seen.add(line)
            its = self.root / "lines" / place / f"{line[:12]}.files"
            if not its.is_file():
                raise No(f"The copy lacks a part of the common line: {its} is gone.")
            table = self.table(its)
            if table.about["commit"] != line:
                raise No(f"{its} is not the table of {line[:12]}.")
            found.append((its, table))
            line = table.about["line"]
        return found[::-1]

    def data(self, one: _Stands, long: bool) -> tuple[Path, bytes]:
        """The content of a version, which is certainly the one that was written."""
        name = f"{one.oid}{copies.CUTS if one.cut else '.txt'}"
        at = self.root / "files" / one.oid[:2] / name
        try:
            data = _read(at)
        except OSError:
            raise No(f"The copy lacks a file that its table names: {at}.") from None
        if one.is_ and number(data, long) != one.is_:
            raise No(f"The copy is damaged: {at} is not what its name says.")
        return at, data


_COMMIT: Final = re.compile(r"[0-9a-fA-F]{7,64}")


def _read(at: Path) -> bytes:
    """A file and nothing else. Nobody follows a link out of the copy."""
    try:
        data = files.read_bytes(at)
    except HarnessError as error:
        raise OSError(f"{at}: {error.code}") from None
    if data is None:
        raise FileNotFoundError(at)
    return data


def _plain(at: Path) -> BinaryIO:
    """Open a file and nothing else, also if a link or a pipe lies there."""
    fd = os.open(at, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    if stat.S_ISREG(os.fstat(fd).st_mode):
        return open(fd, "rb")
    os.close(fd)
    raise OSError(f"{at}: not_regular")


def _top(at: Path) -> bytes:
    """What stands above the files. A piece can have a hundred thousand of them, and its name stands at the top."""
    rows: list[bytes] = []
    with _plain(at) as file:
        for row in file:
            rows.append(row)
            if row == b"\n":
                break
    return b"".join(rows)


_NO_END: Final = "has lost its end, and none of its files is left"
_KEYS: Final = (
    "form repository kind name commit tree base line lacks busy files".split()
)


def _tables(at: Path, raw: bytes, top: bool = False) -> list[Table]:
    """The tables of a file, or with `top` only what stands above the files of its first one."""
    found = copies_text.tables(raw)
    if not raw.startswith(b"form\t"):
        raise No(f"{at} is no table of a copy.")
    for one in found:
        if one.about.get("form") != str(copies.FORM):
            raise No(f"{at} is from another version of the harness. Use that one.")
        for key in _KEYS:
            one.about.setdefault(key, "")
        for key in ("commit", "tree", "base", "line"):
            if one.about[key] and not OID.fullmatch(one.about[key]):
                raise No(f"{at} has no number of Git where one belongs ({key}).")
        # So `copies` marks an old state of which Git had lost a part.
        lost = [
            file for file in one.files if (file.path, file.why) == (".", copies.LOST)
        ]
        if lost:
            one.about["lacks"] = copies.LOST
            one.files.remove(lost[0])
        if not top and not copies_text.whole([one]):
            one.about["lacks"] = (
                f"{one.about['lacks']}; {copies_text.CUT_OFF}".removeprefix("; ")
            )
        for file in one.files:
            _sound(at, file)
    return found


def _sound(at: Path, file: File) -> None:
    path = file.path
    if file.state == OUT and not file.oid:
        # A repository inside the folder has a stroke at its end, and nothing of it is here.
        path = path.removesuffix("/")
    parts = path.split("/")
    if "\0" in path or any(
        part in ("", ".", "..") or part.lower() == ".git" for part in parts
    ):
        raise No(f"{at} names a path that no piece can have: {path!r}.")
    whole = OID.fullmatch(file.oid) and file.mode in _MODES
    if not whole and (file.oid or file.state != OUT and (file.state or file.mode)):
        raise No(f"{at} says nothing sensible about {path!r}.")
    if file.state not in ("", IN, CUT, OUT) or (
        file.rest and not (file.state == CUT and OID.fullmatch(file.rest))
    ):
        raise No(f"{at} says nothing sensible about {path!r}.")


# --- what will stand where ------------------------------------------------------------------------------------------------


def _stands(one: File, from_: str) -> _Stands:
    return _Stands(one.mode, one.oid, one.state == CUT, from_, one.rest)


def _cut(one: File, more: str = "") -> Left:
    sure = "" if one.rest else ", and nobody could check the rest of the file"
    return Left(one.path, NOTE, f"{more}{one.why}{sure}")


class _Layers:
    """The files of a piece, one layer on top of the other. `stands` is what can come back, `meant` what it was."""

    def __init__(self, base: Mapping[str, _Stands]) -> None:
        self.stands: dict[str, _Stands] = dict(base)
        self.meant: dict[str, tuple[str, str]] = {}
        """Mode and number of each file that a layer has touched. Empty if it went away."""
        self.left: dict[str, Left] = {}
        self.sure = True
        """Whether `meant` has the names of all files."""

    def lay(self, files: Iterable[File], from_: str) -> dict[str, _Stands | None]:
        """Put this layer on top. The answer is what it changes: `None` for a file that goes away."""
        done: dict[str, _Stands | None] = {}
        for one in files:
            before = self.stands.get(one.path)
            self.left.pop(one.path, None)
            now: _Stands | None = _stands(one, from_)
            if one.state == OUT:
                if one.why == SAID:
                    # Nobody knows which file it was, so whatever is there stays.
                    self.left[one.path] = Left(one.path, NAMELESS, one.why)
                    self.sure = False
                    done[one.path] = before
                    continue
                if one.mode == PART and one.oid:
                    self.left[one.path] = Left(one.path, NUMBER, one.why)
                else:
                    now = before
                    what = OLDER if before else ABSENT
                    where = before.from_ if before else ""
                    self.left[one.path] = Left(one.path, what, one.why, where)
            elif one.state == CUT:
                self.left[one.path] = _cut(one)
            elif not one.oid:
                now = None
            if now:
                self.stands[one.path] = now
            else:
                self.stands.pop(one.path, None)
            self.meant[one.path] = one.mode, one.oid
            done[one.path] = now
        return done


class _Plan(NamedTuple):
    table: Table
    base: str
    layers: _Layers
    line: dict[str, _Stands | None]
    """What the commit of the common line changes, on top of the server."""
    own: dict[str, _Stands | None]
    """What the piece's own commit changes, on top of that."""
    open: dict[str, _Stands | None]
    staged: dict[str, _Stands]
    line_left: list[Left]
    own_left: list[Left]
    left: list[Left]
    """What is not as it was in the end. In one of the commits below it can be more."""
    texts: list[Path]
    """The texts of the common line."""
    long: bool
    """Whether this repository has the long numbers."""


def _plan(copy: _Copy, at: Path, table: Table, git: _Git, long: bool) -> _Plan:
    kind, base = table.about["kind"], table.about["base"]
    below = copy.lines(at, table)
    files: dict[str, list[File]] = defaultdict(list)
    for one in table.files:
        files[one.where].append(one)
    stash = kind == STASH
    own = files[UNDER] if stash else [*files[COMMITTED], *files[KEPT]]
    if odd := files.keys() - copies_text.WHERE.keys():
        raise No(f"{at} has files that this version does not know: {', '.join(odd)}.")

    layers = _Layers(_at_server(git, base))
    line: dict[str, _Stands | None] = {}
    for _, one in below:
        line |= layers.lay(one.files, LINE)
    line_left = [*layers.left.values()]
    lost = any(one.about["lacks"] for _, one in below)
    if below and layers.sure and not lost:
        _same_tree(git, base, layers, below[-1][1].about["tree"], below[-1][0], long)
    of_own = layers.lay(own, LAST)
    own_left = [one for path, one in layers.left.items() if path in of_own]
    # A stash has its number for the files that were put aside, and other pieces for those of their commits.
    of_open = layers.lay(files[KEPT] if stash else [], LAST)
    lacks = table.about["lacks"]
    lost = lost or copies.LOST in lacks or copies_text.CUT_OFF in lacks
    if table.about["tree"] and layers.sure and not lost:
        _same_tree(git, base, layers, table.about["tree"], at, long)
    of_open |= layers.lay(files[UNTRACKED] if stash else files[OPEN], LAST)
    left = [
        Left("", OTHER, one.about["lacks"]) for _, one in below if one.about["lacks"]
    ]
    left += layers.left.values()
    uncertain = [one.path for one in files[OPEN] if copies_text.unchecked(one)]
    if uncertain:
        # Replace the general warning for older readers with the affected names.
        lacks = "; ".join(
            part for part in lacks.split("; ") if part != copies_text.UNCERTAIN
        )
        left.extend(Left(path, OTHER, copies_text.UNCERTAIN) for path in uncertain)
    if lacks:
        left.append(Left("", OTHER, lacks))
    staged: dict[str, _Stands] = {}
    for one in files[STAGED]:
        say = "the version that was staged: "
        part = one.mode == PART and bool(one.oid)
        if one.state != OUT or part:
            staged[one.path] = _stands(one, "")
        if one.state == CUT:
            left.append(_cut(one, say))
        elif part:
            left.append(Left(one.path, NUMBER, say + one.why))
        elif one.state == OUT:
            left.append(Left(one.path, ABSENT, say + one.why))
    texts = [one.with_suffix(".txt") for one, _ in below]
    return _Plan(
        table,
        base,
        layers,
        line,
        of_own,
        of_open,
        staged,
        line_left,
        own_left,
        left,
        texts,
        long,
    )


def _at_server(git: _Git, base: str) -> dict[str, _Stands]:
    if not base:
        return {}
    raw = git("ls-tree", "-r", "-z", base)
    found: dict[str, _Stands] = {}
    for row in filter(None, raw.split("\0")):
        about, _, path = row.partition("\t")
        mode, _, oid = about.split(" ")
        found[path] = _Stands(mode, oid, False, SERVER)
    return found


def _rows(these: Mapping[str, tuple[str, str]], long: bool) -> str:
    """Rows for `git update-index`. A file without a number goes away."""
    none = "0" * (64 if long else 40)
    return "".join(
        f"{mode} {oid}\t{path}\0" if oid else f"0 {none}\t{path}\0"
        for path, (mode, oid) in these.items()
    )


def _same_tree(
    git: _Git, base: str, layers: _Layers, tree: str, at: Path, long: bool
) -> None:
    """Refuse a piece whose files don't give the number that Git had for all of them. This counts for what the files were, so
    it is also sure of a piece that lacks some. Nothing of this is written into the clone."""
    how = ("rev-parse", "--path-format=absolute", "--git-path", "objects")
    store = git(*how)
    with tempfile.TemporaryDirectory(prefix="harness-copies-") as own:
        (Path(own) / "objects").mkdir()
        env = {
            "GIT_INDEX_FILE": f"{own}/index",
            "GIT_OBJECT_DIRECTORY": f"{own}/objects",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": f'"{store}"' if ":" in store else store,
        }
        git("read-tree", base or "--empty", env=env)
        git(*_INDEX, data=_rows(layers.meant, long), env=env)
        found = git("write-tree", "--missing-ok", env=env)
    if found != tree:
        raise No(
            f"The table {at} does not give the files that Git had. Nothing was written."
        )


_INDEX: Final = ("update-index", "-z", "--index-info")
"""Told in this way, Git lets a file take the place of a folder and the other way round, in any order."""


# --- into the clone -------------------------------------------------------------------------------------------------------


class _Git:
    """Git in a clone that belongs to somebody. It starts nothing that is set up there, such as a hook or a filter, and asks
    no other machine."""

    def __init__(self, clone: Path) -> None:
        self.clone = clone
        self._env: dict[str, str] = {}
        self.calm(clone, files=False)

    def calm(self, at: Path, *, files: bool) -> None:
        """Look up in this folder what is set up. With `files` that is also what Git would start for the files in it."""
        try:
            env = calm_git.environment(at, _NOT_THEIRS, files=files)
        except HarnessError as error:
            raise No(f"Git can't say what is set up in {at}: {error.code}.") from None
        # `run_git` has the rest, and who makes a commit here is always the same.
        ours = {key: value for key, value in env.items() if key.startswith("GIT_")}
        for key in [*ours]:
            if key.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_")):
                del ours[key]
        self._env = ours | _ALONE

    def __call__(
        self,
        *args: str,
        at: Path | None = None,
        data: str | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
    ) -> str:
        env = {**self._env, **(env or {})}
        return run_git(at or self.clone, *args, data=data, env=env, check=check)


def back(
    config: paths.HarnessPaths,
    project: str,
    name: str,
    to: Path,
    *,
    repo: Path | None = None,
    from_: Path | None = None,
    branch: str = "",
) -> Back:
    """Bring this piece back into the new folder `to`."""
    copy = _Copy(from_.absolute() if from_ else copies.folder(config))
    at, table = copy.find(project, name)
    folder = _new(to, copy.root)
    clone, long = _clone(repo, table)
    git = _Git(clone)
    branch = branch or _name(table)
    _free(git, branch)
    with stopping.listening() as stop:
        plan = _plan(copy, at, table, git, long)
        made = _Made(git, folder, branch, stop.look)
        try:
            done = made.all(copy, at, plan)
        except BaseException as error:
            made.away()
            if made.mine and os.path.lexists(folder):
                raise Stays(f"{error} {folder} could not be taken away.") from error
            # Ctrl-C reaches Git too, and what it says then is not the reason.
            stop.look()
            raise
    if copy.unread:
        said = copies_text.many(len(copy.unread), "table")
        done.remarks.append(f"{said} of the copy could not be read: {copy.unread[0]}")
    return done


def _new(to: Path, root: Path) -> Path:
    """The new folder, with every link on the way to it resolved."""
    to = Path(os.path.abspath(to))
    if os.path.lexists(to):
        raise No(f"{to} is there already. Name a new folder with --to.")
    above = to.parent.resolve()
    if not above.is_dir():
        raise No(f"There is no folder {to.parent}.")
    if copies.in_repository(above):
        raise No(f"{to} would lie in a repository. Name a folder beside it with --to.")
    if above.is_relative_to(root.resolve()):
        raise No(f"{to} would lie in the copy. Name another folder with --to.")
    return above / to.name


def _clone(repo: Path | None, table: Table) -> tuple[Path, bool]:
    """The main folder of the clone, and whether it has the long numbers."""
    name = copies_text.unquoted(table.about["repository"])
    at = repo or Path(name).expanduser()
    say = f"Clone {name} from its server and name the clone with --repo."
    try:
        if not at.is_dir():
            raise No("")
        how = ("rev-parse", "--path-format=absolute", "--git-common-dir")
        said = run_git(at, *how, "--show-object-format", env=_ALONE)
    except No:
        raise No(f"There is no repository in {at}. {say}") from None
    git, _, form = said.rpartition("\n")
    main, long = Path(git), form == "sha256"
    main = main.parent if main.name == ".git" else main
    base = table.about["base"]
    numbers = [base, *(one.oid for one in table.files)]
    if any(len(one) != (64 if long else 40) for one in numbers if one):
        raise No(f"{at} numbers its files in another way than {name}. {say}")
    here = ("rev-parse", "-q", "--verify", f"{base}^{{commit}}")
    if base and not run_git(main, *here, env=_ALONE, check=False):
        raise No(
            f"{at} lacks the commit of the server on which this piece stands: {base}. Fetch it there first."
        )
    return main, long


def _name(table: Table) -> str:
    """The branch that a piece comes back on, if nobody names one."""
    name, kind = copies_text.unquoted(table.about["name"]), table.about["kind"]
    if kind == FOLDER:
        return f"back/{copies_text.slug(name.rpartition('/')[2]) or 'folder'}"
    if kind == STASH:
        return f"back/stash-{name}"
    return f"back/{name.removeprefix('refs/')}" if kind == OLD else name


def _free(git: _Git, branch: str, made: _Made | None = None) -> None:
    """Refuse a branch that somebody has. After it was made this is asked once more, because somebody else can have begun the
    same one at that moment: whoever looks after he has written sees the other."""
    say = "Name another one with --branch."
    # Git gives another name back for one such as `@{-1}`.
    if git("check-ref-format", "--branch", branch, check=False) != branch:
        raise No(f"{branch!r} is no name for a branch. {say}")
    raw = git("for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads")
    there = [
        one for one in raw.splitlines() if not (made and made.named) or one != branch
    ]
    # One without a commit has no name yet. Only the folder says that somebody works on it.
    begins = "branch refs/heads/"
    for row in git("worktree", "list", "--porcelain", "-z").split("\0\0"):
        at, *about = row.split("\0")
        if made is None or at != f"worktree {made.folder}":
            there += [one[len(begins) :] for one in about if one.startswith(begins)]
    # A Mac takes `Work` and `work` for the same.
    for one in there:
        two = sorted((one.casefold(), branch.casefold()), key=len)
        if two[0] == two[1] or two[1].startswith(f"{two[0]}/"):
            raise No(f"{git.clone} has a branch {one} already. {say}")


def _laid(plan: _Plan) -> dict[str, _Stands | None]:
    """What the open files change. Of the others an older version stands there already, and of a repository inside this one
    nothing is here."""
    stay = (OLDER, ABSENT, NUMBER, NAMELESS)
    left = plan.layers.left
    return {
        path: one
        for path, one in plan.open.items()
        if path not in left or left[path].what not in stay
    }


class _Made:
    """What one call makes in the clone and beside it, and how that goes away again if something is in the way."""

    def __init__(
        self, git: _Git, folder: Path, branch: str, look: Callable[[], None]
    ) -> None:
        self._git, self.folder, self.branch = git, folder, branch
        self.look = look
        self.mine = False
        self.commit = ""
        self.named = False
        self._bits: bool | None = None

    def git(
        self,
        *args: str,
        at: Path | None = None,
        data: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> str:
        self.look()
        return self._git(*args, at=at, data=data, env=env)

    def all(self, copy: _Copy, at: Path, plan: _Plan) -> Back:
        layers = (plan.line, plan.own, plan.staged)
        wanted = [one for layer in layers for one in layer.values() if one]
        # Everything is looked at before the first thing is written.
        found: dict[_Stands, Path] = {}
        for one in (*wanted, *filter(None, plan.open.values())):
            if one.mode != PART and one.from_ != SERVER and one not in found:
                self.look()
                found[one], _ = copy.data(one, plan.long)
        numbers = self._blobs({one: found[one] for one in wanted if one in found})
        self._commits(at, plan, numbers)
        self._folder()
        by_program = self._by_program(plan)
        self._open(copy, plan)
        staged = {
            path: (one.mode, numbers.get(one, one.oid))
            for path, one in plan.staged.items()
        }
        if staged:
            self.git(*_INDEX, at=self.folder, data=_rows(staged, plan.long))
        other, said = self._as_it_should(copy, plan)
        left = [*plan.left, *other]
        list_ = self._list(left)
        self._name()
        _free(self._git, self.branch, self)
        said = [*_remarks(plan.table), *by_program, *said]
        return Back(self.folder, self.branch, self.commit, left, said, list_)

    def _blobs(self, these: Mapping[_Stands, Path]) -> dict[_Stands, str]:
        """Give Git the content of these files, as it is. The answer is its number for each."""
        whole = [*these.items()]
        if not whole:
            return {}
        if any("\n" in str(at) for _, at in whole):
            raise No("The folder of the copy has a line break in its name.")
        how = ("hash-object", "-w", "--no-filters", "--stdin-paths")
        said = self.git(*how, data="".join(f"{at}\n" for _, at in whole)).split("\n")
        found = {one: oid for (one, _), oid in zip(whole, said, strict=True)}
        for one, oid in found.items():
            if one.is_ and one.is_ != oid:
                raise No("A file of the copy changed at this moment. Try again.")
        return found

    def _commits(self, at: Path, plan: _Plan, numbers: Mapping[_Stands, str]) -> None:
        """One commit for the common line, if there is one, and one for the piece's own."""
        self.commit = plan.base
        with tempfile.TemporaryDirectory(prefix="harness-copies-") as own:
            env = {"GIT_INDEX_FILE": f"{own}/index"}
            self.git("read-tree", plan.base or "--empty", env=env)
            about = plan.table.about
            for changes, text, left in (
                (plan.line, _line_text(plan), plan.line_left),
                (plan.own, _own_text(at, about), plan.own_left),
            ):
                if not changes:
                    continue
                rows = {
                    path: (one.mode, numbers.get(one, one.oid)) if one else ("", "")
                    for path, one in changes.items()
                }
                self.git(*_INDEX, data=_rows(rows, plan.long), env=env)
                tree = self.git("write-tree", env=env)
                on = ("-p", self.commit) if self.commit else ()
                text = f"{text}\n{told(left, len(left))}" if left else text
                self.commit = self.git(*_OWN, "commit-tree", tree, *on, data=text)

    def _folder(self) -> None:
        self.look()
        self.folder.mkdir()
        self.mine = True
        # A piece without a commit begins on an empty one, which no name leads to in the end.
        begin = self.commit or self.git(
            *(*_OWN, "commit-tree", self.git("mktree", data=""), "-m", "Nothing yet")
        )
        add = ("worktree", "add", "--quiet", "--detach", "--no-checkout")
        self.git(*add, str(self.folder), begin)
        # Other settings can count in there than in the clone, and they are known only now.
        self._git.calm(self.folder, files=True)
        if not self.commit:
            ref = f"refs/heads/{self.branch}"
            self.git("symbolic-ref", "HEAD", ref, at=self.folder)
            return
        how = ("read-tree", "--reset", "-u", "--no-sparse-checkout", "HEAD")
        self.git(*how, at=self.folder)

    def _by_program(self, plan: _Plan) -> list[str]:
        """What is said of the files that a program of the clone would have written in another way, such as Git LFS."""
        if not self.commit:
            return []
        asked = ("config", "-z", "--get-regexp", r"^filter\..*\.(smudge|process)$")
        said = self._git(*asked, at=self.folder, check=False).split("\0")
        # It also says what we have switched off, and that is empty.
        rows = (one.partition("\n") for one in said)
        names = {key[7:].rpartition(".")[0] for key, _, value in rows if value}
        if not names:
            return []
        ask = ("check-attr", "--stdin", "-z", "filter")
        paths = self.git("ls-files", "-z", at=self.folder)
        found = self.git(*ask, at=self.folder, data=paths).split("\0")
        laid = _laid(plan)
        its = [
            name
            for path, name in zip(found[::3], found[2::3], strict=False)
            if name in names and path not in laid
        ]
        if not its:
            return []
        files = copies_text.many(len(its), "file")
        verb = "goes" if len(its) == 1 else "go"
        return [
            f"{files} {verb} through a program of this clone ({', '.join(sorted({*its}))}) when Git writes them. It was not started: what "
            "lies there is what the commit has. Check the filter and keep the originals before asking Git to rewrite a file."
        ]

    def _open(self, copy: _Copy, plan: _Plan) -> None:
        """The files that were in no commit, as they lay in the folder. Git has no hand in it, so no setting changes them."""
        these = _laid(plan)
        # A file can take the place of a folder, and a folder that of a file.
        for path in sorted(these, key=lambda one: one.count("/"), reverse=True):
            self._clear(path)
        for path, one in these.items():
            if one:
                self.look()
                _, data = copy.data(one, plan.long)
                self._lay(path, one.mode, data)

    def _below_link(self, path: str) -> bool:
        above = (self.folder / path).relative_to(self.folder).parents
        return any((self.folder / one).is_symlink() for one in above if one.parts)

    def _clear(self, path: str) -> None:
        if self._below_link(path):
            return
        at = self.folder / path
        try:
            at.unlink()
        except FileNotFoundError, NotADirectoryError:
            return
        except (IsADirectoryError, PermissionError) as error:
            try:
                # Git makes an empty one for a repository inside this one.
                at.rmdir()
            except OSError:
                raise No(f"A folder lies in the place of {path!r}.") from error
        for above in at.relative_to(self.folder).parents:
            if above.parts:
                with suppress(OSError):
                    (self.folder / above).rmdir()

    def _lay(self, path: str, mode: str, data: bytes) -> None:
        if self._below_link(path):
            raise No(f"The piece has a file below a link: {path!r}.")
        at = self.folder / path
        at.parent.mkdir(parents=True, exist_ok=True)
        if mode == LINK:
            os.symlink(data, os.fsencode(at))
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(at, flags, 0o777 if mode == "100755" else 0o666)
        with open(fd, "wb") as file:
            file.write(data)

    def _as_it_should(self, copy: _Copy, plan: _Plan) -> tuple[list[Left], list[str]]:
        """Read all that lies there once more. Whatever went another way than it should, such as two names that this disk takes
        for one, it does not count as back. The second answer is what is said of files that are as the project wants them."""
        how = ("--porcelain", "-z", "-uall", "--no-renames", "--ignore-submodules=all")
        said = self.git("status", *how, at=self.folder).split("\0")
        stands, laid = plan.layers.stands, _laid(plan)
        odd = {row[3:] for row in said if row}
        odd -= stands.keys() | plan.open.keys() | plan.staged.keys()
        odd |= {path for path, one in laid.items() if not one and self._is_file(path)}
        others: dict[str, str] = {}
        bits = 0
        for path, one in stands.items():
            if one.mode == PART:
                continue
            self.look()
            # Older tables don't have the number of what is left of a file.
            its = one.is_ or number(copy.data(one, plan.long)[1], plan.long)
            found, bit = self._lies(path, one.mode, plan.long)
            if found != its:
                # Only of a file of a commit has Git written what the project wants.
                if not found or one.mode == LINK or path in laid:
                    odd.add(path)
                    continue
                others[path] = its
            if not bit and self._keeps_bits():
                odd.add(path)
            else:
                bits += not bit
        ends = self._for_git(others)
        odd |= others.keys() - ends
        why = "it does not lie in the folder as it should"
        left = [Left(path, OTHER, why) for path in sorted(odd)]
        return left, _by_rule(len(ends - odd), bits)

    def _is_file(self, path: str) -> bool:
        at = self.folder / path
        return os.path.lexists(at) and (at.is_symlink() or not at.is_dir())

    def _lies(self, path: str, mode: str, long: bool) -> tuple[str, bool]:
        """The number of what lies there, and whether it can be run just as it should. No number if it is of another kind."""
        at = self.folder / path
        try:
            if mode == LINK:
                return number(os.readlink(os.fsencode(at)), long), True
            with _plain(at) as file:
                runs = bool(os.fstat(file.fileno()).st_mode & stat.S_IXUSR)
                return number(file.read(), long), runs == (mode == "100755")
        except OSError:
            return "", True

    def _for_git(self, these: Mapping[str, str]) -> set[str]:
        """Those that are the same for Git, because it was told to write them with other line ends or in another encoding. It is
        asked what it would make of each now, by the rules of the commit and not of an open `.gitattributes`."""
        if not these:
            return set()
        ask, rules = ("hash-object", "--stdin-paths"), {"GIT_ATTR_SOURCE": self.commit}
        paths = "".join(f"{copies_text.quoted(path)}\n" for path in these)
        said = self.git(*ask, at=self.folder, data=paths, env=rules).split("\n")
        pairs = zip(these.items(), said, strict=True)
        return {path for (path, its), found in pairs if found == its}

    def _keeps_bits(self) -> bool:
        """Whether this disk knows which files can be run. Git tries it in the same way."""
        if self._bits is None:
            at = self.folder / ".git"
            mode = at.stat().st_mode
            try:
                at.chmod(mode ^ stat.S_IXUSR)
                self._bits = at.stat().st_mode != mode
                at.chmod(mode)
            except OSError:
                self._bits = False
        return self._bits

    def _list(self, left: Sequence[Left]) -> Path | None:
        if not left:
            return None
        how = ("rev-parse", "--path-format=absolute", "--git-path", LIST)
        at = Path(self.git(*how, at=self.folder))
        at.write_text(told(left, len(left)), errors="surrogateescape")
        return at

    def _name(self) -> None:
        """The branch comes last. Before that nobody sees anything of all this."""
        if not self.commit:
            return
        ref = f"refs/heads/{self.branch}"
        self.git("update-ref", ref, self.commit, "0" * len(self.commit))
        self.named = True
        self.git("symbolic-ref", "HEAD", ref, at=self.folder)

    def away(self) -> None:
        """Take away what this call made, and nothing else."""
        if self.mine:
            remove = ("worktree", "remove", "--force", "--force", str(self.folder))
            self._git(*remove, check=False)
            shutil.rmtree(self.folder, ignore_errors=True)
            how = ("rev-parse", "--path-format=absolute", "--git-common-dir")
            for one in (Path(self._git(*how)) / "worktrees").glob("*/gitdir"):
                with suppress(OSError):
                    its = os.fsdecode(one.read_bytes()).removesuffix("\n")
                    if its == str(self.folder / ".git"):
                        shutil.rmtree(one.parent)
        if self.named:
            ref = f"refs/heads/{self.branch}"
            self._git("update-ref", "-d", ref, self.commit, check=False)


# --- what is said ---------------------------------------------------------------------------------------------------------


def _own_text(at: Path, about: Mapping[str, str]) -> str:
    """The message of the commit that holds what the piece's commits had."""
    text = f"Brought back from the copy: {about['name']}\n\n"
    text += f"The files as {about['kind']} {about['name']} had them at {about['commit'][:12]}, in one commit.\n"
    if about["kind"] == STASH:
        text = f"Brought back from the copy: below stash {about['name']}\n\nThe files of the commits that it was made on, in one commit.\n"
    said = about.get("subject", "")
    with suppress(OSError):
        whole = _read(at.with_suffix(".txt")).decode(errors="surrogateescape")
        said = said or copies_text.messages(whole)
    return text + (f"\nWhat its commits said:\n\n{said}\n" if said else "")


def _line_text(plan: _Plan) -> str:
    names = "".join(f"  {one.parent.name}/{one.name}\n" for one in plan.texts)
    return (
        "Brought back from the copy: what many branches share\n\n"
        "The files of the commits on which this and other pieces stand and that the server lacked, in one commit. What they\n"
        f"said is in the copy, in the folder lines/:\n\n{names}"
    )


def _by_rule(ends: int, bits: int) -> list[str]:
    said: list[str] = []
    if ends:
        verb = "has" if ends == 1 else "have"
        said.append(
            f"{copies_text.many(ends, 'file')} {verb} other line ends or another encoding than in the commit, because the attributes of "
            "the project or of this clone want it. For Git nothing is changed."
        )
    if bits:
        verb = "is" if bits == 1 else "are"
        said.append(
            f"This disk does not know which files can be run. {copies_text.many(bits, 'file')} {verb} not as before in this."
        )
    return said


def _remarks(table: Table) -> list[str]:
    said: list[str] = []
    if table.about["busy"]:
        said.append(
            f"It was in the middle of {table.about['busy']} when it was copied. Git has no record of that operation here."
        )
    if table.about["kind"] == STASH:
        said.append("What was in the stash lies in the folder as open files.")
    return said


_TITLES: Final = {
    OTHER: "NOT AS IT WAS",
    ABSENT: "NOT THERE. The copy lacks them, and nothing older is known",
    NOTE: "A PASSWORD OR KEY IS CUT OUT. A note stands in its place, and the rest is as it was",
    NUMBER: "ONLY THE NUMBER OF THE COMMIT. These are repositories of their own",
    NAMELESS: "ITS NAME WAS LEFT OUT. If the server has the file, the server's version lies there",
}


def told(left: Sequence[Left], most: int = _MOST) -> str:
    """What is not as it was, the older versions first: they look right and are not."""
    groups: dict[str, list[str]] = {}
    for one in sorted(left, key=lambda one: (one.what != OLDER, one.what, one.from_)):
        title = _TITLES.get(one.what, "")
        if one.what == OLDER:
            title = f"OLDER VERSION {one.from_.upper()}. The copy lacks the one that belongs there"
        path = f"{copies_text.quoted(one.path)}  ({one.why})" if one.path else one.why
        groups.setdefault(title, []).append(path)
    text = ""
    for title, these in groups.items():
        text += f"\n{title}:\n" + "".join(f"  {one}\n" for one in these[:most])
        if len(these) > most:
            text += f"  and {len(these) - most:,} more\n"
    return text.removeprefix("\n")


def summary(done: Back) -> str:
    where = f"in {done.folder}, on the branch {done.branch}"
    if not done.left:
        text = f"Everything is back, {where}.\n"
    else:
        # What a table lacks as a whole has no path.
        n = len({one.path for one in done.left if one.path})
        what = copies_text.many(n, "file") if n else "the result"
        text = f"NOT EVERYTHING IS BACK. Check {what} {where}.\n\n"
        text += f"{told(done.left)}\nDetails: {done.list_}\n"
    return text + "".join(f"\n{one}\n" for one in done.remarks)
