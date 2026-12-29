"""What runs of a repository: the one place that says whether a commit is live, and since when.

Where a project says how to see what runs (`seen` in [live]), only a version counts that was seen running and stayed. What only stands on
the main line doesn't run yet there, and nobody has to guess it. Elsewhere it is live as soon as it stands on the live line.

The answer is yes, no, or that it can't be seen from here. Only whoever can see it says yes or no. The third answer changes nothing that
somebody else has said, and what was said before only fills that gap. A repository that never had the work can't see it either, whatever was
said before. A ticket often has work in several, and then one of them says yes and the others say nothing."""

import os
import time
from bisect import bisect_left
from collections.abc import Sequence
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import live, older, older_git, parity, paths, who_has
from harness_core.errors import HarnessError
from harness_core.leak.repository import lines
from harness_core.neighbours import Row

_MOST: Final = 0.9
"""Of the lines that a piece has added so many have to stand in a version that has taken it in. Counted on 41 pieces: right after it came
it was 95 % and more, days later 66 % at the least, and 26 % at the most of those that never came."""
_ENOUGH, _SHORT, _MANY = 10, 11, 150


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
    at: float = 0
    """When this machine has last seen what runs. A machine from which something was brought out only once knows no more than that."""

    @property
    def tip(self) -> str:
        """The version that runs. Empty if nobody can say it here, and then nothing is live."""
        if not self.sees:
            return self.line
        return self.versions[-1][0] if self.versions else ""


def of(state: Path, repo: Path, version: older_git.Version | None = None) -> Runs:
    """What is known here of one repository. `version` is its live line, for whoever has asked for that already. One that was
    looked at ahead keeps its place in the list, so that isn't the order in which they went live."""
    version = version or older_git.version(repo)
    runs = Runs(repo, version.tip, version.ref)
    if not live.plan(repo).seen:
        return runs
    all_ = live.runs(paths.resolve(state_dir=str(state)), repo)
    there = sorted((one for one in all_ if one.state == live.LIVE and one.seen_at), key=lambda one: one.seen_at)  # fmt: skip
    versions = ((there[0].old, 0.0), *((one.new, one.seen_at) for one in there)) if there else ()  # fmt: skip
    last = there[-1].seen_at if there else 0
    at = max((max(one.seen_at, one.ended) for one in all_ if one.seen_at), default=0.0)
    return runs._replace(sees=True, at=at, versions=versions, back=tuple(one.new for one in all_ if one.state == live.BACK and one.seen_at > last))  # fmt: skip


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


def looked(runs: Runs, line: str = "") -> float:
    """When what is known here was seen: what runs, or else the live line, which is as new as its last commit. If two machines say different
    things, the one that has looked later is right. 0 if this one sees nothing, also if all it has ever brought out went back."""
    if runs.sees:
        return runs.at if runs.tip else 0.0
    return _committed(runs.repo, runs.line or line)


@lru_cache(maxsize=256)
def _committed(repo: Path, version: str) -> float:
    said = parity.read(repo, "log", "-1", "--no-show-signature", "--format=%ct", version, "--", missing=True) if version else b""  # fmt: skip
    return float(said or 0)


def asked(runs: Runs, commit: str, before: tuple[float, str], known: Row) -> tuple[tuple[float, str] | None, Row]:  # fmt: skip
    """What `since` says, and what is worth keeping of it. To compare the lines of a piece takes six questions to Git, and nearly always the
    answer is the one of the version before. `known` is what was kept then. Where somebody has seen the work run, "not here" is no answer."""
    if known and (known["said"] or not before[0]) and _holds(runs, commit, known):
        return known["said"] and (*known["said"],), known | {"version": runs.tip}
    said = since(runs, commit, before)
    row: Row = {"version": runs.tip, "said": said}
    if said or before[0] or not runs.tip:
        return said, row if said and said[0] else {}
    [full] = who_has.commits_of(runs.repo, [commit])
    names = _changes(runs.repo, full, runs.tip)[1] if full else ()
    if 0 < len(names) <= _MANY:
        row["files"] = [*map(os.fsdecode, names)]
    return None, row


