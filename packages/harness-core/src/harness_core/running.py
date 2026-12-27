"""What runs of a repository: the one place that says whether a commit is live, and since when.

Where a project says how to see what runs (`seen` in [live]), only a version counts that was seen running and stayed. What only stands on
the main line doesn't run yet there, and nobody has to guess it. Elsewhere it is live as soon as it stands on the live line. A commit that
isn't here is never live."""

import time
from bisect import bisect_left
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import live, older, older_git, parity, paths, who_has

_MOST: Final = 0.9
"""Of the lines that a piece has added so many have to stand in a version that has taken it in. Counted on 41 pieces: right after it came
it was 95 % and more, days later 66 % at the least, and 26 % at the most of those that never came."""
_ENOUGH, _SHORT, _FILES = 10, 11, 150


class Runs(NamedTuple):
    repo: Path
    line: str
    """What stands on its live line, and what that is called."""
    ref: str
    sees: bool = False
    """Whether the project says how to see what runs."""
    versions: tuple[tuple[str, float], ...] = ()
    """What was seen running and stayed, with the time, the oldest first and before it what was live until then. Empty where the project
    doesn't say how to see that, and on a machine that brings nothing out."""
    back: tuple[str, ...] = ()
    """The versions that went back and that nobody has mended since."""

    @property
    def tip(self) -> str:
        """The version that runs. Empty if nobody can say it here, and then nothing is live."""
        if not self.sees:
            return self.line
        return self.versions[-1][0] if self.versions else ""


def of(state: Path, repo: Path, version: older_git.Version | None = None) -> Runs:
    """What is known here of one repository. `version` is its live line, for whoever has asked for that already."""
    version = version or older_git.version(repo)
    runs = Runs(repo, version.tip, version.ref)
    if not live.plan(repo).seen:
        return runs
    all_ = live.runs(paths.resolve(state_dir=str(state)), repo)
    # One that was looked at ahead keeps its place in the list, so that isn't the order in which they went live.
    there = sorted((one for one in all_ if one.state == live.LIVE and one.seen_at), key=lambda one: one.seen_at)  # fmt: skip
    versions = ((there[0].old, 0.0), *((one.new, one.seen_at) for one in there)) if there else ()  # fmt: skip
    last = there[-1].seen_at if there else 0
    return runs._replace(sees=True, versions=versions, back=tuple(one.new for one in all_ if one.state == live.BACK and one.seen_at > last))  # fmt: skip


class All:
    """The same for every repository that is here, each one asked once."""

    def __init__(self, state: Path) -> None:
        self.state = state
        self.known: dict[str, Runs] = {}
        self.places: dict[str, Path] | None = None

    def of(self, repo: str) -> Runs | None:
        """By the number of the repository, which is the same on every machine. None if it isn't here."""
        if self.places is None:
            self.places = older.repositories(self.state)
        if repo not in self.known and repo in self.places:
            self.known[repo] = of(self.state, self.places[repo])
        return self.known.get(repo)


def since(
    runs: Runs, commit: str, before: tuple[float, str] = (0.0, "")
) -> tuple[float, str]:
    """Since when this commit runs and as which version, (0, "") if it doesn't. `before` is what was said of it the last time: that stays
    as long as it runs, because old versions and the log of Git are forgotten."""
    if not runs.tip:
        return 0.0, ""
    if before[0] and taken_back(runs.repo, commit, runs.tip, before[1]):
        return 0.0, ""
    if runs.sees:
        names = [name for name, at in runs.versions if at]
        if before[1] and (any(name.startswith(before[1]) for name in names) or before[0] < runs.versions[1][1]):  # fmt: skip
            # Whatever came after it has it too, and nobody has to ask Git.
            return before
        if found := _seen(runs.repo, runs.versions, commit):
            return found
    elif before[0]:
        return before
    return _since(runs.repo, runs.ref, runs.versions[0][0] if runs.sees else runs.line, commit)  # fmt: skip


