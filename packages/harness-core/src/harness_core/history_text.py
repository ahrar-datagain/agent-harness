"""The form of one file of the daily text, and how values from T3, Codex and Claude become words in it.

A piece is known by its key and its words. A change of what either is made from puts pieces into the text a second
time."""

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Final, cast
from zoneinfo import ZoneInfo

__all__ = [
    "NAMELESS",
    "STILL_OPEN",
    "Doc",
    "Entry",
    "Said",
    "answer_text",
    "changed",
    "clean",
    "clock_of",
    "items_of",
    "key_of",
    "label",
    "line_of",
    "parse",
    "project_of",
    "question_text",
    "render",
    "table_of",
    "words_of",
]

# The title of a session that has none. What it is about is seen from its first words, wherever it is shown.
NAMELESS: Final = "a session without a name"
STILL_OPEN: Final = "T3 was still writing this when it was read"
_FIRST_WORDS: Final = 80


@dataclass(slots=True)
class Entry:
    """One piece: who said what and when. ``key`` comes from the id its source gave it, so a message that two sources
    hold has the same key in both."""

    key: str
    at: datetime
    who: str
    text: str
    about: dict[str, str] = field(default_factory=dict[str, str])
    line: int = 0


@dataclass(slots=True)
class Doc:
    """One file of the text."""

    title: str
    about: dict[str, str]
    entries: list[Entry] = field(default_factory=list[Entry])


@dataclass(slots=True)
class Said:
    """Everything one source holds, a thread of T3 or a session."""

    name: str
    title: str
    about: dict[str, str]
    entries: list[Entry] = field(default_factory=list[Entry])
    # How many entries of the source could not be read or are of a kind this version does not know.
    unread: int = 0


def changed[T: (Doc, Said)](what: T, by: Callable[[str], str]) -> T:
    """The same with ``by`` applied to every word in it: title, head and pieces with what is noted of them. Secrets are
    replaced only through this, so no field can be forgotten."""
    entries = [
        replace(e, text=by(e.text), about={k: by(v) for k, v in e.about.items()})
        for e in what.entries
    ]
    about = {k: by(v) for k, v in what.about.items()}
    return replace(what, title=by(what.title), about=about, entries=entries)


_HEAD: Final = re.compile(
    r"## (\d\d:\d\d:\d\d(?:[+-]\d\d:\d\d)?) (\w+) \((\d+) lines?, ([0-9a-f]{12})\)"
)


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
            f"## {clock_of(e.at)} {e.who} ({_count(e.text.count('\n') + 1)}, {e.key})\n{about}\n{e.text}\n"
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
            if not (head := _HEAD.fullmatch(lines[at])):
                raise ValueError
            meta, at = about(at + 1)
            size = int(head[3])
            body = lines[at : at + size]
            if len(body) != size or lines[at + size] != "":
                raise ValueError
            shown = time.fromisoformat(head[1])
            clock = datetime.combine(day, shown, shown.tzinfo or zone).astimezone(zone)
            text = "\n".join(body)
            doc.entries.append(Entry(head[4], clock, head[2], text, meta, at + 1))
            at += size + 1
    except IndexError:
        raise ValueError from None
    if not doc.entries:
        raise ValueError
    return doc


def label(doc: Doc) -> str:
    """What to call this text. A session without a name is called by its first words. Secrets are replaced before, in the
    whole piece: a part of one is no secret to any rule."""
    if doc.title != NAMELESS:
        return doc.title
    first = next((e for e in doc.entries if e.who != "Agent"), None)
    words = " ".join(first.text.split()) if first else ""
    cut = words[:_FIRST_WORDS].rstrip()
    return f'"{cut}{"…" if len(words) > len(cut) else ""}"' if cut else NAMELESS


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
