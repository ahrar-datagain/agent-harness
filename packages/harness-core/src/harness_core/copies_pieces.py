import hashlib
import os
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Generator, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from graphlib import TopologicalSorter
from itertools import batched
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import hidden_files, own_changes, parity
from harness_core.copies_allowed import NAMED, PART, SAID, why_not
from harness_core.errors import HarnessError
from harness_core.leak.model import LeakError
from harness_core.leak.repository import OID, git, lines, within
from harness_core.move_there import SCAN_SETTINGS, scan_problem
from harness_core.skills import tree

SHARED: Final = 5
STATUS_S: Final = 60.0

BRANCH: Final = "branch"
STASH: Final = "stash"
FOLDER: Final = "folder"
OLD: Final = "old state"

STAGED: Final = "staged"
UNDER: Final = "under"
UNTRACKED: Final = "in no commit"

_HEADS: Final = "refs/heads/"
_REMOTES: Final = "refs/remotes/"
_STASH: Final = "refs/stash"
_MAIN: Final = ("main", "master")
ASKED: Final = "asked"
FETCHED: Final = "fetched"
TOLD: Final = "told"
_BUSY: Final = {
    "rebase-merge": "a rebase",
    "rebase-apply": "a rebase",
    "MERGE_HEAD": "a merge",
    "CHERRY_PICK_HEAD": "a cherry-pick",
    "REVERT_HEAD": "a revert",
}


class Commit(NamedTuple):
    tree: str
    parents: tuple[str, ...]
    when: int
    said: str


class Row(NamedTuple):
    path: str
    mode: str
    oid: str
    was: str = ""
    before: str = ""


class Open(NamedTuple):
    path: str
    how: str
    was: str = ""
    before: str = ""
    mode: str = ""
    oid: str = ""
    stands: str | None = None


NEW: Final = "new"
CHANGED: Final = "changed"
GONE: Final = "deleted"
CONFLICT: Final = "in conflict"
UNCHECKED: Final = "not compared"
PRIVATE: Final = "Private submodule work excluded by name. Keep the originals"
UNCERTAIN: Final = (
    "Ownership of a private folder could not be verified. Keep the originals"
)


def private_part(path: str) -> bool:
    return why_not(path, PART, False) in (NAMED, SAID)


@dataclass
class Checkout:
    at: Path
    head: str
    branch: str
    files: list[Open] = field(default_factory=list[Open])
    busy: str = ""
    trouble: str = ""
    inside: list[Path] = field(default_factory=list[Path])
    stamp: hidden_files.IndexStamp | None = None

    @property
    def root(self) -> Path:
        return self.stamp.root if self.stamp else self.at

    def incomplete(self, why: str) -> None:
        if why not in self.trouble:
            self.trouble = ". ".join(filter(None, (self.trouble, why)))

    def unchanged(self, main: Path) -> bool:
        if not (before := self.stamp):
            return True
        owner = main if self.at != main else None
        with suppress(HarnessError, OSError, ValueError):
            now = hidden_files.index_stamp(self.at, main=owner)
            if before.directory[-2:] == now.directory[-2:] and before._replace(directory=now.directory, index_key=now.index_key) == now:  # fmt: skip
                return True
        self.incomplete(
            "The checkout changed before it was read. Keep the originals and try again"
        )
        self.inside.clear()
        self.files.clear()
        self.stamp = None
        return False


type Pair = tuple[str, str]


@dataclass
class Piece:
    kind: str
    name: str
    tip: str
    stands: str
    base: str
    when: float
    pair: Pair
    under: Pair = ("", "")
    own: list[str] = field(default_factory=list[str])
    aside: list[tuple[str, Row]] = field(default_factory=list[tuple[str, Row]])
    lost: list[str] = field(default_factory=list[str])
    checkout: Checkout | None = None


class Line(NamedTuple):
    stands: str
    base: str
    pair: Pair
    own: list[str]


