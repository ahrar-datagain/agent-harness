"""Bring the published lines back from the shared place, even where nobody has made a commit.

Only a name that still has its twin or that came with a copy of the repository belongs to us. A direct fetch that
changes the name wins, even if it comes while the commits are on their way.
"""

import shutil
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import (
    machines,
    own_changes,
    parity,
    paths,
    shared,
    shared_get,
    shared_git,
    shared_give,
    shared_take,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID
from harness_core.shared import No, Place, Row

EVERY_S: Final = 120
KEPT: Final = "lines.json"
_TWIN: Final = "refs/harness/published/"
_ERRORS: Final = (
    HarnessError,
    OSError,
    ValueError,
    LookupError,
    TypeError,
    AttributeError,
)


class _Here(NamedTuple):
    repo: Path
    ours: dict[str, str]
    existing: dict[str, str]
    twins: dict[str, str]
    logs: dict[str, str]


def _twin(ref: str) -> str:
    return _TWIN + ref.removeprefix(parity.REMOTE)


def _ours(repo: Path, urls: list[tuple[str, str]] | None = None) -> _Here:
    """Ask for the exact published names, however many other branches the remote has."""
    names = shared.line_names(repo)
    refs = shared.tracking(repo, *names, *map(_twin, names))
    twins = {name: refs[_twin(name)] for name in names if _twin(name) in refs}
    ours = {
        name: refs.get(name, "")
        for name in names
        if refs.get(name) == twins.get(name) and refs.get(name) != ""
    }
    separate = names - ours.keys()
    existing = {name: refs[name] for name in separate if refs.get(name)}
    return _Here(
        repo, ours, existing, twins, shared.copied_lines(repo, existing, urls=urls)
    )


def _choose(local: _Here, row: Row, stays: list[str]) -> dict[str, str]:
    """Leave independently fetched names alone. Matching the commit alone would also take them over."""
    offered: dict[str, str] = row["tips"]
    tips = {
        name: oid
        for name, oid in offered.items()
        if name in local.ours and oid != local.ours[name]
    }
    for ref, oid in local.existing.items():
        if ref not in offered:
            continue
        mark = local.logs.get(ref)
        if (
            mark
            and mark == row.get("copies", {}).get(ref)
            and local.twins.get(ref) != ""
        ):
            tips[ref] = offered[ref]
            continue
        count = row.get("behind", {}).get(ref)
        reason = "distance unknown"
        if oid == offered[ref]:
            reason = "same commit, no record of a copy"
        elif type(count) is int:
            reason = f"{count} commit{'s' if count != 1 else ''} behind"
        label = ref.removeprefix(parity.REMOTE)
        stays.append(
            shared.plain(f"{local.repo.name}: {label} stays at {oid[:12]} ({reason})")
        )
    return tips


def _move(local: _Here, tips: dict[str, str], result: Row) -> None:
    """Each old name is checked against its own successor, because a different line can still contain what this one lost. That
    is asked again once Git has brought the commits, and the last step checks both old values under its lock."""
    repo, old = local.repo, local.ours | local.existing
    moved = {name: oid for name, oid in tips.items() if old[name] and oid != old[name]}
    for name, (oid, ahead, _) in shared.distances(repo, moved).items():
        if oid != old[name]:
            raise No("a published name just changed here")
        if ahead:
            short = name.removeprefix(parity.REMOTE)
            result["why"].append(
                shared.plain(
                    f"{repo.name}: {short} was rewritten or went back. Kept {oid[:12]}."
                )
            )
            del tips[name]
    adopting = tips.keys() & local.existing.keys()
    current = _ours(repo)
    for ref in tips:
        if ref in adopting:
            same = (
                current.existing.get(ref) == old[ref]
                and current.logs.get(ref) == local.logs[ref]
            )
        else:
            same = current.ours.get(ref) == old[ref]
        if not same or current.twins.get(ref) != local.twins.get(ref):
            raise No("a published name, address or log just changed here")
    orders: list[str] = []
    for ref, oid in tips.items():
        empty = "0" * len(oid)
        if old[ref] == oid:
            orders.append(f"verify {ref} {oid}")
        else:
            orders.append(f"update {ref} {oid} {old[ref] or empty}")
        orders.append(f"update {_twin(ref)} {oid} {local.twins.get(ref, empty)}")
    shared_git.update(
        repo, (word for order in orders for word in ("option no-deref", order))
    )
    result["moved"] += sum(oid != old[ref] for ref, oid in tips.items())
    result["adopted"] += len(adopting)


def _visit(
    config: paths.HarnessPaths, place: Place, repos: Mapping[Path, Path], result: Row
) -> None:
    """A repository without a first commit, or with only a part of its history, is left out, as when sending. All are asked for
    in one question. Only one that lacks commits needs a line of its own, and the first of them takes this one."""
    why: list[str] = result["why"]
    ask: Row = {}
    here: dict[str, _Here] = {}
    stores: dict[str, str] = {}
    for store, repo in repos.items():
        try:
            # harness: allow-loop-io one inventory per repository, whatever the number of lines
            if machines.may_have(config, place.name, repo):
                urls = shared.addresses(repo)
                local = _ours(repo, urls)
                key = str(len(here))
                stores[key] = str(store)
                ask[key] = shared.about(repo, urls) | {
                    "existing": local.existing,
                    "logs": local.logs,
                }
                here[key] = local
        except shared.Meant:
            continue
        except (HarnessError, OSError, No) as exc:
            why.append(shared.plain(f"{repo.name}: {exc}"))
    greeted = False
    batches = [ask] if ask else []
    while batches:
        batch = batches.pop()
        with shared_get.line_to(place, "give") as line:
            question = {"v": shared_give.LINES, "repos": batch, "words": {}}
            try:
                answer = shared_get.heard(line, config, place, question)
            except shared.Again:
                if greeted:
                    raise
                greeted = True
                batches.append(batch)
                continue
            why.extend(
                shared.plain(f"{here[k].repo.name} cannot be read there")
                for k in answer["unread"]
            )
            used = False
            for key, row in answer["lines"].items():
                local = here[key]
                repo = local.repo
                try:
                    stays: list[str] = []
                    tips = _choose(local, row, stays)
                    if key not in batch or not all(
                        OID.fullmatch(oid) and oid.strip("0") for oid in tips.values()
                    ):
                        raise No("the list of commits cannot be read")
                    # harness: allow-loop-io Git takes all the lines of a repository together
                    commits = {
                        oid
                        for name, oid in tips.items()
                        if oid != local.existing.get(name)
                    }
                    missing = commits.difference(own_changes.here(repo, commits))
                    anew = (
                        bool(commits)
                        and not missing
                        and not shared_get.complete(repo, commits)
                    )
                    if anew:
                        missing = commits
                    if missing and used:
                        batches.append({key: ask[key]})
                        continue
                    result["stays"].extend(stays)
                    if missing and shutil.disk_usage(repo).free < shared_take.FREE:
                        raise No("less than 5 GB free")
                    used |= bool(missing)
                    before = len(why)
                    if tips:
                        with shared_get.receiving(line, repo, row, missing, anew=anew):
                            if missing and not shared_get.complete(repo, commits):
                                raise No("what came is not whole")
                            _move(local, tips, result)
                    known = {
                        name: oid for name, oid in (local.ours | tips).items() if oid
                    }
                    if (
                        known
                        and len(why) == before
                        and key not in answer["unread"]
                        and all(
                            row["tips"].get(name) == oid for name, oid in known.items()
                        )
                    ):
                        result["repos"][stores[key]] = {
                            "ok": True,
                            "at": time.time(),
                            "tips": known,
                        }
                except _ERRORS as exc:
                    why.append(shared.plain(f"{repo.name}: {exc}"))


def due(config: paths.HarnessPaths, place: Place, repos: Mapping[Path, Path]) -> None:
    """The reports of who works where have only projects with threads, and no names for the tips. A visit that was left out or
    went wrong keeps the time of the last confirmation, never its good verdict."""
    previous = shared.kept(config, KEPT)
    if 0 <= time.time() - previous.get("at", 0) < EVERY_S:
        return
    last = previous.get("repos", {})
    checked = {
        str(git): {**last[str(git)], "ok": False} for git in repos if str(git) in last
    }
    result: Row = {"moved": 0, "adopted": 0, "stays": [], "why": [], "repos": checked}
    try:
        _visit(config, place, repos, result)
    except _ERRORS as exc:
        result["why"].append(shared.plain(exc))
    shared.keep(config, KEPT, {"at": time.time(), **result})
