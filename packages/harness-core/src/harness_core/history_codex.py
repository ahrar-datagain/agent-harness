"""What was said in the file of a Codex session."""

import json
import re
from bisect import bisect_left, insort
from collections import defaultdict
from collections.abc import Iterable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from harness_core import history_rules as rules
from harness_core.history_sessions import (
    ODD,
    Piece,
    Session,
    first_line,
    line_in,
    opened,
    text_in,
    torn,
    trimmed,
)
from harness_core.history_text import (
    answer_text,
    key_of,
    line_of,
    question_text,
    table_of,
    words_of,
)

_READ: Final = frozenset({"AgentMessage", "Plan", "UserMessage"})
"""Kinds of item in the file. One that is neither here nor in `_OUT` counts as unread."""
_OUT: Final = frozenset(
    """CollabAgentToolCall CommandExecution ContextCompaction DynamicToolCall EnteredReviewMode
    ExitedReviewMode Extension FileChange FunctionCallOutput ImageView McpToolCall Reasoning
    SubAgentActivity WebSearch""".split()
)
_TOGETHER: Final = timedelta(minutes=1)
"""Codex writes the forms of one message right after each other. Later the same words are another one."""
# Most of a file is command output. Look at the start of a line before reading it whole.
_ITEM: Final = re.compile(rb'"item":\{"type":"(\w+)"')
_WORDS: Final = (
    b'"item_completed"',
    b'"message"',
    b'"user_message"',
    b'"agent_message"',
    b'"request_user_input"',
    b'"turn_context"',
)


def read(path: Path, session: Session) -> None:
    """What stands before a place that can't be read was said all the same."""
    with opened(path) as stream:
        head = first_line(stream)
        if head.get("originator") in rules.T3_NAMES:
            session.by_t3 = True
            return
        reader = _Reader(session, head)
        try:
            for raw in stream:
                try:
                    reader.take(raw)
                except ODD:
                    session.unread += 1
        finally:
            reader.finish()


class _Reader:
    def __init__(self, session: Session, meta: dict[str, Any]) -> None:
        source: object = meta.get("source")
        child = "subagent" in table_of(source)
        self.typist = rules.typist(meta.get("originator"), source, child=child)
        self.session, self.pieces = session, list[Piece]()
        session.folder = session.folder or str(meta.get("cwd") or "")
        with suppress(TypeError, ValueError):
            session.begun = session.begun or _moment(meta["timestamp"])
        self.asked: dict[str, object] = {}
        self.events: list[Piece] = []
        """The same words in the form of older versions."""
        self.answers: list[Piece] = []
        """The same words as the model got them."""

    def take(self, raw: bytes) -> None:
        """Nothing is left out by `subagent_history_start_ordinal`: when Codex brings an older file into its new form, that number is wrong. A message with an author is from one agent to another."""
        if torn(self.session, raw):
            return
        if found := _ITEM.search(raw, 0, 600):
            kind = found[1].decode()
            if kind in _OUT:
                return
            if kind not in _READ:
                self.session.unread += 1
                return
        elif not any(word in raw for word in _WORDS) and not (
            self.asked and b'"function_call_output"' in raw
        ):
            return
        line = line_in(self.session, raw)
        body, at = table_of(line.get("payload")), line.get("timestamp")
        if not isinstance(at, str):
            return
        kind = body.get("type")
        if line.get("type") == "turn_context":
            self.session.agent = f"codex/{line_of(body.get('model'))}"
        elif kind == "item_completed":
            self.item(at, body["item"])
        elif kind == "message":
            self.message(at, body)
        elif kind == "agent_message" and "author" in body:
            origin = f"{body.get('id') or at}"
            self.add(origin, at, "Brief", text_in(body.get("content")))
        elif kind in ("user_message", "agent_message"):
            who = self.typist if kind == "user_message" else "Agent"
            self.events.append(self.piece(at, who, words_of(body.get("message"))))
        elif kind in ("function_call", "function_call_output"):
            self.question(at, body)

    def add(self, origin: str, at: str, who: str, text: str) -> None:
        if text := trimmed(text):
            self.pieces.append(Piece(origin, at, who, text))

    def piece(self, at: str, who: str, text: str) -> Piece:
        text = trimmed(text)
        return Piece(f"{at}:{key_of(text)}", at, who, text)

    def item(self, at: str, item: dict[str, Any]) -> None:
        kind, origin = item.get("type"), str(item.get("id"))
        if kind == "UserMessage":
            self.add(origin, at, self.typist, text_in(item.get("content")))
        elif kind == "AgentMessage":
            self.add(origin, at, "Agent", text_in(item.get("content")))
        elif kind == "Plan":
            self.add(origin, at, "Plan", words_of(item.get("text")))
        elif kind not in _OUT:
            self.session.unread += 1

    def message(self, at: str, body: dict[str, Any]) -> None:
        """Only the agent's side: what the model got in the user's role is more than a person typed."""
        text = text_in(body.get("content"))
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
            except ODD:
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
