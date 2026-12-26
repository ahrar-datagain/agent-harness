"""The one map of a repository's migrations: what the published lines, every branch and every worktree hold now.

It shows and warns. It never stops, refuses or locks anybody.

Git is asked in batches, whatever the number of branches. What a file says
is kept by its Git ID. In a worktree only files are read whose name is on no line, so a published migration that somebody
changes without a commit is not seen. Of all others the name counts."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import time
import warnings
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from itertools import batched, chain
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    files,
    git_packs,
    locks,
    machines,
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
# When a branch had something, whether it was made there, and its name.
type Home = tuple[int, bool, str]
DROPPED_S: Final = 3 * 86_400
READER_S: Final = 60
_HEADS: Final = "refs/heads/"
_LACKING: Final = "Git does not have it"
_NOBODY: Final[Row] = {"unit": "", "threads": [], "files": {}}
_ERRORS: Final = (HarnessError, OSError, ValueError, KeyError, sqlite3.Error)


def validate(raw: Mapping[str, Any]) -> Row:
    """The ``[migrations]`` table. Without it nothing is a placeholder, and the lines are looked for.

    Only what this build fully understands is accepted. An unknown key is refused, never ignored."""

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
    none = dict(live="", qa="", placeholder="", placeholder_digits=[0, 0])
    return {**none, **raw, "set": bool(raw)}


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
                named_plainly = isinstance(value, ast.Constant)
                tables.add(str(value.value) if named_plainly else "{")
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
        # In the middle of a merge it mostly still says its number, and only one.
        said = {*re.findall(rb"^revision\b[^=\n]*=\s*['\"](\w+)['\"]", source, re.M)}
        number = said.pop().decode() if len(said) == 1 else ""
        return Facts(number, (), mark, False, (), (), "it cannot be parsed")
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


def digits(revision: str) -> str:
    """The number of `1170` and `1170_add_x`. An ID such as `1975ea83b712` has none."""
    found = re.fullmatch(r"([0-9]{1,8})(?:[_-].*)?", revision, re.ASCII)
    return found[1] if found else ""


def number_in(file: str) -> str:
    """The number that a file begins with, unless it is one of Alembic's IDs or a time."""
    found = re.match(r"(?![0-9a-f]{12}(?![0-9a-z]))[0-9]{1,8}(?![0-9])", file, re.ASCII)
    return found[0] if found else ""


def name_of(file: str) -> str:
    """What a file is called without its number. A name that says nothing is none."""
    name = re.sub(r"^[0-9a-f]*[0-9][0-9a-f]*(?:[_-]+|$)", "", file.removesuffix(".py"))
    return "" if name == "migration" else name


@dataclass
class _Place:
    """A branch, or a worktree that is on none. With a worktree its files on disk count."""

    name: str
    commit: str
    branch: str = ""
    checkout: str = ""
    # The Git ID of each file in the commit, and now. With the time of the change where it is in no commit yet.
    # `names` are all that lie on disk, also those that are not read.
    held: Files = field(default_factory=dict[str, str])
    files: Files = field(default_factory=dict[str, str])
    loose: dict[str, int] = field(default_factory=dict[str, int])
    names: set[str] = field(default_factory=set[str])


class _Commit(NamedTuple):
    when: int
    parents: list[str]
    # The path, the Git IDs before and the one after.
    changes: list[tuple[str, list[str], str]]


@dataclass
class _Look:
    """What is read of a repository before anything is compared, and what the last look has kept."""

    repo: Path
    settings: Row
    unread: list[str]
    facts: dict[str, Facts]
    kept: Row
    # Why nobody can tell the next number.
    unsure: list[str] = field(default_factory=list[str])
    # Where the branches stand that are only known from the server. Their numbers count, and nothing else of them.
    away: set[str] = field(default_factory=set[str])
    # Of each branch: where it stands, and when it got which commit, and whether that made the branch.
    logs: Row = field(default_factory=dict[str, Any])
    # Per folder, a shared tree and just the differences of each immutable tip.
    trees: Row = field(default_factory=dict[str, Any])
    # What the line means, which ref it is and where that stands. The last one is the furthest ahead.
    lines: list[tuple[str, str, str]] = field(
        default_factory=list[tuple[str, str, str]]
    )
    places: list[_Place] = field(default_factory=list[_Place])
    history: dict[str, _Commit] = field(default_factory=dict[str, _Commit])
    past: Row = field(default_factory=dict[str, Any])
    comparisons: Row = field(default_factory=dict[str, Any])
    # What this look needed. All other facts are forgotten.
    used: set[str] = field(default_factory=set[str])

    def shut(self, what: str) -> None:
        """What nobody can read can have any number, whatever its name says."""
        self.unread.append(what)
        self.unsure.append(f"nobody can read {what}: open, repair or remove it")


def _find_lines(look: _Look, refs: Mapping[str, str], root: Mapping[str, str]) -> None:
    for label, wanted, guesses in (
        ("live", look.settings["live"], ("origin/main", "origin/master")),
        ("QA", look.settings["qa"], ("origin/qa",)),
    ):
        if wanted and parity.REMOTE + wanted not in refs:
            look.unsure.append(f"{wanted}, the line for {label}, is not here")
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
    look.away = {tip for ref, tip in refs.items() if ref.startswith(parity.REMOTE)}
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
        # Before the first commit there are only files.
        tip = tree.get("HEAD", "").strip("0") and tree["HEAD"]
        if there and place and not place.checkout:
            place.checkout = folder
        elif there:
            # In a workspace of several repositories every worktree ends with the name of the repository.
            name = next(p for p in Path(folder).parts[::-1] if p != look.repo.name)
            taken = any(name == other.name for other in look.places)
            look.places.append(_Place(folder if taken else name, tip, checkout=folder))
        elif not there:
            look.unread.append(f"the worktree {folder} is not there")
            look.away.add(tip)


