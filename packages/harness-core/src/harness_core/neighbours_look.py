"""One look at who changes what on this machine: T3 says who works where, and Git what each branch has made itself.

A look never takes more than a few percent of one processor: the pause before the next one is a multiple of the
processor time of the last one."""

import json
import os
import resource
import signal
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from functools import lru_cache, partial
from importlib import import_module
from itertools import batched
from pathlib import Path
from typing import Any, Final

from harness_core import (
    board,
    desk,
    disk_said,
    files,
    fresh_readers,
    handed,
    handed_turns,
    improve,
    migration_view,
    move_rest,
    neighbours,
    neighbours_clash,
    neighbours_list,
    neighbours_place,
    older,
    own_changes,
    packet,
    paths,
    pulls,
    pulls_ask,
    readings,
    stopped,
    threads,
    ticket_of,
    waiting,
    who_read,
    words,
    write_log,
)
from harness_core.errors import HarnessError
from harness_core.leak import repository
from harness_core.neighbours import Row
from harness_core.neighbours_list import (
    DOOR,
    GOES_ON,
    HANDED,
    NUMBERS,
    PACKETS,
    READ,
    READ_BEFORE,
    REPOSITORY,
    SAME_S,
    SETTINGS,
    TEXTS,
    THREADS,
    Asked,
    compare,
    digest,
    files_beside,
    join,
    keep,
    keep_all,
    own,
    parts,
    plain,
    say,
    woke,
)
from harness_core.neighbours_meet import (
    AGAIN_S,
    ALONE,
    ANSWER_S,
    ERRORS,
    LIFE_S,
    LIMIT_S,
    LINES,
    ONCE_MORE_S,
    PAUSE,
    RARELY_S,
    Teller,
    cannot,
    compare_here,
    cpu,
    my_name,
    quietly,
    second,
)
from harness_core.numbers import days
from harness_core.stays import exchanged
from harness_core.threads import Address

ALL_S: Final = 60
"""How old what is known of a folder may be in which a thread is running. A hook that names it does not wait for that."""
AT_ONCE: Final = 30
"""More files than this that were not open in a folder at its last look count only half a minute later, if they are still
open. A check that swaps the files of its folder for a moment changes all that everybody else does. Of 1,111 commits on
three machines 98 in 100 had no more."""
ALSO: Final = 1
"""How many folders go along with each look that nobody has named."""
STAYS_S: Final = 60
"""How long a look waits for the next edit before it ends."""
SOON_S: Final = 5
LOOKS_S: Final = 0.2
STEP_S: Final = 30
"""How long Git may take for one repository, or for a few folders. What hangs is named then, and the rest goes on."""
ACTIVE: Final = ("running", "waiting", "starting", "preparing", "queued")


@dataclass
class _Folder:
    """A worktree of one's own, or the folder of a project in which several work."""

    at: str
    own: bool
    people: list[Address] = field(default_factory=list[Address])
    active: bool = False


def _folders(seen: threads.Look) -> dict[str, _Folder]:
    found: dict[str, _Folder] = {}

    def add(at: str, own: bool, who: Address, active: bool) -> None:
        if at:
            one = found.setdefault(at, _Folder(at, own))
            one.people.append(who)
            one.active |= active

    # Who works in the folder of another thread comes after it.
    for t in sorted(seen.threads, key=lambda t: bool(t.parent)):
        who = seen.machine, t.id
        add(t.folder or t.root, bool(t.folder), who, t.state in ACTIVE)
    for to, folder in seen.moved.values():
        if folder not in found:
            add(folder, True, to, False)
    return found


def _shared(
    who: Mapping[str, _Folder], folders: Mapping[str, Row]
) -> dict[str, _Folder]:
    """The repositories that a worktree only links to. All who have such a link work in the same folder."""
    found: dict[str, _Folder] = {}
    for at, folder in who.items():
        for link in folders[at].get("links", ()):
            one = who.get(link) or found.setdefault(link, _Folder(link, False))
            if not one.own:
                one.people += folder.people
                one.active |= folder.active
    return found


def _claimed(
    config: paths.HarnessPaths, folder: _Folder, here: str
) -> dict[str, list[Address]]:
    """Who has edited which file in a folder of several. Git cannot say that."""
    from harness_core import radar

    people = set(folder.people)
    found: dict[str, list[Address]] = {}
    with suppress(*ERRORS, sqlite3.Error):
        for claim in radar.active_claims(config, Path(folder.at))[0]:
            who = here, claim.message_thread_id or claim.thread_id
            at = os.path.realpath(f"{claim.checkout or folder.at}/{claim.path}")
            if who in people and Path(at).is_relative_to(folder.at):
                found.setdefault(at, []).append(who)
    return found


def _quiet(config: paths.HarnessPaths, ws: Path) -> bool:
    """Whether somebody has switched it off for a project. Then nothing in it is read."""
    from harness_core import radar

    with suppress(*ERRORS, sqlite3.Error), radar.open_db(config, ws) as db:
        return not radar.effective_settings(db)["enabled"]
    return False


def _rules(
    inside: Iterable[Sequence[str]], known: dict[str, Row], was: Mapping[str, Row]
) -> dict[str, Row]:
    """What the policy that holds for each repository says: which files count for nobody, and which lines are published.
    All worktrees of a repository have the same, so it is asked for once. `was` has the last ones by repository: they go
    on for as long as the file cannot be read, because somebody may just be writing it."""
    from harness_core import migration_map, workspace_policy

    found: dict[str, Row] = {}
    for checkout, git in inside:
        if git not in known:
            # A worktree can go at any time, and all others have the rule of this one.
            main = Path(git).parent if Path(git).name == ".git" else Path(checkout)
            rule: Row = {"ignore": [], "lines": [], **was.get(git, {}), "broken": ""}
            try:
                with workspace_policy.only_shows():
                    raw = workspace_policy.load_section(main, "neighbours")
                    ignore = neighbours.validate(raw)["ignore"]
                    line = migration_map.settings_of(main)
                if not main.is_dir():
                    raise FileNotFoundError
                lines = [line[key] for key in ("live", "qa") if line[key]]
                rule |= {"ignore": ignore, "lines": lines}
            except ERRORS as exc:
                why = f"{main.name} could not be read ({_code(exc)})"
                rule["broken"] = f"{SETTINGS}{why}"
            known[git] = rule
        found[checkout] = known[git]
    return found


def _code(exc: Exception) -> str:
    if not isinstance(exc, HarnessError):
        return type(exc).__name__
    return f"{exc.code}{', a link' * (exc.detail.get('reason') == 'link')}"


@lru_cache(16_384)
def _counts(path: str, ignore: tuple[str, ...]) -> bool:
    name = path.rpartition("/")[2]
    return not any(fnmatchcase(path, one) or fnmatchcase(name, one) for one in ignore)


@lru_cache(16_384)
def _lists(path: str, ignore: tuple[str, ...]) -> frozenset[str]:
    """The parts of a file to which everybody adds a line, such as `docs/plan.md#What we learned`. The rest of the file counts."""
    named = [one.partition("#") for one in ignore]
    return frozenset(part for at, _, part in named if part and fnmatchcase(path, at))


