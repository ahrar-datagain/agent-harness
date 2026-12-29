"""Review and maintain scoped Python inbox and pre-tool hooks across agent profiles."""

import argparse
import hashlib
import json
import os
import shlex
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple, cast

from harness_core import files, fs, inbox, paths
from harness_core.actor import provider_hint as provider_hint
from harness_core.guard import codex, settings
from harness_core.guard.settings import PROBLEMS, recovery_order

from .discovery import locations
from .probes import Check

MARKER = "agent-harness-inbox-v1"
TOOLS = "^(Bash|exec_command|apply_patch|Write|Edit|MultiEdit|NotebookEdit|write_file|replace|run_shell_command)$"
ACP_TOOLS = "^(run_command|run_shell_command|execute_command|write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content)$"
ERRORS = (*PROBLEMS, KeyError, TypeError, AttributeError)
type Object = dict[str, Any]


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


def encode(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, allow_nan=False, separators=(",", ":")
    ).encode()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def source(root: Path, path: Path) -> Object:
    if path.is_symlink() or path.suffix != ".py":
        raise ValueError
    path = path.resolve(strict=True)
    if not path.is_relative_to(root):
        raise ValueError
    data = inbox.read_source(path)
    compile(data, str(path), "exec")
    return {"path": str(path), "sha256": sha(data)}


def native(folder: Path, provider: str, reader: str, guard: str) -> Object:
    """Recognize only direct, unambiguous Python launchers for these exact files."""
    path = folder / (
        ".codex/hooks.json" if provider == "codex" else ".claude/settings.local.json"
    )
    if not os.path.lexists(path):
        return {}
    doc: Object = json.loads(inbox.read_source(path))
    events: Object = {}
    for event in inbox.EVENTS:
        expected = guard if event == "PreToolUse" else reader
        for group in doc.get("hooks", {}).get(event, []):
            for item in group["hooks"]:
                command = item.get("command", "")
                if expected not in command and shlex.quote(expected) not in command:
                    continue
                args = shlex.split(command)
                matcher = group.get("matcher", "")
                if (
                    event in events
                    or doc.get("disableAllHooks")
                    or item.get("type") != "command"
                    or item.get("async")
                    or args
                    not in (
                        [binary, "-I", expected]
                        for binary in ("python3", "/usr/bin/python3")
                    )
                    or (
                        matcher not in ("", "*")
                        and (event != "PreToolUse" or matcher != TOOLS)
                    )
                ):
                    raise ValueError
                events[event] = {
                    "command": command,
                    "matcher": matcher,
                    "digest": sha(encode(group)),
                }
    return events


def _adapter(library: str) -> bytes:
    return inbox.read_source(Path(library) / "harness_core/inbox.py")


def policy(
    config: paths.HarnessPaths, root: Path, extra: list[Path], reader: Path, guard: Path
) -> Object:
    from .review_hooks import installed_runtime

    if root in (config.home, Path("/")) or not root.is_dir():
        raise ValueError
    roots = [root, *sorted(set(p.resolve(strict=True) for p in extra))]
    if any(not p.is_relative_to(root) or not p.is_dir() for p in roots) or len(
        roots
    ) != len(set(roots)):
        raise ValueError
    sources = {"inbox": source(root, reader), "guard": source(root, guard)}
    if sources["inbox"] == sources["guard"]:
        raise ValueError
    profiles = destinations(config)
    if not profiles:
        raise ValueError
    python, library = installed_runtime(config.home, "inbox")
    if Path(python).parents[2] != (config.data / "runtime").resolve():
        raise ValueError("unmanaged_launcher")
    return {
        "v": 1,
        "roots": list(map(str, roots)),
        **sources,
        "python": python,
        "library": library,
        "runtime": sha(_adapter(library)),
        "targets": [[p.provider, str(p.path)] for p in profiles],
        "native": {
            str(p): {
                name: native(
                    p, name, sources["inbox"]["path"], sources["guard"]["path"]
                )
                for name in ("codex", "claude")
            }
            for p in roots
        },
    }


