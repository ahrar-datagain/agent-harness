"""Commits that are gone although a name stands for them, and Git's own setting against it.

`git repack` lists the packs that it merges, leaves out of the new pack what another fetch has marked since then, and
deletes the listed ones all the same. So a commit that two fetches bring at the same moment can be lost, and Git refuses
to fetch there as long as its name stands. With `repack.packKeptObjects` nothing is left out.

Each installation of the harness sets it where nobody has decided it (`keep`). Everything else here only reads, and only says
what is missing. docs/git-packs.md has the cause, what the setting does not cover, and the way back.
"""

import contextlib
import os
import re
import shlex
from itertools import starmap
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import damaged_names
from harness_core.errors import HarnessError
from harness_core.leak.repository import git

SETTING: Final = "repack.packKeptObjects"
SET: Final = f"git config --global {SETTING} true"
WITH_A_NAME: Final = "git fetch ADDRESS +SOURCE:refs/heads/NAME"
_SHOWN: Final = 3


def setting() -> bool | None:
    """What this person's Git settings say. None where nobody has set it, or where Git can't read them."""
    with contextlib.suppress(HarnessError):
        asked = ("config", "--type=bool", "--get", SETTING)
        if said := git(Path("/"), *asked, missing=True):
            return said == b"true\n"
    return None


def _general() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "git/config"


def keep() -> None:
    """Set it for this person. One that says `false` is what somebody has decided, and stays. So does a file that is a link,
    as of somebody who keeps such files in a repository, and one that nobody may write."""
    if setting() is None:
        for file in (Path.home() / ".gitconfig", _general()):
            if file.is_symlink() or file.exists() and not os.access(file, os.W_OK):
                raise HarnessError("git_settings_closed", paths=[file])
        git(Path("/"), "config", "--global", SETTING, "true")


class Lost(NamedTuple):
    """The names of one repository whose commit is not in it, each behind the number of that commit."""

    repo: Path
    names: tuple[tuple[str, str], ...]

    def __str__(self) -> str:
        def said(oid: str, name: str) -> str:
            shown = damaged_names.shown(name)
            return f"{name if shown else 'a name that can hold a secret'} ({oid[:12]})"

        names = ", ".join(starmap(said, self.names[:_SHOWN]))
        more = f" and {n} more" if (n := len(self.names) - _SHOWN) > 0 else ""
        return f"{self.repo.name}: the commit of {names}{more} is missing. Git can refuse to fetch there until it is back."

    @property
    def way(self) -> str:
        commits = dict(self.names)
        if len(commits) > _SHOWN:
            return "docs/git-packs.md has the way back."
        keep = (f"+{oid}:refs/keep/{oid[:12]}" for oid in commits)
        fetch = ("git", "-C", str(self.repo), "fetch", "--refetch", "ADDRESS", *keep)
        return (
            f"Get it from any repository that still has it: `{shlex.join(fetch)}`."
            " If none has it, see docs/git-packs.md."
        )


def lost(repo: Path) -> Lost | None:
    """The names whose commit is missing. Where all is well it is one question, which Git asks itself at each fetch."""
    with contextlib.suppress(HarnessError):  # What is wrong is asked below.
        git(repo, "rev-list", "--quiet", "--not", "--all")
        return None
    each = "%(if)%(symref)%(then)%(else)%(objectname) %(refname)%(end)"
    refs = git(repo, "for-each-ref", "--omit-empty", f"--format={each}")
    named = [(x[0], x[1]) for x in map(str.split, os.fsdecode(refs).splitlines())]
    # A fetch asks for the `HEAD` of every worktree too, also where the folder is gone.
    folders = os.fsdecode(git(repo, "worktree", "list", "--porcelain", "-z"))
    for folder, oid in re.findall(
        r"worktree ([^\0]+)\0HEAD (\w+)\0detached\0", folders
    ):
        named.append((oid, f"HEAD of {folder}"))
    # Git doesn't list the one of a bare repository there.
    own = git(repo, "rev-parse", "--quiet", "--verify", "HEAD", missing=True)
    if own and (oid := own.decode().strip()) not in dict(named):
        named.append((oid, f"HEAD of {repo}"))
    # Zeros are no commit that could be missing. There the name itself is damaged (`damaged_names`).
    named = [(oid, name) for oid, name in named if oid.strip("0")]
    asked = "".join(f"{oid}\n" for oid, _ in named).encode()
    answers = git(repo, "cat-file", "--batch-check=%(objectname)", data=asked)
    gone = tuple(
        one
        for one, said in zip(named, answers.splitlines(), strict=True)
        if said.endswith(b" missing")
    )
    return Lost(repo, gone) if gone else None


def said(repos: list[Path]) -> list[str]:
    """A line for each repository with such a name. One that can't be read is somebody else's to tell."""
    found: list[str] = []
    for repo in repos:
        with contextlib.suppress(HarnessError):
            # harness: allow-loop-io one question for each repository
            if one := lost(repo):
                found.append(f"{one} {one.way}")
    return found
