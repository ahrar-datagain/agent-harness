"""Colophon's own program that stays, for whoever asks many questions about tickets. A start of its command costs half a second of a
processor and more, an answer here a hundredth. Only what reads goes there. What has no answer there is asked with the command."""

import contextlib
import json
import subprocess
import threading
import time
from collections.abc import Generator, Sequence
from typing import Any, Final

from harness_core import colophon_tickets

LONGEST_S: Final = 20
AGAIN_S: Final = 60
"""So long nobody starts it again after it has ended."""
WRONG: Final = 3
"""After so many answers in a row that say nothing it is ended, for instance because its sign-in has changed."""
_HELLO: Final = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "agent-harness", "version": "1"}}  # fmt: skip


def _asked(args: Sequence[str]) -> tuple[str, dict[str, Any]] | None:
    """The same question in its words, or None for whatever writes or has other words."""
    match args:
        case ["issue", "view", key, "--json"]:
            return "get_issue", {"key": key}
        case ["context", "view", key, "--json"]:
            return "get_issue_context", {"key": key}
        case ["work", "list", key, "--limit", most]:
            return "list_issue_work", {"key": key, "limit": int(most)}
        case ["work", "list", key, "--cursor", after, "--limit", most]:
            return "list_issue_work", {"key": key, "cursor": after, "limit": int(most)}
        case _:
            return None


class Staying:
    def __init__(self) -> None:
        self.one = threading.Lock()
        self.program: subprocess.Popen[str] | None = None
        self.rests = 0.0
        self.number = self.wrong = 0

    def answers(self, args: Sequence[str]) -> Any:
        """What Colophon says to this, or None if the command has to be asked."""
        if not (asked := _asked(args)):
            return None
        with self.one:
            with contextlib.suppress(LookupError, OSError, ValueError):
                if self._runs():
                    found = self._asks("tools/call", {"name": asked[0], "arguments": asked[1]})  # fmt: skip
                    said, self.wrong = json.loads(found["content"][0]["text"]), 0
                    return said
            self.wrong += 1
            if self.wrong >= WRONG:
                self.ends()
        return None

    def _runs(self) -> bool:
        if self.program and self.program.poll() is None:
            return True
        if time.monotonic() < self.rests:
            return False
        self.ends()
        self.rests = time.monotonic() + AGAIN_S
        who = colophon_tickets.whoami()
        if not who.workspace_subdomain or not who.binary:
            return False
        self.program = subprocess.Popen([who.binary, "mcp", "--workspace", who.workspace_subdomain], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, start_new_session=True)  # fmt: skip
        self.wrong = 0
        if self._asks("initialize", _HELLO):
            return True
        self.ends()
        return False

    def _asks(self, method: str, words: dict[str, Any]) -> dict[str, Any]:
        """Its answer, or nothing if it is an error. If none comes in time it is ended, so that a late one isn't taken for the next."""
        program, self.number = self.program, self.number + 1
        if not program or not program.stdin or not program.stdout:
            return {}
        late = threading.Timer(LONGEST_S, program.kill)
        late.start()
        try:
            program.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.number, "method": method, "params": words}) + "\n")  # fmt: skip
            program.stdin.flush()
            for line in program.stdout:
                said = json.loads(line)
                if said.get("id") == self.number:
                    found: dict[str, Any] = said.get("result") or {}
                    return {} if found.get("isError") else found
        except AttributeError, OSError, ValueError:
            self.ends()
        finally:
            late.cancel()
        return {}

    def ends(self) -> None:
        if program := self.program:
            self.program = None
            program.kill()
            with contextlib.suppress(OSError, ValueError, subprocess.TimeoutExpired):
                program.communicate(timeout=5)


@contextlib.contextmanager
def staying() -> Generator[None]:
    """For as long as this lasts, this process asks one program that stays."""
    one = Staying()
    colophon_tickets.stays = one.answers
    try:
        yield
    finally:
        colophon_tickets.stays = None
        one.ends()
