"""What one agent sees of everybody's migrations, from the map that `migration_map` has kept.

A turn reads this. So it imports little, asks Git nothing and waits for nobody."""

from __future__ import annotations

import hashlib
import heapq
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from harness_core import files, said_once
from harness_core.errors import HarnessError

if TYPE_CHECKING:
    import sqlite3
    import subprocess

type Row = dict[str, Any]
_KEPT: Final = """
CREATE TABLE IF NOT EXISTS kept(
  name TEXT PRIMARY KEY, at REAL NOT NULL, said TEXT NOT NULL
) STRICT"""
_DDL: Final = (
    """
CREATE TABLE IF NOT EXISTS facts(
  reader TEXT NOT NULL, oid TEXT NOT NULL, said TEXT NOT NULL, PRIMARY KEY(reader, oid)
) STRICT, WITHOUT ROWID;
"""
    + _KEPT
    + ", WITHOUT ROWID;"
)
READER: Final = f"4-{sys.version_info.major}.{sys.version_info.minor}"
"""What a file says depends on the rules in `migration_map.facts` and on the Python that takes it apart. Raise it with
the rules."""
FOLDERS: Final = ("alembic/versions", "migrations/versions")
"""Where a repository that nobody has read yet can have migrations. The same as in `sensors`, which a turn need not load."""
FRESH_S: Final = 180
LIMIT_S: Final = 0.5
MORE: Final = "see `harness migration status`"
_ORDER: Final = "held ring clash alike numbers function far out parent older again table unseen".split()
"""First what goes wrong when branches are joined, then old copies, then what is only good to know."""
MOVED: Final = "_moved"
"""As `radar.MOVED`, which a turn loads only where it is needed."""


class Late(BaseException):
    """The time is up. No `except` for ordinary errors may catch this and go on."""


def store(state: Path, git: Path) -> Path:
    """Where the map of a repository is kept. All its checkouts share the Git folder, so they share the map."""
    name = hashlib.sha256(os.fsencode(git)).hexdigest()[:24]
    return state / "migrations" / f"{name}.sqlite3"


type Reads = list[tuple[str, str]]
later: Reads | None = None


@contextmanager
def reads_later() -> Generator[Reads]:
    global later
    later = []
    try:
        yield later
    finally:
        later = None


def note_read(what: Reads) -> None:
    for at, statements in what:
        with files.connection(Path(at), 5, write=True) as db:
            db.executescript(statements)


@contextmanager
def whole(
    db: sqlite3.Connection, at: Path, begins: str, reads: bool = False
) -> Generator[None]:
    ran, waits = list[str](), later if reads else None
    if waits is not None:
        db.set_trace_callback(ran.append)
    db.executescript(f"BEGIN IMMEDIATE;{begins}")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK")
        raise
    if waits is None:
        db.execute("COMMIT")
        return
    db.execute("ROLLBACK")
    db.set_trace_callback(None)
    waits.append((str(at), "\n;\n".join([*ran[:-1], "COMMIT"])))


@contextmanager
def writing(
    state: Path, at: Path, wait: float = 5, also: str = "", reads: bool = False
) -> Generator[sqlite3.Connection]:
    """`also` are the tables of another list that is kept in the same way. Whoever reads finds all of them or none. Mostly all
    tables are there. One that an update adds is made under the lock that every writer takes here, by whoever gets it first, and
    nobody waits twice."""
    files.ensure_private_dir(at.parent, base=state)
    with files.connection(at, wait, write=True) as db:
        files.share_sqlite(db)
        # Both lists can be read again, so nobody waits for the disk: https://www.sqlite.org/pragma.html#pragma_synchronous
        db.execute("PRAGMA synchronous=NORMAL")
        at.chmod(0o600)
        names = json.dumps(re.findall(r"IF NOT EXISTS (\w+)", tables := _DDL + also))
        lacks = "SELECT value FROM json_each(?) WHERE value NOT IN (SELECT name FROM sqlite_schema)"
        missing = db.execute(lacks, (names,)).fetchall()
        with whole(db, at, tables if missing else "", reads):
            yield db


@contextmanager
def opened(at: Path, wait: float = 1) -> Generator[sqlite3.Connection | None]:
    """What is kept, or nothing: also where whoever made the file was ended before anything was in it."""
    if not at.is_file():
        yield None
        return
    with files.connection(at, wait) as db:
        yield db if files.has_schema(db) else None


def kept(db: sqlite3.Connection, *names: str) -> Row:
    ask = "SELECT name, said FROM kept WHERE name IN (SELECT value FROM json_each(?))"
    return {
        name: json.loads(said) for name, said in db.execute(ask, (json.dumps(names),))
    }


def replace_map(db: sqlite3.Connection, names: Collection[str] = ()) -> None:
    """Remove only the parts that are no longer in the map, inside its writer's transaction.

    A WITHOUT ROWID lookup of 'reserved' can read the entire adjacent 'look' value just to compare keys.
    Give migration maps a separate name index when refreshed. Keep the receipts and issuer data in place.
    """
    db.execute(
        """DELETE FROM kept WHERE (name GLOB 'at:*' OR name IN ('look','ledger','reserved','history','logs','trees','read'))
           AND name NOT IN (SELECT value FROM json_each(?))""",
        (json.dumps([*names]),),
    )
    if db.execute(
        "SELECT wr FROM pragma_table_list WHERE schema='main' AND name='kept'"
    ).fetchone()[0]:
        db.execute("ALTER TABLE kept RENAME TO previous_kept")
        db.execute(_KEPT)
        db.execute(
            "INSERT INTO kept(name, at, said) SELECT name, at, said FROM previous_kept"
        )
        db.execute("DROP TABLE previous_kept")


