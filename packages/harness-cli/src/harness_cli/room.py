"""Run a command once this machine has room for it, and show who has room now."""

import argparse
import json
import os
import re
import shlex
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import FrameType
from typing import Any

from harness_core import (
    anywhere,
    content,
    desk,
    durations,
    files,
    handed,
    host,
    listener_cost,
    machine_table,
    newest,
    parts,
    paths,
    radar,
    room,
    spread,
    tools,
    trip,
    versions,
)
from harness_core import machines as machines_
from harness_core.errors import HarnessError, Root, render
from harness_core.results import ENDS
from harness_core.run_service import (  # fmt: skip
    GIB,
    SMALL,
    Ask,
    Outcome,
    Size,
    Step,
    Stop,
    Work,
    way_out,
)

_WHY = room.WHY
_ENDED = {
    "measuring": "what is idle was not measured in that time",
    "tests": "not every test has exactly one result",
    "content_changed": "the command changed files of the commit",
    "files_missing": "the requested result files did not arrive",
    "not_looked_at": "nobody could look at what it left",
    "before_the_command": "it had not begun",
    "not_all_found": "not all tests could be found",
    "part_missing": "not every part has said how it ended",
    "part_cancelled": "a part had run already",
    "part_no_room": "a part got no room in the time given",
    "part_not_started": "a part could not be started",
    "connection_closed": "the connection broke",
    "connection_silent": "the other end gave no sign of life",
    "machine_not_for_this_checkout": "not for this checkout",
    "machine_settings_changed": "host.toml has changed meanwhile, so the content was not sent",
    "content_differs": "what arrived, or what the build made of it, is not the commit",
    "room_not_set": "that machine has no [room] yet, see `harness machines --details`",
    "room_too_large": "it asks for more than that machine gives to runs",
    "room_too_few_processors": "it asks for more cores than it may use there",
    "room_disk_never_enough": "the whole disk there is too small for it",
    "room_run_unknown": "nobody can say what one of the runs there takes, see above",
    "no_group_control": "the machine gives a run no group of its own, so it cannot be held",
    "machine_lacks": "its [room] doesn't say that it can do what this run needs",
    "tool_unknown": "[tools] in its host.toml has no such line",
    "tool_missing": "[tools] in its host.toml does not lead to such a program",
    "tool_wrong_version": "the program that [tools] in its host.toml leads to has another version",
    "tool_hidden": "two of the tools are in each other's way there",
    "tool_settings_invalid": "[tools] in its host.toml is no table",
    "prepare_failed": "a preparation did not succeed",
    "other_tests": "it found other tests than the machine before it, so it got no part",
    "clean_up_not_heard": "It has not said yet that it has cleared up",
    "room_not_for_shared_sets": "its [room] says shared_sets = false",
    "group_elsewhere": "the machine puts runs where they cannot be seen, so none can be held",
}
_NOT_SET = {
    "room_not_set": "this machine has not said what runs may take. `harness machines --details` shows the lines for host.toml, --set-up writes a new one",
    "machines_not_set": "nothing goes with --on until host.toml has a [machines]. An empty one is enough for `here`",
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


def limit(text: str) -> float:
    if not (value := _seconds(text)):
        raise argparse.ArgumentTypeError("a run needs some time")
    return value


def _bytes(text: str) -> int:
    if not re.fullmatch(r"\d{1,6}(\.\d{1,3})?", text):
        raise argparse.ArgumentTypeError("write a size in GB as 2 or 0.5")
    return int(float(text) * GIB)


def _memory(text: str) -> int:
    if not (value := _bytes(text)):
        raise argparse.ArgumentTypeError("a run needs some memory")
    return value


def _cores(text: str) -> int:
    if not text.isdecimal() or not (value := int(text)):
        raise argparse.ArgumentTypeError("write a number of cores from 1")
    return value


def _count(text: str) -> int:
    if not text.isdecimal() or not 1 <= int(text) <= parts.MOST:
        raise argparse.ArgumentTypeError(f"write a number from 1 to {parts.MOST}")
    return int(text)


def _machine(text: str) -> str:
    """An empty name is most likely a variable that nobody has set. It must not mean this machine."""
    if not machines_.NAME.fullmatch(text):
        raise argparse.ArgumentTypeError(
            "name a [machines.NAME] of host.toml, here, auto, or all"
        )
    return machines_.AUTO if text == machines_.ANY else text


def _tool(text: str) -> str:
    if not tools.NAME.fullmatch(text):
        raise argparse.ArgumentTypeError(
            "name a program and the first number of its version, as node-22"
        )
    return text


def _word(text: str) -> str:
    if not room.WORD.fullmatch(text):
        raise argparse.ArgumentTypeError(
            "name what the machine has to be able to do, as small-db"
        )
    return text


def _one_command(text: str) -> list[str]:
    """Split as a shell would, and nothing else of a shell. What looks like more of one is most likely meant as that."""
    try:
        argv = shlex.split(text)
    except ValueError:
        argv = []
    if not argv or {*argv} & {"|", "||", "&", "&&", ";", "<", ">", ">>"}:
        raise argparse.ArgumentTypeError(
            "write one command without a shell, and --prepare again for the next one"
        )
    return argv


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="harness run",
        description="Wait for room, then run one command in a service that ends all processes left in it. Here, or with --on "
        "on another machine.",
        epilog="Exit: the command's own code. 75 no room, 124 time limit, 130 cancelled, 137 out of memory, "
        "70 anything else. A command can return these too, so read --report to be sure.",
        allow_abbrev=False,
    )
    parser.add_argument("--limit", type=limit, required=True, metavar="TIME")
    parser.add_argument("--cores", type=_cores, default=1)
    parser.add_argument("--memory", type=_memory, default=2 * GIB, metavar="GB")
    parser.add_argument("--disk", type=_bytes, default=GIB, metavar="GB")
    parser.add_argument("--for", dest="purpose", choices=room.PURPOSES, default="check")
    parser.add_argument(
        "--wait", type=_seconds, default=3600.0, metavar="TIME", help="default 1h"
    )
    parser.add_argument(
        "--label", default="", help="shown by `harness machines --details`"
    )
    parser.add_argument(
        "--report", type=Path, metavar="FILE", help="a new file for the outcome as JSON"
    )
    there = parser.add_argument_group(
        "on a clean copy",
        "The command runs at the top of a copy of the checkout, on exactly what is committed.",
    )
    there.add_argument(
        "--on",
        type=_machine,
        metavar="MACHINE",
        help="auto: the machine with the most room, here or elsewhere. A [machines.NAME] of host.toml, here, or all: a set in parts on all of them at once",
    )
    there.add_argument("--commit", metavar="REV", help="default HEAD")
    there.add_argument(
        "--tests",
        action="store_true",
        help="a pytest run: believed only if every test found has exactly one result",
    )
    there.add_argument(
        "--parts",
        type=_count,
        default=0,
        metavar="N",
        help="cut the tests into N parts, each with a place, --cores, --memory and --limit of its own",
    )
    there.add_argument(
        "--tool",
        type=_tool,
        action="append",
        default=[],
        metavar="NAME",
        help="a program that has to be there, as node-22. That machine's [tools] says where. Can be repeated",
    )
    there.add_argument(
        "--need",
        type=_word,
        action="append",
        default=[],
        metavar="WORD",
        help="what the machine has to be able to do, as small-db. Its [room] says so in `can`. Can be repeated",
    )
    there.add_argument(
        "--instead-of",
        type=_word,
        metavar="NAME",
        help="only replace earlier checks with this name, in addition to matching the command, thread and checkout",
    )
    there.add_argument(
        "--bring",
        type=Path,
        metavar="FOLDER",
        help="what the command writes into $HARNESS_OUT comes back into this folder",
    )
    there.add_argument(
        "--packages",
        choices=("pnpm",),
        default="",
        help="let a single automatic check request verified packages after its own setup checks",
    )
    there.add_argument(
        "--prepare",
        type=_one_command,
        action="append",
        default=[],
        metavar="COMMAND",
        help="one command to run once before that, as 'npm ci'. Its time is taken off --limit. Can be repeated",
    )
    there.add_argument(
        "--temp-in-memory",
        action="store_true",
        help="keep the temporary files in memory. They count in --memory",
    )
    parser.add_argument("command", nargs=argparse.REMAINDER, metavar="-- COMMAND")
    return parser


