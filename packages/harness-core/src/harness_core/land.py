"""Deterministic Lead landing pipeline for isolated worktree branches (`harness land`).

Evaluates (and optionally applies) landing a writer branch or worktree onto an integration
target (e.g. `origin/qa`) without mutating the working tree during preflight:
1. Measures ahead/behind divergence and exact changed files vs merge-base.
2. Runs zero-mutation `git merge-tree --write-tree` to detect exact merge conflicts upfront.
3. Inspects newly added Alembic migrations via AST against the target ref's real linear head
   and produces an exact `down_revision` re-chain plan (or applies it with `--rechain-migrations`).
4. Runs secret/private leak scan on the full commit range diff and AST architectural sensors.
5. With `--apply`, safely lands the clean commits in one fast-forward after validating the result, then closes migration slots.
"""

from __future__ import annotations

import ast
import bisect
import contextlib
import errno
import functools
import io
import json
import os
import re
import shlex
import sqlite3
import stat
import subprocess
import tarfile
import time
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Concatenate, Final, NamedTuple, cast

from harness_core import (
    consult,
    damaged_names,
    fs,
    gc,
    git_packs,
    landed_sources,
    landings,
    leak,
    locks,
    merge_preview,
    parity,
    paths,
    radar,
    receipts,
    routes,
    sensors,
    telemetry,
    ticket_marks,
    ui_proof,
    verify,
    work,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.landed_sources import few as _few
from harness_core.landed_sources import named as _named
from harness_core.leak.repository import OID, Repository, git, lines, offline
from harness_core.leak.review import WorkspaceScan
from harness_core.skills import tree as file_tree

_BY_PATH = "harness land --run-tests with the path to a clean checkout of this source"
_NO_TEST = "No test file belongs to what this changes, so --run-tests has run none."


def _git_env(protocol: str = "") -> dict[str, str]:
    """A question to Git asks nobody else: it fetches nothing, and no person."""
    return offline() | {"GIT_ALLOW_PROTOCOL": protocol}


def _run_git(
    repo: Path, args: list[str], *, timeout: float = 15, protocol: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        errors="surrogateescape",
        env=_git_env(protocol),
        timeout=timeout,
        check=False,
    )


class Refused(work.LocalRefusal):
    """The state of a repository stops a landing before the root moves: its cause, and the way on."""


class RepositoryUnclear(Refused):
    """A landing needs the name of a repository, or another one. `repos` can be meant."""

    def __init__(self, code: str, said: str, repos: Sequence[str]) -> None:
        super().__init__(code, said)
        self.repos = list(repos)


class NameMovedOn(Refused):
    """A name that was landed for an open item means another commit now. Both can be meant."""

    def __init__(self, said: str, repo: str, landed: str, now: str) -> None:
        super().__init__("name_moved_on", said)
        self.repo, self.landed, self.now = repo, landed, now


class Move(NamedTuple):
    """What is about to happen to a root, for whoever has to tell how it ended."""

    repo: Path
    key: str
    # Where the root stands, and the commit it is to hold afterwards.
    before: str
    after: str
    # Empty when the root only catches up with its line.
    landing: landings.Landing | None = None
    # The commit that was asked for, whatever its name means by the time it is read.
    source: str = ""


def _in(repo: Path, *words: str) -> str:
    """A Git command in this repository, to be pasted."""
    return f"`{shlex.join(['git', '-C', str(repo), *words])}`"


def _unreadable(repo: Path) -> Refused:
    return Refused("git_cannot_read", parity.unreadable(repo))


def _silent(repo: Path, seconds: float, command: str = "") -> Refused:
    asked = f" `git {command}`" if command else ""
    return Refused(
        "git_no_answer",
        f"Git did not answer{asked} in {str(repo)!r} within {seconds:g} seconds. Nothing"
        " was changed. The machine can be busy, or another Git command at work there."
        " Then run the same command again.",
    )


def _git_failed(repo: Path, exc: Exception) -> Refused:
    """What the error of `parity.read` stands for: no answer in time, or none at all."""
    if isinstance(exc, HarnessError) and exc.detail.get("reason") == "timeout":
        return _silent(repo, 120)
    return _unreadable(repo)


def _not_here(exc: HarnessError) -> Refused:
    """A check that needs the content of a file that this clone does not have."""
    at, name = exc.raw_paths
    repo = Path(at)
    return Refused(
        exc.code,
        f"The content of {name!r} in {repo.name} is not here, so not every"
        f" check could be made. Nothing was changed. {_fetch_content(repo, '')}",
    )


def _no_source(repo: Path, source: str) -> Refused:
    """Why a source was not found. A name that is there can stand for what cannot be read."""
    found = _run_git(
        repo, ["rev-parse", "--verify", "--quiet", "--end-of-options", source]
    )
    named = found.stdout.strip()
    if named and named != source:
        kind = _run_git(repo, ["cat-file", "-t", named])
        if kind.returncode:
            return _unreadable(repo)
        said = f"{source!r} is a {kind.stdout.strip()} in {repo.name}, not a commit."
    elif named:
        said = (
            f"Commit {source} is not in {repo.name}. Fetch it with a name, also if you have"
            f" fetched it before: `{git_packs.WITH_A_NAME}`. Git can lose one without."
        )
    else:
        said = f"{repo.name} has no branch, commit or checkout {source!r}."
        return _damaged(repo, source) or Refused("invalid_source", said)
    return Refused("invalid_source", said)


def _damaged(repo: Path, name: str) -> Refused | None:
    """How a name comes back that is there and that Git cannot read. None where it is not that."""
    broken: dict[str, parity.Way] = {}
    parity.ref_inventory(repo, broken=broken, decides=True)
    for ref in ("refs/heads/" + name, parity.REMOTE + name, name, damaged_names.REST):
        if ref in broken:
            return Refused("git_cannot_read", f"{broken[ref]}.")
    return None


def _answers[**P](
    run: Callable[Concatenate[paths.HarnessPaths, Path, P], dict[str, Any]],
) -> Callable[Concatenate[paths.HarnessPaths, Path, P], dict[str, Any]]:
    """What the state of a repository refuses is an answer like any other, not an error.

    Nothing that leaves a landing as an exception comes after the root has moved.
    """

    @functools.wraps(run)
    def asked(
        config: paths.HarnessPaths, workspace: Path, *args: P.args, **named: P.kwargs
    ) -> dict[str, Any]:
        try:
            return run(config, workspace, *args, **named)
        except subprocess.TimeoutExpired as exc:
            # Every question goes through `_run_git`: git -C <repository> <command>.
            command = cast(list[str], exc.cmd)
            refused = _silent(Path(command[2]), exc.timeout, command[3])
        except Refused as exc:
            refused = exc
        except HarnessError as exc:
            if exc.code == "git_object_missing":
                refused = _not_here(exc)
            elif exc.code == "leak_git_failed":
                name = str(cast(dict[str, Any], named).get("repo_rel") or "")
                at = workspace / name
                refused = _git_failed(at if (at / ".git").exists() else workspace, exc)
            else:
                raise
        report = _unread(workspace.name, refused.said, [])
        if isinstance(refused, RepositoryUnclear):
            report["repos"] = refused.repos
        if isinstance(refused, NameMovedOn):
            report |= {
                "repo": refused.repo,
                "landed_source": refused.landed,
                "source_now": refused.now,
            }
        return {**report, "code": refused.code}

    return asked


def _workspace(given: Path) -> Path:
    """The main folder of a workspace. A linked checkout of it means the same one."""
    asked = parity.checked_workspace(given, children=False)
    main = radar.canonical_workspace(asked)
    if main == asked:
        return asked
    if (asked / ".git").is_file():
        parity.checked_checkout(asked, main=main)
    return parity.checked_workspace(main, children=False)


def _selectors(ws: Path, repos: Sequence[Path]) -> list[str]:
    """What to give `--repo` for each of these. A name that two have fits neither."""
    keys = {repo: receipts.canonical_repo_key(repo, ws) for repo in repos}
    twin = "./" + keys[ws] in keys.values() if ws in keys else False
    return ["." if twin and repo == ws else key for repo, key in keys.items()]


def _resolve_target_repo(
    config: paths.HarnessPaths, workspace: Path, repo_rel: str, source: str = ""
) -> tuple[Path, str]:
    """The repository to land in. Without a name it is the one that is no choice.

    A workspace that is a repository itself is meant where the source is there and in no
    repository below it. One piece of work often has the same branch name in several.
    """
    ws = _workspace(workspace)
    repos = parity.members(ws)
    if repo_rel:
        named = [
            r for r in repos if repo_rel in (r.name, receipts.canonical_repo_key(r, ws))
        ]
        if len(named) > 1:
            raise _choose(ws, named, "", said=f"{repo_rel!r} is the name of two")
        if named:
            return named[0], receipts.canonical_repo_key(named[0], ws)
        cand = parity.checked_path(ws / repo_rel, allow_missing=True)
        if cand in repos:
            return cand, receipts.canonical_repo_key(cand, ws)
        if cand in radar.discover_repos(ws):
            raise RepositoryUnclear(
                "repo_is_submodule",
                f"{cand.name} is a submodule of {ws.name} and a part of it. Land its"
                " commits in its own repository, then land the commit that moves the"
                " pointer in this one.",
                [],
            )
        there = ", ".join(receipts.canonical_repo_key(r, ws) for r in repos)
        raise Refused(
            "repo_not_found",
            f"{ws.name} has no repository {repo_rel!r}. It has {there or 'none'}.",
        )
    if len(repos) > 1 and ws in repos:
        held, unsure = _having(config, ws, repos, source) if source else ([], [])
        if unsure or held not in ([], [ws]):
            raise _choose(ws, held, source, unsure)
        # Where nobody has the source, the landing says that it cannot find it.
        repos = [ws]
    if len(repos) == 1:
        r = repos[0]
        return r, receipts.canonical_repo_key(r, ws)
    raise _choose(ws, repos, "")


def _knows(repo: Path, source: str) -> bool | None:
    """Whether a repository has this source. None is "it could not say"."""
    path = parity.checked_path(Path(source), allow_missing=True)
    if path.is_dir():
        # A checkout is registered in one repository, and says itself in which.
        if os.path.lexists(path / ".git"):
            return radar.canonical_workspace(parity.checked_checkout(path)) == repo
        try:
            part = parity.checked_path(path / repo.name, allow_missing=True)
            if os.path.lexists(part / ".git"):
                return radar.canonical_workspace(parity.checked_checkout(part)) == repo
        except parity.UnsafeCheckout:
            return None
    # An ID that is written out stands for itself, here or not.
    name = source + "^{commit}" if OID.fullmatch(source) else source
    try:
        said = _run_git(
            repo, ["rev-parse", "--verify", "--quiet", "--end-of-options", name]
        )
        if said.returncode == 0:
            return True
        if said.returncode != 1 or said.stderr.strip():
            return None
        return None if _closed(repo, source) else False
    except HarnessError, OSError, subprocess.SubprocessError:
        return None


def _closed(repo: Path, source: str) -> bool:
    """Whether a branch of this name has a file that cannot be opened. Git keeps quiet about it."""
    name = re.split(r"[~^:]|@\{", source, maxsplit=1)[0]
    store = repo / ".git"
    if not store.is_dir():
        asked = ("rev-parse", "--path-format=absolute", "--git-common-dir")
        store = Path(os.fsdecode(parity.read(repo, *asked)).removesuffix("\n"))
    kinds = ("",) if name.startswith("refs/") else ("refs/heads", "refs/tags", "refs")
    for kind in (*kinds, "refs/remotes"):
        try:
            (store / kind / name).lstat()
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
                continue
            return True
        if not os.access(store / kind / name, os.R_OK):
            return True
    return False


def _having(
    config: paths.HarnessPaths, ws: Path, repos: list[Path], source: str
) -> tuple[list[Path], list[Path]]:
    """The repositories that know this source, or that a landing removed it from, and
    those that could not say.

    Each has a store of its own, so no one call can ask them all.
    """
    known = [(repo, _knows(repo, source)) for repo in repos]
    held = [repo for repo, has in known if has]
    unsure = [repo for repo, has in known if has is None]
    if held:
        return held, unsure
    asked = {source, os.path.abspath(source)}
    with radar.open_db(config, ws) as db:
        if db is None:
            return [], unsure
        keys = {repo: receipts.canonical_repo_key(repo, ws) for repo in repos}
        records = landings.read(db, list(keys.values()))
    had = [
        repo
        for repo in repos
        if any(not asked.isdisjoint(x.names) for x in records[keys[repo]].begun)
    ]
    return had, [repo for repo in unsure if repo not in had]


def _choose(
    ws: Path,
    repos: list[Path],
    source: str,
    unsure: Sequence[Path] = (),
    *,
    said: str = "",
) -> RepositoryUnclear:
    names = _selectors(ws, [*repos, *unsure])
    held, silent = names[: len(repos)], names[len(repos) :]
    if not names:
        return RepositoryUnclear("repo_required", "No Git repository is here.", [])
    if silent:
        said = f"Git could not say whether {source!r} is in {', '.join(silent)}"
        if held:
            said += f", and it is in {', '.join(held)}"
        elif ws not in unsure:
            said += f", and it is not in {ws.name}"
        said += "."
    elif said:
        said += f" repositories here: {', '.join(names)}."
    elif not source:
        said = f"This folder has several repositories: {', '.join(names)}."
    elif len(names) == 1:
        said = f"{source!r} is in {names[0]}, and not in {ws.name}."
    else:
        said = f"{source!r} is in {', '.join(names)}, and a landing is of one."
    options = " or ".join(f"`{shlex.quote(f'--repo={name}')}`" for name in names)
    return RepositoryUnclear("repo_required", f"{said} Name it with {options}.", names)


def _resolve_source(repo: Path, source: str) -> tuple[str, str, Path | None]:
    """Resolve source (branch, ref, SHA, or worktree path) to (sha, label, worktree_path)."""
    cand = parity.checked_path(Path(source), allow_missing=True)
    if cand.is_dir() and not os.path.lexists(cand / ".git"):
        member = parity.checked_path(cand / repo.name, allow_missing=True)
        if os.path.lexists(member / ".git"):
            cand = member
    if cand.is_dir() and os.path.lexists(cand / ".git"):
        parity.checked_checkout(cand, main=repo)
        sha_p = _run_git(cand, ["rev-parse", "HEAD"])
        br_p = _run_git(cand, ["branch", "--show-current"])
        if sha_p.returncode != 0:
            raise HarnessError("invalid_source", detail={"worktree": str(cand)})
        label = br_p.stdout.strip() or sha_p.stdout.strip()[:10]
        return sha_p.stdout.strip(), label, cand
    sha_p = _run_git(
        repo, ["rev-parse", "--verify", "--end-of-options", source + "^{commit}"]
    )
    if sha_p.returncode != 0:
        raise HarnessError(
            "invalid_source",
            detail={"source": source, "repo": repo.name},
        )
    return sha_p.stdout.strip(), source, None


def _merge_tree_preview(
    repo: Path, into_sha: str, source_sha: str, base: str
) -> tuple[str, list[str], str]:
    """Run read-only `git merge-tree --write-tree` returning `(predicted_tree_oid, conflicting_paths, error)`."""
    proc = _run_git(
        repo,
        [
            *("merge-tree", "--write-tree", "--name-only"),
            *([f"--merge-base={base}"] if base else []),
            *(into_sha, source_sha),
        ],
        timeout=30,
    )
    lines = proc.stdout.splitlines()
    if proc.returncode == 0:
        pred_tree = lines[0].strip() if lines else ""
        if not pred_tree:
            return "", [], "git merge-tree returned exit 0 with empty tree OID."
        return pred_tree, [], ""
    conflicts: list[str] = []
    # Lines between the tree OID (line 0) and the first blank line are conflicting paths.
    for line in lines[1:]:
        if not line.strip():
            break
        conflicts.append(line.strip())
    if not conflicts:
        for line in lines:
            if "CONFLICT" in line:
                conflicts.append(line.strip())
    if conflicts:
        return "", sorted(set(conflicts)), ""
    err_detail = (proc.stderr or proc.stdout or "").strip()[:200]
    return (
        "",
        [],
        f"git merge-tree failed (exit {proc.returncode}): {err_detail or 'unknown error'}",
    )


def _rewrite_down_revision(
    path: Path, old_rev: str, new_rev: str, *, root: Path
) -> bool:
    """Safely rewrite a top-level string `down_revision` literal verified by AST."""
    with fs.SafeDir.open(path.parent, root=root) as parent:
        info = parent.info(path.name)
        if info is None:
            return False
        text = file_tree.read(parent.path / path.name, info).decode("utf-8")
        new_text = _rechain_text(path, text, old_rev, new_rev)
        if new_text is None:
            return False
        parent.overwrite(path.name, info, new_text.encode("utf-8"))
        return True


def _rechain_text(path: Path, text: str, old_rev: str, new_rev: str) -> str | None:
    tree = ast.parse(text, filename=path.name)
    target_line: int | None = None
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "down_revision"
            and isinstance(node.value, ast.Constant)
            and node.value.value == old_rev
        ):
            target_line = node.value.lineno
            break
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "down_revision"
            and isinstance(node.value, ast.Constant)
            and node.value.value == old_rev
        ):
            target_line = node.value.lineno
            break
    if target_line is None:
        return None
    lines = text.splitlines(keepends=True)
    idx = target_line - 1
    updated_line, count = re.subn(
        rf"""(["']){re.escape(old_rev)}\1""",
        rf"\g<1>{new_rev}\g<1>",
        lines[idx],
        count=1,
    )
    if count != 1:
        return None
    lines[idx] = updated_line
    new_text = "".join(lines)
    # Re-parse with AST to guarantee valid syntax and exact expected revision header.
    rev, downs = sensors.parse_alembic_source(new_text, filename=path.name)
    if not rev or downs != (new_rev,):
        return None
    return new_text


