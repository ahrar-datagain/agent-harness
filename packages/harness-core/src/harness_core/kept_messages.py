"""A message to a thread on another machine that T3 could not bring there: it is kept here, and arrives there once.

T3 on each machine is away for some minutes a day. What agents sent there meanwhile was lost, and they could not tell: of 191
such messages in eight days 155 never arrived as they were written.

The machine of whoever wrote it finds the call that failed in T3's own record, because Codex runs no hook after one. It keeps
the text, and brings it over SSH to that one machine. The harness there looks into the store of its own T3 whether the message
has come after all, and only then hands it over. So the store decides, and no number: T3 mixes the session of the sender into
its numbers, and after a restart the same one counts as new.

Only the sender's machine holds how it stands. The other one notes what it has handed over, so nothing is handed over twice."""

import json
import os
import re
import sqlite3
import time
from collections import defaultdict
from collections.abc import Collection, Generator, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    desk,
    files,
    handed,
    migration_view,
    neighbours,
    packet,
    paths,
    processes,
    t3_runs,
    threads,
    waiting,
    who_hears,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row, since
from harness_core.threads import Address

FIRST_S: Final = 60
"""So long after the failure nothing is handed over. Whoever sends it again at once is quicker, and theirs is found there."""
LANDS_S: Final = 300
"""The same after the beginning of a call whose answer was lost. One of 83 did land, after 120 seconds."""
HOUR_S: Final = 3600
DAY_S: Final = 86_400
WARM_S: Final = 120
"""T3 has just begun again, and all that waited for it comes at once. It is left alone for so long."""
AT_ONCE: Final = 5
"""So many threads of one machine get something within a minute, whoever has written to them."""
GIVES_S: Final = 25
"""So long one visit hands over, and so long T3 may take for one. What is left comes with the next visit."""
PAUSES: Final = ((600, 60), (HOUR_S, 300), (DAY_S, 600))
"""How long it rests after a try, by how old the message is. If T3 there runs and others only went first, it is the shortest."""
RESTART_S: Final = (-60, 900)
"""A call that was broken off so shortly before this T3 began was broken off by the restart, and by no person. After a crash T3
writes that down only once it runs again."""
LOOKS_BACK_S: Final = 600
KEPT_S: Final = 2 * DAY_S
LARGEST: Final = 118_000
"""T3 takes no longer message than 120,000 letters, and may put something into it itself."""
NAMED: Final = 5
"""So many messages one sentence names. The others are counted."""

OPEN, GIVEN, ARRIVED, BACK, CANNOT = "", "given", "arrived", "back", "cannot"
WAIT, SOON, MOVED = "wait", "soon", "moved"
FIRST, LATE, END = 1, 2, 3
"""What the sender has been told: that it is kept, that it is still on its way after an hour, and that it is theirs again."""

_ITEMS: Final = "orchestration_v2_projection_turn_items"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_THREADS: Final = "orchestration_v2_projection_threads"
_PROJECTS: Final = "projection_projects"
_SEND: Final = "t3_thread_send"
_NOT_RUN: Final = "did not run there"
_MAYBE: Final = "may still have run there"
"""T3's own words for the two ways in which a call to another machine is lost. Every other failure is an answer."""
_CUT: Final = "[Earlier output truncated]"
"""How T3 begins what it has cut. It does so with long calls of Antigravity."""
_COMMAND: Final = re.compile(r"/[\w:-]+(\s|$)")

_FAILED: Final = f"""
    SELECT i.turn_item_id, i.thread_id, i.status, i.payload_json
      FROM (SELECT value AS id FROM json_each(?1)
            UNION SELECT t.thread_id FROM {_PROJECTS} p CROSS JOIN {_THREADS} t INDEXED BY {_THREADS}_project_updated_idx
             WHERE t.project_id = p.project_id AND t.updated_at >= ?3) k
      CROSS JOIN {_ITEMS} i INDEXED BY {_ITEMS}_thread_type_idx
     WHERE i.thread_id = k.id AND i.type = 'dynamic_tool' AND i.status IN ('failed', 'cancelled')
       AND i.updated_at >= ?2 AND instr(i.payload_json, '{_SEND}') ORDER BY i.updated_at
"""
"""Of these threads, and of all in which something has happened since the third. One that is settled, moved or done right after such
a call is on no list of open threads any more."""


_WROTE: Final = f"""
    SELECT i.updated_at, json_extract(i.payload_json, '$.toolName'), json_extract(i.payload_json, '$.input')
      FROM {_ITEMS} i INDEXED BY {_ITEMS}_thread_type_idx
     WHERE i.thread_id = ?1 AND i.type = 'dynamic_tool' AND i.status = 'completed' AND i.updated_at >= ?2
       AND instr(i.payload_json, '{_SEND}') AND json_valid(i.payload_json)
"""