def headers(
    state: Path, folder: Path, oids: Collection[str]
) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Number and parents of the migrations with these blobs, as far as the map has read them.

    It keeps only what its last look needed. So one that is missing here can be a migration all the same, and whoever asks
    reads it. The same goes for one of which the map could not read everything.
    """
    import sqlite3

    found: dict[str, tuple[str, tuple[str, ...]]] = {}
    asked = "SELECT oid, said FROM facts WHERE reader = ? AND oid IN (SELECT value FROM json_each(?))"
    with suppress(OSError, ValueError, sqlite3.Error, HarnessError):
        for _, git in checkouts(folder)[:1]:
            with opened(store(state, git), wait=0.2) as db:
                rows = db.execute(asked, (READER, json.dumps([*oids]))) if db else ()
                for oid, said in rows:
                    number, parents, *_, problem, _ = json.loads(said)
                    if number and not problem:
                        found[oid] = number, tuple(parents)
    return found


def listed(names: Sequence[str], most: int = 3) -> str:
    """Names in one breath: the first few, and how many more there are."""
    more = f" and {len(names) - most} more" if len(names) > most else ""
    return ", ".join(names[:most]) + more


def order(revision: str) -> tuple[int, str]:
    digits = re.match("[0-9]*", revision)
    return (len(digits[0]) if digits else 0, revision)


def is_placeholder(rules: Row, number: str) -> bool:
    low, high = rules["placeholder_digits"]
    fits = number.isdecimal() and number.startswith(rules["placeholder"])
    return bool(rules["placeholder"]) and fits and low <= len(number) <= high


def placeholder(rules: Row, numbers: Collection[str]) -> str:
    """Continue above the last placeholder here, then use a gap if the last range is full."""
    prefix = rules["placeholder"]
    if not prefix:
        return ""
    low, high = rules["placeholder_digits"]
    used = {int(n) for n in numbers}
    last = max((int(n) for n in numbers if is_placeholder(rules, n)), default=-1)
    for after in (last, -1):
        for width in range(max(len(prefix), low), high + 1):
            start, end = int(prefix.ljust(width, "0")), int(prefix.ljust(width, "9"))
            candidate = max(start, after + 1)
            while candidate <= end and candidate in used:
                candidate += 1
            if candidate <= end:
                return str(candidate).zfill(width)
    return ""


def suggestion(m: Row, numbers: Collection[str], proposed: str = "") -> str:
    """The next step for a writer. Only a request for a real number uses the allocator in a placeholder project."""
    if m["rules"]["placeholder"] and not m["unsure"]:
        if number := placeholder(m["rules"], numbers):
            return f"use placeholder {number} (free here)"
        return "no placeholder free here"
    return proposed or free(m, numbers)


def _next(m: Row) -> str:
    """A machine that keeps the list is not the person who gives numbers. A thread ID is no name either."""
    if not m["rules"]["placeholder"] or m["unsure"]:
        return f"next free {m['next']}"
    if not m["next"].startswith("use placeholder "):
        return m["next"]
    names = {s["given_by"] for s in m["reserved"] if s["given_by"] and not s["now"]}
    by = next(iter(names)) if len(names) == 1 else ""
    if not by or re.fullmatch(r"\S+:\S+", by):
        by = "whoever joins it"
    elif by == "lead":
        by = "the lead"
    return f"{m['next']}, {by} gives the real one"


def reach(high: int) -> int:
    """Far above a number is what is more than twice as high and a thousand on top. There begins another group of numbers,
    or somebody has made a slip. Where all are dates, the line itself is as high, and none of them is far above it."""
    return 2 * high + 999


def highest(rules: Row, top: int, numbers: Iterable[str]) -> int:
    """The highest number that counts, from the line on: none that is far above the next lower one, and no placeholder."""
    ever = sorted({0, *(int(n) for n in numbers if not is_placeholder(rules, n))})
    if not rules["set"] or not top:
        return ever[-1]
    for number in ever:
        if number > reach(top):
            break
        top = max(top, number)
    return top


def free(m: Row, numbers: Collection[str]) -> str:
    """The first number above all that were ever seen, or words that say why nobody can tell.

    A placeholder does not count, and is never given out either. What is far above the line does not count either. That far
    above begins another group: placeholders that no setting names."""
    if m["unsure"]:
        return f"not clear, {m['unsure'][0]}"
    if there := m.get("giver"):
        return f"only from {there['machine']}, with `harness migration next`"
    rules = m["rules"]
    ever = {0, *(int(n) for n in numbers if not is_placeholder(rules, n))}
    high = highest(rules, m["top"], numbers)
    for a, b in pairwise(() if rules["set"] else sorted(ever)):
        if 0 < m["top"] <= a and b > reach(a):
            return f"not clear, {a + 1} or {high + 1}, set `[migrations]`"
    found = str(high + 1).zfill(rules["width"])
    while is_placeholder(rules, found) or int(found) in ever:
        found = str(int(found) + 1).zfill(rules["width"])
    return found


def numbers(ledger: Path, wait: float = 0.1) -> dict[str, list[str]]:
    """Every number that was ever seen, by folder. `locks` writes them, and they are never fewer.

    A turn waits no longer than this. Whoever asks for a number has time."""
    found: dict[str, list[str]] = {}
    with closing(files.open_sqlite(ledger, timeout=wait)) as db:
        if not files.has_schema(db):
            return found
        for folder, number in db.execute("SELECT folder, number FROM numbers"):
            found.setdefault(folder, []).append(number)
    return found


def place_of(m: Row, folder: str) -> str:
    """The branch or worktree that a folder lies in."""
    at = {name: p["checkout"] for name, p in m["places"].items() if p["checkout"]}
    inside = [name for name in at if Path(folder).is_relative_to(at[name])]
    return max(inside, key=lambda name: len(at[name]), default="")


def part(m: Row, place: str) -> Row:
    """What of the map one branch or worktree is told. The rest a turn need not read."""
    here = [r for r in m["migrations"] if place in r["places"]]
    mine = {r["number"] for r in here}
    near = mine | {parent for r in here for parent in r["parents"]}
    same = "folder at lines next writing rules top unsure".split()
    return {k: m[k] for k in same} | dict(
        giver=m["giver"],
        old_copy=m["old_copy"],
        reserved=[],
        migrations=[
            r for r in m["migrations"] if r["number"] in near or mine & {*r["parents"]}
        ],
        warnings=[w for w in m["warnings"] if place in w["places"] or "slot" in w],
        dropped=[
            d
            for d in m["dropped"]
            if place in (d["place"], *(now.partition(" on ")[2] for now in d["now"]))
        ],
        places={place: m["places"][place]} if place else {},
    )


def for_turn(m: Row, place: str) -> Row:
    """Only the branch in question needs its name here. A popular migration can stand on hundreds of other branches.
    Keep their display name and the answer to the one question about them: which of ours they follow."""
    own = part(m, place)
    rows: list[Row] = own["migrations"]
    compact = rows.copy()
    here = {n for n, r in enumerate(rows) if place in r["places"]}
    parents: dict[str, list[int]] = defaultdict(list)
    for n in here:
        parents[rows[n]["number"]].append(n)
    counts = Counter(r["number"] for r in rows if r["places"])
    for n, r in enumerate(rows):
        if n in here:
            compact[n] = {**r, "places": [place], "index": n, "display": at(r)}
        elif r["places"]:
            after = [
                i
                for p in r["parents"]
                for i in parents[p]
                if counts[p] == 1 or not set(r["places"]).isdisjoint(rows[i]["places"])
            ]
            compact[n] = {
                **r,
                "places": [r["places"][0]],
                "display": at(r),
                "after": after,
            }
    own["migrations"] = compact
    own["warnings"] = [
        {**w, "places": [place]} if place in w["places"] else w for w in own["warnings"]
    ]
    return own


def holder(slot: Row) -> str:
    by = f", given by {slot['given_by']}" if slot["given_by"] else ""
    return slot["owner_thread"] + by


def far(slot: Row) -> str:
    """On which other machine it was asked for. Only such a wish has an ID. A folder can be called `work on it` too."""
    _, on, machine = slot.get("checkout", "").rpartition(" on ")
    return on + machine if on and slot.get("asked") else ""


def whose(r: Row) -> str:
    """Where a migration is, and of which thread."""
    of = listed(r.get("threads", []), 1)
    name = f"{r['number']} {r['name']}".rstrip()
    return f"{name} is on {at(r)}" + (f", of {of}" if of else "")


def foreign(whom: str, r: Row, before: bool = False) -> bool:
    """Whether a migration is clearly of another thread. If nothing says so or not, it is as it was `before`."""
    if (threads := r.get("threads")) and re.fullmatch(r"\S+:\S+", whom):
        return whom not in threads
    return before


def ends(rows: Iterable[Row]) -> list[str]:
    """The numbers that none of these follows."""
    rows = [*rows]
    above = {parent for r in rows for parent in r["parents"]}
    return sorted({r["number"] for r in rows} - above, key=order)


def ring(rows: Iterable[Row]) -> list[str]:
    """Numbers that follow each other round and round, so that none of them can run. Whoever follows nobody here is in no ring,
    and neither is whoever nobody follows."""
    up: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        up[row["number"]] |= {*row["parents"]}
    down: dict[str, set[str]] = defaultdict(set)
    for n, parents in up.items():
        parents.intersection_update([p for p in parents if p in up])
        for p in parents:
            down[p].add(n)
    loose = [n for n in up if not up[n] or not down[n]]
    while loose:
        n = loose.pop()
        if n not in up:
            continue
        for p in up.pop(n):
            down[p].discard(n)
            if not down[p]:
                loose.append(p)
        for child in down[n]:
            up[child].discard(n)
            if not up[child]:
                loose.append(child)
    return sorted(up, key=order)


def own_ends(m: Row, place: str) -> list[str]:
    """What a new migration on this branch has to follow. More than one means that nobody can tell. An older map lacks the full
    count, and the open migrations alone can't prove a split."""
    if place in m["places"]:
        return list(m["places"][place].get("heads", ()))
    return ends(r for r in m["migrations"] if not r["places"])


