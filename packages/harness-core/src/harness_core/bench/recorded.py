"""What a recorded conversation holds for the bench: the agent's steps, one line each, and what it showed.

A file only grows, and most of it is what tools gave back. So each run begins where the last one stopped, and looks at a line
before it reads it whole."""

from __future__ import annotations

import compression.zstd as zstd
import hashlib
import json
import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Final, NamedTuple

from harness_core import history_known, history_state
from harness_core.bench import others
from harness_core.history_text import items_of, table_of

PIECE: Final = 256 << 20
"""So much of a file one program reads at a time. One conversation can be several gigabytes long."""
_LOOKED_AT: Final = 2000
_SECRET: Final = 200
"""A known secret is at most that long. So much behind the cut is looked at as well, because it could begin before it."""
_LONG: Final = 20_000
"""More than that of one message no part needs."""
_HUGE: Final = 3_000_000
"""Nobody types that much, and a picture is no words."""
_NEAR_S: Final = 900.0
"""So long a message may have waited before the agent got it."""
_SIGNS: Final = re.compile(r"\W+")
_MUTE: Final = frozenset({"TodoWrite", "TaskCreate", "TaskUpdate", "ToolSearch"})
"""These only keep the agent's own list, or load a tool."""


class Task(NamedTuple):
    """A piece of a file, for one program."""

    path: str
    session: str
    codex: bool
    begin: int
    end: int
    since: float
    """What was before this is in a moment already."""


class Step(NamedTuple):
    id: str
    at: float
    line: str
    folder: str
    session: str
    """The one it was first taken in. A copy of a conversation repeats its steps with the same ID, time and words."""


class Shown(NamedTuple):
    id: str
    at: float
    text: str
    ended: bool
    session: str


class Read(NamedTuple):
    task: Task
    to: int
    """Behind the last whole line that began in this piece, or nothing if none did."""
    steps: list[Step]
    shown: list[Shown]


type Typed = Mapping[str, Sequence[tuple[float, str]]]
"""When and in which thread a person typed something, by how it begins (`start_of`)."""


class Sought(NamedTuple):
    """A conversation that T3 doesn't know, or no longer: a thread that gets a new one forgets the one before."""

    path: str
    codex: bool
    begin: int


def when(at: str) -> float:
    return datetime.fromisoformat(at).timestamp()


def cut(text: object, most: int) -> str:
    one = " ".join(str(text).split())
    return one if len(one) <= most else one[: most - 1] + "…"


type Clean = Callable[[str], str]


def _called(name: str, given: dict[str, Any], clean: Clean) -> str:
    """One line on what a step did: what it touched, and how the command begins. Half a password is one that nobody finds any more,
    so known secrets go out before anything is cut."""

    def of(*keys: str, most: int = 300) -> str:
        said = next((str(given[key]) for key in keys if given.get(key)), "")
        return kept(said, most)

    def kept(said: str, most: int) -> str:
        return cut(clean(" ".join(said[:_LOOKED_AT].split())[: most + _SECRET]), most)

    bare = name.rpartition("__")[2]
    if bare in _MUTE:
        return ""
    if bare == "Bash":
        return f"shell: {of('description', most=110)} | {of('command', most=170)}"
    if bare in ("Read", "Edit", "Write", "NotebookEdit", "MultiEdit"):
        return f"{bare}: {of('file_path', 'notebook_path', 'path', 'absolutepath')}"
    if bare in ("Grep", "Glob"):
        return f"{bare}: {of('pattern', most=80)} in {of('path') or '.'}"
    if bare in ("Agent", "Task", "delegate_task"):
        return f"starts a helper: {of('title', 'description', most=120)} | {of('task', 'prompt', most=200)}"
    if bare in ("t3_thread_send", "SendMessage"):
        return f"writes to another agent: {of('message', most=200)}"
    if bare == "t3_thread_launch":
        return f"starts a new thread: {of('title', most=120)} | {of('message', 'prompt', most=200)}"
    if bare == "send_to_user":
        return "tells the person something"
    if "search" in bare.lower() or "fetch" in bare.lower():
        if asked := of("query", "url", most=160):
            return f"web: {asked}"
    return f"{bare}: {kept(json.dumps(given, ensure_ascii=False), 150)}"


def _text(raw: object) -> str:
    parts = [x.get("text") for x in items_of(raw)]
    return "\n".join(x for x in parts if isinstance(x, str)).strip()


def _name(*parts: str) -> str:
    return hashlib.sha256("\n".join(parts).encode("utf-8", "replace")).hexdigest()[:24]


