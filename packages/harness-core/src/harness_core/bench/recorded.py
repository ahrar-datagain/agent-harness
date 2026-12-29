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
_LOOKED_AT: Final = 2000
_SECRET: Final = 200
_LONG: Final = 20_000
_HUGE: Final = 3_000_000
_NEAR_S: Final = 900.0
_SIGNS: Final = re.compile(r"\W+")
_MUTE: Final = frozenset({"TodoWrite", "TaskCreate", "TaskUpdate", "ToolSearch"})


class Task(NamedTuple):
    path: str
    session: str
    codex: bool
    begin: int
    end: int
    since: float


class Step(NamedTuple):
    id: str
    at: float
    line: str
    folder: str
    session: str


class Shown(NamedTuple):
    id: str
    at: float
    text: str
    ended: bool
    session: str


class Read(NamedTuple):
    task: Task
    to: int
    steps: list[Step]
    shown: list[Shown]


type Typed = Mapping[str, Sequence[tuple[float, str]]]


class Sought(NamedTuple):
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
        last = self.clean(str(turn.get("last_agent_message") or "").strip())
        for n in range(len(self.shown) - 1, max(-1, len(self.shown) - 4), -1):
            if last and self.shown[n].text == last:
                self.shown[n] = self.shown[n]._replace(ended=True)
                return

    def other(self, row: others.Row, ended: bool) -> None:
        name, kind, when_, about, _, _, folder = row
        text, tool, given, title, file, pattern = json.loads(about)
        at = when(when_)
        if kind == others.MESSAGE:
            self.message(name, at, str(text or "").strip(), ended, "")
            return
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
    if task.begin:
        stream.seek(task.begin - 1)
        stream.readline()
    at = stream.tell()
    while at < task.end and (raw := stream.readline()).endswith(b"\n"):
        at += len(raw)
        yield at, raw


def start_of(text: str) -> str:
    said = _SIGNS.sub("", text[:400]).lower()[:40]
    return said if len(said) >= 12 else ""


def _said(raw: bytes, codex: bool) -> tuple[float, list[str]]:
    line = json.loads(raw)
    if codex:
        return when(line["timestamp"]), [_text(line["payload"]["item"].get("content"))]
    told = table_of(line.get("message")).get("content") or line.get("content")
    told = told or table_of(line.get("attachment")).get("prompt")
    said = [told] if isinstance(told, str) else [str(x.get("text") or "") for x in items_of(told)]  # fmt: skip
    return when(line["timestamp"]), said


def find(sought: Sought) -> str:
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
_typed: Typed = {}


def start(typed: Typed | None = None) -> None:
    global _clean, _typed
    os.nice(15)
    _typed = typed or {}
    config = history_state.settings()
    state = history_state.look(config)
    known = history_known.Known(config.secrets, state.secrets if state else None)
    _clean = history_known.Redactor(known)


def read(task: Task) -> Read:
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
