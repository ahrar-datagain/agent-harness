"""The board: which pieces of work there are, in words for people, and how far each of them is.

Nobody keeps it. It is worked out each time from what is said anyway: the lines on a lead's desk, the verdicts of the readers,
the list of pieces that goes into each version, and the commit that is out. So nothing old stays on it, and nobody has to close
anything. What isn't known is never guessed.

A piece is shown once somebody has said in one sentence for people what it is. All others are only counted. Nothing else that
agents write gets here: no line of a desk, no title, branch or file. `board_page` draws it and `board_send` publishes it."""

import json
import os
import re
import sqlite3
import tomllib
from collections.abc import Callable, Collection, Generator, Iterable, Mapping
from contextlib import suppress
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from zoneinfo import ZoneInfo

from harness_core import (
    desk,
    files,
    migration_view,
    neighbours,
    paths,
    threads,
    who_hears,
)
from harness_core.desk import No, World
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.threads import Address

BUILT: Final = "built"
RESTS: Final = "rests"
WAITS: Final = "waits"
BEING_READ: Final = "being-read"
BACK: Final = "back"
READ: Final = "read"
CHECK: Final = "check"
RED: Final = "red"
GREEN: Final = "green"
OUT: Final = "out"
WAY: Final = (OUT, GREEN, RED, CHECK, READ, BACK, BEING_READ, WAITS, RESTS, BUILT)
"""How far a piece can be, in the order in which people read it: first what they have, then what comes next."""

SENDER: Final = "harness:board"
"""The board itself, where it has something to say to the lead. It is no thread and no piece."""
UNIT: Final = "The board"
NONE: Final = "none"
"""A check that has ended without a result."""
SHOWN_S: Final = 86_400
"""So long a piece that is out stays on the board. After that it is counted."""
KEPT_S: Final = desk.KEPT_S
WORK_S: Final = 6 * KEPT_S
"""As long as a commit or its description can put its writer on a lead's board."""
SILENT_S: Final = 40 * 60
"""A check in whose folder nothing has changed for so long, and that has no verdict, has ended without one. It can wait 20
minutes for room and then run one part of 10 minutes that writes nothing."""
AT_WORK_S: Final = 3 * 3600
"""A thread that has said nothing at the desk is named as being at work for so long after its last turn. That it is open says
nothing: one can lie there for weeks after its piece is out."""
WRITTEN_S: Final = 60
"""So long a verdict may take to be written. One that is there and says nothing yet is no missing one."""
AHEAD_S: Final = 300
"""So long before a quiet time nothing is begun any more."""
MOST: Final = 40
LIVE: Final = 8
"""So many of the newest checks are asked what is in them."""
PIECES: Final = 200
SHORT: Final = 12
SAID: Final = 160
ROWS: Final = 12
WIDTH: Final = 100
COMPARISONS: Final = 4
"""So much of an output somebody takes in at a glance."""
NOTHING: Final = "nothing"
"""What stands for an output if there was none, or if what was done didn't exist yet."""
NAME: Final = 60
_BIG: Final = 1 << 18
_ENDED: Final = "-stopped"

_DDL: Final = """
CREATE TABLE IF NOT EXISTS desk_people(
  thread TEXT NOT NULL, unit TEXT NOT NULL, text TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(thread, unit)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS desk_handed(
  thread TEXT NOT NULL, unit TEXT NOT NULL, tip TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(thread, unit, tip)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS desk_shown(
  thread TEXT NOT NULL, unit TEXT NOT NULL, tip TEXT NOT NULL, people TEXT NOT NULL, before TEXT NOT NULL, now TEXT NOT NULL,
  at REAL NOT NULL, PRIMARY KEY(thread, unit, tip)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS desk_examples(
  thread TEXT NOT NULL, unit TEXT NOT NULL, tip TEXT NOT NULL, rows TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(thread, unit, tip)
) STRICT, WITHOUT ROWID;
"""
"""Tables of their own beside the lines. A session that still runs the older harness writes whole rows into theirs. A line only
keeps the last word about a unit, and which commits it has handed in is needed for as long as a version can bring them.
`desk_shown` is what each of these commits has for people. It isn't in `desk_handed`, because an older harness fills all columns there."""


class Settings(NamedTuple):
    """`board.toml` in the harness's configuration folder. Two machines can have a part of it: the one where the checks run
    only says `checks`, and the one that publishes says all the rest."""

    file: Path
    checks: Path | None
    address: str
    workspace: str
    lead: Address
    zone: ZoneInfo
    page: Path | None
    pieces: Path | None
    quiet: Path | None
    repo: Path | None
    out: str
    title: str


INSTALLED: Final = "installed"
_KEYS: Final = frozenset(
    "checks address workspace lead lead_at time_zone page pieces quiet repo out title".split()
)
_SLUG: Final = re.compile(r"(?=.{2,60}$)[a-z0-9]+(-[a-z0-9]+)*")


def _wrong(file: Path, what: str) -> No:
    """The reason comes first: another machine shows only the beginning, and a path can be long."""
    return No("board_settings_wrong", f"{what[:1].upper()}{what[1:]} It is about {file}.")  # fmt: skip


def settings(config: paths.HarnessPaths) -> Settings | None:
    """What is set up here, or nothing. What can't be understood is refused, or a board would be missing without a word."""
    file = config.config / "board.toml"
    try:
        said = tomllib.loads(file.read_bytes().decode())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise _wrong(file, f"It can't be read ({type(exc).__name__}).") from None
    if odd := sorted(said.keys() - _KEYS):
        raise _wrong(file, f"nobody knows {threads.one_line(', '.join(odd), 80)}.")
    if any(not isinstance(value, str) or not value.strip() for value in said.values()):
        raise _wrong(file, "every value is a text in quotes.")
    texts = cast(dict[str, str], said)

    def folder(name: str) -> Path | None:
        if name not in texts:
            return None
        found = Path(texts[name]).expanduser()
        if not found.is_absolute():
            raise _wrong(file, f"{name} begins with / or ~/.")
        return found

    address, lead = texts.get("address", ""), desk.NOBODY
    if address:
        if not _SLUG.fullmatch(address):
            raise _wrong(file, "address is the last part of the page's address: small letters, digits and hyphens.")  # fmt: skip
        if lacks := [name for name in ("workspace", "lead") if name not in texts]:
            raise _wrong(file, f"a page also needs {' and '.join(lacks)}.")
        lead = desk.address(texts.get("lead_at", "") or threads.machine(), texts["lead"])  # fmt: skip
    if "out" in texts and texts["out"].startswith("-"):
        raise _wrong(file, "out is a branch, or installed.")
    try:
        zone = ZoneInfo(texts.get("time_zone", "UTC"))
    except OSError, ValueError, KeyError:
        raise _wrong(file, "time_zone is a name such as Europe/Berlin.") from None
    return Settings(
        file=file,
        checks=folder("checks"),
        address=address,
        workspace=texts.get("workspace", ""),
        lead=lead,
        zone=zone,
        page=folder("page"),
        pieces=folder("pieces"),
        quiet=folder("quiet"),
        repo=folder("repo"),
        out=texts.get("out", INSTALLED),
        title=texts.get("title", "What is out, and what comes next"),
    )


