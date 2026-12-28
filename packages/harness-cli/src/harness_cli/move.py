"""`harness move`: a thread or a project goes to another machine, and one table of what stands where."""

import argparse
import json
import os
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final, cast
from urllib.parse import unquote

from harness_core import (
    machines,
    move,
    move_entry,
    move_projects,
    move_rest,
    move_there,
    paths,
)
from harness_core.errors import HarnessError
from harness_core.move_there import No, printable

_CELL: Final = {
    "": "-",
    "yes": "yes",
    "threads": "yes, threads too",
    "lost": "FOLDER GONE",
}
_ROWS: Final = 15
_STAGE: Final = {
    "asked": "waits until the thread rests",
    "sending": "is being sent",
    "sent": "is being sent",
    "leaving": "T3 is moving it",
    "card": "ready, waits for a person's click in T3",
    "gone": "arrived, not complete yet",
    "back": "stayed here. Something of it still lies over there",
}


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def run(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="harness move",
        description="Take a thread or a project to another machine. Without a command: what stands where, and what is on its way.",
        allow_abbrev=False,
    )
    parser.add_argument("--json", action="store_true")
    what = parser.add_subparsers(dest="what")
    one = what.add_parser(
        "thread",
        allow_abbrev=False,
        help="this thread, or another one of this machine",
    )
    one.add_argument("--to", required=True, metavar="MACHINE")
    one.add_argument(
        "--thread",
        action="append",
        default=[],
        help="its address in T3, if it is not this one, also a helper's. Repeat for more, they go one after the other",
    )
    one.add_argument(
        "--notes",
        action="append",
        default=[],
        type=Path,
        metavar="PATH",
        help="a file or folder outside the repositories that it needs. Repeat for more",
    )
    one.add_argument(
        "--wait",
        default="30m",
        type=_time,
        metavar="TIME",
        help="how long it may take until the thread rests, such as 30m",
    )
    one.add_argument(
        "--card",
        action="store_true",
        help="let a person confirm it in T3, also where no click is needed",
    )
    two = what.add_parser(
        "project",
        allow_abbrev=False,
        help="set a project up on another machine. Can be repeated",
    )
    two.add_argument("folder", type=Path)
    two.add_argument("--to", required=True, metavar="MACHINE")
    for name, said in (
        ("back", "a person declined the card: everything as before"),
        (
            "finish",
            "complete a thread's folder that arrived here, or a move that was cut off",
        ),
    ):
        three = what.add_parser(name, allow_abbrev=False, help=said)
        three.add_argument("move")
    four = what.add_parser("go")
    four.add_argument("move")
    four.add_argument("--wait", type=float, required=True)
    args = parser.parse_args(argv)
    config = paths.resolve()
    try:
        return _run(config, args)
    except No as no:
        print(json.dumps({"no": str(no)}) if args.json else str(no), file=sys.stderr)
        return 1
    finally:
        # Whatever is still open then goes on by itself.
        move_rest.begin(config)


def _time(text: str) -> float:
    unit = {"s": 1, "m": 60, "h": 3600}.get(text[-1:])
    if unit is None or not text[:-1].isdecimal():
        raise argparse.ArgumentTypeError("write a time such as 90s, 30m or 2h")
    return float(int(text[:-1]) * unit)


def _run(config: paths.HarnessPaths, args: argparse.Namespace) -> int:
    match args.what:
        case "thread":
            return _thread(config, args)
        case "project":
            told = move_projects.carry(config, args.folder, args.to, _say)
            _show_project(args.to, told) if not args.json else print(json.dumps(told))
        case "back":
            move.back(config, args.move)
            print("Everything is as before, here and over there.")
        case "finish":
            _finish(config, args.move)
        case "go":
            _told(config, move.go(config, args.move, args.wait, _say))
        case _:
            _look(config, as_json=args.json)
    return 0


# --- one thread -----------------------------------------------------------------------------------------------------------


def _address(text: str) -> str:
    """A thread as T3 writes it: its number, or a link to it."""
    return unquote(text.rstrip("/").rsplit("/", 1)[-1]) if "://" in text else text


