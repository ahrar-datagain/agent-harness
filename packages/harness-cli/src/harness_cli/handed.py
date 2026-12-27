"""`harness handed`: what somebody has handed out, and that its end comes back to them by itself."""

import argparse
import json
import shlex
import sqlite3
import time
from collections.abc import Callable, Sequence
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

_ABOUT = """\
  harness handed run --on MACHINE -- COMMAND ...   it goes on there when you are gone, and its end comes to you
  harness handed run --name check -- 'a && b'      here. One text in quotes is run by bash as it is
  harness handed                                   what is out, and what has come back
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
    words: list[str] = opts.command[opts.command[:1] == ["--"] :]
    if not words:
        raise handed.No("handed_empty", "Say what is to run, after two dashes: harness handed run -- COMMAND")  # fmt: skip
    # harness: allow-text it goes into the script that is run
    command = words[0] if len(words) == 1 else shlex.join(words)
    name = opts.name
    if not name:
        # Only the names of the programs. What they are given can hold anything, and this goes to all machines.
        name = " ".join(Path(word).name for word in words[0].split()[:1] + words[1:2])
    name = _clean(name, "the name", 60)
    folder = opts.folder or ("" if opts.on else str(Path.cwd()))
    by, usual = opts.by, ""
    if opts.name and not by:
        by, usual = handed.usually(config, Path.cwd(), name)
        # Then it is ended before it is late.
        by = by if by < opts.limit else 0.0
    said = handed.hand_out(
        *(config, mine, name, command, now),
        place=opts.on,
        folder=folder,
        longest=opts.limit,
        promised=_clean(opts.result, "the file", 200),
        by=by,
        counts=str(handed.project(config, Path.cwd())) if opts.name else "",
        full_speed=opts.full_speed,
    )
    where = f" on {opts.on}" if opts.on else ""
    late = f" Usually {usual}. If it isn't through after {since(by)}, you hear that as well." if usual and by else ""  # fmt: skip
    donts = [f"{told} To stop it: `harness handed stop {said['id'][:6]}`." for told in (desk.donts(config.state, mine[1]) if opts.on else ())]  # fmt: skip
    return {**said, "name": name, "by": by, "donts": donts}, [
        *(f"[don't] {told}" for told in donts),
        f"{name} runs{where} and is ended after {since(opts.limit)} at the latest [{said['id'][:6]}].{late}",
        "Its end comes to you by itself, so there is nothing to look at. `harness handed` shows how it stands.",
    ]


def _begin(opts: argparse.Namespace, config: paths.HarnessPaths, mine: Address, now: float) -> Said:  # fmt: skip
    name = _clean(opts.name, "the name", 60)
    id_ = handed.begins(config.state, mine, name, now)
    # A name that can't be pasted safely has an ID that can.
    end = screen.command("harness handed end {} --code $?", name) or screen.command("harness handed end {} --code $?", id_)  # fmt: skip
    return {"ok": True, "id": id_}, [
        f"{name} is out [{id_[:6]}]. Whoever does it says at its end, on this machine: {end}"
    ]


def _end(opts: argparse.Namespace, config: paths.HarnessPaths, _: Address, now: float) -> Said:  # fmt: skip
    # A script passes on whatever it has printed last. If that were refused, nobody would ever hear of its end.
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


def _list(_: argparse.Namespace, config: paths.HarnessPaths, mine: Address, now: float) -> Said:  # fmt: skip
    still, back, world = handed.listed(config.state, mine, now)
    out = [
        f"{one.name}{f' on {one.place}' if one.place else ''}: {how} [{one.id[:6]}]"
        for one, how in still
    ]
    if out:
        out = [f"Still out ({len(out)}):", *out]
    began = [turn for turn in world.turns if world.tells(turn, mine)]
    if began:
        out.append(f"Threads that you began ({len(began)}):")
        out += [handed_turns.stands(turn, world, now) for turn in sorted(began, key=lambda turn: turn.wrote)]  # fmt: skip
    lately = [job for job in back if now - job.when < 86_400]
    if lately:
        out.append(f"Came back in the last day ({len(lately)}):")
        out += [f"{since(now - job.when)} ago: {handed.ended(job, world)}" for job in lately]  # fmt: skip
    handed.seen(config.state, [job.id for job in back], now, mine[1])
    found = {
        "ok": True,
        "out": [{**one._asdict(), "stands": how} for one, how in still],
        "back": [job._asdict() for job in back],
        "threads": [turn._asdict() for turn in began],
    }
    return found, out or ["You have nothing out, and nothing has come back in the last day."]  # fmt: skip


def _hooks(opts: argparse.Namespace) -> int:
    """They run at the end of every turn. Without them everything works, ten minutes later."""
    from . import review_hooks

    def entry(event: str, root: Path, is_codex: bool, acp: bool = False) -> settings.Registration:  # fmt: skip
        return review_hooks.entry("handed", event, root, is_codex, acp)

    wants = argparse.Namespace(action=opts.hook_action, agent=opts.agent, dry_run=getattr(opts, "dry_run", False))  # fmt: skip
    return review_hooks.manage("handed", entry, wants, paths.resolve())


def run(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness handed",
        allow_abbrev=False,
        description="What you have handed out. Its end comes back to you by itself.",
        epilog=_ABOUT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cli.add_argument("--json", action="store_true")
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
    does: dict[str | None, Does] = {
        **{None: _list, "run": _run, "begin": _begin, "end": _end},
        **{"show": _show, "stop": _stop, "forget": _forget},
    }
    opts = cli.parse_args(argv)
    if opts.action == "hooks":
        return _hooks(opts)
    result: dict[str, Any]
    try:
        # Whoever ends something need not be an agent. A script on the same machine does it.
        mine = ("", "") if opts.action == "end" else _me()
        result, out = does[opts.action](opts, paths.resolve(), mine, time.time())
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
    print(json.dumps(result) if opts.json else "\n".join(out))
    return 0 if result["ok"] else 3
