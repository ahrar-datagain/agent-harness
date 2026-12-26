"""A lesson at the moment for which it was learned.

A note is read at the start of a session, or when somebody asks. By the time it matters nobody thinks of it. So a note can
name its moment in the first line of its text:

    Moment: order. Not for: review, reader. Unless: how others, others solve.

What follows, up to ``**Why:**``, goes into every order for a new thread or helper, and into a message that gives a thread its
next piece. ``Moment: reading.`` goes instead to whoever is to read what somebody else has made. It stays out where the title
has one of the first words or the order one of the others. Whoever orders hears of it, and the count says whether the lesson
has been learned.
"""

import re
import time
from collections import Counter
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import desk, files, goes_on, neighbours, paths, places, threads
from harness_core.errors import HarnessError
from harness_core.memory import ask, notice, stores

type Row = dict[str, Any]

ORDER: Final = "order"
READING: Final = "reading"
MOST: Final = 2
"""So many lessons go into one order, the newest first. With more of them none is heard."""
LONGEST: Final = 120_000
"""T3 takes no longer order."""
KEPT: Final = 200_000
"""So many bytes of the count are kept: some thousand orders."""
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


class Lesson(NamedTuple):
    name: str
    description: str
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


def lessons(config: paths.HarnessPaths, workspace: Path, moment: str) -> list[Lesson]:
    """Those that this caller gets and that still hold, the newest first."""
    found: list[tuple[int, Lesson]] = []
    for store in notice.given(config, workspace, stores.caller()):
        if not _named(store, moment):
            continue
        for seen in ask.look(config, store).notes:
            first, _, rest = seen.note.body.partition("\n")
            said = _FIRST.fullmatch(first.strip())
            text = rest.partition("**Why:**")[0].strip()
            if seen.current and said and said[1] == moment and text:
                name, description = seen.note.name, seen.note.description
                one = Lesson(name, description, _words(said[2]), _words(said[3]), text)
                found.append((seen.at, one))
    return [lesson for _, lesson in sorted(found, key=lambda one: -one[0])]


def _title(config: paths.HarnessPaths, call: Row) -> str:
    """What the thread is called to which a message goes. Empty if nobody here knows it."""
    here, thread = threads.machine(), str(call.get("threadId") or "")
    to = str(call.get("environmentId") or here), thread
    # The list of all machines leaves out who is settled, and a reader often is, between two pieces. T3 knows its own.
    if to[0] == here:
        with suppress(*neighbours.broken()):
            if its := desk.begun([thread]).get(thread):
                return its[0]
    with suppress(*neighbours.broken()):
        world = desk.glimpse(config.state, here)
        known = world.titles.get(to) or world.titles.get(world.now(to))
        return known[0] if known else ""
    return ""


def _moment(config: paths.HarnessPaths, call: Row, text: str, message: bool) -> tuple[str, str]:  # fmt: skip
    """Which moment a call is, and what the thread is called that gets it. No moment for a message that gives nobody anything
    to read or to do."""
    title = str(call.get("title") or "")
    if _BRIEF.match(text):
        return "", title
    if not message:
        reads = call.get("role") == "review" or call.get("reviewPullRequest")
        named = call.get("role") not in _OTHERS and goes_on.reads(title)
        return READING if reads or named else ORDER, title
    begins = _NEXT.search(text[:1500])
    if not begins and not _TO_READ.search(text):
        return "", title
    title = _title(config, call)
    return READING if goes_on.reads(title) else ORDER if begins else "", title


def order(config: paths.HarnessPaths, payload: Row, said: Row | None) -> Row | None:
    """The answer to an order that is about to go out: what is already changed in it (`said`), and the lessons it lacks."""
    inside = cast(Row, {**(said or {}).get("hookSpecificOutput", {})})
    given: object = inside.get("updatedInput") or payload.get("tool_input")
    if not isinstance(given, dict):
        return said
    call = cast(Row, given)
    key = "task" if "task" in call else "message"
    text = str(call.get(key) or "")
    message = str(payload.get("tool_name")).endswith(places.SEND)
    moment, title = _moment(config, call, text, message)
    if not text.strip() or not moment:
        return said
    title = title or text[:120]
    try:
        known = lessons(config, Path(payload.get("cwd") or "."), moment)
    except HarnessError, OSError, ValueError:
        return said  # an order never waits for a note
    lacks: list[Lesson] = []
    for lesson in known:
        if any(word in title.lower() for word in lesson.not_for):
            continue
        there = any(word in f"{title}\n{text}".lower() for word in lesson.unless)
        if there or len(lacks) < MOST:
            _count(config, lesson.name, "there" if there else "put in", title)
        if not there and len(lacks) < MOST:
            lacks.append(lesson)
    more = "\n\n".join([text, *(lesson.text for lesson in lacks)])
    if not lacks or len(more) > LONGEST:
        return said
    lines = [
        f"Your order says nothing about this, so the harness has put it in as {lesson.name}: {lesson.description}. "
        "Next time think of it before you order."
        for lesson in lacks
    ]
    inside |= {
        "hookEventName": "PreToolUse",
        "updatedInput": call | {key: more},
        "additionalContext": "\n".join(
            filter(None, [inside.get("additionalContext"), *lines])
        ),
    }
    return {"hookSpecificOutput": inside}


def _counts(config: paths.HarnessPaths) -> Path:
    return config.memory_dir / "moments.tsv"


def _count(config: paths.HarnessPaths, name: str, what: str, title: str) -> None:
    """One line for each order, so that anybody can look which ones they were."""
    with suppress(OSError, HarnessError):
        path = _counts(config)
        config.ensure_state_dir(path.parent)
        if path.exists() and path.stat().st_size > KEPT:
            rest = path.read_bytes()[-KEPT // 2 :].partition(b"\n")[2]
            files.atomic_write(path, rest, durable=False)
        row = f"{time.time():.0f}\t{name}\t{what}\t{' '.join(title.split())[:120]}\n"
        with path.open("a", encoding="utf-8") as out:
            out.write(row)


def told(config: paths.HarnessPaths) -> list[tuple[str, int, int, float]]:
    """Each lesson, how often it had to be put in, how often it was there already, and when last."""
    count, last = Counter[tuple[str, str]](), dict[str, float]()
    with suppress(OSError):
        for line in _counts(config).read_text(encoding="utf-8").splitlines():
            row = line.split("\t")
            if len(row) == 4 and row[0].isdigit():
                count[row[1], row[2]] += 1
                last[row[1]] = float(row[0])
    return [
        (name, count[name, "put in"], count[name, "there"], at)
        for name, at in last.items()
    ]
