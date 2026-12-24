"""Commits that are gone although a name stands for them, and Git's own setting against it.

`git repack` lists the packs that it merges, leaves out of the new pack what another fetch has marked since then, and
deletes the listed ones all the same. So a commit that two fetches bring at the same moment can be lost, and Git refuses
to fetch there as long as its name stands. With `repack.packKeptObjects` nothing is left out.

It holds for commits with a name. One that was fetched by address or number alone can still be lost when Git packs the
whole repository anew. That leaves no broken name, and a fetch brings it back. docs/git-packs.md has all of it.
"""

import os
import re
import shlex
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Final, NamedTuple

from harness_core.errors import HarnessError
from harness_core.leak.repository import git, offline

SETTING: Final = "repack.packKeptObjects"
SET: Final = f"git config --global {SETTING} true"
BACK: Final = f"git config --global --unset {SETTING}"
WITH_A_NAME: Final = "git fetch ADDRESS +SOURCE:refs/heads/NAME"
_SHOWN: Final = 3


class Setting(NamedTuple):
    """What applies: the value, or None where nobody has set it. `trouble` is what Git says where it can't tell."""

    value: bool | None
    where: str = ""
    trouble: str = ""


class Hindrance(NamedTuple):
    """Why the harness does not write into the person's own Git settings here, and what the person can do."""

    why: str
    way: str = f"Run `{SET}`, or set it where you keep it."


def _environment() -> dict[str, str]:
    """What the person's Git reads, from wherever it is asked."""
    env = offline()
    # What somebody gave to one command says nothing about the machine.
    for name in ("GIT_DIR", "GIT_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"):
        env.pop(name, None)
    if named := env.get("GIT_CONFIG_GLOBAL"):
        env["GIT_CONFIG_GLOBAL"] = os.path.abspath(named)
    if not os.path.isabs(env.get("XDG_CONFIG_HOME", "/")):
        # Another folder for each folder that a command runs in. Nobody keeps settings there.
        del env["XDG_CONFIG_HOME"]
    return env


