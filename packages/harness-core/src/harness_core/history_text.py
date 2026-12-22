"""The form of one file of the daily text, and how values from T3, Codex and Claude become words in it."""

import hashlib
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Final, cast
from zoneinfo import ZoneInfo

__all__ = [
    "Day",
    "Doc",
    "Entry",
    "Said",
    "answer_text",
    "clean",
    "clock_of",
    "items_of",
    "key_of",
    "line_of",
    "parse",
    "project_of",
    "question_text",
    "render",
    "table_of",
    "words_of",
]


@dataclass(slots=True)
class Entry:
    key: str
    at: datetime
    who: str
    text: str
    about: dict[str, str] = field(default_factory=dict[str, str])
    line: int = 0
    kind: str = ""
    origin: str | None = None
    # The source had not finished it, or no longer has it.
    open: bool = False
    gone: bool = False

    def digest(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8", "replace")).hexdigest()

    def lines(self) -> int:
        return self.text.count("\n") + 1


@dataclass(slots=True)
class Doc:
    """One file of the text."""

    title: str
    about: dict[str, str]
    entries: list[Entry] = field(default_factory=list[Entry])
    files: set[str] = field(default_factory=set[str])


@dataclass(slots=True)
class Day:
    """What one source holds of one day."""

    entries: list[Entry] = field(default_factory=list[Entry])
    files: set[str] = field(default_factory=set[str])
    left_out: Counter[str] = field(default_factory=Counter[str])


@dataclass(slots=True)
class Said:
    """Everything one source holds, a thread of T3 or a session, cut into the owner's days."""

    name: str
    title: str
    about: dict[str, str]
    days: dict[date, Day] = field(default_factory=dict[date, Day])
    # Keys of pieces that this source also has, and of which another text is proved to hold the same message.
    proved: set[str] = field(default_factory=set[str])
    # What could not be read or is of a kind this version does not know, and messages still being written.
    broken: int = 0
    open: int = 0
    unknown: Counter[str] = field(default_factory=Counter[str])
    safe: bool = False

    def day(self, day: date) -> Day:
        return self.days.setdefault(day, Day())

    def protect(self, redact: Callable[[str], str]) -> None:
        """Replace secrets in every word that is not an id. This is the only place, so no field can be forgotten: what
        was not protected is not written."""
        self.title = redact(self.title)
        self.about = {k: v if k in _IDS else redact(v) for k, v in self.about.items()}
        for day in self.days.values():
            day.files = {redact(name) for name in day.files}
            for entry in day.entries:
                entry.text = redact(entry.text)
        self.safe = True


_IDS: Final = ("thread", "parent", "t3 thread")
_HEAD: Final = re.compile(
    r"## (\d\d:\d\d:\d\d(?:[+-]\d\d:\d\d)?) (\w+) \((\d+) lines?, ([0-9a-f]{12})\)"
)
_FILES: Final = re.compile(r"## Files changed \((\d+) lines?\)")


def _count(n: int) -> str:
    return f"{n} line" if n == 1 else f"{n} lines"


def clock_of(at: datetime) -> str:
    """What the owner's clock showed. In an hour that comes twice, when clocks are set back, also how far it was from
    UTC."""
    twice = at.replace(fold=0).utcoffset() != at.replace(fold=1).utcoffset()
    return at.isoformat(timespec="seconds")[11 : None if twice else 19]


def render(doc: Doc) -> bytes:
    blocks = ["".join(f"{k}: {v}\n" for k, v in doc.about.items())]
    for e in doc.entries:
        about = "".join(f"{k}: {v}\n" for k, v in e.about.items())
        blocks.append(
            f"## {clock_of(e.at)} {e.who} ({_count(e.lines())}, {e.key})\n{about}\n{e.text}\n"
        )
    if doc.files:
        names = sorted(doc.files)
        blocks.append(
            f"## Files changed ({_count(len(names))})\n\n" + "\n".join(names) + "\n"
        )
    return f"# {doc.title}\n{'\n'.join(blocks)}".encode("utf-8", "replace")


def parse(data: bytes, day: date, zone: ZoneInfo) -> Doc:
    """Read a file back. Every block states its number of lines, so text that looks like a heading is only text.
    ``ValueError`` if anything does not fit, which means the file was changed by something else."""
    lines = data.decode("utf-8").split("\n")

    def about(at: int) -> tuple[dict[str, str], int]:
        found: dict[str, str] = {}
        while lines[at]:
            key, _, value = lines[at].partition(": ")
            if not value:
                raise ValueError
            found[key] = value
            at += 1
        return found, at + 1

    try:
        if not lines[0].startswith("# "):
            raise ValueError
        meta, at = about(1)
        doc = Doc(lines[0][2:], meta)
        while at < len(lines):
            head, files = _HEAD.fullmatch(lines[at]), _FILES.fullmatch(lines[at])
            if head is None and files is None:
                raise ValueError
            meta, at = about(at + 1)
            size = int(head[3] if head else cast(re.Match[str], files)[1])
            body = lines[at : at + size]
            if len(body) != size or lines[at + size] != "":
                raise ValueError
            if head:
                shown = time.fromisoformat(head[1])
                clock = datetime.combine(day, shown, shown.tzinfo or zone)
                doc.entries.append(
                    Entry(
                        head[4],
                        clock.astimezone(zone),
                        head[2],
                        "\n".join(body),
                        meta,
                        at + 1,
                    )
                )
            else:
                doc.files.update(body)
            at += size + 1
    except IndexError:
        raise ValueError from None
    return doc


# --- words from other programs -----------------------------------------------------------------------------------------


def key_of(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8", "replace")).hexdigest()[:12]


def clean(text: str) -> str:
    """T3 can hold half a character. A file cannot."""
    return text.encode("utf-8", "replace").decode("utf-8")


def line_of(value: object, fallback: str = "") -> str:
    return " ".join(clean(value if isinstance(value, str) else "").split()) or fallback


def items_of(raw: object) -> list[dict[str, object]]:
    found = cast(list[object], raw) if isinstance(raw, list) else []
    return [cast(dict[str, object], x) for x in found if isinstance(x, dict)]


def table_of(raw: object) -> dict[str, Any]:
    return cast(dict[str, Any], raw) if isinstance(raw, dict) else {}


def words_of(value: object) -> str:
    """An answer as T3 stores it: a string, or a list for several choices."""
    parts = cast(list[object], value) if isinstance(value, list) else [value]
    return ", ".join(clean(str(p)) for p in parts if p is not None)


def question_text(raw: object) -> str:
    blocks: list[str] = []
    for q in items_of(raw):
        head = ": ".join(
            filter(None, (line_of(q.get("header")), words_of(q.get("question"))))
        )
        options = [
            "- "
            + ": ".join(
                filter(None, (line_of(o.get("label")), line_of(o.get("description"))))
            )
            for o in items_of(q.get("options"))
        ]
        blocks.append("\n".join((head, *options)))
    return "\n\n".join(blocks)


def answer_text(raw: object, answers: dict[str, object]) -> str:
    asked = {str(q.get("id")): words_of(q.get("question")) for q in items_of(raw)}
    return "\n\n".join(
        f"{asked.get(key) or key}\n{words_of(value)}" for key, value in answers.items()
    )


def project_of(folder: str) -> str:
    """A project's name from the folder of a session. T3's worktrees lie in a folder with the project's name."""
    parts = Path(folder).parts
    if "worktrees" in parts[:-1]:
        return line_of(parts[parts.index("worktrees") + 1])
    return line_of(parts[-1] if parts else "", "no project")
