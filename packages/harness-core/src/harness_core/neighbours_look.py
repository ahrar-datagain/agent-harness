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
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from functools import lru_cache, partial
from importlib import import_module
from itertools import batched
from pathlib import Path
from typing import Any, Final, cast

from harness_core import (
    board,
    claim_scope,
    desk,
    disk_said,
    files,
    fresh_readers,
    handed,
    improve,
    migration_view,
    move_rest,
    neighbours,
    neighbours_clash,
    neighbours_identity,
    neighbours_list,
    neighbours_place,
    older,
    own_changes,
    parity,
    paths,
    pulls,
    pulls_ask,
    readings,
    stopped,
    t3_list,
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
AT_ONCE: Final = 30
ALSO: Final = 1
STAYS_S: Final = 60
SOON_S: Final = 5
LOOKS_S: Final = 0.2
STEP_S: Final = 30
ACTIVE: Final = ("running", "waiting", "starting", "preparing", "queued")


@dataclass
class _Folder:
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

    for t in sorted(seen.threads, key=lambda t: bool(t.parent)):
        who = seen.machine, t.id
        add(t.folder or t.root, bool(t.folder), who, t.state in ACTIVE)
    for to, folder in seen.moved.values():
        if folder not in found:
            add(folder, True, to, False)
    return found


def _shared(who: Mapping[str, _Folder], folders: Mapping[str, Row]) -> dict[str, _Folder]:
    found: dict[str, _Folder] = {}
    for at, folder in who.items():
        for link in folders[at].get("links", ()):
            one = who.get(link) or found.setdefault(link, _Folder(link, False))
            if not one.own:
                one.people += folder.people
                one.active |= folder.active
    return found


def _claimed(config: paths.HarnessPaths, folder: _Folder, here: str) -> dict[str, list[Address]]:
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
    from harness_core import radar

    with suppress(*ERRORS, sqlite3.Error), radar.open_db(config, ws) as db:
        return not radar.effective_settings(db)["enabled"]
    return False


def _rules(inside: Iterable[Sequence[str]], known: dict[str, Row], was: Mapping[str, Row]) -> dict[str, Row]:
    from harness_core import migration_map, workspace_policy

    found: dict[str, Row] = {}
    for checkout, git in inside:
        if git not in known:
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
    named = [one.partition("#") for one in ignore]
    return frozenset(part for at, _, part in named if part and fnmatchcase(path, at))


@dataclass
class Memory:
    git: Asked = Asked()
    pending: Row = field(default_factory=dict[str, Any])
    logs: dict[Path, tuple[object, own_changes.Log]] = field(default_factory=dict[Path, tuple[object, own_changes.Log]])
    old: dict[str, dict[str, own_changes.Commit | None]] = field(default_factory=dict[str, dict[str, own_changes.Commit | None]])
    copies: dict[str, tuple[list[str], set[str]]] = field(default_factory=dict[str, tuple[list[str], set[str]]])
    diffs: own_changes.Diffs = field(default_factory=dict[Path, Any])
    open: dict[str, tuple[list[str], set[str], dict[str, own_changes.Commit]]] = field(default_factory=dict[str, tuple[list[str], set[str], Any]])
    clock: float = field(default_factory=lambda: time.time() - time.monotonic())

    def forgets(self) -> None:
        clock = time.time() - time.monotonic()
        if abs(clock - self.clock) > 1:
            self.clock = clock
            self.logs.clear()
            self.diffs.clear()

    def commits(self, main: Path, heads: Iterable[str], tips: list[str]) -> dict[str, own_changes.Commit]:
        wanted, key = {*heads} - {""}, str(main)
        last, before, known = self.open.pop(key, (tips, set[str](), {}))
        found: dict[str, own_changes.Commit] | None = None
        if before and last == tips:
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
    git: Path
    theirs: Collection[str]
    lines: Sequence[str]
    told: Mapping[str, Collection[str]]
    open: Mapping[str, Collection[str]]
    loose: Mapping[str, Row]
    start: claim_scope.Bound
    refreshed: dict[str, Row] | None = None
    packed: Mapping[str, str] = field(default_factory=dict[str, str])

    def proof(self, repo: Row, at: str) -> Row:
        return repo.get("proof", {}) if at == str(self.git.parent) else repo.get("members", {}).get(at, {})

    def unchanged(self, repo: Row) -> bool:
        return (not repo or _current(self.git, repo)) and self.start == claim_scope.at_entry(self.start)

    def collect(self, memory: Memory, kept: Row, now: float, languages: str, loose: Mapping[str, Row]) -> Row:
        found = _repository(memory, self, kept, now, languages)
        if self.unchanged(found):
            return found
        return self.refresh(memory, kept, now, languages, loose, found)

    def refresh(self, memory: Memory, kept: Row, now: float, languages: str, loose: Mapping[str, Row], observed: Row) -> Row:
        changed = HarnessError("neighbour_repository_changed")
        if self.refreshed is not None or self.start.keys() != {*self.theirs, str(self.git.parent)}:
            raise changed
        latest = claim_scope.at_entry(self.start)
        if self.start == latest or any(was[:-2] != latest.get(at, ())[:-2] or was[2:3] != (str(self.git),) for at, was in self.start.items()):
            raise changed
        repo = _repository(memory, self, kept, now, languages)
        if not repo or not repo["proof"]["store"]:
            raise changed
        if observed and (observed["id"] != repo["id"] or observed["proof"]["store"] != repo["proof"]["store"]):
            raise changed
        moved: set[str] = set()
        for at, entry in self.start.items():
            proof = self.proof(repo, at)
            if proof.get("root") != repo["id"] or proof.get("store") != repo["proof"]["store"]:
                raise changed
            prior, tip = entry[-1], proof["tip"]
            if prior.startswith("refs/heads/"):
                old = self.proof(observed, at)
                if old and old["head"] not in (prior, proof["head"]):
                    raise changed
                prior = old["tip"] if old.get("head") == prior else self.packed.get(at, "")
            if prior != tip:
                if not repository.OID.fullmatch(prior) or not repository.OID.fullmatch(tip):
                    raise changed
                history = own_changes.ask(self.git, "rev-list", "--first-parent", "--max-count=4096", tip)
                if prior not in history.splitlines():
                    raise changed
                moved.add(at)
        if not moved:
            raise changed
        fresh = {at: _loose(Path(at), languages, self.git, memory.diffs, loose.get(at, {})) for at in moved.intersection(self.theirs)}
        if not replace(self, start=latest).unchanged(repo):
            raise changed
        self.start, self.refreshed = latest, fresh
        return repo


def _current(git: Path, repo: Row) -> bool:
    if not neighbours_identity.current(git, repo.get("proof", {}), repo.get("id", "")):
        return False
    return all(neighbours_identity.current(git, proof, proof.get("root", ""), Path(at)) for at, proof in repo.get("members", {}).items())


def _repository(memory: Memory, asked: _Asked, kept: Row, now: float, languages: str) -> Row:
    main = asked.git.parent if asked.git.name == ".git" else asked.git
    before = kept.get("proof", {})
    proof = neighbours_identity.observe(asked.git, before, memory.pending)
    if not proof:
        return {}
    id_ = proof["root"]
    if id_ != kept.get("id") or not proof["store"] or not before or proof["store"] != before.get("store"):
        kept = {}
        memory.open.pop(str(main), None)
        memory.old.pop(str(main), None)
        memory.copies.pop(str(main), None)
    members: Row = {}
    allowed = {str(main)}
    for at in set(asked.theirs) - allowed:
        previous = kept.get("members", {}).get(at, proof)
        with suppress(*ERRORS):
            member = neighbours_identity.observe(asked.git, previous, memory.pending, Path(at))
            if member:
                members[at] = member
                if member["root"] == id_:
                    allowed.add(at)
    result = _changes(memory, replace(asked, theirs=allowed.intersection(asked.theirs)), kept, main, id_, now, languages)
    return {**result, "proof": proof, "members": members}


def _changes(memory: Memory, asked: _Asked, kept: Row, main: Path, id_: str, now: float, languages: str) -> Row:
    names = dict.fromkeys((*asked.lines, "origin/main", "origin/master", "origin/qa"))
    tips, here_ = own_changes.published(main, [f"refs/remotes/{n}" for n in names], asked.told.get(id_, ()))
    checkouts = [
        own_changes.Checkout(
            os.path.realpath(tree["worktree"]),
            tree.get("HEAD", "").strip("0") and tree["HEAD"],
            tree.get("branch", ""),
        )
        for tree in parity.worktrees(main)
        if "prunable" not in tree
    ]
    lost = {one.branch: parity.stood(main, one.branch) for one in checkouts if not one.head and parity.stands_on_damaged(Path(one.folder))}
    there = own_changes.here(main, {*lost.values()} - {""})
    checkouts = [one._replace(head=lost[one.branch]) if lost.get(one.branch) in there else one for one in checkouts]
    open_ = [checkout for checkout in checkouts if checkout.folder in asked.theirs]
    said = {*asked.open.get(id_, ())}
    done = memory.published(main, tips, now)
    mark = digest([own_changes.READER, id_, tips, open_])
    if mark == kept.get("mark"):
        return {**kept, "published": sorted(done & said)}
    found = memory.commits(main, [c.head for c in open_], tips)
    logs: dict[str, own_changes.Log] = {}
    beside = parity.store(main) / "logs"
    for ref in {**parity.ref_inventory(main)[0], **lost}:
        if ref.startswith("refs/heads/"):
            logs[ref] = memory.log(beside / ref)
    for checkout in checkouts:
        with suppress(OSError, ValueError, HarnessError):
            branch = logs.pop(checkout.branch, own_changes.Log({}, {}))
            folder = memory.log(parity.ref_log(Path(checkout.folder), "HEAD"))
            logs[checkout.folder] = own_changes.together(branch, folder)
    old = memory.left(main, {oid for log in logs.values() for oid in log.made} - found.keys())
    of_each = own_changes.own(found, done, open_, logs, old)
    before: Row = kept.get("own", {})
    known: dict[str, own_changes.Places] = {
        oid: {path: {name: mark for name, (_, mark) in at.items()} for path, at in changed.items()}
        for one in before.values()
        for _, oid, changed in one.values()
    }
    lacks = {mine.oid for one in of_each for mine in one.values()} - known.keys()
    known |= own_changes.facts(main, lacks, languages)
    own_: Row = {}
    for checkout, one in zip(open_, of_each, strict=True):
        last: Row = before.get(checkout.folder, {})
        loose = asked.loose.get(checkout.folder, {}) if kept else {}
        if not checkout.head and checkout.branch in lost:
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


def _dated(mine: own_changes.Mine, at: own_changes.Places, last: Any, loose: Row) -> Row:
    was: Row = last[2] if last else {}
    when = mine.since if last else mine.first
    return {path: own_changes.dated(when, marks, {**loose.get(path, {}), **was.get(path, {})}) for path, marks in at.items()}


@dataclass
class _Work:
    config: paths.HarnessPaths
    now: float
    seen: threads.Look
    who: dict[str, _Folder]
    folders: dict[str, Row]
    settings: dict[str, Row]
    previous: Mapping[str, Row]
    claims: dict[str, dict[str, list[Address]]] = field(default_factory=dict[str, dict[str, list[Address]]])

    def repositories(self, at: str, short: Mapping[str, Row]) -> list[str]:
        there = (at, *self.folders.get(at, {}).get("links", ()))
        return sorted({short[git]["id"] for folder in there for _, git in self.folders.get(folder, {}).get("checkouts", ()) if git in short})

    def counts(self, at: str, checkout: str, path: str, places: Row) -> Row:
        lists = _lists(path, tuple(self.settings[at]["of"][checkout]["ignore"]))
        return {name: its for name, its in places.items() if name not in lists}

    def people(self, at: str, checkout: str, path: str) -> list[Address]:
        if not _counts(path, tuple(self.settings[at]["of"][checkout]["ignore"])):
            return []
        folder = self.who[at]
        if folder.own and len(folder.people) == 1:
            return folder.people
        if at not in self.claims:
            self.claims[at] = _claimed(self.config, folder, self.seen.machine)
        return self.claims[at].get(f"{checkout}/{path}") or (folder.people[:1] if folder.own else [])

    def part(self, git: str, repo: Row, before: Row) -> Row:
        found: Row = {}

        def of(person: Address) -> Row:
            return found.setdefault(join(person), {"keys": {}, "loose": {}, "ranges": []})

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
                            people = people or [one for one in folder.people if was(one, key, path)]
                        for person in people:
                            ranges(person, key, path, places)
                            said = of(person)["keys"].setdefault(key, [when, {}])
                            said[1][path] = {name: at_ for name, (at_, _) in places.items()}
                loose = self.folders[at]["loose"].get(checkout, {})
                for path, all_ in loose.items():
                    if not (places := self.counts(at, checkout, path, all_)):
                        continue
                    for person in self.people(at, checkout, path):
                        ranges(person, "", path, places)
                        times = {name: when for name, (when, _) in places.items()}
                        of(person)["loose"][path] = times
        done = set(repo["published"])
        for old, (to, _) in self.seen.moved.items():
            last = before.get(join(to)) or before.get(join((self.seen.machine, old)))
            if last and join(to) not in found:
                keys = {key: said for key, said in last["keys"].items() if key not in done}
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
    if isinstance(exc, sqlite3.OperationalError):
        raise exc
    for end in ("", "-wal", "-shm"):
        Path(f"{neighbours.store(state)}{end}").unlink(missing_ok=True)


def _whole(state: Path) -> None:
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
    entered: claim_scope.Bound = field(default_factory=dict[str, tuple[str, ...]])
    packed: dict[str, str] = field(default_factory=dict[str, str])
    due: set[str] = field(default_factory=set[str])
    rules: dict[str, Row] = field(default_factory=dict[str, Row])
    failed: dict[str, list[Any]] = field(default_factory=dict[str, list[Any]])
    ends: float = float("inf")
    began: float = field(default_factory=time.monotonic)

    @contextmanager
    def step(self) -> Generator[None]:
        self.ends = time.monotonic() + STEP_S
        with repository.within(STEP_S):
            yield

    def tries[T](self, what: str, ask: Callable[[], T], last: T) -> T:
        _, at, rest = self.failed.get(what, ("", 0.0, 0))
        if 0 <= self.now - at < rest:
            return last
        if time.monotonic() >= self.ends:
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
        _, at, rest = self.failed.get(what, ("", self.now, 1))
        return not 0 <= self.now - at < rest

    def stayed(self, since: float) -> bool:
        return not 0 <= self.now - since < ONCE_MORE_S

    def keep(self, said: Mapping[str, object]) -> None:
        with neighbours.writing(self.config.state) as db:
            keep_all(db, self.now, said)

    def run(self) -> bool:
        state, now = self.config.state, self.now
        with neighbours.writing(state) as db:
            rows = db.execute("SELECT name, at, said FROM kept WHERE name NOT GLOB 'repo:*'").fetchall()
        kept: dict[str, tuple[float, Any]] = {name: (at, json.loads(said)) for name, at, said in rows}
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
        previous: dict[str, Row] = kept.get("repos", (0.0, {}))[1]
        self.entered = claim_scope.at_entry(at for git, repo in previous.items() for at in (str(Path(git).parent), *repo.get("members", {})))
        valid = {git: repo for git, repo in previous.items() if _current(Path(git), repo)}
        self.packed.clear()
        for at, entry in self.entered.items():
            if entry[-1].startswith("refs/heads/") and (repo := valid.get(entry[2])):
                proof = repo["proof"] if entry[2] == f"{at}/.git" else repo.get("members", {}).get(at, {})
                if proof.get("head") == entry[-1]:
                    self.packed[at] = proof["tip"]
        for name, (_, saved) in list(kept.items()):
            if name.startswith("folder:") and any(
                git not in valid or not neighbours_identity.registered(Path(one), Path(git)) for one, git in saved["checkouts"]
            ):
                kept.pop(name)
                kept.pop(f"settings:{name[7:]}", None)
                for checkout, _ in saved["checkouts"]:
                    self.memory.diffs.pop(Path(checkout), None)
        settings: dict[str, Row] = {}
        folders: dict[str, Row] = {}
        self.folders(who, kept, folders, settings, languages)
        shared = _shared(who, folders)
        self.folders(shared, kept, folders, settings, languages)
        who |= shared
        self.one_rule(folders, settings)
        of_git: dict[str, set[str]] = defaultdict(set)
        lines: dict[str, dict[str, None]] = defaultdict(dict)
        loose: dict[str, Row] = {}
        for at, one in folders.items():
            loose.update(one["loose"])
            for checkout, git in one["checkouts"]:
                of_git[git].add(checkout)
                said = settings[at]["of"][checkout]["lines"]
                lines[git] |= dict.fromkeys(said)
        short = {git: repo for git, repo in valid.items() if git in of_git}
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
            saved = migration_view.kept(db, *(f"repo:{git}" for git in touched))
        repos: dict[str, Row] = {}
        requests: dict[str, _Asked] = {}
        for git, theirs in of_git.items():
            start = {at: self.entered[at] for at in (*theirs, str(Path(git).parent)) if at in self.entered}
            requests[git] = _Asked(Path(git), theirs, [*lines[git]], told, open_, self.loose, start, packed=self.packed)

        def remember(git: str, repo: Row) -> None:
            repos[git] = repo
            short[git] = {key: repo[key] for key in ("id", "lines", "proof", "members")}

        for git in sorted(touched, key=lambda git: (git in self.failed, git)):
            before = saved.get(f"repo:{git}", {})
            asked = requests[git]
            ask = partial(asked.collect, self.memory, before, now, languages, loose)
            with self.step():
                repo = self.tries(git, ask, {})
            if git in self.failed:
                self.keep({"failed": self.failed})
                if before and asked.refreshed is None and asked.unchanged(before):
                    repo = before
            if repo:
                remember(git, repo)
                if repo != before and asked.refreshed is None:
                    self.keep({f"repo:{git}": repo})
            else:
                short.pop(git, None)
        for (to, sender), when in seen.heard.items():
            pair = "\t".join((to, *sender))
            heard[pair] = max(heard.get(pair, 0.0), when)
        heard = {pair: at for pair, at in heard.items() if at > now - threads.HEARD_S}
        unresolved = set[str]()
        visible: dict[str, Row] = {}
        for at, folder in folders.items():
            allowed = list[list[str]]()
            for checkout, git in folder["checkouts"]:
                if git in short and str(Path(checkout) / ".git") != git and short[git]["members"].get(checkout, {}).get("root") != short[git]["id"]:
                    unresolved.add(f"cannot match {Path(checkout).name} to the repository of its main checkout")
                else:
                    allowed.append([checkout, git])
            visible[at] = {**folder, "checkouts": allowed}
        work = _Work(self.config, now, seen, who, visible, settings, previous)
        stale = [(name,) for name in kept for kind, _, rest in [name.partition(":")] if kind in ("folder", "settings") and rest not in who]
        stale += [(f"repo:{git}",) for git in kept.get("repos", (0.0, {}))[1].keys() - of_git.keys()]
        rules = [rule for one in settings.values() for rule in one["of"].values()]
        broken = unresolved | {f"{rule['broken']}{GOES_ON}" for rule in rules if rule.get("broken")}
        blind = self.blind(visible)
        offer = self.offer(kept, short)
        linked = self.linked(kept, pulls_)
        more = {"offer": offer["said"], "linked": linked}
        more["full"] = disk_said.alarm(self.config, self.now)
        more["pulls"] = pulls_ask.said(forgotten)
        more["versions"] = versions_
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
        try:
            rested = threads.put_to_rest(out_ - open_ids, now - handed.KEPT_S)
        except OSError, sqlite3.Error, HarnessError:
            return self.troubled(seen._replace(trouble=threads.REST_UNKNOWN))
        more["rested"] = {one.id: [one.state, int(one.finished), one.last] for one in rested}
        more["rested_info"] = {one.id: [one.title, one.began] for one in rested}
        more["moving"] = [one.id for one in (*seen.threads, *rested) if one.moving]
        origins: Row = {}
        named = set[str]()
        led.update(one.id for one in rested)
        try:
            led = desk.above(state, seen.machine, led, origins=origins, named=named)
            if desk.remember(state, led, now):
                led = desk.above(state, seen.machine, led)
        except OSError, sqlite3.Error, HarnessError:
            broken.add("could not note who gave the threads their work")
        stops: list[Row] = []
        try:
            stops = stopped.read(seen.threads, state, now, rested)
        except OSError, ValueError, sqlite3.Error, HarnessError:
            broken.add(desk.NO_STOPS)
        live = kept.get("live", (0.0, {}))[1]
        try:
            with self.step(), parity.PATCH_UNTIL.set(self.ends):
                if (went := desk.went_live(state, short, live, now)) != live:
                    self.keep({"live": went})
                if "next" in went:
                    broken.add("could not see which hand-ins are live")
        except (*neighbours.broken(), TypeError, LookupError):
            broken.add("could not see which hand-ins are live")
        try:
            more["desk"] = desk.everywhere(state, now, led, seen.left, stops, named)
            for one in rested:
                if not one.finished and not one.parent and not one.helper and one.title.casefold().startswith("captain · "):
                    places = work.repositories(one.folder or one.root, short) or work.repositories(one.root, short)
                    if places:
                        origins[one.id] = one.project, places
            more["desk"]["origins"] = [[name, project, sorted(repos)] for name, (project, repos) in sorted(origins.items()) if name not in open_ids]
        except OSError, sqlite3.Error, HarnessError:
            broken |= {desk.NO_DESK, desk.NO_STOPS}
        out: Row = {}
        try:
            out["jobs"] = handed.everywhere(state, now)
        except OSError, sqlite3.Error, HarnessError:
            broken.add("could not read what was handed out")
        try:
            all_ = {one.id: one for one in (*rested, *seen.threads)}
            still = {id_ for id_, one in all_.items() if one.state in desk.ENDED and now - one.last < threads.HEARD_S and not id_.startswith(readings.OURS)}
            ends = threads.ends(seen.machine, still, all_, now)
            wake = handed.still_out(state, now).union(more["waits"]["of"], more["waits"]["held"])
            more["still"] = {id_: [int(wakes or id_ in wake), words_] for id_, (wakes, words_) in ends.rests.items()}
            more["told"] = {"\t".join((to, *who)): at for (to, who), at in ends.told.items()}
            heard |= {"\t".join((to, *who)): at for (to, who), at in ends.heard.items()}
        except OSError, ValueError, sqlite3.Error, HarnessError:
            broken.add("could not read how threads rest")
        try:
            out["read"] = handed.read_here(state, seen.machine, now)
        except OSError, ValueError, sqlite3.Error, HarnessError:
            broken.add("could not read which ends the threads have read")
        try:
            readings.look_all(state, now)
            more["readings"] = readings.everywhere(state, now)
        except ValueError, OSError, sqlite3.Error, HarnessError:
            broken.add(desk.NO_READINGS)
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
            more["board"] = board.everywhere(self.config)
        except ValueError, OSError, sqlite3.Error, HarnessError:
            broken.add("could not read the sentences and examples for people")
        try:
            more["tickets"] = ticket_of.everywhere(self.config, seen.threads, projects_, now)
        except (*neighbours.broken(), TypeError, LookupError):
            broken.add("could not read which tickets the threads work on")
        if more.get("tickets") and "rests" not in more["tickets"]:
            broken.add("could not read who has stopped which threads")
        called = state / "called"
        with suppress(OSError):
            more["called"] = {one.name: one.stat().st_mtime // 86_400 * 86_400 for one in called.iterdir()} if called.is_dir() else {}
        try:
            more["left"] = pulls.left(state)
        except ValueError, OSError:
            broken.add("could not read which pull requests are to be left alone")
        changed = {git for git, repo in short.items() if not requests[git].unchanged(repo)}
        if changed:
            if missing := changed - repos.keys():
                with neighbours.opened(state) as db:
                    if db:
                        saved.update(migration_view.kept(db, *(f"repo:{git}" for git in missing)))
            with self.step():
                for git in changed - self.failed.keys():
                    before = repos.get(git) or saved.get(f"repo:{git}", {})
                    if any(before.get(key) != value for key, value in short[git].items()):
                        continue
                    with suppress(*ERRORS):
                        remember(git, requests[git].refresh(self.memory, before, now, languages, loose, short[git]))
                        changed.remove(git)
            changed.update(git for git in short.keys() - changed if not requests[git].unchanged(short[git]))
            for git in changed:
                del short[git]
                repos.pop(git, None)
                broken.add(f"{Path(git).parent.name} changed while checking its repository")
        updates: Row = {f"repo:{git}": repo for git, repo in repos.items() if requests[git].refreshed is not None}
        if updates:
            for at, folder in folders.items():
                for checkout, git in folder["checkouts"]:
                    fresh = requests[git].refreshed
                    if git in repos and fresh is not None and checkout in fresh:
                        folder["loose"].pop(checkout, None)
                        if fresh[checkout]:
                            folder["loose"][checkout] = fresh[checkout]
                        updates[f"folder:{at}"] = folder
        with neighbours.writing(state) as db:
            keep_all(db, now, updates)
            offer = neighbours_identity.checked_offer(offer)
            more["offer"] = offer["said"]
            cannot_ = [(why, short.get(git, {}).get("id", "")) for why, git in blind]
            cannot_ += [(why, "") for why in sorted(broken)]
            cannot_ += [(why, "older") for why in errors]
            news = _say_all(db, work, repos, short, heard, cannot_, more, out)
            here = {"id": seen.machine}
            keep(db, now, here=here, heard=heard, repos=short, failed=self.failed, due=[])
            if offer is not kept.get("offer", (0.0, {}))[1]:
                keep(db, now, offer=offer)
            if linked is not kept.get("linked", (0.0, {}))[1]:
                keep(db, now, linked=linked)
            db.executemany("DELETE FROM kept WHERE name = ?", stale)
            if news or not 0 <= now - kept.get("counts", (0.0, 0))[0] < ALL_S:
                self.memory.git = compare(db, state, seen.machine, now)
        return news

    def blind(self, folders: Mapping[str, Row]) -> list[tuple[str, str]]:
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

    def offer(self, kept: Mapping[str, tuple[float, Any]], short: Mapping[str, Row]) -> Row:
        from harness_core import radar

        at, saved = kept.get("offer", (0.0, {}))
        last = cast(Row, saved) if isinstance(saved, dict) else {}
        fresh = 0 <= self.now - at < ALL_S and last.get("said") and not last.get("retry") and neighbours_identity.checked_offer(last) is last
        if fresh and short.keys().isdisjoint(last.get("unread", ())):
            return last
        try:
            projects, links = threads.for_work()
            off = [folder for _, folder in projects if _quiet(self.config, radar.canonical_workspace(Path(folder)))]
            wanted = [one for one in projects if one[1] not in off]
            known = {**neighbours_identity.offer_proofs(last), **{git: repo["proof"] for git, repo in short.items()}}
            members: dict[str, Row] = {}
            with self.step():
                said, ids, unread = neighbours_place.offer(self.config, wanted, links, known, self.failed, self.memory.pending, members)
        except ERRORS:
            return {"said": {}, "ids": {}, "unread": list(last["ids"]) if isinstance(last.get("ids"), dict) else []}
        return {"said": said, "ids": ids, "proofs": {git: known[git] for git in ids}, "members": members, "off": off, "unread": unread}

    def linked(self, kept: Mapping[str, tuple[float, Any]], urls: Collection[str]) -> Row:
        at, last = kept.get("linked", (0.0, {}))
        fresh = 0 <= self.now - at < ALL_S and last.get("urls") == sorted(urls)
        if fresh or not urls and not last:
            return last
        ways, over = threads.linked(urls)
        return {"to": ways, "over": over, "urls": sorted(urls)}

    def troubled(self, seen: threads.Look) -> bool:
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
        more: Row = {}
        with suppress(*ERRORS):
            from harness_core import versions

            with neighbours.opened(self.config.state) as db:
                known = own(db, seen.machine).get(THREADS, (0, empty))[1] if db else {}
            more["versions"] = versions.look(self.config, known.get("versions", {}), self.now)
        with neighbours.writing(self.config.state) as db:
            _this_machine(db, seen.machine, self.now)
            number, last = own(db, seen.machine).get(THREADS, (0, empty))
            if "threads" not in last:
                return False
            checked = neighbours_identity.kept(db, "ids", "offer")
            roots = set(checked.get("ids", {}).values())
            more["lines"] = {root: tips for root, tips in last["lines"].items() if root in roots}
            more["threads"] = {key: {**row, "repos": [r for r in row["repos"] if r in roots]} for key, row in last["threads"].items()}
            more["offer"] = checked.get("offer", {}).get("said", {})
            full = disk_said.alarm(self.config, self.now, alone=True)
            said = {THREADS: {**last, **more, "trouble": seen.trouble, "full": full}}
            if out is not None:
                said[HANDED] = own(db, seen.machine).get(HANDED, (0, {}))[1] | {"jobs": out}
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
        _rules(broken.values(), self.rules, was)

        def quiet(at: str) -> bool:
            ws = radar.canonical_workspace(Path(at))
            if ws not in of:
                of[ws] = _quiet(self.config, ws)
            return of[ws]

        wanted = self.wanted(who, kept)
        old = {at for at in wanted if not 0 <= self.now - kept.get(f"settings:{at}", (0.0, 0))[0] < RARELY_S}
        off = {at for at in wanted if (quiet(at) if at in old else settings[at]["quiet"])}
        if len(wanted) > 1:
            with self.step():
                self.enter({at for at in wanted - off if at not in self.packed and os.path.isfile(f"{at}/.git")})
        with ThreadPoolExecutor(4) as pool:
            for some in batched(sorted(wanted), 16):
                new: dict[str, object] = {}

                def one_of_them(at: str) -> Row:
                    if at in off:
                        self.failed.pop(f"{at}/", None)
                        return {"checkouts": [], "links": [], "loose": {}, "read": []}
                    return self.read(languages, at, named, folders[at])

                with self.step():
                    fresh = [*pool.map(one_of_them, some)]
                for at, one in zip(some, fresh, strict=True):
                    last = folders[at]
                    self.due.update(one["read"])
                    gone = [x for x in last.get("checkouts", ()) if x not in one["checkouts"]]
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
        new: dict[str, object] = {}
        for at, folder in folders.items():
            last = settings[at]["of"]
            of = {c: self.rules.get(git, last[c]) for c, git in folder["checkouts"]}
            if of != last:
                self.due.update(git for _, git in folder["checkouts"])
                new[f"settings:{at}"] = settings[at] = {**settings[at], "of": of}
        if new:
            self.keep({**new, "due": sorted(self.due)})

    def wanted(self, who: Mapping[str, _Folder], kept: Mapping[str, tuple[float, Any]]) -> set[str]:
        found = {at for folder in self.asked for at in (folder, *map(str, Path(folder).parents)) if at in who}
        found |= {at for at in who if f"folder:{at}" not in kept}
        for at in who.keys() - found:
            inside = kept[f"folder:{at}"][1]["checkouts"]
            many = kept[f"folder:{at}"][1].get("many", {}).values()
            if any(map(self.again, (f"{at}/", *(one for one, _ in inside)))) or any(map(self.stayed, many)):
                found.add(at)
        late = {at: abs(self.now - kept[f"folder:{at}"][0]) / (ALL_S if who[at].active else RARELY_S) for at in who.keys() - found}
        waits = sorted((at for at in late if late[at] >= 1), key=lambda at: -late[at])
        return found | {*waits[:ALSO]}

    def enter(self, folders: set[str]) -> None:
        if not folders:
            return
        found = claim_scope.at_entry(folders - self.entered.keys())
        common = {str(Path(entry[2]).parent) for entry in found.values() if len(entry) > 2 and entry[-2].startswith("refs/heads/")} - folders
        if common:
            found.update(claim_scope.at_entry(common - self.entered.keys()))
        for name, entry in found.items():
            self.entered.setdefault(name, entry)
        packed: dict[str, claim_scope.Bound] = defaultdict(dict)
        for name in (folders | common) - self.packed.keys():
            entry = self.entered.get(name)
            if entry and entry[-1].startswith("refs/heads/"):
                packed[entry[2]][name] = entry
        for git, start in packed.items():
            self.packed.update(dict.fromkeys(start, ""))
            with suppress(*ERRORS):
                tips = {tree["worktree"]: tree["HEAD"] for tree in parity.worktrees(Path(git).parent) if "HEAD" in tree}
                if start == claim_scope.at_entry(start):
                    self.packed.update((name, tips[name]) for name in start if name in tips)

    def read(self, languages: str, at: str, named: Sequence[Path], before: Row) -> Row:

        last = before.get("links", []), before.get("checkouts", [])

        def holds() -> tuple[list[str], list[list[str]]]:
            inside: list[list[str]] = []
            for one, git in own_changes.checkouts(Path(at)):
                if neighbours_identity.registered(one, git):
                    inside.append([os.path.realpath(one), str(git)])
            return own_changes.linked(Path(at)), inside

        inside = [one for one in named if one.is_relative_to(at)]
        links, checkouts = self.tries(f"{at}/", holds, last)
        self.enter({path for one, git in checkouts for path in (one, str(Path(git).parent))})
        loose: Row = {}
        many: dict[str, float] = {}
        read: list[str] = []
        for checkout, git in checkouts:
            meant = any(one.is_relative_to(checkout) or Path(checkout).is_relative_to(one) for one in inside)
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


def _loose(checkout: Path, languages: str, store: Path, known: own_changes.Diffs, last: Row) -> Row:
    return {path: own_changes.dated(when, places, last.get(path, {})) for path, (when, places) in own_changes.loose(checkout, languages, store, known).items()}


def _this_machine(db: Any, here: str, now: float) -> None:
    woke(db, {here: now}, now)
    db.execute(
        "INSERT INTO machines(id, name, first, heard) VALUES(?1, ?2, ?3, ?4) ON CONFLICT(id) DO UPDATE SET name = ?2, heard = ?4",
        (here, my_name(db), max(now, time.time()), now),
    )


def _older(state: Path, here: str, now: float) -> list[str]:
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
    here, now = work.seen.machine, work.now
    _this_machine(db, here, now)
    names = {git: f"{REPOSITORY}{digest(git)}" for git in short}
    db.execute("DELETE FROM parts WHERE name = ?", (PACKETS,))
    before = own(db, here)
    had = before.get(THREADS, (0, {}))[1]
    if more.get("tickets"):
        rests = had.get("tickets", {}).get("rests", {})
        more["tickets"] = {"rests": rests, **more["tickets"]}
    tickets_: Row = more.get("tickets", had.get("tickets", {}))
    new: dict[str, Row] = {}
    with suppress(*neighbours.broken(), TypeError, LookupError):
        of = before.get(READ, (0, {}))[1].get("of", "")
        new |= who_read.everywhere(work.config.state, of, now)
    for git, repo in repos.items():
        last = before.get(names[git], (0, {}))[1]
        prior = work.previous.get(git, {}).get("proof", {})
        same = prior.get("store") and prior["store"] == repo["proof"]["store"] and prior.get("root") == repo["id"] == last.get("id")
        people: Row = last.get("people", {}) if same else {}
        new[names[git]] = work.part(git, repo, people)
    new |= {name: {} for name in before.keys() - {*names.values(), THREADS, READ, READ_BEFORE, HANDED, NUMBERS, TEXTS}}
    with suppress(HarnessError, OSError, ValueError):
        counted, last = days.own(work.config.state), before.get(NUMBERS, (0, {}))[1]
        if counted.get("until") and {**counted, "made": 0} != {**last, "made": 0}:
            new[NUMBERS] = counted
    decided = False
    with suppress(HarnessError, OSError, ValueError, LookupError, TypeError):
        others = [one.said for one in neighbours_list.parts(db, TEXTS) if one.machine != here]
        last = before.get(TEXTS, (0, {}))[1]
        if said_ := improve.exchange(work.config.state, last, others, now):
            new[TEXTS] = said_
            decided = said_["decided"] != last.get("decided")
    new[HANDED] = before.get(HANDED, (0, {}))[1] | out
    ids = {git: repo["id"] for git, repo in short.items()}
    tickets: Row = tickets_.get("threads", {})

    def about(t: threads.Thread) -> Row:
        at = t.folder or t.root
        same = "title project branch parent finished state last began".split()
        return {
            **{key: getattr(t, key) for key in same},
            **({"no_start": True} if not t.began else {}),
            **({"asked": t.asked} if t.asked else {}),
            **({"ended": t.ended} if t.ended else {}),
            **({"typed": t.typed} if t.typed else {}),
            **({"created": t.created} if t.created else {}),
            **({"helper": True} if t.helper else {}),
            "ticket": tickets.get(t.id, {}).get("ticket") or t.ticket,
            **{"folder": at, "own": bool(t.folder)},
            "repos": work.repositories(at, short),
        }

    rows = {t.id: about(t) for t in work.seen.threads}
    said = {
        "threads": rows,
        "moved": {old: join(to) for old, (to, _) in work.seen.moved.items()},
        "heard": heard,
        "lines": {repo["id"]: repo["lines"] for repo in short.values() if repo["lines"]},
        "unread": [why for why, _ in unread],
        "whose": [id_ for _, id_ in unread],
        "trouble": "",
        **more,
    }
    missing = had.keys() - said.keys() - {"made", "since"}
    said |= {name: had[name] for name in missing}
    said["since"] = {name: had["since"].get(name, now) for name in missing}
    changed = say(db, here, {**new, THREADS: said}, now)
    calm = {
        id_: {k: v for k, v in row.items() if k not in ("state", "last", "began", "no_start", "asked", "ended", "typed")}
        | {"waits": row["state"] == threads.WAITS}
        for id_, row in rows.items()
    }
    full = bool(said.get("full"))
    quiet: Row = {**new[HANDED], "read": [], "made": 0}
    named = {id_: one["ticket"] for id_, one in tickets.items()}, tickets_.get("rests")
    from harness_core import listener_cost

    room = more.get("offer", {})
    readings = (
        room.get("read", {}),
        room.get("t3_at", 0) // listener_cost.T3_PUBLISH_S,
        room.get("t3_main", 0) > listener_cost.T3_BUSY,
    )
    mark = digest({**said, "threads": calm, "offer": readings, "called": {}, "full": full, "tickets": named, HANDED: quiet})
    news = decided or bool(changed - {THREADS, HANDED, NUMBERS, TEXTS})
    previous = migration_view.kept(db, "mark", "last_agent")
    news = news or mark != previous.get("mark")
    last = previous.get("last_agent", 0.0)
    last_agent = max((row["last"] for row in rows.values() if row["last"] <= now), default=0.0)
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
    quietly(LIMIT_S)
    config = paths.resolve()
    state, lock = config.state, files_beside(config.state) / "look.lock"
    if second(state):
        with suppress(*neighbours.broken()), neighbours.writing(state) as db:
            cannot(db, "this machine", "its own state folder speaks for it. This one is another, and tells nobody anything")
        neighbours.leaves(state)
        return
    moves, more = move_rest.Rest(config), False
    readers = fresh_readers.Beside(config)
    try:
        with files.exclusive_lock(lock, timeout_s=ANSWER_S):
            more = _reads(config, moves, readers)
    except HarnessError as exc:
        if exc.code != "state_lock_busy":
            with suppress(*neighbours.broken()), neighbours.writing(state) as db:
                cannot(db, "this machine", exc.code)
    if more and neighbours.starts(state, time.time()):
        neighbours.begin()
    signal.alarm(move_rest.LONGEST_S)
    readers.ends()
    moves.ends()


def _spent() -> float:
    used = resource.getrusage(resource.RUSAGE_CHILDREN)
    return time.thread_time() + used.ru_utime + used.ru_stime


def _reads(config: paths.HarnessPaths, moves: move_rest.Rest, readers: fresh_readers.Beside) -> bool:
    state = config.state
    _whole(state)
    with neighbours.writing(state) as db:
        if migration_view.kept(db, "door").get("door") != DOOR:
            now = time.time()
            keep_all(db, now, {"door": DOOR, "news": now})
    teller, memory, asker = Teller(config), Memory(), pulls_ask.Asker(config)
    sidebar = t3_list.Beside(state)
    # One that stays open keeps all others from being the last, which would clean up: https://www.sqlite.org/wal.html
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
                handed.at_look(state)
                cost = time.thread_time() - before
                compared += cost
                next_ = time.monotonic() + ALONE * cost
            if memory.git.asks and now >= rests:
                before = _spent()
                memory.git = neighbours_clash.settle(state, memory.git, time.time())
                cost = _spent() - before
                compared += cost
                rests = time.monotonic() + min(LINES * cost, ALL_S)
            if now >= ready and not old:
                if asked := neighbours.asked(state):
                    look(config, asked=asked, memory=memory)
                    write_log.look(state)
                    handed.at_look(state)
                    last = time.monotonic()
                if asked or not teller.due():
                    teller.go()
                    spent = cpu() - compared
                    cost, first = spent - used, not used
                    pause, used = min(PAUSE * cost, SOON_S if first else ALL_S), spent
                    ready = time.monotonic() + pause
                    with neighbours.writing(state) as db:
                        keep(db, time.time(), cost=round(cost, 3))
            if not old:
                asker.goes()
                moves.goes()
                readers.goes()
                sidebar.goes()
            over = (old or now - began > LIFE_S) and not asker.busy()
            idle = now - last > STAYS_S and now >= ready and not asker.busy()
            if over or (idle and not moves.open() and not readers.open() and teller.due() == float("inf")):
                if old:
                    neighbours.notes(state, str(Path.home()))
                neighbours.leaves(state)
                waits = neighbours.noted(state) or neighbours.handed_over(state)
                if over or not waits:
                    break
                teller.new.set()
            time.sleep(LOOKS_S)
    except BaseException:
        neighbours.leaves(state)
        raise
    finally:
        moves.over = True
        asker.ends()
        teller.ends()
        stays.close()
        sidebar.ends()
    if teller.new.is_set():
        memory.git = compare_here(state)
    left = bool(neighbours_clash.settle(state, memory.git, time.time()).asks)
    if left:
        neighbours.leaves_over(state)
    more = bool(neighbours.noted(state)) or moves.open() or readers.open()
    return left or more or teller.due() < float("inf")
