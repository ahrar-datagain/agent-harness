"""The separate PreToolUse shell adapter for uncommitted work. Never grants permission or rewrites a call."""

import json
import signal
import sys
import time
from pathlib import Path
from types import FrameType
from typing import Any

from harness_core import inbox

EVENT = "PreToolUse"
VERSION = "v1"
TOOLS = {"claude": "Bash", "codex": "Bash", "antigravity": "run_command"}
UNAVAILABLE = "Uncommitted work could not be checked. Inspect the checkout and staged changes before proceeding."
TIMED_OUT = "The check for uncommitted work timed out. Inspect the checkout and staged changes before proceeding."
BUDGET = 3.0  # Leave room to report failure before the provider's five seconds.


class _Deadline(Exception):
    """Only the adapter's own timer, distinct from a failed operation."""


def _late(_number: int, _frame: FrameType | None) -> None:
    raise _Deadline


def _warn(acp: bool, text: str) -> inbox.Object:
    # Antigravity accepts a reason here. injectSteps is for later events.
    return {"reason": text} if acp else inbox.context(EVENT, False, text)


def answer(provider: str, event: dict[str, Any], until: float) -> inbox.Object:
    acp = provider == "antigravity"
    if event.get("hookEventName" if acp else "hook_event_name") != EVENT:
        return {}
    if acp:
        tool, fields = event["toolCall"]["name"], event["toolCall"]["args"]
    else:
        tool, fields = event["tool_name"], event["tool_input"]
    if tool != TOOLS[provider]:
        return {}
    command = fields["CommandLine" if acp else "command"]
    if not isinstance(command, str):
        raise ValueError
    if "git" not in command:
        return {}
    from harness_core.guard import operation

    cwd = event.get("cwd")
    folder = Path(cwd) if isinstance(cwd, str) else Path()
    if not operation.possible(command, folder):
        return {}
    overrides = {
        fields[k] for k in ("Cwd", "cwd", "workdir") if fields.get(k) is not None
    }
    if len(overrides) > 1 or not folder.is_absolute() or fields.get("env"):
        return _warn(acp, UNAVAILABLE)
    if overrides:
        workdir = overrides.pop()
        if not isinstance(workdir, str) or not workdir:
            return _warn(acp, UNAVAILABLE)
        folder = folder / workdir
    from harness_core import installation, paths
    from harness_core.errors import HarnessError
    from harness_core.guard import discard

    try:
        config = paths.resolve()
        # An approved command can still point at the previous release. A
        # retired installation has no authority to issue a refusal.
        module = Path(__file__).resolve()
        if module.is_relative_to(
            config.data / "runtime"
        ) and not installation.runs_from_installed(config, module):
            return _warn(acp, UNAVAILABLE)
        verdict = discard.decide(command, folder, until)
    except ValueError, IndexError, OSError, HarnessError:
        return _warn(acp, discard.UNKNOWN)
    if time.monotonic() >= until:
        return _warn(acp, TIMED_OUT)
    if verdict.refusal:
        return inbox.deny(acp, verdict.refusal)
    return _warn(acp, verdict.warning) if verdict.warning else {}


def hook() -> None:
    """One fresh process per event, independent of the listener and its queue."""
    provider = sys.argv[-1]
    acp = provider == "antigravity"
    signal.signal(signal.SIGALRM, _late)
    signal.setitimer(signal.ITIMER_REAL, BUDGET)
    try:
        until = time.monotonic() + BUDGET
        if sys.argv[2] != EVENT or sys.argv[-2] != VERSION or provider not in TOOLS:
            raise ValueError
        reply = answer(provider, json.load(sys.stdin.buffer), until)
    except _Deadline:
        reply = _warn(acp, TIMED_OUT)
    except Exception:
        # A broken dependency, a timeout and bad input are coverage gaps. No
        # diagnostics containing commands or file data go back to the model.
        reply = _warn(acp, UNAVAILABLE)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    print(json.dumps(reply), flush=True)
