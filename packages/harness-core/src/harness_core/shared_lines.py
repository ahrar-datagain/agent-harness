import shutil
import subprocess
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager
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
_FOLLOWED: Final = "refs/harness/followed/"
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
    apart: dict[str, str]
    followed: dict[str, str]


def _twin(ref: str) -> str:
    return _TWIN + ref.removeprefix(parity.REMOTE)


def _followed(ref: str) -> str:
    return _FOLLOWED + ref.removeprefix(parity.REMOTE)


def _ours(repo: Path, urls: list[tuple[str, str]] | None = None) -> _Here:
    names = shared.line_names(repo)
    refs = shared.tracking(repo, *names, *map(_twin, names), _FOLLOWED)
    twins = {name: refs[_twin(name)] for name in names if _twin(name) in refs}
    ours = {name: refs.get(name, "") for name in names if refs.get(name) == twins.get(name) and refs.get(name) != ""}
    separate = names - ours.keys()
    existing = {name: refs[name] for name in separate if refs.get(name)}
    remotes = {remote for remote, _ in urls or ()}
    apart = {
        name: refs.get(name, "")
        for name in separate
        if twins.get(name) and refs.get(name) != "" and name.removeprefix(parity.REMOTE).partition("/")[0] not in remotes
    }
    followed = {parity.REMOTE + ref.removeprefix(_FOLLOWED): oid for ref, oid in refs.items() if oid and ref.startswith(_FOLLOWED)}
    return _Here(repo, ours, existing, twins, shared.copied_lines(repo, existing, urls=urls), apart, followed)


def _choose(local: _Here, row: Row, stays: list[str]) -> dict[str, str]:
    offered: dict[str, str] = row["tips"]
    tips = {name: oid for name, oid in offered.items() if name in local.ours and oid != local.ours[name]}
    for ref, oid in local.existing.items():
        if ref not in offered:
            continue
        mark = local.logs.get(ref)
        if mark and mark == row.get("copies", {}).get(ref) and local.twins.get(ref) != "":
            tips[ref] = offered[ref]
            continue
        count = row.get("behind", {}).get(ref)
        reason = "distance unknown"
        if oid == offered[ref]:
            reason = "same commit, no record of a copy"
        elif type(count) is int:
            reason = f"{count} commit{'s' if count != 1 else ''} behind"
        label = ref.removeprefix(parity.REMOTE)
        stays.append(shared.plain(f"{local.repo.name}: {label} stays at {oid[:12]} ({reason})"))
    return tips


def _move(local: _Here, tips: dict[str, str], result: Row) -> None:
    repo, old = local.repo, local.ours | local.existing
    moved = {name: oid for name, oid in tips.items() if old[name] and oid != old[name]}
    for name, (oid, ahead, _) in shared.distances(repo, moved).items():
        if oid != old[name]:
            raise No("a published name just changed here")
        if ahead:
            short = name.removeprefix(parity.REMOTE)
            result["why"].append(shared.plain(f"{repo.name}: {short} was rewritten or went back. Kept {oid[:12]}."))
            del tips[name]
    adopting = tips.keys() & local.existing.keys()
    current = _ours(repo)
    for ref in tips:
        if ref in adopting:
            same = current.existing.get(ref) == old[ref] and current.logs.get(ref) == local.logs[ref]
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
    shared_git.update(repo, (word for order in orders for word in ("option no-deref", order)))
    result["moved"] += sum(oid != old[ref] for ref, oid in tips.items())
    result["adopted"] += len(adopting)


def _follow(local: _Here, moves: dict[str, str], stays: list[str]) -> set[str]:
    known = local.twins | local.followed
    starts = {name: _followed(name) if name in local.followed else _twin(name) for name in moves}
    far = shared.distances(local.repo, {starts[name]: oid for name, oid in moves.items()})
    orders = [f"delete {_followed(name)} {oid}" for name, oid in local.followed.items() if name not in local.apart]
    kept: set[str] = set()
    for name, oid in moves.items():
        was, ahead, _ = far[starts[name]]
        if was != known[name]:
            raise No("a published name just changed here")
        if ahead:
            kept.add(name)
            short = name.removeprefix(parity.REMOTE)
            stays.append(shared.plain(f"{local.repo.name}: {short} was rewritten or went back. Its record stays at {was[:12]}."))
            continue
        empty = "0" * len(oid)
        orders.append(f"verify {name} {local.apart[name] or empty}")
        orders.append(f"verify {_twin(name)} {local.twins[name]}")
        orders.append(f"update {_followed(name)} {oid} {local.followed.get(name, empty)}")
    shared_git.update(local.repo, (word for order in orders for word in ("option no-deref", order)))
    return kept


def _unconfirmed(entry: Row) -> Row:
    said = {**entry, "ok": False}
    if "apart" in entry:
        said["apart"] = {name: {**one, "ok": False} for name, one in entry["apart"].items()}
    return said


def _confirm(entry: Row, own: Mapping[str, str], confirmed: dict[str, str]) -> None:
    last: dict[str, Row] = entry.get("earlier", {}) | {name: {"tip": oid, "at": entry["at"]} for name, oid in entry.get("tips", {}).items()}
    entry["earlier"] = {name: last[name] for name, oid in own.items() if name not in confirmed and name in last and last[name]["tip"] == oid}
    entry.update(ok=True, at=time.time(), tips=confirmed)


