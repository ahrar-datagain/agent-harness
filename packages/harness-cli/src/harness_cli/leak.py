"""Local Git privacy checks. All terminal diagnostics omit matched values."""

import argparse
import secrets
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Never

from harness_core import files, leak, terminal
from harness_core.errors import HarnessError
from harness_core.leak import registration as hooks
from harness_core.leak.model import Match
from harness_core.leak.repository import Repository
from harness_core.leak.review import Review, entries, push_selection
from harness_core.leak.scan import Scanner

from . import private_list

_MESSAGES = {
    "leak_not_repository": "Run this command inside a Git working tree.",
    "leak_range_invalid": "Give a revision such as HEAD or a range such as HEAD~1..HEAD.",
    "leak_missing_history": "Fetch the missing Git objects and try again.",
    "leak_tag_tree": "This ref points directly at a tree. Push a tag on a commit instead.",
    "leak_git_failed": "Git could not read the required objects or configuration. Check git status and fetch any missing history.",
    "leak_state_invalid": "Check ownership and permissions on the harness-leak folder in Git's common directory.",
    "leak_hook_conflict": "Another setting overrides the hooks. Check git hook list commit-msg and git hook list pre-push.",
    "leak_allow_binary_bad_line": "Give a binary path glob followed by its reason in leak-allow-binary.",
    "leak_index_invalid": "Resolve the unmerged index entries and try again.",
    "leak_push_input": "Git supplied an incomplete ref update. Check your refspec and retry.",
}


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "Use harness leak --help for the available commands.\n")


def parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = Parser(
        prog="harness leak",
        allow_abbrev=False,
        description="Check local Git changes. Exit 0 means pass, 3 means blocked, 1 means no report, 2 means usage.",
    )
    actions = parser.add_subparsers(dest="action", required=True)
    scan = actions.add_parser(
        "scan", allow_abbrev=False, help="Check changes without installing hooks"
    )
    target = scan.add_mutually_exclusive_group(required=True)
    target.add_argument("--staged", action="store_true")
    target.add_argument(
        "--range",
        metavar="REV|A..B",
        help="Check everything reachable from one revision or the commits in a range",
    )
    target.add_argument("--message", type=Path, metavar="FILE")
    target.add_argument(
        "--tree",
        action="store_true",
        help="Report everything, including existing findings",
    )
    protect = actions.add_parser(
        "protect",
        allow_abbrev=False,
        help="Check commits and pushes in this repository",
    )
    protect.add_argument("--dry-run", action="store_true")
    actions.add_parser("unprotect", help="Remove just this repository's protection")
    actions.add_parser("status", help="Show protection and approvals")
    for action in ("approve", "revoke"):
        actions.add_parser(action).add_argument("id", metavar="ID")
    return parser.parse_args(argv)


def _client_report(rules: leak.Ruleset) -> bool:
    scanner = Scanner(rules)
    programs = hooks.clients()
    if not programs or not programs[0][1]:
        remedy = (
            "brew install git"
            if sys.platform == "darwin"
            else "install your distribution's latest Git package"
        )
        print(
            f"This Git cannot run configured hooks. For Git 2.54 or newer, {remedy}, then run harness leak protect again."
        )
    for program, supported in programs:
        path = str(program)
        if path.startswith(str(Path.home()) + "/"):
            path = "~" + path[len(str(Path.home())) :]
        path = scanner.display(path)
        if not supported:
            print(f"Commits made with {path} aren't checked.")
        else:
            print(f"{path} supports configured hooks.")
    return bool(programs and programs[0][1])


def _review(
    repo: Repository, state: hooks.State, *, record: bool = False, notice: bool = False
) -> Review:
    private, note = private_list.read()
    if notice and note:
        print("Private names are not checked.", note)
    state.strict = state.strict or repo.strict()
    allowed = None
    if state.strict:
        allowed = leak.AllowBinary.parse(repo.committed_policy())
    rs = leak.Ruleset.local(
        private,
        classes=leak.STRICT if state.strict else leak.PRODUCT,
        allow_binary=allowed,
    )
    current = repo.identity()
    token = state.identity_token(current)
    if record:
        state.identity = token
    if state.identity != token:
        if state.identity:
            print(
                "Git identity changed. Check your settings and run harness leak protect again. [identity_changed]"
            )
        current = None
    return Review(repo, rs, state, entries(private, state.evidence()), current)


def _profile(state: hooks.State) -> str:
    return "strict" if state.strict else "product"


