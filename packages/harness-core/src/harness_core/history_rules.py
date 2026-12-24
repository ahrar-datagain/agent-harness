"""What the daily text takes from T3, Codex and Claude, what it leaves out, and who said it.

`VERSION` names all code that decides what a source has said. A source is read again when that changes.
"""

import hashlib
import re
from pathlib import Path
from typing import Any, Final

__all__ = [
    "CODEX_OUT",
    "CODEX_READ",
    "ITEMS_OUT",
    "ITEMS_READ",
    "REASONING",
    "T3_NAMES",
    "VERSION",
    "claude_who",
    "typist",
    "who",
]

VERSION: Final = hashlib.sha256(
    b"".join(
        Path(__file__).with_name(f"history_{name}.py").read_bytes()
        for name in ("rules", "text", "t3", "sessions")
    )
).hexdigest()[:16]

# T3 stores what an agent thinks aloud as a message with this mark in its id.
REASONING: Final = "%3Athinking%3A"
# T3's items hold more than was said. These are read for the words they carry. Questions, approvals and the results of
# subagents are read from tables of their own, where the answers are.
ITEMS_READ: Final = (
    "handoff_request",
    "link_request",
    "proposed_plan",
    "secret_request",
)
# These are left out: command output and contents, changed files, which Git has, reasoning, and T3's own notes about the
# run. The words of `assistant_message` and `user_message` are in the message table. A type in neither list is counted as unread, never ignored.
ITEMS_OUT: Final = tuple(
    """approval_request assistant_message checkpoint command_execution compaction dynamic_tool error
    feedback_request file_change file_search handoff notification reasoning run_interrupt_request
    run_interrupt_result subagent system_notice thread_created todo_list user_input_request user_message
    web_search""".split()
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
# The kinds of item in a Codex session file, read or left out. One in neither list is counted as unread. What an agent told its
# helper is in the helper's session, and what a review found is in the message that follows.
CODEX_READ: Final = frozenset({"AgentMessage", "Plan", "UserMessage"})
CODEX_OUT: Final = frozenset(
    """CollabAgentToolCall CommandExecution ContextCompaction DynamicToolCall EnteredReviewMode
    ExitedReviewMode Extension FileChange FunctionCallOutput ImageView McpToolCall Reasoning
    SubAgentActivity WebSearch""".split()
)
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
