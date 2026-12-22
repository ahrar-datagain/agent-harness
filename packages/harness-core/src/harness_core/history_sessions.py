"""What was said in Codex and Claude sessions that T3 did not run, and what a person typed at their prompts.

Both programs keep one file of JSON lines per session, and a list of the prompts typed in a terminal. T3 starts sessions
of its own with them and has their words, so a session or a part of one that carries T3's name is not read here.
`history_rules` says which lines count as said, and who said them.
"""

import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from collections.abc import Hashable, Iterable, Iterator, Mapping
from compression import zstd
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Final, Literal, NamedTuple, cast

from harness_core import history_rules as rules
from harness_core.history_text import (
    answer_text,
    items_of,
    key_of,
    line_of,
    question_text,
    table_of,
    words_of,
)

__all__ = [
    "MINUTE",
    "WAITED",
    "File",
    "Homes",
    "Piece",
    "Session",
    "Typed",
    "by_t3",
    "digest_of",
    "files",
    "join",
    "mark",
    "near",
    "prompts",
    "read",
]


class Homes(NamedTuple):
    codex: Path
    claude: Path


class File(NamedTuple):
    """One session file. ``native`` is the id by which T3 may know the session, or the session above this one."""

    id: str
    native: str
    path: Path
    title: str = ""


class Piece(NamedTuple):
    origin: str
    kind: str
    at: str
    who: str
    text: str


@dataclass(slots=True)
class Session:
    id: str
    native: str
    title: str = ""
    folder: str = ""
    agent: str = ""
    parent: str = ""
    forked_from: str = ""
    pieces: list[Piece] = field(default_factory=list[Piece])
    # (time, name) of each changed file, and (minute, reason) of what is left out.
    files: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    left_out: Counter[tuple[str, str]] = field(default_factory=Counter[tuple[str, str]])
    unknown: Counter[str] = field(default_factory=Counter[str])
    broken: int = 0

    def add(self, origin: str, kind: str, at: str, who: str, text: str) -> None:
        if text := _trim(text):
            self.pieces.append(Piece(origin, kind, at, who, text))
        else:
            self.leave(at, "empty")

    def leave(self, at: str, why: str) -> None:
        self.left_out[at[:16], why] += 1


def _trim(text: str) -> str:
    """T3 cuts blank lines and spaces around the words of a session. Only the same words are the same piece."""
    return text.rstrip().lstrip("\r\n")


class Typed(NamedTuple):
    """One line of a prompt list. ``piece`` is ``None`` for a bare command such as "/clear"."""

    id: str
    native: str
    folder: str
    piece: Piece | None


_CODEX_NAME: Final = re.compile(
    r"rollout-.*-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl(?:\.zst)?"
)


def files(homes: Homes) -> Iterator[File]:
    """Every session file. Codex names begin with the time, so a session comes before what was forked from it."""
    folders = (homes.codex / name for name in ("sessions", "archived_sessions"))
    found = [path for folder in folders for path in folder.rglob("rollout-*")]
    names = _codex_names(homes.codex / "session_index.jsonl") if found else {}
    for path in sorted(found, key=lambda p: p.name):
        if m := _CODEX_NAME.fullmatch(path.name):
            yield File(f"codex:{m[1]}", m[1], path, names.get(m[1], ""))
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
            yield File(f"claude:{name}", native, path)


def _info(path: Path) -> os.stat_result | None:
    try:
        return path.stat()
    except FileNotFoundError:
        return None


def mark(file: File) -> dict[str, int] | None:
    """The revision of a file: any change, also a replacement that keeps size and time, gives another one. ``None`` if
    the file is gone."""
    info = _info(file.path)
    return info and {
        "inode": info.st_ino,
        "size": info.st_size,
        "time": info.st_mtime_ns,
        "change": info.st_ctime_ns,
    }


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


def read(file: File) -> Session:
    """What a file holds beside the lines T3 wrote. ``ValueError``, ``OSError`` or ``EOFError`` if it is not as its program
    writes it."""
    return _codex(file) if file.id.startswith("codex:") else _claude(file)


# A line in a form this version does not expect. It is counted, and the rest of the file is read.
_ODD: Final = (AttributeError, LookupError, TypeError, ValueError)


def _load(session: Session, raw: bytes) -> dict[str, Any]:
    """One line. A half line at the end is still being written, and any other that cannot be read is counted."""
    try:
        line = table_of(json.loads(raw))
        if line.get("type") in ("user", "assistant") or "timestamp" in line:
            datetime.fromisoformat(line["timestamp"])
        if line:
            return line
    except ValueError, TypeError, KeyError:
        pass
    session.broken += raw.endswith(b"\n")
    return {}