def _protect(repo: Repository, preview: bool) -> int:
    existing = hooks.load(repo)
    state = existing or hooks.State()
    check = _review(repo, state, record=True, notice=True)
    if not _client_report(check.rules):
        return 3
    print(
        f"{_profile(state)} rules. Checking tracked files for names already used here."
        if check.terms
        else f"{_profile(state)} rules.",
        flush=True,
    )
    counts = check.baseline(preview=preview)
    state.terms = [check.terms[identifier] for identifier in counts]
    for identifier, count in sorted(counts.items()):
        print(
            f"Line {identifier.split('L')[-1]} of your list is already used in {count} {'file' if count == 1 else 'files'}, so it's allowed here."
        )
    if preview:
        print(
            "Would check staged content and messages at commit-msg, and finished commits at pre-push. Existing hooks stay in place."
        )
        return 0
    files.ensure_private_dir(hooks.private(repo))
    with files.exclusive_lock(hooks.private(repo) / "lock"):
        latest = hooks.load(repo)
        if latest:
            if latest.key != state.key:
                raise leak.LeakError("leak_state_invalid", rule="G.2")
            state.approvals = latest.approvals
            state.remotes = latest.remotes
            state.stale = latest.stale
        state.remember(repo, hooks.addresses(repo, state), initial=latest is None)
        hooks.register(repo, state)
    print(
        "Commits and pushes are checked in this repository. Run harness leak status to verify."
    )
    return 0


def _status(repo: Repository) -> int:
    state = hooks.load(repo)
    check = _review(repo, state or hooks.State(), notice=True)
    active = bool(_client_report(check.rules) and state and hooks.active(repo))
    print(
        _profile(check.state),
        "rules.",
        "Protection active."
        if active
        else "Protection is not active. Run harness leak protect.",
    )
    if state:
        scanner = Scanner(check.rules)
        for rule, token in check.terms.items():
            if token in state.terms:
                print(f"{rule} already used here.")
        for identifier, approval in state.approvals.items():
            if approval.approved:
                print(
                    f"Approved {identifier} {approval.rule} {scanner.display(approval.path)}:{approval.line}. To undo run harness leak revoke {identifier}"
                )
    return 0 if active else 3


def _decision(repo: Repository, identifier: str, *, approve: bool) -> int:
    if approve and (reason := terminal.refusal()):
        print(reason, "No approval was recorded.")
        return 3
    state = hooks.load(repo)
    item = state.approvals.get(identifier) if state else None
    if not state or not item or item.approved == approve:
        print(
            "Unknown finding or approval. Run the check again or use harness leak status."
        )
        return 3
    if approve:
        check = _review(repo, state)
        print(f"{item.rule} at {Scanner(check.rules).display(item.path)}:{item.line}")
        if (
            input("Allow this value for this rule and path? Type yes to confirm. ")
            != "yes"
        ):
            print("No approval was recorded.")
            return 3
    with files.exclusive_lock(hooks.private(repo) / "lock"):
        latest = hooks.load(repo)
        if not latest or latest.approvals.get(identifier) != item:
            print("The finding changed. Run the check again.")
            return 3
        if approve:
            latest.approvals[identifier].approved = True
        else:
            del latest.approvals[identifier]
        hooks.save(repo, latest)
    print("Approved." if approve else "Revoked.")
    return 0


def _remember(
    check: Review, findings: list[Match], address: tuple[str, str] | None
) -> dict[str, str]:
    """The check is authoritative even when optional local records cannot be written."""
    if not findings and not address:
        return {}
    repo = check.repo
    try:
        if not hooks.private(repo).exists():
            return {}
        with files.exclusive_lock(hooks.private(repo) / "lock"):
            state = hooks.load(repo)
            if not state or state.key != check.state.key:
                return {}
            if address and not findings:
                state.remember(repo, {address[0]: address[1]})
            ids = {
                item.signature: i
                for i, item in state.approvals.items()
                if not item.approved
            }
            for match in findings:
                signature = check.signature(match)
                if signature and signature not in ids:
                    hit = match.hit
                    identifier = secrets.token_hex(8)
                    state.approvals[identifier] = hooks.Approval(
                        signature, hit.pattern_id, hit.path, hit.line
                    )
                    ids[signature] = identifier
            hooks.save(repo, state)
            return ids
    except OSError, HarnessError:
        return {}


