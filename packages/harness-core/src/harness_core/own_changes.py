"""What each branch has changed itself, and in which place. The one definition of both.

A branch holds much that others have made: what it began from, what it took over, what was joined. It has made what its
own log says it committed, amended or picked. If several branches say so of one commit, it belongs to the one that did it
first. A copy of a commit has the same author, time and subject, so it is the same one. A rebase only copies.

A place is the function around a change, as Git names it in the head of each hunk. Where Git names none, as at the top
of a file or in one without functions, the whole file is the place.

The number of commands does not depend on how many branches, commits or files there are."""

import hashlib
import os
import re
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import threads
from harness_core.errors import HarnessError
from harness_core.leak.repository import git, lines

type Places = dict[str, dict[str, str]]
"""The places in each file, each with a mark of what was changed there. A place without a name is the whole file."""

type Dated = dict[str, list[Any]]
"""The places in a file, each with the time of its last change and that mark."""

type Diffs = dict[Path, tuple[list[Any], dict[str, tuple[Any, dict[str, str]]]]]
"""What Git has said of the open files of each checkout, for whoever asks again: for which commit and which rules, and by
file for which `sign`."""

READER: Final = "4"
"""What a commit says depends on these rules. Raise it with them."""
COPIES_S: Final = 90 * 86_400
"""How far back a commit on a published line is recognised as a copy."""
YOUNG_NS: Final = 2_000_000_000
"""A file that was written so shortly before it was read may be written again without a sign, because the clock of a disk
goes in steps. So nothing is remembered of it."""
FEW: Final = 100
"""Of up to so many files Git is asked by name. Of more it is asked for all."""
MANY: Final = 2_000
"""Of more new files than this in one checkout only the folders are said."""

_DRIVERS: Final = {
    **dict.fromkeys(("py", "pyi"), "python"),
    **dict.fromkeys(("css", "scss", "less"), "css"),
    **dict.fromkeys(("c", "h", "cc", "cpp", "hpp"), "cpp"),
    **{"md": "markdown", "go": "golang", "rs": "rust", "java": "java"},
    **{"kt": "kotlin", "rb": "ruby", "sh": "bash", "php": "php", "cs": "csharp"},
    **dict.fromkeys(("ts", "tsx", "mts", "js", "jsx", "mjs", "cjs"), ""),
}
"""Drivers of Git. With none it takes a line that begins with a letter, which is right for TypeScript."""
_NAMED: Final = re.compile(
    r"\b(?:def|class|function\*?|const|let|var|interface|type|enum|func|fn|struct|trait|module|namespace)"
    r"\s+([A-Za-z_$][\w$]*)"
)
_HEAD: Final = re.compile(r"(?:import|from|export\s+(?:\*|\{)|package|use|require)\b")
_ESCAPED: Final = re.compile(r"\\([0-7]{3}|.)")
_ESCAPES: Final = {
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}


class Commit(NamedTuple):
    key: str
    parents: list[str]


class Checkout(NamedTuple):
    folder: str
    head: str
    branch: str