class Stand(NamedTuple):
    oid: str
    when: float
    how: str


class Known(NamedTuple):
    lines: Mapping[str, tuple[str, float]] = {}
    told: Mapping[str, float] = {}


@dataclass
class Work:
    repo: Path
    commits: dict[str, Commit]
    pieces: list[Piece]
    shared: dict[str, Line]
    server: dict[str, Stand]
    lost: list[str]
    held: int
    others: dict[str, int]
    reached: set[str]
    moved: dict[str, str]
    stale: set[str]
    folders: list[Checkout]

    @property
    def inside(self) -> list[Path]:
        return [at for one in self.folders for at in one.inside]


def number(data: bytes, long: bool) -> str:
    kind = hashlib.sha256 if long else hashlib.sha1
    return kind(b"blob %d\0" % len(data) + data).hexdigest()


def failed(why: str) -> LeakError:
    return LeakError("leak_git_failed", rule="G.2", detail={"reason": why})


_NOBODY: Final = "000000"
AT_ONCE: Final = 200


def _rows(raw: str, at: int) -> tuple[list[Row], int]:
    found: list[Row] = []
    while raw.startswith(":", at):
        about, path, at = _until(raw, at)
        was, mode, before, oid, _ = about[1:].split(" ")
        now = ("", "") if mode == _NOBODY else (mode, oid)
        then = ("", "") if was == _NOBODY else (was, before)
        found.append(Row(path, *now, *then))
    return found, at


def _until(raw: str, at: int) -> tuple[str, str, int]:
    first = raw.index("\0", at)
    second = raw.index("\0", first + 1)
    return raw[at:first], raw[first + 1 : second], second + 1


def changes(
    repo: Path, pairs: Iterable[Pair]
) -> Generator[tuple[Pair, list[Row] | None]]:
    for these in batched(sorted({*pairs}), AT_ONCE):
        yield from _changes(repo, these)


def _changes(
    repo: Path, pairs: Sequence[Pair]
) -> Generator[tuple[Pair, list[Row] | None]]:
    how = "diff-tree", "--stdin", "-r", "--raw", "--no-renames", "--no-abbrev", "-z"
    data = "".join(f"{a} {b}\n" for a, b in pairs).encode()
    try:
        raw, at = own_changes.ask(repo, *how, data=data), 0
    except LeakError:
        if len(pairs) == 1:
            yield pairs[0], None
            return
        half = len(pairs) // 2
        yield from _changes(repo, pairs[:half])
        yield from _changes(repo, pairs[half:])
        return
    for pair in pairs:
        head = " ".join(pair) + "\n"
        found = None
        if raw.startswith(head, at):
            found, at = _rows(raw, at + len(head))
        yield pair, found
    if at != len(raw):
        raise failed("protocol")


def _servers(repo: Path, mine: Collection[str]) -> list[str]:
    found: list[str] = []
    ours = {one.casefold() for one in mine}
    for row in own_changes.ask(repo, "remote", "-v").splitlines():
        name, _, where = row.partition("\t")
        at, _, way = where.rpartition(" (")
        host = re.match(
            r"(?:(?:https?|ssh|git)://(?:[^@/]*@)?([^:/]+)(?::\d+)?/|(?:[^@/:]*@)?([^:/]+):(?![/~]))[^/~]",
            at,
        )
        its = (host[1] or host[2]).casefold() if host else ""
        if way.startswith("fetch") and its not in ours and not _HERE.fullmatch(its):
            found.append(name)
    return found


_HERE: Final = re.compile(r"|localhost(\.localdomain)?|127(\.\d+){3}|0\.0\.0\.0")


def _wanted(servers: Collection[str], lasting: Collection[str]) -> set[str]:
    named = {one.removeprefix(_REMOTES) for one in lasting}
    return {f"{at}/{line}" for at in servers for line in _MAIN} | {
        one for one in named if one.partition("/")[0] in servers
    }


