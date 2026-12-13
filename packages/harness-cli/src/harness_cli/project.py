"""Preview a local suite and bind personal consent to one Git checkout."""

import argparse
import datetime as dt
import difflib
import os
import re
import secrets
import stat
import sys
import tomllib
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, Never, overload

from harness_core import decisions, files, leak, paths, publication, terminal
from harness_core.errors import HarnessError
from harness_core.leak import registration
from harness_core.leak.repository import Repository
from harness_core.project import (
    MARKER,
    PYTEST,
    SCHEMA,
    Descriptor,
    Enrollment,
    Project,
    Purpose,
    describe,
    identifier,
    local_git,
    regular,
    require,
    resolve_project,
)
from harness_core.rules.publish import publish_bytes
from harness_core.skills import tree

from . import private_list

_MESSAGES = {
    "project_missing": "This project has no check setup yet, so run harness project propose to preview it.",
    "project_unapproved": "Local approval is missing or ended. Run harness check approve.",
    "project_recipe_changed": "The command changed. Review it with harness check approve.",
    "project_declined": "No approval saved.",
    "project_private": "Private data detected. Nothing published.",
    "project_git_environment": "Git variables that select another checkout are set here. Run the command from an ordinary shell.",
    "project_conflict": "Project settings conflict. Confirm the agreed project file and checkout before continuing.",
    "project_changed": "Project settings or local consent changed. Review them and try again.",
    "project_invalid": "Project settings are invalid or unsafe. Review the project file and local setup.",
    "project_line_endings": "Could not confirm the project file's line endings. Check the Git attributes and line-ending settings.",
    "project_uncommitted": "Commit the agreed project file and resolve local changes before using it.",
    "project_no_repository": "Open a Git working folder and try again.",
    "leak_denylist_missing": "The enrolled private-name list is missing. Restore it and try again.",
}


def project_message(exc: HarnessError) -> str:
    """Never interpolate paths, parser diagnostics or exception text."""
    return _MESSAGES.get(
        exc.code,
        "Project settings unavailable. Check the checkout and private configuration.",
    )


def _answer(question: str) -> str:
    if reason := terminal.refusal():
        print(reason)
        return ""
    try:
        return input(question).strip().lower()
    except EOFError:
        return ""


def _yes(question: str) -> bool:
    return _answer(question + " [y/N] ") in ("y", "yes")


type _ListIdentity = tuple[Path, tuple[int, ...], tuple[int, ...]]


@dataclass(frozen=True, repr=False)
class _Policy:
    denylist: leak.Denylist
    rules: leak.Ruleset
    builtin_only: bool
    identity: _ListIdentity | None = None

    def matches(self, other: _Policy) -> bool:
        return (
            self.rules.hash == other.rules.hash
            and self.builtin_only == other.builtin_only
            and self.identity == other.identity
        )


def _physical_parent(path: Path) -> Path:
    """Resolve the caller-selected directories without following the last name."""
    try:
        return path.parent.resolve(strict=True) / path.name
    except OSError, RuntimeError:
        raise HarnessError("project_invalid") from None


def _list_identity(source: Path) -> _ListIdentity | None:
    """Allow a symbolic link here, but pin both link and resolved target."""
    try:
        link = source.lstat()
        info = source.stat()
    except FileNotFoundError:
        return None
    except OSError:
        raise HarnessError("project_invalid") from None
    require(stat.S_ISREG(info.st_mode))
    try:
        target = source.resolve(strict=True)
    except OSError, RuntimeError:
        raise HarnessError("project_invalid") from None
    return target, tree.key(info), tree.key(link)


def _policy(project: Project, explicit: Path | None = None) -> _Policy:
    state = registration.load(project.repo)
    strict = project.repo.strict() or bool(state and state.strict)
    required = bool(project.enrollment and not project.enrollment.builtin_only)
    source = explicit or paths.resolve().leak_denylist
    before = _list_identity(source)
    denylist, notice = private_list.read(explicit, required=required)
    require(_list_identity(source) == before, "project_changed")
    return _Policy(
        denylist,
        leak.Ruleset.local(denylist, classes=leak.STRICT if strict else leak.PRODUCT),
        notice is not None,
        before,
    )


def _recheck(before: Project, policy: _Policy, purpose: Purpose) -> None:
    now = resolve_project(paths.resolve(), purpose=purpose)
    if purpose == "use":
        # A check may finish after a branch advances. The recorder owns the
        # exact commit and worktree comparison, including the dated result.
        now = replace(now, head=before.head)
    require(now == before, "project_changed")
    current = _policy(now)
    require(current.matches(policy), "project_changed")
    if now.marker:
        now.descriptor(current.rules, purpose)


