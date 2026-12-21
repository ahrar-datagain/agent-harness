"""Local Git privacy checks. All terminal diagnostics omit matched values."""

import argparse
import re
import secrets
import shlex
import shutil
import sys
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Never

from harness_core import files, leak, terminal
from harness_core.errors import HarnessError
from harness_core.leak import registration as hooks
from harness_core.leak.denylist import WORD_HINT
from harness_core.leak.model import Match
from harness_core.leak.repository import Repository
from harness_core.leak.review import Review, entries, push_selection
from harness_core.leak.scan import Scanner

from . import private_list

_STATE_REPAIR = (
    "Check that the harness-leak folder in Git's common directory is private and yours. "
    "Restore harness-leak/state.json from a trusted backup or follow the repair steps "
    "in docs/protect-a-repository.md in agent-harness."
)

_MESSAGES = {
    "leak_not_repository": "Run this command inside a Git working tree.",
    "leak_range_invalid": "Give a revision such as HEAD or a range such as HEAD~1..HEAD.",
    "leak_missing_history": "Fetch the missing Git objects and try again.",
    "leak_tag_tree": "This ref points directly at a tree. Push a tag on a commit instead.",
    "leak_git_failed": "Git could not read the required objects or configuration. Check git status and fetch any missing history.",
    "leak_state_invalid": _STATE_REPAIR,
    "state_file_invalid": _STATE_REPAIR,
    "leak_hook_conflict": "Another setting overrides the hooks. Check git hook list commit-msg and git hook list pre-push.",
    "leak_index_invalid": "Resolve the unmerged index entries and try again.",
    "leak_push_input": "Git supplied an incomplete ref update. Check your refspec and retry.",
}


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "For command help, add --help after leak.\n")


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
    scan.add_argument(
        "--all",
        action="store_true",
        help="Show every group of findings, including those after the first 20",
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
        actions.add_parser(action).add_argument("ids", nargs="+", metavar="ID")
    return parser.parse_args(argv)


def _command(rules: leak.Ruleset) -> str:
    """A hook can run even in a shell without the harness on PATH."""
    program = hooks.program()
    if shutil.which("harness") == str(program):
        return "harness leak"
    home = Path.home()
    local = program.is_relative_to(home)
    path = str(program.relative_to(home) if local else program)
    if Scanner(rules).display(path) != path:
        print(
            "For PATH setup see docs/protect-a-repository.md in your agent-harness folder."
        )
        return "harness leak"
    return ('"$HOME"/' if local else "") + shlex.quote(path) + " leak"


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
            f"This Git cannot run configured hooks. For Git 2.54 or newer, {remedy}, then run {_command(rules)} protect again."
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
    repo: Repository,
    state: hooks.State,
    *,
    record: bool = False,
    notice: bool = False,
    scan: private_list.WorkspaceScan | None = None,
    protected: bool = False,
) -> Review:
    private, note = private_list.read() if scan is None else (scan.private, None)
    if notice and note:
        print("Private names are not checked.", note)
    state.strict = state.strict or repo.strict()
    allowed = None
    if state.strict:
        allowed = leak.AllowBinary.parse(repo.committed_policy())
    if scan is not None and not state.strict and not protected:
        rs = scan.ruleset(repo.root, classes=leak.PRODUCT)
    else:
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
                f"Git identity changed. Check your settings and run {_command(rs)} protect again. [identity_changed]"
            )
        current = None
    return Review(
        repo,
        rs,
        state,
        entries(private, state.evidence(), strict=state.strict),
        current,
    )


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
        f"Commits and pushes are checked in this repository. Run {_command(check.rules)} status to verify."
    )
    return 0