def _json(name: str) -> str:
    return f"CASE WHEN json_valid(m.payload_json) THEN json_extract(m.payload_json, '$.{name}') END"


_CAME: Final = f"""
    SELECT m.updated_at, {_json("text")}, {_json("linkedSender.environmentId")},
           coalesce({_json("linkedSender.threadId")}, {_json("senderThreadId")})
      FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ?1 AND m.role = 'user' AND m.updated_at >= ?2 ORDER BY m.updated_at
"""
"""What somebody wrote to one thread since then, and nothing else: the index has only that, by thread and time. The newest comes last,
so of the same words the last time counts."""

_DDL: Final = """
CREATE TABLE IF NOT EXISTS kept_out(
  id TEXT PRIMARY KEY, thread TEXT NOT NULL, machine TEXT NOT NULL, dest TEXT NOT NULL, digest TEXT NOT NULL,
  text TEXT NOT NULL, wrote REAL NOT NULL, due REAL NOT NULL, over REAL NOT NULL DEFAULT 0, how TEXT NOT NULL DEFAULT '',
  why TEXT NOT NULL DEFAULT '', told INTEGER NOT NULL DEFAULT 0
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kept_calls(item TEXT PRIMARY KEY, at REAL NOT NULL) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kept_given(
  id TEXT PRIMARY KEY, sender TEXT NOT NULL, thread TEXT NOT NULL, digest TEXT NOT NULL, tried REAL NOT NULL,
  given REAL NOT NULL DEFAULT 0, twice REAL NOT NULL DEFAULT 0
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kept_since(one INTEGER PRIMARY KEY, began REAL NOT NULL, looked REAL NOT NULL) STRICT, WITHOUT ROWID;
"""
"""`kept_out` is at the machine of whoever wrote it: when it is tried next, how it ended and what they were told. Under no thread
it is a line of ours to a sender who has moved. `kept_calls` has the failed calls that were seen. `kept_given` is at the
other machine: what was handed over there, and whether its thread was told that it came a second time. `kept_since` says from
when calls count, and when all threads were looked at last."""


class Kept(NamedTuple):
    id: str
    thread: str
    machine: str
    dest: str
    digest: str
    text: str
    wrote: float
    due: float
    over: float
    how: str
    why: str
    told: int


class Call(NamedTuple):
    """A message that T3 could not bring. `cannot` says why we can't keep it either."""

    item: str
    thread: str
    to: Address
    text: str
    began: float
    due: float
    cannot: str


def _store(state: Path) -> Path:
    return state / "kept" / "kept.sqlite3"


@contextmanager
def _writing(state: Path, wait: float = 5) -> Generator[sqlite3.Connection]:
    with migration_view.writing(state, _store(state), wait, also=_DDL) as db:
        yield db


@contextmanager
def _reading(state: Path) -> Generator[sqlite3.Connection | None]:
    with migration_view.opened(_store(state)) as db:
        there = "SELECT 1 FROM sqlite_schema WHERE name = 'kept_since'"
        yield db if db and db.execute(there).fetchone() else None


def _rows(state: Path, where: str, *values: object) -> list[Kept]:
    with _reading(state) as db:
        ask = f"SELECT {', '.join(Kept._fields)} FROM kept_out WHERE {where} ORDER BY wrote, id"
        return [Kept(*row) for row in db.execute(ask, values)] if db else []


def _seconds(text: object) -> float:
    with suppress(TypeError, ValueError):
        return datetime.fromisoformat(str(text)).timestamp()
    return 0.0