def riddle(m: Row, place: str) -> str:
    """A file on this branch that does not say everything, so that nobody can tell what follows what."""
    rows = [r for r in m["migrations"] if place in r["places"] and r["problem"]]
    return f"{rows[0]['file']}, {rows[0]['problem']}" if rows else ""


def _chain(rows: Iterable[Row]) -> str:
    """Who follows whom, as `1158 > 1160, 1159`. Only a real parent stands before a `>`."""
    up: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        up[row["number"]] |= {*row["parents"]}
    down: dict[str, set[str]] = defaultdict(set)
    ready: list[tuple[int, str]] = []
    for n, parents in up.items():
        up[n] = {p for p in parents if p in up}
        if not up[n]:
            heapq.heappush(ready, order(n))
        for p in up[n]:
            down[p].add(n)
    said, last = "", ""
    while up:
        while ready and ready[0][1] not in up:
            heapq.heappop(ready)
        children = down[last] & up.keys()
        follow = [n for n in children if not up[n]] if ready else children
        number = (
            min(follow, key=order)
            if follow
            else ready[0][1]
            if ready
            else min(up, key=order)
        )
        said += (" > " if number in children else ", ") + number if said else number
        del up[number]
        for child in down[number]:
            if child in up:
                up[child].discard(number)
                if not up[child]:
                    heapq.heappush(ready, order(child))
        last = number
    return said