def ask_servers(
    repo: Path, lasting: Collection[str], mine: Collection[str]
) -> tuple[dict[str, str], list[str]]:
    servers = _servers(repo, mine)
    wanted = _wanted(servers, lasting)
    env = parity.git_environment(repo)
    del env["GIT_ALLOW_PROTOCOL"]
    if allowed := os.environ.get("GIT_ALLOW_PROTOCOL"):
        env["GIT_ALLOW_PROTOCOL"] = allowed
    env |= {"GIT_ASKPASS": "false", "SSH_ASKPASS": "false"}
    env["SSH_ASKPASS_REQUIRE"] = "force"
    found: dict[str, str] = {}
    silent: list[str] = []
    for at in servers:
        begin = f"{at}/"
        refs = {
            _HEADS + one.removeprefix(begin): one
            for one in wanted
            if one.startswith(begin)
        }
        try:
            raw = git(repo, "ls-remote", "--refs", "--", at, *sorted(refs), env=env)
        except HarnessError:
            silent.append(at)
            continue
        found |= dict.fromkeys(refs.values(), "")
        for row in raw.decode(errors="replace").splitlines():
            oid, _, ref = row.partition("\t")
            if ref in refs and OID.fullmatch(oid):
                found[refs[ref]] = oid
    return found, silent


def _fetched(repo: Path, line: str) -> float:
    how = "log", "-g", "-1", "--date=unix", "--format=%gd", _REMOTES + line, "--"
    said = re.search(r"@\{(\d+)", own_changes.ask(repo, *how))
    return float(said[1]) if said else 0.0


def behind(repo: Path, wanted: Collection[str]) -> dict[str, str]:
    asked_ = sorted({*wanted})
    if not asked_:
        return {}
    data = "".join(f"{one}^{{commit}}\n" for one in asked_).encode()
    said = own_changes.ask(repo, "cat-file", "--batch-check", data=data).splitlines()
    return {
        one: row.split()[0]
        for one, row in zip(asked_, said, strict=True)
        if row.split()[1:2] == ["commit"]
    }


_ONE: Final = "%m%H%x01%T%x01%P%x01%ct%x01%B"


def _walk(
    repo: Path, tips: Sequence[str], server: Collection[str]
) -> tuple[dict[str, Commit], set[str], set[str]]:
    if not tips:
        return {}, set(), set()
    data = lines([*tips, *("^" + one for one in sorted(server))])
    how = ("log", "--stdin", "-z", "--boundary", "--no-show-signature")
    try:
        raw = own_changes.ask(repo, *how, f"--format={_ONE}", data=data)
    except LeakError:
        if len(tips) == 1:
            return {}, set(), {*tips}
        half = len(tips) // 2
        one = _walk(repo, tips[:half], server)
        two = _walk(repo, tips[half:], server)
        return one[0] | two[0], one[1] | two[1], one[2] | two[2]
    found: dict[str, Commit] = {}
    edge: set[str] = set()
    for entry in raw.split("\0")[:-1]:
        oid, tree, parents, when, said = entry.split("\1", 4)
        found[oid[1:]] = Commit(tree, tuple(parents.split()), int(when), said.strip())
        if oid.startswith("-"):
            edge.add(oid[1:])
    return found, edge, set()


def _incomplete(warned: Sequence[str], rows: Sequence[str]) -> tuple[bool, set[str]]:
    failed: set[str] = set()
    partial = False
    for line in warned:
        if not scan_problem(line):
            continue
        if folder := re.fullmatch(
            r"warning: could not open directory '(.+/)': .+", line
        ):
            path = folder[1] + "file.py"
        elif access := re.fullmatch(r"warning: unable to access '(.+)': .+", line):
            path = access[1]
        elif line.startswith(("warning:", "error:", "fatal:")):
            partial = True
            continue
        else:
            failed.add(line.rpartition(": ")[0])
            continue
        if why_not(path, "", False) != NAMED:
            partial = True
    unreadable: set[str] = set()
    if failed:
        for row in rows:
            path = row.partition("\t")[2]
            if (
                path
                and path.rpartition("\n")[2] in failed
                and why_not(path, "", False) != NAMED
            ):
                unreadable.add(path)
    return partial or bool(unreadable), unreadable


