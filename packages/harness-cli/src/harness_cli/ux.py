"""Plan a user task, measure it in a browser and check its outcome and effort."""

import argparse
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Never

from harness_core import paths
from harness_core.errors import HarnessError
from harness_core.guard import settings
from harness_core.ux import hooks
from harness_core.ux.evaluate import evaluate
from harness_core.ux.inventory import Patterns, inventory
from harness_core.ux.model import Plan, Review, Run, read
from harness_core.ux.release import Pinned, Release

from . import review_hooks


def entry(
    event: str, root: Path, is_codex: bool, acp: bool = False
) -> settings.Registration:
    return review_hooks.entry("ux", event, root, is_codex, acp)


class UXParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise HarnessError("ux_arguments")


def parser() -> argparse.ArgumentParser:
    cli = UXParser(prog="harness ux", description=__doc__, allow_abbrev=False)
    modes = cli.add_subparsers(dest="action", required=True)
    manage = modes.add_parser(
        "hooks",
        help="Preview or manage user-level hooks. Requires separate workspace activation.",
    )
    manage.add_argument("operation", choices=["show", "add", "status", "remove"])
    manage.add_argument("--agent", choices=("claude", "codex", "antigravity"))
    manage.add_argument("--dry-run", action="store_true")
    for action in ("enable", "disable", "pending", "acknowledge"):
        local = modes.add_parser(action, allow_abbrev=False)
        local.add_argument(
            "--root",
            type=Path,
            required=action in ("enable", "disable"),
            default=Path.cwd(),
        )
        if action == "enable":
            local.add_argument("--require-plan", action="store_true")
            local.add_argument(
                "--include-scripts",
                action="store_true",
                help="Include JavaScript and TypeScript helpers under a frontend root.",
            )
        if action == "acknowledge":
            local.add_argument("ticket")
    index = modes.add_parser(
        "inventory",
        help="Find migration candidates without executing project code.",
        allow_abbrev=False,
    )
    index.add_argument("--root", type=Path, default=Path.cwd())
    index.add_argument("--patterns", type=Path)
    index.add_argument(
        "--include-scripts",
        action="store_true",
        help="Include JavaScript and TypeScript helpers.",
    )
    index.add_argument(
        "--paths",
        action="store_true",
        help="Include private relative paths and pattern names.",
    )
    tasks = {
        "plan": "Validate the role, goal, outcome and effort policy. Optionally bind it for edits.",
        "inspect": "Inspect coverage or print a private goal-only brief.",
        "baseline": "Record an earlier run without treating observed defects as a release failure.",
        "walk": "Check a report from the browser collector against its plan.",
        "compare": "Compare matched candidate and baseline observations.",
        "review": "Apply independent ratings or prepare an unrated private form.",
        "verify": "Require the externally pinned QA inputs and read back their evidence.",
    }
    for name, description in tasks.items():
        cmd = modes.add_parser(
            name, allow_abbrev=False, help=description, description=description
        )
        cmd.add_argument("--plan", required=True, type=Path)
        if name == "plan":
            cmd.add_argument(
                "--bind",
                action="store_true",
                help="Bind the validated plan to this session and enabled workspace.",
            )
            cmd.add_argument("--root", type=Path, default=Path.cwd())
        if name == "inspect":
            cmd.add_argument(
                "--case",
                type=int,
                help="Return only this one-based participant in the brief.",
            )
            cmd.add_argument(
                "--brief",
                action="store_true",
                help="Show the private task and roles for an evaluator.",
            )
        if name in ("plan", "inspect"):
            continue
        cmd.add_argument("--run", required=True, type=Path)
        if name not in ("baseline", "walk"):
            cmd.add_argument("--baseline", type=Path)
        if name == "review":
            mode = cmd.add_mutually_exclusive_group(required=True)
            mode.add_argument("--review", type=Path)
            mode.add_argument(
                "--template",
                action="store_true",
                help="Print a private unrated form after the task.",
            )
        if name == "verify":
            cmd.add_argument("--review", required=True, type=Path)
        cmd.add_argument("--revision", required=name == "verify")
        if name == "verify":
            for key in ("plan", "run", "review", "baseline"):
                cmd.add_argument("--" + key + "-sha256", required=key != "baseline")
            cmd.add_argument("--evidence-dir", type=Path, required=True)
    return cli


