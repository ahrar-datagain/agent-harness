"""The seams of a version: where the pieces of several writers meet, and the order for whoever reads only those places.

Each piece was read by itself. What one of them takes for granted, and another has changed meanwhile, no such reader can see.

**Two pieces meet if at least one of them is new since the last version whose seams were read, and neither was written on top of
the other.** On top means: what the piece began with already held the other one. Git knows that also when a piece was moved
or came in as one commit, as long as the commit is known that its reader had (`OWN`). Where it isn't, the piece meets all that
is new. Only proof leaves something out.

The three lists say where to begin and find nothing by themselves. So no text of this file says that two pieces don't meet
because a list is empty. Everything is read from commits. Nobody is started and nothing is kept."""

import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from itertools import combinations
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import calm_git, reach, screen
from harness_core.errors import HarnessError

NOBODYS: Final = "in no list"
"""New commits that belong to no piece."""
OLDER: Final = "older commits"
"""What had landed before the last reading and was not there yet when a new piece was begun."""
ROWS: Final = 12
"""So many rows of a list are shown for two pieces. `--json` has all."""
_CELL: Final = 4
# A name in more places of the project than this says nothing about two of them.
_RARE: Final = 60

HINTS: Final = {
    "seams_list_unreadable": "Line {line} of list {list} is none of these: `commit COMMIT`, `NAME = COMMIT COMMIT`, or "
    "`NAME = OWN > COMMIT COMMIT`, where OWN is the commit that the reader of the piece had. A commit is written as its number.",
    "seams_commit_unknown": "Git doesn't know {commit} here. Fetch it first, or correct the list.",
    "seams_commit_not_in_version": "{commit} is not in the version. Is this the list of another one? After `NAME =` stand the "
    "commits as they are in the version, and before a `>` the one that the reader of the piece had.",
    "seams_commit_twice": "{commit} stands in two pieces. Each commit belongs to one.",
    "seams_nothing_new": "The version has no commit that the one read last doesn't have. Are the two the wrong way round?",
    "seams_nothing_meets": "Nothing meets here, so there is no order.",
}
"""What a person can do, for each refusal."""

_NUMBER: Final = re.compile(r"[0-9a-f]{7,64}")
_PROGRAMS_MADE: Final = re.compile(
    r"(?:^|/)(?:node_modules|vendor|dist|build)/|\.(?:min|generated|d)\.\w+$"
)

# What a file takes from others. In Python from the text without remarks and sentences.
_FROM: Final = re.compile(
    r"^[ \t]*from +(\.*)([\w.]*) +import +(\([^)]*\)|[^\n]+)", re.M
)
_IMPORT: Final = re.compile(r"^[ \t]*import +([\w., ]+)", re.M)
_SCRIPT: Final = re.compile(
    r"^[ \t]*(?:import|export)\s+([^;'\"`]{1,4000}?)\s*\bfrom\s*['\"]([^'\"\n]+)['\"]",
    re.M,
)
_AS: Final = re.compile(r"([\w$]+|\*)(?:\s+as\s+([\w$]+))?")
# What stands only in a text has a sign before it (`reach`).
_WORD: Final = re.compile(r"(?<![\w$\x01])[A-Za-z_$][\w$]*")
_AFTER: Final = re.compile(r"\.([A-Za-z_$][\w$]*)")
_OF: Final = re.compile(r"(?<![\w$\x01])([A-Za-z_$][\w$]*)(?=\.([A-Za-z_$][\w$]*))")


class Part(NamedTuple):
    """A piece of a version, or what is new in it if the rest was read already."""

    name: str
    commits: tuple[str, ...]
    """As they are in the version, the oldest first."""
    own: str
    """The commit that its reader had. Empty if nobody said it, or if it isn't here."""
    new: bool


class Shared(NamedTuple):
    """A file that both have changed, with the places that only one of them and that both have changed."""

    path: str
    a: list[str]
    b: list[str]
    both: list[str]
    gone: list[str]
    """Changed by one of them, and no longer there."""


class Use(NamedTuple):
    """A file that one has changed names something that the other has changed."""

    by: str
    path: str
    of: str
    places: list[str]
    """Where it is named."""
    names: list[str]
    beside: bool
    """These places themselves were not changed, only others in that file."""


