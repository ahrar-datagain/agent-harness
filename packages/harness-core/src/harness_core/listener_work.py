"""What the listener does behind its front: the parts that have something to say to an agent, in programs that have everything
loaded already.

A worker does one thing after the other and has the environment of whoever asks, as a hook of its own would have. So the code of
the parts needs to know nothing of the listener. It remembers nothing from one question to the next."""

import functools
import gc
import importlib
import json
import os
import pkgutil
import re
import resource
import signal
import socket
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from zoneinfo import ZoneInfo

type Row = dict[str, Any]

DEAR_MS: Final = 20
"""If a step costs more than this for an hour, whoever leads the harness hears of it."""
FEW: Final = 50
"""So many steps an hour needs before its number says anything."""
FRESH_AFTER: Final = 2_000
"""After so many questions a worker makes room for a new one, so nothing can pile up in it."""
LONG_MS: Final = 600_000
"""How far back a step can have begun if this agent has not been heard before."""

_BEHIND: Final = re.compile(r"\bbackground(?:ed)?\b.{0,40}\bID\b", re.S)
"""How Claude says that a command goes on in the background."""


class Ask(NamedTuple):
    payload: Row
    state: Path
    # How long the step can have taken.
    spent: int


# ---- The parts of a step ------------------------------------------------------------------------------------------------


def calls(ask: Ask) -> Iterator[Row]:
    """Each call of a step, in the form in which a hook for a single tool gets it."""
    rows: object = ask.payload.get("tool_calls")
    around = {k: v for k, v in ask.payload.items() if k != "tool_calls"}
    for row in cast(list[object], rows) if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        call = cast(Row, row)
        said = call.get("tool_response")
        if call.get("tool_name") == "Bash":
            text = said if isinstance(said, str) else json.dumps(said)
            asked = call.get("tool_input")
            asked = cast(Row, asked) if isinstance(asked, dict) else {}
            on = asked.get("run_in_background") or _BEHIND.search(text[:300])
            said = {"stdout": text, "interrupted": False, "backgroundTaskId": bool(on)}
        yield {**around, **call, "hook_event_name": "PostToolUse", "tool_response": said, "duration_ms": ask.spent}  # fmt: skip


def _waiting(ask: Ask) -> str:
    """What the owner and others have said meanwhile, and all else that a thread reads between two steps."""
    from harness_core import waiting

    return waiting.at_event("PostToolBatch", ask.payload, ask.state)


def _others(ask: Ask) -> str:
    """What is new about threads that change the same things. A shell command can have changed something, and no other hook
    sees that. After an edit `scale` brings the same."""
    from harness_core import neighbours

    ran = any(call.get("tool_name") == "Bash" for call in calls(ask))
    around = {k: v for k, v in ask.payload.items() if k != "tool_calls"}
    return neighbours.at_event({**around, "tool_name": "Bash" if ran else "Read"}, ask.state)  # fmt: skip


def _point(ask: Ask) -> str | Row:
    """The last commit, for the time after a summary, and that this is a good moment for one if the context is long."""
    from harness_core import compact

    return compact.after_step(calls(ask), ask.state / "compact") or ""


def _tickets(ask: Ask) -> str:
    """Where a ticket that was just opened may belong."""
    from harness_core import compact

    now = datetime.now(UTC).timestamp()
    return "\n\n".join(filter(None, (compact.opened(call, now) for call in calls(ask))))


_own: tuple[tuple[int, int], Row] = ((0, 0), {})


def _set(ask: Ask) -> Row:
    """`[listener]` of host.toml: what only this machine wants. It is read again when the file has changed."""
    global _own
    from harness_core import host, paths

    config = paths.resolve()
    try:
        info = config.host_toml.stat()
    except FileNotFoundError:
        return {}
    if _own[0] != (now := (info.st_mtime_ns, info.st_size)):
        found: object = host.settings(config).get("listener")
        _own = now, cast(Row, found) if isinstance(found, dict) else {}
    return _own[1]


def _leftovers(ask: Ask) -> str:
    """What the commands of this step have left running. Another program of this machine stops it."""
    from harness_core import host, leftovers, paths

    program: object = _set(ask).get("leftovers")
    if not isinstance(program, list) or not any(call.get("tool_name") == "Bash" for call in calls(ask)):  # fmt: skip
        return ""
    config = paths.resolve()
    argv = [str(host.place(config, one)) if str(one).startswith("~/") else str(one) for one in cast(list[str], program)]  # fmt: skip
    named = (ask.payload.get("session_id"), ask.payload.get("agent_id"))
    session, agent = (one if isinstance(one, str) else "" for one in named)
    return leftovers.after_step(session, agent, argv)


def _clock(ask: Ask) -> str:
    """The time, once after each step, in the zone that this machine names."""
    if not isinstance(zone := _set(ask).get("clock"), str):
        return ""
    now = datetime.now(ZoneInfo(zone))
    utc = now.astimezone(UTC)
    day = "" if utc.date() == now.date() else f"{utc:%Y-%m-%d} "
    return f"now {now:%H:%M:%S %Z %Y-%m-%d} ({day}{utc:%H:%M:%S}Z)"


