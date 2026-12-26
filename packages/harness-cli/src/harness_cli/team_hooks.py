"""Review a scoped project handover and dependency guard before installing it."""

import argparse
import json
import shlex
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from harness_core import files, fs, inbox, paths
from harness_core.coordination.store import Doc, Store, require
from harness_core.guard import codex, settings
from harness_core.guard.settings import recovery_order
from harness_guardd import team_gate as gate

from . import hooks
from .probes import Check

MARKER = "agent-harness-team-v1"
GLOBAL_MARKER = f"{MARKER}-global"
ERRORS = (*hooks.ERRORS, sqlite3.Error)


def plan(
    config: paths.HarnessPaths,
    root: Path,
    extra: list[Path],
    mode: str,
    context: str = "signals",
) -> Doc:
    roots = [root, *sorted(set(d.resolve(strict=True) for d in extra))]
    targets = hooks.destinations(config)
    require(
        root not in (config.home, Path("/"))
        and len(roots) == len(set(roots))
        and all(p.is_dir() and p.is_relative_to(root) for p in roots)
        and targets
        and mode in ("notify", "conflict", "guard")
        and context in ("signals", "summary"),
        "workspace",
    )
    with Store(config, root).open() as db:
        instance = db.execute("SELECT instance FROM project").fetchone()[0]
    return {
        "v": 1,
        "roots": list(map(str, roots)),
        "mode": mode,
        "context": context,
        "instance": instance,
        "python": sys.executable,
        "runtime": gate.runtime_stamp(),
        "targets": [[t.provider, str(t.path)] for t in targets],
    }


def global_spec(
    python_exe: str, target: hooks.Destination, event: str
) -> settings.Registration:
    """Single immutable global command per provider event (never mutates on edits/mode/project changes)."""
    marker = f"{GLOBAL_MARKER}-{event}"
    acp = target.provider == "antigravity"
    argv = [
        python_exe,
        "-IB",
        "-m",
        "harness_guardd.team_gate",
        "--dispatch",
        target.provider,
        event,
    ]
    require(all(v.isprintable() for v in argv), "workspace")
    command = f"# {marker}\n" + shlex.join(argv) + " || printf '%s\\n' '{}'"
    handler: Doc = {"type": "command", "command": command, "timeout": gate.BUDGET + 5}
    if target.provider == "codex" and event != "PreToolUse":
        handler["additionalContextLimit"] = gate.CONTEXT_LIMIT
    group: Doc = handler if acp and event != "PreToolUse" else {"hooks": [handler]}
    if event == "PreToolUse":
        group["matcher"] = ".*"
    return settings.Registration(event, (marker,), group, marker if acp else "hooks")


def legacy_spec(
    path: Path, doc: Doc, target: hooks.Destination, event: str
) -> settings.Registration:
    """Previous per-project pinned registration shape, kept only to retire legacy entries cleanly."""
    marker = f"{MARKER}-{path.stem}-{event}"
    acp = target.provider == "antigravity"
    root = doc["roots"][0]
    argv = [
        doc["python"],
        "-IB",
        "-m",
        "harness_guardd.team_gate",
        root,
        str(path),
        hooks.sha(hooks.encode(doc)),
        target.provider,
        event,
        doc["mode"],
    ]
    require(all(v.isprintable() for v in argv), "workspace")
    fallback = (
        inbox.deny(acp, gate.UNAVAILABLE)
        if event == "PreToolUse" and doc["mode"] in ("guard", "conflict")
        else inbox.context(event, acp, gate.UNAVAILABLE)
    )
    here = shlex.quote(root)
    fallback_shell = f"""case "$PWD" in {here}|{here}/*) printf '%s\\n' {shlex.quote(json.dumps(fallback))} ;; *) printf '%s\\n' '{{}}' ;; esac"""
    command = f"# {marker}\n" + shlex.join(argv) + " || " + fallback_shell
    handler: Doc = {"type": "command", "command": command, "timeout": gate.BUDGET + 5}
    if target.provider == "codex" and event != "PreToolUse":
        handler["additionalContextLimit"] = gate.CONTEXT_LIMIT
    group: Doc = handler if acp and event != "PreToolUse" else {"hooks": [handler]}
    if event == "PreToolUse":
        group["matcher"] = ".*"
    return settings.Registration(event, (marker,), group, marker if acp else "hooks")