class Pair(NamedTuple):
    a: Part
    b: Part
    files: list[Shared]
    uses: list[Use]
    near: list[tuple[str, str]]
    """A file that one has changed uses one that the other has changed, but nothing that is new or different in it."""
    names: list[str]
    """Rare names in texts of both, such as a table or a column."""


class Seams(NamedTuple):
    repo: Path
    start: str
    end: str
    apart: bool
    """The one that was read last is not in this version."""
    needed: bool
    why: str
    parts: list[Part]
    """All that are new, and the older ones that one of them meets."""
    loose: list[str]
    """New commits that belong to no piece. Nobody can say what they meet."""
    solved: dict[str, list[str]]
    """New merges in which somebody wrote what neither side had, with the files."""
    unknown: list[str]
    """Pieces of which nobody knows with what they were begun."""
    pairs: list[Pair]


# What the lists say


class _Row(NamedTuple):
    name: str
    own: str
    commits: list[str]


def _rows(lists: Sequence[str]) -> tuple[list[_Row], list[str]]:
    """The pieces, and the versions for which the lists were written."""
    rows: list[_Row] = []
    versions: list[str] = []
    for n, text in enumerate(lists, 1):
        for at, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            name, equals, rest = line.partition("=")
            own, moved, here = rest.partition(">")
            commits = (here if moved else own).split()
            said = [*(own.split() if moved else ()), *commits]
            version = line.split()
            if not equals and version[0] == "commit" and len(version) == 2:
                said, name = version[1:], ""
            elif not (equals and name.strip() and commits):
                said = []
            elif moved and len(own.split()) != 1:
                said = []
            if not said or not all(map(_NUMBER.fullmatch, said)):
                where = {"line": at, "list": n}
                raise HarnessError("seams_list_unreadable", detail=where)
            if name:
                rows.append(_Row(name.strip(), said[0] if moved else "", commits))
            else:
                versions += said
    return rows, versions


def _known(repo: Path, names: Iterable[str]) -> dict[str, str]:
    """The whole number of each of these commits that Git knows here. One question for all."""
    asked = [one for one in dict.fromkeys(names) if one and "\n" not in one]
    data = "".join(f"{one}^{{commit}}\n" for one in asked).encode(errors="replace")
    raw = calm_git.look(repo, "cat-file", "--batch-check", data=data)
    said = [row.split(" ") for row in raw.decode(errors="replace").splitlines()]
    return {
        one: row[0]
        for one, row in zip(asked, said, strict=True)
        if len(row) == 3 and row[1] == "commit"
    }


def _whole(known: Mapping[str, str], one: str) -> str:
    if one not in known:
        raise HarnessError("seams_commit_unknown", detail={"commit": one[:40]})
    return known[one]


# What Git knows of a commit


class _Commit(NamedTuple):
    parents: tuple[str, ...]
    put: int
    """When it came to where it is now."""
    made: int
    same: tuple[bytes, ...]
    """What stays when it is moved: by whom, when and under which title it was made."""


class _History:
    def __init__(self, repo: Path, end: str, others: Iterable[str]) -> None:
        asked = (
            "log",
            "--topo-order",
            "-z",
            "--format=%H%x00%P%x00%ct%x00%at%x00%ae%x00%s",
        )
        tips = dict.fromkeys([end, *others])
        said = calm_git.look(repo, *asked, *tips).split(b"\0")
        self.commits: dict[str, _Commit] = {}
        """Whatever a commit stands on comes before it."""
        for n in reversed(range(0, len(said) - 1, 6)):
            one, parents, put, made, mail, title = said[n : n + 6]
            self.commits[one.decode()] = _Commit(
                tuple(parents.decode().split()),
                int(put),
                int(made),
                (mail, made, title),
            )
        self.line = self.below(end)

    def below(self, one: str) -> set[str]:
        """This commit and all that it stands on."""
        found: set[str] = set()
        todo = [one]
        while todo:
            now = todo.pop()
            if now not in found and now in self.commits:
                found.add(now)
                todo += self.commits[now].parents
        return found

    def ordered(self, some: Iterable[str]) -> list[str]:
        """The oldest first."""
        some = set(some)
        return [one for one in self.commits if one in some]

    def work(self, some: Iterable[str]) -> list[str]:
        """Without merges, the oldest first."""
        return [one for one in self.ordered(some) if len(self.commits[one].parents) < 2]


