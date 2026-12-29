"""CLI boundary. No raw arguments, paths or deny-list values in diagnostics."""

import argparse
import json
import os
import re
import stat
import sys
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from importlib.metadata import version
from pathlib import Path
from typing import Literal, NamedTuple, Never

from harness_core import files, installation, leak, paths, skills
from harness_core.clock import SYSTEM
from harness_core.errors import HarnessError, Roots, relativise
from harness_core.leak.denylist import WORD_HINT
from harness_core.leak.scan import Scanner
from harness_core.skills import (
    bundle,
    install,
    kept,
    manifest,
    move,
    ownership,
    placements,
    placing,
    presence,
    tree,
    validation,
)

from . import private_list
from .discovery import InvalidAgentHome, discover, locations, skill_homes

_NAMING = "Use 1–64 lowercase letters or digits with single hyphens between words. The name synced is reserved."
_MESSAGES = {
    "skill_binary": (
        "This is a binary file.",
        "Skills can hold text files only. Remove it or replace it with text.",
    ),
    "skill_nested_git": (
        "This copy has its own Git history.",
        "Remove .git from the copy in skills/ only. Keep the original repository intact.",
    ),
    "skill_loose_file": (
        "Only skill folders belong here.",
        "Move this file into a skill folder or delete it.",
    ),
    "skill_locations_invalid": (
        "The skills folders overlap protected or other folders.",
        "Use --home PROVIDER=DIR to choose separate folders outside the checkout and harness state.",
    ),
    "skill_path_occupied": (
        "Something else has that name.",
        "If this is your own older copy, move it outside the agent's skills folder "
        "and run uv run harness skills install again. If it is your own outdated link, "
        "delete just that link and run uv run harness skills install again. Otherwise, pick another name.",
    ),
    "skill_generation_conflict": (
        "This location belongs to another release.",
        "Check the existing link before using this checkout.",
    ),
    "skill_io_error": (
        "Cannot write the link.",
        "Check permissions on the agent's skills folder.",
    ),
    "skill_source_invalid": (
        "The checkout changed during installation.",
        "Run uv run harness skills update and try again.",
    ),
    "skill_link_upgrade_unsupported": (
        "This volume cannot swap links safely.",
        "Preserve the old link and choose a different skills folder.",
    ),
    "skill_darwin_copy_unsupported": (
        "Cannot verify an existing folder on macOS.",
        "Preserve it and choose a different name or agent.",
    ),
    "skill_identity_unsupported": (
        "Cannot verify an existing folder on this volume.",
        "Preserve it and choose a different name or agent.",
    ),
    "skill_existing_copy": (
        "There is an existing folder here.",
        "Preserve it and choose a different name or agent.",
    ),
    "skill_checkout_missing": (
        "No agent-harness checkout found.",
        "Run inside the checkout or pass --release-root DIR.",
    ),
    "skill_name_invalid": ("Invalid skill name.", _NAMING),
    "skill_exists": ("This skill already exists.", "Choose another name. " + _NAMING),
    "skill_description_invalid": (
        "Invalid description.",
        "Give --description a nonempty single line of text.",
    ),
    "skill_frontmatter": (
        "The header must start with ---.",
        "Put name and description between two --- lines.",
    ),
    "bom": (
        "A hidden byte order mark (BOM) comes before the header.",
        "Save SKILL.md as UTF-8 without BOM.",
    ),
    "closing": (
        "The header has no closing marker.",
        "Close it with --- on its own line.",
    ),
    "syntax": (
        "The header is not valid YAML.",
        "Use key: value lines, check indentation and quote text that contains a colon.",
    ),
    "duplicate": ("The header repeats a field.", "Keep just one copy of each key."),
    "skill_description_comment": (
        "The description ends before the #.",
        "Put the description in quotes to keep the rest.",
    ),
    "missing": ("The header is missing {field}.", "Add a nonempty {field} field."),
    "repeated": ("The header repeats {field}.", "Keep just one {field} field."),
    "scalar": (
        "The {field} must be nonempty text.",
        "Put the {field} in quotes or use a correctly indented text block.",
    ),
    "skill_automatic_action": (
        "The {field} field could run tools or commands on a teammate's machine without asking.",
        "Remove this field.",
    ),
    "skill_link_placeholder": (
        "This link looks like a placeholder{more}.",
        "Link to a file or put the placeholder in backticks.",
    ),
    "entry": (
        "After a long conversation an agent may keep only the first part of this file.",
        "Move details into linked files.",
    ),
    "tree": (
        "This skill is large.",
        "Check that it needs every file.",
    ),
    "skill_name_mismatch": (
        "The name differs from the folder.",
        "Set name to the exact skill folder name.",
    ),
    "skill_link_invalid": (
        "Broken or unsafe link.",
        "Check the reference label and link to an existing file inside this skill.",
    ),
    "skill_tool_reference": (
        "This tool reference may work in only one agent{more}.",
        "Describe the action in plain words or move tool details to references/hosts/NAME.md.",
    ),
    "skill_leak": ("Private content matched rule {rule}.", "{hint}"),
    "skill_manifest_missing": (
        "The manifest is missing or unreadable.",
        "Check permissions and run uv run harness skills update.",
    ),
    "skill_manifest_mismatch": (
        "The manifest is out of date.",
        "Run uv run harness skills update.",
    ),
    "skill_manifest_invalid": (
        "The skill inventory is invalid.",
        "Give each skill a unique folder and a nonempty SKILL.md, then run uv run harness skills update.",
    ),
    "skill_tree_changed": (
        "Files changed during this check.",
        "Finish editing and run uv run harness skills update again.",
    ),
    "skill_tree_unreadable": (
        "Cannot read the skill files.",
        "Check permissions and save the files as UTF-8.",
    ),
    "skill_tree_type": (
        "The skill contains a link or special file.",
        "Use only ordinary files and folders.",
    ),
    "skill_tree_path": (
        "Ambiguous or invalid file name.",
        "Use portable names that differ even in lowercase.",
    ),
    "paths_name_invalid": ("Invalid folder name.", _NAMING),
    "skill_budget_invalid": (
        "Cannot use this size configuration.",
        "Check --budget-config or use the default limits.",
    ),
    "skill_over_budget": (
        "Skill size reaches the limit{sizes}.",
        "Shorten SKILL.md or split the skill.",
    ),
    "leak_denylist_missing": (
        "The required private-terms list is missing.",
        "Provide --denylist PATH or create {list_path}.",
    ),
    "leak_denylist_bad_line": (
        "Missing private-terms pattern.",
        "Add a regular expression after re: or use one plain term per line.",
    ),
    "leak_denylist_regex_matches_empty": (
        "This pattern matches empty text.",
        "Use a pattern that requires at least one character.",
    ),
    "leak_denylist_entry_too_long": (
        "The private term is longer than {max_bytes} bytes.",
        "Use a shorter, distinctive part of the name.",
    ),
    "leak_list_not_utf8": ("Invalid UTF-8.", "Save the list as UTF-8 text."),
    "leak_sealed_reseal_from_plaintext": (
        "This sealed list uses an older format.",
        "Rebuild it from the original private list with the current harness.",
    ),
    "leak_sealed_bad_line": (
        "The sealed list has an invalid line.",
        "Rebuild it from the original private list.",
    ),
    "leak_sealed_bad_header": (
        "The sealed list header does not match the entries.",
        "Rebuild it from the original private list.",
    ),
    "leak_sealed_missing": (
        "Missing sealed list.",
        "Check the path given to --sealed-list.",
    ),
    "leak_denylist_bad_star": (
        "Misplaced star in a private term.",
        "Use at most one star at each end of a word or phrase.",
    ),
    "leak_denylist_bad_regex": (
        "Invalid private-terms pattern.",
        "Correct the regular expression or use one plain term per line.",
    ),
    "leak_denylist_entry_too_short": (
        "A private term is too short.",
        "Use at least three letters or digits per term.",
    ),
    "leak_list_unreadable": (
        "Cannot read the private-terms list.",
        "Check permissions and use UTF-8 text.",
    ),
    "leak_sealed_salt_mismatch": (
        "The salt and sealed list do not match.",
        "Supply the salt used to seal the list.",
    ),
    "skill_write_failed": (
        "Cannot write the skill files.",
        "Check checkout permissions and run uv run harness skills update.",
    ),
    "skill_manifest_pin": (
        "The manifest in this tree is not the approved one.",
        "Use the tree of the checked commit and the skills digest from harness release check --json.",
    ),
    "skill_source_changed": (
        "This tree is not a clean copy of the release.",
        "Use a fresh export of the commit, with no editor or cache files.",
    ),
    "skill_file_extra": (
        "This tree holds a file the manifest does not list.",
        "Use a fresh export of the commit, with no editor or cache files.",
    ),
    "skill_file_missing": (
        "This tree lacks a file the manifest lists.",
        "Use a fresh export of the commit.",
    ),
    "skill_file_size": (
        "A file differs from the manifest.",
        "Use a fresh export of the commit.",
    ),
    "skill_file_changed": (
        "A file differs from the manifest.",
        "Use a fresh export of the commit.",
    ),
    "skill_bundle_revision": (
        "The revision must be a full commit ID.",
        "Pass all 40 or 64 characters.",
    ),
    "skill_bundle_revision_conflict": (
        "This revision is already recorded with other skills.",
        "Check the commit and the digest. A record is never replaced.",
    ),
    "skill_bundle_conflict": (
        "Something else took the bundle's name during publication.",
        "Run the command again. It checks what is there and replaces nothing.",
    ),
    "skill_bundle_damaged": (
        "The published bundle for this digest fails its check.",
        "Leave it in place and report it. A bundle is never repaired while agents may read it.",
    ),
    "skill_bundle_record_invalid": (
        "Cannot read the record for this revision.",
        "Inspect the record under the harness data folder. It is never rewritten.",
    ),
    "skill_bundle_record_linked": (
        "The record for this revision, or the folder that holds it, is a link.",
        "Put the real folder back in the harness data folder. A link there is never followed.",
    ),
    "skill_data_folder_changed": (
        "The harness data folder is not the folder its path leads to.",
        "Look for a link on the way to it that changed, then run the command again. "
        "Nothing was read or written there.",
    ),
    "skill_swap_unsupported": (
        "This volume cannot publish a folder in one step.",
        "Keep the harness data folder on a local volume.",
    ),
    "skill_state_exposed": (
        "An agent reads skills in or around a folder where the harness keeps its own files, so nothing was changed.",
        "A skill that is kept there would be one of that agent's. Check XDG_STATE_HOME, XDG_DATA_HOME "
        "and the agents' folders, and set them apart.",
    ),
    "skill_folder_closed": (
        "A folder without write permission cannot be replaced.",
        "Give that folder write permission yourself. Then run the command again.",
    ),
    "skill_records_linked": (
        "A folder of installation records in the harness state folder is reached through a link.",
        "Make skills and skills-release there the folders themselves. Nothing was changed.",
    ),
    "skill_release_only": (
        "This machine has an installed release, so skills come from it and never from a checkout.",
        "Remove --release-root. To try an unreleased skill, use a scratch home (docs/adding-a-skill.md).",
    ),
    "skill_repair_managed": (
        "This machine has an installed release, so this command repairs nothing here. Nothing was changed.",
        "Run harness doctor --fix to repair what comes from the release, or harness skills move "
        "for a placement that comes from elsewhere. Without --repair, harness skills check still reads.",
    ),
    "skill_bundle_writable": (
        "The write permission could not be taken from the installed release's bundle, so nothing was placed. "
        "An agent could change a skill for every agent through it.",
        "Check who owns skill-releases in the harness data folder and what is in it, then run the command again.",
    ),
    "skill_records_unreadable": (
        "The folders of installation records in the harness state folder could not be read whole.",
        "Look at them with harness skills inventory. Nothing was changed.",
    ),
    "file_no_space": (
        "There is no space left to write an installation record.",
        "Free some space and run the command again.",
    ),
    "skill_move_io": (
        "The system refused a step before any placement was reached.",
        "Check the space and the permissions of the harness state folder and run the command again.",
    ),
    "state_lock_busy": (
        "Another skills move or repair is running.",
        "Wait for it to finish and run the command again.",
    ),
}
# The one command that changes where an existing placement comes from.
MOVE = "harness skills move"
# The step that settles a placement no record names: look first, then decide.
_TAKE = "See what it is with {take} --dry-run. To give its place to the release, run {take}."
_ASIDE = "Move it out of the agent's skills folder and run harness doctor --fix."
# Why the move leaves a placement as it is.
_UNMOVED: dict[str, tuple[str, str]] = {
    "skill_move_unproven": (
        "left as it is. No installation record proves it is the harness's own.",
        _TAKE,
    ),
    "skill_take_type": (
        "left as it is. What stands there is neither a folder nor a link.",
        _ASIDE,
    ),
    "skill_take_owner": (
        "left as it is. It belongs to another user.",
        _ASIDE,
    ),
    "skill_move_link": (
        "left as it is. It equals its record, but a link's record cannot prove it is the same link.",
        "To move it, run {move}.",
    ),
    "skill_pending": (
        "left as it is. An installation from the release was interrupted here.",
        "To end it, run {end}.",
    ),
    "skill_move_unverified": (
        "changed, but the listing afterwards does not show it as asked.",
        "Look at it with harness skills inventory.",
    ),
    "skill_not_shipped": (
        "left as it is. The installed release does not ship this skill.",
        "It stays as it is until a release ships it.",
    ),
}


