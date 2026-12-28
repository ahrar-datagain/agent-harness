"""Portable evidence for proof decisions. Checkout reuse stays in verify_plan."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shlex
import stat
import subprocess
import tomllib
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from harness_core import (
    damaged_names,
    git_version,
    mapped_runner,
    parity,
    radar,
    receipts,
    verify,
    verify_inputs,
    verify_plan,
    verify_policy,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID

type Row = dict[str, Any]
type Key = tuple[str, bool]
type Batch = tuple[str, list[str], str]
type Object = tuple[str, str]  # Git mode and blob ID

UNBOUND = "proof_inputs_unbound"
CHANGED = "test_plan_changed"
NO_TESTS = "no_executed_tests"
_RUNNERS = (verify_plan.PYTEST, verify_plan.NODE)
_SETTINGS_VERSION = "verify-settings-v1:"


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()


def _parse_settings(
    body: bytes, repo_name: str
) -> tuple[verify_policy.VerifyPolicy, str]:
    doc = tomllib.loads(body.decode("utf-8"))
    table: object = doc.get("verify", {})
    lines: object = doc.get("parity", {})
    if not isinstance(table, dict) or not isinstance(lines, dict):
        raise ValueError("invalid verification settings")
    parity_settings = parity.validate_parity(cast(Row, lines))
    return verify_policy.validate_verify(cast(Row, table)), parity.line_override(
        parity_settings, repo_name
    )


def settings_digest(policy: verify_policy.VerifyPolicy) -> str:
    policy = policy.original or policy
    # Idle limits cannot change which tests and command a finished run required.
    return _SETTINGS_VERSION + _digest(
        (
            _SETTINGS_VERSION,
            policy.mappings,
            policy.commands,
            getattr(policy, "isolate_tests", False),
        )
    )


def _committed_settings(
    repo: Path, path: str, revision: str, ref: str
) -> tuple[bytes, bytes] | None:
    """Read the pinned blob and check that its line still names the same commit."""
    name = revision.encode("ascii") + b":" + os.fsencode(path)
    response = parity.read(
        repo,
        "cat-file",
        "--batch-command=%(objectname) %(objectmode) %(objecttype) %(objectsize)",
        "-Z",
        data=b"contents " + name + b"\0info " + os.fsencode(ref) + b"^{commit}\0",
    )
    entry, sep, guard = response[:-1].rpartition(b"\0")
    tip, mode, kind, size = guard.split(b" ")
    if not (
        sep
        and response.endswith(b"\0")
        and tip == revision.encode("ascii")
        and not mode
        and kind == b"commit"
        and size.isdigit()
    ):
        raise ValueError("missing or changing settings commit")
    if entry == name + b" missing":
        # cat-file cannot distinguish an absent entry from an unreadable
        # object. Ask Git to walk this one path only on a miss.
        if parity.read(repo, "ls-tree", "-z", revision, "--", ":(literal)" + path):
            raise ValueError("unavailable settings object")
        return None
    header, sep, body = entry.partition(b"\0")
    oid, mode, kind, size = header.split(b" ")
    if not (
        sep
        and len(oid) == len(tip)
        and OID.fullmatch(oid.decode("ascii"))
        and kind == b"blob"
        and size.isdigit()
        and int(size) == len(body)
    ):
        raise ValueError("invalid settings blob")
    return mode, body


@dataclass(frozen=True)
class ApprovedSettings:
    """One observation of an owner's commit. No policy means unversioned or unavailable."""

    owner: Path | None = None
    revision: str = ""
    policy: verify_policy.VerifyPolicy | None = None
    issue: str = ""
    line: str = ""


def _approval_line(repo: Path) -> tuple[dict[str, str], str, str] | None:
    """Only a fallback or remote default can name the policy's starting point.

    A name that would, and that Git cannot read, approves nothing. What comes after it was never asked about. The same
    where the branch that is checked out is damaged, because nobody knows what it follows."""
    warned: list[str] = []
    raw = parity.read(
        repo,
        "for-each-ref",
        "--format=%(HEAD)%00%(objectname)%00%(refname)%00%(upstream)%00%(symref)",
        "refs/heads",
        "refs/remotes",
        warned=warned,
    )
    refs: dict[str, str] = {}
    defaults: dict[str, str] = {}
    upstream = head = ""
    for row in raw.splitlines():
        current, sha, ref, tracking, sym = os.fsdecode(row).split("\0")
        if not OID.fullmatch(sha):
            raise ValueError("invalid settings revision")
        if sym:
            remote = ref.removesuffix("/HEAD")
            if (
                ref.endswith("/HEAD")
                and remote.startswith(parity.REMOTE)
                and sym.startswith(remote + "/")
            ):
                defaults[remote] = sym
        else:
            refs[ref] = sha
            if current == "*":
                upstream, head = tracking, sha
    broken = damaged_names.ways(repo, warned, refs, decides=True)
    if damaged_names.REST in broken:
        # Any name can be missing, also the one that would count.
        raise parity.Damaged(broken[damaged_names.REST])

    def default(remote: str) -> str:
        """What the server calls its line. Git says nothing of that where the line itself is damaged."""
        alias = remote + "/HEAD"
        if alias in broken:
            return alias
        if broken and remote not in defaults:
            with contextlib.suppress(OSError):
                said = os.fsdecode((parity.store(repo) / alias).read_bytes())
                leads = said.removeprefix("ref:").strip()
                return leads if leads in broken else ""
        return defaults.get(remote, "")

    line, _ = parity.resolve_line(refs, {}, parity.stands_on(repo), "", broken)
    origin = default(parity.REMOTE + "origin")
    line = line or origin
    if upstream in (*refs, *broken):
        if upstream in (*parity.FALLBACK_LINES, origin):
            line = upstream
        elif origin == parity.REMOTE + "origin/HEAD":
            # Nobody knows whether that is the one this branch follows.
            line = origin
    if not line and (defaults or broken):
        remotes = os.fsdecode(parity.read(repo, "remote")).splitlines()
        if len(remotes) == 1:
            line = default(parity.REMOTE + remotes[0])
    if line:
        # One that Git cannot read is not in there. Then nobody knows which settings are approved.
        return refs, line, refs[line]
    if any(ref.startswith(parity.REMOTE) for ref in (*refs, *broken)):
        return None
    for local in ("refs/heads/main", "refs/heads/master"):
        if local in (*refs, *broken):
            return refs, local, refs[local]
    if not head:
        # A new repository has neither a line nor a commit. A detached
        # HEAD still has a commit, and a failed Git read is not an empty set.
        if (
            not raw
            and not broken
            and not parity.read(repo, "show-ref", "--head", "HEAD", missing=True)
        ):
            return refs, "HEAD", ""
        head = os.fsdecode(
            parity.read(repo, "rev-parse", "--verify", "HEAD^{commit}")
        ).strip()
        if not OID.fullmatch(head):
            raise ValueError("invalid settings revision")
    return refs, "HEAD", head


