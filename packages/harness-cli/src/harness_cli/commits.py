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
    machines,
    neighbours,
    paths,
    screen,
    shared,
    shared_give,
    shared_send,
    shared_service,
    shared_take,
    shared_tidy,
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
    tidied = shared.kept(config, shared_tidy.KEPT)
    if as_json:
        print(json.dumps({"here": found, "tidied": tidied}))
        return 0
    print("The commits of all machines come here.")
    now, before = time.time(), 0
    for at, of in sorted(found.items()):
        print(f"  {at}")
        for machine, count in sorted(of.items()):
            heads = count[shared.HEADS]
            text = f"    from {machine}: {heads} branch{'es' * (heads != 1)}"
            if count[shared.OPEN]:
                text += f", {count[shared.OPEN]} with open work"
            if old := count[shared.BEFORE]:
                before += old
                text += f", {_states(old)}"
                if since := count["since"]:
                    text += f", the first {neighbours.since(now - since)} ago"
            print(text)
        names = sum(n for count in of.values() for key, n in count.items() if key != "since")  # fmt: skip
        if names > shared_tidy.MANY:
            print(
                f"    These are {names:,} names. From about {shared_tidy.MANY:,} on they slow Git down here."
            )
    if not found:
        print("Nothing has come yet.")
        return 0
    if before:
        print(
            "A state from before is what a branch had until somebody rewrote or deleted it. It stays, so that no commit is "
            "lost, and it costs nothing. `harness radar who --commit NUMBER` finds it."
        )
    live = {str(main) for main in shared.repositories(config).values()}
    rows = tidied.get("repos", {}).items()
    print(_tidied({at: row for at, row in rows if at in live}, now))
    return 0


def _states(count: int) -> str:
    return f"{count} state{'s' * (count != 1)} from before"


def _tidied(repos: dict[str, dict[str, Any]], now: float) -> str:
    """What was done with the names last, for a person."""
    if not repos:
        return "At night the names are put together, so that Git stays fast. That has not been done yet."
    last = max(row.get("at", 0) for row in repos.values())
    out = "The names could not be put together yet."
    if last:
        out = f"The names were last put together {neighbours.since(now - last)} ago, so that Git stays fast."
    # Of that night only. What was not reached in it has an older one.
    night = 3600 * len(shared_tidy.NIGHT)
    of_it = {
        at: row["went"]
        for at, row in repos.items()
        if row.get("went") and last - row.get("at", 0) < night
    }
    if count := sum(map(len, of_it.values())):
        at, one = min(of_it), count == 1
        out += (
            f" {_states(count)} went then, because {'its commit also lies' if one else 'their commits also lie'} in a "
            f"branch, in a later state or on the published line. No commit went. {'It' if one else 'One of them'} was "
            f"{screen.name(min(of_it[at]))} in {at}."
        )
    if bad := {at: row["why"] for at, row in repos.items() if row.get("why")}:
        at = min(bad)
        why = _WHY.get(bad[at], "Git or the disk refused it")
        out += (
            f" In {len(bad)} of {len(repos)} repositories the last try failed, such as {at}: {why}. No name went "
            "there, and the next night tries again."
        )
    return out


_WHY = {
    shared_tidy.UNSURE: "a name there can't be read",
    "state_lock_busy": "others were at work in it",
}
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
        return shared_take.take(config, shared_tidy.begins)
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
    place, copy = shared.place(config), shared.place(config, machines.COPY)
    if args.do == "status" or not copy:
        if place and place.here or not place and shared_take.lies(config):
            code = _place(config, args.json)
            if copy and not args.json:
                print(_show(config, copy, shared.kept(config, "sent.json")))
            return code
    place = place or copy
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
