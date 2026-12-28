"""What counts as unfinished work in one repository, and what each piece of it changed. It only reads. Only `ask_servers` asks
somebody else, and only whoever calls it decides that.

A piece is a branch, a stash, a folder without a branch, or an old state that the project keeps under a name. The files of a
folder that are in no commit yet belong to its piece. A commit counts as finished only if it is in a lasting line of the
server. Nothing is left out because it has landed here or is inside another branch.

A repository that lies inside this one as a submodule has work of its own, so whoever asks is told where it lies
(`Work.inside`). Here only the commit is noted that it stands on.

Several branches can stand on commits that they share and that the server lacks. Those are written down once, as the common
line, and each piece holds only what comes on top of it, so that a hundred branches do not repeat the same files.

Each checkout takes a fixed number of questions to Git, independent of the file count. Marked files and required filters
are checked in batches with at most one retry (`hidden_files.py`). A checked-out submodule has its own scan. Every
`AT_ONCE` tree comparisons cost one question, and whatever cannot be read costs a few, so that all the others can."""

import hashlib
import os
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Generator, Iterable, Mapping, Sequence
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
"""A commit on which so many branches stand belongs to the common line and to none of them."""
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
    """A file that is in no commit yet: what became of it, and how Git marks it and its number in the last commit. The next
    two are given only for what was staged and has been changed again since."""

    path: str
    how: str
    was: str = ""
    before: str = ""
    mode: str = ""
    oid: str = ""
    stands: str | None = None
    """Of a submodule the commit that it stands on. Empty if nobody can say it."""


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
    """The name of a gitlink is lost at the gate if we first treat it as a repository."""
    return why_not(path, PART, False) in (NAMED, SAID)


@dataclass
class Checkout:
    at: Path
    head: str
    """Empty before the first commit."""
    branch: str
    files: list[Open] = field(default_factory=list[Open])
    busy: str = ""
    trouble: str = ""
    inside: list[Path] = field(default_factory=list[Path])
    """The submodules that are checked out in it."""
    stamp: hidden_files.IndexStamp | None = None
    index: bytes = b""
    """The listed entries, independent of the stat cache that git status refreshes."""

    @property
    def root(self) -> Path:
        return self.stamp.root if self.stamp else self.at

    def incomplete(self, why: str) -> None:
        if why not in self.trouble:
            self.trouble = ". ".join(filter(None, (self.trouble, why)))

    def unchanged(self, main: Path, *, scanning: bool = False) -> bool:
        """A piece can be written some time after Git listed the open files."""
        if not self.stamp:
            return True
        before = self.stamp
        owner = main if self.at != main else None
        try:
            now = hidden_files.index_stamp(self.at, main=owner)
            if now == before:
                return True
            # Top-level entries and the index stat cache can change without replacing the checkout.
            # Ask Git once more, but only in the same verified directory and registration.
            if (
                before.directory[-2:] == now.directory[-2:]
                and before._replace(directory=now.directory, index_key=now.index_key)
                == now
            ):
                again = Checkout(self.at, self.head, self.branch, stamp=now)
                with within(STATUS_S):
                    _open(again)
                if now == hidden_files.index_stamp(self.at, main=owner):
                    same = self.index == again.index and self.trouble == again.trouble
                    if scanning:
                        # A new top-level file can be added to the scan. A layer that
                        # disappeared during the retry must not silently erase the earlier copy.
                        lost = not set(self.files).issubset(again.files)
                        self.stamp, self.index = now, again.index
                        self.files, self.inside = again.files, again.inside
                        if again.trouble:
                            self.incomplete(again.trouble)
                        if not same or lost:
                            self.incomplete(
                                "Open work or the index changed during the scan. Keep the originals and try again"
                            )
                        return True
                    if (
                        same
                        and self.files == again.files
                        and self.inside == again.inside
                    ):
                        self.stamp = now
                        return True
        except HarnessError, OSError, ValueError:
            self.incomplete("The checkout could not be checked again")
        self.incomplete(
            "The checkout or its index changed. Keep the originals and try again"
        )
        self.inside.clear()
        self.files.clear()
        self.stamp = None
        return False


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
    under: Pair = ("", "")
    """For a stash that was made on commits of its own: those commits. Then `pair` is only what was put aside."""
    own: list[str] = field(default_factory=list[str])
    """Its own commits, the newest first."""
    aside: list[tuple[str, Row]] = field(default_factory=list[tuple[str, Row]])
    """What a stash holds beside its files: those of the commits that it was made on, other versions that were staged, and
    files that were in no commit."""
    lost: list[str] = field(default_factory=list[str])
    """Which of these cannot be read, because Git lacks a part of them."""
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
    """Old states that the server has already, or that are the commit of another piece."""
    others: dict[str, int]
    """Names of other kinds, and how many there are. They are only counted."""
    reached: set[str]
    """Of the commits that somebody remembers those that are at the server now."""
    moved: dict[str, str]
    """Lines that the server has moved on to a commit that is not here. Nobody knows what it still has, so nothing below
    counts as finished because of them."""
    stale: set[str]
    """Where those lines stood when they were last fetched."""
    folders: list[Checkout]

    @property
    def inside(self) -> list[Path]:
        """Take the list after the files have been read. A changed checkout loses its submodules too."""
        return [at for one in self.folders for at in one.inside]


