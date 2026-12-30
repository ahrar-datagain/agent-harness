import json
import math
import os
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
import zlib
from collections import defaultdict
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from copy import copy
from dataclasses import dataclass, field
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from secrets import token_hex
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    desk,
    files,
    limits_read,
    migration_view,
    neighbours,
    paths,
    said_once,
    threads,
    who_hears,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row, since
from harness_core.threads import Address

ID: Final = re.compile(r"[0-9a-f]{12}")
COMMAND: Final = "command"
KINDS: Final = (COMMAND,)
FINISHED, FAILED, STOPPED, GONE = "finished", "failed", "stopped", "gone"
LEFT: Final = "left"
TIME, MEMORY = "time_over", "memory"
HOW: Final = {
    FINISHED: "finished",
    LEFT: "has ended, and what it had left running was ENDED with it",
    FAILED: "FAILED",
    TIME: "was ENDED by its time limit",
    MEMORY: "was ENDED because its memory ran out",
    STOPPED: "was stopped",
    GONE: "is GONE, and nobody knows how it ended",
}
KEPT_S: Final = 14 * 86_400
PRINTED_S: Final = 2 * 86_400
MOST: Final = 300
SHOWN: Final = 6
LIMIT_S: Final = 2 * 3600
FRESH_S: Final = 60
SILENT_S: Final = 15 * 60
LOST_S: Final = 30 * 60
AGAIN_S: Final = 605
TOGETHER_S: Final = 120
OLD_S: Final = 86_400
STOP_S: Final = 30
GIVES_WAY: Final = "app-handed.slice"
WEIGHTS: Final = ("CPUWeight=5", "IOWeight=5")
ANSWER_S: Final = 60
TAIL: Final = 8192
HIDDEN: Final = "looks like a password, so it stays there"

_DDL: Final = """
CREATE TABLE IF NOT EXISTS handed_out(
  id TEXT PRIMARY KEY, thread TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, place TEXT NOT NULL,
  begun REAL NOT NULL, longest REAL NOT NULL, by REAL NOT NULL DEFAULT 0, sure REAL NOT NULL DEFAULT 0, over REAL NOT NULL DEFAULT 0,
  folder TEXT NOT NULL DEFAULT '', target TEXT
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS handed_jobs(
  id TEXT PRIMARY KEY, giver TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, boot TEXT NOT NULL,
  promised TEXT NOT NULL, begun REAL NOT NULL, ended REAL NOT NULL DEFAULT 0, how TEXT NOT NULL DEFAULT '', code INTEGER,
  said TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '', waited REAL NOT NULL DEFAULT 0
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS handed_home(
  id TEXT PRIMARY KEY, machine TEXT NOT NULL, shift REAL NOT NULL, at REAL NOT NULL, said TEXT NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS handed_unreached(
  place TEXT PRIMARY KEY, at REAL NOT NULL, why TEXT NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS handed_read(
  id TEXT NOT NULL, thread TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(id, thread)
) STRICT, WITHOUT ROWID;
"""
EVENTS: Final = ("Stop", "StopFailure")
OTHER_EVENTS: Final = ("Stop",)
TIDIED: Final = "tidied"


class No(HarnessError):
    def __init__(self, code: str, said: str) -> None:
        super().__init__(code)
        self.said = said


class Unknown(No):
    pass


class Job(NamedTuple):
    id: str
    machine: str
    giver: Address
    kind: str
    name: str
    begun: float
    ended: float
    how: str
    code: int | None
    said: str
    result: str
    waited: float
    waits: float
    why: str
    when: float


class Out(NamedTuple):
    id: str
    thread: str
    kind: str
    name: str
    place: str
    begun: float
    longest: float
    by: float
    sure: float
    over: float
    folder: str


@dataclass
class World:
    board: desk.World
    jobs: dict[str, Job] = field(default_factory=dict[str, Job])
    out: dict[str, Out] = field(default_factory=dict[str, Out])
    read: dict[str, set[Address]] = field(default_factory=lambda: defaultdict[str, set[Address]](set))
    noted: dict[str, float] = field(default_factory=dict[str, float])
    names: dict[str, str] = field(default_factory=dict[str, str])
    heard: dict[str, float] = field(default_factory=dict[str, float])
    none: set[str] = field(default_factory=set[str])
    kept: set[str] = field(default_factory=set[str])
    lost: dict[str, tuple[float, str]] = field(default_factory=dict[str, tuple[float, str]])
    unreached: dict[str, tuple[float, str]] = field(default_factory=dict[str, tuple[float, str]])
    observed: dict[str, float] = field(default_factory=dict[str, float])
    complete: bool = True

    @property
    def here(self) -> str:
        return self.board.here

    def ended(self, id_: str) -> bool:
        return bool((job := self.jobs.get(id_)) and job.ended)

    def told(self, id_: str) -> bool:
        return bool(self.read.get(id_))

    def now(self, address: Address) -> Address:
        return threads.follow(self.board.moves, address)

    def owner(self, one: Job | Out) -> Address:
        if isinstance(one, Out):
            return who_hears.whose(self.board, (self.here, one.thread), one.begun)
        return who_hears.whose(self.board, one.giver, one.begun + one.when - one.ended)

    def giver(self, one: Job | Out) -> Address:
        who = self.owner(one)
        job = one if isinstance(one, Job) else self.jobs.get(one.id)
        if job and job.ended and not self.has_read(one.id, who):
            return who_hears.return_to(self.board, who, self.board.at - job.when)
        return who

    def of(self, mine: Address) -> list[Job]:
        return [job for job in self.jobs.values() if self.giver(job) == mine]

    def has_read(self, what: str, mine: Address) -> bool:
        return any(who_hears.same(self.board, who, mine) for who in self.read.get(what, ()))

    def news(self, mine: Address) -> list[Job]:
        new = [job for job in self.of(mine) if job.ended and not self.has_read(job.id, mine) and _GOES + job.id not in self.read]
        return sorted(new, key=lambda job: job.when)


def store(state: Path) -> Path:
    return state / "handed" / "handed.sqlite3"


def checked(id_: object) -> str:
    if not isinstance(id_, str) or not ID.fullmatch(id_):
        raise No("handed_no_id", "This is no ID of something handed out.")
    return id_


def _folder(state: Path, id_: str) -> Path:
    return store(state).parent / "jobs" / id_


HOOK_S: Final = 0.1


@contextmanager
def writing(state: Path, wait: float = 5, reads: bool = False) -> Generator[sqlite3.Connection]:
    with migration_view.writing(state, store(state), wait, also=_DDL, reads=reads) as db:
        yield db


@contextmanager
def reading(state: Path) -> Generator[sqlite3.Connection | None]:
    with migration_view.opened(store(state)) as db:
        ask = "SELECT 1 FROM sqlite_schema WHERE name = 'handed_unreached'"
        yield db if db and db.execute(ask).fetchone() else None


_JOBS: Final = """SELECT * FROM handed_jobs AS its WHERE ended = 0 OR ended > ? OR NOT EXISTS (
    SELECT 1 FROM handed_read AS r WHERE r.id = its.id AND r.thread = substr(giver, instr(giver, char(9)) + 1))"""
_OUT: Final = f"""SELECT {", ".join(Out._fields)} FROM handed_out AS its WHERE begun > ? OR NOT EXISTS (
    SELECT 1 FROM handed_read AS r WHERE r.id = its.id AND r.thread = its.thread)"""


