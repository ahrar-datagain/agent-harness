"""Whether the lines of two threads would clash, as far as this machine can know it: both work here.

Git itself says it, by merging. It gets only the files that both have changed, for all pairs at once, in an empty repository
of our own that borrows the objects. So it costs little, nothing is written where somebody works, and nothing is run that
somebody has set up there.

A branch also has lines that it took over from others. So of each side only counts what came after the last commit that it
took over. Two that have taken over different ones are compared on both, and in doubt nothing is said.

It runs beside the list and never while that is locked: `neighbours_list.compare` says what is to be known before a line is
told, `find` answers, and `compare` then says it. No hook waits for it."""

import os
import re
import stat
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Final, NamedTuple

from harness_core import migration_view, neighbours, own_changes, parity
from harness_core.errors import HarnessError
from harness_core.leak import repository
from harness_core.leak.repository import git
from harness_core.neighbours import APART, CLASH, Row
from harness_core.neighbours_list import Ask, Asked, compare, files_beside, keep

ASK_S: Final = 15
"""How long Git may take for all that is asked in one go. Less than `ALIVE_S`, or another process would begin to look."""
FILES: Final = 300
"""So many files are merged in one go, which takes some seconds. The other pairs of folders come after a rest. One that
has more by itself is asked for alone, so that it takes no answer from the others."""
COMMITS: Final = 20_000
"""So far back somebody's own work is told from that of others."""
LARGE: Final = 2 << 20
"""Of a larger file only is said that it was changed."""
_ERRORS: Final = (HarnessError, OSError, ValueError, LookupError)
# Git reads paths line by line, and takes one with this at its beginning for quoted.
_ODD: Final = re.compile(r'"|.*[\r\n]', re.DOTALL)
_ENDS: Final = re.compile(r"\.\w+$", re.ASCII)
# Nothing that somebody has set up for all repositories holds in ours.
_ALONE: Final = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_ATTR_NOSYSTEM": "1",
}


class Three(NamedTuple):
    """What Git merges: the content of one file, and what two sides have made of it."""

    base: str
    one: str
    other: str
    path: str


class Merged(NamedTuple):
    """What came out: the content, and the function before the first and before the last line of each clash."""

    content: str
    clean: bool
    clashes: list[tuple[str, str]]
    # Whether the first side had some of what the other one has done already, so that it is no change any more.
    had: bool = False