def _local_folder(locations: paths.HarnessPaths, project: Project) -> None:
    for root in (locations.config, locations.state):
        require(not root.resolve().is_relative_to(project.repo.root))
    locations.ensure_config_dir(locations.project_config_dir(project.common_id))


def _save_entry(locations: paths.HarnessPaths, entry: Enrollment) -> None:
    files.atomic_write(locations.project_enrollment(entry.common), entry.encode())


@dataclass(repr=False)
class OpenProject:
    store: decisions.DecisionStore
    paths: paths.HarnessPaths
    _project: Project
    _policy: _Policy
    _descriptor: Descriptor
    generation: str
    _approving: bool
    _confirmed: bool = False

    @property
    def repo(self) -> Repository:
        return self._project.repo

    @property
    def tenant(self) -> str:
        return self.store.tenant

    @property
    def project(self) -> str:
        return self.store.project

    @property
    def common_id(self) -> str:
        return self._project.common_id

    @property
    def worktree_id(self) -> str:
        return self._project.worktree_id

    @property
    def descriptor_digest(self) -> str:
        return self._descriptor.digest

    @property
    def argv(self) -> tuple[str, ...]:
        return self._descriptor.argv

    @property
    def denylist(self) -> leak.Denylist:
        return self._policy.denylist

    @property
    def rules(self) -> leak.Ruleset:
        return self.store.rules

    @property
    def builtin_only(self) -> bool:
        return self._policy.builtin_only

    def confirm_privacy(self) -> bool:
        require(self._approving, "project_unapproved")
        self._confirmed = not self.builtin_only or _yes(
            "Use built-in privacy checks only on this machine?"
        )
        return self._confirmed

    @contextmanager
    def enroll(self) -> Generator[None]:
        """Only a successful Scope append inside this block publishes consent."""
        require(
            self._approving and self._confirmed and terminal.person_present(),
            "project_unapproved",
        )
        require(paths.resolve() == self.paths, "project_changed")
        _local_folder(self.paths, self._project)
        with files.exclusive_lock(self.paths.project_lock(self.common_id)):
            _recheck(self._project, self._policy, "approve")
            yield
            require(paths.resolve() == self.paths, "project_changed")
            _recheck(self._project, self._policy, "approve")
            entry = Enrollment(
                self.common_id,
                self.tenant,
                self.project,
                self.descriptor_digest,
                self.generation,
                self.builtin_only,
                True,
            )
            _save_entry(self.paths, entry)
            self._project = replace(self._project, enrollment=entry)
            self._approving = False

    @contextmanager
    def writing(self) -> Generator[None]:
        """Protect one publication, release-to-run or readback against off."""
        local = self._project.enrollment
        require(
            not self._approving
            and local is not None
            and local.enabled
            and self.generation == local.generation,
            "project_unapproved",
        )
        require(paths.resolve() == self.paths, "project_changed")
        with files.shared_lock(self.paths.project_lock(self.common_id)):
            _recheck(self._project, self._policy, "use")
            yield


def _store(
    locations: paths.HarnessPaths,
    tenant: str,
    project: str,
    private: leak.Denylist,
    tz: dt.tzinfo = dt.UTC,
) -> decisions.DecisionStore:
    return decisions.DecisionStore(
        locations,
        tenant,
        project,
        denylist=private,
        stamp_codec=publication.PublicationStamp,
        tz=tz,
    )


@dataclass(frozen=True, repr=False)
class Administration:
    operation: Literal["verify", "read"]
    tenant: str | None
    project: str | None
    denylist: Path | None
    state_dir: str | None
    tz: dt.tzinfo = dt.UTC


