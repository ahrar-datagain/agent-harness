"""Older faults from readings, where they lie now and what each machine knows about them.

Each machine keeps its own words. A change is dated per field so that a ticket on one machine and an
assignment on another both stand. The reader's machine has the first chance to assign a report.
"""

import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from secrets import token_hex
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    desk,
    migration_view,
    neighbours,
    neighbours_list,
    readings,
    threads,
    who_hears,
    words,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.threads import Address

OPEN, LIES, MENDED, CLOSED, NOT = "open", "lies", "mended", "closed", "not"
WEEK: Final = 7 * 86400
REOPEN_S: Final = 30 * 86400
"""A closed group can still reopen for this long. Its ticket and all its lines travel together."""
READER_S: Final = 10 * 60
AWAY_S: Final = 3600
GIVEN: Final = "Given with the group"
LEFT: Final = "could not use "
"""How a machine begins to say that it leaves out a record."""
ID: Final = re.compile("[0-9a-f]{8}")
COMMIT: Final = re.compile("[0-9a-f]{7,64}")
MENDS: Final = re.compile(
    r"^Mends:[ \t]+([0-9a-f]{8}(?:[ \t]+[0-9a-f]{8})*)[ \t]*$", re.M
)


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
    also: str = ""
    repair: str = ""
    unheard: float = 0
    manual: bool = False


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
    manual: bool = False
    unheard: float = 0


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


def changed(db: sqlite3.Connection, now: float) -> None:
    # Advancing the message cursor alone must not invalidate the decoded list of faults.
    neighbours_list.keep(db, now, edition=token_hex(12))


def register(state: Path, who: Address, lead: Address, repo: str, now: float) -> None:
    with writing(state) as db:
        changed(db, now)
        db.execute(
            "INSERT OR REPLACE INTO menders VALUES(?,?,?,?)",
            ("\t".join(who), "\t".join(lead), repo, now),
        )
    desk.spread(state, now)


def unregister(state: Path, world: desk.World, mine: Address, now: float) -> int:
    """Stop automatic work and release it together. Work given by hand stays with its writer."""
    units = groups(state, world, now)
    if not any(m.who == mine for m in menders(state, world)):
        return 0
    open_lines = {
        f.id: f
        for f in known(state, world, now).values()
        if not f.manual
        and f.state == OPEN
        and f.who
        and who_hears.same(world, f.who, mine)
    }
    active = {f.group for f in open_lines.values()}
    returned = {
        g.id: dict(
            who=None, since=0, asked=0, due=0, unheard=0, why="The mender stopped"
        )
        for g in units.values()
        if g.id in active
        and not g.over
        and not g.manual
        and g.who
        and who_hears.same(world, g.who, mine)
    }
    lines = {
        f.id: dict(
            who=None,
            since=now,
            due=0,
            told=0,
            asked=0,
            unheard=0,
            why="The mender stopped",
        )
        for f in open_lines.values()
        # A critical line can have reached this mender before its group.
        if f.group in returned
        or (f.weight == "CRITICAL" and f.group in units and not units[f.group].who)
    }
    with writing(state) as db:
        changed(db, now)
        # The earlier registration may still be on the machine the thread left.
        db.execute(
            "INSERT OR REPLACE INTO menders VALUES(?, '', '', ?)",
            ("\t".join(mine), now),
        )
        put(db, lines, now)
        put(db, returned, now, grouping=True)
    desk.spread(state, now)
    return len(returned)


_decoded: dict[Path, tuple[str, Row]] = {}


def everywhere(state: Path, now: float) -> Row:
    board = import_module("harness_core.older_board")
    own = {
        **local(state),
        "board": desk.kept(
            "older board", state, lambda: board.everywhere(state), board.store(state)
        ),
        "same": import_module("harness_core.same_day").everywhere(state),
    }
    if not (
        own.get("faults")
        or own.get("groups")
        or any(own["board"].get(k) for k in ("said", "opened", "left"))
    ):
        return own
    world = desk.glimpse(state, threads.machine())
    return _travelling(world, own, _snapshot(state, world, now), now)


