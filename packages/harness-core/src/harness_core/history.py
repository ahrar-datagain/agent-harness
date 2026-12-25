"""What was said in T3, Codex and Claude, kept as plain text: one file per source and day.

`write` reads every source that changed since it was last read, the threads of T3 (`history_t3`) and the sessions that T3
does not know (`history_sessions`), and adds what its day files lack (`history_days`). `history_rules` says what counts as
said, and `history_known` what a secret is.

**What holds, wherever a run ends:**

1. No answer shows a value that is on the list of known secrets. It is on the disk there before anything else happens with
   the text that named it, and every answer goes through it.
2. After a run that ended well no file of ours has it: new values are taken out of all files before the state says so.
3. A run that was cut off is noticed, and the next one finishes it. If the list has more values than the state says all
   files are clean of, every file is cleaned first.
4. No word goes silently. Files are only added to, a source is noted as read after all it said is on the disk, and what is
   missing or damaged is named.

The text does not promise to be complete: it says from which source it comes, when it was read, and how many entries could
not be understood.
"""

import json
import re
from collections import defaultdict
from collections.abc import (
    Callable,
    Generator,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from itertools import chain
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import history_known, history_rules, history_sessions, history_t3
from harness_core.errors import HarnessError
from harness_core.files import ensure_private_dir, sweep_stale_temps
from harness_core.history_days import NAME, Damaged, Days, bytes_of, same, shown
from harness_core.history_known import UNREADABLE, Known, Redactor
from harness_core.history_sessions import Homes, Source
from harness_core.history_state import (
    GONE,
    Settings,
    State,
    answer,
    at_work,
    look,
    settings,
)
from harness_core.history_text import Doc, Entry, Said, changed, key_of, label

__all__ = ["BUSY", "Going", "Report", "forget", "may_begin_a_list", "write"]

# T3 or another run is at work. The same command succeeds a little later.
BUSY: Final = ("history_source_busy", "state_lock_busy")
# After how many sources the state is stored. It only saves work: what is not noted is read again.
_NOTED_AT_ONCE: Final = 200
_NEVER: Final = datetime.max.replace(tzinfo=UTC)


@dataclass(slots=True)
class Report:
    sources: int = 0
    read: int = 0
    written: int = 0
    stopped: bool = False
    # Sources that are no more, whose text stays, and sessions that T3 ran and has no thread for.
    gone: int = 0
    alone: int = 0
    # Secrets that became known now, and the older files in which they were replaced.
    learned: int = 0
    cleaned: int = 0
    unread: dict[str, int] = field(default_factory=dict[str, int])
    damaged: list[str] = field(default_factory=list[str])


@contextmanager
def _open(config: Settings, fresh: bool = False) -> Generator[tuple[Days, State]]:
    """The folder and its state, for one that changes it. Nobody else does until this ends."""
    look(config)
    ensure_private_dir(config.root)
    days = Days(config.root, config.zone)
    with days.alone():
        state = look(config)
        if state is None:
            # First the list, so that a text is never there without one.
            which = Known(config.secrets, fresh=fresh).save()
            state = State(config.root / "state.json", config.zone.key, which)
            state.save()
        yield days, state


def may_begin_a_list() -> None:
    """Refuse a new list of known secrets while a run is at work, and where the one there is in order."""
    config = settings()
    if at_work(config):
        raise HarnessError("state_lock_busy")
    state = look(config)
    try:
        Known(config.secrets, state.secrets if state else None)
    except HarnessError as exc:
        if exc.code == "history_secrets_lost":
            return
        raise
    raise HarnessError("history_secrets_fit")


# --- a run ---------------------------------------------------------------------------------------------------------


def write(
    homes: Homes,
    *,
    now: datetime | None = None,
    stop: Callable[[], bool] = lambda: False,
    new_secrets: bool = False,
) -> Report:
    """Bring the text up to what T3 and the sessions in ``homes`` hold. ``stop`` is asked between two short steps.

    ``new_secrets`` starts a new list of known secrets, after a person saw that the old one is lost. Every source is read
    once more only to learn from it. Until that is done the new list does not count, and nothing is written or shown."""
    config = settings()
    now = (datetime.now(UTC) if now is None else now).astimezone(config.zone)
    with _open(config, new_secrets) as (days, state):
        stamp = now.astimezone(UTC).isoformat(timespec="seconds")
        kept = {k: v for k, v in state.run.items() if k in ("good", "whole")}
        state.run = {**kept, "began": stamp, "ended": None, "error": None}
        state.save()
        try:
            known = Known(
                config.secrets,
                None if new_secrets else state.secrets,
                fresh=new_secrets,
            )
            run = _Run(days, state, known, now, stop)
            _tidy(config, days)
            report = run.whole(homes, fresh=new_secrets)
        except Exception as exc:
            code = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
            with suppress(HarnessError, OSError):
                _note_damage(days, state)
                state.run |= {"ended": stamp, "error": code}
                if isinstance(exc, HarnessError) and code == UNREADABLE:
                    state.run["where"] = shown(exc.raw_paths[0], config.root)
                state.save()
            raise
        counts = {
            k: v for k, v in asdict(report).items() if k not in ("unread", "damaged")
        }
        state.run |= {**counts, "ended": stamp}
        if not report.stopped:
            state.run |= {"whole": stamp} | ({} if report.damaged else {"good": stamp})
        state.save()
        return report


class _Stopped(Exception):
    pass


def _tidy(config: Settings, days: Days) -> None:
    """Remove what a killed run left half written: it can hold words. Only what carries the name of a file of ours."""
    # This says so by name if a folder cannot be looked into.
    days.walk()
    where = dict.fromkeys(days.folders(), NAME)
    for path in (config.root / "state.json", config.secrets):
        where[path.parent] = re.compile(re.escape(path.name))
    for folder, of in where.items():
        if folder.is_dir():
            sweep_stale_temps(folder, min_age_s=None, of=of)


@dataclass(slots=True)
class _Job:
    """One source to read. ``threads`` are T3's live threads for a session, and ``above`` the keys of all texts that can
    hold a piece of it under the same id."""

    name: str
    rev: str
    source: Source | None = None
    threads: list[str] = field(default_factory=list[str])
    above: set[str] = field(default_factory=set[str])
    # The keys of its pieces that Codex marks as taken over.
    marked: set[str] = field(default_factory=set[str])
    # A session that T3 ran and has no thread for. Nothing of it is written.
    alone: bool = False

    @property
    def key(self) -> str:
        return key_of(self.name)


def _noted(state: State, key: str) -> tuple[str, int, set[date]]:
    """What the state says of a source that was read: its revision, how many of its files are lost, and the days of the
    others."""
    rev, lost, *days = state.read.get(key, "- 0").split()
    return rev, int(lost), set(map(date.fromisoformat, days))


def _note_read(
    state: State, key: str, rev: str, lost: int, days: Iterable[date]
) -> None:
    state.read[key] = " ".join((rev, str(lost), *(f"{d:%Y%m%d}" for d in sorted(days))))


def _again(state: State, key: str) -> None:
    """Have a source read again. Which files it had stays known."""
    if key in state.read:
        _, lost, days = _noted(state, key)
        _note_read(state, key, "-", lost, days)


def _note_damage(days: Days, state: State) -> None:
    """Whatever is stored says which files were found damaged. Another run may have no reason to look at them again. The
    source of such a file counts as not read until somebody has looked at it."""
    for path in days.damaged:
        _again(state, path.stem[11:])
    names = (str(path.relative_to(days.root)) for path in days.damaged)
    state.damaged = sorted({*state.damaged, *names})


class _Run:
    def __init__(
        self,
        days: Days,
        state: State,
        known: Known,
        now: datetime,
        stop: Callable[[], bool],
    ) -> None:
        self.days, self.state, self.known = days, state, known
        self.now, self.stop = now, stop
        self.report = Report()
        self.here: set[str] = set()
        self.threads: dict[str, dict[str, bool]] = {}
        # The files of every source, as this run leaves them.
        self.files: dict[str, dict[date, Path]] = {}
        # What this run learned. It is on the list, and may still stand in files.
        self.new: set[str] = set()

    def whole(self, homes: Homes, fresh: bool) -> Report:
        report, state, root = self.report, self.state, self.days.root
        try:
            if fresh:
                self._begin_a_list(homes)
            self._clean_all()
            for path in map(root.joinpath, state.damaged):
                # Somebody may have brought it back.
                if path.exists():
                    self._change(path)
            for job, said in self._read(self._changed(homes)):
                self._write(job, said)
            self._gone()
            self._clean_all()
        except _Stopped:
            report.stopped = True
        report.sources, report.written = len(self.here), self.days.written
        report.gone = sum(rev.startswith(GONE) for rev in state.read.values())
        report.alone = len(state.alone)
        report.unread = {self.redact(name): n for name, n in state.unread.values()}
        if not report.stopped:
            # Every file that was damaged before has been looked at again.
            state.damaged = []
        _note_damage(self.days, state)
        report.damaged = sorted(str(p.relative_to(root)) for p in self.days.damaged)
        return report

    def _save(self) -> None:
        _note_damage(self.days, self.state)
        self.state.save()

    def _pause(self) -> None:
        if self.stop():
            raise _Stopped

    # --- secrets --------------------------------------------------------------------------------------------------------

    def redact(self, text: str) -> str:
        """``text`` without secrets. A new one is on the list, on the disk, before this returns."""
        done = Redactor(self.known)(text)
        if not (new := self.known.use()):
            return done
        self.new |= new
        self.known.save()
        return self.redact(text)

    def _clean[T: (Doc, Said)](self, what: T) -> T:
        """The same without secrets, also where its first words have what only its last ones name."""
        while True:
            n = len(self.known)
            done = changed(what, self.redact)
            if len(self.known) == n:
                return done

    def _change(self, path: Path) -> None:
        self._pause()
        self.report.cleaned += self.days.change(path, self._clean, self.redact)

    def _names(self) -> None:
        unread = self.state.unread
        unread |= {key: (self.redact(name), n) for key, (name, n) in unread.items()}

    def _files(self) -> list[Path]:
        return [path for days in self.days.walk().values() for path in days.values()]

    def _clean_all(self) -> None:
        """Take every value on the list out of all files, and only then say so. The state on the disk is behind the list after
        a run that was cut off, after a value became known, and where a better rule has not gone through all files yet.
        Nobody notes how far this got: it takes minutes, and doing it again changes nothing."""
        state, version = self.state, history_known.VERSION
        while state.secrets.values < (n := len(self.known)) or state.rule != version:
            new, self.new = self.new, set()
            forms = [value.encode() for value in new]
            # Where this run learned all that the files are not clean of, those without any of it need no more than a look.
            mine = state.rule == version and state.secrets.values + len(new) == n
            for path in self._files():
                if not mine or history_known.holds(bytes_of(path), forms):
                    self._change(path)
            self.report.learned += len(new)
            self._names()
            state.secrets, state.rule = self.known.which(n), version
            self._save()

    def _begin_a_list(self, homes: Homes) -> None:
        """Learn from every source before the new list counts. Otherwise a source could be written before the one that names
        its secrets is read, and its clean pieces would stand there a second time."""
        for key in self.state.read:
            _again(self.state, key)
        for _, said in self._read(self._changed(homes)):
            self._clean(said)
        self.known.save()
        self.state.secrets = self.known.which(0)
        self._save()

    # --- what has to be read ------------------------------------------------------------------------------------------

    def _changed(self, homes: Homes) -> list[_Job]:
        """Every source that is not as it was read, or that lacks a file. What was forgotten is removed here, with everything
        that belongs to it by now. So all of that is known and stored before a word of any source is written."""
        state = self.state
        self.threads = history_t3.known_sessions()
        for child, parent in history_t3.children().items():
            _note(state.helpers, child, [parent])
        jobs = [
            _Job(tid, _revision("t3", rev))
            for tid, rev in history_t3.revisions().items()
        ]
        # Somebody deleted the threads of these sessions in T3, and nobody wants them back. T3 knows them without their files.
        deleted: set[str] = set()
        living: set[str] = set()
        for native, links in self.threads.items():
            (deleted if all(links.values()) else living).update(_sessions(native))
        for sid, source in history_sessions.sources(homes).items():
            links = self.threads.get(source.native, {})
            if links and "/" not in sid:
                _note(state.links, sid, links)
            live = [tid for tid, gone in links.items() if not gone]
            if links and not live:
                continue
            of = [history_sessions.mark(source), sorted(links.items())]
            rev = _revision(sid.partition(":")[0], of)
            jobs.append(_Job(sid, rev, source, live))
        self.here |= {job.key for job in jobs}
        self.files = self.days.walk()

        def as_read(job: _Job) -> bool:
            rev, _, days = _noted(state, job.key)
            return rev == job.rev and days == self.files.get(job.key, {}).keys()

        jobs = [job for job in jobs if not as_read(job)]
        for job in jobs:
            if job.source is None:
                continue
            parent, fork = history_sessions.above(job.source)
            if parent:
                _note(state.helpers, job.name, [parent])
            if fork:
                state.forks[job.key] = key_of(fork)
        # Their helpers too, and so on downwards, through what was noted of all sessions so far: one between two others can
        # be gone. A fork goes on by itself, and so does whatever has a thread in T3.
        helpers = {k: above for k, above in state.helpers.items() if k not in living}
        deleted = _family(deleted, (), helpers)
        # For the text they are gone, as the thread itself is.
        self.here -= deleted
        self._forget()
        unwanted = deleted | state.forgotten.keys()
        return [job for job in jobs if job.key not in unwanted]

    def _forget(self) -> None:
        """Remove what belongs to something forgotten."""
        state, files = self.state, self.files
        found = _family(state.forgotten, _linked(state, self.threads), _above(state))
        for key in found - state.forgotten.keys():
            state.forgotten[key] = str(self.now.date())
        # First the decision, then the files.
        self._save()
        for key in state.forgotten.keys() & (files.keys() | state.read.keys()):
            self.days.forget(files.pop(key, {}).values())
            _drop(state, key)

    def _read(self, jobs: Sequence[_Job]) -> Iterator[tuple[_Job, Said]]:
        """What the sources say now, one after the other."""
        threads = {job.name: job for job in jobs if job.source is None}
        for group in history_t3.batches(threads):
            self._pause()
            for tid, said in history_t3.read(group, self.days.zone).items():
                yield threads[tid], said
        for job in jobs:
            if job.source is None:
                continue
            self._pause()
            try:
                session = history_sessions.read(job.source)
            except FileNotFoundError:
                # It was there a moment ago, and nobody has read what it said last.
                _again(self.state, job.key)
                self.state.unread[job.key] = (self.redact(job.name), 1)
                continue
            state = self.state
            parent, fork = session.parent, session.forked_from
            if (parent and key_of(parent) not in state.helpers.get(job.key, [])) or (
                fork and key_of(fork) != state.forks.get(job.key)
            ):
                # It has just begun. The next run knows whose helper it is before it writes a word of it.
                continue
            job.alone = session.by_t3 and not job.threads
            job.marked = set(map(key_of, session.marked))
            job.above = self._stands_above(job)
            yield job, session.said(job.source, self.days.zone, job.threads)

    def _stands_above(self, job: _Job) -> set[str]:
        """T3's threads of a session, and the one it was forked from, which can be a fork itself. What Codex marks can also be
        from the one that a helper works for. T3 can have the words of each."""
        state = self.state

        def over(key: str) -> list[str]:
            forks = [state.forks[key]] if key in state.forks else []
            return forks + (state.helpers.get(key, []) if job.marked else [])

        found: set[str] = set()
        look_at = [*map(key_of, job.threads), *over(job.key)]
        while look_at:
            if (key := look_at.pop()) not in found:
                found.add(key)
                look_at += [*state.links.get(key, []), *over(key)]
        return found

    # --- writing --------------------------------------------------------------------------------------------------------

    def _write(self, job: _Job, raw: Said) -> None:
        state, key, said = self.state, job.key, self._clean(raw)
        if job.above and said.entries:
            said.entries = self._own(job, said.entries)
        try:
            # What somebody brought back, or this run has just learned, can still stand in the files. It is a note in what
            # is compared with them.
            files = self.days.add(said, self.files.get(key, {}), self.now, self._clean)
        except Damaged:
            return
        _, lost, days = _noted(state, key)
        lost += len(days - files.keys())
        _drop(state, key)
        self.files[key] = files
        _note_read(state, key, job.rev, lost, files)
        if said.unread + lost:
            state.unread[key] = (said.about["thread"], said.unread + lost)
        if job.alone:
            state.alone.append(key)
        self.report.read += 1
        if self.report.read % _NOTED_AT_ONCE == 0:
            self._save()

    def _own(self, job: _Job, entries: Sequence[Entry]) -> list[Entry]:
        """Those that do not stand in the texts above: T3's thread of a session, the session it was forked from, or the one
        it works for. The same id with the same words is the same message, also under another name: what somebody typed
        above looks like a brief in a helper's file."""
        ids: set[tuple[str, str]] = set()
        first: dict[str, datetime] = {}
        texts = (self.files.get(key, {}) for key in job.above)
        for path in (path for files in texts for path in files.values()):
            with suppress(Damaged):
                for e in self._clean(self.days.read(path)).entries:
                    key, _, words = same(e)
                    ids.add((key, words))
                    first[words] = min(e.at, first.get(words, e.at))
        own: list[Entry] = []
        for e in sorted(entries, key=lambda e: e.at):
            key, _, words = same(e)
            # Codex gives a new id to what it copies for a helper. Such a copy was said above before, and stands before
            # anything of the helper's own.
            copied = key in job.marked and not own and first.get(words, _NEVER) <= e.at
            if (key, words) not in ids and not copied:
                own.append(e)
        return own

    def _gone(self) -> None:
        """A source that is no more: its text stays and says so. If somebody removed files of it, nobody can write them
        again, and that is said."""
        state, files = self.state, self.files
        for key in (state.read.keys() | files.keys()) - self.here:
            there = files.get(key, {})
            rev, lost, days = _noted(state, key)
            if rev == GONE and days == there.keys():
                continue
            self._pause()
            try:
                for path in there.values():
                    self.days.gone(path, self.now.date())
            except Damaged:
                continue
            if missing := len(days - there.keys()):
                name, n = state.unread.get(key, (key, 0))
                state.unread[key] = (name, n + missing)
            if there or lost + missing:
                _note_read(state, key, GONE, lost + missing, there)
            else:
                # Nothing of it was ever written. What could not be read of it stays named.
                state.read.pop(key, None)


def _revision(name: str, of: object) -> str:
    """``name`` is the program that the source comes from."""
    return key_of(json.dumps([history_rules.VERSIONS[name], of]))


def _drop(state: State, key: str) -> None:
    state.read.pop(key, None)
    state.unread.pop(key, None)
    state.alone = [other for other in state.alone if other != key]
    state.damaged = [name for name in state.damaged if Path(name).stem[11:] != key]


# --- forgetting ----------------------------------------------------------------------------------------------------

# The app copies a thread as a link: its scheme, the environment, then the thread.
_LINK: Final = re.compile("t3-thread:" + r"//v2/[^/]+/")
# What names a source whose files are all gone.
_KEY: Final = re.compile(r"[0-9a-f]{12}")


def _note(table: dict[str, list[str]], name: str, others: Iterable[str]) -> None:
    """Note what belongs to a source. What was noted once stays, also when nobody else knows of it any more."""
    if more := {key_of(other) for other in others} - {*table.get(key_of(name), [])}:
        table.setdefault(key_of(name), []).extend(sorted(more))


def _linked(state: State, threads: Mapping[str, Mapping[str, bool]]) -> list[set[str]]:
    """The groups of a session and its threads: those the state remembers, and those T3 has now, for whichever program."""
    found = [{key, *others} for key, others in state.links.items()]
    return found + [
        _sessions(native) | {*map(key_of, tids)} for native, tids in threads.items()
    ]


def _sessions(native: str) -> set[str]:
    """What a session is called here that T3 knows by ``native``. T3 does not say which program it was."""
    return {key_of(f"{program}:{native}") for program in ("codex", "claude")}


def _above(state: State) -> dict[str, list[str]]:
    """Whose words each source has or worked for."""
    above = {key: [*others] for key, others in state.helpers.items()}
    for key, fork in state.forks.items():
        above.setdefault(key, []).append(fork)
    return above


def _family(
    keys: Iterable[str],
    linked: Iterable[set[str]],
    above: Mapping[str, Iterable[str]],
) -> set[str]:
    """These sources with everything of the same conversation: a thread, its sessions, their other threads, and what stands
    below any of them, by whom it has ``above`` it. A helper by itself takes nobody along."""
    with_it: defaultdict[str, list[Iterable[str]]] = defaultdict(list)
    for group in linked:
        for key in group:
            with_it[key].append(group)
    for key, others in above.items():
        for other in others:
            with_it[other].append((key,))
    found: set[str] = set()
    look_at = [*keys]
    while look_at:
        if (key := look_at.pop()) not in found:
            found.add(key)
            look_at += chain.from_iterable(with_it.pop(key, ()))
    return found


class Going(NamedTuple):
    """What goes when something is forgotten: its files, and a name for each source of them. ``beside`` names what was only
    forked off in T3. It has no words of the other, so it stays."""

    files: list[Path]
    names: list[str]
    beside: list[str]


def forget(threads: Sequence[str], *, apply: bool) -> Going:
    """Remove the text of threads or sessions from every day, and never write it again. Everything of the same
    conversation goes with it, also what T3 links to it later. A source can be forgotten before anything of it was
    written. Without ``apply`` only say what would go."""
    config = settings()
    given = {_LINK.sub("", thread.strip()) for thread in threads}
    # A name in the form of a key can be a source's own name all the same.
    keys = {name for name in given if _KEY.fullmatch(name)} | set(map(key_of, given))
    sessions, children = history_t3.known_sessions(), history_t3.children()
    days = Days(config.root, config.zone)

    def found(state: State) -> tuple[set[str], list[Path]]:
        for child, parent in children.items():
            _note(state.helpers, child, [parent])
        family = _family(keys, _linked(state, sessions), _above(state))
        there = days.walk()
        return family, [p for k in sorted(family) for p in there.get(k, {}).values()]

    def going(state: State, known: Known) -> Going:
        family, files = found(state)
        forks = {
            key_of(tid)
            for tid, parent in history_t3.children("fork").items()
            if key_of(parent) in family
        }
        there = days.walk()

        def names(of: Iterable[str]) -> list[str]:
            last = (there[key][max(there[key])] for key in of if key in there)
            return sorted(_name(days, path, Redactor(known)) for path in last)

        return Going(files, names(family), names(forks - family))

    if not apply:
        would = answer(config, going)
        return would[0] if would else Going([], [], [])
    with _open(config) as (held, state):
        family, files = found(state)
        today = str(datetime.now(config.zone).date())
        # First the decision, then the files: from here on no answer has them, and a command that stops halfway is
        # completed by the next run.
        state.forgotten |= {key: state.forgotten.get(key, today) for key in family}
        for key in family:
            _drop(state, key)
        state.save()
        _tidy(config, held)
        held.forget(files)
        return Going(files, [], [])


def _name(days: Days, path: Path, redact: Redactor) -> str:
    try:
        doc = changed(days.read(path), redact)
    except Damaged, FileNotFoundError:
        return path.name
    return f"{doc.about.get('project', '')} / {label(doc)}"
