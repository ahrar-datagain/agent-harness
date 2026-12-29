"""Known faults: what one is, how it stands as a line in the ticket of its group, and what this machine has to say that isn't there yet.

The line in the ticket is the only place. It holds how grave a fault is, where it is, on which day it happens, who found it and what became
of it, and all of that is read back from there. A machine keeps a word about a fault only until the one that writes the tickets says that it
has it. A word is a fault that was found, that it is none, or that it belongs into another ticket.

A line is over when a commit on the live line names its number, or when somebody has said why it is no fault. Nothing else closes one."""

import re
import sqlite3
import time
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    colophon_tickets,
    desk,
    leak,
    migration_view,
    neighbours,
    neighbours_list,
    paths,
    pieces,
    readings,
    work,
)
from harness_core.errors import HarnessError
from harness_core.neighbours_list import digest

type Row = dict[str, Any]

GRAVE: Final = readings.WEIGHTS
WEIGHTS: Final = readings.ALL_WEIGHTS
MOST_PAST: Final = 1000
MOST_ASKED: Final = 1000
"""So many faults that are over every machine knows. Further back only the tickets have them."""
_ALIKE: Final = 0.75
"""So many of the words of the shorter title stand in the other one. Of 445 real faults each pair at one function that had it was one."""
_LETTERS: Final = 255
WAIT_S: Final = 5.0
"""So long a question waits while somebody writes there. No step of an agent asks this."""

_DAY: Final = 86_400

NAMELESS: Final = "a piece without a name"
FOUND, NO, GROUP = "found", "no", "group"

LIVE, NONE, OLD = "live", "none", "old"
"""Why a line is over: its repair is live, or it was no fault. `OLD` is what earlier versions wrote below an open one."""
_STANDS: Final[Mapping[str, tuple[str, re.Pattern[str]]]] = {
    LIVE: ("Its repair {} is live.", re.compile(r"^Its repair ([0-9a-f]+) is live\.$")),
    NONE: ("This was no fault: {}", re.compile(r"^This was no fault: (.+)$")),
    OLD: ("{}", re.compile(r"^((?:Its repair is ready in |It was gone and is back: |Not gone with: ).+)$")),
}  # fmt: skip
_WHERE: Final = re.compile(
    r"^Where: (?:(?P<repo>[^,:]+), )?(?P<path>[^:]+?)(?::(?P<line>\d+))?(?: \((?P<place>.*?)\))?(?:, also (?P<also>.*))?$"
)
_BY: Final = re.compile(r"^From: (?P<by>.*?)\.? ID (?P<id>[0-9a-f]{8})$")
_HEAD: Final = re.compile(r"^(CRITICAL|HIGH|MEDIUM|LOW) · (.*)$", re.S)
_READING: Final = re.compile(
    r"^(CRITICAL|HIGH|MEDIUM|LOW) from a reading of ([A-Z][A-Z0-9_]*-\d+)[:,] (.*)$",
    re.S,
)
"""How a line that is due the same day began in the first version."""
_LABELS: Final = {"day": "When: ", "came": "It came with ", "piece": "Due the same day, from a reading of ", "known": "Repair: ", "base": "Seen in version ", "ids": "Also numbered: "}  # fmt: skip
_GRAVE: Final = "How grave: "
_PAST: Final = re.compile(
    r"^(?:.+ has this one(?: until .+)?\.|Its place is no longer in the live version\..*)$"
)
"""What the first version wrote there and nobody needs."""


