"""Run a command once this machine has room for it, and show who has room now."""

import argparse
import json
import os
import re
import signal
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from types import FrameType
from typing import Any

from harness_core import content, files, paths, room, trip
from harness_core import machines as machines_
from harness_core.errors import HarnessError, Root, render
from harness_core.results import ENDS
from harness_core.run_service import GIB, Outcome, Size

_WHY = {
    "in_line": "others are before this one",
    "paused": "another project holds the pause file of this machine",
    "cores_taken": "the cores for runs are taken",
    "memory_taken": "the memory for runs is taken",
    "disk_taken": "the disk space for runs is taken",
    "cores_in_use": "too few cores are idle",
    "memory_in_use": "too little memory is free",
    "disk_in_use": "too little disk space is free",
    "load_limit": "the load limit of this machine is reached",
    "disk_wait_limit": "too much waiting for the disk in the last minute",
    "idle_limit": "too few cores were idle over the last minute",
    "minute_unknown": "the last minute is not measured yet",
}
_INCOMPLETE = {
    "tests": "not every test has exactly one result",
    "content_changed": "the command changed files of the commit",
    "not_readable_after": "its folder could not be read afterwards",
}
_SAID = {
    "no_room": "not run: no room in the time given",
    "timed_out": "ended at its time limit",
    "cancelled": "cancelled",
    "out_of_memory": "ended: it needed more memory than --memory allows",
    "lost": "lost: no result, neither passed nor failed. Start it again",
    "not_started": "not started",
    "incomplete": "incomplete: this run proves nothing",
}
_EXIT = {
    "no_room": 75,
    "timed_out": 124,
    "cancelled": 130,
    "out_of_memory": 137,
    "lost": 70,
    "not_started": 70,
    "incomplete": 70,
}
REFUSED = 70
_SHOWN = 20


def _seconds(text: str) -> float:
    match = re.fullmatch(r"(\d{1,6})(s|m|h)", text)
    if not match:
        raise argparse.ArgumentTypeError("write a time as 90s, 5m or 1h")
    return int(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2]]


def _limit(text: str) -> float:
    if not (value := _seconds(text)):
        raise argparse.ArgumentTypeError("a run needs some time")
    return value


def _bytes(text: str) -> int:
    if not re.fullmatch(r"\d{1,6}(\.\d{1,3})?", text):
        raise argparse.ArgumentTypeError("write a size in GB as 2 or 0.5")
    return int(float(text) * GIB)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="harness run",
        description="Wait for room, then run one command in a service that ends everything it starts. Here, or with --on "
        "on another machine.",
        epilog="Exit: the command's own code. 75 no room, 124 time limit, 130 cancelled, 137 out of memory, "
        "70 anything else. A command can return these too, so read --report to be sure.",
        allow_abbrev=False,
    )
    parser.add_argument("--limit", type=_limit, required=True, metavar="TIME")
    parser.add_argument("--cores", type=int, default=1)
    parser.add_argument("--memory", type=_bytes, default=2 * GIB, metavar="GB")
    parser.add_argument("--disk", type=_bytes, default=GIB, metavar="GB")
    parser.add_argument("--for", dest="purpose", choices=room.PURPOSES, default="check")
    parser.add_argument(
        "--wait", type=_seconds, default=3600.0, metavar="TIME", help="default 1h"
    )
    parser.add_argument("--label", default="", help="shown by `harness machines`")
    parser.add_argument(
        "--report", type=Path, metavar="FILE", help="a new file for the outcome as JSON"
    )
    there = parser.add_argument_group(
        "on another machine",
        "The command runs at the top of the checkout, on exactly what is committed.",
    )
    there.add_argument("--on", metavar="MACHINE", help="a [machines.NAME] of host.toml")
    there.add_argument("--commit", metavar="REV", help="default HEAD")
    there.add_argument(
        "--tests",
        action="store_true",
        help="a pytest run: believed only if every test found has exactly one result",
    )
    parser.add_argument("command", nargs=argparse.REMAINDER, metavar="-- COMMAND")
    return parser


def _say(text: str) -> None:
    print(f"harness run: {text}", file=sys.stderr, flush=True)


def _report(path: Path | None, row: dict[str, Any]) -> None:
    if path is not None:
        files.atomic_write(path, (json.dumps(row, sort_keys=True) + "\n").encode())


def run(argv: Sequence[str]) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    command: list[str] = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("name a command after --")
    if args.on is None and (args.commit or args.tests):
        parser.error("--commit and --tests go with --on")
    if args.report is not None:
        # Claimed before the wait. An empty report afterwards means that nobody knows the outcome.
        try:
            args.report.touch(mode=0o600, exist_ok=False)
        except OSError as error:
            parser.error(f"--report needs a new file ({type(error).__name__})")
    stop = threading.Event()

    def cancel(_number: int, _frame: FrameType | None) -> None:
        # Setting it here could wait for a lock that the interrupted code itself holds.
        threading.Thread(target=stop.set).start()

    before = {
        number: signal.signal(number, cancel)
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }
    last = ""

    def tell(reason: str) -> None:
        nonlocal last
        if reason != last and reason in _WHY:
            _say(f"waiting: {_WHY[reason]}")
            last = reason

    size = Size(args.cores, args.memory, args.disk)
    more: dict[str, Any] = {}
    try:
        if args.on:
            done, more = _travel(args, command, size, stop, tell)
        else:
            done = room.Room(paths.resolve()).run(
                command,
                size=size,
                purpose=args.purpose,
                limit=args.limit,
                wait=args.wait,
                label=args.label,
                cwd=Path.cwd(),
                env=dict(os.environ),
                cancelled=stop,
                tell=tell,
            )
    except HarnessError as error:
        _report(args.report, {"outcome": "refused", "reason": error.code})
        roots = None
        if args.on:
            with suppress(HarnessError):
                roots = (Root("checkout", str(content.top(Path.cwd()))),)
        _say(f"refused: {render(error, roots=roots)}")
        return REFUSED
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)
    _report(args.report, done.to_dict() | more)
    return _finish(done)


