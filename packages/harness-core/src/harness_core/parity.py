"""Offline workspace inventory shared by close, landing, doctor and advisory readers."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import stat
import subprocess
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import TemporaryFile
from typing import Any, Literal, NamedTuple, cast

from harness_core import git_version, paths, radar, workspace_policy
from harness_core.errors import HarnessError
from harness_core.leak import repository
from harness_core.leak.repository import git, lines, offline, oid
from harness_core.processes import finish_group
from harness_core.skills import tree

type Row = dict[str, Any]
type TopicComparison = Literal["not_requested", "ancestry", "requested"]
PROTECTED_BRANCHES = frozenset(
    {"main", "master", "qa", "shared-line", "develop", "production", "prod"}
)
REMOTE = "refs/remotes/"
FALLBACK_LINES = tuple(
    REMOTE + name for name in ("origin/qa", "origin/main", "origin/master")
)
DEFAULT_REGENERABLE_DIRS = (
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "node_modules",
)
DEFAULT_DISPLAY_LIMIT = 20


def validate_parity(section: Mapping[str, Any]) -> Row:
    def bad(key: str) -> None:
        raise HarnessError("parity_config_invalid", detail={"key": key})

    for key in section:
        if key not in {"line", "enforce", "repos", "regenerable_dirs", "display_limit"}:
            bad("parity." + key)
    if type(section.get("enforce", True)) is not bool:
        bad("parity.enforce")
    if not isinstance(section.get("repos", {}), dict):
        bad("parity.repos")
    repo_lines: Row = section.get("repos", {})
    refs = {"parity.repos." + k: v for k, v in repo_lines.items()}
    if "line" in section:
        refs["parity.line"] = section["line"]
    for key, v in refs.items():
        if (
            not isinstance(v, str)
            or not v
            or v.strip() != v
            or "/" not in v.removeprefix(REMOTE)
            or v.startswith("refs/")
            and not v.startswith(REMOTE)
        ):
            bad(key)
    limit = section.get("display_limit", DEFAULT_DISPLAY_LIMIT)
    if type(limit) is not int or limit <= 0:
        bad("parity.display_limit")
    names = section.get("regenerable_dirs", list(DEFAULT_REGENERABLE_DIRS))
    if not isinstance(names, list):
        bad("parity.regenerable_dirs")
    for value in cast(list[Any], names):
        if (
            not isinstance(value, str)
            or not value
            or value.strip() != value
            or value in {".", "..", ".git"}
            or any(ch in value for ch in "/\\*?[]")
            or not value.isprintable()
        ):
            bad("parity.regenerable_dirs")
    return {
        "enforce": True,
        "repos": {},
        "display_limit": limit,
        "regenerable_dirs": names,
        **section,
    }


def is_config_error(code: str) -> bool:
    """Unusable policy invalidates every inventory-based mutation plan."""
    return code == "parity_config_invalid" or code.startswith("workspace_policy_")


def policy(ws: Path) -> Row:
    # It says what counts as merged and what may be deleted. So whoever only shows that is refused too, and reports it.
    workspace_policy.settled(ws)
    return validate_parity(workspace_policy.load_section(ws, "parity"))


class UnsafeCheckout(HarnessError):
    """Report the original path without resolving or following the offending component."""

    def __init__(self, path: Path, reason: str = "registration mismatch") -> None:
        super().__init__("parity_unsafe_checkout", paths=[path])
        self.path = path
        self.reason = reason
        # The path can lead far away from the repository that it is about.
        self.repo = path.name

    def issue(self) -> Row:
        return {
            "code": self.code,
            "paths": [str(self.path)],
            "repo": self.repo,
            "count": 1,
            "message": self.reason,
            "next_command": shlex.join(["ls", "-ld", "--", str(self.path)]),
        }


def checked_path(
    path: Path, *, allow_missing: bool = False, below: Path | None = None
) -> Path:
    """Check each original component *before* folding '..' or consulting Git.

    What leads to `below` was checked a moment ago, and is not asked again for each of many paths in it.
    """
    # Plain text. There can be thousands of paths, and a Path for each component costs ten times as much.
    written, start = str(path if path.is_absolute() else path.absolute()), "/"
    if below is not None and written.startswith(f"{below}/"):
        start = str(below)
    current = start
    for part in filter(None, written[len(start) :].split("/")):
        if part == "..":
            current = os.path.dirname(current)
            continue
        current = os.path.join(current, part)
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError as exc:
            if allow_missing:
                continue
            raise UnsafeCheckout(Path(current), "registration path missing") from exc
        except OSError as exc:
            raise UnsafeCheckout(Path(current), "registration path unreadable") from exc
        if stat.S_ISLNK(mode):
            raise UnsafeCheckout(Path(current), "symlink in checkout path")
    return Path(current)


def _pointer(path: Path, *, prefix: str = "", allow_missing: bool = False) -> Path:
    checked_path(path)
    try:
        value = os.fsdecode(tree.read(path)).removesuffix("\n")
    except (OSError, HarnessError) as exc:
        raise UnsafeCheckout(path) from exc
    if (
        not value.startswith(prefix)
        or not value.removeprefix(prefix)
        or any(c in value for c in "\0\n\r")
    ):
        raise UnsafeCheckout(path)
    return checked_path(
        path.parent / value.removeprefix(prefix), allow_missing=allow_missing
    )


def registration(checkout: Path) -> str:
    """Names this registration of a linked checkout, and none that is made in its place later.

    Git writes the way back to a checkout when it registers or moves it, and leaves that
    file alone otherwise. A file number alone is given out again.
    """
    return registered(_pointer(checkout / ".git", prefix="gitdir: "))


def registered(slot: Path) -> str:
    """The same for a checkout whose folder is gone, by what Git still has of it."""
    back = slot / "gitdir"
    try:
        written = back.lstat()
    except OSError as exc:
        raise UnsafeCheckout(back) from exc
    return f"{written.st_ino}-{written.st_mtime_ns}"


def store(repo: Path) -> Path:
    """The folder where Git keeps what all checkouts of a repository share."""
    found = radar.canonical_workspace(repo) / ".git"
    if found.is_dir():
        return found
    asked = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(os.fsdecode(read(repo, *asked)).removesuffix("\n"))


def branch_log(repo: Path, branch: str) -> str:
    """The log of a branch as a file, to see within one command if anybody touched it.

    A branch that is moved, renamed or made again has another one. Empty where Git keeps
    none. Clean-ups of Git write it anew too, so it is nothing to store.
    """
    try:
        at = (store(repo) / "logs/refs/heads" / branch).lstat()
    except FileNotFoundError, NotADirectoryError:
        return ""
    return f"{at.st_ino}-{at.st_size}-{at.st_mtime_ns}-{at.st_ctime_ns}"


def branch_identity(repo: Path, branch: str) -> str:
    """Tells a branch from one that is made under its name later, as far as Git knows.

    The first line of its log says from what, by whom and in which second it was made.
    Two that were made in one second look the same, so it is no reason to remove one.
    Empty where Git keeps no log, or has shortened it to nothing.
    """
    try:
        with (store(repo) / "logs/refs/heads" / branch).open("rb") as log:
            first = log.readline()
    except FileNotFoundError, NotADirectoryError:
        return ""
    # Who made it is nobody's business.
    return hashlib.sha256(first).hexdigest()[:32] if first else ""


def ref_moves(repo: Path, ref: str) -> list[tuple[str, str, int, str]]:
    """Where a ref stood before and after each move, in which second, and what Git says of it.

    The oldest first.

    Only what Git still has in its log. The commit before the first line is all zeros while
    that line is the one that made the ref.
    """
    return moves_in(ref_log(repo, ref))


def ref_log(repo: Path, ref: str) -> Path:
    """The file in which Git logs the moves of a ref. It need not exist."""
    at = store(repo)
    if ref == "HEAD" and (link := repo / ".git").is_file():
        at = _pointer(link, prefix="gitdir: ")
    return at / "logs" / ref


def moves_in(log: Path) -> list[tuple[str, str, int, str]]:
    try:
        text = log.read_bytes()
    except FileNotFoundError, NotADirectoryError:
        return []
    moves: list[tuple[str, str, int, str]] = []
    for line in text.splitlines():
        row, _, why = line.decode(errors="replace").partition("\t")
        # The name of whoever did it can have spaces. The time and its zone are the last.
        before, after, *_, when, _zone = row.split()
        moves.append((before, after, int(when), why))
    return moves


# What Git writes into its log about a move that makes the commit it moves to. What the move was stands before the first
# colon with a blank, and after it the title of a commit, which can say anything. `cherry-pick: fast-forward` is one move
# that makes none and also one that takes over a commit with just this title. It counts as the first.
_MADE = re.compile(
    r"(commit( \([\w-]+\))?|revert|am): |cherry-pick: (?!fast-forward$)"
    r"|(merge|pull)\b.*: (Merge made by [^:]*\.|In-index merge)$"
)
# The step of a rebase. A `pull` names before it what it was given, and a folder or a branch can be called like a step.
_STEP = re.compile(
    r"(?:rebase\b(?:(?!: ).)*|pull\b(?!.*: Fast-forward$).*?)"
    r" \((pick|reword|edit|squash|fixup|continue|merge)\): "
)


def makes(why: str) -> bool:
    """Whether Git's log says of a move that it made the very commit that it moves to."""
    return bool(_MADE.match(why) or _STEP.match(why))