class Merger:
    """An empty repository in a temporary folder, with the objects of another one."""

    def __init__(self, folder: Path, objects: Path, languages: str) -> None:
        self.at, self.new, self.languages = folder / "git", folder / "new", languages
        for name in ("refs", "objects/info"):
            (self.at / name).mkdir(parents=True)
        self.new.mkdir()
        (self.at / "HEAD").write_text("ref: refs/heads/none\n")
        borrowed = f"{objects}\n{self.new}\n"
        (self.at / "objects/info/alternates").write_text(borrowed)

    def ask(self, *args: str, data: str = "", missing: bool = False) -> str:
        plain = ("-c", self.languages, "-c", f"core.bigFileThreshold={LARGE}")
        said, env = os.fsencode(data), _env() | _ALONE
        return os.fsdecode(
            git(self.at, *plain, *args, data=said, env=env, missing=missing)
        )

    def contents(self, wanted: Iterable[tuple[str, str]]) -> dict[tuple[str, str], str]:
        """Which content each file has in each commit. One that is not there is left out."""
        some = sorted(set(wanted))
        raw = self.ask(
            *("cat-file", "--batch-check=%(objecttype) %(objectname)"),
            data="".join(f"{commit}:{path}\n" for commit, path in some),
        )
        rows = zip(some, raw.split("\n"), strict=False)
        return {one: row[5:] for one, row in rows if row.startswith("blob ")}

    def lies(self, checkout: Path, paths: Sequence[str]) -> dict[str, str]:
        """The same for what lies in a folder now. Only our own repository gets it."""
        there = [path for path in paths if _plain(checkout / path)]
        if not there:
            return {}
        env = _env() | {"GIT_OBJECT_DIRECTORY": str(self.new)}
        asked = "hash-object", "-w", "--stdin-paths"
        data = os.fsencode("".join(f"{path}\n" for path in there))
        said = git(checkout, *asked, data=data, env=env).decode().split()
        return dict(zip(there, said, strict=True))

    def merge(
        self, asked: Sequence[Three], *more: str, had: bool = False
    ) -> list[Merged]:
        """All at once: each file has the number of its question as its name. With `had` it is also asked for that."""
        if not asked:
            return []
        names = [
            f"{n}{found[0] if (found := _ENDS.search(one.path)) else ''}"
            for n, one in enumerate(asked)
        ]
        sides = (
            "".join(map("100644 blob {}\t{}\n".format, side, names))
            for side in list(zip(*asked, strict=True))[:3]
        )
        trees = self.ask("mktree", "--batch", data="\n".join(sides)).split()
        base, one, other = self._commits(trees)
        how = *more, "--write-tree", "--stdin", "-z", "--name-only", "--no-messages"
        _, tree, *stuck = self.ask(
            *("-c", "merge.renames=false", "merge-tree", *how),
            data=f"{base} -- {one} {other}\n",
        ).split("\0")
        rows = self.ask("ls-tree", tree).splitlines()
        content = {
            name: row.split()[2] for row, _, name in (r.partition("\t") for r in rows)
        }
        clashes = self._where(tree, one, other) if any(stuck) else {}
        less = set[str]()
        if had:
            # What the other side has done, before and after.
            much = self._much(trees[0], trees[2]) - self._much(trees[1], tree)
            less = {name for name, _ in much}
        return [
            Merged(
                content[name], name not in stuck, clashes.get(name, []), name in less
            )
            for name in names
        ]

    def _much(self, one: str, other: str) -> set[tuple[str, str]]:
        """How many lines of each file differ between two trees."""
        rows = self.ask("diff-tree", "--numstat", one, other).splitlines()
        return {(name, much) for much, _, name in (r.rpartition("\t") for r in rows)}

    def _commits(self, trees: Sequence[str]) -> list[str]:
        """An older Git merges only commits. And only in a commit it names the functions as the language of a file has them."""
        for tree in trees:
            who = "nobody <> 0 +0000"
            text = f"tree {tree}\nauthor {who}\ncommitter {who}\n\nto be merged\n"
            (self.at / tree).write_text(text)
        return self.ask(
            *("hash-object", "-t", "commit", "-w", "--stdin-paths"),
            data="".join(f"{self.at / tree}\n" for tree in trees),
        ).split()

    def _where(
        self, tree: str, one: str, other: str
    ) -> dict[str, list[tuple[str, str]]]:
        """Git names the function as it does in the head of a hunk. A file that it cannot merge by lines has no marks."""
        begins, ends = f"<<<<<<< {one}", f">>>>>>> {other}"
        asked = ("grep", "-z", "-n", "-p", "-I", "-e", f"^{begins}", "-e", f"^{ends}")
        found: dict[str, list[tuple[str, str]]] = defaultdict(list)
        last, first = "", ""
        # Of each file its lines in turn: a function, and then the marks in it.
        file = ""
        # Of a file that is no text there is nothing to be found.
        said = self.ask(*asked, *self._commits([tree]), missing=True)
        for row in said.split("\n"):
            if row.count("\0") < 2:
                continue
            name, _, text = row.split("\0", 2)
            if name != file:
                file, last = name, ""
            if text.startswith(begins):
                first = last
            elif text.startswith(ends):
                found[name.partition(":")[2]].append((first, last))
            else:
                last = text
        return found