class Quiet(NamedTuple):
    """No version goes out then. The board is silent as well, unless the list says that it goes on."""

    begin: float
    end: float
    goes_on: bool


def quiet(chosen: Settings) -> list[Quiet]:
    """The quiet times, the first one first: a line for each, `2026-12-26 00:30`, a tab, when it ends, a tab and what it is, for
    people. With `board` after one more tab only versions wait, and the board goes on. A line that nobody understands is
    refused: it may be the one that counts now."""
    if not chosen.quiet:
        return []
    found: list[Quiet] = []
    try:
        rows = chosen.quiet.read_text().splitlines()
    except (OSError, ValueError) as exc:
        raise _wrong(chosen.quiet, f"the quiet times can't be read ({type(exc).__name__}), so nothing goes out.") from None  # fmt: skip
    for n, row in enumerate(rows, 1):
        if not row.strip() or row.startswith("#"):
            continue
        first, last, *more = [*row.split("\t"), ""]
        try:
            begin, end = (
                datetime.strptime(text.strip(), "%Y-%m-%d %H:%M")
                .replace(tzinfo=chosen.zone)
                .timestamp()
                for text in (first, last)
            )
        except ValueError:
            raise _wrong(chosen.quiet, f"line {n} is no quiet time, so nothing goes out.") from None  # fmt: skip
        if end <= begin:
            raise _wrong(chosen.quiet, f"line {n} ends before it begins, so nothing goes out.")  # fmt: skip
        goes_on = len(more) > 1 and more[1].strip() == "board"
        found.append(Quiet(begin, end, goes_on))
    return sorted(found)


def is_quiet(times: Iterable[Quiet], now: float) -> float:
    """Until when it is quiet now, or 0. Two that touch are one."""
    until = 0.0
    for begin, end, _ in times:
        if begin - AHEAD_S <= max(now, until) and end > max(now, until):
            until = end
    return until


def silent(times: Iterable[Quiet]) -> list[Quiet]:
    """Those in which the board is silent too. Two that touch are one, or the page would count the same hour twice."""
    found: list[Quiet] = []
    for one in sorted(one for one in times if not one.goes_on):
        if found and one.begin <= found[-1].end:
            last = found.pop()
            one = last._replace(end=max(last.end, one.end))
        found.append(one)
    return found


class Known(NamedTuple):
    """A piece as the list of a person names it."""

    names: tuple[str, ...]
    name: str
    says: str


def _fold(name: str) -> str:
    return " ".join(name.casefold().split())


def described(chosen: Settings) -> list[Known]:
    """The list that somebody has begun by hand: `[[piece]]` with `unit`, one name or several, `name` and `says`. The names in
    `no_piece` stand in the lists of the versions and are nothing for people, such as a commit that only joins two others."""
    if not chosen.pieces:
        return []
    try:
        said = tomllib.loads(chosen.pieces.read_bytes().decode())
        return [
            Known(
                (
                    *map(
                        _fold,
                        [one["unit"]] if isinstance(one["unit"], str) else one["unit"],
                    ),
                ),  # fmt: skip
                desk.clean(one["name"], "the name", NAME),
                desk.clean(one["says"], "the sentence", SAID),
            )
            for one in said["piece"]
        ] + [Known((*map(_fold, said.get("no_piece", [])),), "", "")]
    except No as exc:
        raise _wrong(chosen.pieces, exc.said) from None
    except (OSError, ValueError, LookupError, TypeError, AttributeError) as exc:
        raise _wrong(
            chosen.pieces, f"It can't be read ({type(exc).__name__})."
        ) from None


def describe(state: Path, mine: Address, unit: str, text: str, now: float) -> bool:
    """In one sentence for people what a piece is. It holds until somebody says another one, whatever line follows. True if it
    takes the place of one that was about a commit handed in since."""
    with desk.writing(state, also=_DDL) as db:
        ask = "SELECT 1 FROM desk_people p JOIN desk_handed h USING(thread, unit) WHERE thread = ? AND unit = ? AND text <> ?"  # fmt: skip
        other = db.execute(ask, (mine[1], unit, text)).fetchone()
        row = mine[1], unit, text, now
        db.execute(
            "INSERT OR REPLACE INTO desk_people(thread, unit, text, at) VALUES(?, ?, ?, ?)",
            row,
        )
        db.execute("DELETE FROM desk_people WHERE at < ?", (now - WORK_S,))
    return other is not None


type Examples = tuple[tuple[str, str, str], ...]


class Shown(NamedTuple):
    """What a hand-in has for people: what is new for them, and what came out before and comes out now."""

    people: str = ""
    before: str = ""
    now: str = ""
    rows: Examples = ()


type Descriptions = list[tuple[str, str, str, Shown]]


def _keep(db: sqlite3.Connection, changes: Descriptions, now: float) -> None:
    """What is said anew takes the place of the old. What isn't said again stays, and the two outputs only change together."""
    data = json.dumps([(thread, unit, tip[:SHORT], *shown) for thread, unit, tip, shown in changes])  # fmt: skip
    db.execute(
        """INSERT INTO desk_shown(thread, unit, tip, people, before, now, at)
           SELECT value ->> 0, value ->> 1, value ->> 2, value ->> 3, value ->> 4, value ->> 5, ? FROM json_each(?) WHERE true
           ON CONFLICT(thread, unit, tip) DO UPDATE SET at = excluded.at,
             people = iif(excluded.people = '', people, excluded.people),
             before = iif(excluded.now = '', before, excluded.before), now = iif(excluded.now = '', now, excluded.now)""",
        (now, data),
    )
    db.execute(
        """INSERT OR REPLACE INTO desk_examples(thread, unit, tip, rows, at)
           SELECT value ->> 0, value ->> 1, value ->> 2, value -> 6, ? FROM json_each(?) WHERE value ->> 3 <> ''""",
        (now, data),
    )
    db.execute("DELETE FROM desk_shown WHERE at < ?", (now - KEPT_S,))
    db.execute("DELETE FROM desk_examples WHERE at < ?", (now - KEPT_S,))


def reviewed(state: Path, changes: Descriptions, now: float) -> None:
    """The reviewer's title and examples belong to exactly the commit reviewed. Keep the writer's original outputs."""
    if changes:
        with desk.writing(state, also=_DDL) as db:
            _keep(db, changes, now)


