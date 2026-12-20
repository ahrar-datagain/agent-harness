"""One report for doctor and onboard, with no persistent setup state.

JSON v1: {schema: 1, command, exit_code, checks: [Check], changes: [string]}.
Each Check has section, code, state, message, next and note. New sections and
codes may be added. A note is optional even when its state is unknown. Checks
describe the last observation, changes only the work of this invocation.
"""

import argparse
import json
import sys
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass, field, replace
from importlib import util
from importlib.metadata import version
from pathlib import Path

from harness_core import paths, skills
from harness_core.errors import HarnessError
from harness_core.leak.scan import Scanner
from harness_core.skills import manifest, tree, validation

from . import guard, hooks, rules, t3_sync, ticket_hooks
from . import skills as authoring
from .discovery import Agent, InvalidAgentHome, locations, skill_homes
from .probes import Check, agent_checks, git_checks, t3_check

VALIDATE = "Run uv run harness skills validate for details."
RETRY = "Run uv run harness onboard."


@dataclass
class Links:
    root: Path
    release: skills.Manifest
    homes: list[skills.Home]
    state: Path
    scanner: Scanner

    def rows(self, *, repair: bool) -> Iterator[tuple[Path, str, skills.Row]]:
        issue, names, rows = authoring.check_homes(
            self.root,
            self.release,
            self.homes,
            state_dir=self.state,
            repair=repair,
        )
        if issue:
            raise HarnessError(issue)
        for row in rows:
            home = self.homes[row.home]
            name = names[row.skill]
            label = f"{home.provider} / {self.scanner.display(name)}"
            yield home.skills_dir / name, label, row


@dataclass
class Inspection:
    checks: list[Check] = field(default_factory=list[Check])
    links: Links | None = None
    root: Path | None = None
    agents: list[Agent] = field(default_factory=list[Agent])
    failed: bool = False

    def status(self) -> int:
        if self.failed:
            return 1
        return 3 if any(c.state != "ok" and not c.note for c in self.checks) else 0


def first_problem(
    root: Path, problems: list[validation.Problem], scanner: Scanner
) -> str:
    # A content error tells the author more than the accompanying stale manifest.
    problem = next(
        (p for p in problems if p.code != "skill_manifest_mismatch"), problems[0]
    )
    if problem.code == "skill_manifest_mismatch":
        try:
            old = manifest.decode(tree.read(root / "skills/manifest.json")).skills
            current = manifest.decode(
                skills.build_manifest(root, harness_version=version("harness-core"))
            ).skills
            changed = next(
                (
                    name
                    for name in sorted(old.keys() | current.keys())
                    if old.get(name) != current.get(name)
                ),
                None,
            )
            if changed:
                problem = replace(problem, path=changed)
        except OSError, HarnessError:
            # The validation finding still holds if the old inventory can't be decoded.
            pass
    return authoring.message(problem, scanner)


def validate(result: Inspection, root: Path) -> tuple[skills.Manifest, Scanner] | None:
    rules, notice = authoring.rules(argparse.Namespace(action="install"), quiet=True)
    if notice:
        result.checks.append(
            Check(
                "checkout",
                "checkout.private_names",
                "unknown",
                "Private names were not checked.",
                notice,
                True,
            )
        )
    scanner = Scanner(rules)
    review = validation.review(
        root, harness_version=version("harness-core"), ruleset=rules
    )
    if review.problems:
        result.checks.append(
            Check(
                "checkout",
                "checkout.validation",
                "you",
                first_problem(root, review.problems, scanner),
                VALIDATE,
            )
        )
        return None
    if review.release is None:
        raise HarnessError("skill_source_invalid")
    count = len(review.release.skills)
    result.checks.append(
        Check(
            "checkout",
            "checkout.validation",
            "ok",
            f"Validated {count} skill{'s' if count != 1 else ''}.",
        )
    )
    return review.release, scanner


