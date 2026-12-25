"""Opt-in team instructions and the shared read-only setup report."""

import os
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from harness_core import paths, rules
from harness_core.errors import HarnessError
from harness_core.rules.publish import publish, staging

from . import skills
from .discovery import Agent, InvalidAgentHome, locations
from .probes import Check

OFFER = "Read them with uv run harness rules show. If you agree, run uv run harness rules add."
CONSENT = (
    "From now on harness onboard and harness doctor --fix keep this block up to date and tell you when they do. "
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
    if state == "unreadable":
        return Check(
            "rules",
            code,
            "unknown",
            f"{label}. Could not read {plan.detail or agent.instructions.name} safely.",
            "Check the link, permissions and UTF-8 encoding.",
        )
    if state == "shared" and not plan.detail and action in ("doctor", "onboard"):
        return Check(
            "rules",
            code,
            "ok",
            f"{label} are managed by shared rules.",
            note=True,
        )
    if state in ISSUES:
        message, step = ISSUES[state]
        return Check(
            "rules",
            code,
            "you",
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


def _preview(
    agent: Agent, plan: rules.Plan, item: Check, blocks: dict[bytes, int] | None
) -> Check:
    path = agent.instructions
    home = Path.home()
    label = (
        "~/" + str(path.relative_to(home)) if path.is_relative_to(home) else str(path)
    )
    parts = [f"{agent.provider} {label!r}"]
    if plan.span:
        parts.append(f"Existing block on lines {plan.span[0]}–{plan.span[1]}.")
    sizes = f"{len(plan.before or b'')} bytes before, {plan.size} bytes after."
    if blocks is None:  # Removal preview
        print("\n  ".join(parts))
        if item.code == "rules.remove":
            print("  " + sizes)
            print(
                "  Remove the file created for this block."
                if plan.after is None
                else "  Remove only the marked block."
            )
        elif plan.state != "missing" or plan.manual:
            print("  No automatic change.")
        return item
    if item.code in ("rules.missing", "rules.older"):
        if plan.state == "older":
            parts.append("The marked block will be replaced.")
        elif plan.before is None:
            parts.append("This file will be created.")
        elif plan.block.startswith(rules.START + b"v1 join "):
            parts.append("The rules will be added at the end after a new line break.")
        else:
            parts.append("The rules will be added at the end.")
        parts.append(sizes)
        if plan.detail:
            parts.append(plan.detail)
    else:
        parts.append(
            item.message.replace(agent.provider + " team rules", "Team rules", 1)
        )
        if plan.before is not None:
            parts.append(f"{len(plan.before)} bytes unchanged.")
        if (
            item.code in ("rules.manual", "rules.edited", "rules.different")
            and plan.block
        ):
            number = blocks.setdefault(plan.block, len(blocks) + 1)
            parts.append(f"For manual placement use block {number} above.")
            if plan.detail and item.code == "rules.manual":
                parts.append(plan.detail)
        if step := item.next.removesuffix(DIFF).strip():
            parts.append(step)
    if path.name == "GEMINI.md" and not any(
        rules.ANTIGRAVITY_NOTE in part for part in parts
    ):
        parts.append(rules.ANTIGRAVITY_NOTE)
    return replace(item, message=parts[0] + "\n  " + " ".join(parts[1:]), next="")


def _visit(
    root: Path | None,
    team: rules.Team | None,
    agent: Agent,
    action: str,
    changes: list[str],
    dry: bool,
    destinations: frozenset[Path],
    blocks: dict[bytes, int] | None,
) -> Check:
    path = agent.instructions
    remove = action == "remove"
    plan = rules.inspect(path, team, remove=remove, destinations=destinations)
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
        item = Check(
            "rules",
            "rules.pending",
            "unknown",
            f"An earlier write for {agent.provider} needs checking.",
            f"Look in {staging(path).name} beside {path.name}. Check the file before retrying.",
        )
        if not (dry or action == "show"):
            return item
    if dry or action == "show":
        return item if plan.state == "absent" else _preview(agent, plan, item, blocks)
    if (
        action not in ("add", "onboard", "remove")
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
    blocks: dict[bytes, int] | None = (
        {} if action == "show" or action == "add" and dry else None
    )
    destinations = frozenset(
        a.instructions for a in agents if a.instructions.parent.is_dir()
    )
    if action in ("show", "add") and destinations:
        print(CONSENT)
    items = [
        _visit(root, team, agent, action, changes, dry, destinations, blocks)
        for agent in agents
    ]
    if blocks is not None:
        assert team
        if not blocks:
            print("\n" + team.body.decode(), end="")
        for block, number in blocks.items():
            print(f"\nManual block {number}")
            print(block.decode(), end="")
    absent = [item.message for item in items if item.code == "rules.absent"]
    if absent and action in ("show", "status", "add", "remove"):
        print("Not set up here: " + ", ".join(absent) + ".")
        if len(absent) == len(items):
            if dry or action != "add":
                print("No changes.")
            if action in ("show", "add"):
                return [
                    Check(
                        "rules",
                        "rules.no_agents",
                        "you",
                        "Open your agent once, then run uv run harness rules add.",
                    )
                ]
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
        if (
            action == "show" or action == "add" and dry
        ) and item.code != "rules.failed":
            print("\n" + item.message)
        else:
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
