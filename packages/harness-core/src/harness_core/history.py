"""What was said in T3, Codex and Claude, kept as plain text: one file per source and day.

`write` reads every source that changed since it was last read, the threads of T3 (`history_t3`) and the sessions that T3
does not know (`history_sessions`), and writes its day files again (`history_days`). `history_rules` says what counts as
said, and `history_known` what a secret is.

**First learn, then write.** What was read is held in memory until the secrets in it are known, stored and replaced in all
text that is there. Only then it is written. So no secret that is known stands in any file, also not in the text of a
source that is long gone.

A source is noted as read after its files are on the disk. A run that ends anywhere leaves the rest to the next one, which
does the same work again and changes nothing twice. The text does not promise to be complete: it says from which source it
comes, when it was read, and how many entries could not be understood.
"""

import json
import re
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Final, NotRequired, TypedDict, cast

from harness_core import (
    history_known,
    history_rules,
    history_sessions,
    history_t3,
    history_views,
)
from harness_core.errors import HarnessError
from harness_core.files import atomic_write, ensure_private_dir, read_state
from harness_core.history_days import Damaged, Days
from harness_core.history_known import Known, Redactor
from harness_core.history_sessions import Homes, Source
from harness_core.history_state import Settings, State, look, settings
from harness_core.history_text import Said, changed, key_of

__all__ = ["BUSY", "Report", "forget", "write"]

# T3 or another run is at work. The same command succeeds a little later.
BUSY: Final = ("history_source_busy", "state_lock_busy")
# How many characters are held in memory at a time.
_PART: Final = 50_000_000
_SOURCES: Final = "sources.json"


class Row(TypedDict):
    """What was read of one source: its revision, the days it has files for, the keys of T3's threads for it, and of a
    helper the keys of the session it worked for and its threads."""

    rev: str
    days: list[str]
    links: list[str]
    under: NotRequired[list[str]]
    gone: NotRequired[bool]
    # A session that T3 ran and has no thread for. Nothing of it is written.
    alone: NotRequired[bool]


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
def _open(config: Settings) -> Generator[tuple[Days, State]]:
    """The folder and its state, for one that changes it. Nobody else does until this ends."""
    look(config)
    ensure_private_dir(config.root)
    days = Days(config.root, config.zone)
    with days.alone():
        state = look(config)
        if state is None:
            state = State(config.root / "state.json", config.zone.key)
            state.save()
        yield days, state


