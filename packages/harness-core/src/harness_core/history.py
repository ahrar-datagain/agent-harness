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
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import history_known, history_rules, history_sessions, history_t3
from harness_core.errors import HarnessError
from harness_core.files import ensure_private_dir, sweep_stale_temps
from harness_core.history_days import NAME, UNREADABLE, Damaged, Days, bytes_of, same
from harness_core.history_known import Known, Redactor
from harness_core.history_sessions import Homes, Source
from harness_core.history_state import GONE, Settings, State, at_work, look, settings
from harness_core.history_text import Doc, Said, changed, key_of, label

__all__ = ["BUSY", "Going", "Report", "forget", "may_begin_a_list", "write"]

# T3 or another run is at work. The same command succeeds a little later.
BUSY: Final = ("history_source_busy", "state_lock_busy")
# After how many sources the state is stored. It only saves work: what is not noted is read again.
_NOTED_AT_ONCE: Final = 200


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
    except HarnessError:
        return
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
        good = {k: v for k, v in state.run.items() if k == "good"}
        state.run = {**good, "began": stamp, "ended": None, "error": None}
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
                    where = Path(exc.raw_paths[0]).relative_to(config.root)
                    state.run["where"] = str(where)
                state.save()
            raise
        counts = {
            k: v for k, v in asdict(report).items() if k not in ("unread", "damaged")
        }
        whole = not report.stopped and not report.damaged
        state.run |= {**counts, "ended": stamp} | ({"good": stamp} if whole else {})
        state.save()
        return report


class _Stopped(Exception):
    pass


def _tidy(config: Settings, days: Days) -> None:
    """Remove what a killed run left half written: it can hold words. Only what carries the name of a file of ours."""
    # This says so by name if a folder cannot be looked into.
    days.walk()
    names = {config.root: "state.json", config.secrets.parent: config.secrets.name}
    for folder, name in names.items():
        sweep_stale_temps(folder, min_age_s=0, of=re.compile(re.escape(name)))
    for folder in days.folders():
        sweep_stale_temps(folder, min_age_s=0, of=NAME)


@dataclass(slots=True)
class _Job:
    """One source to read. ``threads`` are T3's live threads for a session, and ``above`` all texts that can hold a piece
    of it under the same id."""

    name: str
    rev: str
    source: Source | None = None
    threads: list[str] = field(default_factory=list[str])
    above: list[str] = field(default_factory=list[str])
    # A session that T3 ran and has no thread for. Nothing of it is written.
    alone: bool = False

    @property
    def key(self) -> str:
        return key_of(self.name)