def _removed_parts(at: Path, head: str, warned: list[str]) -> dict[str, str]:
    if not head:
        return {}
    how = "diff-index", "--cached", "--diff-filter=D", "--no-renames", "--no-abbrev"
    how += "--ignore-submodules=none", "-z", head, "--"
    raw = own_changes.ask(at, *how, warned=warned)
    deleted, end = _rows(raw, 0)
    if end != len(raw):
        raise failed("eof")
    return {
        one.path: one.before
        for one in deleted
        if one.was == PART and private_part(one.path)
    }


def _former(at: Path, head: str, paths: set[str]) -> set[str]:
    if not head or not paths:
        return set()
    how = "--literal-pathspecs", "log", "--raw", "-m", "--full-history", "--format="
    how += "--no-ext-diff", "--no-textconv", "--no-show-signature"
    how += "--no-renames", "--diff-filter=DT", "--no-abbrev", "-z", head, "--"
    warned: list[str] = []
    raw = own_changes.ask(at, *how, *sorted(paths), warned=warned)
    deleted, end = _rows(raw, 0)
    if end != len(raw) or warned or parity.history_cut(at):
        raise failed("eof")
    return {one.path for one in deleted if one.was == PART and one.path in paths}


def ownership(at: Path, paths: set[str]) -> tuple[hidden_files.IndexStamp, set[str]]:
    before = hidden_files.index_stamp(at)
    warned: list[str] = []
    listed = own_changes.ask(at, *hidden_files.LISTED, warned=warned)
    parts = {
        row.partition("\t")[2] for row in listed.split("\0") if row[2:].startswith(PART)
    }
    head = own_changes.ask(at, "rev-parse", "--verify", "HEAD", warned=warned).strip()
    parts.update(_removed_parts(at, head, warned))
    parts.update(_former(at, head, paths - parts))
    if warned or before != hidden_files.index_stamp(at):
        raise parity.UnsafeCheckout(at)
    return before, paths & parts


def _outside(checkout: Checkout, rows: Sequence[str]) -> list[str]:
    at = checkout.root
    try:
        with tree.directory(at) as folder, os.scandir(folder) as entries:
            names = {
                entry.name
                for entry in entries
                if entry.is_dir(follow_symlinks=False) and private_part(entry.name)
            }
    except PermissionError:
        checkout.incomplete("The folder could not be listed. Keep the originals")
        return []
    if not names:
        return []
    names.difference_update(row.partition("\t")[2].partition("/")[0] for row in rows)
    try:
        hidden = _former(at, checkout.head, names)
    except HarnessError, OSError, ValueError:
        checkout.incomplete(UNCERTAIN)
        hidden = names
    else:
        if hidden:
            checkout.incomplete(PRIVATE)
        for name in names - hidden:
            dot = at / name / ".git"
            if os.path.lexists(dot):
                hidden.add(name)
                if not dot.is_dir(follow_symlinks=False) or (
                    checkout.stamp and checkout.stamp.folder != at / ".git"
                ):
                    checkout.incomplete(UNCERTAIN)
    return [f":(exclude,top,literal){name}" for name in sorted(hidden)]