def spec(
    path: Path, doc: Doc, target: hooks.Destination, event: str
) -> settings.Registration:
    return global_spec(doc["python"], target, event)


def _events(t: hooks.Destination, *, include_pre_tool: bool = True) -> tuple[str, ...]:
    base = inbox.ACP_EVENTS if t.provider == "antigravity" else inbox.EVENTS
    if include_pre_tool:
        return base
    return tuple(ev for ev in base if ev != "PreToolUse")


def _needs_pre_tool_use(config: paths.HarnessPaths) -> bool:
    """Only register global PreToolUse when at least one workspace explicitly opts into conflict or guard."""
    directory = config.config / gate.FEATURE
    if not directory.is_dir():
        return False
    for path in sorted(directory.glob("*.json")):
        try:
            doc = gate.load(path)
            if doc.get("mode") in ("conflict", "guard"):
                return True
        except ERRORS:
            continue
    return False


def _retire_legacy(
    config: paths.HarnessPaths,
    policy: Path,
    doc: Doc,
    targets: list[hooks.Destination],
) -> list[str]:
    """Remove any older per-project team hook entries while preserving Codex slot positions."""
    base = config.state / gate.FEATURE / policy.stem
    applied: list[str] = []
    for target in targets:
        events = tuple(reversed(_events(target)))
        for ev in events:
            receipt_dir = base / "receipts" / ev
            if not receipt_dir.exists():
                continue
            try:
                change = settings.plan(
                    target.path,
                    receipt_dir,
                    remove=True,
                    registration=legacy_spec(policy, doc, target, ev),
                )
            except settings.Edited, ValueError, OSError:
                continue
            if (
                change.before != change.after
                or change.receipt
                or change.forget
                or change.planned_stage
            ):
                config.ensure_state_dir(change.state)
                change.save()
                applied.append(
                    f"{target.name} {ev} legacy per-project team hook retired."
                )
    return applied