def _note_damage(days: Days, state: State) -> None:
    """Whatever is stored says which files were found damaged. Another run may have no reason to look at them again. The
    source of such a file counts as not read until somebody has looked at it."""
    for path in days.damaged:
        state.read.pop(path.stem[11:], None)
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
        # Whether the state on the disk lacks a link.
        self.linked = False

    def whole(self, homes: Homes, fresh: bool) -> Report:
        report, state, root = self.report, self.state, self.days.root
        try:
            if fresh:
                self._begin_a_list(homes)
            self._clean_all()
            for job, said in self._read(self._changed(homes)):
                self._write(job, said)
            self._gone()
            self._take_out()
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
        if not self.known.learning:
            return done
        self.new |= self.known.use()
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
        self.report.cleaned += self.days.change(path, self.redact)

    def _names(self) -> None:
        unread = self.state.unread
        unread |= {key: (self.redact(name), n) for key, (name, n) in unread.items()}

    def _files(self) -> list[Path]:
        return [path for days in self.days.walk().values() for path in days.values()]

    def _clean_all(self) -> None:
        """Finish what a run before this one began, or let a better rule go through all files. Nobody notes how far this got:
        it takes minutes, and doing it again changes nothing."""
        state, version, n = self.state, history_known.VERSION, len(self.known)
        if state.secrets.values < n or state.rule != version:
            for path in self._files():
                self._change(path)
            self._names()
            state.secrets, state.rule = self.known.which(n), version
            self._save()
            return
        for path in map(self.days.root.joinpath, state.damaged):
            # Somebody may have brought it back.
            if path.exists():
                self._change(path)

    def _take_out(self) -> None:
        """Take what this run learned out of all files. The state that the run ends with says so."""
        self._names()
        while new := self.new:
            self.new = set()
            self.report.learned += len(new)
            forms = [value.encode() for value in new]
            for path in self._files():
                if history_known.holds(bytes_of(path), forms):
                    self._change(path)
            self._names()
        self.state.secrets = self.known.which()

    def _begin_a_list(self, homes: Homes) -> None:
        """Learn from every source before the new list counts. Otherwise a source could be written before the one that names
        its secrets is read, and its clean pieces would stand there a second time."""
        self.state.read = {}
        for _, said in self._read(self._changed(homes)):
            changed(said, self.redact)
        self.known.save()
        self.state.secrets = self.known.which(0)
        self._save()

    # --- what has to be read ------------------------------------------------------------------------------------------

    def _changed(self, homes: Homes) -> list[_Job]:
        """Every source that is not as it was read, or that lacks a file. What was forgotten is removed here, with everything
        that belongs to it by now."""
        state = self.state
        self.threads = history_t3.known_sessions()
        for child, parent in history_t3.children().items():
            _note(state.helpers, child, [parent])
        jobs = [
            _Job(tid, _revision(rev)) for tid, rev in history_t3.revisions().items()
        ]
        for sid, source in history_sessions.sources(homes).items():
            links = self.threads.get(source.native, {})
            if links and "/" not in sid:
                _note(state.links, sid, links)
            live = [tid for tid, deleted in links.items() if not deleted]
            if links and not live:
                # Somebody deleted its thread in T3, and nobody wants it back.
                self.here.add(key_of(sid))
                continue
            rev = _revision([history_sessions.mark(source), sorted(links.items())])
            jobs.append(_Job(sid, rev, source, live))
        self.here |= {job.key for job in jobs}
        self.files = self.days.walk()
        self._forget()

        def as_read(job: _Job) -> str:
            return f"{job.rev} {len(self.files.get(job.key, {}))}"

        return [job for job in jobs if state.read.get(job.key) != as_read(job)]

    def _forget(self) -> None:
        """Remove what belongs to something forgotten."""
        state, files = self.state, self.files
        found = _family(state.forgotten, _linked(state, self.threads), state.helpers)
        for key in found - state.forgotten.keys():
            state.forgotten[key] = str(self.now.date())
        # First the decision, then the files.
        self._save()
        for key in state.forgotten.keys() & (files.keys() | state.read.keys()):
            self.days.forget(files.pop(key, {}).values())
            _drop(state, key)

    def _read(self, jobs: Sequence[_Job]) -> Iterator[tuple[_Job, Said]]:
        """What the sources say now, one after the other, without what was forgotten."""
        threads = {job.name: job for job in jobs if job.source is None}
        for group in history_t3.batches(threads.keys() - self._forgotten(threads)):
            self._pause()
            for tid, said in history_t3.read(group, self.days.zone).items():
                yield threads[tid], said
        for job in jobs:
            if job.source is None or self._forgotten([job.name]):
                continue
            self._pause()
            try:
                session = history_sessions.read(job.source)
            except FileNotFoundError:
                # It was there a moment ago, and nobody has read what it said last.
                self.state.read.pop(job.key, None)
                self.state.unread[job.key] = (self.redact(job.name), 1)
                continue
            job.alone = session.by_t3 and not job.threads
            fork = session.forked_from
            job.above = [*job.threads]
            if fork:
                job.above += (fork, *self.threads.get(fork.partition(":")[2], {}))
            whom = [*filter(None, (session.parent, fork))]
            if _note(self.state.helpers, job.name, whom):
                self.linked = True
                if not self.state.forgotten.keys().isdisjoint(map(key_of, whom)):
                    self._forget()
                    continue
            yield job, session.said(job.source, self.days.zone, job.threads)

    def _forgotten(self, names: Iterable[str]) -> set[str]:
        return {name for name in names if key_of(name) in self.state.forgotten}

    # --- writing --------------------------------------------------------------------------------------------------------

    def _write(self, job: _Job, raw: Said) -> None:
        state, key, said = self.state, job.key, self._clean(raw)
        if job.above:
            told = self._told(job.above)
            said.entries = [e for e in said.entries if same(e) not in told]
        if self.linked:
            # Whose helper it is has to be known before anybody can find it.
            self._save()
            self.linked = False
        try:
            files = self.days.add(said, self.files.get(key, {}), self.now, self._known)
        except Damaged:
            return
        _drop(state, key)
        self.files[key] = files
        state.read[key] = f"{job.rev} {len(files)}"
        if said.unread:
            state.unread[key] = (said.about["thread"], said.unread)
        if job.alone:
            state.alone.append(key)
        self.report.read += 1
        if self.report.read % _NOTED_AT_ONCE == 0:
            self._save()

    def _told(self, above: Iterable[str]) -> set[tuple[str, str, str]]:
        """The pieces that stand in these texts: T3's thread of a session, or the session it was forked from."""
        found: set[tuple[str, str, str]] = set()
        texts = (self.files.get(key_of(name), {}) for name in above)
        for path in (path for files in texts for path in files.values()):
            with suppress(Damaged):
                found.update(map(same, self._known(self.days.read(path)).entries))
        return found

    def _known(self, doc: Doc) -> Doc:
        """A file as it will be. What this run learned can still stand in it, and is a note already in what is compared
        with it."""
        return self._clean(doc) if self.new else doc

    def _gone(self) -> None:
        """A source that is no more: its text stays and says so. If somebody removed files of it, nobody can write them
        again, and that is said."""
        state, files = self.state, self.files
        for key in (state.read.keys() | files.keys()) - self.here:
            there = files.get(key, {})
            rev, _, had = state.read.get(key, " 0").partition(" ")
            if rev == GONE and int(had) == len(there):
                continue
            self._pause()
            try:
                for path in there.values():
                    self.days.gone(path, self.now.date())
            except Damaged:
                continue
            if (lost := int(had) - len(there)) > 0:
                state.unread[key] = (key, lost)
            if had == "0" and not there:
                _drop(state, key)
            else:
                state.read[key] = f"{GONE} {len(there)}"