def _env() -> dict[str, str]:
    """Without what is meant for another repository."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _plain(path: Path) -> bool:
    with suppress(OSError):
        found = path.lstat()
        return stat.S_ISREG(found.st_mode) and found.st_size <= LARGE
    return False


class History:
    """The commits of some branches with their parents, for as long as anybody works on one. Each has one bit, and with it
    those of all that is below it."""

    def __init__(self, repo: Path, heads: Collection[str]) -> None:
        self.parents: dict[str, list[str]] = {}
        self.bit: dict[str, int] = {}
        self.has: dict[str, int] = {}
        asked = "--topo-order", "--reverse", "--parents", f"--max-count={COMMITS}"
        since = f"--since={own_changes.COPIES_S} seconds ago"
        rows = own_changes.ask(repo, "rev-list", *asked, since, *sorted(set(heads)))
        for one, *of in map(str.split, rows.splitlines()):
            # The parents come first. One that does not is too old, and what is below it does not matter.
            for parent in of:
                self._add(parent, [])
            self._add(one, of)
        for head in heads:
            self._add(head, [])
        self.taken = lru_cache(None)(self._taken)
        self.steps = lru_cache(None)(self._steps)
        self._mine = lru_cache(None)(self._own_and_joined)

    def _add(self, one: str, of: list[str]) -> None:
        if one not in self.bit:
            self.parents[one], self.bit[one] = of, 1 << len(self.bit)
            self.has[one] = self.bit[one]
            for parent in of:
                self.has[one] |= self.has[parent]

    def _own_and_joined(self, made: frozenset[str]) -> frozenset[str]:
        """One that joins others to somebody's own work brings nothing of its own."""
        mine = {*made}
        for one, of in self.parents.items():
            if len(of) > 1 and not mine.isdisjoint(of):
                mine.add(one)
        return frozenset(mine)

    def _taken(self, top: str, made: frozenset[str]) -> str:
        """The last commit that was taken over from others, below or at this one. All that came after it is one's own.

        Empty if there are several, none of them above the others: then nobody can tell one's own lines from those."""
        mine = self._mine(made)
        ends, seen, todo = set[str](), {top}, [top]
        while todo:
            if (one := todo.pop()) not in mine:
                ends.add(one)
                continue
            new = [parent for parent in self.parents[one] if parent not in seen]
            seen.update(new)
            todo += new
        last = [
            one
            for one in ends
            if not any(self.bit[one] & self.has[other] for other in ends - {one})
        ]
        return last[0] if len(last) == 1 else ""

    def _steps(
        self, head: str, made: frozenset[str], there: frozenset[str]
    ) -> tuple[list[tuple[str, str]], bool]:
        """From where a branch has changed a file itself, step by step: from the head down to the last commit that was taken
        over, and then from its next own commit `there`, which has changed the file. And whether that is all of them."""
        found, top = list[tuple[str, str]](), head
        while last := self.taken(top, made):
            found.append((top, last))
            under = [one for one in there if self.bit[one] & self.has[last]]
            if not under:
                return found, True
            top = max(under, key=self.bit.__getitem__)
            if any(not self.bit[one] & self.has[top] for one in under):
                break
        return found, False


class Here(NamedTuple):
    """What this machine has read: each folder with its checkouts and what lies open in them, what each repository is
    called, and the commits that each checkout has made itself, with the files in them."""

    folders: Mapping[str, Row]
    ids: Mapping[str, str]
    own: Mapping[str, Mapping[str, Collection[str]]]

    def checkout(self, folder: str, id_: str) -> tuple[str, str]:
        some = [
            (one, git)
            for one, git in self.folders.get(folder, {}).get("checkouts", ())
            if self.ids.get(git) == id_
        ]
        return some[0] if len(some) == 1 else ("", "")


type _File = tuple[str, str, str]
"""Two checkouts and a path."""


def find(
    asks: Iterable[Ask], here: Here, languages: str
) -> dict[tuple[str, str, str], str]:
    """The answers: `apart` if Git would merge what the two have done to the file, and `clash` at the places where it would
    not. Nothing where it cannot say it."""
    found: dict[tuple[str, str, str], str] = {}
    of: dict[str, dict[_File, list[Ask]]] = defaultdict(lambda: defaultdict(list))
    loose: dict[str, Collection[str]] = {}
    for ask in asks:
        found[ask.key] = ""
        folders = sorted(ask.folders)
        (one, repo), (other, its) = (
            here.checkout(at, ask.repository) for at in folders
        )
        if one and one != other and repo == its and not _ODD.match(ask.path):
            of[repo][one, other, ask.path].append(ask)
            for folder, at in zip(folders, (one, other), strict=True):
                loose[at] = here.folders[folder].get("loose", {}).get(at, {})
    for repo, files_ in of.items():
        with suppress(*_ERRORS), TemporaryDirectory(prefix="harness-clash-") as folder:
            merger = Merger(Path(folder), Path(repo) / "objects", languages)
            for file, places in _merges(merger, Path(repo), files_, loose, here.own):
                for ask in files_[file]:
                    if places is None:
                        found[ask.key] = APART
                    elif ask.place in places or not ask.place and places:
                        found[ask.key] = CLASH
    return found


