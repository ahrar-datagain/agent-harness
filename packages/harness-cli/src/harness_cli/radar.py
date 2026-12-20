"""CLI commands for live shared-checkout radar, auto-brief, and safe landing checks."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

from harness_core import leak, paths, radar
from harness_core.guard import settings

from . import private_list, review_hooks


def hook_entry(
    event: str, root: Path, is_codex: bool, acp: bool = False
) -> settings.Registration:
    return review_hooks.entry("radar", event, root, is_codex, acp)


def _resolve_ws(explicit: Path | None, config: paths.HarnessPaths) -> Path:
    if explicit is not None:
        return explicit.resolve()
    return radar.resolve_workspace(config=config)


def run_radar(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness radar",
        description="Live git-aware shared-checkout radar: track active thread claims, collisions, and dirty hotspots.",
    )
    cli.add_argument(
        "--workspace", type=Path, help="Workspace root (auto-detected by default)."
    )
    cli.add_argument("--json", action="store_true", help="Print JSON output.")
    sub = cli.add_subparsers(dest="action")

    sub.add_parser(
        "status",
        help="Show active threads, claimed files, collisions, and dirty hotspots.",
    )
    sub.add_parser("who", help="Alias for status.")

    claim = sub.add_parser(
        "claim", help="Claim one or more workspace paths for this thread."
    )
    claim.add_argument(
        "paths", nargs="+", help="Relative or absolute paths inside the workspace."
    )
    claim.add_argument(
        "--goal", default="", help="Short 1-line goal for peer visibility."
    )

    rel = sub.add_parser(
        "release", help="Release claimed paths (or all claims for this thread)."
    )
    rel.add_argument(
        "paths", nargs="*", help="Specific paths to release; omit to release all."
    )
    rel.add_argument(
        "--thread", help="Release claims for a specific thread ID instead of current."
    )

    sub.add_parser("prune", help="Remove expired radar claims.")

    cfg_cmd = sub.add_parser(
        "config", help="View or update per-workspace radar settings."
    )
    cfg_cmd.add_argument(
        "--lease-minutes",
        type=int,
        help="Inactivity lease expiry in minutes (5-10080).",
    )
    cfg_cmd.add_argument(
        "--scratch-warn-mb",
        type=int,
        help="/dev/shm warning threshold in MB (16-65536).",
    )
    toggle = cfg_cmd.add_mutually_exclusive_group()
    toggle.add_argument(
        "--enable",
        action="store_true",
        help="Enable radar advisory hooks in this workspace.",
    )
    toggle.add_argument(
        "--disable",
        action="store_true",
        help="Disable radar advisory hooks in this workspace.",
    )

    hooks_cmd = sub.add_parser(
        "hooks",
        help="Manage advisory-only (zero PreToolUse) radar hooks across Claude, Codex, and Antigravity.",
    )
    hsub = hooks_cmd.add_subparsers(dest="hook_action", required=True)
    for name in ("show", "add", "status", "remove"):
        hp = hsub.add_parser(name)
        hp.add_argument("--agent", choices=("claude", "codex", "antigravity"))
        if name in ("add", "remove"):
            hp.add_argument("--dry-run", action="store_true")

    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    action = opts.action or "status"

    if action == "hooks":
        hook_opts = argparse.Namespace(
            action=opts.hook_action,
            agent=opts.agent,
            dry_run=getattr(opts, "dry_run", False),
        )
        return review_hooks.manage("radar", hook_entry, hook_opts, config)

    ws = _resolve_ws(opts.workspace, config)
    actor = radar.current_actor()

    if action == "claim":
        claimed, collisions = radar.claim_paths(
            config, ws, actor, opts.paths, goal=opts.goal, source="manual"
        )
        out: dict[str, Any] = {
            "workspace": str(ws),
            "thread_id": actor.thread_id,
            "claimed": claimed,
            "collisions": [
                {
                    "path": c.path,
                    "thread_id": c.thread_id,
                    "provider": c.provider,
                    "goal": c.goal,
                }
                for c in collisions
            ],
        }
        if opts.json:
            print(json.dumps(out))
        else:
            print(f"Claimed {len(claimed)} path(s) for {actor.thread_id} in {ws.name}.")
            if collisions:
                print("WARNING — active peer collisions (steer owner to coordinate):")
                for c in collisions:
                    goal = f" ({c.goal})" if c.goal else ""
                    print(f"  ! {c.path} -> {c.thread_id}{goal}")
        return 3 if collisions else 0

    if action == "release":
        target_thread = opts.thread or actor.thread_id
        removed = radar.release_paths(config, ws, target_thread, opts.paths or None)
        if opts.json:
            print(
                json.dumps(
                    {
                        "workspace": str(ws),
                        "thread_id": target_thread,
                        "released": removed,
                    }
                )
            )
        else:
            print(f"Released {removed} claim(s) for {target_thread} in {ws.name}.")
        return 0

    if action == "prune":
        removed = radar.prune_expired(config, ws)
        if opts.json:
            print(json.dumps({"workspace": str(ws), "pruned": removed}))
        else:
            print(f"Pruned {removed} expired claim(s) in {ws.name}.")
        return 0

    if action == "config":
        enabled_arg: bool | None = None
        if opts.enable:
            enabled_arg = True
        elif opts.disable:
            enabled_arg = False
        saved = radar.configure(
            config,
            ws,
            lease_minutes=opts.lease_minutes,
            scratch_warn_mb=opts.scratch_warn_mb,
            enabled=enabled_arg,
        )
        if opts.json:
            print(json.dumps({"workspace": str(ws), "settings": saved}))
        else:
            print(
                f"Radar settings ({ws.name}): enabled={saved['enabled']} "
                f"lease_minutes={saved['lease_minutes']} scratch_warn_mb={saved['scratch_warn_mb']}"
            )
        return 0

    # status / who
    snap = radar.snapshot(config, ws, self_thread=actor.thread_id)
    if opts.json:
        print(json.dumps(snap))
    else:
        print(radar.format_radar_text(snap))
    return 3 if snap["collisions"] else 0


def run_brief(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness brief",
        description="Print a compact (<10-line) situational brief for the current workspace.",
    )
    cli.add_argument(
        "--workspace", type=Path, help="Workspace root (auto-detected by default)."
    )
    cli.add_argument("--json", action="store_true", help="Print JSON output.")
    cli.add_argument(
        "--quiet-if-clean",
        action="store_true",
        help="Emit nothing if there are no active peers, collisions, warnings, or large dirty buildup.",
    )
    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws = _resolve_ws(opts.workspace, config)
    actor = radar.current_actor()
    text, data = radar.build_brief(
        config,
        ws,
        self_thread=actor.thread_id,
        quiet_if_clean=opts.quiet_if_clean,
    )
    if opts.json:
        print(json.dumps({"brief": text, "snapshot": data}))
    elif text:
        print(text)
    return 0


def run_land_check(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness land-check",
        description="Pre-landing safety check for path-scoped commits on a shared checkout.",
    )
    cli.add_argument(
        "paths",
        nargs="*",
        help="Paths to verify (defaults to this thread's active Radar claims).",
    )
    cli.add_argument(
        "--workspace", type=Path, help="Workspace root (auto-detected by default)."
    )
    cli.add_argument("--json", action="store_true", help="Print JSON output.")
    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws = _resolve_ws(opts.workspace, config)
    actor = radar.current_actor()
    private, _notice = private_list.read(None, required=False)
    ruleset = leak.Ruleset.local(private)
    report = radar.land_check(config, ws, actor, opts.paths, ruleset=ruleset)
    if opts.json:
        print(json.dumps(report))
    else:
        targets = cast(list[str], report["targets"])
        collisions = cast(list[dict[str, Any]], report["collisions"])
        leaks = cast(list[dict[str, Any]], report["leak_hits"])
        scratch = cast(list[dict[str, Any]], report["scratch_warnings"])
        if not targets:
            print(
                "No target paths provided and no active Radar claims for this thread. "
                "Pass paths explicitly: harness land-check <path> ..."
            )
            return 2
        status = "OK" if report["ok"] else "BLOCKED"
        print(
            f"land-check: {status} ({len(targets)} path(s), "
            f"{len(collisions)} peer collision(s), {len(leaks)} leak hit(s), "
            f"{report['unrelated_dirty_count']} unrelated dirty file(s))"
        )
        for col in collisions:
            peers = ", ".join(p["thread_id"] for p in col["peers"])
            print(f"  [collision] {col['path']} is claimed by active peer: {peers}")
        for hit in leaks[:10]:
            print(
                f"  [leak] {hit['path']}:{hit['line']}:{hit['col']} ({hit['pattern']})"
            )
        for miss in cast(list[str], report["missing"])[:10]:
            print(f"  [missing] {miss}")
        if scratch:
            top = scratch[0]
            print(
                f"  [scratch] {top['path']} ({top['size_mb']} MB, {top['age_hours']}h old)"
            )
        if report["ok"] and report["safe_git_add"]:
            print(f"Safe path-scoped stage: {report['safe_git_add']}")
    return 0 if report["ok"] else 3