def adds(state: Path, mine: Address, unit: str, its: Shown, now: float) -> bool:
    """The same for what is handed in already: the last commit of this unit. False if there is none."""
    with desk.writing(state, also=_DDL) as db:
        ask = "SELECT tip FROM desk_handed WHERE thread = ? AND unit = ? ORDER BY at DESC LIMIT 1"  # fmt: skip
        last = db.execute(ask, (mine[1], unit)).fetchone()
        if last:
            _keep(db, [(mine[1], unit, last[0], its)], now)
    return last is not None


def handed(state: Path, mine: Address, unit: str, tip: str, now: float, its: Shown = Shown(), *, repair_of: str = "") -> None:  # fmt: skip
    """This commit is of this unit, whatever a list of a version calls it later. The first time counts."""
    with desk.writing(state, also=_DDL) as db:
        row = mine[1], unit, tip[:SHORT], now
        if repair_of and unnoticed(its.people):
            ask = "SELECT people FROM desk_shown WHERE thread = ? AND unit = ? AND tip = ?"
            if last := db.execute(ask, (mine[1], unit, repair_of[:SHORT])).fetchone():
                its = its._replace(people=last[0])
        db.execute(
            "INSERT OR IGNORE INTO desk_handed(thread, unit, tip, at) VALUES(?, ?, ?, ?)",
            row,
        )
        _keep(db, [(mine[1], unit, tip, its)], now)
        db.execute("DELETE FROM desk_handed WHERE at < ?", (now - WORK_S,))


def _present(db: sqlite3.Connection) -> bool:
    ask = "SELECT count(*) FROM sqlite_schema WHERE name IN ('desk_people', 'desk_handed')"
    return db.execute(ask).fetchone()[0] == 2


def writers(db: sqlite3.Connection, now: float) -> set[str]:
    """The full local set before retiring an assignment, including a hand-in still awaiting publication."""
    if not _present(db):
        return set()
    ask = "SELECT thread FROM desk_people WHERE at >= ?1 UNION SELECT thread FROM desk_handed WHERE at >= ?1"
    return {row[0] for row in db.execute(ask, (now - WORK_S,))}


def _said(state: Path) -> Row:
    """What the agents of this machine have said for the board, the newest first."""
    found: Row = {"said": [], "handed": []}
    with migration_view.opened(desk.store(state)) as db:
        if db is None or not _present(db):
            return found
        db.row_factory = sqlite3.Row
        ask = "SELECT * FROM desk_people ORDER BY at DESC LIMIT ?"
        found["said"] = [dict(row) for row in db.execute(ask, (desk.MOST,))]
        ask = "SELECT * FROM desk_handed ORDER BY at DESC LIMIT ?"
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'desk_examples'").fetchone():  # fmt: skip
            ask = """SELECT h.*, s.people, s.before, s.now, e.rows FROM desk_handed h
                     LEFT JOIN desk_shown s USING(thread, unit, tip) LEFT JOIN desk_examples e USING(thread, unit, tip)
                     ORDER BY h.at DESC LIMIT ?"""
        elif db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'desk_shown'").fetchone():  # fmt: skip
            ask = "SELECT h.*, s.people, s.before, s.now FROM desk_handed h LEFT JOIN desk_shown s USING(thread, unit, tip) ORDER BY h.at DESC LIMIT ?"  # fmt: skip
        rows = db.execute(ask, (2 * desk.MOST,))
        found["handed"] = [{key: row[key] for key in row.keys() if row[key]} for row in rows]  # fmt: skip
        for hand in found["handed"]:
            if "rows" in hand:
                hand["rows"] = json.loads(hand["rows"])
    return found


_COMMIT: Final = re.compile(r"[0-9a-f]{12,64}")
_WHOLE: Final = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_VERDICT: Final = re.compile(r"(GREEN|RED) (\S+) ([0-9a-f]{12,64})\b")
_PASSED: Final = re.compile(r"\b(\d{1,9}) passed\b")


def pieces_of(text: str) -> tuple[str, list[list[str]], int]:
    """A list of pieces: the version's commit, then of each piece its name, its own commit and its last one in the version.
    And how many lines nobody understands.

    ```
    commit 40 letters
    NAME = OWN > IN IN IN
    ```
    Without `>` a piece went in as it was. What is too much counts like what nobody understands."""
    commit, rows, odd = "", list[list[str]](), 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        first, _, rest = line.partition(" ")
        if first == "commit" and _WHOLE.fullmatch(rest.strip()) and not commit:
            commit = rest.strip()
            continue
        name, equals, said = line.partition("=")
        own, moved, inside = said.partition(">")
        there = inside.split() if moved else own.split()
        fits = equals and name.strip() and _COMMIT.fullmatch(own.strip())
        if fits and there and all(map(_COMMIT.fullmatch, there)):
            rows.append(
                [threads.one_line(name, NAME), own.strip()[:SHORT], there[-1][:SHORT]]
            )
        else:
            odd += 1
    return commit, rows[:PIECES], odd + max(0, len(rows) - PIECES)


def _text(at: Path) -> str:
    """What stands in a small file of ours, or nothing if there is none."""
    try:
        with at.open("rb") as file:
            return file.read(_BIG).decode(errors="replace")
    except FileNotFoundError:
        return ""


def _check(at: Path, now: float) -> Row | None:
    """One check: which version it is about, what is in it, and how it stands. The times are looked up after all was read, so a
    verdict that has just come is there the next time. A list that somebody has written or repaired later is about a version
    that was there before its verdict."""
    commit, rows, odd = pieces_of(_text(at / "pieces.txt"))
    if not commit:
        return None
    hits = [_VERDICT.match(line) for line in _text(at / "verdict.txt").splitlines()]
    changed = _changed(at)
    began = changed.get("pieces.txt", now)
    state, when, tests = NONE, began, 0
    if last := [hit for hit in hits if hit]:
        if last[-1][2] == at.name and commit.startswith(last[-1][3]):
            state, when = last[-1][1].lower(), changed.get("verdict.txt", now)
            passed = _PASSED.search(last[-1].string)
            tests = int(passed[1]) if passed else 0
    elif now - changed.get("verdict.txt", 0) < WRITTEN_S:
        state = CHECK
    elif (
        "verdict.txt" not in changed
        and now - max(changed.values(), default=0) < SILENT_S
    ):
        state = CHECK
    about = {"name": threads.one_line(at.name, NAME), "commit": commit, "state": state}
    began = min(began, when)
    return {**about, "at": when, "began": began, "pieces": rows, "odd": odd, "tests": tests}  # fmt: skip


