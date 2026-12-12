"""CLI boundary. No raw arguments, paths or deny-list values in diagnostics."""

import argparse
import json
import os
import sys
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path
from typing import Never

from harness_core import leak, paths, skills
from harness_core.errors import HarnessError


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "error code=skill_usage see=harness-skills-help\n")


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = Parser(prog="harness skills", allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    validate = commands.add_parser("validate", allow_abbrev=False)
    validate.add_argument("--release-root", type=Path, required=True)
    validate.add_argument("--harness-version")
    lists = validate.add_mutually_exclusive_group()
    lists.add_argument("--denylist", type=Path)
    lists.add_argument("--sealed-list", type=Path)
    validate.add_argument("--salt-fd", type=int)
    validate.add_argument("--budget-config", type=Path)
    for action in ("check", "repair"):
        check = commands.add_parser(
            action,
            allow_abbrev=False,
            epilog=(
                "Exit 0 to proceed, 3 for a blocking report, 1 for a failure without a report, "
                "2 for usage, 130 for interruption."
            ),
        )
        check.add_argument("--release-root", type=Path, required=True)
        check.add_argument(
            "--releases-root", type=Path, help="approved versioned installation root"
        )
        check.add_argument("--ownership", type=Path, help="installer receipts")
        check.add_argument("--pin", required=True, help="approved manifest SHA-256")
        check.add_argument("--previous-pin")
        check.add_argument(
            "--home", required=True, action="append", metavar="PROVIDER=SKILLS_DIR"
        )
        check.add_argument("--state-dir", type=Path)
        check.add_argument(
            "--copy",
            action="store_true",
            help="provider requires copies (Linux with proven identity and exchange only, unsupported on Darwin)",
        )
        check.add_argument("--json", action="store_true")
        if action == "check":
            check.add_argument("--repair", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "validate":
        if (args.sealed_list is None) != (args.salt_fd is None):
            parser.error("paired options")
    elif any(not all(item.partition("=")) for item in args.home):
        parser.error("home")
    return args


def _validate(args: argparse.Namespace) -> int:
    if args.sealed_list is None:
        source = args.denylist or paths.resolve().leak_denylist
        rules = leak.Ruleset.local(leak.Denylist.load(source))
    else:
        sealed = leak.SealedDenylist.load(args.sealed_list)
        with os.fdopen(os.dup(args.salt_fd), "r", encoding="ascii") as stream:
            salt = leak.Salt.from_hex(stream.read().strip())
        rules = leak.Ruleset.ci(sealed, salt)
    result = skills.validate(
        args.release_root,
        harness_version=args.harness_version
        if args.harness_version is not None
        else version("harness-core"),
        ruleset=rules,
        budgets=skills.Budgets.load(args.budget_config),
    )
    for note in result.notes:
        print(note, file=sys.stderr)
    print(
        f"ok release_id={result.release_id} skills={len(result.skills)} files={sum(map(len, result.skills.values()))}"
    )
    return 0


def run(argv: Sequence[str]) -> int:
    args = _parse(argv)
    try:
        if args.action == "validate":
            return _validate(args)
        homes: list[skills.Home] = []
        for item in args.home:
            provider, _, directory = item.partition("=")
            homes.append(
                skills.Home(provider, Path(directory), "copy" if args.copy else "link")
            )
        report = skills.check(
            args.release_root,
            homes,
            pin=args.pin,
            previous_pin=args.previous_pin,
            releases_root=args.releases_root,
            ownership=args.ownership,
            state_dir=args.state_dir or paths.resolve().skills_dir,
            repair=args.action == "repair" or args.repair,
        )
        if args.json:
            print(json.dumps(report.to_dict(), sort_keys=True))
        else:
            if report.issue:
                print(f"error code={report.issue}", file=sys.stderr)
            for row in report.rows:
                print(
                    f"home={row.home} skill={row.skill} before={row.before} before_reason={row.before_reason} state={row.state} action={row.action} reason={row.reason}"
                )
                if row.reason == "skill_darwin_copy_unsupported":
                    print(
                        "Darwin copy mode is unsupported. Use links where supported.",
                        file=sys.stderr,
                    )
                if row.reason in (
                    "skill_identity_unsupported",
                    "skill_identity_unproven",
                ):
                    print(
                        "Copy mode needs a stable identity. Preserve any existing copy and use a supported volume.",
                        file=sys.stderr,
                    )
                if row.reason == "skill_swap_unsupported":
                    print(
                        "Preserve the copy and move it aside manually before retrying.",
                        file=sys.stderr,
                    )
                if row.reason == "skill_link_upgrade_unsupported":
                    print(
                        "This volume cannot exchange links atomically. Preserve the existing link "
                        "and use a volume that supports atomic exchange.",
                        file=sys.stderr,
                    )
        return 0 if report.ok else 3
    except HarnessError as failure:
        raise HarnessError(failure.code, detail=failure.detail) from None
