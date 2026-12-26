"""Bring the published lines back from the shared place, even where nobody has made a commit.

Only a name that we created and that still has its twin belongs to us. The two move in one Git transaction. A fetch by
somebody else takes that remote out of our hands, also if it comes while the commits are on their way.
"""

import shutil
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Final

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


def _ours(repo: Path) -> dict[str, str]:
    """Which names we can give, with their old numbers or the empty string for a new one."""
    wanted = shared.line_names(repo)
    prefixes = {parity.REMOTE + ref.split("/")[2] + "/" for ref in wanted}
    # A name without its twin, a different number or a symbolic name all mean that this remote is somebody else's.
    refs = shared.tracking(repo, _TWIN, *prefixes)
    taken: set[str] = set()
    for ref, oid in refs.items():
        name = ref.removeprefix(_TWIN).removeprefix(parity.REMOTE)
        other = parity.REMOTE if ref.startswith(_TWIN) else _TWIN
        if not oid or refs.get(other + name) != oid:
            taken.add(name.partition("/")[0])
    return {ref: refs.get(ref, "") for ref in wanted if ref.split("/")[2] not in taken}


def _move(repo: Path, old: dict[str, str], tips: dict[str, str], why: list[str]) -> int:
    # Check each old name against its own successor. A different line can still contain what this one lost.
    moved = {name: oid for name, oid in tips.items() if old[name]}
    if moved:
        columns = " ".join(f"%(ahead-behind:{oid})" for oid in moved.values())
        form = f"--format=%(refname) %(objectname) {columns}"
        raw = parity.read(repo, "for-each-ref", form, *moved)
        here = {
            name: (oid, counts)
            for name, oid, *counts in (r.split() for r in raw.decode().splitlines())
        }
        for i, name in enumerate(moved):
            oid, counts = here[name]
            if oid != old[name]:
                raise No("a published name just changed here")
            if counts[2 * i] != "0":
                short = name.removeprefix(parity.REMOTE)
                why.append(
                    shared.plain(
                        f"{repo.name}: {short} was rewritten or went back. Kept {oid[:12]}."
                    )
                )
                del tips[name]
    orders: list[str] = []
    for name, oid in tips.items():
        for ref in (name, _TWIN + name.removeprefix(parity.REMOTE)):
            orders.append(f"update {ref} {oid} {old[name] or '0' * len(oid)}")
    shared_git.update(
        repo, (word for order in orders for word in ("option no-deref", order))
    )
    return len(tips)


def _visit(
    config: paths.HarnessPaths, place: Place, repos: Mapping[Path, Path], result: Row
) -> None:
    why: list[str] = result["why"]
    ask: Row = {}
    here: dict[str, tuple[Path, dict[str, str]]] = {}
    for repo in repos.values():
        try:
            # harness: allow-loop-io one inventory per repository, whatever the number of lines
            if machines.may_have(config, place.name, repo) and (ours := _ours(repo)):
                key = str(len(here))
                ask[key] = shared.about(repo)
                here[key] = repo, ours
        except shared.Meant:
            continue  # No first commit or only part of its history, as when sending.
        except (HarnessError, OSError, No) as exc:
            why.append(shared.plain(f"{repo.name}: {exc}"))
    greeted = False
    # One question for all. Only a repository missing objects needs a line of its own, and the first takes this one.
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
                shared.plain(f"{here[k][0].name} cannot be read there")
                for k in answer["unread"]
            )
            used = False
            for key, row in answer["lines"].items():
                repo, old = here[key]
                try:
                    offered: dict[str, str] = row["tips"]
                    tips = {
                        name: oid
                        for name, oid in offered.items()
                        if name in old and oid != old[name]
                    }
                    if not tips:
                        continue
                    if key not in batch or not all(
                        OID.fullmatch(oid) and oid.strip("0") for oid in tips.values()
                    ):
                        raise No("the list of commits cannot be read")
                    # harness: allow-loop-io Git takes all the lines of a repository together
                    commits = set(tips.values())
                    missing = commits.difference(own_changes.here(repo, commits))
                    anew = not missing and not shared_get.complete(repo, commits)
                    if anew:
                        missing = commits
                    if missing and used:
                        batches.append({key: ask[key]})
                        continue
                    if missing and shutil.disk_usage(repo).free < shared_take.FREE:
                        raise No("less than 5 GB free")
                    used |= bool(missing)
                    with shared_get.receiving(line, repo, row, missing, anew=anew):
                        if missing and not shared_get.complete(repo, commits):
                            raise No("what came is not whole")
                        result["moved"] += _move(repo, old, tips, why)
                except _ERRORS as exc:
                    why.append(shared.plain(f"{repo.name}: {exc}"))


def due(config: paths.HarnessPaths, place: Place, repos: Mapping[Path, Path]) -> None:
    """The reports of who works where have only projects with threads, and no names for the tips."""
    if 0 <= time.time() - shared.kept(config, KEPT).get("at", 0) < EVERY_S:
        return
    result: Row = {"moved": 0, "why": []}
    try:
        _visit(config, place, repos, result)
    except _ERRORS as exc:
        result["why"].append(shared.plain(exc))
    shared.keep(config, KEPT, {"at": time.time(), **result})