def _owner_settings(root: Path) -> ApprovedSettings:
    repo = next((p for p in (root, *root.parents) if os.path.lexists(p / ".git")), None)
    if repo is None:
        return ApprovedSettings(owner=root)
    try:
        resolved = _approval_line(repo)
        if resolved is None:
            return ApprovedSettings(root, issue="no_line")
        refs, line, revision = resolved
        if not revision:
            return ApprovedSettings(root, issue="unborn")
        path = (root / ".harness.toml").relative_to(repo).as_posix()
        # One redirect, only from the committed policy on that trusted line.
        original = None
        for first in (True, False):
            entry = _committed_settings(repo, path, revision, line)
            if entry is None:
                if original is not None:
                    return original
                return ApprovedSettings(
                    root, revision, line=line.removeprefix(parity.REMOTE)
                )
            mode, body = entry
            try:
                if mode not in (b"100644", b"100755"):
                    raise ValueError("invalid settings file")
                policy, override = _parse_settings(body, repo.name)
            except HarnessError, ValueError, RecursionError, OverflowError:
                return ApprovedSettings(root, revision, issue="invalid")
            current = ApprovedSettings(
                root,
                revision,
                policy,
                line=line.removeprefix(parity.REMOTE).removeprefix("refs/heads/"),
            )
            if first and override:
                target = parity.REMOTE + override.removeprefix(parity.REMOTE)
                if target != line:
                    original = current
                    line, revision = target, refs[target]
                    continue
            return current
    except HarnessError, KeyError, OSError, subprocess.TimeoutExpired, ValueError:
        return ApprovedSettings(root, issue="unknown")
    raise AssertionError("unreachable")


def approved_settings(ws: Path, repos: Sequence[Path]) -> dict[Path, ApprovedSettings]:
    """First committed policy in rank order, once per owning folder, never a mirror."""
    if not repos:
        return {}
    if workspace_policy.doubt(ws):
        return dict.fromkeys(repos, ApprovedSettings(issue="unknown"))
    location = workspace_policy.location(ws)
    roots = location.owners
    seen: dict[Path, ApprovedSettings] = {}
    result: dict[Path, ApprovedSettings] = {}
    for repo in repos:
        result[repo] = ApprovedSettings()
        for root in (*roots, radar.canonical_workspace(repo)):
            if root not in seen:
                seen[root] = _owner_settings(root)
            chosen = seen[root]
            # A real plain container's live file overrides its member. With
            # no such file, continue looking for a committed policy.
            if chosen.issue or (
                chosen.owner == root
                and not chosen.revision
                and location.path == root / ".harness.toml"
            ):
                result[repo] = chosen
                break
            if chosen.revision:
                # A line without a settings file still requires the default command.
                # A lower-ranked owner can still supply committed settings.
                result[repo] = chosen
            if chosen.policy:
                try:
                    scoped = verify_policy.for_workspace(chosen.policy, ws, root)
                except HarnessError:
                    result[repo] = replace(chosen, policy=None, issue="invalid")
                else:
                    result[repo] = replace(chosen, policy=scoped)
                break
    return result


def _names(python: list[str], node: list[str]) -> set[str]:
    names = verify_plan.loader_names(python, node)
    if python:
        names.update((".python-version", "uv.lock"))
    if node:
        names.update(
            (".node-version", "package-lock.json", "pnpm-lock.yaml", "yarn.lock")
        )
    return names.union(python, node)


def _live_file(path: Path) -> os.stat_result | None:
    # hash-object follows links, including links in place of a directory.
    if path.resolve() != path:
        raise ValueError("linked proof input")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("non-file proof input")
    return info


def _index_modes(repo: Path, names: set[str]) -> dict[str, str] | None:
    value = parity.read(
        repo, "config", "--bool", "--default=true", "--get", "core.fileMode"
    ).strip()
    if value == b"true":
        return None
    if value != b"false":
        raise ValueError("invalid Git file mode setting")
    modes: dict[str, str] = {}
    for entry in parity.read(repo, "ls-files", "--stage", "-z").split(b"\0"):
        if entry:
            header, _, raw = entry.partition(b"\t")
            name = os.fsdecode(raw)
            if name in names:
                mode, _, stage = header.split()
                modes[name] = mode.decode("ascii") if stage == b"0" else "conflict"
    return modes