class _Begun(NamedTuple):
    """What a piece held when it was begun."""

    commits: frozenset[str]
    same: frozenset[tuple[bytes, ...]]
    sure: bool


def _begun(history: _History, one: Part, all_parts: Sequence[Part]) -> _Begun:
    of = history.commits
    here = set(one.commits)
    stands = history.below(one.own) if one.own else set[str]()
    line = history.line
    # Its own commits are those that only its branch has. Not those that are on the line under another number, and not
    # those of another branch on which it stands.
    others = {of[c].same for c in line - here if len(of[c].parents) < 2}
    for other in all_parts:
        if other.own in stands and other.own != one.own and other.own not in line:
            stands_on = history.below(other.own)
            others |= {of[c].same for c in stands_on}
    own = {
        c
        for c in history.work(stands)
        if c in here or c not in line and of[c].same not in others
    }
    if not own or not stands & line:
        # Nobody knows it. What had landed when its oldest commit was made is taken for known, and `unknown` says so.
        since = min(of[c].made for c in one.commits)
        some = {c for c in line - here if of[c].put <= since}
        return _Begun(frozenset(some), frozenset(of[c].same for c in some), False)
    since = min(of[c].made for c in own)
    # The first ones are those that stand on no other one of the piece. Whatever all of them hold, every commit holds.
    later: set[str] = set()
    for c in history.ordered(stands):
        if any(parent in own or parent in later for parent in of[c].parents):
            later.add(c)
    # Moved onto something later, a commit stands on what its writer has never seen.
    held = [
        {c for c in history.below(first) if of[c].put <= since}
        for first in history.ordered(own - later)
    ]
    commits, same = held[0], {of[c].same for c in held[0]}
    for some in held[1:]:
        commits &= some
        same &= {of[c].same for c in some}
    return _Begun(frozenset(commits), frozenset(same), True)


def _on_top(history: _History, begun: _Begun, other: Part) -> bool:
    """Whether the piece was begun when the other one was there already."""
    if other.own and other.own in begun.commits:
        return True
    return all(history.commits[c].same in begun.same for c in other.commits)


# What the pieces have changed


def _counts(path: str) -> bool:
    """Tests too: two of the first six serious findings lay there."""
    return reach.is_program(path) and not _PROGRAMS_MADE.search(path)


def _files(repo: Path, commits: Sequence[str]) -> dict[str, list[str]]:
    """The files of each commit, and of a merge those that are like on neither side. One question for all. A file that got
    another name is there with both."""
    how = ("--stdin", "-r", "-z", "--root", "--cc", "--name-only")
    data = "".join(f"{one}\n" for one in commits).encode()
    found = {one: list[str]() for one in commits}
    now: list[str] = []
    for word in calm_git.look(repo, "diff-tree", *how, data=data).split(b"\0"):
        name = word.decode(errors="surrogateescape")
        if name in found:
            now = found[name]
        elif name:
            now.append(name)
    return found


class _Work(NamedTuple):
    files: set[str]
    places: dict[str, set[str]]
    """The names of the changed places in each program."""


def _runs(history: _History, commits: Iterable[str]) -> Iterator[list[str]]:
    """Those that stand directly on each other. Together they are one question."""
    run: list[str] = []
    for one in history.work(commits):
        if run and history.commits[one].parents != (run[-1],):
            yield run
            run = []
        run.append(one)
    if run:
        yield run


def _nothing(repo: Path) -> str:
    """The number of a commit's files where there are none, for the first commit of all."""
    asked = ("hash-object", "-t", "tree", "--stdin")
    return calm_git.look(repo, *asked, data=b"").decode().strip()


def _work(
    repo: Path,
    history: _History,
    one: Part,
    files: Mapping[str, Sequence[str]],
    asked: dict[tuple[str, str], list[reach.Key]],
) -> _Work:
    found = _Work({path for c in one.commits for path in files[c]}, defaultdict(set))
    for run in _runs(history, one.commits):
        parents = history.commits[run[0]].parents
        base = parents[0] if parents else _nothing(repo)
        if (base, run[-1]) not in asked:
            # harness: allow-loop-io a few questions for each stretch of a piece, and a version has few
            work = reach.changed(repo, base, run[-1], _counts)
            asked[base, run[-1]] = list(work.places)
        for path, name in asked[base, run[-1]]:
            found.places[path].add(name)
    return found


