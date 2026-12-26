"""Where Git keeps the submodules of a checkout, which commits these stores have, and the command that updates one."""

from __future__ import annotations

import os
import shlex
import subprocess
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path

from harness_core import damaged_names, parity
from harness_core.errors import HarnessError
from harness_core.leak.repository import offline


def submodule_update(repo: Path, paths: Sequence[str]) -> str:
    """The command that puts these submodules where this checkout names them."""
    named = parity.submodules(repo, paths)
    # Git asks the remote for a commit that is on no branch, even where it is here.
    here = all(named.values()) and _all_here(repo, named)
    how = ("--no-fetch", "--recursive") if here else ("--recursive",)
    return shlex.join(
        ["git", "-C", str(repo), "submodule", "update", *how, "--", *paths]
    )


def _has(checkout: Path, commit: str) -> bool:
    # Without its own `.git` Git would answer for the repository above.
    if not os.path.lexists(checkout / ".git"):
        return False
    # Asked of the store alone: it fetches nothing.
    asked = ["git", "-C", str(checkout), "cat-file", "-e", commit + "^{commit}"]
    return not subprocess.run(
        asked, capture_output=True, env=offline(), timeout=15, check=False
    ).returncode


def _inner(checkout: Path, commit: str) -> dict[str, str]:
    """The submodules that this commit names, each with its own commit."""
    tree = os.fsdecode(parity.read(checkout, "ls-tree", "-r", "-z", commit))
    return {
        name: about.split()[2]
        for about, _, name in (x.partition("\t") for x in tree.split("\0"))
        if about.startswith("160000 ")
    }


def _all_here(repo: Path, links: dict[str, str]) -> bool:
    """Whether each of these submodules, and what is in it, has the commit it is named with."""
    return all(
        _has(at := repo / path, commit) and _all_here(at, _inner(at, commit))
        for path, commit in links.items()
    )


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