def _changed(folder: Path, only: Callable[[os.DirEntry[str]], bool] = bool) -> dict[str, float]:  # fmt: skip
    """When each thing in a folder was changed. Checks begin and end while somebody looks, so what has just gone is none."""
    found: dict[str, float] = {}
    with os.scandir(folder) as there:
        for one in there:
            if only(one):
                with suppress(FileNotFoundError):
                    found[one.name] = one.stat(follow_symlinks=False).st_mtime
    return found


def checks(folder: Path, now: float) -> list[Row]:
    """The newest checks of this machine, each in a folder of its own with `pieces.txt` and, at its end, `verdict.txt`. All of
    it goes to every machine, so there is an end to it. The newest check always goes along."""

    def its(one: os.DirEntry[str]) -> bool:
        return one.is_dir(follow_symlinks=False) and not one.name.endswith(_ENDED)

    found = sorted(_changed(folder, its).items(), key=lambda one: one[1], reverse=True)
    said, room = list[Row](), 2 * PIECES
    for name, when in found:
        if len(said) == MOST or when < now - KEPT_S:
            break
        one = None
        with suppress(FileNotFoundError):
            one = _check(folder / name, now)
        if one and (room := room - len(one["pieces"])) < 0 and said:
            break
        said += [one] if one else []
    return said


def note(config: paths.HarnessPaths, chosen: Settings) -> Path:
    """Where `board_send` notes what it has sent, and of what nobody has said what it is."""
    return config.state / "board" / f"{chosen.address}.json"


def everywhere(config: paths.HarnessPaths, now: float) -> Row:
    """What this machine tells the others: what its pieces are for people, how its checks stand, and which desk it shows.
    What is wrong with its settings, or can't be read right now, takes nothing else away. Whoever publishes reads of it."""
    found: Row = {"said": [], "handed": [], "checks": [], "shows": []}
    found |= {"wrong": "", "unread": ""}
    try:
        found |= _said(config.state)
        chosen = settings(config)
        if chosen and chosen.checks:
            found["checks"] = checks(chosen.checks, now)
        if chosen and chosen.address:
            names = {name for one in described(chosen) for name in one.names}
            asks: Row = cast(Row, files.read_state(note(config, chosen))).get("asks", {})  # fmt: skip
            row = "\t".join(chosen.lead), sorted(names)[: desk.MOST]
            found["shows"] = [[*row, asks.get("units", []), asks.get("at", 0.0)]]
    except No as exc:
        found["wrong"] = threads.one_line(exc.said)
    except (OSError, HarnessError, sqlite3.Error, LookupError, TypeError, ValueError) as exc:  # fmt: skip
        found["unread"] = f"its part of the board can't be read ({type(exc).__name__})"
    return found


class Forms(NamedTuple):
    """The simple forms of `neighbours_list`, which has the one door for all that other machines say."""

    id: Callable[[Any], str]
    time: Callable[[Any], float]
    text: Callable[[Any], str]
    addresses: Callable[[Any], str]
    those: Callable[[Any, Callable[[Any], Any]], list[Any]]


def _received(said: Any) -> str:
    """An output as `output` leaves it, or nothing."""
    rows = said.split("\n") if isinstance(said, str) else []
    fits = len(rows) <= ROWS + 1 and all(len(one) <= WIDTH and one.isprintable() for one in rows)  # fmt: skip
    return "\n".join(rows) if fits else ""


def _examples(rows: Any) -> Examples:
    if not isinstance(rows, (list, tuple)):
        return ()
    found: list[tuple[str, str, str]] = []
    for item in cast(list[Any], rows)[:COMPARISONS]:
        if isinstance(item, (list, tuple)):
            row = cast(list[Any], item)
            if len(row) == 3 and all(isinstance(cell, str) and cell.strip() and len(cell) <= WIDTH and cell.isprintable() for cell in row):  # fmt: skip
                found.append((row[0], row[1], row[2]))
    return tuple(found)


def for_people(state: Path, world: World) -> dict[tuple[Address, str, str], Shown]:
    """What each commit handed in has for people, by the thread, the unit and the beginning of the commit. Of all machines, and of
    this one as it is right now."""
    parts = {**world.boards, world.here: (0.0, _said(state))}
    return {
        ((machine, row["thread"]), row["unit"], row["tip"]): Shown(
            row.get("people", ""),
            row.get("before", ""),
            row.get("now", ""),
            _examples(row.get("rows")),
        )
        for machine, (_, said) in parts.items()
        for row in said.get("handed", ())
    }


def beside(its: Shown | None) -> list[str]:
    """The same below a line of the desk."""
    if not its:
        return []
    out = [f"  For people: {its.people}"] if its.people else []
    if its.now and not its.before:
        return [*out, f"  Why it can't be shown: {its.now}"]
    for name, text in (("Before", its.before), ("Now", its.now)):
        out += [f"  {name}:", *(f"    {one}" for one in text.split("\n"))] if text else []  # fmt: skip
    return out


def plain(said: Any, form: Forms) -> Row:
    """What a machine says about the board, each in its own form."""
    id_, time_, text = form.id, form.time, form.text

    def described_(row: Row) -> Row:
        return {
            **{"thread": id_(row["thread"]), "unit": text(row["unit"])},
            **{"text": text(row["text"]), "at": time_(row["at"])},
        }

    def handed_(row: Row) -> Row:
        if not _COMMIT.fullmatch(row["tip"]):
            raise ValueError("no commit")
        whose = {"thread": id_(row["thread"]), "unit": text(row["unit"])}
        its = {"people": text(row.get("people"))}
        its |= {name: _received(row.get(name)) for name in ("before", "now")}
        shows: Row = {name: said for name, said in its.items() if said}
        if rows := _examples(row.get("rows")):
            shows["rows"] = rows
        return {**whose, "tip": row["tip"], "at": time_(row["at"]), **shows}

    def piece(row: Any) -> list[str]:
        name, own, inside = row
        if not _COMMIT.fullmatch(own) or not _COMMIT.fullmatch(inside):
            raise ValueError("no commit")
        return [text(name), own, inside]

    def check(row: Row) -> Row:
        if row["state"] not in (CHECK, RED, GREEN, NONE) or not _WHOLE.fullmatch(row["commit"]):  # fmt: skip
            raise ValueError("no such check")
        return {
            **{
                "name": text(row["name"]),
                "commit": row["commit"],
                "odd": int(row["odd"]),
                "tests": int(row["tests"]),
            },  # fmt: skip
            **{"state": str(row["state"]), "at": time_(row["at"])},
            "began": time_(row["began"]),
            "pieces": form.those(row["pieces"], piece)[:PIECES],
        }

    def shows(row: Any) -> list[Any]:
        lead, names, asks, at = row
        both = form.those(names, text), form.those(asks, text)
        return [form.addresses(lead), *both, time_(at)]

    each = {"said": described_, "handed": handed_, "checks": check, "shows": shows}
    found: Row = {name: form.those(said[name], one) for name, one in each.items()}
    return found | {name: text(said[name]) for name in ("wrong", "unread")}


