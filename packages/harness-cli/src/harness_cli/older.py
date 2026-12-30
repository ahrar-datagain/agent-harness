import argparse
import json
import os
import re
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from harness_core import (
    desk,
    in_hand,
    neighbours,
    older,
    older_git,
    older_read,
    older_take,
    older_told,
    paths,
    places_trip,
    running,
    threads,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.older import GROUP, NO, WEIGHTS, Open, Word

from . import pieces, rule_tries

type Answer = tuple[Row, list[str]]
_USAGE = """harness older ABC-12                      the open faults of a ticket, with their numbers
       harness older 1a2b3c4d                    one of them, or what became of it
       harness older no 1a2b3c4d "WHY IT IS NO FAULT"
       harness older rule RULE.yml               whether a rule would have seen the mistake that your commit repairs
       harness older [--json]                    all that is open"""


def _pending(state: Path, world: desk.World) -> tuple[list[str], list[str]]:
    saved = older.kept(state, "read", "unverified")
    reports: Row = saved["read"].get("pending_reports", {})
    waiting = older.writes(state).get("unverified", {}) | saved["unverified"]
    if not reports and not waiting:
        return [], []
    thread = os.environ.get("T3CODE_THREAD_ID", "")
    mine = world.here, thread
    reader = "\t".join(mine) if all(mine) else ""
    pinned = {item["repo"] for item in reports.values() if item.get("matched") and item.get("repo")}
    words = older.told({"out": {key: item["word"] for key, item in waiting.items()}})
    pinned.update(word.repo for word in words.values() if older.separate(word))
    visible = {repo for repo in pinned if reader and world.now((desk.PART, repo)) == mine}
    if pinned - visible:
        with suppress(*neighbours.broken()):
            known = older.repositories(state)
            if known.keys() & pinned:
                stores: dict[str, Path] = {}
                places_trip.repositories(paths.resolve(), Path.cwd(), stores)
                visible.update(repo for repo in pinned & stores.keys() if known.get(repo) == stores[repo].parent)
    orders = sorted(
        key
        for key, item in reports.items()
        if re.fullmatch("[0-9a-f]{16}", key) and (reader and item.get("reader") == reader or item.get("matched") and item.get("repo") in visible)
    )
    revisions = sorted(
        key
        for key, word in words.items()
        if re.fullmatch("[0-9a-f]{16}", key) and (reader and tuple(word.who) == mine or older.separate(word) and word.repo in visible)
    )
    return orders, revisions


def _list(state: Path, world: desk.World) -> Answer:
    its = older.open_(state, world)
    parts = [*older.parts(state, world).values()]
    who: Row = parts[0].get("board", {}).get("who", {})
    by: defaultdict[str, list[Open]] = defaultdict(list)
    for one in sorted(its, key=lambda one: WEIGHTS.index(one.weight)):
        by[one.ticket].append(one)
    alone = older.alone(its, who.keys())
    out = [f"{len(its)} open, {sum(one.weight == 'CRITICAL' for one in its)} critical"]
    if its:
        out[0] += f". Nobody works on {len(alone)} ticket{'s' * (len(alone) != 1)} with a grave one"
    for key in sorted(by.keys() - {""}, key=lambda key: (WEIGHTS.index(by[key][0].weight), key)):
        title = world.titles.get(threads.follow(world.moves, (who[key][0], who[key][1])), ("a thread",))[0] if key in who else ""
        has = f"{threads.one_line(title, 60)} works on it" if title else "nobody works on it" if key in alone else "nothing grave left to repair"
        first = alone.get(key, by[key])[0].what
        out.append(f"{key}: {older.many(by[key])}, {has}. First: {first}")
    if by[""]:
        out += ["Not on a ticket yet, or their project has none:", *map(older_told.line, by[""])]
    if by.keys() - {""}:
        out.append("The lines of one: `harness older KEY`, and everything about them stands on the ticket.")
    trouble = sorted({one for part in parts for one in part.get("trouble", ())})
    data: Row = {"faults": [one._asdict() for one in its], "who": who, "alone": [*alone], "trouble": trouble}
    pending, revisions = _pending(state, world)
    if pending or revisions:
        data["pending"] = [*pending, *revisions]
    if pending:
        out.append(f"Waiting for proof of the original review and repository — {', '.join(pending)}")
    if revisions:
        out.append(
            f"Waiting for the revision of a report after a repair — {', '.join(revisions)}. Repeat the same report with the commit in Where using `harness older add FILE`."
        )
    return data, [*out, *trouble]


def _show(state: Path, world: desk.World, what: str) -> Answer:
    its = [one for one in older.open_(state, world) if one.ticket == what or what in one.numbers]
    if not its:
        found, rows = in_hand.instead(state, [what], Path.cwd(), time.time())
        if not found:
            raise desk.No("older_none", "\n".join(rows))
        return {"faults": [], "is": rows}, rows
    its = _ahead(state, its)
    its.sort(key=lambda one: (WEIGHTS.index(one.weight), one.path, one.line))
    rows = [f"{older_told.line(one)} ({one.path}, {one.ticket or 'on no ticket yet'})" for one in its]
    return {"faults": [one._asdict() for one in its]}, rows


def _ahead(state: Path, its: Sequence[Open]) -> list[Open]:
    roots, of = older.repositories(state), dict[str, str]()
    for repo in {one.repo for one in its} & roots.keys():
        with suppress(HarnessError, OSError, ValueError):
            of |= older_git.ahead(roots[repo], running.of(state, roots[repo]).tip, time.time())
    return [one._replace(commit=next((of[id_] for id_ in one.numbers if id_ in of), "")) for one in its]


def _known(state: Path, world: desk.World, ids: Sequence[str]) -> list[Open]:
    if not all(id_.strip() for id_ in ids):
        raise desk.No("older_unknown", "One of the numbers is empty, so nothing is changed. Perhaps a variable has nothing in it.")
    its = older.open_(state, world)
    there = {id_: next((one for one in its if id_ in one.numbers), None) for id_ in ids}
    if odd := [id_ for id_, one in there.items() if not one]:
        _, rows = in_hand.instead(state, odd, Path.cwd(), time.time())
        raise desk.No(
            "older_unknown", "\n".join([f"No open fault has the number {', '.join(odd)}.", *rows, "`harness older KEY` shows the numbers of a ticket."])
        )
    return list({one.id: one for one in there.values() if one}.values())


def _answer(args: argparse.Namespace) -> Answer:
    state, now = paths.resolve().state, time.time()
    world = desk.world(state, threads.machine())
    me = (world.here, os.environ.get("T3CODE_THREAD_ID") or "shell")
    name = f"{desk.unit_of(world.titles.get(me, ('',))[0]) or 'somebody'}, {older_take.clock(now)}"
    if args.verb == "rule":
        return rule_tries.answer(args, older.open_(state, world), older.past(state, world))
    if args.verb == "add":
        said = older_read.Said(me, now, "", pieces.read_report(args.file), str(Path.cwd()), args.file.name)
        words, wrong = older_take.take(state, world, [said], now)
        words = [word._replace(told=True) for word in words]
        sent = set(_says(state, now, words, world=world))
        ids, waiting = list[str](), list[str]()
        for word in words:
            if older.source(word) in sent:
                ids.append(word.id)
            else:
                waiting.append(older.observation(word))
        rows = [f"Taken: {', '.join(ids) or 'nothing'}", *(why for _, why in wrong)]
        if ids:
            rows.insert(1, "Whoever is to repair them hears it from you, with these numbers. The program tells nobody.")
        if waiting:
            rows.append(f"Waiting for a verified revision — {', '.join(waiting)}. Add the commit to Where and submit the same report again.")
        return {"ok": not wrong, "ids": ids, "wrong": [why for _, why in wrong], **({"pending": waiting} if waiting else {})}, rows

    def about(kind: str, one: Open, **more: Any) -> Word:
        return Word(kind, now, one.id, one.weight, repo=one.repo, by=name, who=me, **more)

    if args.verb == "no":
        [one] = _known(state, world, [args.id])
        _says(state, now, [about(NO, one, what=f"{args.why} (said by {name})")])
        return {"id": one.id}, [f"{one.id} counts as no fault, for everybody. Its line says why."]
    if args.verb == "group":
        its = _known(state, world, args.ids)
        key = pieces.ticket_key(args.to) if args.to else ""
        if key:
            pieces.fit([], [key])
        _says(state, now, [about(GROUP, one, group=args.new or "", cause=args.cause or "", ticket=key) for one in its])
        return {"ids": args.ids, "to": key or args.new}, [f"{len(its)} go to {key or f'a ticket with the name {args.new}'}, within a minute or two."]
    return _show(state, world, args.what) if args.what else _list(state, world)


def _says(state: Path, now: float, words: Sequence[Word], *, world: desk.World | None = None) -> list[str]:
    if not threads.machine():
        raise desk.No("older_no_machine", "This machine has no address in T3, so nobody would hear of it.")
    return older.says(state, now, words, world=world)


def _reason(text: str) -> str:
    if not 10 <= len(" ".join(text.split())) <= 1200:
        raise argparse.ArgumentTypeError("say why in 10 to 1,200 letters, because everybody reads it on the ticket")
    return " ".join(text.split())


def run(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="harness older",
        description="Known faults by ticket, and what only a person or an agent can say of one: that it is none, or where it belongs.",
        allow_abbrev=False,
    )
    verbs = ("add", "group", "no", "rule")
    first = next((word for word in argv if not word.startswith("-")), "")
    parser.add_argument("--json", action="store_true")
    if first not in verbs:
        parser.usage = _USAGE
        parser.add_argument(
            "what", nargs="?", default="", metavar="KEY or ID", help="The open faults of a ticket, or one of them. Of one that is over: what became of it."
        )
        parser.epilog = f"Also: harness older {' | '.join(verbs)}, each with --help."
        parser.set_defaults(verb="")
    else:
        sub = parser.add_subparsers(dest="verb", required=True)
        said: dict[str, tuple[str, Callable[[argparse.ArgumentParser], object]]] = {
            "add": ("Take in a report of a reader from a file.", lambda one: one.add_argument("file", type=Path)),
            "no": ("Say why one is no fault, for everybody.", lambda one: (one.add_argument("id"), one.add_argument("why", type=_reason))),
            "group": ("Put faults with one cause into one ticket.", _group),
            "rule": ("Try a rule for code on a repair, and take it if it holds.", rule_tries.arguments),
        }
        for verb, (about, adds) in said.items():
            one = sub.add_parser(verb, help=about, description=about, allow_abbrev=False)
            one.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
            adds(one)
    args = parser.parse_args(argv)
    if not args.verb and args.what and not in_hand.is_one(args.what):
        parser.error(f"{args.what} is neither a ticket nor a number")
    try:
        data, out = _answer(args)
    except (desk.No, *pieces.FAILS, *neighbours.broken(), *rule_tries.FAILS) as exc:
        error = exc.said if isinstance(exc, desk.No) else str(exc) if isinstance(exc, rule_tries.FAILS) else pieces.failed(exc, None)["message"]
        data, out = {"ok": False, "message": error}, [error]
    print(json.dumps({"ok": True, **data}) if args.json else "\n".join(out))
    return 0 if data.get("ok", True) else 3


def _group(one: argparse.ArgumentParser) -> None:
    one.add_argument("ids", nargs="+", metavar="ID")
    where = one.add_mutually_exclusive_group(required=True)
    where.add_argument("--to", metavar="KEY", help="A ticket that is there.")
    where.add_argument("--new", metavar="NAME", help="What goes wrong, as the name of a new ticket.")
    one.add_argument("--cause", help="What they have in common, for a new one.")
