"""A lesson at the moment for which it was learned.

A note is read at the start of a session, or when somebody asks. By the time it matters nobody thinks of it. So a note can
name its moment in the first line of its text:

    Moment: order. Not for: review, reader. Unless: how others, others solve.

What follows, up to ``**Why:**``, is said to whoever gets an order from another agent, once in each thread. ``Moment: reading.``
is said instead to whoever is to read what somebody else has made: how the answer ends with each piece, and all else once in a
conversation (`said_once`). It stays out where the title has one of the
first words or the order one of the others. The first order also gets the hand-in form if it doesn't give it itself.

It is said where the message arrives, on every provider, whoever has sent it. `harness memory status` shows how often it had to be.
"""

import json
import re
import sqlite3
import time
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from urllib.parse import unquote

from harness_core import (
    goes_on,
    migration_view,
    neighbours,
    paths,
    said_once,
    threads,
)
from harness_core.memory import ask, folders, stores

type Row = Mapping[str, Any]

ORDER: Final = "order"
READING: Final = "reading"
MOST: Final = 2
"""So many lessons for all machines are said with one message, and as many of the project, the newest first. With more of them none
is heard."""
KEPT_S: Final = 90 * 86_400
WAIT_S: Final = 0.1
"""So long a hook waits for the count at most."""
_SENT: Final = re.compile(
    r"\s*(?:<t3_code_instructions>.*?</t3_code_instructions>\s*)?"
    r'\[T3 Code: the agent in T3 thread "[^"]{1,300}"(?: on linked environment "[^"]{1,300}")? sent this message, not the user\.\]\s*',
    re.S,
)
"""So T3 begins what one agent sends another. After a change of provider the first prompt has old messages in it, and only one
that begins so has just come."""
_ROLE: Final = re.compile(r"Act as the (\w+) sub-agent for this task\.\s*")
_LINK: Final = re.compile(r"Read the message with t3_thread_read (\{.*\})\s*\Z", re.S)
"""T3 gives Codex most messages only so, 85 of 100 on 26 December 2026."""
_ITEM: Final = "turn-item:message:"
_DDL: Final = """
CREATE TABLE IF NOT EXISTS lessons_got(
  thread TEXT NOT NULL, store TEXT NOT NULL, name TEXT NOT NULL, at REAL NOT NULL, lacked INTEGER NOT NULL,
  PRIMARY KEY(thread, store, name, at)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS lessons_got_at ON lessons_got(at);
"""
"""What was said to which thread, and whether the message had lacked it. A project and the machine can have a note of the same
name, so its folder belongs to it. Without a name: this thread has had its first message."""
type Key = tuple[str, str]
HANDED: Final[Key] = ("", "the hand-in lines")
_NEXT: Final = re.compile(
    r"\byour (?:new|next) (?:piece|task|unit|job)\b|\ba (?:new|next) (?:piece|task|unit|job) for you\b",
    re.I,
)
"""How a message begins that gives a thread something new. Of 31,000 messages in three days a few dozen did."""
_TO_READ: Final = re.compile(
    r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,64}\b|\b(?:diff|difference|packet)\b|\.(?:md|patch|bundle)\b|/pull/\d",
    re.I,
)
"""A message to a reader that asks for a reading names what there is to read. How it asks says less: of 40 that a list of such
words had left out, 26 asked for one."""
_OTHERS: Final = ("implementation", "design", "test", "research")
"""The roles of `delegate_task` for whoever doesn't read a piece, whatever their title says. The others name none."""
_BRIEF: Final = re.compile(r"\s*\[reading [0-9a-f]{8}\]")
"""So the brief begins that `harness desk say --ready` prints. It asks what its round needs (`readings.task`)."""
_FIRST: Final = re.compile(
    r"Moment: (\w+)\.(?: Not for: ([^.]+)\.)?(?: Unless: ([^.]+)\.)?"
)
_HAND_IN: Final = (
    "End your hand-in with five lines. Use 'nothing' where it fits.\n"
    "Asked: Quote the request. If nobody asked, say why.\n"
    "Seen: What you used, where, when, and what came out. A picture path is fine.\n"
    "Not done: What is still missing from the order.\n"
    "Different from the order: What you did differently and why.\n"
    "For people: What is new for somebody who uses it, in words that they use themselves."
)
_HAND_IN_FIELDS: Final = (
    r"\basked\s*:|--asked(?![\w-])",
    r"\bseen\s*:|--seen(?![\w-])",
    r"\bnot\s+done\s*:|--(?:not-done|unchecked)(?![\w-])",
    r"\bdifferent\s+from\s+the\s+order\s*:|--different(?![\w-])",
    r"\bfor\s+people\s*:|--people(?![\w-])",
)
_READ_ONLY: Final = re.compile(
    r"^\s*(?:[#*]+\s*)?(?:read[- ]only|review[- ]only|research(?:[- ]only)?)\s*(?:[.:·—]|$)",
    re.I,
)