def _rows(root: Path) -> dict[str, Row]:
    """What was read so far. It only saves work: without it everything is read again."""
    with suppress(HarnessError, AttributeError, TypeError):
        found = cast(dict[str, Row], read_state(root / _SOURCES))
        if all({"rev", "days", "links"} <= row.keys() for row in found.values()):
            return found
    return {}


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
    again for it."""
    config = settings()
    now = (datetime.now(UTC) if now is None else now).astimezone(config.zone)
    with _open(config) as (days, state):
        stamp = now.astimezone(UTC).isoformat(timespec="seconds")
        good = {k: v for k, v in state.run.items() if k == "good"}
        state.run = {**good, "began": stamp, "ended": None, "error": None}
        state.save()
        try:
            run = _Run(config, days, state, now, stop, new_secrets)
            report = run.whole(homes)
        except Exception as exc:
            code = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
            with suppress(HarnessError, OSError):
                state.run |= {"ended": stamp, "error": code}
                state.save()
            raise
        counts = {
            k: v for k, v in asdict(report).items() if k not in ("unread", "damaged")
        }
        state.run |= {**counts, "ended": stamp} | (
            {} if report.stopped else {"good": stamp}
        )
        state.damaged = report.damaged
        state.save()
        return report


class _Stopped(Exception):
    pass


@dataclass(slots=True)
class _Job:
    """One source to read. ``threads`` are T3's threads for a session, and ``above`` all texts that can hold a piece of it
    under the same id."""

    name: str
    row: Row
    source: Source | None = None
    threads: list[str] = field(default_factory=list[str])
    above: list[str] = field(default_factory=list[str])
    said: Said | None = None


class _Run:
    def __init__(
        self,
        config: Settings,
        days: Days,
        state: State,
        now: datetime,
        stop: Callable[[], bool],
        new_secrets: bool,
    ) -> None:
        self.days, self.state, self.now, self.stop = days, state, now, stop
        self.rows = {} if new_secrets else _rows(config.root)
        if new_secrets:
            try:
                Known(config.secrets)
            except HarnessError:
                config.secrets.replace(config.secrets.with_suffix(".lost"))
            # First that everything has to be read again: a run that ends early must not leave a list with gaps.
            state.secrets = None
            self._save()
        self.known = Known(config.secrets, state.secrets)
        self.redact = Redactor(self.known)
        self.report = Report()
        self.here: set[str] = set()
        self.threads: dict[str, dict[str, bool]] = {}

    def whole(self, homes: Homes) -> Report:
        try:
            jobs = self._changed(homes)
            batch: list[_Job] = []
            size = 0
            for job in self._read(jobs):
                batch.append(job)
                size += job.said.size() if job.said else 0
                if size > _PART:
                    self._store(batch)
                    batch, size = [], 0
            self._store(batch)
            if not self.report.stopped:
                self._gone()
        except _Stopped:
            self.report.stopped = True
        if not history_views.build(self.days, self.stop):
            self.report.stopped = True
        self._save()
        report = self.report
        report.sources, report.written = len(self.here), self.days.written
        report.gone = sum(row.get("gone", False) for row in self.rows.values())
        report.alone = sum(row.get("alone", False) for row in self.rows.values())
        report.unread = dict(self.state.unread.values())
        root = self.days.root
        report.damaged = sorted(str(p.relative_to(root)) for p in self.days.damaged)
        return report

    def _pause(self) -> None:
        if self.stop():
            raise _Stopped

    def _save(self) -> None:
        atomic_write(self.days.root / _SOURCES, json.dumps(self.rows).encode())
        self.state.save()

    # --- secrets --------------------------------------------------------------------------------------------------------

    def _adopt(self) -> None:
        """Store what was learned, and replace it in all text there is, with what a run before this one had no time for. The
        state says so only after that. Every run comes by here before it writes, also one with nothing to write."""
        while True:
            values = self.known.adopt()
            mark, state = self.known.mark(), self.state
            before = self.known.mark(mark.values - len(values))
            ruled = state.rule == history_known.VERSION
            if ruled and state.secrets == mark:
                return
            self.report.learned += len(values)
            self._clean(values if ruled and state.secrets == before else None)
            state.secrets, state.rule = mark, history_known.VERSION
            state.save()

    def _clean(self, values: Iterable[str] | None) -> None:
        """Replace secrets in all files that can hold one of ``values``, or in all, and in the names the state holds."""
        unread = self.state.unread
        unread |= {key: (self.redact(name), n) for key, (name, n) in unread.items()}
        forms = None if values is None else [v.encode() for v in values]
        for files in self.days.walk().values():
            for day, path in files.items():
                self._pause()
                if forms is None or history_known.holds(path.read_bytes(), forms):
                    self.report.cleaned += self.days.clean(path, day, self.redact)

    # --- what has to be read ------------------------------------------------------------------------------------------

    def _changed(self, homes: Homes) -> list[_Job]:
        """Every source that is not as it was read. What was forgotten is removed here, with everything that T3 has linked
        to it since."""
        self.threads = history_t3.known_sessions()
        jobs = {
            key_of(tid): _Job(tid, _row(revision))
            for tid, revision in history_t3.revisions().items()
        }
        for sid, source in history_sessions.sources(homes).items():
            links = self.threads.get(source.native, {})
            keys = sorted(map(key_of, links))
            row = _row([history_sessions.mark(source), sorted(links.items())])
            if "/" in sid:
                row["under"] = [key_of(f"claude:{source.native}"), *keys]
            else:
                row["links"] = keys
            live = [tid for tid, deleted in links.items() if not deleted]
            if links and not live:
                # Somebody deleted its thread in T3, and nobody wants it back.
                self.here.add(key_of(sid))
            else:
                jobs[key_of(sid)] = _Job(sid, row, source, live)
        rows = self.rows | {key: job.row for key, job in jobs.items()}
        for key in _family(self.state.forgotten, self.threads, rows):
            self.state.forgotten.setdefault(key, str(self.now.date()))
        files = self.days.walk()
        self._forget(files)
        self.here |= jobs.keys()
        return [
            job
            for key, job in jobs.items()
            if key not in self.state.forgotten
            and not self._read_before(key, job.row, files.get(key, {}))
        ]

    def _read_before(self, key: str, row: Row, files: Mapping[date, Path]) -> bool:
        old = self.rows.get(key)
        if old is None or old["rev"] != row["rev"] or old.get("gone"):
            return False
        return set(old["days"]) <= {str(day) for day in files}

    def _forget(self, files: dict[str, dict[date, Path]]) -> None:
        for key in self.state.forgotten.keys() & (files.keys() | self.rows.keys()):
            self.days.forget(files.pop(key, {}).values())
            self.rows.pop(key, None)
            self.state.unread.pop(key, None)

    # --- reading and writing --------------------------------------------------------------------------------------------

    def _read(self, jobs: Sequence[_Job]) -> Iterator[_Job]:
        threads = {job.name: job for job in jobs if job.source is None}
        for group in history_t3.batches(threads):
            if self.stop():
                self.report.stopped = True
                return
            for tid, said in history_t3.read(group, self.days.zone).items():
                threads[tid].said = said
                yield threads[tid]
        for job in jobs:
            if job.source is None:
                continue
            if self.stop():
                self.report.stopped = True
                return
            session = history_sessions.read(job.source)
            if session.by_t3 and not job.threads:
                job.row["alone"] = True
            above, fork = [*job.threads], session.forked_from
            if fork:
                above += (fork, *self.threads.get(fork.partition(":")[2], {}))
            job.above = [*map(key_of, above)]
            job.said = session.said(job.source, self.days.zone, job.threads)
            yield job

    def _store(self, batch: Sequence[_Job]) -> None:
        """Learn from all of it, then write all of it."""

        def protect(by: Callable[[str], str]) -> None:
            for job in batch:
                assert job.said
                job.said = changed(job.said, by)

        protect(self.redact.named)
        while True:
            self._adopt()
            protect(self.redact.rest)
            # The note for one can show another.
            if not self.known.learning:
                break
        files = self.days.walk()
        for job in batch:
            said = job.said
            assert said
            if said.entries and job.above:
                told = self._keys(files.get(above, {}) for above in job.above)
                said = replace(
                    said, entries=[e for e in said.entries if e.key not in told]
                )
            key = key_of(job.name)
            files[key] = self.days.put(said, files.get(key, {}), self.now)
            self.rows[key] = {**job.row, "days": [str(day) for day in files[key]]}
            self.state.unread.pop(key, None)
            if said.unread:
                self.state.unread[key] = (said.about["thread"], said.unread)
            self.report.read += 1
        self._save()

    def _keys(self, above: Iterable[Mapping[date, Path]]) -> set[str]:
        """The pieces that stand in these texts: T3's thread of a session, or the session it was forked from."""
        found: set[str] = set()
        for files in above:
            for day, path in files.items():
                with suppress(Damaged):
                    found.update(e.key for e in self.days.read(path, day).entries)
        return found

    def _gone(self) -> None:
        """A source that is no more: its text stays and says so."""
        files = self.days.walk()
        for key in files.keys() - self.here:
            row = self.rows.get(key) or _row(None)
            if not row.get("gone"):
                self._pause()
                for day, path in files[key].items():
                    self.days.gone(path, day, self.now.date())
                self.rows[key] = {**row, "gone": True}
        for key in self.rows.keys() - self.here - files.keys():
            del self.rows[key]
            self.state.unread.pop(key, None)


