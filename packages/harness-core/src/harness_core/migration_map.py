"""The one map of a repository's migrations: what the published lines, every branch and every worktree hold now.

It shows and warns. It never stops, refuses or locks anybody.

Git is asked five times, whatever the number of branches. What a file says is kept by its Git ID, so a second look reads
only what is new. A worktree is read from its folder, without Git: files that are in no commit yet belong to the map."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import time
import warnings
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    locks,
    migration_view,
    parity,
    paths,
    radar,
    sensors,
    t3_runs,
    work,
    work_scope,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak.git import object_batch
from harness_core.leak.repository import lines

type Row = dict[str, Any]
# Number, name, content and parents. A migration has several of these while it is being written.
type State = tuple[str, str, str, tuple[str, ...]]
READER: Final = f"1-{sys.version_info.major}.{sys.version_info.minor}"
"""What a file says depends on these rules and on the Python that takes it apart. Raise it with the rules."""
DROPPED_S: Final = 3 * 86_400
_HEADS: Final = "refs/heads/"
_LACKING: Final = "Git does not have it"
_ERRORS: Final = (HarnessError, OSError, ValueError, KeyError, sqlite3.Error)


@dataclass(frozen=True)
class Settings:
    """The ``[migrations]`` table. Without it nothing is a placeholder, and the lines are looked for."""

    live: str = ""
    qa: str = ""
    placeholder: str = ""
    placeholder_digits: tuple[int, int] = (0, 0)
    folders: tuple[str, ...] = ()

    def is_placeholder(self, number: str) -> bool:
        low, high = self.placeholder_digits
        return (
            bool(self.placeholder)
            and number.isdecimal()
            and number.startswith(self.placeholder)
            and low <= len(number) <= high
        )


def _path(value: object) -> bool:
    return (
        isinstance(value, str)
        and re.fullmatch(r"[\w.+-]+(?:/[\w.+-]+)*", value, re.ASCII) is not None
        and ".." not in value
    )


def _items(value: object) -> list[Any]:
    return cast(list[Any], value) if isinstance(value, list) else []


def validate(raw: Mapping[str, Any]) -> Settings:
    """Only a table this build fully understands is accepted. An unknown key is refused, never ignored."""

    def fits(key: str, value: Any) -> bool:
        items = _items(value)
        match key:
            case "live" | "qa":
                return _path(value) and "/" in value
            case "folders":
                return bool(items) and all(map(_path, items))
            case "placeholder":
                return isinstance(value, str) and value.isdecimal() and len(value) < 4
            case "placeholder_digits":
                whole = [type(v) for v in items] == [int, int]
                return whole and 1 <= items[0] <= items[1] <= 9
            case _:
                return False

    wrong = [key for key, value in raw.items() if not fits(key, value)]
    if not wrong and ("placeholder" in raw) != ("placeholder_digits" in raw):
        wrong = ["placeholder", "placeholder_digits"]
    if wrong:
        raise HarnessError(
            "workspace_policy_invalid", detail={"key": f"migrations.{wrong[0]}"}
        )
    values: Row = {
        key: tuple(cast(list[Any], value)) if isinstance(value, list) else value
        for key, value in raw.items()
    }
    return Settings(**values)


class Facts(NamedTuple):
    """What one file says."""

    number: str
    parents: tuple[str, ...]
    # The content without comments, docstrings, its own number and its parents.
    logic: str
    # Whether it does anything. Two empty ones are not the same migration.
    acts: bool
    tables: tuple[str, ...]
    functions: tuple[str, ...]
    problem: str


_FIRST: Final = frozenset(
    "create_table drop_table add_column drop_column alter_column batch_alter_table table Table".split()
)
_SECOND: Final = frozenset(
    "create_index create_unique_constraint create_check_constraint create_primary_key create_foreign_key"
    " create_exclude_constraint drop_constraint drop_index".split()
)
_NAME: Final = r"([\w.\"$]+|[{%][^\s;(]*)"
_TABLE: Final = re.compile(
    r"\b(?:ALTER\s+TABLE(?:\s+IF\s+EXISTS)?(?:\s+ONLY)?"
    r"|CREATE\s+(?:UNLOGGED\s+)?TABLE(?:\s+IF\s+NOT\s+EXISTS)?|DROP\s+TABLE(?:\s+IF\s+EXISTS)?"
    r"|TRUNCATE(?:\s+TABLE)?(?:\s+ONLY)?|INSERT\s+INTO|DELETE\s+FROM(?:\s+ONLY)?"
    r"|UPDATE(?:\s+ONLY)?(?=\s+[^\s;]+(?:\s+(?:AS\s+)?\w+)?\s+SET\b)"
    r"|CREATE\s+(?:UNIQUE\s+)?INDEX\b[^;(]*?\sON(?:\s+ONLY)?"
    r"|CREATE\s+(?:OR\s+REPLACE\s+)?(?:CONSTRAINT\s+)?TRIGGER\b[^;]*?\sON"
    r"|(?:CREATE|ALTER|DROP)\s+POLICY\b[^;(]*?\sON)\s+" + _NAME,
    re.I,
)
_TEMPORARY: Final = re.compile(
    r"\bCREATE\s+(?:LOCAL\s+)?TEMP(?:ORARY)?\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    + _NAME,
    re.I,
)
_FUNCTION: Final = re.compile(
    r"\b(?:CREATE(?:\s+OR\s+REPLACE)?|ALTER|DROP)\s+(?:FUNCTION|PROCEDURE|(?:MATERIALIZED\s+)?VIEW)"
    r"(?:\s+IF\s+(?:NOT\s+)?EXISTS)?\s+" + _NAME,
    re.I,
)
_SQL_COMMENT: Final = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
# The body of a function runs later. The body of a DO block runs in the migration.
_BODY: Final = re.compile(
    r"(\bDO\s+(?:LANGUAGE\s+\w+\s+)?)?(\$\w*\$)(.*?)\2", re.S | re.I
)


def _plain(names: Iterable[str]) -> set[str]:
    return {name.replace('"', "").lower().removeprefix("public.") for name in names}


def _touched(tree: ast.Module) -> tuple[set[str], set[str], bool]:
    """Tables and functions that a migration changes, and whether one has a name that is computed."""
    tables: set[str] = set()
    functions: set[str] = set()
    temporary: set[str] = set()
    computed = False
    inner: set[int] = set()
    for node in ast.walk(tree):
        text = ""
        if isinstance(node, ast.JoinedStr):
            inner.update(map(id, node.values))
            text = "".join(
                v.value if isinstance(v, ast.Constant) and type(v.value) is str else "{"
                for v in node.values
            )
        elif isinstance(node, ast.Constant) and id(node) not in inner:
            text = node.value if isinstance(node.value, str) else ""
        elif isinstance(node, ast.Call):
            call = node.func
            what = call.attr if isinstance(call, ast.Attribute) else ""
            what = call.id if isinstance(call, ast.Name) else what
            named = [k.value for k in node.keywords if k.arg == "table_name"]
            if what in _FIRST | _SECOND:
                named += node.args[what in _SECOND :][:1]
            on_op = isinstance(call, ast.Attribute) and ast.unparse(call.value) == "op"
            for value in named:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    tables.add(value.value)
                elif on_op and not isinstance(value, (ast.List, ast.Constant)):
                    computed = True
        if " " in text:
            sql = _SQL_COMMENT.sub(" ", text)
            sql = _BODY.sub(lambda m: m[1] + m[3] if m[1] else " ", sql)
            tables.update(_TABLE.findall(sql))
            functions.update(_FUNCTION.findall(sql))
            temporary.update(_TEMPORARY.findall(sql))
    found = _plain(tables) - _plain(temporary), _plain(functions)
    clear = [{n for n in names if n[:1] not in ("{", "%")} for names in found]
    return clear[0], clear[1], computed or clear != list(found)


def facts(source: bytes) -> Facts:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
    except SyntaxError, ValueError, RecursionError, MemoryError:
        mark = hashlib.sha256(source).hexdigest()[:16]
        return Facts("", (), mark, False, (), (), "it cannot be parsed")
    number, parents, problem = sensors.alembic_header(tree)
    acts = False
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            if ast.get_docstring(node, clean=False) is not None:
                node.body = node.body[1:] or [ast.Pass()]
            if isinstance(node, ast.FunctionDef) and node.name == "upgrade":
                acts = any(isinstance(n, ast.Call) for n in ast.walk(node))
    tree.body = [n for n in tree.body if not _names_itself(n)]
    tables, functions, computed = _touched(tree)
    said = ast.dump(tree)
    for sign, own in zip("#^" + "^" * len(parents), (number, *parents)):
        # Content can name its own number, in the name of a constraint for example.
        said = said.replace(own, sign) if own and len(own) > 2 else said
    if computed and not problem:
        problem = "the name of a table or function is computed"
    return Facts(
        number or "",
        parents,
        hashlib.sha256(said.encode(errors="replace")).hexdigest()[:16],
        acts,
        tuple(sorted(tables)),
        tuple(sorted(functions)),
        problem,
    )


def _names_itself(node: ast.stmt) -> bool:
    targets = node.targets if isinstance(node, ast.Assign) else []
    targets = [node.target] if isinstance(node, ast.AnnAssign) else targets
    return any(
        isinstance(t, ast.Name) and t.id in ("revision", "down_revision")
        for t in targets
    )


def number_of(revision: str) -> int | None:
    """The number of ``1170`` and ``1170_add_x``. An ID such as ``1975ea83b712`` has none."""
    found = re.fullmatch(r"([0-9]{1,8})(?:[_-].*)?", revision, re.ASCII)
    return int(found[1]) if found else None


def name_of(file: str) -> str:
    """What a file is called without its number. A name that says nothing is none."""
    name = re.sub(r"^[0-9a-f]*[0-9][0-9a-f]*(?:[_-]+|$)", "", file.removesuffix(".py"))
    return "" if name in ("migration", "") else name


@dataclass
class _Place:
    """A branch, or a worktree that is on none. With a worktree its files on disk count."""

    name: str
    commit: str
    branch: str = ""
    checkout: str = ""
    # The Git ID of each file in the commit, and now. What differs is in no commit yet, with the time of the change.
    held: dict[str, str] = field(default_factory=dict[str, str])
    files: dict[str, str] = field(default_factory=dict[str, str])
    loose: dict[str, int] = field(default_factory=dict[str, int])


class _Commit(NamedTuple):
    when: int
    parents: list[str]
    # File, the Git IDs before and the one after.
    changes: list[tuple[str, list[str], str]]


@dataclass
class _Look:
    """What is read of a repository before anything is compared."""

    repo: Path
    settings: Settings
    unread: list[str]
    # What the line means, which ref it is and where that stands.
    lines: list[tuple[str, str, str]] = field(
        default_factory=list[tuple[str, str, str]]
    )
    places: list[_Place] = field(default_factory=list[_Place])
    history: dict[str, _Commit] = field(default_factory=dict[str, _Commit])
    facts: dict[str, Facts] = field(default_factory=dict[str, Facts])
    # What this look needed. All other facts are forgotten.
    used: set[str] = field(default_factory=set[str])
    disk: Row = field(default_factory=dict[str, Any])
    cut: bool = False


def _lines(look: _Look, refs: Mapping[str, str], root: Mapping[str, str]) -> None:
    for label, wanted, guesses in (
        ("live", look.settings.live, ("origin/main", "origin/master")),
        ("QA", look.settings.qa, ("origin/qa",)),
    ):
        if wanted and parity.REMOTE + wanted not in refs:
            look.unread.append(f"{wanted}, the line for {label}, is not here")
        names = (wanted,) if wanted else guesses
        found = next((n for n in names if parity.REMOTE + n in refs), "")
        if found:
            look.lines.append((label, found, refs[parity.REMOTE + found]))
    if not look.lines:
        name = next((n for n in ("main", "master") if _HEADS + n in refs), "HEAD")
        tip = refs.get(_HEADS + name) or root.get("HEAD", "")
        look.unread.append(f"no published line here, measured against the local {name}")
        if tip.strip("0"):
            look.lines.append((f"local {name}", name, tip))


def _places(look: _Look, refs: Mapping[str, str], trees: Sequence[Row]) -> list[_Place]:
    at: dict[str, _Place] = {
        ref: _Place(ref.removeprefix(_HEADS), tip, branch=ref.removeprefix(_HEADS))
        for ref, tip in refs.items()
        if ref.startswith(_HEADS)
    }
    places = list(at.values())
    for tree in trees:
        folder, tip = str(tree["worktree"]), str(tree.get("HEAD", ""))
        if "bare" in tree:
            continue
        there = "prunable" not in tree and os.path.isdir(folder)
        place = at.get(tree.get("branch", ""))
        if place is None or place.checkout:
            if not tip.strip("0") or not there:
                continue
            place = _Place(f"folder {Path(folder).name}", tip)
            places.append(place)
        if there:
            place.checkout = folder
        else:
            look.unread.append(f"the worktree of {place.name} is not there")
    return places


def _history(look: _Look) -> dict[str, _Commit]:
    """Every commit that is on no line, and which migrations it changed. One question for all branches."""
    specs = [f":(glob)**/{a}/{b}/*.py" for a, b in sensors.MIGRATION_FOLDERS]
    specs += [f":(glob){name}/*.py" for name in look.settings.folders]
    tips = sorted({place.commit for place in look.places})
    raw = parity.read(
        look.repo,
        *("-c", "core.quotePath=false", "log", "--stdin", "--topo-order"),
        # A merge that lost a file or changed one says so only with these.
        *("--full-history", "--sparse", "-c", "--raw", "--no-renames", "--no-abbrev"),
        *("--no-color", "--no-show-signature", "--format=%H %at %P", "--", *specs),
        data=lines([*tips, *("^" + tip for _, _, tip in look.lines)]),
    )
    found: dict[str, _Commit] = {}
    changes: list[tuple[str, list[str], str]] = []
    for line in os.fsdecode(raw).splitlines():
        if not line:
            continue
        if not line.startswith(":"):
            commit, when, *parents = line.split()
            changes = []
            found[commit] = _Commit(int(when), parents, changes)
            continue
        about, _, file = line.partition("\t")
        count = len(about) - len(about.lstrip(":"))
        ids = about[count:].split()[count + 1 : 2 * count + 2]
        changes.append((file, [i for i in ids[:-1] if i.strip("0")], ids[-1]))
    return found


def _written_on(look: _Look) -> dict[str, tuple[int, str]]:
    """Which branch had a commit first, and when, by the logs of the branches.

    Whoever writes a commit has it first. Whoever merges it, or begins a branch with it, comes later.
    """
    first: dict[str, tuple[int, str]] = {}
    for place in look.places:
        if not place.branch or place.commit not in look.history:
            continue
        try:
            moves = parity.ref_moves(look.repo, _HEADS + place.branch)
        except OSError, ValueError:
            look.unread.append(f"the log of {place.name}")
            continue
        for _, commit, when in moves:
            if commit in look.history:
                first[commit] = min(
                    first.get(commit, (when, place.name)), (when, place.name)
                )
    for commit, about in look.history.items():
        if (mine := first.get(commit)) is None:
            continue
        for parent in about.parents:
            if parent in look.history:
                first[parent] = min(first.get(parent, mine), mine)
    return first


def _tree(raw: bytes, width: int) -> dict[str, str]:
    files: dict[str, str] = {}
    at = 0
    while at < len(raw):
        end = raw.index(b"\0", at)
        mode, _, name = raw[at:end].partition(b" ")
        at = end + 1 + width
        if name.endswith(b".py") and name != b"__init__.py" and mode[:3] == b"100":
            files[os.fsdecode(name)] = raw[end + 1 : at].hex()
    return files


def _on_disk(
    at: str,
    held: dict[str, str],
    before: Row | None,
    then: dict[str, str],
    texts: dict[str, bytes],
) -> tuple[dict[str, str], Row, list[str]]:
    """The Git ID of every migration in a folder. Read again is only what has changed since the last look."""
    began = time.time_ns() - 2_000_000_000
    width = next(map(len, held.values()), 40)
    files: dict[str, str] = {}
    changed: dict[str, int] = {}
    failed: list[str] = []
    with os.scandir(at) as inside:
        for entry in inside:
            name = entry.name
            if not name.endswith(".py") or name == "__init__.py":
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                changed[name] = int(info.st_mtime)
                if before and info.st_ctime_ns < before["at"]:
                    if known := before["odd"].get(name, [then.get(name)])[0]:
                        files[name] = known
                        continue
                if not stat.S_ISREG(info.st_mode):
                    failed.append(name)
                    continue
                data = Path(entry.path).read_bytes()
            except FileNotFoundError:
                continue
            except OSError:
                failed.append(name)
                continue
            made = hashlib.new("sha1" if width == 40 else "sha256")
            made.update(b"blob %d\0" % len(data) + data)
            files[name] = made.hexdigest()
            texts[files[name]] = data
    odd = {n: [oid, changed[n]] for n, oid in files.items() if held.get(n) != oid}
    return dict(sorted(files.items())), {"at": began, "odd": odd}, sorted(failed)


def _fill(look: _Look, folder: str, kept: Row) -> dict[str, dict[str, str]]:
    """Read one folder of migrations on every line, in every branch and in every worktree."""
    trees: dict[str, dict[str, str] | None] = {}
    texts: dict[str, bytes] = {}
    before: Row = kept.get("disk", {}).get(folder, {})
    looked: Row = {}
    with object_batch(look.repo) as batch:

        def tree(name: str) -> dict[str, str] | None:
            if name not in trees:
                answer = batch.request(name)
                raw = batch.whole(answer[1]) if answer else b""
                trees[name] = (
                    _tree(raw, len(next(iter(look.lines))[2]) // 2)
                    if answer and answer[0] == "tree"
                    else None
                )
            return trees[name]

        held = {
            label: tree(f"{commit}:{folder}") or {} for label, _, commit in look.lines
        }
        without: list[str] = []
        for place in look.places:
            files = tree(f"{place.commit}:{folder}")
            place.held = place.files = files or {}
            place.loose = {}
            at = f"{place.checkout}/{folder}"
            if not place.checkout or not os.path.isdir(at):
                if files is None:
                    without.append(place.name)
                continue
            last = before.get(place.checkout)
            then = tree(f"{last['commit']}:{folder}") if last else None
            try:
                disk, seen, failed = _on_disk(
                    at,
                    files or {},
                    last if then is not None else None,
                    then or {},
                    texts,
                )
            except OSError:
                look.unread.append(f"the folder of {place.name}")
                continue
            look.unread += [f"{name} in the folder of {place.name}" for name in failed]
            looked[place.checkout] = {**seen, "commit": place.commit}
            place.files = disk
            place.loose = {name: seen["odd"][name][1] for name in seen["odd"]}
        if without:
            names = migration_view.listed(without)
            look.unread.append(f"no folder {folder} on {names}")
        look.disk[folder] = looked
        new = _introduced(look, folder)
        wanted = {oid for files in held.values() for oid in files.values()}
        for place in look.places:
            wanted |= {oid for oid in place.files.values() if oid in new}
            for file in place.loose:
                # What is changed, and what it was changed from.
                wanted |= {place.files[file], place.held.get(file) or place.files[file]}
        look.used |= wanted
        for oid in sorted(wanted - look.facts.keys()):
            data = texts.get(oid)
            if data is None:
                answer = batch.request(oid)
                if answer is None or answer[0] != "blob":
                    look.facts[oid] = Facts("", (), oid, False, (), (), _LACKING)
                    look.used.discard(oid)
                    continue
                data = batch.whole(answer[1])
            look.facts[oid] = facts(data)
    return held


def _introduced(look: _Look, folder: str) -> dict[str, list[tuple[str, int]]]:
    """Which commits outside the lines brought which content. All other content is an earlier state of a line."""
    found: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for commit, about in look.history.items():
        for file, _, after in about.changes:
            if after.strip("0") and file.rpartition("/")[0] == folder:
                found[after].append((commit, about.when))
    return found


@dataclass
class _Open:
    """One state of a migration that is on no line, and who has it."""

    file: str
    ids: set[str] = field(default_factory=set[str])
    places: list[str] = field(default_factory=list[str])
    # Where it is in no commit yet.
    loose: list[str] = field(default_factory=list[str])
    written: int = 0


def _reach[T](links: Mapping[T, set[T]], start: T) -> set[T]:
    seen: set[T] = set()
    ahead = [start]
    while ahead:
        for node in links.get(ahead.pop(), ()):
            if node not in seen:
                seen.add(node)
                ahead.append(node)
    return seen


class _Folder:
    """The migrations of one folder, compared."""

    def __init__(
        self,
        look: _Look,
        folder: str,
        held: dict[str, dict[str, str]],
        first: Mapping[str, tuple[int, str]],
        people: Mapping[str, Row],
    ) -> None:
        self.look, self.folder, self.held = look, folder, held
        self.first, self.people = first, people
        self.new = _introduced(look, folder)
        # What the line means where a state is, and the Git ID of its file.
        self.line: dict[State, tuple[str, str]] = {}
        self.open: dict[State, _Open] = {}
        self.known: dict[str, State] = {}
        self.warnings: list[Row] = []
        self._read_states()
        # Which state was changed into which other one, by a commit or on disk.
        self.links: dict[State | str, set[State | str]] = defaultdict(set)
        self._read_links()
        self.groups = self._same()
        self.entries = self._entries()

    def _state(self, file: str, oid: str) -> State | None:
        said = self.look.facts[oid]
        digits = re.match("[0-9]+", file)
        number = said.number or (digits[0] if digits else "")
        if not number:
            return None
        return self.known.setdefault(
            oid, (number, name_of(file), said.logic, said.parents)
        )

    def _read_states(self) -> None:
        look = self.look
        for label, files in self.held.items():
            for file, oid in files.items():
                if state := self._state(file, oid):
                    self.line.setdefault(state, (label, oid))
                if look.facts[oid].problem.startswith("it"):
                    look.unread.append(f"{file} on the line: {look.facts[oid].problem}")
        published = {oid for files in self.held.values() for oid in files.values()}
        problems: dict[tuple[str, str], list[str]] = defaultdict(list)
        for place in look.places:
            for file, oid in place.files.items():
                loose = file in place.loose
                if oid in published or not (oid in self.new or loose):
                    continue
                state = self._state(file, oid)
                if problem := look.facts[oid].problem:
                    problems[file, problem].append(place.name)
                if state is None:
                    if not look.facts[oid].problem:
                        problems[file, "it names no number"].append(place.name)
                    continue
                if state in self.line:
                    continue
                before = place.held.get(file, "")
                if loose and before in self.new and self._state(file, before) == state:
                    # Only a comment is changed. What counts is the commit.
                    loose, oid = False, before
                about = self.open.setdefault(state, _Open(file))
                about.ids.add(oid)
                about.places.append(place.name)
                times = [when for _, when in self.new.get(oid) or []]
                if loose:
                    about.loose.append(place.name)
                    times.append(place.loose[file])
                about.written = max(about.written, *times)
        for (file, problem), names in problems.items():
            look.unread.append(f"{file} on {migration_view.listed(names)}: {problem}")

    def _read_links(self) -> None:
        def link(before: str, after: str) -> None:
            a, b = self.known.get(before, before), self.known.get(after, after)
            if a != b:
                self.links[a].add(b)

        for about in self.look.history.values():
            gone: dict[str, str] = {}
            come: dict[str, str] = {}
            for path, olds, after in about.changes:
                folder, _, file = path.rpartition("/")
                if folder != self.folder:
                    continue
                if not after.strip("0"):
                    gone.update((name_of(file), old) for old in olds)
                elif not olds:
                    come[name_of(file)] = after
                for old in olds if after.strip("0") else ():
                    link(old, after)
            for name in gone.keys() & come.keys():
                # The same file under another number.
                link(gone[name], come[name])
        for place in self.look.places:
            for file in place.loose:
                if before := place.held.get(file):
                    link(before, place.files[file])

    def _same(self) -> dict[State, int]:
        """Which states are one migration: one content, one name, or one was made of the other."""
        states = [*self.line, *self.open]
        group = {state: n for n, state in enumerate(states)}
        members = {n: [state] for state, n in group.items()}

        def join(a: State, b: State) -> None:
            old, new = group[b], group[a]
            if old != new:
                for state in members.pop(old):
                    group[state] = new
                    members[new].append(state)

        by_name: dict[str, list[State]] = defaultdict(list)
        by_logic: dict[str, State] = {}
        for state in states:
            about = self._facts(state)
            if about.acts and by_logic.setdefault(state[2], state) != state:
                join(by_logic[state[2]], state)
            if state[1]:
                by_name[state[1]].append(state)
        for state in self.open:
            for other in _reach(self.links, state):
                if isinstance(other, tuple) and other in group:
                    join(state, other)
        for named in by_name.values():
            for at, state in enumerate(named):
                for other in named[:at]:
                    if group[state] != group[other] and self._alike(state, other):
                        join(other, state)
        return group

    def _facts(self, state: State) -> Facts:
        about = self.open.get(state)
        return self.look.facts[min(about.ids) if about else self.line[state][1]]

    def _alike(self, a: State, b: State) -> bool:
        """Two files with one name are one migration, unless both say what they change and share none of it."""
        one, two = self._facts(a), self._facts(b)
        first = {*one.tables, *one.functions}
        second = {*two.tables, *two.functions}
        return not first or not second or bool(first & second)

    def _newest(self, states: list[State]) -> tuple[State | None, bool]:
        """The state that all others lead to, and whether commits prove it. Otherwise the latest one, if there is one."""
        after = {state: _reach(self.links, state) for state in states}
        last = [
            s
            for s in states
            if not any(o in after[s] and s not in after[o] for o in states if o != s)
        ]
        last.sort(key=lambda s: self.open[s].written)
        if len(last) > 1 and self.open[last[-1]].written == self.open[last[-2]].written:
            return None, False
        return last[-1], len(last) == 1

    def _owner(self, state: State) -> str:
        about = self.open[state]
        if len(about.places) == 1:
            return about.places[0]
        if about.loose:
            return about.loose[0]
        homes = [
            self.first[commit]
            for oid in about.ids
            for commit, _ in self.new.get(oid, ())
            if commit in self.first
        ]
        home = min(homes, default=(0, ""))[1]
        return home if home in about.places else ""

    def _entries(self) -> list[Row]:
        settings = self.look.settings
        published: dict[int, State] = {}
        rows: list[Row] = []
        for state, (label, _) in self.line.items():
            published.setdefault(self.groups[state], state)
            about = self._facts(state)
            rows.append(
                dict(
                    number=state[0],
                    name=state[1],
                    parents=list(state[3]),
                    where=label,
                    tables=list(about.tables),
                    functions=list(about.functions),
                    places=[],
                    group=self.groups[state],
                )
            )
        found: dict[tuple[int, str], list[State]] = defaultdict(list)
        for state in self.open:
            found[self.groups[state], state[0]].append(state)
        for (group, number), states in found.items():
            newest, proven = self._newest(states)
            shown = newest or max(states, key=lambda s: self.open[s].written)
            about = self._facts(shown)
            owner = self._owner(newest) if newest else ""
            who = self.people.get(owner, {})
            row: Row = dict(
                number=number,
                name=shown[1],
                file=self.open[shown].file,
                placeholder=settings.is_placeholder(number),
                parents=list(shown[3]),
                where="branch" if len(self.open[shown].loose) == 0 else "not committed",
                tables=list(about.tables),
                functions=list(about.functions),
                places=sorted({p for s in states for p in self.open[s].places}),
                states=len(states),
                newest=sorted(self.open[newest].places) if newest else [],
                loose=sorted({p for s in states for p in self.open[s].loose}),
                written=self.open[shown].written,
                owner=owner,
                unit=who.get("unit", ""),
                threads=who.get("threads", []),
                group=group,
            )
            row["out"] = published[group][0] if group in published else ""
            holders: list[str] = row["places"]
            rows.append(row)
            if group not in published and len(states) > 1:
                self._warn(
                    "older",
                    row,
                    places=[p for p in holders if p not in row["newest"]],
                    owner=owner,
                    proven=proven,
                    unsure=newest is None,
                    parent_only=len({s[2] for s in states}) == 1,
                    parent=shown[3],
                )
        return rows

    def _warn(self, kind: str, row: Row, *, red: bool = True, **more: Any) -> None:
        self.warnings.append(
            dict(kind=kind, red=red, number=row["number"], name=row["name"], **more)
        )

    def compare(self) -> list[Row]:
        """What does not fit together. Each one names every place it concerns."""
        rows = [row for row in self.entries if row["places"]]
        line = {r["number"]: r for r in self.entries if not r["places"]}
        out = {row["number"]: row["out"] for row in rows if row["out"]}
        for row in rows:
            if (now := row["out"]) == row["number"]:
                self._warn(
                    "changed", row, where=line[now]["where"], places=row["places"]
                )
            elif now:
                self._warn(
                    "out", row, to=now, where=line[now]["where"], places=row["places"]
                )
        still = [row for row in rows if not row["out"]]
        by_number: dict[str, list[Row]] = defaultdict(list)
        for row in still:
            by_number[row["number"]].append(row)
        for number, sides in by_number.items():
            sides = [line[number], *sides] if number in line else sides
            if len({r["group"] for r in sides}) > 1:
                self._warn(
                    "clash",
                    sides[-1],
                    sides=[dict(name=r["name"], at=_whose(r)) for r in sides],
                    places=sorted({p for r in sides for p in r["places"]}),
                )
        self._numbers(still)
        known = line.keys() | {row["number"] for row in rows}
        for row in still:
            for parent in row["parents"]:
                if parent not in known or (parent in out and parent not in line):
                    self._warn(
                        "parent",
                        row,
                        parent=parent,
                        to=out.get(parent, ""),
                        places=row["newest"] or row["places"],
                    )
        self._objects(still, line, out)
        return self.warnings

    def _numbers(self, still: list[Row]) -> None:
        """One migration under several numbers. A placeholder beside the number it was given is as it should be."""
        groups: dict[int, list[Row]] = defaultdict(list)
        for row in still:
            groups[row["group"]].append(row)
        for rows in groups.values():
            if len(rows) == 1:
                continue
            rows.sort(key=lambda r: (r["placeholder"], r["number"]))
            given = [r["number"] for r in rows if not r["placeholder"]]
            self._warn(
                "numbers",
                rows[0],
                red=len(given) != 1,
                numbers=[r["number"] for r in rows],
                at=[_whose(r) for r in rows],
                places=sorted({p for r in rows for p in r["places"]}),
            )

    def _objects(self, still: list[Row], line: Row, out: Mapping[str, str]) -> None:
        """Two migrations that write one function, or change one table, and neither knows the other."""
        up: dict[str, set[str]] = defaultdict(set)
        for row in self.entries:
            up[row["number"]].update(row["parents"])
        for number, now in out.items():
            if number not in line:
                up[number] = {now}
        above = {row["number"]: _reach(up, row["number"]) for row in still}

        def strangers(a: Row, b: Row) -> bool:
            return (
                a["group"] != b["group"]
                and a["number"] not in above[b["number"]]
                and b["number"] not in above[a["number"]]
                and not (a["owner"] and a["owner"] == b["owner"])
            )

        for kind in ("function", "table"):
            writers: dict[str, list[Row]] = defaultdict(list)
            for row in still:
                for name in row[kind + "s"]:
                    writers[name].append(row)
            published: dict[str, list[Row]] = defaultdict(list)
            for row in line.values() if kind == "function" else ():
                for name in row["functions"]:
                    published[name].append(row)
            together: dict[tuple[str, ...], tuple[list[str], list[Row]]] = {}
            for name, rows in writers.items():
                found = [a for a in rows if any(strangers(a, b) for b in rows)]
                for row in rows:
                    mine = above[row["number"]]
                    missed = [r for r in published[name] if r["number"] not in mine]
                    # One that hangs on nothing published is told about its parent.
                    if missed and mine & line.keys():
                        last = max(missed, key=lambda r: _order(r["number"]))
                        found += [r for r in (row, last) if r not in found]
                who = tuple(f"{r['number']} ({_whose(r)})" for r in found)
                if found:
                    together.setdefault(who, ([], found))[0].append(name)
            for who, (names, rows) in together.items():
                self._warn(
                    kind,
                    rows[0],
                    red=kind == "function",
                    names=sorted(names),
                    who=who,
                    places=sorted({p for r in rows for p in _owners(r)}),
                )


def _owners(row: Row) -> list[str]:
    return [row["owner"]] if row.get("owner") else row["places"]


def _whose(row: Row) -> str:
    return migration_view.listed(_owners(row)) or row["where"]


def _order(revision: str) -> tuple[int, str]:
    number = number_of(revision)
    return (-1 if number is None else number, revision)


def _dropped(entries: list[Row], here: set[str], kept: Row, now: float) -> list[Row]:
    """What a branch had at the last look and has no more. It can be meant, so it is only said."""

    def key(row: Row) -> str:
        return row["name"] or row["number"]

    rows = [r for r in entries if r["places"]]
    at = {(key(r), place) for r in rows for place in r["places"]}
    published = {key(r) for r in entries if not r["places"]}
    said = {(key(d), d["place"]): d for d in kept.get("dropped", [])}
    for row in kept.get("migrations", []):
        for place in row["places"]:
            said.setdefault(
                (key(row), place),
                dict(number=row["number"], name=row["name"], place=place, at=now),
            )
    found: list[Row] = []
    for (name, place), about in said.items():
        others = [r for r in rows if key(r) == name]
        if (
            (name, place) in at
            or name in published
            or about["at"] < now - DROPPED_S
            or (others and place not in here)
        ):
            continue
        found.append(
            {
                **about,
                "deleted": place not in here,
                "now": [
                    dict(number=r["number"], at=r["owner"] or r["places"][0])
                    for r in others
                ],
            }
        )
    return found


def _people(
    config: paths.HarnessPaths, ws: Path, repo: Path, key: str, look: _Look
) -> dict[str, Row]:
    """Which work item and which threads belong to each branch, as far as anybody wrote it down."""
    found: dict[str, Row] = {
        p.name: dict(unit="", threads=[], files={}) for p in look.places
    }
    by_branch = {p.branch: found[p.name] for p in look.places if p.branch}
    by_folder = {p.checkout: found[p.name] for p in look.places if p.checkout}
    try:
        with work.open_db(config, ws) as db:
            items: list[Any] = (
                db.execute(
                    """SELECT id, thread_id, scope_json FROM work_items
                       WHERE status NOT IN ('done', 'landed', 'closed_unverified')
                       ORDER BY updated_at, id"""
                ).fetchall()
                if db
                else []
            )
        for item in items:
            for source in work_scope.decode(item["scope_json"] or "{}").get(key, []):
                at = by_folder.get(source["checkout"]) or by_branch.get(
                    source["branch"]
                )
                if at is not None:
                    at["unit"] = item["id"]
                    if item["thread_id"]:
                        at["threads"] = [item["thread_id"]]
        claims, _ = radar.active_claims(config, ws, include_expired=True)
        for claim in claims:
            path = Path(claim.checkout, claim.path)
            if claim.checkout and sensors.migration_folder(path.as_posix()):
                for folder, at in by_folder.items():
                    if path.is_relative_to(folder):
                        at["files"].setdefault(path.name, []).append(claim.thread_id)
    except _ERRORS as exc:
        code = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        look.unread.append(f"who works where ({code})")
    for folder, threads in t3_runs.working_in(by_folder).items():
        if not by_folder[folder]["threads"]:
            by_folder[folder]["threads"] = threads
    return found


def _next(
    look: _Look, heads: list[str], rows: list[Row], slots: list[Row], kept: Row
) -> tuple[Row, Row]:
    """The next free number and what it was counted from. A placeholder never counts."""

    def counts(revision: str) -> int | None:
        number = number_of(revision)
        digits = revision[: len(str(number))] if number else revision
        return None if look.settings.is_placeholder(digits) else number

    numbers = {row["number"] for row in rows}
    if heads and all(number_of(head) is None for head in heads):
        return dict(number="", highest="", why="not numbered here"), {}
    numbers.update(
        file.rpartition("/")[2].removesuffix(".py")
        for commit in look.history.values()
        for file, _, _ in commit.changes
    )
    seen = max((n for r in numbers if (n := counts(r)) is not None), default=0)
    # A database copy can carry a number that no branch has any more. Seen under other settings, it can be a placeholder.
    rules = repr(look.settings)
    seen = max(seen, kept.get("highest", 0) if kept.get("rules") == rules else 0)
    taken = max(
        (n for s in slots if (n := counts(s["revision"])) is not None), default=0
    )
    widths = [migration_view.order(head)[0] for head in heads]
    number = str(max(seen, taken) + 1).zfill(max(widths, default=4))
    return dict(number=number, highest=seen, why=""), dict(highest=seen, rules=rules)


def _reserved(slots: list[Row], rows: list[Row]) -> list[Row]:
    """What was reserved, and what became of it. A reservation stays at its number when its migration moves on."""
    names: dict[str, Row] = {}
    for row in sorted(rows, key=lambda r: not r["places"]):
        names[row["name"] or row["number"]] = row
    found: list[Row] = []
    for slot in slots:
        if slot["status"] != "reserved":
            continue
        now = names.get(slot["slug"] or slot["revision"])
        found.append(
            dict(
                number=slot["revision"],
                name=slot["slug"],
                thread=slot["owner_thread"],
                at=slot["created_at"],
                now=dict(number=now["number"], at=_whose(now)) if now else None,
            )
        )
    return found


def _heads(folder: _Folder, label: str) -> list[str]:
    states = [
        folder.known[oid] for oid in folder.held[label].values() if oid in folder.known
    ]
    parents = {parent for state in states for parent in state[3]}
    return sorted({s[0] for s in states} - parents, key=_order)


def read(
    config: paths.HarnessPaths, ws: Path, repo: Path, *, fresh: bool = False
) -> list[Row]:
    """The maps of one repository, one for each folder of migrations. They are kept for whoever asks next.

    `fresh` forgets what was kept: which files said what, the last look and the highest number.
    """
    began = time.time()
    root = parity.store(repo)
    at = migration_view.store(config.state, root)
    key = radar.repo_key(repo, ws)
    unread: list[str] = []
    with workspace_policy.only_shows():
        settings = validate(workspace_policy.load_section(ws, "migrations"))
    doubt = workspace_policy.doubt(ws)
    look = _Look(repo, settings, unread, cut=parity.history_cut(repo))
    kept: Row = {}
    with migration_view.opened(at) as db:
        if db and not fresh:
            kept = migration_view.kept(db)
            for oid, said in db.execute(
                "SELECT oid, said FROM facts WHERE reader = ?", (READER,)
            ):
                number, up, logic, acts, tables, functions, problem = json.loads(said)
                look.facts[oid] = Facts(
                    *(number, tuple(up), logic, acts),
                    *(tuple(tables), tuple(functions), problem),
                )
    refs, _ = parity.ref_inventory(repo)
    trees = parity.worktrees(repo)
    _lines(look, refs, trees[0])
    look.places = _places(look, refs, trees)
    if look.cut:
        unread.append("the history here is cut off, so who came first can be wrong")
    look.history = _history(look)
    folders = {*settings.folders}
    for file in _listed(look):
        folders.add(file.rpartition("/")[0])
    for commit in look.history.values():
        folders.update(file.rpartition("/")[0] for file, _, _ in commit.changes)
    for name in ("/".join(pair) for pair in sensors.MIGRATION_FOLDERS):
        if any(
            p.checkout and os.path.isdir(f"{p.checkout}/{name}") for p in look.places
        ):
            folders.add(name)
    if not folders:
        return []
    first = _written_on(look)
    people = _people(config, ws, repo, key, look)
    slots = locks.list_migrations(config, ws, repo_rel=key, include_closed=True)
    maps: list[Row] = []
    before = {m["folder"]: m for m in kept.get("maps", [])}
    for name in sorted(folders):
        said = len(unread)
        held = _fill(look, name, kept)
        folder = _Folder(look, name, held, first, people)
        warnings = folder.compare()
        rows = folder.entries
        for row in rows:
            if row["places"]:
                writers = people.get(row["owner"], {}).get("files", {}).get(row["file"])
                row["threads"] = writers or row["threads"]
        last = before.get(name, {})
        heads = [_heads(folder, label) for label, _, _ in look.lines]
        free, keep = _next(look, heads[-1] if heads else [], rows, slots, last)
        maps.append(
            dict(
                repo=key,
                folder=name,
                at=began,
                lines=[
                    dict(label=label, ref=ref, commit=commit, heads=of)
                    for (label, ref, commit), of in zip(look.lines, heads, strict=True)
                ],
                next=free,
                migrations=rows,
                warnings=warnings,
                dropped=_dropped(rows, {p.name for p in look.places}, last, began),
                reserved=_reserved(slots, rows),
                places={
                    p.name: dict(
                        checkout=p.checkout,
                        branch=p.branch,
                        unit=people[p.name]["unit"],
                        threads=people[p.name]["threads"],
                    )
                    for p in look.places
                },
                unread=unread[said:],
                **keep,
            )
        )
        del unread[said:]
    for m in maps:
        m["unread"] = [*unread, *m["unread"]]
        m["seconds"] = round(time.time() - began, 2)
    problem = (
        "nobody knows which settings hold here, so this map is not kept"
        if doubt
        else _keep(config, at, look, maps, fresh)
    )
    if problem:
        for m in maps:
            m["unread"].append(problem)
    return maps


def _listed(look: _Look) -> list[str]:
    """Every migration on the line that is furthest ahead, by its path."""
    if not look.lines:
        return []
    raw = parity.read(
        look.repo, "ls-tree", "-r", "-z", "--name-only", look.lines[-1][2]
    )
    names = [os.fsdecode(name) for name in raw.split(b"\0") if name.endswith(b".py")]
    return [name for name in names if sensors.migration_folder(name)]


def _keep(
    config: paths.HarnessPaths, at: Path, look: _Look, maps: list[Row], fresh: bool
) -> str:
    """Keep the map. Whoever began to read later has the newer one, so an older one never replaces it."""
    try:
        with migration_view.writing(config.state, at) as db:
            if fresh:
                db.execute("DELETE FROM facts")
                db.execute("DELETE FROM kept WHERE name = 'maps'")
            db.executemany(
                "INSERT INTO facts(reader, oid, said) VALUES(?, ?, ?) ON CONFLICT DO NOTHING",
                [(READER, oid, json.dumps(look.facts[oid])) for oid in look.used],
            )
            db.execute(
                "DELETE FROM facts WHERE reader = ? AND oid NOT IN (SELECT value FROM json_each(?))",
                (READER, json.dumps([*look.used])),
            )
            db.execute(
                """INSERT INTO kept(name, at, said) VALUES('maps', ?, ?)
                   ON CONFLICT(name) DO UPDATE SET at = excluded.at, said = excluded.said
                   WHERE excluded.at >= kept.at""",
                (maps[0]["at"], json.dumps(dict(maps=maps, disk=look.disk))),
            )
    except _ERRORS as exc:
        code = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        return f"this map could not be kept ({code}), so the next look reads everything again"
    return ""


def of_workspace(
    config: paths.HarnessPaths, workspace: Path, *, only: str = "", fresh: bool = False
) -> list[Row]:
    """The maps of every repository of a workspace that has migrations."""
    ws = radar.canonical_workspace(workspace)
    found: list[Row] = []
    for repo in parity.members(ws):
        if only in ("", repo.name, radar.repo_key(repo, ws)):
            found += read(config, ws, repo, fresh=fresh)
    return found