def _torn(session: Session, raw: bytes) -> bool:
    """A whole line that is no whole object. It may have held words, so it is counted before looking for any."""
    torn = raw.endswith(b"\n") and not raw.rstrip().endswith(b"}")
    session.broken += torn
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


# --- Codex ---------------------------------------------------------------------------------------------------------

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


def _open(path: Path) -> IO[bytes]:
    opened = zstd.open if path.suffix == ".zst" else open
    return cast(IO[bytes], opened(path, "rb"))


def _head(stream: IO[bytes]) -> dict[str, Any]:
    head = table_of(json.loads(stream.readline()))
    if head.get("type") != "session_meta":
        raise ValueError
    return table_of(head.get("payload"))


def _codex(file: File) -> Session:
    with _open(file.path) as stream:
        reader = _Codex(file, _head(stream))
        for raw in stream:
            try:
                reader.take(raw)
            except _ODD:
                reader.session.broken += 1
    return reader.finish()


class _Codex:
    def __init__(self, file: File, meta: dict[str, Any]) -> None:
        by = meta.get("originator")
        source: object = meta.get("source")
        child = "subagent" in table_of(source)
        self.typist = rules.typist(by, source, child=child)
        self.start = meta.get("subagent_history_start_ordinal") or 0
        self.session = Session(file.id, file.native, file.title)
        self.session.folder = str(meta.get("cwd") or "")
        if parent := meta.get("parent_thread_id"):
            self.session.parent = f"codex:{parent}"
        if origin := meta.get("forked_from_id"):
            self.session.forked_from = f"codex:{origin}"
        self.asked: dict[str, object] = {}
        # The same words in the form of older versions, and as the model got them.
        self.events: list[Piece] = []
        self.answers: list[Piece] = []
        self.prompts: list[tuple[str, str]] = []

    def take(self, raw: bytes) -> None:
        if _torn(self.session, raw):
            return
        if found := _ITEM.search(raw, 0, 600):
            kind = found[1].decode()
            if kind in rules.CODEX_OUT:
                return
            if kind not in rules.CODEX_READ:
                self.session.unknown[kind] += 1
                return
        elif not any(word in raw for word in _CODEX_WORDS) and not (
            self.asked and b'"function_call_output"' in raw
        ):
            return
        line = _load(self.session, raw)
        body, at = table_of(line.get("payload")), line.get("timestamp")
        if not isinstance(at, str):
            return
        if line.get("ordinal", self.start) < self.start:
            self.session.leave(at, "copied from the session above")
            return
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
            text = _content(body.get("content"))
            self.session.add(origin, "message", at, "Brief", text)
        elif kind in ("user_message", "agent_message"):
            who = self.typist if kind == "user_message" else "Agent"
            self.events.append(self.piece(at, who, words_of(body.get("message"))))
        elif kind in ("function_call", "function_call_output"):
            self.question(at, body)

    def piece(self, at: str, who: str, text: str) -> Piece:
        text = _trim(text)
        return Piece(f"{at}:{key_of(who + text)}", "message", at, who, text)

    def item(self, at: str, item: dict[str, Any]) -> None:
        kind, origin, add = item.get("type"), str(item.get("id")), self.session.add
        if kind == "UserMessage":
            add(origin, "message", at, self.typist, _content(item.get("content")))
        elif kind == "AgentMessage":
            add(origin, "message", at, "Agent", _content(item.get("content")))
        elif kind == "Plan":
            add(origin, "plan", at, "Plan", words_of(item.get("text")))
        elif kind == "FileChange":
            self.session.files += [(at, line_of(name)) for name in item["changes"]]
        elif kind not in rules.CODEX_OUT:
            self.session.unknown[str(kind)] += 1

    def message(self, at: str, body: dict[str, Any]) -> None:
        text = _content(body.get("content"))
        if body.get("role") == "assistant" and text.strip():
            self.answers.append(self.piece(at, "Agent", text))
        elif body.get("role") == "user":
            self.prompts.append((at, _trim(text)))

    def question(self, at: str, body: dict[str, Any]) -> None:
        call = str(body.get("call_id"))
        if body.get("name") == "request_user_input":
            questions = json.loads(body["arguments"])["questions"]
            self.asked[call] = questions
            text = question_text(questions)
            self.session.add(f"request:{call}", "question", at, "Question", text)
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
            self.session.add(f"answer:{call}", "answer", at, who, text)

    def finish(self) -> Session:
        for more in (self.events, self.answers):
            self.session.pieces += _rest(more, self.session.pieces)
        # What the model got and nobody typed: the instructions, the surroundings, notices.
        typed = Counter(p.text for p in self.session.pieces if p.who == self.typist)
        for at, text in self.prompts:
            if typed[text] > 0:
                typed[text] -= 1
            else:
                self.session.leave(at, "context")
        return self.session


