"""Install a mandatory ticket check for edits in explicitly approved workspace roots."""

import argparse
import json
import re
import shlex
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from harness_core import files, inbox, paths
from harness_core.guard import codex, settings
from harness_guardd import mcp
from harness_guardd import ticket_gate as gate
from harness_guardd import ticket_reader as reader
from harness_tickets.cli import PROJECT
from harness_tickets.contract import Document

from . import hooks
from .guard import recovery_order
from .probes import Check

MARKER = "agent-harness-ticket-v1"
EVENTS = ("SessionStart", "PreToolUse")


def plan(
    config: paths.HarnessPaths,
    root: Path,
    extra: list[Path],
    project: str,
    tenant: str,
    statuses: list[str],
    client: Path | None,
    warning_minutes: list[int] | None = None,
    warning_zone: str = "UTC",
) -> Document:
    try:
        ZoneInfo(warning_zone)
    except ZoneInfoNotFoundError as error:
        raise ValueError from error
    roots = [root, *sorted(set(d.resolve(strict=True) for d in extra))]
    if (
        root in (config.home, Path("/"))
        or not all(p.is_dir() and p.is_relative_to(root) for p in roots)
        or len(set(roots)) != len(roots)
        or not re.fullmatch(PROJECT, project)
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", tenant)
        or not statuses
        or (
            warning_minutes is not None
            and (
                not warning_minutes
                or any(type(n) is not int or n < 0 for n in warning_minutes)
            )
        )
        or not all(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._-]*", s) for s in statuses)
    ):
        raise ValueError
    targets = hooks.destinations(config)
    if not targets:
        raise ValueError
    return {
        "v": 1,
        "roots": list(map(str, roots)),
        "tenant": tenant,
        "project": project,
        "statuses": sorted(set(statuses)),
        "warning_zone": warning_zone,
        "warning_minutes": sorted(
            set(
                warning_minutes if warning_minutes is not None else gate.WARNING_MINUTES
            )
        ),
        **mcp.selected(client),
        "python": sys.executable,
        "runtime": gate.runtime_stamp(),
        "targets": [[t.provider, str(t.path)] for t in targets],
    }


def spec(
    path: Path, doc: Document, target: hooks.Destination, event: str = "PreToolUse"
) -> settings.Registration:
    marker = f"{MARKER}-{path.stem}-{event}"
    acp = target.provider == "antigravity"
    root = doc["roots"][0]
    argv = [
        doc["python"],
        "-IB",
        "-m",
        "harness_guardd.ticket_gate",
        str(path),
        reader.stamp(doc),
        target.provider,
        event,
    ]
    if not all(s.isprintable() for s in (root, *argv)):
        raise ValueError
    # A missing interpreter or module must also produce a provider-native refusal.
    fallback = json.dumps(
        inbox.deny(acp, gate.UNAVAILABLE)
        if event == "PreToolUse"
        else inbox.context(event, acp, gate.UNAVAILABLE)
    )
    command = (
        f"# {marker}\n"
        + shlex.join(argv)
        + " || printf '%s\\n' "
        + shlex.quote(fallback)
    )
    handler = {"type": "command", "command": command, "timeout": gate.CHECK_SECONDS + 5}
    group: Document = (
        handler if acp and event == "SessionStart" else {"hooks": [handler]}
    )
    if event == "PreToolUse":
        group["matcher"] = ".*"
    return settings.Registration(event, (marker,), group, marker if acp else "hooks")


