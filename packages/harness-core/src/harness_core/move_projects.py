"""Whole projects on other machines: setting one up there, and one table of what stands where.

A project is copied once, as it lies here, beside its place on the other machine. It gets its name there only after every
branch and name of every repository was compared. A folder that is there already is never written to, so the command can
be repeated: it then only adds what is still missing around the code.
"""

import tarfile
import threading
from collections.abc import Generator, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from typing import Any, Final, cast

from harness_core import (
    host,
    machines,
    move,
    move_code,
    move_there,
    paths,
    secret_files,
)
from harness_core.move_there import MOVED, No, is_repo, run_git

_CARRY_S: Final = 6 * 3600.0


class _Pipe:
    """What tar writes, block by block for whoever reads. It never holds more than a few blocks."""

    def __init__(self) -> None:
        self.blocks: Queue[bytes] = Queue(8)

    def write(self, data: bytes) -> int:
        self.blocks.put(bytes(data))
        return len(data)


def _repos(project: Path) -> list[Path]:
    if is_repo(project):
        return [project]
    return sorted(one for one in project.iterdir() if one.is_dir() and is_repo(one))


def _choose(project: Path, repos: Iterable[Path]) -> tuple[list[Path], list[str], int]:
    """What goes, which files stay because their name says that they hold secrets, and how much it is. What is in the
    others is not searched. A file that Git tracks is in the history anyway."""
    tracked = {
        f"{repo}/{name}"
        for repo in repos
        # harness: allow-loop-io one entry per repository of the project
        for name in run_git(repo, "ls-files", "-z").split("\0")
        if secret_files.by_path(name)
    }
    goes, stays, size = list[Path](), list[str](), 0
    for folder, below, names in project.walk():
        inside = folder.relative_to(project).parts
        below[:] = sorted(
            one
            for one in below
            if one not in move_code.CACHES
            and not (inside[-1:] in ((".git",), (".claude",)) and one == "worktrees")
        )
        goes += [folder / one for one in below]
        for name in sorted(names):
            path = folder / name
            if ".git" in inside:
                if name.endswith(".lock"):
                    continue
            elif (
                secret_files.by_path(its := str(path.relative_to(project)))
                and str(path) not in tracked
            ):
                stays.append(its)
                continue
            goes.append(path)
            size += path.lstat().st_size
    return goes, stays, size


def _packed(project: Path, goes: Iterable[Path]) -> Generator[bytes]:
    pipe = _Pipe()

    def fill() -> None:
        """What is gone since we looked is passed over. The comparison says whether it matters."""
        try:
            with tarfile.open(fileobj=cast(Any, pipe), mode="w|") as tar:
                for path in goes:
                    try:
                        tar.add(path, str(path.relative_to(project)), recursive=False)
                    except FileNotFoundError:
                        continue
        finally:
            pipe.blocks.put(b"")

    threading.Thread(target=fill, daemon=True).start()
    while block := pipe.blocks.get():
        yield block


def carry(
    config: paths.HarnessPaths, project: Path, name: str, say: move.Say = print
) -> dict[str, Any]:
    """Set a project up on another machine: the code, its place in T3, the folder for moved threads, and the way back. `from` is
    what the other machine tries over ssh."""
    machine, _ = move.target(config, name)
    if not project.is_dir():
        raise No(f"There is no folder {project}.")
    project = project.resolve()
    repos = _repos(project)
    if not repos:
        raise No(f"There is no repository in {project}.")
    if odd := [one.name for one in repos if not (one / ".git").is_dir()]:
        raise No(
            f"{', '.join(odd)} is only a second folder of a repository that lies elsewhere. Name the project's own folder."
        )
    there = move.there_as(config, project)
    known = move_there.look({}, cast(Any, None))
    job: dict[str, Any] = {
        "do": "project",
        "project": there,
        "from": known["host"],
        "origin": str(project),
        "title": next(
            (
                one["title"]
                for one in known["projects"]
                if Path(one["root"]).is_dir() and project.samefile(one["root"])
            ),
            project.name,
        ),
        "size": 0,
        "repos": {},
    }
    found = move.ask(name, machine, job)
    stood = found["there"]
    stays: list[str] = []
    size = 0
    if not stood:
        goes, stays, size = _choose(project, repos)
        job |= {
            "size": size,
            "repos": {
                str(one.relative_to(project)): move_there.refs(one) for one in repos
            },
        }
        if found["free"] < size + move.SPARE:
            raise No(
                f"{name} has {found['free'] / 1e9:.1f} GB left, and this needs {size / 1e9:.1f} GB and one to spare."
            )
        say(f"Copying {size / 1e6:.0f} MB to {name}.")
        blocks = _packed(project, goes)
        move.ask(name, machine, job, blocks, seconds=_CARRY_S)
        job |= {"size": 0, "repos": {}}
    told = move.ask(name, machine, job | {"enter": True}, seconds=600)
    return told | {"stood": stood, "stays": stays, "size": size, "name": project.name}


def table(config: paths.HarnessPaths) -> dict[str, Any]:
    """What stands where, asked of every machine at once. One that does not answer is shown as such."""
    known = machines.load(config) if "machines" in host.settings(config) else {}

    def one(name: str) -> dict[str, Any]:
        try:
            return move.ask(name, machines.reach(known[name]), {"do": "look"})
        except No as no:
            return {"why": str(no)}

    def own() -> dict[str, Any]:
        try:
            return move_there.look({}, cast(Any, None))
        except No as no:
            return {"why": str(no)}

    with ThreadPoolExecutor(len(known) + 1) as pool:
        here = pool.submit(own)
        views = {name: pool.submit(one, name) for name in known}
        found = {machines.HERE: here.result()}
        found |= {name: view.result() for name, view in views.items()}
    names = sorted(
        {
            Path(row["root"]).name.removesuffix(MOVED)
            for view in found.values()
            for row in view.get("projects", [])
        },
        key=str.lower,
    )
    return {"machines": found, "projects": names}


def stands(view: dict[str, Any], name: str) -> str:
    """`threads`: moved threads can come too. `yes`: it stands there. `lost`: T3 has it, but the folder is gone."""
    rows = {Path(row["root"]).name: row for row in view.get("projects", [])}
    row = rows.get(name)
    if row is None:
        return ""
    if not row["stands"]:
        return "lost"
    return "threads" if row["one"] or name + MOVED in rows else "yes"