def _travel(
    args: argparse.Namespace,
    command: list[str],
    size: Size,
    stop: threading.Event,
    tell: Callable[[str], None],
) -> tuple[Outcome, dict[str, Any]]:
    """Run it on the other machine, and say what a reader of the exit code alone would miss."""
    config, repo = paths.resolve(), content.top(Path.cwd())
    machine = machines_.for_checkout(config, args.on, repo)
    commit = content.commit_of(repo, args.commit or "HEAD")
    tree = content.tree_of(repo, commit)
    if content.uncommitted(repo):
        _say("what is not committed does not travel")
    came = trip.travel(
        machine,
        repo,
        tree,
        command,
        size=size,
        purpose=args.purpose,
        limit=args.limit,
        wait=args.wait,
        label=args.label,
        tests=args.tests,
        cancelled=stop,
        tell=tell,
    )
    machines_.note(config, repo, came.outcome)
    wrong: list[tuple[str, str]] = came.tests["wrong"] if came.tests else []
    for title, rows in (("not as in the commit", came.changed), ("tests", wrong)):
        for what, name in rows[:_SHOWN]:
            _say(f"{title}: {what}: {name}")
        if len(rows) > _SHOWN:
            _say(f"{title}: {len(rows) - _SHOWN} more, see --report")
    if came.tests:
        counts = ", ".join(f"{came.tests[end]} {end}" for end in ENDS)
        _say(f"{came.tests['tests']} tests found: {counts}")
    if not came.removed:
        _say("no word that its folder there was removed. The next run there clears it.")
    return came.outcome, {
        "machine": args.on,
        "commit": commit,
        "tree": tree,
        "command": command,
        "changed": came.changed,
        "removed": came.removed,
        "tests": came.tests,
    }


def _finish(done: Outcome) -> int:
    if not done.ended:
        _say("something of this run is still alive, so its room stays taken")
    if done.outcome == "finished":
        code = done.exit_code or 0
        return 128 - code if code < 0 else code
    why = {**_WHY, **_INCOMPLETE}.get(done.reason, done.reason)
    detail = f" ({why})" if why else ""
    _say(_SAID[done.outcome] + detail)
    return _EXIT[done.outcome]


def machines(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="harness machines",
        description="Show who has room, who waits and what is idle, here and on the machines of host.toml.",
        allow_abbrev=False,
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    config = paths.resolve()
    others = machines_.load(config)
    with ThreadPoolExecutor(len(others) + 1) as pool:
        asked = {name: pool.submit(_look, row) for name, row in others.items()}
        views = {machines_.HERE: room.Room(config).view()}
        views |= {name: answer.result() for name, answer in asked.items()}
    ends = machines_.ends(config)
    if args.json:
        rows = [{"name": name, **view} for name, view in views.items()]
        print(json.dumps({"schema": 1, "machines": rows, "trips": ends}))
        return 0
    for name, view in views.items():
        if others:
            print(f"--- {name}")
        if "unreachable" in view:
            print(f"No answer: {view['unreachable']}")
        else:
            _show(view)
    if ends:
        told = ", ".join(f"{count} {how}" for how, count in ends.items())
        print(f"Trips of the last 30 days: {told}")
    return 0


def _look(row: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return trip.look(machines_.reach(row))
    except trip.Gone as gone:
        return {"unreachable": f"connection_{gone}"}


def _show(view: Mapping[str, Any]) -> None:
    most, taken, now = view["ceiling"], view["taken"], view["machine"]
    only = view["only_on_cpus"]
    where = f"Processors {only}, for runs" if only else "The machine"
    origin = "" if view["configured"] else " (default, no [room] in host.toml)"
    print(
        f"Room for runs: {taken['cores']} of {most['cores']} cores, "
        f"{taken['memory_gb']:g} of {most['memory_gb']:g} GB memory, "
        f"{taken['disk_gb']:g} of {most['disk_gb']:g} GB disk taken{origin}"
    )
    print(
        f"{where}: {now['idle_cores']:g} of {now['cores']} cores idle, load {now['load']:g}, "
        f"{now['memory_free_gb']:g} GB memory and {now['disk_free_gb']:g} GB disk free, "
        f"somebody waited for the disk in {now['disk_wait']:g} % of the last minute"
    )
    share = view["against_sessions"]
    if share is not None and share > 1 and not only:
        print(
            f"Runs do not give way to login sessions here: on a core they share, a run gets {share:g} times as much. "
            "Set only_on_cpus in host.toml to keep them apart."
        )
    if view["paused"]:
        print("Paused: another project holds the pause file. No run starts.")
    for row in view["runs"]:
        label = f" {row['label']}" if row["label"] else ""
        print(
            f"  {row['for']:<8} {row['cores']} cores, {row['memory_gb']:g} GB, "
            f"{row['since_s']} s, {row['state']}{label}"
        )
    waiting = view["waiting"]
    print(f"Waiting: {', '.join(waiting) if waiting else 'nobody'}")
    if view["leftovers"]:
        print(
            f"Left behind in {len(view['leftovers'])} folder(s). They hold no room. "
            "The next run clears those it can identify."
        )