@dataclass
class Memory:
    """What the process that stays has read. All of it can be read again, and none of it changes without a sign."""

    # What the last comparison wants to know of Git.
    git: Asked = Asked()
    # Of each log the sign of the file, and what it says.
    logs: dict[Path, tuple[object, own_changes.Log]] = field(
        default_factory=dict[Path, tuple[object, own_changes.Log]]
    )
    # By repository: commits that are on no branch any more, or that are gone, and what the published lines have.
    old: dict[str, dict[str, own_changes.Commit | None]] = field(
        default_factory=dict[str, dict[str, own_changes.Commit | None]]
    )
    copies: dict[str, tuple[list[str], set[str]]] = field(
        default_factory=dict[str, tuple[list[str], set[str]]]
    )
    # What Git has said of the open files, and by repository of the open commits: for which published lines and branches.
    diffs: own_changes.Diffs = field(default_factory=dict[Path, Any])
    open: dict[str, tuple[list[str], set[str], dict[str, own_changes.Commit]]] = field(
        default_factory=dict[str, tuple[list[str], set[str], Any]]
    )
    # How far the clock is from the one that nobody can set.
    clock: float = field(default_factory=lambda: time.time() - time.monotonic())

    def forgets(self) -> None:
        """If somebody has set the clock, no time says any more whether a file is still the same."""
        clock = time.time() - time.monotonic()
        if abs(clock - self.clock) > 1:
            self.clock = clock
            self.logs.clear()
            self.diffs.clear()

    def commits(
        self, main: Path, heads: Iterable[str], tips: list[str]
    ) -> dict[str, own_changes.Commit]:
        """The open commits of these branches."""
        wanted, key = {*heads} - {""}, str(main)
        last, before, known = self.open.pop(key, (tips, set[str](), {}))
        found: dict[str, own_changes.Commit] | None = None
        if before and last == tips:
            # What was thrown away may be gone.
            with suppress(HarnessError):
                found = own_changes.commits(main, wanted, tips, before, known)
        if found is None:
            found = own_changes.commits(main, wanted, tips)
        self.open[key] = tips, wanted, found
        return found

    def log(self, at: Path) -> own_changes.Log:
        from harness_core import parity

        try:
            now = own_changes.sign(at, time.time_ns())
            if now is None or at not in self.logs or self.logs[at][0] != now:
                self.logs[at] = now, own_changes.read_log(parity.moves_in(at))
        except OSError, ValueError:
            return own_changes.Log({}, {})
        return self.logs[at][1]

    def left(self, main: Path, oids: Collection[str]) -> dict[str, own_changes.Commit]:
        known = self.old.setdefault(str(main), {})
        if new := oids - known.keys():
            known |= {**dict.fromkeys(new), **own_changes.left(main, new)}
        return {oid: commit for oid in oids if (commit := known[oid])}

    def published(self, main: Path, tips: list[str], now: float) -> set[str]:
        known = self.copies.get(str(main))
        if known is None or known[0] != tips:
            there = own_changes.copies(main, tips, now)
            known = self.copies[str(main)] = tips, set(there)
        return known[1]


@dataclass
class _Asked:
    """What is to be known of one repository."""

    git: Path
    # The checkouts in it that open threads work in, the names of its lines, and where other machines say that these
    # stand.
    theirs: Collection[str]
    lines: Sequence[str]
    told: Mapping[str, Collection[str]]
    # The commits that somebody says are open, here or on another machine, by the repository.
    open: Mapping[str, Collection[str]]
    # What was in no commit yet at the last look, by the checkout.
    loose: Mapping[str, Row]


def _repository(
    memory: Memory, asked: _Asked, kept: Row, now: float, languages: str
) -> Row:
    """What each of these checkouts has made itself. Read again only if one of them or a line has moved."""
    from harness_core import parity

    main = asked.git.parent if asked.git.name == ".git" else asked.git
    id_ = kept.get("id") or own_changes.identity(main)
    if not id_:
        return {}
    names = dict.fromkeys((*asked.lines, "origin/main", "origin/master", "origin/qa"))
    tips, here_ = own_changes.published(
        main, [f"refs/remotes/{n}" for n in names], asked.told.get(id_, ())
    )
    checkouts = [
        own_changes.Checkout(
            os.path.realpath(tree["worktree"]),
            tree.get("HEAD", "").strip("0") and tree["HEAD"],
            tree.get("branch", ""),
        )
        for tree in parity.worktrees(main)
        if "prunable" not in tree
    ]
    # A branch that Git cannot read counts from where it stood last.
    lost = {
        one.branch: parity.stood(main, one.branch)
        for one in checkouts
        if not one.head and parity.stands_on_damaged(Path(one.folder))
    }
    there = own_changes.here(main, {*lost.values()} - {""})
    checkouts = [
        one._replace(head=lost[one.branch]) if lost.get(one.branch) in there else one
        for one in checkouts
    ]
    open_ = [checkout for checkout in checkouts if checkout.folder in asked.theirs]
    said = {*asked.open.get(id_, ())}
    done = memory.published(main, tips, now)
    mark = digest([own_changes.READER, tips, open_])
    if mark == kept.get("mark"):
        return {**kept, "published": sorted(done & said)}
    found = memory.commits(main, [c.head for c in open_], tips)
    logs: dict[str, own_changes.Log] = {}
    beside = parity.store(main) / "logs"
    for ref in {**parity.ref_inventory(main)[0], **lost}:
        if ref.startswith("refs/heads/"):
            logs[ref] = memory.log(beside / ref)
    for checkout in checkouts:
        # A rebase is only in the log of the folder, and a folder that was made anew has only that of its branch.
        with suppress(OSError, ValueError, HarnessError):
            branch = logs.pop(checkout.branch, own_changes.Log({}, {}))
            folder = memory.log(parity.ref_log(Path(checkout.folder), "HEAD"))
            logs[checkout.folder] = own_changes.together(branch, folder)
    old = memory.left(
        main, {oid for log in logs.values() for oid in log.made} - found.keys()
    )
    # Who made a commit is asked of all branches, and what it changed only of those that somebody works in.
    of_each = own_changes.own(found, done, open_, logs, old)
    before: Row = kept.get("own", {})
    known: dict[str, own_changes.Places] = {
        oid: {
            path: {name: mark for name, (_, mark) in at.items()}
            for path, at in changed.items()
        }
        for one in before.values()
        for _, oid, changed in one.values()
    }
    lacks = {mine.oid for one in of_each for mine in one.values()} - known.keys()
    known |= own_changes.facts(main, lacks, languages)
    own_: Row = {}
    for checkout, one in zip(open_, of_each, strict=True):
        last: Row = before.get(checkout.folder, {})
        loose = asked.loose.get(checkout.folder, {})
        if not checkout.head and checkout.branch in lost:
            # Nobody knows where it stood. What it had made then goes on.
            own_[checkout.folder] = last
            continue
        own_[checkout.folder] = {
            key: [
                mine.first,
                mine.oid,
                _dated(mine, known.get(mine.oid, {}), last.get(key), loose),
            ]
            for key, mine in one.items()
        }
    return {
        **{"id": id_, "name": main.name, "mark": mark, "lines": here_, "own": own_},
        "published": sorted(done & said),
    }


