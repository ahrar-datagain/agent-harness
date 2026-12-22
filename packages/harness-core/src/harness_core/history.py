"""What was said, kept as plain text: one file per thread and day, and one per day with only the owner's words.

T3 keeps every message in one large database beside command output that is many times larger. `write` brings the text to
what the sources hold now: the threads of T3 (`history_t3`), and the sessions and typed prompts outside it
(`history_sessions`). It takes the messages, the questions put to the owner with their answers, approvals with their
outcome, plans, and reports that exist nowhere else. `history_rules` says what stays out. `find` searches the files.

One idea decides what a run does: **each source has one revision, and the inventory says which revision is in the text.**
A source with another revision is read again as a whole. No total, no date and no length stands for "done". The entry is
written last (`history_store`), so what is not finished is work for the next run. The revision holds everything that can
change the text of a source, the version of our own rules included.

What a source no longer has stays in the text. Nothing is skipped in silence: a source that cannot be read, a kind of item
that this version does not know and a message still being written are named by every run until that has changed.

Because all of this rests on revisions, `check` does not trust them. It reads sources again and compares each piece with
the digest of what was written. Each nightly run does that for one hundredth of all sources, in turn.
"""

import json
import os
import re
import shutil
import subprocess
import tomllib
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Hashable, Iterable, Iterator, Sequence
from compression import zstd
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from zoneinfo import ZoneInfo

from harness_core import history_rules, history_sessions, history_t3, paths
from harness_core.errors import HarnessError, os_error
from harness_core.files import (
    JSON,
    ensure_private_dir,
    exclusive_lock,
    lock_is_held,
    read_state,
    update_state,
)
from harness_core.history_known import Known
from harness_core.history_rules import Redactor
from harness_core.history_sessions import File, Homes, Session, Typed
from harness_core.history_store import (
    OWNER_FILE,
    Inventory,
    Store,
    Unreadable,
    folder_of,
    read_list,
)
from harness_core.history_text import (
    Doc,
    Entry,
    Said,
    clean,
    clock_of,
    key_of,
    line_of,
    parse,
    project_of,
)

__all__ = [
    "BUSY",
    "CONTENT_NOTE",
    "OWNER_FILE",
    "Hit",
    "Page",
    "Report",
    "Settings",
    "at_work",
    "find",
    "forget",
    "record",
    "settings",
    "status",
    "write",
]

# T3 or another run is at work. The same command succeeds a little later.
BUSY: Final = ("history_source_busy", "state_lock_busy")
CONTENT_NOTE: Final = (
    "This text may hold client data, and passwords somebody typed in a sentence. "
    "Use it here. Do not copy it into tickets, commits, pages or messages."
)
_STATE: Final = "state.json"
# The keyed fingerprints of secrets. This file is never copied, not even into a backup of the text.
_PRINTS: Final = "fingerprints.json"
# The form of the lists, the inventory and the state. A folder of another form is not touched.
_FORM: Final = 2
_BY_T3: Final = "run by T3"
_OUTSIDE: Final = ("codex:", "claude:")
_THREAD, _PROMPTS, _LINES = "t3:", "prompts:", "lines:"
_AT_ONCE: Final = 50
_CHECKED_EACH_NIGHT: Final = 100


# --- settings ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Settings:
    root: Path
    zone: ZoneInfo
    # The project whose lead hears of a failed night, and the hour of the nightly run in the owner's zone.
    report_to: Path | None = None
    nightly: time = time(6)