def _follows(near: list[Row], rows: list[Row]) -> Callable[[Row], bool]:
    indices = {r["index"] for r in near if "index" in r}
    counts = Counter(r["number"] for r in rows if r["places"])
    shared: dict[str, set[str]] = defaultdict(set)
    for r in near:
        if counts[r["number"]] > 1:
            shared[r["number"]].update(r["places"])
    unique = {r["number"] for r in near} - shared.keys()

    def follows(row: Row) -> bool:
        """Two can have one number. Then only a branch that has mine as well follows mine."""
        if "after" in row:
            return not indices.isdisjoint(row["after"])
        return any(
            p in unique or (p in shared and not shared[p].isdisjoint(row["places"]))
            for p in row["parents"]
        )

    return follows


def _mine(m: Row, me: Collection[str] | None) -> list[Row]:
    """The map assigns new files in a worktree too. A copy of somebody else's file is still theirs."""
    place = next(iter(m["places"]), "")
    branch = place and "/" + (m["places"][place]["branch"] or "?")
    shared = place and any(f"/{line['ref']}".endswith(branch) for line in m["lines"])
    mine: list[Row] = []
    for row in m["migrations"]:
        if place not in row["places"]:
            continue
        if row["owner"] == place:
            writers = row["threads"]
        elif place in row.get("edited", ()):
            here = m["places"][place]
            writers = here["files"].get(row["file"]) or here["threads"]
        else:
            continue
        if not (shared and me is not None and writers and not {*me} & {*writers}):
            mine.append(row)
    return mine


def _involved(w: Row, mine: set[str]) -> bool:
    """Any side can be ours. Older maps name all sides only in their display text."""
    if w["number"] in mine:
        return True
    if "numbers" in w or "ring" in w:
        return not mine.isdisjoint(w.get("numbers", w.get("ring", ())))
    if w["kind"] in ("again", "alike", "numbers", "function", "table"):
        return any(
            side.partition(" ")[0] in mine for side in w.get("who", w.get("sides", ()))
        )
    return False


def _hints(m: Row, me: Collection[str] | None = None) -> Row:
    """Filter before sorting or taking two, even on the first turn with an older map. Status keeps the whole part. The giver and
    the holder still hear of their reservation, even where the file belongs to somebody else."""
    place = next(iter(m["places"]), "")
    mine = {r["number"] for r in _mine(m, me)}
    inherited = m.get("inherited", 0)
    warnings: list[Row] = []
    for w in m["warnings"]:
        if w.get("status_only"):
            continue
        if place in w["places"] and _involved(w, mine):
            warnings.append(w)
            continue
        if "slot" in w:
            warnings.append(w | {"places": [], "red": False})
        inherited += place in w["places"]
    return m | {"warnings": warnings, "inherited": inherited}


def _mark(value: object) -> str:
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()[:16]


def _action(w: Row, place: str) -> str:
    """The short instruction for a turn. Status gives all sides and names."""
    number = w["number"]
    if w["kind"] == "older" and "version" in w:
        return f"{number} is newer on {w['by']}: take that one"
    if w["kind"] == "function" and "numbers" in w:
        return f"{listed(w['numbers'])} write {listed(w['names'])}, and none follows the other: set their order"
    if w["kind"] == "clash" and "where" in w:
        where = list(dict.fromkeys(w["where"]))
        if where == [place] and len(w["where"]) == 2:
            return f"{number} is there twice: compare them"
        if w["names"] > 1:
            return f"{number} is {w['names']} different migrations, on {listed(where)}: one takes another number"
        others = [name for name in where if name != place]
        if others:
            return f"{number} is not the same on {listed(others)}: compare them"
        return f"{number} is there {len(w['where'])} times: compare them"
    return say(w, place)


def four(m: Row, me: Collection[str]) -> Row:
    """Before mine, mine, after mine, next free, and what does not fit together with others. From one part of the map."""
    place = next(iter(m["places"]), "")
    rows = [r for r in m["migrations"] if r["places"]]
    here = [r for r in rows if place in r["places"]]
    me = {*me} - {""}
    mine = _mine(m, me)
    mine_ids = {id(r) for r in mine}
    others = [] if "inherited" in m else [r for r in here if id(r) not in mine_ids]
    near = mine or others
    above = {p for r in near for p in r["parents"]} - {r["number"] for r in near}
    where = {r["number"]: at(r) for r in m["migrations"] + here}

    follows = _follows(near, rows)

    warnings = [
        w
        for w in _sorted(m)
        if place in w["places"] or not {*w["slot"].values()}.isdisjoint(me)
    ]
    red = [w for w in warnings if w["red"]]
    plain = [say(w, place) for w in warnings if not w["red"]]
    hint = "inherited" in m
    alerts = [_action(w, place) if hint else say(w, place) for w in red]
    marks = [
        _mark(
            [
                w["kind"],
                w["number"],
                w.get("version", text),
                w.get("numbers"),
                w.get("names"),
            ]
        )
        for w, text in zip(red, alerts, strict=True)
    ]
    left = [s for s in m["reserved"] if not s["now"]]
    last = max((n for n, s in enumerate(left) if s["given_by"] in me), default=None)
    plain += [
        f"{s['revision']} went to {s['owner_thread']} by `next` meanwhile{far(s)}"
        for s in left[len(left) if last is None else last :]
        if not s["given_by"] and s["owner_thread"] not in me
    ]
    inherited = m.get("inherited", 0)
    if place and len(tips := own_ends(m, place)) > 1:
        if hint and not any(r["number"] in tips for r in mine):
            inherited += 1
        else:
            both = f"your branch has {len(tips)} ends, {listed(tips)}: one has to follow the other"
            if hint:
                both = f"Join the {len(tips)} ends, {listed(tips)}"
            problem = riddle(m | {"migrations": mine} if hint else m, place)
            alerts.insert(0, problem or both)
            marks.insert(0, _mark([tips, problem]))
    return dict(
        before=[f"{n} ({where.get(n, 'nowhere')})" for n in sorted(above, key=order)],
        mine=_chain(mine),
        reserved=[
            s["revision"] + f" (given by {s['given_by']})" * bool(s["given_by"])
            for s in left
            if s["owner_thread"] in me
        ],
        others=_chain(others),
        after=[
            f"{r['number']} ({at(r)})"
            for r in rows
            if place not in r["places"] and follows(r)
        ],
        next=m["next"],
        inherited=inherited,
        red=alerts,
        marks=marks,
        plain=plain + [*map(say_dropped, m["dropped"])],
    )