def _say(text: str) -> None:
    print(f"harness run: {text}", file=sys.stderr, flush=True)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _report(path: Path | None, since: str, row: dict[str, Any]) -> None:
    if path is not None:
        row = {"schema": 1, "started_at": since, "finished_at": _now(), **row}
        try:
            files.atomic_write(path, (json.dumps(row, sort_keys=True) + "\n").encode())
        except (HarnessError, OSError) as error:
            why = (
                error.code if isinstance(error, HarnessError) else type(error).__name__
            )
            _say(f"no report could be written ({why}). What is said here holds")


def run(argv: Sequence[str]) -> int:
    """The report is made before the wait, so an empty one afterwards means that nobody knows the outcome. The folder for
    `--bring` is looked at here too, but it still comes by a rename, in case it changes during the run. What no one has started
    by hand never ends what somebody has, so `purpose` goes along."""
    parser = _parser()
    args = parser.parse_args(argv)
    command: list[str] = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("name a command after --")
    if args.packages and (
        args.on != machines_.AUTO
        or args.purpose not in SMALL
        or args.parts
        or args.prepare
    ):
        parser.error("--packages requires one automatic check without --prepare")
    if args.on is None and (
        args.commit is not None
        or args.tests
        or args.tool
        or args.prepare
        or args.temp_in_memory
        or args.need
        or args.bring
        or args.instead_of
    ):
        parser.error(
            "--commit, --tests, --tool, --need, --bring, --instead-of, --prepare and --temp-in-memory go with --on"
        )
    if args.bring and args.parts:
        parser.error(
            "--bring brings back what one command has left, so not with --parts"
        )
    if args.instead_of and (args.commit is not None or args.purpose not in SMALL):
        parser.error("--instead-of is for checks of the current commit")
    if len({name.rpartition("-")[0] for name in args.tool}) < len(args.tool):
        parser.error("name each program with one version")
    if args.parts and not args.tests:
        parser.error("--parts goes with --tests")
    if args.on == machines_.ALL and not args.parts:
        parser.error("--on all goes with --parts")
    if args.bring is not None:
        try:
            if args.bring.is_symlink():
                parser.error("--bring needs a new or empty folder, not a link")
            if args.report is not None:
                folder, report = args.bring.resolve(), args.report.resolve()
                if report.is_relative_to(folder) or folder.is_relative_to(report):
                    parser.error("--report and --bring need separate destinations")
            with suppress(FileNotFoundError), os.scandir(args.bring) as entries:
                if next(entries, None) is not None:
                    parser.error("--bring needs a new or empty folder")
        except OSError as error:
            parser.error(
                f"--bring needs a new or empty folder ({type(error).__name__})"
            )
    if args.report is not None:
        try:
            args.report.touch(mode=0o600, exist_ok=False)
        except OSError as error:
            parser.error(f"--report needs a new file ({type(error).__name__})")
    since, stop, size = _now(), Stop(), Size(args.cores, args.memory, args.disk)

    def cancel(_number: int, _frame: FrameType | None) -> None:
        stop.by_signal()

    before = {
        number: signal.signal(number, cancel)
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }
    last = ""

    def begun() -> None:
        handed.room("")

    def tell(reason: str) -> None:
        """With `content` the other machine has a place for it and asks for the files."""
        nonlocal last
        if reason == "content":
            begun()
        if reason != last and reason in _WHY:
            _say(f"waiting: {_WHY[reason]}")
            handed.room(_WHY[reason])
            if not last:
                _say(
                    f"it waits up to {args.wait / 60:.3g} min (--wait). `harness machines` shows who has room"
                )
            last = reason

    more: dict[str, Any] = {}
    try:
        if args.on is not None:
            state, me = paths.resolve().state, radar.current_actor().thread_id
            for told in desk.donts(state, me):
                _say(f"[don't] {told}")
            repo = content.top(Path.cwd())
            commit = content.commit_of(repo, args.commit or "HEAD")
            name = ""
            if me and args.purpose in SMALL and args.commit is None:
                name = newest.name_of(
                    me,
                    str(repo),
                    args.purpose,
                    command,
                    args.prepare,
                    args.packages,
                    args.tool,
                    args.need,
                    args.tests,
                    args.parts,
                    args.instead_of,
                )
            with newest.only(paths.resolve(), name, commit, stop) as mine:
                if mine.older:
                    _say("the older run of the same is ended, this one takes its place")
                done, more = _travel(args, command, size, stop, tell, repo, commit)
                if done.outcome == "cancelled" and mine.taken():
                    _say("a newer run of the same has taken the place of this one")
        else:
            here = Path.cwd()
            step = Step("command", command, here, dict(os.environ))
            work = Work(step, args.limit)
            ask = Ask(work, here, size, args.purpose, args.wait, args.label)
            done = room.Room(paths.resolve()).run(
                ask, stop=stop, tell=tell, begun=begun
            )
    except HarnessError as error:
        _report(args.report, since, {"outcome": "refused", "reason": error.code})
        roots = None
        if args.on is not None:
            with suppress(HarnessError):
                roots = (Root("checkout", str(content.top(Path.cwd()))),)
        _say(f"refused: {render(error, roots=roots)}")
        if error.code in _NOT_SET:
            _say(_NOT_SET[error.code])
        if said := way_out(error):
            _say(said)
        return REFUSED
    finally:
        handed.room("", over=True)
        for number, handler in before.items():
            signal.signal(number, handler)
    proof = "tests" if args.tests else "exit_code"
    _report(args.report, since, done.to_dict() | more | {"proof": proof})
    if args.on is not None and not args.tests and done.outcome == "finished":
        _say("only its exit code says how it went. No result was checked")
    return _finish(done)