class Fault(NamedTuple):
    id: str
    weight: str
    what: str
    repo: str = ""
    """What the folder of its repository is called. Nobody knows it if the place wasn't found."""
    path: str = ""
    line: int = 0
    place: str = ""
    also: str = ""
    day: str = ""
    came: str = ""
    """The ticket or the commit with which it came, if that isn't live yet."""
    piece: str = ""
    """The ticket of the piece in which a reader found it, if it is due with that."""
    known: str = ""
    base: str = ""
    """The version that its reader has read: that of the piece if it is due with one, else the one from which that began."""
    how: str = ""
    of: str = ""
    """The commit or the reason that belongs to `how`."""
    ids: str = ""
    """The numbers of other reports about it. A repair can name any of them."""
    by: str = ""
    more: str = ""
    """What somebody else has written into the note. It stays."""
    done: bool = False
    item: str = ""
    """The number of its line in Colophon."""
    named: str = ""
    """What a person has renamed the line to, if they left out how grave it is. That stays, and the note keeps how grave it is."""

    @property
    def numbers(self) -> tuple[str, ...]:
        """Its number, and those of other reports about the same fault."""
        return self.id, *filter(None, self.ids.split(", "))


class Word(NamedTuple):
    """What one machine has to say about a fault, until it stands on a ticket."""

    kind: str
    at: float
    id: str = ""
    weight: str = "MEDIUM"
    what: str = ""
    repo: str = ""
    """The number of its repository, the same on every machine."""
    name: str = ""
    """What the folder of it is called."""
    path: str = ""
    line: int = 0
    place: str = ""
    also: str = ""
    day: str = ""
    came: str = ""
    piece: str = ""
    """The ticket or the name of the piece with which it is due."""
    known: str = ""
    base: str = ""
    """The version that the reader has read."""
    by: str = ""
    who: Sequence[str] = ()
    project: str = ""
    group: str = ""
    """The name of the group to which somebody has put it."""
    cause: str = ""
    ticket: str = ""
    told: bool = False
    """Its writer has it already, with the verdict."""


