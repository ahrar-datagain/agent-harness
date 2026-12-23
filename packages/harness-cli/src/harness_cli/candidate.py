"""Inspect or change the ordered list of work being tried together."""

import argparse
import json
import sqlite3
import subprocess
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from harness_core import (
    candidate,
    candidate_results,
    paths,
    radar,
    work,
    workspace_policy,
)
from harness_core.errors import HarnessError


def _progress(result: dict[str, Any]) -> str:
    if result["state"] == "passed":
        return "green"
    if result["state"] == "stale":
        return "required checks or repository changed · run a new check"
    counts = Counter(job["result"] for job in result["jobs"])
    passed = counts.pop("success", 0)
    return (
        f"{result['state']} · {passed} of {len(result['jobs'])} checks passed"
        + "".join(f", {count} {name}" for name, count in sorted(counts.items()))
    )


def _details(result: dict[str, Any]) -> list[str]:
    lines = [f"  {result['url']} · request {result['request']}"]
    if result.get("plan_limited"):
        lines.append("  This repository's plan has no branch rules. Counting all jobs.")
    elif result["fallback"]:
        lines.append("  No required checks in the branch rules. Counting all jobs.")
    for job in result["jobs"]:
        if job["result"] != "success":
            lines.append(f"  {job['name']} · {job['result']}")
    if result["logs"] not in ("available", "not needed"):
        lines.append(f"  Failure logs · {result['logs']}")
    for failure in result["failures"]:
        item = f"  {failure['id']} · {failure['test']} · {failure['reason']}"
        if known := failure.get("known"):
            item += f" · known until {known['until']} · {known['owner']}"
        lines.append(item)
    return lines


def _render(result: dict[str, Any]) -> str:
    if "tips" in result:
        return "\n".join(
            [
                f"{result['label']} request {result['request']}",
                *(f"  {key} {tip}" for key, tip in result["tips"].items()),
            ]
        )
    if "latest" in result:
        label = "Recorded" if result["latest"] else "Historical attempt"
        return "\n".join(
            [f"{label} {result['tip'][:12]} · {_progress(result)}", *_details(result)]
        )
    if "until" in result:
        return f"Known until {result['until']} · {result['owner']} · still failing"
    if not result["ok"]:
        return result["message"]
    checks = result.get("checks", {})
    lines: list[str] = []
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
        lines.append(f"Generation {result['generation'] or 'empty'}")
    else:
        prefix = ""
        if result["retained"]:
            tips = ", ".join(tip[:12] for tip in result["release"].values())
            prefix = f"release {tips} · "
        lines.append(
            f"{prefix}{result['state']}, unchecked · {result['generation'] or 'empty'}"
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
            status = f"held{by} · {m['hold']}"
        if m["adds_nothing"]:
            status = (
                f"adds nothing · withdraw with harness candidate withdraw {m['unit']}"
            )
        lines.append(f"{m['unit']} · {m['owner']} · {status}")
        if result.get("accepted") == m["unit"]:
            for name, source in m["sources"].items():
                lines.append(f"  {name} · " + " ".join(source["commits"]))
    for label, group in checks.items():
        if label == "testing" and result["release"] == result["testing"]:
            continue
        for key, job in group.items():
            lines.append(f"{label} · {key}")
            lines.extend(_details(job))
    return "\n".join(lines)


def _workspace(config: paths.HarnessPaths) -> Path:
    """Without team enrollment the shared resolver groups neighbouring host worktrees."""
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


def _remedy(code: str) -> str:
    if code.startswith("candidate_github"):
        return "GitHub could not confirm the checks. Retry the run and attempt."
    reasons = {
        "candidate_unknown_unit": "That unit is not on the line.",
        "candidate_changed": "Another writer changed this candidate.",
        "candidate_inputs_changed": "The source or published line moved during preparation.",
        "candidate_invalid_action": "Supply a non-empty reason for a hold.",
        "candidate_repository_ambiguous": "Name the workspace with --workspace.",
        "candidate_repositories_changed": "A repository used by this candidate is missing.",
        "candidate_corrupt": "The stored candidate cannot be read. Inspect its work database.",
        "candidate_version_unknown": "Use the harness version that wrote the candidate.",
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
        "record",
        "known",
    ):
        p = sub.add_parser(action, allow_abbrev=False)
        p.add_argument("--workspace", type=Path)
        p.add_argument("--json", action="store_true")
        if action in ("record", "known"):
            p.add_argument("--repo", default="")
            if action == "record":
                p.add_argument("request")
                p.add_argument("--github", type=int)
                p.add_argument("--attempt", type=int)
            else:
                p.add_argument("failure")
                p.add_argument("--from", dest="request", required=True)
                p.add_argument("--until", required=True)
                p.add_argument("--owner", required=True)
            continue
        if action == "check":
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
            if opts.action in ("known", "record"):
                store, _ = candidate.locate(config, workspace)
                if opts.action == "record":
                    result = candidate_results.record(
                        store, opts.request, opts.repo, opts.github, opts.attempt
                    )
                else:
                    result = candidate_results.known(
                        store,
                        opts.request,
                        opts.repo,
                        opts.failure,
                        opts.owner,
                        opts.until,
                    )
            else:
                result = candidate.run(
                    config,
                    workspace,
                    radar.current_actor(),
                    opts.action,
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
    except HarnessError as exc:
        result = {
            "ok": False,
            "code": exc.code,
            "message": exc.said
            if isinstance(exc, work.LocalRefusal)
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