def entry(
    doc: Object, home: Path, target: Destination, event: str
) -> settings.Registration:
    """The bootstrap checks the reviewed module before it reads any event."""
    provider = target.provider
    root = doc["roots"][0]
    key = inbox.identity(Path(root))
    marker = f"{MARKER}-{key}-{event}"
    digest = sha(encode(doc))
    argv = [
        doc["python"],
        "-I",
        "-S",
        "-B",
        "-c",
        inbox.RUN,
        str(home / "adapter.py"),
        doc["runtime"],
        str(home),
        digest,
        provider,
        event,
        inbox.identity(target.path),
    ]
    if (
        not all(arg.replace("\n", "").isprintable() for arg in argv)
        or not root.isprintable()
    ):
        raise ValueError
    acp = provider == "antigravity"
    prefix = f"# {marker}\n"
    q = shlex.quote(root)
    fallback = "printf '%s\\n' '{}'" if acp else ":"
    command = (
        prefix
        + f'case "$PWD" in {q}|{q}/*) exec '
        + shlex.join(argv)
        + f" ;; *) {fallback} ;; esac"
    )
    handler: Object = {"type": "command", "command": command, "timeout": 10}
    if provider == "codex" and event != "PreToolUse":
        handler["additionalContextLimit"] = 10000
    spec: Object = handler if acp and event != "PreToolUse" else {"hooks": [handler]}
    if event == "PreToolUse":
        spec["matcher"] = ACP_TOOLS if acp else TOOLS
    return settings.Registration(event, (marker,), spec, marker if acp else "hooks")


def approved(config: paths.HarnessPaths, root: Path) -> Path:
    return config.config / "inbox" / (inbox.identity(root) + ".json")


def load(path: Path) -> Object:
    record = files.read_state(path)
    if not isinstance(record, dict) or not isinstance(record.get("policy"), dict):
        raise ValueError
    doc = cast(Object, record["policy"])
    if (
        doc["v"] != 1
        or sha(encode(doc)) != record.get("sha256")
        or path.stem != inbox.identity(Path(doc["roots"][0]))
    ):
        raise ValueError
    return doc


def verify(doc: Object, config: paths.HarnessPaths) -> None:
    root, *extra = map(Path, doc["roots"])
    fresh = policy(
        config, root, extra, Path(doc["inbox"]["path"]), Path(doc["guard"]["path"])
    )
    if encode(fresh) != encode(doc):
        raise ValueError


def codex_report(doc: Object, home: Path, target: Destination) -> tuple[bool, str]:
    roots = list(map(Path, doc["roots"]))
    rows = codex.listings(target.path.parent, roots)
    expected_roots = set(roots)
    specs = {ev: entry(doc, home, target, ev).entry for ev in inbox.EVENTS}
    found: set[Path] = set()
    trusted = 0
    count = 0
    for row in rows:
        folder = Path(row["cwd"]).resolve()
        if (
            folder in found
            or folder not in expected_roots
            or row.get("errors")
            or row.get("disabled")
        ):
            raise ValueError
        found.add(folder)
        for ev, spec in specs.items():
            desired = [
                (
                    "user",
                    target.path,
                    spec["hooks"][0]["command"],
                    spec.get("matcher", ""),
                )
            ]
            local = doc["native"][str(folder)]["codex"].get(ev)
            if local:
                desired.append(
                    (
                        "project",
                        folder / ".codex/hooks.json",
                        local["command"],
                        local["matcher"],
                    )
                )
            for scope, path, cmd, matcher in desired:
                count += 1
                matches = [
                    h
                    for h in row["hooks"]
                    if h["command"] == cmd
                    and h["source"] == scope
                    and h["eventName"] == ev[0].lower() + ev[1:]
                    and h["handlerType"] == "command"
                    and h["async"] is False
                    and (h["matcher"] or "") == matcher
                    and path.samefile(h["sourcePath"])
                ]
                if (
                    len(matches) == 1
                    and matches[0]["enabled"] is True
                    and matches[0]["trustStatus"] == "trusted"
                ):
                    trusted += 1
    ok = found == expected_roots and trusted == count
    label = f"{trusted}/{count} enabled and trusted across {len(roots)} roots"
    if not ok:
        label += ". Inspect the affected entries in the native Codex /hooks review"
    return ok, label