def cut(text: str, most: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= most else text[: most - 1].rsplit(" ", 1)[0] + "…"


def said(one: Fault) -> tuple[str, str]:
    """Its line in the ticket: the title and the note."""
    head = f"{one.weight} · "
    short = cut(one.what, _LETTERS - len(head))
    note = [one.what] if short != one.what else []
    if one.path:
        line = f":{one.line}" if one.line else ""
        where = f"{one.repo}, " * bool(one.repo) + f"{one.path}{line}"
        where += f" ({one.place})" * bool(one.place)
        note.append(f"Where: {where}" + f", also {one.also}" * bool(one.also))
    said_ = one._asdict()
    note += [f"{label}{said_[name]}" for name, label in _LABELS.items() if said_[name]]
    if one.named:
        note.append(f"{_GRAVE}{one.weight}")
    if one.how:
        note.append(_STANDS[one.how][0].format(one.of))
    if one.more:
        note.append(one.more)
    note.append(f"From: {one.by or 'a file'}. ID {one.id}")
    return one.named or head + short, "\n".join(note)


def read(item: Row) -> Fault | None:
    """The fault that a line of a ticket is about, or nothing if it is about something else. It has no weight if a person has renamed it and
    nothing there says any more how grave it is. A weight that a person has put before the name counts more than the one below
    it."""
    return _read(f"{item.get('title') or ''}", f"{item.get('note') or ''}", item.get("state") == "done", str(item["id"]))  # fmt: skip


@lru_cache(65_536)
def _read(title: str, note: str, done: bool, number: str) -> Fault | None:
    if first := _READING.match(note.partition("\n")[0]) or _READING.match(title):
        return Fault(digest(number)[:8], first[1], first[3], piece=first[2], done=done, item=number)  # fmt: skip
    rows = note.split("\n")
    by = next((hit for row in reversed(rows) if (hit := _BY.match(row))), None)
    if not by:
        return None
    head = _HEAD.match(title)
    found: Row = {
        "by": by["by"],
        "done": done,
        "item": number,
        "named": "" if head else title,
    }
    weight = head[1] if head else ""
    more: list[str] = []
    for n, row in enumerate(rows):
        label = next((x for x in _LABELS.items() if row.startswith(x[1])), None)
        stands = next(
            ((how, hit[1]) for how, (_, p) in _STANDS.items() if (hit := p.match(row))),
            None,
        )
        if hit := _WHERE.match(row):
            found |= {name: value for name, value in hit.groupdict().items() if value}
            found["line"] = int(hit["line"] or 0)
        elif label:
            found[label[0]] = row.removeprefix(label[1])
        elif stands:
            found["how"], found["of"] = stands
        elif row.removeprefix(_GRAVE) in WEIGHTS and row.startswith(_GRAVE):
            weight = weight or row.removeprefix(_GRAVE)
        elif n == 0 and head and head[2].endswith("…"):
            found["what"] = row
        elif row and not _BY.match(row) and not _PAST.match(row):
            more.append(row)
    what = found.pop("what", head[2] if head else title)
    return Fault(by["id"], weight, what, more="\n".join(more), **found)  # fmt: skip


def line_id(fault: str, many: int = 0) -> str:
    """The same fault is always the same line. Colophon never takes the number of a line again that somebody has taken off."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"harness older\n{fault}" + f"\n{many}" * bool(many)))  # fmt: skip


def number(*of: object) -> str:
    """The number of a fault, made from where it is and what goes wrong. So two machines give one fault one number."""
    return digest([*of[:-1], re.findall(r"\w+", f"{of[-1]}".casefold())])[:8]


def alike(a: str, b: str) -> bool:
    one, other = ({*pieces.words(text)} for text in (a, b))
    least = min(len(one), len(other))
    if least < 3:
        return re.findall(r"\w+", a.casefold()) == re.findall(r"\w+", b.casefold())
    return len(one & other) >= _ALIKE * least


def same(a: Fault, b: Fault) -> bool:
    """Whether two reports say nearly the same words about one function, or about lines near each other where there is none."""
    here, there = ((one.repo, one.path, one.place) for one in (a, b))
    near = bool(a.place) or abs(a.line - b.line) <= 40
    return bool(a.path) and here == there and near and alike(a.what, b.what)


def store(state: Path) -> Path:
    return state / "older" / "words.sqlite3"


def kept(state: Path, *names: str) -> Row:
    with migration_view.opened(store(state), WAIT_S) as db:
        found = migration_view.kept(db, *names) if db else {}
    return {name: found.get(name) or {} for name in names}


def keeps(state: Path, now: float, **said: Row) -> None:
    with migration_view.writing(state, store(state), 1) as db:
        neighbours_list.keep_all(db, now, said)


def says(state: Path, now: float, words: Iterable[Word]) -> list[str]:
    """Keep these words until the one that writes has them. The same word again is the same one."""
    rows = [short(word) for word in words]
    new = {digest(row): row for row in rows}
    with migration_view.writing(state, store(state), 1) as db:
        out: Row = migration_view.kept(db, "out").get("out", {})
        neighbours_list.keep(db, now, out={**new, **out})
    return [*new]


def first_time(state: Path, now: float, ids: Iterable[str]) -> list[str]:
    """Which of these repaired faults nobody was asked about yet. From now on they were."""
    wanted = dict.fromkeys(ids)
    if not wanted:
        return []
    with migration_view.writing(state, store(state), 1) as db:
        asked: Row = migration_view.kept(db, "asked").get("asked", {})
        new = [id_ for id_ in wanted if id_ not in asked]
        if new:
            newest = sorted({**asked, **dict.fromkeys(new, now)}.items(), key=lambda one: one[1])[-MOST_ASKED:]  # fmt: skip
            neighbours_list.keep(db, now, asked=dict(newest))
    return new


def short(word: Word) -> Row:
    return {name: value for name, value in word._asdict().items() if value != Word._field_defaults.get(name)}  # fmt: skip


def told(part: Row) -> dict[str, Word]:
    """The words of a machine that aren't on a ticket yet. A newer version can say more than this one knows. Until 27 December
    2026 each machine had a list of its own, and what stood in it is called "was"."""
    found: dict[str, Word] = {}
    for key, row in part.get("out", {}).items():
        its: Row = {**row, "kind": FOUND, "told": True} if row["kind"] == "was" else row
        word = Word(**{name: its[name] for name in Word._fields if name in its})
        found[key] = word._replace(weight=_weighs(word.weight))
    return found


def _weighs(said: str) -> str:
    """A weight that only a newer harness knows is a grave one until somebody has looked. All lists are put in order by it."""
    return said if said in WEIGHTS else GRAVE[-1]


def plain(said: Row, id_: Callable[[Any], str], texts: Callable[[int], Callable[[Any], str]], time_: Callable[[Any], float]) -> Row:  # fmt: skip
    """The one door for what another machine says of faults. What has another form is refused with a `KeyError`, `TypeError` or
    `ValueError`, each word by itself (`neighbours_list`). A yes or a no goes on as 1 or 0."""

    def address(value: Any) -> list[str]:
        return [id_(value[0]), id_(value[1])]

    def one(row: Row) -> Row:
        found: Row = {"kind": texts(10)(row["kind"]), "at": time_(row["at"])}
        for name in Word._fields[2:]:
            if name not in row:
                continue
            value = row[name]
            if name == "who":
                found[name] = address(value)
            elif name == "told":
                if value not in (0, 1):
                    raise ValueError("neither yes nor no")
                found[name] = int(value)
            elif name == "line":
                found[name] = int(time_(value))
            else:
                found[name] = texts(4000)(value)
        return found

    def open__(row: Any) -> list[Any]:
        return [int(time_(x)) if n == 4 else texts(400)(x) for n, x in enumerate(row)]  # fmt: skip

    def each(kind: str, form: Callable[[Any], Any], where: Row = said) -> Row:
        found: Row = {}
        for key, row in where.get(kind, {}).items():
            with suppress(KeyError, TypeError, ValueError, IndexError, AttributeError):
                found[id_(key)] = form(row)
        return found

    board: Row = said.get("board") or {}
    return {
        "out": each("out", one),
        "live": each("live", texts(64)),
        "board": {
            "list": board.get("list") is True,
            **({"turn": int(time_(board["turn"]))} if "turn" in board else {}),
            **({"had": each("had", time_, board)} if "had" in board else {}),
            "open": each("open", open__, board),
            "who": each("who", address, board),
            "past": each("past", lambda row: [texts(400)(x) for x in row], board),
        }
        if board
        else {},
        "trouble": [texts(200)(x) for x in said.get("trouble") or ()],
    }


def writes(state: Path) -> Row:
    """What the program that writes the tickets has noted for all machines. Empty on all but one."""
    from harness_core import ticket_writer

    with migration_view.opened(ticket_writer.store(state), WAIT_S) as db:
        name = ticket_writer.FAULTS
        return migration_view.kept(db, name).get(name, {}) if db else {}


def has_list() -> bool:
    """Whether this machine can say which names may not go out."""
    with suppress(HarnessError, OSError):
        private = leak.Denylist.load_optional(paths.resolve().leak_denylist)
        return private is not None and bool(private.literals() or private.regexes())
    return False


def everywhere(state: Path) -> Row:
    """What this machine tells the others: its words that aren't on a ticket yet, and which open faults a live commit here names. If it
    writes the tickets, also which words it has, which faults are open and who has them."""
    own = kept(state, "out", "live")
    board: Row = {}
    trouble: list[str] = []
    if has_list():
        noted = writes(state)
        trouble = [f"The known faults don't reach their tickets: {why}"] if (why := noted.get("trouble")) else []  # fmt: skip
        board = {"list": True, "turn": int(noted.get("turn") or 0), **{name: noted.get(name, {}) for name in ("had", "open", "who", "past")}}  # fmt: skip
    return {"out": own["out"], "live": own["live"].get("of", {}), "board": board, "trouble": trouble}  # fmt: skip


def parts(state: Path, world: desk.World) -> dict[str, Row]:
    """What each machine says of faults, the one first that writes or did so last, or that has taken in something last."""
    all_ = {**world.older, world.here: everywhere(state)}

    def last(name: str) -> tuple[int, float, str]:
        board: Row = all_[name].get("board") or {}
        return -board.get("turn", 0), -max(board.get("had", {}).values(), default=0), name  # fmt: skip

    lists = sorted((name for name in all_ if all_[name].get("board", {}).get("list")), key=last)  # fmt: skip
    return {name: all_[name] for name in [*lists, *sorted(all_.keys() - lists)]}


_SET_UP_S: Final = 3600
TAKES_S: Final = 900
STOPS_S: Final = 600
"""After so long without a word another machine takes over. Whoever hears too few of the others has stopped before that."""


def turn(state: Path, world: desk.World) -> tuple[str | None, int]:
    """Whose turn it is to write the tickets, and the number of the newest turn of all. "" if it is nobody's right now, and None if that can't
    be known here. Then this machine doesn't write, and what it has stays. Only one can that knows which names may not go out.

    Whoever takes over has a turn with the next number, and the highest number counts. So one that has slept can't go on with what it knew
    before, whether it hears of the other one first or begins first. Whoever has begun goes on for as long as it is heard, and after that
    the first of the others takes over. Two halves that don't hear each other would both do it, so where several can, only one goes on that
    hears more than half of all machines. What each has heard last goes from one to the next, so a single broken line separates
    nobody. A version from before 27 December 2026 asks nobody, and there the first of all writes. Of two machines the first one
    goes on alone."""
    all_ = parts(state, world)
    lists = sorted(name for name in all_ if all_[name].get("board", {}).get("list"))
    turns: dict[str, int] = {name: all_[name]["board"].get("turn", 0) for name in lists}
    highest = max(turns.values(), default=0)
    heard = {**world.listed, world.here: world.at}
    near = {name for name, at in heard.items() if world.at - at < TAKES_S}
    if near & world.unread or (len(heard) == 1 and _beside(state, world)):
        return None, highest
    awake = [name for name in lists if name in near]
    if not awake:
        return "", highest
    if lists[0] in awake and "turn" not in all_[lists[0]]["board"]:
        return lists[0], highest
    name = next((name for name in awake if turns[name] == highest), awake[0])
    if name == world.here and len(lists) > 1:
        many = sum(world.at - at < STOPS_S for at in heard.values())
        if 2 * many < len(heard) + (name != lists[0]):
            return "", highest
    return name, highest


def _beside(state: Path, world: desk.World) -> bool:
    """Whether there are others of which this machine knows nothing: it was set up just now, or their list can't be read. One that only does
    runs says nothing for good, so an hour after the first look it goes on without them. With wrong settings nobody knows the
    others, and that is said where they are read."""
    from harness_core import machines

    first = None
    with suppress(HarnessError, sqlite3.Error), neighbours.opened(state) as db:
        first = db.execute("SELECT min(first) FROM machines").fetchone()[0] if db and not world.trouble else None  # fmt: skip
    try:
        return (first is None or time.time() - first < _SET_UP_S) and bool(machines.load(paths.resolve()))  # fmt: skip
    except HarnessError:
        return True


class Open(NamedTuple):
    """An open fault, as every machine knows it for whoever works at its place."""

    id: str
    weight: str
    what: str
    repo: str
    """The number of its repository, the same on every machine."""
    path: str
    line: int
    place: str
    ticket: str
    commit: str = ""
    """A commit that names it and isn't live. Only looked up for whoever asks."""
    ids: str = ""

    numbers = Fault.numbers


class Past(NamedTuple):
    """One that is over, for whoever still has its number in hand: what became of it, and on which ticket the rest stands."""

    id: str
    ticket: str
    how: str
    of: str
    ids: str = ""

    numbers = Fault.numbers


def past(state: Path, world: desk.World) -> list[Past]:
    """Those of the newest tickets, up to `MOST_PAST`. A machine with an older version that writes the tickets doesn't say it."""
    board: Row = [*parts(state, world).values()][0].get("board", {})
    return [Past(key, *row) for key, row in board.get("past", {}).items()]


def open_(state: Path, world: desk.World) -> list[Open]:
    """All that are open: those on a ticket, and those on their way there or without a project that has tickets."""
    all_ = parts(state, world)
    first: Row = [*all_.values()][0].get("board", {})
    found = {key: Open(key, _weighs(row[0]), *row[1:]) for key, row in first.get("open", {}).items()}  # fmt: skip
    had = first.get("had", {})
    words = [word for part in all_.values() for key, word in told(part).items() if key not in had]  # fmt: skip
    for word in sorted(words, key=lambda word: (word.kind != FOUND, word.at)):
        if word.kind == FOUND and word.id not in found:
            found[word.id] = Open(word.id, word.weight, cut(word.what, 120), word.repo, word.path, word.line, word.place, "")  # fmt: skip
        elif word.kind == NO:
            found.pop(word.id, None)
    return [*found.values()]


def repositories(state: Path) -> dict[str, Path]:
    """Every repository of the projects on this machine, those in which somebody works right now first. Of two checkouts of one repository
    the one where somebody works counts."""
    with neighbours.opened(state) as db:
        kept = migration_view.kept(db, "ids", "offer") if db else {}
    works, has = (
        {repo: Path(git).parent for git, repo in ids.items() if repo}
        for ids in (kept.get("ids", {}), kept.get("offer", {}).get("ids", {}))
    )
    return works | {repo: at for repo, at in has.items() if repo not in works}


def project(at: Path) -> str:
    """The project in Colophon that somebody has said for this repository: in its settings, or once by a command. Empty if nobody has."""
    with suppress(HarnessError, OSError, ValueError):
        return colophon_tickets.discover_project(at, saved=work.saved_project(paths.resolve(), at, strict=True))[0]  # fmt: skip
    return ""


def over(state: Path, world: desk.World, live: Collection[str], now: float) -> set[str]:  # fmt: skip
    """The words of this machine that nobody needs any more: the one that writes has them. So it is a day later with a fault that is gone or
    was none, for where no project has tickets, and after a week with a word about a fault that nobody knows."""
    own = told({"out": kept(state, "out")["out"]})
    all_ = parts(state, world)
    had = all_[by]["board"].get("had", {}).keys() if (by := turn(state, world)[0]) else set[str]()  # fmt: skip
    gone = {word.id for part in all_.values() for word in told(part).values() if word.kind == NO}  # fmt: skip
    gone.update(live)

    def old(word: Word) -> bool:
        found = word.kind == FOUND
        return now - word.at > (_DAY if found else 7 * _DAY) and (not found or word.id in gone)  # fmt: skip

    return {key for key, word in own.items() if key in had or old(word)}


def alone(its: Iterable[Open], who: Collection[str]) -> dict[str, list[Open]]:
    """The grave faults on tickets on which nobody works, by ticket. `who` has the others."""
    found: dict[str, list[Open]] = {}
    for one in its:
        if one.ticket and one.ticket not in who and one.weight in GRAVE:
            found.setdefault(one.ticket, []).append(one)
    return found


def many(its: Iterable[Open]) -> str:
    each = Counter(one.weight for one in its)
    return ", ".join(f"{each[weight]} {weight}" for weight in WEIGHTS if each[weight])


def look(state: Path, world: desk.World, now: float) -> None:
    """Every minute: what readers have said since, what live commits name, and what whoever opens a file has to know."""
    from harness_core import older_take

    older_take.look(state, world, now)
