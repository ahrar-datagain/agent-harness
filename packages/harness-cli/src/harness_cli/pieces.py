"""`harness work add`: what was found goes into the list of the ticket where it belongs."""

import argparse
import json
import re
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

from harness_core import colophon_tickets, leak, pieces, threads
from harness_core.errors import HarnessError, render

_CHOICE: Final = re.compile(r"(?:(\d+)=)?([A-Z][A-Z0-9]+-[1-9]\d*)")


def arguments(sub: Any, common: argparse.ArgumentParser) -> None:
    add = sub.add_parser("add", parents=[common], help="Put what was found into the ticket where it belongs. It shows up to eight and you choose.")  # fmt: skip
    what = add.add_mutually_exclusive_group(required=True)
    what.add_argument("file", nargs="?", type=Path, help="one entry of a list for each finding, or one paragraph")  # fmt: skip
    what.add_argument("--text", default="", help="one finding")
    what.add_argument("--from", dest="tickets", nargs="+", default=[], metavar="EX-91", help="tickets that become lines and are closed")  # fmt: skip
    add.add_argument("--to", nargs="+", action="extend", default=[], metavar="[N=]EX-12", help="the ticket, for one finding or for all")  # fmt: skip


def run(opts: argparse.Namespace, ws: Path, project: str, rules: leak.Ruleset | None, as_json: bool) -> int:  # fmt: skip
    try:
        found, out = _add(opts, ws, project, rules)
    except (HarnessError, OSError, UnicodeError) as exc:
        code = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        why = exc.said if isinstance(exc, pieces.No) else getattr(exc, "reason", "") or f"It didn't work: {render(exc)}"  # fmt: skip
        found, out = {"ok": False, "code": code, "message": why}, [why]
        if code.startswith("colophon_"):
            out += ["Once that is settled, run it again. Nothing goes in twice:", f"  {shlex.join(['harness', *sys.argv[1:]])}"]  # fmt: skip
    print(json.dumps(found) if as_json else "\n".join(out))
    return 0 if found.get("ok", True) else 1


def _add(opts: argparse.Namespace, ws: Path, given: str, rules: leak.Ruleset | None) -> tuple[pieces.Row, list[str]]:  # fmt: skip
    tickets = [*dict.fromkeys(map(str.upper, opts.tickets))]
    texts, around = pieces.findings(opts.file.read_text(encoding="utf-8")) if opts.file else ([opts.text], [])  # fmt: skip
    # harness: allow-loop-io one read for each ticket that somebody has named
    rows = [colophon_tickets.call(["issue", "view", key, "--json"]) for key in tickets]
    if rows:
        texts = [" ".join(f"{row['summary']}. {row.get('description') or ''}".split()) for row in rows]  # fmt: skip
    if not any(texts):
        raise pieces.No("piece_nothing", "There is no finding in it.")
    to = _places(opts.to, len(texts))
    project = given or [*tickets, *to.values(), "-"][0].rpartition("-")[0] or colophon_tickets.discover_project(ws, projects=colophon_tickets.list_projects())[0]  # fmt: skip
    if not project:
        raise pieces.No("piece_no_project", "Name the project: --project EX")
    above = pieces.subjects(project) if rows else set[str]()
    for n, row in enumerate(rows):
        if row["work"]["todo_count"] or row["type"] in above or to.get(n) == tickets[n]:
            raise pieces.No("piece_no_line", f"{tickets[n]} can't become a line: it has a list or tickets of its own, or it is the one you name with --to.")  # fmt: skip
    if not to:
        return _offered(texts, around, project, tickets)
    colophon_tickets.ensure_no_leaks(
        [(f"finding-{n + 1}", texts[n]) for n in to], rules
    )
    out: list[str] = []
    for key in dict.fromkeys(to.values()):
        mine = [n for n, one in to.items() if one == key]
        lines = [pieces.line(key, texts[n], tickets[n] if rows else "") for n in mine]
        # harness: allow-loop-io one write for each ticket, however many lines it gets
        new, known = pieces.put(key, lines)
        out.append(f"{key}: {len(new)} new")
        out += [f"  there already ({item['state']}): {threads.one_line(item['title'])}" for item in known]  # fmt: skip
        for n in mine if rows else ():
            if rows[n]["status_category"] != "done":
                pieces.fold(rows[n], key)
                out.append(f"  {tickets[n]} is closed")
    out += [f"In no ticket yet: {n + 1}. {threads.one_line(text, 100)}" for n, text in enumerate(texts) if n not in to]  # fmt: skip
    out += [f"Left out: {threads.one_line(one, 90)}" for one in around]
    return {"ok": True, "to": {n + 1: key for n, key in to.items()}, "left_out": around}, out  # fmt: skip


def _places(given: Sequence[str], count: int) -> dict[int, str]:
    found: dict[int, str] = {}
    for one in given:
        choice = _CHOICE.fullmatch(one.upper())
        if not choice or (choice[1] and not 0 < int(choice[1]) <= count):
            raise pieces.No("piece_which", f"{threads.one_line(one, 40)}: write --to EX-12, or --to 1=EX-12 2=EX-40 with the numbers shown.")  # fmt: skip
        found |= dict.fromkeys([int(choice[1]) - 1] if choice[1] else range(count), choice[2])  # fmt: skip
    return found


def _offered(texts: Sequence[str], around: Sequence[str], project: str, tickets: Sequence[str]) -> tuple[pieces.Row, list[str]]:  # fmt: skip
    open_ = [piece for piece in pieces.opened(project) if piece.key not in tickets]
    out: list[str] = []
    said: list[list[str]] = []
    for n, text in enumerate(texts, 1):
        likely = pieces.suggest(text, open_)
        said.append([piece.key for piece, _ in likely])
        out.append(f"{n}. {threads.one_line(text, 160)}")
        for piece, why in likely:
            under = f"  [{threads.one_line(piece.subject, 40)}]" if piece.subject else ""  # fmt: skip
            out.append(f"     {piece.key}  {threads.one_line(piece.title, 90)}{under}  ({', '.join(why)})")  # fmt: skip
    out += [f"Left out: {threads.one_line(one, 90)}" for one in around]  # fmt: skip
    out.append("Nothing is filed yet. Say where, in the same command: --to 1=EX-12 2=EX-40, or --to EX-12 for all. If none fits, look through all of them, and only then open a new one: " + f"colophon issue list 'project = {project} AND statusCategory != done' --all")  # fmt: skip
    return {"suggested": said, "left_out": around}, out