def _administration(
    locations: paths.HarnessPaths, args: Administration
) -> decisions.DecisionStore:
    """Verification can inspect a stopped history. Intake still needs consent."""
    require(type(args) is Administration and args.operation in ("verify", "read"))
    try:
        current = resolve_project(
            locations, purpose="verify" if args.operation == "verify" else "inspect"
        )
    except HarnessError as exc:
        if exc.code != "project_no_repository":
            raise
        current = None
    selected = paths.resolve(state_dir=args.state_dir)
    local = current.enrollment if current else None
    if local is None:
        if args.operation == "read" and current and current.marker:
            raise HarnessError("project_unapproved")
        if args.tenant is None or args.project is None or args.denylist is None:
            raise HarnessError(
                "decision_usage"
                if args.operation == "verify"
                else "decision_policy_missing"
            )
        tenant, project = args.tenant, args.project
        if current and current.marker:
            policy = _policy(current, args.denylist)
            desc = current.descriptor(policy.rules, "inspect")
            require(
                (desc.tenant, desc.project) == (tenant, project), "project_conflict"
            )
            private = policy.denylist
        else:
            private, _ = private_list.read(args.denylist, required=True)
    else:
        assert current is not None
        tenant, project = local.tenant, local.project
        require(
            (args.tenant is None or args.tenant == tenant)
            and (args.project is None or args.project == project)
            and selected == locations
            and (
                args.denylist is None
                or _physical_parent(args.denylist) == locations.leak_denylist
            ),
            "project_conflict",
        )
        policy = _policy(current, args.denylist)
        if args.operation == "read" or current.marker:
            current.descriptor(
                policy.rules, "use" if args.operation == "read" else "inspect"
            )
        private = policy.denylist
    return _store(selected, tenant, project, private, args.tz)


@overload
def open_project(*, approve: bool = False) -> OpenProject: ...


@overload
def open_project(*, admin: Administration) -> decisions.DecisionStore: ...


def open_project(
    *, approve: bool = False, admin: Administration | None = None
) -> OpenProject | decisions.DecisionStore:
    try:
        require(type(approve) is bool)
        locations = paths.resolve()
        if admin is not None:
            require(not approve)
            return _administration(locations, admin)
        purpose: Purpose = "approve" if approve else "use"
        current = resolve_project(locations, purpose=purpose)
        policy = _policy(current)
        desc = current.descriptor(policy.rules, purpose)
        local = current.enrollment
        if approve:
            if reason := terminal.refusal():
                print(reason)
                raise HarnessError("project_declined")
            if not local or not local.enabled:
                print(
                    "Join the same project or Start a separate project. Choose separate for a fork."
                )
                choice = _answer("Join this project? [y/N/separate] ")
                if choice in ("separate", "s"):
                    _proposal(current, policy, separate=True)
                    raise HarnessError("project_declined")
                require(choice in ("y", "yes", "join", "j"), "project_declined")
            if desc.other_suites:
                require(
                    _yes(
                        "Other suites are present. Review only the named local suite?"
                    ),
                    "project_declined",
                )
            if policy.builtin_only:
                print(
                    "No private-name list found. Only built-in privacy checks are available."
                )
            generation = secrets.token_hex(32)
        else:
            if local is None:
                raise HarnessError("project_unapproved")
            generation = local.generation
        return OpenProject(
            _store(locations, desc.tenant, desc.project, policy.denylist),
            locations,
            current,
            policy,
            desc,
            generation,
            approve,
        )
    except HarnessError:
        raise
    except Exception:
        raise HarnessError("unavailable") from None


def off() -> int:
    locations = paths.resolve()
    project = resolve_project(locations, purpose="off")
    current = project.enrollment
    if not current or not current.enabled:
        print("Local checks are already off.")
        return 0
    print("Turn off checks for this checkout and its linked worktrees.")
    if not _yes("Turn off these local checks and keep their dated results?"):
        print("Local checks unchanged.")
        return 3
    with files.exclusive_lock(locations.project_lock(project.common_id)):
        require(
            locations == paths.resolve()
            and resolve_project(locations, purpose="off") == project,
            "project_changed",
        )
        _save_entry(
            locations, replace(current, generation=secrets.token_hex(32), enabled=False)
        )
    print("Local checks off. Shared project settings unchanged.")
    return 0


def _suggests_pytest(project: Project) -> bool:
    if project.head is None:
        return False
    repo = project.repo
    names = (
        "pytest.ini",
        ".pytest.ini",
        "pyproject.toml",
        "setup.cfg",
        "tox.ini",
        "pytest.toml",
        ".pytest.toml",
        "package.json",
        "Makefile",
    )
    entries = local_git(repo, "ls-tree", "-z", project.head, "--", *names)
    files_found = {
        entry.partition(b"\t")[2]: entry for entry in entries.split(b"\0") if entry
    }
    if not files_found or not all(
        row.startswith(b"100") for row in files_found.values()
    ):
        return False
    if files_found.keys() - {
        b"pyproject.toml",
        b"pytest.ini",
        b".pytest.ini",
        b"pytest.toml",
        b".pytest.toml",
    }:
        return False
    count = len(files_found)
    if b"pyproject.toml" in files_found:
        raw = local_git(repo, "cat-file", "blob", project.head + ":pyproject.toml")
        try:
            settings = tomllib.loads(raw.decode()).get("tool", {})
        except ValueError:
            return False
        if not isinstance(settings, dict) or "pytest" not in settings:
            count -= 1
    return count == 1


