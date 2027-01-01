import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import NamedTuple

from harness_core import (
    board,
    desk,
    migration_view,
    neighbours_list,
    own_changes,
    parity,
    processes,
    readings,
    review_evidence,
    shared,
    t3_runs,
    threads,
    who_hears,
    who_read,
)
from harness_core.neighbours import Row
from harness_core.threads import Address


def _require(ok: object) -> None:
    if not ok:
        raise desk.No("ready_unconfirmed", "This hand-in may already be in progress or its evidence has changed. Check with your captain before trying again.")


def _stamp(value: object) -> str:
    return hashlib.sha256(neighbours_list.text(value).encode()).hexdigest()


def _process() -> Row:
    boot = shared._boot()  # pyright: ignore[reportPrivateUsage]
    if sys.platform == "darwin":
        with suppress(OSError, subprocess.SubprocessError, ValueError):
            text = subprocess.check_output(["/bin/ps", "-o", "lstart=", "-p", str(os.getpid())], text=True, timeout=1, env={"LC_ALL": "C"})
            started = int(time.mktime(time.strptime(text.strip())))
            return {"pid": os.getpid(), "boot": boot, "start": started, "namespace": sys.platform}
    with suppress(OSError, IndexError, ValueError):
        started = int(Path("/proc/self/stat").read_bytes().rpartition(b")")[2].split()[19])
        return {"pid": os.getpid(), "boot": boot, "start": started, "namespace": os.readlink("/proc/self/ns/pid")}
    return {"pid": os.getpid()}


def _gone(owner: Row, current: Row) -> bool:
    return bool(
        current.get("boot")
        and owner.get("boot") == current["boot"]
        and owner.get("namespace") == current["namespace"]
        and type(owner.get("start")) is int
        and 0 < owner["start"] <= current["start"]
        and type(owner.get("pid")) is int
        and 0 < owner["pid"] < 2**31
        and not processes.alive(owner["pid"])
    )


class Attempt(NamedTuple):
    writer: Address
    lead: Address
    unit: str
    tip: str
    at: float
    request: str
    assigned: float

    @property
    def name(self) -> str:
        return "ready:" + _stamp(self.writer) + ":" + self.tip


def _board(state: Path, a: Attempt) -> str:
    with migration_view.opened(desk.store(state)) as db:
        if not db:
            raise desk.No("ready_missing", "The original desk could not be checked.")
        sql = """SELECT h.at, s.at, s.people, s.before, s.now, e.at, e.rows, p.at, p.text
                 FROM desk_handed h JOIN desk_shown s USING(thread,unit,tip)
                 LEFT JOIN desk_examples e USING(thread,unit,tip) LEFT JOIN desk_people p USING(thread,unit)
                 WHERE h.thread=? AND h.unit=? AND h.tip=?"""
        row = db.execute(sql, (a.writer[1], a.unit, a.tip[: board.SHORT])).fetchone()
        _require(row and row[0] == row[1] == row[5] == a.at)
        return _stamp(row)


def _body(about: Row) -> str:
    return _stamp({key: about.get(key) for key in ("project", "ticket", "provider", "piece", "models", "merged", "integration", "said")})


def _identity(world: desk.World, a: Attempt, about: Row) -> desk.Line:
    line = world.newest.get((a.writer, a.unit))
    if not line or not line.ready or line.original or line.route != desk.FOLLOW:
        raise desk.No("ready_changed", "The original submission is no longer on this desk.")
    piece = about["piece"]
    _require((line.sender, line.lead, line.tip, line.ticket, line.said) == (a.writer, a.lead, a.tip, about["ticket"], a.at))
    _require(all(getattr(line, key) == piece[key] for key in ("text", "unchecked", "file", "asked", "seen", "different")))
    _require(world.led.get(a.writer) == a.lead and world.noted.get(a.writer) == a.assigned and 0 < a.assigned <= a.at)
    _require(world.now(a.writer) == a.writer and world.now(a.lead) == a.lead and who_hears.leads(world, a.writer) == a.lead)
    own = world.mark(f"own:{line.key}.{a.tip}")
    _require(own.seen == a.at and not own.over and own.said == piece["repo"])
    return line


