"""Install owned workflow hooks while preserving unrelated handlers and provider trust."""

import argparse
import os
import shlex
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from harness_core import paths, radar, scale
from harness_core.guard import codex, settings

from .discovery import agent_home, locations
from .guard import AGENTS, PROBLEMS, recovery_order

Feature = Literal["scale", "ux", "radar"]
Builder = Callable[[str, Path, bool, bool], settings.Registration]
_MODULES: dict[Feature, str] = {
    "scale": "harness_core.scale",
    "ux": "harness_core.ux.hooks",
    "radar": "harness_core.radar",
}


def marker_name(feature: Feature) -> str:
    return f"agent-harness-{feature}-v1"


def entry(
    feature: Feature, event: str, root: Path, is_codex: bool, acp: bool = False
) -> settings.Registration:
    marker = f"{marker_name(feature)}-{event}"
    module = _MODULES[feature]
    load = f"from {module} import hook"
    start = f"import sys; sys.path.append(sys.argv[1]); {load}; hook()"
    argv = [
        sys.executable,
        "-I",
        "-S",
        "-B",
        "-c",
        start,
        str(Path(scale.__file__).resolve().parents[1]),
        event,
        str(root),
    ]
    if acp:
        argv.append("acp")
    if not all(s.isprintable() for s in argv):
        raise ValueError
    command = f"# {marker}\nexec " + shlex.join(argv)
    handler: dict[str, Any] = {"type": "command", "command": command, "timeout": 5}
    if is_codex and feature == "radar":
        handler["statusMessage"] = f"Agent Harness radar ({event})"
    # ACP uses direct command arrays for lifecycle events, matcher groups for tools.
    spec: dict[str, Any] = (
        handler
        if acp and event not in ("PreToolUse", "PostToolUse")
        else {"hooks": [handler]}
    )
    if event in ("PreToolUse", "PostToolUse"):
        spec["matcher"] = "^apply_patch$" if is_codex else "^(Edit|MultiEdit|Write)$"
        if acp:
            spec["matcher"] = "^(write_file|edit_file)$"
    return settings.Registration(
        event,
        (marker_name(feature), load),
        spec,
        marker if acp else "hooks",
    )


def for_home(
    feature: Feature,
    build: Builder,
    config: paths.HarnessPaths,
    path: Path,
    action: str,
    dry: bool,
    *,
    acp: bool = False,
) -> bool:
    root = config.state / feature
    is_codex = not acp and path.name == "hooks.json"
    remove = action == "remove"
    preview = action == "show" or dry
    events = (
        (radar.ACP_EVENTS if acp else radar.EVENTS)
        if feature == "radar"
        else (scale.ACP_EVENTS if acp else scale.EVENTS)
    )
    if feature == "ux":
        events = (*events, "PreToolUse")
    order = tuple(reversed(events)) if remove else events

    def plan(event: str) -> settings.Change:
        spec = build(event, root, is_codex, acp)
        return settings.plan(path, root / event, remove=remove, registration=spec)

    # Refuse a foreign edit in any group before making the first change.
    changes = {ev: plan(ev) for ev in order}
    order = recovery_order(path, changes)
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
                spec = build(ev, root, is_codex, acp)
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
        print(
            f"Missing, changed or interrupted. Inspect harness {feature}{' hooks' if feature in ('ux', 'radar') else ''} show."
        )
        return False
    if not is_codex:
        print(
            f"{len(order)} entries registered. Requires a session loading these user settings."
        )
        return True
    listing = codex.listing(path.parent)
    if listing.get("errors") or listing.get("disabled"):
        print("Codex reported a configuration error or disabled hooks.")
        return False
    rows = [
        row
        for row in listing["hooks"]
        if marker_name(feature) in (row.get("command") or "")
    ]
    ready = len(rows) == len(order)
    for ev in order:
        spec = build(ev, root, True, False).entry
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
            f"Inspect only agent-harness-{feature} entries in Codex /hooks. Trust is never granted by setup."
        )
    return ready


def manage(
    feature: Feature,
    build: Builder,
    opts: argparse.Namespace,
    config: paths.HarnessPaths,
) -> int:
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
            good &= for_home(
                feature,
                build,
                config,
                path,
                opts.action,
                getattr(opts, "dry_run", False),
            )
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
                        feature,
                        build,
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