def _status(repo: Repository) -> int:
    state = hooks.load(repo)
    check = _review(repo, state or hooks.State(), notice=True)
    command = _command(check.rules)
    active = bool(_client_report(check.rules) and state and hooks.active(repo))
    print(
        _profile(check.state),
        "rules.",
        "Protection active."
        if active
        else f"Protection is not active. Run {command} protect.",
    )
    if state:
        scanner = Scanner(check.rules)
        for rule, token in check.terms.items():
            if token in state.terms:
                print(f"{rule} already used here.")
        for identifier, approval in state.approvals.items():
            if approval.approved:
                print(
                    f"Approved {identifier} {approval.rule} {scanner.display(approval.path)}:{approval.line}. To undo run {command} revoke {identifier}"
                )
    return 0 if active else 3


def _decision(repo: Repository, identifiers: Sequence[str], *, approve: bool) -> int:
    state = hooks.load(repo)
    selected: dict[str, hooks.Approval] = {}
    for position, identifier in enumerate(identifiers, 1):
        item = state.approvals.get(identifier) if state else None
        if not item or item.approved == approve:
            # Never echo arbitrary pasted text as an identifier.
            label = (
                identifier
                if re.fullmatch("[0-9a-f]{16}", identifier)
                else f"at position {position}"
            )
            print(
                f"Unknown {'finding' if approve else 'approval'} ID {label}. Nothing changed. Run the check again or list the approvals with the status command."
            )
            return 2
        selected[identifier] = item
    assert state and selected
    if approve:
        if reason := terminal.refusal():
            print(reason, "No approval was recorded.")
            return 3
        scanner = Scanner(_review(repo, state).rules)
        for identifier, item in selected.items():
            print(
                f"{identifier}  {item.rule} at {scanner.display(item.path)}:{item.line}"
            )
        try:
            answer = input(
                "Allow each listed value for its rule and path? Type yes to confirm. "
            )
        except EOFError:
            answer = ""
        if answer != "yes":
            print("No approval was recorded.")
            return 3
    # Ask outside the lock. Revalidate the entire batch before changing one ID.
    with files.exclusive_lock(hooks.private(repo) / "lock"):
        latest = hooks.load(repo)
        if (
            not latest
            or latest.key != state.key
            or any(latest.approvals.get(i) != item for i, item in selected.items())
        ):
            print("A finding changed. No decisions were saved. Run the check again.")
            return 3
        for identifier in selected:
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
                state.remember(repo, [address])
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


# Bound the default output to 20 groups even for thousands of repeated log
# lines. Scan every byte regardless. A manual scan can display all groups.
_REPORT_LIMIT = 20
_NOTES = {
    "path.home": "your home path",
    "path.uid_runtime": "a user-specific runtime path",
    "addr.ipv4_tailnet": "a private network address",
    "addr.tailnet_host": "a private network host",
    "ref.t3": "a T3 reference",
}


@dataclass(slots=True)
class _Group:
    first: Match
    note: bool
    places: int = 1
    # Only commit notes collapse different files into a single line.
    files: set[str] | None = None

    def priority(self) -> int:
        hit = self.first.hit
        if hit.is_denylist or hit.pattern_id.startswith("token."):
            return 0
        return 2 if self.note else 1


def _group(findings: list[Match], strict: bool, hook: str) -> list[_Group]:
    groups: dict[tuple[str, str, str], _Group] = {}
    for m in findings:
        rule = m.hit.pattern_id
        note = not strict and rule in _NOTES
        if note and hook == "pre-push":
            continue
        summary = note and hook == "commit-msg"
        # Use the private path and value digests. Two distinct files may
        # have the very same redacted display path.
        key = ("", rule, "") if summary else (m.path, rule, m.value)
        if group := groups.get(key):
            group.places += 1
            if group.files is not None:
                group.files.add(m.path)
        else:
            groups[key] = _Group(m, note, files={m.path} if summary else None)
    return sorted(groups.values(), key=_Group.priority)


def _file_count(n: int) -> str:
    return f"{n} {'file' if n == 1 else 'files'}"


