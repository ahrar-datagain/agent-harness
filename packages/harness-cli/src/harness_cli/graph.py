import argparse
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Any, Final

from harness_core import (
    desk,
    paths,
    project_views,
    task_names,
    threads,
    wish_to_live,
    work_graph,
)
from harness_core.threads import Address

type Said = tuple[dict[str, Any], list[str]]

ANYBODY: Final = ("graph",)
_OTHERS, _SHOWN = 2, 12
_ABOUT: Final = """\
  harness desk graph                 the project of this folder: open pieces, who is at them, what comes next, what went live today
  harness desk graph PIECE           one piece: its writer, captain and lead, what comes next, what holds it back, what it makes possible
  harness desk graph TICKET          its open pieces, and from the wish to live: each part, when it went live and how long it only waited
  harness desk graph --waits         what stands still, by cause and time, and who can do something about it now
  harness desk graph PROJECT --all   another project by its name in T3, and every piece
  harness desk graph --json          the same as `work` and `live`, in the form in which Colophon takes it"""


def _means(world: desk.World, text: str) -> tuple[str, str]:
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
        raise desk.No("desk_two_views", f'`--waits` is for a whole project, and none is called "{name}". For one piece leave `--waits` away.')
    if not project and not repos and not name:
        raise desk.No("desk_no_project", "This folder has no known project. Name one with `harness desk graph PROJECT`.")
    if threads.TICKET.fullmatch(name.upper()):
        return _ticket(opts, state, world, me, project, repos, name.upper())
    if name:
        return _piece(opts, state, world, me, project, repos, name)
    of = project_views.parts(state, repos) if opts.json else {}
    graph, names = work_graph.whole(state, project, repos, of, world, names=not opts.json)
    if opts.waits:
        groups = [{"cause": cause, "hours": round(time_ / 3600, 1), "units": [unit.id for unit in its]} for cause, time_, its in work_graph.causes(graph)]
        most = 100_000 if opts.all else work_graph.LINES
        return {"ok": True, "still": groups}, work_graph.still(graph, me, most)
    if opts.json:
        return {"ok": True, "work": work_graph.work(graph), "live": work_graph.live(state, graph)}, []
    sent = project_views.told(state, world, graph.repos, now)
    most = 100_000 if opts.all else work_graph.LINES - bool(sent)
    return {"ok": True}, [*work_graph.lines(graph, names, most), *[sent] * bool(sent)]


def _ticket(opts: argparse.Namespace, state: Path, world: desk.World, me: Address, project: str, repos: Collection[str], key: str) -> Said:
    went = wish_to_live.of(state, world, [key])[key]
    try:
        found, rows = _piece(opts, state, world, me, project, repos, key)
    except desk.No:
        if went["unsure"] == wish_to_live.NONE and not went["parts"] and not went["gaps"]:
            raise
        found, rows = {"ok": True}, [f"No open piece of {key}."]
    return {**found, "wish_to_live": went}, [*rows, *wish_to_live.lines(went)]


def _projects(world: desk.World, want: str) -> list[tuple[bool, str]]:
    words = want.split()
    ranks: dict[str, tuple[bool, bool, bool]] = {}

    def consider(who: Address, text: str, handed: bool, closed: bool = False) -> None:
        project = world.projects.get(who)
        lower = text.casefold()
        if not project or not all(word in lower for word in words):
            return
        short = task_names.plain(text) if handed else desk.unit_of(text)
        rank = (closed, want not in (lower, short.casefold()), handed)
        ranks[project] = min(rank, ranks.get(project, rank))

    for who, (title, _) in world.titles.items():
        if who not in world.moves and who not in world.done:
            consider(who, title, False)
    for line in world.lines:
        if not line.note:
            consider(threads.follow(world.moves, line.sender), line.unit, True, bool(world.dealt(line)))
    for ask in world.asks:
        if ask.kind == desk.WORD and world.open(ask):
            consider(threads.follow(world.moves, ask.sender), ask.unit, True)
    return [(closed or partial, project) for (closed, partial, _), project in sorted((rank, p) for p, rank in ranks.items())[:_OTHERS]]


def _piece(opts: argparse.Namespace, state: Path, world: desk.World, me: Address, project: str, repos: Collection[str], name: str) -> Said:
    want = name.casefold()
    places = [(False, project, repos)] if project or repos else []
    if not project:
        places.extend((partial, other, ()) for partial, other in _projects(world, want))
    over: list[str] = []
    best = None
    for partial, where, those in places:
        if partial and best:
            break
        graph, names = work_graph.whole(state, where, those, None, world, names=not opts.json)
        its = work_graph.find(graph, name)
        if not its:
            over = over or work_graph.was(graph, name)
            continue
        if those or work_graph.exact(its[0], want):
            best = graph, names, its
            break
        best = best or (graph, names, its)
    if best:
        graph, names, its = best
        if len(its) == 1:
            found = {"ok": True, **work_graph.one(graph, its[0])} if opts.json else {"ok": True}
            return found, work_graph.piece(graph, its[0], names, me)
        rows = [f"  {unit.name} · {', '.join(filter(None, (unit.ticket, unit.state)))} · {unit.who.machine}, {unit.who.state}" for unit in its[:_SHOWN]]
        more = [f"  … and {len(its) - _SHOWN} more"] * (len(its) > _SHOWN)
        return {"ok": True, "units": [unit.id for unit in its]}, [f"{len(its)} open pieces of {graph.project} fit. Name one of them:", *rows, *more]
    if over:
        return {"ok": True}, [f'No open piece is called "{name}".', *over[:_SHOWN]]
    raise desk.No(
        "desk_no_piece",
        f'No open piece and no project is called "{name}". `harness desk graph` has all pieces of the project of this folder, and `harness desk graph PROJECT` those of another one.',
    )


def add(sub: Any) -> Mapping[str, Callable[..., Said]]:
    graph = sub.add_parser(
        "graph",
        allow_abbrev=False,
        help="who does what, what waits for what, and what comes next",
        epilog=_ABOUT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    graph.add_argument(
        "what",
        nargs="*",
        metavar="PROJECT | PIECE",
        help="a project by its name in T3 (by default that of this folder), or one piece by its name, ticket or thread",
    )
    graph.add_argument("--waits", action="store_true", help="only what stands still, by cause, with who can do something about it now")
    graph.add_argument("--all", action="store_true", help="every piece, however many lines that is")
    graph.add_argument("--send", action="store_true", help="send what is new to the page that people see. It happens by itself once a minute")
    graph.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return {"graph": _graph}