def _row(revision: object) -> Row:
    rev = key_of(json.dumps([history_rules.VERSION, revision]))
    return Row(rev=rev, days=[], links=[])


# --- forgetting ----------------------------------------------------------------------------------------------------

# The app copies a thread as a link: its scheme, the environment, then the thread.
_LINK: Final = re.compile("t3-thread:" + r"//v2/[^/]+/")


def _family(
    keys: Iterable[str],
    threads: Mapping[str, Mapping[str, bool]],
    rows: Mapping[str, Row],
) -> set[str]:
    """These sources with everything of the same conversation: a thread, its sessions, their other threads, and the
    helpers of all of them. T3's links count, and those it had when a session was read."""
    groups = [
        {
            key_of(f"codex:{native}"),
            key_of(f"claude:{native}"),
            *map(key_of, tids),
        }
        for native, tids in threads.items()
    ]
    groups += [{key, *row["links"]} for key, row in rows.items() if row["links"]]
    found, size = set(keys), -1
    while found and len(found) != size:
        size = len(found)
        for group in groups:
            if not found.isdisjoint(group):
                found |= group
    found |= {
        k for k, row in rows.items() if not found.isdisjoint(row.get("under", []))
    }
    return found


def forget(threads: Sequence[str], *, apply: bool) -> list[Path]:
    """Remove the text of threads or sessions from every day, and never write it again. Everything of the same
    conversation goes with it, also what T3 links to it later. A source can be forgotten before anything of it was
    written. Without ``apply`` only name the files."""
    config = settings()
    names = {key_of(_LINK.sub("", thread.strip())) for thread in threads}
    links = history_t3.known_sessions()

    def found(days: Days) -> tuple[dict[str, Row], set[str], list[Path]]:
        rows, there = _rows(config.root), days.walk()
        keys = _family(names, links, rows)
        return rows, keys, [p for k in sorted(keys) for p in there.get(k, {}).values()]

    if not apply:
        there = look(config) is not None
        return found(Days(config.root, config.zone))[2] if there else []
    with _open(config) as (days, state):
        rows, keys, files = found(days)
        today = str(datetime.now(config.zone).date())
        # First the decision, then the files: a command that stops halfway is completed by the next run.
        state.forgotten |= {key: state.forgotten.get(key, today) for key in keys}
        state.unread = {k: v for k, v in state.unread.items() if k not in keys}
        state.save()
        days.forget(files)
        rows = {key: row for key, row in rows.items() if key not in keys}
        atomic_write(config.root / _SOURCES, json.dumps(rows).encode())
        history_views.build(days)
        return files
