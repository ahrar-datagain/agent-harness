"""What was said in T3, Codex and Claude, kept as plain text: one file per source and day.

`write` reads every source that changed since it was last read, the threads of T3 (`history_t3`) and the sessions that T3
does not know (`history_sessions`), and adds what its day files lack (`history_days`). `history_rules` says what counts as
said, and `history_known` what a secret is.

**One run goes through the changed sources twice.** First it only learns: the secrets they name, and what belongs together.
No text is kept in memory for that. What was learned is taken out of all files there are, and then put on the list of
known secrets. After that it reads again, and writes. So a value on the list stands in no file, wherever a run ends.

A source is noted as read after all it said is on the disk. A run that ends anywhere leaves the rest to the next one, which
does the same work again and changes nothing twice. The text does not promise to be complete: it says from which source it
comes, when it was read, and how many entries could not be understood.
"""

import json
import re
from collections import defaultdict
from collections.abc import (
    Callable,
    Collection,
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
from harness_core.files import ensure_private_dir
from harness_core.history_days import Damaged, Days, same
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
    again for it, and it is stored once all of them were."""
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
            if new_secrets:
                state.read = {}
            report = _Run(days, state, known, now, stop).whole(homes)
        except Exception as exc:
            code = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
            with suppress(HarnessError, OSError):
                state.run |= {"ended": stamp, "error": code}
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
        self.redact = Redactor(known)
        self.report = Report()
        self.here: set[str] = set()
        self.threads: dict[str, dict[str, bool]] = {}

    def whole(self, homes: Homes) -> Report:
        report, state, root = self.report, self.state, self.days.root
        try:
            for path in map(root.joinpath, state.damaged):
                # Somebody may have brought it back.
                if path.exists():
                    self._clean(path)
            self._better_rule()
            jobs = self._changed(homes)
            self._learn(jobs)
            self._write(jobs)
            self._gone()
        except _Stopped:
            report.stopped = True
        if not self.days.view(self.stop):
            report.stopped = True
        report.sources, report.written = len(self.here), self.days.written
        report.gone = sum(rev == GONE for rev in state.read.values())
        report.alone, report.unread = len(state.alone), dict(state.unread.values())
        report.damaged = sorted(str(p.relative_to(root)) for p in self.days.damaged)
        state.damaged = report.damaged
        return report

    def _pause(self) -> None:
        if self.stop():
            raise _Stopped

    # --- secrets --------------------------------------------------------------------------------------------------------

    def _doc(self, doc: Doc) -> Doc:
        return changed(doc, self.redact)

    def _clean(self, path: Path) -> bool:
        """Replace secrets in one file. One that something else changed is named and stays, and its source counts as not
        read until somebody has looked at it."""
        try:
            return self.days.change(path, self._doc)
        except Damaged:
            self.state.read.pop(path.stem[11:], None)
            return False

    def _protect(self, teachers: Collection[Path] = ()) -> None:
        """Take what was learned out of every file, and only then put it on the list. So the list has nothing that a file
        still has, and a run that ends in between learns it again. If files of ours are the ``teachers``, they come last."""
        while values := self.known.use():
            forms = [value.encode() for value in values]
            files = [p for days in self.days.walk().values() for p in days.values()]
            for path in sorted(files, key=lambda path: path in teachers):
                self._pause()
                if history_known.holds(path.read_bytes(), forms):
                    self.report.cleaned += self._clean(path)
            unread = self.state.unread
            unread |= {key: (self.redact(name), n) for key, (name, n) in unread.items()}
            self.report.learned += len(values)
        which = self.known.save()
        if which != self.state.secrets:
            self.state.secrets = which
            self.state.save()

    def _better_rule(self) -> None:
        """When the rule for secrets has changed, every file goes through it once, a month at a time: learn from all of its
        files, protect the whole text, then change them. A run that ends goes on with the next month."""
        state, version = self.state, history_known.VERSION
        if state.rule == version:
            return
        at, done = state.cleaning or ("", "")
        months: defaultdict[str, list[Path]] = defaultdict(list)
        for files in self.days.walk().values():
            for day, path in files.items():
                months[f"{day:%Y-%m}"].append(path)
        for month, paths in sorted(months.items()):
            if at == version and month <= done:
                continue
            held = set[Path]()
            for path in paths:
                self._pause()
                try:
                    doc = self.days.read(path)
                except Damaged:
                    state.read.pop(path.stem[11:], None)
                    continue
                if self._doc(doc) != doc:
                    held.add(path)
            self._protect(held)
            for path in sorted(held):
                self._pause()
                self.report.cleaned += self._clean(path)
            state.cleaning = version, month
            state.save()
        state.rule, state.cleaning = version, None
        state.save()

    # --- what has to be read ------------------------------------------------------------------------------------------

    def _changed(self, homes: Homes) -> list[_Job]:
        """Every source that is not as it was read. What was forgotten is removed here, with everything that belongs to it
        by now."""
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
        self._forget()
        return [job for job in jobs if state.read.get(job.key) != job.rev]

    def _forget(self) -> None:
        state = self.state
        found = _family(state.forgotten, _linked(state, self.threads), state.helpers)
        for key in found - state.forgotten.keys():
            state.forgotten[key] = str(self.now.date())
        files = self.days.walk()
        for key in state.forgotten.keys() & (files.keys() | state.read.keys()):
            self.days.forget(files.get(key, {}).values())
            _drop(state, key)

    def _read(self, jobs: Iterable[_Job]) -> Iterator[tuple[_Job, Said]]:
        """What the sources say now, without what was forgotten. One that is no longer there is left to the next run."""
        jobs = [job for job in jobs if job.key not in self.state.forgotten]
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
                continue
            job.alone = session.by_t3 and not job.threads
            fork = session.forked_from
            job.above = [*job.threads]
            if fork:
                job.above += (fork, *self.threads.get(fork.partition(":")[2], {}))
            _note(self.state.helpers, job.name, filter(None, (session.parent, fork)))
            yield job, session.said(job.source, self.days.zone, job.threads)

    # --- learning, then writing ---------------------------------------------------------------------------------------

    def _learn(self, jobs: Sequence[_Job]) -> None:
        for _, said in self._read(jobs):
            changed(said, self.redact)
        self._protect()
        # What belongs to something forgotten can show only now.
        self._forget()

    def _write(self, jobs: Sequence[_Job]) -> None:
        state, files = self.state, self.days.walk()
        for job, raw in self._read(jobs):
            # A source can have grown since it was learned from.
            while (said := changed(raw, self.redact)) and self.known.learning:
                self._protect()
            if job.above:
                told = self._told(files.get(key_of(above), {}) for above in job.above)
                said.entries = [e for e in said.entries if same(e) not in told]
            key = job.key
            try:
                files[key] = self.days.add(said, files.get(key, {}), self.now)
            except Damaged:
                # It is named in the report. The source is read again until somebody has looked at the file.
                state.read.pop(key, None)
                continue
            _drop(state, key)
            state.read[key] = job.rev
            if said.unread:
                state.unread[key] = (said.about["thread"], said.unread)
            if job.alone:
                state.alone.append(key)
            self.report.read += 1
            if self.report.read % _NOTED_AT_ONCE == 0:
                state.save()

    def _told(self, above: Iterable[Mapping[date, Path]]) -> set[tuple[str, str, str]]:
        """The pieces that stand in these texts: T3's thread of a session, or the session it was forked from."""
        found: set[tuple[str, str, str]] = set()
        for path in (path for files in above for path in files.values()):
            with suppress(Damaged):
                found.update(map(same, self.days.read(path).entries))
        return found

    def _gone(self) -> None:
        """A source that is no more: its text stays and says so."""
        state, files = self.state, self.days.walk()
        for key in state.read.keys() - self.here - files.keys():
            _drop(state, key)
        for key in files.keys() - self.here:
            if state.read.get(key) == GONE:
                continue
            self._pause()
            try:
                for path in files[key].values():
                    self.days.gone(path, self.now.date())
            except Damaged:
                continue
            state.read[key] = GONE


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


def _note(table: dict[str, list[str]], name: str, others: Iterable[str]) -> None:
    """Note what belongs to a source. What was noted once stays, also when nobody else knows of it any more."""
    if more := {key_of(other) for other in others} - {*table.get(key_of(name), [])}:
        table.setdefault(key_of(name), []).extend(sorted(more))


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
    keys = {key_of(_LINK.sub("", thread.strip())) for thread in threads}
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
        days.forget(files)
        return Going(files, [], [])


def _name(days: Days, path: Path, redact: Redactor) -> str:
    try:
        doc = changed(days.read(path), redact)
    except Damaged:
        return path.name
    return f"{doc.about.get('project', '')} / {label(doc)}"
