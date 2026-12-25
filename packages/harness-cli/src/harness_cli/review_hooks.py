"""Install owned workflow hooks while preserving unrelated handlers and provider trust."""

import argparse
import io
import json
import os
import shlex
import sys
from collections.abc import Callable, Mapping
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Final, Literal, cast

from harness_core import compact as compact_core
from harness_core import paths, radar, scale, waiting
from harness_core.guard import codex, settings

from . import hooks
from .discovery import agent_home, locations
from .guard import AGENTS, PROBLEMS, recovery_order
from .probes import Check

Feature = Literal["scale", "ux", "radar", "waiting"]
Builder = Callable[[str, Path, bool, bool], settings.Registration]
_MODULES: dict[Feature, str] = {
    "scale": "harness_core.scale",
    "ux": "harness_core.ux.hooks",
    "radar": "harness_core.radar",
    "waiting": "harness_core.waiting",
}
ASKS_A_PERSON: Final = frozenset(("codex",))
"""These providers run an entry only once a person has approved it, and ask again when a word of it has changed. So no repair
writes there. Only a command does that somebody has typed for it."""


def marker_name(feature: Feature) -> str:
    return f"agent-harness-{feature}-v1"


def limit(event: str) -> int:
    """After how many seconds a provider ends a hook. Only the start of a session has more to say than fits in five."""
    return radar.START_S if event == "SessionStart" else 5


def native(event: str) -> str:
    """What the provider calls it."""
    return "PostToolUse" if event == waiting.STEP else event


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
    # Whatever runs after every step ends in the shell nearly always, before Python starts.
    gate = waiting.gate(root) if event in ("PostToolBatch", waiting.STEP) else ""
    command = f"# {marker}\n{gate}exec " + shlex.join(argv)
    handler: dict[str, Any] = {
        "type": "command",
        "command": command,
        "timeout": limit(event),
    }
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
        if feature == "waiting":
            # Each provider puts something of its own before the name of T3's tool.
            spec["matcher"] = f"^.*({'|'.join((*waiting.SENDS, waiting.CALLS))})$"
    return settings.Registration(
        native(event),
        # Codex has two of these for one event, so each is known by the whole of its name.
        (marker,) if feature == "waiting" else (marker_name(feature), load),
        spec,
        marker if acp else "hooks",
    )


def installed_runtime(home: Path, family: str) -> tuple[str, str]:
    """The stable user launcher selects the venv. Keep its lexical Python path."""
    launcher = (home / ".local/bin/harness").resolve(strict=True)
    python = launcher.with_name("python")
    if (
        not launcher.is_file()
        or not os.access(launcher, os.X_OK)
        or not python.is_file()
        or not os.access(python, os.X_OK)
    ):
        raise ValueError("interpreter_missing")
    prefix = launcher.parent.parent
    libraries = list((prefix / "lib").glob("python*/site-packages"))
    if len(libraries) != 1:
        raise ValueError("runtime_unavailable")
    library = libraries[0]
    module = library / "harness_core" / (family + ".py")
    if (
        not module.is_file()
        or module.resolve() != module
        or not os.access(module, os.R_OK)
    ):
        raise ValueError("module_missing")
    return str(python), str(library)


def bind(
    spec: settings.Registration, runtime: tuple[str, str] | None
) -> settings.Registration:
    """Bind the installer's freshly built template. Never interpret a stored command."""
    if runtime:
        group = spec.entry
        handler = group["hooks"][0] if "hooks" in group else group
        header, body = handler["command"].split("\nexec ", 1)
        argv = shlex.split(body)
        argv[0], argv[6] = runtime
        if not all(arg.isprintable() for arg in argv):
            raise ValueError
        handler["command"] = header + "\nexec " + shlex.join(argv)
    return spec


