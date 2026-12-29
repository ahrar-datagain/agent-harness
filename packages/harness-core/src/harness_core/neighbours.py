"""What a thread is told about others that change the same place, on whichever machine they are.

A hook reads this. So it imports little, asks neither Git nor T3 nor another machine, and waits for nobody. What it reads
was found by `neighbours_look`, which it starts in the background. It never stops anybody and sends no messages: the
threads talk to each other themselves."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Collection, Generator, Iterable, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from harness_core import files, migration_view
from harness_core.errors import HarnessError

if TYPE_CHECKING:
    import sqlite3

type Row = dict[str, Any]
_DDL: Final = """
CREATE TABLE IF NOT EXISTS machines(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, first REAL NOT NULL, heard REAL NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS parts(
  machine TEXT NOT NULL, name TEXT NOT NULL, number INTEGER NOT NULL, at REAL NOT NULL, said BLOB NOT NULL,
  PRIMARY KEY(machine, name)
) STRICT;
CREATE TABLE IF NOT EXISTS lines(
  name TEXT PRIMARY KEY, tried REAL NOT NULL, rest REAL NOT NULL, sent TEXT NOT NULL, problem TEXT NOT NULL,
  id TEXT NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS told(
  me TEXT NOT NULL, peer TEXT NOT NULL, thing TEXT NOT NULL, since REAL NOT NULL, latest REAL NOT NULL,
  at REAL, settled INTEGER NOT NULL DEFAULT 0, said TEXT NOT NULL, PRIMARY KEY(me, peer, thing)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS peers(peer TEXT PRIMARY KEY, said TEXT NOT NULL) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS pulls(
  me TEXT NOT NULL, url TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(me, url)
) STRICT, WITHOUT ROWID;
"""
"""`told.at` is when it was said, -1 if it lies ready for the thread, and 0 is an overlap that was there before anybody could
say it, so it is only listed. So is one without a time: it is too small to interrupt anybody.
`told.settled` is 1 once both have heard from each other, and 2 once they no longer change the same place.
`lines` has the machines by their names in host.toml. `lines.rest` is how long one is left alone after the last try.
`pulls.at` is when a thread was told of a forgotten pull request, with the same -1."""
READY: Final = -1.0
"""What lies ready for a thread that has not read it yet."""
CLASH: Final = "clash"
APART: Final = "apart"
"""What Git says of the lines of two threads that work on one machine. Where nobody can know it nothing is said."""
CROWD: Final = 20
"""More threads than this at one place are named as a crowd. Nobody settles anything with each of them."""
ALIVE_S: Final = 20
"""A look that has not said for so long that it is there was ended."""
SILENT_S: Final = 1800
"""After so long without a word from a machine, a line about a thread there says so."""
HEARS_S: Final = 86_400
"""What a machine said of itself so long ago says nothing about it any more."""
FULL: Final = "its disk is too full:"
"""So begins the answer of a machine that can't take part in the exchange because of that."""
MORE: Final = "see `harness radar`"
_MOST: Final = 3


def validate(raw: Mapping[str, Any]) -> Row:
    """The ``[neighbours]`` table. `ignore` has files that everybody touches, by their name or path, also with ``*``, and with ``#`` one part of a file."""
    if wrong := next((key for key in raw if key != "ignore"), ""):
        raise HarnessError(
            "workspace_policy_invalid", detail={"key": f"neighbours.{wrong}"}
        )
    ignore: object = raw.get("ignore", [])
    if not isinstance(ignore, list) or not all(
        isinstance(one, str) and one and one.isprintable()
        for one in cast(list[object], ignore)
    ):
        raise HarnessError(
            "workspace_policy_invalid", detail={"key": "neighbours.ignore"}
        )
    return {"ignore": ignore}


def store(state: Path) -> Path:
    return state / "neighbours" / "all.sqlite3"


@contextmanager
def writing(state: Path, wait: float = 5) -> Generator[sqlite3.Connection]:
    with migration_view.writing(state, store(state), wait, also=_DDL) as db:
        yield db


@contextmanager
def opened(state: Path, wait: float = 1) -> Generator[sqlite3.Connection | None]:
    with migration_view.opened(store(state), wait) as db:
        yield db


def broken() -> tuple[type[Exception], ...]:
    """What can go wrong with a list that is busy, damaged or closed. Asked for only once something has, because most
    hooks need no store."""
    import sqlite3

    return sqlite3.Error, OSError, ValueError, HarnessError


def why(exc: Exception) -> str:
    """Why the list cannot be shown, for a person."""
    kind = "is busy" if "locked" in str(exc) else "cannot be read"
    return f"The list of who works where {kind} ({type(exc).__name__}). It is made anew by the next look."


def name_here(state: Path) -> str:
    """What the others call this machine in the `[machines.NAME]` of their host.toml. Empty as long as nobody has said it.
    What a machine calls itself often says nothing to anybody, and on a laptop it changes with the network."""
    try:
        with opened(state, 0.1) as db:
            return migration_view.kept(db, "called").get("called", "") if db else ""
    except broken():
        return ""


def name_of(state: Path, address: str) -> str:
    """The machine that calls here from this address, or the address if none has met this one from there."""
    ask = "SELECT m.name FROM kept k, json_each(k.said) a JOIN machines m ON m.id = a.value WHERE k.name = 'comes_from' AND a.key = ?"
    with suppress(*broken()), opened(state, 0.1) as db:
        if db and (row := db.execute(ask, (address,)).fetchone()):
            return row[0]
    return address


def address(peer: str) -> tuple[str, str]:
    machine, _, thread = peer.partition("\t")
    return machine, thread


def since(seconds: float) -> str:
    minutes = int(max(0, seconds)) // 60
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h" if minutes < 2880 else f"{minutes // 1440} days"


ADDRESS: Final = re.compile(r"[\w:%.-]{1,400}")
"""An environment or a thread of T3. Whatever else somebody has written there could end the command that is made of it."""


def send(machine: str, thread: str, state: str) -> str:
    """How to write to a thread, in the form that T3's own tool takes, or that nobody does so now. `state` is how it was last
    heard of. Where nobody knows that, it is empty."""
    from harness_core import threads

    if state == threads.WAITS:
        return HELD
    if state in threads.BY_HAND:
        return "somebody has stopped it, so send it nothing now"
    if state == threads.HANGS:
        return "its turn was asked for and never began, so nobody reads a message there"
    if not (ADDRESS.fullmatch(machine) and ADDRESS.fullmatch(thread)):
        return "its address can't be read"
    return f'`t3_thread_send(threadId="{thread}", environmentId="{machine}")`'


HELD: Final = "it waits for a person, so send it nothing now"
"""T3 refuses a message to a turn that waits for an answer. One that has ended its turn would begin another one past the
question, or stay here although a person has just been asked to move it."""


def _where(things: Collection[Mapping[str, Any]]) -> str:
    """The places by file, no more than fit in a line."""
    files: dict[tuple[str, str], list[str]] = {}
    for thing in things:
        files.setdefault((thing["repo"], thing["path"]), []).append(thing["place"])
    said = [
        f"{migration_view.listed(named)} in {path} ({repo})"
        if (named := sorted(filter(None, places)))
        else f"{path} ({repo})"
        for (repo, path), places in files.items()
    ]
    more = f", and in {len(said) - 2} more files" if len(said) > 2 else ""
    return " and ".join(said[:2]) + more


def called(row: Mapping[str, Any]) -> str:
    """A thread by its own title. Some are a paragraph, and the beginning says what it is about."""
    title = str(row["title"])
    return f'"{title if len(title) <= 90 else title[:89].rstrip() + "…"}"'


def state_of(peer: Mapping[str, Any], now: float) -> str:
    from harness_core import threads

    if peer["finished"]:
        said = "finished"
    elif peer["state"] in threads.BY_HAND:
        said = f"stopped by hand {since(now - peer['last'])} ago"
    elif peer["state"] == threads.HANGS:
        said = f"hanging before its turn began, for {since(now - peer['last'])}"
    elif peer["state"] in ("running", "waiting", "starting", "preparing", "queued"):
        said = peer["state"]
    else:
        said = f"resting for {since(now - peer['last'])}"
    silent = now - peer["heard"]
    return said + (
        f", machine last heard {since(silent)} ago" if silent > SILENT_S else ""
    )


def numbered(thing: Row) -> bool:
    """Whether it is one number for two migrations."""
    return thing["place"].startswith("migration ")


def _lines(things: Collection[Row]) -> str:
    """What Git says of the lines of two threads, and no more than that."""
    if clash := [thing for thing in things if thing.get("lines") == CLASH]:
        return f"Your lines would clash in {_where(clash)}. "
    if all(thing.get("lines") == APART for thing in things):
        return "Git would merge your lines without a clash so far. "
    return ""


def about(things: list[Row], now: float) -> list[str]:
    """What is said about one other thread, in two lines: the place, and how to deal with that thread. The second one is the same for
    its next place, and so it isn't said again (`said_once`)."""
    from harness_core import said_once, threads

    peer, place = things[0], _where(things)
    first = f"Same place, another thread: {called(peer)} on {peer['machine']} ({state_of(peer, now)}) also changes {place}. {_lines(things)}".rstrip()
    to = address(peer["peer"])
    light = all(thing.get("light") for thing in things)
    if peer["finished"]:
        on = f' on the branch "{peer["branch"]}"' if peer["branch"] else ""
        way = f"That thread is done, don't write to it. Its work is not published yet{on}."
        if peer["parent"]:
            who = "If your lines meet, ask" if light else "Ask"
            way += f" {who} the one it worked for: {send(to[0], peer['parent'], peer.get('parent_state', ''))}"
    elif peer["state"] == threads.WAITS:
        when = "If your lines meet, settle it" if light else "Settle it"
        way = f"{when} once that thread goes on, which `harness radar` shows: {HELD}."
    elif peer["state"] in threads.BY_HAND:
        way = "Somebody has stopped it, so send it nothing now. Look at its lines, and settle it once it goes on, which `harness radar` shows."
    elif peer["state"] == threads.HANGS:
        way = "Its turn was asked for and never began, so send it nothing: nobody reads it there. If its lines matter to you, take them from its branch."
    elif light:
        way = f"Write to it only if your lines meet: {send(*to, peer['state'])}"
    else:
        way = (
            "Settle it directly with that thread, and copy the lead only on a decision. "
            + (
                f"Write to it now: {send(*to, peer['state'])}"
                if peer["begins"]
                else f"It has been told to write to you, so answer there. If nothing has come by your next turn: {send(*to, peer['state'])}"
            )
        )
    return [said_once.about(f"{peer['peer']} {place}", first), way]


def _joined(peer: str, thing: str, who: str | None) -> Row:
    return {**json.loads(who or "{}"), **json.loads(thing), "peer": peer}


def _by_peer(things: Iterable[Row]) -> dict[str, list[Row]]:
    """A crowd is no thread, so each place of one stands for itself."""
    found: dict[str, list[Row]] = {}
    for one in things:
        found.setdefault(one["peer"] or f"\t{one['repo']}\t{one['path']}", []).append(
            one
        )
    return found


def slot(thread: str) -> str:
    return f"{hashlib.sha256(thread.encode()).hexdigest()[:32]}.json"


def _news(state: Path) -> Path:
    return store(state).parent / "news"


def lying(state: Path) -> set[str]:
    """The slots of the threads for which something lies ready."""
    try:
        return {name for name in os.listdir(_news(state)) if name.endswith(".json")}
    except FileNotFoundError:
        return set()


def lay(state: Path, ready: Mapping[str, list[Row]], there: Collection[str]) -> None:
    """Lay ready what each thread is to be told. A hook takes it from there, because opening a store is most of its time.

    `there` are the slots that lay ready before. One that says the same is left alone, and one for something that is over
    goes away. When somebody was last heard is not worth writing each time. After a while it is, because it is shown."""
    folder = _news(state)
    if ready:
        files.ensure_private_dir(folder, base=state)
    said = {slot(thread): things for thread, things in ready.items()}
    for name in there - said.keys():
        # harness: allow-private-unlink A slot in our own private state for something that is over.
        (folder / name).unlink(missing_ok=True)

    def calm(things: list[Row]) -> list[Row]:
        return [{**one, "last": 0, "heard": 0} for one in things]

    for name, things in said.items():
        with suppress(OSError, ValueError):
            at = folder / name
            if name in there and 0 <= time.time() - at.stat().st_mtime < SILENT_S / 3:
                if calm(json.loads(at.read_bytes())) == calm(things):
                    continue
        files.atomic_write(folder / name, json.dumps(things).encode(), durable=False)


def take(state: Path, thread: str) -> list[Row]:
    """What lies ready for a thread, for the first one that asks."""
    at = _news(state) / slot(thread)
    mine = f"{at}.{os.getpid()}"
    try:
        os.rename(at, mine)
    except FileNotFoundError:
        return []
    with open(mine, "rb") as file:
        said = file.read()
    # harness: allow-private-unlink The slot in our own private state that this process has just renamed for itself.
    os.unlink(mine)
    return json.loads(said)


def _read(state: Path, thread: str) -> Path:
    return _news(state) / f"{slot(thread)}.read"


def read_at(state: Path, thread: str) -> float:
    """When a thread has read of its pull requests last, for the one that writes it down. Nothing if nobody knows it."""
    mark = _read(state, thread)
    try:
        when = mark.stat().st_mtime
    except FileNotFoundError:
        return 0.0
    # harness: allow-private-unlink A mark in our own private state, for the one process that takes it.
    mark.unlink(missing_ok=True)
    return when


def news(state: Path, me: Collection[str], now: float) -> str:
    """What this thread has not been told yet. It is told once, whichever hook asks first. A crowd isn't told any more, but may
    still lie there from before. Where an answer is expected comes first, and the rest is only named once. When the pull
    requests were read counts for the next day, and the next comparison may be long after that, so it is noted here."""
    said = [one for thread in me for one in take(state, thread)]
    peers = _by_peer(one for one in said if one["peer"])

    def rank(of: list[Row]) -> tuple[bool, ...]:
        number = any(map(numbered, of))
        clash = any(thing.get("lines") == CLASH for thing in of)
        return all(thing.get("light") for thing in of), not number, not clash

    first = sorted(peers.values(), key=rank)
    out = [line for things in first[:_MOST] for line in about(things, now)]
    if len(peers) > _MOST:
        out.append(
            f"{len(peers) - _MOST} more threads change the same places as you: {MORE}."
        )
    if forgotten := [one for one in said if one.get("pull")]:
        from harness_core import pulls

        out += pulls.told(forgotten, now)
        for thread in me:
            _read(state, thread).touch(0o600)
    return "\n".join(out)


def once(
    state: Path, me: str, held: Iterable[tuple[str, str, bool]], now: float
) -> set[tuple[str, str]]:
    """Of the files that others hold on this machine by their claims, those that are to be said now.

    Each has the thread, the file and whether both work in one folder. Where they do, it is said at once, and once.
    Otherwise a look finds out whether they change the same place. Without a list, or without looks, all are said, as
    before there was one."""
    rows = {(peer, path): here for peer, path, here in held}
    if not _t3(me) or not store(state).is_file():
        return {*rows}
    try:
        with writing(state, 0.1) as db:
            ask = "SELECT max(at) FROM kept WHERE name = 'here'"
            last: float | None = db.execute(ask).fetchone()[0]
            if last is None or not 0 <= now - last < SILENT_S:
                return {*rows}
            asked = json.dumps(
                [
                    [f"claim\t{peer}", path]
                    for (peer, path), here in rows.items()
                    if here or not _t3(peer)
                ]
            )
            add = """INSERT INTO told SELECT ?1, value ->> 0, value ->> 1, ?2, ?2, ?2, 2, '{}' FROM json_each(?3)
                      WHERE 1 ON CONFLICT(me, peer, thing) DO NOTHING RETURNING peer, thing"""
            new = db.execute(add, (me, now, asked)).fetchall()
    except broken():
        return {*rows}
    return {(peer.partition("\t")[2], path) for peer, path in new}


def _t3(thread: str) -> bool:
    return thread.startswith(("mcp:", "thread:", "node:"))


def begin() -> None:
    """Look again in the background. Whoever started it does not wait."""
    migration_view.away("from harness_core.neighbours_look import reader; reader()")


def wants(state: Path, folder: str, now: float) -> bool:
    """Note that something may have changed in a folder, and say whether a look is to be started for it.

    One look takes all folders that were noted meanwhile. So of many threads that ask at one moment one starts it. The note
    comes first, so that whoever ends at this moment either has it or isn't taken for alive."""
    notes(state, folder)
    return starts(state, now)


def notes(state: Path, folder: str) -> None:
    beside = store(state).parent
    note = beside / "asked" / hashlib.sha256(folder.encode()).hexdigest()[:32]
    if not note.exists():
        files.ensure_private_dir(note.parent, base=state)
        fresh = f"{note}.{os.getpid()}"
        with open(fresh, "w") as file:
            file.write(folder)
        os.rename(fresh, note)


def _alive(state: Path) -> Path:
    return store(state).parent / "alive"


def starts(state: Path, now: float) -> bool:
    """Whether somebody has to start a look. Of all that ask at one moment it is one."""
    mark = _alive(state)
    try:
        if 0 <= now - mark.stat().st_mtime < ALIVE_S:
            return False
        # harness: allow-private-unlink The mark in our own private state of a look that was ended from outside.
        mark.unlink()
    except FileNotFoundError:
        pass
    try:
        os.close(os.open(mark, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        return False
    os.utime(mark, (now, now))
    return True


def alive(state: Path) -> None:
    """Whoever looks says so again and again, and with which process."""
    mark = _alive(state)
    try:
        if time.time() - mark.stat().st_mtime < ALIVE_S / 4 and mark.stat().st_size:
            return
    except FileNotFoundError:
        pass
    mark.write_text(str(os.getpid()))


def goes_on(state: Path) -> None:
    """Before something that takes a while. Only whoever stays has said that it is here, and only that one says it again."""
    mark = _alive(state)
    with suppress(FileNotFoundError):
        if mark.read_text() == str(os.getpid()):
            os.utime(mark)


def leaves(state: Path) -> None:
    # harness: allow-private-unlink The mark in our own private state of the look that ends here.
    _alive(state).unlink(missing_ok=True)


def noted(state: Path) -> list[Path]:
    folder = store(state).parent / "asked"
    return (
        [note for note in folder.iterdir() if not note.suffix]
        if folder.is_dir()
        else []
    )


def asked(state: Path) -> list[str]:
    """The folders that were noted since the last look. Each note is gone before it is read, so whoever notes the folder from
    then on leaves a new one, and nothing falls in between."""
    found: list[str] = []
    for note in noted(state):
        mine = f"{note}.{os.getpid()}"
        os.rename(note, mine)
        with open(mine) as file:
            found.append(file.read())
        # harness: allow-private-unlink A note in our own private state that this process has renamed for itself.
        os.unlink(mine)
    return found


def _handed(state: Path) -> Path:
    return store(state).parent / "compare"


def hands_over(state: Path, now: float) -> bool:
    """Leave the comparing to the process that looks here, if there is one: it has read nearly all of it already. The word for
    it is left before the mark is looked at: whoever ends takes away their mark first, and then looks whether the word is
    there."""
    mark = _alive(state)
    try:
        if not 0 <= now - mark.stat().st_mtime < ALIVE_S:
            return False
        _handed(state).touch(0o600)
        return mark.exists()
    except FileNotFoundError:
        return False


def leaves_over(state: Path) -> None:
    """Something is to be compared again by the next one that looks here, also if nobody does just now."""
    _handed(state).touch(0o600)


def handed_over(state: Path) -> bool:
    try:
        # harness: allow-private-unlink A mark in our own private state, for the one process that takes it.
        _handed(state).unlink()
    except FileNotFoundError:
        return False
    return True


def switched_on() -> bool:
    """The same switch as for the rest of the radar."""
    return os.environ.get("HARNESS_RADAR", "1").strip().lower() not in (
        "0",
        "false",
        "off",
        "no",
    )


_CHANGES: Final = frozenset(
    "Bash Edit MultiEdit Write NotebookEdit apply_patch shell exec_command run_command write_file edit_file".split()
)
"""Tools that can change a file. All others only read, so nobody has to look after them."""


def _call(payload: Mapping[str, Any]) -> Row:
    """The call of a tool as Antigravity has it."""
    call: object = payload.get("toolCall")
    return cast(Row, call) if isinstance(call, dict) else {}


def _edited(payload: Mapping[str, Any], folder: str) -> Path:
    """The folder of the file that was edited, where the hook knows it. A shell command can have changed any. Only a patch has
    to be read, and most hooks have no time to load what can do that."""
    if payload.get("tool_name") == "apply_patch":
        from harness_core import radar

        found = radar.edited_paths(dict(payload))
    else:
        args = payload.get("tool_input") or _call(payload).get("args")
        said = cast(Row, args) if isinstance(args, dict) else {}
        found = [said.get(key) for key in ("file_path", "notebook_path", "Path")]
    files_ = [one for one in found if isinstance(one, str) and one]
    return Path(folder, files_[0]).parent if len(files_) == 1 else Path(folder)


def at_event(payload: Mapping[str, Any], state: Path, tells: bool = True) -> str:
    """For a hook of a T3 thread. Whatever goes wrong or takes long here, the turn goes on without this text.

    Without `tells` nobody would read what is said now, so it waits for the next hook. A helper inside the turn has no address
    of its own, and its thread would never read what it was told."""
    me = os.environ.get("T3CODE_THREAD_ID", "")
    folders: object = payload.get("workspacePaths")
    folder = payload.get("cwd") or (
        next(iter(cast(list[object], folders)), "") if isinstance(folders, list) else ""
    )
    if not me or not isinstance(folder, str) or not folder or not switched_on():
        return ""
    tool = payload.get("tool_name") or _call(payload).get("name")
    root = payload.get("rootConversationId")
    helper = payload.get("agent_id") or (root and root != payload.get("conversationId"))

    def said() -> str:
        """First the note. If it can't be written, what lies ready stays there."""
        now = time.time()
        if not tool or tool in _CHANGES:
            if wants(state, str(_edited(payload, folder).resolve()), now):
                begin()
        return news(state, [me], now) if tells and not helper else ""

    return migration_view.in_time(said, "Other threads")


def named(rows: Iterable[tuple[Any, ...]], now: float) -> list[str]:
    said: list[str] = []
    for name, heard, many in rows:
        ago = now - heard
        when = "" if ago < 60 else f", heard {since(ago)} ago"
        said.append(f"{name} {many} threads{when}")
    return said


def overview(state: Path, me: Collection[str], now: float) -> Row:
    """For `harness radar` and `harness brief`: every machine, and what this thread shares with others. A list that cannot
    be read stops nobody: then `trouble` says why."""
    try:
        return _overview(state, me, now)
    except broken() as exc:
        nothing: Row = {"machines": [], "not_reached": [], "overlaps": [], "queues": []}
        return {**nothing, "waiting_here": 0, "trouble": why(exc)}


def _overview(state: Path, me: Collection[str], now: float) -> Row:
    with opened(state, 0.1) as db:
        if not db:
            return {}
        kept = migration_view.kept(db, "counts", "here", "unread", "waits", "full")
        machines = db.execute(
            "SELECT id, name, heard FROM machines ORDER BY name"
        ).fetchall()
        problems = db.execute(
            "SELECT name, problem, tried FROM lines WHERE problem <> '' ORDER BY name"
        ).fetchall()
        mine = db.execute(
            """SELECT t.peer, t.said, p.said, t.at, t.settled FROM told t LEFT JOIN peers p ON p.peer = t.peer
                WHERE t.me IN (SELECT value FROM json_each(?)) AND t.settled < 2 ORDER BY t.latest DESC""",
            (json.dumps(sorted(me)),),
        ).fetchall()
        waiting = db.execute(
            """SELECT count(DISTINCT me || peer) FROM told WHERE at > 0 AND settled = 0 AND peer <> ''
                AND coalesce(said ->> 'light', 0) = 0"""
        ).fetchone()[0]
    here, counts = kept.get("here", {}).get("id", ""), kept.get("counts", {})
    unread: dict[str, list[str]] = kept.get("unread", {})
    heard_ = {id_: (name, now if id_ == here else at) for id_, name, at in machines}
    waits: list[Row] = [
        {**row, "machine": name, "heard": at}
        for row in kept.get("waits", [])
        for name, at in [heard_.get(row["environment"], (row["environment"], now))]
    ]
    return {
        "trouble": "",
        "machines": [
            dict(
                id=id_,
                name=name,
                heard=now if id_ == here else heard,
                threads=counts.get(id_, 0),
                here=id_ == here,
                unread=unread.get(id_, []),
                full=kept.get("full", {}).get(id_, ""),
            )
            for id_, name, heard in machines
        ],
        "not_reached": [dict(name=n, problem=p, tried=t) for n, p, t in problems],
        "overlaps": [
            {**_joined(peer, thing, who), "told": at, "settled": bool(settled)}
            for peer, thing, who, at, settled in mine
        ],
        "waiting_here": waiting,
        "queues": waits,
    }


def _waits(thing: Row) -> bool:
    """It was told, and the two have not talked about it yet. Where they need not, nobody waits."""
    told = thing["peer"] and thing["told"] and not thing.get("light")
    return bool(told and not thing["settled"])


def short(found: Row, now: float, always: bool = True) -> list[str]:
    """The same in one or two lines, for a brief. Without `always` only what this thread should know."""
    if not found:
        return []
    others = [
        (m["name"], m["heard"], m["threads"])
        for m in found["machines"]
        if not m["here"]
    ]
    names = [line["name"] for line in found["not_reached"]]
    names += [m["name"] for m in found["machines"] if m["unread"]]
    out = (
        ["Other machines: " + " · ".join(named(others, now)) + "."]
        if others and always
        else []
    )
    if found["trouble"] and always:
        out.append(found["trouble"])
    if names and always:
        out.append(
            f"Threads on {migration_view.listed([*dict.fromkeys(names)])} may be missing here, {MORE}."
        )
    if waits := [*_by_peer(filter(_waits, found["overlaps"])).values()]:
        from harness_core import threads

        first, rest = waits[0], len(waits) - 1
        with_ = threads.one_line(first[0]["title"], 50)
        and_ = f", and with {rest} more" if rest else ""
        out.append(
            f'Not settled yet: {first[0]["path"]} with "{with_}"{and_} ({MORE}).'
        )
    return out


def full(found: Row, now: float) -> list[str]:
    """The disks of other machines that are too full, where nobody was told. What was heard long ago says nothing any more:
    such a machine is named as not reached."""
    of = {
        m["name"]: m["full"]
        for m in found.get("machines", [])
        if m["full"] and not m["here"] and 0 <= now - m["heard"] < HEARS_S
    }
    of |= {
        line["name"]: line["problem"].removeprefix(FULL).strip()
        for line in found.get("not_reached", [])
        if line["problem"].startswith(FULL) and 0 <= now - line["tried"] < HEARS_S
    }
    return [
        f"Disk of {name}, where nobody has heard it: {why} Tell your user."
        for name, why in of.items()
    ]


def render(found: Row, now: float, most: int = 5) -> list[str]:
    """The lines about all machines. Nothing where no list was ever made."""
    if not found:
        return []
    rows = [(m["name"], m["heard"], m["threads"]) for m in found["machines"]]
    out = [found["trouble"]] if found["trouble"] else []
    out += ["All machines: " + " · ".join(named(rows, now))] if rows else []
    out += [f"  {m['name']}: {why}" for m in found["machines"] for why in m["unread"]]
    for line in found["not_reached"]:
        out.append(
            f"Not reached: {line['name']} ({line['problem']}), tried {since(now - line['tried'])} ago"
        )
    from harness_core import waiting

    out += full(found, now)
    out += waiting.render(found["queues"], now)
    peers = _by_peer(found["overlaps"])
    if peers:
        out.append(f"Same place as you: {len(peers)} other thread(s)")
    # What is to be settled comes first. Most threads of a large project share something small with many others.
    for things in sorted(peers.values(), key=lambda of: not any(map(_waits, of)))[
        :most
    ]:
        one = things[0]
        known = (
            "not answered yet"
            if any(map(_waits, things))
            else "settled"
            if any(t["settled"] and t["told"] is not None for t in things)
            else "a small part"
            if any(t["told"] is None or t.get("light") for t in things)
            else "there before you were told"
        )
        if one.get("crowd"):
            out.append(
                f"  * {one['crowd']} threads: {_where(things)} · what everybody touches belongs in `[neighbours] ignore`"
                " of the project's .harness.toml"
            )
            continue
        known += " · " + said.strip(" .") if (said := _lines(things)) else ""
        way = (
            "finished, don't write there"
            if one["finished"]
            else send(*address(one["peer"]), one["state"])
        )
        out.append(
            f"  * {called(one)} on {one['machine']}: {_where(things)} · {known} · {way}"
        )
    if len(peers) > most:
        out.append(f"  * {len(peers) - most} more: harness radar --json")
    return out