def copies(why: str) -> bool:
    """Whether what the move made is only a copy: a rebase puts a commit elsewhere, and whoever wrote it stays the same."""
    step = _STEP.match(why)
    return step is not None and step[1] in ("pick", "continue")


def holds_submodules(checkout: Path) -> bool:
    """Whether Git keeps stores of submodules for this linked checkout.

    They go when it goes, with every commit that is only there. So Git removes no such
    checkout, unless it is told to with --force.
    """
    return (_pointer(checkout / ".git", prefix="gitdir: ") / "modules").is_dir()


def worktree_registrations(repo: Path) -> dict[Path, Path]:
    """Git permits a checked-out directory to vanish while its index survives."""
    slots: dict[Path, Path] = {}
    common = repo / ".git"
    for slot in checked_path(common / "worktrees").iterdir():
        checked_path(slot)
        dot = _pointer(slot / "gitdir", allow_missing=True)
        if (
            dot.name != ".git"
            or dot.parent in slots
            or _pointer(slot / "commondir") != common
        ):
            raise UnsafeCheckout(slot)
        slots[dot.parent] = slot
    return slots


def registration_clean(repo: Path, slot: Path | None, path: Path, tip: str) -> bool:
    if slot is None or os.path.lexists(path):
        return False
    checked_path(path, allow_missing=True)
    if _pointer(slot / "gitdir", allow_missing=True) != path / ".git":
        return False
    for part in ("HEAD", "index", "config.worktree"):
        checked_path(slot / part, allow_missing=part == "config.worktree")
    if any(
        (slot / name).exists()
        for name in (
            "index.lock",
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "rebase-apply",
            "rebase-merge",
        )
    ):
        return False
    return not read(
        repo,
        f"--git-dir={slot}",
        f"--work-tree={repo}",
        "diff-index",
        "--cached",
        "--ignore-submodules=none",
        "--name-only",
        "--no-ext-diff",
        "-z",
        tip,
        "--",
    )


def checked_checkout(path: Path, *, main: Path | None = None) -> Path:
    """Prove both directions of the linked worktree registration and its common store."""
    root = checked_path(path)
    dot = checked_path(root / ".git")
    if dot.is_dir():
        if main is not None and root != main:
            raise UnsafeCheckout(dot)
        for part in (
            "HEAD",
            "config",
            "index",
            "objects",
            "packed-refs",
            "refs",
            "refs/heads",
            "logs",
            "logs/refs/heads",
            "worktrees",
        ):
            checked_path(dot / part, allow_missing=True)
        if os.path.lexists(dot / "commondir"):
            raise UnsafeCheckout(
                dot / "commondir", "registration redirects the main Git store"
            )
        slots = dot / "worktrees"
        if slots.is_dir():
            for slot in slots.iterdir():
                checked_path(slot, below=slots)
                for key in ("HEAD", "commondir", "gitdir"):
                    checked_path(slot / key, allow_missing=True, below=slot)
        return root
    slot = _pointer(dot, prefix="gitdir: ")
    store = slot.parent.parent
    if (
        slot.parent.name != "worktrees"
        or store.name != ".git"
        or (main is not None and store != main / ".git")
        or _pointer(slot / "commondir") != store
        or _pointer(slot / "gitdir") != dot
    ):
        raise UnsafeCheckout(dot)
    for part in ("HEAD", "index", "config.worktree", "logs"):
        checked_path(slot / part, allow_missing=True)
    return root


def checked_workspace(workspace: Path, *, children: bool = True) -> Path:
    """A plain task folder can contain unrelated mirrors. Only inspect real Git children.

    Without `children` the caller checks the one it works in. The others are not its own.
    """
    ws, broken = usable(workspace, children=children)
    for exc in broken.values():
        raise exc
    return ws


type Broken = HarnessError | OSError | ValueError


def apart[T](
    repos: Iterable[Path], ask: Callable[[Path], T]
) -> tuple[dict[Path, T], dict[Path, Broken]]:
    """What `ask` finds for each of these repositories, and why there is nothing for the others.

    Whoever goes through all repositories of a workspace to show something goes this way: one that is broken is named, and
    hides none of its neighbours. Whoever changes something refuses all of them instead, by `checked_workspace`."""
    found: dict[Path, T] = {}
    broken: dict[Path, Broken] = {}
    for repo in repos:
        try:
            found[repo] = ask(repo)
        except (HarnessError, OSError, ValueError) as exc:
            broken[repo] = exc
    return found, broken


def usable(
    workspace: Path, *, children: bool = True
) -> tuple[Path, dict[Path, Broken]]:
    """As `checked_workspace`, but it says of each repository in a plain folder why it cannot be used, and refuses none."""
    ws = checked_path(workspace)
    if os.path.lexists(ws / ".git"):
        return checked_checkout(ws), {}
    _, broken = apart(radar.discover_repos(ws) if children else (), checked_checkout)
    for repo, exc in broken.items():
        if isinstance(exc, UnsafeCheckout):
            exc.repo = repo.name
    return ws, broken


def said_of(repo: Path, exc: Broken) -> str:
    """What is wrong with a repository that Git cannot read, and the way on."""
    if isinstance(exc, HarnessError) and exc.detail.get("reason") == "timeout":
        # Nothing need be wrong with it.
        return (
            "Git did not answer in time. The machine can be busy, or another Git command"
            " at work there. Then ask again"
        )
    dot = repo / ".git"
    to = radar.git_folder(repo) if dot.is_file() else dot
    if to is None:
        why = "its .git does not say where the repository is"
    elif not to.is_dir():
        why = f"its .git leads to {to}, which is not there"
    else:
        why = f"Git cannot read it ({exc.code if isinstance(exc, HarnessError) else type(exc).__name__})"
    # `git status` says nothing of an older commit that is missing.
    look = shlex.join(["git", "-C", str(repo), "fsck", "--connectivity-only"])
    return f"{why}. `{look}` shows it. Repair it, or take the folder away from here"


def _issue(repo: Path, exc: Broken) -> Row:
    """Always by the one code that everybody refuses who is handed an inventory and cleans up by it."""
    if not isinstance(exc, UnsafeCheckout):
        why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        exc = UnsafeCheckout(repo, f"cannot be read ({why})")
    return exc.issue()


def unreadable(repo: Path) -> str:
    """What is so where Git cannot answer from the store of this repository, and the way on."""
    broken: dict[str, Way] = {}
    with suppress(HarnessError, OSError):
        ref_inventory(repo, broken=broken)
        # Without the branch that is checked out Git does not know where it is.
        if way := broken.get(stands_on(repo)):
            return f"{way}."
    look = shlex.join(["git", "-C", str(repo), "fsck", "--connectivity-only"])
    damaged = f"an object is missing or cannot be opened. `{look}` names it."
    if old := git_version.too_old():
        return (
            f"Git cannot answer from the history here. {old} If that is not the reason,"
            f" {damaged}"
        )
    return f"Git cannot read a part of the history here: {damaged}"


def history_cut(repo: Path) -> bool:
    """Whether the history here was fetched in part (a shallow clone), and so ends early."""
    return (store(repo) / "shallow").is_file()


def submodules(
    repo: Path, folders: Collection[str], commit: str = ""
) -> dict[str, str]:
    """Which of these folders are submodules, each with the commit that is named for it.

    `commit` names it where it is given, and the index of this checkout otherwise. What is
    checked out in the folder is never asked, so an empty one is found too. The commit is
    empty while a merge has left more than one. One call, whatever the number.
    """
    if not folders:
        return {}
    how = ["ls-tree", "--full-tree", commit] if commit else ["ls-files", "-s"]
    listed = read(repo, "--literal-pathspecs", *how, "-z", "--", *sorted(set(folders)))
    named: dict[str, str] = {}
    for entry in listed.split(b"\0"):
        about, _, path = entry.partition(b"\t")
        if not about.startswith(b"160000 "):
            continue
        # A tree says mode, type and ID, and the index mode, ID and stage.
        _, second, third = about.decode("ascii").split()
        at = third if commit else second if third == "0" else ""
        named[os.fsdecode(path)] = oid(at) if at else ""
    return named


