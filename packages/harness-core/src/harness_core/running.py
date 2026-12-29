import os
import time
from bisect import bisect_left
from collections.abc import Sequence
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import live, older, older_git, own_changes, parity, paths, who_has
from harness_core.errors import HarnessError
from harness_core.leak.repository import lines
from harness_core.neighbours import Row

_MOST: Final = 0.9
_ENOUGH, _SHORT, _MANY = 10, 11, 150


class Runs(NamedTuple):
    repo: Path
    line: str
    ref: str
    sees: bool = False
    versions: tuple[tuple[str, float], ...] = ()
    back: tuple[str, ...] = ()
    at: float = 0
    history_only: bool = False

    @property
    def tip(self) -> str:
        if not self.sees:
            return self.line
        return self.versions[-1][0] if self.versions else ""


def of(state: Path, repo: Path, version: older_git.Version | None = None, *, identity: str = "") -> Runs:
    version = version or older_git.version(repo)
    runs = Runs(repo, version.tip, version.ref)
    how = live.plan(repo)
    if how.staging or how.via:
        from harness_core import live_release

        primary, index = live_release.member(repo, how)
        project = live.plan(primary)
        data = live.store(paths.resolve(state_dir=str(state)), primary).with_name("stages.json")
        saved = live_release.document(data.read_text()) if data.exists() else {}
        recorded = saved.get("history", [])
        pending: Row = saved.get("pending") or {}
        if saved.get("alert") or saved.get("returning") or pending.get("target") == "production" or not recorded or not recorded[0]["proven"]:
            return runs._replace(sees=True)
        versions = tuple(
            (live_release.release(item["release"], len(project.repositories)).commits[index], float(item["at"]))
            for item in reversed(recorded)
            if item["proven"]
        )
        return runs._replace(sees=True, versions=versions, at=versions[-1][1])
    config = paths.resolve(state_dir=str(state))
    if how.seen:
        all_ = live.runs(config, repo)
    else:
        from harness_core import change_page

        native, external = change_page.histories(config, repo, identity or own_changes.identity(repo))
        local = native.exists()
        if not local and not external.parent.exists():
            return runs
        runs = runs._replace(sees=True, history_only=True)
        try:
            all_ = live.runs(config, repo) if local else change_page.released(repo, external)
        except HarnessError, OSError, TypeError, LookupError:
            return runs
    there = sorted((one for one in all_ if one.state == live.LIVE and one.seen_at), key=lambda one: one.seen_at)
    versions = ((there[0].old, 0.0), *((one.new, one.seen_at) for one in there)) if there else ()
    last = there[-1].seen_at if there else 0
    at = max((max(one.seen_at, one.ended) for one in all_ if one.seen_at), default=0.0)
    return runs._replace(sees=True, at=at, versions=versions, back=tuple(one.new for one in all_ if one.state == live.BACK and one.seen_at > last))


class All:
    def __init__(self, state: Path, previous: Row | None = None) -> None:
        self.state = state
        self.recorded = {place.partition(" ")[0] for place, row in (previous or {}).items() if row.get("history_only")}
        self.known: dict[str, Runs] = {}
        self.places: dict[str, Path] | None = None

    def of(self, repo: str) -> Runs | None:
        if self.places is None:
            self.places = older.repositories(self.state)
        if repo not in self.known and repo in self.places:
            runs = of(self.state, self.places[repo], identity=repo)
            self.known[repo] = runs._replace(sees=True, history_only=True) if repo in self.recorded and not runs.sees else runs
        return self.known.get(repo)


def looked(runs: Runs, line: str = "") -> float:
    if runs.sees:
        return runs.at if runs.tip else 0.0
    return _committed(runs.repo, runs.line or line)


@lru_cache(maxsize=256)
def _committed(repo: Path, version: str) -> float:
    said = parity.read(repo, "log", "-1", "--no-show-signature", "--format=%ct", version, "--", missing=True) if version else b""
    return float(said or 0)


@lru_cache(maxsize=8)
def _released(repo: Path, versions: tuple[tuple[str, float], ...]) -> dict[str, tuple[str, float]]:
    from harness_core import wish_to_live

    commits = live.between(repo, versions[0][0], versions[-1][0])
    published = wish_to_live.first_live(versions[1:], commits)
    published.setdefault(versions[-1][0], versions[-1])
    return published


def asked(runs: Runs, commit: str, before: tuple[float, str], known: Row) -> tuple[tuple[float, str] | None, Row]:
    if runs.history_only:
        found = _released(runs.repo, runs.versions).get(commit) if runs.versions else None
        said = (found[1], found[0]) if found and commit not in _back(runs.repo, runs.tip)[0] else None
        return said, {"version": runs.tip, "said": said, "history_only": True}
    if known.get("history_only"):
        known, before = {}, (0.0, "")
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
    if known["version"] == runs.tip:
        return True
    if not runs.tip or not known["said"] and "files" not in known:
        return False
    if not (came := _between(runs.repo, known["version"], runs.tip)):
        return False
    if known["said"]:
        return came[0].isdisjoint(_back(runs.repo, runs.tip)[1])
    return came[1].isdisjoint(known["files"]) and not any(one.startswith(commit) for one in came[0])


