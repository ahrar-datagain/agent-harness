"""The code of a thread that moves, on the machine it leaves: what it is, how it travels, and how its folder is held still.

T3 moves a folder only if no repository in it has open work, and only if the folder is a repository itself. So for the
two seconds in which T3 packs, the open work of each repository stands under HEAD as a commit, and a small Git folder
lies on top. No file is touched for that, no branch moves, and the index is put aside whole. `thaw` puts everything
back, from any point at which this was cut off.
"""

import json
import os
import re
import shutil
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Final

from harness_core.move_there import AREA, NOTE, No, is_repo, read, run_git, work_tree

# What the scripts of 24 December 2026 left in the folders they moved.
_OLD_NOTE: Final = ".t3-move"
_KEPT_INDEX: Final = "harness-move-index"
_MARK: Final = "harness-move"
_HALF: Final = {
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
_ID: Final = re.compile(r"\b[0-9a-f]{7,64}\b")
_LINK: Final = "160000"


def find(folder: Path) -> tuple[str, list[Path]]:
    """`one` repository, or a plain folder with `many`. A folder that has moved before has our small Git folder on top."""
    below = sorted(one for one in folder.iterdir() if one.is_dir() and is_repo(one))
    if not is_repo(folder):
        if below:
            return "many", below
        raise No(
            f"There is no repository in {folder}, so there is nothing T3 could move."
        )
    if below and set(run_git(folder, "ls-files").splitlines()) <= {NOTE, _OLD_NOTE}:
        return "many", below
    return "one", [folder]


def beside(kind: str, folder: Path) -> list[str]:
    """What lies in the thread's folder and is no repository and no link: it goes along with the notes."""
    if kind != "many":
        return []
    return sorted(
        one.name
        for one in folder.iterdir()
        if not (one.is_symlink() or one.name in CACHES or is_repo(one))
        and one.name not in (".git", NOTE)
        and not one.name.startswith(_OLD_NOTE)
    )


def linked(kind: str, folder: Path) -> list[str]:
    """Repositories that the thread only reads: T3 links them from the project's own folder."""
    if kind != "many":
        return []
    return sorted(
        one.name
        for one in folder.iterdir()
        if one.is_symlink() and (one / ".git").exists()
    )


def _git_folder(repo: Path) -> Path:
    return Path(run_git(repo, "rev-parse", "--absolute-git-dir"))


def describe(repo: Path, kind: str) -> dict[str, Any]:
    """Where a repository stands and all that is open in it, as commits. Nothing in the checkout changes."""
    home = Path(run_git(repo, "worktree", "list", "--porcelain").splitlines()[0][9:])
    if not is_repo(home):
        raise No(f"{repo.name}: its main folder is no checkout, so it can't go along.")
    if home.samefile(repo):
        raise No(
            "This thread works in the project's own folder and not in one of its own. Its agent has to call "
            "`t3_worktree_handoff` first: that gives the thread a folder and keeps its history. Then ask again. "
            "Work of other people that lies open in the project's folder stays there."
        )
    inside = _git_folder(repo)
    if half := next(
        (what for name, what in _HALF.items() if (inside / name).exists()), ""
    ):
        raise No(f"{repo.name} is in the middle of {half}. Finish it or end it first.")
    commit = run_git(repo, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
    if not commit:
        raise No(f"{repo.name} has no commit yet, so it can't go along.")
    branch = run_git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    name = home.name if kind == "one" else repo.name
    row = {"name": name, "path": str(repo), "home": str(home), "branch": branch}
    row |= {"commit": commit, "open": commit, "staged": commit, "named": []}
    # T3 takes the open work of a single repository along itself, and refuses what it can't take.
    return row | (_open_work(repo, commit) if kind == "many" else {})


def _open_work(repo: Path, commit: str) -> dict[str, str]:
    if run_git(repo, "ls-files", "--unmerged"):
        raise No(f"{repo.name} has conflicts that nobody has resolved yet.")
    status = run_git(
        repo,
        "status",
        "--porcelain=v2",
        "--ignore-submodules=none",
        "--untracked-files=no",
    )
    for line in status.splitlines():
        part = line.split(" ")
        if part[0] in "12" and part[2][0] == "S" and part[2] != "S...":
            raise No(
                f"{repo.name}: the submodule {part[-1]} has work that would stay behind. Save it there first."
            )
    head = run_git(repo, "rev-parse", f"{commit}^{{tree}}")
    index = _git_folder(repo) / "index"
    own = index.with_name(f"harness-move-look.{os.getpid()}")
    try:
        shutil.copyfile(index, own)
        staged = run_git(repo, "write-tree", env={"GIT_INDEX_FILE": str(own)})
    finally:
        own.unlink(missing_ok=True)
    tree = work_tree(repo)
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
        _LINK in line.split(" ")[:2]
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
    return found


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


def pack(
    row: dict[str, Any], there: Mapping[str, Any], area: str, into: Path
) -> tuple[int, int]:
    """What the other machine lacks, as one file. Returns its size, which is 0 if nothing is missing, and that of a checkout.

    Commits that only the conversation or the notes name go along too, if no branch or name over there reaches them. That
    the commit itself lies there says nothing: without a name Git clears it away one day.
    """
    repo = Path(row["path"])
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
    names = "".join(f"update {area}/{key} {one}\n" for key, one in wanted.items())
    run_git(repo, "update-ref", "--stdin", data=names)
    try:
        line = "".join(f"{area}/{key}\n" for key in wanted) + "".join(known)
        run_git(repo, "bundle", "create", "--quiet", str(into), "--stdin", data=line)
    finally:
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
        run_git(repo, "add", "--all", env=env)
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


def let_go(repo: Path) -> None:
    """The folder stays on its commit, and its branch is free to move forward when the thread comes back."""
    head = run_git(repo, "rev-parse", "HEAD")
    if run_git(repo, "symbolic-ref", "--quiet", "HEAD", check=False):
        run_git(repo, "update-ref", "--no-deref", "HEAD", head, head)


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
        "note": read(folder / NOTE),
        "head": ""
        if made
        else run_git(folder, "symbolic-ref", "--quiet", "HEAD", check=False),
        "tip": "" if made else run_git(folder, "rev-parse", "HEAD"),
    }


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
    # Everything else is ignored, so T3 takes along the conversation and this note, and no other file.
    shared = Path(
        run_git(folder, "rev-parse", "--path-format=absolute", "--git-common-dir")
    )
    (shared / "info").mkdir(exist_ok=True)
    exclude = shared / "info/exclude"
    if "*" not in (exclude.read_text().splitlines() if exclude.exists() else []):
        exclude.write_text("*\n")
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
