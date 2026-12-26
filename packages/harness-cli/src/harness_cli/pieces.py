"""`harness work add`: what was found goes into the list of the ticket where it belongs."""

import argparse
import json
import shlex
import sqlite3
import sys
from collections.abc import Callable, Sequence
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any

from harness_core import colophon_tickets, leak, paths, pieces, threads, work
from harness_core.errors import HarnessError, render

type Said = tuple[pieces.Row, list[str]]

# Also an answer of Colophon in a form that nobody here knows.
FAILS = (HarnessError, OSError, UnicodeError, LookupError, TypeError, AttributeError)


def arguments(sub: Any, common: argparse.ArgumentParser) -> None:
    add = sub.add_parser("add", parents=[common], help="Put what was found into the ticket where it belongs. It shows up to eight and you choose.")  # fmt: skip
    what = add.add_mutually_exclusive_group(required=True)
    what.add_argument("file", nargs="?", type=Path, help="a report: `### HIGH: what is wrong` with all about it below, or `- LOW: what is wrong` in a list")  # fmt: skip
    what.add_argument("--text", default="", help="one finding")
    what.add_argument("--from", dest="tickets", nargs="+", default=[], metavar="EX-91", help="tickets that become lines and are closed")  # fmt: skip
    add.add_argument("--to", nargs="+", action="extend", default=[], metavar="[N=]EX-12", help="the ticket, for one finding or for all")  # fmt: skip


def run(opts: argparse.Namespace, ws: Path, project: str, rules: leak.Ruleset | None, as_json: bool) -> int:  # fmt: skip
    try:
        found, out = _add(opts, ws, project, rules)
    except FAILS as exc:
        found = failed(exc, rules)
        out = [found["message"], "Nothing is written."]
    if "failed" in found or found.get("code", "").startswith("colophon_"):
        out += ["Nothing goes in twice, so once that is settled the same command goes on from here:", f"  {shlex.join(['harness', *sys.argv[1:]])}"]  # fmt: skip
    print(json.dumps(found) if as_json else "\n".join(out))
    return 0 if found["ok"] else 1


def failed(exc: BaseException, rules: leak.Ruleset | None) -> pieces.Row:
    code = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    if isinstance(exc, pieces.No):
        why = exc.said
    elif isinstance(exc, colophon_tickets.TicketCallError) and exc.uncut:
        why = colophon_tickets.ticket_reason(exc.uncut, rules) if rules else colophon_tickets.WITHHELD  # fmt: skip
    elif isinstance(exc, (HarnessError, OSError, UnicodeError)):
        why = f"It didn't work: {render(exc)}"
    else:
        why = f"Colophon has answered in a form that can't be read here ({code})."
    return {"ok": False, "code": code, "message": why}


def ticket_key(given: str) -> str:
    if not colophon_tickets.ISSUE_KEY_RE.fullmatch(key := given.strip().upper()):
        raise pieces.No("piece_which", f"{threads.one_line(given, 40)} is no number of a ticket, such as EX-12.")  # fmt: skip
    return key


def project_for(ws: Path, given: str, keys: Sequence[str]) -> str:
    """As it is given, as the tickets say, as this folder says, or by its name. Each is only asked if the ones before don't know."""
    find = colophon_tickets.discover_project
    found = (
        find(ws, explicit=given or (keys[0].rpartition("-")[0] if keys else ""))[0]
        or find(ws, saved=_saved(ws))[0]
        or find(ws, projects=colophon_tickets.list_projects())[0]
    )
    if not colophon_tickets.PROJECT_KEY_RE.fullmatch(found):
        raise pieces.No("piece_no_project", "Name the project: --project EX")
    return found


def _saved(ws: Path) -> str:
    """What `harness work config --project` has saved for this folder. A store that can't be read has nothing."""
    with suppress(sqlite3.Error), work.open_db(paths.resolve(), ws, write=False) as db:
        if db and (row := db.execute("SELECT value FROM meta WHERE key = 'project_key'").fetchone()):  # fmt: skip
            return str(row[0])
    return ""


def _targets(given: Sequence[str], count: int) -> dict[int, str]:
    """The ticket for each finding, by its place."""
    found: dict[int, str] = {}
    for one in given:
        number, _, key = one.rpartition("=")
        if number and not (number.isdecimal() and 0 < int(number) <= count):
            raise pieces.No("piece_which", f"{threads.one_line(one, 40)}: write --to EX-12, or --to 1=EX-12 2=EX-40 with the numbers shown.")  # fmt: skip
        for n in [int(number) - 1] if number else range(count):
            if found.setdefault(n, ticket_key(key)) != ticket_key(key):
                raise pieces.No("piece_which", f"Finding {n + 1} has two tickets: {found[n]} and {ticket_key(key)}. Name one.")  # fmt: skip
    return found


def _asked(query: str) -> list[pieces.Row]:
    return colophon_tickets.call(["issue", "list", query, "--all", "--limit", "200", "--json"])  # fmt: skip