def settings() -> Settings:
    """`history.toml` in the harness's configuration folder. `time_zone` is required, because it decides where a day
    ends and cannot change once text exists. `dir`, `report_to` and `nightly` are optional."""
    where = paths.resolve()
    file = where.history_toml
    try:
        doc = tomllib.loads(file.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        doc = {}
    except OSError as exc:
        raise os_error("history_config", exc, paths=[file]) from None
    except ValueError:
        raise HarnessError("history_config_invalid", paths=[file]) from None
    name = doc.pop("time_zone", None)
    folder = doc.pop("dir", None)
    project, hour = doc.pop("report_to", None), doc.pop("nightly", "06:00")
    if name is None:
        raise HarnessError("history_zone_unset", paths=[file])
    root = where.state / "history"
    try:
        if doc or not isinstance(name, str):
            raise ValueError
        zone = ZoneInfo(name)
        if folder is not None:
            root = Path(folder).expanduser()
            if not root.is_absolute():
                raise ValueError
        report_to = None if project is None else Path(project).expanduser()
        if report_to is not None and not report_to.is_absolute():
            raise ValueError
        if not re.fullmatch(r"\d\d:\d\d", hour):
            raise ValueError
        nightly = time.fromisoformat(hour)
    except OSError, TypeError, ValueError, KeyError, RuntimeError:
        raise HarnessError("history_config_invalid", paths=[file]) from None
    return Settings(root, zone, report_to, nightly)


# --- the outcome ---------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class Report:
    # Threads of T3, session files and lists of prompts: all there are, those read in this run, and those not reached.
    sources: int = 0
    read: int = 0
    left: int = 0
    stopped: bool = False
    # Sources whose present revision is not in the text when the run ends, and nothing named says why. Read from the
    # disk, not remembered.
    behind: int = 0
    pieces: int = 0
    written: int = 0
    # Pieces that only the text still has. They stay in it.
    gone: int = 0
    # Of all sources, not only of those read now: messages still being written, and what cannot be read or understood.
    unfinished: int = 0
    broken_rows: int = 0
    unknown: dict[str, int] = field(default_factory=dict[str, int])
    unreadable: list[Path] = field(default_factory=list[Path])
    secrets: dict[str, int] = field(default_factory=dict[str, int])
    # Secrets that became known now, and the older pieces and days in which they were replaced.
    learned: int = 0
    cleaned: int = 0
    cleaned_days: int = 0
    # Sources compared piece by piece, and those whose text was not what their revision promised.
    checked: int = 0
    wrong: list[str] = field(default_factory=list[str])
    # What became of each session file, and of each typed prompt that this run looked at.
    sessions: Counter[str] = field(default_factory=Counter[str])
    prompts: Counter[str] = field(default_factory=Counter[str])

    @property
    def whole(self) -> bool:
        """The text has everything the sources hold, apart from what is named as unreadable or unknown."""
        return not (self.stopped or self.behind)

    @property
    def ok(self) -> bool:
        return self.whole and not self.odd

    @property
    def odd(self) -> bool:
        """Something needs a look. A run that was asked to stop is not odd for that."""
        named = self.unreadable or self.broken_rows or self.unknown or self.wrong
        return bool(named or (self.behind and not self.stopped))


def _state(root: Path) -> dict[str, Any]:
    state = read_state(root / _STATE)
    if not isinstance(state, dict):
        raise HarnessError("history_state_invalid", paths=[root / _STATE])
    return cast(dict[str, Any], state)


def _update(root: Path, **values: JSON) -> None:
    def merge(old: JSON) -> JSON:
        return {**cast(dict[str, JSON], old), **values}

    update_state(root / _STATE, merge)


def _claim(config: Settings) -> dict[str, Any]:
    """The state of our folder. A folder that holds something else is refused before its permissions are touched."""
    root = config.root
    if root.is_dir() and not (root / _STATE).exists():
        if any(not path.name.startswith(".") for path in root.iterdir()):
            raise HarnessError("history_dir_not_empty", paths=[root])
    ensure_private_dir(root)
    state = _state(root)
    if state.get("zone", config.zone.key) != config.zone.key:
        raise HarnessError("history_zone_changed", paths=[root])
    if state.get("form", _FORM) != _FORM or ("zone" in state and "form" not in state):
        raise HarnessError("history_form_changed", paths=[root])
    if "zone" not in state:
        _update(root, zone=config.zone.key, form=_FORM)
    return state


def record(config: Settings) -> dict[str, Any]:
    """What the runs wrote down about themselves, or nothing before the first one."""
    return _state(config.root) if config.root.is_dir() else {}


def at_work(config: Settings) -> bool:
    """Whether a run holds the folder at this moment. A session that may only read can ask too."""
    return lock_is_held(config.root / ".lock")


# --- a run ---------------------------------------------------------------------------------------------------------


def write(
    *,
    now: datetime | None = None,
    since: date | None = None,
    homes: Homes | None = None,
    stop: Callable[[], bool] = lambda: False,
    check: int = _CHECKED_EACH_NIGHT,
) -> Report:
    """Bring the text to what T3 holds now, and the sessions in ``homes`` that T3 did not run. ``since`` reads every
    source again whose text reaches that day. ``stop`` is asked between two short steps. The next run does the rest.

    At the end one of ``check`` parts of all sources is compared piece by piece, in turn. 1 compares everything."""
    config = settings()
    now = datetime.now(UTC) if now is None else now
    if since is not None and since > now.astimezone(config.zone).date():
        raise HarnessError("history_since_invalid")
    _claim(config)
    # A look at whether a run is at work holds the lock for an instant.
    with exclusive_lock(config.root / ".lock", timeout_s=2):
        number = _next(_state(config.root))
        stamp = now.astimezone(UTC).isoformat(timespec="seconds")
        _update(config.root, run=number, started=stamp)
        try:
            report = _Run(config, number, since, stop).whole(homes, check)
        except Exception as exc:
            _failed(config.root, number, stamp, exc)
            raise
        _ended(config.root, number, stamp, report)
        return report


def _next(state: dict[str, Any]) -> int:
    """The number of this run. It is higher than any in the record, whatever happened to the record."""
    found = [state.get("run")]
    for name in ("last", "failed", "good"):
        run: object = state.get(name)
        found.append(
            cast(dict[str, Any], run).get("run") if isinstance(run, dict) else 0
        )
    return max(n for n in (0, *found) if type(n) is int) + 1


def _failed(root: Path, number: int, stamp: str, exc: Exception) -> None:
    """Keep the reason. If even that cannot be written, the start without an end tells of it."""
    code = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    with suppress(HarnessError, OSError):
        _update(root, failed={"run": number, "at": stamp, "code": code})


def _ended(root: Path, number: int, stamp: str, report: Report) -> None:
    last: dict[str, JSON] = {
        "run": number,
        "at": stamp,
        "whole": report.whole,
        "stopped": report.stopped,
        "sources": report.sources,
        "read": report.read,
        "left": report.left,
        "behind": report.behind,
        "pieces": report.pieces,
        "written": report.written,
        "gone": report.gone,
        "unfinished": report.unfinished,
        "broken_rows": report.broken_rows,
        "unknown": cast(JSON, report.unknown),
        "unreadable": len(report.unreadable),
        "checked": report.checked,
        "wrong": len(report.wrong),
        "sessions": dict(report.sessions),
    }
    good: dict[str, JSON] = (
        {"good": {"run": number, "at": stamp}} if report.whole else {}
    )
    # An earlier failure is over, whatever its record says.
    _update(root, last=last, failed=None, **good)


class _Run:
    """One run over all sources: T3 first, then what was said outside, because that is compared with T3's text."""

    def __init__(
        self,
        config: Settings,
        number: int,
        since: date | None,
        stop: Callable[[], bool],
    ) -> None:
        self.config, self.number, self.stop = config, number, stop
        self.since = str(since) if since else None
        self.report, self.secrets = Report(), Known(config.root / _PRINTS)
        self.redact = Redactor(self.secrets)
        self.store = Store(config.root, config.zone, self.redact)
        self.inventory = Inventory(config.root)
        self.forgotten = set(cast(list[str], _state(config.root).get("forgotten", [])))
        # The revision each source must have in the inventory when the run ends, and those that are named for a reason.
        self.wanted: dict[str, dict[str, Any]] = {}
        self.named: set[str] = set()
        self.known: dict[str, dict[str, bool]] = {}
        self.counted: dict[str, int] = {}
        self.files: dict[str, File] = {}
        self.typed: dict[str, list[Typed]] = {}
        self.waiting: list[tuple[Said, str, dict[str, Any]]] = []

    def whole(self, homes: Homes | None, turns: int) -> Report:
        report, store = self.report, self.store
        store.recover()
        # A run that ended early left older text with secrets that were known by then.
        done = not self.secrets.pending or self._clean(None)
        if self.secrets.pending and done:
            self.secrets.done()
        self.counted = store.counted()
        threads = self._changed_threads()
        self._threads(threads)
        if homes is not None and not report.stopped:
            self.known = history_t3.known_sessions()
            self._sessions(homes)
        if not report.stopped:
            self._catch_up(done)
        if not report.stopped:
            secrets, self.redact.counts = self.redact.counts, Counter()
            self.check(self.number % turns, turns)
            self.redact.counts = secrets
        store.close()
        report.unreadable = list(dict.fromkeys((*report.unreadable, *store.unreadable)))
        report.pieces, report.written = store.pieces, store.written
        report.gone, report.secrets = store.gone, dict(self.redact.counts)
        report.cleaned, report.cleaned_days = store.cleaned, len(store.cleaned_days)
        # The run's own word is no proof. Ask the disk which revisions are in the text.
        self._save()
        stored = Inventory(self.config.root)
        report.sources = len(self.wanted)
        report.behind = sum(
            name not in self.named and not _agrees(stored.entries.get(name), want)
            for name, want in self.wanted.items()
        )
        report.unfinished = stored.total("open")
        report.broken_rows = stored.total("broken")
        unknown = Counter[str]()
        for entry in stored.entries.values():
            unknown.update(cast(dict[str, int], entry.get("unknown", {})))
        report.unknown = dict(unknown)
        return report

    def _done(self, name: str, want: dict[str, Any], key: str = "") -> bool:
        """Whether this revision is in the text. Remembers that it has to be, and notices files that were removed."""
        self.wanted[name] = want
        entry = self.inventory.entries.get(name)
        if entry is None or not _agrees(entry, want):
            return False
        if self.since and entry.get("day", "") >= self.since:
            return False
        return not key or self.counted.get(key, 0) >= entry.get("files", 0)

    def _save(self) -> None:
        # A source that is done is not read again, so what it taught has to be on the disk before that is.
        self.secrets.keep()
        self.inventory.save()

    def _catch_up(self, done: bool) -> None:
        """Hold older text against what is known by now: the rule, for texts whose source is gone, and the secrets that
        this run has seen named for the first time. ``done`` says that none known before is left in any text."""
        for name, entry in self.inventory.entries.items():
            if "gone" in entry and entry.get("files"):
                if entry["rules"] != history_rules.VERSION:
                    if self.stop():
                        self.report.stopped = True
                        return
                    who = entry.get("id") or name.removeprefix(_THREAD)
                    if self.store.clean(key_of(who)):
                        entry["rules"] = history_rules.VERSION
        self._save()
        values = self.secrets.adopt()
        self.report.learned = len(values)
        if values and self._clean(values) and done:
            self.secrets.done()

    def _clean(self, values: Iterable[str] | None) -> bool:
        """Replace secrets in all texts written before that can hold one of ``values``, or in all. Returns whether none
        was left out."""
        whole = True
        for key in self.store.holding(values):
            if self.stop():
                self.report.stopped = True
                return False
            whole = self.store.clean(key) and whole
        return whole

    def _gone(self, start: str | tuple[str, ...], there: Iterable[str]) -> None:
        """Mark the sources that are no more. Their text stays, and there is nothing to do for them."""
        there = set(there)
        for name, entry in self.inventory.entries.items():
            if name.startswith(start):
                if name in there:
                    entry.pop("gone", None)
                else:
                    entry["gone"] = True

    # --- T3 ---------------------------------------------------------------------------------------------------------

    def _changed_threads(self) -> list[str]:
        found = history_t3.revisions()
        work: list[str] = []
        for tid, revision in found.items():
            if (key := key_of(tid)) not in self.forgotten:
                if not self._done(_THREAD + tid, _wanted(revision), key):
                    work.append(tid)
        self._gone(_THREAD, (_THREAD + tid for tid in found))
        return work

    def _threads(self, work: list[str]) -> None:
        done = 0
        for group in history_t3.batches(work):
            if self.stop():
                self.report.stopped, self.report.left = True, len(work) - done
                return
            done += len(group)
            found = history_t3.read(group, self._names(group), self.config.zone)
            for tid in group:
                if tid not in found:
                    # Deleted since the revisions were read. The next run marks it.
                    del self.wanted[_THREAD + tid]
            for thread in found.values():
                thread.said.protect(self.redact)
            placed = self.store.put([thread.said for thread in found.values()])
            self.named |= {_THREAD + tid for tid in found.keys() - placed.keys()}
            for tid, place in placed.items():
                name = _THREAD + tid
                self.inventory.entries[name] = {
                    **self.wanted[name],
                    **_facts(found[tid].said),
                    "names": found[tid].names,
                    "files": place.files,
                    "day": place.day,
                }
            self._save()
            self.report.read += len(found)

    def _names(self, group: Sequence[str]) -> dict[str, int]:
        """From which row on the names of changed files are new. Another rule or a removed file needs all of them."""
        rows: dict[str, int] = {}
        for tid in group:
            entry = self.inventory.entries.get(_THREAD + tid, {})
            same_rule = entry.get("rules") == history_rules.VERSION
            # In a restored store the numbers of rows are given out again.
            number = self.wanted[_THREAD + tid]["revision"][0]
            if (
                same_rule
                and self.counted.get(key_of(tid), 0) >= entry["files"]
                and number >= entry["revision"][0]
            ):
                rows[tid] = entry["names"]
        return rows

    # --- outside T3 -------------------------------------------------------------------------------------------------

    def _sessions(self, homes: Homes) -> None:
        self.typed, broken = history_sessions.prompts(homes)
        for path, count in broken.items():
            self.inventory.entries[f"{_LINES}{path}"] = {"broken": count}
        self.files = {str(file.path): file for file in history_sessions.files(homes)}
        self._gone("/", self.files)
        typed, files = self.typed, list(self.files.values())
        # Sessions whose own file accounts for their prompts, also if it could not be read, or was and is gone now.
        taken = {
            entry["id"]
            for entry in self.inventory.entries.values()
            if entry.get("gone")
            and entry.get("prompts")
            == history_sessions.digest_of(typed.get(entry.get("id", ""), []))
        }
        for n, file in enumerate(files):
            if self.stop():
                self.report.stopped, self.report.left = True, len(files) - n
                self._flush()
                return
            if self._session(file, typed.get(file.id, [])):
                taken.add(file.id)
        for sid in sorted(typed.keys() - taken):
            native = typed[sid][0].native
            want = self._revision(native, typed[sid])
            if not self._done(_PROMPTS + sid, want, key_of(sid)):
                self.report.read += 1
                self._take(Session(sid, native), typed[sid], _PROMPTS + sid, want)
        self._flush()

    def _revision(self, native: str, prompts: Sequence[Typed]) -> dict[str, Any]:
        """What the text of a session depends on beside its file: its prompts, T3's text of it, and our rules."""
        links = [
            (tid, gone, self.wanted.get(_THREAD + tid, {}).get("revision"))
            for tid, gone in sorted(self.known.get(native, {}).items())
        ]
        return {
            "links": key_of(json.dumps(links)),
            "prompts": history_sessions.digest_of(prompts),
            "rules": history_rules.VERSION,
        }

    def _session(self, file: File, prompts: Sequence[Typed]) -> bool:
        """Read one file if it has changed. Returns whether it accounts for the prompts of its session."""
        mark = history_sessions.mark(file)
        if mark is None:
            return False
        name = str(file.path)
        done = self.inventory.entries.get(name, {})
        mine = {**mark, "is": _BY_T3, "who": history_rules.T3_VERSION}
        if done.get("is") == _BY_T3 and self._done(name, mine):
            self.report.sessions[_BY_T3] += 1
            return False
        want = {**mark, **self._revision(file.native, prompts)}
        if done.get("is") != _BY_T3 and self._done(name, want, key_of(file.id)):
            self.report.sessions[done["is"]] += 1
            return True
        self.wanted[name] = want
        self.report.read += 1
        try:
            if (rest := history_sessions.by_t3(file, mark, done)) is not None:
                self.wanted[name] = mine
                self.inventory.entries[name] = {**mine, **rest, "id": file.id}
                self.report.sessions[_BY_T3] += 1
                return False
            session = history_sessions.read(file)
        except OSError, ValueError, EOFError, LookupError, TypeError, zstd.ZstdError:
            self.report.sessions["unreadable"] += 1
            self.report.unreadable.append(file.path)
            self.named.add(name)
            return True
        self._take(session, prompts, name, want)
        return True

    def _take(
        self,
        session: Session,
        prompts: Sequence[Typed],
        name: str,
        want: dict[str, Any],
    ) -> None:
        """Make the text of one session, and write it together with a few others."""
        said, outcome = self._said(session, prompts)
        entry = {**want, "is": outcome, "id": session.id}
        if said is None:
            if outcome == "unreadable":
                self.named.add(name)
            else:
                self.inventory.entries[name] = entry
            self.report.sessions[outcome] += name.startswith("/")
            return
        self.waiting.append((said, name, {**entry, **_facts(said)}))
        if len(self.waiting) == _AT_ONCE:
            self._flush()

    def _flush(self) -> None:
        placed = self.store.put([said for said, *_ in self.waiting])
        for said, name, entry in self.waiting:
            if (place := placed.get(said.name)) is None:
                self.named.add(name)
            else:
                self.inventory.entries[name] = {
                    **entry,
                    "files": place.files,
                    "day": place.day,
                }
            if name.startswith("/"):
                self.report.sessions[entry["is"] if place else "unreadable"] += 1
        self.waiting.clear()
        self._save()

    def _said(
        self, session: Session, prompts: Sequence[Typed]
    ) -> tuple[Said | None, str]:
        """The session cut into the owner's days, without the messages that T3's text or the session above it has."""
        threads = self.known.get(session.native, {})
        if any(key_of(n) in self.forgotten for n in (session.id, *threads)):
            return None, "forgotten"
        if threads and all(threads.values()):
            return None, "deleted in T3"
        if session.forked_from in {said.name for said, *_ in self.waiting}:
            self._flush()
        try:
            listed = read_list(self.config.root, key_of(session.id))
            rows = [
                row
                for tid, gone in threads.items()
                if not gone
                for row in _rows(read_list(self.config.root, key_of(tid)))
            ]
            above = {
                (row["id"].removeprefix(f"{session.forked_from}:"), row["digest"])
                for row in _rows(
                    read_list(self.config.root, key_of(session.forked_from))
                    if session.forked_from
                    else {}
                )
            }
        except Unreadable as exc:
            self.report.unreadable.append(exc.path)
            return None, "unreadable"
        alone = not session.pieces
        counts, copies = history_sessions.join(session, prompts)
        said = self._cut(session, threads, listed if alone else {})
        said.proved |= {key_of(f"{session.id}:{origin}") for origin in copies}
        said.protect(self.redact)
        # The session's file is gone or never was. What it said is in the text, and a prompt can be a copy of it.
        kept = [row for row in _rows(listed) if alone and row["kind"] != "prompt"]
        same = _drop_copies(said, rows, above, kept)
        entries = [e for day in said.days.values() for e in day.entries]
        counts["same as a message"] += same["prompt"]
        counts["written"] += sum(e.kind == "prompt" for e in entries)
        self.report.prompts.update(+counts)
        if entries:
            return said, "written"
        return said, "in T3 word for word" if same else "nothing said"

    def _cut(
        self, session: Session, threads: Iterable[str], listed: dict[str, Any]
    ) -> Said:
        first = next((p.text for p in session.pieces if p.who != "Agent"), "")
        first = first.strip().partition("\n")[0]
        about = {
            "project": project_of(session.folder),
            "thread": session.id,
            "parent": session.parent,
            "t3 thread": ", ".join(sorted(threads)),
            "agent": session.agent,
        }
        said = Said(
            session.id,
            line_of(session.title or first) or "untitled",
            {k: v for k, v in about.items() if v},
        )
        if listed:
            # Prompts alone know less about the session than the file knew that is gone.
            said.title, said.about = listed["title"], listed["about"]
        said.broken, said.unknown = session.broken, session.unknown

        def local(at: str) -> datetime:
            return datetime.fromisoformat(at).astimezone(self.config.zone)

        for piece in sorted(session.pieces, key=lambda p: p.at):
            when, origin = local(piece.at), f"{session.id}:{piece.origin}"
            entry = Entry(key_of(origin), when, piece.who, clean(piece.text))
            entry.kind, entry.origin = piece.kind, origin
            said.day(when.date()).entries.append(entry)
        for at, name in session.files:
            said.day(local(at).date()).files.add(name)
        for (minute, why), n in session.left_out.items():
            said.day(local(f"{minute}:00Z").date()).left_out[why] += n
        return said

    # --- the counter-proof -------------------------------------------------------------------------------------------

    def check(self, turn: int, turns: int) -> None:
        """Read some sources again although their revision is in the text, and compare every piece. All texts among them
        are compared with their lists, also those whose source is gone. What is wrong is named and written again."""
        entries = self.inventory.entries
        names = [n for n in sorted(entries) if int(key_of(n), 16) % turns == turn]
        same = [n for n in names if _agrees(entries[n], self.wanted.get(n, {"": 1}))]
        tids = [n.removeprefix(_THREAD) for n in same if n.startswith(_THREAD)]
        for group in history_t3.batches(tids):
            if self.stop():
                return
            # Names of changed files are left out. Reading them all takes longer than all words.
            rows = {tid: entries[_THREAD + tid]["names"] for tid in group}
            found = history_t3.read(group, rows, self.config.zone)
            after = history_t3.revisions(group)
            for tid, thread in found.items():
                if after.get(tid) == entries[_THREAD + tid]["revision"]:
                    thread.said.protect(self.redact)
                    self._compare(_THREAD + tid, thread.said)
        for name in same:
            if self.stop():
                return
            if (file := self.files.get(name)) or name.startswith(_PROMPTS):
                self._compare_session(name, file)
        for name in names:
            who = name.removeprefix(_THREAD) if name.startswith(_THREAD) else ""
            if entries[name].get("files") and not self.store.agrees(
                who or entries[name]["id"]
            ):
                self._wrong(name)

    def _compare_session(self, name: str, file: File | None) -> None:
        entry = self.inventory.entries[name]
        mark = history_sessions.mark(file) if file else {}
        if mark is None or not _agrees(entry, mark):
            return
        if file and entry["is"] == _BY_T3:
            self.report.checked += 1
            if history_sessions.by_t3(file, mark, {}) is None:
                self._wrong(name)
            return
        sid = entry["id"]
        try:
            session = (
                history_sessions.read(file)
                if file
                else Session(sid, self.typed[sid][0].native)
            )
        except OSError, ValueError, EOFError, LookupError, TypeError, zstd.ZstdError:
            return
        counted, self.report.prompts = self.report.prompts, Counter()
        said, outcome = self._said(session, self.typed.get(sid, []))
        self.report.prompts = counted
        if said is not None:
            self._compare(name, said)
        elif outcome != entry["is"]:
            self._wrong(name)

    def _compare(self, name: str, said: Said) -> None:
        self.report.checked += 1
        if self.store.differs(said):
            self._wrong(name)
            self.store.put([said])

    def _wrong(self, name: str) -> None:
        if name not in self.report.wrong:
            self.report.wrong.append(name)


def _wanted(revision: list[Any]) -> dict[str, Any]:
    return {"revision": revision, "rules": history_rules.VERSION}


def _agrees(entry: dict[str, Any] | None, want: dict[str, Any]) -> bool:
    return entry is not None and all(entry.get(k) == v for k, v in want.items())


def _facts(said: Said) -> dict[str, Any]:
    """What a source holds that the text cannot show, for as long as this revision is in it."""
    facts = {
        "open": said.open,
        "broken": said.broken,
        "unknown": dict(sorted(said.unknown.items())),
    }
    return {k: v for k, v in facts.items() if v}


def _rows(listed: dict[str, Any]) -> list[dict[str, Any]]:
    return [row for day in listed.get("days", {}).values() for row in day["entries"]]


def _side(who: str) -> bool:
    """Whether a piece came in to the agent. Only T3 knows that a brief was typed by the owner."""
    return who in ("Brief", "Owner", "Schedule", "System")


def _times(rows: Iterable[dict[str, Any]]) -> dict[Hashable, list[float]]:
    found: defaultdict[Hashable, list[float]] = defaultdict(list)
    for row in rows:
        at = datetime.fromisoformat(row["at"]).timestamp()
        found[_side(row["who"]), row["digest"]].append(at)
    return found


def _drop_copies(
    said: Said,
    rows: Sequence[dict[str, Any]],
    above: set[tuple[str, str]],
    kept: Sequence[dict[str, Any]],
) -> Counter[str]:
    """Take out of ``said`` what another text is proved to have: the same id, or the same words on the same side of the
    conversation within a minute. Each message accounts for one. ``above`` is what the session has that this one was
    forked from, and ``kept`` what this session's own text already says. Returns how many of each kind."""
    whole = [entry for day in said.days.values() for entry in day.entries]
    words = [((_side(e.who), e.digest()), e.at.timestamp()) for e in whole]
    near, minute, waited = (
        history_sessions.near,
        history_sessions.MINUTE,
        history_sessions.WAITED,
    )
    there = near(words, _times(rows), minute) | near(
        words, _times(kept), minute, waited
    )
    copies = {id(whole[n]) for n in there}
    ids = {own for row in rows if (own := history_t3.native_id(row["id"]))}
    same = Counter[str]()
    for day in said.days.values():
        rest: list[Entry] = []
        for entry in day.entries:
            own = (entry.origin or "").removeprefix(f"{said.name}:")
            if id(entry) in copies or own in ids:
                why = "same as a message"
                same[entry.kind] += 1
            elif (own, entry.digest()) in above:
                why = "copied from the session above"
            else:
                rest.append(entry)
                continue
            day.left_out[why] += 1
            said.proved.add(entry.key)
        day.entries = rest
    return same


# --- forgetting ----------------------------------------------------------------------------------------------------

# The app copies a thread as a link: its scheme, the environment, then the thread.
_LINK: Final = re.compile("t3-thread:" + r"//v2/[^/]+/")


def forget(thread: str, *, apply: bool) -> list[Path]:
    """Remove a thread's text from every day and from the owner's files, and never write it again. What its session file
    added to T3's text goes with it. Without ``apply`` only name the files."""
    config = settings()
    thread = _LINK.sub("", thread.strip())
    if apply:
        _claim(config)
    elif not config.root.is_dir():
        return []
    with exclusive_lock(config.root / ".lock", timeout_s=2):
        threads = {thread} | _sessions_of(config, thread)
        store = Store(config.root, config.zone, Redactor())
        if not apply:
            return store.files_of(threads)
        known = set(cast(list[str], _state(config.root).get("forgotten", [])))
        # First the note, then the files: a run that stops halfway can be repeated and brings nothing back.
        keys = sorted(known | set(map(key_of, threads)))
        _update(config.root, forgotten=cast(JSON, keys))
        found = store.remove_all(threads)
        inventory = Inventory(config.root)
        for name, entry in list(inventory.entries.items()):
            if name.removeprefix(_THREAD) in threads or entry.get("id") in threads:
                del inventory.entries[name]
        inventory.save()
        return found


def _sessions_of(config: Settings, thread: str) -> set[str]:
    """The sessions whose text names ``thread`` as theirs."""
    found: set[str] = set()
    for path in _candidates(config.root, _days(config.root), thread):
        try:
            doc = _load(path, _day_of(config.root, path), config.zone)
        except ValueError:
            continue
        if doc and thread in doc.about.get("t3 thread", "").split(", "):
            found.add(doc.about["thread"])
    return found


# --- finding -------------------------------------------------------------------------------------------------------


class Hit(NamedTuple):
    day: str
    clock: str
    who: str
    where: str
    thread: str
    text: str
    path: Path
    line: int


class Page(NamedTuple):
    hits: list[Hit]
    more: bool
    days: list[date]


def _load(path: Path, day: date, zone: ZoneInfo) -> Doc | None:
    try:
        return parse(path.read_bytes(), day, zone)
    except FileNotFoundError:
        return None


def _day_of(root: Path, path: Path) -> date:
    year, month, day = path.relative_to(root).parts[:3]
    return date(int(year), int(month), int(day))


def _days(root: Path) -> list[date]:
    found: list[date] = []
    for path in root.glob("[0-9]*/[0-9]*/[0-9]*"):
        try:
            found.append(_day_of(root, path / "x"))
        except ValueError:
            continue
    return sorted(found)


def _fold(text: str) -> str:
    """Text as it is compared: in any case, and one letter the same however it was put together."""
    if text.isascii():
        return text.lower()
    whole = unicodedata.normalize("NFD", text).casefold()
    return unicodedata.normalize("NFC", whole)


def _flat(text: str) -> str:
    return " ".join(_fold(text).split())


# Every sign beyond the plain ones of which `_fold` makes a plain letter or sign. A test goes through all there are.
_BECOME_PLAIN: Final = "ßẞİŉſẚ\u037e\u1fef\u212aﬀﬁﬂﬃﬄﬅﬆ"
_PLAIN: Final = re.compile(r"[\x21-\x7e]+")


def _candidates(root: Path, days: Iterable[date], words: str) -> Iterator[Path]:
    """Files that can hold ``words``. It names some that do not, and misses none.

    ripgrep looks for the longest plain part of them and for the few signs that a plain letter can come from. In a file
    without such a sign, plain letters come from plain letters alone. Words without a plain part are looked for here."""
    parts: list[str] = _PLAIN.findall(_flat(words))
    rg = shutil.which("rg")
    if parts and rg:
        done = subprocess.run(
            [rg, "--no-config", "--no-ignore", "--text", "--ignore-case"]
            + ["--fixed-strings", "--files-with-matches", "--glob", "*.md"]
            + [f"--regexp={x}" for x in (max(parts, key=len), *_BECOME_PLAIN)]
            + ["--", str(root)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=120,
        )
        if done.returncode in (0, 1):
            wanted = {str(folder_of(root, day)) for day in days}
            for name in map(os.fsdecode, done.stdout.splitlines()):
                if os.path.dirname(name) in wanted:
                    yield Path(name)
            return
    longest = max(_flat(words).split(), key=len, default="")
    for day in days:
        for path in sorted(folder_of(root, day).glob("*.md")):
            if longest in _fold(path.read_bytes().decode("utf-8", "replace")):
                yield path


def find(
    words: Sequence[str],
    *,
    owner: bool = False,
    since: date | None = None,
    project: str | None = None,
    limit: int = 20,
) -> Page:
    """Messages that hold every one of ``words``, newest first. A word may be a phrase; case and line breaks do not
    matter. A thread whose title matches is one hit. ``owner`` looks only in what the owner typed."""
    config = settings()
    terms = [term for term in map(_flat, words) if term]
    if not terms:
        raise HarnessError("history_words_missing")
    days = [d for d in _days(config.root) if since is None or d >= since]
    by_day: defaultdict[date, list[Path]] = defaultdict(list)
    for path in _candidates(config.root, days, " ".join(terms)):
        if (path.name == OWNER_FILE) == owner:
            by_day[_day_of(config.root, path)].append(path)
    only = _flat(project or "")

    def matches(text: str) -> bool:
        flat = _flat(text)
        return all(term in flat for term in terms)

    hits: list[Hit] = []
    titles: set[str] = set()
    for day in sorted(by_day, reverse=True):
        found: list[tuple[float, Hit]] = []

        def hit(e: Entry | None, *rest: Any) -> None:
            when = e.at.timestamp() if e else 0.0
            found.append((when, Hit(str(day), clock_of(e.at) if e else "", *rest)))

        for path in by_day[day]:
            try:
                doc = _load(path, day, config.zone)
            except ValueError:
                # A damaged file is still text: say where it is instead of leaving it out.
                hit(None, "Damaged", "", "", "", path, 1)
                continue
            if doc is None:
                continue
            place = f"{doc.about.get('project', '')} / {doc.title}"
            thread = doc.about.get("thread", "")
            if not owner and only in _flat(place) and matches(doc.title):
                if thread not in titles and doc.entries:
                    titles.add(thread)
                    hit(doc.entries[0], "Title", place, thread, doc.title, path, 1)
            for e in doc.entries:
                where = e.about.get("in", place)
                if only in _flat(where) and matches(e.text):
                    tid = e.about.get("thread", thread)
                    hit(e, e.who, where, tid, e.text, path, e.line)
        # By the moment and not by what a clock showed: when it is set back, an hour comes twice.
        found.sort(key=lambda one: one[0], reverse=True)
        hits += [one for _, one in found]
        if len(hits) > limit:
            return Page(hits[:limit], True, days)
    return Page(hits, False, days)


def status() -> dict[str, Any]:
    """Where the text is, which days it covers and what the last run said. ``behind`` is counted now: the threads whose
    present revision is not in the text yet."""
    config = settings()
    days = _days(config.root)
    state = record(config)
    forgotten = cast(list[str], state.get("forgotten", []))
    inventory = Inventory(config.root)
    behind = [
        tid
        for tid, revision in history_t3.revisions().items()
        if key_of(tid) not in forgotten
        and not _agrees(inventory.entries.get(_THREAD + tid), _wanted(revision))
    ]
    return {
        "dir": str(config.root),
        "time_zone": config.zone.key,
        "days": len(days),
        "first": str(days[0]) if days else None,
        "newest": str(days[-1]) if days else None,
        "behind": len(behind),
        "gone": sum("gone" in entry for entry in inventory.entries.values()),
        "last": state.get("last"),
        "forgotten": len(forgotten),
        "remembered_secrets": len(Known(config.root / _PRINTS)),
    }