def _travelling(world: desk.World, own: Row, view: _View, now: float) -> Row:
    """A machine can have only the receipt or the ticket. Keep those while
    any machine still has an open line or needs to learn of its closure."""
    cutoff = now - REOPEN_S
    # An old repair can be open again by a word from another machine.
    faults = {
        f.id
        for f in view.faults.values()
        if f.state not in (CLOSED, NOT) or not 0 < f.over <= cutoff
    }
    groups = {g.id for g in view.units.values() if not 0 < g.over <= cutoff}
    for part in {**world.older, world.here: own}.values():
        for key, row in part.get("faults", {}).items():
            if _WHOLE["faults"].issubset(row):
                if row.get("state", (0, OPEN))[1] not in (CLOSED, NOT):
                    faults.add(key)
            elif key not in view.faults and any(at > cutoff for at, _ in row.values()):
                faults.add(key)
        for key, row in part.get("groups", {}).items():
            if _WHOLE["groups"].issubset(row):
                if not row.get("over", (0, 0))[1]:
                    groups.add(key)
            elif key not in view.units and any(at > cutoff for at, _ in row.values()):
                groups.add(key)
    groups.update(f.group for f in view.faults.values() if f.group and f.id in faults)
    faults.update(f.id for f in view.faults.values() if f.group in groups)
    data = {**own}
    for name, keep in (("faults", faults), ("groups", groups)):
        data[name] = {k: v for k, v in own.get(name, {}).items() if k in keep}
    data["events"] = [event for event in own.get("events", ()) if event[0] in faults]
    if any(len(data[k]) != len(own.get(k, ())) for k in ("faults", "groups", "events")):
        # Time alone can change the exchange. Invalidate the other machines' merged view too.
        data["edition"] = neighbours_list.digest(
            [own.get("edition"), sorted(data["faults"]), sorted(data["groups"])]
        )
    board = dict(own["board"])
    for name in ("said", "opened", "left"):
        if name in board:
            board[name] = {
                k: v
                for k, v in board[name].items()
                if not k or k in groups or k in faults
            }
    data["board"] = board
    return data


def local(state: Path) -> Row:
    return desk.kept("older", state, lambda: _read(state), store(state))


def _read(state: Path) -> Row:
    """Only local changes go into the exchange. A machine that has none need not create a store."""
    with migration_view.opened(store(state), 0.1) as db:
        if db is None:
            return {}
        db.execute("BEGIN")
        edition = str(migration_view.kept(db, "edition").get("edition", ""))
        if edition and (old := _decoded.get(state)) and old[0] == edition:
            return old[1]
        rows = db.execute("SELECT id, fields FROM older").fetchall()
        groups_ = db.execute("SELECT id, fields FROM older_groups").fetchall()
        events = db.execute("SELECT id, at, state FROM older_days").fetchall()
        people = db.execute("SELECT who, lead, repo, at FROM menders").fetchall()
        bad = migration_view.kept(db, "bad").get("bad", {})
    result: Row = {
        "edition": edition,
        "bad": bad,
        "faults": {key: json.loads(data) for key, data in rows},
        "groups": {key: json.loads(data) for key, data in groups_},
        "menders": [row for row in people if row[2]],
        "stopped": [[who, at] for who, _, repo, at in people if not repo],
        "events": events,
    }
    _decoded.clear()
    _decoded[state] = edition, result
    return result


type Changes = Mapping[str, Mapping[str, Any]]


def put(
    db: sqlite3.Connection,
    changes: Changes,
    now: float,
    *,
    grouping: bool = False,
    from_peer: bool = False,
) -> None:
    """One statement for the whole reading or assignment. A late writer cannot overwrite a newer field."""
    table = "older_groups" if grouping else "older"
    keys = set(Group._fields if grouping else Fault._fields)
    rows: list[list[Any]] = []
    for key, change in changes.items():
        if not ID.fullmatch(key) or change.keys() - keys:
            raise HarnessError("older_bad_change")
        stamp = change["over"] if from_peer else now
        rows.extend([key, k, [stamp, v]] for k, v in change.items() if k != "id")
    if rows:
        changed(db, now)
        if not grouping:
            events = [
                [key, item["over"] if from_peer else item.get("at", now), item["state"]]
                for key, item in changes.items()
                if "state" in item
            ]
            if events:
                db.execute(
                    "INSERT OR REPLACE INTO older_days SELECT value ->> 0, value ->> 1, value ->> 2 FROM json_each(?)",
                    (json.dumps(events),),
                )
        # A duplicate imported after the original closed can have a newer
        # initial timestamp. Only its untouched initial fields may yield to
        # that earlier closure. A later reply still wins.
        db.execute(
            f"""
            WITH changes AS (SELECT value ->> 0 id, value ->> 1 name, value -> 2 datum FROM json_each(?))
            INSERT INTO {table}
            SELECT c.id, json_group_object(c.name, json(c.datum))
              FROM changes c LEFT JOIN {table} o ON o.id=c.id
             WHERE coalesce(json_extract(o.fields, '$.' || c.name || '[0]'), 0) <= c.datum ->> 0
                OR (? AND json_extract(o.fields, '$.' || c.name || '[0]') = json_extract(o.fields, '$.home[0]'))
             GROUP BY c.id
            ON CONFLICT(id) DO UPDATE SET fields=json_patch(fields, excluded.fields)
        """,
            (json.dumps(rows), from_peer),
        )


