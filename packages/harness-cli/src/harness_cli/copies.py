"""`harness copies`: this machine's unfinished work as text that anyone can open, and what of it is missing there."""

import argparse
import json
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from harness_core import copies, copies_text, paths
from harness_core.errors import HarnessError

_HINTS = {
    "copies_folder_in_repository": "This folder lies in a Git repository. The copy holds work of all projects, so it lies beside them. "
    "Name another folder with --to.",
    "copies_folder_not_empty": "This folder holds other things. Name a new or an empty one with --to.",
    "copies_folder_has_link": "A part of this copy is only a link to another place. Nothing was changed. Take the link away, or name "
    "a new folder with --to.",
    "copies_form_changed": "This copy has the form of another version of the harness. Nothing was changed. Use that version, or "
    "name a new folder with --to.",
    "copies_commit_unknown": "None of these projects has this commit. `--at-server none` stands alone.",
    "copies_project_unknown": "No project here has this name. Give a folder of it, or the end of its name as the list shows it.",
    "state_lock_busy": "Another run is at work.",
}


def run(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="harness copies", description=__doc__, allow_abbrev=False
    )
    what = parser.add_subparsers(dest="what", required=True)
    write = what.add_parser(
        "write",
        allow_abbrev=False,
        help="bring the copy up to date. It ends with 1 if somebody has to look at something",
    )
    write.add_argument(
        "project",
        nargs="*",
        help="a folder or a name, if it is not for all projects that T3 knows here",
    )
    write.add_argument(
        "--at-server",
        action="append",
        default=[],
        metavar="COMMIT",
        help="a commit that is at the server, for a machine that does not know the server. It counts until the server itself says "
        "something later. Repeat for more. `none` takes back what was said",
    )
    write.add_argument(
        "--ask",
        action="append",
        default=[],
        metavar="PROJECT",
        help="ask the server of this project where its lines stand, if this machine may do that. `all` asks for each. Nothing "
        "is fetched. Repeat for more",
    )
    status = what.add_parser(
        "status", allow_abbrev=False, help="how old the copy is, and what is missing"
    )
    for one in (write, status):
        one.add_argument(
            "--to", type=Path, metavar="FOLDER", help="a copy in another folder"
        )
        one.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    config = paths.resolve()
    try:
        if args.what == "write":
            root, state = copies.write(
                config, args.project, args.to, args.at_server, args.ask
            )
        else:
            root, state = copies.look(config, args.to)
    except HarnessError as exc:
        if exc.code not in _HINTS:
            raise
        print(_HINTS[exc.code], file=sys.stderr)
        return 1
    if not state:
        print(f"There is no copy in {root} yet. Start one: harness copies write")
        return 1
    left = copies_text.lacking(state)
    if args.json:
        short = {name: copies_text.counted(its) for name, its in left.items()}
        said = {"folder": str(root), "at": state["at"], "missing": short}
        print(json.dumps(said, ensure_ascii=False))
        return int(bool(left))
    days = int((time.time() - state["at"]) / 86_400)
    if days > 1:
        print(f"This copy is {days} days old.")
    print(copies_text.summary(state))
    print(f"Read it: {root / copies_text.LIST}")
    return int(bool(left))