def _config(folder: Path, *args: str) -> tuple[int, str, str]:
    try:
        done = subprocess.run(
            ["git", "config", *args],
            cwd=folder,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            env=_environment() | {"LC_ALL": "C"},
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, "", type(exc).__name__
    said = done.stderr.strip().splitlines()
    return (
        done.returncode,
        done.stdout,
        re.sub("^(fatal|error): ", "", "".join(said[-1:])),
    )


def setting(repo: Path | None = None) -> Setting:
    """What applies on this machine, or in one repository, where its own value wins."""
    asked = ("--includes", "--show-scope", "--show-origin", "--type=bool", "-z")
    code, out, said = _config(repo or Path("/"), *asked, "--get", SETTING)
    if code == 1:
        return Setting(None)
    fields = out.split("\0")
    if code or len(fields) < 3:
        return Setting(None, trouble=said or "no answer")
    _, origin, value = fields[:3]
    return Setting(value == "true", origin.removeprefix("file:"))


def _file(env: Mapping[str, str], home: Path) -> Path | None:
    """The file that `git config --global` writes. None where somebody has switched it off."""
    if (named := env.get("GIT_CONFIG_GLOBAL")) is not None:
        return Path(named) if named else None
    own = home / ".gitconfig"
    other = Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "git/config"
    if not os.access(own, os.R_OK) and os.access(other, os.R_OK):
        return other
    return own


def _link(path: Path, home: Path) -> Path | None:
    """The link on the way to this file. The home itself can be one, and so can what is above other folders."""
    end = home if path.is_relative_to(home) else path.parent.parent
    for part in (path, *path.parents):
        if part == end:
            break
        if part.is_symlink():
            return part
    return None


def _for_some_folders() -> str:
    """The file that turns it off for some folders only (`includeIf`). A line for all would stand below it, and win."""
    listed = ("--global", "--includes", "--show-origin", "--type=path", "-z")
    _, out, _ = _config(Path("/"), *listed, "--get-regexp", r"^includeif\..*\.path$")
    fields = out.split("\0")
    for origin, entry in zip(fields[::2], fields[1::2], strict=False):
        beside = os.path.dirname(origin.removeprefix("file:"))
        file = os.path.join(beside, entry.partition("\n")[2])
        # harness: allow-loop-io a person has a handful of them, and it is asked once before a change
        code, value, _ = _config(
            Path("/"), "--file", file, "--includes", "--type=bool", "--get", SETTING
        )
        if code != 1 and value.strip() != "true" and os.path.exists(file):
            return file
    return ""


def hindrance() -> Hindrance | None:
    """Why it is not for the harness to write it here."""
    env = _environment()
    home = Path(env.get("HOME") or Path.home())
    path = _file(env, home)
    if path is None:
        return Hindrance(
            "GIT_CONFIG_GLOBAL is empty, so Git reads no settings of your own.",
            f"Run `{SET}` where it is not empty.",
        )
    if link := _link(path, home):
        return Hindrance(
            f"{link} is a link to {os.path.realpath(link)}, and what is kept there is yours to change."
        )
    if path.exists() and not (path.is_file() and os.access(path, os.W_OK)):
        return Hindrance(f"{path} can't be written.")
    if path.parent.is_dir() and not os.access(path.parent, os.W_OK):
        return Hindrance(f"{path.parent} can't be written.")
    if file := _for_some_folders():
        return Hindrance(
            f"{file} turns it off for some of your folders, and a line for all could override that.",
            f"Set it to true yourself, above the `includeIf` that names {file}.",
        )
    return None


def write() -> Hindrance | None:
    """Set it for the person where nobody has. Nothing if it stands afterwards, else what is in the way.

    Only a command that a person starts for it may call this: `harness onboard` and `harness doctor --fix`.
    """
    now = setting()
    if now.trouble:
        return Hindrance(now.trouble)
    if now.value is None:
        if hindered := hindrance():
            return hindered
        _, _, said = _config(Path("/"), "--global", SETTING, "true")
        now = setting()
        if now.value is None:
            return Hindrance(now.trouble or said or "Git did not take it.")
    return None if now.value else Hindrance(f"It is false in {now.where}.")


class Name(NamedTuple):
    """A branch or another ref, or a `HEAD` that stands on a commit itself. `folder` has it checked out."""

    ref: str
    oid: str
    folder: str = ""

    def __str__(self) -> str:
        what = f"HEAD of {self.folder}" if self.ref == "HEAD" else self.ref
        return f"{what} ({self.oid[:12]})"


class Lost(NamedTuple):
    """The names of one repository whose commit is not in it."""

    repo: Path
    names: tuple[Name, ...]
    # The one remote that all of them follow. A plain fetch from it brings all of them back.
    remote: str

    def __str__(self) -> str:
        names = ", ".join(str(one) for one in self.names[:_SHOWN])
        more = f" and {n} more" if (n := len(self.names) - _SHOWN) > 0 else ""
        return f"{self.repo.name}: the commit of {names}{more} is missing, so Git refuses to fetch there."

    @property
    def way(self) -> str:
        here = shlex.join(["git", "-C", str(self.repo)])
        if self.remote:
            return (
                f"`{here} fetch {shlex.quote(self.remote)}` brings it back."
                f" If {self.remote} has dropped it, see docs/git-packs.md."
            )
        one = self.names[0]
        # Whoever takes the name of a branch away that is checked out begins a new history there with the next commit.
        leave = f"`{shlex.join(['git', '-C', one.folder, 'switch'])} BRANCH`"
        empty = f"`{here} update-ref -d {shlex.quote(one.ref)} {one.oid}` takes the empty name away."
        if one.ref == "HEAD":
            last = f"{leave} leaves it."
            if not os.path.isdir(one.folder):
                last = f"`{here} worktree prune` forgets that folder, which is gone."
        else:
            last = f"first {leave}, then {empty}" if one.folder else empty
        return (
            f"Fetch it again from wherever it still is: `{here} fetch ADDRESS +{one.oid}:refs/keep/{one.oid[:12]}`."
            f" If nobody has it any more: {last} docs/git-packs.md has the order for several."
        )


def _follows(place: str, ref: str) -> bool:
    before, star, after = place.partition("*")
    if not star:
        return ref == place
    return ref.startswith(before) and ref.endswith(after)


def _remotes(repo: Path) -> tuple[dict[str, str], bool]:
    """The remote that fills each place of names, and whether Git brings what is missing here by itself."""
    wanted = r"^(remote\..*\.(fetch|promisor)|extensions\.partialclone)$"
    told = git(repo, "config", "-z", "--get-regexp", wanted, missing=True)
    places: dict[str, str] = {}
    for entry in os.fsdecode(told).split("\0"):
        key, given, value = entry.partition("\n")
        if key.endswith(".fetch"):
            if place := value.partition(":")[2]:
                places[place] = key.removeprefix("remote.").removesuffix(".fetch")
        elif key and not (given and value.lower() in ("false", "no", "off", "0", "")):
            return {}, True
    return places, False


def _checked_out(repo: Path) -> tuple[dict[str, str], list[Name]]:
    """The folder of each branch that is checked out, and every `HEAD` that stands on a commit itself.

    Git asks for those of all worktrees with each fetch, also where the folder is gone.
    """
    branches: dict[str, str] = {}
    heads: list[Name] = []
    told = os.fsdecode(git(repo, "worktree", "list", "--porcelain", "-z"))
    for record in told.split("\0\0"):
        lines = (line.partition(" ") for line in record.split("\0"))
        said = {key: value for key, _, value in lines}
        if branch := said.get("branch"):
            branches[branch] = said["worktree"]
        elif "detached" in said:
            heads.append(Name("HEAD", said["HEAD"], said["worktree"]))
    return branches, heads


def lost(repo: Path) -> Lost | None:
    """The names whose commit is missing. Three questions to Git, however many names there are.

    A shallow clone has the commits of its names. A partial one can lack some, and Git fetches those when it needs them.
    """
    listed = git(repo, "for-each-ref", "--format=%(objectname) %(refname) %(symref)")
    rows = [row.split(" ") for row in os.fsdecode(listed).splitlines()]
    branches, heads = _checked_out(repo)
    named = [
        *(Name(ref, oid, branches.get(ref, "")) for oid, ref, link in rows if not link),
        *heads,
    ]
    if not named:
        return None
    asked = "".join(f"{one.oid}\n" for one in named).encode()
    answers = git(repo, "cat-file", "--batch-check=%(objectname)", data=asked)
    gone = tuple(
        one
        for one, said in zip(named, answers.splitlines(), strict=True)
        if said.endswith(b" missing")
    )
    if not gone:
        return None
    places, partial = _remotes(repo)
    if partial:
        return None
    # The longest place is the closest one, where several fit.
    owners = {
        max((p for p in places if _follows(p, one.ref)), key=len, default="")
        for one in gone
    }
    remotes = {places.get(place, "") for place in owners}
    return Lost(repo, gone, remotes.pop() if len(remotes) == 1 else "")


def said(repos: list[Path]) -> list[str]:
    """A line for each repository with such a name. One that can't be read is somebody else's to tell."""
    found: list[str] = []
    for repo in repos:
        try:
            # harness: allow-loop-io three questions for each repository
            one = lost(repo)
        except HarnessError:
            continue
        if one:
            found.append(f"{one} {one.way}")
    return found