def events_for(feature: Feature, acp: bool, is_codex: bool = False) -> tuple[str, ...]:
    if feature == "waiting":
        if is_codex:
            return waiting.CODEX_EVENTS
        return waiting.ACP_EVENTS if acp else waiting.EVENTS
    if feature == "radar":
        return radar.ACP_EVENTS if acp else radar.EVENTS
    events = scale.ACP_EVENTS if acp else scale.EVENTS
    return (*events, "PreToolUse") if feature == "ux" else events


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
    events = events_for(feature, acp, is_codex)
    runtime = (
        None if remove or feature == "ux" else installed_runtime(config.home, feature)
    )
    order = tuple(reversed(events)) if remove else events

    def plan(event: str) -> settings.Change:
        spec = bind(build(event, root, is_codex, acp), runtime)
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
                spec = bind(build(ev, root, is_codex, acp), runtime)
                print(settings.compact({spec.container: {spec.event: [spec.entry]}}))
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
        spec = bind(build(ev, root, True, False), runtime).entry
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
                and row.get("eventName") == native(ev)[0].lower() + native(ev)[1:]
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


def _starts(command: str) -> bool:
    """Whether what an entry of ours starts is still there. Only for one that is proven to be written by the harness."""
    try:
        argv = shlex.split(command.split("\nexec ", 1)[1])
        return os.access(argv[0], os.X_OK) and Path(argv[6], "harness_core").is_dir()
    except IndexError, ValueError:
        return False


def _differs(
    event: str, change: settings.Change, wanted: settings.Registration
) -> tuple[str, bool]:
    """How an entry of ours differs from what this version would write, and whether it does its work as it is."""
    if not change.existing:
        return f"{event} is not there", True
    raw = json.loads((change.before or b"").decode("utf-8-sig"))
    group: dict[str, Any] = raw[wanted.container][wanted.event][change.slot]
    old: dict[str, Any] = group["hooks"][0]
    new: dict[str, Any] = wanted.entry["hooks"][0]
    how = [
        text
        for text, differs in (
            (
                f"may take {old.get('timeout')} seconds instead of {new.get('timeout')}",
                old.get("timeout") != new.get("timeout"),
            ),
            (
                "is for other tools",
                group.get("matcher") != wanted.entry.get("matcher"),
            ),
            ("starts another command", old["command"] != new["command"]),
        )
        if differs
    ]
    if change.planned_stage:
        how.append("was being changed when that was cut off")
    works = old["command"] == new["command"] or _starts(old["command"])
    return f"{event} {' and '.join(how) or 'is written in another way'}", works


def _for_a_person(
    code: str, name: str, command: str, found: Mapping[str, tuple[str, bool]]
) -> Check:
    works = all(good for _, good in found.values())
    return Check(
        "agents",
        code,
        "you",
        f"{name} is not what this version would write: "
        + ", ".join(text for text, _ in found.values())
        + (". What is there works as before." if works else ". It no longer starts."),
        "Codex asks you to approve each entry, so no repair changes one. To change them, run "
        + command
        + ", then approve them in Codex under /hooks.",
        note=works,
    )


