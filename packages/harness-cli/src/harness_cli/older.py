"""List older faults and their groups, take in a reading and name the ticket of a group."""

import argparse
import json
import os
import time
import traceback
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import datetime
from importlib import import_module
from pathlib import Path

from harness_core import (
    desk,
    neighbours,
    neighbours_list,
    older,
    older_read,
    older_take,
    paths,
    threads,
    words,
)
from harness_core.neighbours import Row
from harness_core.older import CLOSED, LIES, MENDED, NOT, OPEN, Fault
from harness_core.older_groups import DONE, Book
from harness_core.threads import Address

from . import pieces

type Answer = tuple[Row, list[str]]
_GIVEN = ("give", "mender", "back", "no", "mended")


def _name(world: desk.World, who: Address | None) -> str:
    if not who:
        return "waiting"
    address = threads.follow(world.moves, who)
    title = world.titles.get(address, ("", 0))[0]
    return threads.one_line(title, 70) or address[1]


def _list(book: Book, full: bool) -> Answer:
    state, world, now = book.state, book.world, book.now
    facts, groups = book.faults, book.groups
    zone = words.zone()

    def when(at: float) -> str:
        return f"{datetime.fromtimestamp(at, zone):%d %b %H:%M}" if at else "no day yet"

    bad: Row = {}
    for part in ({**world.older, world.here: older.local(state)}).values():
        bad.update(part.get("bad", {}))
    stands: dict[str, str] = {}
    try:
        board = import_module("harness_core.older_board")
        notes: dict[str, str] = board.said(state, world)
        stands = board.tickets(state, world)
    except (ImportError, *neighbours.broken()) as exc:
        notes = {"board": f"Could not read the board list ({type(exc).__name__})."}
    opened = [f for f in facts.values() if f.state in (OPEN, MENDED)]
    critical = sum(f.weight == "CRITICAL" for f in opened)
    overdue = sum(f.state == OPEN and 0 < f.due < now for f in opened)
    oldest = max(0, now - min((f.at for f in opened), default=now))
    lies = sum(f.state == LIES for f in facts.values())
    missing = [
        f.id
        for f in opened
        if not (f.ticket or f.group in groups and groups[f.group].ticket)
        and f.group not in stands
    ]
    totals = dict(
        open=len(opened),
        critical=critical,
        oldest_s=oldest,
        overdue=overdue,
        at_places=lies,
        without_ticket=missing,
    )
    out = [
        f"{len(opened)} open, {critical} critical, oldest {neighbours.since(oldest)}, {overdue} past their day."
    ]
    if groups and notes.get(""):
        out.append(notes[""])
    members = defaultdict[str, list[Fault]](list)
    judged = defaultdict[str, Counter[str]](Counter)
    for f in facts.values():
        members[f.group].append(f)
        if f.state in (NOT, CLOSED, MENDED):
            judged[f.model or "unknown"][f.state] += 1
    for group in sorted(groups.values(), key=lambda g: (g.over > 0, g.at, g.id)):
        if group.over and not full:
            continue
        rows = members[group.id]
        done = sum(f.state in DONE for f in rows)
        if any(f.state == MENDED for f in rows) and not any(
            f.state == OPEN for f in rows
        ):
            status = "Waiting for publication"
        else:
            since = neighbours.since(now - (group.since or group.at))
            status = f"{_name(world, group.who)} for {since}"
        out.append(
            f"{group.id}  {group.name}. {done} of {len(rows)} done. {status}. {when(group.due)}. {group.ticket or stands.get(group.id, 'No ticket yet')}."
        )
        if group.why:
            out.append(group.why)
        if full and group.cause:
            out.append(group.cause)
    by = defaultdict[str, list[Fault]](list)
    for f in facts.values():
        if f.state in (OPEN, MENDED):
            group = groups.get(f.group)
            if f.who:
                label = _name(world, f.who)
            elif f.state == MENDED:
                label = "Waiting for publication"
            else:
                lead = older.owner(state, world, group, f)
                label = "Waiting for a mender. Lead " + (
                    _name(world, lead) if lead else "unknown"
                )
        elif full:
            label = "At their places" if f.state == LIES else "Closed"
        else:
            continue
        by[label].append(f)
    for label, items in sorted(by.items()):
        out.append(label)
        for f in sorted(items, key=lambda f: (f.weight != "CRITICAL", f.at, f.id)):
            place = f"{f.path}:{f.line} {f.place}".strip()
            out.append(
                f"  {f.id} {f.weight}  {place}  {f.what}. {when(f.due)}. Group {f.group or 'none'}."
            )
            if f.state == MENDED:
                out.append(f"  Mended in {f.commit}. Waiting for publication.")
            elif f.state == OPEN and not f.who:
                out.append(f"  Waiting {neighbours.since(now - (f.since or f.at))}.")
            if f.similar:
                out.append(f"  Looks like {f.similar}.")
            if (g := groups.get(f.group)) and g.rest and (near := older.near(world, f)):
                out.append(
                    "  Other groups in this file: "
                    + ", ".join(f"{x.id} {x.name}" for x in near)
                )
            if f.gone:
                out.append("  Its place is gone. Is the fault gone too?")
            if full:
                out.append(
                    f"  {f.state}. {f.day}. {f.source or f.reader[1]} {f.why}".rstrip()
                )
    out.extend(
        [
            f"{lies} at their places.",
            f"Without a ticket line: {', '.join(missing) or 'none'}.",
        ]
    )
    for model, counts in sorted(judged.items()):
        out.append(
            f"{model} found no fault in {counts[NOT]} of {counts.total()} judged."
        )
    for key, row in bad.items():
        reader = row.get("reader", ())
        who = reader[1] if len(reader) == 2 else key
        out.append(
            f"Not understood in {who} {row.get('source', '')}. {row.get('why', 'Incomplete report.')}"
        )
    out.extend(f"{key}  {note}" for key, note in notes.items() if key)
    if world.trouble:
        out.append(world.trouble)
    problems = list(
        dict.fromkeys(
            problem
            for part in world.older.values()
            for problem in part.get("trouble", ())
            # A record that is left out is named below.
            if not problem.startswith((neighbours_list.UNKNOWN, older.LEFT))
        )
    )
    out.extend(problems)
    half = older.left_out(state, world)
    out.extend(f"Left out: {one}." for one in half)
    return {
        **totals,
        "groups": [
            g._asdict() | {"ticket": g.ticket or stands.get(g.id, "")}
            for g in groups.values()
        ],
        "faults": [f._asdict() for f in facts.values()],
        "unknown": list(bad.values()),
        "board": notes,
        "judged": judged,
        "trouble": world.trouble,
        "problems": problems,
        "left_out": half,
    }, out


