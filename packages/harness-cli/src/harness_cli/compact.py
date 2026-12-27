"""Show the thread's edits, what small conversations cost, and manage Claude Code's compaction advice."""

import argparse
import json
import os
import shlex
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

from harness_core import compact, files, fs, packet, paths
from harness_core.guard import settings
from harness_core.guard.settings import PROBLEMS, recovery_order

from . import review_hooks
from .discovery import agent_home

MARKER = "agent-harness-compact-v1"
START = "import sys; sys.path.append(sys.argv[1]); from harness_core.compact import hook; hook()"
DEFAULTS = {"soft": 200_000, "step": 50_000}
RESERVE = 33_000
WINDOW = 500_000
"""When Claude sums up a conversation, where its settings don't say it. A smaller window of a model counts first. Counted over 59,381
steps on 26 Dec 2026: 300,000 costs the same as this and sums up every 26 steps instead of every 68. 700,000 costs 17 % more."""


def entry(
    event: str, root: Path, conf: dict[str, int], projects: Path
) -> settings.Registration:
    marker = f"{MARKER}-{event}"
    argv = [
        sys.executable,
        "-I",
        "-S",
        "-B",
        "-c",
        START,
        str(Path(compact.__file__).resolve().parents[1]),
        event,
        str(root),
        str(conf["soft"]),
        str(conf["step"]),
        str(projects),
    ]
    if not all(s.isprintable() for s in argv):
        raise ValueError
    handler = {
        "type": "command",
        "command": f"# {marker}\nexec " + shlex.join(argv),
        "timeout": review_hooks.limit(event),
    }
    spec: dict[str, Any] = {"hooks": [handler]}
    if event == "PostToolUse":
        spec["matcher"] = "^(" + "|".join(compact.TOOLS) + ")$"
    elif event == "SessionStart":
        spec["matcher"] = "compact"
    return settings.Registration(
        event, (MARKER, "from harness_core.compact import hook"), spec, "hooks"
    )


def load(root: Path) -> dict[str, int]:
    data = files.read_state(root / "config.json", default={})
    if not isinstance(data, dict) or data.get("v", 1) != 1:
        raise ValueError
    conf = {k: data.get(k, v) for k, v in DEFAULTS.items()}
    return valid(conf)


def valid(conf: dict[str, Any]) -> dict[str, int]:
    soft, step = conf["soft"], conf["step"]
    if type(soft) is not int or type(step) is not int or soft < 10_000 or step < 10_000:
        raise ValueError
    return {"soft": soft, "step": step}


def windows(path: Path) -> list[tuple[str, int]]:
    """Configured auto-compact windows: top level, per model, and the environment override."""
    found: list[tuple[str, int]] = []
    try:
        data = json.loads(path.read_bytes())
    except OSError, ValueError:
        data = {}
    data = cast(dict[str, Any], data) if isinstance(data, dict) else {}
    if type(top := data.get("autoCompactWindow")) is int:
        found.append(("autoCompactWindow", top))
    models = data.get("modelSettings")
    for model, conf in cast(
        dict[str, Any], models if isinstance(models, dict) else {}
    ).items():
        if (
            isinstance(conf, dict)
            and type(w := cast(dict[str, Any], conf).get("autoCompactWindow")) is int
        ):
            found.append((f"modelSettings.{model}", w))
    env = os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "")
    if env.isdigit():
        found.append(("CLAUDE_CODE_AUTO_COMPACT_WINDOW", int(env)))
    return found