def link_check(label: str, row: skills.Row) -> Check:
    action = authoring.link_action(row.action)
    if action and row.action.startswith("would_"):
        return Check("skills", "skills.link", "fix", f"{label}  {action}.", RETRY)
    if row.state == "ok":
        if row.action == "kept" and action:
            return Check("skills", "skills.link", "ok", f"{label}  {action}", note=True)
        return Check("skills", "skills.link", "ok", f"{label} is linked.")
    if (
        row.state
        in ("missing", "stale_link", "broken_link", "layout_mismatch", "drifted")
        or row.reason == "skill_pending"
    ):
        reason = "missing" if row.state == "missing" else "in need of repair"
        return Check(
            "skills", "skills.link", "fix", f"The link for {label} is {reason}.", RETRY
        )
    what, fix, code = authoring.link_refusal(row.reason, row.receipt_key)
    needs_user = row.state == "foreign" or code in (
        "skill_darwin_copy_unsupported",
        "skill_identity_unsupported",
        "skill_existing_copy",
        "skill_generation_conflict",
        "skill_receipt_invalid",
        "skill_receipt_folder_invalid",
    )
    if not needs_user:
        what += f" [{code}]"
    return Check(
        "skills",
        "skills.link",
        "you" if needs_user else "unknown",
        f"{label}  {what}",
        fix,
    )


def inspect(
    failures: dict[Path, Check] | None = None,
    *,
    checkout_path: Path | None = None,
) -> Inspection:
    result = Inspection()
    verified = None
    root = None
    try:
        root = result.root = authoring.checkout(checkout_path)
        result.checks.append(
            Check("checkout", "checkout.found", "ok", "Found the harness checkout.")
        )
        result.checks.extend(git_checks(root))
        verified = validate(result, root)
    except (OSError, HarnessError) as error:
        if isinstance(error, HarnessError) and error.code == "skill_checkout_missing":
            result.checks.append(
                Check(
                    "checkout",
                    "checkout.missing",
                    "you",
                    "No harness checkout found.",
                    "Open the agent-harness folder and try again.",
                )
            )
        else:
            result.failed = True
            result.checks.append(
                Check(
                    "checkout",
                    "checkout.validation",
                    "unknown",
                    "Could not finish validating the skills.",
                    VALIDATE,
                )
            )
    if util.find_spec("harness_cli.leak") is not None:
        result.checks.append(
            Check(
                "checkout",
                "checkout.protect",
                "you",
                "To check commits and pushes in a project,",
                "follow docs/protect-a-repository.md.",
                True,
            )
        )
    try:
        config = paths.resolve()
        result.agents = locations(config.home)
        homes = skill_homes(result.agents)
    except InvalidAgentHome as error:
        result.failed = True
        result.checks.extend(
            [
                Check(
                    "agents",
                    error.code,
                    "you",
                    "An agent folder uses a relative path.",
                    error.hint,
                ),
                Check(
                    "skills",
                    "skills.discovery",
                    "unknown",
                    "Cannot check links until the folder is corrected.",
                    RETRY,
                ),
                t3_check(),
            ]
        )
        return result
    except OSError, HarnessError:
        result.failed = True
        step = "Check your home directory and the permissions on agent folders, then run uv run harness doctor."
        result.checks.extend(
            [
                Check(
                    "agents",
                    "agents.discovery",
                    "unknown",
                    "Could not read the agent folders.",
                    step,
                ),
                Check(
                    "skills",
                    "skills.discovery",
                    "unknown",
                    "Cannot check links without agent folders.",
                    step,
                ),
                t3_check(),
            ]
        )
        return result
    result.checks.extend(agent_checks(homes, config.home))
    if verified is None or root is None:
        result.checks.append(
            Check(
                "skills",
                "skills.skipped",
                "unknown",
                "Cannot check links without a validated checkout.",
                "Resolve the checkout problem first. " + RETRY,
            )
        )
    elif not homes:
        result.checks.append(
            Check(
                "skills",
                "skills.no_home",
                "you",
                "No agent skills folder was found.",
                "Open an agent once. " + RETRY,
            )
        )
    else:
        release, scanner = verified
        result.links = Links(root, release, homes, config.skills_dir, scanner)
        try:
            for path, label, row in result.links.rows(repair=False):
                item = link_check(label, row)
                # A failed write can look like a missing link again. Show the
                # installer diagnosis only while the same link still needs work.
                if failures and item.state == "fix":
                    item = failures.get(path, item)
                result.checks.append(item)
        except OSError, HarnessError:
            result.failed = True
            result.checks.append(
                Check(
                    "skills",
                    "skills.failed",
                    "unknown",
                    "The installer could not verify the skill locations.",
                    "Run uv run harness skills install --dry-run to check the folders.",
                )
            )
    result.checks.append(t3_check())
    bridge = t3_sync.doctor_check(config)
    if bridge is not None:
        result.checks.append(bridge)
    return result


