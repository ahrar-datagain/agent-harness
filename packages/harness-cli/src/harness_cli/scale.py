"""Manage opt-in scale reminders separately from Git interception and skill installation."""

import argparse
import os
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from harness_core import files, paths, scale
from harness_core.guard import codex, settings
from harness_core.rules.publish import check_staging, staging

from .discovery import agent_home, locations
from .guard import AGENTS, PROBLEMS

MARKER = "agent-harness-scale-v1"
START = "import sys; sys.path.append(sys.argv[1]); from harness_core.scale import hook; hook()"


def entry(
    event: str, root: Path, is_codex: bool, acp: bool = False
) -> settings.Registration:
    marker = f"{MARKER}-{event}"
    argv = [
        sys.executable,
        "-I",
        "-S",
        "-B",
        "-c",
        START,
        str(Path(scale.__file__).resolve().parents[1]),
        event,
        str(root),
    ]
    if acp:
        argv.append("acp")
    if not all(s.isprintable() for s in argv):
        raise ValueError
    command = f"# {marker}\nexec " + shlex.join(argv)
    handler = {"type": "command", "command": command, "timeout": 5}
    # ACP uses direct command arrays for lifecycle events, matcher groups for tools.
    spec: dict[str, Any] = (
        handler if acp and event != "PostToolUse" else {"hooks": [handler]}
    )
    if event == "PostToolUse":
        spec["matcher"] = "^apply_patch$" if is_codex else "^(Edit|MultiEdit|Write)$"
        if acp:
            spec["matcher"] = "^(write_file|edit_file)$"
    return settings.Registration(
        event,
        (MARKER, "from harness_core.scale import hook"),
        spec,
        marker if acp else "hooks",
    )


def for_home(
    config: paths.HarnessPaths, path: Path, action: str, dry: bool, *, acp: bool = False
) -> bool:
    root = config.state / "scale"
    is_codex = not acp and path.name == "hooks.json"
    remove = action == "remove"
    preview = action == "show" or dry
    events = scale.ACP_EVENTS if acp else scale.EVENTS
    order = tuple(reversed(events)) if remove else events

    def plan(event: str) -> settings.Change:
        spec = entry(event, root, is_codex, acp)
        return settings.plan(path, root / event, remove=remove, registration=spec)

    # Refuse a foreign edit in any group before making the first change.
    changes = {ev: plan(ev) for ev in order}
    if os.path.lexists(staging(path)):
        first = next((ev for ev, c in changes.items() if c.planned_stage), None)
        if not first:
            raise settings.Edited
        stage = changes[first].planned_stage
        assert stage
        check_staging(staging(path), stage)
        order = (first, *(ev for ev in order if ev != first))
    if not remove and any(c.disabled or c.status == "moved" for c in changes.values()):
        print("Hooks disabled or moved. Review these settings before continuing.")
        return False
    if preview:
        for ev, change in changes.items():
            label = (
                ("would remove" if remove else "would register")
                if change.before != change.after
                else "unchanged"
            )
            if label == "unchanged" and change.receipt and not change.planned_stage:
                label = "would refresh ownership receipt only"
            print(ev, label)
            if not remove:
                spec = entry(ev, root, is_codex, acp)
                print(settings.compact({spec.container: {ev: [spec.entry]}}))
        return True
    if action in ("add", "remove"):
        for ev in order:
            change = plan(ev)
            if (
                change.before != change.after
                or change.planned_stage
                or change.receipt
                or change.forget
            ):
                config.ensure_state_dir(change.state)
                change.save()
    if remove:
        print("Removed or absent.")
        return True
    if any((c := plan(ev)).status != "current" or c.planned_stage for ev in order):
        print("Missing, changed or interrupted. Inspect harness scale show.")
        return False
    if not is_codex:
        print(
            "Three entries registered. Requires a session loading these user settings."
        )
        return True
    listing = codex.listing(path.parent)
    if listing.get("errors") or listing.get("disabled"):
        print("Codex reported a configuration error or disabled hooks.")
        return False
    rows = [row for row in listing["hooks"] if MARKER in (row.get("command") or "")]
    ready = len(rows) == len(order)
    for ev in order:
        spec = entry(ev, root, True).entry
        matches = [
            row for row in rows if row.get("command") == spec["hooks"][0]["command"]
        ]
        valid = False
        if len(matches) == 1:
            row = matches[0]
            valid = (
                row.get("source") == "user"
                and path.samefile(row["sourcePath"])
                and row.get("handlerType") == "command"
                and row.get("async") is False
                and row.get("enabled") is True
                and row.get("eventName") == ev[0].lower() + ev[1:]
                and (row.get("matcher") or "") == spec.get("matcher", "")
                and row.get("trustStatus") == "trusted"
            )
        ready &= valid
        status = "not verified"
        if valid:
            status = "enabled and trusted"
        elif len(matches) == 1 and matches[0].get("trustStatus") in (
            "untrusted",
            "modified",
        ):
            status = "requires trust review"
        print(ev, status)
    if not ready:
        print(
            "Inspect only agent-harness-scale entries in Codex /hooks. Trust is never granted by setup."
        )
    return ready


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
    good = True
    visited = False
    for name, var, file, binary in AGENTS:
        if opts.agent and opts.agent != binary:
            continue
        print(name)
        try:
            path = agent_home(config.home, var) / file
            if not os.path.lexists(path.parent):
                print("No agent home.")
                continue
            visited = True
            good &= for_home(config, path, opts.action, getattr(opts, "dry_run", False))
        except PROBLEMS:
            print(
                "Incomplete. Check agent settings, ownership, previous edits and the provider CLI."
            )
            good = False
    if opts.agent in (None, "antigravity"):
        try:
            for profile in locations(config.home):
                if not profile.provider.startswith("T3 Antigravity "):
                    continue
                dest = profile.skills_dir.parent / "hooks.json"
                if dest.parent.is_dir():
                    visited = True
                    print(profile.provider)
                    good &= for_home(
                        config,
                        dest,
                        opts.action,
                        getattr(opts, "dry_run", False),
                        acp=True,
                    )
        except PROBLEMS:
            print(
                "Incomplete. Check T3 Antigravity profile ownership and named hook entries."
            )
            good = False
    return 0 if good and visited else 3