def _existing(state: Path, world: desk.World, a: Attempt, line: Mapping[str, str], shown: board.Shown, hand: tuple[str, str, float, str]) -> Attempt:
    unit, lead, at, raw = hand
    about = json.loads(raw)
    saved = about["ready"]
    a = a._replace(at=at)
    _require(unit == a.unit and lead == "\t".join(a.lead) and about["said"] == at and saved == [_stamp(a), _body(about)])
    original = _identity(world, a, about)
    _require(original.branch == line["branch"] and about["piece"]["tip"] == a.tip)
    with migration_view.opened(desk.store(state)) as db:
        sql = """SELECT h.at, s.before,s.now FROM desk_handed h JOIN desk_shown s USING(thread,unit,tip)
                 WHERE h.thread=? AND h.unit=? AND h.tip=?"""
        _require(db and db.execute(sql, (a.writer[1], a.unit, a.tip[: board.SHORT])).fetchone() == (a.at, shown.before, shown.now))
    return a


def _new_tips(state: Path, world: desk.World, mine: Address, db: sqlite3.Connection, tips: set[str]) -> None:
    if not tips:
        return
    _require(not any(x.sender == mine and x.ready and x.tip in tips for x in world.lines))
    used = """WITH tips AS (SELECT value FROM json_each(?1))
              SELECT 1 FROM readings WHERE thread=?2 AND tip IN tips
              UNION ALL SELECT 1 FROM reading_shares WHERE thread=?2 AND tip IN tips
              UNION ALL SELECT 1 FROM reading_starts s LEFT JOIN readings r ON r.id=s.reading
                        WHERE s.tip IN tips AND (r.thread IS NULL OR r.thread=?2)
              LIMIT 1"""
    _require(not db.execute(used, (json.dumps(sorted(tips)), mine[1])).fetchone())
    with migration_view.opened(desk.store(state)) as board_db:
        if board_db and board_db.execute("SELECT 1 FROM sqlite_schema WHERE name='desk_handed'").fetchone():
            query = "SELECT 1 FROM desk_handed WHERE thread=? AND tip IN (SELECT value FROM json_each(?)) LIMIT 1"
            _require(not board_db.execute(query, (mine[1], json.dumps([tip[: board.SHORT] for tip in tips]))).fetchone())


def preflight(state: Path, world: desk.World, mine: Address, units: Mapping[str, str]) -> set[str]:
    owner = _process()
    prefix = "ready:" + _stamp(mine) + ":"
    with readings.writing(state) as db:
        wanted = json.dumps(units)
        sql = """SELECT tip, unit, json_type(about,'$.ready') FROM reading_hands
                 WHERE thread=? AND tip IN (SELECT key FROM json_each(?))"""
        fresh = set(units)
        for tip, unit, receipt in db.execute(sql, (mine[1], wanted)):
            _require(receipt == "array" and units[tip] == unit)
            fresh.remove(tip)
        outstanding = """SELECT name, said FROM kept WHERE name GLOB ?1
                         AND (name IN (SELECT ?2 || key FROM json_each(?3))
                              OR said ->> '$.unit' IN (SELECT value FROM json_each(?3)))"""
        for key, raw in db.execute(outstanding, (prefix + "*", prefix, wanted)):
            tip, row = key.removeprefix(prefix), json.loads(raw)
            _require(tip in fresh and row.get("unit") == units[tip] and row.get("prepared") and _gone(row["owner"], owner))
            fresh.remove(tip)
        _new_tips(state, world, mine, db, fresh)
        return fresh


def begin(
    state: Path, world: desk.World, mine: Address, lead: Address, unit: str, now: float, line: Mapping[str, str], shown: board.Shown, ordinary: bool
) -> tuple[Attempt, bool] | None:
    request = _stamp([line, shown, str(Path.cwd()), ordinary])
    a = Attempt(mine, lead, unit, line["tip"], now, request, world.noted.get(mine, 0.0))
    owner = _process()
    with readings.writing(state) as db:
        prior = migration_view.kept(db, a.name).get(a.name)
        hand = db.execute("SELECT unit,lead,at,about FROM reading_hands WHERE thread=? AND tip=?", (mine[1], a.tip)).fetchone()
        if prior:
            _require(not hand and "prepared" in prior and _gone(prior["owner"], owner))
            original = a._replace(at=prior["at"])
            _require(prior["request"] == _stamp([original, prior["owner"]]) and 0 < now - original.at < desk.KEPT_S)
            return original, False
        if hand:
            _require("ready" in json.loads(hand[3]))
            return _existing(state, world, a, line, shown, hand), True
        _new_tips(state, world, mine, db, {a.tip})
        if not ordinary or world.led.get(mine) != lead or not a.assigned:
            return None
        prefix = a.name.removesuffix(a.tip)
        _require(not db.execute("SELECT 1 FROM kept WHERE name GLOB ? AND said ->> '$.unit'=?", (prefix + "*", unit)).fetchone())
        neighbours_list.keep(db, now, **{a.name: dict(request=_stamp([a, owner]), unit=unit, at=now, owner=owner, payload=request, assigned=a.assigned)})
    return None