def observed(
    home: Path, target: Destination, doc: Object, events: tuple[str, ...]
) -> tuple[bool, str]:
    counts = {"observed": 0, "failed": 0, "native": 0, "pending": 0}
    for root in doc["roots"]:
        for ev in events:
            path = (
                home
                / "seen"
                / f"{inbox.identity(target.path)}-{inbox.identity(Path(root))}-{ev}"
            )
            if ev in doc["native"][root].get(target.provider, {}):
                counts["native"] += 1
                continue
            try:
                status = inbox.read_source(path).decode()
            except FileNotFoundError:
                status = "pending"
            counts[status] += 1
    return not counts["failed"], ", ".join(f"{n} {k}" for k, n in counts.items() if n)


def reconcile(
    config: paths.HarnessPaths, doc: Object, action: str
) -> tuple[list[Check], list[str]]:
    """All destinations are checked before the first one is touched. Each exchange is planned anew, against the settings and the
    receipt that the event before it has left."""
    root = Path(doc["roots"][0])
    path = approved(config, root)
    base = config.state / "inbox" / path.stem
    home = base / sha(encode(doc))
    remove = action == "remove"
    removal = fs.plan_removal(path, root=config.config) if remove else None
    write = action in ("add", "sync", "remove")
    profiles = destinations(config)
    if not remove:
        verify(doc, config)
    elif sorted([p.provider, str(p.path)] for p in profiles) != sorted(doc["targets"]):
        profiles = [
            Destination(provider, Path(name), provider)
            for provider, name in doc["targets"]
        ]

    def plan(target: Destination, ev: str) -> settings.Change:
        spec = entry(doc, home, target, ev)
        return settings.plan(
            target.path, base / "receipts" / ev, registration=spec, remove=remove
        )

    def order(target: Destination) -> tuple[str, ...]:
        events: tuple[str, ...] = (
            inbox.ACP_EVENTS if target.provider == "antigravity" else inbox.EVENTS
        )
        todo = tuple(reversed(events)) if remove else events
        plans = {ev: plan(target, ev) for ev in todo}
        if not remove and any(
            c.disabled or c.status == "moved" for c in plans.values()
        ):
            raise ValueError
        return recovery_order(target.path, plans)

    orders = {p: order(p) for p in profiles}
    changes: list[str] = []
    checks: list[Check] = []
    if write and not remove:
        seen_dir = config.ensure_state_dir(home / "seen")
        config.ensure_config_dir(path.parent)
        runtime = _adapter(doc["library"])
        if sha(runtime) != doc["runtime"]:
            raise ValueError
        if removed := files.sweep_stale_temps(seen_dir):
            changes.append(f"Removed {removed} stale inbox health staging file(s).")
        for dest, data in (
            (home / "adapter.py", runtime),
            (home / "approval.json", encode(doc)),
            (path, encode({"policy": doc, "sha256": sha(encode(doc))})),
        ):
            if not dest.exists() or inbox.read_source(dest) != data:
                files.atomic_write(dest, data)
                changes.append("Saved the reviewed workspace hook definition.")
    if not write:
        if sha(inbox.read_source(home / "adapter.py")) != doc[
            "runtime"
        ] or inbox.read_source(home / "approval.json") != encode(doc):
            raise ValueError
    for target, events in orders.items():
        name = target.name
        if write:
            for ev in events:
                change = plan(target, ev)
                if (
                    change.before != change.after
                    or change.receipt
                    or change.forget
                    or change.planned_stage
                ):
                    config.ensure_state_dir(change.state)
                    change.save()
                    changes.append(
                        f"{name} {ev} " + ("removed." if remove else "synchronized.")
                    )
        if remove:
            continue
        ready = all(
            (c := plan(target, ev)).status == "current" and not c.planned_stage
            for ev in events
        )
        text = "registered" if ready else "registration needs repair"
        if ready and target.provider == "codex":
            try:
                ready, text = codex_report(doc, home, target)
            except codex.NotHere as exc:
                ready, text = False, f"registered, but {exc}"
            except ERRORS:
                ready, text = False, "registered, native trust check unavailable"
        ok, seen = observed(home, target, doc, events)
        ready &= ok
        checks.append(
            Check(
                "hooks",
                f"hooks.{target.provider}",
                "ok" if ready else "you",
                f"{name} inbox and pre-tool guard, {text}. Last adapter results, {seen}.",
                ""
                if ready
                else "Review harness hooks status and the provider settings.",
            )
        )
    if removal:
        removal.apply()
    return checks, changes