def _travel(
    args: argparse.Namespace,
    command: list[str],
    size: Size,
    stop: Stop,
    tell: Callable[[str], None],
    repo: Path,
    commit: str,
) -> tuple[Outcome, dict[str, Any]]:
    """Run it on the other machine, and say what a reader of the exit code alone would miss. A machine with the light listener
    doesn't even race the others, because its quick answer would cut short their time. Trips lay in `trips` until 24 December
    2026, and nobody else would clear what was killed there. Worktrees share a source for small checks, and a preparation that
    somebody asked for still gets a fresh copy. Once the files were sent it doesn't come back to this machine, because a
    preparation that failed also says that the command never began. Nothing that is only of use may stand between the end of a
    run and its report."""
    config = paths.resolve()
    unasked, shared = args.on == machines_.AUTO, args.on == machines_.ALL
    everyone = machines_.unasked(config, repo) if shared or unasked else {}
    machine = everyone.get(machines_.HERE)
    fallback = None
    if not everyone:
        machine = machines_.for_checkout(config, args.on, repo)
    elif machine and host.settings(config).get("listener", {}).get("light"):
        fallback = everyone.pop(machines_.HERE)
        if not everyone:
            everyone, fallback = _here(fallback), None
    if args.on == machines_.HERE or shared:
        trip.forget(config.state / "trips")
    tree = content.tree_of(repo, commit)
    if content.uncommitted(repo):
        _say("what is not committed does not travel")
    seconds: dict[str, float] = {}
    if args.parts:
        try:
            seconds = durations.known(config, repo)
        except (HarnessError, OSError) as error:
            _say(
                f"no times of earlier runs, so every test counts the same ({_unread(error)})"
            )

    heard = _early()
    reuse = None
    if unasked and args.purpose in SMALL and not args.parts:
        project = newest.name_of(os.uname().nodename, str(content.common(repo)))
        reuse = (project, commit)

    def go(machine: trip.Machine, **more: Any) -> trip.Arrival:
        call = partial(
            trip.travel,
            *(machine, repo, tree, command),
            size=size,
            purpose=args.purpose,
            limit=args.limit,
            wait=args.wait,
            label=args.label,
            tests=args.tests,
            count=args.parts,
            seconds=seconds,
            needs=args.tool,
            prepare=args.prepare,
            in_memory=args.temp_in_memory,
            can=args.need,
            back=args.bring,
            heard=heard,
            **more,
        )
        since = time.monotonic()
        ran = call(reuse=reuse, packages=args.packages)
        if (
            reuse
            and ran.outcome.never_began
            and not ran.prepare
            and ran.outcome.reason == "workplace_unavailable"
            and not stop.is_set()
        ):
            _say(
                "the workplace was unavailable before the command. Trying a fresh copy on the same machine"
            )
            return call(
                take=lambda: True, wait=max(0.0, args.wait - (time.monotonic() - since))
            )
        return ran

    def may(name: str) -> trip.Machine:
        return machines_.for_checkout(config, name, repo, unasked=unasked or shared)

    ends: dict[str, Any] = {}
    left: dict[str, str] = {}
    if unasked:
        came, left = _anywhere(args, everyone, size, go, may, stop, tell, fallback)
        for name, why in left.items():
            machines_.note(config, repo, Outcome("lost", reason=why))
        if args.on not in ("", machines_.HERE):
            machines_.note(config, repo, came.outcome)
    elif shared:
        until = time.monotonic() + args.wait
        sent = threading.Event()
        while True:
            spread_ = spread.travel(
                everyone, go, may=may, stop=stop, tell=_each(args.wait, sent)
            )
            came = spread_.arrival
            for name, end in spread_.ends.items():
                ran, broke = spread_.ran[name], spread_.broke[name]
                ends[name] = {
                    **{"outcome": end.outcome, "reason": end.reason},
                    **{"parts": ran, "broke_off": broke},
                }
                _say(f"{name}: {_ran(end, ran, broke)}")
                if name != machines_.HERE and end.reason != spread.NOT_NEEDED:
                    machines_.note(config, repo, end)
            if (
                not fallback
                or stop.is_set()
                or sent.is_set()
                or any(end.outcome != "not_started" for end in spread_.ends.values())
            ):
                break
            everyone, fallback = _here(fallback), None
            args.wait = max(0.0, until - time.monotonic())
    else:
        assert machine is not None
        came = go(machine, may=partial(may, args.on), stop=stop, tell=tell)
        if args.on != machines_.HERE:
            machines_.note(config, repo, came.outcome)
    seen = came.tests or {}
    if seen:
        try:
            durations.learn(config, repo, seen["seconds"])
        except (HarnessError, OSError) as error:
            _say(
                f"how long the tests took is not kept ({_unread(error)}). The result holds"
            )
        counts = ", ".join(f"{seen[end]} {end}" for end in ENDS)
        in_parts = f" in {seen['of']} parts" if "of" in seen else ""
        _say(f"{seen['tests']} tests found{in_parts}: {counts}")
    for row in came.prepare:
        if row["exit_code"] != 0:
            _say(f"preparation: {shlex.join(row['argv'])}: exit {row['exit_code']}")
    for title, rows in (
        ("not as in the commit", [": ".join(row) for row in came.changed]),
        ("failed", seen["not_passed"] if "of" in seen else []),
        ("tests", [": ".join(row) for row in seen.get("wrong", ())]),
        ("part", [_part(row) for row in seen.get("parts", ()) if _bad(row)]),
    ):
        for row in rows[:_SHOWN]:
            _say(f"{title}: {row}")
        if len(rows) > _SHOWN:
            _say(f"{title}: {len(rows) - _SHOWN} more, see --report")
    if came.outcome.reason == "tests_failed":
        _say("a test has failed, though the command returned 0. So this returns 1")
    if came.back:
        _say(f"what it has left in $HARNESS_OUT did not come back ({came.back})")
    if came.cleaning:
        _say(f"cleanup pending for {came.outcome.run}. See harness machines --details")
    elif not came.outcome.removed:
        _say("no word that its folder there was removed. The next run there clears it.")
    return came.outcome, {
        "machine": args.on or machines_.AUTO,
        "commit": commit,
        "tree": tree,
        "command": command,
        "changed": came.changed,
        "tests": came.tests,
        "tools": came.tools,
        "prepare": came.prepare,
        "temp_in_memory": args.temp_in_memory,
        **({"brought": came.brought} if args.bring else {}),
        **({"workplace": came.place} if came.place else {}),
        **({"cleanup": "pending"} if came.cleaning else {}),
        **({"machines": ends} if shared else {}),
        **({"went_away": left} if left else {}),
    }


