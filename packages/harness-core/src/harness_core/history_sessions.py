"""What was said in Codex and Claude sessions.

Both programs keep a file of JSON lines for each session. T3 starts sessions of its own with them. Each program notes who
did: Codex once for a file, Claude in every line. T3 has those words, so what carries its name is not read here.
`history_rules` says which lines count as said, and who said them.
"""

import json
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable
from compression import zstd
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Final, NamedTuple, cast
from zoneinfo import ZoneInfo

from harness_core import history_rules as rules
from harness_core.history_text import (
    NAMELESS,
    Entry,
    Said,
    clean,
    items_of,
    key_of,
    line_of,
    project_of,
    table_of,
)

__all__ = ["Homes", "Piece", "Session", "Source", "above", "mark", "read", "sources"]


class Homes(NamedTuple):
    codex: Path
    claude: Path


class Piece(NamedTuple):
    """One thing said. ``origin`` is the id the session gave it."""

    origin: str
    at: str
    who: str
    text: str


@dataclass(slots=True)
class Source:
    """One session and its files. ``native`` is the id by which T3 may know it, or the session above it."""

    id: str
    native: str
    title: str = ""
    files: list[Path] = field(default_factory=list[Path])


@dataclass(slots=True)
class Session:
    """What the files of a session hold."""

    title: str = ""
    folder: str = ""
    agent: str = ""
    parent: str = ""
    """The session that this one worked for."""
    forked_from: str = ""
    pieces: list[Piece] = field(default_factory=list[Piece])
    begun: datetime | None = None
    """When it began. What was said in another session later can't be copied in it."""
    unread: int = 0
    """Lines and files that couldn't be read, and items of a kind that this version doesn't know."""
    by_t3: bool = False
    """T3 wrote some of it."""

    def add(self, origin: str, at: str, who: str, text: str) -> None:
        if text := trimmed(text):
            self.pieces.append(Piece(origin, at, who, text))

    def said(self, source: Source, zone: ZoneInfo, threads: Iterable[str]) -> Said:
        """The same as a text. ``threads`` are those of T3 for this session."""
        program = "Codex" if source.id.startswith("codex:") else "Claude"
        about = {
            "project": project_of(self.folder),
            "thread": source.id,
            "parent": self.parent,
            "t3 thread": ", ".join(threads),
            "agent": self.agent,
            "source": f"{program}, {line_of(str(source.files[-1]))}",
        }
        entries = [
            Entry(
                key_of(p.origin),
                datetime.fromisoformat(p.at).astimezone(zone),
                p.who,
                clean(p.text),
            )
            for p in self.pieces
        ]
        about = {k: v for k, v in about.items() if v}
        return Said(source.id, self.title or NAMELESS, about, entries, self.unread)


def trimmed(text: str) -> str:
    return text.rstrip().lstrip("\r\n")


_CODEX_NAME: Final = re.compile(
    r"rollout-.*-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl(?:\.zst)?"
)


def sources(homes: Homes) -> dict[str, Source]:
    """Every session there is. A session comes before what was forked from it, because Codex begins a file's name with
    the time. A project's folder can have two names, and Claude may delete an old file at any time."""
    found: dict[str, Source] = {}

    def add(program: str, name: str, native: str, path: Path, title: str = "") -> None:
        sid = f"{program}:{name}"
        found.setdefault(sid, Source(sid, native, title)).files.append(path)

    folders = (homes.codex / name for name in ("sessions", "archived_sessions"))
    codex = [path for folder in folders for path in folder.rglob("rollout-*")]
    names = _codex_names(homes.codex / "session_index.jsonl") if codex else {}
    for path in sorted(codex, key=lambda p: p.name):
        if m := _CODEX_NAME.fullmatch(path.name):
            add("codex", m[1], m[1], path, names.get(m[1], ""))
    seen: set[tuple[int, int]] = set()
    for pattern in ("*/*.jsonl", "*/*/subagents/agent-*.jsonl"):
        for path in sorted((homes.claude / "projects").glob(pattern)):
            info = _info(path)
            if info is None or (info.st_dev, info.st_ino) in seen:
                continue
            seen.add((info.st_dev, info.st_ino))
            native = path.parts[-3] if path.parts[-2] == "subagents" else path.stem
            name = native if native == path.stem else f"{native}/{path.stem}"
            add("claude", name, native, path)
    return found


# What a file raises that cannot be read or has another form.
_BROKEN: Final = (
    OSError,
    ValueError,
    EOFError,
    LookupError,
    TypeError,
    zstd.ZstdError,
)