def _open(checkout: Checkout) -> None:
    at = checkout.root
    warned: list[str] = []
    listed = own_changes.ask(at, *hidden_files.LISTED, warned=warned)
    rows = listed.split("\0")
    parts = {row.partition("\t")[2] for row in rows if row[2:].startswith(PART)}
    removed = _removed_parts(at, checkout.head, warned)
    outside = _outside(checkout, rows)
    private = {path for path in parts if private_part(path)} | removed.keys()
    if private:
        checkout.incomplete(PRIVATE)
        rows = [row for row in rows if row.partition("\t")[2] not in private]
    heads, uncertain = hidden_files.submodules(at, parts - private)
    checkout.inside = [at / one for one in sorted(heads)]
    status = "status", "--porcelain=v2", "-z", "-uall", "--no-renames", "--branch"
    raw, unknown = hidden_files.ask(
        at,
        hidden_files.marked(at, rows)._replace(removed=removed),
        *(word for setting in SCAN_SETTINGS for word in ("-c", setting)),
        *status,
        "--no-ahead-behind",
        "--ignore-submodules=dirty",
        "--",
        *outside,
        rows=rows,
        warned=warned,
        skip=uncertain | private,
    )
    partial, unreadable = _incomplete(warned, rows)
    unknown |= unreadable
    if partial:
        checkout.incomplete(
            "Git could not list all open files. Keep the originals and check folder access"
        )
    if uncertain:
        checkout.incomplete(
            "A submodule could not be checked. Keep the originals and check its folder"
        )
    found: dict[str, Open] = {}
    for row in raw.split("\0"):
        match row[:1]:
            case "#":
                _, about, value = row.split(" ", 2)
                value = "" if value in ("(initial)", "(detached)") else value
                if about == "branch.oid":
                    checkout.head = value
                elif about == "branch.head":
                    checkout.branch = value
            case "1":
                _, xy, _, was, staged, mode, before, oid, path = row.split(" ", 8)
                how = GONE if mode == _NOBODY else CHANGED if before.strip("0") else NEW
                then = (was, before) if before.strip("0") else ("", "")
                if path in unknown:
                    how = UNCHECKED
                twice = (
                    xy[0] != "."
                    and (xy[1] != "." or path in unknown)
                    and staged != _NOBODY
                )
                also = (staged, oid) if twice else ("", "")
                stands = heads.get(path, oid) if mode == PART else None
                found[path] = Open(path, how, *then, *also, stands)
            case "u":
                _, _, _, _, was, _, _, _, before, _, path = row.split(" ", 10)
                then = (was, before) if before.strip("0") else ("", "")
                found[path] = Open(path, CONFLICT, *then)
            case "?":
                path = row[2:]
                then = (found[path].was, found[path].before, _NOBODY) if path in found else ()  # fmt: skip
                found[path] = Open(path, CHANGED if any(then) else NEW, *then)
            case _:
                pass
    if left := unknown - found.keys():
        if checkout.head:
            try:
                tree = own_changes.ask(at, "ls-tree", "-r", "-z", checkout.head)
            except LeakError as exc:
                checkout.incomplete(
                    f"Git could not list the committed files ({_why(exc)}). Keep the originals"
                )
                tree = ""
            for row in tree.split("\0"):
                about, _, path = row.partition("\t")
                if path in left:
                    mode, _, oid = about.split()
                    found[path] = Open(path, UNCHECKED, mode, oid)
        for path in sorted(left - found.keys()):
            found[path] = Open(path, UNCHECKED)
    private.update(
        one.path.rstrip("/")
        for one in found.values()
        if (one.was == PART or one.path.endswith("/"))
        and private_part(one.path.rstrip("/"))
    )
    candidates = {
        str(parent)
        for one in found.values()
        if one.how == NEW
        for parent in Path(one.path).parents
        if parent.name and private_part(str(parent))
    } - private
    if candidates:
        try:
            private.update(_former(at, checkout.head, candidates))
        except HarnessError, OSError, ValueError:
            private.update(candidates)
            checkout.incomplete(UNCERTAIN)
    if not private:
        checkout.files = list(found.values())
        return
    checkout.incomplete(PRIVATE)
    for one in found.values():
        path = Path(one.path)
        if str(path) not in private and not any(
            str(parent) in private for parent in path.parents
        ):
            checkout.files.append(one)


