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
from functools import cache
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import files, neighbours, paths, t3_runs, threads
from harness_core.errors import HarnessError

HEARD: Final = "heard"
WORKING: Final = "working"
WAITS: Final = "waits"
DONE: Final = "done"
STATES: Final[Mapping[str, str]] = {
    WAITS: "Waits for the owner",
    WORKING: "Being worked on",
    HEARD: "Heard, not begun",
    DONE: "Done",
}
"""In the order in which the owner reads them."""
AGAIN_S: Final = 600
DAY_S: Final = 86_400
TITLE: Final = 120
SAID: Final = 400
_LONG: Final = 1500
"""Of a longer word the beginning is brought back after a summary, with the command that shows the rest."""

_MESSAGES: Final = "orchestration_v2_projection_messages"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_THREADS: Final = "orchestration_v2_projection_threads"
_RUNS: Final = "orchestration_v2_projection_runs"
_PROJECTS: Final = "projection_projects"
_TEXT: Final = "TEXT"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _MESSAGES: dict.fromkeys(
        ("thread_id", "role", "created_at", "updated_at", "payload_json"), _TEXT
    ),
    _ITEMS: dict.fromkeys(("thread_id", "type", "status", "updated_at"), _TEXT),
    _THREADS: dict.fromkeys(
        ("thread_id", "project_id", "title", "payload_json"), _TEXT
    ),
    _RUNS: dict.fromkeys(
        ("thread_id", "status", "requested_at", "payload_json"), _TEXT
    ),
    _PROJECTS: dict.fromkeys(("project_id", "title", "workspace_root"), _TEXT),
}
_INDEXES: Final = {
    # Only what somebody wrote to a thread is in this one.
    _MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id"),
    _MESSAGES + "_thread_created_idx": ("thread_id", "created_at", "message_id"),
    _ITEMS + "_thread_type_idx": ("thread_id", "type", "status"),
    _RUNS + "_thread_status_idx": ("thread_id", "status"),
}
_FUNCTIONS: Final = ("coalesce", "json_extract", "json_valid", "max")


def _json(row: str, *names: str) -> str:
    wanted = ", ".join(f"'$.{name}'" for name in names)
    return f"CASE WHEN json_valid({row}.payload_json) THEN json_extract({row}.payload_json, {wanted}) END"


# Agents and T3 itself also write in the owner's role, and T3 says who made a message. That alone is not enough: whatever
# comes in with a thread from another machine stands there as the owner's, from the source `server`. So does an answer to a
# question that T3 has shown as a card, and whoever asked has that already.
_TYPED: Final = f"""coalesce({_json("m", "createdBy")}, 'user') = 'user'
       AND coalesce({_json("m", "creationSource")}, 'web') NOT IN ('server', 'mcp', 'provider')"""
# By when a message came in, because its own time is that of the owner's device.
_NEW: Final = f"""
    SELECT m.updated_at, m.created_at, {_TYPED}, {_json("m", "text")}
      FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.updated_at >= ? AND m.role = 'user' ORDER BY m.updated_at
"""
_EARLIER: Final = f"""
    SELECT m.created_at, {_json("m", "text")} FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user' AND {_TYPED} ORDER BY m.updated_at DESC LIMIT ?
"""
_WROTE: Final = f"""
    SELECT 1 FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user'
       AND coalesce({_json("m", "senderThreadId")}, {_json("m", "linkedSender.threadId")}) IS NOT NULL LIMIT 1
"""
_SAID: Final = f"""
    SELECT m.thread_id, m.created_at, {_json("m", "text", "attachments")}
      FROM json_each(?1) k CROSS JOIN {_MESSAGES} m INDEXED BY {_MESSAGES}_thread_created_idx
     WHERE m.thread_id = json_extract(k.value, '$[0]') AND m.created_at = json_extract(k.value, '$[1]') AND m.role = 'user'
"""
# After each of these an agent has only what somebody has written down for it.
_BREAK: Final = f"""
    SELECT max(i.updated_at) FROM {_ITEMS} i INDEXED BY {_ITEMS}_thread_type_idx
     WHERE i.thread_id = ? AND i.type IN ('compaction', 'handoff') AND i.status = 'completed'
"""
_FRESH: Final = f"""
    SELECT max(r.requested_at) FROM {_RUNS} r INDEXED BY {_RUNS}_thread_status_idx
     WHERE r.thread_id = ? AND r.status IN ('preparing', 'starting', 'running', 'waiting')
       AND {_json("r", "freshContext")} = 1
"""
_WHERE: Final = f"""
    SELECT t.thread_id, t.project_id, p.title, p.workspace_root, t.title,
           {_json("t", "archivedAt", "deletedAt", "settledOverride", "handoff.state", "worktreePath", "lineage.parentThreadId")}
      FROM json_each(?1) k CROSS JOIN {_THREADS} t LEFT JOIN {_PROJECTS} p ON p.project_id = t.project_id
     WHERE t.thread_id = k.value
"""

