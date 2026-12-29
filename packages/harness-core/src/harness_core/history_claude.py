"""What was said in the file of a Claude session."""

from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

from harness_core import history_rules as rules
from harness_core.history_sessions import (
    ODD,
    Session,
    line_in,
    text_in,
    torn,
)
from harness_core.history_text import (
    answer_text,
    items_of,
    line_of,
    question_text,
    table_of,
    words_of,
)

_BY_T3: Final = b'"entrypoint":"t3-code"'
"""Each line names its program. Inside a text a quotation mark is escaped, so no text looks like this."""
_WORDS: Final = (b'"user"', b'"assistant"', b'-title"', b'"queued_command"')


def read(path: Path, session: Session) -> None:
    named = ""
    with path.open("rb") as stream:
        for raw in stream:
            if _BY_T3 in raw:
                session.by_t3 = True
                continue
            if torn(session, raw) or not any(word in raw for word in _WORDS):
                continue
            line = line_in(session, raw)
            kind = line.get("type")
            if kind == "custom-title":
                named = line_of(line.get("customTitle"))
            elif kind == "ai-title":
                session.title = line_of(line.get("aiTitle"))
            elif take := _taker(line):
                session.folder = session.folder or str(line.get("cwd") or "")
                try:
                    take(session, line)
                except ODD:
                    session.unread += 1
    session.title = named or session.title


def _taker(
    line: dict[str, Any],
) -> Callable[[Session, dict[str, Any]], None] | None:
    if line.get("type") == "attachment":
        given = table_of(line.get("attachment"))
        waited = given.get("type"), given.get("commandMode")
        return _waited if waited == ("queued_command", "prompt") else None
    if not isinstance(line.get("message"), dict):
        return None
    return {"user": _got, "assistant": _said}.get(str(line.get("type")))


def _waited(session: Session, line: dict[str, Any]) -> None:
    """What somebody wrote while Claude was working. Claude takes it in between two steps and stores it here alone, never as a
    message too."""
    given = table_of(line["attachment"])
    raw, by = given.get("prompt"), table_of(given.get("origin")).get("kind")
    text = raw if isinstance(raw, str) else text_in(raw)
    told = {**line, "turnOrigin": by, "isMeta": given.get("isMeta")}
    who = rules.claude_who(told, text, child=bool(line.get("isSidechain")))
    if who is not None:
        session.add(str(line["uuid"]), line["timestamp"], who, text)


def _said(session: Session, line: dict[str, Any]) -> None:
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
        session.add(origin, at, "Agent", text_in(said))


def _got(session: Session, line: dict[str, Any]) -> None:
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
    text = content if isinstance(content, str) else text_in(content)
    who = rules.claude_who(line, text, child=child)
    if who is not None:
        session.add(origin, at, who, text)