def onboard(
    result: Inspection,
    changes: list[str],
    *,
    checkout_path: Path | None = None,
) -> Inspection:
    links = result.links
    if result.failed or not links or not any(c.state == "fix" for c in result.checks):
        return result
    failures: dict[Path, Check] = {}
    try:
        for path, label, row in links.rows(repair=True):
            if row.action == "failed":
                failures[path] = link_check(label, row)
            elif row.action not in ("none", "kept") and row.state == "ok":
                action = authoring.link_action(row.action)
                changes.append(f"{label}  {action}." if action else f"Linked {label}.")
    except OSError, HarnessError:
        result = inspect(checkout_path=checkout_path)
        result.failed = True
        result.checks.append(
            Check(
                "skills",
                "skills.failed",
                "unknown",
                "The installer could not finish.",
                "Run uv run harness skills install --dry-run.",
            )
        )
        return result
    return inspect(failures, checkout_path=checkout_path)


def line(item: Check) -> str:
    note = " (optional)" if item.note and item.state != "ok" else ""
    return f"[{item.state}]{note} {item.message} {item.next}".rstrip()


def run(command: str, argv: Sequence[str]) -> int:
    usage = (
        f"Usage: uv run harness {command} [--json] [--checkout PATH] [--pin-checkout]"
    )
    args = list(argv)
    if args in (["--help"], ["-h"]):
        print(usage)
        print(
            "Check this checkout, agents, skill links and T3 Code."
            if command == "doctor"
            else "Link validated skills and update previously accepted team rules."
        )
        return 0
    json_mode = False
    pin_checkout = False
    checkout_path: Path | None = None
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--json":
            json_mode = True
            idx += 1
        elif tok == "--pin-checkout":
            pin_checkout = True
            idx += 1
        elif tok == "--checkout" and idx + 1 < len(args):
            checkout_path = Path(args[idx + 1])
            idx += 2
        else:
            print(usage, file=sys.stderr)
            return 2
    changes: list[str] = []
    result = inspect(checkout_path=checkout_path)
    if command == "onboard":
        result = onboard(result, changes, checkout_path=checkout_path)
    if pin_checkout and result.root is not None:
        authoring.remember_checkout(result.root)
        changes.append(
            "Pinned the harness checkout path for cross-folder doctor checks."
        )
    if result.root and result.agents:
        checks = rules.checks(result.root, result.agents, command, changes)
        result.checks.extend(checks)
        result.failed |= any(c.code == "rules.failed" for c in checks)
    # Report blocking git guards only when actively registered or broken; never nag to enable them.
    guard_note = guard.note()
    if not (guard_note.state == "you" and "guard show" in guard_note.next):
        last_agent = max(
            (i for i, check in enumerate(result.checks) if check.section == "agents"),
            default=-1,
        )
        result.checks.insert(last_agent + 1, guard_note)
    inbox_checks, repaired = hooks.inspect(
        paths.resolve(),
        repair=command == "onboard" and bool(result.root and result.agents),
    )
    ticket_checks, ticket_repairs = ticket_hooks.inspect_all(
        paths.resolve(),
        repair=command == "onboard" and bool(result.root and result.agents),
    )
    result.checks.extend(ticket_checks)
    changes.extend(ticket_repairs)
    result.checks.extend(inbox_checks)
    changes.extend(repaired)
    status = result.status()
    if json_mode:
        print(
            json.dumps(
                {
                    "schema": 1,
                    "command": command,
                    "exit_code": status,
                    "checks": [asdict(c) for c in result.checks],
                    "changes": changes,
                }
            )
        )
    elif command == "doctor":
        section = ""
        for item in result.checks:
            if section != item.section:
                section = item.section
                print(section)
            print("  " + line(item))
    else:
        print("What changed")
        for change in changes or ["No changes."]:
            print("  " + change)
        print("What's left")
        if not status:
            print("  No required steps.")
        for item in result.checks:
            if item.state != "ok" and not item.note:
                print("  " + line(item))
        for item in result.checks:
            if item.note:
                print("  " + line(item))
    return status


def doctor_main(argv: Sequence[str]) -> int:
    return run("doctor", argv)


def onboard_main(argv: Sequence[str]) -> int:
    return run("onboard", argv)