class _Reader:
    """Lines come in, steps and messages go out."""

    def __init__(self, task: Task, clean: Clean) -> None:
        self.task, self.clean = task, clean
        self.steps, self.shown = list[Step](), list[Shown]()

    def new(self, name: str, at: float) -> bool:
        return at >= self.task.since and name not in _seen

    def step(self, name: str, at: float, line: str, folder: str, whose: str) -> None:
        _seen.add(name)
        if line:
            self.steps.append(Step(name, at, line, folder, whose))

    def message(self, of: str, at: float, text: str, ended: bool, whose: str) -> None:
        name = _name(of, text)
        if text and (self.new(name, at) or (ended and at >= self.task.since)):
            _seen.add(name)
            said = self.clean(text)
            said = said if len(said) <= _LONG else f"…{said[-_LONG:]}"
            self.shown.append(Shown(name, at, said, ended, whose))

    # --- Claude ------------------------------------------------------------------------------------------------------

    def claude(self, raw: bytes) -> None:
        if b'"type":"assistant"' not in raw or not (
            b'"type":"tool_use"' in raw or b'"type":"text"' in raw
        ):
            return
        line = json.loads(raw)
        if (
            line.get("type") != "assistant"
            or line.get("isSidechain")
            or line.get("isApiErrorMessage")
        ):
            return
        at, message = when(line["timestamp"]), line["message"]
        whose = str(table_of(line.get("forkedFrom")).get("sessionId") or "")
        # Only this says that the turn was over with it. In between it is `tool_use`.
        ended = message.get("stop_reason") in ("end_turn", "stop_sequence")
        for part in items_of(message.get("content")):
            if part.get("type") == "tool_use":
                if self.new(name := str(part["id"]), at):
                    given = table_of(part.get("input"))
                    did = _called(str(part["name"]), given, self.clean)
                    self.step(name, at, did, line.get("cwd") or "", whose)
            elif part.get("type") == "text":
                of = str(message.get("id"))
                self.message(of, at, str(part.get("text")).strip(), ended, whose)

    # --- Codex -------------------------------------------------------------------------------------------------------

    def codex(self, raw: bytes) -> None:
        head = raw[:400]
        if b'"task_complete"' in head:
            self._over(json.loads(raw)["payload"])
        if b'"item_completed"' not in head:
            return
        line = json.loads(raw)
        at, item = when(line["timestamp"]), line["payload"]["item"]
        kind, name = item.get("type"), str(item.get("id"))
        folder = str(item.get("cwd") or "").removeprefix("file://")
        if kind == "AgentMessage":
            self.message(name, at, _text(item.get("content")), False, "")
            return
        if not self.new(name, at):
            return
        match kind:
            case "CommandExecution":
                words = [str(one) for one in item.get("command") or ()]
                words = words[2:] if words[1:2] in (["-lc"], ["-c"]) else words
                did = _called("Bash", {"command": " ".join(words)}, self.clean)
                self.step(name, at, did, folder, "")
            case "McpToolCall":
                did = _called(
                    str(item.get("tool")), table_of(item.get("arguments")), self.clean
                )
                self.step(name, at, did, folder, "")
            case "FileChange":
                changed = ", ".join(item.get("changes") or {})
                self.step(name, at, f"Edit: {cut(changed, 300)}", folder, "")
            case "Extension":
                asked = item.get("query") or item.get("kind")
                self.step(
                    name, at, f"web: {cut(self.clean(str(asked)), 160)}", folder, ""
                )
            case "SubAgentActivity":
                did = f"helper: {cut(item.get('kind'), 60)}"
                self.step(name, at, did, folder, "")
            case _:
                pass

    def _over(self, turn: dict[str, Any]) -> None:
        """Codex says at the end of a turn what its last message was. A turn that was stopped has no such line."""
        last = self.clean(str(turn.get("last_agent_message") or "").strip())
        for n in range(len(self.shown) - 1, max(-1, len(self.shown) - 4), -1):
            if last and self.shown[n].text == last:
                self.shown[n] = self.shown[n]._replace(ended=True)
                return

    # --- any other provider, from T3 ----------------------------------------------------------------------------------

    def other(self, row: others.Row, ended: bool) -> None:
        name, kind, when_, about, _, _, folder = row
        text, tool, given, title, file, pattern = json.loads(about)
        at = when(when_)
        if kind == others.MESSAGE:
            self.message(name, at, str(text or "").strip(), ended, "")
            return
        # Each provider writes the names of what it gives a tool in its own way.
        asked = {key.lower(): value for key, value in table_of(given).items()}
        match kind:
            case "command_execution":
                did = _called("Bash", {"command": given, "description": title}, self.clean)  # fmt: skip
            case "file_change":
                did = _called("Edit", {"file_path": file}, self.clean)
            case "file_search":
                did = _called("Grep", {"pattern": pattern}, self.clean)
            case "dynamic_tool":
                did = _called(str(tool or "tool").replace(".", "__"), asked, self.clean)
            case "web_search":
                did = f"web: {cut(self.clean(str(title or pattern or '')), 160)}"
            case _:
                did = f"helper: {cut(self.clean(str(title or '')), 120)}"
        if self.new(name, at):
            self.step(name, at, did, folder, "")


