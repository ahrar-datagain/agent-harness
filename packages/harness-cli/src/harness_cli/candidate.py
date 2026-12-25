"""Inspect or change the ordered list of work being tried together."""

import argparse
import json
import math
import sqlite3
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from harness_core import (
    candidate,
    candidate_results,
    desk,
    paths,
    radar,
    work,
    workspace_policy,
)
from harness_core.errors import HarnessError


def _progress(result: dict[str, Any]) -> str:
    if result["state"] == "unconfirmed":
        return "results not confirmed · " + (
            result["message"] or "Check the attempt below."
        )
    return result["state"]


def _details(result: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    if result["plan_changed"]:
        lines.append(
            "  The plan changes in this candidate. The published plan still applies."
        )
    for test, source in result["platform_only"].items():
        lines.append(f"  {test} · {source}")
    for job in result["jobs"]:
        tool = f" · {job['tool']}" if job["tool"] else ""
        detail = job.get("message") or job["outcome"]
        lines.append(
            f"  {job['name']} · {job['machine']}{tool} · {job['state']} · {detail}"
        )
        if job.get("advice"):
            lines.append("  " + job["advice"])
        if job.get("removed") is False:
            lines.append("  The machine has not confirmed cleanup.")
    return lines


def _render(result: dict[str, Any]) -> str:
    if not result["ok"] and "members" not in result:
        return result["message"]
    checks = result.get("checks", {})
    lines = [f"DON'T · {said}" for said in result.get("donts", [])]
    if "message" in result:
        lines.append("Results not confirmed · " + result["message"])
    if checks:
        if len(result["release"]) > 1:
            count = sum(row["state"] == "passed" for row in checks["release"].values())
            lines.append(
                f"release · {result['release_state']} · {count} of {len(result['release'])} repositories passed"
            )
        for label in ("release", "testing"):
            if label == "testing" and result["release"] == result["testing"]:
                continue
            for key, tip in result[label].items():
                job = checks[label].get(key)
                status = _progress(job) if job else "unchecked"
                lines.append(f"{label} {tip[:12]} · {key} · {status}")
        lines.append(f"generation {result['generation']}")
    else:
        prefix = ""
        if not result["members"]:
            lines.append("No units accepted.")
        if result["retained"] and result["release"]:
            tips = ", ".join(tip[:12] for tip in result["release"].values())
            prefix = f"release {tips} · "
        state = (
            "not confirmed"
            if result.get("release_state") == "unconfirmed"
            else "unchecked"
        )
        lines.append(
            f"{prefix}{result['state']}, {state} · {result['generation'] or 'empty'}"
        )
    for key, base in result["base"].items():
        lines.append(f"{key} · published {base}")
        label = "Build on" if result["retained"] else "Preview only (disposable)"
        lines.append(f"  {label} {result['testing'][key]}")
        lines.append(f"  Release  {result['release'][key]}")
    for m in result["members"]:
        status = "included"
        if m["hold"]:
            by = f" by {m['held_by']}" if m["held_by"] else ""
            label = "held, but already on the line" if m["held_published"] else "held"
            status = f"{label}{by} · {m['hold']}"
        elif m["adds_nothing"]:
            status = (
                f"adds nothing · withdraw with harness candidate withdraw {m['unit']}"
            )
        lines.append(f"{m['unit']} · {m['owner']} · {status}")
        if result.get("accepted") == m["unit"]:
            for name, source in m["sources"].items():
                lines.append(f"  {name} · " + " ".join(source["commits"]))
                if source["shared"]:
                    lines.append("    Already supplied · " + " ".join(source["shared"]))
            if result.get("kept"):
                lines.append("  kept from before: " + ", ".join(result["kept"]))
        if m["start_after"]:
            shared = ", ".join(m["start_after"])
            lines.append(
                f"  Shares {shared} with {m['needs']}. To start after it, run `{m['recovery'][0]}`."
            )
        if m["blocked"]:
            if m["recovery"]:
                lines.append(
                    "  Set aside on both lines. This can restore withdrawn commits and keeps any hold. "
                    f"Run `{m['recovery'][0]}` to retry."
                )
            elif m["needs"]:
                lines.append(
                    f"  Set aside on both lines. This unit returns with {m['needs']}."
                )
            elif key := m["clash_repo"]:
                lines.append(
                    f"  Set aside on both lines. In {key} run `git rebase --reapply-cherry-picks {result['base'][key]}` "
                    "on the writer's branch, resolve the conflict and accept it again."
                )
            else:
                lines.append(
                    "  Set aside on both lines. Correct the source and accept it again."
                )
    for notice in result.get("shared", []):
        lines.append(
            f"  {notice['held']} · {notice['repo']} · {notice['commit']} also comes with {notice['supplier']}, which is not held."
        )
    if ended := result.get("ended_hold"):
        lines.append(
            f"Withdrawal of {ended['unit']} ended the hold by {ended['by']} · {ended['reason']}"
        )
    for change in result.get("adopted", []):
        lines.append(
            f"{change['repo']} starts after {change['commit']} now. That commit comes with {change['unit']} alone and leaves with {change['unit']}."
        )
    if "restored" in result:
        lines.append("Back on Build on · " + ", ".join(result["restored"]))
    if "resumed" in result:
        lines.append(result["resumed"])
    for row in result.get("restored_commits", []):
        lines.append(
            f"  {row['repo']} · {row['unit']} restores {row['commit']}, omitted by the earlier publication."
        )
    for change in result.get("transfers", []):
        lines.append(
            f"  {change['repo']} · {change['commit']} comes with {change['unit']} now, {change['former']} no longer supplies it."
        )
    for label, group in checks.items():
        if label == "testing" and result["release"] == result["testing"]:
            continue
        for key, job in group.items():
            lines.append(f"{label} · {key}")
            lines.extend(_details(job))
    return "\n".join(lines)


def _workspace(config: paths.HarnessPaths) -> Path:
    """Keep a repository's own policy when its parent has none."""
    here = Path.cwd()
    root = next((p for p in (here, *here.parents) if (p / ".git").exists()), None)
    if root is not None:
        if (root / ".harness.toml").is_file() and not (
            root.parent / ".harness.toml"
        ).is_file():
            return root
    return radar.resolve_workspace(config=config)


def _remedy(code: str) -> str:
    reasons = {
        "candidate_settings_invalid": "Check the published .harness.toml file.",
        "candidate_unknown_unit": "That unit is not on the line.",
        "candidate_changed": "Another writer changed this candidate.",
        "candidate_inputs_changed": "The source or published line moved during preparation.",
        "candidate_invalid_action": "Supply a non-empty reason for a hold.",
        "candidate_repository_ambiguous": "Name the workspace with --workspace.",
        "candidate_repositories_changed": "A repository used by this candidate is missing.",
        "candidate_corrupt": "The stored candidate cannot be read. Inspect its work database.",
        "candidate_version_unknown": "This candidate was written by another version.",
        "candidate_external_merge_driver": "This repository has a merge driver of its own, and a candidate never runs one.",
        "candidate_base_rewritten": "The published line was rewritten. Inspect its history.",
        "land_non_linear_migrations": "Resolve the competing migration heads on the writer's branch.",
    }
    return (
        reasons.get(code, "Could not verify the candidate inputs.")
        + " Run harness candidate status before retrying."
    )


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
        "check",
        "run",
    ):
        p = sub.add_parser(action, allow_abbrev=False)
        p.add_argument("--workspace", type=Path)
        p.add_argument("--json", action="store_true")
        if action in ("status", "check"):
            p.add_argument(
                "--timeout",
                type=float,
                default=candidate_results.DEFAULT_TIMEOUT,
                metavar="SECONDS",
            )
        if action == "run":
            p.add_argument("--on", required=True, metavar="MACHINE")
        if action in ("check", "run"):
            p.add_argument("unit", choices=("testing", "release"))
        elif action not in ("status", "refresh"):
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
            workspace = opts.workspace or _workspace(config)
            timeout = getattr(opts, "timeout", candidate_results.DEFAULT_TIMEOUT)
            if not math.isfinite(timeout) or timeout <= 0:
                cli.error("--timeout needs a positive number of seconds")
            result = candidate.run(
                config,
                workspace,
                radar.current_actor(),
                opts.action,
                timeout=timeout,
                machine=getattr(opts, "on", ""),
                unit=getattr(opts, "unit", ""),
                owner=getattr(opts, "owner", None) or "",
                sources=getattr(opts, "source", ()),
                reason=getattr(opts, "reason", ""),
                again=getattr(opts, "again", False),
                rechain=getattr(opts, "rechain_migrations", False),
                expected=getattr(opts, "expect", None) or "",
            )
            if opts.action == "accept" and not opts.json:
                result["accepted"] = opts.unit
            # Read last. It stops nothing, and what was accepted stays so if it can't be read.
            if donts := desk.donts(config.state, radar.current_actor().thread_id):
                result["donts"] = donts
    except HarnessError as exc:
        result = {
            "ok": False,
            "code": exc.code,
            "message": exc.said
            if isinstance(exc, (work.LocalRefusal, workspace_policy.InDoubt))
            else _remedy(exc.code),
        }
        if isinstance(exc, candidate.Clash):
            result.update(exc.report)
        if "http_status" in exc.detail:
            result["http_status"] = exc.detail["http_status"]
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        result = {
            "ok": False,
            "code": "candidate_unavailable",
            "message": f"Cannot read or prepare the candidate ({type(exc).__name__}).",
        }
    print(json.dumps(result) if opts.json else _render(result))
    return 0 if result["ok"] else 3