def _stdin_path(name: str) -> bytes:
    # Git's --stdin-paths accepts C-quoted names, but has no NUL mode.
    raw = os.fsencode(name).replace(b"\\", b"\\\\").replace(b'"', b'\\"')
    return b'"' + raw.replace(b"\n", b"\\n").replace(b"\r", b"\\r") + b'"\n'


def _live_blobs(repo: Path, names: set[str]) -> dict[str, Object | None]:
    """Apply Git's clean filters to the whole selection without writing objects."""
    files: dict[str, Object | None] = {}
    present: dict[str, os.stat_result] = {}
    for name in sorted(names):
        files[name] = _UNREADABLE
        try:
            info = _live_file(repo / name)
        except OSError, ValueError:
            continue
        if info is None:
            files[name] = None
        else:
            present[name] = info
    if not present:
        return files
    try:
        modes = _index_modes(repo, names)
        output = (
            parity.read(
                repo,
                "hash-object",
                "--stdin-paths",
                data=b"".join(map(_stdin_path, present)),
            )
            .decode("ascii")
            .splitlines()
        )
        if len(output) != len(present) or not all(map(OID.fullmatch, output)):
            raise ValueError("incomplete Git hash batch")
    except HarnessError, ValueError:
        files.update(dict.fromkeys(present, _BATCH_FAILED))
        return files
    for (name, initial), oid in zip(present.items(), output, strict=True):
        try:
            final = _live_file(repo / name)
        except OSError, ValueError:
            continue
        if (
            final is None
            or not os.path.samestat(initial, final)
            or initial.st_ctime_ns != final.st_ctime_ns
            or initial.st_mtime_ns != final.st_mtime_ns
            or initial.st_size != final.st_size
            or initial.st_mode != final.st_mode
        ):
            continue
        mode = "100755" if initial.st_mode & stat.S_IXUSR else "100644"
        if modes is not None:
            mode = modes.get(name, "100644")
        files[name] = (mode, oid)
    return files


def _plan_key(
    owner: str, targets: list[str], choices: dict[str, set[str]], batches: list[Batch]
) -> str:
    prefix = "" if owner == "." else owner + "/"
    mapping = [(name, sorted(choices[prefix + name])) for name in targets]
    return _digest([owner, mapping, batches])


type Observation = dict[Path, dict[str, Object | None]]
_UNREADABLE: Object = ("unreadable", "")
_BATCH_FAILED: Object = ("batch_failed", "")
LOCAL = "proof_surroundings_local"
GIT_UNAVAILABLE = "proof_git_unavailable"
NO_LINE = "proof_landing_line_missing"
LINE_REMEDY = (
    "Git has no trusted landing line for the verification settings. "
    "In the owning repository, run `git remote set-head origin --auto` to record the remote default."
)
POLICY_DIRTY = "proof_policy_dirty"
LEGACY = "proof_identity_missing"


def unread_tree() -> str:
    way = git_version.or_else("Check repository access.")
    return "Cannot read the source tree. " + way


def _plan(row: Row) -> Row:
    raw = row.get("proof_plan")
    return cast(Row, raw) if isinstance(raw, dict) else {}


def settings_unproved(row: Row, *, gap_only: bool = False) -> bool:
    return bool(_plan(row).get("settings_gap" if gap_only else "settings_issue"))


def _paths(reason: str, receipt: Row, targets: Sequence[str]) -> tuple[list[str], int]:
    if reason == POLICY_DIRTY:
        return [".harness.toml"], 1
    plan = _plan(receipt)
    if reason == LOCAL and plan.get("scope") == "plain" and plan.get("settings_issue"):
        # Its files have no Git, so none of them is what the settings of a repository beside them are about.
        return [".harness.toml"], 1
    if reason == LOCAL or (reason in (UNBOUND, GIT_UNAVAILABLE) and "reason" in plan):
        sample = plan.get("paths")
        if isinstance(sample, list):
            names = [
                name for name in cast(list[object], sample) if isinstance(name, str)
            ]
            if names or reason == LOCAL:
                total = plan.get("path_count")
                if type(total) is int and total >= len(names):
                    return names, total
                return names, len(names)
    names = list(targets or receipt.get("targets") or ())
    return names, len(names)


class _PolicyDifference(str):
    """Keep local advice beside a stable refusal code without changing a receipt."""

    gap: str

    def __new__(cls, gap: str) -> _PolicyDifference:
        reason = super().__new__(cls, POLICY_DIRTY)
        reason.gap = gap
        return reason


def requirement_advice(reason: str, receipt: Row) -> str:
    """Return file names only for a local diagnostic, never a stored decision."""
    if isinstance(reason, _PolicyDifference):
        return reason.gap
    return str(_plan(receipt).get("settings_gap") or "")