def _checkouts(repo: Path) -> list[Checkout]:
    found: list[Checkout] = []
    how = "rev-parse", "--path-format=absolute", "--git-common-dir"
    store = Path(own_changes.ask(repo, *how).rstrip("\n")).resolve()
    rows = parity.worktrees(repo if store.name == ".git" else store)
    names = Counter(Path(row["worktree"]) for row in rows)
    for row in rows:
        branch = row.get("branch", "").removeprefix(_HEADS)
        at = Path(row["worktree"])
        if store.name != ".git" and at == store:
            at = repo
        one = Checkout(at, row.get("HEAD", "").strip("0") and row["HEAD"], branch)
        found.append(one)
        try:
            if names[Path(row["worktree"])] != 1:
                raise parity.UnsafeCheckout(at)
            main = repo if at != repo and store.name == ".git" else None
            before = one.stamp = hidden_files.index_stamp(at, main=main)
            busy = (
                said for name, said in _BUSY.items() if (before.folder / name).exists()
            )
            one.busy = next(busy, "")
            with within(STATUS_S):
                _open(one)
            one.unchanged(repo)
        except (HarnessError, OSError, ValueError) as exc:
            one.incomplete(
                "the folder is gone"
                if isinstance(exc, FileNotFoundError) and not os.path.lexists(at)
                else _why(exc)
            )
            one.inside.clear()
            one.files.clear()
            one.stamp = None
    return found


def _why(exc: Exception) -> str:
    if isinstance(exc, HarnessError) and exc.detail.get("reason") == "timeout":
        return "no answer in time"
    return "it could not be read"


def _empty(like: str) -> str:
    if len(like) == 64:
        return "6ef19b41225c5369f1c104d45d8d85efa9b057b53b14b4b9b939dd74decc5321"
    return "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _below(
    commits: Mapping[str, Commit], order: Iterable[str], these: Collection[str]
) -> dict[str, str]:
    found: dict[str, str] = {}
    for oid in order:
        if oid in these:
            found[oid] = oid
            continue
        if best := _newest(commits, found, commits[oid].parents):
            found[oid] = best
    return found


def _newest(
    commits: Mapping[str, Commit], under: Mapping[str, str], parents: Iterable[str]
) -> str:
    these = (under[one] for one in parents if one in under)
    return max(these, key=lambda one: commits[one].when, default="")


def _own(commits: Mapping[str, Commit], tip: str, not_: Collection[str]) -> list[str]:
    has, todo = set[str](), [tip]
    while todo:
        if (oid := todo.pop()) in commits and oid not in has and oid not in not_:
            has.add(oid)
            todo += commits[oid].parents
    return sorted(has, key=lambda oid: (oid != tip, -commits[oid].when, oid))


def _names(repo: Path) -> tuple[dict[str, str], list[str]]:
    raw = own_changes.ask(repo, "for-each-ref", "--format=%(objectname) %(refname)")
    refs = {name: oid for oid, name in (row.split(" ", 1) for row in raw.splitlines())}
    if _STASH not in refs:
        return refs, []
    kept = own_changes.ask(repo, "rev-list", "--walk-reflogs", _STASH).split()
    return refs, [refs[_STASH], *kept]


