"""What the daily text takes from T3, what it leaves out, and which secrets it replaces.

`VERSION` names these decisions. The list beside each thread's text stores it, so a later check knows which rules
produced a digest. It is made from this file, `credential_text`, which says what a secret is, and `history_known`, which
finds it again elsewhere: any change in them, or in the shared leak rules, is a new version.
"""

import hashlib
import re
from collections import Counter
from pathlib import Path
from typing import Any, Final

from harness_core import credential_text, history_known

__all__ = [
    "CLAUDE_EDITS",
    "CODEX_OUT",
    "CODEX_READ",
    "ITEMS_OUT",
    "ITEMS_READ",
    "REASONING",
    "T3_NAMES",
    "T3_VERSION",
    "VERSION",
    "Redactor",
    "claude_who",
    "typist",
    "who",
]

VERSION: Final = hashlib.sha256(
    Path(__file__).read_bytes()
    + credential_text.VERSION.encode()
    + history_known.VERSION.encode()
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
# Of a file that only T3 wrote nothing else is read, so no other rule can change what is known about it.
T3_VERSION: Final = hashlib.sha256(repr(sorted(T3_NAMES)).encode()).hexdigest()[:16]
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
# The kinds of item in a Codex session file, read or left out. One in neither list is reported. What an agent told its
# helper is in the helper's session, and what a review found is in the message that follows.
CODEX_READ: Final = frozenset({"AgentMessage", "FileChange", "Plan", "UserMessage"})
CODEX_OUT: Final = frozenset(
    {
        "CollabAgentToolCall",
        "CommandExecution",
        "ContextCompaction",
        "DynamicToolCall",
        "EnteredReviewMode",
        "ExitedReviewMode",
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


class Redactor:
    """Replace each secret by a note that names its kind. ``counts`` holds how many of each kind were replaced.

    With ``known`` it also replaces values that a text named as a secret before, and remembers those of this text."""

    def __init__(self, known: history_known.Known | None = None) -> None:
        self.counts: Counter[str] = Counter()
        self.known = known

    def spans(self, text: str) -> list[tuple[int, int, str]]:
        """The places to replace and the kind of each. Only what is clearly a secret: this text is there to be read."""
        merged: list[tuple[int, int, str]] = []
        for start, end, kind, sure in credential_text.find(text):
            if not sure:
                continue
            if self.known is not None:
                self.known.learn(kind, text[start:end])
            if merged and start < merged[-1][1]:
                first, last, kept = merged[-1]
                merged[-1] = (first, max(last, end), kept)
            else:
                merged.append((start, end, kind))
        return merged

    def __call__(self, text: str, *, count: bool = True) -> str:
        out: list[str] = []
        at = 0
        for start, end, kind in self.spans(text):
            self.counts[kind] += count
            out += (text[at:start], credential_text.note(kind))
            at = end
        text = "".join((*out, text[at:])) if out else text
        if self.known is None:
            return text
        return self.known.clean(text, self.counts if count else None)
