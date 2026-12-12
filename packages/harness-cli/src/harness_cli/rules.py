"""Opt-in team instructions and the shared read-only setup report."""

import os
from collections.abc import Sequence
from pathlib import Path

from harness_core import paths, rules
from harness_core.errors import HarnessError
from harness_core.rules.publish import publish, staging

from . import skills
from .discovery import Agent, InvalidAgentHome, locations
from .probes import Check

OFFER = "Read them with uv run harness rules show. If you agree, run uv run harness rules add."
CONSENT = (
    "From now on harness onboard keeps this block up to date and tells you when it does. "
    "harness rules remove takes it out."
)
DIFF = "Run uv run harness rules show and compare the marked lines in your editor."
ISSUES = {
    "damaged": (
        "The markers are damaged or repeated.",
        "Review the markers by hand. " + DIFF,
    ),
    "hidden": (
        "AGENTS.override.md hides this file.",
        "Review the override before adding rules.",
    ),
    "newer": (
        "The installed version is newer.",
        "Run git pull in your chosen checkout.",
    ),
    "different": ("This version comes from another copy of the repository.", DIFF),
    "encoding": (
        "The file is not plain UTF-8 text with LF or CRLF line breaks.",
        "Review its encoding in your editor.",
    ),
    "include": (
        "An import could duplicate or expand the rules.",
        "Check the imported instructions by hand.",
    ),
    "shared": ("Shared instructions may already be present.", DIFF),
    "large": (
        "The proposed file is too large.",
        "Shorten the file before adding rules.",
    ),
    "unsafe": (
        "This is not a regular file owned by you.",
        "Check the file type and owner.",
    ),
    "unreadable": (
        "Could not read the file safely.",
        "Check permissions and the folders leading to it.",
    ),
}


def _check(agent: Agent, plan: rules.Plan, action: str) -> Check:
    state = plan.state
    label = agent.provider + " team rules"
    code = "rules." + state
    explicit = action in ("add", "remove")
    detail = " " + plan.detail if plan.detail else ""
    if state == "current":
        return Check("rules", code, "ok", f"{label} are in place.{detail}")
    if state == "absent":
        return Check("rules", code, "you", agent.provider, note=True)
    if state == "link":
        return Check(
            "rules",
            code,
            "unknown",
            f"{label} were not checked because the file is a link.",
            DIFF,
            not explicit,
        )
    if state == "edited":
        return Check(
            "rules",
            code,
            "you",
            f"{label} were changed by hand and left alone.{detail}",
            DIFF,
            not explicit,
        )
    if state in ISSUES:
        message, step = ISSUES[state]
        return Check(
            "rules",
            code,
            "unknown" if state == "unreadable" else "you",
            f"{label}. {message}{detail}",
            step,
        )
    if state == "missing" and action == "remove":
        return Check("rules", code, "ok", f"{label} are absent.")
    if plan.manual:
        return Check(
            "rules",
            "rules.manual",
            "you",
            f"{label} left alone because of {plan.manual}.",
            DIFF,
            state == "missing" and not explicit,
        )
    if state == "older":
        return Check(
            "rules",
            code,
            "fix",
            f"{label} are out of date.{detail}",
            "Run uv run harness onboard to update them.",
        )
    if state == "remove":
        return Check("rules", code, "ok", f"{label} can be removed.")
    return Check(
        "rules", code, "you", f"{label} have not been added.{detail}", OFFER, True
    )


def _preview(agent: Agent, plan: rules.Plan, remove: bool) -> None:
    path = agent.instructions
    home = Path.home()
    label = (
        "~/" + str(path.relative_to(home)) if path.is_relative_to(home) else str(path)
    )
    print(f"{agent.provider} {label!r}")
    if plan.span:
        print(f"  Existing block on lines {plan.span[0]}–{plan.span[1]}.")
    if plan.manual or plan.state not in ("missing", "older", "remove"):
        print("  No automatic change.")
        return
    if plan.after is not None or plan.state == "remove":
        print(f"  {len(plan.before or b'')} bytes before, {plan.size} bytes after.")
    if plan.state == "remove":
        print(
            "  Remove the file created for this block."
            if plan.after is None
            else "  Remove only the marked block."
        )
    elif plan.block and not remove:
        if plan.before is None:
            print("  Create this file.")
        elif plan.state == "missing":
            print(
                "  Append after a new line break."
                if b"v1 join " in plan.block.splitlines()[0]
                else "  Append to the end."
            )
        elif plan.state == "older":
            print("  Replace the existing marked block.")
        if plan.detail:
            print("  " + plan.detail)
        print(plan.block.decode(), end="")


