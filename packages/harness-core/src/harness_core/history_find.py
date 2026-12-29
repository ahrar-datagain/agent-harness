import os
import re
import shutil
import subprocess
import time
import unicodedata
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
from datetime import date, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, NamedTuple

from harness_core import history_night, paths
from harness_core.errors import HarnessError
from harness_core.history_days import UNREAD, Damaged, Days, bytes_of, day_of
from harness_core.history_known import Known, Redactor
from harness_core.history_state import Settings, State, answer, look, settings
from harness_core.history_text import NAMELESS, Doc, Entry, changed, clock_of, label

__all__ = ["CONTENT_NOTE", "Hit", "Page", "find", "status"]

CONTENT_NOTE: Final = (
    "This text may hold client data, and passwords somebody typed in a sentence. "
    "Use it here. Do not copy it into tickets, commits, pages or messages."
)


class Hit(NamedTuple):
    day: str
    clock: str
    who: str
    text: str
    line: int
    path: Path | None
    where: str
    thread: str
    unread: int = 0
    before: str = ""
    machine: str = ""


class Page(NamedTuple):
    hits: list[Hit]
    more: bool
    good: str | None = None
    unread: Mapping[str, int] = MappingProxyType({})
    updating: bool = False
    asked: Sequence[str] = ()


def _fold(text: str) -> str:
    if text.isascii():
        return text.lower()
    whole = unicodedata.normalize("NFD", text).casefold()
    return unicodedata.normalize("NFC", whole)


def _flat(text: str) -> str:
    return " ".join(_fold(text).split())


_BECOME_PLAIN: Final = "ßẞİŉſẚ\u037e\u1fef\u212aﬀﬁﬂﬃﬄﬅﬆ"
_PLAIN: Final = re.compile(r"[\x20-\x7e]+")
_BLANK: Final = r"[\s\x1c-\x1f]+"
_FEW: Final = 200