_LAST: Final = re.compile(r"\W{0,4}Your last line\b", re.I)
"""How the part of a lesson begins that says how an answer ends. A program counts only that line, and 12 of 14 readers who had just
read it wrote it."""


def _each_time(text: str) -> str:
    """With each piece again: how the answer ends, up to the end of the sentence that shows it."""
    out: list[str] = []
    for line in text.split("\n"):
        end = line.find("`. ") + 2 if _LAST.match(line) else 0
        if end:
            shows, rest = (line[:end], line[end:].strip()) if end > 1 else (line, "")
            out += [said_once.EVERY + shows, *([rest] if rest else [])]
        else:
            out.append(line)
    return "\n".join(out)


class Lesson(NamedTuple):
    key: Key
    """The folder of its note, and the name."""
    not_for: tuple[str, ...]
    unless: tuple[str, ...]
    text: str


def _words(listed: str | None) -> tuple[str, ...]:
    return tuple(
        word for one in (listed or "").split(",") if (word := one.strip().lower())
    )


def _named(store: stores.Store, moment: str) -> bool:
    """Whether a note there names this moment at all. To read all of them with their marks and rules takes much longer."""
    line = f"\nMoment: {moment}.".encode()
    for path in store.folder.rglob("*.md"):
        with suppress(OSError):
            if path.is_file() and line in path.read_bytes():
                return True
    return False


_kept: Final[dict[tuple[Path, str], tuple[object, list[tuple[int, Lesson]]]]] = {}


def _of(config: paths.HarnessPaths, store: stores.Store, moment: str) -> list[tuple[int, Lesson]]:  # fmt: skip
    """Those in one folder that still hold, with their time. A worker reads them again once anything has changed that decides
    about them: to read them takes 15 ms, and a prompt waits 20."""
    with folders.opened(store) as top:
        listed = folders.listing(top)
    private: object = store.origin and store.origin.vouched
    if store.scope == "machine" and not store.origin:
        with suppress(FileNotFoundError):
            private = (info := config.leak_denylist.stat()).st_mtime_ns, info.st_size
    now, key = (store.folder, store.rules, listed, private), (store.path, moment)
    if (known := _kept.get(key)) and known[0] == now:
        return known[1]
    found: list[tuple[int, Lesson]] = []
    for seen in ask.look(config, store).notes if _named(store, moment) else ():
        first, _, rest = seen.note.body.partition("\n")
        about = _FIRST.fullmatch(first.strip())
        text = rest.partition("**Why:**")[0].strip()
        if seen.current and about and about[1] == moment and text:
            its = str(store.path), seen.note.name
            found.append((seen.at, Lesson(its, _words(about[2]), _words(about[3]), text)))  # fmt: skip
    _kept[key] = now, found
    return found


def warm(config: paths.HarnessPaths) -> None:
    """Read the lessons for everybody before the first prompt asks for them."""
    with suppress(*neighbours.broken()):
        for store in (stores.machine_store(config), stores.copy_store(config)):
            for moment in (ORDER, READING) if store.present else ():
                _of(config, store, moment)


def lessons(config: paths.HarnessPaths, found: Collection[stores.Store], provider: str, moment: str) -> list[Lesson]:  # fmt: skip
    """Those that this provider gets, the newest first."""
    its = [one for store in found if store.present and stores.may_read(store, provider) for one in _of(config, store, moment)]  # fmt: skip
    return [lesson for _, lesson in sorted(its, key=lambda one: -one[0])]


