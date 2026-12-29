"""What was said in Codex and Claude sessions.

Both programs keep a file of JSON lines for each session. T3 starts sessions of its own with them. Each program notes who
did: Codex once for a file, Claude in every line. T3 has those words, so what carries its name is not read here.
`history_rules` says which lines count as said, and who said them.
"""

import json
import os
import re
from bisect import bisect_left, insort
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from compression import zstd
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Any, Final, NamedTuple, cast
from zoneinfo import ZoneInfo

from harness_core import history_rules as rules
from harness_core.history_text import (
    NAMELESS,
    Entry,
    Said,
    answer_text,
    clean,
    items_of,
    key_of,
    line_of,
    project_of,
    question_text,
    table_of,
    words_of,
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
    # The session this one worked for, and the one it was forked from.
    parent: str = ""
    forked_from: str = ""
    pieces: list[Piece] = field(default_factory=list[Piece])
    # When it began. Nothing that was said in another session later can be copied in it.
    begun: datetime | None = None
    # Lines and whole files that could not be read, and items of a kind this version does not know.
    unread: int = 0
    # Whether T3 wrote any of it.
    by_t3: bool = False

    def add(self, origin: str, at: str, who: str, text: str) -> None:
        if text := _trim(text):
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


def _trim(text: str) -> str:
    return text.rstrip().lstrip("\r\n")


_CODEX_NAME: Final = re.compile(
    r"rollout-.*-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl(?:\.zst)?"
)


def sources(homes: Homes) -> dict[str, Source]:
    """Every session there is. A session comes before what was forked from it, because Codex begins a file's name with
    the time."""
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
            # One project's folder can be reached by two names, and Claude deletes old files at any time.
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
    this is known of all sessions before a word of any is written."""
    parent = fork = ""
    for path in source.files:
        if path.parts[-2] == "subagents":
            # A helper of Claude lies in a folder with the name of the session above it.
            parent = f"claude:{path.parts[-3]}"
        elif source.id.startswith("codex:"):
            with suppress(*_BROKEN), _open(path) as stream:
                head = _head(stream)
                if head.get("originator") not in rules.T3_NAMES:
                    parent = _codex_id(head.get("parent_thread_id")) or parent
                    fork = _codex_id(head.get("forked_from_id")) or fork
    return parent, fork


def _codex_id(native: object) -> str:
    return f"codex:{native}" if native else ""


def read(source: Source) -> Session:
    """What the files of a session hold beside the words T3 has. ``FileNotFoundError`` if one of them went just now."""
    session = Session(source.title)
    session.parent, session.forked_from = above(source)
    take = _codex if source.id.startswith("codex:") else _claude
    for path in source.files:
        told, session.pieces = session.pieces, []
        try:
            take(path, session)
        except FileNotFoundError:
            raise
        except _BROKEN:
            session.unread += 1
        # Two files of one session can hold the same piece.
        session.pieces = told + _rest(session.pieces, told, lambda piece: piece)
    return session


# A line in a form this version does not expect. It is counted, and the rest of the file is read.
_ODD: Final = (AttributeError, LookupError, TypeError, ValueError)


def _load(session: Session, raw: bytes) -> dict[str, Any]:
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


def _torn(session: Session, raw: bytes) -> bool:
    """A line that is no whole object. It may have held words, so it is counted before looking for any."""
    line = raw.rstrip()
    torn = bool(line) and not line.endswith(b"}")
    session.unread += torn
    return torn


def _content(raw: object) -> str:
    parts: list[str] = []
    for part in items_of(raw):
        if isinstance(text := part.get("text"), str):
            parts.append(text)
        elif part.get("type") in ("image", "local_image", "input_image", "document"):
            name = Path(str(part.get("path") or part.get("type"))).name
            parts.append(f"[attached: {line_of(name)}]")
    return "\n".join(filter(None, parts))


def _open(path: Path) -> IO[bytes]:
    opened = zstd.open if path.suffix == ".zst" else open
    return cast(IO[bytes], opened(path, "rb"))


def _head(stream: IO[bytes]) -> dict[str, Any]:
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


# --- Codex ---------------------------------------------------------------------------------------------------------

# The kinds of item in a Codex session file, read or left out. One in neither list is counted as unread. What an agent told its
# helper is in the helper's session, and what a review found is in the message that follows.
_CODEX_READ: Final = frozenset({"AgentMessage", "Plan", "UserMessage"})
_CODEX_OUT: Final = frozenset(
    """CollabAgentToolCall CommandExecution ContextCompaction DynamicToolCall EnteredReviewMode
    ExitedReviewMode Extension FileChange FunctionCallOutput ImageView McpToolCall Reasoning
    SubAgentActivity WebSearch""".split()
)
# Codex writes the forms of one message right after each other. The same words later are another message.
_TOGETHER: Final = timedelta(minutes=1)
# Most of a file is command output. Look at the start of a line before reading it whole.
_ITEM: Final = re.compile(rb'"item":\{"type":"(\w+)"')
_CODEX_WORDS: Final = (
    b'"item_completed"',
    b'"message"',
    b'"user_message"',
    b'"agent_message"',
    b'"request_user_input"',
    b'"turn_context"',
)


def _codex(path: Path, session: Session) -> None:
    with _open(path) as stream:
        head = _head(stream)
        if head.get("originator") in rules.T3_NAMES:
            session.by_t3 = True
            return
        reader = _Codex(session, head)
        try:
            for raw in stream:
                try:
                    reader.take(raw)
                except _ODD:
                    session.unread += 1
        finally:
            # What stands before a place that cannot be read was said all the same.
            reader.finish()


class _Codex:
    def __init__(self, session: Session, meta: dict[str, Any]) -> None:
        source: object = meta.get("source")
        child = "subagent" in table_of(source)
        self.typist = rules.typist(meta.get("originator"), source, child=child)
        self.session, self.pieces = session, list[Piece]()
        session.folder = session.folder or str(meta.get("cwd") or "")
        with suppress(TypeError, ValueError):
            session.begun = session.begun or _moment(meta["timestamp"])
        self.asked: dict[str, object] = {}
        # The same words in the form of older versions, and as the model got them.
        self.events: list[Piece] = []
        self.answers: list[Piece] = []

    def take(self, raw: bytes) -> None:
        if _torn(self.session, raw):
            return
        if found := _ITEM.search(raw, 0, 600):
            kind = found[1].decode()
            if kind in _CODEX_OUT:
                return
            if kind not in _CODEX_READ:
                self.session.unread += 1
                return
        elif not any(word in raw for word in _CODEX_WORDS) and not (
            self.asked and b'"function_call_output"' in raw
        ):
            return
        line = _load(self.session, raw)
        body, at = table_of(line.get("payload")), line.get("timestamp")
        if not isinstance(at, str):
            return
        # `subagent_history_start_ordinal` says where a helper's own words begin. When Codex brings an older file into its new
        # form, it does not know that and puts the number after the last line. So nothing is left out for it.
        kind = body.get("type")
        if line.get("type") == "turn_context":
            self.session.agent = f"codex/{line_of(body.get('model'))}"
        elif kind == "item_completed":
            self.item(at, body["item"])
        elif kind == "message":
            self.message(at, body)
        elif kind == "agent_message" and "author" in body:
            # One agent to another. The program's own notices to an agent have no author.
            origin = f"{body.get('id') or at}"
            self.add(origin, at, "Brief", _content(body.get("content")))
        elif kind in ("user_message", "agent_message"):
            who = self.typist if kind == "user_message" else "Agent"
            self.events.append(self.piece(at, who, words_of(body.get("message"))))
        elif kind in ("function_call", "function_call_output"):
            self.question(at, body)

    def add(self, origin: str, at: str, who: str, text: str) -> None:
        if text := _trim(text):
            self.pieces.append(Piece(origin, at, who, text))

    def piece(self, at: str, who: str, text: str) -> Piece:
        text = _trim(text)
        return Piece(f"{at}:{key_of(text)}", at, who, text)

    def item(self, at: str, item: dict[str, Any]) -> None:
        kind, origin = item.get("type"), str(item.get("id"))
        if kind == "UserMessage":
            self.add(origin, at, self.typist, _content(item.get("content")))
        elif kind == "AgentMessage":
            self.add(origin, at, "Agent", _content(item.get("content")))
        elif kind == "Plan":
            self.add(origin, at, "Plan", words_of(item.get("text")))
        elif kind not in _CODEX_OUT:
            self.session.unread += 1

    def message(self, at: str, body: dict[str, Any]) -> None:
        # What the model got in the user's role is more than a person typed, so only the agent's side is taken here.
        text = _content(body.get("content"))
        if body.get("role") == "assistant" and text.strip():
            self.answers.append(self.piece(at, "Agent", text))

    def question(self, at: str, body: dict[str, Any]) -> None:
        call = str(body.get("call_id"))
        if body.get("name") == "request_user_input":
            questions = json.loads(body["arguments"])["questions"]
            self.asked[call] = questions
            self.add(f"request:{call}", at, "Question", question_text(questions))
        elif call in self.asked:
            questions = self.asked.pop(call)
            who, text = "System", f"Not answered\n{question_text(questions)}"
            try:
                replies = json.loads(body["output"])["answers"]
                given = {k: v["answers"] for k, v in replies.items()}
            except _ODD:
                given = {}
            if any(given.values()):
                who, text = self.typist, answer_text(questions, given)
            self.add(f"answer:{call}", at, who, text)

    def finish(self) -> None:
        for more in (self.events, self.answers):
            self.pieces += [p for p in _only_here(more, self.pieces) if p.text]
        self.session.pieces += self.pieces


def _moment(at: str) -> datetime:
    return datetime.fromisoformat(at).astimezone(UTC)


def _only_here(more: Iterable[Piece], taken: Iterable[Piece]) -> list[Piece]:
    """The pieces of ``more`` that are no other form of one that is ``taken``. Each of those accounts for one."""
    times: defaultdict[tuple[str, str], list[datetime]] = defaultdict(list)
    for piece in taken:
        insort(times[piece.who, piece.text], _moment(piece.at))
    only: list[Piece] = []
    for piece in more:
        at, others = _moment(piece.at), times[piece.who, piece.text]
        i = bisect_left(others, at)
        near = min(
            others[max(i - 1, 0) : i + 1], key=lambda t: abs(t - at), default=None
        )
        if near is not None and abs(near - at) <= _TOGETHER:
            del others[bisect_left(others, near)]
        else:
            only.append(piece)
    return only


# --- Claude --------------------------------------------------------------------------------------------------------

# Every line names its program. A quotation mark inside a text is escaped, so no text can look like this.
_BY_T3: Final = b'"entrypoint":"t3-code"'
_CLAUDE_WORDS: Final = (b'"user"', b'"assistant"', b'-title"', b'"queued_command"')


def _claude(path: Path, session: Session) -> None:
    named = ""
    with path.open("rb") as stream:
        for raw in stream:
            if _BY_T3 in raw:
                session.by_t3 = True
                continue
            if _torn(session, raw) or not any(word in raw for word in _CLAUDE_WORDS):
                continue
            line = _load(session, raw)
            kind = line.get("type")
            if kind == "custom-title":
                named = line_of(line.get("customTitle"))
            elif kind == "ai-title":
                session.title = line_of(line.get("aiTitle"))
            elif take := _claude_take(line):
                session.folder = session.folder or str(line.get("cwd") or "")
                try:
                    take(session, line)
                except _ODD:
                    session.unread += 1
    session.title = named or session.title


def _claude_take(
    line: dict[str, Any],
) -> Callable[[Session, dict[str, Any]], None] | None:
    if line.get("type") == "attachment":
        given = table_of(line.get("attachment"))
        waited = given.get("type"), given.get("commandMode")
        return _claude_waited if waited == ("queued_command", "prompt") else None
    if not isinstance(line.get("message"), dict):
        return None
    return {"user": _claude_got, "assistant": _claude_said}.get(str(line.get("type")))


def _claude_waited(session: Session, line: dict[str, Any]) -> None:
    """What somebody wrote while Claude was working. Claude takes it in between two steps and stores it here alone, never as a
    message too."""
    given = table_of(line["attachment"])
    raw, by = given.get("prompt"), table_of(given.get("origin")).get("kind")
    text = raw if isinstance(raw, str) else _content(raw)
    told = {**line, "turnOrigin": by, "isMeta": given.get("isMeta")}
    who = rules.claude_who(told, text, child=bool(line.get("isSidechain")))
    if who is not None:
        session.add(str(line["uuid"]), line["timestamp"], who, text)


def _claude_said(session: Session, line: dict[str, Any]) -> None:
    at, origin, message = line["timestamp"], str(line["uuid"]), line["message"]
    if line.get("isApiErrorMessage"):
        return
    if model := line_of(message.get("model")):
        session.agent = f"claudeAgent/{model}"
    said: list[dict[str, object]] = []
    for n, part in enumerate(items_of(message.get("content"))):
        given = table_of(part.get("input"))
        if part.get("type") == "text":
            said.append(part)
        elif part.get("name") == "AskUserQuestion":
            text = question_text(given.get("questions"))
            session.add(f"{origin}:{n}", at, "Question", text)
        elif part.get("name") == "ExitPlanMode":
            session.add(f"{origin}:{n}", at, "Plan", words_of(given.get("plan")))
    if said:
        session.add(origin, at, "Agent", _content(said))


def _claude_got(session: Session, line: dict[str, Any]) -> None:
    at, origin, content = (
        line["timestamp"],
        str(line["uuid"]),
        line["message"].get("content"),
    )
    result = table_of(line.get("toolUseResult"))
    child = bool(line.get("isSidechain"))
    if answers := table_of(result.get("answers")):
        text = answer_text(result.get("questions"), answers)
        who = rules.typist(line.get("entrypoint"), None, child=child)
        session.add(origin, at, who, text)
        return
    if any(part.get("type") == "tool_result" for part in items_of(content)):
        return
    text = content if isinstance(content, str) else _content(content)
    who = rules.claude_who(line, text, child=child)
    if who is not None:
        session.add(origin, at, who, text)
