import os
import sys

from harness_core import actor

_AGENT_MARKERS = (
    "AI_AGENT",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_THREAD_ID",
    "CODEX_SHELL",
)
_ONLY_AGENTS = ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_ROOT_CONVERSATION_ID", "T3CODE_LISTENER_OWNER")


def refusal() -> str | None:
    found = [name for name in _AGENT_MARKERS if name in os.environ]
    found += [name for name in (*_ONLY_AGENTS, *actor.others(os.environ)) if os.environ.get(name)]
    if found:
        return f"This terminal was started by an agent ({found[0]} is set). Open a normal terminal and run the command there."
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return "Open a normal terminal and run the command there without pipes or redirection."
    return None
