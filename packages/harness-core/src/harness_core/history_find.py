"""Find in the daily text what was said, word for word, and say how the text stands.

Nothing is shown without the list of known secrets, and every word goes through it once more: a run that ended early can
have left one in a file. Each answer says up to when the text goes and what could not be read."""

import os
import re
import shutil
import subprocess
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import date
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, NamedTuple

from harness_core.errors import HarnessError
from harness_core.history_days import UNREAD, VIEWS, Damaged, Days, folder_of
from harness_core.history_known import Known, Redactor
from harness_core.history_state import look, settings
from harness_core.history_text import Entry, clock_of
from harness_core.history_views import label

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
    path: Path
    where: str
    thread: str
    # How many entries of this source could not be read. A later word can be among them.
    unread: int = 0


class Page(NamedTuple):
    """``good`` is the last night that went well: what was said later is not here. ``unread`` names the sources with entries
    that could not be read, and how many."""

    hits: list[Hit]
    more: bool
    good: str | None = None
    unread: Mapping[str, int] = MappingProxyType({})


def _day_of(root: Path, path: Path) -> date:
    year, month, day = path.relative_to(root).parts[:3]
    return date(int(year), int(month), int(day))


def _days_of(root: Path) -> list[date]:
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


def candidates(root: Path, days: Iterable[date], words: str) -> Iterator[Path]:
    """Day files that can hold ``words``. It names some that do not, and misses none.

    ripgrep looks once through all files, for the longest plain part of the words in any case, and for the few signs that a
    plain letter can come from. Words without a plain part are looked for here."""
    parts: list[str] = _PLAIN.findall(_flat(words))
    rg = shutil.which("rg")
    if parts and rg:
        plain = re.escape(max(parts, key=len))
        done = subprocess.run(
            [rg, "--no-config", "--no-ignore", "--text", "--files-with-matches"]
            + [
                "--glob",
                "*.txt",
                "--glob",
                "!_*",
                f"--regexp=(?i:{plain})|[{_BECOME_PLAIN}]",
            ]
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
        for path in sorted(folder_of(root, day).glob("*.txt")):
            words = _fold(path.read_bytes().decode("utf-8", "replace"))
            if path.name not in VIEWS and longest in words:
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
    matter. A thread whose title matches is one hit. ``owner`` takes only what the owner typed."""
    terms = [term for term in map(_flat, words) if term]
    if not terms:
        raise HarnessError("history_words_missing")
    config = settings()
    if not config.may_read():
        raise HarnessError("history_not_for_caller")
    if (state := look(config)) is None:
        return Page([], False)
    redact = Redactor(Known(config.secrets, state.secrets))
    unread = {redact(name): n for name, n in state.unread.values()}
    text = Days(config.root, config.zone)
    days = [d for d in _days_of(config.root) if since is None or d >= since]
    by_day: defaultdict[date, list[Path]] = defaultdict(list)
    for path in candidates(config.root, days, " ".join(terms)):
        # A command to forget that ended early leaves files to the next run.
        if path.stem[11:] not in state.forgotten:
            by_day[_day_of(config.root, path)].append(path)
    only = _flat(project or "")

    def matches(words: str) -> bool:
        flat = _flat(words)
        return all(term in flat for term in terms)

    hits: list[Hit] = []
    titles: set[str] = set()
    for day in sorted(by_day, reverse=True):
        found: list[tuple[float, Hit]] = []

        def hit(e: Entry, who: str, words: str, line: int, *rest: Any) -> None:
            said = Hit(str(day), clock_of(e.at), who, redact(words), line, *rest)
            found.append((e.at.timestamp(), said))

        for path in by_day[day]:
            try:
                doc = text.read(path, day)
            except FileNotFoundError:
                # Forgotten at this moment.
                continue
            except Damaged:
                # A damaged file is still text: say where it is instead of leaving it out.
                found.append((0.0, Hit(str(day), "", "Damaged", "", 1, path, "", "")))
                continue
            title, thread = label(doc), doc.about.get("thread", "")
            place = f"{doc.about.get('project', '')} / {title}"
            if only not in _flat(place):
                continue
            missing = doc.about.get(UNREAD, "")
            unread_here = int(missing) if missing.isdecimal() else 0
            rest = path, redact(place), redact(thread), unread_here
            named = title == doc.title and not owner and matches(title)
            if named and thread not in titles:
                titles.add(thread)
                hit(doc.entries[0], "Title", title, 1, *rest)
            for e in doc.entries:
                if (e.who == "Owner" or not owner) and matches(e.text):
                    hit(e, e.who, e.text, e.line, *rest)
        # By the moment and not by what a clock showed: when it is set back, an hour comes twice.
        found.sort(key=lambda one: one[0], reverse=True)
        hits += [one for _, one in found]
        if len(hits) > limit:
            break
    good = state.run.get("good")
    return Page(hits[:limit], len(hits) > limit, good, unread)


def status() -> dict[str, Any]:
    """Where the text is, which days it covers and how the last run went."""
    config = settings()
    state, days = look(config), _days_of(config.root)
    found: dict[str, Any] = {"dir": str(config.root), "time_zone": config.zone.key}
    found |= {"days": len(days), "run": state.run if state else {}}
    if days:
        found |= {"first": str(days[0]), "newest": str(days[-1])}
    if state:
        known = Known(config.secrets, state.secrets)
        redact = Redactor(known)
        found["unread"] = {redact(name): n for name, n in state.unread.values()}
        found |= {"damaged": state.damaged, "forgotten": len(state.forgotten)}
        found["remembered_secrets"] = len(known)
    return found
