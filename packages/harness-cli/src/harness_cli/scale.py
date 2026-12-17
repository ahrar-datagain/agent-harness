"""Manage opt-in scale reminders separately from Git interception and skill installation."""

import argparse
from collections.abc import Sequence
from pathlib import Path

from harness_core import files, paths, scale
from harness_core.guard import settings

from . import review_hooks
from .guard import PROBLEMS


def entry(
    event: str, root: Path, is_codex: bool, acp: bool = False
) -> settings.Registration:
    return review_hooks.entry("scale", event, root, is_codex, acp)


def run(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(prog="harness scale", description=__doc__)
    modes = cli.add_subparsers(dest="action", required=True)
    for name in ("show", "add", "status", "remove"):
        sub = modes.add_parser(name)
        sub.add_argument("--agent", choices=("claude", "codex", "antigravity"))
        if name in ("add", "remove"):
            sub.add_argument("--dry-run", action="store_true")
    modes.add_parser("pending")
    ack = modes.add_parser("acknowledge")
    ack.add_argument("ticket")
    opts = cli.parse_args(argv)
    config = paths.resolve()
    if opts.action in ("pending", "acknowledge"):
        slot = scale.location(config.state / "scale")
        if not slot:
            print("Unknown session. Use the original agent context.")
            return 3
        try:
            if opts.action == "acknowledge":
                scale.acknowledge(slot, opts.ticket)
                print(
                    "Closed the reminders only. No evidence or release status changed."
                )
            else:
                topics, ticket = scale.unpack(files.read_state(slot))
                if topics:
                    print(scale.describe(topics))
                    print(
                        "After review, close these reminders with harness scale acknowledge",
                        ticket,
                    )
                    return 3
                print("No pending reminders. This does not establish coverage.")
            return 0
        except PROBLEMS:
            print(
                "Cannot read or acknowledge this version. Check session state and the latest ticket."
            )
            return 3
    return review_hooks.manage("scale", entry, opts, config)
