"""The code of a thread that moves, on the machine it leaves: what it is, how it travels, and how its folder is held still.

T3 moves a folder only if no repository in it has open work, and only if the folder is a repository itself. So for the
two seconds in which T3 packs, the open work of each repository stands under HEAD as a commit, and a small Git folder
lies on top. No file is touched for that, no branch moves, and the index is put aside whole. `thaw` puts everything
back, from any point at which this was cut off.
"""

import json
import os
import re
import secrets
import select
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from typing import Any, Final

from harness_core import hidden_files, own_changes, parity
from harness_core._directories import directory
from harness_core._directories import key as file_key
from harness_core.errors import HarnessError
from harness_core.leak.repository import GIT_S, offline
from harness_core.move_there import (
    AREA,
    KEPT,
    NOTE,
    No,
    is_repo,
    printable,
    private_index,
    read,
    run_git,
    same_place,
    unfinished,
    work_tree,
    worktrees,
)
from harness_core.processes import finish_group
from harness_core.skills.tree import read as read_file

# What the scripts of 24 December 2026 left in the folders they moved.
_OLD_NOTE: Final = ".t3-move"
_KEPT_INDEX: Final = "harness-move-index"
_MARK: Final = "harness-move"
HALF: Final = {
    "MERGE_HEAD": "a merge",
    "CHERRY_PICK_HEAD": "a cherry-pick",
    "REVERT_HEAD": "a revert",
    "rebase-merge": "a rebase",
    "rebase-apply": "a rebase",
    "BISECT_LOG": "a bisect",
}
_OWN: Final = (
    "-c",
    "user.name=harness move",
    "-c",
    "user.email=harness-move@localhost",
)
# What can be made again, and is large.
CACHES: Final = frozenset(
    "node_modules .venv venv .next __pycache__ .ruff_cache .mypy_cache .pytest_cache .turbo".split()
)
NO_FOLDER: Final = (
    "This thread works in the project's own folder and not in one of its own. Its agent has to call "
    "`t3_worktree_handoff` first: that gives the thread a folder and keeps its history. Then ask again. "
    "Work of other people that lies open in the project's folder stays there."
)
_ID: Final = re.compile(r"\b[0-9a-f]{7,64}\b")
_LINK: Final = "160000"
_SHOWN: Final = 5
_MADE_ON: Final = re.compile(r"(?:WIP on|On) (.+?): ")
# How far back the history of a folder is searched for commits that nothing else holds.
_REFLOG: Final = 500

type Source = tuple[hidden_files.IndexStamp, Path]
_CHANGED: Final = (
    "The thread's checkout or its registration changed. Check the folder and try again."
)


def registration(
    folder: Path, stamp: hidden_files.IndexStamp, *, head: bool = False
) -> str:
    """The last identity key is HEAD. Keep it for release and for reading the previous version's pin."""
    stable = stamp._replace(
        directory=stamp.directory[-2:],
        identity=stamp.identity if head else stamp.identity[:-1],
        index_key=(),
    )
    return sha256(json.dumps([folder, stable], default=str).encode()).hexdigest()


def pin(record: dict[str, Any], folder: Path, before: hidden_files.IndexStamp) -> None:
    """Keep enough local evidence to recognize the store even after Git removes this slot."""
    if before.folder == before.root / ".git":
        raise No(NO_FOLDER)
    record["checkout"] = registration(folder, before)
    record["source_head"] = registration(folder, before, head=True)
    slot = before.folder
    name = sha256(os.fsencode(slot.name)).hexdigest()
    record["source_slot"] = [name, before.identity[-2][-1]]
    record["source_store"] = _store_proof(
        record, folder, before.root, slot.parents[2], before.identity[-4]
    )


def _store_proof(
    record: Mapping[str, Any],
    folder: Path,
    root: Path,
    project: Path,
    store: tuple[int, ...],
) -> str:
    proof = (
        str(folder),
        str(root),
        str(project),
        store,
        record["source_slot"],
        record["checkout"],
    )
    return sha256(json.dumps(proof).encode()).hexdigest()


def entry(folder: Path, record: Mapping[str, Any]) -> Source | None:
    """Only a link-free container can be explored without first proving a Git registration."""
    name = record.get("folder", str(folder))
    if not isinstance(name, str) or str(folder) != name.rstrip("/"):
        raise No(_CHANGED)
    if "checkout" in record or record.get("kind") == "one":
        return _source(folder, check(record))
    try:
        parity.checked_path(folder)
    except parity.UnsafeCheckout:
        # Only the moving proof can admit a link, including one earlier in the name.
        return _source(folder)
    return _source(folder) if os.path.lexists(folder / ".git") else None


def check(
    record: Mapping[str, Any], *, folder: Path | None = None
) -> hidden_files.IndexStamp | None:
    """Keep the first registration, even if another checkout stands on exactly the same commit."""
    if record.get("kind") == "many" and "checkout" not in record:
        return None
    try:
        at = Path(record["folder"])
        (row,) = record["repos"]
        before = _index(at)
        if (
            record.get("kind") != "one"
            or (folder is not None and at != folder)
            or row["path"] != str(before.root)
            or before.folder == before.root / ".git"
            or not before.index_key
            or record.get("top")
            or record["project"] != str(before.folder.parents[2])
        ):
            raise No(_CHANGED)
        if "checkout" in record:
            legacy = "source_head" not in record
            if (
                record["checkout"] != registration(at, before, head=legacy)
                or not legacy
                and not re.fullmatch("[0-9a-f]{64}", record["source_head"])
                or "release" in record
                and (legacy or not re.fullmatch("[0-9a-f]{64}", record["release"]))
            ):
                raise No(_CHANGED)
        else:
            # Old records can prove only a physical path whose registration predates the request.
            old = record["old"][-1]
            evidence = (
                at / ".git",
                before.folder / "gitdir",
                before.folder / "commondir",
                before.folder / "HEAD",
            )
            if (
                "source_head" in record
                or "release" in record
                or at != before.root
                or old["path"] != str(at)
                or old["real"] != str(at)
                or not all(one.lstat().st_ctime <= record["at"] for one in evidence)
            ):
                raise No(_CHANGED)
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise No(_CHANGED) from exc
    return before


