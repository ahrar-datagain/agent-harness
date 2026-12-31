import argparse
import json
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from harness_core import (
    colophon_tickets,
    desk,
    handed,
    in_hand,
    older,
    paths,
    threads,
    ticket_facts,
    ticket_of,
    ticket_shows,
    ticket_starts,
    ticket_stays,
    ticket_writer,
)
from harness_core.neighbours import Row, since


def _key(named: str) -> str:
    key = named.strip().upper()
    if not colophon_tickets.ISSUE_KEY_RE.fullmatch(key):
        raise SystemExit(f"{named} is no ticket. One looks like ABC-12.")
    return key


def _project(named: str) -> str:
    key = named.strip().upper()
    if not colophon_tickets.PROJECT_KEY_RE.fullmatch(key):
        raise SystemExit(f"{named} is no key of a project. One looks like ABC.")
    return key


def _closed(key: str) -> str:
    try:
        there = colophon_tickets.call(["issue", "view", key, "--json"])
        if there["status_category"] == "done":
            return f"{key} is closed, so nothing is written there any more. While it was open it would have said:"
    except ticket_writer.BROKEN:
        return f"Whether {key} is still open can't be seen right now. A closed ticket is left as it is."
    return ""


def _show(config: paths.HarnessPaths, key: str, now: float) -> int:
    world = desk.world(config.state, threads.machine())
    kept = ticket_writer.kept(config.state)
    mine: Row = kept.get(key, {})
    requests: dict[str, str] = mine.get("title_requests", {})
    for item, title in requests.items():
        print(f"Kept the title of {key} item {item}. Its history is unclear. Check the requested wording “{title}”.")
    for page in mine.get("pages", {}).values():
        if why := page.get("refused"):
            outcome = f" for outcome {page['outcome']}" if page.get("outcome") else ""
            print(f"Page version {page['refused_version']}{outcome} was not linked to {key}. {why}")
    of = ticket_facts.remembers(world, {})
    facts = ticket_facts.gather(config.state, world, of, kept, now)
    if key not in facts:
        print(f"Nobody works on {key}, as far as this machine knows. A thread belongs to a ticket if its order, its title or its record names it.")
        return 1
    if closed := _closed(key):
        print(closed)
    want = ticket_shows.shows(facts[key], now)
    for name, text in want.fields.items():
        if text:
            print(f"{name.replace('_', ' ').capitalize()}\n  " + text.replace("\n", "\n  "))
    for one in want.points:
        if mine.get("points", {}).get(one.key, {}).get("id") in requests:
            continue
        print(f"  [{'x' if one.done else ' '}] {one.title}")
    return 0


def _status(config: paths.HarnessPaths, now: float, as_json: bool) -> int:
    world = desk.world(config.state, threads.machine())
    kept = ticket_writer.kept(config.state)
    mine = {key: one for key, one in kept.items() if ticket_of.KEY.fullmatch(key)}
    place = kept.get("\tplace", {})
    if as_json:
        print(json.dumps({"writes": ticket_writer.writes(config.state, world), "tickets": mine, "left_alone": place.get("alone", [])}))
        return 0
    if not ticket_writer.writes(config.state, world):
        name = older.turn(config.state, world)[0]
        if name is None:
            print("This machine can't say right now who writes the tickets: it hasn't heard from the others. It writes nothing until then.")
            return 0
        told = world.told.get(name, ("", 0.0))[0]
        print(
            f"The tickets are written on {told or 'another machine'}."
            if name
            else "Nobody writes the tickets: no machine that this one has heard from has the list of private names."
        )
        return 0
    late = {key: one for key, one in mine.items() if one.get("failed")}
    written = [one for one in mine.values() if one.get("writes")]
    print(f"This machine writes the tickets. {len(written)} have something from it.")
    for key, one in sorted(late.items()):
        print(f"  {key} hasn't taken what happened for {since(now - one['failed'])}: {one.get('why', '')}")
    for key, one in mine.items():
        if count := len(one.get("title_requests", {})):
            print(f"  {key} has {count} title {'requests' if count != 1 else 'request'} to check. Run `harness tickets show {key}`.")
    _begun(kept)
    if alone := place.get("alone"):
        print(f"Left alone: {', '.join(alone)}. `harness tickets take KEY` ends that.")
    return 0


def _rules(project: str, its: ticket_starts.Rules) -> str:
    who = "the person whose account this machine uses" if its.who == "me" else "whoever can move a ticket"
    after = f"The first {its.first} orders wait for the yes of whoever leads the project, and later ones for {its.minutes} minutes in which nobody says no."
    many = f"{its.at_once} at a time, {its.a_day} within a day."
    return f'{project}: {who} marks a ticket with the step "{ticket_starts.STEP_NAME}", and an agent begins. {many} {after}{f" Its model is {its.model}." * bool(its.model)}'