def _rest(more: Iterable[Piece], taken: Iterable[Piece]) -> list[Piece]:
    """The pieces of ``more`` that ``taken`` lacks. Each one taken accounts for one with the same words."""
    have = Counter(piece.text for piece in taken)
    rest: list[Piece] = []
    for piece in more:
        if have[piece.text] > 0:
            have[piece.text] -= 1
        else:
            rest.append(piece)
    return rest


# --- Claude --------------------------------------------------------------------------------------------------------

_BY_T3: Final = b'"entrypoint":"t3-code"'
_BY_OTHERS: Final = re.compile(rb'"entrypoint":"(?!t3-code")')
_CHUNK: Final = 1 << 23
_JOINT: Final = 4096


def by_t3(
    file: File, mark: Mapping[str, int], done: Mapping[str, Any]
) -> dict[str, Any] | None:
    """What to remember of a file that only T3 wrote, or ``None`` if it holds anything else.

    Codex names the program once, Claude on every line. Such a file of Claude can have a gigabyte, so with ``done`` from
    the last time only what came since is read, if the file goes on where it ended then."""
    if file.id.startswith("codex:"):
        with _open(file.path) as stream:
            return {} if _head(stream).get("originator") in rules.T3_NAMES else None
    end = cast(int, done.get("end", 0))
    if (
        done.get("inode") != mark["inode"]
        or end > mark["size"]
        or _before(file.path, end) != done.get("before")
    ):
        end = 0
    last = _only_t3(file.path, end)
    return None if last is None else {"end": last, "before": _before(file.path, last)}


def _before(path: Path, end: int) -> str:
    """A digest of the last bytes before a place in a file."""
    with path.open("rb") as stream:
        stream.seek(max(0, end - _JOINT))
        return hashlib.sha256(stream.read(min(end, _JOINT))).hexdigest()[:16]


def _only_t3(path: Path, start: int) -> int | None:
    """The end of the last whole line, if every line from ``start`` on that names its program names T3, and at least one
    of the file does. A quotation mark inside a text is escaped, so no text can look like the mark. A line that is still
    being written is left for the next time."""
    mine, rest, end = start > 0, b"", start
    with path.open("rb") as stream:
        stream.seek(start)
        while chunk := stream.read(_CHUNK):
            data = rest + chunk
            cut = data.rfind(b"\n") + 1
            whole, rest = data[:cut], data[cut:]
            if _BY_OTHERS.search(whole):
                return None
            mine = mine or _BY_T3 in whole
            end += cut
    return end if mine else None


def _claude(file: File) -> Session:
    child = "/" in file.id
    session = Session(file.id, file.native)
    session.parent = f"claude:{file.native}" if child else ""
    named = ""
    with file.path.open("rb") as stream:
        for raw in stream:
            if (
                _torn(session, raw)
                or _BY_T3 in raw
                or not any(
                    word in raw for word in (b'"user"', b'"assistant"', b'-title"')
                )
            ):
                continue
            line = _load(session, raw)
            kind = line.get("type")
            if kind == "custom-title":
                named = line_of(line.get("customTitle"))
            elif kind == "ai-title":
                session.title = line_of(line.get("aiTitle"))
            elif kind in ("user", "assistant") and isinstance(
                line.get("message"), dict
            ):
                session.folder = session.folder or str(line.get("cwd") or "")
                take = _claude_said if kind == "assistant" else _claude_got
                try:
                    take(session, line)
                except _ODD:
                    session.broken += 1
    session.title = named or session.title
    return session


def _claude_said(session: Session, line: dict[str, Any]) -> None:
    at, origin, message = line["timestamp"], str(line["uuid"]), line["message"]
    if line.get("isApiErrorMessage"):
        session.leave(at, "notice")
        return
    if model := line_of(message.get("model")):
        session.agent = f"claudeAgent/{model}"
    said: list[dict[str, object]] = []
    for n, part in enumerate(items_of(message.get("content"))):
        given = table_of(part.get("input"))
        if part.get("type") == "text":
            said.append(part)
        elif part.get("name") in rules.CLAUDE_EDITS:
            name = line_of(given.get("file_path") or given.get("notebook_path"))
            session.files += [(at, name)] if name else []
        elif part.get("name") == "AskUserQuestion":
            text = question_text(given.get("questions"))
            session.add(f"{origin}:{n}", "question", at, "Question", text)
        elif part.get("name") == "ExitPlanMode":
            text = words_of(given.get("plan"))
            session.add(f"{origin}:{n}", "plan", at, "Plan", text)
    if said:
        session.add(origin, "message", at, "Agent", _content(said))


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
        session.add(origin, "answer", at, who, text)
        return
    if any(part.get("type") == "tool_result" for part in items_of(content)):
        return
    text = content if isinstance(content, str) else _content(content)
    who = rules.claude_who(line, text, child=child)
    if who is None:
        session.leave(at, "notice")
    else:
        session.add(origin, "message", at, who, text)