type Step = tuple[str, str]


def _steps(
    repo: Path,
    base: str,
    target: str,
    commits: list[tuple[str, str]],
    predicted: str,
) -> tuple[list[Step], list[str], str, list[str]]:
    """The commits a replay onto `target` adds, each with the tree it leaves there.

    `commits` are the incoming ones in their order, each with its own tree. The change of
    the source up to each of them is merged with the target, all in one Git call. A commit
    that then changes nothing is on the target already: it is in the second list. The
    third answer names the first commit that cannot be merged, although the tip can, and
    the last one its files.
    """
    merged = [merge_preview.Preview(predicted, (), "")]
    if earlier := [commit for commit, _ in commits[:-1]]:
        data = "".join(f"{base} -- {target} {commit}\n" for commit in earlier)
        raw = parity.read(
            repo,
            *("merge-tree", "--stdin", "--write-tree", "--name-only"),
            *("--no-messages", "-z"),
            data=data.encode("ascii"),
        )
        try:
            merged = merge_preview.parse_previews(raw, len(earlier)) + merged
        except ValueError:
            raise HarnessError("land_merge_unreadable") from None
    before, own = (
        parity.read(repo, "rev-parse", f"{target}^{{tree}}", f"{base}^{{tree}}")
        .decode()
        .split()
    )
    steps: list[Step] = []
    there: list[str] = []
    for (commit, tree), one in zip(commits, merged, strict=True):
        left = one.tree
        if not left:
            return [], [], commit, sorted(one.conflicts)
        # A commit that its author made empty is one they wanted, as it is for Git.
        if left == before and tree != own:
            there.append(commit)
        else:
            steps.append((commit, left))
        before, own = left, tree
    return steps, there, "", []


def _replay(repo: Path, target: str, source: str, steps: list[Step]) -> str:
    """Prepare a linear integration without changing any ref, working file or the index."""
    history = parity.read(
        repo,
        "log",
        "--no-show-signature",
        "-z",
        "--format=%H%x00%an%x00%ae%x00%aI%x00%B",
        f"{target}..{source}",
        "--",
    ).split(b"\0")
    if len(history) % 5 != 1 or history.pop():
        raise HarnessError("land_invalid_history")
    told = {
        history[at].decode(): history[at + 1 : at + 5]
        for at in range(0, len(history), 5)
    }
    parent = target
    for commit, tree in steps:
        name, email, date, message = told[commit]
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": os.fsdecode(name),
            "GIT_AUTHOR_EMAIL": os.fsdecode(email),
            "GIT_AUTHOR_DATE": date.decode(),
        }
        parent = (
            git(repo, "commit-tree", tree, "-p", parent, data=message, env=env)
            .decode()
            .strip()
        )
    return parent


def _named_tree(repo: Path, tree: str, parent: str) -> str:
    """A commit with this tree, on no branch: what is judged by its tree is named by a commit."""
    # It is nobody's work, and a preview asks for no name: the checkout can have none.
    who = {
        f"GIT_{role}_{what}": "harness"
        for role in ("AUTHOR", "COMMITTER")
        for what in ("NAME", "EMAIL")
    }
    said = ("-m", "What a landing would leave")
    named = git(
        repo, "commit-tree", tree, "-p", parent, *said, env={**os.environ, **who}
    )
    return named.decode().strip()


def _rechain_candidate(repo: Path, candidate: str, plan: list[dict[str, Any]]) -> str:
    """Prepare all replacement blobs together in a short-lived private index."""
    directories = sorted({str(Path(item["path"]).parent) for item in plan})
    sources = locks.git_alembic_sources(repo, directories, candidate)
    with TemporaryDirectory(prefix="harness-rechain-") as scratch:
        root = Path(scratch).resolve(strict=True)
        names: list[str] = []
        with fs.SafeDir.open(root, root=root) as area:
            for i, item in enumerate(plan):
                path = item["path"]
                if path not in sources:
                    raise HarnessError("missing_migration_source", paths=[Path(path)])
                name = f"revision-{i}.py"
                area.write_new(name, sources[path].encode())
                if not _rewrite_down_revision(
                    root / name, item["current_down"], item["target_down"], root=root
                ):
                    raise HarnessError("land_rewrite_failed", paths=[Path(path)])
                names.append(str(root / name))
        env = {
            **os.environ,
            "GIT_INDEX_FILE": str(root / "index"),
            "GIT_OPTIONAL_LOCKS": "0",
        }
        git(repo, "read-tree", candidate, env=env)
        rows = git(
            repo,
            "--literal-pathspecs",
            "ls-files",
            "-s",
            "-z",
            "--",
            *directories,
            env=env,
        )
        modes = {
            os.fsdecode(row.partition(b"\t")[2]): row.partition(b" ")[0]
            for row in rows.split(b"\0")
            if row
        }
        blobs = git(
            repo,
            "hash-object",
            "-w",
            "--stdin-paths",
            data=os.fsencode("\n".join(names) + "\n"),
            env=env,
        ).splitlines()
        updates = b"".join(
            modes[item["path"]]
            + b" "
            + blob
            + b"\t"
            + os.fsencode(item["path"])
            + b"\0"
            for item, blob in zip(plan, blobs, strict=True)
        )
        git(repo, "update-index", "-z", "--index-info", data=updates, env=env)
        tree = git(repo, "write-tree", env=env).decode().strip()
        return (
            git(
                repo,
                "commit-tree",
                tree,
                "-p",
                candidate,
                "-m",
                "Re-chain Alembic revisions onto the integration head",
            )
            .decode()
            .strip()
        )


def _prepare_candidate(
    repo: Path,
    target: str,
    source: str,
    steps: list[Step] | None,
    predicted: str,
    migrations: dict[str, Any],
) -> tuple[str, str]:
    """The commit that a landing puts on the root. Without steps it is the source itself."""
    tip = source if steps is None else _replay(repo, target, source, steps)
    if receipts.git_tree_sha_for_commit(repo, tip) != predicted:
        raise HarnessError("land_integrated_tree_mismatch")
    if migrations["rechain_needed"]:
        tip = _rechain_candidate(repo, tip, migrations["rechain_needed"])
    directories = sorted(
        {str(Path(item["path"]).parent) for item in migrations["added"]}
    )
    for path, (graph, heads) in locks.git_alembic_graphs(
        repo, directories, tip
    ).items():
        if len(heads) != 1 or any(
            len(parents) > 1 or any(p not in graph for p in parents)
            for parents in graph.values()
        ):
            raise HarnessError("land_non_linear_migrations", paths=[Path(path)])
        visited: set[str] = set()
        current = heads
        while current and current[0] not in visited:
            visited.add(current[0])
            current = graph[current[0]]
        if current or len(visited) != len(graph):
            raise HarnessError("land_non_linear_migrations", paths=[Path(path)])
    tree = receipts.git_tree_sha_for_commit(repo, tip)
    if not tree:
        raise HarnessError("land_integrated_tree_missing")
    return tip, tree


@dataclass(frozen=True)
class Incoming:
    """What a source brings onto a target. Everything in it is named by its ID."""

    target: str
    source: str
    # Where the source begins: the commit it shares with the target, or the one given.
    fork: str
    # Up to here the source is on the target already. What it did after that is merged.
    base: str
    # How many commits of the target the source has not seen.
    behind: int
    # Whether the commits follow each other one by one from the fork. No others are replayed.
    linear: bool
    # What the target does not hold, the oldest first, each with its own tree.
    commits: list[Step]
    # Of these, whose change the target has already, and the ones that come in.
    there: list[str]
    fresh: list[Step]
    # Those with the tree that each leaves on the target. None: the source goes on as it is.
    steps: list[Step] | None
    # What all of it leaves on the target. Empty when it cannot be merged.
    tree: str
    # The files that conflict, at the tip or at this earlier commit alone.
    conflicts: list[str]
    clashing: str
    error: str
    # The files that change on the target, and with them all that the source ever changed.
    # The checks ask about both, so a receipt of all it ever changed counts.
    changes: list[str]
    files: list[str]
    # The submodules that the target names another commit for then, each with that commit.
    links: dict[str, str]
    migrations: dict[str, Any]
    # The earlier landing that this source goes on from.
    landed: landings.Landing | None = None
    # Of a source that merged the target: the commits that were landed as others before.
    twice: Collection[str] = ()


# A setting for a submodule can take its pointer out of every comparison that names no mode.
_EVERY = "--ignore-submodules=none"
_RAW = ("--no-renames", "--no-abbrev", "--raw", "-z", _EVERY)


def _links(listed: str) -> dict[str, str]:
    """Each path of a raw diff, with the commit that it names where a submodule is there now."""
    fields = listed.split("\0")[:-1]
    found: dict[str, str] = {}
    for about, path in zip(fields[::2], fields[1::2], strict=True):
        _, mode, _, oid, _ = about.split()
        found[path] = oid if mode == "160000" else ""
    return found


def plan(
    repo: Path,
    target: str,
    source: str,
    *,
    base: str = "",
    landed: Sequence[landings.Landing] = (),
    called: tuple[str, str] = ("", ""),
) -> Incoming:
    """What a landing of `source` would bring onto `target`, both of them commit IDs.

    It writes nothing but objects, so `repo` can be a bare one too. `base` is the parent
    of the first commit that belongs to the source, where that is known: what is before it
    does not come along, and is not searched for. `landed` are earlier landings, of this
    source or others: those of the commits that come in are left out where the target
    holds what they became. `called` says how the two are named in a refusal.
    """
    source_label, target_ref = called[0] or source[:12], called[1] or target[:12]
    mb_p = _run_git(repo, ["merge-base", target, source])
    # One is Git's no. Any other status is a question it could not answer.
    if mb_p.returncode not in (0, 1):
        raise _unreadable(repo)
    if mb_p.returncode and parity.history_cut(repo):
        raise Refused(
            "history_cut",
            f"The history here is cut (a shallow clone), and the commit that"
            f" {source_label} shares with {target_ref} is not in it. Run"
            f" {_in(repo, 'fetch', '--unshallow')}.",
        )
    if mb_p.returncode:
        raise Refused(
            "no_merge_base",
            f"{source_label} and {target_ref} have no common commit. Make a branch from"
            f" {target[:12]}, bring the commits onto it with `git cherry-pick`, and"
            " land that branch.",
        )
    fork = shared = mb_p.stdout.strip()

    # A single best base can leave other shared commits in the range.
    # Ask for parents in the same walk so preview can enforce replay's rule.
    commits_p = _run_git(
        repo,
        [
            *("rev-list", "--reverse", "--no-commit-header", "--format=%H %T %P"),
            *(source, "^" + target, *(["^" + base] if base else [])),
        ],
    )
    if commits_p.returncode:
        raise _unreadable(repo)
    rows = [row.split() for row in commits_p.stdout.splitlines()]
    above = {commit: parents for commit, _, *parents in rows}
    try:
        known = parity.overlooked(repo, above, [target, *filter(None, [base])])
        behind = len(parity.outside(repo, [target], [source]))
    except HarnessError:
        raise _unreadable(repo) from None
    rows = [row for row in rows if row[0] not in known]
    commits = [(row[0], row[1]) for row in rows]
    # The given base, unless the target holds the first commits after it as they are.
    if base and rows and rows[0][2:] != [shared]:
        fork = base
    before = [fork, *(commit for commit, _ in commits)]
    linear = all(row[2:] == [parent] for row, parent in zip(rows, before, strict=False))
    if base and not (linear and _contains(repo, source, base)):
        raise Refused(
            "invalid_base",
            f"The commits of {source_label} do not follow each other from {base[:12]}.",
        )
    files_p = _run_git(
        repo,
        [
            *("diff-tree", "-r", *_RAW),
            *(fork, source, "--"),
        ],
    )
    if files_p.returncode:
        raise _unreadable(repo)
    arrives = _links(files_p.stdout)
    files = list(arrives)

    # What a replay leaves out: commits that are on the target already. Up to the last
    # landing of this source its record says so. The target can have changed the same lines
    # since then, so what comes in is merged against that commit, not against the fork.
    replayed = bool(commits) and linear and target != fork
    since, there = fork, list[str]()
    last: landings.Landing | None = None
    twice: set[str] = set()
    order = [commit for commit, _ in commits]
    place = {commit: at for at, commit in enumerate(order)}
    came = [x for x in landed if x.source_oid in place]
    held = parity.reached(repo, target, {x.commit for x in came}) if came else ()
    came = [x for x in came if x.commit in held]
    if replayed and came:
        there = landings.coverage(order, came)
        since = there[-1]
        last = next(x for x in came if x.source_oid == since)
    elif not linear and target == fork:
        # It goes on as it is, with all that led to those commits.
        parents = {row[0]: row[2:] for row in rows}
        ahead = [x.source_oid for x in came]
        while ahead:
            if (commit := ahead.pop()) in parents and commit not in twice:
                twice.add(commit)
                ahead += parents[commit]
    fresh = commits[len(there) :]
    tree, conflicts, error = (
        _merge_tree_preview(repo, target, source, since if there or base else "")
        if fresh
        else ("", [], "")
    )
    steps: list[Step] | None = None
    clashing = ""
    if replayed and tree:
        try:
            steps, more, clashing, conflicts = _steps(repo, since, target, fresh, tree)
        except HarnessError as exc:
            error = f"The commits could not be merged one by one ({exc.code})."
        else:
            there += more
            left_out = set(there)
            fresh = [entry for entry in fresh if entry[0] not in left_out]
            for commit, _ in commits:
                if commit not in left_out:
                    break
                since = commit
    if not fresh:
        arrives = {}
    changes = list(arrives)
    if fresh and tree and target != fork:
        raw = parity.read(
            repo,
            *("diff-tree", "-r", *_RAW),
            *(target, tree),
        )
        arrives = _links(os.fsdecode(raw))
        changes = list(arrives)
        # A source that took back what was landed changes the target and not its own fork.
        files = sorted({*files, *changes})
    return Incoming(
        *(target, source, fork, since, behind, linear, commits, there),
        *(fresh, steps, tree, conflicts, clashing, error, changes, files),
        {path: commit for path, commit in arrives.items() if commit},
        _inspect_range_migrations(repo, since, source, target),
        last,
        twice,
    )


