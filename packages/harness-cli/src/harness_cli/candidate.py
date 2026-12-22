"""Inspect or change the ordered list of work being tried together."""

import argparse
import json
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from harness_core import candidate, paths, radar, work, workspace_policy
from harness_core.errors import HarnessError


def _render(result: dict[str, Any]) -> str:
    if not result["ok"]:
        return result["message"]
    lines = [f"{result['state']}, unchecked · {result['generation'] or 'empty'}"]
    for key, base in result["base"].items():
        lines.append(f"{key} · published {base}")
        label = "Build on" if result["retained"] else "Preview only (disposable)"
        lines.append(f"  {label} {result['testing'][key]}")
        lines.append(f"  Release  {result['release'][key]}")
    for m in result["members"]:
        status = f"held by {m['held_by']} · {m['hold']}" if m["hold"] else "included"
        lines.append(f"{m['unit']} · {m['owner']} · {status}")
    return "\n".join(lines)


def _workspace(config: paths.HarnessPaths) -> Path:
    """A host can store many independent linked checkouts in the same folder."""
    here = Path.cwd()
    root = next((p for p in (here, *here.parents) if (p / ".git").exists()), None)
    if root is not None:
        canonical = radar.canonical_workspace(root)
        if canonical != root and canonical.name != root.name:
            return root
        if (root / ".harness.toml").is_file() and not (
            root.parent / ".harness.toml"
        ).is_file():
            return root
    return radar.resolve_workspace(config=config)


def run(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness candidate",
        allow_abbrev=False,
        description="Build and inspect exact commits without moving a checkout or pushing.",
    )
    sub = cli.add_subparsers(dest="action", required=True)
    for action in (
        "status",
        "preview",
        "accept",
        "hold",
        "include",
        "withdraw",
        "refresh",
    ):
        p = sub.add_parser(action, allow_abbrev=False)
        p.add_argument("--workspace", type=Path)
        p.add_argument("--json", action="store_true")
        if action not in ("status", "refresh"):
            p.add_argument("unit")
        if action in ("preview", "accept"):
            p.add_argument(
                "--source", action="append", required=True, metavar="[REPO=]REF"
            )
            p.add_argument("--owner", required=action == "accept")
            p.add_argument("--rechain-migrations", action="store_true")
        if action == "accept":
            p.add_argument("--again", action="store_true")
        if action == "hold":
            p.add_argument("--reason", required=True)
        if action != "status":
            p.add_argument("--expect", metavar="GENERATION")
    opts = cli.parse_args(argv)
    config = paths.resolve()
    result: dict[str, Any]
    try:
        with workspace_policy.command_scope():
            result = candidate.run(
                config,
                opts.workspace or _workspace(config),
                radar.current_actor(),
                opts.action,
                unit=getattr(opts, "unit", ""),
                owner=getattr(opts, "owner", None) or "",
                sources=getattr(opts, "source", ()),
                reason=getattr(opts, "reason", ""),
                again=getattr(opts, "again", False),
                rechain=getattr(opts, "rechain_migrations", False),
                expected=getattr(opts, "expect", None) or "",
                before_replace=lambda message: print(
                    message, file=sys.stderr, flush=True
                ),
            )
    except HarnessError as exc:
        result = {
            "ok": False,
            "code": exc.code,
            "message": exc.said if isinstance(exc, work.LocalRefusal) else exc.code,
        }
        if isinstance(exc, candidate.Clash):
            result.update(exc.report)
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        result = {
            "ok": False,
            "code": "candidate_unavailable",
            "message": f"Cannot read or prepare the candidate ({type(exc).__name__}).",
        }
    print(json.dumps(result) if opts.json else _render(result))
    return 0 if result["ok"] else 3
