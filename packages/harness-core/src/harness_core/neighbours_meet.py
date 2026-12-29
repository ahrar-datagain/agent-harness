"""The exchange of the list with the other machines.

Two machines that meet give each other every part of which the other has an older number or none, also those of third
machines. So nobody has to be there all the time, and no clock decides what is newer. Times travel as the seconds since
then. What comes in goes through the one door in `neighbours_list`.

What it costs is bounded for each machine, however many others there are: whoever is visited says how long it is to be
left alone, for all its visitors together."""

import os
import resource
import select
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import zlib
from collections.abc import Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from secrets import token_hex
from typing import IO, Any, Final, cast

from harness_core import (
    files,
    machine_sample,
    migration_view,
    neighbours,
    paths,
    threads,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.neighbours_list import (
    DOOR,
    LARGEST,
    REPOSITORY,
    Asked,
    compare,
    door_of,
    doors,
    files_beside,
    greeting,
    keep,
    packed,
    renews,
    take_in,
    text,
    unpacked,
    woke,
)
from harness_core.stays import LOOKS_S, exchanged, touched

VERSION: Final = 1
PAUSE: Final = 20
LINES: Final = 50
ALONE: Final = 100
"""The pause after some work, as a multiple of the processor time that it took. The first holds for looking and asking
others, the second for asking Git whose lines clash, the third for comparing and for answering, each by itself. That is at
most 9 % of one processor for all of it, as long as a look takes no more than three seconds and Git no more than one: they
never rest for more than a minute."""
STALE_S: Final = 60
"""What this machine says of itself is read again if it is older than this when another one asks."""
RARELY_S: Final = 600
"""Longest rest requested by a peer. Also the interval for inactive repository work."""
_REFRESH: Final = machine_sample.STALE - 3 * machine_sample.PERIOD
"""Allow a minute each for sampling, rebuilding the offer and the next ordinary look."""
ONCE_MORE_S: Final = 30
AGAIN_S: Final = 300
"""How long a machine is left alone that did not answer: at first shortly, then twice as long each time, up to this."""
HURRY: Final = "hurry"
OPEN_S: Final = 120
"""How long the other end waits for the next meeting before it ends by itself."""
LIFE_S: Final = 600
"""How long a process stays that works in the background. A new harness comes to something only with a new one."""
LIMIT_S: Final = 120
ANSWER_S: Final = 40.0
FORGET_S: Final = 30 * 86_400
ERRORS: Final = (
    HarnessError,
    OSError,
    ValueError,
    KeyError,
    subprocess.SubprocessError,
)
_COMMAND: Final = 'exec "$HOME/.local/bin/harness" neighbours'
_TWICE: Final = "it has the same T3 ID as"


def cpu() -> float:
    used = [
        resource.getrusage(who)
        for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)
    ]
    return sum(one.ru_utime + one.ru_stime for one in used)


def quietly(limit: int) -> None:
    """For a process that nobody waits for: last in line, never for long, and with no Git but the one it looks at."""
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(limit)
    os.nice(19)
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        del os.environ[name]


class _Gone(Exception):
    """There is nothing to be had from the other end. The text says why, in a few plain words."""

    def __init__(self, why: str, id_: str = "") -> None:
        super().__init__(why)
        self.id = id_


class _Silent(_Gone):
    """Nothing came. How the other end has ended may say why."""


class _Myself(Exception):
    """The other end is this machine itself."""


def _send(stream: IO[bytes], said: Row) -> None:
    raw = zlib.compress(text(said).encode())
    stream.write(len(raw).to_bytes(4) + raw)
    stream.flush()


def _receive(stream: IO[bytes], head: bytes = b"") -> Row:
    head = head or stream.read(4)
    size = int.from_bytes(head)
    if len(head) < 4 or size > LARGEST or len(raw := stream.read(size)) < size:
        raise _Silent("no answer")
    try:
        said = unpacked(raw)
    except ValueError, zlib.error:
        raise _Gone("no answer that can be read") from None
    if not isinstance(said, dict):
        raise _Gone("no answer that can be read")
    return cast(Row, said)


