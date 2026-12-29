import os
import time
from collections.abc import Collection, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Final

from harness_core import (
    files,
    migration_view,
    parity,
    paths,
    room,
    shared,
    shared_git,
    shared_take,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import lines
from harness_core.shared import AREA, HEADS, Name, Row

NIGHT: Final = range(1, 4)
EVERY_S: Final = 20 * 3600
AGAIN_S: Final = 900
LOCK_S: Final = 300.0
MANY: Final = 20_000
KEPT: Final = "tidied.json"
UNSURE: Final = "unsure"


def begins(config: paths.HarnessPaths) -> None:
    mine = False

    def tries(known: Row) -> Row:
        nonlocal mine
        mine = _due(known)
        return {**known, "tried": time.time()} if mine else known

    with suppress(HarnessError, OSError):
        if _night() and _due(shared.kept(config, KEPT)):
            shared.change(config, KEPT, tries)
        if mine:
            migration_view.away("from harness_core.shared_tidy import reader; reader()")


def _due(known: Row) -> bool:
    return not _young(known, "at", EVERY_S) and not _young(known, "tried", AGAIN_S)


def _young(row: Row, key: str, seconds: float) -> bool:
    return 0 <= time.time() - row.get(key, 0) < seconds


def _night() -> bool:
    return time.localtime().tm_hour in NIGHT


def _may(config: paths.HarnessPaths) -> bool:
    return _night() and not room.paused(config)


def reader() -> None:
    os.nice(19)
    config = paths.resolve()
    lock = shared.file(config, "tidy.lock")
    with suppress(HarnessError):
        if not _may(config):
            return
        files.ensure_private_dir(lock.parent, base=config.state)
        with files.exclusive_lock(lock, timeout_s=0):
            if _all(config):
                now = time.time()
                shared.change(config, KEPT, lambda known: {**known, "at": now})


def _all(config: paths.HarnessPaths) -> bool:
    mains = {str(main): main for main in shared.repositories(config).values()}

    def there(known: Row) -> Row:
        rows = known.get("repos", {}).items()
        return {**known, "repos": {at: row for at, row in rows if at in mains}}

    shared.change(config, KEPT, there)
    for at, main in mains.items():
        last = shared.kept(config, KEPT).get("repos", {}).get(at, {})
        if _young(last, "tried", EVERY_S) and not last.get("why"):
            continue
        if not _may(config):
            return False
        _note(config, at, _one(config, main))
    return True


def _one(config: paths.HarnessPaths, main: Path) -> Row:
    try:
        return tidy(config, main)
    except HarnessError as exc:
        return {"why": exc.code}
    except OSError as exc:
        return {"why": type(exc).__name__}


def _note(config: paths.HarnessPaths, at: str, said: Row) -> None:
    now = time.time()

    def fn(known: Row) -> Row:
        repos = known.get("repos", {})
        last = {key: v for key, v in repos.get(at, {}).items() if key != "why"}
        row = {**last, "tried": now, **said} | ({} if "why" in said else {"at": now})
        return {**known, "repos": {**repos, at: row}}

    shared.change(config, KEPT, fn)


def tidy(config: paths.HarnessPaths, main: Path) -> Row:
    with files.exclusive_lock(shared_take.lock_of(config, main), timeout_s=LOCK_S):
        found = shared.listed(main, f"{AREA}/", decides=True)
        if found.damaged or found.doubt:
            return {"why": UNSURE}
        went = _elsewhere(main, found.good) if found.good else {}
        if found.good:
            shared_git.pack_names(main)
            shared_git.update(
                main, (f"delete {name} {oid}" for name, oid in went.items())
            )
    return {
        "names": len(found.good) - len(went),
        "went": {str(name): oid for name, oid in went.items()},
    }


def _elsewhere(main: Path, refs: Mapping[str, str]) -> dict[Name, str]:
    names = {name: oid for ref, oid in refs.items() if (name := shared.named(ref))}
    line = shared.published(main)
    found: dict[Name, str] = {}
    for machine in sorted({name.machine for name in names}):
        own = {name: oid for name, oid in names.items() if name.machine == machine}
        old = {name: oid for name, oid in own.items() if name.over}
        now = {oid for name, oid in own.items() if not name.over and name.kind == HEADS}
        commits = {*old.values()}
        apart = shared_take.outside(
            main, commits, {*line, *now, *_parents(main, commits)}
        )
        found |= {name: oid for name, oid in old.items() if oid not in apart}
    return found


def _parents(main: Path, commits: Collection[str]) -> set[str]:
    if not commits:
        return set()
    asked = ("rev-list", "--no-walk", "--parents", "--stdin")
    raw = parity.read(main, *asked, data=lines([*commits])).decode()
    return {parent for row in raw.splitlines() for parent in row.split()[1:]}