def _jobs(state: Path, since: float = 0, *, running: bool = False) -> list[Row]:
    with reading(state) as db:
        if db is None:
            return []
        db.row_factory = sqlite3.Row
        ask = db.execute("SELECT * FROM handed_jobs WHERE ended = 0") if running else db.execute(_JOBS, (since,))
        rows = [dict(row) for row in ask]
    for row in rows:
        row |= {"waits": 0.0, "why": ""} if row["ended"] else _room(_folder(state, row["id"]))
    return rows


type Read = list[tuple[str, str, float]]


def _own(state: Path, since: float = 0) -> tuple[list[Row], list[Out], list[Row], Read, dict[str, tuple[float, str]]]:
    with reading(state) as db:
        if db is None:
            return [], [], [], [], {}
        db.row_factory = sqlite3.Row
        out = [Out(*row) for row in db.execute(_OUT, (since,))]
        home = [dict(row) for row in db.execute("SELECT * FROM handed_home")]
        read = [(id_, thread, at) for id_, thread, at in db.execute("SELECT id, thread, at FROM handed_read")]
        unreached = {row[0]: (row[1], row[2]) for row in db.execute("SELECT place, at, why FROM handed_unreached")}
    return _jobs(state, since), out, home, read, unreached


_SAID: Final = "id giver kind name begun ended how code said result waited waits why".split()


PART: Final = "handed"


def everywhere(state: Path, now: float) -> list[Row]:
    settle(state, now)
    jobs = _jobs(state)
    rows = [{key: job[key] for key in _SAID} for job in jobs if not job["ended"] or job["ended"] > now - KEPT_S]
    running = [row for row in rows if not row["ended"]]
    ended_ = sorted((row for row in rows if row["ended"]), key=lambda row: -row["ended"])
    return running + ended_[:MOST]


_parts: desk.Reports = {}


def _listed_part(found: World, said: Row) -> Row:
    from harness_core.neighbours_list import plain

    fields: Row = {"jobs": said.get("jobs"), "read": said.get("read", [])}
    for key, value in fields.items():
        if not isinstance(value, list):
            found.complete = False
            fields[key] = []
    clean = plain(PART, fields)
    if any(len(clean[key]) != len(value) for key, value in fields.items()):
        found.complete = False
    return clean


def _copies(found: World, home: list[Row], listing: bool) -> Generator[tuple[Row, Row | None]]:
    if not listing:
        for one in home:
            yield one, json.loads(one["said"])
        return

    from harness_core.neighbours_list import plain_jobs

    copies: dict[str, Row] = {}
    rows: list[Row] = []
    for one in home:
        try:
            row = json.loads(one["said"])
            if not math.isfinite(one["at"]) or not math.isfinite(one["shift"]):
                raise ValueError
            if row is None:
                yield one, None
            elif row["id"] == one["id"]:
                copies[one["id"]] = one
                rows.append(row)
            else:
                found.complete = False
        except ValueError, LookupError, TypeError, RecursionError:
            found.complete = False
    valid = plain_jobs(rows)
    if len(valid) != len(rows):
        found.complete = False
    for row in valid:
        yield copies[row["id"]], row


def world(state: Path, here: str, now: float, board: desk.World | None = None, since: float = 0, *, listing: bool = False) -> World:
    global _parts
    current: desk.Reports = {}
    found = World(board or desk.world(state, here))

    def add(machine: str, row: Row, shift: float, at: float) -> None:
        about = {key: row[key] for key in _SAID}
        about["giver"] = neighbours.address(row["giver"])
        job = Job(**about, machine=machine, when=row["ended"] + shift)
        if listing:
            if bool(job.ended) != bool(job.how) or (job.ended and job.how not in HOW):
                found.complete = False
                return
            if not job.ended and (found.ended(job.id) or found.observed.get(job.id, 0) > at):
                return
            found.observed[job.id] = at
        found.jobs[job.id] = job

    broken = (*neighbours.broken(), zlib.error, LookupError, TypeError, AttributeError, ArithmeticError, RecursionError)
    try:
        with neighbours.opened(state, 0.2) as db:
            if db:
                machines = db.execute("SELECT id, name, heard FROM machines").fetchall()
                found.names = {id_: name for id_, name, _ in machines}
                found.heard = {id_: heard for id_, _, heard in machines}
                ask = "SELECT id, tried, problem FROM lines WHERE problem <> ''"
                for id_, tried, why in db.execute(ask):
                    if id_:
                        found.lost[id_] = tried, why
                    elif listing:
                        found.complete = False
                received: dict[str, float] = {}
                ask = "SELECT machine, at, said FROM parts WHERE name = ?"
                for machine, at, packed in db.execute(ask, (PART,)).fetchall():
                    if machine == here:
                        continue
                    try:
                        said = desk.decoded(_parts, current, machine, packed)
                        shift = at - said["made"]
                        if listing:
                            if not math.isfinite(shift) or not math.isfinite(at):
                                raise ValueError
                            said = _listed_part(found, said)
                            received[machine] = at
                        for row in said.get("jobs", ()):
                            add(machine, row, shift, at)
                        for id_, thread in said.get("read", ()):
                            found.read[id_].add((machine, thread))
                    except broken:
                        found.complete = False
                if listing:
                    refused = migration_view.kept(db, "refused").get("refused", {})
                    if found.names.keys() - received.keys() - {here} or any(PART in parts for machine, parts in refused.items() if machine != here):
                        found.complete = False
                    if any(tried >= received.get(machine, 0) for machine, (tried, _) in found.lost.items()):
                        found.complete = False
    except broken:
        found.complete = False
    _parts = current
    jobs, out, home, read, found.unreached = _own(state, since)
    _reads(found, read)
    for one, row in _copies(found, home, listing):
        found.heard[one["machine"]] = max(found.heard.get(one["machine"], 0), one["at"])
        id_ = one["id"]
        if row and row["ended"]:
            found.kept.add(id_)
        if not row:
            found.none.add(id_)
            if listing and not found.ended(id_) and one["at"] >= found.observed.get(id_, 0):
                found.jobs.pop(id_, None)
                found.observed[id_] = one["at"]
        elif not found.ended(id_):
            add(one["machine"], row, one["shift"], one["at"])
    for row in jobs:
        add(here, row, 0, now)
    found.out, found.heard[here] = {one.id: one for one in out}, now
    began = [((here, one.thread), one.begun) for one in out]
    began += [(job.giver, job.begun + job.when - job.ended) for job in found.jobs.values() if job.ended]
    alive = found.board.alive
    for giver, at in began:
        alive[giver] = max(alive.get(giver, 0), at)
    return found


def glimpse(state: Path, here: str, now: float) -> World:

    def make() -> World:
        board = copy(desk.glimpse(state, here))
        board.alive = {**board.alive}
        return world(state, here, now, board, now - OLD_S)

    return desk.kept(
        f"handed {here}",
        state,
        make,
        store(state),
        desk.store(state),
        neighbours.store(state),
    )


def _reads(found: World, read: Read) -> None:
    for id_, thread, at in read:
        if thread:
            found.read[id_].add((found.here, thread))
        else:
            found.noted[id_] = at


def read_here(state: Path, here: str, now: float) -> list[list[str]]:
    found = world(state, here, now)
    rows = [[id_, thread] for id_ in found.jobs for machine, thread in found.read.get(id_, ()) if machine == here]
    return sorted(rows, key=lambda row: (-found.jobs[row[0]].when, row))