def read(
    repo: Path,
    lasting: Collection[str] = (),
    old: Collection[str] = (),
    known: Known = Known(),
    mine: Collection[str] = (),
    was: Collection[str] = (),
) -> Work:
    _, before = _names(repo)
    folders = _checkouts(repo)
    refs, aside = _names(repo)
    servers = _servers(repo, mine)
    wanted = _wanted(servers, lasting)
    here = {one: refs[_REMOTES + one] for one in wanted if _REMOTES + one in refs}
    said = {one: known.lines[one] for one in wanted if one in known.lines}
    begins = tuple(one.rstrip("/") + "/" for one in old)
    olds = {
        name: oid for name, oid in refs.items() if begins and name.startswith(begins)
    }
    heads = {
        name.removeprefix(_HEADS): oid
        for name, oid in refs.items()
        if name.startswith(_HEADS)
    }
    stashes = list(dict.fromkeys([*aside, *before]))
    heads |= {one.branch: one.head for one in folders if one.branch in heads and one.head}  # fmt: skip

    at = behind(
        repo,
        {*heads.values(), *olds.values(), *stashes, *known.told, *was}
        | {*here.values(), *(oid for oid, _ in said.values() if oid)}
        | {one.head for one in folders if one.head},
    )
    server: dict[str, Stand] = {}
    moved: dict[str, str] = {}
    news = 0.0
    for one in sorted(wanted):
        oid, asked = said.get(one, ("", -1.0))
        got = at.get(here.get(one, ""), "")
        when = _fetched(repo, one) if got else -1.0
        if got and when > asked:
            server[one] = Stand(got, when, FETCHED)
        elif oid in at:
            server[one] = Stand(at[oid], asked, ASKED)
        elif oid:
            moved[one] = oid
        news = max(news, when, asked)
    for one, when in known.told.items():
        if one in at and when > news:
            server[f"commit {at[one][:12]}"] = Stand(at[one], when, TOLD)
    tips = {at[one] for one in (*heads.values(), *stashes) if one in at}
    tips |= {at[one.head] for one in folders if one.head in at}
    states = {at[oid]: name for name, oid in sorted(olds.items()) if oid in at}
    before = {at[one] for one in was if one in at}
    commits, edge, broken = _walk(
        repo, sorted({*tips, *states, *before}), {one.oid for one in server.values()}
    )
    order = [
        *TopologicalSorter({a: b.parents for a, b in commits.items()}).static_order()
    ]
    order = [oid for oid in order if oid in commits]

    has: dict[str, int] = defaultdict(int)
    for bit, name in enumerate(heads):
        has[at.get(heads[name], "")] |= 1 << bit
    for oid in reversed(order):
        for parent in commits[oid].parents:
            has[parent] |= has[oid]
    stale = {at[here[one]] for one in moved if here.get(one) in at}
    common = {
        oid
        for oid in order
        if oid not in edge and (has[oid].bit_count() >= SHARED or oid in stale)
    }
    base = _below(commits, order, edge)
    ends = edge | common
    near = _below(commits, order, ends)

    def tree(oid: str, like: str) -> str:
        return commits[oid].tree if oid in commits else _empty(like)

    def piece(
        kind: str, name: str, tip: str, checkout: Checkout | None = None
    ) -> Piece:
        if tip not in commits or tip in edge:
            below = "" if tip in broken else tip
            return Piece(kind, name, tip, below, below, 0, ("", ""), checkout=checkout)
        below = near.get(tip, "")
        pair = tree(below, tip), commits[tip].tree
        not_ = ends | {*commits[tip].parents[1:]} if kind == STASH else ends
        own = [tip] if kind == OLD else _own(commits, tip, not_)
        when = commits[tip].when
        its = base.get(tip, "")
        made = commits[tip].parents[0] if kind == STASH else below
        under = ("", "")
        if made != below and made in commits:
            on = commits[made].tree
            under, pair = (pair[0], on), (on, pair[1])
        return Piece(
            kind, name, tip, below, its, when, pair, under, own, checkout=checkout
        )

    def lacks(oid: str) -> bool:
        return oid in commits and oid not in edge

    pieces: list[Piece] = []
    lost: list[str] = []
    by_branch: dict[str, Checkout] = {}
    alone: list[Checkout] = []
    for one in folders:
        if one.branch in heads and one.branch not in by_branch:
            by_branch[one.branch] = one
        else:
            alone.append(one)

    def unread(oid: str) -> bool:
        return oid not in at or at[oid] in broken

    for name, oid in sorted(heads.items()):
        folder = by_branch.get(name)
        if unread(oid):
            lost.append(f"branch {name}")
        busy = folder and (folder.files or folder.busy or folder.trouble)
        if busy or not unread(oid) and lacks(at[oid]):
            pieces.append(piece(BRANCH, name, at.get(oid, ""), folder))
    whole = {one.tip for one in pieces}
    for one in alone:
        if one.head and unread(one.head):
            lost.append(f"folder {one.at}")
        tip = at.get(one.head, "")
        if one.files or one.busy or one.trouble or lacks(tip) and tip not in whole:
            pieces.append(piece(FOLDER, str(one.at), tip, one))
            whole.add(tip)
    for oid in stashes:
        if unread(oid):
            lost.append(f"stash {oid[:12]}")
        elif lacks(at[oid]):
            pieces.append(piece(STASH, oid[:12], at[oid]))
    held = 0
    whole = {one.tip for one in pieces}
    for oid, name in states.items():
        if oid in broken:
            lost.append(name)
        elif oid in whole or not lacks(oid):
            held += 1
        else:
            pieces.append(piece(OLD, name, oid))
    lost += [name for name, oid in olds.items() if oid not in at]
    _aside(repo, commits, [one for one in pieces if one.kind == STASH])

    stood = {one.stands for one in pieces} & common
    under = _below(commits, order, edge | stood)

    def line(oid: str) -> Line:
        stands = _newest(commits, under, commits[oid].parents)
        pair = tree(stands, oid), commits[oid].tree
        return Line(
            stands, base.get(oid, ""), pair, _own(commits, oid, edge | stood - {oid})
        )

    shared = {oid: line(oid) for oid in order if oid in stood}
    counted = _HEADS, _REMOTES, _STASH, *begins
    others = Counter(
        "/".join(name.split("/")[:2]) for name in refs if not name.startswith(counted)
    )
    others |= Counter(
        _REMOTES + name.removeprefix(_REMOTES).partition("/")[0]
        for name in refs
        if name.startswith(_REMOTES)
        and name.removeprefix(_REMOTES).partition("/")[0] not in servers
    )
    reached = {oid for oid in before - broken if not lacks(oid)}
    return Work(
        repo,
        commits,
        pieces,
        shared,
        server,
        lost,
        held,
        dict(others),
        reached,
        moved,
        stale,
        folders,
    )


