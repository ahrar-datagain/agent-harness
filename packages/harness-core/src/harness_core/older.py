"""Older faults from readings, where they lie now and what each machine knows about them.

Each machine keeps its own words. A change is dated per field so that a ticket on one machine and an
assignment on another both stand. Only the first machine to see a fault gives it out.
"""

import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    desk,
    migration_view,
    neighbours,
    neighbours_list,
    threads,
    who_hears,
    words,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.threads import Address

OPEN, LIES, MENDED, CLOSED, NOT = "open", "lies", "mended", "closed", "not"
WEEK: Final = 7 * 86400
ID: Final = re.compile("[0-9a-f]{8}")
COMMIT: Final = re.compile("[0-9a-f]{7,64}")


class Fault(NamedTuple):
    id: str
    home: str
    weight: str
    repo: str
    path: str
    place: str
    line: int
    base: str
    names: list[list[str]]
    gone: bool
    what: str
    day: str
    came: str
    unit: str
    reader: Address
    model: str
    read: Address | None
    at: float
    seen: list[list[Any]]
    state: str
    who: Address | None
    since: float
    due: float
    why: str
    told: float
    asked: float
    commit: str
    ticket: str
    over: float
    group: str = ""
    repeat: str = ""
    similar: str = ""
    source: str = ""


class Group(NamedTuple):
    id: str
    home: str
    repo: str
    name: str
    cause: str
    rest: bool
    lead: Address | None
    who: Address | None
    since: float
    due: float
    asked: float
    under: str
    ticket: str
    at: float
    over: float
    reopened: float = 0
    why: str = ""
    passed: tuple[Address, ...] = ()


class Mender(NamedTuple):
    who: Address
    lead: Address
    repo: str
    at: float


_DDL: Final = """
CREATE TABLE IF NOT EXISTS older(
    id TEXT PRIMARY KEY, fields TEXT NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS older_groups(
    id TEXT PRIMARY KEY, fields TEXT NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS older_days(
    id TEXT NOT NULL, at REAL NOT NULL, state TEXT NOT NULL, PRIMARY KEY(id, at)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS menders(
    who TEXT PRIMARY KEY, lead TEXT NOT NULL, repo TEXT NOT NULL, at REAL NOT NULL
) STRICT, WITHOUT ROWID;
"""


def store(state: Path) -> Path:
    return state / "older" / "older.sqlite3"


def writing(state: Path) -> Any:
    return migration_view.writing(state, store(state), wait=0.25, also=_DDL)


def register(state: Path, who: Address, lead: Address, repo: str, now: float) -> None:
    with writing(state) as db:
        db.execute(
            "INSERT OR REPLACE INTO menders VALUES(?,?,?,?)",
            ("\t".join(who), "\t".join(lead), repo, now),
        )
    desk.spread(state, now)


def everywhere(state: Path, now: float) -> Row:
    """Only local changes go into the exchange. A machine that has none need not create a store."""
    with migration_view.opened(store(state), 0.1) as db:
        if db is None:
            return {}
        rows = db.execute("SELECT id, fields FROM older").fetchall()
        groups_ = db.execute("SELECT id, fields FROM older_groups").fetchall()
        events = db.execute("SELECT id, at, state FROM older_days").fetchall()
        people = db.execute("SELECT who, lead, repo, at FROM menders").fetchall()
    return {
        "faults": {key: json.loads(data) for key, data in rows},
        "groups": {key: json.loads(data) for key, data in groups_},
        "menders": people,
        "events": events,
    }


type Changes = Mapping[str, Mapping[str, Any]]


def _put(
    db: sqlite3.Connection, changes: Changes, now: float, *, grouping: bool = False
) -> None:
    """One statement for the whole reading or assignment. A late writer cannot overwrite a newer field."""
    table = "older_groups" if grouping else "older"
    keys = set(Group._fields if grouping else Fault._fields)
    rows: list[list[Any]] = []
    for key, change in changes.items():
        if not ID.fullmatch(key) or change.keys() - keys:
            raise HarnessError("older_bad_change")
        rows.extend([key, k, [now, v]] for k, v in change.items() if k != "id")
    if rows:
        if not grouping:
            events = [
                [key, item.get("at", now), item["state"]]
                for key, item in changes.items()
                if "state" in item
            ]
            if events:
                db.execute(
                    "INSERT OR REPLACE INTO older_days SELECT value ->> 0, value ->> 1, value ->> 2 FROM json_each(?)",
                    (json.dumps(events),),
                )
        db.execute(
            f"""
            WITH changes AS (SELECT value ->> 0 id, value ->> 1 name, value -> 2 datum FROM json_each(?))
            INSERT INTO {table}
            SELECT c.id, json_group_object(c.name, json(c.datum))
              FROM changes c LEFT JOIN {table} o ON o.id=c.id
             WHERE coalesce(json_extract(o.fields, '$.' || c.name || '[0]'), 0) <= c.datum ->> 0
             GROUP BY c.id
            ON CONFLICT(id) DO UPDATE SET fields=json_patch(fields, excluded.fields)
        """,
            (json.dumps(rows),),
        )