def _here(db: Any) -> str:
    kept = migration_view.kept(db, "here").get("here", {})
    return kept.get("id") or threads.machine()


def my_name(db: Any) -> str:
    """The name of this machine in the settings of the others, or what it calls itself until somebody has said it."""
    known: str = migration_view.kept(db, "called").get("called", "")
    return known or socket.gethostname()


def _called(db: Any, name: str, sure: bool) -> None:
    """Remember that name. The first one stays, unless this machine has just met itself under another."""
    if name and (sure or not migration_view.kept(db, "called")):
        name = threads.one_line(name, 60)
        keep(db, time.time(), called=name)
        db.execute("UPDATE machines SET name = ? WHERE id = ?", (name, _here(db)))


def _comes_from(db: Any, id_: str, now: float) -> None:
    """Remember the address from which this machine calls here. It can be another one than the settings of ssh here name. Two
    behind one router call from the same one, so then it says nothing of either."""
    known = migration_view.kept(db, "comes_from").get("comes_from", {})
    address = os.environ.get("SSH_CONNECTION", "").partition(" ")[0]
    if address and known.get(address) not in (id_, ""):
        keep(db, now, comes_from={**known, address: "" if address in known else id_})


def _have(db: Any, now: float) -> Row:
    """Which parts are here, by the number of each, and who this is. Every meeting begins with it, on both sides."""
    here, gaps = _here(db), dict[str, dict[str, int]]()
    renews(db, here)
    has: dict[str, Row] = {
        id_: {"name": name, "heard": now - heard, "parts": {}}
        for id_, name, heard in db.execute("SELECT id, name, heard FROM machines")
    }
    for machine, name, number in db.execute("SELECT machine, name, number FROM parts"):
        if machine in has:
            has[machine]["parts"][name] = number
    for machine, name, _, door in doors(db):
        if machine in has and machine != here and door < DOOR:
            gaps.setdefault(machine, {})[name] = door
    return {
        "v": VERSION,
        "id": here,
        "name": my_name(db),
        "machines": has,
        "gaps": gaps,
    }


def _goes_on(db: Any, theirs: Row, here: str, now: float) -> None:
    """If this list was lost here once, the others still know which numbers it has given, and would not believe a lower
    one. So what this machine says goes on from there. A repository that it does not speak of any more has nobody.

    Until somebody has looked here again, it can say nothing of itself, and the others keep what they know."""
    if not migration_view.kept(db, "mark"):
        return
    given: dict[str, int] = theirs["machines"].get(here, {}).get("parts", {})
    empty = packed({}, now)
    db.executemany(
        """INSERT INTO parts(machine, name, number, at, said) SELECT ?1, ?2, ?3 + 1, ?4, ?5
            WHERE ?6 OR EXISTS(SELECT 1 FROM parts WHERE machine = ?1 AND name = ?2)
           ON CONFLICT(machine, name) DO UPDATE SET number = ?3 + 1 WHERE number < ?3""",
        [
            (here, name, number, now, empty, name.startswith(REPOSITORY))
            for name, number in given.items()
        ],
    )


def _lacks(db: Any, theirs: Row, now: float) -> list[list[Any]]:
    """The parts here of which the other one has an older number or none, or the same one with a gap that is none here."""
    has, gaps = theirs["machines"], theirs.get("gaps", {})
    rows = db.execute("SELECT machine, name, number, at, said FROM parts").fetchall()
    return [
        [machine, name, number, now - at, said.hex()]
        for machine, name, number, at, said in rows
        if machine != theirs["id"]
        for known in [has.get(machine, {}).get("parts", {}).get(name, 0)]
        if number > known
        or number == known
        and name in (gap := gaps.get(machine, {}))
        and door_of(said) > gap[name]
    ]