def _thread(config: paths.HarnessPaths, args: argparse.Namespace) -> int:
    own = os.environ.get("T3CODE_THREAD_ID", "")
    threads = list(dict.fromkeys(map(_address, args.thread))) or [own]
    if not all(threads):
        raise No("Which thread? Name it with --thread.")
    if len(threads) > 1:
        if own in threads:
            raise No(
                "Move the others first, and your own thread by itself after that. It goes once your turn is over."
            )
        return _several(config, args, threads)
    record = _one(config, args, threads[0], own)
    if record.get("untold"):
        move.tell_leads(config, [record], shown=True)
    if args.json:
        print(json.dumps(record))
    elif record["stage"] in ("done", "leaving"):
        _told(config, record)
    else:
        _show_waiting(record, own=threads[0] == own)
    return 0


def _several(
    config: paths.HarnessPaths, args: argparse.Namespace, threads: Sequence[str]
) -> int:
    """One after the other. Whoever rests goes first, and one that has to stay keeps no other one here."""
    gone: list[move.Record] = []
    stayed: dict[str, str] = {}
    open_there: dict[str, str] = {}
    waits: dict[str, bool] = {}
    for one in threads:
        try:
            # harness: allow-loop-io one look at each thread that somebody has named
            waits[one] = move.works(one)
        except No as no:
            stayed[one] = str(no)
    for one in sorted(waits, key=lambda one: waits[one]):
        _say(f"{one}:")
        try:
            gone.append(_one(config, args, one, ""))
        except move.Incomplete as no:
            gone.append(no.record)
            open_there[one] = str(no)
            _say(f"  {no}")
        except (No, HarnessError) as no:
            stayed[one] = move.reason(no)
            _say(f"  {stayed[one]}")
        else:
            _say(f"  {gone[-1]['title']}: {gone[-1]['stage']}")
    done = [one for one in gone if one["stage"] == "done"]
    if untold := [one for one in done if one.get("untold")]:
        move.tell_leads(config, untold, shown=True)
    if args.json:
        said = {"moves": gone, "incomplete": open_there, "stayed": stayed}
        print(json.dumps(said))
        return 1 if stayed or open_there else 0
    print(f"{len(done) + len(open_there)} of {len(threads)} are on {args.to} now.")
    old = move_entry.about(config, done)
    for record in done:
        print(
            f"\n“{record['title']}”, until now {record['thread']}\n    {move.address(record)}"
        )
        for remark in _remarks(record):
            print(f"  - {remark}")
        if said := old.get(record["move"]):
            print(f"  - {said}")
    if helpers := [one for one in done if one.get("lead")]:
        print(f"\n{move.for_a_lead(helpers)}")
    for record in gone:
        if record["stage"] == "card":
            print(f"\n“{record['title']}” waits:")
            _show_waiting(record, own=False)
        elif record["stage"] == "leaving":
            print(f"\n“{record['title']}”:")
            _told(config, record)
    for one, why in open_there.items():
        print(f"\nNOT complete: {one}\n{why}")
    for one, why in stayed.items():
        print(f"\nNOT moved: {one}\n    {why}")
    return 1 if stayed or open_there else 0


def _one(
    config: paths.HarnessPaths, args: argparse.Namespace, thread: str, own: str
) -> move.Record:
    # From the first look to the last step nobody else touches it.
    with move.at_it(config, thread):
        return _one_way(config, args, thread, own)


def _one_way(
    config: paths.HarnessPaths, args: argparse.Namespace, thread: str, own: str
) -> move.Record:
    _, free = move.target(config, args.to)
    record = move.begin(config, args.to, thread, args.notes)
    try:
        if args.card or not free:
            move.card(config, record, own=thread == own)
        elif thread == own:
            # What speaks against it is said now, while the agent can still do something about it.
            move.look(config, record)
            move.hand_over(config, record, args.wait)
        else:
            move.leave(config, record, time.monotonic() + args.wait, _say)
    except Exception as no:
        move.stays(config, record, move.reason(no))
        if (
            not isinstance(no, No)
            or isinstance(no, move.Incomplete)
            or "as before" in str(no)
        ):
            raise
        rest = (
            f"Here everything is as before. What still lies on {args.to} is cleared by the next `harness move`."
            if record["stage"] == "back"
            else "Everything is as before."
        )
        raise No(f"{no}\n{rest}") from None
    return record