class Piece(NamedTuple):
    """`since` is when that began, or of a piece that is being built the last word about it. 0 if nobody knows."""

    unit: str
    name: str
    says: str
    state: str
    since: float
    round: int = 0
    found: int = 0
    tests: int = 0


class Board(NamedTuple):
    """`at` is when it was worked out. All from `bare` on is for whoever runs the command, and never for the page."""

    at: float
    pieces: list[Piece]
    working: list[str]
    """Pieces whose thread is at work and hasn't said how far it is."""
    more: int
    """How many pieces nobody has described."""
    earlier: int
    """How many went out before."""
    quiet: list[Quiet]
    """When the board will be silent."""
    held: float
    """Until when versions wait right now."""
    bare: list[str]
    again: list[str]
    """Units with one more part on its way of which nobody has said what is new."""
    asks: list[str]
    """Units whose writers are asked for a sentence."""
    trouble: list[str]
    """What isn't there because nobody understands it. All the rest is right."""
    blind: list[str]
    """Why nobody can say how things stand. Then nothing goes out: the page would say what isn't so."""
    passes: bool
    """Whether that may pass by itself."""
    out: dict[str, list[Any]]
    """By commit: when it was first seen out, what was said by then, and what has to be said anew."""
    unheard: float = 0
    """When a machine was last heard on which one of these pieces is on its way, or 0 if all of them are."""


class _Check(NamedTuple):
    """One piece in one check. `at` is when that ended, and `began` when somebody has put the version together."""

    commit: str
    state: str
    at: float
    began: float
    tests: int
    called: str
    """What the list calls the piece."""
    inside: str
    """Its commit in this version."""
    machine: str
    """The machine that has said so."""


class _Far(NamedTuple):
    """How far a commit is. `inside` is what it is called in the version, if it is out, and `machine` where its check runs."""

    state: str
    since: float
    round: int = 0
    found: int = 0
    tests: int = 0
    inside: str = ""
    machine: str = ""


class _Row(NamedTuple):
    """One thing that is known of a piece. Two parts of one piece have the same key."""

    key: str
    piece: Piece
    handed: bool
    """Whether a commit stands behind it, or only a word."""
    when: float
    """When it was handed in or put into a version last, or when that word was said."""
    machine: str
    """The machine from which one hears how far it is."""
    described: float = 0
    """When whoever builds it has said what it is."""
    word: float = 0
    """When they said anything last."""
    again: bool = False
    """It is out, and one more part of it is on its way of which nobody has said what is new."""


def _parts(state: Path, config: paths.HarnessPaths, world: World, now: float) -> list[tuple[str, float, Row]]:  # fmt: skip
    """What each machine has said about the board, with the difference of its clock. This one is asked right now."""
    others = [(one, *said) for one, said in world.boards.items() if one != world.here]
    return [*others, (world.here, 0.0, everywhere(config, now))]


def nice(unit: str) -> str:
    """The name of a unit as people write it. Whoever writes all of it in capitals means none of them, and the lists of the
    versions have small letters only."""
    if unit == unit.upper():
        words = [word if any(map(str.isdigit, word)) else word.lower() for word in unit.split()]  # fmt: skip
        unit = " ".join(words)
    return unit[:1].upper() + unit[1:] if unit[:1].islower() and unit.lower() == unit else unit  # fmt: skip


def _installed(chosen: Settings, config: paths.HarnessPaths) -> tuple[str, float, Path]:
    """The commit that is out, since when if that is known, and the repository that has it."""
    from harness_core import calm_git, installation

    repo = chosen.repo
    if repo is None:
        raise No("board_no_repo", f"{chosen.file} doesn't say which `repo` the versions are of, so nobody can say what is out.")  # fmt: skip
    if chosen.out != INSTALLED:
        ask = "rev-parse", "--verify", "--quiet", "--end-of-options", f"{chosen.out}^{{commit}}"  # fmt: skip
        return calm_git.look(repo, *ask).decode().strip(), 0.0, repo
    found = installation.installed(config)
    if not found.revision or not found.prefix:
        raise No("board_no_version", f"Which version is installed here can't be read ({found.reason}).")  # fmt: skip
    return found.revision, (found.prefix / "release.json").stat().st_mtime, repo


def _line(chosen: Settings, config: paths.HarnessPaths) -> tuple[str, float, set[str]]:
    """The commit that is out, and all that are in it."""
    from harness_core import calm_git

    commit, since, repo = _installed(chosen, config)
    return commit, since, {*calm_git.look(repo, "rev-list", commit).decode().split()}


def _inside(chosen: Settings, commit: str, out: str) -> set[str]:
    """What is in a version and not out yet. Nothing, if this machine doesn't have the commit: then its list has to do."""
    from harness_core import calm_git

    if not chosen.repo or not out:
        return set()
    try:
        said = calm_git.look(chosen.repo, "rev-list", commit, f"^{out}")
    except HarnessError, OSError:
        return set()
    return {one[:SHORT] for one in said.decode().split()}


class _Out:
    """Which commits are out. All go by their first twelve letters here. While a version is being installed there is none for a
    moment."""

    def __init__(
        self, chosen: Settings, config: paths.HarnessPaths, wanted: Collection[str]
    ) -> None:
        self.trouble, self.passes = "", False
        self.commit, self.since, self.has = "", 0.0, set[str]()
        try:
            self.commit, self.since, line = _line(chosen, config)
            self.has = {one[:SHORT] for one in line} & {*wanted}
        except No as exc:
            self.trouble, self.passes = exc.said, exc.code == "board_no_version"
        except (HarnessError, OSError, ValueError) as exc:
            name = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
            self.trouble, self.passes = f"What is out can't be read right now ({name}), so no piece is shown as out.", True  # fmt: skip