# --- questions to Git ---------------------------------------------------------------------------------------------------


def number(data: bytes, long: bool) -> str:
    """The number that Git gives a file. Some repositories have longer ones."""
    kind = hashlib.sha256 if long else hashlib.sha1
    return kind(b"blob %d\0" % len(data) + data).hexdigest()


def failed(why: str) -> LeakError:
    return LeakError("leak_git_failed", rule="G.2", detail={"reason": why})


_NOBODY: Final = "000000"
AT_ONCE: Final = 200


def _rows(raw: str, at: int) -> tuple[list[Row], int]:
    """The files of one comparison, and where the next one begins."""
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
    """The files in which each two trees differ. Nothing for two that Git cannot compare, because it lacks a part of them."""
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
        # One that is broken hides none of the others.
        half = len(pairs) // 2
        yield from _changes(repo, pairs[:half])
        yield from _changes(repo, pairs[half:])
        return
    for pair in pairs:
        head = " ".join(pair) + "\n"
        found = None
        # Without the tree itself Git goes on with the next two and says nothing of these.
        if raw.startswith(head, at):
            found, at = _rows(raw, at + len(head))
        yield pair, found
    if at != len(raw):
        raise failed("protocol")


# --- names, commits and folders -------------------------------------------------------------------------------------------


def _servers(repo: Path, mine: Collection[str]) -> list[str]:
    """The remotes that are a server. A folder is none, wherever it lies, and neither is one of our own machines (`mine`) or
    this one: what only stands there is not safe yet."""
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


def _incomplete(warned: Sequence[str], rows: Sequence[str]) -> tuple[bool, set[str]]:
    """Git can skip a folder or a tracked file and still exit successfully. Filters can also print ordinary progress."""
    failed: set[str] = set()
    partial = False
    for line in warned:
        if not scan_problem(line):
            continue
        if folder := re.fullmatch(
            r"warning: could not open directory '(.+/)': .+", line
        ):
            # Ask about a file inside. A directory called images.pdf can contain code.
            path = folder[1] + "file.py"
        elif access := re.fullmatch(r"warning: unable to access '(.+)': .+", line):
            path = access[1]
        elif line.startswith(("warning:", "error:", "fatal:")):
            # A newline in a name can split the warning. Do not rule out a partial name.
            partial = True
            continue
        else:
            # For a tracked file Git can give just its name and the system error.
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
    """Status can open the gitfile of a removed submodule while looking for untracked files.
    Keep excluded gitlinks in the private index for that question."""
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
    """A committed deletion leaves no entry in HEAD or the index. Ask only about candidate names,
    without entering any of the directories or reading their files."""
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
    """Distinguish independent repositories from private gitlinks before opening a child's Git folder."""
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
    """Even an untracked repository's gitfile can be opened by status. Keep private
    directories out of that traversal. Independent repositories have their own scan."""
    at = checkout.root
    try:
        with tree.directory(at) as folder, os.scandir(folder) as entries:
            names = {
                entry.name
                for entry in entries
                if entry.is_dir(follow_symlinks=False) and private_part(entry.name)
            }
    except PermissionError:
        # Git may still be able to compare a tracked file by name.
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
    """The files of a folder that are in no commit yet, and the submodules that are checked out in it."""
    at = checkout.root
    warned: list[str] = []
    listed = own_changes.ask(at, *hidden_files.LISTED, warned=warned)
    checkout.index = hashlib.sha256(os.fsencode(listed)).digest()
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
    status = "status", "--porcelain=v2", "-z", "-uall", "--no-renames"
    raw, unknown = hidden_files.ask(
        at,
        hidden_files.marked(at, rows)._replace(removed=removed),
        *(word for setting in SCAN_SETTINGS for word in ("-c", setting)),
        *status,
        "--ignore-submodules=dirty",
        "--",
        *outside,
        rows=rows,
        warned=warned,
        skip=uncertain | private,
    )
    partial, unreadable = _incomplete(warned, rows)
    # A failed stat can make a staged edit look like the only version of the file.
    unknown |= unreadable
    if partial:
        # Keep every row Git did return. Its diagnostics can contain private names.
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
                # It is gone in the index only.
                then = (found[path].was, found[path].before) if path in found else ()
                found[path] = Open(path, CHANGED if any(then) else NEW, *then)
            case _:
                pass
    # The retry can be silent about a marked file or an intent-to-add. Only the commit itself proves that
    # a path is entitled to the wider copy rules for known files. An empty blob in the index proves nothing.
    if left := unknown - found.keys():
        if checkout.head:
            try:
                tree = own_changes.ask(at, "ls-tree", "-r", "-z", checkout.head)
            except LeakError as exc:
                # Without the commit only files allowed as new can go in.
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
    # Git can still report staged changes to a hidden gitlink, including its removal from the index.
    private.update(
        one.path.rstrip("/")
        for one in found.values()
        if (one.was == PART or one.path.endswith("/"))
        and private_part(one.path.rstrip("/"))
    )
    # A removed module with no .git of its own shows up as ordinary loose files.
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
    # A removed gitlink may have reappeared as an untracked directory or as separate files.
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
    # Of a submodule Git names the folder in which it keeps it, and not the one with its files.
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
            one.unchanged(repo, scanning=True)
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


