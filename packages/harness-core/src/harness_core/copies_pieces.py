"""What counts as unfinished work in one repository, and what each piece of it changed. It only reads. Only `ask_servers` asks
somebody else, and only whoever calls it decides that.

A piece is a branch, a stash, a folder without a branch, or an old state that the project keeps under a name. The files of a
folder that are in no commit yet belong to its piece. A commit counts as finished only if it is in a lasting line of the
server. Nothing is left out because it has landed here or is inside another branch.

Several branches can stand on commits that they share and that the server lacks. Those are written down once, as the common
line, and each piece holds only what comes on top of it, so that a hundred branches do not repeat the same files.

The number of Git's processes does not depend on how many branches, commits or files there are. Each checkout costs one more,
for its open files, and whatever cannot be read costs one more, so that all the others can."""

import os
import re
import select
import subprocess
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from graphlib import TopologicalSorter
from pathlib import Path
from tempfile import TemporaryFile
from typing import Final, NamedTuple

from harness_core import own_changes, parity
from harness_core.errors import HarnessError
from harness_core.leak.model import LeakError
from harness_core.leak.repository import GIT_S, OID, git, lines, offline, within

SHARED: Final = 5
"""A commit on which so many branches stand belongs to the common line and to none of them."""
STATUS_S: Final = 60.0

BRANCH: Final = "branch"
STASH: Final = "stash"
FOLDER: Final = "folder"
OLD: Final = "old state"

STAGED: Final = "staged"
UNTRACKED: Final = "in no commit"

_HEADS: Final = "refs/heads/"
_REMOTES: Final = "refs/remotes/"
_STASH: Final = "refs/stash"
_MAIN: Final = ("main", "master")
ASKED: Final = "asked"
FETCHED: Final = "fetched"
TOLD: Final = "told"
"""How it is known where a lasting line stands: the server said it, a fetch brought it here, or somebody said it."""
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
    """One file that is another one than before, with how Git marks it and its number, now and before. Both are empty where
    there is no such file."""

    path: str
    mode: str
    oid: str
    was: str = ""
    before: str = ""


class Open(NamedTuple):
    """A file that is in no commit yet: what became of it, and its number in the last commit. The last two are given only for
    what was staged and has been changed again since."""

    path: str
    how: str
    before: str = ""
    mode: str = ""
    oid: str = ""


NEW: Final = "new"
CHANGED: Final = "changed"
GONE: Final = "deleted"
CONFLICT: Final = "in conflict"


@dataclass
class Checkout:
    at: Path
    head: str
    """Empty before the first commit."""
    branch: str
    files: list[Open] = field(default_factory=list[Open])
    busy: str = ""
    trouble: str = ""


type Pair = tuple[str, str]
"""Two trees: before and after."""


@dataclass
class Piece:
    kind: str
    name: str
    tip: str
    stands: str
    """The commit below its own ones: one of the server or of the common line. Empty if there is none."""
    base: str
    """The newest commit of the server below it. Empty if there is none."""
    when: float
    pair: Pair
    own: list[str] = field(default_factory=list[str])
    """Its own commits, the newest first."""
    aside: list[tuple[str, Row]] = field(default_factory=list[tuple[str, Row]])
    """What a stash holds beside its files: other versions that were staged, and files that were in no commit."""
    checkout: Checkout | None = None


class Line(NamedTuple):
    """A commit of the common line that something stands on. It holds only what comes on top of the next one below, so that
    the same files are not written down again for each."""

    stands: str
    """The next one below, of the common line or of the server. Empty if there is none."""
    base: str
    """The newest commit of the server below it."""
    pair: Pair
    own: list[str]
    """The commits in between, the newest first."""


class Stand(NamedTuple):
    """Where a lasting line stands, as far as this machine knows."""

    oid: str
    when: float
    """When the server said it, when a fetch last moved the line here, or when somebody said it. 0 if Git doesn't know."""
    how: str