def _revision(of: object) -> str:
    return key_of(json.dumps([history_rules.VERSION, of]))


def _drop(state: State, key: str) -> None:
    state.read.pop(key, None)
    state.unread.pop(key, None)
    if key in state.alone:
        state.alone.remove(key)


# --- forgetting ----------------------------------------------------------------------------------------------------

# The app copies a thread as a link: its scheme, the environment, then the thread.
_LINK: Final = re.compile("t3-thread:" + r"//v2/[^/]+/")
# What names a source whose files are all gone.
_KEY: Final = re.compile(r"[0-9a-f]{12}")


def _note(table: dict[str, list[str]], name: str, others: Iterable[str]) -> bool:
    """Note what belongs to a source, and say whether that was new. What was noted once stays, also when nobody else knows
    of it any more."""
    if more := {key_of(other) for other in others} - {*table.get(key_of(name), [])}:
        table.setdefault(key_of(name), []).extend(sorted(more))
    return bool(more)


def _linked(state: State, threads: Mapping[str, Mapping[str, bool]]) -> list[set[str]]:
    """The groups of a session and its threads: those the state remembers, and those T3 has now, for whichever program."""
    found = [{key, *others} for key, others in state.links.items()]
    return found + [
        {*(key_of(f"{program}:{native}") for program in ("codex", "claude"))}
        | {*map(key_of, tids)}
        for native, tids in threads.items()
    ]


def _family(
    keys: Iterable[str],
    linked: Iterable[set[str]],
    helpers: Mapping[str, Sequence[str]],
) -> set[str]:
    """These sources with everything of the same conversation: a thread, its sessions, their other threads, and the
    helpers of all of them. A helper by itself takes nobody along."""
    found, size = set(keys), -1
    while found and len(found) != size:
        size = len(found)
        for group in linked:
            if not found.isdisjoint(group):
                found |= group
        found |= {k for k, above in helpers.items() if not found.isdisjoint(above)}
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
    names_ = (_LINK.sub("", thread.strip()) for thread in threads)
    keys = {name if _KEY.fullmatch(name) else key_of(name) for name in names_}
    sessions, children = history_t3.known_sessions(), history_t3.children()
    days = Days(config.root, config.zone)

    def found(state: State) -> tuple[set[str], list[Path]]:
        for child, parent in children.items():
            _note(state.helpers, child, [parent])
        family = _family(keys, _linked(state, sessions), state.helpers)
        there = days.walk()
        return family, [p for k in sorted(family) for p in there.get(k, {}).values()]

    if not apply:
        if (state := look(config)) is None:
            return Going([], [], [])
        redact = Redactor(Known(config.secrets, state.secrets))
        family, files = found(state)
        forks = {
            key_of(tid)
            for tid, parent in history_t3.children("fork").items()
            if key_of(parent) in family
        }
        there = days.walk()

        def names(of: Iterable[str]) -> list[str]:
            last = (there[key][max(there[key])] for key in of if key in there)
            return sorted(_name(days, path, redact) for path in last)

        return Going(files, names(family), names(forks - family))
    with _open(config) as (days, state):
        family, files = found(state)
        today = str(datetime.now(config.zone).date())
        # First the decision, then the files: from here on no answer has them, and a command that stops halfway is
        # completed by the next run.
        state.forgotten |= {key: state.forgotten.get(key, today) for key in family}
        for key in family:
            _drop(state, key)
        state.save()
        _tidy(config, days)
        days.forget(files)
        return Going(files, [], [])


def _name(days: Days, path: Path, redact: Redactor) -> str:
    try:
        doc = changed(days.read(path), redact)
    except Damaged:
        return path.name
    return f"{doc.about.get('project', '')} / {label(doc)}"