def seen(state: Path, ids: Collection[str], now: float, thread: str, wait: float = 5, *, goes: Collection[str] = (), reads: bool = False) -> None:
    if not ids and not goes:
        return
    with writing(state, wait, reads) as db:
        db.execute(_UNSENT, (json.dumps([*ids]),))
        rows = json.dumps([*ids, *(_GOES + id_ for id_ in goes)])
        add = "INSERT OR IGNORE INTO handed_read(id, thread, at) SELECT value, ?, ? FROM json_each(?)"
        db.execute(add, (thread, now, rows))


_GOES: Final = "sending:"
_UNSENT: Final = f"DELETE FROM handed_read WHERE id IN (SELECT '{_GOES}' || value FROM json_each(?))"


def pending(state: Path) -> set[str]:
    with reading(state) as db:
        if not db:
            return set()
        rows = db.execute("SELECT DISTINCT thread FROM handed_out WHERE over = 0 AND id NOT IN (SELECT id FROM handed_read)")
        return {row[0] for row in rows}


def still_out(state: Path, now: float) -> set[str]:
    ask = "SELECT DISTINCT thread FROM handed_out WHERE over = 0 AND begun + longest > ? AND id NOT IN (SELECT id FROM handed_read)"
    with reading(state) as db:
        return {row[0] for row in db.execute(ask, (now,))} if db else set()


def _remember(state: Path, giver: Address, now: float) -> None:
    with suppress(OSError, sqlite3.Error, HarnessError):
        desk.remember(state, [giver[1]], now)


CARRIES: Final = "HARNESS_HANDED"


def room(why: str, over: bool = False) -> None:
    folder = Path(os.environ.get(CARRIES) or "/nonexistent")
    if not folder.is_dir():
        return
    at, now = folder / f"room.{os.getpid()}", time.time()
    with suppress(OSError, ValueError):
        since_, waited = 0.0, 0.0
        if at.exists():
            _, first, second, _ = at.read_text().split("\n", 3)
            since_, waited = float(first), float(second)
        if since_ and not why:
            since_, waited = 0.0, waited + now - since_
        elif why:
            since_ = since_ or now
        state = "over" if over else "waits" if why else "runs"
        fresh = at.with_name(f".{at.name}")
        fresh.write_text(f"{state}\n{since_}\n{waited}\n{threads.one_line(why, 160)}\n")
        fresh.rename(at)


def _room(folder: Path) -> Row:
    waited, now_ = 0.0, list[tuple[str, float, float, str]]()
    for at in folder.glob("room.*"):
        with suppress(OSError, ValueError):
            state, since_, before, why = at.read_text().split("\n")[:4]
            if state == "over":
                waited += float(before)
            else:
                now_.append((state, float(since_), float(before), why))
    waits = [one for one in now_ if one[0] == "waits"]
    first = min(waits, key=lambda one: one[1]) if waits and len(waits) == len(now_) else ("", 0.0, 0.0, "")
    waited += max((before for _, _, before, _ in now_), default=0.0)
    return {"waited": waited, "waits": first[1], "why": first[3]}


def _systemd(*argv: str, seconds: float = 20) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    try:
        return subprocess.run(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=seconds,
        )
    except FileNotFoundError:
        raise No(
            "handed_no_manager", "This machine has no systemd, so nothing here can say how a command ended. Start it on another one: --on MACHINE."
        ) from None
    except subprocess.TimeoutExpired:
        raise Unknown("handed_no_answer", "The service manager of this machine did not answer in time.") from None


def _prefix(state: Path) -> str:
    return f"harness-handed-{sha256(os.fsencode(state)).hexdigest()[:8]}-"


def _boot() -> str:
    with suppress(OSError):
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    return ""


def _surroundings() -> dict[str, str]:
    names = "HOME XDG_CONFIG_HOME XDG_STATE_HOME XDG_DATA_HOME XDG_CACHE_HOME T3CODE_HOME HARNESS_RADAR".split()
    return {name: os.environ[name] for name in names if os.environ.get(name)}


_LOAD: Final = "import sys; sys.path.append(sys.argv[1]); from harness_core.handed import came; came()"


KEEPS_WHAT_IT_STARTS: Final = "--property=KillMode=process"


def _came() -> list[str]:
    python = [sys.executable, "-I", "-S", "-B", "-c", _LOAD]
    return [*python, str(Path(__file__).parents[1])]


def _stopping(folder: Path) -> str:
    return f"""cd {shlex.quote(str(folder))} || exit
if [ "$SERVICE_RESULT" = success ] && [ -n "$MAINPID" ] && [ -n "$INVOCATION_ID" ] &&
   [ -f stopped ] && read -r requested < stopped && [ "$requested" = "$INVOCATION_ID" ]; then
    printf '%s\\n' "$INVOCATION_ID" > stopping
fi
"""


def _last_line(folder: Path) -> str:
    given = [f"export {shlex.join([f'{k}={v}'])}" for k, v in _surroundings().items()]
    names = [f"--setenv={name}" for name in _surroundings()]
    unit = f"--unit={_prefix(folder.parents[2])}tells-{folder.name}"
    tell = ["systemd-run", "--user", "--quiet", "--collect", unit, KEEPS_WHAT_IT_STARTS, *names, "--", *_came()]
    at = shlex.quote(str(folder))
    return "\n".join(
        [
            *given,
            f"cd {at} || exit",
            'cause=""',
            'if [ -n "$INVOCATION_ID" ] && [ -f stopping ] && read -r id < stopping && [ "$id" = "$INVOCATION_ID" ]; then cause=stopping; fi',
            'printf "%s\\n" "$SERVICE_RESULT" "$EXIT_CODE" "$EXIT_STATUS" "$(date +%s)" "$cause" > ended.new && mv ended.new ended',
            f"exec {shlex.join(tell)}",
            "",
        ]
    )


def _escaped(path: Path) -> str:
    said = str(path).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{said.replace("$", "$$")}"'


def _lingers() -> bool:
    user = str(os.getuid())
    found = _systemd("loginctl", "show-user", user, "--property=Linger", "--value")
    return found.returncode != 0 or found.stdout.strip() != "no"


_LEFT: Final = """at=/sys/fs/cgroup$(sed -n 's/^0:://p' /proc/self/cgroup)/cgroup.procs
while read -r one; do [ "$one" = $$ ] || ps -o comm= -p "$one"; done < "$at" 2> /dev/null > {}"""