def say_many(
    state: Path, changes: Changes, now: float, *, groups: Changes | None = None
) -> None:
    if changes or groups:
        with writing(state) as db:
            put(db, changes, now)
            if groups:
                put(db, groups, now, grouping=True)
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
    local: Row | None = None
    faults: dict[str, Fault] = field(default_factory=dict[str, Fault])
    units: dict[str, Group] = field(default_factory=dict[str, Group])
    events: dict[tuple[float, str], str] = field(
        default_factory=dict[tuple[float, str], str]
    )
    menders: list[Mender] = field(default_factory=list[Mender])
    nearby: dict[tuple[str, str], set[str]] | None = None
    half: dict[str, str] = field(default_factory=dict[str, str])


def _view(world: desk.World) -> _View:
    if world.older_view is None:
        world.older_view = _View(neighbours_list.World({}), {})
    return cast(_View, world.older_view)


def _retired(row: Row, at: float) -> bool:
    """A complete report first made after this closure stopped travelling starts afresh."""
    return (
        0 < row["over"][1] <= at - REOPEN_S
        and row["at"][1] < at
        and ("state" not in row or row["state"][1] in (CLOSED, NOT))
    )


def remember_ends(state: Path, world: desk.World, now: float) -> None:
    """An end can be recorded elsewhere. Let each machine with the original
    keep that end before the other machine stops sending its part of it."""
    view = _view(world)
    own = view.local or {}
    faults: Row = {}
    groups: Row = {}
    for key, row in own.get("faults", {}).items():
        if not _WHOLE["faults"].issubset(row) or not (one := view.faults.get(key)):
            continue
        if (
            one.state in (CLOSED, NOT)
            and one.over > row["over"][1]
            and not _retired(row, one.at)
        ):
            faults[key] = {
                name: value
                for name, value in one._asdict().items()
                if name
                in ("state", "over", "why", "commit", "repair", "refused", "fixed_in")
            }
    for key, row in own.get("groups", {}).items():
        if (
            _WHOLE["groups"].issubset(row)
            and (group := view.units.get(key))
            and group.over > row["over"][1]
            and not _retired(row, group.at)
        ):
            groups[key] = dict(over=group.over)
    if faults or groups:
        with writing(state) as db:
            put(db, faults, now, from_peer=True)
            put(db, groups, now, from_peer=True, grouping=True)


def projects(world: desk.World) -> dict[str, str]:
    """Overlapping checkouts connect every repository of a project, even through a third checkout."""
    parent: dict[str, str] = {}

    def root(repo: str) -> str:
        parent.setdefault(repo, repo)
        while parent[repo] != repo:
            parent[repo] = parent[parent[repo]]
            repo = parent[repo]
        return repo

    for repos in world.repos.values():
        if repos:
            project = root(min(repos))
            for repo in repos:
                project, other = sorted((project, root(repo)))
                parent[other] = project
    return {repo: root(repo) for repo in parent}


def repositories(state: Path) -> dict[str, Path]:
    with neighbours.opened(state) as db:
        ids: dict[str, str] = (
            migration_view.kept(db, "ids").get("ids", {}) if db else {}
        )
    return {repo: Path(git).parent for git, repo in ids.items()}


def folder(state: Path, repo: str) -> Path | None:
    """Only a checkout found locally can be used to read Git."""
    if here := repositories(state).get(repo):
        return here
    with migration_view.opened(store(state)) as db:
        saved: Row = migration_view.kept(db, "folders") if db else {}
    last = saved.get("folders", {}).get(repo)
    return Path(last) if last and Path(last).is_dir() else None