def explain(
    reason: str,
    receipt: Row | None = None,
    *,
    targets: Sequence[str] = (),
    command: str = "harness work verify --no-cache",
) -> str:
    """One local explanation for verification, landing and certification."""
    if not reason:
        return ""
    row = receipt or {}
    plan = _plan(row)
    paths, count = _paths(reason, row, targets)
    names = ", ".join(repr(p) for p in paths)
    if paths and count > len(paths):
        names += f" and {count - len(paths)} more"
    detail = str(plan.get("detail", "")) if "reason" in plan else ""
    rerun = f"In the source checkout, run {command}" if targets else f"Run {command}"
    if targets:
        if command.startswith("harness work verify"):
            rerun += " " + shlex.join(f"--files={p}" for p in targets)
        else:
            rerun += " -- " + shlex.join(targets)
    rerun += "."
    gap = requirement_advice(reason, row)
    need = f" {gap}" if gap else ""
    if reason == NO_LINE or (
        reason == LOCAL and plan.get("settings_issue") == "no_line"
    ):
        return f"{LINE_REMEDY} {rerun}"
    if reason == LOCAL:
        settings = plan.get("settings_issue")
        if settings == "different":
            return (
                "The verification settings used for this run differed from the owning workspace's "
                f"committed .harness.toml when the run finished.{need} "
                f"Run with the committed settings. If you have local edits, commit or revert them first. {rerun}"
            )
        if settings == "modified":
            return (
                "Git reported an edit to .harness.toml in the owning workspace during this run. "
                f"This run cannot prove the exact tree. Affected paths include {names}. "
                f"Commit or revert any remaining settings changes. {rerun}"
            )
        if settings == "invalid":
            return (
                "The committed .harness.toml could not be validated for this run. "
                f"Check the owning workspace's committed settings file and its format. {rerun}"
            )
        if settings == "unknown":
            return (
                "Git could not confirm the owning workspace's committed settings for this run. "
                f"This run cannot prove the exact tree. Affected paths include {names}. "
                f"Check repository access, the landing line and the nearest .git in or above the settings folder. {rerun}"
            )
        return (
            "The tests ran with uncommitted files or incomplete information about them. "
            "There is no run on the exact tree in this proof."
            + (
                f" Affected paths include {names}."
                if names
                else f" The run recorded {count} other path{'s' if count != 1 else ''}."
                if count
                else ""
            )
        )
    if reason == LEGACY:
        return (
            f"This proof was recorded before portable test identities existed. {rerun}"
        )
    if reason == GIT_UNAVAILABLE:
        return f"{detail or unread_tree()} Affected paths include {names}. {rerun}"
    if reason == POLICY_DIRTY:
        return (
            f"The required plan and verification settings differ.{need} "
            f"Run with the committed settings. If you have local edits to .harness.toml, commit or revert them first. {rerun}"
        )
    if reason == UNBOUND:
        if plan.get("scope") == "plain":
            told = f"No Git tree covers {names}. Verify these paths in a Git checkout."
            if plan.get("settings_issue"):
                # The repositories checked with them have settings of their own to answer for.
                told += " " + explain(LOCAL, row, targets=targets, command=command)
            return told
        if plan.get("scope") == "unbound":
            if plan.get("batch_failed"):
                return (
                    f"Git could not hash the input batch containing {names}. "
                    "The failing file is unknown. Check file access and clean filters. "
                    + rerun
                )
            return (
                f"The run could not match {names} to the tree.{need} "
                f"Check that they are readable regular files and commit or revert changes. {rerun}"
            )
        return f"{detail or 'The proof identity is missing or incomplete.'} Check {names}. {rerun}"
    if reason == "failed_later":
        failed = row.get("failed_later") or row.get("receipt_id")
        return f"The newest check of one of these files failed on this tree ({failed}). Fix the failure. {rerun}"
    if reason == CHANGED:
        if gap:
            return f"The verification settings differ.{need} Run with the committed settings. {rerun}"
        return (
            f"The verification settings, required tests or runner changed for {names}. "
            f"Check the mappings and command in the owning workspace's .harness.toml. {rerun}"
        )
    if reason == "proof_stale":
        return f"The proof expired or its timestamp is in the future. Check the clock. {rerun}"
    if reason == NO_TESTS:
        return f"This run lacks executed tests for {names}. Check the test mappings. {rerun}"
    if reason == "proof_other_targets":
        return f"The proof covers different paths. {rerun}"
    if reason == "proof_missing":
        return f"No tested receipt covers this tree and these paths. {rerun}"
    return f"The proof cannot count ({reason}). {rerun}"


def describe(
    reason: str,
    receipt: Row | None = None,
    *,
    targets: Sequence[str] = (),
    command: str = "harness work verify --no-cache",
) -> Row:
    """Local only. Never include these paths in a ticket or a sync payload."""
    grade = None
    if receipt and receipt.get("run_tests"):
        grade = {"": "exact_tree", LOCAL: "surroundings", LEGACY: "legacy"}.get(reason)
    paths, count = _paths(reason, receipt or {}, targets)
    return {
        "code": reason,
        "paths": paths,
        "path_count": count,
        "message": explain(reason, receipt, targets=targets, command=command),
        "grade": grade,
    }


def recorded(row: Row, targets: Sequence[str]) -> Row | None:
    """Report the original run's grade without doing another proof lookup."""
    if not row.get("ok") or not row.get("run_tests"):
        return None
    reason = _precheck(row, True)
    if reason is None:
        reason = "" if row["proof_plan"]["scope"] == "tree" else LOCAL
    return describe(
        reason, row, targets=targets, command="harness verify-changed --no-cache"
    )