class _All:
    """One look at everything, for one board."""

    def __init__(self, config: paths.HarnessPaths, chosen: Settings, out: Mapping[str, list[Any]], now: float) -> None:  # fmt: skip
        from harness_core import readings

        self.chosen, self.now, state = chosen, now, config.state
        self.world = world = desk.world(state, threads.machine())
        self.lead = world.now(chosen.lead)
        self.trouble: list[str] = []
        self.blind = [(world.trouble, True)] if world.trouble else []
        """What nobody can read right now, and whether that may pass by itself."""
        self.lines = self._newest()
        self.mine = {world.now(line.sender) for line in self.lines}
        self.mine |= {world.now(who) for who in world.led.keys() | world.states.keys() | {word.writer for word in world.words} if who_hears.leads(world, who) == self.lead}  # fmt: skip
        tips = {line.tip for line in self.lines if line.ready and line.tip}
        self.reads = readings.known(state, world, now, tips)
        self.known = {name: one for one in described(chosen) for name in one.names}  # fmt: skip
        self.said: dict[tuple[Address, str], tuple[float, str]] = {}
        self.checks: dict[str, list[_Check]] = {}
        self.units: dict[str, tuple[float, Address, str]] = {}
        for machine, shift, said in _parts(state, config, world, now):
            self._add(machine, shift, said)
        for one in self.reads.readings:
            if world.now(one.lead) == self.lead:
                self._hands_in(one.writer, one.unit, one.tip, one.when)
        for line in self.lines:
            if line.ready and line.tip:
                self._hands_in(line.sender, line.unit, line.tip, line.when)
        self._link()
        its = [one for some in self.checks.values() for one in some]
        wanted = {one[:SHORT] for of in its for one in (of.inside, of.commit)}
        self.line = _Out(chosen, config, wanted | {tip[:SHORT] for tip in tips})
        self.blind += [(self.line.trouble, self.line.passes)] if self.line.trouble else []  # fmt: skip
        self.holds = self._holds()
        self.before = bool(out)
        self.first: dict[str, list[Any]] = {one: [self._since(one), {}, []] for one in self.line.has}  # fmt: skip
        for one, (since, words, anew) in out.items():
            self.first[one] = [since, {**words}, [*anew]]

    def _newest(self) -> list[desk.Line]:
        """Of each unit on this desk what was said last, also if the lead has dealt with it."""
        newest: dict[tuple[Address, str], desk.Line] = {}
        for line in sorted(self.world.lines, key=lambda one: one.said):
            if line.note or line.sender[1].startswith(desk.NOTICED):
                continue
            if line.sender[1] != SENDER and self.world.now(line.lead) == self.lead:
                newest[self.world.now(line.sender), line.unit] = line
        return [*newest.values()]

    def _add(self, machine: str, shift: float, said: Row) -> None:
        """Units of two projects can have one name, so only the words of this lead's own agents count. Whoever goes on with a
        unit in another thread has the same sentence, and the newest one counts."""
        for name, passes in (("wrong", False), ("unread", True)):
            if said.get(name):
                self.blind.append((f"One of your machines says: {said[name]}", passes))
        for row in said.get("said", ()):
            who, when = self.world.now((machine, row["thread"])), row["at"] + shift
            if who not in self.mine:
                continue
            for key in ((who, row["unit"]), (desk.NOBODY, _fold(row["unit"]))):
                if self.said.get(key, (0.0, ""))[0] < when:
                    self.said[key] = when, row["text"]
        for row in said.get("handed", ()):
            who = machine, row["thread"]
            if self.world.now(who) in self.mine:
                self._hands_in(who, row["unit"], row["tip"], row["at"] + shift)
        for row in said.get("checks", ()):
            if row.get("odd"):
                self.trouble.append(f"{row['odd']} lines in the list of {row['name']} can't be understood, so those pieces aren't there.")  # fmt: skip
            for name, own, inside in row["pieces"]:
                about = row["commit"], row["state"], row["at"] + shift, row["began"] + shift  # fmt: skip
                one = _Check(*about, row["tests"], name, inside, machine)
                self.checks.setdefault(own, []).append(one)

    def _hands_in(self, who: Address, unit: str, tip: str, when: float) -> None:
        """Of one commit the first one who has handed it in. Whoever says it once more is no other one."""
        last = self.units.get(tip[:SHORT])
        if not last or when < last[0]:
            self.units[tip[:SHORT]] = when, self.world.now(who), unit

    def _link(self) -> None:
        """The list of a version often calls a piece otherwise than the desk does. The commit says that both are one. `last` is
        the last commit of each unit, `listed` what the lists call it, and `named` the unit behind a name. A name that several
        units have says nothing."""
        for some in self.checks.values():
            some.sort(key=lambda one: one.began)
        self.names = {own: some[-1].called for own, some in self.checks.items()}
        self.last: dict[tuple[Address, str], str] = {}
        self.listed: dict[tuple[Address, str], set[str]] = {}
        named: dict[str, set[tuple[Address, str]]] = {}
        for own, (_, who, unit) in sorted(self.units.items(), key=lambda one: one[1]):
            self.last[who, unit] = own
            if own in self.names:
                name = _fold(self.names[own])
                self.listed.setdefault((who, unit), set()).add(name)
                named.setdefault(name, set()).add((who, unit))
        self.named = {name: next(iter(its)) for name, its in named.items() if len(its) == 1}  # fmt: skip

    def _holds(self) -> list[tuple[_Check, set[str]]]:
        """The newest checks and what is in each of them, the newest first. A list only names what is new against the version
        before it, and Git knows all of it. What is out holds nothing any more. A version that has passed and was left out when
        a newer one went out is no longer what people get next."""
        its, listed = dict[str, _Check](), dict[str, set[str]]()
        for one in [one for some in self.checks.values() for one in some]:
            listed.setdefault(one.commit, set()).add(one.inside)
            if one.state != NONE and (one.commit not in its or its[one.commit].began < one.began):  # fmt: skip
                its[one.commit] = one
        out = self.line.commit
        since = its[out].began if out in its else 0.0
        live = [one for one in its.values() if one.commit[:SHORT] not in self.line.has and not (one.state == GREEN and one.began < since)]  # fmt: skip
        live = sorted(live, key=lambda one: -one.began)[:LIVE]
        return [(one, listed[one.commit] | _inside(self.chosen, one.commit, out)) for one in live]  # fmt: skip

    def _since(self, commit: str) -> float:
        """When it went out, as well as anybody can say: when the version that is out was installed, or now, if the last look
        didn't have it yet. On the first look of all, when its check was green."""
        its = [one for some in self.checks.values() for one in some if one.inside == commit]  # fmt: skip
        if self.line.since and (self.before or any(one.commit == self.line.commit for one in its)):  # fmt: skip
            return self.line.since
        if self.before:
            return self.now
        return max((one.at for one in its if one.state == GREEN), default=0.0)

    def about(self, who: Address, unit: str, name: str = "") -> Known | None:
        """What a person has written of a piece: under its name in the list of a version, which can be one part of it, or under
        its unit, or under the one name that the lists have for that unit."""
        if one := self.known.get(_fold(name)) or self.known.get(_fold(unit)):
            return one
        its = [self.known.get(name) for name in self.listed.get((who, unit), ())]
        found = {one.name: one for one in its if one and one.name}
        return next(iter(found.values())) if len(found) == 1 else None

    def word(self, who: Address, unit: str, name: str = "") -> tuple[float, str]:
        """What somebody has said at the desk for people last, and when."""
        keys = (who, unit), (desk.NOBODY, _fold(unit)), (desk.NOBODY, _fold(name))
        return next((self.said[key] for key in keys if key in self.said), (0.0, ""))

    def far(self, tip: str, ready: float) -> _Far:
        """How far a commit is that was handed in. What has passed can go out with that version, also while a newer one that has
        it too is still being checked. Whoever has put it into a version has let it go on, also if that check has ended without
        a result."""
        short = tip[:SHORT]
        its = self.checks.get(short, [])
        gone = next((one.inside for one in its if one.inside in self.line.has), "")
        if gone := gone or (short if short in self.line.has else ""):
            return _Far(OUT, self.first[gone][0], inside=gone)
        mine = {short, *(one.inside for one in its)}
        if has := [one for one, has in self.holds if mine & has]:
            last = next((one for one in has if one.state == GREEN), has[0])
            return _Far(last.state, last.at, tests=last.tests, machine=last.machine)
        from harness_core import readings

        one, none = self._reading(tip)
        if one and one.state == readings.OPEN:
            return _Far(BEING_READ, one.began or one.when, one.round)
        if one and one.state == readings.FIX:
            return _Far(BACK, ready, one.round, len(one.found))
        if its or none or one and one.state == readings.GO:
            return _Far(READ, ready)
        return _Far(WAITS, ready)

    def _reading(self, tip: str) -> tuple[Any, bool]:
        """The reading of this commit, or of the unit with which the lead lets it be read. And whether nobody has to."""
        one = self.reads.of(tip)
        unit = next((line.unit for line in self.lines if line.tip == tip), "")
        joined, both = self.reads.read_with(self.lead, unit, one) if unit else ("", None)  # fmt: skip
        if one or joined:
            return both if joined else one, False
        plan = self.reads.plan(self.lead, unit) if unit else None
        return None, bool(plan and not plan.target)

    def rests(self, who: Address) -> bool:
        """Whether its thread is certainly no longer open. A machine that says nothing proves nothing."""
        return who not in self.world.states and not self.world.machines.get(who[0], "?")

    def _row(self, who: Address, unit: str, far: _Far, when: float, name: str = "", handed: bool = True, word: float = 0) -> _Row:  # fmt: skip
        """One row. What is out keeps the words that were said of it when it went out. Whatever was said later is about the next
        part, unless these very words couldn't go out and were asked for anew."""
        one, (at, said) = self.about(who, unit, name), self.word(who, unit, name)
        key = _fold(one.name if one else unit)
        if far.state == OUT:
            since, words, anew = self.first[far.inside]
            if said and key not in words and (key in anew or not since or at <= since):
                words[key] = said
            said = words.get(key, "")
        about = one.name if one else nice(unit), said or (one.says if one else "")
        machine = far.machine or who[0]
        piece = Piece(unit, *about, *far[:5])
        return _Row(key, piece, handed, when, machine, at, word)

    def _from_lines(self) -> Generator[_Row]:
        """What somebody has said at the desk. To the versions a commit can be nothing for people, and whoever has handed it in
        calls it a piece all the same. If the lead has said that it is dealt with, and nobody goes on with it, nothing is left
        to show."""
        for line in self.lines:
            who, taken = self.world.now(line.sender), self.world.mark(line.key).over >= line.at  # fmt: skip
            if line.ready and line.tip:
                its = self.checks.get(line.tip[:SHORT], ())
                name = its[-1].called if its else ""
                if (one := self.known.get(_fold(name))) and not one.name:
                    name = ""
                when = max(line.when, self._began(line.tip[:SHORT]))
                yield self._row(who, line.unit, self.far(line.tip, line.when), when, name, word=line.when)  # fmt: skip
                continue
            state = WAITS if line.ready else RESTS if self.rests(who) else BUILT
            if not taken or state == BUILT:
                yield self._row(who, line.unit, _Far(state, line.when), line.when, handed=line.ready, word=line.when)  # fmt: skip

    def _from_versions(self) -> Generator[_Row]:
        """What stands in a version. Of the same name only the newest commit is still on its way, and of the same unit only the
        last one that was handed in: whatever a check says later of an older one is about something that was repaired since."""
        newest = {_fold(self.names[own]): own for own in sorted(self.names, key=self._began)}  # fmt: skip
        tips = {line.tip[:SHORT] for line in self.lines if line.ready}
        for own, name in self.names.items():
            if own in tips:
                continue
            far, unit = self.far(own, 0.0), (desk.NOBODY, name)
            repaired = False
            if own in self.units:
                unit = self.units[own][1:]
                repaired = self.last[unit] != own and far.state != GREEN
            elif _fold(name) in self.named:
                unit = self.named[_fold(name)]
            if far.state == OUT or newest[_fold(name)] == own and not repaired:
                yield self._row(*unit, far, self._began(own), name)

    def _began(self, own: str) -> float:
        """When this commit was put into a version last, or 0."""
        return self.checks[own][-1].began if own in self.checks else 0.0

    def rows(self) -> list[_Row]:
        """Of each piece what is out, and what is on its way. A part that only somebody works on is one more piece as soon as
        they have said what it is. Until then only what is out stands there, and they are asked. Those without a key are nothing
        for people: a person has said so. What was said before a piece went out was about what is out. What was handed in says
        more than a word, what people get next more than all else, and what was handed in later more than what was earlier. When
        a check has ended says nothing: that can be one of a commit repaired since. If the same words stand under what is out,
        nobody has said yet what is new in this part."""
        groups: dict[str, list[_Row]] = {}
        for row in (*self._from_lines(), *self._from_versions()):
            groups.setdefault(row.key, []).append(row)
        groups.pop("", None)
        found: list[_Row] = []
        for its in groups.values():
            out = [row for row in its if row.piece.state == OUT]
            last = max(out, key=lambda row: (row.piece.since, row.when), default=None)
            if last:
                found.append(last)
            since = last.piece.since if last else 0.0
            rest = [row for row in its if row.piece.state != OUT and (row.handed or row.word > since)]  # fmt: skip
            if rest:
                row = max(rest, key=lambda row: (row.handed, row.piece.state == GREEN, row.when))  # fmt: skip
                there = last and self.now - since <= SHOWN_S and last.piece.says
                if last and not row.handed and row.described <= since:
                    row = row._replace(piece=row.piece._replace(says=""))
                elif there and row.piece.says in ("", there):
                    row = row._replace(piece=row.piece._replace(says=""), again=True)
                found.append(row)
        return found

    def working(self, seen: Collection[str]) -> list[str]:
        """Pieces of which nobody has said how far they are, and whose thread is at work or was a short while ago."""
        found: set[str] = set()
        for who, (title, worked) in self.world.titles.items():
            unit, works = desk.unit_of(title), self.world.states[who] in desk.WORKS
            if who in self.mine and (works or self.now - worked <= AT_WORK_S):
                one = self.about(who, unit)
                says = one and one.says or self.word(who, unit)[1]
                if says and _fold(one.name if one else unit) not in seen:
                    found.add(one.name if one else nice(unit))
        return sorted(found)

    def unheard(self, rows: Iterable[_Row]) -> float:
        """When the machine was last heard on which one of these is on its way, if that is long ago."""
        its = {row.machine for row in rows if row.piece.state != OUT} - {self.world.here, ""}  # fmt: skip
        when = [self.world.listed.get(machine, self.now) for machine in its]
        return min((at for at in when if self.now - at > neighbours.SILENT_S), default=0.0)  # fmt: skip


