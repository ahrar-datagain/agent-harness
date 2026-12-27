"""`harness desk graph`: which pieces of a project are open, who works on each, what it waits for and what comes next, in one screen."""

import argparse
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

from harness_core import desk, paths, project_views, threads, work_graph
from harness_core.threads import Address

type Said = tuple[dict[str, Any], list[str]]

ANYBODY: Final = ("graph",)
_ABOUT: Final = """\
  harness desk graph                 the project of this folder: open pieces, who is at them, what comes next, what went live today
  harness desk graph PROJECT --all   another project by its name in T3, and every piece
  harness desk graph --json          the same as `work` and `live`, in the form in which Colophon takes it

It is worked out each time, and nobody keeps it. What is wrong in it is wrong in one of its sources: docs/graph.md."""


def _graph(opts: argparse.Namespace, state: Path, me: Address, now: float) -> Said:
    if opts.send:
        return {"ok": True}, project_views.send(paths.resolve())
    project = threads.one_line(opts.project or "", 80)
    repos = set[str]() if project else desk.works_in(Path.cwd())
    if not project and not repos:
        raise desk.No("desk_no_project", "This folder has no known project. Name one with `harness desk graph PROJECT`.")  # fmt: skip
    of = project_views.parts(state, repos) if opts.json else {}
    graph, names = work_graph.whole(state, project, repos, of, names=not opts.json)
    if opts.json:
        return {"ok": True, "work": work_graph.work(graph), "live": work_graph.live(state, graph)}, []  # fmt: skip
    leads = bool(graph.lead and graph.lead.address[0] == me[0])
    sent = project_views.told(state, graph.repos, now, leads)
    most = 100_000 if opts.all else work_graph.LINES - bool(sent)
    return {"ok": True}, [*work_graph.lines(graph, names, most), *[sent] * bool(sent)]


def add(sub: Any) -> Mapping[str, Callable[..., Said]]:
    graph = sub.add_parser("graph", allow_abbrev=False, help="who does what, what waits for what, and what comes next", epilog=_ABOUT, formatter_class=argparse.RawDescriptionHelpFormatter)  # fmt: skip
    graph.add_argument("project", nargs="?", metavar="PROJECT", help="its name in T3, by default the project of this folder")  # fmt: skip
    graph.add_argument("--all", action="store_true", help="every piece, however many lines that is")  # fmt: skip
    graph.add_argument("--send", action="store_true", help="send what is new to the page that people see. It happens by itself once a minute")  # fmt: skip
    graph.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return {"graph": _graph}
