"""Install a mandatory ticket check for edits in explicitly approved workspace roots."""

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from harness_core import files, inbox, paths
from harness_core.guard import codex, settings, ticket_tools
from harness_guardd import ticket_gate as gate
from harness_guardd import ticket_reader as reader
from harness_tickets.cli import PROJECT
from harness_tickets.contract import Document

from . import hooks
from .guard import recovery_order
from .probes import Check

MARKER = "agent-harness-ticket-v1"
EVENT = "PreToolUse"


def plan(
    config: paths.HarnessPaths,
    root: Path,
    extra: list[Path],
    project: str,
    tenant: str,
    statuses: list[str],
    client: Path | None,
) -> Document:
    roots = [root, *sorted(set(d.resolve(strict=True) for d in extra))]
    if (
        root in (config.home, Path("/"))
        or not all(p.is_dir() and p.is_relative_to(root) for p in roots)
        or len(set(roots)) != len(roots)
        or not re.fullmatch(PROJECT, project)
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", tenant)
        or not statuses
        or not all(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._-]*", s) for s in statuses)
    ):
        raise ValueError
    targets = hooks.destinations(config)
    if not targets:
        raise ValueError
    executable = ""
    pin = ""
    search = os.defpath
    if client:
        binary = client.resolve(strict=True)
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError
        executable = str(binary)
        with binary.open("rb") as f:
            pin = hashlib.file_digest(f, "sha256").hexdigest()
        if node := shutil.which("node"):
            search = str(Path(node).resolve().parent) + os.pathsep + search
    return {
        "v": 1,
        "roots": list(map(str, roots)),
        "tenant": tenant,
        "project": project,
        "statuses": sorted(set(statuses)),
        "client": executable,
        "client_digest": pin,
        "path": search,
        "python": sys.executable,
        "runtime": reader.stamp(
            [
                hooks.sha(inbox.read_source(Path(module.__file__ or "").resolve()))
                for module in (gate, reader, ticket_tools)
            ]
        ),
        "targets": [[t.provider, str(t.path)] for t in targets],
    }


def spec(path: Path, doc: Document, target: hooks.Destination) -> settings.Registration:
    marker = f"{MARKER}-{path.stem}"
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
    ]
    if not all(s.isprintable() for s in (root, *argv)):
        raise ValueError
    # A missing interpreter or module must also produce a provider-native refusal.
    fallback = json.dumps(inbox.deny(acp, gate.UNAVAILABLE))
    q = shlex.quote(root)
    command = (
        f'# {marker}\ncase "$PWD" in {q}|{q}/*) '
        + shlex.join(argv)
        + " || printf '%s\\n' "
        + shlex.quote(fallback)
        + " ;; *) printf '%s\\n' '{}' ;; esac"
    )
    handler = {"type": "command", "command": command, "timeout": gate.CHECK_SECONDS + 5}
    return settings.Registration(
        EVENT,
        (marker,),
        {"matcher": ".*", "hooks": [handler]},
        marker if acp else "hooks",
    )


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
        )
        if latest != doc:
            raise ValueError

    def inspect(t: hooks.Destination) -> settings.Change:
        return settings.plan(
            t.path, base / "receipts", remove=remove, registration=spec(policy, doc, t)
        )

    changes = {t: inspect(t) for t in targets}
    for t, c in changes.items():
        recovery_order(t.path, {EVENT: c})
        if not remove and (c.disabled or c.status == "moved"):
            raise ValueError
    applied: list[str] = []
    checks: list[Check] = []
    if action in ("add", "sync"):
        config.ensure_config_dir(policy.parent)
        raw = hooks.encode({"policy": doc, "sha256": reader.stamp(doc)})
        if not policy.exists() or inbox.read_source(policy) != raw:
            files.atomic_write(policy, raw)
            applied.append("Saved the reviewed ticket requirement.")
    for target, c in changes.items():
        if action != "status" and (
            c.before != c.after or c.receipt or c.forget or c.planned_stage
        ):
            config.ensure_state_dir(c.state)
            c.save()
            applied.append(
                target.name
                + " ticket check "
                + ("removed." if remove else "synchronized.")
            )
        if remove:
            continue
        current = inspect(target)
        ok = current.status == "current" and not current.planned_stage
        label = "registered" if ok else "missing or changed"
        if ok and target.provider == "codex":
            try:
                rows = codex.listings(target.path.parent, [root, *extra])
                expected = spec(policy, doc, target).entry["hooks"][0]["command"]

                def trusted(row: Document) -> bool:
                    matched = [h for h in row["hooks"] if h.get("command") == expected]
                    if len(matched) != 1 or row.get("errors") or row.get("disabled"):
                        return False
                    item = matched[0]
                    return (
                        item["enabled"] is True
                        and item["trustStatus"] == "trusted"
                        and item["eventName"] == "preToolUse"
                        and item["source"] == "user"
                        and item["matcher"] == ".*"
                        and item["handlerType"] == "command"
                        and item["async"] is False
                        and target.path.samefile(item["sourcePath"])
                    )

                ok = (
                    len(rows) == len(doc["roots"])
                    and {row["cwd"] for row in rows} == set(doc["roots"])
                    and all(map(trusted, rows))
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
