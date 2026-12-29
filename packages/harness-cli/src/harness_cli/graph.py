"""`harness desk graph`: which pieces of a project are open, who works on each, what it waits for and what comes next, in one screen. Also one
piece by itself, and all that stands still."""

import argparse
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Any, Final

from harness_core import (
    desk,
    paths,
    project_views,
    threads,
    wish_to_live,
    work_graph,
)
from harness_core.threads import Address

type Said = tuple[dict[str, Any], list[str]]

ANYBODY: Final = ("graph",)
_OTHERS, _SHOWN = 2, 12
"""In so many other projects a piece is looked for, and so many that fit are named."""
_ABOUT: Final = """\
  harness desk graph                 the project of this folder: open pieces, who is at them, what comes next, what went live today
  harness desk graph PIECE           one piece: its writer, captain and lead, what comes next, what holds it back, what it makes possible
  harness desk graph TICKET          its open pieces, and from the wish to live: each part, when it went live and how long it only waited
  harness desk graph --waits         what stands still, by cause and time, and who can do something about it now
  harness desk graph PROJECT --all   another project by its name in T3, and every piece
  harness desk graph --json          the same as `work` and `live`, in the form in which Colophon takes it

It is worked out each time, and nobody keeps it. What is wrong in it is wrong in one of its sources: docs/graph.md."""


def _means(world: desk.World, text: str) -> tuple[str, str]:
    """Which project somebody names, and which piece. A project can stand in front of its piece."""
    want = text.casefold()
    for title in sorted({*world.projects.values()} - {""}, key=len, reverse=True):
        if want == title.casefold() or want.startswith(title.casefold() + " "):
            return title, text[len(title) :].strip()
    return "", text


def _graph(opts: argparse.Namespace, state: Path, me: Address, now: float) -> Said:
    if opts.send:
        return {"ok": True}, project_views.send(paths.resolve())
    world = desk.world(state, me[0])
    text = threads.one_line(" ".join(opts.what), 200)
    project, name = _means(world, text)
    repos = set[str]() if project else desk.works_in(Path.cwd())
    if name and opts.waits:
        raise desk.No("desk_two_views", f'`--waits` is for a whole project, and none is called "{name}". For one piece leave `--waits` away.')  # fmt: skip
    if not project and not repos and not name:
        raise desk.No("desk_no_project", "This folder has no known project. Name one with `harness desk graph PROJECT`.")  # fmt: skip
    if threads.TICKET.fullmatch(name.upper()):
        return _ticket(opts, state, world, me, project, repos, name.upper())
    if name:
        return _piece(opts, state, world, me, project, repos, name)
    of = project_views.parts(state, repos) if opts.json else {}
    graph, names = work_graph.whole(state, project, repos, of, world, names=not opts.json)  # fmt: skip
    if opts.waits:
        groups = [{"cause": cause, "hours": round(time_ / 3600, 1), "units": [unit.id for unit in its]} for cause, time_, its in work_graph.causes(graph)]  # fmt: skip
        most = 100_000 if opts.all else work_graph.LINES
        return {"ok": True, "still": groups}, work_graph.still(graph, me, most)
    if opts.json:
        return {"ok": True, "work": work_graph.work(graph), "live": work_graph.live(state, graph)}, []  # fmt: skip
    sent = project_views.told(state, world, graph.repos, now)
    most = 100_000 if opts.all else work_graph.LINES - bool(sent)
    return {"ok": True}, [*work_graph.lines(graph, names, most), *[sent] * bool(sent)]


def _ticket(opts: argparse.Namespace, state: Path, world: desk.World, me: Address, project: str, repos: Collection[str], key: str) -> Said:  # fmt: skip
    """The open pieces of a ticket, and how long it took from the wish to each part that is live."""
    went = wish_to_live.of(state, world, [key])[key]
    try:
        found, rows = _piece(opts, state, world, me, project, repos, key)
    except desk.No:
        if went["unsure"] == wish_to_live.NONE and not went["parts"] and not went["gaps"]:  # fmt: skip
            raise
        found, rows = {"ok": True}, [f"No open piece of {key}."]
    return {**found, "wish_to_live": went}, [*rows, *wish_to_live.lines(went)]


def _piece(opts: argparse.Namespace, state: Path, world: desk.World, me: Address, project: str, repos: Collection[str], name: str) -> Said:  # fmt: skip
    """One piece by itself. Who names no project means the one of their folder, or else the one in which somebody works on it."""
    words = name.casefold().split()
    # A piece has the name of its thread, or the one under which it was handed in.
    # Look among the current titles first. An old hand-in must not displace a current title from the few projects we open.
    titles = {
        who: title for who, (title, _) in world.titles.items() if who in world.projects
    }
    current = {
        world.projects[who]
        for who, title in titles.items()
        if all(word in title.casefold() for word in words)
    }
    exact = {
        world.projects[who]
        for who, title in titles.items()
        if desk.unit_of(title).casefold() == name.casefold()
    }
    handed = {
        world.projects[who]
        for line in world.lines
        if (who := threads.follow(world.moves, line.sender)) in world.projects
        and all(word in line.unit.casefold() for word in words)
    }
    others = sorted(
        (current | handed) - {"", project},
        key=lambda p: (p not in exact, p not in current, p),
    )
    over: list[str] = []
    for where, those in [(project, repos)] * bool(project or repos) + [(other, ()) for other in others[:_OTHERS] if not project]:  # fmt: skip
        # harness: allow-loop-io the project of this folder, and only if the piece isn't there one or two others
        graph, names = work_graph.whole(state, where, those, None, world, names=not opts.json)  # fmt: skip
        its = work_graph.find(graph, name)
        if len(its) == 1:
            found = {"ok": True, **work_graph.one(graph, its[0])} if opts.json else {"ok": True}  # fmt: skip
            return found, work_graph.piece(graph, its[0], names, me)
        if its:
            rows = [f"  {unit.name} · {', '.join(filter(None, (unit.ticket, unit.state)))} · {unit.who.machine}, {unit.who.state}" for unit in its[:_SHOWN]]  # fmt: skip
            more = [f"  … and {len(its) - _SHOWN} more"] * (len(its) > _SHOWN)
            return {"ok": True, "units": [unit.id for unit in its]}, [f"{len(its)} open pieces of {graph.project} fit. Name one of them:", *rows, *more]  # fmt: skip
        over = over or work_graph.was(graph, name)
    if over:
        return {"ok": True}, [f'No open piece is called "{name}".', *over[:_SHOWN]]  # fmt: skip
    raise desk.No("desk_no_piece", f'No open piece and no project is called "{name}". `harness desk graph` has all pieces of the project of this folder, and `harness desk graph PROJECT` those of another one.')  # fmt: skip


def add(sub: Any) -> Mapping[str, Callable[..., Said]]:
    graph = sub.add_parser("graph", allow_abbrev=False, help="who does what, what waits for what, and what comes next", epilog=_ABOUT, formatter_class=argparse.RawDescriptionHelpFormatter)  # fmt: skip
    graph.add_argument("what", nargs="*", metavar="PROJECT | PIECE", help="a project by its name in T3 (by default that of this folder), or one piece by its name, ticket or thread")  # fmt: skip
    graph.add_argument("--waits", action="store_true", help="only what stands still, by cause, with who can do something about it now")  # fmt: skip
    graph.add_argument("--all", action="store_true", help="every piece, however many lines that is")  # fmt: skip
    graph.add_argument("--send", action="store_true", help="send what is new to the page that people see. It happens by itself once a minute")  # fmt: skip
    graph.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return {"graph": _graph}