def of_t3(thread: str, rows: Sequence[others.Row], since: float) -> Read:
    """What T3 has kept of a thread, in the same form as a recorded conversation. A run that ended well was over with its last message."""
    if _clean is None:
        start()
    assert _clean is not None
    last = {row[4]: row[0] for row in rows if row[1] == others.MESSAGE and row[5] == "completed"}  # fmt: skip
    reader = _Reader(Task("", thread, False, 0, 0, since), _clean)
    for row in rows:
        with suppress(ValueError, LookupError, TypeError, AttributeError):
            reader.other(row, last.get(row[4]) == row[0])
    return Read(reader.task, 0, reader.steps, reader.shown)


def _lines(
    stream: IO[bytes] | zstd.ZstdFile, task: Task
) -> Iterator[tuple[int, bytes]]:
    """The lines that begin in this piece, each with where it ends."""
    if task.begin:
        # The piece before this one reads the line that lies across the border.
        stream.seek(task.begin - 1)
        stream.readline()
    at = stream.tell()
    while at < task.end and (raw := stream.readline()).endswith(b"\n"):
        at += len(raw)
        yield at, raw


def start_of(text: str) -> str:
    """How a message begins, however it was wrapped. A short one says nothing about where it was typed."""
    said = _SIGNS.sub("", text[:400]).lower()[:40]
    return said if len(said) >= 12 else ""


def _said(raw: bytes, codex: bool) -> tuple[float, list[str]]:
    """What a line says that somebody has said to the agent, also what waited in the queue."""
    line = json.loads(raw)
    if codex:
        return when(line["timestamp"]), [_text(line["payload"]["item"].get("content"))]
    told = table_of(line.get("message")).get("content") or line.get("content")
    told = told or table_of(line.get("attachment")).get("prompt")
    said = [told] if isinstance(told, str) else [str(x.get("text") or "") for x in items_of(told)]  # fmt: skip
    return when(line["timestamp"]), said


def find(sought: Sought) -> str:
    """The thread in which a person typed what stands in this conversation, at the same time. The same words alone prove nothing: a
    lead hands them on to its helpers."""
    marks = (b'"UserMessage"',) if sought.codex else (b'"type":"user"', b'"queue-operation"', b'"queued_command"')  # fmt: skip
    path = Path(sought.path)
    with suppress(FileNotFoundError, zstd.ZstdError, EOFError):
        with zstd.open(path) if path.suffix == ".zst" else path.open("rb") as stream:
            stream.seek(sought.begin)
            for raw in stream:
                if len(raw) > _HUGE or b'"tool_use_id"' in raw or not any(one in raw for one in marks):  # fmt: skip
                    continue
                with suppress(ValueError, LookupError, TypeError, AttributeError):
                    at, said = _said(raw, sought.codex)
                    for typed, thread in (x for text in said for x in _typed.get(start_of(text), ())):  # fmt: skip
                        if abs(typed - at) < _NEAR_S:
                            return thread
    return ""


_clean: Clean | None = None
_seen: set[str] = set()
"""What this program has handed on already. Copies of a long conversation repeat it, and the work goes into cleaning each line."""
_typed: Typed = {}


def start(typed: Typed | None = None) -> None:
    """In each program that reads: after everybody else, and with the secrets this machine knows."""
    global _clean, _typed
    os.nice(15)
    _typed = typed or {}
    config = history_state.settings()
    state = history_state.look(config)
    known = history_known.Known(config.secrets, state.secrets if state else None)
    _clean = history_known.Redactor(known)


def read(task: Task) -> Read:
    """A line in a form nobody knows is left out. A file that has gone is empty: Claude and Codex clear up at any time."""
    if _clean is None:
        start()
    assert _clean is not None
    reader, to = _Reader(task, _clean), 0
    take = reader.codex if task.codex else reader.claude
    path = Path(task.path)
    with suppress(FileNotFoundError, zstd.ZstdError, EOFError):
        with zstd.open(path) if path.suffix == ".zst" else path.open("rb") as stream:
            for to, raw in _lines(stream, task):
                with suppress(ValueError, LookupError, TypeError, AttributeError):
                    take(raw)
    return Read(task, to, reader.steps, reader.shown)