def _starts(config: paths.HarnessPaths, args: argparse.Namespace) -> int:
    given = {"who": args.who, "at_once": args.at_once, "a_day": args.a_day, "first": args.first, "minutes": args.minutes, "model": args.model}
    new: Mapping[str, object] = {name: value for name, value in given.items() if value is not None}
    project = _project(args.project) if args.project else ""
    if not project:
        place = ticket_writer.kept(config.state).get("\tplace", {})
        on = [_rules(name, its) for name in sorted(place.get("starts", {})) if (its := ticket_starts.rules(place, name))]
        print("\n".join(on) or "In no project a ticket starts an agent by itself. `harness tickets starts ABC` puts that on.")
        return 0
    if not ticket_writer.writes(config.state, desk.world(config.state, threads.machine())):
        print("Say it on the machine that writes the tickets. `harness tickets` names it.")
        return 1
    if args.off:
        ticket_writer.with_starts(config, lambda one: str(one.sets(project, None)))
        print(f"Tickets of {project} start no agent by themselves any more. Those that have one go on. The step in Colophon stays.")
        return 0
    try:
        new_steps = ticket_starts.prepares(project)
    except colophon_tickets.TicketCallError as exc:
        print(f"Colophon hasn't taken the new step: {exc.reason or exc}")
        return 1
    its = ticket_writer.with_starts(config, lambda one: _rules(project, one.sets(project, new) or ticket_starts.Rules()))
    if new_steps:
        print(f'Its tickets have a new step, "{ticket_starts.STEP_NAME}", that only a person can take at the screen of Colophon.')
    print(its)
    return 0


def _begun(kept: Mapping[str, Row]) -> None:
    held = kept.get("\tplace", {}).get("held")
    if held:
        print(f"No agent begins with a ticket{f': {held["why"]}' * bool(held['why'])}. `harness tickets go` ends that.")
    for key, row in sorted(kept.get("\tstarts", {}).items()):
        if not row.get("over") and (row["stage"] != ticket_starts.STOPPED or row["since"] > time.time() - 86_400):
            suffix = f" ({why})" if (why := row.get("why")) else ""
            print(f"  {key}: {ticket_starts.CALLED[row['stage']]}{suffix}")


def run(argv: Sequence[str]) -> int:
    if [*argv] == ["stay"]:
        ticket_stays.stay(ticket_stays.LIFE_S)
        return 0
    parser = argparse.ArgumentParser(
        prog="harness tickets",
        description="Tickets show by themselves what is happening. Here you see what the program would write, and why something hasn't arrived.\n\nNobody has to call it: an agent says what it says anyway, and the ticket follows. A lead can keep a project out until they have looked.\nA ticket that a person marks for an agent gets one by itself, in the projects where that is on. A lead does the same with `start`.",
    )
    parser.add_argument("--json", action="store_true")
    does = parser.add_subparsers(dest="do", metavar="{show,leave,take,start,stop,starts,hold,go}")
    show = does.add_parser("show", help="what would stand on this ticket now, or what any other number is")
    show.add_argument("key", metavar="ABC-12")
    leave = does.add_parser("leave", help="write nothing on the tickets of this project until somebody takes it back")
    leave.add_argument("project", metavar="ABC")
    take = does.add_parser("take", help="write on the tickets of this project again")
    take.add_argument("project", metavar="ABC")
    start = does.add_parser("start", help="for whoever leads its project: an agent begins with this ticket")
    start.add_argument("key", metavar="ABC-12")
    start.add_argument("text", nargs="?", default="", help="what has to be known besides what stands there")
    stop = does.add_parser("stop", help="stop the agent that a ticket has started")
    stop.add_argument("key", metavar="ABC-12")
    stop.add_argument("text", nargs="?", default="", metavar="why")
    starts = does.add_parser(
        "starts",
        help="where tickets start their agents by themselves, and how",
        description=(
            "`starts` alone lists settings, while `starts PROJECT` enables automatic starts and can let silence approve work. "
            "The first response to each order counts. "
            "If the project lead's refusal and an approval in the ticket have the same timestamp, the refusal wins."
        ),
    )
    starts.add_argument("project", nargs="?", metavar="PROJECT")
    starts.add_argument("--who", choices=("me", "anybody"), help="who may mark a ticket")
    starts.add_argument("--at-once", type=int, metavar="N", help="how many agents work on them at a time")
    starts.add_argument("--a-day", type=int, metavar="N", help="how many begin within a day")
    starts.add_argument("--first", type=int, metavar="N", help="how many orders wait for a yes before a silence is enough")
    starts.add_argument("--minutes", type=int, metavar="N", help="how long that silence is")
    starts.add_argument("--model", metavar="PROVIDER/MODEL", help="override the temporary provider preference and the usual lead model")
    starts.add_argument("--off", action="store_true")
    hold = does.add_parser("hold", help="no agent begins with a ticket, in no project, until `go`")
    hold.add_argument("text", nargs="?", default="", metavar="why")
    does.add_parser("go", help="end of `hold`")
    args = parser.parse_args(argv)
    config, now = paths.resolve(), time.time()
    try:
        if args.do in ("start", "stop"):
            print(ticket_starts.says(config, args.do, _key(args.key), args.text))
            return 0
        if args.do == "starts":
            return _starts(config, args)
        if args.do in ("hold", "go"):
            print(ticket_starts.says(config, args.do, "", getattr(args, "text", "")))
            return 0
    except handed.No as no:
        print(no.said)
        return 1
    if args.do == "show":
        if not colophon_tickets.ISSUE_KEY_RE.fullmatch(args.key.strip().upper()):
            found, rows = in_hand.instead(config.state, [args.key], Path.cwd(), now)
            print("\n".join(rows))
            return 0 if found else 1
        return _show(config, _key(args.key), now)
    if args.do in ("leave", "take"):
        project = _project(args.project)
        ticket_writer.left_alone(config.state, project, args.do == "leave", now)
        print(
            f"The tickets of {project} are left alone until `harness tickets take {project}`. This holds where they are written."
            if args.do == "leave"
            else f"The tickets of {project} show by themselves again what is happening."
        )
        return 0
    return _status(config, now, args.json)