def _log(
    look: _Look, *asked: str, tips: Iterable[str], exact: bool = False
) -> dict[str, _Commit]:
    """Commits with their parents, and what each did to the migrations that are asked for."""
    raw = parity.read(
        look.repo,
        *("-c", "core.quotePath=false", "log", "--stdin"),
        "--no-walk=unsorted" if exact else "--topo-order",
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


def _history(look: _Look, folders: set[str]) -> None:
    """Git decides what is still reachable. Only read file changes for commits we have not read in these folders."""
    tips = {p.commit for p in look.places} - {""}
    if not tips:
        return
    ends = [tip for *_, tip in look.lines]
    tips |= {"^" + tip for tip in ends}
    names = sorted(folders)
    past = look.kept.get("history", {})
    if past.get("folders") == names:
        old: Row = past["changes"]
        previous = set[str](past["tips"])
        if tips == previous:
            look.history = {oid: _Commit(*row) for oid, row in old.items()}
            look.past = past
            return
        # Only a change to a published line can change the boundary for old tips. Otherwise walk the new ones
        # and discard everything that no branch can reach any more, even after a rewrite.
        same = not any(tip.startswith("^") for tip in tips ^ previous)
        roots = tips - previous - old.keys() if same else tips
        graph: dict[str, list[str]] = {}
        if roots:
            raw = parity.read(
                look.repo,
                "rev-list",
                "--topo-order",
                "--parents",
                "--stdin",
                data=lines(sorted(roots | {"^" + tip for tip in ends})),
            )
            graph = {
                oid: parents
                for oid, *parents in (
                    line.split() for line in raw.decode().splitlines()
                )
            }
            for oid in parity.overlooked(look.repo, graph, ends):
                del graph[oid]
        new = [oid for oid in graph if oid not in old]
        fresh = (
            _log(look, "--sparse", "--", *names, tips=new, exact=True) if new else {}
        )
        if fresh.keys() == set(new):
            if same:
                live: set[str] = set()
                todo = list(tips)
                while todo:
                    oid = todo.pop()
                    if oid not in live:
                        live.add(oid)
                        if oid in old:
                            todo.extend(old[oid][1])
                        elif oid in fresh:
                            todo.extend(fresh[oid].parents)
                # The new commits precede their parents, as they do in Git's topological order.
                look.history = fresh | {
                    oid: _Commit(*row) for oid, row in old.items() if oid in live
                }
            else:
                look.history = {
                    oid: fresh[oid] if oid in fresh else _Commit(*old[oid])
                    for oid in graph
                }
            look.past = dict(tips=sorted(tips), folders=names, changes=look.history)
            return
    look.history = _log(look, "--sparse", "--", *names, tips=tips)
    above = {commit: about.parents for commit, about in look.history.items()}
    for commit in parity.overlooked(look.repo, above, ends):
        del look.history[commit]
    look.past = dict(tips=sorted(tips), folders=names, changes=look.history)


def _written_on(look: _Look) -> tuple[dict[str, Home], dict[str, str]]:
    """Which branch had a commit first, and which one actually made it, by the logs of the branches.

    Whoever writes a commit has it first. A line that merges it has it as the second parent, and never counts.
    """
    from harness_core import own_changes

    first: dict[str, Home] = {}
    written: dict[str, str] = {}
    previous: dict[str, str] | None = look.kept.get("history", {}).get("writers")
    unchanged: set[str] = set()
    rebased: dict[str, tuple[set[str], set[str]]] = {}

    def note(commit: str, home: Home) -> None:
        if commit in look.history:
            first[commit] = min(first.get(commit, home), home)

    for place in look.places:
        if place.branch and place.commit in look.history:
            tip, moves = cast(
                tuple[str, list[tuple[str, int, bool]]],
                look.kept.get("logs", {}).get(place.name, ("", [])),
            )
            try:
                if tip != place.commit or previous is None:
                    log = parity.ref_moves(look.repo, _HEADS + place.branch)
                    moves = [
                        (to, when, not old.strip("0"))
                        for old, to, when, _ in log
                        if to in look.history
                    ]
                    made = set(own_changes.read_log(log).made)
                    for to in made:
                        if to in look.history and look.history[to].changes:
                            written[to] = place.name
                    if made and (again := _replayed(look.history, log)):
                        rebased[place.name] = made, again
                else:
                    unchanged.add(place.name)
            except OSError, ValueError:
                look.unread.append(f"the log of {place.name}")
            look.logs[place.name] = [place.commit, moves]
            for commit, when, made in moves:
                # Of two in one second the one that got it by a commit, and not by being made there.
                note(commit, (when, made, place.name))
    for commit, about in look.history.items():
        if commit in first and about.parents:
            note(about.parents[0], first[commit])
    # A branch log names the end of a rebase, not each replayed commit. Only a match to one it made itself counts.
    # Read the commit identities for all changed branches together. Nothing below the new base is a candidate.
    if rebased:
        asked = {oid for pair in rebased.values() for group in pair for oid in group}
        commits = own_changes.left(look.repo, asked)
        for name, (made, again) in rebased.items():
            keys = {commits[oid].key for oid in made if oid in commits}
            for oid in again:
                if oid in commits and commits[oid].key in keys:
                    written[oid] = name
    if previous:
        for oid, name in previous.items():
            if name in unchanged and oid in look.history:
                written[oid] = name
    look.past["writers"] = written
    return first, written


def _replayed(
    history: Mapping[str, _Commit], log: Sequence[tuple[str, str, int, str]]
) -> set[str]:
    """Open commits changing migrations that Git replayed on this branch, including those below its tip."""
    seen: set[str] = set()
    changed: set[str] = set()
    for _, tip, _, why in reversed(log):
        if not (match := work_scope.REBASED.match(why)):
            continue
        while tip != match[1] and tip in history and tip not in seen:
            seen.add(tip)
            commit = history[tip]
            if commit.changes:
                changed.add(tip)
            if not commit.parents:
                break
            tip = commit.parents[0]
    return changed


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


def one_name(top: Path, typed: str) -> str:
    """What a folder is called in its repository, however somebody typed it and also behind a link. Nothing where there
    is none, or where it lies outside."""
    at, top = (top / typed).resolve(), top.resolve()
    inside = at != top and at.is_relative_to(top) and at.is_dir()
    return at.relative_to(top).as_posix() if inside else ""


def _on_disk(
    look: _Look,
    place: _Place,
    at: Path,
    published: Collection[str],
    texts: dict[str, bytes],
) -> None:
    """What a worktree holds now. Files whose name is on a line count as they are in the commit."""
    found: Files = {}
    place.names = {n for n in os.listdir(at) if n.endswith(".py")} - {"__init__.py"}
    for name in sorted(place.names):
        if name in published:
            found |= {name: place.held[name]} if name in place.held else {}
            continue
        try:
            data, when = (at / name).read_bytes(), (at / name).stat().st_mtime
        except OSError:
            if os.path.lexists(at / name):
                look.shut(f"{name} in the folder of {place.name}")
            continue
        oid = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
        texts[oid] = data
        found[name] = oid
        if place.held.get(name) != oid:
            place.loose[name] = int(when)
    place.files = place.held if found == place.held else found


def _tree_ids(look: _Look, folder: str, past: Row) -> dict[str, str]:
    """Many commits have the same folder. Look up its Git ID once per new tip, all in one request."""
    commits = (
        {p.commit for p in look.places} | look.away | {tip for _, _, tip in look.lines}
    )
    known = {oid: past[oid] for oid in sorted(commits) if oid in past}
    new = sorted(commits - known.keys() - {""})
    if new:
        data = b"".join(os.fsencode(f"{oid}:{folder}\0") for oid in new)
        form = "--batch-check=%(objecttype) %(objectname)"
        raw = parity.read(look.repo, "cat-file", form, "-Z", data=data)
        for oid, answer in zip(new, raw.split(b"\0")[:-1], strict=True):
            if answer.startswith(b"tree "):
                known[oid] = answer[5:].decode("ascii")
        return dict(sorted(known.items()))
    return known


def _fill(look: _Look, folder: str) -> tuple[dict[str, Files], set[str]]:
    """Read one folder of migrations on every line, in every branch and in every worktree, and all numbers in it."""
    trees: dict[str, Files | None] = {"": {}}
    past = look.kept.get("trees", {}).get(folder, {})
    base: Files = past.get("base", {})
    tips: Row = past.get("tips", {})
    current: Row = {}
    ids = _tree_ids(look, folder, past.get("ids", {}))
    look.trees[folder] = {"base": base, "tips": current, "ids": ids}
    texts: dict[str, bytes] = {}
    with object_batch(look.repo) as batch:

        def ask(name: str, kind: str) -> bytes | None:
            answer = batch.request(name)
            raw = batch.whole(answer[1]) if answer else None
            return raw if answer and answer[0] == kind else None

        def tree(commit: str) -> Files:
            key = ids.get(commit, commit)
            if key not in trees:
                if key in tips:
                    diff = current[key] = tips[key]
                    trees[key] = None if diff is None else base
                    if diff:
                        changed, gone = diff
                        other = base | changed
                        for name in gone:
                            other.pop(name, None)
                        trees[key] = other
                else:
                    raw = ask(key, "tree") if commit in ids else None
                    if raw is None and (commit in ids or ask(commit, "commit") is None):
                        raise HarnessError("leak_git_failed", detail={"reason": "gone"})
                    found = trees[key] = (
                        None if raw is None else _tree(raw, len(commit) // 2)
                    )
                    current[key] = None
                    if found is not None:
                        if not base and not tips and len(current) == 1:
                            base.update(found)
                        current[key] = (
                            []
                            if found == base
                            else [
                                {k: v for k, v in found.items() if base.get(k) != v},
                                sorted(base.keys() - found.keys()),
                            ]
                        )
            return trees[key] or {}

        held = {label: tree(commit) for label, _, commit in look.lines}
        published = {name for found in held.values() for name in found}
        without: list[str] = []
        for place in look.places:
            place.held = place.files = tree(place.commit)
            place.loose, place.names = {}, set()
            try:
                if place.checkout:
                    at = Path(place.checkout, folder)
                    _on_disk(look, place, at, published, texts)
            except FileNotFoundError, NotADirectoryError:
                without += (
                    [place.name]
                    if trees[ids.get(place.commit, place.commit)] is None
                    else []
                )
            except OSError:
                look.shut(f"the folder of {place.name}")
        if without:
            look.unread.append(f"no folder {folder} on {view.listed(without)}")
        for tip in sorted(look.away):
            tree(tip)
        all_ = [
            *trees.values(),
            *(p.files for p in look.places if p.files is not p.held),
        ]
        every = {item for found in all_ if found for item in found.items()}
        wanted = {oid for _, oid in every}
        look.used |= wanted
        for oid in sorted(wanted - look.facts.keys()):
            data = texts[oid] if oid in texts else ask(oid, "blob")
            lacking = Facts("", (), oid, False, (), (), _LACKING)
            look.facts[oid] = lacking if data is None else facts(data)
            look.used -= {oid} if data is None else set()
    for name, oid in sorted(every):
        about = look.facts[oid]
        if about.problem and not about.number:
            look.unsure.append(f"{name}, {about.problem}: repair or remove it")
    numbers = {digits(look.facts[oid].number) for oid in wanted}
    on_disk = [place.names for place in look.places]
    numbers |= {*map(number_in, {name for name, _ in every}.union(*on_disk))}
    return held, numbers - {""}


@dataclass
class _Open:
    """One state of a migration that is on no line, and who has it."""

    file: str
    oids: set[str] = field(default_factory=set[str])
    places: list[str] = field(default_factory=list[str])
    # Where it is in no commit yet.
    loose: list[str] = field(default_factory=list[str])
    edited: set[str] = field(default_factory=set[str])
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
        self.look, self.folder = look, folder
        # The latest time each content came by a commit that is on no line. All else is an earlier state of a line.
        self.new: dict[str, int] = {}
        # Who brought a file in, by its name. Two can have done that, each with one of their own.
        self.homes: dict[str, set[Home]] = defaultdict(set)
        # A branch can change a migration that it did not introduce. Keep the exact file and content it wrote.
        self.edits: set[tuple[str, str, str]] = set()
        steps = self._history()
        self.held, self.numbers = _fill(look, folder)
        # An unchanged file can follow a changed one. Count ends before leaving the published files out of the comparison.
        nodes = {
            oid: {"number": fact.number, "parents": fact.parents}
            for oid, fact in look.facts.items()
            if fact.number
        }
        heads: dict[int, list[str]] = {}
        self.people: dict[str, Row] = {}
        for p in look.places:
            key = id(p.files)
            if key not in heads:
                heads[key] = view.ends(
                    nodes[oid] for oid in p.files.values() if oid in nodes
                )
            self.people[p.name] = dict(people[p.name], heads=heads[key])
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
        # What each one was made into, and which numbers have another one on the line by now.
        self.later: dict[State, set[State | str]] = {}
        self.to: dict[str, str] = {}
        # The numbers of all that each open one follows. It was written after those.
        self.above: dict[State, set[str]] = {}
        self.of = {state: self._row(state) for state in (*self.line, *self.open)}
        self.rows = [*self.of.values()]
        self.by_number: dict[str, set[State]] = defaultdict(set)
        self.on: dict[State, set[str]] = {}
        for state, row in self.of.items():
            self.by_number[state[0]].add(state)
            self.on[state] = set(row["places"])

    def _history(self) -> list[tuple[str, str]]:
        first, written = _written_on(self.look)
        steps: list[tuple[str, str]] = []
        renamed: dict[str, set[str]] = defaultdict(set)
        for commit, about in self.look.history.items():
            gone: dict[str, tuple[str, str]] = {}
            come: dict[str, tuple[str, str]] = {}
            for path, olds, after in about.changes:
                folder, _, file = path.rpartition("/")
                if folder != self.folder:
                    continue
                name = name_of(file) or file
                if after:
                    self.new[after] = max(self.new.get(after, 0), about.when)
                    if olds and commit in written:
                        self.edits.add((file, after, written[commit]))
                    steps += [(old, after) for old in olds]
                    come |= {} if olds else {name: (file, after)}
                elif olds:
                    gone[name] = file, olds[0]
            for name, (file, after) in come.items():
                if name in gone:
                    # The same file under another number. Whoever does that has not brought it in.
                    steps.append((gone[name][1], after))
                    renamed[file].add(gone[name][0])
                elif home := first.get(commit):
                    self.homes[file].add(home)
        for file in renamed:
            for before in _reach(renamed, file):
                self.homes[file] |= self.homes.get(before, set())
        return steps

    def _state(self, file: str, oid: str) -> State:
        said = self.look.facts[oid]
        state = said.number or number_in(file), name_of(file), said.logic, said.parents
        self.said.setdefault(state, said)
        return self.known.setdefault(oid, state)

    def _states(self) -> None:
        look = self.look
        for label, held in self.held.items():
            for file, oid in sorted(held.items()):
                self.line.setdefault(self._state(file, oid), label)
                if problem := look.facts[oid].problem:
                    look.unread.append(f"{file} on the line: {problem}")
        published = {oid for held in self.held.values() for oid in held.values()}
        problems: dict[str, list[str]] = defaultdict(list)
        changed: dict[int, list[tuple[str, str]]] = {}
        for place in look.places:
            key = id(place.files)
            if key not in changed:
                changed[key] = sorted(
                    (file, oid)
                    for file, oid in place.files.items()
                    if oid not in published and (oid in self.new or file in place.loose)
                )
            for file, oid in changed[key]:
                loose = file in place.loose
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
                one = self.open.setdefault(state, _Open(file))
                if (loose and before) or (file, oid, place.name) in self.edits:
                    one.edited.add(place.name)
                one.oids.add(oid)
                one.places.append(place.name)
                one.loose += [place.name] if loose else []
                written = [one.written, self.new.get(oid, 0)]
                one.written = max(written + [place.loose.get(file, 0)] * loose)
        look.unread += [
            f"{what}, on {view.listed(on)}" for what, on in problems.items()
        ]
        self.line = {state: label for state, label in self.line.items() if state[0]}

    def _same(self) -> dict[State, int]:
        """Which states belong together: a commit made one of the other, or they have one name and do the same."""
        states = [*self.line, *self.open]
        group = {state: n for n, state in enumerate(states)}
        members = {n: [state] for state, n in group.items()}

        def join(a: State, b: State) -> None:
            if (old := group[b]) != (new := group[a]):
                members[new] += members[old]
                group.update(dict.fromkeys(members.pop(old), new))

        by_content: dict[tuple[str, str], State] = {}
        for state in states:
            if self.said[state].acts:
                join(by_content.setdefault(state[1:3], state), state)
        for state in self.open:
            for other in _reach(self.links, state):
                if isinstance(other, tuple) and other in group:
                    join(state, other)
        return group

    def _owner(self, one: _Open) -> str:
        """Who brought it in and still has it so. Whoever joins everything never did."""
        homes = [home for home in self.homes.get(one.file, ()) if home[2] in one.places]
        if homes:
            return min(homes)[2]
        # A branch with a log would have said so.
        alone = len(one.places) == 1 and (
            one.loose or one.places[0] not in self.look.logs
        )
        return one.places[0] if alone else ""

    def _row(self, state: State) -> Row:
        about = self.said[state]
        row: Row = dict(
            number=state[0],
            name=state[1],
            parents=list(state[3]),
            tables=list(about.tables),
            functions=list(about.functions),
            problem=about.problem,
            group=self.groups[state],
            placeholder=view.is_placeholder(self.look.settings, state[0]),
            out="",
        )
        if state in self.line:
            return row | dict(where=self.line[state], places=[])
        one = self.open[state]
        owner = self._owner(one)
        who = self.people.get(owner, _NOBODY)
        return row | dict(
            where="not committed" if one.loose else "branch",
            file=one.file,
            places=sorted(one.places),
            loose=sorted(one.loose),
            edited=sorted(one.edited),
            written=one.written,
            owner=owner,
            unit=who["unit"],
            threads=who["files"].get(one.file) or who["threads"],
        )

    def warn(
        self, kind: str, row: Row, places: Iterable[str], red: bool = True, **more: Any
    ) -> None:
        about = dict(kind=kind, red=red, number=row["number"], name=row.get("name", ""))
        self.warnings.append({**about, "places": sorted({*places}), **more})

    def compare(self, given: Mapping[str, Row], last: Row) -> list[Row]:
        """What does not fit together. Each one names every place it concerns."""
        named = {s[1]: s for s in self.line if s[1]}
        taken = {n: named[p["name"]] for n, p in given.items() if p["name"] in named}
        to = self.to = {number: state[0] for number, state in taken.items()}
        for state, one in self.open.items():
            if state[0] in to and one.oids & {*given[state[0]]["oids"]}:
                # The line gave it another number, and this is what it had before that.
                self.links[state].add(taken[state[0]])
        self.later = {state: _reach(self.links, state) for state in self.of}
        # A new commit need not change any migration. Compare again only when a state, its relatives, the people
        # who hold it or its assigned number changed. Warnings from reservations are always made anew.
        index = {s: i for i, s in enumerate(self.of)}
        relatives = [
            sorted(index[v] for v in self.later[s] if v in index) for s in self.of
        ]
        participants = [
            (
                s,
                row["group"],
                row["placeholder"],
                row["places"],
                row["where"],
                row.get("file"),
                row.get("edited"),
                row.get("owner"),
                self.said[s].acts,
            )
            for s, row in self.of.items()
        ]
        # Earlier comparisons have no record of what differed under a shared number.
        key = hashlib.sha256(
            json.dumps([participants, relatives, to]).encode()
        ).hexdigest()
        old = self.look.kept.get("comparisons", {}).get(self.folder)
        self.look.comparisons[self.folder] = [key, len(self.warnings)]
        if old and old[0] == key and len(last.get("migrations", ())) == len(self.rows):
            for row, prior in zip(self.rows, last["migrations"], strict=True):
                row["out"] = prior["out"]
            return self.warnings + last["warnings"][old[1] :]
        # Follow an unambiguous stretch of published history once, from each entry point. Stop as soon as
        # which version of a parent to follow can depend on the branch.
        fixed = {s[0]: s for s in self.line if len(self.by_number[s[0]]) == 1}
        up = {n: set(s[3]) for n, s in fixed.items()}
        joins = {p for s in self.of if s[0] not in fixed for p in s[3] if p in fixed}
        self.common: dict[str, tuple[set[State], set[str]]] = {}
        for n in joins:
            path = {n} | _reach(up, n)
            self.common[n] = (
                {fixed[x] for x in path & fixed.keys()},
                path - fixed.keys(),
            )
        self.above = {s: {x[0] for x in self._before(s)} for s in self.open}
        before = to.copy()
        possible: dict[int, set[State]] = defaultdict(set)
        for published in self.line:
            possible[self.groups[published]].add(published)
        for state in self.open:
            row = self.of[state]
            matches = possible[self.groups[state]] | (
                self.line.keys() & self.later[state]
            )
            for twin in sorted(matches, key=index.__getitem__):
                if (
                    twin[0] != state[0]
                    and self._twins(state, twin)
                    and self._copy(state, twin)
                ):
                    row["out"] = to[state[0]] = twin[0]
                    where = self.line[twin]
                    self.warn("out", row, row["places"], to=twin[0], where=where)
                    break
        still = [s for s in self.open if not self.of[s]["out"]]
        if to != before:
            self.above = {s: {x[0] for x in self._before(s)} for s in self.open}
        rows = [self.of[s] for s in still]
        by_number: dict[str, list[State]] = defaultdict(list)
        for state in (*self.line, *still):
            by_number[state[0]].append(state)
        for sides in by_number.values():
            if len(sides) > 1 and any(s in self.open for s in sides):
                self._versions(sides)
        self._several(still)
        by_place: dict[str, list[Row]] = defaultdict(list)
        for row in rows:
            for where in row["places"]:
                by_place[where].append(row)
        rings: dict[int, list[str]] = {}
        for place in self.look.places:
            key = id(place.files)
            if key not in rings:
                rings[key] = view.ring(by_place[place.name])
            if ring := rings[key]:
                self.warn("ring", {"number": ring[0]}, [place.name], ring=ring)
        for row in rows:
            for parent in row["parents"]:
                if parent not in by_number:
                    number = to.get(parent, "")
                    self.warn("parent", row, row["places"], parent=parent, to=number)
        self._objects(still)
        return self.warnings

    def _versions(self, sides: list[State]) -> None:
        """Several contents under one number. Only what another one was made of is older. All others stand side by side."""
        newer = {
            s: [o for o in sides if o in self.later[s] and s not in self.later[o]]
            for s in sides
        }
        tips: list[State] = []
        older: dict[State, set[str]] = defaultdict(set)
        published = {
            s for s in sides if s in self.line and not self.line[s].startswith("local ")
        }
        for state in sides:
            if state in self.open and newer[state]:
                # A published successor matters even if a branch changed it again.
                last = next((o for o in newer[state] if o in published), None)
                if last is None:
                    last = next(o for o in newer[state] if not newer[o])
                older[last].update(self.of[state]["places"])
            else:
                tips.append(state)
        for last, places in older.items():
            row = self.of[last]
            self.warn(
                "older",
                row,
                places,
                by=view.at(row),
                status_only=last not in published,
                version=(self.line.get(last, ""), last),
            )
        if len(tips) > 1:
            rows = [self.of[s] for s in tips]
            on = {place for row in rows for place in row["places"]}
            both = [f"{r['name'] or 'without a name'} ({view.at(r)})" for r in rows]
            # A join can give the same migration another parent. A group alone doesn't prove the bodies match.
            versions = sorted(
                {
                    (
                        s[1],
                        s[2],
                        self.of[s].get("file", ""),
                        self.line[s] if s in published else "",
                    )
                    for s in tips
                }
            )
            parent_only = (
                len(versions) == 1
                and not published
                and not any(r["problem"] for r in rows)
                and sum(len(r["places"]) for r in rows) == len(on)
            )
            # The original writer still has a stake when another branch updated their file and a third used its number.
            for places in older.values():
                on.update(places)
            self.warn(
                "clash",
                rows[-1],
                on,
                sides=both,
                where=[
                    r.get("owner") or next(iter(r.get("edited", ())), view.at(r))
                    for r in rows
                ],
                names=len({s[1] for s in tips}),
                status_only=parent_only,
                version=versions,
            )

    def _before(self, state: State) -> set[State]:
        """All that a migration follows: on the lines and on its own branches, or else wherever it is."""
        on = self.on[state]

        def near(number: str) -> set[State]:
            return {
                s
                for s in self.by_number.get(number, ())
                if not self.on[s] or not on.isdisjoint(self.on[s])
            }

        seen: set[str] = set()
        found, ahead = set[State](), [*state[3]]
        while ahead:
            number = ahead.pop()
            if number in seen:
                continue
            seen.add(number)
            if common := self.common.get(number):
                found.update(common[0])
                ahead.extend(common[1])
                continue
            fresh = near(number)
            if not fresh and number not in self.to.values():
                fresh.update(self.by_number.get(number, ()))
                if number in self.to:
                    fresh.update(near(self.to[number]))
            found |= fresh
            ahead += [up for one in fresh for up in one[3]]
        return found

    def _twins(self, a: State, b: State) -> bool:
        """Whether b was made of a, or has its name and does the same. Whoever follows it does it again on purpose."""
        alike = b in self.later[a] or (self._one(a, b) and a[2] == b[2])
        return alike and b[0] not in self.above[a]

    def _copy(self, a: State, b: State) -> bool:
        """Whether a can go because b is there. A commit proves it. Otherwise b has to follow all that a follows, since
        nobody takes in a migration without that."""
        if b in self.later[a] or a in self.later[b]:
            return True
        there, mine = self._before(b), self._before(a) & self.open.keys()
        return all(any(self._twins(one, s) for s in there) for one in mine)

    def _share(self, a: State, b: State) -> bool:
        """Whether two of one name can be meant as one: unless both say what they change and share none of it."""
        one, two = self.said[a], self.said[b]
        mine, theirs = {*one.tables, *one.functions}, {*two.tables, *two.functions}
        return not mine or not theirs or bool(mine & theirs)

    def _one(self, a: State, b: State) -> bool:
        return self.groups[a] == self.groups[b]

    def _apart(self, a: State, b: State) -> bool:
        """Two numbers, and neither follows the other. Whoever follows it knows it and means it so."""
        above = self.above
        return a[0] != b[0] and b[0] not in above[a] and a[0] not in above.get(b, ())

    def _several(self, still: list[State]) -> None:
        """Several numbers for one migration, for one content or for one name."""
        found: dict[tuple[str, object], dict[str, Row]] = defaultdict(dict)
        # Only a shared name, content or group can match. Preserve the original order within those candidates.
        candidates: dict[object, set[int]] = defaultdict(set)
        states = [*self.line, *still]
        for i, state in enumerate(states):
            candidates[self.groups[state]].add(i)
            if state[1]:
                candidates[("name", state[1])].add(i)
            candidates[("logic", state[2])].add(i)
        for a in still:
            possible = candidates[self.groups[a]] | candidates[("name", a[1])]
            if self.said[a].acts:
                possible |= candidates[("logic", a[2])]
            for i in sorted(possible):
                b = states[i]
                if not self._apart(a, b):
                    continue
                one = self._one(a, b) and b in self.open
                if one and self._copy(a, b) and self._copy(b, a):
                    what = "numbers", self.groups[a]
                elif a[2] == b[2] and self.said[a].acts:
                    what = "again", a[2]
                elif a[1] and a[1] == b[1] and self._share(a, b):
                    what = "alike", a[1]
                else:
                    continue
                found[what] |= {a[0]: self.of[a], b[0]: self.of[b]}
        for (kind, _), sides in found.items():
            # First what is open, and there first what has its real number.
            rows = sorted(
                sides.values(),
                key=lambda r: (not r["places"], r["placeholder"], r["number"]),
            )
            real = sum(not r["placeholder"] for r in rows)
            line = not rows[-1]["places"]
            red = real != 1 if kind == "numbers" else line and kind == "alike"
            name = "{number} {name} ({at})" if kind == "again" else "{number} ({at})"
            said = [name.format(**r, at=view.at(r)) for r in rows]
            on = {place for r in rows for place in r["places"]}
            self.warn(kind, rows[0], on, red, sides=said, numbers=list(sides))

    def _objects(self, still: list[State]) -> None:
        """Two migrations that write one function, or change one table, and neither knows the other."""

        def strangers(a: State, b: State) -> bool:
            return self._apart(a, b) and not self._one(a, b) and a[1] != b[1]

        for kind in ("function", "table"):
            writers: dict[str, list[State]] = defaultdict(list)
            for state in still:
                for name in self.of[state][kind + "s"]:
                    writers[name].append(state)
            together: dict[tuple[tuple[str, str], ...], tuple[list[str], set[str]]] = {}
            for name, all_ in writers.items():
                found = [self.of[a] for a in all_ if any(strangers(a, b) for b in all_)]
                first = {row["number"]: row for row in reversed(found)}
                who = tuple((n, view.at(first[n])) for n in sorted(first))
                about = together.setdefault(who, ([], set()))
                about[0].append(name)
                about[1].update(
                    *([r["owner"]] if r["owner"] else r["places"] for r in found)
                )
            together.pop((), None)
            for who, (names, places) in together.items():
                row = {"number": who[0][0]}
                self.warn(
                    kind,
                    row,
                    places,
                    kind == "function",
                    names=names,
                    who=tuple(f"{n} ({at})" for n, at in who),
                    numbers=[n for n, _ in who],
                )

    def published(self, label: str, ref: str) -> Row:
        """Look at each line by itself. Different ends on two lines need not mean a split on either one."""
        states = [self.known[oid] for oid in self.held[label].values()]
        rows = [self.of[state] for state in states if state in self.of]
        heads = view.ends(rows)
        line: Row = dict(label=label, ref=ref, heads=heads)
        if label.startswith("local "):
            return line
        issues: list[str] = []
        counts = Counter(r["number"] for r in rows)
        if twice := sorted(
            (n for n, count in counts.items() if count > 1), key=view.order
        ):
            issues.append(f"several files use {view.listed(twice)}")
        if len(heads) > 1:
            issues.append(f"{len(heads)} ends, {view.listed(heads)}")
        if ring := view.ring(rows):
            issues.append(f"{view.listed(ring)} form a cycle")
        if issues:
            line["issues"] = issues
        return line


def _given(look: _Look, folder: _Folder, kept: Row) -> dict[str, Row]:
    """What the line did with numbers that it has no more: under which name it gave the file another one in the same
    commit, and all that was in that file on the line."""
    names = {state[1]: state[0] for state in folder.line if state[1]}
    asked = {p for state in folder.open for p in state[3]}
    asked -= {row["number"] for row in folder.rows}
    asked |= {s[0] for s in folder.open if names.get(s[1], s[0]) != s[0]}
    tips = [tip for *_, tip in look.lines]
    # What was found stays so. What was not found can come with the next commit on the line.
    before = kept.get("given", {}).items()
    known = {n: p for n, p in before if p["name"] or kept["tips"] == tips}
    found = {n: known.get(n, {"name": "", "oids": []}) for n in asked}
    if left := asked - known.keys():
        specs = [f":(glob){folder.folder}/{number}[_-]*.py" for number in sorted(left)]
        for about in _log(look, "--full-diff", "--", *specs, tips=tips).values():
            changed = [(p.rpartition("/")[2], o, new) for p, o, new in about.changes]
            come = {name_of(file) for file, _, after in changed if after}
            for file, olds, after in changed:
                if (past := found.get(number_in(file))) and number_in(file) in left:
                    past["oids"] += [*olds, after] if after else olds
                    if not after and name_of(file) in come:
                        past["name"] = name_of(file)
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
    where: dict[str, list[str]] = defaultdict(list)
    for r in still:
        where[key(r)].append(f"{r['number']} on {view.at(r)}")
    for (name, place), about in said.items():
        others = where[name]
        old = about["at"] < now - DROPPED_S or (others and place not in here)
        if not (old or name in published or (name, place) in has):
            now_ = [*dict.fromkeys(others)]
            found.append({**about, "deleted": place not in here, "now": now_})
    return found


def _people(config: paths.HarnessPaths, ws: Path, look: _Look) -> dict[str, Row]:
    """Which work item and threads belong to each branch, as far as anybody wrote it down."""
    found: dict[str, Row] = {}
    for p in look.places:
        about = dict(checkout=p.checkout, branch=p.branch)
        found[p.name] = {**about, "unit": "", "threads": [], "files": {}}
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
    except _ERRORS as exc:
        look.unread.append(f"who works where ({_code(exc)})")
    return found


def _code(exc: Exception) -> str:
    return exc.code if isinstance(exc, HarnessError) else type(exc).__name__


def settings_of(ws: Path) -> Row:
    return validate(workspace_policy.load_section(ws, "migrations"))


def read(config: paths.HarnessPaths, ws: Path, repo: Path, also: str = "") -> list[Row]:
    """The maps of one repository, one for each folder of migrations. They are kept for whoever asks next.

    `also` names a folder that is read even if nothing says that it holds migrations.
    """
    for left in (2, 1, 0):
        try:
            return _read(config, ws, repo, also)
        except HarnessError as exc:
            # A history that is rewritten meanwhile takes commits away. The next try sees the new one.
            if exc.code != "leak_git_failed" or not left:
                raise
    raise AssertionError


def _names(repo: Path) -> tuple[dict[str, str], list[str]]:
    """The branches and lines, and what nobody can read of them: such a branch can have any number, and so can a checkout
    that is on none. What is in a stash never counts.

    A number that is given twice goes to other people before anybody sees it. So here, and nowhere else, also a sentence
    of Git counts that nobody knows."""
    broken: dict[str, parity.Way] = {}
    remarks: list[str] = []
    refs, _ = parity.ref_inventory(repo, broken=broken, decides=True, remarks=remarks)
    shut = [str(way) for ref, way in broken.items() if ref != "refs/stash"]
    return refs, shut + remarks


def _read(config: paths.HarnessPaths, ws: Path, repo: Path, also: str) -> list[Row]:
    from harness_core.migration_giver import giver

    began = time.time()
    store = view.store(config.state, parity.store(repo))
    unread: list[str] = []
    known: dict[str, Facts] = {}
    kept: Row = {}
    copy: Row = {"at": 0, "slots": [], "next": {}, "numbers": {}}
    try:
        with view.opened(store) as db:
            rows_ = (
                view.kept(db, "look", "giver", "history", "trees", "logs") if db else {}
            )
            # One of an older harness does not have everything.
            copy |= rows_.get("giver", {})
            kept = rows_.get("look", {})
            if kept.get("version") == view.READER:
                kept.update(
                    {k: rows_[k] for k in ("history", "trees", "logs") if k in rows_}
                )
            elif kept.get("reader") != view.READER:
                kept = {}
            asked = "SELECT oid, said FROM facts WHERE reader = ?"
            for oid, said in db.execute(asked, (view.READER,)) if db else ():
                number, parents, *rest = json.loads(said)
                known[oid] = Facts(number, tuple(parents), *rest)
    except _ERRORS as exc:
        if not isinstance(exc, (OSError, sqlite3.OperationalError)):
            # It is broken. Nothing in it is missed, so it begins anew.
            for end in ("", "-wal", "-shm"):
                Path(f"{store}{end}").unlink(missing_ok=True)
            return _read(config, ws, repo, also)
        unread.append(f"what was kept ({_code(exc)})")
    with workspace_policy.only_shows():
        settings = settings_of(ws)
    refs, shut = _names(repo)
    unread += shut
    look = _Look(repo, settings, unread, known, kept, unsure=shut)
    trees = parity.worktrees(repo)
    _find_lines(look, refs, trees[0])
    _find_places(look, refs, trees)
    shallow = parity.history_cut(repo)
    if shallow:
        unread.append("the history here is cut off, so who came first can be wrong")
        look.kept.pop("history", None)
    folders = {also, *map(sensors.migration_folder, _published(look))}
    checkouts = [place.checkout for place in look.places if place.checkout]
    folders |= {one_name(Path(c), name) for c in checkouts for name in view.FOLDERS}
    if not (folders := folders - {""}):
        return []
    _history(look, folders)
    if shallow:
        look.past = {}
    people = _people(config, ws, look)
    key = radar.repo_key(repo, ws)
    slots: list[Row] = []
    there: Row = {}
    # Where the commits go to another machine and nothing published is here, the local line is as old as this copy.
    old = all(label.startswith("local ") for label, *_ in look.lines)
    with suppress(*_ERRORS):
        old = old and bool(machines.keeper(machines.load(config)))
    # Whoever makes the list has the file a moment before its tables. This waits for them.
    with suppress(*_ERRORS):
        locks.remember_numbers(config, repo, min(folders), ())
    try:
        slots = locks.list_migrations(
            config, ws, repo_rel=key, include_closed=True, strict=True
        )
        if machine := giver(config):
            # They are shown here, and nothing is decided by them.
            there = {"machine": machine, "at": copy.get("at", 0)}
            slots += [slot | {"copied": True} for slot in copy.get("slots", ())]
    except _ERRORS as exc:
        look.unsure.append(f"nobody can read what is reserved ({_code(exc)})")
    before = {m["folder"]: m for m in kept.get("maps", [])}
    maps, unsure = list[Row](), look.unsure
    for name in sorted(folders):
        look.unread, look.unsure = [*unread], [*unsure]
        last = before.get(name, {})
        folder = _Folder(look, name, people)
        here: list[Row] = []
        for slot in slots:
            # The older ones do not say their folder. Where there are several, what they follow does.
            up = digits(slot["parent_revision"])
            mine = up in folder.numbers or len(folders) == 1
            if slot["folder"] == name or (mine and not slot["folder"]):
                here.append(slot)
                if "copied" not in slot:
                    folder.numbers |= {digits(slot["revision"])} - {""}
        seen = folder.numbers
        try:
            seen = locks.remember_numbers(config, repo, name, seen)
        except _ERRORS as exc:
            look.unsure.append(f"nobody can read the list of numbers ({_code(exc)})")
        lines_ = [r for r in folder.rows if not r["places"]]
        tips_ = view.ends(lines_) or view.ends(folder.rows)
        if tips_ and not any(map(digits, tips_)):
            look.unsure.append("this folder has IDs and no numbers")
        width = max((len(digits(tip)) for tip in tips_), default=0) or 4
        given = _given(look, folder, last)
        rows = folder.rows[::-1]
        names = {k: r for r in rows for k in (r["name"], digits(r["number"]))}
        reserved = list[Row]()
        over: dict[str, list[str]] = {"landed": [], "unseen": []}
        seen_open = {
            digits(r["number"]) for r in last.get("migrations", ()) if r["places"]
        }
        # What was somebody else's at the last look. A line and a closed ticket no longer say so.
        others = {w["number"] for w in last.get("warnings", ()) if w["kind"] == "held"}
        for slot in filter(is_open, here):
            # A reservation stays at its number when its migration moves on.
            row = names.get(slot["slug"] or slot["revision"])
            if row and slot["given_by"]:
                if view.foreign(slot["owner_thread"], row, slot["revision"] in others):
                    of = view.whose(row)
                    folder.warn("held", row, row["places"], slot=slot, at=of)
                    row = None
                elif not row["places"]:
                    # So nobody has to close it. Where nobody saw whose it is, somebody has to look once.
                    seen_ = slot["status"] == "reserved" and (
                        slot["revision"] in seen_open or "copied" in slot
                    )
                    over["landed" if seen_ else "unseen"].append(slot["revision"])
                    if not seen_:
                        of = view.whose(row)
                        folder.warn("unseen", row, [], False, slot=slot, at=of)
                    continue
            if slot["status"] != "reserved":
                continue
            now = f"{row['number']} ({view.at(row)})" if row else ""
            reserved.append(slot | {"now": now})
        with suppress(*_ERRORS):
            nobody = radar.Actor("", "", False)
            for status, numbers in over.items():
                # harness: allow-loop-io two ways in which a number is over, whatever the size of the list
                locks.close_migration_slots(
                    config, ws, nobody, numbers, repo_rel=key, status=status, force=True
                )
        top = max((int(digits(r["number"]) or 0) for r in lines_), default=0)
        high = view.highest(settings, top, {*seen, *copy["numbers"].get(name, ())})
        for row in folder.rows:
            far = int(digits(row["number"]) or 0) > high
            if far and row["places"] and not row["placeholder"]:
                folder.warn("far", row, row["places"])
        m = dict(
            repo=key,
            folder=name,
            giver=there,
            at=began,
            lines=[folder.published(label, ref) for label, ref, _ in look.lines],
            tips=[tip for *_, tip in look.lines],
            old_copy=old,
            rules=settings | {"width": width},
            top=top,
            writing=[
                f"{r['number']} ({view.at(r)})" for r in folder.rows if r.get("loose")
            ],
            warnings=folder.compare(given, last),
            migrations=folder.rows,
            given=given,
            dropped=_dropped(folder.rows, people.keys(), last, began),
            reserved=reserved,
            places=folder.people,
            unsure=look.unsure,
            unread=look.unread,
            computed=folder.computed,
        )
        fresh = copy.get("at", 0) > began - 60
        # That machine does not know what nobody can read here.
        sure = there and fresh and not look.unsure
        number = copy["next"].get(name) if sure else ""
        maps.append(m | {"next": view.suggestion(m, seen, number)})
    if workspace_policy.doubt(ws):
        problem = "nobody knows which settings hold here, so this map is not kept"
    else:
        problem = _keep(config, ws, store, look, maps)
    for m in maps:
        m["unread"] += [problem] if problem else []
        m["seconds"] = round(time.time() - began, 2)
    return maps


def hidden(repo: Path) -> str:
    """Why a branch here can have a folder or a number that nobody sees. Empty where each of them can be read."""
    _, shut = _names(repo)
    if shut:
        return f"not clear, {shut[0]}"
    gone = git_packs.lost(repo)
    return f"not clear, {gone} {gone.way}".rstrip(".") if gone else ""


def unclear(repo: Path, exc: HarnessError) -> str:
    """Why nobody can tell a number where Git failed at the map: which commit is gone, if it is one that has a name."""
    if exc.code != "leak_git_failed":
        raise exc
    if exc.detail.get("reason") == "timeout":
        return "not clear, Git did not answer in time. Ask again"
    with suppress(HarnessError):
        if why := hidden(repo):
            return why
    return f"not clear. {parity.unreadable(repo)}".rstrip(".")


def is_open(slot: Row) -> bool:
    """Whether somebody still has to read of a reservation."""
    fresh = slot["updated_at"] > time.time() - DROPPED_S
    return slot["status"] == "reserved" or (slot["status"] == "unseen" and fresh)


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
            "at:" + p.checkout: [view.for_turn(m, p.name) for m in maps]
            for p in look.places
            if p.checkout
        }
        rows["at:"] = [view.part(m, "") for m in maps]
        rows = {"at:": []} if quiet else rows
        rows["ledger"] = str(locks.db_path(config, look.repo))
        # Once for all, as it can be long. In the parts it is empty, for the version before.
        rows["reserved"] = {
            m["folder"]: [s for s in m["reserved"] if not s["now"]] for m in maps
        }
        # The clock moves even if no file did. A small row for that keeps a refresh from rewriting every worktree.
        at = maps[0]["at"]
        # An older reader only sees the time inside a summary. Give it a conservative date during the upgrade.
        since = look.kept.get("since", at)
        for key, parts in rows.items():
            if key.startswith("at:"):
                for part in parts:
                    part["at"] = since
        rows["read"] = at
        rows["look"] = dict(
            maps=[m | {"at": since} for m in maps],
            since=since,
            version=view.READER,
            comparisons=look.comparisons,
        )
        rows.update(logs=look.logs, trees=look.trees, history=look.past)
        fresh = [(name, at, json.dumps(value)) for name, value in rows.items()]
        facts_ = [(view.READER, oid, json.dumps(look.facts[oid])) for oid in look.used]
        with view.writing(config.state, store) as db:
            newer = "SELECT 1 FROM kept WHERE name IN ('look', 'read') AND at > ?"
            if db.execute(newer, (at,)).fetchone():
                return ""
            db.execute(
                "DELETE FROM facts WHERE reader != ? OR oid NOT IN (SELECT value FROM json_each(?))",
                (view.READER, json.dumps([*look.used])),
            )
            size = db.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) // 3
            for group in batched(facts_, size):
                values = ",".join(["(?,?,?)"] * len(group))
                # harness: allow-loop-io each batch uses up to the connection's limit of bound values
                db.execute(
                    f"""INSERT INTO facts(reader, oid, said) VALUES {values}
                       ON CONFLICT(reader,oid) DO UPDATE SET said=excluded.said WHERE facts.said!=excluded.said""",
                    tuple(chain.from_iterable(group)),
                )
            view.replace_map(db, rows.keys())
            if not maps[0]["giver"]:
                db.execute("DELETE FROM kept WHERE name = 'giver'")
            for batch in batched(fresh, size):
                values = ",".join(["(?,?,?)"] * len(batch))
                # harness: allow-loop-io one statement for each batch of worktrees
                db.execute(
                    f"""INSERT INTO kept(name, at, said) VALUES {values}
                       ON CONFLICT(name) DO UPDATE SET at=excluded.at, said=excluded.said WHERE kept.said!=excluded.said""",
                    tuple(chain.from_iterable(batch)),
                )
    except _ERRORS as exc:
        return f"this map could not be kept ({_code(exc)}), so the next look reads everything again"
    return ""


