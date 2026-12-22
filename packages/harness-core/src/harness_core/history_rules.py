"""What the daily text takes from T3, what it leaves out, and which secrets it replaces.

`VERSION` names these decisions. The list beside each thread's text stores it, so a later check knows which rules
produced a digest. It is made from this file and the shared leak rules: any change here is a new version.

The shared leak rules decide what blocks a push, so they accept a written password only in a form that is almost never
something else. Here a false hit costs one word in a text. The extra rules therefore cover what people type in a
sentence. They belong to the history only and change no other check.
"""

import hashlib
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final

from harness_core.leak import Ruleset
from harness_core.leak.builtins import BUILTIN_DIGEST, TOKEN_CLASSES

__all__ = [
    "CLAUDE_EDITS",
    "CODEX_OUT",
    "CODEX_READ",
    "ITEMS_OUT",
    "ITEMS_READ",
    "LABELS",
    "REASONING",
    "T3_NAMES",
    "VERSION",
    "Redactor",
    "claude_who",
    "typist",
    "who",
]

VERSION: Final = hashlib.sha256(
    Path(__file__).read_bytes() + str(BUILTIN_DIGEST).encode()
).hexdigest()[:16]

# T3 stores what an agent thinks aloud as a message with this mark in its id.
REASONING: Final = "%3Athinking%3A"
# T3's items hold more than was said. These are read for the words or names they carry. Questions, approvals and the
# results of subagents are read from tables of their own, where the answers are.
ITEMS_READ: Final = (
    "file_change",
    "handoff_request",
    "link_request",
    "proposed_plan",
    "secret_request",
)
# These are left out: command output and contents, reasoning, and T3's own notes about the run. The words of
# `assistant_message` and `user_message` are in the message table. A type in neither list is reported, never ignored.
ITEMS_OUT: Final = (
    "approval_request",
    "assistant_message",
    "checkpoint",
    "command_execution",
    "compaction",
    "dynamic_tool",
    "error",
    "feedback_request",
    "file_search",
    "handoff",
    "notification",
    "reasoning",
    "run_interrupt_request",
    "run_interrupt_result",
    "subagent",
    "system_notice",
    "thread_created",
    "todo_list",
    "user_input_request",
    "user_message",
    "web_search",
)


# Sessions of Codex and Claude that T3 runs carry one of these names. T3 has their words.
T3_NAMES: Final = frozenset({"T3 Code", "t3-code"})
# Programs in which a person types. In any other, a script or an agent wrote the prompt.
_TYPED_IN: Final = frozenset(
    {
        "Codex Desktop",
        "claude-desktop",
        "claude-vscode",
        "cli",
        "codex-tui",
        "codex_cli_rs",
        "codex_vscode",
    }
)
# The kinds of item in a Codex session file, read or left out. One in neither list is reported.
CODEX_READ: Final = frozenset({"AgentMessage", "FileChange", "Plan", "UserMessage"})
CODEX_OUT: Final = frozenset(
    {
        "CommandExecution",
        "ContextCompaction",
        "DynamicToolCall",
        "Extension",
        "FunctionCallOutput",
        "ImageView",
        "McpToolCall",
        "Reasoning",
        "SubAgentActivity",
        "WebSearch",
    }
)
CLAUDE_EDITS: Final = frozenset({"Edit", "MultiEdit", "NotebookEdit", "Write"})
# Claude puts its own notes in the user's role.
_CLAUDE_NOTE: Final = re.compile(
    r"\s*(?:<(?:command-|local-command|bash-|task-notification|system-reminder)|\[Request interrupted|Caveat: )"
)


def typist(program: object, source: object, *, child: bool) -> str:
    """Who typed a session's prompts: the owner, or for a script, an agent or a subagent the one who briefed it."""
    return (
        "Owner" if not child and program in _TYPED_IN and source != "exec" else "Brief"
    )