def _global_exchange(
    config: paths.HarnessPaths,
    python_exe: str,
    roots: list[Path],
    targets: list[hooks.Destination],
    action: str,
    *,
    include_pre_tool: bool = True,
) -> tuple[list[Check], list[str]]:
    """Register, verify, or remove the single immutable global dispatcher across providers."""
    remove = action == "remove"
    base = config.state / gate.FEATURE / "global"

    def inspect_event(
        t: hooks.Destination, ev: str, *, removing: bool = remove
    ) -> settings.Change:
        return settings.plan(
            t.path,
            base / "receipts" / ev,
            remove=removing,
            registration=global_spec(python_exe, t, ev),
        )

    orders: dict[hooks.Destination, tuple[str, ...]] = {}
    for target in targets:
        events = _events(target, include_pre_tool=remove or include_pre_tool)
        todo = {
            ev: inspect_event(target, ev)
            for ev in (reversed(events) if remove else events)
        }
        orders[target] = recovery_order(target.path, todo)
        if not remove and any(c.disabled or c.status == "moved" for c in todo.values()):
            raise ValueError
    applied: list[str] = []
    checks: list[Check] = []
    for target, order in orders.items():
        if action != "status":
            if not remove and not include_pre_tool:
                # Advisory-only notify mode: vacate global PreToolUse cleanly if previously installed.
                pre_dir = base / "receipts" / "PreToolUse"
                if pre_dir.exists():
                    try:
                        pre_change = inspect_event(target, "PreToolUse", removing=True)
                    except settings.Edited, ValueError, OSError:
                        pre_change = None
                    if pre_change and (
                        pre_change.before != pre_change.after
                        or pre_change.receipt
                        or pre_change.forget
                        or pre_change.planned_stage
                    ):
                        config.ensure_state_dir(pre_change.state)
                        pre_change.save()
                        applied.append(f"{target.name} PreToolUse team check removed.")
            for ev in order:
                change = inspect_event(target, ev)
                if (
                    change.before != change.after
                    or change.receipt
                    or change.forget
                    or change.planned_stage
                ):
                    config.ensure_state_dir(change.state)
                    change.save()
                    applied.append(
                        f"{target.name} {ev} team check "
                        + ("removed." if remove else "synchronized.")
                    )
        if remove:
            continue
        ok = all(
            (current := inspect_event(target, ev)).status == "current"
            and not current.planned_stage
            for ev in order
        )
        label = "registered" if ok else "missing or changed"
        if ok and target.provider == "codex":
            try:
                rows = codex.listings(target.path.parent, roots)
                expected = {
                    ev: global_spec(python_exe, target, ev).entry for ev in order
                }

                def trusted(row: hooks.Object, ev: str) -> bool:
                    matched = [
                        h
                        for h in row["hooks"]
                        if h.get("command") == expected[ev]["hooks"][0]["command"]
                    ]
                    if len(matched) != 1 or row.get("errors") or row.get("disabled"):
                        return False
                    item = matched[0]
                    return (
                        item["enabled"] is True
                        and item["trustStatus"] == "trusted"
                        and item["eventName"] == ev[0].lower() + ev[1:]
                        and item["source"] == "user"
                        and (item.get("matcher") or "")
                        == expected[ev].get("matcher", "")
                        and item["handlerType"] == "command"
                        and item["async"] is False
                        and target.path.samefile(item["sourcePath"])
                    )

                ok = (
                    len(rows) == len(roots)
                    and {row["cwd"] for row in rows} == {str(r) for r in roots}
                    and all(trusted(r, ev) for r in rows for ev in order)
                )
                label = "enabled and trusted" if ok else "requires native trust review"
            except hooks.ERRORS:
                ok = False
                label = "native verification unavailable"
        checks.append(
            Check(
                "hooks",
                "hooks.team." + target.provider,
                "ok" if ok else "you",
                f"{target.name} team check {label} across {len(roots)} roots.",
                ""
                if ok
                else f"Inspect only the {len(order)} agent-harness-team-v1-global entries in Codex /hooks and press t on each.",
            )
        )
    return checks, applied


def registered(
    config: paths.HarnessPaths, doc: Doc, action: str
) -> tuple[list[Check], list[str]]:
    root, *extra = map(Path, doc["roots"])
    policy = gate.policy_file(config, root)
    removal = (
        fs.plan_removal(policy, root=config.config) if action == "remove" else None
    )
    base = config.state / gate.FEATURE / policy.stem
    targets = hooks.destinations(config)
    if action == "remove":
        targets = [hooks.Destination(p, Path(path), p) for p, path in doc["targets"]]
    else:
        fresh = plan(config, root, extra, doc["mode"], doc["context"])
        # Allow runtime_stamp evolution without invalidating approved workspace policies.
        require(
            {k: v for k, v in fresh.items() if k != "runtime"}
            == {k: v for k, v in doc.items() if k != "runtime"},
            "policy",
        )
    previous = gate.load(policy) if policy.exists() and action == "add" else doc
    applied: list[str] = []
    if action in ("add", "sync"):
        config.ensure_config_dir(policy.parent)
        raw = hooks.encode({"policy": doc, "sha256": hooks.sha(hooks.encode(doc))})
        if not policy.exists() or inbox.read_source(policy) != raw:
            files.atomic_write(policy, raw)
            applied.append("Saved the reviewed team requirement.")
        # Retire any legacy per-project team hooks before ensuring the single global dispatcher.
        applied.extend(_retire_legacy(config, policy, previous, targets))
    if action == "remove":
        applied.extend(_retire_legacy(config, policy, doc, targets))
        if removal:
            removal.apply()
        remaining = (
            list((config.config / gate.FEATURE).glob("*.json"))
            if (config.config / gate.FEATURE).is_dir()
            else []
        )
        if not remaining:
            checks, global_edits = _global_exchange(
                config,
                doc["python"],
                [root, *extra],
                targets,
                "remove",
                include_pre_tool=True,
            )
            applied.extend(global_edits)
        elif not _needs_pre_tool_use(config):
            _, global_edits = _global_exchange(
                config,
                doc["python"],
                [root, *extra],
                targets,
                "sync",
                include_pre_tool=False,
            )
            applied.extend(global_edits)
            checks = []
        else:
            checks = []
    else:
        checks, global_edits = _global_exchange(
            config,
            doc["python"],
            [root, *extra],
            targets,
            action,
            include_pre_tool=_needs_pre_tool_use(config),
        )
        applied.extend(global_edits)
    if action == "remove" or (action == "add" and previous != doc):
        config.ensure_state_dir(base)
        change = {
            "previous": hooks.sha(hooks.encode(previous)),
            "current": None if action == "remove" else hooks.sha(hooks.encode(doc)),
        }
        files.atomic_write(gate.transition_path(config, root), hooks.encode(change))
    return checks, applied