class _Says(NamedTuple):
    """The words of a place."""

    place: str
    words: set[str]
    dotted: set[tuple[str, str]]
    """Two with a dot between them."""
    after: set[str]
    """What stands behind a dot, whatever is before it."""


class _Text(NamedTuple):
    file: reach.File
    takes: list[tuple[tuple[str, ...], str, str]]
    """The module, a name in it or nothing, and what it is called here."""
    says: list[_Says]


def _module(path: str) -> tuple[str, ...]:
    parts = path.rpartition(".")[0].split("/")
    return tuple(parts[:-1] if parts[-1] in ("__init__", "index") else parts)


def _takes(path: str, text: str, plain: str) -> list[tuple[tuple[str, ...], str, str]]:
    """What a file imports."""
    folder = path.split("/")[:-1]
    found: list[tuple[tuple[str, ...], str, str]] = []
    if path.lower().endswith((".py", ".pyi")):
        for dots, module, names in _FROM.findall(plain):
            above = folder[: len(folder) + 1 - len(dots)] if dots else []
            at = (*above, *filter(None, module.split(".")))
            for name, called in _AS.findall(names):
                # It can be a file of its own or something in the one that is named.
                found.append(((*at, name), "", called or name))
                found.append((at, name, called or name))
        for names in _IMPORT.findall(plain):
            for one in names.split(","):
                module, _, called = one.strip().partition(" as ")
                at = tuple(module.strip().split("."))
                found.append((at, "", called.strip() or at[-1]))
        return found
    for names, module in _SCRIPT.findall(text):
        at = tuple(re.sub(r"\.[cm]?[jt]sx?$", "", module).split("/"))
        if module.startswith("."):
            at = tuple(posixpath.normpath("/".join((*folder, *at))).split("/"))
        elif at[0] in ("@", "~", ""):
            at = at[1:]
        for name, called in _AS.findall(names):
            if name == "*":
                found.append((at, "", called))
            else:
                found.append((at, name, called or name))
    return found


def _read(path: str, text: str, file: reach.File) -> _Text:
    says: list[_Says] = []
    for place, at in file.places:
        said = "\n".join(line for a, b in at for line in file.lines[a - 1 : b])
        words, dotted = {*_WORD.findall(said)}, {*_OF.findall(said)}
        says.append(_Says(place.name, words, dotted, {*_AFTER.findall(said)}))
    return _Text(file, _takes(path, text, "\n".join(file.lines)), says)


def _named(path: str, text: _Text, of: str) -> tuple[set[str], dict[str, str]]:
    """How this file calls the other one, and how what stands in it."""
    module = _module(of)
    whole: set[str] = set()
    names: dict[str, str] = {}
    for at, name, called in text.takes:
        if at and module[-len(at) :] == at:
            if name:
                names[name] = called
            else:
                whole.add(called)
    return whole, names


def _says(one: _Says, name: str, whole: set[str], names: Mapping[str, str]) -> bool:
    """Whether this place names what the other piece has changed."""
    first, _, method = name.partition(".")
    if method and not method.startswith("__"):
        # Whoever has the class in hand can call it through any object.
        return bool(whole or first in names) and method in one.after
    through = any(of in whole and after == first for of, after in one.dotted)
    return through or names.get(first, "") in one.words


def _uses(
    by: Part, own: _Work, other: _Work, texts: Mapping[str, _Text]
) -> Iterator[Use]:
    """What stands in the files that one has changed, and names what the other has changed."""
    for path in sorted(own.places.keys() & texts.keys()):
        text, changed = texts[path], own.places[path]
        for of in sorted(other.places):
            some = other.places[of]
            whole, names = _named(path, text, of)
            folder = of.removesuffix("conftest.py")
            tests = folder != of and path.startswith(folder) and not reach.is_code(path)
            if of == path or tests:
                # In the same file nobody imports it, and what tests get from a conftest.py neither.
                heads = {one.partition(".")[0] for one in some}
                names = {one: one for one in heads}
            # Every test gets something of a conftest.py, and every import of a package reads its first file.
            if (
                of != path
                and not tests
                and (whole or names)
                and len(_module(of)) == of.count("/") + 1
            ):
                yield Use(by.name, path, of, [], [], True)
            found = {beside: (list[str](), set[str]()) for beside in (False, True)}
            for one in text.says if whole or names else ():
                if of == path and one.place in other.places[of]:
                    continue
                if here := {name for name in some if _says(one, name, whole, names)}:
                    where, what = found[one.place not in changed]
                    where.append(one.place)
                    what |= here
            for beside, (where, what) in found.items():
                if what := what - (found[False][1] if beside else set()):
                    yield Use(by.name, path, of, where, sorted(what), beside)