def members(workspace: Path) -> list[Path]:
    """The repositories here to land in, to clean up and to list.

    What the index of the workspace names as a submodule is a part of it, however its
    `.git` looks. `radar.discover_repos` has it too, and answers another question: which
    repository a path belongs to.
    """
    ws = workspace.resolve()
    found = radar.discover_repos(ws)
    if ws in found and len(found) > 1:
        parts = submodules(ws, [repo.name for repo in found if repo != ws])
        found = [repo for repo in found if repo == ws or repo.name not in parts]
    # A worktree beside its main checkout, or in it, is no other repository. The main one lists it.
    mains = {repo: radar.repo_owner(repo) for repo in found}
    return [repo for repo in found if mains[repo] == repo or mains[repo] not in mains]


def git_environment(repo: Path) -> dict[str, str]:
    """Use the same repository and configuration for inspection and execution."""
    env = os.environ.copy()
    if any(
        key in env
        for key in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_COMMON_DIR",
            "GIT_NAMESPACE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        )
    ):
        raise HarnessError("parity_ambiguous_environment")
    # Only git-config honors this file selector. Leaving it in place can
    # hide settings that git status and git merge-tree will still use.
    env.pop("GIT_CONFIG", None)
    ceiling = str(repo.absolute().parent)
    own = {"GIT_CEILING_DIRECTORIES": ceiling, "GIT_ALLOW_PROTOCOL": ""}
    return offline(env) | own


def read(
    repo: Path,
    *args: str,
    data: bytes = b"",
    missing: bool = False,
    warned: list[str] | None = None,
    anyway: bool = False,
) -> bytes:
    return git(
        repo,
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        *args,
        data=data,
        missing=missing,
        env=git_environment(repo),
        warned=warned,
        anyway=anyway,
    )


def refs_with(repo: Path, commit: str, refs: Sequence[str]) -> list[str]:
    """Which of these refs have this commit, in one read. A ref that is not here has nothing.

    The caller has found the commit here. Git refuses one that is not, and so does this.
    """
    asked = [ref for ref in refs if ref]
    if not asked:
        # Without a name Git would answer for every ref there is.
        return []
    said = read(
        repo, "for-each-ref", "--format=%(refname)", f"--contains={oid(commit)}", *asked
    )
    # A name is also taken for the folder of longer ones.
    having = set(os.fsdecode(said).splitlines())
    return [ref for ref in asked if ref in having]


def overlooked(
    repo: Path, above: Mapping[str, Sequence[str]], without: Collection[str]
) -> set[str]:
    """Those of these commits that `without` has after all. The rule is in `repository.overlooked`."""
    return repository.overlooked(partial(read, repo), above, without)


def history(
    repo: Path, tips: Collection[str], without: Collection[str] = ()
) -> tuple[dict[str, list[str]], dict[str, int]]:
    """What these have and `without` lacks: each commit with its parents, and before them. And when each was made."""
    asked = lines([*tips, *("^" + one for one in without)])
    how = ("rev-list", "--topo-order", "--parents", "--timestamp", "--stdin")
    said = read(repo, *how, data=asked).decode("ascii")
    rows = [row.split() for row in said.splitlines()]
    above = {commit: parents for _, commit, *parents in rows}
    for commit in overlooked(repo, above, without):
        del above[commit]
    return above, {commit: int(at) for at, commit, *_ in rows if commit in above}


def outside(
    repo: Path, tips: Collection[str], without: Collection[str]
) -> dict[str, list[str]]:
    """The same without the times."""
    return history(repo, tips, without)[0]


def ahead_behind(repo: Path, one: str, other: str) -> tuple[int, int]:
    """How many commits the first has that the other lacks, and the other way round. If there are none, that is one read."""
    how = ("rev-list", "--left-right", "--parents", f"{one}...{other}", "--")
    sides: dict[str, dict[str, list[str]]] = {"<": {}, ">": {}}
    for row in read(repo, *how).decode("ascii").splitlines():
        commit, *parents = row[1:].split()
        sides[row[0]][commit] = parents
    ahead, behind = sides.values()
    return (
        len(ahead) - len(overlooked(repo, ahead, [other])),
        len(behind) - len(overlooked(repo, behind, [one])),
    )


def reached(
    repo: Path,
    head: str,
    commits: Collection[str],
    *,
    trees: dict[str, str] | None = None,
) -> set[str]:
    """Which commits the pinned head holds, in as many reads for one as for all.

    A dropped candidate cannot answer for its peers. Keep missing objects out
    of rev-list, and let callers distinguish them by their absent tree.
    """
    if not commits:
        return set()
    ids = sorted({oid(head), *(oid(commit) for commit in commits)})
    inputs = [ref for commit in ids for ref in (commit, commit + "^{tree}")]
    rows = (
        read(
            repo,
            "cat-file",
            "--batch-check=%(objecttype) %(objectname)",
            data=lines(inputs),
        )
        .decode("ascii")
        .splitlines()
    )
    known: dict[str, str] = {}
    if len(rows) != len(inputs):
        raise HarnessError("parity_scan_failed")
    for index, commit in enumerate(ids):
        answer, tree = rows[2 * index : 2 * index + 2]
        if answer == commit + " missing" and commit != head:
            continue
        if answer != "commit " + commit or not tree.startswith("tree "):
            raise HarnessError("parity_scan_failed")
        known[commit] = oid(tree.removeprefix("tree "))
    wanted = set(known).intersection(commits)
    wanted -= outside(repo, sorted(wanted), [head]).keys()
    if trees is not None:
        trees.update(known)
    return wanted


def stands_on(checkout: Path) -> str:
    """The branch of a checkout by its own file. Git does not say it any more where it cannot read that branch."""
    with suppress(HarnessError, OSError, ValueError):
        at = checkout / ".git"
        at = at if at.is_dir() else _pointer(at, prefix="gitdir: ")
        said = os.fsdecode((at / "HEAD").read_bytes()).strip()
        if said.startswith("ref: refs/heads/"):
            return said.removeprefix("ref: ")
    return ""


def stands_on_damaged(checkout: Path) -> str:
    """The branch of a checkout that Git calls new, if there is a file of that name: then it cannot be read. For Git both
    look alike, and it calls every file in there new."""
    branch = stands_on(checkout)
    return branch if branch and (store(checkout) / branch).is_file() else ""


def worktrees(repo: Path) -> list[dict[str, str]]:
    blocks = read(repo, "worktree", "list", "--porcelain", "-z").split(b"\0\0")
    result: list[dict[str, str]] = []
    for block in blocks:
        if not block:
            continue
        fields = {
            os.fsdecode(k): os.fsdecode(v)
            for entry in block.split(b"\0")
            for k, _, v in [entry.partition(b" ")]
        }
        if "worktree" not in fields:
            raise HarnessError("parity_scan_failed")
        if not fields.keys() & {"branch", "detached", "bare"} and (
            branch := stands_on(Path(fields["worktree"]))
        ):
            fields["branch"] = branch
        result.append(fields)
    if not result or checked_path(Path(result[0]["worktree"])) != repo:
        raise HarnessError("parity_scan_failed")
    return result


