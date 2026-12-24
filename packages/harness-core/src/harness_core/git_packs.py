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
    # `local` and `worktree` are a repository's own, everything else holds for the whole machine.
    scope: str = ""
    trouble: str = ""


def _config(folder: Path, *args: str) -> tuple[int, str, str]:
    env = {
        name: value
        for name, value in offline().items()
        # What somebody gave to one command says nothing about the machine.
        if name
        not in ("GIT_DIR", "GIT_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")
    }
    try:
        done = subprocess.run(
            ["git", "config", *args],
            cwd=folder,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            env=env | {"LC_ALL": "C"},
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
    scope, origin, value = fields[:3]
    return Setting(value == "true", origin.removeprefix("file:"), scope)


def _file(env: Mapping[str, str]) -> tuple[Path, Path]:
    """The file that `git config --global` writes, and the folder it is looked for in."""
    if named := env.get("GIT_CONFIG_GLOBAL"):
        return Path(named), Path(named).parent
    home = Path(env.get("HOME") or Path.home())
    own = home / ".gitconfig"
    base = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    other = base / "git/config"
    if not os.access(own, os.R_OK) and os.access(other, os.R_OK):
        return other, base
    return own, home


def hindrance() -> str:
    """Why the harness does not write into the person's own Git settings here, or nothing."""
    path, base = _file(os.environ)
    if os.path.realpath(path) != os.path.join(
        os.path.realpath(base), path.relative_to(base)
    ):
        return f"{path} is a link to {os.path.realpath(path)}, and what is kept there is yours to change."
    if path.exists() and not (path.is_file() and os.access(path, os.W_OK)):
        return f"{path} can't be written."
    if path.parent.is_dir() and not os.access(path.parent, os.W_OK):
        return f"{path.parent} can't be written."
    return ""


def write() -> str:
    """Set it for the person, once nobody has. Nothing if it stands afterwards, else what Git said.

    Only a command that a person starts for it may call this: `harness onboard` and `harness doctor --fix`.
    """
    if why := hindrance():
        return why
    _, _, said = _config(Path("/"), "--global", SETTING, "true")
    now = setting()
    return "" if now.value else now.trouble or said or "Git did not take it."


class Lost(NamedTuple):
    """The names of one repository whose commit is not in it."""

    repo: Path
    names: tuple[tuple[str, str], ...]
    # The one remote that all of them follow. A plain fetch from it brings all of them back.
    remote: str

    def __str__(self) -> str:
        names = ", ".join(f"{ref} ({oid[:12]})" for ref, oid in self.names[:_SHOWN])
        more = f" and {n} more" if (n := len(self.names) - _SHOWN) > 0 else ""
        return f"{self.repo.name}: the commit of {names}{more} is missing, so Git refuses to fetch there."

    @property
    def way(self) -> str:
        here = shlex.join(["git", "-C", str(self.repo), "fetch"])
        if self.remote:
            return (
                f"`{here} {shlex.quote(self.remote)}` brings it back."
                f" If {self.remote} has dropped it, see docs/git-packs.md."
            )
        ref, oid = self.names[0]
        return (
            f"Fetch it again from wherever it still is: `{here} ADDRESS +{oid}:refs/keep/{oid[:12]}`."
            f" If nobody has it any more, `git update-ref -d {shlex.quote(ref)} {oid}` takes the empty name away."
            " docs/git-packs.md has the order for several."
        )


def _remotes(repo: Path) -> tuple[dict[str, str], bool]:
    """The remote that fills each place of names, and whether Git brings what is missing here by itself."""
    wanted = r"^(remote\..*\.(fetch|promisor)|extensions\.partialclone)$"
    said = git(repo, "config", "-z", "--get-regexp", wanted, missing=True)
    places: dict[str, str] = {}
    for entry in os.fsdecode(said).split("\0"):
        key, _, value = entry.partition("\n")
        if key.endswith(".fetch") and ":" in value:
            place = value.partition(":")[2].partition("*")[0]
            places[place] = key.removeprefix("remote.").removesuffix(".fetch")
        elif key and not key.endswith(".fetch") and value != "false":
            return {}, True
    return places, False


def lost(repo: Path) -> Lost | None:
    """The names whose commit is missing. Two questions to Git, however many names there are.

    A shallow clone has the commits of its names. A partial one can lack some, and Git fetches those when it needs them.
    """
    listed = git(repo, "for-each-ref", "--format=%(objectname) %(refname) %(symref)")
    rows = [row.split(" ") for row in os.fsdecode(listed).splitlines()]
    named = [(ref, oid) for oid, ref, link in rows if not link]
    if not named:
        return None
    asked = "".join(f"{oid}\n" for _, oid in named).encode()
    answers = git(repo, "cat-file", "--batch-check=%(objectname)", data=asked)
    gone = tuple(
        name
        for name, said in zip(named, answers.splitlines(), strict=True)
        if said.endswith(b" missing")
    )
    if not gone:
        return None
    places, partial = _remotes(repo)
    if partial:
        return None
    owners = {
        max((p for p in places if ref.startswith(p)), key=len, default="")
        for ref, _ in gone
    }
    remotes = {places.get(place, "") for place in owners}
    return Lost(repo, gone, remotes.pop() if len(remotes) == 1 else "")


def said(repos: list[Path]) -> list[str]:
    """A line for each repository with such a name. One that can't be read is somebody else's to tell."""
    found: list[str] = []
    for repo in repos:
        try:
            # harness: allow-loop-io two questions for each repository
            one = lost(repo)
        except HarnessError:
            continue
        if one:
            found.append(f"{one} {one.way}")
    return found