def _pending(db: sqlite3.Connection, a: Attempt) -> Row:
    row = migration_view.kept(db, a.name).get(a.name)
    if not row or row.get("request") != _stamp([a, row.get("owner")]):
        raise desk.No("ready_changed", "The original hand-in could not be confirmed.")
    return row


def forget(state: Path, mine: Address, now: float) -> None:
    with readings.writing(state) as db:
        db.execute("DELETE FROM kept WHERE name GLOB ? AND at=? AND said ->> '$.owner.pid'=?", ("ready:" + _stamp(mine) + ":*", now, os.getpid()))


def _check(state: Path, a: Attempt, about: Row) -> str:
    piece = about["piece"]
    folder = Path(piece["folder"])
    branch, tip = parity.read(folder, "rev-parse", "--abbrev-ref", "HEAD").decode().strip(), parity.read(folder, "rev-parse", "HEAD").decode().strip()
    base, commits, first = own_changes.began(folder, branch, tip)
    _require(tip == piece["tip"] == a.tip and base == piece["base"] and commits == {tip, *piece["older"]})
    _require(own_changes.identity(folder) == piece["repo"] and 0 < threads.born(a.writer[1]) <= first <= a.at)
    checkout = threads.own_worktree(a.writer[1])
    if not checkout or not folder.resolve().is_relative_to(checkout[0]):
        raise desk.No("ready_checkout", "The original checkout cannot be confirmed.")
    root = str(checkout[0])
    _require((a.writer[1], about["project"], root) in review_evidence.writer_projects([a.writer[1]], time.monotonic() + 1))
    _require(t3_runs.working_in([root]).get(root) == [a.writer[1]])
    made = own_changes.read_log(parity.ref_moves(folder, "HEAD")).made
    _require(all(oid in made and made[oid] <= a.at for oid in commits))
    world = desk.world(state, a.writer[0])
    _require(who_hears.fresh(world, also=[a.writer[1]]) and not world.trouble)
    line = _identity(world, a, about)
    _require(line.branch == branch and line.at == a.at and not world.dealt(line))
    _require(desk.begun([a.writer[1]])[a.writer[1]][1] == a.lead)
    actors = {a.writer, a.lead, world.now((desk.PART, piece["repo"]))}
    _require(not (world.unread | world.unseen | world.lost.keys()).intersection(who[0] for who in actors))
    _require(not any(machine in world.machines and world.machines[machine] for machine, _ in actors))
    _require(not actors.intersection(world.done | world.queue_held | world.moving | world.moves.keys()))
    _require(world.states.get(a.writer) in desk.WORKS and not any(world.states.get(x) in threads.BY_HAND for x in actors))
    _require(not any(x.kind == desk.DONT and world.open(x) and (x.unit == a.unit or x.sender in actors or x.lead in actors) for x in world.asks))
    _require(not any(x != line and (x.tip in commits or x.ready and x.unit == a.unit and desk.repo_of(world, x) == piece["repo"]) for x in world.lines))
    its = readings.known(state, world, world.at, commits)
    with migration_view.opened(readings.store(state)) as db:
        local = json.dumps(["", *(who[1] for who in actors if who[0] == world.here)])
        stops = """SELECT 1 FROM json_each(?1) j CROSS JOIN reading_stops s ON s.who=j.value AND s.unit IN('',?2)
                     WHERE s.stops OR s.at>?3 LIMIT 1"""
        _require(db and not db.execute(stops, (local, a.unit, a.at)).fetchone())
    _require(not any(its.stopped(x, a.unit) or its.renewed(x, a.unit) > a.at for x in actors))
    _require(not commits.intersection(its.successors))
    _require(not any(r.tip in commits or (r.unit, r.repo) == (a.unit, piece["repo"]) for r in its.readings))
    _require(not any(who != a.writer and rev in commits for who, rev in its.repositories))
    words, missing = who_read.heard(state, world.at)
    _require(not any(x.itself or x.machine for x in missing))
    _require(not any(x.unit == a.unit or any(name.rpartition("..")[2] in commits for name in x.ids) for x in words))
    _require(not any(x.tip in commits or (x.unit, x.repo) == (a.unit, piece["repo"]) for x in its.with_history(words).retained))
    return _stamp([line, first, str(checkout), sorted(actors), _board(state, a), _body(about), its.plan(a.lead, a.unit)])


