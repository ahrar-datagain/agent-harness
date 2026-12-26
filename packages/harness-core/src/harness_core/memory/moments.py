"""A lesson at the moment for which it was learned.

A note is read at the start of a session, or when somebody asks. By the time it matters nobody thinks of it. So a note can
name its moment in the first line of its text:

    Moment: order. Not for: review, reader. Unless: how others, others solve.

What follows, up to ``**Why:**``, is said to whoever gets an order from another agent, once in each thread. ``Moment: reading.``
is said instead to whoever is to read what somebody else has made, with each piece. It stays out where the title has one of the
first words or the order one of the others. The first order also gets the hand-in form if it doesn't give it itself.

It is said where the message arrives, on every provider: that thread knows its own title, and T3 whoever wrote to it.
"""

import json
import os
import re
import time
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple
from urllib.parse import unquote

from harness_core import goes_on, migration_view, neighbours, paths, threads
from harness_core.memory import ask, folders, stores

type Row = Mapping[str, Any]

ORDER: Final = "order"
READING: Final = "reading"
MOST: Final = 2
"""So many lessons go into one order, the newest first. With more of them none is heard."""
KEPT_S: Final = 90 * 86_400
WAIT_S: Final = 0.1
"""So long a hook waits for the count at most."""
_SENT: Final = re.compile(
    r"\s*(?:<t3_code_instructions>.*?</t3_code_instructions>\s*)?"
    r'\[T3 Code: the agent in T3 thread "([^"]{1,300})"(?: on linked environment "([^"]{1,300})")? sent this message, not the user\.\]\s*',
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
  thread TEXT NOT NULL, name TEXT NOT NULL, at REAL NOT NULL, lacked INTEGER NOT NULL, title TEXT NOT NULL, sender TEXT NOT NULL,
  PRIMARY KEY(thread, name, at)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS lessons_got_at ON lessons_got(at);
"""
"""What was said to which thread, and whether the message had lacked it. Without a name: this thread has had its first message.
`sender` is the provider of whoever wrote, if it is known here."""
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
    "End your hand-in with four lines. Use 'nothing' where it fits.\n"
    "Asked: Quote the request. If nobody asked, say why.\n"
    "Seen: What you used, where, when, and what came out. A picture path is fine.\n"
    "Not done: What is still missing from the order.\n"
    "Different from the order: What you did differently and why."
)
_HAND_IN_FIELDS: Final = (
    r"\basked\s*:|--asked(?![\w-])",
    r"\bseen\s*:|--seen(?![\w-])",
    r"\bnot\s+done\s*:|--(?:not-done|unchecked)(?![\w-])",
    r"\bdifferent\s+from\s+the\s+order\s*:|--different(?![\w-])",
)
_READ_ONLY: Final = re.compile(
    r"^\s*(?:[#*]+\s*)?(?:read[- ]only|review[- ]only|research(?:[- ]only)?)\s*(?:[.:·—]|$)",
    re.I,
)


class Lesson(NamedTuple):
    name: str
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
    for path in store.folder.glob("*.md"):
        with suppress(OSError):
            if path.is_file() and line in path.read_bytes():
                return True
    return False


type Stamp = tuple[object, ...]
_kept: Final[dict[tuple[Path, str], tuple[Stamp, list[tuple[int, Lesson]]]]] = {}


def _of(config: paths.HarnessPaths, store: stores.Store, moment: str) -> list[tuple[int, Lesson]]:  # fmt: skip
    """Those in one folder that still hold, with their time. A worker reads them again once something in the folder has
    changed: all of them take 15 ms, and a prompt waits 20."""
    with os.scandir(store.folder) as inside:
        now = sorted((one.name, (info := one.stat()).st_mtime_ns, info.st_size) for one in inside)  # fmt: skip
    with suppress(FileNotFoundError):
        now.append(("", (store.folder / folders.AREA / folders.MARKS).stat().st_mtime_ns, 0))  # fmt: skip
    if (known := _kept.get((store.folder, moment))) and known[0] == tuple(now):
        return known[1]
    found: list[tuple[int, Lesson]] = []
    for seen in ask.look(config, store).notes if _named(store, moment) else ():
        first, _, rest = seen.note.body.partition("\n")
        about = _FIRST.fullmatch(first.strip())
        text = rest.partition("**Why:**")[0].strip()
        if seen.current and about and about[1] == moment and text:
            words = _words(about[2]), _words(about[3])
            found.append((seen.at, Lesson(seen.note.name, *words, text)))
    _kept[store.folder, moment] = tuple(now), found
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


class _Came(NamedTuple):
    """A message as the thread knows it that has just got it."""

    title: str
    role: str
    text: str
    first: bool
    sender: str
    # What was said in this thread already.
    got: frozenset[str]


def _look(config: paths.HarnessPaths, me: str, sent: re.Match[str], body: str) -> _Came | None:  # fmt: skip
    """The message, if it can be an order or give something to read. T3 is only asked then, and for a thread's first one."""
    with migration_view.opened(_store(config), WAIT_S) as db:
        rows = db.execute("SELECT DISTINCT name FROM lessons_got WHERE thread = ?", (me,)).fetchall() if db else []  # fmt: skip
    got = frozenset(row[0] for row in rows)
    link = _LINK.match(body)
    if got and not link and not _TO_READ.search(body) and not _NEXT.search(body[:1500]):  # fmt: skip
        return None
    message = unquote(str(json.loads(link[1])["itemId"]).removeprefix(_ITEM)) if link else ""  # fmt: skip
    sender, far = sent.groups()
    came = threads.came(me, message, "" if far else sender)
    if not came:
        return None
    text = came.text or body
    role = _ROLE.match(text)
    # Another message can have come right behind the first one, so it is told by itself and not by how many there are.
    same = message == came.first if message else _begin(body) == _begin(came.first_text)
    first = not got and same
    return _Came(came.title, role[1] if role else "", text[role.end() :] if role else text, first, came.sender or "elsewhere", got)  # fmt: skip


def _begin(text: str) -> str:
    return " ".join(text[:2000].split())[:500]


def _moment(came: _Came) -> str:
    """Empty for a message that gives nobody anything to read or to do."""
    if _BRIEF.match(came.text):
        return ""
    begins = came.first or _NEXT.search(came.text[:1500])
    if came.role == "review" or came.role not in _OTHERS and goes_on.reads(came.title):
        return READING if begins or _TO_READ.search(came.text) else ""
    return ORDER if begins else ""


def _needs_hand_in(came: _Came) -> bool:
    """Use explicit reading or research instructions and recognize a form the order already gives."""
    if came.role == "research" or _READ_ONLY.match(came.title) or _READ_ONLY.match(came.text):  # fmt: skip
        return False
    return not all(re.search(field, came.text, re.I) for field in _HAND_IN_FIELDS)


def come(config: paths.HarnessPaths, provider: str, payload: Row, me: str, later: list[Callable[[], str]]) -> str:  # fmt: skip
    """What this thread is told beside a message of another agent that has just come. What takes longer than a prompt waits goes
    to `later`: the lessons of its own project, whose folder has to be found first, and the count."""
    steps = payload.get("invocationNum")
    said = payload.get("prompt" if steps is None else "lastUserInput")
    # Gemini asks before each step of its turn, with the same message.
    if steps or not isinstance(said, str) or not (sent := _SENT.match(said)):
        return ""
    # A message never waits for a note, and it comes without one if that can't be read.
    out: list[str] = []
    with suppress(*neighbours.broken(), LookupError):
        if not (came := _look(config, me, sent, said[sent.end() :])):
            return ""
        moment = _moment(came)
        notes = _Notes(came, moment)
        later.append(lambda: _rest(config, provider, payload, me, notes))
        if moment == ORDER and came.first and _needs_hand_in(came):
            out.append(_HAND_IN)
        if moment:
            for_all = [stores.machine_store(config), stores.copy_store(config)]
            out[:0] = notes.lacks(lessons(config, for_all, provider, moment))
    return "\n\n".join(out)


class _Notes:
    """The lessons for one message: which it has itself, and which it lacks."""

    def __init__(self, came: _Came, moment: str) -> None:
        self.came, self.moment = came, moment
        self.rows: dict[str, bool] = {}

    def lacks(self, known: Collection[Lesson]) -> list[str]:
        came = self.came
        title, text = f"{came.title} {came.role}".lower(), f"{came.title}\n{came.text}"
        out: list[str] = []
        for lesson in known:
            again = self.moment == ORDER and lesson.name in came.got
            if again or any(word in title for word in lesson.not_for):
                continue
            there = lesson.text in text or any(word in text.lower() for word in lesson.unless)  # fmt: skip
            if there or sum(self.rows.values()) < MOST:
                self.rows[lesson.name] = not there
                out += [] if there else [lesson.text]
        return out


def _rest(config: paths.HarnessPaths, provider: str, payload: Row, me: str, notes: _Notes) -> str:  # fmt: skip
    out: list[str] = []
    with suppress(*neighbours.broken()):
        if notes.moment:
            own = stores.project_stores(config, Path(payload.get("cwd") or "."))
            out = notes.lacks(lessons(config, own, provider, notes.moment))
    # What was said is noted also if the rules of this project can't be read.
    with suppress(*neighbours.broken()):
        _note(config, me, notes)
    return "\n\n".join(out)


def _store(config: paths.HarnessPaths) -> Path:
    return config.memory_dir / "moments.sqlite3"


def _note(config: paths.HarnessPaths, me: str, notes: _Notes) -> None:
    """If this can't be kept, a lesson comes once more."""
    came, now = notes.came, time.time()
    said = {**notes.rows} or ({} if came.got else {"": False})
    title = threads.one_line(came.title, 120)
    if said:
        with migration_view.writing(config.state, _store(config), WAIT_S, also=_DDL) as db:  # fmt: skip
            db.execute("DELETE FROM lessons_got WHERE at < ?", (now - KEPT_S,))
            db.executemany(
                "INSERT OR REPLACE INTO lessons_got VALUES(?, ?, ?, ?, ?, ?)",
                [
                    (me, name, now, int(lacks), title, came.sender)
                    for name, lacks in said.items()
                ],  # fmt: skip
            )


class Told(NamedTuple):
    """How often a lesson had to be said, and how often the message had it. `lacked` has the providers of the senders."""

    name: str
    said: int
    there: int
    at: float
    lacked: dict[str, int]


def told(config: paths.HarnessPaths) -> list[Told]:
    found: dict[str, Told] = {}
    with suppress(*neighbours.broken()), migration_view.opened(_store(config)) as db:
        rows = db.execute("SELECT name, sender, sum(lacked), count(*) - sum(lacked), max(at) FROM lessons_got WHERE name <> '' GROUP BY 1, 2 ORDER BY 1, 3 DESC") if db else ()  # fmt: skip
        for name, sender, said, there, at in rows:
            old = found.get(name, Told(name, 0, 0, 0.0, {}))
            lacked = old.lacked | ({sender: said} if said else {})
            found[name] = Told(name, old.said + said, old.there + there, max(old.at, at), lacked)  # fmt: skip
    return [*found.values()]