def _note(local: _Here, entry: Row) -> None:
    before: Row = entry.pop("apart", {})
    known = local.twins | local.followed
    now: Row = {}
    for name, visible in local.apart.items():
        last = before.get(name, {})
        at = last.get("at", 0) if last.get("record") == known[name] else 0
        now[name] = {"record": known[name], "visible": visible, "at": at, "ok": False}
    if now:
        entry["apart"] = now


def _readable(tips: Mapping[str, str]) -> bool:
    return all(OID.fullmatch(oid) and oid.strip("0") for oid in tips.values())


def _lacks(repo: Path, commits: set[str]) -> tuple[set[str], bool]:
    missing = commits.difference(own_changes.here(repo, commits))
    anew = bool(commits) and not missing and not shared_get.complete(repo, commits)
    return commits if anew else missing, anew


def _room(repo: Path) -> None:
    if shutil.disk_usage(repo).free < shared_take.FREE:
        raise No("less than 5 GB free")


@contextmanager
def _whole(line: subprocess.Popen[bytes], repo: Path, row: Row, commits: set[str], missing: set[str], anew: bool) -> Generator[None]:
    with shared_get.receiving(line, repo, row, missing, anew=anew):
        if missing and not shared_get.complete(repo, commits):
            raise No("what came is not whole")
        yield


def _visit(config: paths.HarnessPaths, place: Place, repos: Mapping[Path, Path], result: Row) -> None:
    why: list[str] = result["why"]
    ask: Row = {}
    here: dict[str, _Here] = {}
    stores: dict[str, str] = {}
    for store, repo in repos.items():
        try:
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
                entry = result["repos"].get(str(store), {"ok": False, "at": 0, "tips": {}})
                _note(local, entry)
                if local.apart:
                    result["repos"][str(store)] = entry
        except shared.Meant:
            continue
        except (HarnessError, OSError, No) as exc:
            why.append(shared.plain(f"{repo.name}: {exc}"))
    greeted = False
    batches = [ask] if ask else []
    later: list[Row] = []
    stepped: set[str] = set()
    while batches or later:
        batch = (batches or later).pop()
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
            except _ERRORS as exc:
                if not batch.keys() <= stepped:
                    raise
                result["stays"].append(shared.plain(f"a record could not follow ({exc})"))
                return
            why.extend(shared.plain(f"{here[k].repo.name} cannot be read there") for k in answer["unread"])
            used = False
            for key, row in answer["lines"].items():
                if key in stepped:
                    continue
                local = here[key]
                repo = local.repo
                try:
                    stays: list[str] = []
                    tips = _choose(local, row, stays)
                    if key not in batch or not _readable(tips):
                        raise No("the list of commits cannot be read")
                    commits = {oid for name, oid in tips.items() if oid != local.existing.get(name)}
                    missing, anew = _lacks(repo, commits)
                    if missing and used:
                        batches.append({key: ask[key]})
                        continue
                    stepped.add(key)
                    result["stays"].extend(stays)
                    if missing:
                        _room(repo)
                    used |= bool(missing)
                    if tips:
                        with _whole(line, repo, row, commits, missing, anew):
                            _move(local, tips, result)
                    known = {name: oid for name, oid in (local.ours | tips).items() if oid}
                    confirmed = {name: oid for name, oid in known.items() if row["tips"].get(name) == oid}
                    if confirmed and key not in answer["unread"]:
                        _confirm(result["repos"].setdefault(stores[key], {"at": 0}), known, confirmed)
                except _ERRORS as exc:
                    why.append(shared.plain(f"{repo.name}: {exc}"))
            for key, row in answer["lines"].items():
                if key not in stepped or key not in batch:
                    continue
                local = here[key]
                repo = local.repo
                try:
                    tips = {name: row["tips"][name] for name in local.apart if name in row["tips"]}
                    if not _readable(tips):
                        raise No("the list of commits cannot be read")
                    moves = {name: oid for name, oid in tips.items() if oid != local.followed.get(name)}
                    commits = {*moves.values()}
                    missing, anew = _lacks(repo, commits)
                    if missing and used:
                        later.append({key: ask[key]})
                        continue
                    if missing:
                        _room(repo)
                    used |= bool(missing)
                    with _whole(line, repo, row, commits, missing, anew):
                        kept = _follow(local, moves, result["stays"])
                    for name in tips.keys() - kept:
                        result["repos"][stores[key]]["apart"][name].update(record=tips[name], at=time.time(), ok=True)
                except _ERRORS as exc:
                    result["stays"].append(shared.plain(f"{repo.name}: a record could not follow ({exc})"))


def due(config: paths.HarnessPaths, place: Place, repos: Mapping[Path, Path]) -> None:
    previous = shared.kept(config, KEPT)
    if 0 <= time.time() - previous.get("at", 0) < EVERY_S:
        return
    last = previous.get("repos", {})
    checked = {str(git): _unconfirmed(last[str(git)]) for git in repos if str(git) in last}
    result: Row = {"moved": 0, "adopted": 0, "stays": [], "why": [], "repos": checked}
    try:
        _visit(config, place, repos, result)
    except _ERRORS as exc:
        result["why"].append(shared.plain(exc))
    shared.keep(config, KEPT, {"at": time.time(), **result})
