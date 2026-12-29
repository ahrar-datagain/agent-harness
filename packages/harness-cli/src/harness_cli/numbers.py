"""`harness numbers`: whether each project gets better, in four numbers, and which version of the harness made one worse."""

import argparse
import json
import os
import sys
import time
from collections.abc import Sequence

from harness_core import paths, screen

_HELD = "This machine is held right now, so nothing was counted. The timer tries it again in 20 minutes."
_EXAMPLES = """\
  harness numbers                                 this week against the week before, for all projects of all machines
  harness numbers --project shop --json           one project as data, with each of its days
  harness numbers why                             what has got worse, the versions that can have done it, three examples
  harness numbers did repaired "smaller changes"  somebody has acted on a number, so it stays
  harness numbers count                           count the days that are over now (each night does it)
"""


def run(argv: Sequence[str]) -> int:
    from harness_core.numbers import table

    parser = argparse.ArgumentParser(prog="harness numbers", description=__doc__, epilog=_EXAMPLES, formatter_class=argparse.RawDescriptionHelpFormatter)  # fmt: skip
    parser.add_argument("--project", default="", help="only the projects whose name has this in it")  # fmt: skip
    parser.add_argument("--json", action="store_true")
    commands = parser.add_subparsers(dest="what", metavar="COMMAND")
    count = commands.add_parser("count", help="count the days that are over on this machine")  # fmt: skip
    count.add_argument("--gives-way", action="store_true", help="for the timer: not while this machine is held")  # fmt: skip
    commands.add_parser("why", help="what has got worse, since which version, and three examples")  # fmt: skip
    did = commands.add_parser("did", help="note what was done because of a number")
    did.add_argument("number", choices=[*table.KINDS])
    did.add_argument("text", metavar="WHAT")
    args = parser.parse_args(argv)
    config = paths.resolve()
    match args.what:
        case "count":
            return _count(config, args.gives_way)
        case "why":
            return _why(config)
        case "did":
            return _did(config, args.number, args.text)
        case _:
            return _table(config, args.project, args.json)


def _table(config: paths.HarnessPaths, project: str, as_json: bool) -> int:
    from harness_core.numbers import table

    found = table.data(config)
    if project:
        found["projects"] = [one for one in found["projects"] if project.casefold() in one["project"].casefold()]  # fmt: skip
        found["little"] = [one for one in found["little"] if project.casefold() in one.casefold()]  # fmt: skip
        found["little_began"] = [one for one in found["little_began"] if project.casefold() in one["project"].casefold()]  # fmt: skip
        if not found["projects"] and not found["little"]:
            print(f"No project here has {screen.name(project)} in its name.", file=sys.stderr)  # fmt: skip
            return 1
    print(json.dumps(screen.data(found), ensure_ascii=False) if as_json else table.text(found))  # fmt: skip
    return 0


def _count(config: paths.HarnessPaths, gives_way: bool) -> int:
    """It fails if it has counted nothing: whoever watches the timers hears of that (`late`)."""
    from harness_core import room
    from harness_core.numbers import night

    if gives_way and room.paused(config):
        print(_HELD, file=sys.stderr)
        return os.EX_TEMPFAIL
    said, trouble, good = night.run(config)
    print("\n".join(said))
    for one in trouble:
        print(screen.line(one), file=sys.stderr)
    return 0 if good else 1


def _why(config: paths.HarnessPaths) -> int:
    from harness_core.numbers import alarm, table

    found = alarm.rings(table.everywhere(config, time.time()))
    if not found:
        print("Nothing was worse than before on its two newest days, or somebody has done something about it since.")  # fmt: skip
    # harness: allow-loop-io one question to Git for each number that got worse
    print("\n\n".join(alarm.why(config, one) for one in found))
    return 0


def _did(config: paths.HarnessPaths, number: str, text: str) -> int:
    from harness_core.numbers import days, table

    if not (what := " ".join(text.split())) or len(what) > 200:
        print("Say what was done, in at most 200 letters.", file=sys.stderr)
        return 2
    days.did(config, number, what, time.time())
    print(f"Noted for: {table.KINDS[number].title}. It stays for {table.GOES} more days.")  # fmt: skip
    return 0