def _new(project: Project, tenant: str | None, suite: str | None) -> bytes:
    if suite is None:
        if _suggests_pytest(project):
            print("Suggested from the pytest settings. No tests have run.")
            suite = "pytest"
        else:
            print(
                "No single local test command found. Choose one in the setup preview."
            )
            suite = _answer(
                "Choose pytest or private (command exit only), or press Enter to cancel: "
            )
    require(suite in ("pytest", "private"), "project_declined")
    if suite == "private":
        print("Choose the private command at approval. Only its exit will be reported.")
    command = f'"{PYTEST}"' if suite == "pytest" else ""
    accepted = project.enrollment
    if accepted:
        tenant = accepted.tenant
    project_id = accepted.project if accepted else secrets.token_hex(32)
    return (
        f'schema = "{SCHEMA}"\ntenant = "{tenant or secrets.token_hex(32)}"\n'
        f'id = "{project_id}"\n[gates]\nlocal = [{command}]\n'
    ).encode()


def _parse_toml(raw: bytes) -> dict[str, Any]:
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except ValueError, RecursionError:
        raise HarnessError("project_invalid") from None


def _change_suite(desc: Descriptor, suite: str) -> bytes:
    """Edit just the local array, preserving the rest of the user's TOML."""
    if (suite == "pytest") == bool(desc.argv):
        return desc.raw
    raw = desc.raw
    # Ask the TOML reader which array is gates.local. Number each array by
    # its byte position in a throwaway parse. No dependency on table layout,
    # key quoting or the presence of other arrays named local.
    tagged = re.sub(rb"=[ \t]*\[", lambda m: m[0] + str(m.end()).encode() + b",", raw)
    try:
        start = _parse_toml(tagged)["gates"]["local"][0]
    except IndexError, KeyError, TypeError:
        raise HarnessError("project_invalid") from None
    require(type(start) is int)
    if suite == "pytest":
        changed = raw[:start] + f'"{PYTEST}"'.encode() + raw[start:]
    else:
        # The validated array contains exactly one audited command. A hash
        # or closing bracket can only be in a comment or end the array.
        pieces: list[bytes] = []
        for match in re.compile(rb"#[^\r\n]*|\]|[^#\]\r\n]+|[\r\n]+").finditer(
            raw, start
        ):
            part = match[0]
            if part == b"]":
                break
            if not part.startswith(b"#") and part.strip():
                part = part.replace(part.strip(), b"")
            pieces.append(part)
        else:
            raise HarnessError("project_invalid")
        changed = raw[:start] + b"".join(pieces) + raw[match.start() :]
    expected = _parse_toml(raw)
    expected["gates"]["local"] = [PYTEST] if suite == "pytest" else []
    require(_parse_toml(changed) == expected)
    return changed


def _separate(desc: Descriptor) -> bytes:
    before = _parse_toml(desc.raw)
    raw = desc.raw
    for name in ("tenant", "id"):
        new = secrets.token_hex(32)
        # Change only a standalone top-level assignment. Parsing the result
        # catches matches in quoted examples, comments or unrelated tables.
        raw, count = re.subn(
            rb"""(?m)^([ \t]*["']?"""
            + name.encode()
            + rb"""["']?[ \t]*=[ \t]*["'])"""
            + before[name].encode()
            + rb"""(["'][ \t]*(?:#.*)?\r?$)""",
            lambda m: m[1] + new.encode() + m[2],
            raw,
        )
        require(count == 1)
        before[name] = new
    require(_parse_toml(raw) == before)
    return raw


