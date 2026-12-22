"""Portable evidence for proof decisions. Checkout reuse stays in verify_plan."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

from harness_core import (
    mapped_runner,
    parity,
    radar,
    receipts,
    verify,
    verify_plan,
    verify_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID

type Row = dict[str, Any]
type Key = tuple[str, bool]
type Batch = tuple[str, list[str], str]
type Object = tuple[str, str]  # Git mode and blob ID

MINIMUM_GIT = "2.51.0"
UNBOUND = "proof_inputs_unbound"
CHANGED = "test_plan_changed"
NO_TESTS = "no_executed_tests"
_RUNNERS = (verify_plan.PYTEST, verify_plan.NODE)


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()


def _names(python: list[str], node: list[str]) -> set[str]:
    names = verify_plan.loader_names(python, node)
    if python:
        names.update((".python-version", "uv.lock"))
    if node:
        names.update(
            (".node-version", "package-lock.json", "pnpm-lock.yaml", "yarn.lock")
        )
    return names.union(python, node)


def _live_blob(path: Path, tree: str) -> Object | None:
    """Compare the bytes actually supplied to the runner, even with Git filters."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or path.resolve() != path:
        raise ValueError("unbound proof input")
    digest = hashlib.new("sha1" if len(tree) == 40 else "sha256", usedforsecurity=False)
    digest.update(f"blob {info.st_size}\0".encode())
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("replaced proof input")
        hashlib.file_digest(stream, lambda: digest)
    return ("100755" if info.st_mode & stat.S_IXUSR else "100644", digest.hexdigest())


def _plan_key(
    owner: str, targets: list[str], choices: dict[str, set[str]], batches: list[Batch]
) -> str:
    prefix = "" if owner == "." else owner + "/"
    mapping = [(name, sorted(choices[prefix + name])) for name in targets]
    return _digest([owner, mapping, batches])


type Observation = dict[Path, dict[str, Object | None]]
_UNREADABLE: Object = ("unreadable", "")
LOCAL = "proof_surroundings_local"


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
        files = observations[repo] = {}
        for name in names:
            try:
                files[name] = _live_blob(repo / name, tree)
            except OSError, ValueError:
                files[name] = _UNREADABLE
    return observations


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
    scope = "tree"
    detail = ""
    members: list[Row] = []
    for repo, targets in sorted(grouped.items()):
        batch = plans.get(repo, [])
        owner = repo.relative_to(ws).as_posix()
        key = receipts.canonical_repo_key(repo, ws)
        tree = fingerprint.repo_trees.get(key)
        if tree is None or any(p.inputs.scope == "plain" for p in batch):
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
        try:
            objects = _inventory(repo, {tree: set(files)})[tree]
        except HarnessError, KeyError, ValueError:
            return {
                "version": 1,
                "scope": "unknown",
                "reason": "mismatch",
                "detail": (
                    "Cannot read the source tree. Check repository access and git --version. "
                    f"Portable proof needs Git {MINIMUM_GIT} or newer for "
                    "git cat-file --batch-check with %(objectmode) and -Z."
                ),
            }
        for path, observed in files.items():
            if (
                observed == _UNREADABLE
                or observed != after[repo][path]
                or observed != objects.get(path)
            ):
                unbound.add((Path(owner) / path).as_posix())
        members.append(
            dict(
                repo=key,
                owner=owner,
                tree=tree,
                targets=targets,
                check_deletions=check_deletions,
                plan=_plan_key(owner, selected_targets, choices, batches),
                inputs=sorted(files),
                content=_digest(files),
            )
        )
    if unbound:
        return {
            "version": 1,
            "scope": "unbound",
            "reason": "mismatch",
            **_sample(unbound),
        }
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
        detail = "uncommitted files present during the run"
    return {
        "version": 1,
        "scope": scope,
        "members": members,
        "detail": detail,
        "surroundings": _digest(
            [
                (p.inputs.scope, p.inputs.digest)
                for batch in plans.values()
                for p in batch
            ]
        ),
        **_sample(outside | movement),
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
        return "proof_identity_missing"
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
    return None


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


def _check(
    ws: Path,
    row: Row,
    members: list[Row],
    inventory: dict[tuple[str, str], dict[str, Object]],
    policy: verify_policy.VerifyPolicy,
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
        if _plan_key(owner, targets, choices, batches) != member["plan"]:
            return CHANGED
        names = _names(selected.python, selected.node)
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
    requests: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for _, members in pending.values():
        for member in members:
            requests[member["owner"]][member["tree"]].update(
                _candidates(member, policy)
            )
    inventory: dict[tuple[str, str], dict[str, Object]] = {}
    for owner, trees in requests.items():
        try:
            objects = _inventory(roots[owner], trees)
        except HarnessError, ValueError:
            # Missing or incomplete object data cannot be replaced by working files.
            objects = {}
        inventory.update({(owner, tree): files for tree, files in objects.items()})
    for key, (row, members) in pending.items():
        try:
            results[key] = _check(ws, row, members, inventory, policy)
        except KeyError, ValueError, TypeError, IndexError, AttributeError:
            results[key] = UNBOUND
    return results