def begin(state: Path, ask: Mapping[str, Any], now: float) -> Row:
    id_, giver, name = checked(ask["id"]), str(ask["giver"]), str(ask["name"])
    where, longest = Path(ask["folder"] or Path.home()).expanduser(), float(ask["longest"])
    if not where.is_absolute():
        where = Path.home() / where
    if not where.is_dir():
        raise No("handed_no_folder", f"There is no folder {where} here.")
    if not _lingers():
        raise No("handed_no_linger", "This user's services end when nobody is signed in. Once: `loginctl enable-linger`.")
    folder, unit = _folder(state, id_), f"{_prefix(state)}{id_}.service"
    promised = str(where / Path(ask["promised"]).expanduser()) if ask["promised"] else ""
    _tidy(state, now)
    with writing(state) as db:
        done = db.execute(
            "INSERT OR IGNORE INTO handed_jobs(id, giver, kind, name, boot, promised, begun) VALUES(?, ?, ?, ?, ?, ?, ?)",
            (id_, giver, COMMAND, name, _boot(), promised, now),
        )
        if not done.rowcount:
            return {"ok": True, "id": id_, "again": True}
    try:
        files.ensure_private_dir(folder, base=state)
        script = [
            *(f"export {shlex.join([f'{k}={v}'])}" for k, v in _surroundings().items()),
            f"exec > {shlex.quote(str(folder / 'out.log'))} 2>&1 < /dev/null",
            f'(set -C; printf "%s\\n" "$INVOCATION_ID" > {shlex.quote(str(folder / "invocation"))})',
            'export PATH="$HOME/.local/bin:$PATH"',
            f"export {CARRIES}={shlex.quote(str(folder))}",
            f"cd {shlex.quote(str(where))} || exit 127",
            f"/bin/bash {shlex.quote(str(folder / 'command.sh'))}",
            "code=$?",
            _LEFT.format(shlex.quote(str(folder / "left"))),
            "exit $code",
            "",
        ]
        (folder / "command.sh").write_text(f"{ask['command']}\n")
        (folder / "run.sh").write_text("\n".join(script))
        (folder / "stop.sh").write_text(_stopping(folder))
        (folder / "end.sh").write_text(_last_line(folder))
        group = () if ask.get("full_speed") else (f"--slice={GIVES_WAY}",)
        if group:
            with suppress(Unknown):
                _systemd("systemctl", "--user", "set-property", "--runtime", GIVES_WAY, *WEIGHTS, seconds=5)
        started = _systemd(
            *("systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}"),
            *group,
            *("--service-type=exec", f"--description=Handed out: {name}"),
            f"--property=RuntimeMaxSec={max(1, round(longest))}",
            f"--property=TimeoutStopSec={STOP_S}",
            "--property=OOMPolicy=kill",
            f"--property=ExecStop=-/bin/sh {_escaped(folder / 'stop.sh')}",
            f"--property=ExecStopPost=/bin/sh {_escaped(folder / 'end.sh')}",
            *("--", "/bin/bash", str(folder / "run.sh").replace("$", "$$")),
        )
    except Unknown:
        raise
    except BaseException:
        _never(state, id_)
        raise
    if started.returncode:
        _never(state, id_)
        why = threads.one_line(started.stderr, 200)
        raise No("handed_not_begun", f"It did not begin: {why}")
    return {"ok": True, "id": id_, "log": str(folder / "out.log")}


def _never(state: Path, id_: str) -> None:
    with writing(state) as db:
        db.execute("DELETE FROM handed_jobs WHERE id = ? AND ended = 0", (id_,))


def _tidied(state: Path) -> float:
    with reading(state) as db:
        ask = "SELECT max(at) FROM handed_read WHERE id = ? AND thread = ''"
        return (db.execute(ask, (TIDIED,)).fetchone()[0] or 0.0) if db else math.inf


def _tidy(state: Path, now: float) -> None:
    if _tidied(state) > now - OLD_S:
        return
    import shutil

    folders = [*_folder(state, "").glob("*")]
    with reading(state) as db:
        jobs = dict(db.execute("SELECT id, ended FROM handed_jobs")) if db else {}
    for folder in folders:
        with suppress(OSError):
            ended_ = jobs.get(folder.name, folder.stat().st_mtime)
            if 0 < ended_ < now - PRINTED_S:
                shutil.rmtree(folder, ignore_errors=True)
    with writing(state) as db:
        db.execute("DELETE FROM handed_jobs WHERE ended > 0 AND ended < ?", (now - KEPT_S,))
        db.execute("DELETE FROM handed_out WHERE begun < ?", (now - 2 * KEPT_S,))
        db.execute("DELETE FROM handed_home WHERE at < ?", (now - 2 * KEPT_S,))
        db.execute("DELETE FROM handed_read WHERE at < ?", (now - 3 * KEPT_S,))
        db.execute("DROP TABLE IF EXISTS handed_ends")
        db.execute("DROP TABLE IF EXISTS handed_turns")
        db.execute(
            "INSERT OR REPLACE INTO handed_read(id, thread, at) VALUES(?, '', ?)",
            (TIDIED, now),
        )


def _how(result: str, code: str, status: str, stopped: bool, *, stopping: bool = False) -> tuple[str, int | None]:
    if result == "timeout":
        if stopped and stopping:
            return STOPPED, None
        return TIME, None
    if result == "oom-kill":
        return MEMORY, None
    if stopped and (code != "exited" or status == "143"):
        return STOPPED, None
    if code == "exited" and status.isdigit():
        return FINISHED if status == "0" else FAILED, int(status)
    if result == "success":
        return STOPPED, None
    with suppress(KeyError):
        return FAILED, -signal.Signals[f"SIG{status}"].value
    return FAILED, None


def line(said: str) -> str:
    from harness_core import credential_text

    return HIDDEN if credential_text.find(said) else threads.one_line(said, 200)


def _printed(folder: Path) -> str:
    try:
        with open(folder / "out.log", "rb") as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - TAIL))
            text = log.read().decode(errors="replace")
    except OSError:
        return ""
    from harness_core import credential_text

    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
    lines = [one for one in text.splitlines() if one.strip()]
    last, text = "".join(lines[-1:]), "\n".join(lines)
    if any(one.end > len(text) - len(last) for one in credential_text.find(text)):
        return HIDDEN
    return line(last)


def _promised(path: str) -> str:
    if not path:
        return ""
    try:
        size = Path(path).expanduser().stat().st_size
    except OSError:
        return f"{path} is NOT there"
    return f"{path} is there, {size:,} bytes" if size else f"{path} is there, but EMPTY"


def _behind(folder: Path) -> str:
    with suppress(OSError):
        names = (folder / "left").read_text().split()
        return ", ".join(sorted({threads.one_line(name, 30) for name in names} - {"ps", "sed"})[:3])
    return ""


def settle(state: Path, now: float, asks: bool = True) -> int:
    still = _jobs(state, running=True)
    if not still:
        return 0
    old = asks and any(now - job["begun"] > FRESH_S and job["boot"] for job in still)
    alive = _alive(state) if old else None
    rows: list[tuple[Any, ...]] = []
    for job in still:
        folder = _folder(state, job["id"])
        at = now
        with suppress(OSError, ValueError):
            result, code, status, when, *extra = (folder / "ended").read_text().splitlines()
            at = float(when)
            how, number = _how(
                result,
                code,
                status,
                (folder / "stopped").exists(),
                stopping=extra == ["stopping"],
            )
            left = _behind(folder)
            how = LEFT if left and how == FINISHED else how
            more = ". ".join(filter(None, (_promised(job["promised"]), left and f"Left running: {left}")))
            waited = job["waited"] + (at - job["waits"] if job["waits"] else 0)
            rows.append((at, how, number, _printed(folder), more, waited, job["id"]))
            continue
        if alive is None or not job["boot"] or now - job["begun"] <= FRESH_S or job["id"] in alive:
            continue
        why = "the machine was restarted meanwhile" if job["boot"] != _boot() else ""
        rows.append((at, GONE, None, why, _promised(job["promised"]), 0.0, job["id"]))
    if rows:
        with writing(state, 5 if asks else HOOK_S) as db:
            db.execute(
                """UPDATE handed_jobs SET ended = value ->> 0, how = value ->> 1, code = value ->> 2,
                          said = value ->> 3, result = value ->> 4, waited = value ->> 5
                   FROM json_each(?) WHERE handed_jobs.id = value ->> 6 AND ended = 0""",
                (json.dumps(rows),),
            )
    return len(rows)


def _alive(state: Path) -> set[str] | None:
    prefix = _prefix(state)
    try:
        asked = _systemd("systemctl", "--user", "list-units", "--all", "--plain", "--no-legend", "--full", f"{prefix}*.service")
    except No:
        return None
    if asked.returncode:
        return None
    units = [line.split()[0] for line in asked.stdout.splitlines() if line.split()]
    return {unit.removeprefix(prefix).removesuffix(".service") for unit in units}