def look(config: paths.HarnessPaths, chosen: Settings, out: Mapping[str, list[Any]], now: float) -> Board:  # fmt: skip
    """The whole board as it stands now. `out` is what the last one has noted of versions that are out. Of the pieces those that
    moved last come first, and the names decide between two of one moment, so that nothing jumps about. About what is out nobody
    is asked for a sentence: it would be about the next part. What is no longer in any list and on no desk is forgotten."""
    if not threads.machine():
        raise No("board_no_t3", "The board is made of what the threads of T3 say, and there is no T3 here.")  # fmt: skip
    every = _All(config, chosen, out, now)
    rows = every.rows()
    old = [row for row in rows if row.piece.state == OUT and now - row.piece.since > SHOWN_S]  # fmt: skip
    fresh = [row for row in rows if row not in old]
    pieces = [row.piece for row in fresh if row.piece.says or row.again]
    pieces.sort(key=lambda one: (WAY.index(one.state), -one.since, one.name))
    bare = [row for row in fresh if not row.piece.says and not row.again]
    again = {row.piece.unit for row in fresh if row.again}
    asks = {row.piece.unit for row in bare if row.piece.state != OUT} | again
    times = quiet(chosen)
    return Board(
        at=now,
        pieces=pieces,
        working=every.working({row.key for row in rows}),
        more=len({row.piece.unit for row in bare}),
        earlier=len(old),
        quiet=[one for one in silent(times) if one.end > now],
        held=is_quiet(times, now),
        bare=sorted({row.piece.unit for row in bare}),
        again=sorted(again),
        asks=sorted(asks),
        trouble=every.trouble,
        blind=[what for what, _ in every.blind],
        passes=all(passes for _, passes in every.blind),
        out={**out}
        if every.blind
        else {one: every.first[one] for one in sorted(every.line.has)},  # fmt: skip
        unheard=every.unheard(row for row in fresh if row.piece.says),
    )