def _proposal(
    project: Project,
    policy: _Policy,
    *,
    tenant: str | None = None,
    suite: str | None = None,
    external: Path | None = None,
    separate: bool = False,
) -> int:
    locations = paths.resolve()
    local = external is not None or project.external
    target = (
        locations.project_descriptor(project.common_id)
        if local
        else project.repo.root / MARKER
    )
    if policy.builtin_only:
        print("No private-name list found. Only built-in privacy checks are available.")
    previous = project.descriptor(policy.rules, "propose") if project.marker else None
    source = None
    supplied = None
    if external is not None:
        require(not project.marker or project.external, "project_conflict")
        source = _physical_parent(external)
        supplied = regular(source)
        if supplied is None:
            raise HarnessError("project_invalid")
        raw = supplied.raw
    elif previous:
        raw = _separate(previous) if separate else previous.raw
        if suite is not None:
            raw = _change_suite(previous, suite)
    else:
        raw = _new(project, tenant, suite)
    descriptor = describe(raw, policy.rules)
    require(tenant is None or descriptor.tenant == tenant, "project_conflict")
    if suite is not None:
        require((suite == "pytest") == bool(descriptor.argv), "project_conflict")
    established = previous or project.enrollment
    if established and not separate:
        require(
            (established.tenant, established.project)
            == (descriptor.tenant, descriptor.project),
            "project_conflict",
        )
    title = "external project.toml" if local else MARKER
    preview = raw.decode()
    if previous and previous.raw != raw:
        preview = "".join(
            difflib.unified_diff(
                previous.raw.decode().splitlines(keepends=True),
                preview.splitlines(keepends=True),
                fromfile=title,
                tofile=title,
                n=0,
            )
        )
    require(
        all(ch.isprintable() or ch in "\t\r\n" for ch in preview)
        and leak.scan_text(policy.rules, preview).ok,
        "project_private",
    )
    print("Proposed", title)
    print(preview, end="" if preview.endswith("\n") else "\n")
    if previous and previous.raw == raw:
        print("Existing project settings unchanged.")
        return 0
    question = (
        "Bind this reviewed file to this checkout?" if local else "Save for review?"
    )
    if not _yes(question):
        print("Nothing saved.")
        return 3

    def recheck() -> None:
        require(locations == paths.resolve(), "project_changed")
        _recheck(project, policy, "propose")
        if external is not None:
            require(
                source is not None
                and _physical_parent(external) == source
                and regular(source) == supplied,
                "project_changed",
            )
        describe(raw, policy.rules)

    recheck()
    if local:
        _local_folder(locations, project)
    else:
        with tree.directory(project.repo.root, owned=True) as root:
            try:
                os.mkdir(target.parent.name, 0o755, dir_fd=root)
                os.fsync(root)
            except FileExistsError:
                pass
    publish_bytes(
        target,
        previous.raw if previous else None,
        raw,
        project.marker.info if project.marker else None,
        write=True,
        recheck=recheck,
    )
    if project.enrollment and project.enrollment.enabled:
        print("Saved for review. Existing local approval unchanged.")
        return 0
    print(
        "External project settings saved. Checks are still off."
        if local
        else "Saved for review. Commit the file when agreed. Checks are still off."
    )
    return 0


def propose(
    *, tenant: str | None = None, suite: str | None = None, external: Path | None = None
) -> int:
    if tenant is not None:
        identifier(tenant)
    current = resolve_project(paths.resolve(), purpose="propose")
    return _proposal(
        current, _policy(current), tenant=tenant, suite=suite, external=external
    )


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "Use harness project --help to see available options.\n")


def run(argv: Sequence[str]) -> int:
    if argv and argv[0] == "add":
        from harness_tickets.cli import run as tickets

        return tickets(["setup", *argv[1:]])
    parser = _Parser(prog="harness project", allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser(
        "add", help="preview ticket project setup, or apply with --apply"
    )
    setup = actions.add_parser(
        "propose", allow_abbrev=False, help="preview a shared check setup"
    )
    setup.add_argument("--tenant", help="keep this approved team identifier")
    selection = setup.add_mutually_exclusive_group()
    selection.add_argument(
        "--external",
        type=Path,
        metavar="FILE",
        help="bind a reviewed descriptor privately",
    )
    selection.add_argument("--suite", choices=["pytest", "private"])
    stop = actions.add_parser(
        "off", allow_abbrev=False, help="turn off local checks and keep history"
    )
    stop.add_argument("option", nargs="?", choices=["checks"])
    options = [arg.partition("=")[0] for arg in argv if arg.startswith("--")]
    if len(options) != len(set(options)):
        parser.error("duplicate selection")
    args = parser.parse_args(argv)
    try:
        if args.action == "off":
            return off()
        return propose(tenant=args.tenant, suite=args.suite, external=args.external)
    except HarnessError as exc:
        print(project_message(exc), file=sys.stderr)
        return 3 if exc.code == "project_declined" else 1
    except Exception:
        print(project_message(HarnessError("unavailable")), file=sys.stderr)
        return 1