def _show_waiting(record: Mapping[str, Any], *, own: bool) -> None:
    name = record["machine"]
    for one in _remarks(record):
        print(f"- {one}")
    if record["stashes"]:
        print("If you need one of the stashes, apply and commit it before you move.")
    if record["stage"] != "card":
        print(
            f"Nothing speaks against it. The thread goes to {name} as soon as this turn is over.\n"
            "Now write your last answer: what is done, what is open, commit ids, who waits for what. It is all that you "
            "and others read over there first. If you should stand still there, say so in it. Say also that the thread "
            f"goes on on {name}, as nobody can write to this address afterwards. Then end your turn, and start nothing new.\n"
            f"If it can't go, you get a message here with the reason. To call it off: harness move back {record['move']}"
        )
        return
    where = (
        f'environmentId "{record["environment"]}", projectId "{record["project_id"]}"'
    )
    if own:
        print(
            f"Everything is ready on {name}. The owner has not allowed moves there without a click, so a person confirms it.\n"
            f"Call `t3_thread_handoff` with {where}, and with what is done and what is open as continuationPrompt: it is "
            "the one message that surely stands last over there. Before that, tell the "
            "person the points above, if there are any. Then end your turn and change nothing more: what you commit from "
            "now on stays here."
        )
    else:
        print(
            f"Everything is ready on {name}. A person confirms it: right-click the thread in T3, “Continue on another "
            f"machine…”, {name}, and the project with {where}. After that `harness move` shows its new address, and when the "
            "old entry in T3 can be deleted."
        )
    print(f"If it is declined: harness move back {record['move']}")


def _few(said: list[str], record: Mapping[str, Any]) -> list[str]:
    """As many of a long list as the thread hears over there, and where all of it is."""
    most = move_there.NAMED
    if len(said) <= most:
        return said
    whole = paths.resolve().state / "moves" / f"{record['move']}.json"
    return [*said[:most], f"and {len(said) - most} more of these, all in {whole}"]


def _remarks(record: Mapping[str, Any]) -> list[str]:
    said = [
        f"The conversation goes along with a {one}" for one in record.get("secrets", [])
    ]
    kept = record.get("kept", {}).items()
    said += _few([f"stays here: {one} ({why})" for one, why in kept], record)
    if record.get("kept"):
        said.append(
            "whatever is needed there of the files that stay here has to be brought over, by the thread or by a person"
        )
    left = record.get("left", [])
    said += _few([one for one in left if one.endswith(move.GOES_ALONG)], record)
    said += record.get("unseen", []) + record.get("items", [])
    said += [one for one in left if not one.endswith(move.GOES_ALONG)]
    for key in ("stashes", "used", "newer", "unread"):
        said += record.get(key, [])
    if record.get("untold"):
        again = ". It is told as soon as that is possible"
        said.append(
            f"its lead “{record['lead']['title']}” was NOT told where it is now: {record['untold']}"
            + ("" if record["untold"] == move_rest.DELETED else again)
        )
    for one in record.get("laid", []):
        if one["to"] != one["from"]:
            said.append(f"the notes {one['from']} lie at {one['to']} there")
        if one["other"]:
            said.append(
                f"{one['other']} file(s) of {one['from']} are different there. Yours lie in {one['beside']}"
            )
    # Also what an older version has noted.
    return [printable(one) for one in said]


def _told(config: paths.HarnessPaths, record: Mapping[str, Any]) -> None:
    if record["stage"] == "done":
        _show(record)
        for said in move_entry.about(config, [record]).values():
            print(said)
    else:
        print(
            "T3 is still moving it. `harness move` shows how it ends, and completes it."
        )


def _show(record: Mapping[str, Any]) -> None:
    print(f"The thread is on {record['machine']}: {move.address(record)}")
    arrived = cast(dict[str, Any], record.get("arrived") or {})
    for one in arrived.get("repos", []):
        right = "" if one["right"] else " (NOT the commit that was looked at)"
        branch = printable(one["branch"] or "no branch")
        print(
            f"  {one['name']}: {branch} at {one['commit'][:10]}{right}, {one['open']} open file(s)"
        )
    if arrived:
        print(f"  folder there: {printable(arrived['folder'])}")
    why = move_there.old_paths(arrived.get("paths", []))
    for one in [*_remarks(record), *map(printable, why)]:
        print(f"- {one}")
    if record.get("lead"):
        print(f"It was a helper. {move.for_a_lead([record])}")
    print("Nobody can write to the old address any more. Its folder here is as it was.")