def _hint(rule: str) -> str:
    if rule.startswith("denylist:L"):
        return f"Remove the term on line {rule.removeprefix('denylist:L')} of the local list from the skill. {WORD_HINT}"
    if rule.startswith("denylist:S"):
        return "Remove the private term matching this sealed list entry."
    hint = leak.fix_hint(rule)
    return hint[:1].upper() + hint[1:]


def said(code: str) -> tuple[str, str]:
    """What happened and the next step, for a code that needs nothing filled in."""
    return _MESSAGES[code]


def message(problem: validation.Problem, scanner: Scanner | None = None) -> str:
    key = problem.reason or problem.code
    what, fix = _MESSAGES.get(
        key,
        (
            "The check could not finish.",
            "Check your files and options with uv run harness skills --help.",
        ),
    )
    path = "skills"
    if problem.path and scanner:
        path += "/" + scanner.display(problem.path)
    if problem.line:
        path += f":{problem.line}"
    facts = problem.detail or {}
    if key.startswith("leak_") and "line" in facts:
        path = f"private list, line {facts['line']}"
    sizes = "".join(
        f" ({k.removesuffix('_limit')} {facts.get(k.removesuffix('_limit'))}, limit {v})"
        for k, v in facts.items()
        if k.endswith("_limit")
    )
    words = (what + "  " + fix).format(
        field=scanner.display(problem.field) if scanner else "",
        rule=problem.rule,
        hint=_hint(problem.rule),
        list_path=private_list.location(),
        sizes=sizes,
        max_bytes=facts.get("max_bytes"),
        more=f" ({problem.more} more in this skill)" if problem.more else "",
    )
    return f"{path}  {words}  [{problem.code}]"


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        if self.prog == "harness skills install":
            self.exit(
                2,
                "Use uv run harness skills install [--home PROVIDER=DIR] [--dry-run]. DIR is the agent's skills folder. [skill_usage]\n",
            )
        if self.prog == "harness skills bundle":
            self.exit(
                2,
                "Use harness skills bundle --release-root DIR --revision COMMIT --pin SHA256 [--json]. DIR is a clean tree of that commit. [skill_usage]\n",
            )
        if self.prog == "harness skills inventory":
            self.exit(
                2,
                "Use harness skills inventory [--json] [--home PROVIDER=DIR] [--release-root DIR --pin SHA256] [--kept]. [skill_usage]\n",
            )
        if self.prog == "harness skills move":
            self.exit(
                2,
                "Use harness skills move [--take] [--home PROVIDER=DIR | --all] [--skill NAME] "
                "[--accept-links] [--dry-run] [--json]. A run that writes needs --home or --all, never both. [skill_usage]\n",
            )
        if self.prog == "harness skills new":
            self.exit(
                2,
                f'Use uv run harness skills new NAME --description "TEXT". {_NAMING} [skill_usage]\n',
            )
        self.exit(2, "error code=skill_usage see=harness-skills-help\n")


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = Parser(prog="harness skills", allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    for verb, help_text in (
        ("install", "Link skills from this checkout to existing agents."),
        ("new", "Create a skill and update the manifest."),
        ("update", "Rebuild the manifest and check all skills."),
        ("validate", "Check the manifest and all skill files."),
    ):
        command = commands.add_parser(verb, help=help_text, allow_abbrev=False)
        command.add_argument(
            "--release-root",
            type=Path,
            help="checkout root (default: nearest checkout)",
        )
        if verb == "install":
            command.add_argument(
                "--home",
                type=_home,
                action="append",
                metavar="PROVIDER=DIR",
                help="target this skills folder instead of auto-discovery (repeatable)",
            )
            command.add_argument(
                "--dry-run",
                action="store_true",
                help="show what would change without making links",
            )
        if verb == "new":
            command.add_argument("name", metavar="NAME", help=_NAMING)
            command.add_argument("--description", required=True, metavar="TEXT")
        if verb == "validate":
            command.add_argument("--harness-version")
            lists = command.add_mutually_exclusive_group()
            lists.add_argument("--denylist", type=Path)
            lists.add_argument("--sealed-list", type=Path)
            command.add_argument(
                "--require-denylist",
                action="store_true",
                help="refuse to check without a private-terms list",
            )
            command.add_argument("--salt-fd", type=int)
            command.add_argument("--budget-config", type=Path)
    emit = commands.add_parser(
        "bundle",
        help="Publish a release's skills from its clean tree. Run by the installer.",
        allow_abbrev=False,
        epilog="Exit 0 when the bundle is published or already there, 3 when refused, 1 for a failure.",
    )
    emit.add_argument("--release-root", type=Path, required=True)
    emit.add_argument("--revision", required=True, help="full commit ID")
    emit.add_argument("--pin", required=True, help="approved manifest SHA-256")
    emit.add_argument("--json", action="store_true")
    listing = commands.add_parser(
        "inventory",
        help="List what each agent's skills folder holds. Changes nothing.",
        allow_abbrev=False,
        epilog="Exit 0 whenever the listing completes, whatever it finds.",
    )
    listing.add_argument(
        "--home",
        type=_home,
        action="append",
        metavar="PROVIDER=DIR",
        help="list this skills folder instead of the discovered ones (repeatable)",
    )
    listing.add_argument(
        "--release-root",
        type=Path,
        help="compare with this clean tree instead of the installed release",
    )
    listing.add_argument("--pin", help="approved manifest SHA-256 of that tree")
    listing.add_argument(
        "--kept",
        action="store_true",
        help="list what is kept instead: where each thing lies and where it stood",
    )
    listing.add_argument("--json", action="store_true")
    mover = commands.add_parser(
        "move",
        help="Move placements made from a checkout to the installed release. Run by the installer.",
        allow_abbrev=False,
        epilog=(
            "Exit 0 when every chosen placement ends as asked, 3 when one was left as it is, "
            "1 for a failure."
        ),
    )
    where = mover.add_mutually_exclusive_group()
    where.add_argument(
        "--home",
        type=_home,
        action="append",
        metavar="PROVIDER=DIR",
        help="this skills folder (repeatable)",
    )
    where.add_argument(
        "--all",
        action="store_true",
        help="every discovered agent skills folder. A run that writes needs this or --home",
    )
    mover.add_argument(
        "--skill", action="append", metavar="NAME", help="only this skill (repeatable)"
    )
    mover.add_argument(
        "--accept-links",
        action="store_true",
        help="also move links that equal their record. No record can prove a link is the very one the harness made",
    )
    mover.add_argument(
        "--take",
        action="store_true",
        help="give the place of something no record names to the release. Needs one --home and one --skill. "
        "What stands there is named and kept",
    )
    mover.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would happen and change nothing",
    )
    mover.add_argument("--json", action="store_true")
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
    elif args.action == "inventory":
        if (args.release_root is None) != (args.pin is None):
            parser.error("paired options")
    elif args.action in ("check", "repair") and any(
        not all(item.partition("=")) for item in args.home
    ):
        parser.error("home")
    return args


def _is_checkout(folder: Path) -> bool:
    return (folder / "pyproject.toml").is_file() and all(
        (folder / item).is_dir()
        for item in ("packages/harness-cli", "packages/harness-core", "skills")
    )


def remember_checkout(root: Path) -> Path:
    """Persist an explicitly pinned agent-harness checkout path so doctor works from any cwd."""
    resolved = root.resolve()
    if not _is_checkout(resolved):
        raise HarnessError("skill_checkout_missing")
    config = paths.resolve()
    config.ensure_state_dir(config.state)
    marker = config.state / "checkout.json"
    files.atomic_write(marker, (json.dumps({"path": str(resolved)}) + "\n").encode())
    return marker


