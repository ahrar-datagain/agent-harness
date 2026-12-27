"""`harness desk graph`: which pieces of a project are open, who works on each, what it waits for and what comes next, in one screen."""

import argparse
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

from harness_core import colophon_tickets, desk, threads, work_graph
from harness_core.errors import HarnessError
from harness_core.threads import Address

type Said = tuple[dict[str, Any], list[str]]

ANYBODY: Final = ("graph",)
_ABOUT: Final = """\
  harness desk graph                 the project of this folder: open pieces, who is at them, what comes next, what went live today
  harness desk graph PROJECT --all   another project by its name in T3, and every piece
  harness desk graph --json          the same as `work` and `live`, in the form in which Colophon takes it

It is worked out each time, and nobody keeps it. What is wrong in it is wrong in one of its sources: docs/graph.md."""


def _tickets(projects: set[str]) -> tuple[dict[str, str], set[str]]:
    """What the tickets are called, and which are done. Without an answer their keys have to do."""
    found, done = dict[str, str](), set[str]()
    # harness: allow-loop-io one question for each project with tickets, of which one graph has one or two
    for project in sorted(filter(colophon_tickets.PROJECT_KEY_RE.fullmatch, projects)):
        try:
            rows = colophon_tickets.call(["issue", "list", f"project = {project}", "--all", "--json"], timeout=8)  # fmt: skip
            found |= {str(row["key"]): threads.one_line(row["summary"], 80) for row in rows}  # fmt: skip
            done |= {str(row["key"]) for row in rows if row["status_category"] == "done"}  # fmt: skip
        except HarnessError, LookupError, TypeError, OSError:
            continue
    return found, done


def _graph(opts: argparse.Namespace, state: Path, _: Address, now: float) -> Said:
    project = threads.one_line(opts.project or "", 80)
    repos = set[str]() if project else desk.works_in(Path.cwd())
    if not project and not repos:
        raise desk.No("desk_no_project", "This folder has no known project. Name one with `harness desk graph PROJECT`.")  # fmt: skip
    graph = work_graph.look(state, project, repos)
    names, done = _tickets({unit.ticket.rpartition("-")[0] for unit in graph.units if unit.ticket})  # fmt: skip
    work_graph.held_back(graph, work_graph.needs(state), done)
    if opts.json:
        return {"ok": True, "work": work_graph.work(graph), "live": work_graph.live(state, graph)}, []  # fmt: skip
    most = 100_000 if opts.all else work_graph.LINES
    return {"ok": True}, work_graph.lines(graph, names, most)


def add(sub: Any) -> Mapping[str, Callable[..., Said]]:
    graph = sub.add_parser("graph", allow_abbrev=False, help="who does what, what waits for what, and what comes next", epilog=_ABOUT, formatter_class=argparse.RawDescriptionHelpFormatter)  # fmt: skip
    graph.add_argument("project", nargs="?", metavar="PROJECT", help="its name in T3, by default the project of this folder")  # fmt: skip
    graph.add_argument("--all", action="store_true", help="every piece, however many lines that is")  # fmt: skip
    graph.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return {"graph": _graph}