def _here(machine: trip.Machine, why: str = "") -> dict[str, trip.Machine]:
    detail = f" ({why})" if why else ""
    _say(
        f"no other machine can take this run{detail}. Trying here on a machine for light work"
    )
    return {machines_.HERE: machine}


def _anywhere(
    args: argparse.Namespace,
    machines: dict[str, trip.Machine],
    size: Size,
    go: Callable[..., trip.Arrival],
    may: Callable[[str], trip.Machine],
    stop: Stop,
    tell: Callable[[str], None],
    fallback: trip.Machine | None,
) -> tuple[trip.Arrival, dict[str, str]]:
    """On the emptiest machine, and on another one if that one goes away. `args.on` says at the end which one it was.

    A release is told that it is lost. For all others the same content gives the same answer, so running it twice is no harm.
    It comes back to this machine only if all refused before they took the files. One that was busy to the end says `no_room`
    and not `not_started`.
    """
    machines = trip.together(machines)
    left, before = dict[str, str](), args.wait
    until = time.monotonic() + args.wait
    while True:
        seen = anywhere.look(machines, size, args.tool, args.need)
        room_ = [name for name, one in seen.items() if not one.why]
        waits = [name for name, one in seen.items() if one.possible]
        if room_:
            _say(f"goes to {room_[0]}, {seen[room_[0]].free:.0f} cores are free there")
        else:
            why = "; ".join(f"{name}: {_text(one.why)}" for name, one in seen.items())
            if fallback and not waits and not stop.is_set():
                machines, fallback = _here(fallback, why), None
                continue
            _say(f"no machine {'has room now' if waits else 'can take it'}. {why}")
            if waits:
                _say(f"it stands in line at {', '.join(waits)}. The first one that has room gets it")  # fmt: skip

        def told(name: str, reason: str) -> None:
            if reason == "content":
                args.on = name
                if name not in room_[:1]:
                    _say(f"{name} has room now")
                tell(reason)

        args.on = ""
        args.wait = max(0.0, until - time.monotonic())
        name, came = anywhere.travel(machines, seen, go, may=may, stop=stop, tell=told)
        args.on = name
        if (
            fallback
            and not name
            and came.outcome.outcome == "not_started"
            and not stop.is_set()
        ):
            machines, fallback = _here(fallback, _text(came.outcome.reason)), None
            continue
        again = anywhere.went_away(came) and name and not stop.is_set()
        if came.outcome.outcome == "lost" and args.purpose == "release":
            again = False
        if (
            not again
            or len(left) == anywhere.MOST_LOST
            or (len(machines) == 1 and not fallback)
        ):
            args.wait = before
            return came, left
        left[name] = came.outcome.reason
        del machines[name]
        _say(
            f"{name}: {_text(came.outcome.reason)}. It starts again on another machine"
        )