@lru_cache(maxsize=64)
def _between(repo: Path, old: str, new: str) -> tuple[frozenset[str], frozenset[str]] | None:
    with suppress(HarnessError):
        if not parity.outside(repo, [old], [new]):
            names = parity.read(repo, "diff", "--name-only", "--no-renames", "-z", old, new)
            return frozenset(parity.outside(repo, [new], [old])), frozenset(map(os.fsdecode, names.split(b"\0")))
    return None


def since(runs: Runs, commit: str, before: tuple[float, str] = (0.0, "")) -> tuple[float, str] | None:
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
            here = (when, was) if was else _since(runs.repo, runs.ref, versions[0][0], commit)
            return when or here[0], here[1]
    if when and any(_here(runs.repo, one, runs.line) for one in its):
        return 0.0, ""
    return None


def taken_back(repo: Path, commit: str, version: str, after: str = "") -> bool:
    back, by = _back(repo, version)
    if after:
        old = _back(repo, after)
        back, by = back - old[0], by - old[1]
    return bool(by) and _gone(repo, commit, version, back, by)


def took_out(runs: Runs, path: str) -> bool:
    by = _back(runs.repo, runs.tip)[1]
    return bool(by) and (not path or path in _files(runs.repo, by))


@lru_cache(maxsize=64)
def _files(repo: Path, by: frozenset[str]) -> frozenset[str]:
    names = parity.read(repo, "log", "--no-walk", "--stdin", "-m", "--first-parent", "--no-renames", "--name-only", "-z", "--format=", data=lines(sorted(by)))
    return frozenset(name.strip() for name in names.decode(errors="surrogateescape").split("\0"))


@lru_cache(maxsize=256)
def _back(repo: Path, version: str) -> tuple[frozenset[str], frozenset[str]]:
    [full] = who_has.commits_of(repo, [version])
    back, by = older_git.taken_back(repo, full, time.time()) if full else ((), ())
    return frozenset(back), frozenset(by)


@lru_cache(maxsize=1024)
def _gone(repo: Path, commit: str, version: str, back: frozenset[str], by: frozenset[str]) -> bool:
    [full] = who_has.commits_of(repo, [commit])
    if older_git.alike(repo, commit, back):
        return older_git.publication(repo, version, {commit}).get(commit, "") in back
    if not full or _in(repo, full, version) or older_git.carried(repo, version, {full}):
        return False
    base = parity.read(repo, "merge-base", version, full, missing=True).decode().strip()
    return bool(base) and older_git.undone(repo, base, full, by)


@lru_cache(maxsize=1024)
def _first(repo: Path, versions: Sequence[tuple[str, float]], commit: str) -> int | None:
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
    [full] = who_has.commits_of(repo, [commit])
    log = parity.read(repo, "log", "-g", "-n", "60", "--date=unix", "--format=%H%x00%gd", ref, "--")
    rows = [line.split("\0") for line in log.decode().splitlines() if "\0" in line]
    there = [(oid, float(when.rpartition("@{")[2].rstrip("}"))) for oid, when in rows]
    first = bisect_left(there, True, key=lambda one: not _in(repo, full, one[0]))
    return (there[first - 1][1], there[first - 1][0]) if first else (time.time(), version)


@lru_cache(maxsize=1024)
def _changes(repo: Path, tip: str, line: str) -> tuple[str, tuple[bytes, ...]]:
    base = parity.read(repo, "merge-base", line, tip, missing=True).decode().strip()
    names = parity.read(repo, "diff", "--name-only", "--no-renames", "-z", base, tip) if base else b""
    return base, tuple(name for name in names.split(b"\0") if name)


def _in(repo: Path, tip: str, line: str) -> bool:
    if not parity.outside(repo, {tip}, [line]):
        return tip not in _back(repo, line)[0]
    base, names = _changes(repo, tip, line)
    if not base or len(names) > _MANY:
        return False
    there = parity.read(repo, "cat-file", "--batch", data=b"".join(line.encode() + b":" + name + b"\n" for name in names if b"\n" not in name))
    now = {one.strip() for one in there.splitlines()}
    diff = parity.read(repo, "diff", "-U0", "--no-renames", "--no-ext-diff", "--no-color", base, tip)
    added = [one[1:].strip() for one in diff.splitlines() if one[:1] == b"+" and one[:4] != b"+++ "]
    added = [one for one in added if len(one) > _SHORT]
    return len(added) >= _ENOUGH and sum(one in now for one in added) >= _MOST * len(added)
