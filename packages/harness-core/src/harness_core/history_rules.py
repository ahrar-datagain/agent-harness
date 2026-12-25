"""What the daily text takes from T3, Codex and Claude, what it leaves out, and who said it.

`VERSIONS` names the code that decides what the text has of a source: one for T3, one for Codex and one for Claude. A source is
read again when its own changes.
"""

import hashlib
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

__all__ = [
    "REASONING",
    "T3_NAMES",
    "VERSIONS",
    "claude_who",
    "code",
    "typist",
    "versions",
    "who",
]

# The parts of `history_sessions.py` that belong to one program begin with a line like this.
_PART: Final = re.compile(r"^# --- (Codex|Claude) -+$", re.MULTILINE)


def code() -> dict[str, str]:
    """All code that decides what the text has of a source: which words it takes, whose they are, how they are cut, compared
    and written. What replaces secrets is not here. When that changes, all files of the text are cleaned."""
    names = ("", "_days", "_rules", "_sessions", "_t3", "_text")
    folder = Path(__file__).parent
    return {n: (folder / f"history{n}.py").read_text("utf-8") for n in names}


def versions(code: Mapping[str, str]) -> dict[str, str]:
    """What belongs to one source alone counts for that one. Everything else counts for all of them, so also what nobody has
    put into a part."""
    code = dict(code)
    t3 = code.pop("_t3")
    code["_sessions"], *parts = _PART.split(code["_sessions"])
    own = {"t3": t3, **dict(zip(map(str.lower, parts[::2]), parts[1::2], strict=True))}
    shared = "".join(text for _, text in sorted(code.items()))
    return {
        name: hashlib.sha256(f"{shared}{text}".encode()).hexdigest()[:16]
        for name, text in own.items()
    }


VERSIONS: Final = versions(code())

# T3 stores what an agent thinks aloud as a message with this mark in its id.
REASONING: Final = "%3Athinking%3A"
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