def _holds(runs: Runs, commit: str, known: Row) -> bool:
    """Whether that is true of the version that runs now as well. Work that ran does so until something is taken back. Work that was in no
    version is in none as long as neither its commit has come nor anything in its files. Without files nobody can say that: what stands on
    the line already was taken back and can come again, and of too many files fewer are left once the line has caught up."""
    if known["version"] == runs.tip:
        return True
    if not runs.tip or not known["said"] and "files" not in known:
        return False
    if not (came := _between(runs.repo, known["version"], runs.tip)):
        return False
    if known["said"]:
        return came[0].isdisjoint(_back(runs.repo, runs.tip)[1])
    return came[1].isdisjoint(known["files"]) and not any(one.startswith(commit) for one in came[0])  # fmt: skip


@lru_cache(maxsize=64)
def _between(repo: Path, old: str, new: str) -> tuple[frozenset[str], frozenset[str]] | None:  # fmt: skip
    """The commits that a later version has got, and the files in which it differs. None if it isn't a later one, but one gone back to."""
    with suppress(HarnessError):
        if not parity.outside(repo, [old], [new]):
            names = parity.read(repo, "diff", "--name-only", "--no-renames", "-z", old, new)  # fmt: skip
            return frozenset(parity.outside(repo, [new], [old])), frozenset(map(os.fsdecode, names.split(b"\0")))  # fmt: skip
    return None


def since(runs: Runs, commit: str, before: tuple[float, str] = (0.0, "")) -> tuple[float, str] | None:  # fmt: skip
    """Since when this commit runs and as which version, (0, "") if it doesn't, and None if nobody can say it here: this machine brings
    nothing out, or doesn't find the work in what it has. That is no "no", because the work can belong to another repository, a line can be
    older here than elsewhere, and the lines of a piece change with later work.

    `before` is what was said of it the last time, here or on another machine. It says when, because old versions and the log of Git are
    forgotten. Whether it still runs is looked up, and what was taken back or has gone back doesn't, whoever has said it before.
    Whatever came after a version has the work too, so nobody has to ask Git for one that still counts. Where the lines have
    changed since, the version that had it then is found."""
    if not runs.tip:
        return None
    versions = runs.versions or ((runs.tip, 0.0),)
    when, was = before if before[0] else (0.0, "")
    if when and taken_back(runs.repo, commit, runs.tip, was):
        return 0.0, ""
    if was and any(at and name.startswith(was) for name, at in versions):
        return before
    its = [one for one in (commit, was) if one]
    for one in its:
        first = _first(runs.repo, versions, one)
        if first:
            return versions[first][1], versions[first][0]
        if first == 0:
            here = (when, was) if was else _since(runs.repo, runs.ref, versions[0][0], commit)  # fmt: skip
            return when or here[0], here[1]
    if when and any(_here(runs.repo, one, runs.line) for one in its):
        return 0.0, ""
    return None


def taken_back(repo: Path, commit: str, version: str, after: str = "") -> bool:
    """Whether this version has the work and has taken it back: by the number of the commit, by that of the same change there, or because
    all its lines were taken out again. With `after` only what was taken back since that version is asked for."""
    back, by = _back(repo, version)
    if after:
        old = _back(repo, after)
        back, by = back - old[0], by - old[1]
    return bool(by) and _gone(repo, commit, version, back, by)


def took_out(runs: Runs, path: str) -> bool:
    """Whether what runs has taken something back in this file. Mostly nothing was, and then nobody has to compare anything."""
    by = _back(runs.repo, runs.tip)[1]
    return bool(by) and (not path or path in _files(runs.repo, by))


@lru_cache(maxsize=64)
def _files(repo: Path, by: frozenset[str]) -> frozenset[str]:
    names = parity.read(repo, "log", "--no-walk", "--stdin", "-m", "--first-parent", "--no-renames", "--name-only", "-z", "--format=", data=lines(sorted(by)))  # fmt: skip
    return frozenset(name.strip() for name in names.decode(errors="surrogateescape").split("\0"))  # fmt: skip