def inspect_all(
    config: paths.HarnessPaths, workspace: Path | None, repair: bool
) -> tuple[list[Check], list[str]]:
    directory = config.config / gate.FEATURE
    reports: list[Check] = []
    actions: list[str] = []
    for path in sorted(directory.glob("*.json")):
        try:
            doc = gate.load(path)
            if (
                workspace is not None
                and inbox.owner(workspace.resolve(), doc["roots"]) is None
            ):
                continue
            checks, edits = registered(config, doc, "sync" if repair else "status")
            reports.extend(checks)
            actions.extend(edits)
        except ERRORS:
            reports.append(
                Check(
                    "hooks",
                    "hooks.team.review",
                    "you",
                    "Team registration requires review.",
                    "Preview the current project and provider profiles.",
                )
            )
    return reports, actions


def run(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness hooks team", description=__doc__, allow_abbrev=False
    )
    sub = cli.add_subparsers(dest="action", required=True)
    for op in ("add", "status", "sync", "remove"):
        p = sub.add_parser(op, allow_abbrev=False)
        p.add_argument("--workspace", type=Path, required=op in ("add", "remove"))
        if op == "add":
            p.add_argument("--include-root", type=Path, action="append", default=[])
            p.add_argument(
                "--mode", choices=("notify", "conflict", "guard"), default="notify"
            )
            p.add_argument(
                "--context",
                choices=("signals", "summary"),
                default="signals",
                help="Include approved current task summaries in provider context, or only status hints.",
            )
            p.add_argument("--apply-sha256")
        if op == "remove":
            p.add_argument("--apply", action="store_true", required=True)
        if op == "status":
            p.add_argument("--json", action="store_true")
    args = cli.parse_args(argv)
    config = paths.resolve()
    try:
        if args.action in ("status", "sync"):
            rows, edits = inspect_all(config, args.workspace, args.action == "sync")
        else:
            root = args.workspace.resolve(strict=args.action == "add")
            if args.action == "add":
                doc = plan(config, root, args.include_root, args.mode, args.context)
                pin = hooks.sha(hooks.encode(doc))
                if args.apply_sha256 is None:
                    print(
                        "Preview only. Mode",
                        args.mode,
                        "for",
                        len(doc["roots"]),
                        "roots.",
                    )
                    for t in hooks.destinations(config):
                        print(t.name, "existing user profile.")
                    print(
                        "Provider context:",
                        "approved current task and inputs"
                        if args.context == "summary"
                        else "status hints only",
                    )
                    print(
                        "The guard mode holds covered writes until a task is current. Notification mode sends context only."
                    )
                    print("Repeat with --apply-sha256", pin)
                    return 0
                require(pin == args.apply_sha256, "policy")
            else:
                doc = gate.load(gate.policy_file(config, root))
            rows, edits = registered(config, doc, args.action)
    except ERRORS:
        print(
            "Team setup could not verify the project, profile or approval. Check harness team brief and preview again."
        )
        return 3
    if getattr(args, "json", False):
        print(json.dumps({"hooks": [asdict(v) for v in rows]}))
    else:
        for msg in edits:
            print(msg)
        for row in rows:
            print(row.message, row.next)
        if not rows:
            print(
                "Removed team registrations."
                if args.action == "remove"
                else "No approved team registrations found."
            )
    return (
        0
        if (rows or args.action == "remove") and all(v.state == "ok" for v in rows)
        else 3
    )