def _merges(
    merger: Merger,
    repo: Path,
    files_: Mapping[_File, Sequence[Ask]],
    loose: Mapping[str, Collection[str]],
    own: Mapping[str, Mapping[str, Collection[str]]],
) -> Iterable[tuple[_File, set[str] | None]]:
    """For each file that Git can merge by lines the places where it would not. None if it merges all of it."""
    main = repo.parent if repo.name == ".git" else repo
    heads = {
        os.path.realpath(tree["worktree"]): tree.get("HEAD", "").strip("0")
        and tree["HEAD"]
        for tree in parity.worktrees(main)
    }
    wanted: dict[str, set[str]] = defaultdict(set)
    for one, other, path in files_:
        wanted[one].add(path)
        wanted[other].add(path)
    lies: dict[str, dict[str, str | None]] = {}
    for at, paths in wanted.items():
        with suppress(*_ERRORS):
            if heads[at]:
                lies[at] = _lies(merger, Path(at), sorted(paths), loose[at])
    history = History(main, {heads[at] for at in lies})

    @lru_cache(None)
    def made(at: str, other: str) -> frozenset[str]:
        # What the other one has as well is taken over by both, whoever made it.
        has = history.has[heads[other]]
        return frozenset(
            one
            for one in own.get(at, {})
            if (bit := history.bit.get(one)) and not bit & has
        )

    steps = {
        (at, file): history.steps(heads[at], mine, there)
        for file in files_
        if file[0] in lies and file[1] in lies
        for at, other in (file[:2], file[1::-1])
        for mine in [made(at, other)]
        for there in [frozenset(one for one in mine if file[2] in own[at][one])]
    }
    known = merger.contents(
        (commit, file[2])
        for (_, file), (some, _) in steps.items()
        for step in some
        for commit in step
    )

    def began(at: str, file: _File) -> tuple[str, bool]:
        """The content with which a side began, and whether all that it has done to the file came after it."""
        some, whole = steps.get((at, file), ([], False))
        if not some:
            return "", False
        (_, last), *more = some
        for top, below in more:
            # If others have not changed the file in between, its own work goes on below.
            if not (now := known.get((last, file[2]))) or now != known.get(
                (top, file[2])
            ):
                return now or "", False
            last = below
        return known.get((last, file[2]), ""), whole

    def now(at: str, path: str) -> str:
        there = lies.get(at, {})
        return (
            (there[path] or known.get((heads[at], path), "")) if path in there else ""
        )

    # Each file as the one side began with it, and as the other one did.
    both: dict[_File, tuple[Three, Three]] = {}
    doubt = set[_File]()
    for file in files_:
        one, other, path = file
        (a, sure), (b, sure_too) = began(one, file), began(other, file)
        three = Three(a, now(one, path), now(other, path), path)
        if all(three) and b:
            both[file] = three, three._replace(base=b)
            if not (sure and sure_too):
                doubt.add(file)
    yield from _compared(merger, both, files_, doubt)


def _compared(
    merger: Merger,
    began: Mapping[_File, tuple[Three, Three]],
    files_: Mapping[_File, Sequence[Ask]],
    doubt: set[_File],
) -> Iterable[tuple[_File, set[str] | None]]:
    """Where the two began with the same content, Git merges what each has made of it. Otherwise it first carries what the
    one has done over to what the other one began with, and the other way round. What stands right beside a change that was
    taken over is left out then: nobody can tell whose clash it would be. Where there is `doubt` Git is not said to merge."""
    questions = {(file, 0): a for file, (a, b) in began.items() if a.base == b.base}
    carried = {
        (file, n): (
            Three(b.base, a.base, a.other, a.path)
            if not n
            else Three(a.base, b.base, a.one, a.path)
        )
        for file, (a, b) in began.items()
        if a.base != b.base
        for n in (0, 1)
    }
    # What a side did can be there already, from others. If that is so of both, a clash between the two is seen in neither
    # direction.
    had: dict[_File, int] = defaultdict(int)
    left = carried
    for how in ((), ("-X", "ours")):
        said = zip(left, merger.merge([*left.values()], *how, had=True), strict=True)
        left = {}
        for (file, n), merged in said:
            three = began[file][n]
            had[file] += merged.had
            if had[file] > 1:
                doubt.add(file)
            if merged.clean:
                side = {"one" if n else "other": merged.content}
                questions[file, n] = three._replace(**side)
            else:
                doubt.add(file)
                if merged.clashes:
                    left[file, n] = carried[file, n]
    places: dict[_File, set[str]] = defaultdict(set)
    whole = set[_File]()
    answers = zip(questions, merger.merge([*questions.values()]), strict=True)
    for (file, _), merged in answers:
        if merged.clean:
            whole.add(file)
        else:
            doubt.add(file)
            places[file] |= _at(merged, file[2], {ask.place for ask in files_[file]})
    for file, at in places.items():
        yield file, at
    for file in whole - doubt:
        yield file, None