def _early() -> Callable[[parts.Gathered], None]:
    """Name a failed test as soon as its part has ended, and say once how it stands when most parts have.

    A part can end without a result for its tests. So those that have one are counted, and the others are told.
    """
    start, turn, told = time.monotonic(), threading.Lock(), set[str]()
    most = list[int]()

    def heard(so_far: parts.Gathered) -> None:
        with turn:
            after = f"after {time.monotonic() - start:.0f} s"
            rows = [*so_far.rows]
            failed = {name for said, name in rows if said == "failed"}
            known = {name for said, name in rows if said in ENDS}
            for name in sorted(failed - told)[: max(0, _SHOWN - len(told))]:
                _say(f"{after}: failed: {name}")
            told.update(failed)
            ended = [
                name for number in so_far.ends for name in so_far.parts[number - 1]
            ]
            of = sum(map(len, so_far.parts))
            if not most and of * 3 / 4 <= len(ended) < of:
                most.append(of)
                how = f"{len(failed)} failed" if failed else "none failed"
                if none := sum(name not in known for name in ended):
                    how += f", and {none} have none though their part has ended"
                _say(
                    f"{after}: {len(known)} of {of} tests have a result, {how}. The others go on"
                )

    return heard


def _each(wait: float, sent: threading.Event) -> Callable[[str, str], None]:
    """Say once for each machine what it waits for and remember if any got the content."""
    said, turn = dict[str, str](), threading.Lock()

    def tell(name: str, reason: str) -> None:
        if reason == "content":
            sent.set()
            return
        with turn:
            if reason not in _WHY or said.get(name) == reason:
                return
            if not said:
                _say(f"each machine waits up to {wait / 60:.3g} min for room (--wait)")
            said[name] = reason
            _say(f"{name}: waiting: {_WHY[reason]}")

    return tell