class Known(NamedTuple):
    """What is known of the servers beside what was fetched."""

    lines: Mapping[str, tuple[str, float]] = {}
    """Where each line stood when its server was last asked for it, and when that was. Empty if the server had no such line."""
    told: Mapping[str, float] = {}
    """Commits of which somebody said that they are at the server, and when."""


@dataclass
class Work:
    """The unfinished work of one repository at one moment."""

    repo: Path
    commits: dict[str, Commit]
    pieces: list[Piece]
    shared: dict[str, Line]
    """The common line, from the server up."""
    server: dict[str, Stand]
    """The lasting lines that this machine knows, by name."""
    lost: list[str]
    """What cannot be read, because Git lacks a part of it."""
    held: int
    """Old states that are inside a branch or at the server already."""
    others: dict[str, int]
    """Names of other kinds, and how many there are. They are only counted."""
    reached: set[str]
    """Of the commits that somebody remembers those that are at the server now."""


# --- questions to Git ---------------------------------------------------------------------------------------------------


def _failed(why: str) -> LeakError:
    return LeakError("leak_git_failed", rule="G.2", detail={"reason": why})


class Answer:
    """What Git says to one long question, bit by bit, so that nobody has to hold all of it."""

    def __init__(self, pipe: int) -> None:
        self._pipe, self._has, self._at = pipe, b"", 0

    def _more(self) -> bool:
        if not select.select([self._pipe], [], [], GIT_S)[0]:
            raise _failed("timeout")
        new = os.read(self._pipe, 1 << 20)
        self._has, self._at = self._has[self._at :] + new, 0
        return bool(new)

    def until(self, sign: bytes) -> bytes:
        """What comes before the next one of these signs."""
        looked = 0
        while (at := self._has.find(sign, self._at + looked)) < 0:
            looked = len(self._has) - self._at
            if not self._more():
                raise _failed("eof")
        found = self._has[self._at : at]
        self._at = at + len(sign)
        return found

    def peek(self, many: int) -> bytes:
        """The next letters, which stay there. Fewer at the end."""
        while len(self._has) - self._at < many and self._more():
            pass
        return self._has[self._at : self._at + many]


@contextmanager
def asked(
    folder: Path, args: Sequence[str], data: bytes = b"", fine: Collection[int] = (0,)
) -> Generator[Answer]:
    # Git may answer before it has read the whole question. From a file it takes it whenever it likes.
    with TemporaryFile() as question:
        question.write(data)
        question.seek(0)
        with subprocess.Popen(
            ["git", "--no-optional-locks", *args],
            cwd=folder,
            stdin=question,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=offline(),
        ) as proc:
            assert proc.stdout is not None
            try:
                yield Answer(proc.stdout.fileno())
            except BaseException:
                proc.kill()
                raise
        if proc.returncode not in fine:
            raise _failed("code")


COMPARE: Final = (
    *("--raw", "--no-renames", "--no-abbrev", "--no-ext-diff", "--no-textconv"),
    *("--no-color", "-z"),
)
_NOBODY: Final = "000000"


def rows(answer: Answer) -> list[Row]:
    """The files of one comparison."""
    found: list[Row] = []
    while answer.peek(1) == b":":
        was, mode, before, oid, _ = answer.until(b"\0")[1:].decode().split(" ")
        now = ("", "") if mode == _NOBODY else (mode, oid)
        then = ("", "") if was == _NOBODY else (was, before)
        found.append(Row(os.fsdecode(answer.until(b"\0")), *now, *then))
    return found