def find(folder: Path, *, source: Source | None = None) -> tuple[str, list[Path]]:
    """`one` repository, or a plain folder with `many`. A folder that has moved before has our small Git folder on top."""
    at = folder
    source = source or entry(at, {})
    if source:
        unchanged(folder, source[0])
        folder = source[0].root
    if came := unfinished(folder):
        raise No(
            f"This thread came from {came['from']}, and its folder here is not complete yet. "
            f"First: `harness move finish {came['move']}`"
        )
    below = sorted(
        one
        for one in folder.iterdir()
        if one.is_dir(follow_symlinks=False) and is_repo(one)
    )
    if not source:
        if below:
            return "many", below
        raise No(
            f"There is no repository in {folder}, so there is nothing T3 could move."
        )
    unchanged(at, source[0])
    holds = set(run_git(folder, "ls-files").splitlines())
    unchanged(at, source[0])
    if below and holds <= {NOTE, _OLD_NOTE}:
        if at != folder:
            raise No(
                "A linked folder around several repositories cannot be moved through an alias."
            )
        return "many", below
    if holds and holds <= {NOTE, _OLD_NOTE}:
        raise No(
            f"{folder} holds only the note of an earlier move, and none of the repositories. They have to come first."
        )
    return "one", [folder]


def beside(kind: str, folder: Path, project: Path) -> list[str]:
    """What lies in the thread's folder and is no repository: it goes along with the notes. A link to the same thing in
    the project's folder is made anew over there."""
    if kind != "many":
        return []
    return sorted(
        one.name
        for one in folder.iterdir()
        if not (one.name in CACHES or is_repo(one))
        and one.name not in (".git", NOTE)
        and not one.name.startswith(_OLD_NOTE)
        and not (one.is_symlink() and _shared(one, project))
    )


def _shared(link: Path, project: Path) -> bool:
    goal, own = link.parent / link.readlink(), project / link.name
    return goal == own or same_place(goal, own)


def linked(kind: str, folder: Path, project: Path) -> list[str]:
    """Repositories that the thread only reads: T3 links them from the project's own folder."""
    if kind != "many":
        return []
    return sorted(
        one.name
        for one in folder.iterdir()
        if one.is_symlink() and (one / ".git").exists() and _shared(one, project)
    )


def _git_folder(repo: Path) -> Path:
    return Path(run_git(repo, "rev-parse", "--absolute-git-dir"))


def unchanged(
    folder: Path, before: hidden_files.IndexStamp, *, commit: str = ""
) -> None:
    now = _index(folder)
    if now != before:
        if registration(folder, now) != registration(folder, before):
            raise No(_CHANGED)
        raise Again("somebody worked in the checkout during the scan.")
    if (
        commit
        and run_git(before.root, "rev-parse", "--verify", "HEAD", scan=True) != commit
    ):
        raise Again("the branch moved during the scan.")


def refresh(folder: Path, before: hidden_files.IndexStamp) -> Source:
    """A new scan may see new work, but must start in the originally proved checkout."""
    now = _index(folder)
    if registration(folder, now) != registration(folder, before):
        raise No(_CHANGED)
    return _source(folder, now)


def _source(repo: Path, before: hidden_files.IndexStamp | None = None) -> Source:
    before = before or _index(repo)
    at = repo
    repo = before.root
    trees = worktrees(repo)
    unchanged(at, before)
    home = Path(trees[0].removeprefix("worktree "))
    if trees.count(f"worktree {before.listed}") != 1 or (
        repo != home and before.folder.parent.parent != home / ".git"
    ):
        raise No(f"{repo.name}: the checkout registration could not be checked.")
    return before, home