def report(opts: argparse.Namespace) -> dict[str, object]:
    stage = opts.action
    if stage in ("enable", "disable", "pending", "acknowledge"):
        cfg = paths.resolve()
        state = cfg.state / "ux"
        if stage in ("enable", "disable"):
            mode = (
                "off"
                if stage == "disable"
                else "require"
                if opts.require_plan
                else "advisory"
            )
            cfg.ensure_state_dir(state)
            hooks.enable(
                state, opts.root, mode, scripts=getattr(opts, "include_scripts", False)
            )
            return {
                "status": "configured",
                "mode": mode,
                "registration": "check_separately",
            }
        state_info = hooks.local(state, opts.root, ack=getattr(opts, "ticket", None))
        return {
            "stage": stage,
            "status": "incomplete" if state_info["pending"] else "clear",
            "evidence": "not_checked",
            **state_info,
        }
    if stage == "inventory":
        patterns = read(opts.patterns, Patterns)[0] if opts.patterns else None
        return inventory(opts.root, patterns, opts.paths, scripts=opts.include_scripts)
    if stage == "verify":
        if (opts.baseline is None) != (opts.baseline_sha256 is None):
            raise HarnessError("ux_pin")
        release = Release(
            opts.revision,
            Pinned(opts.plan, opts.plan_sha256),
            Pinned(opts.run, opts.run_sha256),
            Pinned(opts.review, opts.review_sha256),
            Pinned(opts.baseline, opts.baseline_sha256) if opts.baseline else None,
            opts.evidence_dir,
        )
        return release.assess()[0]
    plan, digest = read(opts.plan, Plan)
    if stage in ("plan", "inspect"):
        data: dict[str, object] = {
            "stage": stage,
            "status": "valid",
            "plan_sha256": digest,
            "basis": plan.basis,
            "cases": len(plan.cases),
            "baseline": plan.baseline,
        }
        if getattr(opts, "bind", False):
            data.update(
                hooks.local(paths.resolve().state / "ux", opts.root, plan=digest)
            )
        case_number = getattr(opts, "case", None)
        if case_number is not None and (
            not opts.brief or not 1 <= case_number <= len(plan.cases)
        ):
            raise HarnessError("ux_invalid")
        if getattr(opts, "brief", False):
            return {
                "task": plan.task,
                "before": plan.before,
                "participants": [
                    {
                        "role": c.role,
                        "scope": c.scope,
                        "fixture": c.fixture,
                        "mode": c.mode,
                    }
                    for number, c in enumerate(plan.cases, 1)
                    if case_number is None or case_number == number
                ],
            }
        return data
    run, run_pin = read(opts.run, Run)
    baseline = None
    baseline_pin = None
    review = None
    if getattr(opts, "baseline", None):
        baseline, baseline_pin = read(opts.baseline, Run)
    if getattr(opts, "review", None):
        review, _ = read(opts.review, Review)
    template = getattr(opts, "template", False)
    result = evaluate(
        "compare" if template else stage,
        plan,
        digest,
        run,
        run_pin,
        before=baseline,
        baseline_pin=baseline_pin,
        review=review,
        revision=opts.revision,
    )
    if template:
        from harness_core.ux.evaluate import RATINGS

        if result["issues"] not in ([], ["cases"]):
            return result
        return {
            "schema": "harness-ux-review/1",
            "revision": run.revision,
            "plan": digest,
            "run": run_pin,
            "baseline": baseline_pin,
            "reviewer": None,
            "cases": [
                {
                    "id": case.id,
                    "evidence": None,
                    "goal_only": False,
                    **dict.fromkeys(RATINGS, "unseen"),
                }
                for case in plan.cases
            ],
        }
    return result


def run(argv: Sequence[str]) -> int:
    try:
        opts = parser().parse_args(argv)
        if opts.action == "hooks":
            opts.action = opts.operation
            return review_hooks.manage("ux", entry, opts, paths.resolve())
        data = report(opts)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        OverflowError,
        HarnessError,
        RuntimeError,
    ) as exc:
        code = exc.code if isinstance(exc, HarnessError) else ""
        advice = {
            "ux_arguments": "Check the command's --help for the required inputs.",
            "ux_pin": "Check the independently approved digests against these exact inputs.",
            "ux_session_unknown": "Run the command inside the agent session doing the work.",
            "ux_not_enabled": "This workspace is not enabled. Inspect harness ux hooks show before choosing a root.",
            "ux_ticket_changed": "An edit or plan change replaced the reminder. Read harness ux pending again.",
        }
        reason = code.removeprefix("ux_") if code in advice else "invalid"
        print(
            json.dumps(
                {
                    "status": "invalid",
                    "reason": reason,
                    "next": advice.get(
                        code,
                        "Check the file, schema and permissions against the guide in docs/ux.md.",
                    ),
                }
            )
        )
        return 2
    print(json.dumps(data, ensure_ascii=True, sort_keys=True, allow_nan=False))
    return 3 if data.get("status") in ("incomplete", "hold") else 0