def _info(path: Path) -> os.stat_result | None:
    try:
        return path.stat()
    except FileNotFoundError:
        return None


def mark(source: Source) -> list[list[int]]:
    """The revision of a session's files. The time of the change cannot be set back, as the other one can."""
    found = [info for path in source.files if (info := _info(path))]
    return [[i.st_ino, i.st_size, i.st_mtime_ns, i.st_ctime_ns] for i in found]


def _codex_names(path: Path) -> dict[str, str]:
    """The names Codex shows for its sessions. Without them a session is named after its first prompt."""
    names: dict[str, str] = {}
    try:
        lines = path.read_bytes().splitlines()
    except FileNotFoundError:
        return names
    for raw in lines:
        try:
            line = table_of(json.loads(raw))
        except ValueError:
            continue
        names[str(line.get("id"))] = line_of(line.get("thread_name"))
    return names


def above(source: Source) -> tuple[str, str]:
    """The session this one worked for, and the one it was forked from. It reads no more than the first line of a file, so
    this is known of all sessions before a word of any is written.
    A helper of Claude lies in a folder with the name of its session."""
    parent = fork = ""
    for path in source.files:
        if path.parts[-2] == "subagents":
            parent = f"claude:{path.parts[-3]}"
        elif source.id.startswith("codex:"):
            with suppress(*_BROKEN), opened(path) as stream:
                head = first_line(stream)
                if head.get("originator") not in rules.T3_NAMES:
                    parent = _codex_id(head.get("parent_thread_id")) or parent
                    fork = _codex_id(head.get("forked_from_id")) or fork
    return parent, fork


def _codex_id(native: object) -> str:
    return f"codex:{native}" if native else ""


def read(source: Source) -> Session:
    """What the files of a session hold beside the words T3 has. ``FileNotFoundError`` if one of them went just now.
    Two files of one session can hold the same piece."""
    from harness_core import history_claude, history_codex

    session = Session(source.title)
    session.parent, session.forked_from = above(source)
    take = history_codex.read if source.id.startswith("codex:") else history_claude.read
    for path in source.files:
        told, session.pieces = session.pieces, []
        try:
            take(path, session)
        except FileNotFoundError:
            raise
        except _BROKEN:
            session.unread += 1
        session.pieces = told + _rest(session.pieces, told, lambda piece: piece)
    return session


# A line in a form this version does not expect. It is counted, and the rest of the file is read.
ODD: Final = (AttributeError, LookupError, TypeError, ValueError)


def line_in(session: Session, raw: bytes) -> dict[str, Any]:
    """One line. One that cannot be read is counted, also half a line at the end of a file."""
    try:
        line = table_of(json.loads(raw))
        if line.get("type") in ("user", "assistant") or "timestamp" in line:
            datetime.fromisoformat(line["timestamp"])
        if line:
            return line
    except ValueError, TypeError, KeyError:
        pass
    session.unread += 1
    return {}


def torn(session: Session, raw: bytes) -> bool:
    """A line that is no whole object. It may have held words, so it is counted before looking for any."""
    line = raw.rstrip()
    torn = bool(line) and not line.endswith(b"}")
    session.unread += torn
    return torn


def text_in(raw: object) -> str:
    parts: list[str] = []
    for part in items_of(raw):
        if isinstance(text := part.get("text"), str):
            parts.append(text)
        elif part.get("type") in ("image", "local_image", "input_image", "document"):
            name = Path(str(part.get("path") or part.get("type"))).name
            parts.append(f"[attached: {line_of(name)}]")
    return "\n".join(filter(None, parts))


def opened(path: Path) -> IO[bytes]:
    opened = zstd.open if path.suffix == ".zst" else open
    return cast(IO[bytes], opened(path, "rb"))


def first_line(stream: IO[bytes]) -> dict[str, Any]:
    head = table_of(json.loads(stream.readline()))
    if head.get("type") != "session_meta":
        raise ValueError
    return {"timestamp": head.get("timestamp"), **table_of(head.get("payload"))}


def _rest(
    more: Iterable[Piece], taken: Iterable[Piece], what: Callable[[Piece], object]
) -> list[Piece]:
    """The pieces of ``more`` that ``taken`` lacks. Each one taken accounts for one that has the same ``what``."""
    have = Counter(map(what, taken))
    rest: list[Piece] = []
    for piece in more:
        if have[what(piece)] > 0:
            have[what(piece)] -= 1
        else:
            rest.append(piece)
    return rest