_ABOUT: Final = (b"ind", b"old", b"new", b"del", b"---", b"+++", b"Bin")
_HUNK: Final = re.compile(rb"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def _section(answer: Answer) -> Generator[bytes]:
    if not answer.until(b"\n").startswith(b"diff --git "):
        raise _failed("protocol")
    while answer.peek(3) in _ABOUT:
        answer.until(b"\n")
    while answer.peek(2) == b"@@":
        line = answer.until(b"\n")
        if not (many := _HUNK.match(line)):
            raise _failed("protocol")
        yield line
        # Only the numbers say where the lines of the file end. What stands in them can look like anything.
        old, new = (1 if one is None else int(one) for one in many.groups())
        while old or new or answer.peek(1) == b"\\":
            line = answer.until(b"\n")
            old -= line[:1] in b" -" and line[:1] != b""
            new -= line[:1] in b" +" and line[:1] != b""
            yield line


def lines_of(answer: Answer, these: Iterable[Row]) -> dict[str, str]:
    """The changed lines of each of these files, by its path, without the lines in which Git names the file. One that is no
    text has none."""
    these = [*these]
    if these:
        answer.until(b"\0")
    found: dict[str, str] = {}
    for row in these:
        # Where a file has become a link, Git takes the one away and then brings the other.
        turned = row.mode and row.was and row.mode[:3] != row.was[:3]
        parts = (_section(answer) for _ in range(2 if turned else 1))
        said = b"".join(line + b"\n" for part in parts for line in part)
        found[row.path] = said.decode(errors="replace")
    return found


def _compare[T](
    repo: Path,
    pairs: Iterable[Pair],
    take: Callable[[Answer, list[Row]], T],
    *more: str,
) -> Generator[tuple[Pair, T | None]]:
    """What `take` makes of each two trees. Nothing for two that Git cannot compare, because it lacks a part of them."""
    left = sorted({*pairs})
    how = "diff-tree", "--stdin", "-r", *COMPARE, *more
    while left:
        data = "".join(f"{a} {b}\n" for a, b in left).encode()
        done = 0
        with suppress(LeakError), asked(repo, how, data) as answer:
            for pair in left:
                if answer.until(b"\n").decode() != " ".join(pair):
                    raise _failed("protocol")
                found = take(answer, rows(answer))
                yield pair, found
                done += 1
        if left := left[done:]:
            yield left.pop(0), None


def changes(
    repo: Path, pairs: Iterable[Pair]
) -> Generator[tuple[Pair, list[Row] | None]]:
    """The files in which each two trees differ."""
    return _compare(repo, pairs, lambda _, found: found)


def patches(
    repo: Path, pairs: Iterable[Pair]
) -> Generator[tuple[Pair, dict[str, str] | None]]:
    """The lines in which each two trees differ, by file."""
    return _compare(repo, pairs, lines_of, "-p")


# --- names, commits and folders -------------------------------------------------------------------------------------------


def _servers(repo: Path, mine: Collection[str]) -> list[str]:
    """The remotes that are a server. A folder is none, wherever it lies, and neither is one of our own machines (`mine`):
    what only stands there is not safe yet."""
    found: list[str] = []
    for row in own_changes.ask(repo, "remote", "-v").splitlines():
        name, _, where = row.partition("\t")
        at, _, way = where.rpartition(" (")
        host = re.match(
            r"(?:(?:https?|ssh|git)://(?:[^@/]*@)?([^:/]+)(?::\d+)?/|(?:[^@/:]*@)?([^:/]+):(?![/~]))[^/~]",
            at,
        )
        if way.startswith("fetch") and host and (host[1] or host[2]) not in mine:
            found.append(name)
    return found


def _wanted(servers: Collection[str], lasting: Collection[str]) -> set[str]:
    """The names of the lines that last: the main one of each server, and those that somebody names."""
    named = {one.removeprefix(_REMOTES) for one in lasting}
    return {f"{at}/{line}" for at in servers for line in _MAIN} | {
        one for one in named if one.partition("/")[0] in servers
    }


def ask_servers(
    repo: Path, lasting: Collection[str], mine: Collection[str]
) -> tuple[dict[str, str], list[str]]:
    """Where the lasting lines stand at the servers at this moment, and which servers did not answer. A line that its server
    does not have stands nowhere. Nothing is fetched, and nobody is asked for a password."""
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
    """When a fetch last moved this line here. 0 if Git doesn't say it. A fetch that brings nothing new leaves no trace."""
    how = "log", "-g", "-1", "--date=unix", "--format=%gd", _REMOTES + line, "--"
    said = re.search(r"@\{(\d+)", own_changes.ask(repo, *how))
    return float(said[1]) if said else 0.0


def behind(repo: Path, wanted: Collection[str]) -> dict[str, str]:
    """The commit behind each of these names or numbers. One that is not here has none."""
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
    """The commits behind these tips that the server lacks, those of the server right below them, and which of the tips
    cannot be read. For these a half is asked at a time, so one that is broken hides none of the others."""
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


def _open(checkout: Checkout) -> None:
    """The files of a folder that are in no commit yet."""
    raw = own_changes.ask(
        checkout.at,
        *("status", "--porcelain=v2", "-z", "-uall", "--no-renames"),
        "--ignore-submodules=dirty",
    )
    found: dict[str, Open] = {}
    for row in raw.split("\0"):
        match row[:1]:
            case "1":
                _, xy, _, _, staged, mode, before, oid, path = row.split(" ", 8)
                how = GONE if mode == _NOBODY else CHANGED if before.strip("0") else NEW
                twice = "." not in xy and staged != _NOBODY
                also = (staged, oid) if twice else ("", "")
                found[path] = Open(path, how, before.strip("0") and before, *also)
            case "u":
                *_, before, _, path = row.split(" ", 10)
                found[path] = Open(path, CONFLICT, before.strip("0") and before)
            case "?":
                path = row[2:]
                # It is gone in the index only.
                was = found[path].before if path in found else ""
                found[path] = Open(path, CHANGED if was else NEW, was)
            case _:
                pass
    checkout.files = [*found.values()]


def _checkouts(repo: Path) -> list[Checkout]:
    found: list[Checkout] = []
    for row in parity.worktrees(repo):
        branch = row.get("branch", "").removeprefix(_HEADS)
        at = Path(row["worktree"])
        one = Checkout(at, row.get("HEAD", "").strip("0") and row["HEAD"], branch)
        found.append(one)
        try:
            inside = at / ".git"
            if not inside.is_dir():
                inside = at / inside.read_text().removeprefix("gitdir: ").strip()
            busy = (said for name, said in _BUSY.items() if (inside / name).exists())
            one.busy = next(busy, "")
            with within(STATUS_S):
                _open(one)
        except (HarnessError, OSError, ValueError) as exc:
            one.trouble = "the folder is gone" if not at.exists() else _why(exc)
    return found


def _why(exc: Exception) -> str:
    if isinstance(exc, HarnessError) and exc.detail.get("reason") == "timeout":
        return "no answer in time"
    return "it could not be read"


# --- one repository -------------------------------------------------------------------------------------------------------


def _empty(like: str) -> str:
    """The number of a tree without files. Git knows it in every repository."""
    if len(like) == 64:
        return "6ef19b41225c5369f1c104d45d8d85efa9b057b53b14b4b9b939dd74decc5321"
    return "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _below(
    commits: Mapping[str, Commit], order: Iterable[str], these: Collection[str]
) -> dict[str, str]:
    """For each commit the newest one of `these` that it stands on or is. A comparison with any of them would bring back the
    same files, and with the newest one it is the shortest."""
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


