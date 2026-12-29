import os
import signal
import sqlite3
import threading
import time
from collections.abc import Generator, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Final, cast

from harness_core import (
    files,
    machines,
    own_changes,
    paths,
    screen,
    shared,
    shared_git,
)
from harness_core.errors import HarnessError
from harness_core.neighbours_list import digest
from harness_core.processes import finish_group
from harness_core.shared import Again, Away, Later, No, Place, Row
from harness_core.shared_wake import ALIVE_S, OFF_S, mark, wakes, young
from harness_core.stays import exchanged, rests

LOOKS_S: Final = 3.0
CALM_S: Final = 10.0
STAYS_S: Final = 90
LIFE_S: Final = 600
PROJECTS_S: Final = 60
TROUBLE_S: Final = 60
AGAIN_S: Final = (30, 60, 120, 240, 300)
REFUSED_S: Final = 3600
ANSWER_S: Final = 180.0
SEND_S: Final = 2000.0
AT_ONCE: Final = 2
LINE: Final = "line"


def sign(store: Path, *, roots: Iterable[str] = shared.GOES) -> str:
    found: list[object] = []
    for begins in roots:
        for folder, folders, _ in os.walk(store / begins):
            folders.sort()
            with suppress(OSError):
                found.append((folder, os.stat(folder).st_mtime_ns))
    for name in ("packed-refs", "reftable/tables.list"):
        with suppress(OSError):
            at = os.stat(store / name)
            found.append((name, at.st_mtime_ns, at.st_size, at.st_ino))
    return digest(found)


def confirmed(config: paths.HarnessPaths, store: Path, sent: Row) -> bool:
    if not shared.goal(config):
        return False
    row = sent.get(str(store), {})
    said = row.get("said", {})
    clear = all(said.get(k) == [] for k in ("damaged", "there")) and said.get("doubt") == ""
    return clear and row.get("sign") == sign(store)


def visit(config: paths.HarnessPaths, place: Place, store: Path, repos: Mapping[Path, Path]) -> Row:
    with suppress(Again):
        return _visit(config, place, store, repos)
    return _visit(config, place, store, repos)


def _visit(config: paths.HarnessPaths, place: Place, store: Path, repos: Mapping[Path, Path]) -> Row:
    main = repos[store]
    if not machines.may_have(config, place.name, main):
        raise shared.Chosen(f"{place.name} may not have it by the settings here")
    found, damaged, doubt = shared.listed(main, *shared.GOES, decides=True)
    goes = {ref: oid for ref, oid in found.items() if shared.goes(ref)}
    clones = {digest(str(one)): folder for one, folder in repos.items()}
    try:
        about = shared.about(main)
    except HarnessError:
        if found or damaged or doubt:
            raise
        raise shared.Meant(f"{main.name} has no commit yet") from None
    asked: Row = {
        "repo": about,
        "names": goes,
        "damaged": dict.fromkeys(damaged, ""),
    }
    asked |= {"clone": digest(str(store)), "clones": [*clones]}
    asked |= {"who": shared.me(config), "others": shared.others(config, main)}
    asked["doubt"] = bool(doubt)
    line = shared.begin(place.there, "take")
    assert line.stdin and line.stdout
    source, sink = line.stdout.fileno(), line.stdin.fileno()
    late = threading.Timer(ANSWER_S, finish_group, (line,))
    late.start()
    try:
        try:
            shared.say(sink, asked)
            said = shared.hear(source)
            if said.get("lacks"):
                late.cancel()
                late = threading.Timer(SEND_S, finish_group, (line,))
                late.start()
                with shared_git.offer(config, store, {*goes.values()}, source, sink) as offered:
                    line.stdin.close()
                    offered.wait()
            else:
                line.stdin.close()
            if "no" not in said:
                said = shared.hear(source)
        except (No, OSError) as exc:
            raise Away(shared.broke(line, exc)) from None
        if other := clones.get(str(said.get("goes"))):
            raise shared.Meant(f"{other} holds the same repository, and that one goes")
        if no := shared.refused(place.name, said):
            raise no
        odd = _shown(found.keys() - goes.keys())
        return _plain(said) | {"damaged": _shown(damaged), "odd": odd, "doubt": doubt}
    finally:
        late.cancel()
        finish_group(line)
        line.stdin.close()
        line.stdout.close()


def _plain(said: Row) -> Row:
    lost: object = said.get("damaged")
    names = cast(list[object], lost) if isinstance(lost, list) else []
    counts = {key: said.get(key) for key in ("done", "names")}
    return {
        **{key: n if type(n) is int else 0 for key, n in counts.items()},
        **{"at": shared.plain(said.get("at")), "there": _shown(names)},
    }


def _shown(names: Iterable[object]) -> list[str]:
    return sorted(screen.name(str(one).removeprefix("refs/heads/")) for one in names)


def _may(config: paths.HarnessPaths) -> str:
    rows = machines.load(config)
    return digest({name: row.get(machines.NOT_HERE) for name, row in rows.items()})


def _due(row: Row, mark: str, may: str, now: float) -> bool:
    if row.get("may") != may:
        return not _rests(row, now)
    if row.get("why") and not row.get("tries"):
        return not 0 <= now - row["at"] < REFUSED_S
    return not _rests(row, now) and (bool(row.get("tries")) or row.get("sign") != mark)