def _shared(path: str, a: _Work, b: _Work, texts: Mapping[str, _Text]) -> Shared:
    one, other = a.places.get(path, set()), b.places.get(path, set())
    there = (
        [place.name for place, _ in texts[path].file.places] if path in texts else []
    )
    return Shared(
        path,
        [name for name in there if name in one - other],
        [name for name in there if name in other - one],
        [name for name in there if name in one & other],
        sorted((one | other) - set(there)),
    )


def _told(own: _Work, other: _Work, texts: Mapping[str, _Text]) -> set[str]:
    """What the places that only this one has changed name in texts, such as the tables in a query. Not what tests write."""
    return {
        name
        for path, names in own.places.items()
        if path in texts and reach.is_code(path)
        for place, _ in texts[path].file.places
        if place.name in names - other.places.get(path, set())
        for name in place.told
        if re.search(r"[^_]_+[^_]|[a-z][A-Z]", name) and name.strip("_") == name
    }


def _pair_of(
    a: Part,
    b: Part,
    work: Mapping[Part, _Work],
    texts: Mapping[str, _Text],
    count: Mapping[str, int],
) -> Pair:
    own, other = work[a], work[b]
    files = [_shared(path, own, other, texts) for path in own.files & other.files]
    uses = [*_uses(a, own, other, texts), *_uses(b, other, own, texts)]
    named = {(one.path, one.of) for one in uses if one.names}
    near = {(one.path, one.of) for one in uses} - named
    both = _told(own, other, texts) & _told(other, own, texts)
    return Pair(
        *(a, b),
        sorted(files, key=lambda one: (-len(one.both), one.path)),
        sorted(
            (one for one in uses if one.names),
            key=lambda one: (one.beside, -len(one.names), one.path, one.of),
        ),
        sorted(near),
        sorted(
            (name for name in both if count[name] <= _RARE),
            key=lambda name: (count[name], name),
        ),
    )


def _listed(
    repo: Path,
    history: _History,
    end: str,
    met: Sequence[tuple[Part, Part]],
    files: Mapping[str, Sequence[str]],
) -> list[Pair]:
    parts = dict.fromkeys(one for pair in met for one in pair)
    asked: dict[tuple[str, str], list[reach.Key]] = {}
    work = {one: _work(repo, history, one, files, asked) for one in parts}
    changed = {path for one in work.values() for path in one.places}
    texts: dict[str, _Text] = {}
    count = Counter[str]()
    wanted = [
        row
        for row in reach.programs(repo, end, _counts)
        if reach.is_code(row[0]) or row[0] in changed
    ]
    for path, text in reach.texts(repo, wanted):
        file = reach.read(path, text)
        if reach.is_code(path):
            count.update(name for place, _ in file.places for name in place.names)
        if path in changed:
            texts[path] = _read(path, text, file)
    pairs = [_pair_of(a, b, work, texts, count) for a, b in met]
    # Two that somebody has named come before all that nobody has.
    pairs.sort(
        key=lambda one: (
            one.b.name == OLDER,
            -(len(one.files) + len(one.uses) + len(one.names)),
        )
    )
    return pairs


# The answer


def _parts(
    history: _History, rows: Sequence[_Row], known: Mapping[str, str], fresh: set[str]
) -> list[Part]:
    of: dict[str, tuple[str, str]] = {}
    pieces: dict[tuple[str, str], list[str]] = defaultdict(list)
    for row in rows:
        here = [_whole(known, one) for one in row.commits]
        # Without a `>` it was made where it is, if Git doesn't know better. One that isn't here is no reason to stop.
        moved = any((c := history.commits.get(one)) and c.put != c.made for one in here)
        piece = row.name, known.get(row.own, "") if row.own or moved else here[-1]
        for one in here:
            if one not in history.line:
                raise HarnessError(
                    "seams_commit_not_in_version", detail={"commit": one[:10]}
                )
            # The list of a later version can have the pieces of the ones below it as well.
            if of.setdefault(one, piece) != piece:
                raise HarnessError("seams_commit_twice", detail={"commit": one[:10]})
        pieces[piece] += here
    return [
        Part(name, tuple(history.ordered(some)), own, new)
        for (name, own), here in pieces.items()
        for new, some in ((True, fresh & {*here}), (False, {*here} - fresh))
        if some
    ]


