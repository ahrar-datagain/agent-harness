import argparse
from collections.abc import Sequence
from pathlib import Path

from harness_core import files, paths, scale
from harness_core.guard import settings
from harness_core.guard.settings import PROBLEMS

from . import review_hooks


def entry(
    event: str, root: Path, is_codex: bool, acp: bool = False
) -> settings.Registration:
    return review_hooks.entry("scale", event, root, is_codex, acp)


def run(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness scale",
        description="Manage scale reminders separately from Git interception and skill installation.",
    )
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
        slots = scale.locations(config.state / "scale")
        if not slots:
            print("Unknown session. Use the original agent context.")
            return 3
        try:
            records = {
                slot: scale.unpack(files.read_state(slot)) for slot in sorted(slots)
            }
            if opts.action == "acknowledge":
                (slot,) = [
                    path
                    for path, (_, ticket) in records.items()
                    if ticket and ticket == opts.ticket
                ]
                scale.acknowledge(slot, opts.ticket)
                print(
                    "Closed the reminders only. No evidence or release status changed."
                )
            else:
                for topics, ticket in records.values():
                    if not topics:
                        continue
                    print(scale.describe(topics))
                    print(
                        "After review, close these reminders with harness scale acknowledge",
                        ticket,
                    )
                if any(topics for topics, _ in records.values()):
                    return 3
                print("No pending reminders. This does not establish coverage.")
            return 0
        except PROBLEMS:
            print(
                "Cannot read or acknowledge this version. Check session state and the latest ticket."
            )
            return 3
    return review_hooks.manage("scale", entry, opts, config)