def taken_back(repo: Path, commit: str, version: str, after: str = "") -> bool:
    """Whether this version has the work and has taken it back, by the number of the commit or by that of the same change there. With
    `after` only what was taken back since that version is asked for."""
    late = _back(repo, version) - (_back(repo, after) if after else frozenset())
    return bool(late) and _gone(repo, commit, version, late)


@lru_cache(maxsize=256)
def _back(repo: Path, version: str) -> frozenset[str]:
    [full] = who_has.commits_of(repo, [version])
    return frozenset(older_git.taken_back(repo, full, time.time()) if full else ())


@lru_cache(maxsize=1024)
def _gone(repo: Path, commit: str, version: str, late: frozenset[str]) -> bool:
    # To look through the whole line takes a second, and is only needed to see whether the same change has come once more since.
    return older_git.alike(repo, commit, late) and older_git.publication(repo, version, {commit}).get(commit, "") in late  # fmt: skip


@lru_cache(maxsize=1024)
def _seen(repo: Path, versions: Sequence[tuple[str, float]], tip: str) -> tuple[float, str] | None:  # fmt: skip
    """The first version seen running that has this work. None if it was live before the first that anybody has seen."""
    [full] = who_has.commits_of(repo, [tip])
    if not full or not _in(repo, full, versions[-1][0]):
        return 0.0, ""
    first = bisect_left(versions, True, key=lambda one: _in(repo, full, one[0]))
    return (versions[first][1], versions[first][0]) if first else None


@lru_cache(maxsize=1024)
def _since(repo: Path, ref: str, version: str, tip: str) -> tuple[float, str]:
    """When this work came onto the live line and with which version, by the log that Git keeps of it here. 0 if `version` doesn't have it."""
    [full] = who_has.commits_of(repo, [tip])
    if not full or not _in(repo, full, version):
        return 0.0, ""
    log = parity.read(repo, "log", "-g", "-n", "60", "--date=unix", "--format=%H%x00%gd", ref, "--")  # fmt: skip
    rows = [line.split("\0") for line in log.decode().splitlines() if "\0" in line]
    there = [(oid, float(when.rpartition("@{")[2].rstrip("}"))) for oid, when in rows]
    # The newest stands first. What once came onto the line stays there, so the first with it is found in six questions.
    first = bisect_left(there, True, key=lambda one: not _in(repo, full, one[0]))
    return (
        (there[first - 1][1], there[first - 1][0]) if first else (time.time(), version)
    )


def _in(repo: Path, tip: str, line: str) -> bool:
    """Whether work is in a version: as the same commit, or, if a lead has put it together anew, with nearly all the lines it has added."""
    if not parity.outside(repo, {tip}, [line]):
        return tip not in _back(repo, line)
    base = parity.read(repo, "merge-base", line, tip, missing=True).decode().strip()
    if not base:
        return False
    changed = parity.read(repo, "diff", "--name-only", "--no-renames", "-z", base, tip)
    names = [name for name in changed.split(b"\0") if name]
    if len(names) > _FILES:
        return False
    there = parity.read(repo, "cat-file", "--batch", data=b"".join(line.encode() + b":" + name + b"\n" for name in names if b"\n" not in name))  # fmt: skip
    # Which file a line stands in now says nothing: a part can have been moved while it was put together.
    now = {one.strip() for one in there.splitlines()}
    diff = parity.read(repo, "diff", "-U0", "--no-renames", "--no-ext-diff", "--no-color", base, tip)  # fmt: skip
    added = [one[1:].strip() for one in diff.splitlines() if one[:1] == b"+" and one[:4] != b"+++ "]  # fmt: skip
    # A short line stands everywhere, and a few are no proof.
    added = [one for one in added if len(one) > _SHORT]
    return len(added) >= _ENOUGH and sum(one in now for one in added) >= _MOST * len(added)  # fmt: skip