def say_many(
    state: Path, changes: Changes, now: float, *, groups: Changes | None = None
) -> None:
    if changes or groups:
        with writing(state) as db:
            _put(db, changes, now)
            if groups:
                _put(db, groups, now, grouping=True)
        desk.spread(state, now)


def say(root: Path, id_: str, now: float, **changed: Any) -> None:
    say_many(root, {id_: changed}, now)


def say_group(state: Path, id_: str, now: float, **changed: Any) -> None:
    say_many(state, {}, now, groups={id_: changed})


@dataclass
class _View:
    """The same picture of open work for all faults in one look."""

    work: neighbours_list.World
    writers: Row
    menders: list[Mender] = field(default_factory=list[Mender])


def _view(world: desk.World) -> _View:
    if world.older_view is None:
        world.older_view = _View(neighbours_list.World({}), {})
    return cast(_View, world.older_view)


def _repos(state: Path) -> dict[str, Path]:
    with neighbours.opened(state) as db:
        ids: dict[str, str] = (
            migration_view.kept(db, "ids").get("ids", {}) if db else {}
        )
    return {repo: Path(git).parent for git, repo in ids.items()}


def folder(state: Path, repo: str) -> Path | None:
    """Only a checkout found locally can be used to read Git."""
    return _repos(state).get(repo)


def _combine(all_: Row, kind: str) -> dict[str, Row]:
    """The newest word per field. The earliest home wins even if two machines began the same group."""
    dates: dict[str, dict[str, tuple[float, str]]] = defaultdict(dict)
    latest: dict[str, Row] = defaultdict(dict)
    homes: dict[str, tuple[float, str]] = {}
    for machine, part in sorted(all_.items()):
        for key, fields in part.get(kind, {}).items():
            if "home" in fields and "at" in fields:
                first = fields["at"][1], fields["home"][1]
                homes[key] = min(first, homes.get(key, first))
            for name, (stamp, value) in fields.items():
                if (stamp, machine) > dates[key].get(name, (-1, "")):
                    dates[key][name] = stamp, machine
                    latest[key][name] = value
    result: dict[str, Row] = {}
    for key, (at, home) in homes.items():
        row = latest[key]
        row.update(id=key, home=home, at=at)
        for name in ("reader", "who", "read", "lead"):
            if value := row.get(name):
                row[name] = (value[0], value[1])
        if "passed" in row:
            row["passed"] = tuple((m, t) for m, t in row["passed"])
        result[key] = row
    return result


def groups(state: Path, world: desk.World, now: float) -> dict[str, Group]:
    all_ = {**world.older, world.here: everywhere(state, now)}
    return {key: Group(**row) for key, row in _combine(all_, "groups").items()}


def known(state: Path, world: desk.World, now: float) -> dict[str, Fault]:
    all_ = {**world.older, world.here: everywhere(state, now)}
    latest = _combine(all_, "faults")
    crew: dict[Address, Mender] = {}
    for part in all_.values():
        for name, lead, repo, at in part.get("menders", ()):
            who = threads.follow(world.moves, neighbours.address(name))
            if who not in crew or at > crew[who].at:
                crew[who] = Mender(who, world.now(neighbours.address(lead)), repo, at)
    if latest and world.older_view is None:
        with neighbours.opened(state) as db:
            work = neighbours_list.active(db) if db else neighbours_list.World({})
        with migration_view.opened(store(state)) as db:
            authors: Row = (
                migration_view.kept(db, "writers").get("writers", {}) if db else {}
            )
        world.older_view = _View(work, authors)
    _view(world).menders = list(crew.values())
    return {key: Fault(**row) for key, row in latest.items()}


def menders(state: Path, world: desk.World) -> list[Mender]:
    if world.older_view is None:
        known(state, world, world.at)
    return _view(world).menders