def candidates(root: Path, files: Sequence[Path], terms: Sequence[str]) -> Iterator[Path]:  # fmt: skip
    parts = [max(map(str.strip, _PLAIN.findall(term)), key=len, default="") for term in terms]  # fmt: skip
    rg = shutil.which("rg")
    left: set[str] | None = None
    for part in sorted(filter(None, {*parts}), key=len, reverse=True) if rg else ():
        plain = _BLANK.join(map(re.escape, part.split()))
        done = subprocess.run(
            [str(rg), "--no-config", "--no-ignore", "--text", "--files-with-matches"]
            + ["--multiline", "--glob", "*.txt", "--glob", "!_*"]
            + [f"--regexp=(?i:{plain})|[{_BECOME_PLAIN}]", "--", str(root)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=120,
        )
        if done.returncode not in (0, 1):
            left = None
            break
        found = {*map(os.fsdecode, done.stdout.splitlines())}
        left = found if left is None else left & found
        if len(left) < _FEW:
            break
    if left is not None:
        yield from (path for path in files if str(path) in left)
        return
    longest = max(_flat(" ".join(terms)).split(), key=len, default="")
    for path in files:
        with suppress(FileNotFoundError):
            text = longest and _fold(bytes_of(path).decode("utf-8", "replace"))
            if longest in text:
                yield path


def find(
    words: Sequence[str],
    *,
    owner: bool = False,
    since: date | None = None,
    project: str | None = None,
    limit: int = 20,
) -> Page:
    terms = [term for term in map(_flat, words) if term]
    if not terms and not owner:
        raise HarnessError("history_words_missing")
    config = settings()
    look_for = _Search(config, terms, owner, _flat(project or ""), limit, since)
    if owner:
        return _typed(look_for)
    found = answer(config, look_for.page)
    return found[0]._replace(updating=found[1]) if found else Page([], False)


def _typed(look_for: _Search) -> Page:
    from harness_core import shared_words

    config = look_for.config
    if not config.may_read():
        raise HarnessError("history_not_for_caller")
    all_ = shared_words.everywhere(paths.resolve())
    hits: list[Hit] = []
    with suppress(HarnessError):
        if not all_.ages[0].at and (found := answer(config, look_for.page)):
            hits += found[0].hits
    most = len(hits) + look_for.limit
    state = look(config)
    redact = Redactor(Known(config.secrets, state.secrets if state else None))
    seen: set[tuple[str, str, str]] = set()
    for machine, row in sorted(all_.rows, key=lambda one: one[1].at, reverse=True):
        when = datetime.fromisoformat(row.at).astimezone(config.zone)
        if len(hits) > most or when.date() < (look_for.since or date.min):
            break
        where = f"{row.project} / {row.title}"
        flat = _flat(row.text)
        same = row.at[:19], flat, row.before
        if (
            same in seen
            or look_for.project not in _flat(where)
            or any(term not in flat for term in look_for.terms)
        ):
            continue
        seen.add(same)
        text, before = redact(row.text), redact(row.before)
        day, clock = f"{when:%Y-%m-%d}", f"{when:%H:%M:%S}"
        rest = redact(where), row.thread, 0, before, machine
        hits.append(Hit(day, clock, "Owner", text, 0, None, *rest))
    hits.sort(key=lambda hit: (hit.day, hit.clock), reverse=True)
    more = len(hits) > look_for.limit
    asked = shared_words.shown(all_.ages, time.time())
    return Page(hits[: look_for.limit], more, asked=asked)


class _Search(NamedTuple):
    config: Settings
    terms: list[str]
    owner: bool
    project: str
    limit: int
    since: date | None

    def page(self, state: State, known: Known) -> Page:
        config, redact, since = self.config, Redactor(known), self.since
        text = Days(config.root, config.zone)
        files = [
            path
            for key, days in text.walk().items()
            for day, path in days.items()
            if key not in state.forgotten and (since is None or day >= since)
        ]
        by_day: defaultdict[date, list[Path]] = defaultdict(list)
        for path in candidates(config.root, sorted(files), self.terms):
            by_day[day_of(path)].append(path)
        hits: list[Hit] = []
        titles: set[str] = set()
        for day in sorted(by_day, reverse=True):
            of_day: list[tuple[float, Path, Doc | None, Entry | None]] = []
            for path in by_day[day]:
                try:
                    doc = text.read(path)
                except FileNotFoundError:
                    continue
                except Damaged:
                    with suppress(FileNotFoundError):
                        raw = bytes_of(path).decode("utf-8", "replace")
                        if self._in(redact(raw)):
                            of_day.append((0.0, path, None, None))
                    continue
                name = label(doc)
                if self.project not in _flat(
                    f"{doc.about.get('project', '')} / {name}"
                ):
                    continue
                if (
                    not self.owner
                    and path.stem[11:] not in titles
                    and name == doc.title != NAMELESS
                    and self._in(name)
                ):
                    of_day.append((doc.entries[0].at.timestamp(), path, doc, None))
                of_day += [
                    (e.at.timestamp(), path, doc, e)
                    for e in doc.entries
                    if (e.who == "Owner" or not self.owner) and self._in(e.text)
                ]
            for _, path, doc, e in sorted(of_day, key=lambda one: one[0], reverse=True):
                hit = _hit(path, doc, e, redact, state)
                if (
                    doc is None
                    or self._in(hit.text)
                    and self.project in _flat(hit.where)
                ):
                    hits.append(hit)
                    if e is None:
                        titles.add(path.stem[11:])
                if len(hits) > self.limit:
                    break
            if len(hits) > self.limit:
                break
        unread = {redact(name): n for name, n in state.unread.values()}
        more = len(hits) > self.limit
        return Page(hits[: self.limit], more, state.run.get("good"), unread)

    def _in(self, words: str) -> bool:
        flat = _flat(words)
        return all(term in flat for term in self.terms)


def _hit(
    path: Path, doc: Doc | None, e: Entry | None, redact: Redactor, state: State
) -> Hit:
    day = str(day_of(path))
    if doc is None:
        return Hit(day, "", "Damaged", "", 1, path, "", "")
    first = next((x for x in doc.entries if x.who != "Agent"), doc.entries[0])
    head = changed(Doc(doc.title, doc.about, [first]), redact)
    place = f"{head.about.get('project', '')} / {label(head)}"
    noted = doc.about.get(UNREAD, "")
    unread = state.unread.get(path.stem[11:], ("", 0))[1]
    unread = max(unread, int(noted) if noted.isdecimal() else 0)
    rest = path, place, head.about.get("thread", ""), unread
    if e is None:
        return Hit(day, clock_of(doc.entries[0].at), "Title", head.title, 1, *rest)
    return Hit(day, clock_of(e.at), e.who, redact(e.text), e.line, *rest)


def status() -> dict[str, Any]:
    config = settings()
    state, there = look(config), Days(config.root, config.zone).walk()
    days = sorted({day for files in there.values() for day in files})
    found: dict[str, Any] = {"dir": str(config.root), "time_zone": config.zone.key}
    found |= {"days": len(days), "run": state.run if state else {}}
    found["health"] = history_night.judge(config, state).what
    if days:
        found |= {"first": str(days[0]), "newest": str(days[-1])}
    if state:
        known = Known(config.secrets, state.secrets)
        redact = Redactor(known)
        found["unread"] = {redact(name): n for name, n in state.unread.values()}
        if found["unread"] and not (config.may_read() and "whole" in state.run):
            found["unread"] = {"sources not named here": sum(found["unread"].values())}
        found |= {"damaged": state.damaged, "forgotten": len(state.forgotten)}
        found["remembered_secrets"] = len(known)
    return found
