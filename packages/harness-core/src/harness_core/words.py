"""What became of each word of the owner.

T3 keeps whatever the owner types, and a summary mostly keeps it too. What nobody keeps is what became of it. So that
stands here, and no more: a word is known by its thread and by the time at which it was typed, and its text is read from
T3 whenever somebody asks. T3 gives a message a new ID on another machine, and leaves its time as it was.

Several words can be about one matter, and one word about several. Whatever is said of a matter is added behind what was
said before, and the last one counts. Nothing is closed by itself.

The list stays on the machine where the thread is. Other machines get numbers, never a text.

Every step of every agent loads this file, and all that is said between two steps has half a second together. So what only
a shown text needs is loaded where it is shown."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import zlib
from collections import defaultdict
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from datetime import UTC, datetime, tzinfo
from functools import cache, partial
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from harness_core import files, migration_view, neighbours, paths, t3_runs, threads
from harness_core.errors import HarnessError

if TYPE_CHECKING:
    from harness_core import desk, given_to, promised

HEARD: Final = "heard"
WORKING: Final = "working"
WAITS: Final = "waits"
DONE: Final = "done"
DROPPED: Final = "dropped"
OFF: Final = "off"
STATES: Final[Mapping[str, str]] = {
    WAITS: "Waits for the owner",
    DROPPED: "Dropped",
    OFF: "Built, but switched off",
    WORKING: "Being worked on",
    HEARD: "Heard, not begun",
    DONE: "Done",
}
"""In the order in which the owner reads them."""
UNSEEN: Final = "unseen"
"""Somebody has said `done`, and not what was seen where people use it. Nobody says this state, and it is open."""
_CALLED: Final = {**STATES, UNSEEN: "Finished, not seen yet"}
OVER: Final = (DONE, DROPPED)
"""After these nothing more comes. Each stays in the list for a day, and what was dropped counts there as something for
the owner, because they have to hear it."""
AGAIN_S: Final = 600
DAY_S: Final = 86_400
TITLE: Final = 120
SAID: Final = 400
MONTH_S: Final = 30 * DAY_S
_LONG: Final = 1500
"""Of a longer word the beginning is brought back after a summary, with the command that shows the rest."""
_AFTER: Final = 2500
_START: Final = 160
"""So much comes back after a summary, and so much of each word. The summary itself holds what the owner has written, so here it
is only what nobody has said anything of yet. Until 26 Dec 2026 it was up to 9,000 letters, and sometimes twice."""
_READ: Final = 4000
"""So much of a word is looked through between two steps. Somebody can paste a whole log, and the search for passwords in
that takes as long as all that is said there may take together."""
_STEP_S: Final = 0.1
"""So long a step waits for a list that somebody is writing in. No signal ends such a wait. The next look tries again."""
_VAULT_SAYS: Final = 600
"""So much room has what the vault says of a password. With less it is asked at a later step."""

_MESSAGES: Final = "orchestration_v2_projection_messages"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_THREADS: Final = "orchestration_v2_projection_threads"
_RUNS: Final = "orchestration_v2_projection_runs"
_PROJECTS: Final = "projection_projects"
_TEXT: Final = "TEXT"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _MESSAGES: dict.fromkeys(
        (
            *("message_id", "thread_id", "role"),
            *("created_at", "updated_at", "payload_json"),
        ),
        _TEXT,
    ),
    _ITEMS: dict.fromkeys(("thread_id", "type", "status", "updated_at"), _TEXT),
    _THREADS: dict.fromkeys(
        ("thread_id", "project_id", "title", "payload_json"), _TEXT
    ),
    _RUNS: {
        **dict.fromkeys(("thread_id", "status", "requested_at"), _TEXT),
        **{"payload_json": _TEXT, "ordinal": "INTEGER"},
    },
    _PROJECTS: dict.fromkeys(("project_id", "title", "workspace_root"), _TEXT),
}
_INDEXES: Final = {
    # Only what somebody wrote to a thread is in this one.
    _MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id"),
    _MESSAGES + "_thread_created_idx": ("thread_id", "created_at", "message_id"),
    _ITEMS + "_thread_type_idx": ("thread_id", "type", "status"),
    _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal"),
}
_FUNCTIONS: Final = ("coalesce", "glob", "json_extract", "json_valid", "max")


def _json(row: str, *names: str) -> str:
    wanted = ", ".join(f"'$.{name}'" for name in names)
    return f"CASE WHEN json_valid({row}.payload_json) THEN json_extract({row}.payload_json, {wanted}) END"


# Agents and T3 itself also write in the owner's role, and T3 says who made a message. That alone is not enough: whatever
# comes in with a thread from another machine stands there as the owner's, from the source `server`. An answer on a card
# that T3 has shown, and a prompt that comes by a schedule, are the owner's as well, some of them even from the source
# `web`. Whoever asked has the answer already, and nobody has typed the prompt just now.
TYPED: Final = f"""json_valid(m.payload_json) AND coalesce({_json("m", "createdBy")}, 'user') = 'user'
       AND coalesce({_json("m", "creationSource")}, 'web') NOT IN ('server', 'mcp', 'provider')
       AND NOT (m.message_id GLOB 'async-answer:*' OR m.message_id GLOB 'approval-feedback:*'
                OR m.message_id GLOB 'scheduled-task-message:*' OR {_json("m", "scheduledTaskId")} IS NOT NULL)"""
BROUGHT: Final = f"""json_valid(m.payload_json) AND coalesce({_json("m", "createdBy")}, 'user') = 'user'
       AND {_json("m", "creationSource")} = 'server'
       AND NOT (m.message_id GLOB 'async-answer:*' OR m.message_id GLOB 'approval-feedback:*')"""
"""What came in with a thread from another machine. T3 no longer says whose it is."""
_BY_AGENT: Final = f"""coalesce({_json("m", "senderThreadId")}, {_json("m", "linkedSender.threadId")},
       {_json("m", "delegatedCompletion")}) IS NOT NULL"""
# By when a message came in, because its own time is that of the owner's device.
_NEW: Final = f"""
    SELECT m.updated_at, m.created_at, {TYPED}, {_json("m", "text")}, {_BY_AGENT}
      FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.updated_at >= ? AND m.role = 'user' ORDER BY m.updated_at