class Came(NamedTuple):
    """A message as the thread knows it that has just got it."""

    title: str
    role: str
    text: str
    first: bool
    got: frozenset[Key]
    """What was said in this thread already."""


def _got(config: paths.HarnessPaths, db: sqlite3.Connection, me: str) -> frozenset[Key]:  # fmt: skip
    """In this conversation. One that has begun anew with a packet knows nothing of what was said before."""
    from harness_core import packet

    ask = "SELECT DISTINCT store, name FROM lessons_got WHERE thread = ? AND at >= ?"
    since = packet.anew_at(config.state, me)
    return frozenset((store, name) for store, name in db.execute(ask, (me, since)))


def _look(config: paths.HarnessPaths, me: str, body: str) -> Came | None:
    """The message, if it can be an order or give something to read. T3 is only asked then, and for a thread's first one."""
    with migration_view.opened(_store(config), WAIT_S) as db:
        got = _got(config, db, me) if db else frozenset[Key]()
    link = _LINK.match(body)
    if got and not link and not _TO_READ.search(body) and not _NEXT.search(body[:1500]):  # fmt: skip
        return None
    came = arrived(me, body)
    return came and came._replace(first=not got and came.first, got=got)


def arrived(me: str, body: str) -> Came | None:
    """What T3 knows of a message (`sent`) that has just come. None if it doesn't know the thread. Another message can have come
    right behind the first one, so that is told by itself and not by how many there are. Only the first order names the role of
    a helper, who has it in all that follow."""
    link = _LINK.match(body)
    message = unquote(str(json.loads(link[1])["itemId"]).removeprefix(_ITEM)) if link else ""  # fmt: skip
    if not (came := threads.came(me, message)):
        return None
    body = came.text or body
    role = _ROLE.match(body)
    same = message == came.first if message else _begin(body) == _begin(came.first_text)
    its = role or _ROLE.match(came.first_text)
    return Came(came.title, its[1] if its else "", body[role.end() :] if role else body, same, frozenset())  # fmt: skip


def _begin(text: str) -> str:
    return " ".join(text[:2000].split())[:500]


def only_reads(came: Came) -> bool:
    """Whether this thread reads what others have made."""
    return came.role == "review" or came.role not in _OTHERS and goes_on.reads(came.title)  # fmt: skip


def _moment(came: Came) -> str:
    """Empty for a message that gives nobody anything to read or to do."""
    if _BRIEF.match(came.text):
        return ""
    begins = came.first or _NEXT.search(came.text[:1500])
    if only_reads(came):
        return READING if begins or _TO_READ.search(came.text) else ""
    return ORDER if begins else ""


def writes(came: Came) -> bool:
    """Whether whoever gets this order hands something in. An order to read or to research says so itself."""
    return came.role != "research" and not _READ_ONLY.match(came.title) and not _READ_ONLY.match(came.text)  # fmt: skip


def sent(payload: Row) -> str:
    """The message of another agent with which a turn has just begun, without what T3 writes above it. Empty for all else."""
    said = asked(payload)
    return said[by.end() :] if (by := _SENT.match(said)) else ""


def asked(payload: Row) -> str:
    """What a person or another agent has just said, with which a turn begins. Empty at every later step: Gemini asks before each one, with
    the same message."""
    steps = payload.get("invocationNum")
    said = payload.get("prompt" if steps is None else "lastUserInput")
    return said if isinstance(said, str) and not steps else ""


def folder(payload: Row) -> str:
    """Where the thread works. Gemini names it in its own way, and whoever answers here works in no project."""
    spaces: object = payload.get("workspacePaths")
    first = next(iter(cast(list[object], spaces)), "") if isinstance(spaces, list) else ""  # fmt: skip
    return str(payload.get("cwd") or first or "")