def _at(merged: Merged, path: str, places: Collection[str]) -> set[str]:
    """Which of these places the clashes are at. The last function in a clash is named first: one whose own head is changed
    begins in the one before."""
    named = (
        [own_changes.place_in(path, head) for head in (last, first)]
        for first, last in merged.clashes
    )
    return {next((one for one in both if one in places), both[1]) for both in named}


def _lies(
    merger: Merger, at: Path, paths: Sequence[str], loose: Collection[str]
) -> dict[str, str | None]:
    """What lies in a checkout now: the content of each file, or None for one that is as in the last commit. Left out is what
    cannot be read, and a file for which somebody has set up another way to merge, or a program that changes it."""
    asked = "check-attr", "--stdin", "-z", "merge", "filter"
    data = os.fsencode("".join(f"{path}\0" for path in paths))
    said = own_changes.ask(at, *asked, data=data).split("\0")
    rows = zip(said[::3], said[2::3], strict=False)
    odd = {path for path, how in rows if how != "unspecified"}
    plain = [path for path in paths if path not in odd]
    new = merger.lies(at, [path for path in plain if path in loose])
    return {path: new.get(path) for path in plain if path in new or path not in loose}


def settle(state: Path, asked: Asked, now: float | None = None) -> Asked:
    """Ask Git, and then compare again with the answers. What cannot be known is said as nothing, and then the line is as
    it would be without Git. What was never answered comes first, and what is too much comes back.

    Only the one process that looks here asks, so no answer comes after a later one. What came back has waited for its
    turn, and an answer counts from `now`."""
    here, compared, asks = asked
    now = compared if now is None else now
    if not asks:
        return Asked()
    neighbours.goes_on(state)
    names = {f"folder:{folder}" for ask in asks for folder in ask.folders}
    with neighbours.opened(state) as db:
        kept = migration_view.kept(db, "ids", *names) if db else {}
        folders: dict[str, Row] = {name[7:]: kept[name] for name in names & kept.keys()}
        gits = {f"repo:{git}" for of in folders.values() for _, git in of["checkouts"]}
        repos = migration_view.kept(db, *gits).values() if db else ()
    own = {
        checkout: {oid: changed for _, oid, changed in made.values()}
        for repo in repos
        for checkout, made in repo["own"].items()
    }
    known = Here(folders, kept.get("ids", {}), own)
    # Where many files have changed at once, nobody knows yet whether what lies there will stay.
    many = {one for folder in folders.values() for one in folder.get("many", ())}
    asks = [
        ask
        for ask in sorted(asks, key=lambda ask: ask.last)
        if many.isdisjoint(known.checkout(at, ask.repository)[0] for at in ask.folders)
    ]
    pairs: dict[tuple[str, ...], list[Ask]] = defaultdict(list)
    for ask in asks:
        pairs[tuple(sorted(ask.folders))].append(ask)
    some, files_ = list[Ask](), 0
    for of in pairs.values():
        files_ += len({(ask.repository, ask.path) for ask in of})
        if some and files_ > FILES:
            break
        some += of
    if not some:
        return Asked()
    languages = own_changes.attributes(files_beside(state))
    with repository.within(ASK_S):
        found = find(some, known, languages)
    said = {"\t".join(ask.key): [*ask.times, now, found[ask.key]] for ask in some}
    with neighbours.writing(state) as db:
        keep(db, now, clash=said)
        return compare(db, state, here, now)
