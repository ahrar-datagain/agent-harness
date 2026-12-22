"""The form of one file of the daily text, and how values from T3, Codex and Claude become words in it."""

import hashlib
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Final, cast
from zoneinfo import ZoneInfo

__all__ = [
    "Doc",
    "Entry",
    "answer_text",
    "clean",
    "items_of",
    "key_of",
    "line_of",
    "merge",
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

    def digest(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8", "replace")).hexdigest()

    def lines(self) -> int:
        return self.text.count("\n") + 1


@dataclass(slots=True)
class Doc:
    title: str
    about: dict[str, str]
    entries: list[Entry] = field(default_factory=list[Entry])
    files: set[str] = field(default_factory=set[str])
    left_out: Counter[str] = field(default_factory=Counter[str])
    # Rows of T3 that were read for this day, whether they are in the text or left out.
    rows: int = 0


_HEAD: Final = re.compile(r"## (\d\d:\d\d:\d\d) (\w+) \((\d+) lines?, ([0-9a-f]{12})\)")
_FILES: Final = re.compile(r"## Files changed \((\d+) lines?\)")


def _count(n: int) -> str:
    return f"{n} line" if n == 1 else f"{n} lines"


def render(doc: Doc) -> bytes:
    blocks = ["".join(f"{k}: {v}\n" for k, v in doc.about.items())]
    for e in doc.entries:
        about = "".join(f"{k}: {v}\n" for k, v in e.about.items())
        blocks.append(
            f"## {e.at:%H:%M:%S} {e.who} ({_count(e.lines())}, {e.key})\n{about}\n{e.text}\n"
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
                clock = datetime.combine(day, time.fromisoformat(head[1]), zone)
                doc.entries.append(
                    Entry(head[4], clock, head[2], "\n".join(body), meta, at + 1)
                )
            else:
                doc.files.update(body)
            at += size + 1
    except IndexError:
        raise ValueError from None
    return doc


def merge(old: Doc | None, new: Doc) -> int:
    """Add to ``new`` what only ``old`` has, and return how many messages those are."""
    if old is None:
        return 0
    have = {e.key for e in new.entries}
    kept = [e for e in old.entries if e.key not in have]
    # The text knows whole seconds. Within one, what is already written keeps its place, so nothing moves in later runs.
    place = {e.key: n for n, e in enumerate(old.entries)}
    new.entries = sorted(
        (*kept, *new.entries),
        key=lambda e: (int(e.at.timestamp()), place.get(e.key, len(place))),
    )
    new.files |= old.files
    return len(kept)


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