def observe(
    grouped: dict[Path, list[str]],
    plans: dict[Path, list[verify_plan.Plan]],
    fingerprint: receipts.TreeFingerprint,
    ws: Path,
) -> Observation:
    """Observe the explicit inputs independently of the wider status scan."""
    observations: Observation = {}
    for repo, targets in grouped.items():
        batch = plans.get(repo, [])
        by_kind = {p.name: p.tests for p in batch}
        names = _names(
            by_kind.get(verify_plan.PYTEST, []), by_kind.get(verify_plan.NODE, [])
        )
        names.update(targets)
        if batch:
            # Bind runner sources if this repository supplies the runner itself.
            for path in (
                Path(verify_plan.__file__),
                Path(mapped_runner.__file__),
                mapped_runner.NODE_REPORTER if verify_plan.NODE in by_kind else None,
                Path(mapped_runner.__file__).parent
                / "_verify_plugins/harness_mapped_pytest.py"
                if verify_plan.PYTEST in by_kind
                else None,
            ):
                if path and path.is_relative_to(repo):
                    names.add(path.relative_to(repo).as_posix())
        tree = fingerprint.repo_trees.get(receipts.canonical_repo_key(repo, ws), "")
        observations[repo] = _live_blobs(repo, names) if tree else {}
    return observations


def _local_key(
    ws: Path,
    grouped: dict[Path, list[str]],
    approvals: dict[Path, ApprovedSettings],
    inputs: Observation,
) -> str:
    """Bind local steps to explicit files and the requirements checked at recording."""
    members: Row = {}
    for repo, approval in approvals.items():
        files = inputs[repo]
        if approval.issue not in ("", "unborn") or any(
            value in (_UNREADABLE, _BATCH_FAILED) for value in files.values()
        ):
            return ""
        owner = repo.relative_to(ws).as_posix()
        # A committed line without a settings file still requires the default runner.
        requirements = (
            _effective_digest(approval.policy, owner, grouped[repo])
            if approval.policy
            else bool(approval.revision)
        )
        members[owner] = (files, requirements)
    return _digest(members)


def local_steps_match(
    ws: Path,
    row: Row,
    expected: list[verify_plan.Plan],
    fingerprint: receipts.TreeFingerprint,
) -> bool:
    plan = _plan(row)
    key = plan.get("local_key")
    if not key or plan.get("settings_gap") or plan.get("reason") != "mismatch":
        return False
    grouped = verify.group_by_repo(ws, row["targets"], include_missing=True)
    plans: dict[Path, list[verify_plan.Plan]] = defaultdict(list)
    for step in expected:
        plans[step.repo].append(step)
    inputs = observe(grouped, plans, fingerprint, ws)
    return key == _local_key(ws, grouped, approved_settings(ws, list(grouped)), inputs)


def _effective_digest(
    policy: verify_policy.VerifyPolicy, owner: str, targets: list[str]
) -> str:
    """Compare only declarations for this member and these paths."""
    prefix = "" if owner == "." else owner + "/"
    mapping = {
        source: sorted(set(policy.mappings.get(prefix + source, ())))
        for source in targets
    }
    return _digest([mapping, policy.commands.get(owner, {})])


def _requirement_gap(
    ws: Path,
    member: Row,
    files: dict[str, Object],
    approved: ApprovedSettings,
    choices: dict[str, set[str]],
    batches: list[Batch],
) -> str:
    """Extra checks are welcome. Each required file must cover its own source."""
    policy = approved.policy
    if not policy:
        if approved.revision and not approved.issue:
            for kind, _, key in batches:
                if not verify_plan.default_runner(kind, key):
                    return f"{approved.line} has no settings file and requires the default {kind} command."
        return ""
    owner = member["owner"]
    deleted = set(member["targets"]) - files.keys()
    targets = [
        name
        for name in member["targets"]
        if member.get("check_deletions") or name not in deleted
    ]
    required: dict[str, set[str]] = {}
    prefix = "" if owner == "." else owner + "/"
    for source in targets:
        for path in policy.mappings.get(prefix + source, ()):
            if source not in deleted and path.removeprefix(prefix) not in files:
                return (
                    f"{approved.line} asks for {path!r}, which is missing. "
                    "For a rename, first land the new test and its mapping while keeping the old test. "
                    "Then land the source change and remove the old test."
                )
    try:
        selected = verify.select_tests(
            ws,
            ws / owner,
            targets,
            policy,
            by_source=required,
            inventory=files.keys(),
            deleted=deleted,
        )
    except HarnessError as exc:
        if exc.code != "workspace_policy_invalid":
            raise
        return f"{approved.line} requires a valid same-repository test mapping."
    for source, tests in required.items():
        missing = tests - choices.get(source, set())
        if missing:
            return f"{approved.line} asks for {min(missing)!r} for {source!r}."
    actual = {kind: declaration for kind, _, declaration in batches}
    for kind, tests in zip(_RUNNERS, (selected.python, selected.node), strict=True):
        if tests and actual.get(kind) != verify_plan.portable_runner(
            owner, kind, policy
        ):
            return f"{approved.line} requires a different {kind} command for {owner!r}."
    return ""


def _sample(paths: set[str]) -> Row:
    return {"path_count": len(paths), "paths": sorted(paths)[:3]}