def _meeting(
    history: _History, parts: Sequence[Part], loose: Sequence[str], fresh: set[str]
) -> tuple[list[tuple[Part, Part]], list[str]]:
    """Those that meet, and of which ones nobody knows with what they were begun."""
    begun = {one: _begun(history, one, parts) for one in parts}
    new = [one for one in parts if one.new]
    if loose:
        nobodys = Part(NOBODYS, tuple(loose), "", True)
        begun[nobodys] = _begun(history, nobodys, parts)
        new.append(nobodys)
    old = [one for one in parts if not one.new]

    def knew(one: Part, other: Part) -> bool:
        # What nobody knows proves nothing about another new one.
        known = begun[one].sure or not other.new
        return known and _on_top(history, begun[one], other)

    met = [
        (a, b)
        for a, b in [*combinations(new, 2), *((a, b) for a in new for b in old)]
        if not knew(a, b) and not knew(b, a)
    ]
    named = {c for one in parts for c in one.commits}
    rest = history.work(history.line - fresh - named)
    for one in new:
        unseen = [c for c in rest if history.commits[c].same not in begun[one].same]
        if unseen:
            met.append((one, Part(OLDER, tuple(unseen), "", False)))
    return met, [one.name for one in parts if one.new and not begun[one].sure]


def _why(
    new: Sequence[Part],
    met: Sequence[tuple[Part, Part]],
    loose: Sequence[str],
    placed: Iterable[str],
) -> str:
    said: list[str] = []
    if loose:
        some = _some([one[:10] for one in loose])
        said.append(
            f"Nobody can say what these commits meet, because they belong to no piece: {some}."
        )
    if met:
        some = _some([f"{screen.name(a.name)} / {screen.name(b.name)}" for a, b in met])
        said.append(f"{'These' if len(met) > 1 else 'Two pieces'} meet: {some}.")
    if said:
        return " ".join(said)
    if not new:
        return "Only merges are new, and what they join had been read."
    names = _some([screen.name(one.name) for one in new])
    said.append(
        f"Only {names} is new, and it was written on top of all else in this version."
        if len(new) == 1
        else f"Each of the new pieces was written on top of those before it: {names}."
    )
    if some := [screen.name(one.name) for one in new if one.name in placed]:
        said.append(
            f"The list says that {_some(some)} came in as it was made. If not, name the commit that the reader of the piece had: "
            "NAME = OWN > COMMIT."
        )
    return " ".join(said)


def look(
    repo: Path, start: str, end: str, lists: Sequence[str], *, quick: bool = False
) -> Seams:
    """Which pieces of a version meet, and where to begin. `start` is the last version whose seams were read, which is not
    always the last version. `lists` are the texts that say which commits belong to which piece, one for each version.

    `quick` only says who meets whom, for whoever asks if a reading is needed. The rest takes some seconds."""
    rows, versions = _rows(lists)
    ends = (start, end)
    said = [one for row in rows for one in (row.own, *row.commits)]
    known = _known(repo, [*ends, *versions, *said])
    start, end = (_whole(known, one) for one in ends)
    tips = [start, *(known[row.own] for row in rows if row.own in known)]
    history = _History(repo, end, tips)
    for one in versions:
        if _whole(known, one) not in history.line:
            raise HarnessError(
                "seams_commit_not_in_version", detail={"commit": one[:10]}
            )
    fresh = history.line - history.below(start)
    if not fresh:
        raise HarnessError("seams_nothing_new")
    parts = _parts(history, rows, known, fresh)
    named = {c for one in parts for c in one.commits}
    loose = history.work(fresh - named)
    met, unknown = _meeting(history, parts, loose, fresh)
    merges = [c for c in history.ordered(fresh) if len(history.commits[c].parents) > 1]
    asked = dict.fromkeys(
        [*merges, *(c for pair in met for one in pair for c in one.commits)]
    )
    files = _files(repo, list(asked)) if asked else {}
    if quick:
        pairs = [Pair(a, b, [], [], [], []) for a, b in met]
    else:
        pairs = _listed(repo, history, end, met, files) if met else []
    new = [one for one in parts if one.new]
    older = {
        one: None for pair in met for one in pair if not one.new and one.name != OLDER
    }
    return Seams(
        repo,
        *(start, end, start not in history.line, bool(met or loose)),
        _why(new, met, loose, [row.name for row in rows if not row.own]),
        *([*new, *older], loose),
        {c: files[c] for c in merges if files[c]},
        *(unknown, pairs),
    )


