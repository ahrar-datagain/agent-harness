"""Inspect a trusted Git root without fetching or modifying its refs or index."""

import argparse
import json
import os
from collections import defaultdict
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

try:
    from harness_core import damaged_names, parity
    from harness_core.errors import HarnessError
    from harness_core.leak.repository import Repository, lines, oid, overlooked
except ImportError:
    raise SystemExit(
        "Use the harness environment or the manual checks in references/git.md."
    ) from None


def local_git(
    repo: Repository, *args: str, missing: bool = False, data: bytes = b""
) -> bytes:
    """Ask Git without a lock, so nothing is written into the checkout."""
    quiet = "--no-optional-locks", "-c", "core.fsmonitor=false"
    return repo.run(*quiet, *args, missing=missing, data=data)


def snapshot(repo: Repository) -> tuple[bytes, ...]:
    return (
        local_git(
            repo,
            "status",
            "--porcelain=v2",
            "--branch",
            "-z",
            "--no-ahead-behind",
            "--untracked-files=all",
            "--ignored=matching",
            "--no-renames",
            "--ignore-submodules=none",
        ),
        local_git(
            repo,
            "for-each-ref",
            "--format=%(objectname)%00%(refname)%00%(upstream)",
            "--",
            "refs/heads/",
            "refs/remotes/",
            "refs/stash",
        ),
        local_git(repo, "worktree", "list", "--porcelain", "-z"),
        local_git(repo, "ls-files", "--cached", "-v", "-z"),
        local_git(repo, "rev-parse", "--is-shallow-repository"),
        b"\0".join(
            marker.encode()
            for marker in (
                "MERGE_HEAD",
                "CHERRY_PICK_HEAD",
                "REVERT_HEAD",
                "BISECT_LOG",
                "rebase-apply",
                "rebase-merge",
                "sequencer",
                "index.lock",
            )
            if (repo.gitdir / marker).exists()
        ),
    )


def working_files(
    raw: bytes, index: bytes
) -> tuple[dict[str, str], dict[str, list[str]]]:
    header: dict[str, str] = {}
    groups: dict[str, list[str]] = defaultdict(list)
    for record in raw.split(b"\0"):
        if not record:
            continue
        tag, rest = record[:1], record[2:]
        if tag == b"#":
            key, _, content = rest.partition(b" ")
            header[key.decode("ascii")] = os.fsdecode(content)
        elif tag in (b"?", b"!"):
            groups["untracked" if tag == b"?" else "ignored"].append(os.fsdecode(rest))
        elif tag == b"u":
            groups["conflicted"].append(os.fsdecode(record.split(b" ", 10)[10]))
        elif tag == b"1":
            parts = record.split(b" ", 8)
            path = os.fsdecode(parts[8])
            if parts[1][0:1] != b".":
                groups["staged"].append(path)
            if parts[1][1:2] != b".":
                groups["unstaged"].append(path)
            if parts[2].startswith(b"S"):
                groups["changed_submodules"].append(path)
        else:
            raise ValueError("unknown status")
    for record in index.split(b"\0"):
        if record[:1].islower() or record[:1] == b"S":
            groups["hidden_index"].append(os.fsdecode(record[2:]))
    return header, dict(groups)


def comparison(repo: Repository, target: str, head: str) -> dict[str, Any]:
    # Pin both endpoints. Cherry matching skips merges, which need manual review.
    span = f"{target}...{head}"
    history = local_git(repo, "rev-list", "--left-right", "--parents", span, "--")
    behind: dict[str, list[str]] = {}
    ahead: dict[str, list[str]] = {}
    for entry in history.decode("ascii").splitlines():
        commit, *parents = entry[1:].split()
        side = {"<": behind, ">": ahead}[entry[0]]
        side[oid(commit)] = parents
    # Git goes by dates here. After a clock that was behind it names commits that both have,
    # and would match a patch with one that was published and taken back.
    ask = partial(local_git, repo)
    both = overlooked(ask, behind, [head]) | overlooked(ask, ahead, [target])
    merges = [c for c, up in ahead.items() if len(up) > 1 and c not in both]
    asked = lines([span, *("^" + commit for commit in both)])
    patches = local_git(repo, "rev-list", "--cherry", "--stdin", data=asked)
    equivalent: list[str] = []
    unique: list[str] = []
    for patch in patches.splitlines():
        if patch[:1] not in (b"=", b"+"):
            raise ValueError("unknown patch mark")
        (equivalent if patch.startswith(b"=") else unique).append(
            oid(patch[1:].decode("ascii"))
        )
    if set(merges + equivalent + unique) != ahead.keys() - both:
        raise ValueError("incomplete patch comparison")
    return {
        "ahead": len(ahead.keys() - both),
        "behind": len(behind.keys() - both),
        "possible_equivalents": equivalent,
        "without_patch_match": unique,
        "local_merges": merges,
    }