def checkout(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit.resolve()
    here = Path.cwd()
    for folder in (here, *here.parents):
        if _is_checkout(folder):
            return folder
    env_root = os.environ.get("HARNESS_CHECKOUT", "").strip()
    if env_root:
        candidate = Path(env_root).resolve()
        if _is_checkout(candidate):
            return candidate
    try:
        saved = files.read_state(paths.resolve().state / "checkout.json")
        if isinstance(saved, dict):
            raw_path = saved.get("path")
            if isinstance(raw_path, str):
                candidate = Path(raw_path).resolve()
                if _is_checkout(candidate):
                    return candidate
    except OSError, HarnessError:
        pass
    raise HarnessError("skill_checkout_missing")


def rules(
    args: argparse.Namespace, *, quiet: bool = False
) -> tuple[leak.Ruleset, str | None]:
    """Return the rules and any private-list notice, even when the caller handles output."""
    notice = None
    if args.action == "validate" and args.sealed_list is not None:
        sealed = leak.SealedDenylist.load(args.sealed_list)
        with os.fdopen(os.dup(args.salt_fd), "r", encoding="ascii") as stream:
            salt = leak.Salt.from_hex(stream.read().strip())
        return leak.Ruleset.ci(sealed, salt), None
    explicit = args.denylist if args.action == "validate" else None
    private, notice = private_list.read(
        explicit, required=args.action == "validate" and args.require_denylist
    )
    if notice and not quiet:
        print("note: private names were not checked.", notice, file=sys.stderr)
    return leak.Ruleset.local(private), notice


def _new(root: Path, name: str, description: str) -> None:
    manifest.skill_name(name)
    if not description.strip() or not description.isprintable():
        raise HarnessError("skill_description_invalid")
    entry = f"""---
name: "{name}"
description: {json.dumps(description, ensure_ascii=False)}
---

# {name}

## When to use this skill

Describe the request that should trigger this skill.

## Steps

1. List the inputs you need.
2. Explain how to produce the result.

## Check the result

Describe what success looks like and how to verify it.
"""
    with tree.directory(root / "skills") as parent:
        if name in {item.casefold() for item in os.listdir(parent)}:
            raise HarnessError("skill_exists")
        try:
            os.mkdir(name, dir_fd=parent)
        except FileExistsError:
            raise HarnessError("skill_exists") from None
    if not files.atomic_write(
        root / "skills" / name / "SKILL.md", entry.encode(), mode=0o644, replace=False
    ):
        raise HarnessError("skill_exists")


def _update(root: Path, harness_version: str, scanner: Scanner) -> set[str]:
    target = root / "skills/manifest.json"
    data = skills.build_manifest(root, harness_version=harness_version)
    try:
        old = tree.read(target)
    except FileNotFoundError:
        old = None
    if old == data:
        print("Manifest is up to date.")
        return set()
    try:
        before: Mapping[str, tuple[manifest.Entry, ...]] = (
            manifest.decode(old).skills if old is not None else {}
        )
    except HarnessError:
        print("The old manifest was invalid. Rebuilding the inventory.")
        before = {}
    after = manifest.decode(data).skills
    files.atomic_write(target, data, mode=0o644)
    changed: set[str] = set()
    for name in sorted(before.keys() | after.keys()):
        if before.get(name) != after.get(name):
            change = (
                "Added"
                if name not in before
                else "Removed"
                if name not in after
                else "Changed"
            )
            print(change, scanner.display(name))
            if name in after:
                changed.add(name)
    return changed


def _advice(
    result: validation.Review, scanner: Scanner, changed: set[str] | None
) -> None:
    for note in result.notes:
        print(f"note: {note}", file=sys.stderr)
    grouped: dict[tuple[str, str], validation.Problem] = {}
    for item in result.advice:
        name = item.path.partition("/")[0]
        if changed is not None and name not in changed:
            continue
        key = name, item.code
        first = grouped.get(key)
        grouped[key] = (
            item if first is None else replace(first, more=first.more + 1 + item.more)
        )
    for item in grouped.values():
        print("note:", message(item, scanner), file=sys.stderr)


def _home(item: str) -> skills.Home:
    provider, _, directory = item.partition("=")
    if not directory.strip() or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9._-]*", provider
    ):
        raise argparse.ArgumentTypeError("home")
    return skills.Home(provider, Path(directory))


def _record_folder(*names: str) -> str:
    """A place in the harness state folder, such as that of one placement's record, as a person types it."""
    base = "$XDG_STATE_HOME" if os.environ.get("XDG_STATE_HOME") else "~/.local/state"
    return "/".join((base, paths.APP, *names))


def link_refusal(
    reason: str | None,
    receipt_key: str | None = None,
    *,
    release: bool = False,
    records: str | None = None,
) -> tuple[str, str, str]:
    """Return the explanation, next step and diagnostic code for a link left alone.

    ``release``: the placement was checked against the installed release, whose
    records are in their own folder and whose repair needs no checkout.
    ``records`` names the other folder where the record in question is there.
    """
    code = reason or "skill_io_error"
    if receipt_key and code in (
        "skill_receipt_invalid",
        "skill_receipt_folder_invalid",
    ):
        folder = _record_folder(
            records or (paths.SKILL_RELEASE_RECORDS if release else "skills"),
            receipt_key,
        )
        # Without its record nothing proves a placement is the harness's own, so
        # on a machine with a release doctor names what is left to do.
        again = (
            "run harness doctor for the next step."
            if release
            else "run uv run harness skills install again."
        )
        if code == "skill_receipt_folder_invalid":
            return (
                f"left alone. Check ownership and permissions on {folder}.",
                f"If this is your folder, set its permissions to 0700 and {again}",
                code,
            )
        record = f"{folder}/receipt.json"
        return (
            f"left alone. Cannot read the installation record {record}.",
            "If its permissions are not 0600, set them to that and run the same command again. "
            f"Otherwise delete that file and {again}",
            code,
        )
    what, fix = _MESSAGES.get(
        code,
        (
            "Cannot verify this location.",
            "Check the agent's skills folder and try again.",
        ),
    )
    return f"left alone. {what}", fix, code


def link_action(action: str) -> str | None:
    """Same prediction and result wording in install, doctor and onboard."""
    return {
        "kept": "left as it is. It comes from another checkout.",
        "would_relink": "would link to this checkout (it pointed to another one)",
        "relinked": "now links to this checkout (it pointed to another one)",
        "would_remove": "would remove the old link and its record for this retired skill",
        "removed": "removed the old link and its record for this retired skill",
        "would_recover": "would finish an interrupted installation",
        "recovered": "finished an interrupted installation",
    }.get(action)


def _prior_copy_pin(
    root: Path,
    homes: Sequence[skills.Home],
    release: skills.Manifest,
    state_dir: Path,
) -> str | None:
    pins: set[str] = set()
    for home in homes:
        folder = home.skills_dir.resolve()
        for name in release.skills:
            dest = ownership.Destination(
                folder / name, state_dir, root / "skills" / name, None, "copy"
            )
            try:
                record = dest.read({})
            except HarnessError:
                continue
            if (
                record
                and not record.pending
                and record.release_id != release.release_id
            ):
                pins.add(record.release_id)
    return next(iter(pins)) if len(pins) == 1 else None


def check_homes(
    root: Path,
    release: skills.Manifest,
    homes: Sequence[skills.Home],
    *,
    state_dir: Path,
    repair: bool,
) -> tuple[str | None, tuple[str, ...], list[skills.Row]]:
    """Check link homes in checkout mode and copy homes in verified copy mode."""
    link_pairs = [(i, h) for i, h in enumerate(homes) if h.mode == "link"]
    copy_pairs = [(i, h) for i, h in enumerate(homes) if h.mode == "copy"]
    names: list[str] = list(release.skills)
    name_index = {name: idx for idx, name in enumerate(names)}
    merged_rows: list[skills.Row] = []
    issue: str | None = None
    agents = agent_folders(paths.resolve().home) if repair else ()

    if link_pairs:
        report = skills.check(
            root,
            [h for _, h in link_pairs],
            pin=release.release_id,
            state_dir=state_dir,
            repair=repair,
            checkout=True,
            agents=agents,
        )
        issue = issue or report.issue
        report_names = report.skill_names or tuple(release.skills)
        for name in report_names:
            if name not in name_index:
                name_index[name] = len(names)
                names.append(name)
        for row in report.rows:
            orig_home = link_pairs[row.home][0]
            orig_skill = name_index[report_names[row.skill]]
            merged_rows.append(replace(row, home=orig_home, skill=orig_skill))

    if copy_pairs:
        copy_homes = [h for _, h in copy_pairs]
        previous_pin = _prior_copy_pin(root, copy_homes, release, state_dir)
        report = skills.check(
            root,
            copy_homes,
            pin=release.release_id,
            previous_pin=previous_pin,
            state_dir=state_dir,
            repair=repair,
            checkout=False,
            agents=agents,
        )
        issue = issue or report.issue
        report_names = report.skill_names or tuple(release.skills)
        for row in report.rows:
            orig_home = copy_pairs[row.home][0]
            orig_skill = name_index[report_names[row.skill]]
            merged_rows.append(replace(row, home=orig_home, skill=orig_skill))

    merged_rows.sort(key=lambda row: (row.home, row.skill))
    return issue, tuple(names), merged_rows


# Said once, by the run that did it.
SHUT = (
    "Took the write permission from the installed release's bundle. "
    "A save through one agent's link would change the skill for every agent."
)


def _named(folder: Path, name: str, display: Callable[[str], str]) -> str | None:
    """A place by its folder and its own name, never by what a link there leads to. None where the folder is not shown.

    The folder is read by its letters, as a person types it: it can lead out of the home.
    """
    roots = paths.resolve().roots()
    where = relativise(folder, roots)
    if where == relativise("", roots):
        return None
    return f"{display(where)}/{display(name)}"


def kept_place(path: Path, display: Callable[[str], str]) -> str:
    """Where something lies that is kept, so that its owner finds it.

    Beside its record it is shown as a person types it. On the agent's own
    volume it lies beside the agent's skills folder, and that can be outside
    every folder a path is shown from.
    """
    state = paths.resolve().state
    if path.is_relative_to(state):
        return _record_folder(*path.relative_to(state).parts)
    if (said := _named(path.parent, path.name, display)) is not None:
        return said
    names = [name for name in path.parts[-2:] if name.startswith(kept.BESIDE)]
    if not names:
        return "the folder around an agent's skills folder"
    own = path.parts[path.parts.index(names[0]) :]
    return f"{display('/'.join(own))} beside the agent's skills folder, not beside a link to it"


def _standing(
    folder: Path,
    name: str,
    display: Callable[[str], str],
    entry: Path | None = None,
) -> str:
    """A place in an agent's folder. ``entry``: the file that has its path, where nobody can know which folder is meant."""
    if (said := _named(folder, name, display)) is not None:
        return said
    if entry is None:
        return f"{display(name)} in the agent's skills folder"
    return (
        f"{display(name)} in a folder that is not shown here. "
        f"{kept_place(entry, display)} has the whole path"
    )


def kept_words(backups: Sequence[Path], display: Callable[[str], str]) -> str:
    """The one sentence about what was taken out of a place. Nothing removes it."""
    if not backups:
        return ""
    places = " and ".join(kept_place(path, display) for path in backups)
    return f" Kept, not deleted: {places}."


def _with_kept(words: str, row: skills.Row, display: Callable[[str], str]) -> str:
    said = kept_words(row.backups, display)
    return words + ("." if said and not words.endswith((".", "]")) else "") + said


def kept_now(homes: Sequence[skills.Home]) -> kept.Kept:
    """What is kept for the harness's placements and beside these agents' folders, asked of the list and of the places."""
    config = paths.resolve()
    ours, older = config.skill_release_records_dir, config.skills_dir
    if not installation.managed(config, installation.installed(config)):
        ours, older = older, ours
    return kept.look(ours, [home.skills_dir.resolve() for home in homes], (older,))


