import os
import shutil
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Final, NamedTuple, cast

from harness_core import files, own_changes, parity, paths, shared, shared_git
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID, lines
from harness_core.neighbours_list import digest
from harness_core.shared import BEFORE, HEADS, OPEN, Later, Name, No, Row

LOCK_S: Final = 60.0
FETCH_S: Final = 1800
FREE: Final = 5 << 30


class Twice(No):
    def __init__(self, clone: str) -> None:
        super().__init__("another folder of this machine holds the same repository")
        self.clone = clone


def take(config: paths.HarnessPaths, then: Callable[[paths.HarnessPaths], None]) -> int:
    os.nice(10)
    done: Row
    try:
        done = _visit(config)
    except Twice as no:
        done = {"no": str(no), "goes": no.clone}
    except No as no:
        done = shared.refusal(no)
    except HarnessError as exc:
        done = shared.refusal(Later(f"{exc.code} there"))
    except OSError as exc:
        done = shared.refusal(Later(f"{type(exc).__name__} there"))
    if "no" not in done:
        then(config)
    with suppress(BrokenPipeError):
        os.write(1, b"0000\n\n\n\n\n")
        shared.say(1, done)
    return 0


def lock_of(config: paths.HarnessPaths, main: Path) -> Path:
    lock = shared.file(config, f"{digest(str(parity.store(main)))}.lock")
    files.ensure_private_dir(lock.parent, base=config.state)
    return lock


def _visit(config: paths.HarnessPaths) -> Row:
    asked = shared.hear(0)
    who = shared.caller(config, asked)
    main = shared.find(config, cast(Row, asked.get("repo") or {}))
    wants = _names(who, asked.get("names"))
    damaged = _names(who, asked.get("damaged"), damaged=True)
    if shutil.disk_usage(main).free < FREE:
        raise No(f"its disk has less than {FREE >> 30} GB free")
    try:
        with files.exclusive_lock(lock_of(config, main), timeout_s=LOCK_S):
            _only_one_clone(config, main, who, asked)
            shared.note_others(config, main, who, asked.get("others"))
            return {
                "at": str(main),
                **_take(main, who, wants, damaged, asked.get("doubt")),
            }
    except HarnessError as exc:
        if exc.code == "state_lock_busy":
            raise Later("it is just taking the commits of another machine") from None
        raise


def _only_one_clone(
    config: paths.HarnessPaths, main: Path, who: str, asked: Row
) -> None:
    clone, clones = asked.get("clone"), asked.get("clones")
    if not isinstance(clone, str) or not isinstance(clones, list):
        raise No("the question can't be read")
    key = f"{main}\n{who}"

    def first(known: Row) -> files.JSON:
        last = known.get(key, clone)
        if last != clone and last in cast(list[object], clones):
            raise Twice(str(last))
        return {**known, key: clone}

    shared.change(config, "clones.json", first)


def _names(who: str, said: object, *, damaged: bool = False) -> dict[Name, str]:
    found: dict[Name, str] = {}
    if isinstance(said, dict):
        for local, oid in cast(dict[str, object], said).items():
            kind = shared.local(local)
            name = kind and shared.named(str(Name(who, *kind)))
            number = isinstance(oid, str) and (damaged or OID.fullmatch(oid))
            if not kind or not isinstance(oid, str) or not number:
                break
            if name:
                found[name] = oid
            elif not damaged:
                break
        else:
            return found
    raise No("the list of names can't be read")


class _Has(NamedTuple):
    now: dict[Name, str]
    before: dict[Name, str]
    damaged: set[str]


def has(main: Path, who: str) -> _Has:
    good, damaged, _ = shared.listed(main, f"{shared.AREA}/{who}/")
    found = _Has({}, {}, damaged)
    for ref, oid in good.items():
        if name := shared.named(ref):
            (found.before if name.over else found.now)[name] = oid
    return found


def lies(config: paths.HarnessPaths) -> dict[str, dict[str, Row]]:
    found: dict[str, dict[str, Row]] = {}
    for main in shared.repositories(config).values():
        raw = parity.read(
            main, "for-each-ref", "--format=%(refname)", f"{shared.AREA}/"
        )
        for name in map(shared.named, os.fsdecode(raw).split("\n")):
            if name:
                none = {HEADS: 0, OPEN: 0, BEFORE: 0, "since": 0.0}
                of = found.setdefault(str(main), {}).setdefault(name.machine, none)
                of[BEFORE if name.over else name.kind] += 1
                if name.since:
                    of["since"] = min(of["since"] or name.since, name.since)
    return found


def outside(main: Path, commits: Collection[str], tips: Iterable[str]) -> set[str]:
    if not commits:
        return set()
    asked = lines([*commits, *(f"^{tip}" for tip in tips)])
    walked = parity.read(main, "rev-list", "--stdin", data=asked).decode().split()
    return {*commits} & {*walked}


def _take(
    main: Path,
    who: str,
    wants: Mapping[Name, str],
    damaged: Collection[Name],
    doubt: object,
) -> Row:
    last, line = has(main, who), shared.published(main)
    wants = {name: oid for name, oid in wants.items() if str(name) not in last.damaged}
    moved = [name for name, oid in wants.items() if last.now.get(name, oid) != oid]
    gone = [name for name in last.now if name not in wants and name not in damaged]
    if doubt:
        gone = []
    new = {oid for name, oid in wants.items() if name not in last.now}
    there = {*own_changes.here(main, new)}
    done = there - outside(main, there, line)
    lacks = {
        name: oid
        for name, oid in wants.items()
        if name in moved or name not in last.now and oid not in done
    }
    old = {last.now[name] for name in (*moved, *gone)}
    alone = outside(main, old, line)
    kept = {(name._replace(over=""), oid) for name, oid in last.before.items()}
    now, orders = time.time(), list[str]()
    for name in (*moved, *gone):
        oid = last.now[name]
        stays = name.kind == HEADS or name in gone
        if stays and oid in alone and (name, oid) not in kept:
            orders.append(f"update {name.was(oid, now)} {oid}")
    orders += [f"delete {name} {last.now[name]}" for name in gone]
    shared_git.update(main, orders)
    shared.say(1, {"lacks": len(lacks)})
    if lacks:
        by_name = {str(name): oid for name, oid in lacks.items()}
        shared_git.fetch(main, 0, 1, by_name, FETCH_S)
    _tidy(main, who, wants, moved)
    said: Row = {"done": len(lacks), "names": len(wants)}
    return said | {"damaged": sorted(last.damaged)}


def _tidy(
    main: Path, who: str, wants: Mapping[Name, str], moved: Collection[Name]
) -> None:
    if not moved:
        return
    base = {name for name in moved if name.kind == HEADS}
    left = {
        name: oid
        for name, oid in has(main, who).before.items()
        if name._replace(over="") in base
    }
    alone = outside(main, {*left.values()}, {wants[name] for name in base})
    shared_git.update(
        main,
        (f"delete {name} {oid}" for name, oid in left.items() if oid not in alone),
    )