_DDL: Final = """
CREATE TABLE IF NOT EXISTS threads(
 thread TEXT PRIMARY KEY, read TEXT NOT NULL, shown TEXT NOT NULL, told REAL NOT NULL, leads INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS words(
 thread TEXT NOT NULL, at TEXT NOT NULL, came TEXT NOT NULL, closed INTEGER NOT NULL, PRIMARY KEY(thread, at)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS matters(id INTEGER PRIMARY KEY, title TEXT NOT NULL, thread TEXT NOT NULL, project TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS about(
 matter INTEGER NOT NULL, thread TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY(matter, thread, at)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS notes(
 id INTEGER PRIMARY KEY, matter INTEGER NOT NULL, at REAL NOT NULL, state TEXT NOT NULL, said TEXT NOT NULL, who TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS notes_matter ON notes(matter, id);
CREATE TABLE IF NOT EXISTS brought(
 thread TEXT NOT NULL, at TEXT NOT NULL, said TEXT NOT NULL, PRIMARY KEY(thread, at)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS arrived(move TEXT PRIMARY KEY, thread TEXT NOT NULL, at TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS went(
 thread TEXT PRIMARY KEY, machine TEXT NOT NULL, there TEXT NOT NULL, at REAL NOT NULL) WITHOUT ROWID;
"""
"""`threads.read` is up to when T3 was read, `shown` the last break after which the open words were brought back, and
`told` when somebody was last asked for a note. `words.at` is the time of the owner's device, and `came` that of T3.
`closed` is 1 for one that needs no note. `brought` has the text of words that came here with a thread that has moved,
where T3 may have left them out. `arrived` has the moves that brought a list here, so that none is taken in twice, and
`went` the threads whose list is on another machine now, or with another thread here if `machine` is empty. What stood here stays, and is no longer counted here."""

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
    with _own_errors(), closing(files.open_sqlite(at, timeout=wait)) as db:
        yield db if db.execute("SELECT 1 FROM sqlite_schema").fetchone() else None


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
            called=threads.one_line(called, 90),
            gone=gone,
            left=away == "departed",
            main=not folder and not parent,
        )
    return found


def _matters(
    db: sqlite3.Connection, ids: Collection[int] | None = None
) -> list[Matter]:
    """Each with its last note, the oldest first."""
    only = "" if ids is None else " WHERE m.id IN (SELECT value FROM json_each(?))"
    given = () if ids is None else (json.dumps([*ids]),)
    rows = db.execute(
        "SELECT m.id, m.title, m.thread, m.project, n.state, n.said, n.at FROM matters m JOIN notes n ON n.id ="
        f" (SELECT max(x.id) FROM notes x WHERE x.matter = m.id){only} ORDER BY m.id",
        given,
    ).fetchall()
    words: dict[int, list[Word]] = defaultdict(list)
    for matter, thread, at in db.execute(
        "SELECT matter, thread, at FROM about ORDER BY at"
    ).fetchall():
        words[matter].append((thread, at))
    return [
        Matter(id_, title, thread, project, state, said, at, words[id_])
        for id_, title, thread, project, state, said, at in rows
    ]