def _after(theirs: Row, rows: Sequence[Sequence[Any]]) -> Row:
    """What the other one has once it has got these parts as well."""
    has = {id_: dict(about["parts"]) for id_, about in theirs["machines"].items()}
    for machine, name, number, *_ in rows:
        has.setdefault(machine, {})[name] = number
    parts = {id_: {"parts": of} for id_, of in has.items()}
    return {"id": theirs["id"], "machines": parts}


def _take(db: Any, theirs: Row, rows: object, here: str, now: float) -> bool:
    """Keep what is newer. What this machine says itself nobody else knows better. True if there was anything. Here a machine
    has the name that it has in the settings here, whatever it says itself."""
    known = dict(db.execute("SELECT id, heard FROM machines"))
    ask = "SELECT id, name FROM lines WHERE id <> '' AND instr(problem, ?) = 0"
    names = dict(db.execute(ask, (_TWICE,)))
    met = {theirs["id"]: {"name": theirs["name"], "heard": 0.0}}
    heard = [
        (id_, names.get(id_) or about["name"], now, when)
        for id_, about in {**theirs["machines"], **met}.items()
        for when in [now - about["heard"]]
        if id_ != here and when > max(known.get(id_, 0.0), now - FORGET_S)
    ]
    woke(db, {id_: when for id_, _, _, when in heard}, now)
    db.executemany(
        "INSERT INTO machines(id, name, first, heard) VALUES(?1, ?2, ?3, ?4) ON CONFLICT(id) DO UPDATE SET name = ?2, heard = ?4",
        heard,
    )
    new = take_in(db, rows, theirs["id"], here, now)
    old = "SELECT id FROM machines WHERE heard < ?1 AND id <> ?2"
    db.execute(f"DELETE FROM parts WHERE machine IN ({old})", (now - FORGET_S, here))
    db.execute(f"DELETE FROM machines WHERE id IN ({old})", (now - FORGET_S, here))
    return new


def _why(code: int | None) -> str:
    """What the end of the line means where no answer came."""
    return {
        2: "its harness is too old, so its threads are missing here",
        126: "its harness cannot be started by the user of this connection",
        127: "no harness there",
        255: "no connection",
    }.get(code or 0, f"its harness broke off ({code})" if code and code > 0 else "")


