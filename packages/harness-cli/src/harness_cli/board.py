"""`harness desk board`: the board for people, and its way to Colophon."""

import argparse
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from harness_core import board, board_page, board_send, board_timer, desk, paths
from harness_core.errors import HarnessError
from harness_core.neighbours import since
from harness_core.stopping import listening
from harness_core.threads import Address
from harness_core.walk_folder import Stop

type Said = tuple[dict[str, Any], list[str]]

ANYBODY = ("board",)
"""It also works in a shell without a thread, and a timer starts it."""

_ABOUT = """\
  harness desk board                 what stands on it, what is only counted there, and when it went out last
  harness desk board publish         send it now
  harness desk board publish --replaces 7     once, if version 7 is live and the board may take its place
  harness desk board on | off        send it by itself, every ten minutes at most

What is set up stands in ~/.config/agent-harness/board.toml. See docs/board.md.
"""


def _chosen(address: bool = True) -> board.Settings:
    config = paths.resolve()
    found = board.settings(config)
    if not found or address and not found.address:
        raise desk.No("board_not_set_up", f"No board is set up here. It takes address, workspace and lead in {config.config / 'board.toml'}: see docs/board.md.")  # fmt: skip
    return found


def _show(state: Path, now: float) -> Said:
    config, chosen = paths.resolve(), _chosen(address=False)
    if not chosen.address:
        rows = board.checks(chosen.checks, now) if chosen.checks else []
        out = [f"This machine says how these checks stand, and another one publishes. {len(rows)} in {chosen.checks}:"]  # fmt: skip
        out += [f"  {one['name']}: {one['state']}, {len(one['pieces'])} pieces" + (f", {one['odd']} lines that can't be understood" if one["odd"] else "") for one in rows]  # fmt: skip
        return {"ok": True, "checks": rows}, out
    found, at, bad = board_send.preview(config, chosen, now)
    kept = board_send.last(config, chosen)
    out = [f"{len(found.pieces)} pieces on the board. The page as it would go out: {at}"]  # fmt: skip
    for one in found.pieces:
        when = f", {since(now - one.since)} ago" if one.since else ""
        out.append(f"  {board_page.WORDS[one.state][0]}: {one.name}{when}")
    if found.bare:
        out.append(f"Only counted, because nobody has said for people what they are: {', '.join(found.bare)}")  # fmt: skip
    if found.again:
        out.append(f"Out already, and nobody has said what is new in the next part: {', '.join(found.again)}")  # fmt: skip
    out += [f"Only counted, because of a private name or a key in the words: {unit} ({rule})" for unit, rule in bad.items()]  # fmt: skip
    out += found.trouble
    if found.blind:
        out.append(f"Nobody can say how all pieces stand, so nothing would go out now: {' '.join(found.blind)}")  # fmt: skip
    if sent := kept.get("sent"):
        out.append(f"Sent last {since(now - sent)} ago, version {kept['number']}: {kept['url']}")  # fmt: skip
    else:
        out.append("Nothing was sent from here yet.")
    if kept.get("failed"):
        out.append(f"It hasn't got through for {since(now - kept['failed'])}, tried {kept['tries']} times.")  # fmt: skip
    if until := board.is_quiet(found.quiet, now):
        out.append(f"Quiet until {board_page.moment(chosen, until)}.")
    by_itself = {"on": "It goes out by itself.", "none": "It doesn't go out by itself: `harness desk board on`."}  # fmt: skip
    timer = board_timer.state()
    out.append(by_itself.get(timer, f"Its timer is {timer}: `harness desk board on`."))
    pieces = [one._asdict() for one in found.pieces]
    answer = {"pieces": pieces, "counted": found.bare, "again": found.again, "private": bad, "earlier": found.earlier}  # fmt: skip
    return {"ok": True, **answer, "trouble": [*found.trouble, *found.blind], "timer": timer, "page": str(at)}, out  # fmt: skip


def _board(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    try:
        return _does(opts, state, now)
    except desk.No:
        raise
    except Stop as exc:
        raise desk.No("board_stopped", " ".join(exc.lines)) from None
    except (OSError, sqlite3.Error, HarnessError) as exc:
        name = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        said = {"state_lock_busy": "Another run of the board is going on right now.", "no_scheduler": "This user has no systemd here, so nothing can start the board by itself."}  # fmt: skip
        raise desk.No("board_unavailable", said.get(name, f"The board can't be worked out or sent right now ({name}).")) from None  # fmt: skip


def _does(opts: argparse.Namespace, state: Path, now: float) -> Said:
    out: list[str] = []
    if opts.what == "publish":
        with listening() as stopping:
            call = board_send.Call(paths.resolve(), _chosen(), now, opts.due, opts.replaces, stopping)  # fmt: skip
            return board_send.publish(call, out.append), out
    if opts.what == "on":
        chosen = _chosen()
        board.quiet(chosen)
        board_timer.apply()
        return {"ok": True}, [f"The board goes to {chosen.address} in {chosen.workspace} by itself now, every ten minutes at most."]  # fmt: skip
    if opts.what == "off":
        there = board_timer.remove()
        return {"ok": True}, ["It is off. The page stays as it is." if there else "It wasn't on."]  # fmt: skip
    return _show(state, now)


def add(sub: Any) -> Mapping[str, Callable[..., Said]]:
    cli = sub.add_parser(
        "board",
        allow_abbrev=False,
        help="the board for people, and its page",
        description="Which pieces of work there are, in words for people, and how far each is.",
        epilog=_ABOUT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cli.add_argument("what", nargs="?", choices=("publish", "on", "off"))
    cli.add_argument("--replaces", type=int, default=0, metavar="VERSION")
    cli.add_argument("--due", action="store_true", help="only if it is time and something has changed")  # fmt: skip
    cli.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return {"board": _board}