def _aside(repo: Path, commits: Mapping[str, Commit], stashes: Sequence[Piece]) -> None:
    staged: dict[str, tuple[Pair, Pair]] = {}
    loose: dict[str, Pair] = {}
    for one in stashes:
        parents = [*commits[one.tip].parents, "", ""]
        _, index, new, *_ = parents
        trees = [commits[oid].tree if oid in commits else "" for oid in parents]
        if index in commits and parents[0] in commits:
            staged[one.tip] = (trees[0], trees[1]), (commits[one.tip].tree, trees[1])
        if new in commits:
            loose[one.tip] = _empty(new), trees[2]
    pairs = {pair for two in staged.values() for pair in two} | {*loose.values()}
    pairs |= {one.under for one in stashes if any(one.under)}
    found = dict(changes(repo, pairs))
    for one in stashes:

        def rows(where: str, pair: Pair, one: Piece = one) -> list[Row]:
            if (these := found[pair]) is None and where not in one.lost:
                one.lost.append(where)
            return these or []

        if any(one.under):
            one.aside += [(UNDER, row) for row in rows(UNDER, one.under)]
        if one.tip in staged:
            since, other = (rows(STAGED, pair) for pair in staged[one.tip])
            again = {row.path for row in other}
            one.aside += [
                (STAGED, row) for row in since if row.path in again and row.oid
            ]
        if one.tip in loose:
            one.aside += [(UNTRACKED, row) for row in rows(UNTRACKED, loose[one.tip])]