# The order


def _some(names: Sequence[str], most: int = _CELL) -> str:
    more = len(names) - most
    return ", ".join(names[:most]) + (f" and {more} more" if more > 0 else "")


def _names(names: Sequence[str]) -> str:
    return _some([screen.name(one) for one in names])


def _file(one: Shared, a: str, b: str) -> str:
    cells = [
        f"{who}: {_names(names)}"
        for who, names in (
            ("both", one.both),
            (a, one.a),
            (b, one.b),
            ("no longer there", one.gone),
        )
        if names
    ]
    return f"- {screen.name(one.path)}" + (f" ({'; '.join(cells)})" if cells else "")


def _last(path: str) -> str:
    """Enough to tell two files with one name apart."""
    return screen.name("/".join(path.split("/")[-2:]))


def _use(one: Use) -> str:
    where = _names(one.places) + (", not changed there" if one.beside else "")
    of = "the same file" if one.of == one.path else _last(one.of)
    who = screen.name(one.by)
    return f"- {who}: {_last(one.path)} ({where}) → {of} ({_names(one.names)})"


def _near(rows: Sequence[tuple[str, str]]) -> str:
    of: dict[str, list[str]] = defaultdict(list)
    for path, used in rows:
        of[path].append(_last(used))
    said = [f"{_last(path)} → {_some(used)}" for path, used in of.items()]
    more = len(said) - ROWS
    return "; ".join(said[:ROWS]) + (f"; and {more} more" if more > 0 else "")


def _title(one: Pair) -> str:
    return f"{screen.name(one.a.name)} / {screen.name(one.b.name)}"


def _pair(one: Pair) -> list[str]:
    a, b = screen.name(one.a.name), screen.name(one.b.name)
    names = _some([*map(screen.name, one.names)], 2 * ROWS)
    said = [f"### {_title(one)}"]
    for title, rows in (
        ("Files that both have changed:", [_file(row, a, b) for row in one.files]),
        (
            "What one has changed names something that the other has changed:",
            list(map(_use, one.uses)),
        ),
        (
            "A changed file uses one that the other has changed, but nothing new in it:",
            [f"- {_near(one.near)}"] if one.near else [],
        ),
        (
            "Rare names in texts of both, such as tables:",
            [f"- {names}"] if names else [],
        ),
    ):
        if rows:
            said += [title, *rows[:ROWS]]
            if len(rows) > ROWS:
                said.append(f"- and {len(rows) - ROWS} more, with `--json`")
    return said


def _commits(some: Sequence[str]) -> str:
    return _some([c[:10] for c in some], ROWS)


def _piece(one: Part) -> str:
    said = f"- **{screen.name(one.name)}**: {_commits(one.commits)}"
    if one.own and one.own not in one.commits:
        said += f", and its reader had {one.own[:10]}"
    return said


_QUESTIONS: Final = (
    "Do two of them decide the same question, each by itself, and can the answers differ?",
    "Does one read what the other deletes, moves or fills only later?",
    "Do they share a time limit, a lock, or the room in a message? What is left for the one that comes second?",
    "What if one machine still has the older version, or one stands between two new ones?",
    "What if it is cut off between the two, or done twice?",
    "Has one of them brought a rule that the code of the other has to follow as well, such as a limit or a question before each step? "
    "Whoever wrote the other one didn't know of it, and no list shows what is missing.",
    "Does a test of one use the set-up of the other, or count what the other adds to? Then it can pass alone and fail with it, or prove "
    "nothing any more.",
)