def describe(repo: Path, kind: str, *, source: Source | None = None) -> dict[str, Any]:
    """Where a repository stands and all that is open in it, as commits. Nothing in the checkout changes."""
    before, home = source or _source(repo)
    if source:
        unchanged(repo, before)
    repo = before.root
    if not is_repo(home):
        raise No(f"{repo.name}: its main folder is no checkout, so it can't go along.")
    if home.samefile(repo):
        raise No(NO_FOLDER)
    inside = before.folder
    if half := next(
        (what for name, what in HALF.items() if (inside / name).exists()), ""
    ):
        raise No(f"{repo.name} is in the middle of {half}. Finish it or end it first.")
    commit = run_git(repo, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
    if not commit:
        if own := _damaged(repo, lambda ref: ref == parity.stands_on(repo)):
            raise No(f"{own[0]}. Then it can go along.")
        raise No(f"{repo.name} has no commit yet, so it can't go along.")
    branch = run_git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    name = home.name if kind == "one" else repo.name
    row = {"name": name, "path": str(repo), "home": str(home), "branch": branch}
    row |= {"commit": commit, "open": commit, "staged": commit, "named": []}
    try:
        found = _open_work(repo, commit, before)
    except No:
        # A concurrent Git write can make the scan itself fail before the next check.
        if kind == "one":
            unchanged(repo, before, commit=commit)
        raise
    # T3 takes the open work of a single repository along itself. What can't go along is asked for both.
    return row | (found if kind == "many" else {})


def _index(repo: Path) -> hidden_files.IndexStamp:
    try:
        before = hidden_files.index_stamp(repo, moving=True)
        if before.folder == before.root / ".git":
            return before
        # Reftable leaves a dummy HEAD file in place even on a detach and reattach.
        # The slot's table list changes with its refs. Keep this in the HEAD key only.
        tables = before.folder / "reftable" / "tables.list"
        try:
            info = parity.checked_path(
                tables, below=before.folder, allow_missing=True
            ).lstat()
        except FileNotFoundError:
            return before
        if not stat.S_ISREG(info.st_mode):
            raise No(_CHANGED)
        *rest, head = before.identity
        shared = parity.checked_path(before.folder.parent.parent / "reftable")
        directories = (
            file_key(shared.lstat())[-2:] + file_key(tables.parent.lstat())[-2:]
        )
        return before._replace(identity=(*rest, head + file_key(info) + directories))
    except (OSError, ValueError, HarnessError) as exc:
        raise No(
            f"{repo.name}: the checkout or its index could not be checked."
        ) from exc


def _open_work(
    repo: Path, commit: str, before: hidden_files.IndexStamp | None = None
) -> dict[str, str]:
    before = before or _source(repo)[0]
    repo = before.root

    def unchanged() -> None:
        if (
            before != _index(repo)
            or run_git(repo, "rev-parse", "--verify", "HEAD", scan=True) != commit
        ):
            raise No(f"{repo.name}: the checkout changed during the scan. Try again.")

    if run_git(repo, "ls-files", "--unmerged", scan=True):
        raise No(f"{repo.name} has conflicts that nobody has resolved yet.")
    # A Git run in the parent loses warnings from a grandchild. Check each checkout directly.
    parts: list[Path] = []
    pending = [repo]
    while pending:
        children = submodules(pending.pop())
        parts.extend(children)
        pending.extend(children)
    status = run_git(
        repo,
        "status",
        "--porcelain=v2",
        "--ignore-submodules=dirty",
        "--untracked-files=no",
        "--no-renames",
        "-z",
        scan=True,
    )
    for line in status.split("\0"):
        part = line.split(" ", 8)
        if part[0] == "1" and part[2][0] == "S" and part[2] != "S...":
            raise No(
                f"{repo.name}: a submodule has work that would stay behind. Save it there first."
            )
    # A repository without a commit is passed over by Git without a word. Any other shows as one below.
    lies = run_git(repo, "ls-files", "--others", "--exclude-standard", "-z", scan=True)
    if inner := [one for one in lies.split("\0") if one.endswith("/")]:
        raise No(
            f"{repo.name} has another repository inside that can't go along: {inner[0]}"
        )
    for sub in parts:
        # harness: allow-loop-io one status per checked-out submodule
        if run_git(
            sub,
            "status",
            "--porcelain",
            "-uall",
            "--ignore-submodules=dirty",
            scan=True,
        ):
            raise No(
                f"{repo.name}: a submodule has work that would stay behind. Save it there first."
            )
        if hidden := _damaged(sub, lambda _: True, decides=True):
            raise No(
                f"{repo.name}: the submodule {sub.relative_to(repo)} can have commits that lie only here. {hidden[0]}."
            )
        # harness: allow-loop-io one entry per submodule that is checked out
        work, pushed = (
            run_git(sub, "rev-parse", *what).split()
            for what in (_ANY_WORK, ["--remotes"])
        )
        if parity.outside(sub, work, pushed):
            raise No(
                f"{repo.name}: the submodule {sub.relative_to(repo)} has commits that lie only here. Push them first."
            )
    head = run_git(repo, "rev-parse", f"{commit}^{{tree}}")
    unchanged()
    tree = work_tree(repo, before_write=unchanged)
    with private_index(repo) as env:
        unchanged()
        staged = run_git(repo, "write-tree", env=env, scan=True)
    unchanged()
    found = {"open": commit, "staged": commit}
    for key, one in (("open", tree), ("staged", staged)):
        if one != head:
            # harness: allow-loop-io two fixed entries, the files and the index
            found[key] = run_git(
                repo,
                *_OWN,
                "commit-tree",
                one,
                "-p",
                commit,
                "-m",
                f"What was {key} when the thread moved",
                env=_WHEN,
            )
    if any(
        _LINK in line.lstrip(":").split(" ")[:2]
        for line in run_git(repo, "diff-tree", "-r", commit, found["open"]).splitlines()
    ):
        raise No(f"{repo.name} has another repository inside that can't go along.")
    if run_git(
        repo,
        "grep",
        "-l",
        "-e",
        "filter=lfs",
        found["open"],
        "--",
        ":(glob)**/.gitattributes",
        check=False,
    ):
        raise No(
            f"{repo.name} uses Git LFS, and its large files can't go along this way."
        )
    unchanged()
    return found


_ANY_WORK: Final = ("HEAD", "--branches", "--glob=refs/stash")


def submodules(repo: Path) -> list[Path]:
    """Those that are checked out here."""
    rows = run_git(repo, "ls-files", "--stage", "-z", scan=True).split("\0")
    paths = (one.split("\t", 1)[1] for one in rows if one.startswith(_LINK))
    heads, uncertain = hidden_files.submodules(repo, paths)
    if uncertain:
        raise No(
            f"{repo.name}: a submodule could not be checked. Check its folder before moving."
        )
    return [repo / path for path in heads]


# One moment for all of them, so the same open work has the same number each time it is looked at.
_WHEN: Final = {
    "GIT_AUTHOR_DATE": "2026-12-24T00:00:00Z",
    "GIT_COMMITTER_DATE": "2026-12-24T00:00:00Z",
}


def same(before: Mapping[str, Any], now: Mapping[str, Any]) -> bool:
    return all(
        before[key] == now[key] for key in ("branch", "commit", "open", "staged")
    )


def ids_in(texts: Iterable[str]) -> set[str]:
    """Everything in these texts that could be the number of a commit."""
    return {one for text in texts for one in _ID.findall(text)}


def named(repo: Path, ids: Sequence[str]) -> list[str]:
    """Those of them that are commits here."""
    seen = run_git(
        repo, "cat-file", "--batch-check", data="".join(f"{x}\n" for x in ids)
    )
    rows = [line.split() for line in seen.splitlines()]
    return sorted({row[0] for row in rows if len(row) == 3 and row[1] == "commit"})


def stashes(row: Mapping[str, Any], where: str) -> list[str]:
    """The stashes that stay on this machine. Git keeps one list for everybody who works in a repository, so none is
    taken out of it or put into another. It says on which branch each was made."""
    rows = run_git(Path(row["path"]), "stash", "list", "-z", "--format=%gs")
    found = [one for one in rows.split("\0") if one]
    own = [
        f"“{one[:80]}”"
        for one in found
        if (made := _MADE_ON.match(one)) and made[1] == row["branch"]
    ]
    said = list[str]()
    if own:
        more = " …" if len(own) > _SHOWN else ""
        said.append(
            f"{row['name']}: {len(own)} stash(es) made on your branch stay on {where}: {', '.join(own[:_SHOWN])}{more}"
        )
    if others := len(found) - len(own):
        said.append(
            f"{row['name']}: {others} stash(es) of other branches stay on {where}"
        )
    return said


def ignored(row: Mapping[str, Any], where: str) -> tuple[list[str], list[str]]:
    """The files that Git ignores, and a line about the folders that it ignores as a whole. Those can be large, so nobody
    looks into them, and the ones that can't be made again are named first."""
    look = ("--porcelain", "-z", "--no-renames", "--untracked-files=normal")
    rows = run_git(
        Path(row["path"]),
        *("status", *look, "--ignored=matching", "--ignore-submodules=all"),
        scan=True,
    )
    found = [one[3:] for one in rows.split("\0") if one.startswith("!! ")]
    files = [one for one in found if not one.endswith("/")]
    folders = sorted(
        (one[:-1] for one in found if one.endswith("/")),
        key=lambda one: (one.rpartition("/")[2] in CACHES, one),
    )
    if not folders:
        return files, []
    more = " …" if len(folders) > _SHOWN else ""
    return files, [
        f"{row['name']}: {len(folders)} folder(s) that Git ignores stay on {where} and were not looked into: "
        f"{', '.join(folders[:_SHOWN])}{more}"
    ]


def unshown(row: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Marked files that changed and those Git could not compare. Both stay here."""
    repo = Path(row["path"])
    rows = own_changes.ask(repo, *hidden_files.LISTED).split("\0")
    these = hidden_files.marked(repo, rows)
    marks = {*these.skipped, *these.assumed}
    if not marks:
        return [], []
    asked = ("diff", "--name-only", "-z", "--no-ext-diff", "--ignore-submodules=all")
    changed, unknown = hidden_files.ask(repo, these, *asked, rows=rows)
    found = [one for one in changed.split("\0") if one in marks and one not in unknown]
    return found, sorted(unknown & marks)


def _spelled(name: str) -> str:
    """A name without its signs. No name in Git has a colon, and people write another sign for a slash."""
    return f"-{re.sub('[^a-z0-9]+', '-', name.lower()).strip('-')}-"


def is_named_after(ref: str, own: Iterable[str]) -> bool:
    """Whether one of these stands in the name of a ref, as a whole."""
    return any(_spelled(one) in _spelled(ref) for one in own if one)


def _damaged(
    repo: Path, wanted: Callable[[str], bool], *, decides: bool = False
) -> list[str]:
    """How each of these names comes back that is here and that Git cannot read."""
    broken: dict[str, parity.Way] = {}
    parity.ref_inventory(repo, broken=broken, decides=decides)
    return [f"{repo.name}: {way}" for ref, way in broken.items() if wanted(ref)]


def stays(row: Mapping[str, Any], own: Sequence[str]) -> list[str]:
    """What only this machine holds of a repository and nobody has mentioned, in one line for each kind.

    `own` is what the names of this thread's work have in them. A project can have a thousand names of other work, and
    those stay where they are for everybody.
    """
    repo, name = Path(row["path"]), row["name"]
    names = run_git(repo, "for-each-ref", "--format=%(objectname) %(refname)")
    refs = [one.split(" ", 1) for one in names.splitlines()]
    common = (
        "refs/heads/",
        "refs/remotes/",
        "refs/tags/",
        "refs/stash",
        "refs/t3",
        "refs/harness/",  # Snapshots of open work, and what somebody has fetched.
        "refs/shared/",  # What other machines have sent (docs/commits.md).
        AREA,
        KEPT,  # Brought for some thread by an earlier move.
    )
    odd = {ref: one for one, ref in refs if not ref.startswith(common)}
    goes = [row["commit"], row["open"], row["staged"], *row["named"]]
    held = goes + [one for one, ref in refs if ref not in odd]
    mine = {ref: one for ref, one in odd.items() if is_named_after(ref, own)}
    alone = _alone(repo, mine.values(), held)
    said = [
        f"{name}: the submodule {one.relative_to(repo)} comes there empty, until `git submodule update --init`"
        for one in submodules(repo)
    ]
    said += [
        f"{one}. Until then it stays here"
        for one in _damaged(repo, lambda ref: is_named_after(ref, own))
    ]
    if kept := [ref for ref, one in mine.items() if one in alone]:
        said.append(
            f"{name}: {len(kept)} name(s) of your own work, such as {kept[-1]}, hold commits that neither the "
            "conversation nor the notes mention. They stay here"
        )
    logged = run_git(repo, "reflog", "show", "--format=%H", "HEAD", check=False)
    ids = list(dict.fromkeys(logged.split()))[:_REFLOG]
    old = _alone(repo, named(repo, ids), [*held, *odd.values()])
    if tips := [one for one in ids if one in old and one not in old[one]]:
        newest = run_git(repo, "log", "-1", "--format=%h “%s”", tips[0])
        said.append(
            f"{name}: {len(tips)} earlier state(s) that only the history of this folder (reflog) knows stay here, the "
            f"newest is {newest}"
        )
    return said


def _alone(
    repo: Path, tips: Iterable[str], held: Iterable[str]
) -> dict[str, frozenset[str]]:
    """The commits behind `tips` that nothing in `held` reaches."""
    found = parity.outside(repo, [*tips], [*held])
    parents = frozenset(up for above in found.values() for up in above)
    return dict.fromkeys(found, parents)


def pack(
    row: dict[str, Any],
    there: Mapping[str, Any],
    area: str,
    into: Path,
    *,
    checkout: hidden_files.IndexStamp | None = None,
) -> tuple[int, int]:
    """What the other machine lacks, as one file. Returns its size, which is 0 if nothing is missing, and that of a checkout.

    Commits that only the conversation or the notes name go along too, if no branch or name over there reaches them. That
    the commit itself lies there says nothing: without a name Git clears it away one day.
    """
    # These commands use only shared objects and refs. Never rediscover their store
    # through a checkout that could be replaced between making and dropping the refs.
    repo = checkout.folder.parent.parent if checkout else Path(row["path"])
    store = parity.checked_path(repo).lstat() if checkout else None
    if checkout:
        unchanged(checkout.root, checkout)
    asked = "".join(f"{one}\n" for one in there["refs"])
    seen = run_git(repo, "cat-file", "--batch-check", data=asked).splitlines()
    known = [
        f"^{line.split()[0]}\n" for line in seen if line.split()[1] in ("commit", "tag")
    ]
    if there["refs"] and not known:
        raise No(
            f"{row['name']} over there is another repository: the two have no commit in common."
        )
    tips = [row["commit"], row["open"], row["staged"]]
    lacks: list[str] = row["named"]
    if lacks:
        line = "".join(f"{one}\n" for one in lacks)
        line += "".join(f"^{one}\n" for one in tips) + "".join(known)
        alone = set(run_git(repo, "rev-list", "--stdin", data=line).splitlines())
        lacks = [one for one in lacks if one in alone]
    row["named"] = lacks
    wanted = {"commit": tips[0], "open": tips[1], "staged": tips[2]}
    wanted |= {f"named-{one}": one for one in lacks}
    line = "".join(f"{one}\n" for one in wanted.values()) + "".join(known)
    files = run_git(repo, "ls-tree", "-r", "--format=%(objectsize)", row["open"])
    size = sum(int(one) for one in files.split() if one.isdecimal())
    if not run_git(repo, "rev-list", "--max-count=1", "--stdin", data=line):
        return 0, size

    def same_store() -> None:
        if store is None or not os.path.samestat(
            store, parity.checked_path(repo).lstat()
        ):
            raise No(_CHANGED)

    def temporary(action: str) -> None:
        names = "".join(f"{action} {area}/{key} {one}\n" for key, one in wanted.items())
        if not checkout:
            run_git(repo, "update-ref", "--stdin", data=names)
            return
        try:
            _update(repo, names, same_store)
        except (No, OSError, HarnessError, subprocess.TimeoutExpired) as exc:
            raise No(
                "Could not confirm the original Git store or its temporary refs. "
                f"Check {area} in the original repository before retrying."
            ) from exc

    temporary("create" if checkout else "update")
    try:
        line = "".join(f"{area}/{key}\n" for key in wanted) + "".join(known)
        run_git(repo, "bundle", "create", "--quiet", str(into), "--stdin", data=line)
    finally:
        if checkout:
            temporary("delete")
        else:
            drop(repo, area)
    return into.stat().st_size, size


def drop(repo: Path, area: str) -> None:
    names = run_git(repo, "for-each-ref", "--format=delete %(refname)", f"{area}/")
    if names:
        run_git(repo, "update-ref", "--stdin", data=names + "\n")


# --- holding still ----------------------------------------------------------------------------------------------------


class Again(No):
    """Somebody changed something at this very moment. The whole way can be tried once more."""


def freeze(row: Mapping[str, Any]) -> None:
    """The open work becomes what HEAD says, on no branch. T3 then sees a repository without open work."""
    if row["open"] == row["commit"]:
        return
    repo = Path(row["path"])
    index = _git_folder(repo) / "index"
    kept, fresh = index.with_name(_KEPT_INDEX), index.with_name(f"{_KEPT_INDEX}.new")
    try:
        # An index that knows every file as it lies there, so that Git need not read them all again.
        shutil.copy2(index, fresh)
        env = {"GIT_INDEX_FILE": str(fresh)}
        run_git(repo, "add", "--all", env=env, scan=True)
        tree = run_git(repo, "write-tree", env=env)
        if tree != run_git(repo, "rev-parse", f"{row['open']}^{{tree}}"):
            raise Again(f"{row['name']} was changed at this very moment.")
        first = kept.with_name(f"{_KEPT_INDEX}.old")
        shutil.copy2(index, first)
        first.replace(kept)
        run_git(repo, "update-ref", "--no-deref", "HEAD", row["open"], row["commit"])
        fresh.replace(index)
    finally:
        fresh.unlink(missing_ok=True)


def thaw(row: Mapping[str, Any], *, release: bool) -> str:
    """As it was before. With `release` the folder also lets go of its branch, so that the thread can come back to it.

    Returns a sentence if somebody has worked here in the meantime. Then their state is left alone.
    """
    repo = Path(row["path"])
    if not is_repo(repo):
        return ""
    kept = _git_folder(repo) / _KEPT_INDEX
    head = run_git(repo, "rev-parse", "HEAD")
    if kept.exists():
        branch = run_git(repo, "symbolic-ref", "--quiet", "HEAD", check=False)
        # HEAD goes first. As long as the kept index lies there, whoever comes next sees that there is more to do.
        if head == row["open"] and not branch:
            _back(repo, row)
            head = row["commit"]
        # Only the index that `freeze` made gives way. Any other is the first one still, or somebody staged since.
        made = run_git(repo, "rev-parse", f"{row['open']}^{{tree}}")
        if head == row["commit"] and run_git(repo, "write-tree", check=False) == made:
            os.replace(kept, kept.with_name("index"))
        else:
            kept.unlink()
    for left in kept.parent.glob(f"{_KEPT_INDEX}.*"):
        left.unlink()
    if head != row["commit"]:
        return f"{row['name']} has newer commits here, up to {head[:10]}. They did not go along."
    if release:
        let_go(repo)
    return ""


class _Unconfirmed(No):
    """A release failure whose reason is safe to show without Git's diagnostics."""


def _missing(path: Path) -> bool:
    """A broken link or a permission error is not evidence of removal."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _removed(record: Mapping[str, Any]) -> bool:
    """A missing folder alone may still have a slot, or the whole project may have moved."""
    if "source_store" not in record or record.get("kind") != "one":
        return False
    (row,) = record["repos"]
    root, at, project = (
        Path(row["path"]),
        Path(record["folder"]),
        Path(record["project"]),
    )
    if not all(path.is_absolute() for path in (root, at, project)):
        return False
    if not _missing(root) or (at != root and not _missing(at)):
        return False
    parity.checked_path(root.parent)
    parity.checked_checkout(project)
    store = project / ".git"
    name, inode = record["source_slot"]
    with directory(store) as fd:
        info = os.fstat(fd)
        # Removing the last slot changes the store's timestamps. Recreating
        # the entire store can reuse its inode, but not its pre-move config.
        config = os.stat("config", dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(config.st_mode) or config.st_ctime > record["at"]:
            return False
        if record["source_store"] != _store_proof(
            record, at, root, project, (info.st_dev, info.st_ino)
        ):
            return False
        # Git removes the worktrees directory too if this was its last linked checkout.
        count = 0
        if not _missing(store / "worktrees"):
            with os.scandir(store / "worktrees") as entries:
                for item in entries:
                    if (
                        item.inode() == inode
                        or sha256(os.fsencode(item.name)).hexdigest() == name
                    ):
                        return False
                    count += 1
        trees = run_git(
            project, "worktree", "list", "--porcelain", "-z", scan=True
        ).split("\0")
        if (
            trees[0] != f"worktree {project}"
            or sum(line.startswith("worktree ") for line in trees) != count + 1
            or sum(line == "detached" or line.startswith("branch ") for line in trees)
            != count + 1
            or f"worktree {root}" in trees
            or f"worktree {at}" in trees
            or not os.path.samestat(info, store.lstat())
        ):
            return False
        if row["branch"] and f"branch refs/heads/{row['branch']}" in trees:
            raise _Unconfirmed("Git lists the branch in another checkout")
        return _missing(root) and (at == root or _missing(at))


def release(
    record: dict[str, Any], remember: Callable[[], None] | None = None
) -> list[str]:
    """After departure, uncertainty keeps the branch here. It must not prevent arrival."""
    reason = "the checkout or its Git registration changed or could not be read"
    try:
        if _removed(record):
            return []
        before = check(record)
        if not before:
            raise No(_CHANGED)
        at = Path(record["folder"])
        _source(at, before)
        reason = "the branch, commit or local release evidence could not be verified"
        let_go(before.root, checked=(at, before, record), remember=remember)
    except (
        No,
        HarnessError,
        OSError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        subprocess.TimeoutExpired,
    ) as exc:
        if isinstance(exc, _Unconfirmed):
            reason = str(exc)
        try:
            branch = record["repos"][0]["branch"]
            what = (
                f"branch {printable(branch)}"
                if isinstance(branch, str) and branch
                else "HEAD"
            )
        except KeyError, TypeError, IndexError:
            what = "the original branch"
        where = printable(str(record.get("folder") or "the original checkout"))
        return [
            f"Could not confirm release of {what} in {where} because {reason}. "
            "Check `git worktree list` in the original project before detaching anything by hand."
        ]
    return []


def _release_proof(record: Mapping[str, Any], path: Path) -> str:
    """Git renames the prepared HEAD.lock to HEAD. Only ctime changes in that rename."""
    row = record["repos"][0]
    info = path.lstat()
    expected = f"{row['commit']}\n".encode()
    if info.st_size != len(expected) or read_file(path, info) != expected:
        raise No(_CHANGED)
    return _receipt(record, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _receipt(record: Mapping[str, Any], *evidence: object) -> str:
    row = record["repos"][0]
    proof = (
        record["move"],
        record["checkout"],
        record["source_head"],
        row["branch"],
        row["commit"],
        *evidence,
    )
    return sha256(json.dumps(proof).encode()).hexdigest()


def _table_release(repo: Path, record: Mapping[str, Any], current: str) -> bool:
    """After a crash before acknowledgment, only this operation's own HEAD entry counts."""
    proof = record.get("release")
    if not proof or current == record["source_head"]:
        return False
    if proof == _receipt(record, "committed", current):
        return True
    last = run_git(
        repo, "reflog", "show", "-1", "--format=%H%x00%gs", "HEAD", scan=True
    )
    oid, _, message = last.partition("\0")
    marker = re.fullmatch(r"harness move ([0-9a-f]{64})", message)
    return (
        oid == record["repos"][0]["commit"]
        and marker is not None
        and proof == _receipt(record, "prepared", marker[1])
    )


def _git_directory(fd: int, expected: tuple[int, ...], name: Path) -> Path:
    """Git makes a relative lock path absolute, even when aborting. Keep that path on the opened directory."""
    held = os.fstat(fd)
    if (held.st_dev, held.st_ino) != expected:
        raise No(_CHANGED)
    # A Mac's Git can't take a lock below an open directory, neither by /dev/fd nor by volume and file ID.
    # It gets the name there, and the checkout is verified once more while Git holds its locks.
    path = name if sys.platform == "darwin" else Path(f"/dev/fd/{fd}")
    try:
        if not os.path.samestat(os.stat(f"{path}/."), held):
            raise No(_CHANGED)
    except OSError as exc:
        raise _Unconfirmed(
            "Git cannot address the original directory by its identity on this filesystem"
        ) from exc
    return path


def _table_view(
    stack: ExitStack, before: hidden_files.IndexStamp
) -> tuple[Path, Path, tuple[int, int]]:
    """Git resolves the common directory before appending 'reftable'. Bind that last component too."""
    repo = before.folder
    store = stack.enter_context(directory(repo.parent.parent / "reftable"))
    slot = stack.enter_context(directory(repo / "reftable"))
    head = before.identity[-1]
    shared = _git_directory(store, head[-4:-2], repo.parent.parent / "reftable")
    local = _git_directory(slot, head[-2:], repo / "reftable")

    # Only these two links and Git's fixed placeholders. Remove each by name,
    # in reverse order, without ever descending into either table directory.
    base = Path(tempfile.mkdtemp(prefix="harness-move-"))
    stack.callback(base.rmdir)
    here = base / "slot"
    here.mkdir()
    stack.callback(here.rmdir)
    for path, target in ((base, shared), (here, local)):
        link = path / "reftable"
        link.symlink_to(target, target_is_directory=True)
        stack.callback(link.unlink)
        dummy = path / "HEAD"
        stack.callback(dummy.unlink, missing_ok=True)
        dummy.write_text("ref: refs/heads/.invalid\n")
    common = here / "commondir"
    stack.callback(common.unlink, missing_ok=True)
    common.write_text("..\n")
    return base, here, (store, slot)


def _logging(repo: Path) -> str:
    """The private Git directory cannot see the slot's config.worktree."""
    value = run_git(
        repo,
        "config",
        "get",
        "--type=bool-or-str",
        "--default=unset",
        "core.logAllRefUpdates",
        scan=True,
    ).lower()
    if value not in ("true", "false", "always", "unset"):
        raise _Unconfirmed("Git's reflog setting could not be verified")
    return "" if value == "unset" else value


def let_go(
    repo: Path,
    *,
    checked: tuple[Path, hidden_files.IndexStamp, dict[str, Any]] | None = None,
    remember: Callable[[], None] | None = None,
) -> None:
    """The folder stays on its commit, and its branch is free to move forward when the thread comes back."""
    if checked:
        unchanged(checked[0], checked[1])
        repo = checked[1].folder
    head = run_git(repo, "rev-parse", "HEAD")
    branch = run_git(repo, "symbolic-ref", "--quiet", "HEAD", check=False)
    if checked is None:
        if branch:
            run_git(repo, "update-ref", "--no-deref", "HEAD", head, head)
        return
    at, before, record = checked
    row = record["repos"][0]
    if head != row["commit"]:
        raise _Unconfirmed("the original commit changed")
    backend = run_git(repo, "rev-parse", "--show-ref-format", scan=True)
    table = backend == "reftable"
    original = registration(at, before, head=True)
    if table:
        if "source_head" not in record:
            raise _Unconfirmed(
                "the earlier record does not identify the original reftable HEAD"
            )
        for folder in (repo, repo.parent.parent):
            parity.checked_path(folder / "reftable" / "tables.list")
    elif backend != "files":
        raise _Unconfirmed("the Git ref format could not be verified")
    if not branch:
        if row["branch"] and not (
            _table_release(repo, record, original)
            if table
            else record.get("release") == _release_proof(record, repo / "HEAD")
        ):
            raise _Unconfirmed("there is no matching record of this detachment")
        unchanged(at, before)
        return
    if branch != f"refs/heads/{row['branch']}":
        raise _Unconfirmed("the checkout is on another branch")
    if original != record.get("source_head", original):
        raise _Unconfirmed("the original HEAD can no longer be verified")
    if remember is None:
        raise _Unconfirmed("the release cannot be recorded locally")

    # The prepared table list is empty and Git can compact it under a second
    # name during commit. Leave an opaque marker only if Git already logs HEAD.
    marker = secrets.token_hex(32) if table else ""
    logging = _logging(repo) if table else ""

    def same() -> None:
        unchanged(at, before)

    def locks() -> tuple[tuple[int, ...], ...]:
        held: list[tuple[int, ...]] = []
        for folder in (repo, repo.parent.parent):
            info = parity.checked_path(folder / "reftable" / "tables.list.lock").lstat()
            if not stat.S_ISREG(info.st_mode):
                raise No(_CHANGED)
            held.append(file_key(info))
        return tuple(held)

    def prepared() -> None:
        # Upgrade older records only after checking their original evidence. A
        # crash after commit must leave the proof in the local move record.
        lock = repo / "HEAD.lock"
        record["checkout"] = registration(at, before)
        record["source_head"] = original
        expected = locks() if table else ()
        record["release"] = proof = (
            _receipt(record, "prepared", marker)
            if table
            else _release_proof(record, lock)
        )
        remember()
        same()
        if (
            run_git(repo, "symbolic-ref", "--no-recurse", "HEAD", scan=True) != branch
            or run_git(repo, "rev-parse", "--verify", "HEAD", scan=True) != head
            or (table and logging != _logging(repo))
            or (locks() != expected if table else _release_proof(record, lock) != proof)
        ):
            raise No(_CHANGED)
        same()

    # Git refuses verification of HEAD's referent in the same transaction.
    # Hold its exact value from the common store while Git works in the slot.
    with (
        directory(repo.parent.parent) as shared,
        directory(repo) as slot,
        ExitStack() as stack,
    ):
        # The final keys in the moving stamp are store, worktrees, slot, HEAD.
        store = _git_directory(shared, before.identity[-4], repo.parent.parent)
        here = _git_directory(slot, before.identity[-2], repo)
        verify = store
        held = (shared, slot)
        if table:
            verify, here, tables = _table_view(stack, before)
            held = (*held, *tables)

        def detach() -> None:
            _update(
                here,
                f"update HEAD {head} {head}\n",
                same,
                prepared=prepared,
                held=held,
                common=store,
                message=f"harness move {marker}" if marker else "",
                logging=logging,
            )

        _update(
            verify,
            f"verify {branch} {head}\n",
            same,
            prepared=detach,
            held=held,
            common=store,
        )
    if table:
        # Git acknowledged both commits. Keep this result even with reflogs off.
        after = check(record)
        if (
            after is None
            or run_git(repo, "rev-parse", "--symbolic-full-name", "HEAD", scan=True)
            != "HEAD"
        ):
            raise No(_CHANGED)
        unchanged(at, after, commit=head)
        current = registration(at, after, head=True)
        if not _table_release(repo, record, current):
            record["release"] = _receipt(record, "committed", current)
            remember()


def _update(
    folder: Path,
    updates: str,
    check: Callable[[], None],
    *,
    prepared: Callable[[], None] | None = None,
    held: tuple[int, ...] = (),
    common: Path | None = None,
    message: str = "",
    logging: str = "",
) -> None:
    """Git has entered the original folder before it receives any instructions.

    Shared temporary refs have unique names and expected values. For HEAD, even a new
    branch at the same commit matters, so check the registration again under Git's lock.
    """
    command = [
        "git",
        f"--git-dir={folder}" if held else "--git-dir=.",
        "-c",
        "core.hooksPath=/dev/null",
        *(("-c", f"core.logAllRefUpdates={logging}") if logging else ()),
        *(
            (
                "-c",
                "core.filesRefLockTimeout=0",
                "-c",
                "core.packedRefsTimeout=0",
                "-c",
                "reftable.lockTimeout=0",
            )
            if prepared
            else ()
        ),
        "update-ref",
        *(("-m", message) if message else ()),
        "--no-deref",
        "--stdin",
    ]
    clean = offline({k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
    if common is not None:
        clean["GIT_COMMON_DIR"] = str(common)
    with subprocess.Popen(
        command,
        cwd=folder,
        env=clean,
        pass_fds=held,
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    ) as git:
        try:
            check()
            if not prepared:
                git.communicate(updates.encode(), timeout=GIT_S)
                if git.returncode:
                    raise No(_CHANGED)
                return
            assert git.stdin and git.stdout
            git.stdin.write(f"start\n{updates}prepare\n".encode())
            for answer in (b"start: ok\n", b"prepare: ok\n"):
                if (
                    not select.select([git.stdout], [], [], GIT_S)[0]
                    or git.stdout.readline() != answer
                ):
                    raise _Unconfirmed(
                        "Git could not lock and verify the original branch and HEAD"
                    )
            try:
                check()
                prepared()
            except BaseException:
                git.communicate(b"abort\n", timeout=GIT_S)
                raise
            out, _ = git.communicate(b"commit\n", timeout=GIT_S)
            if git.returncode or out != b"commit: ok\n":
                raise No(_CHANGED)
        finally:
            finish_group(git)


def _back(repo: Path, row: Mapping[str, Any]) -> None:
    ref = f"refs/heads/{row['branch']}"
    tip = run_git(repo, "rev-parse", "--verify", "--quiet", ref, check=False)
    if row["branch"] and tip == row["commit"]:
        run_git(repo, "symbolic-ref", "HEAD", ref)
    else:
        run_git(repo, "update-ref", "--no-deref", "HEAD", row["commit"])


def top_of(folder: Path) -> dict[str, Any]:
    """What lies on top of the folder now. `uncover` needs it, so it is written down before `cover` changes anything."""
    made = not is_repo(folder)
    return {
        "made": made,
        "exclude": "" if made else read_text(_exclude(folder)),
        "note": read(folder / NOTE),
        "head": ""
        if made
        else run_git(folder, "symbolic-ref", "--quiet", "HEAD", check=False),
        "tip": "" if made else run_git(folder, "rev-parse", "HEAD"),
    }


def _exclude(folder: Path) -> Path:
    shared = run_git(folder, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(shared) / "info/exclude"


def _all_out(before: Mapping[str, Any]) -> str:
    """Everything else is ignored, so T3 takes along the conversation and the note, and no other file."""
    have: str = before["exclude"]
    if "*" in have.splitlines():
        return have
    return f"{have}{'' if have.endswith(chr(10)) or not have else chr(10)}*\n"


def cover(folder: Path, note: Mapping[str, Any], before: Mapping[str, Any]) -> None:
    """Put a Git folder on top that holds nothing but the note."""
    path, ref = folder / NOTE, f"refs/heads/{note['label']}"
    if before["made"]:
        fresh = folder / f".{_MARK}.git"
        shutil.rmtree(fresh, ignore_errors=True)
        run_git(
            folder,
            "init",
            "--quiet",
            f"--initial-branch={note['label']}",
            "--template=",
            str(fresh),
        )
        (fresh / ".git" / _MARK).write_text(note["move"])
        (fresh / ".git").rename(folder / ".git")
        fresh.rmdir()
    exclude = _exclude(folder)
    if read_text(exclude) != (wanted := _all_out(before)):
        exclude.parent.mkdir(exist_ok=True)
        _lay(exclude, wanted)
    text = _text(note)
    _lay(path, text)
    blob = run_git(folder, "hash-object", "-w", "--stdin", data=text)
    tree = run_git(folder, "mktree", data=f"100644 blob {blob}\t{NOTE}\n")
    commit = run_git(
        folder, *_OWN, "commit-tree", tree, "-m", "Which commits this thread works on"
    )
    run_git(folder, "update-ref", ref, commit)
    run_git(folder, "symbolic-ref", "HEAD", ref)
    run_git(folder, "read-tree", commit)
    if run_git(folder, "status", "--porcelain"):
        raise Again(f"{folder} was changed at this very moment.")


def _text(note: Mapping[str, Any]) -> str:
    return json.dumps(note, indent=1) + "\n"


def _lay(path: Path, text: str) -> None:
    """The note as a whole or not at all: half of one could not be told from a stranger's file."""
    fresh = path.with_name(f"{path.name}.new")
    fresh.write_text(text)
    fresh.replace(path)


def uncover(folder: Path, note: Mapping[str, Any], before: Mapping[str, Any]) -> None:
    """Take the Git folder off again, if it is still ours. The mark of what is still to do goes last each time."""
    inside, path = folder / ".git", folder / NOTE
    if before["made"]:
        fresh = folder / f".{_MARK}.git"
        if read_text(inside / _MARK) == note["move"]:
            shutil.rmtree(fresh, ignore_errors=True)
            inside.rename(fresh)
        shutil.rmtree(fresh, ignore_errors=True)
    elif is_repo(folder):
        now = run_git(folder, "symbolic-ref", "--quiet", "HEAD", check=False)
        if now == f"refs/heads/{note['label']}":
            run_git(folder, "read-tree", before["tip"])
            if before["head"]:
                run_git(folder, "symbolic-ref", "HEAD", before["head"])
            else:
                run_git(folder, "update-ref", "--no-deref", "HEAD", before["tip"])
        run_git(folder, "update-ref", "-d", f"refs/heads/{note['label']}", check=False)
        exclude = _exclude(folder)
        if read_text(exclude) == _all_out(before) != before["exclude"]:
            _lay(exclude, before["exclude"])
        exclude.with_name(f"{exclude.name}.new").unlink(missing_ok=True)
    if read(path).get("move") == note["move"]:
        if before["note"]:
            _lay(path, _text(before["note"]))
        else:
            path.unlink()
    path.with_name(f"{NOTE}.new").unlink(missing_ok=True)


def read_text(path: Path) -> str:
    try:
        return path.read_text()
    except OSError:
        return ""


def area(move: str, number: int) -> str:
    return f"{AREA}/{move}/{number}"


def each[T](
    work: Callable[[dict[str, Any]], T], rows: Iterable[dict[str, Any]]
) -> list[T]:
    """Repositories side by side: each waits for its own disk and Git."""
    with ThreadPoolExecutor(4) as pool:
        return list(pool.map(work, rows))