def of_workspace(
    config: paths.HarnessPaths,
    ws: Path,
    only: str = "",
    git: Path | None = None,
) -> list[Row]:
    """The maps of every repository of a workspace that has migrations, or of one of them. Whoever changes something by
    them needs all of them, so one that cannot be opened is refused. `each` is for whoever only shows them."""
    maps, broken = each(config, ws, only, git)
    for exc in broken.values():
        raise exc
    return maps


def each(
    config: paths.HarnessPaths, ws: Path, only: str = "", git: Path | None = None
) -> tuple[list[Row], dict[Path, parity.Broken]]:
    """These maps, and the repositories that Git cannot read, each with the reason. Any other trouble, such as a setting
    that makes no sense, is refused all the same."""
    ws = radar.canonical_workspace(ws)
    # Where only a worktree of a repository lies here, the map is that of the repository, by either name.
    names: dict[Path, set[str]] = {}
    for at in parity.members(ws):
        main = radar.repo_owner(at) or at
        called = {n for one in (at, main) for n in (one.name, radar.repo_key(one, ws))}
        names.setdefault(main, {""}).update(called)
    asked = (repo for repo, called in names.items() if only in called)

    def maps(repo: Path) -> list[Row]:
        # Where `.git` is a folder, only reading in it shows whether Git can.
        return read(config, ws, repo) if git in (None, parity.store(repo)) else []

    found, broken = parity.apart(asked, maps)
    for exc in broken.values():
        if not isinstance(exc, HarnessError) or exc.code != "leak_git_failed":
            raise exc
    return [m for some in found.values() for m in some], broken