def _visit(
    root: Path | None,
    team: rules.Team | None,
    agent: Agent,
    action: str,
    changes: list[str],
    dry: bool,
    destinations: frozenset[Path],
) -> Check:
    path = agent.instructions
    remove = action == "remove"
    plan = rules.inspect(path, team, remove=remove, destinations=destinations)
    if plan.state != "absent" and (dry or action == "show"):
        _preview(agent, plan, remove)
    item = _check(agent, plan, action)
    write = (
        action == "add"
        and plan.state == "missing"
        or action in ("add", "onboard")
        and plan.state == "older"
        or remove
        and plan.state == "remove"
    )
    leftover = os.path.lexists(staging(path))
    if leftover and (
        dry
        or action in ("show", "status", "doctor")
        or plan.manual
        or plan.state not in ("missing", "current", "older", "remove")
    ):
        return Check(
            "rules",
            "rules.pending",
            "unknown",
            f"An earlier write for {agent.provider} needs checking.",
            f"Look in {staging(path).name} beside {path.name}. Check the file before retrying.",
        )
    if (
        dry
        or action not in ("add", "onboard", "remove")
        or plan.manual
        or not (write or leftover)
    ):
        return item
    try:
        publish(path, plan, root, team, remove=remove, write=write)
    except OSError, HarnessError, ValueError:
        return Check(
            "rules",
            "rules.write",
            "unknown",
            f"Could not finish saving team rules for {agent.provider}.",
            f"Check permissions and recent edits. Review {staging(path).name} beside {path.name} if present, then run uv run harness rules status.",
        )
    if write:
        if remove:
            changes.append(f"Team rules removed from {agent.provider}.")
        else:
            assert team
            if plan.state == "missing":
                changes.append(
                    f"Team rules version {team.version} added to {agent.provider}."
                )
            else:
                changes.append(
                    f"Team rules updated to version {team.version} in {agent.provider}."
                )
        item = _check(
            agent,
            rules.inspect(path, team, remove=remove, destinations=destinations),
            action,
        )
    return item


def checks(
    root: Path | None,
    agents: list[Agent],
    action: str,
    changes: list[str],
    *,
    dry: bool = False,
) -> list[Check]:
    try:
        team = rules.source(root) if root and action != "remove" else None
    except OSError, HarnessError, ValueError:
        return [
            Check(
                "rules",
                "rules.failed",
                "unknown",
                "Could not read a valid team/agents.md.",
                "Check the version line and UTF-8 text in the checkout.",
            )
        ]
    if not team and action != "remove":
        if action in ("show", "add", "status"):
            print("This repository has no team rules yet.")
        return []
    if action in ("show", "add"):
        print(CONSENT)
    if action == "show" or action == "add" and dry:
        assert team
        print("Team block for manual placement")
        print(team.block().decode(), end="")
    destinations = frozenset(
        a.instructions for a in agents if a.instructions.parent.is_dir()
    )
    items = [
        _visit(root, team, agent, action, changes, dry, destinations)
        for agent in agents
    ]
    absent = [item.message for item in items if item.code == "rules.absent"]
    if absent and action == "status":
        print("Not set up here: " + ", ".join(absent) + ".")
    return [item for item in items if item.code != "rules.absent"]


def run(argv: Sequence[str]) -> int:
    usage = "Usage: uv run harness rules {show,status,add,remove} [--dry-run]"
    args = list(argv)
    if args in (["--help"], ["-h"]):
        print(usage)
        return 0
    dry = "--dry-run" in args
    if dry:
        args.remove("--dry-run")
    if (
        len(args) != 1
        or args[0] not in ("show", "status", "add", "remove")
        or dry
        and args[0] not in ("add", "remove")
    ):
        print(usage)
        return 2
    action = args[0]
    changes: list[str] = []
    try:
        root = skills.checkout(None) if action != "remove" else None
        items = checks(root, locations(paths.resolve().home), action, changes, dry=dry)
    except InvalidAgentHome as error:
        print(error.hint)
        return 1
    except (OSError, HarnessError) as error:
        if isinstance(error, HarnessError) and error.code == "skill_checkout_missing":
            print(
                "No harness checkout found. Open the agent-harness folder and try again."
            )
        else:
            print("Check the harness checkout and permissions on your agent folders.")
        return 1
    if not items:
        return 0
    if action in ("add", "remove") and not dry:
        print("\n".join(changes) or "No changes.")
    for item in items:
        print(f"[{item.state}] {item.message} {item.next}".rstrip())
    if any(item.code == "rules.failed" for item in items):
        return 1
    if action == "show":
        return 0
    return (
        3
        if any(
            not c.note and c.state != "ok" and not (dry and c.state == "fix")
            for c in items
        )
        else 0
    )
