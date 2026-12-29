"""The sentences and examples that people see on a project page and on the page of each change."""

import json
import os
import re
import sqlite3
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    desk,
    migration_view,
    paths,
)
from harness_core.desk import No, World
from harness_core.neighbours import Row
from harness_core.threads import Address

KEPT_S: Final = desk.KEPT_S
WORK_S: Final = 6 * KEPT_S
"""How long the desk keeps a writer’s assignment after a description or a hand-in."""
SHORT: Final = 12
SAID: Final = 160
ROWS: Final = 12
WIDTH: Final = 100
COMPARISONS: Final = 4
"""So much of an output somebody takes in at a glance."""
NOTHING: Final = "nothing"
"""What stands for an output if there was none, or if what was done didn't exist yet."""
_BIG: Final = 1 << 18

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
    data = json.dumps([(thread, unit, tip[:SHORT], shown.people, shown.before, shown.now, shown.rows) for thread, unit, tip, shown in changes])  # fmt: skip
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
    """What the agents of this machine have said for people, the newest first."""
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


def everywhere(config: paths.HarnessPaths) -> Row:
    """Older machines need four empty fields to read the descriptions and hand-ins."""
    return _said(config.state) | {"checks": [], "shows": [], "wrong": "", "unread": ""}


class Forms(NamedTuple):
    """The simple forms of `neighbours_list`, which has the one door for all that other machines say."""

    id: Callable[[Any], str]
    time: Callable[[Any], float]
    text: Callable[[Any], str]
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
            rows=_examples(row.get("rows")),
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
    """The sentences and examples shared by another machine."""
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

    return {"said": form.those(said["said"], described_), "handed": form.those(said["handed"], handed_)}  # fmt: skip


OTHER: Final = "It takes the place of your last sentence, also for what you have handed in already. If it is about a new part, say both once more, this one with `--unit NAME`."  # fmt: skip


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