def _finish(config: paths.HarnessPaths, name: str) -> None:
    if (config.state / "moves" / f"{name}.json").exists():
        record = move.finish(config, name)
        if record.get("untold"):
            move.tell_leads(config, [record], shown=True)
        _told(config, record)
        return
    told = move_there.arrive({"move": move.named(name)}, cast(Any, None))
    print(f"Complete: {printable(told['folder'])}\n{move_there.hello(told)}")


# --- projects and the look -------------------------------------------------------------------------------------------------


def _show_project(name: str, told: Mapping[str, Any]) -> None:
    how = (
        "stood there already, and was not touched"
        if told["stood"]
        else f"copied, {told['size'] / 1e6:.0f} MB, every branch compared"
    )
    print(f"{told['name']} on {name}: {told['folder']} ({how})")
    print(
        "T3 has it there"
        + (", and moved threads can come to it." if told["many"] else ".")
    )
    if told["back"] == "ready":
        print(
            "The way back: each repository there has a remote for this machine, and `harness move` there needs this machine in its host.toml."
        )
    else:
        print(
            f"No way back yet: {name} doesn't reach this machine over ssh by its name."
        )
    if not told["stood"]:
        print(
            "Files whose name says that they hold secrets were left out. What is in the others was not searched."
        )
    if told["stays"]:
        print("Not copied. Put them there yourself if the project needs them:")
        for one in told["stays"][:20]:
            print(f"  {printable(one)}")
        if len(told["stays"]) > 20:
            print(f"  and {len(told['stays']) - 20} more, all of them with --json")


def _look(config: paths.HarnessPaths, *, as_json: bool) -> None:
    moves = move.bring_to_an_end(config)
    found = move_projects.table(config)
    if as_json:
        print(json.dumps({"schema": 1, **found, "moves": moves}))
        return
    views = cast(dict[str, dict[str, Any]], found["machines"])
    if len(views) == 1:
        print(
            "host.toml here names no other machine. docs/move.md shows the lines it needs.\n"
        )
    names = [name for name, view in views.items() if "why" not in view]
    rows = [["project", *names]]
    rows += [
        [one, *(_CELL[move_projects.stands(views[name], one)] for name in names)]
        for one in found["projects"]
    ]
    wide = [max(len(row[at]) for row in rows) for at in range(len(names) + 1)]
    for row in rows:
        print(
            "  ".join(
                cell.ljust(width) for cell, width in zip(row, wide, strict=True)
            ).rstrip()
        )
    for name, view in views.items():
        if "why" in view:
            print(f"{name}: {view['why']}")
        for one in view.get("arriving", []):
            how = (
                f"arrived in {one['folder']}, NOT complete: harness move finish {one['move']}"
                if one["folder"]
                else "on its way"
            )
            print(
                f"{'to ' if name != machines.HERE else ''}{name}, from {one['from']}: {one['title']} ({how})"
            )
    # What is not over, and the latest of the others. `--json` has them all.
    over = [one for one in moves if one["stage"] in ("done", "stayed")]
    hidden = over[:-_ROWS]
    seen = [one for one in moves if one not in hidden]
    gone = [one for one in seen if one["stage"] in ("done", "gone")]
    old = move_entry.about(config, gone)
    for one in seen:
        _row(one, old.get(one["move"], ""))
    if hidden:
        print(f"And {len(hidden)} older moves: harness move --json")


def _row(one: Mapping[str, Any], old: str) -> None:
    title = one.get("title") or one["thread"]
    when = time.strftime("%d %b %H:%M", time.localtime(one["at"]))
    match one["stage"]:
        case "done":
            said = f"is on {one['machine']}: {move.address(one)}\n    old address {one['thread']}"
            if one.get("owes"):
                said += f"\n    {one['owes']} can't be reached. Something of it still lies there"
            for what in one.get("unread") or ():
                said += f"\n    {printable(what)}"
        case "stayed":
            said = f"stayed here. {one.get('why', '')}"
        case stage:
            said = f"to {one['machine']}: {_STAGE[stage]}. {one.get('why', '')}"
    if one["stage"] in ("gone", "done"):
        for what in one.get("newer") or ():
            said += f"\n    {printable(what)}"
    print(f"{when}  {one['move']}  {title} {said}".rstrip())
    if old and old not in said:  # Or the reason has it already.
        print(f"    {old}")


__all__ = ["run"]