def _more(hidden: list[_Group], command: str, target: str, hook: str) -> None:
    paths = {path for g in hidden for path in (g.files or (g.first.path,))}
    if hook == "commit-msg":
        targets: list[str] = []
        if any(g.first.source for g in hidden):
            targets.append("--staged")
        if any(not g.first.source and g.first.hit.path == "message" for g in hidden):
            targets.append('--message "$(git rev-parse --git-path COMMIT_EDITMSG)"')
        how = "run " + " and then run ".join(
            f"{command} scan {t} --all" for t in (targets or ["--staged"])
        )
    elif target == "--message":
        how = "repeat your message scan with --all"
    elif not target:
        how = f"run {command} scan --range REV --all for each pushed tip REV"
    else:
        how = f"run {command} scan {target} --all"
    print(
        f"And {len(hidden)} more in {_file_count(len(paths))}. To see them all, {how}"
    )


def _show(
    check: Review,
    findings: list[Match],
    *,
    hook: str = "",
    address: tuple[str, str] | None = None,
    show_all: bool = False,
    target: str = "--staged",
) -> int:
    strict = check.state.strict
    groups = _group(findings, strict, hook)
    visible = groups if show_all else groups[:_REPORT_LIMIT]
    blocking = [g.first for g in visible if not g.note]
    ids = _remember(check, blocking, address)
    head = ""
    if any(m.commit and m.hit.is_denylist for m in blocking):
        head = (
            check.repo.run("rev-parse", "--verify", "--quiet", "HEAD", missing=True)
            .decode()
            .strip()[:12]
        )
    approve: list[str] = []
    heading = False
    for group in visible:
        m = group.first
        hit = m.hit
        if group.files is not None:
            print(
                f"Note ({hit.pattern_id})  {_NOTES[hit.pattern_id]} in {_file_count(len(group.files))}, first at {hit.path}:{hit.line}:{hit.col}. This may not work on another machine."
            )
            continue
        if group.note and not heading:
            print("Notes")
            heading = True
        hint = hit.fix()
        if group.note:
            hint = "This may not work on another machine."
        elif hit.is_denylist:
            line = hit.pattern_id.split("L")[-1]
            hint = f"This is the name on line {line} of your private list. "
            if m.commit:
                hint += f"Change commit {m.commit} before you push."
                if m.commit == head:
                    hint += " To edit the last commit, run git commit --amend."
            elif m.source and hit.path.startswith(f"tag:{m.source[:12]}:"):
                if hit.path.endswith(":message"):
                    hint += "Remove it from the tag message and recreate the tag before you push."
                else:
                    hint += "Correct the tag name or tagger details and recreate the tag before you push."
            elif not m.source and hit.path.startswith("ref:"):
                hint += "Choose a branch or tag name without it before you push."
            elif not m.source and hit.path in ("identity:name", "identity:email"):
                hint += "Check your Git identity and correct the author or committer details."
            elif hit.line == 0 and hit.col:
                hint += "Remove it from the file name or folder name."
            elif (
                (hook == "commit-msg" or target == "--message")
                and not m.source
                and hit.path == "message"
            ):
                hint += "Take it out of the commit message."
            else:
                hint += "Take it out of the file."
            if strict:
                hint += " " + WORD_HINT
        elif hit.pattern_id.startswith("binary.") and not strict:
            hint = "This file may contain private data. Remove it or check its contents before approving."
        locator = (
            f"commit {m.commit}  "
            if m.commit and not hit.path.startswith(f"commit:{m.commit}:")
            else ""
        )
        places = f"{group.places} places, first " if group.places > 1 else ""
        identifier = ids.get(check.signature(m)) if ids and not group.note else None
        label = f"  ID {identifier}" if identifier else ""
        print(
            f"{_profile(check.state)}  {locator}{places}{hit.render()}  {hint[:1].upper() + hint[1:]}{label}"
        )
        if identifier:
            approve.append(identifier)
    if len(visible) < len(groups) or approve:
        command = _command(check.rules)
        if len(visible) < len(groups):
            _more(groups[len(visible) :], command, target, hook)
        if approve:
            print(
                f"If these are false alarms, open a normal terminal here and run {command} approve",
                *approve,
            )
    if not blocking and not hook:
        print(f"OK ({_profile(check.state)}).")
    return 3 if blocking else 0


