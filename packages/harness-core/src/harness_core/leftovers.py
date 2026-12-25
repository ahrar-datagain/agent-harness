"""What a command of an agent has left running after it has ended. Only a machine whose settings name a program that stops such
things looks for them:

    [listener]
    leftovers = ["/usr/bin/python3", "~/tools/clean.py", "left"]

What a command starts belongs to it as long as its shell runs. After that it is adopted by the manager of this user. So it is
enough to look at the few that were adopted, and nothing has to be put into a command before. The program is started only if there
is something, gets the list as JSON, and decides itself what has to stay. What it prints is told to the agent."""

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Final

type Tags = Mapping[str, str]

LOOKS_AGAIN_S: Final = 60
_PROC: Final = Path("/proc")
_MINE: Final = "CLAUDE_CODE_SESSION_ID"
_COMMAND: Final = "CLAUDE_CODE_EXECPATH"
"""Claude gives this to a command alone."""
_ELSE: Final = "CLAUDE_PROJECT_DIR"
"""And this to hooks and to tool servers. They may leave something running."""
_AGENT: Final = "CLAUDE_PID"
_TAGS: Final = (_MINE, _COMMAND, _ELSE, _AGENT)

_others: dict[int, float] = {}
"""Programs that are no command's, and when that was seen. It can't change while they run, so for a minute they aren't read
again."""


def _managers() -> list[int]:
    """Who adopts what nobody waits for any more: the first program of the machine, and the manager of this user."""
    me = os.getuid()
    its = f"/sys/fs/cgroup/user.slice/user-{me}.slice/user@{me}.service/init.scope/cgroup.procs"
    try:
        # Its helper for sign-ins stands there as well, and has no children.
        return [1, *map(int, Path(its).read_text().split())]
    except OSError:
        return [1]


def _children(pid: int) -> Iterator[int]:
    try:
        for task in (_PROC / str(pid) / "task").iterdir():
            yield from map(int, (task / "children").read_text().split())
    except OSError:
        return


def _tags(pid: int) -> Tags:
    """Only commands with both an agent and a session can be ours. Skip decoding unrelated environments."""
    try:
        data = (_PROC / str(pid) / "environ").read_bytes()
    except OSError:
        return {}
    if b"CLAUDE_PID=" not in data or b"CLAUDE_CODE_SESSION_ID=" not in data:
        return {}
    pairs = (
        row.decode(errors="replace").partition("=")
        for row in data.split(b"\0")
        if row.startswith(b"CLAUDE_")
    )
    return {name: value for name, _, value in pairs if name in _TAGS}


def _group(pid: int) -> str:
    try:
        return (_PROC / str(pid) / "cgroup").read_text().rpartition("::")[2].strip()
    except OSError:
        return ""


def _started(pid: int) -> int:
    """When it began, in the clock of the machine. With the number this names one program for good. 0 if it is gone or only
    waits to be cleared away."""
    try:
        rest = (_PROC / str(pid) / "stat").read_text().rpartition(")")[2].split()
    except OSError:
        return 0
    return 0 if rest[0] in "ZX" else int(rest[19])


def _goes_on(pid: int, agent: int) -> bool:
    """Whether the command that it belongs to may still run, which is one in the background then. Each command has a shell that
    leads a session of its own. Whoever has left that session belongs to nobody that can be found, so any that runs counts."""
    try:
        leader = os.getsid(pid)
    except OSError:
        return True
    if leader != pid:
        return bool(_started(leader))
    return any(_session(one) == one and _is_shell(one) for one in _children(agent))


def _session(pid: int) -> int:
    try:
        return os.getsid(pid)
    except OSError:
        return 0


def _is_shell(pid: int) -> bool:
    try:
        return (_PROC / str(pid) / "comm").read_text().strip() in ("bash", "zsh", "sh")
    except OSError:
        return False


def found(session: str, managers: Sequence[int] = ()) -> dict[int, int]:
    """What the ended commands of this session have left running: its number, and when it began."""
    now, out = time.monotonic(), dict[int, int]()
    seen = [pid for one in managers or _managers() for pid in _children(one)]
    for pid in _others.keys() - set(seen):
        del _others[pid]
    for pid in seen:
        if now - _others.get(pid, -LOOKS_AGAIN_S) < LOOKS_AGAIN_S:
            continue
        tags = _tags(pid)
        if _COMMAND not in tags or _ELSE in tags:
            _others[pid] = now
            continue
        agent = int(tags.get(_AGENT, "")) if tags.get(_AGENT, "").isdigit() else 0
        # Whoever was put into a unit of its own is to go on.
        if tags.get(_MINE) != session or not agent or _group(pid) != _group(agent):
            continue
        if (began := _started(pid)) and not _goes_on(pid, agent):
            out[pid] = began
    return out


def after_step(session: str, agent: str, program: Sequence[str]) -> str:
    """Have the program stop them, and say what it says."""
    if sys.platform != "linux" or not session or not (left := found(session)):
        return ""
    asks = {
        "pids": [[pid, began] for pid, began in left.items()],
        "scope": _group(next(iter(left))),
        "session": session,
        "agent": agent,
    }
    done = subprocess.run(program, input=json.dumps(asks), capture_output=True, text=True, timeout=9)  # fmt: skip
    if done.returncode:
        print(f"What stops leftovers ended with {done.returncode}.", file=sys.stderr)
        return ""
    return done.stdout.strip()