def _unclaimed(db: sqlite3.Connection, a: Attempt, about: Row) -> tuple[str, str]:
    revisions = json.dumps([a.tip, *about["piece"]["older"]])
    sql = """WITH tips AS (SELECT value FROM json_each(?1)
                           UNION SELECT tip FROM reading_hands WHERE thread=?2 AND unit=?3 AND NOT over)
             SELECT 1 FROM reading_starts WHERE tip IN tips
             UNION ALL SELECT 1 FROM reading_successors WHERE tip IN tips
             UNION ALL SELECT 1 FROM readings WHERE tip IN tips OR (thread=?2 AND unit=?3)
             UNION ALL SELECT 1 FROM reading_shares WHERE tip IN tips
             UNION ALL SELECT 1 FROM reading_hands WHERE tip IN tips AND (thread<>?2 OR unit<>?3 OR tip=?4)
             LIMIT 1"""
    _require(not db.execute(sql, (revisions, a.writer[1], a.unit, a.tip)).fetchone())
    past = db.execute("SELECT * FROM reading_hands WHERE thread=? AND unit=? AND NOT over ORDER BY tip", (a.writer[1], a.unit)).fetchall()
    older = set(about["piece"]["older"])
    stage = "prepared"
    for hand in past:
        _, tip, _, lead, at, raw, began, _, _, pending, avoid, ends, causes, _ = hand
        previous = json.loads(raw)
        if tip not in older:
            stage = "receipt_only"
        _require(lead == "\t".join(a.lead) and at < a.at and previous["piece"]["repo"] == about["piece"]["repo"])
        _require(
            not began and not pending and avoid == ends == causes == "[]" and not any(previous.get(k) for k in ("order", "sharing", "integration", "retired"))
        )
    return stage, _stamp(past)


def prepare(state: Path, mine: Address, lead: Address, unit: str, now: float, about: Row, again: Attempt | None, eligible: bool) -> Attempt | None:
    a = Attempt(mine, lead, unit, about["piece"]["tip"], now, "", 0)
    with migration_view.opened(readings.store(state)) as db:
        row = migration_view.kept(db, a.name).get(a.name) if db else None
    if not row:
        _require(not again)
        return None
    if again:
        _require(row.get("prepared") and (mine, lead, unit) == again[:3] and eligible)
        return again
    _require(row["at"] == now and row["owner"] == _process())
    a = a._replace(request=row["payload"], assigned=row["assigned"])
    if not eligible or row["request"] != _stamp([a, row["owner"]]):
        return None
    try:
        proof = _check(state, a, about)
        with readings.writing(state) as db:
            row = _pending(db, a)
            stage, past = _unclaimed(db, a, about)
            row[stage] = [proof, past]
            neighbours_list.keep(db, now, **{a.name: row})
    except desk.No:
        return None
    return a


def _versions(desk_db: sqlite3.Connection, orders: sqlite3.Connection) -> tuple[int, int]:
    return desk_db.execute("PRAGMA data_version").fetchone()[0], orders.execute("PRAGMA data_version").fetchone()[0]


@contextmanager
def saving(state: Path, a: Attempt | None, about: Row, again: bool) -> Generator[sqlite3.Connection]:
    if not a:
        _require(not again)
        with readings.writing(state) as db:
            yield db
        return
    owner = _process()
    with migration_view.opened(desk.store(state)) as before, migration_view.opened(readings.store(state)) as orders:
        if before is None or orders is None:
            raise desk.No("ready_missing", "The desk or its readings cannot be confirmed.")
        versions = _versions(before, orders)
        proof = _check(state, a, about)
        with desk.writing(state), readings.writing(state, wait=0.2) as db:
            _require(versions == _versions(before, orders))
            row = _pending(db, a)
            _require(_gone(row["owner"], owner) if again else row["owner"] == owner)
            stage, past = _unclaimed(db, a, about)
            _require((not again or stage == "prepared") and row.get(stage) == [proof, past])
            db.execute("DELETE FROM kept WHERE name=?", (a.name,))
            about["ready"] = [_stamp(a), _body(about)]
            yield db