_WHOLE: Final = {
    "faults": {*Fault._fields} - {*Fault._field_defaults} - {"id"},
    "groups": {*Group._fields} - {*Group._field_defaults} - {"id"},
}
type _Origin = tuple[bool, bool, float, str]


def _combine(all_: Row, kind: str, left_out: dict[str, str]) -> dict[str, Row]:
    """Keep the reader's copy ahead of a forwarded copy, even when their clocks differ. `left_out` gets every record of which
    nobody has the whole, with the machine that it is from."""
    dates: dict[str, dict[str, tuple[float, str]]] = defaultdict(dict)
    latest: dict[str, Row] = defaultdict(dict)
    candidates: dict[str, list[tuple[_Origin, Row]]] = defaultdict(list)
    half: dict[tuple[str, str], None] = {}
    for machine, part in all_.items():
        for key, fields in part.get(kind, {}).items():
            if "home" in fields:
                # Half a record that names itself the home would take the place of a whole one.
                if not _WHOLE[kind].issubset(fields):
                    half[key, machine] = None
                    continue
                home = fields["home"][1]
                forwarded = "reader" in fields and fields["reader"][1][0] != home
                # Intake and assignment share a timestamp. An empty copy of
                # the group must not discard the assignment made at intake.
                empty = not fields.get("who", (0, None))[1]
                first = forwarded, empty, fields["at"][1], home
                candidates[key].append((first, fields))
    homes: dict[str, _Origin] = {}
    for key, copies in candidates.items():
        if len(copies) == 1:
            homes[key] = copies[0][0]
        else:
            newest = max(first[2] for first, _ in copies)
            homes[key] = min(
                first for first, row in copies if not _retired(row, newest)
            )
    for machine, part in sorted(all_.items()):
        for key, fields in part.get(kind, {}).items():
            # Another machine can have taken in the same report before the two met. Ignore its
            # initial values but keep later answers and ticket changes.
            duplicate = (key, machine) in half or (
                "home" in fields and key in homes and fields["home"][1] != homes[key][3]
            )
            for name, (stamp, value) in fields.items():
                if duplicate and stamp == fields["home"][0]:
                    continue
                if (stamp, machine) > dates[key].get(name, (-1, "")):
                    dates[key][name] = stamp, machine
                    latest[key][name] = value
    result: dict[str, Row] = {}
    for key, (_, _, at, home) in homes.items():
        row = latest[key]
        # Only a manual assignment or its release writes the manual flag
        # after intake. An automatic choice made in isolation cannot undo it.
        choice = dates[key].get("manual")
        if choice and choice < dates[key].get("who", choice):
            hand = all_[choice[1]][kind][key]
            # What was given with a group is given as long as the line is in that group. A move says so by itself, but not one
            # that was made with the version before.
            named = row["manual"] or (
                hand.get("why", (0, ""))[1] == GIVEN
                and dates[key].get("group", choice) <= choice
            )
            if (
                named
                and hand.get("who", (0, None))[1]
                and row.get("since") != hand.get("since", (0, None))[1]
            ):
                # The other mender's receipt can arrive later still. Their
                # having read the work says nothing about the new recipient.
                for name in ("who", "since", "due", "asked", "told", "why", "unheard"):
                    if name in hand and (
                        name in ("asked", "told")
                        or dates[key].get(name, choice) <= dates[key]["who"]
                    ):
                        row[name] = hand[name][1]
        row.update(id=key, home=home, at=at)
        for name in ("reader", "who", "read", "lead"):
            if value := row.get(name):
                row[name] = (value[0], value[1])
        if "passed" in row:
            row["passed"] = tuple((m, t) for m, t in row["passed"])
        if "place" in row:
            # As every place is written since the exchange and this machine agree on it.
            row["place"] = threads.one_line(row["place"])
            row["names"] = [[path, threads.one_line(at)] for path, at in row["names"]]
            if row["weight"] not in readings.ALL_WEIGHTS:
                # A newer version can have more of them. One that nobody here knows is grave until somebody has looked.
                row["weight"] = readings.WEIGHTS[-1]
        result[key] = row
    left_out |= {key: machine for key, machine in half if key not in homes}
    return result