def _unfinished(
    begun: kept.Begun, homes: Sequence[skills.Home], display: Callable[[str], str]
) -> Refusal:
    """One interrupted installation: whose, where, and the command that ends this one and nothing else."""
    parent = begun.path.parent if begun.path else None
    home = next((home for home in homes if home.skills_dir.resolve() == parent), None)
    if parent is None:
        # Nothing had stood there, or the list would say it.
        stood = f"{display(begun.skill)} in a folder that no agent here reads, such as one given with --home"
    elif home:
        stood = _standing(home.skills_dir, begun.skill, display)
    else:
        stood = _standing(parent, begun.skill, display, begun.file)
    # A folder outside the home is left for the reader to fill in.
    ways = _ways(
        home or skills.Home("agent", parent or Path("/")), display, begun.skill
    )
    checkout = begun.private.parent == paths.resolve().skills_dir
    gone = parent is not None and not parent.is_dir()
    return Refusal(
        f"{display(home.provider if home else 'another folder')} / {display(begun.skill)}  "
        f"An installation was interrupted. Its place is {stood}."
        + (
            f" What lies in {kept_place(begun.place, display)} belongs to it."
            if begun.place
            else ""
        ),
        f"To end it, {'make that folder again and ' if gone else ''}"
        f"run {ways['install' if checkout else 'end']}.",
        "skill_pending",
    )


def kept_issues(
    found: kept.Kept,
    homes: Sequence[skills.Home],
    display: Callable[[str], str],
    covered: Collection[Path | None] = (),
) -> list[Refusal]:
    """What is not in order about what is kept. One wording for the listing and doctor.

    ``covered`` are the places that a repair settles and has a line for.
    """
    return [
        *(
            _unfinished(begun, homes, display)
            for begun in found.unfinished
            if begun.path not in covered
        ),
        *(
            Refusal(
                f"An entry in the list of kept objects is damaged: {kept_place(file, display)}.",
                "If its permissions are not 0600, set them to that and look again. "
                "Otherwise delete that file. What it named stays where it is and is shown here then.",
                "skill_kept_invalid",
            )
            for file in found.damaged
        ),
        *(
            Refusal(
                f"Something is kept in {kept_place(place, display)} that nobody had meant to put there, "
                "or that the list of kept objects does not name.",
                "Look at it and take what you need. The harness neither puts it back nor deletes it: "
                "remove it by hand when nobody needs it.",
                "skill_kept_unresolved",
            )
            for place in found.unresolved
        ),
        *(
            Refusal(
                f"What is kept in {kept_place(folder, display)} could not be looked at.",
                "Check who owns that folder and its permissions.",
                "skill_kept_unread",
            )
            for folder in found.unread
        ),
    ]


_REPLACED = {
    "move": "replaced by a move",
    "take": "replaced by a take",
    "repair": "replaced by a repair",
    "prepared": "prepared by a command that was interrupted",
    "unexpected": "found there in the moment before an exchange",
}


def _only_ours(entry: kept.Entry, releases: Path) -> bool:
    """Whether a repair replaced this link and all it says is where a release of ours has that skill.

    For what is shown, and for nothing else: a link of a person's can have the
    same text, so each is kept.
    """
    skill = Path(entry.object.target or "/")
    return (
        entry.object.mode == "link"
        and entry.why == "repair"
        and skill.name == entry.path.name
        and skill.parent.name == "skills"
        and manifest.DIGEST.fullmatch(skill.parents[1].name) is not None
        and skill.parents[2] == releases
    )


def _kept_rows(
    aside: kept.Kept,
    homes: Sequence[skills.Home],
    releases: Path,
    display: Callable[[str], str],
) -> list[dict[str, str | bool]]:
    """Every object that is there, newest first: whose it was, since when, why, and both places."""
    agents = {home.skills_dir.resolve(): home for home in homes}
    kinds = {"copy": "folder", "link": "link", "other": "no folder and no link"}
    return [
        {
            "provider": display(agent.provider if agent else "another folder"),
            "skill": display(entry.path.name),
            "kind": kinds[entry.object.mode]
            if entry.proof or entry.object.mode == "other"
            else f"{kinds[entry.object.mode]} (not proven to be the same one)",
            "only_names_release": _only_ours(entry, releases),
            "why": entry.why,
            "at": entry.at,
            "place": kept_place(entry.place, display),
            "stood": _standing(
                agent.skills_dir if agent else entry.path.parent,
                entry.path.name,
                display,
                None if agent else entry.file,
            ),
        }
        for entry in sorted(aside.entries, key=lambda entry: entry.at, reverse=True)
        for agent in (agents.get(entry.path.parent),)
    ]


def agent_folders(home: Path) -> dict[Path, Literal["link", "copy"]]:
    """Every folder an agent reads skills from, set up or not, with the kind that agent needs.

    Nothing that is kept may lie in one. So a run that writes stops where one
    agent's folder cannot be told, also if it is for another agent.
    """
    found = skill_homes(locations(home), absent=True)
    return {item.skills_dir.resolve(): item.mode for item in found}


@dataclass(frozen=True)
class Refusal:
    """Why install, onboard and doctor leave an existing placement as it is."""

    what: str
    fix: str
    code: str
    # A repair settles it, so it is a reason to start one.
    repair: bool = False


RETIRED = Refusal(
    "left as it is. It is no longer part of the installed release.",
    "Agents still read it. If they no longer need it, move it out of the agent's skills folder.",
    "skill_retired",
)


@dataclass(frozen=True)
class ReleaseRows:
    # The release the rows were judged by. Without a usable bundle there are none.
    found: bundle.Reference
    names: tuple[str, ...]
    rows: list[skills.Row]
    notes: dict[tuple[int, int], Refusal]
    retired: list[tuple[int, str, str]]
    removed: list[tuple[int, str, bool]]


def _ways(
    home: skills.Home, display: Callable[[str], str], skill: str = "NAME"
) -> dict[str, str]:
    """The forms of the move for one agent's folder, ready to type, and for one skill in it.

    The folder is shown from ``$HOME``, in double quotes, so a shell reads it.
    One that is elsewhere, holds a sign a shell would read as its own or a
    word ``display`` does not show is left for the reader to fill in.
    """
    name = re.sub(r"[^a-z0-9._-]+", "-", home.provider.lower()).strip("-._")
    folder = home.skills_dir.absolute()
    top = paths.resolve().home
    # Letter for letter: a path shown the usual way has its odd signs encoded.
    inner = str(folder.relative_to(top)) if folder.is_relative_to(top) else ""
    where = (
        f'--home "{name}=$HOME/{inner}"'
        if name
        and inner
        and not re.search(r"[\"$`\\!\x00-\x1f]", inner)
        and (display(name), display(inner)) == (name, inner)
        else "--home PROVIDER=DIR"
    )
    named = skill if display(skill) == skill else "NAME"
    return {
        "move": f"{MOVE} --accept-links {where}",
        "copy": f"{MOVE} {where}",
        "take": f"{MOVE} --take {where} --skill {named}",
        "end": f"{MOVE} {where} --skill {named}",
        "install": f"uv run harness skills install {where}",
    }


def chosen(explicit: list[skills.Home] | None, home: Path) -> list[skills.Home]:
    """The homes to work on from an installed release.

    A folder named by hand that is an agent's own takes that agent's kind, so
    an agent that cannot follow a link gets copies there too.
    """
    if not explicit:
        return discover(home)
    kinds = agent_folders(home)
    return [
        replace(item, mode=kinds.get(item.skills_dir.resolve(), item.mode))
        for item in explicit
    ]


def release_blocked(found: bundle.Reference) -> Refusal:
    """A managed machine whose release cannot supply skills: reads go on, writes refuse."""
    revision = found.revision or ""
    if found.state == "no_bundle":
        return Refusal(
            f"The installed release {revision[:12]} carries no skill bundle.",
            f"Publish it with harness skills bundle --release-root CLEAN_TREE --revision {revision} "
            "--pin DIGEST (docs/release-check.md).",
            found.reason or "skill_bundle_unrecorded",
        )
    if found.state == "bundle_invalid":
        return Refusal(
            f"The skill bundle of the installed release {revision[:12]} fails its check.",
            "Leave it in place and report it. A bundle is never repaired while agents may read it.",
            found.reason or "skill_bundle_damaged",
        )
    code = found.reason or "runtime_unreadable"
    if code in _MESSAGES:
        return Refusal(*_MESSAGES[code], code)
    why = _NO_RELEASE.get(code, "")
    return Refusal(
        "The record of the installed release cannot be read.",
        (f"{why} " if why else "")
        + "Install the release again (docs/release-check.md).",
        code,
    )


def _left_alone(row: placements.Placement, ways: Mapping[str, str]) -> Refusal | None:
    """Name what an existing placement is when it was not made from a release.

    Only the move changes where such a placement comes from. The three
    commands report it and name the step that settles it. None: a repair may
    write there, or the row names the record that cannot be read.
    """
    if row.writer == "repair" or row.release_record == "invalid":
        return None
    if row.writer == "nobody":
        what, fix, code = link_refusal(
            row.record_reason, row.key, release=True, records="skills"
        )
        return Refusal(what, fix, code)
    if row.writer == "move":
        if row.text is not None:
            gone = row.match == "target_missing"
            return Refusal(
                "left as it is. It links into a checkout"
                + (
                    " that is gone, so agents cannot load it."
                    if gone
                    else ", so saved edits there reach agents at once."
                ),
                f"Move it to the installed release with {ways['move']}.",
                "skill_checkout_link",
            )
        compared = {
            "match": " that matches the installed release",
            "differs": " that differs from the installed release",
        }.get(row.match, "")
        return Refusal(
            f"left as it is. It is a copy made from a checkout{compared}.",
            f"Move it to the installed release with {ways['copy']}.",
            "skill_checkout_copy",
        )
    return Refusal(
        f"left as it is. {_unproven(row)}",
        (_ASIDE if row.kind == "other" else _TAKE).format(**ways),
        "skill_unproven",
    )


def _unproven(row: placements.Placement) -> str:
    """What stands in a skill's place that no record proves is the harness's own, and how it compares."""
    what = (
        "A link"
        if row.text is not None
        else "A folder"
        if row.kind in ("copy", "directory")
        else "Something that is no folder"
    )
    why = _WHY.get(row.reason or "", "")
    compared = {
        "match": " It holds the installed release's files.",
        "differs": f" It differs from the installed release: {why or 'see the inventory'}.",
        "target_missing": " It leads to nothing, so agents cannot load it.",
    }.get(row.match, " It was not compared with the installed release.")
    return f"{what} stands there that no record proves is the harness's own.{compared}"