class _Line:
    """The way to one machine. It stays open from one meeting to the next: to sign in and to begin there takes far longer
    than to meet."""

    def __init__(self, row: Mapping[str, Any]) -> None:
        from harness_core import machines

        there = machines.reach(row)
        self.proc = subprocess.Popen(
            [*there.reach, there.shell or _COMMAND],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.first = f"{_COMMAND}\n".encode() if there.shell else b""

    def _stop(self) -> None:
        with suppress(ProcessLookupError):
            os.killpg(self.proc.pid, signal.SIGKILL)

    def close(self) -> None:
        """Without anything more to read the other end is done. `why` says how it ended, if it did so by itself."""
        assert self.proc.stdin and self.proc.stdout
        with suppress(OSError):
            self.proc.stdin.close()
        with suppress(subprocess.TimeoutExpired):
            self.proc.wait(2)
        self._stop()
        self.proc.wait()
        self.proc.stdout.close()

    def meet(self, state: Path, name: str, token: str) -> tuple[Row, bool]:
        """Give this machine what it lacks and take what is lacking here. Returns who it is and how long it is to be left
        alone, and whether there was anything new. With a `problem` it could still say what it has, but not keep what it was
        given."""
        source, sink = self.proc.stdout, self.proc.stdin
        assert source and sink
        late = threading.Timer(ANSWER_S, self._stop)
        late.start()
        try:
            with neighbours.writing(state) as db:
                mine = _have(db, time.time())
            sink.write(self.first)
            self.first = b""
            _send(sink, {**mine, "you": name, "token": token})
            said = _receive(source)
            theirs = _met(said, mine["id"])
            with neighbours.writing(state) as db:
                now, id_ = time.time(), theirs["id"]
                _only_once(db, name, id_)
                line = name, now, ANSWER_S, "", "", id_
                db.execute(
                    "INSERT OR REPLACE INTO lines(name, tried, rest, sent, problem, id) VALUES(?, ?, ?, ?, ?, ?)",
                    line,
                )
                _goes_on(db, theirs, mine["id"], now)
                lacks = _lacks(db, theirs, now)
                new = _take(db, theirs, said.get("rows"), mine["id"], now)
            _send(sink, {"rows": lacks})
            done = _receive(source)
            if done.get("rows"):
                with neighbours.writing(state) as db:
                    now = time.time()
                    new |= _take(db, theirs, done["rows"], mine["id"], now)
            rest = min(max(0.0, float(done.get("rest", 0))), RARELY_S)
            problem = threads.one_line(done.get("refused"))
            return {"id": id_, "rest": rest, "problem": problem}, new
        finally:
            late.cancel()


def _met(said: Row, here: str) -> Row:
    """Who the other end is, if it is somebody to talk to."""
    if said.get("v") != VERSION:
        raise _Gone("another version of the harness")
    if refused := said.get("refused"):
        raise _Gone(threads.one_line(refused))
    try:
        theirs = greeting(said)
    except ValueError:
        raise _Gone("no answer that can be read") from None
    if not theirs["id"]:
        raise _Gone("no T3 there, so it has no threads")
    if theirs["id"] == here:
        if said.get("same") is True:
            raise _Myself
        raise _Gone(f"{_TWICE} this machine, so its threads are missing here")
    return theirs


def _only_once(db: Any, name: str, id_: str) -> None:
    """A disk that was copied brings T3's ID along. Then nobody could tell the threads of the two apart."""
    ask = "SELECT name FROM lines WHERE id = ? AND name <> ? AND instr(problem, ?) = 0"
    if other := db.execute(ask, (id_, name, _TWICE)).fetchone():
        why = f"{_TWICE} {other[0]}, so its threads are missing here"
        raise _Gone(why, id_)


def cannot(db: Any, name: str, why: str) -> None:
    """Say why this machine meets nobody, where the machines stand that were not reached."""
    line = name, time.time(), 0, "", why, ""
    db.execute(
        "INSERT OR REPLACE INTO lines(name, tried, rest, sent, problem, id) VALUES(?, ?, ?, ?, ?, ?)",
        line,
    )


def second(state: Path) -> bool:
    """Whether this is only another state folder on a machine that has its own, as somebody makes one to try something. The T3 is
    the same, and so all others would take its word for that of this machine: it says that threads rest which only wait, and it
    wakes them with what they have read long ago. So only the usual one speaks, as long as it is in use. The usual one is that
    of whoever this process runs as, also if somebody has given it another home."""
    usual = paths.resolve({}).state
    if usual == state or not (me := threads.machine()):
        return False
    with suppress(*neighbours.broken()):
        file = neighbours.store(usual)
        logs = [one for one in (file, file.with_name(f"{file.name}-wal")) if one.exists()]  # fmt: skip
        if logs and time.time() - max(one.stat().st_mtime for one in logs) < neighbours.HEARS_S:  # fmt: skip
            with neighbours.opened(usual) as db:
                return bool(db) and _here(db) == me
    return False


def _others(config: paths.HarnessPaths) -> dict[str, Mapping[str, Any]] | None:
    """The machines that this one may ask. With wrong settings nobody knows them, and that is said.

    All machines can have the same settings, so one that knows its own name leaves it out."""
    from harness_core import machines

    with neighbours.writing(config.state) as db:
        me = migration_view.kept(db, "called").get("called", "")
        try:
            rows = machines.load(config)
        except HarnessError as exc:
            cannot(db, "host.toml", exc.code)
            return None
    return {name: row for name, row in rows.items() if name != me}


def _lines(db: Any) -> dict[str, list[Any]]:
    asked = "SELECT name, tried, rest, sent, problem, id FROM lines"
    return {name: rest for name, *rest in db.execute(asked)}


def _due(line: Sequence[Any] | None, news: str, now: float, hurry: float = 0) -> float:
    """In how many seconds a machine is to be met. Infinite where nothing calls for it now. What was said in a `hurry` since the last
    visit doesn't wait until the other one has rested: that is a few dozen visits a day more. After a failure the second try is
    waited for: it may only have been busy, and nobody may work here afterwards. A quiet machine is asked before its readings
    are too old, but only at a look that comes anyway, and never before it wants to be met again."""
    if not line:
        return 0.0
    tried, rest, sent, problem, _ = line
    ago = max(0.0, now - tried)
    if problem:
        soon = ago >= rest or rest <= ONCE_MORE_S
        return max(0.0, rest - ago) if soon else float("inf")
    if sent != news:
        return 0.0 if hurry > tried else max(0.0, rest - ago)
    return 0.0 if ago >= max(rest, _REFRESH) else float("inf")


class Teller:
    """Meets the other machines beside the looks, each in a thread of its own, so that a slow one holds up nobody."""

    def __init__(self, config: paths.HarnessPaths) -> None:
        self.config, self.state = config, config.state
        self.pool = ThreadPoolExecutor(32)
        self.under_way: dict[str, Future[None]] = {}
        self.open: dict[str, _Line] = {}
        self.new, self.back = threading.Event(), threading.Event()
        """Somebody has brought something new. `back`: somebody has come back."""
        self.next = 0.0
        """When the next one is due, by the clock that is never set."""
        self.token = token_hex(16)
        """Whoever finds this in its own list is this machine itself, and no copy of its disk."""
        with neighbours.writing(self.state) as db:
            keep(db, time.time(), token=self.token)

    def due(self) -> float:
        """In how many seconds there is something to do. Infinite if nobody is to be met."""
        if self.back.is_set():
            return 0.0
        if any(not one.done() for one in self.under_way.values()):
            return ANSWER_S
        return max(0.0, self.next - time.monotonic())

    def go(self) -> None:
        """Begin to meet those that are due now."""
        self.back.clear()
        self.under_way = {n: f for n, f in self.under_way.items() if not f.done()}
        others = _others(self.config)
        known = others or {}
        with neighbours.writing(self.state) as db:
            ask = "SELECT name, at FROM kept WHERE name IN ('news', ?)"
            when = dict[str, float](db.execute(ask, (HURRY,)).fetchall())
            news, lines = str(when.get("news", 0)), _lines(db)
            if others is not None:
                gone = [(name,) for name in lines.keys() - known.keys()]
                db.executemany("DELETE FROM lines WHERE name = ?", gone)
        now = time.time()
        waits = {
            name: _due(lines.get(name), news, now, when.get(HURRY, 0))
            for name in known.keys() - self.under_way.keys()
        }
        for name in [name for name, wait in waits.items() if not wait]:
            visit = self.pool.submit(self._visit, name, known[name], news)
            self.under_way[name] = visit
        later = min((wait for wait in waits.values() if wait), default=float("inf"))
        self.next = time.monotonic() + later

    def ends(self) -> None:
        self.pool.shutdown()
        with ThreadPoolExecutor(32) as pool:
            for line in self.open.values():
                pool.submit(line.close)

    def _visit(self, name: str, row: Mapping[str, Any], news: str) -> None:
        """Meet one machine and write down how it went. Afterwards `back` is set: something may have happened here meanwhile
        that the other one doesn't know yet."""
        about: Row = {"id": "", "rest": 0.0}
        problem, began, new = "", time.time(), False
        try:
            about, new = self._talk(name, row)
            problem = about["problem"]
            if new:
                self.new.set()
        except _Myself:
            with neighbours.writing(self.state) as db:
                _called(db, name, True)
                db.execute("DELETE FROM lines WHERE name = ?", (name,))
            return
        except _Gone as exc:
            problem, about["id"] = str(exc), exc.id
        except (*ERRORS, sqlite3.Error, TypeError) as exc:
            problem = f"no exchange ({type(exc).__name__})"
        with neighbours.writing(self.state) as db:
            if problem:
                _, last, _, before, id_ = _lines(db).get(name, (0, 0, "", "", ""))
                about["rest"] = min(AGAIN_S, 2 * last) if before else ONCE_MORE_S
                about["id"] = about["id"] or id_
            line = name, began, about["rest"], news, problem, about["id"]
            db.execute(
                "INSERT OR REPLACE INTO lines(name, tried, rest, sent, problem, id) VALUES(?, ?, ?, ?, ?, ?)",
                line,
            )
        self.back.set()
        if new and not touched():
            from harness_core import live

            live.hears(self.state, time.time())

    def _talk(self, name: str, row: Mapping[str, Any]) -> tuple[Row, bool]:
        """A line that is open may have ended since. Then this is a new beginning, and no fault of anybody."""
        if line := self.open.pop(name, None):
            with suppress(_Silent, OSError):
                return self._meet(name, line)
        line = _Line(row)
        try:
            return self._meet(name, line)
        except _Silent, BrokenPipeError:
            raise _Gone(_why(line.proc.returncode) or "no answer") from None

    def _meet(self, name: str, line: _Line) -> tuple[Row, bool]:
        """A line stays open only if all went well. With a `problem` the other end has said why, and is gone."""
        try:
            found = line.meet(self.state, name, self.token)
        except BaseException:
            line.close()
            raise
        if found[0]["problem"]:
            line.close()
        else:
            self.open[name] = line
        return found


def compare_here(state: Path) -> Asked:
    with neighbours.writing(state) as db:
        return compare(db, state, _here(db), time.time())


def _leaves(state: Path, asked: Asked) -> None:
    """Somebody on another machine waits just now. Git is asked by the one process that looks here."""
    if asked.asks:
        neighbours.leaves_over(state)


def _comes(source: IO[bytes]) -> bool:
    """Wait for the next question. False if nobody comes any more, or if this end is not to answer any more: the harness was
    exchanged, and whoever asks takes a new line, which begins with the new version.

    Between two meetings nothing is left in `source`: the other end says nothing before it has its answer."""
    until = time.monotonic() + OPEN_S
    while not exchanged() and time.monotonic() < until:
        if select.select([source], [], [], LOOKS_S)[0]:
            return not exchanged()
    return False


def _hands_on(state: Path) -> None:
    """The harness was exchanged while this one still answered. In what it has taken in, all that only the new version knows is
    missing. So that one looks here once more, and meets everybody."""
    now = time.time()
    with neighbours.writing(state) as db:
        keep(db, now, news=now)
    neighbours.notes(state, str(Path.home()))
    if exchanged() and neighbours.starts(state, now):
        neighbours.begin()


def serve(argv: Sequence[str] = ()) -> int:
    """The other end of a `_Line`, started there over ssh. It answers until nobody comes any more. To begin is not counted. It
    happens once in ten minutes for each who comes often, and all others wait longer. Whoever has come can leave at any
    moment. On a disk without any room nothing can be written, so no meeting comes about, but this much can still be said.
    Whoever has left, and a store that is only busy, say nothing of the disk. An update can come in the middle of an answer, and
    before it counts as over some more may come. So it is asked for after each of them."""
    quietly(LIMIT_S)
    config = paths.resolve()
    source, sink = sys.stdin.buffer, sys.stdout.buffer
    began, used, late = time.monotonic(), cpu(), False
    with suppress(BrokenPipeError, _Silent):
        while time.monotonic() - began < LIFE_S and _comes(source):
            if not (head := source.read(4)):
                break
            signal.alarm(LIMIT_S)
            try:
                if not _answer(config, _receive(source, head), source, sink, used):
                    break
            except (HarnessError, OSError, sqlite3.Error) as exc:
                from harness_core import disk_said

                if isinstance(exc, BrokenPipeError) or "locked" in str(exc):
                    raise
                if not (why := disk_said.alarm(config, time.time(), alone=True)):
                    raise
                _send(sink, {"v": VERSION, "refused": f"{neighbours.FULL} {why}"})
                break
            finally:
                late |= touched()
            used = cpu()
            signal.alarm(LIMIT_S + OPEN_S)
    if late:
        _hands_on(config.state)
    return 0


def _answer(
    config: paths.HarnessPaths,
    said: Row,
    source: IO[bytes],
    sink: IO[bytes],
    used: float,
) -> bool:
    """One meeting. False if there is nothing to talk about. `used` is what the ones before have cost. One account holds for all
    who come, so the more there are, the longer each of them stays away. Where nobody works just now, a lead may rest that
    somebody waits for, and is told once whoever has come waits no longer. In the middle of an update that is left to the look
    that comes after it: this process has the old code, and what it loads now is new."""
    state = config.state
    _look_again(config)
    with neighbours.writing(state) as db:
        now = time.time()
        mine = _have(db, now)
        same = said.get("token") == migration_view.kept(db, "token").get("token", 0)
        theirs, rows = None, []
        with suppress(_Gone, _Myself):
            theirs = _met(said, mine["id"])
        if theirs:
            ask = "SELECT count(*) FROM lines WHERE id = ?"
            if db.execute(ask, (theirs["id"],)).fetchone()[0] > 1:
                mine["refused"] = (
                    f"{_TWICE} another machine, so {mine['name']} does not listen to it"
                )
            else:
                _called(db, str(said.get("you", "")), False)
                _comes_from(db, theirs["id"], now)
                _goes_on(db, theirs, mine["id"], now)
                rows = _lacks(db, theirs, now)
    _send(sink, {**mine, "same": same, "rows": rows})
    if not theirs or not mine["id"] or "refused" in mine:
        return False
    given = _receive(source).get("rows")
    with neighbours.writing(state) as db:
        new = _take(db, theirs, given, mine["id"], time.time())
    if new and not neighbours.hands_over(state, time.time()):
        _leaves(state, compare_here(state))
    with neighbours.writing(state) as db:
        now = time.time()
        rows = _lacks(db, _after(theirs, rows), now)
        until: float = migration_view.kept(db, "answers").get("answers", 0.0)
        rest = min(max(0.0, until - now) + ALONE * (cpu() - used), RARELY_S)
        keep(db, now, answers=now + rest)
    _send(sink, {"rest": rest, "rows": rows})
    if not touched():
        from harness_core import handed, live, stopped

        stopped.tells(state, time.time())
        handed.at_look(state)
        if new:
            live.hears(state, time.time())
    return True


def _look_again(config: paths.HarnessPaths) -> None:
    """Where nobody works just now, nobody has seen that the last ones have ended. The look makes a broken store anew. What was
    noted here is for the one that also tells the other machines."""
    beside = files_beside(config.state)
    with (
        suppress(HarnessError),
        files.exclusive_lock(beside / "look.lock", timeout_s=0),
    ):
        last = None
        with suppress(sqlite3.DatabaseError), neighbours.opened(config.state) as db:
            ask = "SELECT max(at) FROM kept WHERE name = 'here'"
            last = db.execute(ask).fetchone()[0] if db else None
        if last is None or not 0 <= time.time() - last < STALE_S:
            from harness_core import neighbours_look

            memory = neighbours_look.Memory()
            neighbours_look.look(config, asked=(), memory=memory)
            _leaves(config.state, memory.git)