def _group(book: Book, args: argparse.Namespace) -> Answer:
    ids = list(dict.fromkeys(args.ids))
    labels = {"name": args.name, "under": args.under, "cause": args.cause}
    fields = {k: desk.clean(v, k, 1200) for k, v in labels.items() if v}
    if "under" in fields:
        fields["under"] = pieces.ticket_key(fields["under"])
    if args.to or args.new:
        if fields or args.explains:
            raise desk.No(
                "older_choose",
                "Move the faults or describe one group in a separate call.",
            )
        if any(i not in book.faults or book.faults[i].state == LIES for i in ids):
            raise desk.No("older_missing", "Name faults that have a group.")
        if args.to:
            key = args.to
            if key not in book.groups:
                raise desk.No("older_missing_group", "There is no such group.")
            book.move(ids, key)
        else:
            name = desk.clean(args.new, "the group name")
            key = book.manual(ids, older_read.Heading(name, "", "", ""))
            book.groups[key] = book.groups[key]._replace(name=name)
    else:
        if len(ids) != 1 or not fields or args.explains and not args.cause:
            raise desk.No(
                "older_group",
                "Describe one group. Give its cause with the faults it explains.",
            )
        key = ids[0]
        book.explain(key, args.explains or [], **fields)
    book.settle()
    moved = {
        i: f.group for i, f in book.faults.items() if f.group != book.before[i].group
    }
    book.save()
    return {"group": key, "moved": moved}, [
        f"{key}  {book.groups[key].name}",
        *(f"{i} now belongs to {g}." for i, g in moved.items()),
    ]


def _ticket(book: Book, id_: str, key: str) -> Answer:
    one = book.faults.get(id_)
    group = book.groups.get(one.group if one else id_)
    if not group:
        raise desk.No("older_no_group", "Name a group or one of its faults.")
    if key:
        key = pieces.ticket_key(key)
        pieces.fit([], [key])
        board = import_module("harness_core.older_board")
        first = board.holder(book.state, book.world, key, book.now)
        if first not in ("", group.id):
            raise desk.No(
                "older_ticket_taken",
                f"{key} is the ticket of the group {first} already, and it has room for one group. Name another one, or put the faults together: `harness older group ID ID --to {first}`.",
            )
        board.leaves(book.state, group, key, book.now)
        older.say_group(book.state, group.id, book.now, ticket=key)
        return {"group": group.id, "ticket": key}, [
            f"Group {group.id} uses {key}. The board will bring its lines up to date."
        ]
    root = older.folder(book.state, group.repo)
    if not root:
        raise desk.No(
            "older_no_repository", "Ask for tickets on a machine with this repository."
        )
    project = pieces.project_for(root, "", [])
    text = f"{one.what} {one.day}" if one else f"{group.name} {group.cause}"
    return pieces.offered([text], project, [])