def at(row: Row) -> str:
    """Where a migration is, in a word: with its owner if that one has it, otherwise the places."""
    return (
        row.get("display")
        or row.get("owner")
        or listed(row["places"], 1)
        or row["where"]
    )


def _sorted(m: Row) -> list[Row]:
    return sorted(
        m["warnings"], key=lambda w: (_ORDER.index(w["kind"]), order(w["number"]))
    )


def say(w: Row, place: str = "") -> str:
    """One sentence about what does not fit. With a place it speaks to whoever works there."""
    number, name = w["number"], f"{w['number']} {w['name']}".strip()
    here = place in w["places"]
    on = "your branch" if here else listed([p for p in w["places"] if p != place])
    match w["kind"]:
        case "held":
            where = f"{name} is on your branch" if here else w["at"]
            return f"{where}, but {number} belongs to {holder(w['slot'])}"
        case "far":
            return f"{name} is far above the line and does not count there. Give it a number from `harness migration next`"
        case "unseen":
            return f"{w['at']}, nobody saw whose it is, and {number} was for {holder(w['slot'])}"
        case "clash":
            sides = listed(w["sides"], 4)
            if w["names"] > 1:
                return f"{number} is {w['names']} different migrations: {sides}. One of them takes another number"
            return f"{number} is not the same everywhere: {sides}. Compare them"
        case "ring":
            return f"{' and '.join(w['ring'])} on {on} follow each other, so none of them can run"
        case "again":
            many = "both" if len(w["sides"]) == 2 else "all of them"
            return (
                f"{' and '.join(w['sides'])} do the same. If that is meant, keep {many}"
            )
        case "alike":
            sides = " and ".join(w["sides"])
            return f"{w['name']} is the name of {sides}, which do different things. Compare them, and keep both until then"
        case "numbers":
            sides = ", ".join(w["sides"])
            return f"{w['name'] or 'one migration'} is there under several numbers: {sides}"
        case "out":
            return f"{name} on {on} is on the line as {w['to']} ({w['where']}), take it out"
        case "parent":
            what = f"is {w['to']} by now" if w["to"] else "is on no line and no branch"
            return f"{name} on {on} follows {w['parent']}, which {what}"
        case "older":
            newer = "yours" if w["by"] == place else f"the one on {w['by']}"
            return f"{name} on {on} is an earlier state of {newer}"
        case kind:
            does = "written" if kind == "function" else "changed"
            what = f"{kind}{'s' * (len(w['names']) > 1)} {listed(w['names'])}"
            verb = "are" if len(w["names"]) > 1 else "is"
            others = [
                who for who in w["who"] if not (here and who.endswith(f"({place})"))
            ]
            also = "also " if here else ""
            return f"{what} {verb} {also}{does} by {listed(others, 6)}, and nobody follows the other"


def say_dropped(d: Row) -> str:
    gone = (
        f"was on {d['place']}, which is deleted"
        if d["deleted"]
        else f"is no longer on {d['place']}"
    )
    now = f"it is {' and '.join(d['now'])}" if d["now"] else "and is on no branch"
    return f"{d['number']} {d['name']}".strip() + f" {gone}, {now}"


def in_line(mine: Row, m: Row) -> str:
    """The four things in one line."""
    parts = [("none of yours, last", _ends(m)), ("being written", listed(m["writing"]))]
    if mine["mine"] or mine["others"] or mine["reserved"]:
        parts = [
            ("before yours", ", ".join(mine["before"])),
            ("yours", mine["mine"]),
            ("reserved for you", listed(mine["reserved"])),
            ("on your branch from others", mine["others"]),
            ("after yours", listed(mine["after"])),
        ]
    return " · ".join([*(f"{a} {b}" for a, b in parts if b), _next(m)])


def _ends(m: Row) -> str:
    return ", ".join(
        f"{line['label']} {listed(line['heads']) or 'nothing'}" for line in m["lines"]
    )


def on_line(m: Row) -> list[str]:
    """Clashes in the published files themselves, independent of which branches are open."""
    return [
        f"{line['ref']} · {issue}"
        for line in m["lines"]
        for issue in line.get("issues", ())
    ]