def registered(
    config: paths.HarnessPaths, doc: Document, action: str
) -> tuple[list[Check], list[str]]:
    remove = action == "remove"
    root, *extra = map(Path, doc["roots"])
    policy = gate.policy_file(config, root)
    base = config.state / gate.FEATURE / policy.stem
    targets = hooks.destinations(config)
    if remove:
        targets = [
            hooks.Destination(kind, Path(path), kind) for kind, path in doc["targets"]
        ]
    else:
        latest = plan(
            config,
            root,
            extra,
            doc["project"],
            doc["tenant"],
            doc["statuses"],
            Path(doc["client"]) if doc["client"] else None,
            doc.get("warning_minutes"),
            doc.get("warning_zone", "UTC"),
        )
        if latest != doc:
            raise ValueError

    def inspect(t: hooks.Destination, ev: str) -> settings.Change:
        return settings.plan(
            t.path,
            base / "receipts" / ev,
            remove=remove,
            registration=spec(policy, doc, t, ev),
        )

    orders: dict[hooks.Destination, tuple[str, ...]] = {}
    for target in targets:
        todo = {
            event: inspect(target, event)
            for event in (reversed(EVENTS) if remove else EVENTS)
        }
        orders[target] = recovery_order(target.path, todo)
        if not remove and any(c.disabled or c.status == "moved" for c in todo.values()):
            raise ValueError
    applied: list[str] = []
    checks: list[Check] = []
    if action in ("add", "sync"):
        config.ensure_config_dir(policy.parent)
        raw = hooks.encode({"policy": doc, "sha256": reader.stamp(doc)})
        if not policy.exists() or inbox.read_source(policy) != raw:
            files.atomic_write(policy, raw)
            applied.append("Saved the reviewed ticket requirement.")
    for target, order in orders.items():
        if action != "status":
            for event in order:
                change = inspect(target, event)
                if (
                    change.before != change.after
                    or change.receipt
                    or change.forget
                    or change.planned_stage
                ):
                    config.ensure_state_dir(change.state)
                    change.save()
                    applied.append(
                        f"{target.name} {event} ticket check "
                        + ("removed." if remove else "synchronized.")
                    )
        if remove:
            continue
        ok = all(
            (current := inspect(target, event)).status == "current"
            and not current.planned_stage
            for event in EVENTS
        )
        label = "registered" if ok else "missing or changed"
        if ok and target.provider == "codex":
            try:
                rows = codex.listings(target.path.parent, [root, *extra])
                expected = {ev: spec(policy, doc, target, ev).entry for ev in EVENTS}

                def trusted(row: Document, event: str) -> bool:
                    matched = [
                        h
                        for h in row["hooks"]
                        if h.get("command") == expected[event]["hooks"][0]["command"]
                    ]
                    if len(matched) != 1 or row.get("errors") or row.get("disabled"):
                        return False
                    item = matched[0]
                    return (
                        item["enabled"] is True
                        and item["trustStatus"] == "trusted"
                        and item["eventName"] == event[0].lower() + event[1:]
                        and item["source"] == "user"
                        and (item.get("matcher") or "")
                        == expected[event].get("matcher", "")
                        and item["handlerType"] == "command"
                        and item["async"] is False
                        and target.path.samefile(item["sourcePath"])
                    )

                ok = (
                    len(rows) == len(doc["roots"])
                    and {row["cwd"] for row in rows} == set(doc["roots"])
                    and all(trusted(r, e) for r in rows for e in EVENTS)
                )
                label = "enabled and trusted" if ok else "requires native trust review"
            except hooks.ERRORS:
                ok = False
                label = "native verification unavailable"
        checks.append(
            Check(
                "hooks",
                "hooks.ticket." + target.provider,
                "ok" if ok else "you",
                f"{target.name} ticket check {label} across {len(doc['roots'])} roots.",
                ""
                if ok
                else "Check the profile, then review the matching command in the provider.",
            )
        )
    if remove:
        policy.unlink(missing_ok=True)
    return checks, applied