def text(found: Seams) -> str:
    """The order for the reader, without what belongs to the reading itself: its number and how the verdict is written."""
    start, end = found.start[:10], found.end[:10]
    said = [
        "You read the seams of a version. Each piece in it has had a reader of its own, so **do not read the pieces again**. "
        "Your only question is: **where two pieces meet, what does one take for granted that the other has changed?** "
        "Take 15 to 25 minutes for it.",
        "",
        f"The range is `{start}..{end}` (`git log --reverse {start}..{end}`) in the repository `{screen.name(found.repo)}`. Change nothing "
        "there and check nothing out: `git show`, `git diff` and `git grep` are enough. Its AGENTS.md or CLAUDE.md says what each file "
        "is for.",
    ]
    if found.apart:
        said.append(
            f"{start} was read last and is not in this version. So all counts as new that it doesn't have."
        )
    said += ["", "## The pieces", "", *(_piece(one) for one in found.parts if one.new)]
    if found.loose:
        said.append(
            f"- **Commits that belong to no piece**: {_commits(found.loose)}. Find out what they are for. Each can meet all the others."
        )
    if older := [one for one in found.parts if not one.new]:
        said += [
            f"\nThese are in {start} already, but were not there yet when one of the new pieces was begun:",
            *map(_piece, older),
        ]
    if unnamed := {
        c for one in found.pairs if one.b.name == OLDER for c in one.b.commits
    }:
        said.append(
            f"\nThe same holds for {len(unnamed)} commits that stand in no list. Below they are called *{OLDER}*."
        )
    if found.unknown:
        said.append(
            f"\nNobody knows with what these were begun, because the list doesn't name the commit that their reader had, or it isn't here: {_names(found.unknown)}. "
            "They may meet more that is older than the lists below show."
        )
    if found.solved:
        said.append(
            "\nIn these merges somebody wrote what neither side had. Look at them first:"
        )
        said += [f"- {c[:10]}: {_names(paths)}" for c, paths in found.solved.items()]
    shown = [one for one in found.pairs if one.files or one.uses or one.names]
    near = [one for one in found.pairs if one.near and one not in shown]
    empty = [one for one in found.pairs if not any(one[2:])]
    said += [
        "",
        "## Where to begin",
        "",
        "These lists are worked out from the code. They only say where to begin and don't find anything themselves. They don't see "
        "what goes through an object or a stored file, what one piece has taken out, or two rules for the same question.",
    ]
    for one in shown:
        said += ["", *_pair(one)]
    if near:
        said += [
            "",
            "### Pairs in which only a file of one uses a file of the other, and nothing new in it",
            *(f"- {_title(one)}: {_near(one.near)}" for one in near),
        ]
    if empty:
        names = _some([_title(one) for one in empty], 40)
        said += [
            "",
            f"The lists have nothing for {names}. That doesn't say that they don't meet.",
        ]
    said += [
        "",
        "## What no list answers",
        "",
        *(f"{n}. {one}" for n, one in enumerate(_QUESTIONS, 1)),
        "",
        "## How to try it",
        "",
        "**A CRITICAL or HIGH holds the version, tried or not.** So try each one yourself first, with the real program: play the whole "
        "day on which it happens.",
        f"- Work in an export in a new folder of your own (`git archive {end} | tar -x -C FOLDER`) and delete it at the end.",
        "- Set HOME to an empty folder for each trial, leave T3CODE_HOME unset and set HARNESS_COLOPHON_BIN=/nonexistent/x. No trial "
        "touches a real store, a real ticket or another thread.",
        "- Every command gets a time limit, at most two run at once, and you stop what you have started. Send nothing to an outside "
        "service.",
        "- What you can't try yourself: write **not tried** into the finding, why, and which trial would show it. Name the piece whose "
        "writer has to do it. If there is no trial after 20 minutes, the finding goes to the lead with these words.",
        "",
        "## What you write",
        "",
        "First one line for each seam that you looked at: it holds or it breaks. Then each finding with CRITICAL, HIGH, MEDIUM or LOW, "
        "`file:line` on both sides, which piece takes what for granted, the real day on which it happens, and your trial. Say whether "
        "the reader of one piece alone could have found it. At the end, what you did not look at.",
    ]
    return "\n".join(said) + "\n"


def order(repo: Path, start: str, end: str, lists: Sequence[str]) -> str:
    """The finished order. Where nothing meets there is none: `look` says so, and why."""
    found = look(repo, start, end, lists)
    if not found.needed:
        raise HarnessError("seams_nothing_meets")
    return text(found)