def _dated(
    mine: own_changes.Mine, at: own_changes.Places, last: Any, loose: Row
) -> Row:
    """When each place in a commit was changed last. A commit that was amended is still the same one, but what is new in
    it is new. And to commit is no change: what was open before with the same content keeps its time."""
    was: Row = last[2] if last else {}
    when = mine.since if last else mine.first
    return {
        path: own_changes.dated(
            when, marks, {**loose.get(path, {}), **was.get(path, {})}
        )
        for path, marks in at.items()
    }


@dataclass
class _Work:
    """What one look has in hand."""

    config: paths.HarnessPaths
    now: float
    seen: threads.Look
    who: dict[str, _Folder]
    # What was read of each folder and each repository, and of one that nothing has happened in, what is kept of it.
    folders: dict[str, Row]
    settings: dict[str, Row]
    claims: dict[str, dict[str, list[Address]]] = field(
        default_factory=dict[str, dict[str, list[Address]]]
    )

    def counts(self, at: str, checkout: str, path: str, places: Row) -> Row:
        """What is left of the changed places of a file without the parts to which everybody adds."""
        lists = _lists(path, tuple(self.settings[at]["of"][checkout]["ignore"]))
        return {name: its for name, its in places.items() if name not in lists}

    def people(self, at: str, checkout: str, path: str) -> list[Address]:
        """Who has changed a file in a folder. In one's own it is the one who has the folder, unless somebody else that
        works there as well has edited it. In the folder of a project nobody can say it of the others."""
        if not _counts(path, tuple(self.settings[at]["of"][checkout]["ignore"])):
            return []
        folder = self.who[at]
        if folder.own and len(folder.people) == 1:
            return folder.people
        if at not in self.claims:
            self.claims[at] = _claimed(self.config, folder, self.seen.machine)
        return self.claims[at].get(f"{checkout}/{path}") or (
            folder.people[:1] if folder.own else []
        )

    def part(self, git: str, repo: Row, before: Row) -> Row:
        """What each thread changes in one repository."""
        found: Row = {}

        def of(person: Address) -> Row:
            return found.setdefault(
                join(person), {"keys": {}, "loose": {}, "ranges": []}
            )

        def ranges(person: Address, key: str, path: str, places: Row) -> None:
            for a, b in own_changes.ranges(places):
                of(person)["ranges"].append([key, path, places[""][0], a, b])

        def was(person: Address, key: str, path: str) -> bool:
            keys = before.get(join(person), {}).get("keys", {})
            return path in keys.get(key, (0, {}))[1]

        for at, folder in self.who.items():
            for checkout, its_git in self.folders.get(at, {}).get("checkouts", ()):
                if its_git != git:
                    continue
                for key, (when, _, changed) in repo["own"].get(checkout, {}).items():
                    for path, all_ in changed.items():
                        if not (places := self.counts(at, checkout, path, all_)):
                            continue
                        people = self.people(at, checkout, path)
                        if not folder.own:
                            # A claim ends after a while, and the commit is still theirs.
                            people = people or [
                                one for one in folder.people if was(one, key, path)
                            ]
                        for person in people:
                            ranges(person, key, path, places)
                            said = of(person)["keys"].setdefault(key, [when, {}])
                            said[1][path] = {
                                name: at_ for name, (at_, _) in places.items()
                            }
                loose = self.folders[at]["loose"].get(checkout, {})
                for path, all_ in loose.items():
                    if not (places := self.counts(at, checkout, path, all_)):
                        continue
                    for person in self.people(at, checkout, path):
                        ranges(person, "", path, places)
                        times = {name: when for name, (when, _) in places.items()}
                        of(person)["loose"][path] = times
        # Whoever has moved may have taken the folder along, and its log. What was made here is known from before.
        done = set(repo["published"])
        for old, (to, _) in self.seen.moved.items():
            last = before.get(join(to)) or before.get(join((self.seen.machine, old)))
            if last and join(to) not in found:
                keys = {
                    key: said for key, said in last["keys"].items() if key not in done
                }
                found |= {join(to): {"keys": keys, "loose": {}}} if keys else {}
        return {
            **{key: repo[key] for key in ("id", "name", "published")},
            "people": found,
        }


def look(
    config: paths.HarnessPaths,
    now: float | None = None,
    asked: Sequence[str] | None = None,
    memory: Memory | None = None,
) -> bool:
    """Read what has changed here, and compare. True if there is something that other machines do not know yet. What is to
    be asked of Git is in the memory then: no look waits for it."""
    memory = memory or Memory()
    memory.forgets()
    one = _Look(
        config,
        time.time() if now is None else now,
        neighbours.asked(config.state) if asked is None else asked,
        memory,
    )
    try:
        return one.run()
    except sqlite3.DatabaseError as exc:
        _anew(config.state, exc)
        return one.run()


def _anew(state: Path, exc: sqlite3.DatabaseError) -> None:
    """Take a broken list away. All of it can be read again, and what was told before is then only listed."""
    if isinstance(exc, sqlite3.OperationalError):
        raise exc
    for end in ("", "-wal", "-shm"):
        # harness: allow-private-unlink The list in our own private state, which nobody can read any more.
        Path(f"{neighbours.store(state)}{end}").unlink(missing_ok=True)


def _whole(state: Path) -> None:
    """See to it that the list can be read, before anybody relies on it for ten minutes."""
    try:
        with neighbours.writing(state) as db:
            said = db.execute("PRAGMA quick_check(1)").fetchone()[0]
            if said != "ok":
                raise sqlite3.DatabaseError(said)
    except sqlite3.DatabaseError as exc:
        _anew(state, exc)