def _dear(ask: Ask) -> str:
    """Once an hour: whether our own checks have become expensive. One line on one desk, at most once a day."""
    from harness_core import listener_cost, who_hears

    rows = [*listener_cost.cost(ask.state).items()][-2:-1]
    told = listener_cost.folder(ask.state) / "told"
    ms, _, steps = listener_cost.per_step([row for _, row in rows])
    if steps < FEW:
        return ""
    if ms <= DEAR_MS:
        if told.exists():
            who_hears.matter(ask.state, "listener", "OUR CHECKS", "")
        return ""
    with suppress(FileNotFoundError):
        if time.time() - told.stat().st_mtime < 86_400:
            return ""
    parts = sorted(rows[0][1]["parts"].items(), key=lambda one: -one[1][1])
    most = f", most of it in `{parts[0][0]}`" if parts else ""
    why = f"Our own checks cost {ms:.0f} ms of processor for each step of an agent{most}. It should stay under {DEAR_MS}. See: harness listener"  # fmt: skip
    who_hears.matter(ask.state, "listener", "OUR CHECKS", why)
    told.touch(0o600)
    return ""


PARTS: Final[Mapping[str, tuple[tuple[str, Callable[[Ask], str | Row]], ...]]] = {
    "PostToolBatch": (
        ("waiting", _waiting),
        ("others", _others),
        ("compact", _point),
        ("tickets", _tickets),
        ("leftovers", _leftovers),
        ("clock", _clock),
    ),
    "Hour": (("dear", _dear),),
}
"""What is said at each event, the most important first. A new part goes in here and nowhere else."""


# ---- The program --------------------------------------------------------------------------------------------------------


def load() -> None:
    """Everything of ours, once. A new release writes over these files, and nothing may be read from them after that."""
    import harness_core

    for one in pkgutil.iter_modules(harness_core.__path__):
        if not one.name.startswith("_"):
            importlib.import_module(f"harness_core.{one.name}")


def _forgets() -> list[Callable[[], None]]:
    """What the code keeps for the short life of a hook. Here it would grow old, so it goes after each question."""
    return [
        one.cache_clear
        for name, module in [*sys.modules.items()]
        if name.startswith("harness_core.")
        for one in vars(module).values()
        if isinstance(one, functools._lru_cache_wrapper)  # pyright: ignore[reportPrivateUsage]
    ]


def _spent() -> float:
    """Processor of this program and of what it has started and waited for, in milliseconds."""
    its = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (time.process_time() + its.ru_utime + its.ru_stime) * 1000


def _apart(said: str | Row) -> tuple[str, Row]:
    """The text for the agent, which is put together with those of the others, and all else of an answer."""
    if isinstance(said, str):
        return said, {}
    inside = {**cast(Row, said.get("hookSpecificOutput") or {})}
    text = inside.pop("additionalContext", "")
    inside.pop("hookEventName", None)
    return text, {**said, "hookSpecificOutput": inside}


def _does(head: Row, body: bytes, says: Callable[[Row], None]) -> None:
    from harness_core import inbox, paths

    for name, value in head["env"].items():
        if value:
            os.environ[name] = value
        else:
            os.environ.pop(name, None)
    said_: object = json.loads(body)
    payload = cast(Row, said_) if isinstance(said_, dict) else {}
    since = head.get("since")
    spent = LONG_MS if since is None else min(int(since * 1000), LONG_MS)
    ask = Ask(payload, paths.resolve().state, spent)
    told: list[tuple[str, str]] = []
    for name, part in PARTS.get(head["event"], ()):
        began, said = _spent(), cast("str | Row", "")
        try:
            said = part(ask)
        except Exception as exc:
            # One that fails takes nothing from the others.
            print(f"{name} not said ({type(exc).__name__}).", file=sys.stderr)
        text, more = _apart(said)
        says({"part": name, "ms": round(_spent() - began, 3), "said": text, "more": more})  # fmt: skip
        if text:
            told.append((name, text))
    for name, text in told:
        inbox.record_hook(name, payload, inbox.context(head["event"], False, text))


def _work(line: socket.socket) -> None:
    def says(row: Row | int) -> None:
        try:
            line.sendall(json.dumps(row).encode() + b"\n")
        except OSError:
            # The front has ended, and nobody is left to hear it.
            os._exit(0)

    forgets, before = _forgets(), _spent()
    says(os.getpid())
    with line.makefile("rb") as asks:
        for n, row in enumerate(asks, 1):
            head: Row = json.loads(row)
            try:
                _does(head, asks.read(head["n"]), says)
            except Exception as exc:
                print(f"{head['event']} not answered ({type(exc).__name__}).", file=sys.stderr)  # fmt: skip
            for forget in forgets:
                forget()
            with suppress(ChildProcessError):
                # Those that nobody waits for would stay in the list of processes.
                while os.waitpid(-1, os.WNOHANG)[0]:
                    pass
            now = _spent()
            goes = n >= FRESH_AFTER
            says({"end": round(now - before, 3), "goes": goes})
            if goes:
                return
            before = now


def nurse(line: socket.socket) -> None:
    """Loads everything once, and then only makes workers of itself. The front closes the line, and all of them end."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    load()
    gc.collect()
    gc.freeze()
    # Its workers have no other parent, and nobody asks how they ended.
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    while True:
        said, given, _, _ = socket.recv_fds(line, 1, 1)
        if not said:
            return
        if os.fork():
            os.close(given[0])
            continue
        try:
            line.close()
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
            os.setsid()
            _work(socket.socket(fileno=given[0]))
        except BaseException as exc:
            print(f"A worker ended ({type(exc).__name__}).", file=sys.stderr)
        finally:
            os._exit(0)
