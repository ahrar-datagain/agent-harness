"""`harness handed`: what somebody has handed out, and that its end comes back to them by itself."""

import argparse
import json
import shlex
import sqlite3
import sys
import time
from collections.abc import Callable, Sequence
from itertools import chain
from pathlib import Path
from typing import Any

from harness_core import (
    credential_text,
    desk,
    handed,
    handed_turns,
    in_hand,
    paths,
    screen,
    threads,
)
from harness_core.errors import HarnessError
from harness_core.guard import settings
from harness_core.neighbours import since
from harness_core.threads import Address

from .room import limit

_NAME_LENGTH = 60

_ABOUT = """\
  harness handed run --on MACHINE -- COMMAND ...   it goes on there when you are gone, and its end comes to you
  harness handed run --name check -- 'a && b'      here. One text in quotes is run by bash as it is
  harness handed                                   pending work, unread results and a short recap
  harness handed --recent                          include details of jobs and helper turns from the last day
  harness handed --json                            all retained results, including those already read
  harness handed show NAME                         the end of what it has printed, also from the other machine
  harness handed stop NAME                         ends it
  harness handed forget NAME                       you don't wait for it any more. It goes on

For a script that is started in another way, on this machine:
  harness handed begin NAME
  harness handed end NAME --code $? [--said "In one line how it went"] [--result FILE]

For a person: a thread that you began says at once that its turn has ended, and not ten minutes later:
  harness handed hooks add [--agent claude|codex|antigravity]       also remove, status, show

There is nothing to look at and nothing to ask meanwhile. At work you read an end at your next step. If you rest, you are
woken once.
"""

type Said = tuple[dict[str, Any], list[str]]
type Does = Callable[[argparse.Namespace, paths.HarnessPaths, Address, float], Said]


def _me() -> Address:
    from harness_core import desk

    return desk.me()


def _clean(text: str, what: str, most: int) -> str:
    said = threads.one_line(text, most)
    if any(found.sure for found in credential_text.find(text)):
        raise handed.No("handed_secret", f"This looks like a password or a key, in {what}. It is shown on all your machines, so leave it out.")  # fmt: skip
    return said


def _run(opts: argparse.Namespace, config: paths.HarnessPaths, mine: Address, now: float) -> Said:  # fmt: skip
    """Without a name it gets only those of the programs: what they are given can hold anything, and this goes to all machines.
    The service starts elsewhere, so a folder on this machine is given in full, for the command, its result and the record. The
    project is looked up while a worktree of it still exists, and by the folder here if the command goes to another machine,
    because a path from there says nothing here. What usually takes longer than the limit is ended before it is late."""
    words: list[str] = opts.command[opts.command[:1] == ["--"] :]
    if not words:
        raise handed.No("handed_empty", "Say what is to run, after two dashes: harness handed run -- COMMAND")  # fmt: skip
    # harness: allow-text it goes into the script that is run
    command = words[0] if len(words) == 1 else shlex.join(words)
    name = opts.name
    if not name:
        name = " ".join(Path(word).name for word in words[0].split()[:1] + words[1:2])
    name = _clean(name, "the name", _NAME_LENGTH)
    folder = opts.folder or ""
    if not opts.on:
        try:
            folder = str(Path(folder).expanduser().resolve())
        except RuntimeError as exc:
            raise handed.No(
                "handed_no_folder", "Cannot resolve the local job directory."
            ) from exc
    by, usual = opts.by, ""
    counts = ""
    if opts.name:
        origin = handed.project(config, Path.cwd() if opts.on else Path(folder))
        counts = str(origin)
        if not by:
            by, usual = handed.usually(config, origin, name)
            by = by if by < opts.limit else 0.0
    said = handed.hand_out(
        *(config, mine, name, command, now),
        place=opts.on,
        folder=folder,
        longest=opts.limit,
        promised=_clean(opts.result, "the file", 200),
        by=by,
        counts=counts,
        full_speed=opts.full_speed,
    )
    where = f" on {opts.on}" if opts.on else ""
    late = f" Usually {usual}. If it isn't through after {since(by)}, you hear that as well." if usual and by else ""  # fmt: skip
    donts = [f"{told} To stop it: `harness handed stop {said['id'][:6]}`." for told in (desk.donts(config.state, mine[1]) if opts.on else ())]  # fmt: skip
    return {**said, "name": name, "by": by, "donts": donts}, [
        *(f"[don't] {told}" for told in donts),
        f"{name} runs{where} and is ended after {since(opts.limit)} at the latest [{said['id'][:6]}].{late}",
        "You hear when it ends.",
    ]