def inspect_checkout(
    against: str | None = None, *, paths: bool = False
) -> dict[str, Any]:
    if any(
        k in os.environ
        for k in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_COMMON_DIR",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_NAMESPACE",
        )
    ):
        raise ValueError("ambiguous repository")
    repo = Repository.current()
    if not Path.cwd().samefile(repo.root):
        raise ValueError("run from root")
    start = snapshot(repo)
    status, refs, worktrees, index, shallow, operations = start
    header, groups = working_files(status, index)
    head = header["branch.oid"]
    branch = header["branch.head"]
    tips: dict[str, str] = {}
    upstreams: dict[str, str] = {}
    for ref in refs.splitlines():
        raw, name, upstream = ref.split(b"\0")
        tips[os.fsdecode(name)] = oid(raw.decode("ascii"))
        if upstream:
            upstreams[os.fsdecode(name)] = os.fsdecode(upstream)
    branches = {k: v for k, v in tips.items() if k.startswith("refs/heads/")}
    remotes = {k: v for k, v in tips.items() if k.startswith("refs/remotes/")}
    target = against
    if target is None and branch != "(detached)":
        target = upstreams.get(f"refs/heads/{branch}")
    registered: list[dict[str, object]] = []
    local = set(branches.values())
    for block in worktrees.split(b"\0\0"):
        if not block:
            continue
        fields = {
            os.fsdecode(k): os.fsdecode(v)
            for line in block.split(b"\0")
            for k, _, v in [line.partition(b" ")]
        }
        rev = fields.get("HEAD")
        if rev and rev.strip("0"):
            local.add(oid(rev))
        registered.append(
            {
                "branch": fields.get("branch"),
                "tip": rev,
                "locked": "locked" in fields,
                "prunable": "prunable" in fields,
                "detached": "detached" in fields,
            }
        )
    gaps: list[str] = []
    if head == "(initial)":
        gaps.append("unborn_head")
    else:
        local.add(oid(head))
    if target not in remotes:
        gaps.append("missing_tracking_target")
    if shallow.strip() != b"false":
        gaps.append("shallow_or_unknown_history")
    if groups.get("hidden_index"):
        gaps.append("hidden_index_paths")
    if operations:
        gaps.append("operation_in_progress")
    # Git leaves these out of its list. What they have can be nowhere else.
    broken: dict[str, parity.Way] = {}
    parity.ref_inventory(repo.root, broken=broken, decides=True)
    if broken:
        gaps.append("unreadable_names")
    stashes: list[bytes] = []
    if "refs/stash" in tips:
        stashes = local_git(
            repo, "reflog", "show", "--format=%H", "refs/stash"
        ).splitlines()
        if not stashes:
            gaps.append("stash_history_unavailable")
    result: dict[str, Any] = {
        "branch": branch,
        "head": head if head != "(initial)" else None,
        "branches": branches,
        "upstreams": upstreams,
        "unreadable": [damaged_names.shown(ref) or "?" for ref in broken],
        "cached_remotes": remotes,
        "target": target,
        "cached_tip": remotes.get(target) if target else None,
        "registered_worktrees": registered,
        "stash_entries": len(stashes) if stashes or "refs/stash" not in tips else None,
        "operations": operations.decode("ascii").split("\0") if operations else [],
        "entries": {key: len(value) for key, value in groups.items()},
        "absent_from_cached_remotes": None,
        "comparison": None,
        "gaps": gaps,
        "remote_freshness": "unverified",
        "active_owners": "unverified",
        "scope": "local evidence only, no cleanup permission",
    }
    if paths:
        result["paths"] = groups
    if shallow.strip() == b"false":
        if local and remotes:
            published = sorted(set(remotes.values()))
            asked = lines([*sorted(local), *("^" + tip for tip in published)])
            raw = local_git(repo, "rev-list", "--parents", "--stdin", data=asked)
            rows = map(str.split, raw.decode("ascii").splitlines())
            named = {oid(commit): parents for commit, *parents in rows}
            there = overlooked(partial(local_git, repo), named, published)
            result["absent_from_cached_remotes"] = [c for c in named if c not in there]
        if head != "(initial)" and target and target in remotes:
            result["comparison"] = comparison(repo, remotes[target], head)
    if start != snapshot(repo) or repo != Repository.current():
        raise ValueError("checkout changed")
    result["observed_utc"] = datetime.now(UTC).isoformat()
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--against", help="exact cached refs/remotes/... target")
    parser.add_argument(
        "--paths", action="store_true", help="include private relative paths"
    )
    args = parser.parse_args()
    try:
        result = inspect_checkout(args.against, paths=args.paths)
    except OSError, ValueError, KeyError, IndexError, HarnessError:
        print(
            json.dumps(
                {
                    "gaps": ["local_audit_incomplete"],
                    "next": "Check the trusted checkout root, Git capabilities and concurrent work. Preserve local changes.",
                }
            )
        )
        return 3
    print(json.dumps(result, sort_keys=True, ensure_ascii=True))
    return 3 if result["gaps"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