def prepare(repo: Path, comes: Incoming) -> tuple[str, str]:
    """The commit that a landing puts on the target, and its tree, on no branch yet.

    Who commits is asked of `repo`, so a bare one needs a name and an address too.
    """
    if comes.error or comes.conflicts or not comes.tree:
        raise HarnessError("land_not_mergeable")
    if comes.steps is None and comes.target != comes.fork:
        raise HarnessError("land_not_linear")
    return _prepare_candidate(
        *(repo, comes.target, comes.source, comes.steps, comes.tree, comes.migrations)
    )


def _inspect_range_migrations(
    repo: Path, merge_base: str, source_sha: str, into_ref: str
) -> dict[str, Any]:
    """Detect newly added Alembic migrations in merge_base..source_sha and check linear chaining vs into_ref."""
    added = parity.read(
        repo,
        "diff",
        _EVERY,
        "--name-only",
        "-z",
        "--diff-filter=A",
        f"{merge_base}..{source_sha}",
    )
    mig_files: list[str] = []
    for raw_path in added.split(b"\0"):
        path = Path(os.fsdecode(raw_path))
        if (
            path.suffix == ".py"
            and path.name != "__init__.py"
            and path.parent.name == "versions"
            and path.parent.parent.name in ("alembic", "migrations")
        ):
            mig_files.append(path.as_posix())
    directories = sorted({str(Path(rel).parent) for rel in mig_files})
    sources = locks.git_alembic_sources(repo, directories, source_sha)
    targets = locks.git_alembic_graphs(repo, directories, into_ref)
    by_dir: dict[str, list[dict[str, Any]]] = {}
    for rel in sorted(mig_files):
        if rel not in sources:
            raise HarnessError("missing_migration_source", paths=[Path(rel)])
        rev, downs = sensors.parse_alembic_source(sources[rel], filename=Path(rel).name)
        if not rev:
            continue
        vdir = str(Path(rel).parent)
        by_dir.setdefault(vdir, []).append(
            {"path": rel, "revision": rev, "down_revisions": list(downs)}
        )

    target_heads: dict[str, list[str]] = {}
    rechain_needed: list[dict[str, Any]] = []
    added_all: list[dict[str, Any]] = []
    for vdir, items in by_dir.items():
        added_all.extend(items)
        added_revs = {item["revision"] for item in items}
        _, heads = targets[vdir]
        target_heads[vdir] = list(heads)
        if len(heads) != 1:
            continue
        target_head = heads[0]
        # Any new migration whose parent is NOT another new migration in this same slice
        # must chain directly onto target_head.
        for item in items:
            downs = item["down_revisions"]
            if (
                len(downs) == 1
                and downs[0] not in added_revs
                and downs[0] != target_head
            ):
                rechain_needed.append(
                    {
                        "path": item["path"],
                        "revision": item["revision"],
                        "current_down": downs[0],
                        "target_down": target_head,
                    }
                )
    return {
        "added": added_all,
        "rechain_needed": rechain_needed,
        "target_heads": target_heads,
    }


def _fetch_content(repo: Path, source: str) -> str:
    """The way to what is not here. A partial clone leaves it out on purpose."""
    promisors = _run_git(
        repo, ["config", "--name-only", "--get-regexp", r"^remote\..*\.promisor$"]
    ).stdout.splitlines()
    for key in promisors:
        remote = key.removeprefix("remote.").removesuffix(".promisor")
        name = source.removeprefix("refs/remotes/")
        branch = [name.removeprefix(remote + "/")] if "/" in name else []
        if branch == [name]:
            branch = []
        fetch = ["fetch", "--refetch", "--no-filter", remote, *branch]
        return f"This clone is a partial one. Run {_in(repo, *fetch)}."
    return f"{_in(repo, 'fsck', '--connectivity-only')} names what is missing."


def _scan_commit_sensors(
    ws: Path,
    repo: Path,
    source_sha: str,
    changed_files: list[str],
    comes: tuple[str, str],
) -> tuple[list[dict[str, Any]], str]:
    """Run AST sensors on existing committed files from `source_sha` via one batched `git archive` call.

    The marks of a clash are looked for in files of every kind, in what `comes` between two commits or trees.

    Returns `(findings, scan_error)`. Distinguishes scanner failures from clean scans so deleted files
    or archive errors can never silently bypass verification.
    """
    try:
        clashes = [f.to_dict() for f in sensors.clashes_brought(ws, repo, *comes)]
    except HarnessError as exc:
        return [], f"Git could not compare {source_sha[:12]} ({exc.code})."
    scannable = [
        p
        for p in changed_files
        if Path(p).suffix.lower()
        in (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".sh", ".bash")
    ]
    if not scannable:
        return clashes, ""

    # Filter out paths deleted in `source_sha` so `git archive` never fails with exit 128 on deleted files!
    ls = _run_git(repo, ["ls-tree", "-r", "--name-only", source_sha, "--", *scannable])
    if ls.returncode != 0:
        return (
            [],
            f"git ls-tree failed on {source_sha[:12]}: {(ls.stderr or ls.stdout).strip()[:200]}",
        )
    existing_scannable = [ln.strip() for ln in ls.stdout.splitlines() if ln.strip()]
    if not existing_scannable:
        return clashes, ""

    # Include touched Alembic/migrations directories so multi-head analysis sees the full dir.
    archive_paths: set[str] = set(existing_scannable)
    for rel in existing_scannable:
        parts = rel.split("/")
        if (
            len(parts) >= 3
            and parts[-2] == "versions"
            and parts[-3] in ("alembic", "migrations")
        ):
            archive_paths.add(str(Path(rel).parent))
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "archive",
                "--format=tar",
                source_sha,
                "--",
                *sorted(archive_paths),
            ],
            capture_output=True,
            timeout=20,
            check=False,
            env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], f"git archive failed for AST scan on {source_sha[:12]}: {exc}"
    if proc.returncode != 0 or not proc.stdout:
        err_msg = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[:200]
        return (
            [],
            f"git archive exited {proc.returncode} on {source_sha[:12]}: {err_msg or 'empty archive'}",
        )
    with TemporaryDirectory(prefix="harness-land-ast-") as tmp:
        root = Path(tmp)
        try:
            with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
                tf.extractall(root, filter="data")
        except (tarfile.TarError, OSError) as exc:
            return (
                [],
                f"failed to extract archive for AST scan on {source_sha[:12]}: {exc}",
            )
        config = sensors.load_config(repo).without(sensors.CLASH)
        found = sensors.scan_paths(root, existing_scannable, config=config)
        return clashes + [f.to_dict() for f in found], ""


def _state(
    config: paths.HarnessPaths,
    ws: Path,
    repo: Path,
    unit: parity.UnitRefs = parity.UnitRefs(),
) -> dict[str, Any]:
    snap = parity.unit_snapshot(config, ws, unit=unit, only=[repo])
    for issue in snap["issues"]:
        if issue["code"] == "parity_unsafe_checkout":
            raise parity.UnsafeCheckout(Path(issue["paths"][0]), issue["message"])
    state = next((r for r in snap["repos"] if r["path"] == str(repo)), None)
    if state is None:
        raise HarnessError("parity_scope_unknown")
    state["nested"] = ws != repo
    state["regenerable_dirs"] = snap["regenerable_dirs"]
    state["config_errors"] = [
        parity.describe(i) for i in snap["issues"] if parity.is_config_error(i["code"])
    ]
    if not state["config_errors"]:
        # The snapshot reports malformed policy. Landing additionally enforces
        # destination warnings, using the same cached policy and refusal path.
        try:
            workspace_policy.validate(ws, purpose="land")
        except HarnessError as exc:
            if not parity.is_config_error(exc.code):
                raise
            state["config_errors"].append(str(exc))
    return state


def _result(state: dict[str, Any], verdict: str, error: str = "") -> dict[str, Any]:
    return {
        "ok": not error,
        "repo": state["repo"],
        "path": state.get("path", ""),
        "verdict": verdict,
        "applied": False,
        "line": state["line"],
        "line_source": state.get("line_source", "unknown"),
        "line_oid": state["line_oid"],
        "root_ahead": state["ahead"],
        "root_behind": state["behind"],
        "push_command": state.get("push_command", "") if state["ahead"] else "",
        "parity_ready": not error and not state["issues"],
        "reasons": [error] if error else [],
        "apply_error": error,
        "cleanup": None,
    }


def _unread(repo: str, error: str, issues: list[dict[str, Any]]) -> dict[str, Any]:
    """The refusal of a landing that has looked at no repository yet."""
    unknown = dict.fromkeys(("line", "line_oid", "ahead", "behind"))
    return _result({"repo": repo, **unknown, "issues": issues}, "BLOCKED", error)


def unsafe_result(exc: parity.UnsafeCheckout) -> dict[str, Any]:
    issue = exc.issue()
    report = _unread(issue["repo"], parity.describe(issue), [issue])
    return {**report, "issues": [issue]}