def _rests(row: Row, now: float) -> bool:
    tries: int = row.get("tries", 0)
    return tries > 0 and 0 <= now - row["at"] < AGAIN_S[min(tries, len(AGAIN_S)) - 1]


def _first(main: Path) -> str:
    with suppress(HarnessError, OSError):
        return own_changes.identity(main)
    return ""


def go(config: paths.HarnessPaths, place: Place, repos: dict[Path, Path], *, all_: bool) -> Row:
    now, kept = time.time(), shared.kept(config, "sent.json")
    marks, may = {store: sign(store) for store in repos}, _may(config)
    due = [store for store, mark in marks.items() if all_ or _due(kept.get(str(store), {}), mark, may, now)]
    if not due or not all_ and _rests(kept.get(LINE, {}), now):
        return {}

    def one(store: Path) -> Row:
        main = repos[store]
        row: Row = {"at": time.time(), "sign": marks[store], "name": main.name}
        row |= {"folder": str(main), "may": may}
        before = kept.get(str(store), {})
        tries = before.get("tries", 0) + 1
        since = {"since": before.get("since", row["at"])}
        try:
            return row | {"said": visit(config, place, store, repos)}
        except Away as away:
            return row | since | {"away": str(away), "tries": tries}
        except Later as later:
            return row | since | {"why": str(later), "tries": tries}
        except shared.Meant as no:
            asks = isinstance(no, shared.Chosen)
            return row | {"why": str(no), "meant": "ask" if asks else "yes"}
        except No as no:
            return row | since | {"why": str(no)}
        except HarnessError as exc:
            why = f"Git can't read it here ({exc.code})"
        except OSError as exc:
            why = f"it can't be read here ({type(exc).__name__})"
        return row | since | {"why": why, "tries": tries}

    groups: dict[str, list[Path]] = {}
    for store in sorted(due, key=lambda store: (len(store.parts), str(store))):
        groups.setdefault(_first(repos[store]), []).append(store)

    def each(some: list[Path]) -> Row:
        return {str(store): one(store) for store in some}

    found: Row = {}
    with ThreadPoolExecutor(AT_ONCE) as pool:
        for rows in pool.map(each, groups.values()):
            found |= rows
    away = next((row["away"] for row in found.values() if "away" in row), "")
    arrived = any("away" not in row for row in found.values())
    line = kept.get(LINE, {})
    tries = 0 if arrived else line.get("tries", 0) + 1
    here = {str(store) for store in repos}
    kept = {at: row for at, row in kept.items() if at in here} | found
    kept[LINE] = {"at": time.time(), "tries": tries, "why": "" if arrived else away}
    kept[LINE] |= {} if arrived else {"since": line.get("since", now)}
    shared.keep(config, "sent.json", kept)
    return found


@contextmanager
def alone(config: paths.HarnessPaths, name: str, wait: float) -> Generator[None]:
    lock = mark(config.state, f"{name}.lock")
    files.ensure_private_dir(lock.parent, base=config.state)
    with files.exclusive_lock(lock, timeout_s=wait):
        yield


def now(config: paths.HarnessPaths, place: Place) -> Row:
    with alone(config, "send", ANSWER_S):
        return go(config, place, shared.repositories(config), all_=True)


def trouble(state: Path) -> str:
    with suppress(OSError):
        return shared.plain(mark(state, "trouble").read_text())
    return ""


def reader(stays: bool = False) -> None:
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    os.nice(19)
    config = paths.resolve()
    state = config.state
    with suppress(HarnessError), alone(config, "reader", LIFE_S if stays else 0):
        try:
            _reads(config, stays)
            mark(state, "trouble").unlink(missing_ok=True)
        except (HarnessError, OSError, ValueError, sqlite3.Error) as exc:
            why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
            mark(state, "trouble").write_text(why)
            off = mark(state, "off")
            off.touch(0o600)
            then = time.time() - OFF_S + TROUBLE_S
            os.utime(off, (then, then))
            return
        finally:
            mark(state, "alive").unlink(missing_ok=True)
        if not stays and young(mark(state, "asked"), ALIVE_S):
            wakes(state)


def _reads(config: paths.HarnessPaths, stays: bool) -> None:
    state = config.state
    began = time.monotonic()
    repos: dict[Path, Path] = {}
    read = -float(PROJECTS_S)
    while time.monotonic() - began < LIFE_S and not exchanged():
        signal.alarm(int(2 * SEND_S))
        place = shared.goal(config)
        if not place:
            mark(state, "off").touch(0o600)
            if not stays:
                return
            rests(PROJECTS_S)
            continue
        mark(state, "off").unlink(missing_ok=True)
        mark(state, "alive").touch(0o600)
        if time.monotonic() - read >= PROJECTS_S:
            repos, read = shared.repositories(config), time.monotonic()
        with alone(config, "send", ANSWER_S):
            go(config, place, repos, all_=False)
        from harness_core import shared_lines, shared_notes, shared_words

        if place == shared.place(config):
            shared_lines.due(config, place, repos)
            shared_notes.due(config, place)
            shared_words.due(config, place)
        works = young(mark(state, "asked"), STAYS_S)
        if not works and not stays:
            return
        rests(LOOKS_S if works else CALM_S)