def render(m: Row, place: str, me: Collection[str], whole: bool = False) -> str:
    """The map as text. For an agent what concerns it, and with `whole` everything."""
    own = part(m, place) | {"reserved": m["reserved"]}
    mine = four(own, me)
    rows = [r for r in m["migrations"] if r["places"]]
    published = on_line(m)
    red = published + [say(w) for w in _sorted(m) if w["red"]]
    refs = ", ".join(line["ref"] for line in m["lines"])
    out = [
        f"{m['repo']} · {m['folder']} · {_ends(m)} ({refs}) · {_next(m)}"
        + copied(m.get("giver"), time.time())
    ]
    out.append(f"You ({place or 'on no branch here'}): {in_line(mine, own)}")
    if not whole:
        out += [f"  RED {text}" for text in published + mine["red"]]
        out += [f"  {text}" for text in mine["plain"]]
        counts = f"{len(red)} red, {len(rows)} open, {len(m['unread'])} not read"
        return "\n".join(
            [*out, f"In the whole repository: {counts}. `--all` shows them."]
        )
    plain = [say(w) for w in _sorted(m) if not w["red"]]
    for title, said in {
        "RED": red,
        "Also": plain + [say_dropped(d) for d in m["dropped"]],
        "Open": [_open(r) for r in sorted(rows, key=lambda r: order(r["number"]))],
        "Reserved": [
            f"{s['revision']} {s['slug']}".rstrip()
            + f" · {'is ' + s['now'] if s['now'] else 'not on a branch yet'} · {holder(s)}"
            for s in m["reserved"]
        ],
        "Not read": m["unread"],
    }.items():
        if said:
            out += [f"{title} ({len(said)})", *(f"  {text}" for text in said)]
    out.append(
        "Not looked for: branches that are only on the server, uncommitted changes to published files, and folders of"
        " migrations that are neither on the line nor at the top of a worktree."
    )
    return "\n".join(out)


def _open(r: Row) -> str:
    from harness_core import words

    changed = words.told_at(r["written"])
    unknown = "nobody can read what" if r["problem"] else "nothing"
    parts = [
        f"{r['number']}{' (placeholder)' * r['placeholder']} {r['name']}".rstrip(),
        f"follows {listed(r['parents']) or unknown}",
        f"of {r['owner'] or 'nobody knows whom'}",
        f"on {listed(r['places'])}" if r["places"] != [r["owner"]] else "",
        listed(r["threads"], 2),
        f"changed {changed}",
        f"not committed on {listed(r['loose'])}" if r["loose"] else "",
        f"tables {listed(r['tables'], 5)}" if r["tables"] else "",
        f"functions {listed(r['functions'], 5)}" if r["functions"] else "",
    ]
    return " · ".join(filter(None, parts))


def _is_for_arrivals(git: Path) -> bool:
    """Whether this is the Git folder of the empty repository into whose folders the threads of a project come from other
    machines."""
    main = git.parent
    if git.name != ".git" or not main.name.endswith(MOVED):
        return False
    from harness_core import radar

    return radar.canonical_workspace(main) != main


def checkouts(folder: Path) -> list[tuple[Path, Path]]:
    """The checkouts that a folder lies in or holds, each with its Git folder. Read from files, without Git. The folder of
    a thread that has arrived is one itself, of an empty repository, and what the thread works in lies in it."""

    def found(at: Path) -> list[tuple[Path, Path]]:
        dot = at / ".git"
        try:
            if not dot.is_dir():
                said = dot.read_text()
                if not said.startswith("gitdir:"):
                    return []
                slot = at / said.removeprefix("gitdir:").strip()
                shared = slot / "commondir"
                dot = slot / shared.read_text().strip() if shared.exists() else slot
            return [(at, dot.resolve(strict=True))]
        except OSError, ValueError:
            return []

    def held(at: Path) -> list[tuple[Path, Path]]:
        names = sorted(name for name in os.listdir(at) if name[0] != ".")
        return [one for name in names for one in found(at / name)]

    if not folder.is_dir():
        return []
    for at in (folder, *folder.parents):
        if os.path.lexists(at / ".git"):
            own = found(at)
            if own and _is_for_arrivals(own[0][1]):
                with suppress(OSError):
                    return held(at) or own
            return own
    return held(folder)


def away(code: str, *args: str, idle: bool = False) -> subprocess.Popen[bytes]:
    """Run this with the harness of whoever asks, in a process of its own (`processes.apart`). Nobody has to wait for it."""
    from harness_core import processes

    load = f"import sys; sys.path.append(sys.argv[1]); {code}"
    python = [sys.executable, "-I", "-S", "-B", "-c", load]
    return processes.apart([*python, str(Path(__file__).parents[1]), *args], idle=idle)


def _begin(folder: Path, state: Path, git: Path) -> None:
    """One start per machine. A second repository joins the next reading, even if its turn has ended."""
    note = store(state, git).with_suffix(".pending")
    files.ensure_private_dir(note.parent, base=state)
    files.atomic_write(note, os.fsencode(folder), durable=False)
    mark = note.parent / "reader"
    try:
        with files.exclusive_lock(mark.with_suffix(".lock"), timeout_s=0):
            if mark.exists() and 0 <= time.time() - mark.stat().st_mtime < FRESH_S:
                return
            away("from harness_core.migration_map import reader; reader()")
            mark.touch(0o600)
    except HarnessError as exc:
        if exc.code != "state_lock_busy":
            raise


def _note(
    state: Path, file: Path, who: str, seen: Row, news: Row, now: float, gap: float
) -> tuple[bool, bool]:
    """Whether this turn can show the new warnings and whether it should start the reader.

    Two hooks can read the same old mark. Check it again under the write lock before claiming the warnings. A busy store leaves
    the warning for the next turn. A broken one needs a new map."""
    import sqlite3

    keep = "INSERT INTO kept(name, at, said) VALUES(?1, ?2, ?3) ON CONFLICT(name) DO UPDATE SET at = ?2, said = ?3"
    try:
        with writing(state, file, 0.1) as db:
            saved = news == seen or kept(db, who).get(who, {}) == seen
            if saved and news != seen:
                db.execute(keep, (who, now, json.dumps(news)))
            first = f"{keep} WHERE at NOT BETWEEN ?2 - ?4 AND ?2 + ?4"
            return saved, bool(
                gap and db.execute(first, ("asked", now, "{}", gap)).rowcount
            )
    except sqlite3.DatabaseError as exc:
        return False, not isinstance(exc, sqlite3.OperationalError)