def _ran(end: Outcome, ran: Sequence[int], broke: Sequence[int]) -> str:
    """What one machine did for a set that several shared. A part that ends its machine and passes on the next one is worth a
    look, so it is named."""
    had = f"{len(ran)} parts" if len(ran) != 1 else "1 part"
    if end.reason == spread.NOT_CLEARED:
        return f"{had}. {_ENDED[end.reason]}"
    if end.outcome == "finished" or end.reason == spread.NOT_NEEDED:
        return had
    why = f"{_SAID[end.outcome]}{_because(end.reason)}"
    if broke:
        why += f". Part {', '.join(map(str, broke))} may have been at work there"
    return f"{had}, then {why}" if ran else f"{had}: {why}"


def _unread(error: HarnessError | OSError) -> str:
    """Why, and which file it is. `docs/room.md` says that it can be deleted."""
    return render(error) if isinstance(error, HarnessError) else type(error).__name__


def _bad(row: Mapping[str, Any]) -> bool:
    """A part whose end is not told by the tests that failed in it. If another part has stopped it, that one says why."""
    if row["outcome"] == "not_started" and row["reason"] == parts.NOT_TRIED:
        return False
    return row["outcome"] != "finished" or bool(row["exit_code"] and not row["failed"])


def _part(row: Mapping[str, Any]) -> str:
    if row["outcome"] == "finished":
        return f"{row['part']}: exit {row['exit_code']}, and no test in it failed"
    return f"{row['part']}: {_SAID[row['outcome']]}{_because(row['reason'])}"


def _text(reason: str) -> str:
    return {**_WHY, **_ENDED}.get(reason, reason)


def _because(reason: str) -> str:
    why = _text(reason)
    return f" ({why})" if why else ""


def _finish(done: Outcome) -> int:
    """The end can be unseen even if the command has not begun: the service that holds its place may have been there. Then it
    isn't 130, because whoever reads that takes it for a clean end."""
    unseen = not done.ended
    if unseen:
        _say(
            "nobody has seen the end of all that it started. What still runs keeps its place"
        )
    if done.outcome == "finished":
        code = done.exit_code or 0
        return 128 - code if code < 0 else code
    _say(_SAID[done.outcome] + _because(done.reason))
    return REFUSED if done.outcome == "cancelled" and unseen else _EXIT[done.outcome]


