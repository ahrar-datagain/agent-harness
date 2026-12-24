"""Discourage unattended approvals. A terminal and its environment cannot authenticate a person."""

import os
import sys

_AGENT_MARKERS = (
    "AI_AGENT",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_THREAD_ID",
    "CODEX_SHELL",
)


def refusal(*, output_redirected: bool = False) -> str | None:
    """Explain a refused interaction without disclosing any variable's value."""
    for name in _AGENT_MARKERS:
        if name in os.environ:
            return (
                f"This terminal was started by an agent ({name} is set). "
                "Open a normal terminal and run the command there."
            )
    if not (
        sys.stdin.isatty()
        and (sys.stdout.isatty() or output_redirected and sys.stderr.isatty())
    ):
        return "Open a normal terminal and run the command there without pipes or redirection."
    return None


def person_present() -> bool:
    """Return whether the command may ask for interactive confirmation."""
    return refusal() is None