def _compact(store: Path) -> None:
    """Only the background reader can spare the time and temporary room for a second copy."""
    if not store.is_file():
        return
    with files.connection(store, 0, write=True) as db:
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        free = db.execute("PRAGMA freelist_count").fetchone()[0]
        size = db.execute("PRAGMA page_size").fetchone()[0]
        if 2 * free > pages and shutil.disk_usage(store).free > 2 * pages * size:
            db.execute("VACUUM")


def _report(config: paths.HarnessPaths, at: Path, git: Path, maps: list[Row]) -> None:
    """One desk line for this repository, from the machine that keeps the commits. Only the background reader writes it."""
    from harness_core import desk, own_changes, shared, threads, who_hears

    state = config.state
    sender = desk.NOTICED + "migrations:" + view.store(state, git).stem
    issues = [f"{m['folder']} · {issue}" for m in maps for issue in view.on_line(m)]
    issues += [
        f"{m['folder']} · published {w['number']} belongs to another reservation"
        for m in maps
        if any(not line["label"].startswith("local ") for line in m["lines"])
        for w in m["warnings"]
        if w["kind"] == "held" and not w["places"]
    ]
    # A healthy repository usually has nothing to clear. Don't build the world or read history for it.
    with view.opened(desk.store(state)) as db:
        query = "SELECT unit, text, at, lead FROM desk_lines WHERE thread = ?"
        old = db.execute(query, (sender,)).fetchone() if db else None
    if issues and (keeper := shared.place(config)) and not keeper.here:
        issues = []
    if not issues and not old:
        return
    lines: dict[str, tuple[str, float]] = {}
    lead = None
    now = time.time()
    if issues:
        if not (here := threads.machine()):
            return
        repo = radar.repo_owner(at) or at
        world = desk.world(state, here)
        # An automatic writer works in the repository and has no lead of its own. Follow the ordinary project route.
        world.repos[here, sender] = [own_changes.identity(repo)]
        if not (lead := who_hears.of(world, (here, sender)).whom):
            return
        unit = desk.clean(f"Migrations in {repo.name}", "repository")
        more = ". See `harness migration status --all`."
        detail = threads.one_line(view.listed(issues), desk.LETTERS - len(more))
        text = desk.clean(detail + more, "published migrations")
        when = now
        if old and old[:2] == (unit, text):
            if old[3] == "\t".join(lead):
                return
            when = old[2]
        lines[unit] = text, when
    with desk.writing(state) as db:
        desk.reports(db, sender, lead, lines)
    desk.spread(state, now)