def left_out(state: Path, world: desk.World) -> list[str]:
    """What nobody can read must stop none of the others, and somebody has to hear of it."""
    half = [
        (key, at, "only a part of it is there") for key, at in _view(world).half.items()
    ]
    half += [
        (one.removeprefix(neighbours_list.UNKNOWN), at, "its form isn't known here")
        for at, part in world.older.items()
        for one in part.get("trouble", ())
        if one.startswith(neighbours_list.UNKNOWN)
    ]
    if not half:
        return []
    with neighbours.opened(state) as db:
        names = dict(db.execute("SELECT id, name FROM machines")) if db else {}
    return [
        f"the record of {key} from {names.get(at, 'another machine')} ({why})"
        for key, at, why in sorted(half)
    ]


def groups(state: Path, world: desk.World, now: float) -> dict[str, Group]:
    return dict(_snapshot(state, world, now).units)


def arrived(world: desk.World, one: Fault) -> float:
    """When this report was taken in. Its text can be from a day before the first look."""
    view = _view(world)
    home = view.faults.get(one.id, one).home
    part = view.local if home == world.here else world.older.get(home)
    row = (part or {}).get("faults", {}).get(one.id, {})
    return row.get("home", (one.at,))[0]


def locations(world: desk.World) -> dict[str, set[str]]:
    """Repositories on each machine, including projects without an open thread."""
    result: dict[str, set[str]] = defaultdict(set)
    for who, repos in world.repos.items():
        # Intake can use the local project to resolve a report from a reader
        # no longer listed. That alone says nothing about the other machine.
        if who in world.states:
            result[who[0]].update(repos)
    for machine, offer in work(world).offers.items():
        for project in offer.get("projects", ()):
            result[machine].update(project.get("repos", ()))
    return result


def reader_until(world: desk.World, one: Fault) -> float:
    return arrived(world, one) + (120 if one.weight == "CRITICAL" else READER_S)


def away(world: desk.World, machine: str, now: float) -> bool:
    return machine != world.here and now - world.listed.get(machine, now) >= AWAY_S


def known(state: Path, world: desk.World, now: float) -> dict[str, Fault]:
    """A forwarded report can get here before the reader's machine takes it in.
    Give that machine the first decision, also if it first sees our copy through the exchange."""
    facts = dict(_snapshot(state, world, now).faults)
    places = None
    for key, one in facts.items():
        reader = one.reader[0]
        if one.home == reader or one.since or one.who or one.state != OPEN:
            continue
        if now >= reader_until(world, one):
            continue
        if places is None:
            places = locations(world)
        heard = world.listed.get(reader, 0)
        if reader == world.here:
            if one.repo not in places[reader]:
                continue
        elif heard >= one.at and not world.machines.get(reader):
            if one.repo not in places[reader]:
                continue
        facts[key] = one._replace(home=reader)
    return facts


_last: dict[tuple[Path, tuple[tuple[str, str], ...]], _View] = {}


def _snapshot(state: Path, world: desk.World, now: float) -> _View:
    own = local(state)
    if world.older_view is not None and _view(world).local is own:
        return _view(world)
    all_ = {**world.older, world.here: own}
    editions = (
        state,
        tuple(
            sorted(
                (m, part["edition"]) for m, part in all_.items() if part.get("edition")
            )
        ),
    )
    crew: dict[Address, Mender] = {}
    stopped: dict[Address, float] = {}
    for part in all_.values():
        for name, at in part.get("stopped", ()):
            who = threads.follow(world.moves, neighbours.address(name))
            stopped[who] = max(stopped.get(who, 0), at)
        for name, lead, repo, at in part.get("menders", ()):
            who = threads.follow(world.moves, neighbours.address(name))
            if who not in crew or at > crew[who].at:
                crew[who] = Mender(who, world.now(neighbours.address(lead)), repo, at)
    if world.older_view is None:
        with neighbours.opened(state) as db:
            work = neighbours_list.active(db) if db else neighbours_list.World({})
        with migration_view.opened(store(state)) as db:
            authors: Row = (
                migration_view.kept(db, "writers").get("writers", {}) if db else {}
            )
        world.older_view = _View(work, authors)
    view = _view(world)
    view.local = own
    view.nearby = None
    view.menders = sorted(
        (m for m in crew.values() if m.at > stopped.get(m.who, -1)),
        key=lambda m: (m.at, m.who),
    )
    if editions[1] and (last := _last.get(editions)):
        view.faults, view.units, view.events = last.faults, last.units, last.events
        view.half = last.half
        return view

    def made[T: (Fault, Group)](kind: type[T], name: str) -> dict[str, T]:
        # A newer version can say more than this one knows.
        return {
            key: kind(**{one: row[one] for one in kind._fields if one in row})
            for key, row in _combine(all_, name, view.half).items()
        }

    view.half = {}
    view.faults, view.units = made(Fault, "faults"), made(Group, "groups")
    view.events = {
        (at, key): kind
        for _, part in sorted(all_.items())
        for key, at, kind in part.get("events", ())
    }
    _last.clear()
    _last[editions] = view
    return view