def stop(state: Path, id_: str) -> Row:
    folder = _folder(state, id_)
    with reading(state) as db:
        job = db.execute("SELECT boot FROM handed_jobs WHERE id = ? AND ended = 0", (id_,)).fetchone() if db else None
    if job is None:
        raise No("handed_not_running", "It does not run any more.")
    (stopped := folder / "stopped").touch(0o600)
    if job[0] and job[0] == _boot():
        with suppress(FileNotFoundError):
            invocation = (folder / "invocation").read_bytes()
            if re.fullmatch(rb"[0-9a-f]{32}\n", invocation):
                stopped.write_bytes(invocation)
    done = _systemd("systemctl", "--user", "stop", f"{_prefix(state)}{id_}.service", seconds=STOP_S + 15)
    if done.returncode:
        stopped.unlink(missing_ok=True)
        raise No("handed_not_stopped", f"It could not be stopped: {threads.one_line(done.stderr, 200)}")
    return {"ok": True, "id": id_}


def show(state: Path, id_: str, lines: int) -> Row:
    try:
        with open(_folder(state, id_) / "out.log", "rb") as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - 400 * lines))
            text = log.read().decode(errors="replace").splitlines()
    except FileNotFoundError:
        raise No("handed_no_output", "It has printed nothing, or it ended more than two days ago. Only how it ended is kept longer.") from None
    return {"ok": True, "id": id_, "lines": text[-lines:]}


def begins(state: Path, giver: Address, name: str, now: float) -> str:
    _remember(state, giver, now)
    id_ = token_hex(6)
    _tidy(state, now)
    neighbours.wakes_at(state, now + AGAIN_S)
    with writing(state) as db:
        if db.execute("SELECT 1 FROM handed_jobs WHERE name = ? AND ended = 0", (name,)).fetchone():
            raise No("handed_twice", f"Something called {name} is still out. Take another name, or end that one first.")
        db.execute(
            "INSERT INTO handed_jobs(id, giver, kind, name, boot, promised, begun) VALUES(?, ?, ?, ?, '', '', ?)",
            (id_, "\t".join(giver), COMMAND, name, now),
        )
        db.execute(
            "INSERT INTO handed_out(id, thread, kind, name, place, begun, longest, sure) VALUES(?, ?, ?, ?, '', ?, 0, ?)",
            (id_, giver[1], COMMAND, name, now, now),
        )
    return id_


def ends(state: Path, name: str, code: int, said: str, result: str, now: float) -> str:
    with writing(state) as db:
        ask = "SELECT id FROM handed_jobs WHERE ended = 0 AND boot = '' AND (name = ?1 OR id = ?1)"
        row = db.execute(ask, (name,)).fetchone()
        if not row:
            raise No("handed_not_out", f"Nothing called {name} is out on this machine.")
        db.execute(
            "UPDATE handed_jobs SET ended = ?, how = ?, code = ?, said = ?, result = ? WHERE id = ?",
            (now, FAILED if code else FINISHED, code, said, result, row[0]),
        )
    return str(row[0])


THERE: Final = 'exec "$HOME/.local/bin/harness" handed-there'
_WHY: Final = {
    2: "its harness is too old for this",
    126: "its harness can't be started by the user of this connection",
    127: "there is no harness there",
}
_NEVER: Final = re.compile(
    r"^ssh: (connect to|Could not resolve)|Permission denied \(|Host key verification failed",
    re.MULTILINE,
)


def tell(state: Path, ids: Collection[str]) -> Row:
    now = time.time()
    settle(state, now)
    rows = [{key: job[key] for key in _SAID} for job in _jobs(state) if job["id"] in ids]
    return {"ok": True, "machine": threads.machine(), "now": now, "jobs": rows}


def _message(state: Path, ask: Row) -> Row:
    from harness_core import kept_messages

    return kept_messages.take(state, ask)


def _of(module: str, what: str) -> Callable[[Path, Row], Row]:

    def does(state: Path, ask: Row) -> Row:
        return getattr(import_module(f"harness_core.{module}"), what)(state, ask)

    return does


DOES: Final[Mapping[str, Callable[[Path, Row], Row]]] = {
    "limits": limits_read.grant,
    "tell": lambda state, ask: tell(state, ask["ids"]),
    "begin": lambda state, ask: begin(state, ask, time.time()),
    "stop": lambda state, ask: stop(state, checked(ask["id"])),
    "show": lambda state, ask: show(state, checked(ask["id"]), int(ask["lines"])),
    "message": _message,
    "message-required": _message,
    "move-tell": _of("move", "tell"),
    "ticket": _of("ticket_starts", "heard"),
    "ticket-thread": _of("ticket_starts", "begins"),
    "ticket-thread-stop": _of("ticket_starts", "ends"),
    "reader-begins": _of("fresh_readers", "begins"),
    "reader-replacement": _of("fresh_readers", "begins"),
    "reader-stands": _of("fresh_readers", "stands"),
    "reader-ends": _of("fresh_readers", "ends"),
    "reader-waits": _of("fresh_readers", "tells"),
}


def there(config: paths.HarnessPaths, place: str, ask: Row) -> Row:
    if not place:
        return DOES[ask["do"]](config.state, ask)
    from harness_core import machines

    row = machines.load(config).get(place)
    if row is None:
        known = ", ".join(sorted(machines.load(config))) or "none"
        raise No("handed_no_machine", f"No machine is called {place} in host.toml. There are: {known}.")
    return exchange(row, place, ask)


def exchange(row: Mapping[str, Any], place: str, ask: Row) -> Row:
    from harness_core import machines

    reach = machines.reach(row)
    first = f"{THERE}\n" if reach.shell else ""
    try:
        done = subprocess.run(
            [*reach.reach, reach.shell or THERE],
            input=first + json.dumps(ask),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=ANSWER_S,
            start_new_session=True,
        )
    except subprocess.TimeoutExpired:
        raise Unknown("handed_no_answer", f"{place} did not answer in {ANSWER_S} s.") from None
    if why := _WHY.get(done.returncode):
        raise No("handed_not_there", f"Nothing was done on {place}: {why}.")
    try:
        said: Row = json.loads(done.stdout.replace("\0", "").strip().splitlines()[-1])
        if said["ok"]:
            return said
        refusal = str(said["said"])
    except ValueError, LookupError, TypeError:
        if done.returncode == 255 and _NEVER.search(done.stderr):
            raise No("handed_not_there", f"{place} can't be reached, so nothing was done there.") from None
        raise Unknown("handed_no_answer", f"The connection to {place} broke off without an answer.") from None
    raise (Unknown if said.get("unknown") else No)(str(said["code"]), f"{place}: {refusal}")


def fetch(config: paths.HarnessPaths, now: float) -> None:
    from harness_core.neighbours_list import plain_jobs

    state = config.state
    found = world(state, threads.machine(), now)
    where: dict[str, list[str]] = defaultdict(list)
    for one in found.out.values():
        if one.place and not one.over and not found.told(one.id) and not found.ended(one.id):
            where[one.place].append(one.id)
    rows: list[tuple[str, str, float, float, str]] = []
    lost: dict[str, str] = {}
    for place, ids in where.items():
        try:
            said = there(config, place, {"do": "tell", "ids": ids})
            jobs = {job["id"]: job for job in plain_jobs(said["jobs"])}
            machine, shift = str(said["machine"]) or place, time.time() - float(said["now"])
        except (HarnessError, ValueError, LookupError, TypeError) as exc:
            lost[place] = threads.one_line(getattr(exc, "said", "") or "no answer that can be read", 160)
            continue
        rows += [(id_, machine, shift, now, json.dumps(jobs.get(id_))) for id_ in ids]
    if where or found.unreached:
        with writing(state) as db:
            db.executemany("INSERT OR REPLACE INTO handed_home(id, machine, shift, at, said) VALUES(?, ?, ?, ?, ?)", rows)
            db.execute("DELETE FROM handed_unreached")
            db.executemany("INSERT INTO handed_unreached(place, at, why) VALUES(?, ?, ?)", [(place, now, why) for place, why in lost.items()])


