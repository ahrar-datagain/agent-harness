"""What one agent sees of everybody's migrations, from the map that `migration_map` has kept.

A turn reads this. So it imports little, asks Git nothing and waits for nobody."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Collection, Generator, Mapping, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from harness_core import files

if TYPE_CHECKING:
    import sqlite3

type Row = dict[str, Any]
_DDL: Final = """
CREATE TABLE IF NOT EXISTS facts(
  reader TEXT NOT NULL, oid TEXT NOT NULL, said TEXT NOT NULL, PRIMARY KEY(reader, oid)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kept(
  name TEXT PRIMARY KEY, at REAL NOT NULL, said TEXT NOT NULL
) STRICT, WITHOUT ROWID;
"""
_ORDER: Final = "clash out changed older numbers parent function table".split()


def store(state: Path, git: Path) -> Path:
    """Where the map of a repository is kept. All its checkouts share the Git folder, so they share the map."""
    name = hashlib.sha256(os.fsencode(git)).hexdigest()[:24]
    return state / "migrations" / f"{name}.sqlite3"


@contextmanager
def writing(state: Path, at: Path, wait: float = 5) -> Generator[sqlite3.Connection]:
    files.ensure_private_dir(at.parent, base=state)
    with closing(
        files.open_sqlite(at, write=True, timeout=wait, isolation_level=None)
    ) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.executescript(_DDL)
        at.chmod(0o600)
        db.execute("BEGIN IMMEDIATE")
        try:
            yield db
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")


@contextmanager
def opened(at: Path, wait: float = 1) -> Generator[sqlite3.Connection | None]:
    if not at.is_file():
        yield None
        return
    with closing(files.open_sqlite(at, timeout=wait)) as db:
        yield db


def kept(db: sqlite3.Connection, name: str = "maps") -> Row:
    row = db.execute("SELECT said FROM kept WHERE name = ?", (name,)).fetchone()
    return json.loads(row[0]) if row else {}


def listed(names: Sequence[str], most: int = 3) -> str:
    """Names in one breath: the first few, and how many more there are."""
    more = f" and {len(names) - most} more" if len(names) > most else ""
    return ", ".join(names[:most]) + more


def when(stamp: float) -> str:
    return time.strftime("%d %b %H:%M", time.localtime(stamp)).lstrip("0")


def order(revision: str) -> tuple[int, str]:
    digits = re.match("[0-9]*", revision)
    return (len(digits[0]) if digits else 0, revision)


def place_of(m: Row, folder: str) -> str:
    """The branch or worktree that a folder lies in."""
    found = [
        (len(p["checkout"]), name)
        for name, p in m["places"].items()
        if p["checkout"] and Path(folder).is_relative_to(p["checkout"])
    ]
    return max(found, default=(0, ""))[1]


def _where(m: Row, number: str) -> str:
    """A number together with where it is."""
    rows = [r for r in m["migrations"] if r["number"] == number]
    if not rows:
        return f"{number} (nowhere)"
    row = next((r for r in rows if not r["places"]), rows[0])
    return f"{number} ({row.get('owner') or listed(row['places'], 1) or row['where']})"


def four(m: Row, place: str, me: Collection[str]) -> Row:
    """Before mine, mine, after mine, next free. And what does not fit together with others here."""
    here = [r for r in m["migrations"] if place in r["places"]]
    # In a checkout that several share, whoever is named for a file has it.
    shared = place and m["places"][place]["branch"] in _line_names(m)
    mine = [
        r
        for r in here
        if r["owner"] == place
        and (not shared or not r["threads"] or set(me) & {*r["threads"]})
    ]
    carried = [r for r in here if r not in mine]
    rows = mine or carried
    numbers = {r["number"] for r in rows}
    parents = {parent for r in rows for parent in r["parents"]}
    after = [
        r
        for r in m["migrations"]
        if r["places"] and r["number"] not in numbers and numbers & {*r["parents"]}
    ]
    waiting = [s["number"] for s in m["reserved"] if s["thread"] in me and not s["now"]]
    return dict(
        before=[_where(m, n) for n in sorted(parents - numbers, key=order)],
        mine=_chain(mine),
        reserved=waiting,
        carried=_chain(carried),
        after=[_where(m, r["number"]) for r in after],
        next=m["next"]["number"] or m["next"]["why"],
        red=[say(w, place) for w in _of(m, place) if w["red"]],
        plain=[say(w, place) for w in _of(m, place) if not w["red"]]
        + [
            say_dropped(d)
            for d in m["dropped"]
            if place and (d["place"] == place or place in [n["at"] for n in d["now"]])
        ],
    )


def _line_names(m: Row) -> set[str]:
    return {line["ref"].rpartition("/")[2] for line in m["lines"]}


def _of(m: Row, place: str) -> list[Row]:
    return sorted(
        (
            w
            for w in m["warnings"]
            if place and place in w["places"] or w.get("owner") == place != ""
        ),
        key=lambda w: (_ORDER.index(w["kind"]), order(w["number"])),
    )


def _chain(rows: Sequence[Row]) -> list[str]:
    """Numbers in the order in which they follow each other."""
    left: dict[str, set[str]] = {}
    for row in sorted(rows, key=lambda r: order(r["number"])):
        left.setdefault(row["number"], set()).update(row["parents"])
    found: list[str] = []
    while left:
        ready = next(
            (n for n, up in left.items() if not up & left.keys()), next(iter(left))
        )
        found.append(ready)
        del left[ready]
    return found


def say(w: Row, place: str = "") -> str:
    """One sentence about what does not fit. With a place it speaks to whoever works there."""
    number, name = w["number"], w["name"] and f" {w['name']}"
    others = [p for p in w["places"] if p != place]
    here = "your branch" if place in w["places"] and place else ""
    at = " and ".join(filter(None, [here, listed(others)]))
    match w["kind"]:
        case "clash":
            sides = " and ".join(
                f"{s['name'] or 'without a name'} ({s['at']})" for s in w["sides"]
            )
            return f"{number} is two different migrations: {sides}"
        case "out":
            end = ". Take yours out" if here else ""
            return f"{number}{name} is on the line as {w['to']} ({w['where']}), and still on {at}{end}"
        case "changed":
            return f"{number}{name} is on the line ({w['where']}), and {at} has other content under it"
        case "older":
            if w["unsure"]:
                return f"{number}{name} has two states and nobody can say which is newer: {at}"
            newest = (
                "yours" if w["owner"] == place and place else w["owner"] or "the newest"
            )
            by = "" if w["proven"] else ", by date"
            what = (
                f"follows another parent than {newest} ({listed(w['parent']) or 'none'}{by})"
                if w["parent_only"]
                else f"is older than {newest}{by}"
            )
            return f"{number}{name} on {at} {what}"
        case "numbers":
            pairs = ", ".join(
                f"{n} ({a})" for n, a in zip(w["numbers"], w["at"], strict=True)
            )
            return (
                f"one migration under {len(w['numbers'])} numbers: {pairs}"
                if w["red"]
                else f"{name.strip()} got its number: {pairs}"
            )
        case "parent":
            what = f"is {w['to']} by now" if w["to"] else "is on no line and no branch"
            return f"{number}{name} follows {w['parent']}, which {what}"
        case kind:
            what = "written" if kind == "function" else "changed"
            many = "s" if len(w["names"]) > 1 else ""
            verb = "are" if many else "is"
            end = ", and they do not follow each other"
            return f"{kind}{many} {listed(w['names'])} {verb} {what} by {listed(w['who'], 6)}{end}"


def say_dropped(d: Row) -> str:
    now = " and ".join(f"{n['number']} on {n['at']}" for n in d["now"])
    gone = (
        f"was on {d['place']}, which is deleted"
        if d["deleted"]
        else f"is no longer on {d['place']}"
    )
    what = f"{d['number']} {d['name']}".strip()
    return f"{what} {gone}, {'it is ' + now if now else 'and is on no branch'}"


def render(m: Row, place: str, me: Collection[str]) -> str:
    """The whole map as text: first whoever asks, then what is red, then everything that is open."""
    out: list[str] = []
    ends = " · ".join(
        f"{line['label']} {listed(line['heads']) or 'nothing'} ({line['ref']})"
        for line in m["lines"]
    )
    out.append(
        f"{m['repo']} · {m['folder']} · {ends or 'no line'} · next free {_free(m)}"
    )
    mine = four(m, place, me)
    out.append(f"You ({place or 'on no branch here'}): {in_line(mine, m)}")
    for title, red in (("RED", True), ("Also", False)):
        said = [
            say(w)
            for w in sorted(m["warnings"], key=lambda w: _ORDER.index(w["kind"]))
            if w["red"] == red
        ]
        said += [say_dropped(d) for d in m["dropped"]] if not red else []
        if said:
            out += [f"{title} ({len(said)})", *(f"  {text}" for text in said)]
    rows = [r for r in m["migrations"] if r["places"]]
    out.append(f"Open ({len(rows)})")
    for number in _chain(rows):
        out += ["  " + _open_line(r) for r in rows if r["number"] == number]
    if m["reserved"]:
        out.append(f"Reserved ({len(m['reserved'])})")
        for slot in m["reserved"]:
            now = slot["now"]
            became = f"is {now['number']} ({now['at']})" if now else "no file yet"
            out.append(
                f"  {slot['number']} {slot['name']} · {became} · {slot['thread']} · {when(slot['at'])}"
            )
    if m["unread"]:
        out += [
            f"Not read ({len(m['unread'])})",
            *(f"  {text}" for text in m["unread"]),
        ]
    return "\n".join(out)


def _free(m: Row) -> str:
    return m["next"]["number"] or m["next"]["why"]


def _open_line(r: Row) -> str:
    others = [p for p in r["places"] if p != r["owner"]]
    parts = [
        f"{r['number']}{' (placeholder)' if r['placeholder'] else ''} {r['name']}".rstrip(),
        f"follows {listed(r['parents']) or 'nothing'}",
        f"on {r['owner'] or 'nobody knows whose branch'}"
        + (f", copies on {listed(others)}" if others else ""),
        r["unit"],
        listed(r["threads"], 2),
        f"changed {when(r['written'])}" if r["written"] else "",
        f"not committed on {listed(r['loose'])}" if r["loose"] else "",
        f"tables {listed(r['tables'], 5)}" if r["tables"] else "",
        f"functions {listed(r['functions'], 5)}" if r["functions"] else "",
    ]
    return " · ".join(filter(None, parts))


def in_line(mine: Mapping[str, Any], m: Row) -> str:
    """The four things in one line."""
    if not mine["mine"] and not mine["carried"] and not mine["reserved"]:
        ends = ", ".join(
            f"{line['label']} {listed(line['heads'])}" for line in m["lines"]
        )
        open_ones = [r for r in m["migrations"] if r["places"] and r["loose"]]
        writing = listed([f"{r['number']} ({r['owner']})" for r in open_ones])
        parts = [
            f"none of yours · last {ends}",
            f"being written {writing}" if writing else "",
        ]
    else:
        parts = [
            f"before yours {', '.join(mine['before'])}" if mine["before"] else "",
            f"yours {' > '.join(mine['mine'])}" if mine["mine"] else "",
            f"reserved by you {', '.join(mine['reserved'])}"
            if mine["reserved"]
            else "",
            f"on your branch from others {' > '.join(mine['carried'])}"
            if mine["carried"]
            else "",
            f"after yours {listed(mine['after'])}" if mine["after"] else "",
        ]
    return " · ".join([*filter(None, parts), f"next free {mine['next']}"])