def _root_dirty(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    prefix = Path(state["path"]).name + "/"
    return {
        entry["path"].removeprefix(prefix) if state["nested"] else entry["path"]: entry
        for entry in state["dirty"]
        if entry["checkout"] == state["path"]
    }


def _overlap(
    repo: Path, state: dict[str, Any], commits: list[str] | None = None
) -> str:
    # Cherry-pick writes intermediate versions, even when later reverted.
    # A fast-forward checks out the two endpoints directly.
    flags = ["--stdin", "--root"] if commits is not None else []
    endpoints = (
        [] if commits is not None else [state["head_oid"], state["line_oid"], "--"]
    )
    raw = parity.read(
        repo,
        "diff-tree",
        "--no-commit-id",
        "--no-renames",
        _EVERY,
        "--name-only",
        "-r",
        "-z",
        *flags,
        *endpoints,
        data=lines(commits or []),
    )
    touched = {os.fsdecode(p) for p in raw.split(b"\0") if p}
    parents = {parent.as_posix() for p in touched for parent in Path(p).parents}
    dirty = _root_dirty(state)
    hits: list[str] = []
    for raw, code in parity.dirty_entries(repo, ignored=True):
        path = raw.rstrip("/")
        if code[0] not in (" ", "?", "!"):
            return "Root index has staged changes. Retry after they are committed."
        if (
            path in touched
            or path in parents
            or any(parent.as_posix() in touched for parent in Path(path).parents)
        ):
            holders = dirty.get(path, {}).get("owners", [])
            hits.append(f"{path!r} ({', '.join(holders) or 'no live claim'})")
    return (
        "Dirty paths overlap the incoming commits. Retry after resolving "
        + ", ".join(hits)
        if hits
        else ""
    )


def _changed_refs(state: dict[str, Any]) -> str:
    for issue in state["issues"]:
        if issue["code"] == "parity_changed_during_scan":
            return f"{parity.describe(issue, include_repo=False)}. Run {issue['next_command']}"
    return ""


def _root_error(repo: Path, state: dict[str, Any]) -> str:
    try:
        parity.checked_checkout(repo, main=repo)
    except parity.UnsafeCheckout as exc:
        return parity.describe(exc.issue())
    if state["config_errors"]:
        return ", ".join(state["config_errors"])
    if state["doubt"]:
        return state["doubt"] + "."
    if (
        not state["head_oid"]
        or not state["head_oid"].strip("0")
        or (
            not state["line_oid"]
            and state.get("line_source")
            not in {"no_remote", "line_unpublished", "unreadable"}
        )
    ):
        if why := _damaged(repo, state["branch"] or ""):
            return why.said
        return "parity_line_missing or unknown HEAD. Inspect with harness radar."
    if state["branch"] is None:
        return "Detached root. Select the integration branch first."
    if moved := _changed_refs(state):
        return moved
    for issue in state["issues"]:
        if issue["code"] in ("parity_scan_failed", "parity_line_missing"):
            if issue["message"] == "leak_git_failed":
                return _unreadable(repo).said
            return (
                "Cannot verify the root or its cached line:"
                f" {issue['message'].rstrip('.')}. Run `{issue['next_command']}`."
            )
    if not parity.checkout_idle(repo):
        return (
            "Git operation in progress or hidden index entries. Resolve them and retry."
        )
    dirty = _root_dirty(state)
    if any(entry["code"][0] not in (" ", "?") for entry in dirty.values()):
        return "Root index has staged changes. Retry after they are committed."
    if state["behind"] and state["ahead"]:
        return "Root diverged from its cached line. Resolve the divergence and retry."
    return ""


type Edit = tuple[str, int, bytes]
type Edits = tuple[dict[str, Edit], set[str]]


def _peer_file(repo: Path, rel: str, code: str) -> Edit:
    path = repo / rel
    try:
        info = path.lstat()
    except FileNotFoundError:
        return code, 0, b""
    mode = info.st_mode
    if stat.S_ISLNK(mode):
        data = os.fsencode(os.readlink(path))
    elif stat.S_ISREG(mode):
        data = file_tree.read(path, info, digest=True)
    else:
        data = str(file_tree.key(info)).encode()
    return code, mode, data


def _peer_edits(repo: Path) -> Edits:
    """Capture status, type and content, without descending into ignored build directories."""
    entries: dict[str, Edit] = {}
    ignored: set[str] = set()
    for name, status in parity.dirty_entries(repo, ignored=True):
        if status == "!!" and name.endswith("/"):
            ignored.add(name.rstrip("/"))
        else:
            # An ignore rule may change. The peer's file must not.
            code = "??" if status == "!!" else status
            entries[name] = _peer_file(repo, name, code)
    return entries, ignored


def _disturbed(repo: Path, before: Edits) -> dict[str, Edit]:
    """The edits that are not as they were before, and as they are now."""
    prior, hidden = before
    current, ignored = _peer_edits(repo)
    changed: dict[str, Edit] = {}
    for name, entry in prior.items():
        now = current.pop(name, None)
        if (
            now is None
            and entry[0] == "??"
            and any(str(p) in ignored for p in Path(name).parents)
        ):
            now = _peer_file(repo, name, "??")
        if now != entry:
            changed[name] = now or ("", 0, b"")
    for name, entry in current.items():
        if entry[0] != "??" or not any(str(p) in hidden for p in Path(name).parents):
            changed[name] = entry
    return changed


def _preserved(repo: Path, before: Edits) -> bool:
    return not _disturbed(repo, before)


def _contains(repo: Path, at: str, commit: str, seconds: float = 15) -> bool | None:
    """Whether the first commit holds the second. None is "Git did not say"."""
    if at == commit:
        return True
    asked = ["merge-base", "--is-ancestor", commit, at]
    said = _run_git(repo, asked, timeout=seconds).returncode
    # One is Git's no. Any other status is a question it could not answer.
    return said == 0 if said in (0, 1) else None


def _root_holds(repo: Path, tip: str, *, within: float = 0) -> tuple[bool | None, str]:
    """Whether the root holds this commit, and the commit it is at. Asked twice for an answer.

    `within` is for whoever cannot wait: both questions together get so many seconds, once.
    """
    asked = ["rev-parse", "--verify", "HEAD^{commit}"]
    end = time.monotonic() + within

    def seconds() -> float:
        return max(0.1, end - time.monotonic()) if within else 15

    for _ in range(1 if within else 2):
        try:
            at = _run_git(repo, asked, timeout=seconds()).stdout.strip()
            if at and (held := _contains(repo, at, tip, seconds())) is not None:
                return held, at
        except OSError, subprocess.SubprocessError:
            continue
    return None, ""


def _counting(
    repo: Path, head: str, rows: Sequence[landings.Landing], work_id: str = ""
) -> landings.Landing | None:
    """`landings.counting`, with a refusal where nobody can tell which result is meant."""
    try:
        return landings.counting(repo, head, rows, work_id)
    except landings.SeveralResults as exc:
        raise Refused(
            exc.code,
            f"{exc.landing.source} ({exc.landing.source_oid[:12]}) was landed as"
            f" {' and as '.join(x[:12] for x in exc.commits)}, and the root holds them on"
            " two sides of a merge. Nothing says which one is meant, so nothing was"
            f" changed. {_in(repo, 'log', '--no-walk', *exc.commits)} shows them.",
        ) from None


def _beside(repo: Path, state: dict[str, Any], tip: str, before: Edits) -> list[str]:
    """What a fast-forward to `tip` alone would not have left behind."""
    said: list[str] = []
    if (
        state["line_oid"]
        and parity.read(repo, "rev-parse", state["line"]).decode().strip()
        != state["line_oid"]
    ):
        said.append(f"{state['line']} moved during the fast-forward.")
    if not parity.checkout_idle(repo):
        said.append("A Git operation is in progress in the root, or it hides edits.")
    changed = _disturbed(repo, before)
    # Git moves a submodule's pointer and leaves its files, and keeps the folder of one
    # that is removed. An edit inside a submodule looks the same: the commits tell.
    folders = {
        name.rstrip("/"): name
        for name, (code, mode, _) in changed.items()
        if stat.S_ISDIR(mode) and code in (" M", "??")
    }
    landed = (
        parity.read(
            repo,
            "--literal-pathspecs",
            "diff-tree",
            "-r",
            "--no-renames",
            _EVERY,
            "--name-only",
            "-z",
            state["head_oid"],
            tip,
            "--",
            *folders,
        )
        if folders
        else b""
    )
    modules = sorted(folders.keys() & {os.fsdecode(p) for p in landed.split(b"\0")})
    codes = {folder: changed.pop(folders[folder])[0] for folder in modules}
    if moved := [folder for folder in modules if codes[folder] == " M"]:
        said.append(_update(repo, moved))
    if kept := [folder for folder in modules if codes[folder] == "??"]:
        said.append(
            f"The commit removes the submodule {_named(kept)}, and Git keeps its folder."
            " Delete the folder when nothing in it is needed."
        )
    if changed:
        said.append(
            f"A Git hook or somebody else changed {_named(sorted(changed))} in the root"
            " meanwhile. Inspect with checkout-audit."
        )
    return said


def submodule_update(repo: Path, paths: Sequence[str]) -> str:
    """The command that puts these submodules where this checkout names them."""
    named = parity.submodules(repo, paths)
    # Git asks the remote for a commit that is on no branch, even where it is here.
    here = all(named.values()) and not _lacking(repo, named, None)
    how = ("--no-fetch", "--recursive") if here else ("--recursive",)
    return shlex.join(
        ["git", "-C", str(repo), "submodule", "update", *how, "--", *paths]
    )


def _update(repo: Path, paths: list[str]) -> str:
    return (
        f"The commit names another version of the submodule {_named(paths)}, and a"
        " landing leaves its files as they are."
        f" Run `{submodule_update(repo, paths)}`."
    )


class Apart(NamedTuple):
    """A submodule that does not stand where the commit above it names it."""

    above: Path
    path: str
    # Somebody has staged another commit for it. Then what is checked out can fit that.
    staged: bool


def _apart(repo: Path, named: dict[str, str]) -> Iterator[Apart]:
    """Compare the submodules in here with a commit, and so on with those that are in them.

    No diff is asked. One compares what is checked out with the index, and either can be
    behind the commit together with the other, or be left out by a setting. Of what is not
    checked out nobody uses anything.
    """
    index = parity.submodules(repo, named)
    for path, commit in named.items():
        at = repo / path
        if index.get(path) != commit:
            yield Apart(repo, path, True)
        elif os.path.lexists(at / ".git"):
            head = _run_git(at, ["rev-parse", "--verify", "HEAD^{commit}"])
            if head.stdout.strip() != commit:
                yield Apart(repo, path, False)
            elif inner := _inner(at, commit):
                yield from _apart(at, inner)


def _stale(repo: Path, landing: landings.Landing) -> str:
    """Why the submodules that a landing moved do not stand where the root names them now."""
    onto = landing.onto or landing.commit + "^"
    moved = parity.read(repo, "diff-tree", "-r", *_RAW, onto, landing.commit, "--")
    links = [path for path, oid in _links(os.fsdecode(moved)).items() if oid]
    # A later landing can have moved one on, or removed it.
    named = parity.submodules(repo, links, "HEAD")
    apart = list(_apart(repo, named))
    for above, path, staged in apart:
        if staged:
            show = _in(above, "diff", "--cached", _EVERY, "--", path)
            return (
                f"HEAD names another commit for the submodule {path!r} than the index of"
                f" {str(above)!r}: somebody has staged that, and {show} shows it. Commit it"
                " or take it back. Then run the same landing again."
            )
    ends = [x.above / x.path for x in apart]
    old = sorted(p for p in named if any(e.is_relative_to(repo / p) for e in ends))
    return _update(repo, old) if old else ""


class Lacking(NamedTuple):
    """A commit of a submodule that the root is about to name and does not have."""

    path: str
    commit: str
    # The root's checkout of the submodule, and the one it is in. None: nobody here has it.
    here: Path
    source: Path | None


def _has(checkout: Path, commit: str) -> bool:
    # Without its own `.git` Git would answer for the repository above.
    asked = ["cat-file", "-e", commit + "^{commit}"]
    return (
        os.path.lexists(checkout / ".git") and not _run_git(checkout, asked).returncode
    )


def _inner(checkout: Path, commit: str) -> dict[str, str]:
    """The submodules that this commit names, each with its own commit."""
    tree = os.fsdecode(parity.read(checkout, "ls-tree", "-r", "-z", commit))
    return {
        name: about.split()[2]
        for about, _, name in (x.partition("\t") for x in tree.split("\0"))
        if about.startswith("160000 ")
    }


def _lacking(
    repo: Path, links: dict[str, str], source: Path | None, above: str = ""
) -> list[Lacking]:
    """What a task has committed in a submodule can be in its own checkout alone.

    A linked checkout keeps a store of its own for each submodule. So the root would name
    a commit that nobody else has.
    """
    found: list[Lacking] = []
    for path, commit in links.items():
        here, there = repo / path, source / path if source else None
        at = next((x for x in (here, there) if x and _has(x, commit)), None)
        if at and not os.path.lexists(here / ".git"):
            # The root does not use it. The source stays for the commits that are in it.
            continue
        if at != here:
            found.append(Lacking(above + path, commit, here, at))
        if at:
            found += _lacking(here, _inner(at, commit), there, f"{above}{path}/")
    return found


def stores(folders: Sequence[Path], path: str) -> Iterator[Path]:
    """Where Git can be asked about this submodule: each checkout has a store of its own for it.

    Git keeps the store of one that is not checked out any more. Inside such a store it
    keeps those of the submodules in it, and does not read them while their folder is gone.
    """
    names = ("config", "-z", "--blob", ":.gitmodules", "--get-regexp", r"\.path$")
    where = ("rev-parse", "--path-format=absolute", "--git-path")
    for folder in folders:
        if os.path.lexists(folder / path / ".git"):
            yield folder / path
            continue
        try:
            listed = os.fsdecode(parity.read(folder, *names)).split("\0")
            asked = (entry.partition("\n") for entry in listed)
            if name := next((name for name, _, at in asked if at == path), ""):
                name = name.removeprefix("submodule.").removesuffix(".path")
                kept = os.fsdecode(parity.read(folder, *where, f"modules/{name}"))
                if (store := Path(kept.rstrip("\n"))).is_dir():
                    yield store
        except HarnessError:
            continue


def pushed(
    stores: Iterable[Path], commit: str, broken: dict[str, parity.Way]
) -> bool | None:
    """Whether a remote branch has this commit of a submodule, as far as is known here.

    It asks no remote. A push from one checkout is not known in the others, so any store
    can answer. None where the commit is in none of them, or where a remote branch that
    nobody can read could have it: `broken` gets those, with what to do.
    """
    asked = ("for-each-ref", "--count=1", "--format=%(refname)", "--contains", commit)
    known: bool | None = None
    left: dict[str, parity.Way] = {}
    for store in stores:
        shut: dict[str, parity.Way] = {}
        try:
            if parity.read(store, *asked, "refs/remotes"):
                return True
            refs, _ = parity.ref_inventory(store, broken=shut, decides=True)
        except HarnessError:
            continue
        left |= {
            ref: way
            for ref, way in shut.items()
            if ref == damaged_names.REST or ref.startswith(parity.REMOTE)
        }
        # Without any remote branch there is nobody to push it for.
        alone = not any(ref.startswith(parity.REMOTE) for ref in refs)
        known = alone and known is not False
    broken |= left
    return None if left else known


_BROUGHT: Final = "refs/harness/landing/"


def _bring(lacking: Lacking) -> str:
    """Fetch a commit into the root's checkout of a submodule: objects and a name for them, no branch and no file.

    Without a name Git could lose it again at once (`git_packs`), or throw it away before it is checked out there.
    """
    fetch = ["fetch", "--quiet", "--no-tags", "--no-write-fetch-head"]
    fetch += ["--no-auto-maintenance", "--recurse-submodules=no"]
    name = f"+{lacking.commit}:{_BROUGHT}{lacking.commit}"
    done = _run_git(
        lacking.here,
        [*fetch, str(lacking.source), name],
        timeout=60,
        protocol="file",
    )
    if done.returncode == 0 and _has(lacking.here, lacking.commit):
        _forget_earlier(lacking.here, lacking.commit)
        return ""
    told = re.search(r"^(?:error|fatal): (.+?)\.?$", done.stderr, re.MULTILINE)
    reason = f": {told[1][:500]}" if told else ""
    way = _in(lacking.here, "fetch", str(lacking.source), name)
    return (
        f"Commit {lacking.commit[:12]} of the submodule {lacking.path!r} is in"
        f" {str(lacking.source)!r} alone, and Git could not bring it into the root's"
        f" checkout of it{reason}. Nothing was changed. Run {way}, then the same landing"
        " again."
    )


def _forget_earlier(checkout: Path, commit: str) -> None:
    """The names of earlier landings that this commit has in its history. So one stays for each line, and not one for
    each landing."""
    asked = ("for-each-ref", f"--merged={commit}", "--format=delete %(refname)")
    # A name too many hurts nobody. The commit is here, and that is what the landing needs.
    with contextlib.suppress(HarnessError):
        found = os.fsdecode(parity.read(checkout, *asked, _BROUGHT)).splitlines()
        if earlier := "".join(f"{x}\n" for x in found if not x.endswith(commit)):
            parity.read(checkout, "update-ref", "--stdin", data=earlier.encode())


def _left_behind(repo: Path, tip: str, before: Edits) -> str:
    """What a refused fast-forward left in the root, and how that is undone.

    Git writes the files and the index first, and the branch last.
    """
    changed = _disturbed(repo, before)
    if not changed:
        return "The root is as it was."
    others = parity.read(
        repo,
        *("diff", "--cached", "--no-renames", _EVERY, "--name-only", "-z", tip, "--"),
    ).split(b"\0")
    # Staged, and as the commit has it. Nothing was staged before.
    staged = sorted(
        name
        for name, (code, _, _) in changed.items()
        if code[:1] not in ("", " ", "?") and os.fsencode(name) not in others
    )
    said: list[str] = []
    if staged:
        # It takes back exactly this step, and refuses where one was edited since.
        undo = _in(repo, "read-tree", "-m", "-u", tip, "HEAD")
        said.append(
            f"Git had written the files before that, and they are staged:"
            f" {_named(staged)}. Remove the cause, undo that with {undo} and run the"
            " same landing again."
        )
    if rest := sorted(changed.keys() - set(staged)):
        said.append(
            f"Not as before either: {_named(rest)}. Look at them with checkout-audit."
        )
    return " ".join(said)


def _advance(
    repo: Path,
    state: dict[str, Any],
    tip: str,
    before: Edits,
    begun: Callable[[Move], object] | None = None,
    landing: landings.Landing | None = None,
    source: str = "",
) -> tuple[bool | None, str]:
    """One final ref and edit check followed by one non-forcing root update.

    Whether the root holds `tip` now, and what there is to say about it. Where it does
    not, that is the refusal. Where it does, it is what else changed: nothing after
    the root has moved can turn the answer into a refusal. None is neither: Git could
    not say where the root is, and how the merge ended is no answer to that.

    Nothing else in here moves a root, so `begun` is told of every move before it is made.
    """
    if error := _root_error(repo, state):
        return False, error
    refs = ["HEAD"] + ([state["line"]] if state["line_oid"] else [])
    expected = [state["head_oid"]] + ([state["line_oid"]] if state["line_oid"] else [])
    if parity.read(
        repo, "rev-parse", *refs
    ).decode().splitlines() != expected or not _preserved(repo, before):
        return False, "Root edits or cached line changed before apply. Retry."
    if tip == state["head_oid"]:
        return True, ""
    said: list[str] = []
    reason = ""
    if begun:
        begun(Move(repo, state["repo"], state["head_oid"], tip, landing, source))
    try:
        merge = _run_git(
            repo, ["merge", "--ff-only", "--no-overwrite-ignore", tip], timeout=60
        )
        merged = merge.returncode == 0
        told = re.search(r"^(?:error|fatal): (.+?)\.?$", merge.stderr, re.MULTILINE)
        reason = f": {told[1][:500]}" if told else ""
    except subprocess.TimeoutExpired:
        merged = False
        said.append("Git was stopped after 60 seconds.")
    holds, head = _root_holds(repo, tip)
    if holds is None:
        at = ["git", "-C", str(repo)]
        look = shlex.join([*at, "branch", "--contains", tip])
        said.append(
            f"The root may have moved to commit {tip}, and Git could not say. `{look}`"
            f" shows whether {state['branch']} holds it: if it is listed, do not apply it"
            " again. HEAD of the root can stand somewhere else, and then has to be put"
            f" back first: `{shlex.join([*at, 'status'])}` shows where."
        )
        return None, " ".join(said)
    if not holds and (merged or head != state["head_oid"]):
        said.append(
            f"Somebody else moved the root to {head[:12]} meanwhile, which does not"
            " hold the commit. Inspect with checkout-audit."
        )
        return False, " ".join(said)
    if not holds:
        said.append(f"Git refused the fast-forward{reason}.")
        try:
            said.append(_left_behind(repo, tip, before))
        except HarnessError, OSError, UnicodeError, subprocess.SubprocessError:
            said.append("What it left could not be read. Inspect with checkout-audit.")
        return False, " ".join(said)
    if said:
        # The hooks of a merge run after the root has moved.
        said.append("A Git hook may still be running.")
    if head != tip:
        said.append(f"The root has moved on to {head[:12]}, which holds it.")
    try:
        said += _beside(repo, state, tip, before)
    except (HarnessError, OSError, UnicodeError, subprocess.SubprocessError) as exc:
        said.append(
            f"The root could not be checked afterwards ({_reason(exc)})."
            " Inspect with checkout-audit."
        )
    return True, " ".join(said)


def _unknown(state: dict[str, Any], said: str) -> dict[str, Any]:
    """The report where nobody can tell whether the root moved. `applied` is neither."""
    return {
        **_result(state, "APPLY_UNKNOWN", said),
        "applied": None,
        # What it was before is no base for a push.
        "push_command": "",
    }


def _reason(exc: Exception) -> str:
    if isinstance(exc, parity.Damaged):
        return str(exc.way)
    return exc.code if isinstance(exc, HarnessError) else type(exc).__name__


def _catch_up(
    repo: Path,
    state: dict[str, Any],
    begun: Callable[[Move], object] | None = None,
    source: str = "",
) -> tuple[bool | None, str]:
    """Bring a root that is behind to its cached line. Its answer is `_advance`'s."""
    if state["behind"] and (error := _overlap(repo, state)):
        return False, error
    tip = state["line_oid"] if state["behind"] else state["head_oid"]
    return _advance(repo, state, tip, _peer_edits(repo), begun, source=source)


@_answers
@workspace_policy.reader_scope()
def fast_forward(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo_rel: str = "",
    begun: Callable[[Move], object] | None = None,
) -> dict[str, Any]:
    try:
        workspace = _workspace(workspace)
        repo, _ = _resolve_target_repo(config, workspace, repo_rel)
        state = _state(config, workspace, repo)
    except parity.UnsafeCheckout as exc:
        return unsafe_result(exc)
    moved = False
    error = _root_error(repo, state) or (
        "Root ahead. Fast-forward is unavailable."
        if state["line_oid"] and state["ahead"]
        else ""
    )
    if not error:
        holds, error = _catch_up(repo, state, begun)
        if holds is None:
            return _unknown(state, error)
        moved = holds and bool(state["behind"])
    after = _state(config, workspace, repo)
    error = error or _changed_refs(after)
    return _result(
        after,
        "BLOCKED"
        if error and not moved
        else "LINE_UNPUBLISHED"
        if state.get("line_source") == "line_unpublished"
        else "NO_REMOTE_LINE"
        if not state["line_oid"]
        else "FAST_FORWARDED"
        if state["behind"]
        else "UP_TO_DATE",
        error,
    )


def _spellings(
    config: paths.HarnessPaths,
    ws: Path,
    repo: Path,
    source: str,
    branch: str,
    checkout: Path | None,
) -> list[str]:
    """Every way to name this source, also once its branch and its folders are gone."""
    names = {source}
    if branch:
        names.update((branch, "refs/heads/" + branch))
    if checkout:
        names.add(str(checkout))
        if (
            ws != repo
            and checkout.name == repo.name
            and parity.task_folder(checkout.parent, config)
        ):
            names.add(str(checkout.parent))
    return sorted(names)


def _records(config: paths.HarnessPaths, ws: Path, repo_key: str) -> landings.Records:
    with radar.open_db(config, ws) as db:
        if db is None:
            return landings.Records()
        return landings.read(db, [repo_key])[repo_key]


def _line_of(
    repo: Path,
    records: landings.Records,
    tip: str,
    at: str,
    names: Collection[str],
    identity: str,
    last: landings.Landing | None = None,
) -> list[landings.Landing]:
    """Every landing that this source goes on from, while `at` holds it, the latest first.

    A branch is known by its identity. Where one has none, the names have to do. `last`
    is known to be one of them, whatever it was called.
    """
    rows = [
        x
        for x in records.begun
        if x == last
        or (
            x.identity == identity
            if x.identity and identity
            else not set(names).isdisjoint(x.names)
        )
    ]
    own = parity.reached(repo, tip, {x.source_oid for x in rows})
    rows = [x for x in rows if x.source_oid in own]
    held = parity.reached(repo, at, {x.commit for x in rows})
    # One result can have several rows, for example each for another item.
    one = {x.commit: x for x in reversed(rows) if x.commit in held}
    return list(reversed(one.values()))


def _write_down(
    config: paths.HarnessPaths,
    ws: Path,
    repo_key: str,
    landing: landings.Landing,
    records: landings.Records,
    state: dict[str, Any],
) -> None:
    """Record an attempt before the root moves, and forget those nobody comes back to."""
    old = landings.surplus(records)
    there = {b["branch"] for b in state["branches"]}
    old = [x for x in old if x.branch not in there and not _is_there(x.checkout)]
    old = [x for x in old if x.source_oid != landing.source_oid]
    waiting = _waiting(config, ws, {x.work_id for x in old if x.work_id})
    with radar.open_db(config, ws, write=True) as db:
        landings.remember(db, repo_key, landing)
        if old or records.damaged:
            gone = [x for x in old if x.work_id not in waiting]
            landings.drop(db, repo_key, gone)


def _waiting(config: paths.HarnessPaths, ws: Path, asked: set[str]) -> set[str]:
    """Which of these items are not closed. All of them where nobody can tell."""
    if not asked:
        return set()
    try:
        with work.open_db(config, ws) as db:
            if db is None:
                return asked
            rows = db.execute(
                "SELECT id,status FROM work_items"
                " WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(asked)),),
            ).fetchall()
    except HarnessError, sqlite3.Error, OSError:
        return asked
    return {str(row["id"]) for row in rows if not work.is_closed(dict(row))}


def _item_id(config: paths.HarnessPaths, ws: Path, named: str) -> str:
    """The item behind the ID or the ticket that was typed. As typed where there is none."""
    if not named:
        return ""
    try:
        with work.open_db(config, ws) as db:
            row = (
                db
                and db.execute(
                    "SELECT id FROM work_items WHERE id=?1 OR colophon_key=?1"
                    " ORDER BY id=?1 DESC, updated_at DESC LIMIT 1",
                    (named,),
                ).fetchone()
            )
    except HarnessError, sqlite3.Error, OSError:
        return named
    return str(row["id"]) if row else named


def _is_there(checkout: str) -> bool:
    return bool(checkout) and os.path.lexists(checkout)


# A commit named by its own ID, and not by something that can mean another one later.
_ID = re.compile(r"[0-9a-f]{7,64}")
# Git's own sentence in the message of a revert, and for a merge the side that stayed.
_REVERTS = re.compile(
    r"^This reverts commit ([0-9a-f]{7,64})"
    r"(?:,\s+reversing\s+changes\s+made\s+to\s+([0-9a-f]{7,64}))?",
    re.MULTILINE,
)


# And in the message of a commit that was picked with -x.
_PICKED = re.compile(r"^\(cherry picked from commit ([0-9a-f]{7,64})\)", re.MULTILINE)


def _taken_back(repo: Path, at: str, rows: Sequence[landings.Landing], tip: str) -> str:
    """The sentence for what later commits took back of these landings. Empty where none did.

    `at` still holds the commits, so Git and a second try both take them for landed. `rows`
    are the landings of one source, the latest first, and one call reads all that came
    since the first of them. `tip` is the source as it is now: what it holds it has seen.
    """
    if not rows or (not rows[1:] and at == rows[0].commit):
        return ""
    began = rows[-1]
    since = began.onto or began.commit + "^@"
    parents: dict[str, list[str]] = {}
    messages: dict[str, str] = {}
    try:
        raw = parity.read(
            repo,
            *("rev-list", "--topo-order", "--no-commit-header"),
            *("--format=%H %P%n%B%x00", at, tip, "--not", since, "--"),
        )
        for entry in raw.decode(errors="replace").split("\0\n")[:-1]:
            ids, _, message = entry.partition("\n")
            commit, *above = ids.split()
            parents[commit], messages[commit] = above, message
        # Of an older record only its own commit counts, so what is below it changes nothing.
        before = [began.onto] if began.onto else []
        for commit in parity.overlooked(repo, parents, before):
            del parents[commit], messages[commit]
    except HarnessError:
        return (
            "Git could not say whether a later commit took back what was landed as"
            f" {rows[0].commit[:12]}."
        )
    names = sorted(parents)

    def reach(start: str, found: set[str]) -> set[str]:
        """Add what this commit holds, and answer what of it was not in there before."""
        new: set[str] = set()
        ahead = [start]
        while ahead:
            if (commit := ahead.pop()) in parents and commit not in found:
                found.add(commit)
                new.add(commit)
                ahead += parents[commit]
        return new

    def full(name: str) -> str:
        first = bisect.bisect_left(names, name)
        found = names[first] if first < len(names) else ""
        return found if found.startswith(name) else ""

    # Which landing brought in which commits. The root only grew from one to the next.
    landed: dict[str, landings.Landing] = {}
    held: set[str] = set()
    for row in reversed(rows):
        reach(row.onto, held)
        new = reach(row.commit, held)
        landed |= dict.fromkeys(new if row.onto else new & {row.commit}, row)
    seen = reach(tip, set())
    # The newest first: what a later commit undid neither takes back nor brings in. The
    # source has the change still, so to pick it there again brings nothing in.
    undone: dict[str, str] = {}
    again: set[str] = set()
    for commit, message in messages.items():
        if commit in seen or commit in undone or commit in landed:
            continue
        picked = map(full, _PICKED.findall(message))
        again.update(x for x in picked if x not in undone)
        for name, side in _REVERTS.findall(message):
            one = full(name)
            gone = {one}
            if side:
                gone = reach(one, reach(full(side), set()))
            undone |= {x: commit for x in gone if x not in undone and x not in again}
    lost = [x for x in reversed(parents) if x in landed and x in undone]
    if not lost:
        return ""
    took = {undone[x] for x in lost}
    by = [commit for commit in parents if commit in took]
    # All of one landing, or a part of it, or of several.
    first = landed[lost[0]]
    one = all(landed[x] is first for x in lost)
    whole = (
        one
        and bool(first.onto)
        and set(lost) >= {x for x, row in landed.items() if row is first}
    )
    what = "" if whole else f"{_few([x[:12] for x in lost])} of "
    # Exactly these commits. To revert the revert would bring in what else it took back.
    alone = [x for x in lost if len(parents[x]) < 2]
    merges = [x[:12] for x in lost if len(parents[x]) > 1]
    range_ = whole and not merges and lost[5:]
    pick = [f"{first.onto}..{first.commit}"] if range_ else alone
    way = shlex.join(["git", "cherry-pick", "-x", "--keep-redundant-commits", *pick])
    said = (
        f"Commit{'s' if by[1:] else ''} {_few([x[:12] for x in by])} took back {what}what"
        f" this source landed{f' as {first.commit[:12]}' if one else ''}."
        " Landing the source does not bring that in again. For that, make a checkout from"
        f" the root and{f' run `{way}` in it, or' if alone else ''} write the change anew"
        " there, and land that."
    )
    if merges:
        said += (
            f" {_few(merges)} merged something: what it changed itself is written anew."
        )
    return said


def interrupted(move: Move) -> dict[str, Any]:
    """How the root stands after an interruption, beside what was about to happen.

    It is read now. Whether the root holds the commit, whether it moved, and who moved it
    are three questions, and Git answers the first two. None is no answer. `later` says
    that the name of the source has gone on without this landing.
    """
    holds, at = _root_holds(move.repo, move.after)
    landing = move.landing
    said: dict[str, Any] = {
        "applied": holds,
        "landed_sha": move.after if holds and landing else "",
        "root_moved": at != move.before if at else None,
        "root_before": move.before,
        "root_intended": move.after,
        "root_at": at,
        "later": "",
    }
    if not landing:
        return said
    try:
        now = _resolve_source(move.repo, landing.source)[0]
    except HarnessError, OSError, subprocess.SubprocessError:
        # The landing had removed it by then.
        return said
    if now != landing.source_oid:
        said["later"] = (
            f"{landing.source} is at another commit since, {now[:12]}, which is not in"
            " this landing."
        )
    return said


def _why_kept(repo: Path, report: dict[str, Any]) -> str:
    """The first thing that kept a source, and the way on."""
    kept = [*report["skipped_worktrees"], *report["skipped_branches"]]
    if not kept:
        for issue in report["issues"]:
            return (
                f"{parity.describe(issue, full=True)}. Run `{issue['next_command']}`."
            )
        return "Inspect with checkout-audit."
    row = kept[0]
    # It can be the checkout of another repository in the same task folder.
    repo = repo if row["repo"] == repo.name else repo.parent / row["repo"]
    where, reason = row.get("path") or row["branch"], row["skip_reason"]
    if row.get("locked"):
        unlock = shlex.join(["git", "-C", str(repo), "worktree", "unlock", where])
        return f"{where!r} is locked. Unlock it with `{unlock}`."
    if row["protected"]:
        return f"{where!r} is on a protected branch. Land it with --keep."
    if row["owners"]:
        return f"{where!r} is claimed by {', '.join(row['owners'])}."
    if reason == "dirty_or_current_worktree":
        return (
            f"{where!r} is the folder this command runs in, or the one it was given as"
            " its workspace."
            if row["clean"]
            else f"{where!r} has uncommitted changes."
        )
    if row.get("retained_paths"):
        return f"{where!r} holds files outside Git: {_named(row['retained_paths'])}."
    if reason == "holds_submodules":
        return (
            f"{where!r} has submodules with stores of their own, and commits can be there"
            " that are nowhere else. Push those, and remove it yourself."
        )
    if reason == "busy_worktree":
        return f"{where!r} has a Git operation in progress."
    if reason == "source_advanced":
        return f"{where!r} was changed meanwhile."
    if reason in ("replaced", "unrecorded"):
        return f"{where!r} is not the one that was there when this landing began."
    if reason == "unlogged":
        return (
            f"Git keeps no log of the branch {where!r}, so nobody can tell if it is the"
            " one that was there when this landing began."
        )
    return f"{where!r} cannot be judged ({reason})."


def _went_on(landing: landings.Landing, source: dict[str, Any]) -> str:
    """The branch that was landed is at another commit now, so it is not finished with it."""
    return (
        f"The source is still here: {source['branch']!r} is at another commit now, which"
        " is not in this landing. To finish this one without it, name its own commit"
        f" {landing.source_oid} as the source, with --keep."
    )


def _left_over(
    config: paths.HarnessPaths,
    ws: Path,
    repo: Path,
    repo_key: str,
    state: dict[str, Any],
    landing: landings.Landing,
) -> str:
    """What is still there of a landed source, and what removes it. Empty where nothing is.

    Another try does not: by then somebody else can work in what goes by these names.
    """
    unread = "Review it with checkout-audit."
    source = [
        b
        for b in state["branches"]
        if b["branch"] == landing.branch and b["oid"] == landing.source_oid
    ]
    if source:
        place = source[0]["path"] or ""
        what = f"the checkout {place!r} and " if _is_there(place) else ""
        what = f"Still here: {what}the branch {landing.branch!r}."
        records = _records(config, ws, repo_key)
        found = landed_sources.look(
            state, source, records, state["regenerable_dirs"], ws
        )
        if not found or not found[0].command:
            return f"{what} {found[0].why if found else unread}"
        more = f" (now {_named(found[0].ignored)})" if found[0].ignored else ""
        goes = f", with whatever Git ignores in there by then{more}" if place else ""
        return f"{what} If nobody uses it, `{found[0].command}` removes it{goes}."
    folder = Path(landing.checkout).parent if landing.checkout and ws != repo else None
    if folder and folder.is_dir() and parity.task_folder(folder, config):
        return f"Still here: the task folder {str(folder)!r}. {unread}"
    return ""


def _clean_up(
    config: paths.HarnessPaths,
    here: Path,
    ws: Path,
    repo: Path,
    unit: parity.UnitRefs,
    state: dict[str, Any],
    edits: Edits,
    landing: landings.Landing,
    things: Mapping[str, gc.Thing],
    warnings: list[str],
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Remove a source right after its landing, and say what is left of it.

    `here` is the folder that the caller named. It stays, whatever it is.
    """
    branch = landing.branch
    checkout = Path(landing.checkout) if landing.checkout else None
    report = gc.cleanup_worktrees_and_branches(
        here,
        config=config,
        include_worktrees=checkout is not None,
        include_branches=True,
        apply=True,
        only_repo=repo,
        only_worktree=checkout,
        only_branch=branch,
        landed_branch_oid=landing.source_oid,
        landed_head_oid=state["head_oid"],
        things=things,
    )
    # What was kept is in the answer, once. The rest of the report is for the reader.
    told: dict[str, Any] = {
        **report,
        **dict.fromkeys(
            ("skipped_worktrees", "skipped_branches", "skipped_folders", "issues"), ()
        ),
    }
    warnings += gc.cleanup_details(told)
    after = _state(config, ws, repo, unit)
    kept = [*report["skipped_worktrees"], *report["skipped_branches"]]
    source = next((b for b in after["branches"] if b["branch"] == branch), None)
    if source and source["oid"] != landing.source_oid:
        return after, report, _went_on(landing, source)
    left, look = "", ""
    if source or (checkout and os.path.lexists(checkout)):
        # It was kept because something was not certain, so no command removes it now.
        left = f"The source is still here: {_why_kept(repo, report)}"
    elif kept or report["skipped_folders"]:
        # What is kept now belongs to another repository in the same task folder.
        folder = report["skipped_folders"] or [str(Path(landing.checkout).parent)]
        why = f": {_why_kept(repo, report)}" if kept else "."
        left = f"The task folder {_named(folder)} is still here{why}"
        # Finishing the landing leaves it here, so somebody has to look at it.
        look = " Review it with checkout-audit."
    if left:
        left += " Run the same landing again to finish it. That removes nothing more."
        return after, report, left + look
    if moved := _changed_refs(after):
        return after, report, moved
    if (
        after["head_oid"] != state["head_oid"]
        or after["line_oid"] != state["line_oid"]
        or not parity.checkout_idle(repo)
        or not _preserved(repo, edits)
    ):
        return after, report, "The root changed during the cleanup of the source."
    return after, report, ""


def _checkout_at(repo: Path, commit: str) -> Path | None:
    """A clean linked checkout of this very commit, to run its tests in."""
    for row in parity.worktrees(repo)[1:]:
        if row.get("HEAD") == commit:
            try:
                path = parity.checked_checkout(Path(row["worktree"]), main=repo)
                if parity.safe_checkout(path):
                    return path
            except HarnessError, OSError:
                # One that cannot be judged proves nothing.
                continue
    return None


def _things(
    config: paths.HarnessPaths,
    ws: Path,
    repo: Path,
    source: dict[str, Any] | None,
    checkout: Path | None,
) -> dict[str, gc.Thing]:
    """What a landing may remove, for each repository by its folder, as it is right now."""
    if source is None:
        return {}
    branch = source["branch"]
    there = checkout and _is_there(str(checkout))
    found = {
        str(repo): gc.Thing(
            branch,
            source["oid"],
            parity.branch_log(repo, branch),
            str(checkout or ""),
            parity.registration(checkout) if checkout and there else "",
        )
    }
    for other in gc.sharing(ws, repo, checkout, config)[1:]:
        path = cast(Path, checkout).parent / other.name
        try:
            registration = parity.registration(path)
            asked = ("rev-parse", "HEAD", "--symbolic-full-name", "HEAD")
            tip, ref = os.fsdecode(parity.read(path, *asked)).split("\n")[:2]
        except HarnessError, ValueError:
            # It cannot be compared later, so it stays.
            continue
        # A checkout on another branch has a landing of its own ahead.
        if ref == "refs/heads/" + branch:
            log = parity.branch_log(other, branch)
            found[str(other)] = gc.Thing(branch, tip, log, str(path), registration)
    return found


def _unrecorded(branch: str, published: Collection[str] = ()) -> str:
    """Why a branch stays whose commits are on the root. `published` is what they became."""
    if published:
        return (
            f"{branch} was published as {_few([x[:12] for x in published])} and not"
            " landed here, so it stays. Review it with checkout-audit."
        )
    return (
        f"No landing of {branch} is recorded here, so it stays. Review it with"
        " checkout-audit."
    )


class Finished(NamedTuple):
    """How it stands after a landing. `holds` is whether the root still has its commit."""

    holds: bool | None
    state: dict[str, Any]
    cleanup: dict[str, Any] | None
    # What is left to do before the landing is finished. Empty when nothing is.
    left: str


def _finish(
    config: paths.HarnessPaths,
    ws: Path,
    actor: radar.Actor,
    repo: Path,
    repo_key: str,
    into: str,
    state: dict[str, Any],
    landing: landings.Landing,
    warnings: list[str],
    *,
    things: Mapping[str, gc.Thing],
    applied: Sequence[landings.Landing],
    here: Path,
    edits: Edits,
    remark: str = "",
    again: bool = False,
) -> Finished:
    """Everything that follows once the root holds a landing.

    The first run and every later one do this. Only the first one removes the source:
    `things` is what it saw of it at its start, and is empty for a later one. The root is
    read again before that. `applied` are the attempts to write down as applied once it
    holds the landing, and `remark` is what the move itself had to say.
    """
    report: dict[str, Any] | None = None
    unit = parity.UnitRefs(
        source="refs/heads/" + landing.branch if landing.branch else landing.source,
        checkout=Path(landing.checkout) if landing.checkout else None,
        into=into,
    )
    left = remark
    holds: bool | None = True
    try:
        before, state = state, _state(config, ws, repo, unit)
        holds, head = _root_holds(repo, landing.commit)
        if not holds:
            return Finished(holds, state, None, _left_it(repo, landing.commit, head))
        if seen := _where_it_is(repo, state, applied):
            with radar.open_db(config, ws, write=True) as db:
                for row in seen:
                    landings.remember(db, repo_key, row, newest=not again)
        # Its migrations are on the root, whatever is left to do.
        locks.close_migration_slots(
            config,
            ws,
            actor,
            landing.revisions,
            repo_rel=repo_key,
            status="landed",
            force=True,
        )
        source = next(
            (b for b in state["branches"] if b["branch"] == landing.branch), None
        )
        if left := left or _stale(repo, landing) or _changed_refs(state):
            if things and source:
                left += " The source was not removed. Then run the same landing again."
        elif not again and (
            state["head_oid"] != landing.commit
            or state["line_oid"] != before["line_oid"]
            or not parity.checkout_idle(repo)
            or not _preserved(repo, edits)
        ):
            left = (
                "The root or its line changed after that. Inspect with checkout-audit."
            )
        elif things and source and source["oid"] != landing.source_oid:
            left = _went_on(landing, source)
        elif things and not (left := _root_error(repo, state)):
            state, report, left = _clean_up(
                *(config, here, ws, repo, unit, state, edits, landing),
                things,
                warnings,
            )
    except Exception as exc:
        # The commit is on the root. An error that left here would hide that.
        left = left or (
            f"The landing stopped after that ({_reason(exc)})."
            " Inspect with checkout-audit."
        )
    return Finished(holds, state, report, left)


def _where_it_is(
    repo: Path,
    state: dict[str, Any],
    attempts: Sequence[landings.Landing],
) -> list[landings.Landing]:
    """These attempts as applied, each with the line that its commit really went to.

    The root was just seen to hold it. An attempt names the line that it was made for. It
    can have been refused there, or the root was put on another branch before the move. If
    so, the commit is on the line that the root follows now, and the latest one says that.
    """
    now = {"line": state["line"] or "", "root_branch": state["branch"] or ""}
    got = [x for x in attempts if x.root_branch and x.root_branch == state["branch"]]
    got += [x for x in landings.went(repo, attempts) if x not in got]
    return [replace(x, applied=True) for x in got] or [
        replace(x, applied=True, **now) for x in attempts[:1]
    ]


def _left_it(
    repo: Path, commit: str, head: str, so: str = "Nothing was removed. "
) -> str:
    """Why nothing is finished where the root has lost the commit, or nobody can tell."""
    if not head:
        look = _in(repo, "branch", "--contains", commit)
        return (
            f"Git could not say whether the root still holds commit {commit}."
            f" {look} shows it. {so}Then run the same landing again."
        )
    return (
        f"The root was moved to {head[:12]} meanwhile, which does not hold commit"
        f" {commit}. {so}Look at the root with checkout-audit before you land this again."
    )


def left_since(report: Mapping[str, Any], *, waiting: bool = False) -> str:
    """Why the item of a landing is not to be closed, where the root has left the landing.

    A close judges the commit, and that one is there also when no branch holds it any
    more. So whoever closes an item for a landing asks this last, inside the write of the
    close. Others are `waiting` for that write then, so it is asked once and for three
    seconds. No answer is a reason like any other: the item stays open.
    """
    repo, commit = Path(report["path"]), report["landed_sha"]
    holds, head = _root_holds(repo, commit, within=3 if waiting else 0)
    return "" if holds else _left_it(repo, commit, head, so="")


def _again(
    config: paths.HarnessPaths,
    ws: Path,
    actor: radar.Actor,
    repo: Path,
    repo_key: str,
    into: str,
    state: dict[str, Any],
    landing: landings.Landing,
    records: landings.Records,
    *,
    item: str,
    cleanup: bool,
    here: Path,
    decide: Callable[[str], dict[str, Any]] | None,
) -> dict[str, Any]:
    """The answer for a source whose landing the root holds already: what was left is finished.

    It removes nothing. `cleanup` says that what is still there of the source is named.
    `item` is the open one that is asked about. The landing can have been for another.
    """
    decision: dict[str, Any] | None = None
    head, tip = state["head_oid"], landing.source_oid
    # What the source has seen since is not known once Git has dropped it.
    seen = tip if _has(repo, tip) else ""
    rows = (
        _line_of(repo, records, tip, head, landing.names, landing.identity)
        if seen
        else [landing]
    )
    back = _taken_back(repo, head, rows, seen or landing.onto or landing.commit)
    warnings = [back] if back else []
    # Whoever lands it without an item finishes what was begun without one.
    own = [
        x
        for x in records.begun
        if (x.source_oid, x.commit, x.work_id) == (tip, landing.commit, item)
        and not x.older
    ]
    applied = [] if any(x.applied for x in own) else own
    if item and not own:
        # It was landed for somebody else. For this item it is on the line of the root now.
        line, branch = state["line"] or "", state["branch"] or ""
        applied = [replace(landing, work_id=item, line=line, root_branch=branch)]
    done = _finish(
        *(config, ws, actor, repo, repo_key, into, state, landing, warnings),
        things={},
        applied=applied,
        here=here,
        edits=_peer_edits(repo),
        again=True,
    )
    if done.holds is None:
        return {**_unknown(done.state, done.left), "candidate_sha": landing.commit}
    if not done.holds:
        return _result(done.state, "BLOCKED", done.left)
    if cleanup:
        still = _left_over(config, ws, repo, repo_key, done.state, landing)
        warnings += [still] if still else []
    if decide:
        try:
            decision = decide(landing.commit)
        except HarnessError, subprocess.SubprocessError:
            # An item that cannot be judged is not an unfinished landing. Its close
            # reads the item again, and says why it cannot.
            decision = None
    return {
        **_result(done.state, "ALREADY_APPLIED", done.left),
        "repo": repo_key,
        "already_applied": True,
        "landed_sha": landing.commit,
        "cleanup": done.cleanup,
        "warnings": warnings,
        "completion_decision": decision,
    }


def _failed(
    config: paths.HarnessPaths,
    ws: Path,
    repo: Path,
    tree: str | None,
    files: Collection[str],
) -> str:
    """Which failed check of this content nothing has made good, and what does. Empty if there is none."""
    from harness_core import proof_plan

    # A checkout of its own keeps its runs with its repository, and the folder around keeps others.
    places = {ws: "" if repo == ws else repo.relative_to(ws).as_posix(), repo: ""}
    if not tree or not (run := receipts.failed_on(config, places, tree, files)):
        return ""
    if run["whole"]:
        return proof_plan.explain("failed_later", run, command=_BY_PATH)
    again = "harness verify --no-cache"
    return proof_plan.explain("failed_later", run, targets=run["again"], command=again)


@_answers
@workspace_policy.reader_scope()
def land_branch(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    source: str,
    *,
    into_ref: str = "",
    repo_rel: str = "",
    rechain_migrations: bool = False,
    run_tests: bool = False,
    apply: bool = False,
    cleanup: bool = True,
    check_callers: bool = False,
    require_visual: bool = False,
    require_visual_review: bool = False,
    work_id: str = "",
    require_proof: bool = False,
    require_walkthrough: bool = False,
    require_evaluator: bool = False,
    expected_environment: str = "",
    expected_frontend_sha: str = "",
    expected_backend_sha: str = "",
    expected_deployment_id: str = "",
    ruleset: leak.Ruleset | None = None,
    range_check: Callable[[Repository, str], list[leak.Hit]] | None = None,
    begun: Callable[[Move], object] | None = None,
    older: ticket_marks.MoreComments | None = None,
) -> dict[str, Any]:
    """Run deterministic pre-landing checks (and optional fast-forward of the prepared integration) for a branch/worktree.

    `begun` is told the repository, its key and the landing right before the root moves,
    or before an earlier landing is finished. Whoever is interrupted later has to know.
    """
    try:
        ws = _workspace(workspace)
        if apply and work_id.strip():
            work.acting(config, ws)
        repo, repo_key = _resolve_target_repo(config, ws, repo_rel, source)
        unit = parity.UnitRefs(source=source, into=into_ref)
        state = _state(config, ws, repo, unit)
    except parity.UnsafeCheckout as exc:
        return unsafe_result(exc)
    if moved := _changed_refs(state):
        return _result(state, "BLOCKED", moved)
    if not state["head_oid"]:
        return _result(
            state, "BLOCKED", "Root inventory incomplete. Run harness radar."
        )
    if state["config_errors"]:
        return _result(state, "BLOCKED", ", ".join(state["config_errors"]))
    if state["doubt"]:
        return _result(state, "BLOCKED", state["doubt"] + ".")

    on_ticket = functools.cache(
        functools.partial(work.look_for, config, ws, older=older)
    )

    def judged(commit: str) -> dict[str, Any]:
        """Whether the item could be closed by this commit, before any deployment."""
        decision = work.evaluate_completion_decision(
            config,
            ws,
            actor,
            work_id=work_id.strip(),
            landed={repo_key: commit},
            lands_on={repo_key: state["line"]} if state["line"] else None,
            before_deployment=True,
            require_proof=require_proof,
            require_walkthrough=require_walkthrough,
            require_evaluator=require_evaluator,
            expected_environment=expected_environment,
            expected_frontend_sha=expected_frontend_sha,
            expected_backend_sha=expected_backend_sha,
            expected_deployment_id=expected_deployment_id,
            allow_cross_thread=True,
        )
        if decision["ok"]:
            looked = on_ticket(str(decision["work_id"]))
            work.hold_for_ticket(config, decision, *looked)
        return decision

    target_ref = into_ref or state["line"] or locks.resolve_default_base_ref(repo)
    target_sha_p = _run_git(
        repo, ["rev-parse", "--verify", "--end-of-options", target_ref + "^{commit}"]
    )
    if target_sha_p.returncode != 0:
        said = f"{repo.name} has no branch or commit {target_ref!r}."
        raise _damaged(repo, target_ref) or Refused("invalid_target", said)
    target_sha = target_sha_p.stdout.strip()
    integration_tip = state["line_oid"] if state["behind"] else state["head_oid"]
    if target_sha in (state["head_oid"], state["line_oid"]):
        target_sha = integration_tip
        if target_sha == state["head_oid"] and state["ahead"]:
            target_ref = "HEAD"
    asked = {source, os.path.abspath(source)}
    records = _records(config, ws, repo_key)
    item_id = _item_id(config, ws, work_id.strip())
    decide = judged if work_id.strip() else None

    def once_more(landing: landings.Landing) -> dict[str, Any]:
        if begun:
            begun(
                Move(
                    *(repo, repo_key, state["head_oid"], landing.commit, landing),
                    landing.source_oid,
                )
            )
        return _again(
            *(config, ws, actor, repo, repo_key, into_ref, state, landing, records),
            item=item_id if _waiting(config, ws, {item_id} - {""}) else "",
            cleanup=cleanup,
            here=workspace,
            decide=decide,
        )

    try:
        source_sha, source_label, source_wt = _resolve_source(repo, source)
    except parity.UnsafeCheckout as exc:
        return unsafe_result(exc)
    except HarnessError:
        # A checkout or a branch that a landing removed. What it became says the rest.
        gone = (
            _counting(
                *(repo, state["head_oid"]),
                # Its ID says it too, also once Git has dropped the commit.
                [x for x in records.begun if asked & {*x.names, x.source_oid}],
                item_id,
            )
            if apply
            else None
        )
        rest = gone and next(
            (b for b in state["branches"] if b["branch"] == gone.branch), None
        )
        # New commits on what is left of it were not landed. They need a name that is there.
        if gone is None or (rest and rest["oid"] != gone.source_oid):
            why = _no_source(repo, source)
            if gone and rest:
                why.said += (
                    f" Its branch {rest['branch']!r} has new commits. Land that."
                )
            raise why from None
        return once_more(gone)
    local_source = next(
        (
            b
            for b in state["branches"]
            if b["branch"] == source_label.removeprefix("refs/heads/")
            and b["oid"] == source_sha
        ),
        None,
    )
    cleanup_wt = (
        Path(local_source["path"]) if local_source and local_source["path"] else None
    )
    if source_wt and (not cleanup_wt or source_wt != cleanup_wt):
        return _result(
            state,
            "BLOCKED",
            f"Source checkout registration mismatch at {str(source_wt)!r}.",
        )
    if local_source and state.get("ref_scope"):
        # Retirement intentionally makes the spelling disappear. Recheck
        # the known names (even when absent) through the final read.
        unit = parity.UnitRefs(
            source="refs/heads/" + local_source["branch"],
            checkout=cleanup_wt,
            into=into_ref,
        )
    by_id = _ID.fullmatch(source) and source_sha.startswith(source)
    if apply:
        rows = [x for x in records.begun if x.source_oid == source_sha]
        if exact := _counting(repo, state["head_oid"], rows, item_id):
            if local_source:
                # What is still there is named as it was asked for.
                place = str(cleanup_wt or "")
                exact = replace(exact, branch=local_source["branch"], checkout=place)
            return once_more(exact)
        if not by_id and _waiting(config, ws, {item_id} - {""}):
            line = state["line"] or ""
            # An attempt says nothing of another branch: its own commit can have come to
            # the root by itself.
            own = asked | {local_source["branch"] if local_source else source}
            rows = [
                x
                for x in records.begun
                if (x.work_id, x.line) == (item_id, line)
                and (x.applied or not own.isdisjoint(x.names))
            ]
            if before := _counting(repo, state["head_oid"], rows):
                raise NameMovedOn(
                    f"Work {work_id.strip()} has a landing that is not finished: commit"
                    f" {before.source_oid[:12]} of {before.source} is on the root as"
                    f" {before.commit[:12]}. {source!r} is commit {source_sha[:12]} now,"
                    " which is not in it. Nothing was changed.",
                    repo_key,
                    before.source_oid,
                    source_sha,
                )
        # Preserve all proof diagnostics even if the cached line is unavailable.
        if state["line_oid"] and state["behind"] and into_ref == state["branch"]:
            target_sha = state["line_oid"]
        if cleanup_wt and not parity.safe_checkout(cleanup_wt):
            if cleanup:
                return _result(
                    state,
                    "BLOCKED",
                    "Source checkout is dirty or busy. Retry with --keep to apply committed changes.",
                )
            # Inspect only committed content. A live worktree is not proof of that tree.
            source_wt = None
    branch = local_source["branch"] if local_source else ""
    identity = parity.branch_identity(repo, branch) if branch else ""
    try:
        things = (
            _things(config, ws, repo, local_source, cleanup_wt)
            if apply and cleanup
            else {}
        )
    except parity.UnsafeCheckout as exc:
        return unsafe_result(exc)
    if apply and source_wt and source_wt == repo:
        return _result(
            state, "BLOCKED", "Cannot land the integration checkout onto itself."
        )
    if run_tests and by_id and not source_wt:
        # A commit has no folder of its own, and every command that is printed names one.
        source_wt = _checkout_at(repo, source_sha)

    comes = plan(
        repo,
        target_sha,
        source_sha,
        landed=records.begun,
        called=(source_label, target_ref),
    )
    earlier = _line_of(
        *(repo, records, source_sha, target_sha),
        asked | ({branch} if branch else set[str]()),
        identity,
        comes.landed,
    )
    ahead, new = len(comes.commits), len(comes.fresh)
    changed_files, predicted_tree_sha = comes.files, comes.tree
    migrations = comes.migrations
    incoming = f"{target_sha}..{source_sha}"
    back = _taken_back(repo, target_sha, earlier, source_sha)

    # Use commit objects, including intermediate revisions and their before-images.
    leak_hits: list[dict[str, Any]] = []
    absent: list[str] = []
    if range_check and ruleset is not None:
        raise HarnessError("land_conflicting_scan_policy")
    if ahead:
        try:
            repository = Repository.at(repo)
            if range_check:
                hits = range_check(repository, incoming)
            else:
                hits = WorkspaceScan(config).range_hits(
                    repository, incoming, ruleset=ruleset
                )
        except HarnessError as exc:
            if exc.code == "leak_git_failed":
                raise _git_failed(repo, exc) from None
            return _result(state, "BLOCKED", f"Leak scan incomplete ({exc.code}).")
        absent = sorted({h.path for h in hits if h.pattern_id == "scan.object_missing"})
        leak_hits = [
            {"path": h.path, "line": h.line, "col": h.col, "pattern": h.pattern_id}
            for h in hits
            if h.pattern_id != "scan.object_missing"
        ]

    # The files as the root would have them. Revisions that are chained again only in the
    # candidate are read in the source: in the tree before that they have two heads.
    left = source_sha if migrations["rechain_needed"] else predicted_tree_sha
    sensor_findings, sensor_scan_error = (
        ([], "")
        if absent
        else _scan_commit_sensors(
            ws,
            repo,
            left or source_sha,
            comes.changes,
            # Whether revisions are chained again changes nothing in a clash.
            (target_sha, predicted_tree_sha)
            if predicted_tree_sha
            else (comes.fork, source_sha),
        )
    )

    # Check or compute deterministic Tree-SHA verification receipt & review receipt.
    cached_receipt: dict[str, Any] | None = None
    review_receipt: dict[str, Any] | None = None
    verify_report: dict[str, Any] | None = None
    from harness_core import proof_plan

    verification_proof: dict[str, Any] = {}
    missing_tests_error = untested = ""
    source_tree_sha = receipts.git_tree_sha_for_commit(repo, source_sha)
    producers = work.item_producers(config, ws, work_id)
    if source_tree_sha:
        review_receipt = receipts.latest_review_receipt(
            config,
            ws,
            repo=repo_key,
            tree_sha=source_tree_sha,
            producers=producers,
        )
    belongs: set[str] = set()
    if run_tests and changed_files:
        belongs.update(
            verify.tests_in_tree(ws, repo, comes.fork, source_sha, changed_files)
        )
    asked_of = belongs.union(changed_files)
    if source_wt is not None and changed_files and parity.safe_checkout(source_wt):
        fp = receipts.compute_tree_fingerprint(source_wt, changed_files)
        if review_receipt is None:
            review_receipt = receipts.latest_review_receipt(
                config,
                source_wt,
                repo=fp.repo,
                tree_sha=fp.tree_sha,
                producers=producers,
            )
        if run_tests:
            checks = functools.partial(
                *(verify.verify_changed, config, source_wt, actor),
                run_tests=True,
                use_cache=True,
                whole_tree=True,
            )
            verify_report = checks(changed_files)
            # By itself it passes over a file that is gone, and over the settings of the source.
            if verify_report["ok"] and (
                left := belongs - receipts.tests_given(verify_report)
            ):
                verify_report = checks([*changed_files, *left])
            cached_receipt = verify_report.get("receipt")
            if verify_report["status"] == "untested" and not belongs:
                untested = _NO_TEST
            elif (
                verify_report.get("ok")
                and belongs <= receipts.tests_given(cached_receipt or {})
                and not receipts.receipt_has_executed_tests(cached_receipt or {})
            ):
                missing_tests_error = (
                    "--run-tests executed zero test steps for "
                    f"{source_label} ({source_sha[:12]})."
                )
        else:
            cached_receipt = receipts.lookup_fresh_receipt(
                config,
                source_wt,
                fingerprint=fp,
                require_tests=False,
                allow_local_steps=False,
            )
    elif run_tests and changed_files:
        # Never silently skip `--run-tests` for branch/SHA sources without a worktree!
        # Accept a fresh verified `run_tests=True` receipt covering the EXACT changed files + policy + tree SHA, or reject loudly.
        if source_tree_sha:
            expected_targets_hash = receipts.targets_hash_for(changed_files)
            cached_receipt = receipts.lookup_latest_receipt_by_tree(
                config,
                ws,
                repo=repo_key,
                tree_sha=source_tree_sha,
                targets_hash=expected_targets_hash,
                require_tests=True,
            )
            if cached_receipt is None:
                cached_receipt = receipts.source_proof(
                    config,
                    ws,
                    repo=repo_key,
                    tree_sha=source_tree_sha,
                    targets_hash=expected_targets_hash,
                    targets=changed_files,
                    diagnostic=verification_proof,
                )
        if cached_receipt is None and source_tree_sha and not belongs:
            verification_proof = {}
            untested = _NO_TEST
        elif cached_receipt is None:
            if not verification_proof:
                verification_proof = proof_plan.describe(
                    proof_plan.GIT_UNAVAILABLE,
                    targets=changed_files,
                    command="harness verify --no-cache",
                )
            gone = ("diff-tree", "-r", "--no-renames", "--diff-filter=D", "--name-only")
            if verification_proof["code"] == "failed_later":
                verification_proof["message"] = (
                    _failed(config, ws, repo, source_tree_sha, asked_of)
                    or verification_proof["message"]
                )
            elif _run_git(repo, [*gone, comes.fork, source_sha]).stdout:
                verification_proof["message"] = (
                    f"harness verify passes over a file that is gone. Run {_BY_PATH}."
                )
            elif repo != ws and verification_proof["code"] in (
                "proof_missing",
                "proof_other_targets",
            ):
                verification_proof["message"] = (
                    "A branch name cannot match the workspace receipt for this member. "
                    "Run harness land --run-tests with the path to the clean task checkout "
                    "as the source and keep the same --repo selection. "
                    "That run uses the container's mappings for this member."
                )
            missing_tests_error = (
                "--run-tests requires a worktree path or a fresh passing Tree-SHA receipt "
                f"with executed tests covering {len(changed_files)} changed file(s) for "
                f"{source_label} ({source_sha[:12]}). {verification_proof['message']}"
            )
    if (
        run_tests
        and changed_files
        and not missing_tests_error
        and (verify_report is None or verify_report["ok"])
    ):
        if left := belongs - receipts.tests_given(cached_receipt or {}):
            missing_tests_error = (
                f"{shlex.join(sorted(left))} belongs to what {source_label} changes, and has not run. "
                + (
                    "Land the path of a clean checkout of it, and it runs."
                    if verify_report is None
                    else "Only a file named like a test does, or one that the settings here give to a file that is there."
                )
            )
        elif failed := _failed(config, ws, repo, source_tree_sha, asked_of):
            untested, missing_tests_error = "", failed
    if cached_receipt and not verification_proof:
        verification_proof = proof_plan.recorded(cached_receipt, changed_files) or {}

    if cached_receipt and (run_tests or require_proof):
        if proof_plan.settings_unproved(cached_receipt, gap_only=not require_proof):
            missing_tests_error = (
                verification_proof.get("message")
                or "Verification settings do not establish proof."
            )
        elif verification_proof.get("code") in (
            proof_plan.UNBOUND,
            proof_plan.GIT_UNAVAILABLE,
        ):
            binding: dict[str, Any] = cached_receipt.get("proof_plan") or {}
            inputs: list[str] = verification_proof["paths"]
            if (
                inputs
                and binding.get("scope") == "unbound"
                and not binding.get("batch_failed")
            ):
                add = shlex.join(["git", "add", "-f", "--", *inputs])
                verification_proof["message"] = (
                    "Test inputs did not match the source commit. "
                    f"If they belong in the repository, run `{add}` in the source checkout "
                    "and commit them. Otherwise move them out of the checkout. "
                    "Then run the same landing again."
                )
            missing_tests_error = verification_proof["message"]

    review_policy = consult.load_policy(ws)
    high_risk = consult.match_high_risk_paths(changed_files, review_policy)
    prefixed_changed = (
        [f"{repo.relative_to(ws).as_posix()}/{p}" for p in changed_files]
        if repo != ws
        else list(changed_files)
    )
    consult_target, advice = consult.reviewer_suggestion(ws, actor, prefixed_changed)
    warnings: list[str] = [said for said in (advice, untested) if said]
    if cached_receipt and verification_proof.get("message"):
        warnings.append(verification_proof["message"])
    for env, profile in workspace_policy.landing_profiles(ws).items():
        if profile.repos.get(repo_key) == ():
            warnings.append(
                f"land.environments.{env}.repos.{repo_key} explicitly waives deployed proof for this member."
            )
    if not apply and (stop := _root_error(repo, state)):
        # The verdict is about the source. The root can be put right meanwhile.
        warnings.append(f"A landing would stop now: {stop}")
    if back:
        warnings.append(back)
    if comes.there and new:
        warnings.append(
            f"{len(comes.there)} of the {ahead} incoming commits are on {target_ref} already"
            " and are not added again."
        )
    if comes.twice:
        warnings.append(
            f"{len(comes.twice)} of the {ahead} incoming commits were landed before, as"
            " other commits. The source has merged the target since, so the history has"
            " both then. To have each once, bring the new commits alone onto a branch"
            f" from {target_ref} with `git cherry-pick`, and land that."
        )
    if records.damaged:
        warnings.append(
            "The record of earlier landings here cannot be read, so it is left out."
            " The next landing writes a new one."
        )
    lacking = _lacking(repo, comes.links, cleanup_wt or source_wt)
    for one in lacking:
        commit = f"Commit {one.commit[:12]} of the submodule {one.path!r} is"
        top = next(p for p in comes.links if f"{one.path}/".startswith(p + "/"))
        update = _in(repo, "submodule", "update", "--init", "--recursive", "--", top)
        warnings.append(
            f"{commit} in {str(one.source)!r} alone. The landing brings it into the"
            " root's checkout of the submodule before the root moves."
            if one.source
            else f"{commit} not in the root's checkout of it, and not in the source."
            f" After the landing, {update} asks its remote for it."
        )
    folders = [*filter(None, [cleanup_wt or source_wt]), repo]
    for path, oid in comes.links.items():
        shut: dict[str, parity.Way] = {}
        has = pushed(stores(folders, path), oid, shut)
        if shut:
            warnings.append(
                f"Nobody here can tell whether commit {oid[:12]} of the submodule {path!r} is"
                f" on a remote branch. {'. '.join(map(str, shut.values()))}."
            )
        elif has is False:
            warnings.append(
                f"Commit {oid[:12]} of the submodule {path!r} is on no remote branch that is"
                " known here. Push it before the root, or nobody else can check the root out."
            )
    before_dirty = _root_dirty(state)
    unowned = sorted(p for p, d in before_dirty.items() if not d["owners"])
    if unowned:
        warnings.append(
            "Root edits without live claims: "
            + ", ".join(repr(p) for p in unowned)
            + ". Review with checkout-audit."
        )
    same_provider_warning = ""
    if review_receipt is not None and not review_receipt.get("cross_provider", True):
        same_provider_warning = receipts.review_standing_note(review_receipt)
        warnings.append(same_provider_warning)
    if (
        consult_target
        and high_risk
        and (review_receipt is None or not review_receipt.get("cross_provider"))
    ):
        warnings.append(
            f"High-risk path(s) touched ({', '.join(high_risk[:3])}) without cross-provider review receipt — "
            f"run `harness consult` ({consult_target['reviewer_provider']} / {consult_target['reviewer_model']})."
        )

    caller_drift: dict[str, Any] | None = None
    # What is not here is said once, for all of it. No check can read around it.
    if check_callers and changed_files and not absent:
        caller_drift = routes.check_route_callers(
            ws,
            backend_repo=repo_key,
            backend_ref=predicted_tree_sha or source_sha,
            base_ref=target_ref,
        )
        broken = cast(list[dict[str, Any]], caller_drift.get("broken_callers", []))
        if broken:
            warnings.append(
                f"FE↔BE route caller drift: {len(broken)} frontend call site(s) do not match mounted backend routes "
                f"(e.g. {broken[0]['file']}:{broken[0]['line']} -> {broken[0]['call_path']})."
            )

    visual_gate: dict[str, Any] | None = None
    if changed_files and not absent:
        visual_gate = ui_proof.evaluate_visual_gate(
            config,
            ws,
            repo_key=repo_key,
            tree_sha=source_tree_sha or "",
            changed_files=prefixed_changed,
            ref=source_sha,
            require_visual=require_visual,
            require_review=require_visual_review,
            work_id=work_id,
        )
        warnings.extend(cast(list[str], visual_gate.get("warnings", [])))

    completion_decision: dict[str, Any] | None = None
    missing_work_id_error = ""
    if require_proof and not work_id.strip():
        missing_work_id_error = (
            "--require-proof requires explicit --work <work_id> "
            "(will not silently evaluate an unrelated active work item)."
        )
    elif work_id.strip() and not absent:
        if not source_tree_sha:
            missing_work_id_error = (
                f"Could not resolve git tree SHA for {source_label} ({source_sha[:12]}) "
                "to verify work-item completion proof."
            )
        else:
            completion_decision = judged(source_sha)
            if predicted_tree_sha and predicted_tree_sha != source_tree_sha:
                # The close is about what stands on the root then, and that is another
                # tree. A pass for the source says nothing about it. A refusal of
                # the source stays one: whoever rejected it rejected what lands here.
                at_source = completion_decision
                completion_decision = judged(
                    _named_tree(repo, predicted_tree_sha, target_sha)
                )
                if not at_source["ok"]:
                    said = [*completion_decision["reasons"], *at_source["reasons"]]
                    completion_decision = work.without_certification(
                        {
                            **completion_decision,
                            "ok": False,
                            "reasons": list(dict.fromkeys(said)),
                        },
                        ["source_refused: the source itself cannot close the item."],
                    )
            if migrations["rechain_needed"]:
                warnings.append(
                    "Re-chaining writes other files, so the tree that will stand on the"
                    f" root is not known yet. Whether work {work_id.strip()} can be"
                    " closed by it is judged before the root moves. To know it now, run"
                    f" git rebase {target_sha} in the source checkout, re-chain the"
                    " migrations there and verify."
                )

    # The decision asked for the walkthrough of the whole item. Asked again here, it
    # would be looked for in the landed repository alone.
    walkthrough_gate: dict[str, Any] = (completion_decision or {}).pop(
        "walkthrough_gate", None
    ) or ui_proof.evaluate_walkthrough_gate(
        config,
        ws,
        repo_key=repo_key,
        tree_sha=source_tree_sha or "",
        tree_commits={repo_key: source_sha},
        work_id=work_id,
        require_walkthrough=require_walkthrough,
        require_evaluator=require_evaluator,
        expected_environment=expected_environment,
        expected_frontend_sha=expected_frontend_sha,
        expected_backend_sha=expected_backend_sha,
        expected_deployment_id=expected_deployment_id,
    )
    warnings.extend(cast(list[str], walkthrough_gate.get("warnings", [])))

    integrated_tree_drift_error = ""
    if (
        apply
        and new
        and not comes.conflicts
        and predicted_tree_sha
        and source_tree_sha
        and predicted_tree_sha != source_tree_sha
        and work_id.strip()
        and (
            require_proof
            or require_walkthrough
            or require_evaluator
            or (
                completion_decision is not None
                and int(completion_decision.get("contract_gen", 0) or 0) > 0
            )
        )
    ):
        integrated_tree_drift_error = (
            f"Target ref {target_ref} advanced: predicted integrated tree ({predicted_tree_sha[:12]}) "
            f"differs from verified branch tip ({source_tree_sha[:12]}). "
            "Rebase and re-verify on the updated target before applying contracted work."
        )

    verdict = "READY"
    reasons: list[str] = []
    if not new:
        verdict = "UP_TO_DATE"
        reasons.append(
            f"All {ahead} incoming commit(s) of {source_label} are on {target_ref} already."
            if ahead
            else f"{source_label} has 0 commits ahead of {target_ref}."
        )
    elif target_sha != comes.fork and not comes.linear:
        verdict = "BLOCKED"
        reasons.append(
            "The incoming commits cannot be replayed as a linear history. "
            f"In the source checkout, run git merge --no-edit {target_sha}, "
            "resolve any conflicts, verify again and retry the landing."
        )
    if comes.conflicts and not comes.clashing:
        verdict = "CONFLICT"
        reasons.append(
            f"{len(comes.conflicts)} merge conflict(s) against {target_ref}."
        )
    if absent:
        # What nobody has looked at does not land. That is no finding about it.
        verdict = "BLOCKED"
        reasons.append(
            f"The content of {_named(absent)} is not here, so these commits could not be"
            f" scanned for secrets. {_fetch_content(repo, source_label)}"
        )
    elif comes.error:
        verdict = "BLOCKED"
        reasons.append(comes.error)
    if comes.clashing:
        verdict = "BLOCKED"
        reasons.append(
            f"Commit {comes.clashing[:12]} conflicts with {target_ref} in"
            f" {_named(comes.conflicts)}, although the tip of the source does not. In the"
            " source checkout, run"
            f" git rebase {target_sha}, verify again and retry the landing."
        )
    if leak_hits:
        verdict = "BLOCKED"
        reasons.append(f"{len(leak_hits)} secret/private leak hit(s) in range diff.")
    if sensor_scan_error:
        verdict = "BLOCKED"
        reasons.append(f"AST sensor scan failed: {sensor_scan_error}")
    if sensor_findings:
        verdict = "BLOCKED"
        merged = left and left != source_tree_sha and left != source_sha
        reasons.append(
            f"{len(sensor_findings)} architectural sensor finding(s)"
            + (
                " in the files as they would stand on the root, merged with what is there."
                " So one can come from the root and not from the source."
                if merged
                else "."
            )
        )
    if missing_tests_error:
        verdict = "BLOCKED"
        reasons.append(missing_tests_error)
    if missing_work_id_error:
        verdict = "BLOCKED"
        reasons.append(missing_work_id_error)
    if integrated_tree_drift_error:
        verdict = "BLOCKED"
        reasons.append(integrated_tree_drift_error)
    if verify_report is not None and not verify_report.get("ok", True):
        verdict = "BLOCKED"
        reasons.append("verify-changed checks failed.")
    if visual_gate is not None and not visual_gate.get("ok", True):
        verdict = "BLOCKED"
        reasons.extend(cast(list[str], visual_gate.get("reasons", [])))
    if not walkthrough_gate.get("ok", True):
        verdict = "BLOCKED"
        reasons.extend(cast(list[str], walkthrough_gate.get("reasons", [])))
    if completion_decision is not None and not completion_decision.get("ok", True):
        verdict = "BLOCKED"
        reasons.extend(cast(list[str], completion_decision.get("reasons", [])))
    if apply and (error := _root_error(repo, state)):
        verdict = "BLOCKED"
        reasons.append(error)
    elif apply and target_sha != integration_tip:
        verdict = "BLOCKED"
        reasons.append(
            "Integration target differs from the current root and cached line."
        )
    if migrations["rechain_needed"] and verdict == "READY":
        verdict = "NEEDS_RECHAIN"
        reasons.append(
            f"{len(migrations['rechain_needed'])} migration(s) need down_revision re-chained onto {target_ref} head."
        )

    applied = False
    landing: landings.Landing | None = None
    rechained: list[dict[str, Any]] = []
    apply_error = ""
    remark = ""
    landed_sha = ""
    landed_tree_sha = ""
    tree_changed_on_land = False
    original_edits: Edits = ({}, set())
    if apply and verdict in ("READY", "UP_TO_DATE", "NEEDS_RECHAIN"):
        if verdict == "NEEDS_RECHAIN" and not rechain_migrations:
            apply_error = "Migration re-chaining required. Re-run with --rechain-migrations --apply."
        else:
            try:
                if cleanup_wt:
                    parity.checked_checkout(cleanup_wt, main=repo)
                # Refuse known overlaps and protected files before moving even a behind root.
                if new and (
                    error := _overlap(
                        repo, state, [commit for commit, _ in comes.fresh]
                    )
                ):
                    return _result(state, "BLOCKED", error)
                if state["behind"] and (error := _overlap(repo, state)):
                    return _result(state, "BLOCKED", error)
                if not new:
                    holds, remark = _catch_up(repo, state, begun, source_sha)
                    if holds is None:
                        return _unknown(state, remark)
                    if not holds:
                        return _result(state, "BLOCKED", remark)
                    if cleanup and local_source and not local_source["protected"]:
                        became = records.became(source_sha)
                        held = parity.reached(repo, target_sha, became)
                        told = [x for x in became if x in held]
                        warnings.append(_unrecorded(source_label, told))
                else:
                    original_edits = _peer_edits(repo)
                    for one in lacking:
                        if one.source and (error := _bring(one)):
                            return _result(state, "BLOCKED", error)
                    candidate, candidate_tree = prepare(repo, comes)
                    if cleanup and cleanup_wt:
                        parity.checked_checkout(cleanup_wt, main=repo)
                        _, held = parity.cleanup_contents(
                            cleanup_wt, state["regenerable_dirs"]
                        )
                        if held or not parity.checkout_idle(cleanup_wt):
                            return _result(
                                state,
                                "BLOCKED",
                                f"Source checkout contains protected files {held!r} or is busy. Retry with --keep.",
                            )
                    if (
                        local_source
                        and parity.read(
                            repo, "rev-parse", "refs/heads/" + local_source["branch"]
                        )
                        .decode()
                        .strip()
                        != source_sha
                    ):
                        return _result(
                            state, "BLOCKED", "Source changed before apply. Retry."
                        )
                    if completion_decision and candidate_tree != predicted_tree_sha:
                        completion_decision = judged(candidate)
                        if not completion_decision["ok"]:
                            said = "; ".join(completion_decision["reasons"])
                            return {
                                **_result(
                                    state,
                                    "BLOCKED",
                                    "The item cannot be closed by the re-chained"
                                    f" result: {said}",
                                ),
                                "completion_decision": completion_decision,
                            }
                    landing = landings.Landing(
                        source,
                        candidate,
                        source_sha,
                        _spellings(config, ws, repo, source, branch, cleanup_wt),
                        [item["revision"] for item in migrations["added"]],
                        onto=target_sha,
                        line=state["line"] or "",
                        work_id=item_id,
                        branch=branch,
                        checkout=str(cleanup_wt or ""),
                        identity=identity,
                        root_branch=state["branch"] or "",
                    )
                    _write_down(config, ws, repo_key, landing, records, state)
                    holds, remark = _advance(
                        *(repo, state, candidate, original_edits, begun, landing),
                        source=source_sha,
                    )
                    if holds is None:
                        # The record is there. It counts once the root can be read.
                        kept = "The source and its migration numbers are as they were."
                        if work_id.strip():
                            # What state it is in was not read.
                            kept += " No work item was closed."
                        return {
                            **_unknown(state, f"{remark} {kept}"),
                            "candidate_sha": candidate,
                        }
                    if not holds:
                        return _result(state, "BLOCKED", remark)
                    landed_sha = candidate
                    landed_tree_sha = candidate_tree
                    rechained = migrations["rechain_needed"]
                    applied = True
                    tree_changed_on_land = bool(
                        source_tree_sha and landed_tree_sha != source_tree_sha
                    )
                    if tree_changed_on_land and source_tree_sha:
                        warnings.append(
                            f"Integrated HEAD tree ({landed_tree_sha[:12]}) differs from branch tip "
                            f"({source_tree_sha[:12]}). Re-verify on integrated HEAD before QA certification."
                        )
                    verdict = (
                        "APPLIED_PUSH_REQUIRED"
                        if state["line_source"] != "no_remote"
                        else "APPLIED_LOCALLY"
                    )
            except parity.UnsafeCheckout as exc:
                return unsafe_result(exc)
            except Refused, subprocess.TimeoutExpired:
                raise
            except (
                HarnessError,
                OSError,
                UnicodeError,
                SyntaxError,
                sqlite3.Error,
                subprocess.SubprocessError,
            ) as exc:
                if _reason(exc) == "leak_git_failed":
                    raise _git_failed(repo, exc) from None
                return _result(
                    state,
                    "BLOCKED",
                    f"Could not prepare or apply integration ({_reason(exc)}). Inspect with checkout-audit.",
                )

    cleanup_report: dict[str, Any] | None = None
    if applied and landing:
        done = _finish(
            *(config, ws, actor, repo, repo_key, into_ref, state, landing, warnings),
            things=things,
            applied=[landing],
            here=workspace,
            edits=original_edits,
            remark=remark,
        )
        if done.holds is None:
            return {**_unknown(done.state, done.left), "candidate_sha": landing.commit}
        if not done.holds:
            return _result(done.state, "BLOCKED", done.left)
        state, cleanup_report = done.state, done.cleanup
        apply_error = "Applied locally. " + done.left if done.left else ""
    elif apply and verdict == "UP_TO_DATE":
        state = _state(config, ws, repo, unit)
        if remark:
            apply_error = "The root caught up with its cached line. " + remark
        else:
            apply_error = _changed_refs(state)
    if apply_error:
        verdict = "APPLIED_INCOMPLETE" if applied else "BLOCKED"

    failed_steps: list[dict[str, Any]] = (
        cast(list[dict[str, Any]], verify_report.get("steps", []))
        if verify_report is not None
        else []
    )
    actionable = receipts.format_actionable_failures(
        leak_hits=leak_hits,
        sensor_findings=sensor_findings,
        failed_steps=failed_steps,
        conflicts=comes.conflicts,
        visual_issues=(
            cast(list[dict[str, Any]], visual_gate.get("visual_issues", []))
            if visual_gate is not None
            else ()
        ),
    )
    ok = (
        verdict in ("READY", "UP_TO_DATE", "APPLIED_PUSH_REQUIRED", "APPLIED_LOCALLY")
        and not apply_error
    )
    telemetry.record(
        config,
        ws,
        actor,
        "land_branch",
        ok=ok,
        count=len(changed_files),
        meta={
            "verdict": verdict,
            "applied": applied,
            "conflicts": len(comes.conflicts),
            "leaks": len(leak_hits),
            "sensors": len(sensor_findings),
            "receipt_hit": bool(
                (verify_report and verify_report.get("cached"))
                or (
                    verify_report is None
                    and cached_receipt is not None
                    and not cached_receipt.get("portable_proof")
                )
            ),
        },
    )

    return {
        **_result(state, verdict, apply_error),
        "ok": ok,
        "verdict": verdict,
        "reasons": reasons,
        "repo": repo_key,
        "source": source_label,
        "source_sha": source_sha[:12],
        "into_ref": target_ref,
        "into_sha": target_sha[:12],
        "landed_sha": landed_sha,
        "landed_tree_sha": landed_tree_sha,
        "tree_changed_on_land": tree_changed_on_land,
        "ahead": new,
        "behind": comes.behind,
        "commits": [commit[:12] for commit, _ in comes.fresh],
        "already_there": [commit[:12] for commit in comes.there],
        "changed_files": comes.changes,
        "conflicts": comes.conflicts,
        "migrations": migrations,
        "leak_hits": leak_hits,
        "sensor_findings": sensor_findings,
        "actionable_failures": actionable,
        "warnings": warnings,
        "high_risk_paths": high_risk,
        "review_receipt": review_receipt,
        "same_provider_review_warning": same_provider_warning,
        "consult_target": consult_target,
        "verification_proof": verification_proof or None,
        "receipt": (
            {
                "proof_grade": verification_proof.get("grade"),
                "receipt_id": cached_receipt["receipt_id"],
                "tree_sha": cached_receipt["tree_sha"],
                "run_tests": cached_receipt["run_tests"],
                "verified_at": cached_receipt["created_at"],
                "cached": bool(
                    verify_report.get("cached")
                    if verify_report
                    else not cached_receipt.get("portable_proof")
                ),
                "portable_proof": bool(cached_receipt.get("portable_proof")),
            }
            if cached_receipt is not None
            else None
        ),
        "applied": applied,
        "rechained": rechained,
        "apply_error": apply_error,
        "cleanup": cleanup_report,
        "caller_drift": caller_drift,
        "visual_proof": visual_gate,
        "walkthrough_proof": walkthrough_gate,
        "completion_decision": completion_decision,
    }