def serve(argv: Sequence[str] = ()) -> int:
    said: Row
    try:
        ask = cast(Row, json.loads(sys.stdin.readline()))
        if ask["do"] not in DOES:
            raise No("handed_older", "Its harness is older and doesn't know this yet.")
        said = DOES[ask["do"]](paths.resolve().state, ask)
    except No as exc:
        said = {"ok": False, "code": exc.code, "said": exc.said, "unknown": isinstance(exc, Unknown)}
    except (OSError, sqlite3.Error, HarnessError, ValueError, LookupError) as exc:
        name = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        said = {"ok": False, "code": "handed_failed", "said": f"It failed there ({name}).", "unknown": True}
    print(json.dumps(said))
    return 0


def _has_target(db: sqlite3.Connection) -> bool:
    return any(row[1] == "target" for row in db.execute("PRAGMA table_info(handed_out)"))


def targets(state: Path, ids: Collection[str]) -> dict[str, str]:
    if not ids:
        return {}
    with reading(state) as db:
        if db is None or not _has_target(db):
            return {}
        query = """SELECT id, target FROM handed_out
                   WHERE target IS NOT NULL AND id IN (SELECT value FROM json_each(?))"""
        return dict(db.execute(query, (json.dumps(list(ids)),)))


def hand_out(
    config: paths.HarnessPaths,
    mine: Address,
    name: str,
    command: str,
    now: float,
    *,
    place: str = "",
    folder: str = "",
    longest: float = LIMIT_S,
    promised: str = "",
    by: float = 0,
    counts: str = "",
    full_speed: bool = False,
) -> Row:
    _remember(config.state, mine, now)
    id_ = token_hex(6)
    neighbours.wakes_at(config.state, now + min(by + 1 if by else AGAIN_S, AGAIN_S))
    with writing(config.state) as db:
        if not _has_target(db):
            db.execute("ALTER TABLE handed_out ADD COLUMN target TEXT")
        db.execute(
            """INSERT INTO handed_out(id, thread, kind, name, place, begun, longest, by, folder, target)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                id_,
                mine[1],
                COMMAND,
                name,
                place,
                now,
                longest,
                by,
                counts,
                folder if counts else None,
            ),
        )
    ask = {
        **{"do": "begin", "id": id_, "giver": "\t".join(mine), "name": name},
        **{"command": command, "folder": folder, "longest": longest},
        **{"promised": promised, "full_speed": full_speed},
    }
    try:
        said = there(config, place, ask)
        with writing(config.state) as db:
            db.execute("UPDATE handed_out SET sure = ? WHERE id = ?", (time.time(), id_))
        return said
    except Unknown:
        raise
    except BaseException:
        with writing(config.state) as db:
            db.execute("DELETE FROM handed_out WHERE id = ?", (id_,))
        raise


HEAD: Final = "What you handed out has come back:"
_ALL: Final = "Read the last day's job details with `harness handed --recent`."


def ended(job: Job, world_: World) -> str:
    place = one.place if (one := world_.out.get(job.id)) else world_.names.get(job.machine, "another machine")
    where = f" on {place}" if place and job.machine != world_.here else ""
    code = ""
    if job.code:
        code = f" (exit {job.code})" if job.code > 0 else f" (signal {-job.code})"
    last = f" {job.said}." if job.how == GONE and job.said else ""
    if job.said and not last:
        last = f" Its last line {job.said}." if job.said == HIDDEN else f' Its last line: "{job.said}".'
    result = f" {job.result}." if job.result else ""
    seconds = max(0.0, job.ended - job.begun)
    took = f"{seconds:.0f} s" if seconds < 90 else since(seconds)
    if job.waited >= 60:
        took += f" ({since(job.waited)} of it waiting for room)"
    more = f" More: `harness handed show {job.id[:6]}`." if job.how != FINISHED else ""
    return f"{job.name}{where} {HOW[job.how]}{code} after {took} [{job.id[:6]}].{last}{result}{more}"


class News(NamedTuple):
    ids: list[str]
    text: str
    waits: bool = False


def _back(found: World, mine: Address, now: float, *, at_step: bool = False) -> tuple[list[News], float]:
    lines: list[News] = []
    before: list[tuple[float, str, str]] = []
    for job in found.news(mine):
        if not found.told(job.id) or (at_step and found.now(job.giver) == mine):
            owner = found.owner(job)
            why = ""
            if owner != mine:
                name = desk.unit_of(found.board.titles.get(owner, (owner[1], 0))[0])
                why = f"{name} handed this out and cannot hear the result. "
            lines.append(News([job.id], why + ended(job, found)))
        elif now - job.when < OLD_S and found.now(job.giver) != mine and not found.has_read("notice:" + job.id, mine):
            before.append((job.when, job.id, job.name))
    more, wait = _open(found, mine, now)
    lines += [News([key], text) for key, text in more if not found.has_read(key, mine)]
    if before:
        before.sort(reverse=True)
        names = ", ".join(dict.fromkeys(name for _, _, name in before[: 2 * SHOWN]))
        last, all_ = (
            since(now - before[0][0]),
            ["notice:" + id_ for _, id_, _ in before],
        )
        lines.append(
            News(
                all_,
                f"{len(before)} ended earlier, the last one {last} ago, and that went to whoever led until now: {names}. `harness handed --recent` shows how.",
                True,
            )
        )
    return lines, wait


def _open(found: World, mine: Address, now: float) -> tuple[list[tuple[str, str]], float]:
    lines: list[tuple[str, str]] = []
    waits: list[float] = []
    where: dict[str, list[str]] = defaultdict(list)
    at = {name: id_ for id_, name in found.names.items()}
    heard: dict[str, float] = defaultdict(float)
    for one in sorted(found.out.values(), key=lambda one: one.begun):
        if found.giver(one) != mine or one.over or found.told(one.id) or found.ended(one.id):
            continue
        if one.place:
            where[one.place].append(one.name)
            heard[one.place] = max(heard[one.place], one.sure or one.begun)
        job, place = found.jobs.get(one.id), f" on {one.place}" if one.place else ""
        if job and job.waits:
            if now - (one.begun + job.waits - job.begun) >= AGAIN_S:
                lines.append((f"room:{one.id}", f"{one.name}{place} {stands(one, found, now)} [{one.id[:6]}]."))
            continue
        left = one.begun + one.by + (job.waited if job else 0) - now
        if one.by and left > 0:
            waits.append(left)
        elif one.by:
            lines.append((f"late:{one.id}", f"{one.name}{place} should have been through after {since(one.by)}: {stands(one, found, now)} [{one.id[:6]}]."))
    for who in _away(found).get(mine, ()):
        title, _ = found.board.titles.get(who, (who[1], 0))
        where[found.names[who[0]]].append(desk.unit_of(title))
    for place, names in where.items():
        machine = at.get(place, place)
        last = max(heard[place], found.heard.get(machine, 0.0))
        tried, why = max(found.unreached.get(place, (0.0, "")), found.lost.get(machine, (0.0, "")))
        if not last or tried - last <= LOST_S:
            continue
        told = [key for key in found.read if key.startswith(f"lost:{place}:") and found.has_read(key, mine)]
        if not any(abs(float(key.rpartition(":")[2]) - last) < 2 * FRESH_S for key in told):
            lines.append(
                (
                    f"lost:{place}:{round(last)}",
                    f"Nobody knows how these stand: {', '.join(names[:SHOWN])}. {place} was last heard {since(now - last)} ago ({why.rstrip('.')}).",
                )
            )
    return lines, min(waits, default=0.0)


def _away(found: World) -> dict[Address, list[Address]]:
    away: dict[Address, list[Address]] = defaultdict(list)
    for who, state in found.board.states.items():
        if who[0] != found.here and who[0] in found.names and state in desk.WORKS:
            if lead := who_hears.leads(found.board, who):
                away[lead].append(who)
    return away


def _step(found: World, mine: Address, now: float, room: int) -> tuple[list[News], int, list[str]]:
    found.board.states[mine] = "running"
    found.board.done.discard(mine)
    news, _ = _back(found, mine, now, at_step=True)
    left, ids, shown = room - len(HEAD) - 60, list[str](), 0
    for one in news[:SHOWN]:
        if len(one.text) + 2 >= left:
            break
        left -= len(one.text) + 3
        ids += one.ids
        shown += 1
    return news, shown, ids


def between(state: Path, thread: str, now: float, room: int) -> str:
    if not (here := threads.machine()):
        return ""
    with suppress(sqlite3.Error):
        settle(state, now, asks=False)
    if room <= len(HEAD) + 62:
        return ""
    found, mine = glimpse(state, here, now), (here, thread)
    if here not in found.board.machines and found.jobs and who_hears.may_lead(found.board, mine):
        who_hears.fresh(found.board)
    news, shown, ids = _step(found, mine, now, room)
    if not ids:
        return ""
    seen(state, ids, now, thread, HOOK_S, reads=True)
    said = [f"- {one.text}" for one in news[:shown]]
    if more := len(news) - shown:
        said.append(f"{more} more: `harness handed`.")
    return "\n".join([HEAD, *said, said_once.once(_ALL)])


_BEGINS: Final = f"{who_hears.OURS} What you handed out"
WAKES: Final = f"{_BEGINS} has come back:"


def _settles(state: Path, here: str, now: float) -> list[float]:
    from harness_core import kept_messages

    going: dict[str, dict[str, float]] = defaultdict(dict)
    with reading(state) as db:
        ask = f"SELECT thread, substr(id, {len(_GOES) + 1}), at FROM handed_read WHERE id GLOB '{_GOES}*'"
        for thread, id_, at in db.execute(ask) if db else ():
            going[thread][id_] = at
    waits: list[float] = []
    for thread, sent in going.items():
        inbox = kept_messages.direct(here, thread, min(sent.values()) - desk.NEAR_S)
        texts = "\n".join(text for _, text, _ in inbox if text.startswith(_BEGINS))
        came_ = sent.keys() & {*re.findall(r"(?m)^\[handed:([a-f0-9]{12})\] ", texts)}
        seen(state, came_, now, thread)
        left = {id_: at + AGAIN_S - now for id_, at in sent.items() if id_ not in came_}
        _unsent(state, [id_ for id_, wait in left.items() if wait <= 0])
        waits += [wait for wait in left.values() if wait > 0]
    return waits


def _unsent(state: Path, ids: Collection[str]) -> None:
    if ids:
        with writing(state) as db:
            db.execute(_UNSENT, (json.dumps([*ids]),))


def tells(state: Path, now: float) -> float:
    if not (here := threads.machine()):
        return 0
    found = world(state, here, now)
    _keeps(state, found)
    _counts(state, found, now)
    leads, waits = _leads(found, now)
    if leads:
        files.ensure_private_dir(store(state).parent, base=state)
        with files.exclusive_lock(store(state).parent / "tells.lock", timeout_s=0):
            going = _settles(state, here, now)
            found = world(state, here, now)
            if who_hears.fresh(found.board):
                leads, waits = _leads(found, now)
                waits += going + _wake(state, found, leads, now)
            else:
                waits.append(AGAIN_S)
    waits += [AGAIN_S] * bool(still_out(state, now - OLD_S))
    return now + min(waits) if waits else 0


def _keeps(state: Path, found: World) -> None:
    rows: list[tuple[str, str, float, float, str]] = []
    for one in found.out.values():
        job = found.jobs.get(one.id)
        if one.place and one.id not in found.kept and job and job.ended:
            said = {key: getattr(job, key) for key in _SAID}
            said["giver"] = "\t".join(job.giver)
            rows.append((one.id, job.machine, job.when - job.ended, job.when, json.dumps(said)))
    if rows:
        with writing(state) as db:
            db.execute(
                """INSERT OR REPLACE INTO handed_home(id, machine, shift, at, said)
                   SELECT value ->> 0, value ->> 1, value ->> 2, value ->> 3, value ->> 4 FROM json_each(?)""",
                (json.dumps(rows),),
            )


def _counts(state: Path, found: World, now: float) -> None:
    new = {
        one.id: (one, job) for one in found.out.values() if one.folder and f"took:{one.id}" not in found.noted and (job := found.jobs.get(one.id)) and job.ended
    }
    if not new:
        return
    from harness_core import radar, usual

    config = paths.resolve()
    with writing(state) as db:
        add = "INSERT OR IGNORE INTO handed_read(id, thread, at) VALUES(?, '', ?)"
        # harness: allow-loop-io what has ended since the last look, a few at most
        mine = [id_ for id_ in new if db.execute(add, (f"took:{id_}", now)).rowcount]
    for one, job in (new[id_] for id_ in mine):
        took = job.ended - job.begun - job.waited
        actor = radar.current_actor({"T3CODE_THREAD_ID": one.thread})
        usual.took(config, Path(one.folder), actor, PART, one.name, took, finished=job.how == FINISHED)


def project(config: paths.HarnessPaths, folder: Path) -> Path:
    from harness_core import radar

    try:
        origin = radar.canonical_workspace(radar.resolve_workspace(folder))
        if origin == folder and folder != Path.cwd() and not radar.is_workspace(origin):
            return radar.canonical_workspace(radar.resolve_workspace(Path.cwd()))
        return origin
    except HarnessError, OSError:
        return folder


def usually(config: paths.HarnessPaths, folder: Path, name: str) -> tuple[float, str]:
    from harness_core import usual

    if not (found := usual.usual(PART, name, workspace=folder, config=config)):
        return 0, ""
    return math.ceil(max(1.5 * found.most, found.most + 60) / 60) * 60.0, usual.words(found)


def _leads(found: World, now: float) -> tuple[list[Address], list[float]]:
    leads = [found.giver(one) for one in found.out.values() if not one.over and not found.told(one.id) and one.begun + one.longest > now - OLD_S]
    waits: list[float] = []
    for job in found.jobs.values():
        if job.ended and not found.told(job.id) and now - job.when < OLD_S:
            lead = found.giver(job)
            leads.append(lead)
            if found.board.states.get(lead) == "failed":
                since = max(job.when, found.board.last.get(lead, 0))
                if since + who_hears.HOUR_S > now:
                    waits.append(since + who_hears.HOUR_S - now + 1)
    away = [lead for lead in _away(found) if lead[0] == found.here]
    waits += [AGAIN_S] * bool(away)
    return sorted({lead for lead in (*leads, *away) if lead[0] == found.here}), waits


def _wake(state: Path, found: World, leads: Collection[Address], now: float) -> list[float]:
    waits: list[float] = []
    ready = [lead for lead in leads if who_hears.reach(found.board, lead, returning=True).how == who_hears.WAKE]
    models = who_hears.selections([thread for _, thread in ready], auto_settled=True) if ready else None
    for lead in ready:
        if models is not None and lead[1] not in models:
            waits.append(AGAIN_S)
            continue
        news, soon = _back(found, lead, now)
        returning = lead in found.board.done
        if returning:
            news = [
                line
                for line in news
                if not line.waits and (job := found.jobs.get(line.ids[0])) and job.ended and found.now(job.giver) == lead and now - job.when < OLD_S
            ]
        if soon:
            waits.append(soon + 1)
        if all(one.waits for one in news):
            continue
        if (wait := who_hears.woken(state, lead) + TOGETHER_S - now) > 0:
            waits.append(min(wait, TOGETHER_S) + 1)
            continue
        ends = [one.ids[0] for one in news[:SHOWN] if one.ids[0] in found.jobs]
        lines = {f"handed:{(id_ := one.ids[0])}": f"[handed:{id_}] " * (id_ in ends) + one.text for one in news[:SHOWN]}
        seen(state, (), now, lead[1], goes=ends)
        sent = who_hears.wake(
            state,
            found.board,
            lead,
            lines,
            now,
            WAKES,
            returning=returning,
            check_reply=bool(ends),
            models=models,
        )
        if sent:
            seen(
                state,
                [id_ for one in news[:SHOWN] for id_ in one.ids],
                now,
                lead[1],
            )
            if len(news) > SHOWN:
                waits.append(TOGETHER_S + 1)
        else:
            if sent is False:
                _unsent(state, ends)
            waits.append(AGAIN_S)
    return waits


def at_look(state: Path) -> None:
    from harness_core import kept_messages, stopped

    now, due = time.time(), set[float]()
    for does in (stopped.tells, tells, kept_messages.at_look):
        try:
            due.add(does(state, now))
        except OSError, ValueError, LookupError, sqlite3.Error, HarnessError:
            due.add(now + TOGETHER_S)
    with suppress(OSError, ValueError, LookupError, sqlite3.Error, HarnessError):
        neighbours.wakes_at(state, min(due - {0}, default=now + OLD_S))
        _tidy(state, now)


def came() -> None:
    config = paths.resolve()
    state, now = config.state, time.time()
    settle(state, now)
    fetch(config, now)
    at_look(state)
    if neighbours.switched_on() and neighbours.wants(state, str(Path.home()), now):
        from harness_core.neighbours_look import reader

        reader()


def stands(one: Out, found: World, now: float) -> str:
    job, name = found.jobs.get(one.id), one.place or "this machine"
    for_ = since(max(0.0, now - one.begun))
    if not job and one.id in found.none:
        return f"it never began, or is long gone. {name} knows nothing of it"
    heard = max(found.heard.get(job.machine, 0.0) if job else 0.0, one.sure)
    if not heard:
        return f"out for {for_}. Nobody knows whether it began"
    if now - heard > SILENT_S:
        return f"nobody knows. {name} was last heard {since(now - heard)} ago, and then it was running"
    lately = f" as of {since(now - heard)} ago" if now - heard >= FRESH_S else ""
    if job and job.waits:
        waits = since(max(0.0, now - one.begun - (job.waits - job.begun)))
        return f"has waited for room for {waits} and does not run yet{lately}: {job.why}"
    return f"running for {for_}{lately}"


class Observation(NamedTuple):
    stands: str
    observed_at: float | None
    age_s: float | None


def elapsed(seconds: float) -> str:
    minutes, rest = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return " ".join(f"{n} {unit}" for n, unit in ((hours, "h"), (minutes, "min"), (rest, "s")) if n) or "0 s"


def _observed(one: Out, found: World, now: float) -> Observation:
    job = found.jobs.get(one.id)
    at = found.observed.get(one.id)
    if at is None or found.unreached.get(one.place, (0, ""))[0] > at:
        found.complete = False
    if at is None and not one.sure:
        return Observation(f"out for {elapsed(now - one.begun)}. Nobody knows whether it began", None, None)
    at = one.sure if at is None else at
    age = max(0.0, now - at)
    ago = f"{elapsed(age)} ago"
    if not job:
        what = f"no record when checked {ago}" if one.id in found.none else f"start acknowledged {ago}"
        return Observation(f"{what}. No result yet", at, age)
    if job.waits:
        waited = elapsed(at - (job.waits + job.when))
        what = f"last seen waiting for room {ago} ({waited} waiting): {job.why}"
    else:
        what = f"last seen running {ago}, {elapsed(at - one.begun)} after handoff"
    return Observation(what, at, age)


def listed(state: Path, mine: Address, now: float) -> tuple[list[tuple[Out, Observation]], list[Job], World]:
    settle(state, now)
    found = world(state, mine[0], now, listing=True)
    back = [job for job in found.jobs.values() if job.ended and (found.giver(job) == mine or found.has_read(job.id, mine))]
    back.sort(key=lambda job: -job.when)
    ids = {job.id for job in back}
    still = [one for one in found.out.values() if found.giver(one) == mine and one.id not in ids and not one.over and not found.told(one.id)]
    still.sort(key=lambda one: one.begun)
    return [(one, _observed(one, found, now)) for one in still], back, found


def pick(state: Path, mine: Address, name: str, now: float, *, showing: bool = False) -> tuple[str, str]:
    _, back, found = listed(state, mine, now)
    fits = [one for one in found.out.values() if found.owner(one) == mine and (one.name == name or one.id.startswith(name))]
    if showing and not fits:
        for job in back:
            if job.name == name or job.id.startswith(name):
                if job.id in found.out:
                    return job.id, found.out[job.id].place
                if job.machine == mine[0]:
                    return job.id, ""
                if place := found.names.get(job.machine):
                    return job.id, place
                raise No(
                    "handed_no_machine",
                    "The result is here, but this machine has no route to its output.",
                )
    if not fits:
        raise No("handed_unknown", f"You have handed out nothing called {name}. `harness handed` shows what there is.")
    one = max(fits, key=lambda one: one.begun)
    return one.id, one.place


def forget(state: Path, mine: Address, name: str, now: float) -> str:
    id_, _ = pick(state, mine, name, now)
    with writing(state) as db:
        db.execute("UPDATE handed_out SET over = ? WHERE id = ?", (now, id_))
        db.execute("INSERT OR IGNORE INTO handed_read(id, thread, at) VALUES(?, ?, ?)", (id_, mine[1], now))
    return id_


def turn_over(state: Path, now: float) -> None:
    if neighbours.wants(state, str(Path.home()), now):
        neighbours.begin()


def hook() -> None:
    from harness_core import unsaid, waiting

    event, state = sys.argv[2], Path(sys.argv[3]).parent
    payload: Row = {}
    with suppress(ValueError, RecursionError):
        said: object = json.load(sys.stdin.buffer)
        payload = cast(Row, said) if isinstance(said, dict) else {}
    me = os.environ.get("T3CODE_THREAD_ID", "")
    inside = waiting._helper(payload)  # pyright: ignore[reportPrivateUsage]
    if event in EVENTS and me and not inside and neighbours.switched_on():
        with unsaid.noted("turn ended"):
            turn_over(state, time.time())
    if sys.argv[4:] == ["acp"]:
        print("{}")