def _changed_since(m: Row) -> bool:
    """Whether files came or went in one's own folder after the map was read."""
    at = next((p["checkout"] for p in m["places"].values()), "")
    folder = Path(at or "/nowhere", m["folder"])
    return folder.is_dir() and folder.stat().st_mtime > m["at"]


def _told(
    state: Path, at: Path, git: Path, who: str = ""
) -> tuple[list[Row] | None, Row]:
    """What is kept for one checkout, and what this agent has read of it. None where nobody has read a map. If the store is
    broken or busy, the next reading brings it."""
    import sqlite3

    mine = f"at:{at.resolve()}"
    try:
        with opened(store(state, git), 0.1) as db:
            found = (
                kept(db, mine, "at:", "ledger", "reserved", "read", who) if db else {}
            )
        parts: list[Row] | None = found.get(mine, found.get("at:"))
        seen = numbers(Path(found["ledger"])) if parts else {}
        for m in parts or ():
            m["at"] = max(m["at"], found.get("read", 0))
            m["next"] = suggestion(m, seen[m["folder"]])
            m["reserved"] = found["reserved"][m["folder"]]
        return parts, found.get(who, {})
    except sqlite3.Error, OSError, ValueError, LookupError:
        return [], {}


def last(state: Path, at: Path, git: Path) -> list[Row]:
    """The last hints for this checkout. Nothing if nobody has looked, or there is no folder of migrations."""
    return [_hints(m) for m in _told(state, at, git)[0] or ()]


def copied(there: Row | None, now: float) -> str:
    """How old the reservations of the machine are that gives the numbers, if that is not this one."""
    if not there or now - there["at"] < 60:
        return ""
    old = f"{int(now - there['at']) // 60} min ago" if there["at"] else "not read yet"
    return f" · reservations of {there['machine']}: {old}"


def turn(
    state: Path,
    folder: Path,
    me: Collection[str],
    now: float,
    thread: str = "",
    touched: bool = False,
) -> str:
    """What an agent reads of its migrations, and nothing where there are none. At the start of a turn that is only what has just
    become red for this thread. Whoever has one in hand (`touched`) gets all numbers, in a few lines."""
    who = "seen:" + (thread or min(me, default=""))
    return "\n".join(_lines(state, folder, me, now, who, touched) or ())


def _lines(
    state: Path,
    folder: Path,
    me: Collection[str],
    now: float,
    who: str = "",
    touched: bool = True,
) -> list[str] | None:
    """Give a new clash room even when the workspace has several repositories. Only an agent at work starts a reading. What was
    not shown is new the next time as well."""
    known = False
    notes: list[tuple[Path, Path, Row, Row, bool]] = []
    told: list[tuple[tuple[bool, bool], Row, list[str], Row, Row, Path]] = []
    for at, git in checkouts(folder):
        parts, seen = _told(state, at, git, who)
        known |= parts is not None
        if parts is None and (
            not who or not any((at / name).is_dir() for name in FOLDERS)
        ):
            continue
        news = dict(seen)
        for m in parts or ():
            old = seen.get(m["folder"])
            mark, said, red = _tell(m, me, old, now, touched)
            told.append(((not red, old == mark), mark, said, m, news, git))
        if who:
            notes.append(
                (at, git, seen, news, not parts or now - parts[0]["at"] > FRESH_S)
            )

    shown: list[tuple[list[str], Path | None]] = []
    room = 3
    hidden = 0
    for (ordinary, _), mark, said, m, news, git in sorted(told, key=lambda one: one[0]):
        if len(said) > room:
            hidden += 1
            continue
        shown.append((said, None if ordinary else git))
        room -= len(said)
        if who and touched and _changed_since(m):
            said.append(f"Migrations: something changed here since that was read, {MORE}")  # fmt: skip
        news[m["folder"]] = mark
    missed: set[Path] = set()
    for at, git, seen, news, due in notes:
        if not due and news == seen:
            continue
        saved, begin = _note(
            state, store(state, git), who, seen, news, now, FRESH_S * due
        )
        if not saved:
            missed.add(git)
        if begin:
            _begin(at, state, git)
    out = [
        line
        for lines, repo in shown
        for line in (lines[:touched] if repo in missed else lines)
    ]
    if hidden:
        out[-1] += f" · {hidden} more folders, {MORE}"
    return out if known else None


def _tell(
    m: Row, me: Collection[str], seen: Row | str | None, now: float, touched: bool
) -> tuple[Row, list[str], bool]:
    """What to remember, the lines and whether a clash needs room. Old readers remembered one string for the whole folder. An
    old copy would call everything new that was published since then, and `harness migration status` still shows it. A new
    neighbour or a changed count is no new clash, and only the ones that fit this time are remembered. What is new here is said,
    also if the same was red before and wasn't for a while."""
    prior: Row = seen if isinstance(seen, dict) else {}
    if m.get("old_copy"):
        return prior, [], False
    mine = four(_hints(m, me), me)
    shown: set[str] = set(prior.get("red", ()))
    alerts: dict[str, str] = dict(zip(mine["marks"], mine["red"], strict=True))
    fresh = [key for key in alerts if key not in shown]
    mark: Row = {"red": sorted((shown & alerts.keys()) | set(fresh[:2]))}
    where = "" if m["folder"] in FOLDERS else " in " + m["folder"]

    def some(said: Sequence[str]) -> str:
        more = f" · {len(said) - 2} more, {MORE}" if len(said) > 2 else ""
        return " · ".join(said[:2]) + more

    if not touched:
        red = f"Migrations{where} RED: {some([alerts[key] for key in fresh])}"
        return mark, [said_once.EVERY + red] * bool(fresh), bool(fresh)
    minutes = int(max(0, now - m["at"])) // 60
    out = [f"Migrations{where}: {in_line(mine, m)}"]
    out[0] += f" · read {minutes} min ago" if minutes else ""
    out[0] += copied(m.get("giver"), now) if mine["reserved"] else ""
    if alerts:
        first = [*fresh, *(key for key in alerts if key in shown)]
        new = said_once.EVERY if fresh else ""
        out.append(f"{new}Migrations RED: {some([alerts[key] for key in first])}")
    elif mine["plain"]:
        out.append(f"Migrations, also: {some(mine['plain'])}")
    if count := mine["inherited"]:
        out[-1] += f" · {count} more that {'isn' if count == 1 else 'aren'}'t yours, {MORE}"  # fmt: skip
    return mark, out, bool(fresh)


