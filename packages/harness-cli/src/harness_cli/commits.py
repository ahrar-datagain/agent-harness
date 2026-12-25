"""harness commits: every commit goes to one place by itself. Here a person sees whether it does.

`take`, `give`, `notes` and `secret` are typed by nobody. Another machine of the same owner starts them there over ssh."""

import argparse
import json
import shutil
import sys
import time
from collections import Counter
from collections.abc import Sequence
from contextlib import suppress
from typing import Any

from harness_core import (
    neighbours,
    paths,
    shared,
    shared_give,
    shared_send,
    shared_service,
    shared_take,
    user_timer,
)
from harness_core.errors import HarnessError

_NOT_SET = (
    "No machine is the place for the commits of all. Set `commits = true` in its [machines.NAME] of host.toml, on every "
    "machine whose commits are to go there."
)


def _went(row: dict[str, Any]) -> str:
    if away := row.get("away"):
        return f"has not arrived: {away}"
    if why := row.get("why"):
        return f"does not go: {why}"
    said = row.get("said", {})
    new = f"{said.get('done', 0)} new" if said.get("done") else "nothing new"
    text = f"{said.get('names', 0)} names are there, {new}"
    for where, lost in (("here", said.get("damaged")), ("there", said.get("there"))):
        if lost:
            text += f". Git can't read {len(lost)} {where}, such as {lost[0]}"
    if odd := said.get("odd"):
        text += (
            f". {len(odd)} can't go because of a sign in the name that nobody sees, such as {odd[0]}. "
            "With another name it goes"
        )
    return f"{text}. {doubt}" if (doubt := said.get("doubt")) else text


def _bad(row: dict[str, Any]) -> bool:
    said = row.get("said", {})
    return any(
        (
            *(row.get("why"), "away" in row),
            *map(said.get, ("damaged", "there", "odd", "doubt")),
        )
    )


def _show(config: paths.HarnessPaths, place: shared.Place, rows: dict[str, Any]) -> str:
    rows = {**rows}
    line = rows.pop(shared_send.LINE, {})
    out = [f"The commits of this machine go to {place.name}."]
    if why := line.get("why"):
        ago = neighbours.since(time.time() - line["at"])
        out.append(f"{place.name} took nothing {ago} ago: {why}. They go later.")
    if why := shared_send.trouble(config.state):
        out.append(f"It could not look for new commits by itself ({why}).")
    if why := _by_itself():
        out.append(why)
    if not rows:
        out.append("Nothing has been sent yet. `harness commits send` does it now.")
    often = Counter(row["name"] for row in rows.values())
    for row in sorted(rows.values(), key=lambda row: (row["name"], row["folder"])):
        ago = neighbours.since(time.time() - row["at"])
        name = row["name"] if often[row["name"]] == 1 else row["folder"]
        out.append(f"  {name}: {_went(row)} ({ago} ago)")
    return "\n".join(out)


def _place(config: paths.HarnessPaths, as_json: bool) -> int:
    """On the place itself, whether or not its own settings say that it is the one."""
    found = shared_take.lies(config)
    if as_json:
        print(json.dumps({"here": found}))
        return 0
    print("The commits of all machines come here.")
    for at, of in sorted(found.items()):
        for machine, count in sorted(of.items()):
            print(
                f"  {at}, from {machine}: {count[shared.HEADS]} branches, {count[shared.OPEN]} with open work, "
                f"{count[shared.BEFORE]} states from before"
            )
    if not found:
        print("Nothing has come yet.")
    return 0


_MESSAGES = {
    "commits_unit_foreign": "There is a file of the same name that the harness has not written. Nothing was changed.",
    "commits_not_installed": "The service calls the installed harness, so set it up with it: "
    "~/.local/bin/harness commits service --apply",
    "commits_service_on": "The service still runs, so its file stays. See `systemctl --user status harness-commits`.",
    "no_scheduler": "It needs systemd for this user, and that did not answer. What an agent commits goes without it.",
}


def _service(args: argparse.Namespace) -> int:
    try:
        if args.remove:
            there = shared_service.remove()
            print("The service is off and removed." if there else "No service.")
        elif args.apply:
            shared_service.apply()
            print("The service is on. Commits from a shell go by themselves now.")
        else:
            at = user_timer.folder() / shared_service.UNIT
            print(f"# {at}\n{shared_service.unit()}")
            print(
                "Nothing was changed. Add --apply to write this file and switch it on."
            )
    except HarnessError as exc:
        if exc.code not in _MESSAGES:
            raise
        print(f"{exc.code}: {_MESSAGES[exc.code]}", file=sys.stderr)
        return 1
    return 0


def _by_itself() -> str:
    """Whether commits from a shell are seen as well, and what changes that where something can."""
    said = "What a person commits in a shell goes only once an agent works on this machine."
    if not shutil.which("systemctl"):
        return said
    with suppress(HarnessError):
        if shared_service.state() == "on":
            return ""
        return f"{said} `harness commits service --apply` changes that."
    return ""


def run(argv: Sequence[str]) -> int:
    config = paths.resolve()
    if [*argv] == ["take"]:
        return shared_take.take(config)
    if [*argv] == ["give"]:
        return shared_give.give(config)
    if [*argv] == ["notes"]:
        from harness_core import shared_notes

        return shared_notes.give(config)
    if [*argv] == ["secret"]:
        return shared.hold(config)
    if [*argv] == ["stay"]:
        shared_send.reader(stays=True)
        return 0
    parser = argparse.ArgumentParser(prog="harness commits", description=__doc__)
    does = ["status", "send", "service"]
    parser.add_argument("do", nargs="?", choices=does, default="status")
    parser.add_argument("--json", action="store_true")
    how = parser.add_mutually_exclusive_group()
    how.add_argument("--apply", action="store_true", help="service: switch it on")
    how.add_argument("--remove", action="store_true", help="service: switch it off")
    args = parser.parse_args(argv)
    if (args.apply or args.remove) and args.do != "service":
        parser.error("--apply and --remove belong to `harness commits service`")
    if args.do == "service":
        return _service(args)
    place = shared.place(config)
    if place and place.here or not place and shared_take.lies(config):
        return _place(config, args.json)
    if not place:
        print(_NOT_SET)
        return 1
    if not neighbours.name_here(config.state):
        # It can be the place itself, so nothing is said of where its commits go.
        print(f"The commits of all machines go to {place.name}. Now {shared.NO_NAME}.")
        return 1
    if args.do == "send":
        rows = shared_send.now(config, place)
    else:
        rows = shared.kept(config, "sent.json")
    if args.json:
        print(json.dumps({"place": place.name, "repositories": rows}))
    else:
        print(_show(config, place, rows))
    bad = any(map(_bad, rows.values()))
    bad = bad or bool(shared_send.trouble(config.state))
    return 1 if bad else 0
