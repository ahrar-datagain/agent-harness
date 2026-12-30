import argparse
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

from harness_core import paths

from .discovery import locations


class Destination(NamedTuple):
    provider: str
    path: Path
    name: str


def destinations(config: paths.HarnessPaths) -> list[Destination]:
    found: list[Destination] = []
    for agent in locations(config.home):
        directory = agent.instructions.parent
        if agent.provider == "Codex":
            provider, path = "codex", directory / "hooks.json"
        elif agent.provider == "Claude Code":
            provider, path = "claude", directory / "settings.json"
        else:
            provider, path = "antigravity", directory / "config/hooks.json"
        if path.parent.is_dir():
            found.append(Destination(provider, path, agent.provider))
    return found


def run(argv: Sequence[str]) -> int:
    from functools import partial

    from . import review_hooks

    parser = argparse.ArgumentParser(
        prog="harness hooks",
        description="Inspect or register the shell check for discarded work, and find the settings of each agent profile.",
    )
    modes = parser.add_subparsers(dest="family", required=True)
    loss = modes.add_parser("loss", help="Inspect or register the separate shell check for discarded work.")
    loss.add_argument(
        "action",
        choices=("show", "status", "add", "remove"),
        help="status checks registration. Before release, test a read, a warning and a refusal in a throwaway shared checkout through each provider.",
    )
    loss.add_argument("--agent", choices=("claude", "codex", "antigravity"))
    loss.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.dry_run and args.action not in ("add", "remove"):
        parser.error("--dry-run applies to add and remove")
    return review_hooks.manage("loss", partial(review_hooks.entry, "loss"), args, paths.resolve())