@dataclass
class _Look:
    config: paths.HarnessPaths
    now: float
    asked: Sequence[str]
    memory: Memory
    loose: dict[str, Row] = field(default_factory=dict[str, Row])
    # The repositories of which something was read that is in no part yet, also by a look that was cut off.
    due: set[str] = field(default_factory=set[str])
    # By repository, what its policy says now.
    rules: dict[str, Row] = field(default_factory=dict[str, Row])
    # What could not be read: a repository by its `.git`, a checkout by its path, and what a folder holds by its path with
    # a stroke behind it. Each with the reason, the time, and how long it is left alone. Nothing else knows of it.
    failed: dict[str, list[Any]] = field(default_factory=dict[str, list[Any]])
    ends: float = float("inf")
    began: float = field(default_factory=time.monotonic)

    @contextmanager
    def step(self) -> Generator[None]:
        """In here Git has `STEP_S` for all that is asked."""
        self.ends = time.monotonic() + STEP_S
        with repository.within(STEP_S):
            yield

    def tries[T](self, what: str, ask: Callable[[], T], last: T) -> T:
        """What `ask` finds. If that fails, the last goes on, and it is left alone like a machine that does not answer: at
        first shortly, then twice as long each time, whoever asks."""
        _, at, rest = self.failed.get(what, ("", 0.0, 0))
        if 0 <= self.now - at < rest:
            return last
        if time.monotonic() >= self.ends:
            # Another one has used up the time. That one is left alone now, and this one is read at the next look.
            self.failed.setdefault(what, ["no_time_left", self.now, 0])
            return last
        try:
            found = ask()
        except ERRORS as exc:
            rest = min(AGAIN_S, 2 * rest) or ONCE_MORE_S
            self.failed[what] = [_code(exc), self.now, rest]
            return last
        self.failed.pop(what, None)
        return found

    def again(self, what: str) -> bool:
        """Whether it has failed and is to be tried again."""
        _, at, rest = self.failed.get(what, ("", self.now, 1))
        return not 0 <= self.now - at < rest

    def stayed(self, since: float) -> bool:
        """Whether many files that changed at once have had their time."""
        return not 0 <= self.now - since < ONCE_MORE_S

    def keep(self, said: Mapping[str, object]) -> None:
        with neighbours.writing(self.config.state) as db:
            keep_all(db, self.now, said)

    def run(self) -> bool:
        state, now = self.config.state, self.now
        with neighbours.writing(state) as db:
            rows = db.execute(
                "SELECT name, at, said FROM kept WHERE name NOT GLOB 'repo:*'"
            ).fetchall()
        kept: dict[str, tuple[float, Any]] = {
            name: (at, json.loads(said)) for name, at, said in rows
        }
        since, heard = kept.get("heard", (now - threads.HEARD_S, {}))
        seen = threads.look(since - SAME_S)
        if seen is None:
            return False
        if seen.trouble:
            return self.troubled(seen)
        who = _folders(seen)
        self.due.update(kept.get("due", (0.0, []))[1])
        self.failed |= kept.get("failed", (0.0, {}))[1]
        languages = own_changes.attributes(files_beside(state))
        settings: dict[str, Row] = {}
        folders: dict[str, Row] = {}
        self.folders(who, kept, folders, settings, languages)
        shared = _shared(who, folders)
        self.folders(shared, kept, folders, settings, languages)
        who |= shared
        self.one_rule(folders, settings)
        of_git: dict[str, set[str]] = defaultdict(set)
        lines: dict[str, dict[str, None]] = defaultdict(dict)
        for at, one in folders.items():
            for checkout, git in one["checkouts"]:
                of_git[git].add(checkout)
                said = settings[at]["of"][checkout]["lines"]
                lines[git] |= dict.fromkeys(said)
        short: dict[str, Row] = {
            git: repo
            for git, repo in kept.get("repos", (0.0, {}))[1].items()
            if git in of_git
        }
        again = {git for git in of_git if self.again(git)}
        never = of_git.keys() - short.keys() - self.failed.keys()
        touched = (self.due | again | never) & of_git.keys()
        told: dict[str, set[str]] = defaultdict(set)
        open_: dict[str, set[str]] = defaultdict(set)
        forgotten = kept.get("pulls", (0.0, {}))[1]
        pulls_ = {row["url"] for row in forgotten.get("of", ())}
        versions_: Row = {}
        projects_: set[str] = set()
        with neighbours.writing(state) as db:
            for machine, *_, said in parts(db):
                if machine == seen.machine:
                    versions_ = said.get("versions", versions_)
                else:
                    projects_.update(said.get("tickets", {}).get("keys", ()))
                pulls_ |= {row["url"] for row in said.get("pulls", {}).get("of", ())}
                for id_, tips in said.get("lines", {}).items():
                    told[id_].update(tips if machine != seen.machine else ())
                for about in said.get("people", {}).values():
                    open_[said["id"]].update(about["keys"])
            last = migration_view.kept(db, *(f"repo:{git}" for git in touched))
        repos: dict[str, Row] = {}
        # What has failed before comes last, so that it holds up none of the others.
        for git in sorted(touched, key=lambda git: (git in self.failed, git)):
            before = last.get(f"repo:{git}", {})
            names = [*lines[git]]
            asked = _Asked(Path(git), of_git[git], names, told, open_, self.loose)
            ask = partial(_repository, self.memory, asked, before, now, languages)
            with self.step():
                repo = self.tries(git, ask, before)
            if git in self.failed:
                # At once, or a look that is cut off later would begin with it again.
                self.keep({"failed": self.failed})
            if repo:
                repos[git] = repo
                # What every look needs of it. All that was made in one is kept apart, because it is much.
                short[git] = {key: repo[key] for key in ("id", "lines")}
                if repo != before:
                    self.keep({f"repo:{git}": repo})
        for (to, sender), when in seen.heard.items():
            pair = "\t".join((to, *sender))
            heard[pair] = max(heard.get(pair, 0.0), when)
        heard = {pair: at for pair, at in heard.items() if at > now - threads.HEARD_S}
        work = _Work(self.config, now, seen, who, folders, settings)
        stale = [
            (name,)
            for name in kept
            for kind, _, rest in [name.partition(":")]
            if kind in ("folder", "settings") and rest not in who
        ]
        stale += [
            (f"repo:{git}",)
            for git in kept.get("repos", (0.0, {}))[1].keys() - of_git.keys()
        ]
        rules = [rule for one in settings.values() for rule in one["of"].values()]
        broken = {f"{rule['broken']}{GOES_ON}" for rule in rules if rule.get("broken")}
        blind = self.blind(folders)
        offer = self.offer(kept)
        linked = self.linked(kept, pulls_)
        more = {"offer": offer["said"], "linked": linked}
        more["full"] = disk_said.alarm(self.config, self.now)
        more["pulls"] = pulls_ask.said(forgotten)
        more["versions"] = versions_
        # Once in a minute as well.
        if offer is not kept.get("offer", (0.0, {}))[1]:
            from harness_core import versions

            try:
                more["versions"] = versions.look(self.config, versions_, now)
            except ValueError, OSError, sqlite3.Error, HarnessError:
                broken.add("could not read which version of the harness is here")
        try:
            more["waits"] = waiting.everywhere(state)
        except OSError, sqlite3.Error, HarnessError:
            return self.troubled(seen._replace(trouble=desk.NO_QUEUE))
        open_ids = {one.id for one in seen.threads}
        led = open_ids.union(seen.moved)
        out_ = set[str]()
        try:
            out_ = handed.pending(state)
        except OSError, sqlite3.Error, HarnessError:
            broken.add("could not read what was handed out")
        led |= out_
        # A child that has nothing out needs no word here: whatever is said of it goes to its lead.
        try:
            rested = threads.put_to_rest(out_ - open_ids, now - handed.KEPT_S)
        except OSError, sqlite3.Error, HarnessError:
            return self.troubled(seen._replace(trouble=threads.REST_UNKNOWN))
        # The original triple must still fit the preceding reader.
        more["rested"] = {one.id: [one.state, int(one.finished), one.last] for one in rested}  # fmt: skip
        more["rested_info"] = {one.id: [one.title, one.began] for one in rested}
        more["moving"] = [one.id for one in (*seen.threads, *rested) if one.moving]
        origins: Row = {}
        led.update(one.id for one in rested)
        try:
            led = desk.above(state, seen.machine, led, origins=origins)
            if desk.remember(state, led, now):
                led = desk.above(state, seen.machine, led)
        except OSError, sqlite3.Error, HarnessError:
            broken.add("could not note who gave the threads their work")
        stops: list[Row] = []
        try:
            stops = stopped.read(seen.threads, state, now)
        except OSError, ValueError, sqlite3.Error, HarnessError:
            broken.add(desk.NO_STOPS)
        live = kept.get("live", (0.0, {}))[1]
        try:
            with self.step():
                if (went := desk.went_live(state, short, live, now)) != live:
                    self.keep({"live": went})
        except (*neighbours.broken(), TypeError, LookupError):
            broken.add("could not see which hand-ins are live")
        try:
            more["desk"] = desk.everywhere(state, now, led, seen.left, stops)
            more["desk"]["origins"] = [
                [name, project, sorted(repos)]
                for name, (project, repos) in sorted(origins.items())
                if name not in open_ids
            ]
        except OSError, sqlite3.Error, HarnessError:
            # Who has stopped goes along with it, so that is missing as well.
            broken |= {"could not read what lies on the desks of the leads", desk.NO_STOPS}  # fmt: skip
        out: Row = {}
        try:
            out["jobs"] = handed.everywhere(state, now)
        except OSError, sqlite3.Error, HarnessError:
            broken.add("could not read what was handed out")
        try:
            # T3 can settle a remote helper before the next look. Only include launches that the other machine can
            # identify in this exchange. The two reads can overlap, so an open or moving thread takes precedence.
            launches = more.get("desk", {}).get("led", {})
            completed = {
                one.id: one
                for one in rested
                if one.state in (*desk.ENDED, "failed", "new")
                and not one.moving
                and one.id not in open_ids
                and one.id not in seen.moved
                and one.id not in more["waits"]["of"]
                and one.id not in more["waits"]["held"]
                and (by := launches.get(one.id, ("",))[0])
                and neighbours.address(by)[0] != seen.machine
            }
            turns = handed_turns.everywhere(
                state, seen.threads, heard, now, rested=completed
            )
            out["turns"] = [row for row in turns if "launch" not in row]
            out[handed.OUTCOMES] = [row for row in turns if "launch" in row]
        except OSError, ValueError, sqlite3.Error, HarnessError:
            broken.add("could not read how the turns of threads have ended")
        try:
            out["read"] = handed.read_here(state, seen.machine, heard, out.get("turns", ()), now, outcomes=out.get(handed.OUTCOMES, ()))  # fmt: skip
        except OSError, ValueError, sqlite3.Error, HarnessError:
            broken.add("could not read which ends the threads have read")
        try:
            readings.look_all(state, now)
            more["readings"] = readings.everywhere(state, now)
        except ValueError, OSError, sqlite3.Error, HarnessError:
            broken.add("could not read which commits readers have")
        try:
            who_read.look(state, seen.machine, now)
        except (*neighbours.broken(), TypeError, LookupError) as exc:
            broken.add("could not read what readers have said")
            with suppress(OSError, sqlite3.Error, HarnessError):
                who_read.fails(state, exc, now)
        last, errors = kept.get("older_at", (0.0, []))
        if not 0 <= now - last < ALL_S:
            errors = _older(state, seen.machine, now)
            self.keep({"older_at": errors})
        try:
            more["older"] = its = older.everywhere(state)
            its["trouble"] = [*errors, *its["trouble"]]
        except (
            *neighbours.broken(),
            TypeError,
            LookupError,
            ImportError,
            AttributeError,
        ):
            broken.add("could not read the known faults")
        try:
            more["words"] = words.everywhere(state, now)
        except OSError, sqlite3.Error, HarnessError:
            broken.add("could not read what became of the owner's words")
        try:
            more["board"] = board.everywhere(self.config, now)
        except ValueError, OSError, sqlite3.Error, HarnessError:
            broken.add("could not read what the board shows (see `harness desk board`)")
        try:
            more["tickets"] = ticket_of.everywhere(
                self.config, seen.threads, projects_, now
            )
        except (*neighbours.broken(), TypeError, LookupError):
            broken.add("could not read which tickets the threads work on")
        if more.get("tickets") and "rests" not in more["tickets"]:
            broken.add("could not read who has stopped which threads")
        with suppress(OSError):
            more["called"] = {one.name: one.stat().st_mtime // 86_400 * 86_400 for one in (state / "called").iterdir()}  # fmt: skip
        try:
            more["left"] = pulls.left(state)
        except ValueError, OSError:
            # Somebody has decided it, so nobody writes over it and it is named.
            broken.add("could not read which pull requests are to be left alone")
        with neighbours.writing(state) as db:
            cannot_ = [(why, short.get(git, {}).get("id", "")) for why, git in blind]
            cannot_ += [(why, "") for why in sorted(broken)]
            # No repository is called that, so it stands in no way of the question who works where (`neighbours_place._is_apart`).
            cannot_ += [(why, "older") for why in errors]
            news = _say_all(db, work, repos, short, heard, cannot_, more, out)
            here = {"id": seen.machine}
            keep(
                db, now, here=here, heard=heard, repos=short, failed=self.failed, due=[]
            )
            if offer is not kept.get("offer", (0.0, {}))[1]:
                keep(db, now, offer=offer)
            if linked is not kept.get("linked", (0.0, {}))[1]:
                keep(db, now, linked=linked)
            db.executemany("DELETE FROM kept WHERE name = ?", stale)
            # Who runs and who rests is said in a line as well, and need not be of this second.
            if news or not 0 <= now - kept.get("counts", (0.0, 0))[0] < ALL_S:
                self.memory.git = compare(db, state, seen.machine, now)
        return news

    def blind(self, folders: Mapping[str, Row]) -> list[tuple[str, str]]:
        """A line for each that could not be read, and the repository it is about. What is no more is forgotten."""
        found: set[tuple[str, str]] = set()
        about: dict[str, set[str]] = {}
        for at, folder in folders.items():
            about[f"{at}/"] = {git for _, git in folder["checkouts"]}
            for one, git in folder["checkouts"]:
                about[one] = about[git] = {git}
                if one in folder.get("many", {}):
                    said = f"many files changed at once in {Path(one).name}, which soon count"
                    found.add((said, git))
        self.failed = {what: one for what, one in self.failed.items() if what in about}
        for what, (code, *_) in self.failed.items():
            for git in about[what] or {""}:
                main = Path(git).parent.name if git else Path(what).name
                name = main if what == git else Path(what).name
                of = f" of {main}" if name != main else ""
                found.add((f"could not read {name}{of} ({code})", git))
        return sorted(found)

    def offer(self, kept: Mapping[str, tuple[float, Any]]) -> Row:
        """What this machine has for new work. It is read once in a minute."""
        from harness_core import radar

        at, last = kept.get("offer", (0.0, {"said": {}, "ids": {}}))
        if last["said"] and 0 <= self.now - at < ALL_S:
            return last
        try:
            projects, links = threads.for_work()
            # In a project that somebody has switched off nothing is read.
            off = [
                folder
                for _, folder in projects
                if _quiet(self.config, radar.canonical_workspace(Path(folder)))
            ]
            wanted = [one for one in projects if one[1] not in off]
            with self.step():
                said, ids, unread = neighbours_place.offer(
                    self.config, wanted, links, last["ids"], self.failed
                )
        except ERRORS:
            # Then this machine is named as one that says nothing of its room. The list does not wait for it.
            return {**last, "said": {}}
        return {"said": said, "ids": ids, "off": off, "unread": unread}

    def linked(
        self, kept: Mapping[str, tuple[float, Any]], urls: Collection[str]
    ) -> Row:
        """Which threads here have linked the pull requests that somebody has forgotten. It is read once in a minute."""
        at, last = kept.get("linked", (0.0, {}))
        fresh = 0 <= self.now - at < ALL_S and last.get("urls") == sorted(urls)
        if fresh or not urls and not last:
            return last
        ways, over = threads.linked(urls)
        return {"to": ways, "over": over, "urls": sorted(urls)}

    def troubled(self, seen: threads.Look) -> bool:
        """T3 is here and cannot be read. The threads stay as they were known last, and everybody is told why."""
        empty: Row = {
            "threads": {},
            "moved": {},
            "heard": {},
            "lines": {},
            "unread": [],
            "whose": [],
        }
        out: list[Row] | None = None
        with suppress(OSError, sqlite3.Error, HarnessError):
            out = handed.everywhere(self.config.state, self.now)
        # A new version can come meanwhile. Whoever still said the old one would count as one that stays behind.
        more: Row = {}
        with suppress(*ERRORS):
            from harness_core import versions

            with neighbours.opened(self.config.state) as db:
                known = own(db, seen.machine).get(THREADS, (0, empty))[1] if db else {}
            more["versions"] = versions.look(self.config, known.get("versions", {}), self.now)  # fmt: skip
        with neighbours.writing(self.config.state) as db:
            _this_machine(db, seen.machine, self.now)
            number, last = own(db, seen.machine).get(THREADS, (0, empty))
            if "threads" not in last:
                # What was known here cannot be read either. The others still know it.
                return False
            # A full disk is one reason why T3 cannot be read. Then no session begins there that would hear of it.
            full = disk_said.alarm(self.config, self.now, alone=True)
            said = {THREADS: {**last, **more, "trouble": seen.trouble, "full": full}}
            if out is not None:
                # A command says its end without T3.
                said[HANDED] = own(db, seen.machine).get(HANDED, (0, {}))[1] | {"jobs": out}  # fmt: skip
            news = bool(say(db, seen.machine, said, self.now, 0 if number else 1))
            keep(db, self.now, here={"id": seen.machine})
            if news:
                keep(db, self.now, news=self.now)
                state = self.config.state
                self.memory.git = compare(db, state, seen.machine, self.now)
        return news

    def folders(
        self,
        who: Mapping[str, _Folder],
        kept: Mapping[str, tuple[float, Any]],
        folders: dict[str, Row],
        settings: dict[str, Row],
        languages: str,
    ) -> None:
        """Read the folders that something may have changed in, and their settings. The repositories in which it may have
        are due. What was read is kept a few at a time, so that a first look that is cut off goes on from there."""
        from harness_core import radar

        for at in who:
            settings[at] = kept.get(f"settings:{at}", (0.0, {}))[1]
            folders[at] = kept.get(f"folder:{at}", (0.0, {}))[1]
        named = [Path(folder) for folder in self.asked]
        of: dict[Path, bool] = {}
        was: dict[str, Row] = {}
        broken: dict[str, list[str]] = {}
        for at in who:
            for checkout, git in folders[at].get("checkouts", ()):
                if rule := settings[at].get("of", {}).get(checkout):
                    was[git] = rule
                    if rule.get("broken"):
                        broken[git] = [checkout, git]
        # Whoever was writing the file is soon done.
        _rules(broken.values(), self.rules, was)

        def quiet(at: str) -> bool:
            """All folders of one project have the same settings."""
            ws = radar.canonical_workspace(Path(at))
            if ws not in of:
                of[ws] = _quiet(self.config, ws)
            return of[ws]

        with ThreadPoolExecutor(4) as pool:
            for some in batched(sorted(self.wanted(who, kept)), 16):
                new: dict[str, object] = {}
                old = {
                    at
                    for at in some
                    if not 0
                    <= self.now - kept.get(f"settings:{at}", (0.0, 0))[0]
                    < RARELY_S
                }
                off = {
                    at
                    for at in some
                    if (quiet(at) if at in old else settings[at]["quiet"])
                }

                def one_of_them(at: str, off: Collection[str] = off) -> Row:
                    if at in off:
                        # Nothing in it is read any more, so nothing in it can fail.
                        self.failed.pop(f"{at}/", None)
                        return {"checkouts": [], "links": [], "loose": {}, "read": []}
                    return self.read(languages, at, named, folders[at])

                with self.step():
                    fresh = [*pool.map(one_of_them, some)]
                for at, one in zip(some, fresh, strict=True):
                    last = folders[at]
                    self.due.update(one["read"])
                    # What is no longer read here may still be read elsewhere, and there it is to lose what was here.
                    gone = [
                        x
                        for x in last.get("checkouts", ())
                        if x not in one["checkouts"]
                    ]
                    self.due.update(git for _, git in gone)
                    for link in {*last.get("links", ())} - {*one["links"]}:
                        there = kept.get(f"folder:{link}", (0.0, {}))[1]
                        self.due.update(git for _, git in there.get("checkouts", ()))
                    self.loose |= last.get("loose", {})
                    folders[at] = {k: said for k, said in one.items() if k != "read"}
                    new[f"folder:{at}"] = folders[at]
                    inside = {checkout for checkout, _ in one["checkouts"]}
                    if at in old or inside - settings[at]["of"].keys():
                        found = _rules(one["checkouts"], self.rules, was)
                        if found != settings[at].get("of"):
                            self.due.update(git for _, git in one["checkouts"])
                        settings[at] = {"quiet": at in off, "of": found}
                        new[f"settings:{at}"] = settings[at]
                self.keep({**new, "due": sorted(self.due), "failed": self.failed})

    def one_rule(self, folders: Mapping[str, Row], settings: dict[str, Row]) -> None:
        """What was read now of a repository holds in all its folders, also in those whose turn comes later."""
        new: dict[str, object] = {}
        for at, folder in folders.items():
            last = settings[at]["of"]
            of = {c: self.rules.get(git, last[c]) for c, git in folder["checkouts"]}
            if of != last:
                self.due.update(git for _, git in folder["checkouts"])
                new[f"settings:{at}"] = settings[at] = {**settings[at], "of": of}
        if new:
            self.keep({**new, "due": sorted(self.due)})

    def wanted(
        self, who: Mapping[str, _Folder], kept: Mapping[str, tuple[float, Any]]
    ) -> set[str]:
        """The folders that were named and those that nobody has read yet. With them go a few that were not looked at for
        long: not every program that agents work with says after a command that it has changed something."""
        found = {
            at
            for folder in self.asked
            for at in (folder, *map(str, Path(folder).parents))
            if at in who
        }
        found |= {at for at in who if f"folder:{at}" not in kept}
        for at in who.keys() - found:
            inside = kept[f"folder:{at}"][1]["checkouts"]
            many = kept[f"folder:{at}"][1].get("many", {}).values()
            if any(map(self.again, (f"{at}/", *(one for one, _ in inside)))) or any(
                map(self.stayed, many)
            ):
                found.add(at)
        late = {
            at: abs(self.now - kept[f"folder:{at}"][0])
            / (ALL_S if who[at].active else RARELY_S)
            for at in who.keys() - found
        }
        waits = sorted((at for at in late if late[at] >= 1), key=lambda at: -late[at])
        return found | {*waits[:ALSO]}

    def read(self, languages: str, at: str, named: Sequence[Path], before: Row) -> Row:
        """What a folder holds, and what is in no commit there. If something inside was named, only that repository is
        read again, and one that has failed. `read` has the ones that were."""

        last = before.get("links", []), before.get("checkouts", [])

        def holds() -> tuple[list[str], list[list[str]]]:
            known: dict[str, str] = dict(last[1])
            inside: list[list[str]] = []
            for one, git in own_changes.checkouts(Path(at)):
                where = os.path.realpath(one)
                # Of one that is broken, perhaps only for a moment, the last goes on.
                was = str(git) if git.is_dir() else known.get(where, str(git))
                inside.append([where, was])
            return own_changes.linked(Path(at)), inside

        inside = [one for one in named if one.is_relative_to(at)]
        links, checkouts = self.tries(f"{at}/", holds, last)
        loose: Row = {}
        many: dict[str, float] = {}
        read: list[str] = []
        for checkout, git in checkouts:
            meant = any(
                one.is_relative_to(checkout) or Path(checkout).is_relative_to(one)
                for one in inside
            )
            said: Row = before.get("loose", {}).get(checkout, {})
            known = before and [checkout, git] in before["checkouts"]
            since = before.get("many", {}).get(checkout)
            stayed = since is not None and self.stayed(since)
            if not known or not inside or meant or stayed or self.again(checkout):
                read.append(git)
                diffs = self.memory.diffs
                ask = partial(_loose, Path(checkout), languages, Path(git), diffs, said)
                new = self.tries(checkout, ask, said)
                if known and not stayed and len(new.keys() - said.keys()) > AT_ONCE:
                    # Of now, because this look may have begun long ago.
                    late = self.now + time.monotonic() - self.began
                    many[checkout] = late if since is None else since
                else:
                    said = new
            elif since is not None:
                many[checkout] = since
            loose |= {checkout: said} if said else {}
        return {
            **{"checkouts": checkouts, "links": links, "loose": loose},
            **{"many": many, "read": read},
        }


def _loose(
    checkout: Path, languages: str, store: Path, known: own_changes.Diffs, last: Row
) -> Row:
    """What is in no commit in one checkout. What has the same content as before keeps its time."""
    return {
        path: own_changes.dated(when, places, last.get(path, {}))
        for path, (when, places) in own_changes.loose(
            checkout, languages, store, known
        ).items()
    }


def _this_machine(db: Any, here: str, now: float) -> None:
    """The first look can take long. What was changed until its end was there before the list."""
    woke(db, {here: now}, now)
    db.execute(
        "INSERT INTO machines VALUES(?1, ?2, ?3, ?4) ON CONFLICT(id) DO UPDATE SET name = ?2, heard = ?4",
        (here, my_name(db), max(now, time.time()), now),
    )


def _older(state: Path, here: str, now: float) -> list[str]:
    """What can't be read of one takes nothing from the other."""
    try:
        world = desk.world(state, here)
    except (*neighbours.broken(), TypeError, LookupError):
        return ["could not read the desk for known faults"]
    trouble: list[str] = []
    for name, what in (
        ("older", "take in what readers have found"),
        ("ticket_stays", "bring what has happened to the tickets"),
        ("live", "bring out what is finished"),
        ("project_views", "send what people see of the projects"),
    ):
        try:
            import_module(f"harness_core.{name}").look(state, world, now)
        except (
            *neighbours.broken(),
            TypeError,
            LookupError,
            ImportError,
            AttributeError,
            ArithmeticError,
        ) as exc:
            trouble.append(f"could not {what} ({type(exc).__name__})")
    return trouble


def _say_all(
    db: Any,
    work: _Work,
    repos: Mapping[str, Row],
    short: Mapping[str, Row],
    heard: Row,
    unread: Sequence[tuple[str, str]],
    more: Row,
    out: Row,
) -> bool:
    """Put what was read into parts. True if one has changed that others should know soon."""
    here, now = work.seen.machine, work.now
    _this_machine(db, here, now)
    names = {git: f"{REPOSITORY}{digest(git)}" for git in short}
    before = own(db, here)
    if "older" not in more and (last := before.get(THREADS, (0, {}))[1].get("older")):
        more = {**more, "older": last}
    tickets_: Row = more.get("tickets", {})
    if tickets_ and "rests" not in tickets_:
        # Or each ticket would say for a minute that nobody has stopped anything, and then the other thing again.
        known = before.get(THREADS, (0, {}))[1].get("tickets", {}).get("rests", {})
        tickets_ = more["tickets"] = {**tickets_, "rests": known}
    new: dict[str, Row] = {}
    with suppress(*neighbours.broken(), TypeError, LookupError):
        of = before.get(READ, (0, {}))[1].get("of", "")
        new |= who_read.everywhere(work.config.state, of, now)
    for git, repo in repos.items():
        last = before.get(names[git], (0, {}))[1]
        new[names[git]] = work.part(git, repo, last.get("people", {}))
    # A part that is no more is said to be empty, so that nobody keeps the last one.
    new |= {
        name: {}
        for name in before.keys()
        - {*names.values(), THREADS, READ, READ_BEFORE, HANDED, NUMBERS, TEXTS, PACKETS}
    }
    with suppress(HarnessError, OSError, ValueError):
        counted, last = days.own(work.config.state), before.get(NUMBERS, (0, {}))[1]
        # New once a night, and once an hour if somebody has begun (`numbers.began`). Every other look leaves it at that.
        if counted.get("until") and {**counted, "made": 0} != {**last, "made": 0}:
            new[NUMBERS] = counted
    decided = False
    with suppress(HarnessError, OSError, ValueError, LookupError, TypeError):
        others = [one.said for one in neighbours_list.parts(db, TEXTS) if one.machine != here]  # fmt: skip
        last = before.get(TEXTS, (0, {}))[1]
        if said_ := improve.exchange(work.config.state, last, others, now):
            new[TEXTS] = said_
            # A text that is missed has to be back everywhere at once. What was only counted goes along some time.
            decided = said_["decided"] != last.get("decided")
    # In a form that nobody takes it stays here alone, and `harness compact packets` says so. All the rest goes out.
    with suppress(HarnessError, OSError, ValueError, sqlite3.Error):
        # As it stands in the list, or a name with a quote in it would be news each minute.
        pieces = plain(PACKETS, packet.own(work.config.state, now))
        if {**pieces, "made": 0} != {**before.get(PACKETS, (0, {}))[1], "made": 0}:
            new[PACKETS] = pieces
    # What could not be read stays as it was known last.
    new[HANDED] = before.get(HANDED, (0, {}))[1] | out
    ids = {git: repo["id"] for git, repo in short.items()}
    tickets: Row = tickets_.get("threads", {})

    def about(t: threads.Thread) -> Row:
        at = t.folder or t.root
        there = (at, *work.folders.get(at, {}).get("links", ()))
        in_ = [
            git
            for folder in there
            for _, git in work.folders.get(folder, {}).get("checkouts", ())
        ]
        same = "title project branch parent finished state last began".split()
        return {
            **{key: getattr(t, key) for key in same},
            **({"no_start": True} if not t.began else {}),
            "ticket": tickets.get(t.id, {}).get("ticket") or t.ticket,
            **{"folder": at, "own": bool(t.folder)},
            "repos": sorted({ids[git] for git in in_ if git in ids}),
        }

    rows = {t.id: about(t) for t in work.seen.threads}
    said = {
        "threads": rows,
        "moved": {old: join(to) for old, (to, _) in work.seen.moved.items()},
        "heard": heard,
        "lines": {
            repo["id"]: repo["lines"] for repo in short.values() if repo["lines"]
        },
        "unread": [why for why, _ in unread],
        "whose": [id_ for _, id_ in unread],
        "trouble": "",
        **more,
    }
    changed = say(db, here, {**new, THREADS: said}, now)
    # Who runs or rests changes all the time. It goes along with the next exchange, and is no reason for one. That somebody
    # waits for a person is rare, and as long as it stands nobody gets their address.
    calm = {
        id_: {
            k: v
            for k, v in row.items()
            if k not in ("state", "last", "began", "no_start")
        }
        | {"waits": row["state"] == threads.WAITS}
        for id_, row in rows.items()
    }
    # That a disk is too full is news. How many GB are left is not. The same goes for what somebody has read.
    full = bool(said.get("full"))
    quiet: Row = {**new[HANDED], "read": [], "made": 0}
    # That a step is ticked goes along with the next exchange as well.
    named = {id_: one["ticket"] for id_, one in tickets.items()}, tickets_.get("rests")
    from harness_core import listener_cost

    room = more.get("offer", {})
    readings = (
        room.get("read", {}),
        room.get("t3_at", 0) // listener_cost.T3_PUBLISH_S,
        room.get("t3_main", 0) > listener_cost.T3_BUSY,
    )
    mark = digest({**said, "threads": calm, "offer": readings, "called": {}, "full": full, "tickets": named, HANDED: quiet})  # fmt: skip
    news = decided or bool(changed - {THREADS, HANDED, NUMBERS, TEXTS, PACKETS})
    previous = migration_view.kept(db, "mark", "last_agent")
    news = news or mark != previous.get("mark")
    last = previous.get("last_agent", 0.0)
    last_agent = max(
        (row["last"] for row in rows.values() if row["last"] <= now), default=0.0
    )
    if last_agent < last <= now:
        last_agent = last
    keep_all(
        db,
        now,
        {
            "ids": ids,
            "mark": mark,
            "last_agent": last_agent,
            **({"news": now} if news else {}),
        },
    )
    return news


def reader() -> None:
    """Look whenever a hook has noted something, and tell the other machines. One at a time on each machine.

    To begin takes much longer than to look. So it stays for the next edits, and ends when there have been none for a
    minute. It never stays for long, or a new harness would not come to anything."""
    quietly(LIMIT_S)
    config = paths.resolve()
    state, lock = config.state, files_beside(config.state) / "look.lock"
    if second(state):
        with suppress(*neighbours.broken()), neighbours.writing(state) as db:
            cannot(db, "this machine", "its own state folder speaks for it. This one is another, and tells nobody anything")  # fmt: skip
        neighbours.leaves(state)
        return
    # A move whose thread has gone can wait for a machine that was away, and nobody runs a command for that.
    moves, more = move_rest.Rest(config), False
    readers = fresh_readers.Beside(config)
    try:
        # Somebody from another machine may just be looking. That is over soon.
        with files.exclusive_lock(lock, timeout_s=ANSWER_S):
            more = _reads(config, moves, readers)
    except HarnessError as exc:
        if exc.code != "state_lock_busy":
            with suppress(*neighbours.broken()), neighbours.writing(state) as db:
                cannot(db, "this machine", exc.code)
    if more and neighbours.starts(state, time.time()):
        neighbours.begin()
    # A step of a move that is under way holds up nobody: the next look goes on beside it, and leaves that move alone.
    signal.alarm(move_rest.LONGEST_S)
    readers.ends()
    moves.ends()


def _spent() -> float:
    """What this thread and all that it has started have taken of a processor."""
    used = resource.getrusage(resource.RUSAGE_CHILDREN)
    return time.thread_time() + used.ru_utime + used.ru_stime


def _reads(config: paths.HarnessPaths, moves: move_rest.Rest, readers: fresh_readers.Beside) -> bool:  # fmt: skip
    """What `reader` does while it is the only one. True if something is left that nobody has looked at yet, or that
    nobody else knows."""
    state = config.state
    _whole(state)
    with neighbours.writing(state) as db:
        if migration_view.kept(db, "door").get("door") != DOOR:
            # After an update the others may have what an older version has dropped here, so each is met soon.
            now = time.time()
            keep_all(db, now, {"door": DOOR, "news": now})
    teller, memory, asker = Teller(config), Memory(), pulls_ask.Asker(config)
    # As long as one connection is open, nobody else's is the last one, which would have to clean up each time.
    stays = files.open_sqlite(neighbours.store(state))
    try:
        stays.execute("SELECT count(*) FROM kept").fetchone()
        began = last = time.monotonic()
        ready = next_ = rests = used = compared = 0.0
        while True:
            signal.alarm(LIMIT_S)
            neighbours.alive(state)
            now = time.monotonic()
            old = exchanged()
            if neighbours.handed_over(state):
                teller.new.set()
            if teller.new.is_set() and now >= next_:
                teller.new.clear()
                before = time.thread_time()
                memory.git = compare_here(state)
                # Another machine may have brought that somebody has stopped.
                stopped.tells(state, time.time())
                handed.at_look(state)
                cost = time.thread_time() - before
                compared += cost
                next_ = time.monotonic() + ALONE * cost
            if memory.git.asks and now >= rests:
                # Git has a rest of its own, so that no look waits for it, and nobody on another machine.
                before = _spent()
                memory.git = neighbours_clash.settle(state, memory.git, time.time())
                cost = _spent() - before
                compared += cost
                rests = time.monotonic() + min(LINES * cost, ALL_S)
            if now >= ready and not old:
                if asked := neighbours.asked(state):
                    look(config, asked=asked, memory=memory)
                    write_log.look(state)
                    stopped.tells(state, time.time())
                    handed.at_look(state)
                    last = time.monotonic()
                if asked or not teller.due():
                    teller.go()
                    # What the meetings took since the last time counts as well.
                    spent = cpu() - compared
                    cost, first = spent - used, not used
                    # The first look has much to read that the next ones know, and there is one for each process.
                    pause, used = min(PAUSE * cost, SOON_S if first else ALL_S), spent
                    ready = time.monotonic() + pause
                    with neighbours.writing(state) as db:
                        keep(db, time.time(), cost=round(cost, 3))
            if not old:
                asker.goes()
                moves.goes()
                readers.goes()
            # A step of a move that is under way holds up nobody: it ends outside of this one's lock.
            over = (old or now - began > LIFE_S) and not asker.busy()
            idle = now - last > STAYS_S and now >= ready and not asker.busy()
            if over or (idle and not moves.open() and not readers.open() and teller.due() == float("inf")):  # fmt: skip
                if old:
                    # What this one has seen it could only say in the old way. So whoever comes next looks once more.
                    neighbours.notes(state, str(Path.home()))
                neighbours.leaves(state)
                # Whoever noted something in this moment took this one for alive.
                waits = neighbours.noted(state) or neighbours.handed_over(state)
                if over or not waits:
                    break
                teller.new.set()
            time.sleep(LOOKS_S)
    except BaseException:
        # Or nobody would begin again until the mark is old.
        neighbours.leaves(state)
        raise
    finally:
        # What follows can take a minute, and no other move is begun meanwhile.
        moves.over = True
        asker.ends()
        teller.ends()
        stays.close()
    if teller.new.is_set():
        memory.git = compare_here(state)
    left = bool(neighbours_clash.settle(state, memory.git, time.time()).asks)
    if left:
        # Whoever begins next knows nothing of it.
        neighbours.leaves_over(state)
    more = bool(neighbours.noted(state)) or moves.open() or readers.open()
    return left or more or teller.due() < float("inf")