def _answer(args: argparse.Namespace) -> Answer:
    state = paths.resolve().state
    now = time.time()
    world = desk.world(state, threads.machine())
    if args.verb == "add":
        if not world.here:
            raise desk.No(
                "older_no_machine",
                "This machine needs its address in T3 to take a reading.",
            )
        mine = world.here, os.environ.get("T3CODE_THREAD_ID") or "shell"
        text = args.file.read_text(encoding="utf-8-sig")
        msg = older_read.Said(mine, now, "", text, str(Path.cwd()), args.file.name)

        def reserve(book: Book, key: str, who: str, until: str) -> None:
            import_module("harness_cli.older_given").reserve(book, key, who, until)

        keys, bad = older_take.run(state, world, now, msg, reserve)
        out = [f"{len(keys)} faults in the reading. " + ", ".join(keys)]
        out.extend("Not understood. " + row["why"] for row in bad)
        return {"ok": not bad, "ids": keys, "unknown": bad}, out
    if args.days is not None:
        if args.days < 1:
            raise desk.No("older_days", "Give a positive number of days.")
        rows = older.days(state, world, now, args.days)[desk.NOBODY]
        zone = words.zone()
        out = ["Day ending at 21:00    Before    New    Mended    No fault    Open"]
        for day in rows:
            out.append(
                f"{datetime.fromtimestamp(day.at, zone):%d %b %Y} {day.yesterday:16} {day.new:6} {day.mended:9} {day.none:11} {day.open:7}"
            )
        return {"days": [day._asdict() for day in rows]}, out
    book = Book(state, world, now)
    if args.verb == "group":
        return _group(book, args)
    if args.verb == "ticket":
        return _ticket(book, args.id, args.key)
    return _list(book, args.all)


def run(argv: Sequence[str]) -> int:
    if len(argv) > 1 and argv[0] == "--json" and argv[1] in _GIVEN:
        argv = [argv[1], "--json", *argv[2:]]
    if argv and argv[0] in _GIVEN:
        return int(import_module("harness_cli.older_given").run(argv))
    parser = argparse.ArgumentParser(
        prog="harness older",
        description="Older faults by group, who has each one and by when.",
        allow_abbrev=False,
    )
    show = parser.add_mutually_exclusive_group()
    show.add_argument(
        "--all",
        action="store_true",
        help="Include closed lines and the faults left at their places.",
    )
    show.add_argument(
        "--days",
        type=int,
        metavar="N",
        help="Counts for the last N days ending at 21:00.",
    )
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="verb")
    for verb in _GIVEN:
        sub.add_parser(verb, help=f"See harness older {verb} --help.")
    add = sub.add_parser("add", help="Read one group or a list of findings.")
    add.add_argument("file", type=Path)
    ticket = sub.add_parser(
        "ticket", help="Suggest tickets or name the ticket of a group."
    )
    ticket.add_argument("id", metavar="ID")
    ticket.add_argument("key", nargs="?", default="", metavar="KEY")
    group = sub.add_parser("group", help="Move faults or describe a group.")
    group.add_argument("ids", nargs="+", metavar="ID")
    action = group.add_mutually_exclusive_group()
    action.add_argument("--new", metavar="NAME")
    action.add_argument("--to", metavar="GROUP")
    group.add_argument("--cause")
    group.add_argument("--name")
    group.add_argument("--under")
    group.add_argument("--explains", nargs="+", metavar="ID")
    for command in (add, ticket, group):
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.verb and (args.all or args.days is not None):
        parser.error("Use list options on their own.")
    try:
        data, out = _answer(args)
    except (desk.No, *pieces.FAILS, *neighbours.broken()) as exc:
        error = (
            exc.said
            if isinstance(exc, desk.No)
            else pieces.failed(exc, None)["message"]
        )
        if isinstance(exc, (TypeError, LookupError, AttributeError)):
            at = traceback.extract_tb(exc.__traceback__)[-1]
            error = f"The harness itself broke in {Path(at.filename).name}:{at.lineno} ({type(exc).__name__})."
        data, out = {"ok": False, "message": error}, [error]
    print(json.dumps({"ok": True, **data}) if args.json else "\n".join(out))
    return 0 if data.get("ok", True) else 3