def machines(argv: Sequence[str]) -> int:
    """Outside of a checkout nobody has helpers. Machines that are set up for versions alone are only measured, and get no job,
    even in this checkout. An older harness on another machine doesn't say `disk` and `checks`."""
    from harness_core import machine_share

    parser = argparse.ArgumentParser(
        prog="harness machines",
        description="Show the emptiest machines first and the measurement behind each state.",
        allow_abbrev=False,
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "--json", action="store_true", help="table and all reports by name"
    )
    output.add_argument(
        "--details",
        action="store_true",
        help="also show each name's runs, queue, pause, warnings, settings and versions",
    )
    output.add_argument(
        "--sample",
        action="store_true",
        help="only this host's measurements as JSON, without querying any other machine",
    )
    parser.add_argument(
        "--set-up",
        action="store_true",
        help="give runs a quarter of this machine: writes host.toml if there is none, else shows the lines to add",
    )
    args = parser.parse_args(argv)
    config = paths.resolve()
    if args.sample:
        from harness_core import machine_sample

        if args.set_up:
            parser.error("--sample cannot be combined with --set-up")
        sample = machine_table.sample(machine_sample.report(config))
        print(json.dumps(sample | {"sent_at": time.time()}))
        return 0
    if args.set_up:
        room.set_up(config)
    others = dict(machines_.load(config))
    repo = None
    with suppress(HarnessError):
        repo = content.top(Path.cwd())
    if repo:
        others |= machines_.helpers(config, repo)
    destinations = trip.together(
        {name: machines_.reach(row) for name, row in others.items()}
    )
    with ThreadPoolExecutor() as pool:
        asked = {
            name: pool.submit(_look, machine) for name, machine in destinations.items()
        }
        for name, row in machines_.only_helpers(config).items():
            if not row["checkouts"] and name not in asked:
                asked[name] = pool.submit(machine_share.sample_only, row)
        views = {machines_.HERE: room.look(config, table=True)}
        views |= {name: answer.result() for name, answer in asked.items()}
    now = time.time()
    unknown = machines_.unknown(config)
    table = machine_share.details(config, views, now, warnings=unknown)
    if not args.json:
        _table(table)
        if not (args.details or args.set_up):
            for warning in unknown:
                print(warning)
            print(
                "harness machines --details shows runs, warnings, settings and versions by name."
            )
            return 0
        print()
    ends, has = machines_.ends(config), versions.view(config, now)
    if args.json:
        rows = [{"name": name, **view} for name, view in views.items()]
        for row in rows:
            reading = machine_table.fields(row.get("host"))
            if "agents" in machine_table.fields(reading.get("fits")):
                row["host"] = {**reading, "agent_basis": machine_table.AGENT_BASIS}
        said = {"schema": 1, "machines": rows, "trips": ends, "unknown": unknown, "versions": has, "table": table}  # fmt: skip
        print(json.dumps(said))
        return 0
    from harness_core import machine_activity

    active = [
        f"{row['name']} — {machine_activity.render(row['activity'])}"
        for row in table
        if row.get("activity")
    ]
    if active:
        print(*active, sep="\n", end="\n\n")
    for name, view in views.items():
        if len(views) > 1:
            print(f"--- {name}")
        if sample := view.get("host"):
            if (problem := sample.get("cutoff_error")) and problem != view.get(
                "room_error"
            ):
                print(problem)
            _host(sample)
        if view.get("obstacle") == "observation_only":
            print("Measurements only. No checkout can send runs here.")
        elif "unreachable" in view and "host" in view:
            print(f"Runs unavailable: {view.get('room_error', view['unreachable'])}")
        elif "unreachable" in view:
            print(f"No answer: {view['unreachable']}")
        elif "not_set" in view:
            print("Nothing runs here yet. Its host.toml needs all of these lines:\n")
            print(view["not_set"])
        else:
            _show(view)
        if report := view.get("t3"):
            _t3(report)
        for part in ("disk", "checks"):
            if view.get(part):
                print(view[part])
    if ends:
        told = ", ".join(f"{count} {how}" for how, count in ends.items())
        print(f"Trips of the last 30 days: {told}")
    for one in unknown:
        print(one)
    if has:
        print("\nVersion of the harness:", *map(versions.line, has), sep="\n  ")
    return 0


def _look(machine: trip.Machine) -> dict[str, Any]:
    try:
        return trip.look(machine, table=True)
    except trip.Gone as gone:
        return {"unreachable": f"connection_{gone}"}
    except OSError as error:
        return {"unreachable": f"connection_{type(error).__name__}"}