def _begin(opts: argparse.Namespace, config: paths.HarnessPaths, mine: Address, now: float) -> Said:  # fmt: skip
    """A name that can't be pasted safely has an ID that can."""
    name = _clean(opts.name, "the name", _NAME_LENGTH)
    id_ = handed.begins(config.state, mine, name, now)
    end = screen.command("harness handed end {} --code $?", name) or screen.command("harness handed end {} --code $?", id_)  # fmt: skip
    return {"ok": True, "id": id_}, [
        f"{name} is out [{id_[:6]}]. Whoever does it says at its end, on this machine: {end}"
    ]


def _end(opts: argparse.Namespace, config: paths.HarnessPaths, _: Address, now: float) -> Said:  # fmt: skip
    """A script passes on whatever it has printed last. If that were refused, nobody would ever hear of its end."""
    said, result = handed.line(opts.said), handed.line(opts.result)
    if result == handed.HIDDEN:
        result = f"The name of its file {result}"
    id_ = handed.ends(config.state, opts.name, opts.code, said, result, now)
    handed.tell_soon(config.state)
    return {"ok": True, "id": id_}, ["Whoever handed it out hears it now."]


def _stop(opts: argparse.Namespace, config: paths.HarnessPaths, mine: Address, now: float) -> Said:  # fmt: skip
    id_, place = handed.pick(config.state, mine, opts.name, now)
    return handed.there(config, place, {"do": "stop", "id": id_}), ["It is stopped."]


def _show(opts: argparse.Namespace, config: paths.HarnessPaths, mine: Address, now: float) -> Said:  # fmt: skip
    id_, place = handed.pick(config.state, mine, opts.name, now, showing=True)
    ask = {"do": "show", "id": id_, "lines": opts.lines}
    said = handed.there(config, place, ask)
    return said, said["lines"]


def _forget(opts: argparse.Namespace, config: paths.HarnessPaths, mine: Address, now: float) -> Said:  # fmt: skip
    id_ = handed.forget(config.state, mine, opts.name, now)
    return {"ok": True, "id": id_}, ["You hear no more of it. If it still runs, it goes on."]  # fmt: skip


type _Group = tuple[Address, str, str, str, str]


def _recap(
    earlier: list[handed.Job],
    unread: list[handed.Job],
    world: handed.World,
    state: Path,
) -> str:
    """Times are compared only on the same machine. That two desks have one owner today doesn't join what they had before."""
    finished = (handed.FINISHED, handed.LEFT)
    targets = (
        handed.targets(state, [job.id for job in chain(earlier, unread)])
        if any(job.how not in finished for job in earlier)
        and any(job.how in finished for job in chain(earlier, unread))
        else {}
    )

    def group(job: handed.Job) -> _Group | None:
        """Only `--name` says that two commands are the same job. A label made from the command, such as "uv run", says nothing,
        and a name that was cut can stand for several."""
        if not job.name or (len(job.name) == _NAME_LENGTH and job.name.endswith("…")):
            return None
        sent = world.out.get(job.id)
        target = targets.get(job.id)
        if not sent or not sent.folder or sent.name != job.name or target is None:
            return None
        if not sent.place and not Path(target).is_absolute():
            return None
        return world.owner(job), job.machine, sent.folder, target, job.name

    latest: dict[tuple[Address, _Group], handed.Job] = {}
    for job in chain(earlier, unread):
        if job.how in finished and (key := group(job)) is not None:
            identity = (world.now(job.giver), key)
            if identity not in latest or job.begun > latest[identity].begun:
                latest[identity] = job

    transfers = {
        world.now(old): (at, world.now(new))
        for at, old, new in sorted(world.board.heirs)
    }

    def succeeded(job: handed.Job) -> bool:
        """Both the times of handing out and those of handing over are by the giver's clock. They have to rise, even if a desk
        comes back to whom it was."""
        if (key := group(job)) is None:
            return False
        giver = world.now(job.giver)
        since = 0.0
        while True:
            later = latest.get((giver, key))
            if later and later.begun > job.ended and world.out[later.id].begun > since:
                return True
            if (step := transfers.get(giver)) is None:
                return False
            if step[0] <= since or step[0] < world.out[job.id].begun:
                return False
            since, giver = step

    problems, stopped = list[handed.Job](), list[handed.Job]()
    followed: list[str] = []
    done = 0
    for job in earlier:
        if job.how in finished:
            done += 1
        elif succeeded(job):
            followed.append(job.name)
        elif job.how == handed.STOPPED:
            stopped.append(job)
        else:
            problems.append(job)
    problems.extend(stopped)
    parts = [
        f"{job.name} {handed.HOW[job.how]} [{job.id[:6]}]"
        for job in problems[: handed.SHOWN]
    ]
    if len(problems) > handed.SHOWN:
        parts.append(f"{len(problems) - handed.SHOWN} more with problems")
    if done:
        parts.append(f"{done} finished")
    if len(followed) == 1:
        parts.append(f"earlier {followed[0]} issue followed by success")
    elif followed:
        parts.append(f"{len(followed)} earlier issues followed by successes")
    return f"Seen (24h) · {', '.join(parts)} · more with --recent"