def _show(
    check: Review,
    findings: list[Match],
    *,
    quiet: bool = False,
    message: bool = False,
    address: tuple[str, str] | None = None,
) -> int:
    ids = _remember(check, findings, address)
    if not findings:
        if not quiet:
            print(f"OK ({_profile(check.state)}).")
        return 0
    head = ""
    if any(m.commit and m.hit.is_denylist for m in findings):
        head = (
            check.repo.run("rev-parse", "--verify", "--quiet", "HEAD", missing=True)
            .decode()
            .strip()[:12]
        )
    for m in dict.fromkeys(findings):
        hit = m.hit
        hint = hit.fix()
        if hit.is_denylist:
            line = hit.pattern_id.split("L")[-1]
            hint = f"This is the name on line {line} of your private list. "
            if m.commit:
                hint += f"Change commit {m.commit} before you push."
                if m.commit == head:
                    hint += " To edit the last commit, run git commit --amend."
            elif message and not m.source and hit.path == "message":
                hint += "Take it out of the commit message."
            else:
                hint += "Take it out of the file."
        elif hit.pattern_id.startswith("binary.") and not check.state.strict:
            hint = "This file may contain private data. Remove it or check its contents before approving."
        locator = (
            f"commit {m.commit}  "
            if m.commit and not hit.path.startswith(f"commit:{m.commit}:")
            else ""
        )
        print(
            f"{_profile(check.state)}  {locator}{hit.render()}  {hint[:1].upper() + hint[1:]}"
        )
        identifier = ids.get(check.signature(m))
        if identifier:
            print(
                f"If this is a false alarm, a person can allow it. Open a terminal here and run harness leak approve {identifier}"
            )
    return 3


def _check(repo: Repository, args: argparse.Namespace) -> int:
    state = hooks.load(repo) or hooks.State()
    check = _review(repo, state)
    records = state.evidence()
    if args.tree:
        leak.scan_tree(
            check.rules, repo.root, paths=repo.tree_paths(), evidence=records
        )
        return _show(check, records.matches)
    if args.message:
        leak.scan_text(
            check.rules, args.message.read_bytes(), path="message", evidence=records
        )
        return _show(check, check.filter(records.matches), message=True)
    selected = repo.commit_range(args.range) if args.range else repo.staged()
    return _show(check, check.inspect(selected))


def _hook(repo: Repository, argv: Sequence[str]) -> int:
    state = hooks.load(repo)
    if not state:
        return 1
    check = _review(repo, state)
    if len(argv) == 2 and argv[0] == "commit-msg":
        findings = check.inspect(repo.staged())
        records = state.evidence()
        leak.scan_text(
            check.rules, Path(argv[1]).read_bytes(), path="message", evidence=records
        )
        for person in dict.fromkeys(repo.identities()):
            leak.scan_identity(
                check.rules, *person, identity=check.identity, evidence=records
            )
        return _show(
            check, findings + check.filter(records.matches), quiet=True, message=True
        )
    if len(argv) == 3 and argv[0] == "pre-push":
        raw = sys.stdin.buffer.read()
        if not raw:
            return 0
        address = state.remote(argv[1], argv[2])
        known = state.remotes.get(address[0]) == address[1]
        if not known:
            print(
                "Checking full history because this remote address is new.", flush=True
            )
        shared = hooks.same_receiver(repo, argv[1], argv[2])
        selected = push_selection(repo, argv[1], raw, known, state, shared=shared)
        if known and len(selected.commits) >= 1000:
            print("Checking the outgoing history. This may take a moment.", flush=True)
        return _show(
            check,
            check.inspect(selected),
            quiet=True,
            address=None if known else address,
        )
    return 1


def run(argv: Sequence[str]) -> int:
    internal = bool(argv and argv[0] == "_hook")
    try:
        args = None if internal else parse(argv)
        repo = Repository.current()
        if args is None:
            return _hook(repo, argv[1:])
        if args.action == "scan":
            return _check(repo, args)
        if args.action == "protect":
            return _protect(repo, args.dry_run)
        if args.action == "status":
            return _status(repo)
        if args.action == "unprotect":
            if hooks.included(repo):
                with files.exclusive_lock(hooks.private(repo) / "lock"):
                    hooks.remove(repo)
            print("Git protection removed. Other hooks are unchanged.")
            return 0
        return _decision(repo, args.id, approve=args.action == "approve")
    except (HarnessError, OSError, UnicodeError) as error:
        if (
            isinstance(error, leak.LeakError)
            and "line" in error.detail
            and not error.code.startswith("leak_allow_binary")
        ):
            from harness_core.skills.validation import Problem

            from .skills import message

            print(message(Problem("", error.code, detail=error.detail)))
        else:
            code = error.code if isinstance(error, HarnessError) else "leak_io_error"
            print(
                f"{_MESSAGES.get(code, 'Cannot read the required files. Check paths and permissions.')} [{code}]"
            )
        return 3 if internal else 1