def _table(table: Sequence[machine_table.Row]) -> None:
    def number(value: float | None) -> str:
        return "?" if value is None else f"{value:.2f}".rstrip("0").rstrip(".")

    lines = [["Machine", "State", "CPU%", "Cores", "RAM free", "Disk free", "I/O%", "T3%", "WAL MiB", "Running", "Requested", "Runs", "Why", f"More agents ({machine_table.AGENT_BASIS}) or run cores"]]  # fmt: skip
    for row in table:
        wal = row["t3_wal"]
        activity = row.get("activity", {})
        fit = row.get("fits", {})
        lines.append(
            [
                ",".join(row["aliases"]),
                row["state"],
                number(row["cpu_pct"]),
                number(row["cores"]),
                number(row["memory_free_gb"]),
                number(row["disk_free_gb"]),
                number(row["disk_wait"]),
                number(row["t3_main"]),
                number(wal / (1 << 20) if wal is not None else None),
                *(
                    str(sum(activity[key].values())) if key in activity else "?"
                    for key in ("agents", "requested")
                ),
                row["runs"],
                row["reason"],
                f"{fit.get('agents', '?')} or {fit.get('cores', '?')}",
            ]
        )
    widths = [max(map(len, column)) for column in zip(*lines, strict=True)]
    for line in lines:
        print(
            "  ".join(
                cell.rjust(width) if 2 <= i <= 10 else cell.ljust(width)
                for i, (cell, width) in enumerate(zip(line, widths, strict=True))
            ).rstrip()
        )
    print("Running and Requested count agent threads. Runs lists heavy commands.")
    print("Free space in GiB. I/O is time stalled in the last minute. ? means unknown.")
    if any(row.get("fits") for row in table):
        print(
            "Estimates use up to seven days of measured demand. Agent measurements cover Linux Claude processes only."
        )
    if any(len(row["aliases"]) > 1 for row in table):
        print("Runs follow the machine names in order, separated by /.")


def _host(sample: Mapping[str, Any]) -> None:
    """Additional host counters, also where there is no run manager."""
    if intervals := sample.get("intervals"):
        counts = ", ".join(
            f"{machine_table.AGENT_BASIS} agents {n}" if k == "agents" else f"{k} {n}"
            for k, n in intervals.items()
        )
        print(f"Occupied ten-minute intervals used for the estimates ({counts}).")

    def value(key: str, divisor: int = 1) -> str:
        raw = sample.get(key)
        return "?" if raw is None else f"{raw / divisor:.4g}"

    print(
        f"Host: {value('idle_cores')} of {value('cores')} cores idle, load {value('load')}, "
        f"RAM {value('memory_free_gb')} of {value('memory_total_gb')} GiB free, "
        f"disk {value('disk_free_gb')} of {value('disk_total_gb')} GiB free, "
        f"CPU wait {value('cpu_wait')}%, memory wait {value('memory_wait')}%"
    )
    print(
        f"Disk read/write {value('read_bps', 1 << 20)}/{value('write_bps', 1 << 20)} MiB/s, "
        f"latency {value('latency_ms')} ms, "
        f"network in/out {value('receive_bps', 1 << 20)}/{value('send_bps', 1 << 20)} MiB/s"
    )


def _t3(report: Mapping[str, Any]) -> None:
    main, wal = report.get("t3_main"), report.get("t3_wal")
    if main is None and wal is None:
        return
    used = f"{main:.1f}%" if main is not None else "unknown"
    size = f"{wal / (1 << 20):.1f} MiB" if wal is not None else "unknown"
    line = f"T3 main thread {used}, write log {size}"
    if wal is not None and wal > listener_cost.WAL_MB << 20:
        if readers := report.get("longest"):
            names = ", ".join(f"{row['name']} (PID {row['pid']})" for row in readers)
            age = int(report["observed"] - readers[0]["since"])
            line += (
                f", longest observed read {names} for at least {age} s at last sample"
            )
        else:
            line += ", no sustained reader identified"
    print(line)


def _show(view: Mapping[str, Any]) -> None:
    most, taken, now = view["ceiling"], view["taken"], view["machine"]
    for said in view["blocked"]:
        print(f"Blocked: {said}")
    if view.get("obstacle") and not view["paused"]:
        print(f"New runs wait: {_text(view['obstacle'])}")
    only = view["only_on_cpus"]
    where = f"Processors {only}, for runs" if only else "The machine"
    print(
        f"Room for runs: {taken['cores']} of {most['cores']} cores, "
        f"{taken['memory_gb']:g} of {most['memory_gb']:g} GB memory, "
        f"{taken['disk_gb']:g} of {most['disk_gb']:g} GB disk taken"
    )
    wait = (
        f"somebody waited for the disk in {now['disk_wait']:g} % of the last minute"
        if view.get("host", now).get("disk_wait") is not None
        else "disk wait unknown"
    )
    disk = (
        "disk space unknown"
        if now["disk_free_gb"] is None
        else f"{now['disk_free_gb']:g} GB disk free"
    )
    print(
        f"{where}: {now['idle_cores']:g} of {now['cores']} cores idle, load {now['load']:g}, "
        f"{now['memory_free_gb']:g} GB memory and {disk}, {wait}"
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
    for run, status in view.get("cleanup", {}).items():
        if status == "pending":
            print(f"Cleanup pending for {run}. Its disk is still reserved.")
        else:
            print(f"Cleanup of {run} {status}. It holds no room.")
    if view["leftovers"]:
        print(
            f"Left behind in {len(view['leftovers'])} folder(s). They hold no room. "
            "The next run clears those it can identify."
        )