def work(world: desk.World) -> neighbours_list.World:
    """The open changes already read by known."""
    return _view(world).work


def _there(world: desk.World, one: Fault, whole: bool) -> list[tuple[Address, float]]:
    work = _view(world).work
    found: dict[Address, float] = {}
    for path, place in [(one.path, one.place), *one.names]:
        for who, places in work.changes.get((one.repo, path), {}).items():
            if places and (whole or place in places):
                person = world.now(who)
                at = max(places.values()) if whole else places[place]
                found[person] = max(found.get(person, 0), at)
    return sorted(found.items(), key=lambda item: (-item[1], item[0]))


def at_it(world: desk.World, one: Fault) -> list[tuple[Address, float]]:
    """Open edits to just this function. A whole file claim is not evidence of an edit to a particular line."""
    return _there(world, one, False) if one.place and not one.gone else []


def subject(state: Path, world: desk.World, one: Fault) -> Address | None:
    for who, _ in _there(world, one, True):
        if lead := who_hears.leads(world, who):
            return lead
    return who_hears.leads(world, one.read) if one.read else None


def wrote(state: Path, world: desk.World, one: Fault, now: float) -> Address | None:
    """The published line's author, resolved for all open faults together at intake and on publication."""
    if data := _view(world).writers.get(one.id, {}).get("author"):
        when, who = data
        if 0 <= now - when <= WEEK:
            return world.now((who[0], who[1]))
    return None


def with_writer(state: Path, world: desk.World, one: Fault) -> Address | None:
    if who := _view(world).writers.get(one.id, {}).get("with"):
        return world.now((who[0], who[1]))
    return None


class Daily(NamedTuple):
    at: float
    yesterday: int
    new: int
    mended: int
    none: int
    open: int
    growing: bool


def days(
    state: Path,
    world: desk.World,
    now: float,
    count: int,
    *,
    by_lead: bool = False,
    given: Mapping[str, Address] | None = None,
) -> dict[Address, list[Daily]]:
    """Replay state changes at local 21:00 boundaries. Late arrivals belong to the day they happened."""
    zone = words.zone() or UTC
    end = datetime.fromtimestamp(now, zone).replace(
        hour=21, minute=0, second=0, microsecond=0
    )
    if end.timestamp() > now:
        end -= timedelta(days=1)
    faults = known(state, world, now)
    units = groups(state, world, now)
    events: dict[tuple[float, str], str] = {}
    for _, part in sorted(
        ({**world.older, world.here: everywhere(state, now)}).items()
    ):
        for key, at, kind in part.get("events", ()):
            events[at, key] = kind
    each = defaultdict[Address, list[tuple[float, str, str]]](list)
    if not by_lead:
        each[desk.NOBODY] = []
    leads: dict[str, Address] = {}
    for key, one in faults.items():
        if one.state == LIES:
            continue
        group = units.get(one.group)
        lead = (
            (given.get(key) if given else None)
            or (group and group.lead)
            or subject(state, world, one)
            if by_lead
            else None
        )
        if not by_lead or lead:
            leads[key] = world.now(lead) if lead else desk.NOBODY
    for (at, key), kind in sorted(events.items()):
        if key in leads:
            each[leads[key]].append((at, key, kind))
    result: dict[Address, list[Daily]] = {}
    for lead, history in each.items():
        opened = set[str]()
        rows = list[Daily]()
        i = 0
        for offset in range(count + 1, -1, -1):
            cutoff = (end - timedelta(days=offset)).timestamp()
            yesterday = len(opened)
            new = mended = none = 0
            while i < len(history) and history[i][0] <= cutoff:
                _, key, kind = history[i]
                i += 1
                if kind in (NOT, CLOSED):
                    if key in opened:
                        opened.remove(key)
                        none += int(kind == NOT)
                        mended += int(kind == CLOSED)
                elif kind in (OPEN, MENDED) and key not in opened:
                    opened.add(key)
                    new += 1
            growing = bool(rows and len(opened) > yesterday > rows[-1].yesterday)
            rows.append(
                Daily(cutoff, yesterday, new, mended, none, len(opened), growing)
            )
        result[lead] = rows[2:]
    return result


def daily(
    state: Path,
    world: desk.World,
    now: float,
    *,
    leads: Mapping[str, Address] | None = None,
) -> dict[Address, Daily]:
    return {
        lead: rows[-1]
        for lead, rows in days(state, world, now, 1, by_lead=True, given=leads).items()
    }
