"""The one map of a repository's migrations: what the published lines, every branch and every worktree hold now.

It shows and warns. It never stops, refuses or locks anybody.

Git is asked five times, whatever the number of branches, and once more where a parent is missing. What a file says is
kept by its Git ID. In a worktree only files are looked at whose name is on no line, so a published migration that
somebody changes without a commit is not seen."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import signal
import sqlite3
import sys
import time
import warnings
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    files,
    locks,
    parity,
    paths,
    radar,
    sensors,
    t3_runs,
    work,
    work_scope,
    workspace_policy,
)
from harness_core import migration_view as view
from harness_core.errors import HarnessError
from harness_core.leak.git import object_batch
from harness_core.leak.repository import lines

type Row = dict[str, Any]
type Files = dict[str, str]
# Number, name, content and parents. A migration has several of these while it is being written.
type State = tuple[str, str, str, tuple[str, ...]]
READER: Final = f"2-{sys.version_info.major}.{sys.version_info.minor}"
"""What a file says depends on these rules and on the Python that takes it apart. Raise it with the rules."""
DROPPED_S: Final = 3 * 86_400
IDLE_S: Final = 3 * 86_400
READER_S: Final = 60
_HEADS: Final = "refs/heads/"
_LACKING: Final = "Git does not have it"
_NOBODY: Final[Row] = {"unit": "", "threads": [], "files": {}, "hand": []}
_ERRORS: Final = (HarnessError, OSError, ValueError, KeyError, sqlite3.Error)


@dataclass(frozen=True)
class Settings:
    """The ``[migrations]`` table. Without it nothing is a placeholder, and the lines are looked for."""

    live: str = ""
    qa: str = ""
    placeholder: str = ""
    placeholder_digits: tuple[int, int] = (0, 0)

    def is_placeholder(self, number: str) -> bool:
        low, high = self.placeholder_digits
        fits = number.isdecimal() and number.startswith(self.placeholder)
        return bool(self.placeholder) and fits and low <= len(number) <= high


def validate(raw: Mapping[str, Any]) -> Settings:
    """Only a table this build fully understands is accepted. An unknown key is refused, never ignored."""

    def path(value: object) -> bool:
        plain = r"(?!.*\.\.)[\w.+-]+(?:/[\w.+-]+)+"
        return isinstance(value, str) and bool(re.fullmatch(plain, value, re.ASCII))

    def listed(value: object) -> list[Any]:
        return cast(list[Any], value) if isinstance(value, list) else []

    def fits(key: str, value: Any) -> bool:
        items = listed(value)
        match key:
            case "live" | "qa":
                return path(value)
            case "placeholder":
                return isinstance(value, str) and value.isdecimal() and len(value) < 4
            case "placeholder_digits":
                whole = [type(v) for v in items] == [int, int]
                return whole and 1 <= items[0] <= items[1] <= 9
            case _:
                return False

    wrong = [key for key, value in raw.items() if not fits(key, value)]
    if not wrong and ("placeholder" in raw) != ("placeholder_digits" in raw):
        wrong = ["placeholder"]
    if wrong:
        detail = {"key": f"migrations.{wrong[0]}"}
        raise HarnessError("workspace_policy_invalid", detail=detail)
    values: Row = {k: v if isinstance(v, str) else tuple(v) for k, v in raw.items()}
    return Settings(**values)


class Facts(NamedTuple):
    """What one file says."""

    number: str
    parents: tuple[str, ...]
    # The content without comments, docstrings, number and parents.
    logic: str
    # Whether it does anything. Two empty ones are not the same migration.
    acts: bool
    tables: tuple[str, ...]
    functions: tuple[str, ...]
    # Why it cannot be read, and whether the name of a table or function is computed.
    problem: str = ""
    computed: bool = False


_FIRST: Final = frozenset(
    "create_table drop_table add_column drop_column alter_column batch_alter_table table Table".split()
)
_SECOND: Final = frozenset(
    "create_index create_unique_constraint create_check_constraint create_primary_key create_foreign_key"
    " create_exclude_constraint drop_constraint drop_index".split()
)
_NAME: Final = r"\s+([\w.\"${}%]+)"
_TABLE: Final = re.compile(
    r"\b(?:ALTER\s+TABLE(?:\s+IF\s+EXISTS)?(?:\s+ONLY)?"
    r"|CREATE\s+(?:UNLOGGED\s+)?TABLE(?:\s+IF\s+NOT\s+EXISTS)?|DROP\s+TABLE(?:\s+IF\s+EXISTS)?"
    r"|TRUNCATE(?:\s+TABLE)?(?:\s+ONLY)?|INSERT\s+INTO|DELETE\s+FROM(?:\s+ONLY)?"
    r"|UPDATE(?:\s+ONLY)?(?=\s+[^\s;]+(?:\s+(?:AS\s+)?\w+)?\s+SET\b)"
    r"|CREATE\s+(?:UNIQUE\s+)?INDEX\b[^;(]*?\sON(?:\s+ONLY)?"
    r"|CREATE\s+(?:OR\s+REPLACE\s+)?(?:CONSTRAINT\s+)?TRIGGER\b[^;]*?\sON"
    r"|(?:CREATE|ALTER|DROP)\s+POLICY\b[^;(]*?\sON)" + _NAME,
    re.I,
)
_FUNCTION: Final = re.compile(
    r"\b(?:CREATE(?:\s+OR\s+REPLACE)?|ALTER|DROP)\s+(?:FUNCTION|PROCEDURE|(?:MATERIALIZED\s+)?VIEW)"
    r"(?:\s+IF\s+(?:NOT\s+)?EXISTS)?" + _NAME,
    re.I,
)
_SQL_COMMENT: Final = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
# The body of a function runs later. The body of a DO block runs in the migration.
_BODY: Final = re.compile(
    r"(\bDO\s+(?:LANGUAGE\s+\w+\s+)?)?(\$\w*\$)(.*?)\2", re.S | re.I
)


def _touched(tree: ast.Module) -> tuple[set[str], set[str], bool]:
    """Tables and functions that a migration changes, and whether one has a name that is computed."""
    tables: set[str] = set()
    functions: set[str] = set()
    inner: set[int] = set()
    for node in ast.walk(tree):
        text = ""
        if isinstance(node, ast.JoinedStr):
            inner.update(map(id, node.values))
            parts = [
                v.value if isinstance(v, ast.Constant) else "{" for v in node.values
            ]
            text = "".join(map(str, parts))
        elif isinstance(node, ast.Constant) and id(node) not in inner:
            text = node.value if isinstance(node.value, str) else ""
        elif isinstance(node, ast.Call):
            call = node.func
            what = call.id if isinstance(call, ast.Name) else getattr(call, "attr", "")
            named = [k.value for k in node.keywords if k.arg == "table_name"]
            if what in _FIRST | _SECOND:
                named += node.args[what in _SECOND :][:1]
            for value in named:
                if isinstance(value, ast.Constant):
                    tables.add(str(value.value))
                elif isinstance(value, (ast.Name, ast.JoinedStr, ast.BinOp)):
                    tables.add("{")
        if " " in text:
            sql = _SQL_COMMENT.sub(" ", text)
            sql = _BODY.sub(lambda m: m[1] + m[3] if m[1] else " ", sql)
            tables.update(_TABLE.findall(sql))
            functions.update(_FUNCTION.findall(sql))

    def plain(names: Iterable[str]) -> set[str]:
        return {n.replace('"', "").lower().removeprefix("public.") for n in names}

    def clear(name: str) -> bool:
        return bool(name) and not set("{}%") & set(name) and name[-1] != "."

    found = plain(tables), plain(functions)
    known = [set(filter(clear, names)) for names in found]
    return known[0], known[1], known != list(found)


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
    tree.body = [
        n for n in tree.body if sensors.alembic_name(n) not in sensors.ALEMBIC_NAMES
    ]
    tables, functions, computed = _touched(tree)
    logic = hashlib.sha256(ast.dump(tree).encode(errors="replace")).hexdigest()[:16]
    touched = tuple(sorted(tables)), tuple(sorted(functions))
    return Facts(number or "", parents, logic, acts, *touched, problem, computed)


def number_of(revision: str) -> int | None:
    """The number of ``1170`` and ``1170_add_x``. An ID such as ``1975ea83b712`` has none."""
    found = re.fullmatch(r"([0-9]{1,8})(?:[_-].*)?", revision, re.ASCII)
    return int(found[1]) if found else None


def name_of(file: str) -> str:
    """What a file is called without its number. A name that says nothing is none."""
    name = re.sub(r"^[0-9a-f]*[0-9][0-9a-f]*(?:[_-]+|$)", "", file.removesuffix(".py"))
    return "" if name == "migration" else name


def _digits(file: str) -> str:
    found = re.match("[0-9]+", file)
    return found[0] if found else ""


@dataclass
class _Place:
    """A branch, or a worktree that is on none. With a worktree its files on disk count."""

    name: str
    commit: str
    branch: str = ""
    checkout: str = ""
    # The Git ID of each file in the commit, and now. With the time of the change where it is in no commit yet.
    held: Files = field(default_factory=dict[str, str])
    files: Files = field(default_factory=dict[str, str])
    loose: dict[str, int] = field(default_factory=dict[str, int])


class _Commit(NamedTuple):
    when: int
    parents: list[str]
    # The path, the Git IDs before and the one after.
    changes: list[tuple[str, list[str], str]]


@dataclass
class _Look:
    """What is read of a repository before anything is compared, and what the last look has kept."""

    repo: Path
    settings: Settings
    unread: list[str]
    facts: dict[str, Facts]
    kept: Row
    # Of each file in a worktree that is on no line: its time, its size and its Git ID.
    disk: Row = field(default_factory=dict[str, Any])
    # Of each branch: where it stands, and when it got which commit.
    logs: Row = field(default_factory=dict[str, Any])
    # What the line means, which ref it is and where that stands. The last one is the furthest ahead.
    lines: list[tuple[str, str, str]] = field(
        default_factory=list[tuple[str, str, str]]
    )
    places: list[_Place] = field(default_factory=list[_Place])
    history: dict[str, _Commit] = field(default_factory=dict[str, _Commit])
    # What this look needed. All other facts are forgotten.
    used: set[str] = field(default_factory=set[str])


def _find_lines(look: _Look, refs: Mapping[str, str], root: Mapping[str, str]) -> None:
    for label, wanted, guesses in (
        ("live", look.settings.live, ("origin/main", "origin/master")),
        ("QA", look.settings.qa, ("origin/qa",)),
    ):
        if wanted and parity.REMOTE + wanted not in refs:
            look.unread.append(f"{wanted}, the line for {label}, is not here")
        for name in (wanted,) if wanted else guesses:
            if tip := refs.get(parity.REMOTE + name):
                look.lines.append((label, name, tip))
                break
    if not look.lines:
        name = next((n for n in ("main", "master") if _HEADS + n in refs), "HEAD")
        look.unread.append(f"no published line here, measured against the local {name}")
        tip = refs.get(_HEADS + name) or root.get("HEAD", "")
        look.lines += [(f"local {name}", name, tip)] if tip.strip("0") else []


def _find_places(look: _Look, refs: Mapping[str, str], trees: Sequence[Row]) -> None:
    at = {
        ref: _Place(ref.removeprefix(_HEADS), tip, ref.removeprefix(_HEADS))
        for ref, tip in refs.items()
        if ref.startswith(_HEADS)
    }
    look.places = list(at.values())
    for tree in trees:
        folder = str(tree["worktree"])
        there = "prunable" not in tree and os.path.isdir(folder)
        place = at.get(tree.get("branch", ""))
        if there and place and not place.checkout:
            place.checkout = folder
        elif there and tree.get("HEAD", "").strip("0"):
            # In a workspace of several repositories every worktree ends with the name of the repository.
            name = next(p for p in Path(folder).parts[::-1] if p != look.repo.name)
            taken = any(name == other.name for other in look.places)
            look.places.append(
                _Place(folder if taken else name, tree["HEAD"], checkout=folder)
            )
        elif not there:
            look.unread.append(f"the worktree {folder} is not there")


def _log(look: _Look, *asked: str, tips: Iterable[str]) -> dict[str, _Commit]:
    """Commits with their parents, and what each did to the migrations that are asked for."""
    raw = parity.read(
        look.repo,
        *("-c", "core.quotePath=false", "log", "--stdin", "--topo-order"),
        # A merge that lost a file or changed one says so only with these.
        *("--full-history", "-c", "--raw", "--no-renames", "--no-abbrev"),
        *("--no-color", "--no-show-signature", "--format=%H %at %P", *asked),
        data=lines([*tips]),
    )
    found: dict[str, _Commit] = {}
    changes: list[tuple[str, list[str], str]] = []
    for line in filter(None, os.fsdecode(raw).splitlines()):
        if line.startswith(":"):
            about, _, path = line.partition("\t")
            count = len(about) - len(about.lstrip(":"))
            ids = about[count:].split()[count + 1 : 2 * count + 2]
            changes.append(
                (
                    path,
                    [i for i in ids[:-1] if i.strip("0")],
                    ids[-1].strip("0") and ids[-1],
                )
            )
        else:
            commit, when, *parents = line.split()
            changes = []
            found[commit] = _Commit(int(when), parents, changes)
    return found


def _written_on(look: _Look) -> dict[str, tuple[int, str]]:
    """Which branch had a commit first, and when, by the logs of the branches.

    Whoever writes a commit has it first. A line that merges it has it as the second parent, and never counts.
    """
    first: dict[str, tuple[int, str]] = {}

    def note(commit: str, home: tuple[int, str]) -> None:
        if commit in look.history:
            first[commit] = min(first.get(commit, home), home)

    for place in look.places:
        if place.branch and place.commit in look.history:
            tip, moves = cast(
                tuple[str, list[tuple[str, int]]],
                look.kept.get("logs", {}).get(place.name, ("", [])),
            )
            try:
                if tip != place.commit:
                    log = parity.ref_moves(look.repo, _HEADS + place.branch)
                    moves = [(to, when) for _, to, when in log if to in look.history]
            except OSError, ValueError:
                look.unread.append(f"the log of {place.name}")
            look.logs[place.name] = [place.commit, moves]
            for commit, when in moves:
                note(commit, (when, place.name))
    for commit, about in look.history.items():
        if commit in first and about.parents:
            note(about.parents[0], first[commit])
    return first


def _tree(raw: bytes, width: int) -> Files:
    found: Files = {}
    at = 0
    while at < len(raw):
        end = raw.index(b"\0", at)
        mode, _, name = raw[at:end].partition(b" ")
        at = end + 1 + width
        if name.endswith(b".py") and name != b"__init__.py" and mode[:3] == b"100":
            found[os.fsdecode(name)] = raw[end + 1 : at].hex()
    return found


def _on_disk(
    look: _Look,
    place: _Place,
    at: Path,
    published: Collection[str],
    texts: dict[str, bytes],
) -> None:
    """What a worktree holds now. Files whose name is on a line count as they are in the commit."""
    found: Files = {}
    before: Row = look.kept.get("disk", {})
    for name in sorted(os.listdir(at)):
        if not name.endswith(".py") or name == "__init__.py":
            continue
        if name in published:
            found |= {name: place.held[name]} if name in place.held else {}
            continue
        try:
            info = (at / name).stat()
            mark = [info.st_mtime_ns, info.st_size]
            *known, oid = before.get(str(at / name), [""])
            if known != mark:
                data = (at / name).read_bytes()
                made = hashlib.sha1(b"blob %d\0" % len(data) + data)
                oid = made.hexdigest()
                texts[oid] = data
        except FileNotFoundError:
            continue
        except OSError:
            look.unread.append(f"{name} in the folder of {place.name}")
            continue
        look.disk[str(at / name)] = [*mark, oid]
        found[name] = oid
        if place.held.get(name) != oid:
            place.loose[name] = int(info.st_mtime)
    place.files = found


def _fill(look: _Look, folder: str, new: Collection[str]) -> dict[str, Files]:
    """Read one folder of migrations on every line, in every branch and in every worktree."""
    trees: dict[str, Files | None] = {}
    texts: dict[str, bytes] = {}
    with object_batch(look.repo) as batch:

        def ask(name: str, kind: str) -> bytes | None:
            answer = batch.request(name)
            raw = batch.whole(answer[1]) if answer else None
            return raw if answer and answer[0] == kind else None

        def tree(commit: str) -> Files | None:
            if commit not in trees:
                raw = ask(f"{commit}:{folder}", "tree")
                if raw is None and ask(commit, "commit") is None:
                    raise HarnessError("leak_git_failed", detail={"reason": "gone"})
                trees[commit] = None if raw is None else _tree(raw, len(commit) // 2)
            return trees[commit]

        held = {label: tree(commit) or {} for label, _, commit in look.lines}
        published = {name for found in held.values() for name in found}
        without: list[str] = []
        for place in look.places:
            place.held = place.files = tree(place.commit) or {}
            place.loose = {}
            at = Path(place.checkout, folder)
            if place.checkout and at.is_dir():
                try:
                    _on_disk(look, place, at, published, texts)
                except OSError:
                    look.unread.append(f"the folder of {place.name}")
            elif trees[place.commit] is None:
                without.append(place.name)
        if without:
            look.unread.append(f"no folder {folder} on {view.listed(without)}")
        wanted = {oid for found in held.values() for oid in found.values()}
        for place in look.places:
            wanted |= {oid for oid in place.files.values() if oid in new}
            for file in place.loose:
                # What is changed, and what it was changed from.
                wanted |= {place.files[file], place.held.get(file, place.files[file])}
        look.used |= wanted
        for oid in sorted(wanted - look.facts.keys()):
            data = texts.get(oid) or ask(oid, "blob")
            if data is None:
                look.used.discard(oid)
            look.facts[oid] = (
                Facts("", (), oid, False, (), (), _LACKING)
                if data is None
                else facts(data)
            )
    return held


@dataclass
class _Open:
    """One state of a migration that is on no line, and who has it."""

    file: str
    oid: str
    places: list[str] = field(default_factory=list[str])
    # Where it is in no commit yet.
    loose: list[str] = field(default_factory=list[str])
    written: int = 0


def _reach[T](links: Mapping[T, set[T]], start: T) -> set[T]:
    seen: set[T] = set()
    ahead = [start]
    while ahead:
        fresh = links.get(ahead.pop(), set[T]()) - seen
        seen |= fresh
        ahead += fresh
    return seen


class _Folder:
    """The migrations of one folder, compared."""

    def __init__(self, look: _Look, folder: str, people: dict[str, Row]) -> None:
        self.look, self.folder, self.people = look, folder, people
        # The latest time each content came by a commit that is on no line. All else is an earlier state of a line.
        self.new: dict[str, int] = {}
        # Who brought a migration in first, by its name. And who had each content first, by its Git ID.
        self.home: dict[str, tuple[int, str]] = {}
        self.by: dict[str, tuple[int, str]] = {}
        steps = self._history()
        self.held = _fill(look, folder, self.new)
        self.known: dict[str, State] = {}
        # What a line means, where a state is on one.
        self.line: dict[State, str] = {}
        self.said: dict[State, Facts] = {}
        self.open: dict[State, _Open] = {}
        self.computed: list[str] = []
        self._states()
        for place in look.places:
            steps += [
                (place.held[f], place.files[f]) for f in place.loose if f in place.held
            ]
        # Which state was changed into which other one, by a commit or on disk.
        self.links: dict[State | str, set[State | str]] = defaultdict(set)
        for before, after in steps:
            self.links[self.known.get(before, before)].add(self.known.get(after, after))
        self.groups = self._same()
        self.warnings: list[Row] = []
        self.rows = self._rows()

    def _history(self) -> list[tuple[str, str]]:
        first = _written_on(self.look)
        steps: list[tuple[str, str]] = []
        for commit, about in self.look.history.items():
            gone: Files = {}
            come: Files = {}
            for path, olds, after in about.changes:
                folder, _, file = path.rpartition("/")
                if folder != self.folder:
                    continue
                name = name_of(file) or file
                if after:
                    if home := first.get(commit):
                        self.by[after] = min(self.by.get(after, home), home)
                    self.new[after] = max(self.new.get(after, 0), about.when)
                    steps += [(old, after) for old in olds]
                    come |= {} if olds else {name: after}
                elif olds:
                    gone[name] = olds[0]
            if home := first.get(commit):
                # Whoever changes one, or gives it another number, has not brought it in.
                for name in come.keys() - gone.keys():
                    self.home[name] = min(self.home.get(name, home), home)
            # The same file under another number.
            steps += [(gone[name], come[name]) for name in gone.keys() & come.keys()]
        return steps

    def _state(self, file: str, oid: str) -> State:
        said = self.look.facts[oid]
        state = said.number or _digits(file), name_of(file), said.logic, said.parents
        self.said.setdefault(state, said)
        return self.known.setdefault(oid, state)

    def _states(self) -> None:
        look = self.look
        for label, held in self.held.items():
            for file, oid in held.items():
                self.line.setdefault(self._state(file, oid), label)
                if problem := look.facts[oid].problem:
                    look.unread.append(f"{file} on the line: {problem}")
        published = {oid for held in self.held.values() for oid in held.values()}
        problems: dict[str, list[str]] = defaultdict(list)
        for place in look.places:
            for file, oid in place.files.items():
                loose = file in place.loose
                if oid in published or not (oid in self.new or loose):
                    continue
                state, about = self._state(file, oid), look.facts[oid]
                before = place.held.get(file, "")
                if loose and before in self.new and self._state(file, before) == state:
                    # Only a comment is changed. What counts is the commit.
                    loose, oid = False, before
                nameless = "" if state[0] else "it names no number"
                if problem := about.problem or nameless:
                    problems[f"{file}: {problem}"].append(place.name)
                if about.computed:
                    self.computed.append(f"{file} on {place.name}")
                if state in self.line or not state[0]:
                    continue
                one = self.open.setdefault(state, _Open(file, oid))
                one.places.append(place.name)
                one.loose += [place.name] if loose else []
                written = [one.written, self.new.get(oid, 0)]
                one.written = max(written + [place.loose.get(file, 0)] * loose)
        look.unread += [
            f"{what}, on {view.listed(on)}" for what, on in problems.items()
        ]
        self.line = {state: label for state, label in self.line.items() if state[0]}

    def _same(self) -> dict[State, int]:
        """Which states are one migration: one content, one name, or one was made of the other."""
        states = [*self.line, *self.open]
        group = {state: n for n, state in enumerate(states)}
        members = {n: [state] for state, n in group.items()}

        def join(a: State, b: State) -> None:
            if (old := group[b]) != (new := group[a]):
                members[new] += members[old]
                group.update(dict.fromkeys(members.pop(old), new))

        by_name: dict[str, list[State]] = defaultdict(list)
        by_logic: dict[str, State] = {}
        for state in states:
            if self.said[state].acts:
                join(by_logic.setdefault(state[2], state), state)
            by_name[state[1]].append(state)
        for state in self.open:
            for other in _reach(self.links, state):
                if isinstance(other, tuple) and other in group:
                    join(state, other)
        for name, named in by_name.items():
            for at, state in enumerate(named if name else ()):
                for other in named[:at]:
                    one, two = self.said[state], self.said[other]
                    mine = {*one.tables, *one.functions}
                    theirs = {*two.tables, *two.functions}
                    # One name is one migration, unless both say what they change and share none of it.
                    if not mine or not theirs or mine & theirs:
                        join(other, state)
        return group

    def _owner(self, states: list[State]) -> str:
        """Who brought it in first. A line that joins everything never did, also where the newest state is made there."""
        about = [self.open[state] for state in states]
        places = {place for one in about for place in one.places}
        names = {state[1] or self.open[state].file for state in states}
        homes = [home for name, home in self.home.items() if name in names]
        if homes:
            return home if (home := min(homes)[1]) in places else ""
        written = [(one.written, place) for one in about for place in one.loose]
        # A branch with a log would have said so.
        alone = len(places) == 1 and not places & self.look.logs.keys()
        return min(written)[1] if written else places.pop() if alone else ""

    def _rows(self) -> list[Row]:
        def row(state: State, **more: Any) -> Row:
            about = self.said[state]
            return dict(
                number=state[0],
                name=state[1],
                parents=list(state[3]),
                tables=list(about.tables),
                functions=list(about.functions),
                group=self.groups[state],
                **more,
            )

        rows = [
            row(state, where=label, places=[]) for state, label in self.line.items()
        ]
        published = {self.groups[state]: state[0] for state in reversed(self.line)}
        found: dict[tuple[int, str], list[State]] = defaultdict(list)
        for state in self.open:
            found[self.groups[state], state[0]].append(state)

        def late(state: State) -> tuple[int, int]:
            # Two that were written in one second: then the one that a branch had later.
            one = self.open[state]
            return one.written, self.by.get(one.oid, (0, ""))[0]

        for (group, number), states in found.items():
            after = {s: {*states} & _reach(self.links, s) for s in states}
            last = [s for s in states if all(s in after[o] for o in after[s])]
            top = max(last, key=late)
            newest = self.open[top]
            owner = self._owner([s for s in self.open if self.groups[s] == group])
            who = self.people.get(owner, _NOBODY)
            one = row(
                top,
                where="not committed" if newest.loose else "branch",
                file=newest.file,
                placeholder=self.look.settings.is_placeholder(number),
                places=sorted({p for s in states for p in self.open[s].places}),
                newest=sorted(newest.places),
                loose=sorted({p for s in states for p in self.open[s].loose}),
                states=len(states),
                written=newest.written,
                owner=owner,
                unit=who["unit"],
                threads=who["files"].get(newest.file) or who["threads"],
                out=published.get(group, ""),
            )
            rows.append(one)
            if group not in published and len(states) > 1:
                old = [p for p in one["places"] if p not in one["newest"]]
                same = len({s[2] for s in states}) == 1
                by = [*newest.loose, self.by.get(newest.oid, (0, ""))[1]][0]
                self._warn(
                    *("older", one, old),
                    # Whose the newer state is. Nobody's log has it where that branch is deleted.
                    by=by if by in newest.places else "",
                    owner=owner,
                    parents=one["parents"] if same else None,
                )
        return rows

    def _warn(
        self, kind: str, row: Row, places: Iterable[str], red: bool = True, **more: Any
    ) -> None:
        about = dict(kind=kind, red=red, number=row["number"], name=row["name"])
        self.warnings.append({**about, "places": sorted({*places}), **more})

    def _one_hand(self, a: Row, b: Row) -> bool:
        """Whether one agent wrote both: on one branch, in one folder or in one thread."""
        one, two = str(a.get("owner", "")), str(b.get("owner", ""))
        mine = {one, *self.people.get(one, _NOBODY)["hand"]} - {""}
        return bool(mine & {two, *self.people.get(two, _NOBODY)["hand"]})

    def compare(self, given: Mapping[str, str]) -> list[Row]:
        """What does not fit together. Each one names every place it concerns."""
        line = {row["number"]: row for row in self.rows if not row["places"]}
        still: list[Row] = []
        for row in [row for row in self.rows if row["places"]]:
            if to := row["out"]:
                kind = "changed" if to == row["number"] else "out"
                self._warn(kind, row, row["places"], to=to, where=line[to]["where"])
            else:
                still.append(row)
        by_number: dict[str, list[Row]] = defaultdict(list)
        by_group: dict[int, list[Row]] = defaultdict(list)
        for row in still:
            by_number[row["number"]].append(row)
            by_group[row["group"]].append(row)
        for number, sides in by_number.items():
            sides = [line[number], *sides] if number in line else sides
            if len(sides) > 1:
                own = all(self._one_hand(sides[0], side) for side in sides)
                places = {place for side in sides for place in side["places"]}
                names = [f"{s['name'] or 'without a name'} ({at(s)})" for s in sides]
                kind = "own" if own else "clash"
                self._warn(kind, sides[-1], places, not own, sides=names)
        for rows in by_group.values():
            rows.sort(key=lambda r: (r["placeholder"], r["number"]))
            real = [r for r in rows if not r["placeholder"]]
            if len(rows) > 1:
                # A placeholder beside the number it was given is as it should be.
                places = {place for r in rows for place in r["places"]}
                named = [f"{r['number']} ({at(r)})" for r in rows]
                self._warn("numbers", rows[0], places, len(real) != 1, numbers=named)
        known = line.keys() | by_number.keys()
        out = {r["number"]: r["out"] for r in self.rows if r.get("out")} | dict(given)
        for row in still:
            for parent in row["parents"]:
                if parent not in known:
                    to = out.get(parent, "")
                    self._warn("parent", row, row["newest"], parent=parent, to=to)
        self._objects(still, out)
        return self.warnings

    def _objects(self, still: list[Row], out: Mapping[str, str]) -> None:
        """Two migrations that write one function, or change one table, and neither knows the other."""
        up: dict[str, set[str]] = defaultdict(set)
        for row in self.rows:
            up[row["number"]].update(out.get(p, p) for p in row["parents"])
        above = {row["number"]: _reach(up, row["number"]) for row in still}

        def strangers(a: Row, b: Row) -> bool:
            one, two = a["number"], b["number"]
            apart = one not in above[two] and two not in above[one] and one != two
            return apart and a["group"] != b["group"] and not self._one_hand(a, b)

        for kind in ("function", "table"):
            writers: dict[str, list[Row]] = defaultdict(list)
            for row in still:
                for name in row[kind + "s"]:
                    writers[name].append(row)
            together: dict[tuple[str, ...], tuple[list[str], set[str]]] = {}
            for name, rows in writers.items():
                found = [a for a in rows if any(strangers(a, b) for b in rows)]
                who = tuple(f"{row['number']} ({at(row)})" for row in found)
                about = together.setdefault(who, ([], set()))
                about[0].append(name)
                about[1].update(
                    *([r["owner"]] if r["owner"] else r["places"] for r in found)
                )
            together.pop((), None)
            for who, (names, places) in together.items():
                first = dict(number=who[0].partition(" ")[0], name="")
                self._warn(
                    kind, first, places, kind == "function", names=names, who=who
                )

    def heads(self, label: str) -> list[str]:
        states = {self.known[oid] for oid in self.held[label].values()}
        parents = {parent for state in states for parent in state[3]}
        return sorted({s[0] for s in states if s[0]} - parents, key=view.order)


def at(row: Row) -> str:
    """Where a migration is, in a word: with its owner if that one has it, otherwise the places."""
    own = row.get("owner") in row["places"]
    return row["owner"] if own else view.listed(row["places"], 1) or row["where"]


def _given(look: _Look, folder: _Folder, kept: Row) -> dict[str, str]:
    """Numbers that nobody carries any more, and what the line made of them: deleted and added by one commit."""
    asked = {p for row in folder.rows if row["places"] for p in row["parents"]}
    missing = asked - {row["number"] for row in folder.rows}
    tips = [tip for *_, tip in look.lines]
    # What was found stays so. What was not found can come with the next commit on the line.
    known = {
        n: to for n, to in kept.get("given", {}).items() if to or kept["tips"] == tips
    }
    found = {number: known.get(number, "") for number in missing}
    if left := missing - known.keys():
        specs = [f":(glob){folder.folder}/{number}[_-]*.py" for number in sorted(left)]
        log = _log(look, "--full-diff", "--diff-filter=AD", "--", *specs, tips=tips)
        for about in log.values():
            changed = [(p.rpartition("/")[2], after) for p, _, after in about.changes]
            come = {name_of(file): _digits(file) for file, after in changed if after}
            for file in (file for file, after in changed if not after):
                if _digits(file) in left and name_of(file) in come:
                    found[_digits(file)] = come[name_of(file)]
    return found


def _dropped(
    rows: list[Row], here: Collection[str], kept: Row, now: float
) -> list[Row]:
    """What a branch had at the last look and has no more. It can be meant, so it is only said."""

    def key(row: Row) -> str:
        return row["name"] or row["number"]

    still = [r for r in rows if r["places"]]
    has = {(key(r), place) for r in still for place in r["places"]}
    published = {key(r) for r in rows if not r["places"]}
    said = {(key(d), d["place"]): d for d in kept.get("dropped", [])}
    for r in kept.get("migrations", []):
        about = dict(number=r["number"], name=r["name"], at=now)
        for place in r["places"]:
            said.setdefault((key(r), place), {**about, "place": place})
    found: list[Row] = []
    for (name, place), about in said.items():
        others = [f"{r['number']} on {at(r)}" for r in still if key(r) == name]
        old = about["at"] < now - DROPPED_S or (others and place not in here)
        if not (old or name in published or (name, place) in has):
            found.append({**about, "deleted": place not in here, "now": others})
    return found


def _people(
    config: paths.HarnessPaths, ws: Path, look: _Look, now: float
) -> dict[str, Row]:
    """Which work item, threads and folder belong to each branch, as far as anybody wrote it down."""
    found: dict[str, Row] = {}
    for p in look.places:
        # A branch in no worktree, with a last commit that is older than some days, is one that nobody works in.
        when = look.history[p.commit].when if p.commit in look.history else now
        idle = not p.checkout and when < now - IDLE_S
        about = dict(checkout=p.checkout, branch=p.branch, idle=idle)
        found[p.name] = {**about, "unit": "", "threads": [], "files": {}, "hand": []}
    by_branch = {p.branch: found[p.name] for p in look.places if p.branch}
    by_folder = {p.checkout: found[p.name] for p in look.places if p.checkout}
    for folder, threads in t3_runs.working_in(by_folder).items():
        by_folder[folder]["threads"] = threads
    try:
        with work.open_db(config, ws) as db:
            ask = """SELECT id, thread_id, scope_json FROM work_items
                     WHERE status NOT IN ('done', 'landed', 'closed_unverified') ORDER BY updated_at, id"""
            items: list[Any] = db.execute(ask).fetchall() if db else []
        for item in items:
            scope = work_scope.decode(item["scope_json"] or "{}")
            for source in scope.get(radar.repo_key(look.repo, ws), []):
                one = by_folder.get(source["checkout"]) or by_branch.get(
                    source["branch"], {}
                )
                one["unit"] = item["id"]
                one["threads"] = [*filter(None, [item["thread_id"]])] or one.get(
                    "threads", []
                )
        for claim in radar.active_claims(config, ws, include_expired=True)[0]:
            path = Path(claim.checkout, claim.path)
            if claim.checkout and sensors.migration_folder(path.as_posix()):
                for folder, one in by_folder.items():
                    if path.is_relative_to(folder):
                        one["files"].setdefault(path.name, []).append(claim.thread_id)
        for one in found.values():
            one["hand"] += one["threads"]
        for folder in by_folder.keys() - {str(look.repo)}:
            # Branches that were checked out one after the other in one worktree are one agent's.
            slot = Path(folder, ".git").read_text().removeprefix("gitdir:").strip()
            log = Path(folder, slot, "logs/HEAD").read_text(errors="replace")
            moved = re.findall(r"checkout: moving from (\S+) to (\S+)", log)
            for name in {
                by_folder[folder]["branch"],
                *(b for pair in moved for b in pair),
            }:
                by_branch.get(name, by_folder[folder])["hand"].append(folder)
    except _ERRORS as exc:
        code = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        look.unread.append(f"who works where ({code})")
    return found


def _counted(settings: Settings, revisions: Iterable[str]) -> list[int]:
    """The numbers of these. A placeholder never counts."""
    plain = [r for r in revisions if not settings.is_placeholder(_digits(r))]
    return [number for r in plain if (number := number_of(r)) is not None]


def free(settings: Settings, m: Row, revisions: Iterable[str]) -> str:
    """The next free number, after the highest one seen and all that were ever reserved, or why there is none."""
    top = max([m["highest"], *_counted(settings, revisions)]) + 1
    if m["low"]:
        return f"not clear, {m['low'] + 1} or {top}, set `[migrations]`"
    return str(top).zfill(m["width"])


def _numbers(look: _Look, folder: _Folder, kept: Row) -> Row:
    """The highest number seen, and how wide they are here. Nothing where a folder has IDs."""
    heads = folder.heads(look.lines[-1][0]) if look.lines else []
    line = [n for head in heads if (n := number_of(head)) is not None]
    if heads and not line:
        return {}
    paths_ = {path for c in look.history.values() for path, *_ in c.changes}
    own = [path.rpartition("/") for path in paths_]
    seen = {name.removesuffix(".py") for at_, _, name in own if at_ == folder.folder}
    seen |= {row["number"] for row in folder.rows}
    # A database copy can carry a number that no branch has any more. Seen under other settings, it can be a placeholder.
    rules = repr(look.settings)
    before = kept.get("highest", 0) if kept.get("rules") == rules else 0
    width = max((len(_digits(head)) for head in heads), default=4)
    found = sorted({before, *_counted(look.settings, seen)})
    # Far above the line begins another group: placeholders that no setting names.
    far = [a for a, b in pairwise(found) if line and a >= max(line) and b > 2 * a + 999]
    return dict(highest=found[-1], low=[*far, 0][0], width=width, rules=rules)


def settings_of(ws: Path) -> Settings:
    return validate(workspace_policy.load_section(ws, "migrations"))


def read(
    config: paths.HarnessPaths,
    ws: Path,
    repo: Path,
    *,
    fresh: bool = False,
    also: str = "",
) -> list[Row]:
    """The maps of one repository, one for each folder of migrations. They are kept for whoever asks next.

    `fresh` forgets what was kept: which files said what, the last look and the highest number. `also` names a folder
    that is read even if nothing says that it holds migrations.
    """
    for left in (2, 1, 0):
        try:
            return _read(config, ws, repo, fresh, also)
        except HarnessError as exc:
            # A history that is rewritten meanwhile takes commits away. The next try sees the new one.
            if exc.code != "leak_git_failed" or not left:
                raise
    raise AssertionError


def _read(
    config: paths.HarnessPaths, ws: Path, repo: Path, fresh: bool, also: str
) -> list[Row]:
    began = time.time()
    store = view.store(config.state, parity.store(repo))
    unread: list[str] = []
    known: dict[str, Facts] = {}
    kept: Row = {}
    try:
        for end in ("", "-wal", "-shm") if fresh else ():
            Path(f"{store}{end}").unlink(missing_ok=True)
        with view.opened(store) as db:
            kept = view.kept(db, "look").get("look", {}) if db else {}
            asked = "SELECT oid, said FROM facts WHERE reader = ?"
            for oid, said in db.execute(asked, (READER,)) if db else ():
                number, parents, *rest = json.loads(said)
                known[oid] = Facts(number, tuple(parents), *rest)
    except (OSError, sqlite3.Error) as exc:
        remedy = "`harness migration status --fresh` begins anew"
        unread.append(f"what was kept ({type(exc).__name__}), {remedy}")
    with workspace_policy.only_shows():
        settings = settings_of(ws)
    look = _Look(repo, settings, unread, known, kept)
    refs, _ = parity.ref_inventory(repo)
    trees = parity.worktrees(repo)
    _find_lines(look, refs, trees[0])
    _find_places(look, refs, trees)
    if parity.history_cut(repo):
        unread.append("the history here is cut off, so who came first can be wrong")
    folders = {also, *map(sensors.migration_folder, _published(look))}
    checkouts = [place.checkout for place in look.places if place.checkout]
    folders |= {n for n in view.FOLDERS for c in checkouts if os.path.isdir(f"{c}/{n}")}
    if not (folders := folders - {""}):
        return []
    # Plain folders. With a pattern Git looks into every folder of every commit, which takes thirty times as long.
    tips = {p.commit for p in look.places} | {"^" + tip for *_, tip in look.lines}
    look.history = _log(look, "--sparse", "--", *sorted(folders), tips=tips)
    people = _people(config, ws, look, began)
    key = radar.repo_key(repo, ws)
    slots = locks.list_migrations(config, ws, repo_rel=key, include_closed=True)
    before = {m["folder"]: m for m in kept.get("maps", [])}
    maps: list[Row] = []
    common, look.unread = unread, []
    for name in sorted(folders):
        last = before.get(name, {})
        folder = _Folder(look, name, people)
        given = _given(look, folder, last)
        numbers = _numbers(look, folder, last)
        revisions = [slot["revision"] for slot in slots]
        names = {row["name"] or row["number"]: row for row in reversed(folder.rows)}
        maps.append(
            dict(
                repo=key,
                folder=name,
                at=began,
                lines=[
                    dict(label=label, ref=ref, heads=folder.heads(label))
                    for label, ref, _ in look.lines
                ],
                tips=[tip for *_, tip in look.lines],
                next=free(settings, numbers, revisions)
                if numbers
                else "not numbered here",
                writing=[
                    f"{r['number']} ({at(r)})" for r in folder.rows if r.get("loose")
                ],
                # Who has a number, for whoever saw it as the next free one a turn ago.
                went={slot["revision"]: slot["owner_thread"] for slot in slots}
                | {
                    r["number"]: at(r)
                    for r in folder.rows
                    if r["places"] and not r["placeholder"]
                },
                migrations=folder.rows,
                warnings=folder.compare(given),
                given=given,
                dropped=_dropped(folder.rows, people.keys(), last, began),
                # A reservation stays at its number when its migration moves on.
                reserved=[
                    dict(slot, now=f"{now['number']} ({at(now)})" if now else "")
                    for slot in slots
                    if slot["status"] == "reserved"
                    for now in [names.get(slot["slug"] or slot["revision"])]
                ],
                places=people,
                unread=[*common, *look.unread],
                computed=folder.computed,
                **numbers,
            )
        )
        look.unread = []
    if workspace_policy.doubt(ws):
        problem = "nobody knows which settings hold here, so this map is not kept"
    else:
        problem = _keep(config, ws, store, look, maps)
    for m in maps:
        m["unread"] += [problem] if problem else []
        m["seconds"] = round(time.time() - began, 2)
    return maps


def _published(look: _Look) -> list[str]:
    """Every Python file on the line that is furthest ahead, by its path."""
    asked = ("ls-tree", "-r", "-z", "--name-only")
    raw = parity.read(look.repo, *asked, look.lines[-1][2]) if look.lines else b""
    return [os.fsdecode(name) for name in raw.split(b"\0") if name.endswith(b".py")]


def _keep(
    config: paths.HarnessPaths, ws: Path, store: Path, look: _Look, maps: list[Row]
) -> str:
    """Keep the map, and for each folder the part that a turn there is told, so that it need not read everything."""
    try:
        with radar.open_db(config, ws) as settings:
            quiet = not radar.effective_settings(settings)["enabled"]
        rows: Row = {
            "at:" + p.checkout: [view.part(m, p.name) for m in maps]
            for p in look.places
        }
        rows["at:"] = [view.part(m, "") for m in maps]
        rows = {"at:": []} if quiet else rows
        rows["next"] = {m["folder"]: m["next"] for m in maps}
        rows["look"] = dict(maps=maps, disk=look.disk, logs=look.logs)
        facts_ = [(READER, oid, json.dumps(look.facts[oid])) for oid in look.used]
        with view.writing(config.state, store) as db:
            db.execute("DELETE FROM facts WHERE reader = ?", (READER,))
            db.executemany(
                "INSERT INTO facts(reader, oid, said) VALUES(?, ?, ?)", facts_
            )
            db.execute(
                "DELETE FROM kept WHERE name GLOB 'at:*' OR name IN ('look', 'next')"
            )
            db.executemany(
                "INSERT INTO kept(name, at, said) VALUES(?, ?, ?)",
                [
                    (name, maps[0]["at"], json.dumps(said))
                    for name, said in rows.items()
                ],
            )
    except _ERRORS as exc:
        code = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        return f"this map could not be kept ({code}), so the next look reads everything again"
    return ""


def of_workspace(
    config: paths.HarnessPaths,
    ws: Path,
    only: str = "",
    fresh: bool = False,
    git: Path | None = None,
) -> list[Row]:
    """The maps of every repository of a workspace that has migrations, or of one of them."""
    ws = radar.canonical_workspace(ws)
    found: list[Row] = []
    for repo in parity.members(ws):
        if only in ("", repo.name, radar.repo_key(repo, ws)) and git in (
            None,
            parity.store(repo),
        ):
            found += read(config, ws, repo, fresh=fresh)
    return found


def reader() -> None:
    """Read one repository again, in a process of its own that a turn has started. One at a time, and never for long."""

    def late(*_: object) -> None:
        raise TimeoutError

    signal.signal(signal.SIGALRM, late)
    signal.alarm(READER_S)
    os.nice(19)
    folder = Path(sys.argv[2])
    config = paths.resolve()
    ((_, git),) = view.checkouts(folder)
    lock = view.store(config.state, git).with_suffix(".lock")
    files.ensure_private_dir(lock.parent, base=config.state)
    try:
        with files.exclusive_lock(lock, timeout_s=0):
            of_workspace(
                config, radar.resolve_workspace(folder, config=config), git=git
            )
    except HarnessError as exc:
        # Another one reads already.
        if exc.code != "state_lock_busy":
            raise