# --- the prompt lists ----------------------------------------------------------------------------------------------

_PASTED: Final = re.compile(r"\[Pasted text #(\d+)(?: \+\d+ lines)?\]")
_BARE: Final = re.compile(r"/[\w:.-]+\s*")


def prompts(homes: Homes) -> tuple[dict[str, list[Typed]], dict[Path, int]]:
    """The typed prompts of each session, and for each list how many of its lines cannot be read."""
    found: defaultdict[str, list[Typed]] = defaultdict(list)
    broken: dict[Path, int] = {}
    for home, program in ((homes.codex, "codex"), (homes.claude, "claude")):
        path = home / "history.jsonl"
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            continue
        # What follows the last line end is still being written.
        rows = [_typed(r, cast(Any, program)) for r in data.split(b"\n")[:-1]]
        broken[path] = rows.count(None)
        for row in filter(None, rows):
            found[row.id].append(row)
    return found, broken


def digest_of(rows: Iterable[Typed]) -> str:
    """The revision of a session's typed prompts."""
    whole = json.dumps([row.piece and (row.piece.at, row.piece.text) for row in rows])
    return hashlib.sha256(whole.encode("utf-8", "replace")).hexdigest()[:16]


def _typed(raw: bytes, program: Literal["codex", "claude"]) -> Typed | None:
    try:
        line = cast(dict[str, Any], json.loads(raw))
        if program == "codex":
            native, seconds, text = line["session_id"], line["ts"], line["text"]
        else:
            native, seconds = line["sessionId"], line["timestamp"] / 1000
            text = _unfold(line["display"], line.get("pastedContents"))
        at = datetime.fromtimestamp(seconds, UTC).isoformat(timespec="milliseconds")
        if not isinstance(text, str) or not isinstance(native, str):
            return None
    except ValueError, TypeError, KeyError, OverflowError, OSError:
        return None
    piece = Piece(f"prompt:{at}:{key_of(text)}", "prompt", at, "Owner", text)
    empty = not text.strip() or _BARE.fullmatch(text)
    folder = str(line.get("project") or "")
    return Typed(f"{program}:{native}", native, folder, None if empty else piece)


def _unfold(text: str, pasted: object) -> str:
    """Put pasted text back in its place. Of some the program kept only a digest: their mark stays."""
    parts = table_of(pasted)

    def put(found: re.Match[str]) -> str:
        content = table_of(parts.get(found[1])).get("content")
        return content if isinstance(content, str) else found[0]

    return _PASTED.sub(put, text)


def near(
    mine: Iterable[tuple[Hashable, float]],
    theirs: Mapping[Hashable, list[float]],
    *windows: float,
) -> set[int]:
    """Which of ``mine`` is one of ``theirs``: the same words by the same side, the nearest in time, each for one. The
    narrow window goes first, so that the words of another day never take the place of a copy."""
    found: set[int] = set()
    rows = list(mine)
    for window in windows:
        for n, (words, at) in enumerate(rows):
            if n in found or not (there := theirs.get(words)):
                continue
            nearest = min(there, key=lambda t: abs(t - at))
            if abs(nearest - at) <= window:
                there.remove(nearest)
                found.add(n)
    return found


# Two copies of one message lie seconds apart: T3 and the program each note when they got it.
MINUTE: Final = 60.0
# A prompt typed while the agent works waits for its turn, and stands in the session's file only then.
WAITED: Final = 24 * 3600.0


def join(session: Session, prompts: Iterable[Typed]) -> tuple[Counter[str], set[str]]:
    """Add the prompts of the list that the session's file lacks. Returns why others were not added, and the origins of
    those that the file has."""

    def at(piece: Piece) -> tuple[str, float]:
        words = " ".join(piece.text.split())
        return words, datetime.fromisoformat(piece.at).timestamp()

    counts = Counter[str]()
    typed: list[Piece] = []
    for prompt in prompts:
        session.folder = session.folder or prompt.folder
        if prompt.piece is None:
            counts["command"] += 1
        else:
            typed.append(prompt.piece)
    have: defaultdict[Hashable, list[float]] = defaultdict(list)
    for words, when in (at(p) for p in session.pieces if p.who == "Owner"):
        have[words].append(when)
    same = near(map(at, typed), have, MINUTE, WAITED) if have else set[int]()
    counts["same as a message"] += len(same)
    session.pieces += [p for n, p in enumerate(typed) if n not in same]
    return counts, {typed[n].origin for n in same}