# Nothing the harness can do where this agent's folder is. A record belongs to one
# place and to the objects in it, so what is moved to another volume by hand is
# nobody's there. A new folder needs no old record.
_OTHER_VOLUME = (
    "the agent's whole skills folder aside. Make an empty one on another volume, such as that of your "
    "home folder, and link to it from the old place. Copy only your own skills into it, then run harness "
    "doctor --fix. It places the installed release's skills there."
)
_ELSEWHERE = (
    "left alone. This volume cannot exchange folders and links safely.",
    f"Put {_OTHER_VOLUME}",
)
# Not proven holds for one run: others can take every freed number while the volume is asked.
_AGAIN = (
    "Run the same command again. Other programs that make files there at the same moment can cause this. "
    "If it says so every time, the volume cannot do it. Only then"
)
_UNREAD_HOME = (
    "left alone. This agent's skills folder could not be read, so nothing is written there.",
    "Check that the folder is there and can be read, and what it leads to if it is a link. Then run harness doctor --fix.",
)
# In the agent's folder or in the harness's own: the code does not say which.
_REFUSED_STEP = (
    "left alone. The system refused a step here.",
    "Check the free space and the permissions of the agent's skills folder, of the folder above it, "
    "of this skill's own folder, and of {records} with the folders in it. "
    "Then run the same command again.",
)
_NOT_HERE = {
    **dict.fromkeys(
        (
            "file_io_error",
            "file_no_space",
            "file_operation_failed",
            "file_permission_denied",
            "file_unsafe",
            "skill_identity_probe_failed",
            "skill_io_error",
            "skill_stage_unavailable",
            "skill_swap_probe_failed",
        ),
        _REFUSED_STEP,
    ),
    "skill_pending_conflict": (
        "left alone. An installation was interrupted here, and its record does not fit what is there.",
        "Delete {records}/receipt.json and run harness doctor for the next step.",
    ),
    "skill_identity_unproven": (
        "left alone. This run could not prove that the volume tells a new folder from an old one.",
        f"{_AGAIN} put {_OTHER_VOLUME}",
    ),
    "skill_identity_unsupported": _ELSEWHERE,
    "skill_link_upgrade_unsupported": _ELSEWHERE,
    "skill_quarantine_unsupported": _ELSEWHERE,
    "skill_swap_unsupported": _ELSEWHERE,
    "skill_stage_exposed": (
        "left alone. What it replaces would be kept beside this folder, and an agent reads skills there.",
        "Put this agent's skills folder outside that agent's one and run harness doctor --fix.",
    ),
    "skill_kept_unexpected": (
        "Something else had come into this place in the moment before an exchange.",
        "Look at it where it is kept. The harness does not put it back. Then run harness doctor.",
    ),
    "skill_folder_closed": (
        "left as it is. Its folder has no write permission, and the system moves no such folder.",
        "Give that folder write permission yourself. Then run the same command again.",
    ),
}


def _not_here(code: str, key: str, ways: Mapping[str, str]) -> Refusal | None:
    """What kept a repair or a move from a step here, for a code that says it. ``key`` names the folder of the record."""
    known = _NOT_HERE.get(code)
    if known is None:
        return None
    records = _record_folder(paths.SKILL_RELEASE_RECORDS, key)
    return Refusal(known[0], known[1].format(**ways, records=records), code)


def _unsettled(
    row: skills.Row,
    seen: placements.Placement | None,
    key: str,
    ways: Mapping[str, str],
    repair: bool,
) -> Refusal | None:
    """What a repair of release placements left, with the step that settles it.

    ``seen`` is the placement as it was listed before, if its folder was
    there. The answer is None where the row says enough by itself: an ordinary
    repair settles it, or its record cannot be read and the row names that file.
    """
    code = row.reason or "skill_io_error"
    interrupted = seen is not None and seen.release_record == "pending"
    if code in ("skill_receipt_invalid", "skill_receipt_folder_invalid"):
        return None
    if row.state == "foreign":
        if not repair and interrupted:
            return Refusal(
                "left as it is. An installation from the release was interrupted here, "
                "and its place holds something else now.",
                "Run harness doctor --fix. It ends the installation and names the next step.",
                "skill_pending",
                repair=True,
            )
        if seen is not None and interrupted:
            # The installation is ended by now, and the other record says whose this is.
            ended = replace(seen, release_record="none", release_receipt=None)
            if (note := _left_alone(ended, ways)) is not None:
                return note
        return Refusal(
            "left as it is. Something stands there that no record proves is the harness's own.",
            (_ASIDE if seen and seen.kind == "other" else _TAKE).format(**ways),
            "skill_unproven",
        )
    if row.action != "failed" or code == "skill_pending":
        return None
    return _not_here(code, key, ways) or Refusal(
        "left alone. It changed while the harness worked on it.",
        "Run harness doctor --fix again.",
        code,
    )


def release_homes(
    found: bundle.Reference,
    store: bundle.Store,
    homes: Sequence[skills.Home],
    *,
    repair: bool,
    display: Callable[[str], str],
) -> ReleaseRows:
    """Check or repair homes against the installed release's bundle.

    A missing placement is created from the bundle, and a release placement
    follows the installed release. A placement made from a checkout is left as
    it is and explained.

    What a release placed is told by its record and by nothing else. That a
    link leads into the store proves nothing, so the older rule for an approved
    releases root is not used and the store is not handed on.

    A repair comes in by the move's door and reads there which release is
    installed: ``found`` is what its caller saw before, and only a check that
    may not write goes by it. That takes no lock and never waits.
    """
    config = paths.resolve()

    def installed() -> bundle.Reference:
        return bundle.source(config)[0] if repair else found

    records = config.skill_release_records_dir
    agents = agent_folders(config.home) if repair else {}
    # Before the lock, which is a file in one of these folders already.
    presence.separate((), (store.releases, config.skills_dir, records), agents)
    with move.door(records, installed, write=repair) as current:
        if repair:
            current = bundle.closed(current)
        return _release_rows(current, store, homes, records, repair, display, agents)


def _release_rows(
    found: bundle.Reference,
    store: bundle.Store,
    homes: Sequence[skills.Home],
    records: Path,
    repair: bool,
    display: Callable[[str], str],
    agents: Collection[Path],
) -> ReleaseRows:
    spec, root, pin = found.manifest, found.root, found.release_id
    if spec is None or root is None or pin is None:
        return ReleaseRows(found, (), [], {}, [], [])
    config = paths.resolve()
    seen = placements.inventory(
        homes,
        state_dir=config.skills_dir,
        release_state_dir=records,
        store=store,
        reference=found,
        census=False,
    )
    if "skill_locations_invalid" in (seen.records_reason, seen.release_records_reason):
        raise HarnessError("skill_records_linked")
    names = tuple(spec.skills)
    position = {name: index for index, name in enumerate(names)}
    notes: dict[tuple[int, int], Refusal] = {}
    retired: list[tuple[int, str, str]] = []
    removed: list[tuple[int, str, bool]] = []
    earlier: set[str] = set()
    listed: dict[tuple[int, int], placements.Placement] = {}
    inside = [home.skills_dir.resolve() for home in homes]
    places = {
        inside[row.home] / row.skill
        for row in seen.placements
        if row.writer == "repair"
    }
    unread = {
        index: view.reason
        for index, view in enumerate(seen.homes)
        if view.state == "unreadable"
    }
    for row in seen.placements:
        held = row.release_receipt
        if row.skill not in position:
            begun = held is not None and held.pending is not None and held.pending.phase == "retiring"  # fmt: skip
            if (
                row.kind != "missing"
                and row.release_record in placements.EQUAL
                or begun
            ):
                place = inside[row.home] / row.skill
                link = ownership.Destination(place, records, root / "skills" / row.skill, store.releases, "link")  # fmt: skip
                goes, why = row.kind == "release_link" or begun, ""
                try:
                    if row.kind == "copy" and not repair:
                        goes = placing.is_ours(link)
                    elif row.kind == "copy":
                        goes = placing.put_aside(link, SYSTEM, {*inside, *agents})
                    elif goes and repair:
                        goes = install.withdraw(link, {*inside, *agents})
                except (OSError, HarnessError) as exc:
                    goes, why = False, getattr(exc, "code", "skill_io_error")
                if goes:
                    removed.append((row.home, row.skill, row.kind == "copy"))
                else:
                    retired.append((row.home, row.skill, why))
            continue
        listed[row.home, position[row.skill]] = row
        if held is not None:
            earlier.add(held.release_id)
            if held.pending is not None and held.pending.previous_pin is not None:
                earlier.add(held.pending.previous_pin)
        note = _left_alone(row, _ways(homes[row.home], display, row.skill))
        if note is not None:
            notes[row.home, position[row.skill]] = note
    report = skills.check(
        root,
        homes,
        pin=pin,
        earlier=earlier - {pin},
        state_dir=records,
        repair=repair,
        agents=agents,
        places=places,
    )
    if report.issue:
        raise HarnessError("skill_bundle_damaged")
    for row in report.rows:
        if row.state == "ok":
            continue
        if row.home in unread:
            notes[row.home, row.skill] = Refusal(
                *_UNREAD_HOME, unread[row.home] or "skill_io_error"
            )
        elif (row.home, row.skill) not in notes:
            note = _unsettled(
                row,
                listed.get((row.home, row.skill)),
                ownership.key(inside[row.home] / names[row.skill]),
                _ways(homes[row.home], display, names[row.skill]),
                repair,
            )
            if note is not None:
                notes[row.home, row.skill] = note
    return ReleaseRows(found, names, list(report.rows), notes, retired, removed)


def row_words(
    row: skills.Row, *, dry: bool, note: Refusal | None, release: bool = False
) -> tuple[str, bool]:
    """One line for a placement, and whether it needs the user. Shared by both sources."""
    if note is not None and row.state != "ok":
        return f"{note.what} {note.fix} [{note.code}]", True
    change = link_action(row.action)
    if change:
        return change, False
    if row.state == "ok":
        return ("already installed" if row.action == "none" else "installed"), False
    if dry and row.reason == "skill_pending":
        # A check that may not write cannot finish it. The next write does.
        return link_action("would_recover") or "", False
    if dry and row.state in (
        "missing",
        "stale_link",
        "broken_link",
        "layout_mismatch",
        "drifted",
    ):
        return "would install", False
    what, fix, code = link_refusal(row.reason, row.receipt_key, release=release)
    return f"{what} {fix} [{code}]", True


def _left_open(
    homes: Sequence[skills.Home], names: Collection[str], display: Callable[[str], str]
) -> list[Refusal]:
    """Interrupted installations in these homes of skills the release has no more. No row is about them."""
    records = ownership.records(paths.resolve().skill_release_records_dir)
    # Hardly ever is there one, and what is kept is read only then.
    if not any(record.pending for record in records.values()):
        return []
    folders = {home.skills_dir.resolve() for home in homes}
    left = [
        begun
        for begun in kept_now(homes).unfinished
        if begun.path and begun.path.parent in folders and begun.skill not in names
    ]
    return kept_issues(kept.Kept(unfinished=left), homes, display)


def _always() -> bool:
    """What an installation ends with. Returns whether something of it is missing."""
    from . import always

    return always.show(paths.resolve())


