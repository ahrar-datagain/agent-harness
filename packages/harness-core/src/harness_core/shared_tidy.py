"""Once a night the place puts the names of all machines together, so that they cost nothing, however many there are.

A visit writes a file for each name. With ten thousand of those each fetch in that repository takes a second longer. In one
file they cost next to nothing. Only the names below `refs/shared` go there. All others are somebody else's, and move all the
time.

**The commits stay as they are, each file of them by itself.** Git throws a pack away when it tidies up, and for a moment it can
believe that another pack holds the same (docs/git-packs.md). What we had packed could be lost by that. What is loose is not.

**One kind of name goes:** that of a state from before whose commit lies in a name that stays. It is found there as before, so
nothing is lost with it. Every other state stays and is counted."""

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
"""The hours in which it may begin, by the clock of the place. In them nobody waits for a check or a release there."""
EVERY_S: Final = 20 * 3600
"""Longer than a night and shorter than a day, so that each night has its turn."""
AGAIN_S: Final = 900
"""How long it waits after a try, whatever came of it. So a pause or an error doesn't start a process with each visit."""
LOCK_S: Final = 300.0
MANY: Final = 20_000
"""From so many names in one repository on they are felt, also in one file."""
KEPT: Final = "tidied.json"
UNSURE: Final = "unsure"


def begins(config: paths.HarnessPaths) -> None:
    """After a visit at night: start it in the background, if it was not done yet. Of all visits at one moment one does."""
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
    """By the clock as it is now. One from before the lock was taken can be older than what stands there."""
    return 0 <= time.time() - row.get(key, 0) < seconds


def _night() -> bool:
    return time.localtime().tm_hour in NIGHT


def _may(config: paths.HarnessPaths) -> bool:
    return _night() and not room.paused(config)


def reader() -> None:
    """All repositories that are due, one after another, for as long as it is night and no other project holds our starts."""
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
    """Whether each of them had its turn."""
    mains = {str(main): main for main in shared.repositories(config).values()}

    def there(known: Row) -> Row:
        rows = known.get("repos", {}).items()
        return {**known, "repos": {at: row for at, row in rows if at in mains}}

    # What is no project any more has nothing to say.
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
    """`at` is when it was done last, and `went` is of that time. Whatever fails later leaves both as they are."""
    now = time.time()

    def fn(known: Row) -> Row:
        repos = known.get("repos", {})
        last = {key: v for key, v in repos.get(at, {}).items() if key != "why"}
        row = {**last, "tried": now, **said} | ({} if "why" in said else {"at": now})
        return {**known, "repos": {**repos, at: row}}

    shared.change(config, KEPT, fn)


def tidy(config: paths.HarnessPaths, main: Path) -> Row:
    """One repository. Returns how many names there are, and which ones went with their commits, or `why` nothing was done."""
    with files.exclusive_lock(shared_take.lock_of(config, main), timeout_s=LOCK_S):
        found = shared.listed(main, f"{AREA}/", decides=True)
        if found.damaged or found.doubt:
            # Whatever can't be read may be the very name that should stay.
            return {"why": UNSURE}
        went = _elsewhere(main, found.good) if found.good else {}
        if found.good:
            # In this order, because what goes is one step for Git. So if anything fails, none has gone.
            shared_git.pack_names(main)
            shared_git.update(
                main, (f"delete {name} {oid}" for name, oid in went.items())
            )
    return {
        "names": len(found.good) - len(went),
        "went": {str(name): oid for name, oid in went.items()},
    }


def _elsewhere(main: Path, refs: Mapping[str, str]) -> dict[Name, str]:
    """The states from before whose commit also lies in a name that stays.

    That is a branch of the same machine as it is now, since a state of it is kept when it moves. Or it is the published line,
    or a later state. It is none of the branches here: whoever deletes one leaves nothing. And it is no open work, which is
    taken anew every few minutes. What another machine has may be meant for others than this one."""
    names = {name: oid for ref, oid in refs.items() if (name := shared.named(ref))}
    line = shared.published(main)
    found: dict[Name, str] = {}
    for machine in sorted({name.machine for name in names}):
        own = {name: oid for name, oid in names.items() if name.machine == machine}
        old = {name: oid for name, oid in own.items() if name.over}
        now = {oid for name, oid in own.items() if not name.over and name.kind == HEADS}
        commits = {*old.values()}
        # What lies before a state lies in that state. Its own commit doesn't, so of two that are the same none goes.
        # harness: allow-loop-io two questions for each machine, and there are few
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