def inspect_all(
    config: paths.HarnessPaths, *, repair: bool = False, root: Path | None = None
) -> tuple[list[Check], list[str]]:
    report: list[Check] = []
    changes: list[str] = []
    try:
        docs = (
            [gate.locate(config, root)]
            if root
            else [
                gate.load(f)
                for f in sorted((config.config / gate.FEATURE).glob("*.json"))
            ]
        )
        for doc in docs:
            rows, updates = registered(config, doc, "sync" if repair else "status")
            report.extend(rows)
            changes.extend(updates)
    except hooks.ERRORS:
        report.append(
            Check(
                "hooks",
                "hooks.ticket.review",
                "you",
                "Cannot verify the ticket requirement.",
                "Check the approved workspace, client version and provider settings.",
            )
        )
    return report, changes


def run(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness hooks ticket", description=__doc__, allow_abbrev=False
    )
    actions = cli.add_subparsers(dest="action", required=True)
    for action in ("add", "status", "sync", "remove"):
        sub = actions.add_parser(action, allow_abbrev=False)
        sub.add_argument("--workspace", type=Path, required=action in ("add", "remove"))
        if action == "add":
            sub.add_argument("--project", required=True)
            sub.add_argument(
                "--zone", default="UTC", help="IANA time zone for active-agent notices"
            )
            sub.add_argument(
                "--warn-before-minutes",
                action="append",
                type=int,
                help="Warn once per window on active work. Repeat to set several windows. Defaults to one day and one hour. 0 means at the deadline.",
            )
            sub.add_argument(
                "--tenant",
                required=True,
                help="Exact service workspace ID or subdomain",
            )
            sub.add_argument(
                "--allow-status",
                action="append",
                required=True,
                help="Workflow state ID allowed to edit. Repeat for more.",
            )
            sub.add_argument(
                "--mcp-client",
                type=Path,
                help="Use an approved signed-in CLI supporting mcp --workspace instead of the configured personal key",
            )
            sub.add_argument("--include-root", type=Path, action="append", default=[])
            sub.add_argument("--apply-sha256")
        if action == "remove":
            sub.add_argument("--apply", action="store_true", required=True)
        if action == "status":
            sub.add_argument("--json", action="store_true")
    args = cli.parse_args(argv)
    config = paths.resolve()
    try:
        root = args.workspace.resolve() if args.workspace else None
        if args.action in ("status", "sync"):
            rows, changes = inspect_all(config, repair=args.action == "sync", root=root)
        else:
            assert root is not None
            if args.action == "add":
                doc = plan(
                    config,
                    root,
                    args.include_root,
                    args.project,
                    args.tenant,
                    args.allow_status,
                    args.mcp_client,
                    args.warn_before_minutes,
                    args.zone,
                )
                pin = reader.stamp(doc)
                if not args.apply_sha256:
                    print(
                        "Preview only. Require a remote ticket assigned to the signed-in person before edits."
                    )
                    print(
                        "Project",
                        doc["project"],
                        "allowed statuses",
                        ", ".join(doc["statuses"]),
                    )
                    print(
                        "Deadline notices for missing and overdue dates, and minutes before due:",
                        ", ".join(map(str, doc["warning_minutes"])),
                        doc["warning_zone"],
                    )
                    print(
                        "Roots",
                        len(doc["roots"]),
                        "profiles",
                        len(doc["targets"]),
                        "client",
                        doc["client_digest"] or "configured ticket service",
                    )
                    print("To approve this exact plan, repeat with --apply-sha256", pin)
                    return 0
                if args.apply_sha256 != pin:
                    raise ValueError
            else:
                doc = gate.load(gate.policy_file(config, root))
            rows, changes = registered(config, doc, args.action)
    except hooks.ERRORS:
        print(
            "Could not verify the plan, approved ticket client or existing hook ownership."
        )
        return 3
    if getattr(args, "json", False):
        print(json.dumps({"hooks": [asdict(row) for row in rows]}))
    else:
        for message in changes:
            print(message)
        for row in rows:
            print(row.message, row.next)
        if not rows and args.action != "remove":
            print("No approved ticket requirements found.")
        if args.action == "remove":
            print("Removed owned ticket registrations.")
    return (
        0
        if (rows or args.action == "remove") and all(r.state == "ok" for r in rows)
        else 3
    )