def _patch_ids(repo: Path, commits: Sequence[str]) -> bytes:
    """Pipe the patch stream directly between Git processes, retaining only IDs."""
    env = offline() | {"GIT_ALLOW_PROTOCOL": ""}
    deadline = time.monotonic() + 120
    with TemporaryFile() as revisions:
        revisions.write(lines(commits))
        revisions.seek(0)
        diff = subprocess.Popen(
            [
                "git",
                "diff-tree",
                "--stdin",
                "--no-renames",
                "--ignore-submodules=none",
                "--no-ext-diff",
                "--no-textconv",
                "--full-index",
                "-p",
            ],
            cwd=repo,
            env=env,
            stdin=revisions,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        assert diff.stdout is not None
        try:
            digest = subprocess.Popen(
                # With every space as it is: within quotes one more is another change.
                ["git", "patch-id", "--verbatim"],
                cwd=repo,
                env=env,
                stdin=diff.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                diff.stdout.close()
                ids, _ = digest.communicate(timeout=max(0, deadline - time.monotonic()))
                if (
                    diff.wait(timeout=max(0, deadline - time.monotonic()))
                    or digest.returncode
                ):
                    raise HarnessError("parity_patch_failed")
                return ids
            finally:
                finish_group(digest)
                if digest.stdout:
                    digest.stdout.close()
        except subprocess.TimeoutExpired as exc:
            raise HarnessError("parity_patch_timeout") from exc
        finally:
            diff.stdout.close()
            finish_group(diff)


def patch_matches(repo: Path, base: str, tips: set[str]) -> set[str]:
    """Compare each linear topic against the line *after its own fork*, in bulk."""
    if not tips:
        return set()
    graph = outside(repo, sorted(tips), [base])
    boundary = {parent for parents in graph.values() for parent in parents}
    boundary -= graph.keys()
    # Propagate the fork through shared prefixes once. Never infer merge equivalence.
    forks = {c: c for c in boundary}
    for c, parents in reversed(graph.items()):
        if len(parents) == 1 and parents[0] in forks:
            forks[c] = forks[parents[0]]
    starts = sorted({forks[t] for t in tips if t in forks and forks[t] != base})
    if not starts:
        return set()
    common = oid(read(repo, "merge-base", "--octopus", base, *starts).decode().strip())
    # Nothing from before the forks may be in here. A patch can have been taken back since.
    upstream = outside(repo, [base], [common])
    # A bit for every fork that can reach this upstream commit. Such patches
    # predate that fork and cannot prove that its topic reached the line.
    bits = {c: 1 << i for i, c in enumerate(starts)}
    excluded = defaultdict[str, int](int, bits)
    for c, parents in upstream.items():
        for parent in parents:
            excluded[parent] |= excluded[c]
    changes = sorted(c for c in graph if forks.get(c) in bits)
    changes.extend(c for c, ps in upstream.items() if len(ps) == 1)
    ids: dict[str, str] = {}
    available = defaultdict[str, int](int)
    for row in _patch_ids(repo, changes).decode().splitlines():
        patch, commit = row.split()
        if commit in upstream:
            available[patch] |= ~excluded[commit]
        else:
            ids[commit] = patch
    accepted = boundary.copy()
    for c, parents in reversed(graph.items()):
        if (
            c in ids
            and forks.get(c) in bits
            and parents[0] in accepted
            and available[ids[c]] & bits[forks[c]]
        ):
            accepted.add(c)
    return (accepted - boundary) & tips


def _refs(repo: Path, warned: list[str] | None = None) -> bytes:
    from harness_core import damaged_names

    raw = read(
        repo,
        "for-each-ref",
        "--format=%(objectname)%00%(refname)%00%(upstream)%00%(symref)",
        "refs/heads",
        "refs/remotes",
        "refs/stash",
        warned=warned,
    )
    if not re.search(rb"^0+\0", raw, re.MULTILINE):
        return raw
    rows = {os.fsdecode(row.split(b"\0")[1]): row for row in raw.splitlines()}
    tips = {ref: row[: row.index(b"\0")].decode("ascii") for ref, row in rows.items()}
    said: list[str] = []
    kept = damaged_names.standing(tips, said if warned is None else warned)
    return b"".join(rows[ref] + b"\n" for ref in kept)


def stood(repo: Path, ref: str) -> str:
    """The last commit of a name by Git's log. Empty where that does not say it."""
    # What has hurt the file of the name can have hurt the log too.
    with suppress(OSError, ValueError):
        moves = [new for _, new, *_ in ref_moves(repo, ref) if new.strip("0")]
        return moves[-1] if moves else ""
    return ""


class Way(NamedTuple):
    """What is wrong with a name that Git leaves out, the command that helps, and what that does. Empty where none does."""

    said: str
    then: str = ""
    does: str = "brings it back"

    def __str__(self) -> str:
        return f"{self.said}: `{self.then}` {self.does}" if self.then else self.said


class Damaged(HarnessError):
    """Something depends on a name that Git cannot read. `way` says how it comes back."""

    def __init__(self, way: Way) -> None:
        super().__init__("parity_name_unreadable")
        self.way = way


def ref_inventory(
    repo: Path,
    inventory: bytes | None = None,
    *,
    broken: dict[str, Way] | None = None,
    decides: bool = False,
    remarks: list[str] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Read only direct local refs. Symbolic aliases such as origin/HEAD never count.

    `broken` gets each name that Git leaves out because it cannot read it, with what to do (`damaged_names.ways`). It is
    not the same as one that is not there. Whoever `decides` something by that says so. `remarks` gets what Git says and
    we do not know, which closes nothing."""
    warned: list[str] | None = None
    if inventory is None:
        warned = None if broken is None else []
        inventory = _refs(repo, warned)
    refs: dict[str, str] = {}
    upstreams: dict[str, str] = {}
    for row in inventory.splitlines():
        raw, ref, up, sym = os.fsdecode(row).split("\0")
        if not sym:
            refs[ref] = oid(raw)
            upstreams[ref] = up
    if broken is not None and warned is not None:
        broken |= _damaged(repo, warned, refs, decides, remarks)
    return refs, upstreams


def _damaged(
    repo: Path,
    warned: list[str],
    refs: Mapping[str, str],
    decides: bool,
    remarks: list[str] | None,
) -> dict[str, Way]:
    from harness_core import damaged_names

    found = damaged_names.ways(repo, warned, refs, decides=decides, remarks=remarks)
    return {
        r: way for r, way in found.items() if not re.fullmatch(REMOTE + ".+/HEAD", r)
    }


def line_override(settings: Row, repo_name: str) -> str:
    return settings["repos"].get(repo_name, settings.get("line", ""))


def resolve_line(
    refs: dict[str, str],
    upstreams: dict[str, str],
    root_ref: str,
    setting: str,
    broken: Collection[str],
) -> tuple[str | None, str]:
    """Resolve the cached line from a pinned root and the original policy override.

    One of the `broken` names is the line all the same if its turn comes. No other one takes its place. And while nobody
    can read the root's own branch, nobody knows what it follows. If there can be more than anybody sees, the line is the
    empty name (`damaged_names.REST`) as soon as it depends on a name that is missing."""
    rest = "" in broken
    if setting:
        line = REMOTE + setting.removeprefix(REMOTE)
        if rest and line not in (*refs, *broken):
            return "", "unreadable"
        return line, "unreadable" if line in broken else "config"
    if root_ref and root_ref in broken:
        return root_ref, "unreadable"
    if rest and root_ref and root_ref not in refs:
        return "", "unreadable"
    upstream = upstreams.get(root_ref, "")
    if upstream.startswith(REMOTE) and upstream in (*refs, *broken):
        return upstream, "upstream" if upstream in refs else "unreadable"
    if rest and upstream.startswith(REMOTE):
        return "", "unreadable"
    for line in FALLBACK_LINES:
        if line in refs or line in broken:
            return line, "fallback" if line in refs else "unreadable"
        if rest:
            return "", "unreadable"
    return None, "missing"


def deletion_base(ws: Path, repo: Path) -> tuple[str | None, str]:
    """Return the comparison tree and any configured line missing locally."""
    root = radar.canonical_workspace(repo)
    if (root / ".git").is_file():
        # A Git file still present after resolving linked checkouts gives us
        # no main checkout for the fork. The caller can still check HEAD.
        return None, ""
    broken: dict[str, Way] = {}
    refs, upstreams = ref_inventory(root, broken=broken, decides=True)
    checkout = worktrees(root)[0]
    override = line_override(policy(ws), root.name)
    branch = checkout.get("branch", "")
    line, _ = resolve_line(refs, upstreams, branch, override, broken)
    if line in broken:
        raise Damaged(broken[line])
    target = refs.get(line or "")
    if not target:
        # Without a line, only a linked checkout has a separate integration HEAD.
        if override or root == repo:
            return "HEAD", override
        target = checkout.get("HEAD")
    if not target:
        return "HEAD", ""
    bases = read(repo, "merge-base", "--all", "HEAD", target, missing=True)
    candidates = [oid(os.fsdecode(value)) for value in bases.splitlines()]
    return (candidates[0] if len(candidates) == 1 else None), ""


def dirty_entries(
    repo: Path, *, ignored: bool = False, directories: bool = False
) -> list[tuple[str, str]]:
    flags = ["--ignored=matching"] if ignored else []
    raw = read(
        repo,
        "status",
        "--porcelain=v1",
        "-z",
        "-unormal" if directories else "-uall",
        "--no-renames",
        "--ignore-submodules=none",
        *flags,
    )
    return [(os.fsdecode(r[3:]), r[:2].decode("ascii")) for r in raw.split(b"\0") if r]


class RefState(NamedTuple):
    """The first observation of one repository, before deciding which source counts."""

    raw: bytes
    refs: dict[str, str]
    upstreams: dict[str, str]
    trees: list[dict[str, str]]
    broken: dict[str, Way]
    remarks: list[str]


def read_refs(
    repo: Path, unit: UnitRefs | None = None, *, decides: bool = False
) -> RefState:
    """For one landing or close, and for whoever else `decides` something by them, also what Git does not say itself."""
    from harness_core import damaged_names

    # A close may already have read these to choose its source. Start
    # there so _recheck also sees a ref created during that choice.
    if unit and unit.initial and repo in unit.initial:
        return unit.initial[repo]
    warned: list[str] = []
    raw = _refs(repo, warned)
    refs, upstreams = ref_inventory(repo, raw)
    trees = worktrees(repo)
    broken = damaged_names.headless(trees)
    remarks: list[str] = []
    broken |= _damaged(repo, warned, refs, decides or unit is not None, remarks)
    return RefState(raw, refs, upstreams, trees, broken, remarks)


@dataclass(frozen=True)
class UnitRefs:
    """The operation's named inputs. No paths or ref names come from display rows."""

    source: str = ""
    into: str = ""
    checkout: Path | None = None
    item: Row | None = None
    initial: Mapping[Path, RefState] | None = None

    def dependencies(
        self,
        repo: Path,
        key: str,
        trees: list[dict[str, str]],
        refs: Mapping[str, str],
    ) -> tuple[set[str], set[str]] | None:
        names: set[str] = set()
        paths = {str(repo)}
        if self.item is not None:
            names.add("refs/stash")
            for source in self.item.get("scope", {}).get(key, ()):
                paths.add(source["checkout"])
                if source["branch"]:
                    names.add("refs/heads/" + source["branch"])
            if self.item.get("branch"):
                names.add("refs/heads/" + self.item["branch"])
        if self.checkout is not None:
            paths.update((str(self.checkout), str(self.checkout.parent / repo.name)))
        for is_source, spelling in ((True, self.source), (False, self.into)):
            if not spelling:
                continue
            if is_source:
                candidate = Path(os.path.abspath(spelling))
                options = (str(candidate), str(candidate / repo.name))
                paths.update(options)
                if any(t["worktree"] in options for t in trees):
                    continue
            # Revision expressions, abbreviated IDs and names outside the
            # inventoried namespaces cannot be reduced to a local branch.
            if (
                not re.fullmatch(r"[\w./-]+", spelling)
                or ".." in spelling
                or re.fullmatch(r"[a-fA-F0-9]{4,64}", spelling)
            ):
                return None
            if spelling.startswith(("refs/heads/", REMOTE)):
                names.add(spelling)
            elif spelling.startswith(("refs/", "heads/", "remotes/", "tags/")):
                return None
            else:
                # A tag or remote HEAD may satisfy a shorthand absent from
                # this inventory. Only narrow a known, unambiguous spelling.
                local, remote = "refs/heads/" + spelling, REMOTE + spelling
                if (local in refs) == (remote in refs):
                    return None
                names.update((local, remote))
        for t in trees:
            if t["worktree"] in paths and t.get("branch"):
                names.add(t["branch"])
            if t.get("branch") in names:
                paths.add(t["worktree"])
        return names, paths


def _recheck(
    repo: Path,
    inventory: bytes,
    initial_refs: Mapping[str, str],
    trees: list[dict[str, str]],
    override: str,
    unit: UnitRefs | None,
    result: Row,
) -> list[str]:
    """Two bulk reads even when many local refs or participants are present."""
    current, live = _refs(repo), worktrees(repo)
    selected = (
        unit.dependencies(repo, result["repo"], trees, initial_refs)
        if unit is not None
        else None
    )
    names, paths = selected if selected is not None else (set[str](), set[str]())
    if selected is not None:
        # A new upstream or higher-priority fallback can change which line wins.
        branch = trees[0].get("branch", "")
        if result["line"]:
            names.add(result["line"])
        if inventory != current:
            refs, upstreams = ref_inventory(repo, current)
            # A name that can no longer be read is a change in any case.
            line, _ = resolve_line(refs, upstreams, branch, override, ())
            if line:
                names.add(line)
        result["ref_scope"] = {"refs": sorted(names), "worktrees": sorted(paths)}
    if current == inventory and trees == live:
        return []

    def facts(raw: bytes, registrations: list[dict[str, str]]) -> Row:
        rows: Row = {}
        for record in raw.splitlines():
            _, raw_name, _, _ = record.split(b"\0")
            name = os.fsdecode(raw_name)
            if selected is None or name in names:
                rows[name] = record
        for t in registrations:
            path = t["worktree"]
            if selected is None or path in paths or t.get("branch") in names:
                rows[path] = t
        return rows

    before, after = facts(inventory, trees), facts(current, live)
    changed = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
    for registrations in (trees, live):
        for t in registrations:
            if t["worktree"] in changed and t.get("branch"):
                changed.add(t["branch"])
    return sorted(changed)


def topic_retry(workspace: Path | str) -> str:
    return shlex.join(["harness", "radar", "--check", "--workspace", str(workspace)])


def own_checkout(snapshot: Row, repo: Row) -> str:
    """The folder of one repository in the checkout the snapshot was asked for.

    A snapshot has the uncommitted files of every checkout, each with its `checkout`. A
    number about this checkout counts the files of this folder and no other.
    """
    inner = Path(repo["path"]).relative_to(snapshot["canonical_workspace"])
    return str(Path(snapshot["workspace"]) / inner)


def own_damage(snapshot: Row) -> list[str]:
    """How the branch of this very checkout comes back, where Git cannot read it."""
    found: list[str] = []
    for repo in snapshot["repos"]:
        here = own_checkout(snapshot, repo)
        on = {t["path"]: t["branch"] for t in (repo, *repo["worktrees"])}.get(here)
        if way := repo["damaged"].get(on):
            found.append(f"{way}.")
    return found


def about_here(snapshot: Row, issue: Row) -> bool:
    """Whether an issue is about this checkout or about the whole workspace, and not about another checkout."""
    folder = issue.get("checkout")
    return folder is None or folder in {
        own_checkout(snapshot, repo) for repo in snapshot["repos"]
    }


def _item_line(
    ws: Path,
    repo: Path,
    name: str,
    unit: UnitRefs | None,
    line: str | None,
    refs: Mapping[str, str],
) -> tuple[str, str] | None:
    """A landing fixes the destination. Pushing a topic upstream alone never does."""
    if unit is None or unit.item is None:
        return None
    recorded: object = unit.item.get("landed_on", {})
    if not isinstance(recorded, dict):
        raise HarnessError("parity_line_missing")
    if name in recorded:
        saved = cast(Row, recorded)[name]
        if (
            not isinstance(saved, str)
            or not saved.startswith(REMOTE)
            or "/" not in saved.removeprefix(REMOTE)
        ):
            raise HarnessError("parity_line_missing")
        return saved, "landed_on"
    if not line or line in FALLBACK_LINES:
        return None
    bound = {s["branch"] for s in unit.item.get("scope", {}).get(name, ())}
    if line.removeprefix(REMOTE).partition("/")[2] not in bound:
        return None

    from harness_core import proof_plan

    trusted = REMOTE + proof_plan.approved_settings(ws, [repo])[repo].line
    if trusted not in refs:
        return line, "untrusted"
    return (trusted, "approved") if trusted != line else None


def _in_the_way(
    repo: Path,
    name: str,
    line: str | None,
    unit: UnitRefs | None,
    trees: list[dict[str, str]],
    refs: Mapping[str, str],
    broken: Mapping[str, Way],
) -> list[tuple[str, str, list[str], str, str]]:
    """The names that nobody can read, or for one landing or close those that it depends on. The line is always that.

    Each as an issue: its code, the command, the name and what is wrong. The last is both in one sentence."""
    from harness_core.damaged_names import REST, shown

    named = unit.dependencies(repo, name, trees, refs) if unit and broken else None
    own: Collection[str | None] = broken.keys()
    if named is not None:
        names, folders = named
        own = {line, *names, *folders}
        # What nobody sees can only be one that is missing. Most repositories have no stash, and Git takes a branch before
        # a line that is called the same.
        spare = {
            REMOTE + ref.removeprefix("refs/heads/") for ref in names & refs.keys()
        }
        if {line, *names} - {*refs, *spare, "refs/stash"}:
            own.add(REST)
    look = shlex.join(["git", "-C", str(repo), "refs", "verify"])
    # Who knows no name of it can rely on nothing that is missing.
    codes = {line: "line_missing", REST: "names_unreadable"}
    return [
        (
            codes.get(ref, "name_unreadable"),
            way.then or look,
            [shown(ref) or "?"],
            way.said,
            str(way),
        )
        for ref, way in broken.items()
        if ref in own
    ]


def _without_line(
    repo: Path,
    result: Row,
    issue: Callable[..., None],
    refs: Mapping[str, str],
    line: str | None,
    source: str,
    branch: str,
    override: str,
) -> None:
    """What is to be done where the line is not here: fetch it, or publish one."""
    cmd, head = "git -C " + shlex.quote(str(repo)) + " ", result["head_oid"] or ""
    if source == "landed_on" and line:
        remote, _, target = line.removeprefix(REMOTE).partition("/")
        fetch = ["git", "-C", str(repo), "fetch", remote]
        renamed = shlex.join([*fetch, f"<new-name>:{line}"])
        issue(
            "line_missing",
            shlex.join([*fetch, f"refs/heads/{target}:{line}"]),
            message=f"The recorded landing line {line} is missing locally."
            f" If the branch was renamed, fetch its new name with `{renamed}`."
            " Otherwise fetch the recorded branch.",
        )
    elif not override:
        remotes = read(repo, "remote").splitlines()
        result["line_source"] = "line_unpublished" if remotes else "no_remote"
        result["local_branches_absent_remote"] = sum(
            1 for k in refs if k.startswith("refs/heads/")
        )
        if remotes and not head.strip("0"):
            issue("head_unknown", cmd + "status --short --untracked-files=all")
        elif remotes:
            remote = (
                "origin"
                if b"origin" in remotes
                else os.fsdecode(remotes[0])
                if len(remotes) == 1
                else ""
            )
            if not remote or not branch:
                issue(
                    "line_missing",
                    cmd + "remote -v",
                    message="Select a remote and root branch.",
                )
            else:
                result["push_command"] = shlex.join(
                    ["git", "-C", str(repo), "push", remote, "HEAD:" + branch]
                )
                result["ahead"] = int(read(repo, "rev-list", "--count", head, "--"))
                result["behind"] = 0
                issue(
                    "ahead",
                    result["push_command"],
                    count=result["ahead"],
                    message="Line unpublished. Linked checkouts can inherit unpublished commits.",
                )


def _scan(
    repo: Path,
    here: Path,
    ws: Path,
    settings: Row,
    claims: Sequence[radar.ClaimRecord],
    cutoff: int,
    now: int,
    advisory: bool,
    comparison: TopicComparison,
    unit: UnitRefs | None,
) -> Row:
    # Settings name a repository by its folder, and everything else by its key.
    folder, name = repo.name, radar.repo_key(repo, ws)
    prefix = "" if repo == ws else folder + "/"
    result: Row = {
        "repo": name,
        "path": str(repo),
        "line": None,
        # As long as nothing says it, also where the scan ends before that.
        "line_source": "unknown",
        "line_oid": None,
        "head_oid": None,
        "branch": None,
        "ahead": None,
        "behind": None,
        "stash_count": None,
        "oldest_unowned_age_s": None,
        "age_incomplete": False,
        "local_branches_absent_remote": None,
        "remote_freshness": "unverified",
        # The caller's own checkout of it. None where the caller's folder has none.
        "here": {"branch": None, "behind": None},
        "dirty": [],
        "branches": [],
        "worktrees": [],
        # How each branch comes back that Git cannot read, by its name.
        "damaged": {},
        # Where there can be more than anybody sees, and it matters here.
        "doubt": "",
        # What Git says and we do not know. It closes nothing.
        "remarks": [],
        "issues": [],
    }

    def issue(
        code: str,
        command: str,
        items: Sequence[str] = (),
        *,
        message: str = "",
        count: int | None = None,
        checkout: Path | None = None,
    ) -> None:
        result["issues"].append(
            {
                "code": "parity_" + code,
                "repo": name,
                "paths": list(items),
                "display_limit": settings["display_limit"],
                "next_command": command,
                "count": len(items) if count is None else count,
                "message": message,
                **({"checkout": str(checkout)} if checkout is not None else {}),
            }
        )

    cmd = "git -C " + shlex.quote(str(repo)) + " "
    status = cmd + "status --short --untracked-files=all"
    try:
        checked_checkout(repo, main=repo)
        # A hook only shows, and has no time.
        state = read_refs(repo, unit, decides=not advisory)
        inventory, refs, upstreams, trees, broken, result["remarks"] = state
        root = trees[0]
        branch = root.get("branch", "")
        head = root.get("HEAD", "")
        result.update(
            branch=branch.removeprefix("refs/heads/") or None, head_oid=head or None
        )
        override = line_override(settings, folder)
        line, source = resolve_line(refs, upstreams, branch, override, broken)
        if override and line not in (*refs, *broken):
            issue(
                "config_invalid",
                "harness doctor --workspace " + shlex.quote(str(ws)),
                message="parity.repos." + folder
                if folder in settings["repos"]
                else "parity.line",
            )
        if destination := _item_line(ws, repo, name, unit, line, refs):
            line, source = destination
            override = line
            if source == "untrusted":
                issue(
                    "line_missing",
                    cmd + "remote -v",
                    message=f"{line} is the item's source. No trusted destination is known.",
                )
        for told in _in_the_way(repo, name, line, unit, trees, refs, broken):
            issue(*told[:3], message=told[3])
            result["damaged"][told[2][0]] = told[4]
            if told[0] == "names_unreadable":
                result["doubt"] = told[4]
        base = refs.get(line or "")
        result.update(line=line or None, line_source=source, line_oid=base)
        if line in broken:
            result["line_source"] = "unreadable"
        elif not base or not line:
            _without_line(repo, result, issue, refs, line, source, branch, override)
        else:
            remote, _, target = line.removeprefix(REMOTE).partition("/")
            result["push_command"] = shlex.join(
                ["git", "-C", str(repo), "push", remote, "HEAD:refs/heads/" + target]
            )
            if not head.strip("0"):
                issue("head_unknown", status)
            else:
                ahead, behind = ahead_behind(repo, head, base)
                result.update(ahead=ahead, behind=behind)
                if ahead:
                    issue(
                        "ahead",
                        cmd + "log --oneline " + base + "..HEAD",
                        count=ahead,
                        message="New linked checkouts can inherit unpublished commits.",
                    )
                if behind:
                    issue(
                        "behind",
                        shlex.join(["git", "-C", str(repo), "fetch", remote]),
                        count=behind,
                        message="cached " + line,
                    )
            absent = sorted(
                k[11:]
                for k in refs
                if k.startswith("refs/heads/")
                and REMOTE + remote + "/" + k[11:] not in refs
            )
            result.update(
                local_branches_absent_remote=len(absent), absent_branch_names=absent
            )
        if not advisory and history_cut(repo):
            issue(
                "scan_failed",
                cmd + "fetch --unshallow",
                message="the history here is cut (a shallow clone)",
            )
        stashes = (
            len(read(repo, "reflog", "show", "--format=%H", "refs/stash").splitlines())
            if "refs/stash" in refs
            else 0
        )
        if not stashes and "refs/stash" in refs:
            issue(
                "scan_failed", cmd + "stash list", message="stash history unavailable"
            )
        else:
            result["stash_count"] = stashes
        if stashes:
            issue(
                "stash",
                cmd + "stash list",
                count=stashes,
                message="Review with checkout-audit.",
            )
        heads = {k[11:]: v for k, v in refs.items() if k.startswith("refs/heads/")}
        merged: set[str] = (
            {
                os.fsdecode(r)[11:]
                for r in read(
                    repo,
                    "for-each-ref",
                    "--merged=" + base,
                    "--format=%(refname)",
                    "refs/heads",
                ).splitlines()
            }
            if base and comparison != "not_requested"
            else set()
        )
        protected = PROTECTED_BRANCHES | {branch.removeprefix("refs/heads/")}
        if line:
            protected = protected | {line.removeprefix(REMOTE).partition("/")[2]}
        matches: set[str] = set()
        unknown: set[str] = set()
        if base and comparison == "requested":
            topics = heads.keys() - merged - protected
            if topics:
                try:
                    matches = patch_matches(repo, base, {heads[b] for b in topics})
                except (HarnessError, OSError, ValueError) as exc:
                    # An advisory comparison failure cannot erase physical evidence.
                    if isinstance(exc, UnsafeCheckout):
                        raise
                    unknown = topics
                    cause = (
                        exc.code
                        if isinstance(exc, HarnessError)
                        else type(exc).__name__
                    )
                    issue(
                        "patch_unavailable",
                        topic_retry(ws),
                        sorted(unknown),
                        message=(
                            f"{cause}. Patch comparison needs historical blobs locally. "
                            "If this clone omits them, use a complete checkout before retrying"
                        ),
                    )

        def kind(b: str) -> str:
            if b in merged:
                return "merged"
            if b in unknown:
                return "unknown"
            if heads.get(b) in matches:
                return "advisory_patch_equivalent"
            return "unmerged" if base and comparison != "not_requested" else "unknown"

        owners = defaultdict[tuple[str, str], list[str]](list)
        live = defaultdict[str, set[str]](set)
        last: dict[tuple[str, str], str] = {}
        for c in claims:
            if not c.path.startswith(prefix):
                continue
            key = c.checkout, c.path
            last.setdefault(key, c.thread_id)
            if c.updated_at >= cutoff:
                if not c.checkout:
                    result["unknown_claims"] = True
                else:
                    owners[key].append(c.thread_id)
                    live[c.checkout].add(c.thread_id)
        occupied: dict[str, Row] = {}
        ages: list[int] = []
        # What the caller's folder has checked out, which is the root's only in the root.
        own = next((t for t in trees if Path(t["worktree"]) == here), None)
        here_behind = None
        if own and base and own.get("HEAD", "").strip("0"):
            here_behind = (
                result["behind"]
                if own is root
                else len(outside(repo, [base], [own["HEAD"]]))
            )
        result["here"] = own and {
            "branch": own.get("branch", "").removeprefix("refs/heads/") or None,
            "behind": here_behind,
        }
        selected = (
            unit.dependencies(repo, name, trees, refs)
            if unit and unit.item is not None
            else None
        )
        for idx, t in enumerate(trees):
            path = Path(t["worktree"])
            if selected and path != here and str(path) not in selected[1]:
                continue
            b = t.get("branch", "").removeprefix("refs/heads/")
            missing = "prunable" in t or not os.path.lexists(path)
            if idx and not advisory:
                try:
                    if "prunable" in t and not os.path.lexists(path):
                        checked_path(path, allow_missing=True)
                    else:
                        checked_checkout(path, main=repo)
                except UnsafeCheckout as exc:
                    issue(
                        "unsafe_checkout",
                        exc.issue()["next_command"],
                        [str(exc.path)],
                        message=exc.reason,
                    )
                    missing = True
            checkout = str(path if not prefix else path.parent)
            # A hook looks at one checkout, the one it runs in.
            if advisory and path != here:
                continue
            entries = dirty_entries(path, directories=advisory) if not missing else []
            unowned: list[str] = []
            lying: list[int] = []
            unknown_age = False
            for rel, code in entries:
                key = checkout, prefix + rel
                claimed = owners.get(key, [])
                age = None
                if not claimed:
                    unowned.append(key[1])
                    try:
                        age = now - int((path / rel).lstat().st_mtime)
                    except FileNotFoundError, NotADirectoryError:
                        age = None
                    if age is not None and age >= 0:
                        lying.append(age)
                    else:
                        age = None
                        unknown_age = True
                result["dirty"].append(
                    {
                        "path": key[1],
                        "checkout": str(path),
                        "code": code,
                        "owners": claimed,
                        "last_owner": last.get(key) or last.get(("", key[1])),
                        "age_s": age,
                    }
                )
            if unowned:
                oldest = str(max(lying)) + "s" if lying else "unknown"
                if unknown_age:
                    oldest += " (partial)"
                previous = next(
                    (
                        d["last_owner"]
                        for d in result["dirty"]
                        if d["checkout"] == str(path)
                        and not d["owners"]
                        and d["last_owner"]
                    ),
                    "unknown",
                )
                # Each checkout is an issue of its own: the command shows the files only there.
                issue(
                    "unowned_dirty",
                    shlex.join(
                        ["git", "-C", str(path)]
                        + ["status", "--short", "--untracked-files=all"]
                    ),
                    unowned,
                    message=f"Oldest mtime age {oldest}, last claim {previous}. Review with checkout-audit.",
                    checkout=path,
                )
            ages.extend(lying)
            result["age_incomplete"] |= unknown_age
            if not idx or advisory:
                continue
            holders = sorted(live.get(checkout, set()))
            mk = "prunable" if missing else kind(b)
            wt: Row = {
                "repo": name,
                "repo_path": str(repo),
                "name": b,
                "branch": b,
                "path": str(path),
                "oid": t.get("HEAD"),
                "merge_kind": mk,
                "reason": mk,
                "protected": b in protected,
                "owners": holders,
                "leftover": not holders
                or mk in ("merged", "advisory_patch_equivalent"),
                "clean": not entries and not missing,
                "locked": "locked" in t,
                "safe_to_remove": bool(
                    b
                    and b not in protected
                    and not holders
                    and kind(b) == "merged"
                    and (not missing or "prunable" in t and not os.path.lexists(path))
                    and not entries
                    and "locked" not in t
                ),
            }
            result["worktrees"].append(wt)
            if b:
                occupied[b] = wt
        result["oldest_unowned_age_s"] = max(ages, default=None)
        if advisory:
            return result
        for b, tip in heads.items():
            mk = kind(b)
            linked = occupied.get(b, {})
            holders = linked.get("owners", [])
            result["branches"].append(
                {
                    "repo": name,
                    "repo_path": str(repo),
                    "name": b,
                    "branch": b,
                    "path": linked.get("path"),
                    "oid": tip,
                    "base_ref": line,
                    "checked_out_in_worktree": bool(linked) or b == result["branch"],
                    "merge_kind": mk,
                    "protected": b in protected,
                    "owners": holders,
                    "leftover": b not in protected
                    and (not holders or mk in ("merged", "advisory_patch_equivalent")),
                    "safe_to_remove": b not in protected
                    and not holders
                    and not linked
                    and mk == "merged",
                }
            )
        for group, key in (("worktrees", "path"), ("branches", "branch")):
            leftovers = [
                x[key] for x in result[group] if x["leftover"] and not x["owners"]
            ]
            if leftovers:
                issue(
                    group[:-1] + "_leftover"
                    if group == "worktrees"
                    else "branch_leftover",
                    cmd + ("worktree list" if group == "worktrees" else "branch -vv"),
                    leftovers,
                    message="Review with checkout-audit.",
                )
        changed = _recheck(repo, inventory, refs, trees, override, unit, result)
        if changed:
            issue(
                "changed_during_scan",
                topic_retry(ws),
                changed,
                message="Ref or registration changed. Retry after checking the new state",
            )
    except UnsafeCheckout as exc:
        result["issues"].append(exc.issue())
    except (HarnessError, OSError, ValueError, KeyError) as exc:
        # What is in here by now is no answer about this repository.
        result["unread"] = True
        issue(
            "scan_failed",
            status,
            message=exc.code if isinstance(exc, HarnessError) else type(exc).__name__,
        )
    return result


def leftovers_snapshot(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    now: int | None = None,
    claims: Sequence[radar.ClaimRecord] | None = None,
    lease_minutes: int | None = None,
    advisory: bool = False,
    topics: TopicComparison = "requested",
    unit: UnitRefs | None = None,
    only: Collection[Path] | None = None,
    shown: bool = False,
) -> Row:
    """What is open in the repositories of a workspace, or in `only` some of them.

    The settings and the claims are always those of the whole workspace. If it is only `shown`, one that is broken is
    named and hides none of the others. Whoever decides something by it gets none of them then.
    """
    if unit is not None and (topics != "ancestry" or advisory):
        raise HarnessError("parity_invalid_unit_scope")
    if topics not in ("not_requested", "ancestry", "requested"):
        raise HarnessError("parity_invalid_topic_comparison")
    # Hooks never walk topic history, even if a caller requests comparisons.
    comparison = "not_requested" if advisory else topics
    try:
        asked, broken = usable(workspace, children=only is None)
        for exc in () if shown else broken.values():
            raise exc
        ws = radar.canonical_workspace(asked)
    except UnsafeCheckout as exc:
        return {
            "workspace": str(workspace),
            "canonical_workspace": str(workspace),
            "enforce": True,
            "regenerable_dirs": [],
            "display_limit": DEFAULT_DISPLAY_LIMIT,
            "compact_directories": advisory,
            "topic_comparison": comparison,
            "ready": False,
            "complete": False,
            "issues": [exc.issue()],
            "repos": [],
        }
    ts = int(time.time()) if now is None else now
    if only is not None:
        repos = [repo for repo in radar.discover_repos(ws) if repo in only]
    else:
        try:
            repos = members(ws)
        except HarnessError:
            # The scan of the workspace itself says what Git cannot read there.
            repos = radar.discover_repos(ws)
    repos = [repo for repo in repos if asked / repo.relative_to(ws) not in broken]
    issues = [_issue(repo, exc) for repo, exc in broken.items()]
    try:
        settings: Row = policy(ws)
        # A member's inherited policy may configure other members too, and submodules.
        source = workspace_policy.discover_policy(ws)
        names = {r.name for r in radar.discover_repos(source.parent if source else ws)}
        for key in settings["repos"]:
            if key not in names:
                raise HarnessError(
                    "parity_config_invalid", detail={"key": "parity.repos." + key}
                )
    except HarnessError as exc:
        issues.append(
            {
                "code": exc.code,
                "repo": ws.name,
                "count": 1,
                "paths": [],
                "message": exc.said.removesuffix(".")
                if isinstance(exc, workspace_policy.InDoubt)
                else str(exc),
                "next_command": shlex.join(
                    ["harness", "doctor", "--workspace", str(ws)]
                ),
            }
        )
        settings = validate_parity({})
    if claims is None or lease_minutes is None:
        claims, cfg = radar.active_claims(config, ws, now=ts, include_expired=True)
        lease_minutes = int(cfg["lease_minutes"])
    cutoff = ts - lease_minutes * 60
    records = claims

    def scan(repo: Path) -> Row:
        here = asked / repo.relative_to(ws)
        return _scan(
            repo, here, ws, settings, records, cutoff, ts, advisory, comparison, unit
        )

    if len(repos) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(repos))) as pool:
            result = list(pool.map(scan, repos))
    else:
        result = [scan(repo) for repo in repos]
    for r in result:
        issues.extend(r["issues"])
    if not repos and not broken:
        issues.append(
            {
                "code": "parity_no_repositories",
                "repo": ws.name,
                "count": 0,
                "paths": [],
                "message": "No Git repositories found.",
                "next_command": shlex.join(["git", "-C", str(ws), "status"]),
            }
        )
    return {
        "workspace": str(workspace),
        "canonical_workspace": str(ws),
        "enforce": settings["enforce"],
        "display_limit": settings["display_limit"],
        "regenerable_dirs": settings["regenerable_dirs"],
        "compact_directories": advisory,
        "topic_comparison": comparison,
        "ready": not issues and not advisory,
        "complete": not advisory and not _incomplete(issues),
        "issues": issues,
        "repos": result,
    }


def _incomplete(issues: Sequence[Row]) -> bool:
    return any(
        is_config_error(i["code"])
        or i["code"]
        in {
            "parity_unsafe_checkout",
            "parity_line_missing",
            "parity_names_unreadable",
            "parity_head_unknown",
            "parity_scan_failed",
            "parity_changed_during_scan",
            "parity_no_repositories",
        }
        for i in issues
    )


def of_one(snapshot: Row, repo: Row) -> Row:
    """The snapshot as if this repository alone had been asked for.

    What is wrong in the settings of the workspace stays. What is wrong in a neighbour
    is not in it.
    """
    others = [i for r in snapshot["repos"] if r is not repo for i in r["issues"]]
    issues = [i for i in snapshot["issues"] if i in repo["issues"] or i not in others]
    advisory = snapshot["compact_directories"]
    return {
        **snapshot,
        "ready": not issues and not advisory,
        "complete": not advisory and not _incomplete(issues),
        "issues": issues,
        "repos": [repo],
    }


def _supports_topics(snapshot: Row, *, require_patches: bool) -> bool:
    # Legacy summaries without a level were either full or advisory.
    level = snapshot.get("topic_comparison", "requested")
    return not snapshot.get("compact_directories") and (
        level == "requested" or (level == "ancestry" and not require_patches)
    )


def _scoped(snapshot: Row) -> bool:
    return any("ref_scope" in repo for repo in snapshot["repos"])


def require_workspace(snapshot: Row) -> None:
    if _scoped(snapshot):
        raise HarnessError("parity_workspace_evidence_required")


def full_inventory(snapshot: Row, *, require_patches: bool = True) -> bool:
    """Check physical completeness and the decision's required topic evidence."""
    return (
        snapshot["complete"]
        and (not require_patches or not _scoped(snapshot))
        and _supports_topics(snapshot, require_patches=require_patches)
    )


def unit_snapshot(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    now: int | None = None,
    unit: UnitRefs = UnitRefs(),
    only: Collection[Path] | None = None,
) -> Row:
    """Verify the level here. Callers handle physical issues for the affected members."""
    snap = leftovers_snapshot(
        config, workspace, now=now, topics="ancestry", unit=unit, only=only
    )
    if not _supports_topics(snap, require_patches=False):
        raise HarnessError("parity_topic_evidence_required")
    return snap


def describe(issue: Row, *, full: bool = False, include_repo: bool = True) -> str:
    paths_list = cast(list[str], issue["paths"])
    sample = paths_list if full else paths_list[: issue.get("display_limit", 3)]
    return " ".join(
        x
        for x in (
            issue["repo"] if include_repo else "",
            issue["code"],
            str(issue["count"]),
            ", ".join(repr(p) for p in sample),
            f"({len(paths_list) - len(sample)} more)"
            if len(paths_list) > len(sample)
            else "",
            issue["message"],
        )
        if x
    )


def stale(snapshot: Row) -> list[Row]:
    return [
        wt
        for r in snapshot["repos"]
        for wt in r["worktrees"]
        if wt["leftover"]
        and not wt["owners"]
        and (wt["clean"] or wt["merge_kind"] == "prunable")
    ]


def task_folder(folder: Path, config: paths.HarnessPaths) -> Path | None:
    """Return the registered worktrees root only for its direct project/task children."""
    parent = paths.t3_home(home=config.home) / "worktrees"
    if (
        folder.name.startswith("t3-")
        and folder.parent.parent == parent
        and folder.resolve() == folder
    ):
        return parent
    return None


def safe_checkout(root: Path, *, include_ignored: bool = False) -> bool:
    return not dirty_entries(root, ignored=include_ignored) and checkout_idle(root)


def checkout_idle(root: Path) -> bool:
    """Check Git operations and hidden index flags separately from unrelated edits."""
    gitdir = Path(
        os.fsdecode(read(root, "rev-parse", "--absolute-git-dir").removesuffix(b"\n"))
    )
    if any(
        (gitdir / n).exists()
        for n in (
            "index.lock",
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "rebase-apply",
            "rebase-merge",
            "sequencer",
            "BISECT_LOG",
        )
    ):
        return False
    return not any(
        x[:1].islower() or x[:1] == b"S"
        for x in read(root, "ls-files", "-v", "-z").split(b"\0")
    )


def display_snapshot(snapshot: Row) -> Row:
    """Limit presentation only. Callers making decisions retain every exact path."""
    limit = int(snapshot["display_limit"])

    def issue_row(issue: Row) -> Row:
        return {
            **issue,
            "paths": issue["paths"][:limit],
            "omitted_paths": max(0, len(issue["paths"]) - limit),
        }

    def repo_row(repo: Row) -> Row:
        return {
            **repo,
            "dirty_count": len(repo["dirty"]),
            "dirty": repo["dirty"][:limit],
            "omitted_dirty": max(0, len(repo["dirty"]) - limit),
            "issues": [issue_row(i) for i in repo["issues"]],
        }

    return {
        **snapshot,
        "repos": [repo_row(r) for r in snapshot["repos"]],
        "issues": [issue_row(i) for i in snapshot["issues"]],
    }


def cleanup_contents(
    root: Path, regenerable_dirs: Sequence[str]
) -> tuple[list[str], list[str]]:
    """Git removes ignored files too. Only allow actual ignored build directories."""
    generated: set[str] = set()
    protected: list[str] = []
    allowed = set(regenerable_dirs)
    for path, code in dirty_entries(root, ignored=True):
        # Only a trailing slash proves Git matched the directory itself.
        # An ignored file may live inside a tracked directory with a build name.
        if code == "!!" and path.endswith("/") and Path(path).name in allowed:
            directory = path.removesuffix("/")
            target = checked_path(root / directory)
            if target.is_dir():
                generated.add(directory)
                continue
        protected.append(path)
    return sorted(generated), protected