def fit(rows: Sequence[pieces.Row], targets: Sequence[str]) -> None:
    """Refuse what can't become a line, and what can't take one, before anything is written."""
    from_ = [row["key"] for row in rows]
    keys = [*dict.fromkeys([*from_, *targets])]
    there = {row["key"]: row for row in _asked(f"key in ({', '.join(keys)})")}
    # harness: allow-loop-io one question for each project, and mostly it is one
    above = {name: pieces.subjects(name) for name in {row["project"] for row in there.values()}}  # fmt: skip
    wrong = {key: ["it isn't there"] for key in keys if key not in there}
    wrong |= {key: ["it is a subject"] for key, row in there.items() if row["type"] in above[row["project"]]}  # fmt: skip
    wrong |= {key: ["it is closed"] for key, row in there.items() if row["status_category"] == "done"}  # fmt: skip
    wrong |= {key: ["it is named with --to as well"] for key in {*from_} & {*targets}}
    below = {row["parent"] for row in _asked(f"parent in ({', '.join(from_)})")} if rows else set[str]()  # fmt: skip
    for row in rows:
        # harness: allow-loop-io one read for a ticket with a list
        if row["key"] not in wrong and (has := [*pieces.more(row), *(["tickets below it"] if row["key"] in below else [])]):  # fmt: skip
            wrong[row["key"]] = ["it holds more than its text: " + ", ".join(has)]
    if wrong:
        raise pieces.No("piece_unfit", "; ".join(f"{key}: {why}" for key, [why] in wrong.items()) + ".")  # fmt: skip


def _add(opts: argparse.Namespace, ws: Path, given: str, rules: leak.Ruleset | None) -> Said:  # fmt: skip
    tickets = [*dict.fromkeys(map(ticket_key, opts.tickets))]
    screen = rules or leak.Ruleset.local()

    def shown(one: str) -> str:
        hits = leak.scan_text(screen, one, path="file").hits
        return "(withheld, because it holds what may not go out)" if hits else one

    texts, around, wrong = pieces.findings(opts.file.read_text(encoding="utf-8-sig")) if opts.file else ([" ".join(opts.text.split())], [], [])  # fmt: skip
    around = [*map(shown, around)]
    left = [f"Left out: {threads.one_line(one, 90)}" for one in around]
    if wrong:
        raise pieces.No("piece_unclear", "\n".join([*(f'Line {at}: "{threads.one_line(shown(one), 60)}" {why}.' for at, one, why in wrong), pieces.FORM]))  # fmt: skip
    # harness: allow-loop-io one read for each ticket that somebody has named
    rows = [colophon_tickets.call(["issue", "view", key, "--json"]) for key in tickets]
    texts = [*map(pieces.told, rows)] or texts
    if not any(texts):
        raise pieces.No("piece_nothing", "\n".join(["There is no finding in it.", *left, *([pieces.FORM] if opts.file else [])]))  # fmt: skip
    colophon_tickets.ensure_no_leaks([(f"finding-{n}", text) for n, text in enumerate(texts, 1)], rules)  # fmt: skip
    to = _targets(opts.to, len(texts))
    project = project_for(ws, given, [*tickets, *to.values()])
    # After a break some are closed already. The others keep their number.
    gone = {n for n, row in enumerate(rows) if row["status_category"] == "done"}
    if not to:
        if rows:
            fit(rows, [])
        found, out = offered(texts, project, tickets)
        return {**found, "left_out": around}, [*out, *left, "Nothing is filed yet. Say where, in the same command: --to 1=EX-12 2=EX-40, or --to EX-12 for all. If none fits, look through all of them, and only then open a new one: " + f"colophon issue list 'project = {project} AND statusCategory != done' --all"]  # fmt: skip
    left += [f"In no ticket yet: {n}. {threads.one_line(text, 100)}" for n, text in enumerate(texts, 1) if n - 1 not in to]  # fmt: skip
    left += [f"Closed already, so nothing is done with it: {tickets[n]}" for n in gone]
    to = {n: key for n, key in to.items() if n not in gone}
    if to:
        fit([rows[n] for n in to if rows], [*to.values()])
    steps: list[tuple[str, Callable[[], list[str]]]] = []
    for key in dict.fromkeys(to.values()):
        mine = [n for n, one in to.items() if one == key]
        lines = [pieces.line(key, texts[n], rows[n] if rows else None) for n in mine]
        what = ", ".join(tickets[n] if rows else f"finding {n + 1}" for n in mine)
        steps.append((f"{key} has {what}", partial(_put, key, lines, bool(rows))))
        steps += [(f"{tickets[n]} is closed", partial(pieces.fold, rows[n], key)) for n in mine if rows]  # fmt: skip
    done, out = list[str](), list[str]()
    found: pieces.Row = {"ok": True, "to": {n + 1: key for n, key in to.items()}}
    for name, step in steps:
        try:
            out += [f"{name}.", *step()]
            done.append(name)
        except FAILS as exc:
            missing = [one for one, _ in steps[len(done) + 1 :]]
            found |= {**failed(exc, rules), "failed": name, "missing": missing}
            out += [f"This failed, or nobody knows: {name}. {found['message']}", *(f"Not begun: {one}." for one in missing)]  # fmt: skip
            break
    return {**found, "done": done, "closed_already": [tickets[n] for n in gone], "left_out": around}, [*out, *left]  # fmt: skip


def _put(key: str, lines: Sequence[pieces.Row], anew: bool) -> list[str]:
    return [f"  It was there already ({item['state']}): {threads.one_line(item['title'])}" for item in pieces.put(key, lines, anew)]  # fmt: skip


def offered(texts: Sequence[str], project: str, tickets: Sequence[str]) -> Said:
    suggest = pieces.index([piece for piece in pieces.opened(project) if piece.key not in tickets])  # fmt: skip
    out: list[str] = []
    said: list[list[str]] = []
    for n, text in enumerate(texts, 1):
        likely = suggest(text)
        said.append([piece.key for piece, _ in likely])
        out += [f"{n}. {threads.one_line(text, 160)}", *([] if likely else ["     No open ticket has a word of it."])]  # fmt: skip
        for piece, why in likely:
            under = f"  [{threads.one_line(piece.subject, 40)}]" if piece.subject else ""  # fmt: skip
            out.append(f"     {piece.key}  {threads.one_line(piece.title, 90)}{under}  ({', '.join(why)})")  # fmt: skip
    return {"ok": True, "suggested": said}, out