def _without(db: sqlite3.Connection) -> list[Word]:
    """The words that nobody has said anything of, the oldest first."""
    return [
        (thread, at)
        for thread, at in db.execute(
            "SELECT w.thread, w.at FROM words w WHERE NOT w.closed AND NOT EXISTS"
            " (SELECT 1 FROM about a WHERE a.thread = w.thread AND a.at = w.at) ORDER BY w.at"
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
    whole: str
    begins: str


_LINK: Final = re.compile(r"!?\[([^\]\n]*)\]\((t3-(?:context|citation)://[^)\s]*)\)")
_GONE: Final = _Text(
    "(T3 no longer has this message)", "(T3 no longer has this message)"
)


def _files() -> dict[str, str]:
    """Where T3 keeps what was attached, by its ID. An ending comes after that."""
    folder = paths.t3_home() / "userdata" / "attachments"
    with suppress(OSError):
        return {name: str(folder / name) for name in os.listdir(folder)}
    return {}


def _shown(
    text: str,
    attached: Sequence[Mapping[str, Any]],
    files_: Callable[[], Mapping[str, str]] = dict,
    on: str = "",
) -> _Text:
    """A word as somebody reads it who was not there. A summary keeps no picture, so each one is named with its file. For
    another machine also with the name of this one, because T3 takes no picture along."""
    from harness_core.history_t3 import ATTACHMENT_ONLY

    text = "" if text.strip() == ATTACHMENT_ONLY else text
    text = credential_text_without(text)
    lies: Mapping[str, str] = files_() if attached else {}

    def link(found: re.Match[str]) -> str:
        if found[2].startswith("t3-citation:"):
            return "[quotation]"
        return "[picture]" if "/image/" in found[2] else f"[file {found[1]}]"

    plain = _LINK.sub(link, text).strip()
    named: list[str] = []
    for one in attached:
        id_, kind = str(one.get("id") or ""), one.get("type")
        at = next((lies[name] for name in lies if id_ and name.startswith(id_)), "")
        what = "Picture" if kind == "image" else "File"
        named.append(f"[{what}{on and f' on {on}'}: {at or 'T3 no longer has it'}]")
    begins = threads.one_line(plain, 90) or ("[picture]" if named else "(empty)")
    return _Text("\n".join(filter(None, (plain, *named))) or "(empty)", begins)


def credential_text_without(text: str) -> str:
    """What clearly is a password goes. A doubtful one stays, as in the daily text: "the password is wrong on that page" is
    what somebody wants, and it has to come back word for word."""
    from harness_core import credential_text

    out, last = list[str](), 0
    for one in sorted(credential_text.find(text)):
        if one.sure and one.end > last:
            out += [text[last : max(last, one.start)], credential_text.note(one.kind)]
            last = one.end
    return "".join([*out, text[last:]])


def _texts(
    db: sqlite3.Connection, t3: Any, words: Collection[Word], on: str = ""
) -> dict[Word, _Text]:
    """What was typed. A word that came with a thread from another machine is kept here, because T3 has lost its pictures
    on the way."""
    asked = json.dumps(sorted({*words}))
    brought = {
        (thread, at): _shown(said, json.loads(more))
        for thread, at, said, more in db.execute(
            "SELECT b.thread, b.at, json_extract(b.said, '$.text'), json_extract(b.said, '$.attachments')"
            " FROM json_each(?) k JOIN brought b ON b.thread = json_extract(k.value, '$[0]')"
            " AND b.at = json_extract(k.value, '$[1]')",
            (asked,),
        ).fetchall()
    }
    found: dict[Word, _Text] = {}
    lies = cache(_files)
    for thread, at, about in t3.execute(_SAID, (asked,)).fetchall():
        said, more = json.loads(about or "[null, null]")
        found[thread, at] = _shown(str(said or ""), more or [], lies, on)
    return found | brought


def zone() -> tzinfo | None:
    """The owner's own time, where the harness knows it. Most of our machines have another one."""
    from harness_core import history_state

    with suppress(HarnessError):
        return history_state.settings().zone
    return None


def _clock(when: float, now: float, at: tzinfo | None) -> str:
    then = datetime.fromtimestamp(when, UTC).astimezone(at)
    today = datetime.fromtimestamp(now, UTC).astimezone(at).date() == then.date()
    return then.strftime("%H:%M" if today else "%d %b %H:%M")


def _seconds(at: str) -> float:
    with suppress(ValueError):
        return datetime.fromisoformat(at).timestamp()
    return 0.0


def _stamp(when: float) -> str:
    """As T3 writes a time, so that both can be compared as they stand."""
    then = datetime.fromtimestamp(when, UTC)
    return then.strftime("%Y-%m-%dT%H:%M:%S.") + f"{then.microsecond // 1000:03d}Z"


# ---- Between two steps --------------------------------------------------------------------------------------------------

_COMMAND: Final = re.compile(r"\s*/[\w:-]+\s*$")
_HOW: Final = '`harness desk note WORD... --matter "what it is about" --state heard|working|waits|done --said "what became of it"`'
_MORE: Final = "`waits`: for the owner. For a word that needs nothing: `--nothing`. For a matter that is there: `--matter NUMBER`."


class _Known(NamedTuple):
    shown: str
    told: float
    leads: bool


def _take_in(state: Path, t3: Any, me: str, now: float) -> _Known:
    """Write down which words have come since the last time. Only which, and nothing is written if there are none."""
    unpack(state, t3)
    ask = "SELECT read, shown, told, leads FROM threads WHERE thread = ?"
    with _opened(state) as db:
        row = db.execute(ask, (me,)).fetchone() if db else None
    if not row:
        # Nobody is asked about hundreds of old words. But the first one of a new thread came a moment ago, and that is
        # the task itself.
        row = (_stamp(now - AGAIN_S), _broke(t3, me), 0.0, -1)
    read, shown, told, led = row
    _back(state, t3, me)
    rows = t3.execute(_NEW, (me, read)).fetchall()
    came = [
        (me, str(at), str(came_at))
        for came_at, at, typed, text in rows
        if typed and not _COMMAND.match(str(text or ""))
    ]
    leads = int(led > 0 or t3.execute(_WROTE, (me,)).fetchone() is not None)
    upto = max([read, *(str(row[0]) for row in rows)])
    if came or upto != read or leads != led:
        with _writing(state) as db:
            db.executemany("INSERT OR IGNORE INTO words VALUES(?, ?, ?, 0)", came)
            db.execute(
                "INSERT INTO threads VALUES(?, ?, ?, ?, ?) ON CONFLICT(thread) DO UPDATE"
                " SET read = max(read, excluded.read), leads = max(leads, excluded.leads)",
                (me, upto, shown, told, leads),
            )
    return _Known(shown, told, bool(leads))


def beside(state: Path, me: str, now: float, begins: bool, room: int) -> str:
    """What a thread is told between two steps: after a break what is still open, word for word, and else which words
    have no note yet. Nothing for a thread that only the owner writes to."""
    with _t3() as t3:
        known = _take_in(state, t3, me, now)
        if not known.leads:
            return ""
        broke = max(_broke(t3, me), _came(state, me))
        with _opened(state) as db:
            if db is None:
                return ""
            if broke > known.shown:
                said = _again(db, t3, me, now, room, _seconds(broke))
            else:
                mine = [word for word in _without(db) if word[0] == me]
                last = "SELECT max(came) FROM words WHERE thread = ? AND NOT closed"
                came = _seconds(db.execute(last, (me,)).fetchone()[0] or "")
                if not mine or came <= known.told and now - known.told < AGAIN_S:
                    return ""
                said = _asks(mine, _texts(db, t3, mine[:3]), now)
        # Last of all. If the time is over before, nobody has read it, and it comes again.
        with _writing(state) as db:
            db.execute(
                "UPDATE threads SET shown = ?, told = ? WHERE thread = ?",
                (broke, now, me),
            )
    return said


def _broke(t3: Any, me: str) -> str:
    """When this thread last began without what it had known before. Empty if it never has."""
    lost = t3.execute(_BREAK, (me,)).fetchone()
    fresh = t3.execute(_FRESH, (me,)).fetchone()
    return max(str(lost[0] or ""), str(fresh[0] or ""))


def _came(state: Path, me: str) -> str:
    """When this thread came here from another machine with a list. That is a break as well."""
    with _opened(state) as db:
        ask = "SELECT max(at) FROM arrived WHERE thread = ?"
        return str(db.execute(ask, (me,)).fetchone()[0] or "") if db else ""


def _asks(mine: Sequence[Word], texts: Mapping[Word, _Text], now: float) -> str:
    names, at = handles(mine), zone()
    some = ", ".join(
        f'{names[one]} ({_clock(_seconds(one[1]), now, at)} "{texts.get(one, _GONE).begins}")'
        for one in mine[:3]
    )
    more = f", and {len(mine) - 3} more" if len(mine) > 3 else ""
    many = "1 word" if len(mine) == 1 else f"{len(mine)} words"
    return (
        f"{many} of the owner without a note of what became of it: {some}{more}. One command can take several: {_HOW}."
        f" {_MORE}"
    )


def _again(
    db: sqlite3.Connection, t3: Any, me: str, now: float, room: int, broke: float
) -> str:
    """What is open, word for word, for a thread that has lost its own memory of it."""
    place = _where(t3, [me]).get(me)
    all_ = [one for one in _matters(db) if one.state != DONE]
    others = {one.thread for one in all_} | {word[0] for word in _without(db)}
    where = _where(t3, others)

    def mine(thread: str, project: str = "") -> bool:
        """Its own, and in the main folder also what a thread has left behind that nobody reads any more."""
        if thread == me:
            return True
        there = where.get(thread)
        its = there.project if there else project
        left = there is None or there.gone
        return bool(place and place.main and left and its and its == place.project)

    open_ = [one for one in all_ if mine(one.thread, one.project)]
    bare = [word for word in _without(db) if mine(word[0])]
    if not open_ and not bare:
        return ""
    words = [word for one in open_ for word in one.words] + bare
    texts, names, at = _texts(db, t3, words), handles(words), zone()

    def line(word: Word) -> str:
        text = texts.get(word, _GONE).whole
        if len(text) > _LONG:
            text = f"{text[:_LONG]}… [{len(text)} letters in all: `harness desk open --word {names[word]}`]"
        return f"  {names[word]}, {_clock(_seconds(word[1]), now, at)}: {text}"

    # First those of which nobody has said anything.
    parts = [("Without a note yet:", bare)] if bare else []
    for one in open_:
        head = f"Matter {one.id}, {STATES[one.state].lower()}: {one.title}"
        head += f" ({_clock(one.at, now, at)}: {one.said})" if one.said else ""
        parts.append((head, one.words))
    begins = (
        f"What the owner has said and what is not done yet, word for word, because you began anew at {_clock(broke, now, at)}"
        " and a summary does not say what became of it:"
    )
    ends = f"A new note: {_HOW}. {_MORE}"
    left = room - len(begins) - len(ends) - 100
    out: list[str] = []
    for head, some in parts:
        if (part := _fitting(head, [line(word) for word in some], left)) is None:
            break
        out.append(part)
        left -= len(part) + 2
    if len(out) < len(parts):
        more = len(parts) - len(out)
        out.append(f"{more} more, all of it: `harness desk open --full`")
    return "\n\n".join([begins, *out, ends])


def _fitting(head: str, lines: Sequence[str], room: int) -> str | None:
    """As many of the last lines as there is room for, and how many come before them. None if not even one fits."""
    size, last = len(head) + 60, 0
    for one in reversed(lines):
        if size + len(one) + 1 > room:
            break
        size, last = size + len(one) + 1, last + 1
    if not last and (lines or size > room):
        return None
    earlier = len(lines) - last
    before = [f"  ({earlier} earlier: `harness desk open --full`)"] if earlier else []
    return "\n".join([head, *before, *lines[len(lines) - last :]])


# ---- What somebody says of it -------------------------------------------------------------------------------------------


class Refused(HarnessError):
    """A note that cannot be taken, with a sentence for whoever wrote it."""

    def __init__(self, said: str) -> None:
        super().__init__("words_note_refused")
        self.said = said


def _own(text: str, most: int) -> str:
    """What an agent writes for the owner. One line, and no password in it."""
    return threads.one_line(credential_text_without(text), most)


def note(
    state: Path,
    me: str,
    given: Sequence[str],
    *,
    matter: str = "",
    to: str = "",
    said: str = "",
    nothing: bool = False,
    now: float | None = None,
) -> Row:
    """Say what became of some words. `matter` is a number, or the title of a new one."""
    now = time.time() if now is None else now
    if nothing and (matter or to or said):
        raise Refused(
            "`--nothing` closes the words by themselves. Leave the rest away."
        )
    if nothing and not given:
        raise Refused("Say which words need nothing.")
    if not nothing and not matter:
        raise Refused('Say what it is about: `--matter "a few words"`, or the number of one that is there.')  # fmt: skip
    if to and to not in STATES:
        raise Refused(f"There is no state {to!r}. There are: {', '.join(STATES)}.")
    with _t3() as t3:
        if me:
            _take_in(state, t3, me, now)
        return _noted(state, t3, me, given, matter, to, said, nothing, now)


def _noted(
    state: Path,
    t3: Any,
    me: str,
    given: Sequence[str],
    matter: str,
    to: str,
    said: str,
    nothing: bool,
    now: float,
) -> Row:
    with _writing(state) as db:
        here = _where(t3, [me]).get(me)
        words = _named(db, t3, me, here, given)
        if nothing:
            db.executemany("UPDATE words SET closed = 1 WHERE thread = ? AND at = ?", words)  # fmt: skip
            return {"matter": None, "left": _left(db, me)}
        if matter.isdecimal():
            found = _matters(db, [int(matter)])
            if not found:
                raise Refused(f"There is no matter {matter}. `harness desk open` has all of them.")  # fmt: skip
            id_, before = found[0].id, found[0].state
            there = _where(t3, [found[0].thread]).get(found[0].thread)
            of = there.project if there else found[0].project
            if here and of != here.project:
                # Two leads on one machine count in one row, and a wrong number would close what the other one has open.
                raise Refused(f"Matter {matter} belongs to another project. `harness desk open` has those of this one.")  # fmt: skip
            if me and (there is None or there.gone):
                # Nobody reads anything in that thread any more. Whoever goes on with it has it from now on.
                db.execute("UPDATE matters SET thread = ? WHERE id = ?", (me, id_))
        else:
            if not (title := _own(matter, TITLE)):
                raise Refused("A matter needs a title that people understand.")
            if not words:
                raise Refused("Say which words of the owner a new matter is about.")
            before, project = HEARD, here.project if here else ""
            id_ = int(db.execute("INSERT INTO matters(title, thread, project) VALUES(?, ?, ?)", (title, me or words[0][0], project)).lastrowid or 0)  # fmt: skip
        db.executemany("INSERT OR IGNORE INTO about VALUES(?, ?, ?)", [(id_, *word) for word in words])  # fmt: skip
        # A word that comes to a matter that was done is a new word about it, and says nothing of whether that still holds.
        db.execute("INSERT INTO notes(matter, at, state, said, who) VALUES(?, ?, ?, ?, ?)", (id_, now, to or before, _own(said, SAID), me))  # fmt: skip
        return {"matter": _matters(db, [id_])[0], "left": _left(db, me)}


type Row = dict[str, Any]


def _left(db: sqlite3.Connection, me: str) -> list[str]:
    mine = [word for word in _without(db) if word[0] == me]
    return [*handles(mine).values()]


def _named(
    db: sqlite3.Connection, t3: Any, me: str, here: Place | None, given: Sequence[str]
) -> list[Word]:
    """The words with these short names: in this thread, or in another one of the same project."""
    if not given:
        return []
    rows = db.execute("SELECT thread, at FROM words").fetchall()
    where = _where(t3, {row[0] for row in rows})
    near = [
        (thread, at)
        for thread, at in rows
        if thread == me
        or here
        and (there := where.get(thread))
        and there.project == here.project
    ]
    found: list[Word] = []
    for name in dict.fromkeys(one for part in given for one in part.split(",") if one):
        if not re.fullmatch(r"[0-9a-f]{4,64}", name):
            raise Refused(
                f"{name!r} is no short name of a word. They look like `3fa2`."
            )
        fits = [word for word in near if _sum(word).startswith(name)]
        # The same word can be in a thread and in a copy of it.
        fits = [word for word in fits if word[0] == me] or fits
        if not fits:
            raise Refused(f"There is no word {name!r}. `harness desk open --words 20` has the last ones of this thread.")  # fmt: skip
        if len({at for _, at in fits}) > 1:
            longer = ", ".join(sorted(handles(fits).values()))
            raise Refused(f"There are several {name!r}: {longer}. `harness desk open --word {longer.split(',')[0]}` has all of one.")  # fmt: skip
        found.append(fits[0])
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
        if one.thread not in gone and (one.state != DONE or now - one.at < DAY_S)
    ]
    # In a conversation without another agent nobody keeps this.
    ask = "SELECT thread FROM threads WHERE leads = 1"
    led = ({row[0] for row in db.execute(ask)} if db else set[str]()) - gone
    bare = [word for word in (_without(db) if db else []) if word[0] in led]
    ids = {one.thread for one in matters} | {word[0] for word in bare} | {me}
    return _Held(matters, bare, _where(t3, ids - {""}))


def _of_project(held: _Held, me: str, folder: Path) -> tuple[_Held, str]:
    """Only what belongs to one project, and what that is called: the one of this thread, or else of this folder."""
    where = held.where
    project = where[me].project if me in where else _project(where, folder)

    def here(thread: str, kept: str = "") -> bool:
        return project == (where[thread].project if thread in where else kept)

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
            texts = _texts(db, t3, words) if db else {}
            away = _went(db, t3, me, folder)
    return {
        **{"project": title, "matters": held.matters, "bare": held.bare, "now": now},
        **{"texts": texts, "names": handles(words), "unread": unread},
        "elsewhere": elsewhere(state, me, title, away),
    }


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
            add(one.thread, int(one.state == WAITS), 0, at)
    for thread, at in held.bare:
        add(thread, 0, 1, _seconds(at))
    return found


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
            ask = "SELECT thread FROM arrived UNION SELECT thread FROM went"
            also = [row[0] for row in db.execute(ask)] if db else []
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
                about |= {"called": row.get("title", "")}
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
                away = _went(db, t3, me, folder)
    except Unread:
        # The brief says already that something of this machine may be missing, and the radar what it is.
        return []
    here = [*_counts(held).values()]
    there = elsewhere(state, me, title, away)
    parts = [Count(*(sum(some) for some in zip(*here, strict=True)))] if here else []
    out = [f"{_many(one)} here" for one in parts]
    out += [f"{_many(row)} on {row['name']}" for row in there[:3]]
    out += ["a list that came here cannot be read"] if unread else []
    if not out:
        return []
    return [f"What the owner has said: {'; '.join(out)}. If they ask what is open: `harness desk open`."]  # fmt: skip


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


def _end(text: str) -> str:
    return text if text.endswith((".", "!", "?", "…")) else f"{text}."


def render(found: Row, full: bool = False) -> list[str]:
    """For the owner: in plain words, what waits for them first."""
    matters: list[Matter] = found["matters"]
    bare: list[Word] = found["bare"]
    away = [
        f'On {row["name"]}, in "{row["called"] or row["thread"]}": {_many(row)}. The list lies there: {neighbours.send(row["machine"], row["thread"])}'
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
        text: _Text = texts.get(word, _GONE)
        when = _clock(_seconds(word[1]), now, at)
        if full:
            return f"       {names[word]}, {when}: {text.whole}"
        return f'{when} "{text.begins}"'

    still = [one for one in matters if one.state != DONE]
    of = f" in {found['project']}" if found["project"] else ""
    out = [f"What the owner has said{of}: {len(still)} open"]
    for state, title in STATES.items():
        some = [one for one in matters if one.state == state]
        if not some:
            continue
        out += ["", f"{title}{' since yesterday' if state == DONE else ''} ({len(some)})"]  # fmt: skip
        for one in some:
            line = f"  {one.id:>3}  {_end(one.title)}"
            line += f" {_end(one.said)}" if one.said else ""
            out.append(f"{line} ({_clock(one.at, now, at)})")
            if full:
                out += map(said, one.words)
            elif one.words:
                more = f", and {len(one.words) - 1} more" if len(one.words) > 1 else ""
                out.append(f"       {said(one.words[0])}{more}")
    if bare:
        out += ["", f"Nobody has said yet what became of these ({len(bare)})"]
        out += [said(one) if full else f"  {names[one]}  {said(one)}" for one in bare]
    return [*out, "", *away] if away else out


def earlier(state: Path, me: str, many: int) -> list[tuple[str, str, str]]:
    """The last words of this thread, also those from before anybody kept this, with their short names."""
    with _t3() as t3:
        rows = [(me, str(at)) for at, _ in t3.execute(_EARLIER, (me, many)).fetchall()]
        with _writing(state) as db:
            # Nobody is asked about an old one. It is only there so that somebody can say something of it.
            db.executemany("INSERT OR IGNORE INTO words VALUES(?, ?, '', 1)", rows)
            texts = _texts(db, t3, rows)
            all_ = [(t, a) for t, a in db.execute("SELECT thread, at FROM words WHERE thread = ?", (me,))]  # fmt: skip
    names, at, now = handles(all_), zone(), time.time()
    return [
        (names[one], _clock(_seconds(one[1]), now, at), texts.get(one, _GONE).begins)
        for one in reversed(rows)
    ]


def whole(state: Path, me: str, name: str) -> str:
    """One word, all of it."""
    with _t3() as t3, _opened(state) as db:
        if db is None:
            raise Refused(f"There is no word {name!r}.")
        word, *_ = _named(db, t3, me, _where(t3, [me]).get(me), [name])
        return _texts(db, t3, [word]).get(word, _GONE).whole


# ---- To another machine -------------------------------------------------------------------------------------------------


def leaving(state: Path, thread: str, on: str, now: float) -> Row:
    """All that is open in a thread, for the machine it has gone to: each matter with all that was said of it, and the
    owner's words in full, because T3 takes only those of this thread along, and no picture. `on` is what this machine is
    called. Nothing if there is nothing."""
    if not _any(state):
        return {}
    with _t3() as t3:
        _take_in(state, t3, thread, now)
        with _opened(state) as db:
            if db is None:
                return {}
            held = _held(db, t3, now)
            matters = [one for one in held.matters if one.thread == thread]
            bare = [word for word in held.bare if word[0] == thread]
            if not matters and not bare:
                return {}
            words = {word for one in matters for word in one.words} | {*bare}
            notes: dict[int, list[tuple[float, str, str]]] = defaultdict(list)
            for matter, at, to, said in db.execute(
                "SELECT matter, at, state, said FROM notes WHERE matter IN (SELECT value FROM json_each(?)) ORDER BY id",
                (json.dumps([one.id for one in matters]),),
            ).fetchall():
                notes[matter].append((at, to, said))
            texts = _texts(db, t3, words, on)
    return {
        "thread": thread,
        "matters": [
            {"title": one.title, "words": one.words, "notes": notes[one.id]}
            for one in matters
        ],
        "bare": [at for _, at in bare],
        "texts": [[*word, texts.get(word, _GONE).whole] for word in sorted(words)],
    }


def went(state: Path, thread: str, machine: str, there: str, now: float) -> None:
    """The list has arrived there. From now on this machine only says where it is."""
    with _writing(state) as db:
        row = (thread, machine, there, now)
        db.execute("INSERT OR REPLACE INTO went VALUES(?, ?, ?, ?)", row)


def _went(db: sqlite3.Connection | None, t3: Any, me: str, folder: Path) -> list[Row]:
    """How much was open in the threads of this project that have left, when they did."""
    ask = "SELECT thread, machine, there FROM went WHERE machine <> ''"
    if not db or not (rows := db.execute(ask).fetchall()):
        return []
    to = {thread: (machine, there) for thread, machine, there in rows}
    ask = "SELECT thread FROM threads WHERE leads = 1"
    led = to.keys() & {row[0] for row in db.execute(ask)}
    old = [one for one in _matters(db) if one.thread in to and one.state != DONE]
    bare = [word for word in _without(db) if word[0] in led]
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


def _back(state: Path, t3: Any, me: str) -> None:
    """A thread that T3 has here again under the same address, without a list from there, has the one it left here."""
    ask = "SELECT 1 FROM went WHERE thread = ?"
    with _opened(state) as db:
        if not db or not db.execute(ask, (me,)).fetchone():
            return
    there = _where(t3, [me]).get(me)
    if there is None or there.left:
        return
    with _writing(state) as db:
        db.execute("DELETE FROM went WHERE thread = ?", (me,))


def unpack(state: Path, t3: Any) -> list[str]:
    """Take in the lists that have come with threads from other machines. `move_there.words` lays each one down as a
    file, because the harness here may have been too old for it then. The file goes when its list is on the disk. One that
    cannot be read stays, holds up no other list, and is returned."""
    lie, unread = store(state).parent / "arrived", list[str]()
    with suppress(FileNotFoundError):
        for name in sorted(os.listdir(lie)):
            if name.endswith(".json") and not name.startswith("."):
                # harness: allow-loop-io one file for each thread that has just come, and it is gone after that
                if not _unpack(state, t3, lie / name):
                    unread.append(str(lie / name))
    return unread


def _unpack(state: Path, t3: Any, file: Path) -> bool:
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
        ]
        bare = [(new, str(at), now) for at in gives["bare"]]
        matters = [
            (
                _own(str(one["title"]), TITLE),
                [here(word) for word in one["words"]],
                [
                    # A newer harness can have a state that nobody knows here. It is open then.
                    (
                        float(at),
                        to if to in STATES else HEARD,
                        _own(str(what), SAID),
                        new,
                    )
                    for at, to, what in one["notes"]
                ],
            )
            for one in gives["matters"]
        ]
    except FileNotFoundError:
        return True  # Another command has just done it.
    except (OSError, *neighbours_list.ODD):
        return False
    there = _where(t3, [new]).get(new)
    with _writing(state) as db:
        ask = "SELECT 1 FROM arrived WHERE move = ?"
        if not db.execute(ask, (file.stem,)).fetchone():
            _lay(db, new, there.project if there else "", texts, bare, matters)
            # The thread that had left this machine is back under another address, and what is open stands here.
            db.execute("UPDATE went SET machine = '', there = ? WHERE there = ?", (new, old))  # fmt: skip
            db.execute("INSERT INTO arrived VALUES(?, ?, ?)", (file.stem, new, now))
            db.execute(
                "INSERT INTO threads VALUES(?, ?, '', 0, 1) ON CONFLICT(thread) DO UPDATE SET leads = 1",
                (new, now),
            )
    file.unlink(missing_ok=True)
    return True


def _lay(
    db: sqlite3.Connection,
    thread: str,
    project: str,
    texts: Sequence[tuple[str, str, str]],
    bare: Sequence[tuple[str, str, str]],
    matters: Sequence[tuple[str, list[Word], list[tuple[float, str, str, str]]]],
) -> None:
    if gone := db.execute("SELECT at FROM went WHERE thread = ?", (thread,)).fetchone():
        # It was here before. What it took along has come back with it, as it is now.
        db.execute("DELETE FROM went WHERE thread = ?", (thread,))
        old = {
            one.id
            for one in _matters(db)
            if one.thread == thread and (one.state != DONE or gone[0] - one.at < DAY_S)
        }
        for table, key in (("about", "matter"), ("notes", "matter"), ("matters", "id")):
            # harness: allow-loop-io three tables, however many matters there are
            db.execute(f"DELETE FROM {table} WHERE {key} IN (SELECT value FROM json_each(?))", (json.dumps([*old]),))  # fmt: skip
    db.executemany("INSERT OR REPLACE INTO brought VALUES(?, ?, ?)", texts)
    db.executemany("INSERT OR IGNORE INTO words VALUES(?, ?, ?, 0)", bare)
    first = int(db.execute("SELECT coalesce(max(id), 0) FROM matters").fetchone()[0]) + 1  # fmt: skip
    of = [*enumerate(matters, first)]
    db.executemany("INSERT INTO matters VALUES(?, ?, ?, ?)", [(id_, title, thread, project) for id_, (title, _, _) in of])  # fmt: skip
    db.executemany("INSERT OR IGNORE INTO about VALUES(?, ?, ?)", [(id_, *word) for id_, (_, words, _) in of for word in words])  # fmt: skip
    db.executemany("INSERT INTO notes(matter, at, state, said, who) VALUES(?, ?, ?, ?, ?)", [(id_, *note_) for id_, (_, _, notes) in of for note_ in notes])  # fmt: skip
