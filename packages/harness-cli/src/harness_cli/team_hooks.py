"""Review a scoped project handover and dependency guard before installing it."""

import argparse
import json
import shlex
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from harness_core import files, inbox, paths
from harness_core.coordination.store import Doc, Store, require
from harness_core.guard import settings
from harness_guardd import team_gate as gate

from . import hooks
from .hook_profiles import exchange
from .probes import Check

MARKER = "agent-harness-team-v1"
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
        and mode in ("notify", "guard")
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


def spec(
    path: Path, doc: Doc, target: hooks.Destination, event: str
) -> settings.Registration:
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
        if event == "PreToolUse" and doc["mode"] == "guard"
        else inbox.context(event, acp, gate.UNAVAILABLE)
    )
    # A missing interpreter must not disable writes in unrelated projects.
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


def registered(
    config: paths.HarnessPaths, doc: Doc, action: str
) -> tuple[list[Check], list[str]]:
    root, *extra = map(Path, doc["roots"])
    policy = gate.policy_file(config, root)
    base = config.state / gate.FEATURE / policy.stem
    targets = hooks.destinations(config)
    if action == "remove":
        targets = [hooks.Destination(p, Path(path), p) for p, path in doc["targets"]]
    else:
        require(plan(config, root, extra, doc["mode"], doc["context"]) == doc, "policy")

    def events(t: hooks.Destination) -> tuple[str, ...]:
        return inbox.ACP_EVENTS if t.provider == "antigravity" else inbox.EVENTS

    previous = gate.load(policy) if policy.exists() and action == "add" else doc
    result = exchange(
        config,
        doc,
        action,
        label_name="team",
        policy=policy,
        base=base,
        targets=targets,
        event_names=events,
        spec=spec,
    )
    if action == "remove" or (action == "add" and previous != doc):
        config.ensure_state_dir(base)
        change = {
            "previous": hooks.sha(hooks.encode(previous)),
            "current": None if action == "remove" else hooks.sha(hooks.encode(doc)),
        }
        files.atomic_write(gate.transition_path(config, root), hooks.encode(change))
    return result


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
            p.add_argument("--mode", choices=("guard", "notify"), default="notify")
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