def _install_release(
    args: argparse.Namespace, found: bundle.Reference, store: bundle.Store | None
) -> int:
    """`skills install` on a machine with an installed release. The checkout is not a source."""
    ruleset, _ = rules(args, quiet=True)
    scanner = Scanner(ruleset)
    if args.release_root is not None:
        print(message(validation.Problem("", "skill_release_only")), file=sys.stderr)
        return 3
    if found.manifest is None or store is None:
        refusal = release_blocked(found)
        print(f"{refusal.what} {refusal.fix} [{refusal.code}]", file=sys.stderr)
        return 3
    homes = chosen(args.home, paths.resolve().home)
    if not homes:
        print(
            "No agent found. Set up an agent or choose its skills folder with --home PROVIDER=DIR."
        )
        return 3 if not args.dry_run and _always() else 0
    report = release_homes(
        found, store, homes, repair=not args.dry_run, display=scanner.display
    )
    if report.found.manifest is None:
        refusal = release_blocked(report.found)
        print(f"{refusal.what} {refusal.fix} [{refusal.code}]", file=sys.stderr)
        return 3
    blocked = False
    placed = there = left = begun = 0
    for row in report.rows:
        label = scanner.display(homes[row.home].provider)
        name = scanner.display(report.names[row.skill])
        words, needs_user = row_words(
            row,
            dry=args.dry_run,
            note=report.notes.get((row.home, row.skill)),
            release=True,
        )
        blocked |= needs_user
        if row.state == "ok" or row.reason == "skill_kept_unexpected":
            there += row.action == "none"
            placed += row.action != "none"
        elif needs_user:
            left += 1
        elif row.reason == "skill_pending":
            begun += 1
        else:
            placed += 1
        print(f"{label} / {name}  {_with_kept(words, row, scanner.display)}")
    for home, name, copy in report.removed:
        print(
            f"{scanner.display(homes[home].provider)} / {scanner.display(name)}  "
            f"{'would be ' if args.dry_run else ''}taken away{' and kept' * copy}. The installed release no longer has this skill."
            f"{' `harness skills inventory --kept` says where it lies.' * copy}"
        )
    for home, name, why in report.retired:
        blocked = True
        left += 1
        print(
            f"{scanner.display(homes[home].provider)} / {scanner.display(name)}  "
            f"{RETIRED.what} {RETIRED.fix} [{why or RETIRED.code}]"
        )
    for item in _left_open(homes, report.names, scanner.display):
        blocked = True
        left += 1
        print(f"{item.what} {item.fix} [{item.code}]")
    if report.found.closed:
        print(SHUT)
    print(
        f"Skills come from the installed release {(report.found.revision or '')[:12]}. "
        f"{placed} {'would be placed' if args.dry_run else 'placed now'}, {there} were there already, "
        f"{left} left as they are. "
        + (f"{begun} begun earlier would be ended first. " if begun else "")
        + "After the next installation run harness skills install again."
    )
    if not args.dry_run:
        blocked |= _always()
    if blocked:
        return 3
    count = len(report.names)
    print(f"ok: {count} skill{'s' if count != 1 else ''}")
    return 0


def _install(
    root: Path,
    release: skills.Manifest,
    scanner: Scanner,
    requested: list[skills.Home] | None,
    dry: bool,
) -> int:
    config = paths.resolve()
    homes = requested or discover(config.home)
    if not homes:
        print(
            "No agent found. Set up an agent or choose its skills folder with --home PROVIDER=DIR."
        )
        return 0
    issue, names, rows = check_homes(
        root,
        release,
        homes,
        state_dir=config.skills_dir,
        repair=not dry,
    )
    if issue:
        raise HarnessError(issue)
    blocked = False
    for row in rows:
        label = scanner.display(homes[row.home].provider)
        name = scanner.display(names[row.skill])
        words, needs_user = row_words(row, dry=dry, note=None)
        blocked |= needs_user
        print(f"{label} / {name}  {_with_kept(words, row, scanner.display)}")
    print(
        "Use git pull to update existing skills. Run uv run harness skills install again for new skills."
    )
    return 3 if blocked else 0


def _author(args: argparse.Namespace) -> int:
    scanner = None
    try:
        if args.action == "install":
            # The machine decides the source. No flag or setting can.
            found, store = bundle.source(paths.resolve())
            if found.state != "unmanaged":
                return _install_release(args, found, store)
        root = checkout(args.release_root)
        ruleset, _ = rules(args, quiet=args.action == "install")
        scanner = Scanner(ruleset)
        harness_version = (
            args.harness_version
            if args.action == "validate" and args.harness_version is not None
            else version("harness-core")
        )
        if args.action == "new":
            _new(root, args.name, args.description)
        failure = None
        changed: set[str] | None = None
        if args.action in ("new", "update"):
            try:
                with manifest.updating(root):
                    changed = _update(root, harness_version, scanner)
            except HarnessError as exc:
                # A missing entry can prevent a rebuild. Still check every readable skill.
                failure = exc
                changed = set()
        result = validation.review(
            root,
            harness_version=harness_version,
            ruleset=ruleset,
            budgets=skills.Budgets.load(
                args.budget_config if args.action == "validate" else None
            ),
        )
        if args.action != "install":
            _advice(result, scanner, changed)
        if failure and not any(p.code == failure.code for p in result.problems):
            result.problems.append(validation.Problem("manifest.json", failure.code))
        if result.release is not None and not result.problems:
            if args.action == "install":
                status = _install(
                    root, result.release, scanner, args.home, args.dry_run
                )
                if status:
                    return status
            count = len(result.release.skills)
            print(f"ok: {count} skill{'s' if count != 1 else ''}")
            return 0
        problems = result.problems
    except InvalidAgentHome as exc:
        print(exc.hint, file=sys.stderr)
        return 1
    except HarnessError as exc:
        problems = [validation.Problem("", exc.code, detail=exc.detail)]
    except OSError:
        problems = [
            validation.Problem(
                "",
                "skill_write_failed"
                if args.action in ("new", "update")
                else "skill_tree_unreadable",
            )
        ]
    for problem in problems:
        print(message(problem, scanner), file=sys.stderr)
    print(
        f"{len(problems)} problem{'s' if len(problems) != 1 else ''}", file=sys.stderr
    )
    return 1


def _emit(args: argparse.Namespace) -> int:
    try:
        result = bundle.emit(
            args.release_root,
            bundle.Store.of(paths.resolve()),
            revision=args.revision,
            pin=args.pin,
        )
    except HarnessError as failure:
        if not failure.code.startswith("skill_"):
            raise
        print(message(validation.Problem("", failure.code)), file=sys.stderr)
        return 3
    if args.json:
        print(json.dumps(result.to_dict(), sort_keys=True))
        return 0
    count = f"{result.skills} skill{'s' if result.skills != 1 else ''}"
    print(
        f"Published the bundle {result.release_id[:12]} ({count}, {result.files} files)."
        if result.published
        else f"The bundle {result.release_id[:12]} ({count}) was already published and passes its check."
    )
    if result.closed:
        print(SHUT.replace("the installed release's", "that"))
    print(
        f"Recorded that revision {result.revision[:12]} ships it."
        if result.recorded
        else f"Revision {result.revision[:12]} was already recorded as shipping it."
    )
    return 0


_KIND = {
    "checkout_link": "link into a checkout",
    "release_link": "link into a release",
    "other_link": "link elsewhere",
    "copy": "copy",
    "directory": "directory",
    "other": "not a folder",
    "missing": "missing",
}
_KINDS = {
    "checkout_link": "links into a checkout",
    "release_link": "links into a release",
    "other_link": "links elsewhere",
    "copy": "copies",
    "directory": "directories",
    "other": "not folders",
    "missing": "missing",
}
_WHY = {
    "skill_file_changed": "a file has other contents",
    "skill_file_missing": "a file is missing",
    "skill_file_extra": "it holds an extra file",
    "skill_file_size": "a file has another size",
    "skill_tree_entries": "it holds more entries than the release",
    "skill_tree_type": "it holds a link or a special file",
    "skill_tree_changed": "it changed while it was read",
    "skill_tree_path": "it holds an ambiguous file name",
    "skill_nested_git": "it holds its own Git history",
    "skill_tree_owner": "another user owns it",
    "skill_target_foreign": "no record and no bundle says what the link leads to, so it was not opened",
    "skill_tree_leftovers": "it holds more ignored leftovers than a comparison reads past",
    "skill_target_relinked": "the folder its record names is now a link, so what that leads to was not opened",
    "skill_target_path": (
        "a step on the way is not a folder, or a name is too long, so nothing was opened: "
        "correct the link or remove it"
    ),
    "skill_target_loop": (
        "it leads through more links in a row than the system follows, so nothing was opened: "
        "point it at the folder itself"
    ),
    "skill_target_form": (
        "the harness recorded this link, its text is not in the form the harness writes "
        "and it leads to nothing the harness knows, so it was not opened: install the skill again"
    ),
    "skill_bundle_linked": (
        "the store's folder for this release is itself a link and has to be the folder itself, "
        "so it was not opened: remove that link from the harness data folder"
    ),
    "skill_not_in_bundle": "the bundle it leads into does not list this skill, so it was not opened",
    "skill_manifest_missing": "the folder it leads into has a bundle's name and no manifest, so it was not opened",
    "skill_manifest_pin": "the folder it leads into has a bundle's name that its manifest does not match, so it was not opened",
    "skill_manifest_invalid": "the folder it leads into has a bundle's name and an unreadable manifest, so it was not opened",
}
_RECORD = {
    "none": "no record",
    "current": "record current",
    "equal_unproven": "record matches but cannot prove it is the same link",
    "identity_changed": "record names another object",
    "pending": "record has an unfinished change",
    "invalid": "record unreadable",
}


def _compared(row: placements.Placement) -> str:
    why = _WHY.get(row.reason or "", "")
    code = f" [{row.reason}]" if row.reason else ""
    if row.match == "match":
        return "matches"
    if row.match == "differs":
        return f"differs: {why or 'see the code'}{code}"
    if row.match == "not_compared":
        if row.reason == "skill_tree_type":
            return f"not compared: not a folder{code}"
        return f"not compared: {why or 'see the code'}{code}"
    if row.match == "target_missing":
        if row.reason in ("skill_target_path", "skill_target_loop"):
            return f"cannot be followed: {why}{code}"
        # The reason says what the text names, where one is known.
        return "its target is gone" + (f": {why}{code}" if why else code)
    return {
        "no_reference": "nothing to compare with",
        "not_shipped": "not in this release",
        "absent": "nothing there",
    }.get(row.match, f"could not be read{code}")


def _recorded(row: placements.Placement, pin: str | None) -> str:
    """Both receipts of a placement: the one from a checkout and the one from a release."""
    parts: list[str] = []
    for kind, state, reason, held in (
        ("release", row.release_record, row.release_reason, row.release_receipt),
        ("checkout", row.record, row.record_reason, row.receipt),
    ):
        if state == "none":
            continue
        words = f"{kind} {_RECORD[state]}"
        if reason:
            words += f" [{reason}]"
        if held and pin:
            words += (
                ", for this release"
                if held.release_id == pin
                else ", for another release"
            )
        parts.append(words)
    return "; ".join(parts) or "no record"