def come(config: paths.HarnessPaths, provider: str, payload: Row, me: str, later: list[Callable[[], str]]) -> str:  # fmt: skip
    """What this thread is told beside a message of another agent that has just come. The lessons of its own project go to
    `later`, because to find their folder takes longer than a prompt waits. A message never waits for a note, and it comes
    without one if that can't be read."""
    if not (body := sent(payload)):
        return ""
    with suppress(*neighbours.broken(), LookupError):
        if not (came := _look(config, me, body)):
            return ""
        moment, now = _moment(came), time.time()
        known: list[Lesson] = []
        if moment:
            later.append(lambda: _own(config, provider, payload, me, came, moment, now))  # fmt: skip
            for_all = [stores.machine_store(config), stores.copy_store(config)]
            known = lessons(config, for_all, provider, moment)
        if moment == ORDER and writes(came):
            known.append(Lesson(HANDED, (), (), _HAND_IN))
        return "\n\n".join(_say(config, me, came, moment, known, now))
    return ""


def _has(came: Came, lesson: Lesson) -> bool:
    """Whether the message says it itself."""
    if lesson.key == HANDED:
        return all(re.search(field, came.text, re.I) for field in _HAND_IN_FIELDS)
    text = f"{came.title}\n{came.text}"
    return lesson.text in text or any(word in text.lower() for word in lesson.unless)


def _say(config: paths.HarnessPaths, me: str, came: Came, moment: str, known: Collection[Lesson], now: float) -> list[str]:  # fmt: skip
    """The lessons that a message lacks. They are noted first and then said, because two messages can come at the same time."""
    title = f"{came.title} {came.role}".lower()
    rows, out = dict[Key, bool](), dict[Key, str]()
    for lesson in known:
        again = moment == ORDER and lesson.key in came.got
        if again or any(word in title for word in lesson.not_for):
            continue
        if _has(came, lesson):
            rows[lesson.key] = False
        elif len(out) < MOST or lesson.key == HANDED:
            rows[lesson.key], out[lesson.key] = True, lesson.text
    new = _note(config, me, moment, rows, now)
    said = [text for key, text in out.items() if key in new]
    return [*map(_each_time, said)] if moment == READING else said


def _own(config: paths.HarnessPaths, provider: str, payload: Row, me: str, came: Came, moment: str, now: float) -> str:  # fmt: skip
    """The lessons of the thread's own project. They come behind the messages, as one of the texts that are said as they are."""
    with suppress(*neighbours.broken()):
        its = stores.project_stores(config, Path(folder(payload) or "."))
        said = _say(config, me, came, moment, lessons(config, its, provider, moment), now)  # fmt: skip
        return said_once.in_event("\n\n".join(said))
    return ""


def _store(config: paths.HarnessPaths) -> Path:
    return config.memory_dir / "moments.sqlite3"


def _note(config: paths.HarnessPaths, me: str, moment: str, rows: Mapping[Key, bool], now: float) -> Collection[Key]:  # fmt: skip
    """Returns what is new for this thread. If it can't be kept, all of it is said, and comes once more."""
    with suppress(*neighbours.broken()):
        with migration_view.writing(config.state, _store(config), WAIT_S, also=_DDL) as db:  # fmt: skip
            got = _got(config, db, me)
            new = {key: lacks for key, lacks in rows.items() if moment != ORDER or key not in got}  # fmt: skip
            said = new or ({} if got else {("", ""): False})
            db.execute("DELETE FROM lessons_got WHERE at < ?", (now - KEPT_S,))
            db.executemany(
                "INSERT OR IGNORE INTO lessons_got(thread, store, name, at, lacked) VALUES(?, ?, ?, ?, ?)",
                [(me, *key, now, int(lacks)) for key, lacks in said.items()],
            )
        return new.keys()
    return rows.keys()


class Told(NamedTuple):
    """How often a lesson had to be said, how often the message had it, and when last."""

    name: str
    said: int
    there: int
    at: float
    store: str


def told(config: paths.HarnessPaths, given: Collection[stores.Store]) -> list[Told]:
    """Only of the folders that whoever asks may read: a name can say something about another project."""
    mine = json.dumps([HANDED[0], *(str(store.path) for store in given)])
    with suppress(*neighbours.broken()), migration_view.opened(_store(config)) as db:
        rows = db.execute("SELECT name, sum(lacked), count(*) - sum(lacked), max(at), store FROM lessons_got WHERE name <> '' AND store IN (SELECT value FROM json_each(?)) GROUP BY store, name ORDER BY store, name", (mine,)) if db else ()  # fmt: skip
        return [Told(*row) for row in rows]
    return []