"""
_EARLIER: Final = f"""
    SELECT m.created_at, {_json("m", "text")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user' AND {TYPED} ORDER BY m.updated_at DESC
"""
# Among the last 2,000 that came in, from whomever: a lead can have many thousands from its helpers.
_LAST: Final = f"""
    SELECT m.created_at, {_json("m", "text")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ?1 AND m.role = 'user' AND {TYPED} AND m.updated_at >= coalesce((
           SELECT n.updated_at FROM {_MESSAGES} n INDEXED BY {_MESSAGES}_latest_user_idx
            WHERE n.thread_id = ?1 AND n.role = 'user' ORDER BY n.updated_at DESC LIMIT 1 OFFSET 2000), '')
     ORDER BY m.updated_at DESC LIMIT ?2
"""
# Only once for each thread, and only the last ones: a long conversation can have thousands.
_WROTE: Final = f"""
    SELECT max(m.agent) FROM (
      SELECT {_BY_AGENT} AS agent FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
       WHERE m.thread_id = ? AND m.role = 'user' ORDER BY m.updated_at DESC LIMIT 200) m
"""
_SAID: Final = f"""
    SELECT m.thread_id, m.created_at, {_json("m", "text", "attachments")}
      FROM json_each(?1) k CROSS JOIN {_MESSAGES} m INDEXED BY {_MESSAGES}_thread_created_idx
     WHERE m.thread_id = json_extract(k.value, '$[0]') AND m.created_at = json_extract(k.value, '$[1]') AND m.role = 'user'
"""
# After each of these an agent has only what somebody has written down for it.
_BREAK: Final = f"""
    SELECT i.type, max(i.updated_at) FROM {_ITEMS} i INDEXED BY {_ITEMS}_thread_type_idx
     WHERE i.thread_id = ? AND i.type IN ('compaction', 'handoff') AND i.status = 'completed' GROUP BY i.type
"""
# One that waited in the queue begins later than it was asked for, and a short one can be over before anybody looks.
_FRESH: Final = f"""
    SELECT max(r.began) FROM (
      SELECT CASE WHEN {_json("r", "freshContext")} = 1 THEN coalesce({_json("r", "startedAt")},
             CASE WHEN r.status IN ('running', 'waiting') THEN r.requested_at END) END AS began
        FROM {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
       WHERE r.thread_id = ? AND r.status <> 'queued' ORDER BY r.ordinal DESC LIMIT 20) r
"""
_WHERE: Final = f"""
    SELECT t.thread_id, t.project_id, p.title, p.workspace_root, t.title,
           {_json("t", "archivedAt", "deletedAt", "settledOverride", "handoff.state", "worktreePath", "lineage.parentThreadId")}
      FROM json_each(?1) k CROSS JOIN {_THREADS} t LEFT JOIN {_PROJECTS} p ON p.project_id = t.project_id
     WHERE t.thread_id = k.value
"""

# The newest turn of a thread, also of one that is closed by now.
BEGAN: Final = f"""
    SELECT k.value, (SELECT {threads.started("r")} FROM {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
                      WHERE r.thread_id = k.value AND {threads.began("r")} ORDER BY r.ordinal DESC LIMIT 1) FROM json_each(?) k
"""
_FORM: Final = 5
"""One more for each table or column that comes to these."""
_DDL: Final = """
CREATE TABLE IF NOT EXISTS threads(
 thread TEXT PRIMARY KEY, read TEXT NOT NULL, shown TEXT NOT NULL, told REAL NOT NULL, leads INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS words(
 thread TEXT NOT NULL, at TEXT NOT NULL, came TEXT NOT NULL, closed INTEGER NOT NULL, PRIMARY KEY(thread, at)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS words_came ON words(thread, came);
CREATE TABLE IF NOT EXISTS listed(
 thread TEXT NOT NULL, at TEXT NOT NULL, until REAL NOT NULL, PRIMARY KEY(thread, at)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS listed_until ON listed(until);
CREATE TABLE IF NOT EXISTS matters(id INTEGER PRIMARY KEY, title TEXT NOT NULL, thread TEXT NOT NULL, project TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS about(
 matter INTEGER NOT NULL, thread TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY(matter, thread, at)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS notes(
 id INTEGER PRIMARY KEY, matter INTEGER NOT NULL, at REAL NOT NULL, state TEXT NOT NULL, said TEXT NOT NULL, who TEXT NOT NULL,
 seen TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS notes_matter ON notes(matter, id);
CREATE INDEX IF NOT EXISTS about_word ON about(thread, at);
CREATE TABLE IF NOT EXISTS unhanded(thread TEXT PRIMARY KEY, since TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS heirs(thread TEXT NOT NULL, old TEXT NOT NULL, PRIMARY KEY(thread, old)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS brought(
 thread TEXT NOT NULL, at TEXT NOT NULL, said TEXT NOT NULL, PRIMARY KEY(thread, at)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS packed(
 thread TEXT NOT NULL, at TEXT NOT NULL, of TEXT NOT NULL, said TEXT NOT NULL, PRIMARY KEY(thread, at, of)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS going(thread TEXT PRIMARY KEY, called TEXT NOT NULL, at REAL NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS arrived(move TEXT PRIMARY KEY, thread TEXT NOT NULL, at TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS given(
 matter INTEGER PRIMARY KEY, machine TEXT NOT NULL, thread TEXT NOT NULL, called TEXT NOT NULL, at REAL NOT NULL, who TEXT NOT NULL,
 began REAL NOT NULL);
CREATE TABLE IF NOT EXISTS went(
 thread TEXT PRIMARY KEY, machine TEXT NOT NULL, there TEXT NOT NULL, at REAL NOT NULL) WITHOUT ROWID;
"""
"""`threads.read` is up to when T3 was read, `shown` the last break after which the open words were brought back, and
`told` when somebody was last asked for a note. `words.at` is the time of the owner's device, and `came` that of T3.
`closed` is 1 for one that needs no note. `listed` keeps a name shown by --words until it expires, without recording a new
arrival or closing an open word. `notes.seen` is what was seen where people use it. It is empty for a `done` from
before anybody asked for that, which counts as it did. `brought` has the text of words that came here with a thread that
has moved, where T3 may have left them out. `going` has the threads that can go at any moment, with what this machine is called and
when somebody last looked, and `packed` the text of the words of such a thread, `of`. `arrived` has the moves that brought a
list here, so that none is taken in twice, and `went` the threads whose list is on another machine now, or with another
thread here if `machine` is empty. What stood here stays, and is no longer counted here.
`heirs.thread` has read what the finished thread `old` has left open. `unhanded` says since when a thread has something
typed in it that did not go to the vault yet, because `harness desk` has read it first."""

type Word = tuple[str, str]
"""A thread, and the time at which it was typed there."""


class Matter(NamedTuple):
    id: int
    title: str
    thread: str
    project: str
    state: str
    said: str
    at: float
    words: list[Word]
    seen: str = ""


class Place(NamedTuple):
    """Where a thread is, as T3 has it."""

    project: str
    title: str
    root: str
    called: str
    gone: bool
    """Settled, archived, deleted, or on another machine by now. Nobody reads anything there any more."""
    left: bool
    """On another machine by now."""
    main: bool
    """In the folder of the project itself, and nobody's child. That is where a lead works."""


# ---- What is kept -------------------------------------------------------------------------------------------------------


def store(state: Path) -> Path:
    return state / "words" / "all.sqlite3"


def _any(state: Path) -> bool:
    """Whether anything was ever kept here, or has come from another machine."""
    return store(state).parent.is_dir()


@contextmanager
def _own_errors() -> Generator[None]:
    """Nobody is to look for the fault in T3 when it is here."""
    try:
        yield
    except sqlite3.Error as exc:
        raise HarnessError("words_store_unreadable") from exc


@contextmanager
def _writing(state: Path, wait: float = 5) -> Generator[sqlite3.Connection]:
    """Nobody can say again what is lost here, so each change is on the disk before anybody hears of it."""
    at = store(state)
    files.ensure_private_dir(at.parent, base=state)
    with (
        _own_errors(),
        closing(
            files.open_sqlite(at, write=True, timeout=wait, isolation_level=None)
        ) as db,
    ):
        files.share_sqlite(db)
        db.execute("PRAGMA synchronous=FULL")
        at.chmod(0o600)
        db.executescript(f"BEGIN IMMEDIATE;{_DDL}")
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] < _FORM:
                # An older --words put closed names with no arrival in words. Give them one month
                # from the upgrade, even if an older writer sets the form back between two commands.
                db.execute(
                    """INSERT OR IGNORE INTO listed SELECT thread, at, ? FROM words
                       WHERE came = '' AND closed AND NOT EXISTS
                         (SELECT 1 FROM threads t WHERE t.thread = words.thread AND t.leads)""",
                    (time.time() + MONTH_S,),
                )
                db.execute(f"PRAGMA user_version = {_FORM}")
            if not db.execute("SELECT 1 FROM pragma_table_info('notes') WHERE name = 'seen'").fetchone():  # fmt: skip
                db.execute("ALTER TABLE notes ADD COLUMN seen TEXT NOT NULL DEFAULT ''")
            yield db
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")


@contextmanager
def _opened(state: Path, wait: float = 1) -> Generator[sqlite3.Connection | None]:
    at = store(state)
    if not at.is_file():
        yield None
        return
    with _own_errors(), files.connection(at, wait) as db:
        if not db.execute("SELECT 1 FROM sqlite_schema").fetchone():
            yield None
            return
        if db.execute("PRAGMA user_version").fetchone()[0] >= _FORM:
            yield db
            return
    # A harness from before has made it, without the tables that came since. Whoever only reads would never get them.
    with _writing(state, wait):
        pass
    with _own_errors(), closing(files.open_sqlite(at, timeout=wait)) as db:
        yield db


class Unread(HarnessError):
    """T3 is not there, is busy or has another form."""


@contextmanager
def _t3() -> Generator[Any]:
    try:
        with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
            yield db
    except sqlite3.Error:
        raise Unread("t3_run_lookup_failed") from None
    except HarnessError as exc:
        if exc.code.startswith("t3_run_"):
            raise Unread(exc.code) from None
        raise


def _where(t3: Any, ids: Iterable[str]) -> dict[str, Place]:
    found: dict[str, Place] = {}
    for id_, project, title, root, called, about in t3.execute(
        _WHERE, (json.dumps(sorted({*ids})),)
    ).fetchall():
        archived, deleted, settled, away, folder, parent = json.loads(
            about or "[null, null, null, null, null, null]"
        )
        gone = bool(archived or deleted or settled == "settled" or away == "departed")
        found[id_] = Place(
            project=str(project or ""),
            title=threads.one_line(title, 80),
            root=str(root or ""),
            # So T3 calls each one whose entry somebody has deleted, and that names none of them.
            called="" if called == "Deleted thread" else threads.one_line(called, 90),
            gone=gone,
            left=away == "departed",
            main=not folder and not parent,
        )
    return found


def places_of(ids: Collection[str], wait: float) -> dict[str, Place]:
    """The project of each local thread, including those T3 has removed from its open list."""
    # Older stores may lack the message and turn indexes used for a note. This lookup needs neither.
    tables = {table: _COLUMNS[table] for table in (_THREADS, _PROJECTS)}
    with t3_runs.table_reader(
        tables, {}, functions=("json_valid", "json_extract"), wait=min(wait, 0.25)
    ) as db:
        return _where(db, ids)


def _known(state: str) -> str:
    """A newer harness can have a state that nobody knows here. It is open then."""
    return state if state in _CALLED else HEARD


def _matters(
    db: sqlite3.Connection, ids: Collection[int] | None = None
) -> list[Matter]:
    """Each with its last note, the oldest first."""
    only = "" if ids is None else " WHERE m.id IN (SELECT value FROM json_each(?))"
    given = () if ids is None else (json.dumps([*ids]),)
    rows = db.execute(
        "SELECT m.id, m.title, m.thread, m.project, n.state, n.said, n.at, n.seen FROM matters m JOIN notes n ON n.id ="
        f" (SELECT max(x.id) FROM notes x WHERE x.matter = m.id){only} ORDER BY m.id",
        given,
    ).fetchall()
    words: dict[int, list[Word]] = defaultdict(list)
    for matter, thread, at in db.execute(
        "SELECT matter, thread, at FROM about ORDER BY at"
    ).fetchall():
        words[matter].append((thread, at))
    return [
        Matter(id_, title, thread, project, _known(state), said, at, words[id_], seen)
        for id_, title, thread, project, state, said, at, seen in rows
    ]


def _listed(one: Matter, now: float) -> bool:
    return one.state not in OVER or now - one.at < DAY_S


def _without(db: sqlite3.Connection, of: Collection[str] | None = None) -> list[Word]:
    """The words that nobody has said anything of, the oldest first. Of these threads, or else of all leads that are still
    here: in a conversation without another agent nobody keeps this."""
    those = "SELECT value FROM json_each(?)"
    if of is None:
        those = (
            "SELECT thread FROM threads WHERE leads = 1 EXCEPT SELECT thread FROM went"
        )
    return [
        (thread, at)
        for thread, at in db.execute(
            f"SELECT w.thread, w.at FROM words w WHERE w.thread IN ({those}) AND NOT w.closed AND NOT EXISTS"
            " (SELECT 1 FROM about a WHERE a.thread = w.thread AND a.at = w.at) ORDER BY w.at",
            () if of is None else (json.dumps([*of]),),
        ).fetchall()
    ]


# ---- A word -------------------------------------------------------------------------------------------------------------


def _sum(word: Word) -> str:
    return hashlib.sha256(word[1].encode()).hexdigest()


def handles(words: Iterable[Word]) -> dict[Word, str]:
    """A short name for each of these words: as many letters as it takes to tell them apart, and at least four."""
    of = {word: _sum(word) for word in words}
    size = 4
    while size < 64 and len({one[:size] for one in of.values()}) < len({*of.values()}):
        size += 1
    return {word: one[:size] for word, one in of.items()}


class _Text(NamedTuple):
    plain: str
    files: str
    """Under which name a password lies that was taken out, and each picture and file by its path, one in a line."""
    begins: str
    size: int
    """How many letters there are in all."""

    @property
    def whole(self) -> str:
        return "\n".join(filter(None, (self.plain, self.files))) or "(empty)"


_LINK: Final = re.compile(r"!?\[([^\]\n]*)\]\((t3-(?:context|citation)://[^)\s]*)\)")
_NO_TEXT: Final = "(T3 no longer has this message)"
_GONE: Final = _Text(_NO_TEXT, "", _NO_TEXT, len(_NO_TEXT))


def _files() -> dict[str, str]:
    """Where T3 keeps what was attached, by its ID. An ending comes after that."""
    folder = paths.t3_home() / "userdata" / "attachments"
    with suppress(OSError):
        return {name: str(folder / name) for name in os.listdir(folder)}
    return {}


def plain(text: str) -> tuple[str, str]:
    """A word without T3's own addresses in it, and what it quotes. The quoted text stands in such an address, written in a
    way in which no rule would find a password."""
    from urllib.parse import parse_qs, urlsplit

    quoted: list[str] = []

    def link(found: re.Match[str]) -> str:
        if found[2].startswith("t3-citation:"):
            quoted.extend(parse_qs(urlsplit(found[2]).query).get("text", ()))
            return "[quotation]"
        return "[picture]" if "/image/" in found[2] else f"[file {found[1]}]"

    return _LINK.sub(link, text).strip(), "\n".join(quoted)


def _shown(
    text: str,
    attached: Sequence[Mapping[str, Any]],
    files_: Callable[[], Mapping[str, str]] = dict,
    on: str = "",
    most: int = 0,
    names: Callable[[], Collection[str]] = tuple,
) -> _Text:
    """A word as somebody reads it who was not there. A summary keeps no picture, so each one is named with its file. For
    another machine also with the name of this one, because T3 takes no picture along."""
    from harness_core.history_t3 import ATTACHMENT_ONLY

    text = "" if text.strip() == ATTACHMENT_ONLY else text
    size = len(text)
    typed = text[:most] if most else text
    text = credential_text_without(typed)
    lying = ", ".join(names()) if text != typed else ""
    if lying:
        # On another machine it stands there as it was when the thread left. The vault can have another name for it later.
        lying = f"[It {f'lay on {on}' if on else 'lies'} in the vault as {lying}]"
    lies: Mapping[str, str] = files_() if attached else {}

    said, _ = plain(text)
    named: list[str] = []
    for one in attached:
        id_, kind = str(one.get("id") or ""), one.get("type")
        mine = (one for name, one in lies.items() if name.partition(".")[0] == id_)
        at = next(mine, "") if id_ else ""
        what = "Picture" if kind == "image" else "File"
        named.append(f"[{what}{on and f' on {on}'}: {at or 'T3 no longer has it'}]")
    alone = "[picture]" if any("[Picture" in one for one in named) else "[file]"
    begins = threads.one_line(said, 90) or (alone if named else "(empty)")
    return _Text(said, "\n".join(filter(None, [lying, *named])), begins, size)


def credential_text_without(text: str) -> str:
    """What clearly is a password goes. A doubtful one stays, as in the daily text: "the password is wrong on that page" is
    what somebody wants, and it has to come back word for word."""
    from harness_core import credential_text

    out, last = list[str](), 0
    for one in credential_text.find(text):
        if one.sure and one.end > last:
            out += [text[last : max(last, one.start)], credential_text.note(one.kind)]
            last = one.end
    return "".join([*out, text[last:]])


def _lies_as(words: Collection[Word]) -> Mapping[Word, Collection[str]]:
    """Under which names the vault has what was typed into these words. Nothing for one that it does not know, or not yet."""
    from harness_core import vault

    with suppress(OSError, sqlite3.Error, HarnessError):
        return vault.typed_names(paths.resolve(), words)
    return {}


class _Texts:
    """What was typed. Each word is made readable when somebody asks for it, because of hundreds only a few are shown."""

    def __init__(
        self,
        raw: Mapping[Word, tuple[str, Sequence[Mapping[str, Any]]]],
        on: str = "",
        most: int = 0,
    ) -> None:
        # Both are asked for once, and only if a word has a picture, or had a password.
        lies, names = cache(_files), cache(lambda: _lies_as([*raw]))

        def made(word: Word) -> _Text:
            if word not in raw:
                return _GONE
            return _shown(*raw[word], lies, on, most, lambda: names().get(word, ()))

        self.of = cache(made)


def _texts(
    db: sqlite3.Connection,
    t3: Any,
    words: Collection[Word],
    on: str = "",
    most: int = 0,
) -> Callable[[Word], _Text]:
    """A word that came with a thread from another machine is kept here, because T3 has lost its pictures on the way.
    With `most` only so many letters of each are read. Of a thread that has gone, T3 forgets everything as soon as somebody
    deletes its entry here, and then what `pack` has set aside counts."""
    asked = json.dumps(sorted({*words}))
    raw: dict[Word, tuple[str, Sequence[Mapping[str, Any]]]] = {}
    for thread, at, about in t3.execute(_SAID, (asked,)).fetchall():
        said, more = json.loads(about or "[null, null]")
        raw[thread, at] = str(said or ""), more or []
    for thread, at, said, more in db.execute(
        "SELECT b.thread, b.at, json_extract(b.said, '$.text'), json_extract(b.said, '$.attachments')"
        " FROM json_each(?) k JOIN brought b ON b.thread = json_extract(k.value, '$[0]')"
        " AND b.at = json_extract(k.value, '$[1]')",
        (asked,),
    ).fetchall():
        if said != _NO_TEXT:
            # An older harness has laid that down as the text of words that T3 had forgotten there. Here it may have them.
            raw[thread, at] = said, json.loads(more)
    if left := {*words} - raw.keys():
        for thread, at, said in db.execute(
            "SELECT p.thread, p.at, p.said FROM json_each(?) k JOIN packed p"
            " ON p.thread = json_extract(k.value, '$[0]') AND p.at = json_extract(k.value, '$[1]')",
            (json.dumps(sorted(left)),),
        ).fetchall():
            raw[thread, at] = said, []
    return _Texts(raw, on, most).of


def typed_last(thread: str, most: int) -> list[tuple[float, str]]:
    """What a person has typed last in this thread, the newest first, without passwords and without T3's own addresses in it. A
    command to the provider is none, and neither is a picture without a word."""
    with _t3() as t3:
        rows = t3.execute(_LAST, (thread, 2 * most)).fetchall()
    said = [(_seconds(str(at)), _shown(str(text or ""), ()).plain) for at, text in rows if not _COMMAND.match(str(text or ""))]  # fmt: skip
    return [one for one in said if one[1]][:most]


@cache
def _zone() -> tzinfo:
    from harness_core import history_state

    return history_state.settings().zone


def zone() -> tzinfo | None:
    """The owner's own time, where the harness knows it. Most of our machines have another one. Once it is set it never changes."""
    with suppress(HarnessError):
        return _zone()
    return None


def _clock(when: float, now: float, at: tzinfo | None) -> str:
    then = datetime.fromtimestamp(when, UTC).astimezone(at)
    today = datetime.fromtimestamp(now, UTC).astimezone(at).date() == then.date()
    return then.strftime("%H:%M" if today else "%d %b %H:%M")


def _seconds(at: str) -> float:
    with suppress(ValueError):
        return datetime.fromisoformat(at).timestamp()
    return 0.0


def told_at(at: float, how: str = "%-d %b %H:%M") -> str:
    """A moment in the owner's own time, and which zone that is."""
    return datetime.fromtimestamp(at, UTC).astimezone(zone()).strftime(f"{how} %Z")


def _stamp(when: float) -> str:
    """As T3 writes a time, so that both can be compared as they stand."""
    then = datetime.fromtimestamp(when, UTC)
    return then.strftime("%Y-%m-%dT%H:%M:%S.") + f"{then.microsecond // 1000:03d}Z"


# ---- Between two steps --------------------------------------------------------------------------------------------------

_COMMAND: Final = re.compile(r"\s*/[\w:-]+\s*$")
_HOW: Final = '`harness desk note WORD... --matter "what it is about" --state heard|working|waits|done|dropped|off --said "what became of it"`'
_MORE: Final = (
    '`waits`: for the owner. `done` stays open without `--seen "what was seen where people use it, and when"`. `dropped` and'
    " `off` (built, but switched off) need `--said`. For a word that needs nothing: `--nothing`. For a matter that is there:"
    " `--matter NUMBER`."
)


class _Known(NamedTuple):
    shown: str
    told: float
    leads: bool
    came: str
    """When this thread came here from another machine with a list. That is a break as well."""
    line: str
    """What the vault says of a password that has just been typed."""


def _take_in(
    state: Path, t3: Any, me: str, now: float, wait: float = 5, vault: bool = False
) -> _Known:
    """Write down which words have come since the last time. Only which, and nothing is written if there are none. With
    `vault` whatever a person has typed since then also goes to the vault, once. This is for the thread itself between two
    steps, because only there somebody reads what the vault says. Whoever else looks first only writes down since when."""
    unpack(state, t3, wait)
    row, away, arrived, late = None, None, "", None
    with _opened(state, wait) as db:
        if db:
            ask = "SELECT read, shown, told, leads FROM threads WHERE thread = ?"
            row = db.execute(ask, (me,)).fetchone()
            ask = "SELECT 1 FROM went WHERE thread = ?"
            away = db.execute(ask, (me,)).fetchone()
            ask = "SELECT max(at) FROM arrived WHERE thread = ?"
            arrived = str(db.execute(ask, (me,)).fetchone()[0] or "")
            ask = "SELECT since FROM unhanded WHERE thread = ?"
            late = db.execute(ask, (me,)).fetchone() if vault else None
    if away and (there := _where(t3, [me]).get(me)) and not there.left:
        # T3 has it here again under the same address, without a list from there. So it has the one that it left here.
        with _writing(state, wait) as db:
            db.execute("DELETE FROM went WHERE thread = ?", (me,))
    first = row is None
    if row is None:
        # Nobody is asked about hundreds of old words. But the first one of a new thread came a moment ago, and that is
        # the task itself.
        begun = t3.execute(_WROTE, (me,)).fetchone()[0] or 0
        row = (_stamp(now - AGAIN_S), _broke(t3, me, ""), 0.0, int(begun))
    read, shown, told, led = row
    since = late[0] if late else read
    rows = t3.execute(_NEW, (me, min(since, read))).fetchall()
    typed = [
        (str(came_at), str(at), str(text or ""))
        for came_at, at, by_hand, text, _ in rows
        if by_hand and not _COMMAND.match(str(text or ""))
    ]
    # The vault can still need older messages after the ordinary list has forgotten them.
    # Only the ordinary cursor decides what can be new, including ties at that instant.
    came = [(me, at, came_at) for came_at, at, _ in typed if came_at >= read]
    if came:
        # The last message comes again at each look, because two can come at the same moment.
        ask = "SELECT thread, at FROM words WHERE thread = ? AND at IN (SELECT value FROM json_each(?))"
        with _opened(state, wait) as db:
            asked = (me, json.dumps([word[1] for word in came]))
            known = {*db.execute(ask, asked)} if db else set[Any]()
        came = [word for word in came if word[:2] not in known]
    new = {at for _, at, _ in came}
    typed = [one for one in typed if one[0] > since or one[1] in new]
    leads = int(bool(led or any(row[4] for row in rows)))
    upto = max([read, *(str(row[0]) for row in rows)])
    said = list[str]()
    if first or came or upto != read or leads != led or late:
        # Loaded here, because that takes a moment, and below nobody else can write.
        hand = _vault(t3, me) if vault and typed else None
        with _writing(state, wait) as db:
            added: set[str] = set()
            if came:
                saved = db.execute(
                    """INSERT OR IGNORE INTO words SELECT value ->> 0, value ->> 1, value ->> 2, 0
                       FROM json_each(?) RETURNING came""",
                    (json.dumps(came),),
                )
                added = {at for (at,) in saved}
            if not vault and typed:
                # A hook may already have handled some or all of this snapshot.
                current = db.execute(
                    "SELECT read FROM threads WHERE thread = ?", (me,)
                ).fetchone()
                after = max(since, current[0]) if current else since
                if after in added:
                    # The handoff starts strictly after its cursor. Include this millisecond if we
                    # actually inserted another word at the instant the hook had already read.
                    after = _stamp(_seconds(after) - 0.001)
                if after < typed[-1][0]:
                    db.execute(
                        "INSERT OR IGNORE INTO unhanded VALUES(?, ?)", (me, after)
                    )
            db.execute(
                "INSERT INTO threads VALUES(?, ?, ?, ?, ?) ON CONFLICT(thread) DO UPDATE"
                " SET read = max(read, excluded.read), leads = max(leads, excluded.leads)",
                (me, upto, shown, told, leads),
            )
            if vault:
                if rows:
                    _handed_through(db, me, since, str(rows[-1][0]), typed)
                # If the time is over between this and the end, it goes there again, and the vault knows it.
                # harness: allow-loop-io a message or two since the last look, and the vault takes each by itself
                said = [hand(at, text) for _, at, text in typed] if hand else []  # fmt: skip
            if first:
                # Of a conversation without another agent nothing is needed for long.
                _expire_listed(db, now)
                old = (_stamp(now - MONTH_S),)
                # An empty arrival on an old closed word might mean --nothing. Removing it
                # before its lookup expires would let the next intake open it again.
                db.execute(
                    """DELETE FROM words WHERE came < ? AND thread IN (SELECT thread FROM threads WHERE leads = 0)
                       AND NOT (came = '' AND closed AND EXISTS
                           (SELECT 1 FROM listed l WHERE l.thread = words.thread AND l.at = words.at))""",
                    old,
                )
                db.execute("DELETE FROM threads WHERE leads = 0 AND read < ?", old)
    # What the vault says is said once. So this must not take it along, and the next step tries it again.
    with suppress(HarnessError):
        _keep_up(state, t3, me, now, wait)
    line = "\n".join(dict.fromkeys(filter(None, said)))
    return _Known(shown, told, bool(leads), arrived, line)


def _handed_through(db: sqlite3.Connection, me: str, since: str, through: str, typed: list[tuple[str, str, str]]) -> None:  # fmt: skip
    """A listing can have seen more than this hook. Leave the rest for the next step."""
    pending = db.execute(
        "SELECT since, read FROM unhanded JOIN threads USING (thread) WHERE thread = ?",
        (me,),
    ).fetchone()
    if not pending or pending[0] < since:
        return
    # Two different words can arrive at the same time. Leave that instant together if this
    # snapshot lacks one of them, even when its last timestamp matches the newer reader's.
    at_end = {at for came, at, _ in typed if came == through}
    last = db.execute(
        "SELECT at FROM words WHERE thread = ? AND came = ?", (me, through)
    )
    missing = {at for (at,) in last} - at_end
    if missing:
        # A word T3 has since deleted must not hold up the others. Only a disagreement
        # at this one instant needs a fresh snapshot.
        ask = f"""SELECT m.created_at FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
                  WHERE m.thread_id = ? AND m.updated_at = ? AND m.role = 'user' AND {TYPED}"""
        with _t3() as current:
            if any(at in missing for (at,) in current.execute(ask, (me, through))):
                typed[:] = [one for one in typed if one[0] < through]
                through = typed[-1][0] if typed else since
    if through >= pending[1]:
        db.execute("DELETE FROM unhanded WHERE thread = ?", (me,))
    elif through > pending[0]:
        db.execute("UPDATE unhanded SET since = ? WHERE thread = ?", (through, me))


def _vault(t3: Any, me: str) -> Callable[[str, str], str]:
    """Hands over what was typed at a time. A hook can run anywhere, so T3 says in which project."""
    from harness_core import vault_take

    here, conf = _where(t3, [me]).get(me), paths.resolve()
    return lambda at, text: vault_take.typed(conf, me, at, text, here.root if here else "")  # fmt: skip


def beside(state: Path, me: str, now: float, begins: bool, room: int) -> str:
    """What a thread is told between two steps: what the vault says of a password that was just typed, and in a thread that
    agents write to also what `_open_ones` says of the owner's words."""
    with _t3() as t3:
        known = _take_in(state, t3, me, now, _STEP_S, room >= _VAULT_SAYS)
        said, due = "", ""
        try:
            left = max(0, room - len(known.line) - 2) if known.line else room
            if known.leads:
                said = _open_ones(state, t3, known, me, now, begins, left)
            due = _due(
                state, t3, me, now, left - (len(said) + 2 if said else 0), known.leads
            )
        except migration_view.Late, HarnessError, sqlite3.Error, OSError:
            # What already counted as read must come out even if there is no time for the rest.
            if not known.line and not said:
                raise
    return "\n\n".join(filter(None, (known.line, said, due)))


def _promises(
    db: sqlite3.Connection,
    at: tzinfo | None,
    of: Collection[str] | None = None,
    project: str = "",
) -> dict[int, promised.Promise]:
    from harness_core import promised

    return promised.read(db, at, (*OVER, WAITS), of, project)


def _due(state: Path, t3: Any, me: str, now: float, room: int, leads: bool) -> str:
    from harness_core import desk, promised, who_hears

    try:
        world = desk.glimpse(state, threads.machine())
        # A lead can take over a desk before anybody has written to its own thread.
        previous = who_hears.before(world, (world.here, me))
        if not leads and not previous:
            return ""
        here = _where(t3, [me]).get(me)
        if not here or here.gone:
            return ""
        with _opened(state, _STEP_S) as db:
            if db is None:
                return ""
            at = zone()
            mine = {me, *(name for machine, name in previous if machine == world.here)}
            # Another lead can have opened a matter that I gave a time to.
            times = _promises(db, at, mine, here.project)
            if not times:
                return ""
            groups = promised.addressed(
                db, world, times.values(), lambda ids: _where(t3, ids)
            )
        return promised.between(
            state,
            world,
            me,
            groups.get(me, []),
            now,
            room,
            lambda t: _clock(t, now, at),
        )
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            return ""  # The desk is busy. The question still belongs to the next step.
        raise


def wake(state: Path, world: desk.World, now: float) -> float:
    """The same promises for leads who rest, and what nobody has begun. Return when someone has to look again."""
    from harness_core import given_to, promised, stopped

    with _opened(state) as db:
        if db is None:
            return 0
        at = zone()
        all_ = _promises(db, at)
        told = any(line.sender[1].startswith(given_to.BY) for line in world.lines)
        if not (all_ or told or db.execute("SELECT 1 FROM given LIMIT 1").fetchone()):
            return 0
        with _t3() as t3:
            groups = promised.addressed(
                db, world, all_.values(), lambda ids: _where(t3, ids)
            )
            its, _, retry = _given(state, db, t3, now, world)

    clock = partial(_clock, now=now, at=at)
    again = given_to.tell(state, world, its, now, clock)
    promise = promised.wake(state, world, now, groups, clock) if all_ else 0
    return min(
        filter(None, (again, promise, now + stopped.EACH_S if retry else 0)), default=0
    )


def _open_ones(
    state: Path, t3: Any, known: _Known, me: str, now: float, begins: bool, room: int
) -> str:
    """After a break what is still open, in short, and else which words have no note yet. At the beginning of a turn also
    what a finished thread has left open, word for word and once. Whatever does not fit does not count as said, and comes at
    a later step."""
    broke, of = _broke(t3, me, known.came), set[str]()
    # T3 writes the time of a summary a second time half a minute after it, and that is the same one.
    anew = _seconds(broke) - _seconds(known.shown) > AGAIN_S
    with _opened(state, _STEP_S) as db:
        if db is None:
            return ""
        ask, said = "SELECT old FROM heirs WHERE thread = ?", ""
        old = {row[0] for row in db.execute(ask, (me,))}
        if anew or begins:
            held = _held(db, t3, now, me)
            of, why = (
                _behind(state, held, me),
                (
                    "Another thread of this project is finished and has left this open. It is yours now, until somebody"
                    " else notes something of it:"
                ),
            )
            most = _LONG
            if anew:
                of.add(me)
                why = "What the owner has said and what is not done yet, in short:"
                most, room = _START, min(room, _AFTER)
            else:
                of -= old
            again = _again(state, db, t3, held, of, why, now, room, most)
            if again is None:
                return ""
            said = again
        if not said:
            said = _reminds(db, t3, known, {me, *old}, me, now, room)
            if not said and broke <= known.shown:
                return ""
    # Last of all. If the time is over before, nobody has read it, and it comes again.
    with _writing(state, _STEP_S) as db:
        db.execute(
            "UPDATE threads SET shown = max(shown, ?), told = ? WHERE thread = ?",
            (broke, now if said else known.told, me),
        )
        db.executemany("INSERT OR IGNORE INTO heirs VALUES(?, ?)", [(me, one) for one in of - {me}])  # fmt: skip
    return said


def _broke(t3: Any, me: str, came: str) -> str:
    """When this thread last began without what it had known before. Empty if it never has. T3 also writes down that a
    thread has come from another machine, a moment after it came, and that is the same break."""
    lost = dict(t3.execute(_BREAK, (me,)).fetchall())
    moved = str(lost.get("handoff") or "")
    if came and _seconds(moved) - _seconds(came) < AGAIN_S:
        moved = ""
    fresh = t3.execute(_FRESH, (me,)).fetchone()[0]
    return max(str(lost.get("compaction") or ""), moved, str(fresh or ""), came)


def _behind(state: Path, held: _Held, me: str) -> set[str]:
    """The finished threads that have left something open in this project, for whoever has said that they lead all of it, and as long as
    nobody has, for a thread that works in its main folder. What has gone to another machine is no longer theirs to give."""
    from harness_core import desk, who_hears

    place, here = held.where.get(me), threads.machine()
    if not place or not place.main or not place.project:
        return set()
    if here and who_hears.another_leads(desk.glimpse(state, here), (here, me)):
        return set()

    def left(thread: str, kept: str = "") -> bool:
        there = held.where.get(thread)
        if there is None:
            return kept == place.project
        return there.gone and not there.left and there.project == place.project

    found = {one.thread for one in held.matters if left(one.thread, one.project)}
    return found | {word[0] for word in held.bare if left(word[0])}


def _reminds(
    db: sqlite3.Connection,
    t3: Any,
    known: _Known,
    of: Collection[str],
    me: str,
    now: float,
    room: int,
) -> str:
    """Which words have no note yet: at once if there is a new one, and else every ten minutes."""
    bare = _without(db, of)
    if others := {word[0] for word in bare} - {me}:
        # Somebody can go on in a finished one, and then its words are its own again.
        where = _where(t3, others)
        back = {one for one in others if one in where and not where[one].gone}
        bare = [word for word in bare if word[0] not in back]
    if not bare:
        return ""
    ask = "SELECT max(came) FROM words WHERE thread = ? AND at IN (SELECT value FROM json_each(?))"
    own = json.dumps([at for thread, at in bare if thread == me])
    new = db.execute(ask, (me, own)).fetchone()[0]
    if _seconds(new or "") <= known.told and now - known.told < AGAIN_S:
        return ""
    said = _asks(bare, _texts(db, t3, bare[:3], most=_READ), now)
    return said if len(said) <= room else ""


def _asks(mine: Sequence[Word], texts: Callable[[Word], _Text], now: float) -> str:
    names, at = handles(mine), zone()
    some = ", ".join(
        f'{names[one]} ({_clock(_seconds(one[1]), now, at)} "{texts(one).begins}")'
        for one in mine[:3]
    )
    more = f", and {len(mine) - 3} more" if len(mine) > 3 else ""
    many = "1 word" if len(mine) == 1 else f"{len(mine)} words"
    return (
        f"{many} of the owner without a note of what became of it: {some}{more}. One command can take several: {_HOW}."
        f" {_MORE}"
    )


def _again(
    state: Path,
    db: sqlite3.Connection,
    t3: Any,
    held: _Held,
    of: Collection[str],
    why: str,
    now: float,
    room: int,
    most: int,
) -> str | None:
    """What is open in these threads, of each word at most so much. Empty if nothing is, and None if there is no room to say it."""
    open_ = [one for one in held.matters if one.state != DONE and one.thread in of]
    bare = [word for word in held.bare if word[0] in of]
    if not open_ and not bare:
        return ""
    words = [word for one in open_ for word in one.words] + bare
    texts, names, at = _texts(db, t3, words, most=_READ), handles(words), zone()

    def line(word: Word) -> str:
        text = texts(word)
        said = text.whole
        if most < _LONG:
            said = " ".join(text.plain.split())
            said = said[:most] + "…" * (len(said) > most)
            # Where a password lies is needed at once, a picture only by whoever opens the word.
            said = "\n".join([said, *(one for one in text.files.splitlines() if one.startswith("[It lies"))])  # fmt: skip
        elif text.size > most:
            rest = f"[{text.size} letters in all: `harness desk open --word {names[word]}`]"
            said = "\n".join(filter(None, (f"{text.plain[:most]}… {rest}", text.files)))  # fmt: skip
        return f"  {names[word]}, {_clock(_seconds(word[1]), now, at)}: {said}"

    # First those of which nobody has said anything.
    parts = [("Without a note yet:", bare)] if bare else []
    given = _given(state, db, t3, now)[1] if open_ else {}
    for one in open_:
        stands, gave = given.get(one.id, (one.state, ""))
        head = f"Matter {one.id}, {_CALLED[stands].lower()}: {one.title}"
        head += f" ({_clock(one.at, now, at)}: {one.said})" if one.said else ""
        head += f" {gave}" if gave else ""
        parts.append((head, one.words))
    ends = f"A new note: {_HOW}. {_MORE}"
    left = room - len(why) - len(ends) - 100
    out: list[str] = []
    for head, some in parts:
        if (part := _fitting(head, some, line, left)) is None:
            break
        out.append(part)
        left -= len(part) + 2
    if not out:
        return None
    if len(out) < len(parts):
        more = len(parts) - len(out)
        out.append(f"{more} more, all of it: `harness desk open --full`")
    return "\n\n".join([why, *out, ends])


def _fitting(
    head: str, words: Sequence[Word], line: Callable[[Word], str], room: int
) -> str | None:
    """As many of the last lines as there is room for, and how many come before them. None if not even one fits."""
    size, lines = len(head) + 60, list[str]()
    for word in reversed(words):
        one = line(word)
        if size + len(one) + 1 > room:
            break
        size += len(one) + 1
        lines.append(one)
    if not lines and (words or size > room):
        return None
    earlier = len(words) - len(lines)
    before = [f"  ({earlier} earlier: `harness desk open --full`)"] if earlier else []
    return "\n".join([head, *before, *reversed(lines)])


# ---- What somebody says of it -------------------------------------------------------------------------------------------


_WHY: Final = {DROPPED: "why we don't do it", OFF: "who turns it on and when"}


class Refused(HarnessError):
    """A note that cannot be taken, with a sentence for whoever wrote it."""

    def __init__(self, said: str) -> None:
        super().__init__("words_note_refused")
        self.said = said


def _own(text: str, most: int) -> str:
    """What an agent writes for the owner. One line, and no password in it."""
    return threads.one_line(credential_text_without(text), most)


def _uncut(text: str, name: str, most: int = SAID) -> str:
    """The same, never cut: what is still missing often stands at the end of a note."""
    text = credential_text_without(text)
    all_ = threads.one_line(text, len(text) + 1)
    if (more := len(all_) - most) > 0:
        raise Refused(f"{name} may have {most} letters, and this has {more} too many. Nothing was written.")  # fmt: skip
    return all_


def note(
    state: Path,
    me: str,
    given: Sequence[str],
    *,
    matter: str = "",
    to: str = "",
    said: str = "",
    seen: str = "",
    nothing: bool = False,
    give: str = "",
    now: float | None = None,
) -> Row:
    """Say what became of some words. `matter` is a number, or the title of a new one. `give` is the thread that has it now."""
    now = time.time() if now is None else now
    _in_a_thread(me)
    if nothing and (matter or to or said or seen or give):
        raise Refused(
            "`--nothing` closes the words by themselves. Leave the rest away."
        )
    if nothing and not given:
        raise Refused("Say which words need nothing.")
    if not nothing and not matter:
        raise Refused('Say what it is about: `--matter "a few words"`, or the number of one that is there.')  # fmt: skip
    if to and to not in STATES:
        raise Refused(f"There is no state {to!r}. There are: {', '.join(STATES)}.")
    if give and (to not in ("", HEARD, WORKING) or seen):
        raise Refused("`--to` is for what somebody works on. Leave the state away with it.")  # fmt: skip
    said, seen = _uncut(said, "`--said`"), _uncut(seen, "`--seen`")
    if to in _WHY and not said:
        raise Refused(f"The owner has to hear {_WHY[to]}. Say it with `--said`.")
    if seen and not re.search(r"[\d/]", seen):
        of = matter if matter.isdecimal() else "NUMBER"
        raise Refused(
            "Say what was seen, where and when: a picture by its path or address, or a sentence with place and hour. Is something still"
            f' to come? This opens the matter again: `harness desk note --matter {of} --state working --said "what is missing"`.'
        )
    with _t3() as t3:
        gave = _gave(state, t3, give, now) if give else None
        to = to or (WORKING if gave else "")
        _take_in(state, t3, me, now)
        found = _noted(state, t3, me, given, matter, to, said, seen, nothing, now, gave)
        if one := found["matter"]:
            # It can be with another thread that waits for a click. The note is written, whatever happens here, and the next
            # step of that thread tries it again.
            with suppress(HarnessError):
                _keep_up(state, t3, one.thread, now)
        return found


def _gave(state: Path, t3: Any, name: str, now: float) -> tuple[threads.Address, str, bool]:  # fmt: skip
    """Whom this name means, what they are called, and whether they are at work right now."""
    from harness_core import desk, given_to

    def closed(thread: str) -> str:
        here = _where(t3, [thread]).get(thread)
        return here.called if here else ""

    world = desk.world(state, threads.machine())
    who, called = given_to.find(world, name, closed, partial(_clock, now=now, at=zone()), now=now)  # fmt: skip
    return who, called, given_to.works(world, who)


def _in_a_thread(me: str) -> None:
    if not me:
        # Without one nobody knows whose project it is about.
        raise Refused("Only a thread of T3 can do this, and this is none.")


def _noted(
    state: Path,
    t3: Any,
    me: str,
    given: Sequence[str],
    matter: str,
    to: str,
    said: str,
    seen: str,
    nothing: bool,
    now: float,
    gave: tuple[threads.Address, str, bool] | None,
) -> Row:
    from harness_core import given_to

    with _writing(state) as db:
        here = _where(t3, [me]).get(me)
        words = _named(db, t3, me, here, given)
        # Whoever writes notes keeps them, also if T3 names no agent that has ever written there.
        db.execute("UPDATE threads SET leads = 1 WHERE thread = ?", (me,))
        if nothing:
            db.execute(
                "UPDATE words SET closed = 1 WHERE (thread, at) IN (SELECT value ->> 0, value ->> 1 FROM json_each(?))",
                (json.dumps(words),),
            )
            return {"matter": None, "left": _left(db, me)}
        if matter.isdecimal():
            found = _matters(db, [int(matter)])
            if not found:
                raise Refused(f"There is no matter {matter}. `harness desk open` has all of them.")  # fmt: skip
            last = found[0]
            id_, there = last.id, _where(t3, [last.thread]).get(last.thread)
            of = there.project if there else last.project
            if last.thread != me and not (here and of and of == here.project):
                # Two leads on one machine count in one row, and a wrong number would close what the other one has open.
                raise Refused(f"Matter {matter} belongs to another project. `harness desk open` has those of this one.")  # fmt: skip
            if there is None or there.gone:
                # Nobody reads anything in that thread any more. Whoever goes on with it has it from now on.
                db.execute("UPDATE matters SET thread = ? WHERE id = ?", (me, id_))
        else:
            if not (title := _uncut(matter, "The title of a matter", TITLE)):
                raise Refused("A matter needs a title that people understand.")
            if not words:
                raise Refused("Say which words of the owner a new matter is about.")
            project = here.project if here else ""
            last = Matter(0, title, me, project, HEARD, "", now, [])
            id_ = int(db.execute("INSERT INTO matters(title, thread, project) VALUES(?, ?, ?)", (title, me, project)).lastrowid or 0)  # fmt: skip
        if words:
            db.execute(
                "INSERT OR IGNORE INTO about SELECT ?, value ->> 0, value ->> 1 FROM json_each(?)",
                (id_, json.dumps(words)),
            )
        holds = to or last.state
        if seen and holds not in (DONE, UNSEEN):
            raise Refused(
                "`--seen` is for what is finished. Say `--state done` with it."
            )
        if not (to or seen) and holds in OVER and {*words} - {*last.words}:
            # So the owner says that it still isn't there. It is open until somebody has looked with this word in mind.
            holds, said = HEARD, said or f"It was {holds} before this new word"
        elif not to or gave and last.state in (HEARD, WORKING):
            # Whatever was said last still stands there.
            said, seen = said or last.said, seen or last.seen
        if seen or to == DONE:
            holds = DONE if seen else UNSEEN
        db.execute("INSERT INTO notes(matter, at, state, said, who, seen) VALUES(?, ?, ?, ?, ?, ?)", (id_, now, holds, said, me, seen))  # fmt: skip
        if gave or holds not in (HEARD, WORKING):
            db.execute("DELETE FROM given WHERE matter = ?", (id_,))
        if gave:
            db.execute("INSERT INTO given VALUES(?, ?, ?, ?, ?, ?, ?)", (id_, *gave[0], gave[1], now, me, given_to.BUSY if gave[2] else 0))  # fmt: skip
        return {"matter": _matters(db, [id_])[0], "left": _left(db, me)}


type Row = dict[str, Any]


def _left(db: sqlite3.Connection, me: str) -> list[str]:
    return [*handles(_without(db, [me])).values()]


def _no_word(name: str) -> Refused:
    return Refused(
        f"There is no word {name!r}. A name from a listing alone lasts 30 days. "
        "Run `harness desk open --words 20` in the original thread. Increase the number until "
        "the request appears and use the name shown there."
    )


def _named(
    db: sqlite3.Connection, t3: Any, me: str, here: Place | None, given: Sequence[str]
) -> list[Word]:
    """The words with these short names: in this thread, or in another one of the same project."""
    if not given:
        return []
    # A word also belongs where its matter is. After a move that can be another thread than the one it was typed in.
    ask = (
        "SELECT thread, at, thread, '' FROM words UNION"
        " SELECT thread, at, thread, '' FROM listed WHERE until > ? UNION"
        " SELECT a.thread, a.at, m.thread, m.project FROM about a JOIN matters m ON m.id = a.matter"
    )
    rows = db.execute(ask, (time.time(),)).fetchall()
    where = _where(t3, {row[2] for row in rows})
    near = {
        (thread, at)
        for thread, at, of, kept in rows
        if of == me
        or here
        and here.project
        and here.project == (where[of].project if of in where else kept)
    }
    # A single note can name the whole list. Hash each candidate just once.
    by_start = defaultdict[str, list[tuple[str, Word]]](list)
    for word in near:
        full = _sum(word)
        by_start[full[:4]].append((full, word))
    found: list[Word] = []
    for name in dict.fromkeys(one for part in given for one in part.split(",") if one):
        if not re.fullmatch(r"[0-9a-f]{4,64}", name):
            raise Refused(
                f"{name!r} is no short name of a word. They look like `3fa2`."
            )
        fits = sorted(
            word for full, word in by_start[name[:4]] if full.startswith(name)
        )
        if not fits:
            raise _no_word(name)
        # A move preserves the original time. Prefer a local copy only after ruling out
        # a different request with the same prefix, including one inherited from another lead.
        if len({at for _, at in fits}) > 1:
            longer = ", ".join(sorted(set(handles(fits).values())))
            raise Refused(
                f"Several words match {name!r}. Their longer names are {longer}. "
                "Check each with `harness desk open --word NAME`, then use the right name."
            )
        found.append(next((word for word in fits if word[0] == me), fits[0]))
    return found


# ---- What is open -------------------------------------------------------------------------------------------------------


class _Held(NamedTuple):
    """All that is kept on this machine and not over for a day."""

    matters: list[Matter]
    bare: list[Word]
    where: dict[str, Place]


def _held(db: sqlite3.Connection | None, t3: Any, now: float, me: str = "") -> _Held:
    gone = {row[0] for row in db.execute("SELECT thread FROM went")} if db else set[str]()  # fmt: skip
    matters = [
        one
        for one in (_matters(db) if db else [])
        if one.thread not in gone and _listed(one, now)
    ]
    bare = _without(db) if db else []
    ids = {one.thread for one in matters} | {word[0] for word in bare} | {me}
    return _Held(matters, bare, _where(t3, ids - {""}))


def _of_project(held: _Held, me: str, folder: Path) -> tuple[_Held, str]:
    """Only what belongs to one project, and what that is called: the one of this thread, or else of this folder."""
    where = held.where
    project = where[me].project if me in where else _project(where, folder)

    def here(thread: str, kept: str = "") -> bool:
        its = where[thread].project if thread in where else kept
        return bool(project) and its == project or bool(me) and thread == me

    own = [one for one in held.matters if here(one.thread, one.project)]
    title = next((p.title for p in where.values() if p.project == project), "")
    return _Held(own, [word for word in held.bare if here(word[0])], where), title


def listing(state: Path, me: str, folder: Path, now: float | None = None) -> Row:
    """Everything of one project: that of the thread that asks, or else the one that has this folder."""
    now = time.time() if now is None else now
    with _t3() as t3:
        unread = unpack(state, t3)
        if me:
            _take_in(state, t3, me, now)
        with _opened(state) as db:
            held, title = _of_project(_held(db, t3, now, me), me, folder)
            words = [word for one in held.matters for word in one.words] + held.bare
            texts = _texts(db, t3, words) if db else _Texts({}).of
            away = _went(db, t3, me, folder, now)
            times = (
                _promises(db, zone(), {one.thread for one in held.matters})
                if db
                else {}
            )
            given = _given(state, db, t3, now)[1] if db else {}
    matters = [one._replace(state=given[one.id][0]) if one.id in given else one for one in held.matters]  # fmt: skip
    return {
        **{"project": title, "matters": matters, "bare": held.bare, "now": now},
        **{"texts": texts, "names": handles(words), "unread": unread},
        "elsewhere": elsewhere(state, me, title, away),
        "promises": times,
        "given": {one.id: given[one.id][1] for one in matters if one.id in given},
    }


def _given(state: Path, db: sqlite3.Connection, t3: Any, now: float, world: desk.World | None = None) -> tuple[list[given_to.Given], dict[int, tuple[str, str]], bool]:  # fmt: skip
    """What was given to somebody, and of each matter whether they have begun. That is kept: a thread can be closed soon after."""
    from harness_core import desk, given_to

    if not db.execute("SELECT 1 FROM given LIMIT 1").fetchone():
        return [], {}, False
    clock = partial(_clock, now=now, at=zone())
    # A new assignment can precede the first list of local threads. Absence there is no evidence of closure.
    world = world or desk.world(state, threads.machine(), _STEP_S)
    its, changed = given_to.read(db, t3, world, clock)
    unsaved: set[int] = set()
    if changed:
        # A newer note or another observation can have won while T3 was being read.
        try:
            with _writing(state, _STEP_S) as write:
                write.execute(
                    """UPDATE given SET began = value ->> 3 FROM json_each(?)
                        WHERE matter = value ->> 0 AND at = value ->> 1 AND began = value ->> 2""",
                    (json.dumps(changed),),
                )
        except OSError, HarnessError:
            # The observation is still good. Say which ones couldn't be saved and retry at the next look.
            unsaved = {matter for matter, *_ in changed}
    shown: dict[int, tuple[str, str]] = {}
    for one in its:
        text = given_to.said(one, clock)
        if one.matter in unsaved:
            text += " This check could not be saved yet."
        shown[one.matter] = (WORKING if one.began or one.unsure else HEARD, text)
    return its, shown, bool(unsaved)


class Count(NamedTuple):
    """What is open in one thread. That is all that other machines hear of it."""

    open: int
    waits: int
    bare: int
    since: float
    """When the oldest of them was typed or noted."""


def _counts(held: _Held) -> dict[str, Count]:
    found: dict[str, Count] = {}

    def add(thread: str, waits: int, bare: int, at: float) -> None:
        one = found.get(thread, Count(0, 0, 0, at))
        found[thread] = Count(
            *(one.open + 1 - bare, one.waits + waits, one.bare + bare),
            min(one.since, at),
        )

    for one in held.matters:
        if one.state != DONE:
            at = _seconds(one.words[0][1]) if one.words else one.at
            add(one.thread, int(one.state in (WAITS, DROPPED)), 0, at)
    for thread, at in held.bare:
        add(thread, 0, 1, _seconds(at))
    return found


def waiting(state: Path, project: str, now: float) -> list[Matter]:
    """What waits for the owner in the lists of this project on this machine, the oldest first."""
    if not _any(state):
        return []
    with _t3() as t3, _opened(state) as db:
        held = _held(db, t3, now)
        its = [one for one in held.matters if one.state == WAITS]
        where = held.where | _where(t3, {one.thread for one in its} - held.where.keys())
    return sorted((one for one in its if one.thread in where and where[one.thread].title == project), key=lambda one: one.at)  # fmt: skip


def everywhere(state: Path, now: float) -> Row:
    """For the other machines: how much is open in each thread, and of which project it is. No word and no title of a
    matter, because the list stays here."""
    if not _any(state):
        return {}
    with _t3() as t3:
        if unpack(state, t3):
            raise HarnessError("words_arrived_unreadable")
        with _opened(state) as db:
            held = _held(db, t3, now)
            # Nothing is open any more in some of these, and the machine they came from has to hear that too.
            ask = "SELECT thread FROM arrived WHERE at > ? UNION SELECT thread FROM went WHERE at > ?"
            since = (_stamp(now - MONTH_S), now - MONTH_S)
            also = [row[0] for row in db.execute(ask, since)] if db else []
        kept = {one.thread: one.project for one in held.matters}
        where = held.where | _where(t3, {*also} - held.where.keys())
    titles = {place.project: place.title for place in where.values()}

    def title(thread: str) -> str:
        there = where.get(thread)
        return there.title if there else titles.get(kept.get(thread, ""), "")

    counts = dict.fromkeys(also, Count(0, 0, 0, 0.0)) | _counts(held)
    return {thread: [*count, title(thread)] for thread, count in counts.items()}


def elsewhere(
    state: Path, me: str, project: str, went: Sequence[Row] = ()
) -> list[Row]:
    """Where else something of this project is open, as of the last exchange. A project is the same one on two machines
    if it works in the same repository, or else if it is called the same. `went` is what has left this machine: as long
    as nobody there has said how much of it is open, it is as much as it was."""
    here, found = threads.machine(), list[Row]()
    parts: dict[str, Row] = {}
    names: dict[str, str] = {}
    with suppress(*neighbours.broken()), neighbours.opened(state, 0.2) as db:
        if db:
            names = dict(db.execute("SELECT id, name FROM machines").fetchall())
            ask = "SELECT machine, said FROM parts WHERE name = 'threads'"
            # harness: allow-loop-io the one part of each machine, of which a person has a handful
            for machine, packed in db.execute(ask).fetchall():
                parts[machine] = json.loads(zlib.decompress(packed))
    own: Row = parts.pop(here, {}).get("threads", {})
    repos = set(own[me]["repos"]) if me in own else set[str]()
    known = set[tuple[str, str]]()
    for machine, said in parts.items():
        for thread, (*count, title) in said.get("words", {}).items():
            known.add((machine, thread))
            row: Row = said["threads"].get(thread, {})
            if repos & {*row.get("repos", ())} or project and title == project:
                about: Row = {"machine": machine, "thread": thread}
                about |= {"called": row.get("title", ""), "state": row.get("state", "")}
                found.append(about | Count(*count)._asdict())
    found += [row for row in went if (row["machine"], row["thread"]) not in known]
    return sorted(
        (
            {**row, "name": names.get(row["machine"], row["machine"])}
            for row in found
            if row["open"] or row["bare"]
        ),
        key=lambda row: (-row["waits"], -row["open"], row["thread"]),
    )


def _many(count: Count | Row) -> str:
    said = count if isinstance(count, dict) else count._asdict()
    out = [f"{said['open']} open"]
    out += [f"{said['waits']} of them for the owner"] if said["waits"] else []
    out += [f"{said['bare']} without a note"] if said["bare"] else []
    return ", ".join(out)


def brief(state: Path, me: str, folder: Path, now: float) -> list[str]:
    """One line for whoever begins in this project, so that they can answer the owner. Nothing if nothing is open."""
    if not _any(state) and not neighbours.store(state).is_file():
        return []
    try:
        with _t3() as t3:
            unread = unpack(state, t3)
            with _opened(state) as db:
                held, title = _of_project(_held(db, t3, now, me), me, folder)
                away = _went(db, t3, me, folder, now)
    except Unread:
        # The brief says already that something of this machine may be missing, and the radar what it is.
        return []
    here = [*_counts(held).values()]
    there = elsewhere(state, me, title, away)
    parts = [Count(*(sum(some) for some in zip(*here, strict=True)))] if here else []
    if not (parts or there or unread):
        return []
    many = sum(one.open for one in parts) + sum(row["open"] for row in there)
    odd = " A list that came here cannot be read." if unread else ""
    return [f"What the owner has said: {many} open, `harness desk open` has them.{odd}"]


def _project(where: Mapping[str, Place], folder: Path) -> str:
    """The project whose folder is the nearest one above this one."""
    at = os.path.realpath(folder)
    fits = [
        (len(root), place.project)
        for place in where.values()
        if place.root
        and (root := os.path.realpath(place.root))
        and (at == root or at.startswith(root.rstrip(os.sep) + os.sep))
    ]
    return max(fits, default=(0, ""))[1]


_PICTURE: Final = re.compile(r"~?/\S+\.(?:png|jpe?g|webp|gif|mp4|webm)", re.IGNORECASE)
"""One that lies on a machine. Its name says nothing to the owner."""


def _end(text: str) -> str:
    return text if text.endswith((".", "!", "?", "…")) else f"{text}."


def render(found: Row, full: bool = False) -> list[str]:
    """For the owner: in plain words, what waits for them first."""
    from harness_core import promised

    matters: list[Matter] = found["matters"]
    bare: list[Word] = found["bare"]
    away = [
        f'On {row["name"]}, in "{row["called"] or row["thread"]}": {_many(row)}. The list lies there: {neighbours.send(row["machine"], row["thread"], row.get("state", ""))}'
        for row in found["elsewhere"]
    ]
    away += [
        f"A list that came here with a thread cannot be read, so something can be missing: {one}"
        for one in found["unread"]
    ]
    if not matters and not bare:
        return away or ["Nothing that the owner has said is noted as open here."]
    texts, names, now, at = found["texts"], found["names"], found["now"], zone()

    def said(word: Word) -> str:
        text: _Text = texts(word)
        when = _clock(_seconds(word[1]), now, at)
        if full:
            return f"       {names[word]}, {when}: {text.whole}"
        return f'{when} "{text.begins}"'

    still = [one for one in matters if one.state != DONE]
    of = f" in {found['project']}" if found["project"] else ""
    out = [f"What the owner has said{of}: {len(still)} open"]
    for state, title in STATES.items():
        some = [one for one in matters if one.state == state or (one.state, state) == (UNSEEN, WORKING)]  # fmt: skip
        if not some:
            continue
        out += ["", f"{title}{' since yesterday' if state in OVER else ''} ({len(some)})"]  # fmt: skip
        for one in some:
            line = f"  {one.id:>3}  {_end(one.title)}"
            line += f" {_CALLED[UNSEEN]}." if one.state == UNSEEN else ""
            line += f" {_end(one.said)}" if one.said else ""
            line += f" {given}" if (given := found["given"].get(one.id)) else ""
            if one.seen:
                lies = not full and _PICTURE.fullmatch(one.seen)
                line += f" Seen: {'[picture].' if lies else _end(one.seen)}"
            due = promised.behind(
                found["promises"].get(one.id), now, lambda t: _clock(t, now, at)
            )
            out.append(f"{line} ({_clock(one.at, now, at)}){due}")
            if full:
                out += map(said, one.words)
            elif one.words:
                more = f", and {len(one.words) - 1} more" if len(one.words) > 1 else ""
                out.append(f"       {said(one.words[0])}{more}")
    if bare:
        out += ["", f"Nobody has said yet what became of these ({len(bare)})"]
        out += [said(one) if full else f"  {names[one]}  {said(one)}" for one in bare]
    return [*out, "", *away] if away else out


def _expire_listed(db: sqlite3.Connection, now: float) -> None:
    # A lookup on an older version could leave a closed placeholder without even a thread row.
    # Only the expiring keys can have one to remove. Keep every real arrival and a lead's record.
    db.execute(
        """DELETE FROM words WHERE (thread, at) IN (SELECT thread, at FROM listed WHERE until <= ?)
           AND came = '' AND closed AND NOT EXISTS
             (SELECT 1 FROM threads t WHERE t.thread = words.thread AND t.leads)""",
        (now,),
    )
    db.execute("DELETE FROM listed WHERE until <= ?", (now,))


def earlier(state: Path, me: str, many: int) -> list[tuple[str, str, str]]:
    """The last words of this thread, also those from before anybody kept this, with their short names."""
    _in_a_thread(me)
    with _t3() as t3:
        # As in a normal desk open, capture new words before anybody can act on their names.
        # Only that intake may decide what is new or still due to the vault.
        _take_in(state, t3, me, time.time())
        # A run of commands can be arbitrarily long. Stop the indexed read at the Nth request.
        with closing(t3.execute(_EARLIER, (me,))) as messages:
            requests = (
                (me, str(at))
                for at, text in messages
                if not _COMMAND.match(str(text or ""))
            )
            rows = list(islice(requests, many if many >= 0 else None))
        with _writing(state) as db:
            # Only a reference, independent of the first hook, the vault and the lifetime of the conversation.
            now = time.time()
            _expire_listed(db, now)
            db.execute(
                """INSERT INTO listed SELECT ?, value, ? FROM json_each(?) WHERE true
                   ON CONFLICT(thread, at) DO UPDATE SET until = max(until, excluded.until)""",
                (me, now + MONTH_S, json.dumps([at for _, at in rows])),
            )
            texts = _texts(db, t3, rows)
            ask = """SELECT thread, at FROM words WHERE thread = ?1
                     UNION SELECT thread, at FROM listed WHERE thread = ?1
                     UNION SELECT thread, at FROM about WHERE thread = ?1"""
            all_ = [(t, a) for t, a in db.execute(ask, (me,))]
    names, at = handles(all_), zone()
    return [
        (names[one], _clock(_seconds(one[1]), now, at), texts(one).begins)
        for one in reversed(rows)
    ]


def whole(state: Path, me: str, name: str) -> str:
    """One word, all of it."""
    _in_a_thread(me)
    with _t3() as t3, _opened(state) as db:
        if db is None:
            raise _no_word(name)
        word, *_ = _named(db, t3, me, _where(t3, [me]).get(me), [name])
        return _texts(db, t3, [word])(word).whole


# ---- To another machine -------------------------------------------------------------------------------------------------


class _Goes(NamedTuple):
    """What goes along with a thread."""

    matters: list[Matter]
    bare: list[Word]
    words: set[Word]


def _goes(db: sqlite3.Connection, thread: str, now: float) -> _Goes:
    ask = "SELECT 1 FROM threads WHERE thread = ? AND leads = 1 AND thread NOT IN (SELECT thread FROM went)"
    if not db.execute(ask, (thread,)).fetchone():
        # Nobody keeps this in a conversation without another agent, and what has gone already is not open here.
        return _Goes([], [], set())
    matters = [
        one for one in _matters(db) if one.thread == thread and _listed(one, now)
    ]
    bare = _without(db, [thread])
    return _Goes(matters, bare, {word for one in matters for word in one.words} | {*bare})  # fmt: skip


def pack(state: Path, thread: str, on: str, now: float) -> None:
    """Set aside what was typed in a thread that can go at any moment. Its list can leave days later, and T3 keeps nothing here
    of what was said in it once somebody deletes the old entry. It gives the text on, but no picture. `on` is what this
    machine is called. The last time counts, and until then whatever comes to it is set aside as well (`_keep_up`). What T3
    has no more is kept as it was. It raises if it is not there afterwards."""
    if not _any(state):
        # Nobody keeps such a list here yet. This begins one, because something can come before the click. If T3 cannot be
        # read like that, there is none that could be lost, and that is no reason to stay.
        with suppress(Unread), _t3() as t3:
            _take_in(state, t3, thread, now)
    if not _any(state):
        return
    with _t3() as t3:
        _take_in(state, t3, thread, now)
        with _opened(state) as db:
            if db is None:
                return
            said = _whole(db, t3, _goes(db, thread, now).words, on)
            before = _packed(db, thread)
        with _writing(state) as db:
            if said != before:
                db.execute("DELETE FROM packed WHERE of = ?", (thread,))
                _put(db, thread, said)
            db.execute("INSERT OR REPLACE INTO going VALUES(?, ?, ?)", (thread, on, now))  # fmt: skip
        with _opened(state) as db:
            if db is None or _packed(db, thread) != said:
                raise HarnessError("words_not_set_aside")


def _keep_up(state: Path, t3: Any, thread: str, now: float, wait: float = 5) -> None:
    """A person's click comes at any moment, and nobody hears of it before. So what has come to a thread since it can go is
    set aside too, at once: a word, or a matter that it has taken over from another thread."""
    with _opened(state, wait) as db:
        ask = "SELECT called FROM going WHERE thread = ?"
        if not db or not (row := db.execute(ask, (thread,)).fetchone()):
            return
        new = _goes(db, thread, now).words - _packed(db, thread).keys()
        said = _whole(db, t3, new, str(row[0])) if new else {}
    if said:
        with _writing(state, wait) as db:
            ask = "UPDATE going SET at = max(at, ?) WHERE thread = ?"
            # Another command can have settled it in the meantime.
            if db.execute(ask, (now, thread)).rowcount:
                _put(db, thread, said)


def unseen(state: Path, thread: str, until: float) -> str:
    """For a person: the time before a thread went in which nobody has looked for what was typed there. Empty if there is
    none, or if it is a conversation of which nobody keeps this."""
    with _opened(state) as db:
        if db is None:
            return ""
        ask = (
            "SELECT g.at, t.read FROM threads t LEFT JOIN going g ON g.thread = t.thread WHERE t.thread = ? AND t.leads = 1"
            " AND t.thread NOT IN (SELECT thread FROM went)"
        )
        row = db.execute(ask, (thread,)).fetchone()
    # An older harness can have made it ready, and has not written down when it looked.
    since = until if row is None else row[0] or _seconds(row[1])
    if since >= until:
        return ""
    at = zone()
    return (
        f"nobody could look for what the owner has typed there between {_clock(since, until, at)} and"
        f" {_clock(until, until, at)}, because the old entry is deleted or cannot be read. If there was anything, the"
        " conversation over there has its text, but it is not in the list of what is open"
    )


def _whole(
    db: sqlite3.Connection, t3: Any, words: Collection[Word], on: str
) -> dict[Word, str]:
    texts = _texts(db, t3, words, on)
    return {word: text.whole for word in words if (text := texts(word)) is not _GONE}


def _put(db: sqlite3.Connection, of: str, said: Mapping[Word, str]) -> None:
    db.executemany("INSERT OR REPLACE INTO packed VALUES(?, ?, ?, ?)", [(*word, of, text) for word, text in said.items()])  # fmt: skip


def _packed(db: sqlite3.Connection, of: str) -> dict[Word, str]:
    ask = "SELECT thread, at, said FROM packed WHERE of = ?"
    return {(thread, at): said for thread, at, said in db.execute(ask, (of,))}


def _settled(db: sqlite3.Connection, thread: str) -> None:
    """It has gone, or it stays. In both cases nothing of it is kept a second time."""
    db.execute("DELETE FROM packed WHERE of = ?", (thread,))
    db.execute("DELETE FROM going WHERE thread = ?", (thread,))


def stays(state: Path, thread: str) -> None:
    """It does not go after all, or it had nothing to take along. T3 has everything that was typed in it."""
    if _any(state):
        with _writing(state) as db:
            _settled(db, thread)


def leaving(state: Path, thread: str, now: float) -> Row:
    """All that is open in a thread, for the machine it has gone to: each matter with all that was said of it, and the
    owner's words in full. Nothing if there is nothing. T3 is not asked here, because nobody knows what it still has of a
    thread that has gone. The texts are those that `pack` has set aside, and T3 over there has any others."""
    with _opened(state) as db:
        if db is None:
            return {}
        goes = _goes(db, thread, now)
        if not goes.words and not goes.matters:
            return {}
        notes: dict[int, list[tuple[float, str, str]]] = defaultdict(list)
        seen: dict[int, list[str]] = defaultdict(list)
        for matter, at, to, said, what in db.execute(
            "SELECT matter, at, state, said, seen FROM notes WHERE matter IN (SELECT value FROM json_each(?)) ORDER BY id",
            (json.dumps([one.id for one in goes.matters]),),
        ).fetchall():
            # An older harness over there takes three things and no more, and a state it does not know is open there.
            notes[matter].append((at, to, said))
            seen[matter].append(what)
        gave: dict[int, list[Any]] = {}
        for matter, *to in db.execute(
            "SELECT matter, machine, thread, called, at, began FROM given WHERE matter IN (SELECT value FROM json_each(?))",
            (json.dumps([one.id for one in goes.matters]),),
        ):
            gave[matter] = to
        whole = _packed(db, thread)
    return {
        "thread": thread,
        "matters": [
            {
                **{"title": one.title, "words": one.words},
                **{"notes": notes[one.id], "seen": seen[one.id]},
                "given": gave.get(one.id),
            }
            for one in goes.matters
        ],
        "bare": [at for _, at in goes.bare],
        "texts": [[*word, whole[word]] for word in sorted(goes.words & whole.keys())],
    }


def went(state: Path, thread: str, machine: str, there: str, now: float) -> None:
    """The list has arrived there. From now on this machine only says where it is."""
    with _writing(state) as db:
        row = (thread, machine, there, now)
        db.execute("INSERT OR REPLACE INTO went VALUES(?, ?, ?, ?)", row)
        _settled(db, thread)


def _went(
    db: sqlite3.Connection | None, t3: Any, me: str, folder: Path, now: float
) -> list[Row]:
    """How much was open in the threads of this project that have left, when they did. After a month nobody goes by that:
    the machine where they are has said long since what is open there."""
    ask = "SELECT thread, machine, there FROM went WHERE machine <> '' AND at > ?"
    if not db or not (rows := db.execute(ask, (now - MONTH_S,)).fetchall()):
        return []
    to = {thread: (machine, there) for thread, machine, there in rows}
    ask = "SELECT thread FROM threads WHERE leads = 1"
    led = to.keys() & {row[0] for row in db.execute(ask)}
    old = [one for one in _matters(db) if one.thread in to and _listed(one, now)]
    bare = _without(db, led)
    where = _where(t3, ({*to} | {me}) - {""})
    held, _ = _of_project(_Held(old, bare, where), me, folder)
    return [
        {
            **{"machine": to[thread][0], "thread": to[thread][1]},
            "called": where[thread].called if thread in where else "",
            **count._asdict(),
        }
        for thread, count in _counts(held).items()
    ]


def unpack(state: Path, t3: Any, wait: float = 5) -> list[str]:
    """Take in the lists that have come with threads from other machines. `move_there.words` lays each one down as a
    file, because the harness here may have been too old for it then. The file goes when its list is on the disk. One that
    cannot be read stays, holds up no other list, and is returned."""
    lie, unread = store(state).parent / "arrived", list[str]()
    with suppress(FileNotFoundError):
        for name in sorted(os.listdir(lie)):
            if name.endswith(".json") and not name.startswith("."):
                # harness: allow-loop-io one file for each thread that has just come, and it is gone after that
                if not _unpack(state, t3, lie / name, wait):
                    unread.append(str(lie / name))
    return unread


def _unpack(state: Path, t3: Any, file: Path, wait: float) -> bool:
    from harness_core import neighbours_list

    try:
        said: Row = json.loads(file.read_text())
        gives: Row = said["words"]
        old, new, now = str(gives["thread"]), str(said["there"]), _stamp(said["at"])

        def here(word: Sequence[Any]) -> Word:
            thread, at = map(str, word)
            return (new if thread == old else thread), at

        texts = [
            (*here(word), json.dumps({"text": str(text), "attachments": []}))
            for *word, text in gives["texts"]
            if text != _NO_TEXT
        ]
        bare = [(new, str(at), now) for at in gives["bare"]]
        matters = [
            (
                _own(str(one["title"]), TITLE),
                [here(word) for word in one["words"]],
                [
                    (
                        float(at),
                        _known(to),
                        _own(str(what), SAID),
                        new,
                        _own(str(seen), SAID),
                    )
                    for (at, to, what), seen in zip(
                        one["notes"],
                        one.get("seen") or [""] * len(one["notes"]),
                        strict=True,
                    )
                ],
            )
            for one in gives["matters"]
        ]
        gave = [neighbours_list.given_to(one.get("given")) for one in gives["matters"]]
    except FileNotFoundError:
        return True  # Another command has just done it.
    except (OSError, *neighbours_list.ODD):
        return False
    there = _where(t3, [new]).get(new)
    with _writing(state, wait) as db:
        ask = "SELECT 1 FROM arrived WHERE move = ?"
        if not db.execute(ask, (file.stem,)).fetchone():
            first = _lay(db, new, there.project if there else "", texts, bare, matters)
            db.execute(
                """INSERT INTO given SELECT ? + key, value ->> 0, value ->> 1, value ->> 2, value ->> 3, ?, value ->> 4
                     FROM json_each(?) WHERE json_array_length(value) > 0""",
                (first, new, json.dumps(gave)),
            )
            # The thread that had left this machine is back under another address, and what is open stands here.
            db.execute("UPDATE went SET machine = '', there = ? WHERE there = ?", (new, old))  # fmt: skip
            db.execute("INSERT INTO arrived VALUES(?, ?, ?)", (file.stem, new, now))
            # Read from the very beginning. T3 marks all that came along as its own, so whatever somebody has typed is new.
            db.execute(
                "INSERT INTO threads VALUES(?, '', '', 0, 1) ON CONFLICT(thread) DO UPDATE SET leads = 1",
                (new,),
            )
    file.unlink(missing_ok=True)
    return True


def _lay(
    db: sqlite3.Connection,
    thread: str,
    project: str,
    texts: Sequence[tuple[str, str, str]],
    bare: Sequence[tuple[str, str, str]],
    matters: Sequence[tuple[str, list[Word], list[tuple[float, str, str, str, str]]]],
) -> int:
    if gone := db.execute("SELECT at FROM went WHERE thread = ?", (thread,)).fetchone():
        # It was here before. What it took along has come back with it, as it is now.
        db.execute("DELETE FROM went WHERE thread = ?", (thread,))
        old = {
            one.id
            for one in _matters(db)
            if one.thread == thread and _listed(one, gone[0])
        }
        for table, key in (("about", "matter"), ("notes", "matter"), ("given", "matter"), ("matters", "id")):  # fmt: skip
            # harness: allow-loop-io four tables, however many matters there are
            db.execute(f"DELETE FROM {table} WHERE {key} IN (SELECT value FROM json_each(?))", (json.dumps([*old]),))  # fmt: skip
        db.execute("UPDATE words SET closed = 1 WHERE thread = ?", (thread,))
    db.executemany("INSERT OR REPLACE INTO brought VALUES(?, ?, ?)", texts)
    db.executemany("INSERT INTO words VALUES(?, ?, ?, 0) ON CONFLICT(thread, at) DO UPDATE SET closed = 0", bare)  # fmt: skip
    first = int(db.execute("SELECT coalesce(max(id), 0) FROM matters").fetchone()[0]) + 1  # fmt: skip
    of = [*enumerate(matters, first)]
    db.executemany("INSERT INTO matters VALUES(?, ?, ?, ?)", [(id_, title, thread, project) for id_, (title, _, _) in of])  # fmt: skip
    db.executemany("INSERT OR IGNORE INTO about VALUES(?, ?, ?)", [(id_, *word) for id_, (_, words, _) in of for word in words])  # fmt: skip
    db.executemany("INSERT INTO notes(matter, at, state, said, who, seen) VALUES(?, ?, ?, ?, ?, ?)", [(id_, *note_) for id_, (_, _, notes) in of for note_ in notes])  # fmt: skip
    return first