def _runtime_check(
    config: paths.HarnessPaths,
    target: hooks.Destination,
    family: Literal["radar", "scale", "compact", "waiting"],
    repair: bool,
) -> tuple[Check, bool]:
    from . import compact

    binary, path, label = target
    acp = binary == "antigravity"
    root = config.state / family
    code = f"hooks.{family}.{binary}.runtime"
    name = f"{label} {family}"
    cli = '"$HOME/.local/bin/harness" '
    # The waiting messages come and go with the radar.
    command = cli + ("radar hooks" if family in ("radar", "waiting") else family)
    fix = cli + "doctor --fix" if acp else command + " add --agent " + binary
    show = command + " show --agent " + binary
    changed = False
    try:
        runtime = installed_runtime(config.home, family)
    except (OSError, ValueError) as error:
        reason = str(error) if isinstance(error, ValueError) else "launcher_missing"
        return Check(
            "agents",
            code,
            "unknown",
            f"{name} {reason}.",
            "Restore the installed runtime, then run " + fix,
        ), False
    try:
        conf = compact.load(root) if family == "compact" else {}
        events = (
            compact_core.EVENTS
            if family == "compact"
            else events_for(family, acp, binary == "codex")
        )

        def wanted(event: str) -> settings.Registration:
            if family == "compact":
                spec = compact.entry(
                    event, root, conf, (path.parent / "projects").resolve()
                )
            else:
                spec = entry(family, event, root, binary == "codex", acp)
            return bind(spec, runtime)

        def plan(event: str) -> settings.Change:
            return settings.plan(path, root / event, registration=wanted(event))

        plans = {ev: plan(ev) for ev in events}
        absent = not any(c.existing or c.planned_stage for c in plans.values())
        if absent and family != "waiting":
            return Check(
                "agents", code, "you", f"{name} unexpected registration location.", show
            ), False
        if any(c.disabled or c.status == "moved" for c in plans.values()) or (
            family == "compact" and (root / "disabled").exists()
        ):
            return Check(
                "agents", code, "you", f"{name} disabled or moved.", show
            ), False
        problems = [
            ev for ev, c in plans.items() if c.status != "current" or c.planned_stage
        ]
        if problems and binary in ASKS_A_PERSON:
            differ = {ev: _differs(ev, plans[ev], wanted(ev)) for ev in problems}
            return _for_a_person(code, name, fix, differ), False
        if problems and repair:
            with redirect_stdout(io.StringIO()):
                if family == "compact":
                    good = compact.for_home(config, path, "add", False, conf)
                else:

                    def build(
                        ev: str, state: Path, is_codex: bool, acp: bool
                    ) -> settings.Registration:
                        return entry(cast(Feature, family), ev, state, is_codex, acp)

                    good = for_home(family, build, config, path, "add", False, acp=acp)
            plans = {ev: plan(ev) for ev in events}
            changed = any(plans[ev].status == "current" for ev in problems)
            if not good or runtime != installed_runtime(config.home, family):
                return Check(
                    "agents",
                    code,
                    "you",
                    f"{name} re-registration or provider verification incomplete.",
                    command + " status --agent " + binary,
                ), changed
            problems = [
                ev
                for ev, c in plans.items()
                if c.status != "current" or c.planned_stage
            ]
        if problems:
            return Check(
                "agents",
                code,
                "fix",
                f"{name} missing, interrupted or wrong installed interpreter/module for {', '.join(problems)}.",
                fix,
            ), changed
        return Check(
            "agents",
            code,
            "ok",
            f"{name} {len(events)} installed runtime entries verified.",
        ), changed
    except PROBLEMS:
        return Check(
            "agents",
            code,
            "you",
            f"{name} edited, duplicated or ownership unverified.",
            show,
        ), changed


def inspect_runtime_hooks(
    config: paths.HarnessPaths, *, repair: bool = False
) -> tuple[list[Check], list[str]]:
    """Inspect opted-in homes only. Registration verification does not grant provider trust.

    A repair changes nothing where a person has to approve it (`ASKS_A_PERSON`). There it says what differs, and which
    command changes that."""
    checks: list[Check] = []
    changes: list[str] = []
    try:
        homes = hooks.destinations(config)
    except PROBLEMS:
        return [
            Check(
                "agents",
                "hooks.discovery",
                "unknown",
                "Cannot inspect hook homes.",
                "Check the configured provider directories.",
            )
        ], []
    for target in homes:
        if target.provider == "antigravity" and not target.name.startswith(
            "T3 Antigravity "
        ):
            continue
        if not os.path.lexists(target.path):
            continue
        try:
            if target.path.is_symlink() or not target.path.is_file():
                raise ValueError
            text = target.path.read_text(encoding="utf-8-sig")
        except PROBLEMS:
            checks.append(
                Check(
                    "agents",
                    "hooks.settings",
                    "unknown",
                    f"{target.name} settings unreadable.",
                    "Review the provider settings file.",
                )
            )
            continue
        for family in ("radar", "waiting", "scale", "compact"):
            if family == "compact" and target.provider != "claude":
                continue
            shown = "radar" if family == "waiting" else family
            if (
                f"agent-harness-{shown}-" not in text
                and f"from harness_core.{shown} import hook" not in text
            ):
                continue
            check, changed = _runtime_check(config, target, family, repair)
            checks.append(check)
            if changed:
                changes.append(
                    f"Re-registered {target.name} {family} hooks with the installed runtime."
                )
    return checks, changes