def menders(state: Path, world: desk.World) -> list[Mender]:
    if world.older_view is None:
        known(state, world, world.at)
    return _view(world).menders


def work(world: desk.World) -> neighbours_list.World:
    """The open changes already read by known."""
    return _view(world).work


def writers(world: desk.World) -> Row:
    """The evidence already read for this look, before intake checks for newer commits."""
    return _view(world).writers


def covers(world: desk.World, mender: Mender, repo: str) -> bool:
    return repo in world.repos.get(mender.who, ()) or repo == mender.repo


def owner(
    state: Path, world: desk.World, group: Group | None, one: Fault
) -> Address | None:
    """One pool of menders for all the subjects of the same project."""
    for m in menders(state, world):
        if covers(world, m, one.repo) and who_hears.reach(world, m.who).how in (
            who_hears.STEP,
            who_hears.WAKE,
        ):
            return world.now(m.lead)
    if group and group.lead:
        return world.now(group.lead)
    return subject(state, world, one) or who_hears.leads(world, one.reader)


def near(world: desk.World, one: Fault) -> list[Group]:
    """A common file suggests other open groups to read. It never decides the assignment."""
    view = _view(world)
    if view.nearby is None:
        view.nearby = {}
        for f in view.faults.values():
            g = view.units.get(f.group)
            if g and not g.over and not g.rest and f.state not in (CLOSED, NOT):
                view.nearby.setdefault((f.repo, f.path), set()).add(g.id)
    return [
        view.units[key]
        for key in sorted(view.nearby.get((one.repo, one.path), set()))
        if key != one.group
    ]


def _there(world: desk.World, one: Fault, whole: bool) -> list[tuple[Address, float]]:
    work = _view(world).work
    found: dict[Address, float] = {}
    for path, place in [(one.path, one.place), *one.names]:
        if not whole and not place:
            for who, when, a, b in work.ranges.get((one.repo, path), ()):
                if a - 40 <= one.line <= b + 40:
                    person = threads.follow(world.moves, who)
                    found[person] = max(found.get(person, 0), when)
            continue
        for who, places in work.changes.get((one.repo, path), {}).items():
            if places and (whole or place in places):
                person = threads.follow(world.moves, who)
                at = max(places.values()) if whole else places[place]
                found[person] = max(found.get(person, 0), at)
    return sorted(found.items(), key=lambda item: (-item[1], item[0]))


def at_it(world: desk.World, one: Fault) -> list[tuple[Address, float]]:
    """Open edits to just this function. A whole file claim is not evidence of an edit to a particular line."""
    return _there(world, one, False) if not one.gone else []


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
            return threads.follow(world.moves, (who[0], who[1]))
    return None


def with_writer(state: Path, world: desk.World, one: Fault) -> Address | None:
    if who := _view(world).writers.get(one.id, {}).get("with"):
        return threads.follow(world.moves, (who[0], who[1]))
    return None


class Daily(NamedTuple):
    at: float
    yesterday: int
    new: int
    mended: int
    none: int
    open: int
    growing: bool


def evening(now: float) -> datetime:
    """The most recent 21:00 on the owner's clock."""
    end = datetime.fromtimestamp(now, words.zone() or UTC).replace(
        hour=21, minute=0, second=0, microsecond=0
    )
    return end if end.timestamp() <= now else end - timedelta(days=1)


def misunderstood(world: desk.World) -> Row:
    """The same entries the list shows. A forwarded copy counts once."""
    parts = {**world.older, world.here: _view(world).local or {}}
    return {
        key: row for part in parts.values() for key, row in part.get("bad", {}).items()
    }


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
    end = evening(now)
    view = _snapshot(state, world, now)
    faults, units, events = view.faults, view.units, view.events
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


def look(state: Path, world: desk.World, now: float) -> None:
    """Read new findings, follow their places and close published repairs before assigning the next group."""
    from harness_core import older_take

    older_take.run(state, world, now)