def ask(
    repo: Path,
    *args: str,
    data: bytes = b"",
    warned: list[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """One question to Git about what is here. It locks nothing and writes nothing. `env` comes on top of ours.

    Nobody waits for it, so it takes one processor: to share a few thousand files out costs up to as much again."""
    plain = ("--no-optional-locks", "-c", "core.fsmonitor=false")
    plain += ("-c", "core.preloadIndex=false")
    plain += ("-c", "core.quotePath=false")
    ours = {**os.environ, **(env or {})}
    return os.fsdecode(git(repo, *plain, *args, data=data, env=ours, warned=warned))


def key_of(author: str, when: str, subject: str) -> str:
    text = f"{author}\0{when}\0{subject}".encode(errors="surrogateescape")
    return hashlib.sha256(text).hexdigest()[:16]


def definition(said: str) -> str:
    return name[1] if (name := _NAMED.search(said)) else ""


def place_in(path: str, said: str) -> str:
    """The name of the place in the head of a hunk. Nothing where it is no place of its own. It is written as other machines get
    it, or the same place would have two names."""
    said = said.strip()
    if path.rpartition(".")[2].lower() not in _DRIVERS or _HEAD.match(said):
        return ""
    return definition(said) or threads.one_line(" ".join(said.lstrip("#").split())[:60])


def path_in(line: str) -> str:
    """The file that `diff --git` names. Nothing is renamed, so it is the same path twice, each after a letter and a
    slash. Git puts one in quotes that has some special character."""
    both = line[len("diff --git ") :]
    one = both[: len(both) // 2]
    if not one.startswith('"'):
        return one[2:]

    def plain(found: re.Match[str]) -> str:
        said = found[1]
        return chr(int(said, 8)) if len(said) == 3 else _ESCAPES.get(said, said)

    return _ESCAPED.sub(plain, one[3:-1])


def _hunks(text: str) -> Places:
    """The places of each file in a patch without context. Lines of the content begin with a sign, so none is taken for
    a head. What was changed at the top of a file as well says nothing more than the functions do, so it is left out then."""
    found: dict[str, dict[str, Any]] = {}
    lines: dict[str, list[str]] = defaultdict(list)
    at: dict[str, Any] = {}
    path, mark = "", None
    for line in text.split("\n"):
        if line[:1] in "+-" and mark is not None and line:
            mark.update(os.fsencode(line))
        elif line.startswith("diff --git "):
            path, mark = path_in(line), None
            at = found.setdefault(path, {})
        elif path and line.startswith("@@ "):
            place = place_in(path, line.partition(" @@")[2])
            if not place and (hunk := re.search(r" \+(\d+)(?:,(\d+))? @@", line)):
                start = int(hunk[1])
                lines[path].append(f"{start}:{start + max(1, int(hunk[2] or 1)) - 1}")
            mark = at.setdefault(place, hashlib.blake2b(digest_size=6))
    return {
        path: {
            name: one.hexdigest()
            + ("," + ",".join(lines[path]) if not name and lines[path] else "")
            for name, one in at.items()
            if name or len(at) == 1
        }
        or {"": ""}
        for path, at in found.items()
    }


def ranges(places: Mapping[str, Any]) -> list[tuple[int, int]]:
    """Only for a file without a named place. The mark keeps the lines of the existing diff."""
    if "" not in places:
        return []
    return [
        (int(a), int(b)) for a, b in re.findall(r",(\d+):(\d+)", str(places[""][1]))
    ]


def attributes(folder: Path) -> str:
    """The option that tells Git which file has which language."""
    at = folder / "languages"
    said = "".join(f"*.{end} diff={how}\n" for end, how in _DRIVERS.items() if how)
    if not at.is_file() or at.read_text() != said:
        from harness_core import files

        files.atomic_write(at, said.encode())
    return f"core.attributesFile={at}"


_PATCH: Final = (
    *("-U0", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv"),
    *("--src-prefix=a/", "--dst-prefix=b/", "--ignore-submodules"),
)
_LARGE: Final = ("-c", "core.bigFileThreshold=2m")
"""Larger files are only called changed. A pattern for what is code makes Git five times slower."""


def sign(path: Path, now: int) -> tuple[int, ...] | None:
    """What is another one as soon as somebody has written the file, also with the same size and time. Nothing for one that
    is too young to say so."""
    try:
        at = path.lstat()
    except FileNotFoundError, NotADirectoryError:
        return ()
    if at.st_ctime_ns > now - YOUNG_NS:
        return None
    return at.st_ino, at.st_size, at.st_mtime_ns, at.st_ctime_ns


def _open(
    checkout: Path,
    languages: str,
    store: Path,
    known: Diffs,
    head: str,
    rows: Mapping[str, str],
) -> Places:
    """The places of the open files that Git knows, each with what `status` calls it. Git is asked only for those that have
    changed since the last time: what it says follows from the commit, the rules, the file, and whether it is in the
    index."""
    now = time.time_ns()
    rules = checkout / ".gitattributes", store / "info/attributes", store / "config"
    about = [head, languages, *(sign(at, now) for at in rules)]
    last, said = known.pop(checkout, ([], {}))
    said = said if last == about and None not in about else {}
    signs = {path: (kind, sign(checkout / path, now)) for path, kind in rows.items()}
    at = {
        path: said[path][1]
        for path, one in signs.items()
        if path in said and said[path][0] == one
    }
    if lacks := [path for path in rows if path not in at]:
        diff = "-c", languages, "diff", "HEAD", *_PATCH, "--"
        named = lacks if len(lacks) <= FEW else []
        new = _hunks(ask(checkout, "--literal-pathspecs", *_LARGE, *diff, *named))
        at |= {path: new.get(path, {}) for path in lacks}
    old = {path: (one, at[path]) for path, one in signs.items() if one[1] is not None}
    known[checkout] = about, old
    return at


# How many words `status` says before the path, by the kind of the line.
_BEFORE: Final = {"1": 8, "u": 10, "?": 1}


def loose(
    checkout: Path, languages: str, store: Path, known: Diffs
) -> dict[str, tuple[float, dict[str, str]]]:
    """What is in no commit yet: when each file was changed, and its places, each with the mark of its content.

    `store` is where Git keeps what belongs to all checkouts of the repository. If a `.gitattributes` is open, nothing that is
    known holds, because its rules can lie in any folder. Those that were committed go with the commit. Before the first commit
    there is nothing to compare with. Many new files are something that was unpacked, and no work on so many files. Of a file
    that Git doesn't know yet only the time says whether it is still the same."""
    from harness_core import parity

    raw = ask(
        checkout,
        *("status", "--porcelain=v2", "--branch", "--no-ahead-behind", "-z", "-uall"),
        *("--no-renames", "--ignore-submodules=all"),
    )
    head, rows = "", dict[str, str]()
    for row in raw.split("\0"):
        if row.startswith("# branch.oid "):
            head = row
        elif words := _BEFORE.get(row[:1]):
            *_, path = row.split(" ", words)
            rows[path] = row[:4]
    if not rows:
        return {}
    if head.endswith(" (initial)") and parity.stands_on_damaged(checkout):
        raise HarnessError("branch_unreadable")
    at: Places = {}
    if tracked := {path: kind for path, kind in rows.items() if kind[0] != "?"}:
        if any(path.endswith(".gitattributes") for path in rows):
            known = {}
        with suppress(HarnessError):
            at = _open(checkout, languages, store, known, head, tracked)
    new = [path for path, kind in rows.items() if kind[0] == "?"]
    if len(new) > MANY:
        for path in new:
            del rows[path]
        rows |= {path.partition("/")[0]: "?" for path in new}
    found: dict[str, tuple[float, dict[str, str]]] = {}
    for path in rows:
        when = _changed(checkout / path)
        found[path] = when, at.get(path) or {"": str(when)}
    return found


def dated(when: float, places: Mapping[str, str], before: Mapping[str, Any]) -> Dated:
    """The places of a file that was changed at this time. One that has the same content as before keeps its time."""
    return {
        name: [min(when, last[0]), mark]
        if (last := before.get(name)) and last[1] == mark
        else [when, mark]
        for name, mark in places.items()
    }


def _changed(path: Path) -> float:
    """When a file was last changed. Of one that is deleted the folder says it, as long as nothing else happens there."""
    for one in (path, *path.parents):
        with suppress(OSError):
            return one.lstat().st_mtime
    return 0.0


def _read(repo: Path, *asked: str, data: bytes) -> dict[str, Commit]:
    raw = ask(
        repo,
        *("log", "--stdin", "--no-show-signature", *asked),
        "--format=%H%x00%P%x00%an%x00%at%x00%s",
        data=data,
    )
    found: dict[str, Commit] = {}
    for line in raw.splitlines():
        if line.count("\0") >= 4:
            oid, parents, author, when, subject = line.split("\0", 4)
            found[oid] = Commit(key_of(author, when, subject), parents.split())
    return found


def commits(
    repo: Path,
    tips: Collection[str],
    published: Collection[str],
    before: Collection[str] = (),
    known: Mapping[str, Commit] | None = None,
) -> dict[str, Commit]:
    """What is on these branches and on no published line, each commit before its parents.

    If somebody knows what it was `before` for other branches, with the same published lines, Git says only what is new. After a
    clock that was behind Git names what is published or known all the same, so that is taken out. No new one is the parent of
    one that was known, so each still stands before its parents."""
    from harness_core import parity

    if not tips:
        return {}
    known = known or {}
    without = ["^" + tip for tip in (*published, *before)]
    new: dict[str, Commit] = {}
    if not {*tips} <= {*known, *before}:
        new = _read(repo, "--topo-order", data=lines([*sorted(tips), *without]))
        new = {oid: commit for oid, commit in new.items() if oid not in known}
        above = {oid: commit.parents for oid, commit in new.items()}
        for oid in parity.overlooked(repo, above, published):
            del new[oid]
    if not before:
        return new
    both, has, todo = {**new, **known}, set[str](), [*tips]
    while todo:
        if (oid := todo.pop()) in both and oid not in has:
            has.add(oid)
            todo += both[oid].parents
    return {oid: commit for oid, commit in both.items() if oid in has}


def left(repo: Path, oids: Collection[str]) -> dict[str, Commit]:
    """Commits that are on no branch any more, because each was made anew by a rebase or an amend. Without them the new
    one would look as if it had just been made."""
    found = here(repo, oids)
    return _read(repo, "--no-walk=unsorted", data=lines(found)) if found else {}


def copies(repo: Path, published: Collection[str], now: float) -> dict[str, str]:
    """What the published lines have and as which commit, so that a copy of it on a branch is no open change any more."""
    if not published:
        return {}
    raw = ask(
        repo,
        *("log", "--stdin", "--no-merges", "--no-show-signature"),
        f"--since-as-filter=@{int(now - COPIES_S)}",
        "--format=%H%x00%an%x00%at%x00%s",
        data=lines(sorted(published)),
    )
    rows = (line.split("\0", 3) for line in raw.splitlines() if line.count("\0") >= 3)
    return {key_of(*row): oid for oid, *row in rows}


class Log(NamedTuple):
    """What one log of Git says: when each commit was made there, and when each came there first, however it did."""

    made: dict[str, int]
    came: dict[str, int]


def read_log(log: Iterable[tuple[str, str, int, str]]) -> Log:
    from harness_core import parity

    found = Log({}, {})
    for _, oid, when, why in log:
        found.came[oid] = min(found.came.get(oid, when), when)
        if parity.makes(why) and not parity.copies(why):
            found.made[oid] = min(found.made.get(oid, when), when)
    return found


def together(one: Log, other: Log) -> Log:
    """The log of a branch and that of the folder it is in."""

    def first(a: dict[str, int], b: dict[str, int]) -> dict[str, int]:
        return {**a, **b, **{oid: min(a[oid], b[oid]) for oid in a.keys() & b.keys()}}

    return Log(first(one.made, other.made), first(one.came, other.came))


class Mine(NamedTuple):
    """A commit of one's own: when it was made first, which one it is now, and since when it is that one."""

    first: float
    oid: str
    since: float


def _holders(
    found: Mapping[str, Commit], checkouts: Sequence[Checkout]
) -> dict[str, int]:
    """Which checkouts have each commit in their history, one bit for each. Children come before their parents."""
    has: dict[str, int] = defaultdict(int)
    for bit, checkout in enumerate(checkouts):
        if checkout.head in found:
            has[checkout.head] |= 1 << bit
    for oid, commit in found.items():
        if mine := has.get(oid, 0):
            for parent in commit.parents:
                has[parent] |= mine
    return has


def own(
    found: Mapping[str, Commit],
    published: Collection[str],
    checkouts: Sequence[Checkout],
    logs: Mapping[str, Log],
    old: Mapping[str, Commit],
) -> list[dict[str, Mine]]:
    """For each checkout its own open commits by their key.

    `logs` has the log of every branch, by the folder of the checkout or by the name of a branch that is in none.
    `old` are the commits in them that no branch has any more.
    Whoever made one and has thrown it away since doesn't have it any more. Of two copies it is the one that came last. If one
    is below the other, that one is named later.
    """
    bit = {checkout.folder: n for n, checkout in enumerate(checkouts)}
    first: dict[str, tuple[int, str]] = {}
    for where, log in logs.items():
        for oid, when in log.made.items():
            commit = found.get(oid) or old.get(oid)
            if commit and len(commit.parents) < 2 and commit.key not in published:
                first[commit.key] = min(
                    first.get(commit.key, (when, where)), (when, where)
                )
    has = _holders(found, checkouts)
    result: list[dict[str, Mine]] = [{} for _ in checkouts]
    for oid, commit in found.items():
        when, where = first.get(commit.key, (0, ""))
        if where in bit and has.get(oid, 0) >> bit[where] & 1:
            mine = Mine(when, oid, logs[where].came.get(oid, when))
            its = result[bit[where]]
            last = its.get(commit.key)
            if last is None or mine.since > last.since:
                its[commit.key] = mine
    return result


def facts(repo: Path, wanted: Collection[str], languages: str) -> dict[str, Places]:
    """What each of these commits changed. It never changes, so whoever asks keeps it. Without a commit Git would answer for the
    one that is checked out, so then it isn't asked. A line of a file has a sign before it, so none begins like a commit."""
    if not wanted:
        return {}
    asked = ("--stdin", "--no-walk=unsorted", "--no-show-signature", "--format=%x00%H")
    raw = ask(
        repo,
        *_LARGE,
        "-c",
        languages,
        "log",
        *asked,
        "-p",
        *_PATCH,
        data=lines(sorted(wanted)),
    )
    parts = (part.partition("\n") for part in ("\n" + raw).split("\n\0")[1:])
    return {oid: _hunks(patch) for oid, _, patch in parts}


def here(repo: Path, tips: Collection[str]) -> list[str]:
    """Those of these commits that this repository has. Git refuses a question about one that it lacks."""
    if not tips:
        return []
    raw = ask(
        repo,
        "cat-file",
        "--batch-check=%(objectname) %(objecttype)",
        data=lines(sorted(tips)),
    )
    return [row.split()[0] for row in raw.splitlines() if row.endswith(" commit")]


def checkouts(
    folder: Path, *, exclude: Callable[[Path], bool] | None = None
) -> list[tuple[Path, Path]]:
    """The repositories that a folder lies in or holds, each with its Git folder: the same ones that are landed in and
    cleaned up. So a worktree beside its repository is no other one, and a submodule belongs to what it lies in.

    One that is broken has its own `.git` as its Git folder. Whoever reads that fails for this one alone, and names it."""
    from harness_core import parity, radar

    if not (radar.is_there(folder) and folder.is_dir()):
        return []
    around = (at for at in (folder, *folder.parents) if os.path.lexists(at / ".git"))
    top = next(around, folder)
    repos = parity.members(top, exclude=exclude)
    found, _ = parity.apart(repos, lambda repo: parity.store(repo).resolve())
    return [(repo, found.get(repo, repo / ".git")) for repo in repos]


def linked(folder: Path) -> list[str]:
    """The repositories that a folder has only a link to, where they really lie."""
    if not folder.is_dir():
        return []
    with os.scandir(folder) as inside:
        links = [one.path for one in inside if one.is_symlink()]
    return sorted(
        {os.path.realpath(at) for at in links if os.path.lexists(f"{at}/.git")}
    )


def around(folder: Path) -> list[tuple[Path, Path]]:
    """All repositories that somebody in this folder can change: `checkouts`, and those that it links to."""
    links = [one for at in linked(folder) for one in checkouts(Path(at))]
    return [*dict.fromkeys([*checkouts(folder), *links])]


def lines_of(repo: Path) -> list[str]:
    """What the lines are called at the server on which the work of all comes together. A project can name its own ones."""
    names = {"origin/main", "origin/master", "origin/qa"}
    with suppress(HarnessError, OSError):
        from harness_core import migration_map

        its = migration_map.settings_of(repo)
        names |= {its[key] for key in ("live", "qa") if its[key]}
    return [f"refs/remotes/{name}" for name in sorted(names)] + _servers_own(repo, names)  # fmt: skip


def _servers_own(repo: Path, names: Iterable[str]) -> list[str]:
    """What the server itself calls its main line, if it has none of these."""
    from harness_core import parity

    known = [f"{parity.REMOTE}{name}" for name in names]
    raw = ask(repo, "for-each-ref", "--format=%(refname) %(symref)", parity.SERVERS_OWN, *known)  # fmt: skip
    rows = dict(row.split(" ", 1) for row in raw.splitlines())
    own = rows.pop(parity.SERVERS_OWN, "")
    return [own] if own and not rows else []


def published(
    repo: Path, wanted: Sequence[str], told: Collection[str]
) -> tuple[list[str], list[str]]:
    """Where the published lines stand, and which of these this repository knows itself.

    A machine that is no copy of the server knows none. It takes what another one has told, and else its own main. One that
    Git cannot read counts from where it stood last: nothing else takes its place, and what was published stays so. The `main`
    and `master` of every server count, because a fork follows the line of somebody else. Without a line of a server its own
    main takes the place, or nothing does, so that has to be sure. Git also speaks of other names that it has passed on its way
    to these. Another machine may have fetched later: what it knows to be published is so here too, if the commits are here."""
    from harness_core import damaged_names, parity

    warned: list[str] = []
    raw = ask(
        repo,
        "for-each-ref",
        "--format=%(objectname) %(refname)",
        *wanted,
        "refs/remotes/*/main",
        "refs/remotes/*/master",
        "refs/heads/main",
        "refs/heads/master",
        warned=warned,
    )
    refs = damaged_names.standing(
        {name: oid for oid, name in (row.split(" ", 1) for row in raw.splitlines())},
        warned,
    )
    served = any(name.startswith("refs/remotes/") for name in refs)
    lines_ = re.compile(r"refs/(remotes/[^/]+|heads)/(main|master)")
    left = [
        ref
        for ref in damaged_names.ways(repo, warned, refs, decides=not served)
        if ref in wanted or ref == damaged_names.REST or lines_.fullmatch(ref)
    ]
    if last := {ref: parity.stood(repo, ref) if ref else "" for ref in left}:
        there = here(repo, {*last.values()} - {""})
        refs |= {ref: oid for ref, oid in last.items() if oid in there}
    mine = [oid for name, oid in refs.items() if name.startswith("refs/remotes/")]
    both = {*mine, *here(repo, told)}
    lost = last.keys() - refs.keys()
    if any(not name.startswith("refs/heads/") for name in lost) or lost and not both:
        raise HarnessError("line_unreadable")
    return sorted(both or set(refs.values())), sorted({*mine})


_PUT: Final = re.compile(
    r"(?:rebase|pull)\b.*\(finish\): .* onto (?P<onto>[0-9a-f]{40,64})$"
    r"|(?:rebase|pull)\b.*\(start\): |reset: moving to |branch: (?:Created from|Reset to) |checkout: moving from "
)
"""A branch or folder was put on another commit. `onto` is which, if it stands elsewhere afterwards."""


def _under(graph: Mapping[str, Commit], tip: str, seen: set[str]) -> set[str]:
    """`seen` with this commit and all that lies below it, as far down as the first ones that are published."""
    todo = [tip]
    while todo:
        if (at := todo.pop()) not in seen:
            seen.add(at)
            todo += graph[at].parents if at in graph else ()
    return seen


def put_on(
    moves: Sequence[tuple[str, str, int, str]], graph: Mapping[str, Commit]
) -> str | None:
    """On which commit a branch was put last from outside, by its own log. Empty if its first commit was made on it, and None if
    the log doesn't say it, also because something is missing in it. `graph` is what is open in all its states.

    Whoever tidies up puts it on a commit that it has had before: `rebase -i HEAD~2`, `reset HEAD~1`, or back to what was
    there before that. This is no new beginning, or their own commits would be missing. What is published was somebody's
    beginning, but never counts as one. A commit lies above what was there, so it changes nothing. If the branch went to below
    its beginning, it begins there. If it went elsewhere and nothing says where to, that is None."""
    found: str | None = None
    had, last = set[str](), "0"
    for before, after, _, why in moves:
        begins = set(before) == {"0"}
        if before != last and not (begins and last == "0"):
            return None
        if begins and why.startswith("commit (initial): "):
            found = ""
        elif (put := _PUT.match(why)) and (to := put["onto"] or after) not in had:
            found = to
        elif found and found in graph and not why.startswith("commit: "):
            if found not in _under(graph, after, set()):
                to = put and (put["onto"] or after)
                found = to if to in _under(graph, found, set()) else None
        _under(graph, after, had)
        last = after
    return found


class Since(NamedTuple):
    """From where on the change of a branch is shown."""

    commit: str
    """Empty if it is all that is there, from the very first commit."""
    published: bool
    """Whether that is the newest published commit in it. Otherwise somebody has begun there."""
    below: int
    """How many commits lie below it that are not published either."""


def since(repo: Path, branch: str, tip: str) -> Since | None:
    """From where on a branch has changed something. None if nobody can say it.

    That is what isn't published. If it was put on something that isn't published either, it begins there, as long as nothing
    published has come in since: with that nobody could tell the two apart, and too much is better than too little. Without a
    branch it is the folder. `began` answers another question: what has to be read before it goes out. Nobody begins on a commit
    that they have made themselves. Whatever the log looks like, none of those stays out."""
    from harness_core import parity

    lines_, _ = published(repo, lines_of(repo), ())
    moves = parity.ref_moves(repo, f"refs/heads/{branch}" if branch else "HEAD")
    states = {oid for before, after, _, _ in moves for oid in (before, after)}
    states = {tip, *(oid for oid in states if set(oid) != {"0"})}
    there = here(repo, states)
    graph = commits(repo, there, lines_)
    whole = len(there) == len(states) and moves and moves[-1][1] == tip
    start = put_on(moves, graph) if whole else None

    def lowest(at: str) -> str:
        raw = parity.read(repo, "merge-base", at, *lines_, missing=True).decode()
        return raw.split()[0] if raw.split() else ""

    newest = lowest(tip) if lines_ else None
    own_ = {after for _, after, _, why in moves if parity.makes(why)}
    mine = _under(graph, tip, set()) & graph.keys()
    if start == "" and newest is None:
        return Since("", False, 0)
    if start in mine - own_ and (newest is None or lowest(start) == newest):
        below = _under(graph, start, set()) & graph.keys() if lines_ else ()
        return Since(start, False, len(below))
    return None if newest is None else Since(newest, True, 0)


def began(repo: Path, branch: str, tip: str) -> tuple[str, set[str], int]:
    """After which commit everything has to be read, and all commits of the branch that are not published yet. If there are
    some but no commit before them, nothing here is published. And in which second this branch has first made the last one
    itself, or 0: in a folder of several it can be anybody's. Who has made it, it doesn't say.

    What the branch has made itself is always in it. What it took over in between is too, because nobody can tell for sure
    that somebody else has read it. If it builds on what is published, or nobody knows what is its own, it is all that isn't
    published."""
    from harness_core import parity

    lines_, _ = published(repo, lines_of(repo), ())
    open_ = commits(repo, [tip], lines_)
    if not open_:
        return "", set(), 0
    logs = [read_log(parity.ref_moves(repo, "HEAD"))]
    if branch:
        logs.append(read_log(parity.ref_moves(repo, f"refs/heads/{branch}")))  # fmt: skip
    made = {oid for log in logs for oid in log.made}
    gone = left(repo, made - open_.keys())
    keys = {(open_.get(oid) or gone[oid]).key for oid in made if oid in open_ or oid in gone}  # fmt: skip
    base, at = "", tip
    while commit := open_.get(at):
        parent = commit.parents[0] if commit.parents else ""
        if len(commit.parents) < 2 and commit.key in keys:
            base = parent
        at = parent
    published_parents = {parent for one in open_.values() for parent in one.parents if parent not in open_}  # fmt: skip
    if base not in open_ or len(published_parents) > 1:
        raw = parity.read(repo, "merge-base", tip, *lines_, missing=True).decode() if lines_ else ""  # fmt: skip
        base = raw.split()[0] if raw.split() else ""
    alone = f"refs/remotes/origin/{branch}" not in lines_of(repo)
    first = [when for log in logs for oid, when in log.made.items() if (one := open_.get(oid) or gone.get(oid)) and one.key == open_[tip].key]  # fmt: skip
    return base, {*open_}, min(first, default=0) if alone else 0


def unread(repo: Path, base: str, tip: str, read: Collection[tuple[str, str]]) -> dict[str, list[str] | None]:  # fmt: skip
    """By the tip of each of these earlier ranges: which commits between `base` and `tip` it didn't have, the oldest first. One that was
    only made anew by a rebase or an amend it had. None if this repository doesn't have the earlier one."""
    if not read:
        return {}
    there = {*here(repo, {oid for one in read for oid in one})}
    mine = commits(repo, [tip], [base])
    found: dict[str, list[str] | None] = {}
    for start, end in read:
        if not {start, end} <= there:
            found[end] = None
            continue
        had = {one.key for one in commits(repo, [end], [start]).values()}
        found[end] = [oid for oid, one in reversed(mine.items()) if one.key not in had]
    return found


def identity(repo: Path, commit: str = "HEAD") -> str:
    """What a repository is called on every machine: its first commit. Empty as long as nobody has made one. One that lost its
    branch has nothing to show either, but its log says that there was one, and that is an error."""
    from harness_core import parity

    try:
        raw = ask(repo, "rev-list", "--max-parents=0", "--first-parent", commit)
    except HarnessError:
        if (parity.store(repo) / "logs").exists() or ask(repo, "for-each-ref"):
            raise
        return ""
    return raw.split()[0]