def record(
    ws: Path,
    fingerprint: receipts.TreeFingerprint,
    grouped: dict[Path, list[str]],
    plans: dict[Path, list[verify_plan.Plan]],
    policy: verify_policy.VerifyPolicy,
    before: Observation,
    after: Observation,
    movement: set[str],
    reuse_error: str,
    final: dict[Path, list[verify_plan.Plan]],
    *,
    check_deletions: bool,
) -> Row:
    """Keep local diagnostics separate from the inputs compared at close."""
    outside: set[str] = set()
    unbound: set[str] = set()
    without_tree: set[str] = set()
    batch_failed = False
    scope = "tree"
    detail = ""
    members: list[Row] = []
    approvals = approved_settings(ws, list(grouped))
    settings = gap = ""
    for repo, targets in sorted(grouped.items()):
        batch = plans.get(repo, [])
        owner = repo.relative_to(ws).as_posix()
        key = receipts.canonical_repo_key(repo, ws)
        tree = fingerprint.repo_trees.get(key)
        if verify_inputs.without_git(repo) and all(
            p.inputs.scope == "plain" for p in batch
        ):
            # There is nothing to compare these with. The repositories inside still have a tree.
            without_tree.update((Path(owner) / name).as_posix() for name in targets)
            continue
        if tree is None:
            return {"version": 1, "scope": "plain", "reason": "plain"}
        files = before[repo]
        deleted = {name for name in targets if files[name] is None}
        selected_targets = [
            name for name in targets if check_deletions or name not in deleted
        ]
        if batch:
            start, end = batch[0].inputs, final[repo][0].inputs
            outside.update(
                (Path(owner) / n).as_posix()
                for n in (start.files.keys() | end.files.keys()).difference(targets)
            )
            for state in (start, end):
                if state.issue:
                    detail = state.issue
                    if state.path:
                        outside.add((Path(owner) / state.path).as_posix())
        choices: dict[str, set[str]] = {}
        verify.select_tests(
            ws,
            repo,
            selected_targets,
            policy,
            by_source=choices,
            inventory={name for p in batch for name in p.tests},
            deleted=deleted,
        )
        batches = [(p.name, p.tests, p.declaration) for p in batch]
        member: Row = dict(
            repo=key,
            owner=owner,
            tree=tree,
            targets=targets,
            check_deletions=check_deletions,
            plan=_plan_key(owner, selected_targets, choices, batches),
            inputs=sorted(files),
            content=_digest(files),
            settings=_effective_digest(policy, owner, targets),
        )
        # Keep the association needed to prove that a branch ran additional
        # tests for these sources. The plan key binds both lists.
        member["selected"] = {name: sorted(tests) for name, tests in choices.items()}
        member["runners"] = {kind: declaration for kind, _, declaration in batches}
        approval = approvals[repo]
        needed = _candidates(member, approval.policy) if approval.policy else set(files)
        try:
            objects = _inventory(repo, {tree: needed})[tree]
        except HarnessError, KeyError, ValueError:
            return {
                "version": 1,
                "scope": "unknown",
                "reason": GIT_UNAVAILABLE,
                "detail": unread_tree(),
                **_sample({(Path(owner) / name).as_posix() for name in targets}),
            }
        for path, observed in files.items():
            if _BATCH_FAILED in (observed, after[repo][path]):
                batch_failed = True
            if (
                observed in (_UNREADABLE, _BATCH_FAILED)
                or observed != after[repo][path]
                or observed != objects.get(path)
            ):
                unbound.add((Path(owner) / path).as_posix())
        members.append(member)
        if settings in ("", "unborn"):
            gap = _requirement_gap(ws, member, objects, approval, choices, batches)
            settings = approval.issue or ("different" if gap else settings)
    if unbound:
        return {
            "version": 1,
            "scope": "unbound",
            "reason": "mismatch",
            "local_key": _local_key(ws, grouped, approvals, before)
            if not gap and not reuse_error and before == after
            else "",
            "settings_issue": settings,
            "settings_gap": gap,
            "batch_failed": batch_failed,
            **_sample(unbound),
        }
    if without_tree:
        # The paths also show that every repository of the run was compared before this was written.
        return {
            "version": 1,
            "scope": "plain",
            "reason": "plain",
            "settings_issue": settings,
            "settings_gap": gap,
            **_sample(without_tree),
        }
    digest = settings_digest(policy)
    if settings:
        outside.add(".harness.toml")
    if detail:
        scope = "unknown"
    elif reuse_error:
        scope = "moved"
        detail = (
            "uncommitted files changed during the run"
            if movement
            else "repository head changed during the run"
        )
    elif outside:
        scope = "local"
        detail = (
            "settings comparison did not establish a match"
            if settings
            else "uncommitted files present during the run"
        )
    sample = _sample(outside | movement)
    if settings and ".harness.toml" not in sample["paths"]:
        sample["paths"][-1] = ".harness.toml"
    return {
        "version": 1,
        "scope": scope,
        "settings_digest": digest,
        "settings_issue": settings,
        "settings_gap": gap,
        "members": members,
        "detail": detail,
        "surroundings": _digest(
            [
                (p.inputs.scope, p.inputs.digest)
                for batch in plans.values()
                for p in batch
            ]
        ),
        **sample,
    }