def inspect(
    config: paths.HarnessPaths, *, repair: bool = False, workspace: Path | None = None
) -> tuple[list[Check], list[str]]:
    """Setup can restore a pinned registration. It cannot grant provider trust."""
    checks: list[Check] = []
    changes: list[str] = []
    directory = config.config / "inbox"
    if workspace is None:
        candidates = sorted(directory.glob("*.json"))
    else:
        folder = workspace.resolve()
        candidates = [
            p for d in (folder, *folder.parents) if (p := approved(config, d)).is_file()
        ][:1]
    for path in candidates:
        try:
            doc = load(path)
            if (
                workspace is not None
                and inbox.owner(workspace.resolve(), doc["roots"]) is None
            ):
                continue
            rows, updated = reconcile(config, doc, "sync" if repair else "status")
            checks.extend(rows)
            changes.extend(updated)
        except ERRORS:
            checks.append(
                Check(
                    "hooks",
                    "hooks.review",
                    "you",
                    "Workspace hooks or profiles have changed.",
                    "Review the scripts, profile settings and hook registrations before approving a new digest.",
                )
            )
    return checks, changes


def run(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="harness hooks", description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    loss = modes.add_parser(
        "loss", help="Inspect or register the separate shell check for discarded work."
    )
    loss.add_argument("change", choices=("show", "status", "add", "remove"))
    loss.add_argument("--agent", choices=("claude", "codex", "antigravity"))
    loss.add_argument("--dry-run", action="store_true")
    for action in ("add", "status", "sync", "remove"):
        sub = modes.add_parser(action)
        sub.add_argument("--workspace", type=Path, required=action in ("add", "remove"))
        if action == "add":
            sub.add_argument("--inbox", type=Path, required=True)
            sub.add_argument("--guard", type=Path, required=True)
            sub.add_argument("--include-root", type=Path, action="append", default=[])
            sub.add_argument(
                "--apply-sha256", help="Apply exactly the reviewed preview"
            )
        if action == "remove":
            sub.add_argument("--apply", action="store_true", required=True)
        if action == "status":
            sub.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    config = paths.resolve()
    if args.action == "loss":
        from functools import partial

        from . import review_hooks

        if args.dry_run and args.change not in ("add", "remove"):
            parser.error("--dry-run applies to add and remove")
        args.action = args.change
        return review_hooks.manage(
            "loss", partial(review_hooks.entry, "loss"), args, config
        )
    try:
        if args.action in ("status", "sync"):
            rows, changes = inspect(
                config, repair=args.action == "sync", workspace=args.workspace
            )
            if not rows:
                print(
                    json.dumps({"provider_hint": provider_hint(), "hooks": []})
                    if getattr(args, "json", False)
                    else "No approved workspace hooks found."
                )
                return 3
        else:
            root = args.workspace.resolve(strict=args.action == "add")
            if args.action == "add":
                doc = policy(config, root, args.include_root, args.inbox, args.guard)
                digest = sha(encode(doc))
                if args.apply_sha256 is None:
                    print("Preview only. Review both scripts and their provider scope.")
                    for target in destinations(config):
                        print(target.name, "will use its existing user profile.")
                    print("Adapter", doc["runtime"])
                    print("Inbox", doc["inbox"]["sha256"])
                    print("Guard", doc["guard"]["sha256"])
                    print(
                        len(doc["roots"]),
                        "roots,",
                        len(doc["targets"]),
                        "provider profiles.",
                    )
                    print(
                        "To install this exact plan, repeat with --apply-sha256", digest
                    )
                    return 0
                if digest != args.apply_sha256:
                    print("Preview changed. Inspect the new plan before installing.")
                    return 3
            else:
                doc = load(approved(config, root))
            rows, changes = reconcile(config, doc, args.action)
    except ERRORS:
        print(
            "Cannot verify workspace hooks. Check ownership, approved paths and provider settings."
        )
        return 3
    if getattr(args, "json", False):
        from dataclasses import asdict

        print(
            json.dumps(
                {
                    "provider_hint": provider_hint(),
                    "hooks": [asdict(row) for row in rows],
                }
            )
        )
    else:
        if args.action == "status":
            print("Provider detected in this shell,", provider_hint())
        for message in dict.fromkeys(changes):
            print(message)
        for row in rows:
            print(row.message, row.next)
        if args.action == "remove":
            print("Removed owned registrations. Existing project hooks are unchanged.")
    return 0 if all(row.state == "ok" for row in rows) else 3