def claude_who(line: dict[str, Any], text: str, *, child: bool) -> str | None:
    """Who wrote a line that Claude stores in the user's role. ``None`` for Claude's own notes."""
    turn = line.get("turnOrigin")
    if turn == "peer" or text.lstrip().startswith("<teammate-message"):
        return "Brief"
    if (
        line.get("isMeta")
        or line.get("isCompactSummary")
        or line.get("promptSource") == "system"
        or turn not in (None, "human", "sdk")
        or _CLAUDE_NOTE.match(text)
    ):
        return None
    return typist(line.get("entrypoint"), None, child=child or turn == "sdk")


def who(role: str, by: object, schedule: object) -> str:
    """Agents and the server also write in the user's role. T3 names the creator. Before it did, only people wrote."""
    if role != "user":
        return "Agent" if role == "assistant" else "System"
    if schedule is not None:
        return "Schedule"
    if by in (None, "user"):
        return "Owner"
    return "Brief" if by == "agent" else "System"


_PASSWORD: Final = (
    r"(?:pass(?:word|wort|wd|phrase|code)|pwd|kennwort|contrase[nñ]a|mot de passe)"
)
# "is", "was", "=" and the same word in the other languages spoken here.
_IS: Final = r"(?:is|was|are|hai|ist|es|est|to|=>|->|:=|[:=→])"
_QUOTE: Final = r"[\"'`*_“”‘’]{0,3}"
_VALUE: Final = r"[^\s\"`“”<>]{3,128}"

_STATED: Final = re.compile(
    rf"(?i)(?<![\w/.-]){_PASSWORD}{_QUOTE}"
    r"(?:[ \t]+(?:for|of|on|to|ka|ki)[ \t][^\n.!?:=]{1,40}?)?"
    rf"[ \t]{{0,4}}{_IS}[ \t]{{0,4}}(?:(?:now|still|just|simply)[ \t]+)?{_QUOTE}(?P<v>{_VALUE})"
)
_NEAR: Final = re.compile(
    rf"(?i)(?<![\w/.-])(?:{_PASSWORD}s?|log(?:in|[ \t]in)|sign[ \t-]?in|credentials?|creds)(?![\w/-])"
)
_NEAR_WIDTH: Final = 64
_TOKEN: Final = re.compile(r"[^\s\"'`“”<>()\[\]{},;|]{6,128}")
_PIN: Final = re.compile(
    r"(?i)(?P<before>\b[\w-]+[ \t]+)?\b(?:pin|otp|code)\b(?:[ \t]+(?:number|for[ \t][^\n.!?:=\d]{1,30}?))?"
    r"[ \t]{0,3}(?:is|was|hai|ist|[:=])?[ \t]{0,3}[\"'`*]{0,3}(?P<v>\d{4,8})(?![\w.,/-]*\d)"
)
_PIN_AFTER: Final = re.compile(
    r"(?i)(?<![\w.,/#-])(?P<v>\d{4,8})[ \t]+is[ \t]+(?:the|your|my|our)[ \t]+(?:[\w-]+[ \t]+)?(?:pin|otp|code)\b"
)
# "exit code 1234", "error code 10060", "zip code 90210" and the like are not secrets.
_OTHER_CODES: Final = frozenset(
    "area country dial error exit http postal post reason response result return source status zip".split()
)
_ORDINARY: Final = frozenset(
    """a about above absent again all allowed already also always an and any anything as asked at available back bad be
    because been before being below blank both but by can changed clear correct could different do does done each
    either empty enough enter exactly expired false field fine for form from given gone good has have here hidden if
    in incorrect input invalid it its just kept known less like long lost made masked maybe me missing more must my
    necessary needed never new no none not nothing now null of off ok okay old on one only optional or our out over
    part plain present prompt public ready redacted required reset right safe same secret secure seen sent set shared
    short shown so some still stored strong such text that the their them then there they this to too true unknown
    unset until up used valid visible we weak what when where which who why will with without wrong yes yet you your""".split()
)
_ORDINARY_ENDING: Final = re.compile(r"[a-z]{2,}(?:ed|ing|ly|able|ible|ory)")
_NOT_A_VALUE: Final = re.compile(
    r"(?i)[*•.x_-]+|\$.*|%.*|\{.*|\[secret|https?://.*|[~.]{0,2}/.*|[\w./-]+\.[a-z]{1,5}(?::\d+)*"
)
_NUMBERISH: Final = re.compile(
    r"(?i)[#~v]?\d[\d.,:/x-]*(?:[a-z]{1,4}|%)?|[a-z]{1,4}-?\d{1,5}"
)