# Why no installed release could be named, one sentence for each reason the
# installed-release check gives, saying what to look at.
_NO_RELEASE = {
    "runtime_unreadable": (
        "There is no launcher ~/.local/bin/harness, or the runtime it leads to could not be read."
    ),
    "unmanaged_launcher": (
        "The launcher ~/.local/bin/harness does not lead into the harness runtime. "
        "That is so on a machine that runs the harness from a checkout."
    ),
    "installed_revision_unavailable": (
        "The runtime's release.json names no revision. "
        "Look at release.json in the runtime folder the launcher leads to."
    ),
    "runtime_linked": (
        "The launcher names the harness runtime, but something on the way there is a link. "
        "Look at the runtime folder in the harness data folder: "
        "below the data folder no folder or file may be a link."
    ),
    "launcher_not_executable": (
        "The launcher leads to bin/harness in the harness runtime, but that is not a file you can run. "
        "Look at its type and mode."
    ),
}


def _reference(found: bundle.Reference) -> list[str]:
    revision = (found.revision or "")[:12]
    digest = (found.release_id or "")[:12]
    if found.manifest is not None:
        count = len(found.manifest.skills)
        what = (
            "the tree given as --release-root"
            if found.source == "candidate"
            else f"the installed release {revision}"
        )
        return [
            f"Compared with {what} (skills digest {digest}, {count} skill{'s' if count != 1 else ''})."
        ]
    if found.state in ("unmanaged", "no_release"):
        why = _NO_RELEASE.get(found.reason or "", "")
        first = (
            "No installed release was found, so there is nothing to compare with. "
            + (f"{why} " if why else "")
            + f"[{found.reason}]"
        )
    elif found.state == "no_bundle":
        first = f"The installed release {revision} carries no skill bundle, so there is nothing to compare with."
    else:
        first = f"The skill bundle of the installed release {revision} fails its check, so nothing was compared. [{found.reason}]"
    return [
        first,
        "Names known only from a release cannot be listed yet. "
        "To compare with a tree before it is installed, pass --release-root DIR --pin SHA256.",
    ]


class _Stage(NamedTuple):
    """Where a written path has led after some of its names."""

    # The place reached: as the system finds it, and by letters where it finds nothing.
    at: str
    # That place is in a folder the listing shows.
    inside: bool
    # The system found every name so far.
    found: bool
    # The place the system reaches is in a folder the listing shows. Where it
    # reaches nothing: the last folder it did reach is.
    reach: bool


class _Shown:
    """What the listing shows of a link's text and of the place that text names.

    A path is shown from the folder the harness names that holds it, and its
    letters decide which that is. A link's text is letters too, but the system
    reads them through every link on the way: past a link that lies inside a
    named folder and leads out of all of them, the names in a text are names
    of folders that are shown nowhere else. So each name of a text is asked
    about once, where the system finds it. A name is shown only if the system
    looked it up in a folder that is shown, and nothing of a text is shown
    whose end is in no such folder.
    """

    def __init__(self, roots: Roots, display: Callable[[str], str]) -> None:
        self.roots = roots
        self.display = display
        # What a path outside every folder the harness names is shown as.
        self.hidden = relativise("", roots)
        # The folders a path is shown from, each by its letters and where it really is.
        named = {
            os.path.normpath(root.path)
            for root in roots
            if relativise(root.path, (root,)) != self.hidden
        }
        self.named = tuple(folder.rstrip("/") + "/" for folder in named)
        # Where a path has led after each name of it, by the names passed.
        self.stages: dict[str, _Stage] = {}

    def _inside(self, place: str) -> bool:
        place = place.rstrip("/") + "/"
        return any(place.startswith(folder) for folder in self.named)

    def _own(self, names: Sequence[str]) -> int | None:
        """How many names of a path spelt this way spell the named folder that holds it. None where none does."""
        spelt = "/" + "".join(name + "/" for name in names)
        held = [folder for folder in self.named if spelt.startswith(folder)]
        return max(folder.count("/") for folder in held) - 1 if held else None

    def _step(self, stage: _Stage, name: str) -> _Stage:
        at, found = stage.at, stage.found
        if name == "..":
            at = os.path.dirname(at)
        else:
            at = os.path.join(at, name)
            try:
                # Asked also below a name the system does not find: a link
                # there is one a reader of the text would follow.
                if stat.S_ISLNK(os.lstat(at).st_mode):
                    try:
                        at = os.path.realpath(at, strict=True)
                    except OSError:
                        # As far as the system reaches, and by letters from there.
                        at, found = os.path.realpath(at), False
            except OSError, ValueError:
                found = False
        inside = self._inside(at)
        return _Stage(at, inside, found, inside if stage.found else stage.reach)

    def _walk(self, path: str) -> tuple[list[str], list[_Stage]]:
        """The names of an absolute path and where it has led before each and after the last.

        Read one name at a time, as the system reads it. One look at each
        name, and none again for a name another path passed the same way. A
        name the system does not find is read by its letters from the last
        folder it did find.
        """
        top = self._inside("/")
        names = [name for name in path.split("/") if name not in ("", ".")]
        stages = [_Stage("/", top, True, top)]
        passed = ""
        for name in names:
            passed += "/" + name
            known = self.stages.get(passed)
            if known is None:
                known = self.stages[passed] = self._step(stages[-1], name)
            stages.append(known)
        return names, stages

    def _place(self, path: Path) -> str | None:
        """A path as it is shown, or None where it is not."""
        shown = relativise(path, self.roots)
        if shown == self.hidden or not path.is_absolute():
            return None
        names, stages = self._walk(os.fspath(path))
        end = stages[-1]
        if not end.reach:
            return None
        if ".." in names and os.path.realpath(os.path.normpath(path)) != end.at:
            # Past a link, ``..`` goes up from where the link led. The letters
            # name another place then, so the one the system comes to is shown.
            shown = relativise(end.at, self.roots)
            return shown if end.inside and shown != self.hidden else None
        # The names left when each ``..`` has taken back the name before it:
        # the place a reader works out from the letters.
        left: list[int] = []
        for index, name in enumerate(names):
            if name != "..":
                left.append(index)
            elif left:
                left.pop()
        own = self._own([names[index] for index in left])
        if own is None:
            # By its letters it is in no named folder, so it is shown from
            # where the system finds it. That has to be where this path leads.
            real = os.path.realpath(os.path.normpath(path))
            return shown if real == end.at else None
        # A named folder's own name stands for the names that spell it. Each
        # name after them was looked up in the place the path had led to.
        return shown if all(stages[index].inside for index in left[own:]) else None

    def path(self, path: Path) -> str:
        """A place: where a link's text points, or where the system finds it leads."""
        shown = self._place(path)
        return self.hidden if shown is None else self.display(shown)

    def text(self, text: str, target: Path) -> str:
        """A link's text letter for letter, its start shown the way a path is.

        Hidden wherever the place it names is, and wherever one of the names
        it would show was looked up in a folder that is not shown: that name
        is such a folder's.
        """
        if self._place(target) is None:
            return self.hidden
        names, stages = self._walk(os.fspath(target))

        def looked_up_inside(first: int) -> bool:
            return all(
                stages[index].inside
                for index in range(first, len(names))
                if names[index] != ".."
            )

        if not text.startswith("/"):
            # Shown as it is: every name of it, from the link's own folder on.
            own = sum(1 for part in text.split("/") if part not in ("", "."))
            return (
                self.display(text)
                if looked_up_inside(len(names) - own)
                else self.hidden
            )
        # The system reads any number of slashes at the start as one.
        parts = text.lstrip("/").split("/")
        odd = next(
            (at for at, part in enumerate(parts) if part in ("", ".", "..")),
            len(parts),
        )
        head = relativise("/" + "/".join(parts[:odd]), self.roots)
        if head == self.hidden:
            return self.hidden
        # Up to the first name that is not a plain one, the start is shown as
        # a path is. From the named folder's own name on, each name is shown.
        spelt = self._own(parts[:odd])
        if not looked_up_inside(odd if spelt is None else spelt):
            return self.hidden
        rest = "/".join(parts[odd:])
        return self.display(head + ("/" + rest if rest else ""))


def _listing(args: argparse.Namespace) -> int:
    config = paths.resolve()
    ruleset, _ = rules(args, quiet=True)
    scanner = Scanner(ruleset)
    try:
        store = bundle.Store.of(config)
    except HarnessError as failure:
        print(message(validation.Problem("", failure.code)), file=sys.stderr)
        print("So nothing was listed.", file=sys.stderr)
        return 1
    try:
        homes = args.home or skill_homes(locations(config.home), absent=True)
    except InvalidAgentHome as exc:
        print(exc.hint, file=sys.stderr)
        return 1
    aside = kept_now(homes)
    issues = kept_issues(aside, homes, scanner.display)
    about_kept: dict[str, object] = {
        "listed": len(aside.entries),
        "issues": [
            {"reason": item.code, "what": item.what, "next": item.fix}
            for item in issues
        ],
    }
    # Each release leaves one of these for every link it replaces. Nobody needs a line for each.
    links = sum(_only_ours(entry, store.releases) for entry in aside.entries)
    of_ours = (
        f"{links} of them {'is a link that only names' if links == 1 else 'are links that only name'} "
        "a skill in an earlier release"
    )
    if args.kept:
        rows = _kept_rows(aside, homes, store.releases, scanner.display)
        if args.json:
            print(json.dumps({**about_kept, "objects": rows}, sort_keys=True))
            return 0
        for row in rows:
            if row["only_names_release"]:
                continue
            # What was only prepared never stood there.
            place = "It was meant for" if row["why"] == "prepared" else "Its place was"
            print(
                f"{row['provider']} / {row['skill']}  {row['kind']}, {_REPLACED[str(row['why'])]}, {row['at']}. "
                f"It lies in {row['place']}. {place} {row['stood']}."
            )
        print(f"{len(rows)} kept. Nothing removes them but you.")
        if links:
            print(f"{of_ours}. See each with --json.")
        for item in issues:
            print(f"{item.what} {item.fix} [{item.code}]")
        return 0
    if args.release_root is not None:
        try:
            found = bundle.candidate(args.release_root, args.pin)
        except HarnessError as failure:
            print(message(validation.Problem("", failure.code)), file=sys.stderr)
            print(
                "The tree could not be verified, so nothing was listed.",
                file=sys.stderr,
            )
            return 1
    else:
        found = bundle.installed(config, store)
    result = placements.inventory(
        homes,
        state_dir=config.skills_dir,
        release_state_dir=config.skill_release_records_dir,
        store=store,
        reference=found,
    )
    # The key that names an outside path is created on first use. Never create it here.
    shown = _Shown(config.roots(), scanner.display)
    show, written = shown.path, shown.text

    if args.json:
        document = result.to_dict(show, scanner.display, written)
        document["kept"] = about_kept
        print(json.dumps(document, sort_keys=True))
        return 0
    pin = found.release_id if found.manifest is not None else None
    for line in _reference(found):
        print(line)
    for made_from, reason in (
        ("checkout", result.records_reason),
        ("release", result.release_records_reason),
    ):
        if reason == "skill_locations_invalid":
            print(
                f"The folder of {made_from} installation records is a link, so no record was read. "
                f"[{reason}]"
            )
        elif reason:
            print(f"The {made_from} installation records could not be read. [{reason}]")
    print(
        "Entries not named: "
        + ", ".join(
            f"{scanner.display(view.home.provider)} {view.unnamed}"
            for view in result.homes
        )
        + "."
    )
    width = max(
        (len(scanner.display(row.skill)) for row in result.placements), default=0
    )
    by_home: dict[int, list[placements.Placement]] = {}
    for row in result.placements:
        by_home.setdefault(row.home, []).append(row)
    for position, view in enumerate(result.homes):
        note = (
            ""
            if view.state == "ok"
            else "  (no skills folder)"
            if view.state == "absent"
            else f"  (could not be read [{view.reason}])"
        )
        print(f"{scanner.display(view.home.provider)}{note}")
        for row in by_home.get(position, ()):
            where = ""
            if row.target is not None:
                named = show(row.target)
                where = "  -> " + named
                led = show(row.resolves_to) if row.resolves_to is not None else named
                if led != named:
                    where += " = " + led
                if row.text is not None and row.match != "match":
                    # On a row that needs a look, the text exactly as the link holds it.
                    literal = written(row.text, row.target)
                    if literal != named:
                        where += f"  (link text: {literal})"
            print(
                f"  {scanner.display(row.skill):<{width}}  {_KIND[row.kind]:<20}  "
                f"{_compared(row)}; {_recorded(row, pin)}{where}"
            )
    total = len(result.placements)
    kinds = Counter(row.kind for row in result.placements)
    detail = ", ".join(
        f"{count} {_KINDS[kind] if count != 1 else _KIND[kind]}"
        for kind, count in kinds.most_common()
    )
    print(
        f"{total} placement{'s' if total != 1 else ''}"
        + (f": {detail}." if detail else ".")
    )
    if pin:
        same = sum(1 for row in result.placements if row.match == "match")
        print(f"{same} of {total} match what they were compared with.")
    print(
        f"This listing looked at {result.entries_listed} entries in the agents' folders "
        f"and read {result.records_read} installation records."
    )
    if aside.entries:
        print(
            f"Kept, not deleted: {len(aside.entries)} on the list. "
            + (f"{of_ours}. " if links else "")
            + "See them with harness skills inventory --kept."
        )
    for item in issues:
        print(f"{item.what} {item.fix} [{item.code}]")
    return 0