def brief(state: Path, folder: Path, me: Collection[str]) -> list[str] | None:
    """The same lines for whoever asks for them, from what is kept. None if nobody has read a map here."""
    said = _lines(state, folder, me, time.time())
    return said and [said_once.plain(line) for line in said]


_FILE: Final = re.compile(
    r"(?:^|[\s\"'=:(])((?:[^\s\"'=:()]*/)?(?:alembic|migrations?)/(?:[^\s\"'()]*/)?[^\s\"'()/]+\.(?:py|sql))\b"
)
"""A file of a migration, alone or in a command."""
_RUNS: Final = re.compile(
    r"\balembic\s(?:[^|;&\n]*\s)?(?:upgrade|downgrade|revision|merge|stamp)\b"
    r"|\bflask\s+db\s+(?:upgrade|downgrade|revision|migrate|merge|stamp)\b|\bmanage\.py\s+(?:make)?migrat"
)


def touched(call: Mapping[str, Any], folder: str) -> str:
    """The folder of the migration that a call has opened, written or run, and nothing for any other call. It is asked after
    every step, so it only reads what the call says. Whether there are migrations at all is known by whoever has the map."""
    whole: object = call.get("toolCall")
    said: object = call.get("tool_input") or (cast(Row, whole).get("args") if isinstance(whole, dict) else None)  # fmt: skip
    if not isinstance(said, dict):
        return ""
    asked = cast(Row, said)
    at: object = next((asked[key] for key in ("file_path", "Path", "command", "cmd", "patch") if asked.get(key)), "")  # fmt: skip
    text = " ".join(map(str, cast(list[object], at))) if isinstance(at, list) else str(at)  # fmt: skip
    if found := _FILE.search(text):
        return str(Path(folder, Path(found[1]).expanduser()).parent)
    return folder if _RUNS.search(text) else ""


def _note_of(state: Path, conversation: object) -> Path:
    name = hashlib.sha256(str(conversation).encode()).hexdigest()[:32]
    return state / "migrations" / f"{name}.touched"


def at_event(event: str, payload: Mapping[str, Any], state: Path) -> str:
    """For a hook. Whatever goes wrong or takes long here, the turn goes on without this text. Of several calls the last one
    counts: mostly all are in one folder. Gemini takes no text after a tool, so what it has touched is said at its next step. A
    helper has the address of its parent, and must not read its warnings for it."""
    folder = payload.get("cwd")
    if not isinstance(folder, str) or not folder:
        return ""
    conversation = payload.get("conversationId")
    first = event == "UserPromptSubmit" or payload.get("invocationNum") == 0
    has = ""
    if "tool_calls" in payload:
        calls: object = payload["tool_calls"]
        for call in cast(list[object], calls) if isinstance(calls, list) else ():
            if isinstance(call, dict):
                has = touched(cast(Row, call), folder) or has
    elif event == "PostToolUse":
        has = touched(payload, folder)
    if event == "PreInvocation":
        note = _note_of(state, conversation)
        with suppress(OSError):
            has = note.read_text()
            note.unlink()
    elif event == "PostToolUse" and conversation and has:
        files.ensure_private_dir(state / "migrations", base=state)
        files.atomic_write(_note_of(state, conversation), has.encode(), durable=False)
        return ""
    if not (first or has):
        return ""
    from harness_core.actor import actor_ids, current_actor, is_native_child

    root = payload.get("rootConversationId")
    if (
        payload.get("agent_id")
        or (root and root != conversation)
        or is_native_child(conversation=conversation, root=root)
    ):
        return ""

    def said() -> str:
        """A provider that starts anew can give the same thread another session ID."""
        session = conversation or payload.get("session_id")
        actor = current_actor(session_id=session)
        return turn(state, Path(has or folder), actor_ids(actor), time.time(), actor.thread_id, bool(has))  # fmt: skip

    return in_time(said, "Migrations")


def in_time(ask: Callable[[], str], what: str, limit_s: float = LIMIT_S) -> str:
    """The answer, or nothing where it goes wrong or takes too long for a hook. The time can be up in the very moment of the
    answer, and that counts all the same. Once `over` is set, a signal that arrives late does nothing, so the old handler always
    comes back."""
    import signal
    import sys

    from harness_core import unsaid

    over, found = False, ""

    def late(*_: object) -> None:
        if not over:
            raise Late

    before = signal.signal(signal.SIGALRM, late)
    try:
        with unsaid.noted(what):
            try:
                signal.setitimer(signal.ITIMER_REAL, limit_s)
                found = ask()
            finally:
                over = True
                signal.setitimer(signal.ITIMER_REAL, 0)
    except Late:
        if not found:
            print(f"{what} not shown (Late).", file=sys.stderr)
    finally:
        signal.signal(signal.SIGALRM, before)
    return found