def _workspace_review(scan: private_list.WorkspaceScan, repo: Repository) -> Review:
    state = hooks.load(repo)
    return _review(
        repo,
        state or hooks.State(),
        scan=scan,
        protected=state is not None or hooks.included(repo),
    )


def range_hits(
    scan: private_list.WorkspaceScan, repo: Repository, expr: str
) -> list[leak.Hit]:
    """The CLI range verdict without writing approvals or printing diagnostics."""
    check = _workspace_review(scan, repo)
    findings = check.inspect(repo.commit_range(expr), use_cache=False)
    return [
        group.first.hit
        for group in _group(findings, check.state.strict, "")
        if not group.note
    ]


@private_list.with_report
def _check(
    scan: private_list.WorkspaceScan, repo: Repository, args: argparse.Namespace
) -> int:
    check = _workspace_review(scan, repo)
    records = check.state.evidence()
    if args.tree:
        leak.scan_tree(
            check.rules, repo.root, paths=repo.tree_paths(), evidence=records
        )
        return _show(check, records.matches, target="--tree", show_all=args.all)
    if args.message:
        leak.scan_text(
            check.rules, args.message.read_bytes(), path="message", evidence=records
        )
        return _show(
            check,
            check.filter(records.matches),
            show_all=args.all,
            target="--message",
        )
    selected = repo.commit_range(args.range) if args.range else repo.staged()
    return _show(
        check,
        check.inspect(selected),
        target=f"--range {selected.range_hint}" if args.range else "--staged",
        show_all=args.all,
    )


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
        return _show(check, findings + check.filter(records.matches), hook="commit-msg")
    if len(argv) == 3 and argv[0] == "pre-push":
        raw = sys.stdin.buffer.read()
        if not raw:
            return 0
        address = state.remote(argv[1], argv[2])
        known = address[1] in state.remotes.get(address[0], ())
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
            hook="pre-push",
            target=f"--range {selected.range_hint}" if selected.range_hint else "",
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
                # A dangling include has no private state to lock. Do not
                # recreate the missing folder or follow a replacement link.
                folder = hooks.private(repo)
                with (
                    files.exclusive_lock(folder / "lock")
                    if not folder.is_symlink() and folder.is_dir()
                    else nullcontext()
                ):
                    hooks.remove(repo)
            print("Git protection removed. Other hooks are unchanged.")
            return 0
        return _decision(repo, args.ids, approve=args.action == "approve")
    except (HarnessError, OSError, UnicodeError) as error:
        if isinstance(error, HarnessError) and error.code.startswith(
            "workspace_policy_"
        ):
            raise
        if (
            isinstance(error, leak.LeakError)
            and error.code == "leak_allow_binary_bad_line"
        ):
            print(
                f"Invalid committed leak-allow-binary at line {error.detail['line']}. "
                "Staging a fix alone cannot change that version. Start a branch from a "
                "known-good revision and reapply your changes with a path glob and "
                "a reason per entry. [leak_allow_binary_bad_line]"
            )
        elif isinstance(error, leak.LeakError) and "line" in error.detail:
            from harness_core.skills.validation import Problem

            from .skills import message

            print(message(Problem("", error.code, detail=error.detail)))
        else:
            code = error.code if isinstance(error, HarnessError) else "leak_io_error"
            print(
                f"{_MESSAGES.get(code, 'Cannot read the required files. Check paths and permissions.')} [{code}]"
            )
        return 3 if internal else 1