def recheck(work: Work) -> str:
    """Recheck all registrations in one question. An added slot leaves the other checkouts intact."""
    first = work.folders[0]
    store = first.stamp.folder if first.stamp else work.repo / ".git"
    try:
        rows = parity.worktrees(work.repo if store.name == ".git" else store)
    except HarnessError, OSError, ValueError:
        rows = []
    current = Counter(
        (
            work.repo if Path(row["worktree"]) == store else Path(row["worktree"]),
            row.get("HEAD", "").strip("0") and row["HEAD"],
            row.get("branch", "").removeprefix(_HEADS),
        )
        for row in rows
    )
    changed = "The checkout list changed or could not be verified. Keep the originals and try again"
    trouble = ""
    for one in work.folders:
        key = one.at, one.head, one.branch
        if current[key] != 1:
            one.incomplete(changed)
            one.inside.clear()
            trouble = changed
        else:
            del current[key]
            if not one.unchanged(work.repo):
                trouble = one.trouble
    return changed if current else trouble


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
    moved: dict[str, str] = {}
    news = 0.0
    for one in sorted(wanted):
        oid, asked = said.get(one, ("", -1.0))
        got = at.get(here.get(one, ""), "")
        when = _fetched(repo, one) if got else -1.0
        # What a fetch brought before the server was asked is out of date. Work that the server has dropped since then would
        # count as safe.
        if got and when > asked:
            server[one] = Stand(got, when, FETCHED)
        elif oid in at:
            server[one] = Stand(at[oid], asked, ASKED)
        elif oid:
            moved[one] = oid
        news = max(news, when, asked)
    for one, when in known.told.items():
        # Somebody can say it for a machine that knows no server. As soon as the server itself says something, that counts.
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
    # Where a line stood that the server has moved on is written down once for all, however few stand on it: it can be the
    # whole project.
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
        made = commits[tip].parents[0] if kind == STASH else below
        under = ("", "")
        if made != below and made in commits:
            on = commits[made].tree
            under, pair = (pair[0], on), (on, pair[1])
        return Piece(
            kind, name, tip, below, its, when, pair, under, own, checkout=checkout
        )

    def lacks(oid: str) -> bool:
        """Whether the server has it. Of one that cannot be read nobody knows."""
        return oid in commits and oid not in edge

    pieces: list[Piece] = []
    lost: list[str] = []
    by_branch: dict[str, Checkout] = {}
    alone: list[Checkout] = []
    for one in folders:
        if one.branch in heads and one.branch not in by_branch:
            if one.head != heads[one.branch]:
                one.incomplete(
                    "The branch changed during the scan. Keep the originals and try again"
                )
                one.files.clear()
                one.inside.clear()
                one.stamp = None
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
        # Of a branch only the last commit is copied. So one that is merely below a branch is in no other piece.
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
        moved,
        stale,
        folders,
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