def wanted(world: World, lead: Address, unit: str, mine: Address, state: Path) -> str:
    """For whoever has said a line about a piece that a board shows, and of which nobody has said what it is. What was said in
    the last minutes the board can't know yet."""
    lead = world.now(lead)
    boards: list[tuple[list[str], list[str], float]] = []
    for shift, part in world.boards.values():
        for whose, names, asks, at in part.get("shows", ()):
            if world.now(neighbours.address(whose)) == lead:
                boards.append((names, [_fold(one) for one in asks], at + shift))
    said = 0.0
    with suppress(sqlite3.Error, OSError, HarnessError):
        its = [row["at"] for row in _said(state)["said"] if (row["thread"], row["unit"]) == (mine[1], unit)]  # fmt: skip
        said = max(its, default=0.0)
    for names, asks, at in boards:
        if _fold(unit) in asks and said < at - NEW_S:
            return f"Of {unit} people only see a number on your lead's board, or what went out before. {_ASK}"
        if not said and _fold(unit) not in names:
            return f"Your lead has a board for people, and {unit} is only a number there. {_ASK}"  # fmt: skip
    return ""


OTHER: Final = "It takes the place of your last sentence, also for what you have handed in already. If it is about a new part, say both once more, this one with `--unit NAME`."  # fmt: skip
NEW_S: Final = 180
_ASK: Final = 'Say once in plain words what it is good for: `harness desk say --people "..."`, with `--unit NAME` if it is a new piece. No names of clients, no inner words.'  # fmt: skip


def unnoticed(people: str) -> bool:
    """A writer can give a reason after 'nothing'."""
    return not people or bool(desk.NOTHING.match(people) or re.match(r"nothing(?:\s*[.:,;—–-]| to see\b| for people\b)", people, re.I))  # fmt: skip


def fits(text: str) -> str:
    """A sentence for people, checked by what this machine knows of private names. The machine that publishes looks again."""
    said = desk.clean(text, "the sentence for people", SAID)
    _nothing_private(said, "This sentence has")
    return said


def _nothing_private(said: str, what: str) -> None:
    from harness_core import leak

    scan: Callable[[str], Any] = partial(leak.scan_text, leak.Ruleset.local(leak.Denylist.load_optional(paths.resolve().leak_denylist)))  # fmt: skip
    if hits := scan(said).hits:
        where = f" in row {hits[0].line}" if "\n" in said else ""
        raise No("board_private", f"{what} a private name, somebody's home folder or a key in it{where}, and people see it on a page. Say it without that.")  # fmt: skip


def output(path: str, flag: str) -> tuple[str, str]:
    """What came out, as it stands in a file: as much as somebody takes in at a glance. And what the writer has to hear of the rest."""
    from harness_core import credential_text, screen

    if desk.NOTHING.fullmatch(path.strip()):
        return NOTHING, ""
    at = Path(path).expanduser()
    if not at.is_file() or not os.access(at, os.R_OK):
        raise No("board_no_output", f"{flag} is no file that can be read. It takes a file with what came out, or the word {NOTHING}.")  # fmt: skip
    with at.open("rb") as file:
        raw = file.read(_BIG + 1)
    whole = screen.rows(raw.decode(errors="replace"))
    beyond, over = len(whole) - ROWS, "more than " if len(raw) > _BIG else ""
    kept = whole[:ROWS]
    if any(found.sure for found in credential_text.find("\n".join(kept))):
        raise No("desk_secret", f"This looks like a password or a key, in what {flag} shows. It goes to other machines, so leave it out.")  # fmt: skip
    _nothing_private("\n".join(kept), f"What {flag} shows has")
    wide = sum(len(one) > WIDTH for one in kept)
    left = f"{over}{beyond} more {'row' if beyond == 1 else 'rows'}"
    said = [f"{left} left out"] if beyond > 0 else []
    said += [f"{wide} cut after {WIDTH} letters"] if wide else []
    kept = [one if len(one) <= WIDTH else one[: WIDTH - 1] + "…" for one in kept]
    kept += [f"… {left}"] if beyond > 0 else []
    return "\n".join(kept) or NOTHING, f"Of {flag}, {' and '.join(said)}. Hand in the rows that show the change." if said else ""  # fmt: skip