@lru_cache(maxsize=256)
def _back(repo: Path, version: str) -> tuple[frozenset[str], frozenset[str]]:
    [full] = who_has.commits_of(repo, [version])
    back, by = older_git.taken_back(repo, full, time.time()) if full else ((), ())
    return frozenset(back), frozenset(by)


@lru_cache(maxsize=1024)
def _gone(repo: Path, commit: str, version: str, back: frozenset[str], by: frozenset[str]) -> bool:  # fmt: skip
    """To look through the whole line takes a second, and is only needed to see whether the same change has come once more
    since."""
    [full] = who_has.commits_of(repo, [commit])
    if older_git.alike(repo, commit, back):
        return older_git.publication(repo, version, {commit}).get(commit, "") in back
    if not full or _in(repo, full, version) or older_git.carried(repo, version, {full}):  # fmt: skip
        return False
    base = parity.read(repo, "merge-base", version, full, missing=True).decode().strip()
    return bool(base) and older_git.undone(repo, base, full, by)


@lru_cache(maxsize=1024)
def _first(repo: Path, versions: Sequence[tuple[str, float]], commit: str) -> int | None:  # fmt: skip
    """Which of these versions is the first that has this work. None if the last one doesn't, or if it isn't here."""
    [full] = who_has.commits_of(repo, [commit])
    if not full or not _in(repo, full, versions[-1][0]):
        return None
    return bisect_left(versions, True, key=lambda one: _in(repo, full, one[0]))


@lru_cache(maxsize=1024)
def _here(repo: Path, commit: str, line: str) -> bool:
    [full] = who_has.commits_of(repo, [commit]) if line else [""]
    return bool(full) and _in(repo, full, line)


@lru_cache(maxsize=1024)
def _since(repo: Path, ref: str, version: str, commit: str) -> tuple[float, str]:
    """When this work came onto the live line and with which version, by the log that Git keeps of it here. What once came onto
    the line stays there, so the first with it is found in six questions."""
    [full] = who_has.commits_of(repo, [commit])
    log = parity.read(repo, "log", "-g", "-n", "60", "--date=unix", "--format=%H%x00%gd", ref, "--")  # fmt: skip
    rows = [line.split("\0") for line in log.decode().splitlines() if "\0" in line]
    there = [(oid, float(when.rpartition("@{")[2].rstrip("}"))) for oid, when in rows]
    first = bisect_left(there, True, key=lambda one: not _in(repo, full, one[0]))
    return (
        (there[first - 1][1], there[first - 1][0]) if first else (time.time(), version)
    )


@lru_cache(maxsize=1024)
def _changes(repo: Path, tip: str, line: str) -> tuple[str, tuple[bytes, ...]]:
    """Where a piece left a line, and the files that it has changed since. Both empty if they have nothing in common."""
    base = parity.read(repo, "merge-base", line, tip, missing=True).decode().strip()
    names = parity.read(repo, "diff", "--name-only", "--no-renames", "-z", base, tip) if base else b""  # fmt: skip
    return base, tuple(name for name in names.split(b"\0") if name)


def _in(repo: Path, tip: str, line: str) -> bool:
    """Whether work is in a version: as the same commit, or, if a lead has put it together anew, with nearly all the lines it
    has added. Which file a line stands in now says nothing: a part can have been moved while it was put together. A short line
    stands everywhere, and a few are no proof."""
    if not parity.outside(repo, {tip}, [line]):
        return tip not in _back(repo, line)[0]
    base, names = _changes(repo, tip, line)
    if not base or len(names) > _MANY:
        return False
    there = parity.read(repo, "cat-file", "--batch", data=b"".join(line.encode() + b":" + name + b"\n" for name in names if b"\n" not in name))  # fmt: skip
    now = {one.strip() for one in there.splitlines()}
    diff = parity.read(repo, "diff", "-U0", "--no-renames", "--no-ext-diff", "--no-color", base, tip)  # fmt: skip
    added = [one[1:].strip() for one in diff.splitlines() if one[:1] == b"+" and one[:4] != b"+++ "]  # fmt: skip
    added = [one for one in added if len(one) > _SHORT]
    return len(added) >= _ENOUGH and sum(one in now for one in added) >= _MOST * len(added)  # fmt: skip