def read(
    repo: Path,
    lasting: Collection[str] = (),
    old: Collection[str] = (),
    known: Known = Known(),
    mine: Collection[str] = (),
    was: Collection[str] = (),
) -> Work:
    """The unfinished work of the repository whose main folder this is.

    `lasting` are the lines of the server that last, beside its main one, such as `origin/next`. `old` are the beginnings of
    names that keep old states. `mine` are the addresses of our own machines, and `was` are commits that were unfinished
    earlier."""
    raw = own_changes.ask(repo, "for-each-ref", "--format=%(objectname) %(refname)")
    refs = {name: oid for oid, name in (row.split(" ", 1) for row in raw.splitlines())}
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
    stashes: list[str] = []
    if _STASH in refs:
        kept = own_changes.ask(repo, "rev-list", "--walk-reflogs", _STASH).split()
        stashes = list(dict.fromkeys([refs[_STASH], *kept]))
    folders = _checkouts(repo)

    at = behind(
        repo,
        {*heads.values(), *olds.values(), *stashes, *known.told, *was}
        | {*here.values(), *(oid for oid, _ in said.values() if oid)}
        | {one.head for one in folders if one.head},
    )
    server: dict[str, Stand] = {}
    for one in sorted(wanted):
        oid, asked = said.get(one, ("", -1.0))
        if oid in at:
            server[one] = Stand(at[oid], asked, ASKED)
        if (got := here.get(one, "")) in at:
            when = _fetched(repo, one)
            # What a fetch brought before the server was asked is out of date. Work that the server has dropped since then
            # would count as safe. If its answer is a commit that is not here, there is nothing better.
            if when > asked or oid and oid not in at:
                server[one] = Stand(at[got], when, FETCHED)
    for one, when in known.told.items():
        if one in at:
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
    live = {*tips}
    for oid in reversed(order):
        for parent in commits[oid].parents:
            has[parent] |= has[oid]
            if oid in live:
                live.add(parent)
    common = {
        oid for oid in order if oid not in edge and has[oid].bit_count() >= SHARED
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
            # Without a commit of its own it stands where the server is.
            below = "" if tip in broken else tip
            return Piece(kind, name, tip, below, below, 0, ("", ""), checkout=checkout)
        below = near.get(tip, "")
        pair = tree(below, tip), commits[tip].tree
        # What a stash keeps in commits beside the one with the files is no work of its own.
        not_ = ends | {*commits[tip].parents[1:]} if kind == STASH else ends
        own = [tip] if kind == OLD else _own(commits, tip, not_)
        when = commits[tip].when
        its = base.get(tip, "")
        return Piece(kind, name, tip, below, its, when, pair, own, checkout=checkout)

    def lacks(oid: str) -> bool:
        """Whether the server has it. Of one that cannot be read nobody knows."""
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
    for one in alone:
        if one.head and unread(one.head):
            lost.append(f"folder {one.at}")
        tip = at.get(one.head, "")
        if one.files or one.busy or one.trouble or lacks(tip) and not has[tip]:
            pieces.append(piece(FOLDER, str(one.at), tip, one))
    for oid in stashes:
        if unread(oid):
            lost.append(f"stash {oid[:12]}")
        elif lacks(at[oid]):
            pieces.append(piece(STASH, oid[:12], at[oid]))
    held = 0
    for oid, name in states.items():
        if oid in broken:
            lost.append(name)
        elif oid in live or not lacks(oid):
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

    # Each comes after the one that it stands on.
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
    )


def _aside(repo: Path, commits: Mapping[str, Commit], stashes: Sequence[Piece]) -> None:
    """What `git stash` keeps in commits beside the one with the files."""
    staged: dict[str, tuple[Pair, Pair]] = {}
    loose: dict[str, Pair] = {}
    for one in stashes:
        # The commit that it was made on, what was staged, and what was in no commit.
        parents = [*commits[one.tip].parents, "", ""]
        _, index, new, *_ = parents
        trees = [commits[oid].tree if oid in commits else "" for oid in parents]
        if index in commits and parents[0] in commits:
            staged[one.tip] = (trees[0], trees[1]), (commits[one.tip].tree, trees[1])
        if new in commits:
            loose[one.tip] = _empty(new), trees[2]
    pairs = {pair for two in staged.values() for pair in two} | {*loose.values()}
    found = {pair: these or [] for pair, these in changes(repo, pairs)}
    for one in stashes:
        if one.tip in staged:
            since, other = (found[pair] for pair in staged[one.tip])
            again = {row.path for row in other}
            one.aside += [
                (STAGED, row) for row in since if row.path in again and row.oid
            ]
        if one.tip in loose:
            one.aside += [(UNTRACKED, row) for row in found[loose[one.tip]]]