def _list(
    config: paths.HarnessPaths,
    mine: Address,
    now: float,
    *,
    recent: bool = False,
    raw: bool = False,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """As in `handed._back`, what a substitute has read never takes the result from whoever handed it out, and whoever took over
    has the earlier ones too. Only details count as read, because after a plain recap a successor may still be owed the
    summary."""
    still, back, world = handed.listed(config.state, mine, now)
    out = [
        f"{one.name}{f' on {one.place}' if one.place else ''}: {how} [{one.id[:6]}]"
        for one, how in still
    ]
    if out:
        out = [f"Still out ({len(out)}):", *out]
    began = [
        turn
        for turn in world.turns
        if world.tells(turn, mine) or handed_turns.read_result(world, turn, mine)
    ]
    detailed: list[handed.Turn] = []
    if began:
        pending = [turn for turn in began if not turn.held and not turn.ended]
        results = [turn for turn in began if turn.held or turn.ended]
        results.sort(
            key=lambda turn: (
                not handed_turns.problem(turn),
                handed_turns.read_result(world, turn, mine),
                -turn.ended,
                turn.id,
            )
        )
        if raw:
            detailed = results
        elif recent:
            detailed = [
                turn
                for turn in results
                if turn.held
                or now - turn.ended < handed.OLD_S
                or not handed_turns.read_result(world, turn, mine)
            ]
        else:
            detailed = [turn for turn in results if handed_turns.problem(turn)][
                : handed.SHOWN
            ]
        out.append(f"Helper turns ({len(pending)} pending, {len(results)} reported):")
        for turn in chain(pending, detailed):
            text = handed_turns.stands(turn, world, now)
            out.append(f"{text} · {turn.said}" if turn.said else text)
        if fewer := len(results) - len(detailed):
            more = "--json" if recent else "--recent"
            shown_turns = set(detailed)
            problems = sum(
                handed_turns.problem(turn)
                for turn in results
                if turn not in shown_turns
            )
            out.append(
                f"{fewer} more ({problems} failed or held). Details with `harness handed {more}`."
            )
    unread, earlier = list[handed.Job](), list[handed.Job]()
    for job in back:
        if not world.told(job.id) or (
            world.now(job.giver) == mine and not world.has_read(job.id, mine)
        ):
            unread.append(job)
        elif now - job.when < handed.OLD_S:
            earlier.append(job)
    if unread:
        out.append(f"Came back ({len(unread)}):")
        out += [f"{since(now - job.when)} ago: {handed.ended(job, world)}" for job in unread]  # fmt: skip
    if earlier:
        if recent:
            out.append(f"Already reported in the last day ({len(earlier)}):")
            out += [f"{since(now - job.when)} ago: {handed.ended(job, world)}" for job in earlier]  # fmt: skip
        else:
            out.append(_recap(earlier, unread, world, config.state))
    elif back and not unread:
        out.append("Older results are in `harness handed --json`.")
    found = {
        "ok": True,
        "out": [{**one._asdict(), "stands": how} for one, how in still],
        "back": [job._asdict() for job in back],
        "threads": [{**turn._asdict(), "id": turn.id} for turn in began],
    }
    shown = back if raw else chain(unread, earlier) if recent else unread
    ids = [job.id for job in shown if not world.has_read(job.id, mine)]
    for turn in detailed:
        if handed_turns.uncertain_failure(world, turn):
            ids.append(handed_turns.inspection_key(turn))
        if handed_turns.proven(world, turn) and not world.has_read(turn.id, mine):
            ids.extend(handed_turns.shown(world, turn))
    return found, out or ["You have nothing out and no results."], ids


def _hooks(opts: argparse.Namespace) -> int:
    """They run at the end of every turn. Without them everything works, ten minutes later."""
    from . import review_hooks

    def entry(event: str, root: Path, is_codex: bool, acp: bool = False) -> settings.Registration:  # fmt: skip
        return review_hooks.entry("handed", event, root, is_codex, acp)

    wants = argparse.Namespace(action=opts.hook_action, agent=opts.agent, dry_run=getattr(opts, "dry_run", False))  # fmt: skip
    return review_hooks.manage("handed", entry, wants, paths.resolve())


def run(argv: Sequence[str]) -> int:
    """Whoever ends something need not be an agent. A script on the same machine does it."""
    cli = argparse.ArgumentParser(
        prog="harness handed",
        allow_abbrev=False,
        description="What you have handed out. Its end comes back to you by itself.",
        epilog=_ABOUT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cli.add_argument("--json", action="store_true")
    cli.add_argument("--recent", action="store_true", help="show individual jobs and helper turns from the last day plus unread results")  # fmt: skip
    sub = cli.add_subparsers(dest="action")
    go = sub.add_parser("run", allow_abbrev=False, help="start a command, here or there")  # fmt: skip
    go.add_argument("--on", default="", metavar="MACHINE", help="a name in host.toml")
    go.add_argument("--name", default="", help="what you call it")
    go.add_argument("--in", dest="folder", default="", metavar="FOLDER", help="where it runs. Here: this folder. Elsewhere: the home folder")  # fmt: skip
    go.add_argument("--limit", type=limit, default=float(handed.LIMIT_S), metavar="TIME", help="it is ended after so long (2h)")  # fmt: skip
    go.add_argument("--by", type=limit, default=0.0, metavar="TIME", help="it should be through after so long. If not, you hear that once. With --name and without this, it goes by how long the last ones took")  # fmt: skip
    go.add_argument("--result", default="", metavar="FILE", help="a file that is to be there at the end. You hear whether it is")  # fmt: skip
    go.add_argument("--full-speed", action="store_true", help="it doesn't give way to the agents there. Only for what somebody waits for")  # fmt: skip
    go.add_argument("command", nargs=argparse.REMAINDER)
    begin = sub.add_parser("begin", allow_abbrev=False, help="something else is out")
    begin.add_argument("name")
    end = sub.add_parser("end", allow_abbrev=False, help="it has ended")
    end.add_argument("name")
    end.add_argument("--code", type=int, required=True, help="0 if it went well")
    end.add_argument("--said", default="", metavar="TEXT")
    end.add_argument("--result", default="", metavar="FILE")
    show = sub.add_parser("show", allow_abbrev=False, help="what it has printed last")
    show.add_argument("--lines", type=int, default=40)
    stop = sub.add_parser("stop", allow_abbrev=False, help="end it")
    forget = sub.add_parser("forget", allow_abbrev=False, help="don't wait for it")
    for one in (show, stop, forget):
        one.add_argument("name", metavar="NAME", help="or the beginning of its ID")
    for one in (go, begin, end, show, stop, forget):
        one.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    hooks = sub.add_parser("hooks", allow_abbrev=False, help="the end of a turn, said by the provider at once")  # fmt: skip
    hsub = hooks.add_subparsers(dest="hook_action", required=True)
    for name in ("show", "add", "status", "remove"):
        one = hsub.add_parser(name, allow_abbrev=False)
        one.add_argument("--agent", choices=("claude", "codex", "antigravity"))
        if name in ("add", "remove"):
            one.add_argument("--dry-run", action="store_true")
    does: dict[str, Does] = {
        "run": _run,
        "begin": _begin,
        "end": _end,
        "show": _show,
        "stop": _stop,
        "forget": _forget,
    }
    opts = cli.parse_args(argv)
    if opts.recent and (opts.json or opts.action is not None):
        cli.error("--recent applies only to the plain list: harness handed --recent")
    if opts.action == "hooks":
        return _hooks(opts)
    result: dict[str, Any]
    receipt: tuple[Path, list[str], float, str] | None = None
    try:
        mine = ("", "") if opts.action == "end" else _me()
        config, now = paths.resolve(), time.time()
        if opts.action is None:
            result, out, ids = _list(
                config, mine, now, recent=opts.recent, raw=opts.json
            )
            if ids:
                receipt = config.state, ids, now, mine[1]
        else:
            result, out = does[opts.action](opts, config, mine, now)
    except handed.Unknown as exc:
        said = f"{exc.said} Nobody knows whether it was done. `harness handed` says so as soon as that machine is heard."
        result, out = {"ok": False, "code": exc.code, "message": said}, [said]
    except handed.No as exc:
        result, out = {"ok": False, "code": exc.code, "message": exc.said}, [exc.said]
        if exc.code == "handed_unknown":
            its = in_hand.beside(paths.resolve().state, [opts.name], Path.cwd(), time.time())  # fmt: skip
            result |= {"ok": bool(its) and opts.action == "show", "is": its}
            out += its
    except (OSError, sqlite3.Error, HarnessError) as exc:
        said = getattr(exc, "said", "") or f"It can't be read or written right now ({getattr(exc, 'code', type(exc).__name__)})."  # fmt: skip
        result, out = {"ok": False, "code": "handed_unavailable", "message": said}, [said]  # fmt: skip
    text = (json.dumps(result) if opts.json else "\n".join(out)) + "\n"
    if sys.stdout.write(text) != len(text):
        raise HarnessError("handed_write_short")
    if receipt:
        sys.stdout.flush()
        try:
            handed.seen(*receipt)
        except OSError, sqlite3.Error, HarnessError:
            print(
                "Could not mark these results as read. They may appear again.",
                file=sys.stderr,
            )
            return 3
    return 0 if result["ok"] else 3