def _array(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError("invalid proof array")
    return cast(list[Any], value)


def _precheck(row: Row, need: bool) -> str | None:
    """Only historical rows with no current execution or scope may close as legacy."""
    raw: object = row.get("steps")
    if (
        not row.get("ok")
        or not isinstance(raw, list)
        or not all(isinstance(s, dict) for s in cast(list[object], raw))
    ):
        return NO_TESTS
    steps = cast(list[Row], raw)
    plan = row.get("proof_plan")
    if plan is None:
        if any(
            "execution" in s
            or "reuse_error" in s
            or "input_note" in s
            or str(s.get("plan_hash", "")).startswith("mapped-")
            for s in steps
        ):
            return UNBOUND
        if need and not (
            row.get("run_tests")
            and any(
                s.get("ok") is True and "test" in str(s.get("name", "")).lower()
                for s in steps
            )
        ):
            return NO_TESTS
        return LEGACY
    if isinstance(plan, dict) and cast(Row, plan).get("reason") == GIT_UNAVAILABLE:
        return GIT_UNAVAILABLE
    if not isinstance(plan, dict) or "reason" in plan:
        return UNBOUND
    version = cast(Row, plan).get("version")
    if type(version) is not int or version != 1:
        return UNBOUND
    if not row.get("run_tests"):
        if need:
            return NO_TESTS
        return "" if cast(Row, plan).get("scope") == "untested" else UNBOUND
    if cast(Row, plan).get("scope") not in ("tree", "local", "moved", "unknown"):
        return UNBOUND
    # Without them nothing was compared, whatever the rest of the plan says.
    return None if cast(Row, plan).get("members") else UNBOUND


def _members(row: Row, keys: dict[str, str]) -> list[Row]:
    members: list[Row] = _array(row["proof_plan"]["members"])
    if not members:
        raise ValueError
    seen: dict[str, str] = {}
    names: list[str] = []
    for member in members:
        owner, key, tree = member["owner"], member["repo"], member["tree"]
        if key in seen or keys[owner] != key or not OID.fullmatch(tree):
            raise ValueError
        seen[key] = tree
        paths: list[str] = _array(member["targets"])
        bound: list[str] = _array(member["inputs"])
        if not bound or bound != sorted(set(bound)):
            raise ValueError
        if not paths or paths != sorted(set(paths)):
            raise ValueError
        for path in [*paths, *bound]:
            p = Path(path)
            if (
                p.is_absolute()
                or not p.parts
                or p.as_posix() != path
                or ".." in p.parts
                or "\0" in path
            ):
                raise ValueError
        names.extend((Path(owner) / path).as_posix() for path in paths)
    if (
        receipts.tree_subject(seen) != (row["repo"], row["tree_sha"])
        or sorted(names) != sorted(row["targets"])
        or receipts.targets_hash_for(names) != row["targets_hash"]
    ):
        raise ValueError
    return members


def _candidates(member: Row, policy: verify_policy.VerifyPolicy) -> set[str]:
    prefix = "" if member["owner"] == "." else member["owner"] + "/"
    tests: set[str] = set()
    for source in member["targets"]:
        tests.update(verify.test_candidates(source))
        tests.update(
            path.removeprefix(prefix)
            for path in policy.mappings.get(prefix + source, ())
        )
    return (
        set(member["targets"])
        | set(member["inputs"])
        | _names(
            [p for p in tests if p.endswith(".py")],
            [p for p in tests if not p.endswith(".py")],
        )
    )


def _inventory(
    repo: Path, requests: dict[str, set[str]]
) -> dict[str, dict[str, Object]]:
    """One NUL-framed request per object store, including all requested trees."""
    pairs = [
        (tree, name)
        for tree, paths in requests.items()
        for name in ("", *sorted(paths))
    ]
    keys = [
        tree.encode() + (b":" + os.fsencode(name) if name else b"")
        for tree, name in pairs
    ]
    response = parity.read(
        repo,
        "cat-file",
        "--batch-check=%(objectname) %(objectmode) %(objecttype)",
        "-Z",
        data=b"\0".join(keys) + b"\0",
    )
    lines = response.split(b"\0")
    if lines.pop() or len(lines) != len(keys):
        raise ValueError
    result: dict[str, dict[str, Object]] = {}
    for (tree, name), key, line in zip(pairs, keys, lines, strict=True):
        if line == key + b" missing":
            continue
        oid, mode, kind = line.decode("ascii").split(" ")
        if not name:
            if oid == tree and kind == "tree":
                result[tree] = {}
        elif (
            tree in result
            and kind == "blob"
            and mode in ("100644", "100755")
            and OID.fullmatch(oid)
        ):
            result[tree][name] = (mode, oid)
    return result


def _with_extras(
    member: Row,
    choices: dict[str, set[str]],
    batches: list[Batch],
) -> tuple[dict[str, set[str]], list[Batch]]:
    """Replay the recorded assignment only if it includes every live obligation."""
    stored: dict[str, list[str]] = member.get("selected", {})
    runners: dict[str, str] = member.get("runners", {})
    if (
        stored.keys() != choices.keys()
        or any(not needed.issubset(stored[name]) for name, needed in choices.items())
        or any(runners.get(kind) != declaration for kind, _, declaration in batches)
    ):
        return choices, batches
    owner = member["owner"]
    prefix = "" if owner == "." else owner + "/"
    names = sorted(
        {test.removeprefix(prefix) for group in stored.values() for test in group}
    )
    actual: list[Batch] = []
    for kind in _RUNNERS:
        tests = [
            name
            for name in names
            if name.endswith(".py") == (kind == verify_plan.PYTEST)
        ]
        if tests:
            actual.append((kind, tests, runners[kind]))
    return {name: set(tests) for name, tests in stored.items()}, actual


def _check(
    ws: Path,
    row: Row,
    members: list[Row],
    inventory: dict[tuple[str, str], dict[str, Object]],
    policy: verify_policy.VerifyPolicy,
    approved: dict[Path, ApprovedSettings],
) -> str:
    expected: list[Batch] = []
    for member in members:
        owner, tree = member["owner"], member["tree"]
        files = inventory[owner, tree]
        # A deletion is an observed absence in the tree. It remains in the
        # input digest, but must not be reintroduced into test selection.
        deleted = set(member["targets"]) - files.keys()
        targets = [
            name
            for name in member["targets"]
            if member.get("check_deletions") or name not in deleted
        ]
        choices: dict[str, set[str]] = {}
        try:
            selected = verify.select_tests(
                ws,
                ws / owner,
                targets,
                policy,
                by_source=choices,
                inventory=files.keys(),
                deleted=deleted,
            )
        except HarnessError as exc:
            if exc.code == "workspace_policy_invalid":
                return CHANGED
            raise
        batches = [
            (kind, tests, verify_plan.portable_runner(owner, kind, policy))
            for kind, tests in zip(
                _RUNNERS, (selected.python, selected.node), strict=True
            )
            if tests
        ]
        authority = approved[ws / owner]
        if (
            authority.policy
            and _plan_key(owner, targets, choices, batches) != member["plan"]
        ):
            choices, batches = _with_extras(member, choices, batches)
        if _plan_key(owner, targets, choices, batches) != member["plan"]:
            return CHANGED
        if authority.issue == "no_line":
            return NO_LINE
        if authority.issue and row["proof_plan"]["scope"] == "tree":
            return GIT_UNAVAILABLE
        gap = _requirement_gap(ws, member, files, authority, choices, batches)
        if gap:
            return _PolicyDifference(gap)
        if authority.policy is None and not authority.issue:
            # Older receipts predate path-scoped digests. Accept an unchanged
            # canonical digest but do not infer equality from a missing one.
            if "settings" in member:
                if member["settings"] != _effective_digest(
                    policy, owner, member["targets"]
                ):
                    return CHANGED
            elif row["proof_plan"].get("settings_digest") != settings_digest(policy):
                return CHANGED
        selected_by_kind = {kind: tests for kind, tests, _ in batches}
        names = _names(
            selected_by_kind.get(verify_plan.PYTEST, list[str]()),
            selected_by_kind.get(verify_plan.NODE, list[str]()),
        )
        if not names.union(member["targets"]).issubset(member["inputs"]):
            return UNBOUND
        if _digest({p: files.get(p) for p in member["inputs"]}) != member["content"]:
            return UNBOUND
        expected.extend(batches)
    steps = [s for s in row["steps"] if s.get("name") in _RUNNERS]
    if not expected or len(expected) != len(steps):
        return NO_TESTS
    for (kind, tests, _), step in zip(expected, steps, strict=True):
        execution = step["execution"]
        final = execution["attempts"][-1]
        if (
            step["name"] != kind
            or step.get("ok") is not True
            or step.get("status") != "passed"
            or step["command"][-len(tests) - 1 :] != ["--", *tests]
            or type(execution["schema"]) is not int
            or execution["schema"] != 1
            or type(execution["selected_count"]) is not int
            or execution["selected_count"] != len(tests)
            or "selected" in execution
            or final["status"] != "passed"
            or final["complete"] is not True
            or final["stream_complete"] is not True
            or "observed_indexes" in final
        ):
            return NO_TESTS
    return "" if row["proof_plan"]["scope"] == "tree" else LOCAL


def refusals(ws: Path, asks: Sequence[tuple[Row, bool]]) -> dict[Key, str]:
    if not asks:
        return {}
    ws = ws.resolve()
    roots = {p.relative_to(ws).as_posix(): p for p in radar.discover_repos(ws)}
    keys = {
        owner: receipts.canonical_repo_key(repo, ws) for owner, repo in roots.items()
    }
    results: dict[Key, str] = {}
    pending: dict[Key, tuple[Row, list[Row]]] = {}
    for row, need in asks:
        key = (row["receipt_id"], need)
        reason = _precheck(row, need)
        if reason is not None:
            results[key] = reason
            continue
        try:
            pending[key] = (row, _members(row, keys))
        except KeyError, TypeError, ValueError:
            results[key] = UNBOUND
    if not pending:
        return results
    policy = verify_policy.load(ws)
    approved = approved_settings(
        ws,
        sorted({roots[m["owner"]] for _, members in pending.values() for m in members}),
    )
    requests: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for _, members in pending.values():
        for member in members:
            want = requests[member["owner"]][member["tree"]]
            want.update(_candidates(member, policy))
            committed = approved[roots[member["owner"]]].policy
            if committed:
                want.update(_candidates(member, committed))
    inventory: dict[tuple[str, str], dict[str, Object]] = {}
    unavailable: set[str] = set()
    for owner, trees in requests.items():
        try:
            objects = _inventory(roots[owner], trees)
        except HarnessError:
            unavailable.add(owner)
            continue
        except ValueError:
            # Missing or incomplete object data cannot be replaced by working files.
            objects = {}
        inventory.update({(owner, tree): files for tree, files in objects.items()})
    for key, (row, members) in pending.items():
        if any(m["owner"] in unavailable for m in members):
            results[key] = GIT_UNAVAILABLE
            continue
        try:
            results[key] = _check(ws, row, members, inventory, policy, approved)
        except KeyError, ValueError, TypeError, IndexError, AttributeError:
            results[key] = UNBOUND
    if CHANGED in results.values():
        current = settings_digest(policy)
        changed = [
            key
            for key, (row, _) in pending.items()
            if results[key] == CHANGED
            and isinstance(previous := _plan(row).get("settings_digest"), str)
            and previous.startswith(_SETTINGS_VERSION)
            and len(previous) == len(current)
            and OID.fullmatch(previous.removeprefix(_SETTINGS_VERSION))
            and previous != current
        ]
        different = {
            repo
            for repo, choice in approved.items()
            if choice.policy and settings_digest(choice.policy) != current
        }
        for key in changed:
            if any(roots[m["owner"]] in different for m in pending[key][1]):
                results[key] = POLICY_DIRTY
    return results