def _move(args: argparse.Namespace) -> int:
    """`skills move`: the installed release gets the place of what comes from elsewhere."""
    config = paths.resolve()
    ruleset, _ = rules(args, quiet=True)
    scanner = Scanner(ruleset)
    found, store = bundle.source(config)
    if found.state == "unmanaged":
        print(
            "This machine has no installed release, so there is nothing to move to. "
            f"[{found.reason}]",
            file=sys.stderr,
        )
        return 3
    if store is None or found.manifest is None:
        refusal = release_blocked(found)
        print(f"{refusal.what} {refusal.fix} [{refusal.code}]", file=sys.stderr)
        return 3
    if not (args.dry_run or args.home or args.all):
        # A forgotten option must not change every agent's folder in one run.
        # Refused here, before anything is listed, locked or made.
        print(
            "A move that writes must be told where. Pass --home PROVIDER=DIR for one agent's "
            "skills folder, or --all for every discovered folder. Nothing was changed. "
            "[skill_move_unchosen]",
            file=sys.stderr,
        )
        return 3
    if args.take and not (
        args.home and len(args.home) == 1 and args.skill and len(set(args.skill)) == 1
    ):
        # Nobody gives up what stands in several places with one word.
        print(
            "Taking what no record names needs one --home PROVIDER=DIR and one --skill NAME. "
            "Nothing was changed. [skill_take_unchosen]",
            file=sys.stderr,
        )
        return 3
    try:
        # Without --home: every discovered folder, for --all and for a preview. A
        # folder named by hand gets the kind its agent needs.
        homes = chosen(args.home, config.home)
    except InvalidAgentHome as exc:
        print(exc.hint, file=sys.stderr)
        return 1
    if not homes:
        print(
            "No agent found. Set up an agent or choose its skills folder with --home PROVIDER=DIR."
        )
        return 0
    state, records = config.skills_dir, config.skill_release_records_dir
    try:
        if args.skill:
            # A name that matches nothing is said so before anything is locked or made.
            known = {
                row.skill
                for row in placements.inventory(
                    homes,
                    state_dir=state,
                    release_state_dir=records,
                    store=store,
                    reference=found,
                ).placements
            }
            for name in args.skill:
                if name not in known:
                    print(
                        f"No placement of {scanner.display(name)} was found in the chosen folders.",
                        file=sys.stderr,
                    )
                    return 3
        outcome = move.run(
            homes,
            state_dir=state,
            release_state_dir=records,
            store=store,
            installed=lambda: bundle.source(config)[0],
            names=set(args.skill) if args.skill else None,
            accept_links=args.accept_links,
            take=args.take,
            write=not args.dry_run,
            agents=agent_folders(config.home),
        )
    except HarnessError as failure:
        print(message(validation.Problem("", failure.code)), file=sys.stderr)
        return 1
    except OSError:
        print(message(validation.Problem("", "skill_move_io")), file=sys.stderr)
        return 1
    labels = [scanner.display(home.provider) for home in homes]
    shown = _Shown(config.roots(), scanner.display)
    # An agent that has no skills folder yet has nothing to move. A folder named by hand that is not there is a mistake.
    unread = [
        (home, reason)
        for home, reason in outcome.unread
        if reason is not None or args.home
    ]
    if args.json:
        document = {
            "schema": "agent-harness/skill-move/1",
            "dry_run": args.dry_run,
            "steps": [
                {
                    **step.to_dict(),
                    "provider": labels[step.row.home],
                    "skill": scanner.display(step.row.skill),
                    "kept": kept_place(step.kept, scanner.display)
                    if step.kept
                    else None,
                }
                for step in outcome.steps
            ],
            "unread": [
                {"home": home, "provider": labels[home], "reason": reason}
                for home, reason in unread
            ],
            "bundle_closed": outcome.reference.closed,
        }
        print(json.dumps(document, sort_keys=True))
    else:
        for home, reason in unread:
            print(
                f"{labels[home]}  "
                + (
                    f"could not be read, so nothing in this agent's folder was looked at. [{reason}]"
                    if reason
                    else "There is no skills folder at that place, so there is nothing to do. [skill_home_missing]"
                )
            )
        for step in outcome.steps:
            row = step.row
            print(
                f"{labels[row.home]} / {scanner.display(row.skill)}  "
                + _step_words(step, _ways(homes[row.home], scanner.display, row.skill))
                + (
                    _taken_words(step, outcome.reference, homes, shown)
                    if step.taken
                    else ""
                )
                + (
                    " The installation that was interrupted here is ended."
                    if step.action == "refused"
                    and row.release_record == "pending"
                    and not args.dry_run
                    else ""
                )
                + kept_words([step.kept] if step.kept else [], scanner.display)
            )
        if not outcome.steps and not unread:
            print("No placement to move.")
        if outcome.reference.closed:
            print(SHUT)
        if args.dry_run:
            print("Nothing was changed.")
        elif any(step.action == "moved" for step in outcome.steps):
            print(
                "Look at the agent. What was replaced stays kept: see harness skills inventory --kept."
            )
    if any(step.action == "failed" for step in outcome.steps):
        return 1
    refused = any(step.action == "refused" for step in outcome.steps)
    return 3 if refused or unread else 0


def _step_words(step: move.Step, ways: Mapping[str, str]) -> str:
    """What a move did or would do to one placement, and for one it left, the step that settles it."""
    if step.action == "ended":
        return "ended the installation that was interrupted here."
    if words := _UNMOVED.get(step.reason or ""):
        return f"{words[0]} {words[1].format(**ways)} [{step.reason}]"
    if note := _not_here(step.reason or "", step.row.key, ways):
        return f"{note.what} {note.fix} [{note.code}]"
    if step.action in ("refused", "failed"):
        of_checkout = step.row.release_reason is None and step.row.record_reason
        what, fix, code = link_refusal(
            step.reason,
            step.row.key,
            release=True,
            records="skills" if of_checkout else None,
        )
        return f"{what} {fix} [{code}]"
    done = "moved" if step.action == "moved" else "would move"
    return f"{done} to the installed release. {_reading(step.row)}"


def _taken_words(
    step: move.Step,
    reference: bundle.Reference,
    homes: Sequence[skills.Home],
    shown: _Shown,
) -> str:
    """What a person gives up, or gave up: what stood there and where to compare it with the release."""
    row = step.row
    what = "folder" if row.text is None else "link"
    leads = f" that leads to {shown.path(row.resolves_to)}" if row.resolves_to else ""
    words = f" A {what} {'stood' if step.kept else 'stands'} there{leads}."
    if row.match == "match" or reference.root is None:
        return words
    mine = (
        kept_place(step.kept, shown.display)
        if step.kept
        else _standing(homes[row.home].skills_dir, row.skill, shown.display)
    )
    theirs = reference.root / "skills" / row.skill
    return f"{words} Compare {mine} with {shown.path(theirs)}."


def _reading(row: placements.Placement) -> str:
    """What the move changes for an agent that reads the skill, by the comparison made before it."""
    why = _WHY.get(row.reason or "", "see the inventory")
    if row.match == "match":
        return "Agents read the same files."
    if row.match == "differs":
        return f"Agents read other text: {why} [{row.reason}]."
    if row.match == "target_missing":
        return "Agents could not load it before."
    return f"What stood there was not compared: {why} [{row.reason}]."


def run(argv: Sequence[str]) -> int:
    args = _parse(argv)
    if args.action == "bundle":
        return _emit(args)
    if args.action == "inventory":
        return _listing(args)
    if args.action == "move":
        return _move(args)
    if args.action not in ("check", "repair"):
        return _author(args)
    repair = args.action == "repair" or args.repair
    if repair and bundle.source(paths.resolve())[0].state != "unmanaged":
        # Whatever folders the options name. It knows neither moves nor their lock,
        # and it tells whose a link is by where that leads.
        print(message(validation.Problem("", "skill_repair_managed")), file=sys.stderr)
        return 3
    try:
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
            state_dir=args.state_dir
            or bundle.records_dir(paths.resolve(), args.release_root),
            repair=repair,
            agents=agent_folders(paths.resolve().home) if repair else (),
        )
        kept = [[kept_place(at, str) for at in row.backups] for row in report.rows]
        if args.json:
            document = report.to_dict()
            document["backups"] = kept
            print(json.dumps(document, sort_keys=True))
        else:
            if report.issue:
                print(f"error code={report.issue}", file=sys.stderr)
            for row, places in zip(report.rows, kept, strict=True):
                print(
                    f"home={row.home} skill={row.skill} before={row.before} before_reason={row.before_reason} state={row.state} action={row.action} reason={row.reason}"
                    + "".join(f" kept={place}" for place in places)
                )
                if row.reason == "skill_darwin_copy_unsupported":
                    print(
                        "Darwin copy mode is unsupported. Use links where supported.",
                        file=sys.stderr,
                    )
                if row.reason == "skill_identity_unproven":
                    print(
                        f"{_AGAIN} use another volume. Preserve any existing copy.",
                        file=sys.stderr,
                    )
                if row.reason == "skill_identity_unsupported":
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