def _stamp(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat()[:19]


def _digest(text: str) -> str:
    """T3 leaves out what is empty at both ends."""
    return sha256(text.strip().encode(errors="surrogatepass")).hexdigest()


def _t3(columns: Mapping[str, Collection[str]], indexes: Mapping[str, tuple[str, ...]], wait: float = 0.25) -> AbstractContextManager[sqlite3.Connection]:  # fmt: skip
    of = {table: dict.fromkeys(names, "TEXT") for table, names in columns.items()}
    functions = ("coalesce", "instr", "json_extract", "json_valid")
    return t3_runs.table_reader(of, indexes, functions=functions, wait=wait)


def wrote_to(me: Address, begin: float) -> dict[Address, tuple[int, float]]:
    """To which threads this one of here has written since then, how often and when last."""
    columns = {_ITEMS: ("thread_id", "type", "status", "updated_at", "payload_json")}
    index = {_ITEMS + "_thread_type_idx": ("thread_id", "type", "status")}
    found: dict[Address, tuple[int, float]] = {}
    with _t3(columns, index, desk.HOOK_S) as db:
        for at, tool, args_ in db.execute(_WROTE, (me[1], _stamp(begin))):
            name, args = waiting.asked({"tool_name": tool, "tool_input": args_})
            if name.endswith(_SEND) and args.get("threadId"):
                to = str(args.get("environmentId") or me[0]), str(args["threadId"])
                many, last = found.get(to, (0, 0.0))
                found[to] = many + 1, max(last, _seconds(at))
    return found


def _runs_since() -> tuple[bool, float]:
    """Whether T3 runs on this machine, and since when."""
    with suppress(OSError, ValueError, LookupError, TypeError):
        said = json.loads((paths.t3_home() / "userdata/server-runtime.json").read_text())  # fmt: skip
        return processes.alive(int(said["pid"])), _seconds(said["startedAt"])
    return False, 0.0


# ---- At the machine of whoever wrote it ---------------------------------------------------------------------------------


def _call(row: tuple[str, str, str, str], here: str, runs: float) -> Call | None:
    item, thread, status, packed = row
    try:
        said: Row = json.loads(packed)
    except ValueError:
        return None
    name, args = waiting.asked({"tool_name": said.get("toolName"), "tool_input": said.get("input")})  # fmt: skip
    machine, to, text = (args.get(one) for one in ("environmentId", "threadId", "message"))  # fmt: skip
    if not name.endswith(_SEND) or not all(isinstance(one, str) and one for one in (machine, to, text)) or machine == here:  # fmt: skip
        return None
    answer = json.dumps(said.get("output"))
    began = _seconds(said.get("startedAt"))
    ended = _seconds(said.get("completedAt") or said.get("updatedAt"))
    if status == "failed" and _NOT_RUN in answer:
        due = ended + FIRST_S
    elif (status == "failed" and _MAYBE in answer) or (
        status == "cancelled" and RESTART_S[0] <= runs - ended <= RESTART_S[1]
    ):
        due = max(began + LANDS_S, ended + FIRST_S)
    else:
        return None
    # With our packet around it, it is kept as it was written. Whether the other one begins anew was decided for that moment.
    wrote = packet.order_of(str(text))
    text, ours = wrote, wrote != text
    if text.startswith(_CUT):
        cannot = "T3's own record of it was cut"
    elif _COMMAND.match(text):
        cannot = "it is a command, which only T3 can carry out"
    elif (args.get("freshContext") and not ours) or args.get("outputSchema") is not None or args.get("mode") == "restart":  # fmt: skip
        cannot = "only T3 itself can begin a turn in the way you asked for"
    elif not all(map(neighbours.ADDRESS.fullmatch, (str(machine), str(to)))):
        cannot = "its address can't be read"
    else:
        cannot = ""
    return Call(item, thread, (str(machine), str(to)), text, began, due, cannot)


def places(state: Path) -> dict[str, str]:
    """What each machine is called in host.toml here, by T3's ID of it."""
    with neighbours.opened(state, 0.2) as db:
        return dict(db.execute("SELECT id, name FROM lines WHERE id <> ''").fetchall()) if db else {}  # fmt: skip


def _find(state: Path, here: str, names: Collection[str], now: float, back: float, wait: float = 5, looks: bool = False) -> None:  # fmt: skip
    """Keep what these threads could not send lately. One query for all of them."""
    with _reading(state) as db:
        row = db.execute("SELECT began, looked FROM kept_since").fetchone() if db else None  # fmt: skip
        seen = {row[0] for row in db.execute("SELECT item FROM kept_calls")} if db else set[str]()  # fmt: skip
    if row is None:
        # What was lost before that has long been said in another way.
        with _writing(state, wait) as db:
            db.execute("INSERT OR IGNORE INTO kept_since VALUES(1, ?, ?)", (now, now))
        return
    start = max(row[0], min(now, row[1]) - LOOKS_BACK_S if looks else now - back)
    columns = {
        _ITEMS: ("turn_item_id", "thread_id", "type", "status", "updated_at", "payload_json"),
        **{_THREADS: ("thread_id", "project_id", "updated_at"), _PROJECTS: ("project_id",)},
    }  # fmt: skip
    index = {
        _ITEMS + "_thread_type_idx": ("thread_id", "type", "status"),
        _THREADS + "_project_updated_idx": ("project_id", "updated_at"),
    }
    # A single thread asks only for itself.
    lately = _stamp(min(start, now - HOUR_S)) if looks else "~"
    with _t3(columns, index) as db:
        found = db.execute(_FAILED, (json.dumps([*names]), _stamp(start), lately)).fetchall()  # fmt: skip
    runs = _runs_since()[1]
    new = [call for row in found if row[0] not in seen and (call := _call(row, here, runs))]  # fmt: skip
    if new:
        known = places(state)
        with _writing(state, wait) as db:
            # harness: allow-loop-io what could not be sent since the last look, mostly one
            for call in new:
                _keep(db, call, known, now)
    if looks and not 0 <= now - row[1] < LOOKS_BACK_S / 2:
        with _writing(state, wait) as db:
            db.execute("UPDATE kept_since SET looked = ?", (now,))
            db.execute("DELETE FROM kept_calls WHERE at < ?", (now - KEPT_S,))
            db.execute("DELETE FROM kept_out WHERE over > 0 AND over < ?", (now - KEPT_S,))  # fmt: skip


def _keep(
    db: sqlite3.Connection, call: Call, places: Mapping[str, str], now: float
) -> None:
    if not db.execute("INSERT OR IGNORE INTO kept_calls VALUES(?, ?)", (call.item, now)).rowcount:  # fmt: skip
        return
    who = call.thread, *call.to, _digest(call.text)
    # The same words once more are the same message, also if it has got there a moment ago.
    same = db.execute(
        "SELECT id FROM kept_out WHERE thread = ? AND machine = ? AND dest = ? AND digest = ?"
        " AND how IN ('', 'given', 'arrived') AND (how = '' OR over > ?)",
        (*who, now - HOUR_S),
    ).fetchone()
    if same:
        db.execute("UPDATE kept_out SET told = 0, due = max(due, ?) WHERE id = ?", (call.due, *same))  # fmt: skip
        return
    why = call.cannot or ("" if call.to[0] in places else "this machine has no way of its own to that one")  # fmt: skip
    row = Kept(token_hex(3), *who, call.text, call.began, call.due, now if why else 0, CANNOT if why else OPEN, why, 0)  # fmt: skip
    _insert(db, row)


def _insert(db: sqlite3.Connection, row: Kept) -> None:
    db.execute(f"INSERT INTO kept_out VALUES({', '.join('?' * len(row))})", row)


def _level(row: Kept, now: float) -> int:
    if row.how in (BACK, CANNOT):
        return END
    return LATE if row.how == OPEN and now - row.wrote >= HOUR_S else FIRST


def _how(row: Kept, now: float) -> str:
    """How it stands, in words that hold for one message and for several."""
    if row.how == CANNOT:
        return f"did NOT get through, and can't be kept for you: {row.why}. Send it again in some minutes."  # fmt: skip
    if row.how == BACK:
        return f"was NOT delivered: {row.why}. Nobody tries it any more, so it is up to you again."  # fmt: skip
    if row.how != OPEN:
        return "did not get through at first and is there now. Don't send it again."
    if _level(row, now) == LATE:
        return f"is still on its way after {since(now - row.wrote)}: {row.why or 'nobody could be asked there yet'}. It is tried until a day is over. Don't send it again."  # fmt: skip
    return "did not get through, or T3 lost the answer. The harness has kept what you wrote and brings it there as soon as T3 there answers. Don't send it again, and you need not look."  # fmt: skip


def _lines(rows: Collection[Kept], world: desk.World, now: float) -> list[tuple[str, list[Kept]]]:  # fmt: skip
    """What a sender reads, each sentence once with all messages for which it holds."""
    of = defaultdict[str, list[Kept]](list)
    for row in rows:
        of[_how(row, now)].append(row)

    def named(row: Kept) -> str:
        title, _ = world.titles.get((row.machine, row.dest), ("", 0))
        name = f'"{threads.one_line(title, 60)}"' if title else f"thread {row.dest}"
        on, _ = world.told.get(row.machine, ("", 0))
        return f'your message to {name} on {on or row.machine} of {desk.clock(row.wrote)}, "{threads.one_line(row.text, 60)}",'  # fmt: skip

    found: list[tuple[str, list[Kept]]] = []
    for how, its in of.items():
        what = [*map(named, its[:NAMED]), *([f"{len(its) - NAMED} more"] if len(its) > NAMED else [])]  # fmt: skip
        found.append((f"- {' and '.join(what)} {how}".replace("- y", "- Y", 1), its))
    return found


def _told(state: Path, rows: Collection[Kept], now: float, wait: float = 5) -> None:
    levels = [(_level(row, now), row.id) for row in rows]
    with _writing(state, wait) as db:
        db.executemany("UPDATE kept_out SET told = ? WHERE id = ?", levels)


def after_sent(calls: Iterable[Mapping[str, Any]], state: Path) -> str:
    """For whoever hears of calls that failed: the same at once, for all of one step together. T3 writes them down at about the same
    moment, so it is waited for them, 0.3 seconds at most."""
    lost = set[str]()
    for call in calls:
        name, args = waiting.asked(call)
        answer = json.dumps(call.get("tool_response"))
        if name.endswith(_SEND) and args.get("environmentId") and (_NOT_RUN in answer or _MAYBE in answer):  # fmt: skip
            lost.add(_digest(str(args.get("message"))))
    if not lost or not (me := os.environ.get("T3CODE_THREAD_ID", "")) or not neighbours.switched_on():  # fmt: skip
        return ""
    said = list[str]()
    for wait in (0.1, 0.1, 0.1, 0):
        with suppress(OSError, ValueError, sqlite3.Error, HarnessError):
            said.append(between(state, me, time.time(), False, waiting.ROOM["claude"]))
            if lost <= {row.digest for row in _rows(state, "thread = ? AND told > 0", me)}:  # fmt: skip
                break
        time.sleep(wait)
    return "\n\n".join(filter(None, said))


HEAD: Final = "T3 could not bring to another machine:"


def between(state: Path, thread: str, now: float, _: bool, room: int) -> str:
    """What a thread reads between two steps: that its message is kept, and that a second copy is the same one."""
    if not (here := threads.machine()):
        return ""
    _find(state, here, [thread], now, HOUR_S, handed.HOOK_S)
    rows = [row for row in _rows(state, "thread = ? AND told < 3", thread) if _level(row, now) > row.told]  # fmt: skip
    said = _twice(state, here, thread, now, room)
    if rows:
        _alarm(state, now)
        world, left, shown = desk.glimpse(state, here), room - len(said) - len(HEAD), list[Kept]()  # fmt: skip
        lines = [HEAD]
        for line, its in _lines(rows, world, now):
            if (left := left - len(line) - 1) < 0:
                break
            lines.append(line)
            shown += its
        if shown:
            # Last of all. What could not be marked is not said either.
            _told(state, shown, now, handed.HOOK_S)
            said = "\n\n".join(filter(None, (said, "\n".join(lines))))
    return said


def _alarm(state: Path, now: float) -> None:
    """Somebody looks again when the next one is due, also if nobody works here by then."""
    from harness_core import stopped

    rows = _rows(state, "how = ''")
    # What is due by now is being brought just now.
    at = [row.due if row.due > now else now + 60 for row in rows]
    at += [row.wrote + HOUR_S for row in rows if row.told < LATE and row.wrote + HOUR_S > now]  # fmt: skip
    if at:
        stopped.look_again(state, "kept", min(at))


def at_look(state: Path, now: float) -> None:
    """After every look: find what could not be sent, tell whoever rests, and bring in the background what is due."""
    if not (here := threads.machine()):
        return
    board = desk.glimpse(state, here)
    _find(state, here, [who[1] for who in board.states if who[0] == here], now, HOUR_S, looks=True)  # fmt: skip
    rows = _rows(state, "told < 3")
    if _ready(state, board, now):
        migration_view.away("from harness_core.kept_messages import goes; goes()")
    _tells(state, here, rows, now)
    if any(row.how == OPEN for row in rows):
        _alarm(state, now)


def _tells(state: Path, here: str, rows: Collection[Kept], now: float) -> None:
    """Whoever works reads it at the next step. Here it is for those who rest, have moved, or have handed over their work."""
    if not (rows := [row for row in rows if row.thread and _level(row, now) > max(row.told, FIRST)]):  # fmt: skip
        return
    world, of = desk.world(state, here), defaultdict[Address, list[Kept]](list)
    for row in rows:
        mine = here, row.thread
        of[who_hears.whose(world, mine, row.wrote) if row.how else threads.follow(world.moves, mine)].append(row)  # fmt: skip
    # harness: allow-loop-io whoever has something that is an hour old, a few at most
    for whom, its in of.items():
        lines = {f"kept:{own[0].id}:{_level(own[0], now)}": line for line, own in _lines(its, world, now)}  # fmt: skip
        if whom[0] != here:
            # Only their own machine can tell them, and there is one way to it already.
            text = "\n".join(lines.values())
            # harness: allow-loop-io the same few
            with _writing(state) as db:
                _insert(db, Kept(token_hex(3), "", *whom, _digest(text), text, now, now, 0, OPEN, "", LATE))  # fmt: skip
        elif who_hears.reach(world, whom).how == who_hears.WAKE:
            if not who_hears.wake(state, world, whom, lines, now, f"{who_hears.OURS} {HEAD}"):  # fmt: skip
                continue
        elif whom[1] != its[0].thread:
            with _writing(state) as db:
                # harness: allow-loop-io the same few
                db.executemany("UPDATE kept_out SET thread = ? WHERE id = ?", [(whom[1], row.id) for row in its])  # fmt: skip
            continue
        else:
            continue
        _told(state, its, now)


def _ready(state: Path, world: desk.World, now: float) -> list[Kept]:
    """What can go now, and to where its thread is by now. Nothing goes before what the same sender wrote earlier to the same
    thread and is still open."""
    ready, held = list[Kept](), set[tuple[str, Address]]()
    for row in _rows(state, "how = ''"):
        to = threads.follow(world.moves, (row.machine, row.dest))
        if row.due > now or (row.thread, to) in held:
            held.add((row.thread, to))
        else:
            ready.append(row._replace(machine=to[0], dest=to[1]))
    return ready


def goes() -> None:
    """Bring what is due to the machines that it is for, in a process of its own. There is one at a time."""
    config = paths.resolve()
    with suppress(HarnessError):
        with files.exclusive_lock(_store(config.state).parent / "goes.lock", timeout_s=0):  # fmt: skip
            _goes(config, time.time())
        state, now = config.state, time.time()
        _tells(state, threads.machine(), _rows(state, "told < 3"), now)
        _alarm(state, now)


def _goes(config: paths.HarnessPaths, now: float) -> None:
    state, here = config.state, threads.machine()
    if not here:
        return
    of, where = defaultdict[str, list[Kept]](list), places(state)
    world, first = desk.world(state, here), dict[tuple[str, str], float]()
    for row in _ready(state, world, now):
        of[row.machine].append(row)
        first.setdefault((row.thread, row.dest), row.wrote)
    mine = neighbours.name_here(state) or here
    # harness: allow-loop-io one visit to each machine that something waits for, a handful at most
    for machine, rows in of.items():
        said: Row = {}
        why = "this machine has no way of its own to that one"
        # A thread can have moved to this machine meanwhile.
        if machine == here or machine in where:
            ask = {"do": "message", "now": time.time(), "messages": [_packed(row, here, mine, world) for row in rows]}  # fmt: skip
            try:
                said = handed.there(config, "" if machine == here else where[machine], ask)["messages"]  # fmt: skip
                why = "that machine did not say how it stands"
            except (HarnessError, LookupError, TypeError) as exc:
                why = threads.one_line(getattr(exc, "said", "") or why, 160).rstrip(".")
        with _writing(state) as db:
            # harness: allow-loop-io once for each of those machines
            db.executemany(
                "UPDATE kept_out SET machine = ?, dest = ?, text = ?, due = ?, over = ?, how = ?, why = ? WHERE id = ?",
                [
                    _after(
                        row,
                        said.get(row.id),
                        why,
                        time.time(),
                        first[row.thread, row.dest],
                    )
                    for row in rows
                ],  # fmt: skip
            )


def _packed(row: Kept, here: str, name: str, world: desk.World) -> Row:
    who = threads.follow(world.moves, (here, row.thread))
    title, _ = world.titles.get(who, ("", 0))
    return {
        **{"id": row.id, "thread": row.dest, "text": row.text, "wrote": row.wrote},
        # T3 has noted it under the first, and an answer goes to the second.
        **{"sender": [here, row.thread] if row.thread else [], "who": [*who]},
        **{"title": title, "on": world.told.get(who[0], ("", 0))[0] or name},
    }


def _after(row: Kept, said: object, why: str, now: float, first: float) -> tuple[object, ...]:  # fmt: skip
    """How a message stands after a try. All of one sender to one thread rest as long as the `first` of them."""
    how, *more = [str(one) for one in cast(list[object], said)] if isinstance(said, list) and said else [WAIT, why]  # fmt: skip
    machine, dest, why = row.machine, row.dest, " ".join(more)
    if how == MOVED and len(more) == 2:
        machine, dest, why = *more, "that thread is on another machine now"
    if how in (GIVEN, ARRIVED, BACK):
        return machine, dest, row.text if how == BACK else row.text[:200], row.due, now, how, why, row.id  # fmt: skip
    if now - row.wrote >= DAY_S:
        return machine, dest, row.text, row.due, now, BACK, f"a day is over, and {why}", row.id  # fmt: skip
    rests = next((rest for until, rest in PAUSES if now - first < until), PAUSES[-1][1])
    pause = {MOVED: 0, SOON: PAUSES[0][1]}.get(how, rests)
    return machine, dest, row.text, now + pause, 0, OPEN, why, row.id


# ---- At the machine that it is for --------------------------------------------------------------------------------------

AGENT: Final = "From another agent, not from your user. T3 on this machine did not answer when it was sent, so the harness has kept it and brings it now."  # fmt: skip
OURS: Final = who_hears.OURS


class _One(NamedTuple):
    id: str
    thread: str
    text: str
    wrote: float
    sender: Address | None
    who: Address
    title: str
    on: str


def _one(row: Mapping[str, Any], late: float) -> _One:
    """By the clock of this machine. An address that is none is refused before it gets into a command."""
    _, thread = desk.address("here", str(row["thread"]))
    machine, sender = row["sender"] or ("", "")
    ours = not sender
    return _One(
        *(threads.one_line(row["id"], 12), thread, str(row["text"])),
        float(row["wrote"]) + late,
        None if ours else desk.address(str(machine), str(sender)),
        ("", "") if ours else desk.address(*map(str, row["who"])),
        *(threads.one_line(row["title"], 90), threads.one_line(row["on"], 60)),
    )


def take(state: Path, ask: Row) -> Row:
    """Hand over what another machine brings, each message once. Of each it is said how it stands."""
    now = time.time()
    rows, said = list[_One](), dict[str, list[str]]()
    for row in ask["messages"]:
        try:
            rows.append(_one(row, now - float(ask["now"])))
        except HarnessError, LookupError, TypeError, ValueError:
            said[str(row["id"])] = [BACK, "its address can't be read there"]
    files.ensure_private_dir(_store(state).parent, base=state)
    try:
        with files.exclusive_lock(_store(state).parent / "gives.lock", timeout_s=0):
            rest = _give(state, rows, now, said)
    except HarnessError as exc:
        if exc.code != "state_lock_busy":
            raise
        rest = _TURN
    return {"ok": True, "messages": {row.id: rest for row in rows} | said}


_TURN: Final = [SOON, "T3 there gets a few at a time, and others go first"]
_PERSON: Final = [WAIT, "that thread waits for a person"]


def _give(state: Path, rows: Sequence[_One], now: float, said: dict[str, list[str]]) -> list[str]:  # fmt: skip
    """Fills in how each one stands. Returns what holds for all others."""
    from harness_core import move_t3, move_there

    ids = json.dumps([row.id for row in rows])
    with _writing(state) as db:
        db.execute("DELETE FROM kept_given WHERE tried < ?", (now - KEPT_S,))
        done = db.execute("SELECT id FROM kept_given WHERE given > 0 AND id IN (SELECT value FROM json_each(?))", (ids,))  # fmt: skip
        said |= {id_: [GIVEN, ""] for (id_,) in done.fetchall()}
        [recent] = db.execute("SELECT count(DISTINCT thread) FROM kept_given WHERE tried > ?", (now - 60,)).fetchone()  # fmt: skip
    runs, begun = _runs_since()
    if not runs:
        return [WAIT, "T3 there does not run"]
    if now - begun < WARM_S:
        return [SOON, "T3 there has only just begun again"]
    look = threads.look(now)
    if look is None or look.trouble:
        return [WAIT, look.trouble if look else "there is no T3 there"]
    # Whoever T3 itself has settled hears it like all that are open.
    there = {one.id: one for one in look.threads}
    missing = (
        {row.thread for row in rows if row.id not in said}
        - there.keys()
        - look.moved.keys()
    )
    try:
        there.update((one.id, one) for one in threads.put_to_rest(missing))
    except OSError, sqlite3.Error, HarnessError:
        # Only the missing recipients depend on this lookup. Open and moved threads are already known.
        absent = [WAIT, threads.REST_UNKNOWN]
    else:
        absent = [BACK, "that thread is settled, archived or gone"]
    of = defaultdict[str, list[_One]](list)
    for row in sorted(rows, key=lambda one: one.wrote):
        if row.id not in said:
            of[row.thread].append(row)
    # harness: allow-loop-io at most AT_ONCE threads get something, each by a command of T3
    for thread, its in of.items():
        one, full = there.get(thread), recent >= AT_ONCE or time.time() - now > GIVES_S
        if thread in look.moved:
            answer = [MOVED, *look.moved[thread][0]]
        elif one is None:
            answer = absent
        elif one.finished:
            answer = [BACK, "that thread is a child that has done its task, and a message would start a new one"]  # fmt: skip
        elif one.state == threads.WAITS:
            answer = _PERSON
        elif one.state in threads.BY_HAND and not any((row.sender or thread.startswith(desk.MADE)) and row.wrote > one.last for row in its):  # fmt: skip
            # T3 holds back what came before a Stop. Whoever has written to it since then wants it to go on. To the agent of a ticket that
            # is also the person who has marked it again.
            answer = [WAIT, "somebody has stopped that thread, and it gets this once it goes on"]  # fmt: skip
        elif full:
            answer = _TURN
        else:
            text, its, known = _new(look.machine, thread, its)
            said |= known
            if not its:
                continue
            answer, recent = [GIVEN, ""], recent + 1
            with _writing(state) as db:
                # harness: allow-loop-io once for each of those threads
                db.executemany(
                    "INSERT OR REPLACE INTO kept_given VALUES(?, ?, ?, ?, ?, 0, 0)",
                    [
                        (
                            row.id,
                            "\n".join(map("\t".join, _both(row))),
                            thread,
                            _digest(row.text),
                            time.time(),
                        )
                        for row in its
                    ],  # fmt: skip
                )
            try:
                # The last thing before the message: T3 would take it for the answer, in the name of a person.
                if move_there.asks(thread):
                    answer = _PERSON
                else:
                    move_t3.t3("thread", "send", thread, "-", text=text, seconds=GIVES_S)  # fmt: skip
                    with _writing(state) as db:
                        # harness: allow-loop-io once for each of those threads
                        db.executemany("UPDATE kept_given SET given = ? WHERE id = ?", [(time.time(), row.id) for row in its])  # fmt: skip
            except (move_t3.Changed, move_there.No) as no:
                # Whether it took it, its store says at the next try.
                why = getattr(no, "why", "") or str(no).rstrip(".")
                answer = [WAIT, f"T3 there did not take it: {why}"]
        said |= {row.id: answer for row in its}
    return _TURN


def direct(here: str, thread: str, start: float) -> list[tuple[float, str, Address]]:
    """What came to a thread of this machine since then, when and from whom, as they have written it: without a packet of ours. Twice if a
    version before reads other words from it (`packet.orders_of`)."""
    columns = {_MESSAGES: ("message_id", "thread_id", "role", "updated_at", "payload_json")}  # fmt: skip
    index = {_MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id")}
    with _t3(columns, index) as db:
        rows = db.execute(_CAME, (thread, _stamp(start))).fetchall()
    return [
        (_seconds(at), order, (str(machine or here), str(who)))
        for at, text, machine, who in rows
        for order in packet.orders_of(str(text or ""))
    ]


def _both(row: _One) -> list[Address]:
    """Under which addresses T3 knows the sender: that of then, and that of now if they have moved. None if it is a line of ours."""
    return [*{row.sender, row.who}] if row.sender else []


def _letters(text: str) -> int:
    """As T3 counts them."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _new(here: str, thread: str, rows: Collection[_One]) -> tuple[str, list[_One], dict[str, list[str]]]:  # fmt: skip
    """What this thread doesn't have yet, as one message, and how those stand that it has or can't get. Clocks may differ by some
    seconds."""
    came = direct(here, thread, min(row.wrote for row in rows) - 60)
    has = {(who, _digest(text)): at for at, text, who in came}
    ours = "\n".join(text for _, text, _ in came if text.startswith((AGENT, OURS)))
    new, known, parts, size = list[_One](), dict[str, list[str]](), list[str](), _letters(AGENT)  # fmt: skip
    for row in rows:
        whose = _both(row)
        last = max((has.get((one, _digest(row.text)), 0) for one in whose), default=0)
        if last >= row.wrote - 60 or f"[{row.id}]" in ours:
            known[row.id] = [ARRIVED, ""]
            continue
        part = f"{OURS} [{row.id}]\n{row.text}"
        if whose:
            newer = max((at for at, _, who in came if who in whose), default=0)
            after = f" It has written to you directly since, at {desk.clock(newer)}. Where the two differ, that one counts." if newer > row.wrote else ""  # fmt: skip
            part = (
                f'[{row.id}] Thread {row.who[1]} "{row.title}" on {row.on} wrote this at {desk.clock(row.wrote)}, {since(time.time() - row.wrote)} ago.{after}'
                f' An answer goes there with `t3_thread_send(environmentId="{row.who[0]}", threadId="{row.who[1]}")`.\n\n{row.text}'
            )
        if size + _letters(part) + 2 > LARGEST:
            if new:
                break
            known[row.id] = [BACK, f"with our lines around it T3 would not take it, because that is more than {LARGEST:,} letters. Send it in parts"]  # fmt: skip
            continue
        size += _letters(part) + 2
        new.append(row)
        parts.append(part)
    if any(row.sender for row in new):
        parts.insert(0, AGENT)
    return "\n\n".join(parts), new, known


def _twice(state: Path, here: str, thread: str, now: float, room: int) -> str:
    """For whoever was handed something and then got the same words from its sender as well: that they are the same message."""
    with _reading(state) as db:
        ask = "SELECT id, sender, digest, given FROM kept_given WHERE thread = ? AND given > ? AND twice = 0 AND sender <> ''"
        rows = db.execute(ask, (thread, now - HOUR_S)).fetchall() if db else []
    if not rows:
        return ""
    came = direct(here, thread, min(row[3] for row in rows))
    has = {("\t".join(who), _digest(text)): at for at, text, who in came}
    same = [(id_, given) for id_, senders, digest, given in rows if any(has.get((one, digest), 0) > given for one in senders.split("\n"))]  # fmt: skip
    said = "\n".join(
        f"The harness brought you a message at {desk.clock(given)}, [{id_}], and its sender has sent you the same words since. It is one message: don't do it twice."
        for id_, given in same
    )
    if not said or len(said) > room:
        return ""
    with _writing(state, handed.HOOK_S) as db:
        db.executemany("UPDATE kept_given SET twice = ? WHERE id = ?", [(now, id_) for id_, _ in same])  # fmt: skip
    return said