def for_home(
    config: paths.HarnessPaths, path: Path, action: str, dry: bool, conf: dict[str, int]
) -> bool:
    root = config.state / "compact"
    projects = Path(os.path.realpath(path.parent / "projects"))
    remove = action == "remove"
    if not remove and review_hooks.by_listener(path, "compact"):
        print("The listener answers for it, see harness listener.")
        return action == "show" or dry or _said(root, path, action, conf)
    runtime = None if remove else review_hooks.installed_runtime(config.home, "compact")
    preview = action == "show" or dry
    order = tuple(reversed(compact.EVENTS)) if remove else compact.EVENTS

    def plan(event: str) -> settings.Change:
        spec = review_hooks.bind(entry(event, root, conf, projects), runtime)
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
                spec = review_hooks.bind(entry(ev, root, conf, projects), runtime)
                print(settings.compact({spec.container: {ev: [spec.entry]}}))
        return True
    # Validate shared state before editing the first event, then check the
    # same parent and children again before removing them.
    cleanup = None
    if remove and any(
        c.before != c.after or c.removal_applied for c in changes.values()
    ):
        with fs.SafeDir.open(root, root=config.state) as area:
            cleanup = (
                os.fstat(area.fd),
                area.info("sessions", directory=True),
                area.info("config.json"),
            )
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
        # Shared state goes only with an installation this call actually removed.
        if cleanup is not None:
            parent, sessions, thresholds = cleanup
            with fs.SafeDir.open(root, root=config.state, expected=parent) as area:
                if sessions is not None:
                    area.remove_tree("sessions", sessions)
                if thresholds is not None:
                    area.remove_file("config.json", thresholds)
            print("Removed. Session checkpoints and saved thresholds deleted.")
        else:
            print("Absent here. Shared checkpoints and thresholds kept.")
        return True
    if any((c := plan(ev)).status != "current" or c.planned_stage for ev in order):
        print("Missing, changed or interrupted. Inspect harness compact show.")
        return False
    print("Three entries registered.")
    return _said(root, path, action, conf)


def _said(root: Path, path: Path, action: str, conf: dict[str, int]) -> bool:
    print(f"Advice from {conf['soft']:,} tokens, then every {conf['step']:,} more.")
    configured = windows(path)
    for name, window in configured:
        if window - RESERVE <= conf["soft"]:
            print(
                f"Warning: {name} = {window:,} compacts near {window - RESERVE:,}, at or below the advice point."
            )
        elif action == "status":
            print(f"{name} = {window:,}")
    if not configured:
        print(
            "No auto-compact window configured here; the effective threshold is unknown."
        )
    if (root / "disabled").exists():
        print(
            "Compaction hooks are disabled by the compact/disabled file. No advice or checkpoints will run."
        )
        return action != "status"
    return True


def run(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(prog="harness compact", description=__doc__)
    modes = cli.add_subparsers(dest="action", required=True)
    modes.add_parser("files", help="Show all files this thread edited, by checkout.")
    modes.add_parser("packets", help="What the pieces cost that began with a small conversation, and those that did not, on all machines.")  # fmt: skip
    for name in ("show", "add", "status", "remove"):
        sub = modes.add_parser(name)
        sub.add_argument("--agent", choices=("claude",))
        if name in ("add", "remove"):
            sub.add_argument("--dry-run", action="store_true")
        if name == "add":
            sub.add_argument("--soft", type=int)
            sub.add_argument("--step", type=int)
    opts = cli.parse_args(argv)
    config = paths.resolve()
    if opts.action == "files":
        print(compact.own_work(config.state, full=True))
        return 0
    if opts.action == "packets":
        now = time.time()
        waits = packet.count(config.state, now)
        said = packet.everywhere(config, now)
        for line in packet.summary(said):
            print(line)
        print(f"Counted on {len(said)} machines. {waits} moments are still open here. See docs/compact.md, and harness bench for the comparison.")  # fmt: skip
        return 0
    root = config.state / "compact"
    try:
        conf = load(root)
        if opts.action == "add":
            given = {"soft": opts.soft, "step": opts.step}
            conf = valid({k: conf[k] if v is None else v for k, v in given.items()})
    except PROBLEMS:
        print("Invalid compact settings. Use --soft and --step of at least 10000.")
        return 3
    print("Claude Code")
    try:
        path = agent_home(config.home, "CLAUDE_CONFIG_DIR") / "settings.json"
        if not os.path.lexists(path.parent):
            print("No agent home.")
            return 3
        good = for_home(
            config, path, opts.action, getattr(opts, "dry_run", False), conf
        )
        # Save thresholds only once the hooks carrying them are in place.
        if good and opts.action == "add" and not opts.dry_run:
            config.ensure_state_dir(root)
            files.update_state(root / "config.json", lambda _: {"v": 1, **conf})
        return 0 if good else 3
    except PROBLEMS:
        print("Incomplete. Check agent settings, ownership and previous edits.")
        return 3