def reader() -> None:
    """Read one repository again, in a process of its own that a turn has started. One at a time, and never for long."""

    def late(*_: object) -> None:
        # Should the way out take long as well, the next signal ends the process.
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.alarm(READER_S // 10)
        raise view.Late

    from harness_core.migration_giver import refresh_if_old

    signal.signal(signal.SIGALRM, late)
    signal.alarm(READER_S)
    os.nice(19)
    config = paths.resolve()
    root = config.state / "migrations"
    try:
        with files.exclusive_lock(root / "reading.lock", timeout_s=0):
            for note in sorted(root.glob("*.pending"), key=lambda p: p.stat().st_mtime):
                # Each repository gets a turn, even if the last one used the rest of the minute.
                folder = Path(os.fsdecode(note.read_bytes()))
                note.unlink(missing_ok=True)
                for at, git in view.checkouts(folder):
                    if view.store(config.state, git).with_suffix(".pending") != note:
                        continue
                    with suppress(*_ERRORS):
                        refresh_if_old(config, radar.canonical_workspace(folder))
                    maps, broken = each(
                        config, radar.resolve_workspace(folder, config=config), git=git
                    )
                    if not broken:
                        with suppress(*_ERRORS):
                            _report(config, at, git, maps)
                    with suppress(sqlite3.OperationalError, OSError):
                        _compact(view.store(config.state, git))
    except HarnessError as exc:
        # Another one reads already.
        if exc.code != "state_lock_busy":
            raise