LABELS: Final = {
    "stated": "password",
    "near": "possible password",
    "pin": "code",
}
_CLASSES: Final = frozenset(TOKEN_CLASSES)


def _clip(value: str) -> str:
    """A full stop or bracket after a value belongs to the sentence. "!" may belong to the password."""
    return value.rstrip(".,;:?)]}'*_’")


def _stated(text: str) -> Iterator[tuple[int, int]]:
    for m in _STATED.finditer(text):
        value = _clip(m["v"])
        low = value.lower().rstrip("!")
        if (
            len(value) < 3
            or low in _ORDINARY
            or _ORDINARY_ENDING.fullmatch(low)
            or _NOT_A_VALUE.match(value)
        ):
            continue
        yield m.start("v"), m.start("v") + len(value)


def _looks_random(value: str) -> bool:
    if _NOT_A_VALUE.fullmatch(value) or _NUMBERISH.fullmatch(value) or "/" in value:
        return False
    letters = any(c.isalpha() for c in value)
    digits = any(c.isdigit() for c in value)
    signs = any(c in "!@#$%^&*?+=~" for c in value)
    return letters and (digits or signs) and "_" not in value.strip("_")


def _near(text: str) -> Iterator[tuple[int, int]]:
    for m in _NEAR.finditer(text):
        stop = text.find("\n", m.end(), m.end() + _NEAR_WIDTH)
        for word in _TOKEN.finditer(
            text, m.end(), stop if stop >= 0 else m.end() + _NEAR_WIDTH + 128
        ):
            if word.start() > m.end() + _NEAR_WIDTH:
                break
            value = _clip(word[0])
            if len(value) >= 6 and _looks_random(value):
                yield word.start(), word.start() + len(value)


def _pins(text: str) -> Iterator[tuple[int, int]]:
    for m in _PIN.finditer(text):
        if (m["before"] or "").strip().lower() not in _OTHER_CODES:
            yield m.span("v")
    for m in _PIN_AFTER.finditer(text):
        yield m.span("v")


class Redactor:
    """Replace each secret by a note that names its kind. ``counts`` holds how many of each kind were replaced."""

    def __init__(self) -> None:
        self._rules = Ruleset.local(classes=_CLASSES)
        self.counts: Counter[str] = Counter()

    def spans(self, text: str) -> list[tuple[int, int, str]]:
        found = [
            (start, end, pid.removeprefix("token.") + " secret")
            for start, end, pid in self._rules.spans(text, denylist=False)
        ]
        for kind, find in (("stated", _stated), ("near", _near), ("pin", _pins)):
            found += [(start, end, LABELS[kind]) for start, end in find(text)]
        found.sort(key=lambda span: (span[0], -span[1]))
        merged: list[tuple[int, int, str]] = []
        for start, end, label in found:
            if merged and start < merged[-1][1]:
                first, last, kept = merged[-1]
                merged[-1] = (first, max(last, end), kept)
            else:
                merged.append((start, end, label))
        return merged

    def __call__(self, text: str, *, count: bool = True) -> str:
        out: list[str] = []
        at = 0
        for start, end, label in self.spans(text):
            self.counts[label] += count
            out += (text[at:start], f"[{label} removed]")
            at = end
        return "".join((*out, text[at:])) if out else text
